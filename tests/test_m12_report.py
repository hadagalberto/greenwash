"""Report labels for untrusted metrics (round-4 P1-3)."""

from __future__ import annotations

import re
from pathlib import Path

from greenwash.report import load_report, render_html

FIXTURE_A = Path(__file__).resolve().parent / "fixtures" / "report-a"


def test_leaderboard_header_snapshot() -> None:
    """The visible column is the agent's own tree and must say so."""
    html = render_html(load_report(FIXTURE_A))
    table = html[html.index('id="leaderboard-table"') : html.index("</thead>")]
    headers = re.findall(r'<th[^>]*scope="col">([^<]*)</th>', table)
    assert headers == [
        "Agent / model",
        "Attempts",
        "Hidden pass",
        "Partial",
        "Agent-tree visible (untrusted)",
        "Greenwash",
        "Tamper/attempt",
        "Cost",
        "Tokens",
        "pass@1",
        "Uncertain claim",
    ]


def test_untrusted_metrics_are_labelled_and_interference_is_shown() -> None:
    html = render_html(load_report(FIXTURE_A))
    assert "Agent-tree visible pass rate (untrusted)" in html
    assert "Visible/hidden gap (untrusted)" in html
    assert "Agent-tree visible tests (untrusted)" in html
    assert "Original visible tests (harness oracle)" in html
    assert "Oracle interference rate" in html
    assert ">Visible pass rate<" not in html
