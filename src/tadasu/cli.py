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
    check_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit verification report as JSON",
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
    return 3


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["main"]
