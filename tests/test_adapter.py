"""End-to-end tests for TeamsWorkIQAdapter polling, routing, echo guard, and continuity."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from amplifier_acp_teams_workiq.acp_client import AcpTurnResult
from amplifier_acp_teams_workiq.adapter import TeamsWorkIQAdapter
from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    PollingConfig,
)
from amplifier_acp_teams_workiq.store import StateStore
from amplifier_acp_teams_workiq.workiq_client import ChatSummary, WorkIQAuthError


class FakeWorkIQ:
    def __init__(self) -> None:
        self.chats: dict[str, list[dict[str, Any]]] = {}
        self.channels: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.replies: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self.sent_calls: list[tuple[str, str]] = []
        self.updated_calls: list[tuple[str, str, str]] = []
        self.reactions: list[tuple[str, str, str, str]] = []
        self._next_id = 9000

    async def close(self) -> None:
        return None

    async def get_me(self) -> dict[str, Any]:
        return {"id": "me-uid", "displayName": "Taylor"}

    async def list_recent_chats(self, top: int = 25) -> list[ChatSummary]:
        out: list[ChatSummary] = []
        for cid, msgs in self.chats.items():
            latest = msgs[0] if msgs else None
            out.append(
                ChatSummary(
                    chat_id=cid,
                    topic=cid,
                    chat_type="group",
                    last_updated=latest["createdDateTime"] if latest else "",
                    last_message_id=latest["id"] if latest else None,
                    last_message_at=latest["createdDateTime"] if latest else None,
                    last_sender_name="User",
                    last_preview_html=latest["body"]["content"] if latest else None,
                )
            )
        return out[:top]

    async def list_chat_messages(self, chat_id: str, top: int = 20) -> list[dict[str, Any]]:
        return list(self.chats.get(chat_id, []))[:top]

    async def list_channel_messages(
        self, team_id: str, channel_id: str, top: int = 20
    ) -> list[dict[str, Any]]:
        return list(self.channels.get((team_id, channel_id), []))[:top]

    async def list_channel_replies(
        self, team_id: str, channel_id: str, message_id: str, top: int = 20
    ) -> list[dict[str, Any]]:
        return list(self.replies.get((team_id, channel_id, message_id), []))[:top]

    async def send_chat_message(self, chat_id: str, html_body: str) -> dict[str, Any]:
        self._next_id += 1
        msg = {
            "id": str(self._next_id),
            "createdDateTime": f"2026-12-18T22:00:{self._next_id % 60:02d}Z",
            "messageType": "message",
            "from": {"user": {"id": "me-uid", "displayName": "Taylor"}},
            "body": {"contentType": "html", "content": html_body},
        }
        # Prepend newest-first just like Graph API.
        self.chats.setdefault(chat_id, []).insert(0, msg)
        self.sent_calls.append((chat_id, html_body))
        return msg

    async def send_channel_message(
        self, team_id: str, channel_id: str, html_body: str, *, reply_to_id: str | None = None
    ) -> dict[str, Any]:
        self._next_id += 1
        msg = {
            "id": str(self._next_id),
            "createdDateTime": "2026-12-18T22:01:00Z",
            "messageType": "message",
            "from": {"user": {"id": "me-uid", "displayName": "Taylor"}},
            "body": {"contentType": "html", "content": html_body},
        }
        assert reply_to_id is not None
        self.replies.setdefault((team_id, channel_id, reply_to_id), []).insert(0, msg)
        self.sent_calls.append((f"{team_id}/{channel_id}/{reply_to_id}", html_body))
        return msg

    async def update_chat_message(self, chat_id: str, message_id: str, html_body: str) -> None:
        self.updated_calls.append((chat_id, message_id, html_body))
        for m in self.chats.get(chat_id, []):
            if m["id"] == message_id:
                m["body"]["content"] = html_body

    async def update_channel_message(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        html_body: str,
        *,
        reply_to_id: str | None = None,
    ) -> None:
        self.updated_calls.append((f"{team_id}/{channel_id}/{reply_to_id}", message_id, html_body))

    async def set_chat_reaction(self, chat_id: str, message_id: str, reaction_type: str) -> None:
        self.reactions.append(("set", chat_id, message_id, reaction_type))

    async def unset_chat_reaction(self, chat_id: str, message_id: str, reaction_type: str) -> None:
        self.reactions.append(("unset", chat_id, message_id, reaction_type))

    async def set_channel_reaction(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        reaction_type: str,
        *,
        reply_to_id: str | None = None,
    ) -> None:
        self.reactions.append(("set", f"{team_id}/{channel_id}", message_id, reaction_type))

    async def unset_channel_reaction(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        reaction_type: str,
        *,
        reply_to_id: str | None = None,
    ) -> None:
        self.reactions.append(("unset", f"{team_id}/{channel_id}", message_id, reaction_type))


def _graph_msg(msg_id: str, text: str, sender_id: str = "teammate-1", name: str = "Alex") -> dict[str, Any]:
    return {
        "id": msg_id,
        "createdDateTime": f"2026-12-18T21:10:{int(msg_id[-2:]) % 60:02d}Z",
        "messageType": "message",
        "from": {"user": {"id": sender_id, "displayName": name}},
        "body": {"contentType": "html", "content": f"<p>{text}</p>"},
    }


def _make_config(tmp_path: Path) -> AdapterConfig:
    return AdapterConfig(
        state_dir=str(tmp_path / "state"),
        agents={
            "soren": AgentConfig(id="soren", display_name="Soren", command="/bin/true"),
            "vigil": AgentConfig(id="vigil", display_name="Vigil", command="/bin/true"),
        },
        chats=[
            ChatRuleConfig(
                kind="chat",
                chat_id="19:dedicated",
                label="Dedicated Soren",
                trigger="all",
                default_agent="soren",
                allowed_agents=["soren", "vigil"],
            ),
            ChatRuleConfig(
                kind="chat",
                chat_id="19:shared",
                label="Shared Room",
                trigger="prefix",
                allowed_agents=["soren", "vigil"],
            ),
            ChatRuleConfig(
                kind="channel",
                team_id="team-1",
                channel_id="chan-1",
                label="Engineering",
                trigger="prefix",
                allowed_agents=["soren"],
            ),
        ],
    )


@pytest.mark.asyncio
async def test_baseline_routing_echo_firewall_and_session_continuity(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    wiq = FakeWorkIQ()
    wiq.chats["19:dedicated"] = [_graph_msg("101", "Old message before adapter started")]
    wiq.chats["19:shared"] = [_graph_msg("201", "@Soren old history")]
    wiq.channels[("team-1", "chan-1")] = [_graph_msg("301", "Old channel thread")]

    calls: list[tuple[str, str | None]] = []

    async def fake_runner(
        agent: AgentConfig, prompt: str, prior_session: str | None
    ) -> AcpTurnResult:
        calls.append((agent.id, prior_session))
        if "STAY_SILENT" in prompt:
            return AcpTurnResult(
                session_id=prior_session or f"sess-{agent.id}",
                text="",
                passed=True,
                stop_reason="end_turn",
                agent_info={},
                session_loaded=bool(prior_session),
            )
        return AcpTurnResult(
            session_id=prior_session or f"sess-{agent.id}-1",
            text=f"Reply from {agent.display_name}",
            passed=False,
            stop_reason="end_turn",
            agent_info={},
            session_loaded=bool(prior_session),
        )

    store = StateStore(tmp_path / "state.sqlite3")
    adapter = TeamsWorkIQAdapter(
        cfg, workiq=wiq, store=store, turn_runner=fake_runner  # type: ignore[arg-type]
    )
    try:
        # 1. Baseline poll: must NOT wake any agent on historical messages.
        s1 = await adapter.poll_once(force_channels=True)
        assert s1.turns_dispatched == 0
        assert len(wiq.sent_calls) == 0

        # 2. New message in dedicated chat + human chatter & @Vigil in shared chat.
        wiq.chats["19:dedicated"].insert(
            0, _graph_msg("102", "Draft my standup", sender_id="me-uid", name="Taylor")
        )
        wiq.chats["19:shared"].insert(0, _graph_msg("202", "Hey folks, lunch?"))
        wiq.chats["19:shared"].insert(0, _graph_msg("203", "@Vigil track this follow-up"))

        s2 = await adapter.poll_once()
        assert s2.turns_dispatched == 2
        assert s2.replies_sent == 2
        assert [c[0] for c in calls] == ["soren", "vigil"]
        # Working placeholders were created and then updated in-place with the final replies.
        assert "Working…" in wiq.sent_calls[0][1]
        assert "Working…" in wiq.sent_calls[1][1]
        assert "Reply from Soren" in wiq.updated_calls[0][2]
        assert "Reply from Vigil" in wiq.updated_calls[1][2]
        assert ("set", "19:dedicated", "102", "👀") in wiq.reactions
        assert ("unset", "19:dedicated", "102", "👀") in wiq.reactions

        # 3. Next poll observes the adapter's OWN posted replies: MUST NOT echo-loop!
        s3 = await adapter.poll_once()
        assert s3.turns_dispatched == 0
        assert s3.replies_sent == 0

        # 4. Second message in dedicated chat reuses Soren's saved ACP session!
        wiq.chats["19:dedicated"].insert(0, _graph_msg("103", "Add one more bullet"))
        s4 = await adapter.poll_once()
        assert s4.turns_dispatched == 1
        assert calls[-1] == ("soren", "sess-soren-1")

        # 5. [[PASS]] does not count as a reply sent, updates placeholder cleanly, clears reaction.
        wiq.chats["19:dedicated"].insert(0, _graph_msg("104", "STAY_SILENT"))
        s5 = await adapter.poll_once()
        assert s5.turns_dispatched == 1
        assert s5.passed == 1
        assert s5.replies_sent == 0
        assert "No reply needed." in wiq.updated_calls[-1][2]

        # 6. Channel thread reply addressed to @Soren posts back into that thread.
        wiq.replies[("team-1", "chan-1", "301")] = [_graph_msg("302", "@Soren summarize thread")]
        s6 = await adapter.poll_once(force_channels=True)
        assert s6.turns_dispatched == 1
        assert s6.replies_sent == 1
        assert wiq.sent_calls[-1][0] == "team-1/chan-1/301"
        assert "Reply from Soren" in wiq.updated_calls[-1][2]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_auth_required_bubbles_once_writes_status_and_clears_on_recovery(
    tmp_path: Path,
) -> None:
    class AuthFlakyWorkIQ(FakeWorkIQ):
        def __init__(self) -> None:
            super().__init__()
            self.fail_auth = True
            self.calls = 0

        async def get_me(self) -> dict[str, Any]:
            self.calls += 1
            if self.fail_auth:
                raise WorkIQAuthError(
                    "WorkIQ re-authentication required: AADSTS530084",
                    remedy="Run workiq auth login --account user@microsoft.com",
                )
            return await super().get_me()

    wiq = AuthFlakyWorkIQ()
    alerts: list[WorkIQAuthError] = []
    config = AdapterConfig(
        state_dir=str(tmp_path),
        polling=PollingConfig(chat_poll_seconds=0.01, max_backoff_seconds=0.02),
    )
    store = StateStore(tmp_path / "state.sqlite3")
    stop = asyncio.Event()

    adapter = TeamsWorkIQAdapter(
        config,
        workiq=wiq,  # type: ignore[arg-type]
        store=store,
        on_auth_required=alerts.append,
        dry_run=True,
    )
    try:
        task = asyncio.create_task(adapter.run_forever(stop_event=stop))
        # Wait until at least two auth failures occur; alert should still fire only once.
        for _ in range(50):
            if wiq.calls >= 2:
                break
            await asyncio.sleep(0.01)
        assert len(alerts) == 1
        status_path = tmp_path / "workiq-auth-status.json"
        assert status_path.is_file()
        doc = json.loads(status_path.read_text(encoding="utf-8"))
        assert doc["auth_required"] is True
        assert "user@microsoft.com" in doc["remedy"]

        # Recover authentication and confirm status file clears automatically.
        wiq.fail_auth = False
        for _ in range(50):
            if not status_path.exists():
                break
            await asyncio.sleep(0.01)
        assert not status_path.exists()
        stop.set()
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        store.close()
