"""DynamoDB single-table persistence (SPEC.md section 6).

| Entity            | pk                      | sk                 |
|-------------------|-------------------------|--------------------|
| Rebalance plan    | PLAN#{YYYY-MM}          | STRATEGY#{id}      |
| Order lock        | ORDER#{client_order_id} | META               |
| System state/HWM  | SYSTEM#STATE            | CURRENT            |
| Equity snapshot   | EQUITY#{YYYY-MM-DD}     | EOD                |
| Ledger dedupe     | LEDGER#{kind}#{id}      | META               |
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from trading_app.domain.models import (
    AllocationMode,
    OrderState,
    OrderStatus,
    PlannedOrder,
    PlanStatus,
    Position,
    RebalancePlan,
    Side,
    SystemState,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_conditional_failure(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


class DynamoStore:
    def __init__(self, table: Table) -> None:
        self._table = table

    # ------------------------------------------------------------- plans
    @staticmethod
    def _plan_key(plan_ym: str, strategy_id: str) -> dict[str, str]:
        return {"pk": f"PLAN#{plan_ym}", "sk": f"STRATEGY#{strategy_id}"}

    def create_plan(self, plan: RebalancePlan) -> bool:
        """Insert a plan once. Returns False if a plan already exists."""
        item: dict[str, Any] = {
            **self._plan_key(plan.plan_ym, plan.strategy_id),
            "entity": "PLAN",
            "status": plan.status.value,
            "as_of_date": plan.as_of_date.isoformat(),
            "exec_date": plan.exec_date.isoformat(),
            "target_weights_json": json.dumps({s: str(w) for s, w in sorted(plan.target_weights.items())}),
            "mode": plan.mode.value,
            "safe_asset": plan.safe_asset,
            "scores_json": plan.scores_json,
            "s3_snapshot_uri": plan.s3_snapshot_uri,
            "attempt": plan.attempt,
            "status_reason": plan.status_reason,
            "created_at": _now(),
            "updated_at": _now(),
        }
        if plan.canary_score is not None:
            item["canary_score"] = plan.canary_score
        try:
            self._table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    def get_plan(self, plan_ym: str, strategy_id: str) -> RebalancePlan | None:
        resp = self._table.get_item(Key=self._plan_key(plan_ym, strategy_id), ConsistentRead=True)
        item = resp.get("Item")
        if not item:
            return None
        weights = {s: Decimal(w) for s, w in json.loads(str(item["target_weights_json"])).items()}
        canary = item.get("canary_score")
        return RebalancePlan(
            plan_ym=plan_ym,
            strategy_id=strategy_id,
            as_of_date=date.fromisoformat(str(item["as_of_date"])),
            exec_date=date.fromisoformat(str(item["exec_date"])),
            status=PlanStatus(str(item["status"])),
            target_weights=weights,
            mode=AllocationMode(str(item["mode"])),
            safe_asset=str(item["safe_asset"]),
            canary_score=_dec(canary) if canary is not None else None,
            scores_json=str(item["scores_json"]),
            s3_snapshot_uri=str(item["s3_snapshot_uri"]),
            attempt=int(_dec(item.get("attempt", 1))),
            status_reason=str(item.get("status_reason", "")),
        )

    def update_plan_status(
        self,
        plan: RebalancePlan,
        status: PlanStatus,
        reason: str = "",
        *,
        expected: PlanStatus | None = None,
    ) -> bool:
        kwargs: dict[str, Any] = {
            "Key": self._plan_key(plan.plan_ym, plan.strategy_id),
            "UpdateExpression": "SET #s = :s, status_reason = :r, updated_at = :u",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": {":s": status.value, ":r": reason[:500], ":u": _now()},
        }
        if expected is not None:
            kwargs["ConditionExpression"] = "#s = :e"
            kwargs["ExpressionAttributeValues"][":e"] = expected.value
        try:
            self._table.update_item(**kwargs)
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    # ----------------------------------------------------- order idempotency
    @staticmethod
    def _order_key(client_order_id: str) -> dict[str, str]:
        return {"pk": f"ORDER#{client_order_id}", "sk": "META"}

    def acquire_order_lock(self, order: PlannedOrder, plan_ym: str) -> bool:
        """Conditional put. True = this invocation owns the order."""
        try:
            self._table.put_item(
                Item={
                    **self._order_key(order.client_order_id),
                    "entity": "ORDER",
                    "plan_ym": plan_ym,
                    "symbol": order.symbol,
                    "side": order.side.value,
                    "requested_qty": order.qty,
                    "limit_price": order.limit_price,
                    "status": OrderStatus.LOCKED.value,
                    "filled_qty": Decimal(0),
                    "created_at": _now(),
                    "updated_at": _now(),
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    def record_order_state(self, state: OrderState) -> None:
        values: dict[str, Any] = {
            ":st": state.status.value,
            ":fq": state.filled_qty,
            ":u": _now(),
        }
        expr = "SET #s = :st, filled_qty = :fq, updated_at = :u"
        if state.broker_order_id:
            expr += ", broker_order_id = :b"
            values[":b"] = state.broker_order_id
        if state.filled_avg_price is not None:
            expr += ", filled_avg_price = :fp"
            values[":fp"] = state.filled_avg_price
        if state.filled_at is not None:
            expr += ", filled_at = :fa"
            values[":fa"] = state.filled_at.isoformat()
        self._table.update_item(
            Key=self._order_key(state.client_order_id),
            UpdateExpression=expr,
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )

    def get_order_record(self, client_order_id: str) -> dict[str, Any] | None:
        resp = self._table.get_item(Key=self._order_key(client_order_id), ConsistentRead=True)
        item = resp.get("Item")
        return dict(item) if item else None

    def order_records_for_plan(self, plan_ym: str) -> list[dict[str, Any]]:
        """Scan is fine: the table holds a few hundred items per year."""
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "FilterExpression": "entity = :e AND plan_ym = :p",
            "ExpressionAttributeValues": {":e": "ORDER", ":p": plan_ym},
        }
        while True:
            resp = self._table.scan(**kwargs)
            items.extend(dict(i) for i in resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    @staticmethod
    def order_state_from_record(client_order_id: str, item: Mapping[str, Any]) -> OrderState:
        filled_at = item.get("filled_at")
        avg = item.get("filled_avg_price")
        return OrderState(
            client_order_id=client_order_id,
            broker_order_id=str(item["broker_order_id"]) if item.get("broker_order_id") else None,
            symbol=str(item["symbol"]),
            side=Side(str(item["side"])),
            qty=_dec(item["requested_qty"]),
            limit_price=_dec(item["limit_price"]) if item.get("limit_price") is not None else None,
            status=OrderStatus(str(item["status"])),
            filled_qty=_dec(item.get("filled_qty", 0)),
            filled_avg_price=_dec(avg) if avg is not None else None,
            filled_at=datetime.fromisoformat(str(filled_at)) if filled_at else None,
        )

    # ---------------------------------------------------------- system state
    _SYSTEM_KEY = {"pk": "SYSTEM#STATE", "sk": "CURRENT"}  # noqa: RUF012

    def get_system_state(self) -> SystemState | None:
        item = self._table.get_item(Key=self._SYSTEM_KEY, ConsistentRead=True).get("Item")
        if not item:
            return None
        last_activity = item.get("last_activity_date")
        return SystemState(
            high_water_mark_usd=_dec(item["high_water_mark_usd"]),
            last_equity_usd=_dec(item["last_equity_usd"]),
            cumulative_net_deposits_usd=_dec(item["cumulative_net_deposits_usd"]),
            last_health_check_utc=str(item["last_health_check_utc"]),
            active_drawdown_pct=_dec(item["active_drawdown_pct"]),
            last_activity_date=date.fromisoformat(str(last_activity)) if last_activity else None,
        )

    def put_system_state(self, state: SystemState) -> None:
        item: dict[str, Any] = {
            **self._SYSTEM_KEY,
            "entity": "SYSTEM",
            "high_water_mark_usd": state.high_water_mark_usd,
            "last_equity_usd": state.last_equity_usd,
            "cumulative_net_deposits_usd": state.cumulative_net_deposits_usd,
            "last_health_check_utc": state.last_health_check_utc,
            "active_drawdown_pct": state.active_drawdown_pct,
        }
        if state.last_activity_date is not None:
            item["last_activity_date"] = state.last_activity_date.isoformat()
        self._table.put_item(Item=item)

    # ------------------------------------------------------- equity snapshot
    def put_equity_snapshot(
        self,
        day: date,
        *,
        equity: Decimal,
        cash: Decimal,
        positions: Mapping[str, Position],
        reconciliation_ok: bool,
    ) -> None:
        self._table.put_item(
            Item={
                "pk": f"EQUITY#{day.isoformat()}",
                "sk": "EOD",
                "entity": "EQUITY",
                "equity_usd": equity,
                "cash_usd": cash,
                "positions_json": json.dumps(
                    {
                        s: {"qty": str(p.qty), "market_value": str(p.market_value)}
                        for s, p in positions.items()
                    },
                    sort_keys=True,
                ),
                "reconciliation_ok": reconciliation_ok,
                "recorded_at": _now(),
            }
        )

    # ------------------------------------------------------- ledger dedupe
    def mark_ledgered(self, kind: str, record_id: str) -> bool:
        """True the first time a ledger row id is seen; False on repeats."""
        try:
            self._table.put_item(
                Item={"pk": f"LEDGER#{kind}#{record_id}", "sk": "META", "entity": "LEDGER", "at": _now()},
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True
