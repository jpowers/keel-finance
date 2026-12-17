"""Bank sync through SimpleFIN Bridge (https://www.simplefin.org).

You connect your banks on SimpleFIN's site and paste the setup token it gives you. The app claims
the token once, which returns an access URL: a read-only credential for your account data, stored
in the local database and never shown in the UI.

SimpleFIN Bridge refreshes from banks about once a day and asks clients to make at most 24
requests a day, each covering at most 45 days (their recommendation; the hard cap is 90). The app checks every few hours while it's running
(KEEL_SYNC_HOURS, default 4) and on "Sync now".

Synced transactions go through the same path as statement files (store.save_statement), so they're
categorized, deduplicated against statements you imported, and matched to savings goals.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from . import db, savings, store
from .importers.base import ParsedStatement, ParsedTxn

log = logging.getLogger(__name__)

MAX_WINDOW_DAYS = 45      # SimpleFIN Bridge caps a request at 90 days and recommends 45 or less
OVERLAP_DAYS = 10         # re-read recent days so late posts and pending changes are caught
DAILY_REQUEST_LIMIT = 20  # Bridge asks for <= 24/day; keep headroom
_transport: httpx.BaseTransport | None = None  # tests swap in httpx.MockTransport
_lock = threading.Lock()


class SyncError(Exception):
    """Shown to the user."""


@dataclass
class SyncResult:
    added: int = 0
    matched: int = 0
    updated: int = 0
    removed: int = 0
    unlinked: int = 0
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"{self.added} new transaction{'s' * (self.added != 1)}"]
        if self.updated:
            parts.append(f"{self.updated} pending updated")
        if self.matched:
            parts.append(f"{self.matched} already imported from statements")
        text = "Synced: " + ", ".join(parts) + "."
        if self.unlinked:
            text += f" {self.unlinked} bank account{'s need' if self.unlinked != 1 else ' needs'} linking below."
        return text


def sync_hours() -> float:
    try:
        return max(1.0, float(os.environ.get("KEEL_SYNC_HOURS", "4")))
    except ValueError:
        return 4.0


def _http() -> httpx.Client:
    return httpx.Client(timeout=90, transport=_transport, follow_redirects=True)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------- protocol

def claim(setup_token: str) -> str:
    """Exchange a one-time setup token for an access URL."""
    token = re.sub(r"\s+", "", setup_token)
    try:
        claim_url = base64.b64decode(token + "=" * (-len(token) % 4), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        raise SyncError("That doesn't look like a SimpleFIN setup token. Copy the whole token from SimpleFIN Bridge.")
    if not claim_url.startswith("https://"):
        raise SyncError("That doesn't look like a SimpleFIN setup token. Copy the whole token from SimpleFIN Bridge.")
    try:
        with _http() as client:
            resp = client.post(claim_url, headers={"Content-Length": "0"})
    except httpx.HTTPError as e:
        raise SyncError(f"Couldn't reach SimpleFIN: {e}")
    if resp.status_code == 403:
        raise SyncError("SimpleFIN says this setup token was already used or doesn't exist. Create a new token in "
                        "SimpleFIN Bridge. If you didn't use it yourself, revoke it there.")
    if resp.status_code != 200 or not resp.text.strip().startswith("https://"):
        raise SyncError(f"SimpleFIN returned an unexpected response (HTTP {resp.status_code}).")
    return resp.text.strip()


def fetch(access_url: str, start: datetime) -> dict:
    """GET /accounts with transactions (including pending) from `start` to now."""
    parts = urlsplit(access_url)
    user, password = unquote(parts.username or ""), unquote(parts.password or "")
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    base = urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))
    params = {"start-date": int(start.timestamp()), "pending": 1, "version": 2}
    try:
        with _http() as client:
            resp = client.get(f"{base}/accounts", params=params, auth=(user, password))
    except httpx.HTTPError as e:
        raise SyncError(f"Couldn't reach SimpleFIN: {e}")
    if resp.status_code == 403:
        raise SyncError("SimpleFIN rejected the connection; access may have been revoked. Disconnect and connect "
                        "again with a new setup token.")
    if resp.status_code == 402:
        raise SyncError("SimpleFIN says payment is required. Check your SimpleFIN Bridge subscription.")
    if resp.status_code != 200:
        raise SyncError(f"SimpleFIN returned HTTP {resp.status_code}.")
    try:
        return resp.json()
    except ValueError:
        raise SyncError("SimpleFIN returned something that isn't JSON.")


def _messages(payload: dict) -> list[str]:
    """Errors and warnings to show the user (version 2 `errlist`, or version 1 `errors` strings)."""
    msgs = [e.get("msg") or e.get("code", "") for e in payload.get("errlist") or [] if isinstance(e, dict)]
    if not msgs:
        msgs = [str(e) for e in payload.get("errors") or []]
    return [m for m in msgs if m]


def _connections(payload: dict) -> dict[str, str]:
    return {c.get("conn_id"): c.get("name") for c in payload.get("connections") or [] if isinstance(c, dict)}


def _remote_key(acct: dict) -> str:
    org = acct.get("org") or {}
    return f"{acct.get('conn_id') or org.get('domain') or org.get('name') or ''}:{acct['id']}"


def _institution(acct: dict, conns: dict[str, str]) -> str | None:
    return conns.get(acct.get("conn_id")) or (acct.get("org") or {}).get("name")


def _num(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _day(ts) -> date | None:
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ts, timezone.utc).date() if ts > 0 else None


def _statement(acct: dict) -> ParsedStatement:
    stmt = ParsedStatement(kind="simplefin", balance=_num(acct.get("balance")), balance_as_of=_day(acct.get("balance-date")))
    for t in acct.get("transactions") or []:
        amount = _num(t.get("amount"))
        # The purchase date lines up with card statements; fall back to the posting date.
        when = _day(t.get("transacted_at")) or _day(t.get("posted"))
        if amount is None or when is None or not t.get("id"):
            continue
        desc = (t.get("description") or t.get("payee") or t.get("memo") or "").strip() or "(no description)"
        stmt.transactions.append(ParsedTxn(when, amount, desc, external_id=str(t["id"]), pending=bool(t.get("pending"))))
    return stmt


# ---------------------------------------------------------------------- state

def connection(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM simplefin WHERE id = 1").fetchone()


def status(conn: sqlite3.Connection) -> dict | None:
    c = connection(conn)
    if c is None:
        return None
    last_run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    nxt = None
    if last_run:
        nxt = _utc(last_run["at"]) + timedelta(hours=sync_hours())
    return {
        "connected_at": c["connected_at"], "last_sync_at": c["last_sync_at"], "last_error": c["last_error"],
        "warnings": json.loads(c["warnings"] or "[]"), "next_sync": nxt, "hours": sync_hours(),
        "accounts": conn.execute(
            """SELECT s.*, a.name AS account_name FROM sync_accounts s LEFT JOIN accounts a ON a.id = s.account_id
               ORDER BY s.ignored, s.account_id IS NOT NULL, s.institution, s.name""").fetchall(),
    }


def _requests_today(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM sync_runs WHERE at >= datetime('now', '-1 day')").fetchone()[0]


def _record(conn: sqlite3.Connection, trigger: str, ok: bool, result: SyncResult | None = None, message: str | None = None):
    conn.execute("INSERT INTO sync_runs(trigger, ok, added, matched, message) VALUES (?, ?, ?, ?, ?)",
                 (trigger, int(ok), result.added if result else 0, result.matched if result else 0, message))


def _upsert_accounts(conn: sqlite3.Connection, payload: dict) -> None:
    conns = _connections(payload)
    for acct in payload.get("accounts") or []:
        if not isinstance(acct, dict) or not acct.get("id"):
            continue
        bd = _day(acct.get("balance-date"))
        conn.execute(
            """INSERT INTO sync_accounts(remote_key, institution, name, currency, balance, available, balance_date)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(remote_key) DO UPDATE SET institution = excluded.institution, name = excluded.name,
                 currency = excluded.currency, balance = excluded.balance, available = excluded.available,
                 balance_date = excluded.balance_date""",
            (_remote_key(acct), _institution(acct, conns), acct.get("name") or "Account", acct.get("currency"),
             _num(acct.get("balance")), _num(acct.get("available-balance")), bd.isoformat() if bd else None))


def _replaced(conn: sqlite3.Connection, payload: dict) -> list[sqlite3.Row]:
    """Bank accounts from a connection that was replaced: the bank was reconnected in SimpleFIN, so the same
    institution now comes through a different connection, under new ids. A bank that's just missing from one
    response (an outage) isn't replaced, so its links are left alone."""
    keys = {_remote_key(a) for a in payload.get("accounts") or [] if isinstance(a, dict) and a.get("id")}
    conns = _connections(payload)
    live_institutions = {name for name in conns.values() if name}
    return [r for r in conn.execute("SELECT * FROM sync_accounts")
            if r["remote_key"] not in keys and r["remote_key"].split(":", 1)[0] not in conns
            and r["institution"] in live_institutions]


def _carry_over(conn: sqlite3.Connection, payload: dict) -> set[int]:
    """Move links (and "don't import" choices) from a replaced connection's accounts to the same-named accounts
    on its new connection, and forget the old ones. Returns the app accounts whose link moved."""
    moved: set[int] = set()
    for old in _replaced(conn, payload):
        if old["account_id"] is not None or old["ignored"]:
            new = conn.execute(
                """SELECT remote_key FROM sync_accounts WHERE institution = ? AND name = ? AND account_id IS NULL
                   AND remote_key != ?""", (old["institution"], old["name"], old["remote_key"])).fetchall()
            if len(new) != 1:
                continue  # closed, renamed, or ambiguous: leave it for you to link by hand
            conn.execute("UPDATE sync_accounts SET account_id = ?, ignored = ? WHERE remote_key = ?",
                         (old["account_id"], old["ignored"], new[0]["remote_key"]))
            if old["account_id"] is not None:
                moved.add(old["account_id"])
        conn.execute("DELETE FROM sync_accounts WHERE remote_key = ?", (old["remote_key"],))
    return moved


def _import_linked(conn: sqlite3.Connection, payload: dict, window_start: date, only_key: str | None = None,
                   rematch: set[int] = frozenset()) -> SyncResult:
    linked = {r["remote_key"]: r for r in conn.execute(
        "SELECT * FROM sync_accounts WHERE account_id IS NOT NULL AND ignored = 0")}
    res = SyncResult()
    for acct in payload.get("accounts") or []:
        if not isinstance(acct, dict) or not acct.get("id"):
            continue
        key = _remote_key(acct)
        if key not in linked or (only_key and key != only_key):
            continue
        sa = linked[key]
        r = store.save_statement(conn, sa["account_id"], f"Bank sync · {sa['name']}", _statement(acct),
                                 origin="sync", pending_since=window_start,
                                 rematch=sa["account_id"] in rematch)
        if r.changed == 0:
            conn.execute("DELETE FROM imports WHERE id = ?", (r.import_id,))  # keep the import history readable
        res.added += r.added
        res.matched += r.matched
        res.updated += r.updated
        res.removed += r.removed
    res.unlinked = conn.execute("SELECT COUNT(*) FROM sync_accounts WHERE account_id IS NULL AND ignored = 0").fetchone()[0]
    savings.auto_match(conn)  # a synced transfer may be a savings contribution
    return res


# ---------------------------------------------------------------------- actions

def connect(conn: sqlite3.Connection, setup_token: str) -> SyncResult:
    access_url = claim(setup_token)
    conn.execute("DELETE FROM simplefin")
    conn.execute("INSERT INTO simplefin(id, access_url) VALUES (1, ?)", (access_url,))
    conn.commit()  # the token is single-use: keep the access URL even if the first fetch fails
    return run(conn, "connect", force=True)


def disconnect(conn: sqlite3.Connection) -> None:
    """Forget the access URL and the bank account list. Synced transactions stay."""
    conn.execute("DELETE FROM simplefin")
    conn.execute("DELETE FROM sync_accounts")


def run(conn: sqlite3.Connection, trigger: str = "manual", force: bool = False) -> SyncResult:
    """Fetch from SimpleFIN and import transactions for linked accounts."""
    if not _lock.acquire(blocking=False):
        raise SyncError("A sync is already running. Try again in a minute.")
    try:
        c = connection(conn)
        if c is None:
            raise SyncError("Bank sync isn't connected.")
        if not force and _requests_today(conn) >= DAILY_REQUEST_LIMIT:
            raise SyncError("Synced the maximum number of times today (SimpleFIN limits requests). "
                            "It will try again automatically later.")
        now = _now()
        start = now - timedelta(days=MAX_WINDOW_DAYS)
        if c["last_sync_at"]:
            start = max(start, _utc(c["last_sync_at"]) - timedelta(days=OVERLAP_DAYS))
        try:
            payload = fetch(c["access_url"], start)
        except SyncError as e:
            conn.execute("UPDATE simplefin SET last_error = ? WHERE id = 1", (str(e),))
            _record(conn, trigger, False, message=str(e))
            conn.commit()
            raise
        window = start.date()
        _upsert_accounts(conn, payload)
        moved = _carry_over(conn, payload)
        res = _import_linked(conn, payload, window, rematch=moved)
        res.warnings = _messages(payload)
        conn.execute(
            """UPDATE simplefin SET last_sync_at = ?, last_error = NULL, warnings = ?, last_payload = ?, last_window = ?
               WHERE id = 1""",
            (now.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(res.warnings), json.dumps(payload), window.isoformat()))
        _record(conn, trigger, True, res, "; ".join(res.warnings) or None)
        conn.commit()
        return res
    finally:
        _lock.release()


def link(conn: sqlite3.Connection, remote_key: str, account_id: int) -> SyncResult:
    """Link a bank account to an app account and import what the last sync already fetched (no new request)."""
    c = connection(conn)
    payload = json.loads(c["last_payload"]) if c is not None and c["last_payload"] else None
    if payload:
        replaced = {r["remote_key"] for r in _replaced(conn, payload)}
        for key in replaced:  # an account from a reconnected bank's old connection gives way to its new one
            conn.execute("DELETE FROM sync_accounts WHERE remote_key = ? AND account_id = ?", (key, account_id))
    taken = conn.execute(
        """SELECT s.name, a.name AS account FROM sync_accounts s JOIN accounts a ON a.id = s.account_id
           WHERE s.account_id = ? AND s.remote_key != ?""", (account_id, remote_key)).fetchone()
    if taken:
        raise SyncError(f"{taken['account']} is already linked to {taken['name']}. Each bank account needs its own "
                        "account in the app; pick another one or choose New account.")
    conn.execute("UPDATE sync_accounts SET account_id = ?, ignored = 0 WHERE remote_key = ?", (account_id, remote_key))
    if not payload:
        return SyncResult()
    # The account may already have synced rows from an earlier link (say, before the bank was reconnected);
    # pair with those instead of importing the same purchases twice.
    return _import_linked(conn, payload, date.fromisoformat(c["last_window"]), only_key=remote_key,
                          rematch={account_id})


def unlink(conn: sqlite3.Connection, remote_key: str, ignore: bool = False) -> None:
    conn.execute("UPDATE sync_accounts SET account_id = NULL, ignored = ? WHERE remote_key = ?", (int(ignore), remote_key))


TYPE_HINTS = [
    (r"\b(card|credit|visa|mastercard|amex|express|sapphire|freedom|prime|rewards|signature)\b", "credit_card"),
    (r"\bsavings?\b|\bmoney market\b|\bhysa\b|\bcd\b", "savings"),
    (r"\b(brokerage|ira|roth|401k|401\(k\)|invest\w*|individual|hsa)\b", "investment"),
    (r"\b(loan|mortgage|auto)\b", "loan"),
]


def guess_type(name: str) -> str:
    low = name.lower()
    for pattern, kind in TYPE_HINTS:
        if re.search(pattern, low):
            return kind
    return "checking"


# ---------------------------------------------------------------------- background

def due(conn: sqlite3.Connection) -> bool:
    if connection(conn) is None:
        return False
    last = conn.execute("SELECT at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    return last is None or _now() - _utc(last["at"]) >= timedelta(hours=sync_hours())


def _sync_if_due() -> None:
    with db.session() as conn:
        if due(conn):
            try:
                res = run(conn, "auto")
                log.info(res.summary())
            except SyncError as e:
                log.warning("Bank sync: %s", e)


async def background_loop(check_every: float = 300) -> None:
    """While the app runs, sync whenever the last attempt is older than KEEL_SYNC_HOURS."""
    await asyncio.sleep(5)  # let startup finish
    while True:
        try:
            await asyncio.to_thread(_sync_if_due)
        except Exception:  # never let the loop die
            log.exception("Bank sync failed")
        await asyncio.sleep(check_every)
