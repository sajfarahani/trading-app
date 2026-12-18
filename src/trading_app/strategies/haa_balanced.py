"""Hybrid Asset Allocation - Balanced (Keller & Keuning, SSRN 4346906, 2023).

Exact rules (SPEC.md section 3.1):

1. ``safe = BIL`` if ``Score(BIL) >= Score(IEF)`` else ``IEF``.
2. ``Score(TIP) < 0`` -> 100% safe asset.
3. Otherwise rank the 8 offensive ETFs by ``(-score, ticker)``; take the top 4;
   each gets 25% if its own score is ``> 0``, else its 25% goes to ``safe``.

Score = mean of 1, 3, 6 and 12-month total returns to month-end closes.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from trading_app.config import HAA_CANARY, HAA_OFFENSIVE
from trading_app.domain.calendar import NyseCalendar, get_calendar
from trading_app.domain.models import (
    AllocationMode,
    MomentumScore,
    PriceData,
    TargetAllocation,
)
from trading_app.strategies.base import momentum_score

LOOKBACKS = (1, 3, 6, 12)
TOP_N = 4
SLOT_WEIGHT = Decimal("0.25")


class HaaBalanced:
    strategy_id = "haa"

    def __init__(self, tbill_symbol: str = "BIL", calendar: NyseCalendar | None = None) -> None:
        if tbill_symbol not in ("BIL", "SGOV"):
            raise ValueError("tbill_symbol must be BIL or SGOV")
        self.tbill = tbill_symbol
        self.canary = HAA_CANARY
        self.offensive = HAA_OFFENSIVE
        self.defensive = (tbill_symbol, "IEF")
        self._calendar = calendar

    @property
    def calendar(self) -> NyseCalendar:
        return self._calendar or get_calendar()

    @property
    def universe(self) -> frozenset[str]:
        return frozenset({self.canary, *self.offensive, *self.defensive})

    @property
    def max_lookback_months(self) -> int:
        return max(LOOKBACKS)

    def compute_targets(self, as_of_date: date, prices: PriceData) -> TargetAllocation:
        cal = self.calendar
        scores: dict[str, MomentumScore] = {
            s: momentum_score(s, prices, as_of_date, LOOKBACKS, cal) for s in sorted(self.universe)
        }
        tbill, ief = self.defensive
        safe = tbill if scores[tbill].score >= scores[ief].score else ief

        if scores[self.canary].score < 0:
            return TargetAllocation(
                strategy_id=self.strategy_id,
                as_of_date=as_of_date,
                weights={safe: Decimal("1.00")},
                mode=AllocationMode.DEFENSIVE,
                safe_asset=safe,
                scores=scores,
            )

        ranked = sorted(self.offensive, key=lambda s: (-scores[s].score, s))
        weights: dict[str, Decimal] = {}
        for symbol in ranked[:TOP_N]:
            holder = symbol if scores[symbol].score > 0 else safe
            weights[holder] = weights.get(holder, Decimal(0)) + SLOT_WEIGHT

        return TargetAllocation(
            strategy_id=self.strategy_id,
            as_of_date=as_of_date,
            weights=weights,
            mode=AllocationMode.OFFENSIVE,
            safe_asset=safe,
            scores=scores,
        )
