"""Command-line interface to the central task ledger and runner."""

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any

from groundfactory import intake, notify
from groundfactory.config import (
    ConfigError,
    load_roster,
    resolve_project,
    validate_task_config,
)
from groundfactory.drivers import get_driver, redact_secrets
from groundfactory.fileio import read_bounded
from groundfactory.gates import parse_plan_text
from groundfactory.ledger import Ledger
from groundfactory.rex import RexClient, exec_wrapped, find_rex_bin
from groundfactory.runner import (
    RunnerDeps,
    collect_merged,
    create_main_pr,
    run_epic,
    run_task,
    task_lock,
    validate_audit,
)


def _parser():
    parser = argparse.ArgumentParser(prog='gf')
    subs = parser.add_subparsers(dest='command', required=True, metavar='{add,plan,run,wait,status,report,pr,intake,gc}')
    _intake_parser(subs.add_parser('intake', help='plan a project in a persistent session'))
    add = subs.add_parser('add', help='create a task')
    plan = subs.add_parser('plan', help='import a phased plan')
    for sub in (add, plan):
        sub.add_argument('--repo', required=True, type=Path)
        sub.add_argument('--base')
        sub.add_argument('--contour', choices=['personal', 'work'])
        sub.add_argument('--class', dest='task_class', choices=['S', 'M', 'L'], default='M' if sub is add else 'L')
        sub.add_argument('--builder')
        sub.add_argument('--critic')
        sub.add_argument('--check', required=sub is add)
    add.add_argument('--title', required=True)
    spec = add.add_mutually_exclusive_group(required=True)
    spec.add_argument('--spec')
    spec.add_argument('--spec-file', type=Path)
    add.add_argument('--estimate')
    plan.add_argument('plan', type=Path)
    plan.add_argument('--conversation', type=Path, help='owner/planner transcript for independent spec review')
    plan.add_argument('--dry-run', action='store_true', help='validate and list phases without importing')
    run = subs.add_parser('run', help='run tasks or epics')
    run.add_argument('task_ids', metavar='ID', nargs='+',
                     help='task or epic ID; use --detach for multiple IDs in distinct repositories')
    run.add_argument('--epic', action='store_true', help='run all phases by epic ID or task ID')
    run.add_argument('--audit', action='store_true', help='review the combined diff after all epic phases merge')
    run.add_argument('--retry', action='store_true')
    run.add_argument('--note')
    run.add_argument('--notify', help='proactive callback target: auto|none|agy|codex:<id>|webhook:<url>|cmd:<cmd>')
    run.add_argument('--detach', action='store_true')
    wait = subs.add_parser('wait', help='wait for a task or epic to finish or block')
    wait.add_argument('task_id')
    wait.add_argument('--epic', action='store_true', help='wait for all phases by epic ID or task ID')
    wait.add_argument('--timeout', type=float, default=0.0, help='seconds to wait before returning 124 (0 = forever)')
    wait.add_argument('--interval', type=float, default=2.0, help='poll interval in seconds')
    status = subs.add_parser('status', help='list tasks')
    selection = status.add_mutually_exclusive_group()
    selection.add_argument('--task')
    selection.add_argument('--running', action='store_true', help='show running ledger entries by project')
    report = subs.add_parser('report', help='show task history')
    report.add_argument('task_id')
    report.add_argument('--epic', action='store_true', help='show all phases by epic ID or task ID')
    gc = subs.add_parser('gc', help='clean leftover merged task resources')
    gc.add_argument('--dry-run', action='store_true')
    for sub in (add, plan, run, wait, status, report, gc):
        sub.add_argument('--json', action='store_true')
    pr = subs.add_parser('pr', help='open a pull request')
    pr.add_argument('repo', type=Path)
    pr.add_argument('--base', default='main')
    pr.add_argument('--head', default='dev')
    pr.add_argument('--title')
    wrapper = subs.add_parser('_exec')
    for name in ('prompt', 'stdout', 'stderr', 'rc'):
        wrapper.add_argument(f'--{name}-file', type=Path, required=True)
    wrapper.add_argument('cmd', nargs=argparse.REMAINDER)
    return parser


def _intake_parser(parser):
    actions = parser.add_subparsers(dest='action', required=True)
    start = actions.add_parser('start')
    start.add_argument('--repo', required=True, type=Path)
    start.add_argument('--slug', required=True)
    start.add_argument('--contour', choices=['personal', 'work'])
    start.add_argument('--effort', choices=['medium', 'high'], default='medium')
    start.add_argument('--interactive', action='store_true')
    reply = actions.add_parser('reply')
    reply.add_argument('intake_id')
    status = actions.add_parser('status')
    status.add_argument('intake_id', nargs='?')
    for sub, field in ((start, 'brief'), (reply, 'message')):
        group = sub.add_mutually_exclusive_group(required=True)
        group.add_argument(f'--{field}')
        group.add_argument(f'--{field}-file', type=Path)
    launch = actions.add_parser('launch')
    launch.add_argument('intake_id', nargs='?')
    launch.add_argument('--conversation', type=Path, help='transcript for interactive or older intake sessions')
    launch.add_argument('--base')
    launch.add_argument('--class', dest='task_class', choices=['S', 'M', 'L'], default='L')
    launch.add_argument('--check')
    launch.add_argument('--no-audit', action='store_true')
    launch.add_argument('--notify', help='proactive callback target: auto|none|agy|codex:<id>|webhook:<url>|cmd:<cmd>')
    launch.add_argument('--detach', action='store_true')
    launch.set_defaults(builder=None, critic=None)
    for sub in (start, reply, status, launch):
        sub.add_argument('--json', action='store_true')


def _repo(path: Path, timeout: float = 15) -> Path:
    path = path.expanduser().resolve()
    result = subprocess.run(['git', '--no-optional-locks', '-C', str(path), 'rev-parse', '--show-toplevel'],
                            capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, text=True, check=False)
    if result.returncode or Path(result.stdout.rstrip('\n')) != path:
        raise ConfigError(f'Expected a git repository root: {path}')
    return path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        raise ConfigError(str(exc)) from exc


def _settings(args, roster, repo, contour):
    branch = args.base or resolve_project(roster, repo).base_branch
    builder, critic = validate_task_config(roster, repo_path=repo, contour=contour, base_branch=branch,
        task_class=args.task_class, builder_name=args.builder, critic_name=args.critic)
    return {'repo_path': str(repo), 'contour': contour, 'base_branch': branch, 'task_class': args.task_class,
            'builder_profile': builder.name, 'critic_profile': critic.name if critic else None}


def _safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {_safe(key): _safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe(item) for item in value]
    return redact_secrets(value) if isinstance(value, str) else value


def _task_data(fields):
    if fields != _safe(fields):
        raise ConfigError('Task fields must not contain credentials')
    return fields


def _emit(data, machine, human=None, *, file=None):
    if machine or human is None:
        print(json.dumps(_safe(data), ensure_ascii=False, indent=None if machine else 2), file=file)
    else:
        print(redact_secrets(human), file=file)


def _validate_plan(phases, task_class):
    if any(re.search(r'\buv\s+run\s+pytest\b', phase.check_cmd) for phase in phases):
        raise ConfigError('Avoid uv run pytest in worktrees; use PYTHONPATH=src .venv/bin/pytest')
    specs = '\n'.join(phase.spec_text.partition('\n')[2] for phase in phases)  # omit generated Plan: path
    budget = re.search(r'timeout|limit|max_|cap|budget|таймаут|лимит', specs, re.IGNORECASE)
    if task_class in ('M', 'L') and not budget:
        _emit(None, False, 'Warning: specify explicit timeouts/limits in the plan.', file=sys.stderr)


def _plan_rows(args, roster, repo, contour, cache, deadline):
    try:
        text = read_bounded(args.plan, 1 << 20).decode('utf-8')
        phases = parse_plan_text(text, args.plan, str(repo), args.check)
    except (OSError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc
    _validate_plan(phases, args.task_class)
    rows = []
    for phase in phases:
        path = Path(phase.repo_path).expanduser().resolve()
        if path not in cache:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ConfigError('Plan validation timed out')
            root = path if getattr(args, 'dry_run', False) else _repo(path, remaining)
            cache[path] = _settings(args, roster, root, contour)
        fields = cache[path]
        rows.append(_task_data(fields | {'title': phase.title, 'spec_text': phase.spec_text,
                                      'check_cmd': phase.check_cmd, 'estimate_text': phase.estimate_text}))
    return rows, text


def _preview_plan(rows, machine):
    keys = ('title', 'repo_path', 'check_cmd', 'estimate_text')
    phases = [{key: row[key] for key in keys} for row in rows]
    lines = [f"{p['title']}\n  repo: {p['repo_path']}\n  check: {p['check_cmd']}\n  estimate: {p['estimate_text'] or '-'}"
             for p in phases]
    _emit(phases, machine, '\n'.join(lines))


def _validated_plan(args, roster, repo, contour, deadline):
    settings = _settings(args, roster, repo, contour)
    return _plan_rows(args, roster, repo, contour, {repo: settings}, deadline)


def _plan_sources(plan, text, conversation):
    sources = {}
    if conversation is not None:
        dialogue = read_bounded(conversation, 1 << 20).decode('utf-8')
        if not dialogue.strip():
            raise ConfigError('Empty planning conversation')
        sources['conversation'] = redact_secrets(dialogue)
    for name in ('BRIEF.md', 'GRILL.md', 'SOLUTION.md'):
        path = plan.with_name(name)
        try:
            document = read_bounded(path, 1 << 20).decode('utf-8')
        except FileNotFoundError:
            if path.with_suffix('.error').exists():
                raise ConfigError(f'Unreadable planning artifact: {name}') from None
            continue
        if document.strip():
            sources[name] = redact_secrets(document)
    sources['plan.md'] = redact_secrets(text)
    if sum(len(doc.encode()) for doc in sources.values()) > 256 << 10:
        raise ConfigError('Spec review inputs exceed 256 KiB; shorten the planning documents before import')
    return sources


def _store_plan(rows, ledger, sources):
    epic, tasks = ledger.add_epic_tasks(rows, sources=sources)
    return {'epic_id': epic, 'task_ids': [task.id for task in tasks]}


def _import(args, db):
    roster = load_roster()
    deadline = time.monotonic() + 15
    repo = args.repo.expanduser().resolve() if getattr(args, 'dry_run', False) else _repo(args.repo)
    contour = args.contour or resolve_project(roster, repo).contour or 'personal'
    if args.command == 'add':
        settings = _settings(args, roster, repo, contour)
        spec = _read(args.spec_file) if args.spec_file else args.spec
        if not all(s.strip() for s in (args.title, spec, args.check)):
            raise ConfigError('Title, specification and check must not be empty')
        fields = _task_data(settings | {'title': args.title, 'spec_text': spec,
                                        'check_cmd': args.check, 'estimate_text': args.estimate})
        with closing(Ledger(db)) as ledger:
            task = ledger.add_task(**fields)
        _emit({'task_id': task.id}, args.json, task.id)
    else:
        rows, text = _validated_plan(args, roster, repo, contour, deadline)
        sources = _plan_sources(args.plan, text, args.conversation)
        if args.dry_run:
            _preview_plan(rows, args.json)
            return
        with closing(Ledger(db)) as ledger:
            data = _store_plan(rows, ledger, sources)
        _emit(data, args.json, f"epic: {data['epic_id']}\ntasks: {' '.join(data['task_ids'])}")


def _resume_hint(runs):
    for run in reversed(runs):
        if run.driver in ('pi', 'freehand'):
            hint = get_driver(run.driver).resume_hint(run.session_id, Path(run.log_path).parent)
            if hint:
                return hint
    return None


def _report(args, task, ledger, home):
    if args.epic:
        _epic_report(args, notify.epic_tasks(args.task_id, task, ledger), ledger)
        return
    if task is None:
        raise ConfigError(f'Unknown task: {args.task_id}')
    _task_report(args, task, ledger, home)


def _integration_warnings(task, runs):
    if task.status != 'running' or not task.base_sha:
        return []
    head = next((r.head_sha for r in reversed(runs)
                 if r.role in ('builder', 'merge_resolve') and r.outcome == 'pass'), None)
    if not head or head == task.base_sha or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', head):
        return []
    return _ancestry_warnings(task, head)


def _ancestry_warnings(task, head):
    unknown = ['candidate_ancestry_unknown: could not check the base branch']
    try:
        result = subprocess.run(['git', '--no-optional-locks', '--no-lazy-fetch', 'merge-base', '--is-ancestor',
                                 head, 'refs/heads/' + task.base_branch], cwd=task.repo_path,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return unknown
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        return unknown
    return [(f'candidate_already_in_base: {head} is in {task.base_branch}, but the ledger still says running. '
             'Verify acceptance and the active worker before retrying.')]


def _task_report(args, task, ledger, home):
    runs = ledger.list_runs(task.id)
    warnings = home / 'logs' / task.id / 'warnings.log'
    hint = _resume_hint(runs) if task.status == 'blocked' else None
    data = asdict(task) | {'runs': [asdict(r) for r in runs], 'cost_usd': sum(r.cost_usd or 0 for r in runs),
        'warnings': redact_secrets(warnings.read_text(encoding='utf-8', errors='replace')).splitlines()
        if warnings.is_file() else [], 'resume_hint': hint}
    data['warnings'].extend(_integration_warnings(task, runs))
    human = [f'{task.id}  {task.status}  {task.title}', f'cost_usd: {data["cost_usd"]}']
    for r in runs:
        human.append(f'#{r.attempt} {r.role} {r.outcome} {r.model or "-"} {r.log_path}\n{r.summary}')
    if task.status == 'blocked':
        human.extend([f'blocked_reason: {task.blocked_reason}', f'rex_window_id: {task.rex_window_id}',
                      f'resume_hint: {hint or "no resumable session"}'])
    _emit(data, args.json, '\n'.join(human + data['warnings']))


def _phase_summary(task, history):
    runs = [r for r in history if r.role != 'epic_audit']
    return {'task_id': task.id, 'status': task.status, 'title': task.title,
            'attempts': max((r.attempt for r in runs), default=0),
            'critic_rejects': sum(r.role == 'critic' and r.outcome == 'fail' for r in runs),
            'cost_usd': sum(r.cost_usd or 0 for r in runs)}


def _epic_diff(first):
    if not first.base_sha or not Path(first.repo_path).is_dir():
        return ''
    proc = subprocess.run(['git', 'diff', '--stat', '--end-of-options', f'{first.base_sha}..{first.base_branch}', '--'],
                          cwd=first.repo_path, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                          check=False, text=True, errors='replace')
    return proc.stdout if proc.returncode == 0 else ''


def _audit_summary(history):
    runs = sorted((r for records in history.values() for r in records if r.role == 'epic_audit'), key=lambda r: r.id)
    rows = [{'outcome': r.outcome, 'model': r.model, 'cost_usd': r.cost_usd or 0, 'log_path': r.log_path}
            for r in runs]
    return rows, runs[-1] if runs else None


def _epic_status(tasks, latest, history):
    return notify.epic_status(tasks, latest, history.__getitem__)


def _epic_phase_lines(tasks, phases, history):
    lines = ['- {title} ({task_id}): {status}; attempts: {attempts}, critic rejects: {critic_rejects}, '
             'cost: ${cost_usd:.2f}'.format(**p) for p in phases]
    for task, phase in zip(tasks, phases):
        if warnings := _integration_warnings(task, history[task.id]):
            phase['warnings'] = warnings
            lines.extend(f'{task.id}: {warning}' for warning in warnings)
    return lines


def _latest_spec_review(runs):
    reviews = [r for r in runs if r.role == 'spec_review']
    return reviews[-1] if reviews else None


def _epic_report(args, tasks, ledger):
    first = tasks[0]
    history = {t.id: ledger.list_runs(t.id) for t in tasks}
    phases = [_phase_summary(t, history[t.id]) for t in tasks]
    merged = sum(t.status == 'merged' for t in tasks)
    audit, latest = _audit_summary(history)
    status = _epic_status(tasks, latest, history)
    cost = sum(p['cost_usd'] for p in phases + audit)
    lines = [f'## Epic {first.epic_id}', f'{status}: {merged}/{len(tasks)} phases merged. Cost: ${cost:.2f}.', '']
    lines.extend(_epic_phase_lines(tasks, phases, history))
    lines.extend(f"Epic audit: {row['outcome']} ({row['model']}, ${row['cost_usd']:.2f})" for row in audit)
    body = '\n'.join(lines)
    stat = _epic_diff(first) if len({t.repo_path for t in tasks}) == 1 else ''
    data = {'epic_id': first.epic_id, 'status': status, 'phases_merged': merged, 'phases_total': len(tasks),
            'audit_status': latest.outcome if latest else None,
            'cost_usd': cost, 'phases': phases, 'audit': audit, 'diff_stat': stat, 'pr_body': body}
    review = _latest_spec_review(history[first.id])
    if review is not None:
        data['spec_review'] = {'outcome': review.outcome, 'summary': review.summary}
        body += f'\nSpec review: {review.outcome} ({review.model})\n{review.summary}'
    _emit(data, args.json, body + '\n' + stat)


def _run_tasks(args, identifier, ledger, roster):
    task = ledger.get_task(identifier)
    if args.epic:
        tasks = notify.epic_tasks(identifier, task, ledger)
    elif args.audit:
        raise ConfigError('--audit requires --epic')
    elif task:
        tasks = [task]
    else:
        raise ConfigError(f'Unknown task: {identifier}')
    if args.audit:
        validate_audit(tasks)
    for t in tasks:
        validate_task_config(roster, repo_path=Path(t.repo_path), contour=t.contour, base_branch=t.base_branch,
            task_class=t.task_class, builder_name=t.builder_profile, critic_name=t.critic_profile)
    return tasks


def _detach_notify(cli_notify, project_notify):
    if cli_notify is None and project_notify != 'auto':
        return None
    return notify.resolve_target(cli_notify, project_notify) or 'none'


def _batch_ready_task(identifier, tasks, ledger):
    first = next((t for t in tasks if t.status != 'merged'), None)
    if first is None or first.status != 'ready':
        raise ConfigError(f'Not ready for batch launch: {identifier}')
    if first.depends_on:
        parent = ledger.get_task(first.depends_on)
        if parent is None or parent.status != 'merged':
            raise ConfigError(f'Dependency not merged: {first.depends_on}')
    return first


def _batch_launches(args, ledger, roster):
    repos = set()
    launches = []
    for identifier in args.task_ids:
        tasks = _run_tasks(args, identifier, ledger, roster)
        repo = _repo(Path(tasks[0].repo_path))
        common = subprocess.check_output(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                         cwd=repo, stdin=subprocess.DEVNULL, timeout=15, text=True).rstrip('\n')
        if common in repos or any(Path(t.repo_path).resolve() != repo for t in tasks):
            raise ConfigError('Batch requires one distinct repository per ID')
        repos.add(common)
        first = _batch_ready_task(identifier, tasks, ledger)
        launches.append((identifier, repo, first.epic_id if args.epic else None))
    return launches


def _run_projects(args, ledger, roster, home):
    launches = _batch_launches(args, ledger, roster)
    rex = _runner_deps(home, ledger, roster).rex
    rows = []
    for identifier, repo, epic in launches:
        row = {'task_id': identifier, 'repo_path': str(repo), 'epic': args.epic}
        try:
            target = _detach_notify(args.notify, resolve_project(roster, repo).notify)
            wid = _detach(rex, repo, identifier, epic, args.audit, notify_target=target)
            rows.append(row | {'status': 'started', 'window_id': wid})
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            rows.append(row | {'status': 'unconfirmed', 'error': str(exc)})
    _emit(rows, args.json, '\n'.join(f'{r["repo_path"]}  {r["task_id"]}  {r["status"]} '
                                     f'{r.get("window_id") or r.get("error")}' for r in rows))
    return int(any(r['status'] != 'started' for r in rows))


def _execute(first, deps, cli_target, *, epic=None, audit=False, **options):
    outcomes = None
    try:
        if epic is not None:
            outcomes = run_epic(epic, deps, audit=audit, **options)
        else:
            outcomes = [run_task(first.id, deps, **options)]
        return outcomes
    finally:
        notify.emit_run_result(deps, cli_target, first, outcomes, is_epic=epic is not None)


def _detached_target(cli_target, roster, tasks):
    if cli_target is not None or len({t.repo_path for t in tasks}) > 1:
        return _detach_notify(cli_target, None)
    return _detach_notify(None, resolve_project(roster, Path(tasks[0].repo_path)).notify)


def _run(args, ledger, home):
    args.notify = notify.validate_target(args.notify)
    if len(args.task_ids) > 1:
        if not args.detach or args.retry or args.note is not None:
            raise ConfigError('Multiple IDs require --detach without --retry or --note')
        return _run_projects(args, ledger, load_roster(), home)
    roster = load_roster()
    identifier = args.task_ids[0]
    tasks = _run_tasks(args, identifier, ledger, roster)
    deps = _runner_deps(home, ledger, roster)
    epic = tasks[0].epic_id if args.epic else None
    if args.detach:
        target = _detached_target(args.notify, roster, tasks)
        wid = _detach(deps.rex, Path(tasks[0].repo_path), identifier, epic,
                      args.audit, args.retry, args.note, notify_target=target)
        _emit({'status': 'started', 'window_id': wid, 'task_id': identifier, 'epic': args.epic},
              args.json, f'started {wid}')
        return 0
    outcomes = _execute(tasks[0], deps, args.notify, epic=epic, audit=args.audit, retry=args.retry, note=args.note)
    _emit([asdict(o) for o in outcomes], args.json, '\n'.join(_outcome_line(o) for o in outcomes))
    return int(any(o.status == 'blocked' for o in outcomes))


def _outcome_line(outcome):
    return f'{outcome.task_id} {outcome.status} {outcome.blocked_reason or ""}'.rstrip()


def _runner_deps(home, ledger, roster):
    return RunnerDeps(ledger, roster, RexClient(find_rex_bin(roster.defaults.rex_bin)),
                      partial(get_driver, claude_bin=roster.defaults.claude_bin), home)


def _detach(rex, repo, identifier, epic, audit, retry=False, note=None, notify_target=None):
    label = f'epic {epic[:6]}' if epic else f'task {identifier[:6]}'
    cmd = [sys.executable, '-m', 'groundfactory', 'run']
    cmd.extend(flag for flag, enabled in (('--epic', epic), ('--audit', audit), ('--retry', retry)) if enabled)
    if note is not None:
        cmd.extend([f'--note={note}'] if note.startswith('-') else ['--note', note])
    if notify_target is not None:
        cmd.extend(['--notify', notify_target])
    return rex.open_detached(rex.ensure_session('groundfactory'), f'{label} · {repo.name}', repo, [*cmd, identifier])


def _intake_start(args, home, roster, deps):
    repo = _repo(args.repo)
    project = resolve_project(roster, repo)
    contour = args.contour or project.contour or 'personal'
    if contour not in roster.contours or project.contour not in (None, contour):
        raise ConfigError(f'Contour {contour!r} is not available for this project')
    brief = intake.read_intake_file(args.brief_file) if args.brief_file else args.brief
    return intake.start_intake(home, repo, args.slug, redact_secrets(brief), **deps, contour=contour,
                               effort=args.effort, interactive=args.interactive, timeout_sec=project.timeout_sec)


def _intake_validation(home, state, roster):
    if state['stage'] != 'plan_ready':
        return {}
    path = home / 'intake' / state['intake_id'] / 'plan.md'
    if path.is_symlink() or not path.is_file():
        return {}
    repo = Path(state['repo_path'])
    contour = state.get('contour') or resolve_project(roster, repo).contour or 'personal'
    args = argparse.Namespace(plan=path, check=None, task_class='L', base=None, builder=None, critic=None)
    try:
        deadline = time.monotonic() + 15
        args.check = resolve_project(roster, repo).check_cmd
        _validated_plan(args, roster, _repo(repo), contour, deadline)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return {'plan_valid': False, 'plan_errors': [str(exc)]}
    return {'plan_valid': True, 'plan_errors': []}


def _launch_state(home):
    ready = (s for s in intake.iter_intakes(home) if s['stage'] == 'plan_ready')
    state = max(ready, default=None, key=lambda s: (home / 'intake' / s['intake_id'] / 'state.json').stat().st_mtime_ns)
    if state is None:
        raise ConfigError('No plan_ready intake session found')
    return state


def _launch_inputs(args, directory, state):
    args.plan = directory / 'plan.md'
    if args.plan.is_symlink() or not args.plan.is_file():
        raise ConfigError(f'Missing intake plan: {args.plan}')
    if state.get('stage') != 'plan_ready' or state.get('ok') is False:
        raise ConfigError('Launch requires a successful plan_ready intake')
    if (directory / '.pending-turn').exists():
        raise ConfigError('Intake has a pending turn')
    epic = state.get('launched_epic_id')
    if state.get('record_dialogue') and args.conversation:
        raise ConfigError('This intake already records its own conversation')
    conversation = directory / 'dialogue.jsonl' if state.get('record_dialogue') else args.conversation
    return epic, conversation


def _launch_tasks(args, home, identifier, ledger, roster):
    state = intake.get_intake(home, identifier)
    epic, conversation = _launch_inputs(args, home / 'intake' / identifier, state)
    if epic and (tasks := ledger.list_tasks(epic_id=epic)):
        original = ledger.plan_sources(tasks[0].id)
        if original is None:
            return epic, tasks
        current = _plan_sources(args.plan, read_bounded(args.plan, 1 << 20).decode('utf-8'), conversation)
        if current == original:
            return epic, tasks
        if tasks[0].blocked_reason != 'spec_review_rejected':
            raise ConfigError('Planning inputs changed after import; import a new epic with gf plan')
        epic = None
    deadline = time.monotonic() + 15
    repo = _repo(Path(state['repo_path']))
    args.check = args.check or resolve_project(roster, repo).check_cmd
    rows, text = _validated_plan(args, roster, repo, state['contour'], deadline)
    sources = _plan_sources(args.plan, text, conversation)
    return ledger.add_epic_tasks(rows, epic_id=epic or intake.reserve_epic(home, state), sources=sources)


def _launch(args, home):
    args.notify = notify.validate_target(args.notify)
    identifier = args.intake_id or _launch_state(home)['intake_id']
    roster = load_roster()
    with closing(Ledger(home / 'factory.db')) as ledger:
        with task_lock(home / 'locks', 'intake_' + identifier):
            epic, tasks = _launch_tasks(args, home, identifier, ledger, roster)
        if not args.no_audit:
            validate_audit(tasks)
        deps = _runner_deps(home, ledger, roster)
        data = {'intake_id': identifier, 'epic_id': epic, 'task_ids': [t.id for t in tasks]}
        if args.detach:
            target = _detached_target(args.notify, roster, tasks)
            wid = _detach(deps.rex, Path(tasks[0].repo_path), epic, epic, not args.no_audit, notify_target=target)
            _emit(data | {'status': 'started', 'window_id': wid}, args.json, f'{identifier}: started epic {epic} in {wid}')
            return 0
        outcomes = _execute(tasks[0], deps, args.notify, epic=epic, audit=not args.no_audit)
    _emit(data | {'outcomes': [asdict(o) for o in outcomes]}, args.json,
          '\n'.join([f'{identifier}: epic {epic}', *(_outcome_line(o) for o in outcomes)]))
    return int(any(o.status == 'blocked' for o in outcomes))


def _intake(args, home):
    if args.action == 'launch':
        return _launch(args, home)
    if args.action == 'status' and not args.intake_id:
        print('[', end='')
        for index, state in enumerate(intake.iter_intakes(home)):
            if index:
                print(',', end='')
            _emit(state, args.json)
        print(']')
        return 0
    if args.action == 'status':
        data = intake.get_intake(home, args.intake_id)
    else:
        roster = load_roster()
        deps = {'rex': RexClient(find_rex_bin(roster.defaults.rex_bin)), 'agy_bin': roster.defaults.agy_bin,
                'validate': lambda state: _intake_validation(home, state, roster)}
        if args.action == 'start':
            data = _intake_start(args, home, roster, deps)
        else:
            text = intake.read_intake_file(args.message_file, 64 << 10) if args.message_file else args.message
            data = intake.reply_intake(home, args.intake_id, redact_secrets(text), **deps)
    _emit(data, args.json)
    return 0


def _gc(args, home, db):
    def rex_client():
        return RexClient(find_rex_bin(load_roster().defaults.rex_bin))

    rows = []
    if db.exists():
        with closing(Ledger(db, read_only=args.dry_run)) as ledger:
            rows = collect_merged(ledger, home, rex_client, dry_run=args.dry_run)
    lines = ['{task_id} {resource} {value}: {action}'.format(**row) for row in rows]
    _emit(rows, args.json, '\n'.join(lines) or 'Nothing to clean')
    return 0


def _wait(args, db):
    if not db.exists():
        raise ConfigError(f'Unknown {"epic" if args.epic else "task"}: {args.task_id}')
    event, code = notify.wait_for_target(db, args.task_id, is_epic=args.epic,
                                         timeout=args.timeout, interval=args.interval)
    _emit(event, args.json, notify.format_message(event))
    return code


def _dispatch(args):
    home = Path.home() / '.groundfactory'
    db = home / 'factory.db'
    if args.command == 'gc':
        return _gc(args, home, db)
    if args.command == 'wait':
        return _wait(args, db)
    if args.command == 'intake':
        return _intake(args, home)
    if args.command == '_exec':
        if args.cmd[:1] != ['--'] or len(args.cmd) < 2:
            raise ConfigError('expected -- COMMAND [ARG ...]')
        return exec_wrapped(args.prompt_file, args.stdout_file, args.stderr_file, args.rc_file, args.cmd[1:])
    if args.command in ('add', 'plan'):
        _import(args, db)
        return 0
    if args.command == 'pr':
        repo = _repo(args.repo)
        remotes = subprocess.run(['git', '--no-optional-locks', 'remote'], cwd=repo, capture_output=True,
                                 stdin=subprocess.DEVNULL, check=True, timeout=15)
        if not remotes.stdout.strip():
            raise ConfigError(f'No remote configured for {repo}')
        url = create_main_pr(repo, load_roster(), base=args.base, head=args.head, title=args.title)
        print(redact_secrets(url))
        return 0
    return _ledger_command(args, home, db)


def _status(args, task, ledger):
    if args.running:
        tasks = ledger.list_tasks(status='running')
        _emit([asdict(t) for t in tasks], args.json,
              '\n'.join(f'{t.repo_path}  {t.contour}  {t.id}  {t.title}' for t in tasks) or 'No running tasks')
        return
    tasks = [task] if task else ledger.list_tasks()
    _emit([asdict(t) for t in tasks], args.json, '\n'.join(f'{t.id}  {t.status}  {t.title}' for t in tasks))


def _run_from_ledger(args, home, db):
    if not db.exists():
        raise ConfigError(f'Unknown task: {args.task_ids[0]}')
    with closing(Ledger(db, read_only=args.detach)) as ledger:
        return _run(args, ledger, home)


def _ledger_command(args, home, db):
    if args.command == 'run':
        return _run_from_ledger(args, home, db)
    task_id = args.task if args.command == 'status' else args.task_id
    if not db.exists():
        if task_id is not None:
            raise ConfigError(f'Unknown task: {task_id}')
        if args.json:
            _emit([], True)
        return 0
    with closing(Ledger(db, read_only=True)) as ledger:
        task = ledger.get_task(task_id) if task_id is not None else None
        if args.command == 'status':
            if task_id is not None and task is None:
                raise ConfigError(f'Unknown task: {task_id}')
            _status(args, task, ledger)
        else:
            _report(args, task, ledger, home)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args)
    except ConfigError as exc:
        _emit(None, False, str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        _emit(None, False, str(exc), file=sys.stderr)
        return 1
