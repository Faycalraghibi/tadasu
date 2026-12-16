"""Command-line interface for tadasu."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from tadasu import __version__
from tadasu.discovery import load_config
from tadasu.engine import check_paths
from tadasu.merkle import VerdictCache
from tadasu.models import CheckReport, OperationalError, SCHEMA_VERSION, Verdict

_ANSI_RESET = "\x1b[0m"
_VERDICT_COLORS: dict[Verdict, str] = {
    Verdict.PROVED: "\x1b[32m",
    Verdict.FALSIFIED: "\x1b[31m",
    Verdict.VACUOUS: "\x1b[33m",
    Verdict.UNKNOWN: "\x1b[33m",
    Verdict.UNSUPPORTED: "\x1b[35m",
}


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _format_status(verdict: Verdict, color: bool) -> str:
    label = f"{verdict.value:<11}"
    if not color:
        return label
    prefix = _VERDICT_COLORS.get(verdict, "")
    return f"{prefix}{label}{_ANSI_RESET}" if prefix else label


def _print_human_report(report: CheckReport) -> None:
    color = _use_color()
    for result in report.results:
        badge = _format_status(result.status, color)
        cached_tag = " [cached]" if result.cached else ""
        print(
            f"{badge} {result.law_id} ({result.file}:{result.line}){cached_tag} "
            f"({result.duration_ms:.1f}ms)"
        )
        if result.failure is not None:
            failure = result.failure
            msg_suffix = f" ({failure.message})" if failure.message else ""
            print(
                f"  Failure ({failure.kind.value}) at {failure.span.file}:{failure.span.line}: "
                f"{failure.expression}{msg_suffix}"
            )
            if failure.counterexample:
                args_str = ", ".join(f"{k} = {v}" for k, v in failure.counterexample.items())
                print(f"  Counterexample: {args_str}")
        if result.diagnostic is not None:
            diag = result.diagnostic
            print(f"  Diagnostic at {diag.span.file}:{diag.span.line}: {diag.message}")

    summary = report.summary
    print(
        f"Summary: {summary.total} total | {summary.proved} proved | "
        f"{summary.falsified} falsified | {summary.vacuous} vacuous | "
        f"{summary.unknown} unknown | {summary.unsupported} unsupported | "
        f"{summary.cached} cached ({summary.duration_ms:.1f}ms)"
    )


def _escape_gh(value: str, *, prop: bool = False) -> str:
    value = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return value.replace(":", "%3A").replace(",", "%2C") if prop else value


def _print_github_annotations(report: CheckReport) -> None:
    """Emit GitHub Actions workflow commands so failing laws show inline on PRs."""
    for result in report.results:
        if result.status == Verdict.PROVED:
            continue
        level = "error" if result.status in (Verdict.FALSIFIED, Verdict.VACUOUS) else "warning"
        file, line = result.file, result.line
        if result.failure is not None:
            file, line = result.failure.span.file, result.failure.span.line
            args = ", ".join(f"{k} = {v}" for k, v in result.failure.counterexample.items())
            message = f"{result.failure.kind.value}: {result.failure.expression}"
            if args:
                message += f" (counterexample: {args})"
        elif result.diagnostic is not None:
            file, line = result.diagnostic.span.file, result.diagnostic.span.line
            message = result.diagnostic.message
        else:
            message = result.status.value
        title = f"{result.status.value} {result.law_id}"
        print(
            f"::{level} file={_escape_gh(file, prop=True)},line={line},"
            f"title={_escape_gh(title, prop=True)}::{_escape_gh(message)}"
        )


_INIT_TEMPLATE = '''"""Human-owned invariants verified by `tadasu check`. Keep this file locked."""

from tadasu import law, require


def clamp(value: int, lo: int, hi: int) -> int:
    # Replace with an import of your own pure function, e.g. `from app.pricing import clamp`.
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


@law
def law_clamp_stays_in_bounds(value: int, lo: int, hi: int) -> None:
    require(lo <= hi)
    assert lo <= clamp(value, lo, hi) <= hi
'''


def _handle_init(args: argparse.Namespace) -> int:
    target: Path = args.directory / "laws.py"
    try:
        args.directory.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="utf-8") as fh:  # "x": never overwrite, even racing
            fh.write(_INIT_TEMPLATE)
    except FileExistsError:
        print(f"Error: {target} already exists; not overwriting it.", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"Error: cannot write {target}: {exc}", file=sys.stderr)
        return 3
    print(f"Created {target}. Run 'tadasu check' to verify it.")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tadasu",
        description="Pure-Python AST-to-Z3 symbolic verification for Python laws.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser(
        "check",
        help="Verify @law and law_* invariants statically via Z3",
        description=(
            "Discover and verify tadasu laws statically via AST-to-Z3 symbolic execution. "
            "Trust boundary: tadasu never imports or executes your project code; use "
            "--locked-against <git-ref> to verify law files match a trusted commit."
        ),
    )
    check_parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=[],
        help="Optional law files or directories to verify (defaults to current directory)",
    )
    output_group = check_parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--json",
        action="store_true",
        help="Emit verification report as JSON",
    )
    output_group.add_argument(
        "--github",
        action="store_true",
        help="Also emit GitHub Actions ::error/::warning annotations for non-PROVED laws",
    )
    check_parser.add_argument(
        "--timeout-ms",
        type=int,
        default=None,
        help="Per-law Z3 solver timeout in milliseconds",
    )
    check_parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass reading and writing the Merkle verdict cache",
    )
    check_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Override verdict cache directory",
    )
    check_parser.add_argument(
        "--locked-against",
        type=str,
        default=None,
        metavar="GIT_REF",
        help="Fail with exit code 3 if any law file in scope differs from GIT_REF or is untracked",
    )
    check_parser.add_argument(
        "--root",
        action="append",
        dest="roots",
        type=Path,
        default=[],
        metavar="DIR",
        help="Additional module resolution root (repeatable)",
    )

    init_parser = subparsers.add_parser(
        "init",
        help="Create a starter laws.py (never overwrites an existing file)",
    )
    init_parser.add_argument(
        "directory",
        nargs="?",
        type=Path,
        default=Path("."),
        help="Directory to create laws.py in (default: current directory)",
    )

    clear_parser = subparsers.add_parser(
        "cache-clear",
        help="Delete persisted verdict cache entries",
    )
    clear_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Override verdict cache directory",
    )
    clear_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit cache clear result as JSON",
    )

    return parser


def _handle_check(args: argparse.Namespace) -> int:
    try:
        report = check_paths(
            args.paths,
            timeout_ms=args.timeout_ms,
            use_cache=not args.no_cache,
            cache_dir=args.cache_dir,
            locked_against=args.locked_against,
            extra_roots=args.roots,
        )
    except OperationalError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        if args.github:
            print(f"::error title=tadasu::{_escape_gh(exc.message)}")
        if args.json:
            payload = {
                "schema_version": SCHEMA_VERSION,
                "tool_version": __version__,
                "ok": False,
                "exit_code": 3,
                "error": exc.message,
            }
            print(json.dumps(payload, indent=2))
        return 3

    if args.json:
        print(json.dumps(report.to_json_dict(), indent=2))
    else:
        _print_human_report(report)
        if args.github:
            _print_github_annotations(report)
    return report.exit_code


def _handle_cache_clear(args: argparse.Namespace) -> int:
    try:
        cwd = Path.cwd().resolve()
        raw_cache_dir = args.cache_dir if args.cache_dir is not None else load_config(cwd).cache_dir
        effective_cache_dir = (
            raw_cache_dir if raw_cache_dir.is_absolute() else cwd / raw_cache_dir
        )
        removed = VerdictCache(effective_cache_dir, enabled=True).clear()
    except OperationalError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 3

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "removed": removed,
                    "cache_dir": str(effective_cache_dir),
                },
                indent=2,
            )
        )
    else:
        print(f"Cleared {removed} cached verdict(s) from {effective_cache_dir}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``tadasu`` returning exit codes 0, 1, 2, or 3."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        if exc.code in (0, None):
            return 0
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
        return 3

    if args.command == "check":
        return _handle_check(args)
    if args.command == "cache-clear":
        return _handle_cache_clear(args)
    if args.command == "init":
        return _handle_init(args)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["main"]
