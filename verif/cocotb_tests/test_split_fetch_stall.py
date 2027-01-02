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
    """Every split F0 launch must be answered by its own F1 window.

    A full queue stops F0 while both replies wait. When it drains, F0 launches
    the window, and PC moves to the head page before the window can retire. A fence must also suppress both
    live delivery and the single-owner bypass in its own cycle.
    """
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    stage = hart.cpu_inst.if_stage_inst
    accepted = dict.fromkeys(PAGE_ENDS, 0)
    refetched = dict.fromkeys(PAGE_ENDS, 0)
    single_owner_bypasses = 0
    fence_flushes = 0
    owed: tuple[int, int] | None = None
    refetch_pc: int | None = None

    async def monitor() -> None:
        nonlocal single_owner_bypasses, fence_flushes, owed, refetch_pc
        cycle = 0
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            if int(hart.i_rst.value):
                owed = None
                refetch_pc = None
                continue
            if int(hart.cpu_inst.o_fence_i_flush.value):
                fence_flushes += 1
                assert not int(stage.i_instr_valid.value), (
                    f"cycle {cycle}: live response survived a fence"
                )
                assert not int(hart.instruction_f1_bypass.value), (
                    f"cycle {cycle}: owed response survived a fence"
                )
            live_pc = int(hart.program_counter.value)
            if refetch_pc is not None:
                assert live_pc == refetch_pc, (
                    f"split window {refetch_pc:#x} was refetched at {live_pc:#x}"
                )
                refetched[refetch_pc & ~3] += 1
                refetch_pc = None
            accept = int(stage.f1_accept.value)
            # frost_hart asserts that a bypass uses one registered provider.
            if accept and not int(stage.i_instr_valid.value):
                single_owner_bypasses += 1
            if owed is not None:
                pc, launched = owed
                if accept or int(stage.f1_resteer.value):
                    owner = int(stage.f1_win_pc.value)
                    assert owner == pc, (
                        f"split window {pc:#x} was answered by a different F1 owner {owner:#x}"
                    )
                    if accept:
                        accepted[pc & ~3] += 1
                    else:
                        # Without an accept, the resteer retries the saved PC.
                        # Check the next registered fetch address at the interface.
                        refetch_pc = pc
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
                owed = (live_pc, cycle)
                assert (owed[0] & ~3) in PAGE_ENDS, f"unexpected split at {owed[0]:#x}"

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
    finally:
        task.cancel()

    assert fence_flushes, "program did not exercise a fetch fence"
    assert owed is None, f"program ended with an unanswered split launch {owed}"
    assert refetch_pc is None, "program ended before the last split refetch"
    cocotb.log.info("%d single-owner bypass retirements", single_owner_bypasses)
    for pc, direction in PAGE_ENDS.items():
        cocotb.log.info(
            "%s: %d split windows accepted, %d refetched",
            direction,
            accepted[pc],
            refetched[pc],
        )
        assert accepted[pc] or refetched[pc], (
            f"{direction}: the full queue never released a split window"
        )
    assert single_owner_bypasses, (
        "no single-owner window retired after live selection left its owner"
    )
