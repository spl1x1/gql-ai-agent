from __future__ import annotations

import fnmatch
import re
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

PROTECTED_WRITE_SEGMENTS = {".git"}


def _resolve_within_workspace(workspace_dir: Path, relative_path: str) -> Path:
    root = workspace_dir.resolve()
    target = (root / relative_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path '{relative_path}' escapes workspace root.") from exc
    return target


def _resolve_writable_file(workspace_dir: Path, relative_path: str) -> Path:
    root = workspace_dir.resolve()
    target = _resolve_within_workspace(root, relative_path)
    if target == root:
        raise ValueError("Cannot modify workspace root directory as a file.")
    rel_parts = target.relative_to(root).parts
    if any(part in PROTECTED_WRITE_SEGMENTS for part in rel_parts):
        raise ValueError(f"Refusing to modify protected path '{relative_path}'.")
    return target


def write_file_in_workspace(
    workspace_dir: Path,
    relative_path: str,
    content: str,
    create_parents: bool = True,
) -> str:
    """Create or overwrite a text file inside the workspace."""
    target = _resolve_writable_file(workspace_dir, relative_path)
    if target.exists() and target.is_dir():
        raise IsADirectoryError(f"Path is a directory: {relative_path}")
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    elif not target.parent.exists():
        raise FileNotFoundError(f"Parent directory does not exist: {target.parent}")

    existed = target.exists()
    target.write_text(content, encoding="utf-8")
    action = "Updated" if existed else "Created"
    line_count = len(content.splitlines())
    return f"{action} '{relative_path}' ({len(content.encode('utf-8'))} bytes, {line_count} lines)."


def edit_file_in_workspace(
    workspace_dir: Path,
    relative_path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    """Replace an exact substring inside an existing text file in the workspace."""
    if not old_text:
        raise ValueError("old_text must not be empty.")

    target = _resolve_writable_file(workspace_dir, relative_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {relative_path}")

    original = target.read_text(encoding="utf-8")
    occurrences = original.count(old_text)
    if occurrences == 0:
        raise ValueError(f"old_text was not found in '{relative_path}'.")
    if occurrences > 1 and not replace_all:
        raise ValueError(
            f"old_text matched {occurrences} times in '{relative_path}'. "
            "Provide more surrounding context or set replace_all=True."
        )

    if replace_all:
        updated = original.replace(old_text, new_text)
        replaced = occurrences
    else:
        updated = original.replace(old_text, new_text, 1)
        replaced = 1

    target.write_text(updated, encoding="utf-8")
    return f"Edited '{relative_path}': replaced {replaced} occurrence(s)."


def delete_file_in_workspace(workspace_dir: Path, relative_path: str) -> str:
    """Delete a single file inside the workspace."""
    target = _resolve_writable_file(workspace_dir, relative_path)
    if not target.exists():
        raise FileNotFoundError(f"File not found: {relative_path}")
    if target.is_dir():
        raise IsADirectoryError(f"Refusing to delete directory: {relative_path}")
    target.unlink()
    return f"Deleted '{relative_path}'."


def create_repo_toolset(allow_write: bool = True) -> FunctionToolset[AgentContext]:
    """Tools for inspecting and (optionally) editing files in a project workspace."""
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

    @toolset.tool
    async def grep_workspace(
        ctx: RunContext[AgentContext],
        pattern: str,
        subpath: str = ".",
        file_glob: str | None = None,
        context_lines: int = 0,
        max_matches: int = 60,
        ignore_case: bool = True,
        multiline: bool = False,
        dotall: bool = False,
    ) -> str:
        """
        Search file contents in the workspace using a regular expression pattern.

        More powerful than search_workspace: supports full regex, file type filtering,
        context lines, and multiline/dotall modes for matching across line boundaries.

        Args:
            pattern: Python regular expression to match against file contents.
            subpath: Relative directory to search in.
            file_glob: Optional glob to restrict file types, e.g. "*.py", "*.md".
            context_lines: Number of lines to show before and after each match.
            max_matches: Maximum number of match results to return.
            ignore_case: Whether the regex is case-insensitive (default True).
            multiline: Enable re.MULTILINE so ^ and $ match at line boundaries.
            dotall: Enable re.DOTALL so . matches newlines (useful for multi-line class/function patterns).
        """
        if not pattern:
            return "Pattern must not be empty."

        try:
            flags = 0
            if ignore_case:
                flags |= re.IGNORECASE
            if multiline:
                flags |= re.MULTILINE
            if dotall:
                flags |= re.DOTALL
            regex = re.compile(pattern, flags)
        except re.error as exc:
            return f"Invalid regex: {exc}"

        try:
            target = _resolve_within_workspace(ctx.deps.workspace_dir, subpath)
        except ValueError as exc:
            return str(exc)
        if not target.exists() or not target.is_dir():
            return f"Directory not found: {subpath}"

        root = ctx.deps.workspace_dir.resolve()
        results: list[str] = []
        match_count = 0

        for path in sorted(target.rglob("*")):
            if any(part in IGNORED_DIRS for part in path.parts) or not path.is_file():
                continue
            if file_glob and not fnmatch.fnmatch(path.name, file_glob):
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            lines = content.splitlines()
            rel = str(path.relative_to(root))
            prev_end = -1

            for lineno, line in enumerate(lines):
                if not regex.search(line):
                    continue
                match_count += 1

                start = max(0, lineno - context_lines)
                end = min(len(lines), lineno + context_lines + 1)

                if start > prev_end + 1 and prev_end >= 0:
                    results.append("--")
                prev_end = end - 1

                for i in range(start, end):
                    sep = ":" if i == lineno else "-"
                    results.append(f"{rel}:{i + 1}{sep} {lines[i]}")

                if match_count >= max_matches:
                    results.append(f"... truncated at {max_matches} matches")
                    return "\n".join(results)

        return "\n".join(results) if results else f"No matches for pattern '{pattern}'."

    @toolset.tool
    async def find_workspace_files(
        ctx: RunContext[AgentContext],
        name_pattern: str,
        subpath: str = ".",
        max_results: int = 100,
    ) -> str:
        """
        Find files in the workspace whose names match a glob pattern.

        Args:
            name_pattern: Glob pattern for the file name, e.g. "*.py", "test_*.py", "models.py".
            subpath: Relative directory to search in.
            max_results: Maximum number of file paths to return.
        """
        try:
            target = _resolve_within_workspace(ctx.deps.workspace_dir, subpath)
        except ValueError as exc:
            return str(exc)
        if not target.exists() or not target.is_dir():
            return f"Directory not found: {subpath}"

        root = ctx.deps.workspace_dir.resolve()
        results: list[str] = []

        for path in sorted(target.rglob("*")):
            if any(part in IGNORED_DIRS for part in path.parts) or not path.is_file():
                continue
            if fnmatch.fnmatch(path.name, name_pattern):
                results.append(str(path.relative_to(root)))
                if len(results) >= max_results:
                    results.append(f"... truncated at {max_results} results")
                    break

        return "\n".join(results) if results else f"No files matching '{name_pattern}'."

    @toolset.tool
    async def show_workspace_diff(
        ctx: RunContext[AgentContext],
        relative_path: str | None = None,
        staged: bool = False,
        max_lines: int = 300,
    ) -> str:
        """
        Show the git diff for the workspace or a specific file.

        Useful for reviewing changes before committing or verifying that an edit
        produced the expected result.

        Args:
            relative_path: Optional file path relative to workspace root to diff.
                           Omit to diff the entire working tree.
            staged: Show staged (--cached) diff instead of unstaged changes.
            max_lines: Maximum number of diff lines to return.
        """
        import asyncio as _asyncio
        import sys as _sys

        root = ctx.deps.workspace_dir.resolve()
        cmd = ["git", "diff"]
        if staged:
            cmd.append("--cached")
        if relative_path:
            try:
                target = _resolve_within_workspace(root, relative_path)
                cmd += ["--", str(target)]
            except ValueError as exc:
                return str(exc)

        try:
            if _sys.platform == "win32":
                proc = await _asyncio.create_subprocess_shell(
                    " ".join(cmd),
                    stdout=_asyncio.subprocess.PIPE,
                    stderr=_asyncio.subprocess.PIPE,
                    cwd=str(root),
                )
            else:
                proc = await _asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=_asyncio.subprocess.PIPE,
                    stderr=_asyncio.subprocess.PIPE,
                    cwd=str(root),
                )
            raw_out, raw_err = await _asyncio.wait_for(proc.communicate(), timeout=15)
        except _asyncio.TimeoutError:
            return "git diff timed out."
        except FileNotFoundError:
            return "git not found — is it installed and on PATH?"

        stderr = raw_err.decode("utf-8", errors="replace").strip() if raw_err else ""
        output = raw_out.decode("utf-8", errors="replace") if raw_out else ""

        if proc.returncode != 0 and not output:
            return f"git diff failed (exit {proc.returncode}): {stderr}"
        if not output.strip():
            return "No changes." + (f" (staged={staged})" if staged else "")

        lines = output.splitlines()
        if len(lines) > max_lines:
            truncated = len(lines) - max_lines
            lines = lines[:max_lines]
            lines.append(f"... [{truncated} more lines truncated]")
        return "\n".join(lines)

    if allow_write:

        @toolset.tool
        async def write_workspace_file(
            ctx: RunContext[AgentContext],
            relative_path: str,
            content: str,
            create_parents: bool = True,
        ) -> str:
            """
            Create a new file or completely overwrite an existing text file in the workspace.

            Prefer edit_workspace_file for small targeted edits to existing files.

            Args:
                relative_path: File path relative to workspace root.
                content: Complete UTF-8 text content to write.
                create_parents: Whether to automatically create missing parent directories.
            """
            try:
                return write_file_in_workspace(
                    ctx.deps.workspace_dir,
                    relative_path,
                    content,
                    create_parents=create_parents,
                )
            except (ValueError, OSError) as exc:
                return f"Write error: {exc}"

        @toolset.tool
        async def edit_workspace_file(
            ctx: RunContext[AgentContext],
            relative_path: str,
            old_text: str,
            new_text: str,
            replace_all: bool = False,
        ) -> str:
            """
            Edit an existing text file in the workspace by replacing exact text.

            Always inspect the file with read_workspace_file before editing.
            When replace_all is False, old_text must match exactly once.

            Args:
                relative_path: File path relative to workspace root.
                old_text: Exact text snippet to replace.
                new_text: Replacement text.
                replace_all: Replace all occurrences if True, otherwise require a unique match.
            """
            try:
                return edit_file_in_workspace(
                    ctx.deps.workspace_dir,
                    relative_path,
                    old_text,
                    new_text,
                    replace_all=replace_all,
                )
            except (ValueError, OSError) as exc:
                return f"Edit error: {exc}"

        @toolset.tool
        async def delete_workspace_file(
            ctx: RunContext[AgentContext],
            relative_path: str,
        ) -> str:
            """
            Delete a single file from the workspace (directories and .git are protected).

            Args:
                relative_path: File path relative to workspace root.
            """
            try:
                return delete_file_in_workspace(ctx.deps.workspace_dir, relative_path)
            except (ValueError, OSError) as exc:
                return f"Delete error: {exc}"

    return toolset
