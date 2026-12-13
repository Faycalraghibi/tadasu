"""Sphinx configuration for tadasu documentation."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tadasu import __version__  # noqa: E402

project = "tadasu"
author = "tadasu contributors"
copyright = "2026, tadasu contributors"
version = __version__
release = __version__

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.githubpages",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
    "sphinx_copybutton",
]

templates_path: list[str] = []
exclude_patterns = ["_build", "superpowers", "Thumbs.db", ".DS_Store"]

# Napoleon & autodoc settings
napoleon_google_docstring = True
napoleon_numpy_docstring = True
napoleon_include_init_with_doc = False
autodoc_member_order = "bysource"
autodoc_typehints = "description"

# HTML theme configuration (Furo with restrained vermilion/neutral WCAG-AA palette)
html_theme = "furo"
html_title = f"tadasu {release}"
html_theme_options = {
    "sidebar_hide_name": False,
    "source_repository": "https://github.com/Faycalraghibi/tadasu/",
    "source_branch": "main",
    "source_directory": "docs/",
    "light_css_variables": {
        "color-brand-primary": "#9e2a2b",
        "color-brand-content": "#8c2324",
        "color-background-primary": "#fcfbfa",
        "color-background-secondary": "#f4f2ef",
        "color-foreground-primary": "#1c1b1a",
        "color-foreground-secondary": "#4a4744",
    },
    "dark_css_variables": {
        "color-brand-primary": "#e06c55",
        "color-brand-content": "#ea8773",
        "color-background-primary": "#161618",
        "color-background-secondary": "#1e1f22",
        "color-foreground-primary": "#ebe9e6",
        "color-foreground-secondary": "#b4b0aa",
    },
}
