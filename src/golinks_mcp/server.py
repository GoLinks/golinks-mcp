import os

import fastmcp
from fastmcp.tools.function_tool import FunctionTool
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from golinks_mcp.tools.audit_log import AuditLogListOutput, get_audit_logs
from golinks_mcp.tools.collections import CollectionsListOutput, search_collections
from golinks_mcp.tools.golinks import (
    GoLinkOutput,
    GoLinksListOutput,
    create_golink,
    get_golink,
    list_golinks,
)
from golinks_mcp.tools.search import SearchGoLinksOutput, search_golinks
from golinks_mcp.tools.users import UsersListOutput, search_users

# OAuth discovery env vars with production defaults
_ISSUER = os.environ.get("GOLINKS_OAUTH_ISSUER", "https://www.golinks.io")
_AUTHORIZE_URL = os.environ.get(
    "GOLINKS_OAUTH_AUTHORIZE_URL",
    "https://app.golinks.io/oauth_authorize.php",
)
_TOKEN_URL = os.environ.get(
    "GOLINKS_OAUTH_TOKEN_URL",
    "https://api.golinks.io/oauth/token",
)
_REVOKE_URL = os.environ.get(
    "GOLINKS_OAUTH_REVOKE_URL",
    "https://api.golinks.io/oauth/revoke",
)
_MCP_RESOURCE_URL = os.environ.get("MCP_RESOURCE_URL", "https://mcp.golinks.io")

_SCOPES = ["golinks:read", "golinks:write", "search:read", "admin:read", "users:read"]
_OPENAI_CHALLENGE_TOKEN = "P1DPnUpwXo9fibpB43IR6ar4KQFzN3eJTgfdTThNDDU"

mcp = fastmcp.FastMCP("GoLinks")

mcp.add_tool(
    FunctionTool.from_function(
        list_golinks,
        title="List go links",
        output_schema=GoLinksListOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="List go links",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        get_golink,
        title="Get go link",
        output_schema=GoLinkOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="Get go link",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        search_golinks,
        title="Search go links",
        output_schema=SearchGoLinksOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="Search go links",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        create_golink,
        title="Create go link",
        output_schema=GoLinkOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="Create go link",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        get_audit_logs,
        title="Get audit logs",
        output_schema=AuditLogListOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="Get audit logs",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        search_collections,
        title="Search collections",
        output_schema=CollectionsListOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="Search collections",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        search_users,
        title="Search users",
        output_schema=UsersListOutput.model_json_schema(),
        annotations=ToolAnnotations(
            title="Search users",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)


MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024


class _RequestBodyTooLarge(Exception):
    pass


class RequireBearerOnMCP:
    """Return 401 + WWW-Authenticate on /mcp when no Bearer token is present,
    and refuse request bodies larger than ``max_body_bytes`` with 413.

    Without the 401, MCP clients (e.g. Claude) skip OAuth discovery and treat
    the connector as unauthenticated. The size limit is enforced while the body
    is streamed in, because downstream handlers buffer the whole body before
    parsing it.
    """

    def __init__(
        self,
        app: ASGIApp,
        resource_metadata_url: str,
        max_body_bytes: int = MAX_REQUEST_BODY_BYTES,
    ) -> None:
        self.app = app
        self._resource_metadata_url = resource_metadata_url
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)

        if scope["path"] == "/mcp":
            auth = headers.get("authorization", "")
            if not auth.lower().startswith("bearer "):
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": (
                            f'Bearer realm="GoLinks MCP", '
                            f'resource_metadata="{self._resource_metadata_url}"'
                        )
                    },
                )
                await response(scope, receive, send)
                return

        content_lengths = headers.getlist("content-length")
        if content_lengths:
            try:
                declared = {int(value) for value in content_lengths}
            except ValueError:
                declared = None
            if declared is None or len(declared) != 1 or min(declared) < 0:
                await PlainTextResponse("Invalid Content-Length", status_code=400)(
                    scope, receive, send
                )
                return
            if declared.pop() > self._max_body_bytes:
                await self._too_large(scope, receive, send)
                return

        received = 0
        response_started = False
        refused = False

        async def limited_receive() -> Message:
            nonlocal received, refused
            if refused:
                raise _RequestBodyTooLarge()
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_body_bytes:
                    refused = True
                    if not response_started:
                        await self._too_large(scope, receive, send)
                    raise _RequestBodyTooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if refused:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            # The 413 has already been sent; inner handlers may re-raise the
            # refusal wrapped (e.g. in an ExceptionGroup), so don't surface it.
            if not refused:
                raise

    async def _too_large(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = PlainTextResponse(
            "Request body too large",
            status_code=413,
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
async def openai_challenge(request: Request) -> PlainTextResponse:
    return PlainTextResponse(_OPENAI_CHALLENGE_TOKEN)


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
async def oauth_protected_resource_metadata(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "resource": _MCP_RESOURCE_URL,
            "authorization_servers": [_MCP_RESOURCE_URL],
            "scopes_supported": _SCOPES,
            "bearer_methods_supported": ["header"],
        }
    )


@mcp.custom_route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])
async def oauth_protected_resource_metadata_mcp(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "resource": f"{_MCP_RESOURCE_URL}/mcp",
            "authorization_servers": [_MCP_RESOURCE_URL],
            "scopes_supported": _SCOPES,
            "bearer_methods_supported": ["header"],
        }
    )


@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
async def oauth_authorization_server_metadata(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "issuer": _ISSUER,
            "authorization_endpoint": _AUTHORIZE_URL,
            "token_endpoint": _TOKEN_URL,
            "revocation_endpoint": _REVOKE_URL,
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": _SCOPES,
        }
    )
