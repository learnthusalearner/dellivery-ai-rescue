import contextvars
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

from app.security.pii import redact_pii_data, redact_pii_text

trace_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")


class PIIScrubbingFilter(logging.Filter):
    """Ensure no customer phone numbers, full addresses, or secrets enter logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_pii_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = redact_pii_data(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(redact_pii_data(a) for a in record.args)
        extra_data = getattr(record, "extra_data", None)
        if extra_data is not None:
            record.extra_data = redact_pii_data(extra_data)
        return True


class JsonFormatter(logging.Formatter):
    """Structured JSON log formatter with trace correlation."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "trace_id": trace_id_ctx.get(),
            "message": redact_pii_text(record.getMessage()),
        }
        extra_data = getattr(record, "extra_data", None)
        if isinstance(extra_data, dict) and extra_data:
            payload["context"] = redact_pii_data(extra_data)
        if record.exc_info:
            payload["exception"] = redact_pii_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def configure_logging(log_level: str = "INFO") -> None:
    """Configure root and application loggers for PII-safe structured JSON output."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(PIIScrubbingFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    root.addHandler(handler)

    for noisy in ("uvicorn.access", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
