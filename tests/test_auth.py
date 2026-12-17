"""Phone access: other devices sign in with the passcode; this computer never has to."""

import pytest
from fastapi.testclient import TestClient

from keel_finance import auth

PHONE = ("192.168.1.20", 50123)


@pytest.fixture()
def app(conn, monkeypatch):
    monkeypatch.setenv("KEEL_DISABLE_SYNC", "1")
    monkeypatch.setattr(auth, "_failures", {})
    conn.commit()
    from keel_finance.web import app

    return app


def test_this_computer_never_asks(app, monkeypatch):
    monkeypatch.setenv(auth.PASSCODE_ENV, "correct-horse")
    with TestClient(app, client=("127.0.0.1", 5000)) as c:
        assert c.get("/accounts").status_code == 200


def test_phone_without_a_passcode_configured_is_refused(app, monkeypatch):
    monkeypatch.delenv(auth.PASSCODE_ENV, raising=False)
    with TestClient(app, client=PHONE) as c:
        r = c.get("/accounts", follow_redirects=False)
        assert r.status_code == 403 and "only available on the computer" in r.text
        assert c.post("/login", data={"passcode": ""}, follow_redirects=True).url.path == "/login"


def test_phone_signs_in(app, monkeypatch):
    monkeypatch.setenv(auth.PASSCODE_ENV, "correct-horse")
    with TestClient(app, client=PHONE) as c:
        r = c.get("/networth?range=1y", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=/networth%3Frange%3D1y"
        assert c.get("/static/style.css").status_code == 200  # the sign-in page's styles load
        assert c.get("/skip", headers={"HX-Request": "true"}).headers.get("HX-Redirect", "").startswith("/login")

        r = c.post("/login", data={"passcode": "wrong", "next": "/networth"}, follow_redirects=True)
        assert "Wrong passcode" in r.text and auth.COOKIE not in c.cookies
        r = c.post("/login", data={"passcode": "correct-horse", "next": "/networth?range=1y"}, follow_redirects=False)
        assert r.headers["location"] == "/networth?range=1y" and "httponly" in r.headers["set-cookie"].lower()
        assert c.get("/networth").status_code == 200
        assert c.post("/login", data={"passcode": "correct-horse", "next": "//evil.example"},
                      follow_redirects=False).headers["location"] == "/"

    # Changing the passcode signs every device out.
    monkeypatch.setenv(auth.PASSCODE_ENV, "battery-staple")
    with TestClient(app, client=PHONE, cookies=dict(c.cookies)) as c2:
        assert c2.get("/networth", follow_redirects=False).status_code == 303


def test_lockout_after_repeated_wrong_tries(app, monkeypatch):
    monkeypatch.setenv(auth.PASSCODE_ENV, "correct-horse")
    with TestClient(app, client=PHONE) as c:
        for _ in range(auth.MAX_FAILURES):
            c.post("/login", data={"passcode": "nope"})
        r = c.post("/login", data={"passcode": "correct-horse"}, follow_redirects=True)
        assert "Too many wrong tries" in r.text and r.url.path == "/login"


def test_short_passcode_is_rejected(monkeypatch):
    monkeypatch.setenv(auth.PASSCODE_ENV, "1234")
    assert "too short" in auth.passcode_problem()
    assert not auth.valid_session(auth.session_token())


def test_forged_cookie_rejected(app, monkeypatch):
    monkeypatch.setenv(auth.PASSCODE_ENV, "correct-horse")
    with TestClient(app, client=PHONE, cookies={auth.COOKIE: "0" * 64}) as c:
        assert c.get("/", follow_redirects=False).status_code == 303
