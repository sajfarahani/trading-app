"""TradingApp{Paper,Live}Stack: serverless, no VPC, ~US$1/month.

Lambda (ARM64, reserved concurrency 1) + EventBridge Scheduler (America/New_York,
1 retry, SQS DLQ) + DynamoDB on-demand + S3 audit bucket + SNS alerts +
4 CloudWatch alarms + optional US$5 AWS Budget.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, Tags
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_sqs as sqs
from constructs import Construct

TIMEZONE = "America/New_York"
METRIC_NAMESPACE = "TradingApp"

#: (construct id, cron expression in America/New_York, action)
SCHEDULES: tuple[tuple[str, str, str], ...] = (
    ("SignalCheckSchedule", "cron(30 16 ? * MON-FRI *)", "SIGNAL_GENERATE"),
    ("EarlyCloseSignalSchedule", "cron(30 13 ? * MON-FRI *)", "SIGNAL_GENERATE"),
    ("ExecuteSchedule", "cron(45 9 ? * MON-FRI *)", "EXECUTE_REBALANCE"),
    ("ReconcileSchedule", "cron(30 10 ? * MON-FRI *)", "RECONCILE"),
    ("DailyHealthSchedule", "cron(15 16 ? * MON-FRI *)", "DAILY_HEALTH"),
)


class TradingStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        env_name: Literal["paper", "live"],
        lambda_asset_path: str,
        alert_email: str | None = None,
        create_budget: bool = False,
        budget_usd: float = 5.0,
        strategy_id: str = "haa",
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        live = env_name == "live"
        prefix = f"trading-app-{env_name}"
        Tags.of(self).add("Project", "trading-app")
        Tags.of(self).add("Environment", env_name)

        # ---------------------------------------------------------- state
        table = dynamodb.Table(
            self,
            "StateTable",
            table_name=f"{prefix}-state",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=live
            ),
            removal_policy=RemovalPolicy.RETAIN,
        )

        bucket = s3.Bucket(
            self,
            "AuditBucket",
            versioned=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_lock_enabled=live,
            object_lock_default_retention=(
                s3.ObjectLockRetention.governance(Duration.days(5 * 365)) if live else None
            ),
            lifecycle_rules=(
                [] if live else [s3.LifecycleRule(noncurrent_version_expiration=Duration.days(90))]
            ),
            removal_policy=RemovalPolicy.RETAIN,
        )

        # --------------------------------------------------------- alerts
        topic = sns.Topic(
            self, "AlertsTopic", topic_name=f"{prefix}-alerts", display_name=f"Trading app ({env_name})"
        )
        topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowBudgetsPublish",
                principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
                actions=["SNS:Publish"],
                resources=[topic.topic_arn],
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            )
        )
        if alert_email:
            topic.add_subscription(subs.EmailSubscription(alert_email))

        dlq = sqs.Queue(
            self,
            "SchedulerDlq",
            queue_name=f"{prefix}-scheduler-dlq",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )

        # --------------------------------------------------------- lambda
        log_group = logs.LogGroup(
            self,
            "RunnerLogs",
            log_group_name=f"/aws/lambda/{prefix}-runner",
            retention=logs.RetentionDays.THREE_MONTHS,
            removal_policy=RemovalPolicy.RETAIN if live else RemovalPolicy.DESTROY,
        )
        fn = lambda_.Function(
            self,
            "TradingRunnerFn",
            function_name=f"{prefix}-runner",
            description=f"HAA Balanced trading runner ({env_name})",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="trading_app.handlers.lambda_entry.handler",
            code=lambda_.Code.from_asset(lambda_asset_path),
            memory_size=512,
            timeout=Duration.minutes(5),
            reserved_concurrent_executions=1,
            retry_attempts=0,  # Lambda's own async retries off: the Scheduler owns the single retry
            log_group=log_group,
            environment={
                "TRADING_ENV": env_name,
                "TRADING_MODE": env_name,
                "DRY_RUN": "false",
                "TABLE_NAME": table.table_name,
                "BUCKET_NAME": bucket.bucket_name,
                "SNS_TOPIC_ARN": topic.topic_arn,
                "STRATEGY_ID": strategy_id,
                "TBILL_SYMBOL": "BIL",
                "QUOTE_FEED": "iex",
            },
        )
        table.grant_read_write_data(fn)
        bucket.grant_read(fn)
        bucket.grant_put(fn)  # no delete permission: the audit trail is append-only
        topic.grant_publish(fn)
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter", "ssm:GetParameters"],
                resources=[
                    self.format_arn(
                        service="ssm", resource="parameter", resource_name=f"{env_name}/trading-app/*"
                    )
                ],
            )
        )
        # The runner may only ever HALT itself; it can never write keys or the `armed` flag.
        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[
                    self.format_arn(
                        service="ssm",
                        resource="parameter",
                        resource_name=f"{env_name}/trading-app/config/kill_switch",
                    )
                ],
            )
        )

        # ------------------------------------------------------ schedules
        scheduler_role = iam.Role(
            self,
            "SchedulerRole",
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": self.account}}
            ),
        )
        fn.grant_invoke(scheduler_role)
        dlq.grant_send_messages(scheduler_role)
        group = scheduler.CfnScheduleGroup(self, "ScheduleGroup", name=prefix)
        for construct_name, expression, action in SCHEDULES:
            schedule = scheduler.CfnSchedule(
                self,
                construct_name,
                name=f"{prefix}-{construct_name}",
                group_name=group.name,
                schedule_expression=expression,
                schedule_expression_timezone=TIMEZONE,
                flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
                state="ENABLED",
                target=scheduler.CfnSchedule.TargetProperty(
                    arn=fn.function_arn,
                    role_arn=scheduler_role.role_arn,
                    input=json.dumps({"action": action}),
                    retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                        maximum_retry_attempts=1, maximum_event_age_in_seconds=300
                    ),
                    dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(arn=dlq.queue_arn),
                ),
            )
            schedule.node.add_dependency(group)

        # --------------------------------------------------------- alarms
        alarm_action = cw_actions.SnsAction(topic)

        def alarm(construct_name: str, metric: cw.IMetric, description: str) -> None:
            cw.Alarm(
                self,
                construct_name,
                alarm_name=f"{prefix}-{construct_name}",
                alarm_description=description,
                metric=metric,
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ).add_alarm_action(alarm_action)

        alarm(
            "LambdaErrorsAlarm",
            fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
            "Trading runner raised an unhandled error",
        )
        alarm(
            "DlqMessagesAlarm",
            dlq.metric_approximate_number_of_messages_visible(
                period=Duration.minutes(5), statistic="Maximum"
            ),
            "A scheduled invocation could not be delivered",
        )
        for metric_name, description in (
            ("ReconciliationMismatch", "Broker positions or orders disagree with the plan"),
            ("KillSwitchTripped", "Drawdown circuit breaker set kill_switch=HALT"),
        ):
            alarm(
                f"{metric_name}Alarm",
                cw.Metric(
                    namespace=METRIC_NAMESPACE,
                    metric_name=metric_name,
                    dimensions_map={"Environment": env_name},
                    statistic="Maximum",
                    period=Duration.hours(1),
                ),
                description,
            )

        # --------------------------------------------------------- budget
        if create_budget:
            budgets.CfnBudget(
                self,
                "MonthlyBudget",
                budget=budgets.CfnBudget.BudgetDataProperty(
                    budget_name="trading-app-monthly",
                    budget_type="COST",
                    time_unit="MONTHLY",
                    budget_limit=budgets.CfnBudget.SpendProperty(amount=budget_usd, unit="USD"),
                ),
                notifications_with_subscribers=[
                    budgets.CfnBudget.NotificationWithSubscribersProperty(
                        notification=budgets.CfnBudget.NotificationProperty(
                            notification_type=kind,
                            comparison_operator="GREATER_THAN",
                            threshold=100,
                            threshold_type="PERCENTAGE",
                        ),
                        subscribers=[
                            budgets.CfnBudget.SubscriberProperty(
                                subscription_type="SNS", address=topic.topic_arn
                            )
                        ],
                    )
                    for kind in ("ACTUAL", "FORECASTED")
                ],
            )

        CfnOutput(self, "FunctionName", value=fn.function_name)
        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "BucketName", value=bucket.bucket_name)
        CfnOutput(self, "AlertsTopicArn", value=topic.topic_arn)
        self.function = fn
        self.table = table
        self.bucket = bucket
        self.topic = topic
