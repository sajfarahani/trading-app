# trading-app

A personal, single-user, cash-only ETF tactical-allocation system. It runs
**HAA Balanced** (Keller & Keuning, 2023) once a month on AWS Lambda and trades
through **Alpaca**. Built from the *Retail Algorithmic Trading App Blueprint*.
[`SPEC.md`](SPEC.md) is the authoritative specification and
[`DEPLOY.md`](DEPLOY.md) the runbook.

**New here? Start with [`docs/GUIDE.md`](docs/GUIDE.md)**: how it works in plain
English, a step-by-step walkthrough from your laptop to live trading, and the
productionisation checklist.

> Paper first. Nothing here is financial advice, and backtests are not live
> results. Run the 60–90 day paper soak before funding a live account.

## How it works

```
 EventBridge Scheduler (America/New_York, 1 retry, SQS DLQ)
   16:30 / 13:30  SIGNAL_GENERATE ─┐   09:45 EXECUTE_REBALANCE ─┐   10:30 RECONCILE   16:15 DAILY_HEALTH
                                   ▼                            ▼
                        ┌─────────────── Lambda (Python 3.12, ARM64, concurrency 1, no VPC) ───────────────┐
                        │ month-end + 20 min? ─▶ Alpaca SIP daily bars ─▶ data gates ─▶ HAA ─▶ plan         │
                        │ kill switch ─▶ triple lock ─▶ market window ─▶ drawdown ─▶ sells ─▶ cash ─▶ buys │
                        └───────┬───────────────┬─────────────────┬────────────────┬──────────────────────┘
                     SSM (keys, kill_switch,   DynamoDB          S3 (bars, decisions,   SNS e-mail + 4 alarms
                          armed)               (plans, locks,     ATO trade & income     + US$5 budget
                                                HWM, equity)      ledgers in AUD)
```

**Strategy.** On the last NYSE session of each month, score each ETF by the
average of its 1, 3, 6 and 12-month total returns. If `TIP` (the canary) scores
below zero, hold 100% of the stronger of `BIL`/`IEF`. Otherwise hold the top 4 of
`SPY IWM VEA VWO VNQ DBC IEF TLT` at 25% each, sending any slot with a
non-positive score to that safe asset. Trades go in the next morning.

**Safety.** Paper and dry-run by default. Live orders need `TRADING_MODE=live`,
SSM `armed=YES` and SSM `kill_switch=OFF`. Other safeguards:

* Each order has a deterministic `client_order_id`, locked in DynamoDB and checked
  with Alpaca before it is sent. Only an HTTP 404 from Alpaca counts as "not sent".
* Sells go first and are polled until filled. Buys are sized from the refreshed
  cash balance and capped at 99.5% of it.
* Orders are DAY limit orders with a ±0.30% collar.
* Hard limits: symbol whitelist, no shorts or margin, 16 orders per run, 1.05× equity turnover.
* Any single-day move over 25% (a "bad tick") aborts the run.
* A drawdown of more than 15% below the deposit-adjusted high-water mark sets the
  kill switch to `HALT` and sends an alert.

## Quick start

```bash
uv sync --all-groups
uv run pytest -q                                   # offline: moto + mocked Alpaca
uv run trading-app backtest --data prices/ --out reports/haa.md
uv run trading-app dry-run-signal                  # needs paper keys in your shell
```

`backtest` reads adjusted daily prices from a long CSV (`date,symbol,close[,open]`)
or a folder of per-symbol CSV/Parquet files, for example from Tiingo or EODHD. It
reports:

* CAGR, Sharpe, Sortino, maximum drawdown, Calmar and turnover, for the full
  period, 2008+, 2020+ and the post-publication period from February 2023;
* sensitivity to 0, 10 and 25 bps of slippage;
* trading at the signal close versus the next session's open;
* calendar years against SPY and rolling 36-month windows;
* after-tax results at Australian marginal rates of 32%, 39% and 47%, against
  SPY buy-and-hold.

## Verification

```bash
uv run ruff check src tests infra && uv run ruff format --check src tests infra
uv run mypy src infra tests
uv run pytest -q
./scripts/build_lambda.sh && (cd infra && npx -y aws-cdk@2 synth --quiet)
```

## Layout

| Path | What |
|---|---|
| `src/trading_app/strategies/` | `haa_balanced.py`, optional `dual_momentum_gem.py`, `Strategy` protocol |
| `src/trading_app/domain/` | Decimal models, NYSE calendar (holidays, early closes, DST) |
| `src/trading_app/risk/gates.py` | All pre-trade and portfolio gates |
| `src/trading_app/broker/` | `BrokerAdapter`, Alpaca implementation, IBKR Phase-2 stub |
| `src/trading_app/execution/rebalancer.py` | Two-phase sells-first idempotent executor |
| `src/trading_app/state/` | DynamoDB single table, SSM flags and credentials |
| `src/trading_app/audit/` | S3 audit trail, ATO CSV ledgers, AUD/USD FX, SNS alerts, metrics |
| `src/trading_app/service.py`, `handlers/` | The four scheduled actions and the Lambda router |
| `src/trading_app/research/` | Offline backtester and report |
| `src/trading_app/cli.py` | `backtest`, `dry-run-signal`, `reconcile`, `kill-switch-halt/reset` |
| `infra/` | CDK: `TradingAppPaperStack`, `TradingAppLiveStack`, `GithubOidcStack` |
| `.github/workflows/` | CI quality gates, then OIDC deploys (paper on `main`, live by approval) |

## Notes and deliberate deviations from SPEC.md

* **Golden fixture is synthetic.** No real October 2026 prices were available
  offline. `tests/fixtures/haa_2026_10_synthetic.csv` is built so that the
  reference allocation (25% each DBC, IWM, SPY and VEA) comes out. Swap in real
  adjusted closes to make it a true golden test.
* **Quote feed.** Daily bars use SIP. The live bid/ask used for order collars
  defaults to **IEX**, because Alpaca's free plan does not include real-time SIP
  quotes. If the IEX book is empty or wide, the collar is based on the last
  trade instead. Set `QUOTE_FEED=sip` if you subscribe to SIP.
* **Collar rounding.** Limit prices are whole cents, rounded down for sells and
  up for buys, so orders stay marketable inside the ±0.30% collar.
* **Kill switch during signal generation.** With the kill switch at `HALT`, the
  month-end signal is still computed and recorded (it only reads data). Execution
  is blocked.
* **Logging.** Logs and metrics use a small built-in JSON logger that masks
  credentials, plus CloudWatch Embedded Metric Format, instead of
  `aws-lambda-powertools`. This keeps the Lambda bundle smaller.
* **CDK CLI.** The CDK CLI is a Node tool, so synth and deploy use
  `npx aws-cdk@2`. The US$5 budget is account-wide, so only the paper stack
  creates it.
* **Lambda bundle.** It uses `manylinux_2_28` ARM64 wheels. The Python 3.12
  Lambda runtime is Amazon Linux 2023, and numpy 2.5 no longer publishes
  `manylinux2014` ARM wheels.
* **Extra income ledger.** An income ledger (`income.csv`) records dividends, US
  withholding and fees, for the Foreign Income Tax Offset (FITO) claim.

## Compliance reminders (Australia)

* For your own account only. Do not run it for anyone else (ASIC/AFSL).
* Submit W-8BEN to get the 15% US withholding rate, and claim FITO.
* There is no automated tax-loss harvesting (wash-sale risk under TR 2008/1).
* Have a registered tax agent review the first year's ledger.
