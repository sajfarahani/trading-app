"""Broker abstraction. Implementations: Alpaca (Phase 1), IBKR (Phase 2 stub)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from trading_app.domain.models import (
    AccountActivity,
    AccountSnapshot,
    BarSeries,
    MarketClock,
    OrderState,
    Position,
    Quote,
    Side,
)


class BrokerAdapter(ABC):
    """Every method raises ``BrokerError`` on transport/auth/server failure."""

    @property
    @abstractmethod
    def is_paper(self) -> bool: ...

    @property
    @abstractmethod
    def base_url(self) -> str: ...

    @abstractmethod
    def get_account(self) -> AccountSnapshot: ...

    @abstractmethod
    def get_positions(self) -> dict[str, Position]: ...

    @abstractmethod
    def get_clock(self) -> MarketClock: ...

    @abstractmethod
    def get_daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, BarSeries]:
        """Split- and dividend-adjusted daily closes, keyed by symbol."""

    @abstractmethod
    def get_latest_quote(self, symbol: str) -> Quote: ...

    @abstractmethod
    def submit_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: Side,
        qty: Decimal,
        limit_price: Decimal,
    ) -> OrderState:
        """DAY limit order, regular hours only."""

    @abstractmethod
    def get_order(self, broker_order_id: str) -> OrderState: ...

    @abstractmethod
    def get_order_by_client_id(self, client_order_id: str) -> OrderState | None:
        """``None`` ONLY on a confirmed HTTP 404; any other failure raises."""

    @abstractmethod
    def cancel_order(self, broker_order_id: str) -> None: ...

    @abstractmethod
    def list_open_orders(self, symbols: Sequence[str] | None = None) -> list[OrderState]: ...

    @abstractmethod
    def get_activities(self, since: date) -> list[AccountActivity]:
        """Non-trade activities (deposits, withdrawals, dividends, fees)."""
