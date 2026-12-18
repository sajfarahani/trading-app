"""CDK template assertions (SPEC.md section 9, milestone 3)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from app import build_app

Templates = dict[str, Template]


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Templates]:
    asset = tmp_path_factory.mktemp("lambda")
    (asset / "placeholder.py").write_text("# synthetic asset for template tests\n")
    app = cdk.App(
        context={
            "lambda_asset_path": str(asset),
            "alert_email": "alerts@example.com",
            "github_owner": "acme",
            "github_repo": "trading-app",
        }
    )
    build_app(app)
    yield {
        name: Template.from_stack(app.node.find_child(name))  # type: ignore[arg-type]
        for name in ("TradingAppPaperStack", "TradingAppLiveStack", "GithubOidcStack")
    }


def resources(t: Template, kind: str) -> dict[str, Any]:
    return dict(t.find_resources(kind))


@pytest.mark.parametrize("stack", ["TradingAppPaperStack", "TradingAppLiveStack", "GithubOidcStack"])
def test_zero_vpcs_nat_gateways_or_legacy_rules(templates: Templates, stack: str) -> None:
    t = templates[stack]
    for kind in ("AWS::EC2::VPC", "AWS::EC2::NatGateway", "AWS::EC2::Subnet", "AWS::Events::Rule"):
        t.resource_count_is(kind, 0)
    for fn in resources(t, "AWS::Lambda::Function").values():
        assert "VpcConfig" not in fn["Properties"]


@pytest.mark.parametrize("stack", ["TradingAppPaperStack", "TradingAppLiveStack"])
def test_lambda_is_python312_arm64_reserved_one(templates: Templates, stack: str) -> None:
    t = templates[stack]
    t.resource_count_is("AWS::Lambda::Function", 1)
    t.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Architectures": ["arm64"],
            "ReservedConcurrentExecutions": 1,
            "MemorySize": 512,
            "Timeout": 300,
            "Handler": "trading_app.handlers.lambda_entry.handler",
        },
    )
    t.has_resource_properties("AWS::Lambda::EventInvokeConfig", {"MaximumRetryAttempts": 0})
    t.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 90})


def test_live_and_paper_modes_are_isolated(templates: Templates) -> None:
    for stack, env in (("TradingAppPaperStack", "paper"), ("TradingAppLiveStack", "live")):
        fn = next(iter(resources(templates[stack], "AWS::Lambda::Function").values()))
        variables = fn["Properties"]["Environment"]["Variables"]
        assert variables["TRADING_ENV"] == env
        assert variables["TRADING_MODE"] == env
        policies = resources(templates[stack], "AWS::IAM::Policy")
        ssm_resources = json.dumps(policies)
        assert f"parameter/{env}/trading-app/*" in ssm_resources
        other = "live" if env == "paper" else "paper"
        assert f"parameter/{other}/trading-app" not in ssm_resources


@pytest.mark.parametrize("stack", ["TradingAppPaperStack", "TradingAppLiveStack"])
def test_scheduler_new_york_tz_dlq_and_one_retry(templates: Templates, stack: str) -> None:
    t = templates[stack]
    schedules = resources(t, "AWS::Scheduler::Schedule")
    assert len(schedules) == 5
    expressions = {}
    for sched in schedules.values():
        props = sched["Properties"]
        assert props["ScheduleExpressionTimezone"] == "America/New_York"
        assert props["FlexibleTimeWindow"] == {"Mode": "OFF"}
        target = props["Target"]
        assert target["RetryPolicy"] == {"MaximumRetryAttempts": 1, "MaximumEventAgeInSeconds": 300}
        assert "Arn" in target["DeadLetterConfig"]
        expressions[props["ScheduleExpression"]] = json.loads(target["Input"])["action"]
    assert expressions == {
        "cron(30 16 ? * MON-FRI *)": "SIGNAL_GENERATE",
        "cron(30 13 ? * MON-FRI *)": "SIGNAL_GENERATE",
        "cron(45 9 ? * MON-FRI *)": "EXECUTE_REBALANCE",
        "cron(30 10 ? * MON-FRI *)": "RECONCILE",
        "cron(15 16 ? * MON-FRI *)": "DAILY_HEALTH",
    }
    t.resource_count_is("AWS::SQS::Queue", 1)


@pytest.mark.parametrize("stack", ["TradingAppPaperStack", "TradingAppLiveStack"])
def test_four_alarms_wired_to_sns(templates: Templates, stack: str) -> None:
    t = templates[stack]
    alarms = resources(t, "AWS::CloudWatch::Alarm")
    assert len(alarms) == 4
    topic_id = next(iter(resources(t, "AWS::SNS::Topic")))
    names = set()
    for alarm in alarms.values():
        props = alarm["Properties"]
        assert props["AlarmActions"] == [{"Ref": topic_id}]
        assert props["Threshold"] == 1
        assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        names.add(props.get("MetricName"))
    assert {
        "Errors",
        "ApproximateNumberOfMessagesVisible",
        "ReconciliationMismatch",
        "KillSwitchTripped",
    } <= names
    t.has_resource_properties(
        "AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "alerts@example.com"}
    )


def test_budget_five_dollars_once(templates: Templates) -> None:
    paper = templates["TradingAppPaperStack"]
    paper.has_resource_properties(
        "AWS::Budgets::Budget",
        {
            "Budget": Match.object_like(
                {"BudgetLimit": {"Amount": 5, "Unit": "USD"}, "TimeUnit": "MONTHLY", "BudgetType": "COST"}
            )
        },
    )
    templates["TradingAppLiveStack"].resource_count_is("AWS::Budgets::Budget", 0)


def test_dynamodb_on_demand_pitr_on_live_only(templates: Templates) -> None:
    for stack, pitr in (("TradingAppPaperStack", False), ("TradingAppLiveStack", True)):
        t = templates[stack]
        t.has_resource_properties(
            "AWS::DynamoDB::Table",
            {
                "BillingMode": "PAY_PER_REQUEST",
                "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": pitr},
                "SSESpecification": {"SSEEnabled": True},
            },
        )


def test_audit_bucket_private_versioned_and_locked_on_live(templates: Templates) -> None:
    for stack in ("TradingAppPaperStack", "TradingAppLiveStack"):
        templates[stack].has_resource_properties(
            "AWS::S3::Bucket",
            {
                "VersioningConfiguration": {"Status": "Enabled"},
                "PublicAccessBlockConfiguration": {
                    "BlockPublicAcls": True,
                    "BlockPublicPolicy": True,
                    "IgnorePublicAcls": True,
                    "RestrictPublicBuckets": True,
                },
            },
        )
    templates["TradingAppLiveStack"].has_resource_properties("AWS::S3::Bucket", {"ObjectLockEnabled": True})


@pytest.mark.parametrize("stack", ["TradingAppPaperStack", "TradingAppLiveStack"])
def test_lambda_cannot_delete_audit_objects(templates: Templates, stack: str) -> None:
    policies = json.dumps(resources(templates[stack], "AWS::IAM::Policy"))
    assert "s3:DeleteObject" not in policies
    assert '"*"' not in policies.replace('"Resource": "*"', "")  # no wildcard actions


def test_github_oidc_separates_paper_and_live(templates: Templates) -> None:
    t = templates["GithubOidcStack"]
    roles = {r["Properties"]["RoleName"]: r for r in resources(t, "AWS::IAM::Role").values()}
    assert set(roles) == {"github-deploy-paper-role", "github-deploy-live-role"}

    def subject(role: dict[str, Any]) -> str:
        cond = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]["StringEquals"]
        assert cond["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
        return str(cond["token.actions.githubusercontent.com:sub"])

    assert subject(roles["github-deploy-paper-role"]) == "repo:acme/trading-app:ref:refs/heads/main"
    assert subject(roles["github-deploy-live-role"]) == "repo:acme/trading-app:environment:prod-live"
    t.has_resource_properties(
        "AWS::IAM::OIDCProvider",
        {"Url": "https://token.actions.githubusercontent.com", "ClientIdList": ["sts.amazonaws.com"]},
    )


def test_live_stack_has_termination_protection(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("")
    app = cdk.App(context={"lambda_asset_path": str(tmp_path)})
    build_app(app)
    live = app.node.find_child("TradingAppLiveStack")
    assert isinstance(live, cdk.Stack)
    assert live.termination_protection is True


@pytest.mark.parametrize(
    ("stack", "env"), [("TradingAppPaperStack", "paper"), ("TradingAppLiveStack", "live")]
)
def test_runner_can_only_write_the_kill_switch(templates: Templates, stack: str, env: str) -> None:
    statements = [
        st
        for policy in resources(templates[stack], "AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]
    puts = [st for st in statements if "ssm:PutParameter" in json.dumps(st["Action"])]
    assert len(puts) == 1
    assert json.dumps(puts[0]["Resource"]).endswith(f'parameter/{env}/trading-app/config/kill_switch"]]}}')
