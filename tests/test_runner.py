"""Reviewer failover and isolated epic audit contracts."""

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_runner_loop import git, rejection

from groundfactory import runner
from groundfactory.config import ContourConfig
from groundfactory.drivers import DriverResult

pytest_plugins = ['test_runner_loop']


@pytest.mark.parametrize('fallback', ['alternate', 'b', 'c'])
def test_quota_fallback(setup, fallback):
    scenario, deps, _, _ = setup
    deps.roster.contours['personal'] = ContourConfig('b', fallback_critic=fallback)
    deps.roster.profiles['alternate'] = replace(deps.roster.profiles['c'], name='alternate', family='other', driver='pi')
    steps = [('builder', 'built', 0), ('critic', 'quota', 0)]
    if fallback == 'alternate':
        steps += [('critic', 'timeout', 0), ('critic', 'VERDICT: PASS', 0)]
    outcome = scenario(steps, size='M')
    assert not steps
    if fallback == 'alternate':
        assert outcome.status == 'merged'
        critics = [r for r in deps.ledger.list_runs('t') if r.role == 'critic']
        assert [r.model_family for r in critics] == ['c', 'other', 'other']
    else:
        assert outcome.blocked_reason == 'provider_quota_exhausted'


def _merged_epic(deps, repo, base, head):
    rows = [{'repo_path': str(repo), 'contour': 'personal', 'task_class': 'M', 'title': f'phase {i}',
             'spec_text': 'spec', 'check_cmd': 'true', 'builder_profile': 'b', 'critic_profile': 'c'} for i in (1, 2)]
    epic_id, tasks = deps.ledger.add_epic_tasks(rows)
    for task in tasks:
        deps.ledger.update_runtime(task.id, base_sha=base)
        deps.ledger.record_run(task_id=task.id, attempt=1, role='builder', head_sha=head, outcome='pass',
                               summary='ok', log_path='log', log_sha256='h', model_family='b')
        deps.ledger.record_run(task_id=task.id, attempt=1, role='oracle', head_sha=head, outcome='pass',
                               summary='ok', log_path='log', log_sha256='h')
        deps.ledger.record_run(task_id=task.id, attempt=1, role='critic', head_sha=head, outcome='pass',
                               summary='ok', log_path='log', log_sha256='h', model_family='c')
        deps.ledger.mark_merged(task.id, head)
    return epic_id, tasks[-1]


def _audit_invoker(repo, tamper, names, trees):
    def invoke(deps, profile, role, prompt, cwd, directory, session, label, attempt, timeout, **kwargs):
        names.append(profile.name)
        trees.append(cwd)
        assert role == 'epic_audit' and cwd != repo and (cwd / '.venv').resolve() == repo / '.venv'
        log = directory / 'stdout'
        if tamper:
            (cwd / 'AGENTS.md').unlink()
        elif profile.name == 'b':
            log.write_text('rate limit')
            return DriverResult(False, 'sid', profile.model, 'rate limit', .05, 'quota'), log
        log.write_text('VERDICT: PASS')
        return DriverResult(True, 'sid', profile.model, 'VERDICT: PASS', .25, None), log

    return invoke


@pytest.mark.parametrize('tamper', [False, True])
def test_audit_checkout_and_fallback(setup, monkeypatch, tamper):
    _, deps, _, repo = setup
    base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'commit', '--allow-empty', '-m', 'phase')
    head = git(repo, 'rev-parse', 'HEAD')
    (repo / '.venv').mkdir()
    deps.roster.contours['personal'] = ContourConfig('b', epic_auditor='b', fallback_critic='c')
    epic_id, last = _merged_epic(deps, repo, base, head)
    names, trees = [], []
    monkeypatch.setattr(runner, '_invoke', _audit_invoker(repo, tamper, names, trees))
    outcomes = runner.run_epic(epic_id, deps, audit=True)
    assert not any(tree.exists() for tree in trees) and (repo / 'AGENTS.md').is_file()
    runs = [r for r in deps.ledger.list_runs(last.id) if r.role == 'epic_audit']
    assert [r.attempt for r in runs] == list(range(2, 2 + len(names)))
    final = runs[-1]
    assert final.log_sha256 == hashlib.sha256(Path(final.log_path).read_bytes()).hexdigest()
    assert (final.role, final.session_id, final.cost_usd) == ('epic_audit', 'sid', .25)
    assert [r.outcome for r in runs] == (['error'] if tamper else ['error', 'pass'])
    assert names == (['b'] if tamper else ['b', 'c'])
    assert (outcomes[0].blocked_reason if tamper else outcomes) == ('critic_modified_tree' if tamper else [])


def test_retry_reviewed_head(setup, monkeypatch):
    scenario, deps, _, repo = setup
    dirty = repo / 'unfinished'
    monkeypatch.setattr(runner._Run, 'builder_prompt', lambda *_: dirty.touch() or 'prompt')
    steps = [('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)]
    assert scenario(steps, 'M').blocked_reason == 'main_repo_dirty'
    before = deps.ledger.list_runs('t')
    dirty.unlink()
    assert runner.run_task('t', deps, retry=True).verified_sha == before[-1].head_sha
    assert deps.ledger.list_runs('t') == before


def test_retry_repeats_failed_sabotage(setup, monkeypatch):
    scenario, deps, _, repo = setup
    dirty = repo / 'unfinished'
    monkeypatch.setattr(runner._Run, 'builder_prompt', lambda *_: dirty.touch() or 'prompt')
    steps = [('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0), ('sabotage', 'invalid', 0)]
    assert scenario(steps, 'L').blocked_reason == 'main_repo_dirty'
    failed = deps.ledger.list_runs('t')[-1]
    assert (failed.role, failed.outcome) == ('sabotage', 'fail')
    dirty.unlink()
    steps.append(('sabotage', '[]', 0))
    assert runner.run_task('t', deps, retry=True).verified_sha == failed.head_sha
    assert not steps and deps.ledger.list_runs('t')[-1].outcome == 'pass'


def test_audit_records_error_and_timeout(setup, monkeypatch):
    _, deps, _, repo = setup
    base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'commit', '--allow-empty', '-m', 'phase')
    head = git(repo, 'rev-parse', 'HEAD')
    epic_id, last = _merged_epic(deps, repo, base, head)
    monkeypatch.setattr(runner, '_invoke', Mock(side_effect=[OSError('launch failed'), subprocess.TimeoutExpired('audit', 1)]))
    outcomes = runner.run_epic(epic_id, deps, audit=True)
    assert len(outcomes) == 1 and outcomes[0].status == 'blocked' and outcomes[0].blocked_reason == 'timeout'
    runs = [r for r in deps.ledger.list_runs(last.id) if r.role == 'epic_audit']
    assert [(r.attempt, r.outcome) for r in runs] == [(2, 'error'), (3, 'timeout')]
    for run in runs:
        log = Path(run.log_path)
        assert log.read_text().strip() == run.summary and run.summary
        assert hashlib.sha256(log.read_bytes()).hexdigest() == run.log_sha256


def test_base_check_uses_project_check_cmd(setup):
    scenario, deps, _, _ = setup
    outcome = scenario([('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)],
                       size='M', cmd='test -f product', check_cmd='true')
    assert outcome.status == 'merged'
    runs = deps.ledger.list_runs('t')
    assert [(r.role, r.outcome) for r in runs[:3]] == [('base_check', 'pass'), ('builder', 'pass'), ('oracle', 'pass')]


def test_retry_orphan_after_oracle(setup, monkeypatch):
    scenario, deps, _, _ = setup
    steps = [('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)]
    with monkeypatch.context() as patch:
        patch.setattr(runner._Run, 'review', Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            scenario(steps, 'M')
    assert deps.ledger.get_task('t').status == 'running'
    before = deps.ledger.list_runs('t')
    assert runner.run_task('t', deps, retry=True).status == 'merged'
    assert [r.role for r in deps.ledger.list_runs('t')[len(before):]] == ['critic']


def test_retry_orphan_with_rejected_head(setup):
    scenario, deps, _, _ = setup
    steps = [('builder', 'built', 0), ('critic', rejection('wrong value'), 0)]
    assert scenario(steps, 'M', max_attempts=1).blocked_reason == 'critic_rejected'
    deps.ledger.claim_task('t', retry=True)  # Previous retry stopped immediately after claiming.
    steps.extend([('builder', 'fixed', 0), ('critic', 'VERDICT: PASS', 0)])
    assert runner.run_task('t', deps, retry=True).status == 'merged'
    assert not steps


def test_merge_pins_verified_commit(setup, monkeypatch):
    scenario, _, _, repo = setup
    real_git = runner._git

    def move_branch(cwd, *args, **kw):
        if args[:2] == ('merge', '--no-ff'):
            other = git(repo, 'commit-tree', 'gf/t^{tree}', '-p', 'gf/t', '-m', 'unverified')
            git(repo, 'update-ref', 'refs/heads/gf/t', other)
        return real_git(cwd, *args, **kw)

    monkeypatch.setattr(runner, '_git', move_branch)
    outcome = scenario([('builder', 'built', 0)])
    assert git(repo, 'rev-parse', 'dev^2') == outcome.verified_sha
    assert git(repo, 'rev-parse', 'gf/t') != outcome.verified_sha


@pytest.mark.parametrize('away', [False, True])
def test_retry_after_git_merge_before_ledger_update(setup, monkeypatch, away):
    scenario, deps, _, repo = setup
    if away:
        git(repo, 'checkout', '-b', 'other')
    with monkeypatch.context() as patch:
        patch.setattr(deps.ledger, 'mark_merged', Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            scenario([('builder', 'built', 0)])
    before = deps.ledger.list_runs('t')
    merged = git(repo, 'rev-parse', 'dev')
    assert runner.run_task('t', deps, retry=True).verified_sha == before[-1].head_sha
    assert git(repo, 'rev-parse', 'dev') == merged
    assert deps.ledger.list_runs('t') == before
    assert deps.ledger.get_task('t').worktree_path is None


def test_pending_turn_blocks_rollback_and_retry(setup, monkeypatch):
    scenario, deps, calls, _ = setup
    fence = deps.base_dir / 'logs/t/.pending-turn'
    real_invoke = runner._invoke

    def unfinished(**kwargs):
        assert fence.read_text() == str(kwargs['directory'] / 'exit.rc')
        result = real_invoke(**kwargs)
        Path(fence.read_text()).unlink()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runner, '_invoke', unfinished)
        assert scenario([('builder', 'timeout', 0)]).blocked_reason == 'previous_turn_unconfirmed'
    assert runner.run_task('t', deps, retry=True).blocked_reason == 'previous_turn_unconfirmed'
    tree = Path(deps.ledger.get_task('t').worktree_path)
    assert (tree / 'partial').exists() and len(calls) == 1
    Path(fence.read_text()).touch()
    with monkeypatch.context() as patch:
        patch.setattr(runner._Run, 'prepare', Mock(side_effect=OSError))
        with pytest.raises(OSError):
            runner.run_task('t', deps, retry=True)
    assert not fence.exists()
    assert deps.ledger.get_task('t').blocked_reason == 'internal_error: OSError'


def test_multi_repo_audit_rejected_before_claim(setup):
    _, deps, _, repo = setup
    row = {'repo_path': str(repo), 'contour': 'personal', 'task_class': 'S', 'title': 'phase',
           'spec_text': 'spec', 'check_cmd': 'true', 'builder_profile': 'b'}
    epic, tasks = deps.ledger.add_epic_tasks([row, row | {'repo_path': str(repo.parent)}])
    with pytest.raises(ValueError, match='single-repository'):
        runner.run_epic(epic, deps, audit=True)
    assert deps.ledger.list_tasks(epic_id=epic) == tasks


def test_run_task_emits_live_progress(setup, capsys, monkeypatch):
    scenario, deps, _, repo = setup
    assert scenario([('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)], size='M').status == 'merged'
    captured = capsys.readouterr()
    assert captured.out == ''
    for snippet in ('t start:', 'base_check -> pass', 'builder (b) started...',
                    'builder -> pass', 'oracle -> pass', 'critic (c) started...',
                    'critic -> pass', 't -> merged'):
        assert snippet in captured.err
    secret = 'sk-secret-value-1234567890'
    monkeypatch.setenv('TEST_API_SECRET', secret)
    long_title = f'Deploy authentication helper with token {secret}'
    task = deps.ledger.add_task(repo_path=str(repo), contour='personal', task_class='S', title=long_title,
                                spec_text='spec', check_cmd='false', builder_profile='b')
    assert runner.run_task(task.id, deps).status == 'blocked'
    blocked_out = capsys.readouterr()
    assert blocked_out.out == ''
    assert secret not in blocked_out.err and 'sk-secret-value' not in blocked_out.err
    assert f'{task.id[:6]} -> blocked (base_branch_red)' in blocked_out.err
