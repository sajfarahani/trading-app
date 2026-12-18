from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from tests.fakes import FakeBroker
from tests.helpers import growth_universe
from tests.integration.test_rebalancer import PRICES
from tests.unit.test_backtester import random_frame
from trading_app.cli import ReadOnlyBroker, dry_run_signal, latest_completed_month_end, main
from trading_app.config import LIVE_TRADING_BASE_URL
from trading_app.domain.calendar import get_calendar
from trading_app.domain.models import Side
from trading_app.errors import ConfigError, TradingAppError

D = Decimal
cal = get_calendar()
GROWTH = {
    "TIP": "0.004", "DBC": "0.030", "IWM": "0.025", "SPY": "0.020", "VEA": "0.015",
    "VWO": "0.010", "VNQ": "0.005", "IEF": "0.002", "TLT": "-0.010", "BIL": "0.003",
}  # fmt: skip


def test_latest_completed_month_end() -> None:
    assert latest_completed_month_end(datetime(2026, 12, 18, 15, tzinfo=UTC), cal) == date(2026, 11, 30)
    # On the month-end day itself, only after close + 20 minutes (16:20 ET = 21:20 UTC in winter).
    assert latest_completed_month_end(datetime(2026, 11, 30, 21, 19, tzinfo=UTC), cal) == date(2026, 10, 30)
    assert latest_completed_month_end(datetime(2026, 11, 30, 21, 21, tzinfo=UTC), cal) == date(2026, 11, 30)


def fake_paper() -> FakeBroker:
    broker = FakeBroker(cash=D("12000"), prices=PRICES)
    broker.bars = growth_universe(date(2026, 10, 30), GROWTH)
    return broker


def test_dry_run_signal_places_zero_orders() -> None:
    broker = fake_paper()
    result = dry_run_signal(
        ReadOnlyBroker(broker),
        strategy_id="haa",
        tbill="BIL",
        as_of=date(2026, 10, 30),
        now=datetime(2026, 12, 18, tzinfo=UTC),
        calendar=cal,
    )
    assert result["weights"] == {"DBC": "0.25", "IWM": "0.25", "SPY": "0.25", "VEA": "0.25"}
    orders = result["orders_if_executed_now"]
    assert isinstance(orders, list)
    assert {o["symbol"] for o in orders} == {"DBC", "IWM", "SPY", "VEA"}
    assert broker.submit_calls == []


def test_dry_run_signal_refuses_live_broker() -> None:
    live = FakeBroker(cash=D(1), prices=PRICES, paper=False, base_url=LIVE_TRADING_BASE_URL)
    with pytest.raises(ConfigError):
        dry_run_signal(live, strategy_id="haa", tbill="BIL", as_of=None, now=datetime.now(UTC), calendar=cal)


def test_read_only_broker_blocks_mutations() -> None:
    ro = ReadOnlyBroker(fake_paper())
    with pytest.raises(TradingAppError):
        ro.submit_limit_order(client_order_id="x", symbol="SPY", side=Side.BUY, qty=D(1), limit_price=D(1))
    with pytest.raises(TradingAppError):
        ro.cancel_order("x")


def test_dry_run_signal_requires_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["dry-run-signal"]) == 1
    assert "APCA_API_KEY_ID" in capsys.readouterr().err


def test_live_kill_switch_reset_requires_confirmation(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["kill-switch-reset", "--env", "live"]) == 2
    assert "--confirm-live" in capsys.readouterr().err


def test_backtest_command_writes_report(tmp_path: Path) -> None:
    frame = random_frame("2018-01-01", "2021-12-31")
    data = tmp_path / "prices.csv"
    long = (
        frame.close.rename_axis("date")
        .reset_index()
        .melt(id_vars="date", var_name="symbol", value_name="close")
    )
    long.to_csv(data, index=False)
    out = tmp_path / "report.md"
    assert main(["backtest", "--data", str(data), "--out", str(out)]) == 0
    assert "Friction sensitivity" in out.read_text()
