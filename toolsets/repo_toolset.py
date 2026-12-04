from __future__ import annotations

from pathlib import Path
from typing import Any

from context import AgentContext

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".idea",
}


def _resolve_within_workspace(workspace_dir: Path, relative_path: str) -> Path:
    root = workspace_dir.resolve()
    target = (root / relative_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path '{relative_path}' escapes workspace root.") from exc
    return target


def create_repo_toolset() -> FunctionToolset[AgentContext]:
    """Read-only tools for inspecting a project workspace."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def list_workspace_files(
        ctx: RunContext[AgentContext],
        subpath: str = ".",
        max_entries: int = 200,
    ) -> str:
        """
        List files inside the configured project workspace.

        Args:
            subpath: Relative directory path inside the workspace.
            max_entries: Maximum number of file paths to return.
        """
        try:
            target = _resolve_within_workspace(ctx.deps.workspace_dir, subpath)
        except ValueError as exc:
            return str(exc)

        if not target.exists():
            return f"Directory not found: {subpath}"
        if not target.is_dir():
            return f"Not a directory: {subpath}"

        root = ctx.deps.workspace_dir.resolve()
        results: list[str] = []
        for path in sorted(target.rglob("*")):
            if any(part in IGNORED_DIRS for part in path.parts):
                continue
            if path.is_file():
                results.append(str(path.relative_to(root)))
                if len(results) >= max_entries:
                    results.append(f"... truncated at {max_entries} entries")
                    break

        if not results:
            return f"No files found under '{subpath}'."
        return "\n".join(results)

    @toolset.tool
    async def read_workspace_file(
        ctx: RunContext[AgentContext],
        relative_path: str,
        start_line: int = 1,
        end_line: int = 200,
    ) -> str:
        """
        Read a line range from a text file in the project workspace.

        Args:
            relative_path: Path relative to workspace root.
            start_line: 1-indexed first line to read.
            end_line: 1-indexed last line to read (inclusive).
        """
        if start_line < 1 or end_line < start_line:
            return "Invalid line range: start_line must be >= 1 and end_line >= start_line."

        try:
            target = _resolve_within_workspace(ctx.deps.workspace_dir, relative_path)
        except ValueError as exc:
            return str(exc)

        if not target.exists() or not target.is_file():
            return f"File not found: {relative_path}"

        try:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"Could not read '{relative_path}': {exc}"

        slice_lines = lines[start_line - 1 : end_line]
        numbered = [f"{idx}: {line}" for idx, line in enumerate(slice_lines, start=start_line)]
        return "\n".join(numbered) if numbered else "(empty range)"

    @toolset.tool
    async def search_workspace(
        ctx: RunContext[AgentContext],
        query: str,
        subpath: str = ".",
        max_matches: int = 50,
    ) -> str:
        """
        Search for a case-insensitive substring across text files in the workspace.

        Args:
            query: Substring to search for.
            subpath: Relative directory path inside the workspace.
            max_matches: Maximum matching lines to return.
        """
        if not query:
            return "Query must not be empty."

        try:
            target = _resolve_within_workspace(ctx.deps.workspace_dir, subpath)
        except ValueError as exc:
            return str(exc)

        if not target.exists() or not target.is_dir():
            return f"Directory not found: {subpath}"

        root = ctx.deps.workspace_dir.resolve()
        needle = query.lower()
        matches: list[str] = []

        for path in sorted(target.rglob("*")):
            if any(part in IGNORED_DIRS for part in path.parts) or not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue

            rel = path.relative_to(root)
            for lineno, line in enumerate(content.splitlines(), start=1):
                if needle in line.lower():
                    matches.append(f"{rel}:{lineno}: {line.strip()}")
                    if len(matches) >= max_matches:
                        matches.append(f"... truncated at {max_matches} matches")
                        return "\n".join(matches)

        return "\n".join(matches) if matches else f"No matches for '{query}'."

    return toolset
