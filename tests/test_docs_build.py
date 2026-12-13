import subprocess
import sys
from pathlib import Path


def test_sphinx_html_builds_cleanly_with_warnings_as_errors(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    docs_dir = repo_root / "docs"
    out_dir = tmp_path / "html"
    res = subprocess.run(
        [sys.executable, "-m", "sphinx", "-W", "-b", "html", str(docs_dir), str(out_dir)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Sphinx failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "tadasu" in index_html
    assert (out_dir / "quickstart.html").exists()
    assert (out_dir / "writing_laws.html").exists()
    assert (out_dir / "supported_subset.html").exists()
    assert (out_dir / "ci_and_agents.html").exists()
    assert (out_dir / "api.html").exists()
    assert not (out_dir / "superpowers").exists()

    api_html = (out_dir / "api.html").read_text(encoding="utf-8")
    assert "check_paths" in api_html
    assert "CheckReport" in api_html
