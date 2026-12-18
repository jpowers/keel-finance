from pathlib import Path

from fastapi.testclient import TestClient

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data"


def test_all_pages_render_with_sample_data(conn):
    from keel_finance.web import app

    with TestClient(app) as client:
        first = client.get("/").text  # empty state
        assert "first statement" in first and 'href="/accounts#sync"' in first
        for fname, typ in [("checking.csv", "checking"), ("credit_card.csv", "credit_card"),
                           ("rewards_card.qfx", "credit_card"), ("brokerage.csv", "investment")]:
            r = client.post("/import", data={"account_id": "new", "new_name": fname, "new_type": typ, "sign_mode": "auto"},
                            files={"files": (fname, (SAMPLE / fname).read_bytes())})
            assert r.status_code == 200 and "new transactions" in r.text, r.text[:500]
        for path in ["/", "/?months=3", "/transactions", "/transactions?category=__none__", "/transactions?q=netflix&page=1",
                     "/insights", "/accounts", "/rules", "/import", "/insights/ai/preview"]:
            r = client.get(path)
            assert r.status_code == 200, (path, r.text[:500])
        tid = conn.execute("SELECT id FROM transactions WHERE category IS NULL LIMIT 1").fetchone()[0]
        r = client.post(f"/transactions/{tid}/category", data={"category": "Gifts & Donations"})
        assert r.status_code == 200 and "selected>Gifts &amp; Donations" in r.text
        assert client.post("/rules", data={"pattern": "ZELLE TO", "category": "Gifts & Donations"}, follow_redirects=True).status_code == 200
        assert client.post("/categories/Dining/essential", follow_redirects=True).status_code == 200


def test_transaction_filters_accept_blank_fields_like_a_browser_sends(conn):
    from keel_finance.web import app

    acct = conn.execute("INSERT INTO accounts(name, type) VALUES ('Card', 'credit_card')").lastrowid
    for i, desc in enumerate(["NETFLIX.COM", "STARBUCKS 123", "NETFLIX.COM"]):
        conn.execute("INSERT INTO transactions(account_id, date, amount, description, merchant, category, fingerprint) "
                     "VALUES (?, ?, -10, ?, ?, NULL, ?)", (acct, f"2026-01-0{i + 1}", desc, desc.split(".")[0].title(), f"f{i}"))
    conn.commit()
    with TestClient(app) as client:
        # Exactly what the filter form submits with "All accounts / All categories / All months" selected.
        r = client.get("/transactions", params={"q": "netflix", "account": "", "category": "", "month": ""})
        assert r.status_code == 200 and "2 shown" in r.text
        r = client.get("/transactions", params={"q": "", "account": str(acct), "category": "__none__", "month": "2026-01", "page": ""})
        assert r.status_code == 200 and "3 shown" in r.text
        assert client.get("/transactions", params={"account": "abc", "page": "x"}).status_code == 200


def test_browser_libraries_are_served_locally(conn):
    from fastapi.testclient import TestClient
    from keel_finance.web import app

    c = TestClient(app)
    page = c.get("/").text
    assert "/static/vendor/htmx.min.js" in page and "cdn.jsdelivr.net" not in page
    for name in ("htmx.min.js", "chart.umd.min.js", "marked.min.js", "purify.min.js"):
        r = c.get(f"/static/vendor/{name}")
        assert r.status_code == 200 and len(r.content) > 10_000


def test_static_urls_change_when_files_change(conn):
    """Stylesheets and scripts carry a content hash, so browsers don't keep an old copy after an upgrade."""
    import re
    from fastapi.testclient import TestClient
    from keel_finance.web import app

    page = TestClient(app).get("/").text
    css = re.search(r'href="(/static/style\.css\?v=[0-9a-f]{10})"', page)
    assert css and re.search(r'src="/static/vendor/htmx\.min\.js\?v=[0-9a-f]{10}"', page)
    assert TestClient(app).get(css.group(1)).status_code == 200
