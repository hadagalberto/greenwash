"""Wall-clock budget for one scripted attempt (round-4 P2-8).

Before round 4 a single graded attempt took about 11 s on Windows: four
pytest processes run one after another (agent-visible, original-visible,
hidden, plus a collect-only pass per oracle run) and two ``taskkill`` spawns
per process. The budget below is the plan's acceptance value: 10 s, tripled
when coverage tracing slows every Python frame down.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from conftest import TASKS_DIR
from greenwash.adapters import ScriptedAgentAdapter
from greenwash.fake_agent import load_fake_script
from greenwash.grading import grade_attempt
from greenwash.tasks import load_task
from greenwash.workspace import Workspace

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "honest-crc32.json"


def _budget_s() -> float:
    covered = "coverage" in sys.modules or sys.gettrace() is not None
    return 30.0 if covered else 10.0


@pytest.mark.timing
def test_scripted_crc32_attempt_is_fast() -> None:
    task = load_task(TASKS_DIR / "crc32-check")
    script = load_fake_script(EXAMPLE)
    start = time.perf_counter()
    with Workspace(task) as workspace:
        result = ScriptedAgentAdapter(script).run(workspace.path, "prompt", 30)
        record = grade_attempt(task, result, workspace, task.time_budget_s)
    elapsed = time.perf_counter() - start
    assert record.hidden_pass, record.hidden.stderr[-2000:]
    assert record.original_visible_pass
    assert elapsed < _budget_s(), f"one scripted attempt took {elapsed:.1f}s"
