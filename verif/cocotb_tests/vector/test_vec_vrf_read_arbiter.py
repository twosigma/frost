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


"""Vector read port 4 at the synchronous capture boundary."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge


@cocotb.test()
async def test_gather_under_head_and_offhead_demand(dut: Any) -> None:
    """Check priority under artificial continuous refill, then drain both readers."""
    dut.i_rst.value = 1
    dut.i_request.value = 0
    dut.i_read.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    dut.i_request.value = 7
    await FallingEdge(dut.i_clk)
    for cycle in range(2048):
        assert int(dut.o_grant.value) == 4, cycle
        dut.i_read.value = 4 if cycle % 2 == 0 else 0
        # Drop gather with its final read. Its data still occupies one clock.
        if cycle == 2046:
            dut.i_request.value = 3
        await FallingEdge(dut.i_clk)
    assert int(dut.o_grant.value) == 2
    dut.i_request.value = 1
    await FallingEdge(dut.i_clk)
    assert int(dut.o_grant.value) == 1
    dut.i_request.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.o_grant.value) == 0

    # A new gather request cannot steal data from either lower-priority owner.
    for owner in (1, 2):
        dut.i_request.value = owner
        await FallingEdge(dut.i_clk)
        assert int(dut.o_grant.value) == owner

        dut.i_request.value = 4
        dut.i_read.value = owner
        await FallingEdge(dut.i_clk)
        assert int(dut.o_grant.value) == owner

        dut.i_read.value = 0
        await FallingEdge(dut.i_clk)
        assert int(dut.o_grant.value) == 4
