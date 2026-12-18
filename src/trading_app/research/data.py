"""Offline price loaders for research (CSV/Parquet). Never used in production.

Supported layouts:

* Long file: columns ``date, symbol, close`` (optional ``open``).
* Directory of per-symbol files ``<SYMBOL>.csv`` / ``<SYMBOL>.parquet`` with a
  ``date`` column and an adjusted close column (``adj_close``, ``adjClose``,
  ``adjusted_close`` or ``close``) and optionally an adjusted open
  (``adj_open``, ``adjOpen`` or ``open``).

Prices must already be total-return adjusted (splits + dividends).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd

from trading_app.domain.models import BarSeries
from trading_app.errors import DataIntegrityError

CLOSE_COLUMNS = ("adj_close", "adjclose", "adjusted_close", "close")
OPEN_COLUMNS = ("adj_open", "adjopen", "open")


@dataclass(frozen=True)
class PriceFrame:
    """Wide adjusted closes (and optional opens): index=date, columns=symbols."""

    close: pd.DataFrame
    open: pd.DataFrame | None = None

    def to_series(self) -> dict[str, BarSeries]:
        result: dict[str, BarSeries] = {}
        for symbol in self.close.columns:
            col = self.close[symbol].dropna()
            result[str(symbol)] = BarSeries.from_pairs(
                str(symbol),
                ((_as_date(idx), Decimal(repr(float(v)))) for idx, v in col.items()),
            )
        return result


def _as_date(value: object) -> date:
    return pd.Timestamp(str(value)).date()


def _pick(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    lowered = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand in lowered:
            return lowered[cand]
    return None


def _read(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".parquet":
        return pd.read_parquet(path)
    return pd.read_csv(path, comment="#")


def _validate(frame: pd.DataFrame, name: str) -> None:
    if frame.index.has_duplicates:
        raise DataIntegrityError(f"{name}: duplicate dates")
    values = frame.to_numpy(dtype=float, na_value=float("nan"))
    if (values[~pd.isna(values)] <= 0).any():
        raise DataIntegrityError(f"{name}: non-positive prices")


def load_prices(path: str | Path) -> PriceFrame:
    p = Path(path)
    if p.is_dir():
        closes: dict[str, pd.Series] = {}
        opens: dict[str, pd.Series] = {}
        for f in sorted([*p.glob("*.csv"), *p.glob("*.parquet")]):
            df = _read(f)
            cols = [str(c) for c in df.columns]
            date_col = _pick(cols, ("date", "timestamp"))
            close_col = _pick(cols, CLOSE_COLUMNS)
            if date_col is None or close_col is None:
                raise DataIntegrityError(f"{f.name}: need date and adjusted close columns")
            idx = pd.to_datetime(df[date_col]).dt.tz_localize(None).dt.normalize()
            symbol = f.stem.upper()
            closes[symbol] = pd.Series(df[close_col].to_numpy(dtype=float), index=idx)
            open_col = _pick(cols, OPEN_COLUMNS)
            if open_col is not None:
                opens[symbol] = pd.Series(df[open_col].to_numpy(dtype=float), index=idx)
        close = pd.DataFrame(closes).sort_index()
        open_ = pd.DataFrame(opens).sort_index() if len(opens) == len(closes) else None
    else:
        df = _read(p)
        cols = [str(c) for c in df.columns]
        date_col = _pick(cols, ("date",))
        sym_col = _pick(cols, ("symbol", "ticker"))
        close_col = _pick(cols, CLOSE_COLUMNS)
        if date_col is None or sym_col is None or close_col is None:
            raise DataIntegrityError(f"{p.name}: long format needs date, symbol, close")
        df[date_col] = pd.to_datetime(df[date_col]).dt.tz_localize(None).dt.normalize()
        close = df.pivot(index=date_col, columns=sym_col, values=close_col).sort_index()
        open_col = _pick(cols, OPEN_COLUMNS)
        open_ = df.pivot(index=date_col, columns=sym_col, values=open_col).sort_index() if open_col else None
    close.columns = [str(c).upper() for c in close.columns]
    close.index.name = "date"
    _validate(close, "close")
    if open_ is not None:
        open_.columns = [str(c).upper() for c in open_.columns]
        _validate(open_, "open")
    return PriceFrame(close=close, open=open_)
