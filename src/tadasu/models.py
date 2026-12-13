"""Core verdict, diagnostic, failure, report, and error models for tadasu."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

SCHEMA_VERSION = "1.0"


class Verdict(StrEnum):
    """Verification outcome for a single symbolic law."""

    PROVED = "PROVED"
    FALSIFIED = "FALSIFIED"
    VACUOUS = "VACUOUS"
    UNKNOWN = "UNKNOWN"
    UNSUPPORTED = "UNSUPPORTED"


class FailureKind(StrEnum):
    """Classification of a counterexample failure inside a falsified law."""

    ASSERTION_FAILED = "AssertionFailed"
    ZERO_DIVISION = "ZeroDivisionError"
    UNHANDLED_EXCEPTION = "UnhandledException"


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """Source file location associated with a law, failure, or diagnostic."""

    file: str
    line: int
    col: int = 0


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Human-readable diagnostic message paired with its source location."""

    message: str
    span: SourceSpan

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize the diagnostic to a JSON-compatible dictionary."""
        return {
            "message": self.message,
            "file": self.span.file,
            "line": self.span.line,
            "col": self.span.col,
        }


@dataclass(frozen=True, slots=True)
class FailureDetail:
    """Counterexample and failing expression details for a FALSIFIED verdict."""

    kind: FailureKind
    span: SourceSpan
    expression: str
    message: str | None
    counterexample: dict[str, str]

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize the failure detail to a JSON-compatible dictionary."""
        return {
            "kind": self.kind.value,
            "file": self.span.file,
            "line": self.span.line,
            "expression": self.expression,
            "message": self.message,
            "counterexample": dict(self.counterexample),
        }


@dataclass(frozen=True, slots=True)
class LawResult:
    """Verification result for one discovered ``@law`` function."""

    law_id: str
    file: str
    line: int
    status: Verdict
    cached: bool
    duration_ms: float
    failure: FailureDetail | None = None
    diagnostic: Diagnostic | None = None

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize the law result to a JSON-compatible dictionary."""
        return {
            "law_id": self.law_id,
            "file": self.file,
            "line": self.line,
            "status": self.status.value,
            "cached": self.cached,
            "duration_ms": self.duration_ms,
            "failure": self.failure.to_json_dict() if self.failure is not None else None,
            "diagnostic": self.diagnostic.to_json_dict() if self.diagnostic is not None else None,
        }


@dataclass(frozen=True, slots=True)
class CheckSummary:
    """Aggregated verdict counts and timing for a verification run."""

    total: int
    proved: int
    falsified: int
    vacuous: int
    unknown: int
    unsupported: int
    cached: int
    duration_ms: float

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize the summary to a JSON-compatible dictionary."""
        return {
            "total": self.total,
            "proved": self.proved,
            "falsified": self.falsified,
            "vacuous": self.vacuous,
            "unknown": self.unknown,
            "unsupported": self.unsupported,
            "cached": self.cached,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class CheckReport:
    """Complete verification report including exit code, summary, and per-law results."""

    schema_version: str
    tool_version: str
    ok: bool
    exit_code: int
    summary: CheckSummary
    results: tuple[LawResult, ...]

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize the complete report to the ``--json`` output schema."""
        return {
            "schema_version": self.schema_version,
            "tool_version": self.tool_version,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "summary": self.summary.to_json_dict(),
            "results": [result.to_json_dict() for result in self.results],
        }


class UnsupportedFeatureError(Exception):
    """Raised when a law or dependency uses syntax outside the supported subset."""

    def __init__(self, diagnostic: Diagnostic) -> None:
        super().__init__(diagnostic.message)
        self.diagnostic = diagnostic


class OperationalError(Exception):
    """Raised on configuration, discovery, syntax, import, or tamper errors."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def build_report(
    results: Sequence[LawResult],
    duration_ms: float,
    tool_version: str,
) -> CheckReport:
    """Aggregate per-law results into a ``CheckReport`` with strict exit code precedence.

    Args:
        results: Ordered sequence of ``LawResult`` outcomes for all checked laws.
        duration_ms: Total verification run wall-clock duration in milliseconds.
        tool_version: Version string of ``tadasu`` embedded in the report.

    Returns:
        Completed ``CheckReport`` with ``exit_code`` set to ``0`` (all proved),
        ``1`` (any falsified or vacuous), ``2`` (any unknown or unsupported),
        or ``3`` (zero laws checked).
    """
    counts = {verdict: 0 for verdict in Verdict}
    cached_count = 0
    for result in results:
        counts[result.status] += 1
        if result.cached:
            cached_count += 1

    total = len(results)
    proved = counts[Verdict.PROVED]
    falsified = counts[Verdict.FALSIFIED]
    vacuous = counts[Verdict.VACUOUS]
    unknown = counts[Verdict.UNKNOWN]
    unsupported = counts[Verdict.UNSUPPORTED]

    if total == 0:
        exit_code = 3
    elif falsified + vacuous > 0:
        exit_code = 1
    elif unknown + unsupported > 0:
        exit_code = 2
    else:
        exit_code = 0

    summary = CheckSummary(
        total=total,
        proved=proved,
        falsified=falsified,
        vacuous=vacuous,
        unknown=unknown,
        unsupported=unsupported,
        cached=cached_count,
        duration_ms=duration_ms,
    )
    return CheckReport(
        schema_version=SCHEMA_VERSION,
        tool_version=tool_version,
        ok=(exit_code == 0),
        exit_code=exit_code,
        summary=summary,
        results=tuple(results),
    )


__all__ = [
    "CheckReport",
    "CheckSummary",
    "Diagnostic",
    "FailureDetail",
    "FailureKind",
    "LawResult",
    "OperationalError",
    "SCHEMA_VERSION",
    "SourceSpan",
    "UnsupportedFeatureError",
    "Verdict",
    "build_report",
]
