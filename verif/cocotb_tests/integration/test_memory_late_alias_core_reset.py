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

"""Check cold Svpbmt loads and narrow stores across a common-clock CPU-only reset."""

from typing import Any, Literal

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.axi.axi_models import AxiSlaveMemory
from cocotb_tests.integration.test_ddr_dma_reset import _alias_program, map_alias
from cocotb_tests.integration.test_memory_cdc_late_alias_core_reset import (
    BYTE,
    MARKER,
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
SECTOR_BYTES = 32
STORE_SECTORS = (0, SECTOR_BYTES)
STORE_LINE = bytes([BYTE, NEIGHBOR, *WORD64.to_bytes(8, "little")[2:]]) + bytes(
    0x10 + i for i in range(8, 64)
)
STORE_FILL = int.from_bytes(STORE_LINE, "little")
ResetPoint = Literal["none", "edge0", "active"]


def _alias_dword_program() -> list[tuple[int, int]]:
    """Replace the initial byte load in _alias_program() with a doubleword load."""
    old = enc_i_load(0, 5, 4, 6)
    new = enc_i_load(0, 5, 3, 6)
    program = [(addr, new if word == old else word) for addr, word in _alias_program()]
    assert any(word == new for _, word in program)
    return program


def _case_label(reset: ResetPoint, reset_cycles: int, *, write: bool) -> str:
    """Format a short label identifying reset point, width, and access direction."""
    prefix = "w_" if write else ""
    return f"{prefix}{reset}_{reset_cycles}" if reset == "edge0" else f"{prefix}{reset}"


async def _wait_for_alias_acceptance(
    dut: Any, *, write: bool = False
) -> AxiSlaveMemory:
    """Boot to the cycle before cpu_axi_master accepts the ID 32 alias access."""
    image = _store_program(STORE_SECTORS) if write else _alias_dword_program()
    cold_line = STORE_LINE if write else WORD64.to_bytes(8, "little")
    ram = await _start_dma(dut, dut.i_clk, image=image, reset_ddr=True)
    ram.ready_bias = 1.0
    ram.max_latency = 1
    ram.mem.update({n: b for n, b in enumerate(cold_line)})
    # Sv39 root entry 1 maps VA 0x4000_0000 to TARGET with PBMT=NC.
    map_alias(ram, TARGET)

    master = dut.cpu.cluster_memory.memory_fabric.master
    for _ in range(LIMIT):
        await FallingEdge(dut.i_clk)
        if (
            int(master.i_req_valid.value)
            and int(master.o_req_ready.value)
            and int(master.i_req_id.value) == 32
            and (not write or int(master.i_req_addr.value) != MARKER)
        ):
            assert int(master.i_req_write.value) == int(write)
            assert int(master.i_req_addr.value) == ALIAS
            assert int(master.i_req_size.value) == (0 if write else 3)
            if write:
                assert int(master.i_req_wstrb.value) == 1
                assert int(master.i_req_wdata.value) & 0xFF == STORED
                assert not int(dut.soc.bus_slave.aw_valid_q.value)
            else:
                assert not int(dut.soc.bus_slave.ar_valid_q.value)
            assert not int(dut.soc.local_state_q.value)
            assert not int(dut.soc.rst_core.value) and not int(dut.cpu_rst.value)
            assert not int(dut.i_ddr_axi_rst.value)
            assert [addr for _, addr, *_ in ram.reads] == [0x1000]
            return ram
    kind = "store" if write else "read"
    raise AssertionError(f"Missing cpu_axi_master acceptance for ID 32 alias {kind}")


async def _accept_edge0(
    dut: Any, reset: ResetPoint, *, reset_cycles: int, write: bool
) -> None:
    """Clock cpu_axi_master acceptance of ID 32 and optionally pulse reset on edge 0."""
    master = dut.cpu.cluster_memory.memory_fabric.master
    soc = dut.soc
    if reset == "edge0":
        dut.i_rst.value = 1

    # Edge 0: cpu_axi_master accepts ID 32 alias access.
    await RisingEdge(dut.i_clk)
    assert int(master.req_fire.value) == 1
    assert int(master.i_req_id.value) == 32
    assert int(master.i_req_size.value) == (0 if write else 3)
    assert int(master.i_req_addr.value) == ALIAS
    assert int(master.i_req_write.value) == int(write)
    if write:
        assert int(master.i_req_wstrb.value) == 1
        assert int(master.i_req_wdata.value) & 0xFF == STORED
    assert int(dut.i_rst.value) == int(reset == "edge0")
    assert not int(dut.cpu_rst.value) and not int(soc.rst_core.value)
    assert not int(soc.soc_axi_rst.value) and not int(soc.local_state_q.value)

    await Timer(1, unit="ps")
    assert (int(master.pending_q.value) >> 32) & 1 == 1
    assert (int(master.write_q.value) >> 32) & 1 == int(write)
    if write:
        assert int(master.aw_valid_q.value) == 1 and int(master.w_valid_q.value) == 1
        assert int(dut.axi_awvalid.value) == 1 and int(dut.axi_awid.value) == 32
        assert int(dut.axi_awaddr.value) == ALIAS
        assert int(dut.axi_awsize.value) == 0 and int(dut.axi_awlen.value) == 0
        assert int(dut.axi_wvalid.value) == 1 and int(dut.axi_wlast.value) == 1
        assert int(dut.axi_wstrb.value) == 1
        assert int(dut.axi_wdata.value) & 0xFF == STORED
    else:
        assert int(master.ar_valid_q.value) == 1
        assert int(dut.axi_arvalid.value) == 1 and int(dut.axi_arid.value) == 32
        assert int(dut.axi_araddr.value) == ALIAS
        assert int(dut.axi_arsize.value) == 3 and int(dut.axi_arlen.value) == 0
    assert int(soc.rst_core.value) == int(reset == "edge0")
    assert int(dut.cpu_rst.value) == int(reset == "edge0")
    if reset == "edge0" and reset_cycles == 1:
        dut.i_rst.value = 0


def _check_edge0_pre(dut: Any, cycle: int, reset_cycles: int, *, write: bool) -> None:
    """Check pre-edge state on cycles 1 and 2 after an edge-0 reset."""
    soc = dut.soc
    tier = soc.gen_cached_tier
    master = dut.cpu.cluster_memory.memory_fabric.master
    if cycle == 1:
        assert int(dut.i_rst.value) == int(reset_cycles >= 2)
        assert int(soc.rst_core.value) == 1 and int(dut.cpu_rst.value) == 1
        if write:
            assert int(dut.axi_awvalid.value) == 1 and int(dut.axi_awready.value) == 1
            assert int(dut.axi_awid.value) == 32
            assert int(dut.axi_wvalid.value) == 1 and int(dut.axi_wready.value) == 1
            assert int(dut.axi_wlast.value) == 1 and int(dut.axi_wstrb.value) == 1
            assert int(dut.axi_wdata.value) & 0xFF == STORED
        else:
            assert int(dut.axi_arvalid.value) == 1 and int(dut.axi_arready.value) == 1
            assert int(dut.axi_arid.value) == 32
        assert int(soc.bus_slave.local_fire.value) == 1
        assert not int(soc.local_state_q.value)
    elif cycle == 2:
        assert int(dut.i_rst.value) == int(reset_cycles >= 3)
        assert int(soc.rst_core.value) == int(reset_cycles >= 2)
        assert int(dut.cpu_rst.value) == 1
        assert int(soc.local_state_q.value) == 4
        assert int(tier.alias_aborted_q.value) == 1
        assert int(tier.alias_start.value) == 1
        assert int(master.stale_q.value) == (1 << 32)


def _check_edge0_post(
    dut: Any, cycle: int, reset_cycles: int, label: str, *, write: bool
) -> None:
    """Check post-edge state on cycles 1 and 2 and release i_rst on the final edge."""
    soc = dut.soc
    tier = soc.gen_cached_tier
    master = dut.cpu.cluster_memory.memory_fabric.master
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
        if write:
            assert int(tier.alias_aw_q.value) == int(reset_cycles == 1)
            assert int(tier.alias_w_q.value) == int(reset_cycles == 1)
            extra = (
                f"alias_aw={int(tier.alias_aw_q.value)} "
                f"alias_w={int(tier.alias_w_q.value)}"
            )
        else:
            assert int(tier.alias_ar_q.value) == int(reset_cycles == 1)
            extra = f"alias_ar={int(tier.alias_ar_q.value)}"
        assert int(master.stale_q.value) == (1 << 32)
        dut._log.info(
            "%s E2 post rst_core=%d cpu_rst=%d stale32=1 state=%d abort=%d %s",
            label,
            int(soc.rst_core.value),
            int(dut.cpu_rst.value),
            int(soc.local_state_q.value),
            int(tier.alias_aborted_q.value),
            extra,
        )
    if cycle == reset_cycles - 1:
        dut.i_rst.value = 0


async def _run_case(dut: Any, reset: ResetPoint, *, reset_cycles: int = 1) -> None:
    """Exercise one cold size-3 alias read with no, edge-0, or active-state-6 reset."""
    assert reset_cycles >= 1
    ram = await _wait_for_alias_acceptance(dut)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    tier = dut.soc.gen_cached_tier
    await _accept_edge0(dut, reset, reset_cycles=reset_cycles, write=False)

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
    label = _case_label(reset, reset_cycles, write=False)

    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_clk)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        assert not int(dut.soc.soc_axi_rst.value)

        if reset == "edge0" and cycle in (1, 2):
            _check_edge0_pre(dut, cycle, reset_cycles, write=False)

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
            _check_edge0_post(dut, cycle, reset_cycles, label, write=False)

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


async def _run_store_case(
    dut: Any, reset: ResetPoint, *, reset_cycles: int = 1
) -> None:
    """Check one cold byte store and read back both sectors of its line."""
    assert reset_cycles >= 1
    ram = await _wait_for_alias_acceptance(dut, write=True)
    fabric = dut.cpu.cluster_memory.memory_fabric
    master = fabric.master
    tier = dut.soc.gen_cached_tier
    await _accept_edge0(dut, reset, reset_cycles=reset_cycles, write=True)

    drain_old_alias = reset == "edge0" and reset_cycles == 1
    expect_abort = reset == "active" or (reset == "edge0" and reset_cycles >= 2)
    expected_line = STORE_LINE if expect_abort else bytes([STORED]) + STORE_LINE[1:]
    old_pending = reset == "edge0"
    active_reset_done = False
    active_reset_cycles = 0
    coherent: list[str] = []
    read_sectors: list[int] = []
    pending_sector: tuple[int, int] | None = None
    b_seen = False
    stale_retire_count = 0
    stale_retired_this_edge = False
    boot_id = None
    booted = reset == "none"
    fill_id = None
    fill_returned = False
    read_addr = None
    publish = None
    loads_issued = loads_published = 0
    marker_seen = False
    label = _case_label(reset, reset_cycles, write=True)

    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_clk)
        assert not int(dut.cpu_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
        assert not int(dut.soc.soc_axi_rst.value)

        if reset == "edge0" and cycle in (1, 2):
            _check_edge0_pre(dut, cycle, reset_cycles, write=True)
        elif cycle == 1:
            assert int(dut.axi_awvalid.value) == 1 and int(dut.axi_awready.value) == 1
            assert int(dut.axi_wvalid.value) == 1 and int(dut.axi_wready.value) == 1
        if cycle > 1:
            # AW and W left the CPU on cycle 1; no later instruction may write.
            assert not int(dut.axi_awvalid.value) and not int(dut.axi_wvalid.value)

        if not old_pending:
            assert not int(master.stale_q.value)

        if int(dut.coherent_req_valid.value) and int(dut.coherent_req_ready.value):
            addr = int(dut.coherent_req_addr.value)
            write = int(dut.coherent_req_write.value)
            if write:
                assert addr == TARGET
                assert not coherent and not b_seen and not expect_abort
                assert int(dut.coherent_req_wstrb.value) == 1
                assert int(dut.coherent_req_wdata.value) & 0xFF == STORED
            else:
                assert pending_sector is None and len(read_sectors) < len(STORE_SECTORS)
                assert addr == TARGET + STORE_SECTORS[len(read_sectors)]
                pending_sector = (addr - TARGET, int(dut.coherent_req_id.value))
            coherent.append("write" if write else "read")
            dut._log.info("%s C%d coherent %s", label, cycle, coherent[-1])

        if pending_sector is not None and int(dut.coherent_resp_valid.value):
            offset, req_id = pending_sector
            assert int(dut.coherent_resp_id.value) == req_id
            assert not int(dut.coherent_resp_error.value)
            expected = int.from_bytes(
                expected_line[offset : offset + SECTOR_BYTES], "little"
            )
            actual = int(dut.coherent_resp_rdata.value)
            assert actual == expected, (
                f"{label}: alias sector at +{offset:#x} expected {expected:#066x}, got {actual:#066x}"
            )
            read_sectors.append(offset)
            pending_sector = None

        if int(dut.axi_arvalid.value) and int(dut.axi_arready.value):
            ident = int(dut.axi_arid.value)
            addr = int(dut.axi_araddr.value)
            if ident < 32 and addr == TARGET and int(dut.axi_arsize.value) == 6:
                assert fill_id is None and not int(dut.axi_arlen.value)
                if drain_old_alias and old_pending and cycle > 1:
                    assert int(master.stale_q.value) == 1 << 32
                    assert coherent == ["write"]
                fill_id = ident
                dut._log.info("%s C%d fill AR id=%d", label, cycle, ident)
            if ident in (34, 35) and addr == 0:
                assert b_seen and not old_pending
                boot_id = ident
            if ident == 32:
                assert booted and b_seen and not old_pending and read_addr is None
                if addr == MARKER:
                    assert reset != "none" and not marker_seen
                else:
                    assert loads_issued < len(STORE_SECTORS)
                    assert addr == ALIAS + STORE_SECTORS[loads_issued]
                    loads_issued += 1
                    assert int(dut.axi_arsize.value) == 1
                    assert not int(dut.axi_arlen.value)
                    assert marker_seen == (reset != "none")
                read_addr = addr

        if int(dut.axi_bvalid.value) and int(dut.axi_bready.value):
            assert not b_seen and int(dut.axi_bid.value) == 32
            assert not int(dut.axi_bresp.value)
            if old_pending:
                assert int(master.stale_q.value) == 1 << 32
                assert not int(master.b_known.value)
                if drain_old_alias:
                    assert fill_returned
                old_pending = False
                stale_retire_count += 1
                stale_retired_this_edge = True
            else:
                assert reset == "none" and not int(master.stale_q.value)
                assert int(master.b_known.value) and publish is None
                publish = "store"
            b_seen = True
            dut._log.info("%s C%d B id=32 stale=%d", label, cycle, reset != "none")

        if int(dut.axi_rvalid.value) and int(dut.axi_rready.value):
            ident = int(dut.axi_rid.value)
            assert int(dut.axi_rlast.value) and not int(dut.axi_rresp.value)
            if ident == fill_id and not fill_returned:
                if drain_old_alias:
                    assert old_pending
                assert int(master.o_read_resp_capture.value)
                assert int(dut.axi_rdata.value) == STORE_FILL
                fill_returned = True
                dut._log.info("%s C%d fill R id=%d", label, cycle, ident)
            if ident == boot_id:
                dut._log.info("%s C%d reboot fetch R id=%d", label, cycle, ident)
                boot_id = None
                booted = True
            if ident == 32:
                assert read_addr is not None and b_seen and not old_pending
                assert publish is None and int(master.o_read_resp_capture.value)
                if read_addr != MARKER:
                    offset = read_addr - ALIAS
                    word = (int(dut.axi_rdata.value) >> (offset * 8)) & ((1 << 64) - 1)
                    expected_word = int.from_bytes(
                        expected_line[offset : offset + 8], "little"
                    )
                    assert word == expected_word, (
                        f"{label}: expected alias word {expected_word:#x}, got {word:#x}"
                    )
                    publish = "load"
                else:
                    publish = "marker"
                read_addr = None

        if int(fabric.o_data_resp_valid.value):
            assert publish is not None and int(fabric.o_data_resp_ok.value)
            # The fabric still carries the full AXI beat with the selected lane.
            offset = STORE_SECTORS[loads_published] if publish == "load" else 0
            data = (int(fabric.o_data_resp_data.value) >> (8 * offset)) & 0xFFFF
            dut._log.info("%s C%d published %s data=%#x", label, cycle, publish, data)
            if publish == "marker":
                assert data & 0xFF == STORED
                marker_seen = True
            elif publish == "load":
                assert data == int.from_bytes(
                    expected_line[offset : offset + 2], "little"
                )
                loads_published += 1
                if loads_published == len(STORE_SECTORS):
                    assert (
                        tuple(read_sectors) == STORE_SECTORS and pending_sector is None
                    )
                    assert fill_returned and not int(master.stale_q.value)
                    assert stale_retire_count == int(reset != "none")
                    assert not ram.violations and not ram.writes
                    assert coherent == ([] if expect_abort else ["write"]) + [
                        "read",
                        "read",
                    ]
                    assert [addr for _, addr, *_ in ram.reads] == (
                        [0x1000, 0, 0x1000]
                        if drain_old_alias
                        else [0x1000, 0x1000, 0]
                        if expect_abort
                        else [0x1000, 0]
                    )
                    return
            publish = None

        need_edge0_post = reset == "edge0" and (
            cycle in (1, 2) or cycle == reset_cycles - 1
        )
        start_active = (
            reset == "active" and not active_reset_done and int(tier.alias_wait.value)
        )
        if (
            need_edge0_post
            or start_active
            or active_reset_cycles
            or stale_retired_this_edge
        ):
            await Timer(1, unit="ps")
            if stale_retired_this_edge:
                assert not int(master.stale_q.value)
                stale_retired_this_edge = False
            if need_edge0_post:
                _check_edge0_post(dut, cycle, reset_cycles, label, write=True)
            if start_active:
                assert not b_seen
                dut.i_rst.value = 1
                old_pending = True
                active_reset_cycles = 4
                active_reset_done = True
            elif active_reset_cycles:
                active_reset_cycles -= 1
                if active_reset_cycles == 0:
                    dut.i_rst.value = 0

    raise AssertionError(
        f"{label}: no readback after {LIMIT} cycles, {coherent=}, {b_seen=}, "
        f"old_pending={old_pending}, stale={int(master.stale_q.value):#x}, "
        f"fill_returned={fill_returned}, DDR reads={ram.reads}, "
        f"violations={ram.violations}"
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


@cocotb.test(timeout_time=200, timeout_unit="us")
async def store_no_reset(dut: Any) -> None:
    """Complete the cold byte alias store and read back its merged word."""
    await _run_store_case(dut, "none")


@cocotb.test(timeout_time=200, timeout_unit="us")
async def store_reset_during_alias(dut: Any) -> None:
    """Abort an active state-6 store, retire stale ID 32 once, and skip replay."""
    await _run_store_case(dut, "active")


@cocotb.test(timeout_time=200, timeout_unit="us")
async def store_late_alias_core_reset(dut: Any) -> None:
    """Let a store from a one-edge reset fill, merge once, and drain before reboot."""
    await _run_store_case(dut, "edge0", reset_cycles=1)


@cocotb.test(timeout_time=200, timeout_unit="us")
@cocotb.parametrize(reset_cycles=[2, 20])
async def store_multi_cycle_reset_at_acceptance(dut: Any, reset_cycles: int) -> None:
    """Two- and twenty-cycle resets abort the store and keep stale ID 32 draining."""
    await _run_store_case(dut, "edge0", reset_cycles=reset_cycles)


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
