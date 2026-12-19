"""GithubOidcStack: passwordless GitHub Actions -> AWS deploy roles.

* ``github-deploy-paper-role`` trusts pushes to ``main`` only.
* ``github-deploy-live-role`` trusts only jobs running in the ``prod-live``
  GitHub Environment (which requires a manual reviewer approval).

Both roles may only assume the CDK bootstrap roles (``cdk-<qualifier>-*``),
so CloudFormation, not the CI token, holds the deployment permissions.
"""

from __future__ import annotations

from typing import Any

from aws_cdk import CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_HOST = "token.actions.githubusercontent.com"
AUDIENCE = "sts.amazonaws.com"


class GithubOidcStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        github_owner: str,
        github_repo: str,
        existing_provider_arn: str | None = None,
        cdk_qualifier: str = "hnb659fds",
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if existing_provider_arn:
            provider_arn = existing_provider_arn
        else:
            provider = iam.OidcProviderNative(
                self, "GithubOidcProvider", url=GITHUB_OIDC_URL, client_ids=[AUDIENCE]
            )
            provider_arn = provider.oidc_provider_arn

        repo = f"repo:{github_owner}/{github_repo}"
        bootstrap_roles = self.format_arn(
            service="iam", region="", resource="role", resource_name=f"cdk-{cdk_qualifier}-*"
        )

        def deploy_role(construct_id: str, role_name: str, subject: str) -> iam.Role:
            role = iam.Role(
                self,
                construct_id,
                role_name=role_name,
                max_session_duration=Duration.hours(1),
                assumed_by=iam.FederatedPrincipal(
                    provider_arn,
                    conditions={
                        "StringEquals": {
                            f"{GITHUB_OIDC_HOST}:aud": AUDIENCE,
                            f"{GITHUB_OIDC_HOST}:sub": subject,
                        }
                    },
                    assume_role_action="sts:AssumeRoleWithWebIdentity",
                ),
            )
            role.add_to_policy(iam.PolicyStatement(actions=["sts:AssumeRole"], resources=[bootstrap_roles]))
            CfnOutput(self, f"{construct_id}Arn", value=role.role_arn)
            return role

        self.paper_role = deploy_role(
            "PaperDeployRole", "github-deploy-paper-role", f"{repo}:ref:refs/heads/main"
        )
        self.live_role = deploy_role(
            "LiveDeployRole", "github-deploy-live-role", f"{repo}:environment:prod-live"
        )
