"""Activity inside investment accounts never counts as spending or income."""

from datetime import date

from fastapi.testclient import TestClient

from keel_finance import analytics, categorize, insights, store
from keel_finance.importers.base import ParsedStatement, ParsedTxn


def test_brokerage_activity_is_not_spending_or_income(conn):
    chk = conn.execute("INSERT INTO accounts(name, type) VALUES ('Checking', 'checking')").lastrowid
    brk = conn.execute("INSERT INTO accounts(name, type) VALUES ('Brokerage', 'investment')").lastrowid
    d = date(2026, 10, 10)
    store.save_statement(conn, chk, "chk.csv", ParsedStatement("csv", [
        ParsedTxn(d, -80.0, "WHOLEFDS MKT #10"),
        ParsedTxn(d, 4000.0, "ACME CORP PAYROLL"),
        ParsedTxn(d, -1000.0, "ONLINE TRANSFER TO FIDELITY BROKERAGE"),
    ]))
    store.save_statement(conn, brk, "brk.csv", ParsedStatement("csv", [
        ParsedTxn(d, 1000.0, "ELECTRONIC FUNDS TRANSFER RECEIVED"),
        ParsedTxn(d, 1000.0, "DEPOSIT"),
        ParsedTxn(d, -5000.0, "YOU BOUGHT VANGUARD TOTAL STOCK MKT ETF"),
        ParsedTxn(d, 2500.0, "YOU SOLD APPLE INC"),
        ParsedTxn(d, 42.17, "DIVIDEND RECEIVED VTI"),
        ParsedTxn(d, 3.10, "INTEREST EARNED SPAXX"),
        ParsedTxn(d, 0.01, "BANK INT XXXXXX-XX0000 TD BANK NA"),
        ParsedTxn(d, 12.00, "REINVESTMENT DIVIDEND VTI"),
        ParsedTxn(d, -4.95, "ADVISORY FEE"),
        ParsedTxn(d, -300.0, "YOU BOUGHT SCHWAB US DIVIDEND EQUITY ETF"),
        ParsedTxn(d, -500.0, "MONEYLINK TRANSFER TO BANK"),
    ]))
    cats = {r["description"]: r["category"] for r in conn.execute(
        "SELECT description, category FROM transactions WHERE account_id = ?", (brk,))}
    assert cats["ELECTRONIC FUNDS TRANSFER RECEIVED"] == "Transfer"
    assert cats["DEPOSIT"] == "Transfer"  # not Income
    assert cats["YOU BOUGHT VANGUARD TOTAL STOCK MKT ETF"] == "Investment activity"
    assert cats["YOU SOLD APPLE INC"] == "Investment activity"
    assert cats["DIVIDEND RECEIVED VTI"] == "Dividends & Interest"
    assert cats["INTEREST EARNED SPAXX"] == "Dividends & Interest"
    assert cats["REINVESTMENT DIVIDEND VTI"] == "Investment activity"
    assert cats["ADVISORY FEE"] == "Investment activity"
    assert cats["YOU BOUGHT SCHWAB US DIVIDEND EQUITY ETF"] == "Investment activity"  # not Transfer, not a dividend
    assert cats["MONEYLINK TRANSFER TO BANK"] == "Transfer"

    month = analytics.monthly_totals(conn, ["2026-10"])[0]
    assert month["spending"] == 80.0 and month["income"] == 4000.0
    assert all(r["category"] != "Investment activity" for r in analytics.by_category(conn, "2026-10-01", "2026-10-31"))
    assert cats["BANK INT XXXXXX-XX0000 TD BANK NA"] == "Dividends & Interest"
    assert analytics.investment_returns(conn, "2026-01-01") == {brk: 45.28}
    found, _ = insights.generate(conn)
    assert not any("uncategorized" in i.title.lower() for i in found)


def test_changing_account_type_recategorizes(conn):
    from keel_finance.web import app

    acct = conn.execute("INSERT INTO accounts(name, type) VALUES ('Schwab', 'checking')").lastrowid
    store.save_statement(conn, acct, "s.csv", ParsedStatement("csv", [
        ParsedTxn(date(2026, 10, 1), -2000.0, "BOUGHT SWPPX"),
        ParsedTxn(date(2026, 10, 2), 25.0, "QUALIFIED DIVIDEND SWPPX"),
    ]))
    conn.commit()
    assert analytics.monthly_totals(conn, ["2026-10"])[0]["spending"] == 2000.0
    with TestClient(app) as client:
        r = client.post(f"/accounts/{acct}", data={"name": "Schwab", "type": "investment"}, follow_redirects=True)
        assert "re-categorized 2" in r.text and "Dividends &amp; interest, last 12 months" in r.text
    assert analytics.monthly_totals(conn, ["2026-10"])[0]["spending"] == 0
    # Manual choices survive.
    tid = conn.execute("SELECT id FROM transactions WHERE amount = 25").fetchone()[0]
    categorize.set_category(conn, tid, "Income", apply_to_merchant=False)
    categorize.recategorize_all(conn, account_id=acct)
    assert conn.execute("SELECT category FROM transactions WHERE id = ?", (tid,)).fetchone()[0] == "Income"
