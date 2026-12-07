from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from context import (
    AgentContext,
    create_http_execution_context,
    detect_subgraph_name,
)
from toolsets import (
    create_browser_toolset,
    create_github_mcp_toolset,
    create_gql_toolset,
    create_repo_toolset,
)
from toolsets.github_mcp import (
    DEFAULT_GITHUB_MCP_TOOLSETS,
    DEFAULT_GITHUB_MCP_URL,
)

AGENT_ROOT = Path(__file__).resolve().parent
DEFAULT_INSTRUCTIONS_FILE = AGENT_ROOT / "instructions.md"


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
    return parser.parse_args()


def _parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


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
    workspace_readonly = args.workspace_readonly or _parse_bool(
        os.getenv("WORKSPACE_READONLY"),
        default=False,
    )
    enable_browser = (not args.disable_browser) and _parse_bool(
        os.getenv("ENABLE_BROWSER"),
        default=True,
    )
    return {
        "AI_MODEL": os.getenv("AI_MODEL"),
        "AI_BASE_URL": os.getenv("AI_BASE_URL"),
        "AI_API_KEY": os.getenv("AI_API_KEY"),
        "SUBGRAPH_NAME": subgraph_name,
        "GQL_ENDPOINT": os.getenv("GQL_ENDPOINT", "http://localhost:33008/gql"),
        "GQL_TOKEN": os.getenv("GQL_TOKEN"),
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
        "ENABLE_GITHUB_MCP": not args.disable_github_mcp,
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

    if config["ENABLE_BROWSER"]:
        toolsets.append(create_browser_toolset(allow_screenshots=allow_write))

    if config["ENABLE_GQL"] and config["GQL_ENDPOINT"]:
        toolsets.append(create_gql_toolset())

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

    return Agent(
        model,
        deps_type=AgentContext,
        toolsets=toolsets,
        instructions=instructions,
    )


def main() -> None:
    args = parse_args()
    config = load_configuration(args)

    for key in ("AI_MODEL", "AI_BASE_URL", "AI_API_KEY"):
        if not config[key]:
            raise RuntimeError(f"{key} is not configured. Copy .env.example to .env and fill it in.")

    executor = (
        create_http_execution_context(config["GQL_ENDPOINT"], config["GQL_TOKEN"])
        if config["ENABLE_GQL"] and config["GQL_ENDPOINT"]
        else None
    )
    deps = AgentContext(
        subgraph_name=config["SUBGRAPH_NAME"],
        executor=executor,
        workspace_dir=config["WORKSPACE_DIR"],
        authorization_token=config["GQL_TOKEN"],
    )

    agent = create_agent(config)
    github_mcp_enabled = bool(config["ENABLE_GITHUB_MCP"] and config["GITHUB_TOKEN"])
    workspace_mode = "read-only" if config["WORKSPACE_READONLY"] else "read-write"

    print("Shared PydanticAI Agent")
    print(f"AI model:     {config['AI_MODEL']}")
    print(f"AI endpoint:  {config['AI_BASE_URL']}")
    print(f"Workspace:    {config['WORKSPACE_DIR']} ({workspace_mode})")
    print(f"Subgraph:     {config['SUBGRAPH_NAME']}")
    print(f"Browser:      {'enabled (Playwright Chromium)' if config['ENABLE_BROWSER'] else 'disabled'}")
    print(f"GQL endpoint: {config['GQL_ENDPOINT'] if executor else 'disabled'}")
    print(f"GitHub MCP:   {'enabled' if github_mcp_enabled else 'disabled (GITHUB_TOKEN not set)'}")
    print()

    if args.web:
        import uvicorn

        app = agent.to_web(deps=deps, allowed_hosts=["*"])
        print(f"Web UI:       http://localhost:{args.port}")
        uvicorn.run(app, host=args.host, port=args.port)
    else:
        agent.to_cli_sync(deps=deps)


if __name__ == "__main__":
    main()
