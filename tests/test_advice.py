"""Next steps: rule-based suggestions for saving and retirement."""

import json
from datetime import date

from fastapi.testclient import TestClient

from keel_finance import advice, chat, retire

TODAY = date(2026, 12, 10)
_n = 0


def _txn(conn, acct, d, amount, desc, merchant, category):
    global _n
    _n += 1
    conn.execute("INSERT INTO transactions(account_id, date, amount, description, merchant, category, category_source, fingerprint) "
                 "VALUES (?, ?, ?, ?, ?, ?, 'rule', ?)", (acct, d, amount, desc, merchant, category, f"adv{_n}"))


def _household(conn, income=5000.0, rent=-3000.0, groceries=-1500.0, cash=2000.0):
    """Jan-Nov 2026: paycheck, rent and groceries each month in checking, plus one card."""
    chk = conn.execute("INSERT INTO accounts(name, type) VALUES ('Checking', 'checking')").lastrowid
    card = conn.execute("INSERT INTO accounts(name, type) VALUES ('Visa', 'credit_card')").lastrowid
    for m in range(1, 12):
        _txn(conn, chk, f"2026-{m:02d}-01", income, "PAYROLL", "Acme Payroll", "Income")
        _txn(conn, chk, f"2026-{m:02d}-02", rent, "RENT", "Landlord", "Housing")
        _txn(conn, card, f"2026-{m:02d}-15", groceries, "MARKET", "Market", "Groceries")
    _txn(conn, chk, "2026-11-30", -1, "TRANSFER", "Savings", "Transfer")  # data runs to month end
    conn.execute("INSERT INTO balances(account_id, as_of, balance) VALUES (?, '2026-11-30', ?)", (chk, cash))
    conn.execute("INSERT INTO balances(account_id, as_of, balance) VALUES (?, '2026-11-30', -800)", (card,))
    conn.commit()
    return chk, card


def _keys(conn):
    return [s.key for s in advice.generate(conn, TODAY)]


def test_no_data_no_suggestions(conn):
    assert advice.generate(conn, TODAY) == []


def test_low_savings_rate_thin_cushion_and_no_retirement_accounts(conn):
    _household(conn)  # keeps $500 of $5,000 (10%), $2,000 cash vs $4,500/mo spending
    steps = advice.generate(conn, TODAY)
    by_key = {s.key: s for s in steps}
    assert by_key["savings-rate"].title == "Save $250 more a month to reach 15%"
    assert by_key["savings-rate"].impact == 3000
    assert by_key["cash-cushion"].priority == 1  # under a month of spending
    assert "0.4 months" in by_key["cash-cushion"].detail
    assert "retire-accounts" in by_key and "retire-setup" in by_key
    assert steps[0].priority == 1


def test_card_interest_comes_first(conn):
    _, card = _household(conn, income=9000)
    _txn(conn, card, "2026-10-20", -48.0, "INTEREST CHARGE ON PURCHASES", "Interest Charge", "Fees & Interest")
    _txn(conn, card, "2026-11-20", -52.0, "INTEREST CHARGE ON PURCHASES", "Interest Charge", "Fees & Interest")
    conn.commit()
    first = advice.generate(conn, TODAY)[0]
    assert first.key == "card-interest" and "$100 in interest" in first.detail and "Visa" in first.detail


def test_spending_more_than_income(conn):
    _household(conn, income=4000)
    s = {s.key: s for s in advice.generate(conn, TODAY)}["savings-rate"]
    assert s.title == "You're spending $500 a month more than comes in" and s.priority == 1


def test_lots_of_cash_suggests_putting_it_to_work(conn):
    _household(conn, income=9000, cash=60000)
    s = {s.key: s for s in advice.generate(conn, TODAY)}["cash-excess"]
    assert "$33,000" in s.title  # $60k minus 6 months x $4,500


def test_retirement_contributions_and_plan_gap(conn):
    chk, _ = _household(conn, income=9000, cash=20000)
    ira = conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES ('IRA', 'investment', 'roth')").lastrowid
    conn.execute("INSERT INTO balances(account_id, as_of, balance) VALUES (?, '2026-11-30', 50000)", (ira,))
    conn.commit()
    assert "retire-contrib" in _keys(conn)
    _txn(conn, ira, "2026-04-01", 7000, "CONTRIBUTION", "Contribution", "Transfer")
    retire.save(conn, {"birth": "1975-06", "success_target": 90},
                {"retire_age": 60, "success": 0.62, "sustainable_spending": 70000, "planned_spending": 90000,
                 "by_retirement_age": [{"age": 60, "success": 0.62}, {"age": 64, "success": 0.88}, {"age": 65, "success": 0.91}]})
    conn.commit()
    s = {s.key: s for s in advice.generate(conn, TODAY)}
    assert "retire-contrib" not in s and "retire-setup" not in s
    gap = s["retire-gap"]
    assert "62%" in gap.detail and "retiring at 65 instead of 60" in gap.detail and "$70,000" in gap.detail
    assert gap.priority == 1  # under 75%
    assert "retire-catchup-2026" in s  # 51 years old


def test_stale_data_and_hiding(conn):
    _household(conn, income=9000, cash=20000)
    later = date(2027, 2, 1)
    keys = [s.key for s in advice.generate(conn, later)]
    assert "data-stale-2026-11" in keys
    advice.hide(conn, "data-stale-2026-11", "later", today=later)
    shown, hidden = advice.visible(conn, later)
    assert "data-stale-2026-11" not in [s.key for s in shown] and [s.key for s in hidden] == ["data-stale-2026-11"]
    assert "data-stale-2026-11" in [s.key for s in advice.visible(conn, date(2027, 3, 5))[0]]  # back after a month
    advice.unhide(conn, "data-stale-2026-11")
    assert advice.visible(conn, later)[1] == []


def test_pages_and_chat_context(conn):
    _household(conn)
    from keel_finance.web import app
    c = TestClient(app)
    home = c.get("/").text
    assert "Next steps" in home and "You kept" in home and "Not now" in home
    page = c.get("/next").text
    assert "Saving" in page and "Retirement" in page
    r = c.post("/next/hide", data={"key": "savings-rate", "how": "done"}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and r.text == ""
    assert "Hidden (1)" in c.get("/next").text
    data = chat.build_snapshot(conn)[1]["text"]
    assert "## Next steps the app is suggesting" in data and "cash cushion" in data
    assert json.dumps("savings-rate") not in data  # keys stay internal
