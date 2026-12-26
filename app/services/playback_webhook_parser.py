"""Parse Plex and Tautulli playback webhook payloads."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class PlaybackSource(str, Enum):
    PLEX = "plex"
    TAUTULLI = "tautulli"
    UNKNOWN = "unknown"


PLAY_EVENTS_PLEX = frozenset({"media.play", "media.resume"})
PLAY_EVENTS_TAUTULLI = frozenset(
    {
        "play",
        "resume",
        "playback_start",
        "on_play",
    }
)


@dataclass
class ParsedPlaybackEvent:
    source: PlaybackSource
    raw_event: str
    should_thaw: bool
    file_path: str | None
    media_type: str | None
    title: str | None
    show_title: str | None
    season_num: int | None
    episode_num: int | None


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _plex_file_guess(metadata: dict[str, Any]) -> str | None:
    for key in ("file", "Part", "Media"):
        value = metadata.get(key)
        if isinstance(value, str) and value.startswith("/"):
            return value
    part = metadata.get("Part")
    if isinstance(part, list) and part:
        first = part[0]
        if isinstance(first, dict) and first.get("file"):
            return str(first["file"])
    media = metadata.get("Media")
    if isinstance(media, list) and media:
        first_media = media[0]
        if isinstance(first_media, dict):
            parts = first_media.get("Part")
            if isinstance(parts, list) and parts:
                part0 = parts[0]
                if isinstance(part0, dict) and part0.get("file"):
                    return str(part0["file"])
    return None


def parse_plex_payload(payload: dict[str, Any]) -> ParsedPlaybackEvent:
    event = str(payload.get("event") or payload.get("Event") or "")
    metadata = payload.get("Metadata") or payload.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    media_type = metadata.get("type")
    title = metadata.get("title")
    show_title = metadata.get("grandparentTitle") or metadata.get("grandparent_title")
    season_num = _coerce_int(metadata.get("parentIndex") or metadata.get("parent_index"))
    episode_num = _coerce_int(metadata.get("index"))

    file_path = _plex_file_guess(metadata)
    if file_path is None and isinstance(payload.get("file"), str):
        file_path = payload["file"]

    return ParsedPlaybackEvent(
        source=PlaybackSource.PLEX,
        raw_event=event,
        should_thaw=event in PLAY_EVENTS_PLEX,
        file_path=file_path,
        media_type=str(media_type) if media_type else None,
        title=str(title) if title else None,
        show_title=str(show_title) if show_title else None,
        season_num=season_num,
        episode_num=episode_num,
    )


def parse_tautulli_payload(payload: dict[str, Any]) -> ParsedPlaybackEvent:
    raw_event = str(
        payload.get("action")
        or payload.get("event")
        or payload.get("event_type")
        or payload.get("trigger")
        or ""
    ).lower()

    file_path = payload.get("file") or payload.get("filepath") or payload.get("fullpath")
    if file_path is not None:
        file_path = str(file_path)

    media_type = payload.get("media_type") or payload.get("type")
    title = payload.get("title") or payload.get("media_title")
    show_title = payload.get("grandparent_title") or payload.get("show_name")
    season_num = _coerce_int(
        payload.get("season_num") or payload.get("season") or payload.get("parent_media_index")
    )
    episode_num = _coerce_int(
        payload.get("episode_num") or payload.get("episode") or payload.get("media_index")
    )

    should = raw_event in PLAY_EVENTS_TAUTULLI
    return ParsedPlaybackEvent(
        source=PlaybackSource.TAUTULLI,
        raw_event=raw_event,
        should_thaw=should,
        file_path=file_path,
        media_type=str(media_type).lower() if media_type else None,
        title=str(title) if title else None,
        show_title=str(show_title) if show_title else None,
        season_num=season_num,
        episode_num=episode_num,
    )


def detect_and_parse_json(payload: dict[str, Any]) -> ParsedPlaybackEvent:
    if any(key in payload for key in ("action", "filepath", "file", "media_type")):
        tautulli = parse_tautulli_payload(payload)
        if tautulli.file_path or tautulli.raw_event:
            return tautulli
    if "Metadata" in payload or str(payload.get("event", "")).startswith("media."):
        return parse_plex_payload(payload)
    return parse_tautulli_payload(payload)


def parse_multipart_plex_payload(payload_field: str) -> ParsedPlaybackEvent:
    try:
        data = json.loads(payload_field)
    except json.JSONDecodeError as exc:
        logger.warning("Invalid Plex webhook JSON in payload field")
        msg = "Invalid Plex payload JSON"
        raise ValueError(msg) from exc
    if not isinstance(data, dict):
        msg = "Plex payload must be a JSON object"
        raise ValueError(msg)
    return parse_plex_payload(data)
