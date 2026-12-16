Writing Laws
============

Laws are ordinary, type-annotated Python functions checked statically by
``tadasu``. Because they remain valid Python, you can also import and run them
directly under ``pytest`` or ``Hypothesis`` if desired.

Law Discovery Conventions
-------------------------

When ``tadasu check`` runs without explicit file paths, it recursively scans the
current directory—skipping ``.git``, ``.venv``, ``venv``, ``__pycache__``,
``.tadasu_cache``, ``build``, ``dist``, ``docs``, ``.tox``, ``.mypy_cache``,
and ``.pytest_cache``—for files matching:

- ``laws.py``
- ``*_laws.py``
- ``laws/**/*.py``

Inside each discovered file, ``tadasu`` collects every top-level function that
either:

- is decorated with ``@law`` or ``@law(timeout_ms=...)``, or
- has a name starting with ``law_`` (even without ``@law``).

.. code-block:: python

   from tadasu import law, require

   @law(timeout_ms=5000)
   def check_quota_bounds(used: int, limit: int) -> None:
       require(limit >= 0)
       require(0 <= used <= limit)
       assert limit - used >= 0

   def law_addition_commutes(a: int, b: int) -> None:
       assert a + b == b + a

If you pass explicit file or directory paths to ``tadasu check path/to/file.py``,
explicit ``.py`` files are checked directly even if they do not follow the
``laws.py`` naming convention.

Preconditions (``require``) and Proof Obligations (``assert``)
--------------------------------------------------------------

``require(condition)`` adds an assumption on the current execution path.
Multiple ``require(...)`` calls conjoin along the path. At Python runtime,
``require(False)`` raises :exc:`tadasu.AssumptionRejected`.

``assert <expr>`` (with an optional message string ``assert <expr>, "reason"``)
declares a proof obligation. Every reachable ``assert``—inside the law itself
or inside any helper function it calls—must hold for all inputs that satisfy
the preceding ``require(...)`` conditions.

.. important::

   ``require(...)`` follows **sequential Python execution order**. A division by
   zero or explicit ``raise`` executed *before* a ``require(...)`` call is not
   guarded by that later ``require(...)``:

   .. code-block:: python

      @law
      def law_wrong_order(x: int) -> None:
          y = 10 // x       # Falsified with x = 0 before require(x > 0) runs
          require(x > 0)
          assert y <= 10

   Always place ``require(...)`` preconditions before calling functions that rely
   on them.

Algebraic and Relational Laws
-----------------------------

Strong laws state general mathematical properties across one or more calls rather
than duplicating implementation logic.

Conservation
~~~~~~~~~~~~

Verify quantities are neither created nor destroyed (e.g., splitting a total
into buckets or fees):

.. code-block:: python

   @law
   def law_split_conserves_total(amount: int, fee_bps: int) -> None:
       require(0 <= amount <= 1_000_000)
       require(0 <= fee_bps <= 10_000)
       fee = compute_fee(amount, fee_bps)
       net = compute_net(amount, fee_bps)
       assert fee + net == amount

Idempotence
~~~~~~~~~~~

Applying an operation twice yields the same result as applying it once:

.. code-block:: python

   @law
   def law_clamp_idempotent(x: int, lo: int, hi: int) -> None:
       require(lo <= hi)
       once = clamp(x, lo, hi)
       twice = clamp(once, lo, hi)
       assert twice == once

Monotonicity
~~~~~~~~~~~~

Increasing an input never decreases (or never increases) the output:

.. code-block:: python

   @law
   def law_quote_monotone_in_unit_price(
       tier: Tier, p1: int, p2: int, qty: int, discount_bps: int
   ) -> None:
       require(0 <= p1 <= p2 <= 100_000)
       require(1 <= qty <= 1_000)
       require(0 <= discount_bps <= 10_000)
       q1 = build_quote(tier, p1, qty, discount_bps)
       q2 = build_quote(tier, p2, qty, discount_bps)
       assert q1.total_cents <= q2.total_cents

Commutativity and Symmetry
~~~~~~~~~~~~~~~~~~~~~~~~~~

Order-independent operations produce equal structural records or scalars:

.. code-block:: python

   @law
   def law_merge_quotas_commutative(a: Quota, b: Quota) -> None:
       assert merge_quotas(a, b) == merge_quotas(b, a)

Avoiding ``VACUOUS`` Laws
-------------------------

If the conjunction of ``require(...)`` conditions cannot be satisfied by any
input, an implication ``False => assertion`` would trivially hold. ``tadasu``
runs a dedicated second Z3 query to catch contradictory preconditions and
reports ``VACUOUS`` (exit code ``1``):

.. code-block:: python

   @law
   def law_impossible_range(x: int) -> None:
       require(x > 100)
       require(x < 50)   # Contradictory -> VACUOUS, never PROVED
       assert x == 0

When you see ``VACUOUS``, inspect every ``require(...)`` and any domain bounds
on ``IntEnum`` or ``Literal[...]`` parameters to confirm at least one valid input
tuple exists.

``tadasu`` also checks that **every** ``assert`` written in the law body can be
reached by some valid input. An assertion inside a branch the preconditions rule
out, or after an unconditional ``return``, proves nothing, so the law is
``VACUOUS`` and the diagnostic points at that assertion:

.. code-block:: python

   @law
   def law_dead_branch(x: int) -> None:
       require(x > 5)
       if x < 3:
           assert x == 99   # unreachable -> VACUOUS, never PROVED

Assertions inside helper functions are not checked for reachability, since
defensive checks there are often unreachable by design.

Bounding Non-Linear Arithmetic for Fast Proofs
----------------------------------------------

Linear integer arithmetic (addition, subtraction, multiplication by constants,
comparisons, enums, and frozen records) solves in a few milliseconds. Symbolic
multiplication (``unit_cents * qty``), floor division (``//``), and modulo
(``%``) involve non-linear integer arithmetic (NIA) in Z3.

To keep proofs fast and prevent ``UNKNOWN`` timeouts:

1. **Prefer integer minor units** (cents, basis points, seconds) over fractions.
2. **Bound multiplicative variables** with realistic domain ranges via
   ``require(...)`` (for example ``require(0 <= unit_cents <= 1_000_000)`` and
   ``require(1 <= qty <= 10_000)``).
3. **Raise the timeout selectively** on harder laws with
   ``@law(timeout_ms=5000)`` or globally via ``--timeout-ms`` or
   ``[tool.tadasu].timeout_ms`` in ``pyproject.toml``.

When the main query returns ``unknown``, ``tadasu`` retries the counterexample
search with integer inputs boxed to ``[-8, 8]``, ``[-64, 64]``, and
``[-1024, 1024]`` (a separate budget equal to the law timeout). Bounds only add
constraints, so any model found is a genuine counterexample and the law is
``FALSIFIED``; otherwise it stays ``UNKNOWN`` and the diagnostic states the
largest box with no counterexample. ``UNKNOWN`` is never upgraded to ``PROVED``.
