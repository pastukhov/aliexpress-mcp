"""Exercise the actual Actions scripts with synthetic GitHub responses."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
SHA = "a" * 40
REPO = {"full_name": "owner/project"}
PR = {
    "number": 18, "state": "open", "draft": False, "merged": False,
    "user": {"login": "owner"}, "auto_merge": None,
    "base": {"ref": "main", "repo": REPO},
    "head": {"sha": SHA, "repo": REPO},
}


def workflow(name):
    # BaseLoader keeps the GitHub key 'on' and version strings intact.
    return yaml.load((WORKFLOWS / f"{name}.yml").read_text(), Loader=yaml.BaseLoader)


def test_merge_events_and_permissions():
    merge = workflow("auto-merge")
    assert set(merge["on"]) == {"workflow_run"}, "pull_request_target is blocked here"
    ci, ready = workflow("ci"), workflow("pr-ready")
    assert ci["on"]["pull_request"] == {"branches": ["main"]}
    assert merge["on"]["workflow_run"] == {
        "workflows": [ci["name"], ready["name"]], "types": ["completed"]}
    assert merge["permissions"] == ready["permissions"] == {}
    assert ready["on"] == {"pull_request": {"branches": ["main"], "types": ["ready_for_review"]}}
    signal = ready["jobs"]["ready"]
    assert "permissions" not in signal
    assert " ".join(signal["if"].split()) == (
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "(github.event.pull_request.user.login == github.repository_owner || "
        "(github.event.pull_request.user.login == 'dependabot[bot]' && "
        "github.event.pull_request.user.id == 49699333))")
    job = merge["jobs"]["merge"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert " ".join(job["if"].split()) == (
        "github.event.workflow_run.event == 'pull_request' && "
        "(github.event.workflow_run.path == '.github/workflows/ci.yml' || "
        "github.event.workflow_run.path == '.github/workflows/pr-ready.yml') && "
        "github.event.workflow_run.head_repository.full_name == github.repository && "
        "github.event.workflow_run.conclusion == 'success'")
    assert len(job["steps"]) == 1
    assert job["steps"][0]["env"]["HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    assert all("uses" not in step for j in (job, signal) for step in j["steps"])


def run_merge(tmp_path, data, number):
    # No real gh, network clients, tokens or user configuration on this PATH.
    (tmp_path / "jq").symlink_to(shutil.which("jq"))
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
case "$1" in
  api) [[ "$*" == "api $ENDPOINT" ]] || exit 3
       echo "$DATA";;
  pr) echo "$*";;
  *) exit 2;;
esac
""")
    gh.chmod(0o700)
    script = workflow("auto-merge")["jobs"]["merge"]["steps"][0]["run"]
    endpoint = f"commits/{SHA}/pulls"
    return subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script], cwd=tmp_path,
        env=dict(PATH=str(tmp_path), DATA=json.dumps(data), HEAD_SHA=SHA,
                 GITHUB_REPOSITORY=REPO["full_name"], GITHUB_REPOSITORY_OWNER="owner",
                 PR_NUMBER=number, ENDPOINT=f"repos/owner/project/{endpoint}"),
        capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize("prs, number, accepted", [
    ([PR], "18", True), ([PR], "", True),
    ([PR | {"draft": True}], "18", False),
    ([PR | {"state": "closed"}], "18", False),
    ([PR | {"user": {"login": "other"}}], "18", False),
    ([PR | {"head": PR["head"] | {"sha": "b" * 40}}], "18", False),
    ([PR | {"head": PR["head"] | {"repo": {"full_name": "other/project"}}}], "18", False),
    ([PR | {"base": PR["base"] | {"ref": "other"}}], "18", False),
    ([PR], "19", False), ([], "", False),
    ([PR | {"auto_merge": {"enabled_by": "owner"}}], "18", False),
    ([PR, PR | {"number": 19}], "", False),
    ([PR | {"user": {"login": "dependabot[bot]", "id": 49699333}}], "", True),
    ([PR | {"user": {"login": "dependabot[bot]", "id": 1}}], "", False),
])
def test_merge_decision(tmp_path, prs, number, accepted):
    result = run_merge(tmp_path, prs, number)
    assert result.returncode == 0, result.stderr
    command = f"pr merge 18 --repo owner/project --match-head-commit {SHA} --auto --squash"
    assert result.stdout.strip() == (command if accepted else "")


def test_observer_is_independent_and_read_only():
    observer = workflow("verify-auto-merge")
    assert observer["on"] == {"pull_request": {
        "branches": ["main"], "types": ["opened", "reopened", "ready_for_review", "synchronize"]}}
    assert observer["permissions"] == {"actions": "read", "pull-requests": "read"}
    assert observer["concurrency"] == {
        "group": "verify-auto-merge-${{ github.event.pull_request.number }}",
        "cancel-in-progress": "true",
    }
    job = observer["jobs"]["verify"]
    assert "permissions" not in job
    assert job["if"] == "!github.event.pull_request.draft && " + workflow("pr-ready")["jobs"]["ready"]["if"]
    assert job["steps"][0]["shell"] == "python"
    assert len(job["steps"]) == 1 and "uses" not in job["steps"][0]
    env = job["steps"][0]["env"]
    assert env["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert env["PR_NUMBER"] == "${{ github.event.pull_request.number }}"
    assert env["REOPENED_AT"] == (
        "${{ github.event.action == 'reopened' && github.event.pull_request.updated_at || '' }}")


PENDING = {"id": 42, "status": "in_progress", "head_sha": SHA,
           "head_repository": REPO, "head_branch": "feature", "pull_requests": []}
GREEN = PENDING | {"status": "completed", "conclusion": "success"}
RED = GREEN | {"conclusion": "failure"}
ENABLED = PR | {"head": PR["head"] | {"ref": "feature"}, "mergeable_state": "blocked",
                "auto_merge": {"enabled_by": {"login": "github-actions[bot]"}}}
MERGED = ENABLED | {"state": "closed", "merged": True, "merged_at": "2026-01-01T10:00:02Z",
                    "merged_by": {"login": "github-actions[bot]"}}


def observe(tmp_path, samples, versions="3.10 3.12 3.13", reopened_at=""):
    # Run the workflow's Python in a child with no credentials. Each sleep
    # advances one synthetic API snapshot. The final snapshot repeats.
    script = workflow("verify-auto-merge")["jobs"]["verify"]["steps"][0]["run"]
    harness = """
import json, os, subprocess, time
samples = json.loads(os.environ["SAMPLES"])
def api(command, **kwargs):
    runs, pr = samples[0]
    assert command[:2] == ["gh", "api"]
    base = "repos/owner/project/"
    responses = {
        base + "pulls/18": pr,
        base + "actions/workflows/ci.yml/runs?event=pull_request&head_sha=" + os.environ["HEAD_SHA"]:
            {"workflow_runs": runs},
        base + "actions/runs/42/jobs": {"jobs": [
            {"name": "Python " + v, "conclusion": "success", "completed_at": "2026-01-01T10:00:01Z"}
            for v in os.environ["VERSIONS"].split()]},
    }
    return json.dumps(responses[command[2]])
subprocess.check_output = api
time.sleep = lambda _: samples.pop(0) if len(samples) > 1 else None
"""
    return subprocess.run([sys.executable, "-I", "-c", harness + script], cwd=tmp_path,
                          env=dict(PATH="", VERSIONS=versions, REOPENED_AT=reopened_at,
                                   SAMPLES=json.dumps(samples), HEAD_SHA=SHA,
                                   GITHUB_REPOSITORY="owner/project", PR_NUMBER="18"),
                          capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize("samples, expected", [
    ([([], ENABLED), ([PENDING], ENABLED), ([GREEN], ENABLED), ([GREEN], MERGED)], "merged"),
    ([([PENDING], ENABLED), ([RED], ENABLED)], "blocked"),
    ([([RED], ENABLED), ([RED], MERGED)], "error"),
    ([([RED], ENABLED | {"mergeable_state": "clean"})], "error"),
    ([([GREEN], ENABLED)], "error"),
    ([([PENDING], ENABLED)], "error"),
    ([([], ENABLED)], "error"),
    ([([GREEN], MERGED | {"merged_by": {"login": "owner"}})], "error"),
    ([([GREEN], MERGED | {"merged_at": "2026-01-01T09:59:59Z"})], "error"),
    ([([GREEN | {"conclusion": "cancelled"}], ENABLED)], "error"),
    ([([GREEN | {"head_sha": "wrong"}], MERGED)], "error"),
    ([([GREEN | {"head_branch": "other"}], MERGED)], "error"),
    ([([GREEN | {"pull_requests": [{"number": 99}]}], MERGED)], "error"),
    ([([RED, PENDING | {"id": 43}], ENABLED)], "error"),
    ([([RED], ENABLED | {"draft": True})], "superseded"),
    ([([PENDING], ENABLED | {"head": {"sha": "new"}})], "superseded"),
    ([([PENDING], ENABLED | {"state": "closed"})], "superseded"),
])
def test_observer(tmp_path, samples, expected):
    result = observe(tmp_path, samples)
    assert result.returncode == (1 if expected == "error" else 0), result.stderr
    assert expected in result.stdout, result.stderr


def test_missing_required_job(tmp_path):
    result = observe(tmp_path, [([GREEN], MERGED)], versions="3.10 3.13")
    assert result.returncode == 1
    assert "Missing" in result.stdout


@pytest.mark.parametrize("conclusion, expected", [("failure", "blocked"), ("success", "merged")])
def test_dependabot_observer(tmp_path, conclusion, expected):
    branch = "dependabot/uv/anyio-4.17.0"
    bot = {"login": "dependabot[bot]", "id": 49699333}
    pr = ENABLED | {"user": bot, "head": ENABLED["head"] | {"ref": branch}, "auto_merge": None}
    run = PENDING | {"head_branch": branch, "pull_requests": [{"number": pr["number"]}]}
    done = run | {"status": "completed", "conclusion": conclusion}
    final = pr
    if conclusion == "success":
        final = MERGED | {"head": pr["head"], "user": bot, "auto_merge": None}
    result = observe(tmp_path, [([run], pr), ([done], final)])
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout


def test_reopened_pr_waits_for_new_ci_on_same_sha(tmp_path):
    previous = GREEN | {"id": 41}
    # The first poll may precede the new run. Keep both in the API response
    # longer than the old run's three-minute merge window, oldest first.
    samples = [([previous], ENABLED)]
    samples += [([previous, PENDING], ENABLED)] * 20
    samples += [([previous, GREEN], ENABLED), ([previous, GREEN], MERGED)]
    result = observe(tmp_path, samples)
    assert result.returncode == 0, result.stderr
    assert "CI 42 passed, Actions merged PR #18" in result.stdout


def test_reopened_pr_confirms_new_failure_before_reporting_block(tmp_path):
    previous = RED | {"id": 41}
    # The old failure must not satisfy the 30-second observation window
    # while the reopened PR's checks are still running.
    samples = [([previous], ENABLED)] + [([previous, PENDING], ENABLED)] * 5
    samples.append(([previous, RED], ENABLED))
    result = observe(tmp_path, samples)
    assert result.returncode == 0, result.stderr
    assert "CI 42: failure" in result.stdout
    assert "PR #18 remains open and blocked" in result.stdout


def test_reopen_ignores_cancelled_run_before_new_ci_is_visible(tmp_path):
    reopened = "2026-01-01T09:59:30Z"
    old = PENDING | {"id": 41, "created_at": "2026-01-01T09:59:00Z"}
    cancelled = old | {"status": "completed", "conclusion": "cancelled"}
    new = PENDING | {"created_at": reopened}
    passed = new | {"status": "completed", "conclusion": "success"}
    samples = [([old], ENABLED), ([cancelled], ENABLED),
               ([new, cancelled], ENABLED), ([cancelled, passed], MERGED)]
    result = observe(tmp_path, samples, reopened_at=reopened)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CI 41:" not in result.stdout
    assert "CI 42 passed" in result.stdout
