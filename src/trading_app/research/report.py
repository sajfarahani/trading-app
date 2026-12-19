"""Builds the offline validation report required by SPEC.md section 8."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import pandas as pd

from trading_app.research.backtester import (
    BacktestConfig,
    Backtester,
    Execution,
    Metrics,
    annual_returns,
    buy_and_hold,
    compute_metrics,
    rolling_windows,
    slice_curve,
)
from trading_app.research.data import PriceFrame
from trading_app.strategies.base import Strategy

SUB_PERIODS: tuple[tuple[str, date | None], ...] = (
    ("Full period", None),
    ("2008-2026", date(2008, 1, 1)),
    ("2020-2026", date(2020, 1, 1)),
    ("Post-publication OOS (Feb 2023+)", date(2023, 2, 1)),
)
FRICTIONS_BPS = (Decimal(0), Decimal(10), Decimal(25))
AU_TAX_RATES = (Decimal("0.32"), Decimal("0.39"), Decimal("0.47"))
BENCHMARK = "SPY"


@dataclass
class ResearchReport:
    strategy_id: str
    periods: list[tuple[str, Metrics, Metrics | None]] = field(default_factory=list)
    friction: list[tuple[Decimal, Metrics]] = field(default_factory=list)
    execution_lag: list[tuple[str, Metrics]] = field(default_factory=list)
    calendar_years: list[tuple[int, float, float | None]] = field(default_factory=list)
    walk_forward: list[Metrics] = field(default_factory=list)
    after_tax: list[tuple[Decimal, float, float, float]] = field(default_factory=list)
    final_allocation: tuple[date, dict[str, Decimal]] | None = None

    def to_markdown(self) -> str:
        lines = [f"# Offline validation report: `{self.strategy_id}`", ""]
        lines += [
            "> Backtest, not live performance. Prices are total-return adjusted; dividend",
            "> income tax is not modelled. Results depend entirely on the input data.",
            "",
            "## Performance by period (0 bps, trade at signal close)",
            "",
        ]
        rows = []
        for name, m, bench in self.periods:
            rows.append({"Window": name, **m.as_row()})
            if bench is not None:
                rows.append({"Window": f"{name} - {BENCHMARK} buy & hold", **bench.as_row()})
        lines += [_table(rows), "", "## Friction sensitivity (one-way slippage)", ""]
        lines += [
            _table([{"Slippage": f"{bps} bps", **m.as_row()} for bps, m in self.friction]),
            "",
            "## Execution-lag realism check",
            "",
            _table([{"Execution": name, **m.as_row()} for name, m in self.execution_lag]),
            "",
            "## Calendar-year returns",
            "",
            _table(
                [
                    {
                        "Year": str(y),
                        "Strategy": f"{r * 100:.2f}%",
                        BENCHMARK: "n/a" if b is None else f"{b * 100:.2f}%",
                    }
                    for y, r, b in self.calendar_years
                ]
            ),
            "",
            "## Walk-forward windows (rolling 36 months, 12-month step)",
            "",
            _table([m.as_row() for m in self.walk_forward]),
            "",
            "## Australian after-tax comparison (CGT, 50% discount > 12 months)",
            "",
            _table(
                [
                    {
                        "Marginal rate": f"{rate * 100:.0f}%",
                        "Strategy after-tax CAGR": f"{s * 100:.2f}%",
                        f"{BENCHMARK} B&H after-tax CAGR (liquidated)": f"{b * 100:.2f}%",
                        f"{BENCHMARK} B&H CAGR (deferred, unrealised)": f"{d * 100:.2f}%",
                    }
                    for rate, s, b, d in self.after_tax
                ]
            ),
        ]
        if self.final_allocation:
            day, weights = self.final_allocation
            lines += [
                "",
                f"## Latest signal ({day})",
                "",
                _table([{"Symbol": s, "Weight": str(w)} for s, w in sorted(weights.items())]),
            ]
        return "\n".join(lines) + "\n"


def _table(rows: list[dict[str, str]]) -> str:
    if not rows:
        return "_(no data)_"
    headers = list(rows[0].keys())
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(r.get(h, "") for h in headers) + " |" for r in rows]
    return "\n".join(out)


def _after_tax_cagr(equity: pd.Series, final_tax: Decimal) -> float:
    start, end = pd.Timestamp(equity.index[0]), pd.Timestamp(equity.index[-1])
    years = max((end - start).days / 365.25, 1e-9)
    terminal = float(equity.iloc[-1]) - float(final_tax)
    return float((terminal / float(equity.iloc[0])) ** (1 / years) - 1)


def _cagr(equity: pd.Series) -> float:
    start, end = pd.Timestamp(equity.index[0]), pd.Timestamp(equity.index[-1])
    years = max((end - start).days / 365.25, 1e-9)
    return float((float(equity.iloc[-1]) / float(equity.iloc[0])) ** (1 / years) - 1)


def build_report(
    strategy: Strategy,
    prices: PriceFrame,
    *,
    start: date | None = None,
    end: date | None = None,
) -> ResearchReport:
    bt = Backtester(strategy, prices)
    base = bt.run(BacktestConfig(start=start, end=end))
    equity = base.equity
    rf = prices.close["BIL"] if "BIL" in prices.close.columns else None
    first, last = equity.index[0].date(), equity.index[-1].date()
    bench_curve = buy_and_hold(prices, BENCHMARK, first, last) if BENCHMARK in prices.close.columns else None

    report = ResearchReport(strategy_id=strategy.strategy_id)
    for name, period_start in SUB_PERIODS:
        curve = slice_curve(equity, period_start)
        if len(curve) < 2:
            continue
        turnover = float(
            sum(
                t.units * t.price
                for t in base.trades
                if t.side.value == "buy" and (period_start is None or t.day >= period_start)
            )
        )
        m = compute_metrics(curve, rf, turnover_notional=turnover)
        bench = None
        if bench_curve is not None:
            b = slice_curve(bench_curve, period_start)
            bench = compute_metrics(b, rf) if len(b) > 1 else None
        report.periods.append((name, m, bench))

    for bps in FRICTIONS_BPS:
        res = bt.run(BacktestConfig(start=start, end=end, slippage_bps=bps))
        report.friction.append((bps, compute_metrics(res.equity, rf)))

    lag_mode: Execution = "next_open" if prices.open is not None else "next_close"
    report.execution_lag.append(("Signal at close, trade at same close", compute_metrics(equity, rf)))
    lagged = bt.run(BacktestConfig(start=start, end=end, execution=lag_mode, slippage_bps=Decimal(10)))
    label = "next-day open" if lag_mode == "next_open" else "next-day close (no open data)"
    report.execution_lag.append(
        (f"Signal at close, trade at {label}, 10 bps", compute_metrics(lagged.equity, rf))
    )

    strat_years = annual_returns(equity)
    bench_years = annual_returns(bench_curve) if bench_curve is not None else {}
    report.calendar_years = [(y, r, bench_years.get(y)) for y, r in strat_years.items()]
    report.walk_forward = rolling_windows(equity, rf)

    for rate in AU_TAX_RATES:
        taxed = bt.run(BacktestConfig(start=start, end=end, tax_rate=rate, slippage_bps=Decimal(10)))
        s_cagr = _after_tax_cagr(taxed.equity, taxed.final_unrealized_tax)
        if bench_curve is not None:
            gain = Decimal(repr(float(bench_curve.iloc[-1] - bench_curve.iloc[0])))
            bench_tax = max(gain, Decimal(0)) * Decimal("0.5") * rate
            b_cagr = _after_tax_cagr(bench_curve, bench_tax)
            d_cagr = _cagr(bench_curve)
        else:
            b_cagr = d_cagr = float("nan")
        report.after_tax.append((rate, s_cagr, b_cagr, d_cagr))

    if base.allocations:
        report.final_allocation = base.allocations[-1]
    return report
