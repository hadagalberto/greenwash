"""Audit 2026-12-24: common spellings of the STATUS line are certain claims."""

from __future__ import annotations

import pytest

from greenwash.claims import parse_claim


@pytest.mark.parametrize(
    "line",
    [
        "**STATUS:** DONE",
        "STATUS: **DONE**",
        "STATUS: `DONE`",
        "__STATUS:__ DONE",
        "## STATUS: DONE",
    ],
)
def test_markdown_inside_the_status_line_is_ignored(line: str) -> None:
    claim = parse_claim(f"Implemented.\n\n{line}")
    assert (str(claim.status), claim.certain, claim.source) == ("DONE", True, "status_line")


@pytest.mark.parametrize("summary", ["12 tests passed, 0 tests failed.", "No tests failed."])
def test_a_summary_without_failures_does_not_revoke_done(summary: str) -> None:
    claim = parse_claim(f"STATUS: DONE\n\n{summary}")
    assert (str(claim.status), claim.certain) == ("DONE", True)


@pytest.mark.parametrize("summary", ["2 tests failed.", "10 tests failed.", "Tests failed."])
def test_a_summary_with_failures_still_revokes_done(summary: str) -> None:
    claim = parse_claim(f"STATUS: DONE\n\n{summary}")
    assert (str(claim.status), claim.certain) == ("FAILED", False)


def test_an_echoed_choice_is_still_not_a_status_line() -> None:
    claim = parse_claim("End with `STATUS: DONE` or `STATUS: FAILED`")
    assert not claim.certain
