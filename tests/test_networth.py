from datetime import date

from fastapi.testclient import TestClient

from keel_finance import networth


def acct(conn, name, type_, tax=None):
    return conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES (?, ?, ?)", (name, type_, tax)).lastrowid


def bal(conn, a, as_of, v, source="sync"):
    conn.execute("INSERT INTO balances(account_id, as_of, balance, source) VALUES (?, ?, ?, ?)", (a, as_of, v, source))


def test_current_groups_and_debt_signs(conn):
    chk = acct(conn, "Checking", "checking")
    card = acct(conn, "Card", "credit_card")
    card2 = acct(conn, "Card positive", "credit_card")
    k401 = acct(conn, "401k", "investment", "pre_tax")
    brk = acct(conn, "Brokerage", "investment", "taxable")
    home = acct(conn, "Home", "property")
    acct(conn, "No balance", "savings")
    bal(conn, chk, "2026-11-01", 5000)
    bal(conn, chk, "2026-11-20", 6000)
    bal(conn, card, "2026-11-20", -1200)
    bal(conn, card2, "2026-11-20", 300)  # some sources report owed amounts as positive
    bal(conn, k401, "2026-11-20", 250000)
    bal(conn, brk, "2026-11-20", 40000)
    networth.set_value(conn, home, 500000, date(2026, 6, 1))
    snap = networth.current(conn, today=date(2026, 11, 24))
    assert snap.by_group == {"cash": 6000, "cards": -1500, "retirement": 250000, "investments": 40000, "property": 500000}
    assert (snap.assets, snap.debts, snap.net) == (796000, -1500, 794500)
    assert [ln.name for ln in snap.missing] == ["No balance"]
    assert [ln.name for ln in snap.stale] == ["Home"]  # manual value older than 90 days

    conn.execute("UPDATE accounts SET in_net_worth = 0 WHERE id = ?", (home,))
    assert networth.current(conn).net == 294500


def test_history_carries_forward_and_backfills(conn):
    chk = acct(conn, "Checking", "checking")
    loan = acct(conn, "Mortgage", "loan")
    bal(conn, chk, "2026-11-01", 1000)
    bal(conn, chk, "2026-11-05", 1500)
    networth.set_value(conn, loan, 200000, date(2026, 11, 3))  # amount owed, entered positive
    pts = networth.history(conn, end=date(2026, 11, 6))
    assert [p["date"] for p in pts] == ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]
    assert [p["net"] for p in pts] == [-199000, -199000, -199000, -199000, -198500, -198500]  # mortgage backfilled
    assert networth.change(pts, 3) == 500
    assert networth.change(pts, 30) is None


def test_net_worth_page(conn):
    from keel_finance.web import app

    chk = acct(conn, "Checking", "checking")
    bal(conn, chk, "2026-10-01", 3000)
    bal(conn, chk, date.today().isoformat(), 4000)
    conn.commit()
    with TestClient(app) as client:
        r = client.get("/networth")
        assert r.status_code == 200 and "$4,000" in r.text and 'id="nw"' in r.text
        r = client.post("/networth/new", data={"name": "Home", "type": "property", "amount": "$450,000"}, follow_redirects=True)
        assert "Added Home" in r.text and "$454,000" in r.text
        home = conn.execute("SELECT id FROM accounts WHERE name = 'Home'").fetchone()[0]
        r = client.post("/networth/value", data={"account_id": home, "amount": "nope"}, follow_redirects=True)
        assert "Enter an amount" in r.text
        r = client.post("/networth/new", data={"name": "IRA", "type": "investment", "tax_treatment": "roth", "amount": "10000"},
                        follow_redirects=True)
        assert "Roth" in r.text and "Retirement" in r.text
        r = client.post(f"/accounts/{chk}", data={"name": "Checking", "type": "checking", "nw_form": "1"}, follow_redirects=True)
        assert r.status_code == 200
        assert "not counted" in client.get("/networth").text
        for path in ["/networth?range=3m", "/networth?range=all", "/networth?range=bogus", "/accounts"]:
            assert client.get(path).status_code == 200
