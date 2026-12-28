# Groundfactory

`gf` is a deterministic autonomous software factory CLI. It executes single tasks and phased `planf3` epics in isolated git worktrees, shows live progress in Rex terminal tabs, enforces deterministic checks and opposite-family read-only code review, and records append-only history in `~/.groundfactory/factory.db`.

Verified changes merge directly into the target base branch (usually `dev`), never into protected branches (`main` / `master`).

## Key Features

- **Isolated worktree execution**: each phase runs in its own git worktree with automatic cleanup and `gf gc`.
- **Pre-implementation `spec_review`**: traces owner decisions from planning conversation / `BRIEF.md` / `GRILL.md` / `SOLUTION.md` to imported phases before writing code.
- **Deterministic oracle + opposite-family critic**: runs project checks and optional `groundwork check`, followed by a read-only critic from a different model family that must counter-check blockers in the checkout before failing a phase.
- **Full-epic audit (`--audit`)**: reviews the combined diff across all phases and automatically appends a repair phase on confirmed blockers.
- **Multi-project batch launches**: `gf run ID1 ID2 --detach` starts independent repositories in parallel.
- **Proactive callbacks & blocking wait**: `--notify auto|none|agy|codex:<id>|webhook:<url>|cmd:<cmd>` and `gf wait <ID> [--epic] [--timeout N] --json`.
- **Supported drivers**: `freehand`, `pi`, `claude`.

## Installation (macOS)

```sh
uv sync
mkdir -p ~/.groundfactory
cp -n roster.example.yaml ~/.groundfactory/roster.yaml
uv run gf --help
```

Configure project paths, contours, and model profiles in `~/.groundfactory/roster.yaml`. Do not store API tokens or secrets in `roster.yaml` or task specs.

## Usage

```sh
repo=/absolute/path/to/project

# Single task
task=$(uv run gf add --repo "$repo" --title 'Validate empty input' \
  --spec-file task.md --check 'uv run pytest' --class M)
uv run gf run "$task" --notify auto

# Phased plan (planf3) with optional conversation trace for spec_review
uv run gf plan plan.md --repo "$repo" --conversation dialogue.jsonl --check 'uv run pytest' --json
uv run gf run <epic_id> --epic --audit --detach --notify auto --json

# Wait for completion or blocker (useful for external/cloud orchestrators)
uv run gf wait <epic_id> --epic --timeout 300 --json

# Inspect status, reports, and clean up old merged worktrees
uv run gf status --running
uv run gf report <epic_id> --epic --json
uv run gf gc --dry-run

# Open a pull request from dev to main (requires gh auth)
uv run gf pr "$repo" --title 'Ready for review'
```

Exit codes: `0` = success/merged, `1` = blocked task or operational failure, `2` = invalid arguments/config, `124` = `gf wait` timeout.

## Tests & Calibration

```sh
uv run pytest -m "not live"   # offline deterministic suite
uv run pytest -m live_rex     # live Rex integration test
PYTHONPATH=src uv run python evals/critic_bench.py --dry-run
```

## License

MIT — see [LICENSE](LICENSE).
