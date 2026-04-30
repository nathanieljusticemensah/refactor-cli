"""
rules.py — Detection Taxonomy & Rule Engine for Refactor
=========================================================
Sprint 1 Rules: NodeModules, RustTarget, PythonCache, LargeFile
Sprint 2 Additions: PythonVenv, GoCache, GradleCache, MavenCache, XcodeDerivedData
"""

from __future__ import annotations

import os
import sys
from abc import ABC, abstractmethod
from pathlib import Path

from models import Category


# ---------------------------------------------------------------------------
# Abstract Base Rule
# ---------------------------------------------------------------------------

class Rule(ABC):
    """
    Abstract base class for all detection rules.

    Subclasses must implement `matches()`. The scanner calls this method for
    every DirEntry it visits. If matches() returns True, the scanner will
    create a ScanResult using the category defined on the subclass.

    Attributes:
        category    (Category) : The classification to assign on a match.
        description (str)      : Human-readable explanation shown in --verbose mode.
    """

    category: Category
    description: str

    @abstractmethod
    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Determine whether a given directory entry satisfies this rule.

        Args:
            entry       (os.DirEntry): The filesystem entry under evaluation.
                                        Contains cached metadata from os.scandir().
            parent_path (Path)       : The absolute path of the directory that
                                        *contains* this entry.

        Returns:
            bool: True if this entry matches the rule, False otherwise.
        """
        ...


# ---------------------------------------------------------------------------
# Sprint 1: Developer Ecosystem Rules
# ---------------------------------------------------------------------------

class NodeModulesRule(Rule):
    """
    Detects Node.js dependency directories.

    Signature: a directory named exactly 'node_modules' whose parent
    directory also contains a 'package.json' file.

    Why the parent check?
        A bare 'node_modules' folder can appear in many contexts. Requiring
        a sibling package.json dramatically reduces false positives.
    """

    category = Category.NODE_MODULES
    description = "Node.js dependency directory (node_modules + package.json)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        if not entry.is_dir(follow_symlinks=False):
            return False
        if entry.name != "node_modules":
            return False
        return (parent_path / "package.json").is_file()


class RustTargetRule(Rule):
    """
    Detects Rust build artefact directories.

    Signature: a directory named 'target' whose parent contains 'Cargo.toml'.

    Rust's target/ directories routinely grow to several gigabytes and are
    entirely regenerable via `cargo build`.
    """

    category = Category.RUST_TARGET
    description = "Rust compiler output directory (target/ + Cargo.toml)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        if not entry.is_dir(follow_symlinks=False):
            return False
        if entry.name != "target":
            return False
        return (parent_path / "Cargo.toml").is_file()


class PythonCacheRule(Rule):
    """
    Detects Python bytecode cache directories.

    Signature: any directory named '__pycache__'.

    '__pycache__' is a CPython-reserved name — no false-positive risk. The
    directory is automatically recreated on the next `import`.
    """

    category = Category.PYTHON_CACHE
    description = "Python bytecode cache (__pycache__)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        return entry.is_dir(follow_symlinks=False) and entry.name == "__pycache__"


# ---------------------------------------------------------------------------
# Sprint 2: Expanded Ecosystem Rules
# ---------------------------------------------------------------------------

class PythonVenvRule(Rule):
    """
    Detects Python virtual environment directories.

    Signature: a directory that contains a 'pyvenv.cfg' file as a direct
    child. This file is written by both `python -m venv` and `virtualenv`
    and is the most reliable cross-platform indicator of a virtual env.

    Why not match on names like 'venv', '.venv', 'env'?
        These are conventions, not guarantees. Requiring a pyvenv.cfg child
        gives certainty with zero false positives. Virtual environments are
        always 100% reconstructable from requirements.txt / pyproject.toml.
    """

    category = Category.PYTHON_VENV
    description = "Python virtual environment (contains pyvenv.cfg)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Match a directory that contains a 'pyvenv.cfg' child file.

        Args:
            entry       (os.DirEntry): Candidate directory entry.
            parent_path (Path)       : Unused — signature is a child, not a sibling.

        Returns:
            bool: True if a pyvenv.cfg exists inside this directory.
        """
        if not entry.is_dir(follow_symlinks=False):
            return False
        # Check for pyvenv.cfg *inside* the candidate directory. One additional
        # is_file() call, but eliminates all false positives on name alone.
        return (Path(entry.path) / "pyvenv.cfg").is_file()


class GoCacheRule(Rule):
    """
    Detects Go language build and module caches.

    Go maintains two major cache locations:

    1. Build cache:   ~/.cache/go-build  (Linux/macOS)
                      %LocalAppData%\\go-build  (Windows)
       Contains compiled packages. Reclaimable via `go clean -cache`.

    2. Module cache:  $GOPATH/pkg/mod  (default ~/go/pkg/mod)
       Contains downloaded module source. Reclaimable via `go clean -modcache`.

    Detection Strategy:
        Pattern 1 — entry named 'go-build' inside a parent named 'cache'.
                    Covers the XDG cache path on Linux/macOS and AppData on Windows.
        Pattern 2 — entry named 'mod' inside 'pkg' inside 'go' (GOPATH layout).

    Anchoring on the parent name avoids matching unrelated directories that
    happen to be named 'go-build' or 'mod'.
    """

    category = Category.GO_CACHE
    description = "Go build/module cache (~/.cache/go-build or GOPATH/pkg/mod)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Match Go build cache and module cache directories.

        Args:
            entry       (os.DirEntry): Candidate directory entry.
            parent_path (Path)       : The directory that contains this entry.

        Returns:
            bool: True if this is a recognisable Go cache directory.
        """
        if not entry.is_dir(follow_symlinks=False):
            return False

        # Pattern 1: ~/.cache/go-build  (also %LocalAppData%\go-build)
        # Require parent named 'cache' to avoid false positives on any project
        # directory that happens to be named 'go-build'.
        if entry.name == "go-build" and parent_path.name == "cache":
            return True

        # Pattern 2: ~/go/pkg/mod  (standard GOPATH layout)
        # entry is 'mod', parent is 'pkg', grandparent is 'go'.
        if entry.name == "mod" and parent_path.name == "pkg":
            if parent_path.parent.name == "go":
                return True

        return False


class GradleCacheRule(Rule):
    """
    Detects Gradle build tool caches.

    The canonical location is ~/.gradle (global Gradle home). Project-level
    .gradle directories also exist but are much smaller (they contain only
    wrapper configs and daemon metadata).

    Signature: a directory named '.gradle' that contains a 'caches'
    subdirectory. Requiring the 'caches/' child targets the heavyweight
    global home directory (~/.gradle/caches can exceed 10 GB) rather than
    lightweight per-project wrapper directories.
    """

    category = Category.GRADLE_CACHE
    description = "Gradle build cache (.gradle/ with caches/ subdirectory)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Match a '.gradle' directory that contains a 'caches' subdirectory.

        Args:
            entry       (os.DirEntry): Candidate directory entry.
            parent_path (Path)       : Unused — signature is a child.

        Returns:
            bool: True if this is a Gradle cache directory worth flagging.
        """
        if not entry.is_dir(follow_symlinks=False):
            return False
        if entry.name != ".gradle":
            return False
        # Confirm this is the heavyweight global cache by checking for
        # a 'caches' child. Without this, we'd flag every per-project
        # .gradle/ wrapper directory, which would be noisy and low-value.
        return (Path(entry.path) / "caches").is_dir()


class MavenCacheRule(Rule):
    """
    Detects Maven local repository directories.

    Maven downloads all project dependencies into ~/.m2/repository. This
    directory accumulates every version of every dependency ever resolved and
    commonly grows to multiple gigabytes on long-lived developer machines.

    Signature: a directory named 'repository' whose parent is named '.m2'.

    The combination '.m2/repository' is essentially unique to Maven, making
    this one of the lowest false-positive rules in the entire taxonomy.
    """

    category = Category.MAVEN_CACHE
    description = "Maven local repository (~/.m2/repository)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Match a directory named 'repository' inside a parent named '.m2'.

        Args:
            entry       (os.DirEntry): Candidate directory entry.
            parent_path (Path)       : The directory containing this entry.

        Returns:
            bool: True if this is a Maven local repository.
        """
        if not entry.is_dir(follow_symlinks=False):
            return False
        # Both conditions must hold simultaneously to avoid false positives.
        return entry.name == "repository" and parent_path.name == ".m2"


class XcodeDerivedDataRule(Rule):
    """
    Detects Xcode's DerivedData directory (macOS only).

    Xcode writes all compiled intermediates, indexes, and build products into:
        ~/Library/Developer/Xcode/DerivedData

    This directory routinely grows to 10–30 GB and is 100% safe to delete
    — Xcode regenerates it on the next build.

    Platform Guard:
        This rule performs a sys.platform check on every call. On non-macOS
        systems it returns False immediately, adding negligible overhead. This
        allows the rule to stay registered in build_default_rules() on all
        platforms without penalising Linux or Windows users.

    Signature: directory named 'DerivedData' whose ancestry matches
    .../Library/Developer/Xcode/DerivedData. Checking the three ancestor
    names prevents matching any random 'DerivedData' folder in a user project.
    """

    category = Category.XCODE_DERIVED
    description = "Xcode DerivedData (macOS: ~/Library/Developer/Xcode/DerivedData)"

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Match Xcode's DerivedData directory on macOS.

        Args:
            entry       (os.DirEntry): Candidate directory entry.
            parent_path (Path)       : The directory containing this entry.

        Returns:
            bool: True on macOS when this is Xcode's DerivedData directory.
                  Always False on non-macOS platforms (zero-cost early exit).
        """
        # Platform guard — macOS-exclusive pattern. Returning False immediately
        # on Linux/Windows costs a single string comparison and nothing else.
        if sys.platform != "darwin":
            return False

        if not entry.is_dir(follow_symlinks=False):
            return False
        if entry.name != "DerivedData":
            return False

        # Verify the canonical ancestor chain to prevent false positives on
        # project directories named 'DerivedData'.
        #   parent_path.name            == "Xcode"
        #   parent_path.parent.name     == "Developer"
        #   parent_path.parent.parent.name == "Library"
        if parent_path.name != "Xcode":
            return False
        if parent_path.parent.name != "Developer":
            return False
        if parent_path.parent.parent.name != "Library":
            return False

        return True


# ---------------------------------------------------------------------------
# Sprint 1: General System Rules
# ---------------------------------------------------------------------------

# Default threshold: 100 MiB expressed in bytes.
DEFAULT_LARGE_FILE_THRESHOLD_BYTES: int = 100 * 1024 * 1024  # 100 MB


class LargeFileRule(Rule):
    """
    Flags individual files that exceed a configurable size threshold.

    Because os.scandir() populates the DirEntry with cached stat information
    (from the underlying getdents64 / FindNextFile syscall), accessing
    entry.stat() here does NOT issue a second syscall — the metadata is
    already in the DirEntry object.

    Attributes:
        threshold_bytes (int): Minimum byte size to flag a file.
    """

    category = Category.LARGE_FILE
    description = "Single file exceeding the configured size threshold"

    def __init__(self, threshold_bytes: int = DEFAULT_LARGE_FILE_THRESHOLD_BYTES) -> None:
        """
        Initialise with a custom or default size threshold.

        Args:
            threshold_bytes (int): Files strictly larger than this value (in
                                   bytes) will be flagged. Default: 100 MiB.
        """
        self.threshold_bytes = threshold_bytes

    def matches(self, entry: os.DirEntry, parent_path: Path) -> bool:
        """
        Match any regular file whose size exceeds the threshold.

        Directories are deliberately skipped — their sizes are computed
        recursively by scanner.py, not evaluated here.

        Args:
            entry       (os.DirEntry): Candidate filesystem entry.
            parent_path (Path)       : Unused for this rule.

        Returns:
            bool: True if entry is a file larger than threshold_bytes.
        """
        if entry.is_dir(follow_symlinks=False):
            return False

        try:
            # entry.stat() reuses the metadata cached by os.scandir().
            # No extra syscall is issued on Linux/macOS or Windows.
            return entry.stat(follow_symlinks=False).st_size > self.threshold_bytes
        except (OSError, PermissionError):
            # Broken symlink, race condition, or permission issue — skip safely.
            return False


# ---------------------------------------------------------------------------
# Rule Registry & Evaluation Entry Point
# ---------------------------------------------------------------------------

def build_default_rules(
    large_file_threshold_bytes: int = DEFAULT_LARGE_FILE_THRESHOLD_BYTES,
) -> list[Rule]:
    """
    Construct and return the default ordered list of detection rules.

    Rules are evaluated in the order they appear in this list. The first
    matching rule wins (short-circuit evaluation). Ordering principles:
        1. More specific rules before more generic ones.
        2. Higher-frequency matches before lower-frequency ones.
        3. Ecosystem rules before LargeFileRule so a 2 GB node_modules is
           labelled NODE_MODULES, not LARGE_FILE.

    To add a new rule:
        1. Define a subclass of Rule above.
        2. Append an instance here.
        Zero other files need to change.

    Args:
        large_file_threshold_bytes (int): Size threshold forwarded to LargeFileRule.

    Returns:
        list[Rule]: Ordered list of active detection rules.
    """
    return [
        # --- Developer Ecosystem (Sprint 1) ---
        NodeModulesRule(),
        RustTargetRule(),
        PythonCacheRule(),

        # --- Developer Ecosystem (Sprint 2) ---
        # PythonVenvRule before LargeFileRule: a large venv should be labelled
        # PYTHON_VENV (actionable) rather than the generic LARGE_FILE.
        PythonVenvRule(),
        GoCacheRule(),
        GradleCacheRule(),
        MavenCacheRule(),
        # XcodeDerivedDataRule is registered on all platforms; it self-disables
        # via a sys.platform guard on non-macOS systems at near-zero cost.
        XcodeDerivedDataRule(),

        # --- General System (Sprint 1) ---
        # LargeFileRule is always last — ecosystem rules get first pick.
        LargeFileRule(threshold_bytes=large_file_threshold_bytes),
    ]


def evaluate_entry(
    entry: os.DirEntry,
    parent_path: Path,
    rules: list[Rule],
) -> Category | None:
    """
    Run a DirEntry through the rule list and return the first matching Category.

    This is a pure function — no side-effects, no filesystem access beyond
    what is already cached in the DirEntry object.

    Args:
        entry       (os.DirEntry): The directory entry to classify.
        parent_path (Path)       : The directory that contains this entry.
        rules       (list[Rule]) : Ordered list of rules to evaluate.

    Returns:
        Category | None: The Category of the first matching rule, or None if
                         no rule matched (entry can be skipped).
    """
    for rule in rules:
        if rule.matches(entry, parent_path):
            return rule.category
    return None
