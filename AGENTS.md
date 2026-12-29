# Working on amplifier-acp-teams-workiq

This repository implements `amplifier-acp-teams-workiq`, an experimental WorkIQ-backed Microsoft Teams conversation adapter for [Amplifier Constellation](https://github.com/microsoft/amplifier-constellation) ACP agents. Read [README.md](README.md) for quickstart and identity caveats.

## Module map

| Path | Responsibility |
| --- | --- |
| `src/amplifier_acp_teams_workiq/config.py` | Typed config dataclasses, validation, atomic `0600` persistence, and running local Constellation agent auto-discovery. |
| `src/amplifier_acp_teams_workiq/workiq_client.py` | Stdlib-HTTP async client for local `workiq-mcp-bridge` (MCP `2026-07-28`), Graph envelope unwrapping, `429 Retry-After` handling, chats, channels, updates, and reactions. |
| `src/amplifier_acp_teams_workiq/routing.py` | HTML-to-text, zero-width space normalization, 3-layer echo-loop detection, per-chat `all`/`prefix` multi-agent routing, and Markdown-to-Teams-HTML formatting. |
| `src/amplifier_acp_teams_workiq/acp_client.py` | Async stdio and remote WSS (`agent-instance.wss/1`) ACP JSON-RPC 2.0 client (`initialize`, `session/load`, `session/new`, `session/prompt`, `session/update`, TLS CA/SHA-256 pinning, live status labels, `[[PASS]]`, safe permission cancellation). |
| `src/amplifier_acp_teams_workiq/logging_utils.py` | Bounded `RotatingFileHandler` setup (`0600` files) and `ErrorDeduplicator` rate-limited summary suppression for repeated poll failures. |
| `src/amplifier_acp_teams_workiq/store.py` | SQLite WAL durable store for dedupe, `sent_messages` echo firewall, `acp_sessions` continuity, baseline cursors, and delivery receipts. |
| `src/amplifier_acp_teams_workiq/adapter.py` | `TeamsWorkIQAdapter` adaptive chat/channel poller (`AdaptivePollSchedule`), error deduplication, `_WorkingIndicator` (`👀` reaction + throttled in-place `Working…` edits), per-conversation serialization, and ACP dispatch. |
| `src/amplifier_acp_teams_workiq/launchagent.py` | macOS `LaunchAgent` plist generation and `0600` installation helper. |
| `src/amplifier_acp_teams_workiq/cli.py` | Thin `click` CLI wrapper (`init`, `discover`, `add-agent`, `add-chat`, `add-channel`, `remove-agent`, `remove-chat`, `doctor`, `run`, `status`, `launchagent`). |

## Invariants that must not break

- **Default-deny conversation allowlist:** Never watch or reply in any Teams chat or channel that is not explicitly configured in `chats`.
- **Echo-loop firewall:** Every adapter-posted message (including working placeholders) must record its returned `message_id` in `sent_messages`, embed the `data-acp-workiq-agent` marker, and keep visible `[Name · AI]` attribution so delegated-user messages never self-trigger even if Teams strips custom HTML attributes.
- **Baseline without waking agents:** The first sync for any newly allowlisted chat or channel records historical messages without dispatching ACP turns.
- **Keep secrets and user data out of the repository:** Runtime `config.json`, `state.sqlite3`, and token files belong in private `0700`/`0600` app-data directories, never in Git or logs.
- **No silent host permission approvals:** Unexpected ACP `session/request_permission` callbacks from Teams chat input must be cancelled by default.

## Verification

```bash
.venv/bin/ruff check src tests
.venv/bin/pytest -q
```
