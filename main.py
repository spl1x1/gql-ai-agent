from __future__ import annotations

import argparse
import os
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
from toolsets import (
    GQLTokenManager,
    SQLiteMemoryStore,
    create_browser_toolset,
    create_docker_toolset,
    create_git_toolset,
    create_github_mcp_toolset,
    create_gql_toolset,
    create_memory_toolset,
    create_repo_toolset,
    create_shell_toolset,
    create_task_toolset,
)
from toolsets.github_mcp import (
    DEFAULT_GITHUB_MCP_TOOLSETS,
    DEFAULT_GITHUB_MCP_URL,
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
        "AI_MODEL": os.getenv("AI_MODEL"),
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
        "ENABLE_DOCKER_ACCESS": enable_docker_access,
        "DOCKER_COMPOSE_PROJECT": docker_compose_project,
    }


def load_instructions(instructions_file: Path) -> str:
    if not instructions_file.exists():
        raise FileNotFoundError(f"Instructions file not found: {instructions_file}")
    return instructions_file.read_text(encoding="utf-8").strip()


def create_agent(config: dict[str, Any]) -> Agent[AgentContext]:
    provider = OpenAIProvider(
        base_url=config["AI_BASE_URL"],
        api_key=config["AI_API_KEY"],
    )
    model = OpenAIChatModel(
        config["AI_MODEL"],
        provider=provider,
    )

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
        toolsets.append(create_memory_toolset(allow_write=not config["MEMORY_READONLY"]))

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


def main() -> None:
    args = parse_args()
    config = load_configuration(args)

    for key in ("AI_MODEL", "AI_BASE_URL", "AI_API_KEY"):
        if not config[key]:
            raise RuntimeError(f"{key} is not configured. Copy .env.example to .env and fill it in.")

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
    memory_db_path = config["MEMORY_DIR"] / "memory.db"
    memory_store = SQLiteMemoryStore(memory_db_path) if config["ENABLE_MEMORY"] else None

    deps = AgentContext(
        subgraph_name=config["SUBGRAPH_NAME"],
        executor=executor,
        workspace_dir=config["WORKSPACE_DIR"],
        authorization_token=config["GQL_TOKEN"],
        token_manager=token_manager,
        project_repo_url=config["PROJECT_REPO_URL"],
        docker_compose_project=config["DOCKER_COMPOSE_PROJECT"],
        memory_store=memory_store,
    )
    if token_manager is not None:
        token_manager.set_on_token_updated(lambda tok: setattr(deps, "authorization_token", tok))

    agent = create_agent(config)
    github_mcp_enabled = bool(config["ENABLE_GITHUB_MCP"] and config["GITHUB_TOKEN"])
    workspace_mode = "read-only" if config["WORKSPACE_READONLY"] else "read-write"
    memory_mode = "read-only" if config["MEMORY_READONLY"] else "read-write"

    print("Shared PydanticAI Agent")
    print(f"AI model:     {config['AI_MODEL']}")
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
        f"Docker:       {'enabled (Docker socket)' if config['ENABLE_DOCKER_ACCESS'] else 'disabled (ENABLE_DOCKER_ACCESS=false)'}"
    )
    print(f"GitHub MCP:   {'enabled' if github_mcp_enabled else 'disabled (GITHUB_TOKEN not set)'}")
    print()

    try:
        if args.web:
            import uvicorn

            app = agent.to_web(deps=deps, allowed_hosts=["*"])
            print(f"Web UI:       http://localhost:{args.port}")
            uvicorn.run(app, host=args.host, port=args.port)
        else:
            agent.to_cli_sync(deps=deps)
    finally:
        if memory_store is not None:
            memory_store.close()


if __name__ == "__main__":
    main()
