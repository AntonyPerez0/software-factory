"""Core types. Every other module speaks in these."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class FactoryError(Exception):
    """An expected failure with a message for the operator. The CLI prints it and exits 2."""


class Verdict(StrEnum):
    GREEN = "green"
    RED = "red"
    ERROR = "error"  # the gate could not judge; never treated as green, never blamed on an entry


class EntryState(StrEnum):
    QUEUED = "queued"
    LANDED = "landed"
    BOUNCED = "bounced"


class TaskState(StrEnum):
    OPEN = "open"
    CLAIMED = "claimed"
    HELD = "held"  # built and reviewed, waiting for a person to submit it
    SUBMITTED = "submitted"
    DONE = "done"
    FAILED = "failed"


PROJECTS = ("coordinator", "feature-engine", "performance-engine")


@dataclass(frozen=True)
class CheckResult:
    name: str
    verdict: Verdict
    work: int  # units of work the check proved it did; a green check always has work >= 1
    seconds: float
    detail: str = ""  # tail of the output when not green


@dataclass(frozen=True)
class GateReceipt:
    """What one platform said about one exact commit under one exact gate config."""

    sha: str
    platform: str
    config_hash: str
    verdict: Verdict
    checks: tuple[CheckResult, ...] = ()


@dataclass(frozen=True)
class ReviewReceipt:
    """One reviewer's approval of one exact commit."""

    sha: str
    reviewer: str  # model name; must not equal any builder of the same commit
    approved: bool
    round: int


@dataclass(frozen=True)
class Entry:
    """One unit in the merge queue. Lands as exactly one commit."""

    id: str
    head: str  # exact SHA that was reviewed
    title: str
    body: str
    submitted: int  # unix seconds; also the landed commit's date, so restacking is reproducible
    task: str | None = None
    state: EntryState = EntryState.QUEUED
    landed_sha: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    body: str
    project: str  # one of PROJECTS
    priority: int = 2  # 0 is most urgent
    source: str = "human"  # human | coordinator | trigger:<name>
    bench: str | None = None  # a perf task names the benchmark that must improve
    state: TaskState = TaskState.OPEN
    created: int = 0
    note: str = ""
    head: str | None = None


@dataclass(frozen=True)
class Event:
    """An append-only fact. `kind` values: agent, land, bounce, halt, revert, gate, review, task,
    trigger, friction, skill_eval, audit."""

    kind: str
    at: float
    data: dict = field(default_factory=dict)
