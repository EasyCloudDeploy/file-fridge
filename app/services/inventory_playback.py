"""Inventory updates driven by media playback webhooks."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.models import FileInventory

logger = logging.getLogger(__name__)


def touch_last_played_for_paths(
    db: Session,
    file_paths: Iterable[str],
    *,
    path_id: int | None = None,
    commit: bool = True,
) -> int:
    """
    Set last_played_at to now for inventory rows matching any of the given paths.

    Returns the number of inventory rows updated.
    """
    keys = {p for p in file_paths if p}
    if not keys:
        return 0

    now = datetime.now(tz=UTC)
    query = db.query(FileInventory).filter(FileInventory.file_path.in_(keys))
    if path_id is not None:
        query = query.filter(FileInventory.path_id == path_id)

    updated = 0
    for row in query.all():
        row.last_played_at = now
        updated += 1

    if updated and commit:
        db.commit()
        logger.debug("Updated last_played_at on %s inventory row(s)", updated)
    return updated
