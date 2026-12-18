"""Immutable domain models. All money, quantities and prices are ``Decimal``."""

from __future__ import annotations

import bisect
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from trading_app.config import ALLOWED_SYMBOLS
from trading_app.errors import AllocationError, DataIntegrityError

ONE = Decimal("1")
ZERO = Decimal("0")


def to_decimal(value: object) -> Decimal:
    """Convert broker/JSON values to Decimal without binary-float artefacts."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise TypeError("bool is not a monetary value")
    if isinstance(value, int | float | str):
        return Decimal(str(value))
    raise TypeError(f"cannot convert {type(value).__name__} to Decimal")


@dataclass(frozen=True, slots=True)
class BarSeries:
    """Daily total-return-adjusted closes for one symbol, ascending by date."""

    symbol: str
    dates: tuple[date, ...]
    closes: tuple[Decimal, ...]
    _index: Mapping[date, int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if len(self.dates) != len(self.closes):
            raise DataIntegrityError(f"{self.symbol}: dates/closes length mismatch")
        if any(b <= a for a, b in zip(self.dates, self.dates[1:], strict=False)):
            raise DataIntegrityError(f"{self.symbol}: bar dates must be strictly ascending")
        object.__setattr__(self, "_index", MappingProxyType({d: i for i, d in enumerate(self.dates)}))

    @classmethod
    def from_pairs(cls, symbol: str, pairs: Iterable[tuple[date, Decimal]]) -> BarSeries:
        ordered = sorted(pairs, key=lambda p: p[0])
        return cls(symbol, tuple(d for d, _ in ordered), tuple(c for _, c in ordered))

    def __len__(self) -> int:
        return len(self.dates)

    @property
    def last_date(self) -> date | None:
        return self.dates[-1] if self.dates else None

    def close_on(self, day: date) -> Decimal | None:
        idx = self._index.get(day)
        return None if idx is None else self.closes[idx]

    def truncate(self, as_of: date) -> BarSeries:
        """Return bars on or before ``as_of`` (zero-lookahead view)."""
        end = bisect.bisect_right(self.dates, as_of)
        return BarSeries(self.symbol, self.dates[:end], self.closes[:end])

    def window(self, start: date, end: date) -> BarSeries:
        lo = bisect.bisect_left(self.dates, start)
        hi = bisect.bisect_right(self.dates, end)
        return BarSeries(self.symbol, self.dates[lo:hi], self.closes[lo:hi])


PriceData = Mapping[str, BarSeries]


@dataclass(frozen=True, slots=True)
class MomentumScore:
    symbol: str
    returns: tuple[tuple[int, Decimal], ...]  # (lookback months, total return)
    score: Decimal

    def to_json(self) -> dict[str, str | dict[str, str]]:
        return {
            "symbol": self.symbol,
            "score": str(self.score),
            "returns": {f"{k}m": str(r) for k, r in self.returns},
        }


class AllocationMode(StrEnum):
    OFFENSIVE = "OFFENSIVE"
    DEFENSIVE = "DEFENSIVE"


@dataclass(frozen=True, slots=True)
class TargetAllocation:
    strategy_id: str
    as_of_date: date
    weights: Mapping[str, Decimal]
    mode: AllocationMode
    safe_asset: str
    scores: Mapping[str, MomentumScore]

    def __post_init__(self) -> None:
        weights = {s: w for s, w in sorted(self.weights.items()) if w != ZERO}
        if not weights:
            raise AllocationError("allocation has no weights")
        if any(w < ZERO for w in weights.values()):
            raise AllocationError(f"negative weight in {weights}")
        total = sum(weights.values(), ZERO)
        if total != ONE:
            raise AllocationError(f"weights sum to {total}, expected exactly 1")
        bad = set(weights) - ALLOWED_SYMBOLS
        if bad:
            raise AllocationError(f"symbols outside whitelist: {sorted(bad)}")
        object.__setattr__(self, "weights", MappingProxyType(weights))
        object.__setattr__(self, "scores", MappingProxyType(dict(self.scores)))

    def to_json(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "as_of_date": self.as_of_date.isoformat(),
            "mode": self.mode.value,
            "safe_asset": self.safe_asset,
            "weights": {s: str(w) for s, w in self.weights.items()},
            "scores": {s: m.to_json() for s, m in sorted(self.scores.items())},
        }


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderStatus(StrEnum):
    NEW = "new"
    ACCEPTED = "accepted"
    PENDING_NEW = "pending_new"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    DONE_FOR_DAY = "done_for_day"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REPLACED = "replaced"
    PENDING_CANCEL = "pending_cancel"
    PENDING_REPLACE = "pending_replace"
    REJECTED = "rejected"
    SUSPENDED = "suspended"
    STOPPED = "stopped"
    CALCULATED = "calculated"
    ACCEPTED_FOR_BIDDING = "accepted_for_bidding"
    HELD = "held"
    #: Local-only: idempotency lock taken, not yet confirmed at the broker.
    LOCKED = "locked"
    #: Local-only: dry run, never sent.
    DRY_RUN = "dry_run"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_ORDER_STATUSES


TERMINAL_ORDER_STATUSES = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.EXPIRED,
        OrderStatus.REJECTED,
        OrderStatus.REPLACED,
        OrderStatus.DONE_FOR_DAY,
        OrderStatus.STOPPED,
        OrderStatus.SUSPENDED,
    }
)


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    equity: Decimal
    cash: Decimal
    buying_power: Decimal
    trading_blocked: bool = False
    account_blocked: bool = False

    @property
    def available_cash(self) -> Decimal:
        """Cash usable for buys: never more than cash, so margin is never used."""
        return max(ZERO, min(self.cash, self.buying_power))


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    qty: Decimal
    market_value: Decimal
    current_price: Decimal


@dataclass(frozen=True, slots=True)
class MarketClock:
    timestamp: datetime
    is_open: bool
    next_open: datetime
    next_close: datetime


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    timestamp: datetime


@dataclass(frozen=True, slots=True)
class OrderState:
    client_order_id: str
    broker_order_id: str | None
    symbol: str
    side: Side
    qty: Decimal
    limit_price: Decimal | None
    status: OrderStatus
    filled_qty: Decimal = ZERO
    filled_avg_price: Decimal | None = None
    filled_at: datetime | None = None

    @property
    def is_fully_filled(self) -> bool:
        return self.status is OrderStatus.FILLED and self.filled_qty >= self.qty


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """A desired trade before pricing/collaring."""

    symbol: str
    side: Side
    qty: Decimal
    reference_price: Decimal
    full_exit: bool = False

    @property
    def est_notional(self) -> Decimal:
        return self.qty * self.reference_price


@dataclass(frozen=True, slots=True)
class PlannedOrder:
    client_order_id: str
    symbol: str
    side: Side
    qty: Decimal
    limit_price: Decimal

    @property
    def max_notional(self) -> Decimal:
        return self.qty * self.limit_price


class PlanStatus(StrEnum):
    PENDING_EXECUTION = "PENDING_EXECUTION"
    COMPLETED = "COMPLETED"
    HALTED = "HALTED"
    PARTIAL_ATTENTION_REQUIRED = "PARTIAL_ATTENTION_REQUIRED"


@dataclass(frozen=True, slots=True)
class RebalancePlan:
    plan_ym: str  # "YYYY-MM" of the signal month
    strategy_id: str
    as_of_date: date
    exec_date: date
    status: PlanStatus
    target_weights: Mapping[str, Decimal]
    mode: AllocationMode
    safe_asset: str
    canary_score: Decimal | None
    scores_json: str
    s3_snapshot_uri: str
    attempt: int = 1
    status_reason: str = ""

    @property
    def ym_compact(self) -> str:
        return self.plan_ym.replace("-", "")

    @classmethod
    def from_allocation(
        cls,
        allocation: TargetAllocation,
        exec_date: date,
        s3_snapshot_uri: str,
        canary_symbol: str | None,
    ) -> RebalancePlan:
        canary = allocation.scores.get(canary_symbol) if canary_symbol else None
        return cls(
            plan_ym=allocation.as_of_date.strftime("%Y-%m"),
            strategy_id=allocation.strategy_id,
            as_of_date=allocation.as_of_date,
            exec_date=exec_date,
            status=PlanStatus.PENDING_EXECUTION,
            target_weights=dict(allocation.weights),
            mode=allocation.mode,
            safe_asset=allocation.safe_asset,
            canary_score=canary.score if canary else None,
            scores_json=json.dumps(
                {s: m.to_json() for s, m in sorted(allocation.scores.items())}, sort_keys=True
            ),
            s3_snapshot_uri=s3_snapshot_uri,
        )


@dataclass(frozen=True, slots=True)
class AccountActivity:
    """Non-trade account activity (deposits, withdrawals, dividends, fees...)."""

    activity_id: str
    activity_type: str
    activity_date: date
    net_amount: Decimal
    symbol: str | None = None
    qty: Decimal | None = None
    per_share_amount: Decimal | None = None
    description: str = ""

    #: Alpaca activity types that move money in or out of the account.
    CASH_FLOW_TYPES = frozenset({"CSD", "CSW", "JNLC", "ACATC"})

    @property
    def is_external_cash_flow(self) -> bool:
        return self.activity_type in self.CASH_FLOW_TYPES


@dataclass(frozen=True, slots=True)
class FillRecord:
    client_order_id: str
    broker_order_id: str
    symbol: str
    side: Side
    filled_qty: Decimal
    filled_avg_price: Decimal
    filled_at: datetime
    fees_usd: Decimal = ZERO

    @property
    def gross_usd(self) -> Decimal:
        return (self.filled_qty * self.filled_avg_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class SystemState:
    high_water_mark_usd: Decimal
    last_equity_usd: Decimal
    cumulative_net_deposits_usd: Decimal
    last_health_check_utc: str
    active_drawdown_pct: Decimal
    last_activity_date: date | None = None
