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

"""Check cold Svpbmt accesses crossing to the SoC around CPU-only reset."""

from typing import Any, Literal

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from cocotb_tests.axi.axi_models import AxiSlaveMemory
from cocotb_tests.integration.test_ddr_dma_reset import _alias_program, _alias_setup
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from encoders.instruction_encode import enc_b, enc_i, enc_i_load, enc_j, enc_s


LIMIT = 4096
ALIAS = 0xC000_0000
TARGET = 0x8000_0000
BYTE = 0xA5
STORED = 0x39
NEIGHBOR = 0xD2
MARKER = 0x400
ResetPoint = Literal["none", "queued", "active"]


def _store_program() -> list[tuple[int, int]]:
    """Issue one byte store and read back both that byte and its neighbor."""
    va, value, mask, seen = 5, 6, 7, 8
    # BRAM survives CPU reset. Fence the marker before the translated
    # store so the second boot cannot hide a lost write by repeating it.
    words = [
        enc_i_load(MARKER, 0, 4, seen),
        enc_b(0, seen, 1, 16),
        enc_i(STORED, 0, 0, value),
        enc_s(value, 0, 0, MARKER),
        0x0FF0000F,  # fence iorw,iorw
        *_alias_setup(va, mask),
        enc_b(0, seen, 1, 12),
        enc_s(value, va, 0, 0),
        0x0FF0000F,
        enc_i_load(0, va, 5, value),  # lhu checks the untouched high byte too
        enc_j(0, 0),
    ]
    return [(4 * i, word) for i, word in enumerate(words)] + [(MARKER, 0)]


def _address(bus: Any, channel: str) -> tuple[int, int] | None:
    """Sample an AXI address transfer at either end of the crossing."""
    if int(getattr(bus, channel + "valid").value) and int(
        getattr(bus, channel + "ready").value
    ):
        ident = int(getattr(bus, channel + "id").value)
        return ident, int(getattr(bus, channel + "addr").value)
    return None


async def _crossing(dut: Any, reset: ResetPoint, *, write: bool = False) -> None:
    """Pulse only i_rst and follow the old request from the crossing to local state 6."""
    soc = dut.soc
    tier = soc.gen_cached_tier
    master = dut.cpu.cluster_memory.memory_fabric.master
    channel = "aw" if write else "ar"
    # The CPU has just pushed the request. Assert before the next SoC edge S1
    # and release just after S1. Two CPU edges fit between S1 and S2.
    await Timer(1, unit="ps")
    if reset == "queued":
        dut.i_rst.value = 1
    accepted = False
    data_accepted = False
    launched = False
    for edge in range(1, 17):
        await RisingEdge(dut.i_clk)
        assert not int(soc.soc_axi_rst.value)
        transfer = _address(soc, "mem_" + channel)
        stale = int(master.stale_q.value) >> 32 & 1
        dut._log.info(
            "%s S%d i_rst=%d rst_core=%d cpu_rst=%d stale32=%d %s=%d state=%d start=%d abort=%d",
            reset,
            edge,
            int(dut.i_rst.value),
            int(soc.rst_core.value),
            int(dut.cpu_rst.value),
            stale,
            channel.upper(),
            transfer is not None,
            int(soc.local_state_q.value),
            int(tier.alias_start.value),
            int(tier.alias_aborted_q.value),
        )
        if transfer is not None:
            assert not accepted and transfer == (32, ALIAS)
            assert not int(dut.cpu_rst.value) and not int(soc.rst_core.value)
            assert stale == (reset == "queued")
            accepted = True
        if write and int(soc.mem_wvalid.value) and int(soc.mem_wready.value):
            assert not data_accepted and not int(soc.rst_core.value)
            assert (
                int(soc.mem_wstrb.value) == 1
                and int(soc.mem_wdata.value) & 0xFF == STORED
            )
            data_accepted = True
        if int(tier.alias_start.value):
            assert data_accepted == write
            assert accepted and not launched and not int(soc.rst_core.value)
            assert (
                int(soc.local_addr.value) == ALIAS
                and int(soc.local_write.value) == write
            )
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


async def _push_alias(
    dut: Any, reset: ResetPoint, *, write: bool = False
) -> AxiSlaveMemory:
    """Boot through the page walk and stop on the first alias handshake."""
    ram = await _start_dma(
        dut,
        dut.i_cpu_clk,
        clock=Clock(dut.i_clk, 3000, unit="ps"),
        image=_store_program() if write else _alias_program(),
        reset_ddr=True,
    )
    ram.ready_bias = 1.0
    ram.max_latency = 1
    ram.mem[0] = BYTE
    if write:
        ram.mem[1] = NEIGHBOR
    # Sv39 root entry 1 maps VA 0x4000_0000 to TARGET with PBMT=NC.
    leaf = (1 << 61) | ((TARGET >> 12) << 10) | 0xC7
    ram.mem.update({0x1008 + n: b for n, b in enumerate(leaf.to_bytes(8, "little"))})
    master = dut.cpu.cluster_memory.memory_fabric.master
    cdc = dut.soc.gen_memory_cdc.memory_cdc
    fifos = (cdc.aw_fifo, cdc.w_fifo) if write else (cdc.ar_fifo,)
    channel = "aw" if write else "ar"
    for _ in range(LIMIT):
        await RisingEdge(dut.i_cpu_clk)
        transfer = _address(dut, "axi_" + channel)
        if transfer is None or transfer[0] != 32:
            continue
        if write and transfer[1] == MARKER:
            continue
        assert transfer[1] == ALIAS
        assert int(getattr(dut, f"axi_{channel}size").value) == 0
        assert int(getattr(dut, f"axi_{channel}len").value) == 0
        assert int(master.pending_q.value) & (1 << 32)
        if write:
            assert int(dut.axi_wvalid.value) and int(dut.axi_wready.value)
            assert int(dut.axi_wlast.value) and int(dut.axi_wstrb.value) == 1
            assert int(dut.axi_wdata.value) & 0xFF == STORED
        for fifo in fifos:
            assert int(fifo.wptr_bin_q.value) == int(fifo.rptr_bin_q.value)
            assert not int(fifo.rd_issued_q.value) and not int(fifo.skid_valid_q.value)
        assert not int(dut.soc.local_state_q.value)
        assert [addr for _, addr, *_ in ram.reads] == [0x1000]
        dut._log.info(
            "%s C0 push %s id=32 addr=%#x DDR=%s",
            reset,
            "AW/W" if write else "AR",
            ALIAS,
            ram.reads,
        )
        return ram
    raise AssertionError(f"Missing CPU {channel.upper()} for the alias")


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
    drain_fill_id = None
    drain_fill_returned = False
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
            if ready:
                dut._log.info("%s C%d home fill addr=%#x", reset, cycle, TARGET)
        if int(dut.axi_arvalid.value) and int(dut.axi_arready.value):
            ident = int(dut.axi_arid.value)
            addr = int(dut.axi_araddr.value)
            if reset == "queued" and old_pending:
                assert int(master.stale_q.value) == 1 << 32
                assert coherent_reads == 1 and drain_fill_id is None
                assert ident < 32 and addr == TARGET and int(dut.axi_arsize.value) == 6
                drain_fill_id = ident
                dut._log.info("queued C%d fill AR id=%d", cycle, ident)
            if ident in (34, 35) and addr == 0:
                assert not old_pending
                boot_id = ident
            if ident == 32:
                assert booted and not live and addr == ALIAS
                live = True
        if int(dut.axi_rvalid.value) and int(dut.axi_rready.value):
            ident = int(dut.axi_rid.value)
            assert int(dut.axi_rlast.value) and not int(dut.axi_rresp.value)
            if old_pending and ident == drain_fill_id:
                assert not drain_fill_returned and int(master.o_read_resp_capture.value)
                assert int(dut.axi_rdata.value) & 0xFF == BYTE
                drain_fill_returned = True
                dut._log.info("queued C%d fill R id=%d", cycle, ident)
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
                    if reset == "queued":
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
            assert int(fabric.o_data_resp_data.value) & 0xFF == BYTE
            assert not ram.violations and not ram.writes
            if reset == "queued":
                # The old read filled the line after reset. The rebooted
                # hart repeats its page walk, then hits that line in L2.
                assert coherent_reads == 2
                assert [addr for _, addr, *_ in ram.reads] == [0x1000, 0, 0x1000]
            else:
                assert coherent_reads >= 1 and ram.reads[-1][1] == 0
            dut._log.info(
                "%s C%d published byte=%#x DDR=%s", reset, cycle, BYTE, ram.reads
            )
            await crossing
            return

    await crossing
    raise AssertionError(
        f"No live load completion after {LIMIT} CPU cycles, "
        f"old_pending={old_pending}, stale={int(master.stale_q.value):#x}, "
        f"coherent_reads={coherent_reads}, fill_returned={drain_fill_returned}"
    )


@cocotb.test(timeout_time=20, timeout_unit="us")
async def no_reset(dut: Any) -> None:
    """Complete the cold alias read without interrupting it."""
    await _read(dut, "none")


@cocotb.test(timeout_time=20, timeout_unit="us")
async def reset_during_alias(dut: Any) -> None:
    """Abort an active state-6 read, drain it and repeat it after reboot."""
    await _read(dut, "active")


@cocotb.test(timeout_time=20, timeout_unit="us")
async def memory_cdc_late_alias_core_reset(dut: Any) -> None:
    """Drain the read still queued at release and repeat it after reboot."""
    await _read(dut, "queued")


@cocotb.test(timeout_time=20, timeout_unit="us")
@cocotb.parametrize(reset=["none", "active", "queued"])
async def alias_store(dut: Any, reset: ResetPoint) -> None:
    """Check a cold byte store and a live readback with no second store."""
    ram = await _push_alias(dut, reset, write=True)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    crossing = cocotb.start_soon(_crossing(dut, reset, write=True))
    expected = (NEIGHBOR << 8) | (BYTE if reset == "active" else STORED)
    coherent: list[str] = []
    b_seen = False
    boot_id = None
    booted = reset == "none"
    fill_id = None
    fill_returned = False
    read_addr = None
    publish = None
    marker_seen = False
    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_cpu_clk)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        # Both AW and W left the CPU on C0. No later instruction writes.
        assert not int(dut.axi_awvalid.value) and not int(dut.axi_wvalid.value)
        if b_seen:
            assert not int(master.stale_q.value)
        if int(dut.coherent_req_valid.value) and int(dut.coherent_req_ready.value):
            assert int(dut.coherent_req_addr.value) == TARGET
            write = int(dut.coherent_req_write.value)
            if write:
                assert not coherent and not b_seen
                assert int(dut.coherent_req_wstrb.value) == 1
                assert int(dut.coherent_req_wdata.value) & 0xFF == STORED
            coherent.append("write" if write else "read")
            dut._log.info("%s C%d coherent %s", reset, cycle, coherent[-1])
        if int(dut.axi_arvalid.value) and int(dut.axi_arready.value):
            ident = int(dut.axi_arid.value)
            addr = int(dut.axi_araddr.value)
            if reset == "queued" and not b_seen:
                assert int(master.stale_q.value) == 1 << 32
                assert coherent == ["write"] and fill_id is None
                assert ident < 32 and addr == TARGET and int(dut.axi_arsize.value) == 6
                fill_id = ident
                dut._log.info("queued C%d fill AR id=%d", cycle, ident)
            if ident in (34, 35) and addr == 0:
                assert b_seen
                boot_id = ident
            if ident == 32:
                assert booted and b_seen and read_addr is None
                if addr == MARKER:
                    assert reset != "none" and not marker_seen
                else:
                    assert addr == ALIAS and int(dut.axi_arsize.value) == 1
                    assert marker_seen == (reset != "none")
                read_addr = addr
        if int(dut.axi_bvalid.value) and int(dut.axi_bready.value):
            assert not b_seen and int(dut.axi_bid.value) == 32
            assert not int(dut.axi_bresp.value)
            if reset == "queued":
                assert fill_returned
            if reset == "none":
                assert int(master.b_known.value)
                publish = "store"
            else:
                assert int(master.stale_q.value) & (1 << 32)
                assert not int(master.b_known.value)
            b_seen = True
            dut._log.info("%s C%d B id=32 stale=%d", reset, cycle, reset != "none")
        if int(dut.axi_rvalid.value) and int(dut.axi_rready.value):
            ident = int(dut.axi_rid.value)
            assert int(dut.axi_rlast.value) and not int(dut.axi_rresp.value)
            if not b_seen and ident == fill_id:
                assert not fill_returned and int(master.o_read_resp_capture.value)
                assert int(dut.axi_rdata.value) & 0xFF == BYTE
                fill_returned = True
                dut._log.info("queued C%d fill R id=%d", cycle, ident)
            if ident == boot_id:
                booted = True
                boot_id = None
                dut._log.info("%s C%d reboot fetch R id=%d", reset, cycle, ident)
            if ident == 32:
                assert read_addr is not None and int(master.o_read_resp_capture.value)
                assert publish is None
                publish = "load" if read_addr == ALIAS else "marker"
                read_addr = None
        if int(fabric.o_data_resp_valid.value):
            assert publish is not None and int(fabric.o_data_resp_ok.value)
            data = int(fabric.o_data_resp_data.value) & 0xFFFF
            dut._log.info("%s C%d published %s data=%#x", reset, cycle, publish, data)
            if publish == "marker":
                assert data & 0xFF == STORED
                marker_seen = True
            if publish == "load":
                assert data == expected
                assert coherent == (
                    ["read"] if reset == "active" else ["write", "read"]
                )
                assert not ram.violations and not ram.writes
                assert [addr for _, addr, *_ in ram.reads] == {
                    "none": [0x1000, 0],
                    "active": [0x1000, 0x1000, 0],
                    "queued": [0x1000, 0, 0x1000],
                }[reset]
                await crossing
                return
            publish = None

    await crossing
    raise AssertionError(
        f"No readback after {LIMIT} CPU cycles, {coherent=}, {b_seen=}, "
        f"stale={int(master.stale_q.value):#x}, {fill_returned=}, "
        f"local_state={int(dut.soc.local_state_q.value)}, "
        f"queued_id={int(fabric.queued_id.value)}, home_valid={int(fabric.i_cache_valid.value)}, "
        f"home_ready={int(fabric.o_cache_ready.value)}"
    )
