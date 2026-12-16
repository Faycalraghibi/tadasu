from __future__ import annotations

from pathlib import Path

import pytest
import z3

from tadasu.discovery import discover_laws_in_file
from tadasu.lowering import LoweredLaw, lower_law
from tadasu.models import FailureKind, UnsupportedFeatureError
from tadasu.resolver import ProjectResolver


def _lower_single(tmp_path: Path, code: str) -> LoweredLaw:
    f = tmp_path / "laws.py"
    f.write_text(code, encoding="utf-8")
    resolver = ProjectResolver([tmp_path])
    law_item = discover_laws_in_file(f, tmp_path)[0]
    return lower_law(resolver.collect_law_slice(law_item), resolver)


def _assert_all_obligations_valid(lowered: LoweredLaw) -> None:
    s = z3.Solver()
    s.add(*lowered.domain_constraints, *lowered.auxiliary_constraints)
    fail_clauses = [
        z3.And(*ob.active_requires, ob.path_guard, z3.Not(ob.condition))
        for ob in lowered.obligations
    ]
    assert fail_clauses, "Expected at least one obligation"
    s.add(z3.Or(*fail_clauses))
    assert s.check() == z3.unsat


def test_python_floor_div_and_mod_match_negative_divisors(tmp_path: Path) -> None:
    lowered = _lower_single(
        tmp_path,
        "def law_neg_div(a: int, b: int) -> None:\n"
        "    assert (a // b) * b + (a % b) == a\n",
    )
    a_var, b_var = lowered.params[0].expr, lowered.params[1].expr
    div_obs = [ob for ob in lowered.obligations if ob.kind == FailureKind.ZERO_DIVISION]
    assert len(div_obs) == 2

    # Pin b = -2 -> linear arithmetic, proves identity for ALL a: int with negative divisor!
    s_id = z3.Solver()
    s_id.add(*lowered.domain_constraints, *lowered.auxiliary_constraints)
    s_id.add(b_var == -2)
    s_id.add(z3.Or(*[z3.Not(z3.Implies(ob.path_guard, ob.condition)) for ob in lowered.obligations]))
    assert s_id.check() == z3.unsat

    # Pin a = 7, b = -2 -> Python gives q = -4, r = -1 (whereas Z3 Euclidean div gives -3, +1)
    lowered_check = _lower_single(
        tmp_path,
        "def law_exact_neg() -> None:\n"
        "    a: int = 7\n"
        "    b: int = -2\n"
        "    assert a // b == -4 and a % b == -1\n",
    )
    _assert_all_obligations_valid(lowered_check)

    # Pin a = -7, b = -2 -> Python gives q = 3, r = -1
    lowered_neg_both = _lower_single(
        tmp_path,
        "def law_exact_neg_both() -> None:\n"
        "    a: int = -7\n"
        "    b: int = -2\n"
        "    assert a // b == 3 and a % b == -1\n",
    )
    _assert_all_obligations_valid(lowered_neg_both)

    # Also verify a = 7, b = 0 triggers ZeroDivisionError obligation
    s_zero = z3.Solver()
    s_zero.add(*lowered.domain_constraints, *lowered.auxiliary_constraints)
    s_zero.add(a_var == 7, b_var == 0)
    s_zero.add(z3.Not(z3.Implies(div_obs[0].path_guard, div_obs[0].condition)))
    assert s_zero.check() == z3.sat


def test_int_bool_equality_and_arithmetic_coercion(tmp_path: Path) -> None:
    lowered = _lower_single(
        tmp_path,
        "def law_bool_int(b: bool, x: int) -> None:\n"
        "    s: int = True + True + b\n"
        "    assert s >= 2\n"
        "    assert (1 == True) and not (2 == True)\n"
        "    assert (x == True) == (x == 1)\n"
        "    assert not (1 is True)\n"
        "    assert (1 is not True)\n"
        "    assert (b is True) == (b == True)\n"
        "    assert (b is False) == (not b)\n",
    )
    _assert_all_obligations_valid(lowered)


def test_branch_merged_frozen_dataclass_and_early_return_helper(tmp_path: Path) -> None:
    (tmp_path / "quote.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\n"
        "class Box:\n    val: int\n    tag: int = 7\n\n"
        "def make_box(x: int) -> Box:\n"
        "    if x < 0:\n        return Box(val=0)\n"
        "    if x > 10:\n        b = Box(10, tag=9)\n    else:\n        b = Box(val=x)\n"
        "    return b\n",
        encoding="utf-8",
    )
    lowered = _lower_single(
        tmp_path,
        "from quote import Box, make_box\n"
        "def law_box_bounds(x: int) -> None:\n"
        "    res = make_box(x) if x <= 100 else Box(val=10)\n"
        "    assert 0 <= res.val <= 10 and (res.tag == 7 or res.tag == 9)\n",
    )
    _assert_all_obligations_valid(lowered)


def test_enum_intenum_and_literal_widening_and_comparisons(tmp_path: Path) -> None:
    (tmp_path / "domain.py").write_text(
        "from enum import Enum, IntEnum\n"
        "from typing import Literal\n\n"
        "class Tier(Enum):\n"
        "    FREE = 'free'\n"
        "    PRO = 'pro'\n\n"
        "class Priority(IntEnum):\n"
        "    LOW = 1\n"
        "    HIGH = 10\n\n"
        "def next_state(state: Literal['open', 'closed'], close: bool) -> Literal['open', 'closed']:\n"
        "    if close:\n"
        "        return 'closed'\n"
        "    return state\n",
        encoding="utf-8",
    )
    lowered = _lower_single(
        tmp_path,
        "from typing import Literal\n"
        "from domain import Tier, Priority, next_state\n\n"
        "def law_types(t: Tier, p: Priority, s: Literal['open', 'closed'], s2: Literal['closed', 'pending'], b: bool) -> None:\n"
        "    assert (t is Tier.FREE) == (t == Tier.FREE)\n"
        "    assert (t == 0) == False\n"
        "    assert (1 is Priority.LOW) == False\n"
        "    assert Priority.LOW == 1 and Priority.HIGH + Priority.LOW == 11\n"
        "    assert next_state('open', False) == 'open'\n"
        "    assert next_state(s, True) == 'closed'\n"
        "    local_s = 'open' if b else 'closed'\n"
        "    assert local_s == 'open' or local_s == 'closed'\n"
        "    assert ('open' == s2) == False\n"
        "    assert (s == s2) == (s == 'closed' and s2 == 'closed')\n",
    )
    _assert_all_obligations_valid(lowered)


def test_chained_comparisons_and_short_circuit_and_or(tmp_path: Path) -> None:
    lowered = _lower_single(
        tmp_path,
        "def law_short_circuit(a: int, b: int, x: int) -> None:\n"
        "    assert not (a < b < (b + 100 // (b - a))) or a < b\n"
        "    assert (x != 0 and 100 // x >= 0) or x <= 0\n"
        "    assert (x == 0 or 100 // x >= -100 or 100 // x < -100)\n"
        "    assert (0 and 5) == 0 and (3 and 5) == 5\n"
        "    assert (0 or 5) == 5 and (3 or 5) == 3\n",
    )
    _assert_all_obligations_valid(lowered)


def test_if_elif_else_ssa_raise_and_helper_assert_narrowing(tmp_path: Path) -> None:
    (tmp_path / "ops.py").write_text(
        "def classify(x: int) -> int:\n"
        "    if x < 0:\n"
        "        y = -1\n"
        "    elif x == 0:\n"
        "        y = 0\n"
        "    else:\n"
        "        y = 1\n"
        "    return y\n\n"
        "def guarded_div(x: int) -> int:\n"
        "    if x == 0:\n"
        "        raise ValueError('zero divisor')\n"
        "        z = 1 // 0\n"
        "    return 100 // x\n\n"
        "def assert_div(x: int) -> int:\n"
        "    assert x > 0, 'must be positive'\n"
        "    return 100 // x\n",
        encoding="utf-8",
    )
    lowered = _lower_single(
        tmp_path,
        "from tadasu import require\n"
        "from ops import classify, guarded_div, assert_div\n\n"
        "def law_flow(x: int) -> None:\n"
        "    c = classify(x)\n"
        "    assert c == -1 or c == 0 or c == 1\n"
        "    require(x > 0)\n"
        "    q1 = guarded_div(x)\n"
        "    q2 = assert_div(x)\n"
        "    assert q1 == q2\n",
    )
    raise_obs = [ob for ob in lowered.obligations if ob.kind == FailureKind.UNHANDLED_EXCEPTION]
    assert len(raise_obs) == 1
    assert raise_obs[0].message == "zero divisor"
    assert z3.is_false(raise_obs[0].condition)
    assert len(raise_obs[0].active_requires) == 1

    # No ZeroDivisionError from unreachable `z = 1 // 0` after raise!
    div_obs = [ob for ob in lowered.obligations if ob.kind == FailureKind.ZERO_DIVISION]
    assert len(div_obs) == 2  # guarded_div's `100 // x` and assert_div's `100 // x`

    assert_obs = [ob for ob in lowered.obligations if ob.kind == FailureKind.ASSERTION_FAILED]
    assert any(ob.message == "must be positive" for ob in assert_obs)

    _assert_all_obligations_valid(lowered)


def test_builtins_and_power_unrolling(tmp_path: Path) -> None:
    lowered = _lower_single(
        tmp_path,
        "from typing import Literal\n\n"
        "def law_builtins(a: int, b: int, c: int, flag: bool, tag: Literal['', 'ok']) -> None:\n"
        "    assert abs(a) >= 0\n"
        "    assert min(a, b, c) <= a and min(a, b, c) <= b and min(a, b, c) <= c\n"
        "    assert max(a, b, c) >= a and max(a, b, c) >= b and max(a, b, c) >= c\n"
        "    assert int(flag) == (1 if flag else 0)\n"
        "    assert bool(a) == (a != 0)\n"
        "    assert bool(tag) == (tag != '')\n"
        "    assert a ** 0 == 1 and 0 ** 0 == 1\n"
        "    assert a ** 3 == a * a * a\n"
        "    assert a ** 8 == (a * a) * (a * a) * (a * a) * (a * a)\n",
    )
    _assert_all_obligations_valid(lowered)


def test_cross_module_constants_defaults_and_namedtuple(tmp_path: Path) -> None:
    (tmp_path / "cfg.py").write_text(
        "from typing import Final, NamedTuple\n\n"
        "BASE_FEE: Final[int] = 50\n"
        "DOUBLE_FEE = BASE_FEE * 2\n\n"
        "class Config(NamedTuple):\n"
        "    limit: int = DOUBLE_FEE\n"
        "    active: bool = True\n\n"
        "def apply_fee(x: int, fee: int = BASE_FEE, cfg: Config = Config()) -> int:\n"
        "    return x + fee if cfg.active else cfg.limit\n",
        encoding="utf-8",
    )
    lowered = _lower_single(
        tmp_path,
        "from cfg import Config, apply_fee\n\n"
        "BASE_FEE = 9999\n\n"
        "def law_cross_module_scope(x: int) -> None:\n"
        "    # Must use cfg.BASE_FEE (50) and cfg.DOUBLE_FEE (100), not laws.py's BASE_FEE (9999)\n"
        "    assert apply_fee(x) == x + 50\n"
        "    assert apply_fee(x, cfg=Config(limit=7, active=False)) == 7\n"
        "    assert Config().limit == 100\n",
    )
    _assert_all_obligations_valid(lowered)


@pytest.mark.parametrize(
    ("code", "expected_line"),
    [
        ("def law_float_div(x: int) -> None:\n    y = x / 2\n    assert y > 0\n", 2),
        ("def law_for(x: int) -> None:\n    for i in range(x):\n        x = x + 1\n", 2),
        ("def law_while(x: int) -> None:\n    while x > 0:\n        x = x - 1\n", 2),
        ("def law_bit(x: int) -> None:\n    y = x & 1\n", 2),
        ("def law_pow_sym(x: int, n: int) -> None:\n    y = x ** n\n", 2),
        ("def law_pow_big(x: int) -> None:\n    y = x ** 9\n", 2),
        ("def law_pow_bool(x: int) -> None:\n    y = x ** True\n", 2),
        ("def law_pow_neg(x: int) -> None:\n    y = x ** -1\n", 2),
        ("def law_min_1(x: int) -> None:\n    y = min(x)\n", 2),
        ("def law_min_kw(x: int, y: int) -> None:\n    z = min(x, y, key=abs)\n", 2),
        ("def law_is_int(x: int, y: int) -> None:\n    assert x is y\n", 2),
        ("def law_ret_val(x: int) -> None:\n    return x\n", 2),
        ("def law_incompat_branch(c: bool) -> None:\n    if c:\n        x = 1\n    else:\n        x = 'open'\n", 2),
        ("def law_one_branch_assign(c: bool) -> None:\n    if c:\n        x = 1\n    assert x == 1\n", 4),
    ],
)
def test_unsupported_constructs_report_exact_line(
    tmp_path: Path, code: str, expected_line: int
) -> None:
    with pytest.raises(UnsupportedFeatureError) as exc_info:
        _lower_single(tmp_path, code)
    assert exc_info.value.diagnostic.span.line == expected_line


def test_helper_errors_require_and_missing_return(tmp_path: Path) -> None:
    (tmp_path / "bad_helpers.py").write_text(
        "from tadasu import require\n\n"
        "def with_req(x: int) -> int:\n"
        "    require(x > 0)\n"
        "    return x\n\n"
        "def missing_ret(x: int) -> int:\n"
        "    if x > 0:\n"
        "        return 1\n",
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedFeatureError):
        _lower_single(
            tmp_path,
            "from bad_helpers import with_req\n"
            "def law_bad(x: int) -> None:\n"
            "    assert with_req(x) > 0\n",
        )
    with pytest.raises(UnsupportedFeatureError):
        _lower_single(
            tmp_path,
            "from bad_helpers import missing_ret\n"
            "def law_bad2(x: int) -> None:\n"
            "    assert missing_ret(x) == 1\n",
        )


def test_augassign_and_constant_type_rejection(tmp_path: Path) -> None:
    lowered = _lower_single(
        tmp_path,
        "def law_aug(x: int) -> None:\n"
        "    y = x\n"
        "    y += 2\n"
        "    y *= 3\n"
        "    assert y == (x + 2) * 3\n",
    )
    _assert_all_obligations_valid(lowered)

    (tmp_path / "bad_const.py").write_text(
        "BAD: int = 'oops'\n",
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedFeatureError):
        _lower_single(
            tmp_path,
            "from bad_const import BAD\n"
            "def law_bad_const() -> None:\n"
            "    assert BAD == 0\n",
        )
