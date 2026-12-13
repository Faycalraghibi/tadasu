"""Git tamper-lock verification for tadasu law files."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from tadasu.discovery import EXCLUDED_DIRS, is_law_file
from tadasu.models import OperationalError


def _run_git(args: Sequence[str], cwd: Path) -> bytes:
    """Execute a git subcommand and return raw stdout bytes, raising OperationalError on failure."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise OperationalError("git executable not found while checking --locked-against") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="replace").strip()
        detail = f": {stderr}" if stderr else ""
        raise OperationalError(
            f"git {' '.join(args[:2])} failed in {cwd}{detail}"
        ) from exc
    except OSError as exc:
        raise OperationalError(f"Failed to execute git in {cwd}: {exc}") from exc
    return proc.stdout


def _candidate_display_path(
    repo_rel: str,
    *,
    repo_root: Path,
    working_dir: Path,
    discovered_resolved: set[Path],
) -> str | None:
    """Return a display path if ``repo_rel`` is a law file in scope, else ``None``."""
    abs_path = (repo_root / Path(repo_rel)).resolve()
    if abs_path in discovered_resolved:
        if abs_path.is_relative_to(working_dir):
            return abs_path.relative_to(working_dir).as_posix()
        return Path(repo_rel).as_posix()

    if working_dir.is_relative_to(repo_root):
        if not abs_path.is_relative_to(working_dir):
            return None
        rel_to_working = abs_path.relative_to(working_dir)
    else:
        rel_to_working = Path(repo_rel)

    if any(part in EXCLUDED_DIRS for part in rel_to_working.parts[:-1]):
        return None

    if is_law_file(abs_path, working_dir):
        return rel_to_working.as_posix()
    return None


def verify_laws_locked(
    git_ref: str,
    working_dir: Path,
    discovered_law_files: Sequence[Path],
) -> None:
    """Verify no law file in scope differs from ``git_ref`` or exists untracked."""
    if not git_ref or not git_ref.strip() or git_ref.lstrip().startswith("-"):
        raise OperationalError(f"Invalid git reference for --locked-against: {git_ref!r}")

    resolved_working_dir = working_dir.resolve()
    if not resolved_working_dir.exists():
        raise OperationalError(f"Working directory does not exist: {working_dir}")

    toplevel_raw = _run_git(["rev-parse", "--show-toplevel"], cwd=resolved_working_dir)
    repo_root = Path(toplevel_raw.decode("utf-8", errors="replace").strip()).resolve()

    commit_raw = _run_git(["rev-parse", "--verify", f"{git_ref}^{{commit}}"], cwd=repo_root)
    commit_sha = commit_raw.decode("utf-8", errors="replace").strip()

    diff_raw = _run_git(
        ["-c", "core.quotepath=false", "diff", "--name-status", "-z", commit_sha, "--"],
        cwd=repo_root,
    )
    untracked_raw = _run_git(
        ["-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=repo_root,
    )
    tree_raw = _run_git(
        ["-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", "-z", commit_sha],
        cwd=repo_root,
    )

    tracked_in_commit = {
        tok.decode("utf-8", errors="replace")
        for tok in tree_raw.split(b"\x00")
        if tok
    }

    candidate_rel_paths: list[str] = []
    tokens = [tok.decode("utf-8", errors="replace") for tok in diff_raw.split(b"\x00")]
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            continue
        if status[0] in {"R", "C"}:
            if idx + 1 >= len(tokens):
                break
            candidate_rel_paths.append(tokens[idx])
            candidate_rel_paths.append(tokens[idx + 1])
            idx += 2
        else:
            if idx >= len(tokens):
                break
            candidate_rel_paths.append(tokens[idx])
            idx += 1

    for tok in untracked_raw.split(b"\x00"):
        if tok:
            candidate_rel_paths.append(tok.decode("utf-8", errors="replace"))

    discovered_resolved = {path.resolve() for path in discovered_law_files}
    tampered: set[str] = set()
    for repo_rel in candidate_rel_paths:
        display = _candidate_display_path(
            repo_rel,
            repo_root=repo_root,
            working_dir=resolved_working_dir,
            discovered_resolved=discovered_resolved,
        )
        if display is not None:
            tampered.add(display)

    for law_file in discovered_law_files:
        resolved_law = law_file.resolve()
        if not resolved_law.is_relative_to(repo_root):
            tampered.add(law_file.as_posix())
            continue
        repo_rel_posix = resolved_law.relative_to(repo_root).as_posix()
        if repo_rel_posix not in tracked_in_commit:
            if resolved_law.is_relative_to(resolved_working_dir):
                tampered.add(resolved_law.relative_to(resolved_working_dir).as_posix())
            else:
                tampered.add(repo_rel_posix)

    if tampered:
        joined = ", ".join(sorted(tampered))
        raise OperationalError(
            f"Law files differ from locked git ref '{git_ref}': {joined}"
        )


__all__ = ["verify_laws_locked"]
