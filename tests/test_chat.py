"""Chat with Claude, against a mocked streaming API (no network, no cost)."""

import json

import anthropic
import httpx2 as httpx

from keel_finance import ai, chat, store
from keel_finance.importers import parse_file


def _sse(text_chunks, signature="sig-abc", stop="end_turn"):
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": signature}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
    ]
    events += [("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": c}}) for c in text_chunks]
    events += [
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 20}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events)


def _mock(monkeypatch, responses):
    sent = []

    def handler(request):
        sent.append({"body": json.loads(request.content), "headers": dict(request.headers)})
        status, body = responses.pop(0)
        if status != 200:
            return httpx.Response(status, json={"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    client = anthropic.Anthropic(api_key="test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(ai, "_client", lambda: client)
    return sent


def _seed(conn):
    a = conn.execute("INSERT INTO accounts(name, type) VALUES ('Joint Checking', 'checking')").lastrowid
    data = b"Date,Description,Amount\n09/02/2026,ACME PAYROLL PPD ID: 99887766,3000.00\n09/03/2026,SQ *TACO SPOT 0423 BOSTON MA,-23.50\n"
    store.save_statement(conn, a, "a.csv", parse_file("a.csv", data, account_type="checking"))
    conn.commit()


def _events(gen):
    return [json.loads(line) for line in gen]


def test_snapshot_has_transactions_but_not_raw_descriptions(conn):
    _seed(conn)
    blocks = chat.build_snapshot(conn)
    assert blocks[0]["text"] == chat.INSTRUCTIONS
    data = blocks[1]["text"]
    assert "Taco Spot" in data and "Joint Checking" in data and "-23.50" in data
    assert "99887766" not in data and "SQ *TACO" not in data


def test_two_turns_replay_history_exactly(conn, monkeypatch):
    _seed(conn)
    tid = chat.create_thread(conn)
    conn.commit()
    sent = _mock(monkeypatch, [(200, _sse(["You spent ", "$23.50 at Taco Spot."])), (200, _sse(["Sure."], signature="sig-2"))])

    ev = _events(chat.stream_reply(tid, "Where did I eat?"))
    assert "".join(e["v"] for e in ev if e["t"] == "text") == "You spent $23.50 at Taco Spot."
    assert ev[-1]["t"] == "done"
    first = sent[0]
    assert first["body"]["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert first["body"]["fallbacks"] == "default" and first["body"]["cache_control"] == {"type": "ephemeral"}
    assert "thinking-binding-controls-2026-08-01" in first["headers"]["anthropic-beta"]
    assert first["body"]["messages"] == [{"role": "user", "content": "Where did I eat?"}]

    _events(chat.stream_reply(tid, "Thanks"))
    second = sent[1]["body"]
    assert second["system"] == first["body"]["system"]                 # frozen context, byte-identical
    assert second["messages"][0] == first["body"]["messages"][0]       # append-only history
    assistant = second["messages"][1]["content"]
    assert assistant[0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}   # reasoning replayed unchanged
    assert assistant[1]["type"] == "text" and assistant[1]["text"] == "You spent $23.50 at Taco Spot."
    assert second["messages"][2] == {"role": "user", "content": "Thanks"}


def test_failed_turn_is_reported_and_not_replayed(conn, monkeypatch):
    _seed(conn)
    tid = chat.create_thread(conn)
    conn.commit()
    sent = _mock(monkeypatch, [(401, ""), (200, _sse(["ok"]))])
    ev = _events(chat.stream_reply(tid, "first try"))
    assert ev[-1]["t"] == "error" and "ANTHROPIC_API_KEY" in ev[-1]["v"]
    _events(chat.stream_reply(tid, "second try"))
    assert sent[1]["body"]["messages"] == [{"role": "user", "content": "second try"}]


def test_echo_after_mid_output_fallback():
    blocks = [{"type": "thinking", "thinking": "", "signature": "a"}, {"type": "text", "text": "partial"},
              {"type": "fallback", "from": {"model": "x"}, "to": {"model": "y"}},
              {"type": "thinking", "thinking": "", "signature": "b"}, {"type": "text", "text": "rest"}]
    assert [b["type"] for b in chat._echo_blocks(blocks)] == ["text", "fallback", "thinking", "text"]
    plain = [{"type": "thinking", "thinking": "", "signature": "a"}, {"type": "text", "text": "hi"}]
    assert chat._echo_blocks(plain) == plain


def test_chat_pages(conn, monkeypatch):
    from fastapi.testclient import TestClient

    from keel_finance.web import app

    _seed(conn)
    sent = _mock(monkeypatch, [(200, _sse(["Hello ", "**there**"]))])
    with TestClient(app) as client:
        page = client.get("/chat").text
        assert "Ask Claude about your money" in page and "Which subscriptions" in page
        assert "Taco Spot" in client.get("/chat-context/new").text
        r = client.post("/chat/new", data={"message": "Hi there"}, follow_redirects=False)
        assert r.status_code == 303 and "?send=Hi%20there" in r.headers["location"]
        tid = int(r.headers["location"].split("/chat/")[1].split("?")[0])
        with client.stream("POST", f"/chat/{tid}/send", json={"message": "Hi there"}) as resp:
            lines = [json.loads(x) for x in resp.iter_lines() if x]
        assert lines[-1]["t"] == "done" and sent
        page = client.get(f"/chat/{tid}").text
        assert 'data-md="Hello **there**"' in page and "Hi there" in page
        assert "since this chat started" not in page
        a = conn.execute("SELECT id FROM accounts").fetchone()[0]
        store.save_statement(conn, a, "b.csv", parse_file("b.csv", b"Date,Description,Amount\n10/02/2026,X,-1\n", account_type="checking"))
        conn.commit()
        assert "since this chat started" in client.get(f"/chat/{tid}").text
        client.post(f"/chat/{tid}/delete")
        assert conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0
