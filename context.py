from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

GraphQLExecutor = Callable[
    [str, dict[str, Any] | None],
    Awaitable[dict[str, Any]],
]


def create_execution_context(schema: Any) -> GraphQLExecutor:
    """In-process executor wrapping a Strawberry schema for tests without a live server."""

    async def execute_gql(
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = await schema.execute(query, variable_values=variables)
        return {"data": result.data, "errors": result.errors}

    return execute_gql


def create_http_execution_context(
    endpoint_url: str,
    authorization_token: str | None = None,
    timeout_seconds: float = 30.0,
) -> GraphQLExecutor:
    """HTTP executor sending GraphQL operations via POST."""

    async def execute_gql(
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        import aiohttp

        headers = {"Content-Type": "application/json"}
        if authorization_token:
            headers["Authorization"] = f"Bearer {authorization_token}"

        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(endpoint_url, json=payload, headers=headers) as response:
                try:
                    body = await response.json()
                except Exception:
                    text = await response.text()
                    return {
                        "data": None,
                        "errors": [{"message": f"HTTP {response.status}: {text[:500]}"}],
                    }
                if response.status >= 400 and "errors" not in body:
                    return {
                        "data": body.get("data"),
                        "errors": [{"message": f"HTTP {response.status}", "body": body}],
                    }
                return body

    return execute_gql


@dataclass
class AgentContext:
    """Runtime dependencies shared across all agent toolsets."""

    subgraph_name: str = "gql_personalities"
    executor: GraphQLExecutor | None = None
    workspace_dir: Path = field(default_factory=lambda: Path.cwd().resolve())
    user_id: str | None = None
    authorization_token: str | None = None
