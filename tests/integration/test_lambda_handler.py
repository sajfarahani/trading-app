"""End-to-end Lambda handler wiring against moto (no Alpaca network calls)."""

from __future__ import annotations

import pytest
from freezegun import freeze_time

from tests.conftest import BUCKET, TABLE, Aws
from trading_app.audit.alerts import Severity, SnsAlerter
from trading_app.errors import TradingAppError
from trading_app.handlers.lambda_entry import handler


@pytest.fixture
def lambda_env(aws: Aws, monkeypatch: pytest.MonkeyPatch) -> Aws:
    monkeypatch.setenv("TRADING_ENV", "paper")
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TABLE_NAME", TABLE)
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    monkeypatch.setenv("SNS_TOPIC_ARN", aws.topic_arn)
    return aws


@freeze_time("2026-10-29 20:30:00")  # Thursday 16:30 ET, not a month end
def test_handler_builds_real_services_and_noops_off_schedule(lambda_env: Aws) -> None:
    assert handler({"action": "SIGNAL_GENERATE"}, None) == {
        "action": "SIGNAL_GENERATE",
        "result": "NOOP",
        "reason": "NOT_MONTH_END_SESSION",
    }


@freeze_time("2026-11-26 15:00:00")  # Thanksgiving
def test_handler_execute_on_holiday_is_noop(lambda_env: Aws) -> None:
    assert handler({"action": "EXECUTE_REBALANCE"}, None)["reason"] == "NOT_A_SESSION"


def test_handler_unknown_action_alerts_and_raises(lambda_env: Aws) -> None:
    queue = lambda_env.session.client("sqs").create_queue(QueueName="alerts-tap")["QueueUrl"]
    sqs = lambda_env.session.client("sqs")
    arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    lambda_env.sns.subscribe(TopicArn=lambda_env.topic_arn, Protocol="sqs", Endpoint=arn)
    with pytest.raises(TradingAppError):
        handler({"action": "DROP_TABLES"}, None)
    messages = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10).get("Messages", [])
    assert any("UNKNOWN_ACTION" in m["Body"] for m in messages)


def test_handler_missing_credentials_fails_loudly(lambda_env: Aws) -> None:
    lambda_env.ssm_client.delete_parameter(Name="/paper/trading-app/alpaca/api_secret")
    with pytest.raises(TradingAppError, match="credentials missing"):
        handler({"action": "DAILY_HEALTH"}, None)


def test_sns_alerter_truncates_subject(aws: Aws) -> None:
    SnsAlerter(aws.sns, aws.topic_arn, "paper").publish(Severity.WARNING, "x" * 300, "body")
    SnsAlerter(aws.sns, "", "paper").publish(Severity.INFO, "no topic configured", "ignored")
