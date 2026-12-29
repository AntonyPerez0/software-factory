"""State on disk, one file per record, so concurrent writers never share a file.

  events/<day>/<ns>-<rand>.json    append-only facts
  tasks/<id>.json                  backlog
  queue/<id>.json                  merge-queue entries; after creation only the queue writes them
  receipts/<kind>/<key>.json       verdicts about an exact SHA or tree
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from factory.gitio import Repo
from factory.model import CheckResult, Entry, EntryState, Event, FactoryError, GateReceipt, Task, TaskState, Verdict


def write_json(path: Path, data: dict) -> None:
    """Atomic replace. A crash leaves the old file or the new one, never half of either."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


@contextmanager
def only_one(path: Path, busy: str):
    """Hold the lock file `path`, or raise with `busy`. The OS releases the lock when the process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise FactoryError(busy) from None
        yield


def _safe(key: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", key) or key.startswith("."):
        raise FactoryError(f"bad id: {key!r}")
    return key


class Store:
    def __init__(self, repo: Repo):
        self.dir = repo.state
        self.idea: str | None = None  # the idea this process works on; every agent it starts counts towards its limit

    # events
    def emit(self, kind: str, **data) -> Event:
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        write_json(self.dir / "events" / day / f"{time.time_ns()}-{secrets.token_hex(3)}.json", {"kind": kind, "at": now, "data": data})
        return Event(kind, now, data)

    def events(self, *kinds: str) -> list[Event]:
        out = [Event(**read_json(p)) for p in sorted((self.dir / "events").glob("*/[0-9]*.json"))]
        return [e for e in out if not kinds or e.kind in kinds]

    # tasks
    def save_task(self, task: Task) -> Task:
        write_json(self.dir / "tasks" / f"{_safe(task.id)}.json", asdict(task))
        return task

    def task(self, id: str) -> Task:
        raw = read_json(self.dir / "tasks" / f"{_safe(id)}.json")
        if raw is None:
            raise FactoryError(f"no task {id}")
        return Task(**{**raw, "state": TaskState(raw["state"])})

    def tasks(self) -> list[Task]:
        found = [self.task(p.stem) for p in (self.dir / "tasks").glob("[!.]*.json")]
        return sorted(found, key=lambda t: (t.priority, t.created, t.id))

    def claim(self, id: str, owner: str = "") -> bool:
        """Exactly one caller wins. Release with `release`. The claim file holds `owner`."""
        path = self.dir / "claims" / _safe(id)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(owner)
        except FileExistsError:
            return False
        return True

    def release(self, id: str) -> None:
        (self.dir / "claims" / _safe(id)).unlink(missing_ok=True)

    # queue
    def save_entry(self, entry: Entry) -> Entry:
        write_json(self.dir / "queue" / f"{_safe(entry.id)}.json", asdict(entry))
        return entry

    def entries(self, state: EntryState | None = None) -> list[Entry]:
        raws = (read_json(p) for p in (self.dir / "queue").glob("[!.]*.json"))
        found = [Entry(**{**r, "state": EntryState(r["state"])}) for r in raws if r]
        return sorted((e for e in found if state is None or e.state == state), key=lambda e: (e.submitted, e.id))

    def update_entry(self, entry: Entry, **changes) -> Entry:
        return self.save_entry(replace(entry, **changes))

    # receipts
    def put_receipt(self, kind: str, key: str, data: dict) -> None:
        write_json(self.dir / "receipts" / _safe(kind) / f"{_safe(key)}.json", data)

    def receipt(self, kind: str, key: str) -> dict | None:
        return read_json(self.dir / "receipts" / _safe(kind) / f"{_safe(key)}.json")

    def receipts(self, kind: str, prefix: str = "") -> list[dict]:
        return [read_json(p) for p in sorted((self.dir / "receipts" / _safe(kind)).glob(f"{prefix}[!.]*.json" if not prefix else f"{prefix}*.json"))]

    def put_gate(self, r: GateReceipt) -> None:
        self.put_receipt("gate", f"{r.sha}-{r.config_hash}-{r.platform}", asdict(r))

    def gate(self, sha: str, config_hash: str, platform: str) -> GateReceipt | None:
        raw = self.receipt("gate", f"{sha}-{config_hash}-{platform}")
        if raw is None:
            return None
        checks = tuple(CheckResult(**{**c, "verdict": Verdict(c["verdict"])}) for c in raw["checks"])
        return GateReceipt(**{**raw, "verdict": Verdict(raw["verdict"]), "checks": checks})
