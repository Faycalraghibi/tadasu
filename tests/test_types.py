from pathlib import Path
import ast
import pytest
import z3
from tadasu.models import UnsupportedFeatureError
from tadasu.resolver import ProjectResolver
from tadasu.types import (
    BoolType,
    EnumType,
    IntEnumType,
    IntType,
    LiteralType,
    RecordType,
    Z3TypeRegistry,
)


def test_resolves_enums_literals_and_frozen_records_and_formats_models(tmp_path: Path) -> None:
    mod = tmp_path / "domain.py"
    mod.write_text(
        "from dataclasses import dataclass\n"
        "from enum import Enum, IntEnum\n"
        "from typing import Literal, NamedTuple\n\n"
        "class Role(Enum):\n    USER = 'user'\n    ADMIN = 'admin'\n\n"
        "class Priority(IntEnum):\n    LOW = 1\n    HIGH = 10\n\n"
        "class Pair(NamedTuple):\n    lo: int\n    hi: int = 100\n\n"
        "@dataclass(frozen=True)\n"
        "class Ticket:\n    role: Role\n    prio: Priority\n    tag: Literal['open', 'closed']\n    bounds: Pair\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    resolver.parse_file(mod)
    ticket_sym = resolver.resolve_name(mod, "Ticket")
    assert ticket_sym is not None
    ticket_type = reg.resolve_class_type(ticket_sym, resolver)
    assert isinstance(ticket_type, RecordType)

    var, dom = reg.fresh_var("t", ticket_type)
    prio_expr = reg.project_record_field(ticket_type, var, "prio")
    s = z3.Solver()
    s.add(*dom)
    s.add(prio_expr == z3.IntVal(10))
    assert s.check() == z3.sat
    rendered = reg.format_model_value(s.model(), var, ticket_type)
    assert "Ticket(" in rendered
    assert "prio=Priority.HIGH" in rendered
    assert "Role." in rendered


def test_rejects_mutable_dataclass_float_optional_and_mixed_literal(tmp_path: Path) -> None:
    mod = tmp_path / "bad_types.py"
    mod.write_text(
        "from dataclasses import dataclass\n"
        "from typing import Literal, Optional\n\n"
        "@dataclass\nclass MutableBox:\n    x: int\n\n"
        "def f1(x: float) -> int: return 0\n"
        "def f2(x: Optional[int]) -> int: return 0\n"
        "def f3(x: Literal['a', 1]) -> int: return 0\n"
        "def f4(x: MutableBox) -> int: return 0\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    tree = resolver.parse_file(mod)
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    for fn in funcs:
        ann = fn.args.args[0].annotation
        assert ann is not None
        with pytest.raises(UnsupportedFeatureError):
            reg.resolve_annotation(mod, ann, resolver)


def test_bool_vs_int_distinction_and_negative_literals(tmp_path: Path) -> None:
    mod = tmp_path / "literals_and_neg.py"
    mod.write_text(
        "from enum import Enum, IntEnum\n"
        "from typing import Literal\n\n"
        "class Offset(IntEnum):\n    NEG = -5\n    ZERO = 0\n    POS = 5\n\n"
        "def ok_neg(x: Literal[-5, 0, 5]) -> int: return 0\n"
        "def ok_bool(x: Literal[True, False]) -> int: return 0\n"
        "def bad_mixed_true_one(x: Literal[True, 1]) -> int: return 0\n"
        "def bad_mixed_false_zero(x: Literal[False, 0]) -> int: return 0\n"
        "def bad_none(x: Literal[None]) -> int: return 0\n"
        "def bad_float(x: Literal[1.5]) -> int: return 0\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    tree = resolver.parse_file(mod)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

    neg_ann = funcs["ok_neg"].args.args[0].annotation
    assert neg_ann is not None
    neg_t = reg.resolve_annotation(mod, neg_ann, resolver)
    assert neg_t == LiteralType(kind="int", values=(-5, 0, 5))

    bool_ann = funcs["ok_bool"].args.args[0].annotation
    assert bool_ann is not None
    bool_t = reg.resolve_annotation(mod, bool_ann, resolver)
    assert bool_t == LiteralType(kind="bool", values=(True, False))

    for bad_name in ("bad_mixed_true_one", "bad_mixed_false_zero", "bad_none", "bad_float"):
        bad_ann = funcs[bad_name].args.args[0].annotation
        assert bad_ann is not None
        with pytest.raises(UnsupportedFeatureError):
            reg.resolve_annotation(mod, bad_ann, resolver)

    offset_sym = resolver.resolve_name(mod, "Offset")
    assert offset_sym is not None
    offset_t = reg.resolve_class_type(offset_sym, resolver)
    assert isinstance(offset_t, IntEnumType)
    assert offset_t.members == (("NEG", -5), ("ZERO", 0), ("POS", 5))

    v, dom = reg.fresh_var("off", offset_t)
    s = z3.Solver()
    s.add(*dom)
    s.add(v < 0)
    assert s.check() == z3.sat
    assert reg.format_model_value(s.model(), v, offset_t) == "Offset.NEG"


def test_nested_record_domain_propagation_and_module_qualified_annotations(tmp_path: Path) -> None:
    domain = tmp_path / "domain.py"
    domain.write_text(
        "import dataclasses\n"
        "import enum\n"
        "import typing\n\n"
        "class Tier(enum.Enum):\n    FREE = 'free'\n    PRO = 'pro'\n\n"
        "class Code(enum.IntEnum):\n    A = 10\n    B = 20\n\n"
        "@dataclasses.dataclass(frozen=True)\n"
        "class Inner:\n    code: Code\n    step: typing.Literal[-1, 1]\n\n"
        "@dataclasses.dataclass(frozen=True)\n"
        "class Outer:\n    tier: Tier\n    inner: Inner\n    active: bool\n    count: int\n",
        encoding="utf-8",
    )
    laws = tmp_path / "laws.py"
    laws.write_text(
        "import typing\n"
        "import domain\n\n"
        "def check(o: domain.Outer, mode: typing.Literal['fast', 'safe']) -> int:\n"
        "    return 0\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    tree = resolver.parse_file(laws)
    fn = tree.body[2]
    assert isinstance(fn, ast.FunctionDef)
    outer_ann = fn.args.args[0].annotation
    mode_ann = fn.args.args[1].annotation
    assert outer_ann is not None and mode_ann is not None

    outer_t = reg.resolve_annotation(laws, outer_ann, resolver)
    mode_t = reg.resolve_annotation(laws, mode_ann, resolver)
    assert isinstance(outer_t, RecordType)
    assert isinstance(mode_t, LiteralType)
    assert mode_t == LiteralType(kind="str", values=("fast", "safe"))

    # Domain constraints must propagate into nested Inner.code and Inner.step
    o_var, o_dom = reg.fresh_var("o", outer_t)
    inner_expr = reg.project_record_field(outer_t, o_var, "inner")
    inner_t = outer_t.fields[1].typ
    assert isinstance(inner_t, RecordType)
    code_expr = reg.project_record_field(inner_t, inner_expr, "code")
    step_expr = reg.project_record_field(inner_t, inner_expr, "step")

    s_unsat_code = z3.Solver()
    s_unsat_code.add(*o_dom)
    s_unsat_code.add(code_expr == z3.IntVal(99))
    assert s_unsat_code.check() == z3.unsat

    s_unsat_step = z3.Solver()
    s_unsat_step.add(*o_dom)
    s_unsat_step.add(step_expr == z3.IntVal(0))
    assert s_unsat_step.check() == z3.unsat

    # Verify construct_record + format_model_value for all 6 TadasuType variants
    tier_t = outer_t.fields[0].typ
    assert isinstance(tier_t, EnumType)
    code_t = inner_t.fields[0].typ
    assert isinstance(code_t, IntEnumType)
    step_t = inner_t.fields[1].typ
    assert isinstance(step_t, LiteralType)

    built_inner = reg.construct_record(
        inner_t,
        [reg.enum_member_expr(code_t, "B"), z3.IntVal(-1)],
    )
    built_outer = reg.construct_record(
        outer_t,
        [reg.enum_member_expr(tier_t, "PRO"), built_inner, z3.BoolVal(True), z3.IntVal(42)],
    )

    m_var, m_dom = reg.fresh_var("m", mode_t)
    s_sat = z3.Solver()
    s_sat.add(*m_dom)
    s_sat.add(m_var == reg.str_literal_expr(mode_t, "fast"))
    assert s_sat.check() == z3.sat
    model = s_sat.model()

    assert reg.format_model_value(model, z3.IntVal(42), IntType()) == "42"
    assert reg.format_model_value(model, z3.BoolVal(True), BoolType()) == "True"
    assert reg.format_model_value(model, reg.enum_member_expr(tier_t, "PRO"), tier_t) == "Tier.PRO"
    assert reg.format_model_value(model, reg.enum_member_expr(code_t, "B"), code_t) == "Code.B"
    assert reg.format_model_value(model, m_var, mode_t) == "'fast'"
    assert reg.format_model_value(model, z3.IntVal(-1), step_t) == "-1"
    assert reg.format_model_value(model, z3.BoolVal(False), LiteralType(kind="bool", values=(True, False))) == "False"
    rendered_outer = reg.format_model_value(model, built_outer, outer_t)
    assert rendered_outer == (
        "Outer(tier=Tier.PRO, inner=Inner(code=Code.B, step=-1), active=True, count=42)"
    )


def test_rejects_invalid_enums_dataclasses_and_recursive_records(tmp_path: Path) -> None:
    mod = tmp_path / "invalid.py"
    mod.write_text(
        "from dataclasses import dataclass\n"
        "from enum import Enum, IntEnum\n\n"
        "class EmptyEnum(Enum):\n    pass\n\n"
        "class EmptyIntEnum(IntEnum):\n    pass\n\n"
        "class BoolInIntEnum(IntEnum):\n    BAD = True\n\n"
        "@dataclass(frozen=False)\n"
        "class Unfrozen:\n    x: int\n\n"
        "@dataclass(frozen=True)\n"
        "class WithPostInit:\n    x: int\n    def __post_init__(self) -> None: pass\n\n"
        "@dataclass(frozen=True)\n"
        "class WithMethod:\n    x: int\n    def double(self) -> int: return self.x * 2\n\n"
        "@dataclass(frozen=True)\n"
        "class Base:\n    x: int\n\n"
        "@dataclass(frozen=True)\n"
        "class Child(Base):\n    y: int\n\n"
        "@dataclass(frozen=True)\n"
        "class Node:\n    val: int\n    next: 'Node'\n\n"
        "@dataclass(frozen=True)\n"
        "class CycleA:\n    val: int\n    next: CycleA\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    resolver.parse_file(mod)

    for cls_name in (
        "EmptyEnum",
        "EmptyIntEnum",
        "BoolInIntEnum",
        "Unfrozen",
        "WithPostInit",
        "WithMethod",
        "Child",
        "Node",
        "CycleA",
    ):
        sym = resolver.resolve_name(mod, cls_name)
        assert sym is not None
        with pytest.raises(UnsupportedFeatureError):
            reg.resolve_class_type(sym, resolver)


def test_sort_caching_and_field_name_collision_with_z3_datatype_methods(tmp_path: Path) -> None:
    mod = tmp_path / "rec.py"
    mod.write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\n"
        "class WeirdFields:\n"
        "    constructor: int\n"
        "    accessor: bool\n"
        "    sort: int\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    resolver.parse_file(mod)
    sym = resolver.resolve_name(mod, "WeirdFields")
    assert sym is not None
    rec_t = reg.resolve_class_type(sym, resolver)
    assert isinstance(rec_t, RecordType)

    assert reg.z3_sort(rec_t) == reg.z3_sort(rec_t)
    var, dom = reg.fresh_var("w", rec_t)
    assert dom == []
    s = z3.Solver()
    s.add(reg.project_record_field(rec_t, var, "constructor") == 7)
    s.add(reg.project_record_field(rec_t, var, "accessor") == z3.BoolVal(True))
    s.add(reg.project_record_field(rec_t, var, "sort") == -3)
    assert s.check() == z3.sat
    assert reg.format_model_value(s.model(), var, rec_t) == (
        "WeirdFields(constructor=7, accessor=True, sort=-3)"
    )

    # A second registry instance in the same process must not collide in Z3 global context
    reg2 = Z3TypeRegistry()
    rec_t2 = reg2.resolve_class_type(sym, resolver)
    var2, _ = reg2.fresh_var("w2", rec_t2)
    s2 = z3.Solver()
    s2.add(reg2.project_record_field(rec_t2, var2, "constructor") == 9)
    assert s2.check() == z3.sat


def test_mutual_recursion_empty_record_and_order_independent_str_literal_sort(tmp_path: Path) -> None:
    mod = tmp_path / "more.py"
    mod.write_text(
        "from dataclasses import dataclass\n"
        "from typing import Literal, NamedTuple\n\n"
        "@dataclass(frozen=True)\n"
        "class Empty:\n    pass\n\n"
        "class BadNT(NamedTuple):\n"
        "    x: int\n"
        "    def helper(self) -> int: return self.x\n\n"
        "@dataclass(frozen=True)\n"
        "class MutA:\n    b: MutB\n\n"
        "@dataclass(frozen=True)\n"
        "class MutB:\n    a: MutA\n\n"
        "def lit1(x: Literal['b', 'a']) -> int: return 0\n"
        "def lit2(x: Literal['a', 'b']) -> int: return 0\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    tree = resolver.parse_file(mod)

    empty_sym = resolver.resolve_name(mod, "Empty")
    assert empty_sym is not None
    empty_t = reg.resolve_class_type(empty_sym, resolver)
    assert isinstance(empty_t, RecordType)
    assert empty_t.fields == ()
    built_empty = reg.construct_record(empty_t, [])
    s = z3.Solver()
    assert s.check() == z3.sat
    assert reg.format_model_value(s.model(), built_empty, empty_t) == "Empty()"

    bad_nt_sym = resolver.resolve_name(mod, "BadNT")
    assert bad_nt_sym is not None
    with pytest.raises(UnsupportedFeatureError):
        reg.resolve_class_type(bad_nt_sym, resolver)

    mut_b_sym = resolver.resolve_name(mod, "MutB")
    assert mut_b_sym is not None
    with pytest.raises(UnsupportedFeatureError, match="Recursive record type"):
        reg.resolve_class_type(mut_b_sym, resolver)

    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    ann1 = funcs["lit1"].args.args[0].annotation
    ann2 = funcs["lit2"].args.args[0].annotation
    assert ann1 is not None and ann2 is not None
    t1 = reg.resolve_annotation(mod, ann1, resolver)
    t2 = reg.resolve_annotation(mod, ann2, resolver)
    assert isinstance(t1, LiteralType) and isinstance(t2, LiteralType)
    assert reg.z3_sort(t1) == reg.z3_sort(t2)
    assert z3.eq(reg.str_literal_expr(t1, "a"), reg.str_literal_expr(t2, "a"))


def test_aliased_enum_members_share_z3_constant_and_format_canonically(tmp_path: Path) -> None:
    mod = tmp_path / "aliases.py"
    mod.write_text(
        "from enum import Enum\n\n"
        "class Status(Enum):\n"
        "    OK = 'ok'\n"
        "    SUCCESS = 'ok'\n"
        "    FAIL = 'fail'\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    resolver.parse_file(mod)
    sym = resolver.resolve_name(mod, "Status")
    assert sym is not None
    status_t = reg.resolve_class_type(sym, resolver)
    assert isinstance(status_t, EnumType)

    ok_expr = reg.enum_member_expr(status_t, "OK")
    success_expr = reg.enum_member_expr(status_t, "SUCCESS")
    fail_expr = reg.enum_member_expr(status_t, "FAIL")

    assert z3.eq(ok_expr, success_expr)
    s_neg = z3.Solver()
    s_neg.add(ok_expr != success_expr)
    assert s_neg.check() == z3.unsat

    s_sat = z3.Solver()
    s_sat.add(success_expr != fail_expr)
    assert s_sat.check() == z3.sat
    assert reg.format_model_value(s_sat.model(), success_expr, status_t) == "Status.OK"


def test_type_diagnostics_emit_workspace_relative_posix_paths(tmp_path: Path) -> None:
    sub_dir = tmp_path / "sub"
    sub_dir.mkdir()
    laws = sub_dir / "laws.py"
    laws.write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=False)\n"
        "class BadBox:\n"
        "    x: int\n\n"
        "def law_bad(x: float) -> None:\n"
        "    assert x == x\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    tree = resolver.parse_file(laws)

    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    ann = fn.args.args[0].annotation
    assert ann is not None
    with pytest.raises(UnsupportedFeatureError) as exc_ann:
        reg.resolve_annotation(laws, ann, resolver)
    assert exc_ann.value.diagnostic.span.file == "sub/laws.py"
    assert not Path(exc_ann.value.diagnostic.span.file).is_absolute()

    bad_sym = resolver.resolve_name(laws, "BadBox")
    assert bad_sym is not None
    with pytest.raises(UnsupportedFeatureError) as exc_cls:
        reg.resolve_class_type(bad_sym, resolver)
    assert exc_cls.value.diagnostic.span.file == "sub/laws.py"


def test_dataclass_kwargs_allowlist_accepts_benign_flags_and_rejects_kw_only_and_unknown(
    tmp_path: Path,
) -> None:
    mod = tmp_path / "dc_opts.py"
    mod.write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True, slots=True)\n"
        "class Slotted:\n"
        "    x: int\n\n"
        "@dataclass(frozen=True, repr=False, order=True, match_args=False, kw_only=False)\n"
        "class AllowedOpts:\n"
        "    x: int\n\n"
        "@dataclass(frozen=True, kw_only=True)\n"
        "class KwOnly:\n"
        "    x: int\n\n"
        "@dataclass(frozen=True, unknown_flag=True)\n"
        "class UnknownFlag:\n"
        "    x: int\n\n"
        "@dataclass(frozen=True, weakref_slot=True)\n"
        "class WeakrefFlag:\n"
        "    x: int\n\n"
        "@dataclass(frozen=True, slots=1)\n"
        "class NonBoolSlots:\n"
        "    x: int\n",
        encoding="utf-8",
    )
    resolver = ProjectResolver([tmp_path])
    reg = Z3TypeRegistry()
    resolver.parse_file(mod)

    for ok_name in ("Slotted", "AllowedOpts"):
        sym = resolver.resolve_name(mod, ok_name)
        assert sym is not None
        rec = reg.resolve_class_type(sym, resolver)
        assert isinstance(rec, RecordType)

    for bad_name in ("KwOnly", "UnknownFlag", "WeakrefFlag", "NonBoolSlots"):
        sym = resolver.resolve_name(mod, bad_name)
        assert sym is not None
        with pytest.raises(UnsupportedFeatureError):
            reg.resolve_class_type(sym, resolver)



