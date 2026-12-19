from __future__ import annotations

import csv
import io
import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from tests.conftest import BUCKET, Aws
from trading_app.audit.fx import ChainedFx, FrankfurterFx, FxRate, RbaFx
from trading_app.audit.s3_ledger import LedgerConflictError, au_fy
from trading_app.config import Settings
from trading_app.domain.models import FillRecord, Side
from trading_app.errors import ConfigError
from trading_app.logging_setup import JsonFormatter, redact

D = Decimal


# --------------------------------------------------------------------- FX
def frankfurter_client(rate: str = "1.5312", status: int = 200) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["base"] == "USD"
        day = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(status, json={"base": "USD", "date": day, "rates": {"AUD": float(rate)}})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_frankfurter_rate() -> None:
    fx = FrankfurterFx(frankfurter_client()).usd_to_aud(date(2026, 11, 2))
    assert fx is not None and fx.aud_per_usd == D("1.5312") and fx.source == "frankfurter-ecb"


def test_frankfurter_failure_returns_none() -> None:
    assert FrankfurterFx(frankfurter_client(status=500)).usd_to_aud(date(2026, 11, 2)) is None


RBA_CSV = """F11.1 EXCHANGE RATES
Title,A$1=USD,Trade-weighted Index
Description,AUD/USD Exchange Rate,TWI
Frequency,Daily,Daily
Series ID,FXRUSD,FXRTWI
30-Oct-2026,0.6550,60.1
02-Nov-2026,0.6500,60.0
"""


def test_rba_parse_and_lookup_with_weekend_fallback() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=RBA_CSV)))
    rba = RbaFx(client)
    fx = rba.usd_to_aud(date(2026, 11, 1))  # Sunday -> Friday's rate
    assert fx is not None
    assert fx.rate_date == date(2026, 10, 30)
    assert fx.aud_per_usd == (D(1) / D("0.6550")).quantize(D("0.000001"))


class Down:
    def usd_to_aud(self, day: date) -> FxRate | None:
        return None


def test_chained_fx_falls_back_and_caches(aws: Aws) -> None:
    calls = []

    class Counting:
        def usd_to_aud(self, day: date) -> FxRate:
            calls.append(day)
            return FxRate(day, day, D("1.5"), "rba-f11")

    chain = ChainedFx([Down(), Counting()], cache=aws.ledger)
    assert chain.usd_to_aud(date(2026, 11, 2)).source == "rba-f11"  # type: ignore[union-attr]
    assert chain.usd_to_aud(date(2026, 11, 2)).aud_per_usd == D("1.5")  # type: ignore[union-attr]
    assert len(calls) == 1


# ----------------------------------------------------------------- ledger
FILL = FillRecord(
    client_order_id="haa-202606-SPY-sell-r1",
    broker_order_id="b1",
    symbol="SPY",
    side=Side.SELL,
    filled_qty=D("3.5"),
    filled_avg_price=D("700.10"),
    filled_at=datetime(2026, 6, 30, 14, 30, tzinfo=UTC),  # 10:30 ET 30 Jun = 00:30 AEST 1 Jul
    fees_usd=D("0.03"),
)


def test_au_financial_year() -> None:
    assert au_fy(date(2026, 6, 30)) == 2026
    assert au_fy(date(2026, 7, 1)) == 2027


def test_trade_row_uses_sydney_contract_date_for_fy(aws: Aws) -> None:
    aws.ledger.fx = ChainedFx([FrankfurterFx(frankfurter_client("1.5"))])
    row = aws.ledger.trade_row(FILL).values
    assert row["trade_date_et"] == "2026-06-30"
    assert row["contract_date_sydney"] == "2026-07-01"
    assert row["au_fy"] == "2027"
    assert row["gross_usd"] == "2450.35"
    assert row["net_usd"] == "2450.32"
    assert row["gross_aud"] == "3675.53"
    assert row["fx_status"] == "OK"


def test_fx_outage_flags_pending_backfill_never_fails(aws: Aws) -> None:
    aws.ledger.fx = ChainedFx([Down()])
    assert aws.ledger.append_fills([FILL]) == 1
    body = aws.s3.get_object(Bucket=BUCKET, Key="ato-tax-ledger/FY2027/trades.csv")["Body"].read().decode()
    row = next(csv.DictReader(io.StringIO(body)))
    assert row["fx_status"] == "FX_PENDING_BACKFILL"
    assert row["gross_aud"] == ""
    assert row["gross_usd"] == "2450.35"


def test_ledger_dedupes_retries(aws: Aws) -> None:
    assert aws.ledger.append_fills([FILL]) == 1
    assert aws.ledger.append_fills([FILL]) == 0
    body = aws.s3.get_object(Bucket=BUCKET, Key="ato-tax-ledger/FY2027/trades.csv")["Body"].read().decode()
    assert len(list(csv.DictReader(io.StringIO(body)))) == 1


def test_immutable_objects_refuse_different_content(aws: Aws) -> None:
    aws.ledger.put_immutable("decisions/x.json", b"{}")
    aws.ledger.put_immutable("decisions/x.json", b"{}")  # identical: fine
    with pytest.raises(LedgerConflictError):
        aws.ledger.put_immutable("decisions/x.json", b'{"weights": "changed"}')


# --------------------------------------------------------------------- SSM
def test_ssm_kill_switch_roundtrip_and_validation(aws: Aws) -> None:
    assert aws.ssm.get_kill_switch() == "OFF"
    aws.ssm.set_kill_switch("halt")
    assert aws.ssm.get_kill_switch() == "HALT"
    with pytest.raises(ConfigError):
        aws.ssm.set_kill_switch("MAYBE")


def test_ssm_armed_defaults_to_no(aws: Aws) -> None:
    assert aws.ssm.get_armed() == "NO"


def test_ssm_credentials_never_printed(aws: Aws) -> None:
    creds = aws.ssm.get_alpaca_credentials()
    assert creds.api_key == "PKTESTKEY"
    assert "TESTSECRET" not in repr(creds)


# ------------------------------------------------------------------ config
def test_settings_default_to_paper_and_dry_run() -> None:
    s = Settings()
    assert s.trading_env.value == "paper"
    assert s.trading_mode == "paper"
    assert s.dry_run is True
    assert s.ssm_prefix == "/paper/trading-app"


def test_settings_secret_not_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APCA_API_SECRET_KEY", "VERYSECRET")
    assert "VERYSECRET" not in repr(Settings())


# ----------------------------------------------------------------- logging
def test_redact_masks_alpaca_headers_and_keys() -> None:
    text = "headers={'APCA-API-KEY-ID': 'PK123', 'APCA-API-SECRET-KEY': 'abc'} api_secret=xyz Bearer"
    masked = redact(text)
    for secret in ("PK123", "abc", "xyz"):
        assert secret not in masked


def test_json_formatter_outputs_masked_json() -> None:
    record = logging.makeLogRecord({"msg": "secret_key=%s", "args": ("hunter2",), "levelname": "INFO"})
    out = json.loads(JsonFormatter().format(record))
    assert "hunter2" not in out["message"]
