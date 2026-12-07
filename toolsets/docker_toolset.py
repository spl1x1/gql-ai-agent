from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from context import AgentContext, is_running_in_docker
from toolsets.repo_toolset import _resolve_within_workspace

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

_DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_DOCKER_SINCE_RE = re.compile(r"^[A-Za-z0-9T:._+-]{1,64}$")
_DEFAULT_COMPOSE_FILENAMES = (
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
)
_DEFAULT_PROTECTED_CONTAINERS = frozenset({"gql-ai-agent"})

DockerCommandRunner = Callable[
    [list[str], Path | None, float],
    Awaitable[dict[str, Any]],
]


def _validate_docker_identifier(value: str, label: str = "container") -> str:
    cleaned = value.strip()
    if not _DOCKER_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid Docker {label} name: {value!r}. "
            "Only letters, digits, '.', '_' and '-' are allowed (must not start with '-')."
        )
    return cleaned


def _validate_since(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _DOCKER_SINCE_RE.match(cleaned) or cleaned.startswith("-"):
        raise ValueError(f"Invalid 'since' timestamp/duration: {value!r}")
    return cleaned


def _parse_docker_labels(raw_labels: str | None) -> dict[str, str]:
    """Parse comma-separated Docker `key=value` label string."""
    if not raw_labels:
        return {}
    parsed: dict[str, str] = {}
    for pair in raw_labels.split(","):
        if "=" not in pair:
            continue
        key, val = pair.split("=", 1)
        key = key.strip()
        if key:
            parsed[key] = val.strip()
    return parsed


def _resolve_compose_file(workspace_dir: Path, compose_file: str | None = None) -> Path:
    """Resolve an explicit or auto-detected Docker Compose file inside the workspace."""
    root = workspace_dir.resolve()
    if compose_file and compose_file.strip():
        target = _resolve_within_workspace(root, compose_file.strip())
        if not target.is_file():
            raise FileNotFoundError(f"Compose file not found: {compose_file}")
        return target

    for candidate in _DEFAULT_COMPOSE_FILENAMES:
        path = root / candidate
        if path.is_file():
            return path

    raise FileNotFoundError(
        f"No Docker Compose file found in workspace ({', '.join(_DEFAULT_COMPOSE_FILENAMES)})."
    )


def _get_protected_containers() -> set[str]:
    protected = {name.lower() for name in _DEFAULT_PROTECTED_CONTAINERS}
    raw_extra = os.getenv("DOCKER_PROTECTED_CONTAINERS", "")
    for item in raw_extra.split(","):
        cleaned = item.strip().lower()
        if cleaned:
            protected.add(cleaned)
    if is_running_in_docker():
        hostname = (os.getenv("HOSTNAME") or "").strip().lower()
        if hostname:
            protected.add(hostname)
    return protected


def _is_protected_container(target: str, protected: set[str]) -> bool:
    needle = target.strip().lower()
    if not needle:
        return False
    if needle in protected:
        return True
    if len(needle) >= 12:
        for item in protected:
            if len(item) >= 12 and (item.startswith(needle) or needle.startswith(item)):
                return True
    return False


def _truncate_tail(text: str, max_chars: int = 12000) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"... [truncated earlier {omitted} chars]\n{text[-max_chars:]}"


async def _default_docker_runner(
    args: list[str],
    cwd: Path | None = None,
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Execute a `docker` CLI command without invoking a shell."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return {
            "ok": False,
            "returncode": 127,
            "stdout": "",
            "stderr": (
                "Docker CLI ('docker') is not installed or not in PATH. "
                "Rebuild the agent image or install Docker CLI."
            ),
        }

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return {
            "ok": False,
            "returncode": 124,
            "stdout": "",
            "stderr": f"Docker command timed out after {timeout_seconds:.0f}s: docker {' '.join(args)}",
        }

    stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 and "permission denied" in stderr.lower() and "docker.sock" in stderr.lower():
        stderr += (
            "\nHint: Verify /var/run/docker.sock is mounted and DOCKER_GID matches the host "
            "docker socket group GID."
        )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }


def _format_command_result(
    command: list[str],
    res: dict[str, Any],
    *,
    max_chars: int = 12000,
) -> str:
    payload: dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "returncode": res.get("returncode"),
        "command": f"docker {' '.join(command)}",
    }
    stdout = res.get("stdout") or ""
    stderr = res.get("stderr") or ""
    if stdout:
        payload["stdout"] = _truncate_tail(stdout, max_chars=max_chars)
    if stderr:
        payload["stderr"] = _truncate_tail(stderr, max_chars=max_chars)
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def run_docker_list_containers(
    deps: AgentContext,
    *,
    all_containers: bool = True,
    name_filter: str | None = None,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    args = ["ps", "--format", "{{json .}}"]
    if all_containers:
        args.insert(1, "-a")
    if name_filter and name_filter.strip():
        needle = name_filter.strip()
        if any(ch in needle for ch in ("\n", "\r")):
            return "Docker error: Invalid name_filter."
        args.extend(["--filter", f"name={needle}"])

    res = await runner(args, None, 30.0)
    if not res.get("ok"):
        return _format_command_result(args, res)

    containers: list[dict[str, Any]] = []
    for line in (res.get("stdout") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        labels = _parse_docker_labels(raw.get("Labels"))
        entry: dict[str, Any] = {
            "id": raw.get("ID"),
            "name": raw.get("Names"),
            "image": raw.get("Image"),
            "state": raw.get("State"),
            "status": raw.get("Status"),
            "ports": raw.get("Ports"),
        }
        if labels.get("com.docker.compose.project"):
            entry["compose_project"] = labels["com.docker.compose.project"]
        if labels.get("com.docker.compose.service"):
            entry["compose_service"] = labels["com.docker.compose.service"]
        containers.append(entry)

    if not containers:
        return "No matching Docker containers found."
    return json.dumps(containers, ensure_ascii=False, indent=2)


async def run_docker_container_logs(
    deps: AgentContext,
    *,
    container: str,
    tail: int = 100,
    since: str | None = None,
    max_chars: int = 12000,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        safe_container = _validate_docker_identifier(container, label="container")
        safe_since = _validate_since(since)
    except ValueError as exc:
        return f"Docker error: {exc}"

    safe_tail = max(1, min(int(tail), 1000))
    args = ["logs", "--tail", str(safe_tail)]
    if safe_since:
        args.extend(["--since", safe_since])
    args.append(safe_container)

    res = await runner(args, None, 30.0)
    if not res.get("ok"):
        return _format_command_result(args, res, max_chars=max_chars)

    combined = "\n".join(part for part in (res.get("stdout"), res.get("stderr")) if part)
    if not combined:
        return f"No logs returned for container '{safe_container}'."
    return _truncate_tail(combined, max_chars=max_chars)


async def run_docker_start_container(
    deps: AgentContext,
    *,
    container: str,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        safe_container = _validate_docker_identifier(container, label="container")
    except ValueError as exc:
        return f"Docker error: {exc}"

    args = ["start", safe_container]
    res = await runner(args, None, 60.0)
    return _format_command_result(args, res)


async def run_docker_stop_container(
    deps: AgentContext,
    *,
    container: str,
    timeout_seconds: int = 15,
    protected_containers: set[str] | None = None,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        safe_container = _validate_docker_identifier(container, label="container")
    except ValueError as exc:
        return f"Docker error: {exc}"

    protected = protected_containers if protected_containers is not None else _get_protected_containers()
    if _is_protected_container(safe_container, protected):
        return (
            f"Docker error: Refusing to stop protected agent container '{safe_container}'."
        )

    safe_timeout = max(1, min(int(timeout_seconds), 120))
    args = ["stop", "-t", str(safe_timeout), safe_container]
    res = await runner(args, None, float(safe_timeout + 30))
    return _format_command_result(args, res)


async def run_docker_restart_container(
    deps: AgentContext,
    *,
    container: str,
    timeout_seconds: int = 15,
    protected_containers: set[str] | None = None,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        safe_container = _validate_docker_identifier(container, label="container")
    except ValueError as exc:
        return f"Docker error: {exc}"

    protected = protected_containers if protected_containers is not None else _get_protected_containers()
    if _is_protected_container(safe_container, protected):
        return (
            f"Docker error: Refusing to restart protected agent container '{safe_container}'."
        )

    safe_timeout = max(1, min(int(timeout_seconds), 120))
    args = ["restart", "-t", str(safe_timeout), safe_container]
    res = await runner(args, None, float(safe_timeout + 60))
    return _format_command_result(args, res)


def _build_compose_base_args(
    deps: AgentContext,
    compose_file: str | None = None,
    project_name: str | None = None,
) -> tuple[list[str], Path]:
    resolved_file = _resolve_compose_file(deps.workspace_dir, compose_file)
    effective_project = (
        project_name.strip()
        if project_name and project_name.strip()
        else deps.docker_compose_project
    )
    args = ["compose", "-f", str(resolved_file)]
    if effective_project:
        safe_project = _validate_docker_identifier(effective_project, label="compose project")
        args.extend(["-p", safe_project])
    return args, resolved_file.parent


async def run_docker_compose_ps(
    deps: AgentContext,
    *,
    compose_file: str | None = None,
    project_name: str | None = None,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        base_args, cwd = _build_compose_base_args(deps, compose_file, project_name)
    except (ValueError, FileNotFoundError) as exc:
        return f"Docker error: {exc}"

    args = [*base_args, "ps", "-a", "--format", "json"]
    res = await runner(args, cwd, 30.0)
    return _format_command_result(args, res)


async def run_docker_compose_restart(
    deps: AgentContext,
    *,
    services: list[str] | None = None,
    compose_file: str | None = None,
    project_name: str | None = None,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        base_args, cwd = _build_compose_base_args(deps, compose_file, project_name)
        safe_services = [
            _validate_docker_identifier(svc, label="service") for svc in (services or [])
        ]
    except (ValueError, FileNotFoundError) as exc:
        return f"Docker error: {exc}"

    args = [*base_args, "restart", *safe_services]
    res = await runner(args, cwd, 120.0)
    return _format_command_result(args, res)


async def run_docker_compose_rebuild(
    deps: AgentContext,
    *,
    services: list[str] | None = None,
    compose_file: str | None = None,
    project_name: str | None = None,
    no_cache: bool = False,
    recreate: bool = True,
    timeout_seconds: int = 600,
    runner: DockerCommandRunner = _default_docker_runner,
) -> str:
    try:
        base_args, cwd = _build_compose_base_args(deps, compose_file, project_name)
        safe_services = [
            _validate_docker_identifier(svc, label="service") for svc in (services or [])
        ]
    except (ValueError, FileNotFoundError) as exc:
        return f"Docker error: {exc}"

    safe_timeout = float(max(30, min(int(timeout_seconds), 1800)))

    if not recreate:
        build_args = [*base_args, "build"]
        if no_cache:
            build_args.append("--no-cache")
        build_args.extend(safe_services)
        res = await runner(build_args, cwd, safe_timeout)
        return _format_command_result(build_args, res)

    if no_cache:
        build_args = [*base_args, "build", "--no-cache", *safe_services]
        build_res = await runner(build_args, cwd, safe_timeout)
        if not build_res.get("ok"):
            return _format_command_result(build_args, build_res)

        up_args = [*base_args, "up", "-d", "--force-recreate", *safe_services]
        up_res = await runner(up_args, cwd, safe_timeout)
        return _format_command_result(up_args, up_res)

    up_args = [*base_args, "up", "-d", "--build", "--force-recreate", *safe_services]
    res = await runner(up_args, cwd, safe_timeout)
    return _format_command_result(up_args, res)


def create_docker_toolset() -> FunctionToolset[AgentContext]:
    """Tools for inspecting, starting, stopping, restarting and rebuilding Docker containers."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def docker_list_containers(
        ctx: RunContext[AgentContext],
        all_containers: bool = True,
        name_filter: str | None = None,
    ) -> str:
        """
        List Docker containers accessible through the Docker socket, including their
        `compose_project` and `compose_service` labels when managed by Docker Compose.

        Args:
            all_containers: If True, include stopped containers (`docker ps -a`).
            name_filter: Optional substring filter matched against container names.
        """
        return await run_docker_list_containers(
            ctx.deps,
            all_containers=all_containers,
            name_filter=name_filter,
        )

    @toolset.tool
    async def docker_container_logs(
        ctx: RunContext[AgentContext],
        container: str,
        tail: int = 100,
        since: str | None = None,
    ) -> str:
        """
        Fetch recent stdout/stderr logs from a Docker container.

        Args:
            container: Container name or ID discovered via `docker_list_containers`.
            tail: Number of trailing log lines to return (1-1000).
            since: Optional relative duration or RFC3339 timestamp (e.g. '10m', '1h').
        """
        return await run_docker_container_logs(
            ctx.deps,
            container=container,
            tail=tail,
            since=since,
        )

    @toolset.tool
    async def docker_start_container(
        ctx: RunContext[AgentContext],
        container: str,
    ) -> str:
        """
        Start a stopped Docker container (`docker start`).

        Args:
            container: Exact container name or ID.
        """
        return await run_docker_start_container(ctx.deps, container=container)

    @toolset.tool
    async def docker_stop_container(
        ctx: RunContext[AgentContext],
        container: str,
        timeout_seconds: int = 15,
    ) -> str:
        """
        Stop a running Docker container (`docker stop`). Refuses to stop the agent's own container.

        Args:
            container: Exact container name or ID.
            timeout_seconds: Graceful shutdown timeout in seconds (1-120).
        """
        return await run_docker_stop_container(
            ctx.deps,
            container=container,
            timeout_seconds=timeout_seconds,
        )

    @toolset.tool
    async def docker_restart_container(
        ctx: RunContext[AgentContext],
        container: str,
        timeout_seconds: int = 15,
    ) -> str:
        """
        Restart a Docker container (`docker restart`). Refuses to restart the agent's own container.

        Args:
            container: Exact container name or ID.
            timeout_seconds: Graceful shutdown timeout before restart in seconds (1-120).
        """
        return await run_docker_restart_container(
            ctx.deps,
            container=container,
            timeout_seconds=timeout_seconds,
        )

    @toolset.tool
    async def docker_compose_ps(
        ctx: RunContext[AgentContext],
        compose_file: str | None = None,
        project_name: str | None = None,
    ) -> str:
        """
        List services and container statuses for the workspace's Docker Compose stack.

        Args:
            compose_file: Optional compose file path relative to workspace root (auto-detected if omitted).
            project_name: Optional Compose project name (`-p`). Check `compose_project` via `docker_list_containers` first.
        """
        return await run_docker_compose_ps(
            ctx.deps,
            compose_file=compose_file,
            project_name=project_name,
        )

    @toolset.tool
    async def docker_compose_restart(
        ctx: RunContext[AgentContext],
        services: list[str] | None = None,
        compose_file: str | None = None,
        project_name: str | None = None,
    ) -> str:
        """
        Restart one or more services in the workspace's Docker Compose stack.

        Args:
            services: Optional list of Compose service names to restart (restarts all services if omitted).
            compose_file: Optional compose file path relative to workspace root.
            project_name: Optional Compose project name (`-p`) matching the existing stack.
        """
        return await run_docker_compose_restart(
            ctx.deps,
            services=services,
            compose_file=compose_file,
            project_name=project_name,
        )

    @toolset.tool
    async def docker_compose_rebuild(
        ctx: RunContext[AgentContext],
        services: list[str] | None = None,
        compose_file: str | None = None,
        project_name: str | None = None,
        no_cache: bool = False,
        recreate: bool = True,
        timeout_seconds: int = 600,
    ) -> str:
        """
        Rebuild (and optionally recreate/start) services in the workspace's Docker Compose stack.

        Tip: Inspect running containers with `docker_list_containers` first to pass the matching
        `project_name` (`compose_project`) so the existing stack is updated in place instead of
        creating a duplicate project named `workspace`.

        Args:
            services: Optional list of Compose service names to rebuild (all services if omitted).
            compose_file: Optional compose file path relative to workspace root (auto-detected if omitted).
            project_name: Optional Compose project name (`-p`).
            no_cache: If True, rebuild images with `--no-cache`.
            recreate: If True, run `up -d --build --force-recreate`; if False, only build images.
            timeout_seconds: Command timeout in seconds (30-1800).
        """
        return await run_docker_compose_rebuild(
            ctx.deps,
            services=services,
            compose_file=compose_file,
            project_name=project_name,
            no_cache=no_cache,
            recreate=recreate,
            timeout_seconds=timeout_seconds,
        )

    return toolset
