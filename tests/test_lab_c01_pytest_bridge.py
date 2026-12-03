"""Runs the C01 lab's pytest-style test modules from the repository's unittest runner.

scripts/run-tests-parallel.py discovers unittest tests only, so it imports the eight tests/test_c01_*.py
modules (they need pytest, pinned in requirements.txt) but finds no unittest cases in them. This one
case runs them with pytest in a subprocess, so CI executes every C01 test and fails if any fails.
"""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODULES = sorted(p.name for p in (ROOT / "tests").glob("test_c01_*.py"))


class C01PytestModules(unittest.TestCase):
    def test_every_c01_pytest_module_passes(self):
        self.assertEqual(len(MODULES), 8, MODULES)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [str(ROOT / "src"), str(ROOT / "tests"), os.environ.get("PYTHONPATH", "")]))
        done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                               *(str(Path("tests") / m) for m in MODULES)],
                              cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=900)
        self.assertEqual(done.returncode, 0, done.stdout[-4000:] + done.stderr[-2000:])
