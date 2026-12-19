# SPEC.md — Production Specification: Automated HAA Balanced ETF Trading App on AWS

## 1. Mission & Scope
Build, thoroughly test, and prepare for AWS deployment a personal, single-user automated ETF trading application that executes **Wouter Keller & Jan Willem Keuning's Hybrid Asset Allocation (HAA Balanced)** strategy on a monthly schedule through **Alpaca Markets** (`alpaca-py`), with a clean `BrokerAdapter` abstraction to allow future **Interactive Brokers Australia (`ib_async`)** support.

### Explicitly Out of Scope (Do Not Build)
- Intraday / minute-bar trading, short selling, margin borrowing, options trading, or cryptocurrency trading.
- Machine learning / LLM-generated live trade signals (all signals must be 100% deterministic math).
- Multi-user authentication, SaaS billing, copy-trading, or public web dashboards (personal use only to comply with Australia's ASIC self-dealing boundary).
- Automated June 30 tax-loss harvesting (avoid ATO TR 2008/1 wash-sale risk).
- Any AWS VPC, NAT Gateway, RDS database, or always-on EC2/ECS compute in Phase 1.

---

## 2. Technology Stack & Repository Layout

### Tooling & Versions
- **Python:** 3.12+ managed via `uv` (`pyproject.toml` + `uv.lock`).
- **Core Libraries:** `alpaca-py>=0.43.0`, `pydantic>=2.8`, `pydantic-settings>=2.4`, `pandas>=2.2`, `numpy>=2.0`, `exchange-calendars>=4.5`, `boto3>=1.35`, `aws-lambda-powertools>=3.0`, `httpx>=0.27`.
- **Dev/Test Libraries:** `pytest>=8.3`, `pytest-cov`, `moto[dynamodb,s3,ssm,sns]>=5.0` (offline AWS mocking), `freezegun`, `ruff`, `mypy`, `boto3-stubs[dynamodb,s3,ssm,sns]`.
- **Infrastructure as Code:** AWS CDK v2 (`aws-cdk-lib>=2.160`) in Python under `infra/`.

### Repository Structure

| Path | Responsibility |
| :--- | :--- |
| `src/trading_app/config.py` | Pydantic settings, environment validation, immutable `ALLOWED_SYMBOLS` whitelist. |
| `src/trading_app/domain/models.py` | Immutable Pydantic / dataclass models (`BarSeries`, `MomentumScore`, `TargetAllocation`, `RebalancePlan`, `PlannedOrder`, `FillRecord`, `TaxLedgerRow`). |
| `src/trading_app/domain/calendar.py` | NYSE (`XNYS`) calendar helper via `exchange_calendars`: last trading day of month, first trading day of month, early-close detection, lookback month-end date resolution. |
| `src/trading_app/strategies/base.py` | `Strategy` protocol (`compute_targets(as_of_date, prices) -> TargetAllocation`). |
| `src/trading_app/strategies/haa_balanced.py` | Exact HAA Balanced (1-3-6-12m unweighted total return + `TIP` canary + Top 4 of 8 offensive + `BIL`/`IEF` safe fallback). |
| `src/trading_app/strategies/dual_momentum_gem.py` | Optional plugin: Gary Antonacci Dual Momentum GEM (`SPY`, `ACWX`, `BIL`, `AGG`/`BIL` defensive option). |
| `src/trading_app/risk/gates.py` | Pre-trade and portfolio safety gates (kill switch, triple-lock live guard, data freshness, bad-tick >25% jump filter, symbol whitelist, cash-only 99.5% cap, 15% drawdown circuit breaker, max order notional). |
| `src/trading_app/broker/base.py` | Abstract `BrokerAdapter` interface (account, positions, clock, SIP daily bars, latest quote, submit/poll/cancel orders, get by `client_order_id`, dividends/activities). |
| `src/trading_app/broker/alpaca_adapter.py` | Production `alpaca-py` implementation using `TradingClient` and `StockHistoricalDataClient` (`feed=DataFeed.SIP`, `adjustment=Adjustment.ALL`). |
| `src/trading_app/broker/ibkr_stub.py` | Interface-compliant placeholder raising `NotImplementedError` with Phase 2 migration notes for `ib_async`. |
| `src/trading_app/state/dynamo_store.py` | DynamoDB persistence: conditional idempotency locks, rebalance plans, system state (high-water mark), execution records. |
| `src/trading_app/state/ssm_config.py` | SSM Parameter Store reader/writer for `SecureString` credentials, `kill_switch`, and `armed` flags. |
| `src/trading_app/audit/s3_ledger.py` | Immutable S3 writer for raw SIP bar snapshots, decision JSONs, and ATO-compliant CSV tax ledger (including AUD/USD FX rate lookup via Frankfurter/RBA fallback + cached rates). |
| `src/trading_app/execution/rebalancer.py` | Two-phase sells-first execution orchestrator: cancel stale open orders -> compute deltas -> execute sells & poll to terminal fill -> verify settled cash -> execute buys with collared `DAY` limit orders -> reconcile. |
| `src/trading_app/handlers/lambda_entry.py` | Single Lambda entry router handling four EventBridge Scheduler actions: `SIGNAL_GENERATE`, `EXECUTE_REBALANCE`, `RECONCILE`, `DAILY_HEALTH`. |
| `src/trading_app/research/backtester.py` | Offline event-driven backtester for 20-year CSV/Parquet ETF histories: computes CAGR, Sharpe, Sortino, Max DD, annual turnover, slippage sensitivity, walk-forward windows, and Australian after-tax simulation (32%/39%/47%). |
| `src/trading_app/cli.py` | Local CLI (`backtest`, `dry-run-signal`, `reconcile`, `kill-switch-halt`, `kill-switch-reset`) defaulting strictly to `paper=True` and `dry_run=True`. |
| `infra/app.py` & `infra/stacks/trading_stack.py` | AWS CDK v2 Python app creating isolated `TradingAppPaperStack` and `TradingAppLiveStack`, plus `GithubOidcStack`. |
| `.github/workflows/ci.yml` & `deploy.yml` | CI quality gates on all PRs + OIDC passwordless deploy to Paper (on `main`) and Live (manual approval environment). |
| `tests/` | Comprehensive unit, property, moto-backed AWS integration, idempotency, and chaos-drill tests. |

---

## 3. Exact Quantitative Strategy Specification

### 3.1 HAA Balanced (`haa_balanced.py` — Default Strategy)
- **Canary:** `TIP`
- **Defensive Safe Assets:** `["BIL", "IEF"]` (configurable T-bill ETF: `BIL` default or `SGOV`).
- **Offensive Risk Assets (8):** `["SPY", "IWM", "VEA", "VWO", "VNQ", "DBC", "IEF", "TLT"]`
- **Price Series Requirement:** Daily total-return adjusted close prices (`adjustment=Adjustment.ALL` in `alpaca-py`, which adjusts for both splits and cash dividends).
- **Lookback Anchors:** Given month-end evaluation trading date `D_0` (verified last `XNYS` session of month `M`), locate the exact closing prices on the **last `XNYS` trading session** of months `M-1`, `M-3`, `M-6`, and `M-12` (denoted `P_1`, `P_3`, `P_6`, `P_12`).
  - If any ticker is missing any anchor bar or has price `<= 0`, **abort with `DataIntegrityError`** (never silently substitute zero or forward-fill more than 2 days).
- **Momentum Score:**
  - `R_k = (P_0 / P_k) - 1` for `k` in `{1, 3, 6, 12}`.
  - `Score = (R_1 + R_3 + R_6 + R_12) / 4`.
- **Allocation Decision:**
  1. Choose `safe_asset = "BIL"` if `Score("BIL") >= Score("IEF")` else `"IEF"`.
  2. If `Score("TIP") < 0`: return `{safe_asset: Decimal("1.00")}`.
  3. Else (`Score("TIP") >= 0`):
     - Sort the 8 offensive assets by `(-Score, ticker_alphabetical)` for deterministic tie-breaking.
     - Take the top 4 assets.
     - Initialize target weights dict `{}`. For each of the 4 selected assets:
       - If `Score(asset) > 0`: add `Decimal("0.25")` to `weights[asset]`.
       - Else (`Score(asset) <= 0`): add `Decimal("0.25")` to `weights[safe_asset]`.
  4. Assert `sum(weights.values()) == Decimal("1.00")` and every symbol is in `ALLOWED_SYMBOLS`.

### 3.2 Rebalance Drift Threshold
To avoid unnecessary micro-trades when target ETFs have not changed:
- Compute `target_notional = equity * Decimal("0.995") * target_weight` (retaining a 0.5% cash buffer so limit-order fills and rounding never breach settled cash).
- Skip orders for a ticker if BOTH:
  - Ticker is already held AND remains in target weights, AND
  - `abs(current_weight - target_weight) < Decimal("0.02")` (2% drift band) AND `abs(delta_notional) < Decimal("100.00")`.
- Full exits (`target_weight == 0`) and new entries (`current_weight == 0`) ALWAYS execute (down to $10 minimum notional).

---

## 4. Risk Management & Knight Capital-Proof Safety Gates (`risk/gates.py`)

Every gate executes **before** submitting any order. A single failure aborts the run, logs structured JSON reason codes, and publishes an SNS alert:

1. **Kill Switch Check:** Read SSM `/{env}/trading-app/config/kill_switch`. If value != `"OFF"`, abort immediately with `KillSwitchEngagedError`.
2. **Triple-Lock Live Guard:** If `env == "live"`, require:
   - Environment variable `TRADING_MODE == "live"`, AND
   - SSM `/live/trading-app/config/armed == "YES"`, AND
   - Adapter initialized with `TradingMode.LIVE` (`paper=False`) and explicit base URL verified as `https://api.alpaca.markets` (never `paper-api.alpaca.markets`).
3. **Market Clock & Calendar Gate:**
   - For `SIGNAL_GENERATE`: must be last `XNYS` trading session of the month AND current ET time `>= session_close + 20 minutes` (ensuring Alpaca's 15-minute delayed SIP daily bar is finalized, including 1:00 PM ET early-close sessions).
   - For `EXECUTE_REBALANCE`: `trading_client.get_clock().is_open` MUST be `True` AND time must be between `09:40 ET` and `15:30 ET` on the scheduled execution date.
4. **Data Quality & Bad-Tick Gate:**
   - Every symbol in the 10-ETF universe must have a bar stamped for `as_of_date`.
   - Reject if any symbol exhibits a single-day close-to-close return `abs(r) > 0.25` (25%) — flags broken split adjustments or corrupted feeds.
5. **Symbol Whitelist & Cash-Only Gate:**
   - Reject any symbol not in `ALLOWED_SYMBOLS`.
   - Reject any short sell (`sell_qty > current_position_qty`).
   - Verify no margin borrowing is used and total buy notional `<= available_cash * Decimal("0.995")`.
6. **Portfolio Drawdown Circuit Breaker:**
   - Compare current broker `account.equity` against `high_water_mark` in DynamoDB (adjusted for net cash deposits/withdrawals tracked via Alpaca account activities so withdrawals do NOT falsely trigger a drawdown halt).
   - If drawdown exceeds `MAX_DRAWDOWN_PCT = Decimal("0.15")` (15%), automatically set SSM `kill_switch = "HALT"`, refuse new risk-on orders, and emit a CRITICAL SNS alert.
7. **Single-Order & Total-Turnover Caps:**
   - Reject if sum of buy orders > `1.05 * equity` or sum of sell orders > `1.05 * equity`.
   - Enforce `MAX_ORDERS_PER_RUN = 16` hard ceiling.

---

## 5. Execution Orchestration & Idempotency (`execution/rebalancer.py`)

### Deterministic Client Order IDs
Format: `{strategy_id}-{rebalance_ym}-{symbol}-{side}-r{attempt}` (e.g., `haa-202612-SPY-buy-r1`, max 48 chars per Alpaca spec).

### Two-Phase Sells-First Protocol
1. **Plan Lookup:** Load today's `PENDING_EXECUTION` plan from DynamoDB. If none exists or status is already `COMPLETED`, exit cleanly (idempotent no-op).
2. **Pre-Flight Cancel:** Cancel any stale open orders for universe symbols; confirm cancellation.
3. **Phase A — Sells First:**
   - For every sell order: acquire DynamoDB conditional lock (`PutItem` with `attribute_not_exists(pk)`), check Alpaca `get_order_by_client_id()` (treat ONLY confirmed HTTP 404 as absent; abort on auth/5xx/timeout errors).
   - Fetch latest quote/bar; submit `LimitOrderRequest` with `TimeInForce.DAY`, `extended_hours=False`, `limit_price = round(bid * 0.997, 2)` (0.30% marketable collar, whole cents), and exact `qty` (supporting fractional shares for full closes).
   - Poll every 5 seconds up to 120 seconds until terminal status (`filled`, `canceled`, `rejected`, `expired`).
   - If any sell order fails to fill completely, log warning, emit SNS alert, mark plan `PARTIAL_ATTENTION_REQUIRED`, and **do not proceed to buys**.
4. **Phase B — Cash Refresh & Buys:**
   - Re-query `trading_client.get_account()` to read fresh post-sale settled `cash` / `buying_power`.
   - Compute exact fractional share quantities using `Decimal` (rounded down to 4 decimal places), keeping a 0.5% cash reserve.
   - Submit buy `LimitOrderRequest` (`TimeInForce.DAY`, `extended_hours=False`, `limit_price = round(ask * 1.003, 2)` rounded to whole cents `$0.01`).
   - Poll up to 120 seconds until terminal status.
5. **Post-Trade Audit & ATO Tax Logging:**
   - Record every filled order (`filled_qty`, `filled_avg_price`, `filled_at`, `client_order_id`, fees) into DynamoDB AND append to the S3 CSV tax ledger (`s3://{bucket}/ato-tax-ledger/FY{au_fy}/trades.csv`) with the transaction-date **USD/AUD exchange rate** (fetched from Frankfurter/RBA API with retry, flagging `FX_PENDING_BACKFILL` if unavailable—never failing order reconciliation over an FX lookup).
   - Send concise execution summary via Amazon SNS.

---

## 6. DynamoDB Single-Table Design (`state/dynamo_store.py`)

Table Name: `trading-app-{env}-state` (On-Demand billing mode, Point-in-Time Recovery enabled on `live`, KMS AWS-managed encryption).

| Entity | Partition Key (`pk`) | Sort Key (`sk`) | Key Attributes |
| :--- | :--- | :--- | :--- |
| Rebalance Plan | `PLAN#{YYYY-MM}` | `STRATEGY#{id}` | `status` (`PENDING_EXECUTION`/`COMPLETED`/`HALTED`/`PARTIAL`), `as_of_date`, `exec_date`, `canary_score`, `scores_json`, `target_weights_json`, `s3_snapshot_uri` |
| Order Idempotency Lock | `ORDER#{client_order_id}` | `META` | `broker_order_id`, `symbol`, `side`, `requested_qty`, `limit_price`, `status`, `filled_qty`, `filled_avg_price`, `updated_at` |
| System Health / HWM | `SYSTEM#STATE` | `CURRENT` | `high_water_mark_usd`, `last_equity_usd`, `cumulative_net_deposits_usd`, `last_health_check_utc`, `active_drawdown_pct` |
| Daily Equity Snapshot | `EQUITY#{YYYY-MM-DD}` | `EOD` | `equity_usd`, `cash_usd`, `positions_json`, `reconciliation_ok` |

---

## 7. AWS CDK Infrastructure Specification (`infra/`)

Deploy everything in **`us-east-1`** using two parameterized stacks (`TradingAppPaperStack`, `TradingAppLiveStack`) plus `GithubOidcStack`:

1. **Lambda Function (`TradingRunnerFn`):**
   - Runtime: `Python 3.12`, Architecture: `ARM_64`, Memory: `512 MB`, Timeout: `5 minutes`, Reserved Concurrency: `1`.
   - Packaging: Docker-free `uv`/pip ARM64 bundle or Lambda Layer; **NO VPC attached**.
   - Least-privilege IAM role: Read/Write ONLY on its own `{env}` DynamoDB table, S3 bucket, SNS topic, CloudWatch Log Group (retention 90 days), and SSM path `/{env}/trading-app/*`.
2. **EventBridge Scheduler (`CfnSchedule`, `schedule_expression_timezone="America/New_York"`, `flexible_time_window={"mode": "OFF"}`):**
   - `SignalCheckSchedule`: `cron(30 16 ? * MON-FRI *)` -> `{"action": "SIGNAL_GENERATE"}`
   - `EarlyCloseSignalSchedule`: `cron(30 13 ? * MON-FRI *)` -> `{"action": "SIGNAL_GENERATE"}` (no-ops on normal 4:00 PM close days; fires on 1:00 PM ET early-close month-end sessions)
   - `ExecuteSchedule`: `cron(45 9 ? * MON-FRI *)` -> `{"action": "EXECUTE_REBALANCE"}`
   - `ReconcileSchedule`: `cron(30 10 ? * MON-FRI *)` -> `{"action": "RECONCILE"}`
   - `DailyHealthSchedule`: `cron(15 16 ? * MON-FRI *)` -> `{"action": "DAILY_HEALTH"}`
   - Attach an SQS Dead-Letter Queue (`DLQ`) and set `retry_policy = {"maximum_retry_attempts": 1, "maximum_event_age_in_seconds": 300}`.
3. **Observability & Billing Guardrails:**
   - CloudWatch Alarms (total <= 4 alarms, inside Free Tier): Lambda Errors >= 1, DLQ Visible Messages >= 1, Custom Metric `ReconciliationMismatch` >= 1, Custom Metric `KillSwitchTripped` >= 1 -> wired to SNS topic (`alert_email` CDK context param).
   - AWS Budgets alert at **US$5.00/month** forecasted/actual spend.
4. **GitHub OIDC Stack (`GithubOidcStack`):**
   - Configures IAM OIDC provider for `https://token.actions.githubusercontent.com` (audience `sts.amazonaws.com`).
   - Creates two separate least-privilege roles: `github-deploy-paper-role` (trusts `repo:{owner}/{repo}:ref:refs/heads/main`) and `github-deploy-live-role` (trusts `repo:{owner}/{repo}:environment:prod-live`, requiring manual GitHub Environment approval).

---

## 8. Offline 20-Year Validation Harness (`research/backtester.py`)

Before any paper or live deployment, implement a clean, zero-lookahead offline backtester that ingests a local Parquet/CSV directory of dividend-adjusted daily prices (e.g., 2007–2026 from Tiingo/EODHD) and outputs:
- Full-period and sub-period (2008–2026, 2020–2026, post-Feb 2023 out-of-sample) CAGR, Volatility, Sharpe (over T-bill `BIL`), Sortino, Max Drawdown, Calmar Ratio, and Annual Turnover.
- Friction sensitivity table at 0 bps, 10 bps, and 25 bps one-way slippage.
- **Next-Open Execution Realism Check:** Compare signal-at-close/trade-at-close vs. signal-at-close/trade-at-next-day-open (our live AWS timing) to quantify execution-lag impact.
- **Australian After-Tax Report:** Compares realized annual tax at 32%, 39%, and 47% vs. passive `SPY` buy-and-hold with 50% CGT discount and deferral.
- **Deterministic Golden Fixture Test:** Verify our HAA Balanced implementation reproduces the October 31, 2026 reference allocation (`TIP` positive -> 25% each `DBC`, `IWM`, `SPY`, `VEA`) when fed October 2026 fixture prices.

---

## 9. Implementation Milestones & Acceptance Criteria

Execute strictly one milestone at a time with passing `ruff`, `mypy`, and `pytest` checks before moving forward:

1. **Milestone 1 — Domain, Calendar, HAA & GEM Strategies + Backtester:**
   - `pytest` covers leap years, NYSE holidays, early-close sessions, negative/zero canary transitions, negative offensive asset fallback to `BIL`/`IEF`, tie-breaking, zero lookahead bias, and Decimal sum == 1.00.
2. **Milestone 2 — Risk Gates, Broker Adapter (`alpaca-py`), DynamoDB State & Rebalancer:**
   - `moto` integration tests verify: duplicate invocation produces ZERO duplicate orders; sells execute and fill before buys; partial sell fill halts buys; >25% bad tick aborts; >15% drawdown flips SSM kill switch; triple-lock blocks live mode unless all three flags match; ATO CSV logs exact USD fills and AUD rates.
3. **Milestone 3 — AWS CDK Infrastructure & GitHub Actions OIDC CI/CD:**
   - `cdk synth` succeeds cleanly for Paper, Live, and OIDC stacks; CDK unit assertions verify: ZERO VPCs/NAT Gateways exist in template, Lambda uses `ARM_64` and `reserved_concurrent_executions=1`, EventBridge Scheduler uses `America/New_York`, DLQ attached, and `maximum_retry_attempts == 1`.
4. **Milestone 4 — Local Dry Run & Paper Deployment Verification:**
   - Local `uv run trading-app dry-run-signal` succeeds against Alpaca Paper API (read-only) with zero orders placed; deployment runbook `DEPLOY.md` generated with exact bootstrap and SSM parameter setup commands.

