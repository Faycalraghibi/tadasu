# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-16

### Added
- `Optional[T]` / `T | None` and the `None` literal. Using a possibly-`None`
  value where a concrete value is required is a proof obligation reported as
  `UnhandledException` (Python's `TypeError` / `AttributeError`).
- Fixed-size `tuple[T1, ..., Tn]`: literals, literal indexing, unpacking,
  structural equality, and `in` / `not in`.
- `match` statements: value, singleton, capture, wildcard, `as`, `|`, tuple
  sequence, and record class patterns, with `if` guards.
- Bounded `for` loops over constant `range(...)` (up to 128 iterations) or
  fixed-size tuples, including `for ... else`.
- Pure instance methods and `@property` getters on frozen dataclasses and
  `NamedTuple` records, and string forward-reference annotations.
- `Enum.name` and `Enum.value` (aliases resolve to the canonical member).
- When Z3 returns `unknown`, a bounded counterexample search over integer
  inputs in `[-8, 8]`, `[-64, 64]`, `[-1024, 1024]` can still report a genuine
  `FALSIFIED`; `UNKNOWN` diagnostics name the refuted box and suggest fixes.
- `tadasu check --github` for GitHub Actions annotations, `tadasu init`, an
  opt-in `pytest --tadasu` plugin, and a pre-commit hook.
- CI (tests, mypy, docs build, wheel smoke test) and a tag-triggered PyPI
  release workflow using trusted publishing.

### Changed
- A law whose `assert` cannot be reached by any input satisfying its
  preconditions is now `VACUOUS` instead of `PROVED`. Existing laws that were
  silently passing this way will now fail.
- `a // b` and `a % b` on the same operands share one witness pair, so
  identities such as `(a // b) * b + a % b == a` prove instantly instead of
  timing out with a symbolic divisor.
- Law and diagnostic paths are always shown relative to the base directory
  when possible, so report headers and failure lines agree.
- Cache schema bumped to `2`; verdicts cached by 0.1.0 are ignored.
- A cached FALSIFIED/VACUOUS/UNSUPPORTED result is only reused when no source
  location in its slice moved, so reported lines are never stale.
  Formatting-only edits still reuse cached PROVED verdicts.
- Laws outside the base directory are labelled `../path/laws.py`, keeping ids unique.
- Laws whose assert sits behind a hard non-linear guard may now be UNKNOWN
  (the reachability check can time out) where 0.1.0 reported PROVED.

### Fixed
- `cache-clear` only deletes tadasu's own `v<N>/<xx>/<key>.json` entries, even
  when `--cache-dir` points at a shared directory.
- An internal Z3 error on one law is reported for that law instead of
  aborting the whole run.

## [0.1.0] - 2026-12-13

### Added
- Initial release: AST-to-Z3 verification of isolated `laws.py` files,
  Merkle verdict cache, `--locked-against` tamper lock, JSON reports, and the
  Sphinx documentation suite.
