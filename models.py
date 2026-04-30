"""
models.py — Core Data Structures for the Refactor CLI
======================================================
This module defines the canonical data models used throughout the Refactor
codebase. Using Python dataclasses keeps the structures lightweight, readable,
and easily serialisable.

Design Philosophy:
    Every scan result is an immutable value object. Functions in scanner.py
    produce ScanResult instances; main.py consumes and displays them. No business
    logic lives here — this file is intentionally "dumb" so it can be read and
    extended without fear of side-effects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path


# ---------------------------------------------------------------------------
# Category Taxonomy
# ---------------------------------------------------------------------------

class Category(Enum):
    """
    Represents the classification bucket a discovered artifact falls into.

    Adding a new category requires only two steps:
        1. Add a member here.
        2. Add a matching Rule in rules.py.

    Members:
        NODE_MODULES   — JavaScript/Node.js dependency directory.
        RUST_TARGET    — Rust compiler output directory (target/).
        PYTHON_CACHE   — Python bytecode cache (__pycache__).
        PYTHON_VENV    — Python virtual environment (contains pyvenv.cfg).
        GO_CACHE       — Go build cache (~/.cache/go-build or GOPATH/pkg).
        GRADLE_CACHE   — Gradle build cache (.gradle/).
        MAVEN_CACHE    — Maven local repository (~/.m2/repository).
        XCODE_DERIVED  — Xcode DerivedData directory.
        LARGE_FILE     — Any single file exceeding the user-defined size threshold.
        DUPLICATE      — A file whose content is identical to at least one other file.
        UNKNOWN        — Catch-all; should never appear in production output.
    """

    NODE_MODULES = auto()
    RUST_TARGET = auto()
    PYTHON_CACHE = auto()
    PYTHON_VENV = auto()
    GO_CACHE = auto()
    GRADLE_CACHE = auto()
    MAVEN_CACHE = auto()
    XCODE_DERIVED = auto()
    LARGE_FILE = auto()
    DUPLICATE = auto()
    UNKNOWN = auto()


# ---------------------------------------------------------------------------
# Primary Result Model
# ---------------------------------------------------------------------------

@dataclass
class ScanResult:
    """
    Represents a single artifact discovered during a disk scan.

    This is the central data-transfer object (DTO) of the application. Every
    detection rule in rules.py produces a ScanResult, and main.py renders
    them into a Rich table.

    Attributes:
        path         (Path)     : Absolute path to the artifact (file or directory).
        size_bytes   (int)      : Total size on disk in bytes.
                                  For directories this is the cumulative size of
                                  all contained files (computed by scanner.py).
        category     (Category) : Classification bucket assigned by a Rule.
        last_accessed(float)    : Unix timestamp of last access (st_atime).
                                  Useful for "cold storage" analysis — if a project
                                  hasn't been touched in months it may be safe to
                                  archive or delete.
        last_modified(float)    : Unix timestamp of last modification (st_mtime).
                                  Paired with last_accessed to detect stale artifacts.
        duplicate_of (Path|None): If category is DUPLICATE, this points to the
                                  canonical (first-seen) copy of the file.
                                  None for all other categories.

    Example:
        >>> result = ScanResult(
        ...     path=Path("/home/user/projects/app/node_modules"),
        ...     size_bytes=250_000_000,
        ...     category=Category.NODE_MODULES,
        ...     last_accessed=1_700_000_000.0,
        ...     last_modified=1_699_000_000.0,
        ... )
        >>> result.size_mb
        238.42...
    """

    path: Path
    size_bytes: int
    category: Category
    last_accessed: float
    last_modified: float
    duplicate_of: Path | None = field(default=None)

    # ------------------------------------------------------------------
    # Derived / Computed Properties
    # ------------------------------------------------------------------

    @property
    def size_mb(self) -> float:
        """Return size converted to Mebibytes (MiB), rounded to 2 d.p."""
        return round(self.size_bytes / (1024 ** 2), 2)

    @property
    def size_gb(self) -> float:
        """Return size converted to Gibibytes (GiB), rounded to 2 d.p."""
        return round(self.size_bytes / (1024 ** 3), 2)

    @property
    def human_size(self) -> str:
        """
        Return a human-readable size string, auto-selecting the best unit.

        Returns GB if size >= 1 GiB, otherwise MB. This mirrors how macOS
        Finder and most storage tools display file sizes.

        Returns:
            str: e.g. "1.23 GB", "456.78 MB"
        """
        if self.size_bytes >= 1024 ** 3:
            return f"{self.size_gb} GB"
        return f"{self.size_mb} MB"


# ---------------------------------------------------------------------------
# Aggregate Summary Model
# ---------------------------------------------------------------------------

@dataclass
class ScanSummary:
    """
    Aggregated statistics produced at the end of a full scan.

    scanner.py populates this after all ScanResult objects have been yielded.
    main.py uses it to render the summary panel at the bottom of the output.

    Attributes:
        total_results    (int)  : Total number of artifacts found.
        total_size_bytes (int)  : Combined reclaimable bytes across all results.
        by_category      (dict) : Mapping of Category → list[ScanResult] for
                                  per-category drill-down and subtotals.
    """

    total_results: int = 0
    total_size_bytes: int = 0
    by_category: dict[Category, list[ScanResult]] = field(default_factory=dict)

    @property
    def total_human_size(self) -> str:
        """Human-readable total reclaimable size."""
        if self.total_size_bytes >= 1024 ** 3:
            return f"{round(self.total_size_bytes / (1024 ** 3), 2)} GB"
        return f"{round(self.total_size_bytes / (1024 ** 2), 2)} MB"
