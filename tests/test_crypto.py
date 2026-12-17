import httpx
import pytest
from fastapi.testclient import TestClient

from keel_finance import crypto, networth

RATES = {"data": {"currency": "USD", "rates": {"BTC": "0.00001", "ETH": "0.0005", "USDC": "1.0", "BAD": "x", "ZERO": "0"}}}


@pytest.fixture()
def coinbase(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=RATES)

    monkeypatch.setattr(crypto, "_transport", httpx.MockTransport(handler))
    return calls


def test_prices_are_inverted_rates_and_reveal_nothing(coinbase):
    prices = crypto.fetch_prices()
    assert prices["BTC"] == pytest.approx(100000) and prices["ETH"] == pytest.approx(2000) and prices["USDC"] == 1
    assert "BAD" not in prices and "ZERO" not in prices
    assert dict(coinbase[0].url.params) == {"currency": "USD"}  # the whole list; no coin names or amounts sent


def test_wallet_valuation_and_net_worth(conn, coinbase):
    w = crypto.add_wallet(conn, "Ledger")
    crypto.set_coin(conn, w, "btc", 0.5)
    crypto.set_coin(conn, w, " eth ", 3)
    [wallet] = crypto.wallets(conn)
    assert [(c["symbol"], c["value"]) for c in wallet["coins"]] == [("BTC", 50000), ("ETH", 6000)]
    assert wallet["value"] == 56000
    snap = networth.current(conn)
    assert snap.by_group == {"investments": 56000} and snap.lines[0].source == "prices"
    with pytest.raises(crypto.PriceError, match="doesn't list"):
        crypto.set_coin(conn, w, "NOPE", 1)
    crypto.set_coin(conn, w, "ETH", 0)
    assert crypto.wallets(conn)[0]["value"] == 50000
    assert not crypto.due(conn)  # just refreshed
    conn.execute("UPDATE app_state SET value = '2000-01-01 00:00:00' WHERE key = 'prices_refreshed_at'")
    assert crypto.due(conn)


def test_crypto_on_net_worth_page(conn, coinbase):
    from keel_finance.web import app

    with TestClient(app) as client:
        r = client.post("/crypto/wallets", data={"name": "Ledger", "symbol": "BTC", "quantity": "0.25"}, follow_redirects=True)
        assert "Added Ledger" in r.text and "$25,000" in r.text and "Refresh prices" in r.text
        wid = conn.execute("SELECT id FROM accounts WHERE name = 'Ledger'").fetchone()[0]
        r = client.post("/crypto/coin", data={"account_id": wid, "symbol": "DOGE", "quantity": "10"}, follow_redirects=True)
        assert "doesn" in r.text
        r = client.post("/crypto/coin", data={"account_id": wid, "symbol": "ETH", "quantity": "abc"}, follow_redirects=True)
        assert "Enter how many" in r.text
        assert "Prices updated" in client.post("/crypto/refresh", follow_redirects=True).text
        assert "BTC" in client.get("/accounts").text  # shows up as holdings
