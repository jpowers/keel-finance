"""Crypto wallets valued from coin quantities you enter and live prices.

Prices come from Coinbase's public exchange-rate list (no account or key). The app downloads the
whole list in one request, so the price service never learns which coins you hold or how much.

Each refresh writes a holdings snapshot (symbol, quantity, price, value) and a balance for today,
so the wallet shows up in net worth, its history, and the Accounts page like any investment.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from datetime import date, datetime, timezone

import httpx

from . import db

log = logging.getLogger(__name__)

RATES_URL = "https://api.coinbase.com/v2/exchange-rates"
REFRESH_MINUTES = 60
_transport: httpx.BaseTransport | None = None  # tests swap in httpx.MockTransport


class PriceError(Exception):
    """Shown to the user."""


def fetch_prices() -> dict[str, float]:
    """USD price for every symbol Coinbase lists."""
    try:
        with httpx.Client(timeout=30, transport=_transport) as client:
            resp = client.get(RATES_URL, params={"currency": "USD"})
            resp.raise_for_status()
            rates = resp.json()["data"]["rates"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise PriceError(f"Couldn't get prices from Coinbase: {e}")
    prices = {}
    for symbol, rate in rates.items():
        try:
            r = float(rate)
        except (TypeError, ValueError):
            continue
        if r > 0:
            prices[symbol.upper()] = 1 / r  # rates are coins per dollar
    return prices


def normalize_symbol(symbol: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", symbol.upper())


# ---------------------------------------------------------------------- state

def _set_state(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))


def _get_state(conn: sqlite3.Connection, key: str) -> str | None:
    r = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return r[0] if r else None


def wallets(conn: sqlite3.Connection) -> list[dict]:
    """Each tracked wallet with its coins as of the last refresh."""
    out = []
    for a in conn.execute("SELECT id, name FROM accounts WHERE tracks_prices = 1 ORDER BY name"):
        latest = {h["symbol"]: h for h in conn.execute(
            """SELECT symbol, price, value FROM holdings WHERE account_id = ?
               AND as_of = (SELECT MAX(as_of) FROM holdings WHERE account_id = ?)""", (a["id"], a["id"]))}
        coins = []
        for c in conn.execute("SELECT symbol, quantity FROM coin_holdings WHERE account_id = ? ORDER BY symbol", (a["id"],)):
            h = latest.get(c["symbol"])
            coins.append({"symbol": c["symbol"], "quantity": c["quantity"],
                          "price": h["price"] if h else None, "value": h["value"] if h else None})
        coins.sort(key=lambda c: -(c["value"] or 0))
        out.append({"id": a["id"], "name": a["name"], "coins": coins,
                    "value": round(sum(c["value"] or 0 for c in coins), 2)})
    return out


def status(conn: sqlite3.Connection) -> dict:
    return {"refreshed_at": _get_state(conn, "prices_refreshed_at"), "error": _get_state(conn, "prices_error")}


# ---------------------------------------------------------------------- actions

def refresh(conn: sqlite3.Connection, prices: dict[str, float] | None = None) -> int:
    """Revalue every wallet at current prices. Returns the number of wallets updated."""
    accounts = [r[0] for r in conn.execute("SELECT id FROM accounts WHERE tracks_prices = 1")]
    if not accounts:
        return 0
    try:
        prices = prices if prices is not None else fetch_prices()
    except PriceError as e:
        _set_state(conn, "prices_error", str(e))
        raise
    today = date.today().isoformat()
    missing = []
    for acct in accounts:
        coins = conn.execute("SELECT symbol, quantity FROM coin_holdings WHERE account_id = ?", (acct,)).fetchall()
        conn.execute("DELETE FROM holdings WHERE account_id = ? AND as_of = ?", (acct, today))
        total = 0.0
        for c in coins:
            price = prices.get(c["symbol"])
            if price is None:
                missing.append(c["symbol"])
                continue
            value = round(c["quantity"] * price, 2)
            total += value
            conn.execute(
                "INSERT INTO holdings(account_id, as_of, symbol, name, quantity, price, value) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (acct, today, c["symbol"], c["symbol"], c["quantity"], price, value))
        conn.execute("INSERT OR REPLACE INTO balances(account_id, as_of, balance, source) VALUES (?, ?, ?, 'prices')",
                     (acct, today, round(total, 2)))
    _set_state(conn, "prices_refreshed_at", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    _set_state(conn, "prices_error", f"No price found for {', '.join(sorted(set(missing)))}." if missing else None)
    return len(accounts)


def add_wallet(conn: sqlite3.Connection, name: str) -> int:
    name = name.strip()
    if not name:
        raise PriceError("Give the wallet a name, like Ledger.")
    if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone():
        raise PriceError(f"You already have an account named {name}.")
    return conn.execute("INSERT INTO accounts(name, type, tax_treatment, tracks_prices) VALUES (?, 'investment', 'taxable', 1)",
                        (name,)).lastrowid


def set_coin(conn: sqlite3.Connection, account_id: int, symbol: str, quantity: float,
             prices: dict[str, float] | None = None) -> None:
    """Add or change a coin (quantity 0 removes it), then revalue."""
    symbol = normalize_symbol(symbol)
    if not conn.execute("SELECT 1 FROM accounts WHERE id = ? AND tracks_prices = 1", (account_id,)).fetchone():
        raise PriceError("Unknown wallet.")
    if not symbol:
        raise PriceError("Enter a coin symbol, like BTC or ETH.")
    if quantity < 0:
        raise PriceError("Quantity can't be negative.")
    if quantity == 0:
        conn.execute("DELETE FROM coin_holdings WHERE account_id = ? AND symbol = ?", (account_id, symbol))
    else:
        prices = prices if prices is not None else fetch_prices()
        if symbol not in prices:
            raise PriceError(f"Coinbase doesn't list a price for {symbol}. Check the symbol (BTC, ETH, SOL…).")
        conn.execute("""INSERT INTO coin_holdings(account_id, symbol, quantity) VALUES (?, ?, ?)
                        ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity""",
                     (account_id, symbol, quantity))
    refresh(conn, prices)


# ---------------------------------------------------------------------- background

def due(conn: sqlite3.Connection) -> bool:
    if not conn.execute("SELECT 1 FROM coin_holdings LIMIT 1").fetchone():
        return False
    last = _get_state(conn, "prices_refreshed_at")
    if not last:
        return True
    age = datetime.now(timezone.utc) - datetime.fromisoformat(last).replace(tzinfo=timezone.utc)
    return age.total_seconds() >= REFRESH_MINUTES * 60


def _refresh_if_due() -> None:
    with db.session() as conn:
        if due(conn):
            try:
                refresh(conn)
            except PriceError as e:
                log.warning("Crypto prices: %s", e)


async def background_loop(check_every: float = 300) -> None:
    """While the app runs, revalue wallets about once an hour."""
    await asyncio.sleep(5)
    while True:
        try:
            await asyncio.to_thread(_refresh_if_due)
        except Exception:
            log.exception("Crypto price refresh failed")
        await asyncio.sleep(check_every)
