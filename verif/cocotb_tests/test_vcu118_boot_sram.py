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

"""Check serialized boot ROM SRAM writes with and without the CPU clock crossing."""

from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from cocotb_tests.test_real_program import takes_last_edge
from cocotb_tests.test_vcu118_boot_chain import (
    ASYNC_CPU,
    PROGRAMMING_PHASES,
    SCALAR,
    SHARED_RESET_RELEASE_PHASES,
    STALL,
    Programming,
    ProgrammingPhases,
    check_programming_phases,
    start_flash,
)
from cocotb_tests.vcu118_flash import SpiNor, build_image

SOC_PERIOD_PS = round(1e12 / SCALAR)
RESET_RELEASE_PHASES = (3,) if ASYNC_CPU else SHARED_RESET_RELEASE_PHASES


@cocotb.test(
    timeout_time=len(RESET_RELEASE_PHASES) * (STALL + 32) * SOC_PERIOD_PS,
    timeout_unit="ps",
)
@takes_last_edge
async def bootrom_sram_writes(dut: Any) -> None:
    """Watch both BRAM ports in the SoC domain with the loader idle throughout."""
    image = build_image(signature=True)
    phases: ProgrammingPhases = (set(), set())
    for boot, phase in enumerate(RESET_RELEASE_PHASES):
        nor = SpiNor(dut, image, SOC_PERIOD_PS)
        async with start_flash(
            dut,
            nor,
            reload_images=False,
            reset_release_phase=phase,
            clocks_running=boot > 0,
        ):
            prog = Programming(dut, image.payloads[0], phase_coverage=phases)
            # Both SRAM clocks stay in the SoC domain even with an independent CPU.
            for cycle in range(1, STALL + 1):
                await RisingEdge(dut.i_clk)
                prog.sample(cycle)
                if prog.done:
                    break
            assert prog.done, "ROM did not finish programming SRAM"
        if all(seen == PROGRAMMING_PHASES for seen in phases):
            break
    check_programming_phases(phases)
