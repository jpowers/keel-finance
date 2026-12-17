from datetime import date, timedelta

from fastapi.testclient import TestClient

from keel_finance import savings

_n = 0


def _acct(conn, name, typ):
    return conn.execute("INSERT INTO accounts(name, type) VALUES (?, ?)", (name, typ)).lastrowid


def _txn(conn, acct, d, amount, desc, merchant, category):
    global _n
    _n += 1
    return conn.execute(
        "INSERT INTO transactions(account_id, date, amount, description, merchant, category, category_source, fingerprint) "
        "VALUES (?, ?, ?, ?, ?, ?, 'rule', ?)", (acct, d.isoformat(), amount, desc, merchant, category, f"fp{_n}")).lastrowid


def _goal(conn, name, account_id=None, created="2026-01-01"):
    return conn.execute("INSERT INTO savings_goals(name, account_id, created_at) VALUES (?, ?, ?)", (name, account_id, created)).lastrowid


def _hulu_history(conn, card, months=4):
    for i in range(months):
        _txn(conn, card, date(2026, 1 + i, 10), -17.99, "HULU", "Hulu", "Subscriptions")


def test_add_months_clamps():
    assert savings.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert savings.nth_charge(date(2026, 1, 31), "monthly", 2) == date(2026, 3, 31)


def test_cancel_rule_watching_then_confirmed_then_charged_again(conn):
    card = _acct(conn, "Card", "credit_card")
    _hulu_history(conn, card)                       # last charge Apr 10
    g = _goal(conn, "Fun")
    assert savings.add_cancel_rule(conn, g, "Hulu") is None
    assert savings.add_cancel_rule(conn, g, "Hulu")  # duplicate rejected

    _txn(conn, card, date(2026, 5, 12), -40, "GROCER", "Grocer", "Groceries")  # data through May 12: too early
    rs = savings.summaries(conn)[0].rules[0]
    assert rs.status == "watching" and rs.items == []

    _txn(conn, card, date(2026, 7, 20), -40, "GROCER", "Grocer", "Groceries")  # data through Jul 20
    rs = savings.summaries(conn)[0].rules[0]
    assert rs.status == "confirmed" and [i.date for i in rs.items] == [date(2026, 5, 10), date(2026, 6, 10), date(2026, 7, 10)]
    assert rs.total == 53.97

    _txn(conn, card, date(2026, 8, 10), -17.99, "HULU", "Hulu", "Subscriptions")
    _txn(conn, card, date(2026, 9, 30), -40, "GROCER", "Grocer", "Groceries")
    rs = savings.summaries(conn)[0].rules[0]
    assert rs.status == "charged_again" and rs.total == 53.97  # credits stop at the new charge


def test_spend_less_counts_only_complete_months_under_usual(conn):
    chk = _acct(conn, "Checking", "checking")
    for m, spent in [(1, 300), (2, 320), (3, 280), (4, 200), (5, 350), (6, 150)]:
        _txn(conn, chk, date(2026, m, 1), -1, "X", "X", "Groceries")          # keep months fully covered
        _txn(conn, chk, date(2026, m, 12), -spent, "DINNER", "Bistro", "Dining")
        _txn(conn, chk, date(2026, m, 28), -1, "X", "X", "Groceries")
    _txn(conn, chk, date(2026, 7, 5), -999, "DINNER", "Bistro", "Dining")    # July is partial: ignored
    g = _goal(conn, "Trip")
    assert savings.usual_spend(conn)["Dining"] == round((200 + 350 + 150) / 3, 2)
    assert savings.add_spend_less_rule(conn, g, "Dining", 300.0, "2026-04") is None
    rs = savings.summaries(conn)[0].rules[0]
    assert [(i.date, i.amount) for i in rs.items] == [(date(2026, 4, 30), 100.0), (date(2026, 6, 30), 150.0)]
    assert rs.status == "earning"


def test_auto_match_exact_transfer_into_goal_account(conn):
    chk, sav = _acct(conn, "Checking", "checking"), _acct(conn, "Savings", "savings")
    g = _goal(conn, "Emergency", account_id=sav)
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount, note) VALUES (?, '2026-03-01', 42.50, 'skip')", (g,))
    out_id = _txn(conn, chk, date(2026, 3, 5), -42.50, "ONLINE TRANSFER TO SAV 1234", "Online Transfer", "Transfer")
    in_id = _txn(conn, sav, date(2026, 3, 6), 42.50, "ONLINE TRANSFER FROM CHK", "Online Transfer", "Transfer")
    _txn(conn, chk, date(2026, 3, 9), -800, "CHASE CREDIT CRD AUTOPAY", "Chase", "Transfer")  # card payment: never a candidate
    assert {t["id"] for t in savings.candidates(conn)} == {out_id, in_id}

    assert savings.auto_match(conn) == 1
    s = savings.summaries(conn)[0]
    assert s.transferred == 42.50 and s.pending == 0
    assert savings.candidates(conn) == []  # the twin on the other side was dismissed


def test_auto_match_uses_amount_seen_at_transfer_time_and_splits(conn):
    chk = _acct(conn, "Checking", "checking")
    a, b = _goal(conn, "A"), _goal(conn, "B")
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount) VALUES (?, '2026-03-01', 30)", (a,))
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount) VALUES (?, '2026-03-02', 20)", (b,))
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount) VALUES (?, '2026-03-20', 5)", (a,))  # earned later
    _txn(conn, chk, date(2026, 3, 10), -50, "TRANSFER TO SAVINGS", "Transfer", "Transfer")  # = A 30 + B 20 at the time
    assert savings.auto_match(conn) == 1
    by_goal = {s.goal["name"]: s for s in savings.summaries(conn)}
    assert by_goal["A"].transferred == 30 and by_goal["B"].transferred == 20
    assert by_goal["A"].pending == 5


def test_manual_assign_split_unassign_and_mark_moved(conn):
    chk = _acct(conn, "Checking", "checking")
    a, b = _goal(conn, "A"), _goal(conn, "B")
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount) VALUES (?, '2026-03-01', 30)", (a,))
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount) VALUES (?, '2026-03-01', 10)", (b,))
    t = _txn(conn, chk, date(2026, 3, 10), -20, "TRANSFER TO SAVINGS", "Transfer", "Transfer")
    assert savings.auto_match(conn) == 0
    assert savings.assign(conn, t, "split") is None
    by_goal = {s.goal["name"]: s for s in savings.summaries(conn)}
    assert (by_goal["A"].transferred, by_goal["B"].transferred) == (15, 5)
    savings.unassign(conn, t)
    savings.mark_moved(conn, b, 10)
    by_goal = {s.goal["name"]: s for s in savings.summaries(conn)}
    assert by_goal["A"].transferred == 0 and by_goal["B"].pending == 0 and by_goal["B"].balance == 10


def test_savings_web_flow(conn):
    from keel_finance.web import app

    card, chk = _acct(conn, "Card", "credit_card"), _acct(conn, "Checking", "checking")
    _hulu_history(conn, card)
    _txn(conn, card, date(2026, 7, 20), -40, "GROCER", "Grocer", "Groceries")
    conn.commit()
    with TestClient(app) as client:
        assert "Create your first goal" in client.get("/savings").text
        client.post("/savings/goals", data={"name": "Vacation", "target": "2,000", "starting": "100"})
        gid = conn.execute("SELECT id FROM savings_goals").fetchone()[0]
        page = client.get("/savings?cancel=Hulu").text
        assert 'value="Hulu" selected' in page
        r = client.post("/savings/rules/cancel", data={"goal_id": gid, "merchant": "Hulu"}, follow_redirects=True)
        assert "Tracking Hulu" in r.text
        client.post("/savings/entries", data={"goal_id": gid, "amount": "6.50", "note": "Coffee"})
        page = client.get("/savings").text
        assert "Ready to move: $60.47" in page        # 3 skipped Hulu charges + coffee
        assert "Move the $60.47 you&#39;ve saved" in client.get("/").text
        assert client.get("/insights").status_code == 200

        tid = _txn(conn, chk, date.today(), -60.47, "ONLINE TRANSFER TO SAVINGS", "Online Transfer", "Transfer")
        conn.commit()
        client.post("/savings/match")
        page = client.get("/savings").text
        assert "matched automatically" in page and "Ready to move" not in page
        client.post(f"/savings/transfers/{tid}/unassign")
        client.post(f"/savings/transfers/{tid}/assign", data={"goal": str(gid)})
        rule_id = conn.execute("SELECT id FROM savings_rules").fetchone()[0]
        client.post(f"/savings/rules/{rule_id}/end")
        assert conn.execute("SELECT ended_at FROM savings_rules").fetchone()[0]
        client.post(f"/savings/goals/{gid}/delete")
        assert conn.execute("SELECT COUNT(*) FROM savings_rules").fetchone()[0] == 0
