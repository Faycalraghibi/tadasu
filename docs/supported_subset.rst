Supported Python Subset
=======================

``tadasu`` compiles laws and their reachable pure-Python dependencies into Z3
constraints using a closed, statically typed subset. Any construct outside the
tables below immediately stops lowering for that law and yields ``UNSUPPORTED``
with an exact ``file:line:col`` diagnostic—never a silent approximation.

Supported Types
---------------

Every parameter of a law or helper function must have a supported type
annotation, and every helper function must annotate its return type (``@law``
functions may omit ``-> None`` or annotate ``-> None``).

.. list-table::
   :header-rows: 1
   :widths: 22 24 54

   * - Python Type
     - Z3 Representation
     - Rules & Constraints
   * - ``int``
     - ``z3.IntSort()``
     - Unbounded mathematical integer matching Python arbitrary-precision ``int``.
   * - ``bool``
     - ``z3.BoolSort()``
     - Coerced to ``z3.If(b, 1, 0)`` in integer arithmetic (``True + True == 2``)
       and ``x != 0`` when an ``int`` is used in a boolean context.
   * - ``enum.Enum``
     - ``z3.EnumSort``
     - Must define at least one static constant member; no custom methods
       referenced. Supports member access (``Tier.FREE``) and ``==`` / ``!=`` /
       ``is`` / ``is not``.
   * - ``enum.IntEnum``
     - ``z3.IntSort()`` + domain bounds
     - Constrained to its declared integer member values. Participates in integer
       arithmetic and ordering comparisons per Python semantics.
   * - ``typing.Literal[...]``
     - ``z3.EnumSort`` (homogeneous ``str``) or finite disjunction (``int`` / ``bool``)
     - Must contain homogeneous ``str``, ``int``, or ``bool`` literals. Mixed-kind
       ``Literal["a", 1]`` is ``UNSUPPORTED``.
   * - ``@dataclass(frozen=True)`` and ``typing.NamedTuple``
     - ``z3.Datatype`` (single constructor)
     - Must be immutable (``frozen=True`` required for ``@dataclass``), no base
       inheritance (other than ``NamedTuple``), no ``__post_init__``, and all
       fields annotated with supported types. Supports positional/keyword
       construction, immutable default literals, field reads (``obj.field``),
       and structural ``==`` / ``!=``.

   * - ``Optional[T]`` / ``T | None``
     - ``z3.Datatype`` (``None`` | ``some(T)``)
     - ``None`` literals, ``x is None`` / ``x is not None``, ``==`` against
       ``None`` or values, and truthiness. Using a possibly-``None`` value where
       a concrete value is required (arithmetic, ordering, attribute access,
       tuple indexing, passing it as ``T``) adds an obligation that it is not
       ``None`` on that path; if it can be, the law is ``FALSIFIED`` with
       ``UnhandledException`` (Python's ``TypeError`` / ``AttributeError``).
       Narrowing with ``if x is None: return ...`` discharges it. Returning or
       passing a possibly-``None`` value where ``T`` is declared is reported
       the same way as a static type violation, even though CPython itself
       would not raise there.
   * - ``tuple[T1, ..., Tn]``
     - ``z3.Datatype`` (one constructor)
     - Fixed arity only (``tuple[int, ...]`` is ``UNSUPPORTED``). Tuple literals,
       integer-literal indexing (``t[0]``, ``t[-1]``), unpacking
       (``a, b = t``), structural ``==``, ``x in (a, b, c)``, and iteration in
       ``for`` loops.

**Record methods:** frozen dataclasses and ``NamedTuple`` classes may define
plain instance methods (``def total(self) -> int``) and ``@property`` getters;
calls are inlined like helper functions. Methods with other decorators
(``@staticmethod``, ``@classmethod``) are ignored and ``UNSUPPORTED`` only
if called; a method default or annotation that names a class member is
``UNSUPPORTED``. Special (dunder) methods such as
``__eq__``, ``__add__``, or ``__post_init__`` stay ``UNSUPPORTED`` because they
would change the structural semantics ``tadasu`` models. String forward
references (``other: "Money"``) are resolved statically.

**Enum attributes:** ``member.name`` (a ``Literal`` of member names, aliases
resolve to the canonical name) and ``member.value`` (``int`` or ``str``
literal values; mixed value types are ``UNSUPPORTED``).

**Explicitly unsupported types:** ``float``, ``Decimal``, ``str`` (except
inside ``Literal[...]``, ``Enum`` names/values, ``assert`` messages, and
``raise`` exception arguments), ``bytes``, ``Union`` other than ``T | None``,
variable-length tuples, ``list``, ``dict``, ``set``, mutable classes,
inheritance, ``Callable``, and generics.

Supported Statements and Expressions
------------------------------------

- **Bindings & SSA merging:** ``x = expr`` and ``x: T = expr``, including
  variable reassignment across ``if / elif / else`` branches via functional SSA
  path merging. Rebinding a variable to an incompatible static type is
  ``UNSUPPORTED``.
- **Conditionals:** ``if / elif / else`` statements (including early ``return``
  inside branches) and ternary expressions ``a if cond else b``.
- **Returns, assertions, and preconditions:** ``return expr`` in helper
  functions; ``require(cond)`` in laws; ``assert cond`` (with optional string
  message) in both laws and helper functions.
- **No-op and docstrings:** ``pass`` and leading docstring string literals are
  ignored.
- **Explicit exceptions (``raise``):** ``raise SomeException(...)`` is modeled as
  an explicit abort obligation under the active path guard—not ``UNSUPPORTED``.
  If preconditions make the ``raise`` branch unreachable, verification succeeds
  (``PROVED``). If any valid input can reach ``raise``, the law is
  ``FALSIFIED`` with failure kind ``UnhandledException``.
  ``try / except`` blocks are ``UNSUPPORTED``.
- **Bounded loops:** ``for`` over ``range(...)`` with compile-time constant
  arguments (at most 128 iterations) or over a fixed-size tuple. Loops are
  unrolled; ``for ... else`` is supported. ``break`` and ``continue`` are
  ``UNSUPPORTED``.
- **Pattern matching:** ``match`` with literal and enum value patterns,
  ``None`` / ``True`` / ``False``, captures and ``_``, ``as`` patterns, ``|``
  alternatives without captures, fixed-size tuple sequence patterns, record
  class patterns (positional in field order, or by keyword), ``int()`` /
  ``bool()``, and ``if`` guards (captures stay bound when a guard fails, as in
  CPython). Positional class sub-patterns on ``@dataclass(match_args=False)``,
  star patterns, and mapping patterns are ``UNSUPPORTED``.
- **Unsupported statements:** ``while``, ``try / except``, ``with``,
  comprehensions, lambdas, nested ``def`` / ``class`` definitions,
  ``global`` / ``nonlocal``, ``*args``, and ``**kwargs``.

Operators and Built-ins
-----------------------

- **Arithmetic:** ``+``, ``-``, ``*``, unary ``+``, unary ``-``, floor division
  ``//``, floor modulo ``%``, and exponentiation ``**`` **only** when the
  exponent is an integer literal in ``0..8`` (unrolled to multiplication).
  True division ``/`` and bitwise operators (``&``, ``|``, ``^``, ``~``,
  ``<<``, ``>>``) are ``UNSUPPORTED``.
- **Built-ins:** ``abs(x)``, ``min(a, b, ...)``, ``max(a, b, ...)`` (2 or more
  positional arguments of ``int`` / ``bool`` / ``IntEnum``), ``bool(x)``, and
  ``int(x)`` on ``int`` / ``bool`` / ``IntEnum``.
- **Comparisons:** ``==``, ``!=``, ``<``, ``<=``, ``>``, ``>=`` (including
  chained comparisons such as ``a <= b < c`` without duplicating terms),
  ``is`` / ``is not`` when comparing against ``None``, ``bool`` literals
  (``True``, ``False``) or ``Enum`` / ``IntEnum`` members, and ``in`` /
  ``not in`` against fixed-size tuples. Because ``bool`` and ``IntEnum`` are
  subclasses of ``int``, identity checks (``x is True``, ``case True:``,
  ``case bool():``, ``x is Level.LOW``) on a value declared ``int`` are
  ``UNSUPPORTED``.
- **Boolean logic:** ``and``, ``or``, ``not`` with left-to-right short-circuit
  path guarding.

Python Floor Division (``//``) and Modulo (``%``) vs. SMT Euclidean Division
----------------------------------------------------------------------------

Z3's built-in integer ``div`` and ``mod`` operators implement Boute's Euclidean
division (where remainder :math:`0 \le r < |b|`), which **disagrees with
Python** whenever the divisor :math:`b < 0`:

.. code-block:: text

   Expression   Python   Z3 Euclidean div/mod
   7 // -2      -4       -3
   7 % -2       -1        1

Furthermore, Z3 treats division by ``0`` as an uninterpreted total function
rather than an error.

To maintain exact Python semantics for every reachable ``a // b`` or ``a % b``
under path guard :math:`G`:

1. ``tadasu`` emits a ``ZeroDivisionError`` proof obligation
   :math:`\text{Implies}(G, b \neq 0)`.
2. ``tadasu`` introduces fresh integer witness variables :math:`q, r` constrained
   by:

   .. math::

      \text{Implies}\Big(G \land b \neq 0,\; a = b \cdot q + r \;\land\;
      \big((b > 0 \implies 0 \le r < b) \;\land\; (b < 0 \implies b < r \le 0)\big)\Big)

3. ``q`` replaces ``a // b`` and ``r`` replaces ``a % b``.

This encoding is exact across positive, negative, and zero operands for both
constant and symbolic divisors.

Cross-Module References and Configuration
-----------------------------------------

- **Pure slice resolution:** ``tadasu`` resolves imports statically relative to
  the working directory, ``[tool.tadasu].roots``, and ``--root`` flags. An
  implementation module may contain impure functions (I/O, logging, database
  calls) alongside pure functions; as long as a law's reachable call graph stays
  within the supported subset, verification succeeds.
- **DAG call graph:** Direct and mutual recursion are rejected as
  ``UNSUPPORTED``.
- **Allowed stdlib imports:** ``tadasu`` (``law``, ``require``), ``enum``
  (``Enum``, ``IntEnum``), ``dataclasses`` (``dataclass``), and ``typing``
  (``Literal``, ``NamedTuple``, ``Final``, ``Optional``).
- **Module-level constants:** Single-assignment module globals (for example
  ``MAX_DISCOUNT_BPS = 5_000`` or ``RATE: Final[int] = 500``) whose initializer
  is a pure constant expression.

Project Configuration (``pyproject.toml``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

You can configure project defaults in ``pyproject.toml``:

.. code-block:: toml

   [tool.tadasu]
   timeout_ms = 2000
   cache_dir = ".tadasu_cache"
   roots = ["src"]

Trust Boundary Caveat
---------------------

Because Python does not enforce type annotations at runtime, a ``PROVED`` verdict
carries a precise static-type contract:

   *"For all runtime arguments strictly conforming to the declared static types
   (excluding custom subclasses that override arithmetic or equality dunder
   methods), every assertion holds and no exception is raised."*
