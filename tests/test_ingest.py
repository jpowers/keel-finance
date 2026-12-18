from pathlib import Path

from fastapi.testclient import TestClient

from keel_finance import config, ingest

SAMPLE = Path(__file__).resolve().parent.parent / "sample_data"
CSV = b"Date,Description,Amount\n01/02/2026,NETFLIX.COM,-15.49\n01/03/2026,ACME PAYROLL,2000.00\n"


def _acct(conn, name, typ="checking"):
    conn.execute("INSERT INTO accounts(name, type) VALUES (?, ?)", (name, typ))
    conn.commit()


def test_folders_created_per_account(conn):
    _acct(conn, "Chase: Sapphire/Reserve")
    root = ingest.ensure_folders(conn)
    assert root == config.inbox_dir()
    assert (root / "Chase- Sapphire-Reserve").is_dir()  # unsafe path characters replaced


def test_scan_imports_account_folder_and_archives(conn):
    _acct(conn, "Checking")
    root = ingest.ensure_folders(conn)
    (root / "Checking" / "jan.csv").write_bytes(CSV)
    (root / "Checking" / ".DS_Store").write_bytes(b"junk")
    (root / "Checking" / "broken.csv").write_bytes(b"nothing,useful\n1,2\n")

    results = {r.file: r for r in ingest.scan(conn)}
    assert set(results) == {"jan.csv", "broken.csv"}
    assert results["jan.csv"].result.added == 2 and results["jan.csv"].error is None
    assert results["broken.csv"].error
    assert not (root / "Checking" / "jan.csv").exists()          # moved to _imported/
    assert list((root / "_imported").rglob("jan.csv"))
    assert (root / "Checking" / "broken.csv").exists()           # failures stay put

    # Dropping the same file again: archived under a new name, no duplicate transactions.
    (root / "Checking" / "jan.csv").write_bytes(CSV)
    again = ingest.scan(conn)
    assert [r.result.skipped for r in again if r.file == "jan.csv"] == [2]
    assert len(list((root / "_imported").rglob("jan*.csv"))) == 2


def test_folder_match_is_case_insensitive(conn):
    _acct(conn, "Amex Gold", "credit_card")
    root = config.inbox_dir()
    (root / "amex gold").mkdir(parents=True)
    (root / "amex gold" / "a.qfx").write_bytes((SAMPLE / "rewards_card.qfx").read_bytes())
    results = ingest.scan(conn)
    assert results and results[0].account == "Amex Gold" and results[0].result.added > 0


def test_loose_files_and_orphan_folders(conn):
    _acct(conn, "Checking")
    root = ingest.ensure_folders(conn)
    (root / "loose.csv").write_bytes(CSV)
    (root / "Unknown Bank").mkdir()
    (root / "Unknown Bank" / "x.csv").write_bytes(CSV)
    assert ingest.scan(conn) == []                                 # neither is auto-imported
    assert ingest.pending(conn) == {"loose": ["loose.csv"], "orphan_folders": ["Unknown Bank"]}

    acct_id = conn.execute("SELECT id FROM accounts").fetchone()[0]
    assert ingest.import_loose(conn, "../etc/passwd", acct_id).error  # no path tricks
    res = ingest.import_loose(conn, "loose.csv", acct_id)
    assert res.result.added == 2 and not (root / "loose.csv").exists()


def test_web_inbox_flow(conn):
    from keel_finance.web import app

    _acct(conn, "Checking")
    root = ingest.ensure_folders(conn)
    (root / "Checking" / "startup.csv").write_bytes(CSV)
    with TestClient(app) as client:                               # startup scan imports it
        page = client.get("/import").text
        assert "startup.csv" in page and "at startup" in page
        assert "at startup" not in client.get("/import").text      # summary shown once

        (root / "loose.csv").write_bytes(b"Date,Description,Amount\n02/02/2026,SPOTIFY,-11.99\n")
        assert '<span class="badge"' in client.get("/").text
        acct_id = conn.execute("SELECT id FROM accounts").fetchone()[0]
        r = client.post("/inbox/import", data={"filename": "loose.csv", "account_id": acct_id})
        assert "1</b> new transactions" in r.text

        (root / "Checking" / "more.csv").write_bytes(b"Date,Description,Amount\n03/02/2026,HULU,-17.99\n")
        assert "more.csv" in client.post("/inbox/scan").text

        client.post(f"/accounts/{acct_id}", data={"name": "Main Checking", "type": "checking", "institution": ""})
        assert (root / "Main Checking").is_dir() and not (root / "Checking").exists()

        client.post("/accounts/new", data={"name": "Savings", "type": "savings"})
        assert (root / "Savings").is_dir()


def test_files_in_every_case_variant_folder_are_imported(conn, tmp_path):
    import pytest

    probe = tmp_path / "CaseProbe"
    probe.mkdir()
    if (tmp_path / "caseprobe").exists():
        pytest.skip("case-insensitive file system (macOS, Windows): only one folder can exist")
    _acct(conn, "Amex Gold", "credit_card")
    root = config.inbox_dir()
    for name in ("amex gold", "Amex Gold"):
        (root / name).mkdir(parents=True)
    (root / "amex gold" / "a.qfx").write_bytes((SAMPLE / "rewards_card.qfx").read_bytes())
    (root / "Amex Gold" / "b.csv").write_bytes(CSV)
    assert sorted(r.file for r in ingest.scan(conn)) == ["a.qfx", "b.csv"]
