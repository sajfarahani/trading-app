from __future__ import annotations

import csv
import io
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from tests.conftest import BUCKET, Aws
from tests.fakes import FakeBroker, RecordingAlerter
from trading_app.audit.alerts import Severity
from trading_app.audit.fx import FxRate
from trading_app.config import HAA_UNIVERSE
from trading_app.domain.models import (
    AllocationMode,
    OrderState,
    OrderStatus,
    PlannedOrder,
    PlanStatus,
    RebalancePlan,
    Side,
)
from trading_app.errors import BrokerError, CashLimitError
from trading_app.execution.rebalancer import (
    Rebalancer,
    buy_limit,
    client_order_id,
    plan_buys,
    sell_limit,
)

D = Decimal
PRICES = {
    "SPY": D("700"),
    "IWM": D("250"),
    "VEA": D("55"),
    "DBC": D("22"),
    "TLT": D("90"),
    "VNQ": D("90"),
    "BIL": D("91.5"),
    "IEF": D("95"),
    "VWO": D("48"),
    "TIP": D("110"),
    "AAPL": D("250"),
}
TARGET = {"DBC": D("0.25"), "IWM": D("0.25"), "SPY": D("0.25"), "VEA": D("0.25")}


class FakeTime:
    def __init__(self) -> None:
        self.t = 0.0

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def monotonic(self) -> float:
        return self.t


class StaticFx:
    def usd_to_aud(self, day: date) -> FxRate:
        return FxRate(day, day, D("1.5250"), "test")


def make_plan(**kw: object) -> RebalancePlan:
    base = RebalancePlan(
        plan_ym="2026-10",
        strategy_id="haa",
        as_of_date=date(2026, 10, 30),
        exec_date=date(2026, 11, 2),
        status=PlanStatus.PENDING_EXECUTION,
        target_weights=TARGET,
        mode=AllocationMode.OFFENSIVE,
        safe_asset="BIL",
        canary_score=D("0.01"),
        scores_json="{}",
        s3_snapshot_uri="s3://x/y",
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def make_broker(**kw: object) -> FakeBroker:
    holdings = {"TLT": D("50"), "VNQ": D("40"), "SPY": D("5")}
    return FakeBroker(cash=D("400"), prices=PRICES, holdings=holdings, **kw)  # type: ignore[arg-type]


def make_rebalancer(
    aws: Aws, broker: FakeBroker, *, dry_run: bool = False, ledger: bool = True
) -> tuple[Rebalancer, RecordingAlerter, FakeTime]:
    alerter = RecordingAlerter()
    clock = FakeTime()
    if ledger:
        aws.ledger.fx = StaticFx()
    reb = Rebalancer(
        broker=broker,
        store=aws.store,
        alerter=alerter,
        universe=HAA_UNIVERSE,
        ledger=aws.ledger if ledger else None,
        dry_run=dry_run,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    return reb, alerter, clock


def test_client_order_id_format() -> None:
    coid = client_order_id("haa", make_plan(), "SPY", Side.BUY)
    assert coid == "haa-202610-SPY-buy-r1"
    assert len(coid) <= 48


def test_collars_round_to_whole_cents_in_the_marketable_direction() -> None:
    assert sell_limit(D("100.00")) == D("99.70")
    assert sell_limit(D("55.555")) == D("55.38")  # 55.388... floored
    assert buy_limit(D("100.00")) == D("100.30")
    assert buy_limit(D("55.555")) == D("55.73")  # 55.7216... ceiled
    assert buy_limit(D("55.555")).as_tuple().exponent == -2


def test_full_rebalance_sells_fill_before_any_buy(aws: Aws) -> None:
    broker = make_broker()
    aws.store.create_plan(make_plan())
    reb, alerter, _ = make_rebalancer(aws, broker)
    report = reb.execute(make_plan())

    assert report.status is PlanStatus.COMPLETED
    first_buy = next(i for i, e in enumerate(broker.events) if e.startswith("submit buy"))
    last_sell_fill = max(i for i, e in enumerate(broker.events) if e.startswith("fill sell"))
    assert last_sell_fill < first_buy
    assert set(broker.holdings) == {"SPY", "IWM", "VEA", "DBC"}
    assert broker.cash >= 0
    equity = broker.equity()
    for symbol in TARGET:
        weight = broker.holdings[symbol] * PRICES[symbol] / equity
        assert abs(weight - D("0.25")) < D("0.01")
    stored = aws.store.get_plan("2026-10", "haa")
    assert stored is not None and stored.status is PlanStatus.COMPLETED
    assert alerter.subjects(Severity.INFO) == ["Rebalance 2026-10 COMPLETED"]


def test_every_order_is_a_day_limit_with_whitelisted_symbol(aws: Aws) -> None:
    broker = make_broker()
    reb, _, _ = make_rebalancer(aws, broker)
    reb.execute(make_plan())
    for coid, symbol, side, qty, limit in broker.submit_calls:
        assert coid == f"haa-202610-{symbol}-{side.value}-r1"
        assert symbol in HAA_UNIVERSE
        assert limit == limit.quantize(D("0.01"))
        assert qty == qty.quantize(D("0.0001"))


def test_duplicate_invocation_produces_zero_duplicate_orders(aws: Aws) -> None:
    broker = make_broker()
    broker.fill_mode = {s: "none" for s in PRICES}  # orders accepted, not yet filled

    class LambdaTimeoutError(Exception):
        pass

    def crash(_: float) -> None:
        raise LambdaTimeoutError

    reb, _, _ = make_rebalancer(aws, broker)
    reb._sleep = crash  # first invocation dies while polling the sells
    with pytest.raises(LambdaTimeoutError):
        reb.execute(make_plan())
    first_submits = list(broker.submit_calls)
    assert len(first_submits) == 3  # TLT, VNQ, SPY sells

    # Retry (EventBridge retry / manual re-invoke): orders now fill.
    broker.fill_mode = {}
    reb2, _, _ = make_rebalancer(aws, broker)
    reb2.execute(make_plan())
    coids = [c[0] for c in broker.submit_calls]
    assert len(coids) == len(set(coids)), "a client_order_id was submitted twice"
    sells = [c for c in broker.submit_calls if c[2] is Side.SELL]
    assert len(sells) == 3


def test_second_full_run_is_a_noop_once_completed(aws: Aws) -> None:
    broker = make_broker()
    aws.store.create_plan(make_plan())
    reb, _, _ = make_rebalancer(aws, broker)
    reb.execute(make_plan())
    n = len(broker.submit_calls)
    stored = aws.store.get_plan("2026-10", "haa")
    assert stored is not None
    report = reb.execute(stored)
    assert report.status is None
    assert len(broker.submit_calls) == n


def test_lost_submit_response_is_adopted_not_resubmitted(aws: Aws) -> None:
    broker = make_broker()
    reb, _, _ = make_rebalancer(aws, broker)
    order = PlannedOrder("haa-202610-TLT-sell-r1", "TLT", Side.SELL, D("50"), D("89.73"))
    original_submit = broker.submit_limit_order

    def submit_then_timeout(**kw: object) -> OrderState:
        original_submit(**kw)  # type: ignore[arg-type]
        raise BrokerError("alpaca submit_order failed: ReadTimeout")

    broker.submit_limit_order = submit_then_timeout  # type: ignore[method-assign]
    with pytest.raises(BrokerError):
        reb.place_idempotent(order, make_plan())
    broker.submit_limit_order = original_submit  # type: ignore[method-assign]
    state = reb.place_idempotent(order, make_plan())
    assert state.client_order_id == order.client_order_id
    assert len(broker.submit_calls) == 1


def test_stale_lock_with_broker_404_submits_exactly_once(aws: Aws) -> None:
    broker = make_broker()
    reb, _, _ = make_rebalancer(aws, broker)
    order = PlannedOrder("haa-202610-TLT-sell-r1", "TLT", Side.SELL, D("50"), D("89.73"))
    assert aws.store.acquire_order_lock(order, "2026-10")  # crashed before reaching broker
    reb.place_idempotent(order, make_plan())
    reb.place_idempotent(order, make_plan())
    assert len(broker.submit_calls) == 1


def test_broker_lookup_error_aborts_without_submitting(aws: Aws) -> None:
    broker = make_broker()
    broker.lookup_error = BrokerError("alpaca get_order_by_client_id failed: HTTP 503")
    reb, _, _ = make_rebalancer(aws, broker)
    with pytest.raises(BrokerError):
        reb.execute(make_plan())
    assert broker.submit_calls == []


def test_partial_sell_fill_halts_buys(aws: Aws) -> None:
    broker = make_broker()
    broker.fill_mode = {"VNQ": "partial"}
    aws.store.create_plan(make_plan())
    reb, alerter, _ = make_rebalancer(aws, broker)
    report = reb.execute(make_plan())
    assert report.status is PlanStatus.PARTIAL_ATTENTION_REQUIRED
    assert not any(side is Side.BUY for _, _, side, _, _ in broker.submit_calls)
    stored = aws.store.get_plan("2026-10", "haa")
    assert stored is not None and stored.status is PlanStatus.PARTIAL_ATTENTION_REQUIRED
    assert "buys skipped" in stored.status_reason
    assert alerter.subjects(Severity.CRITICAL)


def test_unfilled_sell_is_cancelled_after_120s_and_halts(aws: Aws) -> None:
    broker = make_broker()
    broker.fill_mode = {"TLT": "none"}
    reb, _, clock = make_rebalancer(aws, broker)
    report = reb.execute(make_plan())
    assert report.status is PlanStatus.PARTIAL_ATTENTION_REQUIRED
    assert clock.t >= 120
    tlt = broker.orders["haa-202610-TLT-sell-r1"]
    assert tlt.status is OrderStatus.CANCELED
    assert not any(side is Side.BUY for _, _, side, _, _ in broker.submit_calls)


def test_rejected_buy_marks_partial(aws: Aws) -> None:
    broker = make_broker()
    broker.fill_mode = {"IWM": "reject"}
    reb, _, _ = make_rebalancer(aws, broker)
    report = reb.execute(make_plan())
    assert report.status is PlanStatus.PARTIAL_ATTENTION_REQUIRED


def test_dry_run_places_nothing_and_takes_no_locks(aws: Aws) -> None:
    broker = make_broker()
    aws.store.create_plan(make_plan())
    reb, _, _ = make_rebalancer(aws, broker, dry_run=True)
    report = reb.execute(make_plan())
    assert broker.submit_calls == []
    assert report.planned, "dry run should still show the planned orders"
    assert {o.side for o in report.planned} == {Side.SELL, Side.BUY}
    assert aws.store.order_records_for_plan("2026-10") == []
    stored = aws.store.get_plan("2026-10", "haa")
    assert stored is not None and stored.status is PlanStatus.PENDING_EXECUTION


def test_stale_external_orders_cancelled_first(aws: Aws) -> None:
    broker = make_broker()
    stale = OrderState("manual-1", "ext-1", "SPY", Side.BUY, D("1"), D("1"), OrderStatus.NEW)
    broker.open_external = [stale]
    reb, _, _ = make_rebalancer(aws, broker)
    reb.execute(make_plan())
    assert broker.cancelled[0] == "ext-1"


def test_non_universe_positions_are_left_alone(aws: Aws) -> None:
    broker = make_broker()
    broker.holdings["AAPL"] = D("2")
    reb, _, _ = make_rebalancer(aws, broker)
    reb.execute(make_plan())
    assert broker.holdings["AAPL"] == D("2")
    assert not any(sym == "AAPL" for _, sym, _, _, _ in broker.submit_calls)


def test_drift_band_skips_small_adjustments(aws: Aws) -> None:
    # Already at target except tiny drift: no orders.
    holdings = {
        s: (D("100000") * D("0.995") * w / PRICES[s]).quantize(D("0.0001")) for s, w in TARGET.items()
    }
    holdings["SPY"] += D("0.05")  # +$35 drift
    broker = FakeBroker(cash=D("500"), prices=PRICES, holdings=holdings)
    reb, _, _ = make_rebalancer(aws, broker)
    report = reb.execute(make_plan())
    assert broker.submit_calls == []
    assert report.status is PlanStatus.COMPLETED


def test_buys_scaled_to_995pct_of_available_cash() -> None:
    plan = make_plan()
    from trading_app.domain.models import AccountSnapshot, Quote

    account = AccountSnapshot(equity=D("10000"), cash=D("5000"), buying_power=D("20000"))  # margin bp ignored
    quotes = {s: Quote(s, PRICES[s] - D("0.01"), PRICES[s] + D("0.01"), None) for s in TARGET}  # type: ignore[arg-type]
    buys = plan_buys(plan, TARGET, {}, account, quotes)
    total = sum((o.max_notional for o in buys), D(0))
    assert total <= D("5000") * D("0.995")
    assert total > D("4900")


def test_cash_gate_blocks_overspend(aws: Aws) -> None:
    broker = make_broker()
    reb, _, _ = make_rebalancer(aws, broker)
    import trading_app.execution.rebalancer as mod

    original = mod.plan_buys

    def greedy(*a: object, **k: object) -> list[PlannedOrder]:
        # under the 1.05x turnover cap but above 99.5% of post-sale cash
        return [PlannedOrder("haa-202610-SPY-buy-r1", "SPY", Side.BUY, D("17"), D("702.11"))]

    mod.plan_buys = greedy
    try:
        with pytest.raises(CashLimitError):
            reb.execute(make_plan())
    finally:
        mod.plan_buys = original
    assert not any(side is Side.BUY for _, _, side, _, _ in broker.submit_calls)


def test_fills_written_to_dynamo_and_ato_ledger(aws: Aws) -> None:
    broker = make_broker()
    reb, _, _ = make_rebalancer(aws, broker)
    report = reb.execute(make_plan())
    records = aws.store.order_records_for_plan("2026-10")
    assert len(records) == len(broker.submit_calls)
    assert all(r["status"] == "filled" for r in records)
    body = aws.s3.get_object(Bucket=BUCKET, Key="ato-tax-ledger/FY2027/trades.csv")["Body"].read().decode()
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == len(report.fills)
    tlt = next(r for r in rows if r["symbol"] == "TLT")
    assert tlt["side"] == "sell"
    assert D(tlt["gross_usd"]) == D("4500.00")
    assert tlt["aud_per_usd"] == "1.5250"
    assert D(tlt["gross_aud"]) == D("6862.50")
    assert tlt["fx_status"] == "OK"
    assert tlt["au_fy"] == "2027"
