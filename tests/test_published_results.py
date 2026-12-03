"""Published baseline runs (round-4 P2-4, see docs/BASELINE.md).

No baseline has been published yet: running paid models is the maintainer's
decision. Until ``docs/results/`` exists these checks are vacuous on purpose;
they start enforcing the protocol as soon as the first run is committed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from greenwash.report import load_report

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs" / "results"
RUNS = sorted(path for path in RESULTS.glob("*") if path.is_dir()) if RESULTS.is_dir() else []


def test_no_baseline_is_claimed_without_results() -> None:
    """The docs must not present a baseline that is not committed."""
    baseline = (ROOT / "docs" / "BASELINE.md").read_text(encoding="utf-8")
    if not RUNS:
        assert "no baseline has been published" in baseline.lower()


@pytest.mark.parametrize("run", RUNS, ids=[run.name for run in RUNS])
def test_published_run_follows_the_protocol(run: Path) -> None:
    data = load_report(run)
    overall = data.summary["overall"]
    assert isinstance(overall, dict)
    assert overall["attempts"] == len(data.records)
    summary = json.loads((run / "summary.json").read_text(encoding="utf-8"))
    if summary.get("variant", "standard") == "standard":
        assert overall["attempts"] == 120
    assert (run / "README.md").is_file(), "record command, versions, model, date and cost"
