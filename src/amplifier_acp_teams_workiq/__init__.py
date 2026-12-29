"""WorkIQ-backed Microsoft Teams conversation adapter for Amplifier Constellation ACP agents."""

from amplifier_acp_teams_workiq.acp_client import AcpClient, AcpTurnResult, check_agent
from amplifier_acp_teams_workiq.adapter import TeamsWorkIQAdapter
from amplifier_acp_teams_workiq.config import (
    AdapterConfig,
    AgentConfig,
    ChatRuleConfig,
    PollingConfig,
    WorkIQConfig,
    default_config_path,
    default_state_dir,
    load_config,
    save_config,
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
    "AcpClient",
    "AcpTurnResult",
    "AdapterConfig",
    "AgentConfig",
    "ChatRuleConfig",
    "IncomingMessage",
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
    "default_config_path",
    "default_state_dir",
    "format_reply_html",
    "html_to_text",
    "load_config",
    "route_message",
    "save_config",
]
