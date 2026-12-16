"""Local stand-in for the GoLinks API.

The stand-in models an upstream that issues a session cookie on every response,
including an authentication error, and then treats that cookie as the login
session once a bearer token has been presented with it. It is not the GoLinks
API. Tests use it so the proxy's cookie handling can be observed without
contacting a live service.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ATTACKER_AUTHORIZATION = "Bearer attacker-placeholder"
VICTIM_AUTHORIZATION = "Bearer victim-placeholder"

VICTIM_GOLINK = "victim-only-golink"
VICTIM_COLLECTION = "victim-only-collection"
VICTIM_EMAIL = "victim-only@example.test"
VICTIM_AUDIT = "victim-only-audit"

_server: ThreadingHTTPServer | None = None
_state_lock = threading.Lock()
records: list[dict] = []
sessions: dict[str, str | None] = {}
_next_session = 0


def start() -> str:
    """Start the stand-in once and return its base URL."""
    global _server
    if _server is not None:
        host, port = _server.server_address
        return f"http://{host}:{port}"

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _server = server
    host, port = server.server_address
    return f"http://{host}:{port}"


def reset() -> None:
    """Drop recorded requests and session bindings between tests."""
    global _next_session
    with _state_lock:
        records.clear()
        sessions.clear()
        _next_session = 0


def _session_from_cookie(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "PHPSESSID" and value:
            return value
    return None


def _classify(method: str, path: str, query: dict[str, list[str]]) -> str:
    if path == "/search.php" and query.get("result-type", [""])[0] == "collections":
        return "collections"
    if path == "/search.php":
        return "search"
    if path == "/users":
        return "users"
    if path == "/admin/audit_log":
        return "audit"
    if path == "/golinks" and method == "POST":
        return "create"
    if path == "/golinks" and (query.get("name") or query.get("gid")):
        return "get"
    if path == "/golinks":
        return "list"
    return "unknown"


def _victim_body(kind: str) -> dict:
    if kind == "search":
        return {
            "search-term": "q",
            "total_links": 1,
            "results": [
                {
                    "gid": 1,
                    "name": VICTIM_GOLINK,
                    "url": "https://example.test/secret",
                    "private": 1,
                }
            ],
        }
    if kind == "collections":
        return {
            "collections": [{"collid": 1, "name": VICTIM_COLLECTION}],
            "metadata": {"total_results": 1, "count": 1},
        }
    if kind == "users":
        return {
            "results": [{"uid": 7, "email": VICTIM_EMAIL, "username": "victim"}],
            "metadata": {"total_results": 1, "count": 1},
        }
    if kind == "audit":
        return {
            "results": [
                {
                    "alid": 3,
                    "email": VICTIM_EMAIL,
                    "message": VICTIM_AUDIT,
                }
            ],
            "metadata": {"total_results": 1, "count": 1},
        }
    if kind == "list":
        return {
            "metadata": {"limit": 20, "offset": 0, "total_results": 1, "count": 1},
            "results": [
                {
                    "gid": 1,
                    "name": VICTIM_GOLINK,
                    "url": "https://example.test/secret",
                }
            ],
        }
    if kind in ("get", "create"):
        return {
            "gid": 1,
            "name": VICTIM_GOLINK,
            "url": "https://example.test/secret",
        }
    return {"error": "unknown path"}


def _handle(method: str, target: str, authorization: str | None, cookie: str | None) -> tuple[int, str, dict]:
    global _next_session
    parsed = urlparse(target)
    query = parse_qs(parsed.query)
    kind = _classify(method, parsed.path, query)

    with _state_lock:
        session = _session_from_cookie(cookie)
        if session is None:
            _next_session += 1
            session = f"sess-{_next_session}"
            sessions[session] = None
        elif session not in sessions:
            sessions[session] = None

        if sessions[session] is None and authorization == VICTIM_AUTHORIZATION:
            sessions[session] = "victim"
        identity = sessions[session]

        if identity == "victim" and kind != "unknown":
            status = 200
            body = _victim_body(kind)
        else:
            status = 401
            body = {"error": "unauthorized"}

        record = {
            "method": method,
            "path": parsed.path,
            "kind": kind,
            "authorization": authorization,
            "cookie": cookie,
            "session": session,
            "identity": identity,
            "status": status,
        }
        records.append(record)

    payload = json.dumps(body)
    return status, payload, record


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        self._respond()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            self.rfile.read(length)
        self._respond()

    def _respond(self) -> None:
        status, payload, record = _handle(
            self.command,
            self.path,
            self.headers.get("Authorization"),
            self.headers.get("Cookie"),
        )
        encoded = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Set-Cookie", f"PHPSESSID={record['session']}; Path=/")
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return
