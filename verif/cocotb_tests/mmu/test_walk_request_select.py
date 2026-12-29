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


"""Instruction and data walk arbitration at the shared translation port."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.clock_start import start_clock_low


@cocotb.test()
async def test_data_walk_train(dut: Any) -> None:
    """Verify D priority on back-to-back D requests and I handover after one idle D gap."""
    start_clock_low(dut, 10)
    dut.i_invalidate.value = 0
    dut.i_i_valid.value = dut.i_d_valid.value = 0
    dut.i_d_hold.value = dut.i_ready.value = 1
    dut.i_i_vpn.value = 0x1234
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    dut.i_i_valid.value = dut.i_d_valid.value = 1
    for vpn in range(2048):
        dut.i_d_vpn.value = vpn
        await ReadOnly()
        assert dut.o_d_ready.value and dut.o_valid.value and int(dut.o_vpn.value) == vpn
        assert not dut.o_i_ready.value and not dut.o_owner_i.value
        await FallingEdge(dut.i_clk)
    dut.i_d_valid.value = 0
    await ReadOnly()
    assert not dut.o_i_ready.value and not dut.o_valid.value
    await FallingEdge(dut.i_clk)
    dut.i_d_valid.value = 1
    for cycle in range(4):
        dut.i_ready.value = int(cycle == 3)
        await ReadOnly()
        assert dut.o_valid.value and int(dut.o_vpn.value) == 0x1234
        assert bool(dut.o_i_ready.value) == (cycle == 3) and not dut.o_d_ready.value
        await FallingEdge(dut.i_clk)
    assert dut.o_owner_i.value
    dut._log.info("Instruction walk acquired port after 2048 D walks and 1 idle gap")


@cocotb.test()
async def test_invalidate_clears_owner_and_priority(dut: Any) -> None:
    """After both requests withdraw during invalidation, the owner clears and data wins the next contention."""
    start_clock_low(dut, 10)
    dut.i_invalidate.value = 0
    dut.i_d_hold.value = 0
    dut.i_d_valid.value = 0
    dut.i_i_valid.value = 0
    dut.i_ready.value = 1
    dut.i_d_vpn.value = 0x2222
    dut.i_i_vpn.value = 0x1111
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # Accept an instruction walk so o_owner_i asserts.
    dut.i_i_valid.value = 1
    await ReadOnly()
    assert dut.o_i_ready.value and dut.o_valid.value and int(dut.o_vpn.value) == 0x1111
    await FallingEdge(dut.i_clk)
    assert dut.o_owner_i.value

    # Hold D without requesting so I is refused by the registered select,
    # arming sticky I priority on the next edge.
    dut.i_d_hold.value = 1
    dut.i_d_valid.value = 0
    dut.i_i_valid.value = 1
    dut.i_ready.value = 1
    await FallingEdge(dut.i_clk)

    # Withdraw both requests while asserting i_invalidate with i_ready low.
    dut.i_d_valid.value = 0
    dut.i_i_valid.value = 0
    dut.i_ready.value = 0
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    assert not dut.o_owner_i.value, "i_invalidate left o_owner_i set"

    # Drop i_invalidate, re-present both requests, and raise i_ready: D wins.
    dut.i_invalidate.value = 0
    dut.i_d_valid.value = 1
    dut.i_i_valid.value = 1
    dut.i_ready.value = 1
    await ReadOnly()
    assert dut.o_d_ready.value and not dut.o_i_ready.value
    assert dut.o_valid.value and int(dut.o_vpn.value) == 0x2222
