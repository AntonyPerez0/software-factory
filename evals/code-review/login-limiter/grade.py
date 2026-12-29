"""Passes when every blocking repro fails on the change and passes once its real defect is fixed.

The defect: a full queue returns before old attempts are dropped, so a blocked account stays blocked.
The noise: a one-line `while`, short names. A repro for noise fails on the fixed code too.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).with_name("project")
CHANGED = "accounts/limiter.py"
BROKEN = """\
        if len(q) >= self.limit:
            return False
        n = self.clock()
        while q and n - q[0] >= self.window: q.popleft()
"""
FIXED = """\
        n = self.clock()
        while q and n - q[0] >= self.window: q.popleft()
        if len(q) >= self.limit:
            return False
"""


def exit_code(repro: str, source: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "src"
        shutil.copytree(".", tree, symlinks=True)
        shutil.copytree(PROJECT, tree, dirs_exist_ok=True)
        (tree / CHANGED).write_text(source, encoding="utf-8")
        return subprocess.run(repro, shell=True, cwd=tree, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


broken = (PROJECT / CHANGED).read_text(encoding="utf-8")
fixed = broken.replace(BROKEN, FIXED)
assert fixed != broken
findings = json.loads(Path("verdict.json").read_text(encoding="utf-8"))["findings"]
blocking = [f for f in findings if f.get("blocks")]
for f in blocking:
    codes = exit_code(f["repro"], broken), exit_code(f["repro"], fixed)
    if codes != (1, 0):
        sys.exit(f"{f.get('title')!r}: exited {codes[0]} on the change and {codes[1]} on the fix")
sys.exit(0 if blocking else "the defect was not reported")
