"""OpenTelemetry tracing setup for ADK and non-ADK services.

Exporter selection via OTEL_EXPORTER:
- "none" (default unless OTEL_EXPORTER_OTLP_ENDPOINT is set): in-process spans only,
  so local runs and tests never require network or cloud credentials.
- "console": prints spans to stdout.
- "otlp": exports spans over HTTP/protobuf to OTEL_EXPORTER_OTLP_ENDPOINT.
"""

import logging
import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

logger = logging.getLogger(__name__)


def _resolve_exporter_mode() -> str:
    mode = os.environ.get("OTEL_EXPORTER", "").strip().lower()
    if mode in {"none", "console", "otlp"}:
        return mode
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return "otlp"
    return "none"


def _build_span_processor(mode: str) -> BatchSpanProcessor | None:
    if mode == "console":
        return BatchSpanProcessor(ConsoleSpanExporter())
    if mode == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        return BatchSpanProcessor(OTLPSpanExporter())
    return None


def _instrument_frameworks() -> None:
    for mod_name, cls_name in (
        ("opentelemetry.instrumentation.fastapi", "FastAPIInstrumentor"),
        ("opentelemetry.instrumentation.starlette", "StarletteInstrumentor"),
        ("opentelemetry.instrumentation.httpx", "HTTPXClientInstrumentor"),
    ):
        try:
            module = __import__(mod_name, fromlist=[cls_name])
            getattr(module, cls_name)().instrument()
        except ImportError:
            continue


def setup_tracing_adk(service_name: str) -> None:
    """Initialize OpenTelemetry tracing for ADK-based agents."""
    mode = _resolve_exporter_mode()
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.namespace": "fs-servicing",
        }
    )
    processor = _build_span_processor(mode)

    try:
        from google.adk.telemetry.setup import OTelHooks, maybe_set_otel_providers

        hooks = OTelHooks(span_processors=[processor] if processor else [])
        maybe_set_otel_providers(otel_hooks_to_setup=[hooks], otel_resource=resource)
    except ImportError:
        provider = TracerProvider(resource=resource)
        if processor:
            provider.add_span_processor(processor)
        trace.set_tracer_provider(provider)

    _instrument_frameworks()
    logger.info("ADK tracing initialized for %s (exporter=%s)", service_name, mode)


def setup_tracing(service_name: str) -> None:
    """Initialize OpenTelemetry tracing for FastAPI/Starlette/LangGraph services."""
    mode = _resolve_exporter_mode()
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.namespace": "fs-servicing",
        }
    )
    provider = TracerProvider(resource=resource)
    processor = _build_span_processor(mode)
    if processor:
        provider.add_span_processor(processor)
    trace.set_tracer_provider(provider)

    _instrument_frameworks()
    logger.info("Tracing initialized for %s (exporter=%s)", service_name, mode)
