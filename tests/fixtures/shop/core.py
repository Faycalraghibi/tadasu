from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import NamedTuple, Optional


class Status(Enum):
    OPEN = "open"
    CLOSED = "closed"
    SHUT = "closed"  # alias


class Level(IntEnum):
    LOW = 1
    HIGH = 5


@dataclass(frozen=True)
class Money:
    cents: int

    def add(self, other: "Money") -> "Money":
        return Money(self.cents + other.cents)

    @property
    def is_positive(self) -> bool:
        return self.cents > 0


class Pair(NamedTuple):
    a: int
    b: int

    def total(self) -> int:
        return self.a + self.b


def maybe_half(x: int) -> Optional[int]:
    if x % 2 == 0:
        return x // 2
    return None


def or_zero(x: int | None) -> int:
    if x is None:
        return 0
    return x


def unsafe(x: int | None) -> int:
    return x + 1


def first_big(a: int, b: int, c: int) -> int:
    for v in (a, b, c):
        if v > 10:
            return v
    return -1


def sum_to(n: int) -> int:
    s = 0
    for i in range(5):
        s += i
    return s + n


def classify(p: tuple[int, int]) -> int:
    match p:
        case (0, 0):
            return 0
        case (0, y):
            return y
        case (x, _) if x > 100:
            return 100
        case _:
            return -1


def describe(s: Status) -> int:
    match s:
        case Status.OPEN:
            return 1
        case Status.CLOSED:
            return 2
    return 3


def money_kind(m: Money | None) -> int:
    match m:
        case None:
            return 0
        case Money(cents=0):
            return 1
        case Money(c) if c < 0:
            return 2
        case Money():
            return 3
    return 4


def divmod_pair(a: int, b: int) -> tuple[int, int]:
    return a // b, a % b
