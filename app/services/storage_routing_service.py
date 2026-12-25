"""Storage routing service - selects optimal storage location for files."""

import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import (
    ColdStorageLocation,
    FileInventory,
    FileTransactionHistory,
    MonitoredPath,
)
from app.services.cold_storage_backends import get_backend

logger = logging.getLogger(__name__)


@dataclass
class StorageCandidate:
    """Represents a storage location candidate with metrics."""

    location: ColdStorageLocation
    free_space_bytes: int
    file_count: int
    last_error_time: datetime | None
    error_count: int
    score: float  # Higher is better


class StorageRoutingService:
    """Service for selecting optimal storage locations with load balancing."""

    MIN_FREE_SPACE_MB = 1024  # Minimum 1GB free space
    ERROR_GRACE_PERIOD_MINUTES = 15  # Don't use location with recent errors

    @staticmethod
    def free_space_percent(total_bytes: int, free_bytes: int) -> float:
        if total_bytes <= 0:
            return 0.0
        return (free_bytes / total_bytes) * 100

    @staticmethod
    def freezes_blocked_for_location(
        location: ColdStorageLocation, total_bytes: int, free_bytes: int
    ) -> bool:
        """True when free space is at or below the location's critical threshold."""
        free_percent = StorageRoutingService.free_space_percent(total_bytes, free_bytes)
        return free_percent <= location.critical_threshold_percent

    @staticmethod
    def select_storage_location(
        db: Session,
        monitored_path: MonitoredPath,
        file_size_bytes: int,
        file_extension: str | None = None,
    ) -> ColdStorageLocation | None:
        """
        Select the best storage location for a file.

        Uses a scoring algorithm that considers:
        1. Free space (higher is better)
        2. Current load (fewer files is better)
        3. Recent errors (avoid locations with recent failures)
        4. Storage affinity rules (if configured)

        Args:
            db: Database session
            monitored_path: The monitored path configuration
            file_size_bytes: Size of the file to store
            file_extension: File extension for affinity rules

        Returns:
            Selected ColdStorageLocation, or None if no suitable location found
        """
        if not monitored_path.storage_locations:
            logger.error(f"No storage locations configured for path {monitored_path.id}")
            return None

        candidates = StorageRoutingService._evaluate_candidates(db, monitored_path, file_size_bytes)

        if not candidates:
            logger.warning(
                f"No suitable storage locations for path {monitored_path.id} "
                f"(file size: {file_size_bytes} bytes)"
            )
            return None

        # Sort by score descending and pick the best
        candidates.sort(key=lambda c: c.score, reverse=True)
        best = candidates[0]

        logger.info(
            f"Selected storage location: {best.location.name} (path={best.location.path}) "
            f"score={best.score:.2f}, free_space={best.free_space_bytes / 1024 / 1024 / 1024:.2f}GB"
        )

        return best.location

    @staticmethod
    def _free_space_for_location(
        backend, location: ColdStorageLocation
    ) -> tuple[int | None, int | None]:
        """Return (total_bytes, free_bytes) for local backends, or (None, sentinel) otherwise."""
        if not backend.capabilities().supports_local_path_stats:
            return None, 10**15
        stat = shutil.disk_usage(Path(location.path))
        return stat.total, stat.free

    @staticmethod
    def _location_meets_freeze_space_requirements(
        location: ColdStorageLocation,
        free_space: int,
        file_size_bytes: int,
    ) -> bool:
        min_space = StorageRoutingService.MIN_FREE_SPACE_MB * 1024 * 1024
        if free_space < min_space:
            logger.debug(
                "Location %s insufficient space: %s < %s",
                location.name,
                free_space,
                min_space,
            )
            return False
        required_space = file_size_bytes + (1024 * 1024)
        if free_space < required_space:
            logger.debug(
                "Location %s not enough space for file: %s < %s",
                location.name,
                free_space,
                required_space,
            )
            return False
        return True

    @staticmethod
    def _evaluate_single_location(
        db: Session,
        monitored_path: MonitoredPath,
        location: ColdStorageLocation,
        file_size_bytes: int,
        error_cutoff: datetime,
    ) -> StorageCandidate | None:
        if location.paused:
            logger.debug("Skipping paused storage location: %s", location.name)
            return None

        backend = get_backend(location)
        is_valid, _validation_error = backend.validate_location(location)
        if not is_valid:
            logger.warning("Storage location not accessible: %s", location.path)
            return None

        total_bytes, free_space = StorageRoutingService._free_space_for_location(backend, location)
        if total_bytes is not None and StorageRoutingService.freezes_blocked_for_location(
            location, total_bytes, free_space
        ):
            logger.warning(
                "Skipping cold storage location %s for freeze: free space %.1f%% "
                "is at or below critical threshold %s%% (thaws still allowed)",
                location.name,
                StorageRoutingService.free_space_percent(total_bytes, free_space),
                location.critical_threshold_percent,
            )
            return None

        if not StorageRoutingService._location_meets_freeze_space_requirements(
            location, free_space, file_size_bytes
        ):
            return None

        file_count = (
            db.query(FileInventory)
            .filter(
                FileInventory.path_id == monitored_path.id,
                FileInventory.cold_storage_location_id == location.id,
                FileInventory.storage_type == "cold",
            )
            .count()
        )
        recent_errors = (
            db.query(FileTransactionHistory)
            .filter(
                FileTransactionHistory.new_storage_location_id == location.id,
                FileTransactionHistory.success == False,
                FileTransactionHistory.created_at >= error_cutoff,
            )
            .count()
        )
        score = StorageRoutingService._calculate_score(free_space, file_count, recent_errors)
        return StorageCandidate(
            location=location,
            free_space_bytes=free_space,
            file_count=file_count,
            last_error_time=None,
            error_count=recent_errors,
            score=score,
        )

    @staticmethod
    def _evaluate_candidates(
        db: Session, monitored_path: MonitoredPath, file_size_bytes: int
    ) -> list[StorageCandidate]:
        """
        Evaluate all storage locations and score them.

        Args:
            db: Database session
            monitored_path: The monitored path configuration
            file_size_bytes: Size of the file to store

        Returns:
            List of candidates that meet minimum requirements
        """
        candidates = []
        now = datetime.now(tz=UTC)
        error_cutoff = now - timedelta(minutes=StorageRoutingService.ERROR_GRACE_PERIOD_MINUTES)

        for location in monitored_path.storage_locations:
            try:
                candidate = StorageRoutingService._evaluate_single_location(
                    db, monitored_path, location, file_size_bytes, error_cutoff
                )
                if candidate is not None:
                    candidates.append(candidate)
            except Exception as e:
                logger.error(
                    "Error evaluating storage location %s: %s", location.path, e, exc_info=True
                )
                continue

        return candidates

    @staticmethod
    def _calculate_score(free_space: int, file_count: int, error_count: int) -> float:
        """
        Calculate a score for a storage location.

        Scoring factors:
        - Free space (normalized): 0-50 points
        - Load (inverse): 0-30 points
        - Error penalty: -10 points per recent error

        Args:
            free_space: Available space in bytes
            file_count: Number of files already stored
            error_count: Number of recent errors

        Returns:
            Score (higher is better)
        """
        # Free space score (logarithmic scaling)
        # 10GB = 50 points, 40GB = 100 points (before cap)
        free_space_gb = free_space / (1024**3)
        space_score = min(50.0, 50.0 * (free_space_gb / 10.0) ** 0.5)

        # Load score (inverse - fewer files is better)
        # 0 files = 30 points, 10000 files = 0 points
        load_score = max(0.0, 30.0 * (1 - file_count / 10000.0))

        # Error penalty
        error_penalty = error_count * 10.0

        total_score = space_score + load_score - error_penalty
        return max(0.0, total_score)

    @staticmethod
    def has_sufficient_space(location: ColdStorageLocation, file_size_bytes: int) -> bool:
        """
        Quick check if a location has enough space for a file.

        Args:
            location: Storage location to check
            file_size_bytes: Size of the file to store

        Returns:
            True if location has sufficient space
        """
        try:
            backend = get_backend(location)
            is_valid, _validation_error = backend.validate_location(location)
            if not is_valid:
                return False

            if not backend.capabilities().supports_local_path_stats:
                return True

            stat = shutil.disk_usage(Path(location.path))
            if StorageRoutingService.freezes_blocked_for_location(location, stat.total, stat.free):
                return False
            min_space = StorageRoutingService.MIN_FREE_SPACE_MB * 1024 * 1024
            required_space = file_size_bytes + (1024 * 1024)  # +1MB buffer

            return stat.free >= max(min_space, required_space)

        except Exception:
            logger.exception(f"Error checking space for {location.path}")
            return False

    @staticmethod
    def get_location_health(
        db: Session, location: ColdStorageLocation, monitored_path_id: int
    ) -> dict:
        """
        Get health metrics for a storage location.

        Args:
            db: Database session
            location: Storage location to check
            monitored_path_id: Monitored path ID

        Returns:
            Dictionary with health metrics
        """
        try:
            backend = get_backend(location)
            is_valid, validation_error = backend.validate_location(location)
            if not is_valid:
                return {
                    "healthy": False,
                    "reason": validation_error or "Location not accessible",
                    "free_space_bytes": 0,
                    "file_count": 0,
                    "recent_errors": 0,
                }
            has_local_stats = backend.capabilities().supports_local_path_stats
            stat = shutil.disk_usage(Path(location.path)) if has_local_stats else None

            file_count = (
                db.query(FileInventory)
                .filter(
                    FileInventory.path_id == monitored_path_id,
                    FileInventory.cold_storage_location_id == location.id,
                    FileInventory.storage_type == "cold",
                )
                .count()
            )

            error_cutoff = datetime.now(tz=UTC) - timedelta(
                minutes=StorageRoutingService.ERROR_GRACE_PERIOD_MINUTES
            )
            recent_errors = (
                db.query(FileTransactionHistory)
                .filter(
                    FileTransactionHistory.new_storage_location_id == location.id,
                    FileTransactionHistory.success == False,
                    FileTransactionHistory.created_at >= error_cutoff,
                )
                .count()
            )

            freezes_blocked = False
            free_percent = None
            enough_space = True
            if stat is not None:
                free_percent = StorageRoutingService.free_space_percent(stat.total, stat.free)
                freezes_blocked = StorageRoutingService.freezes_blocked_for_location(
                    location, stat.total, stat.free
                )
                enough_space = stat.free > StorageRoutingService.MIN_FREE_SPACE_MB * 1024 * 1024
            healthy = enough_space and recent_errors == 0 and not freezes_blocked

            reason = None
            if not healthy:
                if freezes_blocked:
                    reason = (
                        f"Critical disk space: {free_percent:.1f}% free "
                        f"(threshold {location.critical_threshold_percent}%) — freezes paused"
                    )
                elif (
                    stat is not None
                    and stat.free < StorageRoutingService.MIN_FREE_SPACE_MB * 1024 * 1024
                ):
                    reason = "Low space"
                else:
                    reason = "Recent errors"

            return {
                "healthy": healthy,
                "reason": reason,
                "free_space_bytes": stat.free if stat is not None else None,
                "free_space_gb": (stat.free / (1024**3)) if stat is not None else None,
                "free_space_percent": free_percent,
                "freezes_blocked": freezes_blocked,
                "file_count": file_count,
                "recent_errors": recent_errors,
            }

        except Exception as e:
            logger.exception(f"Error getting health for {location.path}")
            return {
                "healthy": False,
                "reason": str(e),
                "free_space_bytes": 0,
                "file_count": 0,
                "recent_errors": 0,
            }


# Singleton instance
storage_routing_service = StorageRoutingService()
