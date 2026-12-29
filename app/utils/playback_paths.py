"""Path translation and TV episode helpers for playback webhooks."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.config import settings

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

_EPISODE_PATTERNS = (
    re.compile(r"(?i)(?<![0-9])[s](\d{1,2})[ ._-]?[e](\d{1,4})(?![0-9])"),
    re.compile(r"(?i)(?<![0-9])(\d{1,2})[x](\d{1,4})(?![0-9])"),
)


@dataclass(frozen=True)
class EpisodeIdentity:
    season: int
    episode: int
    filename: str
    show_stem: str


def _normalize_show_stem(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def episode_show_stem(name: str) -> str | None:
    for pattern in _EPISODE_PATTERNS:
        match = pattern.search(name)
        if match:
            prefix = name[: match.start()].rstrip(" ._-")
            return _normalize_show_stem(prefix) if prefix else ""
    return None


def _effective_path_prefixes(db: Session | None = None) -> tuple[str | None, str | None]:
    if db is not None:
        from app.services.instance_config_service import instance_config_service

        incoming = instance_config_service.get_playback_webhook_incoming_path_prefix(db)
        local = instance_config_service.get_playback_webhook_local_path_prefix(db)
        return incoming, local
    return (
        settings.playback_webhook_incoming_path_prefix,
        settings.playback_webhook_local_path_prefix,
    )


def translate_incoming_playback_path(raw_path: str, db: Session | None = None) -> str:
    """Replace a configured incoming path prefix with the local filesystem prefix."""
    if not raw_path:
        return raw_path
    if "\x00" in raw_path:
        msg = "Path contains invalid null byte"
        raise ValueError(msg)
    normalized = raw_path.strip()
    incoming, local = _effective_path_prefixes(db)
    if not incoming or not local:
        return normalized

    incoming_prefix = incoming.rstrip("/")
    local_prefix = local.rstrip("/")
    if normalized == incoming_prefix or normalized.startswith(f"{incoming_prefix}/"):
        suffix = normalized[len(incoming_prefix) :]
        if suffix and not suffix.startswith("/"):
            suffix = f"/{suffix}"
        return f"{local_prefix}{suffix}"
    return normalized


def parse_episode_from_filename(name: str) -> EpisodeIdentity | None:
    for pattern in _EPISODE_PATTERNS:
        match = pattern.search(name)
        if match:
            season = int(match.group(1))
            episode = int(match.group(2))
            stem = episode_show_stem(name) or ""
            return EpisodeIdentity(season=season, episode=episode, filename=name, show_stem=stem)
    return None


def _episode_identities_in_filename(name: str) -> list[tuple[int, int]]:
    identities: list[tuple[int, int]] = []
    chained = re.finditer(
        r"(?i)(?<![0-9])[s](\d{1,2})[ ._-]?((?:[e](\d{1,4}))+)",
        name,
    )
    for match in chained:
        season = int(match.group(1))
        for ep_match in re.finditer(r"(?i)[e](\d{1,4})", match.group(2)):
            identities.append((season, int(ep_match.group(1))))
    if identities:
        return identities
    for pattern in _EPISODE_PATTERNS:
        for match in pattern.finditer(name):
            identities.append((int(match.group(1)), int(match.group(2))))
    return identities


def episode_filename_matches_identity(
    name: str,
    season: int,
    episode: int,
    *,
    variants: set[str] | None = None,
) -> bool:
    for parsed_season, parsed_episode in _episode_identities_in_filename(name):
        if parsed_season == season and parsed_episode == episode:
            return True
    if variants and name in variants:
        return True
    return re.search(rf"(?i)s{season:02d}e{episode:02d}(?!\d)", name) is not None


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
    Return up to pre_thaw_count consecutive next-episode cold files in the same directory.

    Matches the same normalized show stem and season only (never another show/season).
    """
    if pre_thaw_count <= 0:
        return []

    identity = parse_episode_from_filename(cold_file.name)
    if identity is None:
        return []

    directory = cold_file.parent
    extension = cold_file.suffix
    results: list[Path] = []
    cap = min(pre_thaw_count, 5)

    for offset in range(1, cap + 1):
        next_episode = identity.episode + offset
        found: Path | None = None
        try:
            for entry in directory.iterdir():
                if not entry.is_file() or entry.is_symlink():
                    continue
                candidate_identity = parse_episode_from_filename(entry.name)
                if candidate_identity is None:
                    continue
                if candidate_identity.season != identity.season:
                    continue
                if candidate_identity.episode != next_episode:
                    continue
                if candidate_identity.show_stem != identity.show_stem:
                    continue
                found = entry
                break
        except OSError:
            break

        if found is None:
            break
        if is_cold_regular_file(found) and not is_on_hot(found):
            results.append(found)

    return results


def normalize_path_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)
