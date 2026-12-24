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

"""Check that a rewritten program-buffer word does not follow an old BTB entry.

The program buffer is code at fixed addresses that the debugger rewrites
between commands, with no FENCE.I. A taken BTB entry left by a branch in one
command's buffer must not redirect the instruction that replaces it: that
instruction is not control flow, so nothing would correct the redirect.

PD must also see no backing-BTB or indirect-target hit in Debug Mode.
"""

from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import ClockCycles, Event, FallingEdge, RisingEdge

from cocotb_tests.debug.jtag_dtm import DM_PROGBUF0, DebugModule, addi
from cocotb_tests.debug.test_debug_progbuf import (
    PROGBUF_END,
    PROGBUF_PC,
    _halted_debugger,
    _trace_commands,
)
from cocotb_tests.test_real_program import takes_last_edge
from encoders.instruction_encode import enc_i_jalr

# Runs of the branch program: enough to train the BTB entry taken.
TRAIN_RUNS = 4
# Runs of the indirect-jump program: enough to repeat the path history that the
# shortest indirect-target table reads.
JUMP_RUNS = 12
SCRATCH = 5  # t0
JUMP_BASE = 6  # t1


def beq(rs1: int, rs2: int, offset: int) -> int:
    """Encode ``beq rs1, rs2, offset``."""
    imm = offset & 0x1FFF
    return (
        ((imm >> 12) & 1) << 31
        | ((imm >> 5) & 0x3F) << 25
        | (rs2 << 20)
        | (rs1 << 15)
        | ((imm >> 1) & 0xF) << 8
        | ((imm >> 11) & 1) << 7
        | 0x63
    )


async def _count_masked_hits(dut: Any, masked: dict[str, int]) -> None:
    """Check PD's jump-prediction hits in Debug Mode and count those IF made."""
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    while True:
        await FallingEdge(dut.i_clk)
        if not int(cpu.csr_debug_mode.value):
            continue
        assert not int(cpu.pd_stage_inst.i_backing_hit.value)
        assert not int(cpu.pd_stage_inst.i_itt_hit.value)
        masked["backing"] += int(cpu.if_stage_inst.o_backing_hit.value) != 0
        masked["indirect"] += int(cpu.if_stage_inst.o_itt_hit.value) != 0


async def _stalled_rewrite(
    dut: Any, dm: DebugModule, old: list[int], new: list[int]
) -> None:
    """Delay the second line of the old program across the next GO."""
    soc = dut.cpu_and_memory_subsystem.soc
    module = soc.u_debug_module
    hart = dut.cpu_and_memory_subsystem.cpu.hart
    line = PROGBUF_PC + 3 * 4
    fill_held = Event()
    replacement_go = Event()

    async def hold_prefetch() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if (
                int(soc.local_resp_valid.value)
                and int(soc.local_read_instruction_q.value)
                and int(soc.mmio_load_addr.value) == line
            ):
                break
        assert int(soc.local_resp_data.value) & 0xFFFFFFFF == old[3]
        ready = soc.bus_slave.o_local_resp_ready
        assert int(ready.value)
        try:
            ready.value = Force(0)
            fill_held.set()
            await replacement_go.wait()
            await RisingEdge(hart.debug_fetch_invalidate)
            await ClockCycles(dut.i_clk, 4)
            await FallingEdge(dut.i_clk)
            assert int(soc.local_resp_valid.value)
            assert int(soc.local_resp_data.value) & 0xFFFFFFFF == old[3]
        finally:
            ready.value = Release()
        await RisingEdge(dut.i_clk)
        assert int(ready.value)

    async def accept_on_rewrite() -> None:
        ready = soc.u_slice_writer.o_req_ready
        try:
            ready.value = Force(0)
            # The first write queues the old word. Release on the replacement.
            await RisingEdge(module.dmi_write)
            await RisingEdge(module.dmi_write)
            await FallingEdge(dut.i_clk)
            assert int(module.i_dmi_req_addr.value) == DM_PROGBUF0 + 3
        finally:
            ready.value = Release()
        for word in (old[3], new[3]):
            await RisingEdge(dut.i_clk)
            assert int(module.sync_fire.value)
            assert int(soc.dm_slice_word_addr.value) * 4 == line
            assert int(soc.dm_slice_data.value) == word
            assert int(module.dmi_write.value) == (word == old[3])

    runs: list[list[tuple[int, int]]] = []
    # A transfer-only command runs in the first line and prefetches the second.
    fill = cocotb.start_soon(hold_prefetch())
    try:
        assert await dm.read_gpr(SCRATCH) == 8
        assert fill_held.is_set(), "old branch line was not prefetched"
        assert int(soc.local_resp_valid.value)
        overlap = cocotb.start_soon(accept_on_rewrite())
        try:
            await dm.dtm.write(DM_PROGBUF0 + 3, old[3])
            assert int(soc.slice_req_valid.value) and not int(module.sync_fire.value)
            await dm.dtm.write(DM_PROGBUF0 + 3, new[3])
            assert overlap.done(), "rewrite missed the acceptance cycle"
        finally:
            overlap.cancel()
        for index in (1, 5):
            await dm.dtm.write(DM_PROGBUF0 + index, new[index])

        trace = cocotb.start_soon(_trace_commands(dut, runs))
        try:
            replacement_go.set()
            await dm.command(
                dm.access_register(0, write=False, transfer=False, postexec=True)
            )
        finally:
            trace.cancel()
        assert fill.done() and len(runs) == 1
    finally:
        fill.cancel()
    pcs = [pc for pc, _ in runs[0] if PROGBUF_PC <= pc < PROGBUF_END]
    assert pcs == [PROGBUF_PC + 4 * i for i in range(8)], pcs
    assert await dm.read_gpr(SCRATCH) == 127
    cocotb.log.info(
        "Held old fill at %#x past GO, t0 went from 8 to 127, PCs %s",
        line,
        [hex(pc) for pc in pcs],
    )


@cocotb.test()
@takes_last_edge
async def test_debug_progbuf_btb(dut: Any) -> None:
    """Rewrite taken branches with and without delay at the two BRAM ports."""
    dm = await _halted_debugger(dut)
    masked = {"backing": 0, "indirect": 0}
    hits = cocotb.start_soon(_count_masked_hits(dut, masked))

    # Always-taken beqs at words 1, 3 and 5 skip words 2, 4 and 6: t0 = 8.
    # The program buffer starts in the upper word of an 8-byte fetch window,
    # so these words start windows, and each branch is predicted by the lookup
    # at its own address.
    branch_program = [
        addi(SCRATCH, 0, 0),
        beq(0, 0, 8),
        addi(SCRATCH, SCRATCH, 1),
        beq(0, 0, 8),
        addi(SCRATCH, SCRATCH, 2),
        beq(0, 0, 8),
        addi(SCRATCH, SCRATCH, 4),
        addi(SCRATCH, SCRATCH, 8),
    ]
    for run in range(TRAIN_RUNS):
        await dm.exec_progbuf(branch_program)
        got = await dm.read_gpr(SCRATCH)
        assert got == 8, f"branch program run {run}: t0 = {got}, want 8"

    # The same buffer with each beq rewritten as an addi: t0 = 127. A word
    # that follows its old beq's entry skips the next word, which clears
    # bit 0, 1 or 2 of the sum.
    rewritten_program = list(branch_program)
    rewritten_program[1] = addi(SCRATCH, SCRATCH, 16)
    rewritten_program[3] = addi(SCRATCH, SCRATCH, 32)
    rewritten_program[5] = addi(SCRATCH, SCRATCH, 64)
    await dm.exec_progbuf(rewritten_program)
    got = await dm.read_gpr(SCRATCH)
    assert got == 127, f"rewritten program: t0 = {got}, want 127" + (
        " (an old beq's BTB entry redirected its addi)" if got < 127 else ""
    )
    for _ in range(TRAIN_RUNS):
        await dm.exec_progbuf(branch_program)
    await _stalled_rewrite(dut, dm, branch_program, rewritten_program)

    # An indirect jump over word 3: t0 = 8. The indirect-target predictor learns
    # it in Debug Mode, so IF offers PD a hit that must not get there.
    jump_program = [
        addi(SCRATCH, 0, 0),
        0x0000_0017 | JUMP_BASE << 7,  # auipc t1, 0
        enc_i_jalr(12, JUMP_BASE, 0),
        addi(SCRATCH, SCRATCH, 4),
        addi(SCRATCH, SCRATCH, 8),
    ]
    for run in range(JUMP_RUNS):
        await dm.exec_progbuf(jump_program)
        got = await dm.read_gpr(SCRATCH)
        assert got == 8, f"indirect-jump program run {run}: t0 = {got}, want 8"
    await ClockCycles(dut.i_clk, 10)
    assert not hits.done()
    hits.cancel()
    cocotb.log.info("Hits kept from PD in Debug Mode: %s", masked)
    assert masked["indirect"], "no indirect-target hit was offered in Debug Mode"
