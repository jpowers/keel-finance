"""Importing statement files: shared by browser uploads and the inbox folder.

Inbox layout (default <project>/inbox, override with KEEL_INBOX):

    inbox/
      Chase Sapphire/        <- one folder per account; files here import automatically
        activity.csv
      loose-file.qfx         <- files at the top level wait on the Import page for you to pick an account
      _imported/2026-11/     <- successfully imported files are moved here
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import config, savings, store
from .importers import ImportError_, parse_file

IMPORTED_DIR = "_imported"
EXTENSIONS = {".csv", ".tsv", ".txt", ".ofx", ".qfx", ".qbo", ".pdf"}  # .pdf gets a helpful error


@dataclass
class FileResult:
    file: str
    account: str | None = None
    result: store.ImportResult | None = None
    error: str | None = None


def import_bytes(conn: sqlite3.Connection, account: sqlite3.Row, filename: str, data: bytes,
                 sign_mode: str = "auto") -> FileResult:
    try:
        stmt = parse_file(filename, data, account_type=account["type"], sign_mode=sign_mode)
    except (ImportError_, ValueError) as e:
        return FileResult(filename, account["name"], error=str(e))
    # OFX knows the account type; adopt it if this account has no transactions yet.
    if stmt.account_type_hint and stmt.account_type_hint != account["type"] and not conn.execute(
            "SELECT 1 FROM transactions WHERE account_id = ? LIMIT 1", (account["id"],)).fetchone():
        conn.execute("UPDATE accounts SET type = ? WHERE id = ?", (stmt.account_type_hint, account["id"]))
    result = store.save_statement(conn, account["id"], filename, stmt)
    savings.auto_match(conn)  # a new statement may contain a transfer to a savings goal
    return FileResult(filename, account["name"], result=result)


# ------------------------------------------------------------------ inbox folder

def folder_name(account_name: str) -> str:
    return re.sub(r'[/\\:*?"<>|]+', "-", account_name).strip(" .") or "Account"


def ensure_folders(conn: sqlite3.Connection) -> Path:
    """Create the inbox and a subfolder for every account."""
    root = config.inbox_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)  # statements are private too
    # Folder names match accounts ignoring case. On case-sensitive file systems (Linux), don't add
    # "Amex Gold" next to an "amex gold" you already made.
    have = {d.name.casefold() for d in root.iterdir() if d.is_dir()}
    for (name,) in conn.execute("SELECT name FROM accounts"):
        if folder_name(name).casefold() not in have:
            (root / folder_name(name)).mkdir(exist_ok=True)
    return root


def _is_statement(p: Path) -> bool:
    return p.is_file() and not p.name.startswith((".", "~$")) and p.suffix.lower() in EXTENSIONS


def _accounts_by_folder(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {folder_name(a["name"]).casefold(): a for a in conn.execute("SELECT * FROM accounts")}


def pending(conn: sqlite3.Connection) -> dict:
    """What's waiting: top-level files (need an account) and files in folders with no matching account."""
    root = config.inbox_dir()
    if not root.is_dir():
        return {"loose": [], "orphan_folders": []}
    accounts = _accounts_by_folder(conn)
    loose = sorted(p.name for p in root.iterdir() if _is_statement(p))
    orphans = sorted(d.name for d in root.iterdir()
                     if d.is_dir() and d.name != IMPORTED_DIR and not d.name.startswith(".")
                     and d.name.casefold() not in accounts and any(_is_statement(p) for p in d.iterdir()))
    return {"loose": loose, "orphan_folders": orphans}


def _archive(path: Path) -> None:
    dest_dir = config.inbox_dir() / IMPORTED_DIR / date.today().strftime("%Y-%m")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / path.name
    n = 1
    while dest.exists():
        dest = dest_dir / f"{path.stem} ({n}){path.suffix}"
        n += 1
    shutil.move(str(path), dest)


def _import_path(conn: sqlite3.Connection, account: sqlite3.Row, path: Path) -> FileResult:
    res = import_bytes(conn, account, path.name, path.read_bytes())
    conn.commit()
    if res.error is None:
        _archive(path)  # failures stay in place so you can fix or delete them
    return res


def scan(conn: sqlite3.Connection) -> list[FileResult]:
    """Import every file sitting in an account's folder."""
    root = ensure_folders(conn)
    results = []
    for key, account in _accounts_by_folder(conn).items():
        # Every folder matching ignoring case: Linux allows both "Amex Gold" and "amex gold".
        for folder in sorted(d for d in root.iterdir() if d.is_dir() and d.name.casefold() == key):
            for path in sorted(folder.iterdir()):
                if _is_statement(path):
                    results.append(_import_path(conn, account, path))
    return results


def import_loose(conn: sqlite3.Connection, filename: str, account_id: int) -> FileResult:
    """Import a top-level inbox file into the chosen account."""
    root = config.inbox_dir()
    path = root / filename
    # Only plain filenames directly inside the inbox are allowed.
    if Path(filename).name != filename or not _is_statement(path):
        return FileResult(filename, error="File not found in the inbox.")
    account = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if account is None:
        return FileResult(filename, error="Unknown account.")
    return _import_path(conn, account, path)
