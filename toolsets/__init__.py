from __future__ import annotations

from typing import Any

__all__ = [
    "GQLTokenManager",
    "SQLiteMemoryStore",
    "create_browser_toolset",
    "create_docker_toolset",
    "create_git_toolset",
    "create_gql_toolset",
    "create_github_mcp_toolset",
    "create_memory_toolset",
    "create_repo_indexer_toolset",
    "create_repo_toolset",
    "create_shell_toolset",
    "create_task_toolset",
]


def __getattr__(name: str) -> Any:
    if name == "GQLTokenManager":
        from .gql_auth import GQLTokenManager

        return GQLTokenManager
    if name == "SQLiteMemoryStore":
        from .memory_toolset import SQLiteMemoryStore

        return SQLiteMemoryStore
    if name == "create_browser_toolset":
        from .browser_toolset import create_browser_toolset

        return create_browser_toolset
    if name == "create_docker_toolset":
        from .docker_toolset import create_docker_toolset

        return create_docker_toolset
    if name == "create_gql_toolset":
        from .gql_toolset import create_gql_toolset

        return create_gql_toolset
    if name == "create_github_mcp_toolset":
        from .github_mcp import create_github_mcp_toolset

        return create_github_mcp_toolset
    if name == "create_memory_toolset":
        from .memory_toolset import create_memory_toolset

        return create_memory_toolset
    if name == "create_repo_indexer_toolset":
        from .repo_indexer_toolset import create_repo_indexer_toolset

        return create_repo_indexer_toolset
    if name == "create_repo_toolset":
        from .repo_toolset import create_repo_toolset

        return create_repo_toolset
    if name == "create_git_toolset":
        from .git_toolset import create_git_toolset

        return create_git_toolset
    if name == "create_shell_toolset":
        from .shell_toolset import create_shell_toolset

        return create_shell_toolset
    if name == "create_task_toolset":
        from .task_toolset import create_task_toolset

        return create_task_toolset
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
