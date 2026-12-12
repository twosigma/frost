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

"""Check a cold Svpbmt load crossing to the SoC around CPU-only reset."""

from typing import Any, Literal

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from cocotb_tests.axi.axi_models import AxiSlaveMemory
from cocotb_tests.integration.test_ddr_dma_reset import _alias_program
from cocotb_tests.integration.test_platform_dma_reset import _start_dma


LIMIT = 4096
ALIAS = 0xC000_0000
TARGET = 0x8000_0000
BYTE = 0xA5
ResetPoint = Literal["none", "queued", "active"]


class LateAliasStallError(RuntimeError):
    """The stale ID blocks the cold fill needed to return that very ID."""


async def _crossing(dut: Any, reset: ResetPoint) -> None:
    """Pulse only i_rst and follow the old AR from the FIFO to local state 6."""
    soc = dut.soc
    tier = soc.gen_cached_tier
    master = dut.cpu.cluster_memory.memory_fabric.master
    # The CPU has just pushed the AR. Assert before the next SoC edge S1
    # and release just after S1. Two CPU edges fit between S1 and S2.
    await Timer(1, unit="ps")
    if reset == "queued":
        dut.i_rst.value = 1
    accepted = False
    launched = False
    for edge in range(1, 17):
        await RisingEdge(dut.i_clk)
        assert not int(soc.soc_axi_rst.value)
        fire = int(soc.mem_arvalid.value) and int(soc.mem_arready.value)
        stale = int(master.stale_q.value) >> 32 & 1
        dut._log.info(
            "%s S%d i_rst=%d rst_core=%d cpu_rst=%d stale32=%d AR=%d state=%d start=%d abort=%d",
            reset,
            edge,
            int(dut.i_rst.value),
            int(soc.rst_core.value),
            int(dut.cpu_rst.value),
            stale,
            fire,
            int(soc.local_state_q.value),
            int(tier.alias_start.value),
            int(tier.alias_aborted_q.value),
        )
        if fire:
            assert not accepted and int(soc.mem_arid.value) == 32
            assert int(soc.mem_araddr.value) == ALIAS
            assert not int(dut.cpu_rst.value) and not int(soc.rst_core.value)
            assert stale == (reset == "queued")
            accepted = True
        if int(tier.alias_start.value):
            assert accepted and not launched and not int(soc.rst_core.value)
            assert int(soc.local_addr.value) == ALIAS and not int(soc.local_write.value)
            assert stale == (reset == "queued")
            launched = True
        if int(tier.alias_wait.value):
            assert launched and not int(tier.alias_aborted_q.value)
            assert stale == (reset == "queued")
            if reset == "active":
                await Timer(1, unit="ps")
                dut.i_rst.value = 1
                await RisingEdge(dut.i_clk)
                await Timer(1, unit="ps")
                dut.i_rst.value = 0
                for _ in range(8):
                    await RisingEdge(dut.i_clk)
                    if int(soc.alias_done.value):
                        assert int(tier.alias_aborted_q.value)
                        dut._log.info("active state=6 abort=1 done=1")
                        return
                raise AssertionError("Reset did not abort the active alias")
            return
        if edge == 1 and reset == "queued":
            await Timer(1, unit="ps")
            assert int(soc.rst_core.value) and int(dut.cpu_rst.value)
            dut.i_rst.value = 0
    raise AssertionError("Old alias did not reach state 6")


async def _push_alias(dut: Any, reset: ResetPoint) -> AxiSlaveMemory:
    """Boot through the page walk and stop on the first uncached AR handshake."""
    ram = await _start_dma(
        dut,
        dut.i_cpu_clk,
        clock=Clock(dut.i_clk, 3000, unit="ps"),
        image=_alias_program(),
        reset_ddr=True,
    )
    ram.ready_bias = 1.0
    ram.max_latency = 1
    ram.mem[0] = BYTE
    # Sv39 root entry 1 maps VA 0x4000_0000 to TARGET with PBMT=NC.
    leaf = (1 << 61) | ((TARGET >> 12) << 10) | 0xC7
    ram.mem.update({0x1008 + n: b for n, b in enumerate(leaf.to_bytes(8, "little"))})
    master = dut.cpu.cluster_memory.memory_fabric.master
    fifo = dut.soc.gen_memory_cdc.memory_cdc.ar_fifo
    for _ in range(LIMIT):
        await RisingEdge(dut.i_cpu_clk)
        if (
            int(dut.axi_arvalid.value)
            and int(dut.axi_arready.value)
            and int(dut.axi_arid.value) == 32
        ):
            assert int(dut.axi_araddr.value) == ALIAS
            assert int(dut.axi_arsize.value) == 0 and int(dut.axi_arlen.value) == 0
            assert int(master.pending_q.value) & (1 << 32)
            assert int(fifo.wptr_bin_q.value) == int(fifo.rptr_bin_q.value)
            assert not int(fifo.rd_issued_q.value) and not int(fifo.skid_valid_q.value)
            assert not int(dut.soc.local_state_q.value)
            assert [addr for _, addr, *_ in ram.reads] == [0x1000]
            dut._log.info(
                "%s C0 push AR id=32 addr=%#x DDR=%s", reset, ALIAS, ram.reads
            )
            return ram
    raise AssertionError("Missing CPU AR for the translated load")


async def _read(dut: Any, reset: ResetPoint) -> None:
    """Require one reply per load and publish only the live hart's byte."""
    ram = await _push_alias(dut, reset)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master

    crossing = cocotb.start_soon(_crossing(dut, reset))
    old_pending = reset != "none"
    boot_id = None
    booted = False
    live = not old_pending
    replied = False
    coherent_reads = 0
    blocked_cycles = 0
    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_cpu_clk)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        if not old_pending:
            assert not int(master.stale_q.value)
        if int(dut.coherent_req_valid.value) and int(dut.coherent_req_ready.value):
            assert not int(dut.coherent_req_write.value)
            assert int(dut.coherent_req_addr.value) == TARGET
            coherent_reads += 1
            dut._log.info("%s C%d coherent read addr=%#x", reset, cycle, TARGET)
        if int(fabric.i_cache_valid.value) and int(fabric.i_cache_addr.value) == TARGET:
            assert not int(fabric.i_cache_write.value)
            ready = int(fabric.o_cache_ready.value)
            if not blocked_cycles:
                dut._log.info(
                    "%s C%d fill addr=%#x ready=%d", reset, cycle, TARGET, ready
                )
            blocked_cycles = 0 if ready else blocked_cycles + 1
        else:
            blocked_cycles = 0
        if int(dut.axi_arvalid.value) and int(dut.axi_arready.value):
            ident = int(dut.axi_arid.value)
            addr = int(dut.axi_araddr.value)
            if ident in (34, 35) and addr == 0:
                assert not old_pending
                boot_id = ident
            if ident == 32:
                assert booted and not live and addr == ALIAS
                live = True
        if int(dut.axi_rvalid.value) and int(dut.axi_rready.value):
            ident = int(dut.axi_rid.value)
            assert int(dut.axi_rlast.value) and not int(dut.axi_rresp.value)
            if ident == boot_id:
                dut._log.info("%s C%d reboot fetch R id=%d", reset, cycle, ident)
                boot_id = None
                booted = True
            if ident == 32:
                byte = int(dut.axi_rdata.value) & 0xFF
                dut._log.info(
                    "%s C%d R id=32 old=%d byte=%#x", reset, cycle, old_pending, byte
                )
                assert byte == (0 if old_pending and reset == "active" else BYTE)
                if old_pending:
                    assert int(master.stale_q.value) & (1 << 32)
                    assert not int(master.o_read_resp_capture.value)
                    old_pending = False
                else:
                    assert (
                        live and not replied and int(master.o_read_resp_capture.value)
                    )
                    replied = True
        if int(fabric.o_data_resp_valid.value):
            assert replied and not int(master.stale_q.value)
            assert int(fabric.o_data_resp_ok.value)
            assert int(fabric.o_data_resp_data.value) & 0xFF == BYTE
            assert not ram.violations and not ram.writes
            assert coherent_reads >= 1 and ram.reads[-1][1] == 0
            dut._log.info("%s C%d published byte=%#x", reset, cycle, BYTE)
            await crossing
            return

    await crossing
    if reset != "queued" or not old_pending:
        raise AssertionError(f"No live load completion after {LIMIT} CPU cycles")
    _check_stall(dut, ram, coherent_reads, blocked_cycles)
    raise LateAliasStallError(f"No ID 32 reply after {LIMIT} CPU cycles")


def _check_stall(
    dut: Any, ram: AxiSlaveMemory, coherent_reads: int, blocked_cycles: int
) -> None:
    # Only the observed cycle of dependencies is an expected failure. Missing
    # stimulus, different timeouts, protocol errors and bad data fail normally.
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    tier = dut.soc.gen_cached_tier
    dut._log.info(
        "queued C%d state=%d abort=%d stale=%#x stale_any=%d master_ready=%d "
        "pending=%d queued_id=%d queued_addr=%#x cache_valid=%d cache_ready=%d "
        "cache_addr=%#x blocked_cycles=%d DDR_ready=%d DDR_reads=%s violations=%s",
        LIMIT,
        int(dut.soc.local_state_q.value),
        int(tier.alias_aborted_q.value),
        int(master.stale_q.value),
        int(master.stale_any_q.value),
        int(fabric.master_ready.value),
        int(fabric.pending_q.value),
        int(fabric.queued_id.value),
        int(fabric.queued_addr.value),
        int(fabric.i_cache_valid.value),
        int(fabric.o_cache_ready.value),
        int(fabric.i_cache_addr.value),
        blocked_cycles,
        int(dut.i_ddr_axi_arready.value),
        ram.reads,
        ram.violations,
    )
    assert not int(dut.cpu_rst.value) and not int(dut.soc.rst_core.value)
    assert int(tier.alias_wait.value) and not int(tier.alias_aborted_q.value)
    assert not int(dut.soc.alias_done.value) and not int(dut.axi_rvalid.value)
    assert int(master.stale_q.value) == 1 << 32 and int(master.stale_any_q.value)
    assert not int(fabric.master_ready.value) and int(fabric.pending_q.value)
    assert int(fabric.queued_id.value) in (34, 35) and not int(fabric.queued_addr.value)
    assert coherent_reads == 1 and blocked_cycles > LIMIT // 2
    assert int(dut.i_ddr_axi_arready.value) and not int(dut.o_ddr_axi_arvalid.value)
    assert [addr for _, addr, *_ in ram.reads] == [0x1000]
    assert not ram.writes and not ram.violations


@cocotb.test(timeout_time=20, timeout_unit="us")
async def no_reset(dut: Any) -> None:
    """Complete the cold alias read without interrupting it."""
    await _read(dut, "none")


@cocotb.test(timeout_time=20, timeout_unit="us")
async def reset_during_alias(dut: Any) -> None:
    """Abort an active state-6 read, drain it and repeat it after reboot."""
    await _read(dut, "active")


@cocotb.test(timeout_time=20, timeout_unit="us", expect_error=LateAliasStallError)
async def memory_cdc_late_alias_core_reset(dut: Any) -> None:
    """Drain the read still queued at release and repeat it after reboot."""
    await _read(dut, "queued")
