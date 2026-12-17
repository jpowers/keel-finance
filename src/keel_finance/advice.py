"""Next steps: a short, ranked list of things to do for saving and retirement.

Computed locally from your data every time it's shown, so the list changes as your situation does:
pay off card interest, build a cash cushion, raise the savings rate, keep the retirement plan on
track, and keep the data current enough for all of the above to be right. You can hide a suggestion
for a month ("Not now") or for six months ("Done"); it comes back after that if it still applies.

These are general rules of thumb, not personal financial advice.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, timedelta

from . import analytics, insights, networth, retire, savings

AREAS = {"save": "Saving", "retire": "Retirement", "upkeep": "Keeping your numbers current"}
SAVINGS_RATE_TARGET = 0.15      # a common rule of thumb for retirement saving
CUSHION_MONTHS = 3              # emergency fund: months of spending in cash
EXCESS_CASH_MONTHS = 6          # beyond this, cash could work harder
STALE_DATA_DAYS = 35
PLAN_STALE_DAYS = 120
HIDE_DAYS = {"later": 30, "done": 182}


@dataclass
class Suggestion:
    key: str            # stable id, used to hide it
    area: str           # save | retire | upkeep
    title: str
    detail: str
    href: str | None = None
    action: str | None = None
    impact: float = 0.0  # estimated $/year, when there's an honest estimate
    priority: int = 5    # 1 = most urgent

    def to_dict(self) -> dict:
        return asdict(self)


def _money(v: float) -> str:
    return f"${v:,.0f}"


def _monthly(conn: sqlite3.Connection) -> tuple[float, float, int]:
    """Average monthly spending and income over the last 12 complete months."""
    months = analytics.complete_months(conn)[-12:]
    if not months:
        return 0.0, 0.0, 0
    t = analytics.monthly_totals(conn, months)
    return sum(x["spending"] for x in t) / len(t), sum(x["income"] for x in t) / len(t), len(t)


def _card_interest(conn: sqlite3.Connection, end: date) -> tuple[float, list[str]]:
    rows = conn.execute(
        """SELECT a.name, SUM(-t.amount) AS total FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.type = 'credit_card' AND t.amount < 0 AND t.date >= ?
             AND (upper(t.description) LIKE '%INTEREST%' OR upper(t.merchant) LIKE '%INTEREST%')
           GROUP BY a.name ORDER BY total DESC""", ((end - timedelta(days=180)).isoformat(),)).fetchall()
    return sum(r["total"] for r in rows), [r["name"] for r in rows]


def _retirement_deposits(conn: sqlite3.Connection, end: date) -> tuple[int, float]:
    """Accounts marked pre-tax/Roth/HSA, and money moved into them over the last year."""
    n = conn.execute("SELECT COUNT(*) FROM accounts WHERE tax_treatment IN ('pre_tax', 'roth', 'hsa')").fetchone()[0]
    dep = conn.execute(
        """SELECT COALESCE(SUM(t.amount), 0) FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.tax_treatment IN ('pre_tax', 'roth', 'hsa') AND t.amount > 0 AND t.category = 'Transfer'
             AND t.date >= ?""", ((end - timedelta(days=365)).isoformat(),)).fetchone()[0]
    return n, dep


def _age(birth: str | None, today: date) -> float | None:
    try:
        y, m = (int(x) for x in (birth or "").split("-")[:2])
    except ValueError:
        return None
    return today.year - y + (today.month - m) / 12


def generate(conn: sqlite3.Connection, today: date | None = None) -> list[Suggestion]:
    today = today or date.today()
    rng = analytics.data_range(conn)
    if not rng:
        return []
    _, end = rng
    out: list[Suggestion] = []
    spend, income, n_months = _monthly(conn)
    snap = networth.current(conn, today)
    cash_lines = [ln for ln in snap.lines if ln.group == "cash" and ln.included and ln.value is not None]
    cash = sum(ln.value for ln in cash_lines)

    # Saving ------------------------------------------------------------------------------
    interest, cards = _card_interest(conn, end)
    if interest >= 20:
        out.append(Suggestion(
            "card-interest", "save", "Pay down the card balance that's charging interest",
            f"{_money(interest)} in interest over the last 6 months on {', '.join(cards)}. Card interest is usually "
            "over 20% a year, so paying the balance off is a better return than saving or investing that money.",
            "/transactions?category=Fees+%26+Interest", "See the charges", impact=round(interest * 2, 2), priority=1))

    if n_months and income > 0:
        rate = (income - spend) / income
        if rate < 0:
            out.append(Suggestion(
                "savings-rate", "save", f"You're spending {_money(spend - income)} a month more than comes in",
                f"Over the last {n_months} months you spent {_money(spend)} a month on average against {_money(income)} of income. "
                "Start with the biggest item on Cut back.", "/insights", "Find what to cut", priority=1))
        elif rate < SAVINGS_RATE_TARGET:
            gap = SAVINGS_RATE_TARGET * income - (income - spend)
            out.append(Suggestion(
                "savings-rate", "save", f"Save {_money(gap)} more a month to reach {SAVINGS_RATE_TARGET:.0%}",
                f"You keep {rate:.0%} of what comes in ({_money(income - spend)} a month). Saving about 15% is a common "
                "target for a comfortable retirement.", "/insights", "Find the money", impact=round(gap * 12, 2), priority=2))

    if cash_lines and spend > 0:
        months_cover = cash / spend
        if months_cover < CUSHION_MONTHS:
            gap = CUSHION_MONTHS * spend - cash
            monthly = max(income - spend, 0) / 2 if income > spend else 0
            plan = (f" Setting aside {_money(monthly)} a month gets you there in about {gap / monthly:.0f} months."
                    if monthly >= 50 else "")
            out.append(Suggestion(
                "cash-cushion", "save", f"Build a cash cushion of {CUSHION_MONTHS} months' spending",
                f"Your cash covers {months_cover:.1f} months of spending ({_money(cash)}). A cushion of about "
                f"{_money(CUSHION_MONTHS * spend)} keeps a surprise bill off a credit card.{plan}",
                "/savings", "Start a goal", priority=1 if months_cover < 1 else 2))
        elif months_cover > EXCESS_CASH_MONTHS and cash - EXCESS_CASH_MONTHS * spend > 10000:
            extra = cash - EXCESS_CASH_MONTHS * spend
            out.append(Suggestion(
                "cash-excess", "save", f"Put about {_money(extra)} of spare cash to work",
                f"You hold {months_cover:.0f} months of spending in cash. Past about {EXCESS_CASH_MONTHS} months, "
                "high-yield savings (often around 4%) or your retirement accounts would grow it faster.",
                "/networth", "See balances", impact=round(extra * 0.035, 2), priority=4))

    pending = savings.total_pending(conn)
    if pending >= 1:
        out.append(Suggestion(
            "savings-move", "save", f"Move the ${pending:,.2f} you've saved",
            "Skipped purchases and cancelled subscriptions only count once the money leaves checking. "
            "Make the transfer in your bank's app, then mark it moved.", "/savings", "See goals", priority=3))

    found, _ = insights.generate(conn)
    best = next((i for i in found if i.annual_savings >= 100 and i.kind not in ("fees", "idle_cash")), None)
    if best:
        out.append(Suggestion(
            f"cutback-{best.kind}-{best.data.get('category') or best.merchant or ''}", "save",
            best.title, best.detail,
            "/insights", "See details", impact=best.annual_savings, priority=3))

    # Retirement --------------------------------------------------------------------------
    n_ret, deposits = _retirement_deposits(conn, end)
    saved = retire._state(conn, "retirement_summary")
    plan_inputs = retire._state(conn, "retirement_inputs") or {}
    if n_ret == 0:
        out.append(Suggestion(
            "retire-accounts", "retire", "Add your retirement accounts",
            "No account is marked as a 401(k), IRA, Roth or HSA yet. Add them and set the tax type on Accounts "
            "so Net worth and the retirement plan count them.", "/accounts", "Go to Accounts", priority=2))
    elif deposits <= 0:
        out.append(Suggestion(
            "retire-contrib", "retire", "No retirement contributions seen in the last year",
            "Nothing moved into your retirement accounts in the statements you've imported. If you contribute "
            "through payroll it won't show here, so choose Done. If not, an employer 401(k) (at least up to any match) "
            "or an IRA is usually the first place to put savings.", "/retirement", "Open the plan", priority=2))

    if not saved:
        out.append(Suggestion(
            "retire-setup", "retire", "Check whether you're on track for retirement",
            "The Retirement page projects your savings from today's balances and your real spending, "
            "and shows when you could stop working. It takes about five minutes to fill in.",
            "/retirement", "Set up the plan", priority=2))
    else:
        target = (plan_inputs.get("success_target") or 90) / 100
        success = saved.get("success")
        if success is not None and success < target:
            later = next((r for r in saved.get("by_retirement_age", [])
                          if (r.get("success") or 0) >= target and r.get("age", 0) > saved.get("retire_age", 0)), None)
            options = []
            if later:
                options.append(f"retiring at {later['age']} instead of {saved.get('retire_age')}")
            if saved.get("sustainable_spending") and saved.get("planned_spending"):
                options.append(f"planning to spend {_money(saved['sustainable_spending'])} a year instead of "
                               f"{_money(saved['planned_spending'])}")
            detail = (f"Your plan lasts in {success:.0%} of market scenarios; your target is {target:.0%}. "
                      + (f"Ways to get there: {' or '.join(options)}. " if options else "")
                      + "Saving more each year also helps.")
            out.append(Suggestion("retire-gap", "retire", "Your retirement plan is short of your target", detail,
                                  "/retirement", "Adjust the plan", priority=1 if success < 0.75 else 2))
        computed = saved.get("computed_on")
        if computed and (today - date.fromisoformat(computed)).days > PLAN_STALE_DAYS:
            out.append(Suggestion(
                f"retire-refresh-{computed}", "retire", "Revisit your retirement plan",
                f"It was last updated on {computed}. Opening it recalculates with today's balances and spending.",
                "/retirement", "Open the plan", priority=4))
        age = _age(plan_inputs.get("birth"), today)
        if age is not None and 49 <= age < 64:
            out.append(Suggestion(
                f"retire-catchup-{today.year}", "retire", "You can put extra into retirement accounts from age 50",
                "From the year you turn 50, 401(k)s and IRAs allow extra \"catch-up\" contributions on top of the "
                "normal limit. Check this year's amounts with your plan provider or irs.gov.",
                "/retirement", "Open the plan", priority=5))

    # Keeping your numbers current ------------------------------------------------------
    age_days = (today - end).days
    if age_days > STALE_DATA_DAYS:
        out.append(Suggestion(
            f"data-stale-{end.isoformat()[:7]}", "upkeep", "Import your recent statements",
            f"Your newest transaction is from {end.isoformat()}, {age_days} days ago. Suggestions are only as "
            "current as your data.", "/import", "Import", priority=3))
    stale = [ln.name for ln in snap.stale] + [ln.name for ln in snap.missing]
    if stale:
        out.append(Suggestion(
            "balances-stale", "upkeep", f"Update {len(stale)} account balance{'s' if len(stale) > 1 else ''}",
            f"{', '.join(stale[:4])}{' and more' if len(stale) > 4 else ''} {'is' if len(stale) == 1 else 'are'} missing "
            "or out of date, which skews net worth and the retirement plan.", "/networth", "Update balances", priority=4))

    out.sort(key=lambda s: (s.priority, -s.impact))
    return out


# Hiding ------------------------------------------------------------------------------------

def hidden(conn: sqlite3.Connection, today: date | None = None) -> dict[str, str]:
    today = (today or date.today()).isoformat()
    return {r["key"]: r["until"] for r in conn.execute("SELECT key, until FROM suggestion_hidden WHERE until > ?", (today,))}


def visible(conn: sqlite3.Connection, today: date | None = None) -> tuple[list[Suggestion], list[Suggestion]]:
    """(shown, hidden) suggestions."""
    all_ = generate(conn, today)
    h = hidden(conn, today)
    return [s for s in all_ if s.key not in h], [s for s in all_ if s.key in h]


def hide(conn: sqlite3.Connection, key: str, how: str, today: date | None = None) -> None:
    until = (today or date.today()) + timedelta(days=HIDE_DAYS.get(how, 30))
    conn.execute("INSERT INTO suggestion_hidden(key, until, how) VALUES (?, ?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET until = excluded.until, how = excluded.how",
                 (key, until.isoformat(), how))


def unhide(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM suggestion_hidden WHERE key = ?", (key,))


def for_claude(conn: sqlite3.Connection) -> list[dict]:
    shown, _ = visible(conn)
    return [{"area": AREAS[s.area], "title": s.title, "detail": s.detail} for s in shown]

