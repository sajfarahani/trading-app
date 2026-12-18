"""Use-cases behind the four scheduled Lambda actions."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from trading_app.audit.alerts import Alerter, Severity, emit_metric
from trading_app.audit.s3_ledger import S3Ledger
from trading_app.broker.base import BrokerAdapter
from trading_app.config import (
    CASH_BUFFER,
    KILL_SWITCH_HALT,
    KILL_SWITCH_OFF,
    MAX_DRAWDOWN_PCT,
    MIN_ORDER_NOTIONAL,
    Settings,
)
from trading_app.domain.calendar import NyseCalendar, et_date
from trading_app.domain.models import ZERO, PlanStatus, RebalancePlan, SystemState
from trading_app.errors import DrawdownBreachError, RiskGateError
from trading_app.execution.rebalancer import Rebalancer
from trading_app.risk import gates
from trading_app.state.dynamo_store import DynamoStore
from trading_app.state.ssm_config import SsmConfig
from trading_app.strategies.base import Strategy

logger = logging.getLogger(__name__)

RECONCILE_WEIGHT_TOLERANCE = Decimal("0.05")
ACTIVITY_LOOKBACK_DAYS = 10


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class TradingService:
    settings: Settings
    broker: BrokerAdapter
    store: DynamoStore
    ssm: SsmConfig
    ledger: S3Ledger
    alerter: Alerter
    strategy: Strategy
    calendar: NyseCalendar
    now: Callable[[], datetime] = utc_now
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic

    @property
    def env(self) -> str:
        return self.settings.trading_env.value

    # ------------------------------------------------------------ shared
    def _plan_for_exec_day(self, today: date) -> RebalancePlan | None:
        prev = self.calendar.previous_session(today)
        return self.store.get_plan(prev.strftime("%Y-%m"), self.strategy.strategy_id)

    def _live_guard(self) -> None:
        gates.check_live_guard(
            env=self.settings.trading_env,
            trading_mode_env=self.settings.trading_mode,
            armed=self.ssm.get_armed(),
            adapter_is_paper=self.broker.is_paper,
            adapter_base_url=self.broker.base_url,
        )

    def _trip_kill_switch(self, reason: str) -> None:
        self.ssm.set_kill_switch(KILL_SWITCH_HALT)
        emit_metric("KillSwitchTripped", 1, self.env)
        self.alerter.publish(Severity.CRITICAL, "Kill switch tripped (HALT)", reason)

    # ---------------------------------------------------------- SIGNAL
    def generate_signal(self) -> dict[str, Any]:
        now = self.now()
        window = gates.signal_window(now, self.calendar)
        if not window.ready:
            return {"result": "NOOP", "reason": window.reason}
        as_of = window.as_of
        plan_ym = as_of.strftime("%Y-%m")
        if self.store.get_plan(plan_ym, self.strategy.strategy_id) is not None:
            return {"result": "NOOP", "reason": "PLAN_EXISTS", "plan_ym": plan_ym}

        universe = sorted(self.strategy.universe)
        start = self.calendar.lookback_anchor(as_of, self.strategy.max_lookback_months + 1)
        bars = self.broker.get_daily_bars(universe, start, as_of)
        gates.check_data_quality(bars, universe, as_of, since=start)
        allocation = self.strategy.compute_targets(as_of, bars)
        snapshot_uri = self.ledger.write_bar_snapshot(self.strategy.strategy_id, as_of, bars)
        exec_date = self.calendar.next_session(as_of)
        canary = "TIP" if "TIP" in self.strategy.universe else None
        plan = RebalancePlan.from_allocation(allocation, exec_date, snapshot_uri, canary)
        self.ledger.write_decision(
            self.strategy.strategy_id,
            as_of,
            {**allocation.to_json(), "exec_date": exec_date.isoformat(), "bars_uri": snapshot_uri},
        )
        created = self.store.create_plan(plan)
        weights = ", ".join(f"{s} {w * 100:.0f}%" for s, w in plan.target_weights.items())
        kill = self.ssm.get_kill_switch()
        note = "" if kill == KILL_SWITCH_OFF else f"\nNOTE: kill switch is {kill}; execution will be blocked."
        self.alerter.publish(
            Severity.INFO,
            f"Signal {plan_ym}: {allocation.mode.value}",
            f"As of {as_of}, execute {exec_date}: {weights}{note}",
        )
        return {
            "result": "PLAN_CREATED" if created else "NOOP",
            "plan_ym": plan_ym,
            "weights": {s: str(w) for s, w in plan.target_weights.items()},
            "exec_date": exec_date.isoformat(),
        }

    # --------------------------------------------------------- EXECUTE
    def execute_rebalance(self) -> dict[str, Any]:
        now = self.now()
        today = et_date(now)
        if not self.calendar.is_session(today):
            return {"result": "NOOP", "reason": "NOT_A_SESSION"}
        plan = self._plan_for_exec_day(today)
        if plan is None or plan.exec_date != today:
            return {"result": "NOOP", "reason": "NO_PLAN_FOR_TODAY"}
        if plan.status is not PlanStatus.PENDING_EXECUTION:
            return {"result": "NOOP", "reason": f"PLAN_{plan.status.value}"}
        try:
            gates.check_kill_switch(self.ssm.get_kill_switch())
            self._live_guard()
            clock = self.broker.get_clock()
            gates.check_execution_window(
                now, clock_is_open=clock.is_open, exec_date=plan.exec_date, calendar=self.calendar
            )
            account = self.broker.get_account()
            state = self.store.get_system_state()
            hwm = state.high_water_mark_usd if state else account.equity
            try:
                gates.check_drawdown(account.equity, max(hwm, account.equity))
            except DrawdownBreachError as exc:
                self._trip_kill_switch(str(exc))
                raise
        except RiskGateError as exc:
            self.store.update_plan_status(plan, PlanStatus.HALTED, f"{exc.reason_code}: {exc}")
            self.alerter.publish(
                Severity.CRITICAL, f"Rebalance {plan.plan_ym} HALTED", f"{exc.reason_code}: {exc}"
            )
            return {"result": "HALTED", "reason": exc.reason_code, "detail": str(exc)}

        rebalancer = Rebalancer(
            broker=self.broker,
            store=self.store,
            alerter=self.alerter,
            universe=self.strategy.universe,
            ledger=self.ledger,
            dry_run=self.settings.dry_run,
            sleep=self.sleep,
            monotonic=self.monotonic,
        )
        report = rebalancer.execute(plan)
        logger.info("execution report\n%s", report.summary())
        return {
            "result": report.status.value if report.status else ("DRY_RUN" if report.dry_run else "NOOP"),
            "plan_ym": plan.plan_ym,
            "orders": len(report.planned),
            "fills": len(report.fills),
            "message": report.message,
        }

    # ------------------------------------------------------- RECONCILE
    def reconcile(self) -> dict[str, Any]:
        today = et_date(self.now())
        if not self.calendar.is_session(today):
            return {"result": "NOOP", "reason": "NOT_A_SESSION"}
        problems: list[str] = []

        plan = self._plan_for_exec_day(today)
        if plan is not None and plan.exec_date == today:
            problems += self._reconcile_plan(plan)

        income_rows = 0
        try:
            activities = self.broker.get_activities(today - timedelta(days=ACTIVITY_LOOKBACK_DAYS))
            income = [a for a in activities if not a.is_external_cash_flow]
            income_rows = self.ledger.append_income(income)
        except Exception as exc:
            logger.exception("income ledger update failed")
            self.alerter.publish(Severity.WARNING, "Income ledger update failed", type(exc).__name__)

        emit_metric("ReconciliationMismatch", 1 if problems else 0, self.env)
        if problems:
            self.alerter.publish(Severity.WARNING, "Reconciliation mismatch", "\n".join(problems))
        return {"result": "MISMATCH" if problems else "OK", "problems": problems, "income_rows": income_rows}

    def _reconcile_plan(self, plan: RebalancePlan) -> list[str]:
        problems: list[str] = []
        if plan.status is PlanStatus.PENDING_EXECUTION and not self.settings.dry_run:
            problems.append(f"plan {plan.plan_ym} still PENDING_EXECUTION after the execution window")
        # Order records vs broker truth.
        for record in self.store.order_records_for_plan(plan.plan_ym):
            coid = str(record["pk"]).removeprefix("ORDER#")
            broker_state = self.broker.get_order_by_client_id(coid)
            local = DynamoStore.order_state_from_record(coid, record)
            if broker_state is None:
                if local.status.value not in ("locked", "dry_run"):
                    problems.append(f"{coid}: recorded {local.status.value} but unknown to broker")
                continue
            if broker_state.status != local.status or broker_state.filled_qty != local.filled_qty:
                self.store.record_order_state(broker_state)
                if broker_state.status.is_terminal:
                    problems.append(
                        f"{coid}: local {local.status.value}/{local.filled_qty} "
                        f"!= broker {broker_state.status.value}/{broker_state.filled_qty}"
                    )
        if plan.status is PlanStatus.COMPLETED:
            account = self.broker.get_account()
            positions = self.broker.get_positions()
            equity = account.equity
            for symbol in sorted(set(plan.target_weights) | (set(positions) & self.strategy.universe)):
                target = plan.target_weights.get(symbol, ZERO) * CASH_BUFFER
                value = positions[symbol].market_value if symbol in positions else ZERO
                actual = value / equity if equity > 0 else ZERO
                if target == 0 and value >= MIN_ORDER_NOTIONAL:
                    problems.append(f"{symbol}: held {value} USD but target is 0")
                elif target > 0 and abs(actual - target) > RECONCILE_WEIGHT_TOLERANCE:
                    problems.append(f"{symbol}: weight {actual:.2%} vs target {target:.2%}")
        return problems

    # ---------------------------------------------------- DAILY HEALTH
    def daily_health(self) -> dict[str, Any]:
        now = self.now()
        today = et_date(now)
        if not self.calendar.is_session(today):
            return {"result": "NOOP", "reason": "NOT_A_SESSION"}
        account = self.broker.get_account()
        positions = self.broker.get_positions()
        state = self.store.get_system_state()

        flows = ZERO
        since = (state.last_activity_date if state and state.last_activity_date else today) - timedelta(
            days=1
        )
        for activity in self.broker.get_activities(since):
            if activity.is_external_cash_flow and self.store.mark_ledgered("FLOW", activity.activity_id):
                flows += activity.net_amount

        if state is None:
            # First run: current equity already includes any earlier deposits.
            hwm = account.equity
        else:
            hwm = gates.roll_high_water_mark(state.high_water_mark_usd, account.equity, flows)
        dd = gates.drawdown(account.equity, hwm)
        self.store.put_system_state(
            SystemState(
                high_water_mark_usd=hwm,
                last_equity_usd=account.equity,
                cumulative_net_deposits_usd=(state.cumulative_net_deposits_usd if state else ZERO) + flows,
                last_health_check_utc=now.isoformat(),
                active_drawdown_pct=dd,
                last_activity_date=today,
            )
        )
        self.store.put_equity_snapshot(
            today, equity=account.equity, cash=account.cash, positions=positions, reconciliation_ok=True
        )
        kill = self.ssm.get_kill_switch()
        tripped = False
        if dd > MAX_DRAWDOWN_PCT and kill != KILL_SWITCH_HALT:
            self._trip_kill_switch(
                f"drawdown {dd:.2%} > {MAX_DRAWDOWN_PCT:.0%} (equity {account.equity}, HWM {hwm})"
            )
            tripped = True
        return {
            "result": "OK",
            "equity": str(account.equity),
            "high_water_mark": str(hwm),
            "drawdown": str(dd.quantize(Decimal("0.0001"))),
            "net_flows": str(flows),
            "kill_switch": KILL_SWITCH_HALT if tripped else kill,
        }
