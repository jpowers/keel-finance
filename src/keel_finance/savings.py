"""Savings tracker: money you didn't spend, moved into savings goals.

Ways to earn savings toward a goal:
  * cancel      A recurring charge you cancelled. Each time it would have been charged and wasn't
                (verified against your imported statements), its amount is credited. If the
                merchant charges you again, crediting stops and the rule is flagged.
  * spend_less  A category you're cutting back on. For every complete month from the start month,
                whatever you spent below your usual amount (frozen when you start) is credited.
  * entries     One-off "I skipped it" amounts or manual adjustments.

"Ready to move" = earned - transferred. Transfers are recognized from imported statements
(auto-matched when the amount is exact, otherwise you assign them) or marked by hand.
"""

from __future__ import annotations

import calendar
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import analytics, dates

# cadence -> (step, unit, grace days before a missing charge counts as skipped, charges per year)
CADENCES = {
    "weekly": (7, "days", 2, 52),
    "biweekly": (14, "days", 3, 26),
    "monthly": (1, "months", 5, 12),
    "quarterly": (3, "months", 10, 4),
    "yearly": (12, "months", 20, 1),
}
# Card payments are transfers too, but never savings.
CARD_PAYMENT_RE = re.compile(r"AUTOPAY|PAYMENT|CRD|CREDIT CARD|CARDMEMBER|EPAY", re.I)
CENT = 0.005


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def nth_charge(last: date, cadence: str, k: int) -> date:
    step, unit, _, _ = CADENCES[cadence]
    return last + timedelta(days=step * k) if unit == "days" else add_months(last, step * k)


def monthly_equivalent(amount: float, cadence: str) -> float:
    return amount * CADENCES[cadence][3] / 12


def month_end(month: str) -> date:
    y, m = map(int, month.split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])


@dataclass
class Earned:
    date: date
    amount: float
    label: str
    goal_id: int = 0


@dataclass
class RuleStatus:
    rule: sqlite3.Row
    status: str        # watching | confirmed | charged_again | waiting | earning | ended
    detail: str
    items: list[Earned]

    @property
    def total(self) -> float:
        return round(sum(i.amount for i in self.items), 2)

    @property
    def title(self) -> str:
        r = self.rule
        if r["kind"] == "cancel":
            return f"Cancelled {r['merchant']} (${r['amount']:,.2f} {r['cadence']})"
        return f"Spend less on {r['category']} (usually ${r['amount']:,.0f}/mo)"


@dataclass
class GoalSummary:
    goal: sqlite3.Row
    rules: list[RuleStatus]
    entries: list[sqlite3.Row]
    allocations: list[sqlite3.Row]
    items: list[Earned] = field(default_factory=list)  # every earned item (rules + entries), dated

    @property
    def id(self) -> int:
        return self.goal["id"]

    @property
    def earned(self) -> float:
        return round(sum(i.amount for i in self.items), 2)

    @property
    def transferred(self) -> float:
        return round(sum(a["amount"] for a in self.allocations), 2)

    @property
    def pending(self) -> float:
        return round(max(0.0, self.earned - self.transferred), 2)

    @property
    def balance(self) -> float:
        return round(self.goal["starting"] + self.transferred, 2)

    @property
    def progress(self) -> float | None:
        t = self.goal["target"]
        return min(1.0, self.balance / t) if t else None

    def pending_at(self, cutoff: date, as_of: date) -> float:
        """What was 'ready to move' if earnings up to `cutoff` were known, net of transfers up to `as_of`."""
        earned = sum(i.amount for i in self.items if i.date <= cutoff)
        moved = sum(a["amount"] for a in self.allocations if a["date"] <= as_of.isoformat())
        return round(earned - moved, 2)


# ---------------------------------------------------------------- rule evaluation

def evaluate(conn: sqlite3.Connection, rule: sqlite3.Row) -> RuleStatus:
    ended = _d(rule["ended_at"])
    return _eval_cancel(conn, rule, ended) if rule["kind"] == "cancel" else _eval_spend_less(conn, rule, ended)


def _eval_cancel(conn: sqlite3.Connection, rule: sqlite3.Row, ended: date | None) -> RuleStatus:
    merchant, cadence, amount = rule["merchant"], rule["cadence"], rule["amount"]
    last = _d(rule["last_charge"])
    grace = CADENCES[cadence][2]
    # Only trust dates covered by statements from the account(s) this merchant billed.
    data_end = _d(conn.execute(
        "SELECT MAX(date) FROM transactions WHERE account_id IN (SELECT DISTINCT account_id FROM transactions WHERE merchant = ?)",
        (merchant,)).fetchone()[0]) or last
    again = _d(conn.execute("SELECT MIN(date) FROM transactions WHERE merchant = ? AND amount < 0 AND date > ?",
                            (merchant, last.isoformat())).fetchone()[0])
    stop = min(x for x in (data_end - timedelta(days=grace), ended, again and again - timedelta(days=1)) if x)
    items, k = [], 1
    while (due := nth_charge(last, cadence, k)) <= stop:
        items.append(Earned(due, amount, f"{merchant}: skipped charge due {dates.day(due)}", rule["goal_id"]))
        k += 1
    nxt = nth_charge(last, cadence, k)
    if again:
        status, detail = "charged_again", f"{merchant} charged you again on {dates.day_year(again)}. Check that the cancellation went through."
    elif ended:
        status, detail = "ended", f"Stopped tracking on {dates.day_year(ended)}."
    elif items:
        status, detail = "confirmed", f"No charge since {dates.day(last)}. Next skipped charge due {dates.day(nxt)}."
    else:
        status, detail = "watching", (f"Waiting to confirm: the next charge was due {dates.day(nxt)}. "
                                      f"Import statements through {dates.day(nxt + timedelta(days=grace))} to verify.")
    return RuleStatus(rule, status, detail, items)


def _eval_spend_less(conn: sqlite3.Connection, rule: sqlite3.Row, ended: date | None) -> RuleStatus:
    usual, category, start = rule["amount"], rule["category"], rule["start_month"]
    end_month = ended.strftime("%Y-%m") if ended else None
    months = [m for m in analytics.complete_months(conn) if m >= start and (end_month is None or m <= end_month)]
    spent = analytics.category_by_month(conn, months).get(category, {}) if months else {}
    items = []
    for m in months:
        actual = spent.get(m, 0.0)
        if usual - actual > CENT:
            items.append(Earned(month_end(m), round(usual - actual, 2),
                                f"{category} {m}: spent ${actual:,.0f} vs usual ${usual:,.0f}", rule["goal_id"]))
    if ended:
        status, detail = "ended", f"Stopped tracking on {dates.day_year(ended)}."
    elif not months:
        status, detail = "waiting", f"Counting starts with {month_end(start):%B %Y}. Import that whole month to see results."
    else:
        under = len(items)
        status, detail = "earning", f"Under your usual amount in {under} of {len(months)} month(s) so far."
    return RuleStatus(rule, status, detail, items)


# ---------------------------------------------------------------- summaries

def summaries(conn: sqlite3.Connection) -> list[GoalSummary]:
    out = []
    for g in conn.execute("SELECT * FROM savings_goals ORDER BY created_at, id").fetchall():
        rules = [evaluate(conn, r) for r in conn.execute(
            "SELECT * FROM savings_rules WHERE goal_id = ? ORDER BY ended_at IS NOT NULL, created_at, id", (g["id"],))]
        entries = conn.execute("SELECT * FROM savings_entries WHERE goal_id = ? ORDER BY date DESC, id DESC", (g["id"],)).fetchall()
        allocs = conn.execute(
            """SELECT s.*, t.description, t.merchant, a.name AS account_name FROM savings_allocations s
               LEFT JOIN transactions t ON t.id = s.transaction_id LEFT JOIN accounts a ON a.id = t.account_id
               WHERE s.goal_id = ? ORDER BY s.date DESC, s.id DESC""", (g["id"],)).fetchall()
        s = GoalSummary(g, rules, entries, allocs)
        s.items = sorted([i for r in rules for i in r.items] +
                         [Earned(date.fromisoformat(e["date"]), e["amount"], e["note"] or "Logged savings", g["id"]) for e in entries],
                         key=lambda i: i.date)
        out.append(s)
    return out


def total_pending(conn: sqlite3.Connection) -> float:
    if not conn.execute("SELECT 1 FROM savings_goals LIMIT 1").fetchone():
        return 0.0
    return round(sum(s.pending for s in summaries(conn)), 2)


# ---------------------------------------------------------------- transfers

def candidates(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Unassigned transfers that look like they could be savings contributions."""
    first_goal = conn.execute("SELECT MIN(created_at) FROM savings_goals").fetchone()[0]
    if not first_goal:
        return []
    dest = {r[0] for r in conn.execute("SELECT account_id FROM savings_goals WHERE account_id IS NOT NULL")}
    since = (date.fromisoformat(first_goal) - timedelta(days=45)).isoformat()
    rows = conn.execute(
        """SELECT t.*, a.name AS account_name, a.type AS account_type FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.category = 'Transfer' AND t.date >= ?
             AND t.id NOT IN (SELECT transaction_id FROM savings_allocations WHERE transaction_id IS NOT NULL)
             AND t.id NOT IN (SELECT transaction_id FROM savings_dismissed)
           ORDER BY t.date""", (since,)).fetchall()
    out = []
    for t in rows:
        if t["amount"] > 0 and t["account_id"] in dest:
            out.append(t)                      # money arriving in a goal's savings account
        elif t["amount"] < 0 and t["account_type"] in ("checking", "other") and not CARD_PAYMENT_RE.search(t["description"]):
            out.append(t)                      # money leaving checking for somewhere else
    return out


def _allocate(conn: sqlite3.Connection, txn: sqlite3.Row, split: dict[int, float], auto: bool) -> None:
    for goal_id, amount in split.items():
        if amount > CENT:
            conn.execute("INSERT INTO savings_allocations(goal_id, transaction_id, date, amount, auto) VALUES (?, ?, ?, ?, ?)",
                         (goal_id, txn["id"], txn["date"], round(amount, 2), int(auto)))
    # The same transfer often shows up on both sides (out of checking, into savings). Don't suggest the twin.
    lo, hi = (date.fromisoformat(txn["date"]) - timedelta(days=4)).isoformat(), (date.fromisoformat(txn["date"]) + timedelta(days=4)).isoformat()
    for (twin,) in conn.execute(
            "SELECT id FROM transactions WHERE account_id != ? AND ABS(amount + ?) < 0.005 AND date BETWEEN ? AND ?",
            (txn["account_id"], txn["amount"], lo, hi)):
        conn.execute("INSERT OR IGNORE INTO savings_dismissed(transaction_id) VALUES (?)", (twin,))


def _split_by_pending(goals: list[GoalSummary], amount: float, cutoff: date | None = None, as_of: date | None = None) -> dict[int, float]:
    pend = {g.id: (g.pending_at(cutoff, as_of) if cutoff else g.pending) for g in goals}
    pend = {k: v for k, v in pend.items() if v > CENT}
    total = sum(pend.values())
    if not total:
        return {}
    split = {k: round(amount * v / total, 2) for k, v in pend.items()}
    first = next(iter(split))
    split[first] = round(split[first] + amount - sum(split.values()), 2)  # rounding remainder
    return split


def auto_match(conn: sqlite3.Connection) -> int:
    """Assign transfers whose amount exactly equals what one goal (or all goals together) had ready to move."""
    if not conn.execute("SELECT 1 FROM savings_goals LIMIT 1").fetchone():
        return 0
    matched = 0
    for txn in candidates(conn):
        goals = summaries(conn)
        amount, when = abs(txn["amount"]), date.fromisoformat(txn["date"])
        # The amount you saw depended on how much data was imported then, so try each point in time.
        cutoffs = sorted({i.date for g in goals for i in g.items if i.date <= when}, reverse=True)
        for cutoff in cutoffs:
            pend = {g.id: g.pending_at(cutoff, when) for g in goals}
            exact = [gid for gid, p in pend.items() if p > CENT and abs(p - amount) < CENT * 2]
            positive = [p for p in pend.values() if p > CENT]
            if len(exact) == 1:
                _allocate(conn, txn, {exact[0]: amount}, auto=True)
            elif len(positive) > 1 and abs(sum(positive) - amount) < CENT * 2:
                _allocate(conn, txn, _split_by_pending(goals, amount, cutoff, when), auto=True)
            else:
                continue
            matched += 1
            break
    return matched


def assign(conn: sqlite3.Connection, txn_id: int, goal: str) -> str | None:
    """goal is a goal id, or 'split' to divide by what each goal has ready. Returns an error message or None."""
    txn = conn.execute("SELECT * FROM transactions WHERE id = ?", (txn_id,)).fetchone()
    if txn is None:
        return "Transaction not found."
    amount = abs(txn["amount"])
    conn.execute("DELETE FROM savings_allocations WHERE transaction_id = ?", (txn_id,))
    if goal == "split":
        split = _split_by_pending(summaries(conn), amount)
        if not split:
            return "No goal has money ready to move, so there's nothing to split by. Pick a goal instead."
    else:
        split = {int(goal): amount}
    _allocate(conn, txn, split, auto=False)
    return None


def unassign(conn: sqlite3.Connection, txn_id: int) -> None:
    conn.execute("DELETE FROM savings_allocations WHERE transaction_id = ?", (txn_id,))


def dismiss(conn: sqlite3.Connection, txn_id: int) -> None:
    conn.execute("INSERT OR IGNORE INTO savings_dismissed(transaction_id) VALUES (?)", (txn_id,))


def mark_moved(conn: sqlite3.Connection, goal_id: int, amount: float, when: date | None = None) -> None:
    conn.execute("INSERT INTO savings_allocations(goal_id, transaction_id, date, amount, auto) VALUES (?, NULL, ?, ?, 0)",
                 (goal_id, (when or date.today()).isoformat(), round(amount, 2)))


# ---------------------------------------------------------------- creating rules

def add_cancel_rule(conn: sqlite3.Connection, goal_id: int, merchant: str) -> str | None:
    from . import insights

    rec = next((r for r in insights.find_recurring(conn) if r.merchant == merchant), None)
    if rec is None:
        return f"Couldn't find a recurring charge from {merchant}."
    if conn.execute("SELECT 1 FROM savings_rules WHERE kind = 'cancel' AND merchant = ? AND ended_at IS NULL", (merchant,)).fetchone():
        return f"{merchant} is already being tracked."
    conn.execute("INSERT INTO savings_rules(goal_id, kind, merchant, cadence, last_charge, amount) VALUES (?, 'cancel', ?, ?, ?, ?)",
                 (goal_id, merchant, rec.cadence, rec.last_date, rec.last_amount))
    return None


def usual_spend(conn: sqlite3.Connection, months: int = 3) -> dict[str, float]:
    """Average monthly spend per category over the last few complete months."""
    recent = analytics.complete_months(conn)[-months:]
    if not recent:
        return {}
    by_cat = analytics.category_by_month(conn, recent)
    return {c: round(sum(v.values()) / len(recent), 2) for c, v in by_cat.items()}


def add_spend_less_rule(conn: sqlite3.Connection, goal_id: int, category: str, usual: float | None,
                        start_month: str | None = None) -> str | None:
    usual = usual if usual is not None else usual_spend(conn).get(category)
    if not usual or usual <= 0:
        return f"Enter your usual monthly spending on {category}."
    if conn.execute("SELECT 1 FROM savings_rules WHERE kind = 'spend_less' AND category = ? AND ended_at IS NULL", (category,)).fetchone():
        return f"{category} is already being tracked."
    conn.execute("INSERT INTO savings_rules(goal_id, kind, category, start_month, amount) VALUES (?, 'spend_less', ?, ?, ?)",
                 (goal_id, category, start_month or date.today().strftime("%Y-%m"), round(usual, 2)))
    return None


# ---------------------------------------------------------------- "didn't buy it"

SKIP_GOAL = "Invest what I skip"
SKIP_MIN, SKIP_MAX = 5, 100   # presets come from everyday purchases in this range (not tolls, not big buys)
NOT_SKIPPABLE = ("Fees & Interest", "Subscriptions", "Other", "Cash & ATM")  # subscriptions have their own tracker


def skip_goal(conn: sqlite3.Connection, create: bool = False) -> sqlite3.Row | None:
    """The goal "didn't buy it" entries go to. Created on first use, pointed at the taxable brokerage account you
    deposit into most (then the largest), so deposits into it are recognized as investing what you skipped.
    Change it with the goal's Edit on the Savings page."""
    g = conn.execute("SELECT * FROM savings_goals WHERE name = ?", (SKIP_GOAL,)).fetchone()
    if g or not create:
        return g
    acct = conn.execute(
        """SELECT a.id FROM accounts a WHERE a.type = 'investment' AND COALESCE(a.tax_treatment, 'taxable') = 'taxable'
             AND a.tracks_prices = 0 AND a.in_net_worth = 1
           ORDER BY (SELECT COUNT(*) FROM transactions t WHERE t.account_id = a.id AND t.category = 'Transfer'
                     AND t.amount > 0 AND t.date >= date('now', '-1 year')) DESC,
                    (SELECT balance FROM balances b WHERE b.account_id = a.id ORDER BY as_of DESC LIMIT 1) DESC LIMIT 1""").fetchone()
    conn.execute("INSERT INTO savings_goals(name, account_id) VALUES (?, ?)", (SKIP_GOAL, acct[0] if acct else None))
    return skip_goal(conn)


def log_skip(conn: sqlite3.Connection, amount: float, note: str | None, when: date | None = None) -> None:
    if amount <= 0:
        raise ValueError("Enter an amount above zero.")
    when = when or date.today()
    if when > date.today():
        raise ValueError("That date is in the future.")
    goal = skip_goal(conn, create=True)
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount, note) VALUES (?, ?, ?, ?)",
                 (goal["id"], when.isoformat(), round(amount, 2), (note or "").strip() or None))


def skip_presets(conn: sqlite3.Connection, limit: int = 6) -> list[dict]:
    """One-tap buttons: what you buy often and could pass on (from the last 90 days, at your typical price),
    then things you've logged before."""
    rows = conn.execute(
        f"""SELECT t.category, t.merchant, -t.amount AS amount {analytics.FROM}
            WHERE {analytics.SPEND_WHERE} AND c.essential = 0 AND t.category NOT LIKE 'Home%'
              AND t.category NOT IN ({','.join('?' * len(NOT_SKIPPABLE))})
              AND -t.amount BETWEEN ? AND ? AND t.date >= date('now', '-90 day')""", (*NOT_SKIPPABLE, SKIP_MIN, SKIP_MAX)).fetchall()
    by_cat: dict[str, list] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r)
    presets = []
    for cat, rs in sorted(by_cat.items(), key=lambda kv: -len(kv[1])):
        if len(rs) < 4:
            continue
        amounts = sorted(r["amount"] for r in rs)
        merchants: dict[str, int] = {}
        for r in rs:
            merchants[r["merchant"]] = merchants.get(r["merchant"], 0) + 1
        presets.append({"note": cat, "amount": float(round(amounts[len(amounts) // 2])),
                        "hint": f"usual price; {len(rs)} times in 90 days, mostly {max(merchants, key=merchants.get)}"})
    goal = skip_goal(conn)
    if goal:
        seen = {p["note"].lower() for p in presets}
        for r in conn.execute("""SELECT note, amount FROM savings_entries WHERE goal_id = ? AND note IS NOT NULL
                                 ORDER BY date DESC, id DESC LIMIT 30""", (goal["id"],)):
            if r["note"].lower() not in seen:
                seen.add(r["note"].lower())
                presets.insert(0, {"note": r["note"], "amount": r["amount"], "hint": "logged before"})
    return presets[:limit]


def skip_summary(conn: sqlite3.Connection, today: date | None = None) -> dict:
    from . import retire  # what it could grow to uses your retirement plan's assumptions

    today = today or date.today()
    goal = skip_goal(conn)
    out = {"goal": goal, "total": 0.0, "month": 0.0, "week": 0.0, "count": 0, "ready": 0.0, "invested": 0.0,
           "account": None, "future": 0.0, "retire_age": None, "real_return": None, "recent": [], "yearly_pace": 0.0}
    if goal is None:
        return out
    entries = conn.execute("SELECT * FROM savings_entries WHERE goal_id = ? ORDER BY date DESC, id DESC", (goal["id"],)).fetchall()
    week_start = today - timedelta(days=today.weekday())
    s = next(g for g in summaries(conn) if g.id == goal["id"])
    inp = retire.inputs(conn, baseline={"baseline_annual": None, "one_offs_annual": None})
    r = (inp["stock_pct"] * inp["stock_real"] + (100 - inp["stock_pct"]) * inp["bond_real"]) / 10000
    by, bm = map(int, str(inp["birth"]).split("-"))
    retire_on = date(by + int(inp["retire_age"]), bm, 1)
    future = 0.0
    for e in entries:
        years = max(0.0, (retire_on - date.fromisoformat(e["date"])).days / 365.25)
        future += e["amount"] * (1 + r) ** years
    recent_90 = sum(e["amount"] for e in entries if e["date"] >= (today - timedelta(days=90)).isoformat())
    first = date.fromisoformat(entries[-1]["date"]) if entries else today
    span = max(30, min(90, (today - first).days + 1))
    acct = conn.execute("SELECT name FROM accounts WHERE id = ?", (goal["account_id"],)).fetchone() if goal["account_id"] else None
    out.update(
        total=round(sum(e["amount"] for e in entries), 2), count=len(entries),
        month=round(sum(e["amount"] for e in entries if e["date"][:7] == today.strftime("%Y-%m")), 2),
        week=round(sum(e["amount"] for e in entries if e["date"] >= week_start.isoformat()), 2),
        ready=s.pending, invested=s.transferred, account=acct["name"] if acct else None,
        future=round(future, -1), retire_age=int(inp["retire_age"]), real_return=r,
        recent=entries[:8], yearly_pace=round(recent_90 / span * 365, -1) if entries else 0.0)
    return out
