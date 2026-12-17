"""Deterministic "where could I cut back?" detectors. These run locally with no AI.

Each detector returns Insight objects with an estimated annual savings so the
list can be ranked by impact.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

from . import analytics

CADENCES = [  # (label, nominal days, tolerance days, periods per year)
    ("weekly", 7, 2, 52),
    ("biweekly", 14, 3, 26),
    ("monthly", 30, 5, 12),
    ("quarterly", 91, 10, 4),
    ("yearly", 365, 20, 1),
]
DISCRETIONARY_TRIM = 0.25  # "what if you cut this by a quarter"


@dataclass
class Insight:
    kind: str
    title: str
    detail: str
    annual_savings: float = 0.0
    severity: str = "info"  # info | warn | alert
    merchant: str | None = None
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Recurring:
    merchant: str
    category: str
    cadence: str
    typical_amount: float
    annual_cost: float
    occurrences: int
    last_date: str
    last_amount: float
    price_change: float | None  # last amount - previous typical, if it went up
    active: bool


def _outflows(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"""SELECT t.id, t.date, t.amount, t.merchant, COALESCE(t.category, 'Uncategorized') AS category,
                   COALESCE(c.essential, 0) AS essential, t.description
            {analytics.FROM}
            WHERE {analytics.SPEND_WHERE} AND t.amount < 0 AND t.date >= ?
            ORDER BY t.date""",
        (since,),
    ).fetchall()


def find_recurring(conn: sqlite3.Connection) -> list[Recurring]:
    rng = analytics.data_range(conn)
    if not rng:
        return []
    _, end = rng
    since = (end - timedelta(days=500)).isoformat()
    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in _outflows(conn, since):
        groups[r["merchant"]].append(r)

    found: list[Recurring] = []
    for merchant, rows in groups.items():
        if len(rows) < 2:
            continue
        # Cluster by amount so e.g. two different Apple subscriptions at one merchant can be found:
        # take the charges within 30% of the median amount.
        amounts = [-r["amount"] for r in rows]
        med = statistics.median(amounts)
        band = [r for r in rows if abs(-r["amount"] - med) <= max(0.30 * med, 1.0)]  # wide enough to keep price hikes
        if len(band) < 2 or band[-1]["category"] in ("Fees & Interest", "Transfer"):
            continue
        # A real subscription dominates its merchant's charges over the same span. This filters out
        # merchants you just use a lot (e.g. food delivery) whose amounts happen to line up.
        span = [r for r in rows if band[0]["date"] <= r["date"] <= band[-1]["date"]]
        if len(band) / len(span) < 0.6:
            continue
        dates = [date.fromisoformat(r["date"]) for r in band]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:]) if (b - a).days > 0]
        if not gaps:
            continue
        gap = statistics.median(gaps)
        for label, days, tol, per_year in CADENCES:
            if abs(gap - days) <= tol:
                # Need enough evidence: 3+ charges for short cadences, 2 for quarterly/yearly.
                min_n = 2 if days >= 90 else 3
                regular = sum(1 for g in gaps if abs(g - days) <= tol * 1.5)
                if len(band) < min_n or regular < max(1, len(gaps) * 0.6):
                    break
                band_amounts = [-r["amount"] for r in band]
                last = band_amounts[-1]
                # Compare against the most recent different amount so a hike several months ago still shows.
                prev = next((a for a in reversed(band_amounts) if abs(a - last) >= 0.01), last)
                change = round(last - prev, 2) if last > prev * 1.05 and last - prev >= 1 else None
                typical = last  # what you pay now
                active = (end - dates[-1]).days <= days + tol * 2
                found.append(Recurring(
                    merchant=merchant, category=band[-1]["category"], cadence=label,
                    typical_amount=round(typical, 2), annual_cost=round(typical * per_year, 2),
                    occurrences=len(band), last_date=dates[-1].isoformat(), last_amount=round(last, 2),
                    price_change=change, active=active,
                ))
                break
    # Rent/mortgage etc. are recurring but not really "cut-able" subscriptions; keep them, the UI shows category.
    return sorted(found, key=lambda r: -r.annual_cost)


def generate(conn: sqlite3.Connection) -> tuple[list[Insight], list[Recurring]]:
    rng = analytics.data_range(conn)
    if not rng:
        return [], []
    _, end = rng
    insights: list[Insight] = []
    recurring = find_recurring(conn)
    active = [r for r in recurring if r.active]

    # 1. Subscriptions & recurring discretionary charges
    essential_cats = {r[0] for r in conn.execute("SELECT name FROM categories WHERE essential = 1")}
    subs = [r for r in active if r.category not in essential_cats and r.category not in ("Transfer", "Income")]
    if subs:
        total = sum(r.annual_cost for r in subs)
        top = ", ".join(f"{r.merchant} (${r.typical_amount:,.2f}/{r.cadence.replace('ly', '') if r.cadence != 'biweekly' else '2wk'})" for r in subs[:5])
        insights.append(Insight(
            kind="subscriptions", severity="warn",
            title=f"{len(subs)} recurring non-essential charges cost ${total:,.0f}/year",
            detail=f"Review whether you still use each one: {top}{f', and {len(subs) - 5} more' if len(subs) > 5 else ''}. "
                   "Cancelling even the least-used third typically saves a meaningful amount.",
            annual_savings=round(total / 3, 2), data={"merchants": [r.merchant for r in subs]},
        ))

    # 2. Price increases on recurring charges
    for r in active:
        if r.price_change:
            per_year = dict((c[0], c[3]) for c in CADENCES)[r.cadence]
            insights.append(Insight(
                kind="price_increase", severity="warn", merchant=r.merchant,
                title=f"{r.merchant} went up ${r.price_change:,.2f} per charge",
                detail=f"Last charge was ${r.last_amount:,.2f} on {r.last_date}, up from about "
                       f"${r.last_amount - r.price_change:,.2f}. Ask for a retention offer, downgrade the plan, or shop competitors.",
                annual_savings=round(r.price_change * per_year, 2),
            ))

    # 3. Fees & interest: almost always avoidable
    since_year = (end - timedelta(days=365)).isoformat()
    fees = conn.execute(
        """SELECT merchant, description, SUM(-amount) AS total, COUNT(*) AS n FROM transactions
           WHERE amount < 0 AND date >= ? AND (category = 'Fees & Interest'
                 OR upper(description) LIKE '%INTEREST CHARGE%' OR upper(description) LIKE '%LATE FEE%'
                 OR upper(description) LIKE '%OVERDRAFT%' OR upper(description) LIKE '%FOREIGN TRANSACTION%'
                 OR upper(description) LIKE '%ANNUAL FEE%' OR upper(description) LIKE '%ATM FEE%'
                 OR upper(description) LIKE '%SERVICE FEE%' OR upper(description) LIKE '%MAINTENANCE FEE%')
           GROUP BY merchant ORDER BY total DESC""",
        (since_year,),
    ).fetchall()
    fee_total = sum(r["total"] for r in fees)
    if fee_total > 0:
        kinds = ", ".join(f"{r['merchant']} ${r['total']:,.0f}" for r in fees[:4])
        has_interest = any("INTEREST" in r["description"].upper() for r in fees)
        tip = ("Interest charges mean a card balance is carrying over: paying the statement balance in full, "
               "or moving it to a 0% balance-transfer card, removes this entirely. " if has_interest else "")
        insights.append(Insight(
            kind="fees", severity="alert",
            title=f"${fee_total:,.0f} in fees and interest over the last year",
            detail=f"{tip}Breakdown: {kinds}. Set up autopay for at least the minimum, use in-network ATMs, "
                   "and ask the bank to waive maintenance fees or switch to a no-fee account.",
            annual_savings=round(fee_total, 2),
        ))

    # 4. Possible duplicate charges (same merchant + amount within 2 days)
    dupes = conn.execute(
        """SELECT a.merchant, a.amount, a.date AS d1, b.date AS d2, a.account_id = b.account_id AS same_acct
           FROM transactions a JOIN transactions b
             ON a.merchant = b.merchant AND a.amount = b.amount AND a.id < b.id
            AND julianday(b.date) - julianday(a.date) BETWEEN 0 AND 2
           WHERE a.amount <= -15 AND a.date >= ? AND COALESCE(a.category, '') != 'Transfer'
             AND a.account_id NOT IN (SELECT id FROM accounts WHERE type = 'investment')
           ORDER BY a.date DESC LIMIT 10""",
        ((end - timedelta(days=120)).isoformat(),),
    ).fetchall()
    for d in dupes:
        insights.append(Insight(
            kind="duplicate", severity="warn", merchant=d["merchant"],
            title=f"Possible duplicate: {d['merchant']} ${-d['amount']:,.2f} on {d['d1']} and {d['d2']}",
            detail="Two identical charges close together. If it wasn't intentional, dispute one with your card issuer.",
            annual_savings=0.0,
        ))

    # 5. Category spikes: last complete month vs. the 3 before it
    months = analytics.complete_months(conn)
    if len(months) >= 4:
        last, prior = months[-1], months[-4:-1]
        cbm = analytics.category_by_month(conn, months[-4:])
        for category, vals in cbm.items():
            if category in ("Uncategorized",):
                continue
            base = statistics.mean(vals.get(m, 0.0) for m in prior)
            cur = vals.get(last, 0.0)
            if base > 0 and cur > base * 1.4 and cur - base >= 75:
                insights.append(Insight(
                    kind="spike", severity="info",
                    title=f"{category} jumped to ${cur:,.0f} in {last} (avg ${base:,.0f})",
                    detail=f"{category} spending was {cur / base - 1:.0%} above your 3-month average. "
                           "Worth checking whether this was a one-off or a new habit.",
                    annual_savings=0.0, data={"category": category, "month": last},
                ))

    # 6. Biggest discretionary categories: what a 25% trim is worth
    start12 = (end - timedelta(days=365)).isoformat()
    cats = analytics.by_category(conn, start12, end.isoformat())
    span_days = max(30, (end - max(analytics.data_range(conn)[0], date.fromisoformat(start12))).days)
    scale = 365 / span_days
    disc = [c for c in cats if not c["essential"] and c["category"] not in ("Uncategorized", "Fees & Interest", "Subscriptions")]
    for c in disc[:3]:
        annual = c["total"] * scale
        if annual < 300:
            continue
        merchants = analytics.top_merchants(conn, start12, end.isoformat(), limit=200)
        top = [m for m in merchants if m["category"] == c["category"]][:3]
        top_s = ", ".join(f"{m['merchant']} (${m['total'] * scale:,.0f}/yr)" for m in top)
        insights.append(Insight(
            kind="discretionary", severity="info",
            title=f"{c['category']}: ${annual:,.0f}/year. Trimming a quarter saves ${annual * DISCRETIONARY_TRIM:,.0f}",
            detail=f"Biggest contributors: {top_s}." + _category_tip(c["category"]),
            annual_savings=round(annual * DISCRETIONARY_TRIM, 2), data={"category": c["category"]},
        ))

    # 7. Idle cash: lots of money in checking vs. monthly spending
    totals = analytics.monthly_totals(conn, months[-6:]) if months else []
    avg_spend = statistics.mean(t["spending"] for t in totals) if totals else 0
    for b in analytics.latest_balances(conn):
        if b["type"] == "checking" and b["balance"] and avg_spend and b["balance"] > 3 * avg_spend and b["balance"] > 10000:
            excess = b["balance"] - 2 * avg_spend
            insights.append(Insight(
                kind="idle_cash", severity="info",
                title=f"${b['balance']:,.0f} sitting in {b['name']}",
                detail=f"That's over 3 months of spending in checking. Moving ~${excess:,.0f} to a high-yield savings "
                       "account (often ~4% APY) would earn interest instead of nothing.",
                annual_savings=round(excess * 0.035, 2),
            ))

    # 8. Uncategorized backlog (reduces accuracy of everything above)
    unc = conn.execute("SELECT COUNT(*), COALESCE(SUM(-amount), 0) FROM transactions WHERE category IS NULL AND amount < 0").fetchone()
    if unc[0]:
        insights.append(Insight(
            kind="uncategorized", severity="info",
            title=f"{unc[0]} transactions (${unc[1]:,.0f}) aren't categorized yet",
            detail="Categorize them (or let Claude do it) on the Transactions page so these numbers are complete.",
        ))

    order = {"alert": 0, "warn": 1, "info": 2}
    insights.sort(key=lambda i: (-i.annual_savings, order[i.severity]))
    return insights, recurring


def _category_tip(category: str) -> str:
    return {
        "Dining": " Delivery apps add 20–40% in fees and markup over the menu price. Cooking or picking up instead is the quickest win.",
        "Coffee": " A home setup pays for itself in a few weeks at this level.",
        "Shopping": " Try a 48-hour rule before non-essential purchases and unsubscribe from retailer emails.",
        "Entertainment": " Check for free alternatives via your library (Libby, Kanopy) and rotate streaming services instead of stacking them.",
        "Travel": " Booking further ahead, flexible dates, and card points can cut this substantially.",
        "Transportation": " Compare rideshare spend against a transit pass or consolidating trips.",
        "Home": " Batch purchases and check for price-matching.",
        "Personal Care": " Look at stretching appointment intervals or memberships with included services.",
    }.get(category, "")
