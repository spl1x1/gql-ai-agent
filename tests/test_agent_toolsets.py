import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from context import (
    DEFAULT_SUBGRAPH_NAME,
    AgentContext,
    create_execution_context,
    detect_subgraph_name,
    parse_github_repo_slug,
)
from toolsets.browser_toolset import (
    _parse_actions,
    _truncate_text,
    _validate_url,
    _validate_wait_until,
)
from toolsets.docker_toolset import (
    _is_protected_container,
    _parse_docker_labels,
    _resolve_compose_file,
    _truncate_tail,
    _validate_docker_identifier,
    run_docker_compose_ps,
    run_docker_compose_rebuild,
    run_docker_compose_restart,
    run_docker_container_logs,
    run_docker_list_containers,
    run_docker_restart_container,
    run_docker_start_container,
    run_docker_stop_container,
)
from toolsets.github_mcp import (
    DEFAULT_GITHUB_MCP_TOOLSETS,
    build_github_mcp_headers,
    create_github_mcp_toolset,
)
from toolsets.gql_toolset import (
    _format_gql_response,
    _format_type_ref,
    _group_gql_evolution_entities,
    _select_scalar_fields,
    _unwrap_named_type,
    _validate_gql_name,
    run_describe_graphql_type,
    run_execute_graphql_query,
    run_get_entity_by_id,
    run_get_subgraph_sdl,
    run_list_graphql_operations,
    run_query_entity_page,
)
from toolsets.memory_toolset import (
    SQLiteMemoryStore,
    detect_secret_in_text,
    run_memory_forget,
    run_memory_list,
    run_memory_recall,
    run_memory_remember,
)
from toolsets.repo_toolset import (
    _resolve_within_workspace,
    delete_file_in_workspace,
    edit_file_in_workspace,
    write_file_in_workspace,
)
from toolsets.shell_toolset import run_shell_command
from toolsets.task_toolset import (
    AgentPlan,
    TaskStep,
    _load_plan,
    _save_plan,
)


def _build_fake_gql_evolution_executor():
    """Simulates any hrbolek/gql_evolution subgraph (e.g. gql_events) for end-to-end tool tests."""
    recorded_calls: list[tuple[str, dict[str, Any] | None]] = []

    schema_response = {
        "data": {
            "__schema": {
                "queryType": {
                    "name": "Query",
                    "fields": [
                        {
                            "name": "_service",
                            "description": "Apollo Federation service",
                            "args": [],
                            "type": {"kind": "NON_NULL", "name": None, "ofType": {"kind": "OBJECT", "name": "_Service", "ofType": None}},
                        },
                        {
                            "name": "eventPage",
                            "description": "Returns paginated events",
                            "args": [
                                {"name": "skip", "description": None, "defaultValue": "0", "type": {"kind": "SCALAR", "name": "Int", "ofType": None}},
                                {"name": "limit", "description": None, "defaultValue": "10", "type": {"kind": "SCALAR", "name": "Int", "ofType": None}},
                                {"name": "where", "description": None, "defaultValue": None, "type": {"kind": "INPUT_OBJECT", "name": "EventInputFilter", "ofType": None}},
                                {"name": "orderby", "description": None, "defaultValue": None, "type": {"kind": "SCALAR", "name": "String", "ofType": None}},
                            ],
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "LIST",
                                    "name": None,
                                    "ofType": {
                                        "kind": "NON_NULL",
                                        "name": None,
                                        "ofType": {"kind": "OBJECT", "name": "EventGQLModel", "ofType": None},
                                    },
                                },
                            },
                        },
                        {
                            "name": "eventById",
                            "description": "Returns single event by UUID",
                            "args": [
                                {
                                    "name": "id",
                                    "description": None,
                                    "defaultValue": None,
                                    "type": {"kind": "NON_NULL", "name": None, "ofType": {"kind": "SCALAR", "name": "UUID", "ofType": None}},
                                }
                            ],
                            "type": {"kind": "OBJECT", "name": "EventGQLModel", "ofType": None},
                        },
                        {
                            "name": "simplePage",
                            "description": "Page without where/orderby",
                            "args": [
                                {"name": "limit", "description": None, "defaultValue": "10", "type": {"kind": "SCALAR", "name": "Int", "ofType": None}},
                            ],
                            "type": {"kind": "LIST", "name": None, "ofType": {"kind": "OBJECT", "name": "EventGQLModel", "ofType": None}},
                        },
                    ],
                },
                "mutationType": {
                    "name": "Mutation",
                    "fields": [
                        {
                            "name": "eventInsert",
                            "description": "Inserts a new event",
                            "args": [
                                {
                                    "name": "event",
                                    "description": None,
                                    "defaultValue": None,
                                    "type": {"kind": "NON_NULL", "name": None, "ofType": {"kind": "INPUT_OBJECT", "name": "EventInsertGQLModel", "ofType": None}},
                                }
                            ],
                            "type": {"kind": "UNION", "name": "EventInsertResult", "ofType": None},
                        },
                        {
                            "name": "eventUpdate",
                            "description": "Updates an event",
                            "args": [],
                            "type": {"kind": "UNION", "name": "EventUpdateResult", "ofType": None},
                        },
                        {
                            "name": "eventDelete",
                            "description": "Deletes an event",
                            "args": [],
                            "type": {"kind": "UNION", "name": "EventDeleteResult", "ofType": None},
                        },
                    ],
                },
            }
        }
    }

    types_map: dict[str, dict[str, Any]] = {
        "EventGQLModel": {
            "kind": "OBJECT",
            "name": "EventGQLModel",
            "description": "Event entity",
            "interfaces": [{"name": "BaseGQLModel"}],
            "fields": [
                {"name": "id", "description": None, "args": [], "type": {"kind": "NON_NULL", "name": None, "ofType": {"kind": "SCALAR", "name": "UUID", "ofType": None}}},
                {"name": "name", "description": None, "args": [], "type": {"kind": "SCALAR", "name": "String", "ofType": None}},
                {"name": "lastchange", "description": None, "args": [], "type": {"kind": "SCALAR", "name": "DateTime", "ofType": None}},
                {"name": "status", "description": None, "args": [], "type": {"kind": "ENUM", "name": "EventStatus", "ofType": None}},
                # Relation object should be skipped by auto-scalar selection
                {"name": "masterEvent", "description": None, "args": [], "type": {"kind": "OBJECT", "name": "EventGQLModel", "ofType": None}},
                # Field with required arg should be skipped by auto-scalar selection
                {
                    "name": "formattedName",
                    "description": None,
                    "args": [{"name": "locale", "defaultValue": None, "type": {"kind": "NON_NULL", "name": None, "ofType": {"kind": "SCALAR", "name": "String", "ofType": None}}}],
                    "type": {"kind": "SCALAR", "name": "String", "ofType": None},
                },
            ],
            "inputFields": None,
            "possibleTypes": None,
            "enumValues": None,
        },
        "EventInsertResult": {
            "kind": "UNION",
            "name": "EventInsertResult",
            "description": "Insert result union",
            "interfaces": None,
            "fields": None,
            "inputFields": None,
            "possibleTypes": [
                {"kind": "OBJECT", "name": "EventGQLModel"},
                {"kind": "OBJECT", "name": "EventGQLModelInsertError"},
            ],
            "enumValues": None,
        },
    }

    async def fake_executor(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        recorded_calls.append((query, variables))
        if "IntrospectRootOperations" in query:
            return schema_response
        if "DescribeGraphQLType" in query:
            type_name = (variables or {}).get("name", "")
            return {"data": {"__type": types_map.get(type_name)}}
        if "_service { sdl }" in query:
            return {"data": {"_service": {"sdl": "type EventGQLModel { id: UUID! name: String }"}}}
        if "DynamicPage" in query:
            return {"data": {"eventPage": [{"id": "evt-1", "name": "Kickoff", "lastchange": "2026-01-01T00:00:00"}]}}
        if "DynamicById" in query:
            return {"data": {"eventById": {"id": (variables or {}).get("id"), "name": "Kickoff"}}}
        return {"data": {"custom": "ok", "vars": variables}}

    return fake_executor, recorded_calls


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

    def test_detect_subgraph_name_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "gql_events_repo"
            root.mkdir()
            self.assertEqual(detect_subgraph_name(root, "explicit_name"), "explicit_name")
            self.assertEqual(detect_subgraph_name(root, ""), "gql_events_repo")

            (root / "pyproject.toml").write_text('[project]\nname = "gql_events"\n', encoding="utf-8")
            self.assertEqual(detect_subgraph_name(root, None), "gql_events")

            generic_dir = Path(tmp) / "workspace"
            generic_dir.mkdir()
            self.assertEqual(detect_subgraph_name(generic_dir, None), DEFAULT_SUBGRAPH_NAME)

    def test_parse_github_repo_slug(self) -> None:
        self.assertEqual(
            parse_github_repo_slug("https://github.com/example-org/gql_example.git"),
            "example-org/gql_example",
        )
        self.assertEqual(
            parse_github_repo_slug("https://github.com/example-org/gql_example/"),
            "example-org/gql_example",
        )
        self.assertEqual(
            parse_github_repo_slug("git@github.com:example-org/gql_example.git"),
            "example-org/gql_example",
        )
        self.assertIsNone(parse_github_repo_slug("https://gitlab.com/org/repo.git"))
        self.assertIsNone(parse_github_repo_slug(None))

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
        ok = _format_gql_response({"data": {"eventPage": [{"id": "1"}]}}, "eventPage")
        self.assertIn('"id": "1"', ok)

        empty = _format_gql_response({"data": {"eventPage": []}}, "eventPage")
        self.assertIn("No records", empty)

        err = _format_gql_response({"errors": [{"message": "Unauthorized"}]})
        self.assertIn("GraphQL errors", err)

    def test_agent_context_defaults(self) -> None:
        ctx = AgentContext()
        self.assertEqual(ctx.subgraph_name, DEFAULT_SUBGRAPH_NAME)
        self.assertTrue(ctx.workspace_dir.is_absolute())
        self.assertIsNone(ctx.project_repo_url)
        self.assertIsNone(ctx.docker_compose_project)
        self.assertIsNone(ctx.memory_store)


class TestGenericGQLToolsetHelpersAndFlows(unittest.TestCase):
    def test_validate_gql_name(self) -> None:
        self.assertEqual(_validate_gql_name(" eventPage "), "eventPage")
        self.assertEqual(_validate_gql_name("EventGQLModel_v2"), "EventGQLModel_v2")
        for bad in ("eventPage { id }", "123invalid", "", "a-b", "event;drop"):
            with self.assertRaises(ValueError):
                _validate_gql_name(bad)

    def test_format_and_unwrap_type_ref(self) -> None:
        nested = {
            "kind": "NON_NULL",
            "name": None,
            "ofType": {
                "kind": "LIST",
                "name": None,
                "ofType": {
                    "kind": "NON_NULL",
                    "name": None,
                    "ofType": {"kind": "OBJECT", "name": "EventGQLModel", "ofType": None},
                },
            },
        }
        self.assertEqual(_format_type_ref(nested), "[EventGQLModel!]!")
        self.assertEqual(_unwrap_named_type(nested), ("OBJECT", "EventGQLModel"))

    def test_group_gql_evolution_entities(self) -> None:
        grouped = _group_gql_evolution_entities(
            [{"name": "_service"}, {"name": "eventPage"}, {"name": "eventById"}, {"name": "groupPage"}],
            [{"name": "eventInsert"}, {"name": "eventUpdate"}, {"name": "eventDelete"}, {"name": "groupInsert"}],
        )
        self.assertEqual(
            grouped,
            {
                "event": {
                    "page": "eventPage",
                    "by_id": "eventById",
                    "insert": "eventInsert",
                    "update": "eventUpdate",
                    "delete": "eventDelete",
                },
                "group": {
                    "page": "groupPage",
                    "insert": "groupInsert",
                },
            },
        )

    def test_select_scalar_fields(self) -> None:
        type_info = {
            "fields": [
                {"name": "id", "args": [], "type": {"kind": "NON_NULL", "ofType": {"kind": "SCALAR", "name": "UUID"}}},
                {"name": "status", "args": [], "type": {"kind": "ENUM", "name": "Status"}},
                {"name": "owner", "args": [], "type": {"kind": "OBJECT", "name": "UserGQLModel"}},
                {
                    "name": "needsArg",
                    "args": [{"name": "x", "defaultValue": None, "type": {"kind": "NON_NULL", "ofType": {"kind": "SCALAR", "name": "Int"}}}],
                    "type": {"kind": "SCALAR", "name": "String"},
                },
            ]
        }
        self.assertEqual(_select_scalar_fields(type_info), ["id", "status"])

    def test_list_operations_and_sdl_and_describe_type(self) -> None:
        executor, _ = _build_fake_gql_evolution_executor()
        deps = AgentContext(subgraph_name="gql_events", executor=executor)

        ops_raw = asyncio.run(run_list_graphql_operations(deps))
        ops = json.loads(ops_raw)
        self.assertEqual(ops["subgraph"], "gql_events")
        self.assertIn("event", ops["entities_detected"])
        self.assertEqual(ops["entities_detected"]["event"]["page"], "eventPage")
        self.assertEqual(ops["entities_detected"]["event"]["insert"], "eventInsert")
        self.assertFalse(any(q["name"] == "_service" for q in ops["queries"]))

        filtered = json.loads(asyncio.run(run_list_graphql_operations(deps, filter_text="simple")))
        self.assertEqual([q["name"] for q in filtered["queries"]], ["simplePage"])

        sdl = asyncio.run(run_get_subgraph_sdl(deps, max_chars=20))
        self.assertIn("truncated", sdl)

        union_info = json.loads(asyncio.run(run_describe_graphql_type(deps, "EventInsertResult")))
        self.assertEqual(union_info["kind"], "UNION")
        self.assertEqual(union_info["possibleTypes"], ["EventGQLModel", "EventGQLModelInsertError"])

    def test_dynamic_page_and_by_id_and_execute_query(self) -> None:
        executor, calls = _build_fake_gql_evolution_executor()
        deps = AgentContext(subgraph_name="gql_events", executor=executor)

        page_out = asyncio.run(
            run_query_entity_page(
                deps,
                page_field="eventPage",
                limit=5,
                skip=10,
                where_json='{"name": {"_ilike": "%kick%"}}',
                orderby="name",
            )
        )
        self.assertIn("Kickoff", page_out)
        page_query, page_vars = calls[-1]
        self.assertIn("$where: EventInputFilter", page_query)
        self.assertIn("$orderby: String", page_query)
        self.assertIn("id", page_query)
        self.assertIn("status", page_query)
        self.assertNotIn("masterEvent", page_query)
        self.assertNotIn("formattedName", page_query)
        self.assertEqual(page_vars, {"skip": 10, "limit": 5, "where": {"name": {"_ilike": "%kick%"}}, "orderby": "name"})

        unsupported_where = asyncio.run(
            run_query_entity_page(deps, page_field="simplePage", where_json='{"id": {"_eq": "1"}}')
        )
        self.assertIn("does not support a 'where'", unsupported_where)

        by_id_out = asyncio.run(run_get_entity_by_id(deps, by_id_field="eventById", id="evt-42"))
        self.assertIn("evt-42", by_id_out)
        by_id_query, by_id_vars = calls[-1]
        self.assertIn("query DynamicById($id: UUID!)", by_id_query)
        self.assertEqual(by_id_vars, {"id": "evt-42"})

        custom_out = asyncio.run(run_execute_graphql_query(deps, "{ custom }", '{"flag": true}'))
        self.assertIn('"flag": true', custom_out)

        bad_vars = asyncio.run(run_execute_graphql_query(deps, "{ custom }", "[]"))
        self.assertIn("expected a JSON object", bad_vars)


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


class TestSQLiteMemoryToolset(unittest.TestCase):
    def test_secret_detection_blocks_credentials(self) -> None:
        self.assertIsNone(detect_secret_in_text("Entity EventGQLModel uses UUID primary keys."))
        self.assertIsNotNone(
            detect_secret_in_text("token eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123456")
        )
        self.assertIsNotNone(detect_secret_in_text("AI_API_KEY=sk-1234567890abcdef1234567890"))
        self.assertIsNotNone(detect_secret_in_text("ghp_1234567890abcdefghij1234567890"))
        self.assertIsNotNone(detect_secret_in_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz1234"))

    def test_sqlite_memory_persistence_upsert_recall_and_scope_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "memory.db"
            store = SQLiteMemoryStore(db_path)
            try:
                created = store.remember(
                    "EventUpdate vyžaduje aktuální lastchange před mutací.",
                    subgraph_name="gql_events",
                    category="graphql",
                    key="events.optimistic_lock",
                    tags=["Mutation", "lastchange", "mutation"],
                    pinned=True,
                )
                self.assertEqual(created["action"], "created")
                self.assertEqual(created["memory"]["scope"], "subgraph:gql_events")
                self.assertEqual(created["memory"]["tags"], ["mutation", "lastchange"])
                self.assertTrue(created["memory"]["pinned"])

                # Upsert with the same key in the same subgraph updates in place
                updated = store.remember(
                    "EventUpdate i EventDelete vyžadují aktuální lastchange.",
                    subgraph_name="gql_events",
                    category="graphql",
                    key="events.optimistic_lock",
                    tags=["lastchange"],
                    pinned=True,
                )
                self.assertEqual(updated["action"], "updated")
                self.assertEqual(updated["memory"]["id"], created["memory"]["id"])

                # Global preference + another subgraph memory
                store.remember(
                    "Tým preferuje stručné odpovědi v češtině.",
                    subgraph_name="gql_events",
                    scope="global",
                    category="preference",
                    key="team.language",
                    pinned=True,
                )
                store.remember(
                    "Subgraf gql_groups používá vlastní groupPage resolver.",
                    subgraph_name="gql_groups",
                    category="graphql",
                    key="groups.page",
                )
            finally:
                store.close()

            # Re-open from disk to verify persistence across restarts
            reopened = SQLiteMemoryStore(db_path)
            try:
                # Scope isolation: gql_events sees its own + global, NOT gql_groups
                events_list = reopened.list_memories(subgraph_name="gql_events", scope="all")
                keys = {item["key"] for item in events_list}
                self.assertEqual(keys, {"events.optimistic_lock", "team.language"})

                # FTS5 recall with punctuation/special chars
                recalled = reopened.recall(
                    "EventDelete: lastchange!",
                    subgraph_name="gql_events",
                    scope="all",
                )
                self.assertEqual(len(recalled), 1)
                self.assertEqual(recalled[0]["key"], "events.optimistic_lock")

                # Prompt summary contains pinned facts and respects max_chars
                summary = reopened.render_prompt_summary("gql_events", max_chars=2000)
                self.assertIn("events.optimistic_lock", summary)
                self.assertIn("team.language", summary)
                self.assertNotIn("groups.page", summary)

                short_summary = reopened.render_prompt_summary("gql_events", max_chars=260)
                self.assertLessEqual(len(short_summary), 265)

                # Forget by key
                deleted = reopened.forget("events.optimistic_lock", subgraph_name="gql_events")
                self.assertTrue(deleted["deleted"])
                missing = reopened.forget("events.optimistic_lock", subgraph_name="gql_events")
                self.assertFalse(missing["deleted"])
            finally:
                reopened.close()

    def test_memory_async_runners_and_disabled_store(self) -> None:
        disabled_deps = AgentContext(subgraph_name="gql_events", memory_store=None)
        self.assertIn("not enabled", asyncio.run(run_memory_list(disabled_deps)))

        store = SQLiteMemoryStore(":memory:")
        try:
            deps = AgentContext(subgraph_name="gql_events", memory_store=store)
            # Empty summary returns empty string (no prompt overhead)
            self.assertEqual(store.render_prompt_summary("gql_events"), "")

            saved = json.loads(
                asyncio.run(
                    run_memory_remember(
                        deps,
                        content="Testy spouštíme přes pytest tests/ -v.",
                        category="convention",
                        key="tests.command",
                        tags=["pytest"],
                        pinned=True,
                    )
                )
            )
            self.assertEqual(saved["action"], "created")
            mem_id = str(saved["memory"]["id"])

            # Secret guard returns clean error message via runner
            err_msg = asyncio.run(
                run_memory_remember(deps, content="Klíč je sk-1234567890abcdef1234567890")
            )
            self.assertIn("Refusing to store sensitive credential", err_msg)

            recalled = json.loads(asyncio.run(run_memory_recall(deps, query="pytest")))
            self.assertEqual(len(recalled), 1)
            self.assertEqual(recalled[0]["key"], "tests.command")

            listed = json.loads(asyncio.run(run_memory_list(deps, pinned_only=True)))
            self.assertEqual(len(listed), 1)

            forgotten = json.loads(asyncio.run(run_memory_forget(deps, identifier=mem_id)))
            self.assertTrue(forgotten["deleted"])
            self.assertIn("No memories stored", asyncio.run(run_memory_list(deps)))
        finally:
            store.close()


class TestShellToolset(unittest.IsolatedAsyncioTestCase):
    async def test_run_simple_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            result = await run_shell_command(workspace, "echo hello")
            self.assertIn("hello", result)
            self.assertIn("[exit 0 |", result)

    async def test_run_command_with_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            result = await run_shell_command(workspace, "exit 1")
            self.assertIn("[exit 1 |", result)

    async def test_run_command_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            result = await run_shell_command(workspace, "sleep 10", timeout_seconds=1)
            self.assertIn("timed out", result.lower())

    async def test_run_command_cwd_escape_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            result = await run_shell_command(workspace, "echo x", cwd_subpath="../..")
            self.assertIn("Error", result)

    async def test_run_command_cwd_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            result = await run_shell_command(workspace, "echo x", cwd_subpath="nonexistent")
            self.assertIn("Error", result)


class TestTaskToolset(unittest.TestCase):
    def _make_plan(self) -> AgentPlan:
        return AgentPlan(
            title="Test plan",
            created_at="2026-01-01T00:00:00+00:00",
            steps=[
                TaskStep(index=1, description="Step one"),
                TaskStep(index=2, description="Step two"),
                TaskStep(index=3, description="Step three"),
            ],
        )

    def test_plan_render_all_pending(self) -> None:
        plan = self._make_plan()
        rendered = plan.render()
        self.assertIn("Test plan", rendered)
        self.assertIn("[ ] Step one", rendered)
        self.assertIn("Progress: 0/3", rendered)

    def test_plan_render_progress(self) -> None:
        plan = self._make_plan()
        plan.steps[0].status = "done"
        plan.steps[1].status = "in_progress"
        rendered = plan.render()
        self.assertIn("[✓]", rendered)
        self.assertIn("[→]", rendered)
        self.assertIn("Progress: 1/3", rendered)

    def test_plan_serialization_roundtrip(self) -> None:
        plan = self._make_plan()
        plan.steps[0].status = "done"
        plan.steps[0].notes = "Completed successfully"
        restored = AgentPlan.from_dict(plan.to_dict())
        self.assertEqual(restored.title, plan.title)
        self.assertEqual(len(restored.steps), 3)
        self.assertEqual(restored.steps[0].status, "done")
        self.assertEqual(restored.steps[0].notes, "Completed successfully")

    def test_plan_save_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir)
            plan = self._make_plan()
            _save_plan(workspace, plan)
            loaded = _load_plan(workspace)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.title, "Test plan")
            self.assertEqual(len(loaded.steps), 3)

    def test_load_missing_plan_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result = _load_plan(Path(tmpdir))
            self.assertIsNone(result)


class TestDockerToolset(unittest.TestCase):
    def test_validate_docker_identifier_and_labels_and_protection(self) -> None:
        self.assertEqual(_validate_docker_identifier("gql_events-app-1"), "gql_events-app-1")
        for bad in ("--all", "-f", "bad name", "a;rm -rf /", "", "../escape"):
            with self.assertRaises(ValueError):
                _validate_docker_identifier(bad)

        labels = _parse_docker_labels(
            "com.docker.compose.project=my_stack,com.docker.compose.service=gql_api,foo=bar"
        )
        self.assertEqual(labels["com.docker.compose.project"], "my_stack")
        self.assertEqual(labels["com.docker.compose.service"], "gql_api")

        protected = {"gql-ai-agent", "eae3ef5db445"}
        self.assertTrue(_is_protected_container("gql-ai-agent", protected))
        self.assertTrue(_is_protected_container("eae3ef5db4459999", protected))
        self.assertFalse(_is_protected_container("my_stack-api-1", protected))

        tail = _truncate_tail("0123456789", 4)
        self.assertTrue(tail.endswith("6789"))
        self.assertIn("truncated earlier 6 chars", tail)

    def test_resolve_compose_file_auto_and_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                _resolve_compose_file(root)

            compose = root / "docker-compose.yml"
            compose.write_text("services: {}\n", encoding="utf-8")
            self.assertEqual(_resolve_compose_file(root), compose.resolve())

            with self.assertRaises(ValueError):
                _resolve_compose_file(root, "../outside.yml")

    def test_docker_runners_and_self_protection(self) -> None:
        recorded: list[tuple[list[str], Path | None, float]] = []

        async def fake_runner(
            args: list[str],
            cwd: Path | None,
            timeout: float,
        ) -> dict[str, Any]:
            recorded.append((args, cwd, timeout))
            if args[:2] == ["ps", "-a"]:
                line = json.dumps(
                    {
                        "ID": "abc123456789",
                        "Names": "demo_stack-api-1",
                        "Image": "demo/api:latest",
                        "State": "running",
                        "Status": "Up 2 minutes",
                        "Ports": "0.0.0.0:33008->8000/tcp",
                        "Labels": "com.docker.compose.project=demo_stack,com.docker.compose.service=api",
                    }
                )
                return {"ok": True, "returncode": 0, "stdout": line, "stderr": ""}
            if args[0] == "logs":
                return {"ok": True, "returncode": 0, "stdout": "line1\nline2", "stderr": ""}
            return {"ok": True, "returncode": 0, "stdout": "done", "stderr": ""}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            deps = AgentContext(
                subgraph_name="gql_events",
                workspace_dir=root,
                docker_compose_project="demo_stack",
            )

            listed = json.loads(asyncio.run(run_docker_list_containers(deps, runner=fake_runner)))
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["compose_project"], "demo_stack")
            self.assertEqual(listed[0]["compose_service"], "api")

            logs = asyncio.run(
                run_docker_container_logs(deps, container="demo_stack-api-1", tail=50, since="5m", runner=fake_runner)
            )
            self.assertIn("line2", logs)
            self.assertEqual(recorded[-1][0], ["logs", "--tail", "50", "--since", "5m", "demo_stack-api-1"])

            started = json.loads(
                asyncio.run(run_docker_start_container(deps, container="demo_stack-api-1", runner=fake_runner))
            )
            self.assertTrue(started["ok"])
            self.assertEqual(recorded[-1][0], ["start", "demo_stack-api-1"])

            # Protected container refuses stop & restart without invoking runner
            blocked_stop = asyncio.run(
                run_docker_stop_container(
                    deps,
                    container="gql-ai-agent",
                    protected_containers={"gql-ai-agent"},
                    runner=fake_runner,
                )
            )
            self.assertIn("Refusing to stop protected", blocked_stop)
            blocked_restart = asyncio.run(
                run_docker_restart_container(
                    deps,
                    container="gql-ai-agent",
                    protected_containers={"gql-ai-agent"},
                    runner=fake_runner,
                )
            )
            self.assertIn("Refusing to restart protected", blocked_restart)

            restarted = json.loads(
                asyncio.run(
                    run_docker_restart_container(
                        deps,
                        container="demo_stack-api-1",
                        protected_containers={"gql-ai-agent"},
                        runner=fake_runner,
                    )
                )
            )
            self.assertTrue(restarted["ok"])
            self.assertEqual(recorded[-1][0], ["restart", "-t", "15", "demo_stack-api-1"])

            ps_out = json.loads(asyncio.run(run_docker_compose_ps(deps, runner=fake_runner)))
            self.assertTrue(ps_out["ok"])
            self.assertIn("-p", recorded[-1][0])
            self.assertIn("demo_stack", recorded[-1][0])

            comp_restart = json.loads(
                asyncio.run(run_docker_compose_restart(deps, services=["api"], runner=fake_runner))
            )
            self.assertTrue(comp_restart["ok"])
            self.assertEqual(recorded[-1][0][-2:], ["restart", "api"])

            # Default rebuild uses up -d --build --force-recreate
            rebuild = json.loads(
                asyncio.run(run_docker_compose_rebuild(deps, services=["api"], runner=fake_runner))
            )
            self.assertTrue(rebuild["ok"])
            self.assertEqual(
                recorded[-1][0][-5:],
                ["up", "-d", "--build", "--force-recreate", "api"],
            )

            # Rebuild with no_cache=True runs build --no-cache then up -d --force-recreate
            rebuild_nc = json.loads(
                asyncio.run(
                    run_docker_compose_rebuild(
                        deps,
                        services=["api"],
                        no_cache=True,
                        recreate=True,
                        runner=fake_runner,
                    )
                )
            )
            self.assertTrue(rebuild_nc["ok"])
            self.assertEqual(recorded[-2][0][-3:], ["build", "--no-cache", "api"])
            self.assertEqual(recorded[-1][0][-4:], ["up", "-d", "--force-recreate", "api"])


if __name__ == "__main__":
    unittest.main()
