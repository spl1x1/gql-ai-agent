import asyncio
import tempfile
import unittest
from pathlib import Path

from context import AgentContext, create_execution_context
from toolsets.browser_toolset import (
    _parse_actions,
    _truncate_text,
    _validate_url,
    _validate_wait_until,
)
from toolsets.github_mcp import (
    DEFAULT_GITHUB_MCP_TOOLSETS,
    build_github_mcp_headers,
    create_github_mcp_toolset,
)
from toolsets.gql_toolset import _format_gql_response
from toolsets.repo_toolset import (
    _resolve_within_workspace,
    delete_file_in_workspace,
    edit_file_in_workspace,
    write_file_in_workspace,
)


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

    def test_write_edit_and_delete_workspace_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            created_msg = write_file_in_workspace(root, "nested/sample.txt", "alpha\nbeta\nalpha\n")
            self.assertIn("Created", created_msg)
            self.assertEqual((root / "nested/sample.txt").read_text(encoding="utf-8"), "alpha\nbeta\nalpha\n")

            # Duplicate match fails unless replace_all=True
            with self.assertRaises(ValueError):
                edit_file_in_workspace(root, "nested/sample.txt", "alpha", "gamma")

            edited_one = edit_file_in_workspace(root, "nested/sample.txt", "beta", "BETA")
            self.assertIn("replaced 1 occurrence(s)", edited_one)

            edited_all = edit_file_in_workspace(
                root,
                "nested/sample.txt",
                "alpha",
                "ALPHA",
                replace_all=True,
            )
            self.assertIn("replaced 2 occurrence(s)", edited_all)
            self.assertEqual(
                (root / "nested/sample.txt").read_text(encoding="utf-8"),
                "ALPHA\nBETA\nALPHA\n",
            )

            deleted_msg = delete_file_in_workspace(root, "nested/sample.txt")
            self.assertIn("Deleted", deleted_msg)
            self.assertFalse((root / "nested/sample.txt").exists())

    def test_write_blocks_git_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                write_file_in_workspace(root, ".git/config", "bad")
            with self.assertRaises(ValueError):
                write_file_in_workspace(root, "../escape.txt", "bad")
            with self.assertRaises(ValueError):
                write_file_in_workspace(root, ".", "bad")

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


class TestBrowserToolsetHelpers(unittest.TestCase):
    def test_validate_url(self) -> None:
        self.assertEqual(_validate_url("https://example.com/test"), "https://example.com/test")
        self.assertEqual(_validate_url(" http://localhost:33008/gql "), "http://localhost:33008/gql")
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "not-a-url", "ftp://example.com"):
            with self.assertRaises(ValueError):
                _validate_url(bad)

    def test_validate_wait_until(self) -> None:
        self.assertEqual(_validate_wait_until("networkidle"), "networkidle")
        with self.assertRaises(ValueError):
            _validate_wait_until("invalid")

    def test_parse_actions(self) -> None:
        parsed = _parse_actions('[{"action": "click", "selector": "button"}]')
        self.assertEqual(parsed, [{"action": "click", "selector": "button"}])
        with self.assertRaises(ValueError):
            _parse_actions('{"action": "click"}')
        with self.assertRaises(ValueError):
            _parse_actions("not-json")

    def test_truncate_text(self) -> None:
        self.assertEqual(_truncate_text("short", 10), "short")
        truncated = _truncate_text("abcdefghij", 4)
        self.assertTrue(truncated.startswith("abcd"))
        self.assertIn("truncated 6 chars", truncated)


if __name__ == "__main__":
    unittest.main()
