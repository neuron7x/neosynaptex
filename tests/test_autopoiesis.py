"""Contract proofs for tools.audit.autopoiesis — both falsification directions."""

from __future__ import annotations

import itertools
import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tools.audit import autopoiesis as ap

GREEN = lambda _root: (0, "ok")  # noqa: E731
RED = lambda _root: (1, "gate down")  # noqa: E731

PHYS = "architecture_rules:\n  fail_closed: true\n  allow_silent_exceptions: false\n"
NORM = "version: 1\ninvariants:\n  - no_evidence_without_boundary\nstatus: normative\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _organism(root: Path) -> Path:
    _git(root, "init", "-q")
    for rel in ap.ORGANS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"organ {rel}\n", encoding="utf-8")
    (root / "invariants.yaml").write_text(PHYS, encoding="utf-8")
    (root / "INVARIANTS.yaml").write_text(NORM, encoding="utf-8")
    (root / "evidence").mkdir()
    (root / "evidence/a.json").write_text('{"gamma": 1.0}\n', encoding="utf-8")
    (root / "evidence/b.json").write_text('{"gamma": 0.98}\n', encoding="utf-8")
    _git(root, "add", "-A")
    (root / ap.LOCK_NAME).write_bytes(ap.seal(root))
    return root


@pytest.fixture
def org(tmp_path: Path) -> Path:
    return _organism(tmp_path)


def test_viable_organism_has_value_one(org: Path) -> None:
    v = ap.value(org, GREEN)
    assert v.value == 1, v.violations
    assert all(v.terms.values())
    assert v.violations == ()


def test_seal_is_deterministic_fixed_point(org: Path) -> None:
    assert ap.seal(org) == ap.seal(org) == (org / ap.LOCK_NAME).read_bytes()


def test_byte_drift_breaks_integrity_and_reproduction(org: Path) -> None:
    (org / "evidence/a.json").write_text('{"gamma": 1.01}\n', encoding="utf-8")
    v = ap.value(org, GREEN)
    assert v.value == 0
    assert v.terms["integrity"] == 0 and v.terms["reproduction"] == 0
    assert "integrity: hash drift: evidence/a.json" in v.violations


def test_unsealed_evidence_breaches_membrane(org: Path) -> None:
    (org / "evidence/c.json").write_text("{}\n", encoding="utf-8")
    _git(org, "add", "evidence/c.json")
    v = ap.value(org, GREEN)
    assert v.terms["membrane"] == 0 and v.value == 0


def test_missing_organ_breaches_membrane(org: Path) -> None:
    (org / "Makefile").unlink()
    v = ap.value(org, GREEN)
    assert v.terms["membrane"] == 0 and v.terms["reproduction"] == 0 and v.value == 0


def test_missing_lock_is_fail_closed(org: Path) -> None:
    (org / ap.LOCK_NAME).unlink()
    v = ap.value(org, GREEN)
    assert v.value == 0 and v.terms["membrane"] == 0 and v.terms["integrity"] == 0


def test_foreign_schema_lock_is_rejected(org: Path) -> None:
    lock = org / ap.LOCK_NAME
    lock.write_text(lock.read_text().replace(ap.SCHEMA, "other/v0"), encoding="utf-8")
    v = ap.value(org, GREEN)
    assert v.value == 0 and v.terms["membrane"] == 0
    assert any(x.startswith("lock unreadable: ValueError: schema") for x in v.violations)


@pytest.mark.parametrize(
    "text",
    [
        PHYS.replace("fail_closed: true", "fail_closed: false"),
        PHYS.replace("allow_silent_exceptions: false", "allow_silent_exceptions: true"),
        PHYS.replace("  allow_silent_exceptions: false\n", ""),
        "architecture_rules: [",
        "other: 1\n",
    ],
)
def test_weakened_invariant_contract_zeroes_value(org: Path, text: str) -> None:
    (org / "invariants.yaml").write_text(text, encoding="utf-8")
    v = ap.value(org, GREEN)
    assert v.terms["invariants"] == 0 and v.value == 0


def test_non_normative_invariants_zeroes_value(org: Path) -> None:
    (org / "INVARIANTS.yaml").write_text(NORM.replace("normative", "draft"), encoding="utf-8")
    assert ap.value(org, GREEN).terms["invariants"] == 0


def test_empty_invariant_list_zeroes_value(org: Path) -> None:
    (org / "INVARIANTS.yaml").write_text("invariants: []\nstatus: normative\n", encoding="utf-8")
    v = ap.value(org, GREEN)
    assert v.terms["invariants"] == 0
    assert "INVARIANTS.yaml: invariant list is empty" in v.violations


def test_red_gate_zeroes_operability(org: Path) -> None:
    v = ap.value(org, RED)
    assert v.terms["operability"] == 0 and v.value == 0


def test_nondeterministic_seal_fails_reproduction(
    org: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = itertools.count()
    monkeypatch.setattr(ap, "seal", lambda _root: str(next(counter)).encode())
    v = ap.value(org, GREEN)
    assert v.terms["reproduction"] == 0
    assert "reproduction: seal() is not deterministic" in v.violations


def test_repair_reseals_derived_lock_when_canon_holds(org: Path) -> None:
    (org / "evidence/c.json").write_text("{}\n", encoding="utf-8")
    _git(org, "add", "evidence/c.json")
    assert ap.value(org, GREEN).value == 0
    assert ap.repair(org, GREEN).value == 1


def test_repair_refuses_when_canon_broken(org: Path) -> None:
    (org / "evidence/a.json").write_text("{}\n", encoding="utf-8")
    (org / "invariants.yaml").write_text(PHYS.replace("true", "false"), encoding="utf-8")
    lock_before = (org / ap.LOCK_NAME).read_bytes()
    assert ap.repair(org, GREEN).value == 0
    assert (org / ap.LOCK_NAME).read_bytes() == lock_before


def test_repair_refuses_when_gate_red(org: Path) -> None:
    (org / "evidence/a.json").write_text("{}\n", encoding="utf-8")
    lock_before = (org / ap.LOCK_NAME).read_bytes()
    assert ap.repair(org, RED).value == 0
    assert (org / ap.LOCK_NAME).read_bytes() == lock_before


def test_cli_exit_code_tracks_value(org: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ap, "_default_gate", GREEN)
    assert ap.main(["--root", str(org)]) == 0
    (org / "evidence/b.json").write_text("x", encoding="utf-8")
    assert ap.main(["--root", str(org)]) == 1


@settings(
    max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    target=st.sampled_from(["evidence/a.json", "evidence/b.json", "Makefile", "uv.lock"]),
    pos=st.integers(min_value=0, max_value=10_000),
    flip=st.integers(min_value=1, max_value=255),
)
def test_any_single_byte_mutation_of_sealed_file_is_detected(
    org: Path, target: str, pos: int, flip: int
) -> None:
    path = org / target
    original = path.read_bytes()
    data = bytearray(original)
    data[pos % len(data)] ^= flip
    path.write_bytes(bytes(data))
    try:
        v = ap.value(org, GREEN)
        assert v.value == 0 and v.terms["integrity"] == 0
    finally:
        path.write_bytes(original)


def test_repository_itself_is_viable() -> None:
    """The real tree must reproduce its committed self-description."""
    v = ap.value(ap.ROOT)
    assert v.value == 1, v.to_json()
