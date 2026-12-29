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

"""Test hang_triage (hw/rtl/cpu_and_mem/hang_triage.sv) with short timeout windows.

Takeover must not share an edge with a CPU console byte, or cpu_and_mem's
output mux would drop that byte. Two full reports check every diagnostic
field and live histogram bucket through UART stalls and the repeat gap.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

CLOCK_PERIOD_NS = 10
QUIET_CYCLES = 40  # -GQUIET_CYCLES in the registry entry
INPUTS = (
    "i_rst_next",
    "i_commit",
    "i_timer_event",
    "i_cread_req",
    "i_cread_resp",
    "i_cwrite_req",
    "i_cwrite_done",
    "i_pc",
    "i_commit0_valid",
    "i_commit0_pc",
    "i_commit1_valid",
    "i_commit1_pc",
    "i_mtime_lo",
    "i_mtime_hi",
    "i_mtimecmp_lo",
    "i_mtimecmp_hi",
    "i_mtimecmp_delta_lo",
    "i_irq_status",
    "i_uart_busy",
)


async def _start(dut: Any) -> None:
    """Start the clock, drive every input idle with the FIFO ready, and reset."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    for name in INPUTS:
        getattr(dut, name).value = 0
    dut.i_uart_ready.value = 1
    dut.i_rst.value = 1
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


@cocotb.test()
async def test_quiet_console_starts_a_snapshot(dut: Any) -> None:
    """After QUIET_CYCLES without a CPU byte the block takes over and prints a newline, then "!!HANG"."""
    await _start(dut)
    emitted: list[int] = []
    for _ in range(QUIET_CYCLES + 40):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        if int(dut.o_wr_en.value):
            emitted.append(int(dut.o_wr_data.value))
        if len(emitted) == 8:
            break
    assert int(dut.o_active.value) == 1, "the block never took over the console"
    assert bytes(emitted) == b"\n!!HANG ", f"unexpected prefix {bytes(emitted)!r}"


@cocotb.test()
async def test_takeover_waits_for_an_edge_without_a_cpu_byte(dut: Any) -> None:
    """A CPU byte entering the console on the deciding edge holds off the takeover."""
    await _start(dut)
    # Wait for the deciding cycle: the quiet count has reached the threshold.
    for _ in range(QUIET_CYCLES + 10):
        await FallingEdge(dut.i_clk)
        if int(dut.quiet_cnt.value) >= QUIET_CYCLES:
            break
    else:
        raise AssertionError("the quiet count never reached the threshold")
    dut.i_uart_busy.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_uart_busy.value = 0
    assert int(dut.o_active.value) == 0, (
        "the block took over on the edge a CPU byte entered the console"
    )
    assert int(dut.quiet_cnt.value) == 0, "the CPU byte did not restart the quiet timer"


@cocotb.test()
async def test_takeover_never_shares_an_edge_with_a_cpu_byte(dut: Any) -> None:
    """Under random CPU bytes near the threshold, o_active rises only after a quiet edge."""
    await _start(dut)
    rng = random.Random(0x7A1A6E)
    takeovers = 0
    active_prev = int(dut.o_active.value)
    for _ in range(6000):
        # Single bytes separated by gaps around the quiet threshold. The edge
        # that samples this byte is the one that may raise o_active.
        busy = int(rng.random() < 0.02)
        dut.i_uart_busy.value = busy
        await FallingEdge(dut.i_clk)
        active = int(dut.o_active.value)
        if active and not active_prev:
            takeovers += 1
            assert not busy, "the takeover shared an edge with a CPU byte"
        active_prev = active
    assert takeovers > 0, "the random pattern never let the block take over"


@cocotb.test()
async def test_reset_edge_launches_no_byte(dut: Any) -> None:
    """The edge that raises i_rst ends the print, wherever the print has reached."""
    await _start(dut)
    for delay in range(20):
        for _ in range(QUIET_CYCLES + 10):
            await FallingEdge(dut.i_clk)
            if int(dut.o_active.value):
                break
        else:
            raise AssertionError("the block never took over the console")
        for _ in range(delay):
            await FallingEdge(dut.i_clk)
        # i_rst takes the value of i_rst_next one edge later, as in soc_top.
        for level in (1, 0):
            dut.i_rst_next.value = level
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_wr_en.value) and not int(dut.o_active.value), delay
            dut.i_rst.value = level


async def _edge(dut: Any) -> tuple[bool, bool, int]:
    """Sample the registered UART launch, then return in the drive phase."""
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    result = (
        bool(dut.o_active.value),
        bool(dut.o_wr_en.value),
        int(dut.o_wr_data.value),
    )
    await FallingEdge(dut.i_clk)
    return result


@cocotb.test()
@cocotb.parametrize(last_on_busy=[False, True])
async def test_full_reports_with_uart_stalls(dut: Any, last_on_busy: bool) -> None:
    """Check frozen fields, live histogram and a second print after the gap."""
    await _start(dut)
    # A console write clears the PC window and histogram, but event counts
    # continue. Give each counter a different total and the two slots
    # different last retirement PCs.
    pcs = [0x80000000 + ((i * 7) % 64) * 65536 + i * 4 for i in range(QUIET_CYCLES)]
    # In one run the last second-slot retirement coincides with the
    # console write. Give it a distinct PC from the previous retirement.
    second_slots = (-2, -1) if last_on_busy else (0, 17)
    last_second_pc = (pcs[0] if last_on_busy else pcs[17]) + 4
    for i, pc in enumerate([0x80FE0000, pcs[0], *pcs], start=-2):
        dut.i_uart_busy.value = int(i == -1)
        dut.i_pc.value = pc
        dut.i_commit.value = 1
        dut.i_commit0_valid.value = 1
        dut.i_commit0_pc.value = pc
        dut.i_commit1_valid.value = int(i in second_slots)
        dut.i_commit1_pc.value = pc + 4
        dut.i_timer_event.value = int(i == 3)
        dut.i_cread_req.value = int(i in (1, 6, 11, 16, 21))
        dut.i_cread_resp.value = int(i in (4, 9, 14, 19))
        dut.i_cwrite_req.value = int(i in (5, 12, 24))
        dut.i_cwrite_done.value = int(i in (8, 15))
        active, write, _ = await _edge(dut)
        assert not active and not write, i

    dut.i_commit.value = 0
    dut.i_commit0_valid.value = 0
    dut.i_mtime_lo.value = 0xFEDCBA98
    dut.i_mtime_hi.value = 0x12345678
    dut.i_mtimecmp_lo.value = 0x0ABCDEF0
    dut.i_mtimecmp_hi.value = 0x789ABCDE
    dut.i_mtimecmp_delta_lo.value = (0x0ABCDEF0 - 0xFEDCBA98) & 0xFFFFFFFF
    dut.i_irq_status.value = 0xDC
    dut.i_uart_ready.value = 0
    active, write, _ = await _edge(dut)
    assert active and not write

    # The takeover edge still samples the last PC. Visit the last bucket
    # during emission, then move below bit 31 before any histogram digits.
    hot = 0x803F02B4
    low = 0x1000
    buckets = [0] * 64
    for pc in [*pcs, pcs[-1], *([hot] * 12)]:
        buckets[(pc // 65536) % 64] += 1
    histogram = "\nH " + " ".join(f"{count:08X}" for count in buckets) + "\n"
    for repeat in (False, True):
        commits = len(pcs) + 2 + 2 * int(repeat)
        first, last = (low, hot) if repeat else (min(pcs), max(pcs))
        retired = low if repeat else pcs[-1]
        now = 0xFEDCBA98 + int(repeat)
        delta = (0x0ABCDEF0 - now) & 0xFFFFFFFF
        status = 0xC0 if repeat else 0xDC
        fields = (
            f"\n!!HANG c={commits:08X} t=00000001 q=00000005 v=00000004 w=00030002 "
            f"l={first:08X} h={last:08X} r={retired:08X} s={last_second_pc:08X} "
            f"m={now:08X} n=12345678 x=0ABCDEF0 y=789ABCDE d={delta:08X} p={status:08X} "
        )
        expected = (fields + histogram).encode("ascii")
        dut.i_mtime_lo.value = 0xFEDCBA99
        dut.i_mtimecmp_delta_lo.value = (0x0ABCDEF0 - 0xFEDCBA99) & 0xFFFFFFFF
        dut.i_irq_status.value = 0xC0
        previous = False
        sent = 0
        for cycle in range(4 * len(expected)):
            pc = hot if not repeat and cycle < 12 else low
            dut.i_pc.value = pc
            dut.i_commit0_pc.value = pc
            dut.i_commit.value = int(not repeat and cycle in (0, 12))
            dut.i_commit0_valid.value = int(not repeat and cycle in (0, 12))
            ready = previous or cycle % 7 not in (0, 1)
            dut.i_uart_ready.value = int(ready)
            active, write, data = await _edge(dut)
            assert active, (repeat, sent)
            assert write == (ready and not previous), (cycle, sent)
            previous = write
            if write:
                assert data == expected[sent], (repeat, sent, data, expected[sent])
                sent += 1
                if sent == len(expected):
                    break
        assert sent == len(expected), (repeat, sent)
        # The registry sets REEMIT_CYCLES to 100.
        for _ in range(100):
            active, write, _ = await _edge(dut)
            assert not active and not write
        if not repeat:
            active, write, _ = await _edge(dut)
            assert active and not write
