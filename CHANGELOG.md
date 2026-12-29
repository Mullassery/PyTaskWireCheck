# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `family/_paif.py`, the shared PAIF writer, is kept here and copied by `family/sync.py`
  like the tool list; `--check` reports any tool whose copy differs. The shared files are
  written so ruff and black leave them unchanged at any line length the tools use.

### Changed
- **Breaking:** graph errors (cycle, missing dependency, unknown task) exit `2`, not `3`, so exit
  codes match the other gate tools: `0` pass, `1` policy violation, `2` no verdict, `130`
  interrupted.
- **Breaking:** `assure` exits `2` and prints `INCOMPLETE` when a tool failed without a usable
  report or an input was missing or broken. It used to exit `1` or pass. An empty inbox also
  exits `2`.

### Fixed
- A `fail_fast` run that stops on a failed task exits `1`, not `130`.
- `history` reports a broken configuration instead of falling back to the current directory.
- An unexpected crash or a closed output pipe exits `2`.

## [0.4.0] - 2026-12-14

### Added
- `pytaskwirecheck family [--json] [--inbox DIR] [--no-probe]`: which tools of the Data Pipeline
  Reliability & Quality family are installed (versions, what each covers, and any found on
  `PATH` that cannot run), which pipeline phases none of them covers, and each tool's newest
  report in the findings inbox. Every PAIF report carries the same view under
  `provenance.family` (`PAIF_FAMILY=0` leaves it out).
- The family's tool list (`family/registry.json`) and the shared module that reads it
  (`family/_family.py`); `python family/sync.py [--check]` copies both into every tool's
  checkout. `assure` reports carry `provenance.family`, and reading a PAIF document keeps
  another tool's `provenance.family` instead of dropping it.
- PAIF 1.0 (`schemas/paif-1.0.schema.json`) and `pytaskwirecheck assure`: `run` runs the family's
  tools as tasks, `collect` merges their PAIF reports and the findings inbox (`--inbox`,
  `--max-age`, `--expect`), then gates, dedupes and writes JSON, SARIF and HTML.
- Findings are ranked fix-first: severity, then PyBlastRadius's impact on their resource; each
  row says why. Severity is never changed.
- `docs/family/ownership.md`: the sixteen tools, the pipeline phase each covers, who owns each
  capability, how each hands over findings, and the overlaps found and how each is resolved.

### Fixed
- The inbox kept one report per tool and scope, so one command's report replaced another's
  (PyAPICheck's `diff` hid its `discover` findings). Reports are now kept per tool, command and
  scope.

## [0.3.1] - 2026-12-10

### Fixed

- The Docker image works: it ran `python -m taskwire`, a module that does not exist, so containers failed at start. It is now a CLI image (`docker run --rm -v "$PWD:/work" pytaskwirecheck run`), and `python -m pytaskwirecheck` works.
- Removed `.env.example`: none of its settings (HOST, PORT, DATABASE_URL, LOG_LEVEL) are read by PyTaskWireCheck.
- Remaining uses of the old name TaskWire now say PyTaskWireCheck.

## [0.3.0] - 2026-10-19

### Added
- `run --changed [--since REV]`: select tasks whose declared inputs match files
  changed since the Git revision, plus all dependents. No matches is a clean
  no-op. Tests cover source→dependent propagation and no-match behavior.

## [0.2.0] - 2026-10-19

### Added
- Opt-in shared cache: `cache.remote_url`, `remote_token`, and
  `remote_timeout_seconds`. Entries are pushed/pulled as per-key tar.gz
  archives over HTTP/S. Remote failures are local misses and never change a
  task result. Extraction rejects path traversal, symlinks, and non-file
  members; restored artifacts keep the existing sha256/size verification.

### Added
- `pytaskwirecheck explain TASK --against KEY|latest` diffs the current cache
  fingerprint against a stored entry and reports exactly what changed: inputs
  (added/removed/modified), environment variable names (never values),
  dependencies, command, cwd, runtime, and timeout. JSON output includes a
  structured `diff` object.

## [0.1.2] - 2026-10-18

### Added
- **LRU cache eviction.** The cache is now bounded by `cache.max_entries`
  (default 1000) and `cache.max_bytes` (default 1 GiB); after each commit the
  least-recently-used entries are evicted until both hold (an entry is "used" on a
  restore, not on write). Set either to `0` to disable that bound. New
  `pytaskwirecheck cache evict` command and `cache status` fields for the limits
  (RECHECK-060).

## [0.1.1] - 2026-10-17

### Fixed
- Audit remediation: security hardening, correctness fixes, and lint/CI gates.

## [0.1.0] - 2026-10-12

The first release: a complete, tested horizontal slice.

### Added

- **Configuration** (`pytaskwirecheck.toml`, schema version 1) with strict
  validation: unknown fields, wrong types, out-of-workspace paths, and
  unsupported versions are rejected with actionable locations.
- **Dependency graph**: `depends_on`, cycle and missing-dependency detection,
  topological levels, deterministic ordering, and a planner that reports maximum
  parallelism.
- **Scheduler**: bounded concurrency, `fail_fast` or continue-and-block,
  transitive blocking of dependents, and cancellation of not-started tasks.
- **Process runner**: streaming output, process groups, timeouts, cooperative
  cancellation, and a per-task output budget.
- **Retries**: bounded attempts with fixed or exponential backoff and
  retry-on-exit-code.
- **Content-addressed cache**: sha256 fingerprints over command, inputs,
  dependencies, relevant environment (hashed), and runtime identity; atomic
  commits; integrity-checked restores confined to the workspace root.
- **CLI**: `init`, `validate`, `graph` (text/dot/json), `plan`, `run`, `cache
  status`, `cache clean`, `explain`, and `history`, with stable exit codes.
- **TUI**: an optional live dashboard (`run --tui`) and a plain streaming
  reporter, both non-blocking observers.
- **Persistence**: local run history (SQLite, WAL) and opt-in, best-effort
  webhook notifications.
- **Python API**: `Workflow`, `load_workflow`, `validate`, `plan`, `run`, event
  callbacks, and cooperative cancellation.
- Documentation (`docs/`), CI, and a full test suite (132 tests).

[Unreleased]: ../PyTaskWireCheck/compare/v0.1.0...HEAD
[0.1.0]: ../PyTaskWireCheck/releases/tag/v0.1.0
