"""Tests for configuration validation, persistence, and argv construction."""

from __future__ import annotations

from pathlib import Path

import pytest

from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    load_config,
    save_config,
)


def _sample_agent(agent_id: str = "soren") -> AgentConfig:
    return AgentConfig(
        id=agent_id,
        display_name=agent_id.title(),
        command="/usr/local/bin/agent-instance",
        args=["acp", "--home", f"/tmp/{agent_id}"],
        token_file=f"/tmp/{agent_id}/acp-token",
        cwd=f"/tmp/{agent_id}/workspace",
    )


def test_config_roundtrip_and_permissions(tmp_path: Path) -> None:
    cfg = AdapterConfig(
        state_dir=str(tmp_path / "state"),
        agents={"soren": _sample_agent("soren")},
        chats=[
            ChatRuleConfig(
                kind="chat",
                chat_id="19:test@thread.v2",
                label="Dedicated",
                trigger="all",
                default_agent="soren",
            )
        ],
    )
    path = tmp_path / "config.json"
    saved = save_config(cfg, path)
    assert saved == path
    assert (path.stat().st_mode & 0o777) == 0o600

    loaded = load_config(path)
    assert "soren" in loaded.agents
    assert loaded.agents["soren"].display_name == "Soren"
    assert len(loaded.chats) == 1
    assert loaded.chats[0].trigger == "all"


def test_build_argv_appends_token_file_once() -> None:
    agent = _sample_agent("soren")
    argv = agent.build_argv()
    assert argv[-2:] == ["--token-file", "/tmp/soren/acp-token"]

    agent.args.extend(["--token-file", "/explicit/token"])
    argv2 = agent.build_argv()
    assert argv2.count("--token-file") == 1


def test_validation_rejects_all_trigger_without_default_agent() -> None:
    cfg = AdapterConfig(
        agents={"soren": _sample_agent("soren")},
        chats=[ChatRuleConfig(kind="chat", chat_id="19:a@thread.v2", trigger="all")],
    )
    with pytest.raises(ValueError, match="requires default_agent"):
        cfg.validate()


def test_validation_rejects_unknown_agent_and_duplicates() -> None:
    cfg = AdapterConfig(
        agents={"soren": _sample_agent("soren")},
        chats=[
            ChatRuleConfig(
                kind="chat",
                chat_id="19:a@thread.v2",
                trigger="prefix",
                allowed_agents=["ghost"],
            )
        ],
    )
    with pytest.raises(ValueError, match="unknown allowed agent"):
        cfg.validate()

    dup = AdapterConfig(
        agents={"soren": _sample_agent("soren")},
        chats=[
            ChatRuleConfig(kind="chat", chat_id="19:a@thread.v2", trigger="prefix"),
            ChatRuleConfig(kind="chat", chat_id="19:a@thread.v2", trigger="prefix"),
        ],
    )
    with pytest.raises(ValueError, match="Duplicate allowlist rule"):
        dup.validate()
