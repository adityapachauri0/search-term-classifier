"""Runs the engine's and the review pass's built-in regression suites (245+ cases) and the demo end to end."""
import csv
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(ROOT, 'examples', 'demo_dental')


def test_selftests():
    from stc.cli import selftest
    selftest(None)


def test_demo_classification(tmp_path):
    out = tmp_path / 'out.csv'
    subprocess.run([sys.executable, '-m', 'stc.cli', 'classify', '--skip-selftest',
                    '--manifest', os.path.join(DEMO, 'manifest.json'), '--services', os.path.join(DEMO, 'services.json'),
                    '--input', os.path.join(DEMO, 'search_terms.csv'), '--output', str(out)], check=True, cwd=ROOT)
    got = {r['Search term']: r['Verdict'] for r in csv.DictReader(open(out))}
    assert got['dentist near me'] == 'RELEVANT'
    assert got['larkspur dental'] == 'RELEVANT'
    assert got['dental assistant jobs calgary'] == 'IRRELEVANT'
    assert got['how much does invisalign cost'] == 'IRRELEVANT'
    assert got['quartzfield dental'] == 'NEEDS REVIEW'
