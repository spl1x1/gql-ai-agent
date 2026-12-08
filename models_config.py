from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


DEFAULT_DISCOVERY_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_DISCOVERED_MODELS = 30

_NON_CHAT_MODEL_RE = re.compile(
    r"(?:^|[-_/:.])(?:"
    r"embedding|embed|rerank|moderation|whisper|tts|dall-e|dalle|"
    r"image|imagen|flux|stable-diffusion|sdxl|midjourney|"
    r"audio|transcribe|speech|voice|realtime|sora|veo|video|"
    r"babbage|davinci|curie|ada"
    r")(?:$|[-_/:.\d])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ModelSpec:
    """Configuration for a single OpenAI-compatible LLM model."""

    model_name: str
    base_url: str
    api_key: str
    label: str | None = None


def is_likely_chat_model(model_id: str) -> bool:
    """Filter out obvious non-chat models (embeddings, image/video generators, audio/TTS, moderation)."""
    cleaned = model_id.strip()
    if not cleaned:
        return False
    return _NON_CHAT_MODEL_RE.search(cleaned) is None


def parse_ai_models_list(raw: str | None) -> tuple[bool, list[tuple[str | None, str]]]:
    """Parse comma/semicolon/newline separated AI_MODELS into (use_auto, [(optional_label, model_name)])."""
    if not raw or not raw.strip():
        return False, []

    use_auto = False
    entries: list[tuple[str | None, str]] = []
    seen: set[str] = set()

    for line in raw.splitlines():
        for token in re.split(r"[,;]", line):
            item = token.strip()
            if not item or item.startswith("#"):
                continue
            if item.lower() == "auto":
                use_auto = True
                continue

            label: str | None = None
            model_name = item
            if "=" in item:
                left, right = item.split("=", 1)
                if left.strip() and right.strip():
                    label = left.strip()
                    model_name = right.strip()

            if model_name and model_name not in seen:
                seen.add(model_name)
                entries.append((label, model_name))

    return use_auto, entries


def parse_ai_models_json(
    raw: str | None,
    *,
    default_base_url: str,
    default_api_key: str,
) -> list[ModelSpec]:
    """Parse AI_MODELS_JSON (inline JSON array or path to a JSON file) into ModelSpec entries."""
    if not raw or not raw.strip():
        return []

    cleaned = raw.strip()
    payload_text = cleaned
    if not cleaned.startswith("[") and not cleaned.startswith("{"):
        candidate = Path(cleaned)
        if candidate.is_file():
            payload_text = candidate.read_text(encoding="utf-8")
        else:
            raise ValueError(f"AI_MODELS_JSON file not found: {cleaned}")

    try:
        parsed = json.loads(payload_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid AI_MODELS_JSON content: {exc}") from exc

    if isinstance(parsed, dict) and isinstance(parsed.get("models"), list):
        items = parsed["models"]
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("AI_MODELS_JSON must be a JSON array (or an object with a 'models' array).")

    specs: list[ModelSpec] = []
    for idx, entry in enumerate(items):
        if isinstance(entry, str):
            name = entry.strip()
            if name:
                specs.append(ModelSpec(model_name=name, base_url=default_base_url, api_key=default_api_key))
            continue

        if not isinstance(entry, dict):
            raise ValueError(f"AI_MODELS_JSON entry #{idx + 1} must be a string or object.")

        model_name = str(entry.get("model") or entry.get("id") or "").strip()
        if not model_name:
            raise ValueError(f"AI_MODELS_JSON entry #{idx + 1} is missing 'model'.")

        label_raw = entry.get("label") or entry.get("name")
        label = str(label_raw).strip() if label_raw is not None and str(label_raw).strip() else None

        base_url = str(entry.get("base_url") or default_base_url).strip()
        api_key_env = str(entry.get("api_key_env") or "").strip()
        api_key = (
            (os.getenv(api_key_env) or "").strip()
            if api_key_env
            else str(entry.get("api_key") or default_api_key).strip()
        )
        if not base_url:
            raise ValueError(f"AI_MODELS_JSON entry '{model_name}' is missing 'base_url'.")
        if not api_key:
            # Skip entries whose optional env-backed API key is not configured
            if api_key_env:
                continue
            raise ValueError(f"AI_MODELS_JSON entry '{model_name}' is missing 'api_key'.")

        specs.append(
            ModelSpec(
                model_name=model_name,
                base_url=base_url,
                api_key=api_key,
                label=label,
            )
        )

    return specs


def discover_remote_chat_models(
    base_url: str,
    api_key: str,
    *,
    timeout_seconds: float = DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    max_models: int = DEFAULT_MAX_DISCOVERED_MODELS,
) -> list[str]:
    """Query `GET {base_url}/models` on an OpenAI-compatible server and return chat-capable model IDs."""
    clean_base = base_url.strip().rstrip("/")
    if not (clean_base and api_key.strip()):
        return []

    url = f"{clean_base}/models"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Accept": "application/json",
            "User-Agent": "gql-ai-agent",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw_body)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return []

    raw_items: list[Any] = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        raw_items = data["data"]
    elif isinstance(data, list):
        raw_items = data

    found: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        model_id = str(item.get("id") or "").strip() if isinstance(item, dict) else str(item).strip()
        if not model_id or model_id in seen:
            continue
        if not is_likely_chat_model(model_id):
            continue
        seen.add(model_id)
        found.append(model_id)
        if len(found) >= max_models:
            break

    return found


def resolve_model_specs(
    *,
    primary_model: str,
    base_url: str,
    api_key: str,
    ai_models: str | None = None,
    ai_models_json: str | None = None,
    discoverer: Callable[[str, str], list[str]] | None = None,
) -> list[ModelSpec]:
    """Build the ordered, deduplicated list of ModelSpec entries with primary_model first."""
    clean_primary = primary_model.strip()
    clean_base = base_url.strip()
    clean_key = api_key.strip()
    if not clean_primary:
        raise ValueError("AI_MODEL must not be empty.")

    use_auto, list_entries = parse_ai_models_list(ai_models)
    json_specs = parse_ai_models_json(
        ai_models_json,
        default_base_url=clean_base,
        default_api_key=clean_key,
    )

    ordered: list[ModelSpec] = [
        ModelSpec(model_name=clean_primary, base_url=clean_base, api_key=clean_key, label=None)
    ]
    seen_names: set[str] = {clean_primary}

    def _add_or_update(spec: ModelSpec) -> None:
        if spec.model_name in seen_names:
            # Allow explicit label/endpoint override for primary model if configured in list/json
            if spec.model_name == clean_primary and spec.label:
                ordered[0] = ModelSpec(
                    model_name=ordered[0].model_name,
                    base_url=spec.base_url or ordered[0].base_url,
                    api_key=spec.api_key or ordered[0].api_key,
                    label=spec.label,
                )
            return
        seen_names.add(spec.model_name)
        ordered.append(spec)

    for label, name in list_entries:
        _add_or_update(ModelSpec(model_name=name, base_url=clean_base, api_key=clean_key, label=label))

    for spec in json_specs:
        _add_or_update(spec)

    if use_auto:
        fn = discoverer or discover_remote_chat_models
        for discovered_id in fn(clean_base, clean_key):
            _add_or_update(
                ModelSpec(model_name=discovered_id, base_url=clean_base, api_key=clean_key, label=None)
            )

    return ordered


def build_chat_models(specs: list[ModelSpec]) -> tuple[Any, dict[str, Any] | list[Any] | None]:
    """Instantiate PydanticAI OpenAIChatModel objects for the agent and Web UI selector."""
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    if not specs:
        raise ValueError("At least one ModelSpec is required.")

    providers: dict[tuple[str, str], OpenAIProvider] = {}

    def _get_provider(base_url: str, api_key: str) -> OpenAIProvider:
        key = (base_url, api_key)
        if key not in providers:
            providers[key] = OpenAIProvider(base_url=base_url, api_key=api_key)
        return providers[key]

    primary_spec = specs[0]
    primary_model = OpenAIChatModel(
        primary_spec.model_name,
        provider=_get_provider(primary_spec.base_url, primary_spec.api_key),
    )

    if len(specs) == 1:
        return primary_model, None

    has_custom_labels = any(s.label for s in specs[1:])
    if has_custom_labels:
        web_models_dict: dict[str, Any] = {}
        for spec in specs[1:]:
            model = OpenAIChatModel(
                spec.model_name,
                provider=_get_provider(spec.base_url, spec.api_key),
            )
            display_label = spec.label or model.label
            if display_label in web_models_dict:
                display_label = f"{display_label} ({spec.model_name})"
            web_models_dict[display_label] = model
        return primary_model, web_models_dict

    web_models_list = [
        OpenAIChatModel(
            spec.model_name,
            provider=_get_provider(spec.base_url, spec.api_key),
        )
        for spec in specs[1:]
    ]
    return primary_model, web_models_list
