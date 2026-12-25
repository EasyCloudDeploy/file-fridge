"""Map cold-storage files back to monitored hot paths safely."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.models import ColdStorageLocation, MonitoredPath

logger = logging.getLogger(__name__)


def _is_contained(child: Path, parent: Path) -> bool:
    """True if child resolves to a path under parent (no traversal escape)."""
    try:
        parent_resolved = parent.resolve()
        child_resolved = child.resolve()
        child_resolved.relative_to(parent_resolved)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def relative_path_under_root(file_path: Path, root: Path) -> Path | None:
    """
    Return file_path relative to root, rejecting symlinks on the path or escapes.
    """
    try:
        root_resolved = root.resolve(strict=False)
        if file_path.is_symlink():
            return None
        file_resolved = file_path.resolve(strict=False)
        if not _is_contained(file_resolved, root_resolved):
            return None
        return file_resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None


def map_cold_file_to_hot_path(
    cold_file: Path,
    cold_root: Path,
    hot_root: Path,
) -> Path | None:
    """Map a cold file to its expected hot path, or None if unsafe."""
    relative = relative_path_under_root(cold_file, cold_root)
    if relative is None:
        return None
    hot_candidate = hot_root / relative
    if not _is_contained(hot_candidate, hot_root):
        return None
    return hot_candidate


def resolve_hot_path_for_cold_file(
    db: Session,
    monitored_path: MonitoredPath,
    location: ColdStorageLocation,
    cold_reference: str,
) -> Path | None:
    """
    Resolve the hot path for a cold file for this monitored path only.

    Returns None when mapping is ambiguous (multiple monitored paths sharing the
    cold location would claim different hot paths) or unsafe.
    """
    from app.models import FileRecord, path_storage_location_association

    cold_path = Path(cold_reference)
    if cold_path.is_symlink():
        return None
    if not cold_path.exists():
        return None

    cold_root = Path(location.path)
    relative = relative_path_under_root(cold_path, cold_root)
    if relative is None:
        return None

    # Another path's FileRecord already owns this cold file.
    other_record = (
        db.query(FileRecord)
        .filter(
            FileRecord.cold_storage_path == cold_reference,
            FileRecord.path_id != monitored_path.id,
        )
        .first()
    )
    if other_record is not None:
        return None

    hot_for_this = map_cold_file_to_hot_path(cold_path, cold_root, Path(monitored_path.source_path))
    if hot_for_this is None:
        return None

    # Disambiguate when several monitored paths share this cold location.
    from app.models import MonitoredPath

    shared_path_ids = [
        row[0]
        for row in db.query(path_storage_location_association.c.path_id)
        .filter(path_storage_location_association.c.storage_location_id == location.id)
        .all()
    ]
    if len(shared_path_ids) > 1:
        claimants: list[Path] = []
        for path_id in shared_path_ids:
            mp = db.query(MonitoredPath).filter(MonitoredPath.id == path_id).first()
            if mp is None:
                continue
            mapped = map_cold_file_to_hot_path(cold_path, cold_root, Path(mp.source_path))
            if mapped is not None:
                claimants.append(mapped.resolve())
        unique = {str(p) for p in claimants}
        if len(unique) != 1:
            logger.debug(
                "Ambiguous cold file %s for monitored path %s (%s claimants)",
                cold_reference,
                monitored_path.id,
                len(unique),
            )
            return None
        if claimants[0] != hot_for_this.resolve():
            return None

    return hot_for_this


def hot_destination_is_safe(hot_path: Path, monitored_source: Path) -> bool:
    """Reject moves that would clobber an existing regular file at the hot path."""
    if not _is_contained(hot_path, monitored_source):
        return False
    try:
        if hot_path.exists():
            if hot_path.is_symlink():
                return True
            if hot_path.is_file():
                return False
            return False
        return True
    except OSError:
        return False
