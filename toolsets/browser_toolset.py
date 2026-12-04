from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import urlparse

from context import AgentContext
from toolsets.repo_toolset import _resolve_writable_file

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

VALID_WAIT_UNTIL = {"load", "domcontentloaded", "networkidle", "commit"}
CHROMIUM_LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]


def _validate_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Only valid http:// and https:// URLs are supported.")
    return url.strip()


def _validate_wait_until(wait_until: str) -> str:
    if wait_until not in VALID_WAIT_UNTIL:
        raise ValueError(
            f"Invalid wait_until '{wait_until}'. Expected one of: {', '.join(sorted(VALID_WAIT_UNTIL))}."
        )
    return wait_until


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n... [truncated {len(text) - max_chars} chars]"


def _parse_actions(actions_json: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(actions_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid actions_json: {exc}") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        raise ValueError("actions_json must be a JSON array of action objects.")
    return parsed


@asynccontextmanager
async def _headless_page(
    viewport_width: int = 1280,
    viewport_height: int = 800,
) -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=CHROMIUM_LAUNCH_ARGS,
        )
        try:
            browser_context = await browser.new_context(
                viewport={"width": viewport_width, "height": viewport_height},
                ignore_https_errors=True,
            )
            page = await browser_context.new_page()
            try:
                yield page
            finally:
                await browser_context.close()
        finally:
            await browser.close()


def create_browser_toolset(allow_screenshots: bool = True) -> FunctionToolset[AgentContext]:
    """Headless Playwright Chromium tools for browsing, testing and inspecting web pages."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def browser_open_page(
        ctx: RunContext[AgentContext],
        url: str,
        wait_until: str = "load",
        timeout_ms: int = 30000,
        max_chars: int = 15000,
    ) -> str:
        """
        Open a URL in a headless Chromium browser and return status, title, and visible text.

        Args:
            url: Target http:// or https:// URL.
            wait_until: Navigation wait condition: 'load', 'domcontentloaded', 'networkidle', or 'commit'.
            timeout_ms: Navigation timeout in milliseconds.
            max_chars: Maximum characters of extracted page text to return.
        """
        try:
            safe_url = _validate_url(url)
            safe_wait = _validate_wait_until(wait_until)
            async with _headless_page() as page:
                response = await page.goto(safe_url, wait_until=safe_wait, timeout=timeout_ms)
                title = await page.title()
                body_text = await page.evaluate(
                    "() => (document.body ? document.body.innerText : '')"
                )
                result = {
                    "url": page.url,
                    "status": response.status if response else None,
                    "title": title,
                    "text": _truncate_text(body_text or "", max_chars),
                }
                return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as exc:
            return f"Browser error: {exc}"

    @toolset.tool
    async def browser_get_html(
        ctx: RunContext[AgentContext],
        url: str,
        selector: str | None = None,
        wait_until: str = "load",
        timeout_ms: int = 30000,
        max_chars: int = 15000,
    ) -> str:
        """
        Open a URL in headless Chromium and return HTML of the page or a matching CSS selector.

        Args:
            url: Target http:// or https:// URL.
            selector: Optional CSS selector to extract outerHTML from.
            wait_until: Navigation wait condition ('load', 'domcontentloaded', 'networkidle', 'commit').
            timeout_ms: Timeout in milliseconds.
            max_chars: Maximum characters of HTML to return.
        """
        try:
            safe_url = _validate_url(url)
            safe_wait = _validate_wait_until(wait_until)
            async with _headless_page() as page:
                await page.goto(safe_url, wait_until=safe_wait, timeout=timeout_ms)
                if selector:
                    locator = page.locator(selector).first
                    await locator.wait_for(state="attached", timeout=timeout_ms)
                    html = await locator.evaluate("el => el.outerHTML")
                else:
                    html = await page.content()
                return _truncate_text(html or "", max_chars)
        except Exception as exc:
            return f"Browser error: {exc}"

    @toolset.tool
    async def browser_check_page(
        ctx: RunContext[AgentContext],
        url: str,
        wait_until: str = "networkidle",
        timeout_ms: int = 30000,
    ) -> str:
        """
        Open a URL in headless Chromium and inspect HTTP status, console errors, page errors,
        and failed network requests (>= 400).

        Args:
            url: Target http:// or https:// URL.
            wait_until: Navigation wait condition ('load', 'domcontentloaded', 'networkidle', 'commit').
            timeout_ms: Navigation timeout in milliseconds.
        """
        try:
            safe_url = _validate_url(url)
            safe_wait = _validate_wait_until(wait_until)
            console_errors: list[str] = []
            page_errors: list[str] = []
            failed_requests: list[dict[str, Any]] = []

            async with _headless_page() as page:
                page.on(
                    "console",
                    lambda msg: console_errors.append(f"[{msg.type}] {msg.text}")
                    if msg.type in {"error", "warning"}
                    else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "response",
                    lambda resp: failed_requests.append(
                        {"status": resp.status, "url": resp.url}
                    )
                    if resp.status >= 400
                    else None,
                )

                response = await page.goto(safe_url, wait_until=safe_wait, timeout=timeout_ms)
                title = await page.title()

                report = {
                    "url": page.url,
                    "status": response.status if response else None,
                    "title": title,
                    "console_errors_and_warnings": console_errors[:50],
                    "page_errors": page_errors[:50],
                    "failed_requests": failed_requests[:50],
                }
                return json.dumps(report, ensure_ascii=False, indent=2)
        except Exception as exc:
            return f"Browser error: {exc}"

    @toolset.tool
    async def browser_interact(
        ctx: RunContext[AgentContext],
        url: str,
        actions_json: str,
        wait_until: str = "load",
        timeout_ms: int = 30000,
        max_chars: int = 12000,
    ) -> str:
        """
        Open a URL in headless Chromium and run a sequence of interactive Playwright steps.

        Supported action objects inside actions_json (JSON array):
        - {"action": "click", "selector": "button[type=submit]"}
        - {"action": "fill", "selector": "input[name=email]", "value": "text"}
        - {"action": "type", "selector": "input", "value": "text"}
        - {"action": "press", "selector": "input", "key": "Enter"}
        - {"action": "select_option", "selector": "select", "value": "opt"}
        - {"action": "wait_for_selector", "selector": ".result"}
        - {"action": "wait_for_timeout", "ms": 1000}
        - {"action": "get_text", "selector": "h1"}
        - {"action": "evaluate", "script": "() => document.title"}
        - {"action": "goto", "url": "http://..."}
        - {"action": "screenshot", "path": "screenshots/step.png", "full_page": true}

        Args:
            url: Initial http:// or https:// URL.
            actions_json: JSON array of actions to execute sequentially.
            wait_until: Navigation wait condition for initial page load.
            timeout_ms: Default timeout per action in milliseconds.
            max_chars: Maximum characters of final visible page text to return.
        """
        try:
            safe_url = _validate_url(url)
            safe_wait = _validate_wait_until(wait_until)
            actions = _parse_actions(actions_json)
        except ValueError as exc:
            return f"Input error: {exc}"

        try:
            console_errors: list[str] = []
            step_results: list[dict[str, Any]] = []

            async with _headless_page() as page:
                page.set_default_timeout(timeout_ms)
                page.on(
                    "console",
                    lambda msg: console_errors.append(f"[{msg.type}] {msg.text}")
                    if msg.type == "error"
                    else None,
                )

                await page.goto(safe_url, wait_until=safe_wait, timeout=timeout_ms)

                for idx, step in enumerate(actions, start=1):
                    kind = step.get("action")
                    if kind == "click":
                        await page.locator(step["selector"]).first.click()
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "fill":
                        await page.locator(step["selector"]).first.fill(str(step.get("value", "")))
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "type":
                        await page.locator(step["selector"]).first.press_sequentially(
                            str(step.get("value", ""))
                        )
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "press":
                        await page.locator(step["selector"]).first.press(str(step["key"]))
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "select_option":
                        await page.locator(step["selector"]).first.select_option(step["value"])
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "wait_for_selector":
                        await page.locator(step["selector"]).first.wait_for(
                            state=step.get("state", "visible")
                        )
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "wait_for_timeout":
                        ms = int(step.get("ms", 1000))
                        await page.wait_for_timeout(min(ms, 30000))
                        step_results.append({"step": idx, "action": kind, "ok": True})
                    elif kind == "get_text":
                        text = await page.locator(step["selector"]).first.inner_text()
                        step_results.append({"step": idx, "action": kind, "text": text})
                    elif kind == "evaluate":
                        val = await page.evaluate(step["script"])
                        step_results.append({"step": idx, "action": kind, "result": val})
                    elif kind == "goto":
                        next_url = _validate_url(step["url"])
                        resp = await page.goto(next_url, wait_until=safe_wait, timeout=timeout_ms)
                        step_results.append(
                            {
                                "step": idx,
                                "action": kind,
                                "url": page.url,
                                "status": resp.status if resp else None,
                            }
                        )
                    elif kind == "screenshot":
                        if not allow_screenshots:
                            return "Screenshot action disabled (workspace is read-only)."
                        rel_path = str(step["path"])
                        target = _resolve_writable_file(ctx.deps.workspace_dir, rel_path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        await page.screenshot(
                            path=str(target),
                            full_page=bool(step.get("full_page", True)),
                        )
                        step_results.append({"step": idx, "action": kind, "saved": rel_path})
                    else:
                        return f"Unsupported action at step {idx}: {kind!r}"

                title = await page.title()
                body_text = await page.evaluate(
                    "() => (document.body ? document.body.innerText : '')"
                )
                return json.dumps(
                    {
                        "final_url": page.url,
                        "title": title,
                        "steps": step_results,
                        "console_errors": console_errors[:30],
                        "text": _truncate_text(body_text or "", max_chars),
                    },
                    default=str,
                    ensure_ascii=False,
                    indent=2,
                )
        except Exception as exc:
            return f"Browser interaction error: {exc}"

    if allow_screenshots:

        @toolset.tool
        async def browser_screenshot(
            ctx: RunContext[AgentContext],
            url: str,
            output_path: str = "screenshot.png",
            full_page: bool = True,
            wait_until: str = "load",
            timeout_ms: int = 30000,
        ) -> str:
            """
            Open a URL in headless Chromium and save a PNG screenshot inside the workspace.

            Args:
                url: Target http:// or https:// URL.
                output_path: Output PNG path relative to workspace root.
                full_page: Capture full scrollable page if True, otherwise viewport only.
                wait_until: Navigation wait condition ('load', 'domcontentloaded', 'networkidle', 'commit').
                timeout_ms: Navigation timeout in milliseconds.
            """
            try:
                safe_url = _validate_url(url)
                safe_wait = _validate_wait_until(wait_until)
                target = _resolve_writable_file(ctx.deps.workspace_dir, output_path)
                target.parent.mkdir(parents=True, exist_ok=True)

                async with _headless_page() as page:
                    response = await page.goto(safe_url, wait_until=safe_wait, timeout=timeout_ms)
                    await page.screenshot(path=str(target), full_page=full_page)
                    size = target.stat().st_size
                    return json.dumps(
                        {
                            "saved_path": output_path,
                            "bytes": size,
                            "url": page.url,
                            "status": response.status if response else None,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
            except Exception as exc:
                return f"Browser screenshot error: {exc}"

    return toolset
