import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from groundfactory.rex import (
    RexClient,
    RexRunResult,
    exec_wrapped,
    find_rex_bin,
    format_terminal_line,
)


def files(root):
    root.mkdir(exist_ok=True)
    paths = {f'{key}_file': root / key for key in ('rc', 'prompt', 'stdout', 'stderr')}
    paths['prompt_file'].write_text('input\n')
    return paths


@pytest.mark.parametrize('outcome', ['exit', 'timeout', 'crash'])
def test_run(tmp_path, outcome):
    paths = files(tmp_path)
    cli = RexClient(Path('/rex'), close_grace_sec=0)
    calls = []

    def fake(argv, *, timeout, **_kwargs):
        calls.append(argv[1:3])
        assert timeout == (32 if argv[1] == 'wait' else 15)
        assert '--env' not in argv and argv[argv.index('-s') + 1] == 'sid'
        code, data, err = 0, {}, ''
        if argv[2] == 'new':
            assert all(flag in argv for flag in ('--interactive', '--keep-open', '--focus=false'))
            assert argv[argv.index('--') + 1:][:4] == [sys.executable, '-m', 'groundfactory', '_exec']
            assert Path(sys.executable).is_absolute()
            data = {'window_id': 'w', 'block_ids': ['b']}
        elif argv[1:3] == ['window', 'close']:
            assert argv[-1] == 'prev'
            code, err = 3, 'window not found'
        elif argv[1] == 'wait':
            assert argv[-4:] == ['--for', '2s', '--json', 'b']
            code, data = 1, {'exit_code': 1}
            if outcome == 'exit':
                paths['rc_file'].write_text('1')
            elif outcome == 'timeout':
                return subprocess.CompletedProcess(argv, 1, '', 'wait timed out after 2s')
        elif argv[2] == 'inspect':
            data = {'block': {'block_id': 'b'}}
        return subprocess.CompletedProcess(argv, code, json.dumps(data), err)

    with patch('subprocess.run', side_effect=fake):
        result = cli.run_in_window('sid', 'step', tmp_path, ['true'], **paths, timeout_sec=2, prev_window_id='prev')
    assert result == RexRunResult('w', 'b', 1 if outcome == 'exit' else None, outcome == 'timeout', outcome == 'crash')
    assert calls == [['window', 'new'], ['window', 'close'], ['wait', '-s']] + (
        [['block', 'inspect'], ['block', 'close']] if outcome == 'timeout' else [])


def test_rename_missing_window():
    cli = RexClient(Path('/rex'))
    with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 3, '', 'window not found')):
        cli.rename_window('w', '[BLOCKED] t')


def test_ensure_session():
    cli = RexClient(Path('/rex'), close_grace_sec=0)
    sessions = [{'label': 'groundfactory-extra', 'session_id': 'other'}]
    with patch('subprocess.run') as run:
        run.return_value.stdout = json.dumps({'sessions': sessions})
        run.side_effect = [run.return_value, subprocess.CompletedProcess([], 0, '{"session_id":"new"}')]
        assert cli.ensure_session() == 'new'
        assert run.call_args.args[0][1:] == ['new', 'groundfactory', '--json']
        run.side_effect = None
        sessions.append({'label': 'groundfactory', 'session_id': 'one'})
        run.return_value.stdout = json.dumps({'sessions': sessions})
        assert cli.ensure_session() == 'one'
        sessions.append({'label': 'groundfactory', 'session_id': 'two'})
        run.return_value.stdout = json.dumps({'sessions': sessions})
        with pytest.raises(ValueError, match='one.*two'):
            cli.ensure_session()


def test_exec(monkeypatch, tmp_path, capsys):
    paths = files(tmp_path)
    monkeypatch.setenv('TEST_SECRET', 'dummy-secret-1234567')
    cmd = [sys.executable, '-c', ('import os,sys; print(input(), os.environ["TEST_SECRET"]); '
           'sys.stderr.buffer.write(os.environ["TEST_SECRET"].encode()+b"\\xff"); sys.exit(7)')]
    assert exec_wrapped(**paths, cmd=cmd) == 7
    out, err = capsys.readouterr()
    assert paths['stdout_file'].read_text() == out == 'input [REDACTED]\n'
    assert paths['stderr_file'].read_text() == err == '[REDACTED]�'
    assert paths['rc_file'].read_text().strip() == '7'
    assert not list(tmp_path.glob('*.tmp'))


def test_term_group(tmp_path):
    paths = files(tmp_path)
    pidfile = tmp_path / 'pid'
    args = [sys.executable, '-m', 'groundfactory', '_exec']
    for key, path in paths.items():
        args.extend(['--' + key.replace('_', '-'), str(path)])
    proc = subprocess.Popen([*args, '--', '/bin/sh', '-c', 'sleep 30 & echo $! > "$1"; wait', 'sh', str(pidfile)])
    try:
        deadline = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(.025)
        pid = int(pidfile.read_text())
        proc.terminate()
        proc.wait(timeout=8)
        assert int(paths['rc_file'].read_text()) == -signal.SIGTERM
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.live_rex
def test_live(tmp_path):
    binary = find_rex_bin(None)
    cli = RexClient(binary)
    session = cli.ensure_session('gf-test-' + uuid.uuid4().hex)
    try:
        paths = files(tmp_path / 'echo')
        echo = cli.run_in_window(session, 'echo', tmp_path, ['/bin/echo', 'ok'], **paths, timeout_sec=15)
        assert echo.exit_code == 0 and paths['stdout_file'].read_text() == 'ok\n'
        cli.rename_window(echo.window_id, 'done')
        cli.close_window(echo.window_id)
        paths = files(tmp_path / 'timeout')
        result = cli.run_in_window(session, 'timeout', tmp_path, ['/bin/sleep', '30'], **paths, timeout_sec=2)
        assert result.timed_out and result.exit_code is None and not result.wrapper_crashed
        # _close_timed_out must wait for the detached child group to finish and write rc_file.
        assert int(paths['rc_file'].read_text()) == -signal.SIGTERM
    finally:
        subprocess.run([binary, 'session', 'kill', session], check=True, timeout=15)


def test_window_creation_callback_precedes_failed_wait(tmp_path):
    cli = RexClient(Path('/rex'))
    created = []

    def wait(*args):
        assert created == ['w']
        raise RuntimeError('wait failed')

    with patch.object(cli, '_run') as new, patch.object(cli, '_wait', side_effect=wait):
        new.return_value.stdout = '{"window_id":"w","block_ids":["b"]}'
        with pytest.raises(RuntimeError, match='wait failed'):
            cli.run_in_window('sid', 'step', tmp_path, ['true'], **files(tmp_path), timeout_sec=2,
                              on_window_created=created.append)


@pytest.mark.parametrize(('raw', 'expected'), [
    ('[steel] Loaded precompiled image (mode=all)\n', None),
    ('{"type":"agent.iteration","data":{"iteration":3,"messages":5}}\n', '▸ iter 3 (messages: 5)\n'),
    ('{"type":"tool_completed","tool_name":"SchemeExec","durationMs":42,"success":true,"is_error":false}\n', '⚙ SchemeExec (42ms) ✓\n'),
    ('{"type":"agent.network_waiting","data":{"code":"upstream_unavailable","retryAfterMs":1500}}\n', '⏳ upstream_unavailable (retry in 1.5s)\n'),
    ('{"type":"agent.tool_result","data":{"result":"huge"}}\n', None),
    ('{"ok":true,"status":"goal_terminal","result":{"text":"All done"}}\n', '✓ done (goal_terminal)\nAll done\n'),
    ('plain line\n', 'plain line\n'),
])
def test_format_terminal_line(raw, expected):
    assert format_terminal_line(raw) == expected


def test_exec_wrapped_formats_terminal_and_keeps_raw_log(tmp_path, capsys):
    paths = files(tmp_path)
    paths['prompt_file'].write_text('')
    raw_event = '{"type":"tool_completed","tool_name":"Read","durationMs":12,"success":true,"is_error":false}'
    code = f'import sys; print({raw_event!r}); print("[steel] Loaded precompiled image (mode=all)", file=sys.stderr)'
    assert exec_wrapped(**paths, cmd=[sys.executable, '-c', code]) == 0
    assert paths['stdout_file'].read_text().strip() == raw_event
    assert '[steel]' in paths['stderr_file'].read_text()
    captured = capsys.readouterr()
    assert captured.out == '⚙ Read (12ms) ✓\n' and captured.err == ''


@pytest.mark.parametrize('status, suffix', [({}, ''), ({'http_status': 0}, ''), ({'http_status': 503}, ' (http 503)')])
def test_format_steel_retry(status, suffix):
    payload = json.dumps({'code': 'upstream_unavailable', 'message': 'verbose detail', **status})
    assert format_terminal_line('[STEEL] [gt] child raised: [llm-v2] ' + payload) == f'⚠ retry: upstream_unavailable{suffix}\n'


def test_format_generic_steel_error():
    assert format_terminal_line('[STEEL] [gt] child raised:   child stopped   \n') == '⚠ steel: child stopped\n'


@pytest.mark.parametrize('items', [
    [{'callId': 'c.nested.0.Read'}, {'callId': 'c.nested.1.Edit'}],
    [{'toolName': 'Read'}, {'toolName': 'Edit'}],
])
def test_format_nested_scheme_exec(items):
    event = {'type': 'tool_completed', 'tool_name': 'SchemeExec', 'durationMs': 122, 'success': True,
             'result': json.dumps({'toolResults': items})}
    assert format_terminal_line(json.dumps(event)) == '⚙ SchemeExec (Read, Edit, 122ms) ✓\n'


@pytest.mark.parametrize('payload', ['invalid json', '{}', '{"window_id": ""}'])
def test_interactive_requires_window_id(tmp_path, payload):
    cli = RexClient(Path('/rex'))
    proc = subprocess.CompletedProcess([], 0, payload, '')
    with patch('subprocess.run', return_value=proc) as run, pytest.raises(RuntimeError, match='window id'):
        cli.open_interactive('sid', 'plan', tmp_path, ['agy'], timeout_sec=37)
    assert run.call_args.kwargs['timeout'] == 37


@pytest.mark.parametrize('chunk', ['x' * 8192, 'x\n' * 256])
def test_live_output_budget_stops_writer(tmp_path, monkeypatch, chunk):
    monkeypatch.setattr('groundfactory.rex._LOG_LIMIT', 1024)
    paths = files(tmp_path)
    code = f'import os\nwhile True: os.write(1, {chunk.encode()!r})'
    assert exec_wrapped(**paths, cmd=[sys.executable, '-c', code]) != 0
    assert paths['stdout_file'].stat().st_size <= 1024
    assert int(paths['rc_file'].read_text()) != 0


def test_detached_window_does_not_wait(tmp_path):
    client = RexClient(Path('/rex'))
    with patch.object(client, '_run', return_value=subprocess.CompletedProcess([], 0, '{"window_id":"wid"}')) as run:
        assert client.open_detached('sid', 'task label', tmp_path, ['gf', 'run', 'abc']) == 'wid'
    run.assert_called_once_with('window', 'new', 'task label', '-s', 'sid', '-c', str(tmp_path),
                                '--focus=false', '--interactive', '--json', '--', 'gf', 'run', 'abc',
                                timeout=15)
