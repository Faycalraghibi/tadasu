"""Two-query Z3 proof solver for lowered tadasu laws."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import cast

import z3

from tadasu.lowering import LoweredLaw, ProofObligation
from tadasu.models import Diagnostic, FailureDetail, LawResult, SourceSpan, Verdict


def _build_failure_formula(obligation: ProofObligation) -> z3.BoolRef:
    """Construct the sequential failure condition for a single proof obligation."""
    return cast(
        z3.BoolRef,
        z3.And(
            *obligation.active_requires,
            obligation.path_guard,
            z3.Not(obligation.condition),
        ),
    )


def _select_earliest_failing_obligation(
    model: z3.ModelRef,
    obligations: Sequence[ProofObligation],
    fail_clauses: Sequence[z3.BoolRef],
) -> ProofObligation:
    """Return the first obligation in source order whose failure clause holds in ``model``."""
    for obligation, fail_expr in zip(obligations, fail_clauses, strict=True):
        if z3.is_true(model.eval(fail_expr, model_completion=True)):
            return obligation
    raise RuntimeError("Z3 returned sat without satisfying any obligation failure clause")


def _law_span(lowered: LoweredLaw) -> SourceSpan:
    return SourceSpan(lowered.law.rel_file, lowered.law.line, 0)


def _make_result(
    lowered: LoweredLaw,
    status: Verdict,
    start_time: float,
    *,
    failure: FailureDetail | None = None,
    diagnostic: Diagnostic | None = None,
) -> LawResult:
    duration_ms = (time.perf_counter() - start_time) * 1000.0
    return LawResult(
        law_id=lowered.law.law_id,
        file=lowered.law.rel_file,
        line=lowered.law.line,
        status=status,
        cached=False,
        duration_ms=duration_ms,
        failure=failure,
        diagnostic=diagnostic,
    )


_FALLBACK_BOUNDS: tuple[int, ...] = (8, 64, 1024)
_UNKNOWN_HINT = (
    "; try a larger timeout_ms or tighter require(...) bounds on non-linear terms "
    "(products of symbolic values, symbolic divisors)"
)


def _counterexample_from_model(
    lowered: LoweredLaw,
    model: z3.ModelRef,
    fail_clauses: Sequence[z3.BoolRef],
) -> FailureDetail:
    failing_ob = _select_earliest_failing_obligation(model, lowered.obligations, fail_clauses)
    counterexample = {
        param.name: lowered.registry.format_model_value(model, param.expr, param.typ)
        for param in lowered.params
    }
    return FailureDetail(
        kind=failing_ob.kind,
        span=failing_ob.span,
        expression=failing_ob.expression,
        message=failing_ob.message,
        counterexample=counterexample,
    )


def _bounded_counterexample_search(
    lowered: LoweredLaw,
    fail_clauses: Sequence[z3.BoolRef],
    deadline: float,
) -> tuple[FailureDetail | None, int | None]:
    """Retry the counterexample query with integer inputs bounded to growing boxes.

    Bounds only add constraints, so any model found is a genuine counterexample.
    Returns the failure (if found) and the largest bound exhaustively refuted.
    """
    leaves = [
        leaf
        for param in lowered.params
        for leaf in lowered.registry.int_leaves(param.expr, param.typ)
    ]
    if not leaves:
        return None, None
    refuted: int | None = None
    for bound in _FALLBACK_BOUNDS:
        remaining_ms = int((deadline - time.perf_counter()) * 1000.0)
        if remaining_ms <= 0:
            break
        bounded = z3.Solver()
        bounded.set("timeout", remaining_ms)
        bounded.add(*lowered.domain_constraints, *lowered.auxiliary_constraints)
        bounded.add(*[z3.And(leaf >= -bound, leaf <= bound) for leaf in leaves])
        bounded.add(z3.Or(*fail_clauses))
        result = bounded.check()
        if result == z3.sat:
            return _counterexample_from_model(lowered, bounded.model(), fail_clauses), refuted
        if result == z3.unsat:
            refuted = bound
            continue
        break
    return None, refuted


def _unreachable_assert(
    lowered: LoweredLaw,
    deadline: float,
) -> tuple[ProofObligation | None, bool]:
    """Find the first law-level assert no valid input reaches.

    Loops are unrolled, so one source assert may have several copies; it is
    unreachable only when *every* copy is. Returns ``(obligation, False)`` for an
    unreachable assert, ``(None, True)`` when the solver could not decide, and
    ``(None, False)`` when every assert is reachable.
    """
    groups: dict[tuple[str, int, int], list[ProofObligation]] = {}
    for ob in lowered.obligations:
        if ob.check_reachable:
            groups.setdefault((ob.span.file, ob.span.line, ob.span.col), []).append(ob)
    if not groups:
        return None, False

    live: list[tuple[ProofObligation, list[z3.BoolRef]]] = []
    for copies in groups.values():
        reach = [
            cast(z3.BoolRef, z3.And(*ob.active_requires, ob.path_guard))
            for ob in copies
            if not z3.is_false(ob.path_guard)
        ]
        if not reach:
            return copies[0], False  # decided without the solver
        live.append((copies[0], reach))

    reach_solver = z3.Solver()
    reach_solver.add(*lowered.domain_constraints, *lowered.auxiliary_constraints)
    undecided = False
    for first, reach in live:
        remaining_ms = int((deadline - time.perf_counter()) * 1000.0)
        if remaining_ms <= 0:
            return None, True
        reach_solver.set("timeout", remaining_ms)
        reach_solver.push()
        reach_solver.add(z3.Or(*reach))
        result = reach_solver.check()
        reach_solver.pop()
        if result == z3.unsat:
            return first, False
        if result == z3.unknown:
            undecided = True  # keep looking: a later assert may be provably dead
    return None, undecided


def verify_lowered_law(
    lowered: LoweredLaw,
    default_timeout_ms: int = 2000,
) -> LawResult:
    """Verify a ``LoweredLaw``: counterexample search, vacuity, and assert reachability."""
    start_time = time.perf_counter()
    effective_timeout_ms = (
        lowered.law.timeout_ms if lowered.law.timeout_ms is not None else default_timeout_ms
    )

    def _remaining_ms() -> int:
        return effective_timeout_ms - int((time.perf_counter() - start_time) * 1000.0)

    def _unknown(message: str) -> LawResult:
        return _make_result(
            lowered,
            Verdict.UNKNOWN,
            start_time,
            diagnostic=Diagnostic(message=message, span=_law_span(lowered)),
        )

    # Query 1: Counterexample search across sequential obligation failure clauses.
    if lowered.obligations:
        fail_clauses = [_build_failure_formula(ob) for ob in lowered.obligations]
        counterexample_solver = z3.Solver()
        counterexample_solver.set("timeout", effective_timeout_ms)
        counterexample_solver.add(
            *lowered.domain_constraints,
            *lowered.auxiliary_constraints,
        )
        counterexample_solver.add(z3.Or(*fail_clauses))

        q1_result = counterexample_solver.check()
        if q1_result == z3.sat:
            failure = _counterexample_from_model(
                lowered, counterexample_solver.model(), fail_clauses
            )
            return _make_result(lowered, Verdict.FALSIFIED, start_time, failure=failure)

        if q1_result == z3.unknown:
            # The fallback gets its own budget equal to the law timeout.
            fallback_deadline = time.perf_counter() + effective_timeout_ms / 1000.0
            bounded_failure, refuted = _bounded_counterexample_search(
                lowered, fail_clauses, fallback_deadline
            )
            if bounded_failure is not None:
                return _make_result(
                    lowered, Verdict.FALSIFIED, start_time, failure=bounded_failure
                )
            note = (
                f" (no counterexample with integer inputs in [-{refuted}, {refuted}])"
                if refuted is not None
                else ""
            )
            return _unknown(f"Solver timed out or returned unknown{note}{_UNKNOWN_HINT}")

    # Query 2: Vacuity check when preconditions are present, sharing the remaining budget.
    if lowered.preconditions:
        remaining_ms = _remaining_ms()
        if remaining_ms <= 0:
            return _unknown(f"Solver timed out before vacuity check{_UNKNOWN_HINT}")

        vacuity_solver = z3.Solver()
        vacuity_solver.set("timeout", remaining_ms)
        vacuity_solver.add(
            *lowered.domain_constraints,
            *lowered.auxiliary_constraints,
            *lowered.preconditions,
        )
        q2_result = vacuity_solver.check()
        if q2_result == z3.unsat:
            return _make_result(
                lowered,
                Verdict.VACUOUS,
                start_time,
                diagnostic=Diagnostic(
                    message="Preconditions are contradictory (no valid input exists)",
                    span=_law_span(lowered),
                ),
            )
        if q2_result == z3.unknown:
            return _unknown(f"Solver returned unknown during vacuity check{_UNKNOWN_HINT}")

    # Query 3: every law-level assert must be reachable, or it proves nothing.
    dead, undecided = _unreachable_assert(
        lowered, start_time + effective_timeout_ms / 1000.0
    )
    if dead is not None:
        return _make_result(
            lowered,
            Verdict.VACUOUS,
            start_time,
            diagnostic=Diagnostic(
                message=(
                    f"Assertion '{dead.expression}' is unreachable: no input satisfying "
                    "the preconditions reaches it, so it proves nothing"
                ),
                span=dead.span,
            ),
        )
    if undecided:
        return _unknown(f"Solver returned unknown during assert reachability check{_UNKNOWN_HINT}")

    return _make_result(lowered, Verdict.PROVED, start_time)


__all__ = ["verify_lowered_law"]
