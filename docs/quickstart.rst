Quickstart
==========

This walkthrough installs ``tadasu``, writes a pure pricing module with zero
``tadasu`` imports, writes a separate ``laws.py`` specification, catches a real
boundary bug via a Z3 counterexample, fixes the bug to reach ``PROVED``, and
inspects the Merkle verdict cache.

1. Installation
---------------

``tadasu`` requires Python 3.11+ and installs ``z3-solver`` as its only runtime
dependency:

.. code-block:: bash

   pip install tadasu

Confirm the CLI is available:

.. code-block:: bash

   tadasu --version

2. Write Pure Application Code
------------------------------

Create ``billing/pricing.py`` with ordinary typed Python. Notice there is no
``import tadasu`` anywhere in the application module:

.. code-block:: python

   # billing/pricing.py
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
       # Bug: only clamps the upper bound, allowing negative discount_bps!
       effective_bps = 0 if tier == Tier.FREE else min(discount_bps, MAX_DISCOUNT_BPS)
       subtotal = unit_cents * qty
       discount = (subtotal * effective_bps) // 10_000
       return Quote(
           subtotal_cents=subtotal,
           discount_cents=discount,
           total_cents=subtotal - discount,
       )

3. Write an Isolated ``laws.py`` File
-------------------------------------

Create ``billing/laws.py`` to specify the invariants that ``build_quote`` must
satisfy for all valid inputs:

.. code-block:: python

   # billing/laws.py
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
   def law_free_tier_never_discounted(
       unit_cents: int, qty: int, discount_bps: int
   ) -> None:
       require(0 <= unit_cents <= 100_000)
       require(1 <= qty <= 1_000)
       q = build_quote(Tier.FREE, unit_cents, qty, discount_bps)
       assert q.discount_cents == 0

4. Run ``tadasu check`` and Read the Counterexample
---------------------------------------------------

Run verification from the project root:

.. code-block:: bash

   tadasu check

Z3 immediately finds a negative ``discount_bps`` that makes
``q.total_cents`` exceed ``q.subtotal_cents``:

.. code-block:: text

   FALSIFIED   billing/laws.py::law_total_conservation_and_bounds (billing/laws.py:6) (38.4ms)
     Failure (AssertionFailed) at billing/laws.py:16: 0 <= q.total_cents <= q.subtotal_cents
     Counterexample: tier = Tier.PRO, unit_cents = 100, qty = 1, discount_bps = -1000
   PROVED      billing/laws.py::law_free_tier_never_discounted (billing/laws.py:20) (14.2ms)
   Summary: 2 total | 1 proved | 1 falsified | 0 vacuous | 0 unknown | 0 unsupported | 0 cached (52.6ms)

Process exit code is ``1`` because a law was ``FALSIFIED``.

5. Fix the Bug and Re-verify
----------------------------

Update ``build_quote`` in ``billing/pricing.py`` to clamp both bounds:

.. code-block:: python

   effective_bps = 0 if tier == Tier.FREE else clamp(discount_bps, 0, MAX_DISCOUNT_BPS)

Re-run ``tadasu check``:

.. code-block:: text

   PROVED      billing/laws.py::law_total_conservation_and_bounds (billing/laws.py:6) (19.8ms)
   PROVED      billing/laws.py::law_free_tier_never_discounted (billing/laws.py:20) (0.4ms) [cached]
   Summary: 2 total | 2 proved | 0 falsified | 0 vacuous | 0 unknown | 0 unsupported | 1 cached (20.2ms)

Notice two things:

- ``law_total_conservation_and_bounds`` was re-verified because its transitive
  dependency ``build_quote`` changed, and now passes as ``PROVED``.
- ``law_free_tier_never_discounted`` was also re-evaluated if its dependency AST
  changed; on a subsequent run with no code changes, **every** law hits the
  Merkle cache under ``.tadasu_cache/``:

.. code-block:: bash

   tadasu check

.. code-block:: text

   PROVED      billing/laws.py::law_total_conservation_and_bounds (billing/laws.py:6) (0.4ms) [cached]
   PROVED      billing/laws.py::law_free_tier_never_discounted (billing/laws.py:20) (0.3ms) [cached]
   Summary: 2 total | 2 proved | 0 falsified | 0 vacuous | 0 unknown | 0 unsupported | 2 cached (0.7ms)

6. Cache Controls
-----------------

To bypass reading and writing the cache for a single run, pass ``--no-cache``:

.. code-block:: bash

   tadasu check --no-cache

To delete all persisted entries under ``.tadasu_cache/`` (or a custom
``--cache-dir``):

.. code-block:: bash

   tadasu cache-clear
