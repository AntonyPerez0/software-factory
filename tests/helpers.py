"""Shared fixtures: a real git repo in a temp dir, isolated from the user's git config."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.gitio import Repo, clean_env  # noqa: E402

os.environ.pop("FACTORY_AGENT", None)  # an agent runs these tests too
for name in set(os.environ) - set(clean_env()):
    del os.environ[name]  # a git hook runs them as well, and there every `git` would act on the repo of that hook
os.environ.update(
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_SYSTEM=os.devnull,
    GIT_AUTHOR_NAME="Test",
    GIT_AUTHOR_EMAIL="test@example.com",
    GIT_COMMITTER_NAME="Test",
    GIT_COMMITTER_EMAIL="test@example.com",
)

PY = f'"{sys.executable}"'

# A gate whose check counts the lines of ok.txt and fails if bad.txt exists.
CONFIG = f"""
[queue]
core = ["core/**"]
reviews_required = 0

[[check]]
name = "unit"
run = '{PY} check.py'
work = 'ran (\\d+)'
skips = 'skipped (\\d+)'

[[platform]]
name = "local"
runner = "local"
"""
CHECK = """
import pathlib, sys
n = len(pathlib.Path("ok.txt").read_text().splitlines())
print(f"ran {n}, skipped {len(list(pathlib.Path('.').glob('*.skip')))}")
sys.exit(any(pathlib.Path('.').glob('*.bad')))
"""


class RepoCase(unittest.TestCase):
    config = CONFIG

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        self.repo = Repo(self.root)
        self.base = self.commit({"factory.toml": self.config, "check.py": CHECK, "ok.txt": "1\n2\n3\n"}, "base")
        self.repo.git("checkout", "-q", "--detach")

    def commit(self, files: dict[str, str | None], msg: str) -> str:
        """Write files (None deletes) in the current checkout and commit."""
        for name, text in files.items():
            p = self.root / name
            if text is None:
                p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf-8")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.repo.sha("HEAD")

    def change(self, files: dict[str, str | None], msg: str = "change", base: str | None = None) -> str:
        """A commit on top of base (default main), without moving any branch."""
        self.repo.git("checkout", "-q", "--detach", base or "main")
        sha = self.commit(files, msg)
        self.repo.git("checkout", "-q", "--detach", "main")
        return sha
