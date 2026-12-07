from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

DEFAULT_GQL_AUTH_PORT = 33001
DEFAULT_GQL_AUTH_EMAIL = "john.newbie@world.com"
DEFAULT_GQL_AUTH_PASSWORD = "john.newbie@world.com"
DEFAULT_TOKEN_REFRESH_LEEWAY_SECONDS = 60.0

_COMPOSE_PRIORITY_FILENAMES: tuple[str, ...] = (
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
    "docker-compose.debugthis.yml",
    "docker-compose.dev.yml",
)

_USERNAME_ENV_KEYS: tuple[str, ...] = (
    "ADMIN_DEFAULT_EMAIL",
    "DEMOUSER_EMAIL",
    "DEMOUSER",
    "ADMIN_EMAIL",
    "ADMIN_USER",
    "ADMIN_USERNAME",
    "GQL_AUTH_USERNAME",
    "DEFAULT_USER_EMAIL",
)

_PASSWORD_ENV_KEYS: tuple[str, ...] = (
    "ADMIN_DEFAULT_PASSWORD",
    "DEMOUSER_PASSWORD",
    "ADMIN_PASSWORD",
    "GQL_AUTH_PASSWORD",
    "DEFAULT_USER_PASSWORD",
)

_AUTH_URL_ENV_KEYS: tuple[str, ...] = (
    "GQL_AUTH_URL",
    "AUTH_URL",
    "FRONTEND_URL",
)

_TOKEN_COOKIE_NAMES: tuple[str, ...] = (
    "authorization",
    "access_token",
    "jwt",
    "token",
)

_TOKEN_JSON_KEYS: tuple[str, ...] = (
    "token",
    "access_token",
    "jwt",
    "authorization",
)

_ENV_INTERP_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}")
_SAFE_COOKIE_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
_AUTH_ERROR_HINTS: tuple[str, ...] = (
    "unauthorized",
    "not authenticated",
    "unauthenticated",
    "invalid token",
    "token expired",
    "expired signature",
    "jwt expired",
    "not authorized",
    "missing authorization",
    "authorization header",
    "http 401",
    "http 403",
)


@dataclass(frozen=True)
class GQLAuthConfig:
    """Resolved authentication configuration for acquiring a GraphQL JWT."""

    auth_url: str
    username: str
    password: str
    source: str = "default"


TokenFetcher = Callable[[GQLAuthConfig, float], Awaitable[str | None]]


def strip_bearer_prefix(token: str) -> str:
    """Normalize a raw token value by trimming whitespace, quotes, and leading 'Bearer '."""
    cleaned = token.strip().strip('"').strip("'").strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    return cleaned


def is_safe_cookie_token(token: str) -> bool:
    """Return True if token contains only characters safe for an HTTP Cookie header value."""
    return bool(token) and bool(_SAFE_COOKIE_VALUE_RE.match(token))


def _decode_jwt_payload(token: str) -> dict[str, Any] | None:
    """Decode the JSON payload of a JWT without verifying its signature."""
    cleaned = strip_bearer_prefix(token)
    parts = cleaned.split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    if not payload_b64:
        return None
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _parse_numeric_claim(data: dict[str, Any], key: str) -> float | None:
    val = data.get(key)
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            return None
    return None


def decode_jwt_exp(token: str) -> float | None:
    """Extract numeric 'exp' Unix timestamp from a JWT payload without verifying its signature."""
    data = _decode_jwt_payload(token)
    if data is None:
        return None
    return _parse_numeric_claim(data, "exp")


def decode_jwt_expires_in(token: str) -> float | None:
    """Extract relative 'expires_in' lifetime (seconds) used by hrbolek/frontend JWT payloads."""
    data = _decode_jwt_payload(token)
    if data is None:
        return None
    expires_in = _parse_numeric_claim(data, "expires_in")
    if expires_in is not None and expires_in > 0:
        return expires_in
    return None


def is_auth_error_response(status_code: int, body: dict[str, Any] | None) -> bool:
    """Detect whether an HTTP status or GraphQL response indicates authentication failure."""
    if status_code in (401, 403):
        return True
    if not isinstance(body, dict):
        return False
    errors = body.get("errors")
    if not isinstance(errors, list):
        return False
    for err in errors:
        if isinstance(err, dict):
            msg = str(err.get("message") or "").lower()
            extensions = err.get("extensions")
            code = ""
            if isinstance(extensions, dict):
                code = str(extensions.get("code") or "").lower()
            combined = f"{msg} {code}"
        else:
            combined = str(err).lower()
        if any(hint in combined for hint in _AUTH_ERROR_HINTS):
            return True
    return False


def _strip_inline_yaml_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].rstrip()
    return value.rstrip()


def _expand_compose_value(raw: str) -> str:
    """Strip YAML quotes and resolve ${VAR:-default} expressions using defaults when unset."""
    cleaned = _strip_inline_yaml_comment(raw).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1]

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        default_val = match.group(2)
        env_val = os.getenv(var_name)
        if env_val is not None and env_val != "":
            return env_val
        return default_val if default_val is not None else ""

    return _ENV_INTERP_RE.sub(_replace, cleaned).strip()


def _extract_host_port(port_spec: Any) -> int | None:
    """Parse a Docker Compose port mapping (e.g. '33001:8000' or dict) into its host port."""
    if isinstance(port_spec, dict):
        published = port_spec.get("published")
        if published is not None:
            resolved = _expand_compose_value(str(published))
            if resolved.isdigit():
                return int(resolved)
        return None

    text = _expand_compose_value(str(port_spec))
    if not text:
        return None
    text = text.split("/", 1)[0].strip()
    parts = text.split(":")
    if len(parts) == 2:
        host_part = parts[0].strip()
    elif len(parts) >= 3:
        host_part = parts[-2].strip()
    else:
        return None
    host_part = host_part.split("-", 1)[0].strip()
    if host_part.isdigit():
        return int(host_part)
    return None


def _parse_compose_services_fallback(text: str) -> dict[str, dict[str, Any]]:
    """Lightweight stdlib-only parser for Docker Compose `services:` blocks."""
    services: dict[str, dict[str, Any]] = {}
    in_services = False
    services_indent = -1
    current_service: str | None = None
    service_indent = -1
    current_section: str | None = None
    section_indent = -1

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        if not in_services:
            if stripped == "services:":
                in_services = True
                services_indent = indent
            continue

        if indent <= services_indent and not stripped.startswith("-"):
            in_services = False
            current_service = None
            current_section = None
            continue

        if current_service is None or indent == service_indent or (indent > services_indent and indent < service_indent):
            if stripped.endswith(":") and not stripped.startswith("-"):
                svc_name = stripped[:-1].strip().strip('"').strip("'")
                if svc_name:
                    current_service = svc_name
                    service_indent = indent
                    current_section = None
                    section_indent = -1
                    services.setdefault(svc_name, {"image": "", "environment": {}, "ports": []})
                    continue

        if current_service is None:
            continue

        svc = services[current_service]

        if current_section and indent <= section_indent:
            current_section = None
            section_indent = -1

        if current_section is None:
            if stripped.startswith("image:"):
                svc["image"] = _expand_compose_value(stripped.split(":", 1)[1])
            elif stripped == "environment:":
                current_section = "environment"
                section_indent = indent
            elif stripped == "ports:":
                current_section = "ports"
                section_indent = indent
            continue

        if current_section == "environment":
            if stripped.startswith("-"):
                item = stripped[1:].strip()
                if "=" in item:
                    key, val = item.split("=", 1)
                    key_clean = key.strip().strip('"').strip("'")
                    if key_clean:
                        svc["environment"][key_clean] = _expand_compose_value(val)
            elif ":" in stripped:
                key, val = stripped.split(":", 1)
                key_clean = key.strip().strip('"').strip("'")
                if key_clean:
                    svc["environment"][key_clean] = _expand_compose_value(val)
        elif current_section == "ports":
            if stripped.startswith("-"):
                item = stripped[1:].strip()
                if item:
                    svc["ports"].append(item)

    return services


def _load_compose_services(compose_path: Path) -> dict[str, dict[str, Any]]:
    """Parse services from a Docker Compose file using PyYAML if available, else stdlib fallback."""
    text = compose_path.read_text(encoding="utf-8", errors="replace")
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(text)
        if isinstance(data, dict) and isinstance(data.get("services"), dict):
            normalized: dict[str, dict[str, Any]] = {}
            for name, cfg in data["services"].items():
                if not isinstance(cfg, dict):
                    continue
                env_map: dict[str, str] = {}
                raw_env = cfg.get("environment")
                if isinstance(raw_env, dict):
                    for k, v in raw_env.items():
                        if v is not None:
                            env_map[str(k)] = _expand_compose_value(str(v))
                elif isinstance(raw_env, list):
                    for entry in raw_env:
                        entry_str = str(entry)
                        if "=" in entry_str:
                            k, v = entry_str.split("=", 1)
                            env_map[k.strip()] = _expand_compose_value(v)
                raw_ports = cfg.get("ports")
                ports = list(raw_ports) if isinstance(raw_ports, list) else []
                normalized[str(name)] = {
                    "image": _expand_compose_value(str(cfg.get("image") or "")),
                    "environment": env_map,
                    "ports": ports,
                }
            return normalized
    except Exception:
        pass

    return _parse_compose_services_fallback(text)


def _derive_default_host_and_scheme(
    gql_endpoint: str | None,
    running_in_docker: bool,
) -> tuple[str, str]:
    """Infer scheme and host for the auth service from GQL_ENDPOINT or Docker environment."""
    if gql_endpoint:
        parsed = urlparse(gql_endpoint.strip())
        if parsed.scheme in ("http", "https") and parsed.hostname:
            host = parsed.hostname
            if running_in_docker and host in ("localhost", "127.0.0.1"):
                host = "host.docker.internal"
            return parsed.scheme, host
    return "http", ("host.docker.internal" if running_in_docker else "localhost")


def _candidate_compose_files(workspace_dir: Path) -> list[Path]:
    """List Docker Compose files in workspace_dir ordered by priority."""
    candidates: list[Path] = []
    seen: set[Path] = set()
    for name in _COMPOSE_PRIORITY_FILENAMES:
        path = workspace_dir / name
        if path.is_file():
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(path)

    for pattern in ("docker-compose*.yml", "docker-compose*.yaml", "compose*.yml", "compose*.yaml"):
        for path in sorted(workspace_dir.glob(pattern)):
            if path.is_file():
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    candidates.append(path)
    return candidates


def discover_gql_auth_from_compose(
    workspace_dir: Path | None,
    *,
    gql_endpoint: str | None = None,
    running_in_docker: bool | None = None,
) -> dict[str, Any]:
    """Inspect Docker Compose files in workspace_dir for admin credentials and auth URL."""
    if workspace_dir is None or not workspace_dir.is_dir():
        return {}

    in_docker = Path("/.dockerenv").exists() if running_in_docker is None else running_in_docker
    scheme, host = _derive_default_host_and_scheme(gql_endpoint, in_docker)

    best_score = -1
    best_result: dict[str, Any] = {}

    for compose_path in _candidate_compose_files(workspace_dir):
        try:
            services = _load_compose_services(compose_path)
        except Exception:
            continue

        for svc_name, svc in services.items():
            env_map: dict[str, str] = svc.get("environment") or {}
            image = str(svc.get("image") or "").lower()
            svc_lower = svc_name.lower()
            ports = svc.get("ports") or []

            username: str | None = None
            for key in _USERNAME_ENV_KEYS:
                val = env_map.get(key)
                if val:
                    username = val
                    break

            password: str | None = None
            for key in _PASSWORD_ENV_KEYS:
                val = env_map.get(key)
                if val:
                    password = val
                    break

            explicit_auth_url: str | None = None
            for key in _AUTH_URL_ENV_KEYS:
                val = env_map.get(key)
                if val and val.startswith(("http://", "https://")):
                    explicit_auth_url = val.rstrip("/")
                    break

            host_port: int | None = None
            for port_entry in ports:
                parsed_port = _extract_host_port(port_entry)
                if parsed_port is not None:
                    host_port = parsed_port
                    if parsed_port == DEFAULT_GQL_AUTH_PORT:
                        break

            is_auth_like_service = any(
                token in svc_lower or token in image
                for token in ("frontend", "auth", "oauth", "login", "keycloak")
            )

            score = 0
            if username:
                score += 10
            if password:
                score += 10
            if is_auth_like_service:
                score += 5
            if host_port == DEFAULT_GQL_AUTH_PORT:
                score += 6
            elif is_auth_like_service and host_port is not None:
                score += 3
            if explicit_auth_url:
                score += 4

            if score <= 0:
                continue

            auth_url: str | None = explicit_auth_url
            if auth_url is None and host_port is not None and (is_auth_like_service or username or host_port == DEFAULT_GQL_AUTH_PORT):
                auth_url = f"{scheme}://{host}:{host_port}"

            if score > best_score:
                best_score = score
                best_result = {
                    "compose_file": compose_path.name,
                    "service": svc_name,
                }
                if username:
                    best_result["username"] = username
                if password:
                    best_result["password"] = password
                if auth_url:
                    best_result["auth_url"] = auth_url

    return best_result


def resolve_gql_auth_config(
    *,
    auth_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
    workspace_dir: Path | None = None,
    gql_endpoint: str | None = None,
    running_in_docker: bool | None = None,
) -> GQLAuthConfig:
    """Resolve final auth URL and credentials with precedence: explicit env > docker-compose > defaults."""
    in_docker = Path("/.dockerenv").exists() if running_in_docker is None else running_in_docker
    discovered = discover_gql_auth_from_compose(
        workspace_dir,
        gql_endpoint=gql_endpoint,
        running_in_docker=in_docker,
    )

    scheme, host = _derive_default_host_and_scheme(gql_endpoint, in_docker)
    default_url = f"{scheme}://{host}:{DEFAULT_GQL_AUTH_PORT}"

    sources: list[str] = []

    if auth_url and auth_url.strip():
        resolved_url = auth_url.strip().rstrip("/")
        sources.append("env")
    elif discovered.get("auth_url"):
        resolved_url = str(discovered["auth_url"]).rstrip("/")
        sources.append(str(discovered.get("compose_file") or "docker-compose"))
    else:
        resolved_url = default_url

    if username and username.strip():
        resolved_user = username.strip()
        if "env" not in sources:
            sources.append("env")
    elif discovered.get("username"):
        resolved_user = str(discovered["username"])
        compose_label = str(discovered.get("compose_file") or "docker-compose")
        if compose_label not in sources:
            sources.append(compose_label)
    else:
        resolved_user = DEFAULT_GQL_AUTH_EMAIL

    if password and password.strip():
        resolved_pass = password.strip()
        if "env" not in sources:
            sources.append("env")
    elif discovered.get("password"):
        resolved_pass = str(discovered["password"])
        compose_label = str(discovered.get("compose_file") or "docker-compose")
        if compose_label not in sources:
            sources.append(compose_label)
    else:
        resolved_pass = DEFAULT_GQL_AUTH_PASSWORD

    source_str = " + ".join(sources) if sources else "default"
    return GQLAuthConfig(
        auth_url=resolved_url,
        username=resolved_user,
        password=resolved_pass,
        source=source_str,
    )


class _LoginFormParser(HTMLParser):
    """Extract HTML <form> tags and their <input> elements to support generic login pages."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self._current_form: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        lower_tag = tag.lower()
        if lower_tag == "form":
            self._current_form = {
                "action": attr_map.get("action", ""),
                "method": attr_map.get("method", "post").lower() or "post",
                "inputs": [],
            }
            self.forms.append(self._current_form)
        elif lower_tag == "input" and self._current_form is not None:
            self._current_form["inputs"].append(
                {
                    "name": attr_map.get("name", ""),
                    "type": attr_map.get("type", "text").lower() or "text",
                    "value": attr_map.get("value", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form":
            self._current_form = None


def parse_login_form(html: str, page_url: str) -> tuple[str, dict[str, str], str, str] | None:
    """Locate a login form in HTML and return (action_url, hidden_fields, user_field, pass_field)."""
    parser = _LoginFormParser()
    try:
        parser.feed(html)
    except Exception:
        return None

    for form in parser.forms:
        inputs: list[dict[str, str]] = form["inputs"]
        pass_field = ""
        user_field = ""
        hidden_fields: dict[str, str] = {}

        for inp in inputs:
            name = inp["name"]
            inp_type = inp["type"]
            if not name:
                continue
            if inp_type == "password" and not pass_field:
                pass_field = name
            elif inp_type == "hidden":
                hidden_fields[name] = inp["value"]
            elif inp_type in ("email", "text"):
                lower_name = name.lower()
                if not user_field or inp_type == "email" or any(tok in lower_name for tok in ("email", "user", "login")):
                    user_field = name

        if pass_field:
            if not user_field:
                user_field = "username"
            action_url = urljoin(page_url, form["action"]) if form["action"] else page_url
            return action_url, hidden_fields, user_field, pass_field

    return None


def _extract_token_from_mapping(data: Any) -> str | None:
    """Recursively look for a JWT / bearer token in a JSON response object."""
    if not isinstance(data, dict):
        return None
    for key in _TOKEN_JSON_KEYS:
        for actual_key, value in data.items():
            if str(actual_key).lower() == key and isinstance(value, str) and value.strip():
                cleaned = strip_bearer_prefix(value)
                if cleaned:
                    return cleaned
    nested = data.get("data")
    if isinstance(nested, dict):
        return _extract_token_from_mapping(nested)
    return None


async def _extract_token_from_aiohttp_response(
    session: Any,
    response: Any,
    base_url: str,
) -> str | None:
    """Extract a JWT token from response cookies, session cookie jar, headers, or JSON body."""
    from yarl import URL

    for cookie_name in _TOKEN_COOKIE_NAMES:
        for actual_name, morsel in response.cookies.items():
            if actual_name.lower() == cookie_name and morsel.value:
                cleaned = strip_bearer_prefix(morsel.value)
                if cleaned:
                    return cleaned

    for target in (response.url, URL(base_url)):
        jar_cookies = session.cookie_jar.filter_cookies(target)
        for cookie_name in _TOKEN_COOKIE_NAMES:
            for actual_name, morsel in jar_cookies.items():
                if actual_name.lower() == cookie_name and morsel.value:
                    cleaned = strip_bearer_prefix(morsel.value)
                    if cleaned:
                        return cleaned

    auth_header = response.headers.get("Authorization")
    if auth_header:
        cleaned = strip_bearer_prefix(auth_header)
        if cleaned:
            return cleaned

    content_type = (response.headers.get("Content-Type") or "").lower()
    if "json" in content_type:
        try:
            body = await response.json(content_type=None)
            token = _extract_token_from_mapping(body)
            if token:
                return token
        except Exception:
            pass

    return None


async def login_via_http(config: GQLAuthConfig, timeout_seconds: float = 20.0) -> str | None:
    """Attempt to authenticate via HTTP (HTML login forms with CSRF/key + standard OAuth2 endpoints)."""
    import aiohttp

    parsed = urlparse(config.auth_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid GQL auth URL: {config.auth_url!r}")
    base_url = f"{parsed.scheme}://{parsed.netloc}"

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    cookie_jar = aiohttp.CookieJar(unsafe=True)

    # Candidate HTML login pages (hrbolek/frontend serves the login form with hidden `key` on /oauth/login and /oauth/login2)
    form_pages: list[str] = []
    if parsed.path and parsed.path not in ("", "/"):
        form_pages.append(config.auth_url)
    for path in ("/oauth/login", "/oauth/login2", "/login"):
        candidate = f"{base_url}{path}"
        if candidate not in form_pages:
            form_pages.append(candidate)
    if config.auth_url not in form_pages:
        form_pages.append(config.auth_url)

    last_client_error: Exception | None = None

    async with aiohttp.ClientSession(timeout=timeout, cookie_jar=cookie_jar) as session:
        # 1. Inspect candidate login pages for an HTML <form> (preserving hidden fields like `key` / CSRF)
        for page_url in form_pages:
            try:
                async with session.get(page_url, allow_redirects=True) as resp:
                    token = await _extract_token_from_aiohttp_response(session, resp, base_url)
                    if token:
                        return token
                    content_type = (resp.headers.get("Content-Type") or "").lower()
                    if "html" in content_type:
                        html = await resp.text()
                        form_info = parse_login_form(html, str(resp.url))
                        if form_info is not None:
                            action_url, hidden_fields, user_field, pass_field = form_info
                            payload = dict(hidden_fields)
                            payload[user_field] = config.username
                            payload[pass_field] = config.password
                            async with session.post(action_url, data=payload, allow_redirects=True) as post_resp:
                                token = await _extract_token_from_aiohttp_response(session, post_resp, base_url)
                                if token:
                                    return token
            except aiohttp.ClientError as exc:
                last_client_error = exc
                continue

        # 2. Try hrbolek/frontend JSON challenge endpoint (/oauth/login3 returns {"key": "..."})
        try:
            async with session.get(f"{base_url}/oauth/login3", allow_redirects=True) as key_resp:
                if key_resp.status == 200 and "json" in (key_resp.headers.get("Content-Type") or "").lower():
                    key_data = await key_resp.json(content_type=None)
                    challenge_key = key_data.get("key") if isinstance(key_data, dict) else None
                    if isinstance(challenge_key, str) and challenge_key:
                        for json_body in (
                            {"username": config.username, "password": config.password, "key": challenge_key},
                            {"email": config.username, "password": config.password, "key": challenge_key},
                        ):
                            async with session.post(
                                f"{base_url}/oauth/login3",
                                json=json_body,
                                allow_redirects=True,
                            ) as post_resp:
                                token = await _extract_token_from_aiohttp_response(session, post_resp, base_url)
                                if token:
                                    return token
        except aiohttp.ClientError as exc:
            last_client_error = exc

        # 3. Try direct POST on standard OAuth2/login endpoints without challenge key
        endpoints: list[tuple[str, str, dict[str, str]]] = []
        if parsed.path and parsed.path not in ("", "/"):
            endpoints.extend(
                [
                    (config.auth_url, "json", {"username": config.username, "password": config.password}),
                    (config.auth_url, "form", {"username": config.username, "password": config.password}),
                ]
            )

        endpoints.extend(
            [
                (f"{base_url}/oauth/login2", "form", {"username": config.username, "password": config.password}),
                (f"{base_url}/oauth/login", "form", {"username": config.username, "password": config.password}),
                (f"{base_url}/login", "form", {"username": config.username, "password": config.password}),
                (f"{base_url}/login", "json", {"username": config.username, "password": config.password}),
            ]
        )

        for url, mode, body in endpoints:
            try:
                kwargs: dict[str, Any] = {"allow_redirects": True}
                if mode == "json":
                    kwargs["json"] = body
                else:
                    kwargs["data"] = body
                async with session.post(url, **kwargs) as resp:
                    token = await _extract_token_from_aiohttp_response(session, resp, base_url)
                    if token:
                        return token
            except aiohttp.ClientError as exc:
                last_client_error = exc
                continue

        if last_client_error is not None:
            raise RuntimeError(
                f"Could not reach GQL auth service at {config.auth_url}: {last_client_error}"
            ) from last_client_error

    return None


async def login_via_browser(config: GQLAuthConfig, timeout_seconds: float = 20.0) -> str | None:
    """Fallback authentication using headless Playwright Chromium for JS/SPA login pages."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    parsed = urlparse(config.auth_url)
    base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else config.auth_url
    candidate_urls = [config.auth_url]
    if not parsed.path or parsed.path == "/":
        candidate_urls.insert(0, f"{base_url}/oauth/login")

    timeout_ms = int(max(3.0, timeout_seconds) * 1000)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(ignore_https_errors=True)
            page = await context.new_page()

            password_input = None
            for target_url in candidate_urls:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                for cookie in await context.cookies():
                    if cookie.get("name", "").lower() in _TOKEN_COOKIE_NAMES and cookie.get("value"):
                        return strip_bearer_prefix(str(cookie["value"]))

                locator = page.locator('input[type="password"]').first
                try:
                    await locator.wait_for(state="visible", timeout=min(timeout_ms, 4000))
                    password_input = locator
                    break
                except Exception:
                    continue

            if password_input is None:
                return None

            user_input = page.locator(
                'input[type="email"], input[name*="email" i], input[name*="user" i], input[type="text"]'
            ).first
            await user_input.fill(config.username, timeout=5000)
            await password_input.fill(config.password, timeout=5000)

            submit_btn = page.locator(
                'button[type="submit"], input[type="submit"], button:has-text("Login"), button:has-text("Sign in"), button:has-text("Přihlásit")'
            ).first
            if await submit_btn.count() > 0:
                await submit_btn.click(timeout=5000)
            else:
                await password_input.press("Enter")

            deadline = time.monotonic() + min(timeout_seconds, 8.0)
            while time.monotonic() < deadline:
                for cookie in await context.cookies():
                    if cookie.get("name", "").lower() in _TOKEN_COOKIE_NAMES and cookie.get("value"):
                        cleaned = strip_bearer_prefix(str(cookie["value"]))
                        if cleaned:
                            return cleaned
                await asyncio.sleep(0.25)

            try:
                ls_token = await page.evaluate(
                    """() => {
                        for (const key of ['authorization', 'access_token', 'jwt', 'token']) {
                            const val = window.localStorage.getItem(key);
                            if (val) return val;
                        }
                        return null;
                    }"""
                )
                if isinstance(ls_token, str) and ls_token.strip():
                    return strip_bearer_prefix(ls_token)
            except Exception:
                pass
        finally:
            await browser.close()

    return None


class GQLTokenManager:
    """Lazy in-memory JWT manager for GraphQL requests with automatic login and refresh."""

    def __init__(
        self,
        *,
        static_token: str | None = None,
        auto_auth: bool = True,
        auth_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        workspace_dir: Path | None = None,
        gql_endpoint: str | None = None,
        timeout_seconds: float = 20.0,
        refresh_leeway_seconds: float = DEFAULT_TOKEN_REFRESH_LEEWAY_SECONDS,
        allow_browser_fallback: bool = True,
        fetcher: TokenFetcher | None = None,
        on_token_updated: Callable[[str | None], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        cleaned_static = strip_bearer_prefix(static_token) if static_token else None
        self._static_token: str | None = cleaned_static or None
        self.auto_auth = auto_auth
        self._auth_url = auth_url
        self._username = username
        self._password = password
        self._workspace_dir = workspace_dir
        self._gql_endpoint = gql_endpoint
        self._timeout_seconds = timeout_seconds
        self._refresh_leeway_seconds = max(0.0, refresh_leeway_seconds)
        self._allow_browser_fallback = allow_browser_fallback
        self._fetcher = fetcher
        self._on_token_updated = on_token_updated
        self._clock = clock

        self._cached_token: str | None = self._static_token
        self._cached_exp: float | None = (
            decode_jwt_exp(self._static_token) if self._static_token else None
        )
        self._lock = asyncio.Lock()

    @property
    def can_refresh(self) -> bool:
        return self.auto_auth

    def set_on_token_updated(self, callback: Callable[[str | None], None] | None) -> None:
        self._on_token_updated = callback

    def resolve_config(self) -> GQLAuthConfig:
        return resolve_gql_auth_config(
            auth_url=self._auth_url,
            username=self._username,
            password=self._password,
            workspace_dir=self._workspace_dir,
            gql_endpoint=self._gql_endpoint,
        )

    def has_valid_cached_token(self) -> bool:
        if not self._cached_token:
            return False
        if self._cached_exp is None:
            return True
        return self._clock() < (self._cached_exp - self._refresh_leeway_seconds)

    def invalidate(self) -> None:
        """Drop the cached in-memory token so the next request acquires a fresh one."""
        self._cached_token = None
        self._cached_exp = None
        if self._on_token_updated is not None:
            self._on_token_updated(None)

    def describe_mode(self) -> str:
        """Return a safe human-readable status summary (never exposes tokens or passwords)."""
        if self._static_token and self.auto_auth:
            cfg = self.resolve_config()
            return f"static GQL_TOKEN + auto-refresh ({cfg.source} -> {cfg.auth_url})"
        if self._static_token:
            return "static GQL_TOKEN"
        if self.auto_auth:
            cfg = self.resolve_config()
            state = "cached in RAM" if self.has_valid_cached_token() else "lazy"
            return f"auto-auth ({state}, {cfg.source} -> {cfg.auth_url}, user={cfg.username})"
        return "none (GQL_TOKEN not set, GQL_AUTO_AUTH=false)"

    async def _fetch_token(self, config: GQLAuthConfig) -> str:
        if self._fetcher is not None:
            token = await self._fetcher(config, self._timeout_seconds)
        else:
            http_error: Exception | None = None
            token = None
            try:
                token = await login_via_http(config, timeout_seconds=self._timeout_seconds)
            except Exception as exc:
                http_error = exc

            if not token and self._allow_browser_fallback:
                try:
                    token = await login_via_browser(config, timeout_seconds=self._timeout_seconds)
                except Exception as browser_exc:
                    if http_error is not None:
                        raise RuntimeError(
                            f"HTTP auth failed ({http_error}); browser fallback failed ({browser_exc})"
                        ) from browser_exc
                    raise RuntimeError(f"Browser auth fallback failed: {browser_exc}") from browser_exc

            if not token and http_error is not None:
                raise http_error

        cleaned = strip_bearer_prefix(token) if token else ""
        if not cleaned:
            raise RuntimeError(
                f"Auto-auth login to {config.auth_url} as '{config.username}' did not yield a JWT token."
            )
        return cleaned

    def _compute_token_expiry(self, token: str) -> float | None:
        exp = decode_jwt_exp(token)
        if exp is not None:
            return exp
        expires_in = decode_jwt_expires_in(token)
        if expires_in is not None:
            return self._clock() + expires_in
        return None

    async def get_token(self, *, force_refresh: bool = False) -> str | None:
        """Return a valid JWT token from RAM cache, or lazily authenticate if GQL_AUTO_AUTH is enabled."""
        if not force_refresh and self.has_valid_cached_token():
            return self._cached_token

        if not self.auto_auth:
            return self._static_token if not force_refresh else None

        async with self._lock:
            if not force_refresh and self.has_valid_cached_token():
                return self._cached_token

            config = self.resolve_config()
            token = await self._fetch_token(config)
            self._cached_token = token
            self._cached_exp = self._compute_token_expiry(token)
            if self._on_token_updated is not None:
                self._on_token_updated(token)
            return token
