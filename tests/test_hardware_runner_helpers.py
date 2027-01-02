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

"""Tests for the CoreMark-PRO hardware timeout minimums and the sweep that uses them."""

import contextlib
import errno
import importlib
import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SW_APPS_DIR = Path(__file__).resolve().parents[1] / "sw" / "apps"
sys.path.insert(0, str(SW_APPS_DIR))
try:
    from software_registry import coremark_pro_hardware_timeout
finally:
    sys.path.pop(0)


def _load_sweep_coremark_pro() -> Any:
    """Load the standalone sweep script without leaking its import paths."""
    module_path = REPO_ROOT / "fpga" / "sweep_coremark_pro.py"
    spec = importlib.util.spec_from_file_location(
        "frost_sweep_coremark_pro_test", module_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    original_path = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original_path
    return module


sweep_coremark_pro: Any = _load_sweep_coremark_pro()


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(b"last bytes", id="short"),
        pytest.param(BlockingIOError(errno.EAGAIN, "no more data"), id="drained"),
        pytest.param(OSError(errno.EIO, "console I/O error"), id="eio"),
    ],
)
def test_bare_sweep_uart_read(
    tail: bytes | OSError, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Call the shared reader with the bare sweep's default handling."""
    first = b"x" * 4096
    pending = iter((first, tail))

    def read(fd: int, size: int) -> bytes:
        assert fd == 5 and size == 4096
        data = next(pending)
        if isinstance(data, OSError):
            raise data
        return data

    monkeypatch.setattr(sweep_coremark_pro, "os", SimpleNamespace(read=read))
    if isinstance(tail, OSError) and not isinstance(tail, BlockingIOError):
        with pytest.raises(OSError) as raised:
            sweep_coremark_pro.read_available(5)
        assert raised.value is tail
    else:
        assert sweep_coremark_pro.read_available(5) == first + (
            tail if isinstance(tail, bytes) else b""
        )


def _record_image(image: Path, board: str, *, rvy: bool = True) -> None:
    from fpga.common.vcu118_metadata import file_sha256

    if board == "x3":
        metadata = image.with_name("netlist_config.json")
        metadata.write_text(
            json.dumps(
                {
                    "rvy": int(rvy),
                    "rvy_hybrid": int(rvy),
                    "vector": True,
                    "cpu_clock_div": 1,
                }
            )
        )
    else:
        metadata = image.with_name(image.name + ".json")
    image.with_suffix(".complete.json").write_text(
        json.dumps(
            {
                "board": board,
                image.name: file_sha256(image),
                metadata.name: file_sha256(metadata),
            }
        )
    )


@pytest.mark.parametrize("setting", ["", "0", "1", "2"])
def test_submission_clock_follows_the_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """A submission names the clock of the design the loader builds for."""
    loader = importlib.import_module("fpga.load_software.load_software")
    sweep = sweep_coremark_pro
    (tmp_path / "sw/apps/coremark_pro/coremark-pro/.git").mkdir(parents=True)
    image = tmp_path / "image.bit"
    image.write_bytes(b"example")
    monkeypatch.setattr(sweep, "REPO_DEFAULT", tmp_path)
    monkeypatch.setattr(
        sweep.subprocess,
        "check_output",
        lambda command, **_kwargs: "" if command[1] == "status" else "abc\n",
    )
    monkeypatch.setenv("FROST_LINUX_RVY_HYBRID", setting)
    monkeypatch.delenv(loader.CPU_CLK_ENV, raising=False)
    args = SimpleNamespace(
        repo=tmp_path, board="x3", image=image, image_commit="HEAD", loader_extra=[]
    )
    _record_image(image, "x3", rvy=setting != "0")
    if setting == "2":
        with pytest.raises(ValueError, match="FROST_LINUX_RVY_HYBRID must be 0 or 1"):
            sweep.submission_metadata(args)
        return
    clock = sweep.submission_metadata(args)["clock_hz"]
    base = int(loader.BOARD_CONFIG["x3"]["clock_freq"])
    assert clock == base


def test_x3_zip_timeout_honors_workload_floor() -> None:
    """On x3, ZIP's timeout rises to the 600-second minimum that covers its setup."""
    assert coremark_pro_hardware_timeout("coremark_pro_zip", "x3", 300.0) == 600.0


def test_x3_zip_timeout_keeps_larger_base() -> None:
    """A base timeout above the minimum is kept."""
    assert coremark_pro_hardware_timeout("coremark_pro_zip", "x3", 900.0) == 900.0


def test_timeout_floor_is_workload_and_board_specific() -> None:
    """Workloads and boards with no listed minimum keep the base timeout."""
    assert coremark_pro_hardware_timeout("coremark_pro_core", "x3", 17.0) == 17.0
    assert (
        coremark_pro_hardware_timeout("coremark_pro_zip", "future_board", 17.0) == 17.0
    )


def test_sweep_applies_timeout_floor_without_leaking_to_next_workload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each workload in the sweep gets its own timeout; ZIP's minimum stays with ZIP."""
    observed_timeouts: list[tuple[str, float]] = []

    def fake_run_one(
        _repo: Path,
        _serial_fd: int,
        _board: str,
        app: str,
        mode: str,
        timeout_s: float,
        _loader_extra: list[str],
        _target: str,
    ) -> dict[str, Any]:
        observed_timeouts.append((app, timeout_s))
        return {
            "app": app,
            "workload": None,
            "mode": mode,
            "status": "PASS",
            "iterations": None,
            "secs": None,
            "ips": None,
            "serial": "",
            "loader_exit": 0,
            "loader_tail": [],
        }

    serial_fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sweep_coremark_pro.py",
            "--board",
            "x3",
            "-v1",
            "--timeout",
            "17",
            "coremark_pro_zip",
            "coremark_pro_core",
        ],
    )
    monkeypatch.setattr(sweep_coremark_pro, "serial_holders", lambda _serial: [])
    monkeypatch.setattr(
        sweep_coremark_pro, "configure_serial", lambda _serial: serial_fd
    )
    monkeypatch.setattr(sweep_coremark_pro, "run_one", fake_run_one)

    assert sweep_coremark_pro.main() == 0
    assert observed_timeouts == [
        ("coremark_pro_zip", 600.0),
        ("coremark_pro_core", 17.0),
    ]


def _sweep_one_capture(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    uart: str,
    *,
    sentinel: bool = True,
) -> tuple[str, str]:
    """Sweep coremark_pro_sha once over a scripted load and UART capture.

    Without a sentinel, deliver the UART data before loader exit to model a
    previous program. Return the RESULT and SUMMARY lines for the workload.
    """
    loader_fd, loader_write = os.pipe()
    serial_fd, serial_write = os.pipe()
    pending = {
        loader_fd: [b"FROST_LOAD_COMPLETE\n"] if sentinel else [],
        serial_fd: [uart.encode()],
    }

    class FinishedLoader:
        returncode = 0

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.stdout = SimpleNamespace(fileno=lambda: loader_fd)

        def poll(self) -> int:
            return 0

    def select(
        readable: list[int], _write: list[int], _error: list[int], _timeout: float
    ) -> tuple[list[int], list[int], list[int]]:
        if sentinel and loader_fd in readable:
            return [], [], []
        return [fd for fd in readable if pending[fd]], [], []

    monkeypatch.setattr(
        sys,
        "argv",
        ["sweep_coremark_pro.py", "--board", "x3", "-v1", "coremark_pro_sha"],
    )
    monkeypatch.setattr(sweep_coremark_pro, "serial_holders", lambda _serial: [])
    monkeypatch.setattr(
        sweep_coremark_pro, "configure_serial", lambda _serial: serial_fd
    )
    monkeypatch.setattr(sweep_coremark_pro, "drain", lambda _fd: None)
    monkeypatch.setattr(
        sweep_coremark_pro,
        "read_available",
        lambda fd: pending[fd].pop(0) if pending[fd] else b"",
    )
    monkeypatch.setattr(sweep_coremark_pro, "select", SimpleNamespace(select=select))
    monkeypatch.setattr(sweep_coremark_pro.subprocess, "Popen", FinishedLoader)
    try:
        assert sweep_coremark_pro.main() == (0 if sentinel else 1)
    finally:
        for fd in (loader_fd, loader_write, serial_write):
            os.close(fd)
    lines = capsys.readouterr().out.splitlines()
    if not sentinel:
        assert "<<PASS>>" not in lines
        assert any("FROST_LOAD_COMPLETE" in line for line in lines)
    result = next(line for line in lines if line.startswith("RESULT x3 "))
    summary = next(line for line in lines if line.startswith("x3 coremark_pro_sha "))
    return result, summary


def _mith_report(workload_time: str, workload_line: bool = True) -> str:
    """Return a -v1 MITH report for sha-test: the workload block, then its item."""
    lines = [
        "-- Workload:sha-test=1234",
        "-- sha-test:time(ns)=15000",
        "-- sha-test:contexts=1",
        "-- sha-test:iterations=1",
    ]
    if workload_line:
        lines.append(f"-- sha-test:time(secs)={workload_time}")
    lines += [
        "-- sha-test:secs/workload= 1.5e-05",
        "-- sha-test:workloads/sec=   66666.7",
        "Info: This run was executed with verification turned on! For performance "
        "results, use -v0.",
        "-- sha:UID=5678",
        "-- sha:fails=0",
        "-- sha:time(secs)=  0.0625",
        "-- sha:secs/item=  0.0625",
        "-- Done:sha-test=1234",
        "<<PASS>>",
    ]
    return "\n".join(lines) + "\n"


def test_sweep_rejects_stale_uart_without_load_sentinel(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A successful loader exit alone cannot validate an earlier timing report."""
    result, summary = _sweep_one_capture(
        monkeypatch, capsys, _mith_report(" 1.5e-05"), sentinel=False
    )
    assert result.endswith("LOAD_FAIL time=None")
    assert summary.endswith("LOAD_FAIL time=None loader_exit=0")


def test_sweep_reports_a_workload_time_printed_in_exponent_form(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """RESULT and SUMMARY show the workload's time(secs), including %g exponents."""
    result, summary = _sweep_one_capture(monkeypatch, capsys, _mith_report(" 1.5e-05"))
    assert result.endswith("PASS time=1.5e-05")
    assert "PASS time=1.5e-05 " in summary


def test_sweep_never_reports_an_item_time_as_the_workload_time(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the workload's own time(secs) line, no time is shown.

    The -v1 item lines use the same key, and their times are not the
    workload's.
    """
    result, summary = _sweep_one_capture(
        monkeypatch, capsys, _mith_report("", workload_line=False)
    )
    assert result.endswith("PASS time=None")
    assert summary.endswith("PASS time=None loader_exit=0")


def test_workload_perf_ignores_an_item_named_like_its_workload() -> None:
    """Parse only the workload block, even when an item has the same name.

    A missing workload time must not be replaced by an item's time: that would
    corrupt the iteration rate and official mark.
    """
    lines = [
        "-- Workload:core=490760323",
        "-- core:time(ns)=15000",
        "-- core:contexts=1",
        "-- core:iterations=10",
        "-- core:secs/workload=    0.25",
        "-- core:workloads/sec=       4",
        "Info: This run was executed with verification turned on! For performance "
        "results, use -v0.",
        "-- core:UID=1",
        "-- core:fails=0",
        "-- core:time(secs)=     1.5",
        "-- core:secs/item=     1.5",
        "-- Done:core=490760323",
        "<<PASS>>",
    ]
    lost = "\r\n".join(lines) + "\r\n"
    assert sweep_coremark_pro.parse_workload_perf(lost, "core") == {
        "iterations": None,
        "secs": None,
        "ips": None,
    }
    # A byte lost from the item's first line as well.
    garbled = lost.replace("-- core:UID=", "- core:UID=")
    assert sweep_coremark_pro.parse_workload_perf(garbled, "core")["secs"] is None
    # Everything from the workload's time line to the item's lost at once.
    spliced = "\r\n".join(lines[:4] + lines[9:]) + "\r\n"
    assert "iterations=10\r\n-- core:time(secs)=     1.5\r\n" in spliced
    assert sweep_coremark_pro.parse_workload_perf(spliced, "core")["secs"] is None
    lines.insert(4, "-- core:time(secs)=     2.5")
    intact = "\r\n".join(lines) + "\r\n"
    assert sweep_coremark_pro.parse_workload_perf(intact, "core") == {
        "iterations": 10,
        "secs": 2.5,
        "ips": 4.0,
    }


@pytest.mark.parametrize(
    ("iterations", "total", "each", "expected"),
    [
        ("10", " 1.5e-05", " 1.5e-06", (10, 1.5e-05)),
        ("10", "   1e-05", "   1e-06", (10, 1e-05)),
        ("10", "    12.5", "    1.25", (10, 12.5)),
        # Each time rounded to six digits, in opposite directions.
        ("11", " 1.10001", "     0.1", (11, 1.10001)),
        # A zero time, which cannot confirm the iteration count.
        ("10", "       0", "       0", (None, 0.0)),
        # Forms %g never prints.
        ("10", "  1.5e-", " 1.5e-06", (None, None)),
        ("10", "  1.5e-0", " 1.5e-06", (None, None)),
        ("10", "      12.", "     1.2", (None, None)),
        ("10", "     2.5?", "    0.25", (None, None)),
        ("1?", "     2.5", "    0.25", (None, None)),
        # Well-formed values that lost a digit or a decimal point.
        ("10", "     1.5", "    1.25", (None, None)),
        ("10", "     125", "    1.25", (None, None)),
        ("1", "    12.5", "    1.25", (None, None)),
        ("10", "    12.5", "     1.5", (None, None)),
    ],
)
def test_workload_perf_reads_a_damaged_value_as_missing(
    iterations: str, total: str, each: str, expected: tuple[int | None, float | None]
) -> None:
    """Reject damaged values in workload time reports.

    Require a complete %g value at line end and iterations * secs/workload equal
    to time(secs) within six-digit rounding. Reject both values for malformed
    numbers such as "1.5e-" or "12.", or a timing mismatch when "12.5" becomes
    "1.5" or "125". A zero time is reported as 0 with no iteration count.
    """
    lines = [
        "-- Workload:core=490760323",
        "-- core:contexts=1",
        f"-- core:iterations={iterations}",
        f"-- core:time(secs)={total}",
        f"-- core:secs/workload={each}",
        "-- core:workloads/sec=     0.8",
    ]
    perf = sweep_coremark_pro.parse_workload_perf("\r\n".join(lines) + "\r\n", "core")
    assert (perf["iterations"], perf["secs"]) == expected


def _submission_capture(
    name: str, mode: str, count: int, seconds: float
) -> dict[str, Any]:
    verify = mode == "-v1"
    iterations = 1 if verify else count
    lines = [
        f"-- Workload:{name}={sweep_coremark_pro.WORKLOAD_UID[name]}",
        f"-- {name}:time(ns)={round(seconds * 1e6)}",
        f"-- {name}:contexts=1",
        f"-- {name}:workers=1",
        f"-- {name}:iterations={iterations}",
        f"-- {name}:time(secs)={seconds:g}",
        f"-- {name}:secs/workload={seconds / iterations:g}",
        f"-- {name}:workloads/sec={iterations / seconds:g}",
    ]
    if verify:
        lines.append("Info: This run was executed with verification turned on!")
        for i in range(7 if name == "cjpeg-rose7-preset" else 1):
            lines.extend([f"-- item:UID={i}", "-- item:fails=0", "-- item:count=1"])
        if name.startswith("linear_alg"):
            lines.extend(["-- linear_alg-mid:v1=23", "-- linear_alg-mid:v2=23"])
        elif name.startswith("loops"):
            lines.append("-- loops-all-mid:v4=23")
    lines.extend(
        [f"-- Done:{name}={sweep_coremark_pro.WORKLOAD_UID[name]}", "<<PASS>>"]
    )
    return {"serial": "\r\n".join(lines) + "\r\n", "status": "PASS", "loader_exit": 0}


@pytest.mark.parametrize(
    ("mode", "before", "after"),
    [
        ("-v1", ":fails=0", ":fails=1"),
        ("-v1", ":fails=0", ":missing=0"),
        ("-v1", "verification turned on", "performance"),
        ("-v1", ":count=1", ":count=0"),
        ("-v0", "core=490760323", "core=24"),
        ("-v0", ":iterations=3", ":iterations=2"),
        ("-v0", ":time(ns)=10000000", ":time(ns)=9999999"),
        ("-v0", ":contexts=1", ":contexts=2"),
        ("-v0", ":workers=1", ":workers=0"),
        ("-v0", ":time(secs)=", ":time(damaged)="),
        ("-v0", ":workloads/sec=", ":workloads/sec=1"),
        ("-v0", "<<PASS>>", "<<PASS>><<PASS>>"),
        ("-v0", "-- Done", "-- item:ERRORS=1\n-- Done"),
        ("-v0", "-- Done", "-- item:fails=0\n-- Done"),
        ("-v0", "-- Workload", "-- Workload:core=490760323\n-- Workload"),
        ("-v0", ":time(ns)=10000000", ":time(ns)=20000000"),
        ("-v0", ":secs/workload=3", ":secs/workload=4"),
        ("-v1", "-- Done", "-- spare:fails=0\n-- Done"),
    ],
)
def test_submission_rejects_bad_uart(mode: str, before: str, after: str) -> None:
    """A pass marker cannot rescue an invalid report."""
    sample = _submission_capture("core", mode, 3, 10)
    assert before in sample["serial"]
    sample["serial"] = sample["serial"].replace(before, after)
    with pytest.raises(ValueError):
        sweep_coremark_pro.check_sample(sample, "core", mode, 3)


def test_submission_rejects_another_iteration_count() -> None:
    """A consistent report must still match the requested count."""
    sample = _submission_capture("core", "-v0", 2, 10)
    with pytest.raises(ValueError):
        sweep_coremark_pro.check_sample(sample, "core", "-v0", 3)


def test_submission_timer_and_item_limits() -> None:
    """Check both duration floors and all seven JPEG items."""
    check = sweep_coremark_pro.check_sample
    for mode, seconds in [("-v1", 0.001), ("-v0", 10.0)]:
        check(_submission_capture("core", mode, 1, seconds), "core", mode, 1)
        with pytest.raises(ValueError):
            check(
                _submission_capture("core", mode, 1, seconds - 0.00001), "core", mode, 1
            )
    jpeg = "cjpeg-rose7-preset"
    sample = _submission_capture(jpeg, "-v1", 1, 0.2)
    sample["serial"] = sample["serial"].replace("-- item:fails=0\r\n", "", 1)
    with pytest.raises(ValueError, match="verification"):
        check(sample, jpeg, "-v1", 1)


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "short",
        "build",
        "loader",
        "precision",
        "identifier",
        "tuning",
        "missing",
        "loaded",
        "setting",
        "entry",
        "timer",
        "workload",
        "include",
        "image",
    ],
)
def test_submission_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Use scripted UART and real build stamps for two independent passes."""
    sweep = sweep_coremark_pro
    root = tmp_path / "checkout"
    app = root / "sw/apps/coremark_pro"
    app.mkdir(parents=True)
    output = tmp_path / "results"
    image = tmp_path / "image"
    image.write_bytes(b"example")
    clock = 1_000_000
    modes: list[str] = []
    expected = {}
    for key in ("sw.elf", "sw.txt", "sw_ddr.txt"):
        (app / key).write_bytes(b"application")

    def load(
        repo: Path,
        fd: int,
        board: str,
        alias: str,
        mode: str,
        timeout: float,
        extra: list[str],
        target: str,
        *,
        submission_iters: int,
    ) -> dict[str, Any]:
        assert repo == root and extra == ["--ddr", "--rvy"]
        program = sweep.COREMARK_PRO_PROGRAM_BY_APP[alias]
        name = program.workload
        count = program.iterations_for(board) * 2
        assert count == submission_iters
        index = len(modes)
        modes.append(mode)
        config = {
            "WORKLOAD": name,
            "COREMARK_PRO_OFFICIAL": "1",
            "COREMARK_PRO_RUN_ARGS": f"-c1 -w1 {mode} -i{count}",
            "FPGA_CPU_CLK_FREQ": str(clock),
            "MEM_CONFIG": "ddr",
            "CMP_DIR": "coremark-pro",
            "WORKLOAD_SRC": f"coremark-pro/workloads/{name}/{name}.c",
            "FROST_DEBUG": "0",
            "COREMARK_PRO_CACHE_COUNTERS": "0",
            "COREMARK_PRO_TRACE": "0",
            "FROST_MALLOC_DISABLE_FREE": "0",
            "FROST_MALLOC_GUARD_FREE": "0",
            "FROST_MALLOC_EVICT_FREE": "0",
            "FROST_MEMORY_FENCE_WRITES": "0",
            "CC": sys.executable,
            "BASE_FLAGS": "-O3",
            "MITH_CFLAGS": "-DTIMER_RES_DIVIDER=1000",
            "INTERPOSE_CFLAGS": "-DCOREMARK_PRO_SUBMISSION=1 -DCMP_PGO_TRAINING=0",
            "LDFLAGS": "-static",
            "FROST_CFLAGS": "-O3",
            "ALL_MITH_SRC": "src.c",
        }
        if fault != "missing":
            config["MITH_CFLAGS"] += " " + " ".join(
                sorted(sweep.WORKLOAD_DEFINES[name])
            )
        if fault == "tuning" and index >= 4:
            config["MITH_CFLAGS"] += " -Ofast"
        if fault == "workload" and name == "nnet_test":
            config["MITH_CFLAGS"] += " -ffast-math"
        if fault == "include" and mode == "-v1":
            config["MITH_CFLAGS"] += " -Iother"
        if fault == "setting":
            config["FROST_DEBUG"] = "1"
        if fault == "entry":
            config["INTERPOSE_CFLAGS"] = "-DCMP_PGO_TRAINING=0"
        if fault == "timer":
            config["MITH_CFLAGS"] = config["MITH_CFLAGS"].replace("=1000", "=1000000")
        (app / "sw.elf").write_text(f"temporary name {index}")
        if fault == "loaded" and index == 2:
            (app / "sw_ddr.txt").write_bytes(b"different loaded words")
        if fault == "build" and index == 5:
            config["LDFLAGS"] = "-flto"
        (app / ".frost-build-config.bin").write_text(
            "|".join(f"{k}={v}" for k, v in config.items())
        )
        shift = 0 if index < 36 else 3
        seconds = [0.25, 15, 13, 17][index % 4] + shift
        if fault == "short" and index == 71:
            seconds = 9
        expected[name] = count
        sample = _submission_capture(name, mode, count, seconds)
        if fault == "precision" and name.startswith("loops"):
            sample["serial"] = sample["serial"].replace("v4=23", "v4=47")
        if fault == "identifier":
            sample["serial"] = target + sample["serial"]
        if fault == "loader" and index == 2:
            sample["loader_exit"] = 1
        return sample

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sweep_coremark_pro.py",
            "--repo",
            str(root),
            "--board",
            "x3",
            "--official",
            str(output),
            "--image",
            str(image),
            "--iteration-multiplier",
            "2",
            "--target",
            "private-selector",
        ],
    )
    images = iter(["first", "second" if fault == "image" else "first"])
    monkeypatch.setattr(
        sweep,
        "submission_metadata",
        lambda _args: {
            "clock_hz": clock,
            "image_sha256": next(images),
            "rvy": True,
            "vector": True,
        },
    )
    monkeypatch.setattr(sweep, "serial_holders", lambda _serial: [])
    monkeypatch.setattr(
        sweep, "configure_serial", lambda _serial: os.open(os.devnull, os.O_RDONLY)
    )
    monkeypatch.setattr(sweep, "run_one", load)
    assert sweep.main() == int(bool(fault))
    result = output / "result.json"
    if fault:
        assert all("private-selector" not in p.read_text() for p in output.iterdir())
        assert not result.exists()
        return
    assert modes == ["-v1", "-v0", "-v0", "-v0"] * 18
    assert len(list(output.glob("*.log"))) == 9
    assert output.stat().st_mode & 0o777 == 0o700
    assert all("private-selector" not in p.read_text() for p in output.iterdir())
    record = json.loads(result.read_text())
    for label, column, secs in (
        ("single", "SingleCore", 15),
        ("best", "MultiCore", 18),
    ):
        medians = {name: round(count / secs, 2) for name, count in expected.items()}
        assert record["passes"][label]["medians"] == medians
        mark, missing = sweep.coremark_pro_mark(medians)
        assert not missing and record[column] == round(mark, 2)
    assert record["SingleCore"] != record["MultiCore"]
    scaling = record["MultiCore"] / record["SingleCore"]
    assert record["Scaling"] == pytest.approx(scaling, abs=0.006)
    assert record["Scaling"] != 1


def test_submission_directory_rejects_repo_and_reuse(tmp_path: Path) -> None:
    """Keep all records outside checkouts, including through symlinks."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    (tmp_path / "other/.git").mkdir(parents=True)
    for path in [
        repo / "output",
        alias / "output",
        tmp_path,
        tmp_path / "other/output",
    ]:
        with pytest.raises(ValueError):
            sweep_coremark_pro.submission_directory(path, repo)


def test_submission_metadata_needs_the_pinned_clean_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse another checkout, local edits and another benchmark revision."""
    sweep = sweep_coremark_pro
    repo = tmp_path / "checkout"
    suite = repo / "sw/apps/coremark_pro/coremark-pro"
    suite.mkdir(parents=True)
    image = tmp_path / "image"
    image.write_bytes(b"example")

    def git(root: Path, *cmd: str) -> None:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        subprocess.run(
            ["git", *identity, *cmd], cwd=root, check=True, capture_output=True
        )

    (suite / "source.c").write_text("int first;\n")
    for root in (suite, repo):
        git(root, "init", "-q")
        git(root, "add", ".")
        git(root, "commit", "-qm", "start")
    args = SimpleNamespace(
        repo=repo, board="x3", loader_extra=[], image=image, image_commit="HEAD"
    )
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    with pytest.raises(ValueError, match="selected checkout"):
        sweep.submission_metadata(args)
    monkeypatch.setattr(sweep, "REPO_DEFAULT", repo)
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    with pytest.raises(ValueError, match="missing completion record"):
        sweep.submission_metadata(args)
    _record_image(image, "x3")
    assert sweep.submission_metadata(args)["contexts"] == 1
    # The clock is the default design's, unless a VCU118 image's record gives it.
    from fpga.common.vcu118_metadata import write_vcu118_bitstream_metadata

    assert sweep.submission_metadata(args)["clock_hz"] == 322_265_625
    args.board = "vcu118"
    with pytest.raises(ValueError, match="expected board vcu118"):
        sweep.submission_metadata(args)
    args.image = tmp_path / "vcu118_frost.bit"
    args.image.write_bytes(b"recorded")
    write_vcu118_bitstream_metadata(
        args.image, vector=True, vlen=256, cpu_clock_hz=100_000_000
    )
    _record_image(args.image, "vcu118")
    assert sweep.submission_metadata(args)["clock_hz"] == 100_000_000
    args.image.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        sweep.submission_metadata(args)
    args.board, args.image = "x3", image
    (suite / "source.c").write_text("int second;\n")
    with pytest.raises(ValueError, match="clean"):
        sweep.submission_metadata(args)
    git(suite, "commit", "-qam", "edit")
    git(repo, "config", "diff.ignoreSubmodules", "all")
    with pytest.raises(ValueError, match="pinned"):
        sweep.submission_metadata(args)


@pytest.mark.parametrize(
    "options",
    [
        ["--official", "out"],
        ["--official", "out", "--image", "IMAGE", "coremark_pro_core"],
        ["--official", "out", "--image", "IMAGE", "--loader-extra=--debug"],
        ["--official", "out", "--image", "IMAGE", "--iteration-multiplier", "0"],
        ["--official", "out", "--image", "IMAGE", "--timeout", "nan"],
        ["-v0", "--image", "IMAGE"],
    ],
)
def test_submission_refuses_options_before_opening_the_uart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    """A bad command line ends before any load."""
    sweep = sweep_coremark_pro
    image = tmp_path / "image"
    image.write_bytes(b"example")
    command = [str(image) if option == "IMAGE" else option for option in options]
    monkeypatch.setattr(sys, "argv", ["sweep", "--board", "x3", *command])
    monkeypatch.setattr(sweep, "submission_directory", lambda path, _repo: path)
    monkeypatch.setattr(sweep, "submission_metadata", lambda _args: {})
    monkeypatch.setattr(
        sweep, "serial_holders", lambda _serial: pytest.fail("accepted")
    )
    with pytest.raises(SystemExit) as refused:
        sweep.main()
    assert refused.value.code == 2


def test_submission_serial_capture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercise the actual loader boundary with separate UART and loader pipes."""
    sweep = sweep_coremark_pro
    serial, transmit = os.pipe()
    loader, messages = os.pipe()
    os.set_blocking(serial, False)
    report = _submission_capture("core", "-v0", 5, 11)["serial"]
    with os.fdopen(loader, "r") as stream:

        def launch(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            assert cmd[-3:] == ["--ddr", "--coremark-pro-submission-iters", "5"]
            os.write(transmit, b"<<FAIL>>\n")
            os.write(messages, b"FROST_LOAD_COMPLETE\n")

            def poll() -> int:
                os.write(transmit, report.encode())
                return 0

            return SimpleNamespace(stdout=stream, poll=poll, returncode=0)

        monkeypatch.setattr(sweep.subprocess, "Popen", launch)
        try:
            sample = sweep.run_one(
                REPO_ROOT,
                serial,
                "x3",
                "coremark_pro_core",
                "-v0",
                3.0,
                ["--ddr"],
                "placeholder",
                submission_iters=5,
            )
        finally:
            for fd in (serial, transmit, messages):
                os.close(fd)
    assert sample["serial"] == report
    assert sweep.check_sample(sample, "core", "-v0", 5)["iterations"] == 5
    assert capsys.readouterr().out == ""


_LOADER_PATH = REPO_ROOT / "fpga" / "load_software" / "load_software.py"
_SOAK_PATH = REPO_ROOT / "fpga" / "linux_boot_soak.py"
_VIV_PY = (
    "import os, pathlib, signal, subprocess, sys, time\n"
    "d = pathlib.Path(sys.argv[1]); mode = sys.argv[2]\n"
    "def pub(name, text):\n"
    "    p = d / (name + '.tmp'); p.write_text(text); p.replace(d / name)\n"
    "w_code = (\n"
    "    'import os, pathlib, signal, sys, time\\n'\n"
    "    'd = pathlib.Path(sys.argv[1])\\n'\n"
    "    'for s in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM):'\n"
    "    ' signal.signal(s, signal.SIG_IGN)\\n'\n"
    '    \'p = d / "writer.tmp"; p.write_text(f"{os.getpid()}\\\\n");\' '
    "    'p.replace(d / \"writer\")\\n'\n"
    "    'end = time.monotonic() + 20.0\\n'\n"
    "    'while time.monotonic() < end and not (d / \"stop\").exists():\\n'\n"
    '    \'    with (d / "w").open("a") as f: f.write("w\\\\n")\\n\'\n'
    "    '    time.sleep(0.05)\\n'\n"
    ")\n"
    "h_code = (\n"
    "    'import os, pathlib, sys, time\\n'\n"
    "    'd = pathlib.Path(sys.argv[1])\\n'\n"
    '    \'blk = [l for l in open("/proc/self/status") if l.startswith("SigBlk")][0]\\n\'\n'
    '    \'p = d / "blk.tmp"; p.write_text(blk); p.replace(d / "blk")\\n\'\n'
    '    \'p = d / "hw.tmp"; p.write_text(f"{os.getpid()}\\\\n");\' '
    "    'p.replace(d / \"hw\")\\n'\n"
    "    'end = time.monotonic() + 20.0\\n'\n"
    "    'while time.monotonic() < end and not (d / \"stop\").exists():' "
    "    ' time.sleep(0.05)\\n'\n"
    ")\n"
    "subprocess.Popen(\n"
    "    [sys.executable, '-c', w_code, str(d)],\n"
    "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    ")\n"
    "subprocess.Popen(\n"
    "    [sys.executable, '-c', h_code, str(d)],\n"
    "    start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    ")\n"
    "pub('leader', f'{os.getpid()}\\n')\n"
    "end = time.monotonic() + 20.0\n"
    "while time.monotonic() < end and not (d / 'stop').exists():\n"
    "    if mode != 'hold' and (d / 'go').exists():\n"
    "        raise SystemExit(0 if mode == 'exit0' else 3)\n"
    "    time.sleep(0.02)\n"
)
_LOADER_DRIVER = (
    "import importlib.util, os, pathlib, signal, sys\n"
    "for s in (signal.SIGHUP, signal.SIGQUIT, signal.SIGTERM):\n"
    "    signal.signal(s, signal.SIG_DFL)\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "signal.pthread_sigmask(signal.SIG_SETMASK, set())\n"
    "mode = sys.argv[2]\n"
    "if mode == 'ign_hup': signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
    "if mode == 'chld': signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
    "if mode == 'block_term':\n"
    "    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
    "spec = importlib.util.spec_from_file_location('loader_sut', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(mod)\n"
    "if mode == 'eio':\n"
    "    real = os.waitid\n"
    "    inject = pathlib.Path(sys.argv[5]) / 'inject_eio'\n"
    "    def bad(*a):\n"
    "        if inject.exists(): raise OSError(5, 'EIO')\n"
    "        return real(*a)\n"
    "    os.waitid = bad\n"
    "mod.run_vivado(sys.argv[3:])\n"
    "if mode == 'chld':\n"
    "    assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN\n"
    "if mode == 'block_term':\n"
    "    assert signal.SIGTERM in signal.sigpending()\n"
    "    print('TERM-PENDING', flush=True)\n"
    "print('RETURNED', flush=True)\n"
)
_SOAK_WRAP = (
    "import signal, subprocess, sys\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "try:\n"
    "    subprocess.run(sys.argv[1:])\n"
    "except KeyboardInterrupt:\n"
    "    print('SOAK-INT', flush=True)\n"
)
_SOAK_DRIVER = (
    "import importlib.util, pathlib, signal, sys\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "spec = importlib.util.spec_from_file_location('soak_sut', sys.argv[1])\n"
    "soak = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(soak)\n"
    "soak.REPO_ROOT = pathlib.Path(sys.argv[2])\n"
    "rc = soak.run_load('x3', '')\n"
    "print(f'SOAK-RC={rc}', flush=True)\n"
)


def _wait_until(predicate: Any, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _wait_pidfd_dead(fd: int, timeout_s: float) -> bool:
    return bool(select.select([fd], [], [], timeout_s)[0])


def _open_owned_pidfd(path: Path, marker: str) -> int | None:
    try:
        pid = int(path.read_text().strip())
        fd = os.pidfd_open(pid, 0)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return None
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_text(errors="replace")
    except FileNotFoundError:
        os.close(fd)
        return None
    if marker not in cmdline:
        os.close(fd)
        return None
    return fd


def _cleanup_vivado_case(
    tmp_path: Path, proc: subprocess.Popen[str], fds: dict[str, int]
) -> None:
    (tmp_path / "stop").touch()
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
    marker = str(tmp_path)
    for name in ("writer", "hw", "leader", "loader_pid"):
        if name not in fds:
            fd = _open_owned_pidfd(tmp_path / name, marker)
            if fd is not None:
                fds[name] = fd
    survivors: list[str] = []
    for name, fd in list(fds.items()):
        try:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if not _wait_pidfd_dead(fd, 2.0):
            survivors.append(name)
        os.close(fd)
        fds.pop(name, None)
    assert not survivors, f"cleanup left alive: {survivors}"


@contextlib.contextmanager
def _vivado_case(tmp_path: Path, cmd: list[str]) -> Any:
    fds: dict[str, int] = {}
    proc = subprocess.Popen(
        cmd,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        w_file = tmp_path / "w"
        ready = _wait_until(
            lambda: (
                (tmp_path / "writer").exists()
                and (tmp_path / "hw").exists()
                and (tmp_path / "blk").exists()
                and (tmp_path / "leader").exists()
                and w_file.exists()
                and w_file.stat().st_size > 0
            )
        )
        assert ready, "stand-in did not become ready"
        for name in ("writer", "hw"):
            fd = _open_owned_pidfd(tmp_path / name, str(tmp_path))
            assert fd is not None, f"missing pidfd for {name}"
            fds[name] = fd
        yield proc, fds["writer"], fds["hw"]
    finally:
        _cleanup_vivado_case(tmp_path, proc, fds)


def _driver_cmd(
    tmp_path: Path, mode: str, viv: str, *, wrap: bool = False
) -> list[str]:
    viv_script = tmp_path / "viv.py"
    viv_script.write_text(_VIV_PY)
    cmd = [
        sys.executable,
        "-c",
        _LOADER_DRIVER,
        str(_LOADER_PATH),
        mode,
        sys.executable,
        str(viv_script),
        str(tmp_path),
        viv,
    ]
    return [sys.executable, "-c", _SOAK_WRAP, *cmd] if wrap else cmd


@pytest.mark.parametrize(
    ("name", "mode", "viv", "wrap"),
    [
        ("term", "n", "hold", False),
        ("int", "n", "hold", False),
        ("hup", "n", "hold", False),
        ("group_int_soak", "n", "hold", True),
        ("term_twice", "n", "hold", False),
        ("normal_exit", "n", "exit0", False),
        ("exit_3", "n", "exit3", False),
        ("term_at_leader_exit", "n", "exit0", False),
        ("sigchld_ignored_exit", "chld", "exit0", False),
        ("waitid_eio", "eio", "hold", False),
        ("hup_ignored_then_term", "ign_hup", "hold", False),
        ("term_blocked_by_caller", "block_term", "exit0", False),
    ],
)
def test_run_vivado_cases(
    tmp_path: Path, name: str, mode: str, viv: str, wrap: bool
) -> None:
    """Exercise stop signals, exits, errors, SIGCHLD, blocked TERM, and server mask."""
    with _vivado_case(tmp_path, _driver_cmd(tmp_path, mode, viv, wrap=wrap)) as (
        proc,
        writer_fd,
        hw_fd,
    ):
        started = time.monotonic()
        if name == "term":
            proc.send_signal(signal.SIGTERM)
        elif name == "int":
            proc.send_signal(signal.SIGINT)
        elif name == "hup":
            proc.send_signal(signal.SIGHUP)
        elif name == "group_int_soak":
            os.killpg(proc.pid, signal.SIGINT)
        elif name == "term_twice":
            proc.send_signal(signal.SIGTERM)
            proc.send_signal(signal.SIGTERM)
        elif name in ("normal_exit", "exit_3", "sigchld_ignored_exit"):
            (tmp_path / "go").touch()
        elif name == "term_at_leader_exit":
            (tmp_path / "go").touch()
            proc.send_signal(signal.SIGTERM)
        elif name == "waitid_eio":
            (tmp_path / "inject_eio").touch()
            proc.send_signal(signal.SIGCHLD)
        elif name == "hup_ignored_then_term":
            w_file = tmp_path / "w"
            before = w_file.stat().st_size
            proc.send_signal(signal.SIGHUP)
            assert _wait_until(lambda: w_file.stat().st_size > before, 1.0)
            assert proc.poll() is None
            proc.send_signal(signal.SIGTERM)
        elif name == "term_blocked_by_caller":
            proc.send_signal(signal.SIGTERM)
            (tmp_path / "go").touch()
        out, err = proc.communicate(timeout=3)
        assert time.monotonic() - started < 3.0
        assert _wait_pidfd_dead(writer_fd, 2.0)
        assert not _wait_pidfd_dead(hw_fd, 0)
        expected_blk = (
            "0000000000004000"
            if name == "term_blocked_by_caller"
            else "0000000000000000"
        )
        assert (tmp_path / "blk").read_text().split()[1] == expected_blk
        if name in ("term", "term_twice", "hup_ignored_then_term"):
            assert proc.returncode == -signal.SIGTERM
        elif name == "int":
            assert proc.returncode == -signal.SIGINT
        elif name == "hup":
            assert proc.returncode == -signal.SIGHUP
        elif name == "group_int_soak":
            assert proc.returncode == 0 and "SOAK-INT" in out
        elif name in ("normal_exit", "sigchld_ignored_exit"):
            assert proc.returncode == 0 and "RETURNED" in out
        elif name == "term_blocked_by_caller":
            assert proc.returncode == 0 and "RETURNED" in out and "TERM-PENDING" in out
        elif name == "exit_3":
            assert (
                proc.returncode == 1
                and "CalledProcessError" in err
                and "exit status 3" in err
            )
        elif name == "term_at_leader_exit":
            assert proc.returncode in (-signal.SIGTERM, 0)
        elif name == "waitid_eio":
            assert proc.returncode == 1 and "OSError" in err


def test_finish_loader_stops_loader_and_vivado_group(tmp_path: Path) -> None:
    """finish_loader leaves the loader at -15 and ends Vivado's writer."""
    with _vivado_case(tmp_path, _driver_cmd(tmp_path, "n", "hold")) as (
        proc,
        writer_fd,
        hw_fd,
    ):
        assert sweep_coremark_pro.finish_loader(proc, False) == "TIMEOUT"
        assert proc.returncode == -signal.SIGTERM
        assert _wait_pidfd_dead(writer_fd, 2.0)
        assert not _wait_pidfd_dead(hw_fd, 0)
        assert (tmp_path / "blk").read_text().split()[1] == "0000000000000000"


def test_run_vivado_wakes_on_sigchld_exit(tmp_path: Path) -> None:
    """Exit wake waits on a real SIGCHLD handshake and reports wait status."""
    release = tmp_path / "release"
    script = (
        "import importlib.util, pathlib, signal, subprocess, sys\n"
        "for s in (signal.SIGHUP, signal.SIGQUIT, signal.SIGTERM):\n"
        "    signal.signal(s, signal.SIG_DFL)\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
        "signal.pthread_sigmask(signal.SIG_SETMASK, set())\n"
        "spec = importlib.util.spec_from_file_location('loader_sut', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "release = pathlib.Path(sys.argv[2])\n"
        "real = signal.sigwaitinfo\n"
        "seen = []\n"
        "def record(sigset):\n"
        "    release.touch()\n"
        "    ev = real(sigset)\n"
        "    seen.append(ev.si_signo)\n"
        "    return ev\n"
        "signal.sigwaitinfo = record\n"
        "child = (\n"
        "    'import pathlib, sys, time\\n'\n"
        "    'r = pathlib.Path(sys.argv[1])\\n'\n"
        "    'end = time.monotonic() + 10.0\\n'\n"
        "    'while time.monotonic() < end and not r.exists(): time.sleep(0.01)\\n'\n"
        "    'raise SystemExit(7)\\n'\n"
        ")\n"
        "try:\n"
        "    mod.run_vivado([sys.executable, '-c', child, str(release)])\n"
        "except subprocess.CalledProcessError as exc:\n"
        "    assert exc.returncode == 7\n"
        "    assert signal.SIGCHLD in seen\n"
        "else:\n"
        "    raise AssertionError('expected CalledProcessError')\n"
    )
    subprocess.run(
        [sys.executable, "-c", script, str(_LOADER_PATH), str(release)],
        check=True,
        timeout=15,
    )


@pytest.mark.parametrize("interrupts", [1, 2, 3])
def test_linux_boot_soak_waits_for_paused_loader(
    tmp_path: Path, interrupts: int
) -> None:
    """Repeated Ctrl-C waits for a paused loader to kill Vivado before exit -2."""
    viv_script = tmp_path / "viv.py"
    viv_script.write_text(_VIV_PY)
    shim = tmp_path / "fpga" / "load_software" / "load_software.py"
    shim.parent.mkdir(parents=True)
    shim.write_text(
        "import importlib.util, os, pathlib, signal, sys\n"
        "for s in (signal.SIGHUP, signal.SIGQUIT, signal.SIGTERM):\n"
        "    signal.signal(s, signal.SIG_DFL)\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
        "signal.pthread_sigmask(signal.SIG_SETMASK, set())\n"
        f"root = pathlib.Path({str(tmp_path)!r})\n"
        "p = root / 'loader_pid.tmp'; p.write_text(f'{os.getpid()}\\n');"
        " p.replace(root / 'loader_pid')\n"
        f"spec = importlib.util.spec_from_file_location('loader_sut', {str(_LOADER_PATH)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"mod.run_vivado([{sys.executable!r}, {str(viv_script)!r}, str(root), 'hold'])\n"
    )
    cmd = [sys.executable, "-c", _SOAK_DRIVER, str(_SOAK_PATH), str(tmp_path)]
    with _vivado_case(tmp_path, cmd) as (proc, writer_fd, hw_fd):
        assert _wait_until(lambda: (tmp_path / "loader_pid").exists())
        loader_pid = int((tmp_path / "loader_pid").read_text().strip())
        try:
            os.kill(loader_pid, signal.SIGSTOP)
            assert _wait_until(
                lambda: (
                    Path(f"/proc/{loader_pid}/stat")
                    .read_text()
                    .rsplit(")", 1)[1]
                    .split()[0]
                    == "T"
                ),
                1.0,
            )
            for idx in range(interrupts):
                os.killpg(proc.pid, signal.SIGINT)
                time.sleep(0.35 if idx + 1 < interrupts else 0.45)
            assert proc.poll() is None
        finally:
            try:
                os.kill(loader_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        proc.communicate(timeout=5)
        assert proc.returncode == -signal.SIGINT
        assert _wait_pidfd_dead(writer_fd, 2.0)
        assert not _wait_pidfd_dead(hw_fd, 0)
        assert (tmp_path / "blk").read_text().split()[1] == "0000000000000000"


def test_linux_boot_soak_sigint_ignored_and_restored(tmp_path: Path) -> None:
    """run_load keeps SIG_IGN ignored and restores custom SIGINT handlers."""
    shim = tmp_path / "fpga" / "load_software" / "load_software.py"
    shim.parent.mkdir(parents=True)
    shim.write_text("import os, signal\nos.kill(os.getppid(), signal.SIGINT)\n")
    script = (
        "import importlib.util, pathlib, signal, sys\n"
        "spec = importlib.util.spec_from_file_location('soak_sut', sys.argv[1])\n"
        "soak = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(soak)\n"
        "soak.REPO_ROOT = pathlib.Path(sys.argv[2])\n"
        "if sys.argv[3] == 'ignore':\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "    assert soak.run_load('x3', '') == 0\n"
        "    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN\n"
        "else:\n"
        "    def prev(_s, _f): raise AssertionError('prev called')\n"
        "    signal.signal(signal.SIGINT, prev)\n"
        "    try:\n"
        "        soak.run_load('x3', '')\n"
        "    except KeyboardInterrupt:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError('expected KeyboardInterrupt')\n"
        "    assert signal.getsignal(signal.SIGINT) is prev\n"
    )
    for mode in ("ignore", "restore"):
        subprocess.run(
            [sys.executable, "-c", script, str(_SOAK_PATH), str(tmp_path), mode],
            check=True,
            timeout=10,
        )


def test_linux_boot_soak_output_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """run_load stays quiet on success and prints the final 2,000 chars on failure."""
    spec = importlib.util.spec_from_file_location("frost_soak_test", _SOAK_PATH)
    assert spec is not None and spec.loader is not None
    soak: Any = importlib.util.module_from_spec(spec)
    saved = sys.path.copy()
    try:
        spec.loader.exec_module(soak)
    finally:
        sys.path[:] = saved
    soak.REPO_ROOT = tmp_path
    shim = tmp_path / "fpga" / "load_software" / "load_software.py"
    shim.parent.mkdir(parents=True)
    out_text = "O" + "a" * 2500 + "TAILOUT"
    err_text = "E" + "b" * 2500 + "TAILERR"
    shim.write_text(
        "import sys\n"
        f"sys.stdout.write({out_text!r})\n"
        f"sys.stderr.write({err_text!r})\n"
        "raise SystemExit(3 if 'fail' in sys.argv else 0)\n"
    )
    assert soak.run_load("x3", "") == 0
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert soak.run_load("x3", "fail") == 3
    captured = capsys.readouterr()
    assert captured.out == out_text[-2000:] + err_text[-2000:]
    assert captured.err == ""
