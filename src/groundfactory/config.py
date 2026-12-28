"""Load the central roster and validate task settings before execution."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """The roster or the requested task settings are invalid."""


@dataclass(frozen=True)
class DefaultsConfig:
    max_attempts: int = 3
    timeout_sec: int = 1800
    cost_cap_usd: float = 3.0
    check_timeout_sec: int = 600
    skip_merge: frozenset[str] = frozenset({'main', 'master'})
    rex_bin: str | None = None
    agy_bin: str | None = None
    claude_bin: str | None = None
    notify: str | None = None
    keep_blocked_windows: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class ContourConfig:
    default_builder: str
    gh_user: str | None = None
    fallback_critic: str | None = None
    epic_auditor: str | None = None


@dataclass(frozen=True)
class ProfileConfig:
    name: str
    driver: str
    contour: str
    model: str
    family: str
    opposite: str | None
    provider: str | None = None
    effort: str | None = None


@dataclass(frozen=True)
class ProjectConfig(DefaultsConfig):
    contour: str | None = None
    base_branch: str = 'dev'
    check_cmd: str | None = None
    groundwork_check: bool | None = None  # None means automatic detection.
    level3: bool = False
    auto_push: bool = False


@dataclass(frozen=True)
class RosterConfig:
    defaults: DefaultsConfig
    contours: dict[str, ContourConfig]
    profiles: dict[str, ProfileConfig]
    projects: dict[Path, dict[str, Any]]


def _mapping(value: object, section: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(_text(key) for key in value):
        raise ConfigError(f'{section} must be a mapping with non-empty string keys')
    return value


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _optional_text(value: object) -> bool:
    return value is None or _text(value)


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _cost(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value >= 0


def _branches(value: object) -> bool:
    return isinstance(value, list) and all(_text(branch) for branch in value)


def _boolean(value: object) -> bool:
    return isinstance(value, bool)


_SCHEMES = ('codex:', 'webhook:', 'cmd:')


def validate_target(target: str | None) -> str | None:
    if target is None:
        return None
    value = target.strip()
    if not value:
        raise ConfigError('Notify target must be non-empty')
    if value in ('none', 'auto', 'agy'):
        return value
    for prefix in _SCHEMES:
        if value.startswith(prefix):
            payload = value[len(prefix):].strip()
            if not payload:
                raise ConfigError(f'Empty notify target for {prefix}')
            if prefix == 'webhook:' and not payload.startswith(('http://', 'https://')):
                raise ConfigError('Webhook notify target must start with http:// or https://')
            return f'{prefix}{payload}'
    raise ConfigError(f'Unknown notify target: {value}')


_LIMITS = {
    'max_attempts': _positive_int, 'timeout_sec': _positive_int,
    'cost_cap_usd': _cost, 'skip_merge': _branches, 'keep_blocked_windows': _boolean,
    'notify': _optional_text,
}
_DEFAULTS = {
    **_LIMITS, 'check_timeout_sec': _positive_int,
    'rex_bin': _optional_text, 'agy_bin': _optional_text,
    'claude_bin': _optional_text,
}
_PROJECT = {
    **_LIMITS, 'contour': _text, 'base_branch': _text, 'check_cmd': _text,
    'groundwork_check': _boolean, 'level3': _boolean, 'auto_push': _boolean,
}
_CONTOUR = {'default_builder': _text, 'gh_user': _optional_text,
            'fallback_critic': _optional_text, 'epic_auditor': _optional_text}
_PROFILE = {
    'driver': _text, 'contour': _text, 'model': _text, 'family': _text,
    'opposite': _optional_text, 'provider': _optional_text, 'effort': _optional_text,
}


def _options(value: object, rules: Mapping[str, Callable[[object], bool]], section: str) -> dict[str, Any]:
    options = _mapping(value, section).copy()
    for key, item in options.items():
        if key not in rules:
            raise ConfigError(f'unknown setting: {section}.{key}')
        if not rules[key](item):
            raise ConfigError(f'invalid value for {section}.{key}')
    if 'notify' in options:
        options['notify'] = validate_target(options['notify'])
    if 'skip_merge' in options:
        options['skip_merge'] = frozenset(options['skip_merge'])
    return options


def _canonical(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f'invalid path {path}: {exc}') from exc


def _profile(roster: RosterConfig, name: str, contour: str) -> ProfileConfig:
    profile = roster.profiles.get(name)
    if profile is None:
        raise ConfigError(f'unknown profile: {name!r}')
    if profile.contour != contour:
        raise ConfigError(f'profile {name!r} has contour {profile.contour!r}, expected {contour!r}')
    return profile


def _critic(roster: RosterConfig, builder: ProfileConfig, name: str) -> ProfileConfig:
    critic = _profile(roster, name, builder.contour)
    if builder.family == critic.family:
        raise ConfigError(f'critic {name!r} must have a different family from builder {builder.name!r}')
    return critic


def _task_contour(roster: RosterConfig, project: ProjectConfig, name: str) -> ContourConfig:
    contour = roster.contours.get(name)
    if contour is None:
        raise ConfigError(f'unknown contour: {name!r}')
    if project.contour is not None and project.contour != name:
        raise ConfigError(f'task contour {name!r} does not match project contour {project.contour!r}')
    return contour


def _read_projects(raw: object, contours: dict[str, ContourConfig]) -> dict[Path, dict[str, Any]]:
    projects: dict[Path, dict[str, Any]] = {}
    for key, value in _mapping(raw, 'projects').items():
        path = _canonical(Path(key))
        if path in projects:
            raise ConfigError(f'duplicate canonical project path: {path}')
        options = _options(value, _PROJECT, f'projects[{key}]')
        if 'contour' in options and options['contour'] not in contours:
            raise ConfigError(f'unknown project contour: {options["contour"]!r}')
        projects[path] = options
    return projects


def _validate_profiles(roster: RosterConfig) -> None:
    for name, contour in roster.contours.items():
        for profile_name in filter(None, (contour.default_builder, contour.fallback_critic, contour.epic_auditor)):
            _profile(roster, profile_name, name)
    for profile in roster.profiles.values():
        if profile.contour not in roster.contours:
            raise ConfigError(f'unknown contour for profile {profile.name!r}: {profile.contour!r}')
        if profile.opposite is not None:
            _critic(roster, profile, profile.opposite)


def _parse_roster(raw: object) -> RosterConfig:
    data = _mapping(raw, 'roster')
    unknown = data.keys() - {'defaults', 'contours', 'profiles', 'projects'}
    if unknown:
        raise ConfigError(f'unknown roster sections: {", ".join(sorted(unknown))}')
    defaults = DefaultsConfig(**_options(data.get('defaults', {}), _DEFAULTS, 'defaults'))
    contours = {name: ContourConfig(**_options(value, _CONTOUR, f'contours.{name}'))
                for name, value in _mapping(data.get('contours'), 'contours').items()}
    if not contours or contours.keys() - {'personal', 'work'}:
        raise ConfigError('contours must define personal and/or work')
    profiles = {name: ProfileConfig(name, **({'opposite': None} | _options(value, _PROFILE, f'profiles.{name}')))
                for name, value in _mapping(data.get('profiles'), 'profiles').items()}
    roster = RosterConfig(defaults, contours, profiles, _read_projects(data.get('projects', {}), contours))
    _validate_profiles(roster)
    return roster


def load_roster(path: Path | None = None) -> RosterConfig:
    """Read a roster or report how to install the example configuration."""
    import yaml

    location = path if path is not None else Path('~/.groundfactory/roster.yaml')
    try:
        return _parse_roster(yaml.safe_load(location.expanduser().read_text(encoding='utf-8')))
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError, yaml.YAMLError) as exc:
        raise ConfigError(f'Cannot load roster {location}: {exc}. Copy roster.example.yaml and adjust it.') from exc


def resolve_project(roster: RosterConfig, repo_path: Path) -> ProjectConfig:
    """Apply project overrides without removing any protected branch."""
    overrides = roster.projects.get(_canonical(repo_path), {})
    settings = asdict(roster.defaults) | overrides
    settings['skip_merge'] = roster.defaults.skip_merge | overrides.get('skip_merge', frozenset()) | {'main'}
    return ProjectConfig(**settings)


def validate_task_config(
    roster: RosterConfig, *, repo_path: Path, contour: str, base_branch: str, task_class: str,
    builder_name: str | None, critic_name: str | None,
) -> tuple[ProfileConfig, ProfileConfig | None]:
    """Return the allowed profiles for the task, or raise ConfigError."""
    project = resolve_project(roster, repo_path)
    if base_branch in project.skip_merge:
        raise ConfigError(f'base branch {base_branch!r} is protected by skip_merge')
    contour_config = _task_contour(roster, project, contour)
    if task_class not in {'S', 'M', 'L'}:
        raise ConfigError(f'unknown task class: {task_class!r}')
    builder = _profile(roster, contour_config.default_builder if builder_name is None else builder_name, contour)
    if task_class == 'S':
        if critic_name is not None:
            raise ConfigError('class S does not allow an explicit critic')
        return builder, None
    name = builder.opposite if critic_name is None else critic_name
    if name is None:
        raise ConfigError(f'builder {builder.name!r} has no opposite; specify a critic')
    return builder, _critic(roster, builder, name)
