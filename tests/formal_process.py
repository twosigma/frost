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


def _stop_tool(pid: int, session: int) -> bool:
    """Signal one live tool that still belongs to the command."""
    if pid == session or os.getsid(pid) != session:
        return False
    try:
        fd = os.pidfd_open(pid)
        try:
            status = select.poll()
            status.register(fd, select.POLLIN)
            if status.poll(0) or os.getsid(pid) != session:
                return False
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)
    except ProcessLookupError:
        return False
    except (AttributeError, OSError):
        # Some kernels and container profiles do not allow pidfd operations.
        # Recheck membership immediately before using a numeric PID.
        state = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[0]
        if state == b"Z" or os.getsid(pid) != session:
            return False
        os.kill(pid, signal.SIGKILL)
    return True


def _finish_session(session: int) -> None:
    """Stop tools before reaping the leader, which pins the session ID."""
    deadline = time.monotonic() + 1
    while True:
        try:
            names = os.listdir("/proc")
        except OSError:
            return
        found = False
        for name in names:
            if name.isdecimal():
                with suppress(OSError):
                    found |= _stop_tool(int(name), session)
        if not found or time.monotonic() >= deadline:
            return
        time.sleep(0.01)


def _drain(pid: int, pipes: dict[int, bytearray], timeout: float | None) -> bool:
    """Read both pipes through EOF and observe exit without collecting the PID."""
    end = None if timeout is None else time.monotonic() + timeout
    poller = select.poll()
    for fd in pipes:
        poller.register(fd, select.POLLIN)
    open_pipes = len(pipes)
    while True:
        remaining = None if end is None else end - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        if not open_pipes:
            flags = os.WEXITED | os.WNOWAIT
            if remaining is None:
                os.waitid(os.P_PID, pid, flags)
                return True
            if os.waitid(os.P_PID, pid, flags | os.WNOHANG):
                return True
            time.sleep(min(remaining, 0.05))
            continue
        for fd, _ in poller.poll(None if remaining is None else remaining * 1000):
            data = os.read(fd, 65536)
            if data:
                pipes[fd].extend(data)
            else:
                poller.unregister(fd)
                open_pipes -= 1


def _shutdown(
    process: subprocess.Popen[bytes], pipes: dict[int, bytearray], sig: int
) -> None:
    """Give SBY a chance to stop its groups even if reading a pipe failed."""
    with suppress(OSError):
        os.kill(process.pid, sig)
    try:
        with suppress(OSError):
            _drain(process.pid, pipes, 0.5)
    finally:
        # Stop the command even if /proc is not mounted. Popen.kill() would
        # poll and potentially reap it before the last session sweep.
        with suppress(OSError):
            os.kill(process.pid, signal.SIGKILL)
        _finish_session(process.pid)
        with suppress(OSError):
            _drain(process.pid, pipes, 0.5)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=0.5)


def _text(raw: bytearray | None) -> str | None:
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
    stdout: TextIO | int | None = None,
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
                # Threaded opt_clean in Yosys 0.70 can drop live memory
                # write ports (Yosys #6418). Include SBY's later model
                # steps and witness replays, even with a caller override.
                env={**os.environ, "YOSYS_MAX_THREADS": "1"},
                start_new_session=True,
                stdout=subprocess.PIPE if capture_output else stdout,
                stderr=subprocess.PIPE if capture_output else stderr,
            )
            pipes: dict[int, bytearray] = {}
            out, err = None, None
            if process.stdout is not None:
                stack.callback(process.stdout.close)
                pipes[process.stdout.fileno()] = out = bytearray()
            if process.stderr is not None:
                stack.callback(process.stderr.close)
                pipes[process.stderr.fileno()] = err = bytearray()
            try:
                waiting = True
                if interrupted is not None:
                    raise KeyboardInterrupt
                if not _drain(process.pid, pipes, timeout):
                    assert timeout is not None
                    raise subprocess.TimeoutExpired(command, timeout)
                waiting = False
            except BaseException as error:
                waiting = False
                _shutdown(process, pipes, interrupted or signal.SIGTERM)
                if isinstance(error, subprocess.TimeoutExpired):
                    error.output = bytes(out) if out else None
                    error.stderr = bytes(err) if err else None
                raise
            # SBY's own timeout can expire before the runner's deadline.
            # A solver with redirected output cannot hold the pipes open.
            _finish_session(process.pid)
            process.wait(timeout=0.5)
    finally:
        if interrupted is not None:
            signal.raise_signal(interrupted)

    result = subprocess.CompletedProcess(
        command, process.returncode, _text(out), _text(err)
    )
    if check:
        result.check_returncode()
    return result
