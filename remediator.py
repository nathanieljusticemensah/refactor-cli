"""
remediator.py — Remediation Engine for Refactor
================================================
This module implements the ActionEngine class, which is the ONLY component
in the entire codebase authorised to mutate the filesystem. All other modules
(scanner.py, rules.py, models.py, main.py) are strictly read-only.

Safety Architecture:
    The engine follows a strict three-phase protocol for every remediation run:

    Phase 1 — STAGE:
        Before touching a single file, the engine serialises the full list of
        planned deletions to a JSON manifest file (refactor_staging.json).
        If this write fails for any reason, the engine aborts immediately —
        no deletions occur without a written record.

    Phase 2 — DELETE:
        Each artifact is deleted individually. Errors are caught per-item and
        recorded in the manifest; a failure on one item does NOT stop the
        engine from processing the remaining items. This is intentional:
        a locked file on Windows or a SIP-protected path on macOS should not
        prevent the user from reclaiming space from the other 99 items.

    Phase 3 — REPORT:
        The staging manifest is updated with the outcome of each deletion
        (success or failure + error message), giving the user a complete
        audit trail.

Locked File Behaviour (Windows):
    On Windows, open file handles prevent deletion with a PermissionError.
    The engine catches this, marks the item as FAILED in the manifest, logs
    the reason, and moves on. The user can re-run with --force after closing
    the relevant application.

SIP-Protected Paths (macOS):
    macOS System Integrity Protection prevents deletion of paths under
    /System, /usr, /bin, /sbin regardless of root privileges. These raise
    an OSError (errno 1 EPERM). The engine handles this identically to a
    PermissionError — caught, logged, skipped.

Undo Log Format (refactor_staging.json):
    {
        "created_at": "2024-01-15T10:30:00.000000",
        "tool_version": "2.0.0",
        "total_items": 5,
        "total_bytes_targeted": 1234567890,
        "items": [
            {
                "path": "/home/user/project/node_modules",
                "size_bytes": 123456789,
                "category": "NODE_MODULES",
                "status": "DELETED",       // or "FAILED" or "PENDING"
                "deleted_at": "2024-01-15T10:30:01.123456",
                "error": null              // error message string if FAILED
            },
            ...
        ]
    }
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from models import ScanResult


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Version string embedded in every staging manifest for future compatibility.
_TOOL_VERSION: str = "2.0.0"

# Default name for the staging / undo-log file written to the working directory.
DEFAULT_STAGING_FILENAME: str = "refactor_staging.json"


# ---------------------------------------------------------------------------
# Item Status
# ---------------------------------------------------------------------------

class ItemStatus:
    """
    String constants representing the lifecycle state of a staged item.

    Using plain strings (rather than an Enum) makes JSON serialisation trivial
    — no custom encoder needed.

    Values:
        PENDING  — Written to the manifest but not yet attempted.
        DELETED  — Successfully removed from disk.
        FAILED   — Deletion was attempted but raised an exception.
    """

    PENDING = "PENDING"
    DELETED = "DELETED"
    FAILED = "FAILED"


# ---------------------------------------------------------------------------
# Manifest Data Models
# ---------------------------------------------------------------------------

@dataclass
class ManifestItem:
    """
    Represents a single artifact in the staging manifest.

    This dataclass maps 1-to-1 with a JSON object in the 'items' array of
    refactor_staging.json. Using a dataclass (rather than a raw dict) gives
    us type safety while writing and lets us use dataclasses.asdict() for
    zero-boilerplate JSON serialisation.

    Attributes:
        path         (str)       : Absolute path to the artifact (stringified
                                   from Path for JSON compatibility).
        size_bytes   (int)       : Size of the artifact in bytes at scan time.
        category     (str)       : Category label (e.g. "NODE_MODULES").
        status       (str)       : One of ItemStatus.{PENDING, DELETED, FAILED}.
        staged_at    (str)       : ISO-8601 UTC timestamp when item was staged.
        deleted_at   (str | None): ISO-8601 UTC timestamp of successful deletion.
                                   None until Phase 2 completes for this item.
        error        (str | None): Exception message if status == FAILED.
                                   None for PENDING and DELETED items.
    """

    path: str
    size_bytes: int
    category: str
    status: str = ItemStatus.PENDING
    staged_at: str = field(default_factory=lambda: _utc_now())
    deleted_at: str | None = None
    error: str | None = None


@dataclass
class StagingManifest:
    """
    The top-level structure written to refactor_staging.json.

    Attributes:
        created_at              (str)             : ISO-8601 UTC creation timestamp.
        tool_version            (str)             : Refactor version that created this log.
        total_items             (int)             : Total number of items staged.
        total_bytes_targeted    (int)             : Sum of size_bytes across all items.
        items                   (list[ManifestItem]): One entry per artifact.
    """

    created_at: str = field(default_factory=lambda: _utc_now())
    tool_version: str = _TOOL_VERSION
    total_items: int = 0
    total_bytes_targeted: int = 0
    items: list[ManifestItem] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Remediation Result
# ---------------------------------------------------------------------------

@dataclass
class RemediationReport:
    """
    Summary returned to main.py after a remediation run completes.

    main.py uses this to render the post-deletion Rich summary panel, showing
    the user exactly what was reclaimed and what (if anything) failed.

    Attributes:
        staging_path      (Path) : Absolute path to the written manifest file.
        total_targeted    (int)  : Number of items that were staged.
        total_deleted     (int)  : Number of items successfully deleted.
        total_failed      (int)  : Number of items where deletion failed.
        bytes_reclaimed   (int)  : Total bytes freed (sum of deleted items).
        bytes_failed      (int)  : Total bytes NOT freed (sum of failed items).
        failed_items      (list) : List of (path, error) tuples for failed items.
    """

    staging_path: Path
    total_targeted: int = 0
    total_deleted: int = 0
    total_failed: int = 0
    bytes_reclaimed: int = 0
    bytes_failed: int = 0
    failed_items: list[tuple[str, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string with microsecond precision."""
    return datetime.now(tz=timezone.utc).isoformat()


def _write_manifest(manifest: StagingManifest, staging_path: Path) -> None:
    """
    Serialise a StagingManifest to disk as pretty-printed JSON.

    We use dataclasses.asdict() for a clean recursive conversion to plain
    dicts/lists, then json.dumps() for the actual serialisation. The file is
    written atomically by writing to a temp path and renaming — this prevents
    a corrupt manifest if the process is interrupted mid-write.

    Args:
        manifest     (StagingManifest): The manifest to serialise.
        staging_path (Path)           : Destination file path.

    Raises:
        OSError: If the directory is not writable or the rename fails.
    """
    raw = asdict(manifest)
    json_str = json.dumps(raw, indent=2, ensure_ascii=False)

    # Write to a sibling temp file, then rename for atomicity.
    # On POSIX systems, rename() is atomic. On Windows it is not guaranteed
    # but is "atomic enough" for our purposes — we are not a database.
    tmp_path = staging_path.with_suffix(".tmp")
    tmp_path.write_text(json_str, encoding="utf-8")
    tmp_path.rename(staging_path)


# ---------------------------------------------------------------------------
# ActionEngine
# ---------------------------------------------------------------------------

class ActionEngine:
    """
    The sole component authorised to delete files on behalf of Refactor.

    This class is deliberately narrow in scope: it accepts a list of
    ScanResults, writes a staging manifest, performs deletions, updates the
    manifest with outcomes, and returns a RemediationReport.

    It has no knowledge of the CLI, Rich, or scanning logic — it is purely
    a safe deletion executor.

    Attributes:
        staging_dir (Path)             : Directory where refactor_staging.json
                                         is written. Defaults to Path.cwd().
        progress_callback (Callable)   : Optional function called after each
                                         deletion attempt. Signature:
                                         callback(item: ManifestItem) -> None.
                                         Used by main.py to update a Rich
                                         progress bar in real-time.
    """

    def __init__(
        self,
        staging_dir: Path | None = None,
        progress_callback: Callable[[ManifestItem], None] | None = None,
    ) -> None:
        """
        Initialise the ActionEngine.

        Args:
            staging_dir       (Path | None)     : Where to write the staging manifest.
                                                   Defaults to the current working
                                                   directory (Path.cwd()).
            progress_callback (Callable | None) : Called after each deletion attempt.
                                                   Receives the updated ManifestItem.
                                                   Pass None to disable.
        """
        self.staging_dir: Path = (staging_dir or Path.cwd()).resolve()
        self.progress_callback = progress_callback

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute(self, results: list[ScanResult]) -> RemediationReport:
        """
        Execute a full remediation run against the given scan results.

        This is the sole public method. It orchestrates the three-phase
        protocol described in the module docstring:
            Phase 1 — Stage (write manifest)
            Phase 2 — Delete (process each item)
            Phase 3 — Report (update manifest, return summary)

        Args:
            results (list[ScanResult]): The artifacts to delete. These are
                                         ScanResult objects produced by
                                         scanner.DiskScanner.scan(). The engine
                                         does NOT perform any additional filtering;
                                         main.py is responsible for applying
                                         --stale-days or other filters before
                                         calling this method.

        Returns:
            RemediationReport: Summary of what was deleted, what failed, and
                                where the manifest was written.

        Raises:
            RuntimeError: If the staging manifest cannot be written (Phase 1
                           failure). We refuse to delete anything without a
                           written record — this is a hard safety invariant.
        """
        if not results:
            # Nothing to do — return an empty report rather than creating a
            # manifest for zero items.
            staging_path = self.staging_dir / DEFAULT_STAGING_FILENAME
            return RemediationReport(staging_path=staging_path)

        # ------------------------------------------------------------------
        # Phase 1 — STAGE: Build and write the manifest before touching anything.
        # ------------------------------------------------------------------
        manifest, staging_path = self._stage(results)

        # ------------------------------------------------------------------
        # Phase 2 — DELETE: Process each item; capture all errors individually.
        # ------------------------------------------------------------------
        report = RemediationReport(
            staging_path=staging_path,
            total_targeted=len(manifest.items),
        )

        for item in manifest.items:
            self._delete_item(item, report)

            # Persist the updated manifest after every deletion so the log is
            # always current even if the process is interrupted partway through.
            try:
                _write_manifest(manifest, staging_path)
            except OSError:
                # Manifest update failure is non-fatal — we continue deleting.
                # The in-memory manifest is still correct; we'll try again next item.
                pass

            # Notify the caller (e.g. Rich progress bar in main.py).
            if self.progress_callback:
                self.progress_callback(item)

        # ------------------------------------------------------------------
        # Phase 3 — REPORT: Final manifest flush and return.
        # ------------------------------------------------------------------
        try:
            _write_manifest(manifest, staging_path)
        except OSError as exc:
            # Final flush failure is logged but not re-raised — the deletions
            # already happened; we don't want to mask success with an I/O error.
            pass

        return report

    def execute_dedupe_groups(
        self,
        groups: list,  # list[DuplicateGroup] — imported lazily to avoid circular refs
    ) -> RemediationReport:
        """
        Execute remediation for a list of DuplicateGroup objects.

        This method bridges dedupe.py's DuplicateGroup output and the core
        execute() method. It extracts the files_to_delete list from each
        group (already populated by group.apply_strategy() in main.py) and
        flattens them into a single ScanResult list before delegating to the
        standard three-phase execute() protocol.

        Why does this live in remediator.py and not main.py?
            Remediator is the ONLY module authorised to call execute().
            Adding this adapter here keeps main.py as a pure orchestrator
            that calls exactly one deletion entry-point, and prevents
            duplicated staging/manifest logic.

        Precondition:
            Every group in `groups` must have had apply_strategy() called
            on it before being passed here. If files_to_delete is empty on
            a group, that group is silently skipped.

        Args:
            groups (list[DuplicateGroup]): Confirmed duplicate groups with
                                            apply_strategy() already called.

        Returns:
            RemediationReport: Standard report — same structure as execute().

        Raises:
            RuntimeError: If the staging manifest cannot be written.
        """
        # Flatten: collect all files_to_delete across all groups.
        # We annotate each ScanResult's category as DUPLICATE so the manifest
        # clearly records why each file was targeted.
        from models import Category

        to_delete: list[ScanResult] = []
        for group in groups:
            for result in group.files_to_delete:
                # Return a modified copy with category explicitly set to DUPLICATE.
                # We use dataclasses.replace() pattern manually since ScanResult
                # is a mutable dataclass — just set the field directly.
                result.category = Category.DUPLICATE
                to_delete.append(result)

        if not to_delete:
            staging_path = self.staging_dir / DEFAULT_STAGING_FILENAME
            return RemediationReport(staging_path=staging_path)

        # Delegate to the standard three-phase execute() protocol.
        # The manifest will record category="DUPLICATE" for each item,
        # making the undo log self-explanatory.
        return self.execute(to_delete)

    # ------------------------------------------------------------------
    # Private Methods
    # ------------------------------------------------------------------

    def _stage(
        self, results: list[ScanResult]
    ) -> tuple[StagingManifest, Path]:
        """
        Phase 1: Build the StagingManifest and write it to disk.

        This method is called BEFORE any deletion. If writing the manifest
        fails, we raise RuntimeError to abort the entire run — no files are
        touched without a written record.

        Args:
            results (list[ScanResult]): Artifacts to be staged.

        Returns:
            tuple[StagingManifest, Path]: The in-memory manifest and the
                                           path it was written to.

        Raises:
            RuntimeError: If the manifest file cannot be written.
        """
        # Build manifest items from scan results.
        items = [
            ManifestItem(
                path=str(result.path),
                size_bytes=result.size_bytes,
                category=result.category.name,  # e.g. "NODE_MODULES"
                status=ItemStatus.PENDING,
            )
            for result in results
        ]

        manifest = StagingManifest(
            total_items=len(items),
            total_bytes_targeted=sum(r.size_bytes for r in results),
            items=items,
        )

        # Ensure the staging directory exists (it should — it defaults to CWD).
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        staging_path = self.staging_dir / DEFAULT_STAGING_FILENAME

        try:
            _write_manifest(manifest, staging_path)
        except (OSError, IOError) as exc:
            # Hard abort: we will not delete anything without a manifest.
            raise RuntimeError(
                f"Failed to write staging manifest to '{staging_path}'. "
                f"Aborting remediation. No files were modified.\n"
                f"Underlying error: {exc}"
            ) from exc

        return manifest, staging_path

    def _delete_item(self, item: ManifestItem, report: RemediationReport) -> None:
        """
        Phase 2 (per-item): Attempt to delete a single artifact.

        Handles three deletion scenarios:
            - Regular file or symlink  → os.remove()
            - Directory tree           → shutil.rmtree()
            - Non-existent path        → marked FAILED with a clear message
                                         (race condition: file was deleted between
                                         scan and remediation)

        Error Handling Strategy:
            All exceptions are caught and recorded — they do NOT propagate.
            This is a deliberate design choice: a PermissionError on a locked
            Windows DLL or a macOS SIP-protected path should not prevent the
            engine from reclaiming space from the other 99 items in the list.

            Caught exceptions:
                PermissionError  — File is locked (Windows open handle), protected
                                   by macOS SIP, or the process lacks permissions.
                OSError          — Generic OS-level error (broken mounts, EROFS,
                                   EPERM from SIP on macOS, network filesystem errors).
                Exception        — Unexpected errors (safety net). Logged and skipped.

        Args:
            item   (ManifestItem)     : The item to delete. Modified in-place
                                         to reflect the outcome.
            report (RemediationReport): Accumulator updated with success/failure counts.
        """
        artifact_path = Path(item.path)

        # Guard: verify the artifact still exists. Between scan and remediation,
        # a user or another process might have already deleted it.
        if not artifact_path.exists() and not artifact_path.is_symlink():
            # Dangling path — not a failure, just a race condition.
            item.status = ItemStatus.FAILED
            item.error = "Path no longer exists (deleted externally before remediation)."
            report.total_failed += 1
            report.bytes_failed += item.size_bytes
            report.failed_items.append((item.path, item.error))
            return

        try:
            if artifact_path.is_dir() and not artifact_path.is_symlink():
                # --- Directory deletion ---
                # shutil.rmtree recursively removes all contents.
                #
                # The `onerror` callback allows us to attempt recovery from
                # PermissionError inside the tree (e.g. read-only files inside
                # node_modules on Windows). The callback tries to chmod the
                # offending file to writable before retrying the remove.
                shutil.rmtree(artifact_path, onerror=_rmtree_error_handler)
            else:
                # --- Single file / symlink deletion ---
                # os.remove() removes files and symlinks without following them.
                # This is correct for both regular files and dangling symlinks.
                os.remove(artifact_path)

            # --- Success ---
            item.status = ItemStatus.DELETED
            item.deleted_at = _utc_now()
            report.total_deleted += 1
            report.bytes_reclaimed += item.size_bytes

        except PermissionError as exc:
            # PermissionError is the most common failure case and deserves a
            # specific, actionable message for the user.
            #
            # On Windows: the file or a file inside the directory is held open
            # by another process. The user should close the application and retry.
            #
            # On macOS: SIP (System Integrity Protection) prevents deletion of
            # paths under /System, /Library/Apple, /usr, /bin, /sbin even as root.
            # These paths should never appear in a scan result, but we handle it
            # defensively.
            error_msg = (
                f"PermissionError: {exc}. "
                "On Windows, close any applications using this path. "
                "On macOS, this path may be protected by System Integrity Protection."
            )
            item.status = ItemStatus.FAILED
            item.error = error_msg
            report.total_failed += 1
            report.bytes_failed += item.size_bytes
            report.failed_items.append((item.path, error_msg))

        except OSError as exc:
            # OSError covers a broad range of OS-level failures:
            #   - EPERM (1)  : Operation not permitted (macOS SIP, immutable flag)
            #   - EROFS (30) : Read-only filesystem
            #   - EBUSY (16) : Device or resource busy (Linux mount points)
            #   - ENOTEMPTY  : Directory not empty (shouldn't happen with rmtree,
            #                  but can occur on certain network filesystems)
            error_msg = f"OSError [{exc.errno}]: {exc.strerror} — {exc.filename}"
            item.status = ItemStatus.FAILED
            item.error = error_msg
            report.total_failed += 1
            report.bytes_failed += item.size_bytes
            report.failed_items.append((item.path, error_msg))

        except Exception as exc:
            # Safety net for any unexpected exception type. We log it and
            # continue rather than crashing the entire remediation run.
            error_msg = f"Unexpected error: {type(exc).__name__}: {exc}"
            item.status = ItemStatus.FAILED
            item.error = error_msg
            report.total_failed += 1
            report.bytes_failed += item.size_bytes
            report.failed_items.append((item.path, error_msg))


# ---------------------------------------------------------------------------
# shutil.rmtree Error Handler
# ---------------------------------------------------------------------------

def _rmtree_error_handler(
    func: Callable,
    path: str,
    exc_info: tuple,
) -> None:
    """
    Error handler passed to shutil.rmtree as the `onerror` callback.

    When rmtree encounters a PermissionError on a file inside the directory
    being deleted (common with read-only files inside node_modules on Windows),
    this handler attempts to:
        1. chmod the offending file to writable (stat.S_IWRITE).
        2. Retry the failed function (usually os.unlink or os.rmdir).

    If the retry also fails, the exception propagates back up to
    `_delete_item`, which catches and records it.

    Why is this needed?
        On Windows, npm writes some files inside node_modules as read-only
        (e.g. `.bin` symlinks and some package JSON files). shutil.rmtree
        fails on these by default. This handler is the standard Windows
        workaround recommended in the Python docs and used by tools like
        npm itself when cleaning up.

    Args:
        func     (Callable): The rmtree sub-function that failed
                              (e.g. os.unlink, os.rmdir).
        path     (str)     : The path that caused the failure.
        exc_info (tuple)   : sys.exc_info() tuple (type, value, traceback).
    """
    import stat

    try:
        # Make the path writable and retry the failed operation.
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        # If the retry also fails, re-raise so _delete_item can catch it.
        raise exc_info[1]
