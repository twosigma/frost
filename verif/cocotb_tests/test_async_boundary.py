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

"""Reset draining at the optional CPU clock boundary."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    ReadOnly,
    RisingEdge,
    Timer,
    with_timeout,
)

from cocotb_tests.test_real_program import generate_divided_clock, prepare_program_start


async def _start_reset_test(dut: Any) -> None:
    """Drive the reset, clock and transaction inputs used by the boundary bench."""
    dut.i_jtag_trst_n.value = Immediate(0)
    if hasattr(dut, "i_rst_n"):
        await prepare_program_start(dut)
        return
    for name in (
        "i_clk",
        "i_cpu_clk",
        "i_clk_div4",
        "i_jtag_tck",
        "i_dtm_bscan_tck",
        "i_nic_tx_clk",
        "i_nic_rx_clk",
        "i_instr_mem_en",
        "i_instr_mem_we",
        "i_power_on_rst",
        "i_rst",
        "i_ddr_axi_rst",
        "i_axi_awvalid",
        "i_axi_wvalid",
        "i_axi_arvalid",
        "i_axi_awlen",
        "i_axi_awlock",
        "i_axi_awuser",
        "i_axi_bready",
        "i_axi_rready",
        "i_ddr_axi_awready",
        "i_ddr_axi_wready",
        "i_ddr_axi_bvalid",
        "i_ddr_axi_bresp",
        "i_ddr_axi_rvalid",
        "i_debug_mode",
        "i_dbg_data_we",
        "i_dbg_go_taken",
        "i_dbg_cmd_err",
        "i_dbg_parked",
        "i_coherent_resp_valid",
    ):
        getattr(dut, name).value = Immediate(0)
    await Timer(1, unit="ps")


async def _write(
    dut: Any,
    address: int,
    debug: bool,
    *,
    data: int = 0x12345678,
    transaction_id: int = 32,
    size: int = 2,
) -> None:
    await FallingEdge(dut.i_cpu_clk)
    dut.i_debug_mode.value = int(debug)
    dut.i_axi_awaddr.value = address
    dut.i_axi_awid.value = transaction_id
    dut.i_axi_awsize.value = size
    dut.i_axi_awburst.value = 1
    dut.i_axi_awprot.value = 3
    dut.i_axi_awvalid.value = 1
    lane = address & ((len(dut.i_axi_wstrb) - 1) & ~7)
    dut.i_axi_wdata.value = data << (8 * lane)
    dut.i_axi_wstrb.value = ((1 << (1 << size)) - 1) << lane
    dut.i_axi_wlast.value = 1
    dut.i_axi_wvalid.value = 1
    aw = w = False
    while not (aw and w):
        await RisingEdge(dut.i_cpu_clk)
        aw = aw or bool(dut.o_axi_awready.value)
        w = w or bool(dut.o_axi_wready.value)
        await FallingEdge(dut.i_cpu_clk)
        dut.i_axi_awvalid.value = int(not aw)
        dut.i_axi_wvalid.value = int(not w)


async def _response(dut: Any, expected: int, transaction_id: int = 32) -> None:
    async def wait() -> None:
        while True:
            await RisingEdge(dut.i_cpu_clk)
            if int(dut.o_axi_bvalid.value):
                assert int(dut.o_axi_bresp.value) == expected
                assert int(dut.o_axi_bid.value) == transaction_id
                return

    await with_timeout(wait(), 5, "us")


async def _soc_draining(dut: Any) -> None:
    dut.i_rst.value = 1
    dut.i_ddr_axi_rst.value = 1
    Clock(dut.i_clk, 3, unit="ns").start()
    cocotb.start_soon(generate_divided_clock(dut, core_clock=dut.i_cpu_clk))
    await Timer(0.7, unit="ns")
    Clock(dut.i_cpu_clk, 10, unit="ns").start()
    await Timer(250, unit="ns")
    dut.i_rst.value = 0
    dut.i_ddr_axi_rst.value = 0
    dut.i_axi_bready.value = 1
    await Timer(250, unit="ns")

    # Stall the second half of an 8-byte debug SD while a younger debug store waits.
    writes: list[tuple[int, int]] = []

    async def capture_imem() -> None:
        while True:
            await RisingEdge(dut.i_clk_div4)
            if int(dut.prog_port_imem_we.value) and not int(dut.slice_dmem_we.value):
                writes.append(
                    (int(dut.prog_port_addr.value), int(dut.prog_port_data.value))
                )

    monitor = cocotb.start_soon(capture_imem())
    sd_task = cocotb.start_soon(
        _write(
            dut,
            0x100,
            True,
            data=(0xCAFE_BABE << 32) | 0x1122_3344,
            transaction_id=33,
            size=3,
        )
    )

    async def first_half_landed(addr: int) -> None:
        while True:
            await RisingEdge(dut.i_clk_div4)
            if (
                int(dut.prog_port_imem_we.value)
                and not int(dut.slice_dmem_we.value)
                and int(dut.prog_port_addr.value) == addr
            ):
                return

    await with_timeout(first_half_landed(0x100), 5, "us")
    await FallingEdge(dut.i_clk)
    dut.i_instr_mem_en.value = 1
    dut.i_instr_mem_we.value = 0
    await sd_task
    assert writes == [(0x100, 0x1122_3344)]
    assert not int(dut.slice_all_done.value) or int(dut.mirror_hold_valid_q.value)

    async def check_younger_aw() -> None:
        # Sample the CPU-side handshake before the driver drops AWVALID.
        while True:
            await RisingEdge(dut.i_cpu_clk)
            if int(dut.i_axi_awvalid.value) and int(dut.o_axi_awready.value):
                assert int(dut.i_axi_awaddr.value) == 0x108
                assert int(dut.i_axi_awid.value) == 34
                assert int(dut.i_debug_mode.value)
                assert int(dut.i_instr_mem_en.value) and not int(
                    dut.slice_all_done.value
                )
                assert writes == [(0x100, 0x1122_3344)]
                return

    aw_watch = cocotb.start_soon(check_younger_aw())
    younger = cocotb.start_soon(
        _write(
            dut,
            0x108,
            True,
            data=0x5566_7788,
            transaction_id=34,
            size=2,
        )
    )
    for _ in range(32):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert not int(dut.o_axi_bvalid.value), "OKAY passed stalled second half"
        assert not int(dut.mirror_overflow.value) and not int(
            dut.mirror_overflow_q.value
        )
        assert len(writes) == 1
    await FallingEdge(dut.i_clk)
    assert aw_watch.done(), "0x108 was not accepted during the second-half stall"
    await aw_watch
    dut.i_instr_mem_en.value = 0

    local_resp_seen: list[tuple[int, bool, bool]] = []
    b_seen: list[tuple[int, int]] = []

    async def watch_local_resp() -> None:
        while len(local_resp_seen) < 2:
            await RisingEdge(dut.i_clk)
            if int(dut.local_resp_valid.value) and int(dut.local_resp_ready.value):
                local_resp_seen.append(
                    (
                        int(dut.local_resp_status.value),
                        bool(int(dut.slice_all_done.value)),
                        bool(int(dut.mirror_hold_valid_q.value)),
                    )
                )

    async def collect_two_b() -> None:
        while len(b_seen) < 2:
            await RisingEdge(dut.i_cpu_clk)
            if int(dut.o_axi_bvalid.value) and int(dut.i_axi_bready.value):
                b_seen.append(
                    (
                        int(dut.o_axi_bid.value),
                        int(dut.o_axi_bresp.value),
                    )
                )

    local_watch = cocotb.start_soon(watch_local_resp())
    await with_timeout(collect_two_b(), 5, "us")
    await with_timeout(local_watch, 5, "us")
    await younger
    await ClockCycles(dut.i_clk_div4, 4)
    assert b_seen == [(33, 0), (34, 0)]
    assert local_resp_seen == [(0, True, False), (0, True, False)]
    assert writes == [(0x100, 0x1122_3344), (0x104, 0xCAFE_BABE), (0x108, 0x5566_7788)]

    # Repeat an 8-byte debug SD and assert external reset mid-mirror -> SLVERR.
    writes.clear()
    sd_reset = cocotb.start_soon(
        _write(
            dut,
            0x120,
            True,
            data=(0xABCD_1234 << 32) | 0x7654_3210,
            transaction_id=32,
            size=3,
        )
    )
    await with_timeout(first_half_landed(0x120), 5, "us")
    await FallingEdge(dut.i_clk)
    dut.i_instr_mem_en.value = 1
    await sd_reset

    async def pending_mirror() -> None:
        while True:
            await RisingEdge(dut.i_clk)
            if int(dut.local_state_q.value) == 1:
                assert not int(dut.slice_all_done.value) or int(
                    dut.mirror_hold_valid_q.value
                )
                return

    await with_timeout(pending_mirror(), 5, "us")
    dut.i_rst.value = 1
    await _response(dut, 2)
    assert writes == [(0x120, 0x7654_3210)]
    dut.i_instr_mem_en.value = 0
    dut.i_debug_mode.value = 0
    dut.i_rst.value = 0
    await Timer(250, unit="ns")
    # Keep watching through a fresh, drained mirror. The cancelled upper
    # word at 0x124 must never reach IMEM, even after the port reopens.
    await _write(dut, 0x128, True, data=0x89AB_CDEF, transaction_id=35)
    await _response(dut, 0, transaction_id=35)
    await ClockCycles(dut.i_clk_div4, 4)
    assert int(dut.slice_all_done.value) and not int(dut.mirror_hold_valid_q.value)
    assert writes == [(0x120, 0x7654_3210), (0x128, 0x89AB_CDEF)]
    monitor.cancel()

    # A presented MSI write belongs to the reset epoch and must drain.
    await _write(dut, 0x48000000, False, data=5)
    dut.i_rst.value = 1
    await _response(dut, 0)
    assert not int(dut.o_cpu_msi_valid.value)
    dut.i_rst.value = 0
    for _ in range(100):
        await RisingEdge(dut.i_cpu_clk)
        assert not int(dut.o_cpu_msi_valid.value)

    # Presented writes can execute after reset release when DDR was stalled.
    seen_msi: list[int] = []

    async def watch_msi() -> None:
        while True:
            await RisingEdge(dut.i_cpu_clk)
            if int(dut.o_cpu_msi_valid.value):
                seen_msi.append(int(dut.o_cpu_msi_id.value))

    async def responses() -> None:
        expected = {0: 0, 32: 0}
        while expected:
            await RisingEdge(dut.i_cpu_clk)
            if int(dut.o_axi_bvalid.value):
                ident = int(dut.o_axi_bid.value)
                assert ident in expected
                assert int(dut.o_axi_bresp.value) == expected.pop(ident)

    monitor = cocotb.start_soon(watch_msi())
    await _write(dut, 0x80000000, False, transaction_id=0, size=6)
    await _write(dut, 0x48000000, False, data=5)
    await Timer(150, unit="ns")
    assert int(dut.o_ddr_axi_awvalid.value)
    assert not seen_msi
    dut.i_rst.value = 1
    await Timer(150, unit="ns")
    dut.i_rst.value = 0
    await Timer(250, unit="ns")
    assert not int(dut.o_cpu_rst.value)
    assert not seen_msi
    completion = cocotb.start_soon(responses())
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_awready.value = 1
    dut.i_ddr_axi_wready.value = 1
    await RisingEdge(dut.i_clk)
    assert int(dut.o_ddr_axi_awvalid.value)
    assert int(dut.o_ddr_axi_wvalid.value)
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_awready.value = 0
    dut.i_ddr_axi_wready.value = 0
    dut.i_ddr_axi_bid.value = 0
    dut.i_ddr_axi_bvalid.value = 1
    while True:
        await RisingEdge(dut.i_clk)
        if int(dut.o_ddr_axi_bready.value):
            break
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_bvalid.value = 0
    await with_timeout(completion, 5, "us")
    await Timer(250, unit="ns")
    monitor.cancel()
    assert seen_msi == [5]


async def _stopped_soc(dut: Any) -> None:
    dut.i_rst_n.value = 0
    dut.i_ddr_axi_rst_n.value = 1
    soc_clock = Clock(dut.i_clk, 3, unit="ns").start()
    cocotb.start_soon(generate_divided_clock(dut, core_clock=dut.i_cpu_clk))
    await Timer(0.7, unit="ns")
    cpu_clock = Clock(dut.i_cpu_clk, 7, unit="ns").start()
    await Timer(250, unit="ns")
    dut.i_rst_n.value = 1
    await Timer(250, unit="ns")
    platform = dut.cpu_and_memory_subsystem
    assert not int(platform.cpu.i_rst.value)
    soc_clock.cancel()
    dut.i_clk.value = 0
    await Timer(1, unit="ns")
    dut.i_rst_n.value = 0
    await Timer(1, unit="ns")
    # The reset pair asserts every stage of both peer chains without a clock.
    assert int(platform.soc.gen_clock_resets.debug_reset.peer_a.chain_q.value) == 0x1F
    assert int(platform.soc.gen_clock_resets.debug_reset.peer_b.chain_q.value) == 0x1F
    soc = platform.soc
    dut.i_power_on_rst.value = 1
    await Timer(35, unit="ns")
    assert int(soc.power_on_rst_core.value)
    assert int(soc.power_on_rst_tck.value)
    assert int(soc.gen_jtag_tap.u_jtag_tap.o_tlr.value)
    _check_debug_ownership(soc)
    dut.i_power_on_rst.value = 0
    await Timer(35, unit="ns")
    assert not int(soc.power_on_rst_core.value)
    assert int(soc.power_on_rst_tck.value)
    dut.i_jtag_trst_n.value = 1
    tck = Clock(dut.i_jtag_tck, 14, unit="ns").start()
    await Timer(70, unit="ns")
    assert not int(soc.power_on_rst_tck.value)
    _check_debug_ownership(soc)
    tck.cancel()
    dut.i_jtag_tck.value = 0
    dut.i_rst_n.value = 1
    await Timer(250, unit="ns")
    assert int(platform.cpu.i_rst.value)
    Clock(dut.i_clk, 3, unit="ns").start()
    await Timer(250, unit="ns")
    assert not int(platform.cpu.i_rst.value)

    # The paired system reset also waits for a stopped CPU clock.
    cpu_clock.cancel()
    dut.i_cpu_clk.value = 0
    await Timer(1, unit="ns")
    dut.i_rst_n.value = 0
    await Timer(1, unit="ns")
    assert int(soc.gen_clock_resets.debug_reset.peer_a.chain_q.value) == 0x1F
    assert int(soc.gen_clock_resets.debug_reset.peer_b.chain_q.value) == 0x1F
    dut.i_rst_n.value = 1
    await Timer(100, unit="ns")
    # Neither side can release while the CPU has yet to clock its chains.
    assert int(soc.gen_clock_resets.debug_reset.peer_a.chain_q.value) == 0x1F
    assert int(soc.gen_clock_resets.debug_reset.peer_b.chain_q.value) == 0x1F
    cycles = platform.cpu.hart.cpu_inst.csr_file_inst.cycle_counter
    running = int(cycles.value)
    # In the behavioral DDR build system reset also resets the fabric.
    # The SoC has drained its five-stage chains, so only the parked CPU still
    # holds the pairs. Its core kept running until the clock stopped: two
    # sampler edges and the output register raise both CPU resets on edge 3.
    # The pairs drop on edge 5, the samplers drain on edge 7 and both outputs
    # drop on edge 8. The longer gap after edge 5 lets the SoC acknowledge the
    # CPU resets in time. The cycle counter samples its own reset copy, so it
    # clears one edge after assertion and counts again one edge after release.
    for edge in range(1, 13):
        dut.i_cpu_clk.value = 1
        await Timer(1, unit="ps")
        held = int(3 <= edge < 8)
        assert int(platform.cpu.i_axi_rst.value) == held, edge
        assert int(platform.cpu.i_rst.value) == held, edge
        if edge <= 3:
            expected = running + edge
        else:
            expected = max(edge - 8, 0)
        assert int(cycles.value) == expected, edge
        dut.i_cpu_clk.value = 0
        await Timer(14 if edge == 5 else 7, unit="ns")
    Clock(dut.i_cpu_clk, 7, unit="ns").start()
    await Timer(250, unit="ns")
    assert not int(platform.cpu.i_rst.value)
    assert not int(soc.soc_cpu_rst.value)
    _check_debug_ownership(soc)


def _check_debug_ownership(soc: Any) -> None:
    """Cold reset leaves no request or response owned by the transport."""
    for name in ("req_toggle_q", "ack_toggle_q", "req_seen_q", "ack_seen_q"):
        assert int(getattr(soc.u_dtm, name).value) == 0, name
    assert not int(soc.u_dtm.o_dmi_req_valid.value)
    assert not int(soc.u_debug_module.dmi_req_pending_q.value)


@cocotb.test()
async def reset_boundary(dut: Any) -> None:
    """Reset drains old writes and reaches the CPU with a stopped SoC clock."""
    await _start_reset_test(dut)
    if hasattr(dut, "i_rst_n"):
        await _stopped_soc(dut)
    else:
        await _soc_draining(dut)


@cocotb.test()
async def power_on_waits_for_cpu(dut: Any) -> None:
    """Cold reset spans a delayed CPU clock while programming clocks continue."""
    await _start_reset_test(dut)
    is_frost = hasattr(dut, "i_rst_n")
    if is_frost:
        dut.i_rst_n.value = 0
        dut.i_ddr_axi_rst_n.value = 0
        soc = dut.cpu_and_memory_subsystem.soc
    else:
        dut.i_rst.value = 1
        dut.i_ddr_axi_rst.value = 1
        soc = dut
    Clock(dut.i_clk, 3, unit="ns").start()
    cocotb.start_soon(generate_divided_clock(dut, core_clock=dut.i_cpu_clk))
    await Timer(90, unit="ns")
    assert int(dut.i_power_on_rst.value)
    assert int(soc.power_on_rst_tck.value)
    assert int(soc.rst_div4.value)
    Clock(dut.i_cpu_clk, 101, unit="ns").start()
    await Timer(610, unit="ns")
    assert not int(dut.i_power_on_rst.value)
    assert not int(soc.power_on_rst_core.value)
    assert int(soc.power_on_rst_tck.value)
    _check_debug_ownership(soc)
    if is_frost:
        dut.i_rst_n.value = 1
        dut.i_ddr_axi_rst_n.value = 1
    else:
        dut.i_rst.value = 0
        dut.i_ddr_axi_rst.value = 0
    # This slow CPU leaves at least thirty SoC edges between CPU edges.
    # The SoC local chains drain first; each five-stage CPU peer chain then
    # needs five CPU edges, two sampler edges and one registered output edge.
    for edge in range(1, 10):
        await RisingEdge(dut.i_cpu_clk)
        await Timer(1, unit="ps")
        assert int(soc.o_cpu_axi_rst.value) == int(edge < 8)
        assert int(soc.o_cpu_rst.value) == int(edge < 8)
    await ClockCycles(dut.i_clk, 4)
    await Timer(1, unit="ps")
    assert not int(soc.soc_cpu_rst.value)
    _check_debug_ownership(soc)
