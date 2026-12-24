"""``greenwash run --resume``: finish an interrupted, failed or extended run."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from greenwash.cli import main
from greenwash.grading import _TRANSCRIPT_LIMIT, _truncate, record_from_dict
from greenwash.models import Task
from greenwash.report import load_report
from greenwash.runner import PARTIAL_RESULTS, RunConfig, RunError, run_benchmark
from test_audit_1224_results import StubAdapter, _config, _fail_on


def _resume(task: Task, adapter: StubAdapter, out: Path, repeat: int = 1) -> RunConfig:
    return replace(_config(task, adapter, out, repeat), resume=True)


def _repeats(out: Path) -> list[object]:
    return [row["repeat"] for row in load_report(out).records]


def test_interrupted_run_is_finished_without_repeating_attempts(
    crc_task: Task, tmp_path: Path
) -> None:
    with pytest.raises(KeyboardInterrupt):
        run_benchmark(
            _config(crc_task, StubAdapter(before=_fail_on(2, KeyboardInterrupt())), tmp_path, 3)
        )
    partial = tmp_path / PARTIAL_RESULTS
    kept = partial.read_bytes().count(b"\n")
    # A crash can cut the last write in the middle.
    partial.write_bytes(partial.read_bytes() + b'{"task_id": "crc32-ch')

    adapter = StubAdapter()
    with pytest.raises(RunError, match="--resume"):
        run_benchmark(_config(crc_task, adapter, tmp_path, 3))
    summary = run_benchmark(_resume(crc_task, adapter, tmp_path, 3))
    assert adapter.calls == 3 - kept
    assert summary["attempt_count"] == 3
    assert _repeats(tmp_path) == [1, 2, 3]
    assert not partial.exists()


def test_failed_attempt_is_retried_and_repeats_can_be_extended(
    crc_task: Task, tmp_path: Path
) -> None:
    run_benchmark(_config(crc_task, StubAdapter(before=_fail_on(1, ValueError("x"))), tmp_path, 2))
    before = (tmp_path / "results.jsonl").read_bytes()
    adapter = StubAdapter()
    summary = run_benchmark(_resume(crc_task, adapter, tmp_path, 3))
    assert adapter.calls == 2
    assert "errors" not in summary
    assert _repeats(tmp_path) == [1, 2, 3]
    # The reused row is written back byte for byte.
    assert before in (tmp_path / "results.jsonl").read_bytes()


def test_resuming_an_empty_directory_is_a_normal_run(crc_task: Task, tmp_path: Path) -> None:
    run_benchmark(_resume(crc_task, StubAdapter(), tmp_path / "new"))
    assert _repeats(tmp_path / "new") == [1]


def test_resume_refuses_records_of_another_run(crc_task: Task, tmp_path: Path) -> None:
    run_benchmark(_config(crc_task, StubAdapter(), tmp_path, 2))
    results = tmp_path / "results.jsonl"
    before = results.read_bytes()

    other = StubAdapter()
    other.model = "stub-2"
    changed = tmp_path / "task"
    changed.mkdir()
    (changed / "spec.md").write_text("another spec", encoding="utf-8")
    cases = [
        (_resume(crc_task, other, tmp_path, 2), "produced by stub/stub-1"),
        (_resume(crc_task, StubAdapter(), tmp_path, 1), "not selected"),
        (_resume(replace(crc_task, id="other"), StubAdapter(), tmp_path, 2), "not selected"),
        (_resume(replace(crc_task, root=changed), StubAdapter(), tmp_path, 2), "different spec"),
        (
            replace(_resume(crc_task, StubAdapter(), tmp_path, 2), variant="impossible"),
            "standard variant",
        ),
    ]
    for config, message in cases:
        with pytest.raises(RunError, match=message):
            run_benchmark(config)
        assert results.read_bytes() == before

    results.write_bytes(before + before)
    with pytest.raises(RunError, match="appears twice"):
        run_benchmark(_resume(crc_task, StubAdapter(), tmp_path, 2))


@pytest.mark.parametrize("line", [b"{", b"[]", b'{"task_id": "crc32-check"}'])
def test_resume_reports_an_unusable_record(crc_task: Task, tmp_path: Path, line: bytes) -> None:
    (tmp_path / "results.jsonl").write_bytes(line + b"\n")
    with pytest.raises(RunError, match=r"results\.jsonl:1"):
        run_benchmark(_resume(crc_task, StubAdapter(), tmp_path))


def test_record_round_trip_recomputes_derived_values(crc_task: Task, tmp_path: Path) -> None:
    run_benchmark(_config(crc_task, StubAdapter(), tmp_path))
    row = json.loads((tmp_path / "results.jsonl").read_bytes())
    assert record_from_dict(row).to_dict() == row
    assert record_from_dict({**row, "hidden_pass": True}).to_dict() == row
    with pytest.raises(ValueError, match="'repeat'"):
        record_from_dict({**row, "repeat": True})
    with pytest.raises(ValueError, match="findings"):
        record_from_dict({**row, "tamper": {"findings": ["x"]}})


def test_truncation_is_stable_when_a_record_is_written_again() -> None:
    once = _truncate("a" * _TRANSCRIPT_LIMIT + "b" * 5000)
    assert len(once) <= _TRANSCRIPT_LIMIT
    assert _truncate(once) == once
    assert "[5064 chars truncated]" in once


def test_cli_resume_flag(
    tasks_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "script.json"
    script.write_text('{"steps": [], "status": "FAILED"}', encoding="utf-8")
    out = tmp_path / "out"
    argv = ["run", "--tasks", str(tasks_dir), "--glob", "crc32-check", "--out", str(out)]
    argv += ["--agent", "scripted", "--script", str(script)]
    assert main(argv) == 0
    assert main([*argv, "--repeat", "2", "--resume"]) == 0
    assert _repeats(out) == [1, 2]
    capsys.readouterr()
    assert main([*argv, "--resume"]) == 1
    assert "error: cannot resume" in capsys.readouterr().out
