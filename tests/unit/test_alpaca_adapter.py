"""Alpaca adapter against mocked HTTP (``responses``); no real network."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
import requests
import responses

from trading_app.broker.alpaca_adapter import AlpacaAdapter
from trading_app.broker.ibkr_stub import IbkrAdapter
from trading_app.domain.models import OrderStatus, Side
from trading_app.errors import BrokerError

PAPER = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2"
SECRET = "SUPERSECRETVALUE"

ORDER = {
    "id": "61e69015-8549-4bfd-b9c3-01e75843f47d",
    "client_order_id": "haa-202610-SPY-buy-r1",
    "created_at": "2026-11-02T14:45:00Z",
    "updated_at": "2026-11-02T14:45:01Z",
    "submitted_at": "2026-11-02T14:45:00Z",
    "filled_at": "2026-11-02T14:45:01Z",
    "expired_at": None,
    "canceled_at": None,
    "failed_at": None,
    "replaced_at": None,
    "replaced_by": None,
    "replaces": None,
    "asset_id": "b0b6dd9d-8b9b-48a9-ba46-b9d54906e415",
    "symbol": "SPY",
    "asset_class": "us_equity",
    "notional": None,
    "qty": "4.1234",
    "filled_qty": "4.1234",
    "filled_avg_price": "700.12",
    "order_class": "simple",
    "order_type": "limit",
    "type": "limit",
    "side": "buy",
    "time_in_force": "day",
    "limit_price": "702.11",
    "stop_price": None,
    "status": "filled",
    "extended_hours": False,
    "legs": None,
    "trail_percent": None,
    "trail_price": None,
    "hwm": None,
    "position_intent": "buy_to_open",
}


@pytest.fixture
def adapter() -> AlpacaAdapter:
    return AlpacaAdapter(api_key="PKTEST", secret_key=SECRET, paper=True)


def test_paper_base_url_and_repr_hide_secrets(adapter: AlpacaAdapter) -> None:
    assert adapter.is_paper
    assert adapter.base_url == "https://paper-api.alpaca.markets"
    assert SECRET not in repr(adapter)


def test_live_adapter_points_at_live_endpoint() -> None:
    live = AlpacaAdapter(api_key="AK", secret_key="x", paper=False)
    assert live.base_url == "https://api.alpaca.markets"
    assert not live.is_paper


@responses.activate
def test_get_order_by_client_id_404_means_absent(adapter: AlpacaAdapter) -> None:
    responses.get(
        f"{PAPER}/orders:by_client_order_id", status=404, json={"code": 40410000, "message": "not found"}
    )
    assert adapter.get_order_by_client_id("haa-202610-SPY-buy-r1") is None


@pytest.mark.parametrize("status", [401, 403, 422, 500, 503])
@responses.activate
def test_get_order_by_client_id_other_errors_raise(adapter: AlpacaAdapter, status: int) -> None:
    responses.get(f"{PAPER}/orders:by_client_order_id", status=status, json={"code": 1, "message": "nope"})
    with pytest.raises(BrokerError) as info:
        adapter.get_order_by_client_id("haa-202610-SPY-buy-r1")
    assert SECRET not in str(info.value)


@responses.activate
def test_get_order_by_client_id_timeout_raises(adapter: AlpacaAdapter) -> None:
    responses.get(f"{PAPER}/orders:by_client_order_id", body=requests.exceptions.ReadTimeout("slow"))
    with pytest.raises(BrokerError):
        adapter.get_order_by_client_id("x")


@responses.activate
def test_get_order_by_client_id_found(adapter: AlpacaAdapter) -> None:
    responses.get(f"{PAPER}/orders:by_client_order_id", json=ORDER)
    state = adapter.get_order_by_client_id("haa-202610-SPY-buy-r1")
    assert state is not None
    assert state.status is OrderStatus.FILLED
    assert state.filled_qty == Decimal("4.1234")
    assert state.filled_avg_price == Decimal("700.12")
    assert state.side is Side.BUY
    assert state.is_fully_filled


@responses.activate
def test_submit_limit_order_payload(adapter: AlpacaAdapter) -> None:
    responses.post(
        f"{PAPER}/orders", json={**ORDER, "status": "accepted", "filled_qty": "0", "filled_avg_price": None}
    )
    state = adapter.submit_limit_order(
        client_order_id="haa-202610-SPY-buy-r1",
        symbol="SPY",
        side=Side.BUY,
        qty=Decimal("4.1234"),
        limit_price=Decimal("702.11"),
    )
    body = json.loads(bytes(responses.calls[0].request.body or b"{}"))  # type: ignore[arg-type]
    assert body["type"] == "limit"
    assert body["time_in_force"] == "day"
    assert body["extended_hours"] is False
    assert body["client_order_id"] == "haa-202610-SPY-buy-r1"
    assert Decimal(str(body["qty"])) == Decimal("4.1234")
    assert Decimal(str(body["limit_price"])) == Decimal("702.11")
    assert state.status is OrderStatus.ACCEPTED
    assert not state.status.is_terminal


def test_submit_rejects_sub_cent_limit(adapter: AlpacaAdapter) -> None:
    with pytest.raises(BrokerError):
        adapter.submit_limit_order(
            client_order_id="x", symbol="SPY", side=Side.BUY, qty=Decimal(1), limit_price=Decimal("1.001")
        )


@responses.activate
def test_daily_bars_use_sip_and_all_adjustment(adapter: AlpacaAdapter) -> None:
    responses.get(
        f"{DATA}/stocks/bars",
        json={
            "bars": {
                "SPY": [
                    {
                        "t": "2026-10-29T04:00:00Z",
                        "o": 1,
                        "h": 1,
                        "l": 1,
                        "c": 699.5,
                        "v": 1,
                        "n": 1,
                        "vw": 1,
                    },
                    {
                        "t": "2026-10-30T04:00:00Z",
                        "o": 1,
                        "h": 1,
                        "l": 1,
                        "c": 701.25,
                        "v": 1,
                        "n": 1,
                        "vw": 1,
                    },
                ]
            },
            "next_page_token": None,
        },
    )
    bars = adapter.get_daily_bars(["SPY"], date(2026, 10, 1), date(2026, 10, 30))
    query = responses.calls[0].request.url or ""
    assert "feed=sip" in query
    assert "adjustment=all" in query
    assert bars["SPY"].dates == (date(2026, 10, 29), date(2026, 10, 30))
    assert bars["SPY"].close_on(date(2026, 10, 30)) == Decimal("701.25")


@responses.activate
def test_quote_falls_back_to_last_trade_on_thin_book(adapter: AlpacaAdapter) -> None:
    responses.get(
        f"{DATA}/stocks/quotes/latest",
        json={
            "quotes": {
                "DBC": {
                    "t": "2026-11-02T14:45:00Z",
                    "bp": 0,
                    "bs": 0,
                    "ap": 22.4,
                    "as": 1,
                    "ax": "V",
                    "bx": "V",
                    "c": [],
                    "z": "A",
                }
            }
        },
    )
    responses.get(
        f"{DATA}/stocks/trades/latest",
        json={
            "trades": {
                "DBC": {"t": "2026-11-02T14:44:00Z", "p": 22.31, "s": 10, "x": "V", "i": 1, "c": [], "z": "A"}
            }
        },
    )
    q = adapter.get_latest_quote("DBC")
    assert q.bid == q.ask == Decimal("22.31")
    assert "feed=iex" in (responses.calls[0].request.url or "")


@responses.activate
def test_activities_pagination(adapter: AlpacaAdapter) -> None:
    page1 = [
        {"id": f"a{i}", "activity_type": "DIV", "date": "2026-10-30", "net_amount": "1.00"}
        for i in range(100)
    ]
    page2 = [{"id": "z", "activity_type": "CSW", "date": "2026-10-31", "net_amount": "-50"}]
    responses.get(f"{PAPER}/account/activities", json=page1)
    responses.get(f"{PAPER}/account/activities", json=page2)
    acts = adapter.get_activities(date(2026, 10, 1))
    assert len(acts) == 101
    assert acts[-1].is_external_cash_flow
    assert "page_token=a99" in (responses.calls[1].request.url or "")


@responses.activate
def test_account_snapshot_uses_min_of_cash_and_buying_power(adapter: AlpacaAdapter) -> None:
    responses.get(
        f"{PAPER}/account",
        json={
            "id": "61e69015-8549-4bfd-b9c3-01e75843f47d",
            "account_number": "PA1",
            "status": "ACTIVE",
            "currency": "USD",
            "cash": "1000",
            "buying_power": "4000",
            "equity": "10000",
            "trading_blocked": False,
            "transfers_blocked": False,
            "account_blocked": False,
            "pattern_day_trader": False,
            "created_at": "2026-01-01T00:00:00Z",
            "shorting_enabled": False,
            "multiplier": "1",
        },
    )
    acct = adapter.get_account()
    assert acct.available_cash == Decimal("1000")


def test_ibkr_stub_is_interface_complete_but_unimplemented() -> None:
    stub = IbkrAdapter()
    with pytest.raises(NotImplementedError, match="Phase 2"):
        stub.get_account()
