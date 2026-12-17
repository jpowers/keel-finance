"""Chat with Claude about your finances, grounded in a snapshot of your data.

Each chat freezes its context (system prompt + data) when it starts and only ever appends
messages. That keeps the prompt cache warm and keeps Claude's earlier reasoning valid:
Claude Opus 5.5 binds each thinking block to the exact conversation before it, so the
history is replayed byte-for-byte, including the thinking blocks.

Privacy: the snapshot contains aggregated totals, the savings plan and findings, savings
goals, balances/holdings, and the last 12 months of transactions as date, account name,
normalized merchant, category, and amount. Raw statement descriptions and account
numbers are not included.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import date, timedelta
from typing import Iterator

import anthropic

from . import advice, ai, ailog, analytics, config, db, insights, networth, retire, savings

BINDING_BETA = "thinking-binding-controls-2026-08-01"
MAX_TXNS = 5000

INSTRUCTIONS = """You're a personal finance coach chatting with one person about their own money, inside a \
private budgeting app they run on their computer. Below this message is a snapshot of their data from the \
app: monthly totals, spending by category and merchant, recurring charges, the app's rule-based findings, \
the savings plan Claude generated earlier (if any), the next steps the app suggests, their net worth, savings goals, account balances and \
holdings, and their transactions for the last 12 months.

Help them understand their spending and decide what to change. Ground answers in their actual numbers: name \
merchants, months, and amounts, and do the arithmetic from the transaction list when a question needs detail \
the summaries don't have. If the data can't answer something (an account they haven't imported, a reason \
behind a purchase), say so plainly rather than guessing, and ask when a question is ambiguous.

How the app counts things: amounts are negative for money out and positive for money in. "Transfer" is money \
moving between their own accounts (card payments, savings, brokerage), never spending, so card purchases \
aren't double counted. Spending is money out in expense categories plus uncategorized money out; income is \
money in under income categories. Nothing inside investment accounts counts as spending or income: \
trades are "Investment activity" and dividends/interest are "Dividends & Interest". Categories marked essential are needs; the rest are wants. Months at the \
edges of the data may be partial.

You can't change anything in the app yourself. When an action would help, point them to it: re-categorize on \
the Transactions page (the app remembers the merchant), add rules on the Rules page, track a cancelled \
subscription or a category they're cutting back on toward a goal on the Savings page, or refresh the savings \
plan on the Cut back page. Don't recommend specific securities or give tax or legal advice beyond general \
information. Keep replies conversational and reasonably short unless they ask for depth; use markdown \
tables or lists when they make numbers easier to read."""


# ---------------------------------------------------------------- context snapshot

def _transactions_csv(conn: sqlite3.Connection, since: str) -> tuple[str, int, int]:
    total = conn.execute("SELECT COUNT(*) FROM transactions WHERE date >= ?", (since,)).fetchone()[0]
    rows = conn.execute(
        """SELECT t.date, a.name AS account, a.type AS account_type, t.merchant, COALESCE(t.category, 'Uncategorized') AS category,
                  t.amount, TRIM(CASE WHEN t.pending THEN 'pending ' ELSE '' END || COALESCE(t.notes, '')) AS note
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.date >= ? ORDER BY t.date DESC, t.id DESC LIMIT ?""", (since, MAX_TXNS)).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["date", "account", "account_type", "merchant", "category", "amount", "note"])
    for r in rows:
        w.writerow([r["date"], r["account"], r["account_type"], r["merchant"], r["category"], f"{r['amount']:.2f}", r["note"]])
    return buf.getvalue(), len(rows), total


def build_snapshot(conn: sqlite3.Connection) -> list[dict]:
    """System blocks for a new chat: instructions, then the data snapshot."""
    rng = analytics.data_range(conn)
    today = date.today().isoformat()
    if not rng:
        data = f"Today is {today}. No statements have been imported yet."
        return [{"type": "text", "text": INSTRUCTIONS}, {"type": "text", "text": data}]

    start, end = rng
    summary = ai.build_context(conn)  # same aggregates the savings plan uses
    found, _ = insights.generate(conn)
    report = ai.latest_report(conn)
    goals = [{
        "goal": g.goal["name"], "target": g.goal["target"], "balance": g.balance, "earned": g.earned,
        "moved": g.transferred, "ready_to_move": g.pending,
        "sources": [{"what": r.title, "status": r.status, "earned": r.total} for r in g.rules]
                   + [{"what": e["note"] or "Logged savings", "date": e["date"], "amount": e["amount"]} for e in g.entries],
    } for g in savings.summaries(conn)]
    holdings = [dict(r) for r in conn.execute(
        """SELECT a.name AS account, h.symbol, h.name, h.quantity, h.value, h.cost_basis, h.as_of FROM holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.as_of = (SELECT MAX(as_of) FROM holdings WHERE account_id = h.account_id) ORDER BY h.value DESC""")]
    accounts = [{"name": b["name"], "type": b["type"], "balance": b["balance"], "balance_as_of": b["as_of"]}
                for b in analytics.latest_balances(conn)]
    since = max(start, end - timedelta(days=365)).isoformat()
    txns, shown, total = _transactions_csv(conn, since)
    steps = advice.for_claude(conn)

    parts = [
        f"Today is {today}. Imported data covers {start.isoformat()} to {end.isoformat()}.",
        "## Summary (JSON)\n" + json.dumps(summary, indent=1, default=str),
        "## Accounts\n" + json.dumps(accounts, indent=1, default=str),
        "## Next steps the app is suggesting (rule-based, shown on the dashboard)\n"
        + (json.dumps(steps, indent=1) if steps else "None right now."),
        "## The app's findings\n" + json.dumps([{"title": i.title, "detail": i.detail, "est_annual_savings": i.annual_savings}
                                                 for i in found], indent=1),
        "## Savings plan Claude generated earlier\n" + (
            json.dumps(report, indent=1, default=str) if report else "None generated yet."),
        "## Net worth (credit cards and loans as negative; values as of the dates shown)\n"
        + json.dumps(networth.summary_for_claude(conn), indent=1, default=str),
        "## Retirement plan (inputs and the results the Retirement page last computed; today's dollars)\n" + (
            json.dumps(retire.summary_for_claude(conn), indent=1, default=str) if retire.summary_for_claude(conn)
            else "Not set up yet."),
        "## Savings goals\n" + (json.dumps(goals, indent=1, default=str) if goals else "No savings goals set up yet."),
        "## Investment holdings\n" + (json.dumps(holdings, indent=1, default=str) if holdings else "None imported."),
        f"## Transactions since {since} ({shown} of {total}{', most recent first; older ones omitted' if shown < total else ''})\n" + txns,
    ]
    return [{"type": "text", "text": INSTRUCTIONS}, {"type": "text", "text": "\n\n".join(parts)}]


# ---------------------------------------------------------------- threads

def create_thread(conn: sqlite3.Connection) -> int:
    system = json.dumps(build_snapshot(conn))
    last_import = conn.execute("SELECT COALESCE(MAX(id), 0) FROM imports").fetchone()[0]
    return conn.execute("INSERT INTO chat_threads(model, system, last_import_id) VALUES (?, ?, ?)",
                        (config.CLAUDE_MODEL, system, last_import)).lastrowid


def newer_imports(conn: sqlite3.Connection, thread: sqlite3.Row) -> int:
    return conn.execute("SELECT COUNT(*) FROM imports WHERE id > ?", (thread["last_import_id"],)).fetchone()[0]


def _echo_blocks(blocks: list[dict]) -> list[dict]:
    """Assistant content to send back. Normally unchanged. After a mid-output fallback, reasoning and tool
    blocks before the last `fallback` block are omitted (the fallback block itself stays in place)."""
    last_fb = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=-1)
    if last_fb < 0:
        return blocks
    drop = {"thinking", "redacted_thinking", "tool_use", "server_tool_use"}
    return [b for i, b in enumerate(blocks) if i >= last_fb or b.get("type") not in drop]


def history(conn: sqlite3.Connection, thread_id: int) -> list[dict]:
    msgs = []
    for r in conn.execute("SELECT role, content FROM chat_messages WHERE thread_id = ? AND status = 'ok' ORDER BY id", (thread_id,)):
        if r["role"] == "user":
            msgs.append({"role": "user", "content": r["content"]})
        else:
            msgs.append({"role": "assistant", "content": _echo_blocks(json.loads(r["content"]))})
    return msgs


def display_text(content_json: str) -> str:
    return "".join(b.get("text", "") for b in json.loads(content_json) if b.get("type") == "text")


def _event(kind: str, value: object = None) -> str:
    return json.dumps({"t": kind, "v": value}) + "\n"


def stream_reply(thread_id: int, user_text: str) -> Iterator[str]:
    """Append the user's message, stream Claude's reply as NDJSON events, and store the reply."""
    with db.session() as conn:
        thread = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (thread_id,)).fetchone()
        if thread is None:
            yield _event("error", "Chat not found.")
            return
        user_id = conn.execute("INSERT INTO chat_messages(thread_id, role, content) VALUES (?, 'user', ?)",
                               (thread_id, user_text)).lastrowid
        if not thread["title"]:
            conn.execute("UPDATE chat_threads SET title = ? WHERE id = ?", (user_text.strip()[:70], thread_id))
        conn.commit()

        def fail(message: str) -> str:
            conn.execute("UPDATE chat_messages SET status = 'failed' WHERE id = ?", (user_id,))
            conn.commit()
            return _event("error", message)

        request = dict(
            model=thread["model"],
            max_tokens=64000,
            system=json.loads(thread["system"]),
            messages=history(conn, thread_id),
            # Opus 5.5 always thinks; say explicitly what to do if an earlier thinking block can't be validated.
            thinking={"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},  # cache the frozen context + history between turns
            betas=[ai.FALLBACK_BETA, BINDING_BETA],
            fallbacks="default",
        )
        timer = ailog.Timer()
        try:
            client = ai._client()
            yield _event("status", "thinking")
            with client.beta.messages.stream(**request) as stream:
                for event in stream:
                    if event.type == "content_block_delta" and event.delta.type == "text_delta":
                        yield _event("text", event.delta.text)
                final = stream.get_final_message()
        except ai.AIError as e:
            yield fail(str(e))
            return
        except anthropic.APIError as e:
            ailog.record(conn, "chat", request, error=ai.describe_error(e), ms=timer.ms)
            yield fail(ai.describe_error(e))
            return
        ailog.record(conn, "chat", request, response="".join(getattr(b, "text", "") for b in final.content),
                     usage=final.usage, stop_reason=final.stop_reason, ms=timer.ms)

        if final.stop_reason == "refusal":
            yield fail("Claude declined to answer that. Try rephrasing.")
            return
        blocks = [b.model_dump(mode="json", by_alias=True, exclude_none=True) for b in final.content]
        conn.execute("INSERT INTO chat_messages(thread_id, role, content, usage) VALUES (?, 'assistant', ?, ?)",
                     (thread_id, json.dumps(blocks), final.usage.model_dump_json(exclude_none=True)))
        conn.commit()
        if final.stop_reason == "max_tokens":
            yield _event("text", "\n\n*(Reply was cut off at the length limit.)*")
        yield _event("done")

