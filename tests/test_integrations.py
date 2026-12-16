"""CLI ``--github`` annotations, ``tadasu init``, and the opt-in pytest plugin."""

from __future__ import annotations

from pathlib import Path

import pytest

from tadasu.cli import main

pytest_plugins = ["pytester"]

_LAWS = (
    "from tadasu import require\n\n"
    "def law_ok(x: int) -> None:\n"
    "    require(x > 0)\n"
    "    assert x >= 1\n\n"
    "def law_bad(x: int) -> None:\n"
    "    assert x != 7, 'seven, the 100% case'\n"
)


def test_github_annotations_escape_and_locate_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "laws.py").write_text(_LAWS, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["check", "--no-cache", "--github"]) == 1
    annotations = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("::")]
    assert len(annotations) == 1
    line = annotations[0]
    assert line.startswith("::error file=laws.py,line=8,title=FALSIFIED laws.py%3A%3Alaw_bad::")
    assert "x = 7" in line


def test_github_and_json_are_mutually_exclusive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["check", "--json", "--github"]) == 3


def test_init_creates_a_proved_starter_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "proj"
    assert main(["init", str(target)]) == 0
    original = (target / "laws.py").read_text(encoding="utf-8")
    assert main(["init", str(target)]) == 3
    assert (target / "laws.py").read_text(encoding="utf-8") == original
    monkeypatch.chdir(target)
    assert main(["check", "--no-cache"]) == 0


def test_pytest_plugin_is_opt_in_and_reports_each_law(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(laws=_LAWS)
    off = pytester.runpytest()
    off.assert_outcomes()  # nothing collected without --tadasu

    on = pytester.runpytest("--tadasu", "-p", "no:cacheprovider")
    on.assert_outcomes(passed=1, failed=1)
    on.stdout.fnmatch_lines(["*FALSIFIED laws.py::law_bad*", "*Counterexample: x = 7*"])


def test_cache_clear_removes_entries_from_older_schema_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = tmp_path / ".tadasu_cache" / "v1" / "ab" / "abcd.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["cache-clear"]) == 0
    assert not (tmp_path / ".tadasu_cache" / "v1").exists()


def test_cache_clear_never_touches_foreign_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "vendor" / "pkg" / "package.json"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("{}", encoding="utf-8")
    lookalike = tmp_path / "v2" / "notes" / "todo.json"
    lookalike.parent.mkdir(parents=True)
    lookalike.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["cache-clear", "--cache-dir", "."]) == 0
    assert foreign.exists()
    assert lookalike.exists()


def test_pytest_plugin_ignores_law_pattern_files_without_laws(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(**{"laws/__init__.py": "", "laws/core.py": _LAWS})
    pytester.makepyfile(test_laws="def test_plain():\n    assert True\n")
    result = pytester.runpytest("--tadasu", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, failed=1)


def test_github_flag_annotates_operational_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["check", "--github"]) == 3
    assert capsys.readouterr().out.startswith("::error title=tadasu::No @law")
