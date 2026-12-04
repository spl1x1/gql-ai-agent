import asyncio
import tempfile
import unittest
from pathlib import Path

from context import AgentContext, create_execution_context
from toolsets.github_mcp import (
    DEFAULT_GITHUB_MCP_TOOLSETS,
    build_github_mcp_headers,
    create_github_mcp_toolset,
)
from toolsets.gql_toolset import _format_gql_response
from toolsets.repo_toolset import _resolve_within_workspace


class TestContextAndGitHubMCP(unittest.TestCase):
    def test_in_process_execution_context(self) -> None:
        class FakeResult:
            data = {"hello": "world"}
            errors = None

        class FakeSchema:
            async def execute(self, query: str, variable_values=None):
                self.last_query = query
                self.last_variables = variable_values
                return FakeResult()

        schema = FakeSchema()
        executor = create_execution_context(schema)
        result = asyncio.run(executor("{ hello }", {"x": 1}))

        self.assertEqual(result, {"data": {"hello": "world"}, "errors": None})
        self.assertEqual(schema.last_query, "{ hello }")
        self.assertEqual(schema.last_variables, {"x": 1})

    def test_github_mcp_headers_readonly(self) -> None:
        headers = build_github_mcp_headers("ghp_test_token")
        self.assertEqual(headers["Authorization"], "Bearer ghp_test_token")
        self.assertEqual(headers["X-MCP-Toolsets"], DEFAULT_GITHUB_MCP_TOOLSETS)
        self.assertEqual(headers["X-MCP-Readonly"], "true")

    def test_github_mcp_headers_write_mode(self) -> None:
        headers = build_github_mcp_headers(
            "ghp_test_token",
            toolsets="repos,pull_requests",
            readonly=False,
        )
        self.assertEqual(headers["X-MCP-Toolsets"], "repos,pull_requests")
        self.assertNotIn("X-MCP-Readonly", headers)

    def test_github_mcp_requires_token(self) -> None:
        with self.assertRaises(ValueError):
            create_github_mcp_toolset("")


class TestWorkspaceAndGQLToolsets(unittest.TestCase):
    def test_resolve_within_workspace_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "hello.txt").write_text("hi", encoding="utf-8")
            resolved = _resolve_within_workspace(root, "hello.txt")
            self.assertEqual(resolved, (root / "hello.txt").resolve())

            with self.assertRaises(ValueError):
                _resolve_within_workspace(root, "../outside.txt")

    def test_format_gql_response(self) -> None:
        ok = _format_gql_response({"data": {"personalDataPage": [{"id": "1"}]}}, "personalDataPage")
        self.assertIn('"id": "1"', ok)

        empty = _format_gql_response({"data": {"personalDataPage": []}}, "personalDataPage")
        self.assertIn("No records", empty)

        err = _format_gql_response({"errors": [{"message": "Unauthorized"}]})
        self.assertIn("GraphQL errors", err)

    def test_agent_context_defaults(self) -> None:
        ctx = AgentContext()
        self.assertEqual(ctx.subgraph_name, "gql_personalities")
        self.assertTrue(ctx.workspace_dir.is_absolute())


if __name__ == "__main__":
    unittest.main()
