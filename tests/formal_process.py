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

"""Run a proof and its tool groups in a private Linux session."""

from contextlib import ExitStack, suppress
import os
from pathlib import Path
import select
import signal
import subprocess
import threading
import time
from types import FrameType
from typing import TextIO


def _kill_tools(session: int) -> bool:
    """Kill live session members, including reparented tools in their own groups."""
    found = False
    for name in os.listdir("/proc"):
        if not name.isdecimal():
            continue
        pid = int(name)
        with suppress(ProcessLookupError):
            if os.getsid(pid) != session:
                continue
            # Pin the PID before checking ownership again. A zombie may
            # remain in the session until its new parent collects it.
            fd = os.pidfd_open(pid)
            try:
                status = select.poll()
                status.register(fd, select.POLLIN)
                if os.getsid(pid) == session and not status.poll(0):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    found = True
            finally:
                os.close(fd)
    return found


def _finish_session(session: int) -> None:
    """Catch tools forked during shutdown and wait for termination."""
    deadline = time.monotonic() + 1
    while _kill_tools(session) and time.monotonic() < deadline:
        time.sleep(0.01)


def _shutdown(process: subprocess.Popen[bytes], sig: int, error: BaseException) -> None:
    """Ask SBY to stop its groups, then bound both escalation and pipe draining."""
    process.send_signal(sig)

    def drain() -> None:
        out: bytes | None
        err: bytes | None
        try:
            out, err = process.communicate(timeout=0.5)
        except subprocess.TimeoutExpired as partial:
            out, err = partial.stdout, partial.stderr
        if isinstance(error, subprocess.TimeoutExpired):
            # communicate retries include the bytes from the first attempt.
            error.output = out or error.output
            error.stderr = err or error.stderr

    drain()
    _finish_session(process.pid)
    drain()


def _text(raw: bytes | None) -> str | None:
    """Match text-mode newlines, decoding only completed runs."""
    return (
        raw.decode().replace("\r\n", "\n").replace("\r", "\n")
        if raw is not None
        else None
    )


def run(
    command: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None,
    capture_output: bool = False,
    stdout: TextIO | None = None,
    stderr: int | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Return text on completion and raw output, even split characters, on timeout."""
    interrupted: int | None = None
    waiting = False

    def cancel(sig: int, frame: FrameType | None) -> None:
        # Defer cancellation through launch and cleanup. The caller gets
        # its original signal with its own handler once the tools stop.
        nonlocal interrupted
        if interrupted is None:
            interrupted = sig
            if waiting:
                raise KeyboardInterrupt

    try:
        with ExitStack() as stack:
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    if signal.getsignal(sig) != signal.SIG_IGN:
                        previous = signal.signal(sig, cancel)
                        stack.callback(signal.signal, sig, previous)
            process = subprocess.Popen(
                command,
                cwd=cwd,
                start_new_session=True,
                stdout=subprocess.PIPE if capture_output else stdout,
                stderr=subprocess.PIPE if capture_output else stderr,
            )
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stack.callback(stream.close)
            try:
                waiting = True
                if interrupted is not None:
                    raise KeyboardInterrupt
                out, err = process.communicate(timeout=timeout)
                waiting = False
            except BaseException as error:
                waiting = False
                _shutdown(process, interrupted or signal.SIGTERM, error)
                raise
            # SBY's own timeout can expire before the runner's deadline.
            # A solver with redirected output cannot hold communicate open.
            _finish_session(process.pid)
    finally:
        if interrupted is not None:
            signal.raise_signal(interrupted)

    result = subprocess.CompletedProcess(
        command, process.returncode, _text(out), _text(err)
    )
    if check:
        result.check_returncode()
    return result
