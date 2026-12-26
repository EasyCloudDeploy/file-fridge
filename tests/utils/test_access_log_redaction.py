"""Tests for uvicorn access log redaction."""

import logging

import pytest

from app.utils.access_log_redaction import SensitiveQueryAccessLogFilter


@pytest.mark.unit
def test_uvicorn_access_log_redacts_token_in_args_tuple():
    filt = SensitiveQueryAccessLogFilter()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s %s" %d',
        args=("127.0.0.1", "POST", "/api/v1/webhooks/playback?token=secret123", "HTTP/1.1", 202),
        exc_info=None,
    )
    assert filt.filter(record) is True
    assert "secret123" not in str(record.args)
    assert "token=" in str(record.args)
