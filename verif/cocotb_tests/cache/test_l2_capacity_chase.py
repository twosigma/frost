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

"""Observe DDR read traffic in the program's timed pointer walks.

The fence orders setup stores before validation. The 8 KiB ring and
table use at most two ways per set. The DDR image can add one more,
so the four-way 32 KiB L2 can retain the entire ring.
"""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program

WS_BASE = 0x8100_0000
HOPS = (128, 2048)


def _pointer_load(insn: int, bits: int) -> tuple[int, int] | None:
    """Return (base, destination) for ld rd, 0(rs1) or its compressed form."""
    if bits == 16 and insn & 0xFC63 == 0x6000:
        return 8 + ((insn >> 7) & 7), 8 + ((insn >> 2) & 7)
    if bits == 32 and insn & 0xFFF0707F == 0x3003:
        return (insn >> 15) & 31, (insn >> 7) & 31
    return None


@cocotb.test()
async def capacity_transition(dut: Any) -> None:
    """Count retired pointer loads and ring DDR reads for both walks on each boot."""
    cpu = dut.cpu_and_memory_subsystem.cpu
    core = cpu.hart.cpu_inst
    start, end = program._load_symbol_ranges(["walk"], "l2_capacity_chase")["walk"]
    code = program._load_symbol_machine_code("walk", "l2_capacity_chase")
    load_pcs = {pc: regs for pc, insn in code.items() if (regs := _pointer_load(*insn))}
    assert load_pcs, "no dependent pointer load in walk"
    boots: list[list[int]] = []

    async def monitor() -> None:
        active = False
        in_reset = False
        loads = reads = 0
        pointer_reg = 10
        while True:
            await FallingEdge(dut.i_clk)
            if not int(dut.i_rst_n.value):
                assert not active, "reset during timed walk"
                in_reset = True
                continue
            if in_reset:
                boots.append([])
                in_reset = False
            if not boots:
                continue
            windows = boots[-1]
            retired = [
                int(pc.value)
                for valid, pc in (
                    (core.dbg_commit_valid, core.dbg_commit_pc),
                    (core.dbg_commit_2_valid, core.dbg_commit_2_pc),
                )
                if int(valid.value)
            ]
            if any(start <= pc < end for pc in retired) and not active:
                assert len(windows) < len(HOPS), "extra timed walk"
                active = True
                loads = reads = 0
                pointer_reg = 10  # walk's first argument (a0)
            if not active:
                continue
            hops = HOPS[len(windows)]
            for pc in retired:
                if pc in load_pcs:
                    base, dest = load_pcs[pc]
                    assert base == pointer_reg and dest, f"broken load chain at {pc:#x}"
                    pointer_reg = dest
                    loads += 1
            if int(cpu.o_axi_arvalid.value) and int(cpu.i_axi_arready.value):
                addr = int(cpu.o_axi_araddr.value)
                reads += WS_BASE <= addr < WS_BASE + hops * 64
            if retired and not start <= retired[-1] < end:
                assert loads == hops, (
                    f"timed walk retired {loads} of {hops} pointer loads"
                )
                windows.append(reads)
                active = False

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
        assert len(boots) == program.NUM_RUNS > 0, boots
        for windows in boots:
            assert len(windows) == len(HOPS), boots
            small, large = windows
            assert small == 0, f"warmed 8 KiB ring missed a 32 KiB L2: {small} reads"
            assert large >= 256, (
                f"128 KiB ring did not exceed L2 capacity: {large} reads"
            )
        cocotb.log.info("Timed ring DDR reads, 8/128 KiB per boot: %s", boots)
    finally:
        task.cancel()
