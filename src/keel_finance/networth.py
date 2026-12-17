"""Net worth: what you own minus what you owe, now and over time.

Values come from the `balances` table, which every source writes to: statement files (OFX ledger
balance), holdings files (sum of positions), bank sync (daily), and values you enter by hand for
things no feed covers (home, car, a 401(k) you update from its website, a mortgage).

Sign convention: credit cards and loans always count as debt (-abs(balance)), because banks and
files disagree on the sign of an amount owed. Everything else counts as stored.

History carries each account's latest value forward to each date. Before an account's first
recorded value, its earliest value is used, so adding an account (say, your home) doesn't show up
as a sudden jump in net worth.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, timedelta

LIABILITY_TYPES = {"credit_card", "loan"}
TAX_TREATMENTS = [("taxable", "Taxable brokerage"), ("pre_tax", "Pre-tax (401(k), traditional IRA)"),
                  ("roth", "Roth (Roth IRA / Roth 401(k))"), ("hsa", "HSA")]

# (key, label, is_debt), in display order
GROUPS = [
    ("cash", "Cash", False),
    ("investments", "Investments", False),
    ("retirement", "Retirement", False),
    ("property", "Property", False),
    ("other", "Other assets", False),
    ("cards", "Credit cards", True),
    ("loans", "Loans & mortgage", True),
]
GROUP_LABELS = {k: label for k, label, _ in GROUPS}
STALE_DAYS = {"manual": 90, "prices": 3}  # manual: remind after 90 days; live prices: 3; anything else: 45
DEFAULT_STALE_DAYS = 45


def group_of(acct_type: str, tax_treatment: str | None) -> str:
    if acct_type in ("checking", "savings"):
        return "cash"
    if acct_type == "investment":
        return "retirement" if tax_treatment in ("pre_tax", "roth", "hsa") else "investments"
    if acct_type == "property":
        return "property"
    if acct_type == "credit_card":
        return "cards"
    if acct_type == "loan":
        return "loans"
    return "other"


def signed(acct_type: str, balance: float) -> float:
    return -abs(balance) if acct_type in LIABILITY_TYPES else balance


@dataclass
class Line:
    id: int
    name: str
    institution: str | None
    type: str
    tax_treatment: str | None
    group: str
    value: float | None        # signed contribution; None = no value recorded yet
    as_of: str | None
    source: str | None
    included: bool
    stale: bool = False


@dataclass
class Snapshot:
    lines: list[Line]
    assets: float = 0.0
    debts: float = 0.0          # negative
    by_group: dict[str, float] = field(default_factory=dict)

    @property
    def net(self) -> float:
        return round(self.assets + self.debts, 2)

    @property
    def missing(self) -> list[Line]:
        return [ln for ln in self.lines if ln.included and ln.value is None]

    @property
    def stale(self) -> list[Line]:
        return [ln for ln in self.lines if ln.included and ln.stale]


def current(conn: sqlite3.Connection, today: date | None = None) -> Snapshot:
    today = today or date.today()
    rows = conn.execute(
        """SELECT a.id, a.name, a.institution, a.type, a.tax_treatment, a.in_net_worth, b.balance, b.as_of, b.source
           FROM accounts a
           LEFT JOIN balances b ON b.account_id = a.id AND b.as_of = (SELECT MAX(as_of) FROM balances WHERE account_id = a.id)
           ORDER BY a.name""").fetchall()
    snap = Snapshot(lines=[])
    for r in rows:
        group = group_of(r["type"], r["tax_treatment"])
        value = signed(r["type"], r["balance"]) if r["balance"] is not None else None
        stale = False
        if r["as_of"]:
            limit = STALE_DAYS.get(r["source"] or "", DEFAULT_STALE_DAYS)
            stale = (today - date.fromisoformat(r["as_of"][:10])).days > limit
        line = Line(r["id"], r["name"], r["institution"], r["type"], r["tax_treatment"], group, value,
                    r["as_of"], r["source"], bool(r["in_net_worth"]), stale)
        snap.lines.append(line)
        if line.included and value is not None:
            snap.by_group[group] = round(snap.by_group.get(group, 0.0) + value, 2)
            if value >= 0:
                snap.assets += value
            else:
                snap.debts += value
    snap.assets, snap.debts = round(snap.assets, 2), round(snap.debts, 2)
    order = {k: i for i, (k, _, _) in enumerate(GROUPS)}
    snap.lines.sort(key=lambda ln: (order[ln.group], -(abs(ln.value) if ln.value is not None else -1), ln.name))
    return snap


def history(conn: sqlite3.Connection, end: date | None = None, days: int | None = None) -> list[dict]:
    """Net worth, assets and debts at evenly spaced dates (daily up to ~4 months, else weekly)."""
    end = end or date.today()
    series: dict[int, tuple[str, list[str], list[float]]] = {}
    for r in conn.execute(
            """SELECT a.id, a.type, b.as_of, b.balance FROM balances b JOIN accounts a ON a.id = b.account_id
               WHERE a.in_net_worth = 1 ORDER BY a.id, b.as_of"""):
        _, dates, values = series.setdefault(r["id"], (r["type"], [], []))
        dates.append(r["as_of"][:10])
        values.append(signed(r["type"], r["balance"]))
    if not series:
        return []
    first = min(date.fromisoformat(d[0]) for _, d, _ in series.values())
    start = max(first, end - timedelta(days=days)) if days else first
    span = (end - start).days
    step = 1 if span <= 120 else 7
    points = []
    d = start
    while True:
        iso = d.isoformat()
        assets = debts = 0.0
        for _, dates, values in series.values():
            i = bisect_right(dates, iso) - 1
            v = values[max(i, 0)]  # before the first value, use the first value
            if v >= 0:
                assets += v
            else:
                debts += v
        points.append({"date": iso, "net": round(assets + debts, 2), "assets": round(assets, 2), "debts": round(debts, 2)})
        if d >= end:
            break
        d = min(d + timedelta(days=step), end)
    return points


def change(points: list[dict], days: int) -> float | None:
    """Change in net worth over the last `days`, if history reaches back that far."""
    if len(points) < 2:
        return None
    end = date.fromisoformat(points[-1]["date"])
    target = (end - timedelta(days=days)).isoformat()
    if points[0]["date"] > target:
        return None
    past = next(p for p in reversed(points) if p["date"] <= target)
    return round(points[-1]["net"] - past["net"], 2)


def set_value(conn: sqlite3.Connection, account_id: int, amount: float, as_of: date | None = None) -> None:
    """Record a value you entered. For debts, enter the amount owed; it's stored as negative."""
    acct = conn.execute("SELECT type FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if acct is None:
        raise ValueError("Unknown account.")
    value = -abs(amount) if acct["type"] in LIABILITY_TYPES else amount
    conn.execute("INSERT OR REPLACE INTO balances(account_id, as_of, balance, source) VALUES (?, ?, ?, 'manual')",
                 (account_id, (as_of or date.today()).isoformat(), value))


def summary_for_claude(conn: sqlite3.Connection) -> dict:
    snap = current(conn)
    pts = history(conn)
    monthly = {}
    for p in pts:
        monthly[p["date"][:7]] = p["net"]  # last point in each month
    return {
        "net_worth": snap.net, "assets": snap.assets, "debts": snap.debts,
        "by_group": {GROUP_LABELS[k]: v for k, v in snap.by_group.items()},
        "accounts": [{"name": ln.name, "group": GROUP_LABELS[ln.group], "value": ln.value, "as_of": ln.as_of,
                      "source": ln.source, "tax_treatment": ln.tax_treatment}
                     for ln in snap.lines if ln.included],
        "no_value_recorded": [ln.name for ln in snap.missing],
        "month_end_net_worth": dict(list(monthly.items())[-13:]),
    }
