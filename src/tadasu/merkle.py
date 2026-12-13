"""Transitive Merkle AST hashing and persistent verdict cache for tadasu."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, TypeGuard

from tadasu.models import (
    Diagnostic,
    FailureDetail,
    FailureKind,
    LawResult,
    SourceSpan,
    Verdict,
)
from tadasu.resolver import LawSlice, ResolvedSymbol

CACHE_SCHEMA_VERSION = "1"

_PERSISTABLE_VERDICTS: frozenset[Verdict] = frozenset(
    {
        Verdict.PROVED,
        Verdict.FALSIFIED,
        Verdict.VACUOUS,
        Verdict.UNSUPPORTED,
    }
)
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{2,128}$")
_DOCSTRING_CONTAINER_NODES = (
    ast.Module,
    ast.ClassDef,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
)


def _is_docstring_stmt(stmt: object) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _serialize_value(value: object) -> str:
    if isinstance(value, ast.AST):
        return canonicalize_ast(value)
    if isinstance(value, list):
        inner = ",".join(_serialize_value(item) for item in value)
        return f"[{inner}]"
    return f"{type(value).__qualname__}:{value!r}"


def canonicalize_ast(node: ast.AST) -> str:
    """Serialize an AST deterministically, stripping docstrings, spans, and ``ctx``."""
    if isinstance(node, ast.Constant):
        return f"Constant({type(node.value).__qualname__}:{node.value!r})"

    parts: list[str] = []
    for field_name in node._fields:
        if field_name in {"ctx", "type_comment"}:
            continue
        value = getattr(node, field_name)
        if field_name == "body" and isinstance(node, _DOCSTRING_CONTAINER_NODES) and isinstance(value, list):
            stmts = list(value)
            if stmts and _is_docstring_stmt(stmts[0]):
                stmts = stmts[1:]
                if not stmts and not isinstance(node, ast.Module):
                    stmts = [ast.Pass()]
            value = stmts
        parts.append(f"{field_name}={_serialize_value(value)}")

    return f"{type(node).__name__}({','.join(parts)})"


def _sha256_json(payload: object) -> str:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _hash_symbol(symbol: ResolvedSymbol) -> str:
    return _sha256_json(
        [
            symbol.module_name,
            symbol.name,
            symbol.kind.value,
            canonicalize_ast(symbol.node),
        ]
    )


def compute_slice_merkle_key(
    law_slice: LawSlice,
    *,
    tool_version: str,
    z3_version: str,
    timeout_ms: int,
) -> str:
    """Compute a transitive SHA-256 Merkle cache key for a ``LawSlice``."""
    dep_hashes = [_hash_symbol(symbol) for symbol in law_slice.dependencies]
    law_hash = hashlib.sha256(canonicalize_ast(law_slice.law_node).encode("utf-8")).hexdigest()
    return _sha256_json(
        {
            "schema": CACHE_SCHEMA_VERSION,
            "tool_version": tool_version,
            "z3_version": z3_version,
            "timeout_ms": timeout_ms,
            "law": law_hash,
            "deps": dep_hashes,
        }
    )


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _deserialize_span(raw: object) -> SourceSpan | None:
    if not isinstance(raw, dict):
        return None
    file_val = raw.get("file")
    line_val = raw.get("line")
    col_val = raw.get("col", 0)
    if not isinstance(file_val, str) or not _is_int(line_val) or not _is_int(col_val):
        return None
    return SourceSpan(file=file_val, line=int(line_val), col=int(col_val))


def _serialize_failure(failure: FailureDetail) -> dict[str, Any]:
    return {
        "kind": failure.kind.value,
        "span": {
            "file": failure.span.file,
            "line": failure.span.line,
            "col": failure.span.col,
        },
        "expression": failure.expression,
        "message": failure.message,
        "counterexample": dict(failure.counterexample),
    }


def _deserialize_failure(raw: object) -> FailureDetail | None:
    if not isinstance(raw, dict):
        return None
    kind_raw = raw.get("kind")
    span = _deserialize_span(raw.get("span"))
    expr = raw.get("expression")
    msg = raw.get("message")
    cex = raw.get("counterexample")
    if not isinstance(kind_raw, str) or span is None or not isinstance(expr, str):
        return None
    if msg is not None and not isinstance(msg, str):
        return None
    if not isinstance(cex, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in cex.items()
    ):
        return None
    try:
        kind = FailureKind(kind_raw)
    except ValueError:
        return None
    return FailureDetail(
        kind=kind,
        span=span,
        expression=expr,
        message=msg,
        counterexample=dict(cex),
    )


def _serialize_diagnostic(diagnostic: Diagnostic) -> dict[str, Any]:
    return {
        "message": diagnostic.message,
        "span": {
            "file": diagnostic.span.file,
            "line": diagnostic.span.line,
            "col": diagnostic.span.col,
        },
    }


def _deserialize_diagnostic(raw: object) -> Diagnostic | None:
    if not isinstance(raw, dict):
        return None
    msg = raw.get("message")
    span = _deserialize_span(raw.get("span"))
    if not isinstance(msg, str) or span is None:
        return None
    return Diagnostic(message=msg, span=span)


class VerdictCache:
    """Content-addressed persistent JSON cache for verification verdicts."""

    def __init__(self, cache_dir: Path, enabled: bool = True) -> None:
        self._cache_dir = cache_dir
        self._enabled = enabled

    def _entry_path(self, key: str) -> Path:
        if not _SAFE_KEY_RE.fullmatch(key):
            raise ValueError(f"Invalid cache key: {key!r}")
        return self._cache_dir / f"v{CACHE_SCHEMA_VERSION}" / key[:2] / f"{key}.json"

    def get(self, key: str, law_id: str, file: str, line: int) -> LawResult | None:
        """Return a cached ``LawResult`` updated to the current law location, or ``None``."""
        if not self._enabled:
            return None
        entry_path = self._entry_path(key)
        if not entry_path.is_file():
            return None

        try:
            raw_text = entry_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict):
            return None
        if payload.get("schema_version") != CACHE_SCHEMA_VERSION:
            return None

        status_raw = payload.get("status")
        duration_raw = payload.get("duration_ms")
        if not isinstance(status_raw, str) or not _is_number(duration_raw):
            return None

        try:
            status = Verdict(status_raw)
        except ValueError:
            return None
        if status not in _PERSISTABLE_VERDICTS:
            return None

        raw_failure = payload.get("failure")
        failure: FailureDetail | None = None
        if raw_failure is not None:
            failure = _deserialize_failure(raw_failure)
            if failure is None:
                return None

        raw_diagnostic = payload.get("diagnostic")
        diagnostic: Diagnostic | None = None
        if raw_diagnostic is not None:
            diagnostic = _deserialize_diagnostic(raw_diagnostic)
            if diagnostic is None:
                return None

        return LawResult(
            law_id=law_id,
            file=file,
            line=line,
            status=status,
            cached=True,
            duration_ms=float(duration_raw),
            failure=failure,
            diagnostic=diagnostic,
        )

    def put(self, key: str, result: LawResult) -> None:
        """Persist ``result`` atomically if enabled and verdict is cacheable."""
        if not self._enabled or result.status not in _PERSISTABLE_VERDICTS:
            return

        entry_path = self._entry_path(key)
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "status": result.status.value,
            "duration_ms": result.duration_ms,
            "failure": _serialize_failure(result.failure) if result.failure is not None else None,
            "diagnostic": (
                _serialize_diagnostic(result.diagnostic) if result.diagnostic is not None else None
            ),
        }

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                delete=False,
                dir=entry_path.parent,
                prefix=f".{key}.",
                suffix=".tmp",
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                json.dump(payload, tmp_file, separators=(",", ":"), ensure_ascii=True)
            os.replace(tmp_path, entry_path)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    def clear(self) -> int:
        """Delete all cached entries under ``cache_dir / v{CACHE_SCHEMA_VERSION}``."""
        version_dir = self._cache_dir / f"v{CACHE_SCHEMA_VERSION}"
        if not version_dir.is_dir():
            return 0

        removed = 0
        for path in list(version_dir.rglob("*.json")):
            if path.is_file():
                path.unlink()
                removed += 1

        for subdir in sorted(version_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if subdir.is_dir():
                try:
                    subdir.rmdir()
                except OSError:
                    pass
        try:
            version_dir.rmdir()
        except OSError:
            pass
        return removed


__all__ = [
    "CACHE_SCHEMA_VERSION",
    "VerdictCache",
    "canonicalize_ast",
    "compute_slice_merkle_key",
]
