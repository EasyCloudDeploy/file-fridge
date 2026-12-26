"""Tests for URL redaction in logs."""

import pytest

from app.utils.sanitization import redact_sensitive_url


@pytest.mark.unit
def test_redact_sensitive_url_token_query():
    url = "https://example.com/api/v1/webhooks/playback?token=supersecret&foo=bar"
    redacted = redact_sensitive_url(url)
    assert "supersecret" not in redacted
    assert "token=" in redacted and "supersecret" not in redacted
    assert "foo=bar" in redacted
