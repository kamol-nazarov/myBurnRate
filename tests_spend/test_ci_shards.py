"""The Windows test job is split across runners without losing a test or the required check.

``.github/workflows/ci.yml`` runs the Windows suite as several ``pytest-windows-shard`` jobs, and
one ``pytest (windows-latest)`` job reports their combined result. Branch protection requires that
name, so a broken change could merge if any of these stopped holding:

- every test file is in exactly one shard, whatever the weights file says;
- the reporting job runs, and fails, when a shard fails, is cancelled or is skipped;
- every required check name is still produced by exactly one job.

It also pins the triggers: CI runs only for a pull request that is ready to merge (or by hand),
never on a draft and never on a push to prod.
"""

from __future__ import annotations

import configparser
import importlib.util
import re
from pathlib import Path

import pytest
import yaml

from tests_spend.test_ci_fail_fast import _powershell, _run_as_the_runner_does

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
# Every CI job's condition: run unless the pull request is a draft. On a manual run there is no
# pull request, so the expression is true and everything runs.
NOT_A_DRAFT = "github.event.pull_request.draft != true"

# The status checks the prod and release branch ruleset requires before a merge.
REQUIRED_CHECKS = {
    "pytest (windows-latest)",
    "pytest (ubuntu-latest)",
    "pytest (macos-latest)",
    "Python correctness and product lint",
    "supply chain (lock, npm)",
    "frontend",
    "package-smoke",
    "pip-audit",
    "secret-scan",
    "native-windows",
}
SELECTION = '-m "not real_db and not browser"'


def _load_shard_script():
    spec = importlib.util.spec_from_file_location(
        "shard_tests", ROOT / ".github" / "scripts" / "shard_tests.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


shard_tests = _load_shard_script()


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def _check_names(workflow: dict) -> list[str]:
    """The check name each job reports, with a matrix job expanded to one name per entry."""
    names = []
    for job_id, job in workflow["jobs"].items():
        name = job.get("name", job_id)
        matrix = job.get("strategy", {}).get("matrix", {})
        variables = re.findall(r"\$\{\{\s*matrix\.(\w+)\s*\}\}", name)
        if not variables:
            names.append(name)
            continue
        assert len(variables) == 1, name
        for value in matrix[variables[0]]:
            names.append(re.sub(r"\$\{\{[^}]*\}\}", str(value), name))
    return names


# --- Splitting the files ---------------------------------------------------------------------


@pytest.mark.parametrize("total", [1, 2, 3, 4, 5, 8])
def test_every_test_file_is_in_exactly_one_shard(total: int) -> None:
    files = shard_tests.test_files()
    shards = shard_tests.partition(files, shard_tests.load_weights(), total)

    assert len(shards) == total
    assert all(shards), "a shard with no files would make pytest run the whole suite"
    assert sorted(name for shard in shards for name in shard) == files


def test_shards_list_the_files_pytest_collects() -> None:
    files = shard_tests.test_files()
    assert "tests_spend/test_ci_shards.py" in files
    assert not set(files) & set(shard_tests.IGNORED)
    assert all((ROOT / name).is_file() for name in files + list(shard_tests.IGNORED))

    # The script finds files by pytest's default name patterns under the one test folder.
    config = configparser.ConfigParser()
    config.read(ROOT / "pytest.ini", encoding="utf-8")
    assert config["pytest"]["testpaths"].split() == ["tests_spend"]
    assert "python_files" not in config["pytest"]


def test_weights_change_the_balance_and_never_the_coverage() -> None:
    files = [f"tests_spend/test_{letter}.py" for letter in "abcdefgh"]
    stale = {"tests_spend/test_deleted.py": 99.0}
    partial = {files[0]: 50.0}

    for weights in ({}, stale, partial):
        shards = shard_tests.partition(files, weights, 3)
        assert sorted(name for shard in shards for name in shard) == files


def test_split_is_balanced_and_does_not_depend_on_input_order() -> None:
    seconds = [40, 30, 20, 10, 9, 8, 7, 6, 5, 5]
    weights = {
        f"tests_spend/test_{index:02}.py": float(value)
        for index, value in enumerate(seconds)
    }
    files = sorted(weights)

    shards = shard_tests.partition(files, weights, 2)

    assert [sum(weights[name] for name in shard) for shard in shards] == [70.0, 70.0]
    assert shards == shard_tests.partition(files[::-1], weights, 2)


def test_weights_are_summed_per_file_from_junit_reports(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(
        """<testsuites><testsuite>
        <testcase classname="tests_spend.test_a" name="test_one" time="1.5"/>
        <testcase classname="tests_spend.test_a.TestGroup" name="test_two" time="0.5"/>
        <testcase classname="tests_spend.test_b" name="test_three" time="0.25"/>
        <testcase classname="another.package.test_c" name="test_four" time="9"/>
        </testsuite></testsuites>""",
        encoding="utf-8",
    )
    files = ["tests_spend/test_a.py", "tests_spend/test_b.py"]

    assert shard_tests.weights_from_reports([report], files) == {
        "tests_spend/test_a.py": 2.0,
        "tests_spend/test_b.py": 0.25,
    }


@pytest.mark.parametrize("arguments", [[], ["1"], ["0", "4"], ["5", "4"], ["one", "4"]])
def test_a_bad_shard_number_is_an_error_and_prints_no_files(arguments, capsys) -> None:
    assert shard_tests.main(arguments) == 2
    assert capsys.readouterr().out == ""


def test_a_shard_number_prints_that_shard(capsys) -> None:
    expected = shard_tests.partition(
        shard_tests.test_files(), shard_tests.load_weights(), 4
    )[1]

    assert shard_tests.main(["2", "4"]) == 0
    assert capsys.readouterr().out.split() == expected


# --- The workflow ----------------------------------------------------------------------------


def test_every_required_check_is_reported_by_exactly_one_job() -> None:
    names = _check_names(_workflow("ci.yml")) + _check_names(
        _workflow("native-desktop.yml")
    )

    assert REQUIRED_CHECKS <= set(names)
    assert len(names) == len(set(names)), "two jobs with one name report one check"


def test_windows_shards_run_what_the_other_systems_run() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    shard_job = jobs["pytest-windows-shard"]
    numbers = shard_job["strategy"]["matrix"]["shard"]
    run = _step(
        shard_job, "Run pytest shard (synthetic fixtures; skip live DB and Chrome)"
    )["run"]
    plain = _step(
        jobs["pytest"], "Run pytest (synthetic fixtures; skip live DB and Chrome)"
    )["run"]

    assert shard_job["runs-on"] == "windows-latest"
    assert shard_job["strategy"]["fail-fast"] is False
    assert len(numbers) >= 2 and numbers == list(range(1, len(numbers) + 1))
    # The script gets the total from the matrix itself, so the two cannot disagree.
    assert "shard_tests.py ${{ matrix.shard }} ${{ strategy.job-total }}" in run
    assert "windows-latest" not in jobs["pytest"]["strategy"]["matrix"]["os"]
    assert SELECTION in run and SELECTION in plain
    assert tuple(re.findall(r"--ignore=(\S+)", plain)) == shard_tests.IGNORED


def test_required_windows_check_always_runs_and_reads_the_shard_result() -> None:
    job = _workflow("ci.yml")["jobs"]["pytest-windows"]
    step = _step(job, "Every Windows shard passed")

    assert job["name"] == "pytest (windows-latest)"
    assert job["needs"] == "pytest-windows-shard"
    # Without always() the job is skipped when a shard fails, and a skipped required check passes.
    # On a draft it skips with every other job: a draft cannot be merged.
    assert job["if"] == f"always() && {NOT_A_DRAFT}"
    assert step["env"] == {"SHARDS": "${{ needs.pytest-windows-shard.result }}"}
    assert "${{" not in step["run"]


@pytest.mark.parametrize(
    ("shard_result", "passes"),
    [("success", True), ("failure", False), ("cancelled", False), ("skipped", False)],
)
def test_required_windows_check_passes_only_when_every_shard_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shard_result: str, passes: bool
) -> None:
    job = _workflow("ci.yml")["jobs"]["pytest-windows"]
    run = _step(job, "Every Windows shard passed")["run"]
    monkeypatch.setenv("SHARDS", shard_result)

    code, _, output = _run_as_the_runner_does(
        _powershell(), run, tmp_path, fail_on=None
    )

    assert (code == 0) is passes, output


@pytest.mark.parametrize("workflow", ["ci.yml", "native-desktop.yml"])
def test_ci_starts_only_for_a_pull_request_or_by_hand(workflow: str) -> None:
    triggers = _workflow(workflow)["on"]

    # No push trigger at all: a push to a branch with a pull request would run everything twice,
    # and prod only ever receives commits that already passed as an up-to-date pull request.
    assert set(triggers) == {"pull_request", "workflow_dispatch"}
    # ready_for_review is what runs CI when a draft is marked ready to merge.
    assert triggers["pull_request"] == {
        "types": ["opened", "synchronize", "reopened", "ready_for_review"]
    }


def test_the_hub_rollout_rehearsal_runs_for_a_ready_pull_request_that_touches_the_rollout() -> None:
    from fnmatch import fnmatch

    triggers = _workflow("hub-rollout.yml")["on"]

    assert set(triggers) == {"pull_request", "workflow_dispatch"}
    assert triggers["pull_request"]["types"] == ["opened", "synchronize", "reopened", "ready_for_review"]
    for changed in ("deploy/hub/rollout.sh", "deploy/hub/compose.loopback.yaml",
                    "scripts/release_deploy.py", "tests_spend/test_hub_rollout_docker.py"):
        assert any(fnmatch(changed, pattern) for pattern in triggers["pull_request"]["paths"]), changed


@pytest.mark.parametrize("workflow", ["ci.yml", "native-desktop.yml", "hub-rollout.yml"])
def test_every_job_skips_on_a_draft(workflow: str) -> None:
    # A job without the guard would run on every push to a draft. A draft cannot be merged, so a
    # skipped required check there lets nothing through; marking it ready runs every job.
    for name, job in _workflow(workflow)["jobs"].items():
        guard = job.get("if")
        assert guard in (NOT_A_DRAFT, f"always() && {NOT_A_DRAFT}"), name
