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

"""Exercise UART RX backpressure, break detection and recovery."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge, Timer


async def _reset(dut: Any) -> int:
    """Leave RX idle at a falling edge and return the clocks per bit."""
    dut.i_rst.value = 1
    dut.i_clear.value = 0
    dut.i_uart.value = 1
    dut.i_ready.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await ClockCycles(dut.i_clk, 4)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    return int(dut.CLK_FREQ_HZ.value) // int(dut.BAUD_RATE.value)


@cocotb.test()
async def l2_rx_payload_stable_under_backpressure(dut: Any) -> None:
    """Wait to accept the first offered byte until a second frame completes."""
    bit = await _reset(dut)
    bit_ns = 10 * bit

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


@cocotb.test()
async def break_duration_and_recovery(dut: Any) -> None:
    """Require continuous low beyond ten bits, then mark and another start."""
    bit = await _reset(dut)
    dut.i_ready.value = 1
    transfers = []

    async def hold(level: int, clocks: int) -> None:
        dut.i_uart.value = level
        for _ in range(clocks):
            await RisingEdge(dut.i_clk)
            if int(dut.o_valid.value):
                transfers.append((int(dut.o_data.value), int(dut.o_break.value)))
            await FallingEdge(dut.i_clk)

    # A low stop alone is insufficient. Even a high between bit midpoints
    # interrupts the low interval, though all the sampled data bits are zero.
    await hold(0, 10 * bit)
    await hold(1, 12 * bit)
    await hold(0, 5 * bit)
    await hold(1, 1)
    await hold(0, 5 * bit)
    await hold(1, 12 * bit)
    assert transfers == []

    await hold(0, 40 * bit)
    assert transfers == [(0, 1)]
    await hold(1, 12 * bit)
    assert transfers == [(0, 1)]
    await hold(0, bit)  # A fresh start followed by a legitimate 0xff.
    await hold(1, 9 * bit)
    await hold(0, 10 * bit + 1)
    await hold(1, bit)
    await hold(0, 9 * bit)  # A valid zero has a high stop and no tag.
    await hold(1, bit)
    assert transfers == [(0, 1), (0xFF, 0), (0, 1), (0, 0)]


@cocotb.test()
async def stalled_break_and_clear(dut: Any) -> None:
    """Keep a stalled break with its byte and never retry it after a clear."""
    bit = await _reset(dut)
    bit_ns = 10 * bit

    async def clear() -> None:
        dut.i_clear.value = 1
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        dut.i_clear.value = 0
        assert not int(dut.o_valid.value)

    dut.i_uart.value = 0
    await Timer(11 * bit_ns, unit="ns")
    assert int(dut.o_valid.value) and int(dut.o_break.value)
    # A valid 0xff arrives while the zero is stalled.
    dut.i_uart.value = 1
    await Timer(bit_ns, unit="ns")
    dut.i_uart.value = 0
    await Timer(bit_ns, unit="ns")
    dut.i_uart.value = 1
    await Timer(9 * bit_ns, unit="ns")
    assert int(dut.o_valid.value) and int(dut.o_break.value)
    assert int(dut.o_data.value) == 0
    await clear()

    # Clearing a later break during the low interval must leave RX empty.
    dut.i_uart.value = 0
    await Timer(11 * bit_ns, unit="ns")
    assert int(dut.o_valid.value) and int(dut.o_break.value)
    await clear()
    await Timer(30 * bit_ns, unit="ns")
    assert not int(dut.o_valid.value)


@cocotb.test(timeout_time=200, timeout_unit="us")
async def frame_timing(dut: Any) -> None:
    """Sweep subcycle start phases and baud error, checking valid every edge."""
    bit = await _reset(dut)
    held: int | None = None
    delivered = []
    expected = []

    async def send(
        byte: int,
        phase_ps: int,
        skew_ps: int,
        *,
        ready: bool = True,
        stop: int = 1,
        glitch: bool = False,
    ) -> None:
        nonlocal held
        dut.i_ready.value = int(ready)

        async def wire() -> None:
            await Timer(phase_ps, unit="ps")
            if glitch:
                dut.i_uart.value = 0
                await Timer(10 * (bit // 3), unit="ns")
            else:
                for level in [0, *((byte >> n) & 1 for n in range(8)), stop]:
                    dut.i_uart.value = level
                    await Timer(10000 * bit + skew_ps, unit="ps")
            dut.i_uart.value = 1

        driver = cocotb.start_soon(wire())
        # Count from the first rising edge sampling space. After two
        # synchronizer clocks the receiver samples stop at 9.5 local bits.
        publish = int(phase_ps > 5000) + 2 + 9 * bit + bit // 2
        for cycle in range(12 * bit):
            await RisingEdge(dut.i_clk)
            if dut.o_valid.value and dut.i_ready.value:
                delivered.append(int(dut.o_data.value))
            if ready:
                held = None
            if cycle == publish and not glitch and stop and held is None:
                held = byte
                expected.append(byte)
            await ReadOnly()
            assert bool(dut.o_valid.value) == (held is not None), (cycle, publish, byte)
            if held is not None:
                assert int(dut.o_data.value) == held and not dut.o_break.value
            await FallingEdge(dut.i_clk)
        await driver

    for phase in (700, 4900, 5100, 9300):
        await send(0, phase, 0, glitch=True)
        await send(0xD3, phase, 2800, stop=0)
        for skew, byte in ((-2800, 0x96), (0, 0x55), (2800, 0x69)):
            await send(byte, phase, skew)
    await send(0x81, 5100, -2800, ready=False)
    await send(0x7E, 4900, 2800, ready=False)
    await send(0x42, 9300, 0)
    assert delivered == expected == [0x96, 0x55, 0x69] * 4 + [0x81, 0x42]


@cocotb.test()
async def replace_stalled_frame(dut: Any) -> None:
    """Move FIFO acceptance and clear across normal and BREAK publication."""
    bit = await _reset(dut)

    def samples(data: int, tag: int) -> list[int]:
        if tag:
            return [0] * (10 * bit + 1) + [1] * bit
        levels = [0, *((data >> n) & 1 for n in range(8)), 1]
        return [level for level in levels for _ in range(bit)]

    async def drive(level: int) -> None:
        dut.i_uart.value = level
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)

    normal, brk = (0x96, 0), (0, 1)
    for old, new in ((normal, brk), (brk, normal)):
        for action in ("ready", "clear"):
            for delta in (-1, 0, 1):
                for level in samples(*old):
                    await drive(level)
                # Two input synchronizer edges, then the stop midpoint
                # or the first low sample beyond the complete frame.
                publish = 2 + (10 * bit if new[1] else 9 * bit + bit // 2)
                held: tuple[int, int] | None = old
                for cycle, level in enumerate(samples(*new)):
                    assert bool(dut.o_valid.value) == (held is not None)
                    if held is not None:
                        assert (int(dut.o_data.value), int(dut.o_break.value)) == held
                    remove = cycle == publish + delta
                    dut.i_ready.value = int(remove and action == "ready")
                    dut.i_clear.value = int(remove and action == "clear")
                    if remove:
                        held = None
                    if cycle == publish and held is None:
                        held = new
                    await drive(level)
                assert bool(dut.o_valid.value) == (delta <= 0)
                dut.i_ready.value = 1
                await drive(1)
                dut.i_ready.value = 0
                assert not int(dut.o_valid.value)

    # Reset with a pending byte and another frame halfway through its
    # data. Hold mark through release so only the fresh start can qualify.
    for level in samples(*normal) + samples(0xCC, 0)[: 5 * bit]:
        await drive(level)
    assert int(dut.o_valid.value)
    dut.i_rst.value = 1
    for _ in range(3):
        await drive(1)
        assert not int(dut.o_valid.value)
    dut.i_rst.value = 0
    for _ in range(10 * bit):
        await drive(1)
        assert not int(dut.o_valid.value)
    for level in samples(0x43, 0):
        await drive(level)
    assert int(dut.o_valid.value) and not int(dut.o_break.value)
    assert int(dut.o_data.value) == 0x43
