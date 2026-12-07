"""CI steps that run several commands stop at the first failure (G1, audit T9b-1).

GitHub runs a ``shell: pwsh`` step as a script and reports only the exit code of
the last native command, so an earlier failure is lost unless the step checks
``$LASTEXITCODE`` itself. The required "supply chain" step went green with a
stale ``uv.lock`` for exactly that reason.

The behavioural test runs the real ``run:`` text from the workflow files under
PowerShell, wrapped the way the runner wraps it, with stand-ins for ``python``,
``uv`` and ``git`` that only print their arguments and exit with a chosen code.
Nothing is installed, resolved or fetched: the only directory on ``PATH`` is the
one holding the stand-ins.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

LOCKFILE_GATE = (
    "ci.yml",
    "supply-chain",
    "Lockfile and hash-locked exports are current",
)
FAIL_FAST_STEPS = [
    pytest.param(*LOCKFILE_GATE, id="ci-lockfile-gate"),
    pytest.param(
        "release.yml",
        "native-windows",
        "Build the native app and its installer (unsigned)",
        id="release-native-build",
    ),
    pytest.param(
        "native-desktop.yml",
        "native-windows",
        "Install hash-locked dependencies and native build tools",
        id="native-desktop-install",
    ),
]

STAND_INS = ("python", "uv", "git")
MARKER = "stand-in ran: "
STAND_IN_SOURCE = f"""\
import os
import sys

call = " ".join(sys.argv[1:])
print({MARKER!r} + call, flush=True)
sys.exit(3 if call == os.environ.get("STEP_FAIL_ON") else 0)
"""


def _step_run(workflow: str, job_id: str, step_name: str) -> str:
    """Return a step's ``run:`` text after checking it is a plain pwsh script."""
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    job = data["jobs"][job_id]
    step = next(step for step in job["steps"] if step.get("name") == step_name)
    shell = (
        step.get("shell")
        or job.get("defaults", {}).get("run", {}).get("shell")
        or data.get("defaults", {}).get("run", {}).get("shell")
    )
    assert shell == "pwsh", f"{workflow}: '{step_name}' runs under {shell!r}"
    run = step["run"]
    assert "${{" not in run, "expressions are expanded by the runner, not by pwsh"
    return run


def _powershell() -> str:
    for name in ("pwsh", "powershell"):
        path = shutil.which(name)
        if path:
            return path
    pytest.skip("PowerShell is not available")


def _write_stand_ins(folder: Path) -> None:
    folder.mkdir()
    script = folder / "stand_in.py"
    script.write_text(STAND_IN_SOURCE, encoding="utf-8")
    for name in STAND_INS:
        if os.name == "nt":
            launcher = folder / f"{name}.cmd"
            launcher.write_text(
                f'@"{sys.executable}" -I -S "{script}" {name} %*\r\n',
                encoding="utf-8",
            )
        else:
            python = shlex.quote(sys.executable)
            launcher = folder / name
            launcher.write_text(
                f'#!/bin/sh\nexec {python} -I -S {shlex.quote(str(script))} {name} "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)


def _run_as_the_runner_does(
    powershell: str, run: str, work: Path, *, fail_on: str | None
) -> tuple[int, list[str], str]:
    """Run a step body the way GitHub runs ``shell: pwsh`` and list what it called.

    The runner saves the body as a script with ``$ErrorActionPreference = 'stop'``
    in front and an ``exit $LASTEXITCODE`` trailer behind, then dot-sources it.
    Returns the exit code, the stand-in calls in order, and the combined output.
    """
    script = work / "step.ps1"
    script.write_text(
        "$ErrorActionPreference = 'stop'\n"
        + run
        + "\nif ((Test-Path -LiteralPath variable:\\LASTEXITCODE)) { exit $LASTEXITCODE }\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PATH"] = str(work / "bin")
    env.pop("STEP_FAIL_ON", None)
    if fail_on is not None:
        env["STEP_FAIL_ON"] = fail_on
    quoted = "'" + str(script).replace("'", "''") + "'"
    completed = subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f". {quoted}",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(work),
        check=False,
    )
    calls = [
        line[len(MARKER) :].strip()
        for line in completed.stdout.splitlines()
        if line.startswith(MARKER)
    ]
    return completed.returncode, calls, completed.stdout + completed.stderr


@pytest.mark.parametrize(("workflow", "job_id", "step_name"), FAIL_FAST_STEPS)
def test_multi_command_step_stops_at_the_first_failing_command(
    tmp_path: Path, workflow: str, job_id: str, step_name: str
) -> None:
    run = _step_run(workflow, job_id, step_name)
    powershell = _powershell()
    _write_stand_ins(tmp_path / "bin")

    code, commands, output = _run_as_the_runner_does(
        powershell, run, tmp_path, fail_on=None
    )
    assert code == 0, output
    assert len(commands) >= 2 and len(set(commands)) == len(commands), commands

    for index, command in enumerate(commands):
        code, ran, output = _run_as_the_runner_does(
            powershell, run, tmp_path, fail_on=command
        )
        # `pwsh -Command` reports every non-zero exit of the script as 1, so
        # the stand-in's own code is not visible here: only zero or not.
        assert code != 0, f"{workflow}: '{step_name}' passed after `{command}` failed"
        assert ran == commands[: index + 1], output


def test_lockfile_gate_exports_are_locked_and_match_the_committed_files() -> None:
    lines = [line.strip() for line in _step_run(*LOCKFILE_GATE).splitlines()]
    assert "uv lock --check" in lines

    exports = [line for line in lines if line.startswith("uv export ")]
    assert exports
    written = []
    for command in exports:
        args = shlex.split(command)
        # --frozen exports the lock as it is and never compares it with
        # pyproject.toml; --locked refuses a lock that is out of date.
        assert "--locked" in args and "--frozen" not in args, command
        target = args[args.index("-o") + 1]
        written.append(target)
        # uv records the command on the second line of each export, so the
        # committed files must name the command the gate runs or the final
        # `git diff --exit-code` fails on every pull request.
        header = (ROOT / target).read_text(encoding="utf-8").splitlines()[1]
        assert header == f"#    {command}", target

    diff = next(line for line in lines if line.startswith("git diff --exit-code -- "))
    assert diff.split(" -- ", 1)[1].split() == written
