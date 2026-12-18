"""Two-phase, sells-first rebalance orchestrator (SPEC.md section 5).

1. Skip unless the plan is ``PENDING_EXECUTION`` (idempotent no-op otherwise).
2. Cancel stale open orders for universe symbols (not this plan's own orders).
3. Phase A: sells. Lock in DynamoDB, verify with Alpaca by client_order_id,
   submit collared DAY limit orders, poll to a terminal status. Any sell that
   does not fill completely stops the run before buys.
4. Phase B: refresh cash, size buys within 99.5% of available cash, submit,
   poll to terminal.
5. Record fills in DynamoDB and the ATO ledger; publish an SNS summary.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from trading_app.audit.alerts import Alerter, Severity
from trading_app.audit.s3_ledger import S3Ledger
from trading_app.broker.base import BrokerAdapter
from trading_app.config import (
    BUY_COLLAR,
    CASH_BUFFER,
    CENT,
    DRIFT_BAND,
    MAX_ORDERS_PER_RUN,
    MIN_DRIFT_NOTIONAL,
    MIN_ORDER_NOTIONAL,
    ORDER_POLL_INTERVAL_SECONDS,
    ORDER_POLL_TIMEOUT_SECONDS,
    QTY_DECIMALS,
    SELL_COLLAR,
)
from trading_app.domain.models import (
    ZERO,
    AccountSnapshot,
    FillRecord,
    OrderState,
    PlannedOrder,
    PlanStatus,
    Position,
    Quote,
    RebalancePlan,
    Side,
)
from trading_app.errors import BrokerError, OrderCapError, TradingAppError
from trading_app.risk import gates
from trading_app.state.dynamo_store import DynamoStore

logger = logging.getLogger(__name__)
MAX_CLIENT_ORDER_ID = 48


def client_order_id(strategy_id: str, plan: RebalancePlan, symbol: str, side: Side) -> str:
    coid = f"{strategy_id}-{plan.ym_compact}-{symbol}-{side.value}-r{plan.attempt}"
    if len(coid) > MAX_CLIENT_ORDER_ID:
        raise TradingAppError(f"client_order_id too long: {coid}")
    return coid


def sell_limit(bid: Decimal) -> Decimal:
    return (bid * SELL_COLLAR).quantize(CENT, rounding=ROUND_DOWN)


def buy_limit(ask: Decimal) -> Decimal:
    return (ask * BUY_COLLAR).quantize(CENT, rounding=ROUND_UP)


def floor_qty(qty: Decimal) -> Decimal:
    return qty.quantize(QTY_DECIMALS, rounding=ROUND_DOWN)


def _within_drift_band(current: Decimal, target: Decimal, equity: Decimal) -> bool:
    if equity <= 0:
        return False
    return abs(current / equity - target / equity) < DRIFT_BAND and abs(target - current) < MIN_DRIFT_NOTIONAL


def plan_sells(
    plan: RebalancePlan,
    weights: Mapping[str, Decimal],
    positions: Mapping[str, Position],
    equity: Decimal,
    quotes: Mapping[str, Quote],
    universe: Iterable[str],
) -> list[PlannedOrder]:
    orders: list[PlannedOrder] = []
    for symbol in sorted(set(universe) & set(positions)):
        pos = positions[symbol]
        if pos.qty <= 0:
            continue
        weight = weights.get(symbol, ZERO)
        target = equity * CASH_BUFFER * weight
        current = pos.market_value
        bid = quotes[symbol].bid
        limit = sell_limit(bid)
        if weight == 0:
            qty = pos.qty  # full exit, fractional allowed
            if current < MIN_ORDER_NOTIONAL:
                logger.info("skip dust exit %s (%s USD)", symbol, current)
                continue
        else:
            if current <= target or _within_drift_band(current, target, equity):
                continue
            qty = min(floor_qty((current - target) / bid), pos.qty)
            if qty * bid < MIN_ORDER_NOTIONAL:
                continue
        if qty <= 0:
            continue
        orders.append(
            PlannedOrder(
                client_order_id(plan.strategy_id, plan, symbol, Side.SELL), symbol, Side.SELL, qty, limit
            )
        )
    return orders


def plan_buys(
    plan: RebalancePlan,
    weights: Mapping[str, Decimal],
    positions: Mapping[str, Position],
    account: AccountSnapshot,
    quotes: Mapping[str, Quote],
) -> list[PlannedOrder]:
    wanted: dict[str, Decimal] = {}
    for symbol, weight in sorted(weights.items()):
        target = account.equity * CASH_BUFFER * weight
        pos = positions.get(symbol)
        current = pos.market_value if pos and pos.qty > 0 else ZERO
        if current >= target:
            continue
        if current > 0 and _within_drift_band(current, target, account.equity):
            continue
        need = target - current
        if need < MIN_ORDER_NOTIONAL:
            continue
        wanted[symbol] = need
    budget = account.available_cash * CASH_BUFFER
    total = sum(wanted.values(), ZERO)
    scale = min(Decimal(1), budget / total) if total > 0 else Decimal(1)
    orders: list[PlannedOrder] = []
    for symbol, notional in wanted.items():
        limit = buy_limit(quotes[symbol].ask)
        qty = floor_qty(notional * scale / limit)
        if qty <= 0 or qty * limit < MIN_ORDER_NOTIONAL:
            continue
        orders.append(
            PlannedOrder(
                client_order_id(plan.strategy_id, plan, symbol, Side.BUY), symbol, Side.BUY, qty, limit
            )
        )
    return orders


def preview_orders(
    broker: BrokerAdapter, plan: RebalancePlan, universe: frozenset[str]
) -> list[PlannedOrder]:
    """Read-only: the orders a live run would place right now (sell fills estimated at limit)."""
    account = broker.get_account()
    positions = broker.get_positions()
    weights = dict(plan.target_weights)
    gates.check_symbols(weights)
    held = {s for s, p in positions.items() if s in universe and p.qty != 0}
    quotes = {s: broker.get_latest_quote(s) for s in sorted(held | set(weights))}
    sells = plan_sells(plan, weights, positions, account.equity, quotes, universe)
    buys = plan_buys(plan, weights, positions, _after_sells(account, sells), quotes)
    orders = sells + buys
    gates.check_pre_trade(orders, positions, account.equity)
    return orders


@dataclass
class ExecutionReport:
    plan_ym: str
    status: PlanStatus | None
    dry_run: bool
    planned: list[PlannedOrder] = field(default_factory=list)
    final_states: list[OrderState] = field(default_factory=list)
    fills: list[FillRecord] = field(default_factory=list)
    message: str = ""

    def summary(self) -> str:
        lines = [
            f"Plan {self.plan_ym}: {self.status.value if self.status else 'NO-OP'} {self.message}".strip()
        ]
        for o in self.planned:
            lines.append(f"  planned {o.side.value:4} {o.symbol:5} qty={o.qty} limit={o.limit_price}")
        for s in self.final_states:
            fill = f"{s.filled_qty}/{s.qty} @ {s.filled_avg_price}"
            lines.append(f"  {s.client_order_id}: {s.status.value} filled {fill}")
        return "\n".join(lines)


class Rebalancer:
    def __init__(
        self,
        *,
        broker: BrokerAdapter,
        store: DynamoStore,
        alerter: Alerter,
        universe: frozenset[str],
        ledger: S3Ledger | None = None,
        dry_run: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        poll_interval: float = ORDER_POLL_INTERVAL_SECONDS,
        poll_timeout: float = ORDER_POLL_TIMEOUT_SECONDS,
    ) -> None:
        self.broker = broker
        self.store = store
        self.alerter = alerter
        self.universe = universe
        self.ledger = ledger
        self.dry_run = dry_run
        self._sleep = sleep
        self._monotonic = monotonic
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout

    # ---------------------------------------------------------------- helpers
    def _quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        return {s: self.broker.get_latest_quote(s) for s in sorted(set(symbols))}

    def _own_prefix(self, plan: RebalancePlan) -> str:
        return f"{plan.strategy_id}-{plan.ym_compact}-"

    def cancel_stale_orders(self, plan: RebalancePlan) -> None:
        own = self._own_prefix(plan)
        stale = [
            o
            for o in self.broker.list_open_orders(sorted(self.universe))
            if not o.client_order_id.startswith(own)
        ]
        if not stale:
            return
        if self.dry_run:
            logger.info("dry run: would cancel %d stale orders", len(stale))
            return
        for order in stale:
            if order.broker_order_id:
                self.broker.cancel_order(order.broker_order_id)
        deadline = self._monotonic() + 30
        stale_ids = {o.broker_order_id for o in stale}
        while True:
            still_open = [
                o
                for o in self.broker.list_open_orders(sorted(self.universe))
                if o.broker_order_id in stale_ids
            ]
            if not still_open:
                return
            if self._monotonic() >= deadline:
                raise BrokerError(f"stale orders did not cancel: {[o.client_order_id for o in still_open]}")
            self._sleep(1)

    def place_idempotent(self, order: PlannedOrder, plan: RebalancePlan) -> OrderState:
        acquired = self.store.acquire_order_lock(order, plan.plan_ym)
        existing = self.broker.get_order_by_client_id(order.client_order_id)  # raises unless 404
        if existing is not None:
            logger.warning("adopting existing broker order %s (no resubmission)", order.client_order_id)
            self.store.record_order_state(existing)
            return existing
        if not acquired:
            logger.warning(
                "lock for %s exists but broker reports 404; prior attempt never reached the broker",
                order.client_order_id,
            )
        state = self.broker.submit_limit_order(
            client_order_id=order.client_order_id,
            symbol=order.symbol,
            side=order.side,
            qty=order.qty,
            limit_price=order.limit_price,
        )
        self.store.record_order_state(state)
        return state

    def poll_to_terminal(self, states: Sequence[OrderState]) -> list[OrderState]:
        current = {s.client_order_id: s for s in states}
        deadline = self._monotonic() + self._poll_timeout
        while True:
            pending = [s for s in current.values() if not s.status.is_terminal]
            if not pending:
                break
            if self._monotonic() >= deadline:
                for s in pending:
                    logger.warning("order %s not terminal after timeout; cancelling", s.client_order_id)
                    if s.broker_order_id:
                        try:
                            self.broker.cancel_order(s.broker_order_id)
                        except BrokerError:
                            logger.exception("cancel failed for %s", s.client_order_id)
                        current[s.client_order_id] = self.broker.get_order(s.broker_order_id)
                break
            self._sleep(self._poll_interval)
            for s in pending:
                if s.broker_order_id:
                    current[s.client_order_id] = self.broker.get_order(s.broker_order_id)
        for s in current.values():
            self.store.record_order_state(s)
        return list(current.values())

    def _fills(self, states: Iterable[OrderState]) -> list[FillRecord]:
        fills = []
        for s in states:
            if s.filled_qty > 0 and s.filled_avg_price is not None and s.broker_order_id:
                fills.append(
                    FillRecord(
                        client_order_id=s.client_order_id,
                        broker_order_id=s.broker_order_id,
                        symbol=s.symbol,
                        side=s.side,
                        filled_qty=s.filled_qty,
                        filled_avg_price=s.filled_avg_price,
                        filled_at=s.filled_at or datetime.now(UTC),
                    )
                )
        return fills

    def _ledger(self, fills: Sequence[FillRecord]) -> None:
        if not fills or self.ledger is None:
            return
        try:
            self.ledger.append_fills(fills)
        except Exception as exc:  # never fail reconciliation over the ledger
            logger.exception("ATO ledger append failed")
            self.alerter.publish(
                Severity.WARNING, "ATO ledger append failed", f"{type(exc).__name__}; fills are in DynamoDB"
            )

    def _finish(
        self, report: ExecutionReport, plan: RebalancePlan, status: PlanStatus, reason: str
    ) -> ExecutionReport:
        self.store.update_plan_status(plan, status, reason)
        report.status = status
        report.message = reason
        self._ledger(report.fills)
        severity = Severity.INFO if status is PlanStatus.COMPLETED else Severity.CRITICAL
        self.alerter.publish(severity, f"Rebalance {plan.plan_ym} {status.value}", report.summary())
        return report

    # -------------------------------------------------------------- execute
    def execute(self, plan: RebalancePlan) -> ExecutionReport:
        report = ExecutionReport(plan.plan_ym, None, self.dry_run)
        if plan.status is not PlanStatus.PENDING_EXECUTION:
            report.message = f"plan status {plan.status.value}; nothing to do"
            return report

        self.cancel_stale_orders(plan)
        if self.dry_run:
            report.planned = preview_orders(self.broker, plan, self.universe)
            report.message = "dry run: no orders submitted"
            return report

        account = self.broker.get_account()
        if account.trading_blocked or account.account_blocked:
            raise TradingAppError("broker account is blocked", reason_code="ACCOUNT_BLOCKED")
        positions = self.broker.get_positions()
        held_universe = {s for s, p in positions.items() if s in self.universe and p.qty != 0}
        foreign = sorted(s for s in positions if s not in self.universe)
        if foreign:
            logger.warning("ignoring non-universe positions: %s", foreign)

        weights = dict(plan.target_weights)
        gates.check_symbols(weights)
        quotes = self._quotes(held_universe | set(weights))
        sells = plan_sells(plan, weights, positions, account.equity, quotes, self.universe)
        gates.check_pre_trade(sells, positions, account.equity)

        # Phase A: sells first.
        sell_states = [self.place_idempotent(o, plan) for o in sells]
        sell_final = self.poll_to_terminal(sell_states)
        report.planned.extend(sells)
        report.final_states.extend(sell_final)
        report.fills.extend(self._fills(sell_final))
        unfilled = [s for s in sell_final if not s.is_fully_filled]
        if unfilled:
            ids = ", ".join(s.client_order_id for s in unfilled)
            return self._finish(
                report,
                plan,
                PlanStatus.PARTIAL_ATTENTION_REQUIRED,
                f"sells not fully filled ({ids}); buys skipped",
            )

        # Phase B: fresh cash, then buys.
        account = self.broker.get_account()
        positions = self.broker.get_positions()
        buy_quotes = self._quotes(weights)
        buys = plan_buys(plan, weights, positions, account, buy_quotes)
        if len(sells) + len(buys) > MAX_ORDERS_PER_RUN:
            raise OrderCapError(f"{len(sells) + len(buys)} orders exceeds {MAX_ORDERS_PER_RUN}")
        gates.check_pre_trade(buys, positions, account.equity)
        gates.check_cash_only(buys, account.available_cash)
        buy_states = [self.place_idempotent(o, plan) for o in buys]
        buy_final = self.poll_to_terminal(buy_states)
        report.planned.extend(buys)
        report.final_states.extend(buy_final)
        report.fills.extend(self._fills(buy_final))
        unfilled = [s for s in buy_final if not s.is_fully_filled]
        if unfilled:
            ids = ", ".join(s.client_order_id for s in unfilled)
            return self._finish(
                report, plan, PlanStatus.PARTIAL_ATTENTION_REQUIRED, f"buys not fully filled ({ids})"
            )
        return self._finish(report, plan, PlanStatus.COMPLETED, "")


def _after_sells(account: AccountSnapshot, sells: Sequence[PlannedOrder]) -> AccountSnapshot:
    """Dry-run estimate of cash once the planned sells fill at their limits."""
    proceeds = sum((o.max_notional for o in sells), ZERO)
    return AccountSnapshot(
        equity=account.equity,
        cash=account.cash + proceeds,
        buying_power=account.buying_power + proceeds,
    )
