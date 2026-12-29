"""Configuration models, validation, persistence, and local host auto-discovery."""

from __future__ import annotations

import json
import os
import re
import stat as stat_mod
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

VALID_TRIGGERS = ("all", "prefix")
VALID_KINDS = ("chat", "channel")
VALID_WORKING_INDICATORS = ("both", "message", "reaction", "none")
VALID_TRANSPORTS = ("stdio", "wss")
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TLS_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/])")
MAX_TOKEN_FILE_BYTES = 8192


def _is_absolute_remote_cwd(cwd: str) -> bool:
    """Return True if ``cwd`` is an explicit POSIX or Windows absolute path."""
    cleaned = cwd.strip()
    if not cleaned:
        return False
    return cleaned.startswith("/") or bool(_WINDOWS_ABS_RE.match(cleaned))


def normalize_tls_sha256(value: str) -> str:
    """Normalize a served leaf certificate SHA-256 fingerprint to 64 lowercase hex chars."""
    cleaned = value.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :]
    cleaned = cleaned.replace(":", "").replace("-", "").replace(" ", "")
    if not TLS_SHA256_RE.match(cleaned):
        raise ValueError(
            "tls_sha256 must be a 64-character hex SHA-256 fingerprint "
            "(optional 'sha256:' prefix and ':' separators allowed)"
        )
    return cleaned


def normalize_acp_wss_url(raw_url: str) -> str:
    """Validate and normalize an agent-instance.wss/1 remote ACP endpoint URL.

    Matches Constellation ``agent-instance`` (``acp.rs``) rules:
    - Only ``https://`` or ``wss://`` schemes are accepted (encrypted transport required).
    - Credentials in URL userinfo and query parameters are rejected.
    - ``https`` is upgraded to ``wss``, trailing ``/`` is stripped, and any path not
      ending with ``/api/v1/acp`` is normalized to ``/api/v1/acp``.
    """
    raw = raw_url.strip()
    if not raw:
        raise ValueError("Remote ACP agent requires a non-empty url")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("wss", "https"):
        raise ValueError("Remote ACP url must use wss:// or https:// (plaintext transport is not allowed)")
    if not parsed.hostname:
        raise ValueError(f"Remote ACP url must include a hostname: {raw_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Put authentication in token_file/token_env, not in the agent url")
    if parsed.query:
        raise ValueError("Remote ACP url must not contain query parameters; pass credentials via headers")

    path = (parsed.path or "").rstrip("/")
    if not path.endswith("/api/v1/acp"):
        path = "/api/v1/acp"

    return urlunsplit(("wss", parsed.netloc, path, "", ""))


def default_state_dir() -> Path:
    """Return the platform-appropriate private state directory."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "AmplifierTeamsWorkIQ"
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "amplifier-acp-teams-workiq"
    return Path.home() / ".local" / "state" / "amplifier-acp-teams-workiq"


def default_config_path() -> Path:
    """Return the default private runtime configuration file path."""
    return default_state_dir() / "config.json"


def expand_path(value: str | Path) -> Path:
    return Path(value).expanduser()


@dataclass(slots=True)
class WorkIQConfig:
    bridge_url: str = "http://127.0.0.1:47910"
    token_file: str = "~/Library/Application Support/WorkIQBridge/auth-token"
    timeout_seconds: float = 30.0
    protocol_version: str = "2026-07-28"

    def resolved_token_file(self) -> Path:
        return expand_path(self.token_file)

    def validate(self) -> None:
        if not self.bridge_url.startswith(("http://", "https://")):
            raise ValueError(f"workiq.bridge_url must be http(s): {self.bridge_url!r}")
        if self.timeout_seconds <= 0:
            raise ValueError("workiq.timeout_seconds must be positive")


@dataclass(slots=True)
class PollingConfig:
    chat_poll_seconds: float = 3.0
    channel_poll_seconds: float = 15.0
    top_chats: int = 25
    max_backoff_seconds: float = 60.0
    adaptive_polling: bool = False
    idle_chat_poll_seconds: float | None = None
    idle_channel_poll_seconds: float | None = None
    idle_after_polls: int = 10
    idle_backoff_factor: float = 1.5

    def effective_idle_chat_poll_seconds(self) -> float:
        if self.idle_chat_poll_seconds is not None:
            return max(self.idle_chat_poll_seconds, self.chat_poll_seconds)
        return self.chat_poll_seconds * 10.0

    def effective_idle_channel_poll_seconds(self) -> float:
        if self.idle_channel_poll_seconds is not None:
            return max(self.idle_channel_poll_seconds, self.channel_poll_seconds)
        return self.channel_poll_seconds * 6.0

    def validate(self) -> None:
        if self.chat_poll_seconds < 1.0:
            raise ValueError("polling.chat_poll_seconds must be >= 1.0")
        if self.channel_poll_seconds < 2.0:
            raise ValueError("polling.channel_poll_seconds must be >= 2.0")
        if not (1 <= self.top_chats <= 50):
            raise ValueError("polling.top_chats must be between 1 and 50")
        if self.max_backoff_seconds < self.chat_poll_seconds:
            raise ValueError("polling.max_backoff_seconds must be >= chat_poll_seconds")
        if self.idle_chat_poll_seconds is not None and self.idle_chat_poll_seconds < self.chat_poll_seconds:
            raise ValueError("polling.idle_chat_poll_seconds must be >= chat_poll_seconds")
        if (
            self.idle_channel_poll_seconds is not None
            and self.idle_channel_poll_seconds < self.channel_poll_seconds
        ):
            raise ValueError("polling.idle_channel_poll_seconds must be >= channel_poll_seconds")
        if self.idle_after_polls < 1:
            raise ValueError("polling.idle_after_polls must be >= 1")
        if self.idle_backoff_factor <= 1.0:
            raise ValueError("polling.idle_backoff_factor must be > 1.0")


@dataclass(slots=True)
class LoggingConfig:
    file_path: str | None = None
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 3
    error_summary_interval_seconds: float = 300.0

    def resolved_file_path(self) -> Path | None:
        if not self.file_path or not self.file_path.strip():
            return None
        return expand_path(self.file_path)

    def validate(self) -> None:
        if self.max_bytes < 1024:
            raise ValueError("logging.max_bytes must be >= 1024")
        if self.backup_count < 1:
            raise ValueError("logging.backup_count must be >= 1 (0 disables rotation)")
        if self.error_summary_interval_seconds < 0:
            raise ValueError("logging.error_summary_interval_seconds must be >= 0")


def _check_private_token_stat(st: os.stat_result, path: Path) -> None:
    if not stat_mod.S_ISREG(st.st_mode):
        raise ValueError(f"ACP token file is not a regular file: {path}")
    if os.name == "posix":
        if st.st_uid != os.getuid():
            raise ValueError(f"ACP token file must be owned by the current user: {path}")
        if (st.st_mode & 0o077) != 0:
            raise ValueError(
                f"ACP token file permissions are too broad ({oct(st.st_mode & 0o777)}); "
                f"run `chmod 600 {path}`"
            )


def _read_private_token_file(path: Path) -> str:
    """Read an ACP bearer token from a private regular file without leaking contents on error."""
    try:
        lstat = os.lstat(path)
    except FileNotFoundError:
        raise ValueError(f"ACP token file does not exist: {path}") from None
    except OSError as exc:
        raise ValueError(f"Could not stat ACP token file {path}: {exc}") from None

    if stat_mod.S_ISLNK(lstat.st_mode):
        raise ValueError(f"ACP token file must not be a symlink: {path}")
    _check_private_token_stat(lstat, path)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"Could not open ACP token file {path}: {exc}") from None
    try:
        fstat = os.fstat(fd)
        _check_private_token_stat(fstat, path)
        if fstat.st_size > MAX_TOKEN_FILE_BYTES:
            raise ValueError(f"ACP token file exceeds {MAX_TOKEN_FILE_BYTES} bytes: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            raw = handle.read(MAX_TOKEN_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw.encode("utf-8")) > MAX_TOKEN_FILE_BYTES:
        raise ValueError(f"ACP token file exceeds {MAX_TOKEN_FILE_BYTES} bytes: {path}")
    token = raw.strip()
    if not token or any(ch.isspace() for ch in token):
        raise ValueError(f"ACP token file is empty or contains whitespace: {path}")
    return token


@dataclass(slots=True)
class AgentConfig:
    id: str
    display_name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    token_file: str | None = None
    cwd: str = "."
    timeout_seconds: float = 300.0
    reply_prefix: str = "**[{display_name} · AI]**\n\n"
    env: dict[str, str] = field(default_factory=dict)
    transport: Literal["stdio", "wss"] = "stdio"
    url: str | None = None
    token: str | None = field(default=None, repr=False)
    token_env: str | None = None
    ca_cert: str | None = None
    tls_sha256: str | None = None

    def effective_aliases(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for candidate in [self.id, self.display_name, *self.aliases]:
            cleaned = candidate.strip().lower()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
        return result

    def build_argv(self) -> list[str]:
        argv = [str(expand_path(self.command)), *self.args]
        if self.token_file and "--token-file" not in argv:
            argv.extend(["--token-file", str(expand_path(self.token_file))])
        return argv

    def resolved_cwd(self) -> Path:
        return expand_path(self.cwd)

    def resolved_wss_url(self) -> str:
        if not self.url:
            raise ValueError(f"Agent {self.id!r} with transport='wss' requires url")
        return normalize_acp_wss_url(self.url)

    def resolved_ca_cert(self) -> Path | None:
        if not self.ca_cert or not self.ca_cert.strip():
            return None
        return expand_path(self.ca_cert)

    def normalized_tls_sha256(self) -> str | None:
        if not self.tls_sha256 or not self.tls_sha256.strip():
            return None
        return normalize_tls_sha256(self.tls_sha256)

    def resolve_bearer_token(self) -> str:
        """Resolve bearer token from token / token_env / token_file without exposing it in errors."""
        if self.token is not None:
            cleaned = self.token.strip()
            if not cleaned or any(ch.isspace() for ch in cleaned):
                raise ValueError(f"Agent {self.id!r} has an invalid inline bearer token")
            return cleaned
        if self.token_env:
            env_val = os.environ.get(self.token_env, "").strip()
            if not env_val or any(ch.isspace() for ch in env_val):
                raise ValueError(
                    f"Agent {self.id!r} bearer token env var {self.token_env!r} is unset or invalid"
                )
            return env_val
        if self.token_file:
            return _read_private_token_file(expand_path(self.token_file))
        raise ValueError(
            f"Agent {self.id!r} with transport='wss' requires token_file, token_env, or token"
        )

    def validate(self) -> None:
        if not AGENT_ID_RE.match(self.id):
            raise ValueError(
                f"Agent id {self.id!r} must match {AGENT_ID_RE.pattern} (lowercase slug)"
            )
        if not self.display_name.strip():
            raise ValueError(f"Agent {self.id!r} requires a non-empty display_name")
        if self.transport not in VALID_TRANSPORTS:
            raise ValueError(
                f"Agent {self.id!r} has invalid transport {self.transport!r}; "
                f"expected one of {VALID_TRANSPORTS}"
            )
        if self.transport == "stdio":
            if not self.command.strip():
                raise ValueError(f"Agent {self.id!r} requires a non-empty command")
        else:
            self.resolved_wss_url()
            has_auth = bool(
                (self.token and self.token.strip())
                or (self.token_env and self.token_env.strip())
                or (self.token_file and self.token_file.strip())
            )
            if not has_auth:
                raise ValueError(
                    f"Agent {self.id!r} with transport='wss' requires token_file, token_env, or token"
                )
            if not _is_absolute_remote_cwd(self.cwd):
                raise ValueError(
                    f"Agent {self.id!r} with transport='wss' requires an explicit absolute remote cwd "
                    f"(got {self.cwd!r})"
                )
            if self.tls_sha256:
                self.normalized_tls_sha256()
        if self.timeout_seconds <= 0:
            raise ValueError(f"Agent {self.id!r} timeout_seconds must be positive")


@dataclass(slots=True)
class ChatRuleConfig:
    kind: Literal["chat", "channel"] = "chat"
    chat_id: str | None = None
    team_id: str | None = None
    channel_id: str | None = None
    label: str = ""
    trigger: Literal["all", "prefix"] = "prefix"
    default_agent: str | None = None
    allowed_agents: list[str] = field(default_factory=list)
    allow_self_messages: bool = True
    history_limit: int = 15
    enabled: bool = True

    @property
    def target_key(self) -> str:
        if self.kind == "chat":
            return f"chat:{self.chat_id}"
        return f"channel:{self.team_id}:{self.channel_id}"

    def effective_allowed_agents(self, all_agent_ids: list[str]) -> list[str]:
        if self.allowed_agents:
            return list(self.allowed_agents)
        if self.default_agent:
            return [self.default_agent]
        return list(all_agent_ids)

    def validate(self, known_agents: set[str]) -> None:
        if self.kind not in VALID_KINDS:
            raise ValueError(f"Invalid rule kind {self.kind!r}; expected one of {VALID_KINDS}")
        if self.kind == "chat":
            if not self.chat_id or not self.chat_id.strip():
                raise ValueError("Chat rule requires non-empty chat_id")
        else:
            if not self.team_id or not self.channel_id:
                raise ValueError("Channel rule requires non-empty team_id and channel_id")
        if self.trigger not in VALID_TRIGGERS:
            raise ValueError(
                f"Invalid trigger {self.trigger!r} on {self.target_key}; expected one of {VALID_TRIGGERS}"
            )
        if self.trigger == "all" and not self.default_agent:
            raise ValueError(
                f"Rule {self.target_key} with trigger='all' requires default_agent"
            )
        if self.default_agent and self.default_agent not in known_agents:
            raise ValueError(
                f"Rule {self.target_key} references unknown default_agent {self.default_agent!r}"
            )
        for agent_id in self.allowed_agents:
            if agent_id not in known_agents:
                raise ValueError(
                    f"Rule {self.target_key} references unknown allowed agent {agent_id!r}"
                )
        if (
            self.default_agent
            and self.allowed_agents
            and self.default_agent not in self.allowed_agents
        ):
            raise ValueError(
                f"Rule {self.target_key} default_agent {self.default_agent!r} must be in allowed_agents"
            )
        if self.history_limit < 0 or self.history_limit > 100:
            raise ValueError("history_limit must be between 0 and 100")


@dataclass(slots=True)
class AdapterConfig:
    workiq: WorkIQConfig = field(default_factory=WorkIQConfig)
    polling: PollingConfig = field(default_factory=PollingConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    state_dir: str = field(default_factory=lambda: str(default_state_dir()))
    working_indicator: Literal["both", "message", "reaction", "none"] = "both"
    working_reaction: str = "👀"
    status_update_min_seconds: float = 2.5
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    chats: list[ChatRuleConfig] = field(default_factory=list)

    def resolved_state_dir(self) -> Path:
        return expand_path(self.state_dir)

    def db_path(self) -> Path:
        return self.resolved_state_dir() / "state.sqlite3"

    def chat_rules(self) -> list[ChatRuleConfig]:
        return [r for r in self.chats if r.enabled and r.kind == "chat"]

    def channel_rules(self) -> list[ChatRuleConfig]:
        return [r for r in self.chats if r.enabled and r.kind == "channel"]

    def find_chat_rule(self, chat_id: str) -> ChatRuleConfig | None:
        for rule in self.chats:
            if rule.enabled and rule.kind == "chat" and rule.chat_id == chat_id:
                return rule
        return None

    def validate(self) -> None:
        self.workiq.validate()
        self.polling.validate()
        self.logging.validate()
        if self.working_indicator not in VALID_WORKING_INDICATORS:
            raise ValueError(
                f"Invalid working_indicator {self.working_indicator!r}; "
                f"expected one of {VALID_WORKING_INDICATORS}"
            )
        if self.status_update_min_seconds < 0.5:
            raise ValueError("status_update_min_seconds must be >= 0.5")
        for key, agent in self.agents.items():
            if key != agent.id:
                raise ValueError(f"Agent map key {key!r} does not match agent.id {agent.id!r}")
            agent.validate()
        known = set(self.agents.keys())
        seen_targets: set[str] = set()
        for rule in self.chats:
            rule.validate(known)
            if rule.target_key in seen_targets:
                raise ValueError(f"Duplicate allowlist rule for {rule.target_key}")
            seen_targets.add(rule.target_key)

    def to_dict(self) -> dict[str, Any]:
        agents_dict: dict[str, Any] = {}
        for agent_id, agent in self.agents.items():
            data = asdict(agent)
            data.pop("id", None)
            if data.get("token") is None:
                data.pop("token", None)
            agents_dict[agent_id] = data
        return {
            "workiq": asdict(self.workiq),
            "polling": asdict(self.polling),
            "logging": asdict(self.logging),
            "state_dir": self.state_dir,
            "working_indicator": self.working_indicator,
            "working_reaction": self.working_reaction,
            "status_update_min_seconds": self.status_update_min_seconds,
            "agents": agents_dict,
            "chats": [asdict(rule) for rule in self.chats],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AdapterConfig:
        workiq = WorkIQConfig(**(raw.get("workiq") or {}))
        polling = PollingConfig(**(raw.get("polling") or {}))
        logging_cfg = LoggingConfig(**(raw.get("logging") or {}))
        state_dir = raw.get("state_dir") or str(default_state_dir())
        working_indicator = raw.get("working_indicator", "both")
        working_reaction = raw.get("working_reaction", "👀")
        status_update_min_seconds = float(raw.get("status_update_min_seconds", 2.5))
        agents: dict[str, AgentConfig] = {}
        for agent_id, spec in (raw.get("agents") or {}).items():
            spec_copy = dict(spec)
            spec_copy["id"] = agent_id
            agents[agent_id] = AgentConfig(**spec_copy)
        chats = [ChatRuleConfig(**item) for item in (raw.get("chats") or [])]
        cfg = cls(
            workiq=workiq,
            polling=polling,
            logging=logging_cfg,
            state_dir=state_dir,
            working_indicator=working_indicator,
            working_reaction=working_reaction,
            status_update_min_seconds=status_update_min_seconds,
            agents=agents,
            chats=chats,
        )
        cfg.validate()
        return cfg


def load_config(path: str | Path | None = None) -> AdapterConfig:
    """Load and validate an AdapterConfig from JSON."""
    cfg_path = expand_path(path) if path else default_config_path()
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"Config file not found: {cfg_path}. Run `teams-workiq init` first."
        )
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Config root must be a JSON object: {cfg_path}")
    return AdapterConfig.from_dict(raw)


def save_config(config: AdapterConfig, path: str | Path | None = None) -> Path:
    """Validate and atomically save an AdapterConfig with private 0600 permissions."""
    config.validate()
    cfg_path = expand_path(path) if path else default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cfg_path.parent, 0o700)
    except OSError:
        pass
    tmp_path = cfg_path.with_suffix(".json.tmp")
    payload = json.dumps(config.to_dict(), indent=2) + "\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp_path, cfg_path)
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return cfg_path


def _pid_is_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_instance_display_name(instance_dir: Path) -> str | None:
    cfg_file = instance_dir / "config.json"
    if not cfg_file.is_file():
        return None
    try:
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
        name = (raw.get("config") or {}).get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return None


def discover_local_constellation_agents(
    *,
    base_dir: Path | None = None,
    only_running: bool = True,
) -> dict[str, AgentConfig]:
    """Detect local macOS Constellation AgentInstance installations (if any)."""
    agents: dict[str, AgentConfig] = {}
    base = base_dir or (Path.home() / "Library" / "Application Support" / "AgentInstance")
    if not base.is_dir():
        return agents
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        endpoints_file = child / "endpoints.json"
        if not endpoints_file.is_file():
            continue
        try:
            endpoints = json.loads(endpoints_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if only_running and not _pid_is_alive(endpoints.get("pid")):
            continue
        acp_spec = endpoints.get("acp")
        if not isinstance(acp_spec, dict) or not acp_spec.get("command"):
            continue
        display_name = (
            _read_instance_display_name(child)
            or child.name.replace("-", " ").replace("_", " ").title()
        )
        slug = re.sub(r"[^a-z0-9_-]+", "-", display_name.lower()).strip("-")
        if not slug or not AGENT_ID_RE.match(slug) or slug in agents:
            slug = re.sub(r"[^a-z0-9_-]+", "-", child.name.lower()).strip("-")
        if not slug or not AGENT_ID_RE.match(slug) or slug in agents:
            continue
        token_path = child / "secrets" / "acp-token"
        workspace_dir = child / "workspace"
        agents[slug] = AgentConfig(
            id=slug,
            display_name=display_name,
            aliases=[slug],
            command=str(acp_spec["command"]),
            args=[str(a) for a in (acp_spec.get("args") or [])],
            token_file=str(token_path) if token_path.is_file() else None,
            cwd=str(workspace_dir if workspace_dir.is_dir() else child),
        )
    return agents
