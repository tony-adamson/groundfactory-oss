"""Exercise integration and cleanup with real branches, worktrees, and SQLite triggers."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from test_runner_loop import git, rejection

from groundfactory import cli, runner
from groundfactory.config import ContourConfig

pytest_plugins = ['test_runner_loop']


@pytest.mark.parametrize('checkout', [('-b', 'feature-x'), ('--detach',)])
def test_merge_away_from_owner(setup, checkout):
    scenario, deps, _, repo = setup
    git(repo, 'checkout', *checkout)
    before = git(repo, 'rev-parse', 'HEAD')
    with patch.object(runner, '_git', wraps=runner._git) as commands:
        result = scenario([('builder', 'built', 0)])
    assert result.status == 'merged' and not result.warnings
    assert git(repo, 'rev-parse', 'HEAD') == before
    assert git(repo, 'branch', '--show-current') == ('feature-x' if '-b' in checkout else '')
    assert git(repo, 'rev-parse', 'dev^2') == result.verified_sha
    assert not git(repo, 'branch', '--list', 'gf/t')
    tree = deps.base_dir / 'worktrees/project/t'
    integration = tree.with_name('_merge_t')
    calls = [c.args for c in commands.call_args_list]
    assert (calls.index((repo, 'worktree', 'remove', str(tree))) <
            calls.index((integration, 'branch', '-d', 'gf/t')) <
            calls.index((repo, 'worktree', 'remove', str(integration))))
    assert not tree.exists() and not integration.exists()
    task = deps.ledger.get_task('t')
    assert task.worktree_path is task.rex_window_id is None
    deps.rex.close_window.assert_called_once()


def test_owner_changes_preserved(setup):
    scenario, deps, _, repo = setup
    (repo / 'notes').write_text('mine')
    before = git(repo, 'rev-parse', 'dev')
    assert scenario([('builder', 'built', 0)]).blocked_reason == 'main_repo_dirty'
    deps.rex.run_in_window.assert_not_called()
    assert (repo / 'notes').read_text() == 'mine' and git(repo, 'rev-parse', 'dev') == before


@pytest.mark.parametrize('conflict,again', [(False, False), (True, False), (False, True)])
def test_dev_moves(setup, monkeypatch, conflict, again):
    scenario, deps, _, repo = setup
    oracle, invoke = runner._Run.oracle, runner._Run.invoke
    bases = []

    def advance(run, start, head):
        if not bases or again:
            (repo / ('product' if conflict else 'other')).write_text(f'owner {len(bases)}')
            git(repo, 'add', '.')
            git(repo, 'commit', '-m', 'advance dev')
            bases.append(git(repo, 'rev-parse', 'dev'))
        return oracle(run, start, head)

    def resolve(run, profile, role, prompt, cwd):
        if role == 'merge_resolve':
            (cwd / 'product').write_text('combined')
        return invoke(run, profile, role, prompt, cwd)

    monkeypatch.setattr(runner._Run, 'oracle', advance)
    monkeypatch.setattr(runner._Run, 'invoke', resolve)
    steps = [('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)]
    if conflict:
        steps.append(('merge_resolve', 'resolved', 0.1))
    result = scenario(steps + [('critic', 'VERDICT: PASS', 0)], size='M')
    merge, check, review = deps.ledger.list_runs('t')[-3:]
    _check_sync_records(merge, check, review, conflict)
    assert deps.ledger.get_task('t').base_sha == bases[0]
    if again:
        assert result.blocked_reason == 'merge_conflict' and git(repo, 'rev-parse', 'dev') == bases[-1]
    else:
        assert result.verified_sha == merge.head_sha == git(repo, 'rev-parse', 'dev^2')


def _check_sync_records(merge, check, review, conflict):
    assert [r.role for r in (merge, check, review)] == ['merge_resolve', 'oracle', 'critic']
    assert merge.head_sha == check.head_sha == review.head_sha
    assert merge.outcome == check.outcome == review.outcome == 'pass'
    assert merge.model_family == 'b'
    if conflict:
        assert merge.driver == 'freehand' and merge.cost_usd == 0.1
    else:
        assert merge.driver is merge.model is None and merge.cost_usd == 0
        assert merge.summary == 'clean merge with dev'


@pytest.mark.parametrize('ignored', [True, False])
def test_surprise_file_survives(setup, monkeypatch, capsys, ignored):
    scenario, deps, _, repo = setup
    mark = deps.ledger.mark_merged
    tree = deps.base_dir / 'worktrees/project/t'
    if ignored:
        (repo / '.git/info/exclude').write_text('notes\n')

    def surprise(task_id, head):
        mark(task_id, head)
        (tree / 'notes').write_text('keep')

    monkeypatch.setattr(deps.ledger, 'mark_merged', surprise)
    result = scenario([('builder', 'built', 0)])
    assert result.status == 'merged' and (tree / 'notes').read_text() == 'keep'
    assert 'notes' in result.warnings[0] and result.warnings[0] in capsys.readouterr().err
    assert result.warnings[0] in (deps.base_dir / 'logs/t/warnings.log').read_text()
    assert Path(deps.ledger.get_task('t').worktree_path) == tree


def test_failed_push_still_cleans(setup, capsys):
    scenario, deps, _, _ = setup
    with patch.object(runner.subprocess, 'run', wraps=runner.subprocess.run) as commands:
        result = scenario([('builder', 'built', 0)], auto_push=True)
    push, = [c for c in commands.call_args_list if c.args[0][:2] == ['git', 'push']]
    assert push.kwargs['timeout'] == 60 and push.kwargs['env']['GIT_TERMINAL_PROMPT'] == '0'
    assert result.status == 'merged' and 'auto_push' in result.warnings[0]
    assert result.warnings[0] in capsys.readouterr().err
    assert result.warnings[0] in (deps.base_dir / 'logs/t/warnings.log').read_text()
    assert deps.ledger.get_task('t').worktree_path is None


def test_epic_stops_at_blocked(setup, monkeypatch):
    _, deps, _, repo = setup
    data = {'repo_path': str(repo), 'contour': 'personal', 'task_class': 'S', 'title': 'phase',
            'spec_text': 'spec', 'check_cmd': 'true', 'builder_profile': 'b'}
    epic, tasks = deps.ledger.add_epic_tasks([data] * 3)
    def phase(task_id, deps, *, retry, note):
        assert note == 'owner' and not retry
        status = 'blocked' if task_id == tasks[1].id else 'merged'
        return runner.RunOutcome(status, task_id, None, None, [])
    monkeypatch.setattr(runner, 'run_task', phase)
    outcomes = runner.run_epic(epic, deps, note='owner')
    assert [r.task_id for r in outcomes] == [t.id for t in tasks[:2]]


@pytest.mark.parametrize('existing', ['', 'existing-url'])
def test_main_pr(setup, monkeypatch, existing):
    _, deps, _, repo = setup
    deps.roster.projects[repo]['contour'] = 'personal'
    deps.roster.contours['personal'] = ContourConfig('b', 'owner')
    calls = []
    def command(args, *, cwd, timeout, env, **kwargs):
        assert cwd == repo and env['GIT_TERMINAL_PROMPT'] == '0'
        calls.append(args[1:3])
        if args[1] == 'auth':
            assert args[1:] == ['auth', 'token', '--user', 'owner'] and timeout == 15
            output = 'token'
        else:
            assert timeout == 30 and env['GH_TOKEN'] == 'token'
            assert args[3:7] == ['--base', 'main', '--head', 'dev']
            output = existing if args[2] == 'list' else 'new-url'
        return runner.subprocess.CompletedProcess(args, 0, stdout=output)
    monkeypatch.setattr(runner.subprocess, 'run', command)
    assert runner.create_main_pr(repo, deps.roster) == (existing or 'new-url')
    assert calls == [['auth', 'token'], ['pr', 'list']] + ([] if existing else [['pr', 'create']])


def test_retry_after_dev_shift_block(setup, monkeypatch):
    scenario, deps, _, repo = setup
    moved = [False]
    real_oracle = runner._Run.oracle

    def advance(self, start, head):
        if not moved[0]:
            moved[0] = True
            (repo / 'other.txt').write_text('other\n')
            git(repo, 'add', 'other.txt')
            git(repo, 'commit', '-m', 'dev moved')
            (repo / 'dirty.txt').write_text('owner wip\n')
        return real_oracle(self, start, head)

    monkeypatch.setattr(runner._Run, 'oracle', advance)
    assert scenario([('builder', 'built', 0)]).blocked_reason == 'main_repo_dirty'
    (repo / 'dirty.txt').unlink()
    assert runner.run_task('t', deps, retry=True).status == 'merged'


@pytest.mark.parametrize('audit,replies,status', [
    (False, [], None), (True, ['VERDICT: PASS'], None),
    (True, ['no verdict', rejection('finding')], 'merged'),
    (True, ['NON_BLOCKING: optional cleanup\nVERDICT: FAIL', 'VERDICT: FAIL'], 'blocked'),
    (True, ['VERDICT: SKIP', 'still invalid'], 'blocked'),
])
def test_epic_audit(setup, monkeypatch, audit, replies, status):
    _, deps, _, repo = setup
    data = {'repo_path': str(repo), 'contour': 'personal', 'task_class': 'M', 'spec_text': 'spec',
            'check_cmd': 'true', 'builder_profile': 'b'}
    epic, phases = deps.ledger.add_epic_tasks([data | {'title': t} for t in ('first', 'second')])
    base = git(repo, 'rev-parse', 'dev')
    reviews = []
    monkeypatch.setattr(runner, '_invoke', _epic_driver(epic, phases, reviews, replies))
    outcomes = runner.run_epic(epic, deps, audit=audit)
    assert deps.ledger.get_task(phases[0].id).base_sha == base
    # Both phases build on attempt 1; audit invocations continue the last phase's sequence.
    assert reviews == list(range(2, 2 + len(replies)))
    assert [o.status for o in outcomes] == ['merged', 'merged'] + ([status] if status else [])
    _check_audit_runs(deps, epic, phases[-1], status, reviews)
    _check_epic_result(deps, epic, phases, outcomes, status)


def _check_audit_runs(deps, epic, last, status, reviews):
    audit_runs = [r for r in deps.ledger.list_runs(last.id) if r.role == 'epic_audit']
    assert [r.attempt for r in audit_runs] == reviews
    if status == 'blocked':
        assert [r.outcome for r in audit_runs] == ['error', 'error']
    if reviews and status is None:
        assert runner.run_epic(epic, deps, audit=True) == []


def _check_epic_result(deps, epic, phases, outcomes, status):
    tasks = deps.ledger.list_tasks(epic_id=epic)
    assert len(tasks) == (3 if status == 'merged' else 2)
    if status == 'merged':
        fix = tasks[-1]
        assert fix.depends_on == phases[-1].id and fix.status == 'merged' and 'finding' in fix.spec_text
        assert 'optional cleanup' not in fix.spec_text
        assert 'optional cleanup' in deps.ledger.list_runs(phases[-1].id)[-1].summary
        assert runner.run_epic(epic, deps, audit=True) == []
    elif status == 'blocked':
        assert outcomes[-1].task_id == f'epic_audit:{epic}'
        assert outcomes[-1].blocked_reason == 'critic_no_verdict'


def _epic_driver(epic, phases, reviews, replies):
    def invoke(deps, profile, role, prompt, cwd, directory, session, label, attempt, timeout, **kwargs):
        text = 'VERDICT: PASS'
        if role == 'builder':
            (cwd / cwd.name).write_text('built')
        elif directory.parent.name == f'epic_{epic}':
            reviews.append(attempt)
            assert profile.name == 'c' and role == 'epic_audit'
            assert git(cwd, 'branch', '--show-current') == '' and (cwd / 'AGENTS.md').exists()
            assert 'Cross-phase' in prompt and all(f'diff --git a/{t.id}' in prompt for t in phases)
            text = replies[len(reviews)-1]
        path = directory / 'stdout'
        path.write_text(text)
        (directory / 'exit.rc').write_text('0')
        return runner.DriverResult(True, None, profile.model, text, 0, None), path
    return invoke


def test_pr_error_redacts_stderr(setup, monkeypatch):
    _, deps, _, repo = setup
    secret = 'private-token-123456'
    monkeypatch.setenv('GH_TOKEN', secret)
    failure = runner.subprocess.CalledProcessError(1, ['gh'], stderr=f'permission denied: {secret}')
    with patch.object(runner.subprocess, 'run', side_effect=failure), pytest.raises(RuntimeError) as error:
        runner.create_main_pr(repo, deps.roster)
    assert 'permission denied: [REDACTED]' in str(error.value) and secret not in str(error.value)


def test_internal_error_releases_window(setup):
    scenario, deps, _, _ = setup
    with patch.object(runner, '_commit', side_effect=KeyError), pytest.raises(KeyError):
        scenario([('builder', 'built', 0)], keep_blocked_windows=True)
    deps.rex.close_window.assert_called_once_with('1')
    task = deps.ledger.get_task('t')
    assert task.blocked_reason == 'internal_error: KeyError' and task.rex_window_id is None


@pytest.fixture
def leftover(setup):
    scenario, deps, _, repo = setup
    with patch.object(runner._Run, 'cleanup', side_effect=OSError('busy')):
        outcome = scenario([('builder', 'built', 0)])
    assert outcome.status == 'merged' and outcome.warnings
    task = deps.ledger.get_task('t')
    assert task.rex_window_id is None
    deps.rex.close_window.assert_called_once_with('1')
    deps.rex.reset_mock()
    deps.ledger.update_runtime('t', rex_window_id='stale')
    return deps, repo, Path(task.worktree_path)


def test_gc_cli(leftover, monkeypatch, capsys):
    deps, repo, tree = leftover
    monkeypatch.setenv('HOME', str(deps.base_dir.parent))
    monkeypatch.setattr(cli, 'load_roster', lambda: deps.roster)
    monkeypatch.setattr(cli, 'find_rex_bin', lambda _: '/rex')
    monkeypatch.setattr(cli, 'RexClient', lambda _: deps.rex)
    for folder in ('.hypothesis', 'pgliteData'):
        (tree / folder).mkdir()
        (tree / folder / 'cache').touch()
    (tree / 'dataconnect-debug.log').touch()
    assert cli.main(['gc', '--dry-run', '--json']) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r['action'] for r in rows] == ['would clean', 'would clean']
    assert tree.exists() and deps.ledger.get_task('t').rex_window_id == 'stale'
    deps.rex.close_window.assert_not_called()
    assert cli.main(['gc']) == 0
    assert 'cleaned' in capsys.readouterr().out
    deps.rex.close_window.assert_called_once_with('stale')
    task = deps.ledger.get_task('t')
    assert task.rex_window_id is task.worktree_path is None
    assert not tree.exists() and not git(repo, 'branch', '--list', 'gf/t')


@pytest.mark.parametrize('change', ['tracked', 'untracked', 'ignored', 'commit', 'branch', 'path'])
def test_gc_preserves_unsafe_worktrees(leftover, change):
    deps, repo, tree = leftover
    if change == 'tracked':
        (tree / 'product').write_text('edit')
    elif change == 'untracked':
        (tree / 'notes').touch()
    elif change == 'ignored':
        (repo / '.git/info/exclude').write_text('private\n')
        (tree / 'private').touch()
    elif change == 'commit':
        git(tree, 'commit', '--allow-empty', '-m', 'unmerged')
    elif change == 'branch':
        git(tree, 'checkout', '-b', 'owner')
    else:
        deps.ledger.update_runtime('t', worktree_path=str(repo))
    rows = runner.collect_merged(deps.ledger, deps.base_dir, lambda: deps.rex, dry_run=False)
    assert rows[0]['action'].startswith('skipped:') and (tree / '.coverage').exists()
    task = deps.ledger.get_task('t')
    assert task.worktree_path and task.rex_window_id is None


def test_gc_missing_tree_and_rex_failure(leftover):
    deps, repo, tree = leftover
    git(repo, 'worktree', 'remove', '--force', str(tree))
    deps.rex.close_window.side_effect = OSError('offline')
    rows = runner.collect_merged(deps.ledger, deps.base_dir, lambda: deps.rex, dry_run=False)
    assert rows[-1]['action'] == 'skipped: offline'
    task = deps.ledger.get_task('t')
    assert task.worktree_path is None and task.rex_window_id == 'stale'
    deps.rex.select_session.return_value = None
    runner.collect_merged(deps.ledger, deps.base_dir, lambda: deps.rex, dry_run=False)
    assert deps.ledger.get_task('t').rex_window_id is None
    deps.rex.close_window.assert_called_once()


def test_small_change_becomes_critical_during_sync(setup, monkeypatch):
    scenario, deps, _, repo = setup
    oracle = runner._Run.oracle

    def advance(run, start, head):
        if not (repo / 'CLAUDE.md').exists():
            (repo / 'CLAUDE.md').write_text('## Critical paths\n- product\n')
            git(repo, 'add', 'CLAUDE.md')
            git(repo, 'commit', '-m', 'protect product')
        return oracle(run, start, head)

    monkeypatch.setattr(runner._Run, 'oracle', advance)
    assert scenario([('builder', 'built', 0), ('critic', 'VERDICT: PASS', 0)]).status == 'merged'
    _check_sync_records(*deps.ledger.list_runs('t')[-3:], False)
