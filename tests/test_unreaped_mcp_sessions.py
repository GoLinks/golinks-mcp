"""Hosted Streamable HTTP must not retain MCP sessions without a reap deadline.

The process entrypoint is ``python -m golinks_mcp`` (``golinks_mcp.__main__.main``).
These tests drive that server. A request the bearer-prefix gate accepts must not
leave a session in the process-wide session map after the response is finished
unless that session is still live and already has a finite idle deadline. A
client DELETE must drop the session, not only mark it terminated. A request the
gate rejects must not allocate a session at all.

The hosted entrypoint does not start the stdio server or the legacy SSE
transport, so those paths are not covered.
"""

from __future__ import annotations

import gc
import math
import os
import socket
import threading
import time
import unittest
from typing import Any

import httpx

from golinks_mcp.__main__ import main

_PLACEHOLDER_BEARER = "Bearer placeholder"
_ACCEPT = "application/json, text/event-stream"
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "session-reaping-test", "version": "0"},
    },
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _is_terminated(transport: Any) -> bool:
    flag = getattr(transport, "is_terminated", False)
    if callable(flag):
        flag = flag()
    return bool(flag)


def _has_finite_idle_deadline(transport: Any) -> bool:
    """True when this session is already scheduled to be reaped."""
    scope = getattr(transport, "idle_scope", None)
    if scope is None:
        return False
    try:
        return math.isfinite(float(scope.deadline))
    except (TypeError, ValueError):
        return False


def _live_session_managers() -> list[Any]:
    gc.collect()
    managers = []
    for obj in gc.get_objects():
        if obj.__class__.__name__ != "StreamableHTTPSessionManager":
            continue
        if not getattr(obj, "_has_started", False):
            continue
        managers.append(obj)
    return managers


def _tracked_sessions() -> list[tuple[str, Any, Any]]:
    """Every session the running server still holds, with its manager."""
    tracked = []
    for manager in _live_session_managers():
        instances = getattr(manager, "_server_instances", None) or {}
        for session_id, transport in instances.items():
            tracked.append((str(session_id), transport, manager))
    return tracked


def _unreaped_session_ids() -> list[str]:
    """Sessions that can accumulate for the life of the process.

    A live session with a finite idle deadline is bounded and not counted.
    A terminated session that is still tracked is counted: marking it
    terminated did not release it. Stateless mode keeps no sessions.
    """
    unreaped = []
    for session_id, transport, manager in _tracked_sessions():
        if getattr(manager, "stateless", False):
            unreaped.append(session_id)
            continue
        if _is_terminated(transport) or not _has_finite_idle_deadline(transport):
            unreaped.append(session_id)
    return unreaped


class HostedMcpSessionReapingTests(unittest.TestCase):
    """Requests that reach the hosted /mcp endpoint must not leak sessions."""

    port: int
    base_url: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.port = _free_port()
        os.environ["MCP_HOST"] = "127.0.0.1"
        os.environ["MCP_PORT"] = str(cls.port)
        cls._server = threading.Thread(target=main, name="golinks-mcp-test", daemon=True)
        cls._server.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        deadline = time.monotonic() + 20
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                response = httpx.get(f"{cls.base_url}/health", timeout=0.5)
                if response.status_code == 200:
                    return
            except Exception as exc:  # server still binding
                last_error = exc
                time.sleep(0.05)
        raise RuntimeError(f"hosted MCP server did not start: {last_error}")

    def setUp(self) -> None:
        self._client = httpx.Client(base_url=self.base_url, timeout=10)
        self.addCleanup(self._client.close)

    def _mcp(
        self,
        method: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        return self._client.request(
            method,
            "/mcp",
            headers=headers,
            json=json_body,
            content=content,
        )

    def _bearer_headers(self, session_id: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": _PLACEHOLDER_BEARER,
            "Content-Type": "application/json",
            "Accept": _ACCEPT,
        }
        if session_id is not None:
            headers["mcp-session-id"] = session_id
            headers["MCP-Protocol-Version"] = "2025-03-26"
        return headers

    def _assert_no_new_unreaped(self, before: set[str], label: str) -> None:
        after = set(_unreaped_session_ids())
        added = sorted(after - before)
        self.assertEqual(
            added,
            [],
            f"{label} left sessions retained with no finite idle deadline "
            f"(or still tracked after termination): {added}",
        )

    def test_rejected_requests_do_not_allocate_sessions(self) -> None:
        before = {session_id for session_id, _, _ in _tracked_sessions()}
        for authorization in (None, "Basic placeholder", "Bearer"):
            headers = {
                "Content-Type": "application/json",
                "Accept": _ACCEPT,
            }
            if authorization is not None:
                headers["Authorization"] = authorization
            response = self._mcp("POST", headers=headers, json_body=_INITIALIZE)
            self.assertEqual(response.status_code, 401, response.text)
            tracked = {session_id for session_id, _, _ in _tracked_sessions()}
            self.assertTrue(
                tracked <= before,
                "a rejected /mcp request allocated a session before refusing",
            )

    def test_initialize_does_not_accumulate_unreaped_sessions(self) -> None:
        before = set(_unreaped_session_ids())
        for _ in range(4):
            response = self._mcp(
                "POST",
                headers=self._bearer_headers(),
                json_body=_INITIALIZE,
            )
            if response.status_code == 401:
                self._assert_no_new_unreaped(before, "rejected initialize")
                return
            self.assertLess(response.status_code, 500, response.text)
        self._assert_no_new_unreaped(
            before,
            "initialize with only a bearer prefix, after the client finished",
        )

    def test_delete_removes_the_session(self) -> None:
        before = set(_unreaped_session_ids())
        opened = self._mcp(
            "POST",
            headers=self._bearer_headers(),
            json_body=_INITIALIZE,
        )
        if opened.status_code == 401:
            self._assert_no_new_unreaped(before, "rejected initialize")
            return
        self.assertLess(opened.status_code, 500, opened.text)
        session_id = opened.headers.get("mcp-session-id")
        if not session_id:
            self._assert_no_new_unreaped(before, "initialize that issued no session")
            return

        deleted = self._mcp(
            "DELETE",
            headers=self._bearer_headers(session_id),
        )
        self.assertLess(deleted.status_code, 500, deleted.text)
        still_tracked = {sid for sid, _, _ in _tracked_sessions()}
        self.assertNotIn(
            session_id,
            still_tracked,
            "DELETE left the session in the process-wide session map",
        )
        self._assert_no_new_unreaped(before, "DELETE")

    def test_requests_that_do_not_open_a_usable_session_are_not_retained(self) -> None:
        """Every /mcp operation that allocates a transport shares this bug."""
        attempts: list[tuple[str, dict[str, str], Any, bytes | None]] = [
            ("POST", self._bearer_headers(), None, b"not-json"),
            (
                "POST",
                self._bearer_headers(),
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                None,
            ),
            (
                "POST",
                self._bearer_headers(),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                None,
            ),
            (
                "GET",
                {
                    "Authorization": _PLACEHOLDER_BEARER,
                    "Accept": "text/event-stream",
                },
                None,
                None,
            ),
            ("DELETE", self._bearer_headers(), None, None),
        ]
        for method, headers, json_body, content in attempts:
            with self.subTest(method=method, body=json_body if json_body else content):
                before = set(_unreaped_session_ids())
                response = self._mcp(
                    method,
                    headers=headers,
                    json_body=json_body,
                    content=content,
                )
                if response.status_code == 401:
                    self._assert_no_new_unreaped(before, f"rejected {method}")
                    continue
                self.assertLess(response.status_code, 500, response.text)
                self._assert_no_new_unreaped(
                    before,
                    f"{method} /mcp that did not leave a client holding the session",
                )


if __name__ == "__main__":
    unittest.main()
