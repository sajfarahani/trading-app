"""Single Lambda entry point routed by EventBridge Scheduler payloads.

Event: ``{"action": "SIGNAL_GENERATE" | "EXECUTE_REBALANCE" | "RECONCILE" | "DAILY_HEALTH"}``
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import boto3
import httpx

from trading_app.audit.alerts import Severity, SnsAlerter
from trading_app.audit.fx import ChainedFx, FrankfurterFx, RbaFx
from trading_app.audit.s3_ledger import S3Ledger
from trading_app.broker.alpaca_adapter import AlpacaAdapter
from trading_app.config import Environment, Settings
from trading_app.domain.calendar import get_calendar
from trading_app.errors import TradingAppError
from trading_app.logging_setup import configure_logging
from trading_app.service import TradingService
from trading_app.state.dynamo_store import DynamoStore
from trading_app.state.ssm_config import SsmConfig
from trading_app.strategies import strategy_from_settings

logger = logging.getLogger("trading_app")

ACTIONS: dict[str, Callable[[TradingService], dict[str, Any]]] = {
    "SIGNAL_GENERATE": TradingService.generate_signal,
    "EXECUTE_REBALANCE": TradingService.execute_rebalance,
    "RECONCILE": TradingService.reconcile,
    "DAILY_HEALTH": TradingService.daily_health,
}


def build_service(settings: Settings) -> TradingService:
    session = boto3.session.Session(region_name=settings.aws_region)
    ssm = SsmConfig(session.client("ssm"), settings.ssm_prefix)
    creds = ssm.get_alpaca_credentials()
    broker = AlpacaAdapter(
        api_key=creds.api_key,
        secret_key=creds.secret_key,
        paper=settings.trading_env is Environment.PAPER,
        quote_feed=settings.quote_feed,
    )
    ledger = S3Ledger(session.client("s3"), settings.bucket_name)
    http = httpx.Client(headers={"User-Agent": "trading-app-ledger/1.0"})
    ledger.fx = ChainedFx([FrankfurterFx(http), RbaFx(http)], cache=ledger)
    return TradingService(
        settings=settings,
        broker=broker,
        store=DynamoStore(session.resource("dynamodb").Table(settings.table_name)),
        ssm=ssm,
        ledger=ledger,
        alerter=SnsAlerter(session.client("sns"), settings.sns_topic_arn, settings.trading_env.value),
        strategy=strategy_from_settings(settings),
        calendar=get_calendar(),
    )


def dispatch(service: TradingService, event: dict[str, Any]) -> dict[str, Any]:
    action = str(event.get("action", ""))
    fn = ACTIONS.get(action)
    if fn is None:
        raise TradingAppError(f"unknown action {action!r}", reason_code="UNKNOWN_ACTION")
    result = fn(service)
    logger.info("action complete", extra={"action": action, "result": result})
    return {"action": action, **result}


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    configure_logging()
    settings = Settings()
    service: TradingService | None = None
    try:
        service = build_service(settings)
        return dispatch(service, event)
    except Exception as exc:
        code = getattr(exc, "reason_code", type(exc).__name__)
        logger.exception("action failed", extra={"action": event.get("action"), "reason_code": code})
        if service is not None:
            service.alerter.publish(
                Severity.CRITICAL, f"{event.get('action')} failed: {code}", f"{type(exc).__name__}: {exc}"
            )
        raise
