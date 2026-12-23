"""SQLite storage: API keys, conversations, usage and the persisted runtime config.

Every statement is parameterised. Column names in ``update_conversation`` come from a fixed
allow-list, never from the request.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    key_hash TEXT NOT NULL UNIQUE,
    key_hint TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    title TEXT NOT NULL,
    system_prompt TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations (owner, updated_at DESC);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    conversation_id TEXT NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    reasoning TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages (conversation_id, seq);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    owner TEXT NOT NULL,
    model TEXT NOT NULL,
    outcome TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    first_token_ms REAL,
    total_ms REAL NOT NULL,
    tokens_per_second REAL
);
CREATE INDEX IF NOT EXISTS idx_usage_created ON usage (created_at);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        with self._tx() as c:
            c.executescript(SCHEMA)
        try:
            path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._conn:
            yield self._conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def _one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    # --- settings -------------------------------------------------------------------------

    def get_setting(self, key: str) -> Any | None:
        row = self._one("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else None

    def set_setting(self, key: str, value: Any) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    # --- API keys -------------------------------------------------------------------------

    def add_key(self, name: str, role: str, key_hash: str, key_hint: str) -> dict[str, Any]:
        key_id = "key_" + uuid.uuid4().hex[:16]
        with self._tx() as c:
            c.execute(
                "INSERT INTO api_keys (id, name, role, key_hash, key_hint, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key_id, name, role, key_hash, key_hint, time.time()),
            )
        return next(k for k in self.list_keys() if k["id"] == key_id)

    def list_keys(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, name, role, key_hint, created_at, last_used_at FROM api_keys "
            "ORDER BY created_at"
        )

    def find_key(self, key_hash: str) -> dict[str, Any] | None:
        return self._one("SELECT id, name, role FROM api_keys WHERE key_hash = ?", (key_hash,))

    def touch_key(self, key_id: str) -> None:
        now = time.time()
        with self._tx() as c:  # at most one write a minute per key
            c.execute(
                "UPDATE api_keys SET last_used_at = ? "
                "WHERE id = ? AND (last_used_at IS NULL OR last_used_at < ?)",
                (now, key_id, now - 60),
            )

    def delete_key(self, key_id: str) -> bool:
        """Revoke a key and erase the conversations that only that key could read."""
        with self._tx() as c:
            c.execute("DELETE FROM conversations WHERE owner = ?", (key_id,))
            return c.execute("DELETE FROM api_keys WHERE id = ?", (key_id,)).rowcount > 0

    # --- conversations --------------------------------------------------------------------

    def create_conversation(self, owner: str, title: str, system_prompt: str) -> dict[str, Any]:
        cid, now = uuid.uuid4().hex, time.time()
        with self._tx() as c:
            c.execute(
                "INSERT INTO conversations (id, owner, title, system_prompt, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (cid, owner, title, system_prompt, now, now),
            )
        return self.get_conversation(owner, cid)  # type: ignore[return-value]

    def list_conversations(self, owner: str, limit: int = 200) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, title, created_at, updated_at FROM conversations "
            "WHERE owner = ? ORDER BY updated_at DESC LIMIT ?",
            (owner, limit),
        )

    def get_conversation(self, owner: str, cid: str) -> dict[str, Any] | None:
        conv = self._one(
            "SELECT id, title, system_prompt, created_at, updated_at FROM conversations "
            "WHERE id = ? AND owner = ?",
            (cid, owner),
        )
        if conv is None:
            return None
        rows = self._all(
            "SELECT id, role, content, reasoning, meta, created_at FROM messages "
            "WHERE conversation_id = ? ORDER BY seq",
            (cid,),
        )
        conv["messages"] = [{**r, "meta": json.loads(r["meta"])} for r in rows]
        return conv

    def update_conversation(self, owner: str, cid: str, **fields: str) -> bool:
        allowed = [f for f in ("title", "system_prompt") if fields.get(f) is not None]
        assignments = "".join(f"{f} = ?, " for f in allowed)
        with self._tx() as c:
            cur = c.execute(
                f"UPDATE conversations SET {assignments}updated_at = ? "  # noqa: S608 - allow-list above
                "WHERE id = ? AND owner = ?",
                (*(fields[f] for f in allowed), time.time(), cid, owner),
            )
            return cur.rowcount > 0

    def delete_conversation(self, owner: str, cid: str) -> bool:
        with self._tx() as c:
            cur = c.execute("DELETE FROM conversations WHERE id = ? AND owner = ?", (cid, owner))
            return cur.rowcount > 0

    def add_message(
        self, owner: str, cid: str, role: str, content: str, reasoning: str, meta: dict
    ) -> dict[str, Any] | None:
        mid, now = uuid.uuid4().hex, time.time()
        with self._tx() as c:
            cur = c.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ? AND owner = ?",
                (now, cid, owner),
            )
            if cur.rowcount == 0:
                return None
            c.execute(
                "INSERT INTO messages (id, conversation_id, role, content, reasoning, meta,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (mid, cid, role, content, reasoning, json.dumps(meta), now),
            )
        return {
            "id": mid, "role": role, "content": content,
            "reasoning": reasoning, "meta": meta, "created_at": now,
        }

    def truncate_from(self, owner: str, cid: str, message_id: str) -> int:
        """Delete a message and everything after it (used by regenerate)."""
        with self._tx() as c:
            return c.execute(
                "DELETE FROM messages WHERE conversation_id = ? AND seq >= ("
                "  SELECT m.seq FROM messages m JOIN conversations v ON v.id = m.conversation_id"
                "  WHERE m.id = ? AND v.id = ? AND v.owner = ?)",
                (cid, message_id, cid, owner),
            ).rowcount

    # --- usage ----------------------------------------------------------------------------

    def record_usage(self, **row: Any) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO usage (created_at, owner, model, outcome, prompt_tokens,"
                " completion_tokens, first_token_ms, total_ms, tokens_per_second)"
                " VALUES (:created_at, :owner, :model, :outcome, :prompt_tokens,"
                " :completion_tokens, :first_token_ms, :total_ms, :tokens_per_second)",
                row,
            )

    def usage_summary(self) -> dict[str, Any]:
        def totals(since: float) -> dict[str, Any]:
            return self._one(
                "SELECT COUNT(*) AS requests, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
                " COALESCE(SUM(outcome IN ('error', 'timeout')), 0) AS failures"
                " FROM usage WHERE created_at >= ?",
                (since,),
            )  # type: ignore[return-value]

        recent = self._all(
            "SELECT created_at, model, outcome, prompt_tokens, completion_tokens, first_token_ms,"
            " total_ms, tokens_per_second FROM usage ORDER BY id DESC LIMIT 100"
        )

        def percentile(field: str, q: float) -> float | None:
            values = sorted(r[field] for r in recent if r[field] is not None)
            return values[min(len(values) - 1, int(len(values) * q))] if values else None

        return {
            "all_time": totals(0),
            "last_24h": totals(time.time() - 86_400),
            "latency": {
                "sample_size": len(recent),
                "first_token_ms_p50": percentile("first_token_ms", 0.5),
                "first_token_ms_p95": percentile("first_token_ms", 0.95),
                "total_ms_p50": percentile("total_ms", 0.5),
                "tokens_per_second_p50": percentile("tokens_per_second", 0.5),
            },
            "recent": recent[:20],
        }
