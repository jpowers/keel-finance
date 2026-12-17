from datetime import date, timedelta

from keel_finance import analytics, insights


def _add(conn, acct, d, amount, desc, merchant, category):
    conn.execute(
        "INSERT INTO transactions(account_id, date, amount, description, merchant, category, category_source, fingerprint) "
        "VALUES (?, ?, ?, ?, ?, ?, 'rule', ?)",
        (acct, d.isoformat(), amount, desc, merchant, category, f"{d}{amount}{desc}{merchant}"),
    )


def _month(i):
    return date(2026, 1 + i, 1)


def test_recurring_price_increase_and_fees(conn):
    a = conn.execute("INSERT INTO accounts(name, type) VALUES ('Card', 'credit_card')").lastrowid
    for i in range(8):
        d = _month(i) + timedelta(days=9)
        _add(conn, a, d, -(15.49 if i < 5 else 17.99), "NETFLIX", "Netflix", "Subscriptions")
        _add(conn, a, d, -2000, "RENT", "Landlord", "Housing")
        _add(conn, a, d + timedelta(days=3), 5000, "PAYROLL", "Acme", "Income")
        _add(conn, a, d + timedelta(days=5), -1500, "PAYMENT THANK YOU", "Payment", "Transfer")
    _add(conn, a, date(2026, 6, 20), -39.00, "LATE FEE", "Late Fee", "Fees & Interest")
    found, recurring = insights.generate(conn)
    nf = next(r for r in recurring if r.merchant == "Netflix")
    assert nf.cadence == "monthly" and nf.price_change == 2.5 and nf.typical_amount == 17.99
    kinds = {i.kind for i in found}
    assert {"subscriptions", "price_increase", "fees"} <= kinds
    # Card payments (Transfer) are not counted as spending.
    totals = analytics.monthly_totals(conn, ["2026-03"])
    assert totals[0]["spending"] == 2015.49 and totals[0]["income"] == 5000


def test_irregular_merchant_not_recurring(conn):
    a = conn.execute("INSERT INTO accounts(name, type) VALUES ('Card', 'credit_card')").lastrowid
    d = date(2026, 1, 1)
    amounts = [22, 48, 31, 55, 19, 40, 27, 60, 35, 44, 23, 51]
    for i, amt in enumerate(amounts):
        _add(conn, a, d + timedelta(days=i * 9 + (i % 3)), -amt, "DOORDASH", "DoorDash", "Dining")
    _, recurring = insights.generate(conn)
    assert not any(r.merchant == "DoorDash" for r in recurring)
