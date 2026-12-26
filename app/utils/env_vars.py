"""Helpers to detect explicit environment variable overrides (not Pydantic defaults)."""

from __future__ import annotations

import os


def env_var_is_set(name: str) -> bool:
    """Return True if ``name`` is present in the environment with a non-empty value."""
    upper = name.upper()
    for key, value in os.environ.items():
        if key.upper() == upper:
            return value.strip() != ""
    return False


def env_var_raw_value(name: str) -> str | None:
    """Return the stripped env value for ``name``, or None if unset or empty."""
    upper = name.upper()
    for key, value in os.environ.items():
        if key.upper() == upper:
            stripped = value.strip()
            return stripped if stripped else None
    return None
