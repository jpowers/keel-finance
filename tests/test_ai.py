"""Exercises the Claude integration against a mocked HTTP transport (no network, no cost)."""

import json

import anthropic
import httpx2 as httpx  # the Anthropic SDK 2.x transport package

from keel_finance import ai, store
from keel_finance.importers import parse_file


def _mock_client(monkeypatch, reply_for):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append({"body": body, "headers": dict(request.headers)})
        text = json.dumps(reply_for(body))
        return httpx.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        })

    client = anthropic.Anthropic(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(ai, "_client", lambda: client)
    return sent


def test_categorize_uncategorized(conn, monkeypatch):
    a = conn.execute("INSERT INTO accounts(name, type) VALUES ('Chk', 'checking')").lastrowid
    data = b"Date,Description,Amount\n01/02/2026,ZELLE TO ALEX REF #34000123,-20.00\n01/05/2026,QQQ WIDGETS 99887766,-41.00\n"
    store.save_statement(conn, a, "a.csv", parse_file("a.csv", data, account_type="checking"))

    def reply(body):
        return {"assignments": [{"merchant": "Zelle to Alex", "category": "Gifts & Donations"},
                                {"merchant": "QQQ Widgets", "category": "Unknown"}]}

    sent = _mock_client(monkeypatch, reply)
    res = ai.categorize_uncategorized(conn)
    assert res == {"merchants": 1, "transactions": 1}
    body = sent[0]["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["fallbacks"] == "default" and "server-side-fallback" in sent[0]["headers"]["anthropic-beta"]
    assert body["output_config"]["format"]["type"] == "json_schema"
    prompt = body["messages"][0]["content"]
    assert "34000123" not in prompt and "99887766" not in prompt  # digit runs scrubbed
    rows = dict(conn.execute("SELECT merchant, category FROM transactions").fetchall())
    assert rows == {"Zelle to Alex": "Gifts & Donations", "QQQ Widgets": None}
    assert conn.execute("SELECT source FROM merchant_categories").fetchone()[0] == "ai"


def test_savings_analysis_stores_report(conn, monkeypatch):
    a = conn.execute("INSERT INTO accounts(name, type) VALUES ('Chk', 'checking')").lastrowid
    rows = "\n".join(f"{m:02d}/10/2026,NETFLIX.COM,-15.49" for m in range(1, 7))
    store.save_statement(conn, a, "a.csv", parse_file("a.csv", f"Date,Description,Amount\n{rows}\n".encode(), account_type="checking"))
    report = {"summary": "s", "recommendations": [{"title": "Cancel Netflix", "category": "Subscriptions", "rationale": "r",
              "actions": ["a"], "est_monthly_savings": 15.49, "difficulty": "easy"}], "watch_list": [], "positives": ["p"]}
    sent = _mock_client(monkeypatch, lambda body: report)
    out = ai.savings_analysis(conn)
    assert out["recommendations"][0]["title"] == "Cancel Netflix"
    assert ai.latest_report(conn)["summary"] == "s"
    payload = sent[0]["body"]["messages"][0]["content"]
    assert "recurring_charges" in payload and "NETFLIX.COM" not in payload  # aggregates + normalized names only


def test_plan_flagged_stale_after_new_import(conn, monkeypatch):
    from fastapi.testclient import TestClient

    from keel_finance.web import app

    conn.execute("INSERT INTO ai_reports(created_at, content) VALUES ('2026-01-01 00:00:00', ?)",
                 (json.dumps({"summary": "old plan", "recommendations": [], "watch_list": [], "positives": []}),))
    conn.commit()
    with TestClient(app) as client:
        assert "since this plan was made" not in client.get("/insights").text
        a = conn.execute("INSERT INTO accounts(name, type) VALUES ('Chk', 'checking')").lastrowid
        store.save_statement(conn, a, "a.csv", parse_file("a.csv", b"Date,Description,Amount\n01/02/2026,X,-1\n", account_type="checking"))
        conn.commit()
        assert "imported 1 statement since this plan was made" in client.get("/insights").text
