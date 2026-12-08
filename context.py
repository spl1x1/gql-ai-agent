from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from toolsets.gql_auth import (
    GQLTokenManager,
    is_auth_error_response,
    is_safe_cookie_token,
    strip_bearer_prefix,
)

if TYPE_CHECKING:
    from toolsets.memory_toolset import SQLiteMemoryStore

DEFAULT_SUBGRAPH_NAME = "gql_evolution"
_GENERIC_DIR_NAMES = {"", ".", "/", "workspace", "app", "src"}
_GITHUB_REPO_RE = re.compile(
    r"^(?:https?://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)

GraphQLExecutor = Callable[
    [str, dict[str, Any] | None],
    Awaitable[dict[str, Any]],
]

HTTPPostFn = Callable[
    [str, dict[str, Any], dict[str, str], float],
    Awaitable[tuple[int, dict[str, Any]]],
]


def is_running_in_docker() -> bool:
    """Return True when executing inside a Docker container."""
    return Path("/.dockerenv").exists()


def parse_github_repo_slug(repo_url: str | None) -> str | None:
    """Extract 'owner/repo' from a GitHub HTTPS or SSH repository URL."""
    if not repo_url:
        return None
    match = _GITHUB_REPO_RE.match(repo_url.strip())
    return match.group(1) if match else None


def detect_subgraph_name(
    workspace_dir: Path,
    configured_name: str | None = None,
) -> str:
    """Resolve the target subgraph name from explicit config, pyproject.toml, or workspace folder."""
    if configured_name and configured_name.strip():
        return configured_name.strip()

    pyproject_path = workspace_dir / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project_name = (
                (data.get("project") or {}).get("name")
                or ((data.get("tool") or {}).get("poetry") or {}).get("name")
            )
            if isinstance(project_name, str) and project_name.strip():
                return project_name.strip()
        except Exception:
            pass

    dir_name = workspace_dir.resolve().name.strip()
    if dir_name.lower() not in _GENERIC_DIR_NAMES:
        return dir_name

    return DEFAULT_SUBGRAPH_NAME


def create_execution_context(schema: Any) -> GraphQLExecutor:
    """In-process executor wrapping a Strawberry schema for tests without a live server."""

    async def execute_gql(
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = await schema.execute(query, variable_values=variables)
        return {"data": result.data, "errors": result.errors}

    return execute_gql


async def _default_http_post(
    endpoint_url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, dict[str, Any]]:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(endpoint_url, json=payload, headers=headers) as response:
            try:
                body = await response.json()
            except Exception:
                text = await response.text()
                return response.status, {
                    "data": None,
                    "errors": [{"message": f"HTTP {response.status}: {text[:500]}"}],
                }
            if not isinstance(body, dict):
                return response.status, {
                    "data": None,
                    "errors": [{"message": f"HTTP {response.status}: Unexpected JSON response"}],
                }
            if response.status >= 400 and "errors" not in body:
                return response.status, {
                    "data": body.get("data"),
                    "errors": [{"message": f"HTTP {response.status}", "body": body}],
                }
            return response.status, body


def _build_gql_headers(token: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        cleaned = strip_bearer_prefix(token)
        if cleaned:
            headers["Authorization"] = f"Bearer {cleaned}"
            if is_safe_cookie_token(cleaned):
                headers["Cookie"] = f"authorization={cleaned}"
    return headers


def create_http_execution_context(
    endpoint_url: str,
    authorization_token: str | None = None,
    timeout_seconds: float = 30.0,
    token_manager: GQLTokenManager | None = None,
    post_fn: HTTPPostFn | None = None,
) -> GraphQLExecutor:
    """HTTP executor sending GraphQL operations via POST with optional lazy auto-auth & refresh."""
    sender = post_fn or _default_http_post

    async def execute_gql(
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        auth_warning: str | None = None
        token: str | None = authorization_token
        if token_manager is not None:
            try:
                token = await token_manager.get_token()
            except Exception as exc:
                # Allow unprotected GraphQL endpoints to still succeed; surface error if 401/403 occurs.
                auth_warning = str(exc)
                token = None

        status, body = await sender(
            endpoint_url,
            payload,
            _build_gql_headers(token),
            timeout_seconds,
        )

        if is_auth_error_response(status, body) and token_manager is not None and token_manager.can_refresh:
            try:
                refreshed = await token_manager.get_token(force_refresh=True)
            except Exception as exc:
                refresh_err = str(exc)
                errors = list(body.get("errors") or []) if isinstance(body, dict) else []
                errors.append({"message": f"GQL auto-auth failed: {refresh_err}"})
                return {"data": body.get("data") if isinstance(body, dict) else None, "errors": errors}

            if refreshed:
                _, body = await sender(
                    endpoint_url,
                    payload,
                    _build_gql_headers(refreshed),
                    timeout_seconds,
                )
                return body

        if is_auth_error_response(status, body) and auth_warning:
            errors = list(body.get("errors") or []) if isinstance(body, dict) else []
            errors.append({"message": f"GQL auto-auth failed: {auth_warning}"})
            return {"data": body.get("data") if isinstance(body, dict) else None, "errors": errors}

        return body

    return execute_gql


@dataclass
class AgentContext:
    """Runtime dependencies shared across all agent toolsets."""

    subgraph_name: str = DEFAULT_SUBGRAPH_NAME
    executor: GraphQLExecutor | None = None
    workspace_dir: Path = field(default_factory=lambda: Path.cwd().resolve())
    user_id: str | None = None
    authorization_token: str | None = None
    token_manager: GQLTokenManager | None = None
    github_token: str | None = None
    project_repo_url: str | None = None
    docker_compose_project: str | None = None
    memory_store: SQLiteMemoryStore | None = None
