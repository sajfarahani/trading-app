"""USD -> AUD exchange rates for the ATO ledger.

Chain: S3 cache -> Frankfurter (ECB reference rates) -> RBA F11.1 CSV.
A lookup failure returns ``None`` (the row is flagged ``FX_PENDING_BACKFILL``)
and never fails order reconciliation.
"""

from __future__ import annotations

import csv
import io
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

FRANKFURTER_URL = "https://api.frankfurter.dev/v1"
RBA_F11_URL = "https://www.rba.gov.au/statistics/tables/csv/f11.1-data.csv"
MAX_STALENESS_DAYS = 7


@dataclass(frozen=True)
class FxRate:
    requested_date: date
    rate_date: date
    aud_per_usd: Decimal
    source: str


class FxProvider(Protocol):
    def usd_to_aud(self, day: date) -> FxRate | None: ...


def _retry[T](fn: Callable[[], T], attempts: int = 3) -> T:
    last: Exception | None = None
    for _ in range(attempts):
        try:
            return fn()
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            last = exc
    if last is None:  # pragma: no cover - attempts >= 1
        raise RuntimeError("no attempts made")
    raise last


class FrankfurterFx:
    def __init__(self, client: httpx.Client, base_url: str = FRANKFURTER_URL) -> None:
        self._client = client
        self._base = base_url.rstrip("/")

    def usd_to_aud(self, day: date) -> FxRate | None:
        def fetch() -> FxRate:
            resp = self._client.get(
                f"{self._base}/{day.isoformat()}", params={"base": "USD", "symbols": "AUD"}, timeout=10
            )
            resp.raise_for_status()
            body = resp.json()
            rate = Decimal(str(body["rates"]["AUD"]))
            if rate <= 0:
                raise ValueError("non-positive rate")
            return FxRate(day, date.fromisoformat(body["date"]), rate, "frankfurter-ecb")

        try:
            fx = _retry(fetch)
        except Exception as exc:
            logger.warning("frankfurter lookup failed for %s: %s", day, type(exc).__name__)
            return None
        if (day - fx.rate_date).days > MAX_STALENESS_DAYS:
            return None
        return fx


class RbaFx:
    """Parses the RBA F11.1 table (``FXRUSD`` = US$ per A$1)."""

    def __init__(self, client: httpx.Client, url: str = RBA_F11_URL) -> None:
        self._client = client
        self._url = url
        self._table: dict[date, Decimal] | None = None

    @staticmethod
    def parse(text: str) -> dict[date, Decimal]:
        rows = list(csv.reader(io.StringIO(text)))
        col: int | None = None
        table: dict[date, Decimal] = {}
        for row in rows:
            if not row:
                continue
            if row[0].strip().lower() == "series id":
                col = next((i for i, v in enumerate(row) if v.strip() == "FXRUSD"), None)
                continue
            if col is None or len(row) <= col:
                continue
            try:
                day = datetime.strptime(row[0].strip(), "%d-%b-%Y").replace(tzinfo=UTC).date()
                usd_per_aud = Decimal(row[col].strip())
            except (ValueError, InvalidOperation):
                continue
            if usd_per_aud > 0:
                table[day] = (Decimal(1) / usd_per_aud).quantize(Decimal("0.000001"))
        return table

    def usd_to_aud(self, day: date) -> FxRate | None:
        if self._table is None:
            try:

                def fetch() -> str:
                    resp = self._client.get(self._url, timeout=15)
                    resp.raise_for_status()
                    return resp.text

                self._table = self.parse(_retry(fetch))
            except Exception as exc:
                logger.warning("RBA F11 download failed: %s", type(exc).__name__)
                return None
        for back in range(MAX_STALENESS_DAYS + 1):
            candidate = day - timedelta(days=back)
            if candidate in self._table:
                return FxRate(day, candidate, self._table[candidate], "rba-f11")
        return None


class CacheStore(Protocol):
    def get_json(self, key: str) -> dict[str, str] | None: ...

    def put_json(self, key: str, payload: dict[str, str]) -> None: ...


class ChainedFx:
    def __init__(self, providers: Sequence[FxProvider], cache: CacheStore | None = None) -> None:
        self._providers = providers
        self._cache = cache

    def usd_to_aud(self, day: date) -> FxRate | None:
        key = f"fx-cache/USDAUD/{day.isoformat()}.json"
        if self._cache is not None:
            hit = self._cache.get_json(key)
            if hit:
                return FxRate(
                    day, date.fromisoformat(hit["rate_date"]), Decimal(hit["aud_per_usd"]), hit["source"]
                )
        for provider in self._providers:
            fx = provider.usd_to_aud(day)
            if fx is not None:
                if self._cache is not None:
                    self._cache.put_json(
                        key,
                        {
                            "rate_date": fx.rate_date.isoformat(),
                            "aud_per_usd": str(fx.aud_per_usd),
                            "source": fx.source,
                        },
                    )
                return fx
        return None
