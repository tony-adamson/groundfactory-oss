"""Exercise the runner against real git worktrees and the append-only ledger."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from groundfactory import gates, runner
from groundfactory.config import (
    ContourConfig,
    DefaultsConfig,
    ProfileConfig,
    RosterConfig,
)
from groundfactory.drivers import DriverResult
from groundfactory.ledger import Ledger
from groundfactory.rex import RexRunResult


def rejection(issue):
    return (f'BLOCKING: product:1 {issue} | CHECKED: caller:2 no guard\n'
            'NON_BLOCKING: product:2 optional cleanup\nVERDICT: FAIL')


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = tmp_path / 'project'
    repo.mkdir()
    git(repo, 'init', '-b', 'dev')
    git(repo, 'config', 'user.email', 'test@example.org')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'AGENTS.md').write_text('project instructions')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'base')
    home = tmp_path / '.groundfactory'
    ledger = Ledger(home / 'factory.db')
    profiles = {name: ProfileConfig(name, driver, 'personal', name, name, opposite)
                for name, driver, opposite in [('b', 'freehand', 'c'), ('c', 'pi', 'b')]}
    roster = RosterConfig(DefaultsConfig(), {'personal': ContourConfig('b')}, profiles,
                          {repo: {'level3': True}})
    # Skill contents are tested by gates; avoid relying on skills installed on the host.
    monkeypatch.setattr(gates, 'build_critic_prompt', lambda spec, _estimate, diff, _stat, summary, **kw: spec + diff + summary)
    rex, driver = Mock(), Mock()
    deps = runner.RunnerDeps(ledger, roster, rex, lambda name: driver, home)
    calls = []

    def scenario(steps, size='S', cmd='true', **settings):
        roster.projects[repo].update(settings)
        ledger.add_task(task_id='t', repo_path=str(repo), contour='personal', task_class=size, title='task',
                        spec_text='spec', check_cmd=cmd, builder_profile='b')
        driver.prepare_session.side_effect = lambda *_args: f'session-{len(calls)}'
        driver.build_command.side_effect = lambda profile, role, cwd, **kw: [role, kw['session_id']]

        def window(session, label, cwd, command, **kw):
            role, sid = command
            expected, reply, cost = steps.pop(0)
            assert role == expected
            calls.append((role, sid, kw['prompt_file'].read_text()))
            kw['on_window_created'](str(len(calls)))
            assert ledger.get_task('t').rex_window_id == str(len(calls))
            if role == 'builder':
                assert not (cwd / 'partial').exists()
                if reply == 'timeout':
                    (cwd / 'partial').write_text('unfinished payload')
                    (cwd / 'AGENTS.md').write_text('broken')
                elif reply != 'unchanged':
                    assert (cwd / 'AGENTS.md').read_text() == 'project instructions'
                    (cwd / 'product').write_text(str(len(calls)))
                    (cwd / '.coverage').touch()
                    git(cwd, 'add', '-f', '.coverage')
            if reply == 'tamper':
                (cwd / 'product').unlink()
            kw['stdout_file'].write_text(reply)
            kw['stderr_file'].touch()
            kw['rc_file'].write_text('0')
            driver.parse_result.return_value = DriverResult(reply != 'quota', sid, 'model', reply, cost,
                                                            'quota' if reply == 'quota' else None)
            return RexRunResult(str(len(calls)), 'block', 0, reply == 'timeout', False)
        rex.run_in_window.side_effect = window
        return runner.run_task('t', deps, note='owner note')

    yield scenario, deps, calls, repo
    ledger.close()


@pytest.mark.parametrize('size', ['S', 'M', 'L'])
def test_verification_pipeline(setup, size, monkeypatch):
    scenario, deps, calls, repo = setup
    secret = 'private-secret-value123'
    monkeypatch.setenv('SERVICE_TOKEN', secret)
    steps = [('builder', secret, 0)]
    if size != 'S':
        steps += [('critic', rejection('please fix issue'), 0), ('builder', 'fixed', 0), ('critic', 'VERDICT: PASS', 0)]
    if size == 'L':
        steps += [('sabotage', 'invalid diagnostic', 0)]
    result = scenario(steps, size)
    assert result.status == 'merged'
    assert not steps
    runs = deps.ledger.list_runs('t')
    assert runs[1].summary == '[REDACTED]'
    _check_critic_feedback(runs, calls, size)
    assert runs[1].head_sha != runs[0].head_sha
    assert '.coverage' not in git(repo, 'ls-tree', '--name-only', result.verified_sha)
    assert ('red_first' in runs[2].summary) == (size == 'L')
    _check_prompts(calls, size)
    assert (git(repo, 'rev-parse', 'dev^1'), git(repo, 'rev-parse', 'dev^2')) == (runs[0].head_sha, result.verified_sha)


def _check_critic_feedback(runs, calls, size):
    if size != 'S':
        assert 'optional cleanup' in next(r.summary for r in runs if r.role == 'critic')
        assert 'optional cleanup' not in calls[2][2]


def _check_prompts(calls, size):
    assert 'project instructions' in calls[0][2] and 'owner note' in calls[0][2]
    if size != 'S':
        assert calls[2][1] != calls[0][1] and 'please fix issue' in calls[2][2]
        assert 'owner note' not in calls[1][2]



@pytest.mark.parametrize('role', ['builder', 'critic', 'sabotage'])
def test_budget_stop_and_fresh_retry(setup, role):
    scenario, deps, _, _ = setup
    roles = ['builder', 'critic', 'sabotage']
    replies = ['built', 'VERDICT: PASS', '[]']
    stop = roles.index(role)+1
    steps = [(r, t, int(r == role)*2) for r, t in zip(roles[:stop], replies)]
    resume = 0 if role == 'builder' else stop
    steps += [(r, t, int(r == 'builder')) for r, t in zip(roles[resume:], replies[resume:])]
    assert scenario(steps, 'L', cost_cap_usd=1, keep_blocked_windows=True).blocked_reason == 'budget_exceeded'
    deps.rex.close_window.assert_not_called()
    assert deps.ledger.get_task('t').rex_window_id == str(stop)
    deps.rex.rename_window.assert_called_once_with(str(stop), '[BLOCKED] t')
    assert runner.run_task('t', deps, retry=True).status == 'merged'
    builders = [r.attempt for r in deps.ledger.list_runs('t') if r.role == 'builder']
    assert not steps and builders == ([1, 2] if role == 'builder' else [1])


def test_base_branch_red(setup):
    scenario, deps, _, repo = setup
    assert scenario([], cmd='mkdir -p .pytest_cache && touch .pytest_cache/v && false').blocked_reason == 'base_branch_red'
    task = deps.ledger.get_task('t')
    assert task.worktree_path is task.base_sha is None
    assert not git(repo, 'branch', '--list', 'gf/t')


def test_timeout_rollback(setup):
    scenario, deps, _, _ = setup
    assert scenario([('builder', 'timeout', 0), ('builder', 'done', 0)]).status == 'merged'
    diff = (deps.base_dir / 'logs/t/aborted_attempt_1.diff').read_text()
    assert 'unfinished payload' in diff and 'broken' in diff
    assert deps.ledger.list_runs('t')[1].outcome == 'timeout'


@pytest.mark.parametrize(('replies', 'reason'), [(['tamper'], 'critic_modified_tree'),
    (['not sure', 'maybe'], 'critic_no_verdict'), (['quota'], 'provider_quota_exhausted')])
def test_blocked_critic(setup, replies, reason):
    scenario, deps, _, _ = setup
    assert scenario([('builder', 'built', 0), *(('critic', r, 0) for r in replies)], 'M').blocked_reason == reason
    task = deps.ledger.get_task('t')
    assert task.status == 'blocked' and Path(task.worktree_path).exists()
    deps.rex.rename_window.assert_not_called()
    deps.rex.close_window.assert_called_once_with(str(1 + len(replies)))
    assert task.rex_window_id is None


def test_retry_requires_new_commit(setup):
    scenario, deps, _, _ = setup
    steps = [('builder', 'built', 0), ('critic', rejection('wrong value'), 0), ('builder', 'unchanged', 0)]
    assert scenario(steps, 'M', max_attempts=2).blocked_reason == 'oracle_failed'
    assert deps.ledger.list_runs('t')[-1].summary == 'no_new_changes'


@pytest.mark.parametrize('invalid', ['incomplete', 'BLOCKING: app.py:1 guess\nVERDICT: FAIL',
                                     'NON_BLOCKING: optional cleanup\nVERDICT: FAIL'])
def test_technical_retry_does_not_repeat_builder(setup, invalid):
    scenario, deps, _, _ = setup
    steps = [('builder', 'built', 0), ('critic', invalid, 0), ('critic', 'VERDICT: PASS', 0)]
    assert scenario(steps, 'M', max_attempts=1).status == 'merged'
    reviews = [r for r in deps.ledger.list_runs('t') if r.role == 'critic']
    assert [r.outcome for r in reviews] == ['error', 'pass']
    assert reviews[0].log_path != reviews[1].log_path


def test_critic_infra_error_retries_critic_not_builder(setup):
    scenario, deps, _, _ = setup
    steps = [('builder', 'built', 0), ('critic', 'timeout', 0), ('critic', 'VERDICT: PASS', 0)]
    assert scenario(steps, 'M', max_attempts=2).status == 'merged'
    assert len([r for r in deps.ledger.list_runs('t') if r.role == 'builder']) == 1
    assert [r.outcome for r in deps.ledger.list_runs('t') if r.role == 'critic'] == ['timeout', 'pass']


def test_critic_double_infra_error_blocks_without_no_new_changes(setup):
    scenario, deps, _, _ = setup
    steps = [('builder', 'built', 0), ('critic', 'timeout', 0), ('critic', 'timeout', 0)]
    assert scenario(steps, 'M', max_attempts=3).blocked_reason == 'timeout'
    assert len([r for r in deps.ledger.list_runs('t') if r.role == 'builder']) == 1


def test_last_timeout_preserves_partial_changes(setup):
    scenario, deps, _, _ = setup
    assert scenario([('builder', 'timeout', 0)], max_attempts=1).blocked_reason == 'timeout'
    wt = Path(deps.ledger.get_task('t').worktree_path)
    assert (wt / 'partial').read_text() == 'unfinished payload'
    assert (wt / 'AGENTS.md').read_text() == 'broken'


def test_exclusive_task_lock(setup):
    _, deps, _, _ = setup
    with runner.task_lock(deps.base_dir / 'locks', 't'), pytest.raises(runner.TaskLockedError):
        runner.run_task('t', deps)
    deps.rex.ensure_session.assert_not_called()


def test_gate_summary_bounded_for_ledger_and_critic(setup, monkeypatch):
    scenario, deps, calls, _ = setup
    output = 'start' + 'x' * 20000 + 'end'
    monkeypatch.setattr(gates, 'run_groundwork_check', lambda *_args, **_kwargs: gates.GateResult(True, 'check', output))
    assert scenario([('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)], 'M').status == 'merged'
    oracle = next(run for run in deps.ledger.list_runs('t') if run.role == 'oracle')
    assert Path(oracle.log_path).read_text().endswith(output)
    assert len(oracle.summary) <= 8192 and '[gate summary truncated]' in oracle.summary
    assert 'start' in oracle.summary and oracle.summary.endswith('end')
    assert oracle.summary in calls[-1][2] and output not in calls[-1][2]


def test_retry_after_double_critic_timeout_reuses_oracle(setup):
    scenario, deps, calls, repo = setup
    steps = [('builder', 'built', 0), ('critic', 'timeout', 0), ('critic', 'timeout', 0)]
    assert scenario(steps, 'M').blocked_reason == 'timeout'
    oracle = next(r for r in deps.ledger.list_runs('t') if r.role == 'oracle')
    steps.append(('critic', 'VERDICT: PASS', 0))
    result = runner.run_task('t', deps, retry=True)
    assert result.status == 'merged' and not result.warnings
    assert git(repo, 'rev-parse', 'dev^2') == result.verified_sha == oracle.head_sha
    assert [r.role for r in deps.ledger.list_runs('t') if r.attempt == 2] == ['critic']
    assert oracle.summary in calls[-1][2]


def test_resumed_critic_rejection_returns_to_builder(setup):
    scenario, deps, calls, _ = setup
    steps = [('builder', 'built', 0), ('critic', 'timeout', 0), ('critic', 'timeout', 0)]
    assert scenario(steps, 'M', max_attempts=2).blocked_reason == 'timeout'
    steps.extend([('critic', rejection('missing validation'), 0), ('builder', 'fixed', 0), ('critic', 'VERDICT: PASS', 0)])
    assert runner.run_task('t', deps, retry=True).status == 'merged'
    assert 'missing validation' in calls[-2][2]


def test_small_critical_change_requires_review(setup):
    scenario, deps, calls, repo = setup
    (repo / 'CLAUDE.md').write_text('## Security paths\n- `product`\n')
    git(repo, 'add', 'CLAUDE.md')
    git(repo, 'commit', '-m', 'protect product')
    steps = [('builder', 'built', 0), ('critic', rejection('wrong value'), 0),
             ('builder', 'fixed', 0), ('critic', 'VERDICT: PASS', 0)]
    assert scenario(steps).status == 'merged'
    assert [role for role, _, _ in calls] == ['builder', 'critic', 'builder', 'critic']
    assert deps.ledger.list_runs('t')[-1].model_family == 'c'
