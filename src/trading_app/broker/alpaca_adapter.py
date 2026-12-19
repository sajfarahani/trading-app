"""Production ``alpaca-py`` adapter.

* Historical daily bars: ``feed=DataFeed.SIP`` + ``adjustment=Adjustment.ALL``
  (free plan: SIP history is available once it is >15 minutes old).
* Real-time quotes for order collars use the configurable ``quote_feed``
  (``iex`` on the free plan; ``sip`` needs a paid market-data subscription).
* Credentials never appear in logs or exception messages.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal
from functools import partial
from typing import Any, Literal, TypeVar
from uuid import UUID

from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.models import Order
from alpaca.trading.requests import GetOrdersRequest, LimitOrderRequest

from trading_app.broker.base import BrokerAdapter
from trading_app.config import CENT
from trading_app.domain.calendar import NEW_YORK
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
    to_decimal,
)
from trading_app.errors import BrokerError

logger = logging.getLogger(__name__)
T = TypeVar("T")

NON_TRADE_ACTIVITY_TYPES = ("CSD", "CSW", "JNLC", "DIV", "DIVNRA", "DIVFT", "FEE", "INT", "ACATC")


def _status_code(exc: APIError) -> int | None:
    try:
        code = exc.status_code
    except Exception:  # pragma: no cover - defensive
        return None
    return int(code) if code is not None else None


@contextmanager
def _broker_errors(action: str) -> Iterator[None]:
    """Translate any client failure into ``BrokerError`` without echoing secrets."""
    try:
        yield
    except BrokerError:
        raise
    except APIError as exc:
        raise BrokerError(f"alpaca {action} failed: HTTP {_status_code(exc)}") from None
    except Exception as exc:
        raise BrokerError(f"alpaca {action} failed: {type(exc).__name__}") from None


def _opt_decimal(value: object) -> Decimal | None:
    return None if value is None or value == "" else to_decimal(value)


def _enum_value(value: object) -> str:
    raw = getattr(value, "value", value)
    return str(raw)


def order_from_alpaca(order: Order) -> OrderState:
    status_raw = _enum_value(order.status)
    try:
        status = OrderStatus(status_raw)
    except ValueError:
        status = OrderStatus.HELD
    return OrderState(
        client_order_id=order.client_order_id,
        broker_order_id=str(order.id),
        symbol=str(order.symbol),
        side=Side(_enum_value(order.side)),
        qty=_opt_decimal(order.qty) or ZERO,
        limit_price=_opt_decimal(order.limit_price),
        status=status,
        filled_qty=_opt_decimal(order.filled_qty) or ZERO,
        filled_avg_price=_opt_decimal(order.filled_avg_price),
        filled_at=order.filled_at,
    )


class AlpacaAdapter(BrokerAdapter):
    def __init__(
        self,
        *,
        api_key: str,
        secret_key: str,
        paper: bool = True,
        quote_feed: Literal["iex", "sip"] = "iex",
        trading_client: TradingClient | None = None,
        data_client: StockHistoricalDataClient | None = None,
    ) -> None:
        self._paper = paper
        self._trading = trading_client or TradingClient(api_key, secret_key, paper=paper)
        self._data = data_client or StockHistoricalDataClient(api_key, secret_key)
        self._quote_feed = DataFeed.IEX if quote_feed == "iex" else DataFeed.SIP

    def __repr__(self) -> str:  # never include credentials
        return f"AlpacaAdapter(paper={self._paper}, base_url={self.base_url!r})"

    @property
    def is_paper(self) -> bool:
        return self._paper

    @property
    def base_url(self) -> str:
        return _enum_value(getattr(self._trading, "_base_url", "")).rstrip("/")

    def _call(self, action: str, fn: Callable[[], T]) -> T:
        with _broker_errors(action):
            return fn()
        raise AssertionError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------- account
    def get_account(self) -> AccountSnapshot:
        acct: Any = self._call("get_account", self._trading.get_account)
        return AccountSnapshot(
            equity=to_decimal(acct.equity),
            cash=to_decimal(acct.cash),
            buying_power=to_decimal(acct.buying_power),
            trading_blocked=bool(acct.trading_blocked),
            account_blocked=bool(acct.account_blocked),
        )

    def get_positions(self) -> dict[str, Position]:
        raw: Any = self._call("get_all_positions", self._trading.get_all_positions)
        positions: dict[str, Position] = {}
        for p in raw:
            qty = to_decimal(p.qty)
            if _enum_value(p.side) == "short":
                qty = -abs(qty)
            positions[p.symbol] = Position(
                symbol=p.symbol,
                qty=qty,
                market_value=to_decimal(p.market_value or 0),
                current_price=to_decimal(p.current_price or 0),
            )
        return positions

    def get_clock(self) -> MarketClock:
        c: Any = self._call("get_clock", self._trading.get_clock)
        return MarketClock(
            timestamp=c.timestamp, is_open=bool(c.is_open), next_open=c.next_open, next_close=c.next_close
        )

    # ---------------------------------------------------------------- data
    def get_daily_bars(self, symbols: Sequence[str], start: date, end: date) -> dict[str, BarSeries]:
        request = StockBarsRequest(
            symbol_or_symbols=list(symbols),
            timeframe=TimeFrame.Day,
            start=datetime.combine(start, time(0), tzinfo=NEW_YORK),
            end=datetime.combine(end, time(23, 59), tzinfo=NEW_YORK),
            adjustment=Adjustment.ALL,
            feed=DataFeed.SIP,
        )
        barset: Any = self._call("get_stock_bars", lambda: self._data.get_stock_bars(request))
        data: dict[str, Any] = getattr(barset, "data", {}) or {}
        result: dict[str, BarSeries] = {}
        for symbol in symbols:
            bars = data.get(symbol, [])
            pairs = [(b.timestamp.astimezone(NEW_YORK).date(), to_decimal(b.close)) for b in bars]
            result[symbol] = BarSeries.from_pairs(symbol, pairs)
        return result

    def get_latest_quote(self, symbol: str) -> Quote:
        req = StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=self._quote_feed)
        quotes: Any = self._call("get_latest_quote", lambda: self._data.get_stock_latest_quote(req))
        q = quotes[symbol]
        bid, ask = to_decimal(q.bid_price or 0), to_decimal(q.ask_price or 0)
        spread_ok = bid > 0 and ask > 0 and ask >= bid and (ask - bid) / ask <= Decimal("0.01")
        if not spread_ok:
            # Thin IEX book: fall back to the last trade price on both sides.
            treq = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=self._quote_feed)
            trades: Any = self._call("get_latest_trade", lambda: self._data.get_stock_latest_trade(treq))
            last = to_decimal(trades[symbol].price)
            if last <= 0:
                raise BrokerError(f"no usable quote or trade for {symbol}")
            bid = ask = last.quantize(CENT)
        return Quote(symbol=symbol, bid=bid, ask=ask, timestamp=q.timestamp)

    # -------------------------------------------------------------- orders
    def submit_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: Side,
        qty: Decimal,
        limit_price: Decimal,
    ) -> OrderState:
        if limit_price != limit_price.quantize(CENT):
            raise BrokerError(f"limit price {limit_price} must be whole cents")
        request = LimitOrderRequest(
            symbol=symbol,
            qty=float(qty),  # alpaca-py serialises qty as a JSON number
            side=OrderSide.BUY if side is Side.BUY else OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
            limit_price=float(limit_price),
            extended_hours=False,
            client_order_id=client_order_id,
        )
        order: Any = self._call("submit_order", lambda: self._trading.submit_order(request))
        return order_from_alpaca(order)

    def get_order(self, broker_order_id: str) -> OrderState:
        order: Any = self._call(
            "get_order_by_id", lambda: self._trading.get_order_by_id(UUID(broker_order_id))
        )
        return order_from_alpaca(order)

    def get_order_by_client_id(self, client_order_id: str) -> OrderState | None:
        try:
            order: Any = self._trading.get_order_by_client_id(client_order_id)
        except APIError as exc:
            if _status_code(exc) == 404:
                return None
            raise BrokerError(f"alpaca get_order_by_client_id failed: HTTP {_status_code(exc)}") from None
        except Exception as exc:
            raise BrokerError(f"alpaca get_order_by_client_id failed: {type(exc).__name__}") from None
        return order_from_alpaca(order)

    def cancel_order(self, broker_order_id: str) -> None:
        self._call("cancel_order", lambda: self._trading.cancel_order_by_id(UUID(broker_order_id)))

    def list_open_orders(self, symbols: Sequence[str] | None = None) -> list[OrderState]:
        req = GetOrdersRequest(
            status=QueryOrderStatus.OPEN, symbols=list(symbols) if symbols else None, limit=500
        )
        orders: Any = self._call("get_orders", lambda: self._trading.get_orders(req))
        return [order_from_alpaca(o) for o in orders]

    # ---------------------------------------------------------- activities
    def get_activities(self, since: date) -> list[AccountActivity]:
        out: list[AccountActivity] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {
                "activity_types": ",".join(NON_TRADE_ACTIVITY_TYPES),
                "after": since.isoformat(),
                "direction": "asc",
                "page_size": 100,
            }
            if page_token:
                params["page_token"] = page_token
            raw: Any = self._call("get_activities", partial(self._trading.get, "/account/activities", params))
            if not raw:
                break
            for item in raw:
                out.append(
                    AccountActivity(
                        activity_id=str(item["id"]),
                        activity_type=str(item.get("activity_type", "")),
                        activity_date=date.fromisoformat(str(item.get("date", since.isoformat()))[:10]),
                        net_amount=to_decimal(item.get("net_amount", "0")),
                        symbol=item.get("symbol"),
                        qty=_opt_decimal(item.get("qty")),
                        per_share_amount=_opt_decimal(item.get("per_share_amount")),
                        description=str(item.get("description", ""))[:200],
                    )
                )
            if len(raw) < 100:
                break
            page_token = str(raw[-1]["id"])
        return out
