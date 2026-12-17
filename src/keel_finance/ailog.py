"""A local log of every request sent to Claude, so you can read exactly what left your computer.

Each entry stores the request as passed to the SDK (model, settings, system prompt, messages, and the
output schema for structured calls), plus the reply, token usage, and any error. The chat's system
prompt is a large data snapshot that repeats on every turn, so long texts are stored once by hash.
Only the newest MAX_ENTRIES entries are kept.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

MAX_ENTRIES = 300
FEATURES = {"chat": "Ask Claude", "categorize": "Categorize", "savings_plan": "Savings plan"}


def _blob(conn: sqlite3.Connection, text: str) -> str:
    h = hashlib.sha256(text.encode()).hexdigest()
    conn.execute("INSERT OR IGNORE INTO ai_log_blobs(hash, text) VALUES (?, ?)", (h, text))
    return h


class Timer:
    def __init__(self) -> None:
        self.start = time.monotonic()

    @property
    def ms(self) -> int:
        return int((time.monotonic() - self.start) * 1000)


def record(conn: sqlite3.Connection, feature: str, request: dict[str, Any], *, response: Any = None,
           usage: Any = None, stop_reason: str | None = None, error: str | None = None, ms: int | None = None) -> int:
    """Store one request/response pair and commit. Never raises: logging must not break the feature."""
    try:
        req = dict(request)
        system = req.pop("system", None)
        system_hash = _blob(conn, json.dumps(system, default=str)) if system is not None else None
        if usage is not None and hasattr(usage, "model_dump"):
            usage = usage.model_dump(exclude_none=True)
        log_id = conn.execute(
            """INSERT INTO ai_log(feature, model, system_hash, request, response, usage, stop_reason, error, duration_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (feature, req.get("model"), system_hash, json.dumps(req, default=str),
             json.dumps(response, default=str) if response is not None else None,
             json.dumps(usage, default=str) if usage is not None else None, stop_reason, error, ms)).lastrowid
        conn.execute("DELETE FROM ai_log WHERE id <= ?", (log_id - MAX_ENTRIES,))
        conn.execute("DELETE FROM ai_log_blobs WHERE hash NOT IN (SELECT system_hash FROM ai_log WHERE system_hash IS NOT NULL)")
        conn.commit()
        return log_id
    except Exception:  # noqa: BLE001
        return 0


def _tokens(usage_json: str | None) -> dict:
    u = json.loads(usage_json) if usage_json else {}
    return {"input": (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                     + (u.get("cache_creation_input_tokens") or 0),
            "cached": u.get("cache_read_input_tokens") or 0, "output": u.get("output_tokens") or 0}


def entries(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    rows = conn.execute("SELECT id, created_at, feature, model, usage, stop_reason, error, duration_ms, "
                        "length(request) AS size FROM ai_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) | {"label": FEATURES.get(r["feature"], r["feature"]), "tokens": _tokens(r["usage"])} for r in rows]


def _text_of(content: Any) -> list[dict]:
    """Message content -> list of {kind, text} parts for display."""
    if isinstance(content, str):
        return [{"kind": "text", "text": content}]
    parts = []
    for b in content or []:
        t = b.get("type")
        if t == "text":
            parts.append({"kind": "text", "text": b.get("text", "")})
        elif t in ("thinking", "redacted_thinking"):
            parts.append({"kind": "note", "text": "[Claude's earlier thinking, sent back as-is]"})
        else:
            parts.append({"kind": "note", "text": f"[{t} block]"})
    return parts


def detail(conn: sqlite3.Connection, log_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM ai_log WHERE id = ?", (log_id,)).fetchone()
    if r is None:
        return None
    req = json.loads(r["request"])
    system = None
    if r["system_hash"]:
        b = conn.execute("SELECT text FROM ai_log_blobs WHERE hash = ?", (r["system_hash"],)).fetchone()
        system = json.loads(b["text"]) if b else None
    system_text = system if isinstance(system, str) or system is None else "\n\n".join(
        s.get("text", "") for s in system)
    messages = [{"role": m["role"], "parts": _text_of(m.get("content"))} for m in req.get("messages", [])]
    settings = {k: v for k, v in req.items() if k not in ("messages", "output_schema")}
    response = json.loads(r["response"]) if r["response"] else None
    return {
        **dict(r), "label": FEATURES.get(r["feature"], r["feature"]), "tokens": _tokens(r["usage"]),
        "system_text": system_text, "messages": messages, "settings": json.dumps(settings, indent=2),
        "output_schema": json.dumps(req["output_schema"], indent=2) if req.get("output_schema") else None,
        "response_text": response if isinstance(response, str) else json.dumps(response, indent=2) if response is not None else None,
        "raw": json.dumps({**req, "system": system}, indent=2, default=str),
    }


def clear(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM ai_log")
    conn.execute("DELETE FROM ai_log_blobs")


def stats(conn: sqlite3.Connection) -> dict:
    r = conn.execute("SELECT COUNT(*) AS n, MIN(created_at) AS since FROM ai_log").fetchone()
    return {"count": r["n"], "since": r["since"]}
