"""Path translation and TV episode helpers for playback webhooks."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.config import settings

_EPISODE_PATTERNS = (
    re.compile(r"(?i)(?<![0-9])[s](\d{1,2})[ ._-]?[e](\d{1,4})(?![0-9])"),
    re.compile(r"(?i)(?<![0-9])(\d{1,2})[x](\d{1,4})(?![0-9])"),
)


@dataclass(frozen=True)
class EpisodeIdentity:
    season: int
    episode: int
    filename: str


def translate_incoming_playback_path(raw_path: str) -> str:
    """Replace a configured incoming path prefix with the local filesystem prefix."""
    if not raw_path:
        return raw_path
    normalized = raw_path.strip()
    incoming = settings.playback_webhook_incoming_path_prefix
    local = settings.playback_webhook_local_path_prefix
    if not incoming or not local:
        return normalized

    incoming_prefix = incoming.rstrip("/")
    local_prefix = local.rstrip("/")
    if not normalized.startswith(incoming_prefix):
        return normalized
    suffix = normalized[len(incoming_prefix) :]
    if suffix and not suffix.startswith("/"):
        suffix = f"/{suffix}"
    return f"{local_prefix}{suffix}"


def parse_episode_from_filename(name: str) -> EpisodeIdentity | None:
    for pattern in _EPISODE_PATTERNS:
        match = pattern.search(name)
        if match:
            season = int(match.group(1))
            episode = int(match.group(2))
            return EpisodeIdentity(season=season, episode=episode, filename=name)
    return None


def episode_filename_variants(season: int, episode: int, extension: str) -> set[str]:
    ext = extension if extension.startswith(".") else f".{extension}"
    pairs = [
        f"S{season:02d}E{episode:02d}",
        f"s{season:02d}e{episode:02d}",
        f"S{season}E{episode}",
        f"{season}x{episode:02d}",
        f"{season}x{episode}",
    ]
    return {f"{variant}{ext}" for variant in pairs}


def find_next_cold_episode_paths(
    cold_file: Path,
    pre_thaw_count: int,
    *,
    is_on_hot: Callable[[Path], bool],
    is_cold_regular_file: Callable[[Path], bool],
) -> list[Path]:
    """
    Return up to pre_thaw_count cold episode files after cold_file in the same directory.

    is_on_hot(hot_path) and is_cold_regular_file(path) are injected for testing and hot checks.
    """
    if pre_thaw_count <= 0:
        return []

    identity = parse_episode_from_filename(cold_file.name)
    if identity is None:
        return []

    directory = cold_file.parent
    extension = cold_file.suffix
    results: list[Path] = []
    next_episode = identity.episode + 1
    cap = min(pre_thaw_count, 5)

    while len(results) < cap:
        variants = episode_filename_variants(identity.season, next_episode, extension)
        found: Path | None = None
        try:
            for entry in directory.iterdir():
                if not entry.is_file() or entry.is_symlink():
                    continue
                if entry.name in variants:
                    found = entry
                    break
                parsed = parse_episode_from_filename(entry.name)
                if (
                    parsed is not None
                    and parsed.season == identity.season
                    and parsed.episode == next_episode
                ):
                    found = entry
                    break
        except OSError:
            break

        if found is None:
            break
        if is_cold_regular_file(found) and not is_on_hot(found):
            results.append(found)
        next_episode += 1

    return results


def normalize_path_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)
