"""Local CLI. Paper-only and dry-run by default; never places orders.

Commands::

    trading-app backtest --data prices/ [--strategy haa|gem] [--out report.md]
    trading-app dry-run-signal [--as-of YYYY-MM-DD]          # Alpaca paper, read-only
    trading-app reconcile [--env paper|live]                 # needs AWS credentials
    trading-app kill-switch-halt [--env paper|live]
    trading-app kill-switch-reset [--env paper|live] [--confirm-live]

Credentials for ``dry-run-signal`` come from ``APCA_API_KEY_ID`` /
``APCA_API_SECRET_KEY`` (paper keys) and are never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from trading_app.broker.base import BrokerAdapter
from trading_app.config import KILL_SWITCH_HALT, KILL_SWITCH_OFF, SIGNAL_DELAY_MINUTES, Environment, Settings
from trading_app.domain.calendar import NyseCalendar, get_calendar
from trading_app.domain.models import (
    AccountActivity,
    AccountSnapshot,
    BarSeries,
    MarketClock,
    OrderState,
    Position,
    Quote,
    RebalancePlan,
    Side,
)
from trading_app.errors import ConfigError, TradingAppError
from trading_app.execution.rebalancer import preview_orders
from trading_app.risk import gates
from trading_app.state.ssm_config import SsmConfig
from trading_app.strategies import build_strategy


class ReadOnlyBroker(BrokerAdapter):
    """Delegates reads; any order-mutating call raises. Guarantees zero orders."""

    def __init__(self, inner: BrokerAdapter) -> None:
        self._inner = inner

    @property
    def is_paper(self) -> bool:
        return self._inner.is_paper

    @property
    def base_url(self) -> str:
        return self._inner.base_url

    def get_account(self) -> AccountSnapshot:
        return self._inner.get_account()

    def get_positions(self) -> dict[str, Position]:
        return self._inner.get_positions()

    def get_clock(self) -> MarketClock:
        return self._inner.get_clock()

    def get_daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, BarSeries]:
        return self._inner.get_daily_bars(symbols, start, end)

    def get_latest_quote(self, symbol: str) -> Quote:
        return self._inner.get_latest_quote(symbol)

    def get_order(self, broker_order_id: str) -> OrderState:
        return self._inner.get_order(broker_order_id)

    def get_order_by_client_id(self, client_order_id: str) -> OrderState | None:
        return self._inner.get_order_by_client_id(client_order_id)

    def list_open_orders(self, symbols: Sequence[str] | None = None) -> list[OrderState]:
        return self._inner.list_open_orders(symbols)

    def get_activities(self, since: date) -> list[AccountActivity]:
        return self._inner.get_activities(since)

    def submit_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: Side,
        qty: Decimal,
        limit_price: Decimal,
    ) -> OrderState:
        raise TradingAppError("read-only broker: order submission blocked", reason_code="READ_ONLY")

    def cancel_order(self, broker_order_id: str) -> None:
        raise TradingAppError("read-only broker: cancellation blocked", reason_code="READ_ONLY")


def latest_completed_month_end(now: datetime, calendar: NyseCalendar) -> date:
    """Most recent month-end session whose close + 20 minutes has passed."""
    candidate = now.date()
    for _ in range(3):
        last = calendar.last_session_of_month(candidate.year, candidate.month)
        ready = calendar.session_close(last) + timedelta(minutes=SIGNAL_DELAY_MINUTES)
        if last <= now.date() and now >= ready:
            return last
        candidate = candidate.replace(day=1) - timedelta(days=1)
    raise TradingAppError("could not find a completed month-end session")


def _paper_broker(settings: Settings) -> BrokerAdapter:
    from trading_app.broker.alpaca_adapter import AlpacaAdapter

    if settings.alpaca_api_key is None or settings.alpaca_api_secret is None:
        raise ConfigError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (paper keys) in your shell")
    return ReadOnlyBroker(
        AlpacaAdapter(
            api_key=settings.alpaca_api_key.get_secret_value(),
            secret_key=settings.alpaca_api_secret.get_secret_value(),
            paper=True,
            quote_feed=settings.quote_feed,
        )
    )


def dry_run_signal(
    broker: BrokerAdapter,
    *,
    strategy_id: str,
    tbill: str,
    as_of: date | None,
    now: datetime,
    calendar: NyseCalendar,
    with_orders: bool = True,
) -> dict[str, object]:
    if not broker.is_paper:
        raise ConfigError("dry-run-signal only runs against the paper API")
    strategy = build_strategy(strategy_id, tbill)
    as_of = as_of or latest_completed_month_end(now, calendar)
    universe = sorted(strategy.universe)
    start = calendar.lookback_anchor(as_of, strategy.max_lookback_months + 1)
    bars = broker.get_daily_bars(universe, start, as_of)
    gates.check_data_quality(bars, universe, as_of, since=start)
    allocation = strategy.compute_targets(as_of, bars)
    result: dict[str, object] = {
        **allocation.to_json(),
        "exec_date": calendar.next_session(as_of).isoformat(),
    }
    if with_orders:
        plan = RebalancePlan.from_allocation(allocation, calendar.next_session(as_of), "dry-run", "TIP")
        orders = preview_orders(broker, plan, strategy.universe)
        result["orders_if_executed_now"] = [
            {"side": o.side.value, "symbol": o.symbol, "qty": str(o.qty), "limit": str(o.limit_price)}
            for o in sorted(orders, key=lambda o: (o.side is Side.BUY, o.symbol))
        ]
    return result


def _ssm(env: str) -> SsmConfig:
    import boto3

    return SsmConfig(boto3.client("ssm", region_name="us-east-1"), f"/{env}/trading-app")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="trading-app", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    bt = sub.add_parser("backtest", help="offline validation report from local CSV/Parquet prices")
    bt.add_argument("--data", required=True, type=Path)
    bt.add_argument("--strategy", choices=["haa", "gem"], default="haa")
    bt.add_argument("--tbill", choices=["BIL", "SGOV"], default="BIL")
    bt.add_argument("--start", type=date.fromisoformat)
    bt.add_argument("--end", type=date.fromisoformat)
    bt.add_argument("--out", type=Path)

    ds = sub.add_parser("dry-run-signal", help="compute this month's signal on the paper API (read-only)")
    ds.add_argument("--as-of", type=date.fromisoformat)
    ds.add_argument("--strategy", choices=["haa", "gem"], default="haa")
    ds.add_argument("--no-orders", action="store_true", help="skip the account/order preview")

    rc = sub.add_parser("reconcile", help="run the RECONCILE action locally (needs AWS credentials)")
    rc.add_argument("--env", choices=["paper", "live"], default="paper")

    halt = sub.add_parser("kill-switch-halt", help="set SSM kill_switch=HALT")
    halt.add_argument("--env", choices=["paper", "live"], default="paper")
    reset = sub.add_parser("kill-switch-reset", help="set SSM kill_switch=OFF")
    reset.add_argument("--env", choices=["paper", "live"], default="paper")
    reset.add_argument("--confirm-live", action="store_true", help="required to reset the LIVE kill switch")

    args = parser.parse_args(argv)
    try:
        if args.command == "backtest":
            from trading_app.research.data import load_prices
            from trading_app.research.report import build_report

            report = build_report(
                build_strategy(args.strategy, args.tbill),
                load_prices(args.data),
                start=args.start,
                end=args.end,
            )
            markdown = report.to_markdown()
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(markdown)
                print(f"report written to {args.out}")
            else:
                print(markdown)
        elif args.command == "dry-run-signal":
            settings = Settings()
            result = dry_run_signal(
                _paper_broker(settings),
                strategy_id=args.strategy,
                tbill=settings.tbill_symbol,
                as_of=args.as_of,
                now=datetime.now(UTC),
                calendar=get_calendar(),
                with_orders=not args.no_orders,
            )
            print(json.dumps(result, indent=2, default=str))
            print("dry run complete: zero orders placed", file=sys.stderr)
        elif args.command == "reconcile":
            from trading_app.handlers.lambda_entry import build_service

            settings = Settings.model_validate(
                {"TRADING_ENV": args.env, "DRY_RUN": True, "TRADING_MODE": "paper"}
            )
            print(json.dumps(build_service(settings).reconcile(), indent=2, default=str))
        elif args.command == "kill-switch-halt":
            _ssm(args.env).set_kill_switch(KILL_SWITCH_HALT)
            print(f"/{args.env}/trading-app/config/kill_switch = HALT")
        elif args.command == "kill-switch-reset":
            if args.env == Environment.LIVE.value and not args.confirm_live:
                print("refusing to reset the LIVE kill switch without --confirm-live", file=sys.stderr)
                return 2
            _ssm(args.env).set_kill_switch(KILL_SWITCH_OFF)
            print(f"/{args.env}/trading-app/config/kill_switch = OFF")
    except TradingAppError as exc:
        print(f"error [{exc.reason_code}]: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
