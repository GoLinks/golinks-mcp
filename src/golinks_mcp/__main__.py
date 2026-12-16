import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from starlette.middleware import Middleware

from golinks_mcp.server import RequireBearerOnMCP, mcp


def main() -> None:
    host = os.environ.get("MCP_HOST", "0.0.0.0")
    port = int(os.environ.get("MCP_PORT", "8000"))
    resource_metadata_url = os.environ.get(
        "MCP_RESOURCE_METADATA_URL",
        "https://mcp.golinks.io/.well-known/oauth-protected-resource/mcp",
    )

    asyncio.run(
        mcp.run_http_async(
            transport="streamable-http",
            host=host,
            port=port,
            path="/mcp",
            # Stateful mode keeps every session (and its server task) in memory
            # with no idle expiry, so unauthenticated clients can exhaust memory.
            # Tools only need the per-request Authorization header.
            stateless_http=True,
            middleware=[
                Middleware(
                    RequireBearerOnMCP,
                    resource_metadata_url=resource_metadata_url,
                )
            ],
            show_banner=False,
        )
    )


if __name__ == "__main__":
    main()
