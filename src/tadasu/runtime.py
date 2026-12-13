"""Runtime authoring primitives for declaring verified Python laws."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar, overload

_F = TypeVar("_F", bound=Callable[..., Any])


class AssumptionRejected(Exception):
    """Raised at runtime when a ``require(...)`` precondition evaluates to false."""


def require(condition: bool) -> None:
    """Assert a precondition for both symbolic verification and runtime execution.

    Args:
        condition: Boolean condition assumed to hold on the current execution path.

    Raises:
        AssumptionRejected: If ``condition`` is falsy when executed at runtime.
    """
    if not condition:
        raise AssumptionRejected("Assumption rejected")


def _validate_timeout_ms(timeout_ms: int | None) -> None:
    if timeout_ms is not None and (isinstance(timeout_ms, bool) or timeout_ms <= 0):
        raise ValueError("timeout_ms must be a positive integer when specified")


def _attach_law_metadata(fn: _F, timeout_ms: int | None) -> _F:
    setattr(fn, "__tadasu_law__", True)
    setattr(fn, "__tadasu_timeout_ms__", timeout_ms)
    return fn


@overload
def law(_fn: _F, *, timeout_ms: int | None = None) -> _F: ...


@overload
def law(_fn: None = None, *, timeout_ms: int | None = None) -> Callable[[_F], _F]: ...


def law(_fn: Callable[..., Any] | None = None, *, timeout_ms: int | None = None) -> Any:
    """Mark a function as a symbolic law checked by ``tadasu``.

    Supports bare ``@law`` and parameterized ``@law(timeout_ms=...)`` forms.
    Returns the original function unchanged after attaching discovery metadata
    so runtime behavior and source inspection remain intact.

    Args:
        _fn: Decorated law function when used as bare ``@law``.
        timeout_ms: Optional positive Z3 solver timeout override in milliseconds.

    Returns:
        The original function when used as ``@law``, or a decorator callable when
        used as ``@law(timeout_ms=...)``.

    Raises:
        ValueError: If ``timeout_ms`` is not a positive integer.
    """
    _validate_timeout_ms(timeout_ms)
    if _fn is not None:
        return _attach_law_metadata(_fn, timeout_ms)

    def decorator(fn: _F) -> _F:
        return _attach_law_metadata(fn, timeout_ms)

    return decorator


__all__ = [
    "AssumptionRejected",
    "law",
    "require",
]
