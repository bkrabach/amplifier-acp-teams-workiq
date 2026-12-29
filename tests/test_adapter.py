"""End-to-end tests for TeamsWorkIQAdapter polling, routing, echo guard, and continuity."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from amplifier_acp_teams_workiq.acp_client import AcpTurnResult
from amplifier_acp_teams_workiq.adapter import AdaptivePollSchedule, TeamsWorkIQAdapter
from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    LoggingConfig,
    PollingConfig,
)
from amplifier_acp_teams_workiq.logging_utils import ErrorDeduplicator
from amplifier_acp_teams_workiq.store import StateStore
from amplifier_acp_teams_workiq.workiq_client import ChatSummary, WorkIQAuthError, WorkIQError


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


def test_adaptive_poll_schedule_tracks_chat_and_channel_independently() -> None:
    cfg = PollingConfig(
        chat_poll_seconds=3.0,
        channel_poll_seconds=15.0,
        adaptive_polling=True,
        idle_chat_poll_seconds=30.0,
        idle_channel_poll_seconds=90.0,
        idle_after_polls=3,
        idle_backoff_factor=2.0,
    )
    sched = AdaptivePollSchedule(cfg)

    # Quiet chat polls 1 & 2 stay at active cadence; channel counter & interval untouched
    assert sched.record_chat_poll(had_activity=False) == 3.0
    assert sched.record_chat_poll(had_activity=False) == 3.0
    assert not sched.is_chat_idle_backed_off
    assert sched.consecutive_idle_channel_polls == 0
    assert sched.current_channel_interval == 15.0

    # Quiet chat polls 3+ step up chat interval ONLY (never multiplying channel interval!)
    assert sched.record_chat_poll(had_activity=False) == 6.0
    assert sched.is_chat_idle_backed_off
    assert not sched.is_channel_idle_backed_off
    assert sched.current_channel_interval == 15.0
    assert sched.record_chat_poll(had_activity=False) == 12.0
    assert sched.record_chat_poll(had_activity=False) == 24.0
    assert sched.record_chat_poll(had_activity=False) == 30.0
    assert sched.record_chat_poll(had_activity=False) == 30.0
    assert sched.current_channel_interval == 15.0

    # Channel ticks step up channel interval independently
    assert sched.record_channel_poll(had_activity=False) == 15.0
    assert sched.record_channel_poll(had_activity=False) == 15.0
    assert sched.record_channel_poll(had_activity=False) == 30.0
    assert sched.record_channel_poll(had_activity=False) == 60.0
    assert sched.record_channel_poll(had_activity=False) == 90.0
    assert sched.is_channel_idle_backed_off

    # Chat activity snaps chat back without resetting channel interval
    assert sched.record_chat_poll(had_activity=True) == 3.0
    assert sched.consecutive_idle_chat_polls == 0
    assert not sched.is_chat_idle_backed_off
    assert sched.current_channel_interval == 90.0

    # Channel activity snaps channel back independently
    assert sched.record_channel_poll(had_activity=True) == 15.0
    assert sched.consecutive_idle_channel_polls == 0
    assert not sched.is_channel_idle_backed_off

    # Default PollingConfig has adaptive_polling=False (fixed legacy 3s/15s cadence)
    default_sched = AdaptivePollSchedule(PollingConfig())
    for _ in range(20):
        assert default_sched.record_chat_poll(had_activity=False) == 3.0
        assert default_sched.record_channel_poll(had_activity=False) == 15.0


@pytest.mark.asyncio
async def test_adapter_schedules_earliest_chat_or_channel_deadline_independently(
    tmp_path: Path,
) -> None:
    """Verify chats & channels track idle separately and wake at the earliest surface deadline."""
    wiq = FakeWorkIQ()
    wiq.chats["19:dedicated"] = [_graph_msg("101", "Baseline chat")]
    wiq.channels[("team-1", "chan-1")] = [_graph_msg("301", "Baseline channel")]

    now = [1000.0]
    cfg = AdapterConfig(
        state_dir=str(tmp_path / "state"),
        polling=PollingConfig(
            chat_poll_seconds=3.0,
            channel_poll_seconds=15.0,
            adaptive_polling=True,
            idle_chat_poll_seconds=30.0,
            idle_channel_poll_seconds=90.0,
            idle_after_polls=2,
            idle_backoff_factor=2.0,
        ),
        agents={"soren": AgentConfig(id="soren", display_name="Soren", command="/bin/true")},
        chats=[
            ChatRuleConfig(
                kind="chat",
                chat_id="19:dedicated",
                label="Dedicated",
                trigger="all",
                default_agent="soren",
            ),
            ChatRuleConfig(
                kind="channel",
                team_id="team-1",
                channel_id="chan-1",
                label="Eng",
                trigger="prefix",
                allowed_agents=["soren"],
            ),
        ],
    )
    store = StateStore(tmp_path / "state.sqlite3")
    adapter = TeamsWorkIQAdapter(
        cfg,
        workiq=wiq,  # type: ignore[arg-type]
        store=store,
        clock=lambda: now[0],
        dry_run=True,
    )
    try:
        # t=1000: both chats & channels baseline (1st quiet poll each -> chat=3s, channel=15s)
        delay, _ = await adapter._run_poll_step(3.0)
        assert delay == 3.0
        assert adapter._poll_schedule.consecutive_idle_chat_polls == 1
        assert adapter._poll_schedule.consecutive_idle_channel_polls == 1
        assert adapter._poll_schedule.current_channel_interval == 15.0

        # t=1003: chat due (2nd quiet -> chat=6s, next_chat=1009); channel NOT due (next_channel=1015)
        now[0] += delay
        delay, _ = await adapter._run_poll_step(3.0)
        assert delay == 6.0
        assert adapter._poll_schedule.consecutive_idle_chat_polls == 2
        assert adapter._poll_schedule.consecutive_idle_channel_polls == 1
        assert adapter._poll_schedule.current_channel_interval == 15.0

        # t=1009: chat due (3rd quiet -> chat=12s, next_chat=1021); channel due at 1015 -> delay=6s!
        now[0] += delay
        delay, _ = await adapter._run_poll_step(3.0)
        assert delay == 6.0  # wakes for channel at 1015 instead of overshooting to 1021!
        assert adapter._poll_schedule.current_chat_interval == 12.0
        assert adapter._poll_schedule.current_channel_interval == 15.0

        # t=1015: ONLY channel due (next_chat=1021 > 1015); channel 2nd quiet -> 30s (next_channel=1045)
        now[0] += delay
        delay, _ = await adapter._run_poll_step(3.0)
        assert delay == 6.0  # next wakeup is chat at 1021!
        assert adapter._poll_schedule.consecutive_idle_chat_polls == 3  # chats were NOT polled early!
        assert adapter._poll_schedule.consecutive_idle_channel_polls == 2
        assert adapter._poll_schedule.current_channel_interval == 30.0
    finally:
        store.close()

    # Channel-only config sleeps on channel cadence, not 3s chat cadence
    cfg_chan_only = AdapterConfig(
        state_dir=str(tmp_path / "state2"),
        polling=PollingConfig(chat_poll_seconds=3.0, channel_poll_seconds=15.0, adaptive_polling=False),
        agents={"soren": AgentConfig(id="soren", display_name="Soren", command="/bin/true")},
        chats=[
            ChatRuleConfig(
                kind="channel",
                team_id="team-1",
                channel_id="chan-1",
                label="Eng",
                trigger="prefix",
                allowed_agents=["soren"],
            )
        ],
    )
    store2 = StateStore(tmp_path / "state2.sqlite3")
    adapter2 = TeamsWorkIQAdapter(
        cfg_chan_only,
        workiq=wiq,  # type: ignore[arg-type]
        store=store2,
        clock=lambda: now[0],
        dry_run=True,
    )
    try:
        delay_ch, _ = await adapter2._run_poll_step(3.0)
        assert delay_ch == 15.0
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_adapter_adaptive_polling_and_error_deduplication_in_poll_loop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class FlakyFetchWorkIQ(FakeWorkIQ):
        def __init__(self) -> None:
            super().__init__()
            self.fail_mode: str | None = "fetch"

        async def list_recent_chats(self, top: int = 25) -> list[ChatSummary]:
            if self.fail_mode == "fetch":
                raise WorkIQError("Unknown tool: 'fetch'")
            if self.fail_mode == "unexpected":
                raise RuntimeError("boom unexpected")
            return await super().list_recent_chats(top=top)

    wiq = FlakyFetchWorkIQ()
    wiq.chats["19:dedicated"] = [_graph_msg("101", "Baseline message")]

    clock = [100.0]
    dedup = ErrorDeduplicator(summary_interval_seconds=60.0, clock=lambda: clock[0])

    cfg = AdapterConfig(
        state_dir=str(tmp_path / "state"),
        polling=PollingConfig(
            chat_poll_seconds=3.0,
            max_backoff_seconds=60.0,
            adaptive_polling=True,
            idle_chat_poll_seconds=30.0,
            idle_after_polls=2,
            idle_backoff_factor=2.0,
        ),
        logging=LoggingConfig(error_summary_interval_seconds=60.0),
        agents={"soren": AgentConfig(id="soren", display_name="Soren", command="/bin/true")},
        chats=[
            ChatRuleConfig(
                kind="chat",
                chat_id="19:dedicated",
                label="Dedicated",
                trigger="all",
                default_agent="soren",
            )
        ],
    )
    store = StateStore(tmp_path / "state.sqlite3")

    async def fake_runner(
        agent: AgentConfig, prompt: str, prior_session: str | None
    ) -> AcpTurnResult:
        return AcpTurnResult(
            session_id="sess-1",
            text="Done",
            passed=False,
            stop_reason="end_turn",
            agent_info={},
            session_loaded=False,
        )

    adapter = TeamsWorkIQAdapter(
        cfg,
        workiq=wiq,  # type: ignore[arg-type]
        store=store,
        turn_runner=fake_runner,  # type: ignore[arg-type]
        error_deduplicator=dedup,
        dry_run=True,
    )
    try:
        with caplog.at_level(logging.INFO, logger="amplifier_acp_teams_workiq"):
            # 1. Repeated identical WorkIQ errors: 1st logs full warning, next 4 suppressed
            backoff = 3.0
            for _ in range(5):
                _, backoff = await adapter._run_poll_step(backoff)
                clock[0] += 5.0
            err_records = [r for r in caplog.records if "Unknown tool: 'fetch'" in r.getMessage()]
            assert len(err_records) == 1

            # 2. After summary interval elapses, emits concise summary with count
            clock[0] += 60.0
            _, backoff = await adapter._run_poll_step(backoff)
            summary_records = [r for r in caplog.records if "suppressed 5x" in r.getMessage()]
            assert len(summary_records) == 1
            assert "total 6x" in summary_records[0].getMessage()

            # 3. Switch to unexpected RuntimeError: logs full traceback once, suppresses repeats
            wiq.fail_mode = "unexpected"
            clock[0] += 5.0
            _, backoff = await adapter._run_poll_step(backoff)
            for _ in range(3):
                clock[0] += 5.0
                _, backoff = await adapter._run_poll_step(backoff)
            tb_records = [r for r in caplog.records if "Unexpected poll failure" in r.getMessage()]
            assert len(tb_records) == 1
            assert tb_records[0].exc_info is not None

            # 4. Recover -> emits recovery summary for suppressed repeats
            wiq.fail_mode = None
            delay, backoff = await adapter._run_poll_step(backoff)
            assert any("Poll recovered after repeated error" in r.getMessage() for r in caplog.records)
            assert delay == 3.0  # 1st quiet (baseline) poll stays active

            # 5. Subsequent quiet polls step up adaptively
            delay2, backoff = await adapter._run_poll_step(backoff)
            assert delay2 == 6.0
            delay3, backoff = await adapter._run_poll_step(backoff)
            assert delay3 == 12.0

            # 6. New human message snaps immediately back to active 3.0s cadence
            wiq.chats["19:dedicated"].insert(0, _graph_msg("102", "Wake up Soren"))
            delay_active, backoff = await adapter._run_poll_step(backoff)
            assert delay_active == 3.0
    finally:
        store.close()
