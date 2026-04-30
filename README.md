# Refactor — High-Performance Storage Optimisation CLI

> Scan a 100,000-file developer tree in seconds. Find node_modules bloat, duplicate ISOs, stale Rust targets, and forgotten Python venvs — then reclaim the space safely.

```
$ refactor scan ~/projects

  ╭─────────────────────────────────────────────────────────╮
  │  Refactor  |  Storage Optimisation  |  Dry Run          │
  │  Root: /home/user/projects                              │
  │  Threshold: 100 MiB   Workers: auto   Dedupe: off       │
  ╰─────────────────────────────────────────────────────────╯

  ╭──────────────────────────────────────────────────────────────╮
  │ Summary                                                      │
  │   Node Modules       12 items        4.31 GB                │
  │   Rust Target         3 items        2.17 GB                │
  │   Python Cache       41 items       82.44 MB                │
  │   Python Venv         2 items      340.11 MB                │
  │   Large File          1 items        1.20 GB                │
  │   ──────────────────────────────────────────────            │
  │   TOTAL RECLAIMABLE  59 items        8.09 GB                │
  │                                                             │
  │  ⚠  Dry Run — no files modified. Pass --force to delete.   │
  ╰──────────────────────────────────────────────────────────────╯
```

---

## Why Refactor is faster than generic disk cleaners

Most storage tools call `os.listdir()` or `os.walk()`, which require **two syscalls per file** — one to list the name, one to `stat()` it for type and size. On a 100,000-file tree that's 200,000 kernel round-trips.

Refactor uses `os.scandir()` (PEP 471), which returns file type and size metadata **inline** from the kernel's `readdir()` / `FindNextFile()` call. One syscall, one kernel entry, one DirEntry object with everything pre-cached. Syscall complexity drops from **O(2N) → O(N)** — a 50% reduction in kernel-mode transitions, with **7–50× measured speedups on Windows** and substantial gains on macOS and Linux.

On top of that, a `ThreadPoolExecutor` dispatches directory batches to multiple worker threads. File I/O releases the GIL, so threads genuinely run in parallel on NVMe SSDs and network filesystems. Worker count defaults to `cpu_count × 4` to saturate I/O queue depth.

---

## Features

### Developer Artifact Taxonomy

Refactor identifies build artifacts by **content signature**, not just directory name. A `target/` directory only matches if a `Cargo.toml` sits beside it. A `node_modules/` only matches if `package.json` is present. This precision eliminates false positives that plague generic cleaners.

| Category | Signature | Typical Size |
|---|---|---|
| `node_modules` | dir named `node_modules` + sibling `package.json` | 200 MB – 2 GB |
| Rust `target/` | dir named `target` + sibling `Cargo.toml` | 500 MB – 5 GB |
| `__pycache__` | any dir named `__pycache__` | 10–200 MB |
| Python venv | any dir containing `pyvenv.cfg` | 100–500 MB |
| Go cache | `~/.cache/go-build` or `~/go/pkg/mod` | 500 MB – 3 GB |
| Gradle cache | `.gradle/` with `caches/` subdirectory | 1–10 GB |
| Maven repo | `repository/` inside `.m2/` | 1–5 GB |
| Xcode DerivedData | `DerivedData/` under `Library/Developer/Xcode/` (macOS) | 10–30 GB |
| Large File | any single file exceeding configurable threshold | user-defined |
| Duplicate | cryptographic match via 3-pass SHA-256 pipeline | varies |

### Three-Pass Deduplication Engine

Finding duplicates naïvely — hashing every file — reads the entire corpus from disk. On 50,000 files averaging 500 MB each, that's 25 TB of I/O. Refactor's three-pass pipeline makes this practical:

**Pass 1 — Size grouping** `O(N)`, zero disk reads  
Files are bucketed by exact byte count. Any bucket with only one file is discarded immediately. Empirically eliminates 90–95% of candidates with no I/O.

**Pass 2 — Partial hash** `O(M × 1 KiB)`  
For size-collision groups, only the first 1,024 bytes are read and SHA-256'd. This single read() syscall differentiates files that share size but differ in content (e.g. different source files of the same length). Eliminates 80–90% of Pass 1 survivors.

**Pass 3 — Full SHA-256** `O(K × file_size)`, where K ≪ N  
Files surviving both filters are fully hashed in 64 KiB chunks. SHA-256's 2¹²⁸ collision resistance means a match is cryptographically certain identity. Memory usage is bounded at `max_workers × 64 KiB` regardless of file size.

**Worked example:** 50,000 files, 500 MB average, 25 TB total.
- Naïve approach: 25,000 GB of disk reads
- Pass 1: eliminates 47,500 → 2,500 remain. **0 bytes read.**
- Pass 2: 2,500 × 1 KiB = **2.4 MB read.**
- Pass 3: 200 × 500 MB = **100 GB read.**
- **Total: 100 GB vs 25,000 GB — ~250× faster.**

### Cold Storage Analysis

Every artifact is evaluated against `--stale-days`. If both `st_atime` (last accessed) and `st_mtime` (last modified) are older than the threshold, the item is flagged. The conjunction is intentional and conservative — Linux's `relatime` mount option makes `st_atime` unreliable, so both timestamps must be stale before Refactor flags anything.

---

## Installation

```bash
# From PyPI (once published)
pip install refactor-cli

# From source (development mode)
git clone https://github.com/your-org/refactor
cd refactor
pip install -e ".[dev]"
```

After installation, the `refactor` command is available globally:

```bash
refactor scan ~/projects
```

---

## Usage

### Dry Run (default — no files modified)

```bash
# Scan for all artifact types under ~/projects
refactor scan ~/projects

# Flag files larger than 500 MiB (default is 100 MiB)
refactor scan ~/projects --threshold 500

# Only show artifacts untouched for 90+ days
refactor scan ~/projects --stale-days 90

# Find duplicate files using the 3-pass pipeline
refactor scan ~/projects --find-duplicates

# Keep the oldest copy of each duplicate group
refactor scan ~/projects --find-duplicates --dedupe-strategy keep-oldest
```

### Deleting Artifacts

```bash
# Preview everything that would be deleted, then delete it
refactor scan ~/projects --force

# Delete artifacts AND duplicate copies in one pass
refactor scan ~/projects --find-duplicates --force

# Combine: stale artifacts only, with duplicate detection
refactor scan ~/projects --stale-days 90 --find-duplicates --force
```

> **Note:** `--force` prompts for confirmation before deleting anything. It writes `refactor_staging.json` before touching a single file.

### CI/CD Integration

```bash
# JSON output — safe for piping, no Rich markup
refactor scan /workspace --output json | jq '.artifacts | length'

# Check reclaimable space in CI
refactor scan /build --find-duplicates --output json \
  | jq '.duplicate_groups | map(.reclaimable_bytes) | add'
```

JSON output schema:

```json
{
  "artifacts": [
    {
      "path": "/home/user/projects/app/node_modules",
      "size_bytes": 268435456,
      "size_human": "256.0 MB",
      "category": "NODE_MODULES",
      "last_accessed": 1700000000.0,
      "last_modified": 1699000000.0,
      "duplicate_of": null
    }
  ],
  "duplicate_groups": [
    {
      "sha256": "e3b0c44298fc1c149afb...",
      "size_bytes": 1048576,
      "members": [...],
      "file_to_keep": {...},
      "files_to_delete": [...],
      "reclaimable_bytes": 1048576
    }
  ]
}
```

---

## Safety

### The Staging Manifest (`refactor_staging.json`)

Before Refactor deletes a single byte, it writes a complete JSON manifest of everything it intends to remove — paths, sizes, categories, and timestamps. If writing this file fails for any reason (full disk, permissions, etc.), the engine aborts immediately and **no files are touched**.

The manifest is updated after every individual deletion, so if the process is interrupted mid-run, the log reflects exactly what was and wasn't removed. It serves as a human-readable undo record.

Example manifest:

```json
{
  "created_at": "2024-01-15T10:30:00.000000+00:00",
  "tool_version": "1.0.0",
  "total_items": 3,
  "total_bytes_targeted": 2684354560,
  "items": [
    {
      "path": "/home/user/projects/app/node_modules",
      "size_bytes": 268435456,
      "category": "NODE_MODULES",
      "status": "DELETED",
      "staged_at": "2024-01-15T10:30:00.000000+00:00",
      "deleted_at": "2024-01-15T10:30:01.123456+00:00",
      "error": null
    }
  ]
}
```

### Dry Run by Default

Every invocation is a no-op unless `--force` is explicitly passed. Refactor scans, classifies, and reports — it never modifies the filesystem unless you tell it to. This makes it safe to run in CI pipelines, on shared machines, or over SSH without worrying about accidental data loss.

### Failure Isolation

If one file can't be deleted (locked handle on Windows, SIP-protected path on macOS, read-only filesystem), Refactor logs the error and **continues to the next item**. A single failure never aborts the run. The manifest records each item's outcome independently.

---

## Architecture

```
refactor/
├── main.py          — CLI entry point (Typer + Rich). Pure orchestrator.
├── scanner.py       — Concurrent disk traversal via os.scandir() batching.
├── rules.py         — Detection taxonomy (Rule ABC + 9 concrete implementations).
├── dedupe.py        — Three-pass duplicate detection engine.
├── remediator.py    — Filesystem mutation (the ONLY module that deletes files).
├── models.py        — Shared data models (ScanResult, ScanSummary, Category).
└── tests/
    ├── test_rules.py      — 36 unit tests; mock DirEntry, no disk I/O.
    ├── test_dedupe.py     — 25 integration tests; real tiny files via tmp_path.
    └── test_remediator.py — 29 safety tests; mocked shutil/os, real manifests.
```

**Encapsulation contract:** each module has a single, bounded responsibility. `scanner.py` never hashes. `dedupe.py` never deletes. `remediator.py` never scans. `main.py` calls public APIs only — it never reaches into module internals. This makes each module independently testable and reusable.

---

## Running the Tests

```bash
pip install -e ".[dev]"
pytest                    # 90 tests, ~1 second, zero real I/O in the rule tests
pytest -v --tb=short      # verbose output
pytest tests/test_dedupe.py  # just the deduplication suite
```

---

## Requirements

- Python 3.10+
- `typer[all]` ≥ 0.12.0
- `rich` ≥ 13.7.0
- No external binary dependencies

---

## License

MIT — see `LICENSE` for details.
