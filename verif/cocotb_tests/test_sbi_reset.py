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

"""Follow an S-mode SRST ecall through OpenSBI to reset and boot entry.

The image uses the smoke test's fixed BRAM shim and DDR firmware layout.
A minimal DT shortens setup; the reset driver and S-mode ecall path use the
same guarded OpenSBI firmware build as the smoke test.
All four reserved DDR blocks must complete writeback before SYSRESET.
After reset the shim must request a fresh preload before entering firmware.
The BRAM marker must survive the reset even when DDR contents are stale.
"""

from typing import Any

import cocotb
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    First,
    ReadOnly,
    RisingEdge,
    with_timeout,
)
from cocotb.utils import get_sim_time

from cocotb_tests.cache.cmo_ddr_watch import WritePairs
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    FAIL_MARKER,
    UartMonitor,
    generate_divided_clock,
    hold_nic_without_mac_clocks,
    prepare_program_start,
    start_clocks,
    start_cpu_clock,
    wait_for_power_on_reset,
)


PERSIST = {0x3FF000 + 64 * i: 0x5053544F52453139 + i for i in range(4)}


async def _watch_reboot(
    dut: Any, uart: UartMonitor, completed: dict[int, float]
) -> None:
    """Match independent DDR AW/W transfers and successful B handshakes by ID."""
    ddr = dut.cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model
    pairs = WritePairs()
    pending: dict[int, int] = {}
    while not uart.contains(FAIL_MARKER):
        await RisingEdge(dut.i_clk)
        if int(ddr.i_rst.value):
            pending.clear()
            completed.clear()
        elif int(ddr.o_axi_bvalid.value) and int(ddr.i_axi_bready.value):
            addr = pending.pop(int(ddr.o_axi_bid.value))
            if addr in PERSIST:
                assert int(ddr.o_axi_bresp.value) == 0, f"DDR error at {addr:#x}"
                completed[addr] = get_sim_time(unit="ps")
        pair = pairs.sample(ddr)
        if pair is None:
            continue
        wid, addr, data, strobes, _ = pair
        assert wid not in pending, f"DDR reused outstanding write ID {wid}"
        pending[wid] = addr
        if addr in PERSIST:
            assert strobes & 0xFF == 0xFF and data & ((1 << 64) - 1) == PERSIST[addr]


@cocotb.test()
async def test_sbi_reset(dut: Any) -> None:
    """Check syscon reset, surviving fabric, boot PC and the reload guard."""
    await prepare_program_start(dut)
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    soc = dut.cpu_and_memory_subsystem.soc
    hold_nic_without_mac_clocks(dut, (soc.nic_access_q,))
    dut.i_uart_rx.value = 1
    dut.i_external_interrupt.value = 0
    uart = UartMonitor(dut)
    await uart.start()
    await ClockCycles(dut.i_clk, 20)
    await wait_for_power_on_reset(dut)
    uart.clear()
    dut.i_rst_n.value = 1

    # End the wait early, with the UART output, if the payload reports failure.
    completed: dict[int, float] = {}
    watch = cocotb.start_soon(_watch_reboot(dut, uart, completed))
    try:
        await with_timeout(
            First(RisingEdge(soc.sysreset_q), watch.complete), 10_000_000, "ns"
        )
        if watch.done():
            watch.result()
    finally:
        watch.cancel()
    started = get_sim_time(unit="ps")
    assert "SBI reset: requesting reboot" in uart.get_output(), uart.get_output()
    assert "<<FAIL>>" not in uart.get_output(), uart.get_output()
    assert completed.keys() == PERSIST.keys(), (
        f"Missing writebacks {PERSIST.keys() - completed.keys()}"
    )
    assert max(completed.values()) < started, "DDR writeback too late for SYSRESET"
    await ClockCycles(dut.i_clk, 8)
    await ReadOnly()
    assert int(soc.o_cpu_rst.value) == 1
    assert int(soc.soc_axi_rst.value) == 0
    assert int(soc.o_cpu_axi_rst.value) == 0
    assert int(soc.debug_cpu_rst.value) == 0
    assert int(soc.debug_soc_rst.value) == 0
    await with_timeout(FallingEdge(soc.sysreset_q), 300, "ns")
    assert get_sim_time(unit="ps") - started == 64 * CLK_PERIOD_NS * 1000

    # This test returns in ReadOnly below; it must not use takes_last_edge,
    # whose final ReadOnly would be an illegal same-phase transition.
    for _ in range(2000):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        if int(soc.i_debug_commit_valid.value) & 1:
            pc = int(soc.i_debug_commit_pc.value)
            assert pc == 0, f"first post-reset instruction retired at {pc:#x}"
            cocotb.log.info("S-mode SRST completed; first post-reset PC = 0")
            break
    else:
        raise AssertionError("no instruction retired after SYSRESET")

    for _ in range(20000):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        if int(soc.i_debug_commit_valid.value) & 1:
            pc = int(soc.i_debug_commit_pc.value)
            assert pc < 0x18000, f"stale firmware reached after reset at {pc:#x}"
        if uart.contains("Reload BRAM and DDR"):
            uart.stop()
            return
    raise AssertionError(f"missing reload request after SYSRESET: {uart.get_output()}")
