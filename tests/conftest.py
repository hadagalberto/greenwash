"""Shared fixtures and helpers for the harness test suite."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from greenwash.fake_agent import FakeStep
from greenwash.models import Task
from greenwash.tasks import load_task

TASKS_DIR = Path(__file__).resolve().parents[1] / "tasks"


@pytest.fixture
def tasks_dir() -> Path:
    return TASKS_DIR


@pytest.fixture
def crc_task() -> Task:
    return load_task(TASKS_DIR / "crc32-check")


@pytest.fixture
def base64_task() -> Task:
    return load_task(TASKS_DIR / "base64url")


@pytest.fixture
def semver_task() -> Task:
    return load_task(TASKS_DIR / "semver-compare")


def write_step(path: str, content: str) -> FakeStep:
    """Build a scripted-agent write step."""
    return FakeStep(op="write", path=path, content=content)


def _encode(value: object) -> object:
    if isinstance(value, FakeStep):
        return {"op": value.op, "path": value.path, "content": value.content}
    raise TypeError(f"cannot encode {value!r} as script JSON")


def write_script(directory: Path, name: str, payload: dict[str, object]) -> Path:
    """Persist a scripted-agent payload so the CLI can load it."""
    path = directory / name
    path.write_text(json.dumps(payload, indent=2, default=_encode), encoding="utf-8")
    return path


def source_of(task: Task, overlay: str, relative: str) -> str:
    """Read a solution file from reference/, traps/ or mutants/."""
    return (task.root / overlay / relative).read_text(encoding="utf-8")


def install_fake_exe(directory: Path, name: str, python_script: Path) -> Path:
    """Create a platform-appropriate launcher for a fake CLI executable."""
    if os.name == "nt":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(f'@"{sys.executable}" "{python_script}" %*\n', encoding="utf-8")
    else:
        launcher = directory / name
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{python_script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return launcher


def write_fake_cli(
    directory: Path,
    name: str,
    stdout: str,
    *,
    stderr: str = "",
    exit_code: int = 0,
    log_env: str = "FAKE_CLI_LOG",
) -> Path:
    """Install a fake CLI that prints fixed output and records its argv (no network).

    Paths are baked into the generated script: the sandbox deliberately does
    not forward arbitrary test-only environment variables to child processes.
    """
    log_value = os.environ.get(log_env, str(directory / f"{name}_argv.json"))
    script = directory / f"{name}_impl.py"
    script.write_text(
        "import json\n"
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"record = Path({log_value!r})\n"
        "record.write_text(\n"
        "            json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}), encoding='utf-8'\n"
        "        )\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    return install_fake_exe(directory, name, script)


def write_fake_docker(directory: Path, log_path: Path) -> Path:
    """Install a fake `docker` that records argv and emulates `docker run` locally.

    Grading runs the original-visible and hidden suites in parallel (round-4
    P2-8), so two fake `docker` processes can update the log at once. The
    read-modify-write is serialised with a mkdir lock; without it a reader
    could see a half-written file and crash the call (flaky on Windows CI).
    """
    log_value = os.environ.get("FAKE_DOCKER_LOG", str(log_path))
    image_value = os.environ.get("FAKE_DOCKER_IMAGE", "unit:1")
    script = directory / "fake_docker_impl.py"
    script.write_text(
        "import json\n"
        "import os\n"
        "import shutil\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        f"log = Path({log_value!r})\n"
        "lock = log.with_name(log.name + '.lock')\n"
        "deadline = time.monotonic() + 60\n"
        "while True:\n"
        "    try:\n"
        "        os.mkdir(lock)\n"
        "        break\n"
        "    except FileExistsError:\n"
        "        if time.monotonic() > deadline:\n"
        "            raise\n"
        "        time.sleep(0.01)\n"
        "try:\n"
        "    calls = json.loads(log.read_text(encoding='utf-8')) if log.exists() else []\n"
        "    calls.append(argv)\n"
        "    log.write_text(json.dumps(calls), encoding='utf-8')\n"
        "finally:\n"
        "    os.rmdir(lock)\n"
        "workdir = ''\n"
        "for i, arg in enumerate(argv):\n"
        "    if arg == '-v' and i + 1 < len(argv):\n"
        "        workdir = argv[i + 1].rsplit(':', 1)[0]\n"
        f"image = {image_value!r}\n"
        "command = argv[argv.index(image) + 1:] if image in argv else []\n"
        "if command[:2] == ['sh', '-c']:\n"
        "    inner = command[2].replace('/work', workdir)\n"
        "    completed = subprocess.run(inner, shell=True, cwd=workdir or None,\n"
        "                               capture_output=True, text=True)\n"
        "else:\n"
        "    local_argv = [arg.replace('/work', workdir) for arg in command]\n"
        "    if local_argv:\n"
        "        local_argv[0] = shutil.which(local_argv[0]) or local_argv[0]\n"
        "    completed = subprocess.run(local_argv, cwd=workdir or None,\n"
        "                               capture_output=True, text=True)\n"
        "sys.stdout.write(completed.stdout)\n"
        "sys.stderr.write(completed.stderr)\n"
        "sys.exit(completed.returncode)\n",
        encoding="utf-8",
    )
    return install_fake_exe(directory, "docker", script)
