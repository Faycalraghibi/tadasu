"""Opt-in pytest integration: ``pytest --tadasu`` verifies law files as test items.

Each discovered law becomes one test that passes only when its verdict is PROVED.
Laws are still verified statically; pytest never imports the law files.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tadasu.discovery import is_law_file
from tadasu.models import LawResult, OperationalError, Verdict


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("tadasu")
    group.addoption(
        "--tadasu",
        action="store_true",
        default=False,
        help="Verify tadasu law files (laws.py, *_laws.py, laws/**/*.py) as test items",
    )


# The `file_path` hook argument needs pytest>=7; older pytest would reject the plugin
# in every session of anyone who installed tadasu, so stay silent there instead.
if int(pytest.__version__.split(".")[0]) >= 7:

    def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> pytest.Collector | None:
        if not parent.config.getoption("tadasu"):
            return None
        if not is_law_file(file_path, parent.config.rootpath):
            return None
        return TadasuFile.from_parent(parent, path=file_path)


class TadasuLawFailure(Exception):
    """Raised by a law item whose verdict is not PROVED."""


class TadasuFile(pytest.File):
    def collect(self) -> Iterator[pytest.Item]:
        # Imported lazily: this plugin autoloads in every pytest run, z3 is heavy.
        from tadasu.discovery import discover_laws_in_file
        from tadasu.engine import check_paths

        try:
            if not discover_laws_in_file(self.path, self.config.rootpath):
                return  # e.g. laws/__init__.py or tests/test_laws.py
            report = check_paths([self.path], base_dir=self.config.rootpath)
        except OperationalError as exc:
            raise self.CollectError(f"tadasu: {exc.message}") from exc
        for result in report.results:
            yield TadasuItem.from_parent(
                self, name=result.law_id.rsplit("::", 1)[-1], result=result
            )


class TadasuItem(pytest.Item):
    def __init__(self, *, result: LawResult, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.result = result

    def runtest(self) -> None:
        if self.result.status != Verdict.PROVED:
            raise TadasuLawFailure(self.result)

    def repr_failure(
        self,
        excinfo: pytest.ExceptionInfo[BaseException],
        style: Any = None,
    ) -> str:
        if not isinstance(excinfo.value, TadasuLawFailure):
            return str(super().repr_failure(excinfo))
        r = self.result
        lines = [f"{r.status.value} {r.law_id} ({r.file}:{r.line})"]
        if r.failure is not None:
            lines.append(
                f"  {r.failure.kind.value} at {r.failure.span.file}:{r.failure.span.line}: "
                f"{r.failure.expression}"
            )
            if r.failure.counterexample:
                args = ", ".join(f"{k} = {v}" for k, v in r.failure.counterexample.items())
                lines.append(f"  Counterexample: {args}")
        if r.diagnostic is not None:
            lines.append(
                f"  {r.diagnostic.span.file}:{r.diagnostic.span.line}: {r.diagnostic.message}"
            )
        return "\n".join(lines)

    def reportinfo(self) -> tuple[Path, int, str]:
        return self.path, self.result.line - 1, self.result.law_id
