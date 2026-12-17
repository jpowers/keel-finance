"""Spending aggregates used by the dashboard, insights, and the Claude analysis.

Conventions:
  * spending = money out in expense categories (refunds in those categories net against it),
    plus uncategorized money out. Transfers (card payments, moves to savings/brokerage) are excluded
    so a credit-card purchase isn't counted twice.
  * income = money in, in income categories.
  * nothing inside investment accounts counts as spending or income: buying a fund isn't spending, and
    dividends are investment returns (category "Dividends & Interest"), shown separately.
"""

from __future__ import annotations

import sqlite3
from datetime import date

SPEND_WHERE = "(acct.type != 'investment' AND ((c.kind = 'expense') OR (t.category IS NULL AND t.amount < 0)))"
INCOME_WHERE = "(acct.type != 'investment' AND c.kind = 'income')"
FROM = "FROM transactions t JOIN accounts acct ON acct.id = t.account_id LEFT JOIN categories c ON c.name = t.category"


def month_key(d: date) -> str:
    return d.strftime("%Y-%m")


def data_range(conn: sqlite3.Connection) -> tuple[date, date] | None:
    r = conn.execute("SELECT MIN(date), MAX(date) FROM transactions").fetchone()
    if not r or r[0] is None:
        return None
    return date.fromisoformat(r[0]), date.fromisoformat(r[1])


def months_back(end: date, n: int) -> list[str]:
    """The n calendar months ending with end's month, oldest first."""
    y, m = end.year, end.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def complete_months(conn: sqlite3.Connection) -> list[str]:
    """Months that are fully covered by the data (first and last month are often partial)."""
    rng = data_range(conn)
    if not rng:
        return []
    start, end = rng
    months = [r[0] for r in conn.execute("SELECT DISTINCT substr(date, 1, 7) FROM transactions ORDER BY 1")]
    if start.day > 3 and months:
        months = months[1:]
    # Treat the last month as complete only if data reaches its last few days.
    if months and end.day < 25 and months[-1] == month_key(end):
        months = months[:-1]
    return months


def monthly_totals(conn: sqlite3.Connection, months: list[str]) -> list[dict]:
    if not months:
        return []
    q = f"""
        SELECT substr(t.date, 1, 7) AS month,
               ROUND(SUM(CASE WHEN {SPEND_WHERE} THEN -t.amount ELSE 0 END), 2) AS spending,
               ROUND(SUM(CASE WHEN {INCOME_WHERE} THEN t.amount ELSE 0 END), 2) AS income
        {FROM}
        WHERE substr(t.date, 1, 7) BETWEEN ? AND ?
        GROUP BY month
    """
    rows = {r["month"]: dict(r) for r in conn.execute(q, (months[0], months[-1]))}
    return [rows.get(m, {"month": m, "spending": 0.0, "income": 0.0}) for m in months]


def by_category(conn: sqlite3.Connection, start: str, end: str) -> list[dict]:
    """Spending per category between two ISO dates (inclusive)."""
    q = f"""
        SELECT COALESCE(t.category, 'Uncategorized') AS category, COALESCE(c.essential, 0) AS essential,
               ROUND(SUM(-t.amount), 2) AS total, COUNT(*) AS count
        {FROM}
        WHERE {SPEND_WHERE} AND t.date BETWEEN ? AND ?
        GROUP BY 1 HAVING total > 0 ORDER BY total DESC
    """
    return [dict(r) for r in conn.execute(q, (start, end))]


def category_by_month(conn: sqlite3.Connection, months: list[str]) -> dict[str, dict[str, float]]:
    if not months:
        return {}
    q = f"""
        SELECT COALESCE(t.category, 'Uncategorized') AS category, substr(t.date, 1, 7) AS month,
               SUM(-t.amount) AS total
        {FROM}
        WHERE {SPEND_WHERE} AND substr(t.date, 1, 7) BETWEEN ? AND ?
        GROUP BY 1, 2
    """
    out: dict[str, dict[str, float]] = {}
    for r in conn.execute(q, (months[0], months[-1])):
        out.setdefault(r["category"], {})[r["month"]] = round(r["total"], 2)
    return out


def top_merchants(conn: sqlite3.Connection, start: str, end: str, limit: int = 15) -> list[dict]:
    q = f"""
        SELECT t.merchant, COALESCE(t.category, 'Uncategorized') AS category, COALESCE(c.essential, 0) AS essential,
               ROUND(SUM(-t.amount), 2) AS total, COUNT(*) AS count
        {FROM}
        WHERE {SPEND_WHERE} AND t.date BETWEEN ? AND ?
        GROUP BY t.merchant HAVING total > 0 ORDER BY total DESC LIMIT ?
    """
    return [dict(r) for r in conn.execute(q, (start, end, limit))]


def latest_balances(conn: sqlite3.Connection) -> list[dict]:
    q = """
        SELECT a.id, a.name, a.type, a.institution, b.balance, b.as_of
        FROM accounts a
        LEFT JOIN balances b ON b.account_id = a.id
             AND b.as_of = (SELECT MAX(as_of) FROM balances WHERE account_id = a.id)
        ORDER BY a.type, a.name
    """
    return [dict(r) for r in conn.execute(q)]


def investment_returns(conn: sqlite3.Connection, since: str) -> dict[int, float]:
    """Dividends & interest per investment account since an ISO date."""
    return {r[0]: round(r[1], 2) for r in conn.execute(
        """SELECT t.account_id, SUM(t.amount) FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.type = 'investment' AND t.category = 'Dividends & Interest' AND t.date >= ? GROUP BY 1""", (since,))}
