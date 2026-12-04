from __future__ import annotations

from typing import Any

__all__ = [
    "create_browser_toolset",
    "create_gql_toolset",
    "create_github_mcp_toolset",
    "create_repo_toolset",
]


def __getattr__(name: str) -> Any:
    if name == "create_browser_toolset":
        from .browser_toolset import create_browser_toolset

        return create_browser_toolset
    if name == "create_gql_toolset":
        from .gql_toolset import create_gql_toolset

        return create_gql_toolset
    if name == "create_github_mcp_toolset":
        from .github_mcp import create_github_mcp_toolset

        return create_github_mcp_toolset
    if name == "create_repo_toolset":
        from .repo_toolset import create_repo_toolset

        return create_repo_toolset
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
