"""Utilities for input sanitization."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def sanitize_for_log(input_str: str) -> str:
    """
    Sanitize a string for logging to prevent Log Injection (CWE-117).

    Removes newlines and control characters.
    """
    if not input_str:
        return ""
    # Replace newlines and carriage returns with a space or escaped version
    # Also removing other control characters
    return re.sub(r"[\x00-\x1f\x7f]", lambda m: f"\\x{ord(m.group(0)):02x}", str(input_str))


_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "api_key",
        "apikey",
        "webhook_token",
        "secret",
    }
)


def redact_sensitive_url(url: str) -> str:
    """Remove sensitive query parameter values from a URL for safe logging."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    redacted_pairs: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in _SENSITIVE_QUERY_KEYS:
            redacted_pairs.append((key, "***"))
        else:
            redacted_pairs.append((key, value))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(redacted_pairs), parts.fragment)
    )
