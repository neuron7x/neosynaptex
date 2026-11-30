"""Stigmergic coordination — agents act only on traces left in a shared environment.

No agent sends a message to another. The only channel is the environment
directory; the only operation on it is appending one trace. Every action an
agent takes is a pure function of the trace prefix it has read:

    traces[0..n)  --fold-->  State  --next_action(agent, now)-->  Action

Environment layout::

    <env>/traces/00000000.json, 00000001.json, ...

Mutation rule (the whole concurrency protocol): a trace with sequence number
``n`` may be written only by an agent that has read exactly ``traces[0..n)``.
Writing is ``link(tmp, traces/n)``, which fails if ``n`` already exists.
The loser of a race re-reads the longer prefix and recomputes. Hence every
committed trace was decided on the complete prefix before it, and the log is a
total order agreed by all agents without locks, leaders or messages.

Determinism: ``fold`` is a pure function of the trace list; ``next_action`` is a
pure function of (state, graph, agent, now). Each trace carries a hash chain
(``prev`` -> ``hash``); a broken chain, a gap, or a trace that ``fold`` rules
illegal is fail-closed (``TraceViolation``) — no agent acts on a corrupted
environment.

Falsification: a task executed more than once with no intervening lease
expiry, a task started before all its deps are ``done``, or two agents that
read the same prefix and choose different actions under the same ``now``.
``tests/test_stigmergy.py`` checks all three, including with real parallel
processes on one filesystem.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

KINDS = ("claim", "done", "fail")
GENESIS = hashlib.sha256(b"neosynaptex.stigmergy/v1").hexdigest()


class TraceViolation(RuntimeError):
    """The environment holds a trace no honest agent could have written."""


@dataclass(frozen=True)
class Task:
    name: str
    deps: tuple[str, ...] = ()
    cmd: tuple[str, ...] = ()


@dataclass(frozen=True)
class Graph:
    tasks: Mapping[str, Task]
    order: tuple[str, ...]  # deterministic topological order
    lease_s: float = 600.0
    max_failures: int = 1

    @classmethod
    def build(cls, tasks: Sequence[Task], lease_s: float = 600.0, max_failures: int = 1) -> Graph:
        by_name = {t.name: t for t in tasks}
        if len(by_name) != len(tasks):
            raise ValueError("duplicate task name")
        for t in tasks:
            unknown = set(t.deps) - set(by_name)
            if unknown:
                raise ValueError(f"{t.name}: unknown deps {sorted(unknown)}")
        order: list[str] = []
        placed: set[str] = set()
        while len(order) < len(by_name):
            ready = sorted(
                n for n, t in by_name.items() if n not in placed and set(t.deps) <= placed
            )
            if not ready:
                raise ValueError("dependency cycle")
            order.extend(ready)
            placed.update(ready)
        return cls(by_name, tuple(order), lease_s, max_failures)

    @classmethod
    def load(cls, path: Path) -> Graph:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        tasks = [
            Task(name, tuple(spec.get("deps", ())), tuple(spec.get("cmd", ())))
            for name, spec in doc["tasks"].items()
        ]
        return cls.build(tasks, float(doc.get("lease_s", 600.0)), int(doc.get("max_failures", 1)))


@dataclass(frozen=True)
class TaskState:
    status: str = "open"  # open | claimed | done | failed
    holder: str | None = None
    claim_ts: float = 0.0
    failures: int = 0


@dataclass(frozen=True)
class State:
    tasks: Mapping[str, TaskState]
    n: int
    head: str


@dataclass(frozen=True)
class Action:
    kind: str  # work | claim | wait | halt_done | halt_failed
    task: str | None = None


@dataclass(frozen=True)
class Trace:
    seq: int
    prev: str
    agent: str
    task: str
    kind: str
    ts: float
    extra: Mapping[str, Any] = field(default_factory=dict)

    def body(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev": self.prev,
            "agent": self.agent,
            "task": self.task,
            "kind": self.kind,
            "ts": self.ts,
            "extra": dict(self.extra),
        }

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.body(), sort_keys=True).encode()).hexdigest()

    def encode(self) -> bytes:
        return (json.dumps({**self.body(), "hash": self.hash}, sort_keys=True) + "\n").encode()


# ── environment I/O ────────────────────────────────────────────────────────


def _trace_dir(env: Path) -> Path:
    return env / "traces"


def read_traces(env: Path) -> list[Trace]:
    tdir = _trace_dir(env)
    if not tdir.is_dir():
        return []
    names = sorted(p.name for p in tdir.iterdir() if p.suffix == ".json")
    traces: list[Trace] = []
    prev = GENESIS
    for i, name in enumerate(names):
        if name != f"{i:08d}.json":
            raise TraceViolation(f"gap or foreign file at position {i}: {name}")
        raw = json.loads((tdir / name).read_text(encoding="utf-8"))
        t = Trace(
            raw["seq"], raw["prev"], raw["agent"], raw["task"], raw["kind"], raw["ts"], raw["extra"]
        )
        if t.seq != i or t.prev != prev or t.hash != raw["hash"]:
            raise TraceViolation(f"hash chain broken at seq {i}")
        traces.append(t)
        prev = t.hash
    return traces


def append(env: Path, trace: Trace) -> bool:
    """Atomically publish ``trace`` at its seq. False if another agent got there first."""
    tdir = _trace_dir(env)
    tdir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=tdir, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(trace.encode())
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, tdir / f"{trace.seq:08d}.json")
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(tmp)


# ── pure core ──────────────────────────────────────────────────────────────


def _live(ts: TaskState, now: float, lease_s: float) -> bool:
    return ts.status == "claimed" and now - ts.claim_ts < lease_s


def _claimable(name: str, tasks: Mapping[str, TaskState], g: Graph, now: float) -> bool:
    ts = tasks[name]
    if ts.status in ("done", "failed") or _live(ts, now, g.lease_s):
        return False
    return all(tasks[d].status == "done" for d in g.tasks[name].deps)


def fold(traces: Sequence[Trace], g: Graph) -> State:
    tasks: dict[str, TaskState] = {n: TaskState() for n in g.order}
    head = GENESIS
    for t in traces:
        if t.task not in tasks or t.kind not in KINDS:
            raise TraceViolation(f"seq {t.seq}: unknown task/kind {t.task}/{t.kind}")
        cur = tasks[t.task]
        if t.kind == "claim":
            if not _claimable(t.task, tasks, g, t.ts):
                raise TraceViolation(f"seq {t.seq}: illegal claim of {t.task} by {t.agent}")
            tasks[t.task] = TaskState("claimed", t.agent, t.ts, cur.failures)
        else:
            if cur.status != "claimed" or cur.holder != t.agent:
                raise TraceViolation(f"seq {t.seq}: {t.kind} of {t.task} by non-holder {t.agent}")
            if t.kind == "done":
                tasks[t.task] = TaskState("done", t.agent, cur.claim_ts, cur.failures)
            else:
                f = cur.failures + 1
                status = "failed" if f >= g.max_failures else "open"
                tasks[t.task] = TaskState(status, None, 0.0, f)
        head = t.hash
    return State(tasks, len(traces), head)


def next_action(state: State, g: Graph, agent: str, now: float) -> Action:
    tasks = state.tasks
    for name in g.order:
        ts = tasks[name]
        if ts.holder == agent and _live(ts, now, g.lease_s):
            return Action("work", name)
    for name in g.order:
        if _claimable(name, tasks, g, now):
            return Action("claim", name)
    if all(ts.status == "done" for ts in tasks.values()):
        return Action("halt_done")
    if any(_live(ts, now, g.lease_s) for ts in tasks.values()):
        return Action("wait")
    # nothing live, nothing claimable, not all done: a failed task blocks the rest
    return Action("halt_failed")


# ── agent loop ─────────────────────────────────────────────────────────────

Executor = Callable[[Task], tuple[int, str]]


def shell_executor(task: Task) -> tuple[int, str]:
    if not task.cmd:
        return 0, ""
    proc = subprocess.run(list(task.cmd), capture_output=True, text=True)
    return proc.returncode, (proc.stdout + proc.stderr)[-2000:]


def run_agent(
    env: Path,
    g: Graph,
    agent: str,
    execute: Executor = shell_executor,
    clock: Callable[[], float] = time.time,
    idle: Callable[[], None] = lambda: time.sleep(0.05),
    max_steps: int = 100_000,
) -> Action:
    """Read -> decide -> append, until the environment says halt."""
    for _ in range(max_steps):
        traces = read_traces(env)
        state = fold(traces, g)
        now = clock()
        act = next_action(state, g, agent, now)
        if act.kind.startswith("halt"):
            return act
        if act.kind == "wait":
            idle()
            continue
        assert act.task is not None
        if act.kind == "claim":
            append(env, Trace(state.n, state.head, agent, act.task, "claim", now))
            continue  # won or lost, the next read decides
        rc, tail = execute(g.tasks[act.task])
        kind = "done" if rc == 0 else "fail"
        extra = {"rc": rc, "out_sha256": hashlib.sha256(tail.encode()).hexdigest()}
        while True:
            traces = read_traces(env)
            state = fold(traces, g)
            mine = state.tasks[act.task]
            if mine.holder != agent or mine.status != "claimed":
                break  # lease expired and someone reclaimed: our result is void
            if append(env, Trace(state.n, state.head, agent, act.task, kind, clock(), extra)):
                break
    raise RuntimeError(f"{agent}: no halt after {max_steps} steps")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--graph", type=Path, required=True)
    ap.add_argument("--env", type=Path, required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="act as one agent until halt")
    r.add_argument("--agent", required=True)
    sub.add_parser("state", help="print folded state of the environment")
    args = ap.parse_args(argv)
    g = Graph.load(args.graph)
    if args.cmd == "run":
        act = run_agent(args.env, g, args.agent)
        print(json.dumps({"agent": args.agent, "halt": act.kind}))
        return 0 if act.kind == "halt_done" else 1
    state = fold(read_traces(args.env), g)
    print(
        json.dumps(
            {
                "n": state.n,
                "head": state.head,
                "tasks": {k: v.__dict__ for k, v in state.tasks.items()},
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
