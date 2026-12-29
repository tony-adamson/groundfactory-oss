"""Level 3 gates exercise committed revisions in disposable worktrees."""

import json
import subprocess

import pytest

from groundfactory import gates


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


def commit(repo):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'fixture')
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def revisions(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'source.py').write_text('value = 1\n')
    base = commit(repo)
    (repo / 'source.py').write_text('value = 2\n')
    (repo / 'test_value.py').write_text('assert value == 2\n')
    head = commit(repo)
    return repo, base, head, tmp_path / 'copies'


def assert_clean(repo, root):
    assert not list(root.glob('*'))
    assert git(repo, 'worktree', 'list', '--porcelain').count('worktree ') == 1
    assert git(repo, 'status', '--porcelain') == ''


@pytest.mark.parametrize('cmd,passed,summary,infra', [
    ('true', False, 'red_first_passed_on_base', False),
    ('exit 127', False, '127', True),
    ('test -f test_value.py && grep -q "value = 1" source.py && exit 1; exit 127', True, 'red_first', False),
])
def test_red_first(revisions, cmd, passed, summary, infra):
    repo, base, head, root = revisions
    result = gates.run_red_first(repo, repo, base, head, cmd, 2, root)
    assert result.passed is passed and result.infra_error is infra
    assert summary in result.summary
    assert_clean(repo, root)


@pytest.mark.parametrize('delete', [True, False])
def test_skip_red_first(revisions, delete):
    repo, _, head, root = revisions
    if delete:
        (repo / 'test_value.py').unlink()
    (repo / 'source.py').write_text('value = 3')
    result = gates.run_red_first(repo, repo, head, commit(repo), 'exit 127', 2, root)
    assert result == gates.GateResult(True, 'red_first_skipped_no_test_changes', '')
    assert_clean(repo, root)


def test_sabotage(revisions):
    repo, base, head, root = revisions
    prompt = gates.build_sabotage_prompt(repo, base, head)
    assert 'source.py' in prompt and 'value = 2' in prompt and 'test_value.py' not in prompt
    mutations = [{'file': 'source.py', 'target': 'value = 2', 'replacement': f'value = {n}'} for n in (0, 3)]
    result = gates.run_sabotage_mutations(repo, json.dumps(mutations), '! grep -q "value = 0" source.py', 2, root)
    assert not result.passed and 'caught 1/2' in result.summary and 'value = 3' in result.summary
    assert_clean(repo, root)


@pytest.mark.parametrize('red', [True, False])
def test_cleanup_on_exception(revisions, monkeypatch, red):
    repo, base, head, root = revisions

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(gates, 'run_check_cmd', interrupted)
    with pytest.raises(KeyboardInterrupt):
        if red:
            gates.run_red_first(repo, repo, base, head, 'true', 2, root)
        else:
            gates.run_sabotage_mutations(repo, '[{"file":"source.py","target":"2","replacement":"0"}]',
                                         'true', 2, root)
    assert_clean(repo, root)


def test_diff_filter(revisions):
    repo, base, _, _ = revisions
    (repo / 'nested').mkdir()
    (repo / 'nested/uv.lock').write_text('excluded')
    diff, stat = gates.filter_lockfiles_from_diff(repo, base, commit(repo))
    for text in (diff, stat):
        note, body = text.split('\n', 1)
        assert note == '[Omitted lockfile diffs (changed in this commit): nested/uv.lock]'
        assert 'source.py' in body and 'uv.lock' not in body


def _write_review_skills(tmp_path):
    for skill, ref in [('ops-review', 'silent-failure-taxonomy.md'), ('scope-review', 'test-rules.md')]:
        folder = tmp_path / skill
        (folder / 'references').mkdir(parents=True)
        (folder / 'SKILL.md').write_text(f'{skill} instructions: [{ref}](references/{ref})')
        (folder / 'references' / ref).write_text(f'included {ref}')


def test_critic_prompt(tmp_path):
    _write_review_skills(tmp_path)
    prompt = gates.build_critic_prompt('spec', 'estimate', 'Я' * 120000 + 'CUT', 'stat', 'oracle', tmp_path,
                                       critical_paths=['storage.rules'])
    for expected in ('Я' * 120000, 'stat', 'included silent-failure-taxonomy.md', 'included test-rules.md',
                     'ops-review instructions', 'scope-review instructions', 'OPS_REVIEW_*', 'SCOPE_REVIEW_*',
                     'VERDICT: PASS', 'VERDICT: FAIL', 'read-only access to the repository', 'Do NOT modify files',
                     'in full', 'outside the diff', 'omitted files', 'Critical/Security Paths Touched:',
                     'storage.rules', 'cross-user isolation'):
        assert expected in prompt
    assert 'CUT' not in prompt and '](references/' not in prompt
    audit_prompt = gates.build_critic_prompt('spec', None, 'diff', 'stat', 'oracle', tmp_path, epic_audit=True)
    assert 'read-only access to the repository' in audit_prompt and 'You have NO tools' not in audit_prompt
    assert "Critical/Security Paths Touched:" not in audit_prompt
    assert "outside the diff" in audit_prompt and "Do NOT modify files" in audit_prompt
    for review in (prompt, audit_prompt):
        assert 'try to disprove' in review and 'CHECKED:' in review
        assert 'NON_BLOCKING:' in review and 'omitted lockfiles' in review


@pytest.mark.parametrize('text,expected', [
    ('OPS_REVIEW_CLEAN', None), ('VERDICT: PASS\nmore', None), ('VERDICT: FAIL', None),
    ('VERDICT: PASS\n \n', 'pass'), ('NON_BLOCKING: optional\nVERDICT: PASS', 'pass'),
    ('BLOCKING: a.py:1 wrong | CHECKED: b.py:2 no guard\nVERDICT: PASS', None),
    ('BLOCKING: a.py:1 wrong | CHECKED: b.py:2 no guard\nVERDICT: FAIL', 'fail'),
    ('BLOCKING: a.py:1 wrong | CHECKED: b.py:2 no guard\nBLOCKING: guess\nVERDICT: FAIL', None),
    ('BLOCKING: a.py:1 wrong | CHECKED: not checked\nVERDICT: FAIL', None),
    ('VERDICT: FAIL\nVERDICT: PASS', None),
])
def test_verdict(text, expected):
    assert gates.parse_critic_verdict(text) == expected


@pytest.mark.parametrize('file', ['../source.py', 'missing.py', 'alias.py', 'source.py'])
def test_invalid_mutation_is_not_caught(revisions, file):
    repo, _, _, root = revisions
    (repo / 'alias.py').symlink_to(repo / 'source.py')
    commit(repo)
    mutations = [{'file': file, 'target': 'value = 2', 'replacement': 'value = 0'}]
    result = gates.run_sabotage_mutations(repo, json.dumps(mutations), 'exit 127', 2, root)
    assert result.infra_error and not result.passed and 'caught 1/1' not in result.summary
    assert_clean(repo, root)


def test_critical_paths(revisions):
    repo, base, head, _ = revisions
    assert gates.detect_critical_paths(repo, base, head) == []
    (repo / 'AGENTS.md').write_text('## Critical paths\n\n- `auth/`\n- src/*.key\n## Other\n- source.py\n')
    (repo / 'CLAUDE.md').write_text('**Security paths:**\n* private\n')
    for filename in ['auth/login.py', 'src/token.key', 'private/data', 'private2/test', 'db/firestore.rules',
                     'storage.rules', 'dist/nested/storage.rules']:
        path = repo / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert gates.detect_critical_paths(repo, base, commit(repo)) == [
        'auth/login.py', 'db/firestore.rules', 'private/data', 'src/token.key', 'storage.rules']


def test_risk_traits_detection_and_prompt(revisions, tmp_path):
    repo, base, head, _ = revisions
    assert gates.detect_risk_traits(repo, base, head) == []
    # Context-only and benign 'author' lines do not trigger traits.
    assert gates.detect_diff_traits(' payment_id = 1\n+++ b/billing.py\n+author = "alice"\n') == []
    assert gates.detect_diff_traits('+def authorize_refund(passport):\n') == ['access', 'money', 'pii']
    (repo / 'billing.py').write_text('def create_charge(user_password, phone_number):\n    return 1\n')
    assert gates.detect_risk_traits(repo, base, commit(repo)) == ['access', 'money', 'pii']
    skills = tmp_path / 'skills'
    _write_review_skills(skills)
    prompt = gates.build_critic_prompt('spec', None, '+refund()', '1 file', 'ok', skills, risk_traits=['money'])
    assert 'Risk Traits Detected in Diff: money' in prompt
