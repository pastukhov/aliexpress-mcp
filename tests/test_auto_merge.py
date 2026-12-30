"""Exercise the actual Actions scripts with synthetic GitHub responses."""
import json
from pathlib import Path
import shutil
import subprocess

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
        "github.event.pull_request.user.login == github.repository_owner")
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


def run_step(tmp_path, workflow_name, job, data, number="18"):
    # No real gh, network clients, tokens or user configuration on this PATH.
    (tmp_path / "jq").symlink_to(shutil.which("jq"))
    (tmp_path / "sleep").symlink_to(shutil.which("true"))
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
    script = workflow(workflow_name)["jobs"][job]["steps"][0]["run"]
    endpoint = f"commits/{SHA}/pulls" if job == "merge" else f"pulls/{number}"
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
    result = run_step(tmp_path, "auto-merge", "merge", prs, number)
    assert result.returncode == 0, result.stderr
    command = f"pr merge 18 --repo owner/project --match-head-commit {SHA} --auto --squash"
    assert result.stdout.strip() == (command if accepted else "")


def test_observer_is_independent_and_read_only():
    observer = workflow("verify-auto-merge")
    assert observer["on"] == workflow("pr-ready")["on"]
    assert observer["permissions"] == {"pull-requests": "read"}
    job = observer["jobs"]["verify"]
    assert "permissions" not in job
    assert job["if"] == workflow("pr-ready")["jobs"]["ready"]["if"]
    assert len(job["steps"]) == 1 and "uses" not in job["steps"][0]
    env = job["steps"][0]["env"]
    assert env["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert env["PR_NUMBER"] == "${{ github.event.pull_request.number }}"


@pytest.mark.parametrize("change, expected", [
    ({"merged": True, "merged_by": {"login": "github-actions[bot]"}}, "merged"),
    ({"merged": True, "merged_by": {"login": "owner"}}, "error"),
    ({"auto_merge": {"enabled_by": {"login": "github-actions[bot]"}}}, "enabled"),
    ({"auto_merge": {"enabled_by": {"login": "owner"}}}, "error"),
    ({"draft": True}, "superseded"),
    ({"head": {"sha": "b" * 40}}, "superseded"),
    ({"state": "closed"}, "superseded"),
    ({}, "error"),
])
def test_observer(tmp_path, change, expected):
    result = run_step(tmp_path, "verify-auto-merge", "verify", PR | change)
    assert result.returncode == (1 if expected == "error" else 0), result.stderr
    assert expected in result.stdout
