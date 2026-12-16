from pathlib import Path
import pytest
from tadasu.discovery import (
    TadasuConfig,
    discover_law_files,
    discover_laws_in_file,
    load_config,
)
from tadasu.models import OperationalError, UnsupportedFeatureError
from tadasu.resolver import ProjectResolver, SymbolKind


def test_discovery_ignores_excluded_dirs_and_collects_laws(tmp_path: Path) -> None:
    (tmp_path / "billing").mkdir()
    law_file = tmp_path / "billing" / "laws.py"
    law_file.write_text(
        "from tadasu import law\n\n"
        "@law(timeout_ms=750)\n"
        "def check_quote(x: int) -> None:\n"
        "    assert x == x\n\n"
        "def law_plain_convention(y: int) -> None:\n"
        "    assert y == y\n\n"
        "def helper(z: int) -> int:\n"
        "    return z + 1\n",
        encoding="utf-8",
    )
    venv_law = tmp_path / ".venv" / "laws.py"
    venv_law.parent.mkdir()
    venv_law.write_text("def law_ignored(x: int) -> None: assert True\n", encoding="utf-8")

    files = discover_law_files([], tmp_path)
    assert files == [law_file]
    laws = discover_laws_in_file(law_file, tmp_path)
    assert [(l.func_name, l.timeout_ms) for l in laws] == [
        ("check_quote", 750),
        ("law_plain_convention", None),
    ]
    assert [l.law_id for l in laws] == [
        "billing/laws.py::check_quote",
        "billing/laws.py::law_plain_convention",
    ]


def test_resolver_slices_only_reachable_pure_dag_and_ignores_impure_neighbors(tmp_path: Path) -> None:
    (tmp_path / "service.py").write_text(
        "import sqlite3\n"
        "FEE_BPS = 250\n\n"
        "def save_to_db(x: int) -> None:\n"
        "    conn = sqlite3.connect(':memory:')\n"
        "    conn.close()\n\n"
        "def add_fee(amount: int) -> int:\n"
        "    return amount + (amount * FEE_BPS) // 10_000\n",
        encoding="utf-8",
    )
    law_file = tmp_path / "laws.py"
    law_file.write_text(
        "from service import add_fee\n\n"
        "def law_fee_non_decreasing(a: int) -> None:\n"
        "    assert add_fee(a + 10_000) >= add_fee(a)\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    law_item = discover_laws_in_file(law_file, tmp_path)[0]
    sliced = resolver.collect_law_slice(law_item)
    dep_names = [(s.name, s.kind) for s in sliced.dependencies]
    assert ("FEE_BPS", SymbolKind.CONSTANT) in dep_names
    assert ("add_fee", SymbolKind.FUNCTION) in dep_names
    assert all(s.name != "save_to_db" for s in sliced.dependencies)
    assert dep_names.index(("FEE_BPS", SymbolKind.CONSTANT)) < dep_names.index(
        ("add_fee", SymbolKind.FUNCTION)
    )


def test_aliased_imports_and_local_parameter_shadowing(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "math_rules.py").write_text(
        "MAX_BPS = 5000\n\n"
        "def cap(val: int, MAX_BPS: int) -> int:\n"
        "    return MAX_BPS if val > MAX_BPS else val\n",
        encoding="utf-8",
    )
    law_file = tmp_path / "laws.py"
    law_file.write_text(
        "import pkg.math_rules as mr\n"
        "from pkg.math_rules import cap as limit_val\n\n"
        "def law_shadowed_param(x: int) -> None:\n"
        "    assert limit_val(x, 100) <= mr.MAX_BPS\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    sliced = resolver.collect_law_slice(discover_laws_in_file(law_file, tmp_path)[0])
    # MAX_BPS is referenced via mr.MAX_BPS in law, while cap's parameter MAX_BPS shadows module MAX_BPS locally
    assert {(s.name, s.kind) for s in sliced.dependencies} == {
        ("cap", SymbolKind.FUNCTION),
        ("MAX_BPS", SymbolKind.CONSTANT),
    }


def test_resolver_rejects_recursion_and_reassigned_globals(tmp_path: Path) -> None:
    (tmp_path / "bad.py").write_text(
        "RATE = 10\nRATE = 20\n\n"
        "def use_rate(x: int) -> int:\n    return x * RATE\n\n"
        "def loop_rec(n: int) -> int:\n    return 0 if n <= 0 else loop_rec(n - 1)\n",
        encoding="utf-8",
    )
    law_file = tmp_path / "laws.py"
    law_file.write_text(
        "from bad import use_rate, loop_rec\n"
        "def law_g(x: int) -> None: assert use_rate(x) == x\n"
        "def law_r(n: int) -> None: assert loop_rec(n) == 0\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    laws = discover_laws_in_file(law_file, tmp_path)
    with pytest.raises(UnsupportedFeatureError, match="assigned multiple times"):
        resolver.collect_law_slice(laws[0])
    with pytest.raises(UnsupportedFeatureError, match="recursion"):
        resolver.collect_law_slice(laws[1])


def test_load_config_defaults_and_pyproject_overrides(tmp_path: Path) -> None:
    assert load_config(tmp_path) == TadasuConfig()

    (tmp_path / "pyproject.toml").write_text(
        '[tool.tadasu]\n'
        'timeout_ms = 5000\n'
        'cache_dir = ".custom_cache"\n'
        'roots = ["src", "shared"]\n',
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    assert cfg.timeout_ms == 5000
    assert cfg.cache_dir == Path(".custom_cache")
    assert cfg.roots == (tmp_path / "src", tmp_path / "shared")

    (tmp_path / "pyproject.toml").write_text(
        "[tool.tadasu]\ntimeout_ms = -1\n",
        encoding="utf-8",
    )
    with pytest.raises(OperationalError):
        load_config(tmp_path)


def test_discovery_patterns_and_explicit_paths(tmp_path: Path) -> None:
    (tmp_path / "laws").mkdir()
    f1 = tmp_path / "laws" / "pricing.py"
    f1.write_text("def law_p(x: int) -> None: assert x == x\n", encoding="utf-8")

    (tmp_path / "auth").mkdir()
    f2 = tmp_path / "auth" / "token_laws.py"
    f2.write_text("def law_t(x: int) -> None: assert x == x\n", encoding="utf-8")

    (tmp_path / "docs").mkdir()
    doc_law = tmp_path / "docs" / "example_laws.py"
    doc_law.write_text("def law_doc(x: int) -> None: assert x == x\n", encoding="utf-8")

    custom = tmp_path / "custom_checks.py"
    custom.write_text("def law_custom(x: int) -> None: assert x == x\n", encoding="utf-8")

    # Default scan excludes docs/ and non-matching custom_checks.py
    assert discover_law_files([], tmp_path) == sorted([f1, f2])

    # Explicit directory allows scanning excluded dir like docs/
    assert discover_law_files([Path("docs")], tmp_path) == [doc_law]

    # Explicit file path is accepted directly
    assert discover_law_files([Path("custom_checks.py")], tmp_path) == [custom]

    # Nonexistent path raises OperationalError
    with pytest.raises(OperationalError):
        discover_law_files([Path("missing.py")], tmp_path)


def test_relative_imports_src_layout_and_reexports(tmp_path: Path) -> None:
    src_pkg = tmp_path / "src" / "acme"
    sub = src_pkg / "sub"
    sub.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text(
        "from .core import base_fee\n",
        encoding="utf-8",
    )
    (src_pkg / "core.py").write_text(
        "BASE = 10\n"
        "def base_fee(x: int) -> int:\n"
        "    return x + BASE\n",
        encoding="utf-8",
    )
    (sub / "__init__.py").write_text("", encoding="utf-8")
    (sub / "rules.py").write_text(
        "from .. import base_fee\n"
        "from ..core import BASE\n"
        "def extra_fee(x: int) -> int:\n"
        "    return base_fee(x) + BASE\n",
        encoding="utf-8",
    )
    law_file = sub / "laws.py"
    law_file.write_text(
        "from . import rules\n"
        "import acme.core\n\n"
        "def law_src_rel(x: int) -> None:\n"
        "    assert rules.extra_fee(x) >= acme.core.base_fee(x)\n",
        encoding="utf-8",
    )

    resolver = ProjectResolver([tmp_path])
    law_item = discover_laws_in_file(law_file, tmp_path)[0]
    sliced = resolver.collect_law_slice(law_item)
    names = [(s.name, s.kind, s.module_name) for s in sliced.dependencies]
    assert ("BASE", SymbolKind.CONSTANT, "acme.core") in names
    assert ("base_fee", SymbolKind.FUNCTION, "acme.core") in names
    assert ("extra_fee", SymbolKind.FUNCTION, "acme.sub.rules") in names
    assert names.index(("BASE", SymbolKind.CONSTANT, "acme.core")) < names.index(
        ("base_fee", SymbolKind.FUNCTION, "acme.core")
    )
    assert names.index(("base_fee", SymbolKind.FUNCTION, "acme.core")) < names.index(
        ("extra_fee", SymbolKind.FUNCTION, "acme.sub.rules")
    )


def test_type_annotation_and_default_dependencies_in_topological_order(tmp_path: Path) -> None:
    (tmp_path / "domain.py").write_text(
        "from dataclasses import dataclass\n"
        "from enum import Enum\n"
        "from typing import Final, Literal, NamedTuple\n\n"
        "DEFAULT_HI: Final[int] = 100\n"
        "DEFAULT_LO = 0\n\n"
        "class Tier(Enum):\n"
        "    FREE = 'free'\n"
        "    PRO = 'pro'\n\n"
        "class Pair(NamedTuple):\n"
        "    lo: int = DEFAULT_LO\n"
        "    hi: int = DEFAULT_HI\n\n"
        "@dataclass(frozen=True)\n"
        "class Quote:\n"
        "    tier: Tier\n"
        "    bounds: Pair\n"
        "    status: Literal['ok', 'err'] = 'ok'\n",
        encoding="utf-8",
    )
    (tmp_path / "helpers.py").write_text(
        "from domain import Quote, Tier\n\n"
        "DEFAULT_TIER = Tier.FREE\n\n"
        "def is_pro(q: Quote, fallback: Tier = DEFAULT_TIER) -> bool:\n"
        "    return q.tier == Tier.PRO or fallback == Tier.PRO\n",
        encoding="utf-8",
    )
    law_file = tmp_path / "laws.py"
    law_file.write_text(
        "from tadasu import law, require\n"
        "from domain import Pair, Quote\n"
        "from helpers import is_pro\n\n"
        "@law\n"
        "def check_quote_annotations(q: Quote) -> None:\n"
        "    local_pair: Pair = q.bounds\n"
        "    require(local_pair.lo <= local_pair.hi)\n"
        "    assert is_pro(q) or not is_pro(q)\n",
        encoding="utf-8",
    )

    resolver = ProjectResolver([tmp_path])
    law_item = discover_laws_in_file(law_file, tmp_path)[0]
    sliced = resolver.collect_law_slice(law_item)
    ordered = [(s.name, s.kind) for s in sliced.dependencies]

    assert ("DEFAULT_LO", SymbolKind.CONSTANT) in ordered
    assert ("DEFAULT_HI", SymbolKind.CONSTANT) in ordered
    assert ("Pair", SymbolKind.CLASS) in ordered
    assert ("Tier", SymbolKind.CLASS) in ordered
    assert ("Quote", SymbolKind.CLASS) in ordered
    assert ("DEFAULT_TIER", SymbolKind.CONSTANT) in ordered
    assert ("is_pro", SymbolKind.FUNCTION) in ordered

    # Topological order: dependencies strictly precede dependents
    assert ordered.index(("DEFAULT_LO", SymbolKind.CONSTANT)) < ordered.index(("Pair", SymbolKind.CLASS))
    assert ordered.index(("DEFAULT_HI", SymbolKind.CONSTANT)) < ordered.index(("Pair", SymbolKind.CLASS))
    assert ordered.index(("Pair", SymbolKind.CLASS)) < ordered.index(("Quote", SymbolKind.CLASS))
    assert ordered.index(("Tier", SymbolKind.CLASS)) < ordered.index(("Quote", SymbolKind.CLASS))
    assert ordered.index(("Tier", SymbolKind.CLASS)) < ordered.index(("DEFAULT_TIER", SymbolKind.CONSTANT))
    assert ordered.index(("Quote", SymbolKind.CLASS)) < ordered.index(("is_pro", SymbolKind.FUNCTION))
    assert ordered.index(("DEFAULT_TIER", SymbolKind.CONSTANT)) < ordered.index(("is_pro", SymbolKind.FUNCTION))


def test_resolver_unsupported_constructs_and_operational_errors(tmp_path: Path) -> None:
    (tmp_path / "bad_features.py").write_text(
        "MUT_LIST = [1, 2]\n"
        "COUNT = 0\n"
        "COUNT += 1\n"
        "SHARED = 1\n\n"
        "async def async_helper(x: int) -> int:\n"
        "    return x\n\n"
        "def uses_global(x: int) -> int:\n"
        "    global SHARED\n"
        "    return x + SHARED\n\n"
        "def uses_nonlocal(x: int) -> int:\n"
        "    y = x\n"
        "    def inner() -> int:\n"
        "        nonlocal y\n"
        "        return y\n"
        "    return inner()\n\n"
        "def uses_mut_list() -> int:\n"
        "    return len(MUT_LIST)\n\n"
        "def uses_aug_global() -> int:\n"
        "    return COUNT\n\n"
        "def mutual_a(n: int) -> int:\n"
        "    return mutual_b(n - 1) if n > 0 else 0\n\n"
        "def mutual_b(n: int) -> int:\n"
        "    return mutual_a(n - 1) if n > 0 else 0\n",
        encoding="utf-8",
    )
    law_file = tmp_path / "laws.py"
    law_file.write_text(
        "from bad_features import (\n"
        "    async_helper,\n"
        "    mutual_a,\n"
        "    uses_aug_global,\n"
        "    uses_global,\n"
        "    uses_mut_list,\n"
        "    uses_nonlocal,\n"
        ")\n\n"
        "async def law_async(x: int) -> None: assert x == x\n"
        "def law_call_async(x: int) -> None: assert async_helper(x) == x\n"
        "def law_global(x: int) -> None: assert uses_global(x) == x\n"
        "def law_nonlocal(x: int) -> None: assert uses_nonlocal(x) == x\n"
        "def law_mut_list() -> None: assert uses_mut_list() == 2\n"
        "def law_aug_global() -> None: assert uses_aug_global() == 1\n"
        "def law_mutual(n: int) -> None: assert mutual_a(n) == 0\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    laws = {l.func_name: l for l in discover_laws_in_file(law_file, tmp_path)}

    for name in (
        "law_async",
        "law_call_async",
        "law_global",
        "law_nonlocal",
        "law_mut_list",
        "law_aug_global",
    ):
        with pytest.raises(UnsupportedFeatureError):
            resolver.collect_law_slice(laws[name])

    with pytest.raises(UnsupportedFeatureError, match="mutual_a -> mutual_b -> mutual_a"):
        resolver.collect_law_slice(laws["law_mutual"])

    # Syntax error -> OperationalError
    syntax_bad = tmp_path / "syntax_bad_laws.py"
    syntax_bad.write_text("def law_broken(:\n", encoding="utf-8")
    with pytest.raises(OperationalError):
        discover_laws_in_file(syntax_bad, tmp_path)

    # Missing project import -> OperationalError
    missing_imp = tmp_path / "missing_imp_laws.py"
    missing_imp.write_text(
        "from nonexistent_mod import helper\n"
        "def law_missing(x: int) -> None: assert helper(x) == x\n",
        encoding="utf-8",
    )
    resolver_m = ProjectResolver([tmp_path])
    law_m = discover_laws_in_file(missing_imp, tmp_path)[0]
    with pytest.raises(OperationalError):
        resolver_m.collect_law_slice(law_m)

    # Disallowed stdlib import when reachable -> UnsupportedFeatureError
    disallowed_stdlib = tmp_path / "stdlib_bad_laws.py"
    disallowed_stdlib.write_text(
        "from math import sqrt\n"
        "def law_sqrt(x: int) -> None: assert sqrt(x) >= 0\n",
        encoding="utf-8",
    )
    law_s = discover_laws_in_file(disallowed_stdlib, tmp_path)[0]
    with pytest.raises(UnsupportedFeatureError):
        resolver_m.collect_law_slice(law_s)

    # Conditional module global assignment -> UnsupportedFeatureError
    cond_mod = tmp_path / "cond_mod.py"
    cond_mod.write_text(
        "FLAG = True\n"
        "if FLAG:\n"
        "    DYN = 1\n"
        "else:\n"
        "    DYN = 2\n"
        "def get_dyn() -> int:\n"
        "    return DYN\n",
        encoding="utf-8",
    )
    cond_law = tmp_path / "cond_laws.py"
    cond_law.write_text(
        "from cond_mod import get_dyn\n"
        "def law_cond() -> None: assert get_dyn() > 0\n",
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedFeatureError):
        ProjectResolver([tmp_path]).collect_law_slice(discover_laws_in_file(cond_law, tmp_path)[0])


def test_resolve_name_and_attribute_for_allowed_stdlib_types(tmp_path: Path) -> None:
    import ast as py_ast

    mod = tmp_path / "types_mod.py"
    mod.write_text(
        "import enum\n"
        "from dataclasses import dataclass\n"
        "from typing import Literal, Optional, Union\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    dc_sym = resolver.resolve_name(mod, "dataclass")
    lit_sym = resolver.resolve_name(mod, "Literal")
    opt_sym = resolver.resolve_name(mod, "Union")
    enum_sym = resolver.resolve_attribute(mod, py_ast.Name(id="enum"), "Enum")

    assert dc_sym is not None and dc_sym.kind == SymbolKind.STDLIB_TYPE
    assert lit_sym is not None and lit_sym.kind == SymbolKind.STDLIB_TYPE
    assert enum_sym is not None and enum_sym.kind == SymbolKind.STDLIB_TYPE
    assert opt_sym is None


def test_init_submodule_reexports_resolve_cleanly(tmp_path: Path) -> None:
    import ast as py_ast

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from . import submod\n"
        "from . import submod as alias_sub\n",
        encoding="utf-8",
    )
    (pkg / "submod.py").write_text(
        "STEP = 5\n"
        "def fn(x: int) -> int:\n"
        "    return x + STEP\n",
        encoding="utf-8",
    )
    law_file = tmp_path / "reexport_laws.py"
    law_file.write_text(
        "from pkg import submod, alias_sub\n"
        "import pkg\n\n"
        "def law_via_from(x: int) -> None:\n"
        "    assert submod.fn(x) == alias_sub.fn(x)\n\n"
        "def law_via_pkg_attr(x: int) -> None:\n"
        "    assert pkg.submod.fn(x) == pkg.alias_sub.fn(x)\n",
        encoding="utf-8",
    )

    resolver = ProjectResolver([tmp_path])
    # Direct resolver queries must not trigger circular import errors
    assert resolver.resolve_name(law_file, "submod") is None
    sym1 = resolver.resolve_attribute(law_file, py_ast.Name(id="submod"), "fn")
    sym2 = resolver.resolve_attribute(
        law_file,
        py_ast.Attribute(value=py_ast.Name(id="pkg"), attr="submod"),
        "fn",
    )
    assert sym1 is not None and sym1.name == "fn" and sym1.module_name == "pkg.submod"
    assert sym2 is not None and sym2.name == "fn" and sym2.module_name == "pkg.submod"

    laws = discover_laws_in_file(law_file, tmp_path)
    for item in laws:
        sliced = resolver.collect_law_slice(item)
        assert [(s.name, s.kind, s.module_name) for s in sliced.dependencies] == [
            ("STEP", SymbolKind.CONSTANT, "pkg.submod"),
            ("fn", SymbolKind.FUNCTION, "pkg.submod"),
        ]


def test_wildcard_imports_rejected_with_diagnostic_span(tmp_path: Path) -> None:
    (tmp_path / "helper.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    law_direct = tmp_path / "wild_direct_laws.py"
    law_direct.write_text(
        "from helper import *\n"
        "def law_wild(x: int) -> None:\n"
        "    assert inc(x) > x\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    with pytest.raises(UnsupportedFeatureError) as exc1:
        resolver.collect_law_slice(discover_laws_in_file(law_direct, tmp_path)[0])
    assert exc1.value.diagnostic.span.line == 1

    (tmp_path / "svc.py").write_text(
        "from helper import *\n"
        "def run(x: int) -> int:\n"
        "    return inc(x)\n",
        encoding="utf-8",
    )
    law_trans = tmp_path / "wild_trans_laws.py"
    law_trans.write_text(
        "from svc import run\n"
        "def law_trans(x: int) -> None:\n"
        "    assert run(x) > x\n",
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedFeatureError) as exc2:
        resolver.collect_law_slice(discover_laws_in_file(law_trans, tmp_path)[0])
    assert exc2.value.diagnostic.span.line == 1


def test_nested_def_lambda_and_local_imports_rejected(tmp_path: Path) -> None:
    law_file = tmp_path / "nested_laws.py"
    law_file.write_text(
        "def law_nested_def(x: int) -> None:\n"
        "    def inner(n: int) -> int:\n"
        "        return 0 if n <= 0 else inner(n - 1)\n"
        "    assert inner(x) == 0\n\n"
        "def law_lambda(x: int) -> None:\n"
        "    f = lambda v: v + 1\n"
        "    assert f(x) > x\n\n"
        "def law_local_import(x: int) -> None:\n"
        "    import math\n"
        "    assert x == x\n\n"
        "def law_local_from_import(x: int) -> None:\n"
        "    from tadasu import require\n"
        "    assert x == x\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    laws = {item.func_name: item for item in discover_laws_in_file(law_file, tmp_path)}

    with pytest.raises(UnsupportedFeatureError) as exc_def:
        resolver.collect_law_slice(laws["law_nested_def"])
    assert exc_def.value.diagnostic.span.line == 2

    with pytest.raises(UnsupportedFeatureError) as exc_lam:
        resolver.collect_law_slice(laws["law_lambda"])
    assert exc_lam.value.diagnostic.span.line == 7

    with pytest.raises(UnsupportedFeatureError) as exc_imp:
        resolver.collect_law_slice(laws["law_local_import"])
    assert exc_imp.value.diagnostic.span.line == 11

    with pytest.raises(UnsupportedFeatureError) as exc_from:
        resolver.collect_law_slice(laws["law_local_from_import"])
    assert exc_from.value.diagnostic.span.line == 15


def test_missing_submodule_in_dotted_import_raises_operational_error(tmp_path: Path) -> None:
    import ast as py_ast

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    law_dotted = tmp_path / "dotted_missing_laws.py"
    law_dotted.write_text(
        "import pkg.missing\n"
        "def law_access(x: int) -> None:\n"
        "    assert pkg.missing.fn(x) == x\n"
        "def law_unused(x: int) -> None:\n"
        "    assert x == x\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    with pytest.raises(OperationalError):
        resolver.resolve_attribute(
            law_dotted,
            py_ast.Attribute(value=py_ast.Name(id="pkg"), attr="missing"),
            "fn",
        )
    for item in discover_laws_in_file(law_dotted, tmp_path):
        with pytest.raises(OperationalError):
            resolver.collect_law_slice(item)

    law_pkg_attr = tmp_path / "pkg_attr_missing_laws.py"
    law_pkg_attr.write_text(
        "import pkg\n"
        "def law_attr_missing(x: int) -> None:\n"
        "    assert pkg.missing.fn(x) == x\n",
        encoding="utf-8",
    )
    with pytest.raises(OperationalError):
        resolver.collect_law_slice(discover_laws_in_file(law_pkg_attr, tmp_path)[0])


def test_resolver_rejects_module_level_control_flow_and_walrus_rebindings(
    tmp_path: Path,
) -> None:
    cases = {
        "for_rebind": "RATE = 10\nfor RATE in [1, 2]:\n    pass\n",
        "with_rebind": "RATE = 10\nwith ctx() as RATE:\n    pass\n",
        "except_rebind": "RATE = 10\ntry:\n    pass\nexcept Exception as RATE:\n    pass\n",
        "walrus_if_rebind": "RATE = 10\nif (RATE := 20):\n    pass\n",
        "match_as_rebind": "RATE = 10\nmatch 1:\n    case RATE:\n        pass\n",
        "match_star_rebind": "RATE = 10\nmatch [1, 2]:\n    case [_, *RATE]:\n        pass\n",
        "match_map_rebind": "RATE = 10\nmatch {'a': 1}:\n    case {'a': _, **RATE}:\n        pass\n",
    }
    for name, prefix in cases.items():
        mod_path = tmp_path / f"mod_{name}.py"
        mod_path.write_text(
            f"{prefix}\n"
            "def use_rate(x: int) -> int:\n"
            "    return x + RATE\n",
            encoding="utf-8",
        )
        law_path = tmp_path / f"laws_{name}.py"
        law_path.write_text(
            f"from mod_{name} import use_rate\n"
            "def law_check(x: int) -> None:\n"
            "    assert use_rate(x) >= x\n",
            encoding="utf-8",
        )
        resolver = ProjectResolver([tmp_path])
        law_item = discover_laws_in_file(law_path, tmp_path)[0]
        with pytest.raises(UnsupportedFeatureError):
            resolver.collect_law_slice(law_item)

    # A walrus binding inside a function body is local and must not taint module RATE
    ok_mod = tmp_path / "mod_local_walrus_ok.py"
    ok_mod.write_text(
        "RATE = 10\n\n"
        "def other(x: int) -> int:\n"
        "    if (RATE := x) > 0:\n"
        "        return RATE\n"
        "    return 0\n\n"
        "def use_rate(x: int) -> int:\n"
        "    return x + RATE\n",
        encoding="utf-8",
    )
    ok_law = tmp_path / "laws_local_walrus_ok.py"
    ok_law.write_text(
        "from mod_local_walrus_ok import use_rate\n"
        "def law_ok(x: int) -> None:\n"
        "    assert use_rate(x) == x + 10\n",
        encoding="utf-8",
    )
    resolver_ok = ProjectResolver([tmp_path])
    sliced = resolver_ok.collect_law_slice(discover_laws_in_file(ok_law, tmp_path)[0])
    assert ("RATE", SymbolKind.CONSTANT) in [(s.name, s.kind) for s in sliced.dependencies]
