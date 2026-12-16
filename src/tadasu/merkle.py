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
from tadasu.resolver import LawSlice, ResolvedSymbol, SymbolKind

CACHE_SCHEMA_VERSION = "2"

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


def _extract_target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_extract_target_names(elt))
        return names
    if isinstance(target, ast.Starred):
        return _extract_target_names(target.value)
    return []


def _collect_arg_names(args: ast.arguments) -> set[str]:
    names: set[str] = set()
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        names.add(arg.arg)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _collect_local_bindings(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    names = _collect_arg_names(fn.args)

    def _visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.NamedExpr):
                    names.add(sub.target.id)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_extract_target_names(target))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            names.update(_extract_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_extract_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            names.add(node.target.id)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            names.add(node.rest)

        for child in ast.iter_child_nodes(node):
            _visit(child)

    for stmt in fn.body:
        _visit(stmt)
    return frozenset(names)


def _collect_free_names(node: ast.AST) -> frozenset[str]:
    free: set[str] = set()

    def _walk_args_metadata(args: ast.arguments, shadowed: frozenset[str]) -> None:
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            if arg.annotation is not None:
                _walk(arg.annotation, shadowed)
        if args.vararg is not None and args.vararg.annotation is not None:
            _walk(args.vararg.annotation, shadowed)
        if args.kwarg is not None and args.kwarg.annotation is not None:
            _walk(args.kwarg.annotation, shadowed)
        for default in args.defaults:
            _walk(default, shadowed)
        for kw_default in args.kw_defaults:
            if kw_default is not None:
                _walk(kw_default, shadowed)

    def _walk(cur: ast.AST, shadowed: frozenset[str]) -> None:
        if isinstance(cur, ast.Name):
            if isinstance(cur.ctx, ast.Load) and cur.id not in shadowed:
                free.add(cur.id)
            return
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in cur.decorator_list:
                _walk(dec, shadowed)
            _walk_args_metadata(cur.args, shadowed)
            if cur.returns is not None:
                _walk(cur.returns, shadowed)
            body_shadowed = shadowed | _collect_local_bindings(cur)
            for stmt in cur.body:
                _walk(stmt, body_shadowed)
            return
        if isinstance(cur, ast.Lambda):
            for default in cur.args.defaults:
                _walk(default, shadowed)
            for kw_default in cur.args.kw_defaults:
                if kw_default is not None:
                    _walk(kw_default, shadowed)
            _walk(cur.body, shadowed | _collect_arg_names(cur.args))
            return
        if isinstance(cur, ast.ClassDef):
            for dec in cur.decorator_list:
                _walk(dec, shadowed)
            for base in cur.bases:
                _walk(base, shadowed)
            for kw in cur.keywords:
                _walk(kw.value, shadowed)
            for stmt in cur.body:
                _walk(stmt, shadowed)
            return
        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            comp_shadowed = set(shadowed)
            for gen in cur.generators:
                _walk(gen.iter, frozenset(comp_shadowed))
                comp_shadowed.update(_extract_target_names(gen.target))
                for cond in gen.ifs:
                    _walk(cond, frozenset(comp_shadowed))
            _walk(cur.elt, frozenset(comp_shadowed))
            return
        if isinstance(cur, ast.DictComp):
            comp_shadowed = set(shadowed)
            for gen in cur.generators:
                _walk(gen.iter, frozenset(comp_shadowed))
                comp_shadowed.update(_extract_target_names(gen.target))
                for cond in gen.ifs:
                    _walk(cond, frozenset(comp_shadowed))
            frozen_comp = frozenset(comp_shadowed)
            _walk(cur.key, frozen_comp)
            _walk(cur.value, frozen_comp)
            return
        for child in ast.iter_child_nodes(cur):
            _walk(child, shadowed)

    _walk(node, frozenset())
    return frozenset(free)


def _extract_import_bindings(file_path: Path) -> dict[str, tuple[str, ...]]:
    if not file_path.is_file():
        return {}
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return {}

    bindings: dict[str, set[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                bindings.setdefault(bound, set()).add(f"import:{alias.name}")
        elif isinstance(stmt, ast.ImportFrom):
            mod_spec = f"{'.' * stmt.level}{stmt.module or ''}"
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                bindings.setdefault(bound, set()).add(f"from:{mod_spec}:{alias.name}")
    return {name: tuple(sorted(targets)) for name, targets in bindings.items()}


def _relevant_imports(
    node: ast.AST,
    file_imports: dict[str, tuple[str, ...]],
) -> list[tuple[str, tuple[str, ...]]]:
    if not file_imports:
        return []
    free_names = _collect_free_names(node)
    return sorted(
        (name, file_imports[name])
        for name in free_names
        if name in file_imports
    )


def _hash_symbol(
    symbol: ResolvedSymbol,
    imports_for_file: dict[Path, dict[str, tuple[str, ...]]],
) -> str:
    if symbol.kind == SymbolKind.STDLIB_TYPE:
        sym_imports: list[tuple[str, tuple[str, ...]]] = []
    else:
        resolved = symbol.file_path.resolve()
        if resolved not in imports_for_file:
            imports_for_file[resolved] = _extract_import_bindings(resolved)
        sym_imports = _relevant_imports(symbol.node, imports_for_file[resolved])

    return _sha256_json(
        [
            symbol.module_name,
            symbol.name,
            symbol.kind.value,
            canonicalize_ast(symbol.node),
            sym_imports,
        ]
    )


def _positions(node: ast.AST) -> list[tuple[int, int]]:
    return [
        (sub.lineno, sub.col_offset)
        for sub in ast.walk(node)
        if isinstance(sub, (ast.stmt, ast.expr))
    ]


def compute_slice_positions_digest(law_slice: LawSlice) -> str:
    """Digest of every source location in the slice (and the law's file).

    Kept out of the cache key so formatting-only edits still hit for span-free
    verdicts; results that carry spans are only reused when this digest matches.
    """
    return _sha256_json(
        [
            [law_slice.law.rel_file, _positions(law_slice.law_node)],
            *[
                [symbol.module_name, symbol.name, _positions(symbol.node)]
                for symbol in law_slice.dependencies
            ],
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
    imports_for_file: dict[Path, dict[str, tuple[str, ...]]] = {}

    law_file = law_slice.law.file_path.resolve()
    if law_file not in imports_for_file:
        imports_for_file[law_file] = _extract_import_bindings(law_file)
    law_imports = _relevant_imports(law_slice.law_node, imports_for_file[law_file])

    dep_hashes = [_hash_symbol(symbol, imports_for_file) for symbol in law_slice.dependencies]
    law_hash = _sha256_json([canonicalize_ast(law_slice.law_node), law_imports])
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

    def get(
        self,
        key: str,
        law_id: str,
        file: str,
        line: int,
        positions: str | None = None,
    ) -> LawResult | None:
        """Return a cached ``LawResult`` updated to the current law location, or ``None``.

        A result carrying failure/diagnostic spans is only reused when ``positions``
        matches the digest stored with it, so reported lines are never stale.
        """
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

        if (
            (failure is not None or diagnostic is not None)
            and positions is not None
            and payload.get("positions") != positions
        ):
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

    def put(self, key: str, result: LawResult, positions: str | None = None) -> None:
        """Persist ``result`` atomically if enabled and verdict is cacheable."""
        if not self._enabled or result.status not in _PERSISTABLE_VERDICTS:
            return

        entry_path = self._entry_path(key)
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "positions": positions,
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
        """Delete cached entries of every schema version (``cache_dir / v*``)."""
        if not self._cache_dir.is_dir():
            return 0
        removed = 0
        for version_dir in self._cache_dir.glob("v*"):
            # Only touch tadasu's own layout (v<N>/<2 chars>/<key>.json): cache_dir may be shared.
            if not version_dir.is_dir() or not version_dir.name[1:].isdigit():
                continue
            for path in list(version_dir.glob("*/*.json")):
                if (
                    path.is_file()
                    and _SAFE_KEY_RE.fullmatch(path.stem)
                    and path.parent.name == path.stem[:2]
                ):
                    path.unlink()
                    removed += 1
            for subdir in version_dir.iterdir():
                if subdir.is_dir():
                    try:
                        subdir.rmdir()  # only succeeds when empty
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
    "compute_slice_positions_digest",
]
