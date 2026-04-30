"""
tests/test_rules.py — Unit Tests for rules.py
==============================================
Tests use unittest.mock to simulate DirEntry objects without hitting
the real filesystem. Each rule's matching heuristic is tested for both
positive (should match) and negative (should not match) cases.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

# ---------------------------------------------------------------------------
# We need to be able to import from the project root.
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).parent.parent))

from models import Category
from rules import (
    NodeModulesRule,
    RustTargetRule,
    PythonCacheRule,
    PythonVenvRule,
    GoCacheRule,
    GradleCacheRule,
    MavenCacheRule,
    LargeFileRule,
    DEFAULT_LARGE_FILE_THRESHOLD_BYTES,
    build_default_rules,
    evaluate_entry,
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_dir_entry(
    name: str,
    is_dir: bool = True,
    size: int = 0,
    path: str | None = None,
) -> MagicMock:
    """
    Construct a mock DirEntry with realistic attributes.

    Args:
        name   : Entry name (the filename or dirname).
        is_dir : Whether this entry behaves like a directory.
        size   : File size in bytes (only matters for file entries).
        path   : Full path string. Defaults to /fake/<name>.

    Returns:
        MagicMock configured to behave like an os.DirEntry.
    """
    entry = MagicMock(spec=os.DirEntry)
    entry.name = name
    entry.path = path or f"/fake/{name}"
    entry.is_dir.return_value = is_dir
    entry.is_symlink.return_value = False

    stat_result = MagicMock()
    stat_result.st_size = size
    stat_result.st_atime = 1_700_000_000.0
    stat_result.st_mtime = 1_700_000_000.0
    entry.stat.return_value = stat_result

    return entry


# ---------------------------------------------------------------------------
# NodeModulesRule
# ---------------------------------------------------------------------------

class TestNodeModulesRule:
    rule = NodeModulesRule()

    def test_matches_node_modules_with_package_json(self, tmp_path: Path) -> None:
        """Standard case: node_modules directory + sibling package.json."""
        (tmp_path / "package.json").write_text("{}")
        entry = _make_dir_entry("node_modules", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is True

    def test_no_match_without_package_json(self, tmp_path: Path) -> None:
        """node_modules without a sibling package.json must not match."""
        entry = _make_dir_entry("node_modules", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_wrong_name(self, tmp_path: Path) -> None:
        """Directories with other names must not match even with package.json."""
        (tmp_path / "package.json").write_text("{}")
        entry = _make_dir_entry("vendor", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_file_not_directory(self, tmp_path: Path) -> None:
        """A file named node_modules must not match."""
        (tmp_path / "package.json").write_text("{}")
        entry = _make_dir_entry("node_modules", is_dir=False)
        assert self.rule.matches(entry, tmp_path) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.NODE_MODULES


# ---------------------------------------------------------------------------
# RustTargetRule
# ---------------------------------------------------------------------------

class TestRustTargetRule:
    rule = RustTargetRule()

    def test_matches_target_with_cargo_toml(self, tmp_path: Path) -> None:
        (tmp_path / "Cargo.toml").write_text('[package]\nname = "myapp"')
        entry = _make_dir_entry("target", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is True

    def test_no_match_without_cargo_toml(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("target", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_wrong_name(self, tmp_path: Path) -> None:
        (tmp_path / "Cargo.toml").write_text("")
        entry = _make_dir_entry("build", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_file(self, tmp_path: Path) -> None:
        (tmp_path / "Cargo.toml").write_text("")
        entry = _make_dir_entry("target", is_dir=False)
        assert self.rule.matches(entry, tmp_path) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.RUST_TARGET


# ---------------------------------------------------------------------------
# PythonCacheRule
# ---------------------------------------------------------------------------

class TestPythonCacheRule:
    rule = PythonCacheRule()

    def test_matches_pycache(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("__pycache__", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is True

    def test_no_match_wrong_name(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("cache", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_file(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("__pycache__", is_dir=False)
        assert self.rule.matches(entry, tmp_path) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.PYTHON_CACHE


# ---------------------------------------------------------------------------
# PythonVenvRule
# ---------------------------------------------------------------------------

class TestPythonVenvRule:
    rule = PythonVenvRule()

    def test_matches_directory_with_pyvenv_cfg(self, tmp_path: Path) -> None:
        venv_dir = tmp_path / "myenv"
        venv_dir.mkdir()
        (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin")

        entry = _make_dir_entry("myenv", is_dir=True, path=str(venv_dir))
        assert self.rule.matches(entry, tmp_path) is True

    def test_no_match_without_pyvenv_cfg(self, tmp_path: Path) -> None:
        venv_dir = tmp_path / "myenv"
        venv_dir.mkdir()
        entry = _make_dir_entry("myenv", is_dir=True, path=str(venv_dir))
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_file_entry(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("venv", is_dir=False)
        assert self.rule.matches(entry, tmp_path) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.PYTHON_VENV


# ---------------------------------------------------------------------------
# GoCacheRule
# ---------------------------------------------------------------------------

class TestGoCacheRule:
    rule = GoCacheRule()

    def test_matches_go_build_cache(self, tmp_path: Path) -> None:
        """~/.cache/go-build pattern."""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        entry = _make_dir_entry("go-build", is_dir=True, path=str(cache_dir / "go-build"))
        assert self.rule.matches(entry, cache_dir) is True

    def test_matches_gopath_mod(self, tmp_path: Path) -> None:
        """~/go/pkg/mod pattern."""
        go_dir = tmp_path / "go"
        pkg_dir = go_dir / "pkg"
        pkg_dir.mkdir(parents=True)
        entry = _make_dir_entry("mod", is_dir=True, path=str(pkg_dir / "mod"))
        assert self.rule.matches(entry, pkg_dir) is True

    def test_no_match_go_build_wrong_parent(self, tmp_path: Path) -> None:
        """go-build in a non-cache parent must not match."""
        entry = _make_dir_entry("go-build", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_file(self, tmp_path: Path) -> None:
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        entry = _make_dir_entry("go-build", is_dir=False)
        assert self.rule.matches(entry, cache_dir) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.GO_CACHE


# ---------------------------------------------------------------------------
# GradleCacheRule
# ---------------------------------------------------------------------------

class TestGradleCacheRule:
    rule = GradleCacheRule()

    def test_matches_gradle_with_caches_subdir(self, tmp_path: Path) -> None:
        gradle_dir = tmp_path / ".gradle"
        gradle_dir.mkdir()
        (gradle_dir / "caches").mkdir()
        entry = _make_dir_entry(".gradle", is_dir=True, path=str(gradle_dir))
        assert self.rule.matches(entry, tmp_path) is True

    def test_no_match_gradle_without_caches(self, tmp_path: Path) -> None:
        gradle_dir = tmp_path / ".gradle"
        gradle_dir.mkdir()
        entry = _make_dir_entry(".gradle", is_dir=True, path=str(gradle_dir))
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_wrong_name(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("gradle", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.GRADLE_CACHE


# ---------------------------------------------------------------------------
# MavenCacheRule
# ---------------------------------------------------------------------------

class TestMavenCacheRule:
    rule = MavenCacheRule()

    def test_matches_m2_repository(self, tmp_path: Path) -> None:
        """~/.m2/repository pattern."""
        m2_dir = tmp_path / ".m2"
        m2_dir.mkdir()
        entry = _make_dir_entry("repository", is_dir=True, path=str(m2_dir / "repository"))
        assert self.rule.matches(entry, m2_dir) is True

    def test_no_match_wrong_parent(self, tmp_path: Path) -> None:
        entry = _make_dir_entry("repository", is_dir=True)
        assert self.rule.matches(entry, tmp_path) is False

    def test_no_match_wrong_name(self, tmp_path: Path) -> None:
        m2_dir = tmp_path / ".m2"
        m2_dir.mkdir()
        entry = _make_dir_entry("cache", is_dir=True)
        assert self.rule.matches(entry, m2_dir) is False

    def test_category(self) -> None:
        assert self.rule.category == Category.MAVEN_CACHE


# ---------------------------------------------------------------------------
# LargeFileRule
# ---------------------------------------------------------------------------

class TestLargeFileRule:
    THRESHOLD = 100 * 1024 * 1024  # 100 MiB

    def test_matches_file_above_threshold(self, tmp_path: Path) -> None:
        rule = LargeFileRule(threshold_bytes=self.THRESHOLD)
        entry = _make_dir_entry("bigfile.iso", is_dir=False, size=self.THRESHOLD + 1)
        assert rule.matches(entry, tmp_path) is True

    def test_no_match_file_at_threshold(self, tmp_path: Path) -> None:
        """Exactly at threshold must NOT match (strictly greater than)."""
        rule = LargeFileRule(threshold_bytes=self.THRESHOLD)
        entry = _make_dir_entry("file.bin", is_dir=False, size=self.THRESHOLD)
        assert rule.matches(entry, tmp_path) is False

    def test_no_match_file_below_threshold(self, tmp_path: Path) -> None:
        rule = LargeFileRule(threshold_bytes=self.THRESHOLD)
        entry = _make_dir_entry("small.txt", is_dir=False, size=1024)
        assert rule.matches(entry, tmp_path) is False

    def test_no_match_directory(self, tmp_path: Path) -> None:
        rule = LargeFileRule(threshold_bytes=self.THRESHOLD)
        entry = _make_dir_entry("bigdir", is_dir=True, size=self.THRESHOLD + 1)
        assert rule.matches(entry, tmp_path) is False

    def test_handles_stat_oserror_gracefully(self, tmp_path: Path) -> None:
        rule = LargeFileRule(threshold_bytes=self.THRESHOLD)
        entry = _make_dir_entry("broken", is_dir=False)
        entry.stat.side_effect = OSError("Permission denied")
        # Must return False and not raise.
        assert rule.matches(entry, tmp_path) is False

    def test_custom_threshold(self, tmp_path: Path) -> None:
        rule = LargeFileRule(threshold_bytes=500)
        entry = _make_dir_entry("medium.bin", is_dir=False, size=501)
        assert rule.matches(entry, tmp_path) is True

    def test_category(self) -> None:
        assert LargeFileRule().category == Category.LARGE_FILE


# ---------------------------------------------------------------------------
# build_default_rules / evaluate_entry
# ---------------------------------------------------------------------------

class TestBuildDefaultRules:
    def test_returns_nonempty_list(self) -> None:
        rules = build_default_rules()
        assert len(rules) > 0

    def test_large_file_rule_is_last(self) -> None:
        rules = build_default_rules()
        assert isinstance(rules[-1], LargeFileRule)

    def test_node_modules_before_large_file(self) -> None:
        """Ecosystem rules precede LargeFileRule — node_modules wins."""
        rules = build_default_rules()
        node_idx = next(i for i, r in enumerate(rules) if isinstance(r, NodeModulesRule))
        large_idx = next(i for i, r in enumerate(rules) if isinstance(r, LargeFileRule))
        assert node_idx < large_idx


class TestEvaluateEntry:
    def test_evaluate_returns_category_on_match(self, tmp_path: Path) -> None:
        rules = build_default_rules()
        entry = _make_dir_entry("__pycache__", is_dir=True)
        result = evaluate_entry(entry, tmp_path, rules)
        assert result == Category.PYTHON_CACHE

    def test_evaluate_returns_none_on_no_match(self, tmp_path: Path) -> None:
        rules = build_default_rules()
        entry = _make_dir_entry("src", is_dir=True)
        result = evaluate_entry(entry, tmp_path, rules)
        assert result is None

    def test_evaluate_first_match_wins(self, tmp_path: Path) -> None:
        """A 1 GB __pycache__ is PYTHON_CACHE, not LARGE_FILE."""
        rules = build_default_rules(large_file_threshold_bytes=0)
        entry = _make_dir_entry("__pycache__", is_dir=True)
        result = evaluate_entry(entry, tmp_path, rules)
        assert result == Category.PYTHON_CACHE
