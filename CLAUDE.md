# CLAUDE.md — Automated ETF Tactical Allocation App (AWS + Alpaca)

## Project Overview
Single-user, cash-only, unleveraged US ETF tactical allocation system running **HAA Balanced** (monthly cadence) on AWS Serverless (`us-east-1`) via `alpaca-py`. Authoritative design and acceptance criteria live in `@SPEC.md`.

## Mandatory Verification Commands
Run these after every meaningful change; all must pass with zero errors:
- Lint & format check: `uv run ruff check src tests infra && uv run ruff format --check src tests infra`
- Strict static typing: `uv run mypy src infra`
- Unit & integration tests (offline, zero network calls): `uv run pytest -q`
- AWS CDK synthesis check: `./scripts/build_lambda.sh && cd infra && npx -y aws-cdk@2 synth --quiet`

## Non-Negotiable Architecture & Safety Invariants
1. **Paper-First, Dry-Run Default:** Every CLI entry point and test defaults to `paper=True` and `dry_run=True`. Live execution requires ALL THREE: `TRADING_MODE=live`, SSM `armed == "YES"`, and SSM `kill_switch == "OFF"`.
2. **Zero Scraping in Production:** NEVER import `yfinance` or web scrapers anywhere under `src/` or `infra/`. Production market data MUST come exclusively from `alpaca-py` (`StockHistoricalDataClient`, `feed=DataFeed.SIP`, `adjustment=Adjustment.ALL`) queried at least 20 minutes after market close.
3. **No VPC / No NAT Gateway:** Lambda functions run in the standard AWS-managed network (no VPC) to avoid ~$33/month NAT Gateway charges.
4. **No Legacy EventBridge Rules:** Always use **Amazon EventBridge Scheduler** (`CfnSchedule` / `aws_scheduler`) with `schedule_expression_timezone="America/New_York"` for native US DST handling.
5. **Deterministic Idempotency:** Every order MUST carry a deterministic `client_order_id` locked in DynamoDB (`attribute_not_exists`) AND verified via Alpaca before submission. Never treat order submission (HTTP 200) as a fill.
6. **Hard Symbol Whitelist & Cash-Only:** Reject any ticker outside the approved 10-ETF HAA universe (`TIP`, `SPY`, `IWM`, `VEA`, `VWO`, `VNQ`, `DBC`, `IEF`, `TLT`, `BIL`, plus optional `SGOV`, `ACWX`, `AGG`), reject any short sell, and cap gross exposure at 99.5% of settled cash.
7. **Exact Decimal Money Math:** Use `decimal.Decimal` (never `float`) for cash balances, share quantities, limit prices, and ATO tax ledger calculations.
8. **No Dead Code or Reused Flags:** Delete deprecated flags and unused code paths immediately. Never reuse an SSM parameter or feature flag name for a new purpose.
9. **No Secrets in Code or Logs:** Never read, print, or commit `.env` or API keys. Mask all credentials in structured JSON logs.

## Workflow Rules
- Follow strict TDD: write failing `pytest` tests for every strategy rule, risk gate, and idempotency edge case BEFORE implementing production code.
- Keep commits small, atomic, and milestone-scoped as defined in `@SPEC.md` Section 9.
- Do not modify strategy mathematical definitions or add extra indicators unless explicitly instructed by the user.

