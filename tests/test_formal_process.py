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

"""Exercise proof tool settings and cancellation under SymbiYosys."""

from collections.abc import Iterator
from contextlib import suppress
import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

import coherence_home_cmo_replay as cmo
import test_run_formal as formal


@pytest.mark.parametrize("inherited", [None, "4"])
def test_yosys_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str | None
) -> None:
    """Observe the environment in SBY's model builder and a direct tool."""
    key = "YOSYS_MAX_THREADS"
    if inherited is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, inherited)
    record = tmp_path / "threads"
    tool = tmp_path / "yosys"
    tool.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        f"with open({str(record)!r}, 'a') as log:\n"
        f"    print(os.getenv({key!r}), file=log)\n"
        "raise SystemExit(37)\n"
    )
    tool.chmod(0o755)
    monkeypatch.setattr(formal, "write_yosys_header_wrapper", lambda *a, **kw: tool)
    target = next(t for t in formal.FORMAL_TARGETS if t.name == "fp_pipe_lzc")
    result = formal.FormalRunner().run_formal(target, "prove")
    assert result.returncode == 16  # Stop at the base model, before the solver.
    assert formal.formal_process.run([str(tool)], timeout=5).returncode == 37
    assert record.read_text().splitlines() == ["1", "1"]
    assert os.environ.get(key) == inherited


@pytest.fixture
def proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Start a tool group whose solver survives both SIGTERM and the leader."""
    pids = tmp_path / "pids"
    program = tmp_path / "sby"
    program.write_text(
        f"#!{sys.executable}\n"
        f"pids = {str(pids)!r}\n"
        r"""
import os, signal, time
from pathlib import Path

def stop(sig, frame):
    Path(pids + ".signal").write_text(str(sig))
    os.killpg(tool, signal.SIGTERM)
    os.write(1, b"stopping\n")
    os.write(2, b"partial \xe2")
    os._exit(0)

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
signal.alarm(15)
leader = os.getpid()
tool = os.fork()
if not tool:
    os.setpgrp()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    solver = os.fork()
    if not solver and os.environ.get("FROST_STUB_HOLD_PIPE"):
        os.setsid()
    if solver:
        os.write(1, b"solver running\n")
        Path(pids).write_text(f"{leader} {os.getpid()} {solver}")
elif "FROST_STUB_EXIT_EARLY" in os.environ:
    while not (Path(pids).exists() and Path(pids).stat().st_size):
        time.sleep(0.01)
    os._exit(int(os.environ["FROST_STUB_EXIT_EARLY"]))
time.sleep(20)
"""
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    try:
        yield pids
    finally:
        if pids.exists():
            for pid in pids.read_text().split():
                with suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGKILL)


def assert_stopped_pids(*pids: int) -> None:
    """Allow zombies awaiting collection by init."""
    assert pids
    for pid in pids:
        with suppress(FileNotFoundError):
            stat = Path(f"/proc/{pid}/stat").read_text()
            assert stat.rsplit(")", 1)[1].split()[0] == "Z", stat


@pytest.mark.parametrize("capture,early", [(False, False), (True, False), (True, True)])
def test_formal_timeout(
    proof: Path, monkeypatch: pytest.MonkeyPatch, capture: bool, early: bool
) -> None:
    """Include shutdown output and stop even an orphan holding the capture pipes."""
    if early:
        monkeypatch.setenv("FROST_STUB_EXIT_EARLY", "0")
    monkeypatch.setattr(formal, "formal_task_timeout_s", lambda *_: 1)
    target = next(t for t in formal.FORMAL_TARGETS if t.name == "fp_pipe_lzc")
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        formal.FormalRunner().run_formal(target, "prove", capture_output=capture)
    assert_stopped_pids(*map(int, proof.read_text().split()))
    error = caught.value
    assert error.timeout == 1
    if capture:
        assert error.stdout == b"solver running\n" + (b"" if early else b"stopping\n")
        if not early:
            assert error.stderr == b"partial \xe2"
            assert formal.timeout_log_tail(error).endswith("partial \ufffd")
    else:
        assert error.stdout is error.stderr is None


def test_sby_internal_timeout(proof: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep SBY's timeout status and clean up tools without capture pipes."""
    monkeypatch.setenv("FROST_STUB_EXIT_EARLY", "8")
    result = formal.formal_process.run(["sby"], timeout=5)
    assert result.returncode == 8
    assert_stopped_pids(*map(int, proof.read_text().split()))
    assert result.stdout is result.stderr is None


@pytest.mark.parametrize("missing", ["unavailable", "denied", "unsupported"])
def test_formal_pidfd_fallback(
    proof: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Keep the timeout bytes and stop tools when pidfd operations are blocked."""

    def denied(*args: object) -> None:
        raise OSError(errno.EPERM if missing == "denied" else errno.ENOSYS, missing)

    if missing == "unavailable":
        monkeypatch.delattr(os, "pidfd_open")
    elif missing == "denied":
        monkeypatch.setattr(signal, "pidfd_send_signal", denied)
    else:
        monkeypatch.setattr(os, "pidfd_open", denied)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        formal.formal_process.run(["sby"], timeout=1, capture_output=True)
    assert caught.value.stdout == b"solver running\nstopping\n"
    assert caught.value.stderr == b"partial \xe2"
    assert_stopped_pids(*map(int, proof.read_text().split()))


def test_formal_session_stays_reserved(
    proof: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the leader waitable until its last session sweep."""
    finish = formal.formal_process._finish_session
    observed: list[int] = []

    def check(session: int) -> None:
        status = os.waitid(os.P_PID, session, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        assert status is not None
        observed.append(status.si_pid)
        finish(session)

    monkeypatch.setattr(formal.formal_process, "_finish_session", check)
    monkeypatch.setenv("FROST_STUB_EXIT_EARLY", "8")
    result = formal.formal_process.run(["sby"], timeout=5)
    assert result.returncode == 8
    leader, *tools = map(int, proof.read_text().split())
    assert observed == [leader]
    assert_stopped_pids(*tools)
    with pytest.raises(ChildProcessError):
        os.waitpid(leader, os.WNOHANG)


def test_formal_drain_error(proof: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop tools even when reading output fails during shutdown too."""
    read = os.read

    def broken(fd: int, size: int) -> bytes:
        if not read(fd, size):
            return b""
        deadline = time.monotonic() + 5
        while not (proof.exists() and proof.stat().st_size):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        raise OSError("broken pipe reader")

    monkeypatch.setattr(os, "read", broken)
    with pytest.raises(OSError, match="broken pipe reader"):
        formal.formal_process.run(["sby"], timeout=10, capture_output=True)
    assert_stopped_pids(*map(int, proof.read_text().split()))


def test_standalone_cmo_tool(proof: Path) -> None:
    """Keep the combined smtbmc log and kill the solver on a standalone replay."""
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        cmo._run_tool(["sby"], time.monotonic() + 1, capture=True)
    assert caught.value.stdout == b"solver running\nstopping\npartial \xe2"
    assert_stopped_pids(*map(int, proof.read_text().split()))


def test_formal_parallel_streams() -> None:
    """Drain both pipes beyond their capacity and normalize only completed text."""
    command = [
        sys.executable,
        "-c",
        "import os\nfor i in range(8):\n"
        "    os.write(1, b'a'*65536 + b'\\r\\n')\n"
        "    os.write(2, b'b'*65536 + b'\\r')",
    ]
    result = formal.formal_process.run(
        command, timeout=10, capture_output=True, check=True
    )
    assert result.stdout == ("a" * 65536 + "\n") * 8
    assert result.stderr == ("b" * 65536 + "\n") * 8


def test_formal_timeout_open_pipe(proof: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A separate session holding a pipe cannot block or lose a late diagnostic."""
    monkeypatch.setenv("FROST_STUB_HOLD_PIPE", "1")
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        formal.formal_process.run(["sby"], timeout=1, capture_output=True)
    leader, tool, holder = map(int, proof.read_text().split())
    assert os.getsid(holder) == holder
    assert caught.value.stdout == b"solver running\nstopping\n"
    assert caught.value.stderr == b"partial \xe2"
    assert_stopped_pids(leader, tool)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("group", [True, False])
def test_formal_interrupt(proof: Path, sig: signal.Signals, group: bool) -> None:
    """Cancel the foreground runner group while the solver is live."""
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import test_run_formal as f\n"
            "t = next(t for t in f.FORMAL_TARGETS if t.name == 'fp_pipe_lzc')\n"
            "f.FormalRunner().run_formal(t, 'prove')",
        ],
        cwd=Path(formal.__file__).parent,
        start_new_session=True,
    ) as runner:
        try:
            deadline = time.monotonic() + 10
            while (
                not (proof.exists() and proof.stat().st_size)
                and time.monotonic() < deadline
            ):
                assert runner.poll() is None
                time.sleep(0.02)
            assert proof.exists()
            (os.killpg if group else os.kill)(runner.pid, sig)
            assert runner.wait(timeout=5) == -sig
            assert_stopped_pids(*map(int, proof.read_text().split()))
            assert int(proof.with_suffix(".signal").read_text()) == sig
        finally:
            runner.kill()
