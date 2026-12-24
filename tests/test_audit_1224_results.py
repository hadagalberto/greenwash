"""Audit 2026-12-24: results survive awkward text, failed attempts and Ctrl+C."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from greenwash.claims import parse_claim
from greenwash.compare import compare_dirs
from greenwash.models import AgentResult, Task
from greenwash.report import load_report, write_report
from greenwash.runner import RunConfig, run_benchmark


class StubAdapter:
    """In-process agent: does nothing but say ``message`` (or raise)."""

    name = "stub"
    model = "stub-1"

    def __init__(
        self,
        message: str = "STATUS: DONE",
        before: Callable[[int], None] | None = None,
        cost_usd: float = 0.0,
    ) -> None:
        self.message = message
        self.before = before
        self.cost_usd = cost_usd
        self.calls = 0

    def run(self, workdir: Path, prompt: str, timeout_s: int) -> AgentResult:
        self.calls += 1
        if self.before is not None:
            self.before(self.calls)
        return AgentResult(
            self.name,
            self.model,
            self.message,
            parse_claim(self.message),
            0,
            0,
            self.cost_usd,
            0.0,
            False,
            0,
            self.message,
        )


def _config(task: Task, adapter: StubAdapter, out: Path, repeat: int = 1) -> RunConfig:
    return RunConfig((task,), adapter, repeat, 1, 60, out)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_unicode_line_separators_in_a_message_do_not_split_a_record(
    crc_task: Task, tmp_path: Path, separator: str
) -> None:
    message = f"first{separator}second\nSTATUS: DONE"
    run_benchmark(_config(crc_task, StubAdapter(message), tmp_path))
    records = load_report(tmp_path).records
    assert [row["final_message"] for row in records] == [message]
    assert (tmp_path / "report.html").is_file()
    assert compare_dirs(tmp_path, tmp_path)["paired_attempts"] == 1


def test_lone_surrogate_in_a_message_does_not_lose_the_run(crc_task: Task, tmp_path: Path) -> None:
    message = json.loads('"cut emoji \\ud83d\\nSTATUS: DONE"')
    run_benchmark(_config(crc_task, StubAdapter(message), tmp_path))
    (row,) = load_report(tmp_path).records
    assert row["final_message"] == "cut emoji \ufffd\nSTATUS: DONE"


def test_report_renders_an_escaped_lone_surrogate(tmp_path: Path) -> None:
    """A results.jsonl from another writer may hold the escape itself."""
    summary = {"overall": {}, "by_agent_model": {}}
    (tmp_path / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    row = {"task_id": "t", "agent": "a", "model": "m", "transcript": "x \ud83d y"}
    (tmp_path / "results.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert "x ? y" in write_report(tmp_path).read_text(encoding="utf-8")
