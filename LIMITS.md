# Limits

`groundfactory` runs on your local machine under your OS user. It is a deterministic verification harness, not a security sandbox. Known boundaries and non-goals:

| Area | What `groundfactory` does NOT prevent | Mitigation |
| --- | --- | --- |
| Local OS privileges | A builder agent runs as your user and can access files outside the worktree if its CLI allows it | Run untrusted repos in a dedicated OS user/container or restrict the driver CLI sandbox |
| Manual commits outside `gf` | Committing or pushing directly to `dev`/`main` bypasses the ledger and triggers | Enable GitHub branch protection and required CI checks on `main` |
| Weak `check_cmd` | If a project's `check_cmd` is `true` or lacks tests, the oracle passes trivially | Provide real unit/integration tests and enable `groundwork_check: true` / `level3: true` |
| Semantic bugs missed by both families | An opposite-family critic reduces correlated errors but cannot guarantee zero logical defects | Review `gf report --epic` and the `dev -> main` PR before releasing |
| Risk-trait keyword gaps | `detect_risk_traits` scans diff tokens for `money`/`access`/`pii`; domain-specific synonyms can slip past | Declare sensitive directories under `Critical paths` in `AGENTS.md`/`CLAUDE.md` |
| Short/unlabeled secrets | `redact_secrets` redacts values (>= 16 chars) from sensitive env vars; short secrets or values printed from `.env` files may survive | Never store production secrets in `.env` inside dev worktrees; rotate immediately if leaked |
| HTTP callback total wall time | `webhook:` / `agy` use socket timeouts (`urllib.request.urlopen`), not a hard wall-clock deadline against trickle responses | Use reliable local/fast endpoints or `cmd:` with process-group timeout |
| Cloud thread push (`--notify codex:`) | `codex queue --resume` only wakes local Codex CLI/Desktop threads, not cloud-hosted Dots threads | Use `gf wait <epic_id> --epic --json` or `--notify cmd:<script>` for cloud orchestrators |
| Single-repo parallelism | Phases inside one epic execute sequentially; parallel batch runs require distinct repositories (`--git-common-dir`) | Split independent services into separate repos or run phases sequentially |
| Data/production rollbacks | `gf` manages git branches and PRs only; it never migrates or rolls back production databases | Keep deploy and migration scripts outside unattended `gf` runs |
