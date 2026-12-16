import os
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from fastmcp import Context

# Sort direction shared across all list/search endpoints
SortOrder = Literal["asc", "desc"]

# Timezone the GoLinks backend uses for raw datetime strings
API_TIMEZONE = ZoneInfo("America/Los_Angeles")

GOLINKS_API_URL = os.environ.get("GOLINKS_API_URL", "https://api.golinks.io")
GOLINKS_EXTERNAL_REQUEST = (
    os.environ.get("GOLINKS_EXTERNAL_REQUEST", "").lower() == "true"
)

REQUEST_SOURCE = "mcp"


async def api_request(method: str, path: str, **kwargs) -> httpx.Response:
    """Send one request to the GoLinks API on a client private to this call.

    The server proxies many callers with different bearer tokens. A shared client
    would keep Set-Cookie values from one caller's response in its cookie jar and
    send them with the next caller's request, so each call gets its own client."""
    async with httpx.AsyncClient(base_url=GOLINKS_API_URL, timeout=30) as client:
        return await client.request(method, path, **kwargs)


def external_params(extra: dict | None = None, *, tool: str) -> dict:
    """Return query params, always tagging the MCP request source & the calling tool,
    and adding externalRequest=true when the flag is set."""
    params: dict = {"source": REQUEST_SOURCE, "mcp_tool": tool, **(extra or {})}
    if GOLINKS_EXTERNAL_REQUEST:
        params = {"externalRequest": "true", **params}
    return params


def raise_for_status(
    response: httpx.Response, api_label: str, *, not_found_message: str | None = None
) -> None:
    """Translate GoLinks API HTTP errors into typed Python exceptions.

    Treats 200 and 201 as success; everything else raises.
    """
    if response.status_code in (200, 201):
        return
    if response.status_code == 401:
        raise PermissionError("Invalid or expired access token.")
    if response.status_code == 403:
        raise PermissionError(
            f"Access denied: insufficient scope or permissions. {response.text[:200]}"
        )
    if response.status_code == 404:
        raise LookupError(not_found_message or f"Not found: {api_label}.")
    if response.status_code == 409:
        raise ValueError(f"Conflict: {response.text[:300]}")
    if response.status_code == 422:
        raise ValueError(f"Validation error: {response.text[:300]}")
    if response.status_code == 429:
        raise RuntimeError("GoLinks rate limit exceeded. Please try again later.")
    raise RuntimeError(
        f"GoLinks {api_label} API returned status {response.status_code}: "
        f"{response.text[:500]}"
    )


def golink_path(name: str, private: int | bool) -> str:
    """Return the resolvable path for a go link, e.g. 'go/foo' or 'go/my/foo'
    for private links, which only resolve under the 'go/my/' prefix."""
    return f"go/my/{name}" if private else f"go/{name}"


def format_timestamp(ts: int | None) -> str:
    """Format a Unix timestamp (seconds) as 'YYYY-MM-DD HH:MM UTC'."""
    if ts is None:
        return "Unknown"
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def parse_api_datetime(value: str | int | None) -> int | None:
    """Convert a GoLinks 'YYYY-MM-DD HH:MM:SS' datetime to a Unix timestamp.

    Some endpoints (e.g. /search.php) return raw DB datetimes with no zone.
    The backend runs in America/Los_Angeles, so they're interpreted as such.
    Integers are assumed to already be Unix timestamps and are passed through."""
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    local = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=API_TIMEZONE)
    return int(local.timestamp())


def iso_timestamp(ts: int | None) -> str | None:
    """Format a Unix timestamp (seconds) as ISO 8601 UTC, for structured output."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def get_authorization_header(ctx: Context) -> str:
    """Return the incoming request Authorization header for forwarding to GoLinks APIs."""
    if ctx.request_context is None or ctx.request_context.request is None:
        raise PermissionError("Missing request context.")

    authorization = ctx.request_context.request.headers.get("authorization")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise PermissionError("Missing bearer token.")

    return authorization
