from __future__ import annotations

import asyncio
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from context import AgentContext

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

DEFAULT_TIMEOUT_SECONDS = 60
MAX_OUTPUT_CHARS = 12_000
_DOCKER_ENV_FILE = Path("/.dockerenv")


def _is_in_docker() -> bool:
    return _DOCKER_ENV_FILE.exists()


async def run_shell_command(
    workspace_dir: Path,
    command: str,
    cwd_subpath: str | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    extra_env: dict[str, str] | None = None,
) -> str:
    """Execute a shell command inside the workspace and return captured output."""
    root = workspace_dir.resolve()

    if cwd_subpath:
        cwd = (root / cwd_subpath).resolve()
        try:
            cwd.relative_to(root)
        except ValueError:
            return f"Error: cwd_subpath '{cwd_subpath}' escapes workspace root."
        if not cwd.exists():
            return f"Error: directory not found: {cwd_subpath}"
    else:
        cwd = root

    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    try:
        if sys.platform == "win32":
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(cwd),
                env=env,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh", "-c", command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(cwd),
                env=env,
            )
    except (FileNotFoundError, PermissionError) as exc:
        return f"Error launching command: {exc}"

    try:
        raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return (
            f"Command timed out after {timeout_seconds}s.\n"
            "Increase timeout_seconds or simplify the command."
        )

    output = raw_out.decode("utf-8", errors="replace") if raw_out else ""
    exit_code = proc.returncode if proc.returncode is not None else -1

    header = f"[exit {exit_code}]"
    if len(output) > MAX_OUTPUT_CHARS:
        half = MAX_OUTPUT_CHARS // 2
        output = (
            output[:half]
            + f"\n... [{len(output) - MAX_OUTPUT_CHARS} chars truncated] ...\n"
            + output[-half:]
        )

    return f"{header}\n{output}" if output else header


def create_shell_toolset() -> FunctionToolset[AgentContext]:
    """Tools for running shell commands inside the workspace (e.g. pytest, git, pip)."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def run_command(
        ctx: RunContext[AgentContext],
        command: str,
        cwd_subpath: str | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        """
        Run a shell command inside the workspace and return its combined stdout+stderr output.

        Runs with the workspace root as the working directory by default.
        In Docker, localhost services on the host are accessible via host.docker.internal.

        Common use cases:
        - Run tests:  command="pytest tests/ -v"
        - Git status: command="git status"
        - Install:    command="pip install -r requirements.txt"
        - Start server: command="python main.py --web" (use a short timeout)

        Args:
            command: Shell command to execute (passed to /bin/sh -c on Linux/Mac, cmd on Windows).
            cwd_subpath: Subdirectory inside workspace to use as working directory.
            timeout_seconds: Maximum seconds to wait before killing the process (default 60).
        """
        return await run_shell_command(
            ctx.deps.workspace_dir,
            command,
            cwd_subpath=cwd_subpath,
            timeout_seconds=timeout_seconds,
        )

    return toolset
