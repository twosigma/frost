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

"""Common wrap and full-to-empty checks for the two dual-clock FIFOs."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge
from cocotb_tests.boundary import Bins, payloads


async def check_wrap(dut: Any, depth: int) -> None:
    """Fill to the configured capacity, hold both ends and drain in order."""
    width = len(dut.i_data)
    full = (1 << width) - 1
    sign = 1 << (width - 1)
    endpoints = [0, full, sign, full ^ sign, full // 3, full // 3, sign]
    bins = Bins(
        dut._name, ((phase, i) for phase in range(len(endpoints)) for i in range(depth))
    )
    words = payloads(width, bins.rng)
    assert len(words) + 4 <= depth

    async def push(word: int) -> None:
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 1
        dut.i_data.value = word
        for _ in range(128):
            await RisingEdge(dut.i_clk)
            if dut.o_ready.value:
                return
        raise AssertionError("FIFO refused a word below capacity")

    # Lose a full queue at reset. Its first word differs from the next
    # generation. Only the post-reset words count as checked transfers.
    for i in range(depth):
        await push(full if not i else words[i % len(words)])
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0
    assert not dut.o_ready.value and dut.o_valid.value
    dut.i_rst.value = dut.o_rst.value = 1
    for _ in range(8):
        await RisingEdge(dut.o_clk)
    await FallingEdge(dut.o_clk)
    dut.i_rst.value = dut.o_rst.value = 0
    for _ in range(8):
        await FallingEdge(dut.o_clk)
        assert not dut.o_valid.value
    assert dut.o_ready.value
    cocotb.log.info("reset discarded %d accepted words", depth)

    for phase, head in enumerate(endpoints):
        # In these builds RAM capacity plus output buffering equals depth.
        # Thus each full batch starts at address zero, including pointer wrap.
        tail = endpoints[(phase + 1) % len(endpoints)]
        expected = [head, head ^ sign] + words
        expected += [
            bins.rng.getrandbits(width) for _ in range(depth - len(expected) - 2)
        ]
        expected.extend([tail ^ sign, tail])
        for i, word in enumerate(expected):
            await push(word)
            bins.accept((phase, i))
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        for _ in range(5):
            await RisingEdge(dut.o_clk)
            assert not dut.o_ready.value and dut.o_valid.value
            assert int(dut.o_data.value) == head
        for i, word in enumerate(expected):
            await FallingEdge(dut.o_clk)
            dut.i_ready.value = 0
            for _ in range(8):
                if dut.o_valid.value:
                    break
                await FallingEdge(dut.o_clk)
            assert dut.o_valid.value, (phase, i)
            if i in (1, depth - 1):
                for _ in range(3):
                    await RisingEdge(dut.o_clk)
                    assert dut.o_valid.value and int(dut.o_data.value) == word
                await FallingEdge(dut.o_clk)
            dut.i_ready.value = 1
            await RisingEdge(dut.o_clk)
            assert dut.o_valid.value
            bins.check((phase, i), int(dut.o_data.value), word)
        await FallingEdge(dut.o_clk)
        dut.i_ready.value = 0
        for _ in range(8):
            await FallingEdge(dut.o_clk)
            assert not dut.o_valid.value
    bins.report()
