"""Verification pipeline orchestrator for tadasu."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import z3

from tadasu import __version__
from tadasu.discovery import (
    DiscoveredLaw,
    discover_law_files,
    discover_laws_in_file,
    load_config,
)
from tadasu.git_lock import verify_laws_locked
from tadasu.lowering import lower_law
from tadasu.merkle import VerdictCache, compute_slice_merkle_key, compute_slice_positions_digest
from tadasu.models import (
    CheckReport,
    Diagnostic,
    SourceSpan,
    LawResult,
    OperationalError,
    UnsupportedFeatureError,
    Verdict,
    build_report,
)
from tadasu.resolver import ProjectResolver
from tadasu.solver import verify_lowered_law


def _validate_timeout_ms(timeout_ms: int) -> int:
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        raise OperationalError("timeout_ms must be a positive integer")
    return timeout_ms


def check_paths(
    paths: Sequence[Path] = (),
    *,
    base_dir: Path | None = None,
    timeout_ms: int | None = None,
    use_cache: bool = True,
    cache_dir: Path | None = None,
    locked_against: str | None = None,
    extra_roots: Sequence[Path] = (),
) -> CheckReport:
    """Discover, resolve, lower, cache, and verify all tadasu laws.

    Args:
        paths: Optional law files or directories to verify. When empty, scans
            ``base_dir`` recursively for ``laws.py``, ``*_laws.py``, and ``laws/**/*.py``.
        base_dir: Root directory used for configuration, discovery, and relative paths.
            Defaults to the current working directory.
        timeout_ms: Optional per-law Z3 timeout override in milliseconds.
        use_cache: Whether to read from and write to the Merkle verdict cache.
        cache_dir: Optional override for the verdict cache directory.
        locked_against: Optional Git reference (e.g., ``"origin/main"`` or ``"HEAD"``).
            When set, raises ``OperationalError`` if any law file in scope differs
            from that commit or is untracked.
        extra_roots: Additional module resolution roots prepended to ``ProjectResolver``.

    Returns:
        Aggregated ``CheckReport`` containing summary counts, exit code, and
        per-law ``LawResult`` entries.

    Raises:
        OperationalError: If configuration is invalid, a target path is missing,
            zero laws are discovered, a file fails parsing or import resolution,
            or ``--locked-against`` detects tampered law files.
    """
    run_start = time.perf_counter()
    resolved_base_dir = (base_dir if base_dir is not None else Path.cwd()).resolve()
    if not resolved_base_dir.exists():
        raise OperationalError(f"Base directory does not exist: {resolved_base_dir}")

    config = load_config(resolved_base_dir)
    effective_timeout_ms = (
        _validate_timeout_ms(timeout_ms) if timeout_ms is not None else config.timeout_ms
    )

    raw_cache_dir = cache_dir if cache_dir is not None else config.cache_dir
    effective_cache_dir = (
        raw_cache_dir if raw_cache_dir.is_absolute() else resolved_base_dir / raw_cache_dir
    )

    resolved_extra_roots = [
        root if root.is_absolute() else resolved_base_dir / root for root in extra_roots
    ]
    resolver_roots = [resolved_base_dir, *config.roots, *resolved_extra_roots]

    law_files = discover_law_files(paths, resolved_base_dir)

    # Verify tamper lock before checking for zero laws so deleting the only laws.py reports tamper.
    if locked_against is not None:
        verify_laws_locked(locked_against, resolved_base_dir, law_files)

    resolver = ProjectResolver(resolver_roots, display_base=resolved_base_dir)
    discovered_laws: list[DiscoveredLaw] = []
    for law_file in law_files:
        for found in discover_laws_in_file(law_file, resolved_base_dir):
            # Laws outside base_dir would otherwise show absolute paths in headers only.
            rel_file = resolver.display_path(found.file_path)
            discovered_laws.append(
                replace(found, rel_file=rel_file, law_id=f"{rel_file}::{found.func_name}")
            )

    if not discovered_laws:
        raise OperationalError(f"No @law or law_* functions discovered under {resolved_base_dir}")

    cache = VerdictCache(effective_cache_dir, enabled=use_cache)
    z3_version = z3.get_version_string()

    results: list[LawResult] = []
    for discovered in discovered_laws:
        law_start = time.perf_counter()
        try:
            law_slice = resolver.collect_law_slice(discovered)
        except UnsupportedFeatureError as exc:
            # Slice collection failed before a LawSlice existed, so skip Merkle caching.
            results.append(
                LawResult(
                    law_id=discovered.law_id,
                    file=discovered.rel_file,
                    line=discovered.line,
                    status=Verdict.UNSUPPORTED,
                    cached=False,
                    duration_ms=(time.perf_counter() - law_start) * 1000.0,
                    diagnostic=exc.diagnostic,
                )
            )
            continue

        law_timeout_ms = (
            discovered.timeout_ms if discovered.timeout_ms is not None else effective_timeout_ms
        )
        merkle_key = compute_slice_merkle_key(
            law_slice,
            tool_version=__version__,
            z3_version=z3_version,
            timeout_ms=law_timeout_ms,
        )

        positions = compute_slice_positions_digest(law_slice)
        cached_result = cache.get(
            merkle_key,
            discovered.law_id,
            discovered.rel_file,
            discovered.line,
            positions,
        )
        if cached_result is not None:
            results.append(cached_result)
            continue

        try:
            lowered = lower_law(law_slice, resolver)
        except z3.Z3Exception as exc:
            results.append(
                LawResult(
                    law_id=discovered.law_id,
                    file=discovered.rel_file,
                    line=discovered.line,
                    status=Verdict.UNSUPPORTED,
                    cached=False,
                    duration_ms=(time.perf_counter() - law_start) * 1000.0,
                    diagnostic=Diagnostic(
                        f"Internal Z3 error while lowering (please report): {exc}",
                        SourceSpan(discovered.rel_file, discovered.line),
                    ),
                )
            )
            continue
        except UnsupportedFeatureError as exc:
            result = LawResult(
                law_id=discovered.law_id,
                file=discovered.rel_file,
                line=discovered.line,
                status=Verdict.UNSUPPORTED,
                cached=False,
                duration_ms=(time.perf_counter() - law_start) * 1000.0,
                diagnostic=exc.diagnostic,
            )
            cache.put(merkle_key, result, positions)
            results.append(result)
            continue

        result = verify_lowered_law(lowered, default_timeout_ms=effective_timeout_ms)
        cache.put(merkle_key, result, positions)
        results.append(result)

    total_duration_ms = (time.perf_counter() - run_start) * 1000.0
    return build_report(results, duration_ms=total_duration_ms, tool_version=__version__)


__all__ = ["check_paths"]
