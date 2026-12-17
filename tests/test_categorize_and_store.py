from keel_finance import categorize, merchant, store
from keel_finance.importers import parse_file


def _acct(conn, name="Card", typ="credit_card"):
    return conn.execute("INSERT INTO accounts(name, type) VALUES (?, ?)", (name, typ)).lastrowid


def test_normalize_merchants():
    assert merchant.normalize("SQ *BLUE BOTTLE COFFEE 0423 SAN FRANCISCO CA") == "Blue Bottle Coffee"
    assert merchant.normalize("AMZN Mktp US*2K4LM1") == "Amazon"
    assert merchant.normalize("TRADER JOE'S #512") == "Trader Joe's"
    assert merchant.normalize("ZELLE TO ALEX REF #34000") == "Zelle to Alex"


def test_rules_match_whole_words(conn):
    cat = categorize.Categorizer.load(conn)
    assert cat.categorize("ONLINE PAYMENT RENT - OAKWOOD", "Rent", -2000)[0] == "Housing"
    assert cat.categorize("CURRENT ACCOUNT SOMETHING", "Current", -20)[0] != "Housing"
    assert cat.categorize("UBER EATS ORDER", "Uber Eats", -30)[0] == "Dining"   # longer pattern wins over UBER
    assert cat.categorize("ACME PAYROLL", "Acme", 3000)[0] == "Income"
    assert cat.categorize("PAYROLL CORRECTION", "Acme", -50)[0] != "Income"      # money out is never income


def test_import_dedup_and_learning(conn):
    a = _acct(conn)
    data = b"Date,Description,Amount\n01/02/2026,MYSTERY SHOP 1,-10.00\n01/02/2026,MYSTERY SHOP 1,-10.00\n01/09/2026,MYSTERY SHOP 1,-12.00\n"
    r1 = store.save_statement(conn, a, "a.csv", parse_file("a.csv", data, account_type="checking"))
    assert (r1.added, r1.skipped, r1.uncategorized) == (3, 0, 3)  # two identical same-day rows are both kept
    r2 = store.save_statement(conn, a, "a.csv", parse_file("a.csv", data, account_type="checking"))
    assert (r2.added, r2.skipped) == (0, 3)

    tid = conn.execute("SELECT id FROM transactions LIMIT 1").fetchone()[0]
    assert categorize.set_category(conn, tid, "Shopping") == 3
    srcs = sorted(r[0] for r in conn.execute("SELECT category_source FROM transactions"))
    assert srcs == ["learned", "learned", "manual"]

    # A later import of the same merchant uses the remembered category.
    more = b"Date,Description,Amount\n02/02/2026,MYSTERY SHOP 1,-15.00\n"
    r3 = store.save_statement(conn, a, "b.csv", parse_file("b.csv", more, account_type="checking"))
    assert r3.uncategorized == 0
    assert conn.execute("SELECT category FROM transactions WHERE date = '2026-02-02'").fetchone()[0] == "Shopping"


def test_manual_category_survives_recategorize(conn):
    a = _acct(conn)
    store.save_statement(conn, a, "a.csv", parse_file("a.csv", b"Date,Description,Amount\n01/02/2026,NETFLIX.COM,-15.49\n", account_type="checking"))
    tid = conn.execute("SELECT id FROM transactions").fetchone()[0]
    categorize.set_category(conn, tid, "Entertainment", apply_to_merchant=False)
    categorize.recategorize_all(conn)
    assert conn.execute("SELECT category FROM transactions").fetchone()[0] == "Entertainment"
