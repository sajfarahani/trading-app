from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from tests.helpers import growth_universe
from trading_app.config import LIVE_TRADING_BASE_URL, PAPER_TRADING_BASE_URL, Environment
from trading_app.domain.calendar import get_calendar
from trading_app.domain.models import BarSeries, PlannedOrder, Position, Side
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
from trading_app.risk import gates

cal = get_calendar()
D = Decimal


def order(symbol: str, side: Side, qty: str, px: str = "100") -> PlannedOrder:
    return PlannedOrder(f"haa-202610-{symbol}-{side.value}-r1", symbol, side, D(qty), D(px))


# 1. kill switch --------------------------------------------------------------
@pytest.mark.parametrize("value", ["HALT", None, "", "off", "OFF ", "ON"])
def test_kill_switch_blocks_anything_but_exact_off(value: str | None) -> None:
    with pytest.raises(KillSwitchEngagedError):
        gates.check_kill_switch(value)


def test_kill_switch_off_passes() -> None:
    gates.check_kill_switch("OFF")


# 2. triple lock ---------------------------------------------------------------
LIVE_OK = {
    "env": Environment.LIVE,
    "trading_mode_env": "live",
    "armed": "YES",
    "adapter_is_paper": False,
    "adapter_base_url": LIVE_TRADING_BASE_URL,
}


def test_live_guard_passes_only_with_all_three_locks() -> None:
    gates.check_live_guard(**LIVE_OK)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "override",
    [
        {"trading_mode_env": "paper"},
        {"armed": "NO"},
        {"armed": None},
        {"armed": "yes"},
        {"adapter_is_paper": True},
        {"adapter_base_url": PAPER_TRADING_BASE_URL},
        {"adapter_base_url": "https://api.alpaca.markets.evil.example"},
    ],
)
def test_live_guard_blocks_when_any_lock_missing(override: dict[str, object]) -> None:
    with pytest.raises(LiveGuardError):
        gates.check_live_guard(**{**LIVE_OK, **override})  # type: ignore[arg-type]


def test_paper_env_refuses_live_endpoint_or_mode() -> None:
    paper_ok = {
        "env": Environment.PAPER,
        "trading_mode_env": "paper",
        "armed": None,
        "adapter_is_paper": True,
        "adapter_base_url": PAPER_TRADING_BASE_URL,
    }
    gates.check_live_guard(**paper_ok)  # type: ignore[arg-type]
    for override in (
        {"trading_mode_env": "live"},
        {"adapter_is_paper": False},
        {"adapter_base_url": LIVE_TRADING_BASE_URL},
    ):
        with pytest.raises(LiveGuardError):
            gates.check_live_guard(**{**paper_ok, **override})  # type: ignore[arg-type]


# 3. market windows -----------------------------------------------------------
def et(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    from trading_app.domain.calendar import NEW_YORK

    return datetime(y, m, d, hh, mm, tzinfo=NEW_YORK).astimezone(UTC)


def test_signal_window_requires_month_end_and_close_plus_20() -> None:
    assert not gates.signal_window(et(2026, 10, 29, 16, 30), cal).ready
    assert gates.signal_window(et(2026, 10, 29, 16, 30), cal).reason == "NOT_MONTH_END_SESSION"
    early = gates.signal_window(et(2026, 10, 30, 16, 19), cal)
    assert not early.ready and early.reason == "BEFORE_CLOSE_PLUS_DELAY"
    ok = gates.signal_window(et(2026, 10, 30, 16, 20), cal)
    assert ok.ready and ok.as_of == date(2026, 10, 30)


def test_signal_window_on_early_close_month_end() -> None:
    """If a month-end session closed at 13:00 ET, the 13:30 ET run must qualify."""

    class EarlyCloseMonthEnd(type(cal)):  # type: ignore[misc]
        def is_last_session_of_month(self, day: date) -> bool:
            return day == date(2026, 11, 27)  # Black Friday: 13:00 ET close

    stub = EarlyCloseMonthEnd()
    assert not gates.signal_window(et(2026, 11, 27, 13, 19), stub).ready
    assert gates.signal_window(et(2026, 11, 27, 13, 30), stub).ready
    # ...whereas on a normal 16:00 close the 13:30 run is a no-op.
    assert not gates.signal_window(et(2026, 10, 30, 13, 30), cal).ready


def test_execution_window() -> None:
    day = date(2026, 11, 2)
    gates.check_execution_window(et(2026, 11, 2, 9, 45), clock_is_open=True, exec_date=day, calendar=cal)
    with pytest.raises(MarketWindowError):
        gates.check_execution_window(et(2026, 11, 2, 9, 35), clock_is_open=True, exec_date=day, calendar=cal)
    with pytest.raises(MarketWindowError):
        gates.check_execution_window(et(2026, 11, 2, 15, 31), clock_is_open=True, exec_date=day, calendar=cal)
    with pytest.raises(MarketWindowError):
        gates.check_execution_window(et(2026, 11, 2, 9, 45), clock_is_open=False, exec_date=day, calendar=cal)
    with pytest.raises(MarketWindowError):
        gates.check_execution_window(et(2026, 11, 3, 9, 45), clock_is_open=True, exec_date=day, calendar=cal)


def test_execution_window_shrinks_on_early_close() -> None:
    day = date(2026, 11, 27)
    gates.check_execution_window(et(2026, 11, 27, 12, 0), clock_is_open=True, exec_date=day, calendar=cal)
    with pytest.raises(MarketWindowError):
        gates.check_execution_window(
            et(2026, 11, 27, 12, 45), clock_is_open=True, exec_date=day, calendar=cal
        )


# 4. data quality --------------------------------------------------------------
AS_OF = date(2026, 10, 30)
UNIVERSE = ["SPY", "BIL"]


def test_data_quality_passes_clean_data() -> None:
    prices = growth_universe(AS_OF, {"SPY": "0.01", "BIL": "0.003"})
    gates.check_data_quality(prices, UNIVERSE, AS_OF)


def test_data_quality_rejects_stale_bar() -> None:
    prices = growth_universe(AS_OF, {"SPY": "0.01", "BIL": "0.003"})
    s = prices["SPY"]
    prices["SPY"] = BarSeries(s.symbol, s.dates[:-1], s.closes[:-1])
    with pytest.raises(DataIntegrityError):
        gates.check_data_quality(prices, UNIVERSE, AS_OF)


def test_bad_tick_over_25pct_aborts() -> None:
    prices = growth_universe(AS_OF, {"SPY": "0.01", "BIL": "0.003"})
    s = prices["SPY"]
    closes = list(s.closes)
    closes[-5] = closes[-6] * D("1.26")
    prices["SPY"] = BarSeries(s.symbol, s.dates, tuple(closes))
    with pytest.raises(BadTickError):
        gates.check_data_quality(prices, UNIVERSE, AS_OF)


def test_move_of_exactly_25pct_is_allowed() -> None:
    prices = growth_universe(AS_OF, {"SPY": "0.01", "BIL": "0.003"})
    s = prices["SPY"]
    closes = list(s.closes)
    closes[-1] = closes[-2] * D("1.25")
    prices["SPY"] = BarSeries(s.symbol, s.dates, tuple(closes))
    gates.check_data_quality(prices, UNIVERSE, AS_OF)


# 5. whitelist & cash ---------------------------------------------------------
def test_symbol_whitelist() -> None:
    gates.check_symbols(["SPY", "SGOV", "AGG"])
    with pytest.raises(SymbolNotAllowedError):
        gates.check_symbols(["SPY", "TQQQ"])


def test_short_sell_blocked() -> None:
    positions = {"SPY": Position("SPY", D("2"), D("200"), D("100"))}
    gates.check_no_short_sells([order("SPY", Side.SELL, "2")], positions)
    with pytest.raises(ShortSellError):
        gates.check_no_short_sells([order("SPY", Side.SELL, "2.0001")], positions)
    with pytest.raises(ShortSellError):
        gates.check_no_short_sells([order("IWM", Side.SELL, "1")], positions)
    with pytest.raises(ShortSellError):
        gates.check_no_short_sells([], {"SPY": Position("SPY", D("-1"), D("-100"), D("100"))})


def test_cash_only_cap_995() -> None:
    gates.check_cash_only([order("SPY", Side.BUY, "9.95")], D("1000"))
    with pytest.raises(CashLimitError):
        gates.check_cash_only([order("SPY", Side.BUY, "9.96")], D("1000"))


# 6. drawdown -----------------------------------------------------------------
def test_drawdown_breaker_at_15pct() -> None:
    assert gates.check_drawdown(D("85000"), D("100000")) == D("0.15")
    with pytest.raises(DrawdownBreachError):
        gates.check_drawdown(D("84999"), D("100000"))


def test_withdrawal_does_not_look_like_drawdown() -> None:
    hwm = gates.roll_high_water_mark(D("100000"), D("70000"), D("-30000"))
    assert hwm == D("70000")
    assert gates.drawdown(D("70000"), hwm) == 0


def test_deposit_raises_hwm_and_does_not_hide_losses() -> None:
    hwm = gates.roll_high_water_mark(D("100000"), D("100000"), D("20000"))
    assert hwm == D("120000")
    assert gates.drawdown(D("100000"), hwm) > D("0.16")


# 7. caps ---------------------------------------------------------------------
def test_max_orders_per_run() -> None:
    orders = [order("SPY", Side.BUY, "0.01") for _ in range(16)]
    gates.check_order_caps(orders, D("100000"))
    with pytest.raises(OrderCapError):
        gates.check_order_caps([*orders, order("SPY", Side.BUY, "0.01")], D("100000"))


def test_turnover_caps() -> None:
    with pytest.raises(OrderCapError):
        gates.check_order_caps([order("SPY", Side.BUY, "10.51")], D("1000"))
    with pytest.raises(OrderCapError):
        gates.check_order_caps([order("SPY", Side.SELL, "10.51")], D("1000"))
    gates.check_order_caps([order("SPY", Side.BUY, "10.5")], D("1000"))
