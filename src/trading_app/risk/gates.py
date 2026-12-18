"""Pre-trade and portfolio safety gates (SPEC.md section 4).

Each gate is a pure function that raises a ``RiskGateError`` subclass with a
stable ``reason_code``. Callers abort the run, log the code and alert on SNS.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from trading_app.config import (
    ALLOWED_SYMBOLS,
    ARMED_YES,
    BAD_TICK_THRESHOLD,
    CASH_BUFFER,
    KILL_SWITCH_OFF,
    LIVE_TRADING_BASE_URL,
    MAX_DRAWDOWN_PCT,
    MAX_ORDERS_PER_RUN,
    MAX_TURNOVER_MULTIPLE,
    PAPER_TRADING_BASE_URL,
    SIGNAL_DELAY_MINUTES,
    Environment,
)
from trading_app.domain.calendar import NEW_YORK, NyseCalendar
from trading_app.domain.models import PlannedOrder, Position, PriceData, Side
from trading_app.errors import (
    BadTickError,
    CashLimitError,
    DataIntegrityError,
    DrawdownBreachError,
    KillSwitchEngagedError,
    LiveGuardError,
    MarketWindowError,
    OrderCapError,
    ShortSellError,
    SymbolNotAllowedError,
)

EXECUTION_WINDOW_START = time(9, 40)
EXECUTION_WINDOW_END = time(15, 30)
ZERO = Decimal(0)


# 1. Kill switch -------------------------------------------------------------
def check_kill_switch(value: str | None) -> None:
    """Anything other than exactly ``"OFF"`` (including missing) blocks trading."""
    if value != KILL_SWITCH_OFF:
        raise KillSwitchEngagedError(f"kill switch is {value!r}; trading blocked")


# 2. Triple-lock live guard ---------------------------------------------------
def check_live_guard(
    *,
    env: Environment,
    trading_mode_env: str,
    armed: str | None,
    adapter_is_paper: bool,
    adapter_base_url: str,
) -> None:
    base = adapter_base_url.rstrip("/")
    if env is Environment.LIVE:
        failures = []
        if trading_mode_env != "live":
            failures.append("TRADING_MODE != live")
        if armed != ARMED_YES:
            failures.append("SSM armed != YES")
        if adapter_is_paper:
            failures.append("adapter initialised in paper mode")
        if base != LIVE_TRADING_BASE_URL:
            failures.append(f"base URL {base!r} is not {LIVE_TRADING_BASE_URL}")
        if failures:
            raise LiveGuardError("live guard blocked: " + "; ".join(failures))
        return
    # Paper environment: must be unambiguously paper.
    if trading_mode_env == "live" or not adapter_is_paper or base != PAPER_TRADING_BASE_URL:
        raise LiveGuardError(
            "paper environment must use TRADING_MODE=paper and the paper API endpoint",
            reason_code="PAPER_GUARD_BLOCKED",
        )


# 3. Market clock & calendar --------------------------------------------------
@dataclass(frozen=True)
class SignalWindow:
    as_of: date
    ready: bool
    reason: str


def signal_window(now: datetime, calendar: NyseCalendar) -> SignalWindow:
    """Is ``now`` on a month-end session at least 20 minutes after its close?

    Not being in the window is a *normal* condition (the schedule fires every
    weekday) so it is reported, not raised.
    """
    today = now.astimezone(NEW_YORK).date()
    if not calendar.is_last_session_of_month(today):
        return SignalWindow(today, False, "NOT_MONTH_END_SESSION")
    ready_at = calendar.session_close(today) + timedelta(minutes=SIGNAL_DELAY_MINUTES)
    if now < ready_at:
        return SignalWindow(today, False, "BEFORE_CLOSE_PLUS_DELAY")
    return SignalWindow(today, True, "OK")


def check_execution_window(
    now: datetime, *, clock_is_open: bool, exec_date: date, calendar: NyseCalendar
) -> None:
    local = now.astimezone(NEW_YORK)
    if local.date() != exec_date:
        raise MarketWindowError(f"today {local.date()} is not the scheduled exec date {exec_date}")
    if not clock_is_open:
        raise MarketWindowError("broker clock reports market closed")
    end = EXECUTION_WINDOW_END
    close_local = calendar.session_close(exec_date).astimezone(NEW_YORK).time()
    if close_local < end:  # early-close day: stop 30 minutes before the close
        end = (datetime.combine(exec_date, close_local) - timedelta(minutes=30)).time()
    if not (EXECUTION_WINDOW_START <= local.time() <= end):
        raise MarketWindowError(f"{local.time():%H:%M} ET outside {EXECUTION_WINDOW_START}-{end}")


# 4. Data quality -------------------------------------------------------------
def check_data_quality(
    prices: PriceData,
    universe: Iterable[str],
    as_of: date,
    *,
    since: date | None = None,
    threshold: Decimal = BAD_TICK_THRESHOLD,
) -> None:
    for symbol in sorted(universe):
        series = prices.get(symbol)
        if series is None or series.close_on(as_of) is None:
            raise DataIntegrityError(f"{symbol}: no bar stamped {as_of}", reason_code="STALE_DATA")
        window = series.window(since or date.min, as_of)
        closes = window.closes
        for i in range(1, len(closes)):
            prev, cur = closes[i - 1], closes[i]
            if prev <= 0 or cur <= 0:
                raise DataIntegrityError(f"{symbol}: non-positive close near {window.dates[i]}")
            move = abs(cur / prev - 1)
            if move > threshold:
                raise BadTickError(
                    f"{symbol}: {move:.2%} close-to-close move on {window.dates[i]} exceeds {threshold:.0%}"
                )


# 5. Whitelist & cash-only ----------------------------------------------------
def check_symbols(symbols: Iterable[str]) -> None:
    bad = sorted(set(symbols) - ALLOWED_SYMBOLS)
    if bad:
        raise SymbolNotAllowedError(f"symbols not on whitelist: {bad}")


def check_no_short_sells(orders: Sequence[PlannedOrder], positions: Mapping[str, Position]) -> None:
    sold: dict[str, Decimal] = {}
    for order in orders:
        if order.side is Side.SELL:
            sold[order.symbol] = sold.get(order.symbol, ZERO) + order.qty
    for symbol, qty in sold.items():
        held = positions[symbol].qty if symbol in positions else ZERO
        if qty > held:
            raise ShortSellError(f"sell {qty} {symbol} exceeds held {held}")
    for symbol, pos in positions.items():
        if pos.qty < 0:
            raise ShortSellError(f"existing short position in {symbol}")


def check_cash_only(buys: Sequence[PlannedOrder], available_cash: Decimal) -> None:
    total = sum((o.max_notional for o in buys if o.side is Side.BUY), ZERO)
    cap = available_cash * CASH_BUFFER
    if total > cap:
        raise CashLimitError(f"buy notional {total} exceeds {CASH_BUFFER} x cash {available_cash}")


# 6. Drawdown circuit breaker ----------------------------------------------------
def roll_high_water_mark(previous_hwm: Decimal, equity: Decimal, net_flows_since: Decimal) -> Decimal:
    """Shift the HWM by external deposits/withdrawals, then ratchet up to equity.

    A US$10k withdrawal lowers the HWM by US$10k, so it is not mistaken for a
    trading loss.
    """
    adjusted = previous_hwm + net_flows_since
    return max(adjusted, equity, ZERO)


def drawdown(equity: Decimal, hwm: Decimal) -> Decimal:
    if hwm <= 0:
        return ZERO
    return max(ZERO, 1 - equity / hwm)


def check_drawdown(equity: Decimal, hwm: Decimal, limit: Decimal = MAX_DRAWDOWN_PCT) -> Decimal:
    dd = drawdown(equity, hwm)
    if dd > limit:
        raise DrawdownBreachError(f"drawdown {dd:.2%} exceeds {limit:.0%} (equity {equity}, HWM {hwm})")
    return dd


# 7. Order & turnover caps ------------------------------------------------------
def check_order_caps(orders: Sequence[PlannedOrder], equity: Decimal) -> None:
    if len(orders) > MAX_ORDERS_PER_RUN:
        raise OrderCapError(f"{len(orders)} orders exceeds MAX_ORDERS_PER_RUN={MAX_ORDERS_PER_RUN}")
    cap = equity * MAX_TURNOVER_MULTIPLE
    buys = sum((o.max_notional for o in orders if o.side is Side.BUY), ZERO)
    sells = sum((o.max_notional for o in orders if o.side is Side.SELL), ZERO)
    if buys > cap:
        raise OrderCapError(f"buy notional {buys} > {MAX_TURNOVER_MULTIPLE} x equity {equity}")
    if sells > cap:
        raise OrderCapError(f"sell notional {sells} > {MAX_TURNOVER_MULTIPLE} x equity {equity}")


def check_pre_trade(
    orders: Sequence[PlannedOrder],
    positions: Mapping[str, Position],
    equity: Decimal,
) -> None:
    """Order-level gates applied to every batch before submission."""
    check_symbols(o.symbol for o in orders)
    check_no_short_sells(orders, positions)
    check_order_caps(orders, equity)
