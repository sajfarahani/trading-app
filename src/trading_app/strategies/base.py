"""Strategy protocol and shared momentum helpers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Protocol, runtime_checkable

from trading_app.domain.calendar import NyseCalendar
from trading_app.domain.models import BarSeries, MomentumScore, PriceData, TargetAllocation
from trading_app.errors import DataIntegrityError

#: A missing anchor bar may be filled from at most this many prior sessions.
MAX_FORWARD_FILL_SESSIONS = 2


@runtime_checkable
class Strategy(Protocol):
    strategy_id: str

    @property
    def universe(self) -> frozenset[str]: ...

    @property
    def max_lookback_months(self) -> int: ...

    def compute_targets(self, as_of_date: date, prices: PriceData) -> TargetAllocation: ...


def price_on_or_before(series: BarSeries, session: date, calendar: NyseCalendar, *, max_fill: int) -> Decimal:
    """Close on ``session``; if absent, from up to ``max_fill`` prior sessions.

    Raises ``DataIntegrityError`` if nothing usable exists or the price is not
    strictly positive. Never substitutes zero.
    """
    candidate = session
    for _ in range(max_fill + 1):
        close = series.close_on(candidate)
        if close is not None:
            if close <= 0:
                raise DataIntegrityError(
                    f"{series.symbol}: non-positive close {close} on {candidate}",
                    reason_code="NON_POSITIVE_PRICE",
                )
            return close
        candidate = calendar.previous_session(candidate)
    raise DataIntegrityError(
        f"{series.symbol}: no bar on {session} (or {max_fill} sessions before)",
        reason_code="MISSING_ANCHOR_BAR",
    )


def momentum_score(
    symbol: str,
    prices: PriceData,
    as_of: date,
    lookbacks: Sequence[int],
    calendar: NyseCalendar,
) -> MomentumScore:
    """Unweighted mean of total returns over the given month-end lookbacks.

    ``P_0`` must be the bar stamped exactly on ``as_of``; anchors are the last
    NYSE session of month M-k. Only data on or before ``as_of`` is consulted.
    """
    series = prices.get(symbol)
    if series is None:
        raise DataIntegrityError(f"no price series for {symbol}", reason_code="MISSING_SYMBOL")
    p0 = price_on_or_before(series, as_of, calendar, max_fill=0)
    returns: list[tuple[int, Decimal]] = []
    for k in lookbacks:
        anchor = calendar.lookback_anchor(as_of, k)
        pk = price_on_or_before(series, anchor, calendar, max_fill=MAX_FORWARD_FILL_SESSIONS)
        returns.append((k, p0 / pk - 1))
    score = sum((r for _, r in returns), Decimal(0)) / Decimal(len(returns))
    return MomentumScore(symbol=symbol, returns=tuple(returns), score=score)
