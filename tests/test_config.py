"""Tests for configuration validation, persistence, and argv construction."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    LoggingConfig,
    PollingConfig,
    load_config,
    normalize_acp_wss_url,
    normalize_tls_sha256,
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


def test_normalize_wss_url_and_tls_sha256() -> None:
    assert normalize_acp_wss_url("https://host.ts.net:8443") == "wss://host.ts.net:8443/api/v1/acp"
    assert normalize_acp_wss_url("wss://host.ts.net:8443/") == "wss://host.ts.net:8443/api/v1/acp"
    assert (
        normalize_acp_wss_url("wss://host.ts.net:8443/api/v1/acp")
        == "wss://host.ts.net:8443/api/v1/acp"
    )
    assert (
        normalize_acp_wss_url("wss://host.ts.net:8443/api/v1/acp/")
        == "wss://host.ts.net:8443/api/v1/acp"
    )
    assert (
        normalize_acp_wss_url("https://host.ts.net/agents/ring/api/v1/acp/#frag")
        == "wss://host.ts.net/agents/ring/api/v1/acp"
    )
    assert (
        normalize_acp_wss_url("https://host.ts.net:8443/welcome#frag")
        == "wss://host.ts.net:8443/api/v1/acp"
    )

    with pytest.raises(ValueError, match="wss:// or https://"):
        normalize_acp_wss_url("http://host.ts.net:8443")
    with pytest.raises(ValueError, match="wss:// or https://"):
        normalize_acp_wss_url("ws://host.ts.net:8443/api/v1/acp")
    with pytest.raises(ValueError, match="token_file/token_env"):
        normalize_acp_wss_url("wss://user:pass@host.ts.net:8443/api/v1/acp")
    with pytest.raises(ValueError, match="query parameters"):
        normalize_acp_wss_url("wss://host.ts.net:8443/api/v1/acp?token=secret")

    raw_hex = "a" * 64
    colon_upper = "SHA256:" + ":".join(["AA"] * 32)
    assert normalize_tls_sha256(colon_upper) == raw_hex
    with pytest.raises(ValueError, match="64-character hex"):
        normalize_tls_sha256("not-a-sha256")


def test_wss_agent_config_roundtrip_and_secret_redaction(tmp_path: Path) -> None:
    token_file = tmp_path / "acp-token"
    token_file.write_text("super-secret-token-value\n", encoding="utf-8")
    if os.name == "posix":
        token_file.chmod(0o600)
    agent = AgentConfig(
        id="field-support",
        display_name="Field Support",
        transport="wss",
        url="https://agent-host.example.ts.net:8443",
        token_file=str(token_file),
        tls_sha256="SHA256:" + ":".join(["AB"] * 32),
        cwd="/srv/agent/workspace",
    )
    cfg = AdapterConfig(
        state_dir=str(tmp_path / "state"),
        polling=PollingConfig(
            chat_poll_seconds=3.0,
            adaptive_polling=True,
            idle_chat_poll_seconds=30.0,
            idle_channel_poll_seconds=90.0,
            idle_after_polls=8,
        ),
        logging=LoggingConfig(
            file_path=str(tmp_path / "adapter.log"),
            max_bytes=2 * 1024 * 1024,
            backup_count=2,
            error_summary_interval_seconds=120.0,
        ),
        agents={"field-support": agent},
    )
    cfg_path = tmp_path / "config.json"
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    loaded_agent = loaded.agents["field-support"]
    assert loaded_agent.transport == "wss"
    assert loaded_agent.resolved_wss_url() == "wss://agent-host.example.ts.net:8443/api/v1/acp"
    assert loaded_agent.resolve_bearer_token() == "super-secret-token-value"
    assert loaded_agent.normalized_tls_sha256() == "ab" * 32
    assert loaded.polling.adaptive_polling is True
    assert loaded.polling.idle_after_polls == 8
    assert loaded.logging.backup_count == 2

    # Inline token must never appear in repr(agent)
    inline = AgentConfig(
        id="inline",
        display_name="Inline",
        transport="wss",
        url="wss://host.ts.net:8443/api/v1/acp",
        token="do-not-print-this-token",
        cwd="/srv/agent/workspace",
    )
    inline.validate()
    assert "do-not-print-this-token" not in repr(inline)


def test_wss_agent_validation_and_legacy_config_compatibility(tmp_path: Path) -> None:
    # Missing auth on wss agent
    bad = AgentConfig(
        id="remote",
        display_name="Remote",
        transport="wss",
        url="wss://host.ts.net:8443/api/v1/acp",
        cwd="/srv/agent/workspace",
    )
    with pytest.raises(ValueError, match="requires token_file, token_env, or token"):
        bad.validate()

    # Remote WSS agent must specify an explicit absolute remote cwd (rejects default "." and relative)
    for bad_cwd in (".", "", "workspace", "~/workspace"):
        bad_cwd_agent = AgentConfig(
            id="remote",
            display_name="Remote",
            transport="wss",
            url="wss://host.ts.net:8443/api/v1/acp",
            token="tok",
            cwd=bad_cwd,
        )
        with pytest.raises(ValueError, match="explicit absolute remote cwd"):
            bad_cwd_agent.validate()

    # Windows absolute remote cwd is accepted on POSIX host too
    win_remote = AgentConfig(
        id="win-remote",
        display_name="Win Remote",
        transport="wss",
        url="wss://win-host.ts.net:8443/api/v1/acp",
        token="tok",
        cwd=r"C:\Users\agent\workspace",
    )
    win_remote.validate()

    # LoggingConfig rejects backup_count < 1 (0 disables RotatingFileHandler rotation)
    with pytest.raises(ValueError, match="backup_count must be >= 1"):
        LoggingConfig(backup_count=0).validate()

    # Legacy v0.1/v0.2 config without transport/adaptive/logging keys keeps fixed 3s/15s cadence
    legacy = {
        "workiq": {"bridge_url": "http://127.0.0.1:47910"},
        "polling": {"chat_poll_seconds": 3.0, "channel_poll_seconds": 15.0},
        "agents": {
            "soren": {
                "display_name": "Soren",
                "command": "/usr/local/bin/agent-instance",
                "args": ["acp"],
            }
        },
        "chats": [],
    }
    parsed = AdapterConfig.from_dict(legacy)
    assert parsed.agents["soren"].transport == "stdio"
    assert parsed.agents["soren"].cwd == "."
    assert parsed.polling.adaptive_polling is False
    assert parsed.polling.effective_idle_chat_poll_seconds() == 30.0
    assert parsed.logging.file_path is None

    # Bundled config.example.json must parse and validate cleanly
    example_path = Path(__file__).resolve().parents[1] / "config.example.json"
    example = AdapterConfig.from_dict(json.loads(example_path.read_text(encoding="utf-8")))
    assert example.agents["soren"].transport == "stdio"
    assert example.agents["remote-agent"].transport == "wss"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission checks")
def test_token_file_posix_security_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "private-bearer-token-abc"
    token_file = tmp_path / "acp-token"
    token_file.write_text(secret + "\n", encoding="utf-8")

    agent = AgentConfig(
        id="remote",
        display_name="Remote",
        transport="wss",
        url="wss://host.ts.net:8443/api/v1/acp",
        token_file=str(token_file),
        cwd="/srv/agent/workspace",
    )

    # Group/world readable permissions are rejected
    token_file.chmod(0o644)
    with pytest.raises(ValueError, match="permissions are too broad"):
        agent.resolve_bearer_token()

    token_file.chmod(0o640)
    with pytest.raises(ValueError, match="permissions are too broad"):
        agent.resolve_bearer_token()

    # Symlink token files are rejected even if target is 0600
    token_file.chmod(0o600)
    link_path = tmp_path / "token-link"
    link_path.symlink_to(token_file)
    link_agent = AgentConfig(
        id="remote-link",
        display_name="Remote Link",
        transport="wss",
        url="wss://host.ts.net:8443/api/v1/acp",
        token_file=str(link_path),
        cwd="/srv/agent/workspace",
    )
    with pytest.raises(ValueError, match="must not be a symlink"):
        link_agent.resolve_bearer_token()

    # Wrong owner UID is rejected
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    with pytest.raises(ValueError, match="owned by the current user"):
        agent.resolve_bearer_token()
    monkeypatch.undo()

    # 0600 owned regular file succeeds
    assert agent.resolve_bearer_token() == secret
