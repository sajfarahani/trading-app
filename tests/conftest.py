"""Offline AWS (moto) fixtures. No test touches the network."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import boto3
import pytest
from moto import mock_aws

from trading_app.audit.s3_ledger import S3Ledger
from trading_app.state.dynamo_store import DynamoStore
from trading_app.state.ssm_config import SsmConfig

REGION = "us-east-1"
TABLE = "trading-app-paper-state"
BUCKET = "trading-app-paper-audit"


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake credentials and a scrubbed trading environment for every test."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    for var in ("TRADING_MODE", "TRADING_ENV", "DRY_RUN", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    os.environ.setdefault("AWS_REGION", REGION)


@dataclass
class Aws:
    session: boto3.session.Session
    store: DynamoStore
    ssm: SsmConfig
    ssm_client: Any
    s3: Any
    ledger: S3Ledger
    sns: Any
    topic_arn: str


@pytest.fixture
def aws() -> Iterator[Aws]:
    with mock_aws():
        session = boto3.session.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        table = ddb.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        s3 = session.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        ssm_client = session.client("ssm")
        ssm_client.put_parameter(Name="/paper/trading-app/config/kill_switch", Value="OFF", Type="String")
        ssm_client.put_parameter(
            Name="/paper/trading-app/alpaca/api_key", Value="PKTESTKEY", Type="SecureString"
        )
        ssm_client.put_parameter(
            Name="/paper/trading-app/alpaca/api_secret", Value="TESTSECRET", Type="SecureString"
        )
        sns = session.client("sns")
        topic = sns.create_topic(Name="alerts")["TopicArn"]
        yield Aws(
            session=session,
            store=DynamoStore(table),
            ssm=SsmConfig(ssm_client, "/paper/trading-app"),
            ssm_client=ssm_client,
            s3=s3,
            ledger=S3Ledger(s3, BUCKET),
            sns=sns,
            topic_arn=topic,
        )
