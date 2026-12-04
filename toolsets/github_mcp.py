from __future__ import annotations

from typing import Any

DEFAULT_GITHUB_MCP_URL = "https://api.githubcopilot.com/mcp/"
DEFAULT_GITHUB_MCP_TOOLSETS = "repos,issues,pull_requests"


def build_github_mcp_headers(
    github_token: str,
    toolsets: str = DEFAULT_GITHUB_MCP_TOOLSETS,
    readonly: bool = True,
) -> dict[str, str]:
    """Build HTTP headers for GitHub's hosted remote MCP server."""
    headers: dict[str, str] = {
        "Authorization": f"Bearer {github_token}",
    }
    if toolsets:
        headers["X-MCP-Toolsets"] = toolsets
    if readonly:
        headers["X-MCP-Readonly"] = "true"
    return headers


def create_github_mcp_toolset(
    github_token: str,
    url: str = DEFAULT_GITHUB_MCP_URL,
    toolsets: str = DEFAULT_GITHUB_MCP_TOOLSETS,
    readonly: bool = True,
) -> Any:
    """
    Create a PydanticAI MCP toolset connected to GitHub's remote MCP server.

    Supports both PydanticAI v2 (MCPToolset) and v1 (MCPServerStreamableHTTP).
    """
    if not github_token:
        raise ValueError("GITHUB_TOKEN is required to initialize GitHub MCP toolset.")

    headers = build_github_mcp_headers(
        github_token=github_token,
        toolsets=toolsets,
        readonly=readonly,
    )

    try:
        from pydantic_ai.mcp import MCPToolset

        return MCPToolset(url, headers=headers)
    except ImportError:
        from pydantic_ai.mcp import MCPServerStreamableHTTP

        return MCPServerStreamableHTTP(url=url, headers=headers)
