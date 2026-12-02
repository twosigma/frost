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

"""Keep the served virtual tag with the physical pair during translation refresh."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, Timer

from cocotb_tests.predecode.test_fetch_provider import (
    DDR_BASE,
    TIMEOUT,
    _check_window,
    _drive_pc,
    _line_slave,
    _setup,
    _wait_window,
)


@cocotb.test()
@cocotb.parametrize(target_offset=[4, 8])
async def unresolved_after_accept(dut: Any, target_offset: int) -> None:
    """Keep request identity when acceptance steers during invalid translation.

    The next translation must publish bytes under its own virtual tag, even
    without a later redirect or invalidate. Include equal word parity so a
    parity-only identity check cannot hide an entire wrong word address.
    """
    await _setup(dut)
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=5, log=requests))
    old_pc = DDR_BASE + 0x1000
    target = DDR_BASE + 0x2000 + target_offset
    _drive_pc(dut, old_pc)
    await _wait_window(dut, old_pc)

    # A saved F1 request can accept the resident window after the live IMMU
    # result becomes invalid. Acceptance refreshes the physical valid bit.
    dut.i_pa_valid.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.accepted_prev_q.value) == 1
    assert not int(dut.o_instr_valid.value)
    _drive_pc(dut, target)
    await Timer(1, unit="ns")
    assert not int(dut.retarget_now.value)
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_instr_valid.value)

    # Translation resolves before any fence or redirect can repair identity.
    dut.i_pa_valid.value = 1
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        if int(dut.o_instr_valid.value):
            served = int(dut.o_served_word.value) << 2
            dut._log.info(
                "published tag=%#x target=%#x bytes=%016x",
                served,
                target,
                int(dut.o_instr.value),
            )
            _check_window(dut, served)
            assert served == target
            return
    raise AssertionError("resolved target never published")
