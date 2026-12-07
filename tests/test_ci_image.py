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

"""Unit and workflow-contract tests for GHCR image publishing and tar fallback."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

import ci_image

ROOT = Path(__file__).resolve().parents[1]
TOOLS_ID = "image-" + "a" * 64


def test_image_ref_normalizes_repository_and_validates_inputs() -> None:
    """Repository names lowercase into valid OCI references tagged by tools_id."""
    assert (
        ci_image.image_ref("TwoSigma/FROST", TOOLS_ID)
        == f"ghcr.io/twosigma/frost/frost-dev:{TOOLS_ID}"
    )
    assert (
        ci_image.image_ref("twosigma/frost", TOOLS_ID, registry="ghcr.io/")
        == f"ghcr.io/twosigma/frost/frost-dev:{TOOLS_ID}"
    )
    with pytest.raises(ValueError, match="owner/name"):
        ci_image.image_ref("frost", TOOLS_ID)
    with pytest.raises(ValueError, match="invalid OCI image tag"):
        ci_image.image_ref("twosigma/frost", "bad:tag")


def test_publish_pushes_to_ghcr_and_writes_backup_tar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publish always tags, pushes (skipping existing blobs), and saves a backup tar."""
    calls: list[list[str]] = []
    output_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setattr(ci_image.ci_reuse, "docker_identity", lambda _img: TOOLS_ID)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["docker", "save"]:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"backup-tar")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci_image.subprocess, "run", fake_run)
    archive = tmp_path / "frost-dev.tar"
    result = ci_image.publish(
        archive=archive,
        repository="TwoSigma/frost",
        actor="tester",
        token="secret-token",
    )
    expected_ref = f"ghcr.io/twosigma/frost/frost-dev:{TOOLS_ID}"
    assert result == {
        "tools_id": TOOLS_ID,
        "image_ref": expected_ref,
        "image_source": "ghcr",
    }
    assert archive.read_bytes() == b"backup-tar"
    assert calls == [
        ["docker", "login", "ghcr.io", "-u", "tester", "--password-stdin"],
        ["docker", "tag", "frost-dev:latest", expected_ref],
        ["docker", "push", expected_ref],
        ["docker", "save", "frost-dev:latest", "-o", str(archive)],
    ]
    assert "image_source=ghcr\n" in output_file.read_text()
    assert f"tools_id={TOOLS_ID}\n" in output_file.read_text()


def test_publish_reuses_existing_manifest_when_push_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only tokens still select GHCR when the exact tag already exists, plus backup tar."""
    calls: list[list[str]] = []
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(ci_image.ci_reuse, "docker_identity", lambda _img: TOOLS_ID)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["docker", "push"]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="denied: permission_denied: write_package"
            )
        if cmd[:2] == ["docker", "save"]:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"backup-tar")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci_image.subprocess, "run", fake_run)
    archive = tmp_path / "frost-dev.tar"
    result = ci_image.publish(
        archive=archive,
        repository="twosigma/frost",
        actor="tester",
        token="readonly-token",
    )
    expected_ref = f"ghcr.io/twosigma/frost/frost-dev:{TOOLS_ID}"
    assert result["image_source"] == "ghcr"
    assert archive.read_bytes() == b"backup-tar"
    assert calls == [
        ["docker", "login", "ghcr.io", "-u", "tester", "--password-stdin"],
        ["docker", "tag", "frost-dev:latest", expected_ref],
        ["docker", "push", expected_ref],
        ["docker", "manifest", "inspect", expected_ref],
        ["docker", "save", "frost-dev:latest", "-o", str(archive)],
    ]


@pytest.mark.parametrize(
    ("failure_mode", "expect_retries"),
    [
        ("no_token", 0),
        ("login_denied", 0),
        ("push_denied", 1),
        ("push_transient", 2),
    ],
)
def test_publish_falls_back_to_tar_when_registry_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    expect_retries: int,
) -> None:
    """Permission or registry errors save the tar archive cleanly without leaking tokens."""
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(ci_image.ci_reuse, "docker_identity", lambda _img: TOOLS_ID)
    sleeps: list[int] = []
    monkeypatch.setattr(ci_image.time, "sleep", sleeps.append)
    push_attempts = 0
    saved = False

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts, saved
        if cmd[:2] == ["docker", "login"]:
            if failure_mode == "login_denied":
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="403 Forbidden"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "manifest", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no manifest")
        if cmd[:2] == ["docker", "tag"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "push"]:
            push_attempts += 1
            stderr = (
                "denied: permission_denied: write_package"
                if failure_mode == "push_denied"
                else "502 Bad Gateway"
            )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=stderr)
        if cmd[:2] == ["docker", "save"]:
            saved = True
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"tar-bytes")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected docker command: {cmd}")

    monkeypatch.setattr(ci_image.subprocess, "run", fake_run)
    archive = tmp_path / "frost-dev.tar"
    result = ci_image.publish(
        archive=archive,
        repository="twosigma/frost",
        actor="tester",
        token="" if failure_mode == "no_token" else "secret-token",
    )
    assert result["image_source"] == "artifact"
    assert result["tools_id"] == TOOLS_ID
    assert saved and archive.read_bytes() == b"tar-bytes"
    assert push_attempts == expect_retries
    if failure_mode == "push_denied":
        assert sleeps == []
    elif failure_mode == "push_transient":
        assert sleeps == list(ci_image.PUSH_RETRY_DELAYS)


def test_fetch_pulls_from_ghcr_with_retry_and_verifies_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GHCR fetch retries transient pull errors, tags latest, and verifies tools_id."""
    sleeps: list[int] = []
    monkeypatch.setattr(ci_image.time, "sleep", sleeps.append)
    monkeypatch.setattr(ci_image.ci_reuse, "docker_identity", lambda _img: TOOLS_ID)
    pulls = 0
    tagged: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal pulls
        if cmd[:2] == ["docker", "login"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "pull"]:
            pulls += 1
            rc = 1 if pulls == 1 else 0
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")
        if cmd[:2] == ["docker", "tag"]:
            tagged.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(ci_image.subprocess, "run", fake_run)
    ref = f"ghcr.io/twosigma/frost/frost-dev:{TOOLS_ID}"
    output_file = Path("/tmp") / f"ci_image_ok_{id(fake_run)}"
    try:
        monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
        loaded = ci_image.fetch("ghcr", ref=ref, tools_id=TOOLS_ID, token="tok")
        assert loaded == TOOLS_ID
        assert pulls == 2
        assert sleeps == [ci_image.PULL_RETRY_DELAYS[0]]
        assert tagged == [["docker", "tag", ref, "frost-dev:latest"]]
        assert "loaded=true\n" in output_file.read_text()
    finally:
        output_file.unlink(missing_ok=True)


@pytest.mark.parametrize("failure_mode", ["pull_error", "identity_mismatch"])
def test_fetch_ghcr_falls_back_to_artifact_when_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    """With allow_fallback, GHCR pull or identity failures emit loaded=false cleanly."""
    output_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setattr(ci_image.time, "sleep", lambda _s: None)
    tagged: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["docker", "login"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "pull"]:
            rc = 1 if failure_mode == "pull_error" else 0
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="503")
        if cmd[:2] == ["docker", "tag"]:
            tagged.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(ci_image.subprocess, "run", fake_run)
    monkeypatch.setattr(
        ci_image.ci_reuse,
        "docker_identity",
        lambda _img: (
            "image-" + "b" * 64 if failure_mode == "identity_mismatch" else TOOLS_ID
        ),
    )
    ref = f"ghcr.io/twosigma/frost/frost-dev:{TOOLS_ID}"

    # Without allow_fallback, GHCR failures still raise.
    with pytest.raises((subprocess.CalledProcessError, ValueError)):
        ci_image.fetch("ghcr", ref=ref, tools_id=TOOLS_ID, token="tok")
    assert tagged == []

    # With allow_fallback (and via CLI), GHCR failure emits loaded=false and exits 0.
    rc = ci_image.main(
        [
            "fetch",
            "--source",
            "ghcr",
            "--ref",
            ref,
            "--tools-id",
            TOOLS_ID,
            "--allow-fallback",
        ]
    )
    assert rc == 0
    assert tagged == []
    assert "loaded=false\n" in output_file.read_text()


def test_fetch_loads_fallback_tar_removes_it_and_rejects_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Artifact fetch loads and deletes the tar, and fails on tools_id mismatch."""
    archive = tmp_path / "frost-dev.tar"
    archive.write_bytes(b"archive")
    loaded_paths: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["docker", "load", "--input"]
        loaded_paths.append(cmd[3])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci_image.subprocess, "run", fake_run)
    monkeypatch.setattr(ci_image.ci_reuse, "docker_identity", lambda _img: TOOLS_ID)
    assert ci_image.fetch("artifact", archive=archive, tools_id=TOOLS_ID) == TOOLS_ID
    assert loaded_paths == [str(archive)]
    assert not archive.exists()

    archive.write_bytes(b"archive")
    monkeypatch.setattr(
        ci_image.ci_reuse, "docker_identity", lambda _img: "image-" + "b" * 64
    )
    with pytest.raises(ValueError, match="does not match expected"):
        ci_image.fetch(
            "artifact", archive=archive, tools_id=TOOLS_ID, allow_fallback=True
        )


def test_all_workflows_use_ghcr_image_actions_with_tar_fallback() -> None:
    """ci.yml, asic.yml, and yosys-equivalence workflows publish and fetch via actions."""
    publish_action = yaml.safe_load(
        (ROOT / ".github/actions/frost-image-publish/action.yml").read_text()
    )
    fetch_action = yaml.safe_load(
        (ROOT / ".github/actions/frost-image-fetch/action.yml").read_text()
    )
    # Publish always uploads the backup tar artifact so pull failures can fall back.
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact@") and "if" not in s
        for s in publish_action["runs"]["steps"]
    )
    assert any(
        "rm -f /tmp/frost-dev.tar" in str(s.get("run", ""))
        and s.get("if") == "always()"
        for s in publish_action["runs"]["steps"]
    )
    # Fetch tries GHCR with --allow-fallback, then falls back to artifact download+load.
    assert any(
        s.get("id") == "ghcr"
        and "image_source == 'ghcr'" in str(s.get("if", ""))
        and "--allow-fallback" in str(s.get("run", ""))
        for s in fetch_action["runs"]["steps"]
    )
    assert any(
        s.get("uses", "").startswith("actions/download-artifact@")
        and "image_source == 'artifact'" in str(s.get("if", ""))
        and "steps.ghcr.outputs.loaded != 'true'" in str(s.get("if", ""))
        for s in fetch_action["runs"]["steps"]
    )
    assert any(
        "--source artifact" in str(s.get("run", ""))
        and "image_source == 'artifact'" in str(s.get("if", ""))
        and "steps.ghcr.outputs.loaded != 'true'" in str(s.get("if", ""))
        for s in fetch_action["runs"]["steps"]
    )

    # Check ci.yml
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert ci["permissions"] == {"contents": "read"}
    assert ci["jobs"]["build-docker"]["permissions"] == {
        "contents": "read",
        "packages": "write",
    }
    for name, job in ci["jobs"].items():
        if name in ("gate", "build-docker"):
            continue
        assert job["permissions"]["packages"] == "read", name
        assert any(
            s.get("uses") == "./.github/actions/frost-image-fetch"
            for s in job.get("steps", [])
        ), name

    # Check asic.yml (triggers, workflow_run PR guard, and top-level permissions preserved)
    asic = yaml.safe_load((ROOT / ".github/workflows/asic.yml").read_text())
    assert asic["permissions"] == {"contents": "read"}
    assert "workflow_run.event != 'pull_request'" in asic["jobs"]["gate"]["if"]
    assert "workflow_run.conclusion != 'cancelled'" in asic["jobs"]["gate"]["if"]
    assert asic["jobs"]["build-docker"]["needs"] == "gate"
    assert asic["jobs"]["build-docker"]["permissions"] == {
        "contents": "read",
        "packages": "write",
    }
    assert asic["jobs"]["asic-flow-synth"]["permissions"] == {
        "contents": "read",
        "packages": "read",
    }
    assert any(
        s.get("uses") == "./.github/actions/frost-image-publish"
        for s in asic["jobs"]["build-docker"]["steps"]
    )
    assert any(
        s.get("uses") == "./.github/actions/frost-image-fetch"
        for s in asic["jobs"]["asic-flow-synth"]["steps"]
    )

    # Check yosys-equivalence.yml and reusable prove workflow
    equiv = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence.yml").read_text()
    )
    prove_wf = yaml.safe_load(
        (ROOT / ".github/workflows/yosys-equivalence-prove.yml").read_text()
    )
    assert equiv["permissions"] == {"contents": "read"}
    assert equiv["jobs"]["image"]["permissions"] == {
        "contents": "read",
        "packages": "write",
    }
    assert "workflow_run.event != 'pull_request'" in equiv["jobs"]["image"]["if"]
    assert "workflow_run.conclusion != 'cancelled'" in equiv["jobs"]["image"]["if"]
    assert equiv["jobs"]["prepare"]["permissions"] == {
        "contents": "read",
        "packages": "read",
    }
    for view in ("generic", "xilinx", "asic", "vector", "pa37"):
        assert equiv["jobs"][view]["permissions"] == {
            "contents": "read",
            "packages": "read",
        }
        assert "image" in equiv["jobs"][view]["needs"]
        assert "ref" in equiv["jobs"][view]["with"]
        assert equiv["jobs"][view]["with"]["image_source"] == (
            "${{ needs.image.outputs.image_source }}"
        )
        assert equiv["jobs"][view]["with"]["image_ref"] == (
            "${{ needs.image.outputs.image_ref }}"
        )
        assert equiv["jobs"][view]["with"]["tools_id"] == (
            "${{ needs.image.outputs.tools_id }}"
        )
    assert prove_wf["permissions"] == {"contents": "read", "packages": "read"}
    assert "ref" in prove_wf[True]["workflow_call"]["inputs"]
    prove_steps = prove_wf["jobs"]["prove"]["steps"]
    checkout_idx = next(
        i
        for i, s in enumerate(prove_steps)
        if s.get("uses", "").startswith("actions/checkout@")
    )
    fetch_idx = next(
        i
        for i, s in enumerate(prove_steps)
        if s.get("uses") == "./.github/actions/frost-image-fetch"
    )
    assert checkout_idx < fetch_idx
    assert prove_steps[checkout_idx]["with"]["ref"] == "${{ inputs.ref }}"
