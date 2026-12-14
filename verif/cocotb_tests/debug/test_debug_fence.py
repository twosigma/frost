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

"""Check BRAM and cached code patches within Debug-Mode program-buffer commands."""

import os
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.debug.jtag_dtm import (
    DCSR_CAUSE_EBREAK,
    INSN_C_EBREAK,
    INSN_EBREAK,
    INSN_FENCE_I,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    store,
)
from cocotb_tests.debug.test_debug import DDR_SCRATCH_ADDR, _cause, _reset
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    cpu_clock,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
)

CALL_PATCH = (DebugModule.S0 << 15) | (1 << 7) | 0x67  # jalr ra, 0(s0)
PATCH_WORDS = addi(5, 0, 17) | (addi(5, 5, 23) << 32)


async def _halt(dut: Any) -> DebugModule:
    """Start the system clocks and park the hart through JTAG."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=2)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()
    return dm


async def _resume_patch(dm: DebugModule, patch: int, breakpoint: int) -> None:
    """Run the patch once in normal execution, starting with a fresh x5."""
    await dm.set_step(False)
    await dm.write_dpc(patch)
    await dm.write_gpr(5, 0)
    await dm.resume(wait_halted=True)
    assert await dm.read_gpr(5) == 40
    assert _cause(await dm.read_dcsr()) == DCSR_CAUSE_EBREAK
    assert await dm.read_dpc() == breakpoint


@cocotb.test()
@takes_last_edge
async def test_debug_fence(dut: Any) -> None:
    """Check the stalled mirror for an SD and for adjacent compressed patches."""
    dm = await _halt(dut)
    patch = 0x1E000
    await dm.write_mem(patch, 8, addi(5, 0, 1) | (addi(5, 5, 2) << 32))
    await dm.write_mem(patch + 8, 4, 0x00008067)  # ret
    await dm.write_gpr(dm.S0, patch)
    await dm.write_gpr(dm.S1, PATCH_WORDS)
    await _stalled_patch(dut, dm, patch, [store(dm.S1, dm.S0, 8)], 3, PATCH_WORDS)

    # Two SHs straddle the word boundary. Preserve c.li t0,17 and c.nop
    # while replacing c.addi t0,2 and c.jr ra with c.addi t0,23 and c.ebreak.
    await dm.write_mem(patch, 8, 0x0001_8082_0289_42C5)
    await dm.write_gpr(dm.S1, 0x02DD)
    await dm.write_gpr(7, INSN_C_EBREAK)
    expected = 0x0001_9002_02DD_42C5
    await _stalled_patch(
        dut, dm, patch, [store(dm.S1, dm.S0, 2, 2), store(7, dm.S0, 2, 4)], 19, expected
    )
    assert await dm.read_mem(patch, 8) == expected
    await _resume_patch(dm, patch, patch + 4)
    await ClockCycles(dut.i_clk, 10)


async def _stalled_patch(
    dut: Any, dm: DebugModule, patch: int, stores: list[int], warm: int, expected: int
) -> None:
    """Hold the programming port across the store and check both mirror writes."""
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    soc = dut.cpu_and_memory_subsystem.soc
    asynchronous = bool(os.environ.get("FROST_CPU_PERIOD_PS"))

    async def hold_mirror() -> None:
        for _ in range(200000):
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if (
                int(soc.dbg_bram_store.value)
                and int(soc.dbg_bram_store_addr.value) & ~7 == patch
            ):
                break
        else:
            raise AssertionError("program-buffer patch store did not arrive")
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_we.value = 0
        dut.i_instr_mem_en.value = 1
        waited = False
        for _ in range(96):
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert not int(hart.fence_i_sync_done.value), (
                "fence passed an outstanding mirror"
            )
            if asynchronous:
                # The store holds B before the serializer can request a fence.
                assert not int(soc.local_resp_valid.value), (
                    "store response passed an outstanding mirror"
                )
                waited |= not int(soc.debug_store_done.value)
            else:
                waited |= bool(int(hart.fence_i_sync_req.value))
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_en.value = 0
        assert waited, "store drain or fence did not wait for the stalled mirror"
        for _ in range(10000):
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            if int(hart.fence_i_sync_done.value):
                assert int(soc.slice_all_done.value) and not int(
                    soc.slice_req_valid.value
                )
                return
        raise AssertionError("fence did not complete after mirror release")

    writes = []

    async def capture() -> None:
        while True:
            await RisingEdge(dut.i_clk_div4)
            if soc.prog_port_imem_we.value and not soc.slice_dmem_we.value:
                writes.append(
                    (int(soc.prog_port_addr.value), int(soc.prog_port_data.value))
                )

    monitor = cocotb.start_soon(capture())
    observer = cocotb.start_soon(hold_mirror())
    await dm.exec_progbuf(
        [CALL_PATCH, addi(6, 5, 0), *stores, INSN_FENCE_I, CALL_PATCH]
    )
    await observer
    monitor.cancel()
    assert writes == [(patch, expected & 0xFFFFFFFF), (patch + 4, expected >> 32)]
    assert await dm.read_gpr(6) == warm, "old code did not run before the patch"
    assert await dm.read_gpr(5) == 40, "stale instruction word survived FENCE.I"
    cocotb.log.info("warm=%d mirrored=%016x x5=40", warm, expected)


@cocotb.test()
@takes_last_edge
async def test_debug_fence_cached_patch(dut: Any) -> None:
    """A Debug-Mode fence publishes a dirty cached patch without BRAM mirroring."""
    dm = await _halt(dut)
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    soc = dut.cpu_and_memory_subsystem.soc
    cache = hart.gen_coherent_tier.hart_cache
    l1d_array = cache.l1d.array
    ddr = soc.gen_behavioral_ddr.ddr_model
    cpu_clk = cpu_clock(dut)

    patch = DDR_SCRATCH_ADDR
    caller = DDR_SCRATCH_ADDR + 0x100
    await dm.write_mem(patch, 8, addi(5, 0, 1) | (addi(5, 5, 2) << 32))
    await dm.write_mem(patch + 8, 4, 0x00008067)
    await dm.write_mem(caller, 8, CALL_PATCH | (INSN_EBREAK << 32))
    await dm.write_gpr(dm.S0, patch)
    await dm.write_gpr(dm.S1, PATCH_WORDS)

    l1i_inval = 0
    l1i_warms = 0
    l1i_refills = 0
    l1d_dirty_updates = 0
    ddr_patch_writes = 0
    bram_stores = 0
    mirror_writes = 0

    def _resolvable(sig: Any) -> int:
        val = sig.value
        return int(val) if val.is_resolvable else 0

    async def watch_cpu() -> None:
        nonlocal l1i_inval, l1i_warms, l1i_refills, l1d_dirty_updates
        while True:
            await RisingEdge(cpu_clk)
            await ReadOnly()
            if _resolvable(cache.l1i_invalidate):
                l1i_inval += 1
            if _resolvable(cache.if_req_valid) and _resolvable(cache.if_req_ready):
                if (_resolvable(cache.if_req_addr) & ~0x1F) == patch:
                    if l1i_inval == 0:
                        l1i_warms += 1
                    else:
                        l1i_refills += 1
            if (
                _resolvable(l1d_array.i_update_valid)
                and _resolvable(l1d_array.o_update_ready)
                and _resolvable(l1d_array.i_update_state) == 3
                and (_resolvable(l1d_array.i_update_addr) & ~0x1F) == patch
            ):
                l1d_dirty_updates += 1

    async def watch_soc() -> None:
        nonlocal ddr_patch_writes, bram_stores
        while True:
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if _resolvable(soc.dbg_bram_store):
                bram_stores += 1
            if _resolvable(ddr.i_axi_awvalid) and _resolvable(ddr.o_axi_awready):
                if ((_resolvable(ddr.i_axi_awaddr) + 0x8000_0000) & ~0x3F) == patch:
                    ddr_patch_writes += 1

    async def watch_mirror() -> None:
        nonlocal mirror_writes
        while True:
            await RisingEdge(dut.i_clk_div4)
            await ReadOnly()
            if _resolvable(soc.prog_port_imem_we) and not _resolvable(
                soc.slice_dmem_we
            ):
                mirror_writes += 1

    cpu_mon = cocotb.start_soon(watch_cpu())
    soc_mon = cocotb.start_soon(watch_soc())
    mir_mon = cocotb.start_soon(watch_mirror())

    await dm.exec_progbuf(
        [CALL_PATCH, addi(6, 5, 0), store(dm.S1, dm.S0, 8), INSN_FENCE_I, CALL_PATCH]
    )
    assert l1i_warms >= 1, "L1I did not fetch old patch before store"
    assert l1d_dirty_updates >= 1, "store did not dirty patch line in L1D"
    assert l1i_inval >= 1, "FENCE.I did not invalidate L1I"
    assert l1i_refills >= 1, "L1I did not refetch patch after FENCE.I"
    assert ddr_patch_writes == 0, "dirty patch line drained to DDR before completion"
    assert bram_stores == 0 and mirror_writes == 0, (
        "DDR patch unexpectedly drove BRAM mirror logic"
    )
    assert await dm.read_gpr(6) == 3, "warmed cached instructions did not run"
    assert await dm.read_gpr(5) == 40, "stale cached instructions survived FENCE.I"

    await _resume_patch(dm, caller, caller + 4)
    assert ddr_patch_writes == 0, "dirty patch line unexpectedly drained before resume"
    assert bram_stores == 0 and mirror_writes == 0
    cpu_mon.cancel()
    soc_mon.cancel()
    mir_mon.cancel()
    cocotb.log.info(
        "cached warms=%d dirty_updates=%d inval=%d refills=%d x5=40",
        l1i_warms,
        l1d_dirty_updates,
        l1i_inval,
        l1i_refills,
    )
    await ClockCycles(dut.i_clk, 10)


@cocotb.test()
@takes_last_edge
async def test_debug_fence_two_word_younger_store(dut: Any) -> None:
    """Stall the second half of an SD mirror while a younger debug store waits."""
    dm = await _halt(dut)
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    soc = dut.cpu_and_memory_subsystem.soc
    asynchronous = bool(os.environ.get("FROST_CPU_PERIOD_PS"))

    patch = 0x1E000
    await dm.write_mem(patch, 8, addi(5, 0, 1) | (addi(5, 5, 2) << 32))
    await dm.write_mem(patch + 8, 8, addi(5, 5, 0) | (0x00008067 << 32))
    await dm.write_gpr(dm.S0, patch)
    await dm.write_gpr(dm.S1, PATCH_WORDS)
    tail_insn = addi(5, 5, 5)
    await dm.write_gpr(7, tail_insn)

    writes: list[tuple[int, int]] = []

    async def capture() -> None:
        while True:
            await RisingEdge(dut.i_clk_div4)
            if int(soc.prog_port_imem_we.value) and not int(soc.slice_dmem_we.value):
                writes.append(
                    (int(soc.prog_port_addr.value), int(soc.prog_port_data.value))
                )

    async def hold_second_half() -> None:
        for _ in range(200000):
            await RisingEdge(dut.i_clk_div4)
            if (
                int(soc.prog_port_imem_we.value)
                and not int(soc.slice_dmem_we.value)
                and int(soc.prog_port_addr.value) == patch
            ):
                break
        else:
            raise AssertionError("first mirror half did not arrive")
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_en.value = 1
        dut.i_instr_mem_we.value = 0
        waited = False
        for _ in range(96):
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert not int(hart.fence_i_sync_done.value), (
                "fence passed a stalled second mirror half"
            )
            assert writes == [(patch, PATCH_WORDS & 0xFFFFFFFF)], (
                f"second half or younger store bypassed stall: {writes}"
            )
            if asynchronous:
                assert not int(soc.local_resp_valid.value), (
                    "SD store response passed a stalled second mirror half"
                )
                waited |= not int(soc.debug_store_done.value)
            else:
                waited |= (not int(soc.slice_all_done.value)) or bool(
                    int(hart.fence_i_sync_req.value)
                )
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_en.value = 0
        assert waited, "mirror drain or fence did not wait on stalled second half"
        for _ in range(10000):
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            if int(hart.fence_i_sync_done.value):
                assert int(soc.slice_all_done.value) and not int(
                    soc.slice_req_valid.value
                )
                return
        raise AssertionError("fence did not complete after releasing second half")

    monitor = cocotb.start_soon(capture())
    observer = cocotb.start_soon(hold_second_half())
    await dm.exec_progbuf(
        [
            CALL_PATCH,
            addi(6, 5, 0),
            store(dm.S1, dm.S0, 8),
            store(7, dm.S0, 4, 8),
            INSN_FENCE_I,
            CALL_PATCH,
        ]
    )
    await observer
    monitor.cancel()
    assert writes == [
        (patch, PATCH_WORDS & 0xFFFFFFFF),
        (patch + 4, PATCH_WORDS >> 32),
        (patch + 8, tail_insn),
    ]
    assert await dm.read_gpr(6) == 3
    assert await dm.read_gpr(5) == 45
    cocotb.log.info("two-word + younger store mirrored=3 words x5=45")
    await ClockCycles(dut.i_clk, 10)
