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

"""DDR reset distribution with a stopped SoC clock."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.test_real_program import generate_divided_clock, prepare_program_start


@cocotb.test()
async def ddr_reset_release(dut: Any) -> None:
    """Check fabric and CPU reset on the first edges after a stopped-clock pulse."""
    await prepare_program_start(dut)
    dut.i_jtag_trst_n.value = 0
    dut.i_ddr_axi_rst_n.value = 0
    soc_clock = Clock(dut.i_clk, 3, unit="ns").start()
    Clock(dut.i_cpu_clk, 7, unit="ns").start()
    async_cpu = bool(os.environ.get("FROST_CPU_PERIOD_PS"))
    core_clock = dut.i_cpu_clk if async_cpu else dut.i_clk
    cocotb.start_soon(generate_divided_clock(dut, core_clock=core_clock))
    await Timer(300, unit="ns")
    platform = dut.cpu_and_memory_subsystem
    soc = platform.soc
    cycles = platform.cpu.hart.cpu_inst.csr_file_inst.cycle_counter
    assert int(platform.cpu.i_rst.value)
    dut.i_rst_n.value = 1
    await Timer(150, unit="ns")
    assert int(soc.rst_core.value)
    assert int(platform.cpu.i_rst.value)
    dut.i_ddr_axi_rst_n.value = 1
    await Timer(150, unit="ns")
    assert not int(platform.cpu.i_rst.value)
    assert int(cycles.value) > 0
    await FallingEdge(dut.i_clk)
    soc_clock.cancel()
    dut.i_clk.value = 0
    await Timer(1, unit="ns")

    def isolated() -> None:
        for pin in ("awvalid", "wvalid", "arvalid", "bready", "rready"):
            assert not getattr(dut, "o_ddr_axi_" + pin).value, pin

    async def split_cpu_resets_rise() -> None:
        """Require both split-clock CPU resets by the third CPU edge.

        Each request passes two synchronizer stages before its reset register,
        so resets that start released stay low for the first two edges.
        """
        released = not int(platform.cpu.i_rst.value)
        released &= not int(platform.cpu.i_axi_rst.value)
        for edge in range(1, 4):
            await RisingEdge(dut.i_cpu_clk)
            await Timer(1, unit="ps")
            resets = (
                int(platform.cpu.i_axi_rst.value),
                int(platform.cpu.i_rst.value),
            )
            if edge == 3:
                assert resets == (1, 1)
            elif released:
                assert resets == (0, 0), edge

    # Model the Q values after each edge. A repeated pulse restarts the
    # asynchronous mask without resetting either clock-only sampler.
    pipe = [0, 0, 0]
    for release_edges in (11, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11):
        cpu_reset_before = int(platform.cpu.i_rst.value)
        rise = cocotb.start_soon(split_cpu_resets_rise()) if async_cpu else None
        dut.i_ddr_axi_rst_n.value = 0
        await Timer(1, unit="ns")
        assert int(dut.ddr_axi_reset.value)
        if not async_cpu:
            assert int(platform.cpu.i_axi_rst.value) == pipe[2]
            assert int(platform.cpu.i_rst.value) == cpu_reset_before
        isolated()
        dut.i_ddr_axi_rst_n.value = 1
        await Timer(35, unit="ns")
        assert int(dut.ddr_axi_reset.value)
        if rise:
            await rise
        expected_stopped = 1 if async_cpu else cpu_reset_before
        assert int(platform.cpu.i_rst.value) == expected_stopped
        for edge in range(1, release_edges + 1):
            sampled_reset = int(platform.cpu.i_rst.value)
            cycles_before = int(cycles.value)
            old_owner = int(soc.rst_core.value)
            old_transport = pipe[2]
            pipe = [int(edge <= 5), *pipe[:2]]
            if edge <= (4 if async_cpu else 5) or (not async_cpu and old_transport):
                isolated()
            dut.i_clk.value = 1
            await Timer(1, unit="ns")
            raw = int(edge < (4 if async_cpu else 5))
            assert int(dut.ddr_axi_reset.value) == raw
            if not async_cpu:
                assert int(platform.cpu.i_axi_rst.value) == pipe[2]
                assert int(soc.rst_core.value) == old_transport
                assert int(platform.cpu.i_rst.value) == (old_owner or old_transport)
                assert int(cycles.value) == (0 if sampled_reset else cycles_before + 1)
            if raw or (not async_cpu and pipe[2]):
                isolated()
            dut.i_clk.value = 0
            await Timer(2, unit="ns")

    if async_cpu:
        dut.i_rst_n.value = 0
    Clock(dut.i_clk, 3, unit="ns").start()
    await Timer(200, unit="ns")
    assert not int(platform.cpu.i_axi_rst.value)
    assert int(platform.cpu.i_rst.value) == int(async_cpu)
    dut.i_rst_n.value = 1
    await Timer(300, unit="ns")
    assert not int(platform.cpu.i_rst.value)
    if not async_cpu:
        saw_core_assertion = False
        saw_core_release = False
        for request_n in (0, 1):
            dut.i_rst_n.value = request_n
            for _ in range(32):
                core_reset_before = int(soc.rst_core.value)
                await RisingEdge(dut.i_clk)
                await Timer(1, unit="ps")
                core_reset_after = int(soc.rst_core.value)
                saw_core_assertion |= core_reset_before == 0 and core_reset_after == 1
                saw_core_release |= core_reset_before == 1 and core_reset_after == 0
                assert int(platform.cpu.i_rst.value) == (
                    core_reset_before or core_reset_after
                )
            assert int(soc.rst_core.value) == int(not request_n)
            assert int(platform.cpu.i_rst.value) == int(not request_n)
        assert saw_core_assertion and saw_core_release
    for name in ("req_toggle_q", "ack_toggle_q", "req_seen_q", "ack_seen_q"):
        assert int(getattr(soc.u_dtm, name).value) == 0, name
    assert not int(soc.u_dtm.o_dmi_req_valid.value)
    assert not int(soc.u_debug_module.dmi_req_pending_q.value)
