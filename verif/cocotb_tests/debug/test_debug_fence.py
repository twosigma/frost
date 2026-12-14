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
    CMDERR_OTHER,
    DCSR_CAUSE_EBREAK,
    DM_COMMAND,
    INSN_C_EBREAK,
    INSN_EBREAK,
    INSN_FENCE_I,
    INSN_NOP,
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


class PreconditionError(RuntimeError):
    """Setup precondition missed rather than target behavior mismatch."""


def _bne(rs1: int, rs2: int, offset: int) -> int:
    imm = offset & 0x1FFE
    return (
        (((imm >> 12) & 1) << 31)
        | (((imm >> 5) & 0x3F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (1 << 12)
        | (((imm >> 1) & 0xF) << 8)
        | (((imm >> 11) & 1) << 7)
        | 0x63
    )


async def _run_mirror_pressure(
    dut: Any,
    dm: DebugModule,
    *,
    pair: int,
    n_stores: int,
    nops: int,
    phase: int,
    busy_mode: str,
    load_progbuf: bool,
) -> dict[str, Any]:
    """Run one debug-mode SD burst followed by FENCE.I and JALR to the last pair."""
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    soc = dut.cpu_and_memory_subsystem.soc
    dm_hw = soc.u_debug_module
    patch2 = addi(10, 0, 2) | (INSN_EBREAK << 32)
    last_lo_word = pair >> 2
    last_hi_word = (pair + 4) >> 2

    if await dm.cmderr() != 0:
        raise PreconditionError("non-zero cmderr before mirror pressure run")
    if not int(soc.slice_all_done.value) or int(soc.mirror_hold_valid_q.value):
        raise PreconditionError("slice writer not idle before mirror pressure run")

    await dm.write_gpr(6, pair - 8 * (n_stores - 1))
    await dm.write_gpr(10, 0)
    if load_progbuf:
        insns = [
            store(dm.S1, 6, 8, 0),
            *([INSN_NOP] * nops),
            addi(6, 6, 8),
            _bne(6, 7, -4 * (2 + nops)),
            INSN_FENCE_I,
            (dm.S0 << 15) | 0x67,
        ]
        await dm.write_progbuf(insns)

    for _ in range(phase):
        await RisingEdge(dut.i_clk)

    cycle = 0
    cmd_start_cycle: int | None = None
    sync_done_cycle: int | None = None
    fence_done_cycle: int | None = None
    repark_cycle: int | None = None
    cmderr_cycle: int | None = None
    busy_cycles = 0
    busy_active = False
    busy_triggered = False
    accepts = 0
    hold_cycles = 0
    overflow_addrs: list[int] = []
    overflow_store_addrs: list[int] = []
    pair_imem_writes: list[tuple[int, int, int]] = []
    bad_b_resps: list[int] = []

    async def monitor_soc() -> None:
        nonlocal cycle, cmd_start_cycle, sync_done_cycle, fence_done_cycle
        nonlocal repark_cycle, cmderr_cycle, busy_cycles, busy_active, busy_triggered
        nonlocal accepts, hold_cycles
        unparked = False
        while True:
            await RisingEdge(dut.i_clk)
            cycle += 1
            if not int(soc.dbg_parked.value):
                if cmd_start_cycle is None:
                    cmd_start_cycle = cycle
                unparked = True
            elif unparked and repark_cycle is None:
                repark_cycle = cycle
            if int(soc.mirror_hold_valid_q.value):
                hold_cycles += 1
            if int(soc.mirror_now_valid.value) and int(soc.slice_req_ready.value):
                accepts += 1
            if int(soc.mirror_overflow.value):
                overflow_addrs.append(int(soc.mirror_now_addr.value))
                if int(soc.dbg_bram_store.value):
                    overflow_store_addrs.append(int(soc.dbg_bram_store_addr.value) & ~7)
            if (
                int(soc.o_imem_sync_done.value)
                and int(hart.fence_i_sync_req.value)
                and sync_done_cycle is None
            ):
                sync_done_cycle = cycle
            if int(hart.fence_i_sync_done.value) and fence_done_cycle is None:
                fence_done_cycle = cycle
            if int(dm_hw.cmderr_q.value) and cmderr_cycle is None:
                cmderr_cycle = cycle
            if (
                int(soc.local_resp_valid.value)
                and int(soc.local_write.value)
                and int(soc.local_resp_status.value) != 0
            ):
                bad_b_resps.append(int(soc.local_resp_status.value))

            if busy_mode == "sync":
                if not busy_triggered and int(soc.dbg_bram_store.value):
                    busy_triggered = True
                    busy_active = True
                if busy_active:
                    busy_cycles += 1
                    dut.i_instr_mem_en.value = 1
                    dut.i_instr_mem_we.value = 0
                    if int(hart.fence_i_sync_req.value) or busy_cycles >= 8192:
                        dut.i_instr_mem_en.value = 0
                        busy_active = False
            elif busy_mode == "hold16":
                if not busy_triggered and int(soc.dbg_bram_store.value):
                    busy_triggered = True
                    busy_active = True
                if busy_active:
                    busy_cycles += 1
                    dut.i_instr_mem_en.value = 1
                    dut.i_instr_mem_we.value = 0
                    if busy_cycles >= 16:
                        dut.i_instr_mem_en.value = 0
                        busy_active = False

    async def monitor_imem() -> None:
        while True:
            await RisingEdge(dut.i_clk_div4)
            if _mirror_write_seen(dut, soc):
                addr = int(soc.prog_port_addr.value)
                if addr in (pair, pair + 4):
                    pair_imem_writes.append(
                        (cycle, addr, int(soc.prog_port_data.value))
                    )

    mon_soc = cocotb.start_soon(monitor_soc())
    mon_imem = cocotb.start_soon(monitor_imem())
    await dm.dtm.write(
        DM_COMMAND, dm.access_register(0, write=False, transfer=False, postexec=True)
    )
    err = await dm.wait_command()
    dut.i_instr_mem_en.value = 0
    mon_soc.cancel()
    mon_imem.cancel()

    if busy_cycles > 8192:
        raise PreconditionError(f"busy duration {busy_cycles} exceeded 8192 clocks")
    if cycle > 32768:
        raise PreconditionError(f"command duration {cycle} exceeded 32768 clocks")
    if fence_done_cycle is None or repark_cycle is None:
        raise PreconditionError(
            f"missing fence ({fence_done_cycle}) or repark ({repark_cycle})"
        )
    if err != 0:
        await dm.clear_cmderr()
    a0 = await dm.read_gpr(10)
    dmem_pair = await dm.read_mem(pair, 8)
    if a0 not in (1, 2):
        raise PreconditionError(f"unexpected a0={a0} after JALR to patched pair")
    if dmem_pair != patch2:
        raise PreconditionError(
            f"final SD did not reach data memory: {dmem_pair:#018x} != {patch2:#018x}"
        )
    if bad_b_resps:
        raise PreconditionError(f"unexpected non-OKAY B response: {bad_b_resps}")

    return {
        "n_stores": n_stores,
        "nops": nops,
        "phase": phase,
        "busy_mode": busy_mode,
        "err": err,
        "a0": a0,
        "accepts": accepts,
        "hold_cycles": hold_cycles,
        "overflows": len(overflow_addrs),
        "last_lo_refused": last_lo_word in overflow_addrs,
        "last_hi_refused": last_hi_word in overflow_addrs,
        "pair_overflow_refused": pair in overflow_store_addrs,
        "pair_imem_writes": pair_imem_writes,
        "busy_cycles": busy_cycles,
        "fence_done_cycle": fence_done_cycle,
        "sync_done_cycle": sync_done_cycle,
        "repark_cycle": repark_cycle,
        "cmderr_cycle": cmderr_cycle,
        "cmd_cycles": cycle,
    }


async def _setup_mirror_pressure(dut: Any) -> tuple[DebugModule, int, int]:
    """Halt the hart and initialise registers for debug mirror-pressure trials."""
    dm = await _halt(dut)
    pair = 0x1E800
    patch1 = addi(10, 0, 1) | (INSN_EBREAK << 32)
    patch2 = addi(10, 0, 2) | (INSN_EBREAK << 32)
    await dm.write_gpr(dm.S0, pair)
    await dm.write_gpr(dm.S1, patch2)
    await dm.write_gpr(7, pair + 8)
    await dm.write_gpr(11, patch1)
    return dm, pair, patch2


@cocotb.test()
@takes_last_edge
async def test_fence_i_debug_mirror_pressure_controls(dut: Any) -> None:
    """Single-SD and small-burst controls publish the patch cleanly before execution."""
    dm, pair, patch2 = await _setup_mirror_pressure(dut)
    lo_val = patch2 & 0xFFFFFFFF
    hi_val = patch2 >> 32

    await dm.exec_progbuf([store(11, dm.S0, 8), INSN_FENCE_I])
    for n_stores in (1,) if _ASYNC_CPU_CLOCK else (1, 16):
        await dm.exec_progbuf([store(11, dm.S0, 8), INSN_FENCE_I])
        ctrl = await _run_mirror_pressure(
            dut,
            dm,
            pair=pair,
            n_stores=n_stores,
            nops=0,
            phase=0,
            busy_mode="free",
            load_progbuf=True,
        )
        cocotb.log.info("mirror-pressure-ctrl n=%d: %s", n_stores, ctrl)
        assert ctrl["err"] == 0 and ctrl["a0"] == 2 and ctrl["overflows"] == 0
        assert [(a, d) for _, a, d in ctrl["pair_imem_writes"]] == [
            (pair, lo_val),
            (pair + 4, hi_val),
        ]
    await ClockCycles(dut.i_clk, 10)


# Expected failure on synchronous clocks: FENCE.I completes and executes stale
# instruction word a0=1 before cmderr 7 reports debug mirror FIFO overflow.
@cocotb.test(expect_fail=not _ASYNC_CPU_CLOCK)
@takes_last_edge
async def test_fence_i_debug_mirror_pressure(dut: Any) -> None:
    """Stale low-code instruction executes after FENCE.I before cmderr 7 reports mirror FIFO overflow."""
    dm, pair, patch2 = await _setup_mirror_pressure(dut)
    lo_val = patch2 & 0xFFFFFFFF
    hi_val = patch2 >> 32

    async def seed_pair() -> None:
        await dm.exec_progbuf([store(11, dm.S0, 8), INSN_FENCE_I])

    if _ASYNC_CPU_CLOCK:
        for phase in range(4):
            await seed_pair()
            res = await _run_mirror_pressure(
                dut,
                dm,
                pair=pair,
                n_stores=24,
                nops=0,
                phase=phase,
                busy_mode="hold16",
                load_progbuf=True,
            )
            cocotb.log.info("mirror-pressure-async phase=%d: %s", phase, res)
            if res["busy_cycles"] != 16:
                raise PreconditionError(
                    f"expected 16 busy clocks in async mode, got {res['busy_cycles']}"
                )
            assert res["err"] == 0 and res["a0"] == 2 and res["overflows"] == 0
            assert (pair, lo_val) in [(a, d) for _, a, d in res["pair_imem_writes"]]
            assert (pair + 4, hi_val) in [(a, d) for _, a, d in res["pair_imem_writes"]]
        await ClockCycles(dut.i_clk, 10)
        return

    # (a) Common clock, programming port free across all four div4 phases at n=22.
    free_hits: list[dict[str, Any]] = []
    for phase in range(4):
        await seed_pair()
        res = await _run_mirror_pressure(
            dut,
            dm,
            pair=pair,
            n_stores=22,
            nops=0,
            phase=phase,
            busy_mode="free",
            load_progbuf=True,
        )
        cocotb.log.info("mirror-pressure-free-n22 phase=%d: %s", phase, res)
        if not (
            res["overflows"] > 0
            and res["last_lo_refused"]
            and not res["pair_imem_writes"]
            and res["sync_done_cycle"] is not None
            and res["sync_done_cycle"] <= res["fence_done_cycle"] < res["repark_cycle"]
            and res["cmderr_cycle"] is not None
            and res["cmderr_cycle"] >= res["repark_cycle"]
        ):
            raise PreconditionError(f"free n=22 phase={phase} missed setup: {res}")
        free_hits.append(res)

    # (b) Forced pressure: 24 SDs with programming port busy until sync request.
    await seed_pair()
    forced = await _run_mirror_pressure(
        dut,
        dm,
        pair=pair,
        n_stores=24,
        nops=0,
        phase=0,
        busy_mode="sync",
        load_progbuf=True,
    )
    cocotb.log.info("mirror-pressure-forced: %s", forced)
    if not (
        0 < forced["busy_cycles"] <= 8192
        and forced["overflows"] > 0
        and forced["pair_overflow_refused"]
        and not forced["pair_imem_writes"]
        and forced["sync_done_cycle"] is not None
        and forced["sync_done_cycle"]
        <= forced["fence_done_cycle"]
        < forced["repark_cycle"]
        and forced["cmderr_cycle"] is not None
        and forced["cmderr_cycle"] >= forced["repark_cycle"]
    ):
        raise PreconditionError(f"forced pressure missed setup: {forced}")

    for label, res in [
        *[(f"free-p{r['phase']}", r) for r in free_hits],
        ("forced-24sd", forced),
    ]:
        assert not (res["a0"] == 1 and res["err"] == CMDERR_OTHER), (
            f"{label}: FENCE.I executed stale a0=1 at fence_done={res['fence_done_cycle']} "
            f"before cmderr={res['err']} at cmderr_cycle={res['cmderr_cycle']}"
        )
        assert res["a0"] == 2 and res["err"] == 0
    await ClockCycles(dut.i_clk, 10)
