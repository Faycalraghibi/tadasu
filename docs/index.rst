tadasu
======

**Pure-Python AST-to-Z3 symbolic verification for isolated Python laws.**

``tadasu`` (正す / 糺す — *to verify, correct, or make right*) checks mathematical
invariants on pure, type-annotated Python domain logic using ``z3-solver``, while
keeping specifications physically separated from the implementation files they govern.

Why Separated Verification?
---------------------------

Example-based tests (``pytest``) check only the inputs a developer happened to
write down. Property-based tests (``Hypothesis``) sample random values without
proving the absence of boundary failures. Inline contract tools (``CrossHair``,
``deal``, ``icontract``) live inside the implementation files themselves—so a
rushed refactor or an autonomous coding agent can pass checks by weakening the
contract alongside the bug.

Inspired by **Bend 2's separated LAWS model**, ``tadasu`` enforces three
guarantees:

1. **Hard trust boundary:** Application modules (for example ``billing/pricing.py``)
   have **zero** dependency on ``tadasu``. Invariants live in separate
   ``laws.py`` files owned by humans and locked via Git ``CODEOWNERS`` or
   ``tadasu check --locked-against <git-ref>``.
2. **Closed-subset static AST-to-Z3 compilation:** ``tadasu`` parses each law
   and its transitive pure-Python call graph using Python's built-in ``ast``
   module—never importing or executing project code—and lowers a closed,
   statically typed subset directly into ``z3-solver`` constraints.
3. **Honest verdicts and Merkle caching:** Every law produces an explicit verdict
   (``PROVED``, ``FALSIFIED``, ``VACUOUS``, ``UNKNOWN``, or ``UNSUPPORTED``)
   with exact Python floor-division semantics, vacuity detection, and transitive
   SHA-256 Merkle AST caching under ``.tadasu_cache/``.

Architecture Overview
---------------------

Each ``tadasu check`` invocation runs a six-stage pipeline:

.. code-block:: text

   laws.py / *_laws.py / laws/**/*.py
        │
        ▼
   1. Discovery        (ast.parse law signatures & [tool.tadasu] config)
        │
        ▼
   2. Tamper Lock      (--locked-against <git-ref> vs working tree)
        │
        ▼
   3. AST Resolver     (static transitive DAG slice, zero importlib execution)
        │
        ▼
   4. Merkle Cache     (SHA-256 over canonical AST + transitive dependency digests)
        │
        ▼
   5. SSA Lowering     (path-guarded Z3 constraints + Python // and % witnesses)
        │
        ▼
   6. Solver (Q1: negated obligations, bounded retry on unknown; Q2: precondition satisfiability; Q3: assert reachability)

Comparison with Existing Python Tools
-------------------------------------

.. list-table::
   :header-rows: 1
   :widths: 18 16 16 18 16 16

   * - Tool
     - Guarantee
     - Rule Isolation
     - Execution Model
     - Unchanged Re-check
     - Best Fit
   * - ``pytest``
     - Fixed examples
     - Separate test files
     - Imports & runs code
     - Re-runs Python tests
     - Integration & unit cases
   * - ``Hypothesis``
     - Random sampling
     - Separate test files
     - Runs many examples
     - Re-samples every run
     - Complex data structures
   * - ``CrossHair``
     - Symbolic / SMT
     - Inline docstrings / ``icontract``
     - Imports & traces Python
     - Re-traces per module
     - General Python contracts
   * - ``deal``
     - Runtime + static hints
     - Inline decorators
     - Decorated functions
     - Runtime / AST linter
     - Runtime pre/post checks
   * - ``tadasu``
     - Full SMT proof within the supported subset
     - Separate ``laws.py`` + Git lock
     - Pure AST-to-Z3 (zero import/exec)
     - Transitive Merkle cache (ms)
     - Pure domain math, quotas, pricing, state rules

Documentation Contents
----------------------

.. toctree::
   :maxdepth: 2

   quickstart
   writing_laws
   supported_subset
   ci_and_agents
   api
