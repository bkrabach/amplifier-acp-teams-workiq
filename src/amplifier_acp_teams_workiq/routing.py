"""Message normalization, echo detection, multi-agent routing, and Teams HTML formatting."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal

from amplifier_acp_teams_workiq.config import AgentConfig, ChatRuleConfig

# Embedded invisible marker on every adapter-posted message as a secondary echo firewall
# (the primary firewall is SQLite sent_messages message_id tracking).
AGENT_MARKER_ATTR = "data-acp-workiq-agent"
AGENT_MARKER_RE = re.compile(r'data-acp-workiq-agent\s*=\s*["\']([a-z0-9_-]+)["\']', re.IGNORECASE)

# Fallback visible attribution banner detector (in case Teams strips custom attributes).
VISIBLE_ATTRIBUTION_RE = re.compile(r"^\s*\[[^\]\n]{1,64}\s*·\s*AI\]\s*", re.IGNORECASE)

MAX_TEAMS_REPLY_CHARS = 20_000


class _HtmlTextExtractor(HTMLParser):
    _BLOCK_TAGS = frozenset({"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        # Normalize non-breaking and zero-width spaces (Teams rich-text quirks).
        raw = raw.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
        lines = [line.rstrip() for line in raw.splitlines()]
        text = "\n".join(lines).strip()
        return re.sub(r"\n{3,}", "\n\n", text)


def html_to_text(content: str, content_type: str = "html") -> str:
    """Convert Teams message HTML (or plain text) into clean text."""
    if not content:
        return ""
    if content_type.lower() != "html":
        return content.strip()
    parser = _HtmlTextExtractor()
    parser.feed(content)
    parser.close()
    return parser.get_text()


def detect_adapter_marker(raw_html: str, plain_text: str) -> str | None:
    """Detect if a message carries the adapter's own HTML marker or attribution banner."""
    match = AGENT_MARKER_RE.search(raw_html or "")
    if match:
        return match.group(1).lower()
    if VISIBLE_ATTRIBUTION_RE.match(plain_text or ""):
        return "attributed"
    return None


@dataclass(slots=True)
class IncomingMessage:
    conversation_key: str
    kind: Literal["chat", "channel"]
    message_id: str
    created_at: str
    sender_id: str
    sender_name: str
    raw_html: str
    text: str
    chat_id: str | None = None
    team_id: str | None = None
    channel_id: str | None = None
    root_message_id: str | None = None
    message_type: str = "message"
    is_deleted: bool = False


@dataclass(slots=True)
class RouteDecision:
    should_handle: bool
    reason: str
    agent_id: str | None = None
    addressed: bool = False
    cleaned_text: str = ""


def _match_agent_prefix(
    text: str,
    candidate_ids: list[str],
    agents: dict[str, AgentConfig],
) -> tuple[str | None, str]:
    """Match leading @Agent, !agent, or Agent: prefix against candidate agents.

    Returns ``(matched_agent_id, remaining_text)``.
    """
    stripped = text.strip()
    if not stripped:
        return None, ""

    # Build (alias, agent_id) pairs longest-first so multi-word display names win cleanly.
    alias_pairs: list[tuple[str, str]] = []
    for agent_id in candidate_ids:
        agent = agents.get(agent_id)
        if not agent:
            continue
        for alias in agent.effective_aliases():
            alias_pairs.append((alias, agent_id))
    alias_pairs.sort(key=lambda item: len(item[0]), reverse=True)

    for alias, agent_id in alias_pairs:
        escaped = re.escape(alias)
        # Matches:
        #   @Soren hi / @Soren, hi / @Soren: hi
        #   !soren hi
        #   Soren: hi / Soren, hi
        pattern = re.compile(
            rf"^(?:[@!]{escaped}(?:[:,]?\s+|\s*$)|{escaped}[:,]\s+)",
            re.IGNORECASE,
        )
        m = pattern.match(stripped)
        if m:
            remainder = stripped[m.end() :].strip()
            return agent_id, remainder or stripped
    return None, stripped


def route_message(
    message: IncomingMessage,
    rule: ChatRuleConfig,
    agents: dict[str, AgentConfig],
    *,
    my_user_id: str | None = None,
    is_sent_by_adapter: bool = False,
) -> RouteDecision:
    """Decide whether an incoming Teams message should wake an agent and which one."""
    if not rule.enabled:
        return RouteDecision(False, "rule_disabled")
    if message.is_deleted:
        return RouteDecision(False, "deleted_message")
    if message.message_type and message.message_type != "message":
        return RouteDecision(False, f"non_message_type:{message.message_type}")
    if is_sent_by_adapter:
        return RouteDecision(False, "echo_sent_id")
    if detect_adapter_marker(message.raw_html, message.text):
        return RouteDecision(False, "echo_marker")
    if not message.text.strip():
        return RouteDecision(False, "empty_text")
    if (
        not rule.allow_self_messages
        and my_user_id
        and message.sender_id
        and message.sender_id == my_user_id
    ):
        return RouteDecision(False, "self_messages_disabled")

    allowed = rule.effective_allowed_agents(list(agents.keys()))
    if not allowed:
        return RouteDecision(False, "no_allowed_agents")

    # Always check explicit prefix first so multi-agent chats work even when trigger='all'.
    matched_id, cleaned = _match_agent_prefix(message.text, allowed, agents)
    if matched_id:
        return RouteDecision(
            should_handle=True,
            reason="prefix_match",
            agent_id=matched_id,
            addressed=True,
            cleaned_text=cleaned,
        )

    if rule.trigger == "all":
        if rule.default_agent and rule.default_agent in allowed:
            return RouteDecision(
                should_handle=True,
                reason="dedicated_chat_default",
                agent_id=rule.default_agent,
                addressed=True,
                cleaned_text=message.text.strip(),
            )
        return RouteDecision(False, "missing_default_agent")

    return RouteDecision(False, "prefix_not_matched")


def _inline_markdown_to_html(line: str) -> str:
    """Convert common inline Markdown constructs to safe Teams HTML."""
    escaped = html.escape(line, quote=True)
    # Inline code first (protect content inside backticks).
    code_tokens: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        code_tokens.append(f"<code>{match.group(1)}</code>")
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    escaped = re.sub(r"`([^`]+)`", _stash_code, escaped)
    # Markdown links [label](https://...)
    escaped = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2">\1</a>',
        escaped,
    )
    # Bold **text**
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    # Italic *text*
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)

    for idx, token in enumerate(code_tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", token)
    return escaped


def markdown_to_teams_html(markdown_text: str) -> str:
    """Render agent Markdown into clean, Teams-compatible HTML."""
    lines = markdown_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_code_block = False
    code_lines: list[str] = []
    in_ul = False
    in_ol = False

    def _close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            _close_lists()
            if in_code_block:
                out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
                code_lines = []
                in_code_block = False
            else:
                in_code_block = True
            continue
        if in_code_block:
            code_lines.append(line)
            continue

        if not stripped:
            _close_lists()
            continue

        heading = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if heading:
            _close_lists()
            level = min(len(heading.group(1)) + 1, 4)
            out.append(f"<h{level}>{_inline_markdown_to_html(heading.group(2))}</h{level}>")
            continue

        ul_match = re.match(r"^[-*]\s+(.+)$", stripped)
        if ul_match:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{_inline_markdown_to_html(ul_match.group(1))}</li>")
            continue

        ol_match = re.match(r"^\d+\.\s+(.+)$", stripped)
        if ol_match:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{_inline_markdown_to_html(ol_match.group(1))}</li>")
            continue

        _close_lists()
        out.append(f"<p>{_inline_markdown_to_html(line)}</p>")

    if in_code_block and code_lines:
        out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
    _close_lists()
    return "".join(out) or "<p></p>"


def format_reply_html(agent: AgentConfig, reply_text: str) -> str:
    """Format an agent reply as Teams HTML with attribution and echo-guard marker."""
    text = reply_text.strip()
    if len(text) > MAX_TEAMS_REPLY_CHARS:
        text = text[: MAX_TEAMS_REPLY_CHARS - 40] + "\n\n[Reply shortened for Teams]"
    prefix = ""
    if agent.reply_prefix:
        prefix = agent.reply_prefix.format(
            display_name=agent.display_name,
            agent_id=agent.id,
        )
    full_markdown = f"{prefix}{text}" if prefix else text
    inner_html = markdown_to_teams_html(full_markdown)
    safe_id = html.escape(agent.id, quote=True)
    return f'<div {AGENT_MARKER_ATTR}="{safe_id}">{inner_html}</div>'


def format_working_html(agent: AgentConfig, status_text: str = "Working…") -> str:
    """Format a live working-status placeholder message with attribution and echo guard."""
    safe_status = status_text.strip() or "Working…"
    return format_reply_html(agent, f"*{safe_status}*")
