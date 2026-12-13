import sys
import pytest
from tadasu import AssumptionRejected, Verdict, FailureKind, law, require
from tadasu.models import (
    CheckReport,
    CheckSummary,
    Diagnostic,
    FailureDetail,
    LawResult,
    OperationalError,
    SourceSpan,
    UnsupportedFeatureError,
    build_report,
)


def test_runtime_does_not_eagerly_import_z3() -> None:
    assert "tadasu.runtime" in sys.modules
    # Importing tadasu top-level for @law / require must not force z3 import at runtime
    assert "z3" not in sys.modules


def test_law_decorator_bare_and_parameterized() -> None:
    @law
    def law_a(x: int) -> None:
        require(x > 0)
        assert x >= 1

    @law(timeout_ms=500)
    def law_b(x: int) -> None:
        assert x == x

    assert getattr(law_a, "__tadasu_law__") is True
    assert getattr(law_a, "__tadasu_timeout_ms__") is None
    assert getattr(law_b, "__tadasu_law__") is True
    assert getattr(law_b, "__tadasu_timeout_ms__") == 500
    law_a(3)
    with pytest.raises(AssumptionRejected):
        law_a(0)


def test_law_decorator_rejects_non_positive_timeout_ms() -> None:
    with pytest.raises(ValueError):
        @law(timeout_ms=0)
        def law_zero(x: int) -> None:
            assert x == x

    with pytest.raises(ValueError):
        @law(timeout_ms=-100)
        def law_negative(x: int) -> None:
            assert x == x


def test_exit_code_precedence_and_json_contract() -> None:
    proved = LawResult("laws.py::law_ok", "laws.py", 1, Verdict.PROVED, True, 1.2)
    unknown = LawResult("laws.py::law_unk", "laws.py", 5, Verdict.UNKNOWN, False, 2000.0)
    falsified = LawResult(
        "laws.py::law_bad",
        "laws.py",
        10,
        Verdict.FALSIFIED,
        False,
        12.4,
        failure=FailureDetail(
            kind=FailureKind.ASSERTION_FAILED,
            span=SourceSpan("laws.py", 12, 4),
            expression="x > 0",
            message=None,
            counterexample={"x": "0"},
        ),
    )

    r_pass = build_report([proved], duration_ms=1.5, tool_version="0.1.0")
    assert r_pass.ok is True and r_pass.exit_code == 0

    r_unk = build_report([proved, unknown], duration_ms=2001.2, tool_version="0.1.0")
    assert r_unk.ok is False and r_unk.exit_code == 2

    r_fail = build_report([proved, unknown, falsified], duration_ms=2015.0, tool_version="0.1.0")
    assert r_fail.ok is False and r_fail.exit_code == 1
    payload = r_fail.to_json_dict()
    assert payload["schema_version"] == "1.0"
    assert payload["summary"]["falsified"] == 1
    assert payload["results"][2]["failure"]["counterexample"] == {"x": "0"}


def test_exit_code_empty_vacuous_and_unsupported() -> None:
    r_empty = build_report([], duration_ms=0.5, tool_version="0.1.0")
    assert isinstance(r_empty, CheckReport)
    assert isinstance(r_empty.summary, CheckSummary)
    assert r_empty.ok is False
    assert r_empty.exit_code == 3
    assert r_empty.summary.total == 0

    vacuous = LawResult("laws.py::law_vac", "laws.py", 3, Verdict.VACUOUS, False, 1.0)
    unsupported = LawResult(
        "laws.py::law_unsup",
        "laws.py",
        8,
        Verdict.UNSUPPORTED,
        False,
        0.5,
        diagnostic=Diagnostic("loops unsupported", SourceSpan("laws.py", 9, 4)),
    )

    r_unsup = build_report([unsupported], duration_ms=0.5, tool_version="0.1.0")
    assert r_unsup.ok is False
    assert r_unsup.exit_code == 2
    assert r_unsup.summary.unsupported == 1

    r_vac = build_report([vacuous, unsupported], duration_ms=1.5, tool_version="0.1.0")
    assert r_vac.ok is False
    assert r_vac.exit_code == 1
    assert r_vac.summary.vacuous == 1
    assert r_vac.summary.unsupported == 1


def test_error_classes_carry_expected_attributes() -> None:
    diag = Diagnostic("bad feature", SourceSpan("laws.py", 12, 8))
    unsup_err = UnsupportedFeatureError(diag)
    assert unsup_err.diagnostic == diag
    assert "bad feature" in str(unsup_err)

    op_err = OperationalError("invalid configuration")
    assert op_err.message == "invalid configuration"
    assert "invalid configuration" in str(op_err)
