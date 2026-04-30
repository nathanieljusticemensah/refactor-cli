"""
main.py — CLI Entry Point for Refactor (Sprint 3)
==================================================
This module is the top-level orchestrator. It:
    1. Parses CLI arguments (Typer).
    2. Runs DiskScanner.scan() to collect artifact results.
    3. Optionally runs DuplicateDetector.find_duplicates() on the file corpus.
    4. Applies filters (--stale-days) and rendering (--output table|json).
    5. Optionally calls ActionEngine via remediator.py for --force deletions.

Sprint 3 Additions:
    --find-duplicates         Run the DuplicateDetector after scanning.
    --dedupe-strategy         Which copy to keep: keep-newest | keep-oldest.
    Grouped duplicate table   Duplicate groups are visually clustered with
                               a separator row and a "KEEP" badge.

Design principle: this file orchestrates but never reaches into module
internals. It calls public APIs only:
    DiskScanner.scan()           → artifact results
    DiskScanner.file_corpus      → raw files for dedupe
    DuplicateDetector.find_duplicates() → DuplicateGroup list
    DuplicateGroup.apply_strategy()     → populates files_to_delete
    ActionEngine.execute()              → artifact deletions
    ActionEngine.execute_dedupe_groups() → duplicate deletions
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text

from dedupe import DedupeStrategy, DuplicateDetector, DuplicateGroup
from models import Category, ScanResult, ScanSummary
from remediator import ActionEngine, ItemStatus, ManifestItem, RemediationReport
from rules import DEFAULT_LARGE_FILE_THRESHOLD_BYTES, build_default_rules
from scanner import DiskScanner

# ---------------------------------------------------------------------------
# Consoles
# ---------------------------------------------------------------------------
console = Console()
err_console = Console(stderr=True)   # For error messages; keeps stdout clean in JSON mode.


# ---------------------------------------------------------------------------
# Output Mode Enum
# ---------------------------------------------------------------------------

class OutputMode(str, Enum):
    """
    TABLE — default Rich terminal output.
    JSON  — raw JSON array on stdout; no Rich markup. Safe for CI/CD piping.
    """
    TABLE = "table"
    JSON  = "json"


# ---------------------------------------------------------------------------
# DedupeStrategyOption  (CLI-facing name → DedupeStrategy mapping)
# ---------------------------------------------------------------------------

class DedupeStrategyOption(str, Enum):
    """
    CLI-friendly names for DedupeStrategy values.
    Typer exposes these as the --dedupe-strategy choices.
    """
    KEEP_NEWEST = "keep-newest"
    KEEP_OLDEST = "keep-oldest"


_STRATEGY_MAP: dict[DedupeStrategyOption, DedupeStrategy] = {
    DedupeStrategyOption.KEEP_NEWEST: DedupeStrategy.KEEP_NEWEST,
    DedupeStrategyOption.KEEP_OLDEST: DedupeStrategy.KEEP_OLDEST,
}


# ---------------------------------------------------------------------------
# Typer Application
# ---------------------------------------------------------------------------

app = typer.Typer(
    name="refactor",
    help=(
        "[bold cyan]Refactor[/bold cyan] — High-performance storage optimisation CLI.\n\n"
        "Scans for developer artefacts, large files, and duplicates.\n"
        "All operations are [bold green]Dry Run[/bold green] by default — "
        "pass [bold red]--force[/bold red] to perform deletions."
    ),
    rich_markup_mode="rich",
    add_completion=False,
)


# ---------------------------------------------------------------------------
# Category Display Metadata
# ---------------------------------------------------------------------------

_CATEGORY_STYLE: dict[Category, tuple[str, str]] = {
    Category.NODE_MODULES:  ("Node Modules",   "yellow"),
    Category.RUST_TARGET:   ("Rust Target",    "red"),
    Category.PYTHON_CACHE:  ("Python Cache",   "blue"),
    Category.PYTHON_VENV:   ("Python Venv",    "bright_blue"),
    Category.GO_CACHE:      ("Go Cache",       "green"),
    Category.GRADLE_CACHE:  ("Gradle Cache",   "bright_green"),
    Category.MAVEN_CACHE:   ("Maven Cache",    "bright_yellow"),
    Category.XCODE_DERIVED: ("Xcode Derived",  "magenta"),
    Category.LARGE_FILE:    ("Large File",     "bright_magenta"),
    Category.DUPLICATE:     ("Duplicate",      "cyan"),
    Category.UNKNOWN:       ("Unknown",        "dim"),
}


def _category_text(category: Category) -> Text:
    """Render a Category as a styled Rich Text object."""
    label, colour = _CATEGORY_STYLE.get(category, ("Unknown", "dim"))
    return Text(label, style=colour)


# ---------------------------------------------------------------------------
# Stale-Days Filter
# ---------------------------------------------------------------------------

def _apply_stale_filter(results: list[ScanResult], stale_days: int) -> list[ScanResult]:
    """
    Filter results to artifacts where BOTH last_accessed AND last_modified
    are older than stale_days.

    AND semantics are intentional and conservative: if either timestamp is
    recent the artifact is treated as active. st_atime is unreliable on Linux
    filesystems using the `relatime` mount option, so the conjunction prevents
    over-flagging when only access time is stale.

    Args:
        results    (list[ScanResult]): Raw results from scan().
        stale_days (int)             : Days threshold. 0 disables the filter.

    Returns:
        list[ScanResult]: Only results where both timestamps exceed the cutoff.
    """
    if stale_days <= 0:
        return results
    cutoff = datetime.now(tz=timezone.utc).timestamp() - (stale_days * 86_400)
    return [r for r in results if r.last_accessed <= cutoff and r.last_modified <= cutoff]


# ---------------------------------------------------------------------------
# Artifact Results Table
# ---------------------------------------------------------------------------

def _build_results_table(results: list[ScanResult], is_dry_run: bool) -> Table:
    """
    Build a Rich Table for non-duplicate scan results.

    Args:
        results    (list[ScanResult]): Artifact scan results (no duplicates).
        is_dry_run (bool)            : Whether --force is inactive.

    Returns:
        Table: Styled Rich Table.
    """
    mode_notice = (
        "[dim](Dry Run — no files modified)[/dim]"
        if is_dry_run
        else "[bold red](--force active)[/bold red]"
    )
    table = Table(
        title=f"[bold]Refactor — Scan Results[/bold]  {mode_notice}",
        box=box.ROUNDED,
        border_style="bright_black",
        header_style="bold white on grey23",
        show_lines=True,
        expand=True,
    )
    table.add_column("#",        style="dim",   width=4,  justify="right")
    table.add_column("Path",     style="white", no_wrap=False, ratio=5)
    table.add_column("Category", justify="center", ratio=2)
    table.add_column("Size",     justify="right", style="bold", ratio=1)
    table.add_column("Note",     style="dim",  ratio=2)

    for idx, result in enumerate(results, start=1):
        table.add_row(
            str(idx),
            str(result.path),
            _category_text(result.category),
            result.human_size,
            "",
        )
    return table


# ---------------------------------------------------------------------------
# Duplicate Groups Table
# ---------------------------------------------------------------------------

def _build_dedupe_table(
    groups: list[DuplicateGroup],
    is_dry_run: bool,
) -> Table:
    """
    Build a Rich Table that visually clusters each duplicate group together.

    Layout per group:
        ── Group N  (SHA-256: abcd…)  2 copies · 1.23 MB reclaimable ──
        [KEEP]  /path/to/canonical    Duplicate    1.23 MB   kept (newest)
                /path/to/duplicate1   Duplicate    1.23 MB   ↳ will delete
                /path/to/duplicate2   Duplicate    1.23 MB   ↳ will delete

    Separator rows visually distinguish groups, making it immediately clear
    which files belong together and which will survive.

    Args:
        groups     (list[DuplicateGroup]): Groups with apply_strategy() called.
        is_dry_run (bool)                : Whether --force is inactive.

    Returns:
        Table: Styled Rich Table.
    """
    action_notice = (
        "[dim](Dry Run — display only)[/dim]"
        if is_dry_run
        else "[bold red](--force: duplicates will be deleted)[/bold red]"
    )
    table = Table(
        title=f"[bold]Refactor — Duplicate Groups[/bold]  {action_notice}",
        box=box.ROUNDED,
        border_style="bright_black",
        header_style="bold white on grey23",
        show_lines=False,
        expand=True,
    )
    table.add_column("Status", width=8, justify="center")
    table.add_column("Path",   style="white", no_wrap=False, ratio=5)
    table.add_column("Size",   justify="right", style="bold", width=10)
    table.add_column("Action", style="dim", ratio=2)

    for g_idx, group in enumerate(groups, start=1):
        # --- Group separator row ---
        sha_short = group.sha256[:12]
        separator = (
            f"[bold bright_black]── Group {g_idx}  "
            f"[dim]SHA-256: {sha_short}…[/dim]  "
            f"{len(group.members)} copies · "
            f"[bold cyan]{group.human_reclaimable}[/bold cyan] reclaimable"
            f" ──[/bold bright_black]"
        )
        table.add_row("", separator, "", "", style="on grey7")

        # --- The keeper row (highlighted) ---
        if group.file_to_keep:
            table.add_row(
                Text("KEEP", style="bold green"),
                str(group.file_to_keep.path),
                group.file_to_keep.human_size,
                "[green]↳ retained[/green]",
            )

        # --- Rows for files to delete ---
        for dup in group.files_to_delete:
            action_text = (
                "[red]↳ dry-run (would delete)[/red]"
                if is_dry_run
                else "[bold red]↳ will delete[/bold red]"
            )
            table.add_row(
                Text("DEL", style="bold red"),
                str(dup.path),
                dup.human_size,
                action_text,
            )

        # Blank spacer row between groups for readability.
        if g_idx < len(groups):
            table.add_row("", "", "", "")

    return table


# ---------------------------------------------------------------------------
# Summary Panel Builder
# ---------------------------------------------------------------------------

def _build_summary_panel(
    summary: ScanSummary,
    elapsed: float,
    is_dry_run: bool,
    stale_days: int,
    dedupe_groups: list[DuplicateGroup] | None = None,
) -> Panel:
    """
    Build the post-scan summary panel with per-category totals.

    Args:
        summary       (ScanSummary)              : Artifact scan stats.
        elapsed       (float)                    : Wall-clock seconds.
        is_dry_run    (bool)                     : Whether --force is off.
        stale_days    (int)                      : Active stale-days filter value.
        dedupe_groups (list[DuplicateGroup]|None): Included if --find-duplicates.

    Returns:
        Panel: Formatted Rich Panel.
    """
    lines: list[str] = []

    for category, results in sorted(
        summary.by_category.items(), key=lambda kv: -sum(r.size_bytes for r in kv[1])
    ):
        label, colour = _CATEGORY_STYLE.get(category, ("Unknown", "dim"))
        count = len(results)
        total_bytes = sum(r.size_bytes for r in results)
        size_str = (
            f"{round(total_bytes / 1024**3, 2)} GB"
            if total_bytes >= 1024**3
            else f"{round(total_bytes / 1024**2, 2)} MB"
        )
        lines.append(
            f"  [{colour}]{label:<16}[/{colour}]  "
            f"[bold]{count:>4}[/bold] items   [bold white]{size_str:>10}[/bold white]"
        )

    if dedupe_groups:
        total_dup_bytes = sum(g.total_reclaimable_bytes for g in dedupe_groups)
        total_dup_files = sum(len(g.files_to_delete) for g in dedupe_groups)
        dup_size_str = (
            f"{round(total_dup_bytes / 1024**3, 2)} GB"
            if total_dup_bytes >= 1024**3
            else f"{round(total_dup_bytes / 1024**2, 2)} MB"
        )
        lines.append(
            f"  [cyan]{'Duplicates':<16}[/cyan]  "
            f"[bold]{total_dup_files:>4}[/bold] items   [bold white]{dup_size_str:>10}[/bold white]"
            f"  [dim]({len(dedupe_groups)} groups)[/dim]"
        )

    lines.append("  " + "─" * 52)

    grand_total_bytes = summary.total_size_bytes + (
        sum(g.total_reclaimable_bytes for g in dedupe_groups) if dedupe_groups else 0
    )
    grand_str = (
        f"{round(grand_total_bytes / 1024**3, 2)} GB"
        if grand_total_bytes >= 1024**3
        else f"{round(grand_total_bytes / 1024**2, 2)} MB"
    )
    lines.append(
        f"  [bold green]{'TOTAL RECLAIMABLE':<16}[/bold green]  "
        f"[bold]{summary.total_results + (sum(len(g.files_to_delete) for g in dedupe_groups) if dedupe_groups else 0):>4}[/bold] items   "
        f"[bold white]{grand_str:>10}[/bold white]"
    )

    if stale_days > 0:
        lines.append(f"\n  [dim]Stale filter:[/dim] artifacts untouched for > {stale_days} days")
    lines.append(f"\n  [dim]Scan completed in {elapsed:.2f}s[/dim]")

    if is_dry_run:
        lines.append(
            "  [bold yellow]⚠  Dry Run — no files modified. Pass [bold]--force[/bold] to delete.[/bold yellow]"
        )
    else:
        lines.append("  [bold red]⚡  --force active — deletions follow.[/bold red]")

    return Panel("\n".join(lines), title="[bold]Summary[/bold]", border_style="bright_black", expand=False)


# ---------------------------------------------------------------------------
# Remediation Report Panel
# ---------------------------------------------------------------------------

def _build_remediation_panel(report: RemediationReport) -> Panel:
    """
    Build the post-deletion report panel.

    Args:
        report (RemediationReport): Returned by ActionEngine.execute*().

    Returns:
        Panel: Formatted Rich Panel.
    """
    lines: list[str] = []
    reclaimed_str = (
        f"{round(report.bytes_reclaimed / 1024**3, 2)} GB"
        if report.bytes_reclaimed >= 1024**3
        else f"{round(report.bytes_reclaimed / 1024**2, 2)} MB"
    )
    lines.append(
        f"  [bold green]✓ Deleted:[/bold green]  "
        f"[bold]{report.total_deleted:>4}[/bold] items   "
        f"[bold white]{reclaimed_str:>10}[/bold white] reclaimed"
    )
    if report.total_failed:
        failed_str = (
            f"{round(report.bytes_failed / 1024**3, 2)} GB"
            if report.bytes_failed >= 1024**3
            else f"{round(report.bytes_failed / 1024**2, 2)} MB"
        )
        lines.append(
            f"  [bold red]✗ Failed: [/bold red]  "
            f"[bold]{report.total_failed:>4}[/bold] items   "
            f"[bold white]{failed_str:>10}[/bold white] not reclaimed"
        )
        lines.append("\n  [bold]Failed items:[/bold]")
        for path, error in report.failed_items:
            short_err = (error[:80] + "…") if len(error) > 80 else error
            lines.append(f"    [dim]•[/dim] [white]{path}[/white]")
            lines.append(f"      [red]{short_err}[/red]")
    lines.append(f"\n  [dim]Undo log:[/dim] [white]{report.staging_path}[/white]")
    colour = "green" if report.total_failed == 0 else "yellow"
    return Panel(
        "\n".join(lines),
        title=f"[bold {colour}]Remediation Complete[/bold {colour}]",
        border_style=colour,
        expand=False,
    )


# ---------------------------------------------------------------------------
# JSON Output
# ---------------------------------------------------------------------------

def _emit_json(
    results: list[ScanResult],
    dedupe_groups: list[DuplicateGroup] | None = None,
) -> None:
    """
    Emit scan results and optionally duplicate groups as JSON to stdout.

    Structure:
        {
            "artifacts": [ { path, size_bytes, size_human, category, ... }, ... ],
            "duplicate_groups": [
                {
                    "sha256": "...",
                    "size_bytes": N,
                    "members": [ { path, size_bytes, ... }, ... ],
                    "file_to_keep": { path, ... } | null,
                    "files_to_delete": [ { path, ... }, ... ],
                    "reclaimable_bytes": N
                },
                ...
            ]
        }

    Args:
        results      (list[ScanResult])         : Artifact scan results.
        dedupe_groups (list[DuplicateGroup]|None): Duplicate groups or None.
    """
    def _result_dict(r: ScanResult) -> dict:
        return {
            "path": str(r.path),
            "size_bytes": r.size_bytes,
            "size_human": r.human_size,
            "category": r.category.name,
            "last_accessed": r.last_accessed,
            "last_modified": r.last_modified,
            "duplicate_of": str(r.duplicate_of) if r.duplicate_of else None,
        }

    output: dict = {"artifacts": [_result_dict(r) for r in results]}

    if dedupe_groups is not None:
        output["duplicate_groups"] = [
            {
                "sha256": g.sha256,
                "size_bytes": g.size_bytes,
                "members": [_result_dict(m) for m in g.members],
                "file_to_keep": _result_dict(g.file_to_keep) if g.file_to_keep else None,
                "files_to_delete": [_result_dict(d) for d in g.files_to_delete],
                "reclaimable_bytes": g.total_reclaimable_bytes,
            }
            for g in dedupe_groups
        ]

    sys.stdout.write(json.dumps(output, indent=2, ensure_ascii=False))
    sys.stdout.write("\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# CLI Command
# ---------------------------------------------------------------------------

@app.command()
def scan(
    path: Annotated[
        Path,
        typer.Argument(help="Root directory to scan.", show_default=False),
    ],
    threshold_mb: Annotated[
        int,
        typer.Option("--threshold", "-t", help="Flag files larger than this size (MiB).", min=1),
    ] = 100,
    workers: Annotated[
        int | None,
        typer.Option("--workers", "-w", help="Thread-pool size. Defaults to cpu_count × 4."),
    ] = None,
    stale_days: Annotated[
        int,
        typer.Option(
            "--stale-days", "-s", min=0,
            help="Only show artifacts untouched for N+ days. 0 = disabled.",
        ),
    ] = 0,
    find_duplicates: Annotated[
        bool,
        typer.Option(
            "--find-duplicates/--no-find-duplicates",
            help=(
                "Run the three-pass DuplicateDetector after scanning. "
                "Uses size grouping → 1KiB partial hash → full SHA-256. "
                "Disabled by default because it adds a hashing pass."
            ),
        ),
    ] = False,
    dedupe_strategy: Annotated[
        DedupeStrategyOption,
        typer.Option(
            "--dedupe-strategy",
            help="Which duplicate to keep. keep-newest retains the most recently modified copy.",
            case_sensitive=False,
        ),
    ] = DedupeStrategyOption.KEEP_NEWEST,
    output: Annotated[
        OutputMode,
        typer.Option(
            "--output", "-o",
            help="Output format. TABLE = Rich terminal. JSON = raw JSON for piping.",
            case_sensitive=False,
        ),
    ] = OutputMode.TABLE,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "DANGER: Perform actual deletions. Without this flag the tool is a "
                "read-only Dry Run. Writes refactor_staging.json before any deletion."
            ),
            is_flag=True,
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show active detection rules after results."),
    ] = False,
) -> None:
    """
    Scan a directory tree for reclaimable storage.

    \b
    Examples:
        # Dry run — show all artefacts:
        refactor /home/user/projects

        # Include duplicate detection with keep-newest strategy:
        refactor /home/user/projects --find-duplicates --dedupe-strategy keep-newest

        # Only stale artefacts (90+ days untouched), JSON output:
        refactor /home/user --stale-days 90 --output json

        # Delete artefacts AND duplicates:
        refactor /home/user/projects --find-duplicates --force

    [bold yellow]⚠  --force permanently deletes files. Review dry run output first.[/bold yellow]
    """

    # ------------------------------------------------------------------
    # Validate path.
    # ------------------------------------------------------------------
    resolved = path.resolve()
    if not resolved.exists():
        err_console.print(f"[bold red]Error:[/bold red] Path does not exist: {resolved}")
        raise typer.Exit(code=1)
    if not resolved.is_dir():
        err_console.print(f"[bold red]Error:[/bold red] Not a directory: {resolved}")
        raise typer.Exit(code=1)

    threshold_bytes = threshold_mb * 1024 * 1024
    is_dry_run = not force
    strategy = _STRATEGY_MAP[dedupe_strategy]

    # ------------------------------------------------------------------
    # Header (TABLE mode only).
    # ------------------------------------------------------------------
    if output == OutputMode.TABLE:
        mode_label = (
            "[bold green]Dry Run[/bold green]"
            if is_dry_run
            else "[bold red]⚡ FORCE — DELETIONS ACTIVE[/bold red]"
        )
        dedupe_label = f"on ({dedupe_strategy.value})" if find_duplicates else "off"
        console.print(
            Panel.fit(
                f"[bold cyan]Refactor[/bold cyan]  [dim]|[/dim]  "
                f"[white]Storage Optimisation[/white]  [dim]|[/dim]  {mode_label}\n"
                f"[dim]Root:[/dim] [white]{resolved}[/white]\n"
                f"[dim]Threshold:[/dim] {threshold_mb} MiB   "
                f"[dim]Workers:[/dim] {workers or 'auto'}   "
                f"[dim]Stale:[/dim] {stale_days}d   "
                f"[dim]Dedupe:[/dim] {dedupe_label}",
                border_style="red" if force else "cyan",
            )
        )
        console.print()

    # ------------------------------------------------------------------
    # Phase 1 — Disk scan.
    # ------------------------------------------------------------------
    rules = build_default_rules(large_file_threshold_bytes=threshold_bytes)
    scanner = DiskScanner(root=resolved, rules=rules, max_workers=workers,
                          large_file_threshold_bytes=threshold_bytes)

    artifact_results: list[ScanResult] = []
    start_time = time.perf_counter()

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(bar_width=30),
        MofNCompleteColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
        disable=(output != OutputMode.TABLE),
    )

    with progress:
        task = progress.add_task("Scanning…", total=None)
        for result in scanner.scan():
            artifact_results.append(result)
            progress.advance(task)
            progress.update(
                task,
                description=f"Scanning…  [dim]{len(artifact_results)} found[/dim]",
            )

    scan_elapsed = time.perf_counter() - start_time

    # ------------------------------------------------------------------
    # Phase 2 — Stale-days filter.
    # ------------------------------------------------------------------
    if stale_days > 0:
        pre_count = len(artifact_results)
        artifact_results = _apply_stale_filter(artifact_results, stale_days)
        if output == OutputMode.TABLE and (pre_count - len(artifact_results)) > 0:
            console.print(
                f"[dim]Stale filter:[/dim] dropped {pre_count - len(artifact_results)} "
                f"recently-active artifacts ({pre_count} → {len(artifact_results)})\n"
            )

    # Sort by size descending — most impactful first.
    artifact_results.sort(key=lambda r: r.size_bytes, reverse=True)

    # ------------------------------------------------------------------
    # Phase 3 — Duplicate detection (optional).
    # ------------------------------------------------------------------
    dedupe_groups: list[DuplicateGroup] = []

    if find_duplicates:
        # Build a ScanResult list from the raw file corpus.
        # The corpus is (path, size_bytes, last_modified) tuples collected
        # by scanner.py during traversal.
        corpus_results: list[ScanResult] = [
            ScanResult(
                path=file_path,
                size_bytes=size_bytes,
                category=Category.UNKNOWN,   # Category resolved later if duplicate
                last_accessed=0.0,           # Not needed by DuplicateDetector
                last_modified=last_modified,
            )
            for file_path, size_bytes, last_modified in scanner.file_corpus
        ]

        if output == OutputMode.TABLE:
            console.print(
                f"[dim]Running deduplication on {len(corpus_results):,} files…[/dim]"
            )

        dedupe_progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold cyan]{task.description}"),
            BarColumn(bar_width=30),
            TimeElapsedColumn(),
            console=console,
            transient=True,
            disable=(output != OutputMode.TABLE),
        )

        with dedupe_progress:
            d_task = dedupe_progress.add_task("Deduplicating…", total=None)
            detector = DuplicateDetector(max_workers=workers or None)

            for group in detector.find_duplicates(corpus_results):
                # Apply the chosen strategy to determine keeper and deletions.
                group.apply_strategy(strategy)
                dedupe_groups.append(group)
                dedupe_progress.advance(d_task)
                dedupe_progress.update(
                    d_task,
                    description=f"Deduplicating…  [dim]{len(dedupe_groups)} groups[/dim]",
                )

        if output == OutputMode.TABLE and dedupe_groups:
            total_dup_reclaimable = sum(g.total_reclaimable_bytes for g in dedupe_groups)
            total_dup_reclaimable_str = (
                f"{round(total_dup_reclaimable / 1024**3, 2)} GB"
                if total_dup_reclaimable >= 1024**3
                else f"{round(total_dup_reclaimable / 1024**2, 2)} MB"
            )
            console.print(
                f"[dim]Found[/dim] [bold cyan]{len(dedupe_groups)}[/bold cyan] "
                f"[dim]duplicate groups  ([/dim][bold]{total_dup_reclaimable_str}[/bold]"
                f"[dim] reclaimable)\n[/dim]"
            )

    total_elapsed = time.perf_counter() - start_time

    # ------------------------------------------------------------------
    # Output.
    # ------------------------------------------------------------------

    # --- JSON mode ---
    if output == OutputMode.JSON:
        _emit_json(
            artifact_results,
            dedupe_groups if find_duplicates else None,
        )
        if force:
            err_console.print(
                "[bold yellow]Note:[/bold yellow] --force is ignored in --output json mode."
            )
        return

    # --- TABLE mode ---
    if artifact_results:
        console.print(_build_results_table(artifact_results, is_dry_run))
        console.print()

    if dedupe_groups:
        console.print(_build_dedupe_table(dedupe_groups, is_dry_run))
        console.print()

    if not artifact_results and not dedupe_groups:
        console.print("[bold green]✓ Nothing to report.[/bold green] No artifacts found.")
        return

    summary = scanner.build_summary(artifact_results)
    console.print(_build_summary_panel(summary, total_elapsed, is_dry_run, stale_days, dedupe_groups))

    if verbose:
        console.print()
        console.print("[bold]Active detection rules:[/bold]")
        for rule in rules:
            label, colour = _CATEGORY_STYLE.get(rule.category, ("?", "dim"))
            console.print(f"  [{colour}]•[/{colour}]  {rule.description}")

    # ------------------------------------------------------------------
    # Phase 4 — Force deletions.
    # ------------------------------------------------------------------
    if not force:
        return

    console.print()

    # Determine what we're about to delete.
    has_artifacts = bool(artifact_results)
    has_dupes = bool(dedupe_groups and any(g.files_to_delete for g in dedupe_groups))

    if not has_artifacts and not has_dupes:
        console.print("[yellow]Nothing to delete.[/yellow]")
        return

    total_delete_count = len(artifact_results) + sum(
        len(g.files_to_delete) for g in dedupe_groups
    )
    console.print(
        Panel(
            f"[bold red]⚡ --force is active.[/bold red]\n"
            f"Targeting [bold]{total_delete_count}[/bold] items for deletion.\n"
            f"[dim]A staging manifest will be written before any deletion.[/dim]",
            border_style="red",
            expand=False,
        )
    )

    confirmed = typer.confirm(
        f"\nPermanently delete {total_delete_count} items? This cannot be undone.",
        default=False,
    )
    if not confirmed:
        console.print("[yellow]Aborted.[/yellow] No files were modified.")
        raise typer.Exit(code=0)

    console.print()
    engine = ActionEngine(staging_dir=Path.cwd())

    # Build a unified progress bar for the deletion phase.
    del_progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold red]{task.description}"),
        BarColumn(bar_width=30),
        MofNCompleteColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    )

    with del_progress:
        del_task = del_progress.add_task("Deleting…", total=total_delete_count)

        def _cb(item: ManifestItem) -> None:
            icon = "[green]✓[/green]" if item.status == ItemStatus.DELETED else "[red]✗[/red]"
            del_progress.advance(del_task)
            del_progress.update(
                del_task,
                description=f"Deleting… {icon} [dim]{Path(item.path).name[:40]}[/dim]",
            )

        engine.progress_callback = _cb

        # Delete regular artifacts.
        if has_artifacts:
            try:
                artifact_report = engine.execute(artifact_results)
            except RuntimeError as exc:
                err_console.print(f"\n[bold red]Fatal:[/bold red] {exc}")
                raise typer.Exit(code=1)
        else:
            from remediator import RemediationReport
            artifact_report = RemediationReport(staging_path=Path.cwd() / "refactor_staging.json")

        # Delete duplicate losers.
        dedupe_report = None
        if has_dupes:
            try:
                dedupe_report = engine.execute_dedupe_groups(dedupe_groups)
            except RuntimeError as exc:
                err_console.print(f"\n[bold red]Fatal (dedupe):[/bold red] {exc}")
                raise typer.Exit(code=1)

    console.print()
    console.print(_build_remediation_panel(artifact_report))

    if dedupe_report:
        console.print()
        console.print(_build_remediation_panel(dedupe_report))

    if artifact_report.total_failed or (dedupe_report and dedupe_report.total_failed):
        raise typer.Exit(code=2)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app()
