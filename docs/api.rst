API and CLI Reference
=====================

Python Public API
-----------------

.. module:: tadasu

Entry Point
~~~~~~~~~~~

.. autofunction:: tadasu.check_paths

Authoring Primitives
~~~~~~~~~~~~~~~~~~~~

.. autofunction:: tadasu.law
.. autofunction:: tadasu.require
.. autoexception:: tadasu.AssumptionRejected

Verdict and Report Models
~~~~~~~~~~~~~~~~~~~~~~~~~

.. autoclass:: tadasu.Verdict
   :members:
   :undoc-members:

.. autoclass:: tadasu.FailureKind
   :members:
   :undoc-members:

.. autoclass:: tadasu.SourceSpan
   :members:

.. autoclass:: tadasu.Diagnostic
   :members:

.. autoclass:: tadasu.FailureDetail
   :members:

.. autoclass:: tadasu.LawResult
   :members:

.. autoclass:: tadasu.CheckSummary
   :members:

.. autoclass:: tadasu.CheckReport
   :members:

.. autofunction:: tadasu.build_report

Exceptions
~~~~~~~~~~

.. autoexception:: tadasu.UnsupportedFeatureError
   :members:

.. autoexception:: tadasu.OperationalError
   :members:

Command-Line Interface
----------------------

Global Options
~~~~~~~~~~~~~~

.. code-block:: text

   tadasu --version

Prints ``tadasu <version>`` and exits with code ``0``.

``tadasu check``
~~~~~~~~~~~~~~~~

.. code-block:: text

   tadasu check [PATHS...] [OPTIONS]

Discovers and verifies ``@law`` and ``law_*`` invariants statically via Z3.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Argument / Flag
     - Description
   * - ``PATHS...``
     - Optional law files or directories to verify. If omitted, recursively
       scans the current working directory for ``laws.py``, ``*_laws.py``, and
       ``laws/**/*.py``.
   * - ``--json``
     - Emit machine-readable JSON report to ``stdout``.
   * - ``--timeout-ms <INT>``
     - Override the default per-law Z3 solver timeout in milliseconds (default:
       ``2000``).
   * - ``--no-cache``
     - Bypass reading from and writing to the Merkle verdict cache.
   * - ``--cache-dir <PATH>``
     - Override the verdict cache directory (default: ``.tadasu_cache``).
   * - ``--locked-against <GIT_REF>``
     - Abort with exit code ``3`` if any discovered law file (or law file in
       ``GIT_REF``) is modified, added, renamed, deleted, or untracked relative
       to ``GIT_REF``.
   * - ``--root <DIR>``
     - Additional module resolution root for static import resolution.
       Repeatable.

   * - ``--github``
     - Also print GitHub Actions annotations for laws that are not ``PROVED``.
       Mutually exclusive with ``--json``.

``tadasu init``
~~~~~~~~~~~~~~~

.. code-block:: text

   tadasu init [DIRECTORY]

Writes a starter ``laws.py`` with one example law into ``DIRECTORY`` (default:
the current directory). Exits with code ``3`` instead of overwriting an existing
``laws.py``.

``tadasu cache-clear``
~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

   tadasu cache-clear [--cache-dir <PATH>] [--json]

Deletes persisted JSON verdict cache entries under the configured cache
directory (``.tadasu_cache`` by default).

- ``--cache-dir <PATH>`` — Override the cache directory to clear.
- ``--json`` — Emit ``{"ok": true, "removed": <count>, "cache_dir": "<path>"}``
  to ``stdout``.
