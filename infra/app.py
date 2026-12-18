"""CDK app: TradingAppPaperStack, TradingAppLiveStack and GithubOidcStack (us-east-1).

Context (``-c key=value`` or cdk.json):

* ``alert_email``                  SNS email subscription for alerts/budget
* ``lambda_asset_path``            built bundle from ``scripts/build_lambda.sh``
* ``github_owner`` / ``github_repo``
* ``existing_oidc_provider_arn``   reuse an account's existing GitHub OIDC provider
"""

from __future__ import annotations

import os
from pathlib import Path

import aws_cdk as cdk

from stacks.github_oidc_stack import GithubOidcStack
from stacks.trading_stack import TradingStack

REGION = "us-east-1"


def build_app(app: cdk.App) -> cdk.App:
    def ctx(key: str) -> str | None:
        value = app.node.try_get_context(key)
        return str(value) if value else None

    env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION)
    asset = ctx("lambda_asset_path") or "../build/lambda"
    asset_path = str((Path(__file__).parent / asset).resolve()) if not Path(asset).is_absolute() else asset
    alert_email = ctx("alert_email")

    TradingStack(
        app,
        "TradingAppPaperStack",
        env=env,
        env_name="paper",
        lambda_asset_path=asset_path,
        alert_email=alert_email,
        create_budget=True,  # account-wide US$5 budget lives with the first stack you deploy
    )
    TradingStack(
        app,
        "TradingAppLiveStack",
        env=env,
        env_name="live",
        lambda_asset_path=asset_path,
        alert_email=alert_email,
        create_budget=False,
        termination_protection=True,
    )
    GithubOidcStack(
        app,
        "GithubOidcStack",
        env=env,
        github_owner=ctx("github_owner") or "OWNER",
        github_repo=ctx("github_repo") or "trading-app",
        existing_provider_arn=ctx("existing_oidc_provider_arn"),
    )
    return app


if __name__ == "__main__":
    build_app(cdk.App()).synth()
