from pathlib import Path

import pytest
import yaml

from groundfactory.config import (
    ConfigError,
    load_roster,
    resolve_project,
    validate_task_config,
)

EXAMPLE = Path(__file__).resolve().parents[1] / 'roster.example.yaml'


@pytest.fixture
def roster():
    return load_roster(EXAMPLE)


def test_load_example(roster):
    assert set(roster.contours) == {'personal', 'work'}
    assert set(roster.profiles) == {'astra_med', 'sol_med', 'deepseek_low', 'work_astra', 'work_minimax'}
    assert roster.defaults.max_attempts == 3
    assert roster.defaults.timeout_sec == 1800
    assert roster.defaults.cost_cap_usd == 3.0
    assert roster.defaults.check_timeout_sec == 600
    assert roster.defaults.agy_bin is None


def test_default_path(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    with pytest.raises(ConfigError, match=r'roster\.example\.yaml'):
        load_roster()
    path = tmp_path / '.groundfactory' / 'roster.yaml'
    path.parent.mkdir()
    path.write_bytes(EXAMPLE.read_bytes())
    assert load_roster() == load_roster(EXAMPLE)


@pytest.mark.parametrize('content', ['[', '[]', 'defaults: []', 'defaults: {skip_merge: main}'])
def test_invalid_roster(tmp_path, content):
    path = tmp_path / 'roster.yaml'
    path.write_text(content, encoding='utf-8')
    with pytest.raises(ConfigError, match=r'roster\.example\.yaml'):
        load_roster(path)


def validate(roster, repo_path, **overrides):
    args = {'contour': 'personal', 'base_branch': 'dev', 'task_class': 'M', 'builder_name': None, 'critic_name': None}
    return validate_task_config(roster, repo_path=repo_path, **(args | overrides))


def test_project_overrides_and_protected_branches(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(repo, target_is_directory=True)
    data = yaml.safe_load(EXAMPLE.read_text(encoding='utf-8'))
    data['projects'] = {str(alias): {'contour': 'work', 'skip_merge': ['release'], 'timeout_sec': 900}}
    path = tmp_path / 'roster.yaml'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    roster = load_roster(path)
    project = resolve_project(roster, repo)
    assert project.skip_merge == frozenset({'main', 'master', 'release'})
    assert project.timeout_sec == 900
    assert project.max_attempts == roster.defaults.max_attempts
    assert resolve_project(roster, tmp_path).skip_merge == frozenset({'main', 'master'})
    with pytest.raises(ConfigError, match='contour'):
        validate(roster, repo)
    for branch in ('main', 'master', 'release'):
        with pytest.raises(ConfigError, match='skip_merge'):
            validate(roster, repo, contour='work', base_branch=branch)


@pytest.mark.parametrize(('overrides', 'message'), [
    ({'base_branch': 'main'}, 'skip_merge'),
    ({'contour': 'work', 'builder_name': 'astra_med'}, 'contour'),
    ({'critic_name': 'work_minimax'}, 'contour'),
    ({'critic_name': 'sol_med'}, 'family'),
    ({'task_class': 'S', 'critic_name': 'deepseek_low'}, 'critic'),
])
def test_reject_invalid_task(roster, tmp_path, overrides, message):
    with pytest.raises(ConfigError, match=message):
        validate(roster, tmp_path, **overrides)


@pytest.mark.parametrize('task_class', ['M', 'L'])
def test_select_opposite(roster, tmp_path, task_class):
    builder, critic = validate(roster, tmp_path, task_class=task_class)
    assert builder.name == 'astra_med'
    assert critic == roster.profiles['deepseek_low']
    assert critic.family != builder.family


def test_small_task_has_no_critic(roster, tmp_path):
    builder, critic = validate(roster, tmp_path, task_class='S', contour='work')
    assert builder.name == 'work_astra'
    assert critic is None


@pytest.mark.parametrize('key', ['fallback_critic', 'epic_auditor'])
@pytest.mark.parametrize('name', ['sol_med', 'missing', 'work_minimax'])
def test_contour_reviewer(tmp_path, key, name):
    data = yaml.safe_load(EXAMPLE.read_text())
    data['contours']['personal'][key] = name
    path = tmp_path / 'roster.yaml'
    path.write_text(yaml.safe_dump(data))
    if name == 'sol_med':
        assert getattr(load_roster(path).contours['personal'], key) == name
    else:
        with pytest.raises(ConfigError, match=name):
            load_roster(path)


@pytest.mark.parametrize('value', [None, '/opt/bin/agy', ' '])
def test_agy_bin(tmp_path, value):
    data = yaml.safe_load(EXAMPLE.read_text())
    data['defaults']['agy_bin'] = value
    path = tmp_path / 'roster.yaml'
    path.write_text(yaml.safe_dump(data))
    if value == ' ':
        with pytest.raises(ConfigError, match='defaults.agy_bin'):
            load_roster(path)
    else:
        assert load_roster(path).defaults.agy_bin == value


def test_window_retention_override(tmp_path, roster):
    assert not roster.defaults.keep_blocked_windows
    data = yaml.safe_load(EXAMPLE.read_text())
    data['defaults']['keep_blocked_windows'] = True
    data['projects'] = {str(tmp_path): {'keep_blocked_windows': False}}
    path = tmp_path / 'roster.yaml'
    path.write_text(yaml.safe_dump(data))
    loaded = load_roster(path)
    assert resolve_project(loaded, tmp_path.parent).keep_blocked_windows
    assert not resolve_project(loaded, tmp_path).keep_blocked_windows
