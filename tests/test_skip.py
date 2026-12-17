"""'Didn't buy it': log money you decided not to spend, and invest it."""

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from keel_finance import savings, store
from keel_finance.importers.base import ParsedStatement, ParsedTxn


def setup_accounts(conn):
    card = conn.execute("INSERT INTO accounts(name, type) VALUES ('Card', 'credit_card')").lastrowid
    broker = conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES ('Brokerage', 'investment', 'taxable')").lastrowid
    conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES ('Roth', 'investment', 'roth')")
    bigger = conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES ('Spouse brokerage', 'investment', 'taxable')").lastrowid
    conn.execute("INSERT INTO balances(account_id, as_of, balance, source) VALUES (?, date('now'), 900000, 'sync')", (bigger,))
    conn.execute("INSERT INTO balances(account_id, as_of, balance, source) VALUES (?, date('now'), 50000, 'sync')", (broker,))
    today = date.today()
    coffees = [ParsedTxn(today - timedelta(days=i * 3 + 1), -amt, "STARBUCKS STORE 123")
               for i, amt in enumerate([14.5, 15.75, 16.0, 15.25, 17.0])]
    store.save_statement(conn, card, "card.csv", ParsedStatement(kind="csv", transactions=coffees + [
        ParsedTxn(today - timedelta(days=2), -1800.0, "COMCAST")]))
    # You deposit into this one regularly, so skips go there rather than the bigger account.
    store.save_statement(conn, broker, "broker.csv", ParsedStatement(kind="csv", transactions=[
        ParsedTxn(today - timedelta(days=40), 500.0, "ACH deposit from checking")]))
    return card, broker


def test_log_skip_creates_goal_pointing_at_brokerage(conn):
    _, broker = setup_accounts(conn)
    assert savings.skip_goal(conn) is None and savings.skip_summary(conn)["count"] == 0
    savings.log_skip(conn, 15, "Coffee")
    savings.log_skip(conn, 40, "Lunch out", date.today() - timedelta(days=1))
    goal = savings.skip_goal(conn)
    assert goal["account_id"] == broker  # the taxable brokerage, not the Roth
    s = savings.skip_summary(conn)
    assert (s["total"], s["ready"], s["count"], s["account"]) == (55, 55, 2, "Brokerage")
    assert s["future"] > 55  # grows until the retirement age in the plan
    with pytest.raises(ValueError):
        savings.log_skip(conn, 0, "Nothing")
    with pytest.raises(ValueError):
        savings.log_skip(conn, 5, "Tomorrow's coffee", date.today() + timedelta(days=1))


def test_presets_come_from_your_habits(conn):
    setup_accounts(conn)
    presets = savings.skip_presets(conn)
    coffee = next(p for p in presets if p["note"] == "Coffee")
    assert coffee["amount"] == 16  # typical price, rounded
    assert all(p["note"] != "Utilities" for p in presets)  # essentials aren't offered
    savings.log_skip(conn, 120, "Concert tickets")
    assert savings.skip_presets(conn)[0] == {"note": "Concert tickets", "amount": 120, "hint": "logged before"}


def test_deposit_into_brokerage_is_matched(conn):
    _, broker = setup_accounts(conn)
    savings.log_skip(conn, 15, "Coffee")
    savings.log_skip(conn, 47, "Lunch out")
    store.save_statement(conn, broker, "sync", ParsedStatement(kind="csv", transactions=[
        ParsedTxn(date.today(), 62.0, "ACH deposit of $62 into Robinhood account")]))
    savings.auto_match(conn)
    s = savings.skip_summary(conn)
    assert (s["ready"], s["invested"]) == (0, 62)


def test_skip_card_flow(conn, monkeypatch):
    monkeypatch.setenv("KEEL_DISABLE_SYNC", "1")
    setup_accounts(conn)
    conn.commit()
    from keel_finance.web import app

    with TestClient(app) as client:
        page = client.get("/").text
        assert "Didn't buy it?" in page and "Coffee <b>$16</b>" in page
        r = client.post("/skip", data={"amount": "16", "note": "Coffee", "next": "/"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/?msg=") and r.headers["location"].endswith("#skip")
        r = client.post("/skip", data={"amount": "$85", "note": "Jacket", "when": date.today().isoformat(), "next": "/savings"},
                        follow_redirects=True)
        assert "$101.00 ready to invest" in r.text and "Invest what I skip" in r.text
        assert "Enter an amount" in client.post("/skip", data={"amount": "abc", "next": "/"}).text
        # Never redirects off the app.
        assert client.post("/skip", data={"amount": "5", "next": "//evil.example"},
                           follow_redirects=False).headers["location"].startswith("/savings")
        entry = conn.execute("SELECT id FROM savings_entries WHERE note = 'Jacket'").fetchone()[0]
        r = client.post(f"/savings/entries/{entry}/delete", data={"next": "/#skip"}, follow_redirects=True)
        assert "Removed" in r.text and savings.skip_summary(conn)["total"] == 21
