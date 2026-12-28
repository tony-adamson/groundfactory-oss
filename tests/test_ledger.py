import sqlite3
from contextlib import closing

import pytest

from groundfactory.ledger import _SCHEMA, Ledger


@pytest.fixture
def db(tmp_path):
    ledger = Ledger(tmp_path / 'factory.db')
    yield ledger
    ledger.close()


TASK = {'repo_path': '/repo', 'contour': 'work', 'title': 'phase', 'spec_text': 'spec',
        'check_cmd': 'pytest', 'builder_profile': 'builder', 'task_class': 'S'}


def run(db, task, role='oracle', outcome='pass', sha='A', **extra):
    return db.record_run(task_id=task.id, attempt=1, role=role, head_sha=sha,
                         outcome=outcome, summary='summary', log_path='log', log_sha256='hash', **extra)


def test_small_merge_and_immutability(db):
    task = db.add_task(**TASK)
    with pytest.raises(sqlite3.IntegrityError):
        db.mark_merged(task.id, 'A')
    run(db, task)
    run(db, task, outcome='fail')
    with pytest.raises(sqlite3.IntegrityError):
        db.mark_merged(task.id, 'A')
    run(db, task, sha='B')
    db.mark_merged(task.id, 'B')
    assert db.get_task(task.id).merged_sha == 'B'
    with pytest.raises(sqlite3.IntegrityError):
        db.mark_blocked(task.id, 'undo')
    for stmt in ["UPDATE runs SET summary='changed'", 'DELETE FROM runs',
                 "UPDATE tasks SET spec_text=''", "UPDATE tasks SET check_cmd=''",
                 "UPDATE tasks SET task_class='M'"]:
        with pytest.raises(sqlite3.IntegrityError), db.conn:
            db.conn.execute(stmt)


@pytest.mark.parametrize('size', ['M', 'L'])
def test_critic_checks_verified_head_and_family(db, size):
    task = db.add_task(**(TASK | {'task_class': size}))
    run(db, task, 'builder', model_family='F1')
    with pytest.raises(sqlite3.IntegrityError):
        run(db, task, 'critic', model_family='F1')
    with pytest.raises(sqlite3.IntegrityError):
        run(db, task, 'critic', sha='B', model_family='F2')
    run(db, task, sha='B')
    with pytest.raises(sqlite3.IntegrityError):
        db.mark_merged(task.id, 'B')
    run(db, task, 'merge_resolve', sha='B', model_family='F1')
    run(db, task, 'critic', sha='B', model_family='F2')
    db.mark_merged(task.id, 'B')


def test_retry_and_memory(db):
    task = db.add_task(**TASK)
    assert db.next_attempt(task.id) == 1
    assert db.claim_task(task.id) == 0
    with pytest.raises(ValueError):
        db.claim_task(task.id)
    failed = run(db, task, outcome='timeout', cost_usd=1.5)
    db.update_runtime(task.id, worktree_path='/tree', base_sha='base')
    db.update_runtime(task.id, rex_window_id='window')
    db.mark_blocked(task.id, 'budget')
    mark = db.claim_task(task.id, retry=True)
    current = db.get_task(task.id)
    assert (current.status, current.blocked_reason, current.worktree_path) == ('running', None, '/tree')
    passed = run(db, task, cost_usd=0.25)
    assert db.list_runs(task.id) == [failed, passed]
    assert db.sum_cost_since(task.id, mark) == 0.25
    assert db.get_negative_memory(task.id) == [failed]
    assert db.next_attempt(task.id) == 2
    db.mark_blocked(task.id, 'reset', clear_worktree=True)
    assert db.get_task(task.id).base_sha is db.get_task(task.id).worktree_path is None


def test_epic_atomic_chain(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.add_epic_tasks([TASK, TASK | {'contour': 'unknown'}])
    assert db.list_tasks() == []
    epic, tasks = db.add_epic_tasks([TASK, TASK])
    assert db.list_tasks('ready', epic) == tasks
    assert tasks[1].depends_on == tasks[0].id


def test_upgrade_preserves_runs_and_triggers(tmp_path):
    path = tmp_path / 'factory.db'
    with closing(sqlite3.connect(path)) as old:
        old.executescript(_SCHEMA.replace(",'epic_audit'", ''))
        old.execute("INSERT INTO tasks (id,repo_path,contour,task_class,title,spec_text,check_cmd,"
                    "builder_profile,status,created_at) VALUES ('t','/repo','work','S','','','','b','ready','')")
        old.execute("INSERT INTO runs (task_id,attempt,role,head_sha,outcome,summary,log_path,log_sha256,created_at) "
                    "VALUES ('t',1,'oracle','A','pass','','','','')")
        old.commit()
    with closing(Ledger(path)) as upgraded:
        task = upgraded.get_task('t')
        audit = run(upgraded, task, 'epic_audit', model_family='F')
        assert [r.id for r in upgraded.list_runs('t')] == [1, audit.id]
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.conn.execute('DELETE FROM runs')
        upgraded.mark_merged('t', 'A')


def test_read_only_ledger(tmp_path):
    path = tmp_path / 'factory?#.db'
    with pytest.raises(sqlite3.OperationalError):
        Ledger(path, read_only=True)
    assert not path.exists()
    with closing(Ledger(path)) as writer:
        task = writer.add_task(**TASK)
        writer.conn.execute('BEGIN IMMEDIATE')
        with closing(Ledger(path, read_only=True)) as reader:
            assert reader.list_tasks() == [task]
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                reader.add_task(**TASK)
