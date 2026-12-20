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

"""Decode consecutive UART frames directly from the TX pin."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def transmit_frames(dut: Any) -> None:
    """Offer the next byte immediately and check every pin and ready cycle."""
    bit = int(dut.CLK_FREQ_HZ.value) // 115200
    assert bit in (1, (322265625 // 4) // 115200)
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_data.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()

    async def tick(pin: int, ready: bool) -> None:
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_uart.value) == pin
        assert bool(dut.o_ready.value) == ready
        await FallingEdge(dut.i_clk)

    async def reset() -> None:
        dut.i_rst.value = 1
        await tick(1, False)
        await tick(1, False)
        dut.i_rst.value = 0
        await tick(1, True)

    async def accept(byte: int) -> None:
        assert dut.o_ready.value
        dut.i_valid.value = 1
        dut.i_data.value = byte
        await tick(1, False)

    await reset()
    await accept(0)
    for _ in range(4 * bit + bit // 2):
        await tick(0, False)
    # Abort in a low data bit. Keep a distinct replacement offered across
    # reset. The first idle edge re-arms ready and cannot consume the byte.
    payload = [0x96, 0x01, 0x80, 0xFF, 0x00, 0x55]
    dut.i_data.value = payload[0]
    await reset()
    decoded = []
    for i, byte in enumerate(payload):
        await accept(byte)
        dut.i_valid.value = int(i + 1 < len(payload))
        dut.i_data.value = payload[i + 1] if i + 1 < len(payload) else 0
        received = 0
        # TX launches one cycle after acceptance. The registered stop
        # includes one extra mark clock before ready is visible.
        for cycle in range(10 * bit + 1):
            symbol, phase = divmod(cycle, bit)
            expected = ((1 << 9 | byte << 1) >> symbol) & 1 if symbol < 10 else 1
            await tick(expected, cycle == 10 * bit)
            if phase == bit // 2 and 1 <= symbol <= 8:
                received |= int(dut.o_uart.value) << (symbol - 1)
        decoded.append(received)
    assert decoded == payload
    for _ in range(2 * bit):
        await tick(1, True)
