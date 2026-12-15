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

"""Exercise the UART RX handshake at the boundary with a full FIFO."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge, Timer


@cocotb.test()
async def l2_rx_payload_stable_under_backpressure(dut: Any) -> None:
    """Wait to accept the first offered byte until a second frame completes."""
    dut.i_rst.value = 1
    dut.i_clear.value = 0
    dut.i_uart.value = 1
    dut.i_ready.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await ClockCycles(dut.i_clk, 4)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    bit_ns = 10 * (int(dut.CLK_FREQ_HZ.value) // int(dut.BAUD_RATE.value))

    async def frame(byte: int) -> None:
        for bit in [0, *((byte >> i) & 1 for i in range(8)), 1]:
            dut.i_uart.value = bit
            await Timer(bit_ns, unit="ns")

    first, second = 0x41, 0x42
    await frame(first)
    assert (int(dut.o_valid.value), int(dut.o_data.value)) == (1, first)
    await frame(second)
    accepted = int(dut.o_valid.value), int(dut.o_data.value)
    dut.i_ready.value = 1
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert accepted == (1, first), (
        f"RX offered {accepted[1]:#04x} with valid={accepted[0]} on release of "
        f"backpressure, expected the pending {first:#04x}"
    )
    assert not int(dut.o_valid.value), "The overrun frame should have been dropped"
    await FallingEdge(dut.i_clk)
    dut.i_ready.value = 0
    await frame(0x43)
    assert (int(dut.o_valid.value), int(dut.o_data.value)) == (1, 0x43)
