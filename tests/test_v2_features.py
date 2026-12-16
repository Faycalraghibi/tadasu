"""Optional/None, tuples, match, bounded loops, record methods, Enum attributes,
assert reachability, the bounded UNKNOWN fallback, and display-path consistency.

Fixture laws encode their expected verdict in the name (``law_p_*`` PROVED,
``law_f_*`` FALSIFIED, ``law_v_*`` VACUOUS, ``law_u_*`` UNSUPPORTED). Every
FALSIFIED counterexample is replayed against real Python to prove it is genuine.
"""

from __future__ import annotations

import importlib
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
import z3

from tadasu import AssumptionRejected, Verdict, check_paths
from tadasu.discovery import discover_laws_in_file
from tadasu.lowering import lower_law
from tadasu.merkle import compute_slice_merkle_key
from tadasu.resolver import ProjectResolver
from tadasu.solver import verify_lowered_law

FIXTURES = Path(__file__).parent / "fixtures"
_EXPECTED = {
    "p": Verdict.PROVED,
    "f": Verdict.FALSIFIED,
    "v": Verdict.VACUOUS,
    "u": Verdict.UNSUPPORTED,
}


def _replay_must_fail(pkg: str, law_name: str, counterexample: dict[str, str]) -> None:
    laws = importlib.import_module(f"{pkg}.laws")
    core = importlib.import_module(f"{pkg}.core")
    args = {k: eval(v, dict(vars(core))) for k, v in counterexample.items()}  # noqa: S307
    try:
        getattr(laws, law_name)(**args)
    except AssumptionRejected:
        pytest.fail(f"{law_name}: counterexample {counterexample} violates a require()")
    except Exception:  # assert/TypeError/AttributeError/...: a genuine failure
        return
    pytest.fail(f"{law_name}: counterexample {counterexample} does not fail in Python")


@pytest.mark.parametrize("pkg", ["shop", "edge"])
def test_fixture_laws_match_expected_verdicts_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pkg: str
) -> None:
    shutil.copytree(FIXTURES / pkg, tmp_path / pkg)
    report = check_paths([tmp_path / pkg / "laws.py"], base_dir=tmp_path, use_cache=False)

    monkeypatch.syspath_prepend(str(tmp_path))
    for mod in (f"{pkg}", f"{pkg}.core", f"{pkg}.laws"):
        sys.modules.pop(mod, None)

    assert report.results
    for result in report.results:
        law_name = result.law_id.split("::")[1]
        expected = _EXPECTED[law_name.split("_")[1]]
        detail = result.diagnostic.message if result.diagnostic else result.failure
        assert result.status == expected, f"{law_name}: {result.status} ({detail})"
        if result.status == Verdict.FALSIFIED:
            assert result.failure is not None
            _replay_must_fail(pkg, law_name, result.failure.counterexample)


def test_unreachable_assert_spans_point_at_the_dead_assert(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "from tadasu import require\n\n"
        "def law_dead(x: int) -> None:\n"
        "    require(x > 0)\n"
        "    if x < 0:\n"
        "        assert x == 1\n"
        "    assert x > 0\n\n"
        "def law_live(x: int) -> None:\n"
        "    if x < 0:\n"
        "        assert x < 1\n",
        encoding="utf-8",
    )
    dead, live = check_paths(base_dir=tmp_path, use_cache=False).results
    assert dead.status == Verdict.VACUOUS
    assert dead.diagnostic is not None
    assert dead.diagnostic.span.line == 6
    assert "unreachable" in dead.diagnostic.message
    assert live.status == Verdict.PROVED


def test_bounded_fallback_turns_unknown_into_falsified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "laws.py").write_text(
        "def law_cubes(x: int, y: int) -> None:\n"
        "    assert x * x * x + y * y * y != 35\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    item = discover_laws_in_file(tmp_path / "laws.py", tmp_path)[0]
    lowered = lower_law(resolver.collect_law_slice(item), resolver)

    real_solver = z3.Solver
    created: list[Any] = []

    def _first_query_unknown() -> Any:
        solver = real_solver()
        created.append(solver)
        if len(created) == 1:
            solver.check = lambda *a: z3.unknown  # type: ignore[method-assign]
        return solver

    monkeypatch.setattr(z3, "Solver", _first_query_unknown)
    result = verify_lowered_law(lowered)
    assert result.status == Verdict.FALSIFIED
    assert result.failure is not None
    x = int(result.failure.counterexample["x"])
    y = int(result.failure.counterexample["y"])
    assert x**3 + y**3 == 35


def test_unknown_diagnostic_reports_refuted_bound_and_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "laws.py").write_text(
        "def law_ok(x: int) -> None:\n    assert x * x >= 0\n", encoding="utf-8"
    )
    resolver = ProjectResolver([tmp_path])
    item = discover_laws_in_file(tmp_path / "laws.py", tmp_path)[0]
    lowered = lower_law(resolver.collect_law_slice(item), resolver)
    real_solver = z3.Solver
    calls: list[int] = []

    def _only_first_unknown() -> Any:
        solver = real_solver()
        calls.append(1)
        if len(calls) == 1:
            solver.check = lambda *a: z3.unknown  # type: ignore[method-assign]
        return solver

    monkeypatch.setattr(z3, "Solver", _only_first_unknown)
    result = verify_lowered_law(lowered)
    assert result.status == Verdict.UNKNOWN
    assert result.diagnostic is not None
    assert "[-1024, 1024]" in result.diagnostic.message
    assert "timeout_ms" in result.diagnostic.message


def test_symbolic_floor_division_identity_is_fast(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "from tadasu import law, require\n\n"
        "@law(timeout_ms=1000)\n"
        "def law_divmod(a: int, b: int) -> None:\n"
        "    require(b != 0)\n"
        "    assert (a // b) * b + a % b == a\n",
        encoding="utf-8",
    )
    (result,) = check_paths(base_dir=tmp_path, use_cache=False).results
    assert result.status == Verdict.PROVED


def test_law_outside_base_dir_uses_consistent_relative_paths(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()
    other = tmp_path / "other" / "pkg"
    other.mkdir(parents=True)
    (other / "__init__.py").write_text("", encoding="utf-8")
    (other / "laws.py").write_text(
        "def law_bad(x: int) -> None:\n    assert x > 0\n", encoding="utf-8"
    )
    (result,) = check_paths(
        [other / "laws.py"], base_dir=base, use_cache=False, extra_roots=[tmp_path / "other"]
    ).results
    assert result.file == "../other/pkg/laws.py"
    assert result.law_id == "../other/pkg/laws.py::law_bad"
    assert result.failure is not None
    assert result.failure.span.file == result.file


def _key(tmp_path: Path) -> str:
    resolver = ProjectResolver([tmp_path])
    item = discover_laws_in_file(tmp_path / "laws.py", tmp_path)[0]
    return compute_slice_merkle_key(
        resolver.collect_law_slice(item), tool_version="t", z3_version="z", timeout_ms=1
    )


def test_cache_key_tracks_method_bodies_and_string_forward_refs(tmp_path: Path) -> None:
    (tmp_path / "other.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\nclass Other:\n    v: int\n",
        encoding="utf-8",
    )
    (tmp_path / "core.py").write_text(
        "from dataclasses import dataclass\n"
        "from other import Other\n\n"
        "def helper(x: int) -> int:\n    return x + 1\n\n"
        "@dataclass(frozen=True)\nclass Box:\n    w: int\n"
        "    def grow(self) -> int:\n        return helper(self.w)\n\n"
        "def peek(o: 'Other') -> int:\n    return o.v\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from core import Box, peek\n\n"
        "def law_k(b: Box) -> None:\n    assert b.grow() != peek  # never lowered\n",
        encoding="utf-8",
    )
    k0 = _key(tmp_path)
    core = (tmp_path / "core.py").read_text(encoding="utf-8")
    (tmp_path / "core.py").write_text(core.replace("x + 1", "x + 2"), encoding="utf-8")
    k1 = _key(tmp_path)
    assert k1 != k0  # helper reached only through a method body

    other = (tmp_path / "other.py").read_text(encoding="utf-8")
    (tmp_path / "other.py").write_text(other.replace("v: int", "v: bool"), encoding="utf-8")
    assert _key(tmp_path) != k1  # class reached only through a string annotation


def test_literal_strings_are_not_parsed_as_forward_references(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "from typing import Literal\n\n"
        "def law_lit(mode: Literal['read only', 'a-b']) -> None:\n"
        "    assert mode == 'read only' or mode == 'a-b'\n",
        encoding="utf-8",
    )
    (result,) = check_paths(base_dir=tmp_path, use_cache=False).results
    assert result.status == Verdict.PROVED


def test_zero_iteration_loop_hides_no_asserts(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "def law_empty_loop(x: int) -> None:\n"
        "    for i in range(0):\n"
        "        assert x == i\n",
        encoding="utf-8",
    )
    (result,) = check_paths(base_dir=tmp_path, use_cache=False).results
    assert result.status == Verdict.VACUOUS
    assert result.diagnostic is not None and result.diagnostic.span.line == 3


def test_decorated_record_methods_only_fail_when_called(tmp_path: Path) -> None:
    (tmp_path / "core.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\nclass Box:\n    w: int\n"
        "    @staticmethod\n    def unit() -> int:\n        return 1\n"
        "    def double(self) -> int:\n        return self.w * 2\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from core import Box\n\n"
        "def law_uses_plain_method(b: Box) -> None:\n"
        "    assert b.double() == b.w + b.w\n\n"
        "def law_calls_staticmethod(b: Box) -> None:\n"
        "    assert b.unit() == 1\n",
        encoding="utf-8",
    )
    plain, static = check_paths(base_dir=tmp_path, use_cache=False).results
    assert plain.status == Verdict.PROVED
    assert static.status == Verdict.UNSUPPORTED


def test_pytest_plugin_import_does_not_load_z3() -> None:
    import subprocess

    code = (
        "import sys, tadasu.pytest_plugin\n"
        "assert 'z3' not in sys.modules, 'z3 imported eagerly'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


# ---- regressions from the multi-agent audit -------------------------------------------


def _verdicts(tmp_path: Path, core: str, laws: str) -> dict[str, Any]:
    (tmp_path / "core.py").write_text(core, encoding="utf-8")
    (tmp_path / "laws.py").write_text(laws, encoding="utf-8")
    report = check_paths(base_dir=tmp_path, use_cache=False)
    return {r.law_id.split("::")[1]: r for r in report.results}


def test_asserts_in_unrolled_loops_are_reachable_if_any_iteration_reaches_them(
    tmp_path: Path,
) -> None:
    res = _verdicts(
        tmp_path,
        "",
        "def law_literal_if(x: int) -> None:\n"
        "    for i in range(3):\n"
        "        if i == 2:\n"
        "            assert x * 0 == 0\n\n"
        "def law_return_later(x: int) -> None:\n"
        "    for i in range(3):\n"
        "        if i == 1:\n"
        "            return\n"
        "        assert x + i == i + x\n\n"
        "def law_match_in_loop(x: int) -> None:\n"
        "    for i in range(2):\n"
        "        match i:\n"
        "            case 0:\n"
        "                assert x == x\n"
        "            case _:\n"
        "                pass\n\n"
        "def law_never(x: int) -> None:\n"
        "    for i in range(3):\n"
        "        if i == 7:\n"
        "            assert x == 1\n",
    )
    assert res["law_literal_if"].status == Verdict.PROVED
    assert res["law_return_later"].status == Verdict.PROVED
    assert res["law_match_in_loop"].status == Verdict.PROVED
    assert res["law_never"].status == Verdict.VACUOUS


def test_nested_optional_and_tuple_parameters_do_not_crash(tmp_path: Path) -> None:
    res = _verdicts(
        tmp_path,
        "",
        "from typing import Optional\n\n"
        "def law_opt_tuple(m: tuple[int, int] | None) -> None:\n"
        "    assert m is None or m[0] + m[1] == m[1] + m[0]\n\n"
        "def law_tuple_opt(t: tuple[int, Optional[int]]) -> None:\n"
        "    assert t[1] is None or t[1] == t[1]\n\n"
        "def law_single(t: tuple[Optional[int]]) -> None:\n"
        "    assert t == t\n",
    )
    assert {name: r.status for name, r in res.items()} == {
        "law_opt_tuple": Verdict.PROVED,
        "law_tuple_opt": Verdict.PROVED,
        "law_single": Verdict.PROVED,
    }


def test_failed_match_guard_still_binds_captures(tmp_path: Path) -> None:
    res = _verdicts(
        tmp_path,
        "def guard_capture(y: int) -> int:\n"
        "    x = 5\n"
        "    match y:\n"
        "        case x if x > 100:\n"
        "            return -1\n"
        "        case _:\n"
        "            pass\n"
        "    return x\n",
        "from tadasu import require\n"
        "from core import guard_capture\n\n"
        "def law_wrong(y: int) -> None:\n"
        "    require(y <= 100)\n"
        "    assert guard_capture(y) == 5\n\n"
        "def law_right(y: int) -> None:\n"
        "    require(y <= 100)\n"
        "    assert guard_capture(y) == y\n",
    )
    assert res["law_wrong"].status == Verdict.FALSIFIED
    assert res["law_right"].status == Verdict.PROVED


def test_positional_class_pattern_with_match_args_false_is_unsupported(tmp_path: Path) -> None:
    res = _verdicts(
        tmp_path,
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True, match_args=False)\nclass NoMA:\n    a: int\n    b: int\n\n"
        "def f(v: NoMA) -> int:\n"
        "    match v:\n"
        "        case NoMA(p, q):\n"
        "            return p + q\n"
        "    return 0\n",
        "from core import NoMA, f\n\n"
        "def law_f(a: int, b: int) -> None:\n"
        "    assert f(NoMA(a, b)) == a + b\n",
    )
    assert res["law_f"].status == Verdict.UNSUPPORTED


def test_identity_on_optionals_and_int_typed_values(tmp_path: Path) -> None:
    res = _verdicts(
        tmp_path,
        "from enum import Enum, IntEnum\n\n"
        "class Color(Enum):\n    RED = 1\n    BLUE = 2\n\n"
        "class Lvl(IntEnum):\n    LOW = 1\n\n"
        "def g(x: int) -> int:\n"
        "    match x:\n"
        "        case True:\n"
        "            return 1\n"
        "    return 0\n\n"
        "def h(x: int) -> bool:\n"
        "    return x is Lvl.LOW\n",
        "from typing import Optional\n"
        "from core import Color, g, h\n\n"
        "def law_opt_bool(b: Optional[bool]) -> None:\n"
        "    assert b is not True\n\n"
        "def law_opt_enum(c: Optional[Color]) -> None:\n"
        "    assert not (c is Color.RED)\n\n"
        "def law_opt_false_ok(b: Optional[bool]) -> None:\n"
        "    if not b:\n"
        "        assert b is None or b is False\n\n"
        "def law_bool_as_int(f: bool) -> None:\n"
        "    assert g(f) == 0\n\n"
        "def law_intenum_as_int(x: int) -> None:\n"
        "    assert not h(x)\n",
    )
    assert res["law_opt_bool"].status == Verdict.FALSIFIED
    assert res["law_opt_enum"].status == Verdict.FALSIFIED
    assert res["law_opt_false_ok"].status == Verdict.PROVED
    assert res["law_bool_as_int"].status == Verdict.UNSUPPORTED
    assert res["law_intenum_as_int"].status == Verdict.UNSUPPORTED


def test_method_default_naming_a_class_member_is_unsupported(tmp_path: Path) -> None:
    res = _verdicts(
        tmp_path,
        "from typing import NamedTuple\n\n"
        "a = 100\n\n"
        "class NT(NamedTuple):\n"
        "    a: int = 3\n"
        "    def m(self, k: int = a) -> int:\n"
        "        return k\n",
        "from core import NT\n\n"
        "def law_m() -> None:\n"
        "    assert NT().m() == 100\n",
    )
    assert res["law_m"].status == Verdict.UNSUPPORTED


def test_cached_failure_spans_follow_line_shifts(tmp_path: Path) -> None:
    law = "def law_bad(x: int) -> None:\n    assert x != 7\n"
    (tmp_path / "laws.py").write_text(law, encoding="utf-8")
    (first,) = check_paths(base_dir=tmp_path).results
    assert first.failure is not None and first.failure.span.line == 2
    (tmp_path / "laws.py").write_text("\n\n\n" + law, encoding="utf-8")
    (shifted,) = check_paths(base_dir=tmp_path).results
    assert shifted.failure is not None and shifted.failure.span.line == 5


def test_laws_outside_base_get_distinct_ids(tmp_path: Path) -> None:
    for name in ("app", "shared"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "laws.py").write_text(
            "def law_same(x: int) -> None:\n    assert x == x\n", encoding="utf-8"
        )
    report = check_paths(
        [tmp_path / "app" / "laws.py", tmp_path / "shared" / "laws.py"],
        base_dir=tmp_path / "app",
        use_cache=False,
        extra_roots=[tmp_path / "shared"],
    )
    ids = [r.law_id for r in report.results]
    assert len(set(ids)) == 2, ids
