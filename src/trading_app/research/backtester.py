"""Offline, zero-lookahead monthly backtester with an Australian after-tax model.

Accounting (cash, units, lots, tax) is done in ``Decimal``; summary statistics
(volatility, Sharpe...) are computed in float from the resulting equity curve.

Simplifications (documented in reports):

* Prices are total-return adjusted, so dividends are reinvested implicitly and
  dividend income tax is not modelled for either the strategy or the benchmark.
* Australian CGT: FIFO lots, 50% discount for assets held more than 12 months,
  current-year and carried-forward losses applied to non-discount gains first.
  Tax is assessed at 30 June and deducted from portfolio cash.
* Slippage is charged as ``bps`` of each trade's notional, one way.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal

import numpy as np
import pandas as pd

from trading_app.domain.calendar import NyseCalendar, get_calendar
from trading_app.domain.models import BarSeries, Side
from trading_app.errors import DataIntegrityError
from trading_app.research.data import PriceFrame
from trading_app.strategies.base import Strategy

Execution = Literal["close", "next_open", "next_close"]
ZERO = Decimal(0)
BPS = Decimal("0.0001")
HALF = Decimal("0.5")


def au_financial_year(day: date) -> int:
    """Australian FY label: FY2027 = 1 Jul 2026 .. 30 Jun 2027."""
    return day.year + 1 if day.month >= 7 else day.year


@dataclass(frozen=True)
class BacktestConfig:
    initial_equity: Decimal = Decimal("100000")
    slippage_bps: Decimal = ZERO
    execution: Execution = "close"
    start: date | None = None
    end: date | None = None
    tax_rate: Decimal | None = None


@dataclass(frozen=True)
class Trade:
    day: date
    symbol: str
    side: Side
    units: Decimal
    price: Decimal
    cost: Decimal


@dataclass
class _Lot:
    acquired: date
    units: Decimal
    unit_cost: Decimal


@dataclass
class _TaxYear:
    discountable: Decimal = ZERO
    non_discount: Decimal = ZERO
    losses: Decimal = ZERO


def assess_cgt(year: _TaxYear, carried_loss: Decimal, rate: Decimal) -> tuple[Decimal, Decimal]:
    """Return (tax payable, loss carried forward) for one Australian FY."""
    losses = year.losses + carried_loss
    non_discount = year.non_discount
    discountable = year.discountable
    applied = min(losses, non_discount)
    non_discount -= applied
    losses -= applied
    applied = min(losses, discountable)
    discountable -= applied
    losses -= applied
    net_gain = non_discount + discountable * HALF
    return (net_gain * rate).quantize(Decimal("0.01")), losses


@dataclass
class BacktestResult:
    equity: pd.Series
    trades: list[Trade]
    allocations: list[tuple[date, dict[str, Decimal]]]
    taxes_by_fy: dict[int, Decimal] = field(default_factory=dict)
    final_unrealized_tax: Decimal = ZERO

    @property
    def buy_notional(self) -> Decimal:
        return sum((t.units * t.price for t in self.trades if t.side is Side.BUY), ZERO)


class Backtester:
    def __init__(
        self,
        strategy: Strategy,
        prices: PriceFrame,
        calendar: NyseCalendar | None = None,
    ) -> None:
        self.strategy = strategy
        self.frame = prices
        self.calendar = calendar or get_calendar()
        missing = strategy.universe - set(prices.close.columns)
        if missing:
            raise DataIntegrityError(f"price data missing symbols {sorted(missing)}")
        self.series: dict[str, BarSeries] = {
            s: v for s, v in prices.to_series().items() if s in strategy.universe or s == "SPY"
        }
        self._close = {s: dict(zip(v.dates, v.closes, strict=True)) for s, v in self.series.items()}
        self._open: dict[str, dict[date, Decimal]] = {}
        if prices.open is not None:
            for s in self.series:
                if s in prices.open.columns:
                    col = prices.open[s].dropna()
                    self._open[s] = {
                        pd.Timestamp(str(i)).date(): Decimal(repr(float(v))) for i, v in col.items()
                    }
        self.sessions: list[date] = sorted({d for v in self.series.values() for d in v.dates})

    # ------------------------------------------------------------------ helpers
    def _price(self, symbol: str, day: date, kind: Literal["close", "open"] = "close") -> Decimal:
        book = self._open.get(symbol, {}) if kind == "open" else self._close[symbol]
        px = book.get(day)
        if px is None:
            raise DataIntegrityError(f"no {kind} for {symbol} on {day}")
        return px

    def _mark(self, symbol: str, day: date, last: dict[str, Decimal]) -> Decimal:
        px = self._close[symbol].get(day)
        if px is not None:
            last[symbol] = px
            return px
        if symbol not in last:
            raise DataIntegrityError(f"no mark for {symbol} on {day}")
        return last[symbol]

    def _signal_dates(self, start: date, end: date) -> list[date]:
        known = set(self.sessions)
        return [d for d in self.calendar.month_end_sessions(start, end) if d in known]

    # --------------------------------------------------------------------- run
    def run(self, config: BacktestConfig) -> BacktestResult:
        if config.execution == "next_open" and not self._open:
            raise DataIntegrityError("next_open execution needs adjusted open prices")
        start = config.start or self.sessions[0]
        end = config.end or self.sessions[-1]
        sessions = [d for d in self.sessions if start <= d <= end]
        session_index = {d: i for i, d in enumerate(sessions)}

        # Execution schedule: exec_day -> (signal_day, weights)
        schedule: dict[date, tuple[date, dict[str, Decimal]]] = {}
        allocations: list[tuple[date, dict[str, Decimal]]] = []
        for signal_day in self._signal_dates(start, end):
            view = {s: v.truncate(signal_day) for s, v in self.series.items()}  # zero lookahead
            try:
                alloc = self.strategy.compute_targets(signal_day, view)
            except DataIntegrityError:
                continue  # insufficient history yet
            weights = dict(alloc.weights)
            allocations.append((signal_day, weights))
            if config.execution == "close":
                schedule[signal_day] = (signal_day, weights)
            else:
                i = session_index[signal_day]
                if i + 1 < len(sessions):
                    schedule[sessions[i + 1]] = (signal_day, weights)
        if not schedule:
            raise DataIntegrityError("not enough history for a single rebalance")

        first_exec = min(schedule)
        cash = config.initial_equity
        units: dict[str, Decimal] = defaultdict(lambda: ZERO)
        lots: dict[str, list[_Lot]] = defaultdict(list)
        trades: list[Trade] = []
        tax_years: dict[int, _TaxYear] = defaultdict(_TaxYear)
        taxes: dict[int, Decimal] = {}
        carried_loss = ZERO
        last_px: dict[str, Decimal] = {}
        curve: dict[date, float] = {}
        slip = config.slippage_bps * BPS

        for idx, day in enumerate(sessions):
            if day < first_exec:
                continue
            if day in schedule:
                _, weights = schedule[day]
                kind: Literal["close", "open"] = "open" if config.execution == "next_open" else "close"
                exec_px = {s: self._price(s, day, kind) for s in set(units) | set(weights)}
                value = cash + sum((units[s] * exec_px[s] for s in units), ZERO)
                deltas = {s: value * weights.get(s, ZERO) - units[s] * exec_px[s] for s in exec_px}
                est_cost = sum((abs(v) for v in deltas.values()), ZERO) * slip
                investable = value - est_cost
                # Sells first, then buys.
                for symbol in sorted(exec_px, key=lambda s: deltas[s]):
                    px = exec_px[symbol]
                    target_units = investable * weights.get(symbol, ZERO) / px
                    diff = target_units - units[symbol]
                    if diff == 0:
                        continue
                    notional = abs(diff) * px
                    cost = notional * slip
                    if diff < 0:
                        sell = -diff
                        cash += notional - cost
                        self._dispose(symbol, sell, px, cost, day, lots, tax_years)
                        trades.append(Trade(day, symbol, Side.SELL, sell, px, cost))
                    else:
                        cash -= notional + cost
                        lots[symbol].append(_Lot(day, diff, (notional + cost) / diff))
                        trades.append(Trade(day, symbol, Side.BUY, diff, px, cost))
                    units[symbol] = target_units
                for s in [s for s, u in units.items() if u == 0]:
                    del units[s]

            # Tax assessment at Australian financial-year end (last session in June).
            if config.tax_rate is not None:
                nxt = sessions[idx + 1] if idx + 1 < len(sessions) else None
                fy = au_financial_year(day)
                # The final (open) year is settled via final_unrealized_tax below.
                if nxt is not None and au_financial_year(nxt) != fy:
                    tax, carried_loss = assess_cgt(tax_years[fy], carried_loss, config.tax_rate)
                    taxes[fy] = tax
                    cash -= tax

            curve[day] = float(cash + sum((u * self._mark(s, day, last_px) for s, u in units.items()), ZERO))

        result = BacktestResult(
            equity=pd.Series(
                list(curve.values()),
                index=pd.DatetimeIndex([pd.Timestamp(d) for d in curve]),
                dtype=float,
                name="equity",
            ),
            trades=trades,
            allocations=allocations,
            taxes_by_fy=taxes,
        )
        if config.tax_rate is not None:
            end_day = sessions[-1]
            year = _TaxYear()
            for symbol, symbol_lots in lots.items():
                px = self._mark(symbol, end_day, last_px)
                for lot in symbol_lots:
                    gain = lot.units * (px - lot.unit_cost)
                    _book_gain(year, gain, lot.acquired, end_day)
            fy = au_financial_year(end_day)
            open_year = tax_years[fy]
            merged = _TaxYear(
                year.discountable + open_year.discountable,
                year.non_discount + open_year.non_discount,
                year.losses + open_year.losses,
            )
            result.final_unrealized_tax, _ = assess_cgt(merged, carried_loss, config.tax_rate)
        return result

    @staticmethod
    def _dispose(
        symbol: str,
        qty: Decimal,
        price: Decimal,
        cost: Decimal,
        day: date,
        lots: dict[str, list[_Lot]],
        tax_years: dict[int, _TaxYear],
    ) -> None:
        remaining = qty
        proceeds_per_unit = price - cost / qty
        book = tax_years[au_financial_year(day)]
        queue = lots[symbol]
        while remaining > 0 and queue:
            lot = queue[0]
            take = min(lot.units, remaining)
            _book_gain(book, take * (proceeds_per_unit - lot.unit_cost), lot.acquired, day)
            lot.units -= take
            remaining -= take
            if lot.units == 0:
                queue.pop(0)


def _held_over_12_months(acquired: date, disposed: date) -> bool:
    try:
        anniversary = acquired.replace(year=acquired.year + 1)
    except ValueError:  # 29 Feb
        anniversary = date(acquired.year + 1, 3, 1)
    return disposed > anniversary


def _book_gain(book: _TaxYear, gain: Decimal, acquired: date, disposed: date) -> None:
    if gain < 0:
        book.losses += -gain
    elif _held_over_12_months(acquired, disposed):
        book.discountable += gain
    else:
        book.non_discount += gain


# ------------------------------------------------------------------- statistics
@dataclass(frozen=True)
class Metrics:
    start: date
    end: date
    cagr: float
    volatility: float
    sharpe: float
    sortino: float
    max_drawdown: float
    calmar: float
    annual_turnover: float | None = None

    def as_row(self) -> dict[str, str]:
        def pct(x: float) -> str:
            return "n/a" if math.isnan(x) else f"{x * 100:.2f}%"

        def num(x: float) -> str:
            return "n/a" if math.isnan(x) else f"{x:.2f}"

        row = {
            "Period": f"{self.start} .. {self.end}",
            "CAGR": pct(self.cagr),
            "Vol": pct(self.volatility),
            "Sharpe": num(self.sharpe),
            "Sortino": num(self.sortino),
            "Max DD": pct(self.max_drawdown),
            "Calmar": num(self.calmar),
        }
        if self.annual_turnover is not None:
            row["Turnover/yr"] = pct(self.annual_turnover)
        return row


def compute_metrics(
    equity: pd.Series,
    risk_free: pd.Series | None = None,
    *,
    turnover_notional: float | None = None,
) -> Metrics:
    equity = equity.dropna()
    if len(equity) < 2:
        raise ValueError("need at least two equity points")
    idx = [pd.Timestamp(str(i)).date() for i in equity.index]
    start, end = idx[0], idx[-1]
    years = max((end - start).days / 365.25, 1e-9)
    values = equity.to_numpy(dtype=float)
    cagr = (values[-1] / values[0]) ** (1 / years) - 1
    rets = pd.Series(values[1:] / values[:-1] - 1, index=equity.index[1:])
    if risk_free is not None:
        rf = risk_free.reindex(equity.index).ffill().pct_change().reindex(rets.index).fillna(0.0)
        excess = rets - rf
    else:
        excess = rets
    vol = float(rets.std(ddof=1) * math.sqrt(252))
    ex_std = float(excess.std(ddof=1))
    sharpe = float(excess.mean() / ex_std * math.sqrt(252)) if ex_std > 0 else float("nan")
    downside = np.sqrt(np.mean(np.minimum(excess.to_numpy(dtype=float), 0.0) ** 2))
    sortino = float(excess.mean() / downside * math.sqrt(252)) if downside > 0 else float("nan")
    peak = np.maximum.accumulate(values)
    max_dd = float(np.min(values / peak - 1))
    calmar = cagr / abs(max_dd) if max_dd < 0 else float("nan")
    turnover = None
    if turnover_notional is not None:
        turnover = turnover_notional / float(np.mean(values)) / years
    return Metrics(start, end, float(cagr), vol, sharpe, sortino, max_dd, float(calmar), turnover)


def buy_and_hold(
    prices: PriceFrame,
    symbol: str,
    start: date,
    end: date,
    initial: Decimal = Decimal("100000"),
) -> pd.Series:
    col = prices.close[symbol].dropna()
    col = col[(col.index >= pd.Timestamp(start)) & (col.index <= pd.Timestamp(end))]
    curve: pd.Series = col / float(col.iloc[0]) * float(initial)
    return curve


def annual_returns(equity: pd.Series) -> dict[int, float]:
    out: dict[int, float] = {}
    by_year = equity.groupby(pd.DatetimeIndex(equity.index).year)
    prev: float | None = None
    for year, s in by_year:
        base = prev if prev is not None else float(s.iloc[0])
        out[int(str(year))] = float(s.iloc[-1]) / base - 1
        prev = float(s.iloc[-1])
    return out


def rolling_windows(
    equity: pd.Series, risk_free: pd.Series | None, months: int = 36, step_months: int = 12
) -> list[Metrics]:
    idx = pd.DatetimeIndex(equity.index)
    out: list[Metrics] = []
    cursor = idx[0]
    while True:
        stop = cursor + pd.DateOffset(months=months)
        if stop > idx[-1]:
            break
        window = equity[(idx >= cursor) & (idx <= stop)]
        if len(window) > 20:
            out.append(compute_metrics(window, risk_free))
        cursor = cursor + pd.DateOffset(months=step_months)
    return out


def slice_curve(equity: pd.Series, start: date | None, end: date | None = None) -> pd.Series:
    idx = pd.DatetimeIndex(equity.index)
    mask = np.ones(len(idx), dtype=bool)
    if start is not None:
        mask &= idx >= pd.Timestamp(start)
    if end is not None:
        mask &= idx <= pd.Timestamp(end)
    sliced: pd.Series = equity[mask]
    return sliced
