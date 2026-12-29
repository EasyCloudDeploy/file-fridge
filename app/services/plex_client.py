"""Minimal Plex Media Server HTTP client (JSON API)."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_MAX_JSON_BYTES = 8 * 1024 * 1024


class PlexClientError(Exception):
    """Non-sensitive Plex API error."""


class PlexClient:
    def __init__(self, base_url: str, token: str, *, timeout: httpx.Timeout | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout or _DEFAULT_TIMEOUT
        self._headers = {
            "Accept": "application/json",
            "X-Plex-Token": token,
        }

    def _get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        url = f"{self._base_url}{path}"
        try:
            with (
                httpx.Client(
                    timeout=self._timeout,
                    follow_redirects=False,
                    verify=True,
                ) as client,
                client.stream(
                    "GET",
                    url,
                    headers=self._headers,
                    params=params,
                ) as response,
            ):
                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > _MAX_JSON_BYTES:
                        raise PlexClientError("Plex response exceeded size limit")
                    chunks.append(chunk)
            payload = b"".join(chunks)
            return json.loads(payload)
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Plex HTTP error for %s: status %s",
                path,
                exc.response.status_code,
            )
            raise PlexClientError("Plex server returned an error") from exc
        except httpx.RequestError as exc:
            logger.warning("Plex request failed for %s: %s", path, type(exc).__name__)
            raise PlexClientError("Could not reach Plex server") from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise PlexClientError("Invalid Plex response") from exc

    def test_connection(self) -> dict[str, str | None]:
        """Validate token via an authenticated library request."""
        data = self._get("/library/sections")
        if isinstance(data, dict):
            media_container = data.get("MediaContainer") or data
            if isinstance(media_container, dict):
                return {
                    "machine_identifier": media_container.get("machineIdentifier"),
                    "version": media_container.get("version"),
                    "platform": media_container.get("platform"),
                }
        return {"machine_identifier": None, "version": None, "platform": None}

    def library_sections(self) -> list[dict[str, Any]]:
        data = self._get("/library/sections")
        container = data.get("MediaContainer", data) if isinstance(data, dict) else {}
        directories = container.get("Directory", [])
        if isinstance(directories, dict):
            directories = [directories]
        return [d for d in directories if isinstance(d, dict)]

    def section_all(self, section_id: str | int) -> list[dict[str, Any]]:
        safe_id = quote(str(section_id), safe="")
        data = self._get(f"/library/sections/{safe_id}/all")
        return self._metadata_list(data)

    def section_all_leaves(self, rating_key: str | int) -> list[dict[str, Any]]:
        safe_key = quote(str(rating_key), safe="")
        data = self._get(f"/library/metadata/{safe_key}/allLeaves")
        return self._metadata_list(data)

    @staticmethod
    def _metadata_list(data: Any) -> list[dict[str, Any]]:
        container = data.get("MediaContainer", data) if isinstance(data, dict) else {}
        metadata = container.get("Metadata", [])
        if isinstance(metadata, dict):
            metadata = [metadata]
        return [m for m in metadata if isinstance(m, dict)]

    def on_deck(self) -> list[dict[str, Any]]:
        data = self._get("/library/onDeck")
        return self._metadata_list(data)

    def status_sessions(self) -> list[dict[str, Any]]:
        data = self._get("/status/sessions")
        return self._metadata_list(data)
