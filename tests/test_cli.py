import json
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from groundfactory import cli
from groundfactory.ledger import Ledger
from groundfactory.runner import RunOutcome


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    home = tmp_path / '.groundfactory'
    home.mkdir()
    shutil.copy(Path(__file__).resolve().parents[1] / 'roster.example.yaml', home / 'roster.yaml')
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    return repo


def add(repo):
    return ['add', '--repo', str(repo), '--check', 'true', '--spec', 'requirements', '--title', 'example']


@pytest.mark.parametrize('extra', [['--base', 'main'], ['--class', 'S', '--critic', 'deepseek_low'],
                                   ['--contour', 'work', '--builder', 'astra_med']])
def test_invalid_task(project, extra):
    assert cli.main(add(project) + extra) == 2
    assert not (project.parent / '.groundfactory/factory.db').exists()


def test_missing_roster_and_task(project):
    (project.parent / '.groundfactory/roster.yaml').unlink()
    assert cli.main(add(project)) == 2
    for command in (['run'], ['report'], ['status', '--task']):
        assert cli.main([*command, 'absent']) == 2


def test_plan_and_status(project, capsys):
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second\n')
    args = ['plan', str(plan), '--repo', str(project), '--json']
    assert cli.main(args) == 2
    assert cli.main(args + ['--check', 'true']) == 0
    epic = json.loads(capsys.readouterr().out)
    assert cli.main(['status', '--json']) == 0
    first, second = json.loads(capsys.readouterr().out)
    assert [first['id'], second['id']] == epic['task_ids']
    assert first['epic_id'] == second['epic_id'] == epic['epic_id']
    assert first['depends_on'] is None and second['depends_on'] == first['id']
    assert cli.main(['status', '--task', second['id'], '--json']) == 0
    assert json.loads(capsys.readouterr().out) == [second]


def test_blocked_report(project, monkeypatch, capsys):
    assert cli.main(add(project) + ['--json']) == 0
    tid = json.loads(capsys.readouterr().out)['task_id']
    secret = 'secret-with-"quotes"'
    monkeypatch.setenv('TEST_TOKEN', secret)
    home = project.parent / '.groundfactory'
    logs = home / 'logs' / tid
    logs.mkdir(parents=True)
    (logs / 'warnings.log').write_text('warning: ' + secret)
    with closing(Ledger(home / 'factory.db')) as ledger:
        ledger.update_runtime(tid, rex_window_id='window-123')
        ledger.mark_blocked(tid, 'timeout')
        ledger.record_run(task_id=tid, attempt=1, role='builder', head_sha='abc', outcome='timeout',
            summary=secret, log_path=str(logs / 'stdout'), log_sha256='hash', driver='freehand',
            model='actual', model_family='openai', session_id='session1', cost_usd=.25)
    assert cli.main(['report', tid, '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['warnings'] == ['warning: [REDACTED]']
    assert report['runs'][0]['summary'] == '[REDACTED]' and report['runs'][0]['model'] == 'actual'
    assert report['cost_usd'] == .25 and report['blocked_reason'] == 'timeout'
    assert report['rex_window_id'] == 'window-123' and report['resume_hint'] == 'freehand --resume session1'
    assert cli.main(['report', tid]) == 0
    text = capsys.readouterr().out
    assert secret not in text and report['resume_hint'] in text and report['warnings'][0] in text


def test_run_and_epic(project, monkeypatch, capsys):
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First')
    assert cli.main(['plan', str(plan), '--repo', str(project), '--check', 'true', '--json']) == 0
    epic = json.loads(capsys.readouterr().out)
    tid, = epic['task_ids']
    monkeypatch.setattr(cli, 'find_rex_bin', lambda _: Path('/mock/rex'))

    secret = 'provider-credential-with-"quotes"'
    monkeypatch.setenv('TEST_TOKEN', secret)

    def blocked(task_id, deps, *, retry, note):
        assert task_id == tid and not retry and note is None
        return RunOutcome('blocked', tid, None, f'timeout: {secret}', [secret])

    def merged(epic_id, deps, *, retry, note, audit):
        assert audit == (note == 'audit')
        assert epic_id == epic['epic_id'] and retry
        return [RunOutcome('merged', tid, 'abc', None, [])]

    monkeypatch.setattr(cli, 'run_task', blocked)
    monkeypatch.setattr(cli, 'run_epic', merged)
    assert cli.main(['run', tid]) == 1
    assert capsys.readouterr().out.strip() == f'{tid} blocked timeout: [REDACTED]'
    assert cli.main(['run', tid, '--json']) == 1
    outcome, = json.loads(capsys.readouterr().out)
    assert outcome['blocked_reason'] == 'timeout: [REDACTED]' and outcome['warnings'] == ['[REDACTED]']
    assert cli.main(['run', tid, '--epic', '--retry', '--note', 'fix']) == 0
    assert cli.main(['run', '--epic', epic['epic_id'], '--audit', '--retry', '--note', 'audit']) == 0


def test_pr(project, monkeypatch, capsys):
    assert cli.main(['pr', str(project)]) == 2
    subprocess.run(['git', '-C', str(project), 'remote', 'add', 'origin', 'example.invalid'], check=True)

    def create(repo, roster, *, base, head, title):
        assert (repo, base, head, title) == (project, 'main', 'dev', 'review')
        return 'https://example.invalid/pr/1'

    monkeypatch.setattr(cli, 'create_main_pr', create)
    assert cli.main(['pr', str(project), '--title', 'review']) == 0
    assert capsys.readouterr().out.strip() == 'https://example.invalid/pr/1'


def test_internal_exec(tmp_path):
    prompt, out, err, rc = [tmp_path / name for name in ('prompt', 'out', 'err', 'rc')]
    prompt.write_text('hello')
    args = ['_exec', '--prompt-file', str(prompt), '--stdout-file', str(out), '--stderr-file', str(err), '--rc-file', str(rc)]
    assert cli.main(args) == 2
    assert cli.main(args + ['--', '/bin/cat']) == 0
    assert out.read_text() == 'hello' and rc.read_text().strip() == '0'


def test_plan_preflight(project, capsys):
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second\n**check_cmd**: uv run pytest -q')
    args = ['plan', str(plan), '--repo', str(project), '--check', 'true']
    assert cli.main(args) == 2
    assert 'PYTHONPATH=src .venv/bin/pytest' in capsys.readouterr().err
    assert not (project.parent / '.groundfactory/factory.db').exists()
    plan.write_text('### Phase 1 — First')
    assert cli.main(args) == 0 and 'timeouts/limits' in capsys.readouterr().err
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second\nЛИМИТ запросов: 5')
    assert cli.main(args) == 0 and not capsys.readouterr().err


def test_epic_report(project, capsys):
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second')
    assert cli.main(['plan', str(plan), '--repo', str(project), '--check', 'true', '--json']) == 0
    epic = json.loads(capsys.readouterr().out)
    first, second = epic['task_ids']
    with closing(Ledger(project.parent / '.groundfactory/factory.db')) as ledger:
        ledger.mark_blocked(second, 'timeout')
        ledger.record_run(task_id=first, attempt=2, role='builder', head_sha='abc', outcome='pass',
                          summary='built', log_path='log', log_sha256='hash', model_family='builder')
        ledger.record_run(task_id=first, attempt=3, role='critic', head_sha='abc', outcome='fail',
                          summary='reject', log_path='log', log_sha256='hash', model_family='critic', cost_usd=.25)
        ledger.record_run(task_id=first, attempt=4, role='epic_audit', head_sha='abc', outcome='pass',
                          summary='ok', log_path='audit/log', log_sha256='hash', model='reviewer',
                          model_family='critic', cost_usd=.5)
    for identifier in (second, epic['epic_id']):
        assert cli.main(['report', '--epic', identifier, '--json']) == 0
        report = json.loads(capsys.readouterr().out)
        assert report['epic_id'] == epic['epic_id'] and report['status'] == 'blocked'
        assert (report['phases_merged'], report['phases_total'], report['cost_usd']) == (0, 2, .75)
        assert report['audit'] == [{'outcome': 'pass', 'model': 'reviewer', 'cost_usd': .5, 'log_path': 'audit/log'}]
        assert 'Epic audit: pass (reviewer, $0.50)' in report['pr_body']
        assert report['phases'][0] == {'task_id': first, 'title': 'First', 'status': 'ready', 'attempts': 3,
                                       'critic_rejects': 1, 'cost_usd': .25}
        assert report['diff_stat'] == '' and 'Second' in report['pr_body']


def test_epic_report_diff_and_errors(project, capsys):
    for cmd in (['git', 'checkout', '-b', 'dev'], ['git', 'config', 'user.email', 't@e'],
                ['git', 'config', 'user.name', 't'], ['git', 'commit', '--allow-empty', '-m', 'init']):
        subprocess.run(cmd, cwd=project, check=True, capture_output=True)
    base = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=project, capture_output=True, text=True, check=True).stdout.strip()
    (project / 'note.txt').write_text('hello\n')
    for cmd in (['git', 'add', 'note.txt'], ['git', 'commit', '-m', 'add note']):
        subprocess.run(cmd, cwd=project, check=True, capture_output=True)
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second')
    assert cli.main(['plan', str(plan), '--repo', str(project), '--check', 'true', '--json']) == 0
    epic = json.loads(capsys.readouterr().out)
    with closing(Ledger(project.parent / '.groundfactory/factory.db')) as ledger:
        ledger.update_runtime(epic['task_ids'][0], base_sha=base)
    assert cli.main(['report', '--epic', epic['epic_id']]) == 0
    assert 'note.txt' in capsys.readouterr().out
    with closing(Ledger(project.parent / '.groundfactory/factory.db')) as ledger:
        ledger.update_runtime(epic['task_ids'][0], base_sha='0' * 40)
    assert cli.main(['report', '--epic', epic['epic_id'], '--json']) == 0
    assert json.loads(capsys.readouterr().out)['diff_stat'] == ''
    assert cli.main(['report', '--epic', 'missing']) == 2
    assert 'Unknown epic' in capsys.readouterr().err


def _assert_candidate_warnings(tid, head, epic, capsys):
    assert cli.main(['report', tid, '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert 'candidate_already_in_base' in report['warnings'][0] and head in report['warnings'][0]
    assert cli.main(['report', '--epic', epic['epic_id']]) == 0
    assert 'candidate_already_in_base' in capsys.readouterr().out


def test_running_candidate_already_in_git_is_not_accepted(project, capsys):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=project, text=True).strip()

    git('config', 'user.email', 'test@example.org')
    git('config', 'user.name', 'Test')
    git('checkout', '-B', 'dev')
    git('commit', '--allow-empty', '-m', 'base')
    base = git('rev-parse', 'HEAD')
    git('checkout', '-b', 'candidate')
    (project / 'code').write_text('candidate')
    git('add', 'code')
    git('commit', '-m', 'candidate')
    head = git('rev-parse', 'HEAD')
    git('checkout', 'dev')
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second')
    assert cli.main(['plan', str(plan), '--repo', str(project), '--check', 'true', '--json']) == 0
    epic = json.loads(capsys.readouterr().out)
    tid = epic['task_ids'][0]
    with closing(Ledger(project.parent / '.groundfactory/factory.db')) as ledger:
        ledger.claim_task(tid)
        ledger.update_runtime(tid, base_sha=base)
        for role, outcome, sha in [('builder', 'pass', head), ('oracle', 'fail', head), ('epic_audit', 'pass', base)]:
            ledger.record_run(task_id=tid, attempt=1, role=role, head_sha=sha, outcome=outcome,
                              summary=role, log_path='log', log_sha256='hash', model_family='test')
        assert cli.main(['report', tid, '--json']) == 0
        assert json.loads(capsys.readouterr().out)['warnings'] == []
        git('merge', '--no-ff', '-m', 'external merge', 'candidate')
        _assert_candidate_warnings(tid, head, epic, capsys)
        assert ledger.get_task(tid).status == 'running' and ledger.get_task(tid).merged_sha is None
        assert len(ledger.list_runs(tid)) == 3


def test_plan_dry_run(project, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'Ledger', lambda *_: pytest.fail('dry-run opened ledger'))
    plan = project.parent / 'plan.md'
    plan.write_text('### Phase 1 — First\n### Phase 2 — Second\n**estimate**: 20 LOC\n**check_cmd**: make test\n')
    args = ['plan', '--dry-run', str(plan), '--repo', str(project), '--check', 'true']
    assert cli.main(args + ['--json']) == 0
    assert json.loads(capsys.readouterr().out) == [
        {'title': 'First', 'repo_path': str(project), 'check_cmd': 'true', 'estimate_text': None},
        {'title': 'Second', 'repo_path': str(project), 'check_cmd': 'make test', 'estimate_text': '20 LOC'},
    ]
    assert cli.main(args) == 0
    text = capsys.readouterr().out
    assert all(value in text for value in ('First', 'Second', str(project), 'true', 'make test', '20 LOC'))
    plan.write_text(plan.read_text() + f'**Repository**: {project.parent}\n')
    assert cli.main(args) == 0
    args.remove('--dry-run')
    assert cli.main(args) == 2


def test_intake_lifecycle(project, monkeypatch, capsys):
    from unittest.mock import Mock

    from groundfactory.rex import RexRunResult

    home = project.parent / '.groundfactory'
    with (home / 'roster.yaml').open('a') as roster:
        roster.write(f'  {project}:\n    timeout_sec: 39\n')
    source = project.parent / 'input'
    source.write_text('a-private-test-token')
    monkeypatch.setenv('TEST_TOKEN', source.read_text())
    monkeypatch.setattr(cli.intake, 'find_agy_bin', lambda _: '/mock/agy')
    monkeypatch.setattr(cli, 'find_rex_bin', lambda _: '/mock/rex')
    rex = Mock()
    monkeypatch.setattr(cli, 'RexClient', lambda _: rex)

    def turn(session, label, cwd, cmd, **kw):
        assert kw['timeout_sec'] == 39 and '39s' in cmd
        directory = home / 'intake' / label
        assert (directory / 'BRIEF.md').read_text() == '[REDACTED]'
        plan = 'invalid'
        if '--resume' in cmd:
            assert cmd[-1] == '[REDACTED]'
            plan = '### Phase 1 — Limit runtime\n**check_cmd**: make test\n'
        (directory / 'plan.md').write_text(plan)
        kw['stdout_file'].write_text(json.dumps({'conversation_id': 'cid', 'status': 'OK'}))
        return RexRunResult('wid', 'bid', 0, False, False)

    rex.run_in_window.side_effect = turn
    assert cli.main(['intake', 'start', '--repo', str(project), '--slug', 'demo', '--brief-file', str(source),
                     '--effort', 'high', '--contour', 'work', '--json']) == 0
    start = json.loads(capsys.readouterr().out)
    assert not start['plan_valid'] and start['plan_errors'] == ['Plan has no phases']
    iid = start['intake_id']
    assert cli.main(['intake', 'reply', iid, '--message-file', str(source), '--json']) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply['plan_valid'] and not reply['plan_errors'] and reply['contour'] == 'work'
    assert cli.main(['intake', 'status', iid, '--json']) == 0
    state = json.loads(capsys.readouterr().out)
    assert state['stage'] == 'plan_ready' and state['model'] == 'gemini-4-neon-high'
    assert cli.main(['intake', 'status', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == [state]
    assert not (home / 'factory.db').exists()


def test_dry_run_plan_input_limits(project, capsys):
    import os

    plan = project.parent / 'plan'
    args = ['plan', '--dry-run', str(plan), '--repo', str(project), '--check', 'true']
    os.mkfifo(plan)
    assert cli.main(args) == 2 and 'regular file' in capsys.readouterr().err
    plan.unlink()
    plan.write_bytes(b'x' * (1 + (1 << 20)))
    assert cli.main(args) == 2 and 'size limit' in capsys.readouterr().err
    plan.write_text('### Phase 1 — Phase\n' * 257)
    assert cli.main(args) == 2 and 'phase' in capsys.readouterr().err


def test_import_shares_git_budget(project, monkeypatch):
    plan = project.parent / 'plan'
    other = project.parent / 'other'
    plan.write_text('### Phase 1 — A\n' * 50 + f'### Phase 51 — B\n**Repository**: {other}\n')
    clock = iter([100, 112])
    monkeypatch.setattr(cli.time, 'monotonic', lambda: next(clock))
    probes = []

    def probe(path, timeout=15):
        probes.append((path, timeout))
        return path

    monkeypatch.setattr(cli, '_repo', probe)
    assert cli.main(['plan', str(plan), '--repo', str(project), '--check', 'true']) == 0
    assert probes == [(project, 15), (other, 3)]


@pytest.fixture
def detached_rex(monkeypatch):
    from unittest.mock import Mock

    rex = Mock()
    rex.ensure_session.return_value = 'session'
    rex.open_detached.return_value = 'window'
    monkeypatch.setattr(cli, 'find_rex_bin', lambda _: '/mock/rex')
    monkeypatch.setattr(cli, 'RexClient', lambda _: rex)
    return rex


def test_run_detach(project, detached_rex, capsys):
    assert cli.main(add(project) + ['--json']) == 0
    tid = json.loads(capsys.readouterr().out)['task_id']
    args = ['run', '--detach', '--json', '--retry', '--note', 'owner note', tid]
    assert cli.main(args + ['--audit']) == 2
    detached_rex.ensure_session.assert_not_called()
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {'task_id': tid, 'status': 'started', 'window_id': 'window', 'epic': False}
    detached_rex.ensure_session.assert_called_once_with('groundfactory')
    detached_rex.open_detached.assert_called_once_with('session', f'task {tid[:6]} · repo', project,
        [cli.sys.executable, '-m', 'groundfactory', 'run', '--retry', '--note', 'owner note', tid])
    (project.parent / '.groundfactory/roster.yaml').unlink()
    assert cli.main(args) == 2
    assert detached_rex.open_detached.call_count == 1


def _intake_session(project, name, stamp, plan=True):
    import os

    directory = project.parent / '.groundfactory/intake' / name
    directory.mkdir(parents=True)
    state = directory / 'state.json'
    state.write_text(json.dumps({'intake_id': name, 'stage': 'started', 'contour': 'personal', 'repo_path': str(project)}))
    os.utime(state, (stamp, stamp))
    if plan:
        (directory / 'plan.md').write_text('### Phase 1 — Build\nLimit: one minute\n')
    return directory


def test_intake_launch_detach(project, detached_rex, capsys):
    _intake_session(project, 'older', 100)
    _intake_session(project, 'latest', 200)
    _intake_session(project, 'not-ready', 300, plan=False)
    home = project.parent / '.groundfactory'
    with (home / 'roster.yaml').open('a') as roster:
        roster.write(f'  {project}:\n    base_branch: integration\n    check_cmd: make verify\n')
    assert cli.main(['intake', 'launch', '--detach', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    tid, = data['task_ids']
    epic = data['epic_id']
    assert data == {'intake_id': 'latest', 'epic_id': epic, 'task_ids': [tid], 'status': 'started', 'window_id': 'window'}
    detached_rex.open_detached.assert_called_once_with('session', f'epic {epic[:6]} · repo', project,
        [cli.sys.executable, '-m', 'groundfactory', 'run', '--epic', '--audit', epic])
    with closing(Ledger(home / 'factory.db')) as ledger:
        task = ledger.get_task(tid)
        assert (task.base_branch, task.task_class, task.check_cmd) == ('integration', 'L', 'make verify')


def test_intake_launch_sync(project, detached_rex, monkeypatch, capsys):
    args = ['intake', 'launch']
    assert cli.main(args) == 2 and 'No plan_ready intake session found' in capsys.readouterr().err
    directory = _intake_session(project, 'chosen', 100, plan=False)
    assert cli.main(args + ['chosen']) == 2 and 'plan.md' in capsys.readouterr().err
    state_file = directory / 'state.json'
    state = json.loads(state_file.read_text())
    del state['intake_id']  # Legacy states use the directory name.
    state_file.write_text(json.dumps(state))
    (directory / 'plan.md').write_text('### Phase 1 — Test')

    def run(epic, deps, *, audit):
        task, = deps.ledger.list_tasks(epic_id=epic)
        assert not audit and (task.task_class, task.base_branch, task.check_cmd) == ('M', 'test', 'true')
        return [RunOutcome('blocked', task.id, None, 'timeout', [])]

    monkeypatch.setattr(cli, 'run_epic', run)
    assert cli.main(args + ['chosen', '--class', 'M', '--base', 'test', '--check', 'true', '--no-audit', '--json']) == 1
    data = json.loads(capsys.readouterr().out)
    assert data['intake_id'] == 'chosen' and data['outcomes'][0]['blocked_reason'] == 'timeout'
    detached_rex.open_detached.assert_not_called()


def test_empty_status_does_not_create_db(project, capsys):
    assert cli.main(['status', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert not (project.parent / '.groundfactory/factory.db').exists()


def test_intake_launch_guards_and_reuse(project, detached_rex, capsys):
    directory = _intake_session(project, 'chosen', 100)
    args = ['intake', 'launch', 'chosen', '--check', 'true', '--detach', '--json']
    state_file = directory / 'state.json'
    state = json.loads(state_file.read_text())
    state_file.write_text(json.dumps(state | {'stage': 'interactive', 'deadline': 9999999999}))
    assert cli.main(args) == 2
    state_file.write_text(json.dumps(state | {'ok': False}))
    assert cli.main(args) == 2
    state_file.write_text(json.dumps(state))
    fence = directory / '.pending-turn'
    fence.touch()
    assert cli.main(args) == 2
    fence.unlink()
    with cli.task_lock(directory.parents[1] / 'locks', 'intake_chosen'):
        assert cli.main(args) == 1
    detached_rex.open_detached.assert_not_called()
    assert cli.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert json.loads(state_file.read_text())['launched_epic_id'] == first['epic_id']
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == first
    with closing(Ledger(directory.parents[1] / 'factory.db', read_only=True)) as ledger:
        assert [t.id for t in ledger.list_tasks()] == first['task_ids']


@pytest.mark.parametrize('outcome', ['error', 'timeout', 'pass'])
def test_epic_latest_audit_and_multi_repo_guard(project, capsys, monkeypatch, outcome):
    row = {'repo_path': str(project), 'contour': 'personal', 'task_class': 'S', 'title': 'phase',
           'spec_text': 'spec', 'check_cmd': 'true', 'builder_profile': 'b'}
    with closing(Ledger(project.parent / '.groundfactory/factory.db')) as ledger:
        epic, tasks = ledger.add_epic_tasks([row, row | {'repo_path': str(project.parent)}])
        run = {'attempt': 1, 'head_sha': 'abc', 'summary': 'ok', 'log_path': 'log', 'log_sha256': 'h'}
        for task in tasks:
            ledger.record_run(task_id=task.id, role='oracle', outcome='pass', **run)
            ledger.mark_merged(task.id, 'abc')
        for task, result in zip(reversed(tasks), ['fail', outcome]):
            ledger.record_run(task_id=task.id, role='epic_audit', outcome=result, model_family='c', **run)
    assert cli.main(['run', epic, '--epic', '--audit', '--detach']) == 2
    assert 'single-repository' in capsys.readouterr().err
    monkeypatch.setattr(cli, '_epic_diff', lambda first: 'partial stat')
    assert cli.main(['report', epic, '--epic', '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['audit_status'] == outcome and report['diff_stat'] == ''
    assert report['status'] == ('merged' if outcome == 'pass' else 'blocked')


def test_preview_before_git_init(project, capsys):
    plan = project.parent / 'preview.md'
    plan.write_text('### Phase 1 — Setup\n**check_cmd**: true\n')
    args = ['plan', str(plan), '--repo', str(project / 'future')]
    assert cli.main([*args, '--dry-run', '--json']) == 0
    assert json.loads(capsys.readouterr().out)[0]['title'] == 'Setup'
    assert cli.main(args) == 2
    plan.write_text('not a phase')
    assert cli.main([*args, '--dry-run']) == 2
