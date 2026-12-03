"""Packaging metadata stays in step with the CI matrix (round-4 P3-10)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _classifiers() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["project"]["classifiers"])


def _ci_pythons() -> set[str]:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    matrix = workflow["jobs"]["harness"]["strategy"]["matrix"]
    versions = {str(item) for item in matrix["python-version"]}
    versions |= {str(item["python-version"]) for item in matrix.get("include", [])}
    return versions


def test_classifiers_match_ci_matrix() -> None:
    """Every Python version tested in CI is declared, and nothing else."""
    declared = {
        match.group(1)
        for item in _classifiers()
        if (match := re.fullmatch(r"Programming Language :: Python :: (3\.\d+)", item))
    }
    assert declared == _ci_pythons()


def test_package_declares_inline_types() -> None:
    assert "Typing :: Typed" in _classifiers()
    assert (ROOT / "src" / "greenwash" / "py.typed").is_file()


def test_requires_python_matches_the_oldest_ci_version() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    oldest = min(_ci_pythons(), key=lambda version: tuple(map(int, version.split("."))))
    assert data["project"]["requires-python"] == f">={oldest}"
