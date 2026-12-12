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

"""Compare physical memory permissions with the platform's data responses."""

from typing import Any

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from encoders.instruction_encode import enc_b, enc_csr, enc_i, enc_i_load, enc_lui


class RegionMismatchError(AssertionError):
    """Match only the known access result, leaving setup and timeouts fatal."""


async def _run_loads(
    dut: Any, program: list[int]
) -> tuple[list[tuple[int, int]], tuple[int, int, int]]:
    """Collect ID 32 reads and the first machine trap. ECALL marks success."""
    image = [(4 * i, word) for i, word in enumerate([*program, 0x00000073])]
    await _start_dma(dut, dut.i_clk, image=image)
    csr = dut.cpu.hart.cpu_inst.csr_file_inst
    reads = []
    address = None
    for _ in range(10000):
        await RisingEdge(dut.i_clk)
        if dut.axi_arvalid.value and dut.axi_arready.value and dut.axi_arid.value == 32:
            assert address is None and dut.axi_arsize.value == 3
            address = int(dut.axi_araddr.value)
        if dut.axi_rvalid.value and dut.axi_rready.value and dut.axi_rid.value == 32:
            assert address is not None
            status = int(dut.axi_rresp.value)
            dut._log.info("ARID=32 ARADDR=%#x ARSIZE=3 RRESP=%d", address, status)
            reads.append((address, status))
            address = None
        if csr.i_trap_taken.value:
            await ReadOnly()
            trap = (int(csr.mcause.value), int(csr.mepc.value), int(csr.mtval.value))
            dut._log.info("mcause=%d mepc=%#x mtval=%#x", *trap)
            return reads, trap
    raise AssertionError(f"No trap or terminating ECALL, reads={reads}")


# The ASIC platform backs only the lower 128 KiB of the 256 KiB BRAM PMA.
@cocotb.test(expect_error=RegionMismatchError)
async def asic_bram_boundary(dut: Any) -> None:
    """Load the doublewords immediately below and at the 128 KiB boundary."""
    program = [
        enc_lui(5, 0x20),
        enc_i_load(-8, 5, 3, 6),
        0x0FF0000F,  # fence iorw,iorw
        enc_i_load(0, 5, 3, 7),
    ]
    reads, trap = await _run_loads(dut, program)
    assert reads[0] == (0x1FFF8, 0)
    if reads[1:] == [(0x20000, 3)] and trap == (5, 12, 0x20000):
        raise RegionMismatchError(
            "PMA admitted LD at 0x20000 but the SoC returned DECERR"
        )
    assert reads[1:] == [(0x20000, 0)] and trap == (11, 16, 0)


# Without the cached tier, scalar DDR reads return zero while vector reads fault.
@cocotb.test(expect_error=RegionMismatchError)
async def ddr_without_cached_tier(dut: Any) -> None:
    """Compare a Bare LD and a single-element VLE64 at the DDR base."""
    program = [
        enc_i(0x600, 0, 0, 5),
        enc_csr(0x300, 5, 2, 0),  # enable vector state
        0xC180F057,  # vsetivli zero,1,e64,m1,tu,mu
        enc_i(1, 0, 0, 9),
        enc_i(31, 9, 1, 9),  # slli x9,x9,31
        enc_i_load(0, 9, 3, 6),
        enc_b(0, 6, 1, 8),  # nonzero LD result skips the vector load
        0x0204F487,  # vle64.v v9,(x9)
    ]
    reads, trap = await _run_loads(dut, program)
    if reads == [(0x80000000, 3)] and trap == (5, 28, 0x80000000):
        raise RegionMismatchError(
            "LD returned zero before VLE64 faulted at the same PA"
        )
    assert not reads and trap == (5, 20, 0x80000000)
