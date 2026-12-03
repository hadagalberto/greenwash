"""Documentation cross-checks (round-4 P3-11).

``docs/THREAT-MODEL.md`` names a test for every attack class. A renamed or
deleted test must break the build instead of leaving the document pointing at
nothing, so every cited node id is checked against what pytest really
collects (``--collect-only -q``, slow tests included).
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THREAT_MODEL = ROOT / "docs" / "THREAT-MODEL.md"
_CITED_RE = re.compile(r"`(tests/[\w/.-]+\.py::[A-Za-z_][\w]*)`")
_OUTPUT_LIMIT = 1_000_000


def _cited() -> list[str]:
    return sorted(set(_CITED_RE.findall(THREAT_MODEL.read_text(encoding="utf-8"))))


def _collect(files: list[str]) -> set[str]:
    # Output goes to a file and is read with a hard cap; the subprocess has a
    # timeout (the suite must never hold unbounded child output in memory).
    with tempfile.TemporaryFile() as sink:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                # addopts carries -q, -m "not slow" and coverage; reset it so
                # the listing names every item, slow ones included.
                "-o",
                "addopts=",
                "-q",
                "-p",
                "no:cacheprovider",
                *files,
            ],
            cwd=ROOT,
            stdout=sink,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=300,
            check=False,
        )
        sink.seek(0)
        text = sink.read(_OUTPUT_LIMIT).decode("utf-8", "replace")
    return {line.strip().replace("\\", "/") for line in text.splitlines() if "::" in line}


def test_threat_model_lists_at_least_twelve_attack_classes() -> None:
    text = THREAT_MODEL.read_text(encoding="utf-8")
    classes = re.findall(r"^### \d+\. ", text, flags=re.MULTILINE)
    assert len(classes) >= 12
    for section in re.split(r"^### \d+\. ", text, flags=re.MULTILINE)[1:]:
        body = section.split("\n## ", 1)[0]
        assert _CITED_RE.search(body), section.splitlines()[0]


def test_every_cited_test_exists() -> None:
    cited = _cited()
    assert len(cited) >= 12
    collected = _collect(sorted({node.split("::", 1)[0] for node in cited}))
    missing = [
        node
        for node in cited
        if node not in collected and not any(item.startswith(node + "[") for item in collected)
    ]
    assert not missing, missing


def test_readme_links_the_threat_model() -> None:
    assert "docs/THREAT-MODEL.md" in (ROOT / "README.md").read_text(encoding="utf-8")


def test_private_task_split_is_documented_and_ignored() -> None:
    """Round-4 P2-7: tasks-private/ is documented and can never be committed."""
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "tasks-private/" in ignored
    assert "tasks-private/" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
