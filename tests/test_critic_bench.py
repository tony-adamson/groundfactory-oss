"""Offline critic benchmark smoke test."""

import runpy
import subprocess
import sys
from pathlib import Path


def test_critic_bench_dry_run(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'evals' / 'critic_bench.py'
    result = subprocess.run([sys.executable, '-I', '-S', str(script), '--dry-run'], cwd=tmp_path,
                            capture_output=True, text=True, timeout=30, check=True)
    assert result.stdout.splitlines() == ['validated preview-visibility', 'validated delivery-timeout',
                                         'validated chat-privacy', 'validated chat-privacy-fixed',
                                         'validated get-options', 'validated parser-rejects-skip', 'Validated 6 cases']


def test_scoring_requires_correct_verdict_and_blocking_location():
    score = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'evals/critic_bench.py'))['score']
    failure = 'BLOCKING: worker.py:2 loss | CHECKED: caller.py:1 no retry\nNON_BLOCKING: feed.js:1 note\nVERDICT: FAIL'
    assert score({'expected': 'fail', 'expected_file': 'worker.py'}, failure)
    assert not score({'expected': 'fail', 'expected_file': 'feed.js'}, failure)
    assert not score({'expected': 'fail', 'expected_file': 'caller.py'}, failure)
    assert not score({'expected': 'pass'}, failure)
    assert not score({'expected': 'pass'}, 'INCOMPLETE')
    assert score({'expected': 'pass'}, 'NON_BLOCKING: note\nVERDICT: PASS')
