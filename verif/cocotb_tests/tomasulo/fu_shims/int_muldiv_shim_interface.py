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

"""MUL/DIV shim interface with separate completion ports and both flush forms."""

import re
from pathlib import Path
from typing import Any

from cocotb.triggers import FallingEdge, RisingEdge

from .fp_shim_interface import pack_rs_issue, unpack_fu_complete, MASK_TAG

# Cycles from issue to a valid high-half multiply result.
MUL_HIGH_LATENCY = 6


def carryless_latency() -> int:
    """Return the cycles from a carry-less multiply's issue to its product.

    They follow riscv_pkg::ClMulTwoStage, the shim's default CL_TWO_STAGE.
    """
    root = Path(__file__).resolve().parents[4]
    package = (root / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text()
    match = re.search(
        r"^\s*localparam bit ClMulTwoStage = 1'b([01]);", package, re.MULTILINE
    )
    if match is None:
        raise RuntimeError("Could not find ClMulTwoStage in riscv_pkg.sv")
    return 2 if match[1] == "1" else 1


def word_multiply_latency() -> int:
    """Return the cycles from a MULW's issue to its product in the word multiplier.

    They follow the shim's default MULW_TWO_STAGE.
    """
    root = Path(__file__).resolve().parents[4]
    shim = root / "hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/int_muldiv_shim.sv"
    match = re.search(
        r"^\s*parameter bit MULW_TWO_STAGE = 1'b([01]),?$",
        shim.read_text(),
        re.MULTILINE,
    )
    if match is None:
        raise RuntimeError("Could not find MULW_TWO_STAGE in int_muldiv_shim.sv")
    return 1 if match[1] == "1" else 3


def mul_low_latency() -> int:
    """Return the cycles from a 64-bit MUL's issue to its product.

    They follow the shim's default MUL_LOW_EARLY.
    """
    root = Path(__file__).resolve().parents[4]
    shim = root / "hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/int_muldiv_shim.sv"
    match = re.search(
        r"^\s*parameter bit MUL_LOW_EARLY = 1'b([01]),?$",
        shim.read_text(),
        re.MULTILINE,
    )
    if match is None:
        raise RuntimeError("Could not find MUL_LOW_EARLY in int_muldiv_shim.sv")
    return 4 if match[1] == "1" else 6


class IntMulDivShimInterface:
    """Interface to the int_muldiv_shim DUT."""

    def __init__(self, dut: Any) -> None:
        """Initialize interface with DUT handle."""
        self.dut = dut

    @property
    def clock(self) -> Any:
        """Return clock signal."""
        return self.dut.i_clk

    def _init_inputs(self) -> None:
        """Drive all inputs to zero / inactive."""
        self.dut.i_rs_issue.value = 0
        self.dut.i_flush.value = 0
        self.dut.i_flush_en.value = 0
        self.dut.i_flush_tag.value = 0
        self.dut.i_rob_head_tag.value = 0
        self.dut.i_mul_accepted.value = 0
        self.dut.i_div_accepted.value = 0

    async def reset(self, cycles: int = 3) -> None:
        """Clear inputs, pulse active-low reset, and return at a falling edge."""
        self._init_inputs()
        self.dut.i_rst_n.value = 0

        for _ in range(cycles):
            await RisingEdge(self.clock)

        self.dut.i_rst_n.value = 1
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    async def step(self) -> None:
        """Advance one cycle: rising edge then falling edge."""
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    def drive_issue(
        self,
        valid: bool,
        rob_tag: int,
        op: int,
        src1_value: int,
        src2_value: int,
        imm: int = 0,
        use_imm: bool = False,
    ) -> None:
        """Pack and drive an rs_issue_t onto i_rs_issue."""
        packed = pack_rs_issue(
            valid=valid,
            rob_tag=rob_tag,
            op=op,
            src1_value=src1_value,
            src2_value=src2_value,
            imm=imm,
            use_imm=use_imm,
        )
        self.dut.i_rs_issue.value = packed

    def clear_issue(self) -> None:
        """Clear i_rs_issue (drive to zero / invalid)."""
        self.dut.i_rs_issue.value = 0

    def read_mul_fu_complete(self) -> dict:
        """Read and unpack the o_mul_fu_complete output."""
        raw = int(self.dut.o_mul_fu_complete.value)
        return unpack_fu_complete(raw)

    def read_div_fu_complete(self) -> dict:
        """Read and unpack the o_div_fu_complete output."""
        raw = int(self.dut.o_div_fu_complete.value)
        return unpack_fu_complete(raw)

    def read_busy(self) -> bool:
        """Read MUL busy for exhausted credits or a completion-slot collision."""
        return bool(int(self.dut.o_fu_busy.value))

    def read_div_busy(self) -> bool:
        """Read o_div_busy (the divider holds an operation or its result)."""
        return bool(int(self.dut.o_div_busy.value))

    def drive_flush(self) -> None:
        """Assert i_flush (full pipeline flush)."""
        self.dut.i_flush.value = 1

    def clear_flush(self) -> None:
        """Deassert i_flush."""
        self.dut.i_flush.value = 0

    def drive_partial_flush(self, flush_tag: int, head_tag: int) -> None:
        """Assert i_flush_en with tag and ROB head for age comparison."""
        self.dut.i_flush_en.value = 1
        self.dut.i_flush_tag.value = flush_tag & MASK_TAG
        self.dut.i_rob_head_tag.value = head_tag & MASK_TAG

    def clear_partial_flush(self) -> None:
        """Deassert i_flush_en and clear tag signals."""
        self.dut.i_flush_en.value = 0
        self.dut.i_flush_tag.value = 0
        self.dut.i_rob_head_tag.value = 0

    def drive_mul_accepted(self) -> None:
        """Assert i_mul_accepted; each edge it is high pops the MUL FIFO head."""
        self.dut.i_mul_accepted.value = 1

    def clear_mul_accepted(self) -> None:
        """Deassert i_mul_accepted."""
        self.dut.i_mul_accepted.value = 0

    def drive_div_accepted(self) -> None:
        """Assert i_div_accepted; an edge it is high takes the divider's result."""
        self.dut.i_div_accepted.value = 1

    def clear_div_accepted(self) -> None:
        """Deassert i_div_accepted."""
        self.dut.i_div_accepted.value = 0
