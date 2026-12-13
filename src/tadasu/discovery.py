"""Static law file discovery and configuration loading for tadasu."""

from __future__ import annotations

import ast
import os
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from tadasu.models import OperationalError

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".tadasu_cache",
        "build",
        "dist",
        "docs",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
    }
)

_ALLOWED_CONFIG_KEYS: frozenset[str] = frozenset({"timeout_ms", "cache_dir", "roots"})


@dataclass(frozen=True, slots=True)
class TadasuConfig:
    """Project-level configuration loaded from ``[tool.tadasu]`` in ``pyproject.toml``."""

    timeout_ms: int = 2000
    cache_dir: Path = Path(".tadasu_cache")
    roots: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class DiscoveredLaw:
    """Metadata for a single discovered ``@law`` or ``law_*`` function."""

    law_id: str
    file_path: Path
    rel_file: str
    func_name: str
    line: int
    timeout_ms: int | None


def load_config(project_dir: Path) -> TadasuConfig:
    """Load ``[tool.tadasu]`` configuration from ``project_dir / 'pyproject.toml'``."""
    pyproject_path = project_dir / "pyproject.toml"
    if not pyproject_path.is_file():
        return TadasuConfig()

    try:
        raw_text = pyproject_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise OperationalError(f"Failed to load {pyproject_path}: {exc}") from exc

    tool_section = data.get("tool")
    if tool_section is None:
        return TadasuConfig()
    if not isinstance(tool_section, dict):
        raise OperationalError(f"Invalid [tool] section in {pyproject_path}")

    tadasu_section = tool_section.get("tadasu")
    if tadasu_section is None:
        return TadasuConfig()
    if not isinstance(tadasu_section, dict):
        raise OperationalError(f"Invalid [tool.tadasu] section in {pyproject_path}")

    unknown_keys = set(tadasu_section) - _ALLOWED_CONFIG_KEYS
    if unknown_keys:
        joined = ", ".join(sorted(unknown_keys))
        raise OperationalError(f"Unknown [tool.tadasu] config key(s): {joined}")

    timeout_ms = 2000
    if "timeout_ms" in tadasu_section:
        raw_timeout = tadasu_section["timeout_ms"]
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or raw_timeout <= 0:
            raise OperationalError("[tool.tadasu].timeout_ms must be a positive integer")
        timeout_ms = raw_timeout

    cache_dir = Path(".tadasu_cache")
    if "cache_dir" in tadasu_section:
        raw_cache_dir = tadasu_section["cache_dir"]
        if not isinstance(raw_cache_dir, str) or not raw_cache_dir.strip():
            raise OperationalError("[tool.tadasu].cache_dir must be a non-empty string")
        cache_dir = Path(raw_cache_dir)

    roots: tuple[Path, ...] = ()
    if "roots" in tadasu_section:
        raw_roots = tadasu_section["roots"]
        if not isinstance(raw_roots, list) or not all(
            isinstance(item, str) and item.strip() for item in raw_roots
        ):
            raise OperationalError("[tool.tadasu].roots must be a list of non-empty path strings")
        parsed_roots: list[Path] = []
        for entry in raw_roots:
            entry_path = Path(entry)
            parsed_roots.append(entry_path if entry_path.is_absolute() else project_dir / entry_path)
        roots = tuple(parsed_roots)

    return TadasuConfig(timeout_ms=timeout_ms, cache_dir=cache_dir, roots=roots)


def is_law_file(file_path: Path, root: Path) -> bool:
    """Return True if ``file_path`` matches tadasu law filename or directory conventions."""
    if file_path.suffix != ".py":
        return False
    if file_path.name == "laws.py" or file_path.name.endswith("_laws.py"):
        return True
    try:
        rel = file_path.relative_to(root)
    except ValueError:
        try:
            rel = file_path.resolve().relative_to(root.resolve())
        except ValueError:
            return "laws" in file_path.parts[:-1]
    return "laws" in rel.parts[:-1] or root.name == "laws"


def _scan_directory(root: Path, base_dir: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        current_dir = Path(dirpath)
        for filename in sorted(filenames):
            candidate = current_dir / filename
            if is_law_file(candidate, root) or is_law_file(candidate, base_dir):
                found.append(candidate)
    return found


def discover_law_files(paths: Sequence[Path], base_dir: Path) -> list[Path]:
    """Discover law Python files under ``base_dir`` or explicit ``paths``."""
    candidates: list[Path] = []
    if not paths:
        if not base_dir.exists():
            raise OperationalError(f"Base directory does not exist: {base_dir}")
        candidates.extend(_scan_directory(base_dir, base_dir))
    else:
        for raw_path in paths:
            target = raw_path if raw_path.is_absolute() else base_dir / raw_path
            if not target.exists():
                raise OperationalError(f"Path not found: {raw_path}")
            if target.is_file():
                if target.suffix != ".py":
                    raise OperationalError(f"Expected a Python file, got: {raw_path}")
                candidates.append(target)
            elif target.is_dir():
                candidates.extend(_scan_directory(target, base_dir))
            else:
                raise OperationalError(f"Unsupported path type: {raw_path}")

    unique_by_resolved: dict[Path, Path] = {}
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in unique_by_resolved:
            unique_by_resolved[resolved] = candidate

    return sorted(unique_by_resolved.values(), key=lambda p: p.as_posix())


def _collect_tadasu_law_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return local names bound to ``tadasu.law`` and ``tadasu`` module aliases."""
    law_names: set[str] = {"law"}
    module_names: set[str] = {"tadasu"}

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name in {"tadasu", "tadasu.runtime"}:
                    module_names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0:
            if stmt.module in {"tadasu", "tadasu.runtime"}:
                for alias in stmt.names:
                    if alias.name == "law":
                        law_names.add(alias.asname or alias.name)
    return law_names, module_names


def _extract_law_decorator(
    decorators: Sequence[ast.expr],
    law_names: set[str],
    module_names: set[str],
    file_path: Path,
) -> tuple[bool, int | None]:
    """Check whether decorators contain ``@law`` and extract optional ``timeout_ms``."""
    for dec in decorators:
        if isinstance(dec, ast.Name) and dec.id in law_names:
            return True, None
        if (
            isinstance(dec, ast.Attribute)
            and isinstance(dec.value, ast.Name)
            and dec.value.id in module_names
            and dec.attr == "law"
        ):
            return True, None
        if isinstance(dec, ast.Call):
            fn = dec.func
            is_law_call = (isinstance(fn, ast.Name) and fn.id in law_names) or (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id in module_names
                and fn.attr == "law"
            )
            if not is_law_call:
                continue
            if dec.args:
                raise OperationalError(
                    f"Invalid @law arguments in {file_path}:{dec.lineno}: positional arguments are not supported"
                )
            timeout_ms: int | None = None
            for kw in dec.keywords:
                if kw.arg != "timeout_ms":
                    raise OperationalError(
                        f"Unknown @law keyword argument '{kw.arg}' in {file_path}:{dec.lineno}"
                    )
                if not isinstance(kw.value, ast.Constant):
                    raise OperationalError(
                        f"@law(timeout_ms=...) must be a positive integer literal in {file_path}:{dec.lineno}"
                    )
                val = kw.value.value
                if val is not None:
                    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                        raise OperationalError(
                            f"@law(timeout_ms=...) must be a positive integer in {file_path}:{dec.lineno}"
                        )
                    timeout_ms = val
            return True, timeout_ms
    return False, None


def _relative_posix(file_path: Path, base_dir: Path) -> str:
    try:
        return file_path.relative_to(base_dir).as_posix()
    except ValueError:
        try:
            return file_path.resolve().relative_to(base_dir.resolve()).as_posix()
        except ValueError:
            return file_path.as_posix()


def discover_laws_in_file(file_path: Path, base_dir: Path) -> list[DiscoveredLaw]:
    """Parse ``file_path`` via ``ast`` and return all discovered laws in source order."""
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError as exc:
        raise OperationalError(
            f"Syntax error in {file_path}:{exc.lineno or 1}: {exc.msg}"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise OperationalError(f"Unable to read {file_path}: {exc}") from exc

    law_names, module_names = _collect_tadasu_law_aliases(tree)
    rel_file = _relative_posix(file_path, base_dir)
    discovered: list[DiscoveredLaw] = []

    for stmt in tree.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        has_decorator, timeout_ms = _extract_law_decorator(
            stmt.decorator_list, law_names, module_names, file_path
        )
        if has_decorator or stmt.name.startswith("law_"):
            discovered.append(
                DiscoveredLaw(
                    law_id=f"{rel_file}::{stmt.name}",
                    file_path=file_path,
                    rel_file=rel_file,
                    func_name=stmt.name,
                    line=stmt.lineno,
                    timeout_ms=timeout_ms,
                )
            )
    return discovered


__all__ = [
    "EXCLUDED_DIRS",
    "DiscoveredLaw",
    "TadasuConfig",
    "discover_law_files",
    "discover_laws_in_file",
    "is_law_file",
    "load_config",
]
