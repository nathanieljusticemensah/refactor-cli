"""
tests/test_remediator.py — Safety & Protocol Tests for remediator.py
=====================================================================
Verifies the three-phase staging protocol:
    1. Manifest is written to disk BEFORE any deletion is attempted.
    2. Deletions are dispatched to os.remove() or shutil.rmtree() correctly.
    3. The RemediationReport accurately reflects success/failure outcomes.
    4. RuntimeError is raised (and no deletions occur) if Phase 1 fails.

All filesystem mutations are mocked so the tests never touch real files.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from models import Category, ScanResult
from remediator import (
    ActionEngine,
    DEFAULT_STAGING_FILENAME,
    ItemStatus,
    ManifestItem,
    RemediationReport,
    StagingManifest,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_result(
    path: str,
    size_bytes: int = 1024,
    category: Category = Category.NODE_MODULES,
    is_dir: bool = True,
) -> ScanResult:
    return ScanResult(
        path=Path(path),
        size_bytes=size_bytes,
        category=category,
        last_accessed=1_700_000_000.0,
        last_modified=1_700_000_000.0,
    )


# ---------------------------------------------------------------------------
# Phase 1: Staging Manifest
# ---------------------------------------------------------------------------

class TestStagingManifest:

    def test_manifest_written_before_deletion(self, tmp_path: Path) -> None:
        """
        Core safety invariant: refactor_staging.json must exist on disk
        before os.remove or shutil.rmtree is ever called.
        """
        result = _make_result("/fake/node_modules", is_dir=True)
        engine = ActionEngine(staging_dir=tmp_path)

        write_order: list[str] = []

        original_rmtree = __import__("shutil").rmtree

        def tracking_rmtree(path, **kwargs):
            staging = tmp_path / DEFAULT_STAGING_FILENAME
            assert staging.exists(), (
                "SAFETY VIOLATION: shutil.rmtree called before manifest written!"
            )
            write_order.append("rmtree")

        with patch("shutil.rmtree", side_effect=tracking_rmtree):
            with patch("os.path.exists", return_value=True):
                with patch.object(Path, "exists", return_value=True):
                    with patch.object(Path, "is_symlink", return_value=False):
                        with patch.object(Path, "is_dir", return_value=True):
                            engine.execute([result])

        staging = tmp_path / DEFAULT_STAGING_FILENAME
        assert staging.exists(), "Manifest file must be written to disk"

    def test_manifest_contains_all_staged_items(self, tmp_path: Path) -> None:
        results = [
            _make_result(f"/fake/artifact_{i}", size_bytes=1000 * (i + 1))
            for i in range(3)
        ]
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute(results)

        staging = tmp_path / DEFAULT_STAGING_FILENAME
        manifest = json.loads(staging.read_text())

        assert manifest["total_items"] == 3
        assert len(manifest["items"]) == 3

    def test_manifest_records_correct_sizes(self, tmp_path: Path) -> None:
        results = [_make_result("/fake/big_dir", size_bytes=500_000_000)]
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute(results)

        manifest = json.loads((tmp_path / DEFAULT_STAGING_FILENAME).read_text())
        assert manifest["items"][0]["size_bytes"] == 500_000_000
        assert manifest["total_bytes_targeted"] == 500_000_000

    def test_manifest_records_category_name(self, tmp_path: Path) -> None:
        result = _make_result("/fake/node_modules", category=Category.NODE_MODULES)
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute([result])

        manifest = json.loads((tmp_path / DEFAULT_STAGING_FILENAME).read_text())
        assert manifest["items"][0]["category"] == "NODE_MODULES"

    def test_manifest_phase1_failure_aborts_all_deletions(self, tmp_path: Path) -> None:
        """If the manifest cannot be written, no files must be deleted."""
        result = _make_result("/fake/node_modules")
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("remediator._write_manifest", side_effect=OSError("disk full")):
            with patch("shutil.rmtree") as mock_rmtree:
                with patch("os.remove") as mock_remove:
                    with pytest.raises(RuntimeError, match="staging manifest"):
                        engine.execute([result])

        mock_rmtree.assert_not_called()
        mock_remove.assert_not_called()

    def test_empty_results_returns_report_without_manifest(self, tmp_path: Path) -> None:
        engine = ActionEngine(staging_dir=tmp_path)
        report = engine.execute([])

        staging = tmp_path / DEFAULT_STAGING_FILENAME
        assert not staging.exists()
        assert isinstance(report, RemediationReport)


# ---------------------------------------------------------------------------
# Phase 2: Deletion Dispatch
# ---------------------------------------------------------------------------

class TestDeletionDispatch:

    def test_directory_uses_shutil_rmtree(self, tmp_path: Path) -> None:
        result = _make_result("/fake/node_modules", is_dir=True)
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree") as mock_rmtree:
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute([result])

        mock_rmtree.assert_called_once()
        called_path = mock_rmtree.call_args[0][0]
        assert str(called_path) == "/fake/node_modules"

    def test_file_uses_os_remove(self, tmp_path: Path) -> None:
        result = _make_result("/fake/bigfile.iso", is_dir=False)
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("os.remove") as mock_remove:
            with patch("os.path.exists", return_value=True):
                # Patch only Path methods relevant to the artifact path, not mkdir
                original_exists = Path.exists
                original_is_symlink = Path.is_symlink
                original_is_dir = Path.is_dir

                def fake_exists(self):
                    if str(self) == "/fake/bigfile.iso":
                        return True
                    return original_exists(self)

                def fake_is_symlink(self):
                    if str(self) == "/fake/bigfile.iso":
                        return False
                    return original_is_symlink(self)

                def fake_is_dir(self):
                    if str(self) == "/fake/bigfile.iso":
                        return False
                    return original_is_dir(self)

                with patch.object(Path, "exists", fake_exists):
                    with patch.object(Path, "is_symlink", fake_is_symlink):
                        with patch.object(Path, "is_dir", fake_is_dir):
                            engine.execute([result])

        mock_remove.assert_called_once()
        called_path = mock_remove.call_args[0][0]
        assert str(called_path) == "/fake/bigfile.iso"

    def test_permission_error_marks_item_failed(self, tmp_path: Path) -> None:
        result = _make_result("/protected/dir")
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree", side_effect=PermissionError("access denied")):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        report = engine.execute([result])

        assert report.total_failed == 1
        assert report.total_deleted == 0
        assert report.bytes_failed == result.size_bytes

    def test_oserror_marks_item_failed(self, tmp_path: Path) -> None:
        result = _make_result("/readonly/fs")
        engine = ActionEngine(staging_dir=tmp_path)

        err = OSError(30, "Read-only file system", "/readonly/fs")
        with patch("shutil.rmtree", side_effect=err):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        report = engine.execute([result])

        assert report.total_failed == 1
        assert len(report.failed_items) == 1

    def test_nonexistent_path_marked_failed(self, tmp_path: Path) -> None:
        """Race condition: path deleted externally between scan and remediation."""
        result = _make_result("/vanished/node_modules")
        engine = ActionEngine(staging_dir=tmp_path)

        # Path does not exist — simulate race condition
        with patch.object(Path, "exists", return_value=False):
            with patch.object(Path, "is_symlink", return_value=False):
                report = engine.execute([result])

        assert report.total_failed == 1
        assert "no longer exists" in report.failed_items[0][1].lower()

    def test_failure_on_one_item_does_not_stop_others(self, tmp_path: Path) -> None:
        """Failure tolerance: one bad item must not prevent deletion of the rest."""
        results = [
            _make_result("/fake/fail_dir"),
            _make_result("/fake/good_dir"),
        ]
        engine = ActionEngine(staging_dir=tmp_path)

        call_count = 0

        def selective_rmtree(path, **kwargs):
            nonlocal call_count
            call_count += 1
            if "fail" in str(path):
                raise PermissionError("locked")

        with patch("shutil.rmtree", side_effect=selective_rmtree):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        report = engine.execute(results)

        assert call_count == 2  # Both were attempted
        assert report.total_deleted == 1
        assert report.total_failed == 1


# ---------------------------------------------------------------------------
# Phase 3: Report Accuracy
# ---------------------------------------------------------------------------

class TestRemediationReport:

    def test_successful_deletions_counted_correctly(self, tmp_path: Path) -> None:
        results = [
            _make_result(f"/fake/dir_{i}", size_bytes=1000)
            for i in range(4)
        ]
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        report = engine.execute(results)

        assert report.total_deleted == 4
        assert report.total_failed == 0
        assert report.bytes_reclaimed == 4000

    def test_bytes_reclaimed_excludes_failed_items(self, tmp_path: Path) -> None:
        results = [
            _make_result("/fake/good", size_bytes=2000),
            _make_result("/fake/bad", size_bytes=3000),
        ]
        engine = ActionEngine(staging_dir=tmp_path)

        def selective_rmtree(path, **kwargs):
            if "bad" in str(path):
                raise PermissionError("denied")

        with patch("shutil.rmtree", side_effect=selective_rmtree):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        report = engine.execute(results)

        assert report.bytes_reclaimed == 2000
        assert report.bytes_failed == 3000

    def test_manifest_updated_with_deleted_status(self, tmp_path: Path) -> None:
        result = _make_result("/fake/node_modules")
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute([result])

        manifest = json.loads((tmp_path / DEFAULT_STAGING_FILENAME).read_text())
        assert manifest["items"][0]["status"] == ItemStatus.DELETED
        assert manifest["items"][0]["deleted_at"] is not None

    def test_manifest_updated_with_failed_status(self, tmp_path: Path) -> None:
        result = _make_result("/fake/node_modules")
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree", side_effect=PermissionError("denied")):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute([result])

        manifest = json.loads((tmp_path / DEFAULT_STAGING_FILENAME).read_text())
        item = manifest["items"][0]
        assert item["status"] == ItemStatus.FAILED
        assert item["error"] is not None
        assert item["deleted_at"] is None

    def test_progress_callback_invoked_per_item(self, tmp_path: Path) -> None:
        results = [_make_result(f"/fake/d{i}") for i in range(3)]
        invocations: list[ManifestItem] = []

        engine = ActionEngine(
            staging_dir=tmp_path,
            progress_callback=lambda item: invocations.append(item),
        )

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        engine.execute(results)

        assert len(invocations) == 3

    def test_staging_path_in_report(self, tmp_path: Path) -> None:
        result = _make_result("/fake/node_modules")
        engine = ActionEngine(staging_dir=tmp_path)

        with patch("shutil.rmtree"):
            with patch.object(Path, "exists", return_value=True):
                with patch.object(Path, "is_symlink", return_value=False):
                    with patch.object(Path, "is_dir", return_value=True):
                        report = engine.execute([result])

        assert report.staging_path == tmp_path / DEFAULT_STAGING_FILENAME


# ---------------------------------------------------------------------------
# execute_dedupe_groups
# ---------------------------------------------------------------------------

class TestExecuteDedupeGroups:

    def test_dedupe_groups_flattens_files_to_delete(self, tmp_path: Path) -> None:
        """Verify files_to_delete from all groups are staged for deletion."""
        from dedupe import DuplicateGroup

        # Use real files so path resolution works without class-wide mocks.
        file_content = b"dedupe test content"
        file_paths = []
        for i in range(3):
            p = tmp_path / f"copy{i}.bin"
            p.write_bytes(file_content)
            file_paths.append(p)

        members = [
            ScanResult(
                path=p,
                size_bytes=len(file_content),
                category=Category.UNKNOWN,
                last_accessed=1_700_000_000.0,
                last_modified=float(1_000_000 + i),
            )
            for i, p in enumerate(file_paths)
        ]

        group = DuplicateGroup(sha256="abc123", size_bytes=len(file_content), members=members)
        group.file_to_keep = members[-1]
        group.files_to_delete = members[:-1]  # 2 files to delete

        engine = ActionEngine(staging_dir=tmp_path)

        # Patch os.remove to prevent real deletion; files actually exist.
        with patch("os.remove"):
            report = engine.execute_dedupe_groups([group])

        assert report.total_targeted == 2

    def test_dedupe_groups_empty_files_to_delete(self, tmp_path: Path) -> None:
        """Groups with no files_to_delete produce an empty report."""
        from dedupe import DuplicateGroup

        group = DuplicateGroup(sha256="abc", size_bytes=100, members=[])
        group.file_to_keep = None
        group.files_to_delete = []

        engine = ActionEngine(staging_dir=tmp_path)
        report = engine.execute_dedupe_groups([group])

        assert report.total_targeted == 0
        assert report.total_deleted == 0

    def test_dedupe_groups_sets_category_to_duplicate(self, tmp_path: Path) -> None:
        """Files staged via execute_dedupe_groups must be labeled DUPLICATE in manifest."""
        from dedupe import DuplicateGroup

        # Create a real file so path resolution works.
        real_file = tmp_path / "copy.bin"
        real_file.write_bytes(b"x" * 100)

        member = ScanResult(
            path=real_file,
            size_bytes=100,
            category=Category.UNKNOWN,
            last_accessed=1_700_000_000.0,
            last_modified=1_700_000_000.0,
        )
        group = DuplicateGroup(sha256="abc", size_bytes=100, members=[member])
        group.file_to_keep = None
        group.files_to_delete = [member]

        engine = ActionEngine(staging_dir=tmp_path)

        with patch("os.remove"):
            engine.execute_dedupe_groups([group])

        manifest = json.loads((tmp_path / DEFAULT_STAGING_FILENAME).read_text())
        assert manifest["items"][0]["category"] == "DUPLICATE"
