"""Bank sync against a fake SimpleFIN Bridge."""

import base64
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from keel_finance import store, sync
from keel_finance.importers.base import ParsedStatement, ParsedTxn

ACCESS = "https://user:s3cret@bridge.example/simplefin"
CLAIM = "https://bridge.example/simplefin/claim/abc123"
TOKEN = base64.b64encode(CLAIM.encode()).decode()


def ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc).timestamp())


class FakeBridge:
    def __init__(self):
        self.claimed = False
        self.requests: list[httpx.Request] = []
        self.status = 200
        today = date.today()
        self.card_txns = [
            {"id": "c1", "posted": ts(today - timedelta(days=20)), "amount": "-15.99", "description": "NETFLIX.COM"},
            {"id": "c2", "posted": ts(today - timedelta(days=5)), "amount": "-42.10", "description": "WHOLEFDS MKT #123"},
            {"id": "c3", "posted": 0, "transacted_at": ts(today - timedelta(days=1)), "amount": "-18.00",
             "description": "STARBUCKS", "pending": True},
        ]
        self.errlist = []

    def payload(self):
        today = date.today()
        return {
            "errlist": self.errlist,
            "connections": [{"conn_id": "CON1", "name": "Chase", "org_id": "chase", "sfin_url": "https://x"}],
            "accounts": [
                {"id": "A1", "conn_id": "CON1", "name": "Prime Visa", "currency": "USD", "balance": "-512.33",
                 "balance-date": ts(today), "transactions": self.card_txns},
                {"id": "A2", "conn_id": "CON1", "name": "Total Checking", "currency": "USD", "balance": "2400.00",
                 "balance-date": ts(today), "transactions": [
                     {"id": "k1", "posted": ts(today - timedelta(days=3)), "amount": "3200.00", "description": "ACME PAYROLL"}]},
            ],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST" and str(request.url) == CLAIM:
            if self.claimed:
                return httpx.Response(403)
            self.claimed = True
            return httpx.Response(200, text=ACCESS)
        if request.method == "GET" and request.url.path == "/simplefin/accounts":
            if request.headers.get("authorization") != "Basic " + base64.b64encode(b"user:s3cret").decode():
                return httpx.Response(403)
            if self.status != 200:
                return httpx.Response(self.status)
            return httpx.Response(200, json=self.payload())
        return httpx.Response(404)


@pytest.fixture()
def bridge(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(sync, "_transport", httpx.MockTransport(fake))
    return fake


def add_account(conn, name, type_):
    return conn.execute("INSERT INTO accounts(name, type) VALUES (?, ?)", (name, type_)).lastrowid


def test_connect_link_and_resync(conn, bridge):
    res = sync.connect(conn, TOKEN)
    assert res.added == 0 and res.unlinked == 2  # nothing imports until linked
    get = bridge.requests[-1]
    assert get.url.params["pending"] == "1" and get.url.params["version"] == "2"
    assert "s3cret" not in str(get.url)  # credentials go in the auth header, not the URL

    card = add_account(conn, "Rewards Card", "credit_card")
    res = sync.link(conn, "CON1:A1", card)
    assert res.added == 3 and len(bridge.requests) == 2  # imported from the cached response, no new request
    # A second bank account can't go into the same app account (it would mix balances and transactions).
    with pytest.raises(sync.SyncError, match="already linked"):
        sync.link(conn, "CON1:A2", card)
    assert sync.link(conn, "CON1:A1", card).added == 0  # re-linking the same pair is fine
    rows = conn.execute("SELECT merchant, amount, pending, origin, category FROM transactions ORDER BY date").fetchall()
    assert [(r["amount"], r["pending"], r["origin"]) for r in rows] == [(-15.99, 0, "sync"), (-42.10, 0, "sync"), (-18.0, 1, "sync")]
    assert rows[0]["category"] == "Subscriptions"
    assert conn.execute("SELECT balance FROM balances WHERE account_id = ?", (card,)).fetchone()[0] == -512.33

    # Next sync: the pending coffee posts with a tip under the same id, and a new charge arrives.
    bridge.card_txns[2].update(pending=False, posted=ts(date.today()), amount="-21.00")
    bridge.card_txns.append({"id": "c4", "posted": ts(date.today()), "amount": "-9.99", "description": "SPOTIFY"})
    res = sync.run(conn)
    assert (res.added, res.updated) == (1, 1)
    coffee = conn.execute("SELECT amount, pending FROM transactions WHERE merchant LIKE 'Starbucks%'").fetchone()
    assert (coffee["amount"], coffee["pending"]) == (-21.0, 0)

    # Re-running with nothing new changes nothing and leaves no empty import rows behind.
    imports_before = conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0]
    res = sync.run(conn)
    assert (res.added, res.updated, res.removed) == (0, 0, 0)
    assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == imports_before


def test_pending_replaced_by_posted_with_new_id(conn, bridge):
    sync.connect(conn, TOKEN)
    sync.link(conn, "CON1:A1", add_account(conn, "Card", "credit_card"))
    bridge.card_txns[2] = {"id": "c3-posted", "posted": ts(date.today()), "amount": "-18.00", "description": "STARBUCKS"}
    res = sync.run(conn)
    assert (res.added, res.removed) == (1, 1)
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE amount = -18.0").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE pending = 1").fetchone()[0] == 0


def test_sync_matches_statement_rows_instead_of_duplicating(conn, bridge):
    card = add_account(conn, "Card", "credit_card")
    today = date.today()
    # A statement file already has the Netflix charge (dated a day off, different text) and a second $15.99 charge.
    stmt = ParsedStatement(kind="csv", transactions=[
        ParsedTxn(today - timedelta(days=21), -15.99, "Netflix.com Los Gatos CA"),
        ParsedTxn(today - timedelta(days=19), -15.99, "HULU 877-8244858 CA"),
    ])
    store.save_statement(conn, card, "stmt.csv", stmt)
    sync.connect(conn, TOKEN)
    res = sync.link(conn, "CON1:A1", card)
    assert res.matched == 1 and res.added == 2  # Netflix matched (same merchant preferred over Hulu)
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE amount = -15.99").fetchone()[0] == 2

    # Syncing again, and re-importing the statement, still doesn't duplicate.
    assert sync.run(conn).added == 0
    again = store.save_statement(conn, card, "stmt.csv", stmt)
    assert again.added == 0
    # A later statement file covering synced days matches the synced rows.
    later = ParsedStatement(kind="csv", transactions=[ParsedTxn(today - timedelta(days=5), -42.10, "WHOLE FOODS MARKET")])
    r = store.save_statement(conn, card, "later.csv", later)
    assert (r.added, r.matched) == (0, 1)


def test_used_token_and_revoked_access(conn, bridge):
    sync.connect(conn, TOKEN)
    with pytest.raises(sync.SyncError, match="already used"):
        sync.connect(conn, TOKEN)
    with pytest.raises(sync.SyncError, match="setup token"):
        sync.connect(conn, "not a token!!")
    bridge.status = 403
    with pytest.raises(sync.SyncError, match="revoked"):
        sync.run(conn)
    assert "revoked" in sync.status(conn)["last_error"]


def test_due_and_daily_limit(conn, bridge):
    assert not sync.due(conn)
    sync.connect(conn, TOKEN)
    assert not sync.due(conn)  # just ran
    conn.execute("UPDATE sync_runs SET at = datetime('now', '-5 hours')")
    assert sync.due(conn)
    conn.executemany("INSERT INTO sync_runs(trigger, ok) VALUES ('manual', 1)", [()] * sync.DAILY_REQUEST_LIMIT)
    with pytest.raises(sync.SyncError, match="maximum"):
        sync.run(conn)


def test_guess_type():
    assert sync.guess_type("Prime Visa") == "credit_card"
    assert sync.guess_type("Total Checking") == "checking"
    assert sync.guess_type("Way2Save Savings") == "savings"
    assert sync.guess_type("Individual Brokerage") == "investment"


def test_accounts_page_sync_flow(conn, bridge, monkeypatch):
    monkeypatch.setenv("KEEL_DISABLE_SYNC", "1")
    from keel_finance.web import app

    with TestClient(app) as client:
        assert "Paste setup token" in client.get("/accounts").text
        r = client.post("/sync/connect", data={"token": TOKEN}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith("#sync") and "found%202" in r.headers["location"]
        page = client.get("/accounts").text
        assert "Prime Visa" in page and "Sync now" in page and "s3cret" not in page
        r = client.post("/sync/link", data={"remote_key": "CON1:A1", "account": "new", "new_name": "Rewards Card",
                                            "new_type": "credit_card"}, follow_redirects=True)
        assert "Imported 3 transactions" in r.text and "bank sync" in r.text
        r = client.post("/sync/link", data={"remote_key": "CON1:A2", "account": "ignore"}, follow_redirects=True)
        assert "won" in r.text
        assert "pending" in client.get("/transactions").text
        r = client.post("/sync/run", follow_redirects=True)
        assert "Synced: 0 new transactions" in r.text
        r = client.post("/sync/disconnect", follow_redirects=True)
        assert "Paste setup token" in r.text
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 3


def test_reconnected_bank_keeps_links_without_duplicates(conn, bridge):
    """Re-linking a bank in SimpleFIN gives it a new connection and new account and transaction ids."""
    sync.connect(conn, TOKEN)
    card = add_account(conn, "Card", "credit_card")
    sync.link(conn, "CON1:A1", card)
    sync.unlink(conn, "CON1:A2", ignore=True)
    before = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    original = bridge.payload

    def reconnected():
        p = original()
        p["connections"] = [{"conn_id": "CON2", "name": "Chase", "org_id": "chase", "sfin_url": "https://x"}]
        for a in p["accounts"]:
            a["conn_id"], a["id"] = "CON2", a["id"] + "-new"
            for t in a["transactions"]:
                t["id"] += "-new"
        return p

    bridge.payload = reconnected
    res = sync.run(conn)
    rows = {r["remote_key"]: r for r in conn.execute("SELECT * FROM sync_accounts")}
    assert set(rows) == {"CON2:A1-new", "CON2:A2-new"}  # the old connection's entries are gone
    assert rows["CON2:A1-new"]["account_id"] == card and rows["CON2:A2-new"]["ignored"] == 1
    assert (res.matched, res.added, res.removed, res.unlinked) == (2, 1, 1, 0)
    # Posted charges pair with the rows already there; the pending coffee's copy is swapped for the new feed's.
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == before


def test_relink_by_hand_after_reconnect(conn, bridge):
    """If names changed so links can't carry over, linking the new entry to the same account doesn't duplicate."""
    sync.connect(conn, TOKEN)
    card = add_account(conn, "Card", "credit_card")
    sync.link(conn, "CON1:A1", card)
    before = conn.execute("SELECT COUNT(*) FROM transactions WHERE pending = 0").fetchone()[0]
    original = bridge.payload

    def reconnected():
        p = original()
        p["connections"] = [{"conn_id": "CON2", "name": "Chase", "org_id": "chase", "sfin_url": "https://x"}]
        for a in p["accounts"]:
            a["conn_id"], a["id"], a["name"] = "CON2", a["id"] + "-new", a["name"] + " (0000)"
            for t in a["transactions"]:
                t["id"] += "-new"
        return p

    bridge.payload = reconnected
    sync.run(conn)
    res = sync.link(conn, "CON2:A1-new", card)  # no "already linked" error from the dead entry
    assert res.matched == 2 and res.added == 1  # the two posted charges pair up; the pending one is re-added
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE pending = 0").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM sync_accounts WHERE account_id = ?", (card,)).fetchone()[0] == 1
