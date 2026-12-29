"""Sync Plex library metadata into File Fridge inventory."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileInventory, FileRecord
from app.services.instance_config_service import instance_config_service
from app.services.plex_client import PlexClient, PlexClientError
from app.utils.plex_paths import translate_plex_media_path

logger = logging.getLogger(__name__)

_MOVIE_SHOW_TYPES = {"movie", "show"}


@dataclass
class PlexSyncResult:
    matched_files_updated: int = 0
    protected_keep_hot: int = 0
    protected_on_deck: int = 0
    sections_scanned: int = 0
    errors: list[str] = field(default_factory=list)


def _parse_name_list(value: str | list[str] | None) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, list):
        parts = value
    else:
        parts = [p.strip() for p in value.split(",")]
    return {p.casefold() for p in parts if p.strip()}


def _unix_to_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=UTC)


def _merge_last_played(
    existing: datetime | None,
    plex_last_viewed: datetime | None,
) -> datetime | None:
    if plex_last_viewed is None:
        return existing
    if plex_last_viewed.tzinfo is None:
        plex_last_viewed = plex_last_viewed.replace(tzinfo=UTC)
    if existing is None:
        return plex_last_viewed
    if existing.tzinfo is None:
        existing = existing.replace(tzinfo=UTC)
    return max(existing, plex_last_viewed)


def _extract_part_paths(item: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    media_list = item.get("Media") or []
    if isinstance(media_list, dict):
        media_list = [media_list]
    for media in media_list:
        if not isinstance(media, dict):
            continue
        parts = media.get("Part") or []
        if isinstance(parts, dict):
            parts = [parts]
        for part in parts:
            if isinstance(part, dict) and part.get("file"):
                paths.append(str(part["file"]))
    return paths


def _show_rating_key(show: dict[str, Any]) -> str | int | None:
    return show.get("ratingKey") or show.get("key")


def _iter_metadata_items(
    client: PlexClient, sections: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for section in sections:
        section_type = str(section.get("type", "")).lower()
        section_id = section.get("key") or section.get("id")
        if section_id is None:
            continue
        if section_type == "show":
            try:
                shows = client.section_all(section_id)
            except PlexClientError:
                logger.warning("Skipping Plex show section %s", section_id)
                continue
            for show in shows:
                show_key = _show_rating_key(show)
                if show_key is None:
                    items.append(show)
                    continue
                try:
                    items.extend(client.section_all_leaves(show_key))
                except PlexClientError:
                    logger.warning("Skipping Plex show leaves (ratingKey %s)", show_key)
        elif section_type == "movie" or section_type in _MOVIE_SHOW_TYPES:
            try:
                items.extend(client.section_all(section_id))
            except PlexClientError:
                logger.warning("Skipping Plex library section %s", section_id)
    return items


def _inventory_by_path(db: Session) -> dict[str, FileInventory]:
    rows = db.query(FileInventory).all()
    by_path: dict[str, FileInventory] = {row.file_path: row for row in rows}
    for record in db.query(FileRecord).all():
        row = by_path.get(record.cold_storage_path) or by_path.get(record.original_path)
        if row is None:
            continue
        for alias in (record.original_path, record.cold_storage_path):
            if alias:
                by_path.setdefault(alias, row)
    return by_path


class PlexSyncService:
    def is_configured(self, db: Session) -> bool:
        if not instance_config_service.get_plex_enabled(db):
            return False
        if not instance_config_service.get_plex_url(db):
            return False
        return bool(instance_config_service.get_plex_token(db))

    def build_client(self, db: Session) -> PlexClient | None:
        if not self.is_configured(db):
            return None
        url = instance_config_service.get_plex_url(db)
        token = instance_config_service.get_plex_token(db)
        if not url or not token:
            return None
        return PlexClient(url, token)

    def test_connection(self, db: Session) -> dict[str, Any]:
        client = self.build_client(db)
        if client is None:
            return {"ok": False, "message": "Plex integration is not fully configured"}
        try:
            identity = client.test_connection()
            return {"ok": True, **identity}
        except PlexClientError as exc:
            return {"ok": False, "message": str(exc)}

    def fetch_active_stream_paths(self, db: Session) -> set[str]:
        if not instance_config_service.get_plex_enabled(db):
            return set()
        if not instance_config_service.get_plex_protect_active_sessions(db):
            return set()
        client = self.build_client(db)
        if client is None:
            return set()
        paths: set[str] = set()
        try:
            for session in client.status_sessions():
                for raw in _extract_part_paths(session):
                    try:
                        paths.add(translate_plex_media_path(raw, db))
                    except ValueError:
                        continue
        except PlexClientError:
            logger.warning("Could not fetch Plex active sessions; freeze-guard skipped")
        return paths

    def sync_metadata(self, db: Session) -> PlexSyncResult:
        result = PlexSyncResult()
        client = self.build_client(db)
        if client is None:
            return result

        keep_collections = _parse_name_list(
            instance_config_service.get_plex_keep_hot_collections(db)
        )
        keep_labels = _parse_name_list(instance_config_service.get_plex_keep_hot_labels(db))
        protect_on_deck = instance_config_service.get_plex_protect_on_deck(db)

        try:
            sections = [
                s
                for s in client.library_sections()
                if str(s.get("type", "")).lower() in _MOVIE_SHOW_TYPES
            ]
            result.sections_scanned = len(sections)
            items = _iter_metadata_items(client, sections)
        except PlexClientError as exc:
            result.errors.append(str(exc))
            return result

        on_deck_items: list[dict[str, Any]] = []
        on_deck_ok = False
        if protect_on_deck:
            try:
                on_deck_items = client.on_deck()
                on_deck_ok = True
            except PlexClientError:
                logger.warning("Could not fetch Plex on-deck items; existing on-deck flags kept")

        collection_paths: set[str] = set()
        label_paths: set[str] = set()
        on_deck_paths: set[str] = set()

        for item in items:
            last_viewed = _unix_to_dt(item.get("lastViewedAt"))
            added_at = _unix_to_dt(item.get("addedAt"))
            view_count = item.get("viewCount")
            view_offset = item.get("viewOffset") or 0
            try:
                view_offset_int = int(view_offset)
            except (TypeError, ValueError):
                view_offset_int = 0

            title_collections = item.get("Collection") or []
            if isinstance(title_collections, dict):
                title_collections = [title_collections]
            title_labels = item.get("Label") or []
            if isinstance(title_labels, dict):
                title_labels = [title_labels]

            collection_names = {
                str(c.get("tag", "")).casefold()
                for c in title_collections
                if isinstance(c, dict) and c.get("tag")
            }
            label_names = {
                str(label.get("tag", "")).casefold()
                for label in title_labels
                if isinstance(label, dict) and label.get("tag")
            }
            mark_keep_hot = bool(collection_names & keep_collections) or bool(
                label_names & keep_labels
            )

            local_paths: list[str] = []
            for raw in _extract_part_paths(item):
                try:
                    local_paths.append(translate_plex_media_path(raw, db))
                except ValueError:
                    continue

            for local_path in local_paths:
                if mark_keep_hot:
                    collection_paths.add(local_path)
                if protect_on_deck and view_offset_int > 0:
                    on_deck_paths.add(local_path)

        if on_deck_ok:
            for deck_item in on_deck_items:
                for raw in _extract_part_paths(deck_item):
                    try:
                        on_deck_paths.add(translate_plex_media_path(raw, db))
                    except ValueError:
                        continue

        inventory = _inventory_by_path(db)

        for item in items:
            last_viewed = _unix_to_dt(item.get("lastViewedAt"))
            added_at = _unix_to_dt(item.get("addedAt"))
            view_count = item.get("viewCount")

            for raw in _extract_part_paths(item):
                try:
                    local_path = translate_plex_media_path(raw, db)
                except ValueError:
                    continue
                row = inventory.get(local_path)
                if row is None:
                    continue
                row.plex_added_at = added_at or row.plex_added_at
                if view_count is not None:
                    try:
                        row.plex_view_count = int(view_count)
                    except (TypeError, ValueError):
                        pass
                row.last_played_at = _merge_last_played(row.last_played_at, last_viewed)
                result.matched_files_updated += 1

        db.query(FileInventory).update(
            {FileInventory.plex_keep_hot: False},
            synchronize_session=False,
        )
        if on_deck_ok:
            db.query(FileInventory).update(
                {FileInventory.plex_on_deck: False},
                synchronize_session=False,
            )

        for path in collection_paths | label_paths:
            row = inventory.get(path)
            if row:
                row.plex_keep_hot = True
                result.protected_keep_hot += 1

        if on_deck_ok:
            for path in on_deck_paths:
                row = inventory.get(path)
                if row:
                    row.plex_on_deck = True
                    result.protected_on_deck += 1

        db.commit()
        logger.info(
            "Plex sync complete: %s inventory rows updated, %s keep-hot, %s on-deck",
            result.matched_files_updated,
            result.protected_keep_hot,
            result.protected_on_deck,
        )
        return result


plex_sync_service = PlexSyncService()
