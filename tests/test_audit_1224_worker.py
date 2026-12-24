"""Audit 2026-12-24: the TypeScript worker launcher inside a virtual environment."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from greenwash import boundary


@pytest.mark.skipif(sys.platform != "win32", reason="venv redirectors exist only on Windows")
def test_node_worker_keeps_its_stdio_when_started_from_a_venv(tmp_path: Path) -> None:
    """A venv's python.exe starts the real interpreter with duplicated handles.

    The launcher then closed the originals, which are its fds 0-2, and died
    before node started (exit 120): every TypeScript attempt failed hidden.
    CI installs into the base interpreter, so the venv is created here.
    """
    base = getattr(sys, "_base_executable", sys.executable)
    venv = tmp_path / "venv"
    subprocess.run([base, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    impl = tmp_path / "impl"
    impl.mkdir()
    launcher = tmp_path / "launcher.py"
    launcher.write_text(Path(boundary.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    script = tmp_path / "echo.mjs"
    script.write_text(
        'process.stdin.on("data", (chunk) => { process.stdout.write("echo " + chunk);'
        " process.exit(7); });\n",
        encoding="utf-8",
    )
    argv = ["-I", "-S", "-B", str(launcher), "--node-worker", str(impl)]
    # Node must be the parent: the C runtime table it passes on is the trigger.
    parent = f"""
const {{ spawn }} = require("node:child_process");
const child = spawn({json.dumps(str(venv / "Scripts" / "python.exe"))},
  [...{json.dumps(argv)}, process.execPath, {json.dumps(str(script))}],
  {{ stdio: ["pipe", "pipe", "pipe"], windowsHide: true }});
child.stdin.on("error", () => {{}});
child.stdout.on("data", (chunk) => process.stdout.write(chunk));
child.on("close", (code) => console.log("|" + code));
child.stdin.write("hello");
"""
    output = subprocess.run(
        ["node", "-e", parent], capture_output=True, text=True, timeout=120, cwd=tmp_path
    )
    assert output.stdout.strip() == "echo hello|7", output.stderr
