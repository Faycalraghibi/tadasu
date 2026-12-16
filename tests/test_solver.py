from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import z3

from tadasu.discovery import discover_laws_in_file
from tadasu.lowering import LoweredLaw, lower_law
from tadasu.models import FailureKind, Verdict
from tadasu.resolver import ProjectResolver
from tadasu.solver import verify_lowered_law


def _verify(tmp_path: Path, code: str, timeout_ms: int = 2000) -> list[Any]:
    f = tmp_path / "laws.py"
    f.write_text(code, encoding="utf-8")
    resolver = ProjectResolver([tmp_path])
    results = []
    for item in discover_laws_in_file(f, tmp_path):
        lowered = lower_law(resolver.collect_law_slice(item), resolver)
        results.append(verify_lowered_law(lowered, default_timeout_ms=timeout_ms))
    return results


def _lower_single(tmp_path: Path, code: str) -> LoweredLaw:
    f = tmp_path / "laws.py"
    f.write_text(code, encoding="utf-8")
    resolver = ProjectResolver([tmp_path])
    item = discover_laws_in_file(f, tmp_path)[0]
    return lower_law(resolver.collect_law_slice(item), resolver)


def test_proved_falsified_vacuous_and_defensive_raise(tmp_path: Path) -> None:
    (tmp_path / "pricing.py").write_text(
        "def discount(cents: int, bps: int) -> int:\n"
        "    if cents < 0 or bps < 0 or bps > 10_000:\n"
        "        raise ValueError('out of range')\n"
        "    return cents - (cents * bps) // 10_000\n",
        encoding="utf-8",
    )
    res = _verify(
        tmp_path,
        "from tadasu import law, require\n"
        "from pricing import discount\n\n"
        "@law\n"
        "def law_valid_range_proved(cents: int, bps: int) -> None:\n"
        "    require(0 <= cents <= 100_000)\n"
        "    require(0 <= bps <= 10_000)\n"
        "    assert 0 <= discount(cents, bps) <= cents\n\n"
        "@law\n"
        "def law_missing_upper_bound_hits_raise(cents: int, bps: int) -> None:\n"
        "    require(0 <= cents <= 100)\n"
        "    require(bps >= 0)\n"
        "    assert discount(cents, bps) <= cents\n\n"
        "@law\n"
        "def law_contradictory_requires_is_vacuous(x: int) -> None:\n"
        "    require(x > 10)\n"
        "    require(x < 5)\n"
        "    assert x == 999\n",
    )
    assert res[0].status == Verdict.PROVED
    assert res[0].law_id == "laws.py::law_valid_range_proved"
    assert res[0].file == "laws.py"
    assert res[0].cached is False
    assert res[0].duration_ms >= 0.0
    assert res[0].failure is None
    assert res[0].diagnostic is None

    assert res[1].status == Verdict.FALSIFIED
    assert res[1].diagnostic is None
    assert res[1].failure is not None
    assert res[1].failure.kind == FailureKind.UNHANDLED_EXCEPTION
    assert int(res[1].failure.counterexample["bps"]) > 10_000

    assert res[2].status == Verdict.VACUOUS
    assert res[2].failure is None
    assert res[2].diagnostic is not None
    assert res[2].diagnostic.span.file == "laws.py"
    assert res[2].diagnostic.span.line == res[2].line


def test_safety_obligation_before_require_is_falsified_while_short_circuit_is_proved(
    tmp_path: Path,
) -> None:
    res = _verify(
        tmp_path,
        "from tadasu import require\n\n"
        "def law_crash_before_require(x: int) -> None:\n"
        "    y = 100 // x\n"
        "    require(x > 0)\n"
        "    assert y >= 0\n\n"
        "def law_short_circuit_require(x: int) -> None:\n"
        "    require(x != 0 and 100 // x > 5)\n"
        "    assert x != 0\n\n"
        "def law_crash_before_contradictory_requires(x: int) -> None:\n"
        "    y = 100 // x\n"
        "    require(x > 10)\n"
        "    require(x < 5)\n"
        "    assert y >= 0\n",
    )
    assert res[0].status == Verdict.FALSIFIED
    assert res[0].failure is not None
    assert res[0].failure.kind == FailureKind.ZERO_DIVISION
    assert res[0].failure.counterexample == {"x": "0"}
    assert res[1].status == Verdict.PROVED

    # Pre-require crash must be caught by Query 1 before Query 2 detects contradictory requires
    assert res[2].status == Verdict.FALSIFIED
    assert res[2].failure is not None
    assert res[2].failure.kind == FailureKind.ZERO_DIVISION
    assert res[2].failure.counterexample == {"x": "0"}


def test_zero_arg_law_and_earliest_failing_obligation(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        "def law_zero_args_ok() -> None:\n"
        "    assert 2 + 2 == 4\n\n"
        "def law_two_asserts(x: int) -> None:\n"
        "    assert x != 0, 'first fails'\n"
        "    assert x > 10, 'second'\n",
    )
    assert res[0].status == Verdict.PROVED
    assert res[1].status == Verdict.FALSIFIED
    assert res[1].failure is not None
    assert res[1].failure.kind == FailureKind.ASSERTION_FAILED
    # For x = 0 both fail, solver must report the first obligation in execution order
    if res[1].failure.counterexample["x"] == "0":
        assert res[1].failure.message == "first fails"


def test_empty_obligations_vacuous_and_proved(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        "from tadasu import law, require\n\n"
        "@law\n"
        "def law_zero_assert_vacuous(x: int) -> None:\n"
        "    require(x > 10)\n"
        "    require(x < 5)\n\n"
        "@law\n"
        "def law_zero_assert_no_requires(x: int) -> None:\n"
        "    pass\n\n"
        "@law\n"
        "def law_zero_assert_feasible_require(x: int) -> None:\n"
        "    require(x > 0)\n",
    )
    assert res[0].status == Verdict.VACUOUS
    assert res[0].failure is None
    assert res[0].diagnostic is not None
    assert res[0].diagnostic.span.file == "laws.py"
    assert res[0].diagnostic.span.line == res[0].line

    assert res[1].status == Verdict.PROVED
    assert res[1].failure is None
    assert res[1].diagnostic is None

    assert res[2].status == Verdict.PROVED
    assert res[2].failure is None
    assert res[2].diagnostic is None


def test_assertion_failed_metadata_and_earliest_order_pinned(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        "from tadasu import require\n\n"
        "def law_pinned_earliest(x: int) -> None:\n"
        "    require(x == 0)\n"
        "    assert x != 0, 'first'\n"
        "    assert x > 10, 'second'\n",
    )
    assert len(res) == 1
    r = res[0]
    assert r.status == Verdict.FALSIFIED
    assert r.diagnostic is None
    assert r.failure is not None
    assert r.failure.kind == FailureKind.ASSERTION_FAILED
    assert r.failure.expression == "x != 0"
    assert r.failure.message == "first"
    assert r.failure.counterexample == {"x": "0"}
    assert r.failure.span.file == "laws.py"
    assert r.failure.span.line == 5


def test_rich_typed_counterexamples(tmp_path: Path) -> None:
    res = _verify(
        tmp_path,
        "from dataclasses import dataclass\n"
        "from enum import Enum, IntEnum\n"
        "from typing import Literal\n\n"
        "class Color(Enum):\n"
        "    RED = 'r'\n"
        "    BLUE = 'b'\n\n"
        "class Tier(IntEnum):\n"
        "    FREE = 0\n"
        "    PRO = 1\n\n"
        "@dataclass(frozen=True)\n"
        "class Order:\n"
        "    color: Color\n"
        "    tier: Tier\n"
        "    qty: int\n\n"
        "def law_rich_types(\n"
        "    order: Order,\n"
        "    mode: Literal['fast', 'safe'],\n"
        "    flag: Literal[True, False],\n"
        ") -> None:\n"
        "    assert not (\n"
        "        order.color == Color.RED\n"
        "        and order.tier == Tier.PRO\n"
        "        and order.qty == 7\n"
        "        and mode == 'safe'\n"
        "        and flag is False\n"
        "    )\n",
    )
    assert len(res) == 1
    r = res[0]
    assert r.status == Verdict.FALSIFIED
    assert r.failure is not None
    assert r.failure.kind == FailureKind.ASSERTION_FAILED
    assert r.failure.counterexample == {
        "order": "Order(color=Color.RED, tier=Tier.PRO, qty=7)",
        "mode": "'safe'",
        "flag": "False",
    }


def test_unknown_on_nonlinear_timeout_and_solver_unknown_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real @law(timeout_ms=1) on hard non-linear integer arithmetic (sum of three cubes == 42)
    hard_res = _verify(
        tmp_path,
        "from tadasu import law\n\n"
        "@law(timeout_ms=1)\n"
        "def law_sum_of_three_cubes(x: int, y: int, z: int) -> None:\n"
        "    assert x**3 + y**3 + z**3 != 42\n",
    )
    assert len(hard_res) == 1
    assert hard_res[0].status == Verdict.UNKNOWN
    assert hard_res[0].failure is None
    assert hard_res[0].diagnostic is not None
    assert hard_res[0].diagnostic.span.file == "laws.py"
    assert hard_res[0].diagnostic.span.line == hard_res[0].line

    # Deterministic check of Query 1 unknown, Query 2 unknown, and budget exhaustion before Query 2
    lowered = _lower_single(
        tmp_path,
        "from tadasu import law, require\n\n"
        "@law(timeout_ms=10)\n"
        "def law_budgeted(x: int) -> None:\n"
        "    require(x > 0)\n"
        "    assert x >= 1\n",
    )

    timeouts_seen: list[Any] = []
    # Query 1 unknown, then the bounded fallback search is also unknown.
    outcomes = iter([z3.unknown, z3.unknown])

    class FakeSolver:
        def set(self, key: str, value: Any) -> None:
            if key == "timeout":
                timeouts_seen.append(value)

        def add(self, *args: Any) -> None:
            pass

        def check(self) -> Any:
            return next(outcomes)

    monkeypatch.setattr(z3, "Solver", FakeSolver)
    r_q1_unknown = verify_lowered_law(lowered)
    assert r_q1_unknown.status == Verdict.UNKNOWN
    assert r_q1_unknown.failure is None
    assert r_q1_unknown.diagnostic is not None
    assert timeouts_seen[0] == 10
    assert len(timeouts_seen) == 2

    # Query 1 unsat, Query 2 unknown
    timeouts_seen.clear()
    outcomes = iter([z3.unsat, z3.unknown])
    r_q2_unknown = verify_lowered_law(lowered)
    assert r_q2_unknown.status == Verdict.UNKNOWN
    assert r_q2_unknown.failure is None
    assert r_q2_unknown.diagnostic is not None
    assert len(timeouts_seen) == 2
    assert timeouts_seen[0] == 10
    assert 1 <= timeouts_seen[1] <= 10

    # Budget exhausted during Query 1 before Query 2 when preconditions are non-empty
    ticks = iter([100.0, 100.015, 100.016])
    monkeypatch.setattr("tadasu.solver.time.perf_counter", lambda: next(ticks))
    timeouts_seen.clear()
    outcomes = iter([z3.unsat])
    r_budget_exhausted = verify_lowered_law(lowered)
    assert r_budget_exhausted.status == Verdict.UNKNOWN
    assert r_budget_exhausted.failure is None
    assert r_budget_exhausted.diagnostic is not None
    assert len(timeouts_seen) == 1
