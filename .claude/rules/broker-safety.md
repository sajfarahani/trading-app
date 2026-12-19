---
paths:
  - "src/trading_app/broker/**/*.py"
  - "src/trading_app/execution/**/*.py"
  - "src/trading_app/risk/**/*.py"
---
# Broker & Execution Safety Rules
- Never assume HTTP 200 or order status `new`/`accepted` means a fill; always poll until terminal status (`filled`, `canceled`, `rejected`, `expired`).
- Always query `get_order_by_client_id()` before submitting an order; treat ONLY HTTP 404 as order absence (abort on timeout, 401/403, or 5xx).
- All monetary quantities, share counts, and limit prices must use `decimal.Decimal` and round limit prices to whole cents (`$0.01`).
- Never submit a market order without a collar; use `LimitOrderRequest` with `TimeInForce.DAY` and `extended_hours=False`.
- Never log `APCA-API-KEY-ID` or `APCA-API-SECRET-KEY` values, headers, or raw exception objects that could echo secrets.
