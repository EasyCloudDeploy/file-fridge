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
    if ".." in relative.parts:
        return None
    hot_candidate = hot_root / relative
    try:
        hot_candidate.relative_to(hot_root)
    except ValueError:
        return None
    return hot_candidate


def _cold_file_owned_by_other_path(
    db: Session, monitored_path: MonitoredPath, cold_reference: str
) -> bool:
    from app.models import FileRecord

    other_record = (
        db.query(FileRecord)
        .filter(
            FileRecord.cold_storage_path == cold_reference,
            FileRecord.path_id != monitored_path.id,
        )
        .first()
    )
    return other_record is not None


def _shared_cold_location_ambiguous(
    db: Session,
    location: ColdStorageLocation,
    cold_path: Path,
    cold_root: Path,
    hot_for_this: Path,
) -> bool:
    from app.models import MonitoredPath, path_storage_location_association

    shared_path_ids = [
        row[0]
        for row in db.query(path_storage_location_association.c.path_id)
        .filter(path_storage_location_association.c.storage_location_id == location.id)
        .all()
    ]
    if len(shared_path_ids) <= 1:
        return False

    claimants: list[Path] = []
    for path_id in shared_path_ids:
        mp = db.query(MonitoredPath).filter(MonitoredPath.id == path_id).first()
        if mp is None:
            continue
        mapped = map_cold_file_to_hot_path(cold_path, cold_root, Path(mp.source_path))
        if mapped is not None:
            claimants.append(mapped.resolve())

    unique = {str(path) for path in claimants}
    if len(unique) != 1:
        logger.debug(
            "Ambiguous cold file %s (%s claimants)",
            cold_path,
            len(unique),
        )
        return True
    return claimants[0] != hot_for_this.resolve()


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
    cold_path = Path(cold_reference)
    if cold_path.is_symlink() or not cold_path.exists():
        return None

    cold_root = Path(location.path)
    if relative_path_under_root(cold_path, cold_root) is None:
        return None

    if _cold_file_owned_by_other_path(db, monitored_path, cold_reference):
        return None

    hot_for_this = map_cold_file_to_hot_path(cold_path, cold_root, Path(monitored_path.source_path))
    if hot_for_this is None:
        return None

    if _shared_cold_location_ambiguous(db, location, cold_path, cold_root, hot_for_this):
        return None

    return hot_for_this


def hot_path_allowed_for_copy_thaw(hot_path: Path, monitored_source: Path) -> bool:
    """True when hot_path is under the monitored root and may keep an existing regular file."""
    import os
    import stat

    try:
        rel = hot_path.relative_to(Path(monitored_source))
    except ValueError:
        return False
    if ".." in rel.parts:
        return False
    if not hot_path.exists():
        return True
    try:
        st = os.lstat(hot_path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def hot_destination_is_safe(hot_path: Path, monitored_source: Path) -> bool:
    """Reject moves that would clobber an existing regular file at the hot path."""
    from app.utils.safe_thaw_move import hot_destination_available_for_thaw

    try:
        rel = hot_path.relative_to(Path(monitored_source))
    except ValueError:
        return False
    if ".." in rel.parts:
        return False
    return hot_destination_available_for_thaw(hot_path)
