from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.helpers import growth_series, growth_universe
from trading_app.config import ALLOWED_SYMBOLS
from trading_app.domain.models import AllocationMode, BarSeries
from trading_app.errors import AllocationError, DataIntegrityError
from trading_app.research.data import load_prices
from trading_app.strategies.haa_balanced import HaaBalanced

AS_OF = date(2026, 10, 30)
FIXTURE = Path(__file__).parents[1] / "fixtures" / "haa_2026_10_synthetic.csv"

BASE_GROWTH = {
    "TIP": "0.004",
    "DBC": "0.030",
    "IWM": "0.025",
    "SPY": "0.020",
    "VEA": "0.015",
    "VWO": "0.010",
    "VNQ": "0.005",
    "IEF": "0.002",
    "TLT": "-0.010",
    "BIL": "0.003",
}


def universe(**overrides: str) -> dict[str, BarSeries]:
    return growth_universe(AS_OF, {**BASE_GROWTH, **overrides})


def q(x: str) -> Decimal:
    return Decimal(x)


def test_golden_fixture_october_2026() -> None:
    prices = load_prices(FIXTURE).to_series()
    alloc = HaaBalanced().compute_targets(AS_OF, prices)
    assert alloc.mode is AllocationMode.OFFENSIVE
    assert dict(alloc.weights) == {"DBC": q("0.25"), "IWM": q("0.25"), "SPY": q("0.25"), "VEA": q("0.25")}
    assert alloc.scores["TIP"].score > 0


def test_score_is_unweighted_mean_of_1_3_6_12_month_returns() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe())
    spy = alloc.scores["SPY"]
    g = q("1.02")
    expected = [(1, g - 1), (3, g**3 - 1), (6, g**6 - 1), (12, g**12 - 1)]
    for (k, r), (ek, er) in zip(spy.returns, expected, strict=True):
        assert k == ek
        assert abs(r - er) < q("0.000001")
    assert spy.score == sum((r for _, r in spy.returns), Decimal(0)) / 4


def test_negative_canary_goes_100pct_to_bil_when_bil_stronger() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe(TIP="-0.001", IEF="0.001"))
    assert alloc.mode is AllocationMode.DEFENSIVE
    assert dict(alloc.weights) == {"BIL": q("1.00")}


def test_negative_canary_goes_100pct_to_ief_when_ief_stronger() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe(TIP="-0.002", IEF="0.006"))
    assert dict(alloc.weights) == {"IEF": q("1.00")}
    assert alloc.safe_asset == "IEF"


def test_zero_canary_is_offensive() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe(TIP="0"))
    assert alloc.scores["TIP"].score == 0
    assert alloc.mode is AllocationMode.OFFENSIVE


def test_canary_transition_positive_to_negative() -> None:
    strat = HaaBalanced()
    assert strat.compute_targets(AS_OF, universe(TIP="0.0001")).mode is AllocationMode.OFFENSIVE
    assert strat.compute_targets(AS_OF, universe(TIP="-0.0001")).mode is AllocationMode.DEFENSIVE


def test_safe_asset_tie_breaks_to_bil() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe(TIP="-0.01", IEF="0.003", BIL="0.003"))
    assert dict(alloc.weights) == {"BIL": q("1.00")}


def test_negative_offensive_assets_fall_back_to_safe_asset() -> None:
    # Only DBC and IWM positive among the top 4.
    alloc = HaaBalanced().compute_targets(
        AS_OF, universe(SPY="-0.001", VEA="-0.002", VWO="-0.003", VNQ="-0.004", IEF="-0.0005")
    )
    assert dict(alloc.weights) == {"DBC": q("0.25"), "IWM": q("0.25"), "BIL": q("0.50")}


def test_zero_score_offensive_counts_as_non_positive() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe(VEA="0", VWO="-0.01", VNQ="-0.01", IEF="-0.01"))
    assert alloc.weights["BIL"] == q("0.25")
    assert "VEA" not in alloc.weights


def test_ief_consolidates_when_selected_and_safe() -> None:
    # IEF is in the top 4 (offensive) AND is the safe asset for a negative slot.
    alloc = HaaBalanced().compute_targets(
        AS_OF,
        universe(IEF="0.04", BIL="0.001", SPY="-0.001", VEA="-0.002", VWO="-0.003", VNQ="-0.004"),
    )
    assert alloc.safe_asset == "IEF"
    assert dict(alloc.weights) == {"IEF": q("0.50"), "DBC": q("0.25"), "IWM": q("0.25")}


def test_all_offensive_negative_with_positive_canary_is_all_safe() -> None:
    neg = {s: "-0.01" for s in ("SPY", "IWM", "VEA", "VWO", "VNQ", "DBC", "IEF", "TLT")}
    alloc = HaaBalanced().compute_targets(AS_OF, universe(**neg))
    assert dict(alloc.weights) == {"BIL": q("1.00")}
    assert alloc.mode is AllocationMode.OFFENSIVE


def test_offensive_ties_break_alphabetically() -> None:
    tie = {s: "0.01" for s in ("SPY", "IWM", "VEA", "VWO", "VNQ", "DBC", "TLT")}
    alloc = HaaBalanced().compute_targets(AS_OF, universe(**tie, IEF="0.001"))
    assert set(alloc.weights) == {"DBC", "IWM", "SPY", "TLT"}


def test_weights_sum_exactly_one_and_whitelisted() -> None:
    for tip in ("0.01", "-0.01"):
        alloc = HaaBalanced().compute_targets(AS_OF, universe(TIP=tip))
        assert sum(alloc.weights.values(), Decimal(0)) == Decimal("1")
        assert set(alloc.weights) <= ALLOWED_SYMBOLS
        assert all(isinstance(w, Decimal) for w in alloc.weights.values())


def test_sgov_substitutes_for_bil() -> None:
    prices = universe(TIP="-0.01")
    prices["SGOV"] = growth_series("SGOV", AS_OF, q("0.003"))
    del prices["BIL"]
    alloc = HaaBalanced(tbill_symbol="SGOV").compute_targets(AS_OF, prices)
    assert dict(alloc.weights) == {"SGOV": q("1.00")}


def test_missing_symbol_raises() -> None:
    prices = universe()
    del prices["VNQ"]
    with pytest.raises(DataIntegrityError):
        HaaBalanced().compute_targets(AS_OF, prices)


def test_missing_as_of_bar_raises() -> None:
    prices = universe()
    s = prices["SPY"]
    prices["SPY"] = BarSeries(s.symbol, s.dates[:-1], s.closes[:-1])
    with pytest.raises(DataIntegrityError):
        HaaBalanced().compute_targets(AS_OF, prices)


def _drop(series: BarSeries, drop: set[date]) -> BarSeries:
    pairs = [(d, c) for d, c in zip(series.dates, series.closes, strict=True) if d not in drop]
    return BarSeries.from_pairs(series.symbol, pairs)


def test_anchor_bar_forward_fills_at_most_two_sessions() -> None:
    prices = universe()
    # Anchor M-3 for 2026-10-30 is 2026-07-31; drop it and the session before.
    prices["SPY"] = _drop(prices["SPY"], {date(2026, 7, 31), date(2026, 7, 30)})
    HaaBalanced().compute_targets(AS_OF, prices)  # 2 sessions back: OK
    prices["SPY"] = _drop(prices["SPY"], {date(2026, 7, 29)})
    with pytest.raises(DataIntegrityError, match=r"no bar"):
        HaaBalanced().compute_targets(AS_OF, prices)


def test_non_positive_price_raises() -> None:
    prices = universe()
    s = prices["TLT"]
    idx = s.dates.index(date(2025, 10, 31))
    closes = list(s.closes)
    closes[idx] = Decimal(0)
    prices["TLT"] = replace(s, closes=tuple(closes))
    with pytest.raises(DataIntegrityError):
        HaaBalanced().compute_targets(AS_OF, prices)


def test_zero_lookahead_future_bars_are_ignored() -> None:
    base = universe()
    future = {
        s: growth_series(s, AS_OF, q("-0.2") if s != "BIL" else q("0.1"), end=AS_OF + timedelta(days=60))
        for s in base
    }
    # Splice: identical history up to AS_OF, wildly different afterwards.
    spliced = {
        s: BarSeries.from_pairs(
            s,
            [*zip(base[s].dates, base[s].closes, strict=True)]
            + [(d, c) for d, c in zip(future[s].dates, future[s].closes, strict=True) if d > AS_OF],
        )
        for s in base
    }
    a = HaaBalanced().compute_targets(AS_OF, base)
    b = HaaBalanced().compute_targets(AS_OF, spliced)
    assert dict(a.weights) == dict(b.weights)
    assert {k: v.score for k, v in a.scores.items()} == {k: v.score for k, v in b.scores.items()}


def test_target_allocation_rejects_bad_weights() -> None:
    alloc = HaaBalanced().compute_targets(AS_OF, universe())
    with pytest.raises(AllocationError):
        replace(alloc, weights={"SPY": q("0.5")})
    with pytest.raises(AllocationError):
        replace(alloc, weights={"QQQ": q("1")})
    with pytest.raises(AllocationError):
        replace(alloc, weights={"SPY": q("1.25"), "BIL": q("-0.25")})


def test_invalid_tbill_symbol() -> None:
    with pytest.raises(ValueError):
        HaaBalanced(tbill_symbol="SHV")
