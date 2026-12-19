# The Trading App Guide

How it works, how to try it safely, and what you need to do before trusting it with real money.

This guide is written for you as the owner and operator. You do not need to read
the code to follow it. Where a step needs a command, the command is given in
full. `DEPLOY.md` has the same commands in a shorter runbook form.

**Contents**

1. [The app in one page](#1-the-app-in-one-page)
2. [The strategy, explained with an example](#2-the-strategy-explained-with-an-example)
3. [A month in the life of the app](#3-a-month-in-the-life-of-the-app)
4. [How an order is placed safely](#4-how-an-order-is-placed-safely)
5. [Every safety net, and what it protects against](#5-every-safety-net-and-what-it-protects-against)
6. [Where everything is stored](#6-where-everything-is-stored)
7. [The emails you will receive and what to do](#7-the-emails-you-will-receive-and-what-to-do)
8. [Walkthrough: from zero to live trading](#8-walkthrough-from-zero-to-live-trading)
9. [Productionisation checklist](#9-productionisation-checklist)
10. [Known limitations and recommended improvements](#10-known-limitations-and-recommended-improvements)
11. [Running costs](#11-running-costs)
12. [Code map, for when you or Claude change something](#12-code-map-for-when-you-or-claude-change-something)
13. [Glossary](#13-glossary)

---

## 1. The app in one page

**What it does.** Once a month it decides how to split your money across up to
10 US exchange-traded funds (ETFs), using a published, rules-only strategy called
*HAA Balanced*. The next morning it trades your Alpaca brokerage account to match.
The rest of the month it does nothing except check that everything is healthy.

**What it does not do.** It does not day-trade, short, borrow or trade options or
crypto. It makes no predictions and uses no AI. Every decision is a fixed
calculation on prices you can check yourself.

**Where it runs.** On Amazon Web Services (AWS), as one small function (AWS
Lambda) that wakes up on a timetable, does one job and stops. Nothing runs
between jobs, which is why it costs about US$1 a month.

```
                         ┌───────────────────────────────┐
  Timetable              │  The runner (one Lambda)      │
  (EventBridge  ───────▶ │  1. read safety switches      │ ───▶ Alpaca (prices, orders)
   Scheduler,            │  2. do today's job            │
   New York time)        │  3. record everything         │
                         └──────┬───────────┬────────────┘
                                │           │
       ┌────────────────────────┘           └────────────────────────┐
       ▼                    ▼                      ▼                    ▼
  SSM Parameter Store   DynamoDB              S3 bucket             SNS → your email
  (API keys, kill       (monthly plans,       (price snapshots,     (summaries, warnings,
   switch, armed flag)   order locks, equity   decisions, ATO tax    alarms, budget)
                         history)              ledger in AUD)
```

**Two copies, fully separate.** There is a *paper* copy (fake money, Alpaca's
paper-trading account) and a *live* copy (real money). They have separate
functions, databases, buckets, keys and switches. You run paper for 2–3 months
before live exists at all.

**Your three controls**, all in AWS SSM Parameter Store:

| Control | Values | Effect |
|---|---|---|
| `/{env}/trading-app/config/kill_switch` | `OFF` / `HALT` | Anything other than `OFF`, including a missing value, blocks all trading. The app sets it to `HALT` itself if losses exceed 15%. |
| `/live/trading-app/config/armed` | `YES` / anything else | Live trading needs `YES`. You set this once, by hand, when you are ready. |
| Live stack setting `TRADING_MODE=live` | set by deployment | The third lock. Only the live deployment has it. |

Live orders need all three: `TRADING_MODE=live`, `armed=YES` and `kill_switch=OFF`.

---

## 2. The strategy, explained with an example

HAA Balanced (Keller & Keuning, 2023) uses 10 ETFs in three roles:

| Role | ETFs | Why |
|---|---|---|
| Canary (early warning) | `TIP`: inflation-protected US Treasuries | When TIP is falling, real interest rates are rising. Historically that is a warning for most other assets. |
| Safe assets | `BIL`: 1–3 month Treasury bills; `IEF`: 7–10 year Treasuries | Where the money hides when the canary signals trouble. |
| Growth assets (8) | `SPY` US large caps, `IWM` US small caps, `VEA` developed ex-US, `VWO` emerging markets, `VNQ` US property, `DBC` commodities, `IEF`, `TLT` 20+ year Treasuries | Diversified sources of return. |

### Step 1: score every ETF

On the last trading day of the month, each ETF gets a **momentum score**: the
average of its returns over the past 1, 3, 6 and 12 months. Returns are
measured from each earlier month's last close to today's close, and include
dividends.

Example: SPY closed at 700 today, and at 686, 660, 621 and 560 at the end of 1,
3, 6 and 12 months ago.

| Period | Return |
|---|---|
| 1 month | 700/686 − 1 = **+2.0%** |
| 3 months | 700/660 − 1 = **+6.1%** |
| 6 months | 700/621 − 1 = **+12.7%** |
| 12 months | 700/560 − 1 = **+25.0%** |
| **Score** | (2.0 + 6.1 + 12.7 + 25.0) / 4 = **+11.45%** |

### Step 2: pick the safe asset

Whichever of `BIL` and `IEF` has the higher score. On a tie, `BIL`.

### Step 3: check the canary

* **TIP score below zero → defensive.** 100% goes into the safe asset. Done.
* **TIP score zero or above → offensive.** Continue.

### Step 4: pick the top four growth ETFs

Rank the 8 growth ETFs by score; ties are broken alphabetically. Take the top 4
at 25% each. **But** if any of those four has a score of zero or below, its 25%
goes to the safe asset instead.

### A worked example

| ETF | Score | |
|---|---|---|
| TIP | +0.5% | canary positive → offensive |
| DBC | +9.1% | rank 1 → 25% |
| IWM | +7.8% | rank 2 → 25% |
| SPY | +6.2% | rank 3 → 25% |
| VEA | −0.4% | rank 4, but negative → its 25% goes to the safe asset |
| VWO, VNQ, IEF, TLT | lower | not selected |
| BIL +0.3% vs IEF +0.1% | | safe asset = BIL |

**Result:** DBC 25%, IWM 25%, SPY 25%, BIL 25%. This is held until next month.

### What to expect

The strategy aims to avoid big losses, not to beat the S&P 500 every year. Your
blueprint notes it returned about +0.3% in 2024 while the S&P 500 returned about
+25%, and about +3% in 2022 when the S&P 500 fell 18%. Expect years where it lags
badly. The rules only work if you do not override them in those years.

---

## 3. A month in the life of the app

All times are New York time (ET). The timetable adjusts for US daylight saving
automatically. In Sydney, 16:30 ET is roughly 07:30–08:30 the next morning.

The function wakes up at the same five times every weekday. On most days most
of those runs check the date and stop immediately ("NOOP").

| Time (ET) | Job | What actually happens |
|---|---|---|
| **13:30** and **16:30** | `SIGNAL_GENERATE` | Only acts on the **last trading day of the month**, at least 20 minutes after the close. Two times are needed because some days close early at 13:00 ET. |
| **09:45** | `EXECUTE_REBALANCE` | Only acts on the **first trading day after a month end**, if a plan is waiting. |
| **10:30** | `RECONCILE` | Every trading day: records new dividends and fees. On rebalance day it also checks the trades against the plan. |
| **16:15** | `DAILY_HEALTH` | Every trading day: records your balance, updates the high-water mark and checks the 15% loss limit. |

### Month end (e.g. Friday 30 October, 16:30 ET): the signal

1. Is today the last trading day of the month, and is it at least 20 minutes after the close? If not, stop.
2. Has this month's plan already been made? If yes, stop. This is why running twice is harmless.
3. Download about 13 months of daily, dividend-adjusted closing prices for the 10 ETFs from Alpaca.
4. **Data checks:**
   * every ETF must have a price for today;
   * no ETF may have moved more than 25% in a single day in that window (a sign of corrupted data).

   Any failure stops the run and emails you.
5. Calculate the scores and target weights (section 2).
6. Save the raw prices and the decision to S3. They are permanent: they cannot be changed later.
7. Save the **plan** to DynamoDB with status `PENDING_EXECUTION` and the date it should trade.
8. Email you. The subject is *"Signal 2026-10: OFFENSIVE"*; the body lists the weights and the trade date.

### Next trading day (e.g. Monday 2 November, 09:45 ET): the trades

1. Is there a `PENDING_EXECUTION` plan for today? If not, stop.
2. Safety gates, in order:
   * kill switch is `OFF`;
   * live locks match (on the live stack), or the paper stack really is using paper keys;
   * the market is open, between 09:40 and 15:30 (earlier on half-days);
   * you are not more than 15% below your high-water mark.

   If any gate fails, the plan becomes `HALTED`, you get a CRITICAL email, and
   nothing trades this month.
3. **Sell first** (section 4), then **buy** with the freed-up cash.
4. Mark the plan `COMPLETED`, or `PARTIAL_ATTENTION_REQUIRED` if something didn't fill.
5. Record every fill in DynamoDB and in the tax ledger, in USD and AUD.
6. Email you the full list of orders and fills.

### 10:30 ET: the double-check

* Compares each order the app recorded with what Alpaca says happened.
* Compares the positions you now hold with the plan. Each fund should be within
  5 percentage points of its target.
* Flags a plan still waiting at this point, which means execution didn't run.
* Any mismatch raises a `ReconciliationMismatch` alarm and emails you.

### Every trading day, 16:15 ET: the health check

* Records your equity, cash and positions.
* Updates the **high-water mark** (your peak balance). Deposits raise it and
  withdrawals lower it, so moving money in or out is never mistaken for a loss.
* If you are more than 15% below the high-water mark, sets the kill switch to
  `HALT` and emails you.

---

## 4. How an order is placed safely

This is the part that protects you from the kinds of failures that have
destroyed trading firms. Example: you hold TLT 50 shares, VNQ 40 shares and SPY
5 shares, plus US$400 cash. Equity is US$12,000.

### Sizing

Each 25% slot targets 12,000 × 0.995 × 25% = **US$2,985**. The 0.5% held back
(`0.995`) absorbs rounding and price movement.

* **TLT, VNQ**: not in the plan → sell all.
* **SPY**: held US$3,500, target US$2,985 → sell about US$515.
* **IWM, VEA, DBC**: not held → buy about US$2,985 each, after the sells.

**Drift band.** A fund already in the plan is left alone if it is within 2
percentage points of its target **and** less than US$100 off. This avoids
pointless tiny trades. Orders under US$10 are skipped.

### Every single order goes through this sequence

```
 1. Build a fixed ID         haa-202610-SPY-sell-r1
                              (strategy-month-symbol-side-attempt)
 2. Lock it in DynamoDB      write it once; a second write with the same ID fails
 3. Ask Alpaca               "do you already have haa-202610-SPY-sell-r1?"
       ├─ yes  → adopt that order; never send it again
       ├─ "not found" (404) → safe to send
       └─ any other answer (timeout, 500, auth error) → STOP the whole run
 4. Send a LIMIT order       sells: at most 0.3% below the bid
                             buys:  at most 0.3% above the ask
                             valid today only, regular hours only
 5. Poll every 5 seconds     an order is not "done" just because Alpaca accepted it
 6. After 120 seconds        cancel anything still open, record what filled
```

Why this matters:

* **The run is restarted or runs twice.** It reuses the same IDs, finds the
  existing orders and adopts them. You cannot end up with a duplicate order.
* **The network drops right after an order is sent.** On the retry, Alpaca says
  "yes, I have it", so nothing is resent.
* **Alpaca is having problems.** The app stops rather than guessing.

### Sells first, then buys

All sells are sent and tracked until they finish. **If any sell does not fill
completely, no buys happen.** The plan is marked `PARTIAL_ATTENTION_REQUIRED`
and you get an email. Only after every sell has filled does the app re-read your
cash balance and size the buys. Total buys are capped at 99.5% of available
cash, which is never more than your actual cash, so margin can never be used.

---

## 5. Every safety net, and what it protects against

| Risk | Protection | Where it's tested |
|---|---|---|
| Accidentally trading real money | Separate paper/live stacks; three locks for live; paper stack refuses live keys/URL; CLI is paper-only and can't send orders | `test_gates.py`, `test_service.py` (triple lock) |
| Duplicate orders | Fixed order IDs + DynamoDB lock + Alpaca lookup; one instance at a time (reserved concurrency 1); scheduler retries once at most | `test_rebalancer.py` |
| Buying with money you don't have | Sells must fully fill first; cash re-read; buys ≤ 99.5% of cash; never more than cash | `test_rebalancer.py` |
| Corrupted prices | Missing bar today → stop; any >25% one-day move → stop; zero or negative price → stop | `test_gates.py`, `test_haa_balanced.py` |
| Runaway trading | Max 16 orders per run; buys and sells each ≤ 1.05× equity; ETF whitelist; no shorts | `test_gates.py` |
| A crash in the markets | Over 15% below high-water mark → kill switch `HALT` automatically | `test_service.py` |
| Deposits/withdrawals misread as losses | High-water mark adjusted for every deposit and withdrawal | `test_service.py` |
| Holidays, half-days, daylight saving | Official NYSE calendar; New York-time schedules | `test_calendar.py` |
| Silent failures | Every error emails you; 4 alarms (errors, missed schedule, mismatch, kill switch) | `tests/infra/` |
| Bad code deployed | Tests, type checks and synth must pass before any deploy; live needs your approval in GitHub | `.github/workflows/` |
| Leaked keys | Keys only in encrypted SSM; never in code, logs or CI; logs mask anything key-like | `test_audit_and_config.py` |
| Cloud bill surprise | No VPC/NAT Gateway; US$5/month budget alert | `tests/infra/` |
| Lost or edited records | Price snapshots and decisions are write-once; the runner has no delete permission; live bucket is locked for 5 years | `tests/infra/`, `test_audit_and_config.py` |
| The runner arming itself | It may only write the kill switch, never the `armed` flag or keys | `tests/infra/` |

---

## 6. Where everything is stored

### S3 bucket (your permanent record)

| Path | Contents |
|---|---|
| `bars/YYYY-MM/haa-<date>.json` | The exact prices used for each monthly decision |
| `decisions/YYYY-MM/haa-<date>.json` | Every score, the mode, the safe asset and the weights |
| `ato-tax-ledger/FY2027/trades.csv` | Every fill. Columns include the date in New York and in Sydney, the Australian financial year, quantity, price, USD amount and the AUD/USD rate used, with its date and source. |
| `ato-tax-ledger/FY2027/income.csv` | Dividends (`DIV`), US tax withheld (`DIVNRA`) and fees, in USD and AUD. You need these for the Foreign Income Tax Offset (FITO). |
| `fx-cache/USDAUD/<date>.json` | Cached exchange rates |

The financial year (FY2027 = 1 July 2026 to 30 June 2027) is decided by the
**Sydney** date of each trade. A trade at 10:30 ET on 30 June is 1 July in
Sydney, so it falls in the next financial year. Check this treatment with your
accountant.

Exchange rates come from the European Central Bank (via Frankfurter), with the
Reserve Bank of Australia as a fallback. If both are down, the row is marked
`FX_PENDING_BACKFILL`. The trade is still recorded; only the AUD figure is left
blank.

### DynamoDB table (the app's working memory)

| Item | Meaning |
|---|---|
| `PLAN#2026-10` | The month's plan and its status |
| `ORDER#haa-202610-SPY-buy-r1` | Each order's lock, status and fill details |
| `SYSTEM#STATE` | High-water mark, latest equity, cumulative deposits, current drawdown |
| `EQUITY#2026-11-02` | Daily balance snapshot |

### SSM Parameter Store

Keys and switches, under `/paper/trading-app/` and `/live/trading-app/`.

---

## 7. The emails you will receive and what to do

| Subject starts with | Meaning | What to do |
|---|---|---|
| `[PAPER][INFO] Signal 2026-10: OFFENSIVE` | Month-end decision made | Nothing. Optionally glance at the weights. |
| `[PAPER][INFO] Rebalance 2026-10 COMPLETED` | Trades done | Nothing. |
| `[...][CRITICAL] Rebalance 2026-10 PARTIAL_ATTENTION_REQUIRED` | Something didn't fill; buys may have been skipped | Log into Alpaca and look at the orders. Usually a thin market or a rejection. You can leave the cash until next month or rebalance by hand. |
| `[...][CRITICAL] Rebalance 2026-10 HALTED` | A safety gate blocked trading; the reason code is in the email | Read the reason: `KILL_SWITCH_ENGAGED`, `LIVE_GUARD_BLOCKED`, `OUTSIDE_MARKET_WINDOW`, `DRAWDOWN_CIRCUIT_BREAKER`. That month is skipped. See DEPLOY.md §8 to retry the same day. |
| `[...][CRITICAL] Kill switch tripped (HALT)` | You are more than 15% below your high-water mark | Review calmly. When you choose to resume: `uv run trading-app kill-switch-reset --env live --confirm-live` |
| `[...][CRITICAL] SIGNAL_GENERATE failed: BAD_TICK` (or `DATA_INTEGRITY`, `BROKER_ERROR`) | Bad data or Alpaca problem at month end | No plan was made. Check the prices; invoke `SIGNAL_GENERATE` again once fixed (same evening). |
| `[...][WARNING] Reconciliation mismatch` | Holdings or orders differ from the plan | Compare Alpaca with the plan. Manual trades in the account cause this. |
| `[...][WARNING] ATO ledger append failed` / `Income ledger update failed` | Recording failed; the trades are still in DynamoDB | Investigate; rerun `RECONCILE` for income. |
| `ALARM: trading-app-...` (from CloudWatch) | One of the 4 alarms fired | Check the CloudWatch log group `/aws/lambda/trading-app-<env>-runner`. |
| `AWS Budgets: ... exceeded` | Spend over US$5/month | Check AWS Billing for what's costing money. |

**Rule of thumb.** Never "fix" a missed month by trading on gut feel. Skipping a
month is a safe outcome; the next month-end resumes normally.

---

## 8. Walkthrough: from zero to live trading

Each stage ends with a ✅ check you should see before moving on. Budget about
2 weeks of evenings for stages A–E, then 2–3 months of mostly waiting.

### Stage A. Get the code running on your computer (30 min)

1. Install **uv** (Python manager): https://docs.astral.sh/uv/getting-started/installation/
2. Install **Node.js 22** (needed only for the AWS deploy tool): https://nodejs.org
3. Get the code onto your machine (after the GitHub access issue is fixed and
   the branch is pushed):
   ```bash
   git clone https://github.com/sajfarahani/trading-app.git ~/projects/trading-app
   cd ~/projects/trading-app
   git checkout claude/dazzling-faraday-rtspvo
   ```
   Keep this folder **outside** Google Drive, Dropbox or iCloud folders. Sync
   tools corrupt git repositories.
4. Install and run everything:
   ```bash
   uv sync --all-groups
   uv run pytest -q
   ```
   ✅ About 200 tests pass in under a minute, with no network access needed.

### Stage B. Validate the strategy on 20 years of real data (1–2 evenings)

The app has only been tested on **synthetic** prices so far. Before trusting it,
check it on real history.

1. Get a free API token from **Tiingo** (tiingo.com), or buy one month of EODHD.
2. Download adjusted daily prices for the 10 ETFs (plus `SGOV`, `ACWX`, `AGG`
   if you want to test the alternatives):
   ```bash
   mkdir -p data/prices
   export TIINGO_TOKEN=<your token>        # in your shell only
   for s in TIP SPY IWM VEA VWO VNQ DBC IEF TLT BIL; do
     curl -s "https://api.tiingo.com/tiingo/daily/$s/prices?startDate=2005-01-01&format=csv&token=$TIINGO_TOKEN" \
       -o "data/prices/$s.csv"
   done
   ```
   The loader reads Tiingo's `adjClose`/`adjOpen` columns automatically. The
   `data/` folder is git-ignored.
3. Run the report:
   ```bash
   uv run trading-app backtest --data data/prices --out reports/haa.md
   ```
   The first possible signal is about mid-2008: BIL and VEA launched in 2007,
   and the strategy needs 12 months of history.
4. Read `reports/haa.md` and compare with published HAA Balanced figures (your
   blueprint quotes about 9.7% a year, a −9.3% maximum drawdown and a Sharpe
   ratio of about 0.9 for September 2008 to October 2026). **Small differences
   are normal** (data source, timing); **large ones mean something is wrong.
   Stop and investigate.**
5. Make the "golden" test real. Replace `tests/fixtures/haa_2026_10_synthetic.csv`
   with real closes in the same `date,symbol,close` format, and check the
   expected allocation in `test_golden_fixture_october_2026` against a published
   source (e.g. Allocate Smartly, or the authors' own updates).

✅ Your backtest is close to published results, and the golden test passes on real prices.

### Stage C. Connect to an Alpaca paper account (30 min)

1. Create an Alpaca account at alpaca.markets. The **paper** account is free and
   available immediately.
2. In the paper dashboard, generate an API key and secret. Store them in a
   password manager.
3. Run the read-only dry run:
   ```bash
   export APCA_API_KEY_ID=<paper key>
   export APCA_API_SECRET_KEY=<paper secret>
   uv run trading-app dry-run-signal
   ```

✅ It prints the most recent month-end's scores, the weights and the orders it *would* place
(`orders_if_executed_now`), ending with `dry run complete: zero orders placed`. **This is the first time the code talks to the
real Alpaca API**, so read the output carefully. Weights should match a manual
calculation from section 2.

### Stage D. Set up AWS safely (1–2 hours)

1. Create an AWS account at aws.amazon.com.
2. **Secure the root user immediately:**
   * turn on MFA (multi-factor authentication);
   * never use the root user again after this setup.
3. In **IAM Identity Center**, create a user for yourself with
   `AdministratorAccess`, and turn on MFA for it.
4. Install the AWS CLI v2 and sign in:
   ```bash
   aws configure sso          # follow the prompts; region us-east-1
   aws sts get-caller-identity
   ```
5. Check the Lambda concurrency limit:
   ```bash
   aws lambda get-account-settings --region us-east-1 --query AccountLimit.ConcurrentExecutions
   ```
   If it prints `10`, request an increase to 100 in **Service Quotas → AWS Lambda
   → Concurrent executions**. It's free, but may take a day.
6. *(Recommended)* Turn on **CloudTrail**: one management-events trail is free
   apart from a few cents of S3 storage. It records who changed what, including the kill switch.

✅ `get-caller-identity` shows your Identity Center user (not root), and the concurrency limit is above 10.

### Stage E. Deploy the paper system (1 hour)

1. Store the paper keys and switch in AWS (DEPLOY.md §1):
   ```bash
   aws ssm put-parameter --region us-east-1 --name "/paper/trading-app/alpaca/api_key"    --type SecureString --value "<PAPER_KEY>"
   aws ssm put-parameter --region us-east-1 --name "/paper/trading-app/alpaca/api_secret" --type SecureString --value "<PAPER_SECRET>"
   aws ssm put-parameter --region us-east-1 --name "/paper/trading-app/config/kill_switch" --type String --value "OFF"
   ```
2. Build and deploy (DEPLOY.md §2):
   ```bash
   ./scripts/build_lambda.sh
   cd infra
   npx -y aws-cdk@2 bootstrap aws://<ACCOUNT_ID>/us-east-1
   npx -y aws-cdk@2 deploy GithubOidcStack -c github_owner=sajfarahani -c github_repo=trading-app
   npx -y aws-cdk@2 deploy TradingAppPaperStack -c alert_email=<your email>
   ```
3. **Click the confirmation link** in the email from AWS Notifications.
   Without it you get no alerts.
4. Run a health check:
   ```bash
   aws lambda invoke --region us-east-1 --function-name trading-app-paper-runner \
     --cli-binary-format raw-in-base64-out --payload '{"action":"DAILY_HEALTH"}' /dev/stdout
   ```

✅ The response shows `"result": "OK"` and your paper equity (Alpaca paper accounts start with US$100,000).

### Stage F. Set up GitHub automatic deploys (30 min, optional but recommended)

1. Fix Claude's GitHub access, or push the branch yourself, and merge it to `main`.
2. In GitHub **Settings → Secrets and variables → Actions → Variables**, add
   `AWS_ACCOUNT_ID` and `ALERT_EMAIL`.
3. In **Settings → Environments**, create `prod-live`:
   * add yourself as a required reviewer;
   * allow only the `main` branch.
4. In **Settings → Branches**, protect `main` and require the CI check.

✅ A push to `main` shows a green **Deploy** run that redeploys the paper stack.
From now on, no AWS keys live in GitHub at all.

### Stage G. Fire drill (one evening, week 3)

Do these so you have seen every failure mode **before** real money is involved.
The commands are in DEPLOY.md §5.

1. **Kill switch.**
   * Set it: `uv run trading-app kill-switch-halt --env paper`.
   * On a rebalance morning, invoke `EXECUTE_REBALANCE` and confirm you get a
     `HALTED` email and no orders.
   * Reset it: `uv run trading-app kill-switch-reset --env paper`.
2. **Duplicate run.** On a rebalance morning, invoke `EXECUTE_REBALANCE` twice.
   In the Alpaca paper dashboard, each order ID (e.g. `haa-202611-SPY-buy-r1`)
   must appear once.
3. **Alerts.** Confirm the emails arrive, and are not in spam.

### Stage H. Paper soak (2–3 month-ends)

Leave it alone. After each rebalance:

* [ ] You received the Signal and Rebalance COMPLETED emails.
* [ ] The weights match `uv run trading-app backtest` run on data up to that month end.
* [ ] `trades.csv` has every fill, with `fx_status=OK`.
* [ ] No alarms fired.
* [ ] Notes saved to Google Drive, `Trading App Project/03_Paper_Soak_Logs/`.

Anything unexplained means **fix and restart the soak**, not "go live anyway".

### Stage I. Go live with a small amount (month 4+)

1. Confirm Alpaca opens **live** accounts for Australian residents, complete
   identity checks (KYC) and submit **Form W-8BEN** electronically. W-8BEN cuts
   US tax on dividends from 30% to 15%.
2. Decide how to fund it (Alpaca wire or CurrencyCloud; see your blueprint for
   the costs).
3. Store the live keys and set the kill switch to `OFF`, **without** creating
   `armed` yet (DEPLOY.md §7).
4. Deploy the live stack. In GitHub: **Actions → Deploy → Run workflow →
   target: live**, then approve it.
5. Fund **10–25%** of your intended capital.
6. The day before a month end, arm it:
   ```bash
   aws ssm put-parameter --region us-east-1 --name "/live/trading-app/config/armed" --type String --value "YES" --overwrite
   ```
7. Watch the first two live rebalances closely against the paper account. Scale
   up only when they match.

---

## 9. Productionisation checklist

"Production-ready" here means *trusted with your real money with no surprises*.
The code is complete and tested, but some things can only be proven with real
data, real accounts and real time.

### Must do before real money

| # | Item | Why | How |
|---|---|---|---|
| 1 | Get the code into GitHub | Claude's push was refused (no access). Nothing is backed up yet. | Reconnect GitHub at claude.ai/connect-github and install the Claude GitHub App on the repository, then ask Claude to push. Or push it yourself. |
| 2 | Backtest on real 20-year data | Only synthetic prices have been used so far | Stage B |
| 3 | Real golden fixture | The current one is constructed to pass | Stage B step 5 |
| 4 | First contact with the real Alpaca API | Every Alpaca call has only been tested against recorded responses | Stage C, then the first paper month |
| 5 | Lambda concurrency limit above 10 | Otherwise deploy fails | Stage D step 5 |
| 6 | SNS email confirmed | Otherwise you're flying blind | Stage E step 3 |
| 7 | Fire drill passed | Proves the kill switch and duplicate protection work in AWS | Stage G |
| 8 | 2–3 clean paper month-ends | Proves holidays, timing, fills, ledger | Stage H |
| 9 | Alpaca live eligibility for Australia + W-8BEN | Without the form, US withholding on dividends is 30% instead of 15% | Stage I |
| 10 | Accountant review of the ledger format | The Sydney-date FY rule, AUD conversion source, trader vs investor status | Send them a paper-month `trades.csv` and `income.csv` |
| 11 | Root account MFA, admin via Identity Center | Your AWS account controls your broker keys | Stage D |

### Should do (strongly recommended)

| Item | Why |
|---|---|
| Turn on CloudTrail (one trail is nearly free) | Audit trail of who changed the kill switch or keys |
| Put a calendar reminder on every month end + 1 day | Glance at the email; catch silent problems early |
| Rotate Alpaca keys yearly | Limits damage from a leaked key |
| Update `exchange-calendars` once a year (`uv lock --upgrade-package exchange-calendars`, redeploy) | New NYSE holidays are added in package updates |
| W-8BEN renewal reminder (3 years, before 31 Dec) | Keeps the 15% treaty rate |
| Yearly: download `ato-tax-ledger/FY*/` and IRS Form 1042-S from Alpaca | Tax return |
| Write down your "I will not override" rules | The strategy's worst enemy is the operator in a bad year |

---

## 10. Known limitations and recommended improvements

Honest list. None of these blocks a paper launch; the first group should be
done before or soon after going live.

**Worth building before or soon after live**

1. **"Resume this month" command.** Today, retrying a `HALTED` month means
   editing DynamoDB by hand (DEPLOY.md §8). A `trading-app resume-plan` command
   would be safer.
2. **FX backfill command.** Rows marked `FX_PENDING_BACKFILL` must be filled by
   hand. A command to re-fetch missing rates would remove that chore.
3. **Missed-signal alarm.** If the month-end signal fails with an error you get
   an email. But if the schedule itself silently stopped, you'd only notice when
   no Signal email arrives. A check on day 1 ("no plan for last month") would
   catch it.
4. **Per-trade regulatory fees.** Alpaca charges small SEC/FINRA fees
   separately. These appear in `income.csv` as `FEE` rows, but are not attached
   to the individual trade rows (`fees_usd` is 0). Your accountant may want them
   combined.

**Things to understand rather than fix**

* **No capital gains calculation.** The app records every trade and exchange
  rate; your accountant (or tax software) works out the gains. The backtester's
  tax model is an estimate for comparison only.
* **Order pricing uses IEX quotes.** Alpaca's free plan only gives real-time
  prices from IEX, a single exchange. If the IEX price looks unreliable, the app
  falls back to the last trade price. If fills regularly fail, the fix is
  Alpaca's paid SIP plan and `QUOTE_FEED=sip`.
* **A skipped month stays skipped.** By design. Gate failures don't
  auto-retry the next day.
* **Five-minute time limit.** Worst case (stale orders + slow sells + slow
  buys) is about 4½ minutes. If Lambda times out mid-run, the plan stays
  pending, the 10:30 check emails you, and duplicate protection makes a manual
  retry safe.
* **IBKR (Interactive Brokers) is a placeholder.** The Phase 2 migration notes
  are in `src/trading_app/broker/ibkr_stub.py`.

---

## 11. Running costs

| Item | Monthly |
|---|---|
| Lambda, EventBridge Scheduler, DynamoDB, SSM | US$0 (free tier) |
| S3, CloudWatch logs, SNS | a few cents |
| Two custom CloudWatch metrics | about US$0.60 |
| **Total AWS** | **about US$1** (US$5 budget alert as a ceiling) |
| Alpaca commissions | US$0 (small regulatory fees on sells) |
| Funding AUD → USD | depends on route; see blueprint (e.g. CurrencyCloud 1.5% capped at US$40) |

---

## 12. Code map, for when you or Claude change something

| You want to... | Look at |
|---|---|
| Understand the strategy maths | `src/trading_app/strategies/haa_balanced.py` (about 60 lines) |
| Change a safety limit (15%, 25%, 99.5%...) | `src/trading_app/config.py`, then the matching test |
| See every safety gate | `src/trading_app/risk/gates.py` |
| See how orders are placed | `src/trading_app/execution/rebalancer.py` |
| See what each scheduled job does | `src/trading_app/service.py` |
| Change the timetable | `SCHEDULES` in `infra/stacks/trading_stack.py` |
| Change the tax ledger columns | `src/trading_app/audit/s3_ledger.py` |
| See the infrastructure | `infra/stacks/` |

**Rules when changing code** (enforced by `CLAUDE.md`, CI and the Claude Code
hook):

* Run `uv run ruff check src tests infra`, `uv run mypy src infra` and
  `uv run pytest -q`. All must pass.
* Never change the strategy maths without a deliberate decision.
* Money is always `Decimal`.
* Every new safety behaviour gets a test first.

---

## 13. Glossary

| Term | Meaning |
|---|---|
| **ETF** | Exchange-traded fund: a basket of assets that trades like a share |
| **Momentum score** | Average of 1, 3, 6 and 12-month returns |
| **Canary** | TIP: its score decides offensive vs defensive mode |
| **Paper trading** | Simulated trading with fake money on Alpaca |
| **Limit order** | "Buy or sell at this price or better", unlike a market order, which takes any price |
| **Collar** | The ±0.3% limit around the current price |
| **Client order ID** | The app's own fixed name for each order, used to prevent duplicates |
| **Idempotent** | Running something twice has the same effect as running it once |
| **High-water mark (HWM)** | Your peak account value, adjusted for deposits and withdrawals |
| **Drawdown** | How far below the high-water mark you are, in percent |
| **Kill switch** | `OFF` allows trading; `HALT` (or missing) blocks it |
| **Armed** | The extra live-only "yes, really" flag |
| **SIP / IEX** | SIP = consolidated prices from all US exchanges; IEX = one exchange's prices (free real-time on Alpaca) |
| **Lambda** | AWS service that runs code on demand, billed per run |
| **EventBridge Scheduler** | AWS timetable that triggers the Lambda |
| **DynamoDB / S3 / SSM / SNS** | AWS database / file storage / settings and secrets store / email notifications |
| **CDK** | The tool that creates all AWS resources from code (`infra/`) |
| **OIDC** | Lets GitHub deploy to AWS without storing AWS keys |
| **W-8BEN** | US form that cuts US tax withheld on dividends from 30% to 15% for Australians |
| **FITO** | Foreign Income Tax Offset: claim back the US tax withheld against your Australian tax |
