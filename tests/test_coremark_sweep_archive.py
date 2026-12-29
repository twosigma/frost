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

"""Exercise sweep archives with real Git data and a stub simulation."""

from collections.abc import Callable
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

import scripts.coremark_sweep as sweep
from test_coremark_sweep import _setup_fake_sweep_repo, report

APP = Path("sw/apps/coremark")
PROFILE = "sw.elf-core_main.gcda"
RUN = "order-0-c0-bram-performance"
ARTIFACTS = ("sw.elf", "sw.bin", "sw.S", "sw_ddr.bin", ".frost-build-config.bin")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide a tracked binary change, benchmark header and branch profile."""
    root = _setup_fake_sweep_repo(tmp_path)
    monkeypatch.setattr(sweep, "ROOT", root)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (root / ".gitignore").write_text("\n".join(ARTIFACTS) + "\nignored\n")
    (root / APP / "coremark/coremark.h").write_bytes(b"header\r\n")
    (root / APP / PROFILE).write_bytes(b"profile\0")
    binary = root / "tracked"
    binary.write_bytes(b"old\0")
    for args in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
        ["add", "."],
        ["commit", "-qm", "fixture"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    binary.write_bytes(b"new\0")
    (root / "ignored").write_bytes(b"ignored")
    return root


def _run(
    out: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pgo: str = "1",
    inspect: Callable[[], None] | None = None,
    during_run: Callable[[], None] | None = None,
) -> int:
    capture, run = sweep.capture, subprocess.run

    def fake_capture(*command: str) -> str:
        if command[:3] == ("docker", "image", "inspect"):
            if inspect:
                inspect()
            return "sha256:" + "a" * 64
        return capture(*command)

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        if command[0] == str(sweep.ROOT / "scripts/frost.py"):
            if during_run:
                during_run()
            kwargs["stdout"].write(report())
            return SimpleNamespace(returncode=0)
        return run(command, **kwargs)

    monkeypatch.setattr(sweep, "capture", fake_capture)
    monkeypatch.setattr(subprocess, "run", fake_run)
    return sweep.main(
        [
            "--output",
            str(out),
            "--orders",
            "1",
            "--compressed",
            "0",
            "--memory",
            "bram",
            "--seeds",
            "performance",
            "--pgo",
            pgo,
        ]
    )


@pytest.mark.parametrize("replacement", [None, b"different\0"])
def test_transient_untracked_edit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, replacement: bytes | None
) -> None:
    """Restore the file before the final check, after the archive window."""
    path = repo / "include/input.h"
    path.parent.mkdir()
    original = b"original\0"
    path.write_bytes(original)
    initial = sweep.fingerprint()
    out = repo.parent / "out"

    def change() -> None:
        path.unlink()
        if replacement is not None:
            path.write_bytes(replacement)

    def restore() -> None:
        assert (path.read_bytes() if path.exists() else None) == replacement
        path.write_bytes(original)

    assert _run(out, monkeypatch, inspect=change, during_run=restore) == 0
    assert (out / "untracked/include/input.h").read_bytes() == original
    assert (
        json.loads((out / "manifest.json").read_text())["source_fingerprint"] == initial
    )
    assert "error" not in json.loads((out / RUN / "result.json").read_text())


@pytest.mark.parametrize("pgo", ["0", "1"])
@pytest.mark.parametrize("replace", [False, True])
def test_archived_source_digests(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pgo: str, replace: bool
) -> None:
    """Rebuild the source fingerprint from Git and the saved files."""
    out = repo.parent / "out"
    benchmark = repo / APP / "coremark"
    profile = repo / APP / PROFILE
    patch = subprocess.check_output(["git", "diff", "HEAD", "--binary"], cwd=repo)
    assert b"GIT binary patch" in patch
    files = [repo / "tracked", profile, *benchmark.iterdir()]
    if pgo == "0":
        ignored = repo / APP / "sw.elf-ignored.gcda"
        (repo / ".git/info/exclude").write_text(ignored.name + "\n")
        ignored.write_bytes(b"unavailable to archive readers")
        files.append(ignored)
    originals = {path: path.read_bytes() for path in files}

    copy = shutil.copy2

    def replace_after_copy(src: Path, dst: Path) -> Path | str:
        result = copy(src, dst)
        if replace and src in originals:
            src.write_bytes(b"changed before metadata")
        return result

    monkeypatch.setattr(shutil, "copy2", replace_after_copy)

    def change() -> None:
        if replace:
            for path in files:
                path.write_bytes(b"replacement")

    def restore() -> None:
        for path, data in originals.items():
            path.write_bytes(data)

    assert _run(out, monkeypatch, pgo=pgo, inspect=change, during_run=restore) == 0
    manifest = json.loads((out / "manifest.json").read_text())
    assert not (out / "untracked").exists()
    assert (out / "source.patch").read_bytes() == patch
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo).strip()
    assert manifest["revision"] == revision.decode()
    digest = hashlib.sha256(revision + patch)
    saved = out / "benchmark"
    assert sorted(p.name for p in saved.iterdir()) == sorted(
        p.name for p in benchmark.iterdir()
    )
    for path in sorted(saved.iterdir()):
        assert path.read_bytes() == originals[benchmark / path.name]
        digest.update(path.name.encode() + path.read_bytes())
    assert manifest["benchmark_sources"] == {
        name: _sha(saved / f"{name}.c") for name in sweep.SOURCES
    }
    assert manifest["benchmark_checksum_manifest"] == _sha(saved / "coremark.md5")
    if pgo == "1":
        data = (out / "profiles" / PROFILE).read_bytes()
        assert data == originals[profile]
        assert manifest["profile_inputs"] == {PROFILE: hashlib.sha256(data).hexdigest()}
        digest.update(PROFILE.encode() + data)
    else:
        assert manifest["profile_inputs"] == {}
        assert not (out / "profiles").exists()
    assert manifest["source_fingerprint"] == digest.hexdigest()


@pytest.mark.parametrize("pgo", ["0", "1"])
def test_persistent_profile_edit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pgo: str
) -> None:
    """Check profile edits independently of the tracked diff and PGO setting."""
    profile = repo / APP / "sw.elf-extra.gcda"
    (repo / ".git/info/exclude").write_text(profile.name + "\n")
    profile.write_bytes(b"before")
    out = repo.parent / "out"

    def edit() -> None:
        profile.write_bytes(b"after")

    assert _run(out, monkeypatch, pgo=pgo, during_run=edit) == 1
    result = json.loads((out / RUN / "result.json").read_text())
    assert result["returncode"] == 0
    assert "source changed" in result["error"]


@pytest.mark.parametrize("pgo", ["0", "1"])
def test_untracked_profile_copy(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pgo: str
) -> None:
    """Use the first saved bytes when a profile is also untracked."""
    path = repo / APP / "sw.elf-extra.gcda"
    path.write_bytes(b"first")
    out = repo.parent / "out"
    saved = out / "untracked" / APP / path.name
    copy = shutil.copy2

    def replace(src: Path, dst: Path) -> Path | str:
        result = copy(src, dst)
        if dst == saved:
            path.write_bytes(b"second")
        return result

    def restore() -> None:
        assert path.read_bytes() == b"second"
        path.write_bytes(b"first")

    monkeypatch.setattr(shutil, "copy2", replace)
    assert _run(out, monkeypatch, pgo=pgo, during_run=restore) == 0
    assert saved.read_bytes() == b"first"
    if pgo == "1":
        assert (out / "profiles" / path.name).read_bytes() == saved.read_bytes()
        manifest = json.loads((out / "manifest.json").read_text())
        assert manifest["profile_inputs"][path.name] == _sha(saved)


def test_listed_file_disappears(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A listed input lost before its first stat must stop the sweep."""
    path = repo / "ordinary.h"
    path.write_bytes(b"input")
    out = repo.parent / "out"
    check_output = subprocess.check_output

    def disappear(command: list[str], **kwargs: Any) -> Any:
        result = check_output(command, **kwargs)
        if tuple(command[:2]) == ("git", "ls-files"):
            path.unlink(missing_ok=True)
        return result

    monkeypatch.setattr(subprocess, "check_output", disappear)
    assert _run(out, monkeypatch) == 1
    assert path.name in capsys.readouterr().err
    assert not (out / "manifest.json").exists()
    assert not (out / RUN).exists()


def test_benchmark_copy_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Do not publish a manifest when the benchmark archive is incomplete."""
    out = repo.parent / "out"
    copy = shutil.copy2

    def fail(src: Path, dst: Path) -> Path | str:
        if src.name == "coremark.md5":
            raise OSError("checksum copy failed")
        return copy(src, dst)

    monkeypatch.setattr(shutil, "copy2", fail)
    assert _run(out, monkeypatch) == 1
    assert "checksum copy failed" in capsys.readouterr().err
    assert not (out / "manifest.json").exists()
    assert not (out / RUN).exists()


def test_artifact_digests(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace every live artifact after copying and check the saved bytes."""
    out = repo.parent / "out"
    copy = shutil.copy2

    def build() -> None:
        for name in ARTIFACTS:
            (repo / APP / name).write_bytes(name.encode() + b"\0")

    def swap(src: Path, dst: Path) -> Path | str:
        result = copy(src, dst)
        if src.name in ARTIFACTS:
            src.write_bytes(b"overwritten")
        return result

    monkeypatch.setattr(shutil, "copy2", swap)
    assert _run(out, monkeypatch, during_run=build) == 0
    result = json.loads((out / RUN / "result.json").read_text())
    for name in ARTIFACTS:
        assert (repo / APP / name).read_bytes() == b"overwritten"
        saved = out / RUN / name
        assert saved.read_bytes() == name.encode() + b"\0"
        assert result[name + "_sha256"] == _sha(saved)


@pytest.mark.parametrize("failure", ["copy", "read"])
def test_artifact_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Keep the error record but discard an incomplete or unreadable artifact."""
    out = repo.parent / "out"
    path = repo / APP / "sw.elf"
    saved = out / RUN / path.name
    copy = shutil.copy2

    def build() -> None:
        path.write_bytes(b"executable")

    def fail(src: Path, dst: Path) -> Path | str:
        if src == path and failure == "copy":
            dst.write_bytes(b"partial")
            raise OSError("copy failed")
        result = copy(src, dst)
        if src == path:
            dst.unlink()
        return result

    monkeypatch.setattr(shutil, "copy2", fail)
    assert _run(out, monkeypatch, during_run=build) == 1
    result = json.loads((out / RUN / "result.json").read_text())
    assert result["returncode"] == 0
    assert ("copy failed" if failure == "copy" else path.name) in result["error"]
    assert "sw.elf_sha256" not in result
    assert not saved.exists()
