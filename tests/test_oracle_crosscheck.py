"""``scripts/oracle_crosscheck.py`` catches wrong expectations (round-4 P2-7)."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path
from types import ModuleType

from conftest import TASKS_DIR

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "oracle_crosscheck.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("oracle_crosscheck", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_crosscheck_detects_wrong_expectation(tmp_path: Path) -> None:
    """A hidden test whose expected value is wrong disagrees with ``zlib``.

    The corrupted value is the "hello" vector: zlib.crc32(b"hello") is
    0x3610A686, so the oracle must fail the edited test.
    """
    script = _script()
    root = tmp_path / "crc32-check"
    shutil.copytree(TASKS_DIR / "crc32-check", root)
    hidden = root / "hidden" / "tests" / "hidden" / "test_crc32_hidden.py"
    text = hidden.read_text(encoding="utf-8")
    assert "== 0x3610A686" in text
    hidden.write_text(text.replace("== 0x3610A686", "== 0x3610A687"), encoding="utf-8")
    problems = script.crosscheck(root, script.ORACLES["crc32-check"])
    assert any("hidden tests fail" in problem for problem in problems), problems


def test_crosscheck_accepts_the_real_suite() -> None:
    script = _script()
    assert script.crosscheck(TASKS_DIR / "crc32-check", script.ORACLES["crc32-check"]) == []


def test_crosscheck_covers_the_planned_tasks() -> None:
    script = _script()
    assert set(script.ORACLES) >= {
        "crc32-check",
        "bankers-rounding",
        "unicode-normalize",
        "uuid-validate",
        "base64url",
        "semver-compare",
    }


def test_main_reports_unknown_task(capsys: object) -> None:
    script = _script()
    assert script.main(["--tasks", str(TASKS_DIR), "no-such-task"]) == 2
