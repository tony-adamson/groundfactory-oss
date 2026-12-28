"""Offline contract tests. No provider calls or credentials are required."""

import json
import shlex

import pytest

from groundfactory.config import ProfileConfig
from groundfactory.drivers import DriverResult, get_driver, redact_secrets

PROFILE = ProfileConfig('test', 'pi', 'personal', 'm', 'family', None, 'provider', 'low')


def parse(path, name, events, stderr='', code=0):
    out, err = path / 'stdout', path / 'stderr'
    out.write_text('\n'.join(item if isinstance(item, str) else json.dumps(item) for item in events))
    err.write_text(stderr)
    return get_driver(name).parse_result(out, err, code, 'm')


@pytest.mark.parametrize(('status', 'kind'), [('done', None), ('stopped_usage_limit', 'quota'),
                                             ('stopped_max_turns', 'stopped_max_turns'),
                                             ('stopped_max_cost', 'stopped_max_cost')])
def test_freehand(tmp_path, status, kind):
    result = parse(tmp_path, 'freehand', [{'type': 'session', 'id': 's'}, {'type': 'result', 'status': status,
                   'summary': 'answer', 'model': 'm', 'usage': {'cost_usd': 0.5}}])
    assert result == DriverResult(not kind, 's', 'm', 'answer', 0.5, kind)
    driver = get_driver('freehand')
    assert driver.resume_hint('s', tmp_path) == 'freehand --resume s'
    assert driver.build_command(PROFILE, 'critic', tmp_path, session_id=None, attempt=1, log_dir=tmp_path) == [
        'freehand', '-p', '-', '--json', '--model', 'm', '--effort', 'low']


def message(text, **changes):
    return {'type': 'message_end', 'message': {'role': 'assistant', 'model': 'm', 'stopReason': 'stop',
            'content': [{'type': 'text', 'text': text}], 'usage': {'cost': {'total': 0.25}}, **changes}}


def test_pi(tmp_path):
    result = parse(tmp_path, 'pi', [{'type': 'session', 'id': 's'}, message('first'), message('last')])
    assert result == DriverResult(True, 's', 'm', 'last', 0.5, None)
    folder = tmp_path / 'pi-sessions'
    folder.mkdir()
    session = folder / 'timestamp_s.jsonl'
    session.touch()
    assert shlex.split(get_driver('pi').resume_hint('s', tmp_path)) == ['pi', '--session', str(session)]


@pytest.mark.parametrize(('changes', 'stderr', 'kind'), [({'model': 'fallback'}, '', 'model_mismatch'),
                         ({'stopReason': 'error'}, '', 'error'),
                         ({'stopReason': 'error', 'errorMessage': 'UND_ERR_SOCKET'}, '', 'error'),
                         ({'stopReason': 'error', 'errorMessage': '429'}, '', 'quota'), ({'errorMessage': '429'}, '', 'quota'),
                         ({}, 'usage limit reached', 'quota')])
def test_pi_error(tmp_path, changes, stderr, kind):
    result = parse(tmp_path, 'pi', [message('', **changes)], stderr, code=1 if stderr else 0)
    assert not result.ok and result.error_kind == kind and stderr in result.text


@pytest.mark.parametrize('role', ['builder', 'critic', 'sabotage', 'epic_audit'])
def test_pi_isolation(tmp_path, role):
    expected = ['pi', '--mode', 'json', '-p', '--provider', 'provider', '--model', 'm', '--thinking', 'low',
                '--session-dir', str(tmp_path / 'pi-sessions')]
    if role != 'builder':
        expected += ['--tools', 'read,grep,find,ls' if role in ('critic', 'epic_audit') else 'read',
                     '--no-mcp', '--no-context-files', '--no-skills', '--no-extensions']
    assert get_driver('pi').build_command(PROFILE, role, tmp_path, session_id=None, attempt=1, log_dir=tmp_path) == expected


@pytest.mark.parametrize(('driver', 'events'), [('pi', [message('ok')]),
                         ('freehand', [{'type': 'result', 'status': 'done'}])])
def test_nonzero_exit(tmp_path, driver, events):
    result = parse(tmp_path, driver, events, 'process failed', 1)
    assert not result.ok and 'process failed' in result.text


def test_redact(monkeypatch):
    value = 'a' * 16
    env = {'A_TOKEN': value, 'A_SECRET': value + 'bc', 'A_KEY': 'k' * 17, 'B_KEY': 's' * 15, 'OTHER': 'x' * 16}
    assert redact_secrets(' '.join(env.values()), env) == ' '.join(['[REDACTED]'] * 3 + ['s' * 15, 'x' * 16])
    monkeypatch.setenv('EXAMPLE_TOKEN', value)
    assert redact_secrets(value) == '[REDACTED]'
    assert redact_secrets(value, {}) == value


def test_success_after_rate_limit_retry(tmp_path):
    result = parse(tmp_path, 'pi', [message('done')], 'retry: rate_limit (HTTP 429)')
    assert result == DriverResult(True, None, 'm', 'done', 0.25, None)


def test_claude_driver_command_and_parse(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    with pytest.raises(FileNotFoundError):
        get_driver('claude')
    wrapper = tmp_path / 'bin' / 'claude'
    wrapper.parent.mkdir()
    wrapper.write_text('#!/bin/sh\n')
    wrapper.chmod(0o755)
    driver = get_driver('claude')
    prof = ProfileConfig('c', 'claude', 'personal', 'claude-opus-5-5', 'anthropic', 'b', effort='medium')
    critic_cmd = driver.build_command(prof, 'critic', tmp_path, session_id=None, attempt=1, log_dir=tmp_path)
    assert critic_cmd[:8] == [str(wrapper), '-p', '--output-format', 'json', '--model', 'claude-opus-5-5', '--effort', 'medium']
    assert '--tools' in critic_cmd and critic_cmd[critic_cmd.index('--tools') + 1] == 'Read,Grep,Glob' and '--restricted' in critic_cmd
    sabotage = driver.build_command(prof, 'sabotage', tmp_path, session_id=None, attempt=1, log_dir=tmp_path)
    assert sabotage[sabotage.index('--tools') + 1] == ''
    audit_cmd = driver.build_command(prof, 'epic_audit', tmp_path, session_id=None, attempt=1, log_dir=tmp_path)
    assert audit_cmd[audit_cmd.index('--tools') + 1] == 'Read,Grep,Glob'
    out, err = tmp_path / 'c.out', tmp_path / 'c.err'
    err.write_text('')
    out.write_text(json.dumps({
        'type': 'result', 'is_error': False, 'subtype': 'success', 'session_id': 's1', 'result': 'VERDICT: PASS',
        'total_cost_usd': 0.02, 'modelUsage': {'claude-opus-5-5': {'canonicalModel': 'claude-opus-5-5'}},
    }))
    assert driver.parse_result(out, err, 0, 'claude-opus-5-5') == DriverResult(True, 's1', 'claude-opus-5-5', 'VERDICT: PASS', 0.02, None)
    out.write_text(json.dumps({'type': 'result', 'is_error': True, 'subtype': 'error', 'api_error_status': 429, 'result': 'limit'}))
    failed = driver.parse_result(out, err, 0, 'claude-opus-5-5')
    assert not failed.ok and failed.error_kind == 'quota'
