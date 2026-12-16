from dataclasses import dataclass
from enum import Enum
from typing import NamedTuple, Optional


def clamp(v: int, lo: int, hi: int) -> int:
    return lo if v < lo else hi if v > hi else v


class Color(Enum):
    RED = 1
    GREEN = 2


@dataclass(frozen=True)
class Box:
    w: int
    h: int = 1

    def scale(self, factor: int = 2, *, extra: int = 0) -> "Box":
        return Box(clamp(self.w * factor + extra, 0, 100), self.h)

    @property
    def area(self) -> int:
        return self.w * self.h


class P(NamedTuple):
    x: int
    y: int


def sign_of(p: P) -> int:
    match p:
        case P(0, 0):
            return 0
        case P(x=0):
            return 1
        case P(_, y) if y < 0:
            return -1
    return 2


def kind(v: Optional[int]) -> int:
    match v:
        case None:
            return 0
        case int():
            return 1
    return 2


def truthy(v: int | None) -> bool:
    if v:
        return True
    return False


def loop_mut(n: int) -> int:
    acc: int = n
    for i in range(1, 4):
        if i == 2:
            continue_flag = 1
        acc = acc * 1 + i
    else:
        acc += 100
    return acc


def pick(t: tuple[int, int | None]) -> int:
    a, b = t
    if b is None:
        return a
    return a + b
