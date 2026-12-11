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

from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[1]


def _assert_no_package_permissions(workflow: dict[str, Any], label: str) -> None:
    assert workflow.get("permissions") == {"contents": "read"}, label
    for name, job in workflow.get("jobs", {}).items():
        perms = job.get("permissions")
        if perms is not None:
            assert "packages" not in perms, f"{label}:{name} has packages permission"


def _assert_tar_producer(
    job: dict[str, Any], artifact_name: str, label: str, *, compressed: bool = False
) -> None:
    """Check the build and the upload; ci.yml uploads a zstd file stored as is."""
    steps = job.get("steps", [])
    assert any(
        s.get("uses", "").startswith("docker/build-push-action@")
        and s.get("with", {}).get("outputs") == "type=docker,dest=/tmp/frost-dev.tar"
        for s in steps
    ), label
    uploaded = "/tmp/frost-dev.tar.zst" if compressed else "/tmp/frost-dev.tar"
    uploads = [
        s
        for s in steps
        if s.get("uses", "").startswith("actions/upload-artifact@")
        and s.get("with", {}).get("name") == artifact_name
        and s.get("with", {}).get("path") == uploaded
    ]
    assert len(uploads) == 1, label
    if compressed:
        # The artifact must not be deflated again: the download would unzip
        # it for nothing.
        assert uploads[0]["with"]["compression-level"] == 0, label
        compress = [s for s in steps if "zstd" in str(s.get("run", ""))]
        assert len(compress) == 1, label
        assert "/tmp/frost-dev.tar -o /tmp/frost-dev.tar.zst" in compress[0]["run"]
        built = next(
            i
            for i, s in enumerate(steps)
            if s.get("uses", "").startswith("docker/build-push-action@")
        )
        identity = next(i for i, s in enumerate(steps) if s.get("id") == "identity")
        assert built < identity < steps.index(compress[0]), label
        assert steps.index(compress[0]) < steps.index(uploads[0]), label


def _assert_tar_consumer(
    job: dict[str, Any], artifact_name: str, label: str, *, compressed: bool = False
) -> None:
    steps = job.get("steps", [])
    assert any(
        s.get("uses", "").startswith("actions/download-artifact@")
        and s.get("with") == {"name": artifact_name, "path": "/tmp"}
        for s in steps
    ), label
    downloaded = next(
        i
        for i, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/download-artifact@")
    )
    loaded = next(
        i for i, s in enumerate(steps) if "docker load" in str(s.get("run", ""))
    )
    assert downloaded < loaded, label
    if compressed:
        # A failing zstd must fail the step, not leave docker load an empty input.
        assert any(
            "set -o pipefail" in str(s.get("run", ""))
            and "zstd -dc /tmp/frost-dev.tar.zst | docker load" in str(s.get("run", ""))
            and "rm -f /tmp/frost-dev.tar.zst" in str(s.get("run", ""))
            for s in steps
        ), label
        return
    assert any(
        "docker load --input /tmp/frost-dev.tar" in str(s.get("run", ""))
        and "rm -f /tmp/frost-dev.tar" in str(s.get("run", ""))
        for s in steps
    ), label


def test_workflows_deliver_docker_image_via_tar_artifact_only() -> None:
    """Every workflow builds, uploads, downloads and loads its image archive (a tar; a zstd file in ci.yml) with no package permissions."""
    workflows = {
        rel: (ROOT / rel).read_text()
        for rel in (
            ".github/workflows/ci.yml",
            ".github/workflows/asic.yml",
            ".github/workflows/yosys-equivalence.yml",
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
    _assert_tar_producer(
        ci["jobs"]["build-docker"], "frost-docker-image", "ci.yml", compressed=True
    )
    assert (
        ci["jobs"]["build-docker"]["outputs"]["tools_id"]
        == "${{ steps.identity.outputs.tools_id }}"
    )
    for name, job in ci["jobs"].items():
        if name in ("gate", "build-docker"):
            continue
        _assert_tar_consumer(
            job, "frost-docker-image", f"ci.yml:{name}", compressed=True
        )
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

    # yosys-equivalence.yml and reusable prove workflow
    equiv = yaml.safe_load(workflows[".github/workflows/yosys-equivalence.yml"])
    prove_wf = yaml.safe_load(
        workflows[".github/workflows/yosys-equivalence-prove.yml"]
    )
    _assert_no_package_permissions(equiv, "yosys-equivalence.yml")
    _assert_no_package_permissions(prove_wf, "yosys-equivalence-prove.yml")
    assert "workflow_run.event != 'pull_request'" in equiv["jobs"]["image"]["if"]
    assert "workflow_run.conclusion != 'cancelled'" in equiv["jobs"]["image"]["if"]
    _assert_tar_producer(
        equiv["jobs"]["image"], "frontend-frost-image", "yosys-equivalence.yml"
    )
    _assert_tar_consumer(
        equiv["jobs"]["prepare"], "frontend-frost-image", "yosys-equivalence.yml"
    )
    _assert_tar_consumer(
        prove_wf["jobs"]["prove"],
        "frontend-frost-image",
        "yosys-equivalence-prove.yml",
    )
