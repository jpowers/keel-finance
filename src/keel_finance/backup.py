"""Automatic backups of the database.

A copy is made when the app starts if the newest one is more than a day old, then about once a day
while it runs. SQLite's backup API copies a consistent snapshot even while the app is writing, and
each copy is checked before it counts.

Kept: the newest 7, plus the newest from each of the last 12 months. Backups go in a `backups`
folder next to the database, or KEEL_BACKUP_DIR (an external drive, say). Only your account can
read them on macOS and Linux.

To restore: stop Keel, copy a backup over the database file, start Keel.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

KEEP_RECENT = 7
KEEP_MONTHS = 12
EVERY = timedelta(days=1)
NAME = re.compile(r"^finance-(\d{4}-\d{2}-\d{2})-(\d{6})\.db$")


class BackupError(Exception):
    pass


@dataclass
class Backup:
    path: Path
    taken: datetime
    size: int


def folder() -> Path:
    override = os.environ.get("KEEL_BACKUP_DIR")
    return Path(override).expanduser() if override else config.db_path().parent / "backups"


def existing() -> list[Backup]:
    """Backups in the folder, newest first."""
    out = []
    root = folder()
    if root.is_dir():
        for p in root.iterdir():
            m = NAME.match(p.name)
            if m and p.is_file():
                taken = datetime.strptime(f"{m[1]} {m[2]}", "%Y-%m-%d %H%M%S")
                out.append(Backup(p, taken, p.stat().st_size))
    return sorted(out, key=lambda b: b.taken, reverse=True)


def create(now: datetime | None = None) -> Backup:
    """Copy the database to the backup folder, check the copy, then prune old ones."""
    now = now or datetime.now()
    src_path = config.db_path()
    if not src_path.exists():
        raise BackupError("There's no database to back up yet.")
    root = folder()
    dest = root / f"finance-{now:%Y-%m-%d-%H%M%S}.db"
    tmp = dest.with_suffix(".partial")
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        src = sqlite3.connect(src_path)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            ok = dst.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        if ok != "ok":
            raise BackupError(f"The backup copy failed its check ({ok}).")
        os.replace(tmp, dest)
    except (OSError, sqlite3.Error) as e:
        raise BackupError(f"Couldn't write a backup to {root}: {e}") from e
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    prune()
    return Backup(dest, now.replace(microsecond=0), dest.stat().st_size)


def keepers(backups: list[Backup]) -> set[Path]:
    keep = {b.path for b in backups[:KEEP_RECENT]}
    months: set[str] = set()
    for b in backups:  # newest first, so the first seen in each month is that month's newest
        month = b.taken.strftime("%Y-%m")
        if month not in months and len(months) < KEEP_MONTHS:
            months.add(month)
            keep.add(b.path)
    return keep


def prune() -> list[Path]:
    backups = existing()
    keep = keepers(backups)
    removed = []
    for b in backups:
        if b.path not in keep:
            b.path.unlink(missing_ok=True)
            removed.append(b.path)
    return removed


def due(now: datetime | None = None) -> bool:
    latest = existing()
    return not latest or (now or datetime.now()) - latest[0].taken >= EVERY


def _backup_if_due() -> None:
    if config.db_path().exists() and due():
        b = create()
        log.info("Backed up to %s", b.path)


async def background_loop(check_every: float = 3600) -> None:
    """While the app runs, back up about once a day."""
    await asyncio.sleep(10)
    while True:
        try:
            await asyncio.to_thread(_backup_if_due)
        except Exception:
            log.exception("Backup failed")
        await asyncio.sleep(check_every)
