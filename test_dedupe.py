"""
tests/test_dedupe.py — Integration Tests for the 3-Pass Deduplication Pipeline
===============================================================================
Uses pytest's tmp_path fixture to create real (but tiny) temp files so the
hash functions operate on actual bytes. Tests verify that the three-pass
pipeline correctly identifies duplicate groups, respects the compound key
guard, and applies strategy logic accurately.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from dedupe import (
    PARTIAL_HASH_BYTES,
    DedupeStrategy,
    DuplicateDetector,
    DuplicateGroup,
    _full_hash,
    _partial_hash,
)
from models import Category, ScanResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_result(path: Path, size_bytes: int | None = None, mtime: float = 1_700_000_000.0) -> ScanResult:
    """Build a ScanResult for a real file path (must already exist on disk)."""
    actual_size = size_bytes if size_bytes is not None else path.stat().st_size
    return ScanResult(
        path=path,
        size_bytes=actual_size,
        category=Category.UNKNOWN,
        last_accessed=mtime,
        last_modified=mtime,
    )


def _write_file(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


# ---------------------------------------------------------------------------
# _partial_hash / _full_hash unit tests
# ---------------------------------------------------------------------------

class TestHashFunctions:
    def test_partial_hash_returns_hex_string(self, tmp_path: Path) -> None:
        f = _write_file(tmp_path / "a.bin", b"hello world")
        digest = _partial_hash(f)
        assert digest is not None
        assert len(digest) == 64  # SHA-256 hex

    def test_partial_hash_zero_byte_file(self, tmp_path: Path) -> None:
        f = _write_file(tmp_path / "empty.bin", b"")
        digest = _partial_hash(f)
        assert digest is not None  # Returns sentinel digest for zero-byte files

    def test_partial_hash_nonexistent_returns_none(self, tmp_path: Path) -> None:
        result = _partial_hash(tmp_path / "ghost.bin")
        assert result is None

    def test_full_hash_deterministic(self, tmp_path: Path) -> None:
        content = b"The quick brown fox jumps over the lazy dog" * 100
        f = _write_file(tmp_path / "fox.bin", content)
        assert _full_hash(f) == _full_hash(f)

    def test_full_hash_differs_for_different_content(self, tmp_path: Path) -> None:
        f1 = _write_file(tmp_path / "a.bin", b"AAA")
        f2 = _write_file(tmp_path / "b.bin", b"BBB")
        assert _full_hash(f1) != _full_hash(f2)

    def test_full_hash_nonexistent_returns_none(self, tmp_path: Path) -> None:
        result = _full_hash(tmp_path / "ghost.bin")
        assert result is None

    def test_identical_content_same_full_hash(self, tmp_path: Path) -> None:
        content = b"duplicate content" * 50
        f1 = _write_file(tmp_path / "copy1.bin", content)
        f2 = _write_file(tmp_path / "copy2.bin", content)
        assert _full_hash(f1) == _full_hash(f2)


# ---------------------------------------------------------------------------
# DuplicateDetector — core pipeline tests
# ---------------------------------------------------------------------------

class TestDuplicateDetector:

    def test_empty_corpus_yields_nothing(self) -> None:
        detector = DuplicateDetector()
        groups = list(detector.find_duplicates([]))
        assert groups == []

    def test_all_unique_files_yields_nothing(self, tmp_path: Path) -> None:
        files = [
            _write_file(tmp_path / f"f{i}.bin", f"unique content {i}".encode())
            for i in range(5)
        ]
        results = [_make_result(f) for f in files]
        groups = list(DuplicateDetector().find_duplicates(results))
        assert groups == []

    def test_detects_simple_duplicate_pair(self, tmp_path: Path) -> None:
        content = b"I am a duplicate file"
        f1 = _write_file(tmp_path / "orig.txt", content)
        f2 = _write_file(tmp_path / "copy.txt", content)
        f3 = _write_file(tmp_path / "different.txt", b"something else entirely")

        results = [_make_result(f) for f in [f1, f2, f3]]
        groups = list(DuplicateDetector().find_duplicates(results))

        assert len(groups) == 1
        group = groups[0]
        assert len(group.members) == 2
        assert {m.path for m in group.members} == {f1, f2}

    def test_detects_triplicate(self, tmp_path: Path) -> None:
        content = b"triplicate" * 20
        files = [_write_file(tmp_path / f"copy{i}.bin", content) for i in range(3)]
        results = [_make_result(f) for f in files]

        groups = list(DuplicateDetector().find_duplicates(results))
        assert len(groups) == 1
        assert len(groups[0].members) == 3

    def test_multiple_independent_duplicate_groups(self, tmp_path: Path) -> None:
        content_a = b"Group A content" * 10
        content_b = b"Group B content" * 10
        assert len(content_a) == len(content_b)  # same size → tests compound key

        a1 = _write_file(tmp_path / "a1.bin", content_a)
        a2 = _write_file(tmp_path / "a2.bin", content_a)
        b1 = _write_file(tmp_path / "b1.bin", content_b)
        b2 = _write_file(tmp_path / "b2.bin", content_b)

        results = [_make_result(f) for f in [a1, a2, b1, b2]]
        groups = list(DuplicateDetector().find_duplicates(results))

        assert len(groups) == 2
        group_hashes = {g.sha256 for g in groups}
        assert len(group_hashes) == 2  # Distinct SHA-256 digests

    def test_pass1_eliminates_unique_sizes(self, tmp_path: Path) -> None:
        """Files with different sizes must not appear in any group."""
        files = [
            _write_file(tmp_path / f"f{i}.bin", b"X" * (100 + i))
            for i in range(5)
        ]
        results = [_make_result(f) for f in files]
        groups = list(DuplicateDetector().find_duplicates(results))
        assert groups == []

    def test_same_size_different_content_not_duplicates(self, tmp_path: Path) -> None:
        """Same size, different hash → not duplicates (Pass 2/3 rejection)."""
        f1 = _write_file(tmp_path / "f1.bin", b"AAAA")
        f2 = _write_file(tmp_path / "f2.bin", b"BBBB")
        results = [_make_result(f) for f in [f1, f2]]
        groups = list(DuplicateDetector().find_duplicates(results))
        assert groups == []

    def test_same_prefix_different_tail_not_duplicates(self, tmp_path: Path) -> None:
        """
        Critical: files sharing the first 1 KiB (Pass 2 would group them)
        but differing in the tail must be rejected by Pass 3.
        """
        shared_prefix = b"X" * PARTIAL_HASH_BYTES
        f1 = _write_file(tmp_path / "f1.bin", shared_prefix + b"AAA_tail")
        f2 = _write_file(tmp_path / "f2.bin", shared_prefix + b"BBB_tail")

        results = [_make_result(f) for f in [f1, f2]]
        groups = list(DuplicateDetector().find_duplicates(results))
        assert groups == []  # Pass 3 must reject them

    def test_zero_byte_files_not_reported(self, tmp_path: Path) -> None:
        """Zero-byte files are excluded from deduplication (size > 0 guard)."""
        f1 = _write_file(tmp_path / "empty1.txt", b"")
        f2 = _write_file(tmp_path / "empty2.txt", b"")
        results = [_make_result(f) for f in [f1, f2]]
        groups = list(DuplicateDetector().find_duplicates(results))
        assert groups == []

    def test_groups_sorted_by_reclaimable_bytes_descending(self, tmp_path: Path) -> None:
        """Highest-impact groups must appear first."""
        small = b"S" * 10
        large = b"L" * 10_000

        s1 = _write_file(tmp_path / "s1.bin", small)
        s2 = _write_file(tmp_path / "s2.bin", small)
        l1 = _write_file(tmp_path / "l1.bin", large)
        l2 = _write_file(tmp_path / "l2.bin", large)

        results = [_make_result(f) for f in [s1, s2, l1, l2]]
        groups = list(DuplicateDetector().find_duplicates(results))

        assert len(groups) == 2
        assert groups[0].total_reclaimable_bytes >= groups[1].total_reclaimable_bytes

    def test_duplicate_group_sha256_is_correct(self, tmp_path: Path) -> None:
        """The sha256 on DuplicateGroup must match the actual file hash."""
        import hashlib
        content = b"verifiable content"
        f1 = _write_file(tmp_path / "v1.bin", content)
        f2 = _write_file(tmp_path / "v2.bin", content)

        expected_hash = hashlib.sha256(content).hexdigest()

        results = [_make_result(f) for f in [f1, f2]]
        groups = list(DuplicateDetector().find_duplicates(results))

        assert len(groups) == 1
        assert groups[0].sha256 == expected_hash

    def test_members_sorted_oldest_first(self, tmp_path: Path) -> None:
        """Members must be sorted by last_modified ascending (oldest first)."""
        content = b"temporal ordering test"
        f1 = _write_file(tmp_path / "new.bin", content)
        f2 = _write_file(tmp_path / "old.bin", content)

        old_mtime = 1_000_000_000.0
        new_mtime = 1_700_000_000.0

        r1 = _make_result(f1, mtime=new_mtime)
        r2 = _make_result(f2, mtime=old_mtime)

        groups = list(DuplicateDetector().find_duplicates([r1, r2]))
        assert len(groups) == 1
        assert groups[0].members[0].last_modified == old_mtime
        assert groups[0].members[-1].last_modified == new_mtime


# ---------------------------------------------------------------------------
# DuplicateGroup.apply_strategy
# ---------------------------------------------------------------------------

class TestApplyStrategy:

    def _make_group(self, tmp_path: Path, count: int = 3) -> DuplicateGroup:
        content = b"strategy test content"
        members = []
        for i in range(count):
            f = _write_file(tmp_path / f"copy{i}.bin", content)
            members.append(_make_result(f, mtime=float(1_000_000 + i * 1000)))

        results = list(DuplicateDetector().find_duplicates(members))
        assert len(results) == 1
        return results[0]

    def test_keep_newest_selects_latest_mtime(self, tmp_path: Path) -> None:
        group = self._make_group(tmp_path, count=3)
        group.apply_strategy(DedupeStrategy.KEEP_NEWEST)

        assert group.file_to_keep is not None
        assert group.file_to_keep.last_modified == max(m.last_modified for m in group.members)
        assert len(group.files_to_delete) == 2

    def test_keep_oldest_selects_earliest_mtime(self, tmp_path: Path) -> None:
        group = self._make_group(tmp_path, count=3)
        group.apply_strategy(DedupeStrategy.KEEP_OLDEST)

        assert group.file_to_keep is not None
        assert group.file_to_keep.last_modified == min(m.last_modified for m in group.members)
        assert len(group.files_to_delete) == 2

    def test_keeper_not_in_files_to_delete(self, tmp_path: Path) -> None:
        group = self._make_group(tmp_path, count=4)
        group.apply_strategy(DedupeStrategy.KEEP_NEWEST)

        keeper_path = group.file_to_keep.path
        delete_paths = {r.path for r in group.files_to_delete}
        assert keeper_path not in delete_paths

    def test_total_reclaimable_bytes(self, tmp_path: Path) -> None:
        content = b"reclaimable" * 100
        files = [_write_file(tmp_path / f"c{i}.bin", content) for i in range(3)]
        results = [_make_result(f, mtime=float(1_000_000 + i)) for i, f in enumerate(files)]

        groups = list(DuplicateDetector().find_duplicates(results))
        assert len(groups) == 1
        group = groups[0]

        expected = len(content) * 2  # keep 1, delete 2
        assert group.total_reclaimable_bytes == expected

    def test_human_reclaimable_mb(self, tmp_path: Path) -> None:
        content = b"X" * (2 * 1024 * 1024)  # 2 MiB
        f1 = _write_file(tmp_path / "c1.bin", content)
        f2 = _write_file(tmp_path / "c2.bin", content)

        results = [_make_result(f) for f in [f1, f2]]
        groups = list(DuplicateDetector().find_duplicates(results))
        group = groups[0]

        assert "MB" in group.human_reclaimable or "GB" in group.human_reclaimable

    def test_apply_strategy_idempotent_on_empty_members(self) -> None:
        """apply_strategy on an empty group must not raise."""
        group = DuplicateGroup(sha256="abc", size_bytes=0, members=[])
        group.apply_strategy(DedupeStrategy.KEEP_NEWEST)  # should not raise
        assert group.file_to_keep is None
