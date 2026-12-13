"""Path-guarded functional SSA AST-to-Z3 lowering engine for tadasu."""

from __future__ import annotations

import ast
import itertools
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import z3

from tadasu.discovery import DiscoveredLaw
from tadasu.models import Diagnostic, FailureKind, SourceSpan, UnsupportedFeatureError
from tadasu.resolver import LawSlice, ProjectResolver, ResolvedSymbol, SymbolKind, _collect_local_bindings
from tadasu.types import (
    BoolType,
    EnumType,
    IntEnumType,
    IntType,
    LiteralType,
    RecordType,
    TadasuType,
    Z3TypeRegistry,
    _is_stdlib_symbol,
    _resolve_expr_symbol,
)


@dataclass(frozen=True, slots=True)
class TypedExpr:
    """A statically typed Z3 expression produced during lowering."""

    typ: TadasuType
    expr: z3.ExprRef


@dataclass(frozen=True, slots=True)
class SymbolicParam:
    """Top-level symbolic input parameter of a lowered law."""

    name: str
    typ: TadasuType
    expr: z3.ExprRef


@dataclass(frozen=True, slots=True)
class ProofObligation:
    """Sequential safety or assertion proof obligation collected during lowering."""

    kind: FailureKind
    span: SourceSpan
    expression: str
    message: str | None
    active_requires: tuple[z3.BoolRef, ...]
    path_guard: z3.BoolRef
    condition: z3.BoolRef


@dataclass(frozen=True, slots=True)
class LoweredLaw:
    """Complete Z3 lowering artifact for a single ``@law`` function."""

    law: DiscoveredLaw
    registry: Z3TypeRegistry
    params: tuple[SymbolicParam, ...]
    domain_constraints: tuple[z3.BoolRef, ...]
    auxiliary_constraints: tuple[z3.BoolRef, ...]
    preconditions: tuple[z3.BoolRef, ...]
    obligations: tuple[ProofObligation, ...]


@dataclass
class _BlockState:
    env: dict[str, TypedExpr]
    declared_types: dict[str, TadasuType]
    partially_defined: dict[str, Diagnostic]
    active_guard: z3.BoolRef
    terminated: bool = False
    narrowed: bool = False


@dataclass
class _LexicalScope:
    file_path: Path
    local_shadowed: frozenset[str]
    in_helper: bool
    in_constant: bool = False
    expected_return_type: TadasuType | None = None
    returned: list[tuple[z3.BoolRef, TypedExpr]] = field(default_factory=list)


def _and_guard(g1: z3.BoolRef, g2: z3.BoolRef) -> z3.BoolRef:
    if z3.is_true(g1):
        return g2
    if z3.is_true(g2):
        return g1
    if z3.is_false(g1) or z3.is_false(g2):
        return z3.BoolVal(False)
    return cast(z3.BoolRef, z3.And(g1, g2))


def _or_guard(g1: z3.BoolRef, g2: z3.BoolRef) -> z3.BoolRef:
    if z3.is_true(g1) or z3.is_true(g2):
        return z3.BoolVal(True)
    if z3.is_false(g1):
        return g2
    if z3.is_false(g2):
        return g1
    return cast(z3.BoolRef, z3.Or(g1, g2))


def _is_numeric_or_bool(typ: TadasuType) -> bool:
    return isinstance(typ, (IntType, IntEnumType, BoolType)) or (
        isinstance(typ, LiteralType) and typ.kind in ("int", "bool")
    )


def _is_int_like(typ: TadasuType) -> bool:
    return isinstance(typ, (IntType, IntEnumType)) or (
        isinstance(typ, LiteralType) and typ.kind == "int"
    )


def _is_bool_like(typ: TadasuType) -> bool:
    return isinstance(typ, BoolType) or (
        isinstance(typ, LiteralType) and typ.kind == "bool"
    )


def _root_name_of_attr(expr: ast.expr) -> str | None:
    cur = expr
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _is_bool_literal_node(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, bool)


def _extract_raise_message(stmt: ast.Raise) -> str | None:
    if isinstance(stmt.exc, ast.Call) and stmt.exc.args:
        first = stmt.exc.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


class _LoweringEngine:
    """Stateful AST-to-Z3 lowerer for a single ``LawSlice``."""

    def __init__(self, law_slice: LawSlice, resolver: ProjectResolver) -> None:
        self.law_slice = law_slice
        self.resolver = resolver
        self.registry = Z3TypeRegistry()
        self._counter = itertools.count(1)
        self._domain_constraints: list[z3.BoolRef] = []
        self._auxiliary_constraints: list[z3.BoolRef] = []
        self._preconditions: list[z3.BoolRef] = []
        self._active_requires: list[z3.BoolRef] = []
        self._obligations: list[ProofObligation] = []
        self._const_cache: dict[tuple[Path, str], TypedExpr] = {}
        self._const_stack: list[tuple[Path, str]] = []
        self._call_stack: list[tuple[Path, str]] = []
        self._record_files: dict[str, Path] = {}

    def _fresh_name(self, prefix: str) -> str:
        return f"__tadasu_{prefix}_{next(self._counter)}"

    def _span(self, file_path: Path, node: ast.AST) -> SourceSpan:
        return SourceSpan(
            self.resolver._display_path(file_path),
            getattr(node, "lineno", 1),
            getattr(node, "col_offset", 0),
        )

    def _unsupported(self, message: str, file_path: Path, node: ast.AST) -> UnsupportedFeatureError:
        return UnsupportedFeatureError(Diagnostic(message, self._span(file_path, node)))

    def _resolve_class_type_tracked(self, sym: ResolvedSymbol) -> EnumType | IntEnumType | RecordType:
        cls_type = self.registry.resolve_class_type(sym, self.resolver)
        if isinstance(cls_type, RecordType):
            self._record_files[cls_type.qualname] = sym.file_path
        return cls_type

    def _prepopulate_dependencies(self) -> None:
        for sym in self.law_slice.dependencies:
            if sym.kind == SymbolKind.CLASS:
                self._resolve_class_type_tracked(sym)
            elif sym.kind == SymbolKind.CONSTANT:
                self._lower_constant(sym)

    def _resolve_constant_annotation(
        self,
        file_path: Path,
        ann: ast.expr,
    ) -> TadasuType | None:
        direct_sym = _resolve_expr_symbol(file_path, ann, self.resolver)
        if _is_stdlib_symbol(direct_sym, "typing", "Final"):
            return None
        if isinstance(ann, ast.Subscript):
            base_sym = _resolve_expr_symbol(file_path, ann.value, self.resolver)
            if _is_stdlib_symbol(base_sym, "typing", "Final"):
                return self.registry.resolve_annotation(file_path, ann.slice, self.resolver)
        return self.registry.resolve_annotation(file_path, ann, self.resolver)

    def _default_eval_context(
        self,
        file_path: Path,
        guard: z3.BoolRef,
    ) -> tuple[_LexicalScope, _BlockState]:
        return (
            _LexicalScope(
                file_path=file_path,
                local_shadowed=frozenset(),
                in_helper=False,
                in_constant=True,
            ),
            _BlockState(
                env={},
                declared_types={},
                partially_defined={},
                active_guard=guard,
            ),
        )

    def _lower_constant(self, sym: ResolvedSymbol) -> TypedExpr:
        key = (sym.file_path.resolve(), sym.name)
        cached = self._const_cache.get(key)
        if cached is not None:
            return cached
        if key in self._const_stack:
            raise self._unsupported(
                f"Cyclic constant definition '{sym.name}'",
                sym.file_path,
                sym.node,
            )

        self._const_stack.append(key)
        try:
            scope, state = self._default_eval_context(sym.file_path, z3.BoolVal(True))
            if isinstance(sym.node, ast.Assign):
                if not all(isinstance(t, ast.Name) for t in sym.node.targets):
                    raise self._unsupported(
                        f"Unsupported constant target for '{sym.name}'",
                        sym.file_path,
                        sym.node,
                    )
                val = self._lower_expr(sym.node.value, scope, state, state.active_guard)
            elif isinstance(sym.node, ast.AnnAssign):
                if not isinstance(sym.node.target, ast.Name) or sym.node.value is None:
                    raise self._unsupported(
                        f"Unsupported constant annotation for '{sym.name}'",
                        sym.file_path,
                        sym.node,
                    )
                val = self._lower_expr(sym.node.value, scope, state, state.active_guard)
                ann_type = self._resolve_constant_annotation(sym.file_path, sym.node.annotation)
                if ann_type is not None:
                    val = self._coerce_to_type(val, ann_type, sym.file_path, sym.node.value)
            else:
                raise self._unsupported(
                    f"Unsupported constant definition '{sym.name}'",
                    sym.file_path,
                    sym.node,
                )
        finally:
            self._const_stack.pop()

        self._const_cache[key] = val
        return val

    def lower(self) -> LoweredLaw:
        self._prepopulate_dependencies()

        law = self.law_slice.law
        law_node = self.law_slice.law_node
        law_file = law.file_path.resolve()

        self._validate_law_signature(law_file, law_node)

        params: list[SymbolicParam] = []
        init_env: dict[str, TypedExpr] = {}
        init_declared: dict[str, TadasuType] = {}

        all_args = [
            *law_node.args.posonlyargs,
            *law_node.args.args,
            *law_node.args.kwonlyargs,
        ]
        for arg in all_args:
            if arg.annotation is None:
                raise self._unsupported(
                    f"Missing type annotation for parameter '{arg.arg}'",
                    law_file,
                    arg,
                )
            param_type = self.registry.resolve_annotation(law_file, arg.annotation, self.resolver)
            expr, dom = self.registry.fresh_var(arg.arg, param_type)
            self._domain_constraints.extend(dom)
            params.append(SymbolicParam(name=arg.arg, typ=param_type, expr=expr))
            init_env[arg.arg] = TypedExpr(param_type, expr)
            init_declared[arg.arg] = param_type

        scope = _LexicalScope(
            file_path=law_file,
            local_shadowed=_collect_local_bindings(law_node),
            in_helper=False,
            expected_return_type=None,
        )
        state = _BlockState(
            env=init_env,
            declared_types=init_declared,
            partially_defined={},
            active_guard=z3.BoolVal(True),
        )
        self._lower_stmts(law_node.body, scope, state)

        return LoweredLaw(
            law=law,
            registry=self.registry,
            params=tuple(params),
            domain_constraints=tuple(self._domain_constraints),
            auxiliary_constraints=tuple(self._auxiliary_constraints),
            preconditions=tuple(self._preconditions),
            obligations=tuple(self._obligations),
        )

    def _validate_law_signature(self, law_file: Path, law_node: ast.FunctionDef) -> None:
        if law_node.args.vararg is not None:
            raise self._unsupported("'*args' is not supported", law_file, law_node.args.vararg)
        if law_node.args.kwarg is not None:
            raise self._unsupported("'**kwargs' is not supported", law_file, law_node.args.kwarg)
        if law_node.returns is not None:
            if not (
                isinstance(law_node.returns, ast.Constant)
                and law_node.returns.value is None
            ):
                raise self._unsupported(
                    "Law functions must have '-> None' or no return annotation",
                    law_file,
                    law_node.returns,
                )
        for dec in law_node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            sym = _resolve_expr_symbol(law_file, target, self.resolver)
            is_law_dec = _is_stdlib_symbol(sym, "tadasu", "law") or (
                isinstance(target, ast.Name) and target.id == "law" and sym is None
            )
            if not is_law_dec:
                raise self._unsupported(
                    f"Unsupported decorator '{ast.unparse(dec)}' on law function",
                    law_file,
                    dec,
                )

    def _to_int(self, tv: TypedExpr, file_path: Path, node: ast.AST) -> z3.ExprRef:
        if _is_int_like(tv.typ):
            return tv.expr
        if _is_bool_like(tv.typ):
            return cast(z3.ExprRef, z3.If(tv.expr, z3.IntVal(1), z3.IntVal(0)))
        raise self._unsupported(
            f"Expected int/bool/IntEnum expression, got {tv.typ}",
            file_path,
            node,
        )

    def _to_bool(self, tv: TypedExpr, file_path: Path, node: ast.AST) -> z3.BoolRef:
        if _is_bool_like(tv.typ):
            return cast(z3.BoolRef, tv.expr)
        if _is_int_like(tv.typ):
            return cast(z3.BoolRef, tv.expr != 0)
        if isinstance(tv.typ, LiteralType) and tv.typ.kind == "str":
            if "" in tv.typ.values:
                return cast(z3.BoolRef, tv.expr != self.registry.str_literal_expr(tv.typ, ""))
            return z3.BoolVal(True)
        if isinstance(tv.typ, EnumType):
            return z3.BoolVal(True)
        if isinstance(tv.typ, RecordType):
            if len(tv.typ.fields) == 0:
                raise self._unsupported(
                    f"Boolean truthiness of empty record '{tv.typ.name}' is not supported",
                    file_path,
                    node,
                )
            return z3.BoolVal(True)
        raise self._unsupported(f"Cannot convert {tv.typ} to bool", file_path, node)

    def _coerce_to_type(
        self,
        tv: TypedExpr,
        target: TadasuType,
        file_path: Path,
        node: ast.AST,
    ) -> TypedExpr:
        if tv.typ == target:
            return tv

        if isinstance(target, IntType):
            if _is_numeric_or_bool(tv.typ):
                return TypedExpr(target, self._to_int(tv, file_path, node))
            raise self._unsupported(f"Cannot coerce {tv.typ} to int", file_path, node)

        if isinstance(target, BoolType):
            if _is_bool_like(tv.typ):
                return TypedExpr(target, tv.expr)
            raise self._unsupported(f"Cannot coerce {tv.typ} to bool", file_path, node)

        if isinstance(target, LiteralType):
            if target.kind == "str":
                if not (isinstance(tv.typ, LiteralType) and tv.typ.kind == "str"):
                    raise self._unsupported(
                        f"Expected {target}, got {tv.typ}", file_path, node
                    )
                src_vals = tuple(str(v) for v in tv.typ.values)
                dst_vals = tuple(str(v) for v in target.values)
                if not set(src_vals).issubset(set(dst_vals)):
                    raise self._unsupported(
                        f"Literal values {src_vals} are not a subset of {dst_vals}",
                        file_path,
                        node,
                    )
                if set(src_vals) == set(dst_vals):
                    return TypedExpr(target, tv.expr)
                if len(src_vals) == 1:
                    return TypedExpr(target, self.registry.str_literal_expr(target, src_vals[0]))
                lifted = self.registry.str_literal_expr(target, src_vals[-1])
                for val in reversed(src_vals[:-1]):
                    src_c = self.registry.str_literal_expr(tv.typ, val)
                    dst_c = self.registry.str_literal_expr(target, val)
                    lifted = z3.If(tv.expr == src_c, dst_c, lifted)
                return TypedExpr(target, lifted)

            if target.kind == "int":
                if isinstance(tv.typ, LiteralType) and tv.typ.kind == "int":
                    if set(tv.typ.values).issubset(set(target.values)):
                        return TypedExpr(target, tv.expr)
                    raise self._unsupported(
                        f"Literal values {tv.typ.values} are not a subset of {target.values}",
                        file_path,
                        node,
                    )
                if isinstance(tv.typ, IntType) and z3.is_int_value(tv.expr):
                    if tv.expr.as_long() in target.values:
                        return TypedExpr(target, tv.expr)
                raise self._unsupported(f"Expected {target}, got {tv.typ}", file_path, node)

            # target.kind == "bool"
            if isinstance(tv.typ, LiteralType) and tv.typ.kind == "bool":
                if set(tv.typ.values).issubset(set(target.values)):
                    return TypedExpr(target, tv.expr)
                raise self._unsupported(
                    f"Literal values {tv.typ.values} are not a subset of {target.values}",
                    file_path,
                    node,
                )
            if isinstance(tv.typ, BoolType):
                if z3.is_true(tv.expr) and True in target.values:
                    return TypedExpr(target, tv.expr)
                if z3.is_false(tv.expr) and False in target.values:
                    return TypedExpr(target, tv.expr)
            raise self._unsupported(f"Expected {target}, got {tv.typ}", file_path, node)

        if isinstance(target, (EnumType, IntEnumType, RecordType)):
            if type(tv.typ) is type(target) and tv.typ.qualname == target.qualname:
                return tv
            raise self._unsupported(f"Expected {target.name}, got {tv.typ}", file_path, node)

        raise self._unsupported(f"Unsupported target type {target}", file_path, node)

    def _merge_types(
        self,
        t1: TadasuType,
        t2: TadasuType,
        file_path: Path,
        node: ast.AST,
    ) -> TadasuType:
        if t1 == t2:
            return t1
        if isinstance(t1, LiteralType) and isinstance(t2, LiteralType) and t1.kind == t2.kind:
            return LiteralType(
                kind=t1.kind,
                values=tuple(dict.fromkeys((*t1.values, *t2.values))),
            )
        if _is_int_like(t1) and _is_int_like(t2):
            return IntType()
        if _is_bool_like(t1) and _is_bool_like(t2):
            return BoolType()
        if isinstance(t1, (EnumType, IntEnumType, RecordType)) and type(t1) is type(t2):
            if t1.qualname == t2.qualname:
                return t1
        raise self._unsupported(
            f"Incompatible types across branches: {t1} vs {t2}",
            file_path,
            node,
        )

    def _lower_stmts(
        self,
        stmts: Sequence[ast.stmt],
        scope: _LexicalScope,
        state: _BlockState,
    ) -> None:
        for stmt in stmts:
            if state.terminated:
                break
            self._lower_stmt(stmt, scope, state)

    def _lower_stmt(
        self,
        stmt: ast.stmt,
        scope: _LexicalScope,
        state: _BlockState,
    ) -> None:
        if isinstance(stmt, ast.Pass):
            return

        if isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                return
            if isinstance(stmt.value, ast.Call) and self._is_require_call(stmt.value, scope, state):
                self._handle_require(stmt.value, scope, state)
                return
            self._lower_expr(stmt.value, scope, state, state.active_guard)
            return

        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                raise self._unsupported(
                    "Only simple variable assignments 'x = expr' are supported",
                    scope.file_path,
                    stmt,
                )
            var_name = stmt.targets[0].id
            val = self._lower_expr(stmt.value, scope, state, state.active_guard)
            self._bind_var(var_name, val, state, scope.file_path, stmt)
            return

        if isinstance(stmt, ast.AnnAssign):
            if not isinstance(stmt.target, ast.Name):
                raise self._unsupported(
                    "Only simple variable annotated assignments 'x: T = expr' are supported",
                    scope.file_path,
                    stmt,
                )
            var_name = stmt.target.id
            ann_type = self.registry.resolve_annotation(scope.file_path, stmt.annotation, self.resolver)
            state.declared_types[var_name] = ann_type
            if stmt.value is not None:
                val = self._lower_expr(stmt.value, scope, state, state.active_guard)
                coerced = self._coerce_to_type(val, ann_type, scope.file_path, stmt.value)
                state.env[var_name] = coerced
                state.partially_defined.pop(var_name, None)
            return

        if isinstance(stmt, ast.AugAssign):
            if not isinstance(stmt.target, ast.Name):
                raise self._unsupported(
                    "Augmented assignment is only supported on simple variables",
                    scope.file_path,
                    stmt,
                )
            var_name = stmt.target.id
            lhs = self._lookup_var(var_name, scope, state, stmt.target)
            rhs = self._lower_expr(stmt.value, scope, state, state.active_guard)
            result = self._apply_binop(
                stmt.op,
                stmt.target,
                lhs,
                stmt.value,
                rhs,
                scope.file_path,
                stmt,
                state.active_guard,
            )
            self._bind_var(var_name, result, state, scope.file_path, stmt)
            return

        if isinstance(stmt, ast.Assert):
            cond_bool = self._lower_condition(stmt.test, scope, state, state.active_guard)
            msg: str | None = None
            if stmt.msg is not None:
                if not (isinstance(stmt.msg, ast.Constant) and isinstance(stmt.msg.value, str)):
                    raise self._unsupported(
                        "Assertion message must be a string literal",
                        scope.file_path,
                        stmt.msg,
                    )
                msg = stmt.msg.value
            self._obligations.append(
                ProofObligation(
                    kind=FailureKind.ASSERTION_FAILED,
                    span=self._span(scope.file_path, stmt),
                    expression=ast.unparse(stmt.test),
                    message=msg,
                    active_requires=tuple(self._active_requires),
                    path_guard=state.active_guard,
                    condition=cond_bool,
                )
            )
            state.active_guard = _and_guard(state.active_guard, cond_bool)
            state.narrowed = True
            if z3.is_false(state.active_guard):
                state.terminated = True
            return

        if isinstance(stmt, ast.Raise):
            if scope.in_constant:
                raise self._unsupported(
                    "'raise' is not allowed in constant expressions",
                    scope.file_path,
                    stmt,
                )
            if stmt.exc is None:
                raise self._unsupported(
                    "Bare 'raise' without an exception is not supported",
                    scope.file_path,
                    stmt,
                )
            self._obligations.append(
                ProofObligation(
                    kind=FailureKind.UNHANDLED_EXCEPTION,
                    span=self._span(scope.file_path, stmt),
                    expression=ast.unparse(stmt),
                    message=_extract_raise_message(stmt),
                    active_requires=tuple(self._active_requires),
                    path_guard=state.active_guard,
                    condition=z3.BoolVal(False),
                )
            )
            state.active_guard = z3.BoolVal(False)
            state.terminated = True
            state.narrowed = True
            return

        if isinstance(stmt, ast.Return):
            if scope.in_constant:
                raise self._unsupported(
                    "'return' is not allowed in constant expressions",
                    scope.file_path,
                    stmt,
                )
            if not scope.in_helper:
                if stmt.value is None or (
                    isinstance(stmt.value, ast.Constant) and stmt.value.value is None
                ):
                    state.active_guard = z3.BoolVal(False)
                    state.terminated = True
                    state.narrowed = True
                    return
                raise self._unsupported(
                    "Law functions cannot return a non-None value",
                    scope.file_path,
                    stmt,
                )

            assert scope.expected_return_type is not None
            if stmt.value is None:
                raise self._unsupported(
                    "Helper function must return a value",
                    scope.file_path,
                    stmt,
                )
            ret_val = self._lower_expr(stmt.value, scope, state, state.active_guard)
            coerced = self._coerce_to_type(
                ret_val,
                scope.expected_return_type,
                scope.file_path,
                stmt.value,
            )
            scope.returned.append((state.active_guard, coerced))
            state.active_guard = z3.BoolVal(False)
            state.terminated = True
            state.narrowed = True
            return

        if isinstance(stmt, ast.If):
            self._lower_if(stmt, scope, state)
            return

        raise self._unsupported(
            f"Unsupported statement '{type(stmt).__name__}'",
            scope.file_path,
            stmt,
        )

    def _bind_var(
        self,
        var_name: str,
        val: TypedExpr,
        state: _BlockState,
        file_path: Path,
        node: ast.AST,
    ) -> None:
        declared = state.declared_types.get(var_name)
        if declared is not None:
            val = self._coerce_to_type(val, declared, file_path, node)
        state.env[var_name] = val
        state.partially_defined.pop(var_name, None)

    def _lower_if(
        self,
        stmt: ast.If,
        scope: _LexicalScope,
        state: _BlockState,
    ) -> None:
        guard_before = state.active_guard
        cond_bool = self._lower_condition(stmt.test, scope, state, guard_before)

        then_state = _BlockState(
            env=dict(state.env),
            declared_types=dict(state.declared_types),
            partially_defined=dict(state.partially_defined),
            active_guard=_and_guard(guard_before, cond_bool),
            terminated=False,
            narrowed=False,
        )
        self._lower_stmts(stmt.body, scope, then_state)

        else_state = _BlockState(
            env=dict(state.env),
            declared_types=dict(state.declared_types),
            partially_defined=dict(state.partially_defined),
            active_guard=_and_guard(guard_before, z3.Not(cond_bool)),
            terminated=False,
            narrowed=False,
        )
        self._lower_stmts(stmt.orelse, scope, else_state)

        if then_state.terminated and else_state.terminated:
            state.active_guard = z3.BoolVal(False)
            state.terminated = True
            state.narrowed = True
            return

        if then_state.terminated:
            state.env = else_state.env
            state.declared_types = else_state.declared_types
            state.partially_defined = else_state.partially_defined
            state.active_guard = else_state.active_guard
            state.narrowed = True
            return

        if else_state.terminated:
            state.env = then_state.env
            state.declared_types = then_state.declared_types
            state.partially_defined = then_state.partially_defined
            state.active_guard = then_state.active_guard
            state.narrowed = True
            return

        # Both branches continue: merge SSA variable bindings
        merged_env: dict[str, TypedExpr] = {}
        merged_partial: dict[str, Diagnostic] = {}
        all_names = set(then_state.env) | set(else_state.env)
        for name in all_names:
            in_then = name in then_state.env
            in_else = name in else_state.env
            if in_then and in_else:
                v_then = then_state.env[name]
                v_else = else_state.env[name]
                if v_then is v_else:
                    merged_env[name] = v_then
                else:
                    merged_t = self._merge_types(v_then.typ, v_else.typ, scope.file_path, stmt)
                    c_then = self._coerce_to_type(v_then, merged_t, scope.file_path, stmt)
                    c_else = self._coerce_to_type(v_else, merged_t, scope.file_path, stmt)
                    merged_env[name] = TypedExpr(
                        merged_t,
                        z3.If(cond_bool, c_then.expr, c_else.expr),
                    )
            else:
                merged_partial[name] = Diagnostic(
                    f"Variable '{name}' is only assigned on one branch",
                    self._span(scope.file_path, stmt),
                )

        for name in set(then_state.partially_defined) | set(else_state.partially_defined):
            if name not in merged_env and name not in merged_partial:
                diag = then_state.partially_defined.get(name) or else_state.partially_defined[name]
                merged_partial[name] = diag

        merged_declared: dict[str, TadasuType] = {}
        for name in set(then_state.declared_types) & set(else_state.declared_types):
            t1 = then_state.declared_types[name]
            t2 = else_state.declared_types[name]
            if t1 == t2:
                merged_declared[name] = t1

        state.env = merged_env
        state.declared_types = merged_declared
        state.partially_defined = merged_partial
        if then_state.narrowed or else_state.narrowed:
            state.active_guard = _or_guard(then_state.active_guard, else_state.active_guard)
            state.narrowed = True
        else:
            state.active_guard = guard_before

    def _is_require_call(
        self,
        call: ast.Call,
        scope: _LexicalScope,
        state: _BlockState,
    ) -> bool:
        sym = self._resolve_callable_symbol(call.func, scope, state)
        return _is_stdlib_symbol(sym, "tadasu", "require")

    def _handle_require(
        self,
        call: ast.Call,
        scope: _LexicalScope,
        state: _BlockState,
    ) -> None:
        if scope.in_helper or scope.in_constant:
            raise self._unsupported(
                "'require()' is only allowed inside law functions",
                scope.file_path,
                call,
            )
        if len(call.args) != 1 or call.keywords or isinstance(call.args[0], ast.Starred):
            raise self._unsupported(
                "'require()' expects exactly one positional condition argument",
                scope.file_path,
                call,
            )
        cond_bool = self._lower_condition(call.args[0], scope, state, state.active_guard)
        req_pred = (
            cond_bool
            if z3.is_true(state.active_guard)
            else cast(z3.BoolRef, z3.Implies(state.active_guard, cond_bool))
        )
        self._active_requires.append(req_pred)
        self._preconditions.append(req_pred)

    def _lookup_var(
        self,
        name: str,
        scope: _LexicalScope,
        state: _BlockState,
        node: ast.AST,
    ) -> TypedExpr:
        if name in state.partially_defined:
            raise UnsupportedFeatureError(
                Diagnostic(
                    f"Variable '{name}' may be uninitialized on another branch",
                    self._span(scope.file_path, node),
                )
            )
        if name in state.env:
            return state.env[name]
        if name in state.declared_types:
            raise self._unsupported(
                f"Variable '{name}' referenced before assignment",
                scope.file_path,
                node,
            )
        sym = self.resolver.resolve_name(scope.file_path, name, scope.local_shadowed)
        if sym is not None:
            if sym.kind == SymbolKind.CONSTANT:
                return self._lower_constant(sym)
            raise self._unsupported(
                f"Symbol '{name}' cannot be used as a value",
                scope.file_path,
                node,
            )
        raise self._unsupported(
            f"Unsupported or undefined name '{name}'",
            scope.file_path,
            node,
        )

    def _resolve_callable_symbol(
        self,
        func: ast.expr,
        scope: _LexicalScope,
        state: _BlockState,
    ) -> ResolvedSymbol | None:
        if isinstance(func, ast.Name):
            if func.id in state.env or func.id in state.partially_defined or func.id in scope.local_shadowed:
                return None
            return self.resolver.resolve_name(scope.file_path, func.id, scope.local_shadowed)
        if isinstance(func, ast.Attribute):
            root = _root_name_of_attr(func.value)
            if root is not None and (
                root in state.env or root in state.partially_defined or root in scope.local_shadowed
            ):
                return None
            return self.resolver.resolve_attribute(
                scope.file_path, func.value, func.attr, scope.local_shadowed
            )
        return None

    def _is_enum_member_ast(
        self,
        expr: ast.expr,
        scope: _LexicalScope,
        state: _BlockState,
    ) -> bool:
        if not isinstance(expr, ast.Attribute):
            return False
        cls_sym = self._resolve_callable_symbol(expr.value, scope, state)
        if cls_sym is None or cls_sym.kind != SymbolKind.CLASS:
            return False
        cls_type = self._resolve_class_type_tracked(cls_sym)
        if not isinstance(cls_type, (EnumType, IntEnumType)):
            return False
        return any(member_name == expr.attr for member_name, _ in cls_type.members)

    def _lower_condition(
        self,
        expr: ast.expr,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> z3.BoolRef:
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
            return cast(z3.BoolRef, z3.Not(self._lower_condition(expr.operand, scope, state, guard)))

        if isinstance(expr, ast.BoolOp):
            is_and = isinstance(expr.op, ast.And)
            cur_guard = guard
            parts: list[z3.BoolRef] = []
            for value_node in expr.values:
                part = self._lower_condition(value_node, scope, state, cur_guard)
                parts.append(part)
                cur_guard = _and_guard(cur_guard, part if is_and else cast(z3.BoolRef, z3.Not(part)))
            return cast(z3.BoolRef, z3.And(*parts) if is_and else z3.Or(*parts))

        if isinstance(expr, ast.IfExp):
            cond_b = self._lower_condition(expr.test, scope, state, guard)
            then_b = self._lower_condition(expr.body, scope, state, _and_guard(guard, cond_b))
            else_b = self._lower_condition(
                expr.orelse, scope, state, _and_guard(guard, cast(z3.BoolRef, z3.Not(cond_b)))
            )
            return cast(z3.BoolRef, z3.If(cond_b, then_b, else_b))

        tv = self._lower_expr(expr, scope, state, guard)
        return self._to_bool(tv, scope.file_path, expr)

    def _lower_expr(
        self,
        expr: ast.expr,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        if isinstance(expr, ast.Name):
            return self._lookup_var(expr.id, scope, state, expr)

        if isinstance(expr, ast.Constant):
            val = expr.value
            if isinstance(val, bool):
                return TypedExpr(LiteralType("bool", (val,)), z3.BoolVal(val))
            if isinstance(val, int):
                return TypedExpr(LiteralType("int", (val,)), z3.IntVal(val))
            if isinstance(val, str):
                lit_t = LiteralType("str", (val,))
                return TypedExpr(lit_t, self.registry.str_literal_expr(lit_t, val))
            raise self._unsupported(
                f"Unsupported literal constant '{val!r}'",
                scope.file_path,
                expr,
            )

        if isinstance(expr, ast.UnaryOp):
            if isinstance(expr.op, ast.Not):
                return TypedExpr(
                    BoolType(),
                    z3.Not(self._lower_condition(expr.operand, scope, state, guard)),
                )
            if isinstance(expr.op, (ast.UAdd, ast.USub)):
                if (
                    isinstance(expr.operand, ast.Constant)
                    and not isinstance(expr.operand.value, bool)
                    and isinstance(expr.operand.value, int)
                ):
                    raw = expr.operand.value
                    signed = -raw if isinstance(expr.op, ast.USub) else raw
                    return TypedExpr(LiteralType("int", (signed,)), z3.IntVal(signed))
                inner = self._lower_expr(expr.operand, scope, state, guard)
                int_expr = self._to_int(inner, scope.file_path, expr.operand)
                return TypedExpr(
                    IntType(),
                    -int_expr if isinstance(expr.op, ast.USub) else int_expr,
                )
            raise self._unsupported(
                f"Unsupported unary operator '{type(expr.op).__name__}'",
                scope.file_path,
                expr,
            )

        if isinstance(expr, ast.BinOp):
            lhs = self._lower_expr(expr.left, scope, state, guard)
            rhs = self._lower_expr(expr.right, scope, state, guard)
            return self._apply_binop(
                expr.op,
                expr.left,
                lhs,
                expr.right,
                rhs,
                scope.file_path,
                expr,
                guard,
            )

        if isinstance(expr, ast.BoolOp):
            return self._lower_boolop(expr, scope, state, guard)

        if isinstance(expr, ast.Compare):
            return self._lower_compare(expr, scope, state, guard)

        if isinstance(expr, ast.IfExp):
            cond_bool = self._lower_condition(expr.test, scope, state, guard)
            then_val = self._lower_expr(expr.body, scope, state, _and_guard(guard, cond_bool))
            else_val = self._lower_expr(
                expr.orelse,
                scope,
                state,
                _and_guard(guard, cast(z3.BoolRef, z3.Not(cond_bool))),
            )
            merged_t = self._merge_types(then_val.typ, else_val.typ, scope.file_path, expr)
            c_then = self._coerce_to_type(then_val, merged_t, scope.file_path, expr.body)
            c_else = self._coerce_to_type(else_val, merged_t, scope.file_path, expr.orelse)
            return TypedExpr(merged_t, z3.If(cond_bool, c_then.expr, c_else.expr))

        if isinstance(expr, ast.Attribute):
            return self._lower_attribute(expr, scope, state, guard)

        if isinstance(expr, ast.Call):
            return self._lower_call(expr, scope, state, guard)

        raise self._unsupported(
            f"Unsupported expression '{type(expr).__name__}'",
            scope.file_path,
            expr,
        )

    def _apply_binop(
        self,
        op: ast.operator,
        left_node: ast.expr,
        lhs: TypedExpr,
        right_node: ast.expr,
        rhs: TypedExpr,
        file_path: Path,
        node: ast.AST,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        if isinstance(op, (ast.Add, ast.Sub, ast.Mult)):
            a = self._to_int(lhs, file_path, left_node)
            b = self._to_int(rhs, file_path, right_node)
            if isinstance(op, ast.Add):
                return TypedExpr(IntType(), a + b)
            if isinstance(op, ast.Sub):
                return TypedExpr(IntType(), a - b)
            return TypedExpr(IntType(), a * b)

        if isinstance(op, (ast.FloorDiv, ast.Mod)):
            a = self._to_int(lhs, file_path, left_node)
            b = self._to_int(rhs, file_path, right_node)
            self._obligations.append(
                ProofObligation(
                    kind=FailureKind.ZERO_DIVISION,
                    span=self._span(file_path, node),
                    expression=ast.unparse(node),
                    message=None,
                    active_requires=tuple(self._active_requires),
                    path_guard=guard,
                    condition=cast(z3.BoolRef, b != 0),
                )
            )
            q = z3.Int(self._fresh_name("div_q"))
            r = z3.Int(self._fresh_name("div_r"))
            self._auxiliary_constraints.append(
                cast(
                    z3.BoolRef,
                    z3.Implies(
                        z3.And(guard, b != 0),
                        z3.And(
                            a == b * q + r,
                            z3.Implies(b > 0, z3.And(r >= 0, r < b)),
                            z3.Implies(b < 0, z3.And(r > b, r <= 0)),
                        ),
                    ),
                )
            )
            return TypedExpr(IntType(), q if isinstance(op, ast.FloorDiv) else r)

        if isinstance(op, ast.Pow):
            base = self._to_int(lhs, file_path, left_node)
            if not (
                isinstance(right_node, ast.Constant)
                and not isinstance(right_node.value, bool)
                and isinstance(right_node.value, int)
                and 0 <= right_node.value <= 8
            ):
                raise self._unsupported(
                    "Exponentiation '**' only supports integer literal exponents in 0..8",
                    file_path,
                    right_node,
                )
            exp = right_node.value
            if exp == 0:
                return TypedExpr(IntType(), z3.IntVal(1))
            res: z3.ExprRef | None = None
            power = base
            while exp > 0:
                if exp & 1:
                    res = power if res is None else res * power
                exp >>= 1
                if exp > 0:
                    power = power * power
            assert res is not None
            return TypedExpr(IntType(), res)

        raise self._unsupported(
            f"Unsupported binary operator '{type(op).__name__}'",
            file_path,
            node,
        )

    def _lower_boolop(
        self,
        expr: ast.BoolOp,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        is_and = isinstance(expr.op, ast.And)
        cur_guard = guard
        values: list[TypedExpr] = []
        bools: list[z3.BoolRef] = []
        for value_node in expr.values:
            tv = self._lower_expr(value_node, scope, state, cur_guard)
            b = self._to_bool(tv, scope.file_path, value_node)
            values.append(tv)
            bools.append(b)
            cur_guard = _and_guard(cur_guard, b if is_and else cast(z3.BoolRef, z3.Not(b)))

        if all(_is_bool_like(v.typ) for v in values):
            return TypedExpr(
                BoolType(),
                cast(z3.ExprRef, z3.And(*bools) if is_and else z3.Or(*bools)),
            )

        merged_t = values[0].typ
        for idx in range(1, len(values)):
            merged_t = self._merge_types(merged_t, values[idx].typ, scope.file_path, expr)

        coerced = [
            self._coerce_to_type(v, merged_t, scope.file_path, node)
            for v, node in zip(values, expr.values, strict=True)
        ]
        acc = coerced[-1].expr
        for idx in range(len(coerced) - 2, -1, -1):
            cond_b = bools[idx]
            cur_expr = coerced[idx].expr
            acc = z3.If(cond_b, acc, cur_expr) if is_and else z3.If(cond_b, cur_expr, acc)
        return TypedExpr(merged_t, acc)

    def _lower_compare(
        self,
        expr: ast.Compare,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        cur_guard = guard
        prev_node = expr.left
        prev_val = self._lower_expr(expr.left, scope, state, cur_guard)
        conjuncts: list[z3.BoolRef] = []

        for op, comp_node in zip(expr.ops, expr.comparators, strict=True):
            next_val = self._lower_expr(comp_node, scope, state, cur_guard)
            cmp_bool = self._lower_single_compare(
                op,
                prev_node,
                prev_val,
                comp_node,
                next_val,
                scope,
                state,
                expr,
            )
            conjuncts.append(cmp_bool)
            cur_guard = _and_guard(cur_guard, cmp_bool)
            prev_node = comp_node
            prev_val = next_val

        result = conjuncts[0] if len(conjuncts) == 1 else cast(z3.BoolRef, z3.And(*conjuncts))
        return TypedExpr(BoolType(), result)

    def _lower_single_compare(
        self,
        op: ast.cmpop,
        left_node: ast.expr,
        lhs: TypedExpr,
        right_node: ast.expr,
        rhs: TypedExpr,
        scope: _LexicalScope,
        state: _BlockState,
        full_node: ast.Compare,
    ) -> z3.BoolRef:
        file_path = scope.file_path

        if isinstance(op, (ast.Is, ast.IsNot)):
            left_bool_lit = _is_bool_literal_node(left_node)
            right_bool_lit = _is_bool_literal_node(right_node)
            left_enum_lit = self._is_enum_member_ast(left_node, scope, state)
            right_enum_lit = self._is_enum_member_ast(right_node, scope, state)

            if not (left_bool_lit or right_bool_lit or left_enum_lit or right_enum_lit):
                raise self._unsupported(
                    "'is'/'is not' is only supported when comparing against bool literals or Enum members",
                    file_path,
                    full_node,
                )

            if left_bool_lit or right_bool_lit:
                eq = (
                    cast(z3.BoolRef, lhs.expr == rhs.expr)
                    if (_is_bool_like(lhs.typ) and _is_bool_like(rhs.typ))
                    else z3.BoolVal(False)
                )
            else:
                if (
                    isinstance(lhs.typ, EnumType)
                    and isinstance(rhs.typ, EnumType)
                    and lhs.typ.qualname == rhs.typ.qualname
                ) or (
                    isinstance(lhs.typ, IntEnumType)
                    and isinstance(rhs.typ, IntEnumType)
                    and lhs.typ.qualname == rhs.typ.qualname
                ):
                    eq = cast(z3.BoolRef, lhs.expr == rhs.expr)
                else:
                    eq = z3.BoolVal(False)
            return eq if isinstance(op, ast.Is) else cast(z3.BoolRef, z3.Not(eq))

        if isinstance(op, (ast.Eq, ast.NotEq)):
            if _is_bool_like(lhs.typ) and _is_bool_like(rhs.typ):
                eq = cast(z3.BoolRef, lhs.expr == rhs.expr)
            elif _is_numeric_or_bool(lhs.typ) and _is_numeric_or_bool(rhs.typ):
                eq = cast(
                    z3.BoolRef,
                    self._to_int(lhs, file_path, left_node)
                    == self._to_int(rhs, file_path, right_node),
                )
            elif (
                isinstance(lhs.typ, LiteralType)
                and lhs.typ.kind == "str"
                and isinstance(rhs.typ, LiteralType)
                and rhs.typ.kind == "str"
            ):
                l_vals = tuple(str(v) for v in lhs.typ.values)
                r_vals = tuple(str(v) for v in rhs.typ.values)
                if set(l_vals) == set(r_vals):
                    eq = cast(z3.BoolRef, lhs.expr == rhs.expr)
                else:
                    shared = [v for v in l_vals if v in r_vals]
                    if not shared:
                        eq = z3.BoolVal(False)
                    else:
                        eq = cast(
                            z3.BoolRef,
                            z3.Or(
                                *[
                                    z3.And(
                                        lhs.expr == self.registry.str_literal_expr(lhs.typ, v),
                                        rhs.expr == self.registry.str_literal_expr(rhs.typ, v),
                                    )
                                    for v in shared
                                ]
                            ),
                        )
            elif (
                isinstance(lhs.typ, EnumType)
                and isinstance(rhs.typ, EnumType)
                and lhs.typ.qualname == rhs.typ.qualname
            ):
                eq = cast(z3.BoolRef, lhs.expr == rhs.expr)
            elif (
                isinstance(lhs.typ, RecordType)
                and isinstance(rhs.typ, RecordType)
                and lhs.typ.qualname == rhs.typ.qualname
            ):
                eq = cast(z3.BoolRef, lhs.expr == rhs.expr)
            elif isinstance(lhs.typ, RecordType) and isinstance(rhs.typ, RecordType):
                raise self._unsupported(
                    f"Cannot compare distinct record types '{lhs.typ.name}' and '{rhs.typ.name}'",
                    file_path,
                    full_node,
                )
            else:
                eq = z3.BoolVal(False)
            return eq if isinstance(op, ast.Eq) else cast(z3.BoolRef, z3.Not(eq))

        if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            a = self._to_int(lhs, file_path, left_node)
            b = self._to_int(rhs, file_path, right_node)
            if isinstance(op, ast.Lt):
                return cast(z3.BoolRef, a < b)
            if isinstance(op, ast.LtE):
                return cast(z3.BoolRef, a <= b)
            if isinstance(op, ast.Gt):
                return cast(z3.BoolRef, a > b)
            return cast(z3.BoolRef, a >= b)

        raise self._unsupported(
            f"Unsupported comparison operator '{type(op).__name__}'",
            file_path,
            full_node,
        )

    def _lower_attribute(
        self,
        expr: ast.Attribute,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        # 1. Module-qualified symbol (e.g. mr.MAX_BPS)
        sym = self._resolve_callable_symbol(expr, scope, state)
        if sym is not None:
            if sym.kind == SymbolKind.CONSTANT:
                return self._lower_constant(sym)
            raise self._unsupported(
                f"Symbol '{ast.unparse(expr)}' cannot be used as a value",
                scope.file_path,
                expr,
            )

        # 2. Enum / IntEnum member access (e.g. Tier.FREE or mod.Tier.FREE)
        cls_sym = self._resolve_callable_symbol(expr.value, scope, state)
        if cls_sym is not None and cls_sym.kind == SymbolKind.CLASS:
            cls_type = self._resolve_class_type_tracked(cls_sym)
            if isinstance(cls_type, (EnumType, IntEnumType)):
                if any(name == expr.attr for name, _ in cls_type.members):
                    return TypedExpr(
                        cls_type,
                        self.registry.enum_member_expr(cls_type, expr.attr),
                    )
                raise self._unsupported(
                    f"Enum '{cls_type.name}' has no member '{expr.attr}'",
                    scope.file_path,
                    expr,
                )
            raise self._unsupported(
                f"Unsupported class attribute '{cls_type.name}.{expr.attr}'",
                scope.file_path,
                expr,
            )

        # 3. Record field projection
        obj_val = self._lower_expr(expr.value, scope, state, guard)
        if isinstance(obj_val.typ, RecordType):
            for field_def in obj_val.typ.fields:
                if field_def.name == expr.attr:
                    return TypedExpr(
                        field_def.typ,
                        self.registry.project_record_field(obj_val.typ, obj_val.expr, expr.attr),
                    )
            raise self._unsupported(
                f"Record '{obj_val.typ.name}' has no field '{expr.attr}'",
                scope.file_path,
                expr,
            )

        raise self._unsupported(
            f"Unsupported attribute access '.{expr.attr}' on {obj_val.typ}",
            scope.file_path,
            expr,
        )

    def _lower_call(
        self,
        call: ast.Call,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            raise self._unsupported("Starred arguments '*args' are not supported", scope.file_path, call)
        if any(kw.arg is None for kw in call.keywords):
            raise self._unsupported("Unpacked keyword arguments '**kwargs' are not supported", scope.file_path, call)

        sym = self._resolve_callable_symbol(call.func, scope, state)
        if _is_stdlib_symbol(sym, "tadasu", "require"):
            raise self._unsupported(
                "'require()' cannot be used as an expression value",
                scope.file_path,
                call,
            )

        if sym is None:
            if (
                isinstance(call.func, ast.Name)
                and call.func.id not in state.env
                and call.func.id not in state.partially_defined
                and call.func.id not in scope.local_shadowed
            ):
                return self._lower_builtin_call(call.func.id, call, scope, state, guard)
            raise self._unsupported(
                f"Unsupported call target '{ast.unparse(call.func)}'",
                scope.file_path,
                call,
            )

        if sym.kind == SymbolKind.FUNCTION:
            return self._inline_function_call(sym, call, scope, state, guard)

        if sym.kind == SymbolKind.CLASS:
            cls_type = self._resolve_class_type_tracked(sym)
            if not isinstance(cls_type, RecordType):
                raise self._unsupported(
                    f"Calling Enum class '{cls_type.name}' is not supported",
                    scope.file_path,
                    call,
                )
            return self._construct_record_call(sym, cls_type, call, scope, state, guard)

        raise self._unsupported(
            f"Cannot call symbol '{ast.unparse(call.func)}'",
            scope.file_path,
            call,
        )

    def _lower_builtin_call(
        self,
        name: str,
        call: ast.Call,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        if name not in {"abs", "min", "max", "bool", "int"}:
            raise self._unsupported(
                f"Unsupported builtin or unknown function '{name}'",
                scope.file_path,
                call,
            )
        if call.keywords:
            raise self._unsupported(
                f"Keyword arguments to '{name}()' are not supported",
                scope.file_path,
                call,
            )

        if name == "abs":
            if len(call.args) != 1:
                raise self._unsupported("'abs()' takes exactly 1 argument", scope.file_path, call)
            val = self._lower_expr(call.args[0], scope, state, guard)
            x = self._to_int(val, scope.file_path, call.args[0])
            return TypedExpr(IntType(), z3.If(x >= 0, x, -x))

        if name in {"min", "max"}:
            if len(call.args) < 2:
                raise self._unsupported(
                    f"'{name}()' requires at least 2 positional arguments",
                    scope.file_path,
                    call,
                )
            vals = [self._lower_expr(a, scope, state, guard) for a in call.args]
            ints = [self._to_int(v, scope.file_path, a) for v, a in zip(vals, call.args, strict=True)]
            acc = ints[0]
            is_min = name == "min"
            for nxt in ints[1:]:
                acc = z3.If(nxt < acc, nxt, acc) if is_min else z3.If(nxt > acc, nxt, acc)
            return TypedExpr(IntType(), acc)

        if name == "bool":
            if len(call.args) != 1:
                raise self._unsupported("'bool()' takes exactly 1 argument", scope.file_path, call)
            val = self._lower_expr(call.args[0], scope, state, guard)
            return TypedExpr(BoolType(), self._to_bool(val, scope.file_path, call.args[0]))

        # name == "int"
        if len(call.args) != 1:
            raise self._unsupported("'int()' takes exactly 1 argument", scope.file_path, call)
        val = self._lower_expr(call.args[0], scope, state, guard)
        return TypedExpr(IntType(), self._to_int(val, scope.file_path, call.args[0]))

    def _construct_record_call(
        self,
        cls_sym: ResolvedSymbol,
        rec_type: RecordType,
        call: ast.Call,
        scope: _LexicalScope,
        state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        fields = rec_type.fields
        if len(call.args) > len(fields):
            raise self._unsupported(
                f"Too many positional arguments for '{rec_type.name}'",
                scope.file_path,
                call,
            )

        bound: dict[str, TypedExpr] = {}
        for idx, arg_node in enumerate(call.args):
            field_def = fields[idx]
            val = self._lower_expr(arg_node, scope, state, guard)
            bound[field_def.name] = self._coerce_to_type(
                val, field_def.typ, scope.file_path, arg_node
            )

        field_map = {f.name: f for f in fields}
        for kw in call.keywords:
            assert kw.arg is not None
            if kw.arg not in field_map:
                raise self._unsupported(
                    f"Unknown field '{kw.arg}' for '{rec_type.name}'",
                    scope.file_path,
                    kw,
                )
            if kw.arg in bound:
                raise self._unsupported(
                    f"Multiple values for field '{kw.arg}' in '{rec_type.name}'",
                    scope.file_path,
                    kw,
                )
            field_def = field_map[kw.arg]
            val = self._lower_expr(kw.value, scope, state, guard)
            bound[kw.arg] = self._coerce_to_type(
                val, field_def.typ, scope.file_path, kw.value
            )

        defining_file = self._record_files.get(rec_type.qualname, cls_sym.file_path)
        default_scope, default_state = self._default_eval_context(defining_file, guard)

        ordered_exprs: list[z3.ExprRef] = []
        for field_def in fields:
            if field_def.name in bound:
                ordered_exprs.append(bound[field_def.name].expr)
            elif field_def.default_expr is not None:
                # Evaluate default in the defining record class's lexical module scope.
                default_val = self._lower_expr(
                    field_def.default_expr, default_scope, default_state, guard
                )
                coerced = self._coerce_to_type(
                    default_val, field_def.typ, defining_file, field_def.default_expr
                )
                ordered_exprs.append(coerced.expr)
            else:
                raise self._unsupported(
                    f"Missing required field '{field_def.name}' for '{rec_type.name}'",
                    scope.file_path,
                    call,
                )

        return TypedExpr(rec_type, self.registry.construct_record(rec_type, ordered_exprs))

    def _inline_function_call(
        self,
        sym: ResolvedSymbol,
        call: ast.Call,
        caller_scope: _LexicalScope,
        caller_state: _BlockState,
        guard: z3.BoolRef,
    ) -> TypedExpr:
        if not isinstance(sym.node, ast.FunctionDef):
            raise self._unsupported(
                f"Symbol '{sym.name}' is not a function",
                sym.file_path,
                sym.node,
            )
        fn = sym.node
        fn_file = sym.file_path.resolve()
        fn_key = (fn_file, sym.name)
        if fn_key in self._call_stack:
            raise self._unsupported(
                f"Recursive call to '{sym.name}' is not supported",
                caller_scope.file_path,
                call,
            )
        if fn.decorator_list:
            raise self._unsupported(
                f"Decorators on helper function '{sym.name}' are not supported",
                fn_file,
                fn.decorator_list[0],
            )
        if fn.args.vararg is not None:
            raise self._unsupported("'*args' is not supported", fn_file, fn.args.vararg)
        if fn.args.kwarg is not None:
            raise self._unsupported("'**kwargs' is not supported", fn_file, fn.args.kwarg)
        if fn.returns is None:
            raise self._unsupported(
                f"Helper function '{sym.name}' must have a return type annotation",
                fn_file,
                fn,
            )

        ret_type = self.registry.resolve_annotation(fn_file, fn.returns, self.resolver)

        pos_params = [*fn.args.posonlyargs, *fn.args.args]
        kwonly_params = list(fn.args.kwonlyargs)
        all_params = [*pos_params, *kwonly_params]

        param_types: dict[str, TadasuType] = {}
        for p in all_params:
            if p.annotation is None:
                raise self._unsupported(
                    f"Missing type annotation for parameter '{p.arg}' in '{sym.name}'",
                    fn_file,
                    p,
                )
            param_types[p.arg] = self.registry.resolve_annotation(fn_file, p.annotation, self.resolver)

        if len(call.args) > len(pos_params):
            raise self._unsupported(
                f"Too many positional arguments in call to '{sym.name}'",
                caller_scope.file_path,
                call,
            )

        bound_env: dict[str, TypedExpr] = {}
        for p, arg_node in zip(pos_params, call.args, strict=False):
            val = self._lower_expr(arg_node, caller_scope, caller_state, guard)
            bound_env[p.arg] = self._coerce_to_type(
                val, param_types[p.arg], caller_scope.file_path, arg_node
            )

        posonly_names = {p.arg for p in fn.args.posonlyargs}
        kw_allowed = {p.arg for p in fn.args.args} | {p.arg for p in kwonly_params}
        for kw in call.keywords:
            assert kw.arg is not None
            if kw.arg in posonly_names or kw.arg not in kw_allowed:
                raise self._unsupported(
                    f"Unexpected keyword argument '{kw.arg}' in call to '{sym.name}'",
                    caller_scope.file_path,
                    kw,
                )
            if kw.arg in bound_env:
                raise self._unsupported(
                    f"Multiple values for argument '{kw.arg}' in call to '{sym.name}'",
                    caller_scope.file_path,
                    kw,
                )
            val = self._lower_expr(kw.value, caller_scope, caller_state, guard)
            bound_env[kw.arg] = self._coerce_to_type(
                val, param_types[kw.arg], caller_scope.file_path, kw.value
            )

        defaults_map: dict[str, ast.expr] = {}
        if fn.args.defaults:
            for p, d_expr in zip(pos_params[-len(fn.args.defaults) :], fn.args.defaults, strict=True):
                defaults_map[p.arg] = d_expr
        for p, kw_d in zip(kwonly_params, fn.args.kw_defaults, strict=True):
            if kw_d is not None:
                defaults_map[p.arg] = kw_d

        default_scope, default_state = self._default_eval_context(fn_file, guard)
        for p in all_params:
            if p.arg not in bound_env:
                maybe_default = defaults_map.get(p.arg)
                if maybe_default is None:
                    raise self._unsupported(
                        f"Missing required argument '{p.arg}' in call to '{sym.name}'",
                        caller_scope.file_path,
                        call,
                    )
                # Default parameter expressions evaluate in the callee's defining module scope.
                d_val = self._lower_expr(maybe_default, default_scope, default_state, guard)
                bound_env[p.arg] = self._coerce_to_type(d_val, param_types[p.arg], fn_file, maybe_default)

        callee_scope = _LexicalScope(
            file_path=fn_file,
            local_shadowed=_collect_local_bindings(fn),
            in_helper=True,
            expected_return_type=ret_type,
        )
        callee_state = _BlockState(
            env=bound_env,
            declared_types=dict(param_types),
            partially_defined={},
            active_guard=guard,
        )

        self._call_stack.append(fn_key)
        try:
            self._lower_stmts(fn.body, callee_scope, callee_state)
        finally:
            self._call_stack.pop()

        if not callee_state.terminated:
            raise self._unsupported(
                f"Helper function '{sym.name}' does not return a value on all paths",
                fn_file,
                fn,
            )

        returned = callee_scope.returned
        if not returned:
            dummy_expr, dom = self.registry.fresh_var(self._fresh_name("unreach_ret"), ret_type)
            self._domain_constraints.extend(dom)
            return TypedExpr(ret_type, dummy_expr)

        if len(returned) == 1:
            return returned[0][1]

        acc = returned[-1][1].expr
        for ret_guard, ret_val in reversed(returned[:-1]):
            acc = z3.If(ret_guard, ret_val.expr, acc)
        return TypedExpr(ret_type, acc)


def lower_law(law_slice: LawSlice, resolver: ProjectResolver) -> LoweredLaw:
    """Lower a statically sliced ``@law`` and its dependency DAG to Z3 constraints."""
    return _LoweringEngine(law_slice, resolver).lower()


__all__ = [
    "LoweredLaw",
    "ProofObligation",
    "SymbolicParam",
    "TypedExpr",
    "lower_law",
]
