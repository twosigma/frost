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

"""fence.i maintenance cycle-count measurement (frost_cache_test_harness DUT).

Drives the generic line-cache hierarchy at full sizes (128 KiB L1D, 16 KiB
L1I, 2 MiB L2, set via -G in the registry). The bench primes stale I-side
copies, writes new D-side data and counts the cycles from sync-assert to done.
It checks that L1D writeback precedes L1I invalidation and that all I-side
reads return the new data. Extended Cocotb runs both builds on BRAM.

    ./scripts/frost.py cocotb fence_speed_slow   # SIM_FAST_MAINT=0 (FPGA-path FSM)
    ./scripts/frost.py cocotb fence_speed_fast   # SIM_FAST_MAINT=1 (fast sim path)

In the slow build, writeback-all walks the L1D's dirty set span. The fast
build visits only the sets with dirty lines. Both builds invalidate the L1I in
one cycle: the slow build clears its valid flip-flops (FLASH_INVALIDATE), the
fast one also bulk-clears the tag RAM. The count is logged as
`FENCE_I_MAINT_CYCLES=<n>`.
"""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.cache.test_frost_cache import (
    BASE_ADDR,
    CLOCK_PERIOD_NS,
    LINE_BYTES,
    ReferenceModel,
    _clear_inputs,
    _port_transaction,
)

# The slow reset sweep visits all 8,192 L2 sets before accepting requests.
READY_TIMEOUT_CYCLES = 100_000
FENCE_TIMEOUT_CYCLES = 200_000

# Number of distinct dirty D-side lines to publish before the fence.
NUM_DIRTY_LINES = 16


async def _setup(dut: Any) -> None:
    """Start the clock, reset, and wait out every level's tag-invalidate sweep."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    dut.i_rst.value = 1
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    for _ in range(READY_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        # No upstream ready reflects the L2, so read its sweep state directly.
        if (
            int(dut.o_up_req_ready.value) == 1
            and int(dut.o_iup_req_ready.value) == 1
            and int(dut.cache_hierarchy.cluster_cache.l2_cache.o_maint_busy.value) == 0
        ):
            return
    raise AssertionError("cache never became ready after reset (sweep stuck?)")


async def _measure_fence_cycles(dut: Any) -> int:
    """Count through both maintenance intervals and the held completion."""
    hart_cache = dut.cache_hierarchy.hart_cache
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_fence_done.value), "fence done before sync"
    dut.i_fence_sync.value = 1
    d_busy_cycles = i_busy_cycles = 0
    for cycles in range(1, FENCE_TIMEOUT_CYCLES + 1):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        d_busy = int(hart_cache.l1d_maint_busy.value)
        i_busy = int(hart_cache.l1i_maint_busy.value)
        if d_busy:
            assert not i_busy_cycles, "L1D maintenance resumed after L1I invalidation"
        if i_busy:
            assert d_busy_cycles and not d_busy, "L1I invalidated before L1D writeback"
        d_busy_cycles += d_busy
        i_busy_cycles += i_busy
        if int(dut.o_fence_done.value) == 1:
            assert d_busy_cycles and i_busy_cycles, (
                "fence skipped a maintenance interval"
            )
            assert not (d_busy or i_busy), "fence done while maintenance was busy"
            break
    else:
        raise AssertionError("fence sync never completed")
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    assert int(dut.o_fence_done.value), "fence done dropped while sync was held"
    dut.i_fence_sync.value = 0
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_fence_done.value), "fence done stayed high after sync dropped"
    dut._log.info("FENCE_I_BUSY l1d=%d l1i=%d", d_busy_cycles, i_busy_cycles)
    return cycles


@cocotb.test()
async def test_fence_i_maintenance_cycles(dut: Any) -> None:
    """Time fence.i and check that tagged instruction reads see the new lines."""
    await _setup(dut)
    model = ReferenceModel(dut)
    addrs = [BASE_ADDR + i * LINE_BYTES for i in range(NUM_DIRTY_LINES)]
    for addr in addrs:
        assert await _port_transaction(dut, "iup", write=False, addr=addr) == (
            model.read_line(addr)
        )
    old_data = model.read_line(addrs[0])
    full = (1 << LINE_BYTES) - 1
    for i, addr in enumerate(addrs):
        wdata = int.from_bytes(
            bytes((i * 7 + b) & 0xFF for b in range(LINE_BYTES)), "little"
        )
        model.write_line(addr, wdata, full)
        await _port_transaction(
            dut, "up", write=True, addr=addr, wdata=wdata, wstrb=full
        )

    # The pre-sync read establishes that skipping maintenance would fail readback.
    stale = await _port_transaction(dut, "iup", write=False, addr=addrs[0])
    assert stale == old_data and stale != model.read_line(addrs[0]), (
        "control did not retain a stale instruction line before fence.i"
    )

    cycles = await _measure_fence_cycles(dut)
    for addr in addrs:
        got = await _port_transaction(dut, "iup", write=False, addr=addr)
        assert got == model.read_line(addr), (
            f"stale I-side data after fence @0x{addr:08x}"
        )
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert not (
            int(dut.o_fence_done.value)
            or int(dut.o_up_resp_valid.value)
            or int(dut.o_iup_resp_valid.value)
            or int(dut.o_fatal_error.value)
        ), "fence or readback left the cache active"

    dut._log.info(
        f"FENCE_I_MAINT_CYCLES={cycles} (dirty_lines={NUM_DIRTY_LINES}, "
        f"L1=128KiB/4096 lines, L1I=16KiB/512 lines, L2=2MiB)"
    )

    # Compare the builds using their logged FENCE_I_MAINT_CYCLES values.
    assert cycles < FENCE_TIMEOUT_CYCLES, "fence.i maintenance did not complete"
