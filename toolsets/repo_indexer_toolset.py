from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from context import AgentContext, parse_github_repo_slug
from toolsets.memory_toolset import _SECRET_PATTERNS, SQLiteMemoryStore

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

MAX_MEMORY_ENTRY_CHARS = 7800
MAX_CATALOG_CHARS = 2600
DEFAULT_CLONE_TIMEOUT_SECONDS = 90.0
DEFAULT_LS_REMOTE_TIMEOUT_SECONDS = 25.0
DEFAULT_LLM_TIMEOUT_SECONDS = 60.0

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".idea",
        ".vscode",
        "coverage",
        "htmlcov",
        ".agent_memory",
    }
)

_DOC_PRIORITY_FILES: tuple[str, ...] = (
    "README.md",
    "README.rst",
    "README.txt",
    "AGENTS.MD",
    "AGENTS.md",
    "CLAUDE.md",
    "ARCHITECTURE.md",
    "DOCKERHUB.md",
)

_CONFIG_PRIORITY_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "package.json",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
    "Dockerfile",
    "requirements.txt",
    "Makefile",
)

_KEY_SOURCE_BASENAMES: tuple[str, ...] = (
    "main.py",
    "app.py",
    "server.py",
    "schema.py",
    "__init__.py",
    "context.py",
    "index.ts",
    "index.js",
    "App.tsx",
    "App.jsx",
)

_SHORTHAND_SLUG_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$")
_GITHUB_TREE_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)/tree/([^/?#]+)(?:/.*)?$"
)
_SAFE_URL_RE = re.compile(r"^(?:https?://[^\s]+|git@[A-Za-z0-9._-]+:[A-Za-z0-9_./-]+)$")
_KEY_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")
_JS_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|interface|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.MULTILINE,
)
_AUTO_INDEX_MARKER_RE = re.compile(
    r"<!--\s*auto-index-repos:start\s*-->(.*?)<!--\s*auto-index-repos:end\s*-->",
    re.DOTALL | re.IGNORECASE,
)
_AUTO_INDEX_HEADING_RE = re.compile(
    r"^#{2,6}\s+.*(?:repozitář|repositor).*index.*$",
    re.IGNORECASE,
)
_STORED_REV_LINE_RE = re.compile(
    r"^-\s*Revize:\s*větev\s+`([^`]*)`,\s*commit\s+`([^`]*)`,\s*tag\s+`([^`]*)`",
    re.MULTILINE,
)
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

RepoFetcher = Callable[[str, str | None, Path, str | None], Awaitable[dict[str, Any]]]
RemoteRefChecker = Callable[[Any, str | None], Awaitable[dict[str, Any] | None]]
SummaryGenerator = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


@dataclass(frozen=True)
class NormalizedRepoSpec:
    """Normalized repository reference parsed from user input."""

    raw_input: str
    clone_url: str
    display_url: str
    slug: str
    owner: str | None
    name: str
    branch: str | None = None
    github_slug: str | None = None

    @property
    def memory_key_prefix(self) -> str:
        safe = _KEY_SLUG_CLEAN_RE.sub("-", self.slug.lower().replace("/", ".")).strip(".-")
        safe = re.sub(r"\.{2,}", ".", safe)
        return f"repo.{safe[:85]}"


@dataclass
class RepoStaticAnalysis:
    """Structured deterministic analysis extracted from a cloned repository."""

    spec: NormalizedRepoSpec
    commit_sha: str | None = None
    commit_tag: str | None = None
    branch_name: str | None = None
    total_files: int = 0
    languages: dict[str, int] = field(default_factory=dict)
    directory_tree: str = ""
    frameworks: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    compose_services: list[str] = field(default_factory=list)
    entry_points: list[str] = field(default_factory=list)
    module_map: list[dict[str, Any]] = field(default_factory=list)
    doc_excerpts: dict[str, str] = field(default_factory=dict)
    config_excerpts: dict[str, str] = field(default_factory=dict)
    source_excerpts: dict[str, str] = field(default_factory=dict)

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "repo": self.spec.slug,
            "url": self.spec.display_url,
            "branch": self.branch_name or self.spec.branch,
            "commit": self.commit_sha,
            "tag": self.commit_tag,
            "total_files": self.total_files,
            "languages": self.languages,
            "frameworks": self.frameworks,
            "dependencies": self.dependencies[:40],
            "compose_services": self.compose_services,
            "entry_points": self.entry_points[:20],
            "directory_tree": self.directory_tree,
            "module_map": self.module_map[:80],
            "doc_excerpts": self.doc_excerpts,
            "config_excerpts": self.config_excerpts,
            "source_excerpts": self.source_excerpts,
        }


def scrub_secrets(text: str) -> str:
    """Redact tokens, API keys, and private key headers so memory storage never fails or leaks secrets."""
    cleaned = text
    for label, pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(f"[REDACTED:{label}]", cleaned)
    return cleaned


def _truncate_chars(text: str, max_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 24)].rstrip() + "\n... [truncated]"


def _natural_sort_key(value: str) -> list[tuple[int, Any]]:
    parts = re.split(r"(\d+)", value)
    return [(0, int(p)) if p.isdigit() else (1, p.lower()) for p in parts if p]


def parse_repo_urls_input(repo_urls: list[str] | str) -> list[str]:
    """Accept a list of URLs or newline/comma-separated text and return deduplicated entries."""
    raw_items = [repo_urls] if isinstance(repo_urls, str) else list(repo_urls)
    parsed: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        for line in str(item).splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            # Support markdown bullet prefixes like "- https://..." or "* owner/repo"
            stripped = re.sub(r"^[-*•]\s+", "", stripped).strip()
            for part in stripped.split(","):
                segment = part.strip()
                if not segment or segment.startswith("#"):
                    continue
                ws_parts = segment.split()
                if len(ws_parts) > 1 and all(("/" in tok or tok.startswith("git@")) for tok in ws_parts):
                    candidates = ws_parts
                else:
                    candidates = [segment]
                for token in candidates:
                    candidate = token.strip().strip("<>()[]\"'")
                    if not candidate or candidate.startswith("#"):
                        continue
                    if candidate not in seen:
                        seen.add(candidate)
                        parsed.append(candidate)
    return parsed


def extract_repo_urls_from_instructions(instructions_text: str) -> list[str]:
    """Extract default repository URLs configured for startup auto-indexing in instructions.md."""
    marker_match = _AUTO_INDEX_MARKER_RE.search(instructions_text)
    if marker_match:
        return parse_repo_urls_input(marker_match.group(1))

    # Fallback: scan under a heading like "## Výchozí repozitáře k indexaci"
    in_section = False
    section_lines: list[str] = []
    for line in instructions_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            if in_section:
                break
            if _AUTO_INDEX_HEADING_RE.match(stripped):
                in_section = True
            continue
        if in_section and any(prefix in stripped for prefix in ("https://", "http://", "git@")):
            section_lines.append(stripped)

    return parse_repo_urls_input("\n".join(section_lines))


def normalize_repo_url(raw_url: str, *, default_branch: str | None = None) -> NormalizedRepoSpec:
    """Validate and normalize a Git repository URL or GitHub 'owner/repo' shorthand."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("Repository URL must not be empty.")
    if cleaned.startswith("-"):
        raise ValueError(f"Invalid repository URL (must not start with '-'): {raw_url!r}")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Repository URL must not contain whitespace: {raw_url!r}")

    branch = default_branch.strip() if default_branch and default_branch.strip() else None

    # Shorthand "owner/repo"
    shorthand_match = _SHORTHAND_SLUG_RE.match(cleaned)
    if shorthand_match and "://" not in cleaned and not cleaned.startswith("git@"):
        owner, name = shorthand_match.group(1), shorthand_match.group(2)
        slug = f"{owner}/{name}"
        return NormalizedRepoSpec(
            raw_input=raw_url,
            clone_url=f"https://github.com/{slug}.git",
            display_url=f"https://github.com/{slug}",
            slug=slug,
            owner=owner,
            name=name,
            branch=branch,
            github_slug=slug,
        )

    # GitHub web tree URL: https://github.com/owner/repo/tree/branch
    tree_match = _GITHUB_TREE_URL_RE.match(cleaned)
    if tree_match:
        owner, name, url_branch = tree_match.group(1), tree_match.group(2), tree_match.group(3)
        slug = f"{owner}/{name}"
        return NormalizedRepoSpec(
            raw_input=raw_url,
            clone_url=f"https://github.com/{slug}.git",
            display_url=f"https://github.com/{slug}",
            slug=slug,
            owner=owner,
            name=name,
            branch=branch or url_branch,
            github_slug=slug,
        )

    if not _SAFE_URL_RE.match(cleaned):
        raise ValueError(
            f"Unsupported repository URL {raw_url!r}. Expected https://..., git@..., or 'owner/repo'."
        )

    # Strip embedded credentials from display_url
    github_slug = parse_github_repo_slug(cleaned)
    if github_slug:
        owner, name = github_slug.split("/", 1)
        return NormalizedRepoSpec(
            raw_input=raw_url,
            clone_url=f"https://github.com/{github_slug}.git" if cleaned.startswith("http") else cleaned,
            display_url=f"https://github.com/{github_slug}",
            slug=github_slug,
            owner=owner,
            name=name,
            branch=branch,
            github_slug=github_slug,
        )

    if cleaned.startswith("git@"):
        path_part = cleaned.split(":", 1)[1].rstrip("/")
        if path_part.endswith(".git"):
            path_part = path_part[:-4]
        parts = [p for p in path_part.split("/") if p]
        name = parts[-1] if parts else "repo"
        owner = parts[-2] if len(parts) >= 2 else None
        slug = f"{owner}/{name}" if owner else name
        return NormalizedRepoSpec(
            raw_input=raw_url,
            clone_url=cleaned,
            display_url=cleaned,
            slug=slug,
            owner=owner,
            name=name,
            branch=branch,
            github_slug=None,
        )

    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid HTTP repository URL: {raw_url!r}")

    path_clean = parsed.path.rstrip("/")
    if path_clean.endswith(".git"):
        path_clean = path_clean[:-4]
    parts = [p for p in path_clean.split("/") if p]
    if not parts:
        raise ValueError(f"Repository URL is missing a path: {raw_url!r}")
    name = parts[-1]
    owner = parts[-2] if len(parts) >= 2 else None
    slug = f"{owner}/{name}" if owner else name
    safe_netloc = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    display_url = f"{parsed.scheme}://{safe_netloc}{path_clean}"

    return NormalizedRepoSpec(
        raw_input=raw_url,
        clone_url=cleaned,
        display_url=display_url,
        slug=slug,
        owner=owner,
        name=name,
        branch=branch,
        github_slug=None,
    )


def _sanitize_error(message: str, token: str | None) -> str:
    cleaned = scrub_secrets(message)
    if token:
        cleaned = cleaned.replace(token, "[REDACTED]")
    return cleaned


def _git_auth_args(spec: NormalizedRepoSpec, github_token: str | None) -> list[str]:
    if github_token and spec.github_slug and spec.clone_url.startswith("https://github.com/"):
        raw_auth = base64.b64encode(f"x-access-token:{github_token}".encode("utf-8")).decode("ascii")
        return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {raw_auth}"]
    return []


def parse_ls_remote_output(
    stdout: str,
    *,
    requested_branch: str | None = None,
) -> dict[str, Any] | None:
    """Parse `git ls-remote --symref` output into commit SHA, branch, and matching HEAD tag."""
    resolved_branch: str | None = requested_branch
    refs: dict[str, str] = {}
    tag_targets: dict[str, str] = {}

    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("ref: "):
            parts = stripped.split("\t")
            if len(parts) == 2 and parts[1].strip() == "HEAD":
                target_ref = parts[0][5:].strip()
                if target_ref.startswith("refs/heads/") and not resolved_branch:
                    resolved_branch = target_ref[len("refs/heads/") :]
            continue

        parts = stripped.split("\t", 1)
        if len(parts) != 2:
            continue
        sha, ref_name = parts[0].strip(), parts[1].strip()
        if not _HEX_SHA_RE.match(sha):
            continue
        refs[ref_name] = sha.lower()

        if ref_name.startswith("refs/tags/"):
            tag_raw = ref_name[len("refs/tags/") :]
            if tag_raw.endswith("^{}"):
                tag_targets[tag_raw[:-3]] = sha.lower()
            else:
                tag_targets.setdefault(tag_raw, sha.lower())

    commit_sha: str | None = None
    if requested_branch:
        commit_sha = (
            refs.get(f"refs/heads/{requested_branch}")
            or refs.get(f"refs/tags/{requested_branch}^{{}}")
            or refs.get(f"refs/tags/{requested_branch}")
        )
    else:
        commit_sha = refs.get("HEAD")

    if not commit_sha:
        return None

    matching_tags = [t for t, target_sha in tag_targets.items() if target_sha == commit_sha]
    head_tag: str | None = None
    if matching_tags:
        matching_tags.sort(key=_natural_sort_key)
        head_tag = matching_tags[-1]

    return {
        "commit_sha": commit_sha,
        "commit_short": commit_sha[:12],
        "branch": resolved_branch,
        "tag": head_tag,
        "method": "git_ls_remote",
    }


async def _inspect_remote_via_git(
    spec: NormalizedRepoSpec,
    github_token: str | None,
    timeout_seconds: float = DEFAULT_LS_REMOTE_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None

    cmd: list[str] = [git_bin, *_git_auth_args(spec, github_token), "ls-remote", "--symref", "--", spec.clone_url]
    if spec.branch:
        cmd.extend([f"refs/heads/{spec.branch}", f"refs/tags/{spec.branch}", "refs/tags/*"])
    else:
        cmd.extend(["HEAD", "refs/tags/*"])

    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return None

    if proc.returncode != 0 or not raw_out:
        return None

    return parse_ls_remote_output(
        raw_out.decode("utf-8", errors="replace"),
        requested_branch=spec.branch,
    )


async def _inspect_remote_via_github_api(
    spec: NormalizedRepoSpec,
    github_token: str | None,
    timeout_seconds: float = DEFAULT_LS_REMOTE_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    if not spec.github_slug:
        return None

    import aiohttp

    ref = spec.branch or "HEAD"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gql-ai-agent-repo-indexer",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            f"https://api.github.com/repos/{spec.github_slug}/commits/{ref}",
            headers=headers,
        ) as resp:
            if resp.status >= 400:
                return None
            data = await resp.json(content_type=None)

        sha = str(data.get("sha") or "").strip().lower() if isinstance(data, dict) else ""
        if not _HEX_SHA_RE.match(sha):
            return None

        head_tag: str | None = None
        try:
            async with session.get(
                f"https://api.github.com/repos/{spec.github_slug}/tags?per_page=30",
                headers=headers,
            ) as tag_resp:
                if tag_resp.status == 200:
                    tags_data = await tag_resp.json(content_type=None)
                    if isinstance(tags_data, list):
                        matching = [
                            str(item.get("name") or "")
                            for item in tags_data
                            if isinstance(item, dict)
                            and isinstance(item.get("commit"), dict)
                            and str(item["commit"].get("sha") or "").strip().lower() == sha
                        ]
                        matching = [t for t in matching if t]
                        if matching:
                            matching.sort(key=_natural_sort_key)
                            head_tag = matching[-1]
        except Exception:
            pass

    return {
        "commit_sha": sha,
        "commit_short": sha[:12],
        "branch": spec.branch,
        "tag": head_tag,
        "method": "github_api",
    }


async def inspect_remote_repository_head(
    spec: NormalizedRepoSpec,
    github_token: str | None = None,
    timeout_seconds: float = DEFAULT_LS_REMOTE_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """Quickly inspect a repository's remote HEAD commit SHA and tag without cloning."""
    try:
        git_result = await _inspect_remote_via_git(spec, github_token, timeout_seconds=timeout_seconds)
        if git_result is not None:
            return git_result
    except Exception:
        pass

    if spec.github_slug:
        try:
            return await _inspect_remote_via_github_api(spec, github_token, timeout_seconds=timeout_seconds)
        except Exception:
            return None

    return None


async def _clone_via_git(
    spec: NormalizedRepoSpec,
    dest_dir: Path,
    github_token: str | None,
    timeout_seconds: float = DEFAULT_CLONE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    git_bin = shutil.which("git")
    if not git_bin:
        raise FileNotFoundError("git binary not found")

    cmd: list[str] = [git_bin, *_git_auth_args(spec, github_token), "clone", "--depth", "1", "--single-branch"]
    if spec.branch:
        cmd.extend(["--branch", spec.branch])
    cmd.extend(["--", spec.clone_url, str(dest_dir)])

    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        _, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise RuntimeError(f"git clone timed out after {timeout_seconds:.0f}s") from exc

    if proc.returncode != 0:
        err_text = raw_err.decode("utf-8", errors="replace").strip()
        raise RuntimeError(_sanitize_error(err_text or f"git clone exited with {proc.returncode}", github_token))

    commit_sha: str | None = None
    branch_name: str | None = spec.branch
    commit_tag: str | None = None
    try:
        rev_proc = await asyncio.create_subprocess_exec(
            git_bin,
            "-C",
            str(dest_dir),
            "rev-parse",
            "HEAD",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(rev_proc.communicate(), timeout=5.0)
        if rev_proc.returncode == 0 and out:
            commit_sha = out.decode("utf-8", errors="replace").strip().lower()

        br_proc = await asyncio.create_subprocess_exec(
            git_bin,
            "-C",
            str(dest_dir),
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        br_out, _ = await asyncio.wait_for(br_proc.communicate(), timeout=5.0)
        if br_proc.returncode == 0 and br_out:
            detected_branch = br_out.decode("utf-8", errors="replace").strip()
            if detected_branch and detected_branch != "HEAD":
                branch_name = detected_branch

        tag_proc = await asyncio.create_subprocess_exec(
            git_bin,
            "-C",
            str(dest_dir),
            "tag",
            "--points-at",
            "HEAD",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        tag_out, _ = await asyncio.wait_for(tag_proc.communicate(), timeout=5.0)
        if tag_proc.returncode == 0 and tag_out:
            tags = [t.strip() for t in tag_out.decode("utf-8", errors="replace").splitlines() if t.strip()]
            if tags:
                tags.sort(key=_natural_sort_key)
                commit_tag = tags[-1]
    except Exception:
        pass

    return {
        "method": "git",
        "commit_sha": commit_sha,
        "commit_tag": commit_tag,
        "branch": branch_name,
    }


def _safe_extract_tarball(tar_bytes: bytes, dest_dir: Path) -> None:
    """Safely extract a GitHub tarball into dest_dir while stripping the top-level archive folder."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        members = tf.getmembers()
        for member in members:
            # Skip symlinks/devices/special files for security
            if not (member.isfile() or member.isdir()):
                continue
            parts = Path(member.name).parts
            if len(parts) <= 1:
                continue
            rel_parts = parts[1:]
            if any(p in ("..", "") or p.startswith("/") for p in rel_parts):
                continue
            target = (dest_root / Path(*rel_parts)).resolve()
            if not target.is_relative_to(dest_root):
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is not None:
                    with extracted, target.open("wb") as out_f:
                        shutil.copyfileobj(extracted, out_f)


async def _download_github_tarball(
    spec: NormalizedRepoSpec,
    dest_dir: Path,
    github_token: str | None,
    timeout_seconds: float = DEFAULT_CLONE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Download and extract a GitHub repository archive via HTTPS when git is unavailable."""
    if not spec.github_slug:
        raise RuntimeError("Tarball fallback is only supported for GitHub repositories.")

    import aiohttp

    ref_suffix = f"/{spec.branch}" if spec.branch else ""
    api_url = f"https://api.github.com/repos/{spec.github_slug}/tarball{ref_suffix}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gql-ai-agent-repo-indexer",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(api_url, headers=headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                body_text = (await resp.text())[:300]
                raise RuntimeError(
                    _sanitize_error(f"GitHub tarball HTTP {resp.status}: {body_text}", github_token)
                )
            tar_bytes = await resp.read()
            etag = resp.headers.get("ETag")

    await asyncio.to_thread(_safe_extract_tarball, tar_bytes, dest_dir)
    return {
        "method": "github_tarball",
        "commit_sha": etag.strip('"')[:12] if etag else None,
        "commit_tag": None,
        "branch": spec.branch,
    }


async def fetch_repository(
    spec: NormalizedRepoSpec,
    dest_dir: Path,
    github_token: str | None = None,
    timeout_seconds: float = DEFAULT_CLONE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Acquire a repository snapshot via shallow git clone, falling back to GitHub tarball."""
    git_error: Exception | None = None
    if shutil.which("git"):
        try:
            return await _clone_via_git(spec, dest_dir, github_token, timeout_seconds=timeout_seconds)
        except Exception as exc:
            git_error = exc
            if dest_dir.exists():
                shutil.rmtree(dest_dir, ignore_errors=True)

    if spec.github_slug:
        try:
            return await _download_github_tarball(
                spec,
                dest_dir,
                github_token,
                timeout_seconds=timeout_seconds,
            )
        except Exception as tarball_exc:
            if git_error is not None:
                raise RuntimeError(
                    f"git clone failed ({git_error}); GitHub tarball fallback failed ({tarball_exc})"
                ) from tarball_exc
            raise

    if git_error is not None:
        raise git_error
    raise RuntimeError("git is not installed and tarball fallback is only available for GitHub URLs.")


def build_directory_tree(
    repo_dir: Path,
    *,
    max_depth: int = 4,
    max_entries: int = 160,
) -> tuple[str, int, dict[str, int]]:
    """Build a compact directory tree string along with total file count and extension histogram."""
    lines: list[str] = []
    total_files = 0
    ext_counts: dict[str, int] = {}
    shown_entries = 0
    truncated = False

    def _walk(current: Path, depth: int, prefix: str) -> None:
        nonlocal total_files, shown_entries, truncated
        try:
            children = sorted(
                current.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError:
            return

        filtered = [c for c in children if c.name not in _SKIP_DIRS]
        for idx, child in enumerate(filtered):
            is_dir = child.is_dir()
            if not is_dir:
                total_files += 1
                ext = child.suffix.lower() or "(no ext)"
                ext_counts[ext] = ext_counts.get(ext, 0) + 1

            if depth <= max_depth:
                if shown_entries < max_entries:
                    connector = "└── " if idx == len(filtered) - 1 else "├── "
                    label = f"{child.name}/" if is_dir else child.name
                    lines.append(f"{prefix}{connector}{label}")
                    shown_entries += 1
                else:
                    truncated = True

            if is_dir:
                child_prefix = prefix + ("    " if idx == len(filtered) - 1 else "│   ")
                _walk(child, depth + 1, child_prefix)

    _walk(repo_dir, 1, "")
    if truncated:
        lines.append(f"... (zobrazeno {shown_entries} položek z celkem {total_files} souborů)")

    top_exts = dict(sorted(ext_counts.items(), key=lambda kv: kv[1], reverse=True)[:10])
    return "\n".join(lines), total_files, top_exts


def _extract_python_symbols(file_path: Path) -> dict[str, Any] | None:
    """Parse a Python file via AST and extract docstring, classes (with bases), and top-level functions."""
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except Exception:
        return None

    classes: list[str] = []
    functions: list[str] = []
    decorators_found: set[str] = set()

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases: list[str] = []
            for base in node.bases:
                if isinstance(base, ast.Name):
                    bases.append(base.id)
                elif isinstance(base, ast.Attribute):
                    bases.append(base.attr)
            base_str = f"({', '.join(bases[:3])})" if bases else ""
            classes.append(f"{node.name}{base_str}")
            for dec in node.decorator_list:
                dec_name = ast.unparse(dec) if hasattr(ast, "unparse") else ""
                if "strawberry" in dec_name:
                    decorators_found.add("strawberry")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                functions.append(node.name)

    doc = (ast.get_docstring(tree) or "").strip().splitlines()
    doc_first_line = doc[0][:140] if doc else ""

    if not classes and not functions and not doc_first_line:
        return None

    info: dict[str, Any] = {}
    if doc_first_line:
        info["doc"] = doc_first_line
    if classes:
        info["classes"] = classes[:12]
    if functions:
        info["functions"] = functions[:12]
    if decorators_found:
        info["tags"] = sorted(decorators_found)
    return info


def _extract_js_symbols(file_path: Path) -> dict[str, Any] | None:
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")[:20000]
    except OSError:
        return None
    exports = list(dict.fromkeys(_JS_EXPORT_RE.findall(source)))[:15]
    if not exports:
        return None
    return {"exports": exports}


def _extract_compose_services_summary(compose_text: str) -> list[str]:
    """Extract concise service summaries (name + image/ports) from docker-compose YAML."""
    from toolsets.gql_auth import _parse_compose_services_fallback

    services = _parse_compose_services_fallback(compose_text)
    summaries: list[str] = []
    for name, cfg in services.items():
        parts = [name]
        image = cfg.get("image")
        ports = cfg.get("ports") or []
        if image:
            parts.append(f"image={image}")
        if ports:
            parts.append(f"ports={','.join(str(p).strip('\"\'') for p in ports[:3])}")
        summaries.append(" | ".join(parts))
    return summaries


def _detect_dependencies_and_frameworks(repo_dir: Path, all_rel_paths: list[str]) -> tuple[list[str], list[str]]:
    deps: list[str] = []
    frameworks: set[str] = set()

    pyproject = repo_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
            project_deps = (data.get("project") or {}).get("dependencies") or []
            for d in project_deps:
                deps.append(str(d))
            poetry_deps = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
            for k in poetry_deps:
                if k.lower() != "python":
                    deps.append(str(k))
        except Exception:
            pass

    req_file = repo_dir / "requirements.txt"
    if req_file.is_file():
        for line in req_file.read_text(encoding="utf-8", errors="replace").splitlines():
            clean = line.strip()
            if clean and not clean.startswith("#") and not clean.startswith("-"):
                deps.append(clean)

    pkg_json = repo_dir / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            for section in ("dependencies", "devDependencies"):
                for k in (pkg.get(section) or {}):
                    deps.append(str(k))
        except Exception:
            pass

    joined_deps = " ".join(deps).lower()
    joined_paths = " ".join(all_rel_paths).lower()

    checks = [
        ("gql_evolution", "dbdefinitions" in joined_paths and "graphtypedefinitions" in joined_paths),
        ("uoishelpers", "uoishelpers" in joined_deps),
        ("Strawberry GraphQL", "strawberry" in joined_deps),
        ("SQLAlchemy", "sqlalchemy" in joined_deps),
        ("FastAPI", "fastapi" in joined_deps),
        ("PydanticAI", "pydantic-ai" in joined_deps or "pydantic_ai" in joined_deps),
        ("Playwright", "playwright" in joined_deps),
        ("React", "react" in joined_deps),
        ("Next.js", "next" in joined_deps),
        ("Apollo Federation", "@apollo/gateway" in joined_deps or "apollo" in joined_deps),
        ("Docker Compose", "docker-compose" in joined_paths or "compose.yml" in joined_paths),
        ("GitHub Actions", ".github/workflows/" in joined_paths),
        ("pytest", "pytest" in joined_deps or "tests/" in joined_paths),
    ]
    for label, matched in checks:
        if matched:
            frameworks.add(label)

    # Deduplicate deps while preserving order
    unique_deps = list(dict.fromkeys(deps))
    return unique_deps, sorted(frameworks)


def analyze_repository_directory(
    repo_dir: Path,
    spec: NormalizedRepoSpec,
    *,
    commit_sha: str | None = None,
    commit_tag: str | None = None,
    branch_name: str | None = None,
    max_depth: int = 4,
) -> RepoStaticAnalysis:
    """Deterministically analyze a local repository directory (tree, stack, AST symbols, docs)."""
    tree_str, total_files, languages = build_directory_tree(repo_dir, max_depth=max_depth)

    all_rel_paths: list[str] = []
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for fname in sorted(files):
            rel = (Path(root) / fname).relative_to(repo_dir).as_posix()
            all_rel_paths.append(rel)

    dependencies, frameworks = _detect_dependencies_and_frameworks(repo_dir, all_rel_paths)

    doc_excerpts: dict[str, str] = {}
    for doc_name in _DOC_PRIORITY_FILES:
        doc_path = repo_dir / doc_name
        if doc_path.is_file():
            raw = doc_path.read_text(encoding="utf-8", errors="replace")
            doc_excerpts[doc_name] = _truncate_chars(scrub_secrets(raw), 3500)

    config_excerpts: dict[str, str] = {}
    compose_services: list[str] = []
    for cfg_name in _CONFIG_PRIORITY_FILES:
        cfg_path = repo_dir / cfg_name
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8", errors="replace")
            config_excerpts[cfg_name] = _truncate_chars(scrub_secrets(raw), 2000)
            if "compose" in cfg_name.lower():
                compose_services.extend(_extract_compose_services_summary(raw))

    entry_points: list[str] = []
    module_map: list[dict[str, Any]] = []
    source_excerpts: dict[str, str] = {}

    for rel in all_rel_paths:
        path = repo_dir / rel
        if path.name in _KEY_SOURCE_BASENAMES and path.stat().st_size < 200_000:
            entry_points.append(rel)
            if len(source_excerpts) < 6 and path.name != "__init__.py":
                raw = path.read_text(encoding="utf-8", errors="replace")
                source_excerpts[rel] = _truncate_chars(scrub_secrets(raw), 1800)

        if len(module_map) < 80:
            if path.suffix == ".py" and path.stat().st_size < 250_000:
                sym = _extract_python_symbols(path)
                if sym:
                    module_map.append({"path": rel, **sym})
            elif path.suffix in (".ts", ".tsx", ".js", ".jsx") and path.stat().st_size < 150_000:
                sym = _extract_js_symbols(path)
                if sym:
                    module_map.append({"path": rel, **sym})

    return RepoStaticAnalysis(
        spec=spec,
        commit_sha=commit_sha,
        commit_tag=commit_tag,
        branch_name=branch_name or spec.branch,
        total_files=total_files,
        languages=languages,
        directory_tree=tree_str,
        frameworks=frameworks,
        dependencies=dependencies,
        compose_services=list(dict.fromkeys(compose_services)),
        entry_points=entry_points,
        module_map=module_map,
        doc_excerpts=doc_excerpts,
        config_excerpts=config_excerpts,
        source_excerpts=source_excerpts,
    )


def _format_overview_revision_header(
    spec: NormalizedRepoSpec,
    *,
    branch: str | None,
    commit_sha: str | None,
    commit_tag: str | None,
) -> str:
    branch_label = (branch or "default").strip() or "default"
    sha_label = (commit_sha or "unknown").strip().lower() or "unknown"
    tag_label = (commit_tag or "none").strip() or "none"
    return (
        f"# {spec.slug} — Přehled, architektura a řešení\n"
        f"- URL: {spec.display_url}\n"
        f"- Revize: větev `{branch_label}`, commit `{sha_label}`, tag `{tag_label}`"
    )


def _ensure_overview_revision_header(
    overview_text: str,
    spec: NormalizedRepoSpec,
    *,
    branch: str | None,
    commit_sha: str | None,
    commit_tag: str | None,
) -> str:
    """Guarantee every stored repo overview begins with a canonical, machine-parseable revision header."""
    header = _format_overview_revision_header(
        spec,
        branch=branch,
        commit_sha=commit_sha,
        commit_tag=commit_tag,
    )
    body_lines = overview_text.strip().splitlines()
    # Strip duplicate title/URL/revision lines if already emitted at the top
    while body_lines:
        first = body_lines[0].strip()
        if not first:
            body_lines.pop(0)
            continue
        if (
            (first.startswith("# ") and spec.name.lower() in first.lower())
            or first.startswith("- URL:")
            or first.startswith("- Revize:")
            or first.startswith("- Větev / revize:")
        ):
            body_lines.pop(0)
            continue
        break

    body = "\n".join(body_lines).strip()
    combined = f"{header}\n{body}" if body else header
    return _truncate_chars(scrub_secrets(combined), MAX_MEMORY_ENTRY_CHARS)


def parse_stored_repo_revision(overview_content: str) -> dict[str, str | None]:
    """Extract stored branch, commit SHA, and tag from an indexed repository overview entry."""
    match = _STORED_REV_LINE_RE.search(overview_content)
    if match:
        raw_branch, raw_sha, raw_tag = (m.strip() for m in match.groups())
        return {
            "branch": None if raw_branch.lower() in ("", "default", "none", "-") else raw_branch,
            "commit_sha": raw_sha.lower() if _HEX_SHA_RE.match(raw_sha) else None,
            "tag": None if raw_tag.lower() in ("", "none", "-") else raw_tag,
        }

    # Backwards-compatible fallback for older entries: "- Větev / revize: main (6cb70cb)"
    legacy = re.search(
        r"^-\s*Větev\s*/\s*revize:\s*([^\s(]+)(?:\s*\(([0-9a-fA-F]{7,40})\))?",
        overview_content,
        re.MULTILINE,
    )
    if legacy:
        raw_branch = legacy.group(1).strip()
        raw_sha = (legacy.group(2) or "").strip().lower()
        return {
            "branch": None if raw_branch.lower() in ("", "default", "none", "-") else raw_branch,
            "commit_sha": raw_sha or None,
            "tag": None,
        }

    return {"branch": None, "commit_sha": None, "tag": None}


def get_indexed_repo_state(
    store: SQLiteMemoryStore,
    spec: NormalizedRepoSpec,
    *,
    subgraph_name: str,
    scope: str = "global",
) -> dict[str, Any] | None:
    """Return stored revision state for a repository only if both overview and structure exist."""
    prefix = spec.memory_key_prefix
    overview = store.get_by_key(f"{prefix}.overview", subgraph_name=subgraph_name, scope=scope)
    if overview is None:
        return None
    structure = store.get_by_key(f"{prefix}.structure", subgraph_name=subgraph_name, scope=scope)
    if structure is None:
        return None

    rev = parse_stored_repo_revision(str(overview.get("content") or ""))
    return {
        **rev,
        "updated_at": overview.get("updated_at"),
        "overview_id": overview.get("id"),
        "structure_id": structure.get("id"),
    }


def revisions_match(
    stored: dict[str, Any],
    remote: dict[str, Any],
    *,
    requested_branch: str | None = None,
) -> bool:
    """Check whether a stored repository revision matches the current remote HEAD commit & tag."""
    s_sha = str(stored.get("commit_sha") or "").strip().lower()
    r_sha = str(remote.get("commit_sha") or "").strip().lower()
    if not (s_sha and r_sha):
        return False

    sha_matches = s_sha == r_sha or (
        min(len(s_sha), len(r_sha)) >= 7 and (s_sha.startswith(r_sha) or r_sha.startswith(s_sha))
    )
    if not sha_matches:
        return False

    s_tag = (stored.get("tag") or "").strip() or None
    r_tag = (remote.get("tag") or "").strip() or None
    if s_tag != r_tag:
        return False

    if requested_branch:
        s_branch = (stored.get("branch") or "").strip() or None
        if s_branch and s_branch != requested_branch:
            return False

    return True


def build_deterministic_memory_payload(analysis: RepoStaticAnalysis) -> dict[str, Any]:
    """Create structured overview, structure, catalog one-liner, and tags without requiring an LLM."""
    spec = analysis.spec
    fw_str = ", ".join(analysis.frameworks) if analysis.frameworks else "obecný projekt"
    lang_str = ", ".join(f"{ext} ({cnt})" for ext, cnt in list(analysis.languages.items())[:5]) or "neznámé"

    # Extract concise description from README first non-heading paragraph if available
    readme_intro = ""
    for doc_name, content in analysis.doc_excerpts.items():
        if doc_name.lower().startswith("readme"):
            no_code = re.sub(r"```.*?```", "", content, flags=re.DOTALL)
            paragraphs = [p.strip() for p in re.split(r"\n\s*\n", no_code) if p.strip()]
            for para in paragraphs:
                if not para.startswith(("#", "![", "[![", "<", "```")) and len(para) >= 20:
                    readme_intro = " ".join(para.split())[:300]
                    break
            break

    one_liner = (
        f"{readme_intro[:160]}"
        if readme_intro
        else f"Repozitář {spec.slug} ({fw_str}; {analysis.total_files} souborů)."
    )

    overview_lines: list[str] = [
        f"- Technologie / stack: {fw_str}",
        f"- Soubory: {analysis.total_files} ({lang_str})",
    ]
    if readme_intro:
        overview_lines.append(f"\n## O co se jedná\n{readme_intro}")
    if analysis.compose_services:
        overview_lines.append("\n## Docker Compose služby")
        for svc in analysis.compose_services[:15]:
            overview_lines.append(f"- {svc}")
    if analysis.entry_points:
        overview_lines.append("\n## Klíčové vstupní body (kde začít)")
        for ep in analysis.entry_points[:15]:
            overview_lines.append(f"- `{ep}`")
    if analysis.dependencies:
        overview_lines.append("\n## Hlavní závislosti")
        overview_lines.append(", ".join(analysis.dependencies[:25]))

    overview = _ensure_overview_revision_header(
        "\n".join(overview_lines),
        spec,
        branch=analysis.branch_name,
        commit_sha=analysis.commit_sha,
        commit_tag=analysis.commit_tag,
    )

    structure_lines: list[str] = [
        f"# {spec.slug} — Struktura a mapa kódu",
        f"- URL: {spec.display_url}",
        "\n## Strom adresářů",
        analysis.directory_tree or "(prázdný repozitář)",
    ]
    if analysis.module_map:
        structure_lines.append("\n## Kde co hledat (moduly, třídy a funkce)")
        for mod in analysis.module_map[:50]:
            details: list[str] = []
            if mod.get("classes"):
                details.append("třídy: " + ", ".join(mod["classes"][:6]))
            if mod.get("functions"):
                details.append("funkce: " + ", ".join(mod["functions"][:6]))
            if mod.get("exports"):
                details.append("exports: " + ", ".join(mod["exports"][:6]))
            if mod.get("doc"):
                details.append(f"({mod['doc'][:90]})")
            structure_lines.append(f"- `{mod['path']}`: {'; '.join(details)}")

    tags = ["repo", spec.name.lower()]
    if spec.owner:
        tags.append(spec.owner.lower())
    for fw in analysis.frameworks:
        tags.append(re.sub(r"[^a-z0-9_.-]+", "_", fw.lower()).strip("_"))

    return {
        "one_liner": _truncate_chars(scrub_secrets(one_liner), 200),
        "overview": overview,
        "structure": _truncate_chars(scrub_secrets("\n".join(structure_lines)), MAX_MEMORY_ENTRY_CHARS),
        "tags": list(dict.fromkeys(t for t in tags if t))[:12],
    }


async def generate_llm_repo_summary(
    analysis_dict: dict[str, Any],
    *,
    ai_model: str | None = None,
    ai_base_url: str | None = None,
    ai_api_key: str | None = None,
    timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """Use the configured OpenAI-compatible LLM to synthesize architecture, solutions, and structure."""
    model = (ai_model or os.getenv("AI_MODEL") or "").strip()
    base_url = (ai_base_url or os.getenv("AI_BASE_URL") or "").strip().rstrip("/")
    api_key = (ai_api_key or os.getenv("AI_API_KEY") or "").strip()
    if not (model and base_url and api_key):
        return None

    import aiohttp

    system_prompt = (
        "Jsi softwarový architekt. Na základě statické analýzy repozitáře vytvoř přesný, hutný "
        "technický záznam pro dlouhodobou paměť AI agenta. Nikdy si nevymýšlej soubory ani symboly, "
        "které nejsou ve vstupu. Nikdy nevkládej hesla, tokeny ani API klíče.\n"
        "Vrať POUZE validní JSON objekt s klíči:\n"
        '- "one_liner": stručný 1-větý popis účelu repozitáře v češtině (max 140 znaků),\n'
        '- "overview": Markdown (max 6500 znaků) se sekcemi: O co se jedná, Jak to funguje & architektura, '
        "Klíčová řešení a konvence, Kde co hledat (konkrétní cesty a symboly),\n"
        '- "structure": Markdown (max 6500 znaků) s přehledným anotovaným stromem složek a mapou modulů/tříd/funkcí,\n'
        '- "tags": pole 4-10 krátkých lowercase tagů pro full-text vyhledávání.'
    )

    user_payload = json.dumps(analysis_dict, ensure_ascii=False)
    if len(user_payload) > 28000:
        user_payload = user_payload[:28000] + "\n... [truncated]"

    url = f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Analyzuj tento repozitář:\n{user_payload}"},
        ],
    }

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=body, headers=headers) as resp:
            if resp.status >= 400:
                return None
            data = await resp.json(content_type=None)

    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        return None
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        return None

    # Strip optional markdown code fences around JSON
    raw_json = content.strip()
    fence_match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw_json, re.DOTALL | re.IGNORECASE)
    if fence_match:
        raw_json = fence_match.group(1).strip()

    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        # Try extracting first {...} block
        start = raw_json.find("{")
        end = raw_json.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            parsed = json.loads(raw_json[start : end + 1])
        except json.JSONDecodeError:
            return None

    if not isinstance(parsed, dict):
        return None

    overview = parsed.get("overview")
    structure = parsed.get("structure")
    one_liner = parsed.get("one_liner")
    if not (isinstance(overview, str) and overview.strip() and isinstance(structure, str) and structure.strip()):
        return None

    tags = parsed.get("tags")
    norm_tags = [str(t).strip().lower() for t in tags] if isinstance(tags, list) else []

    return {
        "one_liner": _truncate_chars(scrub_secrets(str(one_liner or "")), 200),
        "overview": _truncate_chars(scrub_secrets(overview), MAX_MEMORY_ENTRY_CHARS),
        "structure": _truncate_chars(scrub_secrets(structure), MAX_MEMORY_ENTRY_CHARS),
        "tags": list(dict.fromkeys(["repo", *norm_tags]))[:12],
    }


def _update_repo_catalog(
    store: SQLiteMemoryStore,
    *,
    subgraph_name: str,
    scope: str,
    entries: list[tuple[NormalizedRepoSpec, str, str | None, str | None]],
) -> dict[str, Any]:
    """Maintain a single compact pinned `repos.catalog` entry summarizing all indexed repos."""
    catalog_key = "repos.catalog"
    existing_lines: dict[str, str] = {}

    existing_catalog = store.get_by_key(catalog_key, subgraph_name=subgraph_name, scope=scope)
    if existing_catalog is not None:
        for line in str(existing_catalog.get("content") or "").splitlines():
            m = re.match(r"^- `([^`]+)`", line.strip())
            if m:
                existing_lines[m.group(1)] = line.strip()

    for spec, one_liner, commit_sha, commit_tag in entries:
        prefix = spec.memory_key_prefix
        clean_one_liner = " ".join(scrub_secrets(one_liner).split())[:130]
        rev_parts: list[str] = []
        if commit_sha:
            rev_parts.append(f"`{commit_sha[:7]}`")
        if commit_tag:
            rev_parts.append(f"tag `{commit_tag}`")
        rev_suffix = f" ({', '.join(rev_parts)})" if rev_parts else ""
        existing_lines[spec.slug] = (
            f"- `{spec.slug}`{rev_suffix}: {clean_one_liner} "
            f"[`{prefix}.overview`, `{prefix}.structure`]"
        )

    header = (
        "Indexované repozitáře (detaily architektury a struktury najdeš přes `memory_recall` "
        "podle názvu repa nebo uvedených klíčů):"
    )
    catalog_lines = [header, *[existing_lines[k] for k in sorted(existing_lines)]]
    catalog_text = _truncate_chars("\n".join(catalog_lines), MAX_CATALOG_CHARS)

    return store.remember(
        catalog_text,
        subgraph_name=subgraph_name,
        scope=scope,
        category="architecture",
        key=catalog_key,
        tags=["repo", "catalog", "index"],
        pinned=True,
    )


async def run_index_repositories(
    deps: AgentContext,
    repo_urls: list[str] | str,
    *,
    scope: str = "global",
    branch: str | None = None,
    use_llm_summary: bool = True,
    max_depth: int = 4,
    force: bool = False,
    fetcher: RepoFetcher | None = None,
    remote_ref_checker: RemoteRefChecker | None = None,
    summary_generator: SummaryGenerator | None = None,
    progress_callback: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
) -> str:
    """Clone/download, analyze, and persist structure/architecture knowledge for repositories."""
    store = getattr(deps, "memory_store", None)
    if store is None:
        return "Repository indexing error: Persistent memory store is not enabled."

    urls = parse_repo_urls_input(repo_urls)
    if not urls:
        return "Repository indexing error: No repository URLs provided."

    github_token = getattr(deps, "github_token", None) or os.getenv("GITHUB_TOKEN") or None
    safe_depth = max(1, min(int(max_depth), 6))

    results: list[dict[str, Any]] = []
    catalog_updates: list[tuple[NormalizedRepoSpec, str, str | None, str | None]] = []

    def _emit(message: str) -> None:
        if progress_callback is not None:
            try:
                progress_callback(message)
            except Exception:
                pass

    for raw_url in urls:
        if stop_event is not None and stop_event.is_set():
            break

        try:
            spec = normalize_repo_url(raw_url, default_branch=branch)
        except ValueError as exc:
            results.append({"input": raw_url, "status": "error", "error": str(exc)})
            _emit(f"{raw_url}: invalid URL ({exc})")
            continue

        remote_head: dict[str, Any] | None = None
        if not force:
            stored_state = await asyncio.to_thread(
                get_indexed_repo_state,
                store,
                spec,
                subgraph_name=deps.subgraph_name,
                scope=scope,
            )
            if stored_state and stored_state.get("commit_sha"):
                try:
                    if remote_ref_checker is not None:
                        remote_head = await remote_ref_checker(spec, github_token)
                    elif fetcher is None:
                        remote_head = await inspect_remote_repository_head(spec, github_token=github_token)
                except Exception:
                    remote_head = None

                if remote_head and revisions_match(
                    stored_state,
                    remote_head,
                    requested_branch=spec.branch,
                ):
                    sha = remote_head.get("commit_sha") or stored_state.get("commit_sha")
                    tag = remote_head.get("tag")
                    br = remote_head.get("branch") or stored_state.get("branch")
                    results.append(
                        {
                            "repo": spec.slug,
                            "url": spec.display_url,
                            "status": "skipped",
                            "reason": "up_to_date",
                            "branch": br,
                            "commit_sha": sha,
                            "commit_tag": tag,
                        }
                    )
                    tag_info = f", tag {tag}" if tag else ""
                    _emit(f"{spec.slug}: up-to-date ({str(sha)[:7]}{tag_info}) — skipped")
                    continue

        with tempfile.TemporaryDirectory(prefix="gql_agent_repo_") as tmp:
            repo_dir = Path(tmp) / "repo"
            try:
                if fetcher is not None:
                    fetch_meta = await fetcher(spec.clone_url, spec.branch, repo_dir, github_token)
                else:
                    fetch_meta = await fetch_repository(spec, repo_dir, github_token=github_token)

                meta_dict = fetch_meta if isinstance(fetch_meta, dict) else {}
                resolved_commit_sha = meta_dict.get("commit_sha") or (
                    remote_head.get("commit_sha") if remote_head else None
                )
                resolved_commit_tag = meta_dict.get("commit_tag") or (
                    remote_head.get("tag") if remote_head else None
                )
                resolved_branch = (
                    meta_dict.get("branch")
                    or (remote_head.get("branch") if remote_head else None)
                    or spec.branch
                )

                analysis = await asyncio.to_thread(
                    analyze_repository_directory,
                    repo_dir,
                    spec,
                    commit_sha=resolved_commit_sha,
                    commit_tag=resolved_commit_tag,
                    branch_name=resolved_branch,
                    max_depth=safe_depth,
                )

                deterministic = build_deterministic_memory_payload(analysis)
                summary_mode = "static"
                payload = deterministic

                if use_llm_summary:
                    llm_result: dict[str, Any] | None = None
                    try:
                        if summary_generator is not None:
                            llm_result = await summary_generator(analysis.to_prompt_dict())
                        else:
                            llm_result = await generate_llm_repo_summary(analysis.to_prompt_dict())
                    except Exception:
                        llm_result = None

                    if llm_result:
                        summary_mode = "llm"
                        payload = {
                            "one_liner": llm_result.get("one_liner") or deterministic["one_liner"],
                            "overview": _ensure_overview_revision_header(
                                llm_result["overview"],
                                spec,
                                branch=analysis.branch_name,
                                commit_sha=analysis.commit_sha,
                                commit_tag=analysis.commit_tag,
                            ),
                            "structure": llm_result["structure"],
                            "tags": list(
                                dict.fromkeys([*deterministic["tags"], *(llm_result.get("tags") or [])])
                            )[:15],
                        }

                key_prefix = spec.memory_key_prefix
                overview_key = f"{key_prefix}.overview"
                structure_key = f"{key_prefix}.structure"

                if stop_event is not None and stop_event.is_set():
                    break

                ov_saved = await asyncio.to_thread(
                    store.remember,
                    payload["overview"],
                    subgraph_name=deps.subgraph_name,
                    scope=scope,
                    category="architecture",
                    key=overview_key,
                    tags=[*payload["tags"], "overview"],
                    pinned=False,
                )
                st_saved = await asyncio.to_thread(
                    store.remember,
                    payload["structure"],
                    subgraph_name=deps.subgraph_name,
                    scope=scope,
                    category="architecture",
                    key=structure_key,
                    tags=[*payload["tags"], "structure"],
                    pinned=False,
                )

                catalog_updates.append((spec, payload["one_liner"], analysis.commit_sha, analysis.commit_tag))
                results.append(
                    {
                        "repo": spec.slug,
                        "url": spec.display_url,
                        "status": "ok",
                        "branch": analysis.branch_name,
                        "commit_sha": analysis.commit_sha,
                        "commit_tag": analysis.commit_tag,
                        "fetch_method": meta_dict.get("method", "custom"),
                        "summary_mode": summary_mode,
                        "files_analyzed": analysis.total_files,
                        "frameworks": analysis.frameworks,
                        "memory_keys": [overview_key, structure_key],
                        "actions": [ov_saved["action"], st_saved["action"]],
                        "one_liner": payload["one_liner"],
                    }
                )
                sha_short = str(analysis.commit_sha)[:7] if analysis.commit_sha else "unknown"
                tag_info = f", tag {analysis.commit_tag}" if analysis.commit_tag else ""
                _emit(
                    f"{spec.slug}: indexed ({sha_short}{tag_info}, {analysis.total_files} files, {summary_mode})"
                )
            except Exception as exc:
                sanitized_err = _sanitize_error(str(exc), github_token)
                results.append(
                    {
                        "repo": spec.slug,
                        "url": spec.display_url,
                        "status": "error",
                        "error": sanitized_err,
                    }
                )
                _emit(f"{spec.slug}: error ({sanitized_err})")

    catalog_status: str | None = None
    if catalog_updates and not (stop_event is not None and stop_event.is_set()):
        try:
            cat_saved = await asyncio.to_thread(
                _update_repo_catalog,
                store,
                subgraph_name=deps.subgraph_name,
                scope=scope,
                entries=catalog_updates,
            )
            catalog_status = f"repos.catalog ({cat_saved['action']}, pinned)"
        except Exception as exc:
            catalog_status = f"catalog update failed: {exc}"

    ok_count = sum(1 for r in results if r["status"] == "ok")
    skipped_count = sum(1 for r in results if r["status"] == "skipped")
    failed_count = sum(1 for r in results if r["status"] == "error")
    report = {
        "indexed": ok_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "scope": scope,
        "catalog": catalog_status,
        "results": results,
    }
    return json.dumps(report, ensure_ascii=False, indent=2)


def create_repo_indexer_toolset(allow_write: bool = True) -> FunctionToolset[AgentContext]:
    """Toolset for crawling/analyzing external Git repositories and saving knowledge into SQLite memory."""
    toolset = FunctionToolset[AgentContext]()

    if allow_write:

        @toolset.tool
        async def index_repositories(
            ctx: RunContext[AgentContext],
            repo_urls: list[str],
            scope: str = "global",
            branch: str | None = None,
            use_llm_summary: bool = True,
            max_depth: int = 4,
            force: bool = False,
        ) -> str:
            """
            Clone/download one or more Git repositories, inspect their directory structure,
            architecture, frameworks, modules/classes/functions, and documentation, and save
            structured knowledge into persistent SQLite memory.

            Automatically checks each repository's remote HEAD commit SHA and tag against the
            version already stored in memory and skips unchanged repositories (unless `force=True`).

            For each indexed repository, saves two detailed entries (`repo.<owner>.<name>.overview`
            with revision metadata and `repo.<owner>.<name>.structure`) plus updates the pinned
            `repos.catalog` index so future conversations know which repositories are indexed and
            can look up details via `memory_recall`.

            Args:
                repo_urls: List of Git repository URLs (HTTPS, git@..., GitHub `/tree/branch`, or `owner/repo` shorthand).
                scope: Memory scope: 'global' (recommended, shared across all projects) or 'subgraph'.
                branch: Optional branch or tag name to inspect instead of the repository's default branch.
                use_llm_summary: If True (default), synthesize rich architecture/solution summaries with the LLM (falls back to static analysis on error).
                max_depth: Maximum folder depth included in the directory tree (1-6, default 4).
                force: If True, re-index repositories even when the remote commit SHA and tag match what is already stored in memory.
            """
            return await run_index_repositories(
                ctx.deps,
                repo_urls=repo_urls,
                scope=scope,
                branch=branch,
                use_llm_summary=use_llm_summary,
                max_depth=max_depth,
                force=force,
            )

    return toolset
