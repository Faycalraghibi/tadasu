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


def verify_lowered_law(
    lowered: LoweredLaw,
    default_timeout_ms: int = 2000,
) -> LawResult:
    """Verify a ``LoweredLaw`` via two-query Z3 counterexample search and vacuity check."""
    start_time = time.perf_counter()
    effective_timeout_ms = (
        lowered.law.timeout_ms if lowered.law.timeout_ms is not None else default_timeout_ms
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
            model = counterexample_solver.model()
            failing_ob = _select_earliest_failing_obligation(
                model,
                lowered.obligations,
                fail_clauses,
            )
            counterexample = {
                param.name: lowered.registry.format_model_value(model, param.expr, param.typ)
                for param in lowered.params
            }
            failure = FailureDetail(
                kind=failing_ob.kind,
                span=failing_ob.span,
                expression=failing_ob.expression,
                message=failing_ob.message,
                counterexample=counterexample,
            )
            return _make_result(lowered, Verdict.FALSIFIED, start_time, failure=failure)

        if q1_result == z3.unknown:
            return _make_result(
                lowered,
                Verdict.UNKNOWN,
                start_time,
                diagnostic=Diagnostic(
                    message="Solver timed out or returned unknown",
                    span=_law_span(lowered),
                ),
            )

    # Query 2: Vacuity check when preconditions are present, sharing the remaining timeout budget.
    if not lowered.preconditions:
        return _make_result(lowered, Verdict.PROVED, start_time)

    elapsed_ms = (time.perf_counter() - start_time) * 1000.0
    remaining_ms = effective_timeout_ms - int(elapsed_ms)
    if remaining_ms <= 0:
        return _make_result(
            lowered,
            Verdict.UNKNOWN,
            start_time,
            diagnostic=Diagnostic(
                message="Solver timed out before vacuity check",
                span=_law_span(lowered),
            ),
        )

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
        return _make_result(
            lowered,
            Verdict.UNKNOWN,
            start_time,
            diagnostic=Diagnostic(
                message="Solver returned unknown during vacuity check",
                span=_law_span(lowered),
            ),
        )

    return _make_result(lowered, Verdict.PROVED, start_time)


__all__ = ["verify_lowered_law"]
