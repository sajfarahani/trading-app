"""In-memory broker and alert doubles that mimic Alpaca's observable behaviour."""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from trading_app.audit.alerts import Severity
from trading_app.broker.base import BrokerAdapter
from trading_app.config import PAPER_TRADING_BASE_URL
from trading_app.domain.models import (
    ZERO,
    AccountActivity,
    AccountSnapshot,
    BarSeries,
    MarketClock,
    OrderState,
    OrderStatus,
    Position,
    Quote,
    Side,
)
from trading_app.errors import BrokerError

FillMode = Literal["fill", "partial", "none", "reject"]
NOW = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


@dataclass
class RecordingAlerter:
    messages: list[tuple[Severity, str, str]] = field(default_factory=list)

    def publish(self, severity: Severity, subject: str, message: str) -> None:
        self.messages.append((severity, subject, message))

    def subjects(self, severity: Severity | None = None) -> list[str]:
        return [s for sev, s, _ in self.messages if severity is None or sev is severity]


class FakeBroker(BrokerAdapter):
    def __init__(
        self,
        *,
        cash: Decimal,
        prices: dict[str, Decimal],
        holdings: dict[str, Decimal] | None = None,
        paper: bool = True,
        base_url: str = PAPER_TRADING_BASE_URL,
        spread: Decimal = Decimal("0.02"),
    ) -> None:
        self.cash = cash
        self.prices = dict(prices)
        self.holdings: dict[str, Decimal] = dict(holdings or {})
        self._paper = paper
        self._base_url = base_url
        self.spread = spread
        self.orders: dict[str, OrderState] = {}
        self.by_id: dict[str, str] = {}
        self.submit_calls: list[tuple[str, str, Side, Decimal, Decimal]] = []
        self.events: list[str] = []
        self.fill_mode: dict[str, FillMode] = {}
        self.clock_open = True
        self.bars: dict[str, BarSeries] = {}
        self.activities: list[AccountActivity] = []
        self.lookup_error: BrokerError | None = None
        self.open_external: list[OrderState] = []
        self.cancelled: list[str] = []
        self._ids = itertools.count(1)

    # ----------------------------------------------------------- props
    @property
    def is_paper(self) -> bool:
        return self._paper

    @property
    def base_url(self) -> str:
        return self._base_url

    # --------------------------------------------------------- account
    def equity(self) -> Decimal:
        return self.cash + sum((q * self.prices[s] for s, q in self.holdings.items()), ZERO)

    def get_account(self) -> AccountSnapshot:
        return AccountSnapshot(equity=self.equity(), cash=self.cash, buying_power=self.cash)

    def get_positions(self) -> dict[str, Position]:
        return {
            s: Position(s, q, q * self.prices[s], self.prices[s]) for s, q in self.holdings.items() if q != 0
        }

    def get_clock(self) -> MarketClock:
        return MarketClock(NOW, self.clock_open, NOW, NOW)

    def get_daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, BarSeries]:
        return {s: self.bars[s].window(start, end) for s in symbols if s in self.bars}

    def get_latest_quote(self, symbol: str) -> Quote:
        px = self.prices[symbol]
        return Quote(symbol, px - self.spread / 2, px + self.spread / 2, NOW)

    # ---------------------------------------------------------- orders
    def submit_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: Side,
        qty: Decimal,
        limit_price: Decimal,
    ) -> OrderState:
        self.submit_calls.append((client_order_id, symbol, side, qty, limit_price))
        if client_order_id in self.orders:
            raise BrokerError("HTTP 422 client_order_id must be unique")
        if side is Side.SELL and qty > self.holdings.get(symbol, ZERO):
            raise BrokerError("HTTP 403 insufficient qty")
        broker_id = f"ord-{next(self._ids)}"
        state = OrderState(client_order_id, broker_id, symbol, side, qty, limit_price, OrderStatus.ACCEPTED)
        self.orders[client_order_id] = state
        self.by_id[broker_id] = client_order_id
        self.events.append(f"submit {side.value} {symbol}")
        return state

    def _settle(self, coid: str) -> OrderState:
        state = self.orders[coid]
        if state.status.is_terminal or state.status is OrderStatus.PARTIALLY_FILLED:
            return state  # a partial fill stays partial until cancelled
        mode = self.fill_mode.get(state.symbol, "fill")
        if mode == "none":
            return state
        if mode == "reject":
            state = replace(state, status=OrderStatus.REJECTED)
        else:
            qty = state.qty if mode == "fill" else (state.qty / 2).quantize(Decimal("0.0001"))
            px = self.prices[state.symbol]
            if state.side is Side.BUY:
                if qty * px > self.cash:
                    state = replace(state, status=OrderStatus.REJECTED)
                    self.orders[coid] = state
                    return state
                self.cash -= qty * px
                self.holdings[state.symbol] = self.holdings.get(state.symbol, ZERO) + qty
            else:
                self.cash += qty * px
                self.holdings[state.symbol] -= qty
                if self.holdings[state.symbol] == 0:
                    del self.holdings[state.symbol]
            status = OrderStatus.FILLED if mode == "fill" else OrderStatus.PARTIALLY_FILLED
            state = replace(state, status=status, filled_qty=qty, filled_avg_price=px, filled_at=NOW)
            self.events.append(f"fill {state.side.value} {state.symbol}")
        self.orders[coid] = state
        return state

    def get_order(self, broker_order_id: str) -> OrderState:
        return self._settle(self.by_id[broker_order_id])

    def get_order_by_client_id(self, client_order_id: str) -> OrderState | None:
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.orders.get(client_order_id)

    def cancel_order(self, broker_order_id: str) -> None:
        self.cancelled.append(broker_order_id)
        self.open_external = [o for o in self.open_external if o.broker_order_id != broker_order_id]
        coid = self.by_id.get(broker_order_id)
        if coid is not None:
            st = self.orders[coid]
            if not st.status.is_terminal:
                self.orders[coid] = replace(st, status=OrderStatus.CANCELED)

    def list_open_orders(self, symbols: Sequence[str] | None = None) -> list[OrderState]:
        own = [o for o in self.orders.values() if not o.status.is_terminal]
        return [o for o in [*self.open_external, *own] if symbols is None or o.symbol in symbols]

    def get_activities(self, since: date) -> list[AccountActivity]:
        return [a for a in self.activities if a.activity_date > since]
