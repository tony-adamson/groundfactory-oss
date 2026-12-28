"""Command and output adapters for the supported agent CLIs."""

import json
import math
import os
import re
import shlex
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from groundfactory.config import ProfileConfig


def secret_values(env: Mapping[str, str]) -> set[str]:
    return {v for k, v in env.items()
            if k.endswith(('_KEY', '_TOKEN', '_SECRET')) and len(v) >= 16}


def redact_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    for value in sorted(secret_values(os.environ if env is None else env), key=len, reverse=True):
        text = text.replace(value, '[REDACTED]')
    return text


@dataclass(frozen=True)
class DriverResult:
    ok: bool
    session_id: str | None
    model: str | None
    text: str
    cost_usd: float | None
    error_kind: str | None


class Driver(Protocol):
    def prepare_session(self, profile: ProfileConfig, cwd: Path, log_dir: Path) -> str | None: ...
    def build_command(self, profile: ProfileConfig, role: str, cwd: Path, *, session_id: str | None,
                      attempt: int, log_dir: Path) -> list[str]: ...
    def parse_result(self, stdout_path: Path, stderr_path: Path, exit_code: int, requested_model: str) -> DriverResult: ...
    def resume_hint(self, session_id: str | None, log_dir: Path) -> str | None: ...


def _events(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if line.strip():
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError('expected JSON object')
                yield event


def _cost(value: Any) -> float | None:
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
        raise ValueError('invalid cost')
    return value


def _quota(text: str) -> bool:
    return bool(re.search(r'\b429\b|usage[ _]limit|rate[ _]limit|quota exceeded', text, re.IGNORECASE))


class _Adapter:
    def prepare_session(self, profile: ProfileConfig, cwd: Path, log_dir: Path) -> str | None:
        return None

    def resume_hint(self, session_id: str | None, log_dir: Path) -> str | None:
        return None

    def _parse(self, events: Iterator[dict[str, Any]], requested_model: str) -> DriverResult:
        raise NotImplementedError

    def parse_result(self, stdout_path: Path, stderr_path: Path, exit_code: int, requested_model: str) -> DriverResult:
        stderr = ''
        try:
            stderr = stderr_path.read_text(encoding='utf-8', errors='replace').strip()
            result = self._parse(_events(stdout_path), requested_model)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError) as exc:
            result = DriverResult(False, None, None, f'Invalid driver output: {exc}', None, 'invalid_output')
        kind = 'quota' if (exit_code or not result.ok) and _quota(stderr) else result.error_kind
        if exit_code or kind:
            details = [result.text, stderr, f'exit code {exit_code}' if exit_code else '']
            return replace(result, ok=False, error_kind=kind or 'exit_error',
                           text=redact_secrets('\n'.join(filter(None, details))))
        return result


def _option(flag: str, value: str | None) -> list[str]:
    return [flag, value] if value else []


class FreehandDriver(_Adapter):
    def build_command(self, profile: ProfileConfig, role: str, cwd: Path, *, session_id: str | None,
                      attempt: int, log_dir: Path) -> list[str]:
        return ['freehand', '-p', '-', '--json', '--model', profile.model, *_option('--effort', profile.effort)]

    def _parse(self, events: Iterator[dict[str, Any]], requested_model: str) -> DriverResult:
        session = None
        final = {}
        for event in events:
            if event.get('type') == 'session':
                session = event.get('id')
            elif event.get('type') == 'result':
                final = event
        status = final.get('status') or 'missing_status'
        kind = 'quota' if status == 'stopped_usage_limit' else status
        return DriverResult(status == 'done', session, final.get('model'), final.get('summary') or '',
                            _cost((final.get('usage') or {}).get('cost_usd')), None if status == 'done' else kind)

    def resume_hint(self, session_id: str | None, log_dir: Path) -> str | None:
        return shlex.join(['freehand', '--resume', session_id]) if session_id else None


def _pi_message(message: dict[str, Any], requested_model: str) -> DriverResult:
    model = message.get('model')
    cost = _cost(message.get('usage', {}).get('cost', {}).get('total'))
    text = ''.join(part['text'] for part in message.get('content', []) if part.get('type') == 'text')
    error = message.get('errorMessage', '')
    kind = None
    if _quota(str(error)):
        kind = 'quota'
    elif message.get('stopReason') == 'error':
        kind = 'error'
    elif model != requested_model:
        kind = 'model_mismatch'
    elif error or message.get('stopReason') == 'aborted':
        kind = 'error'
    return DriverResult(kind is None, None, model, error or text, cost, kind)


class PiDriver(_Adapter):
    def build_command(self, profile: ProfileConfig, role: str, cwd: Path, *, session_id: str | None,
                      attempt: int, log_dir: Path) -> list[str]:
        tools = 'read,grep,find,ls' if role in ('critic', 'epic_audit') else 'read'
        flags = ['--no-tools'] if role == 'spec_review' else ['--tools', tools]
        flags += ['--no-mcp', '--no-context-files', '--no-skills', '--no-extensions']
        return ['pi', '--mode', 'json', '-p', *_option('--provider', profile.provider), '--model', profile.model,
                *_option('--thinking', profile.effort), '--session-dir', str(log_dir / 'pi-sessions'),
                *(flags if role in ('critic', 'sabotage', 'epic_audit', 'spec_review') else [])]

    def _parse(self, events: Iterator[dict[str, Any]], requested_model: str) -> DriverResult:
        session = None
        last = DriverResult(False, None, None, '', None, 'missing_message')
        failure = None
        total = None
        for event in events:
            if event.get('type') == 'session':
                session = event.get('id')
            message = event.get('message', {})
            if event.get('type') == 'message_end' and message.get('role') == 'assistant':
                last = _pi_message(message, requested_model)
                if last.cost_usd is not None:
                    total = (total or 0) + last.cost_usd
                if not last.ok:
                    failure = last
        return replace(failure or last, session_id=session, cost_usd=total)

    def resume_hint(self, session_id: str | None, log_dir: Path) -> str | None:
        if session_id:
            for path in (log_dir / 'pi-sessions').rglob('*.jsonl'):
                if path.stem == session_id or path.stem.endswith('_' + session_id):
                    return shlex.join(['pi', '--session', str(path)])
        return None


def find_claude_bin(configured: str | None) -> str:
    path = Path(configured).expanduser() if configured else Path.home() / 'bin' / 'claude'
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError(f'safe claude wrapper not found or not executable: {path}')
    return str(path)


def _claude_model(usage: object) -> str | None:
    if not isinstance(usage, dict) or not usage:
        return None
    name, info = next(iter(usage.items()))
    canonical = info.get('canonicalModel') if isinstance(info, dict) else None
    return canonical if isinstance(canonical, str) and canonical else (name if isinstance(name, str) else None)


class ClaudeDriver(_Adapter):
    def __init__(self, claude_bin: str | None = None):
        self.binary = find_claude_bin(claude_bin)

    def build_command(self, profile: ProfileConfig, role: str, cwd: Path, *, session_id: str | None,
                      attempt: int, log_dir: Path) -> list[str]:
        cmd = [self.binary, '-p', '--output-format', 'json', '--model', profile.model, *_option('--effort', profile.effort)]
        if role in ('critic', 'sabotage', 'epic_audit', 'spec_review'):
            tools = 'Read,Grep,Glob' if role in ('critic', 'epic_audit') else ''
            cmd += ['--tools', tools, '--restricted', '--strict-mcp-config',
                    '--disable-slash-commands', '--no-session-persistence']
        return cmd

    def _parse(self, events: Iterator[dict[str, Any]], requested_model: str) -> DriverResult:
        final = next((ev for ev in reversed(list(events)) if ev.get('type') == 'result'), {})
        if not final:
            raise ValueError('missing result event')
        raw_result = final.get('result')
        text = raw_result if isinstance(raw_result, str) else ''
        ok = final.get('is_error') is False and final.get('subtype') == 'success'
        kind = None if ok else ('quota' if final.get('api_error_status') == 429 or _quota(text)
                                else str(final.get('subtype') or 'error'))
        return DriverResult(ok, final.get('session_id'), _claude_model(final.get('modelUsage')),
                            text, _cost(final.get('total_cost_usd')), kind)


def get_driver(name: str, *, claude_bin: str | None = None) -> Driver:
    if name == 'freehand':
        return FreehandDriver()
    if name == 'pi':
        return PiDriver()
    if name == 'claude':
        return ClaudeDriver(claude_bin)
    raise ValueError(f'unknown driver: {name}')
