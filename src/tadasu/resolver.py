"""Pure-AST transitive symbol resolver and slice collector for tadasu."""

from __future__ import annotations

import ast
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from tadasu.discovery import DiscoveredLaw
from tadasu.models import Diagnostic, OperationalError, SourceSpan, UnsupportedFeatureError

_ALLOWED_STDLIB_SYMBOLS: dict[str, frozenset[str]] = {
    "tadasu": frozenset({"law", "require"}),
    "tadasu.runtime": frozenset({"law", "require"}),
    "enum": frozenset({"Enum", "IntEnum"}),
    "dataclasses": frozenset({"dataclass"}),
    "typing": frozenset({"Literal", "NamedTuple", "Final", "Optional"}),
}

_MUTABLE_BUILTIN_CALLS: frozenset[str] = frozenset({"list", "dict", "set", "bytearray"})


class SymbolKind(StrEnum):
    """Classification of a statically resolved symbol."""

    FUNCTION = "FUNCTION"
    CONSTANT = "CONSTANT"
    CLASS = "CLASS"
    STDLIB_TYPE = "STDLIB_TYPE"


@dataclass(frozen=True, slots=True)
class ResolvedSymbol:
    """A resolved function, constant, class, or allowed stdlib type."""

    kind: SymbolKind
    module_name: str
    file_path: Path
    name: str
    node: ast.AST


@dataclass(frozen=True, slots=True)
class LawSlice:
    """Topologically ordered transitive AST slice required to verify a single law."""

    law: DiscoveredLaw
    law_node: ast.FunctionDef
    dependencies: tuple[ResolvedSymbol, ...]


@dataclass(frozen=True, slots=True)
class _ImportedName:
    module: str | None
    name: str
    level: int
    lineno: int
    col: int


@dataclass(frozen=True, slots=True)
class _ImportedModule:
    module: str
    lineno: int
    col: int


@dataclass(frozen=True, slots=True)
class _ModuleRef:
    module_name: str
    file_path: Path | None
    lineno: int


@dataclass
class _ModuleIndex:
    file_path: Path
    tree: ast.Module
    definitions: dict[str, tuple[SymbolKind, ast.AST]]
    def_counts: dict[str, int]
    multi_assigned_errors: dict[str, Diagnostic]
    mutable_const_errors: dict[str, Diagnostic]
    import_names: dict[str, _ImportedName]
    import_modules: dict[str, _ImportedModule]
    imported_dotted_modules: dict[str, tuple[int, int]]
    wildcard_imports: tuple[Diagnostic, ...]


def _is_stdlib_module(module_name: str | None) -> bool:
    if not module_name:
        return False
    top = module_name.split(".")[0]
    return top in sys.stdlib_module_names


def _is_mutable_rhs(expr: ast.expr) -> bool:
    if isinstance(
        expr,
        (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp),
    ):
        return True
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        return expr.func.id in _MUTABLE_BUILTIN_CALLS
    return False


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


def _extract_pattern_names(pattern: ast.pattern) -> list[str]:
    names: list[str] = []
    for sub in ast.walk(pattern):
        if isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name is not None:
            names.append(sub.name)
        elif isinstance(sub, ast.MatchMapping) and sub.rest is not None:
            names.append(sub.rest)
    return names


def parse_forward_ref(node: ast.Constant, display_file: str) -> ast.expr:
    """Parse a string annotation such as ``"Money"`` into an expression with ``node``'s location."""
    assert isinstance(node.value, str)
    try:
        parsed = ast.parse(node.value.strip(), mode="eval").body
    except SyntaxError as exc:
        raise UnsupportedFeatureError(
            Diagnostic(
                f"Invalid string annotation {node.value!r}",
                SourceSpan(display_file, node.lineno, node.col_offset),
            )
        ) from exc
    for sub in ast.walk(parsed):
        ast.copy_location(sub, node)
    return parsed


def _collect_local_bindings(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """Collect parameter and locally bound variable names inside a function body."""
    names: set[str] = set()
    for arg in (
        *fn.args.posonlyargs,
        *fn.args.args,
        *fn.args.kwonlyargs,
    ):
        names.add(arg.arg)
    if fn.args.vararg is not None:
        names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        names.add(fn.args.kwarg.arg)

    def _visit_node(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Only walrus targets (NamedExpr) inside comprehensions bind in the enclosing scope.
            for sub in ast.walk(node):
                if isinstance(sub, ast.NamedExpr):
                    names.add(sub.target.id)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_extract_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            names.update(_extract_target_names(node.target))
        elif isinstance(node, ast.AugAssign):
            names.update(_extract_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_extract_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_extract_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            names.add(node.target.id)
        elif isinstance(node, ast.MatchAs) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.MatchStar) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            names.add(node.rest)

        for child in ast.iter_child_nodes(node):
            _visit_node(child)

    for stmt in fn.body:
        _visit_node(stmt)
    return frozenset(names)


class ProjectResolver:
    """Pure-AST symbol resolver and transitive dependency slicer."""

    def __init__(self, roots: Sequence[Path], display_base: Path | None = None) -> None:
        self._display_base = display_base.resolve() if display_base is not None else None
        expanded: list[Path] = []
        seen: set[Path] = set()
        for raw_root in roots:
            resolved = raw_root.resolve()
            src_dir = (resolved / "src").resolve()
            if src_dir.is_dir() and src_dir not in seen:
                seen.add(src_dir)
                expanded.append(src_dir)
            if resolved not in seen:
                seen.add(resolved)
                expanded.append(resolved)
        self._roots: tuple[Path, ...] = tuple(expanded)
        self._modules: dict[Path, _ModuleIndex] = {}
        self._stdlib_cache: dict[tuple[str, str], ResolvedSymbol] = {}

    def display_path(self, file_path: Path) -> str:
        """Return a workspace-relative POSIX path for ``file_path`` when under a project root."""
        try:
            resolved = file_path.resolve()
        except OSError:
            return file_path.as_posix()
        # Prefer the project base so law headers and failure spans agree on paths.
        if self._display_base is not None:
            try:
                return Path(os.path.relpath(resolved, self._display_base)).as_posix()
            except ValueError:  # different drive on Windows
                return resolved.as_posix()
        for root in sorted(self._roots, key=lambda p: len(p.parts), reverse=True):
            try:
                return resolved.relative_to(root).as_posix()
            except ValueError:
                continue
        return file_path.as_posix()

    def _display_path(self, file_path: Path) -> str:
        return self.display_path(file_path)

    def _package_root_for(self, file_path: Path) -> Path:
        cur = file_path.resolve().parent
        while (cur / "__init__.py").is_file():
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        return cur

    def _search_roots_for(self, anchor_file: Path) -> list[Path]:
        roots: list[Path] = list(self._roots)
        seen: set[Path] = set(roots)

        pkg_root = self._package_root_for(anchor_file)
        for candidate in (pkg_root, anchor_file.resolve().parent):
            if candidate not in seen:
                seen.add(candidate)
                roots.append(candidate)
        return roots

    def _module_name_for_file(self, file_path: Path) -> str:
        resolved = file_path.resolve()
        candidate_roots = [*sorted(self._roots, key=lambda p: len(p.parts), reverse=True), self._package_root_for(resolved)]
        for root in candidate_roots:
            try:
                rel = resolved.relative_to(root)
            except ValueError:
                continue
            parts = rel.parts[:-1] if rel.name == "__init__.py" else (*rel.parts[:-1], rel.stem)
            if parts:
                return ".".join(parts)
        return resolved.stem

    def parse_file(self, file_path: Path) -> ast.Module:
        """Parse ``file_path`` via ``ast.parse`` without executing code."""
        return self._get_index(file_path).tree

    def _get_index(self, file_path: Path) -> _ModuleIndex:
        resolved = file_path.resolve()
        cached = self._modules.get(resolved)
        if cached is not None:
            return cached

        try:
            source = resolved.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(resolved))
        except SyntaxError as exc:
            raise OperationalError(
                f"Syntax error in {file_path}:{exc.lineno or 1}: {exc.msg}"
            ) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise OperationalError(f"Unable to read {file_path}: {exc}") from exc

        index = self._build_index(resolved, tree)
        self._modules[resolved] = index
        return index

    def _build_index(self, file_path: Path, tree: ast.Module) -> _ModuleIndex:
        definitions: dict[str, tuple[SymbolKind, ast.AST]] = {}
        def_counts: dict[str, int] = {}
        multi_assigned_errors: dict[str, Diagnostic] = {}
        mutable_const_errors: dict[str, Diagnostic] = {}
        import_names: dict[str, _ImportedName] = {}
        import_modules: dict[str, _ImportedModule] = {}
        imported_dotted_modules: dict[str, tuple[int, int]] = {}
        wildcard_imports: list[Diagnostic] = []
        disp = self._display_path(file_path)

        def _record_def(name: str, kind: SymbolKind, node: ast.AST, conditional: bool = False) -> None:
            count = def_counts.get(name, 0) + 1
            def_counts[name] = count
            if name not in definitions:
                definitions[name] = (kind, node)
            if conditional and name not in multi_assigned_errors:
                multi_assigned_errors[name] = Diagnostic(
                    f"Module global '{name}' is assigned conditionally",
                    SourceSpan(disp, getattr(node, "lineno", 1), getattr(node, "col_offset", 0)),
                )
            elif count > 1 and name not in multi_assigned_errors:
                multi_assigned_errors[name] = Diagnostic(
                    f"Module global '{name}' is assigned multiple times",
                    SourceSpan(disp, getattr(node, "lineno", 1), getattr(node, "col_offset", 0)),
                )

        def _scan_module_named_exprs(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    _scan_module_named_exprs(dec)
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    if arg.annotation is not None:
                        _scan_module_named_exprs(arg.annotation)
                if node.args.vararg is not None and node.args.vararg.annotation is not None:
                    _scan_module_named_exprs(node.args.vararg.annotation)
                if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
                    _scan_module_named_exprs(node.args.kwarg.annotation)
                for default in node.args.defaults:
                    _scan_module_named_exprs(default)
                for kw_default in node.args.kw_defaults:
                    if kw_default is not None:
                        _scan_module_named_exprs(kw_default)
                if node.returns is not None:
                    _scan_module_named_exprs(node.returns)
                return
            if isinstance(node, ast.ClassDef):
                for dec in node.decorator_list:
                    _scan_module_named_exprs(dec)
                for base in node.bases:
                    _scan_module_named_exprs(base)
                for kw in node.keywords:
                    _scan_module_named_exprs(kw.value)
                return
            if isinstance(node, ast.Lambda):
                for default in node.args.defaults:
                    _scan_module_named_exprs(default)
                for kw_default in node.args.kw_defaults:
                    if kw_default is not None:
                        _scan_module_named_exprs(kw_default)
                return
            if isinstance(node, ast.NamedExpr):
                _record_def(node.target.id, SymbolKind.CONSTANT, node, conditional=True)
            for child in ast.iter_child_nodes(node):
                _scan_module_named_exprs(child)

        def _scan_control_flow(stmts: Sequence[ast.stmt]) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _record_def(stmt.name, SymbolKind.FUNCTION, stmt, conditional=True)
                elif isinstance(stmt, ast.ClassDef):
                    _record_def(stmt.name, SymbolKind.CLASS, stmt, conditional=True)
                elif isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        for tname in _extract_target_names(target):
                            _record_def(tname, SymbolKind.CONSTANT, stmt, conditional=True)
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    for tname in _extract_target_names(stmt.target):
                        _record_def(tname, SymbolKind.CONSTANT, stmt, conditional=True)
                elif isinstance(stmt, ast.AugAssign):
                    for tname in _extract_target_names(stmt.target):
                        _record_def(tname, SymbolKind.CONSTANT, stmt, conditional=True)
                elif isinstance(stmt, ast.Delete):
                    for target in stmt.targets:
                        for tname in _extract_target_names(target):
                            _record_def(tname, SymbolKind.CONSTANT, stmt, conditional=True)
                elif isinstance(stmt, (ast.If, ast.While)):
                    _scan_control_flow(stmt.body)
                    _scan_control_flow(stmt.orelse)
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    for tname in _extract_target_names(stmt.target):
                        _record_def(tname, SymbolKind.CONSTANT, stmt, conditional=True)
                    _scan_control_flow(stmt.body)
                    _scan_control_flow(stmt.orelse)
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    for item in stmt.items:
                        if item.optional_vars is not None:
                            for tname in _extract_target_names(item.optional_vars):
                                _record_def(tname, SymbolKind.CONSTANT, stmt, conditional=True)
                    _scan_control_flow(stmt.body)
                elif isinstance(stmt, (ast.Try, ast.TryStar)):
                    _scan_control_flow(stmt.body)
                    for handler in stmt.handlers:
                        if handler.name is not None:
                            _record_def(handler.name, SymbolKind.CONSTANT, handler, conditional=True)
                        _scan_control_flow(handler.body)
                    _scan_control_flow(stmt.orelse)
                    _scan_control_flow(stmt.finalbody)
                elif isinstance(stmt, ast.Match):
                    for case in stmt.cases:
                        for pname in _extract_pattern_names(case.pattern):
                            _record_def(pname, SymbolKind.CONSTANT, case.pattern, conditional=True)
                        _scan_control_flow(case.body)

        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    target_mod = alias.name if alias.asname else alias.name.split(".")[0]
                    import_modules[bound] = _ImportedModule(
                        module=target_mod,
                        lineno=stmt.lineno,
                        col=stmt.col_offset,
                    )
                    if "." in alias.name:
                        imported_dotted_modules[alias.name] = (stmt.lineno, stmt.col_offset)
            elif isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if alias.name == "*":
                        mod_desc = "." * stmt.level + (stmt.module or "")
                        wildcard_imports.append(
                            Diagnostic(
                                f"Wildcard import 'from {mod_desc} import *' is not supported",
                                SourceSpan(disp, stmt.lineno, stmt.col_offset),
                            )
                        )
                        continue
                    bound = alias.asname or alias.name
                    import_names[bound] = _ImportedName(
                        module=stmt.module,
                        name=alias.name,
                        level=stmt.level,
                        lineno=stmt.lineno,
                        col=stmt.col_offset,
                    )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _record_def(stmt.name, SymbolKind.FUNCTION, stmt)
            elif isinstance(stmt, ast.ClassDef):
                _record_def(stmt.name, SymbolKind.CLASS, stmt)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for tname in _extract_target_names(target):
                        _record_def(tname, SymbolKind.CONSTANT, stmt)
                        if _is_mutable_rhs(stmt.value) and tname not in mutable_const_errors:
                            mutable_const_errors[tname] = Diagnostic(
                                f"Mutable module global '{tname}' is not supported",
                                SourceSpan(disp, stmt.lineno, stmt.col_offset),
                            )
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    for tname in _extract_target_names(stmt.target):
                        _record_def(tname, SymbolKind.CONSTANT, stmt)
                        if _is_mutable_rhs(stmt.value) and tname not in mutable_const_errors:
                            mutable_const_errors[tname] = Diagnostic(
                                f"Mutable module global '{tname}' is not supported",
                                SourceSpan(disp, stmt.lineno, stmt.col_offset),
                            )
            elif isinstance(stmt, ast.AugAssign):
                for tname in _extract_target_names(stmt.target):
                    if tname not in definitions:
                        definitions[tname] = (SymbolKind.CONSTANT, stmt)
                    if tname not in multi_assigned_errors:
                        multi_assigned_errors[tname] = Diagnostic(
                            f"Module global '{tname}' mutated via augmented assignment (assigned multiple times)",
                            SourceSpan(disp, stmt.lineno, stmt.col_offset),
                        )
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    for tname in _extract_target_names(target):
                        if tname not in definitions:
                            definitions[tname] = (SymbolKind.CONSTANT, stmt)
                        if tname not in multi_assigned_errors:
                            multi_assigned_errors[tname] = Diagnostic(
                                f"Module global '{tname}' deleted",
                                SourceSpan(disp, stmt.lineno, stmt.col_offset),
                            )
            elif isinstance(
                stmt,
                (
                    ast.If,
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.Try,
                    ast.TryStar,
                    ast.With,
                    ast.AsyncWith,
                    ast.Match,
                ),
            ):
                _scan_control_flow([stmt])

            _scan_module_named_exprs(stmt)

        # Also flag symbols that are both imported and defined at module level
        for name, (kind, node) in definitions.items():
            if (name in import_names or name in import_modules) and name not in multi_assigned_errors:
                multi_assigned_errors[name] = Diagnostic(
                    f"Module global '{name}' is assigned multiple times",
                    SourceSpan(disp, getattr(node, "lineno", 1), getattr(node, "col_offset", 0)),
                )

        return _ModuleIndex(
            file_path=file_path,
            tree=tree,
            definitions=definitions,
            def_counts=def_counts,
            multi_assigned_errors=multi_assigned_errors,
            mutable_const_errors=mutable_const_errors,
            import_names=import_names,
            import_modules=import_modules,
            imported_dotted_modules=imported_dotted_modules,
            wildcard_imports=tuple(wildcard_imports),
        )

    def _find_submodule_in_dir(self, package_dir: Path, name: str) -> Path | None:
        mod_file = package_dir / f"{name}.py"
        if mod_file.is_file():
            return mod_file.resolve()
        pkg_init = package_dir / name / "__init__.py"
        if pkg_init.is_file():
            return pkg_init.resolve()
        return None

    def _find_module_file(
        self,
        module_name: str,
        level: int,
        anchor_file: Path,
    ) -> Path | None:
        resolved_anchor = anchor_file.resolve()
        if level > 0:
            base = resolved_anchor.parent
            for _ in range(level - 1):
                parent = base.parent
                if parent == base:
                    return None
                base = parent
            if module_name:
                parts = module_name.split(".")
                file_candidate = base.joinpath(*parts).with_suffix(".py")
                if file_candidate.is_file():
                    return file_candidate.resolve()
                init_candidate = base.joinpath(*parts, "__init__.py")
                if init_candidate.is_file():
                    return init_candidate.resolve()
                return None
            init_candidate = base / "__init__.py"
            return init_candidate.resolve() if init_candidate.is_file() else None

        parts = module_name.split(".")
        for root in self._search_roots_for(resolved_anchor):
            file_candidate = root.joinpath(*parts).with_suffix(".py")
            if file_candidate.is_file():
                return file_candidate.resolve()
            init_candidate = root.joinpath(*parts, "__init__.py")
            if init_candidate.is_file():
                return init_candidate.resolve()
        return None

    def _stdlib_symbol(self, module_name: str, attr: str) -> ResolvedSymbol | None:
        allowed = _ALLOWED_STDLIB_SYMBOLS.get(module_name)
        if allowed is None or attr not in allowed:
            return None
        canonical_mod = "tadasu" if module_name == "tadasu.runtime" else module_name
        key = (canonical_mod, attr)
        cached = self._stdlib_cache.get(key)
        if cached is None:
            cached = ResolvedSymbol(
                kind=SymbolKind.STDLIB_TYPE,
                module_name=canonical_mod,
                file_path=Path(f"<stdlib:{canonical_mod}>"),
                name=attr,
                node=ast.Name(id=attr, ctx=ast.Load()),
            )
            self._stdlib_cache[key] = cached
        return cached

    def _resolve_in_module(
        self,
        file_path: Path,
        name: str,
        seen: set[tuple[Path, str]],
    ) -> ResolvedSymbol | None:
        resolved = file_path.resolve()
        key = (resolved, name)
        if key in seen:
            raise OperationalError(f"Circular import resolving '{name}' in {file_path}")
        seen.add(key)

        idx = self._get_index(resolved)
        if name in idx.definitions:
            kind, node = idx.definitions[name]
            return ResolvedSymbol(
                kind=kind,
                module_name=self._module_name_for_file(resolved),
                file_path=resolved,
                name=name,
                node=node,
            )

        if name in idx.import_names:
            imp = idx.import_names[name]
            if imp.level == 0 and (
                imp.module in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(imp.module)
            ):
                if imp.module is not None:
                    return self._stdlib_symbol(imp.module, imp.name)
                return None

            target_file = self._find_module_file(imp.module or "", imp.level, resolved)
            if target_file is None:
                mod_desc = "." * imp.level + (imp.module or "")
                raise OperationalError(
                    f"Cannot resolve import '{mod_desc}' in {file_path}:{imp.lineno}"
                )

            if target_file == resolved and imp.level == 1 and not imp.module:
                sub_file = self._find_submodule_in_dir(target_file.parent, imp.name)
                if sub_file is not None:
                    return None
                raise OperationalError(
                    f"Cannot import name '{imp.name}' from '.' in {file_path}:{imp.lineno}"
                )

            target_idx = self._get_index(target_file)
            if imp.name in target_idx.definitions or imp.name in target_idx.import_names:
                return self._resolve_in_module(target_file, imp.name, seen)

            if target_file.name == "__init__.py":
                sub_file = self._find_submodule_in_dir(target_file.parent, imp.name)
                if sub_file is not None:
                    return None

            if target_idx.wildcard_imports:
                raise UnsupportedFeatureError(target_idx.wildcard_imports[0])

            mod_desc = "." * imp.level + (imp.module or "")
            raise OperationalError(
                f"Cannot import name '{imp.name}' from '{mod_desc}' in {file_path}:{imp.lineno}"
            )

        return None

    def resolve_name(
        self,
        file_path: Path,
        name: str,
        local_shadowed: frozenset[str] = frozenset(),
    ) -> ResolvedSymbol | None:
        """Resolve an identifier ``name`` referenced in ``file_path``."""
        if name in local_shadowed:
            return None
        return self._resolve_in_module(file_path, name, set())

    def _resolve_exported_module(
        self,
        module_file: Path,
        attr: str,
        seen: set[tuple[Path, str]],
    ) -> _ModuleRef | None:
        resolved = module_file.resolve()
        key = (resolved, attr)
        if key in seen:
            raise OperationalError(f"Circular import resolving '{attr}' in {module_file}")
        seen.add(key)

        idx = self._get_index(resolved)
        if attr in idx.definitions:
            return None

        if attr in idx.import_names:
            imp = idx.import_names[attr]
            if imp.level == 0 and (
                imp.module in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(imp.module)
            ):
                return None
            target_file = self._find_module_file(imp.module or "", imp.level, resolved)
            if target_file is None:
                mod_desc = "." * imp.level + (imp.module or "")
                raise OperationalError(
                    f"Cannot resolve import '{mod_desc}' in {module_file}:{imp.lineno}"
                )
            if target_file == resolved and imp.level == 1 and not imp.module:
                sub_file = self._find_submodule_in_dir(resolved.parent, imp.name)
                if sub_file is not None:
                    return _ModuleRef(
                        self._module_name_for_file(sub_file),
                        sub_file,
                        imp.lineno,
                    )
                raise OperationalError(
                    f"Cannot import name '{imp.name}' from '.' in {module_file}:{imp.lineno}"
                )
            return self._resolve_exported_module(target_file, imp.name, seen)

        if attr in idx.import_modules:
            imp_mod = idx.import_modules[attr]
            if imp_mod.module in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(imp_mod.module):
                return _ModuleRef(imp_mod.module, None, imp_mod.lineno)
            mod_file = self._find_module_file(imp_mod.module, 0, resolved)
            if mod_file is None:
                raise OperationalError(
                    f"Cannot resolve import '{imp_mod.module}' in {module_file}:{imp_mod.lineno}"
                )
            return _ModuleRef(imp_mod.module, mod_file, imp_mod.lineno)

        if resolved.name == "__init__.py":
            sub_file = self._find_submodule_in_dir(resolved.parent, attr)
            if sub_file is not None:
                return _ModuleRef(
                    self._module_name_for_file(sub_file),
                    sub_file,
                    1,
                )

        return None

    def _resolve_module_expr(
        self,
        file_path: Path,
        expr: ast.expr,
        local_shadowed: frozenset[str],
    ) -> _ModuleRef | None:
        resolved = file_path.resolve()
        if isinstance(expr, ast.Name):
            if expr.id in local_shadowed:
                return None
            idx = self._get_index(resolved)
            if expr.id in idx.definitions:
                return None
            if expr.id in idx.import_modules:
                imp_mod = idx.import_modules[expr.id]
                if imp_mod.module in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(imp_mod.module):
                    return _ModuleRef(imp_mod.module, None, imp_mod.lineno)
                mod_file = self._find_module_file(imp_mod.module, 0, resolved)
                if mod_file is None:
                    raise OperationalError(
                        f"Cannot resolve import '{imp_mod.module}' in {file_path}:{imp_mod.lineno}"
                    )
                return _ModuleRef(imp_mod.module, mod_file, imp_mod.lineno)

            if expr.id in idx.import_names:
                imp_name = idx.import_names[expr.id]
                if imp_name.level == 0 and (
                    imp_name.module in _ALLOWED_STDLIB_SYMBOLS
                    or _is_stdlib_module(imp_name.module)
                ):
                    return None
                parent_file = self._find_module_file(imp_name.module or "", imp_name.level, resolved)
                if parent_file is None:
                    mod_desc = "." * imp_name.level + (imp_name.module or "")
                    raise OperationalError(
                        f"Cannot resolve import '{mod_desc}' in {file_path}:{imp_name.lineno}"
                    )
                mod_ref = self._resolve_exported_module(parent_file, imp_name.name, set())
                if mod_ref is not None:
                    return mod_ref
                parent_idx = self._get_index(parent_file)
                if (
                    imp_name.name not in parent_idx.definitions
                    and imp_name.name not in parent_idx.import_names
                ):
                    if parent_idx.wildcard_imports:
                        raise UnsupportedFeatureError(parent_idx.wildcard_imports[0])
                    mod_desc = "." * imp_name.level + (imp_name.module or "")
                    raise OperationalError(
                        f"Cannot import name '{imp_name.name}' from '{mod_desc}' in {file_path}:{imp_name.lineno}"
                    )
                return None
            return None

        if isinstance(expr, ast.Attribute):
            parent_ref = self._resolve_module_expr(resolved, expr.value, local_shadowed)
            if parent_ref is None:
                return None
            if parent_ref.file_path is None:
                candidate_mod = f"{parent_ref.module_name}.{expr.attr}"
                if candidate_mod in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(candidate_mod):
                    return _ModuleRef(candidate_mod, None, parent_ref.lineno)
                return None

            mod_ref = self._resolve_exported_module(parent_ref.file_path, expr.attr, set())
            if mod_ref is not None:
                return mod_ref

            sym = self._resolve_in_module(parent_ref.file_path, expr.attr, set())
            if sym is not None:
                return None

            idx = self._get_index(resolved)
            dotted = f"{parent_ref.module_name}.{expr.attr}"
            if dotted in idx.imported_dotted_modules or any(
                k.startswith(f"{dotted}.") for k in idx.imported_dotted_modules
            ):
                lineno = idx.imported_dotted_modules.get(dotted, (parent_ref.lineno, 0))[0]
                raise OperationalError(
                    f"Cannot resolve import '{dotted}' in {file_path}:{lineno}"
                )
            if parent_ref.file_path.name == "__init__.py" and not (
                expr.attr.startswith("__") and expr.attr.endswith("__")
            ):
                raise OperationalError(
                    f"Cannot resolve submodule or symbol '{dotted}' in {file_path}:{parent_ref.lineno}"
                )
            return None

        return None

    def resolve_attribute(
        self,
        file_path: Path,
        value_node: ast.expr,
        attr: str,
        local_shadowed: frozenset[str] = frozenset(),
    ) -> ResolvedSymbol | None:
        """Resolve a module-qualified attribute expression such as ``mr.MAX_BPS``."""
        mod_ref = self._resolve_module_expr(file_path, value_node, local_shadowed)
        if mod_ref is None:
            return None
        if mod_ref.file_path is None:
            return self._stdlib_symbol(mod_ref.module_name, attr)
        sym = self._resolve_in_module(mod_ref.file_path, attr, set())
        if sym is not None:
            return sym
        if self._resolve_exported_module(mod_ref.file_path, attr, set()) is not None:
            return None
        mod_idx = self._get_index(mod_ref.file_path)
        if mod_idx.wildcard_imports:
            raise UnsupportedFeatureError(mod_idx.wildcard_imports[0])
        idx = self._get_index(file_path)
        dotted = f"{mod_ref.module_name}.{attr}"
        if dotted in idx.imported_dotted_modules or any(
            k.startswith(f"{dotted}.") for k in idx.imported_dotted_modules
        ):
            lineno = idx.imported_dotted_modules.get(dotted, (mod_ref.lineno, 0))[0]
            raise OperationalError(f"Cannot resolve import '{dotted}' in {file_path}:{lineno}")
        return None

    def _validate_symbol(self, symbol: ResolvedSymbol) -> None:
        if symbol.kind == SymbolKind.STDLIB_TYPE:
            return
        idx = self._get_index(symbol.file_path)
        if symbol.name in idx.multi_assigned_errors:
            raise UnsupportedFeatureError(idx.multi_assigned_errors[symbol.name])
        if symbol.name in idx.mutable_const_errors:
            raise UnsupportedFeatureError(idx.mutable_const_errors[symbol.name])
        if isinstance(symbol.node, ast.AsyncFunctionDef):
            raise UnsupportedFeatureError(
                Diagnostic(
                    f"async def '{symbol.name}' is not supported",
                    SourceSpan(
                        self._display_path(symbol.file_path),
                        symbol.node.lineno,
                        symbol.node.col_offset,
                    ),
                )
            )
        if isinstance(symbol.node, ast.AnnAssign) and symbol.node.value is None:
            raise UnsupportedFeatureError(
                Diagnostic(
                    f"Module global '{symbol.name}' has no assigned value",
                    SourceSpan(
                        self._display_path(symbol.file_path),
                        symbol.node.lineno,
                        symbol.node.col_offset,
                    ),
                )
            )

    def _check_not_disallowed_stdlib_name(
        self,
        file_path: Path,
        name: str,
        local_shadowed: frozenset[str],
        node: ast.Name,
    ) -> None:
        if name in local_shadowed:
            return
        idx = self._get_index(file_path)
        imp = idx.import_names.get(name)
        if imp is None or imp.level != 0 or imp.module is None or imp.module == "__future__":
            return
        if imp.module in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(imp.module):
            raise UnsupportedFeatureError(
                Diagnostic(
                    f"Unsupported stdlib symbol '{imp.module}.{imp.name}'",
                    SourceSpan(self._display_path(file_path), node.lineno, node.col_offset),
                )
            )

    def _check_not_disallowed_stdlib_attr(
        self,
        file_path: Path,
        value_node: ast.expr,
        attr: str,
        local_shadowed: frozenset[str],
        node: ast.Attribute,
    ) -> None:
        mod_ref = self._resolve_module_expr(file_path, value_node, local_shadowed)
        if mod_ref is not None and mod_ref.file_path is None:
            raise UnsupportedFeatureError(
                Diagnostic(
                    f"Unsupported stdlib symbol '{mod_ref.module_name}.{attr}'",
                    SourceSpan(self._display_path(file_path), node.lineno, node.col_offset),
                )
            )

    def _validate_module_imports(self, file_path: Path) -> None:
        resolved = file_path.resolve()
        idx = self._get_index(resolved)
        if idx.wildcard_imports:
            raise UnsupportedFeatureError(idx.wildcard_imports[0])
        for dotted, (lineno, _col) in idx.imported_dotted_modules.items():
            top_pkg = dotted.split(".")[0]
            if top_pkg in _ALLOWED_STDLIB_SYMBOLS or _is_stdlib_module(top_pkg):
                continue
            if self._find_module_file(top_pkg, 0, resolved) is not None:
                if self._find_module_file(dotted, 0, resolved) is None:
                    raise OperationalError(
                        f"Cannot resolve import '{dotted}' in {file_path}:{lineno}"
                    )

    def _forward_refs(self, file_path: Path, ann: ast.expr) -> list[ast.Constant]:
        """String forward references in ``ann``, skipping ``Literal[...]`` payloads."""
        if isinstance(ann, ast.Constant):
            return [ann] if isinstance(ann.value, str) else []
        if isinstance(ann, ast.Subscript):
            base = ann.value
            sym = (
                self.resolve_name(file_path, base.id)
                if isinstance(base, ast.Name)
                else self.resolve_attribute(file_path, base.value, base.attr)
                if isinstance(base, ast.Attribute)
                else None
            )
            if sym is not None and sym.kind == SymbolKind.STDLIB_TYPE and sym.name == "Literal":
                return []
            return self._forward_refs(file_path, ann.slice)
        if isinstance(ann, ast.Tuple):
            return [r for elt in ann.elts for r in self._forward_refs(file_path, elt)]
        if isinstance(ann, ast.BinOp):
            return self._forward_refs(file_path, ann.left) + self._forward_refs(file_path, ann.right)
        return []

    def collect_law_slice(self, law: DiscoveredLaw) -> LawSlice:
        """Collect all transitively reachable pure symbols for ``law`` in topological order."""
        law_file = law.file_path.resolve()
        tree = self.parse_file(law_file)
        law_stmt: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        for stmt in tree.body:
            if (
                isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and stmt.name == law.func_name
                and stmt.lineno == law.line
            ):
                law_stmt = stmt
                break
        if law_stmt is None:
            for stmt in tree.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == law.func_name:
                    law_stmt = stmt
                    break
        if law_stmt is None:
            raise OperationalError(f"Law '{law.func_name}' not found in {law.file_path}")
        if isinstance(law_stmt, ast.AsyncFunctionDef):
            raise UnsupportedFeatureError(
                Diagnostic(
                    f"async def '{law.func_name}' is not supported",
                    SourceSpan(law.rel_file, law_stmt.lineno, law_stmt.col_offset),
                )
            )
        self._validate_module_imports(law_file)

        law_key = (law_file, law.func_name)
        visiting: list[tuple[Path, str]] = [law_key]
        visited: set[tuple[Path, str]] = set()
        ordered_deps: list[ResolvedSymbol] = []

        def _visit_symbol(symbol: ResolvedSymbol) -> None:
            if symbol.kind == SymbolKind.STDLIB_TYPE:
                return
            self._validate_module_imports(symbol.file_path)
            self._validate_symbol(symbol)
            sym_key = (symbol.file_path.resolve(), symbol.name)
            if sym_key in visited:
                return
            if sym_key in visiting and symbol.kind == SymbolKind.CLASS:
                # A record naming itself inside its own methods is not recursion; recursive
                # field types are rejected by the type registry.
                return
            if sym_key in visiting:
                idx = visiting.index(sym_key)
                chain = " -> ".join([*(name for _, name in visiting[idx:]), symbol.name])
                raise UnsupportedFeatureError(
                    Diagnostic(
                        f"Direct or mutual recursion is not supported: {chain}",
                        SourceSpan(
                            self._display_path(symbol.file_path),
                            getattr(symbol.node, "lineno", 1),
                            getattr(symbol.node, "col_offset", 0),
                        ),
                    )
                )

            visiting.append(sym_key)
            if isinstance(symbol.node, ast.FunctionDef):
                _walk_function(symbol.file_path, symbol.node)
            elif isinstance(symbol.node, ast.ClassDef):
                _walk_class(symbol.file_path, symbol.node)
            elif isinstance(symbol.node, ast.Assign):
                _walk_node(symbol.file_path, symbol.node.value, frozenset())
            elif isinstance(symbol.node, ast.AnnAssign):
                _walk_annotation(symbol.file_path, symbol.node.annotation)
                if symbol.node.value is not None:
                    _walk_node(symbol.file_path, symbol.node.value, frozenset())
            visiting.pop()

            visited.add(sym_key)
            ordered_deps.append(symbol)

        def _walk_function(file_path: Path, fn: ast.FunctionDef) -> None:
            disp = self._display_path(file_path)
            for dec in fn.decorator_list:
                _walk_node(file_path, dec, frozenset())

            # Annotations and default argument values evaluate in module scope
            for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
                if arg.annotation is not None:
                    _walk_annotation(file_path, arg.annotation)
            if fn.args.vararg is not None and fn.args.vararg.annotation is not None:
                _walk_annotation(file_path, fn.args.vararg.annotation)
            if fn.args.kwarg is not None and fn.args.kwarg.annotation is not None:
                _walk_annotation(file_path, fn.args.kwarg.annotation)
            for default in fn.args.defaults:
                _walk_node(file_path, default, frozenset())
            for kw_default in fn.args.kw_defaults:
                if kw_default is not None:
                    _walk_node(file_path, kw_default, frozenset())
            if fn.returns is not None:
                _walk_annotation(file_path, fn.returns)

            local_shadowed = _collect_local_bindings(fn)
            for stmt in fn.body:
                for sub in ast.walk(stmt):
                    if isinstance(sub, (ast.Global, ast.Nonlocal)):
                        kw = "global" if isinstance(sub, ast.Global) else "nonlocal"
                        raise UnsupportedFeatureError(
                            Diagnostic(
                                f"'{kw}' statement is not supported",
                                SourceSpan(disp, sub.lineno, sub.col_offset),
                            )
                        )
                    if isinstance(sub, ast.AsyncFunctionDef):
                        raise UnsupportedFeatureError(
                            Diagnostic(
                                f"async def '{sub.name}' is not supported",
                                SourceSpan(disp, sub.lineno, sub.col_offset),
                            )
                        )
                _walk_node(file_path, stmt, local_shadowed)

        def _walk_class(file_path: Path, cls: ast.ClassDef) -> None:
            disp = self._display_path(file_path)
            for dec in cls.decorator_list:
                _walk_node(file_path, dec, frozenset())
            for base in cls.bases:
                _walk_node(file_path, base, frozenset())
            for kw in cls.keywords:
                _walk_node(file_path, kw.value, frozenset())
            for stmt in cls.body:
                if isinstance(stmt, ast.AsyncFunctionDef):
                    raise UnsupportedFeatureError(
                        Diagnostic(
                            f"async def '{stmt.name}' is not supported",
                            SourceSpan(disp, stmt.lineno, stmt.col_offset),
                        )
                    )
                if isinstance(stmt, ast.FunctionDef):
                    _walk_function(file_path, stmt)
                elif isinstance(stmt, ast.AnnAssign):
                    _walk_annotation(file_path, stmt.annotation)
                    if stmt.value is not None:
                        _walk_node(file_path, stmt.value, frozenset())
                elif isinstance(stmt, ast.Assign):
                    _walk_node(file_path, stmt.value, frozenset())
                else:
                    _walk_node(file_path, stmt, frozenset())

        def _walk_comprehension(
            file_path: Path,
            generators: Sequence[ast.comprehension],
            elts: Sequence[ast.expr],
            local_shadowed: frozenset[str],
        ) -> None:
            comp_shadowed = set(local_shadowed)
            for gen in generators:
                _walk_node(file_path, gen.iter, frozenset(comp_shadowed))
                comp_shadowed.update(_extract_target_names(gen.target))
                for cond in gen.ifs:
                    _walk_node(file_path, cond, frozenset(comp_shadowed))
            frozen_comp = frozenset(comp_shadowed)
            for elt in elts:
                _walk_node(file_path, elt, frozen_comp)

        def _walk_annotation(file_path: Path, ann: ast.expr) -> None:
            _walk_node(file_path, ann, frozenset())
            for ref in self._forward_refs(file_path, ann):
                _walk_annotation(file_path, parse_forward_ref(ref, self._display_path(file_path)))

        def _walk_node(
            file_path: Path,
            node: ast.AST,
            local_shadowed: frozenset[str],
        ) -> None:
            if isinstance(node, ast.AnnAssign):
                _walk_annotation(file_path, node.annotation)
                if node.value is not None:
                    _walk_node(file_path, node.value, local_shadowed)
                return
            if isinstance(node, ast.FunctionDef):
                raise UnsupportedFeatureError(
                    Diagnostic(
                        f"Nested function '{node.name}' is not supported",
                        SourceSpan(self._display_path(file_path), node.lineno, node.col_offset),
                    )
                )
            if isinstance(node, ast.AsyncFunctionDef):
                raise UnsupportedFeatureError(
                    Diagnostic(
                        f"async def '{node.name}' is not supported",
                        SourceSpan(self._display_path(file_path), node.lineno, node.col_offset),
                    )
                )
            if isinstance(node, ast.Lambda):
                raise UnsupportedFeatureError(
                    Diagnostic(
                        "Lambda expressions are not supported",
                        SourceSpan(self._display_path(file_path), node.lineno, node.col_offset),
                    )
                )
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                raise UnsupportedFeatureError(
                    Diagnostic(
                        "Function-local import statements are not supported",
                        SourceSpan(self._display_path(file_path), node.lineno, node.col_offset),
                    )
                )
            if isinstance(node, ast.ClassDef):
                _walk_class(file_path, node)
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
                _walk_comprehension(file_path, node.generators, [node.elt], local_shadowed)
                return
            if isinstance(node, ast.DictComp):
                _walk_comprehension(
                    file_path, node.generators, [node.key, node.value], local_shadowed
                )
                return
            if isinstance(node, ast.Attribute):
                sym = self.resolve_attribute(file_path, node.value, node.attr, local_shadowed)
                if sym is not None:
                    _visit_symbol(sym)
                    return
                self._check_not_disallowed_stdlib_attr(
                    file_path, node.value, node.attr, local_shadowed, node
                )
                _walk_node(file_path, node.value, local_shadowed)
                return
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    sym = self.resolve_name(file_path, node.id, local_shadowed)
                    if sym is not None:
                        _visit_symbol(sym)
                    else:
                        self._check_not_disallowed_stdlib_name(
                            file_path, node.id, local_shadowed, node
                        )
                return
            for child in ast.iter_child_nodes(node):
                _walk_node(file_path, child, local_shadowed)

        _walk_function(law_file, law_stmt)
        return LawSlice(
            law=law,
            law_node=law_stmt,
            dependencies=tuple(ordered_deps),
        )


__all__ = [
    "LawSlice",
    "ProjectResolver",
    "ResolvedSymbol",
    "SymbolKind",
]
