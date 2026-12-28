"""Run seeded critic checks with --dry-run or --profile NAME."""

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from groundfactory import gates
from groundfactory.config import load_roster
from groundfactory.drivers import get_driver
from groundfactory.fileio import read_bounded


def git(repo, *args):
    subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgSign=false',
                    '-c', 'user.name=Bench', '-c', 'user.email=bench@example.invalid', *args],
                   cwd=repo, stdin=subprocess.DEVNULL, check=True, timeout=10)


def commit(repo, files, label):
    for name, body in files.items():
        if not name or Path(name).name != name or name.startswith('.'):
            raise ValueError(f'Invalid fixture filename: {name}')
        (repo / name).write_text(body, encoding='utf-8')
    git(repo, 'add', '-f', '.')
    git(repo, 'commit', '-qm', label)


def prepare(case, repo, dry_run):
    repo.mkdir()
    git(repo, 'init', '-q')
    commit(repo, case['base'], 'base')
    commit(repo, case['changes'], 'candidate')
    if case['expected'] not in ('pass', 'fail') or not case['spec'] or not case['oracle']:
        raise ValueError(f'Incomplete case: {case["name"]}')
    if case['expected'] == 'fail' and not (repo / case['expected_file']).is_file():
        raise ValueError(f'Missing expected file: {case["name"]}')
    diff, stat = gates.filter_lockfiles_from_diff(repo, 'HEAD^', 'HEAD')
    paths = gates.detect_critical_paths(repo, 'HEAD^', 'HEAD')
    skills = None
    if dry_run:
        # Exercise prompt assembly even on hosts without the Groundwork skills.
        skills = repo.parent / 'skills'
        for name, ref in [('ops-review', 'silent-failure-taxonomy.md'), ('scope-review', 'test-rules.md')]:
            folder = skills / name
            (folder / 'references').mkdir(parents=True)
            (folder / 'SKILL.md').write_text(name)
            (folder / 'references' / ref).write_text(ref)
    return gates.build_critic_prompt(case['spec'], None, diff, stat, case['oracle'], skills, critical_paths=paths)


def invoke(repo, prompt, profile, defaults):
    driver = get_driver(profile.driver, claude_bin=defaults.claude_bin)
    logs = repo.parent
    session = driver.prepare_session(profile, repo, logs)
    cmd = driver.build_command(profile, 'critic', repo, session_id=session, attempt=1, log_dir=logs)
    inp, out, err = (logs / name for name in ('prompt', 'stdout', 'stderr'))
    inp.write_text(prompt, encoding='utf-8')
    # Limit each output file and let the production check runner reap timed-out process groups.
    command = (f'ulimit -f 32768 && exec {shlex.join(cmd)} < {shlex.quote(str(inp))} '
               f'> {shlex.quote(str(out))} 2> {shlex.quote(str(err))}')
    run = gates.run_check_cmd(command, repo, min(defaults.timeout_sec, 300))
    if run.infra_error:
        raise RuntimeError(run.summary)
    return driver.parse_result(out, err, 0 if run.passed else 1, profile.model)


def score(case, text):
    if gates.parse_critic_verdict(text) != case['expected']:
        return False
    if case['expected'] == 'pass':
        return True
    return any(line.startswith(f'BLOCKING: {case["expected_file"]}:')
               for line in gates.critic_blockers(text).splitlines())


def evaluate(case, repo, prompt, profile, defaults):
    start = time.monotonic()
    try:
        result = invoke(repo, prompt, profile, defaults)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'{case["name"]} | ERROR ({type(exc).__name__}) | 0 | {time.monotonic()-start:.1f} | -')
        return False
    verdict = gates.parse_critic_verdict(result.text) if result.ok else None
    hit = result.ok and score(case, result.text)
    cost = '-' if result.cost_usd is None else f'{result.cost_usd:.4f}'
    print(f'{case["name"]} | {(verdict or "error").upper()} | {int(hit)} | {time.monotonic()-start:.1f} | {cost}')
    return hit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not args.dry_run:
        roster = load_roster()
        if args.profile not in roster.profiles:
            parser.error('Supply a known roster --profile or use --dry-run')
        print('case | verdict | correct | sec | cost_usd')
    cases = json.loads(read_bounded(Path(__file__).with_name('cases.json'), 1 << 20))
    hits = {'fail': 0, 'pass': 0}
    for case in cases:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            prompt = prepare(case, repo, args.dry_run)
            if args.dry_run:
                print(f'validated {case["name"]}')
            else:
                hits[case['expected']] += evaluate(case, repo, prompt, roster.profiles[args.profile], roster.defaults)
    if args.dry_run:
        print(f'Validated {len(cases)} cases')
    else:
        for expected, label in [('fail', 'Defects detected'), ('pass', 'Clean changes accepted')]:
            print(f'{label}: {hits[expected]}/{sum(c["expected"] == expected for c in cases)}')


if __name__ == '__main__':
    main()
