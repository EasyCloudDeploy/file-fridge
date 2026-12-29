"""API routes for file management."""

import base64
import json
import logging
import time
from collections.abc import Generator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

if TYPE_CHECKING:
    from sqlalchemy.orm import Query

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi import Query as FastAPIQuery
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    ColdStorageLocation,
    FileInventory,
    FileRecord,
    FileStatus,
    FileTransactionHistory,
    MonitoredPath,
    P2PPeer,
    PinnedFile,
    RemoteSharedFileCache,
    StorageType,
    User,
)
from app.schemas import (
    BulkActionResponse,
    BulkActionResult,
    BulkFileActionRequest,
    BulkFreezeRequest,
    BulkRelocateRequest,
    BulkShareToggleRequest,
    FileMoveRequest,
    FileRelocateRequest,
    FilterCriteria,
    ShareToggleRequest,
)
from app.schemas import (
    StorageType as StorageTypeSchema,
)
from app.security import PermissionChecker, get_current_user
from app.services.browser_service import check_path_permission, normalize_client_path
from app.services.cold_storage_backends import get_backend
from app.services.file_freezer import FileFreezer
from app.services.file_mover import FileMover
from app.services.file_thawer import FileThawer
from app.services.p2p_service import p2p_service
from app.services.scan_progress import scan_progress_manager
from app.utils.db_utils import escape_like_string

router = APIRouter(prefix="/api/v1/files", tags=["files"])
logger = logging.getLogger(__name__)


def _get_storage_location_for_file(
    file_path: str, monitored_path: MonitoredPath, storage_location_id: int | None = None
) -> dict | None:
    """Determine the cold storage location for a file based on its path."""
    if not monitored_path or not monitored_path.storage_locations:
        return None

    if storage_location_id is not None:
        for loc in monitored_path.storage_locations:
            if loc.id == storage_location_id:
                is_valid, _ = get_backend(loc).validate_location(loc)
                return {
                    "id": loc.id,
                    "name": loc.name,
                    "path": loc.path,
                    "backend_type": (
                        loc.backend_type.value
                        if hasattr(loc.backend_type, "value")
                        else str(loc.backend_type)
                    ),
                    "operation_mode": (
                        loc.operation_mode.value
                        if hasattr(loc.operation_mode, "value")
                        else str(loc.operation_mode)
                    ),
                    "available": is_valid,
                    "local_drive_label": loc.local_drive_label,
                    "local_drive_identifier": loc.local_drive_identifier,
                    "local_drive_is_connected": loc.local_drive_is_connected,
                    "local_drive_mount_path": loc.local_drive_mount_path,
                }

    for loc in monitored_path.storage_locations:
        if file_path.startswith(loc.path):
            storage_available = get_backend(loc).validate_location(loc)[0]
            return {
                "id": loc.id,
                "name": loc.name,
                "path": loc.path,
                "backend_type": (
                    loc.backend_type.value
                    if hasattr(loc.backend_type, "value")
                    else str(loc.backend_type)
                ),
                "operation_mode": (
                    loc.operation_mode.value
                    if hasattr(loc.operation_mode, "value")
                    else str(loc.operation_mode)
                ),
                "available": storage_available,
                "local_drive_label": loc.local_drive_label,
                "local_drive_identifier": loc.local_drive_identifier,
                "local_drive_is_connected": loc.local_drive_is_connected,
                "local_drive_mount_path": loc.local_drive_mount_path,
            }
    return None


def _serialize_file(
    file: FileInventory,
    paths_map: dict,
    pinned_paths_set: set | None = None,
    operation_lookup: dict | None = None,
    file_record_lookup: dict | None = None,
) -> dict:
    """Serialize a FileInventory object to a dictionary for JSON output."""
    operation_lookup = operation_lookup or {}
    file_record_lookup = file_record_lookup or {}
    operation_key = None
    if file.status == FileStatus.MIGRATING:
        if file.storage_type == StorageType.HOT:
            operation_key = (file.path_id, file.file_path, "move_to_cold")
        elif file.storage_type == StorageType.COLD:
            operation_key = (file.path_id, file.file_path, "move_to_hot")

    operation = operation_lookup.get(operation_key, {}) if operation_key else {}
    file_record = file_record_lookup.get((file.path_id, file.file_path))
    original_file_path = file_record.original_path if file_record else None
    display_file_path = (
        original_file_path
        if file.storage_type == StorageType.COLD
        and original_file_path
        and str(file.file_path).startswith(("gdrive://", "s3://"))
        else file.file_path
    )

    file_dict = {
        "id": file.id,
        "path_id": file.path_id,
        "file_path": file.file_path,
        "display_file_path": display_file_path,
        "original_file_path": original_file_path,
        "storage_reference": file.file_path if display_file_path != file.file_path else None,
        "destination_path": operation.get("destination_path"),
        "storage_type": (
            file.storage_type.value if hasattr(file.storage_type, "value") else file.storage_type
        ),
        "file_size": file.file_size,
        "file_mtime": file.file_mtime.isoformat() if file.file_mtime else None,
        "file_atime": file.file_atime.isoformat() if file.file_atime else None,
        "file_ctime": file.file_ctime.isoformat() if file.file_ctime else None,
        "checksum": file.checksum,
        "file_extension": file.file_extension,
        "mime_type": file.mime_type,
        "status": file.status.value if hasattr(file.status, "value") else file.status,
        "last_seen": file.last_seen.isoformat() if file.last_seen else None,
        "created_at": file.created_at.isoformat() if file.created_at else None,
        "tags": [
            {
                "id": ft.id,
                "file_id": ft.file_id,
                "tag": {
                    "id": ft.tag.id,
                    "name": ft.tag.name,
                    "description": ft.tag.description,
                    "color": ft.tag.color,
                    "created_at": ft.tag.created_at.isoformat() if ft.tag.created_at else None,
                },
                "tagged_at": ft.tagged_at.isoformat() if ft.tagged_at else None,
                "tagged_by": ft.tagged_by,
            }
            for ft in file.tags
        ],
        "storage_location": None,
        "storage_location_name": None,
        "storage_location_backend_type": None,
        "path_name": paths_map.get(file.path_id).name if paths_map.get(file.path_id) else None,
        "is_pinned": file.file_path in pinned_paths_set if pinned_paths_set else False,
        "is_shareable": file.is_shareable is not False,
        "is_remote": False,
        "remote_peer_id": None,
        "remote_peer_name": None,
        "also_available_on_peer_count": 0,
        "also_available_on_peers": [],
        "cold_storage_location_id": file.cold_storage_location_id,
        "last_played_at": file.last_played_at.isoformat() if file.last_played_at else None,
        "plex_added_at": file.plex_added_at.isoformat() if file.plex_added_at else None,
        "plex_view_count": file.plex_view_count,
        "plex_on_deck": bool(file.plex_on_deck),
        "plex_keep_hot": bool(file.plex_keep_hot),
    }

    if file.storage_type == StorageType.COLD or file.cold_storage_location_id is not None:
        monitored_path = paths_map.get(file.path_id)
        storage_loc = _get_storage_location_for_file(
            file.file_path, monitored_path, storage_location_id=file.cold_storage_location_id
        )
        file_dict["storage_location"] = storage_loc
        if storage_loc:
            file_dict["storage_location_name"] = storage_loc.get("name")
            file_dict["storage_location_backend_type"] = storage_loc.get("backend_type")

    return file_dict


def _serialize_remote_cached_file(
    remote_file: RemoteSharedFileCache,
    peer: P2PPeer,
    *,
    peer_count: int = 1,
    peer_names: list[str] | None = None,
) -> dict:
    """Serialize a cached remote file into the same shape used by /files UI."""
    file_mtime = remote_file.file_mtime.isoformat() if remote_file.file_mtime else None
    now_iso = datetime.utcnow().isoformat()
    peer_names = sorted(peer_names or ([peer.peer_name] if peer and peer.peer_name else []))
    peer_count = max(peer_count, 1)
    storage_location_name = (
        f"Remote: {peer.peer_name}" if peer_count == 1 else f"Remote: {peer_count} peers"
    )
    return {
        "id": f"remote-{remote_file.id}",
        "path_id": remote_file.path_id,
        "file_path": remote_file.file_path,
        "display_file_path": remote_file.display_file_path,
        "original_file_path": remote_file.display_file_path,
        "storage_reference": remote_file.file_path,
        "destination_path": None,
        "storage_type": (
            remote_file.storage_type.value
            if hasattr(remote_file.storage_type, "value")
            else str(remote_file.storage_type)
        ),
        "file_size": remote_file.file_size,
        "file_mtime": file_mtime,
        "file_atime": None,
        "file_ctime": None,
        "checksum": remote_file.checksum,
        "file_extension": remote_file.file_extension,
        "mime_type": remote_file.mime_type,
        "status": "active",
        "last_seen": (
            remote_file.last_announced_at.isoformat() if remote_file.last_announced_at else now_iso
        ),
        "created_at": remote_file.created_at.isoformat() if remote_file.created_at else now_iso,
        "tags": [],
        "storage_location": {
            "id": peer.id if peer else None,
            "name": storage_location_name,
            "path": f"p2p://{peer.peer_id}" if peer else "p2p://remote",
            "backend_type": "p2p",
            "operation_mode": "copy",
            "available": peer.status.value == "CONNECTED" if peer else False,
            "local_drive_label": None,
            "local_drive_identifier": None,
            "local_drive_is_connected": peer.status.value == "CONNECTED" if peer else False,
            "local_drive_mount_path": None,
        },
        "storage_location_name": storage_location_name,
        "storage_location_backend_type": "p2p",
        "path_name": remote_file.path_name,
        "is_pinned": False,
        "is_shareable": False,
        "is_remote": True,
        "remote_peer_id": peer.id if peer else None,
        "remote_peer_name": peer.peer_name if peer else None,
        "also_available_on_peer_count": peer_count,
        "also_available_on_peers": peer_names,
    }


def _build_remote_dedupe_key(remote_file: RemoteSharedFileCache) -> tuple[str, str]:
    """Build a stable key for remote-file dedupe.

    We only dedupe across peers when checksum is available to avoid collapsing
    unrelated files that happen to share a path/name.
    """
    if remote_file.checksum:
        return ("checksum", remote_file.checksum.lower())
    return ("peer_remote_id", f"{remote_file.peer_id}:{remote_file.remote_file_id}")


@router.get("/details/{inventory_id}")
def get_file_details(
    inventory_id: int,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    """Get detailed information for a single file inventory entry."""
    _ = current_user

    file = db.query(FileInventory).filter(FileInventory.id == inventory_id).first()
    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File with inventory id {inventory_id} not found",
        )

    paths_map = {}
    monitored_path = db.query(MonitoredPath).filter(MonitoredPath.id == file.path_id).first()
    if monitored_path:
        paths_map[monitored_path.id] = monitored_path
    pinned_paths_set = {p.file_path for p in db.query(PinnedFile.file_path).all()}

    file_data = _serialize_file(file, paths_map, pinned_paths_set, operation_lookup={})

    file_record = (
        db.query(FileRecord)
        .filter(
            (FileRecord.path_id == file.path_id)
            & (
                (FileRecord.cold_storage_path == file.file_path)
                | (FileRecord.original_path == file.file_path)
            )
        )
        .order_by(FileRecord.moved_at.desc())
        .first()
    )

    transactions = (
        db.query(FileTransactionHistory)
        .filter(FileTransactionHistory.file_id == file.id)
        .order_by(FileTransactionHistory.created_at.desc())
        .limit(50)
        .all()
    )

    return {
        "file": file_data,
        "file_record": (
            {
                "id": file_record.id,
                "original_path": file_record.original_path,
                "cold_storage_path": file_record.cold_storage_path,
                "cold_storage_location_id": file_record.cold_storage_location_id,
                "operation_type": (
                    file_record.operation_type.value
                    if hasattr(file_record.operation_type, "value")
                    else str(file_record.operation_type)
                ),
                "moved_at": file_record.moved_at.isoformat() if file_record.moved_at else None,
            }
            if file_record
            else None
        ),
        "transactions": [
            {
                "id": txn.id,
                "transaction_type": (
                    txn.transaction_type.value
                    if hasattr(txn.transaction_type, "value")
                    else str(txn.transaction_type)
                ),
                "old_storage_type": (
                    txn.old_storage_type.value
                    if txn.old_storage_type and hasattr(txn.old_storage_type, "value")
                    else (str(txn.old_storage_type) if txn.old_storage_type else None)
                ),
                "new_storage_type": (
                    txn.new_storage_type.value
                    if txn.new_storage_type and hasattr(txn.new_storage_type, "value")
                    else (str(txn.new_storage_type) if txn.new_storage_type else None)
                ),
                "old_path": txn.old_path,
                "new_path": txn.new_path,
                "success": txn.success,
                "error_message": txn.error_message,
                "initiated_by": txn.initiated_by,
                "created_at": txn.created_at.isoformat() if txn.created_at else None,
            }
            for txn in transactions
        ],
    }


def _parse_tag_ids(tag_ids: str | None) -> list[int] | None:
    """Parse comma-separated tag IDs string into a list of integers."""
    if not tag_ids:
        return None
    try:
        return [int(tid.strip()) for tid in tag_ids.split(",") if tid.strip()]
    except ValueError:
        raise ValueError("Invalid tag_ids format. Must be comma-separated integers.") from None


def parse_google_search(query_str: str | None) -> dict:
    """Parses a Google-like search query string into structured parameters securely."""
    import re

    result = {
        "positive_terms": [],
        "negative_terms": [],
        "ext": None,
        "mime": None,
        "status": None,
        "pinned": None,
        "has_checksum": None,
        "size_op": None,
        "size_val": None,
        "path": None,
    }
    if not query_str:
        return result

    # 1. Extract operators using regex
    operator_pattern = re.compile(
        r"\b(ext|extension|filetype|mime|status|pinned|has_checksum|size|path|inpath):"
        r'(?:"([^"]*)"|\'([^\']*)\'|([^\s]+))',
        re.IGNORECASE,
    )

    remaining_query = query_str
    for match in operator_pattern.finditer(query_str):
        key = match.group(1).lower()
        val = match.group(2) or match.group(3) or match.group(4)
        remaining_query = remaining_query.replace(match.group(0), "")

        if key in ("ext", "extension", "filetype"):
            result["ext"] = val.strip().lower()
        elif key == "mime":
            result["mime"] = val.strip().lower()
        elif key == "status":
            result["status"] = val.strip().lower()
        elif key == "pinned":
            result["pinned"] = val.strip().lower() == "true"
        elif key == "has_checksum":
            result["has_checksum"] = val.strip().lower() == "true"
        elif key in ("path", "inpath"):
            result["path"] = val.strip()
        elif key == "size":
            val_clean = val.strip().lower()
            op = "="
            if val_clean.startswith(">"):
                op = ">"
                val_clean = val_clean[1:]
            elif val_clean.startswith("<"):
                op = "<"
                val_clean = val_clean[1:]
            elif val_clean.startswith("="):
                op = "="
                val_clean = val_clean[1:]

            size_bytes = None
            size_match = re.match(r"^(\d+)(kb|mb|gb|b)?$", val_clean)
            if size_match:
                num = int(size_match.group(1))
                unit = size_match.group(2)
                if unit == "kb":
                    size_bytes = num * 1024
                elif unit == "mb":
                    size_bytes = num * 1024 * 1024
                elif unit == "gb":
                    size_bytes = num * 1024 * 1024 * 1024
                else:
                    size_bytes = num
            if size_bytes is not None:
                result["size_op"] = op
                result["size_val"] = size_bytes

    # 2. Extract positive/negative terms and phrases from remaining query
    term_pattern = re.compile(r'(-)?(?:"([^"]*)"|\'([^\']*)\'|([^\s]+))')
    for match in term_pattern.finditer(remaining_query):
        is_negative = bool(match.group(1))
        term = match.group(2) or match.group(3) or match.group(4)
        if term:
            if is_negative:
                result["negative_terms"].append(term)
            else:
                result["positive_terms"].append(term)

    return result


def _apply_filters(
    query: "Query",
    db: Session,
    criteria: FilterCriteria,
) -> "Query":
    """Apply various filters to the FileInventory query."""
    from app.models import FileTag

    if criteria.path_id:
        query = query.filter(FileInventory.path_id == criteria.path_id)
    if criteria.storage_type:
        query = query.filter(FileInventory.storage_type == criteria.storage_type)
    if criteria.file_status:
        if criteria.file_status == "missing_cold":
            query = query.filter(
                FileInventory.status == FileStatus.MISSING,
                FileInventory.cold_storage_location_id.isnot(None),
            )
        else:
            query = query.filter(FileInventory.status == criteria.file_status)
    if criteria.search:
        search_params = parse_google_search(criteria.search)

        # Apply positive terms
        for term in search_params.get("positive_terms", []):
            escaped_term = escape_like_string(term)
            query = query.filter(FileInventory.file_path.ilike(f"%{escaped_term}%", escape="\\"))

        # Apply negative terms
        for term in search_params.get("negative_terms", []):
            escaped_term = escape_like_string(term)
            query = query.filter(~FileInventory.file_path.ilike(f"%{escaped_term}%", escape="\\"))

        # Apply operators securely
        if search_params.get("ext"):
            ext = search_params["ext"]
            if not ext.startswith("."):
                ext = f".{ext}"
            query = query.filter(FileInventory.file_extension == ext.lower())

        if search_params.get("mime"):
            escaped_mime = escape_like_string(search_params["mime"])
            query = query.filter(FileInventory.mime_type.ilike(f"%{escaped_mime}%", escape="\\"))

        if search_params.get("status"):
            if search_params["status"] == "missing_cold":
                query = query.filter(
                    FileInventory.status == FileStatus.MISSING,
                    FileInventory.cold_storage_location_id.isnot(None),
                )
            else:
                query = query.filter(FileInventory.status == search_params["status"])

        if search_params.get("pinned") is not None:
            pinned_subquery = db.query(PinnedFile.file_path)
            if search_params["pinned"]:
                query = query.filter(FileInventory.file_path.in_(pinned_subquery))
            else:
                query = query.filter(FileInventory.file_path.notin_(pinned_subquery))

        if search_params.get("has_checksum") is not None:
            if search_params["has_checksum"]:
                query = query.filter(FileInventory.checksum.isnot(None))
            else:
                query = query.filter(FileInventory.checksum.is_(None))

        if search_params.get("path"):
            escaped_path = escape_like_string(search_params["path"])
            query = query.filter(FileInventory.file_path.ilike(f"%{escaped_path}%", escape="\\"))

        if search_params.get("size_val") is not None:
            val = search_params["size_val"]
            op = search_params["size_op"]
            if op == ">":
                query = query.filter(FileInventory.file_size > val)
            elif op == "<":
                query = query.filter(FileInventory.file_size < val)
            else:
                query = query.filter(FileInventory.file_size == val)
    if criteria.extension:
        ext = criteria.extension if criteria.extension.startswith(".") else f".{criteria.extension}"
        query = query.filter(FileInventory.file_extension == ext.lower())
    if criteria.mime_type:
        escaped_mime = escape_like_string(criteria.mime_type)
        query = query.filter(FileInventory.mime_type.ilike(f"%{escaped_mime}%", escape="\\"))
    if criteria.has_checksum is not None:
        if criteria.has_checksum:
            query = query.filter(FileInventory.checksum.isnot(None))
        else:
            query = query.filter(FileInventory.checksum.is_(None))
    if criteria.tag_id_list:
        query = (
            query.join(FileInventory.tags)
            .filter(FileTag.tag_id.in_(criteria.tag_id_list))
            .distinct()
        )
    if criteria.is_pinned is not None:
        pinned_subquery = db.query(PinnedFile.file_path)
        if criteria.is_pinned:
            query = query.filter(FileInventory.file_path.in_(pinned_subquery))
        else:
            query = query.filter(FileInventory.file_path.notin_(pinned_subquery))
    if criteria.min_size is not None:
        query = query.filter(FileInventory.file_size >= criteria.min_size)
    if max_size := criteria.max_size:
        if max_size >= 0:
            query = query.filter(FileInventory.file_size <= max_size)
    if criteria.min_mtime is not None:
        query = query.filter(FileInventory.file_mtime >= criteria.min_mtime)
    if criteria.max_mtime is not None:
        query = query.filter(FileInventory.file_mtime <= criteria.max_mtime)
    if criteria.storage_location_id is not None:
        query = query.filter(FileInventory.cold_storage_location_id == criteria.storage_location_id)
    return query


def _apply_cursor_pagination(query: "Query", sort_field, cursor_data, is_descending) -> "Query":
    """Apply keyset pagination based on cursor data."""
    last_id = cursor_data.get("id")
    last_sort_value = cursor_data.get("sort_value")

    # Parse ISO datetime strings back to Python datetime objects so SQLAlchemy
    # performs a proper datetime comparison instead of a string comparison.
    # Without this, SQLite would compare e.g. "2024-01-01 12:00:00" (stored) against
    # "2024-01-01T12:00:00" (cursor, with 'T' separator). Since space < 'T' in ASCII,
    # every stored datetime satisfies the '<' condition, breaking keyset pagination.
    if isinstance(last_sort_value, str):
        try:
            last_sort_value = datetime.fromisoformat(last_sort_value)
        except ValueError:
            pass

    if last_id is None:
        return query

    if is_descending:
        if last_sort_value is None:
            return query.filter(and_(sort_field.is_(None), FileInventory.id < last_id))
        return query.filter(
            or_(
                sort_field < last_sort_value,
                sort_field.is_(None),
                and_(sort_field == last_sort_value, FileInventory.id < last_id),
            )
        )

    if last_sort_value is None:
        return query.filter(
            or_(
                sort_field.isnot(None),
                and_(sort_field.is_(None), FileInventory.id > last_id),
            )
        )
    return query.filter(
        or_(
            sort_field > last_sort_value,
            and_(sort_field == last_sort_value, FileInventory.id > last_id),
        )
    )


def _generate_next_cursor(
    files_list: list[FileInventory], sort_by: str, valid_sort_fields: list[str]
) -> str | None:
    """Generate a base64-encoded cursor for the next page of results."""
    if not files_list:
        return None

    last_file = files_list[-1]
    if sort_by == "storage_location":
        sort_value_raw = last_file.storage_location.name if last_file.storage_location else None
    else:
        sort_value_raw = (
            getattr(last_file, sort_by, None)
            if sort_by in valid_sort_fields
            else last_file.last_seen
        )

    if hasattr(sort_value_raw, "isoformat"):
        sort_value = sort_value_raw.isoformat()
    elif hasattr(sort_value_raw, "value"):
        sort_value = sort_value_raw.value
    else:
        sort_value = sort_value_raw

    cursor_obj = {"id": last_file.id, "sort_value": sort_value}
    return base64.b64encode(json.dumps(cursor_obj).encode("utf-8")).decode("utf-8")


@router.get("", responses={400: {"description": "Invalid query parameters"}})
def list_files(
    path_id: Annotated[
        int | None, FastAPIQuery(description="Filter by monitored path ID")
    ] = None,
    storage_type: Annotated[
        StorageTypeSchema | None, FastAPIQuery(description="Filter by storage type (hot/cold)")
    ] = None,
    file_status: Annotated[
        str | None, FastAPIQuery(alias="status", description="Filter by file status")
    ] = None,
    search: Annotated[str | None, FastAPIQuery(description="Search in file path")] = None,
    extension: Annotated[
        str | None, FastAPIQuery(description="Filter by file extension (e.g., .pdf, .jpg)")
    ] = None,
    mime_type: Annotated[str | None, FastAPIQuery(description="Filter by MIME type")] = None,
    has_checksum: Annotated[
        bool | None, FastAPIQuery(description="Filter files with/without checksum")
    ] = None,
    tag_ids: Annotated[
        str | None, FastAPIQuery(description="Filter by tag IDs (comma-separated)")
    ] = None,
    is_pinned: Annotated[
        bool | None, FastAPIQuery(description="Filter by pinned status")
    ] = None,
    min_size: Annotated[
        int | None, FastAPIQuery(description="Minimum file size in bytes")
    ] = None,
    max_size: Annotated[
        int | None, FastAPIQuery(description="Maximum file size in bytes")
    ] = None,
    min_mtime: Annotated[
        datetime | None, FastAPIQuery(description="Minimum modification time")
    ] = None,
    max_mtime: Annotated[
        datetime | None, FastAPIQuery(description="Maximum modification time")
    ] = None,
    storage_location_id: Annotated[
        int | None, FastAPIQuery(description="Filter by cold storage location ID")
    ] = None,
    remote_peer_id: Annotated[
        int | None, FastAPIQuery(description="Filter by remote P2P peer ID")
    ] = None,
    remote_only: Annotated[
        bool | None, FastAPIQuery(description="Filter to show only remote P2P files")
    ] = None,
    local_only: Annotated[
        bool | None, FastAPIQuery(description="Filter to show only local files")
    ] = None,
    sort_by: Annotated[
        str,
        FastAPIQuery(
            description=(
                "Sort field (file_path, file_size, last_seen, storage_type, "
                "file_extension, file_mtime, file_atime, file_ctime, status, storage_location)"
            )
        ),
    ] = "last_seen",
    sort_order: Annotated[str, FastAPIQuery(description="Sort order (asc/desc)")] = "desc",
    page_size: Annotated[
        int, FastAPIQuery(ge=10, le=500, description="Number of items per page (for pagination)")
    ] = 100,
    cursor: Annotated[
        str | None, FastAPIQuery(description="Pagination cursor (base64 encoded)")
    ] = None,
    db: Annotated[Session, Depends(get_db)] = None,
    current_user: Annotated[User, Depends(get_current_user)] = None,
):
    """
    Stream files in inventory as NDJSON.

    Each line is a JSON object:
    - First line: {"type": "metadata", "total": N, "filters": {...}, "sort": {...}}
    - File lines: {"type": "file", "data": {...}}
    - Last line: {"type": "complete", "count": N, "duration_ms": N}
    - On error: {"type": "error", "message": "...", "partial_count": N}
    """
    # Validate query parameters
    if min_size is not None and min_size < 0:
        raise HTTPException(status_code=400, detail="min_size must be non-negative (>= 0)")
    if max_size is not None and max_size < 0:
        raise HTTPException(status_code=400, detail="max_size must be non-negative (>= 0)")
    if min_size is not None and max_size is not None and min_size > max_size:
        raise HTTPException(
            status_code=400,
            detail=f"min_size ({min_size}) cannot be greater than max_size ({max_size})",
        )
    if min_mtime is not None and max_mtime is not None and min_mtime > max_mtime:
        raise HTTPException(
            status_code=400,
            detail=f"min_mtime ({min_mtime.isoformat()}) cannot be greater than max_mtime ({max_mtime.isoformat()})",
        )

    def generate_ndjson() -> Generator[str, None, None]:
        start_time = time.time()
        count = 0

        try:
            # Parse tag IDs
            try:
                tag_id_list = _parse_tag_ids(tag_ids)
            except ValueError as e:
                yield json.dumps({"type": "error", "message": str(e), "partial_count": 0}) + "\n"
                return

            # Prepare filter criteria
            filter_criteria = FilterCriteria(
                path_id=path_id,
                storage_type=StorageType(storage_type.value) if storage_type else None,
                file_status=file_status,
                search=search,
                extension=extension,
                mime_type=mime_type,
                has_checksum=has_checksum,
                tag_id_list=tag_id_list,
                is_pinned=is_pinned,
                min_size=min_size,
                max_size=max_size,
                min_mtime=min_mtime,
                max_mtime=max_mtime,
                storage_location_id=storage_location_id,
                remote_peer_id=remote_peer_id,
                remote_only=remote_only,
                local_only=local_only,
            )

            if filter_criteria.remote_only:
                local_total_count = 0
                files_list = []
                has_more = False
                next_cursor = None
                valid_sort_fields = {}
            else:
                # Apply filters
                query = _apply_filters(
                    db.query(FileInventory),
                    db,
                    filter_criteria,
                )

                if filter_criteria.remote_peer_id is not None:
                    # Filter local files that also exist on the remote peer by matching checksums
                    peer_checksums_subquery = db.query(RemoteSharedFileCache.checksum).filter(
                        RemoteSharedFileCache.peer_id == filter_criteria.remote_peer_id,
                        RemoteSharedFileCache.checksum.isnot(None),
                    )
                    query = query.filter(FileInventory.checksum.in_(peer_checksums_subquery))

                local_total_count = query.count()

                # Sorting setup
                valid_sort_fields = {
                    "file_path": FileInventory.file_path,
                    "file_size": FileInventory.file_size,
                    "last_seen": FileInventory.last_seen,
                    "storage_type": FileInventory.storage_type,
                    "file_mtime": FileInventory.file_mtime,
                    "file_atime": FileInventory.file_atime,
                    "file_ctime": FileInventory.file_ctime,
                    "file_extension": FileInventory.file_extension,
                    "status": FileInventory.status,
                    "storage_location": ColdStorageLocation.name,
                }
                if sort_by == "storage_location":
                    query = query.outerjoin(
                        ColdStorageLocation,
                        FileInventory.cold_storage_location_id == ColdStorageLocation.id,
                    )
                sort_field = valid_sort_fields.get(sort_by, FileInventory.last_seen)
                is_descending = sort_order.lower() != "asc"

                # Cursor-based pagination
                if cursor:
                    try:
                        cursor_data = json.loads(base64.b64decode(cursor).decode("utf-8"))
                        query = _apply_cursor_pagination(
                            query, sort_field, cursor_data, is_descending
                        )
                    except (ValueError, json.JSONDecodeError) as e:
                        yield (
                            json.dumps(
                                {
                                    "type": "error",
                                    "message": f"Invalid cursor: {e}",
                                    "partial_count": 0,
                                }
                            )
                            + "\n"
                        )
                        return

                # Final ordering and execution
                if is_descending:
                    query = query.order_by(sort_field.desc(), FileInventory.id.desc())
                else:
                    query = query.order_by(sort_field.asc(), FileInventory.id.asc())

                files_list = list(query.limit(page_size + 1).all())
                has_more = len(files_list) > page_size
                if has_more:
                    files_list = files_list[:page_size]

                next_cursor = (
                    _generate_next_cursor(files_list, sort_by, valid_sort_fields)
                    if has_more
                    else None
                )

            # Metadata and Context
            paths_map = {p.id: p for p in db.query(MonitoredPath).all()}
            pinned_paths_set = {p.file_path for p in db.query(PinnedFile.file_path).all()}
            operation_lookup = {
                (op["path_id"], op.get("file_path"), op["operation"]): op
                for op in scan_progress_manager.get_all_current_operations()
            }
            cold_file_keys = {
                (file.path_id, file.file_path)
                for file in files_list
                if file.storage_type == StorageType.COLD
            }
            file_record_lookup = {}
            if cold_file_keys:
                file_record_lookup = {
                    (record.path_id, record.cold_storage_path): record
                    for record in db.query(FileRecord)
                    .filter(FileRecord.cold_storage_path.in_([key[1] for key in cold_file_keys]))
                    .all()
                    if (record.path_id, record.cold_storage_path) in cold_file_keys
                }

            if filter_criteria.local_only:
                visible_remote_rows = []
                remote_total_count = 0
            else:
                remote_query = db.query(RemoteSharedFileCache, P2PPeer).join(
                    P2PPeer, RemoteSharedFileCache.peer_id == P2PPeer.id
                )
                if filter_criteria.remote_peer_id is not None:
                    remote_query = remote_query.filter(P2PPeer.id == filter_criteria.remote_peer_id)
                if filter_criteria.path_id is not None:
                    remote_query = remote_query.filter(
                        RemoteSharedFileCache.path_id == filter_criteria.path_id
                    )
                if filter_criteria.storage_type is not None:
                    remote_query = remote_query.filter(
                        RemoteSharedFileCache.storage_type == filter_criteria.storage_type
                    )
                if filter_criteria.search:
                    search_params = parse_google_search(filter_criteria.search)

                    # Apply positive terms
                    for term in search_params.get("positive_terms", []):
                        escaped_term = escape_like_string(term)
                        remote_query = remote_query.filter(
                            or_(
                                RemoteSharedFileCache.file_path.ilike(
                                    f"%{escaped_term}%", escape="\\"
                                ),
                                RemoteSharedFileCache.display_file_path.ilike(
                                    f"%{escaped_term}%", escape="\\"
                                ),
                            )
                        )

                    # Apply negative terms
                    for term in search_params.get("negative_terms", []):
                        escaped_term = escape_like_string(term)
                        remote_query = remote_query.filter(
                            ~RemoteSharedFileCache.file_path.ilike(
                                f"%{escaped_term}%", escape="\\"
                            ),
                            ~RemoteSharedFileCache.display_file_path.ilike(
                                f"%{escaped_term}%", escape="\\"
                            ),
                        )

                    # Apply operators securely
                    if search_params.get("ext"):
                        ext = search_params["ext"]
                        if not ext.startswith("."):
                            ext = f".{ext}"
                        remote_query = remote_query.filter(
                            RemoteSharedFileCache.file_extension == ext.lower()
                        )

                    if search_params.get("mime"):
                        escaped_mime = escape_like_string(search_params["mime"])
                        remote_query = remote_query.filter(
                            RemoteSharedFileCache.mime_type.ilike(f"%{escaped_mime}%", escape="\\")
                        )

                    if search_params.get("path"):
                        escaped_path = escape_like_string(search_params["path"])
                        remote_query = remote_query.filter(
                            or_(
                                RemoteSharedFileCache.file_path.ilike(
                                    f"%{escaped_path}%", escape="\\"
                                ),
                                RemoteSharedFileCache.display_file_path.ilike(
                                    f"%{escaped_path}%", escape="\\"
                                ),
                            )
                        )

                    if search_params.get("size_val") is not None:
                        val = search_params["size_val"]
                        op = search_params["size_op"]
                        if op == ">":
                            remote_query = remote_query.filter(
                                RemoteSharedFileCache.file_size > val
                            )
                        elif op == "<":
                            remote_query = remote_query.filter(
                                RemoteSharedFileCache.file_size < val
                            )
                        else:
                            remote_query = remote_query.filter(
                                RemoteSharedFileCache.file_size == val
                            )
                if filter_criteria.extension:
                    ext = (
                        filter_criteria.extension
                        if filter_criteria.extension.startswith(".")
                        else f".{filter_criteria.extension}"
                    )
                    remote_query = remote_query.filter(
                        RemoteSharedFileCache.file_extension == ext.lower()
                    )
                if filter_criteria.mime_type:
                    escaped_mime = escape_like_string(filter_criteria.mime_type)
                    remote_query = remote_query.filter(
                        RemoteSharedFileCache.mime_type.ilike(f"%{escaped_mime}%", escape="\\")
                    )

                remote_rows = remote_query.all()
                aggregated_remote_rows: list[
                    tuple[RemoteSharedFileCache, P2PPeer, list[str], int]
                ] = []
                grouped_remote_rows: dict[tuple[str, str], dict[str, object]] = {}
                for remote_file, peer in remote_rows:
                    dedupe_key = _build_remote_dedupe_key(remote_file)
                    existing_group = grouped_remote_rows.get(dedupe_key)
                    if existing_group is None:
                        grouped_remote_rows[dedupe_key] = {
                            "remote_file": remote_file,
                            "peer": peer,
                            "peer_names": {peer.peer_name} if peer and peer.peer_name else set(),
                        }
                        continue

                    # Keep the freshest row for display metadata.
                    current_latest = existing_group["remote_file"]
                    current_latest_announced = (
                        current_latest.last_announced_at if current_latest else None
                    )
                    remote_last_announced = remote_file.last_announced_at
                    if remote_last_announced and (
                        current_latest_announced is None
                        or remote_last_announced > current_latest_announced
                    ):
                        existing_group["remote_file"] = remote_file
                        existing_group["peer"] = peer

                    if peer and peer.peer_name:
                        existing_group["peer_names"].add(peer.peer_name)

                for grouped_entry in grouped_remote_rows.values():
                    peer_names = sorted(grouped_entry["peer_names"])
                    aggregated_remote_rows.append(
                        (
                            grouped_entry["remote_file"],
                            grouped_entry["peer"],
                            peer_names,
                            len(peer_names) if peer_names else 1,
                        )
                    )

                # Hide remote rows that represent files already present locally on this page.
                # The local row will carry the peer count and peer list metadata.
                local_checksum_keys = {
                    str(local_file.checksum).lower()
                    for local_file in files_list
                    if local_file.checksum
                }
                visible_remote_rows = []
                for remote_file, peer, peer_names, peer_count in aggregated_remote_rows:
                    if (
                        remote_file.checksum
                        and str(remote_file.checksum).lower() in local_checksum_keys
                    ):
                        continue
                    visible_remote_rows.append((remote_file, peer, peer_names, peer_count))

                remote_total_count = len(visible_remote_rows)
                visible_remote_rows = visible_remote_rows[:page_size]

            # Build checksum->peer-name map for the rows shown on this page.
            # Count includes this local node when it has an active, shareable copy.
            checksum_peer_map: dict[str, set[str]] = {}
            checksum_keys: set[str] = set()
            for local_file in files_list:
                if local_file.checksum:
                    checksum_keys.add(str(local_file.checksum).lower())
            for remote_file, _peer, _peer_names, _peer_count in visible_remote_rows:
                if remote_file.checksum:
                    checksum_keys.add(str(remote_file.checksum).lower())

            if checksum_keys:
                remote_checksum_rows = (
                    db.query(RemoteSharedFileCache.checksum, P2PPeer.peer_name)
                    .join(P2PPeer, RemoteSharedFileCache.peer_id == P2PPeer.id)
                    .filter(RemoteSharedFileCache.checksum.isnot(None))
                    .all()
                )
                for checksum_value, peer_name in remote_checksum_rows:
                    if not checksum_value or not peer_name:
                        continue
                    checksum_key = str(checksum_value).lower()
                    if checksum_key in checksum_keys:
                        checksum_peer_map.setdefault(checksum_key, set()).add(peer_name)

                local_peer_name = settings.instance_name or "Local node"
                local_shared_checksum_rows = (
                    db.query(FileInventory.checksum)
                    .filter(
                        FileInventory.checksum.isnot(None),
                        FileInventory.status == FileStatus.ACTIVE,
                        FileInventory.is_shareable.is_(True),
                    )
                    .all()
                )
                for (checksum_value,) in local_shared_checksum_rows:
                    if not checksum_value:
                        continue
                    checksum_key = str(checksum_value).lower()
                    if checksum_key in checksum_keys:
                        checksum_peer_map.setdefault(checksum_key, set()).add(local_peer_name)

            # Build local-file availability hints for peers holding the same file.
            local_peer_availability: dict[int, set[str]] = {}
            if files_list:
                checksum_to_local_ids: dict[str, set[int]] = {}
                path_to_local_ids: dict[str, set[int]] = {}
                for local_file in files_list:
                    local_peer_availability[local_file.id] = set()
                    if local_file.checksum:
                        checksum_to_local_ids.setdefault(local_file.checksum, set()).add(
                            local_file.id
                        )
                    if local_file.file_path:
                        path_to_local_ids.setdefault(str(local_file.file_path), set()).add(
                            local_file.id
                        )

                match_clauses = []
                if checksum_to_local_ids:
                    match_clauses.append(
                        RemoteSharedFileCache.checksum.in_(checksum_to_local_ids.keys())
                    )
                if path_to_local_ids:
                    match_clauses.extend(
                        [
                            RemoteSharedFileCache.file_path.in_(path_to_local_ids.keys()),
                            RemoteSharedFileCache.display_file_path.in_(path_to_local_ids.keys()),
                        ]
                    )

                if match_clauses:
                    availability_rows = (
                        db.query(RemoteSharedFileCache, P2PPeer)
                        .join(P2PPeer, RemoteSharedFileCache.peer_id == P2PPeer.id)
                        .filter(or_(*match_clauses))
                        .all()
                    )

                    for remote_file, peer in availability_rows:
                        matched_local_ids: set[int] = set()
                        if remote_file.checksum:
                            matched_local_ids.update(
                                checksum_to_local_ids.get(remote_file.checksum, set())
                            )
                        if remote_file.file_path:
                            matched_local_ids.update(
                                path_to_local_ids.get(remote_file.file_path, set())
                            )
                        if remote_file.display_file_path:
                            matched_local_ids.update(
                                path_to_local_ids.get(remote_file.display_file_path, set())
                            )

                        for local_id in matched_local_ids:
                            local_peer_availability[local_id].add(peer.peer_name)

            yield (
                json.dumps(
                    {
                        "type": "metadata",
                        "total": local_total_count + remote_total_count,
                        "page_size": page_size,
                        "has_more": has_more,
                        "next_cursor": next_cursor,
                        "filters": {
                            "path_id": path_id,
                            "storage_type": storage_type.value if storage_type else None,
                            "status": file_status,
                            "search": search,
                            "tag_ids": tag_id_list,
                            "is_pinned": is_pinned,
                            "storage_location_id": storage_location_id,
                            "remote_peer_id": remote_peer_id,
                        },
                        "sort": {"by": sort_by, "order": sort_order},
                    }
                )
                + "\n"
            )

            # Stream results
            for file in files_list:
                try:
                    file_dict = _serialize_file(
                        file,
                        paths_map,
                        pinned_paths_set,
                        operation_lookup,
                        file_record_lookup,
                    )
                    if file.checksum:
                        peer_names = sorted(
                            checksum_peer_map.get(str(file.checksum).lower(), set())
                        )
                    else:
                        peer_names = sorted(local_peer_availability.get(file.id, set()))
                    file_dict["also_available_on_peer_count"] = len(peer_names)
                    file_dict["also_available_on_peers"] = peer_names
                    yield json.dumps({"type": "file", "data": file_dict}) + "\n"
                    count += 1
                except Exception as e:
                    logger.warning(f"Error serializing file {file.id}: {e}")

            for remote_file, peer, peer_names, peer_count in visible_remote_rows:
                try:
                    if remote_file.checksum:
                        network_peer_names = sorted(
                            checksum_peer_map.get(str(remote_file.checksum).lower(), set())
                        )
                    else:
                        network_peer_names = peer_names
                    effective_peer_names = network_peer_names if network_peer_names else peer_names
                    effective_peer_count = (
                        len(effective_peer_names) if effective_peer_names else peer_count
                    )
                    file_dict = _serialize_remote_cached_file(
                        remote_file,
                        peer,
                        peer_count=effective_peer_count,
                        peer_names=effective_peer_names,
                    )
                    yield json.dumps({"type": "file", "data": file_dict}) + "\n"
                    count += 1
                except Exception as e:
                    logger.warning(
                        "Error serializing remote cached file %s from peer %s: %s",
                        remote_file.id,
                        peer.id,
                        e,
                    )

            yield (
                json.dumps(
                    {
                        "type": "complete",
                        "count": count,
                        "duration_ms": int((time.time() - start_time) * 1000),
                        "has_more": has_more,
                        "next_cursor": next_cursor,
                    }
                )
                + "\n"
            )

        except Exception as e:
            logger.exception("Error streaming files")
            yield json.dumps({"type": "error", "message": str(e), "partial_count": count}) + "\n"

    return StreamingResponse(
        generate_ndjson(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/move", status_code=status.HTTP_202_ACCEPTED)
def move_file(
    request: FileMoveRequest,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    """Move a file on-demand."""
    try:
        source = Path(request.source_path).resolve()
        destination = Path(request.destination_path).resolve()
    except (OSError, ValueError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid path: {e!s}",
        ) from e

    # Security check: verify source and destination permissions
    check_path_permission(db, current_user, source)
    check_path_permission(db, current_user, destination)

    if not source.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Source file does not exist: {request.source_path}",
        )

    destination.parent.mkdir(parents=True, exist_ok=True)

    success, error = FileMover.move_file(source, destination, request.operation_type)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to move file: {error}",
        )

    try:
        file_size = destination.stat().st_size if destination.exists() else source.stat().st_size

        existing_record = (
            db.query(FileRecord)
            .filter(
                (FileRecord.original_path == str(source))
                | (FileRecord.cold_storage_path == str(destination))
            )
            .first()
        )

        if existing_record:
            existing_record.cold_storage_path = str(destination)
            existing_record.file_size = file_size
            existing_record.operation_type = request.operation_type
        else:
            file_record = FileRecord(
                path_id=None,
                original_path=str(source),
                cold_storage_path=str(destination),
                file_size=file_size,
                operation_type=request.operation_type,
                criteria_matched=None,
            )
            db.add(file_record)
        db.commit()
    except Exception:
        db.rollback()

    return {"message": "File moved successfully", "destination": str(destination)}


@router.get("/browse")
def browse_files(
    db: Annotated[Session, Depends(get_db)],
    directory: str,
    storage_type: str | None = "hot",
):
    """Browse files in a directory. Restricted to configured paths."""
    try:
        try:
            # Resolve the path to handle any '..' or symlinks
            resolved_path = normalize_client_path(directory)
        except (OSError, ValueError) as err:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid directory path",
            ) from err

        # SECURITY: Validate that the requested path is within a configured monitored path or storage location
        monitored_paths = db.query(MonitoredPath.source_path).all()
        storage_paths = db.query(ColdStorageLocation.path).all()

        allowed_bases = [Path(p[0]).resolve() for p in monitored_paths] + [
            Path(p[0]).resolve() for p in storage_paths
        ]

        is_allowed = False
        for base in allowed_bases:
            try:
                # Check if resolved_path is base or a subdirectory of base
                resolved_path.relative_to(base)
                is_allowed = True
                break
            except ValueError:
                continue

        if not is_allowed:
            logger.warning("Unauthorized directory browse attempt")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Directory is not within a configured monitored path or storage location",
            )

        if not resolved_path.exists() or not resolved_path.is_dir():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Directory does not exist",
            )

        dir_path = resolved_path
        files = []
        dirs = []

        for item in dir_path.iterdir():
            try:
                stat_info = item.stat()
                item_info = {
                    "name": item.name,
                    "path": str(item),
                    "size": stat_info.st_size if item.is_file() else 0,
                    "is_file": item.is_file(),
                    "is_dir": item.is_dir(),
                    "modified": stat_info.st_mtime,
                }

                if item.is_file():
                    files.append(item_info)
                else:
                    dirs.append(item_info)
            except (OSError, PermissionError):
                continue

        return {
            "directory": directory,
            "storage_type": storage_type,
            "files": sorted(files, key=lambda x: x["name"]),
            "directories": sorted(dirs, key=lambda x: x["name"]),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error browsing directory",
        ) from e


@router.post("/thaw/{inventory_id}")
def thaw_file(inventory_id: int, db: Annotated[Session, Depends(get_db)], pin: bool = False):
    """Thaw a file (move back from cold storage to hot storage)."""
    inventory_entry = (
        db.query(FileInventory)
        .with_for_update()
        .filter(FileInventory.id == inventory_id, FileInventory.storage_type == StorageType.COLD)
        .first()
    )

    if not inventory_entry:
        existing = db.query(FileInventory).filter(FileInventory.id == inventory_id).first()
        if existing and existing.storage_type == StorageType.HOT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="File is already in hot storage or thaw has already completed",
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File inventory entry with id {inventory_id} not found in cold storage",
        )

    if inventory_entry.status == FileStatus.MIGRATING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="File thaw is already in progress",
        )

    file_record = (
        db.query(FileRecord)
        .filter(
            (FileRecord.cold_storage_path == inventory_entry.file_path)
            | (
                (FileRecord.path_id == inventory_entry.path_id)
                & (FileRecord.original_path == inventory_entry.file_path)
            )
        )
        .first()
    )

    if not file_record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No file record found for inventory entry {inventory_id}",
        )

    inventory_entry.status = FileStatus.MIGRATING
    db.commit()

    success, error = FileThawer.thaw_file(file_record, pin=pin, db=db)

    if not success:
        refreshed_entry = db.query(FileInventory).filter(FileInventory.id == inventory_id).first()
        if refreshed_entry and refreshed_entry.storage_type == StorageType.COLD:
            refreshed_entry.status = FileStatus.ACTIVE
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=error or "Failed to thaw file"
        )

    inventory_entry.status = "active"
    db.commit()

    return {
        "message": f"File thawed successfully{' and pinned' if pin else ''}",
        "inventory_id": inventory_id,
        "pinned": pin,
    }


@router.get("/freeze/{inventory_id}/options")
def get_freeze_options(inventory_id: int, db: Annotated[Session, Depends(get_db)]):
    """Get available cold storage locations for freezing a file."""
    inventory_entry = (
        db.query(FileInventory)
        .filter(FileInventory.id == inventory_id, FileInventory.storage_type == StorageType.HOT)
        .first()
    )

    if not inventory_entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File inventory entry with id {inventory_id} not found in hot storage",
        )

    monitored_path = (
        db.query(MonitoredPath).filter(MonitoredPath.id == inventory_entry.path_id).first()
    )

    if not monitored_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Monitored path not found for inventory entry {inventory_id}",
        )

    available_locations = []
    for loc in monitored_path.storage_locations:
        backend = get_backend(loc)
        caps = backend.capabilities()
        is_valid, _validation_error = backend.validate_location(loc)
        op = (
            loc.operation_mode.value
            if hasattr(loc.operation_mode, "value")
            else str(loc.operation_mode)
        )
        op_supported = (
            (op == "move" and caps.supports_move)
            or (op == "copy" and caps.supports_copy)
            or (op == "symlink" and caps.supports_symlink)
        )
        available_locations.append(
            {
                "id": loc.id,
                "name": loc.name,
                "path": loc.path,
                "backend_type": (
                    loc.backend_type.value
                    if hasattr(loc.backend_type, "value")
                    else str(loc.backend_type)
                ),
                "operation_mode": (
                    loc.operation_mode.value
                    if hasattr(loc.operation_mode, "value")
                    else str(loc.operation_mode)
                ),
                "capabilities": {
                    "supports_move": caps.supports_move,
                    "supports_copy": caps.supports_copy,
                    "supports_symlink": caps.supports_symlink,
                },
                "available": bool(is_valid and op_supported),
            }
        )

    return {
        "inventory_id": inventory_id,
        "file_path": inventory_entry.file_path,
        "available_locations": available_locations,
        "can_freeze": len(available_locations) > 0,
    }


@router.post("/freeze/{inventory_id}")
def freeze_file(
    inventory_id: int,
    db: Annotated[Session, Depends(get_db)],
    storage_location_id: int = FastAPIQuery(..., description="Target cold storage location ID"),
    pin: bool = FastAPIQuery(False, description="Pin file after freezing"),
):
    """
    Freeze a file (move from hot storage to cold storage).

    Moves the file to the specified cold storage location and optionally
    pins it to prevent automatic thawing.
    """
    # Get the file from inventory
    inventory_entry = (
        db.query(FileInventory)
        .filter(FileInventory.id == inventory_id, FileInventory.storage_type == StorageType.HOT)
        .first()
    )

    if not inventory_entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File inventory entry with id {inventory_id} not found in hot storage",
        )

    # Get the monitored path
    monitored_path = (
        db.query(MonitoredPath).filter(MonitoredPath.id == inventory_entry.path_id).first()
    )

    if not monitored_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Monitored path not found for inventory entry {inventory_id}",
        )

    # Validate storage location belongs to this path
    target_location = None
    for loc in monitored_path.storage_locations:
        if loc.id == storage_location_id:
            target_location = loc
            break

    if not target_location:
        valid_ids = [loc.id for loc in monitored_path.storage_locations]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Storage location {storage_location_id} is not associated with this path. Valid locations: {valid_ids}",
        )

    backend = get_backend(target_location)
    is_valid, validation_error = backend.validate_location(target_location)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=validation_error
            or f"Storage location {target_location.name} is not accessible: {target_location.path}",
        )

    # Freeze the file
    success, error, cold_path = FileFreezer.freeze_file(
        file=inventory_entry,
        monitored_path=monitored_path,
        storage_location=target_location,
        pin=pin,
        db=db,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=error or "Failed to freeze file",
        )

    return {
        "message": f"File frozen successfully{' and pinned' if pin else ''}",
        "inventory_id": inventory_id,
        "cold_storage_path": cold_path,
        "storage_location": {"id": target_location.id, "name": target_location.name},
        "pinned": pin,
    }


@router.post("/relocate/{inventory_id}", status_code=status.HTTP_202_ACCEPTED)
def relocate_file(
    inventory_id: int, request: FileRelocateRequest, db: Annotated[Session, Depends(get_db)]
):
    """
    Start an async relocation of a file from one cold storage location to another.

    Returns 202 Accepted with a task_id that can be polled for status.
    """
    from app.services.relocation_manager import relocation_manager

    inventory_entry = (
        db.query(FileInventory)
        .filter(FileInventory.id == inventory_id, FileInventory.storage_type == StorageType.COLD)
        .first()
    )

    if not inventory_entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File inventory entry with id {inventory_id} not found in cold storage",
        )

    monitored_path = (
        db.query(MonitoredPath).filter(MonitoredPath.id == inventory_entry.path_id).first()
    )

    if not monitored_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Monitored path not found for inventory entry {inventory_id}",
        )

    target_location = (
        db.query(ColdStorageLocation)
        .filter(ColdStorageLocation.id == request.target_storage_location_id)
        .first()
    )

    if not target_location:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Target storage location with id {request.target_storage_location_id} not found",
        )

    path_location_ids = [loc.id for loc in monitored_path.storage_locations]
    if request.target_storage_location_id not in path_location_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Target storage location is not associated with this path. Valid locations: {path_location_ids}",
        )

    current_file_path = Path(inventory_entry.file_path)
    if not current_file_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Source file does not exist: {inventory_entry.file_path}",
        )

    current_location = None
    if inventory_entry.cold_storage_location_id:
        current_location = next(
            (
                loc
                for loc in monitored_path.storage_locations
                if loc.id == inventory_entry.cold_storage_location_id
            ),
            None,
        )
    if not current_location:
        for loc in monitored_path.storage_locations:
            if inventory_entry.file_path.startswith(loc.path):
                current_location = loc
                break

    if not current_location:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not determine current storage location for file",
        )

    if current_location.id == request.target_storage_location_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File is already in the target storage location",
        )

    file_size = current_file_path.stat().st_size

    # Set status to MIGRATING immediately
    inventory_entry.status = FileStatus.MIGRATING
    db.commit()
    logger.info(f"Set file {inventory_id} status to MIGRATING (task pending)")

    try:
        task_id = relocation_manager.create_task(
            inventory_id=inventory_id,
            file_path=inventory_entry.file_path,
            file_size=file_size,
            source_location_id=current_location.id,
            source_location_name=current_location.name,
            target_location_id=target_location.id,
            target_location_name=target_location.name,
        )
    except ValueError as e:
        inventory_entry.status = FileStatus.ACTIVE
        db.commit()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e

    return {
        "message": "Relocation task created",
        "task_id": task_id,
        "inventory_id": inventory_id,
        "source_location": {"id": current_location.id, "name": current_location.name},
        "target_location": {"id": target_location.id, "name": target_location.name},
    }


@router.get("/relocate/{inventory_id}/options")
def get_relocate_options(inventory_id: int, db: Annotated[Session, Depends(get_db)]):
    """Get available cold storage locations for relocating a file."""
    inventory_entry = (
        db.query(FileInventory)
        .filter(FileInventory.id == inventory_id, FileInventory.storage_type == StorageType.COLD)
        .first()
    )

    if not inventory_entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File inventory entry with id {inventory_id} not found in cold storage",
        )

    monitored_path = (
        db.query(MonitoredPath).filter(MonitoredPath.id == inventory_entry.path_id).first()
    )

    if not monitored_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Monitored path not found for inventory entry {inventory_id}",
        )

    current_location_id = inventory_entry.cold_storage_location_id
    if current_location_id is None:
        for loc in monitored_path.storage_locations:
            if inventory_entry.file_path.startswith(loc.path):
                current_location_id = loc.id
                break

    available_locations = [
        {
            "id": loc.id,
            "name": loc.name,
            "path": loc.path,
            "is_current": loc.id == current_location_id,
        }
        for loc in monitored_path.storage_locations
    ]

    return {
        "inventory_id": inventory_id,
        "file_path": inventory_entry.file_path,
        "current_location_id": current_location_id,
        "available_locations": available_locations,
        "can_relocate": len([loc for loc in available_locations if not loc["is_current"]]) > 0,
    }


@router.get("/relocate/tasks")
def get_relocation_tasks(
    active_only: bool = FastAPIQuery(
        False, description="Only return active (pending/running) tasks"
    ),
    limit: int = FastAPIQuery(20, ge=1, le=100, description="Maximum number of tasks to return"),
):
    """Get list of relocation tasks."""
    from app.services.relocation_manager import relocation_manager

    if active_only:
        tasks = relocation_manager.get_all_active_tasks()
    else:
        tasks = relocation_manager.get_recent_tasks(limit=limit)

    return {"tasks": tasks, "count": len(tasks)}


@router.get("/relocate/tasks/{task_id}")
def get_relocation_task_status(task_id: str):
    """Get the status of a specific relocation task."""
    from app.services.relocation_manager import relocation_manager

    task = relocation_manager.get_task(task_id)

    if not task:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Relocation task {task_id} not found"
        )

    return task


@router.get("/relocate/{inventory_id}/status")
def get_file_relocation_status(inventory_id: int):
    """Get the relocation status for a specific file."""
    from app.services.relocation_manager import relocation_manager

    task = relocation_manager.get_task_for_inventory(inventory_id)

    return {"inventory_id": inventory_id, "has_active_task": task is not None, "task": task}


@router.post("/metadata/backfill", status_code=status.HTTP_200_OK)
def backfill_metadata(
    db: Annotated[Session, Depends(get_db)],
    path_id: int | None = None,
    batch_size: int = FastAPIQuery(100, ge=1, le=1000, description="Files to process per batch"),
    compute_checksum: bool = FastAPIQuery(True, description="Whether to compute file checksums"),
):
    """Backfill metadata (extension, MIME type, checksum) for existing files."""
    from app.services.metadata_backfill import MetadataBackfillService

    service = MetadataBackfillService(db)

    if path_id:
        result = service.backfill_path(
            path_id=path_id, batch_size=batch_size, compute_checksum=compute_checksum
        )
    else:
        result = service.backfill_all(batch_size=batch_size, compute_checksum=compute_checksum)

    return {"success": True, "message": "Metadata backfill completed", **result}


# Bulk Operations Endpoints


@router.post("/bulk/thaw", response_model=BulkActionResponse)
def bulk_thaw_files(
    request: BulkFileActionRequest,
    db: Annotated[Session, Depends(get_db)],
    pin: bool = FastAPIQuery(False, description="Pin files after thawing"),
):
    """
    Bulk thaw multiple files from cold storage to hot storage.

    Only files that are currently in cold storage will be processed.
    """
    results = []
    successful = 0
    failed = 0

    for file_id in request.file_ids:
        try:
            # Get the file from inventory
            inventory_entry = (
                db.query(FileInventory)
                .filter(FileInventory.id == file_id, FileInventory.storage_type == StorageType.COLD)
                .first()
            )

            if not inventory_entry:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=False, message="File not found in cold storage"
                    )
                )
                failed += 1
                continue

            # Get the file record
            file_record = (
                db.query(FileRecord)
                .filter(
                    (FileRecord.cold_storage_path == inventory_entry.file_path)
                    | (
                        (FileRecord.path_id == inventory_entry.path_id)
                        & (FileRecord.original_path == inventory_entry.file_path)
                    )
                )
                .first()
            )

            if not file_record:
                results.append(
                    BulkActionResult(file_id=file_id, success=False, message="No file record found")
                )
                failed += 1
                continue

            # Thaw the file
            success, error = FileThawer.thaw_file(file_record, pin=pin, db=db)

            if success:
                inventory_entry.status = FileStatus.ACTIVE
                db.commit()
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=True, message="File thawed successfully"
                    )
                )
                successful += 1
            else:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=False, message=error or "Failed to thaw file"
                    )
                )
                failed += 1

        except Exception as e:
            logger.exception(f"Error thawing file {file_id}")
            results.append(BulkActionResult(file_id=file_id, success=False, message=str(e)))
            failed += 1

    return BulkActionResponse(
        total=len(request.file_ids), successful=successful, failed=failed, results=results
    )


@router.post("/bulk/freeze", response_model=BulkActionResponse)
def bulk_freeze_files(request: BulkFreezeRequest, db: Annotated[Session, Depends(get_db)]):
    """
    Bulk freeze multiple files from hot storage to cold storage.

    All files must belong to monitored paths that have the specified
    storage location configured.
    """
    results = []
    successful = 0
    failed = 0

    # Validate storage location exists
    target_location = (
        db.query(ColdStorageLocation)
        .filter(ColdStorageLocation.id == request.storage_location_id)
        .first()
    )

    if not target_location:
        return BulkActionResponse(
            total=len(request.file_ids),
            successful=0,
            failed=len(request.file_ids),
            results=[
                BulkActionResult(
                    file_id=fid,
                    success=False,
                    message=f"Storage location {request.storage_location_id} not found",
                )
                for fid in request.file_ids
            ],
        )

    # Check storage location is accessible
    if not Path(target_location.path).exists():
        return BulkActionResponse(
            total=len(request.file_ids),
            successful=0,
            failed=len(request.file_ids),
            results=[
                BulkActionResult(
                    file_id=fid,
                    success=False,
                    message=f"Storage location {target_location.name} is not accessible",
                )
                for fid in request.file_ids
            ],
        )

    for file_id in request.file_ids:
        try:
            # Get the file from inventory
            inventory_entry = (
                db.query(FileInventory)
                .filter(FileInventory.id == file_id, FileInventory.storage_type == StorageType.HOT)
                .first()
            )

            if not inventory_entry:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=False, message="File not found in hot storage"
                    )
                )
                failed += 1
                continue

            # Get the monitored path
            monitored_path = (
                db.query(MonitoredPath).filter(MonitoredPath.id == inventory_entry.path_id).first()
            )

            if not monitored_path:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=False, message="Monitored path not found"
                    )
                )
                failed += 1
                continue

            # Validate storage location belongs to this path
            path_location_ids = [loc.id for loc in monitored_path.storage_locations]
            if request.storage_location_id not in path_location_ids:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message="Storage location not associated with this path",
                    )
                )
                failed += 1
                continue

            # Freeze the file
            success, error, _cold_path = FileFreezer.freeze_file(
                file=inventory_entry,
                monitored_path=monitored_path,
                storage_location=target_location,
                pin=request.pin,
                db=db,
            )

            if success:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=True,
                        message=f"File frozen to {target_location.name}",
                    )
                )
                successful += 1
            else:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=False, message=error or "Failed to freeze file"
                    )
                )
                failed += 1

        except Exception as e:
            logger.exception(f"Error freezing file {file_id}")
            results.append(BulkActionResult(file_id=file_id, success=False, message=str(e)))
            failed += 1

    return BulkActionResponse(
        total=len(request.file_ids), successful=successful, failed=failed, results=results
    )


@router.post("/bulk/relocate", response_model=BulkActionResponse)
def bulk_relocate_files(request: BulkRelocateRequest, db: Annotated[Session, Depends(get_db)]):
    """
    Bulk relocate cold storage files to another cold storage location.

    Files whose monitored path is not associated with the selected target location
    will be skipped and reported as failures.
    """
    from app.services.relocation_manager import relocation_manager

    target_location = (
        db.query(ColdStorageLocation)
        .filter(ColdStorageLocation.id == request.target_storage_location_id)
        .first()
    )

    if not target_location:
        return BulkActionResponse(
            total=len(request.file_ids),
            successful=0,
            failed=len(request.file_ids),
            results=[
                BulkActionResult(
                    file_id=file_id,
                    success=False,
                    message=f"Target storage location with id {request.target_storage_location_id} not found",
                )
                for file_id in request.file_ids
            ],
        )

    results = []
    successful = 0
    failed = 0

    for file_id in request.file_ids:
        inventory_entry = None
        try:
            inventory_entry = (
                db.query(FileInventory)
                .filter(FileInventory.id == file_id, FileInventory.storage_type == StorageType.COLD)
                .first()
            )

            if not inventory_entry:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message="File not found in cold storage",
                    )
                )
                failed += 1
                continue

            monitored_path = (
                db.query(MonitoredPath).filter(MonitoredPath.id == inventory_entry.path_id).first()
            )
            if not monitored_path:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message="Monitored path not found",
                    )
                )
                failed += 1
                continue

            path_location_ids = [loc.id for loc in monitored_path.storage_locations]
            if request.target_storage_location_id not in path_location_ids:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message="Target storage location is not associated with this path",
                    )
                )
                failed += 1
                continue

            current_file_path = Path(inventory_entry.file_path)
            if not current_file_path.exists():
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message=f"Source file does not exist: {inventory_entry.file_path}",
                    )
                )
                failed += 1
                continue

            current_location = None
            if inventory_entry.cold_storage_location_id:
                current_location = next(
                    (
                        loc
                        for loc in monitored_path.storage_locations
                        if loc.id == inventory_entry.cold_storage_location_id
                    ),
                    None,
                )
            if not current_location:
                for loc in monitored_path.storage_locations:
                    if inventory_entry.file_path.startswith(loc.path):
                        current_location = loc
                        break

            if not current_location:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message="Could not determine current storage location for file",
                    )
                )
                failed += 1
                continue

            if current_location.id == request.target_storage_location_id:
                results.append(
                    BulkActionResult(
                        file_id=file_id,
                        success=False,
                        message="File is already in the target storage location",
                    )
                )
                failed += 1
                continue

            file_size = current_file_path.stat().st_size
            inventory_entry.status = FileStatus.MIGRATING
            db.commit()

            task_id = relocation_manager.create_task(
                inventory_id=file_id,
                file_path=inventory_entry.file_path,
                file_size=file_size,
                source_location_id=current_location.id,
                source_location_name=current_location.name,
                target_location_id=target_location.id,
                target_location_name=target_location.name,
            )

            results.append(
                BulkActionResult(
                    file_id=file_id,
                    success=True,
                    message=f"Relocation task created: {task_id}",
                )
            )
            successful += 1
        except ValueError as e:
            if inventory_entry:
                inventory_entry.status = FileStatus.ACTIVE
                db.commit()
            results.append(BulkActionResult(file_id=file_id, success=False, message=str(e)))
            failed += 1
        except Exception as e:
            logger.exception("Error in bulk relocate operation for file %s", file_id)
            results.append(BulkActionResult(file_id=file_id, success=False, message=str(e)))
            failed += 1

    return BulkActionResponse(
        total=len(request.file_ids), successful=successful, failed=failed, results=results
    )


@router.post("/bulk/pin", response_model=BulkActionResponse)
def bulk_pin_files(request: BulkFileActionRequest, db: Annotated[Session, Depends(get_db)]):
    """
    Bulk pin multiple files to exclude them from automatic scan operations.
    """
    results = []
    successful = 0
    failed = 0

    try:
        # Get unique IDs to fetch
        unique_ids = list(set(request.file_ids))

        # Fetch all files
        files = db.query(FileInventory).filter(FileInventory.id.in_(unique_ids)).all()
        files_map = {f.id: f for f in files}

        # Find existing pins
        paths_previously_pinned = set()
        if files:
            file_paths = [f.file_path for f in files]
            existing_pins = db.query(PinnedFile).filter(PinnedFile.file_path.in_(file_paths)).all()
            paths_previously_pinned = {p.file_path for p in existing_pins}

        # Identify files to pin
        files_to_pin = []
        paths_just_pinned = set()

        for file in files:
            if file.file_path not in paths_previously_pinned:
                files_to_pin.append(file)
                paths_just_pinned.add(file.file_path)

        # Bulk insert new pins
        if files_to_pin:
            new_pins = [PinnedFile(path_id=f.path_id, file_path=f.file_path) for f in files_to_pin]
            db.bulk_save_objects(new_pins)
            db.commit()

        # Generate results (preserving order and handling duplicates)
        seen_paths = set()

        for file_id in request.file_ids:
            if file_id not in files_map:
                results.append(
                    BulkActionResult(file_id=file_id, success=False, message="File not found")
                )
                failed += 1
                continue

            file = files_map[file_id]
            file_path = file.file_path

            if file_path in paths_just_pinned:
                if file_path in seen_paths:
                    # It was pinned in this request, but this is a duplicate reference
                    results.append(
                        BulkActionResult(
                            file_id=file_id, success=True, message="File already pinned"
                        )
                    )
                else:
                    results.append(
                        BulkActionResult(
                            file_id=file_id, success=True, message="File pinned successfully"
                        )
                    )
            elif file_path in paths_previously_pinned:
                results.append(
                    BulkActionResult(file_id=file_id, success=True, message="File already pinned")
                )
            else:
                # Should not happen if logic is correct
                results.append(
                    BulkActionResult(file_id=file_id, success=False, message="Unknown error")
                )
                failed += 1
                continue

            successful += 1
            seen_paths.add(file_path)

    except Exception as e:
        db.rollback()
        logger.exception("Error in bulk pin operation")
        # If the bulk operation fails, we mark everything not yet processed as failed
        processed_count = len(results)
        for i in range(processed_count, len(request.file_ids)):
            file_id = request.file_ids[i]
            results.append(BulkActionResult(file_id=file_id, success=False, message=str(e)))
            failed += 1

    return BulkActionResponse(
        total=len(request.file_ids), successful=successful, failed=failed, results=results
    )


@router.post("/bulk/unpin", response_model=BulkActionResponse)
def bulk_unpin_files(request: BulkFileActionRequest, db: Annotated[Session, Depends(get_db)]):
    """
    Bulk unpin multiple files to allow automatic scan operations.
    """
    results = []
    successful = 0
    failed = 0

    try:
        # Get unique IDs to fetch
        unique_ids = list(set(request.file_ids))

        # Fetch all files
        files = db.query(FileInventory).filter(FileInventory.id.in_(unique_ids)).all()
        files_map = {f.id: f for f in files}

        if files:
            # Find existing pins
            file_paths = [f.file_path for f in files]
            existing_pins = db.query(PinnedFile).filter(PinnedFile.file_path.in_(file_paths)).all()
            paths_pinned = {p.file_path for p in existing_pins}

            # Bulk delete pins
            if existing_pins:
                pin_ids_to_delete = [p.id for p in existing_pins]
                db.query(PinnedFile).filter(PinnedFile.id.in_(pin_ids_to_delete)).delete(
                    synchronize_session=False
                )
                db.commit()
        else:
            paths_pinned = set()

        # Generate results
        for file_id in request.file_ids:
            if file_id not in files_map:
                results.append(
                    BulkActionResult(file_id=file_id, success=False, message="File not found")
                )
                failed += 1
                continue

            file = files_map[file_id]
            file_path = file.file_path

            if file_path in paths_pinned:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=True, message="File unpinned successfully"
                    )
                )
                # Remove from set to handle duplicates in request correctly (though typically idempotent)
                # If we have duplicate file_ids pointing to same path, first is "unpinned", second is "not pinned"
                # But wait, logic: "File unpinned successfully" vs "File not pinned".
                # If I delete it, it is gone. Next time I check, it is "not pinned".
                # To match loop behavior:
                # Loop: 1. Unpin (Success). 2. Unpin (Not pinned).
                # Here: We delete once.
                # So we should mark the first occurrence as "Unpinned", subsequent as "Not pinned".
                if file_path in paths_pinned:
                    paths_pinned.remove(file_path)
            else:
                results.append(
                    BulkActionResult(file_id=file_id, success=True, message="File not pinned")
                )

            successful += 1

    except Exception as e:
        db.rollback()
        logger.exception("Error in bulk unpin operation")
        processed_count = len(results)
        for i in range(processed_count, len(request.file_ids)):
            file_id = request.file_ids[i]
            results.append(BulkActionResult(file_id=file_id, success=False, message=str(e)))
            failed += 1

    return BulkActionResponse(
        total=len(request.file_ids), successful=successful, failed=failed, results=results
    )


@router.post("/bulk/delete", response_model=BulkActionResponse)
def bulk_delete_files(
    request: BulkFileActionRequest,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(PermissionChecker("admin"))],
):
    """
    Bulk delete files from DB (cleanup).
    """
    results = []
    successful = 0
    failed = 0

    for file_id in request.file_ids:
        try:
            # Get the file from inventory
            inventory_entry = db.query(FileInventory).filter(FileInventory.id == file_id).first()

            if not inventory_entry:
                results.append(
                    BulkActionResult(
                        file_id=file_id, success=False, message="File not found in inventory"
                    )
                )
                failed += 1
                continue

            # Find and delete matching FileRecord if one exists
            file_record = (
                db.query(FileRecord)
                .filter(
                    (FileRecord.cold_storage_path == inventory_entry.file_path)
                    | (
                        (FileRecord.path_id == inventory_entry.path_id)
                        & (FileRecord.original_path == inventory_entry.file_path)
                    )
                )
                .first()
            )
            if file_record:
                db.delete(file_record)

            db.delete(inventory_entry)
            db.commit()

            results.append(
                BulkActionResult(file_id=file_id, success=True, message="File deleted successfully")
            )
            successful += 1

        except Exception as e:
            db.rollback()
            results.append(
                BulkActionResult(
                    file_id=file_id, success=False, message=f"Error deleting file: {e!s}"
                )
            )
            failed += 1

    return BulkActionResponse(
        total=len(request.file_ids),
        successful=successful,
        failed=failed,
        results=results,
    )


@router.post("/{inventory_id}/pin", status_code=status.HTTP_200_OK)
def pin_file(inventory_id: int, db: Annotated[Session, Depends(get_db)]):
    """
    Pin a file to exclude it from automatic scan operations.

    Pinned files will not be moved to cold storage or thawed automatically
    during scheduled scans.
    """
    # Get the file from inventory
    file = db.query(FileInventory).filter(FileInventory.id == inventory_id).first()
    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File with inventory id {inventory_id} not found",
        )

    # Check if already pinned
    existing_pin = db.query(PinnedFile).filter(PinnedFile.file_path == file.file_path).first()

    if existing_pin:
        return {
            "message": "File is already pinned",
            "inventory_id": inventory_id,
            "file_path": file.file_path,
            "is_pinned": True,
        }

    # Create new pin
    pinned = PinnedFile(path_id=file.path_id, file_path=file.file_path)
    db.add(pinned)
    db.commit()

    logger.info(f"Pinned file: {file.file_path}")

    return {
        "message": "File pinned successfully",
        "inventory_id": inventory_id,
        "file_path": file.file_path,
        "is_pinned": True,
    }


@router.delete("/{inventory_id}/pin", status_code=status.HTTP_200_OK)
def unpin_file(inventory_id: int, db: Annotated[Session, Depends(get_db)]):
    """
    Remove pin from a file, allowing automatic scan operations.

    The file will be subject to normal scan criteria again and may be
    moved to cold storage or thawed automatically.
    """
    # Get the file from inventory
    file = db.query(FileInventory).filter(FileInventory.id == inventory_id).first()
    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File with inventory id {inventory_id} not found",
        )

    # Find and delete the pin
    pin = db.query(PinnedFile).filter(PinnedFile.file_path == file.file_path).first()

    if not pin:
        return {
            "message": "File is not pinned",
            "inventory_id": inventory_id,
            "file_path": file.file_path,
            "is_pinned": False,
        }

    db.delete(pin)
    db.commit()

    logger.info(f"Unpinned file: {file.file_path}")

    return {
        "message": "File unpinned successfully",
        "inventory_id": inventory_id,
        "file_path": file.file_path,
        "is_pinned": False,
    }


@router.post("/{inventory_id}/share", status_code=status.HTTP_200_OK)
def set_file_shareability(
    inventory_id: int,
    payload: ShareToggleRequest,
    background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
):
    """Set whether a local file should be announced to P2P peers."""
    file = db.query(FileInventory).filter(FileInventory.id == inventory_id).first()
    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File with inventory id {inventory_id} not found",
        )

    file.is_shareable = payload.is_shareable
    db.commit()
    db.refresh(file)
    background_tasks.add_task(p2p_service.sync_all_peer_manifests, db)
    return {
        "message": "Shareability updated",
        "inventory_id": file.id,
        "is_shareable": file.is_shareable,
    }


@router.post("/bulk/share", response_model=BulkActionResponse)
def bulk_set_file_shareability(
    request: BulkShareToggleRequest,
    background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
):
    """Bulk update file shareability for local files."""
    results: list[BulkActionResult] = []
    successful = 0
    failed = 0

    for file_id in request.file_ids:
        file = db.query(FileInventory).filter(FileInventory.id == file_id).first()
        if not file:
            failed += 1
            results.append(
                BulkActionResult(file_id=file_id, success=False, message="File not found")
            )
            continue

        file.is_shareable = request.is_shareable
        successful += 1
        results.append(BulkActionResult(file_id=file_id, success=True))

    db.commit()
    background_tasks.add_task(p2p_service.sync_all_peer_manifests, db)
    return BulkActionResponse(
        total=len(request.file_ids),
        successful=successful,
        failed=failed,
        results=results,
    )
