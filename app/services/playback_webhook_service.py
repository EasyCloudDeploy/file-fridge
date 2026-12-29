"""Resolve playback events to cold files and trigger immediate thaws."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import ColdStorageLocation, FileInventory, FileRecord, MonitoredPath, StorageType
from app.services.cold_storage_backends import get_backend
from app.services.file_workflow_service import FileWorkflowService
from app.services.instance_config_service import instance_config_service
from app.services.inventory_playback import touch_last_played_for_paths
from app.services.playback_thaw_queue import playback_thaw_queue
from app.services.playback_webhook_parser import ParsedPlaybackEvent
from app.utils.cold_path_mapping import relative_path_under_root, resolve_hot_path_for_cold_file
from app.utils.playback_paths import (
    episode_filename_variants,
    find_next_cold_episode_paths,
    parse_episode_from_filename,
    translate_incoming_playback_path,
)
from app.utils.safe_thaw_move import is_regular_file_nofollow

logger = logging.getLogger(__name__)


@dataclass
class PlaybackWebhookResult:
    accepted: bool
    ignored: bool
    message: str
    queued: list[str]
    duplicates: list[str]
    skipped: list[str]
    dropped: list[str]


class PlaybackWebhookService:
    """Resolve Plex/Tautulli play events and queue thaws."""

    def __init__(self) -> None:
        self._workflow = FileWorkflowService()

    def handle_event(self, db: Session, event: ParsedPlaybackEvent) -> PlaybackWebhookResult:
        if not event.should_thaw:
            return PlaybackWebhookResult(
                accepted=True,
                ignored=True,
                message=f"Ignored event {event.raw_event!r}",
                queued=[],
                duplicates=[],
                skipped=[],
                dropped=[],
            )

        cold_paths, skipped, playback_paths = self._resolve_cold_paths(db, event)
        if playback_paths:
            touch_last_played_for_paths(db, playback_paths)

        if not cold_paths:
            return PlaybackWebhookResult(
                accepted=True,
                ignored=False,
                message="No cold storage file resolved for playback event",
                queued=[],
                duplicates=[],
                skipped=skipped,
                dropped=[],
            )

        expanded: list[Path] = []
        for cold_path in cold_paths:
            expanded.append(cold_path)
            expanded.extend(self._pre_thaw_episodes(db, cold_path))

        # Preserve order, dedupe by resolved path
        seen: set[str] = set()
        unique_paths: list[Path] = []
        for path in expanded:
            key = str(path)
            try:
                key = str(path.resolve())
            except OSError:
                pass
            if key in seen:
                continue
            seen.add(key)
            unique_paths.append(path)

        queued, duplicates, dropped = playback_thaw_queue.enqueue(
            unique_paths, lambda cold: self._thaw_cold_path(cold)
        )
        skipped.extend(f"backpressure:{path}" for path in dropped)
        return PlaybackWebhookResult(
            accepted=True,
            ignored=False,
            message="Playback thaw queued",
            queued=queued,
            duplicates=duplicates,
            skipped=skipped,
            dropped=dropped,
        )

    def _thaw_cold_path(self, cold_path: Path) -> None:
        db = SessionLocal()
        try:
            binding = self._binding_for_cold_path(db, cold_path)
            if binding is None:
                logger.info("Playback thaw: no monitored path for %s", cold_path)
                return
            monitored_path, _location, hot_path = binding
            self._workflow._thaw_single_file(
                hot_path,
                cold_path,
                monitored_path,
                skip_open_file_check=True,
            )
        finally:
            db.close()

    def _binding_for_cold_path(
        self, db: Session, cold_path: Path
    ) -> tuple[MonitoredPath, ColdStorageLocation, Path] | None:
        cold_resolved = cold_path
        try:
            if cold_path.is_symlink():
                return None
            cold_resolved = cold_path.resolve()
        except OSError:
            return None

        if not is_regular_file_nofollow(cold_resolved):
            return None

        paths = db.query(MonitoredPath).filter(MonitoredPath.enabled.is_(True)).all()
        for monitored_path in paths:
            for location in monitored_path.storage_locations:
                try:
                    backend = get_backend(location)
                except Exception:
                    continue
                if backend.backend_name() != "local":
                    continue
                cold_root = Path(location.path)
                if relative_path_under_root(cold_resolved, cold_root) is None:
                    continue
                hot_path = resolve_hot_path_for_cold_file(
                    db, monitored_path, location, str(cold_resolved)
                )
                if hot_path is None:
                    continue
                return monitored_path, location, hot_path
        return None

    def _resolve_cold_paths(
        self, db: Session, event: ParsedPlaybackEvent
    ) -> tuple[list[Path], list[str], list[str]]:
        skipped: list[str] = []
        playback_paths: list[str] = []
        if event.file_path:
            try:
                translated = translate_incoming_playback_path(event.file_path, db)
            except ValueError:
                skipped.append("invalid_path")
                return [], skipped, playback_paths
            path_candidate = Path(translated)
            if self._is_file_on_hot_storage(db, path_candidate) and self._hot_already_has_file(
                path_candidate
            ):
                inventory_path = self._inventory_path_for_resolved_hot_file(
                    db, path_candidate
                ) or str(path_candidate)
                playback_paths.append(inventory_path)
                skipped.append(f"already_hot:{path_candidate}")
                return [], skipped, playback_paths

            cold_candidate = path_candidate
            binding = self._binding_for_cold_path(db, cold_candidate)
            if binding is None:
                skipped.append(translated)
                return [], skipped, playback_paths
            _monitored_path, _location, hot_path = binding
            inventory_hot = self._inventory_path_for_resolved_hot_file(db, hot_path)
            playback_paths.extend(
                {
                    translated,
                    inventory_hot or str(hot_path),
                    str(cold_candidate.resolve()),
                }
            )
            if self._hot_already_has_file(hot_path):
                skipped.append(f"already_hot:{hot_path}")
                return [], skipped, playback_paths
            return [cold_candidate.resolve()], skipped, playback_paths

        thaw_paths, meta_playback = self._resolve_from_metadata(db, event)
        playback_paths.extend(meta_playback)
        if not thaw_paths and not meta_playback:
            skipped.append("metadata_unmatched")
        return thaw_paths, skipped, playback_paths

    def _hot_already_has_file(self, hot_path: Path) -> bool:
        try:
            return is_regular_file_nofollow(hot_path)
        except OSError:
            return False

    def _inventory_path_for_resolved_hot_file(self, db: Session, hot_path: Path) -> str | None:
        """Return inventory-style path under the monitored hot root (symlink-safe spelling)."""
        try:
            resolved = hot_path.resolve()
        except OSError:
            return None
        for monitored_path in db.query(MonitoredPath).filter(MonitoredPath.enabled.is_(True)).all():
            hot_root = Path(monitored_path.source_path)
            try:
                hot_root_resolved = hot_root.resolve()
            except OSError:
                continue
            relative = relative_path_under_root(resolved, hot_root_resolved)
            if relative is not None:
                return str(hot_root / relative)
        return str(resolved)

    def _is_file_on_hot_storage(self, db: Session, file_path: Path) -> bool:
        try:
            resolved = file_path.resolve()
        except OSError:
            return False
        for monitored_path in db.query(MonitoredPath).filter(MonitoredPath.enabled.is_(True)):
            hot_root = Path(monitored_path.source_path)
            try:
                hot_root.resolve()
            except OSError:
                continue
            if relative_path_under_root(resolved, hot_root.resolve()) is not None:
                return True
        return False

    def _resolve_from_metadata(
        self, db: Session, event: ParsedPlaybackEvent
    ) -> tuple[list[Path], list[str]]:
        if event.media_type == "episode" or (
            event.season_num is not None and event.episode_num is not None
        ):
            return self._resolve_episode_metadata(db, event)
        if event.media_type == "movie" or event.title:
            return self._resolve_movie_metadata(db, event)
        return [], []

    def _resolve_movie_metadata(
        self, db: Session, event: ParsedPlaybackEvent
    ) -> tuple[list[Path], list[str]]:
        if not event.title:
            return [], []
        needle = self._normalize_match_string(event.title)
        return self._search_inventory_for_playback(
            db, lambda name: needle in self._normalize_match_string(name)
        )

    def _resolve_episode_metadata(
        self, db: Session, event: ParsedPlaybackEvent
    ) -> tuple[list[Path], list[str]]:
        season = event.season_num
        episode = event.episode_num
        if season is None or episode is None:
            return [], []

        variants: set[str] = set()
        for ext in (".mkv", ".mp4", ".avi", ".m4v", ".wmv"):
            variants.update(episode_filename_variants(season, episode, ext))

        show_needle = self._normalize_match_string(event.show_title) if event.show_title else None

        def matches(name: str) -> bool:
            episode_hit = name in variants or parse_episode_from_filename(name) is not None
            if not episode_hit:
                episode_hit = re.search(rf"(?i)s{season:02d}e{episode:02d}", name) is not None
            if not episode_hit:
                return False
            if show_needle and show_needle not in self._normalize_match_string(name):
                return False
            return True

        return self._search_inventory_for_playback(db, matches)

    def _search_inventory_for_playback(
        self, db: Session, predicate
    ) -> tuple[list[Path], list[str]]:
        """Resolve playback timestamps for hot or cold inventory; thaw only when needed."""
        thaw_candidates: list[Path] = []
        playback_paths: list[str] = []
        inv_rows = db.query(FileInventory).all()
        for row in inv_rows:
            path = Path(row.file_path)
            if not predicate(path.name):
                continue
            playback_paths.append(row.file_path)
            if row.storage_type != StorageType.COLD:
                continue
            binding = self._binding_for_cold_path(db, path)
            if binding is None:
                continue
            _, _, hot_path = binding
            inventory_hot = self._inventory_path_for_resolved_hot_file(db, hot_path)
            if inventory_hot:
                playback_paths.append(inventory_hot)
            if self._hot_already_has_file(hot_path):
                continue
            thaw_candidates.append(path.resolve())
            return thaw_candidates, list(dict.fromkeys(playback_paths))

        record_rows = db.query(FileRecord).all()
        for row in record_rows:
            if not row.cold_storage_path:
                continue
            path = Path(row.cold_storage_path)
            if not path.exists():
                continue
            if not predicate(path.name):
                continue
            playback_paths.append(str(path))
            binding = self._binding_for_cold_path(db, path)
            if binding is None:
                continue
            _, _, hot_path = binding
            inventory_hot = self._inventory_path_for_resolved_hot_file(db, hot_path)
            if inventory_hot:
                playback_paths.append(inventory_hot)
            if self._hot_already_has_file(hot_path):
                return [], list(dict.fromkeys(playback_paths))
            return [path.resolve()], list(dict.fromkeys(playback_paths))
        return thaw_candidates, list(dict.fromkeys(playback_paths))

    @staticmethod
    def _normalize_match_string(value: str) -> str:
        cleaned = re.sub(r"[^a-z0-9]+", "", value.lower())
        return cleaned

    def _pre_thaw_episodes(self, db: Session, cold_file: Path) -> list[Path]:
        cap = instance_config_service.get_playback_webhook_pre_thaw_next_episodes(db)

        def is_on_hot(candidate_cold: Path) -> bool:
            binding = self._binding_for_cold_path(db, candidate_cold)
            if binding is None:
                return True
            _, _, hot_path = binding
            return self._hot_already_has_file(hot_path)

        def is_cold_regular(candidate: Path) -> bool:
            binding = self._binding_for_cold_path(db, candidate)
            return binding is not None and is_regular_file_nofollow(candidate)

        return find_next_cold_episode_paths(
            cold_file,
            cap,
            is_on_hot=is_on_hot,
            is_cold_regular_file=is_cold_regular,
        )


playback_webhook_service = PlaybackWebhookService()
