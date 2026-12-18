"""Interactive Brokers Australia adapter: Phase 2 placeholder.

Migration notes for ``ib_async``:

* IBKR requires a running IB Gateway (Java) process plus IBC for automated
  login, and weekly two-factor re-authentication. That cannot run in Lambda:
  host it on a small ECS/EC2 task and have the Lambda (or a Fargate job) talk
  to it over a private channel.
* Use ``ib_async.IB().connect(host, 4001, clientId=...)``; contracts are
  ``Stock(symbol, "SMART", "USD")``; place ``LimitOrder(action, qty, price,
  tif="DAY", orderRef=client_order_id)`` and track by ``orderRef``.
* Historical bars: ``reqHistoricalData(..., whatToShow="ADJUSTED_LAST")``.
* Fractional shares need explicit permission on the IBKR account.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import NoReturn

from trading_app.broker.base import BrokerAdapter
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

_MSG = "IBKR adapter is a Phase 2 item; see module docstring for ib_async migration notes"


def _todo() -> NoReturn:
    raise NotImplementedError(_MSG)


class IbkrAdapter(BrokerAdapter):
    @property
    def is_paper(self) -> bool:
        _todo()

    @property
    def base_url(self) -> str:
        _todo()

    def get_account(self) -> AccountSnapshot:
        _todo()

    def get_positions(self) -> dict[str, Position]:
        _todo()

    def get_clock(self) -> MarketClock:
        _todo()

    def get_daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, BarSeries]:
        _todo()

    def get_latest_quote(self, symbol: str) -> Quote:
        _todo()

    def submit_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: Side,
        qty: Decimal,
        limit_price: Decimal,
    ) -> OrderState:
        _todo()

    def get_order(self, broker_order_id: str) -> OrderState:
        _todo()

    def get_order_by_client_id(self, client_order_id: str) -> OrderState | None:
        _todo()

    def cancel_order(self, broker_order_id: str) -> None:
        _todo()

    def list_open_orders(self, symbols: Sequence[str] | None = None) -> list[OrderState]:
        _todo()

    def get_activities(self, since: date) -> list[AccountActivity]:
        _todo()
