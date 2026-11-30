"""Contract proofs for tools.stigmergy — coordination only through traces."""

from __future__ import annotations

import json
import multiprocessing as mp
import random
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tools import stigmergy as sg

DIAMOND = sg.Graph.build(
    [
        sg.Task("a"),
        sg.Task("b", ("a",)),
        sg.Task("c", ("a",)),
        sg.Task("d", ("b", "c")),
    ]
)


def _ok(_t: sg.Task) -> tuple[int, str]:
    return 0, ""


def _write(env: Path, *traces: tuple[str, str, str, float]) -> None:
    for agent, task, kind, ts in traces:
        state = sg.fold(sg.read_traces(env), DIAMOND)
        assert sg.append(env, sg.Trace(state.n, state.head, agent, task, kind, ts))


# ── graph ──────────────────────────────────────────────────────────────────


def test_topological_order_is_deterministic() -> None:
    assert DIAMOND.order == ("a", "b", "c", "d")
    shuffled = sg.Graph.build(
        [sg.Task("z"), sg.Task("c", ("z",)), sg.Task("b", ("z",)), sg.Task("a")]
    )
    assert shuffled.order == ("a", "z", "b", "c")


@pytest.mark.parametrize(
    "tasks",
    [
        [sg.Task("a", ("b",)), sg.Task("b", ("a",))],
        [sg.Task("a", ("zz",))],
        [sg.Task("a"), sg.Task("a")],
    ],
    ids=["cycle", "unknown deps", "duplicate"],
)
def test_malformed_graph_is_rejected(tasks: list[sg.Task], request: pytest.FixtureRequest) -> None:
    with pytest.raises(ValueError, match=request.node.callspec.id):
        sg.Graph.build(tasks)


# ── trace determines next action ──────────────────────────────────────────


def test_empty_environment_dictates_first_root(tmp_path: Path) -> None:
    s = sg.fold(sg.read_traces(tmp_path), DIAMOND)
    assert sg.next_action(s, DIAMOND, "x", 0.0) == sg.Action("claim", "a")


def test_claim_trace_dictates_work_for_holder_and_wait_for_others(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0))
    s = sg.fold(sg.read_traces(tmp_path), DIAMOND)
    assert sg.next_action(s, DIAMOND, "x", 1.0) == sg.Action("work", "a")
    assert sg.next_action(s, DIAMOND, "y", 1.0) == sg.Action("wait")


def test_done_trace_unlocks_dependents_in_order(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0), ("x", "a", "done", 1.0), ("y", "b", "claim", 2.0))
    s = sg.fold(sg.read_traces(tmp_path), DIAMOND)
    assert sg.next_action(s, DIAMOND, "z", 3.0) == sg.Action("claim", "c")
    assert sg.next_action(s, DIAMOND, "y", 3.0) == sg.Action("work", "b")


def test_expired_lease_reopens_task(tmp_path: Path) -> None:
    g = sg.Graph.build([sg.Task("a")], lease_s=10.0)
    s0 = sg.fold([], g)
    assert sg.append(tmp_path, sg.Trace(0, s0.head, "x", "a", "claim", 0.0))
    s = sg.fold(sg.read_traces(tmp_path), g)
    assert sg.next_action(s, g, "y", 9.9) == sg.Action("wait")
    assert sg.next_action(s, g, "y", 10.0) == sg.Action("claim", "a")
    assert sg.next_action(s, g, "x", 10.0) == sg.Action("claim", "a")


def test_failure_retries_then_halts_dependents(tmp_path: Path) -> None:
    g = sg.Graph.build([sg.Task("a"), sg.Task("b", ("a",))], max_failures=2)
    seq = [("x", "a", "claim"), ("x", "a", "fail"), ("y", "a", "claim"), ("y", "a", "fail")]
    for i, (agent, task, kind) in enumerate(seq):
        s = sg.fold(sg.read_traces(tmp_path), g)
        if i == 2:
            assert sg.next_action(s, g, "y", float(i)) == sg.Action("claim", "a")
        assert sg.append(tmp_path, sg.Trace(s.n, s.head, agent, task, kind, float(i)))
    s = sg.fold(sg.read_traces(tmp_path), g)
    assert s.tasks["a"].status == "failed" and s.tasks["a"].failures == 2
    assert sg.next_action(s, g, "z", 9.0) == sg.Action("halt_failed")


def test_all_done_dictates_halt(tmp_path: Path) -> None:
    for t in DIAMOND.order:
        _write(tmp_path, ("x", t, "claim", 0.0), ("x", t, "done", 0.0))
    s = sg.fold(sg.read_traces(tmp_path), DIAMOND)
    assert sg.next_action(s, DIAMOND, "anyone", 0.0) == sg.Action("halt_done")


# ── environment is fail-closed ────────────────────────────────────────────


def test_seq_slot_is_write_once(tmp_path: Path) -> None:
    s = sg.fold([], DIAMOND)
    assert sg.append(tmp_path, sg.Trace(0, s.head, "x", "a", "claim", 0.0))
    assert not sg.append(tmp_path, sg.Trace(0, s.head, "y", "a", "claim", 0.0))
    assert [t.agent for t in sg.read_traces(tmp_path)] == ["x"]
    assert not list((tmp_path / "traces").glob(".tmp-*"))


def test_tampered_trace_breaks_chain(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0), ("x", "a", "done", 1.0))
    p = tmp_path / "traces/00000000.json"
    raw = json.loads(p.read_text())
    raw["agent"] = "mallory"
    p.write_text(json.dumps(raw))
    with pytest.raises(sg.TraceViolation, match="chain"):
        sg.read_traces(tmp_path)


def test_tampered_tail_trace_is_detected(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0), ("x", "a", "done", 1.0))
    p = tmp_path / "traces/00000001.json"
    raw = json.loads(p.read_text())
    raw["kind"] = "fail"
    p.write_text(json.dumps(raw))
    with pytest.raises(sg.TraceViolation, match="chain"):
        sg.read_traces(tmp_path)


def test_rehashed_forgery_breaks_successor_link(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0), ("x", "a", "done", 1.0))
    forged = sg.Trace(0, sg.GENESIS, "mallory", "a", "claim", 0.0)
    (tmp_path / "traces/00000000.json").write_bytes(forged.encode())
    with pytest.raises(sg.TraceViolation, match="seq 1"):
        sg.read_traces(tmp_path)


def test_gap_in_sequence_is_violation(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0), ("x", "a", "done", 1.0))
    (tmp_path / "traces/00000000.json").unlink()
    with pytest.raises(sg.TraceViolation, match="gap"):
        sg.read_traces(tmp_path)


@pytest.mark.parametrize(
    "traces",
    [
        [("x", "b", "claim", 0.0)],  # deps not done
        [("x", "a", "claim", 0.0), ("y", "a", "claim", 1.0)],  # live claim stolen
        [("x", "a", "claim", 0.0), ("y", "a", "done", 1.0)],  # non-holder completes
        [("x", "a", "done", 0.0)],  # done without claim
        [("x", "a", "claim", 0.0), ("x", "a", "done", 1.0), ("x", "a", "done", 2.0)],  # twice
        [("x", "zz", "claim", 0.0)],  # unknown task
    ],
)
def test_illegal_trace_is_rejected_by_fold(traces: list[tuple[str, str, str, float]]) -> None:
    prev = sg.GENESIS
    built = []
    for i, (agent, task, kind, ts) in enumerate(traces):
        t = sg.Trace(i, prev, agent, task, kind, ts)
        built.append(t)
        prev = t.hash
    with pytest.raises(sg.TraceViolation):
        sg.fold(built, DIAMOND)


# ── determinism ───────────────────────────────────────────────────────────


def test_same_prefix_same_action_for_any_reader(tmp_path: Path) -> None:
    _write(tmp_path, ("x", "a", "claim", 0.0), ("x", "a", "done", 1.0))
    a1 = sg.next_action(sg.fold(sg.read_traces(tmp_path), DIAMOND), DIAMOND, "y", 2.0)
    a2 = sg.next_action(sg.fold(sg.read_traces(tmp_path), DIAMOND), DIAMOND, "y", 2.0)
    assert a1 == a2 == sg.Action("claim", "b")


# ── agents, interleaved in-process (property) and as real processes ────────


@st.composite
def dags(draw: st.DrawFn) -> sg.Graph:
    n = draw(st.integers(min_value=1, max_value=7))
    tasks = []
    for i in range(n):
        deps = draw(st.sets(st.integers(min_value=0, max_value=max(i - 1, 0)), max_size=i))
        tasks.append(sg.Task(f"t{i}", tuple(f"t{d}" for d in sorted(deps) if d < i)))
    return sg.Graph.build(tasks)


@settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(g=dags(), k=st.integers(min_value=1, max_value=4), seed=st.integers(0, 2**16))
def test_any_interleaving_executes_each_task_once_in_dep_order(
    tmp_path_factory: pytest.TempPathFactory, g: sg.Graph, k: int, seed: int
) -> None:
    env = tmp_path_factory.mktemp("env")
    rng = random.Random(seed)
    agents = [f"ag{i}" for i in range(k)]
    executed: list[str] = []
    halted: set[str] = set()
    for _ in range(10_000):
        live = [a for a in agents if a not in halted]
        if not live:
            break
        agent = rng.choice(live)
        s = sg.fold(sg.read_traces(env), g)
        act = sg.next_action(s, g, agent, 0.0)
        if act.kind.startswith("halt"):
            assert act.kind == "halt_done"
            halted.add(agent)
        elif act.kind == "claim":
            assert sg.append(env, sg.Trace(s.n, s.head, agent, act.task, "claim", 0.0))
        elif act.kind == "work":
            assert act.task is not None
            assert all(d in executed for d in g.tasks[act.task].deps)
            executed.append(act.task)
            assert sg.append(env, sg.Trace(s.n, s.head, agent, act.task, "done", 0.0))
    assert halted == set(agents)
    assert sorted(executed) == sorted(g.order)


def _proc_agent(env: str, log: str, agent: str) -> str:
    g = sg.Graph.build(
        [
            sg.Task("a"),
            sg.Task("b", ("a",)),
            sg.Task("c", ("a",)),
            sg.Task("d", ("a",)),
            sg.Task("e", ("b", "c", "d")),
            sg.Task("f", ("e",)),
        ]
    )

    def execute(task: sg.Task) -> tuple[int, str]:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"{task.name}\n")
        return 0, ""

    return sg.run_agent(Path(env), g, agent, execute, idle=lambda: None).kind


def test_parallel_processes_coordinate_through_filesystem_only(tmp_path: Path) -> None:
    env, log = tmp_path / "env", tmp_path / "log"
    ctx = mp.get_context("spawn")
    with ctx.Pool(4) as pool:
        out = pool.starmap(_proc_agent, [(str(env), str(log), f"p{i}") for i in range(4)])
    assert out == ["halt_done"] * 4
    ran = log.read_text().split()
    assert sorted(ran) == ["a", "b", "c", "d", "e", "f"]  # exactly once each
    assert ran[0] == "a" and ran[-2:] == ["e", "f"]
    final = sg.fold(sg.read_traces(env), sg.Graph.build([sg.Task(t) for t in "abcdef"]))
    assert final.n == 12


def test_holder_whose_lease_was_reclaimed_does_not_report(tmp_path: Path) -> None:
    g = sg.Graph.build([sg.Task("a")], lease_s=10.0)
    now = [0.0]

    def execute(_t: sg.Task) -> tuple[int, str]:
        now[0] = 50.0  # x stalls past its lease; y reclaims meanwhile
        s = sg.fold(sg.read_traces(tmp_path), g)
        assert sg.next_action(s, g, "y", now[0]) == sg.Action("claim", "a")
        assert sg.append(tmp_path, sg.Trace(s.n, s.head, "y", "a", "claim", now[0]))
        return 0, ""

    with pytest.raises(RuntimeError, match="no halt"):
        sg.run_agent(tmp_path, g, "x", execute, clock=lambda: now[0], max_steps=2)
    traces = sg.read_traces(tmp_path)
    assert [(t.agent, t.kind) for t in traces] == [("x", "claim"), ("y", "claim")]


def test_cli_runs_graph_file(tmp_path: Path) -> None:
    gfile = tmp_path / "g.yaml"
    gfile.write_text(
        "tasks:\n  a: {cmd: [python, -c, 'pass']}\n  b: {deps: [a], cmd: [python, -c, 'pass']}\n"
    )
    assert (
        sg.main(["--graph", str(gfile), "--env", str(tmp_path / "e"), "run", "--agent", "x"]) == 0
    )
    assert sg.main(["--graph", str(gfile), "--env", str(tmp_path / "e"), "state"]) == 0
    bad = tmp_path / "bad.yaml"
    bad.write_text("tasks:\n  a: {cmd: [python, -c, 'raise SystemExit(3)']}\n")
    assert sg.main(["--graph", str(bad), "--env", str(tmp_path / "f"), "run", "--agent", "x"]) == 1
