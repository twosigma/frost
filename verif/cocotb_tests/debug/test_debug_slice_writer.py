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


"""Check mirror progress under sparse programming-port contention."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly


class MirrorStarvedError(AssertionError):
    """A loader access on each mirror write restarts the preceding read."""


@cocotb.test(expect_error=MirrorStarvedError)
async def test_mirror_under_alternating_loader(dut: Any) -> None:
    """Present the upper dword half and give the writer every other div4 clock."""
    clk = dut.i_clk_div4
    dut.i_rst.value = dut.i_rst_div4.value = 1
    dut.i_req_valid.value = dut.i_port_busy.value = 0
    dut.i_req_mirror.value = 1
    dut.i_req_word_addr.value = 0x101
    dut.i_req_data.value = 0
    dut.i_dmem_rd_data.value = 0xCAFE_BABE_1122_3344
    Clock(dut.i_clk, 2, unit="ns").start()
    Clock(clk, 8, unit="ns").start()
    await ClockCycles(clk, 5)
    await FallingEdge(clk)
    dut.i_rst.value = dut.i_rst_div4.value = 0
    await FallingEdge(dut.i_clk)
    assert dut.o_req_ready.value
    dut.i_req_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_req_valid.value = 0
    assert not dut.o_all_done.value
    for _ in range(16):
        await FallingEdge(clk)
        if int(dut.state_q.value) == 1:  # MirrorRead
            break
    else:
        raise AssertionError("Mirror did not reach the programming port")
    for cycle in range(2048):
        dut.i_port_busy.value = cycle % 2
        await ReadOnly()
        assert not dut.o_dmem_we.value and not dut.o_all_done.value
        assert int(dut.o_port_a_byte_addr.value) == 0x404
        if dut.o_imem_we.value:
            assert cycle % 2 == 0
            return
        assert not dut.fifo_pop.value
        await FallingEdge(clk)
    dut.i_port_busy.value = 0
    for cycle in range(7):
        await ReadOnly()
        assert not dut.o_dmem_we.value
        assert bool(dut.o_imem_we.value) == bool(dut.fifo_pop.value) == (cycle == 1)
        if cycle == 1:
            assert int(dut.o_port_a_data.value) == 0xCAFE_BABE
            assert int(dut.o_port_a_byte_addr.value) == 0x404
        assert int(dut.done_count_q.value) == int(cycle >= 4)
        await FallingEdge(clk)
    assert dut.o_all_done.value
    raise MirrorStarvedError(
        "2049 div4 clocks before write, including 1024 loader accesses"
    )
