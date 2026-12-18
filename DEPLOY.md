# DEPLOY.md — Bootstrap, paper soak and live rollout runbook

Run every command below **from your own authenticated terminal**. Never paste AWS
or Alpaca credentials into Claude, a chat, a commit or a log.

Region is always `us-east-1`. `<ACCOUNT_ID>` is your 12-digit AWS account id.

---

## 0. Prerequisites

| Tool | Check |
|---|---|
| AWS CLI v2, signed in (`aws configure sso` or an admin profile) | `aws sts get-caller-identity` |
| uv 0.5+ and Python 3.12 | `uv --version` |
| Node.js 22 (for the CDK CLI) | `node --version` |
| Alpaca **paper** account + paper API key/secret | alpaca.markets dashboard |

```bash
uv sync --all-groups
uv run ruff check src tests infra && uv run mypy src infra tests && uv run pytest -q
```

### Lambda concurrency quota (new accounts)

The runner uses `reserved_concurrent_executions=1`. AWS requires 10 unreserved
executions to remain, so an account whose limit is 10 cannot deploy it.

```bash
aws lambda get-account-settings --region us-east-1 --query AccountLimit.ConcurrentExecutions
```

If this prints `10`, request an increase (Service Quotas → AWS Lambda →
*Concurrent executions*, e.g. to 100) before deploying. It is usually approved
within a day and costs nothing.

---

## 1. SSM parameters (paper)

```bash
aws ssm put-parameter --region us-east-1 --name "/paper/trading-app/alpaca/api_key"    --type SecureString --value "<PAPER_KEY>"
aws ssm put-parameter --region us-east-1 --name "/paper/trading-app/alpaca/api_secret" --type SecureString --value "<PAPER_SECRET>"
aws ssm put-parameter --region us-east-1 --name "/paper/trading-app/config/kill_switch" --type String --value "OFF"
```

The kill switch **fails closed**: if the parameter is missing or unreadable the
app treats it as `HALT`. CDK deliberately does not manage these parameters, so a
redeploy can never silently reset a `HALT`.

---

## 2. Bootstrap CDK and deploy (first time, locally)

```bash
./scripts/build_lambda.sh                      # builds build/lambda (ARM64, ~128 MB)
cd infra
npx -y aws-cdk@2 bootstrap aws://<ACCOUNT_ID>/us-east-1
npx -y aws-cdk@2 deploy GithubOidcStack \
  -c github_owner=<GITHUB_OWNER> -c github_repo=trading-app
npx -y aws-cdk@2 deploy TradingAppPaperStack -c alert_email=<YOUR_EMAIL>
cd ..
```

* If your account already has a GitHub OIDC provider, add
  `-c existing_oidc_provider_arn=arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com`.
* **Confirm the SNS subscription e-mail** AWS sends you. Until you click it you
  will receive no alerts, budget warnings or alarms.
* The paper stack also creates the account-wide **US$5/month AWS Budget**.

---

## 3. GitHub Actions (passwordless OIDC)

In the GitHub repository settings:

1. **Variables** (Settings → Secrets and variables → Actions → Variables):
   `AWS_ACCOUNT_ID=<ACCOUNT_ID>`, `ALERT_EMAIL=<YOUR_EMAIL>`. No secrets are needed.
2. **Environment** `prod-live` (Settings → Environments): add yourself as a
   *required reviewer* and restrict it to the `main` branch.
3. Protect `main` (require the CI check to pass).

From then on every push to `main` runs CI and deploys `TradingAppPaperStack`.
`TradingAppLiveStack` deploys only via *Actions → Deploy → Run workflow →
target: live*, after your approval.

---

## 4. Local read-only dry run (zero orders)

```bash
export APCA_API_KEY_ID=<PAPER_KEY>       # in your shell only; never commit
export APCA_API_SECRET_KEY=<PAPER_SECRET>
uv run trading-app dry-run-signal                 # latest completed month-end
uv run trading-app dry-run-signal --as-of 2026-11-30 --no-orders
```

This fetches SIP daily bars (`adjustment=all`), runs the data-quality gates and
prints the target weights plus the orders a run *would* place. The broker is
wrapped in a read-only adapter, so submission and cancellation are impossible.

---

## 5. Chaos drill on the paper stack (week 3)

```bash
FN=trading-app-paper-runner
invoke() { aws lambda invoke --region us-east-1 --function-name $FN \
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"$1\"}" /dev/stdout; echo; }

invoke DAILY_HEALTH          # writes SYSTEM#STATE and EQUITY#<today> to DynamoDB
aws dynamodb get-item --region us-east-1 --table-name trading-app-paper-state \
  --key '{"pk":{"S":"SYSTEM#STATE"},"sk":{"S":"CURRENT"}}'

uv run trading-app kill-switch-halt --env paper
invoke EXECUTE_REBALANCE     # on an execution day: HALTED + CRITICAL e-mail; otherwise NOOP
uv run trading-app kill-switch-reset --env paper

invoke SIGNAL_GENERATE       # NOOP unless today is a month-end session after 16:20 ET
```

On the first trading day after a month end, invoke `EXECUTE_REBALANCE` twice in
a row (after 09:45 ET) and confirm in the Alpaca paper dashboard that each
`client_order_id` (e.g. `haa-202612-SPY-buy-r1`) appears exactly once.

---

## 6. Paper soak (60–90 days, 2–3 month-ends)

Each month, after the 10:30 ET reconcile on the first trading day:

* [ ] SNS: `Signal YYYY-MM` (month-end evening) and `Rebalance YYYY-MM COMPLETED` (next morning).
* [ ] `s3://<bucket>/decisions/YYYY-MM/` matches `uv run trading-app backtest` on the same data.
* [ ] `s3://<bucket>/ato-tax-ledger/FY<yyyy>/trades.csv` has every fill, with `fx_status=OK`.
* [ ] No `ReconciliationMismatch`, `KillSwitchTripped`, DLQ or Lambda-error alarms.
* [ ] Save the month's notes to Google Drive `Trading App Project/03_Paper_Soak_Logs/`.

---

## 7. Live rollout (month 4+)

1. Confirm Alpaca supports live accounts for Australian residents, finish KYC and
   submit **Form W-8BEN** (calendar a renewal before 31 December, three years on).
2. Create the live parameters (live keys, kill switch, **not yet armed**):
   ```bash
   aws ssm put-parameter --region us-east-1 --name "/live/trading-app/alpaca/api_key"    --type SecureString --value "<LIVE_KEY>"
   aws ssm put-parameter --region us-east-1 --name "/live/trading-app/alpaca/api_secret" --type SecureString --value "<LIVE_SECRET>"
   aws ssm put-parameter --region us-east-1 --name "/live/trading-app/config/kill_switch" --type String --value "OFF"
   ```
3. Deploy `TradingAppLiveStack` via the approved GitHub workflow.
4. Fund 10–25% of target capital. Then, and only then, arm it:
   ```bash
   aws ssm put-parameter --region us-east-1 --name "/live/trading-app/config/armed" --type String --value "YES" --overwrite
   ```
   Live orders need all three locks: `TRADING_MODE=live` (set by the live stack),
   SSM `armed=YES`, SSM `kill_switch=OFF`. Remove any one to stop trading.
5. Scale to full capital only after two live rebalances reconcile cleanly.

---

## 8. Operations

| Situation | Action |
|---|---|
| Stop everything now | `uv run trading-app kill-switch-halt --env live` |
| Resume after review | `uv run trading-app kill-switch-reset --env live --confirm-live` |
| Drawdown breaker fired (>15% below the deposit-adjusted high-water mark) | Investigate, then reset the kill switch manually. Never automate this. |
| A month's plan is `HALTED` or `PARTIAL_ATTENTION_REQUIRED` | Check the SNS message and Alpaca. That month is skipped by design; the next month-end signal runs normally. To retry the same day, set the plan back to `PENDING_EXECUTION` (and `exec_date` to today) with `aws dynamodb update-item` on `PLAN#YYYY-MM` / `STRATEGY#haa`, then invoke `EXECUTE_REBALANCE` between 09:40 and 15:30 ET. |
| Ledger row says `FX_PENDING_BACKFILL` | Both FX sources were down. Fill the AUD/USD rate for that date from the RBA F11 table before giving the ledger to your accountant. |
| Yearly | `uv lock --upgrade-package exchange-calendars` (NYSE holiday rules) and redeploy; download `ato-tax-ledger/FY*/` for your tax return and IRS Form 1042-S. |

Expected cost: roughly US$1/month (Lambda, Scheduler, DynamoDB and SSM are in the
free tier; a few cents of S3/CloudWatch; two custom metrics ≈ US$0.60).

### Teardown (paper)

```bash
cd infra && npx -y aws-cdk@2 destroy TradingAppPaperStack
```

The DynamoDB table and S3 bucket are retained on purpose (audit records). Delete
them by hand if you are sure.
