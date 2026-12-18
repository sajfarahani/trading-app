"""Optional plugin: Gary Antonacci's Global Equities Momentum (GEM), 2014.

* Absolute momentum: if SPY's 12-month total return > the T-bill ETF's
  12-month total return, hold equities; otherwise hold the defensive asset.
* Relative momentum: when holding equities, pick the stronger of SPY (US) and
  ACWX (international ex-US) by 12-month total return (tie: SPY).
* Defensive asset: AGG (classic) or BIL (configurable).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from trading_app.domain.calendar import NyseCalendar, get_calendar
from trading_app.domain.models import AllocationMode, PriceData, TargetAllocation
from trading_app.strategies.base import momentum_score

LOOKBACKS = (12,)


class DualMomentumGem:
    strategy_id = "gem"

    def __init__(
        self,
        defensive: Literal["AGG", "BIL"] = "AGG",
        tbill_symbol: str = "BIL",
        calendar: NyseCalendar | None = None,
    ) -> None:
        self.us = "SPY"
        self.intl = "ACWX"
        self.tbill = tbill_symbol
        self.defensive = defensive
        self._calendar = calendar

    @property
    def calendar(self) -> NyseCalendar:
        return self._calendar or get_calendar()

    @property
    def universe(self) -> frozenset[str]:
        return frozenset({self.us, self.intl, self.tbill, self.defensive})

    @property
    def max_lookback_months(self) -> int:
        return max(LOOKBACKS)

    def compute_targets(self, as_of_date: date, prices: PriceData) -> TargetAllocation:
        cal = self.calendar
        scores = {s: momentum_score(s, prices, as_of_date, LOOKBACKS, cal) for s in sorted(self.universe)}
        if scores[self.us].score > scores[self.tbill].score:
            pick = self.us if scores[self.us].score >= scores[self.intl].score else self.intl
            mode = AllocationMode.OFFENSIVE
        else:
            pick = self.defensive
            mode = AllocationMode.DEFENSIVE
        return TargetAllocation(
            strategy_id=self.strategy_id,
            as_of_date=as_of_date,
            weights={pick: Decimal("1.00")},
            mode=mode,
            safe_asset=self.defensive,
            scores=scores,
        )
