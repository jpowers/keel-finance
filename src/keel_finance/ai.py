"""Claude-powered features.

Privacy: nothing is sent unless you click an AI button. Categorization sends only
merchant names, a scrubbed sample description (digit runs removed), and typical
amounts. The savings analysis sends aggregated totals (by month, category, and
merchant) and the detected recurring charges, never account numbers or full statements.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import timedelta
from typing import Literal

import anthropic
from pydantic import BaseModel, Field, create_model

from . import ailog, analytics, config, insights

FALLBACK_BETA = "server-side-fallback-2026-07-01"
BATCH_SIZE = 120


class AIError(RuntimeError):
    pass


def _client() -> anthropic.Anthropic:
    if not config.ai_enabled():
        raise AIError("AI features are disabled (KEEL_DISABLE_AI is set).")
    client = anthropic.Anthropic()
    # With no key, token or `ant auth login` profile, the SDK raises a bare TypeError on the first
    # request. Catch that here so every Claude feature can say what's missing.
    if not (client.api_key or client.auth_token or getattr(client, "_token_cache", True)):
        raise AIError(NO_CREDENTIALS)
    return client


NO_CREDENTIALS = ("No Anthropic API key found. Put ANTHROPIC_API_KEY=sk-ant-... in the .env file in the project "
                  "folder (see .env.example) and restart Keel.")


def _parse(conn: sqlite3.Connection, feature: str, output_format: type[BaseModel], *, system: str, prompt: str, effort: str):
    client = _client()
    request = dict(
        model=config.CLAUDE_MODEL,
        max_tokens=16000,
        output_config={"effort": effort},
        # If a safety classifier declines, the API retries on a fallback model in the same call.
        betas=[FALLBACK_BETA],
        fallbacks="default",
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    log = {**request, "output_schema": output_format.model_json_schema()}
    timer = ailog.Timer()
    try:
        response = client.beta.messages.parse(**request, output_format=output_format)
    except anthropic.APIError as e:
        ailog.record(conn, feature, log, error=describe_error(e), ms=timer.ms)
        raise AIError(describe_error(e)) from e
    parsed = response.parsed_output
    ailog.record(conn, feature, log, response=parsed.model_dump() if parsed is not None else
                 "".join(getattr(b, "text", "") for b in response.content),
                 usage=response.usage, stop_reason=response.stop_reason, ms=timer.ms)
    if response.stop_reason == "refusal":
        raise AIError("Claude declined this request.")
    if response.stop_reason == "max_tokens" or parsed is None:
        raise AIError("Claude's response was incomplete. Try again (or with fewer transactions).")
    return parsed


def describe_error(e: Exception) -> str:
    """Turn an Anthropic SDK exception into a message for the person using the app."""
    if isinstance(e, anthropic.AuthenticationError):
        return "Anthropic didn't accept your API key. " + NO_CREDENTIALS.split(". ", 1)[1]
    if isinstance(e, anthropic.PermissionDeniedError):
        return f"Your API key can't use this model: {e.message}"
    if isinstance(e, anthropic.RateLimitError):
        return "Rate limited by the Anthropic API. Wait a minute and try again."
    if isinstance(e, anthropic.BadRequestError):
        return f"Request rejected by the API: {e.message}"
    if isinstance(e, anthropic.APIStatusError):
        return f"Anthropic API error ({e.status_code}). Try again shortly."
    if isinstance(e, anthropic.APIConnectionError):
        return "Couldn't reach the Anthropic API. Check your internet connection."
    return f"Unexpected error talking to Claude: {e}"


# ---------------------------------------------------------------- categorization

def _scrub(text: str) -> str:
    return re.sub(r"\d{4,}", "####", text)[:80]


def categorize_uncategorized(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        """SELECT merchant, MIN(description) AS sample, ROUND(AVG(amount), 2) AS avg_amount, COUNT(*) AS n
           FROM transactions WHERE category IS NULL AND category_source != 'manual'
           GROUP BY merchant ORDER BY SUM(ABS(amount)) DESC"""
    ).fetchall()
    if not rows:
        return {"merchants": 0, "transactions": 0}
    cats = conn.execute("SELECT name, kind FROM categories ORDER BY name").fetchall()
    names = [c["name"] for c in cats]

    Assignment = create_model(
        "Assignment",
        merchant=(str, ...),
        category=(Literal[tuple(names + ["Unknown"])], ...),  # type: ignore[valid-type]
    )
    Result = create_model("Result", assignments=(list[Assignment], ...))  # type: ignore[valid-type]

    system = (
        "You categorize personal bank and credit card transactions for a budgeting app. "
        "Pick exactly one category per merchant from the allowed list. Negative amounts are money spent, "
        "positive amounts are money received. Use 'Transfer' for credit card payments, moves between the "
        "person's own accounts, and brokerage/savings contributions. Use 'Unknown' only when the merchant "
        "is genuinely unidentifiable; a reasonable best guess is more useful than 'Unknown'.\n\n"
        "Categories: " + ", ".join(f"{c['name']} ({c['kind']})" for c in cats)
    )
    done_merchants = done_txns = 0
    for i in range(0, len(rows), BATCH_SIZE):
        batch = rows[i:i + BATCH_SIZE]
        lines = [{"merchant": r["merchant"], "sample_description": _scrub(r["sample"]),
                  "typical_amount": r["avg_amount"], "count": r["n"]} for r in batch]
        prompt = "Categorize each merchant. Return one assignment per merchant, using the merchant string exactly as given.\n\n" + json.dumps(lines, indent=1)
        result = _parse(conn, "categorize", Result, system=system, prompt=prompt, effort="low")
        wanted = {r["merchant"] for r in batch}
        for a in result.assignments:
            if a.merchant not in wanted or a.category == "Unknown":
                continue
            conn.execute(
                "INSERT INTO merchant_categories(merchant, category, source) VALUES (?, ?, 'ai') "
                "ON CONFLICT(merchant) DO NOTHING",  # never override a manual choice
                (a.merchant, a.category),
            )
            cur = conn.execute(
                "UPDATE transactions SET category = ?, category_source = 'ai' "
                "WHERE merchant = ? AND category IS NULL AND category_source != 'manual'",
                (a.category, a.merchant),
            )
            done_merchants += 1
            done_txns += cur.rowcount
        conn.commit()  # keep progress if a later batch fails
    return {"merchants": done_merchants, "transactions": done_txns}


# ---------------------------------------------------------------- savings analysis

class Recommendation(BaseModel):
    title: str = Field(description="Short, specific action, e.g. 'Cancel Hulu and Peacock'")
    category: str
    rationale: str = Field(description="Why, citing the person's actual numbers")
    actions: list[str] = Field(description="1-4 concrete next steps")
    est_monthly_savings: float
    difficulty: Literal["easy", "medium", "hard"]


class SavingsReport(BaseModel):
    summary: str = Field(description="2-4 sentences: overall picture of spending vs. income and the biggest levers")
    recommendations: list[Recommendation] = Field(description="Ranked by estimated savings, most impactful first")
    watch_list: list[str] = Field(description="Things that aren't problems yet but are worth keeping an eye on")
    positives: list[str] = Field(description="Things the person is already doing well")


def build_context(conn: sqlite3.Connection) -> dict:
    rng = analytics.data_range(conn)
    if not rng:
        raise AIError("Import some transactions first.")
    start, end = rng
    months = analytics.complete_months(conn)[-12:] or analytics.months_back(end, 3)
    found, recurring = insights.generate(conn)
    start12 = max(start, end - timedelta(days=365)).isoformat()
    essential = {r[0]: bool(r[1]) for r in conn.execute("SELECT name, essential FROM categories")}
    return {
        "data_covers": f"{start.isoformat()} to {end.isoformat()}",
        "monthly_totals": analytics.monthly_totals(conn, months),
        "spending_by_category_by_month": analytics.category_by_month(conn, months),
        "category_is_essential": essential,
        "top_merchants_last_12_months": [
            {k: m[k] for k in ("merchant", "category", "total", "count")}
            for m in analytics.top_merchants(conn, start12, end.isoformat(), limit=40)
        ],
        "recurring_charges": [
            {"merchant": r.merchant, "category": r.category, "cadence": r.cadence, "amount": r.typical_amount,
             "annual_cost": r.annual_cost, "still_active": r.active, "price_increase": r.price_change}
            for r in recurring
        ],
        "account_balances": [{"type": b["type"], "balance": b["balance"]} for b in analytics.latest_balances(conn) if b["balance"] is not None],
        "already_flagged_by_rules": [i.title for i in found],
    }


def savings_analysis(conn: sqlite3.Connection) -> dict:
    context = build_context(conn)
    system = (
        "You are a frank, practical personal finance coach. You're given aggregated data from one person's "
        "bank, credit card, and investment accounts. Find realistic ways for them to spend less. Ground every "
        "recommendation in their actual numbers (name merchants, amounts, and trends). Prefer a few high-impact, "
        "specific recommendations over many generic ones, and be realistic about savings estimates: assume they "
        "keep things they clearly value and trim rather than eliminate. Treat 'Transfer' as money moved between "
        "their own accounts, not spending. Don't recommend specific securities. Partial months at the edges of "
        "the data have already been excluded from monthly totals."
    )
    prompt = "Here is my financial data as JSON. Where can I cut back?\n\n" + json.dumps(context, indent=1, default=str)
    report = _parse(conn, "savings_plan", SavingsReport, system=system, prompt=prompt, effort="high")
    content = report.model_dump()
    conn.execute("INSERT INTO ai_reports(content) VALUES (?)", (json.dumps(content),))
    return content


def latest_report(conn: sqlite3.Connection) -> dict | None:
    r = conn.execute("SELECT created_at, content FROM ai_reports ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return None
    return {"created_at": r["created_at"], **json.loads(r["content"])}
