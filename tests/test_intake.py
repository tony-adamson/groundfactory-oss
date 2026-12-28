import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from groundfactory.intake import (
    detect_stage,
    find_agy_bin,
    get_intake,
    iter_intakes,
    parse_agy_output,
    reply_intake,
    start_intake,
)
from groundfactory.rex import RexClient, RexRunResult
from groundfactory.runner import TaskLockedError, task_lock

SECRET = 'fake-api-token-123456'


@pytest.fixture
def workshop(tmp_path, monkeypatch):
    monkeypatch.setenv('TEST_TOKEN', SECRET)
    repo = tmp_path / 'repo'
    repo.mkdir()
    binary = tmp_path / 'agy'
    binary.touch(mode=0o700)
    monkeypatch.setenv('PATH', str(tmp_path))
    return tmp_path / 'factory', repo, Mock(spec=RexClient)


def test_turns(workshop):
    base, repo, rex = workshop

    def run(session, label, cwd, cmd, **kw):
        directory = base / 'intake' / label
        with pytest.raises(TaskLockedError), task_lock(base / 'locks', 'intake_' + label):
            pass
        assert session == rex.ensure_session.return_value and cwd == repo
        assert cmd[:10] == [find_agy_bin(None), '--model', 'gemini-4-neon-high', '--output-format', 'json',
                            '--print-timeout', '37s', '--add-dir', str(directory), '--dangerously-skip-permissions']
        assert kw['timeout_sec'] == 37
        if kw['prev_window_id']:
            assert cmd[10:] == ['--resume', 'cid', '-p', '[REDACTED]']
            (directory / 'plan.md').touch()
        else:
            assert cmd[10] == '-p' and '--resume' not in cmd
            assert (directory / 'BRIEF.md').read_text() == '[REDACTED]'
            (directory / 'GRILL.md').write_text(SECRET)
        kw['stderr_file'].write_text(SECRET)
        kw['stdout_file'].write_text(json.dumps({'conversation_id': 'cid', 'status': 'OK', 'response': SECRET}))
        return RexRunResult('wid', 'bid', 0, False, False)

    rex.run_in_window.side_effect = run
    state = start_intake(base, repo, 'demo', SECRET, rex=rex, effort='high', timeout_sec=37)
    assert state['stage'] == 'grill' and state['ok']
    iid = state['intake_id']
    with pytest.raises(ValueError, match='Reply exceeds'):
        reply_intake(base, iid, 'x' * 65537, rex=rex)
    result = reply_intake(base, iid, SECRET, rex=rex)
    assert result['stage'] == 'plan_ready' and list(iter_intakes(base)) == [get_intake(base, iid)] == [result]
    directory = base / 'intake' / iid
    assert (directory / 'GRILL.md').read_text() == '[REDACTED]'
    logs = list((directory / 'logs').glob('*/stdout'))
    assert len(logs) == 2
    for log in logs:
        assert json.loads(log.read_text())['response'] == '[REDACTED]'
        assert log.with_name('stderr').read_text() == '[REDACTED]'


def test_interactive(workshop):
    base, repo, rex = workshop
    rex.open_interactive.return_value = 'wid'
    state = start_intake(base, repo, 'demo', 'brief', rex=rex, interactive=True)
    assert state['stage'] == 'interactive' and state['rex_window_id'] == 'wid'
    directory = base / 'intake' / state['intake_id']
    cmd = rex.open_interactive.call_args.args[-1]
    assert cmd[5:-1] == [find_agy_bin(None), '--model', 'gemini-4-neon-medium', '--add-dir', str(directory), '-i']
    rex.run_in_window.assert_not_called()
    assert detect_stage(directory) == 'started'
    assert rex.open_interactive.call_args.kwargs == {'timeout_sec': 1800}

    # Run the actual tab launcher, substituting a local executable for agy.
    Path(cmd[5]).write_text(f'''#!{sys.executable}
import sys
from pathlib import Path
from groundfactory.intake import get_intake, iter_intakes
from groundfactory.runner import TaskLockedError, task_lock
d = Path(sys.argv[sys.argv.index('--add-dir') + 1])
try:
    with task_lock(d.parents[1] / 'locks', 'intake_' + d.name):
        raise AssertionError('worker must hold session lock')
except TaskLockedError:
    pass
draft = d / '.draft'
assert str(draft) in sys.argv[-1]
(draft / 'SOLUTION.md').write_text('partial')
s = get_intake(d.parents[1], d.name)
assert s['stage'] == 'interactive' and s['draft_stage'] == 'solution_ready'
assert list(iter_intakes(d.parents[1])) == [s] and not (d / 'SOLUTION.md').exists()
(draft / 'SOLUTION.md').write_text({SECRET!r})
''')
    subprocess.run(cmd, check=True, timeout=10)
    assert not (directory / '.draft').exists()
    assert get_intake(base, directory.name)['stage'] == 'solution_ready'
    assert (directory / 'SOLUTION.md').read_text() == '[REDACTED]'
    with pytest.raises(ValueError, match='resume'):
        reply_intake(base, directory.name, 'reply', rex=rex)


@pytest.mark.parametrize(('status', 'rc', 'denied', 'ok'), [
    ('OK', 0, None, True), ('SUCCESS', 0, None, True), ('SUCCESS', 0, [{'action': 'command'}], False),
    ('OK', 1, None, False), ('ERROR', 0, None, False),
])
def test_parse(workshop, status, rc, denied, ok):
    _, directory, _ = workshop
    out, err = directory / 'out', directory / 'err'
    record = {'conversation_id': 'latest', 'status': status, 'duration_seconds': 2.5,
              'response': SECRET, 'usage': {'tokens': 2}}
    if denied:
        record['denied_actions'] = denied
    out.write_text('{"conversation_id":"old"}\n' + json.dumps(record) + '\n[]\n{"conversation_id":" "}\nnoise')
    err.write_text(SECRET)
    result = parse_agy_output(out, err, rc)
    assert (result.ok, result.conversation_id, result.status) == (ok, 'latest', status)
    assert (result.duration_seconds, result.usage, result.response) == (2.5, {'tokens': 2}, '[REDACTED]')
    assert result.error is None if ok else '[REDACTED]' in result.error
    out.unlink()
    missing = parse_agy_output(out, err, 0)
    assert not missing.ok and SECRET not in missing.error


def test_invalid_inputs(workshop):
    base, repo, rex = workshop
    with pytest.raises(FileNotFoundError):
        find_agy_bin(str(repo / 'missing'))
    with pytest.raises(ValueError):
        start_intake(base, repo, '../bad', 'brief', rex=rex)
    with pytest.raises(ValueError):
        start_intake(base, repo, 'demo', 'brief', rex=rex, effort='low')
    with pytest.raises(ValueError):
        start_intake(repo / 'internal', repo, 'demo', 'brief', rex=rex)
    assert not base.exists()


@pytest.mark.parametrize('timeout', [True, False])
def test_failed_turn_without_logs(workshop, timeout):
    base, repo, rex = workshop
    rex.run_in_window.return_value = RexRunResult('wid', 'bid', None, timeout, not timeout)
    state = start_intake(base, repo, 'demo', 'brief', rex=rex)
    assert state == get_intake(base, state['intake_id'])
    assert not state['ok'] and state['stage'] == 'started'
    assert state['error'] == ('agy timed out' if timeout else 'Rex wrapper crashed')


def test_failed_launch_scrubs_outputs(workshop):
    base, repo, rex = workshop

    def fail(_session, label, _cwd, _cmd, **kw):
        (base / 'intake' / label / 'CURRENT_STATE.md').write_text(SECRET)
        kw['stderr_file'].write_text(SECRET)
        kw['on_window_created']('wid')
        rex.close_window.side_effect = lambda _: kw['rc_file'].write_text('1')
        raise RuntimeError('lost connection')

    rex.close_grace_sec = 1
    rex.run_in_window.side_effect = fail
    with pytest.raises(RuntimeError, match='lost connection'):
        start_intake(base, repo, 'demo', SECRET, rex=rex)
    directory, = (base / 'intake').iterdir()
    err, = (directory / 'logs').glob('*/stderr')
    assert err.read_text() == (directory / 'CURRENT_STATE.md').read_text() == '[REDACTED]'
    assert not rex.run_in_window.call_args.kwargs['stderr_file'].parent.exists()


def test_list_skips_corrupt_sessions(workshop):
    base, repo, rex = workshop
    rex.open_interactive.return_value = 'wid'
    state = start_intake(base, repo, 'demo', 'brief', rex=rex, interactive=True)
    for name, data in [('broken', '{'), ('invalid id', '{}'), ('wrong-type', '[]')]:
        path = base / 'intake' / name
        path.mkdir()
        (path / 'state.json').write_text(data)
    assert list(iter_intakes(base)) == [state]


def test_rejects_sensitive_path(workshop):
    base, repo, rex = workshop
    sensitive = repo / SECRET
    sensitive.mkdir()
    with pytest.raises(ValueError, match='Secret in operational path'):
        start_intake(base, sensitive, 'demo', '', rex=rex)
    assert not base.exists()


def test_long_lines(workshop):
    _, directory, _ = workshop
    out, err = directory / 'out', directory / 'err'
    record = {'conversation_id': 'long', 'response': 'x' * (8 << 20), 'status': 'OK'}
    out.write_text(json.dumps(record))
    err.write_text('x' * 8192 + SECRET)
    result = parse_agy_output(out, err, 1)
    assert result.response == record['response']
    assert result.error.endswith('[REDACTED]')


def test_parse_skips_oversized_trailer_and_refuses_symlinks(workshop, monkeypatch):
    monkeypatch.setattr('groundfactory.intake._MAX_FILE', 128)
    _, directory, _ = workshop
    out, err = directory / 'out', directory / 'err'
    out.write_text('{"conversation_id":"valid","status":"OK"}\n' + 'x' * 1024)
    assert parse_agy_output(out, err, 0).ok
    err.symlink_to(out)
    assert not parse_agy_output(err, err, 0).ok


def test_state_remains_readable_at_output_limit(workshop, monkeypatch):
    monkeypatch.setattr('groundfactory.intake._MAX_FILE', 2048)
    base, repo, rex = workshop

    def run(_session, label, _cwd, _cmd, **kw):
        data = {'status': 'OK', 'conversation_id': 'cid', 'response': 'x' * 1900}
        kw['stdout_file'].write_text(json.dumps(data))
        (base / 'intake' / label / 'plan.md').write_text('x' * 2049)
        return RexRunResult('wid', 'bid', 0, False, False)

    rex.run_in_window.side_effect = run
    state = start_intake(base, repo, 'demo', 'brief', rex=rex)
    assert not state['ok'] and 'size limit' in state['error']
    assert state['result_truncated'] and state['conversation_id'] == 'cid'
    assert list(iter_intakes(base)) == [state]
    assert state['stage'] == 'started'
    directory = base / 'intake' / state['intake_id']
    assert 'oversized' in (directory / 'plan.error').read_text()
    with pytest.raises(ValueError, match='Brief exceeds'):
        start_intake(base, repo, 'demo', 'x' * 2049, rex=rex)


def test_interactive_without_artifacts(workshop):
    base, repo, rex = workshop
    rex.open_interactive.return_value = 'wid'
    state = start_intake(base, repo, 'demo', 'brief', rex=rex, interactive=True)
    directory = base / 'intake' / state['intake_id']
    (directory / 'state.json').write_text(json.dumps(dict(state, deadline=0)))
    expired = get_intake(base, directory.name)
    assert expired['stage'] == 'started' and 'deadline' in expired['error']
    cmd = rex.open_interactive.call_args.args[-1]
    Path(cmd[5]).write_text('#!/bin/sh\nexit 0\n')
    subprocess.run(cmd, check=True, timeout=10)
    ended = get_intake(base, directory.name)
    assert ended['stage'] == 'started' and not ended['ok'] and 'exit 0' in ended['error']
    (directory / 'interactive.rc').write_text('broken')
    failed, = iter_intakes(base)
    assert not failed['ok'] and 'Invalid' in failed['error']


def test_interrupted_reply_closes_or_fences_worker(workshop):
    base, repo, rex = workshop
    rc = None

    def turn(_session, _label, _cwd, cmd, **kw):
        nonlocal rc
        rc = kw['rc_file']
        if '--resume' in cmd:
            kw['on_window_created']('new')
            raise KeyboardInterrupt
        kw['stdout_file'].write_text('{"conversation_id":"cid","status":"OK"}')
        return RexRunResult('old', 'bid', 0, False, False)

    rex.run_in_window.side_effect = turn
    iid = start_intake(base, repo, 'demo', '', rex=rex)['intake_id']

    def close(window):
        assert window == 'new'
        with pytest.raises(TaskLockedError):
            reply_intake(base, iid, 'second', rex=rex)
        raise OSError('Rex unavailable')

    rex.close_window.side_effect = close
    with pytest.raises(OSError, match='unavailable'):
        reply_intake(base, iid, 'interrupt', rex=rex)
    with pytest.raises(ValueError, match='no confirmed exit'):
        reply_intake(base, iid, 'retry', rex=rex)
    rc.write_text('1')  # wrapper acknowledged process-group exit
    rex.run_in_window.side_effect = None
    rex.close_window.side_effect = None
    rex.run_in_window.return_value = RexRunResult('retry', 'bid', 0, False, False)
    assert reply_intake(base, iid, 'retry', rex=rex)['rex_window_id'] == 'retry'


def test_interactive_terminal_filters_both_directions(workshop):
    base, repo, rex = workshop
    rex.open_interactive.return_value = 'wid'
    start_intake(base, repo, 'demo', '', rex=rex, interactive=True)
    cmd = rex.open_interactive.call_args.args[-1]
    Path(cmd[5]).write_text(f'''#!{sys.executable}
import os, time
assert input() == '[REDACTED]'
with open('/dev/tty', 'wb', buffering=0) as tty:
    tty.write({SECRET[:6].encode()!r})
    time.sleep(.1)
    tty.write({SECRET[6:].encode()!r} + b' done\\n')
os.write(2, os.environ['TEST_TOKEN'].encode())
''')
    result = subprocess.run(cmd, input=SECRET + '\n', capture_output=True, text=True, timeout=5, check=True)
    assert SECRET not in result.stdout + result.stderr and '[REDACTED] done' in result.stdout


@pytest.mark.live_rex
def test_cancel_running_reply_in_rex(tmp_path, monkeypatch):
    import os
    import time
    from uuid import uuid4

    from groundfactory.rex import find_rex_bin

    binary = tmp_path / 'agy'
    binary.write_text(f'''#!{sys.executable}
import os, sys, time
from pathlib import Path
if sys.argv[-1] == 'interrupt':
    Path('writer.pid').write_text(str(os.getpid()))
    while True:
        Path('heartbeat').touch()
        time.sleep(.02)
print('{{"conversation_id":"cid","status":"OK"}}')
''')
    binary.chmod(0o700)
    base, repo = tmp_path / 'factory', tmp_path / 'repo'
    repo.mkdir()
    rex = RexClient(find_rex_bin(None))
    session = rex.ensure_session('gf-test-' + uuid4().hex)
    monkeypatch.setattr(rex, 'ensure_session', lambda: session)
    deps = {'rex': rex, 'agy_bin': str(binary)}

    def interrupt(*args):
        deadline = time.monotonic() + 5
        while not (repo / 'heartbeat').exists() and time.monotonic() < deadline:
            time.sleep(.05)
        assert (repo / 'heartbeat').exists()
        raise KeyboardInterrupt

    try:
        iid = start_intake(base, repo, 'demo', '', timeout_sec=15, **deps)['intake_id']
        with monkeypatch.context() as patcher, pytest.raises(KeyboardInterrupt):
            patcher.setattr(rex, '_wait', interrupt)
            reply_intake(base, iid, 'interrupt', **deps)
        with pytest.raises(ProcessLookupError):
            os.kill(int((repo / 'writer.pid').read_text()), 0)
        assert reply_intake(base, iid, 'retry', **deps)['ok']
    finally:
        subprocess.run([rex.rex_bin, 'session', 'kill', session], check=True, timeout=15)


def test_validation_observes_locked_turn(workshop):
    base, repo, rex = workshop

    def turn(_session, label, _cwd, cmd, **kw):
        (base / 'intake' / label / 'plan.md').write_text(cmd[-1])
        kw['stdout_file'].write_text('{"conversation_id":"cid","status":"OK"}')
        return RexRunResult('wid', 'bid', 0, False, False)

    def validate(state):
        iid = state['intake_id']
        with pytest.raises(TaskLockedError):
            reply_intake(base, iid, 'other writer', rex=rex)
        plan = (base / 'intake' / iid / 'plan.md').read_text()
        return {'plan_valid': plan == 'valid'}

    rex.run_in_window.side_effect = turn
    first = start_intake(base, repo, 'demo', '', rex=rex, validate=validate)
    second = reply_intake(base, first['intake_id'], 'valid', rex=rex, validate=validate)
    assert not first['plan_valid'] and second['plan_valid']
