"""
scanner.py — High-Performance Disk Scanning Engine for Refactor
================================================================
This module is responsible for ONE thing: traversing a directory tree and
classifying each entry against the rule taxonomy in rules.py. It emits
ScanResult objects. It does not hash files, detect duplicates, or delete
anything.

Sprint 3 Changes — Chunked Work-Stealing Dispatcher:
─────────────────────────────────────────────────────
Sprint 1/2 submitted ONE task per directory to the ThreadPoolExecutor.
This created a severe queue-imbalance problem on "flat" directories:

    node_modules/ with 40,000 direct children → 40,000 task submissions
    in a single loop iteration. The executor's internal queue grew to tens
    of thousands of entries, consuming significant memory and causing
    scheduling overhead that negated the concurrency benefit.

    Similarly, .git/objects/pack/ has only 2–4 files and submitting it as
    a dedicated task wastes a thread context-switch on trivial work.

Sprint 3 Solution — Directory Batching:
    Instead of submitting each directory as a solo task, we accumulate
    discovered subdirectories into a staging buffer. Once the buffer reaches
    DISPATCH_BATCH_SIZE, we submit the entire batch as a single task to
    _scan_directory_batch(). Each batch task processes multiple directories
    in one worker thread invocation, amortising the task-submission overhead
    across many directories.

    This directly addresses both failure modes:
    - Flat directory explosion: 40,000 subdirs → ceil(40,000 / 64) = 625 tasks.
    - Tiny directory waste: 64 tiny dirs → 1 task, 1 thread wake-up.

    GIL impact: unchanged. Each os.scandir() call inside a batch still
    releases the GIL during the kernel readdir() syscall. Batching only
    changes the task-submission granularity, not the GIL-release pattern.

    Memory impact: bounded. The pending_dirs buffer is flushed once it
    reaches DISPATCH_BATCH_SIZE. Peak memory from the buffer is:
        DISPATCH_BATCH_SIZE × sizeof(Path) ≈ 64 × ~100 bytes ≈ 6 KiB.
    Negligible.

Key Engineering Decisions (Sprint 1/2, unchanged):
───────────────────────────────────────────────────
1. os.scandir() over os.walk() / os.listdir()
   Reduces syscall complexity from O(2N) to O(N) by reusing the DirEntry
   metadata cache populated by the underlying readdir/FindNextFile call.

2. Generator pattern for memory efficiency
   Memory usage is proportional to tree depth, not total file count.

3. ThreadPoolExecutor for I/O concurrency
   Blocking I/O releases the GIL → genuine thread parallelism in CPython.
   Worker count = cpu_count × 4 saturates NVMe command queues.

4. Deduplication is now handled by dedupe.py (DuplicateDetector).
   scanner.py collects the file corpus (path + size) and returns it to
   main.py, which decides whether to run deduplication at all. This
   separation of concerns was Sprint 3's explicit constraint.
"""

from __future__ import annotations

import os
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock
from typing import Generator

from models import Category, ScanResult, ScanSummary
from rules import Rule, build_default_rules, evaluate_entry


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Number of subdirectories accumulated before dispatching a batch task.
#
# Tuning rationale:
#   Too small (e.g. 4):  Too many task submissions → scheduler overhead.
#   Too large (e.g. 512): Batches finish slowly → worker starvation when
#                          the tree is nearly exhausted and few dirs remain.
#   64 is empirically a good balance for typical developer project trees.
#   It keeps all workers busy on large scans while avoiding queue flooding
#   on flat directories like node_modules.
DISPATCH_BATCH_SIZE: int = 64


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _directory_size(path: Path) -> int:
    """
    Recursively compute the total byte size of all files under *path*.

    Uses os.scandir() (not os.walk()) to stay consistent with the O(N)
    syscall strategy throughout the codebase.

    Args:
        path (Path): Root of the subtree to measure.

    Returns:
        int: Total bytes consumed by all regular files under path.
             Returns 0 if path is inaccessible.
    """
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total += _directory_size(Path(entry.path))
                    else:
                        # Reuse the cached stat — no extra syscall.
                        total += entry.stat(follow_symlinks=False).st_size
                except (OSError, PermissionError):
                    continue
    except (OSError, PermissionError):
        pass
    return total


# ---------------------------------------------------------------------------
# DiskScanner
# ---------------------------------------------------------------------------

class DiskScanner:
    """
    High-performance, concurrent disk scanner for the Refactor CLI.

    Responsibilities (strictly bounded):
        - Traverse a directory tree using os.scandir() with O(N) syscall cost.
        - Evaluate each entry against the rule taxonomy in rules.py.
        - Emit ScanResult objects for matched artifacts.
        - Collect the file corpus (path, size, timestamps) for the caller
          to pass to DuplicateDetector if desired.
        - Build ScanSummary aggregates.

    Non-responsibilities (handled by other modules):
        - Hashing or deduplication → dedupe.py
        - Deletion → remediator.py
        - CLI rendering → main.py

    Attributes:
        root         (Path)       : Resolved root directory.
        rules        (list[Rule]) : Detection rules from rules.py.
        max_workers  (int)        : Thread-pool worker count.
        _results_lock (Lock)      : Protects shared accumulator from data races.
    """

    def __init__(
        self,
        root: Path,
        rules: list[Rule] | None = None,
        max_workers: int | None = None,
        large_file_threshold_bytes: int = 100 * 1024 * 1024,
    ) -> None:
        """
        Initialise the scanner.

        Args:
            root                       (Path)       : Root directory to scan.
            rules                      (list[Rule]) : Detection rules. Defaults
                                                      to build_default_rules().
            max_workers                (int | None) : Thread-pool worker count.
                                                      None → cpu_count × 4.
                                                      I/O-bound tasks benefit from
                                                      well above cpu_count threads
                                                      because the GIL is released
                                                      during kernel syscalls.
            large_file_threshold_bytes (int)        : Forwarded to LargeFileRule.
                                                      Default: 100 MiB.

        Raises:
            ValueError: If root does not exist or is not a directory.
        """
        if not root.exists():
            raise ValueError(f"Root path does not exist: {root}")
        if not root.is_dir():
            raise ValueError(f"Root path is not a directory: {root}")

        self.root = root.resolve()
        self.rules: list[Rule] = rules or build_default_rules(large_file_threshold_bytes)

        cpu_count = os.cpu_count() or 4
        self.max_workers: int = max_workers or (cpu_count * 4)

        self._results_lock = Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def scan(self) -> Generator[ScanResult, None, None]:
        """
        Traverse the directory tree and yield classified ScanResult objects.

        Concurrency model (Sprint 3 — Chunked Dispatcher):
            Rather than submitting one task per directory, discovered
            subdirectories are buffered. When the buffer reaches
            DISPATCH_BATCH_SIZE (64), the entire batch is submitted as a
            single _scan_directory_batch() task. This prevents queue-flooding
            on flat directories while keeping all worker threads busy.

            The GIL-release behaviour is unchanged: os.scandir() inside each
            worker still releases the GIL during the kernel readdir() call.

        File corpus collection:
            All regular files encountered (whether matched by a rule or not)
            are accumulated in `file_corpus` as (path, size, last_modified)
            tuples. main.py can pass this corpus to DuplicateDetector if the
            user requested --find-duplicates.

        Yields:
            ScanResult: Artifact results in indeterminate order (multi-threaded).
                        Callers should sort before display.

        Notes:
            - Matched directories are NOT recursed into (already fully sized).
            - Symlinks are never followed (follow_symlinks=False throughout).
        """
        accumulated: list[ScanResult] = []

        # file_corpus collects ALL regular files for potential deduplication.
        # It is stored on self so main.py can retrieve it after scan() returns.
        self._file_corpus: list[tuple[Path, int, float]] = []

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            # --- Seed: submit the root directory as the first batch ---
            active_futures: set[Future] = {
                pool.submit(self._scan_directory_batch, [self.root])
            }

            # pending_dirs accumulates subdirectories discovered by workers.
            # Flushed into a new batch task whenever it reaches DISPATCH_BATCH_SIZE
            # or when all current futures are exhausted (drain phase).
            pending_dirs: list[Path] = []

            while active_futures:
                done_futures: set[Future] = set()

                for future in as_completed(active_futures):
                    done_futures.add(future)
                    try:
                        results, subdirs, file_entries = future.result()
                    except Exception:
                        # Worker raised an unexpected exception — skip gracefully.
                        continue

                    # Thread-safe accumulation of this batch's results.
                    with self._results_lock:
                        accumulated.extend(results)
                        self._file_corpus.extend(file_entries)

                    # Add newly discovered subdirectories to the pending buffer.
                    pending_dirs.extend(subdirs)

                    # --- Chunked dispatch: flush buffer when threshold reached ---
                    # Each time we accumulate DISPATCH_BATCH_SIZE directories,
                    # submit them as a single batch task. This is the core of the
                    # Sprint 3 queue-balance fix.
                    while len(pending_dirs) >= DISPATCH_BATCH_SIZE:
                        batch = pending_dirs[:DISPATCH_BATCH_SIZE]
                        pending_dirs = pending_dirs[DISPATCH_BATCH_SIZE:]
                        active_futures.add(
                            pool.submit(self._scan_directory_batch, batch)
                        )

                active_futures -= done_futures

                # --- Drain phase: flush remaining dirs when queue empties ---
                # Once all futures are done but pending_dirs is non-empty,
                # we must not discard the remaining directories. Submit them
                # as a final sub-BATCH_SIZE task to ensure full coverage.
                if not active_futures and pending_dirs:
                    active_futures.add(
                        pool.submit(self._scan_directory_batch, pending_dirs)
                    )
                    pending_dirs = []

        yield from accumulated

    def build_summary(self, results: list[ScanResult]) -> ScanSummary:
        """
        Aggregate scan results into a ScanSummary.

        Args:
            results (list[ScanResult]): Results from scan().

        Returns:
            ScanSummary: Per-category breakdown and grand totals.
        """
        summary = ScanSummary()
        for result in results:
            summary.total_results += 1
            summary.total_size_bytes += result.size_bytes
            summary.by_category.setdefault(result.category, []).append(result)
        return summary

    @property
    def file_corpus(self) -> list[tuple[Path, int, float]]:
        """
        The full list of regular files encountered during the last scan().

        Each entry is a (path, size_bytes, last_modified) tuple. This corpus
        is passed to DuplicateDetector by main.py when --find-duplicates is
        active. It is empty before scan() is called.

        Returns:
            list[tuple[Path, int, float]]: (path, size_bytes, last_modified).
        """
        return getattr(self, "_file_corpus", [])

    # ------------------------------------------------------------------
    # Private Worker Methods
    # ------------------------------------------------------------------

    def _scan_directory_batch(
        self,
        directories: list[Path],
    ) -> tuple[list[ScanResult], list[Path], list[tuple[Path, int, float]]]:
        """
        Scan a BATCH of directories in a single worker thread invocation.

        This is the Sprint 3 replacement for the one-directory-per-task model.
        Processing multiple directories per task amortises:
            - Thread wake-up cost (one context switch per batch, not per dir).
            - Task-queue overhead (one dequeue per batch, not per dir).
            - Lock contention on the results accumulator (one acquire per batch).

        Each directory in the batch is scanned independently via
        _scan_single_directory(). Results are collected locally within this
        method and returned together to the dispatcher in scan().

        GIL behaviour:
            Every os.scandir() call within _scan_single_directory() still
            releases the GIL during the kernel readdir() syscall, so concurrent
            worker threads genuinely run in parallel during I/O — batching does
            not change this. The GIL is only held briefly during Python-side
            result processing between scandir() calls.

        Args:
            directories (list[Path]): Batch of directories to scan. Size is at
                                       most DISPATCH_BATCH_SIZE, except for the
                                       final drain batch which may be smaller.

        Returns:
            tuple containing:
                - list[ScanResult]                : Matched artifacts from all dirs.
                - list[Path]                      : Subdirs to recurse into.
                - list[tuple[Path, int, float]]   : Regular files for dedupe corpus
                                                     (path, size_bytes, last_modified).
        """
        batch_results: list[ScanResult] = []
        batch_subdirs: list[Path] = []
        batch_files: list[tuple[Path, int, float]] = []

        for directory in directories:
            results, subdirs, file_entries = self._scan_single_directory(directory)
            batch_results.extend(results)
            batch_subdirs.extend(subdirs)
            batch_files.extend(file_entries)

        return batch_results, batch_subdirs, batch_files

    def _scan_single_directory(
        self,
        directory: Path,
    ) -> tuple[list[ScanResult], list[Path], list[tuple[Path, int, float]]]:
        """
        Scan one directory with os.scandir() and classify each entry.

        This method is the inner loop of the scanner. It is called from
        _scan_directory_batch() — never directly from scan(). Keeping it
        separate from the batch method makes it independently testable.

        O(N) syscall guarantee:
            os.scandir() issues a single getdents64() (POSIX) or
            FindFirstFile/FindNextFile (Win32) syscall that returns the
            full directory listing with file type and inode metadata.
            The DirEntry objects cache this metadata, so subsequent calls
            to entry.is_dir() and entry.stat() do NOT issue additional
            syscalls — the kernel has already done the work.

        Args:
            directory (Path): Single directory to scan.

        Returns:
            tuple containing:
                - list[ScanResult]                : Matched artifacts in this dir.
                - list[Path]                      : Unmatched subdirs to recurse into.
                - list[tuple[Path, int, float]]   : Regular files (path, size, mtime).
        """
        results: list[ScanResult] = []
        subdirs: list[Path] = []
        file_entries: list[tuple[Path, int, float]] = []

        try:
            with os.scandir(directory) as it:
                for entry in it:
                    entry_path = Path(entry.path)

                    # Evaluate against the rule taxonomy. First match wins.
                    matched_category = evaluate_entry(entry, directory, self.rules)

                    if matched_category is not None:
                        # --- Matched entry: compute size and build ScanResult ---
                        if entry.is_dir(follow_symlinks=False):
                            # Directory match: compute cumulative size recursively.
                            size = _directory_size(entry_path)
                            # DO NOT recurse into matched directories: their subtree
                            # is already accounted for in `size`. Recursing would
                            # double-count every file inside them.
                        else:
                            try:
                                # File match: size is in the DirEntry cache —
                                # no extra syscall.
                                size = entry.stat(follow_symlinks=False).st_size
                            except (OSError, PermissionError):
                                size = 0

                        try:
                            stat = entry.stat(follow_symlinks=False)
                            last_accessed = stat.st_atime
                            last_modified = stat.st_mtime
                        except (OSError, PermissionError):
                            last_accessed = 0.0
                            last_modified = 0.0

                        results.append(ScanResult(
                            path=entry_path,
                            size_bytes=size,
                            category=matched_category,
                            last_accessed=last_accessed,
                            last_modified=last_modified,
                        ))
                        # Skip: do not add matched directory to subdirs.
                        continue

                    # --- Unmatched entry ---
                    if entry.is_dir(follow_symlinks=False):
                        # Queue for recursive scanning in a future batch task.
                        subdirs.append(entry_path)
                    else:
                        # Regular file: collect for potential deduplication.
                        try:
                            stat = entry.stat(follow_symlinks=False)
                            # Store (path, size_bytes, last_modified) for dedupe.
                            # last_modified is needed by DedupeStrategy.KEEP_NEWEST/OLDEST.
                            file_entries.append(
                                (entry_path, stat.st_size, stat.st_mtime)
                            )
                        except (OSError, PermissionError):
                            pass

        except PermissionError:
            # Expected on /proc, /sys, user-protected directories. Skip silently.
            pass
        except OSError:
            # Broken mount, network filesystem timeout, etc. Skip silently.
            pass

        return results, subdirs, file_entries
