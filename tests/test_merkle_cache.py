"""Tests for transitive Merkle AST hashing and persistent verdict cache."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from tadasu.discovery import discover_laws_in_file
from tadasu.merkle import CACHE_SCHEMA_VERSION, VerdictCache, canonicalize_ast, compute_slice_merkle_key
from tadasu.models import Diagnostic, FailureDetail, FailureKind, LawResult, SourceSpan, Verdict
from tadasu.resolver import ProjectResolver


def _key_for(
    tmp_path: Path,
    *,
    tool_version: str = "0.1.0",
    z3_version: str = "4.13.0",
    timeout_ms: int = 2000,
) -> str:
    resolver = ProjectResolver([tmp_path])
    law_item = discover_laws_in_file(tmp_path / "laws.py", tmp_path)[0]
    sliced = resolver.collect_law_slice(law_item)
    return compute_slice_merkle_key(
        sliced,
        tool_version=tool_version,
        z3_version=z3_version,
        timeout_ms=timeout_ms,
    )


def test_merkle_ignores_comments_docstrings_and_unrelated_functions(tmp_path: Path) -> None:
    (tmp_path / "util.py").write_text(
        "LIMIT = 10\ndef f(x: int) -> int:\n    return x + LIMIT\ndef unused() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from util import f\ndef law_a(x: int) -> None:\n    assert f(x) > x\n",
        encoding="utf-8",
    )
    k1 = _key_for(tmp_path)

    # Add docstrings, comments, blank lines, and edit `unused()` -> digest MUST NOT change
    (tmp_path / "util.py").write_text(
        "# header comment\nLIMIT = 10\n\ndef f(x: int) -> int:\n    \"\"\"Docstring.\"\"\"\n    return x + LIMIT\n\ndef unused() -> int:\n    return 99999\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "# law file comment\n\n\nfrom util import f\n\n\ndef law_a(x: int) -> None:\n    \"\"\"Law docstring.\"\"\"\n    assert f(x) > x  # inline comment\n",
        encoding="utf-8",
    )
    assert _key_for(tmp_path) == k1

    # Change transitive constant LIMIT -> digest MUST change
    (tmp_path / "util.py").write_text(
        "LIMIT = 11\ndef f(x: int) -> int:\n    return x + LIMIT\n",
        encoding="utf-8",
    )
    assert _key_for(tmp_path) != k1


def test_merkle_invalidates_on_transitive_helper_and_type_changes(tmp_path: Path) -> None:
    (tmp_path / "types_mod.py").write_text(
        "from dataclasses import dataclass\n\n@dataclass\nclass Point:\n    x: int\n    y: int\n",
        encoding="utf-8",
    )
    (tmp_path / "helpers.py").write_text(
        "from types_mod import Point\n\ndef sum_point(p: Point) -> int:\n    return p.x + p.y\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from helpers import sum_point\nfrom types_mod import Point\n\ndef law_pt(p: Point) -> None:\n    assert sum_point(p) == p.x + p.y\n",
        encoding="utf-8",
    )
    k1 = _key_for(tmp_path)

    # Change transitive helper implementation
    (tmp_path / "helpers.py").write_text(
        "from types_mod import Point\n\ndef sum_point(p: Point) -> int:\n    return p.x + p.y + 0\n",
        encoding="utf-8",
    )
    k2 = _key_for(tmp_path)
    assert k2 != k1

    # Change transitive dataclass definition
    (tmp_path / "types_mod.py").write_text(
        "from dataclasses import dataclass\n\n@dataclass\nclass Point:\n    x: int\n    y: int\n    z: int = 0\n",
        encoding="utf-8",
    )
    k3 = _key_for(tmp_path)
    assert k3 != k2


def test_merkle_distinguishes_bool_and_int_literals(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "def law_lit() -> None:\n    x = 1\n    assert x == 1\n",
        encoding="utf-8",
    )
    k_int = _key_for(tmp_path)

    (tmp_path / "laws.py").write_text(
        "def law_lit() -> None:\n    x = True\n    assert x == 1\n",
        encoding="utf-8",
    )
    k_bool = _key_for(tmp_path)
    assert k_int != k_bool

    (tmp_path / "laws.py").write_text(
        "def law_lit() -> None:\n    x = 0\n    assert x == 0\n",
        encoding="utf-8",
    )
    k_zero = _key_for(tmp_path)
    (tmp_path / "laws.py").write_text(
        "def law_lit() -> None:\n    x = False\n    assert x == 0\n",
        encoding="utf-8",
    )
    k_false = _key_for(tmp_path)
    assert k_zero != k_false


def test_canonicalize_docstring_only_and_string_value_positions() -> None:
    # Docstring-only functions with different docstrings should canonicalize identically
    fn_doc1 = ast.parse('def f():\n    """First doc."""\n')
    fn_doc2 = ast.parse('def f():\n    """Second doc."""\n')
    fn_pass = ast.parse("def f():\n    pass\n")
    fn_doc_and_pass = ast.parse('def f():\n    """Doc."""\n    pass\n')
    assert canonicalize_ast(fn_doc1) == canonicalize_ast(fn_doc2)
    assert canonicalize_ast(fn_doc1) == canonicalize_ast(fn_pass)
    assert canonicalize_ast(fn_doc1) == canonicalize_ast(fn_doc_and_pass)

    # Docstring-only class should also be consistent
    cls_doc1 = ast.parse('class C:\n    """Doc A."""\n')
    cls_pass = ast.parse("class C:\n    pass\n")
    assert canonicalize_ast(cls_doc1) == canonicalize_ast(cls_pass)

    # String literals in value positions MUST NOT be stripped
    ret_open = ast.parse('def f() -> str:\n    return "open"\n')
    ret_closed = ast.parse('def f() -> str:\n    return "closed"\n')
    assert canonicalize_ast(ret_open) != canonicalize_ast(ret_closed)

    assign_open = ast.parse('X = "open"\n')
    assign_closed = ast.parse('X = "closed"\n')
    assert canonicalize_ast(assign_open) != canonicalize_ast(assign_closed)


def test_merkle_sensitive_to_versions_and_timeout(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "def law_a(x: int) -> None:\n    assert x == x\n",
        encoding="utf-8",
    )
    base = _key_for(tmp_path, tool_version="0.1.0", z3_version="4.13.0", timeout_ms=2000)
    diff_tool = _key_for(tmp_path, tool_version="0.1.1", z3_version="4.13.0", timeout_ms=2000)
    diff_z3 = _key_for(tmp_path, tool_version="0.1.0", z3_version="4.13.1", timeout_ms=2000)
    diff_timeout = _key_for(tmp_path, tool_version="0.1.0", z3_version="4.13.0", timeout_ms=5000)

    assert len({base, diff_tool, diff_z3, diff_timeout}) == 4


def test_merkle_detects_swapped_import_aliases_with_transitive_dep(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text(
        "def f(x: int) -> int:\n    return x\n\ndef g(x: int) -> int:\n    return f(x) + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from mod import f as a, g as b\n\ndef law_order(x: int) -> None:\n    assert a(x) < b(x)\n",
        encoding="utf-8",
    )
    k1 = _key_for(tmp_path)

    (tmp_path / "laws.py").write_text(
        "from mod import f as b, g as a\n\ndef law_order(x: int) -> None:\n    assert a(x) < b(x)\n",
        encoding="utf-8",
    )
    k2 = _key_for(tmp_path)
    assert k1 != k2


def test_merkle_detects_import_target_switch_even_for_identical_bodies(tmp_path: Path) -> None:
    (tmp_path / "mod_a.py").write_text(
        "def f(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "mod_b.py").write_text(
        "def f(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from mod_a import f\n\ndef law_switch(x: int) -> None:\n    assert f(x) > x\n",
        encoding="utf-8",
    )
    k_a = _key_for(tmp_path)

    (tmp_path / "laws.py").write_text(
        "from mod_b import f\n\ndef law_switch(x: int) -> None:\n    assert f(x) > x\n",
        encoding="utf-8",
    )
    k_b = _key_for(tmp_path)
    assert k_a != k_b


def test_merkle_invalidates_on_transitive_enum_member_change(tmp_path: Path) -> None:
    (tmp_path / "enums_mod.py").write_text(
        "from enum import IntEnum\n\nclass Status(IntEnum):\n    OK = 1\n    ERR = 2\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from enums_mod import Status\n\ndef law_enum(s: Status) -> None:\n    assert s == Status.OK or s == Status.ERR\n",
        encoding="utf-8",
    )
    k1 = _key_for(tmp_path)

    (tmp_path / "enums_mod.py").write_text(
        "from enum import IntEnum\n\nclass Status(IntEnum):\n    OK = 1\n    ERR = 3\n",
        encoding="utf-8",
    )
    k2 = _key_for(tmp_path)
    assert k1 != k2


def test_merkle_ignores_unused_imports_in_dependencies(tmp_path: Path) -> None:
    (tmp_path / "util.py").write_text(
        "def f(x: int) -> int:\n    return x + 1\n\ndef unused() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from util import f\n\ndef law_a(x: int) -> None:\n    assert f(x) > x\n",
        encoding="utf-8",
    )
    k1 = _key_for(tmp_path)

    # Add an unused import (or one used only by `unused()`) -> digest MUST NOT change
    (tmp_path / "util.py").write_text(
        "import sqlite3\n\ndef f(x: int) -> int:\n    return x + 1\n\ndef unused() -> int:\n    return 0 if sqlite3 else 1\n",
        encoding="utf-8",
    )
    assert _key_for(tmp_path) == k1


def test_cache_roundtrip_all_persistable_verdicts_and_skips_unknown(tmp_path: Path) -> None:
    cache = VerdictCache(tmp_path / ".tadasu_cache")

    proved = LawResult("laws.py::law_p", "laws.py", 10, Verdict.PROVED, False, 35.0)
    cache.put("aa111111", proved)
    hit_p = cache.get("aa111111", "renamed.py::law_p", "renamed.py", 42)
    assert hit_p == LawResult("renamed.py::law_p", "renamed.py", 42, Verdict.PROVED, True, 35.0)

    falsified = LawResult(
        "laws.py::law_f",
        "laws.py",
        20,
        Verdict.FALSIFIED,
        False,
        12.5,
        failure=FailureDetail(
            kind=FailureKind.ASSERTION_FAILED,
            span=SourceSpan("laws.py", 22, 4),
            expression="x > 0",
            message="must be positive",
            counterexample={"x": "-1"},
        ),
    )
    cache.put("bb222222", falsified)
    hit_f = cache.get("bb222222", "laws.py::law_f", "laws.py", 25)
    assert hit_f is not None
    assert hit_f.cached is True
    assert hit_f.line == 25
    assert hit_f.status == Verdict.FALSIFIED
    assert hit_f.failure == falsified.failure
    assert hit_f.failure is not None and hit_f.failure.span.col == 4

    vacuous = LawResult(
        "laws.py::law_v",
        "laws.py",
        30,
        Verdict.VACUOUS,
        False,
        8.0,
        diagnostic=Diagnostic("Preconditions are unsatisfiable", SourceSpan("laws.py", 31, 4)),
    )
    cache.put("cc333333", vacuous)
    hit_v = cache.get("cc333333", "laws.py::law_v", "laws.py", 30)
    assert hit_v is not None
    assert hit_v.cached is True
    assert hit_v.status == Verdict.VACUOUS
    assert hit_v.diagnostic == vacuous.diagnostic

    unsupported = LawResult(
        "laws.py::law_u",
        "laws.py",
        40,
        Verdict.UNSUPPORTED,
        False,
        1.5,
        diagnostic=Diagnostic("while loops are not supported", SourceSpan("laws.py", 41, 8)),
    )
    cache.put("dd444444", unsupported)
    hit_u = cache.get("dd444444", "laws.py::law_u", "laws.py", 40)
    assert hit_u is not None
    assert hit_u.cached is True
    assert hit_u.status == Verdict.UNSUPPORTED
    assert hit_u.diagnostic == unsupported.diagnostic

    unknown = LawResult(
        "laws.py::law_unk",
        "laws.py",
        50,
        Verdict.UNKNOWN,
        False,
        2000.0,
        diagnostic=Diagnostic("timeout", SourceSpan("laws.py", 50, 0)),
    )
    cache.put("ee555555", unknown)
    assert cache.get("ee555555", "laws.py::law_unk", "laws.py", 50) is None

    # Shard layout check: cache_dir / v{CACHE_SCHEMA_VERSION} / key[:2] / {key}.json
    assert (tmp_path / ".tadasu_cache" / f"v{CACHE_SCHEMA_VERSION}" / "aa" / "aa111111.json").is_file()

    assert cache.clear() == 4
    assert cache.clear() == 0
    assert cache.get("aa111111", "laws.py::law_p", "laws.py", 10) is None


def test_cache_disabled_mode_is_noop(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".tadasu_cache"
    disabled = VerdictCache(cache_dir, enabled=False)
    res = LawResult("laws.py::law_x", "laws.py", 1, Verdict.PROVED, False, 5.0)
    disabled.put("ff666666", res)
    assert not cache_dir.exists()
    assert disabled.get("ff666666", "laws.py::law_x", "laws.py", 1) is None

    # Even if an entry exists in an enabled cache, disabled cache returns None
    enabled = VerdictCache(cache_dir, enabled=True)
    enabled.put("ff666666", res)
    assert disabled.get("ff666666", "laws.py::law_x", "laws.py", 1) is None


def test_cache_handles_corrupted_or_mismatched_json_gracefully(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".tadasu_cache"
    cache = VerdictCache(cache_dir)
    shard = cache_dir / f"v{CACHE_SCHEMA_VERSION}" / "ab"
    shard.mkdir(parents=True)

    # Corrupt JSON syntax
    (shard / "ab123456.json").write_text("{not valid json", encoding="utf-8")
    assert cache.get("ab123456", "laws.py::law_a", "laws.py", 1) is None

    # Valid JSON but invalid schema / payload
    (shard / "ab654321.json").write_text(
        json.dumps({"schema_version": "999", "status": "PROVED", "duration_ms": 1.0}),
        encoding="utf-8",
    )
    assert cache.get("ab654321", "laws.py::law_b", "laws.py", 1) is None

    # Valid JSON with unknown Verdict
    (shard / "ab999999.json").write_text(
        json.dumps({"schema_version": CACHE_SCHEMA_VERSION, "status": "BOGUS", "duration_ms": 1.0}),
        encoding="utf-8",
    )
    assert cache.get("ab999999", "laws.py::law_c", "laws.py", 1) is None


def test_cache_rejects_unsafe_keys(tmp_path: Path) -> None:
    cache = VerdictCache(tmp_path / ".tadasu_cache")
    res = LawResult("laws.py::law_x", "laws.py", 1, Verdict.PROVED, False, 5.0)
    with pytest.raises(ValueError):
        cache.put("../escape", res)
    with pytest.raises(ValueError):
        cache.get("a", "laws.py::law_x", "laws.py", 1)


def test_merkle_module_does_not_import_z3() -> None:
    merkle_path = Path(__file__).resolve().parent.parent / "src" / "tadasu" / "merkle.py"
    tree = ast.parse(merkle_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "z3" and not alias.name.startswith("z3.")
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert node.module != "z3" and not node.module.startswith("z3.")
