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

"""Check timer attribution at both limits, original parcels and byte projections."""

from dataclasses import replace
from pathlib import Path

import pytest
from test_rva23_u_state import check_selection, linked
from cocotb_tests import rva23_u_edge as edge
from cocotb_tests.rva23_order import IRQ, Event, Trial, pack
from cocotb_tests.rva23_common import POISON, ALIAS, Layout


def timer_trial(n: int) -> Trial:
    """Generate n−1 completed misses and one partial load, followed by both closers."""
    pc = {
        "u_begin": 0x1000,
        "op_stride": 0x1010,
        "site_stride": 0x101C,
        "after_stride": 0x1020,
        "wait_end": 0x1034,
        "success": 0x1038,
        "u_end": 0x2000,
        "return_m": 0x200,
        "s_vector": 0x300,
        "m_vector": 0x400,
        "arm_marker": 0x500,
        "evidence": 0x600,
        "calibration_load": 0x700,
        "config_stride": 0x800,
    }
    status = (1 << 63) | 0x6600
    events: list[Event] = []

    def emit(label: str, value: int | None = None, cause: int | None = None) -> None:
        pos = len(events) + 1
        addr = pc[label]
        events.append(
            Event(
                pos,
                pos,
                2 if cause else 0,
                addr + (ALIAS if addr >= 4096 else 0),
                value,
                cause,
            )
        )

    def record(*fields: int) -> None:
        for value in fields:
            emit("evidence", value ^ 90)

    for _ in range(2):
        emit("config_stride")
        emit("calibration_load")
    record(1, 11, 20, 46)
    for i in range(1, n + 1):
        hit = i == n
        label = "site_stride" if hit else "after_stride"
        arm = i * 100
        due = arm + 10 + i
        frame = (IRQ, ALIAS + pc[label], 0, status, 0, 3 if hit else 0, 8, 16, 0, 32)
        record(i, 10 + i)
        emit("config_stride")
        emit("arm_marker", (10 + i) ^ 90)
        if not hit:
            emit("site_stride")
        emit(label, cause=IRQ)
        emit("s_vector")
        record(arm, due, due + 1, *frame, 2 if hit else 1, 255)
        image = edge.snapshot(302, 5, False, 3 if hit else 8)
        for offset in range(0, 96, 8):
            record(int.from_bytes(image[offset : offset + 8], "little"))
    emit("site_stride")
    emit("success", cause=8)
    emit("s_vector")
    emit("return_m", cause=9)
    emit("m_vector")
    data = (
        pack(
            *frame,
            8,
            ALIAS + pc["success"],
            0,
            status,
            9,
            pc["return_m"],
            0,
            status | 0x800,
            n + 1,
            3,
            n,
            due,
            due + 1,
            255,
            POISON,
            POISON,
            8,
            0,
        )
        + image
        + edge.snapshot(302, 5, True, 3)
    )
    return Trial(Layout(302, 5, 416), data, events, pc, [])


@pytest.mark.parametrize("n", [1, 16])
def test_timer(n: int) -> None:
    """Reject a spent retirement, duplicate IRQ, late or absent progress and exhaustion."""
    t = timer_trial(n)
    edge.check(t)
    edge.challenge(t)
    assert edge.takes([t]) == 70 + n and len(t.traps) == n + 2
    hit = t.traps[-3]
    for cause, addr in ((5, hit.pc), (IRQ, hit.pc + 4), (8, hit.pc)):
        with pytest.raises(AssertionError):
            edge.check(
                replace(
                    t,
                    events=[
                        replace(e, pc=addr, cause=cause) if e == hit else e
                        for e in t.events
                    ],
                )
            )
    for bad in (
        t.events + [hit],
        [
            e
            for e in t.events
            if not (e.pc == hit.pc and e.cycle > hit.cycle and e.cause is None)
        ],
    ):
        with pytest.raises(AssertionError):
            edge.check(replace(t, events=bad))
    for k in (0, 8):
        with pytest.raises(AssertionError):
            edge.check(replace(t, data=t.data[:40] + pack(k) + t.data[48:]))
    with pytest.raises(AssertionError):
        edge.check(timer_trial(17))


def test_edge(tmp_path: Path) -> None:
    """Check calibrated schedule endpoints, deduplication and exact linked sites."""
    assert edge.schedule(7, 10) == [8, 9, 10]
    assert edge.schedule(16, 32) == list(range(17, 33))
    with pytest.raises(AssertionError):
        edge.schedule(10, 10)
    check_selection(edge)
    linked(edge, tmp_path)
