"""Persistent planning conversations. The caller supplies the project's turn timeout."""

import json
import mmap
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp
from uuid import uuid4

from groundfactory.drivers import redact_secrets
from groundfactory.fileio import read_bounded, regular_file
from groundfactory.rex import RexClient
from groundfactory.runner import TaskLockedError, task_lock
from groundfactory.terminal import run_terminal

_MAX_FILE = 16 << 20
_ARTIFACTS = ('BRIEF.md', 'CURRENT_STATE.md', 'GRILL.md', 'SOLUTION.md', 'plan.md')


@dataclass(frozen=True)
class AgyResult:
    ok: bool
    conversation_id: str | None
    status: str | None
    response: str
    error: str | None
    duration_seconds: float | None
    usage: dict | None


def find_agy_bin(configured: str | None) -> str:
    path = shutil.which(os.path.expanduser(configured or 'agy'))
    if path is None:
        raise FileNotFoundError(redact_secrets(configured or 'agy'))
    return os.path.abspath(path)


def read_intake_file(path: Path, limit: int | None = None) -> str:
    limit = _MAX_FILE if limit is None else min(limit, _MAX_FILE)
    return read_bounded(path, limit).decode('utf-8', 'replace')


def _safe(value):
    if isinstance(value, dict):
        return {_safe(k): _safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    return redact_secrets(value) if isinstance(value, str) else value


def _result_lines(path: Path):
    # Inspect at most 128 MiB of completed stdout, without allocating oversized lines.
    with regular_file(path) as stream:
        size = os.fstat(stream.fileno()).st_size
        if not size:
            return
        offset = max(0, size - (128 << 20)) // mmap.ALLOCATIONGRANULARITY * mmap.ALLOCATIONGRANULARITY
        with mmap.mmap(stream.fileno(), size - offset, access=mmap.ACCESS_READ, offset=offset) as data:
            end = len(data)
            while end > 0:
                newline = data.rfind(b'\n', 0, end)
                if newline < 0 and offset:
                    raise ValueError('No valid result within the stdout scan limit')
                if end - newline - 1 <= _MAX_FILE:
                    yield data[newline + 1:end]
                end = newline


def _record(path: Path) -> dict:
    for line in _result_lines(path):
        with suppress(ValueError, RecursionError):
            obj = json.loads(line)
            if isinstance(obj, dict) and isinstance(cid := obj.get('conversation_id'), str) and cid.strip():
                return _safe(obj)
    return {}


def _parse_error(obj: dict, stderr_path: Path, exit_code: int) -> str:
    denied = obj.get('denied_actions')
    detail = f'denied_actions: {denied}' if denied else (obj.get('status') or 'no valid agy result')
    with suppress(OSError, ValueError):
        detail = redact_secrets(read_intake_file(stderr_path))[-8192:] or detail
    return f'agy exit {exit_code}: {detail}'


def parse_agy_output(stdout_path: Path, stderr_path: Path, exit_code: int) -> AgyResult:
    try:
        obj = _record(stdout_path)
    except OSError:
        obj = {}
    except ValueError as exc:
        obj = {'error': str(exc)}
    ok = exit_code == 0 and obj.get('status') in ('OK', 'SUCCESS') and not obj.get('denied_actions')
    error = obj.get('error') or (None if ok else _parse_error(obj, stderr_path, exit_code))
    return AgyResult(ok, obj.get('conversation_id'), obj.get('status'), obj.get('response', ''),
                     redact_secrets(str(error)) if error else None, obj.get('duration_seconds'), obj.get('usage'))


def detect_stage(intake_dir: Path) -> str:
    for name, stage in [('plan.md', 'plan_ready'), ('SOLUTION.md', 'solution_ready'), ('GRILL.md', 'grill')]:
        if not (intake_dir / name).is_symlink() and (intake_dir / name).is_file():
            return stage
    return 'started'


def _directory(base: Path, intake_id: str) -> Path:
    if not re.fullmatch(r'[\w-][\w.-]{0,127}', intake_id) or redact_secrets(intake_id) != intake_id:
        raise ValueError('Invalid intake id')
    directory = base.resolve() / 'intake' / intake_id
    if directory.parent.is_symlink() or directory.is_symlink():
        raise ValueError('Symlink in intake path')
    return directory


def _write(pathname: Path, text: str) -> None:
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=pathname.parent, delete=False) as tmp:
        path = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            os.replace(path, pathname)
        finally:
            path.unlink(missing_ok=True)


def _save(directory: Path, state: dict) -> dict:
    state = _safe(state)
    data = json.dumps(state, ensure_ascii=False)
    if len(data.encode()) > _MAX_FILE:
        state.update(response='', usage=None, result_truncated=True, ok=False, error='Result exceeds state size limit')
        data = json.dumps(state, ensure_ascii=False)
        if len(data.encode()) > _MAX_FILE:
            raise ValueError('Intake metadata exceeds size limit')
    _write(directory / 'state.json', data)
    return state


def _artifact_error(source: Path, target: Path) -> None:
    report = f'{target.name}: unreadable or oversized artifact'
    with suppress(OSError, ValueError), regular_file(source) as stream:
        prefix = stream.read(min(_MAX_FILE, 64 << 10)).decode('utf-8', 'replace')
        # Do not expose a partial environment secret cut off at the read boundary.
        guard = max((len(v) for v in os.environ.values()), default=0) + 1
        report += '\nTruncated preview:\n' + redact_secrets(prefix)[:-guard]
    _write(target.with_suffix('.error'), report)
    if source == target:
        target.unlink(missing_ok=True)


def _publish(source: Path, target: Path, *, artifact: bool = False) -> None:
    try:
        text = read_intake_file(source)
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        if artifact:
            _artifact_error(source, target)
            return
        text = '[Output omitted: unreadable or oversized file]'
    _write(target, redact_secrets(text))
    if artifact:
        target.with_suffix('.error').unlink(missing_ok=True)


def _publish_artifacts(source: Path, directory: Path) -> None:
    for name in _ARTIFACTS:
        _publish(source / name, directory / name, artifact=True)


def get_intake(base_dir: Path, intake_id: str) -> dict:
    directory = _directory(base_dir, intake_id)
    state = _safe(json.loads(read_intake_file(directory / 'state.json')))
    if not isinstance(state, dict) or not isinstance(state.get('stage'), str):
        raise TypeError('Invalid intake state')
    if state.setdefault('intake_id', intake_id) != intake_id:
        raise ValueError('Intake id does not match directory')
    if state['stage'] == 'interactive':
        return _interactive_status(directory, state)
    state['stage'] = detect_stage(directory)
    return state


def reserve_epic(base_dir: Path, state: dict) -> str:
    # Reserve before committing SQLite so an interrupted launch can find its import.
    epic = uuid4().hex
    _save(_directory(base_dir, state['intake_id']), dict(state, launched_epic_id=epic))
    return epic


def iter_intakes(base_dir: Path):
    for path in sorted((base_dir / 'intake').glob('*/state.json')):
        with suppress(OSError, TypeError, ValueError, RecursionError):
            yield get_intake(base_dir, path.parent.name)


def _interactive_status(directory: Path, state: dict) -> dict:
    try:
        rc = int(read_intake_file(directory / 'interactive.rc'))
    except FileNotFoundError:
        if time.time() <= state.get('deadline', 0):
            draft = directory / '.draft'
            if draft.is_dir() and not draft.is_symlink():
                return dict(state, draft_stage=detect_stage(draft))
            return state
        return dict(state, stage=detect_stage(directory), ok=False, error='Interactive turn exceeded its deadline')
    except (OSError, ValueError):
        return dict(state, stage=detect_stage(directory), ok=False, error='Invalid interactive exit record')
    stage = detect_stage(directory)
    ok = rc == 0 and stage != 'started'
    error = None if ok else f'Interactive turn ended (exit {rc}, stage {stage})'
    return dict(state, stage=stage, ok=ok, error=error)


def _interactive(directory: Path, timeout_sec: int, cmd: list[str]) -> int:
    # The parent still holds the session lock while Rex creates the window.
    deadline = time.monotonic() + timeout_sec
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(task_lock(directory.parents[1] / 'locks', 'intake_' + directory.name))
                break
            except TaskLockedError:
                if time.monotonic() >= deadline:
                    return 124
                time.sleep(.05)
        rc = 1
        try:
            rc = _run_draft(directory, max(0, deadline - time.monotonic()), cmd)
        finally:
            _write(directory / 'interactive.rc', str(rc))
        return rc


def _run_draft(directory: Path, timeout: float, cmd: list[str]) -> int:
    draft = directory / '.draft'
    draft.mkdir(mode=0o700)  # Never reuse or remove a previous worker's draft.
    prompt = cmd[-1] + f' Write the planning artifacts only in {draft}.'
    try:
        return run_terminal([*cmd[:-1], prompt], timeout)
    finally:
        _publish_artifacts(directory, directory)
        _publish_artifacts(draft, directory)
        shutil.rmtree(draft)


def _turn(directory: Path, state: dict, rex: RexClient, binary: str, prompt: str, interactive=False) -> dict:
    session = rex.ensure_session()
    cmd = [binary, '--model', state['model']]
    args = ['--add-dir', str(directory)]
    cwd = Path(state['repo_path'])
    timeout = state['timeout_sec']
    if interactive:
        launcher = [sys.executable, '-m', 'groundfactory.intake', str(directory), str(timeout)]
        wid = rex.open_interactive(session, directory.name, cwd, launcher + cmd + args + ['-i', prompt],
                                   timeout_sec=timeout)
        return _save(directory, dict(state, stage='interactive', rex_window_id=wid, deadline=time.time() + timeout))
    cmd += ['--output-format', 'json', '--print-timeout', f'{timeout}s', *args, '--dangerously-skip-permissions']
    if cid := state.get('conversation_id'):
        cmd += ['--resume', cid]
    run, result = _headless(directory, state, rex, session, cwd, cmd + ['-p', prompt], timeout)
    if run.timed_out or run.wrapper_crashed:
        result.update(ok=False, error='agy timed out' if run.timed_out else 'Rex wrapper crashed')
    if state.get('record_dialogue'):
        path = directory / 'dialogue.jsonl'
        history = read_intake_file(path)
        turn = {'planner': result['response'], 'ok': result['ok']}
        if state.get('conversation_id'):
            turn['owner'] = prompt
        history += json.dumps(_safe(turn), ensure_ascii=False) + '\n'
        if len(history.encode()) > _MAX_FILE:
            raise ValueError('Planning dialogue exceeds size limit')
        _write(path, history)
    result['conversation_id'] = result['conversation_id'] or state.get('conversation_id')
    return _save(directory, dict(state | result, stage=detect_stage(directory), rex_window_id=run.window_id))


def _cancel_window(rex, window: str, rc: Path) -> None:
    rex.close_window(window)
    deadline = time.monotonic() + rex.close_grace_sec
    while not rc.exists() and time.monotonic() < deadline:
        time.sleep(.05)


def _headless(directory, state, rex, session, cwd, cmd, timeout):
    log = Path(mkdtemp(prefix='turn-', dir=directory / 'logs'))
    rc = log / 'rc'
    # Persist the fence before launch: a lost creation response or a killed gf
    # cannot authorize a second writer. Only the remote wrapper publishes rc.
    pending = directory / '.pending-turn'
    _write(pending, log.name)
    with TemporaryDirectory(prefix='intake-turn-') as scratch:
        out, err = Path(scratch) / 'stdout', Path(scratch) / 'stderr'
        try:
            with ExitStack() as cancel:
                def register(window):
                    cancel.callback(_cancel_window, rex, window, rc)

                run = rex.run_in_window(session, directory.name, cwd, cmd, prompt_file=Path(os.devnull),
                                        stdout_file=out, stderr_file=err, rc_file=rc, timeout_sec=timeout,
                                        prev_window_id=state.get('rex_window_id'), on_window_created=register)
                if run.exit_code is not None or rc.is_file():
                    cancel.pop_all()
                    pending.unlink()
                    with suppress(OSError, subprocess.SubprocessError):
                        rex.close_window(run.window_id)
            return run, asdict(parse_agy_output(out, err, run.exit_code if run.exit_code is not None else -1))
        finally:
            if rc.is_file() or not pending.exists():
                _publish_artifacts(directory, directory)
            for path in (out, err):
                _publish(path, log / path.name)


def _check_pending(directory):
    try:
        turn = read_intake_file(directory / '.pending-turn', 128)
    except FileNotFoundError:
        return
    if not re.fullmatch(r'turn-[\w-]+', turn) or not (directory / 'logs' / turn / 'rc').is_file():
        raise ValueError('Previous turn has no confirmed exit; refusing to resume')
    _publish_artifacts(directory, directory)
    (directory / '.pending-turn').unlink()


def start_intake(base_dir: Path, repo_path: Path, slug: str, brief: str, *, rex: RexClient,
                 agy_bin: str | None = None, effort: str = 'medium', timeout_sec: int = 1800,
                 interactive: bool = False, contour: str | None = None, validate=None) -> dict:
    if effort not in ('medium', 'high') or timeout_sec <= 0:
        raise ValueError('Invalid effort or timeout')
    intake_id = f'{slug}-{uuid4().hex}'
    directory = _directory(base_dir, intake_id)
    repo_path = repo_path.resolve(strict=True)
    if directory.resolve().is_relative_to(repo_path):
        raise ValueError('Store intake sessions outside the project')
    if any(redact_secrets(str(p)) != str(p) for p in (repo_path, directory)):
        raise ValueError('Secret in operational path')
    brief = redact_secrets(brief)
    if len(brief.encode()) > _MAX_FILE:
        raise ValueError('Brief exceeds size limit')
    binary = find_agy_bin(agy_bin)
    with task_lock(base_dir / 'locks', 'intake_' + intake_id):
        directory.mkdir(mode=0o700, parents=True)
        (directory / 'logs').mkdir()
        (directory / 'BRIEF.md').write_text(brief, encoding='utf-8')
        if not interactive:
            _write(directory / 'dialogue.jsonl', json.dumps({'owner': brief}, ensure_ascii=False) + '\n')
        state = _save(directory, {'intake_id': intake_id, 'slug': slug, 'contour': contour, 'repo_path': str(repo_path),
                                  'record_dialogue': not interactive,
                                  'model': f'gemini-4-neon-{effort}', 'timeout_sec': timeout_sec, 'stage': 'started'})
        prompt = (f'Read {directory}/BRIEF.md. Inspect the repository without editing it. '
                  'Record CURRENT_STATE.md. Ask at most three questions per round, highest-impact decisions first. '
                  'For each question explain what changes with the answer. Wait for the owner before the next round. '
                  'Record numbered questions and verbatim answers in GRILL.md, including later corrections. '
                  'Never turn an assumption into an owner decision. After clarification, write SOLUTION.md '
                  'and then plan.md in planf3 format. Do not write secrets to artifacts.')
        if not interactive:
            prompt += f' Write the planning artifacts only in {directory}.'
        result = _turn(directory, state, rex, binary, redact_secrets(prompt), interactive)
        return result | validate(result) if validate else result


def reply_intake(base_dir: Path, intake_id: str, message: str, *, rex: RexClient, agy_bin: str | None = None,
                 validate=None) -> dict:
    directory = _directory(base_dir, intake_id)
    with task_lock(base_dir / 'locks', 'intake_' + intake_id):
        _check_pending(directory)
        state = get_intake(base_dir, intake_id)
        if not state.get('conversation_id'):
            raise ValueError('No conversation to resume')
        prompt = redact_secrets(message)
        if len(prompt.encode()) > 64 << 10:
            raise ValueError('Reply exceeds command size limit')
        result = _turn(directory, state, rex, find_agy_bin(agy_bin), prompt)
        return result | validate(result) if validate else result


if __name__ == '__main__':
    raise SystemExit(_interactive(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]))
