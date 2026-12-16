from tadasu import law, require
from edge.core import Box, Color, P, clamp, kind, loop_mut, pick, sign_of, truthy

def law_p_match_namedtuple(x: int, y: int) -> None:
    r = sign_of(P(x, y))
    if x == 0 and y == 0:
        assert r == 0
    elif x == 0:
        assert r == 1
    elif y < 0:
        assert r == -1
    else:
        assert r == 2

def law_p_kind(v: int | None) -> None:
    assert kind(v) == (0 if v is None else 1)

def law_p_truthy(v: int | None) -> None:
    assert truthy(v) == (v is not None and v != 0)

def law_p_loop_else(n: int) -> None:
    assert loop_mut(n) == n + 106

def law_p_method_defaults(w: int) -> None:
    require(0 <= w <= 10)
    b = Box(w)
    assert b.scale().w == 2 * w
    assert b.scale(3, extra=1).w == 3 * w + 1
    assert b.area == w

def law_p_in_enum(c: Color) -> None:
    assert c in (Color.RED, Color.GREEN)
    assert c.value + 1 in (2, 3)

def law_p_pick(a: int, b: int | None) -> None:
    r = pick((a, b))
    assert r == a or (b is not None and r == a + b)

def law_p_opt_eq_none(x: int | None) -> None:
    assert (x == 3) == (x is not None and x == 3)

def law_f_opt_order(x: int | None) -> None:
    assert x < 3 or x >= 3

def law_f_opt_prop(b: Box | None) -> None:
    assert b.area >= 0 or True

def law_f_scale(w: int) -> None:
    assert Box(w).scale().w == 2 * w

def law_f_divguard(a: int, b: int) -> None:
    if b > 0:
        q = a // b
    else:
        q = a // (b - 1)
    assert q * b <= a

def law_u_tuple_star(x: int) -> None:
    a, *rest = (x, x)

def law_u_break(x: int) -> None:
    for i in range(3):
        break
