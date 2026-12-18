"""SQLite storage. All data stays local in a single file (see config.DB_PATH)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    institution  TEXT,
    type         TEXT NOT NULL DEFAULT 'checking',  -- checking|savings|credit_card|investment|loan|property|other
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    tax_treatment TEXT,                              -- investment accounts: taxable|pre_tax|roth|hsa
    in_net_worth  INTEGER NOT NULL DEFAULT 1,
    tracks_prices INTEGER NOT NULL DEFAULT 0         -- 1 = crypto wallet valued from coin quantities x live prices
);

-- Coins held in a wallet account (quantities you enter; prices are looked up).
CREATE TABLE IF NOT EXISTS coin_holdings (
    account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    symbol      TEXT NOT NULL,
    quantity    REAL NOT NULL,
    PRIMARY KEY (account_id, symbol)
);

CREATE TABLE IF NOT EXISTS app_state (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE TABLE IF NOT EXISTS categories (
    name       TEXT PRIMARY KEY,
    kind       TEXT NOT NULL DEFAULT 'expense',   -- expense|income|transfer|investment
    essential  INTEGER NOT NULL DEFAULT 0          -- 1 = needs, 0 = wants (used for savings analysis)
);

CREATE TABLE IF NOT EXISTS imports (
    id            INTEGER PRIMARY KEY,
    account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    filename      TEXT,
    kind          TEXT,
    imported_at   TEXT NOT NULL DEFAULT (datetime('now')),
    rows_added    INTEGER NOT NULL DEFAULT 0,
    rows_skipped  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS transactions (
    id               INTEGER PRIMARY KEY,
    account_id       INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    import_id        INTEGER REFERENCES imports(id) ON DELETE SET NULL,
    date             TEXT NOT NULL,          -- ISO yyyy-mm-dd
    amount           REAL NOT NULL,          -- negative = money out, positive = money in
    description      TEXT NOT NULL,          -- raw text from the statement
    merchant         TEXT NOT NULL,          -- normalized merchant name
    category         TEXT REFERENCES categories(name) ON UPDATE CASCADE,
    category_source  TEXT NOT NULL DEFAULT 'none',  -- manual|learned|rule|ai|heuristic|none
    notes            TEXT,
    fingerprint      TEXT NOT NULL UNIQUE,
    origin           TEXT NOT NULL DEFAULT 'file',  -- file (statement import) | sync (bank sync)
    pending          INTEGER NOT NULL DEFAULT 0     -- 1 = not yet posted (bank sync only)
);
CREATE INDEX IF NOT EXISTS ix_txn_date ON transactions(date);
CREATE INDEX IF NOT EXISTS ix_txn_merchant ON transactions(merchant);
CREATE INDEX IF NOT EXISTS ix_txn_category ON transactions(category);

CREATE TABLE IF NOT EXISTS rules (
    id          INTEGER PRIMARY KEY,
    pattern     TEXT NOT NULL,              -- case-insensitive substring of the raw description
    category    TEXT NOT NULL REFERENCES categories(name) ON UPDATE CASCADE ON DELETE CASCADE,
    source      TEXT NOT NULL DEFAULT 'user',  -- user|default
    UNIQUE(pattern)
);

-- Merchant -> category memory. Written when you correct a category (manual) or
-- when Claude categorizes a merchant (ai), so future imports reuse the answer.
CREATE TABLE IF NOT EXISTS merchant_categories (
    merchant  TEXT PRIMARY KEY,
    category  TEXT NOT NULL REFERENCES categories(name) ON UPDATE CASCADE ON DELETE CASCADE,
    source    TEXT NOT NULL DEFAULT 'manual'   -- manual|ai
);

CREATE TABLE IF NOT EXISTS balances (
    account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of       TEXT NOT NULL,
    balance     REAL NOT NULL,
    source      TEXT,            -- statement | holdings | sync | manual | prices
    PRIMARY KEY (account_id, as_of)
);

CREATE TABLE IF NOT EXISTS holdings (
    id          INTEGER PRIMARY KEY,
    account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of       TEXT NOT NULL,
    symbol      TEXT,
    name        TEXT,
    quantity    REAL,
    price       REAL,
    value       REAL,
    cost_basis  REAL
);

-- Savings tracker -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS savings_goals (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    target      REAL,                         -- optional goal amount
    starting    REAL NOT NULL DEFAULT 0,      -- money already set aside before tracking
    account_id  INTEGER REFERENCES accounts(id) ON DELETE SET NULL,  -- where transfers land (optional)
    created_at  TEXT NOT NULL DEFAULT (date('now'))
);

-- Ongoing ways to earn savings toward a goal.
CREATE TABLE IF NOT EXISTS savings_rules (
    id           INTEGER PRIMARY KEY,
    goal_id      INTEGER NOT NULL REFERENCES savings_goals(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('cancel', 'spend_less')),
    merchant     TEXT,          -- cancel: the merchant you stopped paying
    cadence      TEXT,          -- cancel: weekly|biweekly|monthly|quarterly|yearly
    last_charge  TEXT,          -- cancel: date of the last real charge
    category     TEXT,          -- spend_less: category you're cutting back on
    start_month  TEXT,          -- spend_less: first month counted (YYYY-MM)
    amount       REAL NOT NULL, -- cancel: amount per charge; spend_less: usual monthly spend (frozen)
    created_at   TEXT NOT NULL DEFAULT (date('now')),
    ended_at     TEXT
);

-- One-off savings: "I skipped it" amounts and manual adjustments.
CREATE TABLE IF NOT EXISTS savings_entries (
    id       INTEGER PRIMARY KEY,
    goal_id  INTEGER NOT NULL REFERENCES savings_goals(id) ON DELETE CASCADE,
    date     TEXT NOT NULL,
    amount   REAL NOT NULL,
    note     TEXT
);

-- Money actually moved to a goal: a matched transfer transaction, or marked by hand (transaction_id NULL).
CREATE TABLE IF NOT EXISTS savings_allocations (
    id              INTEGER PRIMARY KEY,
    goal_id         INTEGER NOT NULL REFERENCES savings_goals(id) ON DELETE CASCADE,
    transaction_id  INTEGER REFERENCES transactions(id) ON DELETE CASCADE,
    date            TEXT NOT NULL,
    amount          REAL NOT NULL,
    auto            INTEGER NOT NULL DEFAULT 0,
    UNIQUE (transaction_id, goal_id)
);

-- Transfers you said aren't savings contributions (so they stop being suggested).
CREATE TABLE IF NOT EXISTS savings_dismissed (
    transaction_id  INTEGER PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE
);

-- Chats with Claude about your finances --------------------------------------
CREATE TABLE IF NOT EXISTS chat_threads (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    title       TEXT,
    model       TEXT NOT NULL,
    system      TEXT NOT NULL,  -- JSON system blocks, frozen when the chat starts (byte-identical on every turn)
    last_import_id  INTEGER NOT NULL DEFAULT 0   -- newest import included in the snapshot
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id          INTEGER PRIMARY KEY,
    thread_id   INTEGER NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    role        TEXT NOT NULL,          -- user | assistant
    content     TEXT NOT NULL,          -- user: plain text; assistant: JSON content blocks exactly as returned
    status      TEXT NOT NULL DEFAULT 'ok',   -- ok | failed (failed user turns are never replayed)
    usage       TEXT
);

-- Another fingerprint for a transaction we already have: the same purchase seen both in a
-- statement file and through bank sync. Seeing that fingerprint again is a duplicate.
CREATE TABLE IF NOT EXISTS fingerprint_aliases (
    fingerprint     TEXT PRIMARY KEY,
    transaction_id  INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE
);

-- Bank sync via SimpleFIN Bridge ------------------------------------------------
CREATE TABLE IF NOT EXISTS simplefin (
    id            INTEGER PRIMARY KEY CHECK (id = 1),   -- one connection
    access_url    TEXT NOT NULL,     -- credential: read access to your bank data; never shown in the UI
    connected_at  TEXT NOT NULL DEFAULT (datetime('now')),
    last_sync_at  TEXT,              -- last successful sync (UTC)
    last_error    TEXT,
    warnings      TEXT,              -- messages SimpleFIN returned on the last sync
    last_payload  TEXT,              -- last response, so newly linked accounts import without another request
    last_window   TEXT               -- start date the last response covers
);

CREATE TABLE IF NOT EXISTS sync_accounts (
    remote_key    TEXT PRIMARY KEY,  -- connection + SimpleFIN account id
    institution   TEXT,
    name          TEXT NOT NULL,
    currency      TEXT,
    balance       REAL,
    available     REAL,
    balance_date  TEXT,
    account_id    INTEGER REFERENCES accounts(id) ON DELETE SET NULL,   -- NULL = not linked yet
    ignored       INTEGER NOT NULL DEFAULT 0,
    first_seen    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id       INTEGER PRIMARY KEY,
    at       TEXT NOT NULL DEFAULT (datetime('now')),
    trigger  TEXT NOT NULL,          -- auto | manual | connect
    ok       INTEGER NOT NULL,
    added    INTEGER NOT NULL DEFAULT 0,
    matched  INTEGER NOT NULL DEFAULT 0,
    message  TEXT
);

CREATE TABLE IF NOT EXISTS ai_reports (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    content     TEXT NOT NULL   -- JSON
);

-- Next-step suggestions you've hidden ("Not now" or "Done"), until a date.
CREATE TABLE IF NOT EXISTS suggestion_hidden (
    key    TEXT PRIMARY KEY,
    until  TEXT NOT NULL,
    how    TEXT NOT NULL DEFAULT 'later'   -- later | done
);

-- Every request sent to Claude (see ailog.py). Viewable on the Admin page.
CREATE TABLE IF NOT EXISTS ai_log (
    id           INTEGER PRIMARY KEY,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    feature      TEXT NOT NULL,     -- chat | categorize | savings_plan
    model        TEXT,
    system_hash  TEXT,              -- system prompt, stored once in ai_log_blobs
    request      TEXT NOT NULL,     -- JSON: everything else passed to the API (messages, settings, output schema)
    response     TEXT,              -- JSON: reply text, or the structured result
    usage        TEXT,              -- JSON token counts
    stop_reason  TEXT,
    error        TEXT,
    duration_ms  INTEGER
);

CREATE TABLE IF NOT EXISTS ai_log_blobs (
    hash  TEXT PRIMARY KEY,
    text  TEXT NOT NULL
);
"""

# (name, kind, essential)
DEFAULT_CATEGORIES = [
    ("Income", "income", 0),
    ("Transfer", "transfer", 0),
    ("Investment activity", "investment", 0),   # buys, sells, fees inside investment accounts
    ("Dividends & Interest", "investment", 0),  # investment returns, tracked apart from income
    ("Housing", "expense", 1),
    ("Utilities", "expense", 1),
    ("Groceries", "expense", 1),
    ("Dining", "expense", 0),
    ("Coffee", "expense", 0),
    ("Transportation", "expense", 1),
    ("Auto", "expense", 1),
    ("Shopping", "expense", 0),
    ("Subscriptions", "expense", 0),
    ("Entertainment", "expense", 0),
    ("Travel", "expense", 0),
    ("Health", "expense", 1),
    ("Insurance", "expense", 1),
    ("Personal Care", "expense", 0),
    ("Education", "expense", 1),
    ("Kids", "expense", 1),
    ("Pets", "expense", 0),
    ("Gifts & Donations", "expense", 0),
    ("Fees & Interest", "expense", 0),
    ("Taxes", "expense", 1),
    ("Home", "expense", 0),
    ("Cash & ATM", "expense", 0),
    ("Other", "expense", 0),
]


_checked: set[Path] = set()


def _make_private(path: Path) -> None:
    """Keep financial data readable only by the account running Keel.

    New folders get 0700 and a new database 0600 (SQLite gives its -wal/-shm files the same mode).
    Files already in the default data folder are tightened once per run; a folder you chose with
    KEEL_DB is left as it is. Windows ignores these modes: there, your user folder's permissions apply.
    """
    if path in _checked:
        return
    folder = path.parent
    if not folder.exists():
        folder.mkdir(mode=0o700, parents=True)
    if not path.exists():
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    if folder == config.DEFAULT_DATA_DIR:
        try:
            folder.chmod(0o700)
            for f in folder.iterdir():
                if f.is_file():
                    f.chmod(0o600)
        except OSError:
            pass
    _checked.add(path)


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or config.db_path()
    _make_private(path)
    # One connection per request; FastAPI may open it on a worker thread and use it on another.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def session(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was created."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(transactions)")}
    if "origin" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN origin TEXT NOT NULL DEFAULT 'file'")
    if "pending" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(accounts)")}
    if "tax_treatment" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN tax_treatment TEXT")
    if "in_net_worth" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN in_net_worth INTEGER NOT NULL DEFAULT 1")
    if "tracks_prices" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN tracks_prices INTEGER NOT NULL DEFAULT 0")
    if "source" not in {r["name"] for r in conn.execute("PRAGMA table_info(balances)")}:
        conn.execute("ALTER TABLE balances ADD COLUMN source TEXT")
        # Label balances recorded before the column existed.
        conn.execute("""UPDATE balances SET source = CASE
                          WHEN account_id IN (SELECT account_id FROM sync_accounts WHERE account_id IS NOT NULL) THEN 'sync'
                          WHEN account_id IN (SELECT account_id FROM holdings) THEN 'holdings'
                          ELSE 'statement' END""")


def init(path: Path | None = None) -> None:
    from .categorize import DEFAULT_RULES

    with session(path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executemany(
            "INSERT OR IGNORE INTO categories(name, kind, essential) VALUES (?, ?, ?)",
            DEFAULT_CATEGORIES,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO rules(pattern, category, source) VALUES (?, ?, 'default')",
            DEFAULT_RULES,
        )
