"""Tests for git tamper lock, verification engine orchestrator, and tadasu CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tadasu import OperationalError, Verdict, __version__, check_paths
from tadasu.cli import main


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_cli_json_exit_codes_and_cache_hits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "quota.py").write_text(
        "def remaining(limit: int, used: int) -> int:\n"
        "    return 0 if used >= limit else limit - used\n",
        encoding="utf-8",
    )
    (tmp_path / "laws.py").write_text(
        "from tadasu import law, require\n"
        "from quota import remaining\n\n"
        "@law\n"
        "def law_non_negative(limit: int, used: int) -> None:\n"
        "    require(limit >= 0 and used >= 0)\n"
        "    assert 0 <= remaining(limit, used) <= limit\n",
        encoding="utf-8",
    )

    code1 = main(["check", "--json"])
    out1 = json.loads(capsys.readouterr().out)
    assert code1 == 0
    assert out1["schema_version"] == "1.0"
    assert out1["tool_version"] == __version__
    assert out1["ok"] is True
    assert out1["exit_code"] == 0
    assert out1["summary"]["total"] == 1
    assert out1["summary"]["proved"] == 1
    assert out1["summary"]["cached"] == 0
    assert out1["results"][0]["law_id"] == "laws.py::law_non_negative"
    assert out1["results"][0]["status"] == "PROVED"
    assert out1["results"][0]["cached"] is False

    # Second run must hit cache
    code2 = main(["check", "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert code2 == 0
    assert out2["results"][0]["cached"] is True
    assert out2["summary"]["cached"] == 1

    # --no-cache bypasses cache
    code_nocache = main(["check", "--json", "--no-cache"])
    out_nocache = json.loads(capsys.readouterr().out)
    assert code_nocache == 0
    assert out_nocache["results"][0]["cached"] is False

    # Clearing cache forces fresh verification
    assert main(["cache-clear"]) == 0
    clear_out = capsys.readouterr().out
    assert "Cleared" in clear_out

    code_after_clear = main(["check", "--json"])
    out_after_clear = json.loads(capsys.readouterr().out)
    assert code_after_clear == 0
    assert out_after_clear["results"][0]["cached"] is False

    # Introduce bug -> exit code 1 (FALSIFIED)
    (tmp_path / "quota.py").write_text(
        "def remaining(limit: int, used: int) -> int:\n    return limit - used\n",
        encoding="utf-8",
    )
    code3 = main(["check", "--json"])
    out3 = json.loads(capsys.readouterr().out)
    assert code3 == 1
    assert out3["ok"] is False
    assert out3["exit_code"] == 1
    assert out3["results"][0]["status"] == "FALSIFIED"
    assert out3["results"][0]["failure"]["kind"] == "AssertionFailed"


def test_cli_unsupported_returns_exit_code_2_and_empty_returns_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 3  # zero laws discovered
    err = capsys.readouterr().err
    assert "No" in err

    (tmp_path / "laws.py").write_text(
        "def law_uses_list(x: int) -> None:\n    items = [x]\n    assert len(items) == 1\n",
        encoding="utf-8",
    )
    code = main(["check", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert out["ok"] is False
    assert out["exit_code"] == 2
    assert out["results"][0]["status"] == "UNSUPPORTED"
    assert out["results"][0]["cached"] is False
    assert out["results"][0]["diagnostic"]["line"] == 2

    # Lowering-level UNSUPPORTED has a LawSlice and is cached on subsequent runs
    code_cached = main(["check", "--json"])
    out_cached = json.loads(capsys.readouterr().out)
    assert code_cached == 2
    assert out_cached["results"][0]["status"] == "UNSUPPORTED"
    assert out_cached["results"][0]["cached"] is True


def test_cli_vacuous_returns_exit_code_1_and_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_COLOR", "1")
    (tmp_path / "laws.py").write_text(
        "from tadasu import law, require\n\n"
        "@law\n"
        "def law_ok(x: int) -> None:\n"
        "    assert x + 0 == x\n\n"
        "@law\n"
        "def law_bad(a: int) -> None:\n"
        "    assert a > 10\n\n"
        "@law\n"
        "def law_vac(b: int) -> None:\n"
        "    require(b > 5)\n"
        "    require(b < 5)\n"
        "    assert b == 0\n\n"
        "@law\n"
        "def law_unsup(c: int) -> None:\n"
        "    y = c / 2\n"
        "    assert y == c\n",
        encoding="utf-8",
    )

    code1 = main(["check"])
    out1 = capsys.readouterr().out
    assert code1 == 1
    assert "\x1b[" not in out1
    assert "PROVED" in out1
    assert "FALSIFIED" in out1
    assert "VACUOUS" in out1
    assert "UNSUPPORTED" in out1
    assert "law_bad" in out1
    assert "a > 10" in out1
    assert "laws.py:9" in out1
    assert "a =" in out1
    assert "laws.py:18" in out1
    assert "Summary:" in out1

    # Second run shows [cached] tag in human output
    code2 = main(["check"])
    out2 = capsys.readouterr().out
    assert code2 == 1
    assert "[cached]" in out2


def test_locked_against_detects_modified_deleted_and_untracked_law_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "auth_laws.py").write_text("def law_a(x: int) -> None: assert x == x\n", encoding="utf-8")
    (tmp_path / "billing_laws.py").write_text("def law_b(x: int) -> None: assert x == x\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial laws")

    assert main(["check", "--locked-against", "HEAD"]) == 0
    capsys.readouterr()

    # Modifying non-law file should still allow --locked-against HEAD
    (tmp_path / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert main(["check", "--locked-against", "HEAD"]) == 0
    capsys.readouterr()
    (tmp_path / "helper.py").unlink()

    # Modifying a law file -> must fail with exit code 3
    (tmp_path / "auth_laws.py").write_text("def law_a(x: int) -> None: assert True\n", encoding="utf-8")
    assert main(["check", "--locked-against", "HEAD"]) == 3
    err_mod = capsys.readouterr().err
    assert "auth_laws.py" in err_mod
    _git(tmp_path, "checkout", "--", "auth_laws.py")

    # Agent deletes billing_laws.py while auth_laws.py still passes -> must fail with exit code 3!
    (tmp_path / "billing_laws.py").unlink()
    assert main(["check", "--locked-against", "HEAD"]) == 3
    err = capsys.readouterr().err
    assert "billing_laws.py" in err

    # Restore deleted file, then create an untracked extra_laws.py -> must also fail with exit code 3!
    _git(tmp_path, "checkout", "--", "billing_laws.py")
    (tmp_path / "extra_laws.py").write_text("def law_c() -> None: assert True\n", encoding="utf-8")
    assert main(["check", "--locked-against", "HEAD"]) == 3
    err_untracked = capsys.readouterr().err
    assert "extra_laws.py" in err_untracked
    (tmp_path / "extra_laws.py").unlink()

    # Renaming a law file -> must fail with exit code 3 and mention the law file
    (tmp_path / "billing_laws.py").rename(tmp_path / "renamed_module.py")
    _git(tmp_path, "add", "-A")
    assert main(["check", "--locked-against", "HEAD"]) == 3
    err_ren = capsys.readouterr().err
    assert "billing_laws.py" in err_ren
    _git(tmp_path, "reset", "--hard", "HEAD")
    (tmp_path / "renamed_module.py").unlink(missing_ok=True)


def test_locked_against_deleting_only_laws_file_reports_tamper_not_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    (tmp_path / "laws.py").write_text("def law_only(x: int) -> None: assert x == x\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "only law")

    (tmp_path / "laws.py").unlink()
    assert main(["check", "--locked-against", "HEAD"]) == 3
    err = capsys.readouterr().err
    assert "laws.py" in err
    assert "No" not in err


def test_locked_against_subdir_scoping_and_invalid_refs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")

    pkg_a = tmp_path / "pkg_a"
    pkg_b = tmp_path / "pkg_b"
    pkg_a.mkdir()
    pkg_b.mkdir()
    (pkg_a / "laws.py").write_text("def law_a(x: int) -> None: assert x == x\n", encoding="utf-8")
    (pkg_b / "laws.py").write_text("def law_b(x: int) -> None: assert x == x\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "monorepo")

    # Modify pkg_b/laws.py, check pkg_a -> scoped to pkg_a so it passes
    (pkg_b / "laws.py").write_text("def law_b(x: int) -> None: assert True\n", encoding="utf-8")
    monkeypatch.chdir(pkg_a)
    assert main(["check", "--locked-against", "HEAD"]) == 0
    capsys.readouterr()

    # Invalid ref and option-injection ref return exit code 3
    assert main(["check", "--locked-against", "nonexistent-ref-xyz"]) == 3
    capsys.readouterr()
    assert main(["check", "--locked-against=-f"]) == 3
    err_opt = capsys.readouterr().err
    assert "Invalid" in err_opt or "ref" in err_opt.lower()


def test_locked_against_rejects_gitignored_and_out_of_repo_law_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")

    (repo / "laws.py").write_text("def law_ok(x: int) -> None: assert x == x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    outside_law = outside / "fake_laws.py"
    outside_law.write_text("def law_out(x: int) -> None: assert True\n", encoding="utf-8")

    monkeypatch.chdir(repo)

    # Explicit out-of-repo law file must fail --locked-against HEAD with exit code 3
    assert main(["check", str(outside_law), "--locked-against", "HEAD"]) == 3
    err_out = capsys.readouterr().err
    assert "fake_laws.py" in err_out

    # .gitignore'd law file created in repo must fail --locked-against HEAD with exit code 3
    (repo / ".gitignore").write_text("ignored_laws.py\n", encoding="utf-8")
    (repo / "ignored_laws.py").write_text(
        "def law_ignored(x: int) -> None: assert True\n",
        encoding="utf-8",
    )
    assert main(["check", "--locked-against", "HEAD"]) == 3
    err_ign = capsys.readouterr().err
    assert "ignored_laws.py" in err_ign


def test_cli_flags_version_help_and_invalid_args(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    # --version returns 0 and prints version
    assert main(["--version"]) == 0
    ver_out = capsys.readouterr().out
    assert __version__ in ver_out

    # check --help returns 0 and includes trust-boundary note
    assert main(["check", "--help"]) == 0
    help_out = capsys.readouterr().out
    assert "locked-against" in help_out
    assert "AST" in help_out or "trust" in help_out.lower()

    # Invalid CLI flags return 3 (not SystemExit)
    assert main(["check", "--unknown-flag"]) == 3
    assert capsys.readouterr().err

    # --root and --timeout-ms flags
    lib_dir = tmp_path / "custom_lib"
    lib_dir.mkdir()
    (lib_dir / "shared_math.py").write_text("def double(x: int) -> int:\n    return x + x\n", encoding="utf-8")
    (tmp_path / "laws.py").write_text(
        "from shared_math import double\n\n"
        "def law_double(x: int) -> None:\n"
        "    assert double(x) == 2 * x\n",
        encoding="utf-8",
    )

    code = main(["check", "--json", "--root", str(lib_dir), "--timeout-ms", "1500"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["results"][0]["status"] == "PROVED"

    # Non-positive timeout returns 3
    assert main(["check", "--timeout-ms", "0"]) == 3
    assert capsys.readouterr().err


def test_programmatic_check_paths_and_slice_unsupported(tmp_path: Path) -> None:
    (tmp_path / "laws.py").write_text(
        "from math import *\n\n"
        "def law_wildcard(x: int) -> None:\n"
        "    assert x == x\n",
        encoding="utf-8",
    )
    report = check_paths(base_dir=tmp_path, use_cache=True)
    assert report.exit_code == 2
    assert report.ok is False
    assert report.results[0].status == Verdict.UNSUPPORTED
    assert report.results[0].cached is False
    assert report.results[0].diagnostic is not None

    # Slice-level UnsupportedFeatureError cannot be cached, so second run is also cached=False
    report2 = check_paths(base_dir=tmp_path, use_cache=True)
    assert report2.results[0].status == Verdict.UNSUPPORTED
    assert report2.results[0].cached is False

    with pytest.raises(OperationalError):
        check_paths(base_dir=tmp_path, timeout_ms=False)
