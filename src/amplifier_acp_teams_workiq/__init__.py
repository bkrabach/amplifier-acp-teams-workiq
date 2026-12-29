"""WorkIQ-backed Microsoft Teams conversation adapter for Amplifier Constellation ACP agents."""

from amplifier_acp_teams_workiq.acp_client import (
    REMOTE_TRANSPORT_PROFILE,
    AcpAuthError,
    AcpClient,
    AcpError,
    AcpTlsError,
    AcpTransportError,
    AcpTurnResult,
    check_agent,
    verify_tls_sha256,
)
from amplifier_acp_teams_workiq.adapter import AdaptivePollSchedule, TeamsWorkIQAdapter
from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    LoggingConfig,
    PollingConfig,
    WorkIQConfig,
    default_config_path,
    default_state_dir,
    load_config,
    normalize_acp_wss_url,
    normalize_tls_sha256,
    save_config,
)
from amplifier_acp_teams_workiq.logging_utils import (
    ErrorDecision,
    ErrorDeduplicator,
    configure_logging,
)
from amplifier_acp_teams_workiq.routing import (
    IncomingMessage,
    RouteDecision,
    format_reply_html,
    html_to_text,
    route_message,
)
from amplifier_acp_teams_workiq.store import StateStore
from amplifier_acp_teams_workiq.workiq_client import (
    RateLimitError,
    WorkIQAuthError,
    WorkIQClient,
    WorkIQError,
)

__all__ = [
    "REMOTE_TRANSPORT_PROFILE",
    "AcpAuthError",
    "AcpClient",
    "AcpError",
    "AcpTlsError",
    "AcpTransportError",
    "AcpTurnResult",
    "AdapterConfig",
    "AdaptivePollSchedule",
    "AgentConfig",
    "ChatRuleConfig",
    "ErrorDecision",
    "ErrorDeduplicator",
    "IncomingMessage",
    "LoggingConfig",
    "PollingConfig",
    "RateLimitError",
    "RouteDecision",
    "StateStore",
    "TeamsWorkIQAdapter",
    "WorkIQAuthError",
    "WorkIQClient",
    "WorkIQConfig",
    "WorkIQError",
    "check_agent",
    "configure_logging",
    "default_config_path",
    "default_state_dir",
    "format_reply_html",
    "html_to_text",
    "load_config",
    "normalize_acp_wss_url",
    "normalize_tls_sha256",
    "route_message",
    "save_config",
    "verify_tls_sha256",
]
