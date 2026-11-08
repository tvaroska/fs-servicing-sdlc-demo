"""OpenTelemetry metrics setup for all services.

Exporter selection mirrors tracing.py via OTEL_EXPORTER ("none", "console", "otlp").
"""

import logging
import os

from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    ConsoleMetricExporter,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource

logger = logging.getLogger(__name__)


def _resolve_exporter_mode() -> str:
    mode = os.environ.get("OTEL_EXPORTER", "").strip().lower()
    if mode in {"none", "console", "otlp"}:
        return mode
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return "otlp"
    return "none"


def setup_metrics(service_name: str) -> None:
    """Initialize OpenTelemetry metrics for a service."""
    mode = _resolve_exporter_mode()
    readers = []
    if mode == "console":
        readers.append(
            PeriodicExportingMetricReader(ConsoleMetricExporter(), export_interval_millis=60_000)
        )
    elif mode == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        readers.append(
            PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=60_000)
        )

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.namespace": "fs-servicing",
        }
    )
    provider = MeterProvider(resource=resource, metric_readers=readers)
    metrics.set_meter_provider(provider)
    logger.info("Metrics initialized for %s (exporter=%s)", service_name, mode)


meter = metrics.get_meter("fs-servicing")

request_counter = meter.create_counter(
    "app.requests",
    description="Total service requests",
)

request_duration = meter.create_histogram(
    "app.request.duration",
    unit="ms",
    description="Request processing duration",
)

a2a_call_duration = meter.create_histogram(
    "app.a2a_call.duration",
    unit="ms",
    description="A2A inter-agent call duration",
)

error_counter = meter.create_counter(
    "app.errors",
    description="Total errors",
)
