"""Redact sensitive query parameters from HTTP access log records."""

from __future__ import annotations

import logging
from typing import Any

from app.utils.sanitization import redact_sensitive_url


def _redact_value(value: Any) -> Any:
    if isinstance(value, str) and "?" in value:
        return redact_sensitive_url(value)
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


class SensitiveQueryAccessLogFilter(logging.Filter):
    """Filter uvicorn.access (and similar) log records that embed URL query tokens in args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "?" in record.msg:
            record.msg = redact_sensitive_url(record.msg)
        if record.args:
            record.args = _redact_value(record.args)
        return True


def install_access_log_redaction() -> None:
    """Attach redaction to uvicorn access logging (safe to call multiple times)."""
    access_logger = logging.getLogger("uvicorn.access")
    for existing in access_logger.filters:
        if isinstance(existing, SensitiveQueryAccessLogFilter):
            return
    access_logger.addFilter(SensitiveQueryAccessLogFilter())
