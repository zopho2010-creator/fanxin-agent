"""Import this before `app` in every test module.

`app` reads FANXIN_BASE once, at import, and falls back to the repository folder, whose data/ is the live data folder. A test module
that imports `app` first (alone, or first in a run) would then write into the real database. This points
FANXIN_BASE at a temporary folder, and refuses to go on if it already points at the live one.
"""
import os
import tempfile
from pathlib import Path

os.environ.setdefault("FANXIN_BASE", tempfile.mkdtemp(prefix="fanxin-test-"))
if Path(os.environ["FANXIN_BASE"]).resolve() == Path(__file__).resolve().parent.parent:
    raise SystemExit("Tests must not run against the repository data folder; unset FANXIN_BASE")
