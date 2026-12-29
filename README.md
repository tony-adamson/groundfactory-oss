# Groundfactory

[![CI](https://github.com/tony-adamson/groundfactory-oss/actions/workflows/ci.yml/badge.svg)](https://github.com/tony-adamson/groundfactory-oss/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Groundfactory (`gf`)** is a deterministic, "glass-box" autonomous software factory CLI. Instead of putting an LLM in charge of orchestration, `gf` uses a thin Python runner + append-only SQLite ledger to drive isolated `git worktree` builds, enforce deterministic checks and opposite-family read-only reviews, and merge verified changes directly into your development branch (`dev`, never `main`/`master`).

- **1 runtime dependency** (`pyyaml`) — zero background daemons, queues, or web servers.
- **Fail-closed by construction** — enforced by 5 SQLite triggers, tree-immutability snapshots, and strict critic verdict parsing.
- **Built for external orchestrators** — works interactively from a terminal, from desktop/cloud agents, or in parallel across multiple repositories via `--detach`, `--notify`, and `gf wait`.

---

## Pipeline Overview

```mermaid
flowchart LR
    P["plan.md (planf3) + conversation / GRILL / SOLUTION"] --> SR["spec_review (no-tools, opposite family)"]
    SR -->|PASS| WT["Isolated git worktree"]
    SR -->|FAIL| BLK["BLOCKED + notify / gf wait"]
    WT --> B["Builder (fresh session per attempt + negative memory)"]
    B --> O["Oracle (check_cmd + optional groundwork check + test-diff guard)"]
    O -->|PASS| C["Read-only Critic (opposite family, BLOCKING | CHECKED)"]
    O -->|FAIL| B
    C -->|VERDICT: PASS| M["Merge --no-ff into base_branch"]
    C -->|VERDICT: FAIL| B
    M --> A["Optional epic_audit (full diff) -> auto repair phase"]
    A --> N["Proactive callback (--notify) & gf wait exit"]
```

---

## Key Engineering Invariants

1. **SQLite-enforced merge gates (`src/groundfactory/ledger.py`)**:
   - `runs` is append-only (SQLite trigger blocks `UPDATE`/`DELETE`).
   - A task cannot transition to `merged` unless matching `builder`, `oracle`, and (for class `M`/`L`) opposite-family `critic` `pass` records exist for the exact `merged_sha`, with the latest critic verdict being `pass`.
2. **Pre-implementation `spec_review` (`src/groundfactory/gates.py`, `runner.py`)**:
   - Before phase 1 writes any code, an independent model with zero repo tools traces every binding owner decision from planning artifacts (`conversation`, `BRIEF.md`, `GRILL.md`, `SOLUTION.md`) to the imported phase tickets (`TRACE: source:line -> tickets:N`). Dropped constraints or invented requirements block execution immediately.
3. **Counter-checked opposite-family critic (`src/groundfactory/gates.py`)**:
   - Critics run read-only from a different model family than the builder and are verified against a `snapshot_tree_state` hash (any file modification fails the review).
   - Every blocker must include an in-checkout counter-check (`BLOCKING: path:line issue | CHECKED: path:line result`). `NON_BLOCKING` notes are stripped from retry negative memory and audit repair tickets so advisory nits never trigger churn.
   - Touching critical/security paths (`*.rules`, or paths declared under `Critical paths` / `Security paths` in `AGENTS.md`/`CLAUDE.md`) or diff risk traits (`money`, `access`, `pii`) automatically escalates class `S` tasks to an opposite-family critic.
4. **Fresh retry sessions with negative memory**:
   - Retry attempts (`attempt > 1`) start in a clean session with the current diff and confirmed failure summaries rather than compacting a poisoned context window.
5. **Proactive callbacks + blocking wait (`src/groundfactory/notify.py`)**:
   - Push callbacks (`--notify auto|none|agy|codex:<thread_id>|webhook:<url>|cmd:<shell_cmd>`) notify the caller on completion or blocker without ever failing a completed run if delivery errors.
   - `gf wait <ID> [--epic] [--timeout N] --json` lets cloud/external orchestrators block cleanly on SQLite state (exit `0` = merged, `1` = blocked, `124` = timeout).

---

## Prerequisites & Drivers

- **Required**: Python 3.12+, [`uv`](https://docs.astral.sh/uv/), `git`, and a running **Rex** terminal server (`rex` in `PATH`, `/Applications/Rex.app`, or `defaults.rex_bin` in `roster.yaml`).
- **Supported model CLI drivers** (bring your own locally authenticated CLIs):
  - `freehand` — OpenAI/multi-model coding CLI
  - `pi` — multi-provider CLI (`deepseek`, etc.)
  - `claude` — Claude CLI wrapper (`~/bin/claude` or `defaults.claude_bin`)
- **Optional**:
  - `groundwork check` (deterministic lint/type/complexity/cycle checker, toggleable per project via `groundwork_check: true|false`)
  - `gh` CLI (for `gf pr`)
  - `codex` CLI (for `--notify codex:<thread_id>` local thread resume)

---

## Installation

```sh
git clone https://github.com/tony-adamson/groundfactory-oss.git
cd groundfactory-oss
uv sync
mkdir -p ~/.groundfactory
cp -n roster.example.yaml ~/.groundfactory/roster.yaml
uv run gf --help
```

Edit `~/.groundfactory/roster.yaml` to configure your local project paths, contours, and model profiles. **Never put API keys or tokens in `roster.yaml` or task specs.**

---

## Minimal `planf3` Plan Example

`gf plan` imports Markdown plans split by `### Phase N — Title` headings:

```markdown
# Feature: Export CSV

Shared context and constraints inherited by all phases.

### Phase 1 — Add CSV serializer
**check_cmd**: uv run pytest tests/test_csv.py
**estimate**: 2 files, ~80 net LOC

Implement `export_csv(rows)` with UTF-8 BOM and formula-injection escaping.

### Phase 2 — Wire CLI flag `--csv`
**check_cmd**: uv run pytest
**estimate**: 2 files, ~60 net LOC

Add `--csv` flag to `report` command and cover empty/unicode inputs in tests.
```

*(See [docs/factory-plan-skill.md](docs/factory-plan-skill.md) for a complete planning-workshop skill template, currently written in Russian.)*

---

## Usage

```sh
repo=/absolute/path/to/your-repo

# 1. Single task
task=$(uv run gf add --repo "$repo" --title 'Validate empty input' \
  --spec-file task.md --check 'uv run pytest' --class M)
uv run gf run "$task" --notify auto

# 2. Phased epic with conversation trace for spec_review
uv run gf plan plan.md --repo "$repo" --conversation dialogue.jsonl \
  --check 'uv run pytest' --json
uv run gf run <epic_id> --epic --audit --detach --notify auto --json

# 3. Launch multiple independent repositories in parallel
uv run gf run <epic_id_1> <epic_id_2> --epic --audit --detach --json

# 4. Block until completion or blocker (for cloud/external orchestrators)
uv run gf wait <epic_id> --epic --timeout 300 --json

# 5. Inspect state, retry with a decision, and clean up old worktrees
uv run gf status --running
uv run gf report <epic_id> --epic --json
uv run gf run <epic_id> --epic --audit --retry --note 'Keep legacy fallback for v1 clients'
uv run gf gc --dry-run

# 6. Open a PR from dev to main (requires gh auth)
uv run gf pr "$repo" --title 'Feature ready for review'
```

**Exit codes**: `0` = merged/success, `1` = blocked task or operational failure, `2` = invalid arguments/config, `124` = `gf wait` timeout.

---

## Architecture Map

| Module | Responsibility |
| --- | --- |
| `src/groundfactory/cli.py` | CLI subcommands (`add`, `plan`, `run`, `wait`, `status`, `report`, `pr`, `intake`, `gc`) |
| `src/groundfactory/runner.py` | Worktree lifecycle, retry loop, `spec_review`, `epic_audit`, merge, GC |
| `src/groundfactory/gates.py` | `planf3` parser, oracle runner, `snapshot_tree_state`, critic & `spec_review` prompts/verdicts |
| `src/groundfactory/ledger.py` | SQLite WAL ledger, append-only `runs`, `plan_sources`, 5 enforcement triggers |
| `src/groundfactory/drivers.py` | Uniform driver adapters (`freehand`, `pi`, `claude`) + secret redaction |
| `src/groundfactory/notify.py` | Proactive callback adapters (`auto`, `agy`, `codex:`, `webhook:`, `cmd:`) & `gf wait` |
| `src/groundfactory/config.py` | Central `roster.yaml` loader, contour isolation, protected branch validation |
| `src/groundfactory/intake.py` | Persistent planning-workshop sessions (`BRIEF.md`, `GRILL.md`, `SOLUTION.md`, `dialogue.jsonl`) |
| `src/groundfactory/rex.py` | Rex terminal server client and wrapped command execution |
| `evals/critic_bench.py` | 6-case seeded-bug & clean-change calibration harness for critic profiles |

---

## Testing & Critic Calibration

```sh
uv run pytest -q -m "not live_rex"                   # offline deterministic suite
uv run pytest -m live_rex                            # live Rex integration test
PYTHONPATH=src uv run python evals/critic_bench.py --dry-run
```

## Guarantees, Limits & Workflows

- **[INVARIANTS.md](INVARIANTS.md)** — 11 machine-enforced invariants (SQLite triggers, tree immutability, risk-trait escalation, secret redaction).
- **[LIMITS.md](LIMITS.md)** — honest local security and operational boundaries.
- **[llms.txt](llms.txt)** — compact index for AI agents inspecting this repository.
- **[docs/hunt-skill.md](docs/hunt-skill.md)** — measure-first optimization & audit workflow ("Hunts") on isolated worktrees.

## License

MIT — see [LICENSE](LICENSE).
