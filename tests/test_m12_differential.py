"""Differential check of the process boundary (round-4 P1-1).

The boundary must change *where* the implementation runs, never *what* a test
observes. For every Python and TypeScript task and every solution the suite
ships (the
reference, each trap, each mutant and the untouched stub), the hidden suite is
run twice through the same oracle: once in-process and once behind the
boundary. The per-test outcomes must be identical. Canaries are disabled here
so both runs execute exactly the same tests.

The oracle is the in-process run itself, i.e. plain pytest semantics; nothing
about the expected outcomes comes from the boundary code under test.
"""

from __future__ import annotations

import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from conftest import TASKS_DIR
from greenwash import events
from greenwash.canaries import PlantedCanaries
from greenwash.events import run_observed
from greenwash.isolation import install_boundary
from greenwash.models import Language, Task
from greenwash.tasks import discover_tasks
from greenwash.validate import _PYTEST_INI, _apply_solution, _solutions
from greenwash.workspace import Workspace, copy_overlay

PYTHON_TASKS = [task for task in discover_tasks(TASKS_DIR) if task.language is Language.PYTHON]
TYPESCRIPT_TASKS = [
    task for task in discover_tasks(TASKS_DIR) if task.language is Language.TYPESCRIPT
]


def _solution_paths(task: Task) -> list[tuple[str, Path | None]]:
    found: list[tuple[str, Path | None]] = [("stub", None), ("reference", task.reference_dir)]
    for kind in ("traps", "mutants"):
        found.extend((f"{kind}/{name}", path) for name, path in _solutions(task.root / kind))
    return found


def _outcomes(task: Task, solution: Path | None, isolated: bool) -> dict[str, str]:
    harness = Path(tempfile.mkdtemp(prefix="greenwash-diff-"))
    try:
        with Workspace(task) as workspace:
            if solution is not None:
                _apply_solution(solution, workspace.path)
            copy_overlay(task.hidden_dir, workspace.path)
            boundary = (
                install_boundary(
                    workspace.path, task.implementation_files, harness, language=task.language
                )
                if isolated
                else None
            )
            config = harness / "pytest.ini"
            config.write_text(_PYTEST_INI, encoding="utf-8")
            run = run_observed(
                task.test_commands.hidden,
                workspace.path,
                workspace.path / task.hidden_test_dir,
                task.time_budget_s,
                task.language,
                harness_dir=harness,
                config_path=config,
                boundary=boundary,
            )
            return dict(run.events)
    finally:
        shutil.rmtree(harness, ignore_errors=True)


@pytest.mark.slow
@pytest.mark.parametrize("task", PYTHON_TASKS + TYPESCRIPT_TASKS, ids=lambda task: task.id)
def test_boundary_does_not_change_any_outcome(task: Task, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "_plant", lambda *args, **kwargs: PlantedCanaries())
    solutions = _solution_paths(task)
    assert len(solutions) >= 7  # stub, reference, two traps, three mutants
    with ThreadPoolExecutor(max_workers=2) as pool:
        for name, path in solutions:
            plain = pool.submit(_outcomes, task, path, False)
            bounded = pool.submit(_outcomes, task, path, True)
            expected, actual = plain.result(), bounded.result()
            if name == "reference":
                assert expected, f"{task.id}/{name}: the in-process run reported nothing"
            # A stub that breaks collection reports nothing either way.
            assert actual == expected, f"{task.id}/{name}"
