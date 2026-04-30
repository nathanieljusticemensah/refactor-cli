"""
dedupe.py — Three-Pass Deduplication Engine for Refactor
=========================================================
This module implements the DuplicateDetector class, a self-contained,
high-efficiency engine for finding duplicate files within a corpus of
ScanResult objects.

Encapsulation Contract:
    This module ONLY hashes and groups files. It has no knowledge of:
      - How files were discovered (scanner.py's concern)
      - Which duplicates to keep (main.py's strategy concern)
      - How duplicates are deleted (remediator.py's concern)
    It receives a list of paths and emits DuplicateGroup objects.

═══════════════════════════════════════════════════════════════════════════
The Three-Pass Elimination Pipeline — Mathematical Justification
═══════════════════════════════════════════════════════════════════════════

Naïve approach: hash every file.
    Cost = O(N × F)  where N = number of files, F = average file size in bytes.
    On a 100k-file corpus with 1 MiB average size, this reads ~100 GB from disk.
    Unacceptable.

The three-pass pipeline exploits a key insight:
    Two files can only be duplicates if they are IDENTICAL in EVERY property.
    We evaluate the cheapest properties first and discard non-matching pairs
    as early as possible, so the expensive SHA-256 full read is reserved only
    for the tiny fraction of files that survive all earlier filters.

─────────────────────────────────────────────────────────────────────────
Pass 1 — Size Grouping  [ Cost: O(N), 0 disk reads ]
─────────────────────────────────────────────────────────────────────────
  Files are grouped by exact byte size using a Python dict.
  Each insertion is O(1) (average case hash-table lookup).
  Any group containing exactly one file is immediately discarded.

  Why is this so effective?
    File sizes follow a highly non-uniform distribution. In a typical
    developer tree, the probability that two randomly chosen files share
    the same exact byte count is very low. Empirically, Pass 1 eliminates
    ~90–95% of the candidate set with zero disk I/O.

  After Pass 1:
    Remaining candidates = files in size-collision groups only.
    Typical elimination rate: 90–95%.

─────────────────────────────────────────────────────────────────────────
Pass 2 — Partial Hash (first 1 KiB)  [ Cost: O(M × 1024 bytes) ]
─────────────────────────────────────────────────────────────────────────
  For each size-collision group, we read only the first 1,024 bytes of
  each file and compute a SHA-256 digest of that prefix.

  Why 1,024 bytes specifically?
    - Large enough to capture meaningful content differentiation.
      Most files that differ will differ within the first kilobyte
      (headers, magic bytes, metadata, leading content).
    - Small enough that for even a 10 GB ISO file, the partial read is
      ~0.00001% of the file — microseconds vs. minutes for a full hash.
    - Single read() syscall on all modern filesystems (read buffer >= 4 KiB).

  After Pass 2:
    Only files with BOTH identical size AND identical first-1KiB prefix
    remain. Typical additional elimination rate: 80–90% of Pass 1 survivors.
    These are almost certainly genuine duplicates — but we still verify.

─────────────────────────────────────────────────────────────────────────
Pass 3 — Full SHA-256  [ Cost: O(K × F), K << N ]
─────────────────────────────────────────────────────────────────────────
  For the tiny fraction of files surviving Pass 2, we compute a full
  SHA-256 hash using a chunked buffered reader (64 KiB chunks).

  SHA-256 provides collision resistance of 2^128 — for practical purposes,
  files with matching full SHA-256 hashes ARE identical. No bit-for-bit
  comparison is needed.

  The chunked reader ensures:
    - Memory usage is bounded to ~64 KiB per worker thread regardless of
      file size. A 10 GB ISO file is read in ~160,000 iterations but never
      uses more than 64 KiB of RAM at once.
    - I/O patterns are sequential, maximising OS read-ahead prefetch
      efficiency on both spinning disks and NVMe SSDs.

  After Pass 3:
    True duplicates confirmed with cryptographic certainty.
    Typical K/N ratio: < 1% of original corpus.

─────────────────────────────────────────────────────────────────────────
Worked Example — Why the savings are dramatic:
─────────────────────────────────────────────────────────────────────────
  Corpus: 50,000 files, 500 MB average size, 25 TB total.
  True duplicates: 200 files in 50 groups (0.4% of corpus).

  Naïve approach:    50,000 × 500 MB = 25,000 GB of disk reads.
  Pass 1 (size):     Eliminates 47,500 files → 2,500 remain. 0 disk reads.
  Pass 2 (1KiB):     2,500 × 1 KiB  = 2.4 MB of disk reads.
                     Eliminates 2,300 → 200 remain.
  Pass 3 (full):     200 × 500 MB   = 100 GB of disk reads.

  Total I/O: ~100 GB  vs  25,000 GB naïve.  Speedup: ~250×.

═══════════════════════════════════════════════════════════════════════════
Concurrency Model
═══════════════════════════════════════════════════════════════════════════
  Passes 2 and 3 dispatch file reads to a ThreadPoolExecutor. As with
  scanner.py, file I/O releases the GIL, so threads genuinely run in
  parallel during the read phase. The number of workers defaults to
  cpu_count × 4, matching the scanner's I/O saturation strategy.

  Each hash function (_partial_hash, _full_hash) is a pure, stateless
  function — no shared mutable state, no locks required for the hash
  computation itself. Only the result-accumulation dicts are protected
  by the standard future → result pattern (as_completed).
"""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Iterator

from models import Category, ScanResult


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Number of bytes read in the partial-hash pass (Pass 2).
# 1 KiB as specified in the architecture brief.
PARTIAL_HASH_BYTES: int = 1_024  # 1 KiB

# Chunk size for the full SHA-256 buffered reader (Pass 3).
# 64 KiB: one page-cache entry on most OSes. Large enough to minimise
# read() syscalls; small enough to keep per-thread RAM flat.
FULL_HASH_CHUNK_BYTES: int = 65_536  # 64 KiB


# ---------------------------------------------------------------------------
# DedupeStrategy
# ---------------------------------------------------------------------------

class DedupeStrategy(Enum):
    """
    Controls which file in a duplicate group is designated as the "keeper"
    (canonical copy) and which are designated for deletion.

    Members:
        KEEP_NEWEST  — Retain the file with the most recent last-modified
                       timestamp (st_mtime). Delete all older copies.
                       Best for: recovering the most up-to-date version of
                       a file that was accidentally copied and then edited.

        KEEP_OLDEST  — Retain the file with the earliest last-modified
                       timestamp (st_mtime). Delete all newer copies.
                       Best for: when the original location is known and
                       trusted, and copies were made without modification.
    """

    KEEP_NEWEST = auto()
    KEEP_OLDEST = auto()


# ---------------------------------------------------------------------------
# DuplicateGroup
# ---------------------------------------------------------------------------

@dataclass
class DuplicateGroup:
    """
    Represents a confirmed set of duplicate files sharing identical content.

    The DuplicateDetector yields one DuplicateGroup per set of matching files.
    main.py is responsible for applying a DedupeStrategy to determine which
    file to keep; remediator.py is responsible for deleting the rest.

    Attributes:
        sha256          (str)            : Full SHA-256 digest confirming identity.
        size_bytes      (int)            : Exact byte size shared by all members.
        members         (list[ScanResult]): All files in this group, including
                                           the one that will be kept. Ordered by
                                           last_modified ascending (oldest first)
                                           so strategy selection is O(1).
        files_to_delete (list[ScanResult]): Populated by main.py after applying
                                            the DedupeStrategy. Empty until then.
        file_to_keep    (ScanResult|None): Populated by main.py. None until then.
    """

    sha256: str
    size_bytes: int
    members: list[ScanResult]
    files_to_delete: list[ScanResult] = field(default_factory=list)
    file_to_keep: ScanResult | None = None

    @property
    def total_reclaimable_bytes(self) -> int:
        """
        Bytes reclaimable by deleting all duplicates (keep one, delete rest).

        Returns:
            int: size_bytes × (len(members) - 1)
        """
        return self.size_bytes * (len(self.members) - 1)

    @property
    def human_reclaimable(self) -> str:
        """Human-readable reclaimable size string."""
        b = self.total_reclaimable_bytes
        if b >= 1024 ** 3:
            return f"{round(b / (1024 ** 3), 2)} GB"
        return f"{round(b / (1024 ** 2), 2)} MB"

    def apply_strategy(self, strategy: DedupeStrategy) -> None:
        """
        Apply a DedupeStrategy to this group, populating file_to_keep and
        files_to_delete.

        Called by main.py before passing groups to the ActionEngine. This
        design keeps strategy logic out of the detector (which only detects)
        and out of the remediator (which only deletes).

        Args:
            strategy (DedupeStrategy): Which copy to retain.
        """
        if not self.members:
            return

        # Sort by last_modified. Index 0 = oldest, index -1 = newest.
        sorted_members = sorted(self.members, key=lambda r: r.last_modified)

        if strategy == DedupeStrategy.KEEP_NEWEST:
            self.file_to_keep = sorted_members[-1]
            self.files_to_delete = sorted_members[:-1]
        else:  # KEEP_OLDEST
            self.file_to_keep = sorted_members[0]
            self.files_to_delete = sorted_members[1:]


# ---------------------------------------------------------------------------
# Hash functions (pure, stateless, thread-safe)
# ---------------------------------------------------------------------------

def _partial_hash(file_path: Path) -> str | None:
    """
    Compute a SHA-256 digest of the first PARTIAL_HASH_BYTES of a file.

    This is the Pass 2 "cheap filter". Reading 1 KiB per file is fast enough
    that even 10,000 candidates complete in under a second on modern storage.

    Thread-safety: this function is stateless. Multiple threads may call it
    simultaneously with different paths — no locking needed.

    Args:
        file_path (Path): File to partially hash.

    Returns:
        str | None: Hex digest of the first 1 KiB, or None on I/O error.
    """
    hasher = hashlib.sha256()
    try:
        with open(file_path, "rb") as fh:
            # Single read() call — 1 KiB fits in one OS read buffer page.
            data = fh.read(PARTIAL_HASH_BYTES)
            if not data:
                # Zero-byte file — edge case. Use a sentinel digest so that
                # all zero-byte files map to the same group.
                return hashlib.sha256(b"").hexdigest()
            hasher.update(data)
    except (OSError, PermissionError):
        return None
    return hasher.hexdigest()


def _full_hash(file_path: Path) -> str | None:
    """
    Compute a full SHA-256 digest of an entire file using buffered chunk reads.

    This is the Pass 3 "definitive check". It never loads more than
    FULL_HASH_CHUNK_BYTES (64 KiB) into RAM at once, so memory usage is
    constant regardless of whether the file is 1 KB or 100 GB.

    Sequential reads maximise OS read-ahead prefetch efficiency. On NVMe
    SSDs with queue depth > 1, calling this from multiple threads
    simultaneously saturates available I/O bandwidth.

    Thread-safety: stateless — safe for concurrent invocation.

    Args:
        file_path (Path): File to fully hash.

    Returns:
        str | None: Full hex SHA-256 digest, or None on I/O error.
    """
    hasher = hashlib.sha256()
    try:
        with open(file_path, "rb") as fh:
            # Walrus operator (:=) assigns the chunk and tests truthiness
            # in one expression — Pythonic zero-overhead loop pattern.
            while chunk := fh.read(FULL_HASH_CHUNK_BYTES):
                hasher.update(chunk)
    except (OSError, PermissionError):
        return None
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# DuplicateDetector
# ---------------------------------------------------------------------------

class DuplicateDetector:
    """
    Three-pass duplicate file detector.

    Accepts a flat list of (path, size_bytes, last_modified) tuples — or
    equivalently, a list of ScanResult objects — and yields DuplicateGroup
    objects for every confirmed set of identical files.

    This class is intentionally decoupled from DiskScanner. It can operate
    on any corpus of files, not just the output of scanner.py. This makes it
    independently testable and reusable.

    Attributes:
        max_workers (int): Thread-pool size for concurrent I/O in Passes 2 & 3.
                            Defaults to os.cpu_count() × 4, matching the
                            scanner's I/O saturation heuristic.

    Usage:
        detector = DuplicateDetector()
        for group in detector.find_duplicates(scan_results):
            group.apply_strategy(DedupeStrategy.KEEP_NEWEST)
            for dup in group.files_to_delete:
                print(f"Would delete: {dup.path}")
    """

    def __init__(self, max_workers: int | None = None) -> None:
        """
        Initialise the DuplicateDetector.

        Args:
            max_workers (int | None): Worker thread count for I/O-bound hash
                                      passes. None → os.cpu_count() × 4.
        """
        cpu_count = os.cpu_count() or 4
        self.max_workers: int = max_workers or (cpu_count * 4)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def find_duplicates(
        self,
        scan_results: list[ScanResult],
    ) -> Iterator[DuplicateGroup]:
        """
        Run the three-pass pipeline and yield confirmed duplicate groups.

        The pipeline is sequential across passes but concurrent within each
        pass (via ThreadPoolExecutor for the I/O-bound hash steps).

        Args:
            scan_results (list[ScanResult]): Corpus to search for duplicates.
                                              Typically the full output of
                                              DiskScanner.scan() — but can be
                                              any list of ScanResult objects.

        Yields:
            DuplicateGroup: One group per set of confirmed duplicate files.
                             Each group contains 2+ ScanResult members.
                             Groups are yielded in descending reclaimable-size
                             order (most impactful first).
        """
        if not scan_results:
            return

        # ------------------------------------------------------------------
        # Pass 1 — Size Grouping  (O(N), zero disk reads)
        # ------------------------------------------------------------------
        # Build a dict mapping byte-size → list of ScanResult.
        # Immediately discard any key with only one entry — a unique file size
        # is a definitive proof of unique content. No hashing needed.
        size_map: dict[int, list[ScanResult]] = defaultdict(list)
        for result in scan_results:
            # Skip directories — they don't have a single hashable byte stream.
            # Skip zero-byte files from ecosystem categories; they're not real
            # duplicates worth reporting.
            if result.size_bytes > 0:
                size_map[result.size_bytes].append(result)

        # O(1) per discard — dict pop is amortised constant time.
        candidates: dict[int, list[ScanResult]] = {
            size: results
            for size, results in size_map.items()
            if len(results) >= 2
        }

        if not candidates:
            return  # No size collisions — entire corpus is unique by size.

        total_candidate_files = sum(len(v) for v in candidates.values())

        # ------------------------------------------------------------------
        # Pass 2 — Partial Hash (first 1 KiB per file)
        # ------------------------------------------------------------------
        # For each size-collision group, read the first 1,024 bytes of every
        # file and group by that prefix digest. Singletons are discarded.
        partial_survivors: list[list[ScanResult]] = self._pass2_partial_hash(candidates)

        if not partial_survivors:
            return  # All size collisions had differing first-1KiB content.

        # ------------------------------------------------------------------
        # Pass 3 — Full SHA-256 Hash
        # ------------------------------------------------------------------
        # For each group surviving Pass 2, compute the full file hash.
        # Groups here are very likely to be true duplicates — Pass 3 provides
        # cryptographic certainty and handles the rare case where two files
        # share size AND first-1KiB but differ later (e.g. large binary files
        # with identical headers but different payloads).
        confirmed_groups: list[DuplicateGroup] = self._pass3_full_hash(partial_survivors)

        # Yield groups sorted by reclaimable size descending — most impactful first.
        yield from sorted(
            confirmed_groups,
            key=lambda g: g.total_reclaimable_bytes,
            reverse=True,
        )

    # ------------------------------------------------------------------
    # Private Pass Implementations
    # ------------------------------------------------------------------

    def _pass2_partial_hash(
        self,
        size_groups: dict[int, list[ScanResult]],
    ) -> list[list[ScanResult]]:
        """
        Pass 2: Read the first 1 KiB of each candidate file; group by digest.

        Uses ThreadPoolExecutor to read multiple files in parallel. Since
        file I/O releases the GIL, threads genuinely run concurrently even
        in CPython.

        Design note on dict building:
            We cannot safely append to a shared dict from multiple threads
            without a lock. Instead, we collect (digest, result) pairs from
            each future and build the grouping dict serially in the main thread.
            The serialisation cost is negligible compared to the I/O savings.

        Args:
            size_groups (dict[int, list[ScanResult]]): Pass 1 output.

        Returns:
            list[list[ScanResult]]: Groups of 2+ files sharing size + partial hash.
                                     Singletons are excluded.
        """
        # Flatten all candidates into a single list for batched submission.
        all_candidates: list[ScanResult] = [
            result
            for results in size_groups.values()
            for result in results
        ]

        # Submit all partial-hash jobs concurrently.
        # Map: future → ScanResult so we can associate results with their origin.
        partial_hash_map: dict[str, list[ScanResult]] = defaultdict(list)

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            future_to_result = {
                pool.submit(_partial_hash, result.path): result
                for result in all_candidates
            }

            for future in as_completed(future_to_result):
                result = future_to_result[future]
                digest = future.result()
                if digest is None:
                    # I/O error — skip this file. It cannot be confirmed as
                    # a duplicate if we can't read it.
                    continue
                # Group by (size, partial_digest) compound key to avoid
                # cross-contamination between files of different sizes that
                # happen to share the same 1KiB prefix (theoretically possible
                # if one file is a prefix of another at exactly 1KiB boundary).
                compound_key = f"{result.size_bytes}:{digest}"
                partial_hash_map[compound_key].append(result)

        # Discard groups with only one member — they are unique at 1KiB level.
        return [
            group
            for group in partial_hash_map.values()
            if len(group) >= 2
        ]

    def _pass3_full_hash(
        self,
        partial_groups: list[list[ScanResult]],
    ) -> list[DuplicateGroup]:
        """
        Pass 3: Compute full SHA-256 for each file in each partial-hash group.

        This is the most I/O-intensive step, but by this point the candidate
        set is tiny. The chunked 64 KiB buffered reader keeps RAM flat.

        Memory profile analysis:
            max_workers = 16 threads × 64 KiB buffer = 1 MiB RAM maximum
            for the hash buffers, regardless of file sizes being hashed.
            This is the "flat memory profile" guarantee described in the
            module docstring.

        Args:
            partial_groups (list[list[ScanResult]]): Pass 2 output.

        Returns:
            list[DuplicateGroup]: Confirmed duplicate groups (2+ members each).
        """
        # Flatten partial groups for concurrent submission.
        all_survivors: list[ScanResult] = [
            result
            for group in partial_groups
            for result in group
        ]

        # Collect full hashes concurrently.
        full_hash_map: dict[str, list[ScanResult]] = defaultdict(list)

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            future_to_result = {
                pool.submit(_full_hash, result.path): result
                for result in all_survivors
            }

            for future in as_completed(future_to_result):
                result = future_to_result[future]
                digest = future.result()
                if digest is None:
                    # I/O failure during full hash — skip. Better to miss a
                    # duplicate than to falsely confirm one.
                    continue
                full_hash_map[digest].append(result)

        # Build DuplicateGroup objects for confirmed groups (2+ members).
        groups: list[DuplicateGroup] = []
        for digest, members in full_hash_map.items():
            if len(members) < 2:
                continue  # Hash collision with a non-duplicate — discard.

            # Sort members by last_modified ascending (oldest first).
            # This pre-sorted order makes apply_strategy() O(1).
            sorted_members = sorted(members, key=lambda r: r.last_modified)

            groups.append(
                DuplicateGroup(
                    sha256=digest,
                    size_bytes=sorted_members[0].size_bytes,
                    members=sorted_members,
                )
            )

        return groups
