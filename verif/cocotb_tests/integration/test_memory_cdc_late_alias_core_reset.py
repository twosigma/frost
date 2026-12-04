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
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.axi.axi_models import AxiSlaveMemory
from cocotb_tests.integration.test_ddr_dma_reset import (
    _alias_program,
    _alias_setup,
    map_alias,
)
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from cocotb_tests.rvy_pointers import rvy_pointer_instructions
from config import RVY
from encoders.instruction_encode import (
    enc_b,
    enc_csr,
    enc_i,
    enc_i_load,
    enc_j,
    enc_r,
    enc_s,
)


LIMIT = 4096
ALIAS = 0xC000_0000
TARGET = 0x8000_0000
COLD_DDR_LINE = 0x8000_0200
BYTE = 0xA5
STORED = 0x39
NEIGHBOR = 0xD2
MARKER = 0x400
ResetPoint = Literal["none", "queued", "active"]


def _store_program() -> list[tuple[int, int]]:
    """Issue one byte store and read back both that byte and its neighbor."""
    va, value, mask, seen = 5, 6, 7, 8
    # The marker's base: x0, or with RVY a pointer to address 0.
    low = 0
    setup = []
    if RVY:
        low = 9
        setup = [enc_i(0, 0, 0, low), *rvy_pointer_instructions(10, (low,))]
    # BRAM survives CPU reset. Fence the marker before the translated
    # store so the second boot cannot hide a lost write by repeating it.
    words = [
        *setup,
        enc_i_load(MARKER, low, 4, seen),
        enc_b(0, seen, 1, 16),
        enc_i(STORED, 0, 0, value),
        enc_s(value, low, 0, MARKER),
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


async def _crossing(
    dut: Any, reset: ResetPoint, soc_clock: Clock, *, write: bool = False
) -> None:
    """Pulse only i_rst and follow the old request from the crossing to local state 6."""
    soc = dut.soc
    tier = soc.gen_cached_tier
    master = dut.cpu.cluster_memory.memory_fabric.master
    channel = "aw" if write else "ar"
    # Let the CPU push settle before pulsing reset while the request is queued.
    await Timer(1, unit="ps")
    if reset == "queued":
        # Let the CPU's local release chain advance before the SoC clock
        # carries the request across. The paired reset still holds the CPU
        # until the SoC runs again. The request reaches the slave before the
        # core resets release, so hold the slave's local port busy until they
        # do: the request is still queued at release.
        soc_clock.stop()
        soc.bus_slave.local_busy_q.value = 1
        dut.i_rst.value = 1
        # The CPU reset is registered behind two synchronizer stages: it rises
        # on the third CPU edge and the AXI master samples it on the fourth.
        for edge in range(1, 5):
            await RisingEdge(dut.i_cpu_clk)
            await Timer(1, unit="ps")
            dut.i_rst.value = 0
            assert int(dut.cpu_rst.value) == (edge >= 3), edge
        assert not int(soc.soc_axi_rst.value)
        assert int(master.stale_q.value) == 1 << 32
        assert int(dut.cpu_rst.value) and not int(soc.rst_core.value)
        assert not int(getattr(soc, f"mem_{channel}valid").value)
        soc_clock.start(start_high=False)
    accepted = False
    data_accepted = False
    launched = False
    held = reset == "queued"
    edge = left = 0
    while left < 32:
        await RisingEdge(dut.i_clk)
        edge += 1
        # RVY: the slave takes no request during the low RAM's tag sweep.
        left += not int(soc.bram_tags_sweeping.value)
        assert not int(soc.soc_axi_rst.value)
        core_resets = int(soc.rst_core.value), int(dut.cpu_rst.value)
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
            # A queued request crosses into the slave with both resets held.
            assert core_resets == ((1, 1) if reset == "queued" else (0, 0))
            assert stale == (reset == "queued")
            accepted = True
        if write and int(soc.mem_wvalid.value) and int(soc.mem_wready.value):
            assert not data_accepted and core_resets[0] == (reset == "queued")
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
        if held and core_resets == (0, 0):
            assert accepted and not launched
            soc.bus_slave.local_busy_q.value = 0
            held = False
        if reset == "queued" and edge <= 3:
            await Timer(1, unit="ps")
            # The SoC reset rises on the third SoC edge after the restart.
            assert int(soc.rst_core.value) == (edge == 3), edge
            assert int(dut.cpu_rst.value)
    raise AssertionError("Old alias did not reach state 6")


async def _push_alias(
    dut: Any, reset: ResetPoint, *, write: bool = False
) -> tuple[AxiSlaveMemory, Clock]:
    """Boot through the page walk and stop on the first alias handshake."""
    soc_clock = Clock(dut.i_clk, 3000, unit="ps")
    ram = await _start_dma(
        dut,
        dut.i_cpu_clk,
        clock=soc_clock,
        image=_store_program() if write else _alias_program(),
        reset_ddr=True,
    )
    ram.ready_bias = 1.0
    ram.max_latency = 1
    ram.mem[0] = BYTE
    if write:
        ram.mem[1] = NEIGHBOR
    # Sv39 root entry 1 maps VA 0x4000_0000 to TARGET with PBMT=NC.
    map_alias(ram, TARGET)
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
        return ram, soc_clock
    raise AssertionError(f"Missing CPU {channel.upper()} for the alias")


async def _read(dut: Any, reset: ResetPoint) -> None:
    """Require one reply per load and publish only the live hart's byte."""
    ram, soc_clock = await _push_alias(dut, reset)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master

    crossing = cocotb.start_soon(_crossing(dut, reset, soc_clock))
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
    ram, soc_clock = await _push_alias(dut, reset, write=True)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    crossing = cocotb.start_soon(_crossing(dut, reset, soc_clock, write=True))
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


def _stalled_ddr_ar_program() -> list[tuple[int, int]]:
    """Train a branch not-taken, then mispredict into a cold DDR read before the alias."""
    va, value, mask, tmp = 5, 6, 7, 28
    cached_va, cond, divres, three, cnt = 27, 29, 30, 31, 26
    # ADD, or with RVY the YADD that keeps the base a pointer.
    base_plus = enc_r(0, tmp, cached_va, 0, tmp)
    if RVY:
        base_plus = enc_r(3, tmp, cached_va, 0, tmp) & ~0x7F | 0x7B
    words = [
        *_alias_setup(va, mask),
        enc_i(1, 0, 0, cached_va),
        enc_i(31, cached_va, 1, cached_va),  # 0x8000_0000
        *rvy_pointer_instructions(tmp, (cached_va,)),
        enc_i(3, 0, 0, three),
        enc_i_load(0x100, cached_va, 3, cond),  # warm PT line 0x1000 and read 1
        enc_i(3, cond, 0, cnt),  # cnt = 4 (depends on warm load)
        # loop:
        enc_i(1, cnt, 3, cond),  # cond = (cnt == 0)
        enc_i(62, cond, 1, divres),  # (1 << 62) if cnt == 0 else 0
        enc_r(1, three, divres, 5, divres),  # divu
        enc_r(1, three, divres, 5, divres),  # divu
        enc_b(0, divres, 1, 24),  # bne divres, x0, skip (trained not-taken 4x)
        enc_i(8, cond, 1, tmp),  # 0x100 if cnt == 0 else 0
        base_plus,  # Base plus 0x100 on the last iteration
        enc_i_load(0x100, tmp, 3, tmp),  # Warm hit or speculative cold read
        enc_i(-1, cnt, 0, cnt),  # cnt -= 1
        enc_j(0, -36),  # j loop
        # skip:
        enc_i_load(0, va, 4, value),  # NC alias load 0xC000_0000
        enc_s(value, va, 0, 64),
        0x0FF0000F,
        enc_i_load(64, va, 4, value),
        enc_csr(0x300, mask, 3, 0),
        enc_s(value, va, 0, 0),
        enc_j(0, 0),
    ]
    return [(4 * i, word) for i, word in enumerate(words)]


async def _run_stalled_ddr_ar_case(dut: Any, *, apply_reset: bool) -> None:
    """Hold the older DDR AR through 24 SoC clocks with optional CPU reset."""
    ram = await _start_dma(
        dut,
        dut.i_cpu_clk,
        clock=Clock(dut.i_clk, 3000, unit="ps"),
        image=_stalled_ddr_ar_program(),
        reset_ddr=True,
    )
    ram.ready_bias = 1.0
    ram.max_latency = 1
    ram.mem[0] = BYTE
    ram.mem.update({0x100 + n: b for n, b in enumerate((1).to_bytes(8, "little"))})
    # Sv39 root entry 1: VA 0x4000_0000 -> PA 0x8000_0000 (PBMT=NC -> alias 0xC000_0000)
    # Sv39 root entry 2: VA 0x8000_0000 -> PA 0x8000_0000 (PBMT=PMA -> cached)
    cached_leaf = ((TARGET >> 12) << 10) | 0xC7
    map_alias(ram, TARGET)
    ram.mem.update(
        {0x1010 + n: b for n, b in enumerate(cached_leaf.to_bytes(8, "little"))}
    )

    soc = dut.soc
    tier = soc.gen_cached_tier
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master

    # Wait for the DDR model to return the warm-up reads, then stall ARREADY
    # before the speculative cold read reaches the SoC.
    ddr_r_count = 0
    for _ in range(LIMIT):
        await RisingEdge(dut.i_clk)
        if int(dut.i_ddr_axi_rvalid.value) and int(dut.o_ddr_axi_rready.value):
            ddr_r_count += 1
        if len(ram.reads) >= 2 and ddr_r_count >= 2:
            assert [addr for _, addr, *_ in ram.reads] == [0x1000, 0x100]
            ram.ready_bias = 0.0
            await FallingEdge(dut.i_clk)
            await Timer(1, unit="ps")
            break
    else:
        raise AssertionError(
            f"Warm-up DDR reads did not finish: reads={ram.reads} ddr_r_count={ddr_r_count}"
        )

    # The SoC takes the speculative read into its AR skid. That read must
    # still hold the DDR port when the CPU pushes the alias into the crossing.
    for _ in range(LIMIT):
        await RisingEdge(dut.i_cpu_clk)
        assert not int(dut.i_ddr_axi_arready.value)
        transfer = _address(dut, "axi_ar")
        if transfer is not None and transfer[0] == 32:
            assert transfer == (32, ALIAS)
            assert int(dut.axi_arsize.value) == 0 and int(dut.axi_arlen.value) == 0
            stalled_ddr_id = int(dut.o_ddr_axi_arid.value)
            assert stalled_ddr_id < 32
            assert [addr for _, addr, *_ in ram.reads] == [0x1000, 0x100]
            dut._log.info(
                "stalled_ddr(reset=%s) CPU pushed AR id=32 behind DDR AR id=%d addr=%#x",
                apply_reset,
                stalled_ddr_id,
                COLD_DDR_LINE,
            )
            break
    else:
        raise AssertionError(
            "Alias AR was not pushed behind stalled DDR AR, "
            f"mem_arvalid={int(soc.mem_arvalid.value)}, "
            f"mem_araddr={int(soc.mem_araddr.value):#x}, DDR reads={ram.reads}"
        )
    expected_stale = (1 << 32) | (1 << stalled_ddr_id)
    ddr_offset = COLD_DDR_LINE - TARGET

    def check_ddr_stalled() -> None:
        assert not int(soc.soc_axi_rst.value)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        assert int(soc.bus_slave.ar_skid.full_q.value)
        assert not int(soc.mem_arready.value) and not int(soc.local_state_q.value)
        assert int(dut.o_ddr_axi_arvalid.value) and not int(dut.i_ddr_axi_arready.value)
        assert int(dut.o_ddr_axi_arid.value) == stalled_ddr_id
        assert int(dut.o_ddr_axi_araddr.value) == ddr_offset
        assert int(dut.o_ddr_axi_arsize.value) == 6 and not int(
            dut.o_ddr_axi_arlen.value
        )

    check_ddr_stalled()

    # Allow the alias AR pointer to advance into the AR FIFO before reset rises.
    for _ in range(4):
        await RisingEdge(dut.i_clk)
        check_ddr_stalled()

    if apply_reset:
        await Timer(1, unit="ps")
        dut.i_rst.value = 1
        for _ in range(24):
            await RisingEdge(dut.i_clk)
            check_ddr_stalled()
        await Timer(1, unit="ps")
        assert int(soc.rst_core.value) == 1 and int(dut.cpu_rst.value) == 1
        dut.i_rst.value = 0
        for _ in range(16):
            await RisingEdge(dut.i_clk)
            check_ddr_stalled()
            if not int(soc.rst_core.value) and not int(dut.cpu_rst.value):
                break
        else:
            raise AssertionError("CPU and SoC did not exit 24-cycle reset")
        assert int(master.stale_q.value) == expected_stale
    else:
        for _ in range(24):
            await RisingEdge(dut.i_clk)
            check_ddr_stalled()

    # Release DDR ARREADY only after the reset has completely ended.
    assert int(soc.mem_arvalid.value) and int(soc.mem_arid.value) == 32
    assert int(soc.mem_araddr.value) == ALIAS and not int(soc.mem_arready.value)
    ram.ready_bias = 1.0

    async def watch_soc() -> None:
        saw_ddr = False
        saw_alias = False
        launched = False
        edge = left = 0
        while left < 39:
            await RisingEdge(dut.i_clk)
            edge += 1
            # RVY: the slave takes no request during the low RAM's tag sweep.
            left += not int(soc.bram_tags_sweeping.value)
            assert not int(soc.soc_axi_rst.value)
            if int(dut.o_ddr_axi_arvalid.value) and int(dut.i_ddr_axi_arready.value):
                assert not saw_ddr
                assert int(dut.o_ddr_axi_arid.value) == stalled_ddr_id
                assert int(dut.o_ddr_axi_araddr.value) == ddr_offset
                assert not int(soc.rst_core.value) and not int(dut.cpu_rst.value)
                saw_ddr = True
            transfer = _address(soc, "mem_ar")
            if transfer is not None:
                assert saw_ddr and not saw_alias and transfer == (32, ALIAS)
                assert not int(soc.rst_core.value) and not int(dut.cpu_rst.value)
                assert ((int(master.stale_q.value) >> 32) & 1) == int(apply_reset)
                saw_alias = True
            if int(tier.alias_start.value):
                assert saw_ddr and saw_alias and not launched
                assert not int(soc.rst_core.value)
                assert int(soc.local_addr.value) == ALIAS and not int(
                    soc.local_write.value
                )
                launched = True
            if int(tier.alias_wait.value):
                assert launched and not int(tier.alias_aborted_q.value)
                dut._log.info(
                    "stalled_ddr(reset=%s) S%d state=6 abort=0 stale=%#x",
                    apply_reset,
                    edge,
                    int(master.stale_q.value),
                )
                return
        raise AssertionError("Alias behind stalled DDR AR did not reach state 6")

    crossing = cocotb.start_soon(watch_soc())
    old_alias_pending = apply_reset
    old_ddr_pending = apply_reset
    boot_id = None
    booted = False
    live = not apply_reset
    replied = False
    coherent_reads = 0
    drain_fill_id = None
    drain_fill_returned = False

    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_cpu_clk)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        if not old_alias_pending and not old_ddr_pending:
            assert not int(master.stale_q.value)
        if int(dut.coherent_req_valid.value) and int(dut.coherent_req_ready.value):
            assert not int(dut.coherent_req_write.value)
            assert int(dut.coherent_req_addr.value) == TARGET
            coherent_reads += 1
            dut._log.info(
                "stalled_ddr(reset=%s) C%d coherent read addr=%#x",
                apply_reset,
                cycle,
                TARGET,
            )
        transfer = _address(dut, "axi_ar")
        if transfer is not None:
            ident, addr = transfer
            if old_alias_pending:
                # The stalled DDR ID must drain before the old alias can
                # use a fresh ID for its cold fill.
                assert not old_ddr_pending and int(master.stale_q.value) == 1 << 32
                assert coherent_reads == 1 and drain_fill_id is None
                assert ident < 32 and addr == TARGET
                assert int(dut.axi_arsize.value) == 6 and not int(dut.axi_arlen.value)
                drain_fill_id = ident
                dut._log.info("stalled_ddr C%d fill AR id=%d", cycle, ident)
            if ident in (34, 35) and addr == 0:
                assert not old_alias_pending and not old_ddr_pending
                boot_id = ident
            if ident == 32:
                assert booted and not live and addr == ALIAS
                assert not int(dut.axi_arsize.value) and not int(dut.axi_arlen.value)
                live = True
        if int(dut.axi_rvalid.value) and int(dut.axi_rready.value):
            ident = int(dut.axi_rid.value)
            assert int(dut.axi_rlast.value) and not int(dut.axi_rresp.value)
            if old_ddr_pending and ident == stalled_ddr_id:
                assert int(master.stale_q.value) == expected_stale
                assert not int(master.o_read_resp_capture.value)
                old_ddr_pending = False
                dut._log.info(
                    "stalled_ddr(reset=%s) C%d drained stale DDR R id=%d",
                    apply_reset,
                    cycle,
                    ident,
                )
            elif old_alias_pending and ident == drain_fill_id:
                assert not drain_fill_returned and int(master.o_read_resp_capture.value)
                assert int(dut.axi_rdata.value) & 0xFF == BYTE
                drain_fill_returned = True
                dut._log.info("stalled_ddr C%d fill R id=%d", cycle, ident)
            elif ident == boot_id:
                boot_id = None
                booted = True
            elif ident == 32:
                byte = int(dut.axi_rdata.value) & 0xFF
                assert byte == BYTE
                if old_alias_pending:
                    assert not old_ddr_pending and drain_fill_returned
                    assert int(master.stale_q.value) == 1 << 32
                    assert not int(master.o_read_resp_capture.value)
                    old_alias_pending = False
                    dut._log.info("stalled_ddr C%d drained stale alias R", cycle)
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
            if apply_reset:
                ddr_reads = [addr for _, addr, *_ in ram.reads]
                assert coherent_reads == 2 and ddr_reads.count(0) == 1
                assert ddr_reads[:4] == [0x1000, 0x100, 0x200, 0]
            else:
                assert coherent_reads >= 1 and ram.reads[-1][1] == 0
            await crossing
            dut._log.info(
                "stalled_ddr(reset=%s) C%d published byte=%#x",
                apply_reset,
                cycle,
                BYTE,
            )
            return

    await crossing
    raise AssertionError(
        f"No live load completion after {LIMIT} CPU cycles behind stalled DDR AR, "
        f"reset={apply_reset}, old_alias={old_alias_pending}, old_ddr={old_ddr_pending}, "
        f"stale={int(master.stale_q.value):#x}, coherent_reads={coherent_reads}, "
        f"fill_returned={drain_fill_returned}, DDR reads={ram.reads}, "
        f"violations={ram.violations}"
    )


@cocotb.test(timeout_time=40, timeout_unit="us")
async def stalled_ddr_ar_no_reset(dut: Any) -> None:
    """Release an older stalled DDR AR without reset and complete the alias behind it."""
    await _run_stalled_ddr_ar_case(dut, apply_reset=False)


@cocotb.test(timeout_time=40, timeout_unit="us")
async def stalled_ddr_ar_long_reset(dut: Any) -> None:
    """Drain both stale reads after a 24-cycle reset and publish the rebooted load."""
    await _run_stalled_ddr_ar_case(dut, apply_reset=True)
