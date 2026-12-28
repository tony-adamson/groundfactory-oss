"""Oracle contracts exercised against disposable Git repositories."""

import os
import shlex
import subprocess
import sys
import time

import pytest

from groundfactory import gates


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.STDOUT).decode().strip()


def commit(repo):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'fixture')
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', 'test@example.invalid')
    git(tmp_path, 'config', 'user.name', 'Test')
    (tmp_path / 'test_example.py').write_text('def test_example():\n    assert True\n')
    commit(tmp_path)
    return tmp_path


def test_plan(tmp_path):
    plan = tmp_path / 'plan.md'
    plan.write_text('# Цель\nОбщий контракт\n### Фаза 1 `[ ]` — Начало\n'
                    '**Репозиторий**: `/tmp/другой`\n**Команда проверки**: `pytest -q`\n'
                    '**Estimated LOC net**: ~100\n### Phase 2 [ ] — Finish\n**estimate**: small\n')
    first, second = gates.parse_planf3(plan, '/default', 'true')
    assert (first.number, first.title, first.repo_path, first.check_cmd) == (1, 'Начало', '/tmp/другой', 'pytest -q')
    assert first.estimate_text == '~100' and second.estimate_text == 'small'
    assert second.repo_path == '/default' and second.check_cmd == 'true'
    assert 'Общий контракт' in second.spec_text and str(plan) in first.spec_text
    assert 'Finish' not in first.spec_text
    with pytest.raises(ValueError, match='check_cmd'):
        gates.parse_planf3(plan, '/default')
    plan.write_text('# no phases')
    with pytest.raises(ValueError, match='no phases'):
        gates.parse_planf3(plan, '/default')


def test_snapshot(repo):
    before = gates.snapshot_tree_state(repo)
    for name in gates.IGNORED_PATHS:
        path = repo / 'nested' / name
        path.mkdir(parents=True)
        (path / 'cache').write_text('noise')
        assert gates.is_ignored_path(f'nested/{name}/cache')
    assert gates.snapshot_tree_state(repo) == before
    file = repo / 'новый\nфайл'
    file.write_text('one')
    untracked = gates.snapshot_tree_state(repo)
    assert untracked != before
    file.write_text('two')
    assert gates.snapshot_tree_state(repo) != untracked
    file.unlink()
    tracked = repo / 'test_example.py'
    tracked.write_text('changed')
    assert gates.snapshot_tree_state(repo) != before
    git(repo, 'add', 'test_example.py')
    assert gates.snapshot_tree_state(repo) != before


def test_tracked_cache_ignored(repo):
    cache = repo / '.pytest_cache'
    cache.mkdir()
    (cache / 'data').write_text('old')
    commit(repo)
    before = gates.snapshot_tree_state(repo)
    (cache / 'data').write_text('new')
    assert gates.snapshot_tree_state(repo) == before


def test_dependency_links(repo, tmp_path):
    worktree = tmp_path / 'worktree'
    git(repo, 'worktree', 'add', '--detach', str(worktree))
    (repo / '.venv').mkdir()
    (repo / 'venv').mkdir()
    (worktree / 'venv').symlink_to('/nonexistent')
    (repo / 'node_modules').mkdir()
    (repo / 'node_modules' / 'tracked').write_text('keep')
    git(repo, 'add', 'node_modules')
    assert gates.symlink_project_deps(repo, worktree) == [worktree / '.venv']
    assert (worktree / '.venv').resolve() == repo / '.venv'
    assert gates.symlink_project_deps(repo, worktree) == []


@pytest.mark.parametrize('body,passed', [
    ('    pass\n', False), ('    assert 1 == 1\n', True),
    ('    assert True\n@pytest.mark.skip\ndef test_other(): pass\n', False),
    ('    assert True\n# def test_disabled(): pass\n', False),
    ('    assert True\n@pytest.mark.xfail\ndef test_other(): pass\n', False),
])
def test_facts(repo, body, passed):
    base = git(repo, 'rev-parse', 'HEAD')
    (repo / 'test_example.py').write_text('def test_example():\n' + body)
    head = commit(repo)
    assert gates.check_test_facts(repo, base, head, '').passed is passed
    if 'mark.' in body:
        assert gates.check_test_facts(repo, base, head, 'Allow skip and xfail').passed


@pytest.mark.parametrize('code', [0, 1, 2])
def test_groundwork(repo, monkeypatch, code):
    base = git(repo, 'rev-parse', 'HEAD')
    (repo / 'module.py').write_text('x = 1\n')
    head = commit(repo)
    calls = []

    def run(cmd, cwd, timeout_sec, *, env):
        assert env is None
        calls.append((shlex.split(cmd), cwd, timeout_sec))
        return gates.GateResult(code == 0, f'check exit {code}', '{}')

    monkeypatch.setattr(gates, 'run_check_cmd', run)
    result = gates.run_groundwork_check(repo, base, head, enabled=True)
    assert result.passed is (code == 0) and result.infra_error is (code == 2)
    assert calls == [(['groundwork', 'check', '--format', 'json', f'{base}..{head}'], repo, 120)]
    assert gates.run_groundwork_check(repo, base, head, enabled=False).passed
    assert gates.run_groundwork_check(repo, head, head, enabled=True).passed
    assert len(calls) == 1


def test_check_cmd(repo, monkeypatch):
    secret = 'a-secret-value-long-enough'
    monkeypatch.setenv('TEST_TOKEN', secret)
    result = gates.run_check_cmd('printf "$TEST_TOKEN"; exit 1', repo, 2)
    assert not result.passed and not result.infra_error and secret not in result.output
    assert gates.run_check_cmd('true', repo, 2).passed
    assert gates.run_check_cmd('exit 127', repo, 2).infra_error


@pytest.mark.parametrize('error', [ProcessLookupError, PermissionError])
def test_timeout_kills_descendant(repo, monkeypatch, error):
    real_killpg = os.killpg

    def killpg(pid, sig):
        real_killpg(pid, sig)
        raise error('macOS race')

    monkeypatch.setattr(gates.os, 'killpg', killpg)
    child = 'import time; from pathlib import Path; time.sleep(2); Path("survived").touch()'
    cmd = f'{shlex.quote(sys.executable)} -c {shlex.quote(child)} & wait'
    result = gates.run_check_cmd(cmd, repo, 1)
    assert not result.passed and result.infra_error and 'timeout' in result.summary
    time.sleep(1.2)
    assert not (repo / 'survived').exists()


def test_large_check_output(tmp_path, monkeypatch):
    secret = 'fixture-secret-for-redaction'
    monkeypatch.setenv('SERVICE_SECRET', secret)
    cmd = 'printf "start %s\\n" "$SERVICE_SECRET"; printf "%0100000d" 0; printf "\\n%s end" "$SERVICE_SECRET"'
    result = gates.run_check_cmd(cmd, tmp_path, 5)
    assert result.passed and len(result.output) <= 64 * 1024
    assert '[check output truncated]' in result.output and secret not in result.output
    assert result.output.startswith('start [REDACTED]\n') and result.output.endswith('\n[REDACTED] end')


@pytest.mark.parametrize('name', ['.venv', 'venv'])
def test_groundwork_project_env(repo, name):
    base = git(repo, 'rev-parse', 'HEAD')
    (repo / 'feature.py').touch()
    head = commit(repo)
    tool = repo / name / 'bin' / 'groundwork'
    tool.parent.mkdir(parents=True)
    tool.write_text('#!/bin/sh\necho "$VIRTUAL_ENV"\n')
    tool.chmod(0o755)
    result = gates.run_groundwork_check(repo, base, head, enabled=True, timeout_sec=2)
    assert result.passed and result.output.strip() == str(repo / name)


def test_nested_dependency_links(repo, tmp_path):
    worktree = tmp_path / 'worktree'
    git(repo, 'worktree', 'add', '--detach', str(worktree))
    for child in ('frontend', 'packages/deep', '.hidden', 'dist', 'tracked', 'missing', 'linked'):
        (repo / child / 'node_modules').mkdir(parents=True)
        if child != 'missing':
            (worktree / child).mkdir(parents=True)
    (repo / 'backend/.venv/bin').mkdir(parents=True)
    (worktree / 'backend').mkdir(parents=True)
    (repo / 'linked').rename(repo / '.real')
    (repo / 'linked').symlink_to(repo / '.real')
    (repo / 'tracked/node_modules/file').touch()
    git(repo, 'add', 'tracked')
    backend_venv = worktree / 'backend/.venv'
    frontend_mods = worktree / 'frontend/node_modules'
    assert gates.symlink_project_deps(repo, worktree) == [backend_venv, frontend_mods]
    assert backend_venv.is_symlink() and backend_venv.resolve() == repo / 'backend/.venv'
    assert frontend_mods.is_symlink() and frontend_mods.resolve() == repo / 'frontend/node_modules'
    assert gates.symlink_project_deps(repo, worktree) == []


def test_groundwork_nested_project_env(repo):
    base = git(repo, 'rev-parse', 'HEAD')
    (repo / 'backend').mkdir()
    (repo / 'backend/feature.py').touch()
    head = commit(repo)
    tool = repo / 'backend/.venv/bin/groundwork'
    tool.parent.mkdir(parents=True)
    tool.write_text('#!/bin/sh\necho "$VIRTUAL_ENV"\n')
    tool.chmod(0o755)
    result = gates.run_groundwork_check(repo, base, head, enabled=True, timeout_sec=2)
    assert result.passed and result.output.strip() == str(repo / 'backend/.venv')


@pytest.mark.parametrize('directive', ['pytest.mark.skip', 'pytest.skip(', 'unittest.skip(', 'skipIf(', 'skipUnless(',
                                       'pytest.mark.xfail', 'pytest.xfail(', 'it.skip(', 'xit(', 'xdescribe('])
def test_framework_directives(directive):
    assert gates._test_diff_findings('+' + directive, '')
    assert not gates._test_diff_findings('+assert skip_merge and skipped and xfailed', '')
