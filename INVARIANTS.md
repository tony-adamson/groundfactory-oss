# Invariants

Core guarantees enforced by `groundfactory` in code and SQLite triggers.

| # | Invariant | Enforced by | Failure mode prevented |
| --- | --- | --- | --- |
| I1 | `runs` history is append-only (`UPDATE` and `DELETE` fail) | SQLite triggers `runs_no_update`, `runs_no_delete` in `ledger.py` | Tampering with past attempts, costs, or verdicts |
| I2 | A task cannot be marked `merged` without passing `builder`, `oracle`, and (for `M`/`L`) opposite-family `critic` on the exact `merged_sha` | SQLite trigger `tasks_merged_requires_passes` in `ledger.py` | Merging unverified, stale, or self-reviewed code |
| I3 | Critic must belong to a different model family than the builder | `config.validate_task_config()` + SQLite trigger | Same-family blind spots approving their own bugs |
| I4 | Protected branches (`main`, `master`, plus per-project `skip_merge`) are never merge targets | `config.validate_task_config()` | Unattended merges straight into production branches |
| I5 | Contours (`personal` vs `work`) cannot mix profiles or GitHub identities | `config.validate_task_config()` + `_remote_env()` | Cross-contour credential/account leakage |
| I6 | Pre-implementation `spec_review` verifies owner decisions before phase 1 runs | `runner._Run.review_spec()` + `gates.parse_spec_verdict()` | Dropped constraints, weakened requirements, or invented scope |
| I7 | Read-only critics/auditors cannot modify the repository tree | `gates.snapshot_tree_state()` before/after critic & `epic_audit` | Reviewer silently editing files or weakening tests |
| I8 | Blockers require an in-checkout counter-check (`BLOCKING: path:line ... \| CHECKED: path:line ...`); `NON_BLOCKING` notes are stripped from retries | `gates.parse_critic_verdict()`, `gates.critic_blockers()` | False-positive churn and speculative rewrites |
| I9 | Class `S` tasks touching critical paths (`*.rules`, `Critical paths`) or risk traits (`money`, `access`, `pii`) escalate to an opposite-family critic | `gates.detect_critical_paths()`, `gates.detect_risk_traits()`, `runner._Run._review_profile()` | "Small edit" bypassing review on billing, auth, or personal data |
| I10 | Secrets matching sensitive env vars are redacted before persisting logs, summaries, or notifications | `drivers.redact_secrets()` | API keys or tokens leaking into SQLite, reports, or callbacks |
| I11 | Notification delivery failures never fail or roll back a completed run | `notify.emit_run_result()` | Webhook/CLI outage turning a verified merge into an error |
