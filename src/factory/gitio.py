"""Thin git wrapper. The only place that runs git."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from factory import config
from factory.model import FactoryError


class GitError(FactoryError):
    pass


class Repo:
    def __init__(self, path: str | Path = "."):
        self.root = Path(path).resolve()
        common = Path(self.git("rev-parse", "--git-common-dir"))
        self.common = common if common.is_absolute() else (self.root / common).resolve()

    @property
    def state(self) -> Path:
        """Factory state. Shared by all worktrees and never committed."""
        return self.common / "factory"

    def run(self, *args: str, input: str | None = None, env: dict | None = None, cwd: Path | None = None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.root,
            input=input,
            env={**os.environ, "LC_ALL": "C", **(env or {})},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def git(self, *args: str, **kw) -> str:
        r = self.run(*args, **kw)
        if r.returncode:
            raise GitError(f"git {' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()}")
        return r.stdout.strip()

    def ok(self, *args: str, **kw) -> bool:
        return self.run(*args, **kw).returncode == 0

    def sha(self, rev: str) -> str:
        return self.git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")

    def show(self, rev: str, path: str) -> str | None:
        r = self.run("show", f"{rev}:{path}")
        return r.stdout if r.returncode == 0 else None

    def changed(self, base: str, head: str) -> list[str]:
        out = self.git("diff", "--name-only", "--no-renames", "-z", base, head)
        return [p for p in out.split("\0") if p]

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", a, b)

    @contextmanager
    def checkout(self, sha: str):
        """A clean detached worktree at exactly `sha`, removed on exit."""
        tmp = Path(tempfile.mkdtemp(prefix="work-"))
        tree = tmp / "src"
        try:
            self.git("worktree", "add", "--detach", "--quiet", str(tree), sha)
            if self.git("rev-parse", "HEAD", cwd=tree) != sha:
                raise GitError(f"checkout is not at {sha}")
            yield tree
        finally:
            self.run("worktree", "remove", "--force", str(tree))
            shutil.rmtree(tmp, ignore_errors=True)
            self.run("worktree", "prune")


def load_config(repo: Repo, rev: str) -> config.Config:
    """Read the config from a commit, never from the working tree."""
    text = repo.show(rev, config.CONFIG_PATH)
    if text is None:
        raise FactoryError(f"no {config.CONFIG_PATH} at {rev[:12]}; run `factory init`")
    return config.parse(text)


def main_branch(repo: Repo) -> str:
    """The branch the queue owns, as named by HEAD's config, or `main`."""
    text = repo.show("HEAD", config.CONFIG_PATH)
    return config.parse(text).main if text else "main"
