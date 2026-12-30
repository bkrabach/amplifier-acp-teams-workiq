"""CLI smoke tests via Click CliRunner."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from amplifier_acp_teams_workiq.cli import main


def test_cli_init_add_status_and_launchagent(tmp_path: Path) -> None:
    runner = CliRunner()
    cfg_path = tmp_path / "config.json"

    r_init = runner.invoke(main, ["--config", str(cfg_path), "init", "--no-auto-detect"])
    assert r_init.exit_code == 0, r_init.output
    assert cfg_path.is_file()

    r_agent = runner.invoke(
        main,
        [
            "--config",
            str(cfg_path),
            "add-agent",
            "soren",
            "--name",
            "Soren",
            "--command",
            "/usr/local/bin/agent-instance",
            "--arg",
            "acp",
            "--cwd",
            str(tmp_path),
        ],
    )
    assert r_agent.exit_code == 0, r_agent.output

    r_chat = runner.invoke(
        main,
        [
            "--config",
            str(cfg_path),
            "add-chat",
            "19:demo@thread.v2",
            "--label",
            "Demo Chat",
            "--trigger",
            "all",
            "--default-agent",
            "soren",
        ],
    )
    assert r_chat.exit_code == 0, r_chat.output

    r_status = runner.invoke(main, ["--config", str(cfg_path), "status"])
    assert r_status.exit_code == 0, r_status.output
    assert "soren" in r_status.output
    assert "Demo Chat" in r_status.output

    r_plist = runner.invoke(main, ["--config", str(cfg_path), "launchagent"])
    assert r_plist.exit_code == 0, r_plist.output
    assert "io.constellation.teams-workiq-adapter" in r_plist.output
    assert "--log-file" in r_plist.output
    assert "adapter.log" in r_plist.output

    r_rm_chat = runner.invoke(main, ["--config", str(cfg_path), "remove-chat", "19:demo@thread.v2"])
    assert r_rm_chat.exit_code == 0, r_rm_chat.output

    r_rm_agent = runner.invoke(main, ["--config", str(cfg_path), "remove-agent", "soren"])
    assert r_rm_agent.exit_code == 0, r_rm_agent.output


def test_cli_add_remote_wss_agent_and_status(tmp_path: Path) -> None:
    runner = CliRunner()
    cfg_path = tmp_path / "config.json"

    r_init = runner.invoke(main, ["--config", str(cfg_path), "init", "--no-auto-detect"])
    assert r_init.exit_code == 0, r_init.output

    # Missing auth on wss agent fails cleanly with ClickException
    r_bad = runner.invoke(
        main,
        [
            "--config",
            str(cfg_path),
            "add-agent",
            "field-support",
            "--name",
            "Field Support",
            "--transport",
            "wss",
            "--url",
            "wss://agent-host.example.ts.net:8443/api/v1/acp",
            "--cwd",
            "/srv/agent/workspace",
        ],
    )
    assert r_bad.exit_code != 0
    assert "requires token_file, token_env, or token" in r_bad.output

    # Default relative cwd "." on wss agent fails cleanly with ClickException
    r_bad_cwd = runner.invoke(
        main,
        [
            "--config",
            str(cfg_path),
            "add-agent",
            "field-support",
            "--name",
            "Field Support",
            "--transport",
            "wss",
            "--url",
            "wss://agent-host.example.ts.net:8443/api/v1/acp",
            "--token-env",
            "RING_ACP_TOKEN",
        ],
    )
    assert r_bad_cwd.exit_code != 0
    assert "explicit absolute remote cwd" in r_bad_cwd.output

    r_ok = runner.invoke(
        main,
        [
            "--config",
            str(cfg_path),
            "add-agent",
            "field-support",
            "--name",
            "Field Support",
            "--transport",
            "wss",
            "--url",
            "https://agent-host.example.ts.net:8443",
            "--token-env",
            "RING_ACP_TOKEN",
            "--tls-sha256",
            "a" * 64,
            "--cwd",
            "/srv/agent/workspace",
        ],
    )
    assert r_ok.exit_code == 0, r_ok.output
    assert "transport=wss" in r_ok.output

    r_status = runner.invoke(main, ["--config", str(cfg_path), "status"])
    assert r_status.exit_code == 0, r_status.output
    assert "field-support (wss)" in r_status.output
    assert "Polling: fixed=" in r_status.output

    # --tls-sha256 help clarifies served leaf pin vs --ca-cert
    r_help = runner.invoke(main, ["add-agent", "--help"])
    assert r_help.exit_code == 0
    assert "leaf" in r_help.output.lower()
    assert "--ca-cert" in r_help.output
