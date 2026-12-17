"""Retirement plan: inputs, starting balances, and the spending baseline.

The projection itself runs in the browser (static/retire.js) so sliders recompute instantly.
This module supplies what the page starts from and stores what you set:

  * balances by tax treatment, from the same latest balances net worth uses
  * your spending from the app, split into a recurring baseline and large one-off purchases
  * saved inputs, and the summary the page last computed (so Ask Claude can discuss it)

Property is not counted as money to live on; mortgage payments are already inside your spending.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date

from . import analytics, networth

ONE_OFF_MIN = 5000  # a single purchase this large, from a merchant seen in only one month, is a one-off
HOME_CATEGORY = "Home"  # home improvement: projects come and go, so they get their own line

DEFAULTS = {
    "birth": None,                # YYYY-MM; defaults to someone aged 45
    "retire_age": 60,
    "end_age": 95,
    "spending": None,             # filled from your data
    "one_offs": None,             # home projects and big one-offs per year; filled from your data
    "retire_spend_change": 0,     # % change in spending once retired
    "mortgage": 0,                # yearly mortgage payment included in spending
    "mortgage_end": None,         # payoff year (blank = never)
    "health_pre65": 15000,        # health insurance from retirement until Medicare at 65
    "ss_at_67": 2000,             # monthly Social Security at full retirement age, today's dollars
    "ss_claim_age": 67,
    "work_income": None,          # yearly, before tax, until retirement; filled from your data
    "stock_pct": 70,
    "stock_real": 5.0,            # expected yearly return above inflation, %
    "stock_vol": 17.0,
    "bond_real": 1.5,
    "bond_vol": 6.0,
    "inflation": 2.5,
    "state_tax": 5.0,
    "gain_share": 50,             # % of a taxable-account withdrawal that's capital gain
    "success_target": 90,
}

BUCKET_OF_TREATMENT = {"pre_tax": "pre_tax", "roth": "roth", "hsa": "roth"}


def balances(conn: sqlite3.Connection) -> dict:
    """Money available to live on, by tax treatment. Property and debts are excluded."""
    out = {"cash": 0.0, "taxable": 0.0, "pre_tax": 0.0, "roth": 0.0}
    snap = networth.current(conn)
    for ln in snap.lines:
        if not ln.included or ln.value is None:
            continue
        if ln.group == "cash":
            out["cash"] += ln.value
        elif ln.type == "investment":
            out[BUCKET_OF_TREATMENT.get(ln.tax_treatment or "", "taxable")] += ln.value
    return {k: round(v, 2) for k, v in out.items()}


def spending_baseline(conn: sqlite3.Connection) -> dict:
    """Average spending over the last 12 complete months, split into everyday spending and
    home projects / big one-offs (the Home category, plus single purchases over $5,000 from a merchant
    seen in only one month), since those vary a lot from year to year."""
    months = analytics.complete_months(conn)[-12:]
    if not months:
        return {"months": 0, "monthly": 0.0, "baseline_annual": 0.0, "one_offs_annual": 0.0, "home_annual": 0.0,
                "income_annual": 0.0, "one_offs": []}
    n = len(months)
    totals = analytics.monthly_totals(conn, months)
    spent = sum(t["spending"] for t in totals)
    home = sum(analytics.category_by_month(conn, months).get(HOME_CATEGORY, {}).values())
    rows = conn.execute(
        f"""SELECT t.date, t.merchant, t.category, -t.amount AS amount {analytics.FROM}
            WHERE {analytics.SPEND_WHERE} AND -t.amount >= ? AND substr(t.date, 1, 7) BETWEEN ? AND ?
              AND COALESCE(t.category, '') != ?
              AND (SELECT COUNT(DISTINCT substr(x.date, 1, 7)) FROM transactions x
                   WHERE x.merchant = t.merchant AND x.amount < 0) = 1
            ORDER BY amount DESC""", (ONE_OFF_MIN, months[0], months[-1], HOME_CATEGORY)).fetchall()
    one_offs = [dict(r) for r in rows]
    other = sum(r["amount"] for r in one_offs)
    return {
        "months": n, "first": months[0], "last": months[-1],
        "monthly": round(spent / n, 2),
        "baseline_annual": round((spent - home - other) / n * 12, -2),
        "one_offs_annual": round((home + other) / n * 12, -2),
        "home_annual": round(home / n * 12, -2),
        "income_annual": round(sum(t["income"] for t in totals) / n * 12, -3),
        "one_offs": one_offs,
    }


def _state(conn: sqlite3.Connection, key: str) -> dict | None:
    r = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return json.loads(r[0]) if r and r[0] else None


def _set_state(conn: sqlite3.Connection, key: str, value: dict) -> None:
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value)))


def inputs(conn: sqlite3.Connection, baseline: dict | None = None) -> dict:
    baseline = baseline or spending_baseline(conn)
    merged = dict(DEFAULTS)
    merged["spending"] = baseline["baseline_annual"]
    merged["one_offs"] = baseline["one_offs_annual"]
    merged["birth"] = f"{date.today().year - 45}-01"
    merged["work_income"] = baseline.get("income_annual", 0)
    merged.update({k: v for k, v in (_state(conn, "retirement_inputs") or {}).items() if k in DEFAULTS})
    return merged


def save(conn: sqlite3.Connection, new_inputs: dict, summary: dict | None) -> None:
    clean = {k: v for k, v in new_inputs.items() if k in DEFAULTS}
    _set_state(conn, "retirement_inputs", clean)
    if summary is not None:
        summary = dict(summary, computed_on=date.today().isoformat())
        _set_state(conn, "retirement_summary", summary)


def summary_for_claude(conn: sqlite3.Connection) -> dict | None:
    saved = _state(conn, "retirement_summary")
    if not saved:
        return None
    return {"inputs": inputs(conn), "starting_balances": balances(conn), "results": saved}
