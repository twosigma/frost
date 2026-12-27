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

"""Check that fetch answers every window launched across a BRAM/DDR page end."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program

# The last word of each tail page. The window's other word is on the head page,
# in the other memory tier, so the window has a split owner.
PAGE_ENDS = {0x4000_0FFC: "BRAM to DDR", 0x4000_2FFC: "DDR to BRAM"}
# Well above a page walk and a line fill for each word of the refetched window.
ANSWER_CYCLES = 4096


@cocotb.test()
async def split_fetch_stall(dut: Any) -> None:
    """Every split window that F0 launches must retire or be fetched again.

    A full queue stops F0 while both replies wait. When it drains, F0 launches
    the window, and PC moves to the head page before the window can retire.
    """
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    stage = hart.cpu_inst.if_stage_inst
    answered = dict.fromkeys(PAGE_ENDS, 0)
    bypasses = 0
    owed: tuple[int, int] | None = None

    async def monitor() -> None:
        nonlocal bypasses, owed
        cycle = 0
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            if int(hart.i_rst.value):
                owed = None
                continue
            accept = int(stage.f1_accept.value)
            # Only the registered owner's reply retires F1 without this valid.
            if accept and not int(stage.i_instr_valid.value):
                bypasses += 1
            if owed is not None:
                pc, launched = owed
                if accept or int(stage.f1_resteer.value):
                    answered[pc] += 1
                    owed = None
                elif int(stage.any_redirect.value):
                    owed = None
                else:
                    assert cycle - launched < ANSWER_CYCLES, (
                        f"fetch stopped: the split window {pc:#x} launched at cycle "
                        f"{launched} has no reply after {ANSWER_CYCLES} cycles"
                    )
            if int(stage.f0_launch.value) and int(hart.fetch_split_hint.value):
                assert owed is None, (
                    f"cycle {cycle}: new split launch while split window "
                    f"{owed[0]:#x} from cycle {owed[1]} is still owed"
                )
                owed = (int(hart.program_counter.value) & ~3, cycle)
                assert owed[0] in PAGE_ENDS, f"unexpected split at {owed[0]:#x}"

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
    finally:
        task.cancel()

    assert owed is None, (
        f"program ended with split window {owed[0]:#x} from cycle {owed[1]} unanswered"
    )
    cocotb.log.info("%d bypass retirements", bypasses)
    for pc, direction in PAGE_ENDS.items():
        cocotb.log.info("%s: %d split windows answered", direction, answered[pc])
        assert answered[pc], (
            f"{direction}: the full queue never released a split window"
        )
    assert bypasses, "no window retired after the live selection left its owner"
