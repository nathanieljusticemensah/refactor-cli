Refactor ⚡️A High-Performance Storage Optimisation CLI. > Scan a 100,000-file developer tree in seconds. Find node_modules bloat, duplicate ISOs, stale Rust targets, and forgotten Python venvs — then reclaim the space safely.$ refactor ~/projects

 ╭─────────────────────────────────────────────────────────╮
 │ Refactor  |  Storage Optimisation  |  Dry Run           │
 │ Root: /home/user/projects                               │
 │ Threshold: 100 MiB   Workers: auto   Dedupe: off        │
 ╰─────────────────────────────────────────────────────────╯

 ╭──────────────────────── Summary ────────────────────────╮
 │   Node Modules       12 items         4.31 GB           │
 │   Rust Target         3 items         2.17 GB           │
 │   Python Cache       41 items        82.44 MB           │
 │   Python Venv         2 items       340.11 MB           │
 │   Large File          1 items         1.20 GB           │
 │   ──────────────────────────────────────────────        │
 │   TOTAL RECLAIMABLE  59 items         8.09 GB           │
 │                                                         │
 │  ⚠ Dry Run — no files modified. Pass --force to delete. │
 ╰─────────────────────────────────────────────────────────╯
🚀 Quick Start# Install via pip (requires Python 3.10+)
pip install git+[https://github.com/nathanieljusticemensah/refactor-cli.git](https://github.com/nathanieljusticemensah/refactor-cli.git)

# Run a safe Dry Run on your current directory
refactor .

# Scan for duplicates and stale files older than 60 days
refactor ~/Documents --find-duplicates --stale-days 60
🧠 Why Refactor is FasterMost generic disk cleaners rely on os.listdir() or os.walk(), which require two syscalls per file — one to list the name, and one to stat() it for type and size. On a 100,000-file tree, that's 200,000 kernel round-trips.Refactor bypasses this by utilizing os.scandir() (PEP 471), which returns file type and size metadata inline from the kernel's readdir() / FindNextFile() call. Syscall complexity drops from O(2N) → O(N). This 50% reduction in kernel-mode transitions yields 7–50× measured speedups on Windows and substantial gains on macOS and Linux.Furthermore, a chunked ThreadPoolExecutor dispatches directory batches to multiple worker threads. File I/O releases the Python GIL, allowing threads to genuinely run in parallel to saturate NVMe SSDs and network filesystems.🛠 Features1. Developer Artifact TaxonomyRefactor identifies build artifacts by content signature, not just directory name. A target/ directory only matches if a Cargo.toml sits beside it. A node_modules/ only matches if package.json is present. This eliminates the false positives that plague generic disk cleaners.CategoryDetection SignatureTypical SizeNode ModulesDir named node_modules + sibling package.json200 MB – 2 GBRust TargetDir named target + sibling Cargo.toml500 MB – 5 GBPython VenvAny dir containing pyvenv.cfg100–500 MBPython CacheAny dir named __pycache__10–200 MBGo Cache~/.cache/go-build or ~/go/pkg/mod500 MB – 3 GBGradle Cache.gradle/ with caches/ subdirectory1–10 GBMaven Reporepository/ inside .m2/1–5 GBLarge FileAny single file exceeding configurable thresholdUser-defined2. Three-Pass Deduplication EngineFinding duplicates naïvely by hashing every file requires reading the entire corpus from disk. Refactor's 3-pass pipeline makes massive deduplication practical:Pass 1 (Size Grouping): O(N), zero disk reads. Files are bucketed by exact byte count. Unique sizes are immediately discarded. Eliminates 90–95% of candidates.Pass 2 (Partial Hash): O(M × 1 KiB). For size-collisions, only the first 1,024 bytes are read and SHA-256 hashed. This differentiates files that share a size but differ in content. Eliminates 80–90% of survivors.Pass 3 (Full Hash): O(K × file_size). Files surviving both filters are fully hashed in 64 KiB chunks. Memory usage remains flat at max_workers × 64 KiB regardless of file size.💡 The Math in Action: Scanning 50,000 files averaging 500 MB each.Naïve approach: 25,000 GB of disk reads.Refactor Pass 1: 0 bytes read.Refactor Pass 2: 2.4 MB read.Refactor Pass 3: 100 GB read.Total: 100 GB vs 25,000 GB (~250× faster).3. Cold Storage AnalysisEvaluate artifacts against the --stale-days flag. If both st_atime (last accessed) and st_mtime (last modified) are older than the threshold, the item is flagged. This conjunction is intentionally conservative to bypass Linux relatime inaccuracies.💻 UsageDry Run (Default — Safe to run anywhere)# Scan for all artifact types under ~/projects
refactor ~/projects

# Flag manual files larger than 500 MiB (default is 100 MiB)
refactor ~/projects --threshold 500

# Only show artifacts untouched for 90+ days
refactor ~/projects --stale-days 90

# Find duplicate files using the 3-pass pipeline
refactor ~/projects --find-duplicates
Deleting Artifacts# Preview everything that would be deleted, then delete it
refactor ~/projects --force

# Combine: Delete stale artifacts AND duplicates in one pass
refactor ~/projects --stale-days 90 --find-duplicates --force
CI/CD Integration# JSON output — safe for piping, no Rich markup
refactor /workspace --output json | jq '.artifacts | length'
🛡 Safety GuaranteesDry Run by DefaultEvery invocation is a no-op unless --force is explicitly passed. Refactor scans, classifies, and reports — it never modifies the filesystem unless commanded.The Staging ManifestBefore Refactor deletes a single byte, it writes a complete JSON undo-log (refactor_staging.json) of everything it intends to remove. If writing this file fails (full disk, permissions, etc.), the engine aborts immediately and no files are touched.Failure IsolationIf a single file cannot be deleted (e.g., a locked handle on Windows or SIP-protected path on macOS), Refactor logs the error and continues to the next item. A single failure never aborts the run, and the manifest records each item's outcome independently.🏗 Architecturerefactor/
├── main.py        — CLI entry point (Typer + Rich). Pure orchestrator.
├── scanner.py     — Concurrent disk traversal via os.scandir() batching.
├── rules.py       — Detection taxonomy.
├── dedupe.py      — Three-pass duplicate detection engine.
├── remediator.py  — Filesystem mutation (the ONLY module that deletes files).
├── models.py      — Shared data models.
└── tests/         — 90+ passing Pytest suites with strict I/O mocking.
Encapsulation Contract: scanner.py never hashes. dedupe.py never deletes. remediator.py never scans. main.py calls public APIs only.📝 LicenseMIT License — see the LICENSE file for details.
