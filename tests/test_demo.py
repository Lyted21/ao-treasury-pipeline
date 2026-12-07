"""
End to end: the fictional month in demo/ through main.py and reconcile.py,
compared line by line with demo/expected/. Offline, no API key.
"""
import os
import subprocess
import sys

from conftest import ROOT


def test_demo_month_matches_expected():
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    env.pop("ANTHROPIC_API_KEY", None)
    run = subprocess.run([sys.executable, "demo.py", "--check"], cwd=ROOT, env=env,
                         capture_output=True, text=True, encoding="utf-8")
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    assert "igual a demo/expected/" in run.stdout
