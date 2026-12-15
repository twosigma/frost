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

"""Capture invariants: physical geometry, dependency chains and optional service."""

from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import subprocess
import sys

import pytest

from test_perf_model import _load, model
from test_perf_workloads import memory_ancestors
from test_perf_memory import advance, transaction

capture = _load("capture_workloads.py", "frost_capture_workloads_test")
results = _load("tools/capture_results.py", "frost_capture_results_test")


@pytest.mark.parametrize("shift", [0, 3])
def test_conflict_passes_are_unique_and_in_one_bank(shift: int) -> None:
    """Eight passes use new columns instead of rereading an L2-resident set."""
    addresses = capture.load_addresses("row_conflicts", shift)
    assert len(addresses) == 16384 >> shift
    assert len({a // 64 for a in addresses}) == len(addresses)
    assert {a & 511 for a in addresses} == {0}
    assert max(addresses) < 0x90000000


@pytest.mark.parametrize("shift", [0, 3])
def test_bank_groups_use_seven_sets_and_fresh_lines(shift: int) -> None:
    """The seven loads fit the load endpoints and cannot exhaust one L1 set."""
    for name, banks in [("seven_banks", 7), ("one_bank", 1)]:
        addresses = capture.load_addresses(name, shift)
        assert len(set(addresses)) == len(addresses)
        sets = ((128 << 10) >> shift) // (4 * 32)
        for start in range(0, len(addresses), 7):
            group = addresses[start : start + 7]
            assert len({a // 32 % sets for a in group}) == 7
            assert len({a >> 6 & 7 for a in group}) == banks


@pytest.mark.parametrize("shift", [0, 1, 2, 3])
def test_bank_patterns_always_change_the_open_row(shift: int) -> None:
    """Both variants need a new row on every access to each participating bank."""
    for name in ("seven_banks", "one_bank"):
        active_rows: dict[int, int] = {}
        addresses = capture.load_addresses(name, shift)
        for address in addresses:
            bank, row = (address >> 6) & 7, address >> 16
            assert active_rows.get(bank) != row
            active_rows[bank] = row
        assert max(addresses) < capture.address(0x83000000, shift)


def test_l2_warm_pass_starts_with_clean_priming() -> None:
    """A preceding dirty group cannot alter the L2 warm-pass starting state."""
    phases = capture.build_preparation(model.ProgramBuilder, "chase_l2", 3)
    assert [phase.name for phase in phases] == ["prime_clean", "warm_l2"]
    assert all(phase.drain_after for phase in phases)


def test_offset_and_chase_dependency() -> None:
    """The offset stays one line and each chase consumes the preceding load."""
    ops = capture.build_capture(model.ProgramBuilder(), "copy_offset_h1", 3)
    stores = [op for op in ops if op.kind == "store"]
    assert stores[0].data_address == 0x83012040
    ops = capture.build_capture(model.ProgramBuilder(), "chase_dram", 3)
    loads = [op for op in ops if op.kind == "load"]
    assert (
        loads[0].data_address == 0x84000000 + (capture.SEED & ((8 << 20) // 8 - 1)) * 8
    )
    for previous, following in zip(loads, loads[1:]):
        assert previous.op_id in memory_ancestors(ops, following)


def test_dma_schedule_has_bounded_regions_and_drain() -> None:
    """Continuous fills stay below priming; periodic bursts keep their duty."""
    continuous = capture.dma_schedule("copy_dma_h1", 3, 3)
    assert continuous["dst"] + continuous["bytes"] <= capture.address(0x90000000, 3)
    periodic = capture.dma_schedule("stride16_dmap", 3)
    assert periodic["period"] == periodic["start"] == 131072
    assert periodic["bytes"] == 2048
    assert periodic["bytes"] * 32768 == periodic["period"] * 512
    assert periodic["abort_at_window_end"] and continuous["abort_at_window_end"]


def test_second_half_preparation_includes_the_initial_victims() -> None:
    """The preceding half must itself start with the specified priming lines."""
    phases = capture.build_preparation(model.ProgramBuilder, "read_steady_h2", 3)
    assert [phase.name for phase in phases] == ["prime_clean", "read_steady_h1"]
    assert all(phase.drain_after for phase in phases)
    loads = [
        op.data_address
        for phase in phases
        for op in phase.operations
        if op.kind == "load"
    ]
    assert loads[0] == capture.address(0x90000000, 3)
    assert loads[-1] == capture.address(0x9E000000, 3) + (4 << 20 >> 3) - 8


@pytest.mark.parametrize("write_latency,expected", [(None, 80), (7, 7), (160, 160)])
def test_write_response_service_is_independent(
    write_latency: int | None, expected: int
) -> None:
    """A measured response affects only writes; the default retains read service."""
    loop = model.EventLoop()
    controller = model.SingleChannelDdrController(
        loop, model.DdrConfig(latency_cycles=80, write_latency_cycles=write_latency)
    )
    results: list[tuple[int, int, bool]] = []
    assert controller.submit(transaction(loop, results, 0, 0))
    assert controller.submit(transaction(loop, results, 1, 64, write=True))
    advance(loop, 180)
    assert sorted(results) == [(0, 80, True), (1, expected, True)]


def test_capture_registry_is_opt_in() -> None:
    """Require an individual BRAM verdict for each independent mask."""
    from test_run_cocotb import TEST_REGISTRY

    entries = {
        name: entry
        for name, entry in TEST_REGISTRY.items()
        if entry.app_name in {"copy_pair", "dram_timing"}
    }
    assert entries.keys() == results.MASKS.keys()
    for name, entry in entries.items():
        app = name.split("_main_")[0]
        assert entry.app_name == app
        assert not entry.include_in_pytest and not entry.rerun_after_reset
        assert entry.required_cases == ("test_real_program",)
        env = dict(entry.extra_env)
        assert env["FROST_COCOTB_MEM_CONFIG"] == "bram"
        assert env["COCOTB_MAX_CYCLES"] == "120000000"
        assert env["FROST_CAPTURE_SERVICE_CHECK"] == "1"
        assert env["FROST_CAPTURE_REQUIRE_DMA"] == str(int("_main_dma_" in name))
        macro = app.upper()
        assert env["EXTRA_CFLAGS"] == (
            f"-D{macro}_SHIFT=3 -D{macro}_KERNELS=0x{results.MASKS[name]:03x}"
        )


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        (None, None),
        ("pending_writeback", "earlier writeback survived quiescence"),
        ("second_drain_missing", "capture window has no preceding drain"),
        ("pause_shifted", "prefetch pause event lost or shifted"),
        ("second_end_missing", "incomplete capture"),
    ],
)
def test_service_monitor_requires_each_window_to_drain(
    monkeypatch: pytest.MonkeyPatch, fault: str | None, message: str | None
) -> None:
    """Drive retired markers and independently corrupt one monitor input."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "verif"))
    from cocotb_tests.capture_service import CaptureServiceMonitor

    monkeypatch.delenv("FROST_CAPTURE_REQUIRE_DMA", raising=False)
    symbols = {"capture_quiescent": 4, "pair_window_begin": 8, "pair_window_end": 16}
    commit_pc = SimpleNamespace(value=0)
    cpu = SimpleNamespace(
        dbg_commit_valid=SimpleNamespace(value=1),
        dbg_commit_pc=commit_pc,
        dbg_commit_2_valid=SimpleNamespace(value=0),
        dbg_commit_2_pc=SimpleNamespace(value=0),
    )
    writebacks = SimpleNamespace(value=0)
    events = SimpleNamespace(value=0)
    cluster = SimpleNamespace(
        gen_coherent_tier=SimpleNamespace(
            pf_pause=SimpleNamespace(value=0),
            home=SimpleNamespace(wb_valid_q=writebacks),
        ),
        o_l2_write_perf_events=events,
    )
    dut = SimpleNamespace(
        cpu_and_memory_subsystem=SimpleNamespace(
            cpu=SimpleNamespace(
                cluster_memory=cluster, hart=SimpleNamespace(cpu_inst=cpu)
            )
        )
    )

    def symbol_code(name: str, app: str) -> dict[int, tuple[int, int]]:
        assert app == "dram_timing"
        return {symbols[name]: (0x8082, 16)} if name in symbols else {}

    monitor = CaptureServiceMonitor(dut, "dram_timing", symbol_code)
    # Two drains for the first window cannot substitute for one in the second.
    retirements = [4, 4, 8, 12, 16, 4, 8, 12, 16]
    with pytest.raises(AssertionError, match=message) if message else nullcontext():
        for cycle, pc in enumerate(retirements):
            if cycle == 5 and fault == "second_drain_missing":
                continue
            if cycle == 8 and fault == "second_end_missing":
                continue
            writebacks.value = int(fault == "pending_writeback" and cycle == 5)
            events.value = (1 << 9) if fault == "pause_shifted" and cycle == 1 else 0
            commit_pc.value = pc
            monitor.sample(cycle)
        monitor.finish()
        assert len(monitor.windows) == 2 and monitor.quiescent_checks == 3


def _capture_log(
    names: tuple[str, ...], header: str = "COPY_PAIR shift=3 kernels=1"
) -> str:
    """Make a complete capture without duplicating real service observations."""
    rows = ["CAPTURE pc_count=141 framing=2", header]
    if any("_dmap" in name for name in names):
        rows.append("DMA_PERIODIC period=131072 bytes=2048")
    for name in names:
        rows.append(
            f"PAIR kernel={name} bytes=65536 moved=131072 cycles=100 instret=80 "
            "hpm3=1 hpm4=0 hpm5=2 hpm6=3 hpm7=4 hpm8=5 dma_lines=0 "
            "dma_busy_end=0 isr_cycles=0 refused_starts=0 pc=" + ",".join(["0"] * 141)
        )
    return "\n".join([*rows, "<<PASS>>", ""])


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text.replace("141", "134", 1),
        lambda text: text.replace("copy_dirty", "wrong_kernel"),
        lambda text: text.replace("cycles=100", "cycles=0", 1),
        lambda text: text.replace("<<PASS>>", "<<FAIL>>"),
        lambda text: "\n".join(
            line for line in text.splitlines() if "copy_dirty" not in line
        ),
        lambda text: text.replace("pc=0,0,", "pc=", 1),
        lambda text: text.replace(" hpm8=5", "", 1),
    ],
)
def test_capture_rejects_partial_or_mismatched_results(
    tmp_path: Path, damage: Callable[[str], str]
) -> None:
    """A success marker alone cannot admit incomplete or misidentified data."""
    path = tmp_path / "capture.log"
    complete = _capture_log(("copy_clean", "copy_dirty"))
    path.write_text(complete)
    assert len(results.read_capture(path)["records"]) == 2
    path.write_text(damage(complete))
    with pytest.raises(ValueError):
        results.read_capture(path)


def test_refresh_capture_requires_complete_samples(tmp_path: Path) -> None:
    """Keep the tail observations in the artifact and reject truncated samples."""
    path = tmp_path / "capture.log"
    text = _capture_log(("refresh_samples",), "DRAM_TIMING shift=3 kernels=10")
    hist = "HIST bins=512 overflow=0 values=" + ",".join(["2048", *["0"] * 511])
    samples = "DELTAS count=2048 values=" + ",".join(["0"] * 2048)
    path.write_text(text + hist + "\n" + samples + "\n")
    assert len(results.read_capture(path)["samples"]["deltas"]) == 2048
    path.write_text(text + hist + "\n")
    with pytest.raises(ValueError, match="missing samples"):
        results.read_capture(path)


def test_interrupt_gate_uses_the_complete_handler_bound(tmp_path: Path) -> None:
    """A small body count cannot hide expensive interrupt entry and return."""
    path = tmp_path / "capture.log"
    names = results.COPY_GROUPS[7]
    text = _capture_log(names, "COPY_PAIR shift=3 kernels=80").replace(
        "cycles=100", "cycles=100000"
    )
    path.write_text(text)
    assert all(
        r["periodic_duty_valid"] is None for r in results.read_capture(path)["records"]
    )
    observations = "\n".join(
        f"CAPTURE_ISR window={i} interrupts=3 cycles={500 if i == 0 else 499}"
        for i in range(len(names))
    )
    path.write_text(text + observations + "\n")
    rows = results.read_capture(path)["records"]
    assert rows[0]["periodic_duty_valid"] is False
    assert all(row["periodic_duty_valid"] for row in rows[1:])


@pytest.mark.parametrize("elapsed,valid", [(65536, True), (65537, False)])
def test_interrupt_gate_reserves_steady_margin(
    tmp_path: Path, elapsed: int, valid: bool
) -> None:
    """The exact 20% reserve applies to complete periods without edge dilution."""
    path = tmp_path / "capture.log"
    text = _capture_log(results.COPY_GROUPS[7], "COPY_PAIR shift=3 kernels=80")
    text = text.replace("cycles=100", f"cycles={126 * 131072 - 1}")
    text += "".join(
        f"CAPTURE_ISR window={i} interrupts=125 cycles={elapsed}\n" for i in range(6)
    )
    path.write_text(text)
    rows = results.read_capture(path)["records"]
    assert all(row["handler_duty_upper_bound"] < 0.004 for row in rows)
    assert all(row["periodic_duty_valid"] is valid for row in rows)
    assert rows[0]["handler_steady_duty_upper_bound"] == elapsed / (125 * 131072)
    assert rows[0]["handler_duty_headroom"] == 1 - elapsed * 200 / (125 * 131072)


@pytest.mark.parametrize("count,elapsed", [(0, 0), (3, 1950)])
def test_interrupt_gate_rejects_empty_or_edge_disguised_windows(
    tmp_path: Path, count: int, elapsed: int
) -> None:
    """A partial period cannot hide expensive interrupts or replace an observation."""
    path = tmp_path / "capture.log"
    text = _capture_log(results.COPY_GROUPS[7], "COPY_PAIR shift=3 kernels=80")
    text = text.replace("cycles=100", f"cycles={4 * 131072 - 192}")
    text += "".join(
        f"CAPTURE_ISR window={i} interrupts={count} cycles={elapsed}\n"
        for i in range(6)
    )
    path.write_text(text)
    rows = results.read_capture(path)["records"]
    assert all(row["handler_duty_upper_bound"] < 0.004 for row in rows)
    assert all(row["periodic_duty_valid"] is False for row in rows)
    assert results.assess([results.read_capture(path)], 1)["exit_code"] == 1


def test_combined_capture_accepts_zero_interrupts_in_other_groups(
    tmp_path: Path,
) -> None:
    """The observer emits a record for every window when a periodic group is enabled."""
    path = tmp_path / "capture.log"
    names = results.COPY_GROUPS[0] + results.COPY_GROUPS[7]
    text = _capture_log(names, "COPY_PAIR shift=3 kernels=81")
    text = text.replace("cycles=100", "cycles=262144")
    text += "".join(
        f"CAPTURE_ISR window={i} interrupts={int(i >= 2)} cycles={400 if i >= 2 else 0}\n"
        for i in range(8)
    )
    path.write_text(text)
    assert results.assess([results.read_capture(path)], 1)["exit_code"] == 0
    path.write_text(text.replace("window=0 interrupts=0", "window=0 interrupts=1"))
    with pytest.raises(ValueError, match="inconsistent interrupt"):
        results.read_capture(path)


def _firmware_duty_log() -> str:
    """Represent the firmware's complete periodic UART output."""
    text = _capture_log(results.COPY_GROUPS[7], "COPY_PAIR shift=0 kernels=80")
    text = text.replace("cycles=100", "cycles=262144")
    return text + "".join(
        f"CAPTURE_DUTY kernel={name} method=deadline_resume_v1 "
        "interrupts=1 cycles=400 clock_ok=1\n"
        for name in results.COPY_GROUPS[7]
    )


def test_firmware_duty_needs_no_simulation_observer(tmp_path: Path) -> None:
    """A UART-only capture establishes the unchanged whole-interrupt duty gate."""
    path = tmp_path / "native.log"
    path.write_text(_firmware_duty_log())
    capture = results.read_capture(path)
    assert capture["periodic_measurement"] == "deadline_resume_v1"
    assert results.assess([capture] * 5, 5)["exit_code"] == 0
    for row in capture["records"]:
        assert row["handler_cycles_upper_bound"] == 400
        assert row["handler_duty_source"] == "deadline_resume_v1"


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text.replace("clock_ok=1", "clock_ok=0", 1),
        lambda text: text.replace("deadline_resume_v1", "body_only", 1),
        lambda text: text.replace("CAPTURE_DUTY kernel=copy_dmap_h1", "BROKEN", 1),
        lambda text: text.replace(
            "kernel=copy_dmap_h2 method", "kernel=copy_dmap_h1 method", 1
        ),
        lambda text: text.replace("isr_cycles=0", "isr_cycles=401", 1),
        lambda text: text.replace(
            "interrupts=1 cycles=400", "interrupts=1 cycles=0", 1
        ),
        lambda text: text + "CAPTURE_DUTY broken\n",
    ],
)
def test_firmware_duty_rejects_incomplete_evidence(
    tmp_path: Path, damage: Callable[[str], str]
) -> None:
    """Reject missing, duplicated, inconsistent or unsupported native bounds."""
    path = tmp_path / "native.log"
    path.write_text(damage(_firmware_duty_log()))
    with pytest.raises(ValueError):
        results.read_capture(path)


@pytest.mark.parametrize(
    "count,elapsed,valid",
    [(1, 524, True), (1, 525, False), (0, 0, False), (1, 1311, False)],
)
def test_firmware_duty_keeps_strict_limits(
    tmp_path: Path, count: int, elapsed: int, valid: bool
) -> None:
    """Native observations retain the window, reserve and positive-count gates."""
    path = tmp_path / "native.log"
    path.write_text(
        _firmware_duty_log().replace(
            "interrupts=1 cycles=400", f"interrupts={count} cycles={elapsed}"
        )
    )
    assert all(
        row["periodic_duty_valid"] is valid
        for row in results.read_capture(path)["records"]
    )


@pytest.mark.parametrize("count,elapsed", [(2, 350), (1, 401)])
def test_firmware_bound_must_cover_independent_request_observer(
    tmp_path: Path, count: int, elapsed: int
) -> None:
    """Reject lost interrupts and intervals smaller than observed service."""
    path = tmp_path / "capture.log"
    text = _firmware_duty_log()
    text += "".join(
        f"CAPTURE_IRQ window={i} interrupts={count} cycles={elapsed}\n"
        for i in range(6)
    )
    path.write_text(text)
    with pytest.raises(ValueError):
        results.read_capture(path)


def test_duty_methods_start_separate_repeat_series(tmp_path: Path) -> None:
    """Missing observations cannot contribute repetitions to a measured series."""
    path = tmp_path / "capture.log"
    path.write_text(_firmware_duty_log())
    measured = results.read_capture(path)
    path.write_text(
        "\n".join(
            line
            for line in _firmware_duty_log().splitlines()
            if not line.startswith("CAPTURE_DUTY")
        )
    )
    missing = results.read_capture(path)
    rows = results.summarize([measured, missing])
    assert len(rows) == 12 and all(row["runs"] == 1 for row in rows)


def test_repetition_spread_keeps_applications_separate() -> None:
    """Identically named chases in different executables are separate series."""
    captures = [
        {
            "application": app,
            "latency": 80,
            "shift": 3,
            "kernel_mask": 1,
            "dma_len_shift": 0,
            "records": [{"kernel": "chase_dram", "cycles": cycles}],
        }
        for app, cycles in [("copy_pair", 100), ("dram_timing", 110)]
    ]
    rows = results.summarize(captures)
    assert len(rows) == 2
    assert all(row["runs"] == 1 and row["spread"] == 0 for row in rows)


@pytest.mark.parametrize(
    "setting",
    ["shift", "kernel_mask", "dma_len_shift", "periodic_period", "periodic_bytes"],
)
def test_repetition_spread_keeps_build_settings_separate(setting: str) -> None:
    """A longer DMA transfer or a changed scale starts a separate repeat series."""
    base: dict[str, Any] = {
        "application": "copy_pair",
        "latency": None,
        "shift": 0,
        "kernel_mask": 0x1FF,
        "dma_len_shift": 0,
        "periodic_period": 131072,
        "periodic_bytes": 2048,
        "records": [{"kernel": "copy_dma_h1", "cycles": 100}],
    }
    changed = {**base, setting: base[setting] + 1}
    assert len(results.summarize([base, changed])) == 2


@pytest.mark.parametrize(
    "gate,expected",
    [
        ("overlap", 1),
        ("refused", 1),
        ("repeat", 3),
        ("variance", 1),
        ("unknown", 4),
        ("valid", 0),
    ],
)
def test_session_gate_exit_codes(tmp_path: Path, gate: str, expected: int) -> None:
    """The operator's final command cannot report success for an unaccepted session."""
    periodic = gate == "unknown"
    names = results.COPY_GROUPS[7 if periodic else 6]
    text = _capture_log(
        names, f"COPY_PAIR shift=0 kernels={'80' if periodic else '40'} dma_len_shift=0"
    )
    if gate != "overlap":
        text = text.replace("dma_busy_end=0", "dma_busy_end=1")
    if gate == "refused":
        text = text.replace("refused_starts=0", "refused_starts=1", 1)
    paths = []
    for run in range(15 if gate == "variance" else 5):
        path = tmp_path / f"run{run}.log"
        data = (
            text.replace("cycles=100", "cycles=120", 1)
            if run == 0 and gate in {"repeat", "variance"}
            else text
        )
        path.write_text(data)
        paths.append(str(path))
    out = tmp_path / "records.json"
    completed = subprocess.run(
        [
            sys.executable,
            results.__file__,
            *paths,
            "--out",
            str(out),
            "--check-gates",
            "--min-runs",
            "5",
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == expected, completed.stdout + completed.stderr
    assert out.is_file()


@pytest.mark.parametrize(
    "schedule",
    [
        "",
        "DMA_PERIODIC period=32768 bytes=512",
        "DMA_PERIODIC period=65536 bytes=1024",
        "DMA_PERIODIC period=131072 bytes=1024",
    ],
)
def test_periodic_capture_requires_the_revised_schedule(
    tmp_path: Path, schedule: str
) -> None:
    """Old and mixed schedules cannot silently enter the revised result set."""
    path = tmp_path / "capture.log"
    text = _capture_log(results.COPY_GROUPS[7], "COPY_PAIR shift=3 kernels=80")
    path.write_text(text.replace("DMA_PERIODIC period=131072 bytes=2048", schedule))
    with pytest.raises(ValueError, match="periodic schedule"):
        results.read_capture(path)


@pytest.mark.parametrize("body,expected", [(49, 4), (50, 1), (51, 1)])
def test_native_periodic_body_can_disprove_the_duty_gate(
    tmp_path: Path, body: int, expected: int
) -> None:
    """Missing whole-handler evidence cannot hide an already excessive lower bound."""
    path = tmp_path / "capture.log"
    text = _capture_log(results.COPY_GROUPS[7], "COPY_PAIR shift=3 kernels=80")
    path.write_text(
        text.replace("cycles=100", "cycles=10000").replace(
            "isr_cycles=0", f"isr_cycles={body}"
        )
    )
    assert results.assess([results.read_capture(path)], 1)["exit_code"] == expected


def test_simulation_requires_observed_window_and_quiescence(tmp_path: Path) -> None:
    """Reject stale framing and profiling readout inside the instruction count."""
    path = tmp_path / "copy_pair_main_pairs_L80.log"
    names = sum(results.COPY_GROUPS[:3], ())
    text = _capture_log(names, "COPY_PAIR shift=3 kernels=7 dma_len_shift=0")
    with pytest.raises(ValueError, match="wrong simulation"):
        path.write_text(text)
        results.read_capture(path)
    observations = "CAPTURE_QUIESCENT checks=6\n" + "".join(
        f"CAPTURE_WINDOW window={i} instret=75\n" for i in range(6)
    )
    path.write_text(text + observations)
    assert results.read_capture(path)["quiescent_checks"] == 6
    path.write_text(text.replace("instret=80", "instret=1100", 1) + observations)
    with pytest.raises(ValueError, match="extra work"):
        results.read_capture(path)
    path.write_text(text.replace("framing=2", "framing=1") + observations)
    with pytest.raises(ValueError, match="framing=2"):
        results.read_capture(path)


@pytest.mark.parametrize(
    ("before", "after", "diagnostic"),
    [
        ("CAPTURE_QUIESCENT checks=6\n", "", "incomplete quiescence"),
        ("CAPTURE_WINDOW window=3 instret=200000\n", "", "incomplete quiescence"),
        ("moved=1048576", "moved=524288", "wrong payload or movement"),
        ("instret=200000", "instret=100", "too few retirements"),
        ("dma_lines=64", "dma_lines=0", "no DMA progress or pause"),
        (
            "CAPTURE_SERVICE paused=200",
            "CAPTURE_SERVICE paused=0",
            "wrong prefetch pause",
        ),
        ("timer_handler=0", "timer_handler=1", "wrong timer handler"),
    ],
)
def test_service_report_checks_work_drain_and_dma(
    tmp_path: Path, before: str, after: str, diagnostic: str
) -> None:
    """Damage a valid report while keeping the program's success marker."""
    path = tmp_path / "simulator.log"
    text = "CAPTURE pc_count=141 framing=2\nCOPY_PAIR shift=3 kernels=40\n"
    counters = "0," * 139 + "200,0"
    for kernel, moved in (
        ("copy_dma_h1", 1048576),
        ("copy_dma_h2", 1048576),
        ("read_dma_h1", 524288),
        ("read_dma_h2", 524288),
        ("stride16_dma", 262144),
        ("stride32_dma", 131072),
    ):
        text += (
            f"PAIR kernel={kernel} bytes=524288 moved={moved} cycles=220000 "
            "instret=200000 hpm3=1 hpm4=0 hpm5=2 hpm6=3 hpm7=4 hpm8=5 "
            f"dma_lines=64 dma_busy_end=1 isr_cycles=0 refused_starts=0 pc={counters}\n"
        )
    text += "<<PASS>>\nCAPTURE_SERVICE paused=200 unpaused=200 timer_handler=0\n"
    text += "CAPTURE_QUIESCENT checks=6\n" + "".join(
        f"CAPTURE_WINDOW window={i} instret=200000\n" for i in range(6)
    )
    case = "copy_pair_main_dma_cont"
    path.write_text(text)
    capture_result = results.read_capture(path, service_case=case)
    assert len(capture_result["records"]) == 6
    assert results.assess([capture_result], 1)["exit_code"] == 0
    with pytest.raises(ValueError, match="wrong simulation group or scale"):
        results.read_capture(path, service_case="copy_pair_main_steady")
    # Keep the two retirement reports in agreement when testing the work floor.
    count = -1 if before == "instret=200000" else 1
    path.write_text(text.replace(before, after, count))
    with pytest.raises(ValueError, match=diagnostic):
        results.read_capture(path, service_case=case)
