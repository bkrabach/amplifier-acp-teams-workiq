# amplifier-acp-teams-workiq

WorkIQ-backed Microsoft Teams conversation adapter for **[Amplifier Constellation](https://github.com/microsoft/amplifier-constellation)** ACP agents.

Connects any Constellation ACP agent directly into Microsoft Teams chats and channels from a managed device — using your local `workiq-mcp-bridge` session with **no Azure Bot registration, no public HTTPS webhook, and no tenant admin app catalog approval**.

## How it works

1. **Adapter-side sync with opt-in adaptive polling (agents never poll):** A single Graph query (`/me/chats?$expand=lastMessagePreview&$orderby=lastMessagePreview/createdDateTime desc`) watches active chats every ~3s (channels on a 15s cadence), honoring `429 Retry-After`. Setting `polling.adaptive_polling: true` smoothly backs off idle chats and channels independently (default up to 30s for chats / 90s for channels) to cut idle Graph traffic 5–10× and snaps each surface immediately back to active cadence when a message arrives.
2. **Local stdio & remote WSS (`agent-instance.wss/1`) Constellation agents:** Each configured agent can attach over local `stdio` (`transport: "stdio"`, default) or connect directly to a remote Constellation `agent-instance` over encrypted WebSocket (`transport: "wss"`, `url: "wss://<host>/api/v1/acp"`, explicit absolute remote `cwd`, `Authorization: Bearer <token>` from `0600` `token_file` or `token_env`). For managed `agent-instance` hosts, prefer `ca_cert` (from `/welcome/root.crt`) so trust survives certificate renewals; `tls_sha256` pins the **served leaf certificate's** SHA-256 fingerprint (checked pre-upgrade before sending credentials, and rotates on certificate renewal or host address changes). Remote WSS connections never follow HTTP 3xx redirects and bypass system proxies.
3. **Per-chat configurable triggers & multi-agent routing:**
   - `trigger: "all"` — dedicated chat mode: every new human message wakes `default_agent` (and still lets you address another allowed `@AgentName` explicitly).
   - `trigger: "prefix"` — shared chat mode: only messages prefixed with `@AgentName`, `AgentName:`, or `!agent` wake the matched agent.
4. **Live working indicators (Slack-style):** Immediately reacts with `👀` on the triggering message (`setReaction`) and posts a `[Agent · AI] *Working…*` placeholder that updates in-place as ACP streams tool/thinking progress, then edits itself into the final reply (`update_entity` `PATCH`) and clears `👀` (`unsetReaction`). Configurable via `working_indicator`: `"both"` (default), `"message"`, `"reaction"`, or `"none"`.
5. **Echo-loop firewall, honest attribution & bounded logs:** Because WorkIQ operates under your delegated M365 identity, outbound replies are headed with `**[Agent · AI]**` plus an embedded HTML marker, and every sent `message_id` is recorded in SQLite so the adapter never triggers on its own posts. Optional rotating file logging (`logging.file_path`, `max_bytes`, `backup_count`) and repeated-error deduplication keep long-running daemon logs bounded even during upstream outages.
6. **Constellation ACP continuity:** Each `(conversation, agent)` pair keeps a persistent ACP session ID (`session/load` when supported, `session/new` otherwise) and receives structured turn facts + bounded recent history. First sync baselines existing history without waking agents.

## Quickstart

```bash
uv sync --extra dev

# 1. Initialize private config (auto-detects running local macOS Constellation instances)
uv run teams-workiq init

# 2. Verify WorkIQ bridge, M365 identity, and ACP handshakes (no LLM prompt or Teams send)
uv run teams-workiq doctor

# 3. Discover your exact Teams chat / channel IDs
uv run teams-workiq discover
uv run teams-workiq discover --teams

# 4. Allowlist a dedicated chat or shared @mention chat
uv run teams-workiq add-chat "19:YOUR_CHAT@thread.v2" \
  --label "Agent Dedicated" --trigger all --default-agent soren

uv run teams-workiq add-chat "19:SHARED_CHAT@thread.v2" \
  --label "Team Room" --trigger prefix --allow-agent soren

# 5. Baseline existing messages safely, then run continuously
uv run teams-workiq run --once
uv run teams-workiq run
```

## Always-on macOS LaunchAgent & logs

```bash
# Install plist to ~/Library/LaunchAgents/io.constellation.teams-workiq-adapter.plist
uv run teams-workiq launchagent --install

# Load and start
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/io.constellation.teams-workiq-adapter.plist

# Tail bounded rotating adapter logs (LaunchAgent writes to adapter.log; adapter.stderr.log captures fatal startup errors only)
tail -f "$HOME/Library/Application Support/AmplifierTeamsWorkIQ/adapter.log"

# Restart after config changes
launchctl kickstart -k "gui/$(id -u)/io.constellation.teams-workiq-adapter"

# Stop / unload
launchctl bootout "gui/$(id -u)/io.constellation.teams-workiq-adapter"
```

Runtime config and SQLite state are stored privately outside this repository (`~/Library/Application Support/AmplifierTeamsWorkIQ/` on macOS, `0600` permissions). Never commit real chat IDs, user emails, or tokens.

## Contributing & Trademarks

This is an experimental exploration repository; see [SUPPORT.md](SUPPORT.md), [SECURITY.md](SECURITY.md), and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Licensed under the [MIT License](LICENSE).

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft trademarks or logos is subject to and must follow [Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
