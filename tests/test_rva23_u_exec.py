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

"""Exercise signature bounds, every named fault model and the actual leaf bytes."""

import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

import rva23_reference as reference

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests import rva23_common as wire
from cocotb_tests import rva23_u_exec as q0
from cocotb_tests.integration import rva23_memory as external

ROOT = Path(__file__).resolve().parents[1]

PC = {
    "site_split_sd": 0x7000,
    "u_done": 0x1000,
    "s_done": 0x2000,
    "return_m": 0x3000,
    "site_tagged_load": 0x4000,
    **{f"site_{i}": 0x5000 + 4 * i for i in range(len(q0.SITES))},
}


def valid(t: q0.Trial) -> q0.Observation:
    """Make a minimal well-formed observation, including dynamic fields."""
    cause, pc, tval = q0.exception(t, PC)
    m = (
        cause,
        pc,
        tval,
        int(t.supervisor) << 8,
        85,
        9,
        PC["return_m"],
        0,
        0x800 | (int(t.case == 32 and t.phase >= 3) << 21),
        100,
        120,
        *q0.gates(t),
        32,
    )
    events = wire.Events(traps=[(pc, cause), (PC["return_m"], 9)], flush=1)
    if t.case == 13:
        events.traps[:0] = [
            (PC["site_13"] + wire.ALIAS, 4),
            (PC["site_split_sd"] + wire.ALIAS, 6),
        ]
    dest = q0.destinations(t)
    for n, (label, count) in enumerate(q0.required(t).items()):
        events.retired[label] = [(n % 2, dest.get(label))] * count
    if t.op == 10:
        events.retired["published"] = [(0, 1), (1, 2)]
    values = q0.results(t)
    if t.op == 8:
        values = (0xABC0 + t.phase, 110, 0xABC2 + t.phase)
    if t.op == 36 and t.cause == 3:
        values = (110,)
    return q0.Observation(
        m, values, wire.POISON, q0.memory(t) if t.case in q0.MEMORY else b"", events
    )


@pytest.mark.parametrize("trial", q0.TRIALS, ids=lambda t: t.key)
def test_trial(trial: q0.Trial) -> None:
    """Every control needs both a positive observation and its own rejection."""
    obs = valid(trial)
    q0.check(trial, obs, PC)
    if trial.phase == q0.CONTROL_PHASE.get(trial.case, 0):
        q0.challenge(trial, obs, PC)
    obs.meta = (99, *obs.meta[1:])
    with pytest.raises(AssertionError, match=f"^{trial.key} exception"):
        q0.check(trial, obs, PC)


@pytest.mark.parametrize(
    "case,phase,observed",
    [(14, 31, False), (14, 64, True), (17, 0, False), (17, 1, True)],
)
def test_external_controls(case: int, phase: int, observed: bool) -> None:
    """Falsify reservation and writeback evidence separately from U execution."""
    external.challenge_external(case, phase, observed)


def test_wire_format() -> None:
    """Reject stale, short, duplicate, reordered, unaligned and oversized payloads."""
    layout = [wire.Layout(4, 0, 1), wire.Layout(4, 1, 8)]
    size = wire.total_bytes(layout)
    raw = wire.HEADER.pack(0x52564132, 1, 0, 0, 2, size, 0, 0)
    for n in (0, 1):
        raw += wire.RECORD.pack(4, n, 24, n) + bytes(8)
    raw += wire.TRAILER.pack(0xFFFFFFFD, 0x454E4421)
    assert wire.parse(raw, 0, 0, layout) == [b"\0", bytes(8)]
    for pos in (
        0,
        4,
        8,
        12,
        16,
        20,
        24,
        28,
        32,
        36,
        40,
        44,
        49,
        56,
        60,
        64,
        68,
        size - 8,
        size - 1,
    ):
        mutated = bytearray(raw)
        mutated[pos] ^= 1
        with pytest.raises(AssertionError):
            wire.parse(bytes(mutated), 0, 0, layout)
    with pytest.raises(AssertionError, match="size"):
        wire.parse(raw[:-1], 0, 0, layout)
    with pytest.raises(AssertionError, match="signature needs"):
        wire.total_bytes([wire.Layout(1, 0, wire.CAPACITY)])
    dummy = object.__new__(wire.Image)
    dummy.pc = {}
    old = wire.Monitor(None, None, dummy, size, lambda *_: [0xFFFFFFFD, 0x454E4421])
    with pytest.raises(AssertionError, match="old boot trailer"):
        old.check_fresh()


def test_selectors() -> None:
    """Only the matching program, suite and slice can enable this monitor."""
    name = "rva23_u_exec"
    assert wire.select_suite(name, name, "0")
    assert not wire.select_suite("hello_world", None, "0")
    for app, selector, slice_id in (
        (name, None, "0"),
        ("hello_world", name, "0"),
        (name, name, "1"),
        (name, name, ""),
    ):
        with pytest.raises(AssertionError):
            wire.select_suite(app, selector, slice_id)


def test_counter_denial_and_restore() -> None:
    """Check an M-gated U read, an S-only gate and the following open gates."""
    closed = q0.Trial(8, 2)
    denied = valid(closed)
    assert denied.meta[0] == 2 and denied.meta[4] == 85
    assert denied.values == (wire.POISON,)
    assert q0.challenge(closed, denied, PC) == "8/2 exception"
    denied.meta = (*denied.meta[:4], 0, *denied.meta[5:])
    with pytest.raises(AssertionError, match="8/2 denied destination"):
        q0.check(closed, denied, PC)
    supervisor = q0.Trial(8, 5)
    assert supervisor.supervisor and valid(supervisor).values == (0xABC0,)
    assert valid(q0.Trial(9)).meta[13:15] == (15, 15)


@pytest.mark.parametrize(
    ("phase", "env_gates"),
    [(7, (0xD0, 0xF0)), (8, (0xF0, 0xD0)), (9, (0xF0, 0xF0))],
)
def test_cbo_inval_writeback_phases(phase: int, env_gates: tuple[int, int]) -> None:
    """Every permitted cbo.inval phase expects both dirty sectors written back."""
    trial = q0.Trial(17, phase)
    assert trial.op == 41 and trial.cause == 8
    assert q0.gates(trial)[:2] == env_gates
    flushed = bytearray(q0.INITIAL)
    flushed[64:72] = (51).to_bytes(8, "little")
    flushed[96:104] = (52).to_bytes(8, "little")
    expected = bytes(flushed)
    assert q0.memory(trial) == expected
    obs = valid(trial)
    obs.data = expected
    q0.check(trial, obs, PC)
    assert q0.challenge(trial, obs, PC) == f"17/{phase} memory byte"
    obs.data = q0.INITIAL
    with pytest.raises(AssertionError, match=rf"^17/{phase} memory byte 64 19 != 33$"):
        q0.check(trial, obs, PC)


def test_boot_observations() -> None:
    """A full signature cannot compensate for missing events or a silent port."""
    count = len(q0.LAYOUT)
    raw = wire.HEADER.pack(
        0x52564132, 1, 0, 0, count, wire.total_bytes(q0.LAYOUT), 0, 0
    )
    events = []
    for ordinal, t in enumerate(q0.TRIALS):
        obs = valid(t)
        words = (*obs.meta, *obs.values, obs.guard)
        raw += wire.RECORD.pack(t.case, t.phase, t.layout.size, ordinal)
        raw += struct.pack(f"<{len(words)}Q", *words) + obs.data
        events.append(obs.events)
    raw += wire.TRAILER.pack(count ^ 0xFFFFFFFF, 0x454E4421)
    with pytest.raises(AssertionError, match="observed traps"):
        q0.verify(raw, events[:-1], PC)
    with pytest.raises(AssertionError, match="dependent retirement"):
        q0.verify(raw, events, PC)
    events[5].dual = 1
    events[5].retired["consumer"] = [(0, 8)]
    events[5].retired["5"] = [(1, 8)]
    summary = q0.verify(raw, events, PC)
    assert "34 families" in summary and "33/2 exception" in summary
    events[5].retired["consumer"] = [(0, 7)]
    with pytest.raises(AssertionError, match="5/0 destination consumer"):
        q0.verify(raw, events, PC)


def test_spike_parser() -> None:
    """A missing, stale, malformed or misaligned HTIF result cannot pass."""
    for bad in ("", "a", "junk0000", "00000020\n" * 4):
        with pytest.raises(AssertionError):
            reference.verify(bad)
    assert {t.case for t in reference.SELECTION} == set(
        range(34)
    ) - reference.EXCLUDED.keys()


def test_elfs(tmp_path: Path) -> None:
    """Build both app layouts in isolation and bind raw parcels to symbols."""
    if not shutil.which("riscv64-linux-gcc") and not os.environ.get("CI"):
        pytest.skip("requires the pinned cross compiler")
    q0.check_fp()
    app = tmp_path / "sw/apps/rva23_u_exec"
    app.mkdir(parents=True)
    for source in (ROOT / "sw/apps/rva23_u_exec").iterdir():
        if source.name in (
            "Makefile",
            "record.h",
            "main.c",
            "ops.inc",
            "probes.S",
            "trap.S",
        ):
            shutil.copy(source, app)
    for folder in ("common", "lib"):
        (tmp_path / "sw" / folder).symlink_to(ROOT / "sw" / folder)
    for tier in ("bram", "ddr"):
        cmd = ["make", "-s", "sw.elf", "MEM_CONFIG=" + tier]
        subprocess.run(cmd, cwd=app, check=True, timeout=30)
        elf = wire.Image(app / "sw.elf")
        elf.check_map()
        q0.audit(elf)
        assert "-DRVA23_SLICE=0" in (app / ".frost-build-config.bin").read_text()
        assert subprocess.run(
            [*cmd, "FROST_RVA23_SLICE=1"], cwd=app, timeout=10
        ).returncode
        before = elf.pc["site_cmop_1"]
        elf.pc["site_cmop_1"] = before + 2
        with pytest.raises(AssertionError, match="cmop"):
            q0.audit(elf)
    assert struct.calcsize("<8I") == wire.HEADER.size
