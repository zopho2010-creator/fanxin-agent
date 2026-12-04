"""Single-user login, password reset, installer stamping.

The cases (single_user_cases.py) import a fresh `app` several times with different FANXIN_BASE and password settings.
`app` wires module-level state into other modules, so that must not happen inside the process that runs the rest of the
suite; they run in their own interpreter.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class SingleUserSuite(unittest.TestCase):
    def test_cases_pass_in_a_separate_process(self):
        env = {k: v for k, v in os.environ.items() if k not in ("FANXIN_ADMIN_PASSWORD", "FANXIN_PUBLIC_URL")}
        with tempfile.TemporaryDirectory() as folder:
            env["FANXIN_BASE"] = folder
            done = subprocess.run([sys.executable, "-m", "unittest", "single_user_cases"], cwd=Path(__file__).parent,
                                  env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])


if __name__ == "__main__":
    unittest.main()
