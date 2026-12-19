"""Tests for SQLite durable state store."""

from __future__ import annotations

from pathlib import Path

from amplifier_acp_teams_workiq.store import StateStore


def test_store_cursors_dedupe_history_sent_and_sessions(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    try:
        assert not store.is_baselined("chat:1")
        store.mark_baselined("chat:1", "m-100")
        assert store.is_baselined("chat:1")
        assert store.get_last_preview_id("chat:1") == "m-100"

        assert store.record_seen(
            conversation_key="chat:1",
            message_id="m-1",
            created_at="2026-12-18T20:00:00Z",
            sender_id="u-1",
            sender_name="Alice",
            body_text="First",
        )
        # Duplicate insert returns False.
        assert not store.record_seen(
            conversation_key="chat:1",
            message_id="m-1",
            created_at="2026-12-18T20:00:00Z",
            sender_id="u-1",
            sender_name="Alice",
            body_text="First",
        )
        store.record_seen(
            conversation_key="chat:1",
            message_id="m-2",
            created_at="2026-12-18T20:01:00Z",
            sender_id="u-2",
            sender_name="Bob",
            body_text="Second",
        )

        hist = store.recent_history("chat:1", limit=10, exclude_message_id="m-2")
        assert [h.message_id for h in hist] == ["m-1"]

        assert not store.is_sent_by_adapter("reply-1")
        store.record_sent(
            message_id="reply-1",
            conversation_key="chat:1",
            agent_id="soren",
            trigger_message_id="m-2",
            body_text="Agent reply",
        )
        assert store.is_sent_by_adapter("reply-1")

        assert store.get_session("chat:1", "soren") is None
        store.bind_session("chat:1", "soren", "sess-abc")
        assert store.get_session("chat:1", "soren") == "sess-abc"

        did = store.start_delivery(
            conversation_key="chat:1", trigger_message_id="m-2", agent_id="soren"
        )
        store.finish_delivery(did, status="sent", reply_message_id="reply-1")
        deliveries = store.recent_deliveries(limit=5)
        assert len(deliveries) == 1
        assert deliveries[0].status == "sent"
        assert deliveries[0].reply_message_id == "reply-1"
    finally:
        store.close()
