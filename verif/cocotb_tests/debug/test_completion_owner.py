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

"""Drop real RS admissions to check completion ownership around single stepping.

Both registry probes must fail in the RTL ownership assertion. The first
loses an instruction in Debug Mode; the second loses the instruction being
stepped, before the completed-step drain can legally discard younger work.
"""

import os
from typing import Any

import cocotb
from cocotb.handle import Force
from cocotb.triggers import ClockCycles, FallingEdge

from cocotb_tests.debug.jtag_dtm import DebugModule, Dtm, JtagDriver, addi
from cocotb_tests.debug.test_debug import _reset
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    cpu_clock,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
)


async def _drop_dispatch(dut: Any, phase: str) -> None:
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    if phase == "step":
        for _ in range(10000):
            await FallingEdge(cpu_clock(dut))
            if not int(cpu.csr_debug_mode.value):
                break
        else:
            raise AssertionError("DRET did not leave Debug Mode")
        assert int(cpu.step_armed_q.value), "the step must be armed"
    else:
        await FallingEdge(cpu_clock(dut))
        assert int(cpu.csr_debug_mode.value), "the hart must be in Debug Mode"
    assert not int(cpu.step_done_q.value), "the step must not have completed"
    cocotb.log.info("COMPLETION DROP %s: suppressing both INT RS admissions", phase)
    cpu.u_tomasulo.int_rs_dispatch_valid.value = Force(0)
    cpu.u_tomasulo.int_rs_dispatch_valid_2.value = Force(0)


@cocotb.test()
@takes_last_edge
async def completion_owner_drop(dut: Any) -> None:
    """Lose a real instruction while a completion is still required."""
    phase = os.environ["FROST_TEST_COMPLETION_DROP"]
    assert phase in ("debug", "step")
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=0), cocotb.log)
    await dm.activate()
    await dm.halt()
    if phase == "debug":
        await _drop_dispatch(dut, phase)
        await dm.exec_progbuf([addi(5, 0, 1)])
    else:
        # A plain ALU instruction needs an RS completion in either memory tier.
        pc = 0x1E000
        await dm.write_mem(pc, 8, addi(5, 0, 1) | (addi(6, 0, 2) << 32))
        await dm.fence_i()
        await dm.write_dpc(pc)
        await dm.set_step(True)
        drop = cocotb.start_soon(_drop_dispatch(dut, phase))
        await dm.resume(wait_halted=True)
        await drop
    await ClockCycles(cpu_clock(dut), 100)
    raise AssertionError("a dropped instruction escaped the ownership assertion")
