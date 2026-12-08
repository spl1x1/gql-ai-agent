from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pydantic_ai import Agent, RunContext
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from context import (
    AgentContext,
    create_http_execution_context,
    detect_subgraph_name,
    is_running_in_docker,
    parse_github_repo_slug,
)
from models_config import build_chat_models, resolve_model_specs
from observability import (
    DEFAULT_OBSERVABILITY_PROJECT_NAME,
    DEFAULT_OBSERVABILITY_SERVICE_NAME,
    configure_observability,
)
from toolsets import (
    GQLTokenManager,
    SQLiteMemoryStore,
    create_browser_toolset,
    create_docker_toolset,
    create_git_toolset,
    create_github_mcp_toolset,
    create_gql_toolset,
    create_memory_toolset,
    create_repo_indexer_toolset,
    create_repo_toolset,
    create_shell_toolset,
    create_task_toolset,
)
from toolsets.github_mcp import (
    DEFAULT_GITHUB_MCP_TOOLSETS,
    DEFAULT_GITHUB_MCP_URL,
)
from toolsets.repo_indexer_toolset import (
    extract_repo_urls_from_instructions,
    run_index_repositories,
)

AGENT_ROOT = Path(__file__).resolve().parent
DEFAULT_INSTRUCTIONS_FILE = AGENT_ROOT / "instructions.md"
DEFAULT_MEMORY_DIR = AGENT_ROOT / ".agent_memory"
DEFAULT_MEMORY_PROMPT_MAX_CHARS = 3000


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the shared PydanticAI agent (CLI or web UI).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="Path to .env file.",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Primary LLM model name (overrides AI_MODEL).",
    )
    parser.add_argument(
        "--models",
        type=str,
        default=None,
        help="Additional LLM models for Web UI selector: 'auto' or comma-separated list (overrides AI_MODELS).",
    )
    parser.add_argument(
        "--models-json",
        type=str,
        default=None,
        help="Inline JSON array or path to JSON file defining additional LLM models/providers (overrides AI_MODELS_JSON).",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Path to target repository workspace (overrides WORKSPACE_DIR).",
    )
    parser.add_argument(
        "--project-repo-url",
        type=str,
        default=None,
        help="Git repository URL of the target project (overrides PROJECT_REPO_URL).",
    )
    parser.add_argument(
        "--instructions",
        type=Path,
        default=DEFAULT_INSTRUCTIONS_FILE,
        help="Path to Markdown system instructions file.",
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="Launch web UI via agent.to_web() instead of interactive CLI.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host for --web mode.")
    parser.add_argument("--port", type=int, default=7932, help="Port for --web mode.")
    parser.add_argument(
        "--workspace-readonly",
        action="store_true",
        help="Disable file write/edit/delete tools in workspace.",
    )
    parser.add_argument(
        "--memory-dir",
        type=Path,
        default=None,
        help="Directory for persistent SQLite memory database (overrides MEMORY_DIR).",
    )
    parser.add_argument(
        "--memory-readonly",
        action="store_true",
        help="Disable writing/deleting persistent memory entries.",
    )
    parser.add_argument(
        "--disable-memory",
        action="store_true",
        help="Disable persistent SQLite long-term memory.",
    )
    parser.add_argument(
        "--ingest-repos",
        nargs="+",
        default=None,
        help="One or more repository URLs (or path to a text file with URLs) to index into persistent memory and exit.",
    )
    parser.add_argument(
        "--force-ingest",
        action="store_true",
        help="Force re-indexing in --ingest-repos even if commit SHA and tag match memory.",
    )
    parser.add_argument(
        "--disable-auto-index-repos",
        action="store_true",
        help="Disable automatic startup indexing of repositories listed in instructions.md.",
    )
    parser.add_argument(
        "--disable-observability",
        action="store_true",
        help="Disable OpenTelemetry / Phoenix / Logfire observability instrumentation.",
    )
    parser.add_argument(
        "--observability-console",
        action="store_true",
        help="Print OpenTelemetry spans to stdout in addition to configured exporters.",
    )
    parser.add_argument(
        "--enable-docker-access",
        action="store_true",
        help="Enable Docker socket toolset (overrides ENABLE_DOCKER_ACCESS).",
    )
    parser.add_argument(
        "--disable-docker-access",
        action="store_true",
        help="Disable Docker socket toolset even if ENABLE_DOCKER_ACCESS=true.",
    )
    parser.add_argument(
        "--gql-auto-auth",
        action="store_true",
        help="Enable lazy automatic GraphQL JWT acquisition/refresh (overrides GQL_AUTO_AUTH).",
    )
    parser.add_argument(
        "--disable-gql-auto-auth",
        action="store_true",
        help="Disable automatic GraphQL JWT acquisition even if GQL_AUTO_AUTH=true.",
    )
    parser.add_argument(
        "--disable-browser",
        action="store_true",
        help="Disable headless Playwright browser toolset.",
    )
    parser.add_argument(
        "--disable-github-mcp",
        action="store_true",
        help="Disable GitHub MCP server even if GITHUB_TOKEN is configured.",
    )
    parser.add_argument(
        "--disable-gql",
        action="store_true",
        help="Disable GraphQL toolset.",
    )
    parser.add_argument(
        "--disable-shell",
        action="store_true",
        help="Disable shell command execution toolset.",
    )
    parser.add_argument(
        "--disable-tasks",
        action="store_true",
        help="Disable structured task planning toolset.",
    )
    parser.add_argument(
        "--disable-git",
        action="store_true",
        help="Disable structured git toolset.",
    )
    return parser.parse_args()


def _parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, *, minimum: int = 0) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def load_configuration(args: argparse.Namespace) -> dict[str, Any]:
    if args.env_file:
        print(f"Loading environment variables from {args.env_file}")
        load_dotenv(args.env_file)
    else:
        default_env = AGENT_ROOT / ".env"
        if default_env.exists():
            load_dotenv(default_env)

    ai_model = (args.model or os.getenv("AI_MODEL") or "").strip() or None
    ai_models = (args.models if args.models is not None else os.getenv("AI_MODELS") or "").strip() or None
    ai_models_json = (
        args.models_json if args.models_json is not None else os.getenv("AI_MODELS_JSON") or ""
    ).strip() or None

    workspace_raw = args.workspace or os.getenv("WORKSPACE_DIR") or "."
    workspace_dir = Path(workspace_raw).resolve()
    subgraph_name = detect_subgraph_name(workspace_dir, os.getenv("SUBGRAPH_NAME"))
    project_repo_raw = args.project_repo_url or os.getenv("PROJECT_REPO_URL") or ""
    project_repo_url = project_repo_raw.strip() or None
    workspace_readonly = args.workspace_readonly or _parse_bool(
        os.getenv("WORKSPACE_READONLY"),
        default=False,
    )
    enable_git = (not args.disable_git) and _parse_bool(
        os.getenv("ENABLE_GIT"),
        default=True,
    )
    enable_shell = (not args.disable_shell) and _parse_bool(
        os.getenv("ENABLE_SHELL"),
        default=True,
    )
    enable_tasks = (not args.disable_tasks) and _parse_bool(
        os.getenv("ENABLE_TASKS"),
        default=True,
    )
    enable_browser = (not args.disable_browser) and _parse_bool(
        os.getenv("ENABLE_BROWSER"),
        default=True,
    )
    enable_memory = (not args.disable_memory) and _parse_bool(
        os.getenv("ENABLE_MEMORY"),
        default=True,
    )
    memory_raw = args.memory_dir or os.getenv("MEMORY_DIR") or DEFAULT_MEMORY_DIR
    memory_dir = Path(memory_raw).resolve()
    memory_readonly = args.memory_readonly or _parse_bool(
        os.getenv("MEMORY_READONLY"),
        default=False,
    )
    memory_prompt_max_chars = _parse_int(
        os.getenv("MEMORY_PROMPT_MAX_CHARS"),
        DEFAULT_MEMORY_PROMPT_MAX_CHARS,
        minimum=0,
    )
    auto_index_repos = (not args.disable_auto_index_repos) and _parse_bool(
        os.getenv("AUTO_INDEX_REPOS"),
        default=True,
    )
    enable_observability = (not args.disable_observability) and _parse_bool(
        os.getenv("ENABLE_OBSERVABILITY"),
        default=True,
    )
    observability_console = args.observability_console or _parse_bool(
        os.getenv("OBSERVABILITY_CONSOLE"),
        default=False,
    )
    observability_include_content = _parse_bool(
        os.getenv("OBSERVABILITY_INCLUDE_CONTENT"),
        default=True,
    )
    otlp_endpoint = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip() or None
    otlp_headers = (os.getenv("OTEL_EXPORTER_OTLP_HEADERS") or "").strip() or None
    logfire_token = (os.getenv("LOGFIRE_TOKEN") or "").strip() or None
    observability_service_name = (
        os.getenv("OBSERVABILITY_SERVICE_NAME") or DEFAULT_OBSERVABILITY_SERVICE_NAME
    ).strip() or DEFAULT_OBSERVABILITY_SERVICE_NAME
    observability_project_name = (
        os.getenv("OBSERVABILITY_PROJECT_NAME") or DEFAULT_OBSERVABILITY_PROJECT_NAME
    ).strip() or DEFAULT_OBSERVABILITY_PROJECT_NAME

    if args.disable_docker_access:
        enable_docker_access = False
    elif args.enable_docker_access:
        enable_docker_access = True
    else:
        enable_docker_access = _parse_bool(
            os.getenv("ENABLE_DOCKER_ACCESS"),
            default=False,
        )
    docker_compose_project = (os.getenv("DOCKER_COMPOSE_PROJECT") or "").strip() or None

    if args.disable_gql_auto_auth:
        gql_auto_auth = False
    elif args.gql_auto_auth:
        gql_auto_auth = True
    else:
        gql_auto_auth = _parse_bool(
            os.getenv("GQL_AUTO_AUTH"),
            default=True,
        )
    gql_token = (os.getenv("GQL_TOKEN") or "").strip() or None
    gql_auth_url = (os.getenv("GQL_AUTH_URL") or "").strip() or None
    gql_auth_username = (os.getenv("GQL_AUTH_USERNAME") or "").strip() or None
    gql_auth_password = (os.getenv("GQL_AUTH_PASSWORD") or "").strip() or None

    return {
        "AI_MODEL": ai_model,
        "AI_MODELS": ai_models,
        "AI_MODELS_JSON": ai_models_json,
        "AI_BASE_URL": os.getenv("AI_BASE_URL"),
        "AI_API_KEY": os.getenv("AI_API_KEY"),
        "SUBGRAPH_NAME": subgraph_name,
        "PROJECT_REPO_URL": project_repo_url,
        "GQL_ENDPOINT": os.getenv("GQL_ENDPOINT", "http://localhost:33008/gql"),
        "GQL_TOKEN": gql_token,
        "GQL_AUTO_AUTH": gql_auto_auth,
        "GQL_AUTH_URL": gql_auth_url,
        "GQL_AUTH_USERNAME": gql_auth_username,
        "GQL_AUTH_PASSWORD": gql_auth_password,
        "GITHUB_TOKEN": os.getenv("GITHUB_TOKEN"),
        "GITHUB_MCP_URL": os.getenv("GITHUB_MCP_URL", DEFAULT_GITHUB_MCP_URL),
        "GITHUB_MCP_TOOLSETS": os.getenv(
            "GITHUB_MCP_TOOLSETS",
            DEFAULT_GITHUB_MCP_TOOLSETS,
        ),
        "GITHUB_MCP_READONLY": _parse_bool(os.getenv("GITHUB_MCP_READONLY"), default=True),
        "WORKSPACE_DIR": workspace_dir,
        "WORKSPACE_READONLY": workspace_readonly,
        "INSTRUCTIONS_FILE": args.instructions,
        "ENABLE_BROWSER": enable_browser,
        "ENABLE_GQL": not args.disable_gql,
        "ENABLE_GIT": enable_git,
        "ENABLE_SHELL": enable_shell,
        "ENABLE_TASKS": enable_tasks,
        "ENABLE_GITHUB_MCP": not args.disable_github_mcp,
        "ENABLE_MEMORY": enable_memory,
        "MEMORY_DIR": memory_dir,
        "MEMORY_READONLY": memory_readonly,
        "MEMORY_PROMPT_MAX_CHARS": memory_prompt_max_chars,
        "AUTO_INDEX_REPOS": auto_index_repos,
        "ENABLE_OBSERVABILITY": enable_observability,
        "OTEL_EXPORTER_OTLP_ENDPOINT": otlp_endpoint,
        "OTEL_EXPORTER_OTLP_HEADERS": otlp_headers,
        "LOGFIRE_TOKEN": logfire_token,
        "OBSERVABILITY_CONSOLE": observability_console,
        "OBSERVABILITY_SERVICE_NAME": observability_service_name,
        "OBSERVABILITY_PROJECT_NAME": observability_project_name,
        "OBSERVABILITY_INCLUDE_CONTENT": observability_include_content,
        "ENABLE_DOCKER_ACCESS": enable_docker_access,
        "DOCKER_COMPOSE_PROJECT": docker_compose_project,
    }


def load_instructions(instructions_file: Path) -> str:
    if not instructions_file.exists():
        raise FileNotFoundError(f"Instructions file not found: {instructions_file}")
    return instructions_file.read_text(encoding="utf-8").strip()


def create_agent(
    config: dict[str, Any],
    *,
    primary_model: OpenAIChatModel | None = None,
) -> Agent[AgentContext]:
    if primary_model is None:
        provider = OpenAIProvider(
            base_url=config["AI_BASE_URL"],
            api_key=config["AI_API_KEY"],
        )
        model = OpenAIChatModel(
            config["AI_MODEL"],
            provider=provider,
        )
    else:
        model = primary_model

    allow_write = not config["WORKSPACE_READONLY"]
    toolsets: list[Any] = [create_repo_toolset(allow_write=allow_write)]

    if config["ENABLE_GIT"]:
        toolsets.append(create_git_toolset())

    if config["ENABLE_SHELL"]:
        toolsets.append(create_shell_toolset())

    if config["ENABLE_TASKS"]:
        toolsets.append(create_task_toolset())

    if config["ENABLE_BROWSER"]:
        toolsets.append(create_browser_toolset(allow_screenshots=allow_write))

    if config["ENABLE_GQL"] and config["GQL_ENDPOINT"]:
        toolsets.append(create_gql_toolset())

    if config["ENABLE_MEMORY"]:
        memory_writable = not config["MEMORY_READONLY"]
        toolsets.append(create_memory_toolset(allow_write=memory_writable))
        if memory_writable:
            toolsets.append(create_repo_indexer_toolset(allow_write=True))

    if config["ENABLE_DOCKER_ACCESS"]:
        toolsets.append(create_docker_toolset())

    if config["ENABLE_GITHUB_MCP"] and config["GITHUB_TOKEN"]:
        toolsets.append(
            create_github_mcp_toolset(
                github_token=config["GITHUB_TOKEN"],
                url=config["GITHUB_MCP_URL"],
                toolsets=config["GITHUB_MCP_TOOLSETS"],
                readonly=config["GITHUB_MCP_READONLY"],
            )
        )

    instructions = load_instructions(config["INSTRUCTIONS_FILE"])

    agent = Agent(
        model,
        deps_type=AgentContext,
        toolsets=toolsets,
        instructions=instructions,
    )

    @agent.instructions
    def runtime_environment_instructions(ctx: RunContext[AgentContext]) -> str:
        lines: list[str] = [
            "## Běhový kontext",
            f"- Aktivní subgraf: `{ctx.deps.subgraph_name}`",
        ]
        if ctx.deps.project_repo_url:
            slug = parse_github_repo_slug(ctx.deps.project_repo_url)
            slug_hint = f" (GitHub: `{slug}`)" if slug else ""
            lines.append(f"- Repozitář projektu (`PROJECT_REPO_URL`): `{ctx.deps.project_repo_url}`{slug_hint}")
        if ctx.deps.docker_compose_project:
            lines.append(f"- Docker Compose projekt (`DOCKER_COMPOSE_PROJECT`): `{ctx.deps.docker_compose_project}`")
        if is_running_in_docker():
            lines.append(
                "- Prostředí: Docker kontejner (pro přístup ke službám běžícím na hostiteli "
                "používej místo `localhost`/`127.0.0.1` adresu `host.docker.internal`)."
            )
        return "\n".join(lines)

    if config["ENABLE_MEMORY"]:
        max_chars = int(config.get("MEMORY_PROMPT_MAX_CHARS", DEFAULT_MEMORY_PROMPT_MAX_CHARS))

        @agent.instructions
        def persistent_memory_instructions(ctx: RunContext[AgentContext]) -> str:
            if ctx.deps.memory_store is None:
                return ""
            return ctx.deps.memory_store.render_prompt_summary(
                ctx.deps.subgraph_name,
                max_chars=max_chars,
            )

    return agent


def _resolve_ingest_inputs(raw_args: list[str]) -> list[str]:
    urls: list[str] = []
    for entry in raw_args:
        candidate = Path(entry)
        if candidate.is_file():
            urls.append(candidate.read_text(encoding="utf-8", errors="replace"))
        else:
            urls.append(entry)
    return urls


def _run_startup_repo_sync(
    deps: AgentContext,
    repo_urls: list[str],
    *,
    stop_event: threading.Event | None = None,
) -> None:
    """Sync default repositories from instructions.md into persistent memory (skipping unchanged commits)."""
    try:
        report_raw = asyncio.run(
            run_index_repositories(
                deps,
                repo_urls=repo_urls,
                scope="global",
                use_llm_summary=True,
                force=False,
                progress_callback=lambda msg: print(f"[auto-index] {msg}", flush=True),
                stop_event=stop_event,
            )
        )
        try:
            report = json.loads(report_raw)
            print(
                f"[auto-index] done (indexed={report.get('indexed', 0)}, "
                f"skipped={report.get('skipped', 0)}, failed={report.get('failed', 0)})",
                flush=True,
            )
        except json.JSONDecodeError:
            print(f"[auto-index] {report_raw}", flush=True)
    except Exception as exc:
        print(f"[auto-index] warning: startup repository sync failed: {exc}", flush=True)


def main() -> None:
    args = parse_args()
    config = load_configuration(args)

    memory_db_path = config["MEMORY_DIR"] / "memory.db"
    memory_store = SQLiteMemoryStore(memory_db_path) if config["ENABLE_MEMORY"] else None

    if args.ingest_repos:
        if memory_store is None or config["MEMORY_READONLY"]:
            raise RuntimeError("--ingest-repos requires writable persistent memory (ENABLE_MEMORY=true, MEMORY_READONLY=false).")
        deps = AgentContext(
            subgraph_name=config["SUBGRAPH_NAME"],
            workspace_dir=config["WORKSPACE_DIR"],
            github_token=config["GITHUB_TOKEN"],
            project_repo_url=config["PROJECT_REPO_URL"],
            memory_store=memory_store,
        )
        try:
            report = asyncio.run(
                run_index_repositories(
                    deps,
                    repo_urls=_resolve_ingest_inputs(args.ingest_repos),
                    scope="global",
                    force=args.force_ingest,
                )
            )
            print(report)
        finally:
            memory_store.close()
        return

    for key in ("AI_MODEL", "AI_BASE_URL", "AI_API_KEY"):
        if not config[key]:
            raise RuntimeError(f"{key} is not configured. Copy .env.example to .env and fill it in.")

    obs_handle = configure_observability(
        enabled=config["ENABLE_OBSERVABILITY"],
        otlp_endpoint=config["OTEL_EXPORTER_OTLP_ENDPOINT"],
        otlp_headers=config["OTEL_EXPORTER_OTLP_HEADERS"],
        logfire_token=config["LOGFIRE_TOKEN"],
        console=config["OBSERVABILITY_CONSOLE"],
        service_name=config["OBSERVABILITY_SERVICE_NAME"],
        project_name=config["OBSERVABILITY_PROJECT_NAME"],
        subgraph_name=config["SUBGRAPH_NAME"],
        include_content=config["OBSERVABILITY_INCLUDE_CONTENT"],
    )

    model_specs = resolve_model_specs(
        primary_model=config["AI_MODEL"],
        base_url=config["AI_BASE_URL"],
        api_key=config["AI_API_KEY"],
        ai_models=config["AI_MODELS"],
        ai_models_json=config["AI_MODELS_JSON"],
    )
    primary_model, web_models = build_chat_models(model_specs)

    gql_enabled = bool(config["ENABLE_GQL"] and config["GQL_ENDPOINT"])
    token_manager = (
        GQLTokenManager(
            static_token=config["GQL_TOKEN"],
            auto_auth=config["GQL_AUTO_AUTH"],
            auth_url=config["GQL_AUTH_URL"],
            username=config["GQL_AUTH_USERNAME"],
            password=config["GQL_AUTH_PASSWORD"],
            workspace_dir=config["WORKSPACE_DIR"],
            gql_endpoint=config["GQL_ENDPOINT"],
            allow_browser_fallback=config["ENABLE_BROWSER"],
        )
        if gql_enabled
        else None
    )
    executor = (
        create_http_execution_context(
            config["GQL_ENDPOINT"],
            config["GQL_TOKEN"],
            token_manager=token_manager,
        )
        if gql_enabled
        else None
    )

    deps = AgentContext(
        subgraph_name=config["SUBGRAPH_NAME"],
        executor=executor,
        workspace_dir=config["WORKSPACE_DIR"],
        authorization_token=config["GQL_TOKEN"],
        token_manager=token_manager,
        github_token=config["GITHUB_TOKEN"],
        project_repo_url=config["PROJECT_REPO_URL"],
        docker_compose_project=config["DOCKER_COMPOSE_PROJECT"],
        memory_store=memory_store,
    )
    if token_manager is not None:
        token_manager.set_on_token_updated(lambda tok: setattr(deps, "authorization_token", tok))

    agent = create_agent(config, primary_model=primary_model)
    instructions_text = load_instructions(config["INSTRUCTIONS_FILE"])
    startup_repos = extract_repo_urls_from_instructions(instructions_text)
    auto_index_enabled = bool(
        memory_store
        and not config["MEMORY_READONLY"]
        and config["AUTO_INDEX_REPOS"]
        and startup_repos
    )

    github_mcp_enabled = bool(config["ENABLE_GITHUB_MCP"] and config["GITHUB_TOKEN"])
    workspace_mode = "read-only" if config["WORKSPACE_READONLY"] else "read-write"
    memory_mode = "read-only" if config["MEMORY_READONLY"] else "read-write"

    print("Shared PydanticAI Agent")
    print(f"AI model:     {config['AI_MODEL']}")
    if len(model_specs) > 1:
        names_preview = ", ".join(s.model_name for s in model_specs)
        print(f"AI models:    {len(model_specs)} available ({names_preview})")
    print(f"AI endpoint:  {config['AI_BASE_URL']}")
    print(f"Workspace:    {config['WORKSPACE_DIR']} ({workspace_mode})")
    print(f"Subgraph:     {config['SUBGRAPH_NAME']}")
    print(f"Project repo: {config['PROJECT_REPO_URL'] or '(not set)'}")
    print(f"Git toolset:  {'enabled' if config['ENABLE_GIT'] else 'disabled'}")
    print(f"Shell:        {'enabled' if config['ENABLE_SHELL'] else 'disabled'}")
    print(f"Tasks:        {'enabled' if config['ENABLE_TASKS'] else 'disabled'}")
    print(f"Browser:      {'enabled (Playwright Chromium)' if config['ENABLE_BROWSER'] else 'disabled'}")
    print(f"GQL endpoint: {config['GQL_ENDPOINT'] if executor else 'disabled'}")
    if token_manager is not None:
        print(f"GQL auth:     {token_manager.describe_mode()}")
    print(
        f"Memory:       {f'{memory_db_path} ({memory_mode})' if memory_store else 'disabled'}"
    )
    print(
        f"Repo indexer: {'enabled (index_repositories)' if (memory_store and not config['MEMORY_READONLY']) else 'disabled'}"
    )
    if auto_index_enabled:
        mode_note = "background" if args.web else "startup"
        print(
            f"Auto-index:   {len(startup_repos)} repos from {config['INSTRUCTIONS_FILE'].name} "
            f"({mode_note}, skip unchanged commits)"
        )
    elif not config["AUTO_INDEX_REPOS"]:
        print("Auto-index:   disabled (AUTO_INDEX_REPOS=false)")
    elif not startup_repos:
        print("Auto-index:   none listed in instructions")
    else:
        print("Auto-index:   disabled (memory disabled or read-only)")
    print(f"Observability:{' '}{obs_handle.describe()}")
    print(
        f"Docker:       {'enabled (Docker socket)' if config['ENABLE_DOCKER_ACCESS'] else 'disabled (ENABLE_DOCKER_ACCESS=false)'}"
    )
    print(f"GitHub MCP:   {'enabled' if github_mcp_enabled else 'disabled (GITHUB_TOKEN not set)'}")
    print()

    auto_index_stop = threading.Event()
    auto_index_thread: threading.Thread | None = None

    try:
        if args.web:
            import uvicorn

            if auto_index_enabled:
                auto_index_thread = threading.Thread(
                    target=_run_startup_repo_sync,
                    args=(deps, startup_repos),
                    kwargs={"stop_event": auto_index_stop},
                    name="repo-auto-indexer",
                    daemon=True,
                )
                auto_index_thread.start()

            app = agent.to_web(models=web_models, deps=deps, allowed_hosts=["*"])
            print(f"Web UI:       http://localhost:{args.port}", flush=True)
            uvicorn.run(app, host=args.host, port=args.port)
        else:
            if auto_index_enabled:
                _run_startup_repo_sync(deps, startup_repos, stop_event=auto_index_stop)
            agent.to_cli_sync(deps=deps)
    finally:
        auto_index_stop.set()
        if auto_index_thread is not None and auto_index_thread.is_alive():
            auto_index_thread.join(timeout=5.0)
        obs_handle.shutdown()
        if memory_store is not None:
            memory_store.close()


if __name__ == "__main__":
    main()
