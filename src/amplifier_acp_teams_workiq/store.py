"""SQLite WAL durable state: dedupe, echo-loop firewall, ACP sessions, and delivery receipts."""

from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class HistoryEntry:
    message_id: str
    created_at: str
    sender_id: str
    sender_name: str
    body_text: str
    is_agent_reply: bool
    agent_id: str | None


@dataclass(slots=True)
class DeliveryRecord:
    id: int
    conversation_key: str
    trigger_message_id: str
    agent_id: str
    status: str
    reply_message_id: str | None
    error: str | None
    created_at: float
    updated_at: float


class StateStore:
    """Thread-safe SQLite store for durable adapter bookkeeping."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS cursors (
                target_key TEXT PRIMARY KEY,
                baseline_initialized INTEGER NOT NULL DEFAULT 0,
                last_preview_id TEXT,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS seen_messages (
                conversation_key TEXT NOT NULL,
                message_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                sender_id TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                body_text TEXT NOT NULL,
                is_agent_reply INTEGER NOT NULL DEFAULT 0,
                agent_id TEXT,
                seen_at REAL NOT NULL,
                PRIMARY KEY (conversation_key, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_seen_conv_created
                ON seen_messages (conversation_key, created_at DESC, message_id DESC);

            CREATE TABLE IF NOT EXISTS sent_messages (
                message_id TEXT PRIMARY KEY,
                conversation_key TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                trigger_message_id TEXT NOT NULL,
                sent_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS acp_sessions (
                conversation_key TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (conversation_key, agent_id)
            );

            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_key TEXT NOT NULL,
                trigger_message_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reply_message_id TEXT,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_deliveries_recent
                ON deliveries (created_at DESC);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- Cursors & baseline -------------------------------------------------

    def is_baselined(self, target_key: str) -> bool:
        row = self._conn.execute(
            "SELECT baseline_initialized FROM cursors WHERE target_key = ?",
            (target_key,),
        ).fetchone()
        return bool(row and row["baseline_initialized"])

    def get_last_preview_id(self, target_key: str) -> str | None:
        row = self._conn.execute(
            "SELECT last_preview_id FROM cursors WHERE target_key = ?",
            (target_key,),
        ).fetchone()
        return row["last_preview_id"] if row else None

    def mark_baselined(self, target_key: str, last_preview_id: str | None = None) -> None:
        now = time.time()
        self._conn.execute(
            """
            INSERT INTO cursors (target_key, baseline_initialized, last_preview_id, updated_at)
            VALUES (?, 1, ?, ?)
            ON CONFLICT(target_key) DO UPDATE SET
                baseline_initialized = 1,
                last_preview_id = COALESCE(excluded.last_preview_id, cursors.last_preview_id),
                updated_at = excluded.updated_at
            """,
            (target_key, last_preview_id, now),
        )
        self._conn.commit()

    def set_last_preview_id(self, target_key: str, preview_id: str) -> None:
        now = time.time()
        self._conn.execute(
            """
            INSERT INTO cursors (target_key, baseline_initialized, last_preview_id, updated_at)
            VALUES (?, 0, ?, ?)
            ON CONFLICT(target_key) DO UPDATE SET
                last_preview_id = excluded.last_preview_id,
                updated_at = excluded.updated_at
            """,
            (target_key, preview_id, now),
        )
        self._conn.commit()

    # -- Dedupe & history ---------------------------------------------------

    def has_seen(self, conversation_key: str, message_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM seen_messages WHERE conversation_key = ? AND message_id = ?",
            (conversation_key, message_id),
        ).fetchone()
        return row is not None

    def record_seen(
        self,
        *,
        conversation_key: str,
        message_id: str,
        created_at: str,
        sender_id: str,
        sender_name: str,
        body_text: str,
        is_agent_reply: bool = False,
        agent_id: str | None = None,
    ) -> bool:
        """Record a message. Returns True if newly inserted, False if already seen."""
        now = time.time()
        cur = self._conn.execute(
            """
            INSERT OR IGNORE INTO seen_messages (
                conversation_key, message_id, created_at, sender_id, sender_name,
                body_text, is_agent_reply, agent_id, seen_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_key,
                message_id,
                created_at,
                sender_id,
                sender_name,
                body_text,
                1 if is_agent_reply else 0,
                agent_id,
                now,
            ),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def recent_history(
        self,
        conversation_key: str,
        limit: int = 15,
        exclude_message_id: str | None = None,
    ) -> list[HistoryEntry]:
        if limit <= 0:
            return []
        if exclude_message_id:
            rows = self._conn.execute(
                """
                SELECT message_id, created_at, sender_id, sender_name, body_text,
                       is_agent_reply, agent_id
                FROM seen_messages
                WHERE conversation_key = ? AND message_id != ?
                ORDER BY created_at DESC, message_id DESC
                LIMIT ?
                """,
                (conversation_key, exclude_message_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT message_id, created_at, sender_id, sender_name, body_text,
                       is_agent_reply, agent_id
                FROM seen_messages
                WHERE conversation_key = ?
                ORDER BY created_at DESC, message_id DESC
                LIMIT ?
                """,
                (conversation_key, limit),
            ).fetchall()
        entries = [
            HistoryEntry(
                message_id=r["message_id"],
                created_at=r["created_at"],
                sender_id=r["sender_id"],
                sender_name=r["sender_name"],
                body_text=r["body_text"],
                is_agent_reply=bool(r["is_agent_reply"]),
                agent_id=r["agent_id"],
            )
            for r in reversed(rows)
        ]
        return entries

    # -- Echo-loop firewall -------------------------------------------------

    def record_sent(
        self,
        *,
        message_id: str,
        conversation_key: str,
        agent_id: str,
        trigger_message_id: str,
        created_at: str = "",
        sender_id: str = "",
        sender_name: str = "",
        body_text: str = "",
    ) -> None:
        now = time.time()
        self._conn.execute(
            """
            INSERT OR REPLACE INTO sent_messages (
                message_id, conversation_key, agent_id, trigger_message_id, sent_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (message_id, conversation_key, agent_id, trigger_message_id, now),
        )
        if body_text:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO seen_messages (
                    conversation_key, message_id, created_at, sender_id, sender_name,
                    body_text, is_agent_reply, agent_id, seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    conversation_key,
                    message_id,
                    created_at or str(int(now * 1000)),
                    sender_id,
                    sender_name or agent_id,
                    body_text,
                    agent_id,
                    now,
                ),
            )
        self._conn.commit()

    def is_sent_by_adapter(self, message_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sent_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return row is not None

    # -- ACP session bindings -----------------------------------------------

    def get_session(self, conversation_key: str, agent_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT session_id FROM acp_sessions WHERE conversation_key = ? AND agent_id = ?",
            (conversation_key, agent_id),
        ).fetchone()
        return row["session_id"] if row else None

    def bind_session(self, conversation_key: str, agent_id: str, session_id: str) -> None:
        now = time.time()
        self._conn.execute(
            """
            INSERT INTO acp_sessions (conversation_key, agent_id, session_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(conversation_key, agent_id) DO UPDATE SET
                session_id = excluded.session_id,
                updated_at = excluded.updated_at
            """,
            (conversation_key, agent_id, session_id, now),
        )
        self._conn.commit()

    def list_sessions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT conversation_key, agent_id, session_id, updated_at
            FROM acp_sessions
            ORDER BY updated_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # -- Delivery receipts --------------------------------------------------

    def start_delivery(
        self, *, conversation_key: str, trigger_message_id: str, agent_id: str
    ) -> int:
        now = time.time()
        cur = self._conn.execute(
            """
            INSERT INTO deliveries (
                conversation_key, trigger_message_id, agent_id, status,
                reply_message_id, error, created_at, updated_at
            )
            VALUES (?, ?, ?, 'running', NULL, NULL, ?, ?)
            """,
            (conversation_key, trigger_message_id, agent_id, now, now),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def finish_delivery(
        self,
        delivery_id: int,
        *,
        status: str,
        reply_message_id: str | None = None,
        error: str | None = None,
    ) -> None:
        now = time.time()
        self._conn.execute(
            """
            UPDATE deliveries
            SET status = ?, reply_message_id = ?, error = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, reply_message_id, error, now, delivery_id),
        )
        self._conn.commit()

    def recent_deliveries(self, limit: int = 20) -> list[DeliveryRecord]:
        rows = self._conn.execute(
            """
            SELECT id, conversation_key, trigger_message_id, agent_id, status,
                   reply_message_id, error, created_at, updated_at
            FROM deliveries
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [DeliveryRecord(**dict(r)) for r in rows]
