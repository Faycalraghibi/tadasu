from tadasu import law, require
from shop.core import (Level, Money, Pair, Status, classify, describe, divmod_pair,
                       first_big, maybe_half, money_kind, or_zero, sum_to, unsafe)

# --- expected PROVED
def law_p_opt_narrow(x: int) -> None:
    h = maybe_half(x)
    assert or_zero(h) * 2 == x or x % 2 == 1

def law_p_opt_eq(x: int) -> None:
    require(x % 2 == 0)
    assert maybe_half(x) == x // 2
    assert maybe_half(x) is not None

def law_p_loop_tuple(a: int, b: int, c: int) -> None:
    r = first_big(a, b, c)
    assert r == -1 or r > 10

def law_p_range(n: int) -> None:
    assert sum_to(n) == n + 10

def law_p_match(x: int, y: int) -> None:
    r = classify((x, y))
    if x == 0 and y == 0:
        assert r == 0
    if x == 0:
        assert r == y
    if x > 100:
        assert r == 100

def law_p_enum_alias(s: Status) -> None:
    assert describe(s) != 3
    assert s.value in ("open", "closed")
    if s == Status.SHUT:
        assert s.name == "CLOSED"

def law_p_intenum_value(l: Level) -> None:
    assert l.value >= 1
    assert l.name == "LOW" or l.value == 5

def law_p_methods(a: Money, b: Money) -> None:
    require(a.is_positive and b.is_positive)
    assert a.add(b).cents > a.cents
    assert Pair(a.cents, b.cents).total() == a.add(b).cents

def law_p_money_kind(m: Money | None) -> None:
    k = money_kind(m)
    assert k != 4
    if m is not None and m.cents > 0:
        assert k == 3

def law_p_divmod(a: int, b: int) -> None:
    require(b != 0)
    q, r = divmod_pair(a, b)
    assert q * b + r == a

def law_p_tuple_idx(x: int) -> None:
    t = (x, x + 1, True)
    assert t[-2] == x + 1 and t[2]
    assert (1, 2) != (1, 2, 3)

# --- expected FALSIFIED
def law_f_unsafe(x: int | None) -> None:
    assert unsafe(x) != 0

def law_f_match(x: int, y: int) -> None:
    assert classify((x, y)) != -1

def law_f_opt_attr(m: Money | None) -> None:
    assert m.cents >= 0 or True

def law_f_enum(s: Status) -> None:
    assert s.name != "CLOSED"

# --- expected VACUOUS
def law_v_after_return(x: int) -> None:
    return
    assert x == x

def law_v_branch(x: int) -> None:
    require(x > 5)
    if x < 3:
        assert x == 99
