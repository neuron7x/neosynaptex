"""Autopoietic closure — one value function over the repository's own viability.

First principle: the system is viable iff it can reproduce its own
self-description from its own parts. Formally, with ``S`` the tracked tree
and ``seal(S)`` the deterministic self-description (membrane + organ hashes):

    V(S) = membrane(S) · integrity(S) · invariants(S) · reproduction(S) · operability(S)

Every term is in ``{0, 1}``; ``V`` is their product (conjunction, fail-closed).
There is no partial credit: a single broken term halts the system
(``invariants.yaml: thermodynamic_bounds.*.fail_state = system_halt``).

* membrane     — every sealed path exists; no tracked path inside the membrane
                 is unsealed (no evidence without a boundary).
* integrity    — every sealed path hashes to its sealed SHA-256.
* invariants   — ``invariants.yaml`` keeps ``fail_closed: true`` and
                 ``allow_silent_exceptions: false``; ``INVARIANTS.yaml`` is
                 ``normative`` with a non-empty invariant list.
* reproduction — ``seal(S)`` is a fixed point: two independent regenerations
                 are byte-identical to each other and to the committed lock.
* operability  — the canonical contract gate (``scripts/validate_invariants.py``)
                 exits 0.

Repair boundary: ``--repair`` regenerates ONLY the derived lock, and ONLY when
``invariants`` and ``operability`` hold. Canonical sources are never written;
a change to them enters through a commit (provenance), never through repair.

Falsification: if ``V = 1`` while any sealed byte differs from the lock, or
``V = 0`` on a tree that reproduces its committed lock with all gates green,
the function is wrong. ``tests/test_autopoiesis.py`` encodes both directions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
LOCK_NAME = "autopoiesis.lock.json"
SCHEMA = "neosynaptex.autopoiesis/v1"

# Organs: canonical governance anchors (CLAUDE.md) + the gate that proves them.
ORGANS: tuple[str, ...] = (
    "CLAUDE.md",
    "INVARIANTS.yaml",
    "Makefile",
    "invariants.yaml",
    "pyproject.toml",
    "scripts/validate_invariants.py",
    "tools/audit/autopoiesis.py",
    "uv.lock",
)
# Membrane: every tracked file under these prefixes must be sealed.
MEMBRANE_PREFIXES: tuple[str, ...] = ("evidence/",)
OPERABILITY_GATE: tuple[str, ...] = ("scripts/validate_invariants.py",)
TERMS: tuple[str, ...] = ("membrane", "integrity", "invariants", "reproduction", "operability")

GateRunner = Callable[[Path], tuple[int, str]]


@dataclass(frozen=True)
class Verdict:
    value: int
    terms: dict[str, int]
    violations: tuple[str, ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        return json.dumps(
            {"V": self.value, "terms": self.terms, "violations": list(self.violations)},
            indent=2,
            sort_keys=True,
        )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tracked(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    return sorted(p for p in out.decode("utf-8").split("\0") if p)


def membrane_paths(root: Path) -> list[str]:
    tracked = _tracked(root)
    inside = [p for p in tracked if p.startswith(MEMBRANE_PREFIXES)]
    return sorted(set(ORGANS) | set(inside))


def seal(root: Path) -> bytes:
    """Deterministic self-description of the tree. Raises on a missing organ."""
    files: dict[str, str] = {}
    chain = hashlib.sha256(SCHEMA.encode()).hexdigest()
    for rel in membrane_paths(root):
        path = root / rel
        if not path.is_file():
            raise FileNotFoundError(rel)
        digest = _sha256(path)
        files[rel] = digest
        chain = hashlib.sha256(f"{chain}{rel}\0{digest}".encode()).hexdigest()
    doc = {"schema": SCHEMA, "chain_root": chain, "n_files": len(files), "files": files}
    return (json.dumps(doc, indent=1, sort_keys=True) + "\n").encode()


def _default_gate(root: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, *OPERABILITY_GATE],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=300,
    )
    return proc.returncode, (proc.stdout + proc.stderr)[-400:]


def _check_invariants(root: Path) -> list[str]:
    bad: list[str] = []
    try:
        phys = yaml.safe_load((root / "invariants.yaml").read_text(encoding="utf-8"))
        rules = phys["architecture_rules"]
        if rules.get("fail_closed") is not True:
            bad.append("invariants.yaml: architecture_rules.fail_closed is not true")
        if rules.get("allow_silent_exceptions") is not False:
            bad.append("invariants.yaml: architecture_rules.allow_silent_exceptions is not false")
        norm = yaml.safe_load((root / "INVARIANTS.yaml").read_text(encoding="utf-8"))
        if norm.get("status") != "normative":
            bad.append("INVARIANTS.yaml: status is not normative")
        if not norm.get("invariants"):
            bad.append("INVARIANTS.yaml: invariant list is empty")
    except (OSError, yaml.YAMLError, KeyError, TypeError, AttributeError) as exc:
        bad.append(f"invariant contract unparseable: {type(exc).__name__}: {exc}")
    return bad


def value(root: Path = ROOT, gate: GateRunner = _default_gate) -> Verdict:
    violations: list[str] = []
    terms = dict.fromkeys(TERMS, 0)

    lock_path = root / LOCK_NAME
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        sealed: dict[str, str] = lock["files"]
        if lock.get("schema") != SCHEMA:
            raise ValueError(f"schema {lock.get('schema')!r} != {SCHEMA!r}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        violations.append(f"lock unreadable: {type(exc).__name__}: {exc}")
        sealed = {}
        lock_ok = False
    else:
        lock_ok = True

    current = set(membrane_paths(root))
    missing = sorted(p for p in sealed if not (root / p).is_file())
    unsealed = sorted(current - set(sealed))
    violations += [f"membrane: sealed path missing: {p}" for p in missing]
    violations += [f"membrane: unsealed path inside membrane: {p}" for p in unsealed]
    terms["membrane"] = int(lock_ok and not missing and not unsealed)

    drift = sorted(p for p in sealed if p not in missing and _sha256(root / p) != sealed[p])
    violations += [f"integrity: hash drift: {p}" for p in drift]
    terms["integrity"] = int(lock_ok and not drift and not missing)

    inv = _check_invariants(root)
    violations += inv
    terms["invariants"] = int(not inv)

    try:
        first, second = seal(root), seal(root)
        committed = lock_path.read_bytes() if lock_path.is_file() else b""
        if first != second:
            violations.append("reproduction: seal() is not deterministic")
        elif first != committed:
            violations.append("reproduction: regenerated seal differs from committed lock")
        else:
            terms["reproduction"] = 1
    except (OSError, subprocess.CalledProcessError) as exc:
        violations.append(f"reproduction: seal() failed: {type(exc).__name__}: {exc}")

    rc, tail = gate(root)
    if rc == 0:
        terms["operability"] = 1
    else:
        violations.append(f"operability: {' '.join(OPERABILITY_GATE)} rc={rc}: {tail.strip()}")

    v = 1
    for t in TERMS:
        v *= terms[t]
    return Verdict(value=v, terms=terms, violations=tuple(violations))


def repair(root: Path = ROOT, gate: GateRunner = _default_gate) -> Verdict:
    """Regenerate the derived lock iff canonical invariants and gates hold."""
    before = value(root, gate)
    if before.value == 1:
        return before
    if not (before.terms["invariants"] and before.terms["operability"]):
        return before  # fail-closed: never reseal a tree whose canon is broken
    (root / LOCK_NAME).write_bytes(seal(root))
    return value(root, gate)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--repair", action="store_true", help="reseal derived lock if canon holds")
    args = ap.parse_args(argv)
    verdict = (repair if args.repair else value)(args.root, _default_gate)
    print(verdict.to_json())
    return 0 if verdict.value == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
