"""Tests for proactive notification adapters, event emission, and gf wait."""

import json
import os
import signal
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest
import yaml

from groundfactory import cli, notify
from groundfactory.config import ConfigError
from groundfactory.ledger import Ledger
from groundfactory.runner import RunOutcome, task_lock


def _seed_task(db: Path, repo: Path, *, status: str = 'ready', epic_id: str | None = None,
               blocked_reason: str | None = None, title: str = 'Phase 1') -> str:
    with closing(Ledger(db)) as ledger:
        task = ledger.add_task(
            title=title, spec_text='Spec', check_cmd='true', repo_path=str(repo),
            contour='personal', task_class='M', builder_profile='b', critic_profile='c',
            epic_id=epic_id,
        )
        if status == 'blocked':
            ledger.claim_task(task.id)
            ledger.mark_blocked(task.id, blocked_reason or 'max_attempts')
        elif status == 'running':
            ledger.claim_task(task.id)
        elif status == 'merged':
            ledger.claim_task(task.id)
            log = db.parent / 'logs' / task.id / 'out.log'
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text('ok', encoding='utf-8')
            sha = 'a' * 40
            ledger.record_run(task_id=task.id, attempt=1, role='builder', head_sha=sha, outcome='pass',
                              summary='built', log_path=str(log), log_sha256='h', driver='pi',
                              model='m', model_family='f1')
            ledger.record_run(task_id=task.id, attempt=1, role='oracle', head_sha=sha, outcome='pass',
                              summary='tests ok', log_path=str(log), log_sha256='h')
            ledger.record_run(task_id=task.id, attempt=1, role='critic', head_sha=sha, outcome='pass',
                              summary='VERDICT: PASS', log_path=str(log), log_sha256='h', driver='pi',
                              model='m2', model_family='f2')
            ledger.mark_merged(task.id, sha)
        return task.id


def test_validate_and_resolve_targets():
    assert notify.resolve_target(None, None, env={'CODEX_THREAD_ID': 't1'}) is None
    assert notify.resolve_target('auto', None, env={'CODEX_THREAD_ID': 't1'}) == 'codex:t1'
    assert notify.resolve_target('auto', None, env={'ANTIGRAVITY_CONVERSATION_ID': 'c1'}) == 'agy'
    assert notify.resolve_target('auto', None, env={}) is None
    assert notify.resolve_target('none', 'cmd:echo hi', env={'CODEX_THREAD_ID': 't1'}) is None
    assert notify.resolve_target(None, 'webhook:https://example.test/hook', env={}) == 'webhook:https://example.test/hook'
    for bad in ('', 'codex:', 'cmd:  ', 'webhook:ftp://x', 'telegram:123'):
        with pytest.raises(ConfigError):
            notify.validate_target(bad)


def test_deliver_cmd_passes_json_and_env(tmp_path):
    out = tmp_path / 'captured.json'
    script = (
        f"{sys.executable} -c \"import json, os, sys; "
        f"open({str(out)!r}, 'w').write(json.dumps({{'stdin': json.loads(sys.stdin.read()), "
        f"'env': {{k: v for k, v in os.environ.items() if k.startswith('GF_')}}}}))\""
    )
    event = {
        'event': 'task_blocked', 'epic_id': None, 'task_id': 't123', 'repo_path': '/repo',
        'status': 'blocked', 'blocked_reason': 'spec_review_rejected',
        'phases_merged': 0, 'phases_total': 1, 'summary': 'missing decision',
        'resume_cmd': 'gf run --retry --note "<decision>" t123',
    }
    assert notify.deliver(f'cmd:{script}', event, env={}) is None
    captured = json.loads(out.read_text(encoding='utf-8'))
    assert captured['env'] == {'GF_EVENT': 'task_blocked', 'GF_STATUS': 'blocked', 'GF_TASK_ID': 't123',
                               'GF_EPIC_ID': '', 'GF_REPO_PATH': '/repo'}
    assert captured['stdin']['blocked_reason'] == 'spec_review_rejected'
    err = notify.deliver('cmd:exit 7', event, env={})
    assert err is not None and '7' in err


def test_deliver_agy_and_codex():
    event = {
        'event': 'epic_done', 'epic_id': 'ep1', 'task_id': 't1', 'repo_path': '/repo',
        'status': 'merged', 'blocked_reason': None, 'phases_merged': 2, 'phases_total': 2,
        'summary': '', 'resume_cmd': None,
    }
    missing = notify.deliver('agy', event, env={})
    assert missing is not None and 'ANTIGRAVITY_LS_ADDRESS' in missing

    resp = MagicMock()
    resp.__enter__.return_value = MagicMock(status=200)
    with patch('urllib.request.urlopen', return_value=resp) as mocked:
        err = notify.deliver('agy', event, env={
            'ANTIGRAVITY_LS_ADDRESS': '127.0.0.1:9999',
            'ANTIGRAVITY_CSRF_TOKEN': 'tok-123',
            'ANTIGRAVITY_PROJECT_ID': 'proj-1',
        })
        assert err is None
        mocked.assert_called_once()
        req = mocked.call_args.args[0]
        assert req.full_url == 'http://127.0.0.1:9999/product.v1.ConversationService/CreateConversation'
        assert req.headers['X-antigravity-csrf-token'] == 'tok-123'
        body = json.loads(req.data.decode('utf-8'))
        assert body['projectId'] == 'proj-1' and body['tags'] == ['groundfactory']

    with patch('subprocess.run') as run_mock:
        run_mock.return_value = MagicMock(returncode=0, stdout='', stderr='')
        assert notify.deliver('codex:thread-42', event, env={}) is None
        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        assert run_mock.call_args.kwargs['stdout'] == run_mock.call_args.kwargs['stderr'] == subprocess.DEVNULL
        assert cmd[:4] == ['codex', 'queue', '--thread', 'thread-42'] and '--resume' in cmd


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('CODEX_THREAD_ID', raising=False)
    monkeypatch.delenv('ANTIGRAVITY_CONVERSATION_ID', raising=False)
    home = tmp_path / '.groundfactory'
    home.mkdir()
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    _roster(home, {})
    rex = MagicMock()
    rex.open_detached.return_value = 'window'
    monkeypatch.setattr(cli, 'find_rex_bin', lambda _: Path('/mock/rex'))
    monkeypatch.setattr(cli, 'RexClient', lambda _: rex)
    return home, repo, rex


def _roster(home, projects):
    data = {
        'defaults': {'notify': 'cmd:default'},
        'contours': {'personal': {'default_builder': 'b'}},
        'profiles': {
            'b': {'driver': 'pi', 'contour': 'personal', 'model': 'm', 'family': 'a', 'opposite': 'c'},
            'c': {'driver': 'pi', 'contour': 'personal', 'model': 'm2', 'family': 'b'},
        },
        'projects': {str(path): {'notify': target} for path, target in projects.items()},
    }
    (home / 'roster.yaml').write_text(yaml.safe_dump(data))


def _intake(home, repo):
    directory = home / 'intake' / 'chosen'
    directory.mkdir(parents=True)
    state = directory / 'state.json'
    state.write_text(json.dumps({'stage': 'started', 'contour': 'personal', 'repo_path': str(repo)}))
    (directory / 'plan.md').write_text('### Phase 1 — Build\nLimit: one minute\n')
    return state


@pytest.mark.parametrize('log_blocked', [False, True])
def test_run_delivery_warning_preserves_success(project, capsys, log_blocked):
    home, repo, _ = project
    tid = _seed_task(home / 'factory.db', repo, status='merged')
    warning = home / 'logs' / tid / 'warnings.log'
    if log_blocked:
        warning.mkdir()
    with patch.object(cli, 'run_task', return_value=RunOutcome('merged', tid, 'abc', None, [])):
        assert cli.main(['run', tid, '--notify', 'cmd:echo private-marker >&2; exit 2', '--json']) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)[0]['status'] == 'merged'
    assert 'cmd notify failed (2)' in output.err and 'private-marker' not in output.err
    if not log_blocked:
        assert warning.read_text() == 'cmd notify failed (2)\n'


def test_cli_wait_merged_blocked_and_timeout(tmp_path, monkeypatch, capsys):
    home = tmp_path / '.groundfactory'
    home.mkdir()
    db = home / 'factory.db'
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)

    merged_id = _seed_task(db, tmp_path / 'r1', status='merged')
    assert cli.main(['wait', merged_id, '--json']) == 0
    assert json.loads(capsys.readouterr().out)['event'] == 'task_done'

    blocked_id = _seed_task(db, tmp_path / 'r2', status='blocked', blocked_reason='spec_review_rejected')
    assert cli.main(['wait', blocked_id, '--json']) == 1
    data = json.loads(capsys.readouterr().out)
    assert data['event'] == 'task_blocked' and data['blocked_reason'] == 'spec_review_rejected'

    running_id = _seed_task(db, tmp_path / 'r3', status='running')
    assert cli.main(['wait', running_id, '--timeout', '0.05', '--interval', '0.02', '--json']) == 124
    assert json.loads(capsys.readouterr().out)['event'] == 'timeout'


@pytest.mark.parametrize(('target', 'thread', 'expected'), [
    ('none', None, 'none'), ('auto', None, 'none'), ('auto', 'th-99', 'codex:th-99'),
    ('cmd:override', None, 'cmd:override'), (None, None, None),
])
def test_run_detach_notify(project, monkeypatch, target, thread, expected):
    home, repo, rex = project
    tid = _seed_task(home / 'factory.db', repo)
    if thread:
        monkeypatch.setenv('CODEX_THREAD_ID', thread)
    options = ['--notify', target] if target else []
    assert cli.main(['run', '--detach', *options, tid]) == 0
    rex.open_detached.assert_called_once()
    cmd = rex.open_detached.call_args.args[-1]
    assert 'cmd:default' not in cmd
    if expected:
        assert cmd[-3:] == ['--notify', expected, tid]
    else:
        assert '--notify' not in cmd


def test_intake_launch_detach_notify(project):
    home, repo, rex = project
    state = _intake(home, repo)
    assert cli.main(['intake', 'launch', 'chosen', '--check', 'true', '--detach', '--notify', 'auto']) == 0
    rex.open_detached.assert_called_once()
    epic = json.loads(state.read_text())['launched_epic_id']
    assert rex.open_detached.call_args.args[-1][-3:] == ['--notify', 'none', epic]


@pytest.mark.parametrize('explicit', [True, False])
def test_intake_invalid_notify_before_import(project, explicit):
    home, repo, rex = project
    state = _intake(home, repo)
    before = state.read_bytes()
    options = ['--notify', 'telegram:123'] if explicit else []
    if not explicit:
        _roster(home, {repo: 'telegram:123'})
    assert cli.main(['intake', 'launch', 'chosen', '--check', 'true', *options]) == 2
    assert state.read_bytes() == before
    with closing(Ledger(home / 'factory.db')) as ledger:
        assert not ledger.list_tasks()
    rex.open_detached.assert_not_called()


def test_batch_preflights_all_notify_targets(project, capsys):
    home, repo, rex = project
    other = repo.parent / 'other'
    subprocess.run(['git', 'init', '-q', str(other)], check=True)
    _roster(home, {other: 'telegram:123'})
    ids = [_seed_task(home / 'factory.db', path) for path in (repo, other)]
    assert cli.main(['run', '--detach', *ids]) == 2
    assert 'Unknown notify target' in capsys.readouterr().err
    rex.open_detached.assert_not_called()


@pytest.mark.parametrize('target', [None, 'none', 'cmd:other'])
def test_epic_routes_to_focus_project(project, target):
    home, repo, _ = project
    other = repo.parent / 'other'
    if target:
        _roster(home, {other: target})
    _seed_task(home / 'factory.db', repo, epic_id='ep', status='merged')
    tid = _seed_task(home / 'factory.db', other, epic_id='ep', status='blocked')
    with patch.object(notify, 'deliver', return_value=None) as deliver:
        assert cli.main(['run', '--epic', 'ep']) == 1
    if target == 'none':
        deliver.assert_not_called()
    else:
        deliver.assert_called_once()
        route, event = deliver.call_args.args
        assert route == (target or 'cmd:default')
        assert event['task_id'] == tid and event['repo_path'] == str(other)


@pytest.mark.parametrize('launch', [True, False])
def test_internal_error_notifies_before_propagation(project, capsys, launch):
    home, repo, _ = project
    if launch:
        _intake(home, repo)
        args = ['intake', 'launch', 'chosen', '--check', 'true']
    else:
        args = ['run', _seed_task(home / 'factory.db', repo)]
    with (patch('groundfactory.runner._Run.execute', side_effect=RuntimeError('runner failed')),
          patch.object(notify, 'deliver', return_value=None) as deliver):
        assert cli.main([*args, '--notify', 'cmd:override']) == 1
    assert 'runner failed' in capsys.readouterr().err
    deliver.assert_called_once()
    target, event = deliver.call_args.args
    assert target == 'cmd:override'
    assert event['event'] == ('epic_blocked' if launch else 'task_blocked')
    assert event['blocked_reason'] == 'internal_error: RuntimeError'


def test_wait_epic_partial_blocked_and_invalid_bounds(tmp_path, monkeypatch, capsys):
    home = tmp_path / '.groundfactory'
    home.mkdir()
    db = home / 'factory.db'
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    _seed_task(db, tmp_path / 'repo', status='merged', epic_id='ep42')
    _seed_task(db, tmp_path / 'repo', status='blocked', epic_id='ep42', blocked_reason='merge_conflict')
    assert cli.main(['wait', 'ep42', '--epic', '--json']) == 1
    data = json.loads(capsys.readouterr().out)
    assert data['event'] == 'epic_blocked' and data['phases_merged'] == 1 and data['phases_total'] == 2
    assert '--epic' in data['resume_cmd'] and 'ep42' in data['resume_cmd']
    with pytest.raises(ConfigError):
        notify.wait_for_target(db, 'ep42', is_epic=True, timeout=-1)
    with pytest.raises(ConfigError):
        notify.wait_for_target(db, 'ep42', is_epic=True, interval=0)


@pytest.mark.parametrize('option', ['--timeout', '--interval'])
@pytest.mark.parametrize('value', ['inf', 'nan'])
def test_wait_nonfinite_bounds(project, option, value):
    home, repo, _ = project
    tid = _seed_task(home / 'factory.db', repo, status='merged')
    assert cli.main(['wait', tid, option, value]) == 2


def test_wait_standalone_as_epic(project, capsys):
    home, repo, _ = project
    tid = _seed_task(home / 'factory.db', repo)
    assert cli.main(['wait', tid, '--epic']) == 2
    assert 'Task is not part of an epic' in capsys.readouterr().err


def test_wait_short_deadline_with_busy_ledger(project, capsys):
    home, repo, _ = project
    db = home / 'factory.db'
    tid = _seed_task(db, repo)
    with closing(Ledger(db)) as ledger:
        ledger.conn.execute('PRAGMA journal_mode=DELETE')
        ledger.conn.execute('BEGIN EXCLUSIVE')
        assert cli.main(['wait', tid, '--timeout', '0.03']) == 124
    assert 'ledger busy' in capsys.readouterr().out


def _audit(db, tid, outcome):
    with closing(Ledger(db)) as ledger:
        ledger.record_run(task_id=tid, attempt=2, role='epic_audit', head_sha='a' * 40, outcome=outcome,
                          summary='audit result', log_path='log', log_sha256='h', model_family='audit')


@pytest.mark.parametrize('outcome', ['error', 'timeout', 'fail'])
def test_wait_and_report_unresolved_audit(project, capsys, outcome):
    home, repo, _ = project
    db = home / 'factory.db'
    tid = _seed_task(db, repo, status='merged', epic_id='ep')
    _audit(db, tid, outcome)
    assert cli.main(['report', '--epic', tid, '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    with patch.object(notify, 'Ledger', wraps=Ledger) as opened:
        assert cli.main(['wait', '--epic', tid, '--json']) == 1
    opened.assert_called_once_with(db, read_only=True)
    event = json.loads(capsys.readouterr().out)
    assert report['status'] == event['status'] == 'blocked'
    assert event['event'] == 'epic_blocked' and outcome in event['blocked_reason']
    assert '--audit' in event['resume_cmd']
    _audit(db, tid, 'pass')
    assert cli.main(['wait', '--epic', tid, '--json']) == 0


def test_wait_does_not_finish_during_audit(project, capsys):
    home, repo, _ = project
    _seed_task(home / 'factory.db', repo, status='merged', epic_id='ep')
    with task_lock(home / 'locks', 'epic_ep'):
        assert cli.main(['wait', '--epic', 'ep', '--timeout', '0.02', '--json']) == 124
    assert json.loads(capsys.readouterr().out)['status'] == 'in_progress'


def test_epic_reloads_audit_repair_and_skips_noop(project, capsys):
    home, repo, _ = project
    db = home / 'factory.db'
    tid = _seed_task(db, repo, status='merged', epic_id='ep')
    _audit(db, tid, 'fail')

    def repair(*args, **kwargs):
        fix = _seed_task(db, repo, status='merged', epic_id='ep', title='Epic audit fixes (ep)')
        return [RunOutcome('merged', fix, 'a' * 40, None, [])]

    with patch.object(notify, 'deliver', return_value=None) as deliver:
        with patch.object(cli, 'run_epic', side_effect=repair):
            assert cli.main(['run', '--epic', 'ep', '--audit', '--json']) == 0
        fix = json.loads(capsys.readouterr().out)[0]['task_id']
        assert cli.main(['run', '--epic', 'ep', '--audit']) == 0
    deliver.assert_called_once()
    event = deliver.call_args.args[1]
    assert event['event'] == 'epic_done' and event['task_id'] == fix
    assert event['phases_total'] == event['phases_merged'] == 2
    assert event['summary'] == 'VERDICT: PASS'
    assert cli.main(['wait', '--epic', 'ep']) == 0


def test_synthetic_audit_blocker_includes_audit_retry(project):
    home, repo, _ = project
    _seed_task(home / 'factory.db', repo, status='merged', epic_id='ep')
    blocked = RunOutcome('blocked', 'epic_audit:ep', None, 'timeout', [])
    with (patch.object(cli, 'run_epic', return_value=[blocked]),
          patch.object(notify, 'deliver', return_value=None) as deliver):
        assert cli.main(['run', '--epic', 'ep', '--audit']) == 1
    deliver.assert_called_once()
    event = deliver.call_args.args[1]
    assert event['blocked_reason'] == 'timeout' and '--audit' in event['resume_cmd']


@pytest.fixture
def done_event():
    return {'event': 'task_done', 'task_id': 't', 'repo_path': '/repo', 'status': 'merged',
            'phases_merged': 1, 'phases_total': 1}


def test_cmd_kills_process_group_on_timeout(done_event):
    with patch('os.killpg', wraps=os.killpg) as kill:
        error = notify.deliver('cmd:sleep 10 & wait', done_event, timeout=0.05)
    assert 'timed out' in error
    kill.assert_called_once()
    assert kill.call_args.args[1] == signal.SIGKILL


@pytest.mark.parametrize('target', ['agy', 'webhook:https://example.test/hook'])
def test_http_total_deadline(done_event, target):
    release = Event()

    def slow(*args, **kwargs):
        release.wait(2)
        return MagicMock(__enter__=MagicMock(return_value=MagicMock(status=200)))

    env = {'ANTIGRAVITY_LS_ADDRESS': 'localhost', 'ANTIGRAVITY_CSRF_TOKEN': 'example'}
    try:
        with patch('urllib.request.urlopen', side_effect=slow) as post:
            assert 'timed out' in notify.deliver(target, done_event, timeout=0.05, env=env)
        post.assert_called_once()
    finally:
        release.set()

