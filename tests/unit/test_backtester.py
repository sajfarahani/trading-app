from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_app.domain.calendar import get_calendar
from trading_app.domain.models import Side
from trading_app.errors import DataIntegrityError
from trading_app.research.backtester import (
    BacktestConfig,
    Backtester,
    _TaxYear,
    assess_cgt,
    au_financial_year,
    compute_metrics,
)
from trading_app.research.data import PriceFrame, load_prices
from trading_app.research.report import build_report
from trading_app.strategies.haa_balanced import HaaBalanced

SYMBOLS = ["TIP", "SPY", "IWM", "VEA", "VWO", "VNQ", "DBC", "IEF", "TLT", "BIL"]


def random_frame(start: str = "2018-01-01", end: str = "2022-12-31", seed: int = 7) -> PriceFrame:
    cal = get_calendar()
    days = pd.DatetimeIndex(
        [pd.Timestamp(d) for d in cal.sessions_in_range(date.fromisoformat(start), date.fromisoformat(end))]
    )
    rng = np.random.default_rng(seed)
    drift = {s: d for s, d in zip(SYMBOLS, np.linspace(-0.0002, 0.0006, len(SYMBOLS)), strict=True)}
    closes = {}
    opens = {}
    for s in SYMBOLS:
        r = rng.normal(drift[s], 0.01, len(days))
        c = 100 * np.exp(np.cumsum(r))
        closes[s] = np.round(c, 4)
        opens[s] = np.round(c * (1 + rng.normal(0, 0.002, len(days))), 4)
    return PriceFrame(close=pd.DataFrame(closes, index=days), open=pd.DataFrame(opens, index=days))


def test_backtest_runs_and_rebalances_monthly() -> None:
    res = Backtester(HaaBalanced(), random_frame()).run(BacktestConfig())
    # first signal needs 12 months of history -> first rebalance at end of Jan 2019
    assert res.allocations[0][0] == date(2019, 1, 31)
    assert res.equity.index[0] == pd.Timestamp("2019-01-31")
    assert len(res.allocations) == 48
    for _, w in res.allocations:
        assert sum(w.values(), Decimal(0)) == 1
    assert res.equity.iloc[0] == pytest.approx(100000, rel=1e-9)


def test_zero_lookahead_future_shock_does_not_change_past_signals() -> None:
    frame = random_frame()
    base = Backtester(HaaBalanced(), frame).run(BacktestConfig())
    shocked_close = frame.close.copy()
    shocked_close.loc[shocked_close.index > pd.Timestamp("2021-06-30"), "TIP"] *= 0.01
    shocked = Backtester(HaaBalanced(), PriceFrame(shocked_close, frame.open)).run(BacktestConfig())
    before = [a for a in base.allocations if a[0] <= date(2021, 6, 30)]
    assert before == [a for a in shocked.allocations if a[0] <= date(2021, 6, 30)]
    later = pd.Timestamp("2021-06-30")
    assert base.equity[base.equity.index <= later].equals(shocked.equity[shocked.equity.index <= later])


def test_slippage_reduces_returns_monotonically() -> None:
    bt = Backtester(HaaBalanced(), random_frame())
    finals = [bt.run(BacktestConfig(slippage_bps=Decimal(b))).equity.iloc[-1] for b in (0, 10, 25)]
    assert finals[0] > finals[1] > finals[2]


def test_next_open_execution_lags_one_session() -> None:
    bt = Backtester(HaaBalanced(), random_frame())
    res = bt.run(BacktestConfig(execution="next_open"))
    first_trade = min(t.day for t in res.trades)
    assert first_trade == date(2019, 2, 1)


def test_next_open_requires_open_prices() -> None:
    frame = random_frame()
    with pytest.raises(DataIntegrityError):
        Backtester(HaaBalanced(), PriceFrame(frame.close)).run(BacktestConfig(execution="next_open"))


def test_sells_precede_buys_each_rebalance_and_no_negative_units() -> None:
    res = Backtester(HaaBalanced(), random_frame()).run(BacktestConfig(slippage_bps=Decimal(10)))
    by_day: dict[date, list[Side]] = {}
    for t in res.trades:
        by_day.setdefault(t.day, []).append(t.side)
        assert t.units > 0
    for sides in by_day.values():
        if Side.BUY in sides and Side.SELL in sides:
            assert max(i for i, s in enumerate(sides) if s is Side.SELL) < min(
                i for i, s in enumerate(sides) if s is Side.BUY
            )


def test_missing_universe_symbol_rejected() -> None:
    frame = random_frame()
    with pytest.raises(DataIntegrityError):
        Backtester(HaaBalanced(), PriceFrame(frame.close.drop(columns=["VNQ"])))


def test_au_financial_year() -> None:
    assert au_financial_year(date(2026, 6, 30)) == 2026
    assert au_financial_year(date(2026, 7, 1)) == 2027


def test_cgt_losses_hit_non_discount_gains_first() -> None:
    year = _TaxYear(discountable=Decimal(1000), non_discount=Decimal(500), losses=Decimal(700))
    tax, carried = assess_cgt(year, Decimal(0), Decimal("0.32"))
    # 500 non-discount absorbed, 200 off discountable -> 800 * 50% = 400 taxable
    assert tax == Decimal("128.00")
    assert carried == 0


def test_cgt_net_loss_carries_forward() -> None:
    tax, carried = assess_cgt(_TaxYear(losses=Decimal(300)), Decimal(100), Decimal("0.47"))
    assert tax == 0
    assert carried == Decimal(400)


def test_tax_rate_reduces_terminal_wealth() -> None:
    bt = Backtester(HaaBalanced(), random_frame())
    pre = bt.run(BacktestConfig())
    post = bt.run(BacktestConfig(tax_rate=Decimal("0.47")))
    assert sum(post.taxes_by_fy.values(), Decimal(0)) > 0
    assert post.equity.iloc[-1] < pre.equity.iloc[-1]


def test_metrics_on_known_curve() -> None:
    idx = pd.DatetimeIndex(pd.bdate_range("2020-01-01", periods=253))
    equity = pd.Series(np.linspace(100, 110, 253), index=idx)
    equity.iloc[100] = 95  # dip
    m = compute_metrics(equity)
    assert m.max_drawdown < 0
    assert m.cagr > 0
    assert m.calmar == pytest.approx(m.cagr / abs(m.max_drawdown))


def test_report_contains_all_sections() -> None:
    rep = build_report(HaaBalanced(), random_frame("2018-01-01", "2024-06-28"))
    md = rep.to_markdown()
    for heading in (
        "Performance by period",
        "Friction sensitivity",
        "Execution-lag",
        "Calendar-year returns",
        "Walk-forward",
        "Australian after-tax",
    ):
        assert heading in md
    assert len(rep.friction) == 3
    assert len(rep.after_tax) == 3


def test_load_prices_directory(tmp_path: Path) -> None:
    d = tmp_path
    pd.DataFrame(
        {"date": ["2024-01-02", "2024-01-03"], "adjClose": [10.0, 11.0], "adjOpen": [9.9, 10.5]}
    ).to_csv(d / "spy.csv", index=False)
    frame = load_prices(d)
    assert list(frame.close.columns) == ["SPY"]
    assert frame.open is not None
    series = frame.to_series()["SPY"]
    assert series.close_on(date(2024, 1, 3)) == Decimal("11.0")


def test_load_prices_rejects_non_positive(tmp_path: Path) -> None:
    d = tmp_path
    pd.DataFrame({"date": ["2024-01-02"], "close": [0.0]}).to_csv(d / "bil.csv", index=False)
    with pytest.raises(DataIntegrityError):
        load_prices(d)
