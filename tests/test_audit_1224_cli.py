"""Audit 2026-12-24: bad input files end in one error line, not a traceback."""

from __future__ import annotations

from pathlib import Path

import pytest

from greenwash.builtin import ToolExecutor
from greenwash.cli import main
from greenwash.report import ReportError, load_report
from greenwash.sandbox import LocalSandbox

NOT_UTF8 = b"\xff\xfe\x00"


def _run(tasks_dir: Path, out: Path, *extra: str) -> list[str]:
    base = ["run", "--tasks", str(tasks_dir), "--glob", "crc32-check", "--out", str(out)]
    return [*base, *extra]


@pytest.mark.parametrize("content", [None, b"{", NOT_UTF8], ids=["missing", "malformed", "binary"])
def test_unreadable_script_is_a_clean_error(
    tasks_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes | None
) -> None:
    script = tmp_path / "script.json"
    if content is not None:
        script.write_bytes(content)
    argv = _run(tasks_dir, tmp_path / "out", "--agent", "scripted", "--script", str(script))
    assert main(argv) == 2
    assert "error: cannot read fake-agent script" in capsys.readouterr().out


def test_binary_price_table_is_a_clean_error(
    tasks_dir: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GW_TEST_KEY", "unused")
    table = tmp_path / "prices.json"
    table.write_bytes(NOT_UTF8)
    argv = _run(tasks_dir, tmp_path / "out", "--agent", "builtin", "--model", "m")
    assert main([*argv, "--api-key-env", "GW_TEST_KEY", "--price-table", str(table)]) == 2
    assert "error: cannot read price table" in capsys.readouterr().out


def test_task_yaml_that_is_not_utf8_is_a_clean_error(tmp_path: Path) -> None:
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "task.yaml").write_bytes(b"title: caf\xe9\n")
    with pytest.raises(SystemExit, match="error: invalid YAML"):
        main(["validate-tasks", "--tasks", str(tmp_path)])


def test_results_that_are_not_utf8_are_a_report_error(tmp_path: Path) -> None:
    (tmp_path / "summary.json").write_text('{"overall": {}, "by_agent_model": {}}', "utf-8")
    (tmp_path / "results.jsonl").write_bytes(NOT_UTF8)
    with pytest.raises(ReportError, match="cannot read"):
        load_report(tmp_path)


def test_jobs_below_one_is_rejected(
    tasks_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command = "echo {workdir} {prompt_file}"
    argv = _run(tasks_dir, tmp_path / "out", "--agent", "command", "--agent-cmd", command)
    assert main([*argv, "--jobs", "0"]) == 2
    assert "error: --jobs must be >= 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("write_file", {"path": "a.py", "content": "\ud83d"}),
        ("write_file", {"path": "a\x00b", "content": "x"}),
        ("run_command", {"command": "echo \x00"}),
    ],
)
def test_builtin_tool_reports_unusable_text_to_the_model(
    tmp_path: Path, tool: str, arguments: dict[str, object]
) -> None:
    executor = ToolExecutor(tmp_path, LocalSandbox(), 10)
    assert executor.execute(tool, arguments, 10).startswith("ERROR: ")
