import asyncio
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any

from context import AgentContext
from toolsets.memory_toolset import SQLiteMemoryStore
from toolsets.repo_indexer_toolset import (
    _safe_extract_tarball,
    analyze_repository_directory,
    build_deterministic_memory_payload,
    extract_repo_urls_from_instructions,
    get_indexed_repo_state,
    normalize_repo_url,
    parse_ls_remote_output,
    parse_repo_urls_input,
    parse_stored_repo_revision,
    revisions_match,
    run_index_repositories,
    scrub_secrets,
)


def _create_sample_gql_repo(root: Path) -> None:
    """Create a realistic mini hrbolek/gql_evolution-like repository for indexer tests."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "README.md").write_text(
        "# Demo Subgraph\n\n"
        "Tento subgraf spravuje akademické akce a události nad Strawberry GraphQL Federation.\n"
        "Ukázkový testovací token eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890.\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "gql_demo_events"\ndependencies = ["strawberry-graphql", "sqlalchemy", "uoishelpers", "fastapi"]\n',
        encoding="utf-8",
    )
    (root / "docker-compose.yml").write_text(
        "services:\n"
        "  gql_api:\n"
        "    image: demo/gql_events:latest\n"
        "    ports:\n"
        '      - "33008:8000"\n'
        "  frontend:\n"
        "    image: hrbolek/frontend:0.11.0\n"
        "    ports:\n"
        '      - "33001:8000"\n',
        encoding="utf-8",
    )

    (root / "src" / "DBDefinitions").mkdir(parents=True)
    (root / "src" / "DBDefinitions" / "EventModel.py").write_text(
        '"""SQLAlchemy model for calendar events."""\n'
        "class EventModel(BaseModel):\n"
        "    pass\n",
        encoding="utf-8",
    )
    (root / "src" / "GraphTypeDefinitions").mkdir(parents=True)
    (root / "src" / "GraphTypeDefinitions" / "EventGQLModel.py").write_text(
        '"""Strawberry Federation GQL model for events."""\n'
        "class EventGQLModel(BaseGQLModel):\n"
        "    pass\n\n"
        "def resolve_event_page():\n"
        "    return []\n",
        encoding="utf-8",
    )
    (root / "main.py").write_text(
        '"""FastAPI entrypoint exposing /gql."""\n'
        "def create_app():\n"
        "    return None\n",
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_events.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")


class TestRepoIndexerToolset(unittest.TestCase):
    def test_parse_and_normalize_repo_urls(self) -> None:
        raw = (
            "# seznam rep\n"
            "- https://github.com/hrbolek/gql_evolution.git\n"
            "  https://github.com/hrbolek/uoishelpers/tree/dev, hrbolek/_uois\n"
            "https://github.com/hrbolek/gql_evolution.git\n"
        )
        urls = parse_repo_urls_input(raw)
        self.assertEqual(
            urls,
            [
                "https://github.com/hrbolek/gql_evolution.git",
                "https://github.com/hrbolek/uoishelpers/tree/dev",
                "hrbolek/_uois",
            ],
        )

        s1 = normalize_repo_url(urls[0])
        self.assertEqual(s1.slug, "hrbolek/gql_evolution")
        self.assertEqual(s1.github_slug, "hrbolek/gql_evolution")
        self.assertEqual(s1.memory_key_prefix, "repo.hrbolek.gql_evolution")

        s2 = normalize_repo_url(urls[1])
        self.assertEqual(s2.slug, "hrbolek/uoishelpers")
        self.assertEqual(s2.branch, "dev")

        s3 = normalize_repo_url(urls[2])
        self.assertEqual(s3.clone_url, "https://github.com/hrbolek/_uois.git")
        self.assertEqual(s3.display_url, "https://github.com/hrbolek/_uois")

        for bad in ("", "--upload-pack=evil", "file:///etc/passwd", "not a url"):
            with self.assertRaises(ValueError):
                normalize_repo_url(bad)

    def test_extract_repo_urls_from_instructions(self) -> None:
        # 1) Marker block ignores unrelated URLs elsewhere in instructions
        md = (
            "Použij http://localhost:33001 nebo http://host.docker.internal:33001.\n"
            "<!-- auto-index-repos:start -->\n"
            "- https://github.com/hrbolek/gql_evolution\n"
            "- https://github.com/hrbolek/frontendui\n"
            "<!-- auto-index-repos:end -->\n"
        )
        self.assertEqual(
            extract_repo_urls_from_instructions(md),
            [
                "https://github.com/hrbolek/gql_evolution",
                "https://github.com/hrbolek/frontendui",
            ],
        )

        # 2) Heading fallback without HTML markers
        md_heading = (
            "## Výchozí repozitáře k indexaci\n"
            "Úvodní popis bez odkazu.\n"
            "- https://github.com/hrbolek/apollo_federation\n"
            "## Jiná sekce\n"
            "- https://github.com/other/ignored\n"
        )
        self.assertEqual(
            extract_repo_urls_from_instructions(md_heading),
            ["https://github.com/hrbolek/apollo_federation"],
        )

        # 3) Real instructions.md contains the 7 configured hrbolek repos
        instructions_path = Path(__file__).resolve().parent.parent / "instructions.md"
        configured = extract_repo_urls_from_instructions(instructions_path.read_text(encoding="utf-8"))
        self.assertEqual(
            configured,
            [
                "https://github.com/hrbolek/gql_evolution",
                "https://github.com/hrbolek/gql_projects",
                "https://github.com/hrbolek/gql_granting",
                "https://github.com/hrbolek/gql_office",
                "https://github.com/hrbolek/gql_ug",
                "https://github.com/hrbolek/frontendui",
                "https://github.com/hrbolek/apollo_federation",
            ],
        )

    def test_parse_ls_remote_output_commit_branch_and_tags(self) -> None:
        # Annotated peeled tag pointing at HEAD + older tag on another commit
        stdout = (
            "ref: refs/heads/main\tHEAD\n"
            "1111111111111111111111111111111111111111\tHEAD\n"
            "2222222222222222222222222222222222222222\trefs/tags/v0.1\n"
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\trefs/tags/v1.0\n"
            "1111111111111111111111111111111111111111\trefs/tags/v1.0^{}\n"
            "1111111111111111111111111111111111111111\trefs/tags/v1.2\n"
        )
        parsed = parse_ls_remote_output(stdout)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["commit_sha"], "1111111111111111111111111111111111111111")
        self.assertEqual(parsed["branch"], "main")
        self.assertEqual(parsed["tag"], "v1.2")

        # HEAD with no tag directly on it (only older tag) -> tag must be None
        stdout_no_head_tag = (
            "ref: refs/heads/main\tHEAD\n"
            "09598e241a8aa2fb40d2d74db5ef98ec7a8c873c\tHEAD\n"
            "408bb78a99e36c08b2326c7c3be249af0a261f76\trefs/tags/0.1\n"
        )
        parsed2 = parse_ls_remote_output(stdout_no_head_tag)
        self.assertIsNotNone(parsed2)
        assert parsed2 is not None
        self.assertEqual(parsed2["commit_sha"], "09598e241a8aa2fb40d2d74db5ef98ec7a8c873c")
        self.assertIsNone(parsed2["tag"])

    def test_safe_extract_tarball_strips_root_and_blocks_traversal(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            ok_info = tarfile.TarInfo(name="owner-repo-abc123/src/app.py")
            ok_data = b"print('ok')\n"
            ok_info.size = len(ok_data)
            tf.addfile(ok_info, io.BytesIO(ok_data))

            evil_info = tarfile.TarInfo(name="owner-repo-abc123/../../escape.txt")
            evil_data = b"bad"
            evil_info.size = len(evil_data)
            tf.addfile(evil_info, io.BytesIO(evil_data))

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "extracted"
            _safe_extract_tarball(buf.getvalue(), dest)
            self.assertTrue((dest / "src" / "app.py").is_file())
            self.assertFalse((Path(tmp) / "escape.txt").exists())

    def test_static_analysis_and_secret_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            _create_sample_gql_repo(repo_dir)
            spec = normalize_repo_url("https://github.com/example-org/gql_demo_events")
            analysis = analyze_repository_directory(
                repo_dir,
                spec,
                commit_sha="1a2b3c4d5e6f7890",
                commit_tag="v0.2.0",
                branch_name="main",
            )

            self.assertGreaterEqual(analysis.total_files, 6)
            self.assertIn("gql_evolution", analysis.frameworks)
            self.assertIn("Strawberry GraphQL", analysis.frameworks)
            self.assertIn("uoishelpers", analysis.frameworks)
            self.assertIn("Docker Compose", analysis.frameworks)
            self.assertTrue(any("gql_api" in s for s in analysis.compose_services))
            self.assertIn("EventModel(BaseModel)", json.dumps(analysis.module_map))
            self.assertIn("EventGQLModel(BaseGQLModel)", json.dumps(analysis.module_map))

            payload = build_deterministic_memory_payload(analysis)
            self.assertIn("[REDACTED:JWT token]", scrub_secrets(analysis.doc_excerpts["README.md"]))
            self.assertNotIn("eyJhbGciOiJSUzI1NiIs", payload["overview"])
            self.assertIn("EventGQLModel(BaseGQLModel)", payload["structure"])
            self.assertIn("main.py", payload["overview"])

            parsed_rev = parse_stored_repo_revision(payload["overview"])
            self.assertEqual(parsed_rev["branch"], "main")
            self.assertEqual(parsed_rev["commit_sha"], "1a2b3c4d5e6f7890")
            self.assertEqual(parsed_rev["tag"], "v0.2.0")

    def test_run_index_repositories_stores_overview_structure_and_merges_catalog(self) -> None:
        store = SQLiteMemoryStore(":memory:")
        try:
            deps = AgentContext(subgraph_name="gql_events", memory_store=store)

            async def fake_fetcher(clone_url: str, branch: str | None, dest: Path, token: str | None) -> dict[str, Any]:
                _create_sample_gql_repo(dest)
                return {
                    "method": "fake_git",
                    "commit_sha": "deadbeef1234567890abcdef1234567890abcdef",
                    "commit_tag": "v1.0.0",
                    "branch": branch or "main",
                }

            # 1) Index first repo with static fallback
            res1_raw = asyncio.run(
                run_index_repositories(
                    deps,
                    repo_urls=["https://github.com/example-org/gql_demo_events"],
                    scope="global",
                    use_llm_summary=False,
                    fetcher=fake_fetcher,
                )
            )
            res1 = json.loads(res1_raw)
            self.assertEqual(res1["indexed"], 1)
            self.assertEqual(res1["skipped"], 0)
            self.assertEqual(res1["failed"], 0)
            self.assertEqual(res1["results"][0]["summary_mode"], "static")
            self.assertEqual(res1["results"][0]["commit_tag"], "v1.0.0")
            self.assertEqual(
                res1["results"][0]["memory_keys"],
                [
                    "repo.example-org.gql_demo_events.overview",
                    "repo.example-org.gql_demo_events.structure",
                ],
            )

            # 2) Index second repo with LLM summary generator + verify catalog preserves both repos
            async def fake_llm(prompt_dict: dict[str, Any]) -> dict[str, Any]:
                return {
                    "one_liner": "Sdílená knihovna helperů pro gql_evolution subgrafy.",
                    "overview": "## O co se jedná\nKnihovna uoishelpers pro SQLAlchemy a Strawberry.",
                    "structure": "## Struktura\n- `src/GraphTypeDefinitions/EventGQLModel.py`: GQL model",
                    "tags": ["uoishelpers", "strawberry", "graphql"],
                }

            res2_raw = asyncio.run(
                run_index_repositories(
                    deps,
                    repo_urls=["example-org/uoishelpers", "bad url with spaces"],
                    scope="global",
                    use_llm_summary=True,
                    fetcher=fake_fetcher,
                    summary_generator=fake_llm,
                )
            )
            res2 = json.loads(res2_raw)
            self.assertEqual(res2["indexed"], 1)
            self.assertEqual(res2["failed"], 1)
            self.assertEqual(res2["results"][0]["summary_mode"], "llm")

            # Verify canonical revision header was persisted even for LLM summary
            stored_uois = get_indexed_repo_state(
                store,
                normalize_repo_url("example-org/uoishelpers"),
                subgraph_name="gql_events",
                scope="global",
            )
            self.assertIsNotNone(stored_uois)
            assert stored_uois is not None
            self.assertEqual(stored_uois["commit_sha"], "deadbeef1234567890abcdef1234567890abcdef")
            self.assertEqual(stored_uois["tag"], "v1.0.0")

            # Check FTS5 recall finds indexed architecture & structure
            recalled = store.recall("EventGQLModel", subgraph_name="gql_events", scope="all")
            self.assertTrue(any(m["key"] == "repo.example-org.gql_demo_events.structure" for m in recalled))

            # Check pinned catalog contains BOTH indexed repos with short commit SHA
            pinned = store.list_memories(subgraph_name="gql_events", scope="global", pinned_only=True)
            catalog_items = [m for m in pinned if m["key"] == "repos.catalog"]
            self.assertEqual(len(catalog_items), 1)
            catalog_content = catalog_items[0]["content"]
            self.assertIn("example-org/gql_demo_events", catalog_content)
            self.assertIn("example-org/uoishelpers", catalog_content)
            self.assertIn("deadbee", catalog_content)
            self.assertIn("v1.0.0", catalog_content)

            # Re-indexing same repo with force=True updates cleanly without creating duplicates
            res3 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["example-org/uoishelpers"],
                        scope="global",
                        use_llm_summary=False,
                        force=True,
                        fetcher=fake_fetcher,
                    )
                )
            )
            self.assertEqual(res3["results"][0]["actions"], ["updated", "updated"])
        finally:
            store.close()

    def test_skip_unchanged_commit_and_reindex_on_commit_or_tag_change(self) -> None:
        store = SQLiteMemoryStore(":memory:")
        try:
            deps = AgentContext(subgraph_name="gql_events", memory_store=store)
            fetch_calls = 0
            remote_state = {
                "commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "branch": "main",
                "tag": "v0.1.0",
                "method": "git_ls_remote",
            }

            async def fake_remote_checker(spec: Any, token: str | None) -> dict[str, Any]:
                return dict(remote_state)

            async def fake_fetcher(clone_url: str, branch: str | None, dest: Path, token: str | None) -> dict[str, Any]:
                nonlocal fetch_calls
                fetch_calls += 1
                _create_sample_gql_repo(dest)
                return {
                    "method": "fake_git",
                    "commit_sha": remote_state["commit_sha"],
                    "commit_tag": remote_state["tag"],
                    "branch": remote_state["branch"],
                }

            # 1) Initial index clones and stores commit + tag
            r1 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["https://github.com/hrbolek/gql_evolution"],
                        use_llm_summary=False,
                        fetcher=fake_fetcher,
                        remote_ref_checker=fake_remote_checker,
                    )
                )
            )
            self.assertEqual(r1["indexed"], 1)
            self.assertEqual(r1["skipped"], 0)
            self.assertEqual(fetch_calls, 1)

            # 2) Same commit & tag -> skipped without calling fetcher!
            r2 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["https://github.com/hrbolek/gql_evolution"],
                        use_llm_summary=False,
                        fetcher=fake_fetcher,
                        remote_ref_checker=fake_remote_checker,
                    )
                )
            )
            self.assertEqual(r2["indexed"], 0)
            self.assertEqual(r2["skipped"], 1)
            self.assertEqual(r2["results"][0]["status"], "skipped")
            self.assertEqual(r2["results"][0]["reason"], "up_to_date")
            self.assertEqual(fetch_calls, 1)

            # 3) New tag on same commit -> triggers re-index
            remote_state["tag"] = "v0.2.0"
            r3 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["https://github.com/hrbolek/gql_evolution"],
                        use_llm_summary=False,
                        fetcher=fake_fetcher,
                        remote_ref_checker=fake_remote_checker,
                    )
                )
            )
            self.assertEqual(r3["indexed"], 1)
            self.assertEqual(r3["skipped"], 0)
            self.assertEqual(fetch_calls, 2)

            # 4) New commit SHA -> triggers re-index
            remote_state["commit_sha"] = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            remote_state["tag"] = None
            r4 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["https://github.com/hrbolek/gql_evolution"],
                        use_llm_summary=False,
                        fetcher=fake_fetcher,
                        remote_ref_checker=fake_remote_checker,
                    )
                )
            )
            self.assertEqual(r4["indexed"], 1)
            self.assertEqual(fetch_calls, 3)

            # 5) Same new commit -> skipped again
            r5 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["https://github.com/hrbolek/gql_evolution"],
                        use_llm_summary=False,
                        fetcher=fake_fetcher,
                        remote_ref_checker=fake_remote_checker,
                    )
                )
            )
            self.assertEqual(r5["skipped"], 1)
            self.assertEqual(fetch_calls, 3)

            # 6) force=True -> bypasses skip check and re-indexes
            r6 = json.loads(
                asyncio.run(
                    run_index_repositories(
                        deps,
                        repo_urls=["https://github.com/hrbolek/gql_evolution"],
                        use_llm_summary=False,
                        force=True,
                        fetcher=fake_fetcher,
                        remote_ref_checker=fake_remote_checker,
                    )
                )
            )
            self.assertEqual(r6["indexed"], 1)
            self.assertEqual(fetch_calls, 4)

            # Verify revisions_match helper directly
            self.assertTrue(
                revisions_match(
                    {"commit_sha": "bbbbbbb", "tag": None, "branch": "main"},
                    {"commit_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "tag": None, "branch": "main"},
                )
            )
        finally:
            store.close()

    def test_run_index_repositories_requires_memory_store(self) -> None:
        deps = AgentContext(subgraph_name="gql_events", memory_store=None)
        msg = asyncio.run(run_index_repositories(deps, repo_urls=["hrbolek/gql_evolution"]))
        self.assertIn("not enabled", msg)


if __name__ == "__main__":
    unittest.main()
