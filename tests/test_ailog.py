"""The Claude request log and the Admin page that shows it."""

import json

from fastapi.testclient import TestClient

from keel_finance import ailog, chat
from test_ai import _mock_client
from test_chat import _mock, _seed, _sse, _events


def _client():
    from keel_finance.web import app
    return TestClient(app)


def test_savings_plan_is_logged_with_prompt_schema_and_reply(conn, monkeypatch):
    from keel_finance import ai
    _seed(conn)
    plan = {"summary": "Fine.", "recommendations": [], "watch_list": [], "positives": ["Paid on time"]}
    _mock_client(monkeypatch, lambda body: plan)
    ai.savings_analysis(conn)
    [e] = ailog.entries(conn)
    assert e["feature"] == "savings_plan" and e["tokens"]["output"] == 10 and not e["error"]
    d = ailog.detail(conn, e["id"])
    assert "frank, practical personal finance coach" in d["system_text"]
    assert "Where can I cut back?" in d["messages"][0]["parts"][0]["text"]
    assert "Paid on time" in d["response_text"]
    assert "recommendations" in d["output_schema"]


def test_chat_turns_share_one_stored_system_prompt(conn, monkeypatch):
    _seed(conn)
    tid = chat.create_thread(conn)
    conn.commit()
    _mock(monkeypatch, [(200, _sse(["Hi ", "there."])), (200, _sse(["Again."], signature="s2")), (401, "")])
    for text in ("hello", "and again", "third"):
        _events(chat.stream_reply(tid, text))
    log = ailog.entries(conn)
    assert [e["feature"] for e in log] == ["chat"] * 3
    assert log[0]["error"] and "API key" in log[0]["error"]
    assert conn.execute("SELECT COUNT(*) FROM ai_log_blobs").fetchone()[0] == 1
    d = ailog.detail(conn, log[1]["id"])
    assert "Taco Spot" in d["system_text"]
    assert [m["role"] for m in d["messages"]] == ["user", "assistant", "user"]
    assert d["response_text"] == "Again."
    assert any(p["kind"] == "note" for p in d["messages"][1]["parts"])  # thinking shown as a note


def test_log_keeps_newest_entries(conn, monkeypatch):
    monkeypatch.setattr(ailog, "MAX_ENTRIES", 3)
    for i in range(5):
        ailog.record(conn, "categorize", {"model": "m", "system": f"s{i}", "messages": []})
    assert [e["id"] for e in ailog.entries(conn)] == [5, 4, 3]
    assert conn.execute("SELECT COUNT(*) FROM ai_log_blobs").fetchone()[0] == 3


def test_admin_pages(conn):
    ailog.record(conn, "categorize", {"model": "claude-opus-5-5", "system": "Pick <one> category",
                                      "messages": [{"role": "user", "content": "Categorize each merchant"}]},
                 response={"assignments": []}, usage={"input_tokens": 1200, "output_tokens": 40})
    c = _client()
    page = c.get("/admin")
    assert page.status_code == 200 and "Claude request log" in page.text and "1,200" in page.text
    entry = c.get("/admin/ai/1")
    assert "Pick &lt;one&gt; category" in entry.text and "Categorize each merchant" in entry.text
    assert json.loads(c.get("/admin/ai/1/raw").text)["system"] == "Pick <one> category"
    assert c.get("/admin?feature=chat").text.count("/admin/ai/1\"") == 0
    c.post("/admin/ai/clear")
    assert ailog.entries(conn) == []
    assert c.get("/admin/ai/1", follow_redirects=False).status_code == 303


def test_missing_api_key_gives_a_clear_message(conn, monkeypatch, tmp_path):
    import pytest
    from keel_finance import ai

    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no `ant auth login` profile either
    with pytest.raises(ai.AIError, match="No Anthropic API key"):
        ai._client()
