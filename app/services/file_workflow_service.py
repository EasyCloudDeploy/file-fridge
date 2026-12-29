"""Unified file workflow service - scanning, moving, and inventory management."""

import errno
import fnmatch
import json
import logging
import os
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

from sqlalchemy import or_
from sqlalchemy.orm import Session, sessionmaker

from app.database import engine
from app.models import (
    ColdStorageLocation,
    CriterionType,
    FileInventory,
    FileRecord,
    FileStatus,
    MonitoredPath,
    OperationType,
    PinnedFile,
    ScanStatus,
    StorageType,
    TagRule,
)
from app.services.audit_trail_service import (
    audit_trail_service,  # Backward-compatible test patch target
)
from app.services.checksum_verifier import (
    checksum_verifier,  # Backward-compatible test patch target
)
from app.services.cold_storage_backends import get_backend
from app.services.criteria_matcher import CriteriaMatcher
from app.services.file_cleanup import FileCleanup
from app.services.file_freezer import FileFreezer
from app.services.file_metadata import FileMetadataExtractor
from app.services.file_mover import FileMover  # Backward-compatible test patch target
from app.services.file_reconciliation import FileReconciliation
from app.services.file_thawer import FileThawer
from app.services.scan_progress import scan_progress_manager
from app.services.storage_routing_service import storage_routing_service
from app.services.tag_rule_service import TagRuleService
from app.utils.cold_path_mapping import (
    hot_destination_is_safe,
    resolve_hot_path_for_cold_file,
)
from app.utils.network_detection import check_atime_availability
from app.utils.process_io import is_file_open_by_other_process
from app.utils.safe_thaw_move import (
    SafeThawChecksumError,
    SafeThawMoveError,
    move_regular_file_to_hot_noclobber,
)
from app.utils.thaw_disk_reserve import (
    InsufficientHotDiskSpaceError,
    ThawBatchState,
    scan_thaw_disk_guard,
)

logger = logging.getLogger(__name__)

# Thread-local session factory for concurrent database access
SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

MAX_CONCURRENT_MIGRATIONS_CAP = 10


class FileWorkflowService:
    """Unified service for file scanning, movement, and inventory management."""

    # Metadata files to ignore
    IGNORED_PATTERNS: ClassVar[set[str]] = {
        ".DS_Store",
        "._*",
        ".Spotlight-V100",
        ".Trashes",
        ".fseventsd",
        ".TemporaryItems",
        "desktop.ini",
        "thumbs.db",
    }

    def process_path(self, path: MonitoredPath, db: Session) -> dict:
        """
        Process a monitored path: scan, match, and move files.

        Returns:
            dict with scan results including:
            - scan_skipped: True if scan was skipped because one is already running
        """
        path_id = path.id
        scan_id, scan_started = scan_progress_manager.start_scan(path_id, total_files=0)

        if not scan_started:
            logger.warning(f"Scan already running for path {path_id}, skipping")
            return {
                "path_id": path_id,
                "files_found": 0,
                "files_moved": 0,
                "files_cleaned": 0,
                "errors": [],
                "scan_skipped": True,
                "scan_skipped_reason": "A scan is already running for this path",
            }

        logger.info(f"Started scan {scan_id} for path {path_id}")

        # Mark scan as pending
        path.last_scan_status = ScanStatus.PENDING
        db.commit()

        try:
            if path.error_message:
                logger.warning(
                    f"Path {path.name} (ID: {path.id}) is in error state: {path.error_message}"
                )
                scan_progress_manager.finish_scan(path_id, status="failed")
                # Update scan status in database
                error_log = f"Path is in error state: {path.error_message}"
                path.last_scan_at = datetime.now(tz=UTC)
                path.last_scan_status = ScanStatus.FAILURE
                path.last_scan_error_log = error_log
                db.commit()
                return {
                    "path_id": path_id,
                    "files_found": 0,
                    "files_moved": 0,
                    "files_cleaned": 0,
                    "errors": [error_log],
                }

            results = {
                "path_id": path_id,
                "files_found": 0,
                "files_moved": 0,
                "files_cleaned": 0,
                "files_skipped": 0,
                "total_scanned": 0,
                "errors": [],
            }

            try:
                # Scan phase
                scan_results = self._scan_path(path, db)
                matching_files = scan_results["to_cold"]
                files_to_thaw = scan_results["to_hot"]
                results["files_found"] = len(matching_files)
                results["files_skipped"] = scan_results.get("skipped_hot", 0) + scan_results.get(
                    "skipped_cold", 0
                )
                results["total_scanned"] = scan_results.get("total_scanned", 0)

                total_files_to_process = len(matching_files) + len(files_to_thaw)
                scan_progress_manager.update_total_files(path_id, total_files_to_process)

                # Process moves to cold storage first to free hot space before thaws
                if matching_files:
                    logger.info(f"Processing {len(matching_files)} files to cold storage")
                    validated_max = (
                        path.max_concurrent_migrations
                        if path.max_concurrent_migrations and path.max_concurrent_migrations > 0
                        else 1
                    )
                    max_workers = max(
                        1, min(validated_max, len(matching_files), MAX_CONCURRENT_MIGRATIONS_CAP)
                    )
                    with ThreadPoolExecutor(max_workers=max_workers) as executor:
                        future_to_file = {
                            executor.submit(
                                self._process_single_file, file_path, matched_ids, path
                            ): (file_path, matched_ids)
                            for file_path, matched_ids in matching_files
                        }
                        for future in as_completed(future_to_file):
                            file_path, _ = future_to_file[future]
                            try:
                                file_result = future.result()
                                if file_result["success"]:
                                    if not file_result.get("skipped"):
                                        results["files_moved"] += 1
                                else:
                                    results["errors"].append(file_result["error"])
                            except Exception as e:
                                results["errors"].append(f"Exception processing {file_path}: {e!s}")

                            # Check for stop request after each completed freeze
                            if scan_progress_manager.is_stop_requested(path_id):
                                logger.info(
                                    "Stop requested during freeze phase for path %s,"
                                    " cancelling remaining operations",
                                    path_id,
                                )
                                for f in future_to_file:
                                    f.cancel()
                                break

                # Bail out early if stop was requested during freeze phase
                if scan_progress_manager.is_stop_requested(path_id):
                    scan_progress_manager.finish_scan(path_id, status="stopped")
                    path.last_scan_at = datetime.now(tz=UTC)
                    path.last_scan_status = ScanStatus.STOPPED
                    db.commit()
                    return results

                if files_to_thaw:
                    thaw_errors = self._process_thaw_batch(path_id, path, files_to_thaw)
                    results["files_moved"] += thaw_errors.get("moved", 0)
                    if thaw_errors.get("errors"):
                        results["errors"].extend(thaw_errors["errors"])
                    if thaw_errors.get("abort_summary"):
                        results["errors"].append(thaw_errors["abort_summary"])

                if scan_progress_manager.is_stop_requested(path_id):
                    scan_progress_manager.finish_scan(path_id, status="stopped")
                    path.last_scan_at = datetime.now(tz=UTC)
                    path.last_scan_status = ScanStatus.STOPPED
                    db.commit()
                    return results

                # Cleanup phase
                try:
                    cleanup_results = FileCleanup.cleanup_missing_files(db, path_id=path_id)
                    results["files_cleaned"] = cleanup_results["removed"]
                    if cleanup_results["errors"]:
                        results["errors"].extend(cleanup_results["errors"])

                    duplicate_results = FileCleanup.cleanup_duplicates(db, path_id=path_id)
                    results["files_cleaned"] += duplicate_results["removed"]
                    if duplicate_results["errors"]:
                        results["errors"].extend(duplicate_results["errors"])

                    # Clean up symlink entries from inventory
                    symlink_results = FileCleanup.cleanup_symlink_inventory_entries(
                        db, path_id=path_id
                    )
                    results["files_cleaned"] += symlink_results["removed"]
                    if symlink_results["errors"]:
                        results["errors"].extend(symlink_results["errors"])
                except Exception as e:
                    logger.warning(f"Error during cleanup for path {path_id}: {e!s}")

                # Reconciliation phase
                try:
                    reconciliation_path = (
                        db.query(MonitoredPath).filter(MonitoredPath.id == path_id).first() or path
                    )
                    reconciliation_stats = FileReconciliation.reconcile_missing_symlinks(
                        reconciliation_path, db
                    )
                    if reconciliation_stats["symlinks_created"] > 0:
                        logger.info(
                            f"Created {reconciliation_stats['symlinks_created']} missing symlinks"
                        )
                    if reconciliation_stats["errors"]:
                        results["errors"].extend(reconciliation_stats["errors"])
                except Exception as e:
                    results["errors"].append(f"Reconciliation error: {e!s}")

            except Exception as e:
                results["errors"].append(f"Error processing path {path_id}: {e!s}")
                scan_progress_manager.finish_scan(path_id, status="failed")
                # Update scan status in database
                path.last_scan_at = datetime.now(tz=UTC)
                path.last_scan_status = ScanStatus.FAILURE
                path.last_scan_error_log = "\n".join(results["errors"])
                db.commit()
                return results

            scan_progress_manager.finish_scan(path_id, status="completed")
            # Update scan status in database - success
            path.last_scan_at = datetime.now(tz=UTC)
            if results["errors"]:
                # Partial success - completed but with some errors
                path.last_scan_status = ScanStatus.FAILURE
                path.last_scan_error_log = "\n".join(results["errors"])
            else:
                path.last_scan_status = ScanStatus.SUCCESS
                path.last_scan_error_log = None
            db.commit()
            return results

        except Exception as e:
            logger.error(
                f"Unexpected error in process_path for path {path_id}: {e!s}", exc_info=True
            )
            scan_progress_manager.finish_scan(path_id, status="failed")
            # Update scan status in database
            error_log = f"Unexpected error: {e!s}"
            try:
                path.last_scan_at = datetime.now(tz=UTC)
                path.last_scan_status = ScanStatus.FAILURE
                path.last_scan_error_log = error_log
                db.commit()
            except Exception:
                # If we can't update the database, log and continue
                logger.warning(f"Could not update scan status for path {path_id}")
            return {
                "path_id": path_id,
                "files_found": 0,
                "files_moved": 0,
                "files_cleaned": 0,
                "errors": [error_log],
            }

    def _scan_path(self, path: MonitoredPath, db: Session) -> dict:
        """Scan a monitored path for files matching criteria."""
        scan_start_time = datetime.now(tz=UTC)
        matching_files = []
        files_to_thaw = []
        files_skipped_hot = 0
        files_skipped_cold = 0
        hot_files_metadata = []
        cold_files_metadata = []

        source_path = Path(path.source_path)

        if not source_path.exists() or not source_path.is_dir():
            logger.warning(f"Path {path.name}: Source path unreachable: {source_path}")
            return {
                "to_cold": [],
                "to_hot": [],
                "inventory_updated": 0,
                "skipped_hot": 0,
                "skipped_cold": 0,
            }

        # Validate atime criteria
        enabled_criteria = [c for c in path.criteria if c.enabled]
        atime_used = any(c.criterion_type == CriterionType.ATIME for c in enabled_criteria)
        if atime_used:
            atime_paths_to_check = {path.source_path}
            local_symlink_locations = []
            for location in path.storage_locations:
                try:
                    backend = get_backend(location)
                except Exception:
                    continue
                if backend.backend_name() == "local":
                    atime_paths_to_check.add(location.path)
                    if location.operation_mode == OperationType.SYMLINK:
                        local_symlink_locations.append(location)

            for check_path in atime_paths_to_check:
                atime_available, error_msg = check_atime_availability(check_path)
                if not atime_available:
                    path.error_message = error_msg
                    db.commit()
                    logger.error(f"Scan aborted for {path.name}: {error_msg}")
                    return {
                        "to_cold": [],
                        "to_hot": [],
                        "inventory_updated": 0,
                        "skipped_hot": 0,
                        "skipped_cold": 0,
                    }
            if path.error_message:
                path.error_message = None
                db.commit()

        # Load pinned files
        pinned = db.query(PinnedFile).filter(PinnedFile.path_id == path.id).all()
        pinned_paths = {Path(p.file_path) for p in pinned}
        pinned_path_strings = {str(p.file_path) for p in pinned}

        # Cold storage roots for symlink detection
        cold_roots = []
        for location in path.storage_locations:
            try:
                backend = get_backend(location)
            except Exception:
                continue
            if backend.backend_name() == "local":
                cold_roots.append(Path(location.path))

        inventory_rows = db.query(FileInventory).filter(FileInventory.path_id == path.id).all()
        last_played_by_path = {row.file_path: row.last_played_at for row in inventory_rows}
        plex_added_by_path = {row.file_path: row.plex_added_at for row in inventory_rows}
        inventory_by_path = {row.file_path: row for row in inventory_rows}

        from app.services.instance_config_service import instance_config_service
        from app.services.plex_sync_service import plex_sync_service

        plex_integration_on = instance_config_service.get_plex_enabled(db)
        protect_on_deck = (
            instance_config_service.get_plex_protect_on_deck(db) if plex_integration_on else False
        )
        active_plex_stream_paths: set[str] = set()
        if plex_integration_on and instance_config_service.get_plex_protect_active_sessions(db):
            active_plex_stream_paths = plex_sync_service.fetch_active_stream_paths(db)

        # Scan hot storage
        file_count = 0
        for entry in self._recursive_scandir(source_path):
            file_path = Path(entry.path)
            file_count += 1

            stat_info = None
            try:
                stat_info = entry.stat(follow_symlinks=False)
            except OSError:
                continue

            # Collect metadata for inventory sync
            is_symlink = entry.is_symlink()
            if not is_symlink:
                hot_files_metadata.append(
                    {
                        "path": entry.path,
                        "size": stat_info.st_size,
                        "mtime": datetime.fromtimestamp(stat_info.st_mtime, tz=UTC),
                        "atime": datetime.fromtimestamp(stat_info.st_atime, tz=UTC),
                        "ctime": datetime.fromtimestamp(stat_info.st_ctime, tz=UTC),
                    }
                )

            if file_path in pinned_paths:
                continue

            file_path_key = str(file_path)
            inv_row = inventory_by_path.get(file_path_key) or inventory_by_path.get(entry.path)
            if plex_integration_on and inv_row:
                if inv_row.plex_keep_hot:
                    files_skipped_hot += 1
                    continue
                if protect_on_deck and inv_row.plex_on_deck:
                    files_skipped_hot += 1
                    continue
            if plex_integration_on and file_path_key in active_plex_stream_paths:
                files_skipped_hot += 1
                continue

            actual_file_path = None
            is_symlink_to_cold = False

            if is_symlink:
                try:
                    resolved = file_path.resolve(strict=True)
                    actual_file_path = resolved
                    # Check if the resolved path is in ANY of our cold storage roots
                    for root in cold_roots:
                        try:
                            resolved.relative_to(root)
                            is_symlink_to_cold = True
                            break
                        except ValueError:
                            continue
                except (OSError, RuntimeError):
                    continue

            # Backward-compatibility path-mode behavior for orphaned symlinks.
            if is_symlink_to_cold and path.operation_type == OperationType.MOVE:
                try:
                    file_path.unlink()
                    logger.info(
                        f"Removed orphaned symlink {file_path} "
                        f"(operation_type changed from symlink to move)"
                    )
                except OSError as e:
                    logger.warning(f"Could not remove orphaned symlink {file_path}: {e}")
                continue

            try:
                is_active, matched_ids = CriteriaMatcher.match_file(
                    file_path,
                    path.criteria,
                    actual_file_path,
                    last_played_at=last_played_by_path.get(file_path_key)
                    or last_played_by_path.get(entry.path),
                    plex_added_at=plex_added_by_path.get(file_path_key)
                    or plex_added_by_path.get(entry.path),
                )
                if is_active:
                    if is_symlink_to_cold and actual_file_path:
                        files_to_thaw.append((file_path, actual_file_path))
                    else:
                        files_skipped_hot += 1
                elif not is_symlink_to_cold:
                    matching_files.append((file_path, matched_ids))
                elif path.operation_type == OperationType.COPY and actual_file_path:
                    # COPY requires a real file in hot storage, not a symlink.
                    files_to_thaw.append((file_path, actual_file_path))
                else:
                    files_skipped_cold += 1
            except (OSError, PermissionError) as e:
                logger.debug(f"Access error for {file_path}: {e}")
                continue

        # Scan local cold storage locations for metadata sync.
        for location in path.storage_locations:
            try:
                backend = get_backend(location)
            except Exception:
                continue
            if backend.backend_name() != "local":
                continue
            location_base = Path(location.path)
            if not location_base.exists() or not location_base.is_dir():
                continue
            for entry in self._recursive_scandir(location_base):
                file_count += 1
                try:
                    stat_info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue

                if not entry.is_symlink():
                    cold_files_metadata.append(
                        {
                            "path": entry.path,
                            "size": stat_info.st_size,
                            "mtime": datetime.fromtimestamp(stat_info.st_mtime, tz=UTC),
                            "atime": datetime.fromtimestamp(stat_info.st_atime, tz=UTC),
                            "ctime": datetime.fromtimestamp(stat_info.st_ctime, tz=UTC),
                            "location_id": location.id,
                        }
                    )

        # Update inventory using collected metadata (Avoid redundant walks!)
        inventory_updated = self._update_file_inventory(
            path,
            db,
            hot_files=hot_files_metadata,
            cold_files=cold_files_metadata,
            scan_start_time=scan_start_time,
        )

        # Evaluate thaw candidates after inventory sync so pre-existing cold files are visible.
        thaw_candidates, thaw_skipped = self._collect_cold_thaw_candidates(
            path=path,
            db=db,
            pinned_paths=pinned_paths,
            pinned_path_strings=pinned_path_strings,
        )
        files_to_thaw.extend(thaw_candidates)
        files_skipped_cold += thaw_skipped

        return {
            "to_cold": matching_files,
            "to_hot": list(dict.fromkeys(files_to_thaw)),
            "inventory_updated": inventory_updated,
            "skipped_hot": files_skipped_hot,
            "skipped_cold": files_skipped_cold,
            "total_scanned": file_count,
        }

    def _process_single_file(
        self, file_path: Path, matched_criteria_ids: list, path: MonitoredPath
    ) -> dict:
        """Process a single file: move it to cold storage and record in database."""
        result = {
            "success": False,
            "file_path": str(file_path),
            "error": None,
            "file_record_id": None,
        }
        db = SessionFactory()
        operation_id = None
        path_id = path.id
        try:
            db_path = db.query(MonitoredPath).filter(MonitoredPath.id == path_id).first()
            if not db_path:
                result["error"] = f"Path not found: {path_id}"
                return result

            if not file_path.exists():
                logger.debug(f"File no longer exists, skipping: {file_path}")
                result["success"] = True
                result["skipped"] = True
                return result

            if is_file_open_by_other_process(file_path):
                logger.info("Skipping freeze: file is open by another process: %s", file_path)
                result["success"] = True
                result["skipped"] = True
                return result

            file_size = None
            for attempt in range(3):
                try:
                    file_size = file_path.stat().st_size
                    break
                except (OSError, FileNotFoundError) as e:
                    if attempt < 2:
                        time.sleep(0.1 * (attempt + 1))
                        continue
                    if not file_path.exists():
                        result["success"] = True
                        result["skipped"] = True
                        return result
                    result["error"] = f"Cannot stat source file: {e}"
                    return result
            if file_size is None:
                result["error"] = "Could not determine file size"
                return result

            storage_location = storage_routing_service.select_storage_location(
                db, db_path, file_size
            )
            if not storage_location:
                result["error"] = "No suitable storage location available"
                return result

            operation_mode = self._resolve_operation_mode(storage_location, db_path)
            operation_id = scan_progress_manager.start_file_operation(
                path_id,
                file_path.name,
                "move_to_cold",
                file_size,
                file_path=str(file_path),
                destination_path=storage_location.path,
            )

            inventory_entry = (
                db.query(FileInventory)
                .with_for_update()
                .filter(
                    FileInventory.path_id == db_path.id, FileInventory.file_path == str(file_path)
                )
                .first()
            )
            if not inventory_entry:
                result["success"] = True
                result["skipped"] = True
                return result

            backend = None
            try:
                backend = get_backend(storage_location)
            except Exception:
                # Only silently fall back to the legacy local-path mover for LOCAL backends.
                # For remote backends (S3, GDrive) a backend resolution failure is a real error.
                if storage_location.backend_type and storage_location.backend_type.value != "local":
                    raise
                backend = None

            if backend is None:
                source_base = Path(db_path.source_path)
                dest_base = Path(storage_location.path)
                dest_path = FileMover.preserve_directory_structure(
                    file_path, source_base, dest_base
                )
                checksum_before = checksum_verifier.calculate_checksum(file_path)

                def progress_callback(bytes_transferred: int):
                    scan_progress_manager.update_file_progress(
                        path_id, operation_id, bytes_transferred
                    )

                success, error, checksum_after = FileMover.move_with_rollback(
                    file_path,
                    dest_path,
                    db_path.operation_type,
                    verify_checksum=True,
                    progress_callback=progress_callback,
                )
                if not success:
                    result["error"] = f"Failed to move {file_path}: {error}"
                    scan_progress_manager.complete_file_operation(
                        path_id,
                        operation_id,
                        "move_to_cold",
                        success=False,
                        error=result["error"],
                    )
                    return result

                file_record_id = self._record_file_in_db(
                    db,
                    db_path,
                    file_path,
                    dest_path,
                    file_size,
                    matched_criteria_ids,
                    storage_location.id,
                )
                result["file_record_id"] = file_record_id
                audit_trail_service.log_freeze_operation(
                    db=db,
                    file=inventory_entry,
                    source_path=file_path,
                    dest_path=dest_path,
                    storage_location_id=storage_location.id,
                    checksum_before=checksum_before,
                    checksum_after=checksum_after,
                    success=True,
                    initiated_by="automatic_scan",
                )
                result["success"] = True
                scan_progress_manager.complete_file_operation(
                    path_id, operation_id, "move_to_cold", success=True
                )
                return result

            success, error, _cold_storage_path = FileFreezer.freeze_file(
                file=inventory_entry,
                monitored_path=db_path,
                storage_location=storage_location,
                pin=False,
                db=db,
                initiated_by="automatic_scan",
            )
            if not success:
                result["error"] = f"Failed to move {file_path}: {error}"
                scan_progress_manager.complete_file_operation(
                    path_id,
                    operation_id,
                    "move_to_cold",
                    success=False,
                    error=result["error"],
                )
                return result

            latest_record = (
                db.query(FileRecord)
                .filter(
                    FileRecord.path_id == db_path.id,
                    FileRecord.original_path == str(file_path),
                    FileRecord.cold_storage_location_id == storage_location.id,
                )
                .order_by(FileRecord.moved_at.desc())
                .first()
            )
            if latest_record:
                latest_record.criteria_matched = json.dumps(matched_criteria_ids)
                latest_record.operation_type = operation_mode
                result["file_record_id"] = latest_record.id
                db.commit()

            # Preserve historical workflow behavior: COPY keeps hot inventory entry.
            if operation_mode == OperationType.COPY:
                refreshed = (
                    db.query(FileInventory).filter(FileInventory.id == inventory_entry.id).first()
                )
                if refreshed:
                    refreshed.storage_type = StorageType.HOT
                    refreshed.status = FileStatus.ACTIVE
                    refreshed.cold_storage_location_id = None
                    refreshed.file_path = str(file_path)
                    db.commit()

            result["success"] = True
            scan_progress_manager.complete_file_operation(
                path_id, operation_id, "move_to_cold", success=True
            )
            return result
        except Exception as e:
            result["error"] = f"Error processing {file_path}: {e!s}"
            logger.exception(f"Error processing {file_path}")
            if operation_id is not None:
                scan_progress_manager.complete_file_operation(
                    path_id, operation_id, "move_to_cold", success=False, error=result["error"]
                )
            return result
        finally:
            db.close()

    def _storage_location_for_cold_reference(
        self, monitored_path: MonitoredPath, cold_reference: str
    ) -> ColdStorageLocation | None:
        cold_path = Path(cold_reference)
        for location in monitored_path.storage_locations:
            try:
                backend = get_backend(location)
            except Exception:
                continue
            if backend.backend_name() != "local":
                continue
            try:
                cold_path.resolve().relative_to(Path(location.path).resolve())
            except (OSError, ValueError):
                continue
            return location
        return None

    def _validate_legacy_thaw_at_execution(
        self,
        db: Session,
        monitored_path: MonitoredPath,
        cold_reference: str,
        hot_path: Path,
    ) -> ColdStorageLocation | None:
        location = self._storage_location_for_cold_reference(monitored_path, cold_reference)
        if location is None:
            return None
        mapped_hot = resolve_hot_path_for_cold_file(db, monitored_path, location, cold_reference)
        if mapped_hot is None or mapped_hot != hot_path:
            return None
        if not hot_destination_is_safe(hot_path, Path(monitored_path.source_path)):
            return None
        return location

    def _process_thaw_batch(
        self,
        path_id: int,
        path: MonitoredPath,
        files_to_thaw: list[tuple],
    ) -> dict:
        """Thaw cold files with hot-disk guards and batch abort on ENOSPC."""
        logger.info("Processing %s files to thaw (after freeze phase)", len(files_to_thaw))
        batch_state = ThawBatchState()
        moved = 0
        errors: list[str] = []
        abort_summary: str | None = None

        validated_max = (
            path.max_concurrent_migrations
            if path.max_concurrent_migrations and path.max_concurrent_migrations > 0
            else 1
        )
        max_workers = max(1, min(validated_max, len(files_to_thaw), MAX_CONCURRENT_MIGRATIONS_CAP))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_thaw: dict = {}
            for symlink_path, cold_path in files_to_thaw:
                if batch_state.is_aborted():
                    batch_state.note_skipped()
                    continue
                future = executor.submit(
                    self._thaw_single_file,
                    symlink_path,
                    cold_path,
                    path,
                    thaw_batch_state=batch_state,
                    use_scan_disk_guard=True,
                )
                future_to_thaw[future] = (symlink_path, cold_path)

            for future in as_completed(future_to_thaw):
                _symlink_path, cold_path = future_to_thaw[future]
                try:
                    thaw_result = future.result()
                    if thaw_result.get("batch_aborted"):
                        if thaw_result.get("error") and thaw_result["error"] not in errors:
                            errors.append(thaw_result["error"])
                        continue
                    if thaw_result["success"]:
                        if not thaw_result.get("skipped"):
                            moved += 1
                    elif thaw_result.get("error"):
                        errors.append(thaw_result["error"])
                except Exception as e:
                    errors.append(f"Exception thawing {cold_path}: {e!s}")

                if scan_progress_manager.is_stop_requested(path_id):
                    logger.info(
                        "Stop requested during thaw phase for path %s, cancelling remaining operations",
                        path_id,
                    )
                    for pending in future_to_thaw:
                        pending.cancel()
                    break

        if batch_state.is_aborted():
            reason = batch_state.abort_reason or "Hot disk space exhausted during thaw batch"
            skipped = batch_state.skipped_after_abort
            abort_summary = (
                f"Thaw batch aborted: {reason}. "
                f"Skipped {skipped} remaining thaw candidate(s) in this scan."
            )
            logger.warning(abort_summary)

        return {"moved": moved, "errors": errors, "abort_summary": abort_summary}

    def _thaw_single_file(
        self,
        symlink_path,
        cold_storage_path,
        path: MonitoredPath,
        *,
        skip_open_file_check: bool = False,
        thaw_batch_state: ThawBatchState | None = None,
        use_scan_disk_guard: bool = False,
    ) -> dict:
        """Thaw a single file (move back from cold to hot storage)."""
        result = {
            "success": False,
            "symlink_path": str(symlink_path),
            "cold_storage_path": str(cold_storage_path),
            "error": None,
            "batch_aborted": False,
            "skipped": False,
        }

        if thaw_batch_state and thaw_batch_state.is_aborted():
            thaw_batch_state.note_skipped()
            result["success"] = True
            result["skipped"] = True
            result["batch_aborted"] = True
            return result

        db = SessionFactory()
        operation_id = None
        path_id = path.id
        reserved_bytes = 0
        remaining_reserved = 0
        hot_root = Path(path.source_path)
        try:
            hot_path = Path(str(symlink_path))
            cold_reference = str(cold_storage_path)
            inventory_entry = (
                db.query(FileInventory)
                .with_for_update()
                .filter(
                    FileInventory.path_id == path_id,
                    FileInventory.storage_type == StorageType.COLD,
                    FileInventory.file_path.in_([cold_reference, str(hot_path)]),
                )
                .first()
            )
            cold_path_for_size = Path(cold_reference)
            if cold_path_for_size.exists():
                try:
                    file_size = cold_path_for_size.stat().st_size
                except OSError:
                    file_size = inventory_entry.file_size if inventory_entry else 0
            else:
                file_size = inventory_entry.file_size if inventory_entry else 0

            if use_scan_disk_guard:
                try:
                    reserve_bytes = file_size
                    if inventory_entry and inventory_entry.is_encrypted:
                        reserve_bytes = file_size * 2
                    reserved_bytes = scan_thaw_disk_guard.try_reserve(hot_root, reserve_bytes)
                    remaining_reserved = reserved_bytes
                except InsufficientHotDiskSpaceError as disk_err:
                    if thaw_batch_state:
                        thaw_batch_state.abort(str(disk_err))
                    result["error"] = str(disk_err)
                    result["batch_aborted"] = True
                    return result
                except ValueError as disk_err:
                    result["error"] = str(disk_err)
                    return result

            operation_id = scan_progress_manager.start_file_operation(
                path_id,
                hot_path.name,
                "move_to_hot",
                file_size,
                file_path=cold_reference,
                destination_path=str(hot_path),
            )

            last_progress = 0

            def progress_callback(bytes_transferred: int):
                nonlocal last_progress, remaining_reserved
                scan_progress_manager.update_file_progress(path_id, operation_id, bytes_transferred)
                if use_scan_disk_guard and remaining_reserved > 0:
                    delta = max(0, bytes_transferred - last_progress)
                    last_progress = bytes_transferred
                    if delta:
                        acknowledged = min(delta, remaining_reserved)
                        scan_thaw_disk_guard.acknowledge_write(hot_root, acknowledged)
                        remaining_reserved -= acknowledged

            file_record = (
                db.query(FileRecord)
                .filter(
                    FileRecord.path_id == path_id,
                    (
                        (FileRecord.cold_storage_path == cold_reference)
                        | (FileRecord.original_path == str(hot_path))
                    ),
                )
                .order_by(FileRecord.moved_at.desc())
                .first()
            )
            if not file_record:
                local_cold_path = Path(cold_reference)
                if not local_cold_path.exists() and not local_cold_path.is_symlink():
                    result["success"] = True
                    result["skipped"] = True
                    scan_progress_manager.complete_file_operation(
                        path_id, operation_id, "move_to_hot", success=True
                    )
                    return result

                if not skip_open_file_check and is_file_open_by_other_process(local_cold_path):
                    logger.info(
                        "Skipping thaw: cold file is open by another process: %s",
                        local_cold_path,
                    )
                    result["success"] = True
                    result["skipped"] = True
                    scan_progress_manager.complete_file_operation(
                        path_id, operation_id, "move_to_hot", success=True
                    )
                    return result

                try:
                    thaw_location = self._validate_legacy_thaw_at_execution(
                        db, path, cold_reference, hot_path
                    )
                    if thaw_location is None:
                        logger.warning(
                            "Skipping legacy thaw: path validation failed for %s -> %s",
                            cold_reference,
                            hot_path,
                        )
                        result["success"] = True
                        result["skipped"] = True
                        scan_progress_manager.complete_file_operation(
                            path_id, operation_id, "move_to_hot", success=True
                        )
                        return result

                    checksum_before = checksum_verifier.calculate_checksum(local_cold_path)

                    def verify_hot_destination(hot_file: Path) -> None:
                        if not checksum_before:
                            return
                        checksum_after = checksum_verifier.calculate_checksum(hot_file)
                        if checksum_after != checksum_before:
                            logger.error(
                                "Checksum mismatch after legacy thaw: %s... != %s...",
                                checksum_before[:16],
                                checksum_after[:16],
                            )
                            msg = "Checksum verification failed after thaw"
                            raise SafeThawChecksumError(msg)

                    move_regular_file_to_hot_noclobber(
                        source=local_cold_path,
                        destination=hot_path,
                        hot_root=Path(path.source_path),
                        cold_root=Path(thaw_location.path),
                        progress_callback=progress_callback,
                        verify_destination=verify_hot_destination if checksum_before else None,
                    )
                    checksum_after = (
                        checksum_verifier.calculate_checksum(hot_path) if checksum_before else None
                    )

                    storage_location_id = (
                        inventory_entry.cold_storage_location_id if inventory_entry else None
                    )
                    if storage_location_id is None:
                        storage_location_id = thaw_location.id

                    file_record = FileRecord(
                        path_id=path_id,
                        original_path=str(hot_path),
                        cold_storage_path=cold_reference,
                        file_size=file_size,
                        operation_type=path.operation_type,
                        criteria_matched="[]",
                        cold_storage_location_id=storage_location_id,
                    )
                    db.add(file_record)

                    if inventory_entry:
                        inventory_entry.file_path = str(hot_path)
                        inventory_entry.storage_type = StorageType.HOT
                        inventory_entry.status = FileStatus.ACTIVE
                        inventory_entry.cold_storage_location_id = None
                        db.commit()
                        audit_trail_service.log_thaw_operation(
                            db=db,
                            file=inventory_entry,
                            source_path=local_cold_path,
                            dest_path=hot_path,
                            checksum_before=checksum_before,
                            checksum_after=checksum_after,
                            success=True,
                            initiated_by=(
                                "playback_webhook" if skip_open_file_check else "automatic_scan"
                            ),
                        )
                    else:
                        db.commit()

                    result["success"] = True
                    scan_progress_manager.update_file_progress(path_id, operation_id, file_size)
                    scan_progress_manager.complete_file_operation(
                        path_id, operation_id, "move_to_hot", success=True
                    )
                    return result
                except SafeThawChecksumError as checksum_err:
                    result["error"] = str(checksum_err)
                    scan_progress_manager.complete_file_operation(
                        path_id,
                        operation_id,
                        "move_to_hot",
                        success=False,
                        error=result["error"],
                    )
                    return result
                except SafeThawMoveError as safe_err:
                    logger.warning(
                        "Skipping legacy thaw for safety (%s): %s -> %s",
                        safe_err,
                        cold_reference,
                        hot_path,
                    )
                    result["success"] = True
                    result["skipped"] = True
                    scan_progress_manager.complete_file_operation(
                        path_id, operation_id, "move_to_hot", success=True
                    )
                    return result
                except OSError as local_thaw_error:
                    if local_thaw_error.errno == errno.ENOSPC:
                        message = f"Failed to move file back {cold_reference}: {local_thaw_error!s}"
                        if thaw_batch_state:
                            thaw_batch_state.abort(message)
                        result["error"] = message
                        result["batch_aborted"] = True
                    else:
                        result["error"] = (
                            f"Failed to move file back {cold_reference}: {local_thaw_error!s}"
                        )
                    scan_progress_manager.complete_file_operation(
                        path_id, operation_id, "move_to_hot", success=False, error=result["error"]
                    )
                    return result
                except Exception as local_thaw_error:
                    result["error"] = (
                        f"Failed to move file back {cold_reference}: {local_thaw_error!s}"
                    )
                    scan_progress_manager.complete_file_operation(
                        path_id, operation_id, "move_to_hot", success=False, error=result["error"]
                    )
                    return result

            old_status = None
            if inventory_entry:
                old_status = inventory_entry.status
                inventory_entry.status = FileStatus.MIGRATING
                db.commit()

            success, error = FileThawer.thaw_file(
                file_record=file_record,
                pin=False,
                db=db,
                initiated_by="playback_webhook" if skip_open_file_check else "automatic_scan",
                progress_callback=progress_callback,
                skip_open_file_check=skip_open_file_check,
            )
            if not success:
                if inventory_entry and old_status is not None:
                    inventory_entry.status = old_status
                    db.commit()
                result["error"] = error or f"Failed to move file back {cold_reference}"
                if thaw_batch_state and error and "space" in error.lower():
                    thaw_batch_state.abort(result["error"])
                    result["batch_aborted"] = True
                scan_progress_manager.complete_file_operation(
                    path_id, operation_id, "move_to_hot", success=False, error=result["error"]
                )
                return result

            result["success"] = True
            scan_progress_manager.update_file_progress(path_id, operation_id, file_size)
            scan_progress_manager.complete_file_operation(
                path_id, operation_id, "move_to_hot", success=True
            )
            return result
        except Exception as e:
            result["error"] = f"Error thawing {cold_storage_path}: {e!s}"
            if operation_id is not None:
                scan_progress_manager.complete_file_operation(
                    path_id, operation_id, "move_to_hot", success=False, error=result["error"]
                )
            return result
        finally:
            if use_scan_disk_guard and remaining_reserved:
                with suppress(OSError):
                    scan_thaw_disk_guard.release(hot_root, remaining_reserved)
            db.close()

    @staticmethod
    def _resolve_operation_mode(
        storage_location: ColdStorageLocation, monitored_path: MonitoredPath
    ) -> OperationType:
        operation_mode = storage_location.operation_mode or monitored_path.operation_type
        if operation_mode == OperationType.MOVE and monitored_path.operation_type in (
            OperationType.COPY,
            OperationType.SYMLINK,
        ):
            return monitored_path.operation_type
        return operation_mode

    def _collect_cold_thaw_candidates(
        self,
        path: MonitoredPath,
        db: Session,
        pinned_paths: set[Path],
        pinned_path_strings: set[str],
    ) -> tuple[list[tuple[Path, str | Path]], int]:
        """Find cold files that now match criteria and should be thawed."""
        candidates: list[tuple[Path, str | Path]] = []
        skipped = 0

        file_records = db.query(FileRecord).filter(FileRecord.path_id == path.id).all()

        records_by_cold = {}
        records_by_original = {}
        for record in file_records:
            if record.cold_storage_path in records_by_cold:
                logger.warning(
                    f"Duplicate FileRecord found for cold_storage_path: {record.cold_storage_path}"
                )
            records_by_cold[record.cold_storage_path] = record

            if record.original_path in records_by_original:
                logger.warning(
                    f"Duplicate FileRecord found for original_path: {record.original_path}"
                )
            records_by_original[record.original_path] = record
        location_ids = {loc.id for loc in path.storage_locations} | {
            record.cold_storage_location_id
            for record in file_records
            if record.cold_storage_location_id is not None
        }
        location_map = (
            {
                location.id: location
                for location in db.query(ColdStorageLocation)
                .filter(ColdStorageLocation.id.in_(location_ids))
                .all()
            }
            if location_ids
            else {loc.id: loc for loc in path.storage_locations}
        )

        cold_inventory_entries = (
            db.query(FileInventory)
            .filter(
                FileInventory.path_id == path.id,
                FileInventory.storage_type == StorageType.COLD,
                FileInventory.status == FileStatus.ACTIVE,
            )
            .all()
        )

        for entry in cold_inventory_entries:
            file_record = records_by_cold.get(entry.file_path) or records_by_original.get(
                entry.file_path
            )
            cold_reference = entry.file_path

            if file_record:
                hot_path = Path(file_record.original_path)
                cold_reference = file_record.cold_storage_path
                location = location_map.get(file_record.cold_storage_location_id)
            else:
                location = None
                if entry.cold_storage_location_id is not None:
                    location = location_map.get(entry.cold_storage_location_id)
                if location is None:
                    for loc in path.storage_locations:
                        try:
                            backend = get_backend(loc)
                        except Exception:
                            continue
                        if backend.backend_name() != "local":
                            continue
                        cold_root = Path(loc.path)
                        try:
                            Path(cold_reference).resolve().relative_to(cold_root.resolve())
                            location = loc
                            break
                        except (OSError, ValueError):
                            continue
                if location is None:
                    skipped += 1
                    continue

                mapped_hot = resolve_hot_path_for_cold_file(db, path, location, cold_reference)
                if mapped_hot is None:
                    skipped += 1
                    continue
                if not hot_destination_is_safe(mapped_hot, Path(path.source_path)):
                    skipped += 1
                    continue
                hot_path = mapped_hot

            if (
                hot_path in pinned_paths
                or Path(cold_reference) in pinned_paths
                or str(hot_path) in pinned_path_strings
                or cold_reference in pinned_path_strings
            ):
                skipped += 1
                continue

            if file_record and location is None:
                location = location_map.get(file_record.cold_storage_location_id)
            if location is None:
                skipped += 1
                continue

            is_active = False
            try:
                backend = get_backend(location)
                if backend.backend_name() == "local" and Path(cold_reference).exists():
                    is_active, _ = CriteriaMatcher.match_file(
                        hot_path,
                        path.criteria,
                        Path(cold_reference),
                        last_played_at=entry.last_played_at,
                        plex_added_at=entry.plex_added_at,
                    )
                else:
                    is_active, _ = self._match_inventory_criteria(
                        hot_path=hot_path,
                        inventory_entry=entry,
                        criteria=path.criteria,
                    )
            except Exception:
                logger.exception("Error evaluating thaw criteria for %s", cold_reference)
                skipped += 1
                continue

            if is_active:
                cold_value: str | Path = (
                    Path(cold_reference) if backend.backend_name() == "local" else cold_reference
                )
                candidates.append((hot_path, cold_value))
            else:
                skipped += 1

        return candidates, skipped

    def _match_inventory_criteria(
        self, hot_path: Path, inventory_entry: FileInventory, criteria: list
    ) -> tuple[bool, list[int]]:
        """Evaluate criteria from stored metadata when backend path isn't directly stat-able."""
        enabled_criteria = [criterion for criterion in criteria if criterion.enabled]
        if not enabled_criteria:
            return True, []

        matched_ids: list[int] = []
        for criterion in enabled_criteria:
            operator = criterion.operator
            value = criterion.value
            criterion_type = criterion.criterion_type

            if criterion_type == CriterionType.MTIME:
                dt = inventory_entry.file_mtime
                if dt and dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                timestamp = dt.timestamp() if dt else None
                matches = (
                    CriteriaMatcher._match_time(timestamp, operator, value, "mtime")
                    if timestamp is not None
                    else False
                )
            elif criterion_type == CriterionType.ATIME:
                dt = inventory_entry.file_atime
                if dt and dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                timestamp = dt.timestamp() if dt else None
                matches = (
                    CriteriaMatcher._match_time(timestamp, operator, value, "atime")
                    if timestamp is not None
                    else False
                )
            elif criterion_type == CriterionType.LAST_PLAYED:
                matches = CriteriaMatcher._match_last_played(
                    inventory_entry.last_played_at, operator, value
                )
            elif criterion_type == CriterionType.PLEX_ADDED:
                matches = CriteriaMatcher._match_last_played(
                    inventory_entry.plex_added_at, operator, value
                )
            elif criterion_type == CriterionType.CTIME:
                dt = inventory_entry.file_ctime
                if dt and dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                timestamp = dt.timestamp() if dt else None
                matches = (
                    CriteriaMatcher._match_time(timestamp, operator, value, "ctime")
                    if timestamp is not None
                    else False
                )
            elif criterion_type == CriterionType.SIZE:
                matches = CriteriaMatcher._match_size(inventory_entry.file_size, operator, value)
            elif criterion_type == CriterionType.NAME:
                matches = CriteriaMatcher._match_name(
                    hot_path.name, operator, value, case_sensitive=True
                )
            elif criterion_type == CriterionType.INAME:
                matches = CriteriaMatcher._match_name(
                    hot_path.name, operator, value, case_sensitive=False
                )
            elif criterion_type == CriterionType.TYPE:
                matches = value in {"f", "file"}
            else:
                # Conservative behavior: unsupported criteria cannot prove "hot" eligibility.
                matches = False

            if not matches:
                return False, []
            matched_ids.append(criterion.id)

        return True, matched_ids

    def _record_file_in_db(
        self,
        db: Session,
        path: MonitoredPath,
        file_path: Path,
        dest_path: Path,
        file_size: int,
        matched_criteria_ids: list,
        storage_location_id: int,
    ) -> int:
        """Record a file in the database after moving.

        Transitions the FileInventory record from HOT to COLD if it's a MOVE or SYMLINK.
        """
        existing_record = (
            db.query(FileRecord)
            .filter(
                (FileRecord.original_path == str(file_path))
                | (FileRecord.cold_storage_path == str(dest_path))
            )
            .with_for_update()
            .first()
        )

        if existing_record:
            existing_record.cold_storage_path = str(dest_path)
            existing_record.file_size = file_size
            existing_record.operation_type = path.operation_type
            existing_record.criteria_matched = json.dumps(matched_criteria_ids)
            existing_record.path_id = path.id
            existing_record.cold_storage_location_id = storage_location_id
            db.commit()
            file_record_id = existing_record.id
        else:
            file_record = FileRecord(
                path_id=path.id,
                original_path=str(file_path),
                cold_storage_path=str(dest_path),
                file_size=file_size,
                operation_type=path.operation_type,
                criteria_matched=json.dumps(matched_criteria_ids),
                cold_storage_location_id=storage_location_id,
            )
            db.add(file_record)
            db.commit()
            db.refresh(file_record)
            file_record_id = file_record.id

        # Update inventory record (transition from HOT to COLD or update COLD)
        inventory_entry = (
            db.query(FileInventory)
            .filter(FileInventory.path_id == path.id, FileInventory.file_path == str(file_path))
            .with_for_update()
            .first()
        )

        if inventory_entry:
            # Transition existing record to COLD
            # For MOVE/SYMLINK, the record logically moves to the cold storage path
            if path.operation_type in ["move", "symlink"]:
                inventory_entry.file_path = str(dest_path)
                inventory_entry.storage_type = StorageType.COLD
                inventory_entry.status = FileStatus.ACTIVE
                inventory_entry.cold_storage_location_id = storage_location_id
            else:
                # For COPY, original stays ACTIVE/HOT, and a new record will be created for COLD during next scan
                inventory_entry.status = FileStatus.ACTIVE

            db.commit()
        else:
            # If no inventory record existed, it will be picked up in the sync phase or next scan
            pass

        return file_record_id

    def _recursive_scandir(self, path: Path) -> Iterator[os.DirEntry]:
        """Generator for recursive directory scanning."""
        try:
            with os.scandir(str(path)) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    if any(fnmatch.fnmatch(entry.name, p) for p in self.IGNORED_PATTERNS):
                        continue

                    if entry.is_dir(follow_symlinks=False):
                        yield from self._recursive_scandir(Path(entry.path))
                    else:
                        yield entry
        except (OSError, PermissionError):
            pass

    @staticmethod
    def _parse_iso_datetime(value: str | None) -> datetime | None:
        """Parse an ISO 8601 string (e.g. from GDrive API) to a timezone-aware datetime."""
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            return None

    def _sync_remote_cold_inventory(
        self,
        path: MonitoredPath,
        db: Session,
        scan_time: datetime,
    ) -> int:
        """Sync FileInventory with remote cold storage backends (e.g. GDrive).

        For each non-local cold storage location that supports listing managed files,
        this method pages through all remote files and:
        - updates last_seen + status for entries already in inventory, and
        - creates new FileInventory (and FileRecord) entries for files found in the
          remote backend that are missing from the local inventory.
        """
        synced = 0
        for location in path.storage_locations:
            try:
                backend = get_backend(location)
            except Exception:
                continue
            if backend.backend_name() == "local":
                continue
            if not hasattr(backend, "list_managed_files"):
                continue
            try:
                synced += self._sync_single_remote_location(path, db, location, backend, scan_time)
            except Exception as e:
                logger.warning(
                    "Remote cold inventory sync failed for location '%s' (id=%s): %s",
                    location.name,
                    location.id,
                    e,
                )
        return synced

    def _sync_single_remote_location(
        self,
        path: MonitoredPath,
        db: Session,
        location: ColdStorageLocation,
        backend,
        scan_time: datetime,
    ) -> int:
        """Sync inventory for one remote cold storage location (one paginated listing).

        Uses ``list_all_folder_files`` when available so that files dropped directly
        into the remote folder (outside the application) are also picked up.  Falls
        back to ``list_managed_files`` for backends that only expose app-managed files.

        Per-file handling:
        - Managed by this location  → refresh last_seen / re-create missing entry.
        - Managed by another location → skip (that location's scan owns it).
        - External (no appProperties) → create a new inventory entry so the file
          becomes visible in the UI.
        """
        # Prefer the broader listing so external files are discovered.
        list_fn = getattr(backend, "list_all_folder_files", None) or getattr(
            backend, "list_managed_files", None
        )
        if list_fn is None:
            return 0

        # Index existing inventory entries for this remote location by storage reference.
        # Include entries where cold_storage_location_id is NULL (legacy entries).
        existing_by_ref: dict[str, FileInventory] = {
            entry.file_path: entry
            for entry in db.query(FileInventory)
            .filter(
                FileInventory.path_id == path.id,
                FileInventory.storage_type == StorageType.COLD,
                or_(
                    FileInventory.cold_storage_location_id == location.id,
                    FileInventory.cold_storage_location_id.is_(None),
                ),
            )
            .all()
        }

        synced = 0
        page_token: str | None = None

        ctx = {
            "db": db,
            "path": path,
            "location": location,
            "existing_by_ref": existing_by_ref,
            "scan_time": scan_time,
        }

        while True:
            result = list_fn(location, page_size=1000, page_token=page_token)

            for remote_file in result.get("files", []):
                if self._sync_single_remote_file(remote_file, ctx):
                    synced += 1

            page_token = result.get("next_page_token")
            if not page_token:
                break

        db.commit()
        return synced

    def _sync_remote_file_heal(
        self,
        remote_file: dict,
        storage_reference: str,
        ctx: dict,
    ) -> tuple[bool, bool, str]:
        """Check for ID-based filename encryption, run self-healing, and return properties."""
        db = ctx["db"]
        path = ctx["path"]
        existing_by_ref = ctx["existing_by_ref"]
        raw_filename = remote_file.get("name", "")

        db_id_match = None
        if raw_filename.startswith("ffenc_") and raw_filename.endswith(".ffenc"):
            with suppress(ValueError):
                db_id_match = int(raw_filename.removeprefix("ffenc_").removesuffix(".ffenc"))

        matched_entry = None
        if db_id_match is not None:
            matched_entry = (
                db.query(FileInventory)
                .filter(FileInventory.id == db_id_match, FileInventory.path_id == path.id)
                .first()
            )

        if matched_entry:
            is_managed = True
            is_encrypted = matched_entry.is_encrypted
            old_storage_ref = matched_entry.file_path

            # Self-healing: if file_id changed in GDrive, update DB reference
            if old_storage_ref != storage_reference:
                logger.info(
                    "Self-healing: file ID %s moved/re-uploaded (new ref=%s, old ref=%s)",
                    db_id_match,
                    storage_reference,
                    old_storage_ref,
                )
                matched_entry.file_path = storage_reference

                # Update the reference in our local cache dictionary
                existing_by_ref.pop(old_storage_ref, None)
                existing_by_ref[storage_reference] = matched_entry

                # Check and update FileRecord
                existing_record = (
                    db.query(FileRecord)
                    .filter(
                        FileRecord.path_id == path.id,
                        FileRecord.cold_storage_path == old_storage_ref,
                    )
                    .first()
                )
                if existing_record:
                    existing_record.cold_storage_path = storage_reference
            else:
                existing_record = (
                    db.query(FileRecord)
                    .filter(
                        FileRecord.path_id == path.id,
                        FileRecord.cold_storage_path == storage_reference,
                    )
                    .first()
                )

            # Recover relative path from database FileRecord
            if existing_record:
                try:
                    rel = Path(existing_record.original_path).relative_to(Path(path.source_path))
                    relative_path_str = rel.as_posix()
                except ValueError:
                    relative_path_str = Path(existing_record.original_path).name
            else:
                relative_path_str = remote_file.get("relative_path") or raw_filename
            return is_managed, is_encrypted, relative_path_str

        # Regular flow for legacy or externally-added files
        relative_path_str = remote_file.get("relative_path") or remote_file.get("name", "")
        is_encrypted = relative_path_str.endswith(".ffenc")
        return remote_file.get("is_managed", True), is_encrypted, relative_path_str

    def _sync_single_remote_file(
        self,
        remote_file: dict,
        ctx: dict,
    ) -> bool:
        """Sync a single file from remote cold storage with the database inventory."""
        db = ctx["db"]
        path = ctx["path"]
        location = ctx["location"]
        existing_by_ref = ctx["existing_by_ref"]
        scan_time = ctx["scan_time"]

        file_id = remote_file.get("id")
        if not file_id:
            return False

        # Skip files that are managed by a *different* File Fridge location so
        # we don't create duplicate inventory entries across locations.
        ff_location_id = remote_file.get("ff_location_id")
        if ff_location_id and ff_location_id != str(location.id):
            return False

        backend = get_backend(location)
        storage_reference = backend.build_reference(location, Path(file_id))

        is_managed, is_encrypted, relative_path_str = self._sync_remote_file_heal(
            remote_file, storage_reference, ctx
        )

        bare_relative = (
            relative_path_str.removesuffix(".ffenc") if is_encrypted else relative_path_str
        )
        ext = Path(bare_relative).suffix.lower() or None

        # Provide scan_time as fallback for non-nullable file_mtime in DB.
        mtime = self._parse_iso_datetime(remote_file.get("modified_time")) or scan_time
        ctime = self._parse_iso_datetime(remote_file.get("created_time"))

        entry = existing_by_ref.get(storage_reference)
        if entry:
            # Keep existing entry fresh so it is never treated as stale.
            entry.last_seen = scan_time
            if entry.status != FileStatus.ACTIVE:
                entry.status = FileStatus.ACTIVE
            # Backfill cold_storage_location_id if it was never set.
            if entry.cold_storage_location_id is None:
                entry.cold_storage_location_id = location.id
        else:
            action = "App-managed" if is_managed else "External"
            logger.info(
                "%s file discovered in remote inventory: path_id=%s ref=%s",
                action,
                path.id,
                storage_reference,
            )
            entry = FileInventory(
                path_id=path.id,
                file_path=storage_reference,
                storage_type=StorageType.COLD,
                file_size=remote_file.get("size", 0),
                file_mtime=mtime,
                file_atime=None,
                file_ctime=ctime,
                status=FileStatus.ACTIVE,
                file_extension=ext,
                mime_type=remote_file.get("mime_type"),
                cold_storage_location_id=location.id,
                is_encrypted=is_encrypted,
                last_seen=scan_time,
            )
            db.add(entry)
            existing_by_ref[storage_reference] = entry

        # Ensure a FileRecord exists so that display_file_path resolves to the
        # original filename rather than the raw storage reference.
        # For app-managed files use the full source-path reconstruction;
        # for external files use just the filename as the display name.
        if bare_relative:
            if is_managed:
                original_path = str(Path(path.source_path) / bare_relative)
            else:
                original_path = Path(bare_relative).name
            existing_record = (
                db.query(FileRecord)
                .filter(
                    FileRecord.path_id == path.id,
                    FileRecord.cold_storage_path == storage_reference,
                )
                .first()
            )
            if not existing_record:
                file_record = FileRecord(
                    path_id=path.id,
                    original_path=original_path,
                    cold_storage_path=storage_reference,
                    cold_storage_location_id=location.id,
                    file_size=remote_file.get("size", 0),
                    operation_type=OperationType.MOVE,
                )
                db.add(file_record)
            elif existing_record.cold_storage_location_id is None:
                existing_record.cold_storage_location_id = location.id

        return True

    def _update_file_inventory(
        self,
        path: MonitoredPath,
        db: Session,
        hot_files: list[dict] | None = None,
        cold_files: list[dict] | None = None,
        scan_start_time: datetime | None = None,
    ) -> int:
        """Update database inventory for both storage tiers using provided metadata."""
        updated_count = 0
        if scan_start_time is None:
            scan_start_time = datetime.now(tz=UTC)

        # Sync hot tier
        if hot_files is not None:
            updated_count += self._update_db_entries_batch(path, hot_files, StorageType.HOT, db)
        else:
            hot_files_list = self._scan_flat_list(path.source_path)
            updated_count += self._update_db_entries_batch(
                path, hot_files_list, StorageType.HOT, db
            )

        # Sync cold tier (local backends)
        if cold_files is not None:
            updated_count += self._update_db_entries_batch(path, cold_files, StorageType.COLD, db)
        else:
            cold_files_list = []
            for location in path.storage_locations:
                try:
                    backend = get_backend(location)
                except Exception:
                    continue
                if backend.backend_name() != "local":
                    continue
                for item in self._scan_flat_list(location.path):
                    item["location_id"] = location.id
                    cold_files_list.append(item)
            updated_count += self._update_db_entries_batch(
                path, cold_files_list, StorageType.COLD, db
            )

        # Sync remote cold storage locations (GDrive, S3, etc.) — update last_seen for
        # all files found in the remote backend and re-create any missing inventory entries.
        updated_count += self._sync_remote_cold_inventory(path, db, scan_start_time)

        # Delete inventory entries for files that are no longer found
        # Use scan_start_time to avoid deleting files that were just scanned
        # We give a 1-minute grace period for clock drift/duration
        cutoff = scan_start_time - timedelta(minutes=1)

        missing_query = db.query(FileInventory).filter(
            FileInventory.path_id == path.id,
            FileInventory.last_seen < cutoff,
            FileInventory.status == FileStatus.ACTIVE,
            FileInventory.storage_type == StorageType.HOT,
        )

        # Get the count of records to be deleted before deleting them
        missing_count = missing_query.count()

        if missing_count > 0:
            missing_query.delete(synchronize_session=False)
            db.commit()

        return updated_count + missing_count

    def _scan_flat_list(self, directory_path: str) -> list[dict]:
        """Get metadata for inventory updates.

        Note: Symlinks are excluded from results to prevent them from appearing
        in the file inventory. Symlinks to cold storage are handled separately
        during the scan phase.
        """
        results = []
        if not os.path.exists(directory_path):
            return results

        for entry in self._recursive_scandir(Path(directory_path)):
            try:
                # Skip symlinks - they should not be added to inventory
                is_symlink = Path(entry.path).is_symlink()
                if is_symlink:
                    continue

                stat = entry.stat(follow_symlinks=False)

                results.append(
                    {
                        "path": entry.path,
                        "size": stat.st_size,
                        "mtime": datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                        "atime": datetime.fromtimestamp(stat.st_atime, tz=UTC),
                        "ctime": datetime.fromtimestamp(stat.st_ctime, tz=UTC),
                    }
                )
            except OSError:
                continue
        return results

    def _update_db_entries_batch(
        self, path: MonitoredPath, files: list[dict], tier: StorageType, db: Session
    ) -> int:
        """Synchronize file metadata with the database in batches for performance."""
        count = 0
        tag_rule_service = TagRuleService(db)
        scan_time = datetime.now(tz=UTC)

        # Pre-fetch tag rules to avoid N+1 queries during rules application
        tag_rules = (
            db.query(TagRule)
            .filter(TagRule.enabled)
            .order_by(TagRule.priority.desc(), TagRule.created_at.asc())
            .all()
        )

        # Process in batches to avoid N+1 queries and memory issues
        batch_size = 100
        for i in range(0, len(files), batch_size):
            batch = files[i : i + batch_size]
            batch_paths = [f["path"] for f in batch]

            # Bulk fetch existing entries for this batch
            existing_entries = {
                e.file_path: e
                for e in db.query(FileInventory)
                .filter(FileInventory.path_id == path.id, FileInventory.file_path.in_(batch_paths))
                .all()
            }

            new_files_batch = []
            updated_files_batch = []
            touched_entries = []

            for info in batch:
                file_path_str = info["path"]
                entry = existing_entries.get(file_path_str)

                location_id = info.get("location_id") if tier == StorageType.COLD else None

                if not entry and tier == StorageType.COLD:
                    # Self-healing check for local/file-based backends
                    leaf_name = Path(file_path_str).name
                    if leaf_name.startswith("ffenc_") and leaf_name.endswith(".ffenc"):
                        try:
                            db_id = int(leaf_name.removeprefix("ffenc_").removesuffix(".ffenc"))
                            entry = (
                                db.query(FileInventory)
                                .filter(FileInventory.id == db_id, FileInventory.path_id == path.id)
                                .first()
                            )
                            if entry:
                                old_ref = entry.file_path
                                logger.info(
                                    "Self-healing (Local/S3): file ID %s moved (new path=%s, old path=%s)",
                                    db_id,
                                    file_path_str,
                                    old_ref,
                                )
                                entry.file_path = file_path_str

                                # Update FileRecord
                                existing_record = (
                                    db.query(FileRecord)
                                    .filter(
                                        FileRecord.path_id == path.id,
                                        FileRecord.cold_storage_path == old_ref,
                                    )
                                    .first()
                                )
                                if existing_record:
                                    existing_record.cold_storage_path = file_path_str
                        except ValueError:
                            pass

                if entry:
                    # Always update last_seen for files found during scan
                    entry.last_seen = scan_time
                    touched_entries.append(entry)

                    updated = False

                    def _normalize_ts(value: datetime | None) -> datetime | None:
                        if value is None:
                            return None
                        if value.tzinfo is None:
                            return value.replace(tzinfo=UTC)
                        return value

                    timestamps_changed = (
                        _normalize_ts(entry.file_mtime) != info["mtime"]
                        or _normalize_ts(entry.file_atime) != info["atime"]
                        or _normalize_ts(entry.file_ctime) != info["ctime"]
                    )
                    if (
                        entry.file_size != info["size"]
                        or entry.status != FileStatus.ACTIVE
                        or entry.storage_type != tier
                        or timestamps_changed
                    ):
                        entry.file_size = info["size"]
                        entry.file_mtime = info["mtime"]
                        entry.file_atime = info["atime"]
                        entry.file_ctime = info["ctime"]
                        entry.status = FileStatus.ACTIVE
                        entry.storage_type = tier
                        updated = True

                    # Backfill cold_storage_location_id if it was never set.
                    if location_id and entry.cold_storage_location_id is None:
                        entry.cold_storage_location_id = location_id
                        updated = True

                    # Extract metadata if missing
                    if entry.file_extension is None or entry.mime_type is None:
                        try:
                            file_path = Path(file_path_str)
                            if file_path.exists():
                                extension, mime_type, checksum = (
                                    FileMetadataExtractor.extract_metadata(file_path)
                                )
                                if entry.file_extension is None and extension:
                                    entry.file_extension = extension
                                    updated = True
                                if entry.mime_type is None and mime_type:
                                    entry.mime_type = mime_type
                                    updated = True
                                if (
                                    entry.checksum is None
                                    and checksum
                                    and info["size"] < 1024 * 1024 * 100
                                ):
                                    entry.checksum = checksum
                                    updated = True
                        except Exception as e:
                            logger.debug(f"Could not extract metadata for {file_path_str}: {e}")

                    if updated:
                        updated_files_batch.append(entry)
                    count += 1
                else:
                    # New file
                    extension = None
                    mime_type = None
                    checksum = None

                    try:
                        file_path = Path(file_path_str)
                        if file_path.exists():
                            extension, mime_type, checksum = FileMetadataExtractor.extract_metadata(
                                file_path
                            )
                    except Exception as e:
                        logger.debug(f"Could not extract metadata for {file_path_str}: {e}")

                    new_entry = FileInventory(
                        path_id=path.id,
                        file_path=file_path_str,
                        storage_type=tier,
                        file_size=info["size"],
                        file_mtime=info["mtime"],
                        file_atime=info["atime"],
                        file_ctime=info["ctime"],
                        status=FileStatus.ACTIVE,
                        file_extension=extension,
                        mime_type=mime_type,
                        checksum=checksum,
                        cold_storage_location_id=location_id,
                        last_seen=scan_time,
                    )
                    db.add(new_entry)
                    new_files_batch.append(new_entry)
                    count += 1

            # Commit batch
            if touched_entries or new_files_batch:
                db.commit()

                # Apply tag rules
                for file_entry in new_files_batch:
                    try:
                        db.refresh(file_entry)
                        tag_rule_service.apply_rules_to_file(file_entry, rules=tag_rules)
                    except Exception as e:
                        logger.exception(
                            f"Error applying tag rules to new file {file_entry.file_path}: {e}"
                        )

                for file_entry in updated_files_batch:
                    try:
                        tag_rule_service.apply_rules_to_file(file_entry, rules=tag_rules)
                    except Exception as e:
                        logger.exception(
                            f"Error applying tag rules to updated file {file_entry.file_path}: {e}"
                        )

        return count

    def _update_db_entries(
        self, path: MonitoredPath, files: list[dict], tier: StorageType, db: Session
    ) -> int:
        """Deprecated: Use _update_db_entries_batch instead."""
        return self._update_db_entries_batch(path, files, tier, db)


# Singleton instance
file_workflow_service = FileWorkflowService()
