"""Proactive event emission, push adapters, and blocking wait for external callers."""

import fcntl
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import closing, suppress
from http.client import HTTPException
from pathlib import Path
from threading import Thread
from typing import Any

from groundfactory.config import ConfigError, resolve_project, validate_target
from groundfactory.drivers import redact_secrets
from groundfactory.ledger import Ledger, RunRecord, TaskRecord
from groundfactory.runner import RunnerDeps, RunOutcome


def resolve_target(cli_target: str | None, default_target: str | None,
                   env: Mapping[str, str] | None = None) -> str | None:
    raw = validate_target(cli_target) if cli_target is not None else validate_target(default_target)
    if raw in (None, 'none'):
        return None
    if raw != 'auto':
        return raw
    source = os.environ if env is None else env
    if thread_id := (source.get('CODEX_THREAD_ID') or '').strip():
        return f'codex:{thread_id}'
    if (source.get('ANTIGRAVITY_CONVERSATION_ID') or '').strip():
        return 'agy'
    return None


def epic_tasks(identifier: str, task: TaskRecord | None, ledger: Ledger) -> list[TaskRecord]:
    if task and not task.epic_id:
        raise ConfigError('Task is not part of an epic')
    tasks = ledger.list_tasks(epic_id=task.epic_id if task else identifier)
    if not tasks:
        raise ConfigError(f'Unknown epic: {identifier}')
    return tasks


def epic_status(tasks: list[TaskRecord], latest: RunRecord | None,
                runs_for: Callable[[str], list[RunRecord]]) -> str:
    if any(t.status == 'blocked' for t in tasks):
        return 'blocked'
    if not all(t.status == 'merged' for t in tasks):
        return 'in_progress'
    if latest and latest.outcome != 'pass' and not _audit_fixed(tasks, latest, runs_for):
        return 'blocked'
    return 'merged'


def _audit_fixed(tasks: list[TaskRecord], latest: RunRecord, runs_for: Callable[[str], list[RunRecord]]) -> bool:
    title = f'Epic audit fixes ({str(tasks[0].epic_id)[:6]})'
    return any(r.id > latest.id and r.role == 'oracle' and r.head_sha == t.merged_sha
               for t in tasks if t.title == title for r in runs_for(t.id))


def _latest_audit(ledger: Ledger, epic_id: str) -> RunRecord | None:
    row = ledger.conn.execute('''SELECT runs.* FROM runs JOIN tasks ON tasks.id = runs.task_id
        WHERE tasks.epic_id = ? AND runs.role = 'epic_audit' ORDER BY runs.id DESC LIMIT 1''', (epic_id,)).fetchone()
    return RunRecord(**row) if row else None


def _latest_summary(ledger: Ledger, task_id: str) -> str:
    row = ledger.conn.execute('SELECT summary FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1',
                              (task_id,)).fetchone()
    return redact_secrets(row[0]).strip()[:1500] if row else ''


def _pick_focus(tasks: list[TaskRecord]) -> TaskRecord:
    for status in ('blocked', 'running', 'ready'):
        match = next((t for t in tasks if t.status == status), None)
        if match is not None:
            return match
    return tasks[-1]


def _event_name(status: str, is_epic: bool) -> str:
    prefix = 'epic' if is_epic else 'task'
    return f'{prefix}_done' if status == 'merged' else f'{prefix}_{status}'


def _resume_cmd(focus: TaskRecord, is_epic: bool, audit_blocked: bool) -> str:
    flags = ' --epic' if is_epic else ''
    if audit_blocked:
        flags += ' --audit'
    target = focus.epic_id if is_epic else focus.id
    return f'gf run{flags} --retry --note "<decision>" {target}'


def _event_state(tasks: list[TaskRecord], ledger: Ledger, focus: TaskRecord,
                 is_epic: bool, reason: str | None) -> tuple[str, str | None]:
    if reason is not None:
        return 'blocked', reason
    if not is_epic or not focus.epic_id:
        return focus.status, focus.blocked_reason
    latest = _latest_audit(ledger, focus.epic_id)
    status = epic_status(tasks, latest, ledger.list_runs)
    if status == 'blocked' and focus.status == 'merged' and latest:
        return status, f'epic_audit: {latest.outcome}'
    return status, focus.blocked_reason


def build_event(tasks: list[TaskRecord], ledger: Ledger, *,
                is_epic: bool, blocked_reason: str | None = None) -> dict[str, Any]:
    focus = _pick_focus(tasks)
    status, reason = _event_state(tasks, ledger, focus, is_epic, blocked_reason)
    return {
        'event': _event_name(status, is_epic),
        'epic_id': focus.epic_id if is_epic else None,
        'task_id': focus.id,
        'repo_path': focus.repo_path,
        'status': status,
        'blocked_reason': reason,
        'phases_merged': sum(t.status == 'merged' for t in tasks),
        'phases_total': len(tasks),
        'summary': _latest_summary(ledger, focus.id),
        'resume_cmd': _resume_cmd(focus, is_epic, focus.status == 'merged') if status == 'blocked' else None,
    }


def format_message(event: Mapping[str, Any]) -> str:
    target = event.get('epic_id') or event.get('task_id')
    if event['status'] == 'unknown':
        return f'[groundfactory] timeout ({target}): ledger busy'
    lines = [
        f"[groundfactory] {event['event']} ({target})",
        f"repo: {event['repo_path']}",
        f"phases: {event['phases_merged']}/{event['phases_total']} | status: {event['status']}",
    ]
    if event.get('blocked_reason'):
        lines.append(f"reason: {event['blocked_reason']}")
    if event.get('summary'):
        lines.append(f"summary:\n{event['summary']}")
    if event.get('resume_cmd'):
        lines.append(f"resume: {event['resume_cmd']}")
    return '\n'.join(lines)


def _deliver_codex(thread_id: str, text: str, timeout: float) -> str | None:
    proc = subprocess.run(
        ['codex', 'queue', '--thread', thread_id, '--message', text, '--resume'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
    )
    return f'codex queue failed ({proc.returncode})' if proc.returncode else None


def _post(req: urllib.request.Request, adapter: str, timeout: float) -> str | None:
    response: Future[int] = Future()

    def send() -> None:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as reply:
                status = reply.status
            response.set_result(status)
        except (HTTPException, OSError, ValueError, RuntimeError) as exc:
            response.set_exception(exc)

    Thread(target=send, daemon=True).start()
    status = response.result(timeout=timeout)
    return f'{adapter} notify HTTP {status}' if status >= 400 else None


def _deliver_agy(event: Mapping[str, Any], text: str, env: Mapping[str, str], timeout: float) -> str | None:
    addr = (env.get('ANTIGRAVITY_LS_ADDRESS') or '').strip()
    csrf = (env.get('ANTIGRAVITY_CSRF_TOKEN') or '').strip()
    if not addr or not csrf:
        return 'agy notify skipped: missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN'
    payload: dict[str, Any] = {
        'title': f"groundfactory: {event['event']}",
        'tags': ['groundfactory'],
        'prompt': [{'text': text}],
    }
    if project_id := (env.get('ANTIGRAVITY_PROJECT_ID') or '').strip():
        payload['projectId'] = project_id
    req = urllib.request.Request(
        f'http://{addr}/product.v1.ConversationService/CreateConversation',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
            'x-antigravity-csrf-token': csrf,
        },
        method='POST',
    )
    return _post(req, 'agy', timeout)


def _deliver_webhook(url: str, event: Mapping[str, Any], timeout: float) -> str | None:
    req = urllib.request.Request(
        url,
        data=json.dumps(dict(event), ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    return _post(req, 'webhook', timeout)


def _deliver_cmd(command: str, event: Mapping[str, Any], env: Mapping[str, str], timeout: float) -> str | None:
    child_env = dict(env) | {
        'GF_EVENT': str(event['event']),
        'GF_STATUS': str(event['status']),
        'GF_TASK_ID': str(event['task_id']),
        'GF_EPIC_ID': str(event.get('epic_id') or ''),
        'GF_REPO_PATH': str(event['repo_path']),
    }
    with subprocess.Popen(['/bin/sh', '-c', command], env=child_env, start_new_session=True,
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            proc.communicate(json.dumps(dict(event), ensure_ascii=False).encode('utf-8'), timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            return 'cmd notify timed out'
    return f'cmd notify failed ({proc.returncode})' if proc.returncode else None


def deliver(target: str, event: Mapping[str, Any], *,
            env: Mapping[str, str] | None = None, timeout: float = 15.0) -> str | None:
    source = os.environ if env is None else env
    text = format_message(event)
    try:
        if target == 'agy':
            return _deliver_agy(event, text, source, timeout)
        if target.startswith('codex:'):
            return _deliver_codex(target[len('codex:'):], text, timeout)
        if target.startswith('webhook:'):
            return _deliver_webhook(target[len('webhook:'):], event, timeout)
        if target.startswith('cmd:'):
            return _deliver_cmd(target[len('cmd:'):], event, source, timeout)
        return f'Unsupported notify target: {target}'
    except (TimeoutError, subprocess.TimeoutExpired):
        return 'notify delivery timed out'
    except (HTTPException, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return f'notify delivery error: {type(exc).__name__}'


def _record_warning(home: Path, task_id: str, message: str) -> None:
    with suppress(OSError):
        print(f'[gf] notify warning: {message}', file=sys.stderr, flush=True)
    with suppress(OSError):
        log_dir = home / 'logs' / task_id
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / 'warnings.log').open('a', encoding='utf-8') as handle:
            handle.write(redact_secrets(message) + '\n')


def _run_event(first: TaskRecord, ledger: Ledger, outcomes: list[RunOutcome] | None,
               is_epic: bool) -> dict[str, Any]:
    refreshed = epic_tasks(first.id, first, ledger) if is_epic else [ledger.get_task(first.id) or first]
    blocked = next((o.blocked_reason for o in outcomes or [] if o.status == 'blocked'), None)
    return build_event(refreshed, ledger, is_epic=is_epic, blocked_reason=blocked)


def emit_run_result(deps: RunnerDeps, cli_target: str | None, first: TaskRecord,
                    outcomes: list[RunOutcome] | None, *, is_epic: bool) -> None:
    if outcomes == [] or cli_target == 'none':
        return
    try:
        event = _run_event(first, deps.ledger, outcomes, is_epic)
        if outcomes is None and not str(event['blocked_reason']).startswith('internal_error:'):
            return
        default = resolve_project(deps.roster, Path(event['repo_path'])).notify if cli_target is None else None
        target = resolve_target(cli_target, default)
        if target and (err := deliver(target, event)):
            _record_warning(deps.base_dir, event['task_id'], err)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        _record_warning(deps.base_dir, first.id, f'notify failed: {type(exc).__name__}')


def _audit_running(home: Path, epic_id: str) -> bool:
    path = home / 'locks' / f'task_epic_{epic_id}.lock'
    try:
        with path.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def _poll(db: Path, identifier: str, is_epic: bool, deadline: float | None) -> dict[str, Any]:
    with closing(Ledger(db, read_only=True)) as ledger:
        if deadline is not None:
            millis = int(max(0, min(5, deadline - time.monotonic())) * 1000)
            ledger.conn.execute(f'PRAGMA busy_timeout={millis}')
        task = ledger.get_task(identifier)
        if is_epic:
            tasks = epic_tasks(identifier, task, ledger)
        elif task is not None:
            tasks = [task]
        else:
            raise ConfigError(f'Unknown task: {identifier}')
        auditing = is_epic and _audit_running(db.parent, str(tasks[0].epic_id))
        event = build_event(tasks, ledger, is_epic=is_epic)
        if auditing:
            event.update(event='epic_in_progress', status='in_progress', blocked_reason=None, resume_cmd=None)
        return event


def _wait_event(db: Path, identifier: str, is_epic: bool, deadline: float | None) -> dict[str, Any]:
    try:
        return _poll(db, identifier, is_epic, deadline)
    except sqlite3.OperationalError as exc:
        if deadline is None or exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        return {'event': 'waiting', 'task_id': identifier, 'status': 'unknown'}


def _wait_deadline(timeout: float, interval: float) -> float | None:
    if not math.isfinite(timeout) or timeout < 0:
        raise ConfigError('--timeout must be finite and >= 0')
    if not math.isfinite(interval) or interval <= 0:
        raise ConfigError('--interval must be finite and > 0')
    return None if timeout == 0 else time.monotonic() + timeout


def wait_for_target(db: Path, identifier: str, *, is_epic: bool,
                    timeout: float = 0.0, interval: float = 2.0) -> tuple[dict[str, Any], int]:
    deadline = _wait_deadline(timeout, interval)
    while True:
        event = _wait_event(db, identifier, is_epic, deadline)
        if event['status'] == 'merged':
            return event, 0
        if event['status'] == 'blocked':
            return event, 1
        remaining = interval if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            return event | {'event': 'timeout'}, 124
        time.sleep(min(interval, remaining))
