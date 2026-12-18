"""Other websites must not be able to read or change your data through the browser."""

from fastapi.testclient import TestClient

EVIL = "https://evil.example"


def _client():
    from keel_finance.web import app

    return TestClient(app)


def _accounts(c):
    return c.get("/accounts").text


def test_dns_rebinding_gets_nothing():
    # A website points its own name at 127.0.0.1; the request comes from this computer but names that site.
    with _client() as c:
        r = c.get("/accounts", headers={"Host": "rebind.evil.example:8765"})
        assert r.status_code == 403 and "Checking" not in r.text
        for host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
            assert c.get("/", headers={"Host": host}).status_code == 200, host


def test_other_websites_cannot_change_data():
    with _client() as c:
        for headers in ({"Origin": EVIL}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
                        {"Origin": "null"}):
            r = c.post("/accounts/new", data={"name": "Planted", "type": "checking"}, headers=headers,
                       follow_redirects=False)
            assert r.status_code == 403, headers
        assert "Planted" not in _accounts(c)

        # The app's own pages, and scripts without a browser, still work.
        for headers in ({"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}, {"Origin": "http://testserver"}, {}):
            r = c.post("/accounts/new", data={"name": "Mine", "type": "checking"}, headers=headers,
                       follow_redirects=False)
            assert r.status_code == 303, headers


def test_pages_cannot_be_framed():
    with _client() as c:
        for r in (c.get("/"), c.get("/login"), c.get("/static/style.css")):
            assert r.headers["x-frame-options"] == "DENY"
            assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_sign_in_only_returns_to_this_site(monkeypatch):
    from keel_finance import auth

    monkeypatch.setenv(auth.PASSCODE_ENV, "correct horse")
    with _client() as c:
        for target in ("//evil.example/", "/\\evil.example/", "https://evil.example/"):
            r = c.post("/login", data={"passcode": "correct horse", "next": target}, follow_redirects=False)
            assert r.headers["location"] == "/", target
        r = c.post("/login", data={"passcode": "correct horse", "next": "/networth"}, follow_redirects=False)
        assert r.headers["location"] == "/networth"


def test_category_names_cannot_break_out_of_the_chart(conn):
    from pathlib import Path

    sample = Path(__file__).resolve().parent.parent / "sample_data" / "checking.csv"
    with _client() as c:
        c.post("/import", data={"account_id": "new", "new_name": "Checking", "new_type": "checking", "sign_mode": "auto"},
               files={"files": ("checking.csv", sample.read_bytes())})
        bad = "</script><script>alert(1)</script>"
        conn.execute("INSERT INTO categories(name, kind) VALUES (?, 'expense')", (bad,))
        conn.execute("UPDATE transactions SET category = ? WHERE amount < 0", (bad,))
        conn.commit()
        page = c.get("/").text
        assert bad not in page and "\\u003c/script\\u003e" in page
