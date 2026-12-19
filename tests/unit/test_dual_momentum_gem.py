from __future__ import annotations

from datetime import date
from decimal import Decimal

from tests.helpers import growth_universe
from trading_app.domain.models import AllocationMode
from trading_app.strategies import build_strategy
from trading_app.strategies.dual_momentum_gem import DualMomentumGem

AS_OF = date(2026, 10, 30)


def run(defensive: str = "AGG", **growth: str) -> dict[str, Decimal]:
    base = {"SPY": "0.01", "ACWX": "0.005", "BIL": "0.003", "AGG": "0.002"}
    prices = growth_universe(AS_OF, {**base, **growth})
    strat = DualMomentumGem(defensive=defensive)  # type: ignore[arg-type]
    return dict(strat.compute_targets(AS_OF, prices).weights)


def test_us_equities_when_spy_beats_tbills_and_acwx() -> None:
    assert run() == {"SPY": Decimal("1.00")}


def test_international_when_acwx_stronger() -> None:
    assert run(ACWX="0.02") == {"ACWX": Decimal("1.00")}


def test_relative_tie_goes_to_spy() -> None:
    assert run(ACWX="0.01") == {"SPY": Decimal("1.00")}


def test_defensive_agg_when_spy_below_tbills() -> None:
    assert run(SPY="0.001", ACWX="0.05") == {"AGG": Decimal("1.00")}


def test_defensive_can_be_bil() -> None:
    assert run(defensive="BIL", SPY="-0.01") == {"BIL": Decimal("1.00")}


def test_absolute_momentum_tie_is_defensive() -> None:
    prices = growth_universe(AS_OF, {"SPY": "0.003", "ACWX": "0.01", "BIL": "0.003", "AGG": "0"})
    alloc = DualMomentumGem().compute_targets(AS_OF, prices)
    assert alloc.mode is AllocationMode.DEFENSIVE


def test_registry() -> None:
    assert build_strategy("gem").strategy_id == "gem"
    assert build_strategy("haa").strategy_id == "haa"
