"""Tests for WorkIQ MCP HTTP client using an injectable async transport."""

from __future__ import annotations

import json

import pytest

from amplifier_acp_teams_workiq.config import WorkIQConfig
from amplifier_acp_teams_workiq.workiq_client import (
    HttpResponse,
    RateLimitError,
    WorkIQAuthError,
    WorkIQClient,
    WorkIQError,
)


def _json_response(
    payload: object, status_code: int = 200, headers: dict[str, str] | None = None
) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        headers=headers or {},
        body=json.dumps(payload).encode("utf-8"),
    )


@pytest.mark.asyncio
async def test_fetch_unwraps_structured_content_and_lists_chats() -> None:
    seen_auth: list[str] = []

    async def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        if url.endswith("/health"):
            return _json_response({"status": "ok", "tools_count": 15})
        seen_auth.append(headers.get("Authorization", ""))
        req = json.loads((body or b"{}").decode())
        assert req["method"] == "tools/call"
        assert req["params"]["name"] == "fetch"
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {
                    "content": [],
                    "isError": False,
                    "structuredContent": {
                        "results": [
                            {
                                "statusCode": 200,
                                "data": {
                                    "value": [
                                        {
                                            "id": "19:chat-1@thread.v2",
                                            "topic": "Test Chat",
                                            "chatType": "group",
                                            "lastUpdatedDateTime": "2026-12-18T21:00:00Z",
                                            "lastMessagePreview": {
                                                "id": "1700001",
                                                "createdDateTime": "2026-12-18T21:00:00Z",
                                                "body": {"content": "<p>Hi</p>"},
                                                "from": {"user": {"displayName": "Alice"}},
                                            },
                                        }
                                    ]
                                },
                            }
                        ]
                    },
                },
            }
        )

    client = WorkIQClient(WorkIQConfig(), transport=transport, bearer_token="secret-tok")
    health = await client.health()
    assert health["status"] == "ok"
    chats = await client.list_recent_chats(top=5)
    assert len(chats) == 1
    assert chats[0].chat_id == "19:chat-1@thread.v2"
    assert chats[0].last_message_id == "1700001"
    assert seen_auth == ["Bearer secret-tok"]


@pytest.mark.asyncio
async def test_graph_429_raises_rate_limit_error() -> None:
    async def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        req = json.loads((body or b"{}").decode())
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "results": [
                            {
                                "statusCode": 429,
                                "headers": {"Retry-After": "17"},
                                "error": {"code": "TooManyRequests"},
                            }
                        ]
                    },
                },
            }
        )

    client = WorkIQClient(WorkIQConfig(), transport=transport, bearer_token="tok")
    with pytest.raises(RateLimitError) as exc_info:
        await client.get_me()
    assert exc_info.value.retry_after == 17.0


@pytest.mark.asyncio
async def test_send_channel_reply_and_graph_error() -> None:
    calls: list[dict] = []

    async def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        req = json.loads((body or b"{}").decode())
        calls.append(req["params"])
        if "bad-chat" in json.dumps(req):
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"results": [{"statusCode": 403, "error": "Forbidden"}]}
                                ),
                            }
                        ],
                    },
                }
            )
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "results": [{"statusCode": 201, "data": {"id": "reply-99"}}]
                    },
                },
            }
        )

    client = WorkIQClient(WorkIQConfig(), transport=transport, bearer_token="tok")
    res = await client.send_channel_message(
        "team-1", "chan-1", "<p>hi</p>", reply_to_id="root-5"
    )
    assert res["id"] == "reply-99"
    assert calls[0]["name"] == "create_entity"
    assert "/messages/root-5/replies" in calls[0]["arguments"]["parentUrl"]

    with pytest.raises(WorkIQError, match="Graph HTTP 403"):
        await client.send_chat_message("bad-chat", "<p>fail</p>")


@pytest.mark.asyncio
async def test_single_object_envelope_update_and_reactions() -> None:
    calls: list[dict] = []

    async def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        req = json.loads((body or b"{}").decode())
        calls.append(req["params"])
        name = req["params"]["name"]
        if name == "create_entity":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "statusCode": 201,
                            "data": {"id": "msg-555", "createdDateTime": "2026-12-18T22:00:00Z"},
                        },
                    },
                }
            )
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {
                    "isError": False,
                    "structuredContent": {"statusCode": 204, "data": None},
                },
            }
        )

    client = WorkIQClient(WorkIQConfig(), transport=transport, bearer_token="tok")
    created = await client.send_chat_message("19:abc", "<p>Working…</p>")
    assert created["id"] == "msg-555"

    await client.update_chat_message("19:abc", "msg-555", "<p>Done!</p>")
    await client.set_chat_reaction("19:abc", "msg-1", "👀")
    await client.unset_chat_reaction("19:abc", "msg-1", "👀")

    assert [c["name"] for c in calls] == [
        "create_entity",
        "update_entity",
        "do_action",
        "do_action",
    ]
    assert calls[1]["arguments"]["entityUrl"].endswith("/messages/msg-555")
    assert calls[2]["arguments"]["actionUrl"].endswith("/messages/msg-1/setReaction")
    assert calls[3]["arguments"]["actionUrl"].endswith("/messages/msg-1/unsetReaction")


@pytest.mark.asyncio
async def test_auth_required_rpc_and_401_raise_workiq_auth_error() -> None:
    responses = [
        _json_response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "error": {
                    "code": -32002,
                    "message": "WorkIQ re-authentication required: AADSTS530084",
                    "data": {
                        "auth_required": True,
                        "remedy": "Run workiq auth login --account user@microsoft.com",
                    },
                },
            }
        ),
        _json_response(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "results": [{"statusCode": 401, "error": {"code": "InvalidAuthenticationToken"}}]
                    },
                },
            }
        ),
    ]

    async def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        return responses.pop(0)

    client = WorkIQClient(WorkIQConfig(), transport=transport, bearer_token="tok")
    with pytest.raises(WorkIQAuthError) as exc_info:
        await client.get_me()
    assert "user@microsoft.com" in exc_info.value.remedy

    with pytest.raises(WorkIQAuthError, match="Graph HTTP 401"):
        await client.get_me()
