"""Synchronous Rex 1.0 terminal adapter and in-terminal command runner."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from groundfactory.drivers import redact_secrets
from groundfactory.fileio import read_bounded

_APP = '/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex'


def find_rex_bin(configured: str | None) -> Path:
    path = Path(configured or shutil.which('rex') or _APP).expanduser().absolute()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError(path)
    return path


@dataclass(frozen=True)
class RexRunResult:
    window_id: str
    block_id: str
    exit_code: int | None
    timed_out: bool
    wrapper_crashed: bool


class RexClient:
    def __init__(self, rex_bin: Path, *, close_grace_sec: float = 7.0):
        self.rex_bin = rex_bin
        self.close_grace_sec = close_grace_sec
        self._session: str | None = None

    def _run(self, *args: str, timeout: int = 15, check: bool = True):
        return subprocess.run([self.rex_bin, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout, check=check)

    def select_session(self, label: str = 'groundfactory') -> str | None:
        sessions = json.loads(self._run('ls', '--json').stdout)['sessions']
        ids = [s['session_id'] for s in sessions if s['label'] == label]
        if len(ids) > 1:
            raise ValueError(f'Ambiguous Rex session {label!r}: {ids}')
        self._session = ids[0] if ids else None
        return self._session

    def ensure_session(self, label: str = 'groundfactory') -> str:
        session: str = self.select_session(label) or json.loads(self._run('new', label, '--json').stdout)['session_id']
        self._session = session
        return session

    def _scope(self) -> list[str]:
        return ['-s', self._session] if self._session else []

    def _ignore_missing(self, proc: subprocess.CompletedProcess[str]) -> None:
        if proc.returncode != 3 or 'not found' not in proc.stderr.lower():
            proc.check_returncode()

    def rename_window(self, window_id: str, label: str) -> None:
        self._ignore_missing(self._run('window', 'rename', *self._scope(), window_id, label, check=False))

    def close_window(self, window_id: str) -> None:
        self._ignore_missing(self._run('window', 'close', *self._scope(), window_id, check=False))

    def open_interactive(self, session_id: str, label: str, cwd: Path, cmd: list[str], *, timeout_sec: int) -> str:
        return self._open(session_id, label, cwd, cmd, ['--interactive'], timeout_sec)

    def open_detached(self, session_id: str, label: str, cwd: Path, cmd: list[str]) -> str:
        return self._open(session_id, label, cwd, cmd, ['--focus=false', '--interactive'], 15)

    def _open(self, session_id, label, cwd, cmd, flags, timeout_sec) -> str:
        self._session = session_id
        created = self._run('window', 'new', label, *self._scope(), '-c', str(cwd.absolute()),
                            *flags, '--json', '--', *cmd, timeout=timeout_sec)
        try:
            window_id = json.loads(created.stdout)['window_id']
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError('Rex did not return a window id') from exc
        if not isinstance(window_id, str) or not window_id.strip():
            raise RuntimeError('Rex returned an invalid window id')
        return window_id

    def run_in_window(self, session_id: str, label: str, cwd: Path, cmd: list[str], *, prompt_file: Path,
                      stdout_file: Path, stderr_file: Path, rc_file: Path, timeout_sec: int,
                      prev_window_id: str | None = None,
                      on_window_created: Callable[[str], None] | None = None) -> RexRunResult:
        if rc_file.exists():
            raise FileExistsError(rc_file)
        self._session = session_id
        created = self._run('window', 'new', label, *self._scope(), '-c', str(cwd.absolute()), '--focus=false',
                            '--interactive', '--keep-open', '--json', '--', sys.executable, '-m', 'groundfactory',
                            '_exec', '--prompt-file', str(prompt_file.absolute()), '--stdout-file',
                            str(stdout_file.absolute()), '--stderr-file', str(stderr_file.absolute()),
                            '--rc-file', str(rc_file.absolute()), '--', *cmd)
        window = json.loads(created.stdout)
        wid = window['window_id']
        if on_window_created is not None:
            on_window_created(wid)
        bid, = window['block_ids']
        if prev_window_id:
            self.close_window(prev_window_id)
        return self._wait(wid, bid, rc_file, timeout_sec)

    def _wait(self, wid: str, bid: str, rc_file: Path, timeout_sec: int) -> RexRunResult:
        try:
            waited = self._run('wait', *self._scope(), '--for', f'{timeout_sec}s', '--json', bid,
                               timeout=timeout_sec + 30, check=False)
        except subprocess.TimeoutExpired:
            waited = None
        if rc_file.exists():
            return RexRunResult(wid, bid, int(read_bounded(rc_file, 32)), False, False)
        if waited and (waited.stdout.strip() or waited.returncode == 3):
            if waited.stdout.strip():
                json.loads(waited.stdout)  # terminating payload, not a CLI error
            return RexRunResult(wid, bid, None, False, True)
        if waited and 'wait timed out' not in waited.stderr:
            waited.check_returncode()
            raise RuntimeError('Missing Rex wait payload')
        return self._close_timed_out(wid, bid, rc_file)

    def _close_timed_out(self, wid: str, bid: str, rc_file: Path) -> RexRunResult:
        # inspect describes the block, not the child: only a wait deadline
        # (not merely the existence of a keep-open block) implies liveness.
        inspected = self._run('block', 'inspect', *self._scope(), '--json', bid, check=False)
        if rc_file.exists():
            return RexRunResult(wid, bid, int(read_bounded(rc_file, 32)), False, False)
        if inspected.returncode == 3:
            return RexRunResult(wid, bid, None, False, True)
        inspected.check_returncode()
        if json.loads(inspected.stdout)['block']['block_id'] != bid:
            raise RuntimeError('Rex inspected a different block')
        self._run('block', 'close', *self._scope(), bid)
        deadline = time.monotonic() + self.close_grace_sec
        while not rc_file.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        return RexRunResult(wid, bid, None, True, False)


_STEEL_NOISE = ('[steel] Image decode:', '[steel] Loaded precompiled image', '[template-fork] clone ready')


def _trim(text: str, limit: int = 400) -> str:
    clean = text.strip()
    return clean if len(clean) <= limit else clean[:limit] + '…'


def _format_final(obj: dict[str, object]) -> str:
    if obj.get('ok') is True:
        result = obj.get('result')
        text = result.get('text') if isinstance(result, dict) else ''
        head = f"✓ done ({obj.get('status')})"
        return f'{head}\n{_trim(text)}\n' if isinstance(text, str) and text.strip() else f'{head}\n'
    err = obj.get('error') or obj.get('errorCode') or obj.get('status') or 'error'
    return f'✗ error: {_trim(str(err), 200)}\n'


def _format_agent_event(kind: object, data: dict[str, object]) -> str | None:
    if kind == 'agent.iteration':
        return f"▸ iter {data.get('iteration', '?')} (messages: {data.get('messages', '?')})\n"
    if kind == 'agent.network_waiting':
        ms = data.get('retryAfterMs')
        sec = float(ms) / 1000 if isinstance(ms, int | float) else 0.0
        return f"⏳ {data.get('code', 'waiting')} (retry in {sec:.1f}s)\n"
    return None


def _format_steel(message: str) -> str:
    if message.startswith('[llm-v2] '):
        with suppress(json.JSONDecodeError):
            error = json.loads(message.removeprefix('[llm-v2] '))
            if isinstance(error, dict) and isinstance(code := error.get('code'), str):
                status = error.get('http_status')
                suffix = f' (http {status})' if status else ''
                return f'⚠ retry: {code}{suffix}\n'
    return f'⚠ steel: {_trim(message, 200)}\n'


def _result_tool_names(result: str) -> list[str]:
    try:
        obj = json.loads(result)
    except json.JSONDecodeError:
        return []
    metadata = obj.get('metadata', obj) if isinstance(obj, dict) else None
    entries = metadata.get('toolResults') if isinstance(metadata, dict) else None
    if not isinstance(entries, list):
        return []
    names = (e.get('toolName', e.get('tool_name', e.get('name'))) for e in entries if isinstance(e, dict))
    return [name for name in names if isinstance(name, str)]


def _nested_tools(result: object) -> list[str]:
    if not isinstance(result, str):
        return []
    # The result preview may end halfway through a callId rather than contain complete JSON.
    names = re.findall(r'\.nested\.\d+\.([\w-]+)', result)
    if not names and '"toolResults"' in result:
        names = _result_tool_names(result)
    return list(dict.fromkeys(names))


def _format_tool(obj: dict[str, object]) -> str:
    mark = '✓' if obj.get('success') and not obj.get('is_error') else '✗'
    tool = obj.get('tool_name', 'tool')
    details = _nested_tools(obj.get('result')) if tool == 'SchemeExec' else []
    details.append(f"{obj.get('durationMs', 0)}ms")
    return f"⚙ {tool} ({', '.join(details)}) {mark}\n"


def _format_event(obj: dict[str, object]) -> str | None:
    kind, raw_data = obj.get('type'), obj.get('data')
    if isinstance(raw_data, dict) and (agent_line := _format_agent_event(kind, raw_data)):
        return agent_line
    if kind == 'tool_completed':
        return _format_tool(obj)
    if kind == 'result' and 'status' in obj:
        return f"✓ done ({obj['status']})\n"
    content = obj.get('content')
    return f'{_trim(content)}\n' if isinstance(content, str) and content.strip() else None


def format_terminal_line(line: str) -> str | None:
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith(_STEEL_NOISE):
        return None
    steel_prefix = '[STEEL] [gt] child raised:'
    if stripped.startswith(steel_prefix):
        return _format_steel(stripped.removeprefix(steel_prefix).strip())
    if stripped.startswith('{'):
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return line
        if isinstance(obj, dict):
            if 'ok' in obj and 'status' in obj:
                return _format_final(obj)
            if 'type' in obj:
                return _format_event(obj)
    return line


_LOG_LIMIT = 16 << 20


def _tee(source: IO[str], log: IO[str], terminal: IO[str]) -> None:
    remaining = _LOG_LIMIT
    with source:
        while line := source.readline(remaining + 1):
            size = len(line.encode('utf-8'))
            if size > remaining:
                raise ValueError('Child output exceeded size limit')
            remaining -= size
            safe = redact_secrets(line)
            log.write(safe)
            log.flush()
            rendered = format_terminal_line(safe)
            if rendered:
                terminal.write(rendered)
                terminal.flush()


def terminate_group(proc: subprocess.Popen) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            proc.poll()  # reap the leader before checking remaining members
            os.killpg(proc.pid, 0)
            time.sleep(.05)
        os.killpg(proc.pid, signal.SIGKILL)
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def _monitor(proc, readers, stopping) -> int:
    while not stopping():
        for reader in readers:
            if reader.done():
                reader.result()  # surface I/O failures even while the child runs
        if proc.poll() is not None and all(reader.done() for reader in readers):
            break
        time.sleep(.05)
    else:
        terminate_group(proc)
    rc = proc.wait()
    for reader in readers:
        reader.result()
    return rc


def exec_wrapped(prompt_file: Path, stdout_file: Path, stderr_file: Path, rc_file: Path, cmd: list[str]) -> int:
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    with ExitStack() as stack:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        prompt = stack.enter_context(prompt_file.open('rb'))
        logs = [stack.enter_context(path.open('w', encoding='utf-8')) for path in (stdout_file, stderr_file)]
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        proc = stack.enter_context(subprocess.Popen(cmd, stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                    start_new_session=True, encoding='utf-8', errors='replace'))
        assert proc.stdout is not None and proc.stderr is not None
        readers = [pool.submit(_tee, stream, log, terminal) for stream, log, terminal in
                   zip((proc.stdout, proc.stderr), logs, (sys.stdout, sys.stderr), strict=True)]
        try:
            rc = _monitor(proc, readers, lambda: stopping)
        except ValueError:
            terminate_group(proc)
            rc = 1
        except BaseException:
            terminate_group(proc)
            raise
        tmp = rc_file.with_name(rc_file.name + '.tmp')
        tmp.write_text(f'{rc}\n', encoding='ascii')
        os.replace(tmp, rc_file)
        return rc
