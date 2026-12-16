"""Security properties for the hosted Streamable HTTP endpoint.

The process started by ``python -m golinks_mcp`` mounts ``/mcp`` with
``RequireBearerOnMCP`` and the MCP Streamable HTTP handler. These tests drive
that ASGI app. They fail while an oversized body is buffered in full, and pass
once the server refuses that body before the whole payload is read.

Run:

    uv run python -m unittest tests.test_hosted_mcp_request_body
"""

from __future__ import annotations

import asyncio
import json
import unittest

from starlette.middleware import Middleware

from golinks_mcp.server import RequireBearerOnMCP, mcp

# Larger than a JSON-RPC message this server needs to accept, and larger than
# the few-megabyte cap a fixed transport is expected to enforce. The body is
# offered in small chunks so a fix can stop reading before the end.
_OVERSIZED_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_PLACEHOLDER_AUTHORIZATION = "Bearer placeholder"
_ACCEPT = b"application/json, text/event-stream"
_CONTENT_TYPE = b"application/json"


def _hosted_app():
    """Build the same HTTP app ``golinks_mcp.__main__.main`` serves."""
    return mcp.http_app(
        transport="streamable-http",
        path="/mcp",
        middleware=[
            Middleware(
                RequireBearerOnMCP,
                resource_metadata_url=(
                    "https://mcp.golinks.io/.well-known/oauth-protected-resource/mcp"
                ),
            )
        ],
    )


def _oversized_body() -> bytes:
    # Invalid JSON on purpose: the handler still has to buffer it before parsing.
    return b"{" + (b"x" * _OVERSIZED_BYTES)


def _initialize_body() -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "body-limit-test", "version": "0"},
            },
        }
    ).encode()


async def _post(
    app,
    body: bytes,
    *,
    content_length: int | None,
) -> tuple[int, int]:
    """POST ``/mcp`` and return ``(status, bytes the app pulled from the body)``."""
    pulled = 0
    offset = 0

    async def receive() -> dict:
        nonlocal pulled, offset
        if offset >= len(body):
            # The body is finished. Further reads are the client going away,
            # which lets a streaming response unwind instead of blocking.
            return {"type": "http.disconnect"}
        chunk = body[offset : offset + _CHUNK_BYTES]
        offset += len(chunk)
        pulled += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": offset < len(body),
        }

    status: int | None = None

    async def send(message: dict) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    headers = [
        (b"host", b"mcp.golinks.io"),
        (b"authorization", _PLACEHOLDER_AUTHORIZATION.encode()),
        (b"content-type", _CONTENT_TYPE),
        (b"accept", _ACCEPT),
    ]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": headers,
        "client": ("203.0.113.10", 443),
        "server": ("mcp.golinks.io", 80),
    }

    await asyncio.wait_for(app(scope, receive, send), timeout=30)
    if status is None:
        raise AssertionError("hosted /mcp returned no HTTP status")
    return status, pulled


class HostedMcpRequestBodyTests(unittest.IsolatedAsyncioTestCase):
    async def test_declared_oversized_body_is_refused_before_it_is_buffered(self) -> None:
        app = _hosted_app()
        body = _oversized_body()
        async with app.router.lifespan_context(app):
            status, pulled = await _post(
                app,
                body,
                content_length=len(body),
            )

        self.assertGreaterEqual(status, 400)
        self.assertLess(status, 500)
        self.assertLess(
            pulled,
            len(body),
            "the hosted /mcp handler buffered the entire declared body",
        )

    async def test_streamed_oversized_body_is_refused_before_it_is_buffered(self) -> None:
        app = _hosted_app()
        body = _oversized_body()
        async with app.router.lifespan_context(app):
            status, pulled = await _post(
                app,
                body,
                content_length=None,
            )

        self.assertGreaterEqual(status, 400)
        self.assertLess(status, 500)
        self.assertLess(
            pulled,
            len(body),
            "the hosted /mcp handler buffered the entire streamed body",
        )

    async def test_ordinary_initialize_is_not_refused_for_size(self) -> None:
        app = _hosted_app()
        body = _initialize_body()
        async with app.router.lifespan_context(app):
            status, pulled = await _post(
                app,
                body,
                content_length=len(body),
            )

        self.assertLess(status, 400, f"ordinary initialize was refused with HTTP {status}")
        self.assertEqual(pulled, len(body))


if __name__ == "__main__":
    unittest.main()
