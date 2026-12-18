import sqlite3
import stat
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient


def _add_account(conn, name):
    conn.execute("INSERT INTO accounts(name, type) VALUES (?, 'checking')", (name,))
    conn.commit()


def test_backup_is_a_complete_private_copy(conn):
    from keel_finance import backup

    _add_account(conn, "Everyday")
    b = backup.create()
    assert b.path.parent == backup.folder() and backup.existing()[0].path == b.path
    copy = sqlite3.connect(b.path)
    assert copy.execute("SELECT name FROM accounts").fetchall() == [("Everyday",)]
    copy.close()
    assert not list(backup.folder().glob("*.partial"))
    if sys.platform != "win32":
        assert stat.S_IMODE(backup.folder().stat().st_mode) == 0o700
        assert stat.S_IMODE(b.path.stat().st_mode) == 0o600


def test_keeps_recent_and_one_per_month(conn):
    from keel_finance import backup

    start = datetime(2026, 1, 1, 9, 0, 0)
    for day in range(400):  # more than a year of daily backups
        backup.create(start + timedelta(days=day))
    kept = backup.existing()
    taken = [b.taken for b in kept]
    newest = start + timedelta(days=399)
    assert taken[:7] == [newest - timedelta(days=i) for i in range(7)]
    months = {t.strftime("%Y-%m") for t in taken}
    assert len(months) == backup.KEEP_MONTHS
    # Everything older than the newest 7 is the last backup of its month (2026-12-31, 2026-11-30, ...).
    assert all((t + timedelta(days=1)).month != t.month for t in taken[7:])
    assert len(kept) == 17  # 7 recent (Jan 29 to Feb 4, 2027) + month-ends from Mar through Dec 2026


def test_due_once_a_day(conn):
    from keel_finance import backup

    now = datetime(2026, 6, 1, 12, 0, 0)
    assert backup.due(now)
    backup.create(now)
    assert not backup.due(now + timedelta(hours=23))
    assert backup.due(now + timedelta(hours=24))


def test_backup_dir_setting(conn, tmp_path, monkeypatch):
    from keel_finance import backup

    monkeypatch.setenv("KEEL_BACKUP_DIR", str(tmp_path / "external"))
    assert backup.create().path.parent == tmp_path / "external"


def test_back_up_now_on_admin_page(conn):
    from keel_finance import backup
    from keel_finance.web import app

    with TestClient(app) as c:
        r = c.post("/admin/backup", follow_redirects=False)
        assert r.status_code == 303 and "Backed%20up" in r.headers["location"]
        page = c.get("/admin").text
        assert backup.existing()[0].path.name in page and "Back up now" in page


def test_unwritable_folder_says_so(conn, tmp_path, monkeypatch):
    from keel_finance import backup

    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    monkeypatch.setenv("KEEL_BACKUP_DIR", str(blocker))
    with pytest.raises(backup.BackupError, match="Couldn't write a backup"):
        backup.create()
