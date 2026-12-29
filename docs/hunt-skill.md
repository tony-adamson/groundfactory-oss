---
name: hunt
description: >-
  Measure-first optimization and audit workflow for already working codebooks ("Hunts"):
  speed, cost, slop/dead code, flaky/useless tests, failure modes/chaos, and UI polish.
  Use when asked to speed up, cut cost, clean up AI slop, audit failure modes, or polish
  existing working code — NOT for new features or single reported bugs.
---

# Hunt (Measure -> Disprove -> Fix One-by-One -> Re-measure)

New features go through `factory-plan` + `groundfactory`. A **Hunt** targets code that already works but is slow, expensive, bloated, or fragile.

## Hunt Types

| Trigger | Hunt | What to measure |
| --- | --- | --- |
| "slow", "make it faster", "10x" | `speed` | p50 / p95 latency on real-sized data (median of 3 runs) |
| "too expensive", "high API/LLM bill" | `cost` | tokens / external calls / cost per request |
| "AI slop", "too much code", "simplify" | `slop` | net LOC, dead code, cyclomatic complexity, redundant layers |
| "slow/useless tests" | `tests` | suite duration, mocked-only tests that pass on broken code |
| "what if dependency fails?", "chaos" | `chaos` | timeout behavior, partial failure, resource leaks, retry idempotency |
| "UI jumps", "polish screen" | `screen` | layout shift, empty/long/worst-case states, keyboard/mobile ergonomics |

## Procedure

1. **Set budget & boundaries**: agree on max time/attempts, target metric, and files/contracts that must not change. Read previous reports in `docs/hunts/` to avoid repeating already-rejected ideas.
2. **Baseline measurement ("before")**: run the target workload 3 times on realistic data and record the median (plus worst-case input: empty, huge, slow/failing dependency). Never optimize without a baseline number.
3. **Collect candidate findings**: list each finding in one line (`file:line`, current cost/symptom, expected win, risk).
4. **Adversarial disprove pass**: have a second read-only agent (or opposite-family critic) try to *disprove* every finding — check callers outside the file, build/config references, and subtle invariants. Drop anything disproved.
5. **Fix one finding at a time via `groundfactory`**:
   - Each surviving finding gets its own isolated task/commit (`gf add --repo <repo> --class M ...` + `gf run <id>`), with a regression test or benchmark check.
   - Never bundle 10 unrelated optimizations into one PR.
6. **Re-measure ("after")**: run the exact same 3-run benchmark yourself. Verify output/behavior equivalence. Revert any change whose measured win is negligible or negative.
7. **Update ranking log (`docs/hunts/<hunt>.md`)**:

| Finding | Before | After | Win | Risk | Status |
| --- | --- | --- | --- | --- | --- |
| N+1 query in partner report | 840 ms | 95 ms | 8.8x | low | merged |
| Cache auth lookup | 120 ms | 112 ms | 1.07x | high (stale perms) | rejected |

8. **Stop rule**: stop when the budget is reached or two consecutive waves yield `< 10%` improvement.

## Escalate to Owner (Never Auto-Merge Without Approval)
Changes touching billing/money, authentication/permissions, data deletion/migrations, external user notifications, or visible UI redesign wait for explicit owner approval before merging to `main`.
