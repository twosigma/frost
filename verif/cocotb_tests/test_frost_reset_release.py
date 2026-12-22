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

"""Check both i_rst_n reset paths and a cached load after release."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    ReadOnly,
    RisingEdge,
    Timer,
)
from cocotb.utils import get_sim_time

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.cache_init_monitor import CacheInitMonitor
from cocotb_tests.sim_assertions import (
    enable_simulation_assertions,
    simulation_assertions_enabled,
)
from encoders.instruction_encode import enc_i, enc_i_load, enc_j, enc_lui, enc_s

EXPECTED_SYNC_STAGES = 3


async def _first_release_time(reset: Any) -> float:
    await FallingEdge(reset)
    return get_sim_time(unit="ps")


async def _check_release(
    clock: Any, reset_in_n: Any, reset: Any, expected_edges: int
) -> None:
    assert int(reset.value) == 1, f"{reset._path} was not asserted before release"
    release = cocotb.start_soon(_first_release_time(reset))

    edge_times = []
    samples = []
    await RisingEdge(reset_in_n)
    for _ in range(expected_edges + 1):
        await RisingEdge(clock)
        await ReadOnly()
        edge_times.append(get_sim_time(unit="ps"))
        samples.append(int(reset.value))

    released_at = release.result() if release.done() else None
    if released_at is None:
        release.cancel()
    observed_edge = next(
        (edge for edge, time in enumerate(edge_times, start=1) if time == released_at),
        None,
    )
    result = (
        f"{reset._path} on {clock._name}: expected release at rising edge "
        f"{expected_edges}, observed {observed_edge}. Samples {samples}, "
        f"first falling transition at {released_at} ps."
    )
    assert observed_edge == expected_edges, result
    assert samples == [1] * (expected_edges - 1) + [0, 0], result
    cocotb.log.info(result)


@cocotb.test(timeout_time=110, timeout_unit="us")
async def test_frost_reset_release(dut: Any) -> None:
    """Check reset release and the cached load with RTL assertions armed."""
    stages = int(dut.NumResetSyncStages.value)
    assert stages == EXPECTED_SYNC_STAGES, (
        f"NumResetSyncStages is {stages}, expected {EXPECTED_SYNC_STAGES}"
    )
    cocotb.log.info("NumResetSyncStages = %s", stages)
    reset_in_n = dut.i_rst_n
    reset_in_n.value = 0
    dut.i_power_on_rst.value = 1
    dut.i_ddr_axi_rst_n.value = 0
    dut.i_jtag_trst_n.value = 0
    dut.i_instr_mem_en.value = 0
    dut.i_instr_mem_we.value = 0
    dut.i_uart_rx.value = 1
    platform = dut.cpu_and_memory_subsystem
    await Timer(1, unit="ns")
    Clock(dut.i_clk, 10, unit="ns").start()
    # Separate the rising edges so a release on the wrong clock is visible.
    await Timer(2, unit="ns")
    Clock(dut.i_clk_div4, 40, unit="ns").start()
    # Flush the synchronous wrapper reset pipeline (NumResetSyncStages + 1
    # i_clk stages) and downstream L2 reset leaf before starting the monitor;
    # under random start platform.i_rst can be 1 early while zeros remain in
    # reset_synchronizer_shift_register.
    await ClockCycles(dut.i_clk_div4, 5)
    assert int(platform.i_rst.value), "platform reset not asserted after flush"
    init = CacheInitMonitor(platform, dut.i_clk)
    assert int(init.array.i_rst.value), "L2 reset not asserted after flush"
    await Timer(1, unit="ns")
    dut.i_power_on_rst.value = 0
    await ClockCycles(dut.i_clk_div4, 5)
    # Load from cached DDR and send a marker once that load has retired.
    words = (
        enc_i(1, 0, 0, 5),
        enc_i(31, 5, 1, 5),
        enc_i_load(0, 5, 3, 6),
        enc_lui(7, 0x40000),
        enc_i(0x5A, 0, 0, 6),
        enc_s(6, 7, 0, 0),
        enc_j(0, 0),
    )
    await program_bram_image(dut, [(4 * pc, word) for pc, word in enumerate(words)])

    main_resets = (
        dut.reset_synchronized,
        dut.cpu_and_memory_subsystem.i_rst,
        dut.memory_mapped_io_fifo_0.i_rst,
        dut.memory_mapped_io_fifo_1.i_rst,
        dut.uart_transmit_clock_domain_crossing_fifo.i_rst,
        dut.uart_receive_clock_domain_crossing_fifo.o_rst,
    )
    divided_resets = (
        dut.reset_div4_synchronized,
        dut.uart_transmit_clock_domain_crossing_fifo.o_rst,
        dut.uart_receive_clock_domain_crossing_fifo.i_rst,
        dut.uart_transmitter.i_rst,
        dut.uart_receiver.i_rst,
    )
    # The main-clock path includes the registered output after the stages.
    checks = [
        cocotb.start_soon(_check_release(clock, reset_in_n, reset, expected_edges))
        for clock, resets, expected_edges in (
            (dut.i_clk, main_resets, EXPECTED_SYNC_STAGES + 1),
            (dut.i_clk_div4, divided_resets, EXPECTED_SYNC_STAGES),
        )
        for reset in resets
    ]

    # Release shortly before the next divided-clock rise, with main reset held.
    await FallingEdge(dut.i_clk_div4)
    await Timer(12, unit="ns")
    assert int(init.array.i_rst.value), "L2 left reset before i_rst_n was released"
    enable_simulation_assertions()
    dut.i_ddr_axi_rst_n.value = 1
    reset_in_n.value = 1
    await RisingEdge(reset_in_n)
    input_release_time = get_sim_time(unit="ps")
    await RisingEdge(dut.i_clk_div4)
    await ReadOnly()
    assert int(dut.reset_synchronized.value) == 1, (
        "The first divided-clock rise must precede main-clock reset release"
    )
    cocotb.log.info(
        "i_rst_n released at %s ps. First divided-clock rise at %s ps "
        "with main-clock reset asserted.",
        input_release_time,
        get_sim_time(unit="ps"),
    )
    for check in checks:
        await check

    for _ in range(init.sets + 1024):
        await RisingEdge(dut.i_clk)
        if int(platform.o_uart_wr_en.value):
            assert int(platform.o_uart_wr_data.value) == 0x5A
            break
    else:
        raise AssertionError("BRAM firmware did not finish its cached load after reset")
    init.check(1)
    assert simulation_assertions_enabled(), "RTL assertions disabled after cached load"
    if init.expected_walk > 1:
        assert init.home_offers, "cover: cached demand reached the L2 during its walk"
