"""Synthetic price builders for deterministic tests (no network, no real data)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from trading_app.domain.calendar import NyseCalendar, get_calendar
from trading_app.domain.models import BarSeries

BASE = Decimal("100")


def month_index(d: date) -> int:
    return d.year * 12 + d.month - 1


def growth_series(
    symbol: str,
    as_of: date,
    monthly_growth: Decimal,
    *,
    months: int = 14,
    calendar: NyseCalendar | None = None,
    end: date | None = None,
) -> BarSeries:
    """Price that compounds ``monthly_growth`` once per calendar month.

    Each lookback return is then ``(1+g)^k - 1`` so the sign of the HAA score
    equals the sign of ``g`` and ranking is monotone in ``g``.
    """
    cal = calendar or get_calendar()
    start_idx = month_index(as_of) - months
    start = date(start_idx // 12, start_idx % 12 + 1, 1)
    pairs: list[tuple[date, Decimal]] = []
    for session in cal.sessions_in_range(start, end or as_of):
        n = month_index(session) - start_idx
        pairs.append((session, (BASE * (1 + monthly_growth) ** n).quantize(Decimal("0.0001"))))
    return BarSeries.from_pairs(symbol, pairs)


def growth_universe(
    as_of: date, growth: Mapping[str, str | Decimal], **kwargs: object
) -> dict[str, BarSeries]:
    return {
        s: growth_series(s, as_of, Decimal(str(g)), **kwargs)  # type: ignore[arg-type]
        for s, g in growth.items()
    }
