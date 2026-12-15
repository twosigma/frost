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


"""Fixed child arbitration as used for walker/I and DMA/prefetch."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.cache.test_line_port_arbiter import BASE_ADDR, _setup


class ChildStarvedError(AssertionError):
    """A group grant always goes to port zero when both children request."""


@cocotb.test(expect_error=ChildStarvedError)
async def test_sparse_parent_grants(dut: Any) -> None:
    """Offer the preferred child only once per round trip, during each opening."""
    await _setup(dut)
    dut.i_up1_req_valid.value = 1
    dut.i_up1_req_addr.value = BASE_ADDR + 32
    dut.i_up1_req_id.value = 7
    dut.i_up0_req_addr.value = BASE_ADDR
    fires = replies = 0
    for cycle in range(2048):
        opening = cycle % 32 == 0
        if opening:
            assert fires == replies
        dut.i_up0_req_valid.value = int(opening)
        dut.i_down_ready_gate.value = int(opening)
        await ReadOnly()
        if dut.o_up1_req_ready.value:
            return
        assert bool(dut.o_up0_req_ready.value) == opening
        fires += int(opening)
        assert not dut.o_up1_resp_valid.value
        replies += int(dut.o_up0_resp_valid.value)
        assert replies <= fires
        await FallingEdge(dut.i_clk)
    assert fires == replies == 64
    dut.i_down_ready_gate.value = 1
    await ReadOnly()
    assert dut.o_up1_req_ready.value
    await FallingEdge(dut.i_clk)
    dut.i_up1_req_valid.value = 0
    received = []
    for _ in range(32):
        if dut.o_up1_resp_valid.value:
            received.append(int(dut.o_up1_resp_id.value))
        await FallingEdge(dut.i_clk)
    assert received == [7]
    raise ChildStarvedError(
        f"2048 cycles, {fires} grants and replies to the preferred child"
    )
