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

"""Check all SFENCE filter entries through the asynchronous head read port."""

from random import Random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from .reorder_buffer_model import REORDER_BUFFER_DEPTH


@cocotb.test()
async def test_operand_lifetimes(dut: Any) -> None:
    """Score late captures, allocation priority on both ports and untouched rows."""
    rng = Random(0x5FECE)
    Clock(dut.i_clk, 10, unit="ns").start(start_high=False)
    ready: dict[int, int] = {}
    assert len(dut.i_cap_data) == 38
    assert 1 << len(dut.i_head_idx) == REORDER_BUFFER_DEPTH

    async def cycle(
        alloc: tuple[int, ...] = (),
        capture: int | None = None,
        *,
        live: bool = True,
        reset: bool = False,
    ) -> None:
        data = rng.getrandbits(38)
        dut.i_rst_n.value = int(not reset)
        dut.i_alloc_valid.value = int(bool(alloc))
        dut.i_alloc_tag.value = alloc[0] if alloc else 0
        dut.i_alloc_valid_2.value = int(len(alloc) == 2)
        dut.i_alloc_tag_2.value = alloc[1] if len(alloc) == 2 else 1
        dut.i_cap_valid.value = int(capture is not None)
        dut.i_cap_live.value = int(live)
        dut.i_cap_tag.value = capture if capture is not None else 0
        dut.i_cap_data.value = data
        # A randomized clock can fall at startup before reset has been sampled.
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)

        if reset:
            ready.clear()
        else:
            for tag in alloc:
                ready.pop(tag, None)
            if capture is not None and live and capture not in alloc:
                ready[capture] = data

        for head in range(REORDER_BUFFER_DEPTH):
            dut.i_head_idx.value = head
            await Timer(1, unit="ps")
            context = f"{head=}, {alloc=}, {capture=}, {live=}, {reset=}"
            assert int(dut.o_head_ready.value) == (head in ready), context
            if head in ready:
                assert int(dut.o_head_data.value) == ready[head], context

    await cycle(reset=True)
    for tag in range(REORDER_BUFFER_DEPTH):
        await cycle(capture=tag)
    await cycle()
    for first in range(REORDER_BUFFER_DEPTH):
        second = (first + 1) % REORDER_BUFFER_DEPTH
        await cycle((first, second), capture=second if first % 2 else first)
        await cycle(capture=first, live=False)
        await cycle(capture=second)
        await cycle((first,), capture=second, live=False)
        await cycle(capture=first)
        # Two new occupants must not suppress an older, unrelated issue.
        await cycle((first, second), capture=(first - 1) % REORDER_BUFFER_DEPTH)
        await cycle(capture=second)
        await cycle(capture=first)
    await cycle(reset=True, capture=0)
    await cycle()
