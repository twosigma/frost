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

"""Check a cold Svpbmt doubleword load across a common-clock CPU-only reset."""

from typing import Any, Literal

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.axi.axi_models import AxiSlaveMemory
from cocotb_tests.integration.test_ddr_dma_reset import _alias_program, map_alias
from cocotb_tests.integration.test_memory_cdc_late_alias_core_reset import (
    BYTE,
    NEIGHBOR,
    STORED,
    _store_program,
)
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from config import RVY
from encoders.instruction_encode import enc_i_load


LIMIT = 4096
ALIAS = 0xC000_0000
TARGET = 0x8000_0000
WORD64 = 0x0102_0304_0506_07A5
ResetPoint = Literal["none", "edge0", "active"]


def _alias_dword_program() -> list[tuple[int, int]]:
    """Replace the initial byte load in _alias_program() with a doubleword load."""
    old = enc_i_load(0, 5, 4, 6)
    new = enc_i_load(0, 5, 3, 6)
    program = [(addr, new if word == old else word) for addr, word in _alias_program()]
    assert any(word == new for _, word in program)
    return program


async def _wait_for_alias_acceptance(dut: Any) -> AxiSlaveMemory:
    """Boot to the cycle before cpu_axi_master accepts the ID 32 alias read."""
    ram = await _start_dma(dut, dut.i_clk, image=_alias_dword_program(), reset_ddr=True)
    ram.ready_bias = 1.0
    ram.max_latency = 1
    ram.mem.update({n: b for n, b in enumerate(WORD64.to_bytes(8, "little"))})
    # Sv39 root entry 1 maps VA 0x4000_0000 to TARGET with PBMT=NC.
    map_alias(ram, TARGET)

    master = dut.cpu.cluster_memory.memory_fabric.master
    for _ in range(LIMIT):
        await FallingEdge(dut.i_clk)
        if (
            int(master.i_req_valid.value)
            and int(master.o_req_ready.value)
            and int(master.i_req_id.value) == 32
        ):
            assert not int(master.i_req_write.value)
            assert int(master.i_req_addr.value) == ALIAS
            assert int(master.i_req_size.value) == 3
            assert not int(dut.soc.local_state_q.value)
            assert not int(dut.soc.bus_slave.ar_valid_q.value)
            assert not int(dut.soc.rst_core.value) and not int(dut.cpu_rst.value)
            assert not int(dut.i_ddr_axi_rst.value)
            assert [addr for _, addr, *_ in ram.reads] == [0x1000]
            return ram
    raise AssertionError("Missing cpu_axi_master acceptance for ID 32 alias read")


async def _run_case(dut: Any, reset: ResetPoint, *, reset_cycles: int = 1) -> None:
    """Exercise one cold size-3 alias read with no, edge-0, or active-state-6 reset."""
    assert reset_cycles >= 1
    ram = await _wait_for_alias_acceptance(dut)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    soc = dut.soc
    tier = soc.gen_cached_tier

    if reset == "edge0":
        dut.i_rst.value = 1

    # Edge 0: cpu_axi_master accepts ID 32 size-3 read.
    await RisingEdge(dut.i_clk)
    assert int(master.req_fire.value) == 1
    assert int(master.i_req_id.value) == 32
    assert int(master.i_req_size.value) == 3
    assert int(master.i_req_addr.value) == ALIAS
    assert not int(master.i_req_write.value)
    assert int(dut.i_rst.value) == int(reset == "edge0")
    assert not int(dut.cpu_rst.value) and not int(soc.rst_core.value)
    assert not int(soc.soc_axi_rst.value) and not int(soc.local_state_q.value)

    await Timer(1, unit="ps")
    assert int(master.ar_valid_q.value) == 1
    assert (int(master.pending_q.value) >> 32) & 1 == 1
    assert int(dut.axi_arvalid.value) == 1 and int(dut.axi_arid.value) == 32
    assert int(dut.axi_araddr.value) == ALIAS
    assert int(dut.axi_arsize.value) == 3 and int(dut.axi_arlen.value) == 0
    assert int(soc.rst_core.value) == int(reset == "edge0")
    assert int(dut.cpu_rst.value) == int(reset == "edge0")
    if reset == "edge0" and reset_cycles == 1:
        dut.i_rst.value = 0

    # With a one-edge pulse, reset releases before the registered abort can
    # end the old read. That read needs a home fill while ID 32 is stale.
    drain_old_alias = reset == "edge0" and reset_cycles == 1
    old_pending = reset == "edge0"
    active_reset_done = False
    active_reset_cycles = 0
    boot_id = None
    booted = False
    live = reset == "none"
    replied = False
    coherent_reads = 0
    drain_fill_id = None
    drain_fill_returned = False
    label = f"{reset}_{reset_cycles}" if reset == "edge0" else reset

    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_clk)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        assert not int(soc.soc_axi_rst.value)

        if reset == "edge0" and cycle == 1:
            assert int(dut.i_rst.value) == int(reset_cycles >= 2)
            assert int(soc.rst_core.value) == 1 and int(dut.cpu_rst.value) == 1
            assert int(dut.axi_arvalid.value) == 1 and int(dut.axi_arready.value) == 1
            assert int(dut.axi_arid.value) == 32
            assert int(soc.bus_slave.local_fire.value) == 1
            assert not int(soc.local_state_q.value)
        elif reset == "edge0" and cycle == 2:
            assert int(dut.i_rst.value) == int(reset_cycles >= 3)
            assert int(soc.rst_core.value) == int(reset_cycles >= 2)
            assert int(dut.cpu_rst.value) == 1
            assert int(soc.local_state_q.value) == 4
            assert int(tier.alias_aborted_q.value) == 1
            assert int(tier.alias_start.value) == 1
            assert int(master.stale_q.value) == (1 << 32)

        if not old_pending:
            assert not int(master.stale_q.value)

        if int(dut.coherent_req_valid.value) and int(dut.coherent_req_ready.value):
            assert not int(dut.coherent_req_write.value)
            assert int(dut.coherent_req_addr.value) == TARGET
            coherent_reads += 1
            dut._log.info("%s C%d coherent read addr=%#x", label, cycle, TARGET)

        if int(dut.axi_arvalid.value) and int(dut.axi_arready.value):
            ident = int(dut.axi_arid.value)
            addr = int(dut.axi_araddr.value)
            if drain_old_alias and old_pending and cycle > 1:
                assert int(master.stale_q.value) == 1 << 32
                assert coherent_reads == 1 and drain_fill_id is None
                assert ident < 32 and addr == TARGET
                assert int(dut.axi_arsize.value) == 6 and not int(dut.axi_arlen.value)
                drain_fill_id = ident
                dut._log.info("%s C%d fill AR id=%d", label, cycle, ident)
            if ident in (34, 35) and addr == 0:
                assert not old_pending
                boot_id = ident
            if ident == 32 and cycle > 1:
                assert booted and not live and addr == ALIAS
                assert int(dut.axi_arsize.value) == 3 and int(dut.axi_arlen.value) == 0
                live = True

        if int(dut.axi_rvalid.value) and int(dut.axi_rready.value):
            ident = int(dut.axi_rid.value)
            assert int(dut.axi_rlast.value) and not int(dut.axi_rresp.value)
            if old_pending and ident == drain_fill_id:
                assert not drain_fill_returned and int(master.o_read_resp_capture.value)
                assert int(dut.axi_rdata.value) & ((1 << 64) - 1) == WORD64
                drain_fill_returned = True
                dut._log.info("%s C%d fill R id=%d", label, cycle, ident)
            if ident == boot_id:
                dut._log.info("%s C%d reboot fetch R id=%d", label, cycle, ident)
                boot_id = None
                booted = True
            if ident == 32:
                word = int(dut.axi_rdata.value) & ((1 << 64) - 1)
                dut._log.info(
                    "%s C%d R id=32 old=%d word=%#x", label, cycle, old_pending, word
                )
                expect_abort = old_pending and not drain_old_alias
                assert word == (0 if expect_abort else WORD64)
                if old_pending:
                    assert int(master.stale_q.value) & (1 << 32)
                    assert not int(master.o_read_resp_capture.value)
                    if drain_old_alias:
                        assert drain_fill_returned
                    old_pending = False
                else:
                    assert (
                        live and not replied and int(master.o_read_resp_capture.value)
                    )
                    replied = True

        if int(fabric.o_data_resp_valid.value):
            assert replied and not int(master.stale_q.value)
            assert int(fabric.o_data_resp_ok.value)
            assert int(fabric.o_data_resp_data.value) & ((1 << 64) - 1) == WORD64
            assert not ram.violations and not ram.writes
            if drain_old_alias:
                # The reboot repeats the page walk and hits the line filled
                # by the stale read.
                assert coherent_reads == 2
                assert [addr for _, addr, *_ in ram.reads] == [0x1000, 0, 0x1000]
            else:
                assert coherent_reads >= 1 and ram.reads[-1][1] == 0
            dut._log.info("%s C%d published word=%#x", label, cycle, WORD64)
            return

        if reset == "edge0" and (cycle in (1, 2) or cycle == reset_cycles - 1):
            await Timer(1, unit="ps")
            if cycle == 1:
                assert int(soc.rst_core.value) == int(reset_cycles >= 2)
                assert int(dut.cpu_rst.value) == 1
                assert int(master.stale_q.value) == (1 << 32)
                assert int(soc.local_state_q.value) == 4
                assert int(tier.alias_aborted_q.value) == 1
                dut._log.info(
                    "%s E1 post rst_core=%d cpu_rst=%d stale32=1 state=%d abort=%d",
                    label,
                    int(soc.rst_core.value),
                    int(dut.cpu_rst.value),
                    int(soc.local_state_q.value),
                    int(tier.alias_aborted_q.value),
                )
            elif cycle == 2:
                assert int(soc.rst_core.value) == int(reset_cycles >= 3)
                assert int(dut.cpu_rst.value) == int(reset_cycles >= 2)
                assert int(soc.local_state_q.value) == 6
                assert int(tier.alias_aborted_q.value) == int(reset_cycles >= 2)
                assert int(tier.alias_ar_q.value) == int(reset_cycles == 1)
                assert int(master.stale_q.value) == (1 << 32)
                dut._log.info(
                    "%s E2 post rst_core=%d cpu_rst=%d stale32=1 state=%d abort=%d alias_ar=%d",
                    label,
                    int(soc.rst_core.value),
                    int(dut.cpu_rst.value),
                    int(soc.local_state_q.value),
                    int(tier.alias_aborted_q.value),
                    int(tier.alias_ar_q.value),
                )
            if cycle == reset_cycles - 1:
                dut.i_rst.value = 0

        if reset == "active" and not active_reset_done and int(tier.alias_wait.value):
            await Timer(1, unit="ps")
            dut.i_rst.value = 1
            old_pending = True
            active_reset_cycles = 4
            active_reset_done = True
        elif active_reset_cycles:
            await Timer(1, unit="ps")
            active_reset_cycles -= 1
            if active_reset_cycles == 0:
                dut.i_rst.value = 0

    raise AssertionError(
        f"{label}: no live load completion after {LIMIT} cycles, "
        f"old_pending={old_pending}, stale={int(master.stale_q.value):#x}, "
        f"coherent_reads={coherent_reads}, fill_returned={drain_fill_returned}, "
        f"DDR reads={ram.reads}, violations={ram.violations}"
    )


@cocotb.test(timeout_time=200, timeout_unit="us")
async def no_reset(dut: Any) -> None:
    """Complete the cold size-3 alias read without interrupting it."""
    await _run_case(dut, "none")


@cocotb.test(timeout_time=200, timeout_unit="us")
async def reset_during_alias(dut: Any) -> None:
    """Abort an active state-6 read, drain it, and repeat it after reboot."""
    await _run_case(dut, "active")


@cocotb.test(timeout_time=200, timeout_unit="us")
async def memory_late_alias_core_reset(dut: Any) -> None:
    """Allow the read from the reset edge to fill and drain before reboot."""
    await _run_case(dut, "edge0", reset_cycles=1)


@cocotb.test(timeout_time=200, timeout_unit="us")
@cocotb.parametrize(reset_cycles=[2, 20])
async def multi_cycle_reset_at_acceptance(dut: Any, reset_cycles: int) -> None:
    """Two- and twenty-cycle resets keep rst_core high at state-6 entry so abort fires."""
    await _run_case(dut, "edge0", reset_cycles=reset_cycles)


@cocotb.test(timeout_time=400, timeout_unit="us")
@cocotb.parametrize(
    write=[False, True], reset_cycles=[1, 2, 20], reset_again=[False, True]
)
async def queued_alias_across_reset(
    dut: Any, write: bool, reset_cycles: int, reset_again: bool
) -> None:
    """Start an alias access after the CPU reset that it was queued across.

    The home was reset, so the access needs a line fill through the same bus
    master that still owes its answer. With reset_again a second reset meets
    that fill. The boot must follow in every case. An RVY build also clears
    the low RAM's tags before the boot: tags that the old epoch leaves there
    after the reset must be gone when the first new request may leave.
    """
    image = _store_program() if write else _alias_dword_program()
    ram = await _start_dma(dut, dut.i_clk, image=image, reset_ddr=True)
    ram.ready_bias = 1.0
    ram.max_latency = 1
    data = bytes((BYTE, NEIGHBOR)) if write else WORD64.to_bytes(8, "little")
    ram.mem.update(dict(enumerate(data)))
    map_alias(ram, TARGET)
    soc = dut.soc
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    tags = soc.gen_bram_window_tags.bram_tags if RVY else None

    async def pulse() -> None:
        dut.i_rst.value = 1
        for _ in range(reset_cycles):
            await RisingEdge(dut.i_clk)
        await Timer(1, unit="ps")
        dut.i_rst.value = 0
        for _ in range(8):
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ps")
            if not int(soc.rst_core.value) and not int(dut.cpu_rst.value):
                return
        raise AssertionError("The reset did not end")

    for _ in range(LIMIT):
        await FallingEdge(dut.i_clk)
        if (
            int(master.i_req_valid.value)
            and int(master.o_req_ready.value)
            and int(master.i_req_addr.value) == ALIAS
        ):
            break
    else:
        raise AssertionError("The alias access did not reach the bus master")
    assert int(master.i_req_id.value) == 32
    assert int(master.i_req_write.value) == write
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ps")
    # Keep the access queued in the SoC until the reset has ended.
    soc.bus_slave.local_busy_q.value = 1
    await pulse()
    assert int(master.stale_q.value) == 1 << 32
    if tags is not None:
        for _ in range(LIMIT):
            if not int(tags.o_sweeping.value):
                break
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ps")
        full = (1 << len(tags.tags[0])) - 1
        for row in range(1 << len(tags.sweep_q)):
            tags.tags[row].value = full
    if reset_again:
        ram.ready_bias = 0.0
    soc.bus_slave.local_busy_q.value = 0

    if reset_again:
        for _ in range(LIMIT):
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ps")
            if int(master.pending_q.value) & 0xFFFF_FFFF:
                break
        else:
            raise AssertionError("The drained access did not ask for its line")
        assert int(master.stale_q.value) == 1 << 32
        await pulse()
        stale = int(master.stale_q.value)
        assert stale & 0xFFFF_FFFF, f"the fill is not owed: {stale:#x}"
        ram.ready_bias = 1.0

    cleared = live = False
    for _ in range(4 * LIMIT):
        await FallingEdge(dut.i_clk)
        stale = int(master.stale_q.value)
        if tags is not None:
            if stale:
                assert not int(master.o_tag_clear_req.value)
            if not cleared and int(master.tags_cleared_q.value):
                cleared = True
                left = [
                    row
                    for row in range(1 << len(tags.sweep_q))
                    if int(tags.tags[row].value)
                ]
                assert not left, f"tags of the old epoch in rows {left[:8]}"
        if live and int(fabric.o_data_resp_valid.value):
            break
        if (
            not stale
            and int(dut.axi_arvalid.value)
            and int(dut.axi_arready.value)
            and int(dut.axi_araddr.value) == ALIAS
        ):
            live = True
    else:
        raise AssertionError(
            f"No live alias read after the reset: stale={stale:#x}, DDR reads={ram.reads}"
        )
    assert int(fabric.o_data_resp_ok.value) and not ram.violations
    value = int(fabric.o_data_resp_data.value)
    if write:
        # The second reset may cancel the store, but not half of it.
        stored = {STORED, BYTE} if reset_again else {STORED}
        assert value & 0xFFFF in {NEIGHBOR << 8 | byte for byte in stored}, hex(value)
    else:
        assert value & ((1 << 64) - 1) == WORD64
    assert cleared or tags is None
