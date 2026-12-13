"""tadasu: Pure-Python AST-to-Z3 symbolic verification for Python laws."""

from __future__ import annotations

from tadasu.models import (
    CheckReport,
    CheckSummary,
    Diagnostic,
    FailureDetail,
    FailureKind,
    LawResult,
    OperationalError,
    SourceSpan,
    UnsupportedFeatureError,
    Verdict,
    build_report,
)
from tadasu.runtime import AssumptionRejected, law, require

__version__ = "0.1.0"

__all__ = [
    "AssumptionRejected",
    "CheckReport",
    "CheckSummary",
    "Diagnostic",
    "FailureDetail",
    "FailureKind",
    "LawResult",
    "OperationalError",
    "SourceSpan",
    "UnsupportedFeatureError",
    "Verdict",
    "__version__",
    "build_report",
    "law",
    "require",
]
