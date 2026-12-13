# tadasu

**Pure-Python AST-to-Z3 symbolic verification for isolated Python laws.**

Documentation: [https://faycalraghibi.github.io/tadasu/](https://faycalraghibi.github.io/tadasu/)

`tadasu` (正す / 糺す — *to verify, correct, or make right*) verifies mathematical invariants on pure, type-annotated Python domain logic using `z3-solver`, while keeping specifications physically separated from the implementation files they govern.

- **Hard trust boundary:** Application modules require **zero** `tadasu` imports. Invariants live in separate `laws.py` files owned by humans and protected via Git `CODEOWNERS` and `tadasu check --locked-against <git-ref>`.
- **Zero execution during verification:** `tadasu` parses each law and its transitive pure-Python call graph via Python's built-in `ast` module—never importing or executing project code.
- **Exact Python semantics:** Models arbitrary-precision `int`, `bool`, `enum.Enum`, `enum.IntEnum`, `typing.Literal`, `@dataclass(frozen=True)`, `typing.NamedTuple`, exact Python negative floor division (`//`) and modulo (`%`), `ZeroDivisionError`, reachable `raise` paths, and two-query vacuity detection (`VACUOUS` vs `PROVED`).
- **Transitive Merkle AST caching:** Unchanged function graphs re-verify in milliseconds from `.tadasu_cache/`.

## Installation

`tadasu` requires Python 3.11+ and depends only on `z3-solver` at runtime:

```bash
pip install tadasu
```

## Quickstart

### 1. Write pure application logic (`billing/pricing.py`)

No `tadasu` import anywhere in application code:

```python
from dataclasses import dataclass
from enum import Enum

MAX_DISCOUNT_BPS = 5_000  # 50.00%


class Tier(Enum):
    FREE = "free"
    PRO = "pro"


@dataclass(frozen=True)
class Quote:
    subtotal_cents: int
    discount_cents: int
    total_cents: int


def clamp(val: int, lo: int, hi: int) -> int:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def build_quote(tier: Tier, unit_cents: int, qty: int, discount_bps: int) -> Quote:
    if unit_cents < 0 or qty <= 0:
        raise ValueError("invalid line item")
    # Bug: fails to clamp negative discount_bps
    effective_bps = 0 if tier == Tier.FREE else min(discount_bps, MAX_DISCOUNT_BPS)
    subtotal = unit_cents * qty
    discount = (subtotal * effective_bps) // 10_000
    return Quote(
        subtotal_cents=subtotal,
        discount_cents=discount,
        total_cents=subtotal - discount,
    )
```

### 2. Write isolated invariants (`billing/laws.py`)

```python
from billing.pricing import Tier, build_quote
from tadasu import law, require


@law
def law_total_conservation_and_bounds(
    tier: Tier, unit_cents: int, qty: int, discount_bps: int
) -> None:
    require(0 <= unit_cents <= 1_000_000)
    require(1 <= qty <= 10_000)
    require(-1_000 <= discount_bps <= 20_000)

    q = build_quote(tier, unit_cents, qty, discount_bps)
    assert q.total_cents + q.discount_cents == q.subtotal_cents
    assert 0 <= q.total_cents <= q.subtotal_cents


@law
def law_free_tier_never_discounted(unit_cents: int, qty: int, discount_bps: int) -> None:
    require(0 <= unit_cents <= 100_000)
    require(1 <= qty <= 1_000)
    q = build_quote(Tier.FREE, unit_cents, qty, discount_bps)
    assert q.discount_cents == 0
```

### 3. Verify and fix

```bash
tadasu check
```

```text
FALSIFIED   billing/laws.py::law_total_conservation_and_bounds (billing/laws.py:6) (38.4ms)
  Failure (AssertionFailed) at billing/laws.py:15: 0 <= q.total_cents <= q.subtotal_cents
  Counterexample: tier = Tier.PRO, unit_cents = 100, qty = 1, discount_bps = -1000
PROVED      billing/laws.py::law_free_tier_never_discounted (billing/laws.py:19) (14.2ms)
Summary: 2 total | 1 proved | 1 falsified | 0 vacuous | 0 unknown | 0 unsupported | 0 cached (52.6ms)
```

Replace `min(discount_bps, MAX_DISCOUNT_BPS)` with `clamp(discount_bps, 0, MAX_DISCOUNT_BPS)` and run `tadasu check` again—both laws return `PROVED`, and subsequent runs serve verdicts from `.tadasu_cache/`.

## CLI Reference & Exit Codes

```text
tadasu check [PATHS...]
  --json                      Emit machine-readable JSON report to stdout
  --timeout-ms <INT>          Per-law Z3 timeout in ms (default: 2000)
  --no-cache                  Bypass reading and writing .tadasu_cache
  --cache-dir <PATH>          Override verdict cache directory
  --locked-against <GIT_REF>  Abort with exit code 3 if any law file differs from GIT_REF
  --root <DIR>                Additional module resolution root (repeatable)

tadasu cache-clear [--cache-dir <PATH>] [--json]
tadasu --version
```

| Verdict | Meaning | Counts as Pass? |
|---|---|---|
| `PROVED` | Preconditions are satisfiable and Z3 proved `unsat` for every failure path. | Yes |
| `FALSIFIED` | Z3 found a counterexample satisfying preconditions that fails an `assert`, divides by zero, or hits `raise`. | No |
| `VACUOUS` | Preconditions (`require`) are contradictory (satisfied by zero inputs). | No |
| `UNKNOWN` | Z3 timed out or returned `unknown`. | No |
| `UNSUPPORTED` | A law or reachable dependency uses Python constructs outside the v1 subset. | No |

**Process exit codes:**

- `0`: All discovered laws returned `PROVED` (with at least one law checked).
- `1`: One or more laws returned `FALSIFIED` or `VACUOUS`.
- `2`: Zero `FALSIFIED` / `VACUOUS` laws, and one or more laws returned `UNKNOWN` or `UNSUPPORTED`.
- `3`: Operational error (syntax error, unresolved import, zero laws discovered, invalid CLI arguments/config, or `--locked-against` tamper violation).

## Documentation

Read the hosted Sphinx documentation at [https://faycalraghibi.github.io/tadasu/](https://faycalraghibi.github.io/tadasu/), or build it locally:

```bash
pip install -e ".[docs]"
python -m sphinx -W -b html docs docs/_build/html
```

Or with `uv`:

```bash
uv run python -m sphinx -W -b html docs docs/_build/html
```

Open `docs/_build/html/index.html` for the full guide covering law authoring, the v1 supported Python subset, exact floor-division semantics, Git `CODEOWNERS` / CI workflows, and the Python API reference.
