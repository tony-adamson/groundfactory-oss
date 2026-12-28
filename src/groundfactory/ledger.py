"""SQLite task state and append-only execution history."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import uuid4


@dataclass(frozen=True)
class TaskRecord:
    id: str
    epic_id: str | None
    depends_on: str | None
    repo_path: str
    contour: str
    base_branch: str
    base_sha: str | None
    task_class: str
    title: str
    spec_text: str
    check_cmd: str
    estimate_text: str | None
    builder_profile: str
    critic_profile: str | None
    status: str
    blocked_reason: str | None
    worktree_path: str | None
    rex_window_id: str | None
    merged_sha: str | None
    created_at: str


@dataclass(frozen=True)
class RunRecord:
    id: int
    task_id: str
    attempt: int
    role: str
    driver: str | None
    model: str | None
    model_family: str | None
    session_id: str | None
    head_sha: str
    outcome: str
    summary: str
    cost_usd: float | None
    log_path: str
    log_sha256: str
    created_at: str


_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    attempt INTEGER NOT NULL CHECK(attempt >= 0),
    role TEXT NOT NULL CHECK(role IN ('base_check','builder','oracle','critic','sabotage','merge_resolve','epic_audit','spec_review')),
    driver TEXT,
    model TEXT,
    model_family TEXT CHECK(role NOT IN ('builder','critic','sabotage','merge_resolve','epic_audit','spec_review') OR model_family IS NOT NULL),
    session_id TEXT,
    head_sha TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('pass','fail','error','timeout')),
    summary TEXT NOT NULL,
    cost_usd REAL,
    log_path TEXT NOT NULL,
    log_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    epic_id TEXT,
    depends_on TEXT REFERENCES tasks(id) CHECK(depends_on != id),
    repo_path TEXT NOT NULL,
    contour TEXT NOT NULL CHECK(contour IN ('personal','work')),
    base_branch TEXT NOT NULL DEFAULT 'dev',
    base_sha TEXT,
    task_class TEXT NOT NULL CHECK(task_class IN ('S','M','L')),
    title TEXT NOT NULL,
    spec_text TEXT NOT NULL,
    check_cmd TEXT NOT NULL,
    estimate_text TEXT,
    builder_profile TEXT NOT NULL,
    critic_profile TEXT CHECK(task_class != 'S' OR critic_profile IS NULL),
    status TEXT NOT NULL CHECK(status IN ('ready','running','merged','blocked')),
    blocked_reason TEXT CHECK(status != 'blocked' OR blocked_reason IS NOT NULL),
    worktree_path TEXT,
    rex_window_id TEXT,
    merged_sha TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_sources (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    documents TEXT NOT NULL
);
""" + _RUNS_SCHEMA + """
CREATE TRIGGER IF NOT EXISTS runs_no_update BEFORE UPDATE ON runs BEGIN
    SELECT RAISE(ABORT, 'runs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS runs_no_delete BEFORE DELETE ON runs BEGIN
    SELECT RAISE(ABORT, 'runs is append-only'); END;
CREATE TRIGGER IF NOT EXISTS tasks_immutable_fields BEFORE UPDATE ON tasks
WHEN (NEW.spec_text, NEW.task_class, NEW.contour, NEW.repo_path, NEW.base_branch, NEW.check_cmd)
  IS NOT (OLD.spec_text, OLD.task_class, OLD.contour, OLD.repo_path, OLD.base_branch, OLD.check_cmd)
  OR (OLD.status = 'merged' AND NEW.status IS NOT OLD.status)
BEGIN SELECT RAISE(ABORT, 'immutable task field'); END;
CREATE TRIGGER IF NOT EXISTS runs_critic_opposite_family BEFORE INSERT ON runs
WHEN NEW.role = 'critic' AND (
    NOT EXISTS (SELECT 1 FROM runs WHERE task_id = NEW.task_id AND head_sha = NEW.head_sha
        AND role IN ('builder','merge_resolve') AND outcome = 'pass')
    OR EXISTS (SELECT 1 FROM runs WHERE task_id = NEW.task_id AND head_sha = NEW.head_sha
        AND role IN ('builder','merge_resolve') AND model_family = NEW.model_family))
BEGIN SELECT RAISE(ABORT, 'critic requires a verified builder of another family'); END;
CREATE TRIGGER IF NOT EXISTS tasks_merged_requires_passes BEFORE UPDATE ON tasks
WHEN NEW.status = 'merged' AND (NEW.merged_sha IS NULL OR
    (SELECT outcome FROM runs WHERE task_id=NEW.id AND head_sha=NEW.merged_sha
        AND role='oracle' ORDER BY id DESC LIMIT 1) IS NOT 'pass' OR
    (NEW.task_class IN ('M','L') AND (SELECT outcome FROM runs WHERE task_id=NEW.id
        AND head_sha=NEW.merged_sha AND role='critic' ORDER BY id DESC LIMIT 1) IS NOT 'pass'))
BEGIN SELECT RAISE(ABORT, 'missing passing verdict'); END;
"""


class _Unset(Enum):
    TOKEN = 0


class Ledger:
    def __init__(self, db_path: Path, *, read_only: bool = False):
        if read_only:
            self.conn = sqlite3.connect(db_path.absolute().as_uri() + '?mode=ro', uri=True, timeout=5)
            self.conn.row_factory = sqlite3.Row
            return
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, autocommit=True)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.executescript('PRAGMA busy_timeout=5000; PRAGMA journal_mode=WAL; '
                                    'PRAGMA foreign_keys=ON; BEGIN IMMEDIATE;')
            schema = self.conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()
            if schema and ("'epic_audit'" not in schema[0] or "'spec_review'" not in schema[0]):
                # Drop the cross-table trigger before SQLite rewrites it to reference the old table.
                self.conn.executescript('DROP TRIGGER IF EXISTS tasks_merged_requires_passes; '
                                        'ALTER TABLE runs RENAME TO old_runs;' + _RUNS_SCHEMA +
                                        'INSERT INTO runs SELECT * FROM old_runs; DROP TABLE old_runs;')
            self.conn.executescript(_SCHEMA + 'COMMIT;')
        except sqlite3.Error:
            self.conn.close()  # roll back the entire migration
            raise
        self.conn.autocommit = sqlite3.LEGACY_TRANSACTION_CONTROL

    def close(self) -> None:
        self.conn.close()

    def _insert_task(self, *, repo_path: str, contour: str, task_class: str, title: str,
                     spec_text: str, check_cmd: str, builder_profile: str, critic_profile: str | None = None,
                     base_branch: str = 'dev', estimate_text: str | None = None, epic_id: str | None = None,
                     depends_on: str | None = None, task_id: str | None = None) -> TaskRecord:
        row = self.conn.execute('''INSERT INTO tasks (id, repo_path, contour, task_class, title, spec_text,
            check_cmd, builder_profile, critic_profile, base_branch, estimate_text, epic_id, depends_on,
            status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'ready',?) RETURNING *''',
            (task_id or uuid4().hex, repo_path, contour, task_class, title, spec_text, check_cmd,
             builder_profile, critic_profile, base_branch, estimate_text, epic_id, depends_on,
             datetime.now(UTC).isoformat())).fetchone()
        return TaskRecord(**row)

    def add_task(self, *, repo_path: str, contour: str, task_class: str, title: str, spec_text: str,
                 check_cmd: str, builder_profile: str, critic_profile: str | None = None, base_branch: str = 'dev',
                 estimate_text: str | None = None, epic_id: str | None = None, depends_on: str | None = None,
                 task_id: str | None = None) -> TaskRecord:
        with self.conn:
            return self._insert_task(repo_path=repo_path, contour=contour, task_class=task_class, title=title,
                spec_text=spec_text, check_cmd=check_cmd, builder_profile=builder_profile, critic_profile=critic_profile,
                base_branch=base_branch, estimate_text=estimate_text, epic_id=epic_id, depends_on=depends_on, task_id=task_id)

    def add_epic_tasks(self, tasks_data: list[dict[str, Any]], *,
                       epic_id: str | None = None, sources: dict[str, str] | None = None) -> tuple[str, list[TaskRecord]]:
        epic = epic_id or uuid4().hex
        tasks: list[TaskRecord] = []
        with self.conn:
            for data in tasks_data:
                phase = data | {"epic_id": epic, "depends_on": tasks[-1].id if tasks else None}
                tasks.append(self._insert_task(**phase))
            if sources is not None:
                self.conn.execute('INSERT INTO plan_sources VALUES (?, ?)',
                                  (tasks[0].id, json.dumps(sources, ensure_ascii=False)))
        return epic, tasks

    def plan_sources(self, task_id: str) -> dict[str, str] | None:
        row = self.conn.execute('SELECT documents FROM plan_sources WHERE task_id=?', (task_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = self.conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        return TaskRecord(**row) if row else None

    def list_tasks(self, status: str | None = None, epic_id: str | None = None) -> list[TaskRecord]:
        rows = self.conn.execute('SELECT * FROM tasks WHERE (? IS NULL OR status=?) '
                                 'AND (? IS NULL OR epic_id=?) ORDER BY rowid', (status, status, epic_id, epic_id))
        return [TaskRecord(**row) for row in rows]

    def claim_task(self, task_id: str, *, retry: bool = False) -> int:
        allowed = ('blocked', 'running') if retry else ('ready', 'ready')
        with self.conn:
            updated = self.conn.execute("UPDATE tasks SET status='running', blocked_reason=NULL "
                                        'WHERE id=? AND status IN (?,?)', (task_id, *allowed))
            if updated.rowcount != 1:
                raise ValueError(f'Cannot claim task: {task_id}')
            return self.conn.execute('SELECT COALESCE(MAX(id),0) FROM runs').fetchone()[0]

    def update_runtime(self, task_id: str, *, worktree_path: str | None | _Unset = _Unset.TOKEN,
                       base_sha: str | None | _Unset = _Unset.TOKEN, rex_window_id: str | None | _Unset = _Unset.TOKEN) -> None:
        fields = {k: v for k, v in [('worktree_path', worktree_path), ('base_sha', base_sha), ('rex_window_id', rex_window_id)]
                  if v is not _Unset.TOKEN}
        if fields:
            with self.conn:
                assignments = ', '.join(f'{k}=?' for k in fields)
                self.conn.execute(f'UPDATE tasks SET {assignments} WHERE id=?', (*fields.values(), task_id))

    def record_run(self, *, task_id: str, attempt: int, role: str, head_sha: str, outcome: str, summary: str,
                   log_path: str, log_sha256: str, driver: str | None = None, model: str | None = None,
                   model_family: str | None = None, session_id: str | None = None, cost_usd: float | None = None) -> RunRecord:
        with self.conn:
            row = self.conn.execute('''INSERT INTO runs (task_id, attempt, role, head_sha, outcome, summary, log_path,
                log_sha256, driver, model, model_family, session_id, cost_usd, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *''', (task_id, attempt, role, head_sha, outcome, summary,
                log_path, log_sha256, driver, model, model_family, session_id, cost_usd, datetime.now(UTC).isoformat())).fetchone()
            return RunRecord(**row)

    def list_runs(self, task_id: str) -> list[RunRecord]:
        return [RunRecord(**r) for r in self.conn.execute('SELECT * FROM runs WHERE task_id=? ORDER BY id', (task_id,))]

    def next_attempt(self, task_id: str) -> int:
        return self.conn.execute('SELECT COALESCE(MAX(attempt),0)+1 FROM runs WHERE task_id=?', (task_id,)).fetchone()[0]

    def get_negative_memory(self, task_id: str) -> list[RunRecord]:
        rows = self.conn.execute("SELECT * FROM runs WHERE task_id=? AND outcome!='pass' ORDER BY id", (task_id,))
        return [RunRecord(**r) for r in rows]

    def sum_cost_since(self, task_id: str, run_start_mark: int) -> float:
        return self.conn.execute('SELECT TOTAL(cost_usd) FROM runs WHERE task_id=? AND id>?', (task_id, run_start_mark)).fetchone()[0]

    def mark_blocked(self, task_id: str, reason: str, *, clear_worktree: bool = False) -> None:
        clear = ', worktree_path=NULL, base_sha=NULL' if clear_worktree else ''
        with self.conn:
            self.conn.execute(f"UPDATE tasks SET status='blocked', blocked_reason=?{clear} WHERE id=?", (reason, task_id))

    def mark_merged(self, task_id: str, verified_sha: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE tasks SET status='merged', merged_sha=? WHERE id=?", (verified_sha, task_id))
