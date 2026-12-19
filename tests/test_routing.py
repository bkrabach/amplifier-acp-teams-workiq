"""Tests for HTML extraction, echo guard, multi-agent routing, and reply formatting."""

from __future__ import annotations

from amplifier_acp_teams_workiq.config import AgentConfig, ChatRuleConfig
from amplifier_acp_teams_workiq.routing import (
    AGENT_MARKER_ATTR,
    IncomingMessage,
    format_reply_html,
    html_to_text,
    route_message,
)


def _agents() -> dict[str, AgentConfig]:
    return {
        "soren": AgentConfig(
            id="soren",
            display_name="Soren",
            aliases=["soren", "assistant"],
            command="/bin/echo",
        ),
        "vigil": AgentConfig(
            id="vigil",
            display_name="Vigil",
            aliases=["vigil"],
            command="/bin/echo",
        ),
    }


def _msg(
    text: str,
    *,
    raw_html: str | None = None,
    sender_id: str = "user-1",
    message_type: str = "message",
    is_deleted: bool = False,
) -> IncomingMessage:
    return IncomingMessage(
        conversation_key="chat:19:abc",
        kind="chat",
        message_id="m-1",
        created_at="2026-12-18T21:00:00Z",
        sender_id=sender_id,
        sender_name="Alice",
        raw_html=raw_html if raw_html is not None else f"<p>{text}</p>",
        text=text,
        chat_id="19:abc",
        message_type=message_type,
        is_deleted=is_deleted,
    )


def test_html_to_text_extracts_clean_lines() -> None:
    raw = "<p>Hello <b>world</b>&nbsp;!</p><p>Line two<br/>Line three</p>"
    assert html_to_text(raw) == "Hello world !\nLine two\nLine three"


def test_prefix_routing_multi_agent() -> None:
    agents = _agents()
    rule = ChatRuleConfig(
        kind="chat",
        chat_id="19:abc",
        trigger="prefix",
        allowed_agents=["soren", "vigil"],
    )

    d1 = route_message(_msg("@Soren summarize my inbox"), rule, agents)
    assert d1.should_handle and d1.agent_id == "soren"
    assert d1.cleaned_text == "summarize my inbox"

    d2 = route_message(_msg("Vigil: what did I miss?"), rule, agents)
    assert d2.should_handle and d2.agent_id == "vigil"
    assert d2.cleaned_text == "what did I miss?"

    d3 = route_message(_msg("!assistant ping"), rule, agents)
    assert d3.should_handle and d3.agent_id == "soren"
    assert d3.cleaned_text == "ping"

    d4 = route_message(_msg("Just talking to humans here"), rule, agents)
    assert not d4.should_handle
    assert d4.reason == "prefix_not_matched"


def test_dedicated_chat_routes_default_and_allows_explicit_override() -> None:
    agents = _agents()
    rule = ChatRuleConfig(
        kind="chat",
        chat_id="19:abc",
        trigger="all",
        default_agent="soren",
        allowed_agents=["soren", "vigil"],
    )

    d1 = route_message(_msg("Check my calendar"), rule, agents)
    assert d1.should_handle and d1.agent_id == "soren"
    assert d1.reason == "dedicated_chat_default"

    d2 = route_message(_msg("@vigil take this one"), rule, agents)
    assert d2.should_handle and d2.agent_id == "vigil"
    assert d2.cleaned_text == "take this one"


def test_echo_guards_block_sent_ids_markers_and_banner() -> None:
    agents = _agents()
    rule = ChatRuleConfig(
        kind="chat",
        chat_id="19:abc",
        trigger="all",
        default_agent="soren",
    )

    assert not route_message(_msg("hi"), rule, agents, is_sent_by_adapter=True).should_handle

    reply_html = format_reply_html(agents["soren"], "Here is your **summary**.")
    assert f'{AGENT_MARKER_ATTR}="soren"' in reply_html
    assert "<strong>[Soren · AI]</strong>" in reply_html

    # Even if SQLite didn't have the ID, the HTML marker stops any loop.
    d_marker = route_message(
        _msg(html_to_text(reply_html), raw_html=reply_html),
        rule,
        agents,
        is_sent_by_adapter=False,
    )
    assert not d_marker.should_handle
    assert d_marker.reason == "echo_marker"

    # Even if Teams strips the data-* attribute, the visible attribution banner stops any loop.
    stripped = "<p><strong>[Soren · AI]</strong></p><p>Hello!</p>"
    d_banner = route_message(
        _msg(html_to_text(stripped), raw_html=stripped),
        rule,
        agents,
        is_sent_by_adapter=False,
    )
    assert not d_banner.should_handle
    assert d_banner.reason == "echo_marker"


def test_self_messages_toggle() -> None:
    agents = _agents()
    rule = ChatRuleConfig(
        kind="chat",
        chat_id="19:abc",
        trigger="all",
        default_agent="soren",
        allow_self_messages=False,
    )
    d = route_message(_msg("hello", sender_id="me-123"), rule, agents, my_user_id="me-123")
    assert not d.should_handle
    assert d.reason == "self_messages_disabled"


def test_markdown_reply_formatting_handles_blocks_and_escaping() -> None:
    agent = _agents()["soren"]
    md = "## Update\n\n- Item `code` & <tag>\n- [Link](https://example.com)\n\n```\nx < y\n```"
    out = format_reply_html(agent, md)
    assert "<h3>Update</h3>" in out
    assert "<ul><li>Item <code>code</code> &amp; &lt;tag&gt;</li>" in out
    assert '<a href="https://example.com">Link</a>' in out
    assert "<pre><code>x &lt; y</code></pre>" in out
