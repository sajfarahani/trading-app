"""SNS alerting and the two custom CloudWatch metrics (via EMF log lines)."""

from __future__ import annotations

import json
import logging
import sys
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from mypy_boto3_sns import SNSClient

logger = logging.getLogger(__name__)
METRIC_NAMESPACE = "TradingApp"


class Severity(StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


class Alerter(Protocol):
    def publish(self, severity: Severity, subject: str, message: str) -> None: ...


class SnsAlerter:
    def __init__(self, client: SNSClient, topic_arn: str, env: str) -> None:
        self._sns = client
        self._topic = topic_arn
        self._env = env

    def publish(self, severity: Severity, subject: str, message: str) -> None:
        full_subject = f"[{self._env.upper()}][{severity.value}] {subject}"[:100]
        if not self._topic:
            logger.warning("SNS topic not configured; alert not sent: %s", full_subject)
            return
        try:
            self._sns.publish(TopicArn=self._topic, Subject=full_subject, Message=message[:250_000])
        except Exception:
            # Alerting must never mask the original failure.
            logger.exception("failed to publish SNS alert")


def emit_metric(name: str, value: float, env: str) -> None:
    """CloudWatch Embedded Metric Format: a structured stdout line, no API call."""
    record = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": METRIC_NAMESPACE,
                    "Dimensions": [["Environment"]],
                    "Metrics": [{"Name": name, "Unit": "Count"}],
                }
            ],
        },
        "Environment": env,
        name: value,
    }
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()
