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

"""Transfer CI inputs on the hosted runner, before the container starts."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Timer
import time
from typing import Any, IO
import urllib.error
import urllib.parse
import urllib.request

IMAGE = Path("/tmp/frost-dev.tar.zst")
ARTIFACT_NAME = "frost-docker-image"
IMAGE_TAG = "frost-dev:latest"
IMAGE_TIMEOUT = 600
IMAGE_READ_TIMEOUT = 180
IMAGE_DOWNLOAD_TIMEOUT = 210
DOCKER_LOAD_FINISH_TIMEOUT = 180.0
SUBMODULE_TIMEOUT = 240
IMAGE_DOWNLOAD_BUDGET = 650
SUBMODULE_BUDGET = 285
HOOK_TIMEOUT = 240
DELAYS = (20, 110)
SIMULATOR_DOWNLOAD_TIMEOUT = 40
SIMULATOR_RETRY_DELAYS = (10, 30, 80)
STREAM_CHUNK_BYTES = 1024 * 1024
ZIP_LFH_STRUCT = struct.Struct("<4sHHHHHIIIHH")
ZIP_LFH_SIGNATURE = b"PK\x03\x04"
ZIP_METHOD_STORE = 0
HTTP_TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
DEFAULT_API_URL = "https://api.github.com"
# Restrict retries to transport diagnostics. A missing artifact, bad gitlink,
# authorization error or digest mismatch cannot be repaired by another attempt.
TRANSIENT = re.compile(
    r"early EOF|unexpected EOF|connection (?:reset|timed out)|i/o timeout|operation too slow\b|"
    r"curl (?:18|28|52|55|56|92)\b|HTTP(?:/\S+)?[ :]+(?:408|429|500|502|503|504)\b|"
    r"returned error: (?:408|429|500|502|503|504)\b|"
    r"(?:408|429|500|502|503|504) (?:Server Error|error responses)|"
    r"temporary failure in name resolution|TLS handshake timeout|\bGet [^\r\n]+: EOF\b|"
    r"stream error: stream ID \d+; INTERNAL_ERROR|Client\.Timeout exceeded while awaiting headers|"
    r"lookup [^\r\n]+ server misbehaving|could not resolve host|failed to connect to \S+ port \d+|"
    r"GnuTLS recv error \(-54\)|the remote end hung up unexpectedly|Max retries exceeded|"
    r"read timed out|connection broken[^\r\n]*IncompleteRead|UNEXPECTED_EOF_WHILE_READING|"
    r"socket hang up|SSL_ERROR_SYSCALL|"
    r"HTTP error (?:408|429|500|502|503|504)\b|\b(?:ECONNRESET|ETIMEDOUT|EAI_AGAIN|ECONNREFUSED)\b",
    re.IGNORECASE,
)
PERMANENT_ARTIFACT_DOWNLOAD_ERROR = re.compile(
    r"no (?:valid )?artifacts? (?:found|match(?:es|ed)?|to download)|no valid artifacts|"
    r"artifact (?:not found|has expired)|"
    r"(?:HTTP(?:/\S+)?(?: error)?|status(?: code)?)[ :]+(?:401|403|404|410)\b|"
    r"\b(?:401 Unauthorized|403 Forbidden|404 Not Found|410 Gone)\b|"
    r"authentication required|bad credentials|permission denied|resource not accessible|"
    r"no space left on device|disk (?:is )?full|read-only file system|"
    r"(?:checksum|digest|hash) mismatch|invalid (?:argument|configuration|run ID|token)|bad config|"
    r"set (?:the )?GH_TOKEN environment variable|missing GH_TOKEN|GH_TOKEN (?:is )?(?:not set|required)",
    re.IGNORECASE,
)
HTTP_FORBIDDEN = re.compile(
    r"(?:HTTP(?:/\S+)?(?: error)?|status(?: code)?)[ :]+403\b|\b403 Forbidden\b",
    re.IGNORECASE,
)


def artifact_download_can_retry(message: str) -> bool:
    """Retry bounded gh transfers unless their diagnostic names a permanent failure."""
    if HTTP_FORBIDDEN.search(message) and re.search(
        r"\brate[- ]limit\b", message, re.I
    ):
        return True
    return not PERMANENT_ARTIFACT_DOWNLOAD_ERROR.search(message)


@contextmanager
def downloaded_simulator(artifact: str, parent: Path) -> Iterator[Path]:
    """Yield a complete simulator download in an isolated temporary directory."""
    attempts = len(SIMULATOR_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        print(
            f"{artifact}: download attempt {attempt + 1}/{attempts} "
            f"(timeout {SIMULATOR_DOWNLOAD_TIMEOUT}s)",
            flush=True,
        )
        with TemporaryDirectory(dir=parent) as directory:
            try:
                subprocess.run(
                    [
                        "gh",
                        "run",
                        "download",
                        os.environ["GITHUB_RUN_ID"],
                        "--name",
                        artifact,
                        "--dir",
                        directory,
                    ],
                    check=True,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=SIMULATOR_DOWNLOAD_TIMEOUT,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                if isinstance(error, subprocess.CalledProcessError):
                    if error.stderr:
                        print(error.stderr.rstrip(), file=sys.stderr)
                    if not artifact_download_can_retry(error.stderr or ""):
                        raise
                if attempt == attempts - 1:
                    raise
                delay = SIMULATOR_RETRY_DELAYS[attempt]
                retry_message = f"{artifact}: {error}; retrying in {delay}s"
            else:
                yield Path(directory)
                return
        print(retry_message, flush=True)
        time.sleep(delay)


def transfer(
    command: list[str],
    attempt: int,
    *,
    deadline: float | None = None,
    timeout: int | None = None,
    capture_stdout: bool = False,
) -> bool:
    """Return False only when another transfer attempt is warranted."""
    delay = DELAYS[attempt] if attempt < len(DELAYS) else 0
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE if capture_stdout else None,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if not delay or (
            deadline is not None and time.monotonic() + delay + 1 >= deadline
        ):
            raise
        print(f"Transfer timed out after {timeout}s", file=sys.stderr)
    else:
        if capture_stdout and result.stdout:
            print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        if result.returncode == 0:
            return True
        timed_out = command[0] == "timeout" and result.returncode == 124
        if timed_out:
            print(
                f"Transfer timed out ({command[2]})",
                file=sys.stderr,
            )
        retryable = (
            artifact_download_can_retry
            if command[:3] == ["gh", "run", "download"]
            else TRANSIENT.search
        )
        if (
            not delay
            or (deadline is not None and time.monotonic() + delay + 1 >= deadline)
            or not (timed_out or retryable(f"{result.stdout or ''}\n{result.stderr}"))
        ):
            result.check_returncode()
    print(f"Transient transfer failure, retrying in {delay}s", flush=True)
    time.sleep(delay)
    return False


def budgeted_timeout(deadline: float, maximum: int) -> int:
    """Limit an attempt to the whole seconds remaining in its retry window."""
    remaining = int(deadline - time.monotonic())
    if remaining < 1:
        raise TimeoutError("transfer retry budget exhausted")
    return min(maximum, remaining)


def download_image(digest: str) -> None:
    """Publish only a complete archive matching the image built by this run."""
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("missing or invalid image SHA-256")
    deadline = time.monotonic() + IMAGE_DOWNLOAD_BUDGET
    for attempt in range(len(DELAYS) + 1):
        print(
            f"Downloading frost-docker-image, attempt {attempt + 1}/{len(DELAYS) + 1}",
            flush=True,
        )
        with TemporaryDirectory(dir=IMAGE.parent) as fresh:
            command = [
                "gh",
                "run",
                "download",
                os.environ["GITHUB_RUN_ID"],
                "--name",
                "frost-docker-image",
                "--dir",
                fresh,
            ]
            timeout = budgeted_timeout(deadline, IMAGE_DOWNLOAD_TIMEOUT)
            if not transfer(command, attempt, deadline=deadline, timeout=timeout):
                continue
            archive = Path(fresh) / IMAGE.name
            with archive.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("Docker image checksum differs from build-docker")
            archive.replace(IMAGE)
            return


def _origin(url: str) -> tuple[str, str | None, int | None]:
    """Return the normalized (scheme, host, port) origin of a URL."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return (scheme, parts.hostname, port)


def no_auth_redirect_handler() -> urllib.request.HTTPRedirectHandler:
    """Return a redirect handler that strips authorization across origins."""

    class NoAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
        """Strip authorization headers when following a cross-origin redirect."""

        def redirect_request(
            self,
            req: urllib.request.Request,
            fp: IO[bytes],
            code: int,
            msg: str,
            headers: Any,
            newurl: str,
        ) -> urllib.request.Request | None:
            """Drop Authorization and Proxy-Authorization across origin boundaries."""
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is None:
                return None
            resolved = urllib.parse.urljoin(req.full_url, newurl)
            if _origin(req.full_url) != _origin(resolved):
                for header_map in (redirected.headers, redirected.unredirected_hdrs):
                    for key in [
                        name
                        for name in header_map
                        if name.lower() in {"authorization", "proxy-authorization"}
                    ]:
                        del header_map[key]
            return redirected

    return NoAuthRedirectHandler()


def build_no_auth_opener() -> urllib.request.OpenerDirector:
    """Build a URL opener that drops auth headers on cross-origin redirects."""
    return urllib.request.build_opener(no_auth_redirect_handler())


def read_exact(stream: IO[bytes], count: int) -> bytes:
    """Read exactly count bytes from a potentially short-reading binary stream."""
    if count < 0:
        raise ValueError(f"negative read length: {count}")
    if count == 0:
        return b""
    chunks: list[bytes] = []
    remaining = count
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError(f"unexpected EOF after {count - remaining} of {count} bytes")
        chunks.append(chunk)
        remaining -= len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def parse_zip_store_header(
    stream: IO[bytes], *, expected_name: str, expected_bytes: int
) -> None:
    """Validate and consume a STORE ZIP local file header without seeking."""
    header = read_exact(stream, ZIP_LFH_STRUCT.size)
    (
        signature,
        _version,
        flags,
        method,
        _mod_time,
        _mod_date,
        _crc32,
        comp_size,
        uncomp_size,
        fname_len,
        extra_len,
    ) = ZIP_LFH_STRUCT.unpack(header)
    if signature != ZIP_LFH_SIGNATURE:
        raise ValueError(f"invalid ZIP local file header signature: {signature!r}")
    if flags & 0x0001:
        raise ValueError("encrypted ZIP entry is not supported")
    if method != ZIP_METHOD_STORE:
        raise ValueError(
            f"expected STORE (method 0) ZIP entry, got compression method {method}"
        )
    raw_name = read_exact(stream, fname_len)
    name = raw_name.decode("utf-8" if (flags & 0x0800) else "cp437")
    if name != expected_name:
        raise ValueError(f"unexpected ZIP entry {name!r}, expected {expected_name!r}")
    read_exact(stream, extra_len)
    has_data_descriptor = bool(flags & 0x0008)
    if not has_data_descriptor:
        if comp_size != 0xFFFFFFFF and comp_size != expected_bytes:
            raise ValueError(
                f"ZIP entry compressed size mismatch: header reports {comp_size} "
                f"bytes, expected {expected_bytes}"
            )
        if uncomp_size != 0xFFFFFFFF and uncomp_size != expected_bytes:
            raise ValueError(
                f"ZIP entry uncompressed size mismatch: header reports {uncomp_size} "
                f"bytes, expected {expected_bytes}"
            )


def _validate_image_expectation(digest: str, expected_bytes: int) -> None:
    """Verify the expected SHA-256 hex digest and positive byte length."""
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("missing or invalid image SHA-256")
    if (
        not isinstance(expected_bytes, int)
        or isinstance(expected_bytes, bool)
        or expected_bytes <= 0
    ):
        raise ValueError("missing or invalid image byte length")


def _parse_positive_int(raw: str) -> int:
    """Parse a strictly positive decimal integer from environment text."""
    stripped = raw.strip()
    if not re.fullmatch(r"[0-9]+", stripped) or int(stripped) <= 0:
        raise ValueError(f"missing or invalid positive integer: {raw!r}")
    return int(stripped)


def _remove_image() -> None:
    """Remove any unverified or partial Docker image tag without masking errors."""
    try:
        subprocess.run(
            ["docker", "rmi", "-f", IMAGE_TAG],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _close_pipe(pipe: IO[bytes] | None) -> None:
    """Close a subprocess pipe on best-effort cleanup without masking errors."""
    if pipe is None:
        return
    try:
        pipe.close()
    except OSError:
        pass


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    """Best-effort kill and reap of a child process without masking errors."""
    try:
        running = proc.poll() is None
    except OSError:
        running = True
    if running:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


class _LocalSubprocessError(RuntimeError):
    """Internal wrapper isolating local subprocess failures from HTTP retries."""

    def __init__(self, original: Exception) -> None:
        """Record the original local exception for immediate propagation."""
        super().__init__(str(original))
        self.original = original


def _stream_and_load(
    stream: IO[bytes],
    *,
    expected_bytes: int,
    digest: str,
    timeout: int = IMAGE_TIMEOUT,
    _isolate_local: bool = False,
) -> None:
    """Load and verify the archive, giving a complete checksum priority over a timeout."""
    try:
        hasher = hashlib.sha256()
        deadline = time.monotonic() + timeout
        proc_zstd = subprocess.Popen(
            ["zstd", "-dc"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    except Exception as exc:
        if _isolate_local:
            raise _LocalSubprocessError(exc) from exc
        raise
    try:
        proc_docker = subprocess.Popen(
            ["docker", "load"],
            stdin=proc_zstd.stdout,
        )
    except BaseException as exc:
        _terminate_process(proc_zstd)
        _close_pipe(proc_zstd.stdin)
        _close_pipe(proc_zstd.stdout)
        if _isolate_local and isinstance(exc, Exception):
            raise _LocalSubprocessError(exc) from exc
        raise

    bytes_read = 0
    pipe_error: BrokenPipeError | None = None
    close_error: OSError | None = None
    wait_error: Exception | None = None
    is_transport = False
    expired = Event()

    def end_stalled_load() -> None:
        # Killing the pipe readers also releases a blocked write or flush.
        expired.set()
        for child in (proc_zstd, proc_docker):
            try:
                child.kill()
            except OSError:
                pass

    watchdog = Timer(max(0.0, deadline - time.monotonic()), end_stalled_load)
    try:
        assert proc_zstd.stdin is not None
        assert proc_zstd.stdout is not None
        proc_zstd.stdout.close()
        watchdog.start()
        try:
            while bytes_read < expected_bytes:
                is_transport = True
                if expired.is_set() or time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Docker image stream timed out after {timeout}s"
                    )
                to_read = min(STREAM_CHUNK_BYTES, expected_bytes - bytes_read)
                chunk = stream.read(to_read)
                if not chunk:
                    raise EOFError(
                        f"Docker image stream truncated at {bytes_read} of "
                        f"{expected_bytes} bytes"
                    )
                is_transport = False
                hasher.update(chunk)
                bytes_read += len(chunk)
                if pipe_error is None:
                    try:
                        proc_zstd.stdin.write(chunk)
                    except BrokenPipeError as exc:
                        pipe_error = exc
            try:
                proc_zstd.stdin.close()
            except BrokenPipeError as exc:
                if pipe_error is None:
                    pipe_error = exc
            except OSError as exc:
                close_error = exc
        finally:
            watchdog.cancel()
            watchdog.join()
        deadline_expired = expired.is_set()
        zstd_rc: int | None = None
        docker_rc: int | None = None
        if not deadline_expired:
            finish_budget = min(DOCKER_LOAD_FINISH_TIMEOUT, float(timeout))
            try:
                zstd_rc = proc_zstd.wait(
                    timeout=max(finish_budget, deadline - time.monotonic())
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                wait_error = exc
            if wait_error is None:
                try:
                    docker_rc = proc_docker.wait(
                        timeout=max(finish_budget, deadline - time.monotonic())
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    wait_error = exc
        if bytes_read != expected_bytes:
            raise EOFError(
                f"Docker image byte count mismatch: read {bytes_read}, "
                f"expected {expected_bytes}"
            )
        actual_digest = hasher.hexdigest()
        if actual_digest != digest:
            raise ValueError("Docker image checksum differs from build-docker")
        if deadline_expired:
            is_transport = True
            raise TimeoutError(f"Docker image stream timed out after {timeout}s")
        if pipe_error is not None:
            raise RuntimeError(
                f"Docker image stream pipe failed "
                f"({pipe_error}; zstd rc={zstd_rc}, docker load rc={docker_rc})"
            ) from pipe_error
        if close_error is not None:
            raise close_error
        if wait_error is not None:
            raise wait_error
        if zstd_rc != 0 or docker_rc != 0:
            raise RuntimeError(
                f"Docker image load failed "
                f"(zstd rc={zstd_rc}, docker load rc={docker_rc})"
            )
        inspect = subprocess.run(
            ["docker", "image", "inspect", IMAGE_TAG],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if inspect.returncode != 0:
            raise RuntimeError(
                f"Docker image {IMAGE_TAG} missing after load: {inspect.stderr.strip()}"
            )
    except BaseException as exc:
        _terminate_process(proc_zstd)
        _terminate_process(proc_docker)
        _close_pipe(proc_zstd.stdin)
        _close_pipe(proc_zstd.stdout)
        _remove_image()
        if _isolate_local and not is_transport and isinstance(exc, Exception):
            raise _LocalSubprocessError(exc) from exc
        raise


def _github_headers(token: str) -> dict[str, str]:
    """Return authenticated headers for GitHub Actions REST API requests."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "frost-ci-transfers",
    }


def _artifact_download_url(
    opener: urllib.request.OpenerDirector,
    *,
    api_base: str,
    repository: str,
    run_id: str,
    token: str,
    timeout: int,
) -> str:
    """Query the run's artifact list and return the newest matching download URL."""
    query = urllib.parse.urlencode({"name": ARTIFACT_NAME, "per_page": "100"})
    url = f"{api_base}/repos/{repository}/actions/runs/{run_id}/artifacts?{query}"
    req = urllib.request.Request(url, headers=_github_headers(token))
    response = opener.open(req, timeout=timeout)
    primary_exc: BaseException | None = None
    try:
        payload = json.loads(response.read().decode("utf-8"))
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        if primary_exc is not None:
            try:
                response.close()
            except Exception:
                pass
        else:
            response.close()
    artifacts = [
        item
        for item in payload.get("artifacts", [])
        if isinstance(item, dict)
        and item.get("name") == ARTIFACT_NAME
        and not item.get("expired", False)
        and item.get("archive_download_url")
    ]
    if not artifacts:
        raise LookupError(f"artifact {ARTIFACT_NAME!r} not found in run {run_id}")
    chosen = max(artifacts, key=lambda item: int(item.get("id", 0)))
    return str(chosen["archive_download_url"])


def load_image(
    digest: str, expected_bytes: int, *, allow_fallback: bool = False
) -> bool:
    """Stream frost-docker-image from GitHub Actions directly into docker load.

    Returns True when the image was streamed, verified, and loaded. Returns
    False only when allow_fallback is True and GH_TOKEN is missing or rejected
    with HTTP 403 by the GitHub Actions API.
    """
    _validate_image_expectation(digest, expected_bytes)
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        if allow_fallback:
            print(
                "::warning::GH_TOKEN is unavailable; falling back to "
                "actions/download-artifact",
                file=sys.stderr,
            )
            return False
        raise ValueError("missing GH_TOKEN for streaming Docker image download")

    api_base = os.environ.get("GITHUB_API_URL", DEFAULT_API_URL).rstrip("/")
    api_origin = _origin(api_base)
    repository = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    opener = build_no_auth_opener()

    for attempt in range(len(DELAYS) + 1):
        print(
            f"Streaming {ARTIFACT_NAME} ({expected_bytes} bytes), "
            f"attempt {attempt + 1}/{len(DELAYS) + 1}",
            flush=True,
        )
        try:
            download_url = _artifact_download_url(
                opener,
                api_base=api_base,
                repository=repository,
                run_id=run_id,
                token=token,
                timeout=IMAGE_READ_TIMEOUT,
            )
            req = urllib.request.Request(download_url, headers=_github_headers(token))
            response = opener.open(req, timeout=IMAGE_READ_TIMEOUT)
            primary_exc: BaseException | None = None
            loaded_ok = False
            try:
                parse_zip_store_header(
                    response,
                    expected_name=IMAGE.name,
                    expected_bytes=expected_bytes,
                )
                _stream_and_load(
                    response,
                    expected_bytes=expected_bytes,
                    digest=digest,
                    timeout=IMAGE_TIMEOUT,
                    _isolate_local=True,
                )
                loaded_ok = True
            except BaseException as exc:
                primary_exc = exc
                raise
            finally:
                if primary_exc is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                else:
                    try:
                        response.close()
                    except BaseException as close_exc:
                        if loaded_ok:
                            _remove_image()
                            if isinstance(close_exc, Exception):
                                raise _LocalSubprocessError(close_exc) from close_exc
                        raise
            return True
        except _LocalSubprocessError as exc:
            raise exc.original from exc.original.__cause__
        except urllib.error.HTTPError as exc:
            code = exc.code
            err_url = exc.url or ""
            try:
                exc.close()
            except Exception:
                pass
            if code == 403 and _origin(err_url) == api_origin:
                if allow_fallback:
                    print(
                        "::warning::GitHub Actions API returned HTTP 403 for "
                        f"{ARTIFACT_NAME} (missing actions:read or restricted fork "
                        "token); falling back to actions/download-artifact",
                        file=sys.stderr,
                    )
                    return False
                raise PermissionError(
                    f"GitHub Actions API returned HTTP 403 for {ARTIFACT_NAME} "
                    "(check job permissions: actions: read)"
                ) from exc
            if code not in HTTP_TRANSIENT_STATUSES or attempt == len(DELAYS):
                raise
            print(
                f"Transient HTTP {code} streaming {ARTIFACT_NAME}, "
                f"retrying in {DELAYS[attempt]}s",
                file=sys.stderr,
                flush=True,
            )
        except (
            http.client.IncompleteRead,
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            EOFError,
        ) as exc:
            if attempt == len(DELAYS):
                raise
            print(
                f"Transient transfer failure ({exc}), retrying in {DELAYS[attempt]}s",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(DELAYS[attempt])
    raise AssertionError("unreachable")


def load_local_image(
    digest: str, expected_bytes: int, path: Path | None = None
) -> None:
    """Verify size and SHA-256 of a staged archive while streaming into docker load."""
    _validate_image_expectation(digest, expected_bytes)
    archive = IMAGE if path is None else path
    stream: IO[bytes] | None = None
    primary_exc: BaseException | None = None
    loaded_ok = False
    try:
        actual_size = archive.stat().st_size
        if actual_size != expected_bytes:
            raise ValueError(
                f"Docker image size differs from build-docker "
                f"(expected {expected_bytes} bytes, got {actual_size})"
            )
        stream = archive.open("rb")
        _stream_and_load(stream, expected_bytes=expected_bytes, digest=digest)
        loaded_ok = True
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        teardown_exc: BaseException | None = None
        if stream is not None:
            try:
                stream.close()
            except BaseException as exc:
                if primary_exc is None or not isinstance(exc, Exception):
                    teardown_exc = exc
        try:
            archive.unlink(missing_ok=True)
        except BaseException as exc:
            if (primary_exc is None or not isinstance(exc, Exception)) and (
                teardown_exc is None
            ):
                teardown_exc = exc
        if teardown_exc is not None:
            if loaded_ok:
                _remove_image()
            raise teardown_exc


def check_submodules(paths: list[str], recursive: bool) -> None:
    """Check each requested gitlink and reject missing or unpinned children."""
    flags = ["--recursive"] if recursive else []
    status = subprocess.check_output(
        ["git", "submodule", "status", *flags, "--", *paths], text=True
    )
    print(status, end="")
    # Git marks uninitialized, mismatched and conflicted submodules -, + and U.
    lines = status.splitlines()
    if any(not line.startswith(" ") for line in lines) or not set(paths) <= {
        line.split()[1] for line in lines
    }:
        raise ValueError(f"missing or mismatched submodule: {paths}")


def fetch_submodules(paths: list[str], *, recursive: bool = False) -> None:
    """Fetch pinned submodules in a clean Actions checkout."""
    if not paths:
        return
    # Git stores objects under the submodule's logical name, which can
    # differ from its checkout path. Only remove state created by this call.
    git_dir = Path(
        subprocess.check_output(["git", "rev-parse", "--git-dir"], text=True).strip()
    )
    entries = subprocess.check_output(
        [
            "git",
            "config",
            "-z",
            "-f",
            ".gitmodules",
            "--get-regexp",
            r"^submodule\..*\.path$",
        ],
        text=True,
    )
    stores = {}
    for entry in entries.rstrip("\0").split("\0"):
        key, value = entry.split("\n", 1)
        if value in paths:
            name = Path(key.removeprefix("submodule.").removesuffix(".path"))
            if (
                not name.parts
                or name.is_absolute()
                or ".." in name.parts
                or value in stores
            ):
                raise ValueError(f"invalid or ambiguous submodule name for {value}")
            stores[value] = git_dir / "modules" / name
    for path in paths:
        entry = subprocess.check_output(
            ["git", "ls-tree", "HEAD", "--", path], text=True
        )
        if path not in stores or not re.fullmatch(
            r"160000 commit [a-f0-9]{40}\t" + re.escape(path) + r"\n", entry
        ):
            raise ValueError(f"expected a pinned submodule: {path}")
        if stores[path].exists() or (Path(path).exists() and any(Path(path).iterdir())):
            raise ValueError(f"expected a fresh submodule checkout: {path}")
    # Submodule update and status both use the index. Bind it to the checkout.
    subprocess.run(
        ["git", "diff", "--cached", "--exit-code", "HEAD", "--", *paths], check=True
    )
    flags = ["--recursive"] if recursive else []
    deadline = time.monotonic() + SUBMODULE_BUDGET
    for attempt in range(len(DELAYS) + 1):
        # Bound the whole Git process group, including parallel clone helpers.
        # Killing just the parent could leave a clone writing during cleanup.
        timeout = budgeted_timeout(deadline, SUBMODULE_TIMEOUT)
        command = [
            "timeout",
            "--kill-after=5s",
            f"{timeout}s",
            "git",
            "-c",
            "protocol.version=2",
            "-c",
            "http.lowSpeedLimit=1024",
            "-c",
            "http.lowSpeedTime=60",
            "submodule",
            "update",
            "--init",
            "--checkout",
            "--depth",
            "1",
            "--jobs",
            "8",
            *flags,
            "--",
            *paths,
        ]
        if transfer(command, attempt, deadline=deadline):
            check_submodules(paths, recursive)
            return
        for path in paths:
            for partial in (Path(path), stores[path]):
                if partial.exists():
                    shutil.rmtree(partial)


def install_hooks() -> None:
    """Install pinned lint dependencies with retries limited to their setup."""
    for attempt in range(len(DELAYS) + 1):
        command = [
            "timeout",
            "--kill-after=5s",
            f"{HOOK_TIMEOUT}s",
            "pre-commit",
            "install-hooks",
        ]
        if transfer(command, attempt, capture_stdout=True):
            return


if __name__ == "__main__":
    if sys.argv[1:] == ["image"]:
        download_image(os.environ["IMAGE_SHA256"])
    elif sys.argv[1:] == ["load-image"]:
        expected_bytes = _parse_positive_int(os.environ.get("IMAGE_BYTES", ""))
        loaded = load_image(
            os.environ.get("IMAGE_SHA256", ""),
            expected_bytes,
            allow_fallback=bool(os.environ.get("GITHUB_OUTPUT")),
        )
        if output_path := os.environ.get("GITHUB_OUTPUT"):
            with open(output_path, "a", encoding="utf-8") as out:
                out.write(f"fallback={'false' if loaded else 'true'}\n")
    elif sys.argv[1:] == ["load-local"]:
        expected_bytes = _parse_positive_int(os.environ.get("IMAGE_BYTES", ""))
        load_local_image(os.environ.get("IMAGE_SHA256", ""), expected_bytes)
    elif sys.argv[1:] == ["submodules"]:
        fetch_submodules(os.environ["PATHS"].split())
        fetch_submodules(os.environ["RECURSIVE"].split(), recursive=True)
    elif sys.argv[1:] == ["hooks"]:
        install_hooks()
    else:
        sys.exit("expected image, load-image, load-local, submodules or hooks")
