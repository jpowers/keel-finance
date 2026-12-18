import pytest


@pytest.fixture(autouse=True)
def _private_data_dir(tmp_path, monkeypatch):
    """Every test gets its own database and inbox, so nothing touches ~/.keel-finance (session.key lives
    next to the database). Tests that need a connection use `conn` below."""
    monkeypatch.setenv("KEEL_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("KEEL_INBOX", str(tmp_path / "inbox"))
    monkeypatch.setenv("KEEL_DISABLE_BACKUP", "1")  # no background backups; test_backup.py calls it directly


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("KEEL_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("KEEL_INBOX", str(tmp_path / "inbox"))
    from keel_finance import db

    db.init()
    c = db.connect()
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _test_client_is_this_computer(monkeypatch):
    """Starlette's TestClient reports its address as 'testclient'; treat that like this computer.
    Tests for phone sign-in pass a network address explicitly."""
    from keel_finance import auth

    real = auth.is_local
    monkeypatch.setattr(auth, "is_local", lambda host: host == "testclient" or real(host))
    monkeypatch.setattr(auth, "LOCAL_NAMES", auth.LOCAL_NAMES | {"testserver"})  # TestClient's Host header
