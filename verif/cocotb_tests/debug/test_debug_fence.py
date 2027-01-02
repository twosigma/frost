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

from collections import deque
from dataclasses import dataclass
import os
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge
from cocotb.utils import get_sim_time

from config import RVY
from encoders.instruction_encode import (
    Funct3,
    enc_b,
    enc_fence_i,
    enc_i,
    enc_i_jalr,
    enc_j,
    enc_r,
    enc_s,
)
from cocotb_tests.debug.jtag_dtm import (
    DCSR_CAUSE_EBREAK,
    DMCONTROL_ACKHAVERESET,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HALTREQ,
    DMCONTROL_NDMRESET,
    DMI_OP_WRITE,
    DM_COMMAND,
    DM_DMCONTROL,
    INSN_C_EBREAK,
    INSN_EBREAK,
    INSN_FENCE_I,
    IR_DMI,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    load,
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
_ASYNC_CPU_CLOCK = bool(os.environ.get("FROST_CPU_PERIOD_PS"))


def _resolvable(sig: Any) -> int:
    """Return integer signal value or 0 while uninitialized."""
    val = sig.value
    return int(val) if val.is_resolvable else 0


def _mirror_write_seen(dut: Any, soc: Any) -> bool:
    """Return True on a div4 edge when the slice writer mirrors an IMEM word."""
    return (
        bool(_resolvable(soc.slice_imem_we))
        and bool(_resolvable(soc.prog_port_in_imem))
        and not bool(_resolvable(dut.i_instr_mem_en))
        and not bool(_resolvable(soc.slice_dmem_we))
    )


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

    async def alternate_loader() -> None:
        # Both words have queued behind the continuous stall. Give the writer
        # only isolated openings, changing the data RAM row in every gap.
        await FallingEdge(dut.i_clk_div4)
        assert not soc.slice_all_done.value
        dut.i_instr_mem_addr.value = patch + 0x100
        dut.i_instr_mem_wrdata.value = 0xDEADBEEF
        dut.i_instr_mem_we.value = 0xF
        for cycle in range(12):
            dut.i_instr_mem_en.value = cycle % 2
            await FallingEdge(dut.i_clk_div4)
            if soc.slice_all_done.value:
                dut.i_instr_mem_en.value = 0
                dut.i_instr_mem_we.value = 0
                dut._log.info("Both mirrors drained in %d div4 clocks", cycle + 1)
                return
        raise AssertionError("Two mirrors failed to drain in six isolated openings")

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
            # Both clock configurations hold B through the store drain.
            assert not int(soc.local_resp_valid.value), (
                "store response passed an outstanding mirror"
            )
            waited |= not int(soc.debug_store_done.value)
        assert waited, "store drain or fence did not wait for the stalled mirror"
        loader = cocotb.start_soon(alternate_loader())
        for _ in range(10000):
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            if int(hart.fence_i_sync_done.value):
                assert int(soc.slice_all_done.value) and not int(
                    soc.slice_req_valid.value
                )
                await loader
                return
        raise AssertionError("fence did not complete after mirror release")

    writes = []

    async def capture() -> None:
        while True:
            await RisingEdge(dut.i_clk_div4)
            if _mirror_write_seen(dut, soc):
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
            if _mirror_write_seen(dut, soc):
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
            if _mirror_write_seen(dut, soc):
                writes.append(
                    (int(soc.prog_port_addr.value), int(soc.prog_port_data.value))
                )

    async def hold_second_half() -> None:
        for _ in range(200000):
            await RisingEdge(dut.i_clk_div4)
            if _mirror_write_seen(dut, soc) and int(soc.prog_port_addr.value) == patch:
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
            assert not int(soc.local_resp_valid.value), (
                "SD store response passed a stalled second mirror half"
            )
            waited |= not int(soc.debug_store_done.value)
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


_PRESSURE_PAIR = 0x1E800
_NEW_PAIR = addi(10, 0, 2) | (INSN_EBREAK << 32)
_JUMP_TO_PAIR = (DebugModule.S0 << 15) | 0x67  # jalr zero, 0(s0)


async def _setup_mirror_pressure(dut: Any) -> DebugModule:
    dm = await _halt(dut)
    await dm.write_gpr(dm.S0, _PRESSURE_PAIR)
    await dm.write_gpr(dm.S1, _NEW_PAIR)
    await dm.write_gpr(7, _PRESSURE_PAIR + 8)
    await dm.write_gpr(11, addi(10, 0, 1) | (INSN_EBREAK << 32))
    return dm


async def _run_mirror_pressure(
    dut: Any, dm: DebugModule, n_stores: int, hold_edges: int, delay: int
) -> int:
    """Check a whole SD burst and return the actual first store's div4 phase."""
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    cpu = hart.cpu_inst
    soc = dut.cpu_and_memory_subsystem.soc
    module = soc.u_debug_module
    base = _PRESSURE_PAIR - 8 * (n_stores - 1)
    addresses = list(range(base, _PRESSURE_PAIR + 8, 8))
    words = [
        (addr + off, (_NEW_PAIR >> (8 * off)) & 0xFFFFFFFF)
        for addr in addresses
        for off in (0, 4)
    ]

    # Prove that each trial starts with the old instruction visible to fetch.
    await dm.exec_progbuf([store(11, dm.S0, 8), INSN_FENCE_I, _JUMP_TO_PAIR])
    assert await dm.read_gpr(10) == 1
    await dm.write_gpr(10, 0)
    await dm.write_gpr(6, base - 8 * delay)
    # GO is aligned to abstract-slice publication. Vary the address dependency
    # after GO, leaving the original tight store loop unchanged.
    prefix = []
    if delay:
        await dm.write_gpr(28, base)
        prefix = [addi(6, 6, 8), enc_b(28, 6, Funct3.BNE, -4)]
    await dm.write_progbuf(
        [
            *prefix,
            store(dm.S1, 6, 8),
            addi(6, 6, 8),
            enc_b(7, 6, Funct3.BNE, -8),
            INSN_FENCE_I,
            _JUMP_TO_PAIR,
        ]
    )
    assert await dm.cmderr() == 0
    assert int(soc.slice_all_done.value) and not int(soc.mirror_hold_valid_q.value)
    assert int(soc.dbg_parked.value)

    stores: list[int] = []
    requests: list[int] = []
    writes: list[tuple[int, int]] = []
    responses: list[int] = []
    retired: list[tuple[float, int]] = []
    events: dict[str, float] = {}
    busy_edges = busy_div4 = 0
    period = CLK_PERIOD_NS * 1000
    await RisingEdge(dut.i_clk_div4)
    origin = get_sim_time(unit="ps")

    async def monitor_soc() -> None:
        nonlocal busy_edges
        while True:
            await RisingEdge(dut.i_clk)
            assert not int(soc.mirror_overflow.value)
            assert not int(soc.mirror_overflow_q.value)
            if int(dut.i_instr_mem_en.value):
                assert not int(dut.i_instr_mem_we.value)
                assert len(stores) == 1 and not responses and not writes
                assert not int(soc.debug_store_done.value)
                busy_edges += 1
            if int(soc.dbg_bram_store.value):
                assert len(stores) == len(responses)
                stores.append(int(soc.dbg_bram_store_addr.value))
                events.setdefault("first_store", get_sim_time(unit="ps"))
            if int(soc.mirror_now_valid.value) and int(soc.slice_req_ready.value):
                requests.append(int(soc.mirror_now_addr.value) << 2)
            if int(soc.local_resp_valid.value) and int(soc.local_write.value):
                assert int(soc.slice_all_done.value) and not int(
                    soc.mirror_hold_valid_q.value
                )
                assert len(writes) == 2 * len(stores)
                if int(soc.bus_slave.o_local_resp_ready.value):
                    responses.append(int(soc.local_resp_status.value))
                    events["last_response"] = get_sim_time(unit="ps")

    async def hold_port() -> None:
        while not stores:
            await FallingEdge(dut.i_clk)
        dut.i_instr_mem_we.value = 0
        dut.i_instr_mem_en.value = 1
        await ClockCycles(dut.i_clk, hold_edges)
        await FallingEdge(dut.i_clk)
        dut.i_instr_mem_en.value = 0

    async def monitor_imem() -> None:
        nonlocal busy_div4
        while True:
            await RisingEdge(dut.i_clk_div4)
            if int(dut.i_instr_mem_en.value):
                busy_div4 += 1
            if _mirror_write_seen(dut, soc):
                writes.append(
                    (int(soc.prog_port_addr.value), int(soc.prog_port_data.value))
                )
                events["last_write"] = get_sim_time(unit="ps")

    async def monitor_cpu() -> None:
        ports = (
            (cpu.dbg_commit_valid, cpu.dbg_commit_pc, cpu.dbg_commit_value),
            (cpu.dbg_commit_2_valid, cpu.dbg_commit_2_pc, cpu.dbg_commit_2_value),
        )
        while True:
            await RisingEdge(cpu_clock(dut))
            now = get_sim_time(unit="ps")
            assert not int(module.cmderr_q.value) and not int(
                module.overflow_seen_q.value
            )
            if not int(soc.dbg_parked.value):
                events.setdefault("start", now)
            elif "start" in events:
                events.setdefault("repark", now)
            if int(hart.fence_i_sync_req.value):
                assert len(responses) == n_stores
                if int(soc.o_imem_sync_done.value):
                    events.setdefault("sync", now)
            if int(hart.fence_i_sync_done.value):
                events.setdefault("fence", now)
            for valid, pc, value in ports:
                if int(valid.value) and int(pc.value) == _PRESSURE_PAIR:
                    retired.append((now, int(value.value)))

    monitors = [
        cocotb.start_soon(watch()) for watch in (monitor_soc, monitor_imem, monitor_cpu)
    ]
    hold = cocotb.start_soon(hold_port()) if hold_edges else None
    try:
        await dm.dtm.write(
            DM_COMMAND,
            dm.access_register(0, write=False, transfer=False, postexec=True),
        )
        err = await dm.wait_command()
        assert err == 0
        if hold is not None:
            assert hold.done(), (
                "command completed before the programming port was released"
            )
            await hold
    finally:
        for monitor in monitors:
            monitor.cancel()
        if hold is not None:
            hold.cancel()
            dut.i_instr_mem_en.value = 0

    assert get_sim_time(unit="ps") - origin <= 32768 * period
    assert stores == addresses
    assert requests == [addr for addr, _ in words]
    assert writes == words
    assert responses == [0] * n_stores
    assert (busy_edges, busy_div4) == (hold_edges, hold_edges // 4)
    assert events["start"] < events["first_store"] < events["last_write"]
    assert (
        events["last_write"]
        < events["last_response"]
        < events["sync"]
        <= events["fence"]
    )
    assert len(retired) == 1 and retired[0][1] == 2
    assert events["fence"] < retired[0][0] < events["repark"]
    assert await dm.read_gpr(10) == 2
    assert await dm.read_mem(_PRESSURE_PAIR, 8) == _NEW_PAIR
    clocks, remainder = divmod(events["first_store"] - origin, period)
    assert remainder == 0
    phase = int(clocks) % 4
    cocotb.log.info(
        "SD burst n=%d delay=%d first_store_phase=%d busy_soc=%d busy_div4=%d "
        "mirrors=%d responses=%d overflows=0 cmderr=0 a0=2",
        n_stores,
        delay,
        phase,
        busy_edges,
        busy_div4,
        len(writes),
        len(responses),
    )
    return phase


@cocotb.test()
@takes_last_edge
async def test_fence_i_debug_mirror_pressure_controls(dut: Any) -> None:
    """Single-SD and small-burst controls publish the patch before execution."""
    dm = await _setup_mirror_pressure(dut)
    for count in (1,) if _ASYNC_CPU_CLOCK else (1, 16):
        await _run_mirror_pressure(dut, dm, count, 0, 0)
    await ClockCycles(dut.i_clk, 10)


@cocotb.test()
@takes_last_edge
async def test_fence_i_debug_mirror_pressure(dut: Any) -> None:
    """Drain every SD before FENCE.I at all four first-store phases."""
    dm = await _setup_mirror_pressure(dut)
    for count, hold in ((24, 16),) if _ASYNC_CPU_CLOCK else ((22, 0), (24, 128)):
        phases = set()
        for delay in range(24):
            phases.add(await _run_mirror_pressure(dut, dm, count, hold, delay))
            if len(phases) == 4:
                break
        assert phases == {0, 1, 2, 3}, (count, hold, phases)
    await ClockCycles(dut.i_clk, 10)


_BRAM_PATCH_ADDR = 0x1E000
_BRAM_QUEUE_BASE = 0x1E010
_BRAM_CASE_ADDR = 0x1E100
_BRAM_SLED_BASE = 0x1E200
_BRAM_SLED_COUNT = 96
_BRAM_SLED_END = _BRAM_SLED_BASE + (_BRAM_SLED_COUNT * 4)
_BRAM_RESULTS_ADDR = 0x1E400

_INSN_OLD0 = addi(5, 0, 1)
_INSN_OLD4 = addi(5, 5, 2)
_INSN_NEW0 = addi(5, 0, 17)
_INSN_NEW4 = addi(5, 5, 23)
_INSN_RET = 0x00008067
_SW_NOP = 0x00000013


@dataclass
class _MirrorStore:
    """One Port-B word store and its subsequent programming-port events."""

    address: int
    store_cycle: int
    read_cycle: int | None = None
    write_cycle: int | None = None
    imem_data: int | None = None


class _MirrorPhaseMonitor:
    """Match every store to its mirror, including the restores and result stores."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.writer = self.soc.u_slice_writer
        self.dmem = self.soc.data_memory
        self.stores: list[_MirrorStore] = []
        self.pending: deque[tuple[int, _MirrorStore | None]] = deque()
        self.reqs_accepted = 0
        self.imem_writes = 0
        self._running = False
        self._task: Any = None

    def start(self) -> None:
        self._running = True
        self._task = cocotb.start_soon(self._run())

    async def stop(self) -> None:
        self._running = False
        await self._task

    def _sample(self) -> dict[str, int]:
        return {
            "div4": int(self.dut.i_clk_div4.value),
            "req_valid": int(self.writer.i_req_valid.value),
            "req_ready": int(self.writer.o_req_ready.value),
            "req_mirror": int(self.writer.i_req_mirror.value),
            "req_word": int(self.writer.i_req_word_addr.value),
            "fifo_occ": int(self.writer.u_req_fifo.write_occupancy.value),
            "req_cnt": int(self.writer.req_count_q.value),
            "done_cnt": int(self.writer.done_count_core.value),
            "state": int(self.writer.state_q.value),
            "port_busy": int(self.writer.i_port_busy.value),
            "imem_we": int(self.writer.o_imem_we.value),
            "port_a_addr": int(self.writer.o_port_a_byte_addr.value),
            "port_a_data": int(self.writer.o_port_a_data.value),
            "b_we": int(self.dmem.i_port_b_byte_write_enable.value),
            "a_row": int(self.dmem.port_a_word_address.value),
            "b_row": int(self.dmem.port_b_word_address.value),
        }

    async def _run(self) -> None:
        await ReadOnly()
        prev = self._sample()
        cycle = 0
        while self._running:
            await RisingEdge(self.dut.i_clk)
            cycle += 1
            await ReadOnly()
            now = self._sample()
            div4_edge = not prev["div4"] and now["div4"]
            # Both clocks sample the pre-edge values. A same-row write makes
            # the entire read undefined, regardless of the simulator's data.
            if div4_edge and prev["state"] == 1 and not prev["port_busy"]:
                assert now["state"] == 2 and self.pending
                address, store = self.pending[0]
                assert store is not None and store.read_cycle is None
                assert prev["a_row"] == address >> 3
                assert not (prev["b_we"] and prev["b_row"] == prev["a_row"]), (
                    f"Port-B write collided with MirrorRead at {address:#x}, cycle {cycle}"
                )
                store.read_cycle = cycle

            if div4_edge and prev["imem_we"]:
                self.imem_writes += 1
                address, store = self.pending.popleft()
                assert prev["port_a_addr"] == address
                if store is not None:
                    assert store.read_cycle is not None
                    assert store.store_cycle < store.read_cycle < cycle
                    store.write_cycle = cycle
                    store.imem_data = prev["port_a_data"]

            # Every store in the sweep is a single sw. Check the matching
            # port, row, byte enables and outstanding depth on that very edge.
            push = prev["req_valid"] and prev["req_ready"]
            assert bool(prev["b_we"]) == bool(push and prev["req_mirror"])
            if push:
                self.reqs_accepted += 1
                address = prev["req_word"] << 2
                store = None
                if prev["req_mirror"]:
                    assert prev["b_row"] == address >> 3
                    assert prev["b_we"] == 0xF << (address & 4)
                    assert (
                        prev["fifo_occ"] == 0 and prev["req_cnt"] == prev["done_cnt"]
                    ), f"write at {address:#x} bypassed an earlier mirror: {prev}"
                    assert not self.pending
                    store = _MirrorStore(address, cycle)
                    self.stores.append(store)
                self.pending.append((address, store))
            prev = now


async def _write_bram_words(dm: DebugModule, base_addr: int, words: list[int]) -> None:
    """Write a sequence of 32-bit words into BRAM via 64-bit progbuf stores."""
    padded = list(words)
    if len(padded) & 1:
        padded.append(_SW_NOP)
    await dm.write_gpr(dm.S0, base_addr)
    for idx in range(0, len(padded), 2):
        dword = (padded[idx] & 0xFFFFFFFF) | ((padded[idx + 1] & 0xFFFFFFFF) << 32)
        await dm.write_gpr(dm.S1, dword)
        await dm.exec_progbuf([store(dm.S1, dm.S0, 8), addi(dm.S0, dm.S0, 8)])


async def _install_sibling_mirror_helper(dm: DebugModule) -> None:
    """Install the Debug-Mode delay sled and two-store runner in low BRAM."""
    # Patch word 2 holds ret so jalr x1, s0 executes offsets 0 and 4 and returns.
    await _write_bram_words(dm, _BRAM_PATCH_ADDR + 8, [_INSN_RET, _SW_NOP])

    # Fill 96 consecutive dependent xor t1, t1, t1 words at _BRAM_SLED_BASE.
    await dm.write_gpr(dm.S0, _BRAM_SLED_BASE)
    await dm.write_gpr(dm.S1, _BRAM_SLED_END)
    await dm.write_gpr(10, enc_r(0, 6, 6, Funct3.XOR, 6))
    await dm.exec_progbuf(
        [
            store(10, dm.S0, 4, 0),
            addi(dm.S0, dm.S0, 4),
            enc_fence_i(),
            enc_b(dm.S1, dm.S0, Funct3.BLT, -12),
        ]
    )
    sled_tail = [
        enc_r(0, 6, 12, Funct3.ADD_SUB, 30),  # 0x00: add t5, a2, t1
        enc_b(0, 31, Funct3.BEQ, 8),  # 0x04: beqz t6, +8 -> 0x0C (skip sw on warmup)
        enc_s(11, 30, Funct3.WORD, 0),  # 0x08: sw a1, 0(t5) (Store 2)
        enc_i_jalr(0, 1, 0),  # 0x0C: ret
    ]
    await _write_bram_words(dm, _BRAM_SLED_END, sled_tail)

    run_case_words = [
        enc_s(19, 8, Funct3.WORD, 0),  # 0x00: sw s3, 0(s0) (old0)
        enc_s(20, 8, Funct3.WORD, 4),  # 0x04: sw s4, 4(s0) (old4)
        enc_fence_i(),  # 0x08: fence.i
        enc_i(0, 0, Funct3.ADD_SUB, 6),  # 0x0C: addi t1, x0, 0
        enc_i(0, 0, Funct3.ADD_SUB, 31),  # 0x10: addi t6, x0, 0 (warmup mode)
        enc_i(-(_BRAM_SLED_COUNT * 4), 16, Funct3.ADD_SUB, 28),  # 0x14: t3 = sled_base
        enc_i_jalr(0, 28, 1),  # 0x18: warm entire sled L1I lines
        enc_i(1, 0, Funct3.ADD_SUB, 31),  # 0x1C: addi t6, x0, 1 (live Store 2)
        enc_i(2, 14, Funct3.SLL, 28),  # 0x20: slli t3, a4, 2
        enc_r(0x20, 28, 16, Funct3.ADD_SUB, 28),  # 0x24: sub t3, a6, t3
        enc_i(0, 29, Funct3.ADD_SUB, 30),  # 0x28: addi t5, t4, 0 (phase p)
        enc_b(0, 30, Funct3.BEQ, 12),  # 0x2C: beqz t5, +12 -> 0x38
        enc_i(-1, 30, Funct3.ADD_SUB, 30),  # 0x30: addi t5, t5, -1
        enc_b(0, 30, Funct3.BNE, -4),  # 0x34: bnez t5, -4 -> 0x30
        enc_r(0, 30, 10, Funct3.ADD_SUB, 10),  # 0x38: add a0, a0, t5 (phase sync)
        enc_r(0, 30, 18, Funct3.ADD_SUB, 18),  # 0x3C: add s2, s2, t5 (phase sync)
        enc_b(0, 13, Funct3.BEQ, 32),  # 0x40: beqz a3, +32 -> 0x60
        enc_i(1, 0, Funct3.ADD_SUB, 30),  # 0x44: addi t5, x0, 1
        enc_b(30, 13, Funct3.BEQ, 20),  # 0x48: beq a3, t5, +20 -> 0x5C
        enc_s(21, 10, Funct3.WORD, 32),  # 0x4C: sw s5, 32(a0)
        enc_s(21, 10, Funct3.WORD, 24),  # 0x50: sw s5, 24(a0)
        enc_s(21, 10, Funct3.WORD, 16),  # 0x54: sw s5, 16(a0)
        enc_s(21, 10, Funct3.WORD, 8),  # 0x58: sw s5, 8(a0)
        enc_s(21, 10, Funct3.WORD, 0),  # 0x5C: sw s5, 0(a0)
        enc_b(0, 14, Funct3.BLT, 20),  # 0x60: blt a4, x0, +20 -> 0x74
        enc_s(9, 18, Funct3.WORD, 0),  # 0x64: sw s1, 0(s2) (Store 1)
        enc_i_jalr(0, 28, 1),  # 0x68: jalr ra, t3, 0
        enc_j(0, 16),  # 0x6C: j +16 -> 0x7C
        _SW_NOP,  # 0x70: nop
        enc_s(9, 18, Funct3.WORD, 0),  # 0x74: sw s1, 0(s2) (zero-gap Store 1)
        enc_s(11, 12, Funct3.WORD, 0),  # 0x78: sw a1, 0(a2) (zero-gap Store 2)
        enc_fence_i(),  # 0x7C: fence.i
        enc_i_jalr(0, 8, 1),  # 0x80: jalr ra, s0, 0
        enc_s(5, 17, Funct3.WORD, 0),  # 0x84: sw x5, 0(a7)
        enc_i(4, 17, Funct3.ADD_SUB, 17),  # 0x88: addi a7, a7, 4
        enc_i(1, 14, Funct3.ADD_SUB, 14),  # 0x8C: addi a4, a4, 1
        enc_b(15, 14, Funct3.BLT, -144),  # 0x90: blt a4, a5, -144 -> 0x00
        enc_i_jalr(0, 22, 0),  # 0x94: jalr x0, s6, 0
    ]
    await _write_bram_words(dm, _BRAM_CASE_ADDR, run_case_words)
    await dm.fence_i()
    # Set sweep-invariant arguments once.
    await dm.write_gpr(10, _BRAM_QUEUE_BASE)
    await dm.write_gpr(16, _BRAM_SLED_END)
    await dm.write_gpr(19, _INSN_OLD0)
    await dm.write_gpr(20, _INSN_OLD4)
    await dm.write_gpr(21, _SW_NOP)
    await dm.write_gpr(23, _BRAM_CASE_ADDR)


async def _run_sibling_sweep(
    dm: DebugModule,
    mon: _MirrorPhaseMonitor,
    order: tuple[int, int],
    backlog: int,
    k_start: int,
    k_end: int,
    phase_p: int = 0,
) -> None:
    """Vary store spacing and check both halves and execution in each trial."""
    off1, off2 = order
    val1 = _INSN_NEW0 if off1 == 0 else _INSN_NEW4
    val2 = _INSN_NEW0 if off2 == 0 else _INSN_NEW4
    k_start_u64 = k_start & 0xFFFFFFFFFFFFFFFF
    await dm.write_gpr(dm.S0, _BRAM_PATCH_ADDR)
    await dm.write_gpr(dm.S1, val1)
    await dm.write_gpr(11, val2)
    await dm.write_gpr(12, _BRAM_PATCH_ADDR + off2)
    await dm.write_gpr(13, backlog)
    await dm.write_gpr(14, k_start_u64)
    await dm.write_gpr(15, k_end)
    await dm.write_gpr(17, _BRAM_RESULTS_ADDR)
    await dm.write_gpr(18, _BRAM_PATCH_ADDR + off1)
    await dm.write_gpr(29, phase_p)

    start_idx = len(mon.stores)
    await dm.exec_progbuf([enc_i_jalr(0, 23, 22)])
    await dm.fence_i()

    stores = mon.stores[start_idx:]
    prefix = [(_BRAM_QUEUE_BASE + 8 * i, _SW_NOP) for i in reversed(range(backlog))]
    per_trial = 5 + backlog
    count = k_end - k_start
    assert len(stores) == count * per_trial, (order, backlog, len(stores))
    gaps = []
    for idx in range(count):
        trial = stores[idx * per_trial : (idx + 1) * per_trial]
        expected = [
            (_BRAM_PATCH_ADDR, _INSN_OLD0),
            (_BRAM_PATCH_ADDR + 4, _INSN_OLD4),
            *prefix,
            (_BRAM_PATCH_ADDR + off1, val1),
            (_BRAM_PATCH_ADDR + off2, val2),
            (_BRAM_RESULTS_ADDR + 4 * idx, 40),
        ]
        assert [(s.address, s.imem_data) for s in trial] == expected, (
            f"order={order} prefix={backlog} k={k_start + idx} stores={trial}"
        )
        first, second = trial[-3:-1]
        assert first.read_cycle is not None and first.write_cycle is not None
        assert first.read_cycle < first.write_cycle < second.store_cycle, trial
        gaps.append(second.store_cycle - first.store_cycle)

    # Independently read the executed x5 results back through the data port.
    await dm.write_gpr(dm.S0, _BRAM_RESULTS_ADDR)
    for idx in range(0, count, 2):
        size = 8 if idx + 1 < count else 4
        await dm.exec_progbuf([load(dm.S1, dm.S0, size, imm=idx * 4)])
        result = await dm.read_gpr(dm.S1)
        assert result == (40 | (40 << 32) if size == 8 else 40), (
            f"order={order} prefix={backlog} k={k_start + idx} result={result:#x}"
        )
    cocotb.log.info(
        "order=%s prefix=%d phase=%d trials=%d store gaps=%s, all mirrors drained and x5=40",
        order,
        backlog,
        phase_p,
        count,
        gaps,
    )


async def _check_sibling_stores(dut: Any, *, asynchronous: bool) -> None:
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=2 if asynchronous else 1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=int(asynchronous)), cocotb.log)
    await dm.activate()
    await dm.halt()
    await _install_sibling_mirror_helper(dm)

    mon = _MirrorPhaseMonitor(dut)
    mon.start()
    # Keep the delay ranges that previously put the sibling write before,
    # during and after MirrorRead. The prefix stores now drain individually.
    for order in ((0, 4), (4, 0)):
        for backlog, start, end in ((0, -1, 10), (1, 10, 26), (5, 50, 66)):
            if asynchronous:
                await _run_sibling_sweep(dm, mon, order, backlog, -1, 2)
            else:
                for phase in (0, 1):
                    await _run_sibling_sweep(dm, mon, order, backlog, start, end, phase)
    await mon.stop()
    await ClockCycles(dut.i_clk, 16)
    assert int(mon.writer.o_all_done.value) == 1
    assert not mon.pending
    assert mon.reqs_accepted == mon.imem_writes


@cocotb.test(skip=bool(os.environ.get("FROST_CPU_PERIOD_PS")))
@takes_last_edge
async def test_debug_mirror_sibling_store_phases_sync(dut: Any) -> None:
    """Both common-clock sibling-store orders wait for each preceding mirror."""
    await _check_sibling_stores(dut, asynchronous=False)


@cocotb.test(skip=not bool(os.environ.get("FROST_CPU_PERIOD_PS")))
@takes_last_edge
async def test_debug_mirror_sibling_store_phases_async(dut: Any) -> None:
    """An asynchronous CPU clock also serializes sibling Debug-Mode stores."""
    await _check_sibling_stores(dut, asynchronous=True)


class _NdmresetMonitor:
    """Observe local AXI transactions, core resets, and slice-writer pushes."""

    def __init__(self, dut: Any, target_addr: int, work_line: int) -> None:
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.target_addr = target_addr
        self.target_word_addr = target_addr >> 2
        self.work_line = work_line
        self.cycle = 0
        self.cmd_start_cycle: int | None = None
        self.local_busy_windows: list[tuple[int, int, int]] = []
        self._busy_start: int | None = None
        self._busy_address = 0
        self.work_fetch_cycle: int | None = None
        self.aw_accept_cycle: int | None = None
        self.aw_saw_debug_mode = False
        self.aw_saw_local_busy = False
        self.aw_fetch_address: int | None = None
        self.aw_buffered_w = False
        self.aw_saw_user = 0
        self.rst_core_cycle: int | None = None
        self.dbg_drop_cycle: int | None = None
        self.w_drain_cycle: int | None = None
        self.w_debug_mode: int | None = None
        self.w_user: int | None = None
        self.b_fire_cycle: int | None = None
        self.bresp: int | None = None
        self.saw_debug_soc_rst = False
        self.saw_soc_axi_rst = False
        self.mirror_pushes = 0
        self.dbg_bram_store_hits = 0
        self._running = False
        self._task: Any = None

    def start(self) -> None:
        self._running = True
        self._task = cocotb.start_soon(self._run())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            await self._task
            self._task = None
            await RisingEdge(self.dut.i_clk)

    async def _run(self) -> None:
        soc = self.soc
        slave = soc.bus_slave
        writer = soc.u_slice_writer
        dm_rtl = soc.u_debug_module
        while self._running:
            await RisingEdge(self.dut.i_clk)
            await ReadOnly()
            cyc = self.cycle
            self.cycle += 1

            if self.cmd_start_cycle is None and int(dm_rtl.cmd_busy.value) == 1:
                self.cmd_start_cycle = cyc

            if int(slave.local_busy_q.value):
                if self._busy_start is None:
                    self._busy_start = cyc
                    self._busy_address = int(soc.local_addr.value)
                    if (
                        self.cmd_start_cycle is not None
                        and self.work_fetch_cycle is None
                        and int(soc.local_instruction.value)
                        and self._busy_address == self.work_line
                    ):
                        self.work_fetch_cycle = cyc
            elif self._busy_start is not None:
                self.local_busy_windows.append(
                    (self._busy_start, cyc - 1, self._busy_address)
                )
                self._busy_start = None

            if (
                self.aw_accept_cycle is None
                and int(slave.i_axi_awvalid.value) == 1
                and int(slave.o_axi_awready.value) == 1
                and int(slave.i_axi_awaddr.value) == self.target_addr
            ):
                self.aw_accept_cycle = cyc
                self.aw_saw_debug_mode = int(soc.dbg_debug_mode.value) == 1
                self.aw_saw_local_busy = int(slave.local_busy_q.value) == 1
                if int(soc.local_read_instruction_q.value) and int(
                    soc.local_instruction.value
                ):
                    self.aw_fetch_address = int(soc.local_addr.value)
                # AW and W enter together. The instruction read prevents
                # the W skid from draining into the local port on this edge.
                self.aw_buffered_w = (
                    int(slave.i_axi_wvalid.value) == 1
                    and int(slave.o_axi_wready.value) == 1
                    and int(slave.w_valid.value) == 1
                    and int(slave.w_ready.value) == 0
                )
                self.aw_saw_user = int(slave.i_axi_awuser.value) & 1

            if self.cmd_start_cycle is not None:
                if int(soc.debug_soc_rst.value) == 1:
                    self.saw_debug_soc_rst = True
                if int(soc.soc_axi_rst.value) == 1:
                    self.saw_soc_axi_rst = True
                if self.rst_core_cycle is None and int(soc.rst_core.value) == 1:
                    self.rst_core_cycle = cyc
                if (
                    self.rst_core_cycle is not None
                    and self.dbg_drop_cycle is None
                    and int(soc.dbg_debug_mode.value) == 0
                ):
                    self.dbg_drop_cycle = cyc

            if self.aw_accept_cycle is not None:
                if self.w_drain_cycle is None and cyc > self.aw_accept_cycle:
                    assert int(slave.aw_valid_q.value), (
                        "buffered AW lost before local issue"
                    )
                    assert int(slave.w_valid.value), (
                        "buffered W lost before local issue"
                    )
                    assert not int(slave.o_axi_wready.value), (
                        "W skid accepted another beat"
                    )
                    if int(slave.w_ready.value):
                        self.w_drain_cycle = cyc
                        self.w_debug_mode = int(soc.dbg_debug_mode.value)
                        self.w_user = int(soc.local_req_user.value) & 1

                if (
                    self.w_drain_cycle is not None
                    and self.b_fire_cycle is None
                    and cyc >= self.w_drain_cycle
                    and int(slave.o_axi_bvalid.value) == 1
                    and int(slave.i_axi_bready.value) == 1
                ):
                    assert int(writer.o_all_done.value), "B preceded mirror completion"
                    self.b_fire_cycle = cyc
                    self.bresp = int(soc.o_axi_bresp.value)

            if (
                int(writer.i_req_valid.value) == 1
                and int(writer.o_req_ready.value) == 1
                and int(writer.i_req_word_addr.value) == self.target_word_addr
                and int(writer.i_req_mirror.value) == 1
            ):
                self.mirror_pushes += 1

            if (
                int(soc.dbg_bram_store.value) == 1
                and int(soc.dbg_bram_store_addr.value) == self.target_addr
            ):
                self.dbg_bram_store_hits += 1
                assert int(soc.local_debug_q.value) == 1, (
                    "lost tag on staged BRAM write"
                )


async def _preshift_dmcontrol_exit1_dr(dtm: Dtm, data: int) -> None:
    """Shift a DMI write to DM_DMCONTROL and hold the TAP in Exit1-DR."""
    await dtm.select_ir(IR_DMI)
    jtag = dtm.jtag
    width = dtm.abits + 34
    value = (
        ((DM_DMCONTROL & ((1 << dtm.abits) - 1)) << 34)
        | ((data & 0xFFFFFFFF) << 2)
        | DMI_OP_WRITE
    )
    await jtag.clock(1, 0)  # Select-DR
    await jtag.clock(0, 0)  # Capture-DR
    await jtag.clock(0, 0)  # Shift-DR
    for bit_idx in range(width):
        last = bit_idx == width - 1
        await jtag.clock(1 if last else 0, (value >> bit_idx) & 1)


async def _setup_progbuf_sw_stub(
    dm: DebugModule,
    loop_line: int,
    work_line: int,
    cold_line: int,
) -> None:
    """Install the countdown, store and two sequential cold instruction lines."""
    # Keep the seven instructions in one line. A speculative loop exit jumps
    # back to loop_line (s2) until the counter reaches zero and selects s3's
    # offset to work_line.
    loop_words = [
        addi(7, 7, -1),
        enc_b(0, 7, Funct3.BNE, -4),
        enc_i(1, 7, Funct3.SLTU, 30),  # sltiu t5, t2, 1
        enc_r(0x20, 30, 0, Funct3.ADD_SUB, 30),  # sub t5, x0, t5
        enc_r(0x00, 19, 30, Funct3.AND, 30),  # and t5, t5, s3
        enc_r(0x00, 30, 18, Funct3.ADD_SUB, 30),  # add t5, s2, t5
        enc_i_jalr(0, 30, 0),  # jalr x0, t5, 0
    ]
    work_words = [
        enc_r(0x00, 7, 8, Funct3.ADD_SUB, 8),
        store(9, 8, 4, 0),
        addi(0, 0, 0),
        addi(0, 0, 0),
        addi(0, 0, 0),
        addi(0, 0, 0),
        addi(0, 0, 0),
        addi(0, 0, 0),
    ]
    await _write_bram_words(dm, loop_line, loop_words)
    await _write_bram_words(dm, work_line, work_words)
    await _write_bram_words(dm, cold_line, [_INSN_RET, _INSN_RET])
    await _write_bram_words(dm, cold_line + 0x20, [_INSN_RET, _INSN_RET])


async def _run_progbuf_sw_case(
    dut: Any,
    *,
    pulse_ndmreset: bool,
    trigger_after_work: int = 16,
    loop_line: int = 0x1E200,
    work_line: int = 0x1E300,
    cold_line: int = 0x1E320,
    target_addr: int = 0x1E280,
) -> None:
    """Execute a program-buffer sw while fetch holds the local port."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=0), cocotb.log)
    await dm.activate()
    await dm.halt()

    await _setup_progbuf_sw_stub(dm, loop_line, work_line, cold_line)
    await _write_bram_words(dm, target_addr, [_INSN_OLD0, _INSN_RET])

    await dm.write_gpr(dm.S0, target_addr)
    await dm.write_gpr(dm.S1, _INSN_NEW0)
    await dm.write_gpr(18, loop_line)
    await dm.write_gpr(19, work_line - loop_line)
    await dm.write_gpr(7, 200)
    await dm.write_progbuf([enc_i_jalr(0, 18, 1), INSN_EBREAK])

    mon = _NdmresetMonitor(dut, target_addr, work_line)
    mon.start()
    cmd_word = dm.access_register(0, write=False, transfer=False, postexec=True)
    await dm.dtm.write(DM_COMMAND, cmd_word)

    cmd_busy_at_ndmreset = False
    if not pulse_ndmreset:
        err = await dm.wait_command()
        assert err == 0, f"control command failed with cmderr={err}"
        await ClockCycles(dut.i_clk, 8)
        await mon.stop()
    else:
        for _ in range(100):
            if mon.cmd_start_cycle is not None:
                break
            await RisingEdge(dut.i_clk)
        if mon.cmd_start_cycle is None:
            await mon.stop()
            raise RuntimeError("cmd_busy never asserted")

        await _preshift_dmcontrol_exit1_dr(
            dm.dtm, DMCONTROL_DMACTIVE | DMCONTROL_NDMRESET
        )
        for _ in range(1500):
            if mon.work_fetch_cycle is not None:
                break
            await RisingEdge(dut.i_clk)
        if mon.work_fetch_cycle is None:
            await mon.stop()
            raise RuntimeError("did not reach work fetch window")
        target_trig_cycle = mon.work_fetch_cycle + trigger_after_work
        if mon.cycle > target_trig_cycle:
            await mon.stop()
            raise RuntimeError(
                f"Exit1-DR preshift finished too late: cyc={mon.cycle} target={target_trig_cycle}"
            )
        while mon.cycle < target_trig_cycle:
            await RisingEdge(dut.i_clk)

        # dtm_core samples the update on the rising TCK edge leaving Update-DR.
        async def sample_busy_on_update() -> bool:
            await RisingEdge(dut.i_jtag_tck)
            await ReadOnly()
            return (
                int(dut.cpu_and_memory_subsystem.soc.u_debug_module.cmd_busy.value) == 1
            )

        await jtag.clock(1, 0)  # Enter Update-DR
        busy_sample = cocotb.start_soon(sample_busy_on_update())
        await jtag.clock(0, 0)  # Update-DR -> Run-Test/Idle
        cmd_busy_at_ndmreset = await busy_sample
        if RVY:
            # The low RAM serves nothing before its tags are swept, and the
            # sweep starts when the reset ends: the store waits for both.
            # Without a halt request the hart is still out of Debug Mode then.
            await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        # B now waits for the div4 programming port and completion crossing.
        for _ in range(1024 if RVY else 128):
            await RisingEdge(dut.i_clk)
            if mon.b_fire_cycle is not None:
                break
        await mon.stop()

        await dm.dtm.write(
            DM_DMCONTROL,
            DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ | DMCONTROL_ACKHAVERESET,
        )
        await dm.ack_havereset()
        await dm.wait_command()
        await dm.halt()
        if await dm.cmderr():
            await dm.clear_cmderr()

    if not pulse_ndmreset:
        await dm.fence_i()

    data_val = await dm.read_mem(target_addr, 4)
    await dm.write_gpr(dm.S0, target_addr)
    await dm.write_gpr(5, 0)
    await dm.exec_progbuf([enc_i_jalr(0, dm.S0, 1)])
    insn_x5 = await dm.read_gpr(5)

    cocotb.log.info(
        "progbuf ndmreset=%s: cmd=%s work=%s trig=%s busy_wins=%s aw=%s rst=%s dbg_drop=%s w_drain=%s b=%s "
        "bresp=%s pushes=%s w_dbg=%s w_user=%s aw_user=%s data=0x%08x insn_x5=%s cmd_busy=%s",
        pulse_ndmreset,
        mon.cmd_start_cycle,
        mon.work_fetch_cycle,
        (
            mon.work_fetch_cycle + trigger_after_work
            if pulse_ndmreset and mon.work_fetch_cycle is not None
            else None
        ),
        mon.local_busy_windows,
        mon.aw_accept_cycle,
        mon.rst_core_cycle,
        mon.dbg_drop_cycle,
        mon.w_drain_cycle,
        mon.b_fire_cycle,
        mon.bresp,
        mon.mirror_pushes,
        mon.w_debug_mode,
        mon.w_user,
        mon.aw_saw_user,
        data_val,
        insn_x5,
        cmd_busy_at_ndmreset,
    )

    if (
        mon.aw_accept_cycle is None
        or mon.w_drain_cycle is None
        or mon.b_fire_cycle is None
    ):
        raise RuntimeError(
            f"incomplete store handshake aw={mon.aw_accept_cycle} w_drain={mon.w_drain_cycle} b={mon.b_fire_cycle}"
        )
    # The first cold line holds ret. Its sequential prefetch of the next
    # 32-byte line owns the local port when the patch address is accepted.
    expected_fetch = cold_line + 0x20
    if not (
        mon.aw_saw_debug_mode
        and mon.aw_saw_local_busy
        and mon.aw_fetch_address == expected_fetch
        and mon.aw_buffered_w
    ):
        raise RuntimeError(
            "store AW missed fetch-busy Debug-Mode window: "
            f"dbg={mon.aw_saw_debug_mode} busy={mon.aw_saw_local_busy} "
            f"fetch={mon.aw_fetch_address} expected={expected_fetch} w_buffered={mon.aw_buffered_w}"
        )
    assert mon.aw_accept_cycle < mon.w_drain_cycle < mon.b_fire_cycle
    assert not mon.saw_debug_soc_rst and not mon.saw_soc_axi_rst
    assert mon.aw_saw_user == mon.w_user == 1, "lost Debug-Mode AW tag"
    if pulse_ndmreset:
        assert cmd_busy_at_ndmreset, "command was idle at the ndmreset update"
        assert mon.rst_core_cycle is not None and mon.dbg_drop_cycle is not None
        assert (
            mon.aw_accept_cycle
            < mon.rst_core_cycle
            < mon.dbg_drop_cycle
            <= mon.w_drain_cycle
            and mon.w_debug_mode == 0
        ), (
            f"expected reset between AW acceptance and local W drain: aw={mon.aw_accept_cycle} "
            f"rst={mon.rst_core_cycle} dbg_drop={mon.dbg_drop_cycle} "
            f"w_drain={mon.w_drain_cycle} w_dbg={mon.w_debug_mode}"
        )
    else:
        assert mon.rst_core_cycle is None and mon.w_debug_mode == 1

    assert mon.bresp == 0, f"unexpected BRESP={mon.bresp}"
    assert mon.dbg_bram_store_hits == 1, (
        f"expected one write, got {mon.dbg_bram_store_hits}"
    )
    assert mon.mirror_pushes == 1, f"expected one mirror push, got {mon.mirror_pushes}"
    assert data_val == _INSN_NEW0 and insn_x5 == 17, (
        f"program-buffer patch missing: data=0x{data_val:08x} insn_x5={insn_x5}"
    )


@cocotb.test(skip=bool(os.environ.get("FROST_CPU_PERIOD_PS")))
@takes_last_edge
async def test_debug_progbuf_sw_no_reset(dut: Any) -> None:
    """Control without ndmreset: Debug-Mode sw updates both data and instruction copies."""
    await _run_progbuf_sw_case(
        dut,
        pulse_ndmreset=False,
        loop_line=0x1E200,
        work_line=0x1E300,
        cold_line=0x1E320,
        target_addr=0x1E280,
    )


@cocotb.test(skip=bool(os.environ.get("FROST_CPU_PERIOD_PS")))
@takes_last_edge
async def test_debug_progbuf_sw_ndmreset_sync(dut: Any) -> None:
    """A core reset with W buffered preserves the Debug-Mode patch."""
    # The reset reaches the core seven clocks after its trigger. It must follow
    # the acceptance of the store's AW, 21 or 22 clocks after the fetch of the
    # work line, and end Debug Mode on or before W drains three clocks later.
    await _run_progbuf_sw_case(
        dut,
        pulse_ndmreset=True,
        trigger_after_work=16,
        loop_line=0x1E680,
        work_line=0x1E780,
        cold_line=0x1E7A0,
        target_addr=0x1E800,
    )
