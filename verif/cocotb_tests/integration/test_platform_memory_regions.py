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
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge, Timer

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from encoders.instruction_encode import (
    enc_amoadd_w,
    enc_csr,
    enc_i,
    enc_i_load,
    enc_lr_w,
    enc_lui,
    enc_s,
)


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


@cocotb.test()
async def asic_bram_boundary(dut: Any) -> None:
    """Load the doublewords immediately below and at the 128 KiB boundary."""
    program = [
        enc_lui(5, 0x20),
        enc_i_load(-8, 5, 3, 6),
        0x0FF0000F,  # fence iorw,iorw
        enc_i_load(0, 5, 3, 7),
    ]
    reads, trap = await _run_loads(dut, program)
    assert reads == [(0x1FFF8, 0), (0x20000, 0)]
    assert trap == (11, 16, 0)


def _ddr_program(instruction: int) -> list[int]:
    """Set up the DDR base and vector state for a data access at PC 0x14."""
    return [
        enc_i(0x600, 0, 0, 5),
        enc_csr(0x300, 5, 2, 0),  # enable vector state
        0xC180F057,  # vsetivli zero,1,e64,m1,tu,mu
        enc_i(1, 0, 0, 9),
        enc_i(31, 9, 1, 9),  # slli x9,x9,31
        instruction,
    ]


@cocotb.test()
async def ddr_without_cached_tier(dut: Any) -> None:
    """Require a local LD fault when the DDR cache is absent."""
    reads, trap = await _run_loads(dut, _ddr_program(enc_i_load(0, 9, 3, 6)))
    assert not reads and trap == (5, 20, 0x80000000)


@cocotb.test()
async def adjacent_ddr_without_cached_tier(dut: Any) -> None:
    """Require an LD fault even with a matching SD in the store queue."""
    program = _ddr_program(enc_s(9, 9, 3, 0))
    program.append(enc_i_load(0, 9, 3, 6))
    reads, trap = await _run_loads(dut, program)
    assert not reads and trap == (5, 24, 0x80000000)


@cocotb.test()
async def lr_ddr_without_cached_tier(dut: Any) -> None:
    """Check that LR takes a local load access fault for absent DDR."""
    reads, trap = await _run_loads(dut, _ddr_program(enc_lr_w(6, 9)))
    assert not reads and trap == (5, 20, 0x80000000)


@cocotb.test()
async def amo_ddr_without_cached_tier(dut: Any) -> None:
    """Check that AMOADD takes a local store/AMO access fault for absent DDR."""
    reads, trap = await _run_loads(dut, _ddr_program(enc_amoadd_w(6, 5, 9)))
    assert not reads and trap == (7, 20, 0x80000000)


@cocotb.test()
async def vector_ddr_without_cached_tier(dut: Any) -> None:
    """Check the matching VLE64 fault on the uncached port."""
    reads, trap = await _run_loads(dut, _ddr_program(0x0204F487))
    assert reads == [(0x80000000, 3)] and trap == (5, 20, 0x80000000)


async def _run_rvfi(
    dut: Any, program: list[int], data: tuple[tuple[int, int], ...] = ()
) -> tuple[list[tuple[int, int, int]], list[tuple[int, int]], tuple[int, int, int]]:
    """Collect uncached requests, responses and the first trap on the RVFI platform."""
    image = list(data)
    image.extend((4 * i, word) for i, word in enumerate([*program, 0x00000073]))
    dut.i_rst.value = Immediate(1)
    dut.i_power_on_rst.value = Immediate(1)
    dut.i_instr_mem_en.value = Immediate(0)
    dut.i_instr_mem_we.value = Immediate(0)
    dut.i_clk.value = Immediate(0)
    dut.i_clk_div4.value = Immediate(0)
    # Keep the main and programming clocks aligned for the first rising edge.
    await Timer(1, unit="ps")
    Clock(dut.i_clk, 10, unit="ns").start()
    Clock(dut.i_clk_div4, 40, unit="ns").start()
    await ClockCycles(dut.i_clk_div4, 4)
    dut.i_power_on_rst.value = 0
    await ClockCycles(dut.i_clk_div4, 4)
    await program_bram_image(dut, image)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    csr = dut.cpu_inst.csr_file_inst
    requests = []
    responses = []
    for _ in range(10000):
        await RisingEdge(dut.i_clk)
        if dut.unc_req_fire.value:
            requests.append(
                (
                    int(dut.unc_req_addr.value),
                    int(dut.unc_req_write.value),
                    int(dut.bram_port_b_we.value),
                )
            )
        if dut.unc_resp_valid.value:
            responses.append(
                (int(dut.unc_resp_status.value), int(dut.unc_resp_rdata.value))
            )
        if csr.i_trap_taken.value:
            await ReadOnly()
            trap = (int(csr.mcause.value), int(csr.mepc.value), int(csr.mtval.value))
            dut._log.info(
                "RVFI requests=%s responses=%s trap=%s", requests, responses, trap
            )
            return requests, responses, trap
    raise AssertionError(f"No trap, requests={requests} responses={responses}")


@cocotb.test()
async def rvfi_bram_boundary(dut: Any) -> None:
    """Read the first and last doublewords of the upper half of low BRAM."""
    program = [
        enc_lui(5, 0x20),
        enc_i_load(0, 5, 3, 6),
        0x0FF0000F,  # fence iorw,iorw
        enc_lui(5, 0x40),
        enc_i_load(-8, 5, 3, 7),
    ]
    data = ((0x20000, 0xA5), (0x20004, 0), (0x3FFF8, 0x5A), (0x3FFFC, 0))
    requests, responses, trap = await _run_rvfi(dut, program, data)
    assert requests == [(0x20000, 0, 0), (0x3FFF8, 0, 0)]
    assert [(status, value & ((1 << 64) - 1)) for status, value in responses] == [
        (0, 0xA5),
        (0, 0x5A),
    ]
    assert trap == (11, 20, 0)


@cocotb.test()
@cocotb.parametrize(write=[False, True])
async def rvfi_vector_ddr_fault(dut: Any, write: bool) -> None:
    """Check that vector DDR beats cannot alias the RVFI fixture's low RAM."""
    # VSE64 or VLE64 at 0x80000000 would alias the first two instructions.
    program = _ddr_program(0x0204F4A7 if write else 0x0204F487)
    requests, responses, trap = await _run_rvfi(dut, program)
    assert requests == [(0x80000000, write, 0)]
    assert responses == [(3, 0)]
    assert trap == (7 if write else 5, 20, 0x80000000)
