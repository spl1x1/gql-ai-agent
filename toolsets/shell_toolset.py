from __future__ import annotations

import asyncio
import os
import sys
import time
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
    tail_lines: int | None = None,
) -> str:
    """Execute a shell command and return captured output, reading stdout line-by-line."""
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

    lines: list[str] = []
    timed_out = False
    start = time.monotonic()

    async def _read_lines() -> None:
        assert proc.stdout is not None
        while True:
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                return
            if not raw:
                break
            lines.append(raw.decode("utf-8", errors="replace").rstrip("\n"))

    try:
        await asyncio.wait_for(_read_lines(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except ProcessLookupError:
            pass

    if not timed_out:
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    exit_code = proc.returncode if proc.returncode is not None else -1
    elapsed = time.monotonic() - start
    total_lines = len(lines)

    if timed_out:
        lines.append(f"[timed out after {timeout_seconds}s — partial output above]")

    if tail_lines is not None and total_lines > tail_lines:
        omitted = total_lines - tail_lines
        shown = lines[-tail_lines:]
        shown.insert(0, f"[showing last {tail_lines} of {total_lines} lines; {omitted} lines omitted]")
        lines = shown

    output = "\n".join(lines)
    if len(output) > MAX_OUTPUT_CHARS:
        half = MAX_OUTPUT_CHARS // 2
        output = (
            output[:half]
            + f"\n... [{len(output) - MAX_OUTPUT_CHARS} chars truncated] ...\n"
            + output[-half:]
        )

    timing = f"{elapsed:.1f}s"
    header = f"[exit {exit_code} | {total_lines} lines | {timing}]"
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
        tail_lines: int | None = None,
    ) -> str:
        """
        Run a shell command inside the workspace and return its combined stdout+stderr output.

        Output is read line-by-line so long-running commands return partial output on timeout
        rather than nothing. Use tail_lines to get just the last N lines of verbose output
        (e.g. tail_lines=50 for a large pytest run to see the summary without all test lines).

        In Docker, localhost services on the host are accessible via host.docker.internal.

        Common use cases:
        - Run tests:        command="pytest tests/ -v", tail_lines=60
        - Git log:          command="git log --oneline -10"
        - Install packages: command="pip install -r requirements.txt"
        - Start server:     command="python main.py --web", timeout_seconds=5

        Args:
            command: Shell command to execute (/bin/sh -c on Linux, cmd on Windows).
            cwd_subpath: Subdirectory inside workspace to use as working directory.
            timeout_seconds: Maximum seconds to wait before killing the process (default 60).
            tail_lines: If set, return only the last N lines of output (useful for verbose commands).
        """
        return await run_shell_command(
            ctx.deps.workspace_dir,
            command,
            cwd_subpath=cwd_subpath,
            timeout_seconds=timeout_seconds,
            tail_lines=tail_lines,
        )

    return toolset
