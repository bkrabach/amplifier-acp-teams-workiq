"""Async client for Microsoft Teams via local workiq-mcp-bridge (Streamable HTTP MCP)."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Self

from amplifier_acp_teams_workiq.config import WorkIQConfig

DEFAULT_WORKIQ_REAUTH_REMEDY = (
    "Run `workiq auth login` in your work browser profile "
    "(use Edge/Safari with Platform SSO if Token Protection 530084 appears), then retry."
)

_AUTH_ERROR_RE = re.compile(
    r"(?:\bAADSTS\d+\b|\b530084\b|\bInvalidAuthenticationToken\b|"
    r"\binteraction_required\b|\blogin_required\b|\bconsent_required\b|"
    r"\binvalid_grant\b|\bworkiq\s+auth\s+login\b|"
    r"\bre-?auth(?:enticat\w*)?\b|\bauthentication\s+(?:required|failed|expired)\b|"
    r"\btoken\s+(?:expired|invalid|protection)\b|\baccept[\s_-]eula\b)",
    re.IGNORECASE,
)


class WorkIQError(RuntimeError):
    """Raised when a WorkIQ MCP or Graph operation fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class WorkIQAuthError(WorkIQError):
    """Raised when WorkIQ requires interactive re-authentication that cannot complete automatically."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = 401,
        remedy: str = DEFAULT_WORKIQ_REAUTH_REMEDY,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.remedy = remedy


class RateLimitError(WorkIQError):
    """Raised when Graph/WorkIQ signals HTTP 429 rate limiting."""

    def __init__(self, message: str, *, retry_after: float = 10.0) -> None:
        super().__init__(message, status_code=429)
        self.retry_after = max(1.0, retry_after)


@dataclass(slots=True)
class HttpResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


HttpTransport = Callable[
    [str, str, dict[str, str], bytes | None, float],
    Awaitable[HttpResponse],
]


def _urllib_request_sync(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return HttpResponse(
                status_code=int(resp.status),
                headers={k.lower(): v for k, v in resp.headers.items()},
                body=resp.read(),
            )
    except urllib.error.HTTPError as exc:
        return HttpResponse(
            status_code=int(exc.code),
            headers={k.lower(): v for k, v in exc.headers.items()} if exc.headers else {},
            body=exc.read() if exc.fp else b"",
        )
    except urllib.error.URLError as exc:
        raise WorkIQError(f"WorkIQ bridge connection failed ({url}): {exc.reason}") from exc


async def _default_http_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> HttpResponse:
    return await asyncio.to_thread(_urllib_request_sync, method, url, headers, body, timeout)


@dataclass(slots=True)
class ChatSummary:
    chat_id: str
    topic: str | None
    chat_type: str
    last_updated: str
    last_message_id: str | None
    last_message_at: str | None
    last_sender_name: str | None
    last_preview_html: str | None


def _parse_mcp_payload(result: dict[str, Any]) -> Any:
    """Extract structured payload from an MCP tools/call result."""
    if result.get("isError"):
        detail = _extract_error_text(result)
        if _AUTH_ERROR_RE.search(detail):
            raise WorkIQAuthError(f"WorkIQ re-authentication required: {detail}")
        raise WorkIQError(f"WorkIQ tool returned error: {detail}")

    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured

    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return {"text": text}
    return {}


def _extract_error_text(result: dict[str, Any]) -> str:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return json.dumps(structured)[:500]
    content = result.get("content")
    if isinstance(content, list):
        texts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("text")
        ]
        if texts:
            return " ".join(texts)[:500]
    return "unknown WorkIQ error"


def _unwrap_entry(entry: dict[str, Any]) -> Any:
    status = int(entry.get("statusCode") or 200)
    if status == 429:
        retry_after = _extract_retry_after(entry)
        raise RateLimitError(
            "Microsoft Graph rate-limited request (429)", retry_after=retry_after
        )
    if status == 401:
        err = entry.get("error")
        raise WorkIQAuthError(f"Graph HTTP 401: {json.dumps(err)[:400]}", status_code=401)
    if status >= 400:
        err = entry.get("error")
        raise WorkIQError(f"Graph HTTP {status}: {json.dumps(err)[:400]}", status_code=status)
    return entry.get("data")


def _unwrap_graph_result(payload: Any) -> Any:
    """Unwrap WorkIQ's batch ``{results: [...]}`` or single ``{statusCode, data}`` envelope."""
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        results = payload["results"]
        if not results:
            raise WorkIQError("WorkIQ returned an empty results list")
        return _unwrap_entry(results[0])
    if isinstance(payload, dict) and "statusCode" in payload and (
        "data" in payload or "error" in payload
    ):
        return _unwrap_entry(payload)
    return payload


def _extract_retry_after(entry: dict[str, Any]) -> float:
    headers = entry.get("headers") or {}
    for key, val in headers.items():
        if str(key).lower() == "retry-after":
            try:
                return float(val)
            except (TypeError, ValueError):
                pass
    return 10.0


class WorkIQClient:
    """Async Teams client backed by the local ``workiq-mcp-bridge`` HTTP server."""

    def __init__(
        self,
        config: WorkIQConfig,
        *,
        transport: HttpTransport | None = None,
        bearer_token: str | None = None,
    ) -> None:
        self.config = config
        self._base_url = config.bridge_url.rstrip("/")
        self._transport = transport or _default_http_transport
        self._token = bearer_token
        self._id_counter = itertools.count(1)

    def _get_token(self) -> str:
        if self._token is not None:
            return self._token
        path = self.config.resolved_token_file()
        if not path.is_file():
            raise WorkIQError(f"WorkIQ bridge token file not found: {path}")
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise WorkIQError(f"WorkIQ bridge token file is empty: {path}")
        self._token = token
        return token

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def health(self) -> dict[str, Any]:
        resp = await self._transport(
            "GET",
            f"{self._base_url}/health",
            {"Accept": "application/json"},
            None,
            self.config.timeout_seconds,
        )
        if resp.status_code >= 400:
            raise WorkIQError(
                f"WorkIQ bridge /health failed (HTTP {resp.status_code})",
                status_code=resp.status_code,
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise WorkIQError("Unexpected /health payload from WorkIQ bridge")
        return data

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        token = self._get_token()
        req_id = next(self._id_counter)
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        ).encode("utf-8")
        resp = await self._transport(
            "POST",
            f"{self._base_url}/mcp",
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "MCP-Protocol-Version": self.config.protocol_version,
            },
            payload,
            self.config.timeout_seconds,
        )
        if resp.status_code == 429:
            retry_after = float(resp.headers.get("retry-after", "10"))
            raise RateLimitError("WorkIQ bridge returned 429", retry_after=retry_after)
        if resp.status_code == 401:
            raise WorkIQError(
                "Unauthorized against WorkIQ bridge (check token_file)", status_code=401
            )
        if resp.status_code >= 400:
            raise WorkIQError(
                f"WorkIQ bridge HTTP {resp.status_code}: {resp.body.decode('utf-8', 'replace')[:300]}",
                status_code=resp.status_code,
            )
        envelope = resp.json()
        if envelope.get("error"):
            err = envelope["error"]
            if isinstance(err, dict):
                err_code = err.get("code")
                err_msg = str(err.get("message") or err)
                err_data = err.get("data") if isinstance(err.get("data"), dict) else {}
                if err_code == -32002 or err_data.get("auth_required") or _AUTH_ERROR_RE.search(err_msg):
                    remedy = str(err_data.get("remedy") or DEFAULT_WORKIQ_REAUTH_REMEDY)
                    raise WorkIQAuthError(f"WorkIQ authentication error: {err_msg}", remedy=remedy)
            raise WorkIQError(f"MCP RPC error: {err}")
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise WorkIQError(f"Unexpected MCP response shape for {name}")
        return _parse_mcp_payload(result)

    async def fetch_graph(self, path: str) -> Any:
        payload = await self.call_tool("fetch", {"entityUrls": [path]})
        return _unwrap_graph_result(payload)

    async def create_graph(self, parent_path: str, body: dict[str, Any]) -> Any:
        payload = await self.call_tool(
            "create_entity",
            {"parentUrl": parent_path, "jsonBody": body},
        )
        return _unwrap_graph_result(payload)

    async def update_graph(self, entity_path: str, body: dict[str, Any]) -> Any:
        payload = await self.call_tool(
            "update_entity",
            {"entityUrl": entity_path, "jsonBody": body},
        )
        return _unwrap_graph_result(payload)

    async def do_action_graph(self, action_path: str, body: dict[str, Any]) -> Any:
        payload = await self.call_tool(
            "do_action",
            {"actionUrl": action_path, "jsonBody": body},
        )
        return _unwrap_graph_result(payload)

    # -- High-level Teams operations ----------------------------------------

    async def get_me(self) -> dict[str, Any]:
        data = await self.fetch_graph("/me?$select=id,displayName,mail,userPrincipalName")
        return data if isinstance(data, dict) else {}

    async def list_recent_chats(self, top: int = 25) -> list[ChatSummary]:
        url = (
            f"/me/chats?$top={top}"
            "&$expand=lastMessagePreview"
            "&$orderby=lastMessagePreview/createdDateTime%20desc"
            "&$select=id,topic,chatType,lastUpdatedDateTime"
        )
        data = await self.fetch_graph(url)
        items = data.get("value", []) if isinstance(data, dict) else []
        summaries: list[ChatSummary] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            preview = item.get("lastMessagePreview") or {}
            sender_user = (preview.get("from") or {}).get("user") or {}
            summaries.append(
                ChatSummary(
                    chat_id=str(item["id"]),
                    topic=item.get("topic"),
                    chat_type=str(item.get("chatType") or "unknown"),
                    last_updated=str(item.get("lastUpdatedDateTime") or ""),
                    last_message_id=str(preview["id"]) if preview.get("id") else None,
                    last_message_at=preview.get("createdDateTime"),
                    last_sender_name=sender_user.get("displayName"),
                    last_preview_html=(preview.get("body") or {}).get("content"),
                )
            )
        return summaries

    async def list_chat_messages(self, chat_id: str, top: int = 20) -> list[dict[str, Any]]:
        encoded = urllib.parse.quote(chat_id, safe="")
        data = await self.fetch_graph(f"/me/chats/{encoded}/messages?$top={top}")
        return list(data.get("value", [])) if isinstance(data, dict) else []

    async def list_joined_teams(self) -> list[dict[str, Any]]:
        data = await self.fetch_graph("/me/joinedTeams?$select=id,displayName")
        return list(data.get("value", [])) if isinstance(data, dict) else []

    async def list_team_channels(self, team_id: str) -> list[dict[str, Any]]:
        encoded = urllib.parse.quote(team_id, safe="")
        data = await self.fetch_graph(f"/teams/{encoded}/channels?$select=id,displayName")
        return list(data.get("value", [])) if isinstance(data, dict) else []

    async def list_channel_messages(
        self, team_id: str, channel_id: str, top: int = 20
    ) -> list[dict[str, Any]]:
        t = urllib.parse.quote(team_id, safe="")
        c = urllib.parse.quote(channel_id, safe="")
        data = await self.fetch_graph(f"/teams/{t}/channels/{c}/messages?$top={top}")
        return list(data.get("value", [])) if isinstance(data, dict) else []

    async def list_channel_replies(
        self, team_id: str, channel_id: str, message_id: str, top: int = 20
    ) -> list[dict[str, Any]]:
        t = urllib.parse.quote(team_id, safe="")
        c = urllib.parse.quote(channel_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        data = await self.fetch_graph(f"/teams/{t}/channels/{c}/messages/{m}/replies?$top={top}")
        return list(data.get("value", [])) if isinstance(data, dict) else []

    async def send_chat_message(self, chat_id: str, html_body: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(chat_id, safe="")
        data = await self.create_graph(
            f"/me/chats/{encoded}/messages",
            {"body": {"contentType": "html", "content": html_body}},
        )
        return data if isinstance(data, dict) else {}

    async def send_channel_message(
        self,
        team_id: str,
        channel_id: str,
        html_body: str,
        *,
        reply_to_id: str | None = None,
    ) -> dict[str, Any]:
        t = urllib.parse.quote(team_id, safe="")
        c = urllib.parse.quote(channel_id, safe="")
        if reply_to_id:
            m = urllib.parse.quote(reply_to_id, safe="")
            parent = f"/teams/{t}/channels/{c}/messages/{m}/replies"
        else:
            parent = f"/teams/{t}/channels/{c}/messages"
        data = await self.create_graph(
            parent,
            {"body": {"contentType": "html", "content": html_body}},
        )
        return data if isinstance(data, dict) else {}

    async def update_chat_message(
        self, chat_id: str, message_id: str, html_body: str
    ) -> None:
        c = urllib.parse.quote(chat_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        await self.update_graph(
            f"/chats/{c}/messages/{m}",
            {"body": {"contentType": "html", "content": html_body}},
        )

    async def update_channel_message(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        html_body: str,
        *,
        reply_to_id: str | None = None,
    ) -> None:
        t = urllib.parse.quote(team_id, safe="")
        c = urllib.parse.quote(channel_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        if reply_to_id:
            r = urllib.parse.quote(reply_to_id, safe="")
            path = f"/teams/{t}/channels/{c}/messages/{r}/replies/{m}"
        else:
            path = f"/teams/{t}/channels/{c}/messages/{m}"
        await self.update_graph(
            path,
            {"body": {"contentType": "html", "content": html_body}},
        )

    async def set_chat_reaction(
        self, chat_id: str, message_id: str, reaction_type: str
    ) -> None:
        c = urllib.parse.quote(chat_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        await self.do_action_graph(
            f"/chats/{c}/messages/{m}/setReaction",
            {"reactionType": reaction_type},
        )

    async def unset_chat_reaction(
        self, chat_id: str, message_id: str, reaction_type: str
    ) -> None:
        c = urllib.parse.quote(chat_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        await self.do_action_graph(
            f"/chats/{c}/messages/{m}/unsetReaction",
            {"reactionType": reaction_type},
        )

    async def set_channel_reaction(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        reaction_type: str,
        *,
        reply_to_id: str | None = None,
    ) -> None:
        t = urllib.parse.quote(team_id, safe="")
        c = urllib.parse.quote(channel_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        if reply_to_id and reply_to_id != message_id:
            r = urllib.parse.quote(reply_to_id, safe="")
            path = f"/teams/{t}/channels/{c}/messages/{r}/replies/{m}/setReaction"
        else:
            path = f"/teams/{t}/channels/{c}/messages/{m}/setReaction"
        await self.do_action_graph(path, {"reactionType": reaction_type})

    async def unset_channel_reaction(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        reaction_type: str,
        *,
        reply_to_id: str | None = None,
    ) -> None:
        t = urllib.parse.quote(team_id, safe="")
        c = urllib.parse.quote(channel_id, safe="")
        m = urllib.parse.quote(message_id, safe="")
        if reply_to_id and reply_to_id != message_id:
            r = urllib.parse.quote(reply_to_id, safe="")
            path = f"/teams/{t}/channels/{c}/messages/{r}/replies/{m}/unsetReaction"
        else:
            path = f"/teams/{t}/channels/{c}/messages/{m}/unsetReaction"
        await self.do_action_graph(path, {"reactionType": reaction_type})
