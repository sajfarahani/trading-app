"""Immutable S3 audit trail and the ATO CSV tax ledger.

* Bar snapshots and decision JSONs are written once with ``If-None-Match: *``.
* Ledger CSVs live at ``ato-tax-ledger/FY{au_fy}/{trades,income}.csv`` and are
  rewritten with an ``If-Match`` ETag guard, de-duplicated by row id, so a
  retried Lambda never double-logs a fill. Bucket versioning (and Object Lock
  on live) preserves every prior version.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from botocore.exceptions import ClientError

from trading_app.audit.fx import FxProvider
from trading_app.domain.calendar import NEW_YORK
from trading_app.domain.models import AccountActivity, FillRecord, PriceData
from trading_app.errors import TradingAppError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

SYDNEY = ZoneInfo("Australia/Sydney")
CENTS = Decimal("0.01")
FX_OK = "OK"
FX_PENDING = "FX_PENDING_BACKFILL"

TRADE_COLUMNS = (
    "client_order_id",
    "broker_order_id",
    "trade_datetime_utc",
    "trade_date_et",
    "contract_date_sydney",
    "au_fy",
    "symbol",
    "side",
    "quantity",
    "price_usd",
    "gross_usd",
    "fees_usd",
    "net_usd",
    "aud_per_usd",
    "fx_rate_date",
    "fx_source",
    "gross_aud",
    "net_aud",
    "fx_status",
)
INCOME_COLUMNS = (
    "activity_id",
    "activity_type",
    "date",
    "au_fy",
    "symbol",
    "quantity",
    "per_share_usd",
    "net_amount_usd",
    "aud_per_usd",
    "fx_rate_date",
    "fx_source",
    "net_amount_aud",
    "description",
    "fx_status",
)


def au_fy(day: date) -> int:
    """FY2027 = 1 July 2026 .. 30 June 2027."""
    return day.year + 1 if day.month >= 7 else day.year


class LedgerConflictError(TradingAppError):
    reason_code = "LEDGER_CONFLICT"


@dataclass(frozen=True)
class TaxLedgerRow:
    values: Mapping[str, str]

    @property
    def row_id(self) -> str:
        return self.values.get("client_order_id") or self.values["activity_id"]


class S3Ledger:
    def __init__(self, client: S3Client, bucket: str, fx: FxProvider | None = None) -> None:
        self._s3 = client
        self._bucket = bucket
        self.fx = fx

    def uri(self, key: str) -> str:
        return f"s3://{self._bucket}/{key}"

    # --------------------------------------------------------- primitives
    def put_immutable(self, key: str, body: bytes, content_type: str = "application/json") -> str:
        """Write once. Re-writing identical content is a no-op; different content is refused."""
        try:
            self._s3.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                IfNoneMatch="*",
                ServerSideEncryption="AES256",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "412"):
                raise
            existing = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"].read()
            if existing != body:
                raise LedgerConflictError(f"refusing to overwrite immutable object {key}") from None
        return self.uri(key)

    def get_json(self, key: str) -> dict[str, str] | None:
        try:
            body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        data = json.loads(body)
        return {str(k): str(v) for k, v in data.items()}

    def put_json(self, key: str, payload: dict[str, str]) -> None:
        self.put_immutable(key, json.dumps(payload, sort_keys=True).encode())

    # ------------------------------------------------------- audit objects
    def write_bar_snapshot(self, strategy_id: str, as_of: date, prices: PriceData) -> str:
        payload = {
            "as_of": as_of.isoformat(),
            "source": "alpaca-sip-daily-adjustment-all",
            "bars": {
                s: [[d.isoformat(), str(c)] for d, c in zip(v.dates, v.closes, strict=True)]
                for s, v in sorted(prices.items())
            },
        }
        key = f"bars/{as_of:%Y-%m}/{strategy_id}-{as_of.isoformat()}.json"
        return self.put_immutable(key, json.dumps(payload, sort_keys=True).encode())

    def write_decision(self, strategy_id: str, as_of: date, decision: Mapping[str, Any]) -> str:
        key = f"decisions/{as_of:%Y-%m}/{strategy_id}-{as_of.isoformat()}.json"
        return self.put_immutable(key, json.dumps(decision, sort_keys=True, default=str).encode())

    # -------------------------------------------------------------- ledger
    def _read_csv(self, key: str) -> tuple[list[dict[str, str]], str | None]:
        try:
            obj = self._s3.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return [], None
            raise
        text = obj["Body"].read().decode("utf-8")
        return list(csv.DictReader(io.StringIO(text))), obj["ETag"]

    def _append(self, key: str, columns: Sequence[str], rows: Iterable[TaxLedgerRow], id_col: str) -> int:
        existing, etag = self._read_csv(key)
        seen = {r[id_col] for r in existing}
        new = [r for r in rows if r.row_id not in seen]
        if not new:
            return 0
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(columns), lineterminator="\n")
        writer.writeheader()
        for old in existing:
            writer.writerow({c: old.get(c, "") for c in columns})
        for row in new:
            writer.writerow({c: row.values.get(c, "") for c in columns})
        kwargs: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": buf.getvalue().encode(),
            "ContentType": "text/csv",
            "ServerSideEncryption": "AES256",
        }
        if etag is None:
            kwargs["IfNoneMatch"] = "*"
        else:
            kwargs["IfMatch"] = etag
        try:
            self._s3.put_object(**kwargs)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("PreconditionFailed", "412"):
                raise LedgerConflictError(f"concurrent ledger write on {key}") from None
            raise
        return len(new)

    def _fx(self, day: date) -> tuple[str, str, str, Decimal | None, str]:
        fx = self.fx.usd_to_aud(day) if self.fx else None
        if fx is None:
            return "", "", "", None, FX_PENDING
        return str(fx.aud_per_usd), fx.rate_date.isoformat(), fx.source, fx.aud_per_usd, FX_OK

    def trade_row(self, fill: FillRecord) -> TaxLedgerRow:
        sydney_day = fill.filled_at.astimezone(SYDNEY).date()
        rate_s, rate_date, source, rate, status = self._fx(sydney_day)
        gross = fill.gross_usd
        net = gross + fill.fees_usd if fill.side.value == "buy" else gross - fill.fees_usd
        return TaxLedgerRow(
            {
                "client_order_id": fill.client_order_id,
                "broker_order_id": fill.broker_order_id,
                "trade_datetime_utc": fill.filled_at.isoformat(),
                "trade_date_et": fill.filled_at.astimezone(NEW_YORK).date().isoformat(),
                "contract_date_sydney": sydney_day.isoformat(),
                "au_fy": str(au_fy(sydney_day)),
                "symbol": fill.symbol,
                "side": fill.side.value,
                "quantity": str(fill.filled_qty),
                "price_usd": str(fill.filled_avg_price),
                "gross_usd": str(gross),
                "fees_usd": str(fill.fees_usd),
                "net_usd": str(net),
                "aud_per_usd": rate_s,
                "fx_rate_date": rate_date,
                "fx_source": source,
                "gross_aud": str((gross * rate).quantize(CENTS, rounding=ROUND_HALF_UP)) if rate else "",
                "net_aud": str((net * rate).quantize(CENTS, rounding=ROUND_HALF_UP)) if rate else "",
                "fx_status": status,
            }
        )

    def append_fills(self, fills: Sequence[FillRecord]) -> int:
        by_fy: dict[int, list[TaxLedgerRow]] = {}
        for fill in fills:
            row = self.trade_row(fill)
            by_fy.setdefault(int(row.values["au_fy"]), []).append(row)
        return sum(
            self._append(f"ato-tax-ledger/FY{fy}/trades.csv", TRADE_COLUMNS, rows, "client_order_id")
            for fy, rows in sorted(by_fy.items())
        )

    def income_row(self, activity: AccountActivity) -> TaxLedgerRow:
        rate_s, rate_date, source, rate, status = self._fx(activity.activity_date)
        return TaxLedgerRow(
            {
                "activity_id": activity.activity_id,
                "activity_type": activity.activity_type,
                "date": activity.activity_date.isoformat(),
                "au_fy": str(au_fy(activity.activity_date)),
                "symbol": activity.symbol or "",
                "quantity": str(activity.qty) if activity.qty is not None else "",
                "per_share_usd": str(activity.per_share_amount)
                if activity.per_share_amount is not None
                else "",
                "net_amount_usd": str(activity.net_amount),
                "aud_per_usd": rate_s,
                "fx_rate_date": rate_date,
                "fx_source": source,
                "net_amount_aud": str((activity.net_amount * rate).quantize(CENTS, rounding=ROUND_HALF_UP))
                if rate
                else "",
                "description": activity.description,
                "fx_status": status,
            }
        )

    def append_income(self, activities: Sequence[AccountActivity]) -> int:
        by_fy: dict[int, list[TaxLedgerRow]] = {}
        for activity in activities:
            row = self.income_row(activity)
            by_fy.setdefault(int(row.values["au_fy"]), []).append(row)
        return sum(
            self._append(f"ato-tax-ledger/FY{fy}/income.csv", INCOME_COLUMNS, rows, "activity_id")
            for fy, rows in sorted(by_fy.items())
        )
