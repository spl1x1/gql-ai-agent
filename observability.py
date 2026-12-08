from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote, urlparse, urlunparse


DEFAULT_OBSERVABILITY_SERVICE_NAME = "gql-ai-agent"
DEFAULT_OBSERVABILITY_PROJECT_NAME = "gql-ai-agent"


def normalize_otlp_traces_endpoint(endpoint: str) -> str:
    """Normalize an OTLP/HTTP endpoint URL so it always targets `/v1/traces`."""
    cleaned = endpoint.strip()
    if not cleaned:
        raise ValueError("OTLP endpoint must not be empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid OTLP endpoint '{endpoint}'. Expected an http:// or https:// URL."
        )
    path = parsed.path.rstrip("/")
    if not path.endswith("/v1/traces"):
        path = f"{path}/v1/traces" if path else "/v1/traces"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", parsed.query, ""))


def parse_otlp_headers(raw_headers: str | None) -> dict[str, str]:
    """Parse standard OTEL_EXPORTER_OTLP_HEADERS (`key=value,key2=value2`) into a dict."""
    if not raw_headers or not raw_headers.strip():
        return {}
    headers: dict[str, str] = {}
    for pair in raw_headers.split(","):
        item = pair.strip()
        if not item or "=" not in item:
            continue
        key, value = item.split("=", 1)
        clean_key = key.strip()
        clean_val = unquote(value.strip())
        if clean_key:
            headers[clean_key] = clean_val
    return headers


@dataclass
class ObservabilityHandle:
    """Active observability configuration and clean shutdown hook."""

    enabled: bool
    backends: list[str] = field(default_factory=list)
    service_name: str = DEFAULT_OBSERVABILITY_SERVICE_NAME
    project_name: str = DEFAULT_OBSERVABILITY_PROJECT_NAME
    include_content: bool = True
    reason: str | None = None
    _shutdown_fn: Callable[[], None] | None = field(default=None, repr=False)

    def describe(self) -> str:
        if not self.enabled:
            return f"disabled ({self.reason or 'off'})"
        backends_str = ", ".join(self.backends) if self.backends else "configured"
        content_note = "full" if self.include_content else "no-content"
        return f"enabled ({backends_str}; project={self.project_name}, {content_note})"

    def shutdown(self) -> None:
        if self._shutdown_fn is None:
            return
        try:
            self._shutdown_fn()
        except Exception:
            pass


def configure_observability(
    *,
    enabled: bool = True,
    otlp_endpoint: str | None = None,
    otlp_headers: str | None = None,
    logfire_token: str | None = None,
    console: bool = False,
    service_name: str = DEFAULT_OBSERVABILITY_SERVICE_NAME,
    project_name: str | None = None,
    subgraph_name: str | None = None,
    include_content: bool = True,
) -> ObservabilityHandle:
    """Configure OpenTelemetry / Phoenix / Logfire observability for PydanticAI agents."""
    clean_service = (service_name or DEFAULT_OBSERVABILITY_SERVICE_NAME).strip() or DEFAULT_OBSERVABILITY_SERVICE_NAME
    clean_project = (project_name or clean_service).strip() or clean_service

    if not enabled:
        return ObservabilityHandle(
            enabled=False,
            service_name=clean_service,
            project_name=clean_project,
            include_content=include_content,
            reason="ENABLE_OBSERVABILITY=false",
        )

    clean_otlp = (otlp_endpoint or "").strip() or None
    clean_logfire = (logfire_token or "").strip() or None
    if not (clean_otlp or clean_logfire or console):
        return ObservabilityHandle(
            enabled=False,
            service_name=clean_service,
            project_name=clean_project,
            include_content=include_content,
            reason="no exporter configured",
        )

    normalized_otlp: str | None = None
    if clean_otlp:
        normalized_otlp = normalize_otlp_traces_endpoint(clean_otlp)
    parsed_headers = parse_otlp_headers(otlp_headers)

    resource_attrs: dict[str, Any] = {
        "service.name": clean_service,
        "openinference.project.name": clean_project,
    }
    if subgraph_name and subgraph_name.strip():
        resource_attrs["gql.subgraph"] = subgraph_name.strip()

    backends: list[str] = []

    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import (
            BatchSpanProcessor,
            ConsoleSpanExporter,
            SimpleSpanProcessor,
        )
        from pydantic_ai import Agent, InstrumentationSettings

        extra_processors: list[Any] = []
        if normalized_otlp:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            otlp_exporter = OTLPSpanExporter(
                endpoint=normalized_otlp,
                headers=parsed_headers or None,
            )
            extra_processors.append(BatchSpanProcessor(otlp_exporter))
            backends.append(f"otlp -> {normalized_otlp}")

        if console and not clean_logfire:
            extra_processors.append(SimpleSpanProcessor(ConsoleSpanExporter()))
            backends.append("console")

        if clean_logfire:
            import logfire

            logfire.configure(
                token=clean_logfire,
                send_to_logfire=True,
                service_name=clean_service,
                resource_attributes=resource_attrs,
                console=logfire.ConsoleOptions() if console else False,
                additional_span_processors=extra_processors or None,
            )
            backends.insert(0, "logfire")
            if console:
                backends.append("console")

            Agent.instrument_all(
                InstrumentationSettings(include_content=include_content),
            )
            return ObservabilityHandle(
                enabled=True,
                backends=backends,
                service_name=clean_service,
                project_name=clean_project,
                include_content=include_content,
                _shutdown_fn=getattr(logfire, "shutdown", None),
            )

        provider = TracerProvider(resource=Resource.create(resource_attrs))
        for proc in extra_processors:
            provider.add_span_processor(proc)
        trace.set_tracer_provider(provider)

        Agent.instrument_all(
            InstrumentationSettings(
                tracer_provider=provider,
                include_content=include_content,
            ),
        )
        return ObservabilityHandle(
            enabled=True,
            backends=backends,
            service_name=clean_service,
            project_name=clean_project,
            include_content=include_content,
            _shutdown_fn=provider.shutdown,
        )
    except Exception as exc:
        return ObservabilityHandle(
            enabled=False,
            service_name=clean_service,
            project_name=clean_project,
            include_content=include_content,
            reason=f"setup failed: {exc}",
        )
