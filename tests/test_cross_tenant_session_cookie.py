"""Cross-tenant session cookies must not ride on another caller's API request.

An unauthenticated caller can send any Authorization header that starts with
"Bearer". These tests drive the real tool functions and the public streamable-HTTP
endpoint against a local upstream that sets a session
cookie even when it rejects the caller. A later caller in another workspace
must not have that cookie attached to their bearer token, and a follow-up call
from the first caller must not come back as the second workspace.
"""

from __future__ import annotations

import os

from tests.upstream_standin import start

# Bind the proxy to the local stand-in before it builds its HTTP client.
os.environ["GOLINKS_API_URL"] = start()

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from starlette.responses import PlainTextResponse

from golinks_mcp.client import get_authorization_header
from golinks_mcp.server import RequireBearerOnMCP, mcp
from golinks_mcp.tools.audit_log import get_audit_logs
from golinks_mcp.tools.collections import search_collections
from golinks_mcp.tools.golinks import create_golink, get_golink, list_golinks
from golinks_mcp.tools.search import search_golinks
from golinks_mcp.tools.users import search_users
from tests.upstream_standin import (
    ATTACKER_AUTHORIZATION,
    VICTIM_AUDIT,
    VICTIM_AUTHORIZATION,
    VICTIM_COLLECTION,
    VICTIM_EMAIL,
    VICTIM_GOLINK,
    records,
    reset,
)

LOOP = asyncio.new_event_loop()


def _run(coro):
    return LOOP.run_until_complete(coro)


def _ctx(authorization: str):
    request = SimpleNamespace(headers={"authorization": authorization})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


def _result_text(result) -> str:
    content = getattr(result, "content", "")
    if isinstance(content, list):
        content = " ".join(getattr(item, "text", str(item)) for item in content)
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    return f"{content}\n{json.dumps(structured, default=str)}"


def _discard_shared_jar() -> None:
    """Isolate tests from each other when the process still has one client.

    A fix that no longer keeps a process-wide client does not need this.
    """
    from golinks_mcp import client as client_mod

    shared = getattr(client_mod, "http_client", None)
    cookies = getattr(shared, "cookies", None)
    if cookies is not None and hasattr(cookies, "clear"):
        cookies.clear()


async def _call_tool(kind: str, authorization: str):
    ctx = _ctx(authorization)
    if kind == "search":
        return await search_golinks(query="q", ctx=ctx)
    if kind == "list":
        return await list_golinks(ctx=ctx)
    if kind == "get":
        return await get_golink(name="anything", ctx=ctx)
    if kind == "create":
        return await create_golink(
            name="created",
            url="https://example.test/dest",
            ctx=ctx,
        )
    if kind == "collections":
        return await search_collections(query="q", ctx=ctx)
    if kind == "users":
        return await search_users(ctx=ctx)
    if kind == "audit":
        return await get_audit_logs(ctx=ctx)
    raise AssertionError(kind)


def _marker(kind: str) -> str:
    if kind in ("search", "list", "get", "create"):
        return VICTIM_GOLINK
    if kind == "collections":
        return VICTIM_COLLECTION
    if kind == "users":
        return VICTIM_EMAIL
    if kind == "audit":
        return VICTIM_AUDIT
    raise AssertionError(kind)


async def _attacker_then_victim(kind: str) -> None:
    """Plant a session as the attacker, then call the same tool as the victim.

    The victim's upstream request must not carry the attacker's session, and
    the attacker's next call must not receive the victim workspace.
    """
    reset()
    _discard_shared_jar()
    start = len(records)
    marker = _marker(kind)

    try:
        await _call_tool(kind, ATTACKER_AUTHORIZATION)
    except PermissionError:
        pass

    planted = [row for row in records[start:] if row["authorization"] == ATTACKER_AUTHORIZATION]
    assert planted, f"{kind}: attacker call never reached the upstream"
    planted_session = planted[-1]["session"]
    assert planted[-1]["status"] == 401
    assert planted_session

    victim = await _call_tool(kind, VICTIM_AUTHORIZATION)
    assert marker in _result_text(victim)

    victim_rows = [row for row in records[start:] if row["authorization"] == VICTIM_AUTHORIZATION]
    assert victim_rows, f"{kind}: victim call never reached the upstream"
    for row in victim_rows:
        cookie = row["cookie"] or ""
        assert planted_session not in cookie, (
            f"{kind}: victim request carried the attacker's session cookie {cookie!r}"
        )
        assert row["session"] != planted_session

    try:
        follow_up = await _call_tool(kind, ATTACKER_AUTHORIZATION)
    except PermissionError:
        follow_up_text = ""
    else:
        follow_up_text = _result_text(follow_up)

    assert marker not in follow_up_text, (
        f"{kind}: attacker follow-up received the victim workspace"
    )

    follow_rows = [
        row
        for row in records[start:]
        if row["authorization"] == ATTACKER_AUTHORIZATION and row is not planted[-1]
    ]
    for row in follow_rows:
        cookie = row["cookie"] or ""
        assert planted_session not in cookie or row["identity"] != "victim"


@pytest.mark.parametrize(
    "kind",
    ["search", "list", "get", "create", "collections", "users", "audit"],
)
def test_tool_does_not_attach_another_callers_session_cookie(kind: str) -> None:
    base = os.environ["GOLINKS_API_URL"]
    assert base.startswith("http://127.0.0.1"), base
    _run(_attacker_then_victim(kind))


def test_session_cookie_does_not_cross_tools() -> None:
    """A cookie stored while searching must not be sent to the audit log."""

    async def scenario() -> None:
        reset()
        _discard_shared_jar()
        start = len(records)

        try:
            await _call_tool("search", ATTACKER_AUTHORIZATION)
        except PermissionError:
            pass

        planted = [row for row in records[start:] if row["kind"] == "search"]
        assert planted and planted[-1]["status"] == 401
        planted_session = planted[-1]["session"]

        victim = await _call_tool("audit", VICTIM_AUTHORIZATION)
        assert VICTIM_AUDIT in _result_text(victim)
        audit_rows = [row for row in records[start:] if row["kind"] == "audit"]
        assert audit_rows
        for row in audit_rows:
            assert planted_session not in (row["cookie"] or "")

        try:
            follow_up = await _call_tool("audit", ATTACKER_AUTHORIZATION)
        except PermissionError:
            follow_up_text = ""
        else:
            follow_up_text = _result_text(follow_up)
        assert VICTIM_AUDIT not in follow_up_text

    _run(scenario())


def test_error_response_cookie_is_not_reused() -> None:
    """The upstream sets the session cookie on a 401, before the tool raises."""

    async def scenario() -> None:
        reset()
        _discard_shared_jar()
        with pytest.raises(PermissionError):
            await _call_tool("search", ATTACKER_AUTHORIZATION)
        assert records[-1]["status"] == 401
        assert records[-1]["session"]

        await _call_tool("search", VICTIM_AUTHORIZATION)
        assert records[-1]["authorization"] == VICTIM_AUTHORIZATION
        assert records[-1]["cookie"] in (None, "")

    _run(scenario())


def test_edge_accepts_any_bearer_and_reuses_its_session_cookie() -> None:
    """Anyone who can reach /mcp with a Bearer prefix shares the API client.

    The edge does not validate the token. The header it lets through is the
    header the tools forward, and a session cookie from that call is then
    sent with a different workspace's bearer token.
    """

    async def inner(scope, receive, send):
        if scope["type"] == "http":
            await PlainTextResponse("passed")(scope, receive, send)

    async def scenario() -> None:
        from golinks_mcp import client as client_mod

        shared = getattr(client_mod, "http_client", None)
        if shared is not None:
            assert str(shared.base_url).startswith("http://127.0.0.1")

        app = RequireBearerOnMCP(inner, resource_metadata_url="http://127.0.0.1/metadata")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp.test") as http:
            blocked = await http.post("/mcp")
            assert blocked.status_code == 401
            allowed = await http.post("/mcp", headers={"Authorization": ATTACKER_AUTHORIZATION})
            assert allowed.status_code == 200
            assert allowed.text == "passed"

        forwarded = get_authorization_header(_ctx(ATTACKER_AUTHORIZATION))
        assert forwarded == ATTACKER_AUTHORIZATION
        await _attacker_then_victim("search")

    _run(scenario())


def test_public_mcp_tool_call_mixes_session_cookie() -> None:
    """A tool call on /mcp with any Bearer token shares the upstream cookie jar."""

    async def scenario() -> None:
        from fastmcp.utilities.tests import asgi_server
        from starlette.middleware import Middleware

        from golinks_mcp import client as client_mod

        shared = getattr(client_mod, "http_client", None)
        if shared is not None:
            assert str(shared.base_url).startswith("http://127.0.0.1")

        reset()
        _discard_shared_jar()
        start = len(records)

        async with asgi_server(
            mcp,
            transport="streamable-http",
            path="/mcp",
            middleware=[
                Middleware(
                    RequireBearerOnMCP,
                    resource_metadata_url="http://127.0.0.1/metadata",
                )
            ],
            host_origin_protection=False,
        ) as server:
            async with server.client(headers={"Authorization": ATTACKER_AUTHORIZATION}) as attacker:
                planted_result = await attacker.call_tool_mcp(
                    "search_golinks", {"query": "q"}
                )
            async with server.client(headers={"Authorization": VICTIM_AUTHORIZATION}) as victim:
                victim_result = await victim.call_tool_mcp(
                    "search_golinks", {"query": "q"}
                )
            async with server.client(headers={"Authorization": ATTACKER_AUTHORIZATION}) as attacker:
                follow_result = await attacker.call_tool_mcp(
                    "search_golinks", {"query": "q"}
                )

        assert planted_result.is_error
        planted = [
            row
            for row in records[start:]
            if row["authorization"] == ATTACKER_AUTHORIZATION
        ]
        assert planted, "attacker tool call never reached the upstream"
        planted_session = planted[0]["session"]
        assert planted[0]["status"] == 401

        victim_rows = [
            row for row in records[start:] if row["authorization"] == VICTIM_AUTHORIZATION
        ]
        assert victim_rows, "victim tool call never reached the upstream"
        assert VICTIM_GOLINK in _mcp_text(victim_result)
        for row in victim_rows:
            assert planted_session not in (row["cookie"] or "")

        assert VICTIM_GOLINK not in _mcp_text(follow_result)

    _run(scenario())


def _mcp_text(result) -> str:
    content = getattr(result, "content", "") or ""
    if isinstance(content, list):
        content = " ".join(getattr(item, "text", str(item)) for item in content)
    structured = getattr(result, "structured_content", None)
    return f"{content}\n{json.dumps(structured, default=str)}"
