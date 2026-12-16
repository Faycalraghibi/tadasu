CI Integration and AI Coding Agent Loops
==========================================

Because ``tadasu`` isolates invariants in dedicated ``laws.py`` files and never
imports or executes project code during verification, it prevents both
accidental spec erosion and agent reward-hacking.

Protecting Law Files with Git ``CODEOWNERS``
--------------------------------------------

Lock all law files under human ownership in ``.github/CODEOWNERS`` so pull
requests cannot modify specifications without explicit maintainer approval:

.. code-block:: text

   # Require human review on all tadasu invariant files
   **/laws.py       @org/domain-owners
   **/*_laws.py     @org/domain-owners
   **/laws/**       @org/domain-owners

Enforcing the Tamper Lock in GitHub Actions
-------------------------------------------

Use ``--locked-against <git-ref>`` in CI to fail immediately with exit code
``3`` if any discovered law file (or any law file tracked in ``<git-ref>``) was
modified, added, renamed, or deleted:

.. code-block:: yaml

   name: Verify tadasu laws
   on:
     pull_request:
     push:
       branches: [main]

   jobs:
     tadasu:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
           with:
             fetch-depth: 0  # Needed so origin/main is available for --locked-against

         - uses: actions/setup-python@v5
           with:
             python-version: "3.12"

         - name: Install dependencies
           run: pip install tadasu

         - name: Run symbolic verification
           run: tadasu check --locked-against origin/main --github

.. note::

   If a PR legitimately adds or updates a ``laws.py`` file, CI must validate that
   change only after human ``CODEOWNERS`` approval (for example, by running
   ``--locked-against HEAD`` in the post-approval check or locking against the
   reviewed base branch).

``--github`` adds GitHub Actions ``::error`` / ``::warning`` annotations so
``FALSIFIED`` and ``VACUOUS`` laws appear inline on the pull request diff at the
failing line (``UNKNOWN`` and ``UNSUPPORTED`` become warnings). It cannot be
combined with ``--json``. Annotation paths are relative to the directory
``tadasu check`` runs in, so run it from the repository root.

pre-commit
----------

The repository ships a `pre-commit <https://pre-commit.com>`_ hook:

.. code-block:: yaml

   repos:
     - repo: https://github.com/Faycalraghibi/tadasu
       rev: v0.2.0
       hooks:
         - id: tadasu

pytest
------

Installing ``tadasu`` registers an opt-in pytest plugin. ``pytest --tadasu``
collects every law file and reports each law as a test that passes only when
it is ``PROVED``. Laws are still verified statically; pytest never imports the
law files.

AI Coding Agent Edit-Verify Loop
--------------------------------

When an autonomous coding agent implements or refactors domain logic, give the
agent write access only to application modules and run ``tadasu`` with
``--locked-against HEAD --json``:

.. code-block:: bash

   tadasu check --locked-against HEAD --json

The agent receives:

1. **Tamper protection:** If the agent touches any ``laws.py``, ``*_laws.py``, or
   ``laws/**/*.py`` file, ``tadasu`` aborts immediately with exit code ``3`` and
   names the modified files.
2. **Exact counterexamples:** If an invariant fails, ``--json`` returns the
   exact failing expression, file and line number, failure kind, and concrete
   counterexample arguments so the agent can fix the implementation.
3. **Zero arbitrary execution:** ``tadasu`` never executes incomplete or
   broken application code via ``importlib``.

Verdict Statuses and Exit Codes
-------------------------------

.. list-table::
   :header-rows: 1
   :widths: 16 68 16

   * - Verdict
     - Meaning
     - Counts as Pass?
   * - ``PROVED``
     - Preconditions are satisfiable, every law-level ``assert`` is reachable,
       and Z3 proved ``unsat`` for every assertion and safety failure path.
     - Yes
   * - ``FALSIFIED``
     - Z3 found a concrete input satisfying preconditions that fails an
       ``assert`` (``AssertionFailed``), divides by zero (``ZeroDivisionError``),
       or reaches a ``raise`` or uses a possibly-``None`` value
       (``UnhandledException``).
     - No
   * - ``VACUOUS``
     - Preconditions (``require``) are contradictory—zero valid inputs exist—or
       a law-level ``assert`` is unreachable by every valid input.
     - No
   * - ``UNKNOWN``
     - Z3 timed out or returned ``unknown`` (e.g., hard non-linear arithmetic).
     - No
   * - ``UNSUPPORTED``
     - A law or reachable dependency uses Python syntax or types outside the supported
       subset.
     - No

Process exit codes are strictly prioritized:

- ``0`` — Every discovered law returned ``PROVED`` (and at least one law was
  checked).
- ``1`` — At least one law returned ``FALSIFIED`` or ``VACUOUS``.
- ``2`` — Zero ``FALSIFIED`` / ``VACUOUS`` laws, and at least one law returned
  ``UNKNOWN`` or ``UNSUPPORTED``.
- ``3`` — Operational or tooling error (syntax error, unresolved import, zero laws
  discovered, invalid CLI arguments, invalid config, or ``--locked-against``
  tamper violation).

JSON Output Schema (``--json``)
-------------------------------

When ``tadasu check --json`` succeeds in running verification (exit codes ``0``,
``1``, or ``2``), stdout contains a single JSON document:

.. code-block:: json

   {
     "schema_version": "1.0",
     "tool_version": "0.2.0",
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
         "line": 7,
         "status": "FALSIFIED",
         "cached": false,
         "duration_ms": 38.4,
         "failure": {
           "kind": "AssertionFailed",
           "file": "billing/laws.py",
           "line": 16,
           "expression": "0 <= q.total_cents <= q.subtotal_cents",
           "message": null,
           "counterexample": {
             "tier": "Tier.PRO",
             "unit_cents": "100",
             "qty": "1",
             "discount_bps": "-1000"
           }
         },
         "diagnostic": null
       }
     ]
   }

Note that each ``counterexample`` value is formatted as a Python expression
string (for example ``"Tier.PRO"``, ``"100"``, ``"True"``, or
``"Quote(subtotal_cents=100, discount_cents=0, total_cents=100)"``).

When an operational or tamper error occurs under ``tadasu check --json`` (exit
code ``3``), ``tadasu`` writes a diagnostic line to ``stderr`` and prints a
minimal JSON error object to ``stdout``:

.. code-block:: json

   {
     "schema_version": "1.0",
     "tool_version": "0.2.0",
     "ok": false,
     "exit_code": 3,
     "error": "Law files differ from locked git ref 'HEAD': billing/laws.py"
   }
