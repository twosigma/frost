#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Workflow contract tests guarding the tar-artifact CI image delivery path."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[1]


def _assert_no_package_permissions(workflow: dict[str, Any], label: str) -> None:
    assert workflow.get("permissions") == {"contents": "read"}, label
    for name, job in workflow.get("jobs", {}).items():
        perms = job.get("permissions")
        if perms is not None:
            assert "packages" not in perms, f"{label}:{name} has packages permission"


def _assert_tar_producer(job: dict[str, Any], artifact_name: str, label: str) -> None:
    steps = job.get("steps", [])
    assert any(
        s.get("uses", "").startswith("docker/build-push-action@")
        and s.get("with", {}).get("outputs") == "type=docker,dest=/tmp/frost-dev.tar"
        for s in steps
    ), label
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact@")
        and s.get("with", {}).get("name") == artifact_name
        and s.get("with", {}).get("path") == "/tmp/frost-dev.tar"
        for s in steps
    ), label


def _assert_tar_consumer(job: dict[str, Any], artifact_name: str, label: str) -> None:
    steps = job.get("steps", [])
    assert any(
        s.get("uses", "").startswith("actions/download-artifact@")
        and s.get("with") == {"name": artifact_name, "path": "/tmp"}
        for s in steps
    ), label
    assert any(
        "docker load --input /tmp/frost-dev.tar" in str(s.get("run", ""))
        and "rm -f /tmp/frost-dev.tar" in str(s.get("run", ""))
        for s in steps
    ), label


def test_workflows_deliver_docker_image_via_tar_artifact_only() -> None:
    """All CI pipelines deliver frost-dev.tar through artifacts without package permissions."""
    workflows = {
        rel: (ROOT / rel).read_text()
        for rel in (
            ".github/workflows/ci.yml",
            ".github/workflows/asic.yml",
            ".github/workflows/yosys-equivalence.yml",
            ".github/workflows/yosys-equivalence-weekly.yml",
            ".github/workflows/yosys-equivalence-run.yml",
            ".github/workflows/yosys-equivalence-prove.yml",
        )
    }
    for rel, raw in workflows.items():
        lowered = raw.lower()
        assert "ghcr" not in lowered, rel
        assert "frost-image-publish" not in lowered, rel
        assert "frost-image-fetch" not in lowered, rel

    assert not (ROOT / ".github/actions/frost-image-publish").exists()
    assert not (ROOT / ".github/actions/frost-image-fetch").exists()

    # ci.yml
    ci = yaml.safe_load(workflows[".github/workflows/ci.yml"])
    _assert_no_package_permissions(ci, "ci.yml")
    _assert_tar_producer(ci["jobs"]["build-docker"], "frost-docker-image", "ci.yml")
    assert (
        ci["jobs"]["build-docker"]["outputs"]["tools_id"]
        == "${{ steps.identity.outputs.tools_id }}"
    )
    for name, job in ci["jobs"].items():
        if name in ("gate", "build-docker"):
            continue
        _assert_tar_consumer(job, "frost-docker-image", f"ci.yml:{name}")
    for name in ("test-synthesis", "test-pa-synthesis-width", "test-formal"):
        runs = "\n".join(str(s.get("run", "")) for s in ci["jobs"][name]["steps"])
        assert "tests/ci_reuse.py image-id --image frost-dev:latest" in runs, name

    # asic.yml (preserving workflow_run PR and cancellation guards)
    asic = yaml.safe_load(workflows[".github/workflows/asic.yml"])
    _assert_no_package_permissions(asic, "asic.yml")
    assert "workflow_run.event != 'pull_request'" in asic["jobs"]["gate"]["if"]
    assert "workflow_run.conclusion != 'cancelled'" in asic["jobs"]["gate"]["if"]
    _assert_tar_producer(asic["jobs"]["build-docker"], "frost-docker-image", "asic.yml")
    _assert_tar_consumer(
        asic["jobs"]["asic-flow-synth"], "frost-docker-image", "asic.yml"
    )

    # Ordinary and weekly callers share the reusable image/preparation pipeline.
    equiv = yaml.safe_load(workflows[".github/workflows/yosys-equivalence.yml"])
    weekly = yaml.safe_load(workflows[".github/workflows/yosys-equivalence-weekly.yml"])
    execution = yaml.safe_load(workflows[".github/workflows/yosys-equivalence-run.yml"])
    prove_wf = yaml.safe_load(
        workflows[".github/workflows/yosys-equivalence-prove.yml"]
    )
    _assert_no_package_permissions(equiv, "yosys-equivalence.yml")
    _assert_no_package_permissions(weekly, "yosys-equivalence-weekly.yml")
    _assert_no_package_permissions(execution, "yosys-equivalence-run.yml")
    _assert_no_package_permissions(prove_wf, "yosys-equivalence-prove.yml")
    assert "workflow_run.event != 'pull_request'" in equiv["jobs"]["run"]["if"]
    assert "workflow_run.conclusion != 'cancelled'" in equiv["jobs"]["run"]["if"]
    _assert_tar_producer(
        execution["jobs"]["image"], "frontend-frost-image", "yosys-equivalence-run.yml"
    )
    _assert_tar_consumer(
        execution["jobs"]["prepare"],
        "frontend-frost-image",
        "yosys-equivalence-run.yml",
    )
    _assert_tar_consumer(
        prove_wf["jobs"]["prove"],
        "frontend-frost-image",
        "yosys-equivalence-prove.yml",
    )


def test_frontend_image_survives_the_workflow_and_is_deleted_after_consumers() -> None:
    """Keep the image through all queue waits, then remove only this run's image."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-run.yml").read_text()
    )
    jobs = workflow["jobs"]
    upload = next(
        step
        for step in jobs["image"]["steps"]
        if step.get("with", {}).get("name") == "frontend-frost-image"
    )
    # GitHub cancels a workflow at 35 days, including time spent waiting.
    assert upload["with"]["retention-days"] == 35
    assert jobs["image"]["steps"][0]["name"] == "Check image retention limit"
    cleanup = jobs["cleanup"]
    assert cleanup["needs"] == ["image", "prepare", "compare"]
    assert "cleanup" in jobs["record"]["needs"]
    assert "needs.cleanup.result == 'success'" in jobs["record"]["if"]
    assert cleanup["if"] == "${{ always() && needs.image.result != 'skipped' }}"
    assert cleanup["permissions"] == {}
    assert cleanup["timeout-minutes"] == 5
    assert len(cleanup["steps"]) == 1
    delete = cleanup["steps"][0]
    assert delete["if"] == "always()"
    # This pinned action lists/deletes through the run-scoped artifact client.
    # No checkout, token input, glob, repository or run selector is passed.
    assert delete["uses"] == (
        "geekyeggo/delete-artifact@176a747ab7e287e3ff4787bf8a148716375ca118"
    )
    assert delete["with"] == {
        "name": upload["with"]["name"],
        "useGlob": False,
        "failOnError": True,
    }
    assert "token" not in delete["with"]
    assert "env" not in workflow and "env" not in cleanup and "env" not in delete
    assert "continue-on-error" not in cleanup and "continue-on-error" not in delete


@pytest.mark.parametrize(
    ("limit", "allowed"),
    [
        ("90", True),
        ("35", True),
        ("34", False),
        ("1", False),
        ("", False),
        ("bad", False),
    ],
)
def test_frontend_image_rejects_a_shorter_repository_retention(
    limit: str,
    allowed: bool,
) -> None:
    """Execute the preflight to catch the upload action's retention clamping."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-run.yml").read_text()
    )
    preflight = workflow["jobs"]["image"]["steps"][0]
    result = subprocess.run(
        ["bash", "-e", "-c", preflight["run"]],
        env={**os.environ, "GITHUB_RETENTION_DAYS": limit},
        text=True,
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr
    if not allowed:
        assert "retention must permit at least 35 days" in result.stderr
