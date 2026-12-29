"""Thin click-based CLI wrapping the amplifier_acp_teams_workiq library."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from pathlib import Path
from typing import Literal

import click

from amplifier_acp_teams_workiq.acp_client import check_agent
from amplifier_acp_teams_workiq.adapter import TeamsWorkIQAdapter
from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    default_config_path,
    discover_local_constellation_agents,
    load_config,
    save_config,
)
from amplifier_acp_teams_workiq.launchagent import (
    DEFAULT_LABEL,
    build_launchagent_plist,
    render_launchagent_xml,
    write_launchagent_plist,
)
from amplifier_acp_teams_workiq.logging_utils import configure_logging
from amplifier_acp_teams_workiq.routing import html_to_text
from amplifier_acp_teams_workiq.store import StateStore
from amplifier_acp_teams_workiq.workiq_client import WorkIQClient


def _configure_logging(verbose: bool) -> None:
    configure_logging(verbose=verbose)


def _upsert_rule(config: AdapterConfig, new_rule: ChatRuleConfig) -> None:
    config.chats = [r for r in config.chats if r.target_key != new_rule.target_key]
    config.chats.append(new_rule)


@click.group()
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help=f"Path to adapter config JSON (default: {default_config_path()}).",
)
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging.")
@click.pass_context
def main(ctx: click.Context, config_path: Path | None, verbose: bool) -> None:
    """WorkIQ-backed Microsoft Teams adapter for Amplifier Constellation ACP agents."""
    _configure_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path or default_config_path()
    ctx.obj["verbose"] = verbose


@main.command()
@click.option("--force", is_flag=True, help="Overwrite existing config file.")
@click.option(
    "--auto-detect/--no-auto-detect",
    default=True,
    help="Auto-detect running local macOS Constellation agent instances (e.g., Soren).",
)
@click.option(
    "--agent",
    "only_agents",
    multiple=True,
    help="Limit auto-detected agents to these IDs (e.g., --agent soren).",
)
@click.pass_context
def init(
    ctx: click.Context,
    force: bool,
    auto_detect: bool,
    only_agents: tuple[str, ...],
) -> None:
    """Create a starter runtime config file in the private state directory."""
    cfg_path: Path = ctx.obj["config_path"]
    if cfg_path.exists() and not force:
        raise click.ClickException(f"Config already exists: {cfg_path} (pass --force to overwrite)")

    agents = discover_local_constellation_agents() if auto_detect else {}
    if only_agents:
        wanted = {a.strip().lower() for a in only_agents}
        agents = {k: v for k, v in agents.items() if k in wanted}
    config = AdapterConfig(agents=agents, chats=[])
    saved = save_config(config, cfg_path)
    click.echo(f"Saved config: {saved}")
    if agents:
        click.echo(f"Auto-detected Constellation agents: {', '.join(sorted(agents))}")
    else:
        click.echo("No local agents auto-detected. Add one with `teams-workiq add-agent`.")
    click.echo("Next: run `teams-workiq discover` to find chat/channel IDs, then `teams-workiq add-chat`.")


@main.command("add-agent")
@click.argument("agent_id")
@click.option("--name", "display_name", required=True, help="Display name (e.g., Soren).")
@click.option(
    "--transport",
    type=click.Choice(["stdio", "wss"]),
    default="stdio",
    show_default=True,
    help="ACP transport: local 'stdio' subprocess or remote 'wss' (agent-instance.wss/1).",
)
@click.option("--command", default="", help="Local ACP executable path (required for stdio).")
@click.option("--arg", "args", multiple=True, help="Repeated command argument (stdio).")
@click.option("--url", default=None, help="Remote AgentInstance wss:// or https:// URL (wss).")
@click.option("--alias", "aliases", multiple=True, help="Additional @alias trigger names.")
@click.option(
    "--token-file",
    default=None,
    help="Private ACP bearer token file path (stdio --token-file or wss Authorization).",
)
@click.option("--token-env", default=None, help="Environment variable holding bearer token (wss).")
@click.option(
    "--ca-cert",
    default=None,
    help=(
        "PEM root CA cert file for WSS TLS trust "
        "(recommended for managed AgentInstance hosts, e.g. /welcome/root.crt)."
    ),
)
@click.option(
    "--tls-sha256",
    default=None,
    help=(
        "Pin the served leaf certificate SHA-256 fingerprint "
        "(wss; rotates on cert renewal/address change; prefer --ca-cert)."
    ),
)
@click.option(
    "--cwd",
    default=".",
    help=(
        "Working directory passed to ACP session/new "
        "(must be an explicit absolute remote path for --transport=wss)."
    ),
)
@click.option(
    "--reply-prefix",
    default="**[{display_name} · AI]**\n\n",
    help="Markdown prefix prepended to replies (empty string to omit).",
)
@click.pass_context
def add_agent(
    ctx: click.Context,
    agent_id: str,
    display_name: str,
    transport: Literal["stdio", "wss"],
    command: str,
    args: tuple[str, ...],
    url: str | None,
    aliases: tuple[str, ...],
    token_file: str | None,
    token_env: str | None,
    ca_cert: str | None,
    tls_sha256: str | None,
    cwd: str,
    reply_prefix: str,
) -> None:
    """Register or update a Constellation ACP agent in config."""
    cfg_path: Path = ctx.obj["config_path"]
    config = load_config(cfg_path)
    slug = agent_id.strip().lower()
    config.agents[slug] = AgentConfig(
        id=slug,
        display_name=display_name,
        aliases=list(aliases) or [slug],
        transport=transport,
        command=command,
        args=list(args),
        url=url,
        token_file=token_file,
        token_env=token_env,
        ca_cert=ca_cert,
        tls_sha256=tls_sha256,
        cwd=cwd,
        reply_prefix=reply_prefix,
    )
    try:
        save_config(config, cfg_path)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Saved agent '{slug}' ({display_name}, transport={transport}) to {cfg_path}")


@main.command("add-chat")
@click.argument("chat_id")
@click.option("--label", default="", help="Friendly label for logs and turn facts.")
@click.option(
    "--trigger",
    type=click.Choice(["all", "prefix"]),
    default="prefix",
    show_default=True,
    help="'all' = dedicated chat; 'prefix' = require @AgentName / AgentName: / !agent.",
)
@click.option("--default-agent", default=None, help="Default agent ID (required for --trigger=all).")
@click.option(
    "--allow-agent",
    "allowed_agents",
    multiple=True,
    help="Allowed agent IDs (repeat for multi-agent routing; defaults to all or default-agent).",
)
@click.option(
    "--allow-self/--ignore-self",
    default=True,
    show_default=True,
    help=(
        "Allow your own human messages in this chat to trigger the agent "
        "(adapter echoes are always blocked)."
    ),
)
@click.pass_context
def add_chat(
    ctx: click.Context,
    chat_id: str,
    label: str,
    trigger: Literal["all", "prefix"],
    default_agent: str | None,
    allowed_agents: tuple[str, ...],
    allow_self: bool,
) -> None:
    """Allowlist a Teams 1:1 or group chat with per-chat trigger rules."""
    cfg_path: Path = ctx.obj["config_path"]
    config = load_config(cfg_path)
    rule = ChatRuleConfig(
        kind="chat",
        chat_id=chat_id,
        label=label,
        trigger=trigger,
        default_agent=default_agent,
        allowed_agents=list(allowed_agents),
        allow_self_messages=allow_self,
    )
    _upsert_rule(config, rule)
    save_config(config, cfg_path)
    click.echo(f"Allowlisted chat {chat_id} (trigger={trigger}, default={default_agent or '-'})")


@main.command("add-channel")
@click.argument("team_id")
@click.argument("channel_id")
@click.option("--label", default="", help="Friendly label for logs and turn facts.")
@click.option(
    "--trigger",
    type=click.Choice(["all", "prefix"]),
    default="prefix",
    show_default=True,
)
@click.option("--default-agent", default=None, help="Default agent ID (required for --trigger=all).")
@click.option("--allow-agent", "allowed_agents", multiple=True, help="Allowed agent IDs.")
@click.option("--allow-self/--ignore-self", default=True, show_default=True)
@click.pass_context
def add_channel(
    ctx: click.Context,
    team_id: str,
    channel_id: str,
    label: str,
    trigger: Literal["all", "prefix"],
    default_agent: str | None,
    allowed_agents: tuple[str, ...],
    allow_self: bool,
) -> None:
    """Allowlist a Teams channel with per-channel trigger rules."""
    cfg_path: Path = ctx.obj["config_path"]
    config = load_config(cfg_path)
    rule = ChatRuleConfig(
        kind="channel",
        team_id=team_id,
        channel_id=channel_id,
        label=label,
        trigger=trigger,
        default_agent=default_agent,
        allowed_agents=list(allowed_agents),
        allow_self_messages=allow_self,
    )
    _upsert_rule(config, rule)
    save_config(config, cfg_path)
    click.echo(f"Allowlisted channel {team_id}/{channel_id} (trigger={trigger})")


@main.command("remove-agent")
@click.argument("agent_id")
@click.pass_context
def remove_agent(ctx: click.Context, agent_id: str) -> None:
    """Remove an ACP agent from config."""
    cfg_path: Path = ctx.obj["config_path"]
    config = load_config(cfg_path)
    slug = agent_id.strip().lower()
    if slug not in config.agents:
        raise click.ClickException(f"Agent not found: {slug}")
    del config.agents[slug]
    save_config(config, cfg_path)
    click.echo(f"Removed agent '{slug}'")


@main.command("remove-chat")
@click.argument("target_id")
@click.pass_context
def remove_chat(ctx: click.Context, target_id: str) -> None:
    """Remove an allowlisted chat or channel rule by chat_id or target_key."""
    cfg_path: Path = ctx.obj["config_path"]
    config = load_config(cfg_path)
    before = len(config.chats)
    config.chats = [
        r
        for r in config.chats
        if r.chat_id != target_id and r.channel_id != target_id and r.target_key != target_id
    ]
    if len(config.chats) == before:
        raise click.ClickException(f"No allowlist rule matched: {target_id}")
    save_config(config, cfg_path)
    click.echo(f"Removed allowlist rule matching '{target_id}'")


@main.command()
@click.option("--top", default=15, show_default=True, help="Number of recent chats to list.")
@click.option("--teams", "include_teams", is_flag=True, help="Also list joined Teams and channels.")
@click.option("--json-output", is_flag=True, help="Emit raw JSON.")
@click.pass_context
def discover(ctx: click.Context, top: int, include_teams: bool, json_output: bool) -> None:
    """List recent Teams chats (and optionally teams/channels) with exact IDs."""
    config = load_config(ctx.obj["config_path"])

    async def _run() -> dict[str, object]:
        async with WorkIQClient(config.workiq) as wiq:
            chats = await wiq.list_recent_chats(top=top)
            teams_data = []
            if include_teams:
                for team in await wiq.list_joined_teams():
                    tid = str(team.get("id") or "")
                    if not tid:
                        continue
                    channels = await wiq.list_team_channels(tid)
                    teams_data.append(
                        {
                            "team_id": tid,
                            "display_name": team.get("displayName"),
                            "channels": [
                                {"channel_id": c.get("id"), "display_name": c.get("displayName")}
                                for c in channels
                            ],
                        }
                    )
            return {
                "chats": [
                    {
                        "chat_id": c.chat_id,
                        "type": c.chat_type,
                        "topic": c.topic,
                        "last_sender": c.last_sender_name,
                        "last_at": c.last_message_at,
                        "preview": html_to_text(c.last_preview_html or "")[:60],
                    }
                    for c in chats
                ],
                "teams": teams_data,
            }

    data = asyncio.run(_run())
    if json_output:
        click.echo(json.dumps(data, indent=2))
        return

    click.echo("Recent Teams Chats:")
    for item in data["chats"]:  # type: ignore[index]
        topic = item["topic"] or "(no topic)"
        click.echo(f"  [{item['type']}] {topic}  |  id={item['chat_id']}")
    if include_teams:
        click.echo("\nJoined Teams & Channels:")
        for team in data["teams"]:  # type: ignore[index]
            click.echo(f"  Team: {team['display_name']}  |  team_id={team['team_id']}")
            for ch in team["channels"]:
                click.echo(f"    - #{ch['display_name']}  |  channel_id={ch['channel_id']}")


@main.command()
@click.pass_context
def doctor(ctx: click.Context) -> None:
    """Verify WorkIQ bridge, M365 identity, and ACP handshakes for all configured agents."""
    config = load_config(ctx.obj["config_path"])

    async def _run() -> bool:
        ok = True
        async with WorkIQClient(config.workiq) as wiq:
            try:
                health = await wiq.health()
                if health.get("auth_required"):
                    last_err = health.get("last_error") if isinstance(health.get("last_error"), dict) else {}
                    remedy = last_err.get("remedy") or "Run `workiq auth login` in your work browser profile."
                    click.echo(
                        f"[FAIL] WorkIQ bridge requires re-authentication: "
                        f"{last_err.get('message') or 'auth_required=true'} | {remedy}"
                    )
                    ok = False
                else:
                    click.echo(
                        f"[OK] WorkIQ bridge: status={health.get('status')} "
                        f"tools={health.get('tools_count')} upstream_ready={health.get('upstream_ready')}"
                    )
            except Exception as exc:
                click.echo(f"[FAIL] WorkIQ bridge health: {exc}")
                return False

            try:
                me = await wiq.get_me()
                click.echo(
                    f"[OK] M365 identity: {me.get('displayName')} "
                    f"({me.get('mail') or me.get('userPrincipalName')})"
                )
            except Exception as exc:
                click.echo(f"[FAIL] M365 /me lookup: {exc}")
                ok = False

        if not config.agents:
            click.echo("[WARN] No ACP agents configured.")
        for agent_id, agent in config.agents.items():
            res = await check_agent(agent)
            if res.ok:
                title = res.agent_info.get("title") or res.agent_info.get("name") or agent_id
                click.echo(
                    f"[OK] Agent '{agent_id}' ({title}) [{agent.transport}]: "
                    f"ACP v1 ready, loadSession={res.load_session}"
                )
            else:
                click.echo(f"[FAIL] Agent '{agent_id}' [{agent.transport}]: {res.error}")
                ok = False

        click.echo(
            f"[INFO] Allowlisted rules: {len(config.chat_rules())} chats, "
            f"{len(config.channel_rules())} channels"
        )
        return ok

    if not asyncio.run(_run()):
        sys.exit(1)


@main.command()
@click.option("--once", is_flag=True, help="Run a single poll cycle and exit.")
@click.option("--dry-run", is_flag=True, help="Run routing and ACP turns without posting to Teams.")
@click.option(
    "--log-file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Optional rotating log file path (overrides logging.file_path in config).",
)
@click.pass_context
def run(ctx: click.Context, once: bool, dry_run: bool, log_file: Path | None) -> None:
    """Run the Teams <-> WorkIQ <-> Constellation ACP adapter."""
    config = load_config(ctx.obj["config_path"])
    effective_log_file = log_file or config.logging.resolved_file_path()
    if effective_log_file is not None:
        configure_logging(
            verbose=bool(ctx.obj.get("verbose")),
            log_file=effective_log_file,
            max_bytes=config.logging.max_bytes,
            backup_count=config.logging.backup_count,
        )

    async def _run() -> None:
        adapter = TeamsWorkIQAdapter(config, dry_run=dry_run)
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass
        try:
            if once:
                stats = await adapter.poll_once(force_channels=True)
                click.echo(
                    f"Done: chats={stats.chats_checked} channels={stats.channels_checked} "
                    f"observed={stats.messages_observed} dispatched={stats.turns_dispatched} "
                    f"sent={stats.replies_sent} passed={stats.passed} errors={len(stats.errors)}"
                )
            else:
                await adapter.run_forever(stop_event=stop_event)
        finally:
            await adapter.close()

    asyncio.run(_run())


@main.command()
@click.option("--limit", default=10, show_default=True, help="Recent deliveries to display.")
@click.pass_context
def status(ctx: click.Context, limit: int) -> None:
    """Show configured agents, allowlisted rules, bound ACP sessions, and recent deliveries."""
    config = load_config(ctx.obj["config_path"])
    store = StateStore(config.db_path())
    try:
        click.echo(f"Config: {ctx.obj['config_path']}")
        agent_summary = ", ".join(
            f"{aid} ({config.agents[aid].transport})" for aid in sorted(config.agents)
        )
        click.echo(f"Agents ({len(config.agents)}): {agent_summary or '(none)'}")
        if config.polling.adaptive_polling:
            click.echo(
                f"Polling: active={config.polling.chat_poll_seconds:.1f}s "
                f"-> idle={config.polling.effective_idle_chat_poll_seconds():.1f}s "
                f"(after {config.polling.idle_after_polls} quiet polls)"
            )
        else:
            click.echo(f"Polling: fixed={config.polling.chat_poll_seconds:.1f}s")
        click.echo(f"Allowlisted conversations ({len(config.chats)}):")
        for rule in config.chats:
            state = "enabled" if rule.enabled else "disabled"
            click.echo(
                f"  - [{state}] {rule.label or rule.target_key} "
                f"(trigger={rule.trigger}, default={rule.default_agent or '-'})"
            )
        sessions = store.list_sessions()
        click.echo(f"Bound ACP sessions ({len(sessions)}):")
        for s in sessions[:limit]:
            click.echo(f"  - {s['agent_id']} @ {s['conversation_key']} -> {s['session_id']}")
        deliveries = store.recent_deliveries(limit=limit)
        click.echo(f"Recent deliveries ({len(deliveries)}):")
        for d in deliveries:
            err = f" err={d.error}" if d.error else ""
            click.echo(
                f"  - #{d.id} [{d.status}] agent={d.agent_id} msg={d.trigger_message_id} "
                f"reply={d.reply_message_id or '-'}{err}"
            )
    finally:
        store.close()


@main.command()
@click.option("--install", "do_install", is_flag=True, help="Write plist to ~/Library/LaunchAgents.")
@click.option("--label", default=DEFAULT_LABEL, show_default=True, help="LaunchAgent label.")
@click.pass_context
def launchagent(ctx: click.Context, do_install: bool, label: str) -> None:
    """Print or install a macOS LaunchAgent plist for always-on operation."""
    cfg_path: Path = ctx.obj["config_path"]
    config = load_config(cfg_path)
    plist_data = build_launchagent_plist(
        config_path=cfg_path,
        log_dir=config.resolved_state_dir(),
        log_file=config.logging.resolved_file_path(),
        label=label,
    )
    if do_install:
        dest = write_launchagent_plist(plist_data)
        click.echo(f"Installed LaunchAgent plist: {dest}")
        click.echo(f"Load with: launchctl load -w {dest}")
    else:
        click.echo(render_launchagent_xml(plist_data))


if __name__ == "__main__":
    main()
