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

from __future__ import annotations

from collections.abc import Callable
import errno
from functools import partial
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
from typing import Any
import urllib.error
import urllib.request
import zipfile

import pytest
import yaml  # type: ignore[import-untyped]

import ci_transfers as ci
from linux import debian_kernel
from net10g import synthesize

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("failure", "can_retry"),
    [
        ("timeout", True),
        ("HTTP 503", True),
        ("unexpected EOF", True),
        ("unrecognized transport problem", True),
        ("HTTP 403: API rate limit exceeded", True),
        ("HTTP 403: You have exceeded a secondary rate limit", True),
        (
            "gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.",
            False,
        ),
        ("no artifact matches", False),
        ("HTTP 403: Forbidden", False),
        ("HTTP 404: Not Found", False),
        ("write image: no space left on device", False),
        ("bad digest", False),
    ],
)
def test_image_retries_only_transport_in_fresh_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, can_retry: bool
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
        assert timeout == ci.IMAGE_DOWNLOAD_TIMEOUT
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
    if not can_retry:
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
    assert 12 * 60 - ci.IMAGE_DOWNLOAD_BUDGET >= 60


class _RetryClock:
    """Advance through stalled transfers and retry pauses without sleeping."""

    def __init__(self, wake_late: bool) -> None:
        self.now = 0
        self.wake_late = wake_late
        self.pauses: list[int] = []

    def monotonic(self) -> float:
        return float(self.now)

    def sleep(self, seconds: int) -> None:
        self.pauses.append(seconds)
        self.now += seconds + (1000 if self.wake_late else 0)


@pytest.mark.parametrize("wake_late", (False, True))
def test_staged_image_transfer_keeps_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake_late: bool
) -> None:
    """Spend only the remaining transfer time after the retry pauses."""
    clock = _RetryClock(wake_late)
    monkeypatch.setattr(ci, "time", clock)
    monkeypatch.setattr(ci, "IMAGE", tmp_path / "image")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    calls: list[tuple[int, int]] = []

    def stall(command: list[str], *, timeout: int, **kwargs: object) -> None:
        calls.append((clock.now, timeout))
        clock.now += timeout
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(ci.subprocess, "run", stall)
    with pytest.raises(TimeoutError if wake_late else subprocess.TimeoutExpired):
        ci.download_image("0" * 64)
    assert calls == ([(0, 210)] if wake_late else [(0, 210), (230, 210), (550, 100)])
    assert clock.pauses == ([20] if wake_late else [20, 110])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("wake_late", (False, True))
def test_submodule_transfer_keeps_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake_late: bool
) -> None:
    """Clip the follow-up Git timeout to the time left after the first stall."""
    clock = _RetryClock(wake_late)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ci, "time", clock)
    replies = iter(
        (
            ".git\n",
            "submodule.suite.path\nsuite\0",
            f"160000 commit {'0' * 40}\tsuite\n",
        )
    )
    monkeypatch.setattr(ci.subprocess, "check_output", lambda *a, **kw: next(replies))
    calls: list[tuple[int, int]] = []

    def stall(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if command[0] == "git":
            assert command[:3] == ["git", "diff", "--cached"]
            return subprocess.CompletedProcess(command, 0)
        seconds = int(command[2].removesuffix("s"))
        calls.append((clock.now, seconds))
        clock.now += seconds
        return subprocess.CompletedProcess(command, 124, stderr="")

    monkeypatch.setattr(ci.subprocess, "run", stall)
    with pytest.raises(TimeoutError if wake_late else subprocess.CalledProcessError):
        ci.fetch_submodules(["suite"])
    assert calls == ([(0, 240)] if wake_late else [(0, 240), (260, 25)])
    assert clock.pauses == [20]


@pytest.mark.parametrize(
    "diagnostic", ("HTTP 503", "too many 503 error responses", "invalid hook")
)
def test_hook_bootstrap_retries_only_transport(
    monkeypatch: pytest.MonkeyPatch, diagnostic: str
) -> None:
    """Set up hook environments without rerunning a lint failure."""
    calls = 0
    delays: list[int] = []

    def install(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        nonlocal calls
        calls += 1
        assert command == [
            "timeout",
            "--kill-after=5s",
            "240s",
            "pre-commit",
            "install-hooks",
        ]
        assert kwargs["stdout"] == subprocess.PIPE
        return subprocess.CompletedProcess(
            command, int(calls == 1), stdout=diagnostic if calls == 1 else "", stderr=""
        )

    monkeypatch.setattr(ci.subprocess, "run", install)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    if diagnostic == "invalid hook":
        with pytest.raises(subprocess.CalledProcessError):
            ci.install_hooks()
        assert calls == 1 and not delays
    else:
        ci.install_hooks()
        assert calls == 2 and delays == [ci.DELAYS[0]]


@pytest.mark.parametrize(
    "diagnostics",
    [
        pytest.param(
            (
                "net/http: TLS handshake timeout",
                'Get "https://example.invalid": EOF',
                "stream error: stream ID 3; INTERNAL_ERROR",
                "Client.Timeout exceeded while awaiting headers",
                "lookup example.invalid on 10.0.0.1:53: server misbehaving",
            ),
            id="go",
        ),
        pytest.param(
            (
                "fatal: Could not resolve host: github.com",
                "Failed to connect to github.com port 443",
                "GnuTLS recv error (-54)",
                "fatal: the remote end hung up unexpectedly",
                "OpenSSL SSL_connect: SSL_ERROR_SYSCALL",
            ),
            id="git",
        ),
        pytest.param(
            (
                "Max retries exceeded with url: /simple/ruff/",
                "HTTP error 503 while getting a wheel",
                "Read timed out.",
                "Connection broken: IncompleteRead",
                "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred",
            ),
            id="pip",
        ),
        pytest.param(
            (
                "npm error code ECONNRESET",
                "npm error code ETIMEDOUT",
                "npm error code EAI_AGAIN",
                "npm error code ECONNREFUSED",
                "npm error socket hang up",
            ),
            id="npm",
        ),
    ],
)
def test_transfer_retries_tool_diagnostics(
    monkeypatch: pytest.MonkeyPatch, diagnostics: tuple[str, ...]
) -> None:
    """Treat network diagnostics from hook installers as retryable."""
    delays: list[int] = []
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    command = ["pre-commit", "install-hooks"]
    messages = iter(diagnostics)

    def fail(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(cmd, 1, stderr=next(messages))

    monkeypatch.setattr(ci.subprocess, "run", fail)
    for message in diagnostics:
        assert not ci.transfer(command, 0), message
    assert delays == [ci.DELAYS[0]] * len(diagnostics)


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


def _make_zip_entry(
    name: str,
    payload: bytes,
    *,
    method: int = 0,
    flags: int = 0,
    comp_size: int | None = None,
    uncomp_size: int | None = None,
    extra: bytes = b"",
    trailing: bytes = b"",
) -> bytes:
    """Build a raw ZIP local file header + payload for non-seekable streaming tests."""
    encoded_name = name.encode("utf-8")
    comp = len(payload) if comp_size is None else comp_size
    uncomp = len(payload) if uncomp_size is None else uncomp_size
    header = ci.ZIP_LFH_STRUCT.pack(
        ci.ZIP_LFH_SIGNATURE,
        45 if comp == 0xFFFFFFFF or uncomp == 0xFFFFFFFF else 20,
        flags,
        method,
        0,
        0,
        0,
        comp,
        uncomp,
        len(encoded_name),
        len(extra),
    )
    return header + encoded_name + extra + payload + trailing


class _ShortReadStream:
    """Non-seekable binary stream yielding at most step bytes per read call."""

    def __init__(self, data: bytes, step: int = 3) -> None:
        self._data = data
        self._step = step
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        limit = self._step if size < 0 else min(size, self._step)
        end = min(len(self._data), self._pos + limit)
        chunk = self._data[self._pos : end]
        self._pos = end
        return chunk


class _FakePipeWriter:
    """In-memory stdin pipe for fake subprocesses, optionally raising BrokenPipeError."""

    def __init__(
        self,
        sink: bytearray,
        *,
        fail_after: int | None = None,
        fail_on_close: bool = False,
    ) -> None:
        self._sink = sink
        self._fail_after = fail_after
        self._fail_on_close = fail_on_close
        self.closed = False
        self.broken_pipe_raised = False

    def write(self, data: bytes) -> int:
        if self._fail_after is not None and len(self._sink) >= self._fail_after:
            self.broken_pipe_raised = True
            raise BrokenPipeError("simulated downstream pipe close")
        self._sink.extend(data)
        return len(data)

    def close(self) -> None:
        self.closed = True
        if self._fail_on_close:
            self._fail_on_close = False
            self.broken_pipe_raised = True
            raise BrokenPipeError("simulated close-time broken pipe")


class _FakeProcess:
    """Controllable stand-in for subprocess.Popen in pipeline tests."""

    def __init__(
        self,
        cmd: list[str],
        *,
        sink: bytearray | None = None,
        returncode: int = 0,
        fail_after: int | None = None,
        fail_on_close: bool = False,
        events: list[str],
    ) -> None:
        self.cmd = cmd
        self.returncode: int | None = None
        self._final_rc = returncode
        self._events = events
        self.stdin = (
            _FakePipeWriter(sink, fail_after=fail_after, fail_on_close=fail_on_close)
            if sink is not None
            else None
        )
        self.stdout = io.BytesIO(b"") if cmd[0] == "zstd" else None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.returncode = self._final_rc
        self._events.append(f"wait:{self.cmd[0]}")
        return self._final_rc

    def kill(self) -> None:
        self.returncode = -9
        self._events.append(f"kill:{self.cmd[0]}")


class _LocalHTTPServer:
    """Minimal raw-socket HTTP/1.1 test server with optional fragmented writes."""

    def __init__(
        self,
        handler: Any,
        *,
        chunk_size: int | None = None,
    ) -> None:
        self._handler = handler
        self._chunk_size = chunk_size
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port: int = self._sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.requests: list[tuple[str, dict[str, str]]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(5.0)
                raw = b""
                while b"\r\n\r\n" not in raw:
                    piece = conn.recv(4096)
                    if not piece:
                        break
                    raw += piece
                if b"\r\n\r\n" not in raw:
                    continue
                head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                lines = head.split("\r\n")
                parts = lines[0].split(" ", 2)
                path = parts[1] if len(parts) > 1 else "/"
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" in line:
                        key, value = line.split(":", 1)
                        headers[key.strip().lower()] = value.strip()
                self.requests.append((path, headers))
                status, reason, resp_headers, body = self._handler(path, headers)
                all_headers = {
                    "Connection": "close",
                    "Content-Length": str(len(body)),
                    **resp_headers,
                }
                response_head = (
                    f"HTTP/1.1 {status} {reason}\r\n"
                    + "".join(f"{k}: {v}\r\n" for k, v in all_headers.items())
                    + "\r\n"
                )
                try:
                    conn.sendall(response_head.encode("latin-1"))
                    if self._chunk_size is None:
                        if body:
                            conn.sendall(body)
                    else:
                        for offset in range(0, len(body), self._chunk_size):
                            conn.sendall(body[offset : offset + self._chunk_size])
                except (BrokenPipeError, ConnectionResetError):
                    # The loader may close after consuming the trusted payload.
                    continue

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=5.0)


def test_read_exact_handles_short_reads_and_eof() -> None:
    """read_exact loops across short reads and fails cleanly on premature EOF."""
    stream = _ShortReadStream(b"0123456789abcdefghijklmnopqrstuvwxyz", step=4)
    assert ci.read_exact(stream, 0) == b""  # type: ignore[arg-type]
    assert ci.read_exact(stream, 30) == b"0123456789abcdefghijklmnopqrst"  # type: ignore[arg-type]
    assert ci.read_exact(stream, 6) == b"uvwxyz"  # type: ignore[arg-type]
    with pytest.raises(EOFError, match="0 of 1 bytes"):
        ci.read_exact(stream, 1)  # type: ignore[arg-type]
    short = _ShortReadStream(b"abc", step=2)
    with pytest.raises(EOFError, match="3 of 5 bytes"):
        ci.read_exact(short, 5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="negative"):
        ci.read_exact(short, -1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("variant", "header_kwargs"),
    [
        ("standard", {"flags": 0}),
        (
            "data_descriptor",
            {
                "flags": 0x0008,
                "comp_size": 0,
                "uncomp_size": 0,
                "trailing": b"PK\x07\x08" + b"\x00" * 12,
            },
        ),
        (
            "zip64",
            {
                "flags": 0,
                "comp_size": 0xFFFFFFFF,
                "uncomp_size": 0xFFFFFFFF,
                "extra": struct.pack("<HHQQ", 0x0001, 16, 12345, 12345),
            },
        ),
    ],
)
def test_load_image_streams_through_redirect_and_strips_auth(
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    header_kwargs: dict[str, Any],
) -> None:
    """Stream STORE ZIPs across cross-host 302 redirects without leaking Authorization."""
    del variant
    payload = (b"zstd-stream-payload-" * 2048) + b"tail"
    digest = hashlib.sha256(payload).hexdigest()
    archive = _make_zip_entry("frost-dev.tar.zst", payload, **header_kwargs)

    def blob_handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        if "authorization" in headers or "proxy-authorization" in headers:
            return (400, "Bad Request", {}, b"unexpected auth header on blob host")
        if path != "/blob/frost-image.zip?sig=ok":
            return (404, "Not Found", {}, b"missing")
        return (200, "OK", {"Content-Type": "application/zip"}, archive)

    blob_server = _LocalHTTPServer(blob_handler, chunk_size=7)

    def api_handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        if headers.get("authorization") != "Bearer test-secret-token":
            return (401, "Unauthorized", {}, b"missing token")
        if path.startswith("/repos/org/repo/actions/runs/999/artifacts"):
            body = json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 10,
                            "name": "frost-docker-image",
                            "expired": True,
                            "archive_download_url": f"{api_server.base_url}/expired",
                        },
                        {
                            "id": 42,
                            "name": "frost-docker-image",
                            "expired": False,
                            "archive_download_url": (
                                f"{api_server.base_url}/repos/org/repo/actions/artifacts/42/zip"
                            ),
                        },
                    ]
                }
            ).encode("utf-8")
            return (200, "OK", {"Content-Type": "application/json"}, body)
        if path == "/repos/org/repo/actions/artifacts/42/zip":
            return (
                302,
                "Found",
                {"Location": f"{blob_server.base_url}/blob/frost-image.zip?sig=ok"},
                b"",
            )
        return (404, "Not Found", {}, b"not found")

    api_server = _LocalHTTPServer(api_handler)
    received = bytearray()
    events: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd == ["zstd", "-dc"] else None
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        assert cmd == ["docker", "image", "inspect", ci.IMAGE_TAG]
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    try:
        monkeypatch.setenv("GH_TOKEN", "test-secret-token")
        monkeypatch.setenv("GITHUB_API_URL", api_server.base_url)
        monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "999")
        monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(ci.subprocess, "run", fake_run)
        assert ci.load_image(digest, len(payload)) is True
    finally:
        api_server.close()
        blob_server.close()

    assert bytes(received) == payload
    assert len(api_server.requests) == 2
    assert all(
        hdrs.get("authorization") == "Bearer test-secret-token"
        for _, hdrs in api_server.requests
    )
    assert len(blob_server.requests) == 1
    assert "authorization" not in blob_server.requests[0][1]
    assert events == [
        "wait:zstd",
        "wait:docker",
        "docker image inspect frost-dev:latest",
    ]


@pytest.mark.parametrize(
    ("bad_kwargs", "match"),
    [
        ({"method": 8}, "compression method 8"),
        ({"name": "unexpected.tar.zst"}, "unexpected ZIP entry"),
        ({"flags": 0x0001}, "encrypted"),
        ({"comp_size": 123, "uncomp_size": 123}, "size mismatch"),
        ({"comp_size": 0xFFFFFFFF, "uncomp_size": 1}, "uncompressed size mismatch"),
        ({"comp_size": 1, "uncomp_size": 0xFFFFFFFF}, "compressed size mismatch"),
    ],
)
def test_parse_zip_store_header_rejects_invalid_entries(
    bad_kwargs: dict[str, Any], match: str
) -> None:
    """Reject non-STORE compression, wrong filenames, encryption, and size mismatches."""
    payload = b"compressed-data"
    name = str(bad_kwargs.pop("name", "frost-dev.tar.zst"))
    raw = _make_zip_entry(name, payload, **bad_kwargs)
    with pytest.raises(ValueError, match=match):
        ci.parse_zip_store_header(
            _ShortReadStream(raw, step=5),  # type: ignore[arg-type]
            expected_name="frost-dev.tar.zst",
            expected_bytes=len(payload),
        )
    with pytest.raises(ValueError, match="invalid ZIP local file header"):
        ci.parse_zip_store_header(
            _ShortReadStream(b"NOTAZIP!" + b"\x00" * 30, step=5),  # type: ignore[arg-type]
            expected_name="frost-dev.tar.zst",
            expected_bytes=len(payload),
        )


@pytest.mark.parametrize("pipe_fault", ["none", "write", "close"])
def test_load_image_digest_mismatch_cleans_up_image_and_fails_fast(
    monkeypatch: pytest.MonkeyPatch, pipe_fault: str
) -> None:
    """Digest mismatch waits on both subprocesses, runs docker rmi -f, and never retries."""
    payload = b"corrupted-docker-archive-bytes" * 16
    wrong_digest = "0" * 64
    archive = _make_zip_entry("frost-dev.tar.zst", payload)

    def handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        del headers
        if path.startswith("/repos/org/repo/actions/runs/77/artifacts"):
            body = json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 1,
                            "name": "frost-docker-image",
                            "expired": False,
                            "archive_download_url": f"{server.base_url}/download",
                        }
                    ]
                }
            ).encode("utf-8")
            return (200, "OK", {"Content-Type": "application/json"}, body)
        return (200, "OK", {"Content-Type": "application/zip"}, archive)

    server = _LocalHTTPServer(handler)
    events: list[str] = []
    delays: list[int] = []
    sink = bytearray()
    writers: list[_FakePipeWriter] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        if cmd == ["zstd", "-dc"]:
            proc = _FakeProcess(
                cmd,
                sink=sink,
                returncode=1 if pipe_fault != "none" else 0,
                fail_after=16 if pipe_fault == "write" else None,
                fail_on_close=pipe_fault == "close",
                events=events,
            )
            assert proc.stdin is not None
            writers.append(proc.stdin)
            return proc
        return _FakeProcess(cmd, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    try:
        monkeypatch.setenv("GH_TOKEN", "tok")
        monkeypatch.setenv("GITHUB_API_URL", server.base_url)
        monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "77")
        monkeypatch.setattr(ci, "STREAM_CHUNK_BYTES", 16)
        monkeypatch.setattr(ci.time, "sleep", delays.append)
        monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(ci.subprocess, "run", fake_run)
        with pytest.raises(ValueError, match="checksum differs"):
            ci.load_image(wrong_digest, len(payload))
    finally:
        server.close()

    assert delays == []
    assert len(writers) == 1
    assert writers[0].broken_pipe_raised is (pipe_fault != "none")
    assert events == ["wait:zstd", "wait:docker", "docker rmi -f frost-dev:latest"]


def test_load_image_retries_transient_503_and_rejects_non_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry transient HTTP 503 responses and fail fast on non-STORE compression."""
    payload = b"valid-zstd-payload"
    digest = hashlib.sha256(payload).hexdigest()
    good_archive = _make_zip_entry("frost-dev.tar.zst", payload)
    deflated_archive = _make_zip_entry("frost-dev.tar.zst", payload, method=8)
    calls = {"download": 0}
    archive_body = good_archive
    fail_503 = 2

    def handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        del headers
        if path.startswith("/repos/org/repo/actions/runs/55/artifacts"):
            body = json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 5,
                            "name": "frost-docker-image",
                            "expired": False,
                            "archive_download_url": f"{server.base_url}/zip",
                        }
                    ]
                }
            ).encode("utf-8")
            return (200, "OK", {"Content-Type": "application/json"}, body)
        calls["download"] += 1
        if calls["download"] <= fail_503:
            return (503, "Service Unavailable", {}, b"try again")
        return (200, "OK", {"Content-Type": "application/zip"}, archive_body)

    server = _LocalHTTPServer(handler)
    delays: list[int] = []
    events: list[str] = []
    received = bytearray()

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd == ["zstd", "-dc"] else None
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    try:
        monkeypatch.setenv("GH_TOKEN", "tok")
        monkeypatch.setenv("GITHUB_API_URL", server.base_url)
        monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "55")
        monkeypatch.setattr(ci.time, "sleep", delays.append)
        monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(ci.subprocess, "run", fake_run)
        assert ci.load_image(digest, len(payload)) is True
        assert delays == list(ci.DELAYS)
        assert bytes(received) == payload

        # Non-STORE compression must fail immediately with zero retries and no docker calls.
        delays.clear()
        events.clear()
        calls["download"] = 0
        fail_503 = 0
        archive_body = deflated_archive
        with pytest.raises(ValueError, match="compression method 8"):
            ci.load_image(digest, len(payload))
        assert delays == []
        assert events == []
    finally:
        server.close()


def test_load_image_fallback_only_for_missing_token_or_api_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handle fork-PR/missing-token fallback cleanly and verify load_local_image."""
    payload = b"local-fallback-payload"
    digest = hashlib.sha256(payload).hexdigest()

    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(ValueError, match="GH_TOKEN"):
        ci.load_image(digest, len(payload), allow_fallback=False)
    assert ci.load_image(digest, len(payload), allow_fallback=True) is False

    # GitHub API 403 triggers fallback when allowed, or raises PermissionError otherwise.
    def api_403(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        del path, headers
        return (403, "Forbidden", {}, b"Resource not accessible by integration")

    api_server = _LocalHTTPServer(api_403)
    try:
        monkeypatch.setenv("GH_TOKEN", "restricted-fork-token")
        monkeypatch.setenv("GITHUB_API_URL", api_server.base_url)
        monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "88")
        assert ci.load_image(digest, len(payload), allow_fallback=True) is False
        with pytest.raises(PermissionError, match="HTTP 403"):
            ci.load_image(digest, len(payload), allow_fallback=False)
    finally:
        api_server.close()

    # Cross-origin blob 403 must NOT silently trigger fallback.
    def blob_403(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        del path, headers
        return (403, "Forbidden", {}, b"expired sas")

    blob_server = _LocalHTTPServer(blob_403)

    def api_redirect(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        del headers
        if path.startswith("/repos/org/repo/actions/runs/88/artifacts"):
            body = json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 9,
                            "name": "frost-docker-image",
                            "expired": False,
                            "archive_download_url": f"{redirect_server.base_url}/zip",
                        }
                    ]
                }
            ).encode("utf-8")
            return (200, "OK", {"Content-Type": "application/json"}, body)
        return (302, "Found", {"Location": f"{blob_server.base_url}/blob"}, b"")

    redirect_server = _LocalHTTPServer(api_redirect)
    try:
        monkeypatch.setenv("GITHUB_API_URL", redirect_server.base_url)
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            ci.load_image(digest, len(payload), allow_fallback=True)
        assert exc_info.value.code == 403
    finally:
        redirect_server.close()
        blob_server.close()

    # Verify load_local_image validates size + SHA-256 and deletes the staged file.
    staged = tmp_path / "frost-dev.tar.zst"
    staged.write_bytes(payload)
    received = bytearray()
    events: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd == ["zstd", "-dc"] else None
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)
    ci.load_local_image(digest, len(payload), path=staged)
    assert bytes(received) == payload
    assert not staged.exists()

    staged.write_bytes(b"short")
    with pytest.raises(ValueError, match="size differs"):
        ci.load_local_image(digest, len(payload), path=staged)
    assert not staged.exists()


def test_load_image_truncated_stream_cleans_up_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-stream EOF cleans up any partial image, retries, and succeeds on recovery."""
    payload = b"complete-zstd-payload-" * 32
    digest = hashlib.sha256(payload).hexdigest()
    truncated = _make_zip_entry(
        "frost-dev.tar.zst",
        payload[:20],
        flags=0x0008,
        comp_size=0,
        uncomp_size=0,
    )
    complete = _make_zip_entry(
        "frost-dev.tar.zst",
        payload,
        flags=0x0008,
        comp_size=0,
        uncomp_size=0,
    )
    attempts = {"count": 0}

    def handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        del headers
        if path.startswith("/repos/org/repo/actions/runs/66/artifacts"):
            body = json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 6,
                            "name": "frost-docker-image",
                            "expired": False,
                            "archive_download_url": f"{server.base_url}/zip",
                        }
                    ]
                }
            ).encode("utf-8")
            return (200, "OK", {"Content-Type": "application/json"}, body)
        attempts["count"] += 1
        body = truncated if attempts["count"] == 1 else complete
        return (200, "OK", {"Content-Type": "application/zip"}, body)

    server = _LocalHTTPServer(handler)
    events: list[str] = []
    delays: list[int] = []
    received = bytearray()

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd == ["zstd", "-dc"] else None
        if sink is not None:
            sink.clear()
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    try:
        monkeypatch.setenv("GH_TOKEN", "tok")
        monkeypatch.setenv("GITHUB_API_URL", server.base_url)
        monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "66")
        monkeypatch.setattr(ci.time, "sleep", delays.append)
        monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(ci.subprocess, "run", fake_run)
        assert ci.load_image(digest, len(payload)) is True
    finally:
        server.close()

    assert attempts["count"] == 2
    assert delays == [ci.DELAYS[0]]
    assert bytes(received) == payload
    assert "docker rmi -f frost-dev:latest" in events
    assert events[-1] == "docker image inspect frost-dev:latest"


@pytest.mark.parametrize(
    ("zstd_rc", "docker_rc", "inspect_rc", "match"),
    [
        (1, 0, 0, "zstd rc=1"),
        (0, 1, 0, "docker load rc=1"),
        (0, 0, 1, "missing after load"),
    ],
)
def test_stream_and_load_rejects_subprocess_or_inspect_failure(
    monkeypatch: pytest.MonkeyPatch,
    zstd_rc: int,
    docker_rc: int,
    inspect_rc: int,
    match: str,
) -> None:
    """Any nonzero zstd, docker load, or inspect exit cleans up via docker rmi -f."""
    payload = b"verified-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    events: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        if cmd == ["zstd", "-dc"]:
            return _FakeProcess(
                cmd, sink=bytearray(), returncode=zstd_rc, events=events
            )
        return _FakeProcess(cmd, returncode=docker_rc, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, inspect_rc, stdout="", stderr="No such image"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match=match):
        ci._stream_and_load(
            _ShortReadStream(payload, step=4),  # type: ignore[arg-type]
            expected_bytes=len(payload),
            digest=digest,
        )
    assert events[-1] == "docker rmi -f frost-dev:latest"
    assert events[:2] == ["wait:zstd", "wait:docker"]


@pytest.mark.parametrize(
    ("fail_after", "fail_on_close"),
    [
        (0, False),
        (16, False),
        (None, True),
    ],
)
def test_stream_and_load_rejects_broken_pipe_even_with_zero_exits_and_valid_digest(
    monkeypatch: pytest.MonkeyPatch,
    fail_after: int | None,
    fail_on_close: bool,
) -> None:
    """Reject write-time and close-time pipe failures even on 0/0 exits and valid SHA-256."""
    payload = b"valid-matching-digest-bytes-" * 4
    digest = hashlib.sha256(payload).hexdigest()
    events: list[str] = []
    writers: list[_FakePipeWriter] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        if cmd == ["zstd", "-dc"]:
            proc = _FakeProcess(
                cmd,
                sink=bytearray(),
                returncode=0,
                fail_after=fail_after,
                fail_on_close=fail_on_close,
                events=events,
            )
            assert proc.stdin is not None
            writers.append(proc.stdin)
            return proc
        return _FakeProcess(cmd, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci, "STREAM_CHUNK_BYTES", 16)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="stream pipe failed"):
        ci._stream_and_load(
            _ShortReadStream(payload, step=16),  # type: ignore[arg-type]
            expected_bytes=len(payload),
            digest=digest,
        )
    assert len(writers) == 1 and writers[0].broken_pipe_raised is True
    assert events == ["wait:zstd", "wait:docker", "docker rmi -f frost-dev:latest"]


@pytest.mark.parametrize(
    "error_kind", ["timeout", "oserror", "etimedout", "econnreset"]
)
@pytest.mark.parametrize("one_shot", [False, True])
def test_inspect_exception_removes_image_and_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
    error_kind: str,
    one_shot: bool,
) -> None:
    """Every inspect exception (including ETIMEDOUT/ECONNRESET) cleans up without retry."""
    if error_kind == "timeout":
        inspect_error: Exception = subprocess.TimeoutExpired(
            ["docker", "image", "inspect", ci.IMAGE_TAG], 30
        )
    elif error_kind == "etimedout":
        inspect_error = OSError(errno.ETIMEDOUT, "inspect timed out", "docker")
    elif error_kind == "econnreset":
        inspect_error = OSError(errno.ECONNRESET, "inspect reset", "docker")
    else:
        inspect_error = OSError("docker inspect exec failed")

    payload = b"inspect-exception-payload"
    digest = hashlib.sha256(payload).hexdigest()
    archive = _make_zip_entry("frost-dev.tar.zst", payload)
    events: list[str] = []
    delays: list[int] = []
    list_calls = 0
    archive_calls = 0
    inspect_calls = 0

    def handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        nonlocal list_calls, archive_calls
        del headers
        if path.startswith("/repos/org/repo/actions/runs/91/artifacts"):
            list_calls += 1
            body = json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 91,
                            "name": "frost-docker-image",
                            "expired": False,
                            "archive_download_url": f"{server.base_url}/zip",
                        }
                    ]
                }
            ).encode("utf-8")
            return (200, "OK", {"Content-Type": "application/json"}, body)
        archive_calls += 1
        return (200, "OK", {"Content-Type": "application/zip"}, archive)

    server = _LocalHTTPServer(handler)

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = bytearray() if cmd == ["zstd", "-dc"] else None
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal inspect_calls
        del kwargs
        events.append(" ".join(cmd))
        if cmd[:3] == ["docker", "image", "inspect"]:
            inspect_calls += 1
            if not one_shot or inspect_calls == 1:
                raise inspect_error
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    try:
        monkeypatch.setenv("GH_TOKEN", "tok")
        monkeypatch.setenv("GITHUB_API_URL", server.base_url)
        monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
        monkeypatch.setenv("GITHUB_RUN_ID", "91")
        monkeypatch.setattr(ci.time, "sleep", delays.append)
        monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(ci.subprocess, "run", fake_run)
        with pytest.raises(type(inspect_error)) as exc_info:
            ci.load_image(digest, len(payload), allow_fallback=True)
    finally:
        server.close()

    assert exc_info.value is inspect_error

    assert list_calls == 1
    assert archive_calls == 1
    assert inspect_calls == 1
    assert delays == []
    assert events == [
        "wait:zstd",
        "wait:docker",
        "docker image inspect frost-dev:latest",
        "docker rmi -f frost-dev:latest",
    ]


class _RawBytesSocket:
    """In-memory socket-like wrapper feeding raw HTTP response bytes to HTTPResponse."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def makefile(self, mode: str) -> io.BytesIO:
        assert "r" in mode and "b" in mode
        return io.BytesIO(self._raw)


def _make_http_response(raw: bytes) -> http.client.HTTPResponse:
    """Parse raw HTTP/1.1 bytes into a real stdlib http.client.HTTPResponse."""
    response = http.client.HTTPResponse(_RawBytesSocket(raw))  # type: ignore[arg-type]
    response.begin()
    return response


@pytest.mark.parametrize(
    "truncation_mode", ["content_length", "chunked_list", "chunked_stream"]
)
def test_load_image_retries_http_incomplete_read(
    monkeypatch: pytest.MonkeyPatch, truncation_mode: str
) -> None:
    """Real http.client.IncompleteRead from Content-Length or chunked responses retries."""
    payload = b"complete-streamed-archive-body"
    digest = hashlib.sha256(payload).hexdigest()
    archive = _make_zip_entry("frost-dev.tar.zst", payload)
    list_json = json.dumps(
        {
            "artifacts": [
                {
                    "id": 3,
                    "name": "frost-docker-image",
                    "expired": False,
                    "archive_download_url": "https://api.example.test/zip",
                }
            ]
        }
    ).encode("utf-8")

    ok_list_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(list_json)}\r\n\r\n".encode("latin-1")
        + list_json
    )
    ok_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(archive)}\r\n\r\n".encode("latin-1")
        + archive
    )
    if truncation_mode == "content_length":
        first_responses = [
            b'HTTP/1.1 200 OK\r\nContent-Length: 30\r\n\r\n{"artifacts":',
        ]
    elif truncation_mode == "chunked_list":
        first_responses = [
            b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1e\r\n{"artifacts":',
        ]
    else:
        partial_zip = archive[: len(archive) - 10]
        first_responses = [
            ok_list_raw,
            (
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                + f"{len(archive):x}\r\n".encode("latin-1")
                + partial_zip
            ),
        ]
    queue = [*first_responses, ok_list_raw, ok_zip_raw]
    events: list[str] = []
    delays: list[int] = []
    received = bytearray()

    class _FakeOpener:
        def open(
            self, req: urllib.request.Request, timeout: int = 0
        ) -> http.client.HTTPResponse:
            del req, timeout
            return _make_http_response(queue.pop(0))

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd == ["zstd", "-dc"] else None
        if sink is not None:
            sink.clear()
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "33")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: _FakeOpener())
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    assert ci.load_image(digest, len(payload)) is True
    assert not queue
    assert delays == [ci.DELAYS[0]]
    assert bytes(received) == payload
    if truncation_mode == "chunked_stream":
        assert "docker rmi -f frost-dev:latest" in events
    assert events[-1] == "docker image inspect frost-dev:latest"


def _make_in_memory_artifact_opener(
    payload: bytes,
) -> tuple[Any, dict[str, int]]:
    """Build an in-memory opener returning valid artifact list and STORE ZIP responses."""
    archive = _make_zip_entry("frost-dev.tar.zst", payload)
    list_json = json.dumps(
        {
            "artifacts": [
                {
                    "id": 42,
                    "name": "frost-docker-image",
                    "expired": False,
                    "archive_download_url": "https://api.example.test/zip",
                }
            ]
        }
    ).encode("utf-8")
    ok_list_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(list_json)}\r\n\r\n".encode("latin-1")
        + list_json
    )
    ok_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(archive)}\r\n\r\n".encode("latin-1")
        + archive
    )
    counts = {"list": 0, "archive": 0}

    class _Opener:
        def open(
            self, req: urllib.request.Request, timeout: int = 0
        ) -> http.client.HTTPResponse:
            del timeout
            if "/artifacts?" in req.full_url:
                counts["list"] += 1
                return _make_http_response(ok_list_raw)
            counts["archive"] += 1
            return _make_http_response(ok_zip_raw)

    return _Opener(), counts


@pytest.mark.parametrize("checksum_matches", [False, True])
def test_load_image_checks_checksum_when_deadline_expires_on_close(
    monkeypatch: pytest.MonkeyPatch, checksum_matches: bool
) -> None:
    """A timeout at the end of an archive retries only if its checksum matches."""
    payload = b"complete image payload"
    digest = hashlib.sha256(payload).hexdigest() if checksum_matches else "0" * 64
    opener, requests = _make_in_memory_artifact_opener(payload)
    delays: list[int] = []
    events: list[str] = []

    class _DeadlineOnCancel:
        def __init__(self, _interval: float, expire: Callable[[], None]) -> None:
            self.expire = expire

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            # The watchdog ran after the last byte and before cancellation.
            self.expire()

        def join(self) -> None:
            pass

    def fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProcess:
        sink = bytearray() if cmd[0] == "zstd" else None
        return _FakeProcess(cmd, sink=sink, events=events)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci, "Timer", _DeadlineOnCancel)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    if checksum_matches:
        with pytest.raises(TimeoutError, match="stream timed out"):
            ci.load_image(digest, len(payload))
        assert delays == list(ci.DELAYS)
    else:
        with pytest.raises(ValueError, match="checksum differs"):
            ci.load_image(digest, len(payload))
        assert delays == []
    attempts = 1 + len(delays)
    assert requests == {"list": attempts, "archive": attempts}
    attempt_events = ["kill:zstd", "kill:docker", "docker rmi -f frost-dev:latest"]
    assert events == attempt_events * attempts


@pytest.mark.parametrize("target", ["zstd", "docker"])
@pytest.mark.parametrize("err_name", ["etimedout", "econnreset"])
@pytest.mark.parametrize("mode", ["persistent", "first_instance"])
def test_local_wait_faults_clean_up_both_children_and_never_retry(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    err_name: str,
    mode: str,
) -> None:
    """Normal + cleanup wait failures clean up both children, remove tag, and never retry."""
    code = errno.ETIMEDOUT if err_name == "etimedout" else errno.ECONNRESET
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    opener, counts = _make_in_memory_artifact_opener(payload)
    events: list[str] = []
    delays: list[int] = []
    instances = {"zstd": 0, "docker": 0}
    primary: list[OSError] = []

    class _FailingWaitProcess(_FakeProcess):
        def __init__(
            self,
            cmd: list[str],
            *,
            sink: bytearray | None = None,
            fail_waits: bool,
        ) -> None:
            super().__init__(cmd, sink=sink, returncode=0, events=events)
            self._fail_waits = fail_waits

        def wait(self, timeout: float | None = None) -> int:
            if self._fail_waits:
                events.append(f"wait:{self.cmd[0]}")
                err = OSError(code, f"injected wait error ({self.cmd[0]})")
                if not primary:
                    primary.append(err)
                raise err
            return super().wait(timeout=timeout)

        def kill(self) -> None:
            # Keep poll() returning None when waits fail so cleanup wait is exercised.
            if self._fail_waits:
                events.append(f"kill:{self.cmd[0]}")
                return
            super().kill()

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        role = "zstd" if cmd[0] == "zstd" else "docker"
        instances[role] += 1
        fail = role == target and (mode == "persistent" or instances[role] == 1)
        sink = bytearray() if role == "zstd" else None
        return _FailingWaitProcess(cmd, sink=sink, fail_waits=fail)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    with pytest.raises(OSError) as exc_info:
        ci.load_image(digest, len(payload), allow_fallback=True)

    assert len(primary) == 1
    assert exc_info.value is primary[0]
    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    if target == "zstd":
        assert events == [
            "wait:zstd",
            "kill:zstd",
            "wait:zstd",
            "kill:docker",
            "wait:docker",
            "docker rmi -f frost-dev:latest",
        ]
    else:
        assert events == [
            "wait:zstd",
            "wait:docker",
            "kill:docker",
            "wait:docker",
            "docker rmi -f frost-dev:latest",
        ]


@pytest.mark.parametrize("err_name", ["etimedout", "econnreset"])
@pytest.mark.parametrize("one_shot", [False, True])
def test_local_stdout_close_fault_cleans_up_and_never_retries(
    monkeypatch: pytest.MonkeyPatch, err_name: str, one_shot: bool
) -> None:
    """Fault on proc_zstd.stdout.close() cleans up both children, removes tag, and fails fast."""
    code = errno.ETIMEDOUT if err_name == "etimedout" else errno.ECONNRESET
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    opener, counts = _make_in_memory_artifact_opener(payload)
    events: list[str] = []
    delays: list[int] = []
    close_calls = 0
    primary: list[OSError] = []

    class _FailingStdout:
        def __init__(self) -> None:
            self._buf = io.BytesIO(b"")

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            self._buf.close()
            if not one_shot or close_calls == 1:
                err = OSError(code, "injected stdout close error")
                if not primary:
                    primary.append(err)
                raise err

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = bytearray() if cmd[0] == "zstd" else None
        proc = _FakeProcess(cmd, sink=sink, returncode=0, events=events)
        if cmd[0] == "zstd":
            proc.stdout = _FailingStdout()  # type: ignore[assignment]
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    with pytest.raises(OSError) as exc_info:
        ci.load_image(digest, len(payload), allow_fallback=True)

    assert len(primary) == 1
    assert exc_info.value is primary[0]
    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert events == [
        "kill:zstd",
        "wait:zstd",
        "kill:docker",
        "wait:docker",
        "docker rmi -f frost-dev:latest",
    ]


@pytest.mark.parametrize("err_name", ["etimedout", "econnreset"])
@pytest.mark.parametrize("one_shot", [False, True])
def test_local_non_epipe_stdin_close_preserves_original_exception(
    monkeypatch: pytest.MonkeyPatch, err_name: str, one_shot: bool
) -> None:
    """Non-EPIPE OSError on stdin.close() preserves exact exception object and cleans up."""
    code = errno.ETIMEDOUT if err_name == "etimedout" else errno.ECONNRESET
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    opener, counts = _make_in_memory_artifact_opener(payload)
    events: list[str] = []
    delays: list[int] = []
    close_calls = 0
    primary: list[OSError] = []

    class _NonEpipeCloseWriter(_FakePipeWriter):
        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            self.closed = True
            if not one_shot or close_calls == 1:
                err = OSError(code, "injected non-epipe stdin close error")
                if not primary:
                    primary.append(err)
                raise err

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = bytearray() if cmd[0] == "zstd" else None
        proc = _FakeProcess(cmd, sink=sink, returncode=0, events=events)
        if cmd[0] == "zstd":
            proc.stdin = _NonEpipeCloseWriter(bytearray())
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    with pytest.raises(OSError) as exc_info:
        ci.load_image(digest, len(payload), allow_fallback=True)

    assert len(primary) == 1
    assert exc_info.value is primary[0]
    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert events == ["wait:zstd", "wait:docker", "docker rmi -f frost-dev:latest"]


def test_docker_spawn_failure_survives_secondary_zstd_cleanup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secondary pipe/wait failures during partial-startup cleanup never mask spawn error."""
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    opener, counts = _make_in_memory_artifact_opener(payload)
    events: list[str] = []
    delays: list[int] = []
    spawn_error = OSError(errno.ETIMEDOUT, "docker load spawn failed")

    class _RaisingClose:
        def close(self) -> None:
            raise OSError(errno.ECONNRESET, "secondary pipe close error")

    class _RaisingCleanupZstd(_FakeProcess):
        def wait(self, timeout: float | None = None) -> int:
            del timeout
            events.append("wait:zstd")
            raise OSError(errno.ECONNRESET, "secondary zstd wait error")

        def kill(self) -> None:
            events.append("kill:zstd")

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        if cmd[0] == "docker":
            raise spawn_error
        proc = _RaisingCleanupZstd(cmd, sink=bytearray(), returncode=0, events=events)
        proc.stdin = _RaisingClose()  # type: ignore[assignment]
        proc.stdout = _RaisingClose()  # type: ignore[assignment]
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    with pytest.raises(OSError) as exc_info:
        ci.load_image(digest, len(payload), allow_fallback=True)

    assert exc_info.value is spawn_error
    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert events == ["kill:zstd", "wait:zstd"]


@pytest.mark.parametrize("target", ["zstd", "docker"])
@pytest.mark.parametrize("close_err_name", ["etimedout", "econnreset"])
@pytest.mark.parametrize("wait_err_kind", ["other_errno", "timeout"])
@pytest.mark.parametrize("match_digest", [True, False])
def test_paired_non_epipe_stdin_close_and_wait_fault_preserves_precedence(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    close_err_name: str,
    wait_err_kind: str,
    match_digest: bool,
) -> None:
    """Checksum or non-EPIPE stdin.close() survives a subsequent normal wait() fault."""
    close_code = errno.ETIMEDOUT if close_err_name == "etimedout" else errno.ECONNRESET
    other_code = errno.ECONNRESET if close_err_name == "etimedout" else errno.ETIMEDOUT
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest() if match_digest else "0" * 64
    opener, counts = _make_in_memory_artifact_opener(payload)
    events: list[str] = []
    delays: list[int] = []
    primary_close: list[OSError] = []

    class _OnceNonEpipeWriter(_FakePipeWriter):
        def __init__(self) -> None:
            super().__init__(bytearray())
            self._raised = False

        def close(self) -> None:
            self.closed = True
            if not self._raised:
                self._raised = True
                err = OSError(close_code, "injected stdin.close fault")
                primary_close.append(err)
                raise err

    class _FirstWaitFailProcess(_FakeProcess):
        def __init__(self, cmd: list[str], *, fail_first_wait: bool) -> None:
            super().__init__(
                cmd,
                sink=bytearray() if cmd[0] == "zstd" else None,
                returncode=0,
                events=events,
            )
            self._fail_first_wait = fail_first_wait

        def wait(self, timeout: float | None = None) -> int:
            if self._fail_first_wait:
                self._fail_first_wait = False
                events.append(f"wait:{self.cmd[0]}")
                if wait_err_kind == "timeout":
                    raise subprocess.TimeoutExpired(self.cmd, timeout or 30)
                raise OSError(other_code, f"injected wait fault ({self.cmd[0]})")
            return super().wait(timeout=timeout)

        def kill(self) -> None:
            # Leave returncode unset until cleanup wait() completes.
            events.append(f"kill:{self.cmd[0]}")

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        role = "zstd" if cmd[0] == "zstd" else "docker"
        proc = _FirstWaitFailProcess(cmd, fail_first_wait=(role == target))
        if role == "zstd":
            proc.stdin = _OnceNonEpipeWriter()
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    if match_digest:
        with pytest.raises(OSError) as exc_info:
            ci.load_image(digest, len(payload), allow_fallback=True)
        assert len(primary_close) == 1
        assert exc_info.value is primary_close[0]
    else:
        with pytest.raises(ValueError, match="checksum differs"):
            ci.load_image(digest, len(payload), allow_fallback=True)
        assert len(primary_close) == 1

    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert not any(ev.startswith("docker image inspect") for ev in events)
    if target == "zstd":
        assert events == [
            "wait:zstd",
            "kill:zstd",
            "wait:zstd",
            "kill:docker",
            "wait:docker",
            "docker rmi -f frost-dev:latest",
        ]
    else:
        assert events == [
            "wait:zstd",
            "wait:docker",
            "kill:docker",
            "wait:docker",
            "docker rmi -f frost-dev:latest",
        ]


@pytest.mark.parametrize("pipe_site", ["write", "close"])
@pytest.mark.parametrize("target", ["zstd", "docker"])
@pytest.mark.parametrize("wait_err_kind", ["etimedout", "econnreset", "timeout"])
@pytest.mark.parametrize("match_digest", [True, False])
def test_paired_broken_pipe_and_wait_fault_preserves_precedence(
    monkeypatch: pytest.MonkeyPatch,
    pipe_site: str,
    target: str,
    wait_err_kind: str,
    match_digest: bool,
) -> None:
    """Checksum or BrokenPipeError diagnostic survives a subsequent normal wait() fault."""
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest() if match_digest else "0" * 64
    opener, counts = _make_in_memory_artifact_opener(payload)
    events: list[str] = []
    delays: list[int] = []
    primary_pipe: list[BrokenPipeError] = []

    class _TrackingPipeWriter(_FakePipeWriter):
        def write(self, data: bytes) -> int:
            try:
                return super().write(data)
            except BrokenPipeError as exc:
                primary_pipe.append(exc)
                raise

        def close(self) -> None:
            try:
                super().close()
            except BrokenPipeError as exc:
                primary_pipe.append(exc)
                raise

    class _FirstWaitFailProcess(_FakeProcess):
        def __init__(self, cmd: list[str], *, fail_first_wait: bool) -> None:
            super().__init__(
                cmd,
                sink=bytearray() if cmd[0] == "zstd" else None,
                returncode=0,
                events=events,
            )
            self._fail_first_wait = fail_first_wait

        def wait(self, timeout: float | None = None) -> int:
            if self._fail_first_wait:
                self._fail_first_wait = False
                events.append(f"wait:{self.cmd[0]}")
                if wait_err_kind == "timeout":
                    raise subprocess.TimeoutExpired(self.cmd, timeout or 30)
                code = (
                    errno.ETIMEDOUT
                    if wait_err_kind == "etimedout"
                    else errno.ECONNRESET
                )
                raise OSError(code, f"injected wait fault ({self.cmd[0]})")
            return super().wait(timeout=timeout)

        def kill(self) -> None:
            events.append(f"kill:{self.cmd[0]}")

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        role = "zstd" if cmd[0] == "zstd" else "docker"
        proc = _FirstWaitFailProcess(cmd, fail_first_wait=(role == target))
        if role == "zstd":
            proc.stdin = _TrackingPipeWriter(
                bytearray(),
                fail_after=0 if pipe_site == "write" else None,
                fail_on_close=pipe_site == "close",
            )
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    if match_digest:
        with pytest.raises(RuntimeError, match="stream pipe failed") as exc_info:
            ci.load_image(digest, len(payload), allow_fallback=True)
        assert len(primary_pipe) == 1
        assert exc_info.value.__cause__ is primary_pipe[0]
    else:
        with pytest.raises(ValueError, match="checksum differs"):
            ci.load_image(digest, len(payload), allow_fallback=True)
        assert len(primary_pipe) == 1

    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert not any(ev.startswith("docker image inspect") for ev in events)
    if target == "zstd":
        assert events == [
            "wait:zstd",
            "kill:zstd",
            "wait:zstd",
            "kill:docker",
            "wait:docker",
            "docker rmi -f frost-dev:latest",
        ]
    else:
        assert events == [
            "wait:zstd",
            "wait:docker",
            "kill:docker",
            "wait:docker",
            "docker rmi -f frost-dev:latest",
        ]


def test_hash_init_failure_spawns_no_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failing hashlib.sha256() before Popen spawns zero children and runs no cleanup."""
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    spawned: list[list[str]] = []

    def fail_sha256() -> Any:
        raise ValueError("hash setup failed")

    monkeypatch.setattr(ci.hashlib, "sha256", fail_sha256)
    monkeypatch.setattr(ci.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))
    with pytest.raises(ValueError, match="hash setup failed"):
        ci._stream_and_load(
            _ShortReadStream(payload, step=2),  # type: ignore[arg-type]
            expected_bytes=len(payload),
            digest=digest,
        )
    assert spawned == []


@pytest.mark.parametrize("err_name", ["value_error", "etimedout", "econnreset"])
@pytest.mark.parametrize("one_shot", [False, True])
def test_load_image_hash_init_errno_fails_fast_with_zero_spawns(
    monkeypatch: pytest.MonkeyPatch,
    err_name: str,
    one_shot: bool,
) -> None:
    """Hash-setup faults in load_image never spawn children or enter HTTP retries."""
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    opener, counts = _make_in_memory_artifact_opener(payload)
    real_sha256 = hashlib.sha256
    spawned: list[list[str]] = []
    events: list[str] = []
    delays: list[int] = []
    injected: list[Exception] = []

    def fake_sha256(*args: Any, **kwargs: Any) -> Any:
        if not one_shot or not injected:
            if err_name == "value_error":
                err: Exception = ValueError("hash setup failed")
            elif err_name == "etimedout":
                err = OSError(errno.ETIMEDOUT, "hash init timed out")
            else:
                err = OSError(errno.ECONNRESET, "hash init reset")
            injected.append(err)
            raise err
        return real_sha256(*args, **kwargs)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.hashlib, "sha256", fake_sha256)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    with pytest.raises((ValueError, OSError)) as exc_info:
        ci.load_image(digest, len(payload), allow_fallback=True)
    assert len(injected) == 1
    assert exc_info.value is injected[0]
    assert spawned == []
    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert events == []


@pytest.mark.parametrize("api_error", ["invalid_json", "http_404"])
def test_api_close_fault_preserves_the_primary_error(
    monkeypatch: pytest.MonkeyPatch, api_error: str
) -> None:
    """List decoding and HTTP errors take precedence over response close faults."""
    delays: list[int] = []
    closed: list[str] = []
    url = "https://api.example.test/repos/org/repo/actions/runs/42/artifacts"

    class BadList:
        def read(self) -> bytes:
            return b"{invalid JSON"

        def close(self) -> None:
            closed.append("list")
            raise ConnectionResetError(errno.ECONNRESET, "list close failed")

    def close_missing() -> None:
        closed.append("404")
        raise OSError(errno.EIO, "HTTP error close failed")

    missing = urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
    monkeypatch.setattr(missing, "close", close_missing)

    class Opener:
        def open(self, request: urllib.request.Request, timeout: int) -> BadList:
            assert request.full_url.startswith(url + "?")
            if api_error == "http_404":
                raise missing
            return BadList()

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("image load started after a failed artifact list request")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", Opener)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", unexpected)
    if api_error == "http_404":
        with pytest.raises(urllib.error.HTTPError) as error:
            ci.load_image("1" * 64, 2, allow_fallback=True)
        assert error.value is missing
        assert closed == ["404"]
    else:
        with pytest.raises(json.JSONDecodeError):
            ci.load_image("1" * 64, 2, allow_fallback=True)
        assert closed == ["list"]
    assert delays == []


@pytest.mark.parametrize("close_err_name", ["econnreset", "etimedout", "eio"])
@pytest.mark.parametrize(
    "primary_kind",
    [
        "wait_zstd",
        "wait_docker",
        "wrong_digest",
        "epipe_write",
        "epipe_close",
        "stdin_close",
        "inspect",
        "clean_success",
    ],
)
def test_archive_response_close_fault_preserves_primary_and_never_retries(
    monkeypatch: pytest.MonkeyPatch,
    close_err_name: str,
    primary_kind: str,
) -> None:
    """Archive response close faults neither mask primary errors nor trigger retries."""
    if close_err_name == "econnreset":
        close_code = errno.ECONNRESET
    elif close_err_name == "etimedout":
        close_code = errno.ETIMEDOUT
    else:
        close_code = errno.EIO

    good_payload = b"OK"
    digest = hashlib.sha256(good_payload).hexdigest()
    first_payload = b"NO" if primary_kind == "wrong_digest" else good_payload
    trailing = b"PK\x01\x02" + b"\x00" * 42 + b"PK\x05\x06" + b"\x00" * 18
    first_zip = _make_zip_entry("frost-dev.tar.zst", first_payload, trailing=trailing)
    good_zip = _make_zip_entry("frost-dev.tar.zst", good_payload, trailing=trailing)
    list_json = json.dumps(
        {
            "artifacts": [
                {
                    "id": 42,
                    "name": "frost-docker-image",
                    "expired": False,
                    "archive_download_url": "https://api.example.test/zip",
                }
            ]
        }
    ).encode("utf-8")
    ok_list_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(list_json)}\r\n\r\n".encode("latin-1")
        + list_json
    )
    first_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(first_zip)}\r\n\r\n".encode("latin-1")
        + first_zip
    )
    good_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(good_zip)}\r\n\r\n".encode("latin-1")
        + good_zip
    )

    counts = {"list": 0, "archive": 0}
    events: list[str] = []
    delays: list[int] = []
    close_errors: list[OSError] = []
    primary_errors: list[Exception] = []
    primary_pipes: list[BrokenPipeError] = []

    class _Opener:
        def open(
            self, req: urllib.request.Request, timeout: int = 0
        ) -> http.client.HTTPResponse:
            del timeout
            if "/artifacts?" in req.full_url:
                counts["list"] += 1
                return _make_http_response(ok_list_raw)
            counts["archive"] += 1
            if counts["archive"] == 1:
                resp = _make_http_response(first_zip_raw)
                orig_close = resp.close
                faulted = False

                def failing_close() -> None:
                    nonlocal faulted
                    orig_close()
                    if not faulted:
                        faulted = True
                        err = OSError(
                            close_code, "injected archive response close fault"
                        )
                        close_errors.append(err)
                        raise err

                resp.close = failing_close  # type: ignore[method-assign]
                return resp
            return _make_http_response(good_zip_raw)

    class _FaultWriter(_FakePipeWriter):
        def __init__(self) -> None:
            super().__init__(
                bytearray(),
                fail_after=0 if primary_kind == "epipe_write" else None,
                fail_on_close=primary_kind == "epipe_close",
            )
            self._stdin_faulted = False

        def write(self, data: bytes) -> int:
            try:
                return super().write(data)
            except BrokenPipeError as exc:
                primary_pipes.append(exc)
                raise

        def close(self) -> None:
            if primary_kind == "stdin_close" and not self._stdin_faulted:
                self.closed = True
                self._stdin_faulted = True
                err = OSError(errno.ECONNRESET, "injected stdin.close fault")
                primary_errors.append(err)
                raise err
            try:
                super().close()
            except BrokenPipeError as exc:
                primary_pipes.append(exc)
                raise

    class _FaultWaitProcess(_FakeProcess):
        def __init__(self, cmd: list[str], *, fail_first_wait: bool) -> None:
            super().__init__(
                cmd,
                sink=bytearray() if cmd[0] == "zstd" else None,
                returncode=0,
                events=events,
            )
            self._fail_first_wait = fail_first_wait

        def wait(self, timeout: float | None = None) -> int:
            if self._fail_first_wait:
                self._fail_first_wait = False
                events.append(f"wait:{self.cmd[0]}")
                err = subprocess.TimeoutExpired(self.cmd, timeout or 30)
                primary_errors.append(err)
                raise err
            return super().wait(timeout=timeout)

        def kill(self) -> None:
            events.append(f"kill:{self.cmd[0]}")

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        role = "zstd" if cmd[0] == "zstd" else "docker"
        fail_first = counts["archive"] == 1 and (
            (primary_kind == "wait_zstd" and role == "zstd")
            or (primary_kind == "wait_docker" and role == "docker")
        )
        proc = _FaultWaitProcess(cmd, fail_first_wait=fail_first)
        if role == "zstd" and counts["archive"] == 1:
            proc.stdin = _FaultWriter()
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        if (
            primary_kind == "inspect"
            and counts["archive"] == 1
            and cmd[:3] == ["docker", "image", "inspect"]
        ):
            err = OSError(errno.ETIMEDOUT, "injected inspect fault", "docker")
            primary_errors.append(err)
            raise err
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: _Opener())
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    if primary_kind in ("wait_zstd", "wait_docker"):
        with pytest.raises(subprocess.TimeoutExpired) as wait_exc:
            ci.load_image(digest, len(good_payload), allow_fallback=True)
        assert wait_exc.value is primary_errors[0]
    elif primary_kind == "wrong_digest":
        with pytest.raises(ValueError, match="checksum differs"):
            ci.load_image(digest, len(good_payload), allow_fallback=True)
    elif primary_kind in ("epipe_write", "epipe_close"):
        with pytest.raises(RuntimeError, match="stream pipe failed") as pipe_exc:
            ci.load_image(digest, len(good_payload), allow_fallback=True)
        assert pipe_exc.value.__cause__ is primary_pipes[0]
    elif primary_kind in ("stdin_close", "inspect"):
        with pytest.raises(OSError) as local_exc:
            ci.load_image(digest, len(good_payload), allow_fallback=True)
        assert local_exc.value is primary_errors[0]
    else:
        with pytest.raises(OSError) as close_exc:
            ci.load_image(digest, len(good_payload), allow_fallback=True)
        assert close_exc.value is close_errors[0]

    assert len(close_errors) == 1
    assert counts == {"list": 1, "archive": 1}
    assert delays == []
    assert events.count("docker rmi -f frost-dev:latest") == 1
    if primary_kind == "clean_success":
        assert events == [
            "wait:zstd",
            "wait:docker",
            "docker image inspect frost-dev:latest",
            "docker rmi -f frost-dev:latest",
        ]
    elif primary_kind == "inspect":
        assert events == [
            "wait:zstd",
            "wait:docker",
            "docker image inspect frost-dev:latest",
            "docker rmi -f frost-dev:latest",
        ]
    else:
        assert not any(ev.startswith("docker image inspect") for ev in events)


@pytest.mark.parametrize(
    "primary_kind",
    [
        "wrong_digest",
        "epipe_write",
        "epipe_close",
        "stdin_close",
        "wait_zstd",
        "wait_docker",
        "clean_success",
    ],
)
def test_load_local_image_unlink_eacces_preserves_primary_and_removes_on_clean_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    primary_kind: str,
) -> None:
    """EACCES on staged-file unlink preserves prior errors and removes tag on clean load."""
    good_payload = b"OK"
    digest = hashlib.sha256(good_payload).hexdigest()
    file_payload = b"NO" if primary_kind == "wrong_digest" else good_payload
    readonly_dir = tmp_path / "ro_stage"
    readonly_dir.mkdir()
    archive = readonly_dir / "frost-dev.tar.zst"
    archive.write_bytes(file_payload)

    events: list[str] = []
    primary_errors: list[Exception] = []
    primary_pipes: list[BrokenPipeError] = []

    class _FaultWriter(_FakePipeWriter):
        def __init__(self) -> None:
            super().__init__(
                bytearray(),
                fail_after=0 if primary_kind == "epipe_write" else None,
                fail_on_close=primary_kind == "epipe_close",
            )
            self._stdin_faulted = False

        def write(self, data: bytes) -> int:
            try:
                return super().write(data)
            except BrokenPipeError as exc:
                primary_pipes.append(exc)
                raise

        def close(self) -> None:
            if primary_kind == "stdin_close" and not self._stdin_faulted:
                self.closed = True
                self._stdin_faulted = True
                err = OSError(errno.ECONNRESET, "injected local stdin.close fault")
                primary_errors.append(err)
                raise err
            try:
                super().close()
            except BrokenPipeError as exc:
                primary_pipes.append(exc)
                raise

    class _FaultWaitProcess(_FakeProcess):
        def __init__(self, cmd: list[str], *, fail_first_wait: bool) -> None:
            super().__init__(
                cmd,
                sink=bytearray() if cmd[0] == "zstd" else None,
                returncode=0,
                events=events,
            )
            self._fail_first_wait = fail_first_wait

        def wait(self, timeout: float | None = None) -> int:
            if self._fail_first_wait:
                self._fail_first_wait = False
                events.append(f"wait:{self.cmd[0]}")
                err = subprocess.TimeoutExpired(self.cmd, timeout or 30)
                primary_errors.append(err)
                raise err
            return super().wait(timeout=timeout)

        def kill(self) -> None:
            events.append(f"kill:{self.cmd[0]}")

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        role = "zstd" if cmd[0] == "zstd" else "docker"
        fail_first = (primary_kind == "wait_zstd" and role == "zstd") or (
            primary_kind == "wait_docker" and role == "docker"
        )
        proc = _FaultWaitProcess(cmd, fail_first_wait=fail_first)
        if role == "zstd":
            proc.stdin = _FaultWriter()
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    use_real_chmod = ci.os.geteuid() != 0
    if use_real_chmod:
        readonly_dir.chmod(0o555)
    else:

        def fail_unlink(self: Path, missing_ok: bool = False) -> None:
            del self, missing_ok
            raise PermissionError(errno.EACCES, "Permission denied", str(archive))

        monkeypatch.setattr(Path, "unlink", fail_unlink)

    try:
        if primary_kind == "wrong_digest":
            with pytest.raises(ValueError, match="checksum differs"):
                ci.load_local_image(digest, len(good_payload), path=archive)
        elif primary_kind in ("epipe_write", "epipe_close"):
            with pytest.raises(RuntimeError, match="stream pipe failed") as pipe_exc:
                ci.load_local_image(digest, len(good_payload), path=archive)
            assert pipe_exc.value.__cause__ is primary_pipes[0]
        elif primary_kind == "stdin_close":
            with pytest.raises(OSError) as close_exc:
                ci.load_local_image(digest, len(good_payload), path=archive)
            assert close_exc.value is primary_errors[0]
        elif primary_kind in ("wait_zstd", "wait_docker"):
            with pytest.raises(subprocess.TimeoutExpired) as wait_exc:
                ci.load_local_image(digest, len(good_payload), path=archive)
            assert wait_exc.value is primary_errors[0]
        else:
            with pytest.raises(PermissionError) as unlink_exc:
                ci.load_local_image(digest, len(good_payload), path=archive)
            assert unlink_exc.value.errno == errno.EACCES
        assert archive.exists()
    finally:
        if use_real_chmod:
            readonly_dir.chmod(0o755)

    assert events.count("docker rmi -f frost-dev:latest") == 1
    if primary_kind == "clean_success":
        assert events == [
            "wait:zstd",
            "wait:docker",
            "docker image inspect frost-dev:latest",
            "docker rmi -f frost-dev:latest",
        ]
    else:
        assert not any(ev.startswith("docker image inspect") for ev in events)


@pytest.mark.parametrize("primary_kind", ["wrong_digest", "clean_success"])
def test_load_local_image_stream_close_fault_still_unlinks_and_preserves_primary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    primary_kind: str,
) -> None:
    """A failing local stream.close() still unlinks the archive and respects cleanup."""
    good_payload = b"OK"
    digest = hashlib.sha256(good_payload).hexdigest()
    archive = tmp_path / "frost-dev.tar.zst"
    archive.write_bytes(b"NO" if primary_kind == "wrong_digest" else good_payload)
    events: list[str] = []
    close_errors: list[OSError] = []
    real_open = Path.open

    class _CloseFailFile:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def read(self, size: int = -1) -> bytes:
            data: bytes = self._inner.read(size)
            return data

        def close(self) -> None:
            self._inner.close()
            err = OSError(errno.EIO, "injected local file close fault")
            close_errors.append(err)
            raise err

    def fake_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        fh = real_open(self, mode, *args, **kwargs)
        if self == archive and mode == "rb":
            return _CloseFailFile(fh)
        return fh

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = bytearray() if cmd[0] == "zstd" else None
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(Path, "open", fake_open)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    if primary_kind == "wrong_digest":
        with pytest.raises(ValueError, match="checksum differs"):
            ci.load_local_image(digest, len(good_payload), path=archive)
    else:
        with pytest.raises(OSError) as exc_info:
            ci.load_local_image(digest, len(good_payload), path=archive)
        assert exc_info.value is close_errors[0]

    assert len(close_errors) == 1
    assert not archive.exists()
    assert events.count("docker rmi -f frost-dev:latest") == 1


def test_write_epipe_followed_by_fixed_length_eof_retries_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial-write BrokenPipeError followed by genuine HTTP EOF retries and succeeds."""
    payload = b"OK"
    digest = hashlib.sha256(payload).hexdigest()
    full_zip = _make_zip_entry("frost-dev.tar.zst", payload)
    truncated_zip = full_zip[:-1]
    list_json = json.dumps(
        {
            "artifacts": [
                {
                    "id": 42,
                    "name": "frost-docker-image",
                    "expired": False,
                    "archive_download_url": "https://api.example.test/zip",
                }
            ]
        }
    ).encode("utf-8")
    ok_list_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(list_json)}\r\n\r\n".encode("latin-1")
        + list_json
    )
    trunc_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(full_zip)}\r\n\r\n".encode("latin-1")
        + truncated_zip
    )
    full_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(full_zip)}\r\n\r\n".encode("latin-1")
        + full_zip
    )

    counts = {"list": 0, "archive": 0}
    events: list[str] = []
    delays: list[int] = []
    received = bytearray()
    epipe_seen: list[bool] = []

    class _Opener:
        def open(
            self, req: urllib.request.Request, timeout: int = 0
        ) -> http.client.HTTPResponse:
            del timeout
            if "/artifacts?" in req.full_url:
                counts["list"] += 1
                return _make_http_response(ok_list_raw)
            counts["archive"] += 1
            return _make_http_response(
                trunc_zip_raw if counts["archive"] == 1 else full_zip_raw
            )

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        if cmd[0] == "zstd":
            received.clear()
            proc = _FakeProcess(
                cmd,
                sink=received,
                returncode=0,
                fail_after=0 if counts["archive"] == 1 else None,
                events=events,
            )
            if counts["archive"] == 1:
                assert proc.stdin is not None
                orig_write = proc.stdin.write

                def tracking_write(data: bytes) -> int:
                    try:
                        return orig_write(data)
                    except BrokenPipeError:
                        epipe_seen.append(True)
                        raise

                proc.stdin.write = tracking_write  # type: ignore[method-assign]
            return proc
        return _FakeProcess(cmd, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(ci, "STREAM_CHUNK_BYTES", 1)
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: _Opener())
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    assert ci.load_image(digest, len(payload), allow_fallback=True) is True
    assert epipe_seen == [True]
    assert counts == {"list": 2, "archive": 2}
    assert delays == [ci.DELAYS[0]]
    assert events.count("docker rmi -f frost-dev:latest") == 1
    assert events[-1] == "docker image inspect frost-dev:latest"
    assert bytes(received) == payload


def test_ci_workflow_load_image_jobs_grant_actions_read() -> None:
    """Every job in .github/workflows/ci.yml invoking load-image grants actions:read."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    load_jobs: list[str] = []
    for name, job in workflow["jobs"].items():
        steps = [
            step
            for step in job.get("steps", [])
            if step.get("uses") == "./.github/actions/load-image"
        ]
        if not steps:
            continue
        assert len(steps) == 1, name
        perms = job.get("permissions") or {}
        assert perms.get("actions") == "read", (
            f"ci.yml job {name!r} invokes ./.github/actions/load-image "
            "without permissions.actions: read"
        )
        assert perms.get("contents") == "read", name
        assert steps[0].get("with") == {
            "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
            "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
        }, name
        assert steps[0]["timeout-minutes"] == 30, name
        # Two exhausted streams and their pauses fit with room for a retry.
        assert steps[0]["timeout-minutes"] * 60 > 2 * ci.IMAGE_TIMEOUT + sum(ci.DELAYS)
        load_jobs.append(name)
    assert len(load_jobs) >= 27


def test_streaming_image_preserves_short_job_work_budgets() -> None:
    """Preserve the time these jobs had for other work before image setup grew."""
    from ci_verilator import (
        EXTENDED_COCOTB_SHARDS,
        extended_job_matrix,
        toggle_job_minutes,
    )

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    old_setup, new_setup = 12, 30
    old_fixed_limits = {
        "test-net10g": 35,
        "test-testrig-vector": 80,
        "coverage-report": 30,
        "test-slang-frontend": 15,
        "test-aplic-msi-mutations": 60,
        "test-native": 45,
        "test-demo-image": 40,
        "build-frost-linux-mmu": 60,
        "linux-boot-qemu-mmu": 22,
    }
    for name, old_limit in old_fixed_limits.items():
        assert jobs[name]["timeout-minutes"] - new_setup >= old_limit - old_setup, name
    for name, old_limit in (
        ("test-riscv-benchmarks", 70),
        ("test-service-captures", 75),
    ):
        job = jobs[name]
        assert job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
        for row in job["strategy"]["matrix"]["include"]:
            assert row["timeout_minutes"] - new_setup >= old_limit - old_setup, row
    assert (
        jobs["test-cocotb-extended"]["timeout-minutes"]
        == "${{ matrix.timeout_minutes }}"
    )
    for row in extended_job_matrix()["include"]:
        original, _ = EXTENDED_COCOTB_SHARDS[row["shard"]]
        if original <= 90:
            assert row["timeout_minutes"] - new_setup >= original - old_setup, row
    assert toggle_job_minutes(0) - new_setup >= 45 - old_setup
    assert toggle_job_minutes(360 * 60) == 360


@pytest.mark.parametrize(
    ("custom_timeout", "expected_finish"),
    [
        (None, 180.0),
        (210, 180.0),
        (10, 10.0),
    ],
)
def test_stream_and_load_finish_budget_after_deadline_elapsed(
    monkeypatch: pytest.MonkeyPatch,
    custom_timeout: int | None,
    expected_finish: float,
) -> None:
    """Both zstd and docker load receive the finish budget when EOF passes deadline."""
    assert ci.IMAGE_TIMEOUT == 600
    assert ci.DOCKER_LOAD_FINISH_TIMEOUT == 180.0
    effective_timeout = ci.IMAGE_TIMEOUT if custom_timeout is None else custom_timeout
    payload = b"streamed-archive-chunk-" * 4
    digest = hashlib.sha256(payload).hexdigest()
    now = [1000.0]
    wait_timeouts: list[tuple[str, float | None]] = []
    events: list[str] = []

    class _SlowFinalChunkStream:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        def read(self, size: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            half = max(1, len(self._data) // 2)
            limit = half if size < 0 else min(size, half)
            end = min(len(self._data), self._pos + limit)
            chunk = self._data[self._pos : end]
            self._pos = end
            if self._pos >= len(self._data):
                # Cross the stream deadline on the final chunk read.
                now[0] += float(effective_timeout) + 5.0
            return chunk

    class _RecordingWaitProcess(_FakeProcess):
        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts.append((self.cmd[0], timeout))
            if self.cmd[0] == "zstd":
                now[0] += 15.0
            return super().wait(timeout=timeout)

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = bytearray() if cmd[0] == "zstd" else None
        return _RecordingWaitProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ci.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    kwargs: dict[str, Any] = {"expected_bytes": len(payload), "digest": digest}
    if custom_timeout is not None:
        kwargs["timeout"] = custom_timeout
    ci._stream_and_load(_SlowFinalChunkStream(payload), **kwargs)  # type: ignore[arg-type]

    assert len(wait_timeouts) == 2
    assert wait_timeouts[0][0] == "zstd"
    assert wait_timeouts[0][1] == pytest.approx(expected_finish)
    assert wait_timeouts[1][0] == "docker"
    assert wait_timeouts[1][1] == pytest.approx(expected_finish)
    assert events == [
        "wait:zstd",
        "wait:docker",
        "docker image inspect frost-dev:latest",
    ]


@pytest.mark.parametrize(
    ("download_seconds", "zstd_seconds", "docker_seconds", "expected_docker_timeout"),
    [
        (185.0, 1.0, 45.0, 414.0),
        (580.0, 5.0, 45.0, 180.0),
    ],
)
def test_load_image_default_budget_survives_slow_stream_and_docker_load(
    monkeypatch: pytest.MonkeyPatch,
    download_seconds: float,
    zstd_seconds: float,
    docker_seconds: float,
    expected_docker_timeout: float,
) -> None:
    """Default streaming handles slow downloads and long overlay2 commits on attempt 1."""
    assert ci.IMAGE_TIMEOUT == 600
    assert ci.IMAGE_READ_TIMEOUT == 180
    assert ci.DOCKER_LOAD_FINISH_TIMEOUT == 180.0
    assert (len(ci.DELAYS) + 1) * ci.IMAGE_READ_TIMEOUT + sum(ci.DELAYS) < 30 * 60

    payload = b"zstd-layer-block" * 4
    digest = hashlib.sha256(payload).hexdigest()
    archive = _make_zip_entry("frost-dev.tar.zst", payload)
    list_json = json.dumps(
        {
            "artifacts": [
                {
                    "id": 7,
                    "name": "frost-docker-image",
                    "expired": False,
                    "archive_download_url": "https://api.example.test/zip",
                }
            ]
        }
    ).encode("utf-8")
    ok_list_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(list_json)}\r\n\r\n".encode("latin-1")
        + list_json
    )
    ok_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(archive)}\r\n\r\n".encode("latin-1")
        + archive
    )

    now = [1000.0]
    open_timeouts: list[tuple[str, int]] = []
    wait_timeouts: dict[str, float | None] = {}
    events: list[str] = []
    delays: list[int] = []
    received = bytearray()

    class _TimedResponse:
        def __init__(self, inner: http.client.HTTPResponse, header_len: int) -> None:
            self._inner = inner
            self._header_remaining = header_len
            self._payload_chunks = 0

        def read(self, size: int = -1) -> bytes:
            data = self._inner.read(size)
            if self._header_remaining > 0:
                consumed = min(self._header_remaining, len(data))
                self._header_remaining -= consumed
            elif data:
                self._payload_chunks += 1
                if self._payload_chunks == 1:
                    now[0] += download_seconds / 2.0
                elif self._payload_chunks == 2:
                    now[0] += download_seconds / 2.0
            return data

        def close(self) -> None:
            self._inner.close()

    header_len = len(archive) - len(payload)

    class _Opener:
        def open(self, req: urllib.request.Request, timeout: int = 0) -> Any:
            if "/artifacts?" in req.full_url:
                open_timeouts.append(("list", timeout))
                return _make_http_response(ok_list_raw)
            open_timeouts.append(("archive", timeout))
            return _TimedResponse(_make_http_response(ok_zip_raw), header_len)

    class _TimedWaitProcess(_FakeProcess):
        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts[self.cmd[0]] = timeout
            if self.cmd[0] == "zstd":
                now[0] += zstd_seconds
            else:
                assert timeout is not None and timeout >= docker_seconds
                now[0] += docker_seconds
            return super().wait(timeout=timeout)

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd[0] == "zstd" else None
        return _TimedWaitProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setattr(ci, "STREAM_CHUNK_BYTES", len(payload) // 2)
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: _Opener())
    monkeypatch.setattr(ci.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    assert ci.load_image(digest, len(payload)) is True
    assert open_timeouts == [
        ("list", ci.IMAGE_READ_TIMEOUT),
        ("archive", ci.IMAGE_READ_TIMEOUT),
    ]
    assert wait_timeouts["docker"] == pytest.approx(expected_docker_timeout)
    assert delays == []
    assert bytes(received) == payload
    assert events == [
        "wait:zstd",
        "wait:docker",
        "docker image inspect frost-dev:latest",
    ]


@pytest.mark.parametrize("timeout_source", ["socket_read", "stream_deadline"])
@pytest.mark.parametrize("exhaust_all", [False, True])
def test_load_image_retries_stream_timeout_across_attempts(
    monkeypatch: pytest.MonkeyPatch,
    timeout_source: str,
    exhaust_all: bool,
) -> None:
    """Transport TimeoutError during stream read retries across all three attempts."""
    payload = b"chunk-01" + b"chunk-02" + b"chunk-03"
    digest = hashlib.sha256(payload).hexdigest()
    archive = _make_zip_entry("frost-dev.tar.zst", payload)
    header_len = len(archive) - len(payload)
    list_json = json.dumps(
        {
            "artifacts": [
                {
                    "id": 11,
                    "name": "frost-docker-image",
                    "expired": False,
                    "archive_download_url": "https://api.example.test/zip",
                }
            ]
        }
    ).encode("utf-8")
    ok_list_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(list_json)}\r\n\r\n".encode("latin-1")
        + list_json
    )
    ok_zip_raw = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(archive)}\r\n\r\n".encode("latin-1")
        + archive
    )

    now = [1000.0]
    counts = {"list": 0, "archive": 0}
    events: list[str] = []
    delays: list[int] = []
    received = bytearray()
    archive_responses: list[_TimeoutResponse] = []
    closed_lists: list[int] = []

    class _TimeoutResponse:
        def __init__(
            self, inner: http.client.HTTPResponse, *, fail_stream: bool
        ) -> None:
            self._inner = inner
            self._fail_stream = fail_stream
            self._header_remaining = header_len
            self._payload_reads = 0
            self.closed = False

        def read(self, size: int = -1) -> bytes:
            if self._header_remaining > 0:
                data = self._inner.read(size)
                self._header_remaining -= min(self._header_remaining, len(data))
                return data
            self._payload_reads += 1
            if (
                self._fail_stream
                and timeout_source == "socket_read"
                and self._payload_reads == 2
            ):
                raise TimeoutError("simulated socket read timeout")
            data = self._inner.read(size)
            if (
                self._fail_stream
                and timeout_source == "stream_deadline"
                and self._payload_reads == 1
            ):
                now[0] += float(ci.IMAGE_TIMEOUT) + 1.0
            return data

        def close(self) -> None:
            self.closed = True
            events.append("close:archive")
            self._inner.close()

    class _Opener:
        def open(self, req: urllib.request.Request, timeout: int = 0) -> Any:
            assert timeout == ci.IMAGE_READ_TIMEOUT
            if "/artifacts?" in req.full_url:
                counts["list"] += 1
                list_response = _make_http_response(ok_list_raw)
                close = list_response.close
                attempt = counts["list"]

                def close_list() -> None:
                    closed_lists.append(attempt)
                    close()

                monkeypatch.setattr(list_response, "close", close_list)
                return list_response
            counts["archive"] += 1
            failures = 1 if timeout_source == "stream_deadline" else len(ci.DELAYS)
            fail_this_attempt = exhaust_all or counts["archive"] <= failures
            resp = _TimeoutResponse(
                _make_http_response(ok_zip_raw), fail_stream=fail_this_attempt
            )
            archive_responses.append(resp)
            return resp

    def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProcess:
        del kwargs
        sink = received if cmd[0] == "zstd" else None
        if sink is not None:
            sink.clear()
        return _FakeProcess(cmd, sink=sink, returncode=0, events=events)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "11")
    monkeypatch.setattr(ci, "STREAM_CHUNK_BYTES", 8)
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: _Opener())
    monkeypatch.setattr(ci.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    failed_attempt_events = [
        "kill:zstd",
        "wait:zstd",
        "kill:docker",
        "wait:docker",
        "docker rmi -f frost-dev:latest",
        "close:archive",
    ]
    if exhaust_all:
        with pytest.raises(TimeoutError):
            ci.load_image(digest, len(payload))
        assert counts == {"list": 3, "archive": 3}
        assert delays == list(ci.DELAYS)
        assert events == failed_attempt_events * 3
    else:
        failures = 1 if timeout_source == "stream_deadline" else len(ci.DELAYS)
        assert ci.load_image(digest, len(payload)) is True
        assert counts == {"list": failures + 1, "archive": failures + 1}
        assert delays == list(ci.DELAYS[:failures])
        assert events == [
            *(failed_attempt_events * failures),
            "wait:zstd",
            "wait:docker",
            "docker image inspect frost-dev:latest",
            "close:archive",
        ]
        assert bytes(received) == payload
    assert len(archive_responses) == counts["archive"]
    assert all(resp.closed for resp in archive_responses)
    assert closed_lists == list(range(1, counts["list"] + 1))


def test_load_image_retries_when_a_full_pipe_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that never reads its stdin cannot consume the whole setup step."""
    payload = b"archive payload" * 100_000
    digest = hashlib.sha256(payload).hexdigest()
    opener, counts = _make_in_memory_artifact_opener(payload)
    actual_popen = subprocess.Popen
    stalled: list[subprocess.Popen[bytes]] = []
    events: list[str] = []
    received = bytearray()

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        if counts["archive"] == 1:
            proc = actual_popen(
                [sys.executable, "-c", "import time; time.sleep(20)"], **kwargs
            )
            stalled.append(proc)
            return proc
        return _FakeProcess(
            cmd, sink=received if cmd[0] == "zstd" else None, events=events
        )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        events.append(" ".join(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "11")
    monkeypatch.setattr(ci, "IMAGE_TIMEOUT", 1)
    monkeypatch.setattr(ci, "build_no_auth_opener", lambda: opener)
    monkeypatch.setattr(ci.time, "sleep", lambda _: None)
    monkeypatch.setattr(ci.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    assert ci.load_image(digest, len(payload))
    assert counts == {"list": 2, "archive": 2}
    assert [proc.returncode for proc in stalled] == [-9, -9]
    assert bytes(received) == payload
    assert events[0] == "docker rmi -f frost-dev:latest"


@pytest.mark.parametrize(
    ("responses", "body_is_valid", "attempts", "error"),
    [
        ([503, 503, 503, 200], True, 4, ""),
        ([503], True, 6, "after 6 attempt(s)"),
        ([503, 200], False, 2, "SHA-256 mismatch"),
        ([404], True, 1, "after 1 attempt(s)"),
        (None, True, 1, "after 1 attempt(s): curl: (23) Failed writing"),
    ],
)
def test_vector_upload_download(
    tmp_path: Path,
    responses: list[int] | None,
    body_is_valid: bool,
    attempts: int,
    error: str,
) -> None:
    """Use curl against loopback, with a stand-in for a local write error."""
    client = b"""
import fs from 'node:fs'
fs.appendFileSync(process.env.GITHUB_OUTPUT, 'verified client ran')
"""
    wrong = b"""
import fs from 'node:fs'
fs.writeFileSync('unverified-client-ran', 'wrong')
"""
    calls: list[str] = []

    def handler(
        path: str, _headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        assert responses is not None
        status = responses[min(len(calls), len(responses) - 1)]
        calls.append(path)
        if status == 200:
            return (status, "OK", {}, client if body_is_valid else wrong)
        return (status, "Error", {}, b"")

    archive = tmp_path / "shard.zip"
    archive.write_bytes(b"shard evidence")
    output = tmp_path / "output"
    curl_path = os.environ["PATH"]
    curl_calls = tmp_path / "curl.calls"
    if responses is None:
        curl = tmp_path / "curl"
        curl.write_text(
            "#!/bin/sh\n"
            "printf '/client\\n' >> curl.calls\n"
            "printf 200\n"
            "printf 'curl: (23) Failed writing received data to disk\\n' >&2\n"
            "exit 23\n"
        )
        curl.chmod(0o755)
        curl_path = f"{tmp_path}{os.pathsep}{curl_path}"
    source = """
const [action, url, expected] = process.argv.slice(1)
require(action).main({url, expected, sleep: async ms => console.log(ms)})
  .catch(error => { console.error(error.message); process.exitCode = 1 })
"""
    server = _LocalHTTPServer(handler) if responses is not None else None
    base_url = server.base_url if server is not None else "http://127.0.0.1"
    url = f"{base_url}/client"
    try:
        process = subprocess.run(
            [
                "node",
                "-e",
                source,
                str(ROOT / ".github/actions/rvv-upload/index.js"),
                url,
                hashlib.sha256(client).hexdigest(),
            ],
            cwd=tmp_path,
            env={
                **os.environ,
                "PATH": curl_path,
                "RUNNER_TEMP": str(tmp_path),
                "INPUT_PATH": str(archive),
                "INPUT_SHA256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "GITHUB_OUTPUT": str(output),
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
            },
            capture_output=True,
            text=True,
            timeout=15,
        )
    finally:
        if server is not None:
            server.close()
    if responses is None:
        calls = curl_calls.read_text().splitlines()
    assert calls == ["/client"] * attempts
    assert (
        list(map(int, process.stdout.splitlines()))
        == [5_000, 10_000, 20_000, 40_000, 80_000][: attempts - 1]
    )
    if error:
        assert process.returncode == 1
        assert error in process.stderr and len(process.stderr.splitlines()) == 1
        assert not output.exists()
    else:
        assert process.returncode == 0 and not process.stderr
        assert output.read_text() == "verified client ran"
    assert not (tmp_path / "unverified-client-ran").exists()
    assert not list(tmp_path.glob("rvv-upload-*"))


@pytest.mark.parametrize("asset", ("kernel", "sv2v"))
@pytest.mark.parametrize(
    "case", ("recover", "cut-short", "corrupt", "not-found", "write-error")
)
def test_pinned_asset_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asset: str, case: str
) -> None:
    """Retry service interruptions and stop immediately on permanent failures."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("sv2v-Linux/sv2v", b"executable")
        bundle.writestr("sv2v-Linux/LICENSE", b"license")
        bundle.writestr("sv2v-Linux/NOTICE", b"notice")
    payload = archive.getvalue() if asset == "sv2v" else b"pinned package"
    sha256 = hashlib.sha256(payload).hexdigest()
    requests = 0
    delays: list[int] = []

    def handler(
        path: str, headers: dict[str, str]
    ) -> tuple[int, str, dict[str, str], bytes]:
        nonlocal requests
        requests += 1
        if case == "not-found":
            return (404, "Not Found", {}, b"missing")
        if case in ("recover", "corrupt") and requests < 3:
            return (503, "Service Unavailable", {}, b"try again")
        if case == "cut-short" and requests == 1:
            return (
                200,
                "OK",
                {"Content-Length": str(len(payload))},
                payload[: len(payload) // 2],
            )
        body = b"x" + payload[1:] if case == "corrupt" else payload
        return (200, "OK", {}, body)

    server = _LocalHTTPServer(handler)
    monkeypatch.setattr(ci.time, "sleep", delays.append)
    try:
        if asset == "kernel":
            monkeypatch.setattr(debian_kernel, "SNAPSHOT_BASE", server.base_url)
            package = debian_kernel.DebianPackage(
                "test", "all", len(payload), sha256, ()
            )

            fetch = partial(debian_kernel.download, package, tmp_path)
            integrity_error: type[BaseException] = RuntimeError
        else:
            monkeypatch.setattr(synthesize, "SV2V_URL", f"{server.base_url}/release")
            monkeypatch.setattr(synthesize, "SV2V_SHA256", sha256)

            fetch = partial(synthesize.fetch_frontend, tmp_path)
            integrity_error = SystemExit
        if case == "corrupt":
            with pytest.raises(integrity_error, match=r"(?i)sha-?256"):
                fetch()
            assert not list(tmp_path.iterdir())
        elif case == "not-found":
            with pytest.raises(urllib.error.HTTPError, match="404"):
                fetch()
            assert not list(tmp_path.iterdir())
        elif case == "write-error":
            real_open = Path.open

            def fail_write(data: bytes) -> int:
                raise OSError(errno.ENOSPC, "No space left on device")

            def open_file(
                path: Path, mode: str = "r", *args: Any, **kwargs: Any
            ) -> Any:
                if path.parent == tmp_path and mode == "wb":
                    sink = io.BytesIO()
                    monkeypatch.setattr(sink, "write", fail_write)
                    return sink
                return real_open(path, mode, *args, **kwargs)

            with monkeypatch.context() as local:
                local.setattr(Path, "open", open_file)
                with pytest.raises(OSError, match="No space left on device"):
                    fetch()
            assert not list(tmp_path.iterdir())
        else:
            assert fetch().read_bytes() == (
                b"executable" if asset == "sv2v" else payload
            )
            assert fetch().is_file()
        retries = {"recover": [20, 110], "corrupt": [20, 110], "cut-short": [20]}
        assert delays == retries.get(case, [])
        assert requests == len(delays) + 1
    finally:
        server.close()
