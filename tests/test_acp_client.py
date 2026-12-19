"""Subprocess tests for the stdio ACP JSON-RPC 2.0 client."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from amplifier_acp_teams_workiq.acp_client import check_agent, run_agent_turn
from amplifier_acp_teams_workiq.config import AgentConfig

FAKE_ACP_SERVER = textwrap.dedent(
    """
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "fake-acp", "title": "Fake Soren", "version": "1.0"},
                    "agentCapabilities": {"loadSession": True},
                },
            })
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "sess-new-1"}})
        elif method == "session/load":
            sid = params["sessionId"]
            # Emit a history replay chunk to verify client clears it before prompt.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "messageId": "old-msg",
                        "content": {"type": "text", "text": "STALE REPLAY "},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/prompt":
            sid = params["sessionId"]
            prompt_text = params["prompt"][0]["text"]
            if "PASS_ME" in prompt_text:
                reply = "[[PASS]]"
            else:
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "title": "workiq / fetch",
                        },
                    },
                })
                reply = f"Echo({sid}): {prompt_text[:20]}"
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "messageId": "live-1",
                        "content": {"type": "text", "text": reply},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    """
).strip()


def _make_fake_agent(tmp_path: Path) -> AgentConfig:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER, encoding="utf-8")
    return AgentConfig(
        id="soren",
        display_name="Soren",
        command=sys.executable,
        args=[str(script)],
        cwd=str(tmp_path),
        timeout_seconds=15.0,
    )


@pytest.mark.asyncio
async def test_acp_check_new_load_and_pass(tmp_path: Path) -> None:
    agent = _make_fake_agent(tmp_path)

    chk = await check_agent(agent)
    assert chk.ok
    assert chk.load_session is True
    assert chk.session_id == "sess-new-1"

    # Fresh session + live status updates
    statuses: list[str] = []
    r1 = await run_agent_turn(agent, prompt_text="Hello Soren", on_status=statuses.append)
    assert r1.session_id == "sess-new-1"
    assert not r1.session_loaded
    assert not r1.passed
    assert r1.text == "Echo(sess-new-1): Hello Soren"
    assert statuses == ["Working… (workiq / fetch)", "Drafting reply…"]

    # Loaded session must discard replayed history chunk
    r2 = await run_agent_turn(agent, prompt_text="Follow up", prior_session_id="sess-saved-42")
    assert r2.session_id == "sess-saved-42"
    assert r2.session_loaded
    assert "STALE REPLAY" not in r2.text
    assert r2.text == "Echo(sess-saved-42): Follow up"

    # [[PASS]] handling
    r3 = await run_agent_turn(agent, prompt_text="PASS_ME")
    assert r3.passed
    assert r3.text == ""
