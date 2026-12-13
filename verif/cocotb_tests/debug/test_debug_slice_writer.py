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

"""Exercise the debug slice writer with the registered data BRAM port."""

from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer


@cocotb.test()
async def mirror_loader_row_restart(dut: Any) -> None:
    """Interrupt each mirror phase and check which row gets copied."""
    dut.i_rst.value = dut.i_rst_div4.value = 1
    dut.i_req_valid.value = dut.i_port_busy.value = 0
    dut.i_req_mirror.value = 1
    dut.i_req_data.value = dut.i_dmem_rd_data.value = 0
    dut.i_req_word_addr.value = 0
    Clock(dut.i_clk, 2, unit="ns").start()
    Clock(dut.i_clk_div4, 8, unit="ns").start()
    await ClockCycles(dut.i_clk_div4, 5)
    await FallingEdge(dut.i_clk_div4)
    dut.i_rst.value = dut.i_rst_div4.value = 0

    rows = (0x01234567_89ABCDEF, 0xBAD0C0DE_DEADBEEF)
    for phase, length, half in product(range(3), (1, 4), range(2)):
        addr = 0x100 + 4 * half
        await FallingEdge(dut.i_clk)
        assert dut.o_all_done.value and dut.o_req_ready.value
        dut.i_req_word_addr.value = addr >> 2
        dut.i_req_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_req_valid.value = 0
        assert not dut.o_all_done.value

        writes = []
        stalled = 0
        for _ in range(20):
            await FallingEdge(dut.i_clk_div4)
            # Only count Idle with the mirror request at the FIFO head.
            at_phase = dut.fifo_out_valid.value and int(dut.state_q.value) == phase
            busy = stalled < length and (stalled > 0 or at_phase)
            dut.i_port_busy.value = int(busy)
            stalled += int(busy)
            await Timer(1, unit="ns")
            port = int(dut.o_port_a_byte_addr.value)
            assert not dut.o_dmem_we.value
            if dut.o_imem_we.value:
                assert not busy
                writes.append((port, int(dut.o_port_a_data.value)))
            # tdp_bram_dc_byte_en registers the muxed address's row on
            # this edge. The loader selects the other row with writes off.
            selected = 0x108 if busy else port
            await RisingEdge(dut.i_clk_div4)
            await Timer(1, unit="ns")
            dut.i_dmem_rd_data.value = rows[(selected >> 3) & 1]
        assert stalled == length and dut.o_all_done.value, (phase, length, half)
        assert writes == [(addr, (rows[0] >> (32 * half)) & 0xFFFFFFFF)], (
            phase,
            length,
            half,
            writes,
        )
        cocotb.log.info(
            "phase=%d busy=%d half=%d wrote=%08x", phase, length, half, writes[0][1]
        )
