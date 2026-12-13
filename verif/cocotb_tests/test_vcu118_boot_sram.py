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

"""Compare the boot ROM's two SRAM writes with and without the CPU clock crossing."""

from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from cocotb_tests.test_real_program import takes_last_edge
from cocotb_tests.test_vcu118_boot_chain import (
    ASYNC_CPU,
    SCALAR,
    STALL,
    PortCollisionError,
    Programming,
    start_flash,
)
from cocotb_tests.vcu118_flash import SpiNor, build_image

SOC_PERIOD_PS = round(1e12 / SCALAR)


# The independent AXI crossing puts the CPU store on the FIFO write edge.
@cocotb.test(
    expect_error=PortCollisionError if ASYNC_CPU else (),
    timeout_time=(STALL + 32) * SOC_PERIOD_PS,
    timeout_unit="ps",
)
@takes_last_edge
async def bootrom_sram_writes(dut: Any) -> None:
    """Watch both BRAM ports in the SoC domain with the loader idle throughout."""
    image = build_image(signature=True)
    nor = SpiNor(dut, image, SOC_PERIOD_PS)
    await start_flash(dut, nor, reload_images=False)
    prog = Programming(dut, image.payloads[0])
    # The CPU may run independently. Both physical SRAM clocks remain
    # i_clk and i_clk_div4, so no CPU retirement signals are sampled here.
    for cycle in range(1, STALL + 1):
        await RisingEdge(dut.i_clk)
        prog.sample(cycle)
        if prog.done:
            return
    raise AssertionError("ROM did not finish programming SRAM")
