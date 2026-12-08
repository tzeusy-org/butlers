"""The one required check, ``alls-green``, fans in every CI workload (bu-29wkwj.3).

Branch protection requires only ``alls-green``. That is safe only while it directly needs
the complete workload set, cannot be skipped itself, and fails on any non-success result.
These tests read ``ci.yml`` structurally and execute the fan-in step's own shell.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = REPO_ROOT / ".github/workflows/ci.yml"
FAN_IN = "alls-green"
REQUIRED_WORKLOADS = frozenset(
    {
        "go-bridge",
        "guards",
        "smoke",
        "check-totals",
        "check-unit",
        "check-integration",
        "frontend-vitest",
        "frontend-assurance",
        "frontend-e2e",
    }
)
SELF_HEALING_LABEL_GATE = (
    "${{ github.event_name == 'pull_request' "
    "&& contains(github.event.pull_request.labels.*.name, 'self-healing') }}"
)
LABEL_CONDITIONED_WORKLOADS = frozenset({"qa-red-green"})
ALL_WORKLOADS = REQUIRED_WORKLOADS | LABEL_CONDITIONED_WORKLOADS
NON_SUCCESS_RESULTS = ("failure", "cancelled", "skipped", "", "unknown")


def _workflow() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


def _fan_in_step(workflow: dict) -> dict:
    (step,) = workflow["jobs"][FAN_IN]["steps"]
    return step


def fan_in_is_complete(workflow: dict) -> bool:
    """True when alls-green directly needs exactly the required, defined workloads."""
    jobs = workflow["jobs"]
    needs = jobs[FAN_IN].get("needs", [])
    needs = [needs] if isinstance(needs, str) else list(needs)
    expected = _fan_in_step(workflow)["env"]["EXPECTED_JOBS"]
    return (
        len(needs) == len(set(needs))
        and set(needs) == ALL_WORKLOADS
        and all(name in jobs for name in needs)
        and set(jobs) - {FAN_IN} == ALL_WORKLOADS
        and str(expected) == str(len(needs))
    )


def _run_fan_in(
    needs_json: str,
    *,
    run: str | None = None,
    self_healing_pr: str = "false",
) -> subprocess.CompletedProcess[str]:
    step = _fan_in_step(_workflow())
    assert shutil.which("jq"), "the alls-green step needs jq, as on GitHub-hosted runners"
    env = {
        **os.environ,
        "NEEDS_JSON": needs_json,
        "EXPECTED_JOBS": step["env"]["EXPECTED_JOBS"],
        "SELF_HEALING_PR": self_healing_pr,
    }
    return subprocess.run(
        ["bash", "-e", "-c", run if run is not None else step["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _all_success() -> dict[str, dict]:
    return {name: {"result": "success", "outputs": {}} for name in sorted(ALL_WORKLOADS)}


def test_alls_green_needs_the_complete_required_workload_set() -> None:
    workflow = _workflow()
    gate = workflow["jobs"][FAN_IN]
    step_env = _fan_in_step(workflow)["env"]

    assert fan_in_is_complete(workflow)
    assert gate["if"] == "always()"
    assert step_env["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    assert int(step_env["EXPECTED_JOBS"]) == len(ALL_WORKLOADS)
    assert step_env["SELF_HEALING_PR"] == SELF_HEALING_LABEL_GATE


@pytest.mark.parametrize("dropped", sorted(ALL_WORKLOADS))
def test_dropping_any_workload_from_the_fan_in_is_detected(dropped: str) -> None:
    workflow = copy.deepcopy(_workflow())
    workflow["jobs"][FAN_IN]["needs"].remove(dropped)

    assert not fan_in_is_complete(workflow)
    # Lowering the count to match does not hide the hole either.
    _fan_in_step(workflow)["env"]["EXPECTED_JOBS"] = str(len(ALL_WORKLOADS) - 1)
    assert not fan_in_is_complete(workflow)


def test_an_unrequired_new_job_is_detected() -> None:
    workflow = copy.deepcopy(_workflow())
    workflow["jobs"]["new-workload"] = {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}

    assert not fan_in_is_complete(workflow)


def test_no_workload_can_be_skipped_or_soft_failed_by_configuration() -> None:
    jobs = _workflow()["jobs"]

    for name, job in jobs.items():
        # Any job-level condition (`if: false`, a route output) can skip an unconditional workload.
        if name in REQUIRED_WORKLOADS:
            assert "if" not in job, f"{name} has a job-level condition"
        elif name in LABEL_CONDITIONED_WORKLOADS:
            assert job.get("if") == SELF_HEALING_LABEL_GATE, (
                f"{name} must be gated solely by the self-healing PR label condition"
            )
        assert "continue-on-error" not in job, f"{name} can soft-fail"
        assert "needs.route" not in json.dumps(job), f"{name} still reads the retired route job"


def test_qa_red_green_job_is_label_gated_and_required_when_labelled() -> None:
    workflow = _workflow()
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["pull_request"]["types"] == ["opened", "synchronize", "reopened", "labeled"]

    jobs = workflow["jobs"]
    assert "qa-red-green" in jobs
    qa_job = jobs["qa-red-green"]
    assert qa_job["if"] == SELF_HEALING_LABEL_GATE
    assert "qa-red-green" in jobs[FAN_IN]["needs"]

    # Unlabelled PRs (and merge_group / push) allow qa-red-green=skipped and still pass.
    unlabelled = _all_success()
    unlabelled["qa-red-green"]["result"] = "skipped"
    assert _run_fan_in(json.dumps(unlabelled), self_healing_pr="false").returncode == 0

    # Self-healing labelled PRs treat qa-red-green=skipped as FAILURE and require success.
    assert _run_fan_in(json.dumps(unlabelled), self_healing_pr="true").returncode != 0
    assert _run_fan_in(json.dumps(_all_success()), self_healing_pr="true").returncode == 0

    # Fail closed if SELF_HEALING_PR is empty/malformed.
    assert _run_fan_in(json.dumps(unlabelled), self_healing_pr="").returncode != 0
    assert _run_fan_in(json.dumps(unlabelled), self_healing_pr="unknown").returncode != 0

    # Non-skip failure on qa-red-green always fails even on unlabelled events.
    for verdict in ("failure", "cancelled", "", "unknown"):
        bad = _all_success()
        bad["qa-red-green"]["result"] = verdict
        assert _run_fan_in(json.dumps(bad), self_healing_pr="false").returncode != 0, verdict
        assert _run_fan_in(json.dumps(bad), self_healing_pr="true").returncode != 0, verdict


def test_ci_workflow_carries_no_inline_python_programs() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")

    assert not re.search(r"<<-?\s*['\"]?(PY|PYEOF)\b", text)
    assert not re.search(r"\bpython3?\s+-(\s|$)", text, re.MULTILINE)
    assert "PYEOF" not in text


def test_fan_in_passes_only_when_every_workload_succeeded() -> None:
    result = _run_fan_in(json.dumps(_all_success()))

    assert result.returncode == 0, result.stderr
    for name in REQUIRED_WORKLOADS:
        assert f"{name}=success" in result.stdout


@pytest.mark.parametrize("verdict", NON_SUCCESS_RESULTS)
def test_fan_in_fails_on_any_non_success_result(verdict: str) -> None:
    for name in sorted(REQUIRED_WORKLOADS):
        needs = _all_success()
        needs[name]["result"] = verdict

        assert _run_fan_in(json.dumps(needs)).returncode != 0, (name, verdict)


def test_fan_in_fails_on_a_missing_or_extra_job() -> None:
    for name in sorted(ALL_WORKLOADS):
        needs = _all_success()
        del needs[name]
        assert _run_fan_in(json.dumps(needs)).returncode != 0, name
        needs = _all_success()
        del needs[name]["result"]
        assert _run_fan_in(json.dumps(needs)).returncode != 0, f"{name} without result"
    extra = {**_all_success(), "unexpected": {"result": "success", "outputs": {}}}
    assert _run_fan_in(json.dumps(extra)).returncode != 0


@pytest.mark.parametrize("raw", ["{}", "", "null", "[]", '"not-an-object"', "{", "not json"])
def test_fan_in_fails_on_empty_or_malformed_needs(raw: str) -> None:
    assert _run_fan_in(raw).returncode != 0


def test_fan_in_count_check_is_load_bearing() -> None:
    """Fault control: without the length check, a missing job would pass."""
    run = _fan_in_step(_workflow())["run"]
    mutated = run.replace("length == $n and ", "")
    assert mutated != run
    needs = _all_success()
    del needs["frontend-e2e"]

    assert _run_fan_in(json.dumps(needs)).returncode != 0
    assert _run_fan_in(json.dumps(needs), run=mutated).returncode == 0


def test_the_ruleset_script_requires_alls_green_alone() -> None:
    """The ruleset source of truth names the fan-in as its only required context."""
    script = (REPO_ROOT / "scripts/setup_main_ruleset.sh").read_text(encoding="utf-8")
    contexts = re.findall(r'"context":\s*"([^"]+)"', script)

    assert contexts == [FAN_IN]


def test_unit_groups_require_native_session_host_proof() -> None:
    job = _workflow()["jobs"]["check-unit"]
    assert job["env"]["BUTLERS_REQUIRE_SESSION_HOST_NATIVE"] == "1"
    steps = job["steps"]
    setup = next(
        step
        for step in steps
        if step.get("name") == "Install session-host native proof prerequisites"
    )
    assert "if" not in setup and not setup.get("continue-on-error", False)
    command = setup["run"]
    assert (
        "sudo apt-get install -y --no-install-recommends bubblewrap build-essential openssl"
        in command
    )
    assert "/usr/bin/bwrap --version" in command
    assert steps.index(setup) < next(
        index
        for index, step in enumerate(steps)
        if step.get("name", "").startswith("Unit tests (group")
    )
    test_step = next(step for step in steps if step.get("name", "").startswith("Unit tests (group"))
    assert "BUTLERS_REQUIRE_SESSION_HOST_NATIVE" not in test_step.get("env", {})
    assert "continue-on-error" not in test_step and "if" not in test_step


def test_browser_lane_stays_on_an_os_playwright_supports() -> None:
    """bu-kiuh8v.31: Playwright refuses chromium on ubuntu26.04-x64 (ubuntu-latest's new image)."""
    assert _workflow()["jobs"]["frontend-e2e"]["runs-on"] == "ubuntu-24.04"


def test_unit_native_policy_experiment_is_scoped_and_always_cleaned() -> None:
    job = _workflow()["jobs"]["check-unit"]
    assert job["runs-on"] == "ubuntu-24.04"
    steps = job["steps"]
    prepare = next(
        step for step in steps if step.get("name") == "Prove scoped session-host user namespaces"
    )
    cleanup = next(
        step
        for step in steps
        if step.get("name") == "Remove scoped session-host user namespace profile"
    )
    tests = next(step for step in steps if step.get("name", "").startswith("Unit tests (group"))
    assert prepare["run"] == "uv run --no-sync python scripts/session_host_ci.py prepare"
    assert "if" not in prepare and "continue-on-error" not in prepare
    assert cleanup["if"] == "always()" and "continue-on-error" not in cleanup
    assert cleanup["run"] == "uv run --no-sync python scripts/session_host_ci.py cleanup"
    assert steps.index(prepare) < steps.index(tests) < steps.index(cleanup)
