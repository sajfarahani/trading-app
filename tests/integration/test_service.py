from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from tests.conftest import BUCKET, Aws
from tests.fakes import FakeBroker, RecordingAlerter
from tests.helpers import growth_universe
from tests.integration.test_rebalancer import PRICES, FakeTime
from trading_app.audit.alerts import Severity
from trading_app.config import LIVE_TRADING_BASE_URL, Settings
from trading_app.domain.calendar import NEW_YORK, get_calendar
from trading_app.domain.models import AccountActivity, BarSeries, PlanStatus
from trading_app.errors import BadTickError, DataIntegrityError, TradingAppError
from trading_app.handlers.lambda_entry import dispatch
from trading_app.service import TradingService
from trading_app.state.ssm_config import SsmConfig
from trading_app.strategies.haa_balanced import HaaBalanced

D = Decimal
GROWTH = {
    "TIP": "0.004",
    "DBC": "0.030",
    "IWM": "0.025",
    "SPY": "0.020",
    "VEA": "0.015",
    "VWO": "0.010",
    "VNQ": "0.005",
    "IEF": "0.002",
    "TLT": "-0.010",
    "BIL": "0.003",
}
SIGNAL_TIME = datetime(2026, 10, 30, 16, 30, tzinfo=NEW_YORK).astimezone(UTC)
EXEC_TIME = datetime(2026, 11, 2, 9, 45, tzinfo=NEW_YORK).astimezone(UTC)
RECON_TIME = datetime(2026, 11, 2, 10, 30, tzinfo=NEW_YORK).astimezone(UTC)
HEALTH_TIME = datetime(2026, 11, 2, 16, 15, tzinfo=NEW_YORK).astimezone(UTC)


def make_service(
    aws: Aws,
    *,
    now: datetime,
    broker: FakeBroker | None = None,
    env: str = "paper",
    trading_mode: str = "paper",
    dry_run: bool = False,
) -> tuple[TradingService, FakeBroker, RecordingAlerter]:
    if broker is None:
        broker = FakeBroker(
            cash=D("400"), prices=PRICES, holdings={"TLT": D("50"), "VNQ": D("40"), "SPY": D("5")}
        )
    broker.bars = growth_universe(date(2026, 10, 30), GROWTH, end=date(2026, 11, 2))
    settings = Settings.model_validate(
        {
            "TRADING_ENV": env,
            "TRADING_MODE": trading_mode,
            "DRY_RUN": dry_run,
            "TABLE_NAME": "t",
            "BUCKET_NAME": BUCKET,
        }
    )
    alerter = RecordingAlerter()
    clock = FakeTime()
    ssm = aws.ssm if env == "paper" else SsmConfig(aws.ssm_client, "/live/trading-app")
    svc = TradingService(
        settings=settings,
        broker=broker,
        store=aws.store,
        ssm=ssm,
        ledger=aws.ledger,
        alerter=alerter,
        strategy=HaaBalanced(),
        calendar=get_calendar(),
        now=lambda: now,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    return svc, broker, alerter


def signal(aws: Aws) -> dict[str, Any]:
    svc, _, _ = make_service(aws, now=SIGNAL_TIME)
    return svc.generate_signal()


# ------------------------------------------------------------------ SIGNAL
def test_signal_noop_on_non_month_end(aws: Aws) -> None:
    svc, _, alerter = make_service(aws, now=datetime(2026, 10, 29, 20, 30, tzinfo=UTC))
    assert svc.generate_signal() == {"result": "NOOP", "reason": "NOT_MONTH_END_SESSION"}
    assert alerter.messages == []


def test_signal_creates_plan_snapshot_and_decision(aws: Aws) -> None:
    result = signal(aws)
    assert result["result"] == "PLAN_CREATED"
    assert result["weights"] == {"DBC": "0.25", "IWM": "0.25", "SPY": "0.25", "VEA": "0.25"}
    assert result["exec_date"] == "2026-11-02"
    plan = aws.store.get_plan("2026-10", "haa")
    assert plan is not None and plan.status is PlanStatus.PENDING_EXECUTION
    assert plan.s3_snapshot_uri.startswith(f"s3://{BUCKET}/bars/2026-10/")
    key = plan.s3_snapshot_uri.removeprefix(f"s3://{BUCKET}/")
    snapshot = json.loads(aws.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    assert set(snapshot["bars"]) == set(GROWTH)
    decision = aws.s3.get_object(Bucket=BUCKET, Key="decisions/2026-10/haa-2026-10-30.json")
    assert json.loads(decision["Body"].read())["mode"] == "OFFENSIVE"


def test_signal_is_idempotent(aws: Aws) -> None:
    signal(aws)
    assert signal(aws)["reason"] == "PLAN_EXISTS"


def test_signal_bad_tick_aborts_without_plan(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=SIGNAL_TIME)
    s = broker.bars["VWO"]
    closes = list(s.closes)
    idx = s.dates.index(date(2026, 9, 15))
    closes[idx] = closes[idx - 1] * D("0.70")
    broker.bars["VWO"] = BarSeries(s.symbol, s.dates, tuple(closes))
    with pytest.raises(BadTickError):
        svc.generate_signal()
    assert aws.store.get_plan("2026-10", "haa") is None


def test_signal_missing_today_bar_aborts(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=SIGNAL_TIME)
    s = broker.bars["TIP"].truncate(date(2026, 10, 29))
    broker.bars["TIP"] = s
    with pytest.raises(DataIntegrityError):
        svc.generate_signal()


# ----------------------------------------------------------------- EXECUTE
def test_execute_happy_path(aws: Aws) -> None:
    signal(aws)
    svc, broker, _ = make_service(aws, now=EXEC_TIME)
    result = svc.execute_rebalance()
    assert result["result"] == "COMPLETED"
    assert set(broker.holdings) == {"DBC", "IWM", "SPY", "VEA"}
    # Same-day re-invocation is a no-op.
    again, _, _ = make_service(aws, now=EXEC_TIME, broker=broker)
    assert again.execute_rebalance()["reason"] == "PLAN_COMPLETED"


def test_execute_noop_without_plan(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=EXEC_TIME)
    assert svc.execute_rebalance() == {"result": "NOOP", "reason": "NO_PLAN_FOR_TODAY"}
    assert broker.submit_calls == []


def test_execute_noop_on_wrong_day(aws: Aws) -> None:
    signal(aws)
    svc, broker, _ = make_service(aws, now=datetime(2026, 11, 3, 14, 45, tzinfo=UTC))
    assert svc.execute_rebalance()["result"] == "NOOP"
    assert broker.submit_calls == []


def test_kill_switch_halt_blocks_execution(aws: Aws) -> None:
    signal(aws)
    aws.ssm.set_kill_switch("HALT")
    svc, broker, alerter = make_service(aws, now=EXEC_TIME)
    result = svc.execute_rebalance()
    assert result == {
        "result": "HALTED",
        "reason": "KILL_SWITCH_ENGAGED",
        "detail": "kill switch is 'HALT'; trading blocked",
    }
    assert broker.submit_calls == []
    plan = aws.store.get_plan("2026-10", "haa")
    assert plan is not None and plan.status is PlanStatus.HALTED
    assert alerter.subjects(Severity.CRITICAL) == ["Rebalance 2026-10 HALTED"]


def test_missing_kill_switch_parameter_fails_closed(aws: Aws) -> None:
    signal(aws)
    aws.ssm_client.delete_parameter(Name="/paper/trading-app/config/kill_switch")
    svc, broker, _ = make_service(aws, now=EXEC_TIME)
    assert svc.execute_rebalance()["reason"] == "KILL_SWITCH_ENGAGED"
    assert broker.submit_calls == []


def test_drawdown_over_15pct_trips_ssm_kill_switch(aws: Aws, capsys: pytest.CaptureFixture[str]) -> None:
    signal(aws)
    svc, broker, alerter = make_service(aws, now=HEALTH_TIME)
    svc.daily_health()  # HWM = 12,000
    for s in broker.prices:
        broker.prices[s] *= D("0.80")  # 20% crash
    svc_exec, _, alerter = make_service(aws, now=EXEC_TIME, broker=broker)
    result = svc_exec.execute_rebalance()
    assert result["reason"] == "DRAWDOWN_CIRCUIT_BREAKER"
    assert aws.ssm.get_kill_switch() == "HALT"
    assert broker.submit_calls == []
    assert "Kill switch tripped (HALT)" in alerter.subjects(Severity.CRITICAL)
    metrics = [json.loads(line) for line in capsys.readouterr().out.splitlines() if "_aws" in line]
    assert any(m.get("KillSwitchTripped") == 1 for m in metrics)


def test_outside_execution_window_halts(aws: Aws) -> None:
    signal(aws)
    svc, broker, _ = make_service(aws, now=datetime(2026, 11, 2, 9, 31, tzinfo=NEW_YORK).astimezone(UTC))
    assert svc.execute_rebalance()["reason"] == "OUTSIDE_MARKET_WINDOW"
    assert broker.submit_calls == []


def test_dry_run_setting_places_no_orders(aws: Aws) -> None:
    signal(aws)
    svc, broker, _ = make_service(aws, now=EXEC_TIME, dry_run=True)
    result = svc.execute_rebalance()
    assert result["result"] == "DRY_RUN"
    assert result["orders"] > 0
    assert broker.submit_calls == []


# ------------------------------------------------------------ TRIPLE LOCK
def _live_plan(aws: Aws) -> None:
    plan_svc, _, _ = make_service(aws, now=SIGNAL_TIME)
    plan_svc.generate_signal()
    aws.ssm_client.put_parameter(Name="/live/trading-app/config/kill_switch", Value="OFF", Type="String")


def live_broker() -> FakeBroker:
    return FakeBroker(
        cash=D("400"),
        prices=PRICES,
        holdings={"TLT": D("50"), "VNQ": D("40"), "SPY": D("5")},
        paper=False,
        base_url=LIVE_TRADING_BASE_URL,
    )


@pytest.mark.parametrize(
    ("trading_mode", "armed"),
    [("paper", "YES"), ("live", None), ("live", "NO"), ("paper", None)],
)
def test_triple_lock_blocks_live_unless_all_flags_match(
    aws: Aws, trading_mode: str, armed: str | None
) -> None:
    _live_plan(aws)
    if armed is not None:
        aws.ssm_client.put_parameter(Name="/live/trading-app/config/armed", Value=armed, Type="String")
    svc, broker, _ = make_service(
        aws, now=EXEC_TIME, env="live", trading_mode=trading_mode, broker=live_broker()
    )
    assert svc.execute_rebalance()["reason"] == "LIVE_GUARD_BLOCKED"
    assert broker.submit_calls == []


def test_triple_lock_blocks_live_env_with_paper_adapter(aws: Aws) -> None:
    _live_plan(aws)
    aws.ssm_client.put_parameter(Name="/live/trading-app/config/armed", Value="YES", Type="String")
    svc, broker, _ = make_service(aws, now=EXEC_TIME, env="live", trading_mode="live")  # paper FakeBroker
    assert svc.execute_rebalance()["reason"] == "LIVE_GUARD_BLOCKED"
    assert broker.submit_calls == []


def test_triple_lock_allows_live_when_all_three_match(aws: Aws) -> None:
    _live_plan(aws)
    aws.ssm_client.put_parameter(Name="/live/trading-app/config/armed", Value="YES", Type="String")
    svc, broker, _ = make_service(aws, now=EXEC_TIME, env="live", trading_mode="live", broker=live_broker())
    assert svc.execute_rebalance()["result"] == "COMPLETED"
    assert broker.submit_calls


# ---------------------------------------------------------------- RECONCILE
def test_reconcile_ok_after_completed_rebalance(aws: Aws, capsys: pytest.CaptureFixture[str]) -> None:
    signal(aws)
    exec_svc, broker, _ = make_service(aws, now=EXEC_TIME)
    exec_svc.execute_rebalance()
    svc, _, _ = make_service(aws, now=RECON_TIME, broker=broker)
    result = svc.reconcile()
    assert result["result"] == "OK", result
    metrics = [json.loads(line) for line in capsys.readouterr().out.splitlines() if "_aws" in line]
    assert any(m.get("ReconciliationMismatch") == 0 for m in metrics)


def test_reconcile_flags_plan_still_pending(aws: Aws) -> None:
    signal(aws)
    svc, _, alerter = make_service(aws, now=RECON_TIME)
    result = svc.reconcile()
    assert result["result"] == "MISMATCH"
    assert "Reconciliation mismatch" in alerter.subjects(Severity.WARNING)


def test_reconcile_flags_position_drift(aws: Aws) -> None:
    signal(aws)
    exec_svc, broker, _ = make_service(aws, now=EXEC_TIME)
    exec_svc.execute_rebalance()
    broker.holdings["SPY"] *= 2  # someone traded manually
    svc, _, _ = make_service(aws, now=RECON_TIME, broker=broker)
    result = svc.reconcile()
    assert result["result"] == "MISMATCH"
    assert any("SPY" in p for p in result["problems"])


def test_reconcile_writes_dividends_to_income_ledger(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=RECON_TIME)
    broker.activities = [
        AccountActivity("a1", "DIV", date(2026, 10, 30), D("12.34"), "SPY", D("5"), D("2.468")),
        AccountActivity("a2", "DIVNRA", date(2026, 10, 30), D("-1.85"), "SPY"),
        AccountActivity("a3", "CSD", date(2026, 10, 30), D("5000")),  # deposit: not income
    ]
    assert svc.reconcile()["income_rows"] == 2
    assert svc.reconcile()["income_rows"] == 0  # de-duplicated on rerun
    body = aws.s3.get_object(Bucket=BUCKET, Key="ato-tax-ledger/FY2027/income.csv")["Body"].read().decode()
    rows = list(csv.DictReader(io.StringIO(body)))
    assert [r["activity_type"] for r in rows] == ["DIV", "DIVNRA"]
    assert rows[0]["fx_status"] == "FX_PENDING_BACKFILL"  # no FX provider configured


# ------------------------------------------------------------ DAILY HEALTH
def test_daily_health_snapshot_and_hwm(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=HEALTH_TIME)
    result = svc.daily_health()
    assert result["equity"] == str(broker.equity())
    state = aws.store.get_system_state()
    assert state is not None and state.high_water_mark_usd == broker.equity()
    snap = aws.store._table.get_item(Key={"pk": "EQUITY#2026-11-02", "sk": "EOD"})["Item"]
    assert snap["equity_usd"] == broker.equity()


def test_first_health_check_after_funding_does_not_trip(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=HEALTH_TIME)
    broker.activities = [AccountActivity("d1", "CSD", date(2026, 11, 2), broker.equity())]  # initial funding
    result = svc.daily_health()
    assert D(result["drawdown"]) == 0
    assert result["high_water_mark"] == str(broker.equity())
    assert aws.ssm.get_kill_switch() == "OFF"


def test_withdrawal_does_not_trip_drawdown(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=HEALTH_TIME)
    svc.daily_health()
    broker.cash -= D("400")
    broker.holdings["TLT"] -= D("30")  # 2,700 of TLT sold and withdrawn
    broker.activities = [AccountActivity("w1", "CSW", date(2026, 11, 3), D("-3100"))]
    svc2, _, _ = make_service(aws, now=datetime(2026, 11, 3, 21, 15, tzinfo=UTC), broker=broker)
    result = svc2.daily_health()
    assert D(result["drawdown"]) == 0
    assert result["kill_switch"] == "OFF"
    assert svc2.daily_health()["net_flows"] == "0"  # the flow is only counted once


def test_daily_health_trips_kill_switch_on_drawdown(aws: Aws) -> None:
    svc, broker, _ = make_service(aws, now=HEALTH_TIME)
    svc.daily_health()
    for s in broker.prices:
        broker.prices[s] *= D("0.84")
    svc2, _, alerter = make_service(aws, now=datetime(2026, 11, 3, 21, 15, tzinfo=UTC), broker=broker)
    result = svc2.daily_health()
    assert result["kill_switch"] == "HALT"
    assert aws.ssm.get_kill_switch() == "HALT"
    assert alerter.subjects(Severity.CRITICAL) == ["Kill switch tripped (HALT)"]


def test_health_noop_on_holiday(aws: Aws) -> None:
    svc, _, _ = make_service(aws, now=datetime(2026, 11, 26, 21, 15, tzinfo=UTC))
    assert svc.daily_health()["reason"] == "NOT_A_SESSION"


# ------------------------------------------------------------------ ROUTER
def test_dispatch_routes_and_rejects_unknown(aws: Aws) -> None:
    svc, _, _ = make_service(aws, now=datetime(2026, 10, 29, 20, 30, tzinfo=UTC))
    assert dispatch(svc, {"action": "SIGNAL_GENERATE"})["action"] == "SIGNAL_GENERATE"
    with pytest.raises(TradingAppError):
        dispatch(svc, {"action": "BUY_EVERYTHING"})
