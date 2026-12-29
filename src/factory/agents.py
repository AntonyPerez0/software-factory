"""Run one agent CLI: prompt on stdin, text back, an `agent_start` event before each run and an `agent` event after it."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Iterator

from factory import gate
from factory.config import Model
from factory.gitio import clean_env
from factory.model import FactoryError

MARK = "FACTORY_AGENT"  # tells an agent and all it starts that they are one, and which run they belong to


class AgentError(FactoryError):
    """The agent itself could not work, as when an account is at its usage limit. It says nothing about the task."""


def stop_all() -> None:
    """Kill every agent and script this process started. They run in their own sessions, so Ctrl-C does not reach them."""
    gate.stop_running()


def _parse(out: str) -> tuple[str, bool]:
    """Text and error flag from `claude -p --output-format json`; plain text passes through."""
    try:
        data = json.loads(out)
    except ValueError:
        return out, False
    if not isinstance(data, dict) or "is_error" not in data:
        return out, False
    return str(data.get("result", "")), bool(data["is_error"])


def _wait(proc: subprocess.Popen, timeout: float, *outputs) -> str:
    """Why the run failed, or "". It may neither run forever nor fill the disk."""
    end, code = time.monotonic() + timeout, None
    while code is None and (left := end - time.monotonic()) > 0:
        with suppress(subprocess.TimeoutExpired):
            code = proc.wait(min(left, 0.2))
        if sum(os.fstat(f.fileno()).st_size for f in outputs) > gate.MAX_OUTPUT:
            return f"was stopped because it printed more than {gate.MAX_OUTPUT // 10**6} MB"
    return f"timed out after {timeout}s" if code is None else f"exit {code}" if code else ""


def run_agent(store, model: Model, prompt: str, cwd: Path, timeout: int, role: str) -> str:
    run = {"run": secrets.token_hex(8), "role": role, "model": model.name, "idea": store.idea}
    env = clean_env() | {"PWD": str(cwd), MARK: run["run"]}
    env.pop("OLDPWD", None)  # it would point the agent back at the repo the factory runs in
    # Written first: if we are killed, this is all that says the run took place.
    store.emit("agent_start", **run)
    start, problem = time.monotonic(), "was stopped"
    # Files, not pipes: a grandchild that keeps a pipe open would block the read past the timeout.
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(prompt.encode("utf-8"))
        stdin.seek(0)
        try:
            argv = [shutil.which(model.cmd[0]) or model.cmd[0], *model.cmd[1:]]
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True)
            gate._running.add(proc)
            try:
                problem = _wait(proc, timeout, stdout, stderr)
            finally:
                gate._kill_tree(proc)
                proc.wait()
                gate._running.discard(proc)
                _stop_marked({run["run"]})  # an agent starts its commands in sessions of their own
            out, err = (f.seek(0) or f.read(gate.MAX_OUTPUT).decode("utf-8", "replace") for f in (stdout, stderr))
            text, is_error = _parse(out)
            problem = problem or ("reported an error" if is_error else "")
        except OSError as e:
            problem, text, err = f"could not start: {e}", "", ""
        finally:  # also when Ctrl-C ends it
            store.emit("agent", **run, seconds=round(time.monotonic() - start, 1), ok=not problem)
    if problem:
        kind = AgentError if problem.startswith(("exit", "could not start", "reported")) else FactoryError
        raise kind(f"{role} agent {problem}: {(err.strip() or text.strip())[-1000:]}")
    return text


def _environments() -> Iterator[tuple[int, set[bytes]]]:
    """The environment that each process was started with, where this system shows it to us. Windows does not."""
    if Path("/proc/self/environ").exists():
        for path in Path("/proc").glob("[0-9]*/environ"):
            with suppress(OSError):  # it ended, or it is not ours
                yield int(path.parent.name), set(path.read_bytes().split(b"\0"))
    elif os.name != "nt":
        for line in subprocess.run(["ps", "-axEww", "-o", "pid=,command="], capture_output=True).stdout.splitlines():
            pid, *words = line.split()
            yield int(pid), set(words)


def _stop_marked(runs: set[str]) -> None:
    """Kill every process that belongs to one of these runs, whatever group or session it is in.
    What tells them is the id of the run in their environment, never a pid: a pid can belong to another process by now."""
    marks = {f"{MARK}={run}".encode() for run in runs}
    for _ in range(5):  # one may start another while we look
        found = [pid for pid, environment in _environments() if not marks.isdisjoint(environment)] if marks else []
        for pid in found:
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        if not found:
            return


def stop_orphans(store) -> None:
    """Kill the agents that outlived an earlier `factory idea`. The caller holds the idea lock, so no other idea has agents."""
    events = store.events("agent_start", "agent")
    ended = {e.data.get("run") for e in events if e.kind == "agent"}
    _stop_marked({e.data["run"] for e in events if e.data.get("idea") and e.data["run"] not in ended})
