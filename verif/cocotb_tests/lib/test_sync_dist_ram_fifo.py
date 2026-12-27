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


"""Exercise the 512-word MMIO FIFO configuration shared by both boards."""

from collections import deque
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

DEPTH = 512


@cocotb.test()
async def test_mmio_fifo_boundaries(dut: Any) -> None:
    """Check every head through full replacement, pointer wrap, drain and reset."""
    words: deque[int] = deque()
    sequence = 0
    cycle = 0

    def check() -> None:
        assert int(dut.o_empty.value) == int(not words), cycle
        assert int(dut.o_full.value) == int(len(words) == DEPTH), cycle
        # The asynchronous read port is unspecified when empty.
        if words:
            assert int(dut.o_read_data.value) == words[0], (cycle, len(words))

    async def step(
        *, push: bool = False, pop: bool = False, reset: bool = False
    ) -> None:
        nonlocal cycle, sequence
        await FallingEdge(dut.i_clk)
        # An odd stride gives every sequence number a distinct 32-bit payload.
        data = (0x12345678 + sequence * 0x9E3779B1) & 0xFFFFFFFF
        dut.i_rst.value = int(reset)
        dut.i_write_enable.value = int(push)
        dut.i_read_enable.value = int(pop)
        dut.i_write_data.value = data
        await ReadOnly()
        check()
        await RisingEdge(dut.i_clk)
        cycle += 1
        if reset:
            words.clear()
        else:
            if pop and words:
                words.popleft()
            if push:
                assert len(words) < DEPTH
                words.append(data)
                sequence += 1
        await ReadOnly()
        check()

    dut.i_rst.value = 1
    dut.i_read_enable.value = 0
    dut.i_write_enable.value = 0
    dut.i_write_data.value = 0
    Clock(dut.i_clk, 2, unit="ns").start()
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    check()

    await step(pop=True)
    await step(push=True, pop=True)  # Empty pop cannot consume the new word.
    for _ in range(DEPTH - 1):
        await step(push=True)
    await step()
    # At full occupancy the two pointers name the same word. Observe the
    # old head before each replacement and eventually read back every write.
    for _ in range(DEPTH + 1):
        await step(push=True, pop=True)
    for _ in range(DEPTH):
        await step(pop=True)
    await step(pop=True)

    for _ in range(DEPTH):
        await step(push=True)
    await step(reset=True, push=True, pop=True)
    await step(push=True)
    await step()
    await step(pop=True)
