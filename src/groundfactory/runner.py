"""Run one claimed task to a SHA accepted by its configured gates."""

import fcntl
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from groundfactory import gates
from groundfactory.config import (
    ConfigError,
    ProfileConfig,
    RosterConfig,
    resolve_project,
    validate_task_config,
)
from groundfactory.drivers import Driver, DriverResult, redact_secrets
from groundfactory.fileio import read_bounded
from groundfactory.ledger import Ledger, TaskRecord
from groundfactory.rex import RexClient


def _progress(message: str) -> None:
    print(f'[{time.strftime("%H:%M:%S")}] {redact_secrets(message)}', file=sys.stderr, flush=True)


def _outcome_progress(outcome: 'RunOutcome') -> str:
    sha = f' ({outcome.verified_sha[:8]})' if outcome.verified_sha else ''
    return f'{outcome.task_id[:6]} -> {outcome.status}{sha}'


class TaskLockedError(RuntimeError):
    """Another runner already owns this task."""


@contextmanager
def task_lock(locks_dir: Path, task_id: str) -> Iterator[None]:
    if Path(task_id).name != task_id or task_id in ('', '.', '..'):
        raise ValueError('Invalid task id')
    locks_dir.mkdir(parents=True, exist_ok=True)
    with (locks_dir / f'task_{task_id}.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TaskLockedError(f'Task already running: {task_id}') from exc
        yield


@contextmanager
def repo_lock(locks_dir: Path, repo_path: Path, *, wait: bool = True) -> Iterator[None]:
    key = hashlib.sha256(os.fsencode(repo_path.resolve())).hexdigest()
    locks_dir.mkdir(parents=True, exist_ok=True)
    with (locks_dir / f'repo_{key}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass(frozen=True)
class RunOutcome:
    status: Literal['merged', 'blocked']
    task_id: str
    verified_sha: str | None
    blocked_reason: str | None
    warnings: list[str]


@dataclass(frozen=True)
class RunnerDeps:
    ledger: Ledger
    roster: RosterConfig
    rex: RexClient
    driver_factory: Callable[[str], Driver]
    base_dir: Path


class _Blocked(Exception):
    def __init__(self, reason: str, *, cleared: bool = False):
        super().__init__(reason)
        self.cleared = cleared


def _git(cwd: Path, *args: str, env=None) -> bytes:
    return subprocess.run(['git', *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                          check=True, timeout=60, env=env).stdout


def _sha(tree: Path, ref: str = 'HEAD') -> str:
    return _git(tree, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode().strip()


_IGNORED = [f':(glob)**/{name}{suffix}' for name in gates.IGNORED_PATHS for suffix in ('', '/**')]
_PATHS = ['.', *(s.replace(':(glob)', ':(exclude,glob)') for s in _IGNORED)]


def _is_ancestor(repo, head, current):
    try:
        _git(repo, 'merge-base', '--is-ancestor', head, current)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return False
    return True


def _commit(tree: Path, message: str) -> str:
    # A worker may already have staged a cache. Excluding it from add alone is insufficient.
    _git(tree, 'reset', '-q', 'HEAD', '--', *_IGNORED)
    _git(tree, 'add', '-A', '--', *_PATHS)
    if _git(tree, 'diff', '--cached', '--name-only', '-z'):
        _git(tree, 'commit', '-m', message)
    return _sha(tree)


def _save_partial(tree: Path, start: str, destination: Path) -> None:
    # A private index includes newly created files without staging anything for the owner.
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ | {'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
        _git(tree, 'read-tree', start, env=env)
        _git(tree, 'add', '-A', '--', *_PATHS, env=env)
        patch = _git(tree, 'diff', '--cached', '--binary', start, '--', *_PATHS, env=env)
    if patch:
        destination.write_bytes(patch)


def _rollback(tree: Path, start: str) -> None:
    _git(tree, 'reset', '--mixed', start)
    if _git(tree, 'ls-files', '-z', '--', *_PATHS):
        _git(tree, 'restore', '--worktree', '--', *_PATHS)
    _git(tree, 'clean', '-fd', '--', *_PATHS)


def _invoke(deps, profile, role, prompt, cwd, directory, session, label, attempt, timeout, **window):
    inp, out, err, rc = [directory / n for n in ('prompt', 'stdout', 'stderr', 'exit.rc')]
    inp.write_text(redact_secrets(prompt))
    out.touch()
    driver = deps.driver_factory(profile.driver)
    sid = driver.prepare_session(profile, cwd, directory)
    cmd = driver.build_command(profile, role, cwd, session_id=sid, attempt=attempt, log_dir=directory)
    run = deps.rex.run_in_window(session, label, cwd, cmd, prompt_file=inp,
        stdout_file=out, stderr_file=err, rc_file=rc, timeout_sec=timeout,
        **window)
    result = driver.parse_result(out, err, run.exit_code if run.exit_code is not None else 1, profile.model)
    if run.timed_out or run.wrapper_crashed:
        kind = 'timeout' if run.timed_out else 'wrapper_crash'
        result = replace(result, ok=False, error_kind=kind, text=kind)
    return result, out


def _check_owner(repo, tree, branch):
    common = ('rev-parse', '--path-format=absolute', '--git-common-dir')
    if (tree.resolve() != tree or not (tree / '.git').is_file() or
            _git(tree, 'symbolic-ref', 'HEAD').decode().strip() != 'refs/heads/' + branch or
            _git(tree, *common) != _git(repo, *common) or
            Path(os.fsdecode(_git(tree, 'rev-parse', '--show-toplevel')).strip()) != tree):
        raise ValueError(f'Unexpected task worktree: {tree}')


def _remove_tree(repo, tree, branch, head, merge_tree=None):
    _check_owner(repo, tree, branch)
    if _sha(tree) != head:
        raise ValueError(f'HEAD changed: {tree}')
    _git(tree, 'clean', '-fdx', '--', *_IGNORED)
    status = _git(tree, 'status', '--porcelain', '--ignored', '-uall')
    if status or _sha(tree) != head:
        raise ValueError(f'Inspect {tree}: ' + (status.decode(errors='replace').strip() or 'HEAD changed'))
    _git(repo, 'worktree', 'remove', str(tree))
    if merge_tree is None:
        # Ancestry was proved on base_branch, not the owner's current checkout.
        _git(repo, 'update-ref', '-d', 'refs/heads/' + branch, head)
    else:
        _git(merge_tree, 'branch', '-d', branch)


def _require_clean(repo):
    if _git(repo, 'status', '--porcelain', '-uall', '--', *_PATHS):
        raise _Blocked('main_repo_dirty')


class _Run:
    def __init__(self, deps: RunnerDeps, task: TaskRecord, session: str, mark: int):
        self.deps, self.task, self.session, self.mark = deps, task, session, mark
        self.repo = Path(task.repo_path).resolve()
        self.project = resolve_project(deps.roster, self.repo)
        self.tree = deps.base_dir.resolve() / 'worktrees' / self.repo.name / task.id
        self.logs = deps.base_dir / 'logs' / task.id
        self.logs.mkdir(parents=True, exist_ok=True)
        self.scratch = self.tree.parent
        self.level3 = self.project.level3 and task.task_class == 'L'
        self.window = task.rex_window_id
        self.attempt = 0
        self.base = ''

    def _base_verified(self, wt: Path) -> bool:
        passed = [r for r in self.deps.ledger.list_runs(self.task.id) if r.outcome == 'pass']
        base_runs = [r for r in passed if r.role == 'base_check']
        if any(r.head_sha == self.base for r in base_runs):
            return True
        if base_runs and any(r.role == 'merge_resolve' for r in passed):
            _git(wt, 'merge-base', '--is-ancestor', self.base, 'HEAD')
            return True
        return False

    def _reuse_base(self, branch):
        wt, t = self.tree, self.task
        if Path(t.worktree_path) != wt or not t.base_sha:
            raise ValueError('Unexpected task worktree')
        _check_owner(self.repo, wt, branch)
        self.base = t.base_sha
        return self._base_verified(wt)

    def _reject_base(self, branch, links):
        wt = self.tree
        with repo_lock(self.deps.base_dir / 'locks', self.repo):
            for link in links:
                if link.is_symlink() and link.resolve() == (self.repo / link.name).resolve():
                    link.unlink()
            _git(wt, 'clean', '-fdx', '--', *_IGNORED)
            if _sha(wt) != self.base or _git(wt, 'status', '--porcelain', '--ignored'):
                raise _Blocked('base_branch_red')  # preserve unexpected check artifacts
            _git(self.repo, 'worktree', 'remove', str(wt))
            _git(self.repo, 'update-ref', '-d', 'refs/heads/' + branch, self.base)
        raise _Blocked('base_branch_red', cleared=True)

    def prepare(self):
        t, wt = self.task, self.tree
        branch = 'gf/' + t.id
        with repo_lock(self.deps.base_dir / 'locks', self.repo):
            if t.worktree_path and wt.exists():
                if self._reuse_base(branch):
                    return
            else:
                self.base = _sha(self.repo, 'refs/heads/' + t.base_branch)
                wt.parent.mkdir(parents=True, exist_ok=True)
                _git(self.repo, 'worktree', 'add', '-b', branch, str(wt), self.base)
                self.deps.ledger.update_runtime(t.id, worktree_path=str(wt), base_sha=self.base)
        links = gates.symlink_project_deps(self.repo, wt)
        if _sha(wt) != self.base or _git(wt, 'status', '--porcelain', '--', *_PATHS):
            raise _Blocked('base_branch_red')
        result = gates.run_check_cmd(self.project.check_cmd or t.check_cmd, wt, self.project.check_timeout_sec)
        self.gate_record('base_check', self.base, [result])
        if not result.passed:
            self._reject_base(branch, links)

    def record(self, role, sha, outcome, summary, log, **metadata):
        self.deps.ledger.record_run(task_id=self.task.id, attempt=self.attempt, role=role, head_sha=sha,
            outcome=outcome, summary=redact_secrets(summary), log_path=str(log),
            log_sha256=hashlib.sha256(log.read_bytes()).hexdigest(), **metadata)

    def directory(self, role):
        return Path(tempfile.mkdtemp(prefix=f'{self.attempt}_{role}_', dir=self.logs))

    def gate_record(self, role, sha, checks):
        summary = '\n'.join(filter(None, (text for c in checks for text in (c.summary, c.output))))
        log = self.directory(role) / 'report.log'
        summary = redact_secrets(summary)
        log.write_text(summary)
        if len(summary) > 8192:
            marker = '\n[gate summary truncated]\n'
            half = (8192 - len(marker)) // 2
            summary = summary[:half] + marker + summary[-half:]
        outcome = 'pass' if all(c.passed for c in checks) else 'fail'
        self.record(role, sha, outcome, summary, log)
        _progress(f'{self.task.id[:6]} att={self.attempt} {role} -> {outcome}')
        return summary

    def _window_created(self, wid: str) -> None:
        self.window = wid
        self.deps.ledger.update_runtime(self.task.id, rex_window_id=wid)

    def check_pending(self):
        pending = self.logs / '.pending-turn'
        try:
            path = read_bounded(pending, 8192)
        except FileNotFoundError:
            return
        if not Path(os.fsdecode(path).rstrip('\n')).is_file():
            raise _Blocked('previous_turn_unconfirmed')
        pending.unlink()

    def invoke(self, profile: ProfileConfig, role: str, prompt: str, cwd: Path):
        directory = self.directory(role)
        short_title = ' '.join(self.task.title.split())[:28]
        label = f'{self.task.id[:6]} {role} · {short_title}' if short_title else f'{self.task.id[:6]} {role}'
        self.check_pending()
        pending = self.logs / '.pending-turn'
        rc = directory.absolute() / 'exit.rc'
        pending.write_bytes(os.fsencode(rc))
        _progress(f'{self.task.id[:6]} att={self.attempt} {role} ({profile.name}) started...')
        try:
            result = _invoke(deps=self.deps, profile=profile, role=role, prompt=prompt, cwd=cwd, directory=directory,
                             session=self.session, label=label, attempt=self.attempt, timeout=self.project.timeout_sec,
                             prev_window_id=self.window, on_window_created=self._window_created)
        finally:
            if rc.is_file():
                pending.unlink()
        self.check_pending()
        return result

    def finish_llm(self, role, profile, sha, result: DriverResult, log, outcome, summary):
        recorded = outcome if result.ok else ('timeout' if result.error_kind == 'timeout' else 'error')
        self.record(role, sha, recorded,
            summary, log, driver=profile.driver, model=result.model or profile.model, model_family=profile.family,
            session_id=result.session_id, cost_usd=result.cost_usd)
        _progress(f'{self.task.id[:6]} att={self.attempt} {role} -> {recorded}')
        if self.deps.ledger.sum_cost_since(self.task.id, self.mark) > self.project.cost_cap_usd:
            raise _Blocked('budget_exceeded')
        if role != 'critic' and result.error_kind == 'quota':
            raise _Blocked('provider_quota_exhausted')
        if role != 'critic' and result.error_kind == 'model_mismatch':
            raise _Blocked('model_mismatch')

    def _builder_feedback(self):
        feedback = []
        for r in self.deps.ledger.get_negative_memory(self.task.id):
            if r.role == 'spec_review':
                continue
            summary = r.summary
            if r.role in ('critic', 'epic_audit'):
                if r.outcome != 'fail':
                    continue
                summary = gates.critic_blockers(summary)
                if not summary:
                    summary = 'Legacy review: inspect the original report before fixing confirmed blockers only.'
            feedback.append(f'Attempt {r.attempt} {r.role}: {summary}')
        return feedback

    def builder_prompt(self, profile, start, note):
        t = self.task
        sections = [t.spec_text, 'Check: ' + t.check_cmd]
        if t.task_class in ('M', 'L'):
            sections.append('Set explicit timeouts and limits on external I/O, and clean up resources.\n'
                            'Avoid dead or unused methods; keep groundwork check at zero warnings (blocking: 0).')
        agents = self.repo / 'AGENTS.md'
        if profile.driver == 'freehand' and agents.is_file():
            sections.append(agents.read_text())
        if note:
            sections.append(note)
        if self.attempt > 1:
            sections.append(_git(self.tree, 'diff', self.base, start, '--', *_PATHS).decode(errors='replace'))
            sections.extend(self._builder_feedback())
        return '\n\n'.join(sections)

    def build(self, profile, start, note, another):
        prompt = self.builder_prompt(profile, start, note)
        result, log = self.invoke(profile, 'builder', prompt, self.tree)
        sha = start
        if result.ok:
            sha = _commit(self.tree, f'gf({self.task.id}): attempt {self.attempt}')
        else:
            _save_partial(self.tree, start, self.logs / f'aborted_attempt_{self.attempt}.diff')
        self.finish_llm('builder', profile, sha, result, log, 'pass', result.text)
        if not result.ok and another:
            self.check_pending()
            _rollback(self.tree, start)
        return sha, None if result.ok else result.error_kind or 'builder_error'

    def oracle(self, start, head):
        t, wt, timeout = self.task, self.tree, self.project.check_timeout_sec
        checks = [gates.GateResult(False, 'no_new_changes', '')] if head == start else [
            gates.run_check_cmd(t.check_cmd, wt, timeout), gates.check_test_facts(wt, self.base, head, t.spec_text),
            gates.run_groundwork_check(wt, self.base, head, enabled=self.project.groundwork_check is not False,
                                      timeout_sec=timeout)]
        if self.level3 and all(c.passed for c in checks):
            checks.append(gates.run_red_first(self.repo, wt, self.base, head, t.check_cmd, timeout, self.scratch))
        summary = self.gate_record('oracle', head, checks)
        if any(c.infra_error for c in checks):
            return summary, 'oracle_tool_error'
        return summary, None if all(c.passed for c in checks) else 'oracle_failed'

    def critic_step(self, profile, head, prompt):
        before = gates.snapshot_tree_state(self.tree)
        result, log = self.invoke(profile, 'critic', prompt, self.tree)
        modified = before != gates.snapshot_tree_state(self.tree)
        verdict = gates.parse_critic_verdict(result.text) if result.ok else None
        self.finish_llm('critic', profile, head, result, log, 'error' if modified or not verdict else verdict,
                        'critic_modified_tree' if modified else result.text)
        if modified:
            raise _Blocked('critic_modified_tree')
        return result, verdict

    def review(self, builder, profile, head, summary):
        diff, stat = gates.filter_lockfiles_from_diff(self.tree, self.base, head)
        prompt = gates.build_critic_prompt(self.task.spec_text, self.task.estimate_text, diff, stat, summary,
            critical_paths=gates.detect_critical_paths(self.tree, self.base, head),
            risk_traits=gates.detect_diff_traits(diff))
        for reviewer in _reviewers(self.deps.roster, builder, profile):
            for _ in range(2):
                result, verdict = self.critic_step(reviewer, head, prompt)
                if verdict:
                    return None if verdict == 'pass' else 'critic_rejected'
                last_error = result.error_kind or ('critic_no_verdict' if result.ok else 'critic_error')
                if last_error in ('quota', 'model_mismatch'):
                    if last_error == 'quota':
                        last_error = 'provider_quota_exhausted'
                    break
            if result.ok:
                break
        raise _Blocked(last_error)

    def sabotage(self, profile, head):
        prompt = gates.build_sabotage_prompt(self.tree, self.base, head)
        with gates._detached(self.tree, head, self.scratch) as copy:
            result, log = self.invoke(profile, 'sabotage', prompt, copy)
        diagnostic = (gates.run_sabotage_mutations(self.tree, result.text, self.task.check_cmd,
                      self.project.check_timeout_sec, self.scratch) if result.ok else gates.GateResult(False, result.text, ''))
        self.finish_llm('sabotage', profile, head, result, log, 'pass' if diagnostic.passed else 'fail', diagnostic.summary)

    def _can_resume_review(self):
        reasons = {'critic_no_verdict', 'critic_error', 'timeout', 'invalid_output',
                   'provider_quota_exhausted', 'model_mismatch'}
        orphaned = self.task.status == 'running' and self.task.blocked_reason is None
        return orphaned or self.task.blocked_reason in reasons

    def _retry_summary(self, start):
        if not self._can_resume_review():
            return None
        runs = [r for r in self.deps.ledger.list_runs(self.task.id) if r.head_sha == start]
        if any(r.role == 'critic' and r.outcome == 'fail' for r in runs):
            return None
        return next((r.summary for r in reversed(runs) if r.role == 'oracle' and r.outcome == 'pass'), None)

    def _candidate(self, builder, critic, local, start, note):
        if local == 1 and critic and start != self.base:
            summary = self._retry_summary(start)
            if summary is not None:
                return start, summary, None
        head, reason = self.build(builder, start, note, local < self.project.max_attempts)
        if reason:
            return head, None, reason
        summary, reason = self.oracle(start if self.attempt > 1 else self.base, head)
        return head, summary, reason

    def _needs_escalation(self, head):
        return bool(gates.detect_critical_paths(self.tree, self.base, head)
                    or gates.detect_risk_traits(self.tree, self.base, head))

    def _review_profile(self, builder, critic, head):
        if critic is not None or not builder.opposite:
            return critic
        opposite = self.deps.roster.profiles.get(builder.opposite)
        if opposite and opposite.family != builder.family and self._needs_escalation(head):
            return opposite
        return None

    def _reviewed(self, latest, critic):
        # Match the ledger's merge trigger: a stale pass cannot authorize a merge.
        return latest.get('oracle') == 'pass' and (critic is None or latest.get('critic') == 'pass')

    def _finish(self, head, builder, critic, latest):
        if self.level3 and latest.get('sabotage') != 'pass':
            self.sabotage(critic, head)
        try:
            return self.finalize(head, builder, critic)
        except subprocess.SubprocessError as exc:
            raise _Blocked('merge_conflict') from exc

    def review_spec(self, builder, critic):
        ledger = self.deps.ledger
        sources = ledger.plan_sources(self.task.id)
        if sources is None or any(r.role == 'spec_review' and r.outcome == 'pass'
                                  for r in ledger.list_runs(self.task.id)):
            return
        profile = critic or self.deps.roster.profiles.get(builder.opposite)
        if not profile or profile.family == builder.family or profile.contour != self.task.contour:
            raise _Blocked('spec_review_no_independent_profile')
        self._run_spec_review(profile, sources)

    def _run_spec_review(self, profile, sources):
        tasks = self.deps.ledger.list_tasks(epic_id=self.task.epic_id)
        prompt, scope, counts = gates.spec_review_prompt(sources, tasks)
        head = _sha(self.repo, 'refs/heads/' + self.task.base_branch)
        _progress(scope)
        for _ in range(2):
            with tempfile.TemporaryDirectory(prefix='gf-spec-') as scratch:
                result, log = self.invoke(profile, 'spec_review', prompt, Path(scratch))
            verdict = gates.parse_spec_verdict(result.text, counts) if result.ok else None
            self.finish_llm('spec_review', profile, head, result, log, verdict or 'error', scope + '\n' + result.text)
            if verdict == 'pass':
                return
            if verdict == 'fail':
                raise _Blocked('spec_review_rejected')
        raise _Blocked('spec_review_incomplete')

    def _latest_outcomes(self, head):
        return {r.role: r.outcome for r in self.deps.ledger.list_runs(self.task.id) if r.head_sha == head}

    def execute(self, builder, critic, note):
        self.check_pending()
        _require_clean(self.repo)
        if self.task.epic_id and not self.task.depends_on:
            self.review_spec(builder, critic)
        self.prepare()
        for local in range(1, self.project.max_attempts + 1):
            self.attempt = self.deps.ledger.next_attempt(self.task.id)
            start = _sha(self.tree)
            reviewer = critic
            if local == 1 and start != self.base:
                reviewer = self._review_profile(builder, critic, start)
                latest = self._latest_outcomes(start)
                if self._reviewed(latest, reviewer):
                    return self._finish(start, builder, reviewer, latest)
            head, summary, reason = self._candidate(builder, reviewer, local, start, note)
            if reason:
                continue
            reviewer = self._review_profile(builder, critic, head)
            if reviewer:
                reason = self.review(builder, reviewer, head, summary)
            if not reason:
                return self._finish(head, builder, reviewer, {})
        raise _Blocked(reason)

    def sync(self, current, head, builder, critic):
        try:
            output = _git(self.tree, 'merge', '--no-edit', '--no-overwrite-ignore', current)
        except subprocess.CalledProcessError:
            if not _git(self.tree, 'ls-files', '-u'):
                raise _Blocked('merge_conflict')
            head = self.resolve_conflict(current, head, builder)
        else:
            head = _sha(self.tree)
            log = self.directory('merge_resolve') / 'merge.log'
            log.write_text(redact_secrets(output.decode(errors='replace')))
            self.record('merge_resolve', head, 'pass', 'clean merge with dev', log,
                        driver=None, model=None, model_family=builder.family, cost_usd=0.0)
        self.base = current
        self.deps.ledger.update_runtime(self.task.id, base_sha=current)
        summary, reason = self.oracle(current, head)
        critic = self._review_profile(builder, critic, head)
        if reason or (critic and self.review(builder, critic, head, summary)):
            raise _Blocked('merge_conflict')
        return head

    def resolve_conflict(self, current, previous, builder):
        result, log = self.invoke(builder, 'merge_resolve',
            f'Resolve the merge conflicts with {current}, preserving this task: {self.task.spec_text}', self.tree)
        resolved = False
        if result.ok:
            try:
                if _sha(self.tree) == previous and _sha(self.tree, 'MERGE_HEAD') == current:
                    _git(self.tree, 'add', '-A', '--', *_PATHS)
                    _git(self.tree, 'diff', '--cached', '--check')
                    _git(self.tree, 'commit', '--no-edit')
                for parent in (current, previous):
                    _git(self.tree, 'merge-base', '--is-ancestor', parent, 'HEAD')
                resolved = True
            except subprocess.CalledProcessError:
                pass
        head = _sha(self.tree)
        self.finish_llm('merge_resolve', builder, head, result, log, 'pass' if resolved else 'fail', result.text)
        if not resolved:
            raise _Blocked('merge_conflict')
        return head

    def finalize(self, head, builder, critic):
        for synced in (False, True):
            with repo_lock(self.deps.base_dir / 'locks', self.repo):
                branch = 'gf/' + self.task.id
                if (_sha(self.tree) != head or _sha(self.repo, 'refs/heads/' + branch) != head or
                    _git(self.tree, 'status', '--porcelain', '-uall', '--', *_PATHS)):
                    raise _Blocked('merge_conflict')
                current = _sha(self.repo, 'refs/heads/' + self.task.base_branch)
                if current == self.base:
                    return self.integrate(branch, head)
                if _is_ancestor(self.repo, head, current):
                    return self.integrate(branch, head, recovered=True)
                if synced:
                    raise _Blocked('merge_conflict')
            head = self.sync(current, head, builder, critic)

    def merge_tree(self):
        try:
            active = _git(self.repo, 'symbolic-ref', '--short', '-q', 'HEAD').decode().strip()
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            active = None
        if active == self.task.base_branch:
            _require_clean(self.repo)
            return self.repo
        tree = self.tree.with_name('_merge_' + self.task.id)
        _git(self.repo, 'worktree', 'add', str(tree), self.task.base_branch)
        return tree

    def cleanup(self, merge_tree, branch, head):
        _remove_tree(self.repo, self.tree, branch, head, merge_tree)
        self.deps.ledger.update_runtime(self.task.id, worktree_path=None)

    def merge_verified(self, merge_tree, head):
        _git(merge_tree, 'merge-base', '--is-ancestor', self.base, head)
        if _sha(merge_tree) != self.base:
            raise _Blocked('merge_conflict')
        _git(merge_tree, 'merge', '--no-ff', '--no-edit', '--no-overwrite-ignore', head)

    def integrate(self, branch: str, head: str, *, recovered=False) -> RunOutcome:
        warnings: list[str] = []

        def warn(message):
            message = redact_secrets(message)
            warnings.append(message)
            print(message, file=sys.stderr)
            with (self.logs / 'warnings.log').open('a') as log:
                print(message, file=log)

        merge_tree = self.repo if recovered else self.merge_tree()
        try:
            if not recovered:
                self.merge_verified(merge_tree, head)
            self.deps.ledger.mark_merged(self.task.id, head)
            if self.project.auto_push:
                try:
                    env = _remote_env(merge_tree, self.deps.roster, self.task.contour)
                    _git(merge_tree, 'push', 'origin', self.task.base_branch, env=env)
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    warn(f'auto_push failed: {exc}')
            try:
                self.cleanup(None if recovered else merge_tree, branch, head)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                warn(f'Manual cleanup required: {exc}')
        finally:
            if merge_tree != self.repo:
                try:
                    _git(self.repo, 'worktree', 'remove', str(merge_tree))
                except (OSError, subprocess.SubprocessError) as exc:
                    warn(f'Manual cleanup required: {exc}')
        return RunOutcome('merged', self.task.id, head, None, warnings)


def _profiles(t, deps):
    return validate_task_config(deps.roster, repo_path=Path(t.repo_path), contour=t.contour,
        base_branch=t.base_branch, task_class=t.task_class, builder_name=t.builder_profile, critic_name=t.critic_profile)


def _check_dependency(task, ledger):
    if task.depends_on:
        parent = ledger.get_task(task.depends_on)
        if parent is None or parent.status != 'merged':
            raise ValueError(f'Dependency not merged: {task.depends_on}')


def _release_window(deps, task, run, outcome):
    window = run.window if run else task.rex_window_id
    if not window:
        return
    try:
        if outcome and outcome.status == 'blocked' and run.project.keep_blocked_windows:
            deps.rex.rename_window(window, f'[BLOCKED] {task.id}')
            return
        deps.rex.close_window(window)
        deps.ledger.update_runtime(task.id, rex_window_id=None)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        warning = redact_secrets(f'Window cleanup failed: {exc}')
        _progress(warning)
        if outcome:
            outcome.warnings.append(warning)


def run_task(task_id: str, deps: RunnerDeps, *, retry: bool = False, note: str | None = None) -> RunOutcome:
    with task_lock(deps.base_dir / 'locks', task_id):
        t = deps.ledger.get_task(task_id)
        if t is None:
            raise ValueError(f'Unknown task: {task_id}')
        _check_dependency(t, deps.ledger)
        builder, critic = _profiles(t, deps)
        session = deps.rex.ensure_session()
        mark = deps.ledger.claim_task(task_id, retry=retry)
        _progress(f'{task_id[:6]} start: {" ".join(redact_secrets(t.title).split())[:60]}')
        run = outcome = None
        try:
            run = _Run(deps, t, session, mark)
            outcome = run.execute(builder, critic, note)
            _progress(_outcome_progress(outcome))
            return outcome
        except _Blocked as exc:
            deps.ledger.mark_blocked(task_id, str(exc), clear_worktree=exc.cleared)
            _progress(f'{task_id[:6]} -> blocked ({exc})')
            outcome = RunOutcome('blocked', task_id, None, str(exc), [])
            return outcome
        except Exception as exc:
            current = deps.ledger.get_task(task_id)
            if current and current.status != 'merged':
                deps.ledger.mark_blocked(task_id, f'internal_error: {type(exc).__name__}')
            raise
        finally:
            _release_window(deps, t, run, outcome)


def validate_audit(tasks):
    if len({t.repo_path for t in tasks}) > 1:
        raise ConfigError('Epic audit is only supported for single-repository epics')


def run_epic(epic_id: str, deps: RunnerDeps, *, retry: bool = False, note: str | None = None,
             audit: bool = False) -> list[RunOutcome]:
    tasks = deps.ledger.list_tasks(epic_id=epic_id)
    if not tasks:
        raise ValueError(f'Unknown epic: {epic_id}')
    if audit:
        validate_audit(tasks)
    outcomes = []
    for task in tasks:
        if task.status == 'merged':
            continue
        if task.status == 'blocked' and not retry:
            outcomes.append(RunOutcome('blocked', task.id, None, task.blocked_reason, []))
            break
        outcome = run_task(task.id, deps, retry=retry and task.status != 'ready', note=note)
        outcomes.append(outcome)
        if outcome.status == 'blocked':
            break
    if audit:
        outcomes.extend(_audit_epic(epic_id, deps))
    return outcomes


def _reviewers(roster, builder, primary):
    yield primary
    name = roster.contours[builder.contour].fallback_critic
    if name and name != primary.name:
        fallback = roster.profiles[name]
        if fallback.family != builder.family:
            yield fallback


_AUDIT_ERRORS = (OSError, ValueError, LookupError, TypeError, RuntimeError, subprocess.SubprocessError)


def _audit_failure(profile, directory, exc):
    reason = redact_secrets(str(exc))
    kind = 'timeout' if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else reason
    log = directory / 'audit_error'
    log.write_text(reason + '\n')
    return DriverResult(False, None, profile.model, reason, None, kind), log


def _audit_attempt(deps, profile, prompt, logs, attempt, timeout, repo, head):
    directory = Path(tempfile.mkdtemp(prefix=f'{attempt}_epic_audit_', dir=logs))
    windows = []
    try:
        with gates._detached(repo, head, logs) as cwd:
            gates.symlink_project_deps(repo, cwd)
            before = gates.snapshot_tree_state(cwd)
            _progress(f'{logs.name} att={attempt} epic_audit ({profile.name}) started...')
            try:
                result, log = _invoke(deps, profile, 'epic_audit', prompt, cwd, directory, deps.rex.ensure_session(),
                                      logs.name + ' epic_audit', attempt, timeout, on_window_created=windows.append)
            except _AUDIT_ERRORS as exc:
                result, log = _audit_failure(profile, directory, exc)
            finally:
                for window in windows:
                    deps.rex.close_window(window)
            if before != gates.snapshot_tree_state(cwd):
                result = replace(result, ok=False, text='critic_modified_tree', error_kind='critic_modified_tree')
            return result, log
    except _AUDIT_ERRORS as exc:
        return _audit_failure(profile, directory, exc)


def _audit_reason(result):
    reason = result.error_kind or ('critic_no_verdict' if result.ok else 'critic_error')
    return 'provider_quota_exhausted' if reason == 'quota' else reason


def _audit_verdict(deps, profile, prompt, logs, timeout, repo, head, task_id):
    logs.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        attempt = deps.ledger.next_attempt(task_id)
        result, log = _audit_attempt(deps, profile, prompt, logs, attempt, timeout, repo, head)
        verdict = gates.parse_critic_verdict(result.text) if result.ok else None
        deps.ledger.record_run(task_id=task_id, attempt=attempt, role='epic_audit', head_sha=head,
            outcome=verdict or ('timeout' if result.error_kind == 'timeout' else 'error'),
            summary=redact_secrets(result.text), log_path=str(log), log_sha256=hashlib.sha256(log.read_bytes()).hexdigest(),
            driver=profile.driver, model=result.model or profile.model, model_family=profile.family,
            session_id=result.session_id, cost_usd=result.cost_usd)
        if result.error_kind == 'critic_modified_tree':
            raise _Blocked('critic_modified_tree')
        if verdict:
            return verdict, redact_secrets(result.text), True
        reason = _audit_reason(result)
        if result.error_kind in ('quota', 'model_mismatch'):
            return None, reason, False
    return None, reason, result.ok


def _review_epic(tasks, deps, epic_id):
    last, base = tasks[-1], tasks[0].base_sha
    repo = Path(last.repo_path)
    builder, critic = _profiles(last, deps)
    auditor = deps.roster.contours[last.contour].epic_auditor
    critic = deps.roster.profiles[auditor] if auditor else critic
    if not critic or not base:
        return 'skip', ''
    try:
        head = _sha(repo, 'refs/heads/' + last.base_branch)
        if head == base:
            return 'skip', ''
        prompt = gates.build_epic_critic_prompt([t.spec_text for t in tasks], repo, base, head)
        logs = deps.base_dir / 'logs' / f'epic_{epic_id}'
        timeout = resolve_project(deps.roster, repo).timeout_sec
        for profile in _reviewers(deps.roster, builder, critic):
            verdict, details, ok = _audit_verdict(deps, profile, prompt, logs, timeout, repo, head, last.id)
            if verdict or ok:
                break
        return verdict, details
    except (_Blocked, OSError, subprocess.SubprocessError) as exc:
        return None, redact_secrets(str(exc))


def _audit_epic(epic_id, deps):
    title = f'Epic audit fixes ({epic_id[:6]})'
    with task_lock(deps.base_dir / 'locks', 'epic_' + epic_id):
        tasks = deps.ledger.list_tasks(epic_id=epic_id)
        if len(tasks) < 2 or any(t.status != 'merged' or t.title == title for t in tasks):
            return []
        last = tasks[-1]
        if any(r.role == 'epic_audit' and r.outcome == 'pass' for r in deps.ledger.list_runs(last.id)):
            return []
        verdict, details = _review_epic(tasks, deps, epic_id)
        if verdict in ('pass', 'skip'):
            return []
        if verdict is None:
            return [RunOutcome('blocked', f'epic_audit:{epic_id}', None, details, [])]
        fix = deps.ledger.add_task(title=title, spec_text='Fix only these epic audit blockers:\n' + gates.critic_blockers(details),
            epic_id=epic_id, depends_on=last.id, repo_path=last.repo_path, base_branch=last.base_branch,
            contour=last.contour, task_class=last.task_class, check_cmd=last.check_cmd,
            builder_profile=last.builder_profile, critic_profile=last.critic_profile)
    return [run_task(fix.id, deps)]


def _gh(repo, env, timeout, *args):
    try:
        return subprocess.run(['gh', *args], cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              check=True, text=True, timeout=timeout).stdout.strip()
    except subprocess.CalledProcessError as exc:
        detail = redact_secrets((exc.stderr or '').strip(), env)[:4096]
        raise RuntimeError(f'gh {args[0]} {args[1]} failed ({exc.returncode}): {detail}') from None


def _remote_env(repo, roster, contour):
    env = os.environ | {'GIT_TERMINAL_PROMPT': '0', 'GH_PROMPT_DISABLED': '1'}
    if contour and (user := roster.contours[contour].gh_user):
        env.pop('GH_TOKEN', None)
        env.pop('GITHUB_TOKEN', None)
        env['GH_TOKEN'] = _gh(repo, env, 15, 'auth', 'token', '--user', user)
    return env


def create_main_pr(repo_path: Path, roster: RosterConfig, *, base: str = 'main', head: str = 'dev',
                   title: str | None = None) -> str:
    project = resolve_project(roster, repo_path)
    env = _remote_env(repo_path, roster, project.contour)
    refs = ('--base', base, '--head', head)
    url = _gh(repo_path, env, 30, 'pr', 'list', *refs, '--state', 'open', '--json', 'url', '--jq', '.[0].url // empty')
    return url or _gh(repo_path, env, 30, 'pr', 'create', *refs, '--title', title or f'{head} → {base}', '--body', '')


def _gc_tree(task, home, dry_run):
    repo = Path(task.repo_path).resolve()
    tree = home.resolve() / 'worktrees' / repo.name / task.id
    if Path(task.worktree_path) != tree or tree.resolve() != tree:
        raise ValueError('Unexpected worktree path')
    with repo_lock(home / 'locks', repo, wait=False):
        try:
            tree.lstat()
        except FileNotFoundError:
            return  # Only the ledger pointer remains.
        branch = 'gf/' + task.id
        _check_owner(repo, tree, branch)
        head = _sha(tree)
        base = _sha(repo, 'refs/heads/' + task.base_branch)
        if head != task.merged_sha or not _is_ancestor(repo, head, base):
            raise ValueError('Unexpected or unmerged commits')
        if _git(tree, '--no-optional-locks', 'status', '--porcelain', '--ignored', '-uall', '--', *_PATHS):
            raise ValueError('Worktree has local modifications')
        if not dry_run:
            _remove_tree(repo, tree, branch, head)


def _gc_resources(task, ledger, home, rex_client, dry_run):
    rows = []
    for field in ('worktree_path', 'rex_window_id'):
        value = getattr(task, field)
        if not value:
            continue
        action = 'would clean' if dry_run else 'cleaned'
        try:
            if field == 'worktree_path':
                _gc_tree(task, home, dry_run)
            elif not dry_run:
                rex = rex_client()
                if rex.select_session():
                    rex.close_window(value)
            if not dry_run:
                ledger.update_runtime(task.id, **{field: None})
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            action = f'skipped: {exc}'
        rows.append({'task_id': task.id, 'resource': field, 'value': value, 'action': action})
    return rows


def collect_merged(ledger: Ledger, home: Path, rex_client: Callable[[], RexClient], *, dry_run: bool):
    rows = []
    for candidate in ledger.list_tasks(status='merged'):
        if not (candidate.worktree_path or candidate.rex_window_id):
            continue
        try:
            with task_lock(home / 'locks', candidate.id):
                task = ledger.get_task(candidate.id)
                if task and task.status == 'merged':
                    rows.extend(_gc_resources(task, ledger, home, rex_client, dry_run))
        except TaskLockedError as exc:
            rows.append({'task_id': candidate.id, 'resource': 'task', 'value': '', 'action': f'skipped: {exc}'})
    return rows
