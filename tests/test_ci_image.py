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

import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from ci_plan_python import planner_packages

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
    """Check the build, the identity, the compression and the upload, in order.

    ci.yml uploads a zstd file stored as is. The steps that make and upload the
    archive must run under the same condition.
    """
    steps = job.get("steps", [])
    builds = [
        s
        for s in steps
        if s.get("uses", "").startswith("docker/build-push-action@")
        and s.get("with", {}).get("outputs") == "type=docker,dest=/tmp/frost-dev.tar"
    ]
    assert len(builds) == 1, label
    uploaded = "/tmp/frost-dev.tar.zst" if compressed else "/tmp/frost-dev.tar"
    uploads = [
        s
        for s in steps
        if s.get("uses", "").startswith("actions/upload-artifact@")
        and s.get("with", {}).get("name") == artifact_name
        and s.get("with", {}).get("path") == uploaded
    ]
    assert len(uploads) == 1, label
    build, upload = builds[0], uploads[0]
    assert steps.index(build) < steps.index(upload), label
    assert build.get("if") == upload.get("if"), label
    if compressed:
        # The artifact must not be deflated again: the download would unzip
        # it for nothing.
        assert upload["with"]["compression-level"] == 0, label
        compress = [s for s in steps if "zstd" in str(s.get("run", ""))]
        assert len(compress) == 1, label
        assert "/tmp/frost-dev.tar -o /tmp/frost-dev.tar.zst" in compress[0]["run"]
        identity = next(i for i, s in enumerate(steps) if s.get("id") == "identity")
        assert steps.index(build) < identity < steps.index(compress[0]), label
        assert steps.index(compress[0]) < steps.index(upload), label
        assert compress[0].get("if") == build.get("if"), label
        assert steps[identity].get("if") == build.get("if"), label


def _assert_tar_consumer(
    job: dict[str, Any],
    artifact_name: str,
    label: str,
    *,
    compressed: bool = False,
    retry: bool = False,
) -> None:
    """Check that the download comes first and runs whenever the load does."""
    steps = job.get("steps", [])
    downloads = [
        s
        for s in steps
        if s.get("uses", "").startswith("actions/download-artifact@")
        and s.get("with") == {"name": artifact_name, "path": "/tmp"}
    ]
    load_actions = [s for s in steps if s.get("uses") == "./.github/actions/load-image"]
    if load_actions:
        assert compressed and artifact_name == "frost-docker-image", label
        assert len(load_actions) == 1, label
        assert not downloads, label
        assert not any(
            s.get("run") == "python3 tests/ci_transfers.py image" for s in steps
        ), label
        assert not any("docker load" in str(s.get("run", "")) for s in steps), label
        reuse = any(s.get("uses") == "./.github/actions/sim-reuse" for s in steps)
        checks = {"checks": "read"} if reuse else {}
        assert job.get("permissions") == {
            "contents": "read",
            "actions": "read",
            **checks,
        }, label
        step = load_actions[0]
        assert step.get("with") == {
            "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
            "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
        }, label
        assert step.get("timeout-minutes") == 30, label
        assert not step.get("continue-on-error"), label
        if reuse:
            assert step.get("if") == "steps.reuse.outputs.run != 'false'", label
        identity = [
            s
            for s in steps
            if "tests/ci_reuse.py image-id --image frost-dev:latest"
            in str(s.get("run", ""))
        ]
        for check in identity:
            assert steps.index(step) < steps.index(check), label
            assert step.get("if") == check.get("if"), label
        return
    if retry:
        assert not downloads and compressed and artifact_name == "frost-docker-image"
        # A job that can reuse a pass also reads how its earlier attempts ended.
        reuse = any(s.get("uses") == "./.github/actions/sim-reuse" for s in steps)
        checks = {"checks": "read"} if reuse else {}
        assert job["permissions"] == {"contents": "read", "actions": "read", **checks}
        downloads = [
            s for s in steps if s.get("run") == "python3 tests/ci_transfers.py image"
        ]
    assert len(downloads) == 1, label
    if retry:
        assert downloads[0]["env"] == {
            "GH_TOKEN": "${{ github.token }}",
            "IMAGE_SHA256": "${{ needs.build-docker.outputs.image_sha256 }}",
        }
        assert downloads[0]["timeout-minutes"] == 12
        assert not downloads[0].get("continue-on-error")
    loads = [s for s in steps if "docker load" in str(s.get("run", ""))]
    assert len(loads) == 1, label
    download, load = downloads[0], loads[0]
    assert steps.index(download) < steps.index(load), label
    # The load needs the archive, so both must run under one condition.
    assert download.get("if") == load.get("if"), label
    run = str(load["run"])
    if compressed:
        # A failing zstd must fail the step, not leave docker load an empty input.
        assert "set -o pipefail" in run, label
        assert "zstd -dc /tmp/frost-dev.tar.zst | docker load" in run, label
        assert "rm -f /tmp/frost-dev.tar.zst" in run, label
        return
    assert "docker load --input /tmp/frost-dev.tar" in run, label
    assert "rm -f /tmp/frost-dev.tar" in run, label


def test_workflows_deliver_docker_image_via_tar_artifact_only() -> None:
    """Every workflow delivers its image as an archive artifact (a tar; a zstd file in ci.yml) with no package permissions."""
    workflows = {
        rel: (ROOT / rel).read_text()
        for rel in (
            ".github/workflows/ci.yml",
            ".github/workflows/asic.yml",
            ".github/workflows/multi-config-sweep.yml",
            ".github/workflows/multi-config-weekly.yml",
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
    _assert_tar_producer(
        ci["jobs"]["build-docker"], "frost-docker-image", "ci.yml", compressed=True
    )
    assert (
        ci["jobs"]["build-docker"]["outputs"]["tools_id"]
        == "${{ steps.identity.outputs.tools_id }}"
    )
    image = ci["jobs"]["build-docker"]
    assert image["outputs"]["image_sha256"] == "${{ steps.compress.outputs.sha256 }}"
    assert "sha256sum /tmp/frost-dev.tar.zst" in _step(image, "Compress")["run"]
    assert _step(image, "Upload Docker")["with"]["if-no-files-found"] == "error"
    for name, job in ci["jobs"].items():
        if name in ("gate", "build-docker"):
            continue
        if name in (
            "check-no-rtl",
            "test-axi-four-state",
            "plan-configs",
            "record-config-identity",
        ):
            assert "container" not in job and "services" not in job
            for step in job["steps"]:
                commands = f"{step.get('run', '')}\n{step.get('uses', '')}".lower()
                assert all(
                    token not in commands
                    for token in ("docker", "frost-dev", "frost.py")
                ), step
            continue
        _assert_tar_consumer(
            job,
            "frost-docker-image",
            f"ci.yml:{name}",
            compressed=True,
            retry=name
            in (
                "build-sim-models",
                "build-sim-models-secondary",
                "test-testrig",
                "test-testrig-tier1",
                "test-testrig-vector",
            ),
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

    # Standalone weekly multi-configuration caller and reusable sweep workflow.
    multi_weekly = yaml.safe_load(
        workflows[".github/workflows/multi-config-weekly.yml"]
    )
    multi_sweep = yaml.safe_load(workflows[".github/workflows/multi-config-sweep.yml"])
    _assert_no_package_permissions(multi_weekly, "multi-config-weekly.yml")
    _assert_no_package_permissions(multi_sweep, "multi-config-sweep.yml")
    _assert_tar_producer(
        multi_sweep["jobs"]["build-docker"],
        "frost-docker-image",
        "multi-config-sweep.yml",
        compressed=True,
    )
    for name, job in multi_sweep["jobs"].items():
        if name == "build-docker":
            continue
        _assert_tar_consumer(
            job,
            "frost-docker-image",
            f"multi-config-sweep.yml:{name}",
            compressed=True,
            retry=name in ("build-sim-models-sweep", "test-testrig-tier3"),
        )


def _planner_probe() -> tuple[dict[str, Any], dict[str, Any]]:
    execution = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-run.yml").read_text()
    )
    jobs = execution["jobs"]
    return jobs, next(s for s in jobs["supported"]["steps"] if s.get("id") == "planner")


def test_frontend_run_skips_only_after_checking_job_dependencies() -> None:
    """The probe gates the image, and every later job needs the image."""
    jobs, step = _planner_probe()
    probe = jobs["supported"]
    checkout = next(s for s in probe["steps"] if "checkout" in s.get("uses", ""))
    assert "head_sha" in checkout["with"]["ref"]
    assert checkout["with"]["sparse-checkout"] == "tests/yosys_equivalence_shards.py"
    assert checkout["with"]["fetch-depth"] == 0
    assert probe["outputs"]["supported"] == "${{ steps.planner.outputs.supported }}"
    assert jobs["image"]["needs"] == "supported"
    assert "needs.supported.outputs.supported == 'true'" in jobs["image"]["if"]
    # Every later job depends on the image, so a skipped probe skips them and
    # the passing-commit marker is not written for the unproven commit.
    assert jobs["prepare"]["needs"] == "image"
    assert "needs.prepare.result == 'success'" in jobs["record"]["if"]
    assert len(step["env"]["PLANNER_MERGE"]) == 40


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _run_probe(
    repo: Path, tmp_path: Path, head: str, event: str, merge: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    _, step = _planner_probe()
    _git(repo, "checkout", "-q", "--detach", head)
    output = tmp_path / "output"
    output.write_text("")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "EVENT": event,
        "SHA_UNDER_TEST": head,
        "PLANNER_MERGE": merge,
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    return result, output.read_text()


def test_planner_probe_skips_only_heads_that_predate_the_planner(
    tmp_path: Path,
) -> None:
    """An old workflow_run head skips; later heads without the planner fail."""
    repo = tmp_path / "repo"
    repo.mkdir()
    planner = Path("tests/yosys_equivalence_shards.py")
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README").write_text("old\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "old")
    old = _git(repo, "rev-parse", "HEAD")
    (repo / planner).parent.mkdir(parents=True)
    (repo / planner).write_text("# planner\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add planner")
    merge = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", str(planner))
    _git(repo, "commit", "-q", "-m", "delete planner")
    deleted = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach", merge)
    _git(repo, "mv", str(planner), str(planner.with_name("renamed.py")))
    _git(repo, "commit", "-q", "-m", "rename planner")
    renamed = _git(repo, "rev-parse", "HEAD")

    skipped, output = _run_probe(repo, tmp_path, old, "workflow_run", merge)
    assert skipped.returncode == 0 and output == "supported=false\n"
    assert "::notice::" in skipped.stdout and "predates" in skipped.stdout

    present, output = _run_probe(repo, tmp_path, merge, "workflow_run", merge)
    assert present.returncode == 0 and output == "supported=true\n"

    for head in (deleted, renamed):
        failed, output = _run_probe(repo, tmp_path, head, "workflow_run", merge)
        assert failed.returncode == 1 and output == ""
        assert "::error::" in failed.stdout

    # A head that diverges from main, with neither the planner nor the merge
    # in its history, is not known to predate the planner and must fail.
    _git(repo, "checkout", "-q", "--detach", old)
    (repo / "README").write_text("divergent\n")
    _git(repo, "commit", "-q", "-am", "divergent")
    divergent = _git(repo, "rev-parse", "HEAD")
    failed, output = _run_probe(repo, tmp_path, divergent, "workflow_run", merge)
    assert failed.returncode == 1 and output == ""
    assert "::error::" in failed.stdout

    # An old head is only a transition case on workflow_run, never elsewhere.
    for event in ("pull_request", "workflow_dispatch", "schedule"):
        failed, output = _run_probe(repo, tmp_path, old, event, merge)
        assert failed.returncode == 1 and output == ""

    # An unknown ancestry check must not authorize a skip.
    failed, output = _run_probe(repo, tmp_path, old, "workflow_run", "1" * 40)
    assert failed.returncode == 1 and output == ""


def _ci_job(name: str) -> dict[str, Any]:
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job: dict[str, Any] = ci["jobs"][name]
    return job


def _step(job: dict[str, Any], needle: str) -> dict[str, Any]:
    found: dict[str, Any] = next(
        s
        for s in job["steps"]
        if needle in str(s.get("name", "")) + str(s.get("uses", ""))
    )
    return found


@pytest.mark.parametrize(
    ("workflow", "job_name"),
    [
        ("ci", "build-docker"),
        ("multi-config-sweep", "build-docker"),
        ("asic", "build-docker"),
        ("yosys-equivalence-run", "image"),
    ],
)
def test_image_prebuilds_toolchain_stages(
    workflow: str, job_name: str, tmp_path: Path
) -> None:
    """Warm present stages in order, then export the image from the same cache."""
    jobs = yaml.safe_load((ROOT / f".github/workflows/{workflow}.yml").read_text())[
        "jobs"
    ]
    job = jobs[job_name]
    steps = job["steps"]
    setup = _step(job, "docker/setup-buildx-action@")
    select = _step(job, "Find toolchain stages")
    rvy, sail, export = [
        step
        for step in steps
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    indexes = [steps.index(step) for step in (setup, select, rvy, sail, export)]
    assert indexes == sorted(indexes)
    assert setup["id"] == "buildx"
    assert select["id"] == "toolchain-stages"
    assert select["shell"] == "bash"
    builder = "${{ steps.buildx.outputs.name }}"
    assert select["env"]["TOOLCHAIN_BUILDER"] == builder
    for step in (rvy, sail, export):
        assert step["with"]["builder"] == builder
        assert step["with"]["context"] == "."
        assert step["with"]["cache-from"] == "type=gha"
    for step, target in ((rvy, "rvy_llvm"), (sail, "sail_riscv")):
        assert step["if"] == f"steps.toolchain-stages.outputs.{target} == 'true'"
        assert step["with"]["target"] == target
        assert step["with"]["outputs"] == "type=cacheonly"
        assert "cache-to" not in step["with"]
    assert "target" not in export["with"]
    assert export["with"]["outputs"] == "type=docker,dest=/tmp/frost-dev.tar"
    assert export["with"]["cache-to"] == "type=gha,mode=max"

    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        'test "$*" = "buildx build --builder test --quiet --call=targets ."\n'
        'printf "%s" "$TEST_TARGETS"\n'
    )
    docker.chmod(0o755)
    output = tmp_path / "output"
    for targets in ((), ("rvy_llvm",), ("sail_riscv",), ("sail_riscv", "rvy_llvm")):
        output.write_text("")
        env = {
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "TOOLCHAIN_BUILDER": "test",
            "TEST_TARGETS": "\n".join(
                ("TARGET DESCRIPTION", *targets, "final (default)")
            ),
        }
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", select["run"]],
            check=True,
            env=env,
            timeout=10,
        )
        assert output.read_text().splitlines() == [
            f"{target}=true" for target in targets
        ]


def test_image_guard_rejects_a_load_without_its_download() -> None:
    """A skipped load or mismatched identity check condition is caught."""
    job = _ci_job("test-formal")
    _assert_tar_consumer(job, "frost-docker-image", "formal", compressed=True)
    _step(job, "Load Docker image")["if"] = "false"
    with pytest.raises(AssertionError):
        _assert_tar_consumer(job, "frost-docker-image", "formal", compressed=True)

    asic = yaml.safe_load((ROOT / ".github/workflows/asic.yml").read_text())
    synth = asic["jobs"]["asic-flow-synth"]
    _assert_tar_consumer(synth, "frost-docker-image", "asic")
    _step(synth, "Download Docker image")["if"] = "false"
    with pytest.raises(AssertionError):
        _assert_tar_consumer(synth, "frost-docker-image", "asic")


def test_image_guard_rejects_a_load_before_its_download() -> None:
    """Out-of-order download/load steps and missing actions:read are caught."""
    asic = yaml.safe_load((ROOT / ".github/workflows/asic.yml").read_text())
    synth = asic["jobs"]["asic-flow-synth"]
    steps = synth["steps"]
    download, load = _step(synth, "Download Docker image"), _step(synth, "Load Docker")
    first, second = steps.index(download), steps.index(load)
    steps[first], steps[second] = load, download
    with pytest.raises(AssertionError):
        _assert_tar_consumer(synth, "frost-docker-image", "asic")

    job = _ci_job("test-verilator")
    _assert_tar_consumer(job, "frost-docker-image", "verilator", compressed=True)
    job["permissions"].pop("actions")
    with pytest.raises(AssertionError):
        _assert_tar_consumer(job, "frost-docker-image", "verilator", compressed=True)


def test_planner_uses_only_python_sources_from_the_exported_pip_layers(
    tmp_path: Path,
) -> None:
    """Skip large unrelated layers, metadata-only history and native extensions."""
    job = _ci_job("build-docker")
    steps = job["steps"]
    planner = next(step for step in steps if step.get("id") == "models")
    assert not any("docker load" in step.get("run", "") for step in steps)
    assert "python3 -I -S tests/ci_plan_python.py /tmp/frost-dev.tar" in planner["run"]
    assert "tests/ci_sim_plan.py --image-root /workspace" in planner["run"]
    assert steps.index(planner) < steps.index(_step(job, "Compress the image archive"))

    def add(archive: tarfile.TarFile, name: str, data: bytes) -> None:
        entry = tarfile.TarInfo(name)
        entry.size = len(data)
        archive.addfile(entry, io.BytesIO(data))

    image = tmp_path / "image.tar"
    manifest = [{"Config": "config", "Layers": ["base", "pip1", "pip2"]}]
    history = [
        {"created_by": "base"},
        {"empty_layer": True, "created_by": "ARG VERSION"},
        {"created_by": "RUN python3 -m pip install first"},
        {"created_by": "RUN python3 -m pip install second"},
    ]
    with tarfile.open(image, "w") as archive:
        add(archive, "manifest.json", json.dumps(manifest).encode())
        add(archive, "config", json.dumps({"history": history}).encode())
        add(archive, "base", b"should never be opened")
        for package in ("pip1", "pip2"):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as layer:
                root = f"usr/local/lib/python3.14/site-packages/{package}"
                add(layer, f"{root}/__init__.py", repr(package).encode())
                add(layer, f"{root}/native.so", b"")
                add(layer, "usr/bin/helper.py", b"")
            add(archive, package, data.getvalue())
    bundle = tmp_path / "packages.zip"
    planner_packages(image, bundle)
    with zipfile.ZipFile(bundle) as packages:
        assert {name: packages.read(name) for name in packages.namelist()} == {
            "pip1/__init__.py": b"'pip1'",
            "pip2/__init__.py": b"'pip2'",
        }
    script = tmp_path / "plan.py"
    script.write_text(
        "import pip1, pip2, sys\nprint(pip1.__doc__, pip2.__doc__, sys.argv[1:])\n"
    )
    launcher = ROOT / "tests" / "ci_plan_python.py"
    result = subprocess.check_output(
        [sys.executable, "-I", "-S", launcher, image, script, "--full", "true"],
        text=True,
    )
    assert result == "pip1 pip2 ['--full', 'true']\n"


def test_image_guard_rejects_a_compression_before_the_build() -> None:
    """A producer that compresses the tar before it exists is caught."""
    job = _ci_job("build-docker")
    _assert_tar_producer(job, "frost-docker-image", "build", compressed=True)
    steps = job["steps"]
    compress = next(s for s in steps if "zstd" in str(s.get("run", "")))
    steps.remove(compress)
    steps.insert(0, compress)
    with pytest.raises(AssertionError):
        _assert_tar_producer(job, "frost-docker-image", "build", compressed=True)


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


_STREAMED_CI_IMAGE_JOBS = frozenset(
    {
        "build-sim-models",
        "test-verilator",
        "test-pa-width",
        "test-net10g",
        "test-arch-compliance",
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
        "test-testrig",
        "test-testrig-vector",
        "coverage-report",
        "test-synthesis",
        "test-slang-frontend",
        "test-pa-synthesis-width",
        "test-formal",
        "test-aplic-msi-mutations",
        "test-cocotb-extended",
        "lint",
        "test-service-captures",
        "test-python",
        "test-required",
        "test-native",
        "test-rvv",
        "rvv-campaign-report",
        "test-demo-image",
        "build-frost-linux-mmu",
        "linux-boot-qemu-mmu",
    }
)


def test_ci_streaming_load_image_action_and_permissions() -> None:
    """Every migrated ci.yml image consumer streams via load-image with actions:read."""
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    image = ci["jobs"]["build-docker"]
    assert image["outputs"]["image_bytes"] == "${{ steps.compress.outputs.bytes }}"
    assert "stat -c%s /tmp/frost-dev.tar.zst" in _step(image, "Compress")["run"]

    action = yaml.safe_load(
        (ROOT / ".github/actions/load-image/action.yml").read_text()
    )
    action_steps = action["runs"]["steps"]
    assert action_steps[0]["run"] == "python3 tests/ci_transfers.py load-image"
    assert action_steps[0]["env"] == {
        "GH_TOKEN": "${{ inputs.gh_token || github.token }}",
        "IMAGE_SHA256": "${{ inputs.image_sha256 }}",
        "IMAGE_BYTES": "${{ inputs.image_bytes }}",
    }

    streamed: set[str] = set()
    for name, job in ci["jobs"].items():
        load_steps = [
            s
            for s in job.get("steps", [])
            if s.get("uses") == "./.github/actions/load-image"
        ]
        if not load_steps:
            continue
        assert len(load_steps) == 1, name
        perms = job.get("permissions") or {}
        assert perms.get("contents") == "read", name
        assert perms.get("actions") == "read", name
        assert load_steps[0].get("with") == {
            "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
            "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
        }, name
        streamed.add(name)
    assert _STREAMED_CI_IMAGE_JOBS <= streamed


def test_runtime_build_and_consumer_opt_in() -> None:
    """Both workflows use one default-off switch without extending the build context."""
    key = "FROST_VERILATOR_PREBUILT_RT"
    for name in ("ci", "multi-config-sweep"):
        workflow = yaml.safe_load((ROOT / f".github/workflows/{name}.yml").read_text())
        assert workflow["env"][key] == "0"
        steps = [
            step for job in workflow["jobs"].values() for step in job.get("steps", [])
        ]
        assert any(
            f"{key}=${{{{ env.{key} }}}}" in step.get("with", {}).get("build-args", "")
            for step in steps
        )
        direct = [
            line
            for step in steps
            for line in step.get("run", "").splitlines()
            if "docker run " in line and "-e FROST_SIM_CXX " in line
        ]
        assert len(direct) == {"ci": 5, "multi-config-sweep": 4}[name]
        for line in direct:
            assert f"-e {key} " in line
            assert '--user "$(id -u):$(id -g)" -e HOME=/tmp ' in line
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert f"ARG {key}=0" in dockerfile
    assert "COPY tests" not in dockerfile
    recipe = dockerfile.split("RUN <<'FROST_RT'\n")[1].split("\nFROST_RT\n")[0]
    assert "--no-default-config" in recipe
    assert all(
        name not in recipe for name in ("-I.", "VM_PREFIX_INCLUDE", "/workspace")
    )


@pytest.mark.parametrize("workflow", ["ci", "multi-config-sweep"])
def test_simulator_scope_requires_the_exported_config(
    workflow: str, tmp_path: Path
) -> None:
    """Both image stores must yield the same scope, including on secondary jobs."""
    jobs = yaml.safe_load((ROOT / f".github/workflows/{workflow}.yml").read_text())[
        "jobs"
    ]
    builder = jobs["build-docker"]
    assert (
        "--archive /tmp/frost-dev.tar --export"
        in _step(builder, "Compute the image identity")["run"]
    )
    for field in ("image_id", "manifest_id", "compiler_env"):
        assert (
            builder["outputs"][field] == "${{ steps.identity.outputs." + field + " }}"
        )
    action = yaml.safe_load(
        (ROOT / ".github/actions/sim-models/action.yml").read_text()
    )
    receiver = action["runs"]["steps"][0]
    scripts = [receiver["run"]]
    for field in ("image_id", "manifest_id"):
        assert action["inputs"][field]["required"]
        variable = f"EXPECTED_{field.upper()}"
        assert receiver["env"][variable] == "${{ inputs." + field + " }}"
        expected = "${{ needs.build-docker.outputs." + field + " }}"
        consumers = 0
        for job in jobs.values():
            for step in job.get("steps", []):
                if step.get("uses") == "./.github/actions/sim-models":
                    assert step["with"][field] == expected
                    consumers += 1
                if step.get("id") == "build-or-restore":
                    assert step["env"][variable] == expected
                    if field == "image_id":
                        scripts.append(step["run"])
                if step.get("name") == "Verify Docker image identity":
                    assert step["env"][variable] == expected
                    assert f'--expect-id "${variable}"' in step["run"]
                    assert job["env"]["FROST_REUSE_TOOLS_ID"] == (
                        "${{ needs.build-docker.outputs.tools_id }}"
                    )
        assert consumers == (12 if workflow == "ci" else 5)

    config, manifest, other = ("sha256:" + digit * 64 for digit in "abc")
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$INSPECT"\n')
    docker.chmod(0o755)
    for script in scripts:
        prefix, export, rest = script.partition("export FROST_SIM_SCOPE=")
        assert export
        check = prefix + export + rest.splitlines()[0] + '\necho "$FROST_SIM_SCOPE"'
        for loaded in (config, manifest, other):
            result = subprocess.run(
                ["bash", "-eu", "-o", "pipefail", "-c", check],
                env={
                    **os.environ,
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "GITHUB_RUN_ID": "123",
                    "EXPECTED_IMAGE_ID": config,
                    "EXPECTED_MANIFEST_ID": manifest,
                    "INSPECT": json.dumps(
                        {"id": loaded, "rootfs": {"diff_ids": ["layer"]}}
                    ),
                },
                cwd=ROOT,
                timeout=10,
                text=True,
                capture_output=True,
            )
            if loaded == other:
                assert result.returncode != 0 and "123:" not in result.stdout
                assert all(
                    value in result.stderr for value in (config, manifest, other)
                )
            else:
                assert result.returncode == 0, result.stderr
                assert result.stdout.splitlines()[-1] == f"123:{config}"
