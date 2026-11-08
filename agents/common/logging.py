"""Shared JSON file logging for all services."""

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace

from agents.common.config import GOOGLE_CLOUD_PROJECT

LOGS_DIR = Path(
    os.getenv(
        "FS_LOGS_DIR",
        str(Path(__file__).resolve().parent.parent.parent / "logs"),
    )
)


class JSONFileHandler(logging.Handler):
    """Appends one JSON object per line to a shared log file."""

    def __init__(self, service: str) -> None:
        super().__init__()
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.service = service
        self.file_path = LOGS_DIR / "app.jsonl"

    def emit(self, record: logging.LogRecord) -> None:
        entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "service": self.service,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("request_id", "customer_id", "workflow_type", "agent_name"):
            val = getattr(record, key, None)
            if val is not None:
                entry[key] = val
        span = trace.get_current_span()
        ctx = span.get_span_context()
        if ctx and ctx.is_valid:
            trace_id = format(ctx.trace_id, "032x")
            entry["trace_id"] = trace_id
            entry["span_id"] = format(ctx.span_id, "016x")
            if GOOGLE_CLOUD_PROJECT:
                entry["logging.googleapis.com/trace"] = (
                    f"projects/{GOOGLE_CLOUD_PROJECT}/traces/{trace_id}"
                )
                entry["logging.googleapis.com/spanId"] = format(ctx.span_id, "016x")
        try:
            with open(self.file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass


def setup_logging(service: str, level: int = logging.INFO) -> None:
    """Configure root logger with JSON file handler + console."""
    root = logging.getLogger()
    root.setLevel(level)

    if any(isinstance(h, JSONFileHandler) for h in root.handlers):
        return

    json_handler = JSONFileHandler(service)
    json_handler.setLevel(level)
    root.addHandler(json_handler)

    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        console = logging.StreamHandler()
        console.setLevel(level)
        console.setFormatter(
            logging.Formatter("%(levelname)s [%(name)s] %(message)s")
        )
        root.addHandler(console)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
