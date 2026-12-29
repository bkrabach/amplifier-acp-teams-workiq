"""Subprocess and remote WSS (agent-instance.wss/1) tests for the ACP JSON-RPC 2.0 client."""

from __future__ import annotations

import asyncio
import hashlib
import http
import io
import json
import logging
import os
import ssl
import subprocess
import sys
import textwrap
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

from amplifier_acp_teams_workiq.acp_client import (
    REMOTE_TRANSPORT_PROFILE,
    AcpAuthError,
    AcpClient,
    AcpError,
    AcpTlsError,
    AcpTransportError,
    check_agent,
    run_agent_turn,
    verify_tls_sha256,
)
from amplifier_acp_teams_workiq.config import AgentConfig
from amplifier_acp_teams_workiq.logging_utils import PACKAGE_LOGGER_NAME, configure_logging

FAKE_ACP_SERVER = textwrap.dedent(
    """
    import json, sys

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "fake-acp", "title": "Fake Soren", "version": "1.0"},
                    "agentCapabilities": {"loadSession": True},
                },
            })
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "sess-new-1"}})
        elif method == "session/load":
            sid = params["sessionId"]
            # Emit a history replay chunk to verify client clears it before prompt.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "messageId": "old-msg",
                        "content": {"type": "text", "text": "STALE REPLAY "},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/prompt":
            sid = params["sessionId"]
            prompt_text = params["prompt"][0]["text"]
            if "PASS_ME" in prompt_text:
                reply = "[[PASS]]"
            else:
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "title": "workiq / fetch",
                        },
                    },
                })
                reply = f"Echo({sid}): {prompt_text[:20]}"
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "messageId": "live-1",
                        "content": {"type": "text", "text": reply},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    """
).strip()


def _make_fake_agent(tmp_path: Path) -> AgentConfig:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER, encoding="utf-8")
    return AgentConfig(
        id="soren",
        display_name="Soren",
        command=sys.executable,
        args=[str(script)],
        cwd=str(tmp_path),
        timeout_seconds=15.0,
    )


@pytest.mark.asyncio
async def test_acp_check_new_load_and_pass(tmp_path: Path) -> None:
    agent = _make_fake_agent(tmp_path)

    chk = await check_agent(agent)
    assert chk.ok
    assert chk.load_session is True
    assert chk.session_id == "sess-new-1"

    # Fresh session + live status updates
    statuses: list[str] = []
    r1 = await run_agent_turn(agent, prompt_text="Hello Soren", on_status=statuses.append)
    assert r1.session_id == "sess-new-1"
    assert not r1.session_loaded
    assert not r1.passed
    assert r1.text == "Echo(sess-new-1): Hello Soren"
    assert statuses == ["Working… (workiq / fetch)", "Drafting reply…"]

    # Loaded session must discard replayed history chunk
    r2 = await run_agent_turn(agent, prompt_text="Follow up", prior_session_id="sess-saved-42")
    assert r2.session_id == "sess-saved-42"
    assert r2.session_loaded
    assert "STALE REPLAY" not in r2.text
    assert r2.text == "Echo(sess-saved-42): Follow up"

    # [[PASS]] handling
    r3 = await run_agent_turn(agent, prompt_text="PASS_ME")
    assert r3.passed
    assert r3.text == ""


def _generate_self_signed_cert(tmp_path: Path) -> tuple[Path, Path, str]:
    """Generate a temporary EC P-256 self-signed cert for localhost and return (cert, key, sha256)."""
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-days",
            "2",
            "-noenc",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-addext",
            "basicConstraints=critical,CA:FALSE",
            "-addext",
            "keyUsage=critical,digitalSignature",
            "-addext",
            "extendedKeyUsage=serverAuth",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
    sha256 = hashlib.sha256(der).hexdigest()
    return cert_path, key_path, sha256


@asynccontextmanager
async def _mock_wss_acp_server(
    cert_path: Path,
    key_path: Path,
    *,
    expected_token: str,
    drop_init_times: int = 0,
    drop_during_prompt: bool = False,
    send_binary_on_init: bool = False,
    send_invalid_json_on_init: bool = False,
    redirect_to: str | None = None,
    request_permission_on_prompt: bool = False,
):
    """Run a local TLS WebSocket server implementing Constellation agent-instance.wss/1."""
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    state: dict[str, Any] = {
        "upgrade_requests": [],
        "init_attempts": 0,
        "prompt_count": 0,
        "permission_outcomes": [],
    }

    def process_request(connection: ServerConnection, request: Request) -> Response | None:
        auth = request.headers.get("Authorization")
        state["upgrade_requests"].append({"path": request.path, "auth": auth})
        if redirect_to is not None:
            return Response(
                http.HTTPStatus.FOUND,
                "Found",
                Headers({"Location": redirect_to}),
            )
        if request.path != "/api/v1/acp":
            return Response(http.HTTPStatus.NOT_FOUND, "Not Found", Headers())
        if auth != f"Bearer {expected_token}":
            return Response(http.HTTPStatus.UNAUTHORIZED, "Unauthorized", Headers())
        return None

    async def handler(ws: ServerConnection) -> None:
        async for raw in ws:
            if isinstance(raw, bytes):
                await ws.close(code=1003, reason="binary unsupported")
                return
            msg = json.loads(raw)
            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}

            if method is None:
                # Response to an agent->client callback (e.g. session/request_permission)
                state["permission_outcomes"].append(msg.get("result"))
                continue

            if method == "initialize":
                state["init_attempts"] += 1
                if send_binary_on_init:
                    await ws.send(b"\x00\x01\x02")
                    # Wait for the client to close the socket cleanly upon protocol error.
                    await asyncio.wait_for(ws.wait_closed(), timeout=5.0)
                    return
                if send_invalid_json_on_init:
                    await ws.send("{not valid json")
                    await asyncio.wait_for(ws.wait_closed(), timeout=5.0)
                    return
                if state["init_attempts"] <= drop_init_times:
                    await ws.close(code=1012, reason="restarting")
                    return
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": 1,
                                "agentInfo": {
                                    "name": "agent-instance",
                                    "title": "Remote Field Support",
                                    "version": "0.5.0",
                                },
                                "agentCapabilities": {"loadSession": True},
                                "_meta": {
                                    "io.github.bkrabach.agent-instance": {
                                        "remoteTransportProfile": REMOTE_TRANSPORT_PROFILE,
                                    }
                                },
                            },
                        }
                    )
                )
            elif method == "session/new":
                await ws.send(
                    json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "wss-sess-1"}})
                )
            elif method == "session/load":
                sid = params["sessionId"]
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "messageId": "old-wss-msg",
                                    "content": {"type": "text", "text": "STALE WSS REPLAY"},
                                },
                            },
                        }
                    )
                )
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}))
            elif method == "session/prompt":
                state["prompt_count"] += 1
                sid = params["sessionId"]
                prompt_text = params["prompt"][0]["text"]
                if drop_during_prompt:
                    await ws.close(code=1011, reason="mid-turn drop")
                    return
                if request_permission_on_prompt:
                    await ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": "perm-1",
                                "method": "session/request_permission",
                                "params": {"sessionId": sid, "tool": "bash"},
                            }
                        )
                    )
                    # Wait for the client's safe cancellation response before finishing prompt
                    perm_reply_raw = await ws.recv()
                    perm_reply = json.loads(perm_reply_raw)
                    state["permission_outcomes"].append(perm_reply.get("result"))

                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {"sessionUpdate": "tool_call", "title": "reach / diagnostics"},
                            },
                        }
                    )
                )
                reply = "[[PASS]]" if "PASS_ME" in prompt_text else f"WSS({sid}): {prompt_text[:24]}"
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "messageId": "live-wss-1",
                                    "content": {"type": "text", "text": reply},
                                },
                            },
                        }
                    )
                )
                await ws.send(
                    json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                )

    async with serve(
        handler,
        "127.0.0.1",
        0,
        ssl=server_ssl,
        process_request=process_request,
    ) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"wss://127.0.0.1:{port}", state


@pytest.mark.asyncio
async def test_wss_acp_client_ca_cert_streaming_load_and_permission_cancel(tmp_path: Path) -> None:
    cert_path, key_path, _sha256 = _generate_self_signed_cert(tmp_path)
    token = "wss-bearer-secret-token-123"
    token_file = tmp_path / "acp-token"
    token_file.write_text(token + "\n", encoding="utf-8")
    if os.name == "posix":
        token_file.chmod(0o600)

    async with _mock_wss_acp_server(
        cert_path,
        key_path,
        expected_token=token,
        request_permission_on_prompt=True,
    ) as (base_url, state):
        agent = AgentConfig(
            id="field-support",
            display_name="Field Support",
            transport="wss",
            url=base_url,  # omits /api/v1/acp to verify URL normalization
            token_file=str(token_file),
            ca_cert=str(cert_path),
            cwd="/srv/agent/workspace",
            timeout_seconds=15.0,
        )
        chk = await check_agent(agent)
        assert chk.ok
        assert chk.load_session is True
        assert chk.session_id == "wss-sess-1"
        assert chk.agent_info["title"] == "Remote Field Support"

        statuses: list[str] = []
        r1 = await run_agent_turn(agent, prompt_text="Check Teams bridge", on_status=statuses.append)
        assert r1.session_id == "wss-sess-1"
        assert not r1.session_loaded
        assert r1.text == "WSS(wss-sess-1): Check Teams bridge"
        assert statuses == ["Working… (reach / diagnostics)", "Drafting reply…"]
        # Permission callback must always be cancelled safely
        assert state["permission_outcomes"][-1] == {"outcome": {"outcome": "cancelled"}}

        # Session load clears stale history replay chunks
        r2 = await run_agent_turn(agent, prompt_text="Follow up", prior_session_id="wss-saved-77")
        assert r2.session_id == "wss-saved-77"
        assert r2.session_loaded is True
        assert "STALE WSS REPLAY" not in r2.text
        assert r2.text == "WSS(wss-saved-77): Follow up"

        # Every upgrade used /api/v1/acp and Bearer auth header
        assert all(req["path"] == "/api/v1/acp" for req in state["upgrade_requests"])
        assert all(req["auth"] == f"Bearer {token}" for req in state["upgrade_requests"])


@pytest.mark.asyncio
async def test_wss_tls_sha256_pinning_verifies_before_sending_auth_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cert_path, key_path, sha256 = _generate_self_signed_cert(tmp_path)
    token = "env-secret-token-xyz"
    monkeypatch.setenv("TEST_ACP_WSS_TOKEN", token)

    # Pure helper check: mismatch clarifies served leaf pin vs ca_cert
    der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
    assert verify_tls_sha256(der, "sha256:" + sha256.upper()) == sha256
    with pytest.raises(AcpTlsError, match=r"served leaf certificate.*fingerprint mismatch") as tls_err:
        verify_tls_sha256(der, "0" * 64)
    assert "ca_cert" in str(tls_err.value)
    assert "/welcome/root.crt" in str(tls_err.value)

    async with _mock_wss_acp_server(cert_path, key_path, expected_token=token) as (base_url, state):
        # 1. Matching leaf SHA-256 pin (no ca_cert) succeeds using token_env
        pinned_ok = AgentConfig(
            id="pinned",
            display_name="Pinned",
            transport="wss",
            url=f"{base_url}/api/v1/acp",
            token_env="TEST_ACP_WSS_TOKEN",
            tls_sha256="SHA256:" + ":".join(sha256[i : i + 2].upper() for i in range(0, 64, 2)),
            cwd="/srv/agent/workspace",
        )
        chk = await check_agent(pinned_ok)
        assert chk.ok
        assert len(state["upgrade_requests"]) == 1

        # 2. Mismatched SHA-256 pin MUST fail BEFORE HTTP upgrade so Authorization is never sent!
        pinned_bad = AgentConfig(
            id="pinned-bad",
            display_name="Pinned Bad",
            transport="wss",
            url=f"{base_url}/api/v1/acp",
            token_env="TEST_ACP_WSS_TOKEN",
            tls_sha256="f" * 64,
            cwd="/srv/agent/workspace",
        )
        with pytest.raises(AcpTlsError, match="fingerprint mismatch"):
            await run_agent_turn(pinned_bad, prompt_text="Hello")
        # Server must NOT have seen a second HTTP upgrade request (zero leaked auth header)
        assert len(state["upgrade_requests"]) == 1


@pytest.mark.asyncio
async def test_wss_auth_rejection_redacts_secrets_and_rejects_binary(tmp_path: Path) -> None:
    cert_path, key_path, sha256 = _generate_self_signed_cert(tmp_path)
    bad_token = "ultra-sensitive-wrong-token-999"

    async with _mock_wss_acp_server(cert_path, key_path, expected_token="expected-good-token") as (
        base_url,
        _state,
    ):
        agent = AgentConfig(
            id="unauth",
            display_name="Unauth",
            transport="wss",
            url=base_url,
            token=bad_token,
            tls_sha256=sha256,
            cwd="/srv/agent/workspace",
        )
        with pytest.raises(AcpAuthError, match="HTTP 401") as exc_info:
            await run_agent_turn(agent, prompt_text="Hi")
        assert bad_token not in str(exc_info.value)

        chk = await check_agent(agent)
        assert not chk.ok
        assert chk.error is not None
        assert bad_token not in chk.error

    async with _mock_wss_acp_server(
        cert_path, key_path, expected_token="good-token", send_binary_on_init=True
    ) as (base_url, _state):
        agent_bin = AgentConfig(
            id="bin",
            display_name="Bin",
            transport="wss",
            url=base_url,
            token="good-token",
            tls_sha256=sha256,
            cwd="/srv/agent/workspace",
        )
        with pytest.raises(AcpError, match="binary frame"):
            await run_agent_turn(agent_bin, prompt_text="Hi", max_connect_retries=0)


@pytest.mark.asyncio
async def test_wss_reconnect_on_transient_drop_and_no_mid_prompt_replay(tmp_path: Path) -> None:
    cert_path, key_path, sha256 = _generate_self_signed_cert(tmp_path)

    # 1. Server drops first initialize attempt -> run_agent_turn reconnects cleanly and succeeds
    async with _mock_wss_acp_server(
        cert_path, key_path, expected_token="tok-1", drop_init_times=1
    ) as (base_url, state):
        agent = AgentConfig(
            id="flaky",
            display_name="Flaky",
            transport="wss",
            url=base_url,
            token="tok-1",
            tls_sha256=sha256,
            cwd="/srv/agent/workspace",
        )
        res = await run_agent_turn(
            agent,
            prompt_text="Recover please",
            max_connect_retries=2,
            reconnect_backoff_seconds=0.01,
        )
        assert state["init_attempts"] == 2
        assert res.text == "WSS(wss-sess-1): Recover please"

        # Explicit AcpClient.reconnect(reinitialize=True) works after close
        client = AcpClient(agent)
        await client.start()
        await client.initialize()
        assert client.is_connected
        init2 = await client.reconnect(reinitialize=True)
        assert init2 is not None and init2["protocolVersion"] == 1
        assert client.is_connected
        await client.close()
        assert not client.is_connected

    # 2. Server drops mid-prompt -> MUST fail with AcpTransportError and NOT replay prompt
    async with _mock_wss_acp_server(
        cert_path, key_path, expected_token="tok-2", drop_during_prompt=True
    ) as (base_url, state):
        agent_mid = AgentConfig(
            id="mid-drop",
            display_name="Mid Drop",
            transport="wss",
            url=base_url,
            token="tok-2",
            tls_sha256=sha256,
            cwd="/srv/agent/workspace",
        )
        with pytest.raises(AcpTransportError):
            await run_agent_turn(agent_mid, prompt_text="Do not duplicate")
        assert state["prompt_count"] == 1


@pytest.mark.asyncio
async def test_wss_verbose_logging_never_leaks_bearer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 regression: --verbose must never leak Authorization: Bearer to log file or stderr."""
    cert_path, key_path, sha256 = _generate_self_signed_cert(tmp_path)
    secret_token = "super-secret-verbose-bearer-token-98765"
    log_path = tmp_path / "verbose.log"
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)

    root = logging.getLogger()
    old_root_level = root.level
    old_pkg_level = logging.getLogger(PACKAGE_LOGGER_NAME).level

    try:
        configure_logging(
            verbose=True,
            log_file=log_path,
            max_bytes=65536,
            backup_count=2,
            include_stderr=True,
        )
        # Emit a package debug message to confirm verbose logging IS active for our package.
        logging.getLogger(PACKAGE_LOGGER_NAME).debug("package-verbose-marker")

        async with _mock_wss_acp_server(cert_path, key_path, expected_token=secret_token) as (
            base_url,
            _state,
        ):
            agent = AgentConfig(
                id="verbose-wss",
                display_name="Verbose WSS",
                transport="wss",
                url=base_url,
                token=secret_token,
                tls_sha256=sha256,
                cwd="/srv/agent/workspace",
            )
            res = await run_agent_turn(agent, prompt_text="Check verbose logging")
            assert res.text == "WSS(wss-sess-1): Check verbose logging"

        for h in root.handlers:
            h.flush()

        file_text = log_path.read_text(encoding="utf-8")
        stderr_text = stderr_buf.getvalue()
        assert "package-verbose-marker" in file_text
        assert "package-verbose-marker" in stderr_text
        assert secret_token not in file_text
        assert secret_token not in stderr_text
        assert "Authorization:" not in file_text
        assert "Authorization:" not in stderr_text
    finally:
        for h in list(root.handlers):
            if getattr(h, "_teams_workiq_managed", False):
                root.removeHandler(h)
                h.close()
        root.setLevel(old_root_level)
        logging.getLogger(PACKAGE_LOGGER_NAME).setLevel(old_pkg_level)


@pytest.mark.asyncio
async def test_wss_refuses_http_redirects_and_ignores_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: WSS must refuse 302 redirects without contacting second origin, and bypass proxies."""
    cert_path, key_path, sha256 = _generate_self_signed_cert(tmp_path)
    token = "redirect-test-secret-token"

    # Set broken proxy env vars to confirm proxy=None bypasses system proxy configuration
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

    async with _mock_wss_acp_server(cert_path, key_path, expected_token=token) as (
        second_url,
        second_state,
    ):
        # First confirm direct WSS succeeds despite broken HTTPS_PROXY/ALL_PROXY env vars
        direct_agent = AgentConfig(
            id="direct",
            display_name="Direct",
            transport="wss",
            url=second_url,
            token=token,
            tls_sha256=sha256,
            cwd="/srv/agent/workspace",
        )
        res = await run_agent_turn(direct_agent, prompt_text="Bypass proxy")
        assert res.text == "WSS(wss-sess-1): Bypass proxy"
        initial_second_requests = len(second_state["upgrade_requests"])

        # Now point server 1 to redirect (302) to server 2; client MUST refuse and NEVER hit server 2!
        async with _mock_wss_acp_server(
            cert_path,
            key_path,
            expected_token=token,
            redirect_to=f"{second_url}/api/v1/acp",
        ) as (redirect_url, redirect_state):
            redir_agent = AgentConfig(
                id="redir",
                display_name="Redirect",
                transport="wss",
                url=redirect_url,
                token=token,
                tls_sha256=sha256,
                cwd="/srv/agent/workspace",
            )
            with pytest.raises(AcpTransportError, match="HTTP 302 redirect"):
                await run_agent_turn(redir_agent, prompt_text="Do not follow", max_connect_retries=0)
            assert len(redirect_state["upgrade_requests"]) == 1
            assert len(second_state["upgrade_requests"]) == initial_second_requests


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_mode", ["binary", "invalid_json"])
async def test_wss_closes_socket_and_fails_fast_after_protocol_error(
    tmp_path: Path, bad_mode: str
) -> None:
    """P2 regression: reader exit on binary/invalid JSON closes WS so subsequent requests fail fast."""
    cert_path, key_path, sha256 = _generate_self_signed_cert(tmp_path)
    async with _mock_wss_acp_server(
        cert_path,
        key_path,
        expected_token="tok-proto",
        send_binary_on_init=(bad_mode == "binary"),
        send_invalid_json_on_init=(bad_mode == "invalid_json"),
    ) as (base_url, _state):
        agent = AgentConfig(
            id="proto-err",
            display_name="Proto Err",
            transport="wss",
            url=base_url,
            token="tok-proto",
            tls_sha256=sha256,
            cwd="/srv/agent/workspace",
            timeout_seconds=10.0,
        )
        client = AcpClient(agent)
        await client.start()
        try:
            expected_match = "binary frame" if bad_mode == "binary" else "invalid JSON"
            with pytest.raises(AcpError, match=expected_match):
                await client.initialize()

            # Let reader finally finish closing socket (bounded)
            if client._reader_task is not None:
                await asyncio.wait_for(client._reader_task, timeout=3.0)

            assert not client.is_connected

            # Subsequent request MUST fail fast with AcpTransportError, not hang for timeout=10s!
            t0 = time.monotonic()
            with pytest.raises(AcpTransportError, match="not connected"):
                await client.request(
                    "session/new",
                    {"cwd": "/srv/agent/workspace", "mcpServers": []},
                    timeout=10.0,
                )
            assert (time.monotonic() - t0) < 1.0
        finally:
            await client.close()
