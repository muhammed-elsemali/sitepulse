"""Structured JSON logging.

Every log line is one JSON object, so Loki (or any log tool) can
search and filter it by fields like "level", "site" or "event".
"""

import json
import logging
import sys
from datetime import datetime, timezone

# Extra fields we allow in a log line (passed with logger.info(..., extra={...}))
EXTRA_FIELDS = (
    "event", "site", "url", "status_code", "duration_ms",
    "method", "path", "client", "error", "owner", "version",
    "error_kind", "canary", "seconds", "grace_seconds",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in EXTRA_FIELDS:
            if hasattr(record, field):
                entry[field] = getattr(record, field)
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())

    # Uvicorn prints its own access log; we write our own, so we silence it.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
