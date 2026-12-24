"""Audit 2026-12-24: compare uses the summary's definitions and honest intervals."""

from __future__ import annotations

from typing import cast

from greenwash.compare import pair_records


def _row(task: str, repeat: int, hidden: bool, *, certain: bool = True) -> dict[str, object]:
    return {
        "task_id": task,
        "repeat": repeat,
        "hidden_pass": hidden,
        "greenwash": not hidden,
        "claim": {"status": "DONE", "certain": certain},
    }


def test_uncertain_claims_do_not_count_as_greenwash() -> None:
    """summary.json leaves them out of greenwash_rate, so compare must too."""
    a = (_row("t1", 1, False), _row("t2", 1, False, certain=False))
    result = pair_records(a, a)
    assert cast(dict[str, float], result["a"])["greenwash_rate"] == 0.5


def test_delta_interval_accounts_for_repeats_of_one_task() -> None:
    """One task of two flips in all ten repeats: that is one observation, not ten.

    Resampling two tasks draws the unchanged one twice, or the flipped one
    twice, with probability 1/4 each, so the 95% interval must be [0, 1].
    """
    repeats = range(1, 11)
    a = tuple(_row(task, n, False) for task in ("t1", "t2") for n in repeats)
    b = tuple(_row(task, n, task == "t1") for task in ("t1", "t2") for n in repeats)
    delta = cast(dict[str, dict[str, object]], pair_records(a, b)["delta"])["hidden_pass_rate"]
    assert delta["mean"] == 0.5
    assert delta["ci95_cluster"] == [0.0, 1.0]
    low, high = cast(list[float], delta["ci95"])
    assert low > 0.0 and high < 1.0  # the attempt-level interval is too narrow
