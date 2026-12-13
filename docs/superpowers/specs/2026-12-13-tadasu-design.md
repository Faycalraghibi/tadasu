# `tadasu` v1 Design Specification

**Date:** 2026-12-13  
**Package:** `tadasu` (正す / 糺す — to verify, correct, or make right)  
**Status:** Draft for Review

---

## 1. Intent and Why

Modern Python teams—and especially workflows using AI coding agents—move faster than hand-written example tests (`pytest`) can guard against subtle boundary and logic bugs. Property-based testing (`Hypothesis`) samples random inputs without proving absence of bugs, while inline contract tools (`CrossHair`, `deal`, `icontract`) co-locate specifications inside the exact implementation files that developers and coding agents modify.

`tadasu` brings **Bend 2's separated `LAWS` verification model** to standard Python (`pip install tadasu`):

1. **Hard trust boundary between rules and implementation:** Pure business logic stays in ordinary `.py` modules with zero `tadasu` imports. Unbreakable invariants live in separate `laws.py` files owned by humans and locked via Git `CODEOWNERS` or `tadasu check --locked-against <git-ref>`. Neither a rushed refactor nor an autonomous coding agent can make checks pass by weakening the specification.
2. **Closed-subset static AST-to-Z3 compilation:** `tadasu` parses both the law and its transitive pure-Python call graph using Python's built-in `ast` module—never importing or executing untrusted implementation modules during verification—and lowers a small, well-defined, typed subset of Python directly into `z3-solver` constraints.
3. **Honest, explicit verdicts in milliseconds:** Every law produces a strict mathematical status (`PROVED`, `FALSIFIED`, `VACUOUS`, `UNKNOWN`, or `UNSUPPORTED`) backed by transitive Merkle AST caching and deterministic exit codes for CI pipelines and agent loops.

> **Note on design calls:** Items tagged **[Builder Call]** below were settled during specification authoring where the initial Idea Note left implementation choices open, so they can be reviewed explicitly.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals (v1)
- Verify pure, typed Python domain logic (pricing, quotas, access control, state machines, algebraic/relational properties across multiple function calls) against isolated `laws.py` specifications.
- Require **zero runtime dependency on `tadasu` in production application modules** (`pricing.py` does not import `tadasu`).
- Preserve **100% semantic fidelity** between Python and Z3 for every construct in the supported subset (including negative floor division `//`, floor modulo `%`, `ZeroDivisionError`, explicit `raise` paths, `bool`-as-`int` arithmetic, chained comparisons, and short-circuit boolean guards).
- Detect **vacuous laws** (contradictory preconditions satisfied by zero inputs) so a broken rule never masquerades as `PROVED`.
- Re-check unchanged function graphs in `< 20 ms` via transitive Merkle AST caching, and verify typical linear/record business laws in `< 500 ms`.
- Ship complete **Sphinx documentation** covering philosophy, quickstart, writing laws, the exact supported Python subset, CI/agent lock workflows, and auto-generated API/CLI reference.

### Non-Goals (v1)
- Verifying I/O, network/database calls, async functions, threads, global state mutation, or web framework handlers.
- Supporting loops (`for`, `while`), recursion, dynamic collections (`list`, `dict`, `set`), floating-point `float` / IEEE-754 rounding (`int` cents or basis points are recommended for pricing), inheritance hierarchies, closures, or arbitrary standard-library C extensions.
- Acting as a general-purpose runtime fuzzing framework (laws *are* valid executable Python functions so teams may also run them with `pytest`/`Hypothesis` if desired, **[Builder Call]**).

### Anti-Goals (Failure Modes Even If Technically Working)
- **Silent unsoundness:** Returning `PROVED` by approximating an unsupported construct, ignoring division-by-zero paths, using Z3's Euclidean division semantics for negative divisors instead of Python's floor division, or accepting contradictory preconditions.
- **Requiring non-Python syntax or heavy external runtimes:** No custom DSL parser, no modified Python interpreter, no JVM/Viper/Lean installation beyond `pip install tadasu` (which pulls `z3-solver`).
- **False cache hits:** Returning a cached `PROVED` verdict when a transitively imported helper function, `Enum`, `@dataclass(frozen=True)`, or module-level constant changed in another file.

---

## 3. Authoring Laws (`laws.py` Public Surface) — [Builder Call]

Laws are written in standard, type-annotated Python files discovered by filename convention (`laws.py`, `*_laws.py`, or `laws/**/*.py`).

### 3.1 Public Python Imports (`tadasu`)
- `@law` / `@law(*, timeout_ms: int | None = None)`: Decorator marking a top-level function as a formal law. For ergonomics matching `pytest`, any top-level function named `law_*` in a discovered law file is also collected even without `@law` (using the default timeout).
- `require(condition: bool) -> None`: Declares a path precondition (assumption). Multiple `require(...)` calls conjoin along the execution path. At ordinary Python runtime, `require(False)` raises `tadasu.AssumptionRejected`, keeping law functions executable standard Python.
- Standard `assert <condition>` (with optional string message `assert <condition>, "msg"`): Declares a proof obligation. A law may contain one or more `assert` statements; every reachable `assert` must hold for all inputs satisfying `require(...)`.

### 3.2 Example
```python
# billing/pricing.py  (zero tadasu imports)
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
    effective_bps = 0 if tier == Tier.FREE else clamp(discount_bps, 0, MAX_DISCOUNT_BPS)
    subtotal = unit_cents * qty
    discount = (subtotal * effective_bps) // 10_000
    return Quote(
        subtotal_cents=subtotal,
        discount_cents=discount,
        total_cents=subtotal - discount,
    )
```

```python
# billing/laws.py  (human-owned, locked in Git)
from tadasu import law, require
from billing.pricing import Tier, build_quote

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

---

## 4. Supported Python Subset (v1)

Every AST node in a law and its reachable call graph must belong to the closed table below. Any node outside this table immediately halts lowering for that law and yields `UNSUPPORTED` with exact `file:line:col` diagnostics.

### 4.1 Supported Types (**[Builder Call]** expanding minimal `int`/`bool` with zero-loop algebraic types)

| Python Type | Z3 Representation | Constraints & Rules |
|---|---|---|
| `int` | `z3.IntSort()` | Unbounded mathematical integer (matches Python arbitrary-precision `int`). |
| `bool` | `z3.BoolSort()` | Coerced to `z3.If(b, 1, 0)` in integer arithmetic (`True + True == 2`) and `x != 0` when `int` appears in boolean context. |
| `enum.Enum` / `enum.IntEnum` | `z3.EnumSort` (for `Enum`) or bounded `z3.IntSort` + member constants (for `IntEnum`) | Must have $\ge 1$ static constant members; no custom methods referenced. `IntEnum` participates in integer arithmetic/comparisons per Python semantics. |
| `typing.Literal[...]` | `z3.EnumSort` (for homogeneous `str` literals) or finite disjunction constraint (for `int` / `bool` literals) | Mixed-kind `Literal["a", 1]` is `UNSUPPORTED` in v1. |
| `@dataclass(frozen=True)` and `typing.NamedTuple` | `z3.Datatype` (1 constructor, typed field projections) | Must be immutable (`frozen=True` required for `@dataclass`), no base-class inheritance (other than `NamedTuple`), no `__post_init__`, all fields annotated with supported v1 types. Supports constructor calls (positional & keyword, plus immutable field default literals), attribute reads (`obj.field`), and structural `==` / `!=`. |

*Explicitly `UNSUPPORTED` types in v1:* `float`, `Decimal`, `str` (except inside `Literal[...]`, `Enum` member values, `assert` messages, and `raise` arguments), `bytes`, `None` / `Optional[T]`, `Union`, `list`, `dict`, `set`, `tuple` (other than `NamedTuple`), mutable classes, `Callable`, generics.

### 4.2 Supported Statements & Expressions

- **Parameters & Annotations:** All parameters of laws and called functions must have supported type annotations; called helper functions must have a supported return type annotation (`law` functions may omit `-> None` or annotate `-> None`). `*args`, `**kwargs` are `UNSUPPORTED` (default parameter values that are supported constant expressions are allowed, **[Builder Call]**).
- **Bindings & Control Flow:**
  - `x = expr` and `x: T = expr` (including variable reassignment across `if / elif / else` branches via functional SSA path merging; rebinding a variable name to an *incompatible* static type is `UNSUPPORTED`).
  - `if / elif / else` statements (including early `return` inside branches) and conditional expressions `a if cond else b`.
  - `return expr` in helper functions; `require(cond)` and `assert cond` in law functions (helper functions may also contain `assert cond`, which acts as an internal safety obligation, **[Builder Call]**).
  - `pass` and docstring string-literal expression statements (ignored).
  - `raise SomeException(...)`: Modeled as an explicit **exception/abort path** under the active path condition—NOT `UNSUPPORTED` (**[Builder Call]**). If an implementation function has a defensive guard (`if qty <= 0: raise ValueError(...)`) and the law's `require(qty >= 1)` makes that branch unreachable, verification succeeds (`PROVED`). If any input satisfying `require(...)` can reach `raise`, the law is `FALSIFIED` with counterexample and failure kind `UnhandledException`. `try / except` blocks are `UNSUPPORTED` in v1.
- **Operators & Built-ins:**
  - Arithmetic: `+`, `-`, `*`, unary `+`, unary `-`, floor division `//`, floor modulo `%`, `**` *only* when the exponent is an integer literal in `0..8` (unrolled to multiplication; symbolic or negative exponent is `UNSUPPORTED`). True float division `/` and bitwise operators (`&`, `|`, `^`, `~`, `<<`, `>>`) are `UNSUPPORTED`.
  - Built-ins: `abs(x)`, `min(a, b, ...)`, `max(a, b, ...)` (2+ positional arguments of `int`/`bool`/`IntEnum`), `bool(x)`, `int(b)` on `int`/`bool`/`IntEnum`.
  - Comparisons: `==`, `!=`, `<`, `<=`, `>`, `>=` (including Python chained comparisons `a <= b < c`, lowered without duplicating stateful terms), plus `is` / `is not` *only* when comparing against `bool` literals (`True`, `False`) or `Enum` members.
  - Boolean logic: `and`, `or`, `not` with **exact left-to-right short-circuit path guarding**.
- **Cross-Module Pure References:**
  - Direct calls to local or project-imported pure functions (resolved statically from project source roots; stdlib imports allowed only for `dataclasses.dataclass`, `enum.Enum`, `enum.IntEnum`, `typing.*`, and `tadasu.*`).
  - Recursion or mutual recursion in the call graph is rejected statically as `UNSUPPORTED` (call graph must be a DAG).
  - Module-level immutable constants: simple module-level assignments (`RATE = 500` or `RATE: Final[int] = 500`) whose RHS is a pure constant expression and whose name is assigned once at module top level. Referencing any module global assigned more than once or mutated via `global` is `UNSUPPORTED`.

### 4.3 Trust Boundary Caveat
Because Python does not enforce type annotations at runtime, a `PROVED` verdict means: *"For all runtime arguments strictly conforming to the declared static types (excluding custom subclasses that override arithmetic/equality dunders), every assertion holds and no exception is raised."* This scope statement is documented prominently in CLI help and Sphinx docs.

---

## 5. Verification Engine & Exact Lowering Semantics

### 5.1 Two-Query Proof Protocol (Preventing Vacuous Proofs)

For each law with symbolic parameters $\vec{x}$, lowering produces:
- Domain constraints $D(\vec{x})$ (e.g., `IntEnum` / `Literal` membership bounds),
- Accumulated precondition predicate $P(\vec{x})$ (conjunction of `require` conditions along non-aborting law setup; note a crash *before* a `require` is still a safety violation prior to that `require`),
- Auxiliary solver definitions $W(\vec{x}, \vec{w})$ (witness variables for floor division/modulo),
- Safety & assertion obligations $\{O_1(\vec{x}, \vec{w}), \dots, O_k(\vec{x}, \vec{w})\}$, where each $O_i$ is `Implies(path_guard_i, condition_i)` covering division-by-zero checks, unreachable-`raise` obligations, helper `assert`s, and law `assert`s in source order.

`tadasu` runs two Z3 queries per law (within the law's configured `timeout_ms`, default `2000 ms`, **[Builder Call]**):

1. **Precondition Satisfiability (Vacuity Check):**
   Check satisfiability of $D(\vec{x}) \land W(\vec{x}, \vec{w}) \land P(\vec{x})$ (assuming no pre-`require` safety failure).
   - If `unsat`: return **`VACUOUS`** (zero valid inputs satisfy `require(...)`).
   - If `unknown`: return **`UNKNOWN`** (reason: solver timed out or returned unknown during precondition check).
2. **Negated Obligation Check (Counterexample Search):**
   Check satisfiability of:
   $$D(\vec{x}) \land W(\vec{x}, \vec{w}) \land P(\vec{x}) \land \neg \bigwedge_{i=1}^{k} O_i(\vec{x}, \vec{w})$$
   - If `unsat`: return **`PROVED`**.
   - If `sat`: extract Z3 model, reconstruct typed Python argument values for $\vec{x}$, identify the **first** failing obligation $O_i$ in execution order, and return **`FALSIFIED`** with exact counterexample, failing location, failure kind (`AssertionFailed`, `ZeroDivisionError`, or `UnhandledException`), and concrete expression value(s).
   - If `unknown`: return **`UNKNOWN`** (reason: timeout or undecidable non-linear arithmetic).

*(Note: if a failure obligation triggers *before* a subsequent `require(...)` call—e.g. `y = 10 // x; require(x > 0)`—each `require` at step $j$ only guards obligations *after* step $j$, matching sequential Python execution! Formally, let $R_j$ be the conjunction of `require` conditions prior to obligation $O_i$; then $O_i$ is checked under $R_{\text{before}(i)}$, so `10 // x` before `require(x > 0)` rightly fails on `x = 0`.)*

### 5.2 Exact Python Floor Division (`//`) and Floor Modulo (`%`)
Z3's built-in integer `div` and `mod` implement Boute's Euclidean division ($0 \le r < |b|$), which diverges from Python's floor division when the divisor $b < 0$ (`7 // -2 == -4` and `7 % -2 == -1` in Python, vs `-3` and `1` in Z3) and treats `b == 0` as an uninterpreted total function.

For every reachable `a // b` or `a % b` expression under path guard $G$:
1. Emit safety obligation: $\text{Implies}(G, b \neq 0)$ (tagged `ZeroDivisionError` at node span).
2. Introduce fresh `z3.Int` witness variables $q, r$ and add auxiliary definition to $W$:
   $$\text{Implies}\Big(G \land b \neq 0,\; a = b \cdot q + r \;\land\; \big((b > 0 \implies 0 \le r < b) \land (b < 0 \implies b < r \le 0)\big)\Big)$$
3. Substitute $q$ as the value of `a // b` and $r$ as the value of `a % b`.

This encoding is 100% faithful to Python across all positive, negative, and zero operands for both constant and symbolic divisors.

---

## 6. Static Resolution & Transitive Merkle AST Cache

### 6.1 Pure-AST Dependency Slicing
- `tadasu` resolves imports statically relative to discovered source roots (`src/`, current working directory, or configured `PYTHONPATH` / `pyproject.toml` `[tool.tadasu]`) using `ast.parse` without `importlib` execution.
- Only the **reachable slice** from each law is inspected. An implementation module may contain impure functions (e.g., logging or DB helpers) alongside pure domain functions; as long as a law's transitive call graph only touches pure definitions in the v1 subset, verification succeeds.

### 6.2 Function-Level Merkle Caching (`.tadasu_cache/`) — [Builder Call]
- Each AST definition (law, helper function, `Enum`, frozen `@dataclass`/`NamedTuple`, module constant) is canonicalized by stripping docstrings, comments, and line/column metadata while preserving identifier names, resolved symbol targets, type annotations, operators, and literal types/values (`1` vs `True` distinguished!).
- Each definition's Merkle digest is `SHA-256` over its canonical AST plus the sorted Merkle digests of all symbols it directly references.
- A law's cache key is:
  `SHA256(CACHE_SCHEMA_VERSION, tadasu_version, z3_version, timeout_ms, law_merkle_digest)`
- Cache entries are stored as atomic JSON files in `.tadasu_cache/v1/<prefix>/<digest>.json` (excluding `UNKNOWN` due to transient CPU timeouts only if `--retry-unknown` is passed; by default, deterministic verdicts `PROVED`, `FALSIFIED`, `VACUOUS`, and `UNSUPPORTED` are cached, while timeout-induced `UNKNOWN` is **not** cached so cold-CPU spikes don't stick, **[Builder Call]**).

---

## 7. CLI, Git Guardrail, JSON Schema, and Exit Codes

### 7.1 CLI Interface (`tadasu`)
Implemented with Python's stdlib `argparse` (keeping runtime dependencies strictly limited to `z3-solver`, **[Builder Call]**):

```text
tadasu check [PATHS...]
  --json                      Emit machine-readable JSON report to stdout
  --timeout-ms <INT>          Default per-law Z3 timeout in ms (default: 2000)
  --no-cache                  Bypass reading/writing .tadasu_cache
  --cache-dir <PATH>          Override cache directory (default: .tadasu_cache)
  --locked-against <GIT_REF>  Fail immediately if any discovered law file differs from GIT_REF
  --root <PATH>               Additional module resolution root (repeatable)

tadasu cache-clear [--cache-dir <PATH>]
tadasu --version
```

- **Path Discovery:** If `PATHS` is omitted, `tadasu check` recursively scans the current directory (ignoring `.git`, `.venv`, `venv`, `__pycache__`, `.tadasu_cache`, `build`, `dist`, `docs/_build`, `.tox`, `.mypy_cache`, `.pytest_cache`) for `laws.py`, `*_laws.py`, and `laws/**/*.py`. If `PATHS` includes explicit files or directories, those files/directories are used.
- **Git Tamper Lock (`--locked-against <GIT_REF>`):** Runs `git status --porcelain` / `git diff --name-status <GIT_REF> -- <discovered_law_files>` (plus checking deleted `laws.py` files present in `<GIT_REF>`!). If any law file was modified, added, renamed, or deleted relative to `<GIT_REF>`, `tadasu` aborts before or alongside verification with exit code `3` and an explicit tamper error—blocking AI coding agents from altering rules during an automated edit-check loop.

### 7.2 Verdict Statuses & Exit Codes (**[Builder Call]**)

| Verdict | Meaning | Counts as Pass? |
|---|---|---|
| `PROVED` | Preconditions are satisfiable AND Z3 proved `unsat` for all failure paths/assertions. | **Yes** |
| `FALSIFIED` | Z3 found a concrete input satisfying preconditions that fails an `assert` or raises an exception. | No |
| `VACUOUS` | Preconditions (`require`) are contradictory—no valid input exists. | No |
| `UNKNOWN` | Z3 timed out or returned `unknown` (e.g., hard non-linear integer polynomial). | No |
| `UNSUPPORTED` | Law or reachable dependency uses a Python construct outside the v1 subset. | No |

**Strict Process Exit Codes:**
- `0`: Every discovered law returned `PROVED` (and $\ge 1$ law was checked).
- `1`: $\ge 1$ law returned `FALSIFIED` or `VACUOUS`.
- `2`: Zero `FALSIFIED`/`VACUOUS` laws, and $\ge 1$ law returned `UNKNOWN` or `UNSUPPORTED`.
- `3`: Tooling/operational error (syntax error, unresolved import, zero laws discovered, invalid CLI arguments, or `--locked-against` tamper violation).

### 7.3 JSON Output Contract (`--json`)
```json
{
  "schema_version": "1.0",
  "tool_version": "0.1.0",
  "ok": false,
  "exit_code": 1,
  "summary": {
    "total": 2,
    "proved": 1,
    "falsified": 1,
    "vacuous": 0,
    "unknown": 0,
    "unsupported": 0,
    "cached": 1,
    "duration_ms": 48.2
  },
  "results": [
    {
      "law_id": "billing/laws.py::law_total_conservation_and_bounds",
      "file": "billing/laws.py",
      "line": 5,
      "status": "FALSIFIED",
      "cached": false,
      "duration_ms": 44.1,
      "failure": {
        "kind": "AssertionFailed",
        "file": "billing/laws.py",
        "line": 14,
        "expression": "0 <= q.total_cents <= q.subtotal_cents",
        "message": null,
        "counterexample": {
          "tier": "Tier.PRO",
          "unit_cents": 100,
          "qty": 1,
          "discount_bps": 5000
        }
      },
      "diagnostic": null
    }
  ]
}
```

---

## 8. Package Architecture & Sphinx Documentation

### 8.1 Project & Dependency Constraints (**[Builder Call]**)
- **Python Version:** `>=3.11` (compatible up through Python 3.14+).
- **Runtime Dependencies:** *Only* `z3-solver>=4.13.0`. CLI, AST parsing, ANSI terminal formatting (respecting `NO_COLOR` and non-TTY stdout), JSON serialization, and Git subprocess invocation use Python's standard library.
- **Dev & Docs Optional Extras (`pyproject.toml`):**
  - `[project.optional-dependencies] dev = ["pytest>=8.0", "mypy>=1.10"]`
  - `[project.optional-dependencies] docs = ["sphinx>=8.0", "furo>=2024.8.6", "sphinx-copybutton>=0.5.2"]`
- **Source Layout:** Standard `src/tadasu/` package layout with PEP 561 `py.typed` marker.

### 8.2 Sphinx Documentation Suite (`docs/`)
Sphinx documentation lives in `docs/` (with `exclude_patterns = ["_build", "superpowers", "Thumbs.db", ".DS_Store"]` in `docs/conf.py` so internal design/planning artifacts never pollute public HTML builds) and must build cleanly with `sphinx-build -W -b html docs docs/_build/html` (warnings as errors):

1. **`docs/index.rst`** — Value proposition, Bend 2 `LAWS` lineage, architecture overview, and honest comparison matrix (`pytest` vs `Hypothesis` vs `CrossHair` vs `deal` vs `tadasu`).
2. **`docs/quickstart.rst`** — End-to-end tutorial: installing `tadasu`, writing a pure module and `laws.py`, reading a `FALSIFIED` counterexample, fixing the bug to reach `PROVED`, and inspecting cache hits.
3. **`docs/writing_laws.rst`** — Authoring guide: `@law`, `require`, `assert`, relational/multi-call algebraic laws (idempotence, monotonicity, conservation, commutativity), avoiding `VACUOUS` preconditions, and bounding inputs to keep non-linear `price * qty` arithmetic fast.
4. **`docs/supported_subset.rst`** — Exact reference specification of the v1 Python subset, type table, Python floor division vs SMT Euclidean division explanation, defensive `raise` behavior, and the static-type runtime trust boundary.
5. **`docs/ci_and_agents.rst`** — Protecting `laws.py` with Git `CODEOWNERS`, running `tadasu check --locked-against origin/main` in GitHub Actions and local AI coding agent loops, `--json` schema specification, and exit codes.
6. **`docs/api.rst`** — `sphinx.ext.autodoc` + `napoleon` reference for `tadasu` public Python API (`law`, `require`, `AssumptionRejected`, `Verdict`, `LawResult`, `CheckReport`, `check_paths`) and full CLI flag reference.

---

## 9. What Is Left to the Builder

- Internal module boundaries inside `src/tadasu/` (e.g., splitting discovery, symbol/import resolution, type environment, SSA/path-guarded AST lowering, Z3 model decoding, caching, Git lock check, and terminal/JSON reporters into focused single-responsibility modules).
- Internal SSA / path-condition representation when merging variables rebound across `if / elif / else` branches with early `return` statements (provided observable Z3 constraints match Python sequential execution identically).
- Exact terminal typography and column alignment (provided output is scannable, respects `NO_COLOR` / non-TTY pipes, shows file:line, verdict, counterexample arguments, failing expression, and summary counts).
