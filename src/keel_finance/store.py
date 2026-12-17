"""Write parsed statements to the database (dedup + categorize on the way in)."""

from __future__ import annotations

import hashlib
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import merchant as merchant_mod
from .categorize import Categorizer
from .importers.base import ParsedStatement


@dataclass
class ImportResult:
    import_id: int
    added: int
    skipped: int
    holdings: int = 0
    uncategorized: int = 0
    warnings: list[str] = field(default_factory=list)
    matched: int = 0   # already had it from the other source (statement file vs bank sync)
    updated: int = 0   # pending transactions that posted or changed
    removed: int = 0   # pending transactions the bank dropped or replaced

    @property
    def changed(self) -> int:
        return self.added + self.updated + self.removed


TWIN_DAYS = 3  # a statement's date and the bank feed's date for one purchase can differ by a few days


def _find_twin(conn: sqlite3.Connection, account_id: int, origin: str, d: date, amount: float, merchant: str,
               same_origin: bool = False, exclude_fps: frozenset[str] = frozenset(), import_id: int | None = None) -> int | None:
    """An unpaired posted transaction from the *other* source that's the same purchase: same account and
    amount, within a few days. Prefers the same merchant, then the closest date.

    With `same_origin`, a synced row can also pair with an earlier synced row. That's for a bank that was
    reconnected: the bank feed gives the same purchases new ids. Rows the incoming feed itself owns
    (`exclude_fps`) and rows added by this import are never candidates, so real repeats stay separate."""
    rows = conn.execute(
        """SELECT t.id, t.fingerprint, t.import_id FROM transactions t
           WHERE t.account_id = ? AND (t.origin != ? OR ?) AND t.pending = 0 AND ROUND(t.amount, 2) = ROUND(?, 2)
             AND t.date BETWEEN ? AND ?
             AND NOT EXISTS (SELECT 1 FROM fingerprint_aliases fa WHERE fa.transaction_id = t.id)
           ORDER BY (t.merchant = ?) DESC, ABS(julianday(t.date) - julianday(?)), t.id""",
        (account_id, origin, int(same_origin), amount, (d - timedelta(days=TWIN_DAYS)).isoformat(),
         (d + timedelta(days=TWIN_DAYS)).isoformat(), merchant, d.isoformat())).fetchall()
    for r in rows:
        if r["fingerprint"] not in exclude_fps and (import_id is None or r["import_id"] != import_id):
            return r["id"]
    return None


def _fingerprint(account_id: int, *parts: object) -> str:
    raw = "|".join([str(account_id), *map(str, parts)])
    return hashlib.sha1(raw.encode()).hexdigest()


def save_statement(conn: sqlite3.Connection, account_id: int, filename: str, stmt: ParsedStatement,
                   origin: str = "file", pending_since: date | None = None, rematch: bool = False) -> ImportResult:
    """Save parsed transactions. `origin` is 'file' or 'sync'. For sync, `pending_since` is the start of the
    window the bank feed covered: pending transactions in that window that the feed no longer lists are removed.
    `rematch` lets synced rows pair with earlier synced rows (a bank feed that was reconnected under new ids)."""
    cur = conn.execute("INSERT INTO imports(account_id, filename, kind) VALUES (?, ?, ?)", (account_id, filename, stmt.kind))
    import_id = cur.lastrowid
    cat = Categorizer.load(conn)
    account_type = conn.execute("SELECT type FROM accounts WHERE id = ?", (account_id,)).fetchone()[0]
    known_categories = {r[0] for r in conn.execute("SELECT name FROM categories")}

    added = skipped = uncategorized = matched = updated = 0
    current: set[str] = set()
    # Identical (date, amount, description) rows within one file are real (two coffees on one day),
    # so the occurrence index is part of the fingerprint. Re-importing an overlapping file then
    # produces the same fingerprints and is skipped.
    seen: Counter[tuple] = Counter()
    fps = []
    for t in stmt.transactions:
        if t.external_id:
            fps.append(_fingerprint(account_id, "id", t.external_id))
        else:
            key = (t.date.isoformat(), f"{t.amount:.2f}", t.description.upper())
            seen[key] += 1
            fps.append(_fingerprint(account_id, *key, seen[key]))
    feed_fps = frozenset(fps)
    for t, fp in zip(stmt.transactions, fps):
        current.add(fp)
        if conn.execute("SELECT 1 FROM fingerprint_aliases WHERE fingerprint = ?", (fp,)).fetchone():
            skipped += 1  # already have it from the other source
            continue
        existing = conn.execute("SELECT id, pending, amount, date FROM transactions WHERE fingerprint = ?", (fp,)).fetchone()
        if existing:
            # A pending charge that posted (or changed amount, e.g. a tip added) keeps its category and notes.
            if existing["pending"] and (not t.pending or round(existing["amount"] - t.amount, 2)):
                conn.execute("UPDATE transactions SET pending = ?, amount = ?, date = ? WHERE id = ?",
                             (int(t.pending), t.amount, t.date.isoformat(), existing["id"]))
                updated += 1
            else:
                skipped += 1
            continue
        merchant = merchant_mod.normalize(t.description)
        if not t.pending:
            twin = _find_twin(conn, account_id, origin, t.date, t.amount, merchant,
                              same_origin=rematch, exclude_fps=feed_fps, import_id=import_id)
            if twin is not None:
                conn.execute("INSERT INTO fingerprint_aliases(fingerprint, transaction_id) VALUES (?, ?)", (fp, twin))
                matched += 1
                continue
        category, source = cat.categorize(t.description, merchant, t.amount, account_type)
        if category is None and t.bank_category and t.bank_category in known_categories:
            category, source = t.bank_category, "rule"
        conn.execute(
            "INSERT INTO transactions(account_id, import_id, date, amount, description, merchant, category, category_source, "
            "fingerprint, origin, pending) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, import_id, t.date.isoformat(), t.amount, t.description, merchant, category, source, fp,
             origin, int(t.pending)),
        )
        added += 1
        uncategorized += category is None

    removed = 0
    if origin == "sync" and pending_since is not None:
        stale = [r["id"] for r in conn.execute(
            "SELECT id, fingerprint FROM transactions WHERE account_id = ? AND origin = 'sync' AND pending = 1 AND date >= ?",
            (account_id, pending_since.isoformat())) if r["fingerprint"] not in current]
        for txn_id in stale:
            conn.execute("DELETE FROM transactions WHERE id = ?", (txn_id,))
        removed = len(stale)

    if stmt.balance is not None:
        as_of = (stmt.balance_as_of or max((t.date for t in stmt.transactions), default=None))
        if as_of:
            conn.execute("INSERT OR REPLACE INTO balances(account_id, as_of, balance, source) VALUES (?, ?, ?, ?)",
                         (account_id, as_of.isoformat(), stmt.balance, "sync" if origin == "sync" else "statement"))

    if stmt.holdings:
        as_of = (stmt.holdings_as_of).isoformat() if stmt.holdings_as_of else None
        conn.execute("DELETE FROM holdings WHERE account_id = ? AND as_of = ?", (account_id, as_of))
        conn.executemany(
            "INSERT INTO holdings(account_id, as_of, symbol, name, quantity, price, value, cost_basis) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(account_id, as_of, h.symbol, h.name, h.quantity, h.price, h.value, h.cost_basis) for h in stmt.holdings],
        )
        conn.execute("INSERT OR REPLACE INTO balances(account_id, as_of, balance, source) VALUES (?, ?, ?, 'holdings')",
                     (account_id, as_of, round(sum(h.value or 0 for h in stmt.holdings), 2)))

    conn.execute("UPDATE imports SET rows_added = ?, rows_skipped = ? WHERE id = ?", (added, skipped + matched, import_id))
    return ImportResult(import_id, added, skipped, len(stmt.holdings), uncategorized, list(stmt.warnings),
                        matched, updated, removed)
