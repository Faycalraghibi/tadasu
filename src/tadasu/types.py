"""Static v1 type system, Z3 sort registry, and counterexample model decoder."""

from __future__ import annotations

import ast
import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal as TypingLiteral, TypeAlias

import z3

from tadasu.models import Diagnostic, SourceSpan, UnsupportedFeatureError
from tadasu.resolver import ProjectResolver, ResolvedSymbol, SymbolKind

_REGISTRY_COUNTER = itertools.count(1)


@dataclass(frozen=True, slots=True)
class IntType:
    """Symbolic unbounded integer type backed by Z3 ``IntSort``."""


@dataclass(frozen=True, slots=True)
class BoolType:
    """Symbolic boolean type backed by Z3 ``BoolSort``."""


@dataclass(frozen=True, slots=True)
class EnumType:
    """Finite enumeration backed by a Z3 ``EnumSort``."""

    qualname: str
    module_name: str
    name: str
    members: tuple[tuple[str, str | int], ...]


@dataclass(frozen=True, slots=True)
class IntEnumType:
    """Integer-valued enumeration backed by Z3 ``IntSort`` with domain constraints."""

    qualname: str
    module_name: str
    name: str
    members: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class LiteralType:
    """Closed literal type with homogeneous ``str``, ``int``, or ``bool`` values."""

    kind: TypingLiteral["str", "int", "bool"]
    values: tuple[str | int | bool, ...]


@dataclass(frozen=True, slots=True)
class RecordField:
    """Single typed field of an immutable record type."""

    name: str
    typ: TadasuType
    default_expr: ast.expr | None = None


@dataclass(frozen=True, slots=True)
class RecordType:
    """Immutable product type (frozen dataclass or NamedTuple) backed by Z3 ``Datatype``."""

    qualname: str
    module_name: str
    name: str
    fields: tuple[RecordField, ...]


TadasuType: TypeAlias = (
    IntType | BoolType | EnumType | IntEnumType | LiteralType | RecordType
)


def _span(file_path: Path, node: ast.AST, resolver: ProjectResolver) -> SourceSpan:
    return SourceSpan(
        resolver.display_path(file_path),
        getattr(node, "lineno", 1),
        getattr(node, "col_offset", 0),
    )


def _unsupported(
    message: str,
    file_path: Path,
    node: ast.AST,
    resolver: ProjectResolver,
) -> UnsupportedFeatureError:
    return UnsupportedFeatureError(Diagnostic(message, _span(file_path, node, resolver)))


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _extract_literal_value(expr: ast.expr) -> str | int | bool | None:
    if isinstance(expr, ast.Constant):
        val = expr.value
        # Check bool before int because bool is a subclass of int in Python.
        if isinstance(val, bool):
            return val
        if isinstance(val, int):
            return val
        if isinstance(val, str):
            return val
        return None
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.USub, ast.UAdd)):
        if isinstance(expr.operand, ast.Constant):
            inner = expr.operand.value
            if not isinstance(inner, bool) and isinstance(inner, int):
                return -inner if isinstance(expr.op, ast.USub) else inner
        return None
    return None


def _resolve_expr_symbol(
    file_path: Path,
    expr: ast.expr,
    resolver: ProjectResolver,
) -> ResolvedSymbol | None:
    if isinstance(expr, ast.Name):
        return resolver.resolve_name(file_path, expr.id)
    if isinstance(expr, ast.Attribute):
        return resolver.resolve_attribute(file_path, expr.value, expr.attr)
    return None


def _is_stdlib_symbol(symbol: ResolvedSymbol | None, module_name: str, name: str) -> bool:
    return (
        symbol is not None
        and symbol.kind == SymbolKind.STDLIB_TYPE
        and symbol.module_name == module_name
        and symbol.name == name
    )


def _str_literal_cache_key(typ: LiteralType) -> tuple[str, ...]:
    return tuple(sorted(str(v) for v in typ.values))


class Z3TypeRegistry:
    """Resolves v1 Python type annotations to ``TadasuType`` and caches Z3 sorts."""

    def __init__(self) -> None:
        self._id: int = next(_REGISTRY_COUNTER)
        self._resolved_classes: dict[str, EnumType | IntEnumType | RecordType] = {}
        self._resolving_classes: list[str] = []
        self._enum_sorts: dict[str, tuple[z3.SortRef, dict[str, z3.ExprRef]]] = {}
        self._str_literal_sorts: dict[
            tuple[str, ...], tuple[z3.SortRef, dict[str, z3.ExprRef]]
        ] = {}
        self._record_sorts: dict[str, z3.DatatypeSortRef] = {}

    def resolve_annotation(
        self,
        file_path: Path,
        node: ast.expr,
        resolver: ProjectResolver,
    ) -> TadasuType:
        """Resolve a type annotation AST expression into a ``TadasuType``."""
        if isinstance(node, ast.Name):
            sym = resolver.resolve_name(file_path, node.id)
            if sym is not None:
                if sym.kind == SymbolKind.CLASS:
                    return self.resolve_class_type(sym, resolver)
                raise _unsupported(
                    f"Unsupported type annotation '{ast.unparse(node)}'",
                    file_path,
                    node,
                    resolver,
                )
            if node.id == "int":
                return IntType()
            if node.id == "bool":
                return BoolType()
            raise _unsupported(
                f"Unsupported type annotation '{node.id}'",
                file_path,
                node,
                resolver,
            )

        if isinstance(node, ast.Attribute):
            sym = resolver.resolve_attribute(file_path, node.value, node.attr)
            if sym is not None and sym.kind == SymbolKind.CLASS:
                return self.resolve_class_type(sym, resolver)
            raise _unsupported(
                f"Unsupported type annotation '{ast.unparse(node)}'",
                file_path,
                node,
                resolver,
            )

        if isinstance(node, ast.Subscript):
            base_sym = _resolve_expr_symbol(file_path, node.value, resolver)
            if not _is_stdlib_symbol(base_sym, "typing", "Literal"):
                raise _unsupported(
                    f"Unsupported type annotation '{ast.unparse(node)}'",
                    file_path,
                    node,
                    resolver,
                )
            return self._parse_literal_subscript(file_path, node, resolver)

        raise _unsupported(
            f"Unsupported type annotation '{ast.unparse(node)}'",
            file_path,
            node,
            resolver,
        )

    def _parse_literal_subscript(
        self,
        file_path: Path,
        node: ast.Subscript,
        resolver: ProjectResolver,
    ) -> LiteralType:
        elts = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
        if not elts:
            raise _unsupported(
                "Empty Literal[...] type is not supported",
                file_path,
                node,
                resolver,
            )

        values: list[str | int | bool] = []
        kind: TypingLiteral["str", "int", "bool"] | None = None
        for elt in elts:
            val = _extract_literal_value(elt)
            if val is None:
                raise _unsupported(
                    f"Unsupported Literal value '{ast.unparse(elt)}'",
                    file_path,
                    elt,
                    resolver,
                )
            if isinstance(val, bool):
                elem_kind: TypingLiteral["str", "int", "bool"] = "bool"
            elif isinstance(val, int):
                elem_kind = "int"
            else:
                elem_kind = "str"

            if kind is None:
                kind = elem_kind
            elif elem_kind != kind:
                raise _unsupported(
                    "Mixed-type Literal[...] is not supported",
                    file_path,
                    node,
                    resolver,
                )
            values.append(val)

        assert kind is not None
        deduped = tuple(dict.fromkeys(values))
        return LiteralType(kind=kind, values=deduped)

    def resolve_class_type(
        self,
        symbol: ResolvedSymbol,
        resolver: ProjectResolver,
    ) -> EnumType | IntEnumType | RecordType:
        """Resolve a class ``ResolvedSymbol`` into ``EnumType``, ``IntEnumType``, or ``RecordType``."""
        if symbol.kind != SymbolKind.CLASS or not isinstance(symbol.node, ast.ClassDef):
            raise _unsupported(
                f"Symbol '{symbol.name}' is not a class definition",
                symbol.file_path,
                symbol.node,
                resolver,
            )

        qualname = f"{symbol.module_name}.{symbol.name}"
        cached = self._resolved_classes.get(qualname)
        if cached is not None:
            return cached

        if qualname in self._resolving_classes:
            raise _unsupported(
                f"Recursive record type '{qualname}' is not supported",
                symbol.file_path,
                symbol.node,
                resolver,
            )

        self._resolving_classes.append(qualname)
        try:
            resolved = self._resolve_class_def(symbol, qualname, resolver)
        finally:
            self._resolving_classes.pop()

        self._resolved_classes[qualname] = resolved
        return resolved

    def _resolve_class_def(
        self,
        symbol: ResolvedSymbol,
        qualname: str,
        resolver: ProjectResolver,
    ) -> EnumType | IntEnumType | RecordType:
        cls = symbol.node
        assert isinstance(cls, ast.ClassDef)
        file_path = symbol.file_path

        if len(cls.bases) == 1 and not cls.decorator_list and not cls.keywords:
            base_sym = _resolve_expr_symbol(file_path, cls.bases[0], resolver)
            if _is_stdlib_symbol(base_sym, "enum", "Enum"):
                return self._parse_enum_class(symbol, qualname, cls, resolver, is_int_enum=False)
            if _is_stdlib_symbol(base_sym, "enum", "IntEnum"):
                return self._parse_enum_class(symbol, qualname, cls, resolver, is_int_enum=True)
            if _is_stdlib_symbol(base_sym, "typing", "NamedTuple"):
                fields = self._parse_record_fields(file_path, cls, resolver)
                return RecordType(
                    qualname=qualname,
                    module_name=symbol.module_name,
                    name=symbol.name,
                    fields=fields,
                )

        if self._validate_frozen_dataclass_header(file_path, cls, resolver):
            fields = self._parse_record_fields(file_path, cls, resolver)
            return RecordType(
                qualname=qualname,
                module_name=symbol.module_name,
                name=symbol.name,
                fields=fields,
            )

        raise _unsupported(
            f"Unsupported class '{cls.name}'; expected Enum, IntEnum, NamedTuple, or @dataclass(frozen=True)",
            file_path,
            cls,
            resolver,
        )

    def _validate_frozen_dataclass_header(
        self,
        file_path: Path,
        cls: ast.ClassDef,
        resolver: ProjectResolver,
    ) -> bool:
        if not cls.decorator_list:
            return False

        dataclass_dec: ast.expr | None = None
        for dec in cls.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            sym = _resolve_expr_symbol(file_path, target, resolver)
            if _is_stdlib_symbol(sym, "dataclasses", "dataclass"):
                dataclass_dec = dec
                break

        if dataclass_dec is None:
            return False

        if len(cls.decorator_list) != 1:
            raise _unsupported(
                f"Extra decorators on @dataclass '{cls.name}' are not supported",
                file_path,
                cls,
                resolver,
            )
        if cls.bases or cls.keywords:
            raise _unsupported(
                f"Inheritance on @dataclass '{cls.name}' is not supported",
                file_path,
                cls,
                resolver,
            )
        if not isinstance(dataclass_dec, ast.Call):
            raise _unsupported(
                f"@dataclass '{cls.name}' must specify frozen=True",
                file_path,
                dataclass_dec,
                resolver,
            )
        if dataclass_dec.args:
            raise _unsupported(
                "Positional arguments to @dataclass are not supported",
                file_path,
                dataclass_dec,
                resolver,
            )

        frozen_true = False
        for kw in dataclass_dec.keywords:
            if kw.arg is None:
                raise _unsupported(
                    "Unpacked keyword arguments to @dataclass are not supported",
                    file_path,
                    dataclass_dec,
                    resolver,
                )
            if kw.arg == "frozen":
                if isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    frozen_true = True
                else:
                    raise _unsupported(
                        f"@dataclass '{cls.name}' must specify frozen=True",
                        file_path,
                        dataclass_dec,
                        resolver,
                    )
            elif kw.arg in {"init", "eq"}:
                if not (isinstance(kw.value, ast.Constant) and kw.value.value is True):
                    raise _unsupported(
                        f"@dataclass option '{kw.arg}' must be True",
                        file_path,
                        dataclass_dec,
                        resolver,
                    )
            elif kw.arg == "kw_only":
                if not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    raise _unsupported(
                        "@dataclass option 'kw_only' must be False",
                        file_path,
                        dataclass_dec,
                        resolver,
                    )
            elif kw.arg in {"repr", "order", "slots", "match_args"}:
                if not (
                    isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool)
                ):
                    raise _unsupported(
                        f"@dataclass option '{kw.arg}' must be a boolean literal",
                        file_path,
                        dataclass_dec,
                        resolver,
                    )
            else:
                raise _unsupported(
                    f"@dataclass option '{kw.arg}' is not supported",
                    file_path,
                    dataclass_dec,
                    resolver,
                )

        if not frozen_true:
            raise _unsupported(
                f"@dataclass '{cls.name}' must specify frozen=True",
                file_path,
                dataclass_dec,
                resolver,
            )
        return True

    def _parse_enum_class(
        self,
        symbol: ResolvedSymbol,
        qualname: str,
        cls: ast.ClassDef,
        resolver: ProjectResolver,
        *,
        is_int_enum: bool,
    ) -> EnumType | IntEnumType:
        file_path = symbol.file_path
        enum_members: list[tuple[str, str | int]] = []
        int_members: list[tuple[str, int]] = []
        seen_names: set[str] = set()

        for stmt in cls.body:
            if _is_docstring_stmt(stmt) or isinstance(stmt, ast.Pass):
                continue
            if (
                not isinstance(stmt, ast.Assign)
                or len(stmt.targets) != 1
                or not isinstance(stmt.targets[0], ast.Name)
            ):
                raise _unsupported(
                    f"Unsupported statement in Enum '{cls.name}'",
                    file_path,
                    stmt,
                    resolver,
                )
            member_name = stmt.targets[0].id
            if member_name in seen_names:
                raise _unsupported(
                    f"Duplicate Enum member '{member_name}' in '{cls.name}'",
                    file_path,
                    stmt,
                    resolver,
                )
            seen_names.add(member_name)

            val = _extract_literal_value(stmt.value)
            if val is None or isinstance(val, bool):
                raise _unsupported(
                    f"Unsupported member value in Enum '{cls.name}.{member_name}'",
                    file_path,
                    stmt.value,
                    resolver,
                )
            if is_int_enum:
                if not isinstance(val, int):
                    raise _unsupported(
                        f"IntEnum '{cls.name}.{member_name}' value must be an int",
                        file_path,
                        stmt.value,
                        resolver,
                    )
                int_members.append((member_name, val))
            else:
                enum_members.append((member_name, val))

        if is_int_enum:
            if not int_members:
                raise _unsupported(
                    f"Empty IntEnum '{cls.name}' is not supported",
                    file_path,
                    cls,
                    resolver,
                )
            return IntEnumType(
                qualname=qualname,
                module_name=symbol.module_name,
                name=symbol.name,
                members=tuple(int_members),
            )

        if not enum_members:
            raise _unsupported(
                f"Empty Enum '{cls.name}' is not supported",
                file_path,
                cls,
                resolver,
            )
        return EnumType(
            qualname=qualname,
            module_name=symbol.module_name,
            name=symbol.name,
            members=tuple(enum_members),
        )

    def _parse_record_fields(
        self,
        file_path: Path,
        cls: ast.ClassDef,
        resolver: ProjectResolver,
    ) -> tuple[RecordField, ...]:
        fields: list[RecordField] = []
        seen_names: set[str] = set()

        for stmt in cls.body:
            if _is_docstring_stmt(stmt) or isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name == "__post_init__":
                    raise _unsupported(
                        f"'__post_init__' is not supported on record '{cls.name}'",
                        file_path,
                        stmt,
                        resolver,
                    )
                raise _unsupported(
                    f"Custom method '{stmt.name}' is not supported on record '{cls.name}'",
                    file_path,
                    stmt,
                    resolver,
                )
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                raise _unsupported(
                    f"Unsupported statement in record '{cls.name}'",
                    file_path,
                    stmt,
                    resolver,
                )
            field_name = stmt.target.id
            if field_name in seen_names:
                raise _unsupported(
                    f"Duplicate field '{field_name}' in record '{cls.name}'",
                    file_path,
                    stmt,
                    resolver,
                )
            seen_names.add(field_name)
            field_type = self.resolve_annotation(file_path, stmt.annotation, resolver)
            fields.append(RecordField(name=field_name, typ=field_type, default_expr=stmt.value))

        return tuple(fields)

    def _ensure_enum_sort(
        self,
        typ: EnumType,
    ) -> tuple[z3.SortRef, dict[str, z3.ExprRef]]:
        cached = self._enum_sorts.get(typ.qualname)
        if cached is not None:
            return cached

        sort_name = f"__tadasu_{self._id}_enum_{typ.qualname}"
        canonical_names: list[str] = []
        canonical_keys: list[tuple[type[str] | type[int], str | int]] = []
        seen_keys: set[tuple[type[str] | type[int], str | int]] = set()
        for member_name, member_val in typ.members:
            val_key: tuple[type[str] | type[int], str | int] = (type(member_val), member_val)
            if val_key not in seen_keys:
                seen_keys.add(val_key)
                canonical_names.append(member_name)
                canonical_keys.append(val_key)

        ctor_names = [
            f"__tadasu_{self._id}_enum_{typ.qualname}::{member_name}"
            for member_name in canonical_names
        ]
        sort, consts = z3.EnumSort(sort_name, ctor_names)
        key_to_const = dict(zip(canonical_keys, consts, strict=True))
        mapping = {
            member_name: key_to_const[(type(member_val), member_val)]
            for member_name, member_val in typ.members
        }
        entry = (sort, mapping)
        self._enum_sorts[typ.qualname] = entry
        return entry

    def _ensure_str_literal_sort(
        self,
        typ: LiteralType,
    ) -> tuple[z3.SortRef, dict[str, z3.ExprRef]]:
        if typ.kind != "str":
            raise ValueError(f"Expected str LiteralType, got kind={typ.kind!r}")
        key = _str_literal_cache_key(typ)
        cached = self._str_literal_sorts.get(key)
        if cached is not None:
            return cached

        sort_idx = len(self._str_literal_sorts)
        sort_name = f"__tadasu_{self._id}_litstr_{sort_idx}"
        ctor_names = [
            f"__tadasu_{self._id}_litstr_{sort_idx}_{i}"
            for i in range(len(key))
        ]
        sort, consts = z3.EnumSort(sort_name, ctor_names)
        mapping = {val: const for val, const in zip(key, consts, strict=True)}
        entry = (sort, mapping)
        self._str_literal_sorts[key] = entry
        return entry

    def _ensure_record_sort(self, typ: RecordType) -> z3.DatatypeSortRef:
        cached = self._record_sorts.get(typ.qualname)
        if cached is not None:
            return cached

        sort_name = f"__tadasu_{self._id}_rec_{typ.qualname}"
        ctor_name = f"__tadasu_{self._id}_mk_{typ.qualname}"
        dt = z3.Datatype(sort_name)
        field_specs = [
            (f"__tadasu_f_{idx}_{field.name}", self.z3_sort(field.typ))
            for idx, field in enumerate(typ.fields)
        ]
        dt.declare(ctor_name, *field_specs)
        datatype_sort = dt.create()
        self._record_sorts[typ.qualname] = datatype_sort
        return datatype_sort

    def z3_sort(self, typ: TadasuType) -> z3.SortRef:
        """Return the cached Z3 sort corresponding to ``typ``."""
        if isinstance(typ, IntType):
            return z3.IntSort()
        if isinstance(typ, BoolType):
            return z3.BoolSort()
        if isinstance(typ, IntEnumType):
            return z3.IntSort()
        if isinstance(typ, EnumType):
            sort, _ = self._ensure_enum_sort(typ)
            return sort
        if isinstance(typ, LiteralType):
            if typ.kind == "int":
                return z3.IntSort()
            if typ.kind == "bool":
                return z3.BoolSort()
            sort, _ = self._ensure_str_literal_sort(typ)
            return sort
        return self._ensure_record_sort(typ)

    def _domain_constraints(self, expr: z3.ExprRef, typ: TadasuType) -> list[z3.BoolRef]:
        if isinstance(typ, IntEnumType):
            clauses = [expr == z3.IntVal(val) for _, val in typ.members]
            return [clauses[0]] if len(clauses) == 1 else [z3.Or(clauses)]
        if isinstance(typ, LiteralType):
            if typ.kind == "int":
                clauses = [expr == z3.IntVal(int(val)) for val in typ.values]
                return [clauses[0]] if len(clauses) == 1 else [z3.Or(clauses)]
            if typ.kind == "bool":
                clauses = [expr == z3.BoolVal(bool(val)) for val in typ.values]
                return [clauses[0]] if len(clauses) == 1 else [z3.Or(clauses)]
            return []
        if isinstance(typ, RecordType):
            constraints: list[z3.BoolRef] = []
            for field in typ.fields:
                proj = self.project_record_field(typ, expr, field.name)
                constraints.extend(self._domain_constraints(proj, field.typ))
            return constraints
        return []

    def fresh_var(self, name: str, typ: TadasuType) -> tuple[z3.ExprRef, list[z3.BoolRef]]:
        """Create a fresh Z3 symbolic variable and its recursive domain constraints."""
        sort = self.z3_sort(typ)
        var = z3.Const(name, sort)
        return var, self._domain_constraints(var, typ)

    def enum_member_expr(self, typ: EnumType | IntEnumType, member_name: str) -> z3.ExprRef:
        """Return the Z3 constant expression for ``typ.<member_name>``."""
        if isinstance(typ, IntEnumType):
            for name, val in typ.members:
                if name == member_name:
                    return z3.IntVal(val)
            raise ValueError(f"Unknown member '{member_name}' for IntEnum '{typ.name}'")

        _, mapping = self._ensure_enum_sort(typ)
        expr = mapping.get(member_name)
        if expr is None:
            raise ValueError(f"Unknown member '{member_name}' for Enum '{typ.name}'")
        return expr

    def str_literal_expr(self, typ: LiteralType, value: str) -> z3.ExprRef:
        """Return the Z3 constant expression for a ``str`` ``LiteralType`` value."""
        _, mapping = self._ensure_str_literal_sort(typ)
        expr = mapping.get(value)
        if expr is None:
            raise ValueError(f"Unknown literal value {value!r} for {typ}")
        return expr

    def construct_record(self, typ: RecordType, field_exprs: Sequence[z3.ExprRef]) -> z3.ExprRef:
        """Construct a Z3 datatype value for ``typ`` from positional ``field_exprs``."""
        if len(field_exprs) != len(typ.fields):
            raise ValueError(
                f"Record '{typ.name}' expects {len(typ.fields)} fields, got {len(field_exprs)}"
            )
        dt = self._ensure_record_sort(typ)
        return dt.constructor(0)(*field_exprs)

    def project_record_field(
        self,
        typ: RecordType,
        expr: z3.ExprRef,
        field_name: str,
    ) -> z3.ExprRef:
        """Project ``field_name`` from a Z3 datatype expression of type ``typ``."""
        for idx, field in enumerate(typ.fields):
            if field.name == field_name:
                dt = self._ensure_record_sort(typ)
                return dt.accessor(0, idx)(expr)
        raise ValueError(f"Record '{typ.name}' has no field '{field_name}'")

    def format_model_value(
        self,
        model: z3.ModelRef,
        expr: z3.ExprRef,
        typ: TadasuType,
    ) -> str:
        """Evaluate ``expr`` under ``model`` and render it as a Python expression string."""
        if isinstance(typ, RecordType):
            parts = [
                f"{field.name}={self.format_model_value(model, self.project_record_field(typ, expr, field.name), field.typ)}"
                for field in typ.fields
            ]
            return f"{typ.name}({', '.join(parts)})"

        val = model.eval(expr, model_completion=True)
        if isinstance(typ, IntType):
            if isinstance(val, z3.IntNumRef):
                return str(val.as_long())
            return str(val)

        if isinstance(typ, BoolType):
            if z3.is_true(val):
                return "True"
            if z3.is_false(val):
                return "False"
            return str(val)

        if isinstance(typ, EnumType):
            _, mapping = self._ensure_enum_sort(typ)
            for member_name, const in mapping.items():
                if z3.eq(val, const):
                    return f"{typ.name}.{member_name}"
            return str(val)

        if isinstance(typ, IntEnumType):
            if isinstance(val, z3.IntNumRef):
                int_val = val.as_long()
                for member_name, member_val in typ.members:
                    if member_val == int_val:
                        return f"{typ.name}.{member_name}"
                return f"{typ.name}({int_val})"
            return str(val)

        # LiteralType
        if typ.kind == "str":
            _, mapping = self._ensure_str_literal_sort(typ)
            for lit_val, const in mapping.items():
                if z3.eq(val, const):
                    return repr(lit_val)
            return str(val)
        if typ.kind == "int":
            if isinstance(val, z3.IntNumRef):
                return str(val.as_long())
            return str(val)
        if z3.is_true(val):
            return "True"
        if z3.is_false(val):
            return "False"
        return str(val)


__all__ = [
    "BoolType",
    "EnumType",
    "IntEnumType",
    "IntType",
    "LiteralType",
    "RecordField",
    "RecordType",
    "TadasuType",
    "Z3TypeRegistry",
]
