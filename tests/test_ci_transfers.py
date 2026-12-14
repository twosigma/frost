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

"""Exercise hosted input transfers without contacting a remote service."""

import hashlib
from pathlib import Path
import subprocess

import pytest

import ci_transfers as ci


@pytest.mark.parametrize(
    "failure",
    ["timeout", "HTTP 503", "unexpected EOF", "no artifact matches", "bad digest"],
)
def test_image_retries_only_transport_in_fresh_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Publish exactly one verified image, even after two interrupted attempts."""
    image = tmp_path / "frost-dev.tar.zst"
    original = b"expected image"
    digest = hashlib.sha256(original).hexdigest()
    monkeypatch.setattr(ci, "IMAGE", image)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    attempts: list[Path] = []
    delays: list[int] = []
    monkeypatch.setattr(ci.time, "sleep", delays.append)

    def download(
        command: list[str], *, timeout: int, **kwargs: object
    ) -> subprocess.CompletedProcess:
        assert command[:-1] == [
            "gh",
            "run",
            "download",
            "123",
            "--name",
            "frost-docker-image",
            "--dir",
        ]
        assert timeout == ci.IMAGE_TIMEOUT
        directory = Path(command[-1])
        assert not list(directory.iterdir())
        assert directory not in attempts and not image.exists()
        attempts.append(directory)
        path = directory / image.name
        if len(attempts) <= len(ci.DELAYS):
            path.write_bytes(b"partial")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(
                command, int(failure != "bad digest"), stderr=failure
            )
        path.write_bytes(original)
        return subprocess.CompletedProcess(command, 0, stderr="")

    monkeypatch.setattr(ci.subprocess, "run", download)
    with pytest.raises(ValueError):
        ci.download_image("")
    assert not attempts
    if failure in ("no artifact matches", "bad digest"):
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            ci.download_image(digest)
        assert len(attempts) == 1 and not image.exists() and not delays
    else:
        ci.download_image(digest)
        assert image.read_bytes() == original and delays == list(ci.DELAYS)
    assert all(not path.exists() for path in attempts)


def test_bounded_stall_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exhausted timeouts fail and leave no staged input."""
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setattr(ci, "IMAGE", tmp_path / "missing")
    monkeypatch.setattr(ci.time, "sleep", lambda _: None)
    attempts = 0

    def stall(command: list[str], *, timeout: int, **kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(ci.subprocess, "run", stall)
    with pytest.raises(subprocess.TimeoutExpired):
        ci.download_image("0" * 64)
    assert attempts == 3
    assert not list(tmp_path.iterdir())
    assert attempts * ci.IMAGE_TIMEOUT + sum(ci.DELAYS) < 12 * 60


@pytest.mark.parametrize(
    "error",
    [
        "fatal: early EOF",
        "error: RPC failed; curl 92 HTTP/2 stream 7 was not closed cleanly: CANCEL",
        "fatal: Operation too slow. Less than 1024 bytes/sec transferred the last 60 seconds",
        "timeout",
    ],
)
def test_pinned_checkout_recovers_from_interrupted_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """Use real nested gitlinks pinned behind the branch heads."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.org")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.org")

    def git(repo: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    env, parent, top = (tmp_path / name for name in ("env", "suite", "top"))
    for repo in (env, parent, top):
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "commit", "--allow-empty", "-qm", "initial")
    git(parent, "submodule", "add", env.as_uri(), "env")
    git(parent, "commit", "-qam", "pin env")
    git(top, "submodule", "add", "--name", "pinned-suite", parent.as_uri(), "sw/suite")
    git(top, "submodule", "add", env.as_uri(), "unrelated")
    git(top, "commit", "-qam", "pin suite")
    for repo in (env, parent):
        git(repo, "commit", "--allow-empty", "-qm", "advance")
    git(tmp_path, "clone", "-q", str(top), "job")
    monkeypatch.chdir(tmp_path / "job")
    monkeypatch.setattr(ci.time, "sleep", lambda _: None)
    run = subprocess.run
    attempts = 0
    partial = Path(".git/modules/pinned-suite")
    path = Path("sw/suite")

    def interrupted(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        nonlocal attempts
        if "update" in cmd:
            attempts += 1
            assert not partial.exists()
            assert not path.exists() or not list(path.iterdir())
            assert cmd[:4] == ["timeout", "--kill-after=5s", "240s", "git"]
            assert cmd[cmd.index("--jobs") + 1] == "8"
            assert cmd[cmd.index("--depth") + 1] == "1"
            if attempts == 1:
                # Complete the parent clone, then interrupt the nested fetch.
                # Retry with the URL already registered in the real .git/config.
                run([arg for arg in cmd if arg != "--recursive"], check=True)
                assert (partial / "objects").is_dir() and (path / ".git").is_file()
                if error == "timeout":
                    return subprocess.CompletedProcess(cmd, 124, stderr="")
                return subprocess.CompletedProcess(cmd, 128, stderr=error)
            assert (
                git(Path.cwd(), "config", "submodule.pinned-suite.url")
                == parent.as_uri()
            )
        return run(cmd, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(ci.subprocess, "run", interrupted)
    ci.fetch_submodules([str(path)], recursive=True)
    assert attempts == 2 and not list(Path("unrelated").iterdir())
    for target, origin in ((path, parent), (path / "env", env)):
        assert git(target, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD^")
    with pytest.raises(ValueError, match="fresh"):
        ci.fetch_submodules([str(path)])
    git(path / "env", "fetch", "origin", "HEAD")
    git(path / "env", "checkout", "-q", "FETCH_HEAD")
    with pytest.raises(ValueError, match="mismatched"):
        ci.check_submodules([str(path)], recursive=True)
    git(path, "submodule", "deinit", "-f", "--", "env")
    with pytest.raises(ValueError, match="missing"):
        ci.check_submodules([str(path)], recursive=True)
    with pytest.raises(ValueError, match="pinned"):
        ci.fetch_submodules(["unknown"])
    assert attempts == 2
