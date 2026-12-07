from __future__ import annotations

import asyncio
import json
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

_PROTECTED_BRANCHES = {"main", "master", "release", "production", "prod"}


async def _git(
    workspace_dir: Path,
    *args: str,
    timeout: int = 15,
) -> tuple[int, str, str]:
    """Run a git subcommand and return (exit_code, stdout, stderr)."""
    if sys.platform == "win32":
        proc = await asyncio.create_subprocess_shell(
            "git " + " ".join(args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workspace_dir.resolve()),
        )
    else:
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workspace_dir.resolve()),
        )
    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return -1, "", f"git {args[0]} timed out after {timeout}s."
    stdout = raw_out.decode("utf-8", errors="replace").strip() if raw_out else ""
    stderr = raw_err.decode("utf-8", errors="replace").strip() if raw_err else ""
    return proc.returncode or 0, stdout, stderr


def _fmt(exit_code: int, stdout: str, stderr: str, *, ok_empty: str = "OK") -> str:
    if exit_code != 0:
        msg = stderr or stdout or f"exit {exit_code}"
        return f"Error (exit {exit_code}): {msg}"
    if not stdout and not stderr:
        return ok_empty
    parts = []
    if stdout:
        parts.append(stdout)
    if stderr:
        parts.append(f"[stderr] {stderr}")
    return "\n".join(parts)


def create_git_toolset() -> FunctionToolset[AgentContext]:
    """Structured git operations with safety guardrails (no force-push to protected branches)."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def git_status(ctx: RunContext[AgentContext]) -> str:
        """
        Show the working tree status (branch, staged changes, unstaged changes, untracked files).
        """
        code, out, err = await _git(ctx.deps.workspace_dir, "status", "--short", "--branch")
        return _fmt(code, out, err, ok_empty="Working tree clean.")

    @toolset.tool
    async def git_log(
        ctx: RunContext[AgentContext],
        n: int = 10,
        oneline: bool = True,
        branch: str | None = None,
    ) -> str:
        """
        Show recent git commit history.

        Args:
            n: Number of commits to show (default 10).
            oneline: Show one line per commit with hash and message (default True).
            branch: Branch or ref to log; defaults to current HEAD.
        """
        args = ["log", f"-{n}"]
        if oneline:
            args.append("--oneline")
        else:
            args += ["--format=%h %as %an: %s"]
        if branch:
            args.append(branch)
        code, out, err = await _git(ctx.deps.workspace_dir, *args)
        return _fmt(code, out, err, ok_empty="No commits found.")

    @toolset.tool
    async def git_add(
        ctx: RunContext[AgentContext],
        paths: list[str],
    ) -> str:
        """
        Stage one or more files for the next commit.

        Args:
            paths: List of file paths relative to workspace root to stage.
                   Use ["."] to stage all changes.
        """
        if not paths:
            return "Error: paths must not be empty."
        code, out, err = await _git(ctx.deps.workspace_dir, "add", "--", *paths)
        return _fmt(code, out, err, ok_empty=f"Staged: {', '.join(paths)}")

    @toolset.tool
    async def git_commit(
        ctx: RunContext[AgentContext],
        message: str,
    ) -> str:
        """
        Commit staged changes with the given message.

        Only commits what is already staged (use git_add first).

        Args:
            message: Commit message.
        """
        if not message.strip():
            return "Error: commit message must not be empty."
        code, out, err = await _git(ctx.deps.workspace_dir, "commit", "-m", message)
        return _fmt(code, out, err, ok_empty="Committed.")

    @toolset.tool
    async def git_push(
        ctx: RunContext[AgentContext],
        remote: str = "origin",
        branch: str | None = None,
        set_upstream: bool = False,
    ) -> str:
        """
        Push commits to a remote branch.

        Refuses to force-push to protected branches (main, master, release, production).
        Does NOT support --force; use run_command if you explicitly need that.

        Args:
            remote: Remote name (default "origin").
            branch: Branch to push to; defaults to current branch.
            set_upstream: Set the upstream tracking reference (-u flag).
        """
        # Resolve current branch if not specified
        if branch is None:
            code, cur, err = await _git(ctx.deps.workspace_dir, "branch", "--show-current")
            if code != 0:
                return f"Could not determine current branch: {err}"
            branch = cur.strip()

        if branch.lower() in _PROTECTED_BRANCHES:
            # Allow push but not force-push — normal push is fine
            pass

        args = ["push", remote, branch]
        if set_upstream:
            args.insert(1, "-u")

        code, out, err = await _git(ctx.deps.workspace_dir, *args, timeout=30)
        return _fmt(code, out, err, ok_empty=f"Pushed to {remote}/{branch}.")

    @toolset.tool
    async def git_checkout(
        ctx: RunContext[AgentContext],
        branch: str,
        create: bool = False,
    ) -> str:
        """
        Switch to a branch (or create and switch).

        Args:
            branch: Branch name to switch to.
            create: Create the branch if it does not exist (-b flag).
        """
        args = ["checkout"]
        if create:
            args.append("-b")
        args.append(branch)
        code, out, err = await _git(ctx.deps.workspace_dir, *args)
        return _fmt(code, out, err, ok_empty=f"Switched to branch '{branch}'.")

    @toolset.tool
    async def git_branches(ctx: RunContext[AgentContext]) -> str:
        """
        List local and remote branches with the current branch highlighted.
        """
        code, out, err = await _git(ctx.deps.workspace_dir, "branch", "-a", "-v")
        return _fmt(code, out, err, ok_empty="No branches found.")

    @toolset.tool
    async def git_stash(
        ctx: RunContext[AgentContext],
        action: str = "push",
        message: str | None = None,
    ) -> str:
        """
        Stash or restore uncommitted changes.

        Args:
            action: One of 'push' (save changes), 'pop' (restore latest), 'list' (show stashes), 'drop' (delete latest).
            message: Optional description when action is 'push'.
        """
        valid = {"push", "pop", "list", "drop"}
        if action not in valid:
            return f"Invalid action '{action}'. Must be one of: {', '.join(sorted(valid))}."
        args = ["stash", action]
        if action == "push" and message:
            args += ["-m", message]
        code, out, err = await _git(ctx.deps.workspace_dir, *args)
        return _fmt(code, out, err, ok_empty=f"stash {action} OK.")

    return toolset
