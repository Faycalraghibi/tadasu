"""tadasu: Pure-Python AST-to-Z3 symbolic verification for Python laws."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from tadasu.engine import check_paths as check_paths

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
    "check_paths",
    "law",
    "require",
]


def __getattr__(name: str) -> Any:
    if name == "check_paths":
        from tadasu.engine import check_paths

        return check_paths
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
