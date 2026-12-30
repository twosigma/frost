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

"""Integer multiply/divide shim tests.

Full-width MULH/MULHSU/MULHU take 6 cycles. MUL takes 4 cycles with
MUL_LOW_EARLY and 6 without it. The short word path takes 1 cycle with
MULW_TWO_STAGE and 3 without it. Carry-less multiplication takes 2 cycles
with CL_TWO_STAGE and 1 without it. The radix-16 divider has three
setup cycles, sizes its recurrence to the quotient bit length, short-circuits
trivial operands, power-of-two divisors and single-entry memo hits, and holds
its result until accepted. Issue a divide only while o_div_busy is low, as
MUL_RS does.

The standalone shim benches read the elaborated pipeline parameters.
FROST_TEST_SHORT_WORD_OPS and FROST_TEST_MUL_LOW_EARLY can pin
the expected settings independently.
"""

import os
import random
from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.directed import CheckedBins
from cocotb_tests.ex_stage.test_divider import (
    Operation,
    expected_latency,
    operand_classification,
    reference,
)
from cocotb_tests.pipeline_timing import check_valid, pulse_train
from config import RVY, RVY_HYBRID, XLEN

from .fp_shim_interface import _parse_instr_op_enum
from .int_muldiv_shim_interface import (
    MUL_HIGH_LATENCY,
    IntMulDivShimInterface,
    carryless_latency,
    mul_low_latency,
    word_multiply_latency,
)
from models import alu_model, rvy_cap_model

CLOCK_PERIOD_NS = 10

MAX_LATENCY = 80
# Latencies count clock edges from the issue edge to the first cycle the
# result is valid at the shim output.
# Two setup edges follow operand capture, followed by radix-16 recurrence
# (at most floor((size - 2) / 4) + 1 steps since |divisor| <= 2 uses fast paths).
# These maxima exclude the issue edge and include the completion edge.
DIV_LATENCY = ((XLEN - 2) // 4 + 1) + 2
WORD_DIV_LATENCY = ((XLEN // 2 - 2) // 4 + 1) + 2
# The wrapper bench imports this table too. Only the standalone shim
# exposes all four pipeline switches at the top level.
_top = getattr(cocotb, "top", None)
if _top is not None and hasattr(_top, "MULW_TWO_STAGE"):
    SHORT_WORD_OPS = bool(int(_top.SHORT_WORD_OPS.value))
    MUL_LOW_LATENCY = 4 if int(_top.MUL_LOW_EARLY.value) else 6
    MULW_LATENCY = 1 if int(_top.MULW_TWO_STAGE.value) else 3
    CL_LATENCY = 2 if int(_top.CL_TWO_STAGE.value) else 1
else:
    SHORT_WORD_OPS = True
    MUL_LOW_LATENCY = mul_low_latency()
    MULW_LATENCY = word_multiply_latency()
    CL_LATENCY = carryless_latency()
if "FROST_TEST_SHORT_WORD_OPS" in os.environ:
    SHORT_WORD_OPS = os.environ["FROST_TEST_SHORT_WORD_OPS"] == "1"
if "FROST_TEST_MUL_LOW_EARLY" in os.environ:
    MUL_LOW_LATENCY = 4 if os.environ["FROST_TEST_MUL_LOW_EARLY"] == "1" else 6
MUL_LATENCIES = {
    "MUL": MUL_LOW_LATENCY,
    **dict.fromkeys(("MULH", "MULHSU", "MULHU"), MUL_HIGH_LATENCY),
    "MULW": MULW_LATENCY if SHORT_WORD_OPS else 6,
    **dict.fromkeys(("CLMUL", "CLMULH", "CLMULR"), CL_LATENCY),
}
WORD_LATENCIES = (
    *((name, MUL_LATENCIES[name]) for name in ("MULW", "CLMUL", "CLMULH", "CLMULR")),
    ("DIVW", WORD_DIV_LATENCY),
    ("REMUW", WORD_DIV_LATENCY),
)

# ---------------------------------------------------------------------------
# Parse instr_op_e from riscv_pkg.sv so op values track the RTL source.
# ---------------------------------------------------------------------------
_INSTR_OPS = _parse_instr_op_enum()


def _op(name: str) -> int:
    """Look up an instr_op_e value by name, raising KeyError on mismatch."""
    return _INSTR_OPS[name]


# ---------------------------------------------------------------------------
# Common helpers
# ---------------------------------------------------------------------------
async def setup(dut: Any) -> IntMulDivShimInterface:
    """Start clock, reset DUT, and return the interface."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    iface = IntMulDivShimInterface(dut)
    await iface.reset()
    return iface


async def wait_for_mul_complete(
    iface: IntMulDivShimInterface, max_cycles: int = MAX_LATENCY
) -> dict:
    """Wait for a valid MUL result, accept it for one cycle, and return it.

    Raise AssertionError if no result arrives within max_cycles.
    """
    for _ in range(max_cycles):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_mul_fu_complete()
        if result["valid"]:
            iface.drive_mul_accepted()
            await RisingEdge(iface.clock)
            iface.clear_mul_accepted()
            await FallingEdge(iface.clock)
            return result
    raise AssertionError(
        f"mul_fu_complete.valid not asserted within {max_cycles} cycles"
    )


async def wait_for_div_complete(
    iface: IntMulDivShimInterface, max_cycles: int = MAX_LATENCY
) -> dict:
    """Wait for a valid DIV result, accept it for one cycle, and return it.

    Raise AssertionError if no result arrives within max_cycles.
    """
    for _ in range(max_cycles):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_div_fu_complete()
        if result["valid"]:
            iface.drive_div_accepted()
            await RisingEdge(iface.clock)
            iface.clear_div_accepted()
            await FallingEdge(iface.clock)
            return result
    raise AssertionError(
        f"div_fu_complete.valid not asserted within {max_cycles} cycles"
    )


# ============================================================================
# After reset, outputs are idle
# ============================================================================
@cocotb.test()
async def test_reset_state(dut: Any) -> None:
    """After reset: both outputs valid=0, o_fu_busy=0."""
    iface = await setup(dut)

    mul_result = iface.read_mul_fu_complete()
    div_result = iface.read_div_fu_complete()
    assert mul_result["valid"] is False, "mul valid should be 0 after reset"
    assert div_result["valid"] is False, "div valid should be 0 after reset"
    assert iface.read_busy() is False, "busy should be 0 after reset"


@cocotb.test()
async def test_tiled_mulhu_pipeline(dut: Any) -> None:
    """Follow four unsigned partial products through every reduction and the FIFO."""
    iface = await setup(dut)
    iface.drive_mul_accepted()
    tiled = dut.u_multiplier.u_tiled
    operands = (
        (0xFEDC_BA98_7654_3210, 0x8123_4567_89AB_CDEF),
        (0x8000_0000_0800_0001, 0x8000_0008_0000_0003),
        (0xFFFF_FFFF_FFFF_FFFF, 0xFFFF_FFFF_FFFF_FFFF),
        (0x1234_5678_9ABC_DEF0, 0x7654_3210_FEDC_BA98),
    )
    # Operand register, three tiled stages, alignment, correction, result FIFO.
    for cycle, slots in enumerate(pulse_train(7)):
        launch = slots[0]
        if launch is None:
            iface.clear_issue()
        else:
            iface.drive_issue(True, launch + 1, _op("MULHU"), *operands[launch])
            await Timer(1, unit="ns")
            assert not iface.read_busy(), cycle
        await iface.step()

        stages = slots[1:4]
        check_valid("valid_pipe", cycle, int(tiled.valid_pipe.value), stages)
        for stage, item in enumerate(stages):
            if item is None:
                continue
            a, b = operands[item]
            # Group aligned tiles directly by their span at this level.
            tiles = [
                (a & (0xFFFF_FFFF << i)) * (b & (0xFFFF_FFFF << j))
                for i in (0, 32)
                for j in (0, 32)
            ]
            span = 1 << stage
            for term, start in enumerate(range(0, len(tiles), span)):
                got = int(tiled.pipe_terms[stage][term].value)
                want = sum(tiles[start : start + span])
                assert got == want, (cycle, stage, term, item, got, want)
        completing = int(tiled.o_completing_next_cycle.value)
        assert completing == (stages[-2] is not None), cycle
        assert int(tiled.o_valid_output.value) == (stages[-1] is not None), cycle
        if stages[-1] is not None:
            a, b = operands[stages[-1]]
            assert int(tiled.o_product_result.value) == a * b, cycle
        complete = dut.o_mul_fu_complete.value
        due = slots[-1]
        assert int(complete[complete.left]) == (due is not None), cycle
        if due is not None:
            a, b = operands[due]
            result = iface.read_mul_fu_complete()
            assert (result["tag"], result["value"]) == (due + 1, a * b >> 64), cycle


# ============================================================================
# MUL basic (7 * 6 = 42, low 64 bits)
# ============================================================================
@cocotb.test()
async def test_mul_basic(dut: Any) -> None:
    """MUL: 7 * 6 = 42 (low 64 bits of product)."""
    iface = await setup(dut)

    rob_tag = 1
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("MUL"),
        src1_value=7,
        src2_value=6,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_mul_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 42, f"Expected 42, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"


# ============================================================================
# MULH basic (signed * signed, high 64 bits)
# ============================================================================
@cocotb.test()
async def test_mulh_basic(dut: Any) -> None:
    """MULH: INT64_MIN * INT64_MAX has high half 0xC000000000000000."""
    iface = await setup(dut)

    rob_tag = 2
    src1 = 0x8000_0000_0000_0000  # INT64_MIN
    src2 = 0x7FFF_FFFF_FFFF_FFFF  # INT64_MAX
    expected_high = 0xC000_0000_0000_0000

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("MULH"),
        src1_value=src1,
        src2_value=src2,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_mul_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == expected_high, (
        f"Expected 0x{expected_high:016X}, got 0x{result['value']:016X}"
    )


# ============================================================================
# MULHSU basic (signed * unsigned, high 64 bits)
# ============================================================================
@cocotb.test()
async def test_mulhsu_basic(dut: Any) -> None:
    """MULHSU: INT64_MIN times a large unsigned value has a mixed high half."""
    iface = await setup(dut)

    rob_tag = 3
    src1 = 0x8000_0000_0000_0000  # INT64_MIN
    src2 = 0xFEDC_BA98_7654_3210
    expected_high = 0x8091_A2B3_C4D5_E6F8

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("MULHSU"),
        src1_value=src1,
        src2_value=src2,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_mul_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == expected_high, (
        f"Expected 0x{expected_high:016X}, got 0x{result['value']:016X}"
    )


# ============================================================================
# MULHU basic (unsigned * unsigned, high 64 bits)
# ============================================================================
@cocotb.test()
async def test_mulhu_basic(dut: Any) -> None:
    """MULHU: UINT64_MAX squared has high half 0xFFFFFFFFFFFFFFFE."""
    iface = await setup(dut)

    rob_tag = 4
    src1 = 0xFFFF_FFFF_FFFF_FFFF
    src2 = 0xFFFF_FFFF_FFFF_FFFF
    expected_high = 0xFFFF_FFFF_FFFF_FFFE

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("MULHU"),
        src1_value=src1,
        src2_value=src2,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_mul_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == expected_high, (
        f"Expected 0x{expected_high:016X}, got 0x{result['value']:016X}"
    )


# ============================================================================
# DIV basic (42 / 7 = 6)
# ============================================================================
@cocotb.test()
async def test_div_basic(dut: Any) -> None:
    """DIV: 42 / 7 = 6 (signed divide)."""
    iface = await setup(dut)

    rob_tag = 5
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("DIV"),
        src1_value=42,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 6, f"Expected 6, got {result['value']}"
    assert result["exception"] is False, "unexpected exception"


# ============================================================================
# DIVU basic (unsigned divide)
# ============================================================================
@cocotb.test()
async def test_divu_basic(dut: Any) -> None:
    """DIVU: UINT64_MAX - 1 divided by 2 equals INT64_MAX."""
    iface = await setup(dut)

    rob_tag = 6
    src1 = 0xFFFF_FFFF_FFFF_FFFE
    src2 = 2
    expected = alu_model.divu(src1, src2)

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("DIVU"),
        src1_value=src1,
        src2_value=src2,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == expected, (
        f"Expected 0x{expected:016X}, got 0x{result['value']:016X}"
    )


# ============================================================================
# REM with a negative dividend (-43 % 7 = -1)
# ============================================================================
@cocotb.test()
async def test_rem_basic(dut: Any) -> None:
    """REM: -43 % 7 = -1, with the remainder following the dividend sign."""
    iface = await setup(dut)

    rob_tag = 7
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("REM"),
        src1_value=0xFFFF_FFFF_FFFF_FFD5,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    expected = 0xFFFF_FFFF_FFFF_FFFF
    assert result["value"] == expected, (
        f"Expected 0x{expected:016X}, got 0x{result['value']:016X}"
    )
    assert result["exception"] is False, "unexpected exception"


# ============================================================================
# Single MUL does not assert busy (credit-based)
# ============================================================================
@cocotb.test()
async def test_single_mul_not_busy(dut: Any) -> None:
    """After issuing one MUL, o_fu_busy=0 (FIFO has room for more)."""
    iface = await setup(dut)

    assert not iface.read_busy(), "busy should be 0 before issue"

    iface.drive_issue(
        valid=True,
        rob_tag=8,
        op=_op("MUL"),
        src1_value=7,
        src2_value=6,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()
    await FallingEdge(iface.clock)

    # Busy is credit/backpressure based; one in-flight MUL still leaves space.
    assert not iface.read_busy(), "busy should be 0 with one MUL in-flight"

    result = await wait_for_mul_complete(iface)
    assert result["valid"], "Expected valid completion"

    # Busy stays low the cycle after completion as well.
    await iface.step()
    assert not iface.read_busy(), "busy should still be 0 after MUL completion"


# ============================================================================
# A DIV raises o_div_busy until its result is taken, never o_fu_busy
# ============================================================================
@cocotb.test()
async def test_single_div_busy(dut: Any) -> None:
    """o_div_busy is high from the DIV's issue until its result is taken.

    o_fu_busy, the multiplier's back-pressure, stays low throughout.
    """
    iface = await setup(dut)

    assert not iface.read_busy() and not iface.read_div_busy()

    iface.drive_issue(
        valid=True,
        rob_tag=9,
        op=_op("DIV"),
        src1_value=42,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()
    await FallingEdge(iface.clock)

    while not iface.read_div_fu_complete()["valid"]:
        assert iface.read_div_busy(), "o_div_busy should be high while dividing"
        assert not iface.read_busy(), "a DIV must not raise o_fu_busy"
        await iface.step()

    result = iface.read_div_fu_complete()
    assert result["valid"] and result["value"] == 6, result
    assert iface.read_div_busy(), "o_div_busy should stay high while the result waits"
    iface.drive_div_accepted()
    await iface.step()
    iface.clear_div_accepted()
    assert not iface.read_div_busy(), "o_div_busy should drop once the result is taken"
    assert not iface.read_div_fu_complete()["valid"]


# ============================================================================
# Flush clears in-flight MUL
# ============================================================================
@cocotb.test()
async def test_flush_clears_mul(dut: Any) -> None:
    """Full flush during MUL in-flight: result suppressed (valid=0)."""
    iface = await setup(dut)

    iface.drive_issue(
        valid=True,
        rob_tag=10,
        op=_op("MUL"),
        src1_value=7,
        src2_value=6,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    iface.drive_flush()
    await RisingEdge(iface.clock)
    iface.clear_flush()
    await FallingEdge(iface.clock)

    for _ in range(MAX_LATENCY):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_mul_fu_complete()
        assert result["valid"] is False, "MUL result should be suppressed after flush"


# ============================================================================
# Flush clears in-flight DIV
# ============================================================================
@cocotb.test()
async def test_flush_clears_div(dut: Any) -> None:
    """Full flush during DIV in-flight: result suppressed (valid=0)."""
    iface = await setup(dut)

    iface.drive_issue(
        valid=True,
        rob_tag=11,
        op=_op("DIV"),
        src1_value=42,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # Flush while the divider is mid-operation rather than on the issue cycle.
    for _ in range(3):
        await RisingEdge(iface.clock)

    iface.drive_flush()
    await RisingEdge(iface.clock)
    iface.clear_flush()
    await FallingEdge(iface.clock)

    for _ in range(MAX_LATENCY):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_div_fu_complete()
        assert result["valid"] is False, "DIV result should be suppressed after flush"


# ============================================================================
# REMU basic (unsigned remainder)
# ============================================================================
@cocotb.test()
async def test_remu_basic(dut: Any) -> None:
    """REMU: 43 % 7 = 1 (unsigned remainder)."""
    iface = await setup(dut)

    rob_tag = 12
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("REMU"),
        src1_value=43,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 1, f"Expected 1, got {result['value']}"


# ============================================================================
# DIV by zero -> quotient = all ones
# ============================================================================
@cocotb.test()
async def test_div_by_zero(dut: Any) -> None:
    """DIV: x / 0 = -1 (all 64 bits set) per RISC-V spec."""
    iface = await setup(dut)

    rob_tag = 13
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("DIV"),
        src1_value=42,
        src2_value=0,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == alu_model.div(42, 0), (
        f"DIV by zero should return all ones, got 0x{result['value']:016X}"
    )


# ============================================================================
# DIVU by zero -> quotient = all ones
# ============================================================================
@cocotb.test()
async def test_divu_by_zero(dut: Any) -> None:
    """DIVU: x / 0 returns all 64 bits set per RISC-V spec."""
    iface = await setup(dut)

    rob_tag = 14
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("DIVU"),
        src1_value=100,
        src2_value=0,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == alu_model.divu(100, 0), (
        f"DIVU by zero should return all ones, got 0x{result['value']:016X}"
    )


# ============================================================================
# REM by zero -> remainder = dividend
# ============================================================================
@cocotb.test()
async def test_rem_by_zero(dut: Any) -> None:
    """REM: x % 0 = x per RISC-V spec."""
    iface = await setup(dut)

    rob_tag = 15
    dividend = 123
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("REM"),
        src1_value=dividend,
        src2_value=0,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == dividend, (
        f"REM by zero should return dividend ({dividend}), got {result['value']}"
    )


# ============================================================================
# REM by zero with a negative dividend -> remainder = dividend
# (sign must be preserved; a divider that returns |dividend| is wrong)
# ============================================================================
@cocotb.test()
async def test_rem_by_zero_negative_dividend(dut: Any) -> None:
    """REM: (-x) % 0 = -x per RISC-V spec (sign preserved)."""
    iface = await setup(dut)

    rob_tag = 14
    dividend = 0xAAAA_AAAA_AAAA_AAAA  # Negative because RV64 sign bit is set
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("REM"),
        src1_value=dividend,
        src2_value=0,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == dividend, (
        f"REM by zero should return 0x{dividend:016X}, got 0x{result['value']:016X}"
    )


# ============================================================================
# Signed DIV with a negative dividend truncates toward zero
# ============================================================================
@cocotb.test()
async def test_div_negative_dividend(dut: Any) -> None:
    """DIV: -100 / 7 = -14, truncating toward zero."""
    iface = await setup(dut)

    rob_tag = 16
    dividend = 0xFFFF_FFFF_FFFF_FF9C  # -100
    divisor = 7

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("DIV"),
        src1_value=dividend,
        src2_value=divisor,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    expected = 0xFFFF_FFFF_FFFF_FFF2  # -14
    assert result["value"] == expected, (
        f"Expected 0x{expected:016X}, got 0x{result['value']:016X}"
    )


# ============================================================================
# REM signed overflow (INT64_MIN % -1 = 0)
# ============================================================================
@cocotb.test()
async def test_rem_signed_overflow(dut: Any) -> None:
    """REM: INT64_MIN % -1 = 0 in the signed overflow case."""
    iface = await setup(dut)

    rob_tag = 17
    min_int = 0x8000_0000_0000_0000
    neg_one = 0xFFFF_FFFF_FFFF_FFFF

    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("REM"),
        src1_value=min_int,
        src2_value=neg_one,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = await wait_for_div_complete(iface)
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 0, (
        f"REM overflow should return 0, got 0x{result['value']:016X}"
    )


# ============================================================================
# Partial flush suppresses younger in-flight MUL
# ============================================================================
@cocotb.test()
async def test_partial_flush_suppresses_younger(dut: Any) -> None:
    """A partial flush suppresses an in-flight MUL younger than the flush tag."""
    iface = await setup(dut)

    iface.drive_issue(
        valid=True,
        rob_tag=10,
        op=_op("MUL"),
        src1_value=7,
        src2_value=6,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # Partial flush: flush_tag=5, head=0 -> tag 10 is younger than 5, gets flushed
    iface.drive_partial_flush(flush_tag=5, head_tag=0)
    await RisingEdge(iface.clock)
    iface.clear_partial_flush()
    await FallingEdge(iface.clock)

    for _ in range(MAX_LATENCY):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_mul_fu_complete()
        assert result["valid"] is False, (
            "MUL result should be suppressed after partial flush of younger tag"
        )


# ============================================================================
# Partial flush keeps older in-flight MUL
# ============================================================================
@cocotb.test()
async def test_partial_flush_keeps_older(dut: Any) -> None:
    """A partial flush keeps an in-flight MUL older than the flush tag."""
    iface = await setup(dut)

    rob_tag = 3
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("MUL"),
        src1_value=7,
        src2_value=6,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # Partial flush: flush_tag=10, head=0 -> tag 3 is older than 10, not flushed
    iface.drive_partial_flush(flush_tag=10, head_tag=0)
    await RisingEdge(iface.clock)
    iface.clear_partial_flush()

    result = await wait_for_mul_complete(iface)
    assert result["valid"], "MUL result should NOT be suppressed (tag is older)"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 42, f"Expected 42, got {result['value']}"


# ============================================================================
# Partial flush suppresses younger in-flight DIV
# ============================================================================
@cocotb.test()
async def test_partial_flush_suppresses_younger_div(dut: Any) -> None:
    """A partial flush suppresses an in-flight DIV younger than the flush tag."""
    iface = await setup(dut)

    iface.drive_issue(
        valid=True,
        rob_tag=10,
        op=_op("DIV"),
        src1_value=42,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # Partial flush: flush_tag=5, head=0 -> tag 10 is younger than 5, gets flushed
    iface.drive_partial_flush(flush_tag=5, head_tag=0)
    await RisingEdge(iface.clock)
    iface.clear_partial_flush()
    await FallingEdge(iface.clock)

    for _ in range(MAX_LATENCY):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_div_fu_complete()
        assert result["valid"] is False, (
            "DIV result should be suppressed after partial flush of younger tag"
        )


# ============================================================================
# Partial flush keeps older in-flight DIV
# ============================================================================
@cocotb.test()
async def test_partial_flush_keeps_older_div(dut: Any) -> None:
    """A partial flush keeps an in-flight DIV older than the flush tag."""
    iface = await setup(dut)

    rob_tag = 3
    iface.drive_issue(
        valid=True,
        rob_tag=rob_tag,
        op=_op("DIV"),
        src1_value=42,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # Partial flush: flush_tag=10, head=0 -> tag 3 is older than 10, not flushed
    iface.drive_partial_flush(flush_tag=10, head_tag=0)
    await RisingEdge(iface.clock)
    iface.clear_partial_flush()

    result = await wait_for_div_complete(iface)
    assert result["valid"], "DIV result should NOT be suppressed (tag is older)"
    assert result["tag"] == rob_tag, (
        f"tag mismatch: got {result['tag']}, expected {rob_tag}"
    )
    assert result["value"] == 6, f"Expected 6, got {result['value']}"


# ============================================================================
# Back-to-back MUL results advance through the accepted handshake
# ============================================================================
@cocotb.test()
async def test_back_to_back_mul_acceptance(dut: Any) -> None:
    """Accepting the first of two queued MULs exposes the second result."""
    iface = await setup(dut)

    test_cases = [
        {"rob_tag": 1, "lhs": 6, "rhs": 7, "expected": 42},
        {"rob_tag": 2, "lhs": 8, "rhs": 9, "expected": 72},
    ]
    for tc in test_cases:
        iface.drive_issue(
            valid=True,
            rob_tag=tc["rob_tag"],
            op=_op("MUL"),
            src1_value=tc["lhs"],
            src2_value=tc["rhs"],
        )
        await RisingEdge(iface.clock)
    iface.clear_issue()

    for tc in test_cases:
        result = await wait_for_mul_complete(iface)
        assert result["tag"] == tc["rob_tag"], (
            f"tag mismatch: got {result['tag']}, expected {tc['rob_tag']}"
        )
        assert result["value"] == tc["expected"], (
            f"value mismatch: got {result['value']}, expected {tc['expected']}"
        )


# ============================================================================
# Back-to-back DIVs (each issued as soon as the divider is free)
# ============================================================================
@cocotb.test()
async def test_back_to_back_div(dut: Any) -> None:
    """Issue each divide as soon as o_div_busy clears.

    Accept each result in its first valid cycle, freeing the divider for the
    next cycle.
    """
    iface = await setup(dut)

    # (rob_tag, op, dividend, divisor, expected)
    test_cases = [
        (1, "DIV", 100, 10, 10),
        (2, "DIVUW", 200, 10, 20),
        (3, "REM", 305, 10, 5),
        (4, "DIVU", 400, 10, 40),
    ]

    for rob_tag, op, dividend, divisor, expected in test_cases:
        assert not iface.read_div_busy()
        iface.drive_issue(
            valid=True,
            rob_tag=rob_tag,
            op=_op(op),
            src1_value=dividend,
            src2_value=divisor,
        )
        await iface.step()
        iface.clear_issue()
        while not iface.read_div_fu_complete()["valid"]:
            assert iface.read_div_busy(), "o_div_busy should be high while dividing"
            await iface.step()
        result = iface.read_div_fu_complete()
        assert result["valid"], f"tag {rob_tag}: no result at its latency"
        assert result["tag"] == rob_tag, (
            f"tag mismatch: got {result['tag']}, expected {rob_tag}"
        )
        assert result["value"] == expected, (
            f"Expected {expected}, got {result['value']} for tag {rob_tag}"
        )
        iface.drive_div_accepted()
        await iface.step()
        iface.clear_div_accepted()


# ============================================================================
# MUL during in-flight DIV (both complete correctly)
# ============================================================================
@cocotb.test()
async def test_mul_during_inflight_div(dut: Any) -> None:
    """Issue DIV then MUL on the next cycle; both complete correctly."""
    iface = await setup(dut)

    # Use a 64-bit MSB-set dividend / 3 (18 post-issue cycles) so the 6-cycle
    # MUL finishes well before the divide exits ST_RUN.
    div_a = (1 << 63) | 42
    iface.drive_issue(
        valid=True,
        rob_tag=1,
        op=_op("DIVU"),
        src1_value=div_a,
        src2_value=3,
    )
    await RisingEdge(iface.clock)

    iface.drive_issue(
        valid=True,
        rob_tag=2,
        op=_op("MUL"),
        src1_value=7,
        src2_value=6,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # MUL should complete first (MulPipeDepth is 6 at XLEN=64).
    mul_result = await wait_for_mul_complete(iface)
    assert mul_result["tag"] == 2, f"MUL tag mismatch: got {mul_result['tag']}"
    assert mul_result["value"] == 42, f"MUL expected 42, got {mul_result['value']}"
    assert not iface.read_div_fu_complete()["valid"], "DIV should still be in flight"

    # DIV completes after the multiply.
    div_result = await wait_for_div_complete(iface)
    assert div_result["tag"] == 1, f"DIV tag mismatch: got {div_result['tag']}"
    assert div_result["value"] == div_a // 3, (
        f"DIV expected {div_a // 3:#x}, got {div_result['value']:#x}"
    )


# ============================================================================
# A full flush frees the divider for the next DIV
# ============================================================================
@cocotb.test()
async def test_flush_frees_divider(dut: Any) -> None:
    """A full flush mid-divide frees the divider on the next cycle.

    A DIV reusing the flushed tag then completes with its own result only.
    """
    iface = await setup(dut)

    # Full-length MSB-set divide / 3 (18 post-issue cycles) ensures the flush at
    # edge 10 kills an active ST_RUN operation rather than a held completion.
    iface.drive_issue(
        valid=True,
        rob_tag=3,
        op=_op("DIVU"),
        src1_value=(1 << 63) | 30,
        src2_value=3,
    )
    await iface.step()
    iface.clear_issue()
    for _ in range(10):
        await iface.step()
    assert iface.read_div_busy() and not iface.read_div_fu_complete()["valid"]

    iface.drive_flush()
    await iface.step()
    iface.clear_flush()
    assert not iface.read_div_busy(), "the flush should free the divider"

    iface.drive_issue(
        valid=True,
        rob_tag=3,
        op=_op("DIVU"),
        src1_value=90,
        src2_value=9,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()
    result = await wait_for_div_complete(iface)
    assert (result["tag"], result["value"]) == (3, 10), result
    for _ in range(MAX_LATENCY):
        await iface.step()
        assert not iface.read_div_fu_complete()["valid"], "a flushed DIV completed"


# ============================================================================
# Partial flush age compare across ROB-tag wraparound
# ============================================================================
@cocotb.test()
async def test_partial_flush_mixed_ages(dut: Any) -> None:
    """A partial flush kills a running DIV only if it is younger than the flush tag.

    Ages are measured from the ROB head, including across tag wraparound.
    """
    iface = await setup(dut)

    # (tag, head, flush_tag, survives)
    cases = [(2, 0, 5, True), (8, 0, 5, False), (1, 30, 3, True), (31, 30, 30, False)]
    for tag, head, flush_tag, survives in cases:
        iface.drive_issue(
            valid=True,
            rob_tag=tag,
            op=_op("DIV"),
            src1_value=100,
            src2_value=10,
        )
        await iface.step()
        iface.clear_issue()
        for _ in range(5):
            await iface.step()
        iface.drive_partial_flush(flush_tag=flush_tag, head_tag=head)
        await iface.step()
        iface.clear_partial_flush()
        assert iface.read_div_busy() == survives, (tag, head, flush_tag)
        if survives:
            result = await wait_for_div_complete(iface)
            assert (result["tag"], result["value"]) == (tag, 10), result
        for _ in range(MAX_LATENCY):
            await iface.step()
            assert not iface.read_div_fu_complete()["valid"], (tag, "completed twice")


# ============================================================================
# A held DIV result blocks only divides, never multiplies
# ============================================================================
@cocotb.test()
async def test_held_div_result_does_not_block_mul(dut: Any) -> None:
    """An untaken DIV result stays valid and stable while MULs issue and complete."""
    iface = await setup(dut)

    iface.drive_issue(
        valid=True,
        rob_tag=4,
        op=_op("REMU"),
        src1_value=47,
        src2_value=10,
    )
    await iface.step()
    iface.clear_issue()
    for _ in range(DIV_LATENCY):
        await iface.step()
    held = iface.read_div_fu_complete()
    assert held["valid"] and (held["tag"], held["value"]) == (4, 7), held

    # MULs keep issuing, as fast as their credits allow, while the result waits.
    received = []
    issued = 0
    for _ in range(48):
        assert iface.read_div_fu_complete() == held, "the held result changed"
        assert iface.read_div_busy()
        result = iface.read_mul_fu_complete()
        if result["valid"]:
            received.append(result["tag"])
            assert result["value"] == 3 * result["tag"], result
            iface.drive_mul_accepted()
        else:
            iface.clear_mul_accepted()
        if issued < 12 and not iface.read_busy():
            iface.drive_issue(True, 10 + issued, _op("MUL"), 10 + issued, 3)
            issued += 1
        else:
            iface.clear_issue()
        await iface.step()
    iface.clear_mul_accepted()
    assert received == list(range(10, 22)), received

    iface.drive_div_accepted()
    await iface.step()
    iface.clear_div_accepted()
    assert not iface.read_div_busy()


# ============================================================================
# Partial flush on the divider's last step
# ============================================================================
@cocotb.test()
async def test_partial_flush_at_completion(dut: Any) -> None:
    """A partial flush on the edge that would end a younger DIV's last step drops it."""
    iface = await setup(dut)

    # Tag 10 is younger than the flush boundary at 5 (head=0).
    # Unsigned MSB-set dividend divided by 3 runs all 16 radix-16 steps (DIV_LATENCY).
    iface.drive_issue(
        valid=True,
        rob_tag=10,
        op=_op("DIVU"),
        src1_value=(1 << 63) | 42,
        src2_value=3,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    # These edges run all steps but the last.
    for _ in range(DIV_LATENCY - 1):
        await RisingEdge(iface.clock)

    # The partial flush is sampled on the edge that would make the result valid.
    # flush_tag=5, head=0  =>  tag 10 is younger, should be squashed.
    iface.drive_partial_flush(flush_tag=5, head_tag=0)
    await RisingEdge(iface.clock)
    iface.clear_partial_flush()
    await FallingEdge(iface.clock)
    assert not iface.read_div_busy()

    for _ in range(MAX_LATENCY):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_div_fu_complete()
        assert result["valid"] is False, (
            "DIV result should be suppressed when partial flush "
            "coincides with divider completion"
        )


# ============================================================================
# Partial flush of a held DIV result
# ============================================================================
@cocotb.test()
async def test_partial_flush_held_result(dut: Any) -> None:
    """A partial flush drops a younger held result from the next cycle on.

    On the flush cycle itself the adapter's own partial-flush check drops the result.
    """
    iface = await setup(dut)

    # Issue a DIV with tag=10 (younger than flush_tag=5 when head=0)
    iface.drive_issue(
        valid=True,
        rob_tag=10,
        op=_op("DIV"),
        src1_value=42,
        src2_value=7,
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()

    result = None
    for _ in range(MAX_LATENCY):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_div_fu_complete()
        if result["valid"]:
            break

    assert result is not None and result["valid"], (
        "DIV result should appear before flush"
    )

    # Do not take it (no i_div_accepted); the divider holds the result.
    # Partial-flush with flush_tag=5, head=0 => tag 10 is younger.
    iface.drive_partial_flush(flush_tag=5, head_tag=0)
    await RisingEdge(iface.clock)
    iface.clear_partial_flush()
    await FallingEdge(iface.clock)

    result = iface.read_div_fu_complete()
    assert result["valid"] is False, (
        "held result should be dropped after partial flush of younger tag"
    )
    assert not iface.read_div_busy(), "the flush should free the divider"

    for _ in range(5):
        await RisingEdge(iface.clock)
        await FallingEdge(iface.clock)
        result = iface.read_div_fu_complete()
        assert result["valid"] is False, "Flushed result should stay dropped"


# ============================================================================
# RV64 vectors: word forms and 64-bit corner cases.
# ============================================================================
async def _check_muldiv_op(
    dut: Any, op_name: str, src1: int, src2: int, expected: int, is_div: bool
) -> None:
    """Drive one op and wait for its completion on the multiplier or divider port."""
    iface = await setup(dut)
    iface.drive_issue(
        valid=True, rob_tag=9, op=_op(op_name), src1_value=src1, src2_value=src2
    )
    await RisingEdge(iface.clock)
    iface.clear_issue()
    if is_div:
        result = await wait_for_div_complete(iface)
    else:
        result = await wait_for_mul_complete(iface)
    assert result["value"] == expected, (
        f"{op_name}: expected 0x{expected:X}, got 0x{result['value']:X}"
    )


@cocotb.test()
async def test_rv64_mulw_wrap(dut: Any) -> None:
    """MULW wraps at 32 bits and sign-extends (high operand bits ignored)."""
    a, b = 0xFFFF_FFFF_0001_0000, 0x0001_0001
    await _check_muldiv_op(dut, "MULW", a, b, alu_model.mulw(a, b), is_div=False)


@cocotb.test()
async def test_rv64_mul_full64(dut: Any) -> None:
    """64-bit MUL carries across bit 32."""
    a, b = 0x1_0000_0001, 0x1_0000_0001
    await _check_muldiv_op(dut, "MUL", a, b, alu_model.mul(a, b), is_div=False)


@cocotb.test()
async def test_rv64_mulh_64(dut: Any) -> None:
    """MULH returns the high 64 bits of the 128-bit signed product."""
    a = 0x7FFF_FFFF_FFFF_FFFF
    b = 0x7FFF_FFFF_FFFF_FFFF
    await _check_muldiv_op(dut, "MULH", a, b, alu_model.mulh(a, b), is_div=False)


@cocotb.test()
async def test_full_width_mul_corner_cross_product(dut: Any) -> None:
    """Compare full-width products across tile boundaries and MULW carry limits.

    Issue whenever credits allow and accept each result immediately so
    adjacent products pass through the pipeline together.
    """
    iface = await setup(dut)
    rng = random.Random(0x5167)
    corners = (
        0,
        1,
        2,
        3,
        (1 << 64) - 1,
        (1 << 64) - 2,
        1 << 63,
        (1 << 63) + 1,
        (1 << 63) - 1,
        0x8000_0000,
        0xFFFF_FFFF,
        1 << 32,
        (1 << 27) - 1,
        1 << 27,
        (1 << 35) - 1,
        1 << 54,
        rng.getrandbits(64) | (1 << 63),
        rng.getrandbits(63),
    )
    # The first two low sums are 127 and 128. Selecting the incremented
    # upper sum changes the word sign. The last pair makes all three
    # 15-bit terms 0x7fff and the low sum 254.
    pending = [
        ("MULW", 0x8001, 0x8001_FFF9),
        ("MULW", 0x8001, 0x8003_FFF9),
        ("MULW", 0xDB6E_8001, 0xFFFF_FFF9),
    ]
    pending.extend(
        (name, a, b)
        for name in ("MUL", "MULH", "MULHSU", "MULHU")
        for a in corners
        for b in corners
    )
    expected: dict[int, tuple[str, int, int, int]] = {}
    tag = 0
    for _cycle in range(8 * len(pending)):
        iface.clear_mul_accepted()
        result = iface.read_mul_fu_complete()
        if result["valid"]:
            assert result["tag"] in expected, ("unissued completion", result)
            name, a, b, want = expected.pop(result["tag"])
            assert result["value"] == want, (
                f"{name} 0x{a:X} * 0x{b:X}: expected 0x{want:X}, "
                f"got 0x{result['value']:X}"
            )
            iface.drive_mul_accepted()
        iface.clear_issue()
        if pending:
            name, a, b = pending[0]
            iface.drive_issue(False, tag, _op(name), a, b)
            await Timer(1, unit="ns")
            if not iface.read_busy():
                assert tag not in expected
                expected[tag] = (name, a, b, getattr(alu_model, name.lower())(a, b))
                iface.drive_issue(True, tag, _op(name), a, b)
                pending.pop(0)
                tag = (tag + 1) % 16
        await iface.step()
        if not pending and not expected:
            break
    else:
        raise AssertionError(("lost completion", len(pending), expected))


@cocotb.test()
async def test_rv64_divw_overflow(dut: Any) -> None:
    """DIVW INT32_MIN / -1 returns sext32(INT32_MIN)."""
    a, b = 0x8000_0000, 0xFFFF_FFFF
    await _check_muldiv_op(dut, "DIVW", a, b, alu_model.divw(a, b), is_div=True)


@cocotb.test()
async def test_rv64_divuw_by_zero(dut: Any) -> None:
    """DIVUW by zero returns all-ones (sext32 of 2^32-1)."""
    await _check_muldiv_op(dut, "DIVUW", 5, 0, alu_model.divuw(5, 0), is_div=True)


@cocotb.test()
async def test_rv64_remw_negative(dut: Any) -> None:
    """REMW follows the dividend sign at word width."""
    a, b = 0xFFFF_FFF9, 5  # -7 rem 5 = -2
    await _check_muldiv_op(dut, "REMW", a, b, alu_model.remw(a, b), is_div=True)


@cocotb.test()
async def test_rv64_remuw_high_ignored(dut: Any) -> None:
    """REMUW ignores the operands' high words."""
    a, b = 0xDEAD_BEEF_0000_0007, 0x5555_5555_0000_0003
    await _check_muldiv_op(dut, "REMUW", a, b, alu_model.remuw(a, b), is_div=True)


@cocotb.test()
async def test_rv64_div64_overflow(dut: Any) -> None:
    """64-bit DIV INT64_MIN / -1 overflow case."""
    a = 0x8000_0000_0000_0000
    b = 0xFFFF_FFFF_FFFF_FFFF
    await _check_muldiv_op(dut, "DIV", a, b, alu_model.div(a, b), is_div=True)


@cocotb.test()
async def test_word_latency_and_hold(dut: Any) -> None:
    """Word results arrive at the selected latency and stay stable until accepted."""
    iface = await setup(dut)
    for name, latency in WORD_LATENCIES:
        await iface.reset()
        # Low word 0x8000_0000 has magnitude 2^31 for both signed DIVW and unsigned
        # REMUW; dividing by 3 exercises the full 11-step word recurrence.
        a = 0x1234_5678_8000_0000
        b = (
            0xDEAD_BEEF_0000_0003
            if name in ("DIVW", "REMUW")
            else 0xDEAD_BEEF_FFFF_FFFE
        )
        expected = getattr(alu_model, name.lower())(a, b)
        read = (
            iface.read_mul_fu_complete
            if name in ("MULW", "CLMUL", "CLMULH", "CLMULR")
            else iface.read_div_fu_complete
        )
        iface.drive_issue(True, 7, _op(name), a, b)
        await iface.step()
        iface.clear_issue()
        assert not read()["valid"]
        for elapsed in range(1, latency + 1):
            await iface.step()
            result = read()
            assert result["valid"] == (elapsed == latency), (name, elapsed, result)
        assert (result["tag"], result["value"]) == (7, expected)
        for _ in range(8):
            await iface.step()
            assert read() == result
        if name in ("MULW", "CLMUL", "CLMULH", "CLMULR"):
            iface.drive_mul_accepted()
        else:
            iface.drive_div_accepted()
        await iface.step()
        assert not read()["valid"]


@cocotb.test()
async def test_word_completion_slot_collision(dut: Any) -> None:
    """A short multiply waits exactly when an earlier one completes in its cycle.

    Present a short multiply three, four and five cycles behind a full-width
    one, and a carry-less multiply one and two cycles behind a MULW, and the
    other way around. Repeat with the earlier multiply squashed a cycle before
    that, which frees its slot, and in that same cycle, when the slot counts as
    taken.
    """
    iface = await setup(dut)
    a, b = 0xFFFF_FFFF_8000_0005, 0x1234_5678_0000_0003
    stalls = 0
    for (first, second, gaps), squash in product(
        (
            ("MULH", "MUL", (1, 2, 3)),
            ("MULHU", "MUL", (1, 2, 3)),
            ("MULW", "MUL", (1, 2)),
            ("MUL", "MULW", (2, 3, 4)),
            ("MUL", "CLMUL", (2, 3, 4)),
            ("MULH", "MULW", (3, 4, 5)),
            ("MULHU", "CLMUL", (3, 4, 5)),
            ("MULW", "CLMULH", (1, 2)),
            ("CLMULH", "MULW", (1, 2)),
        ),
        (None, -1, 0),
    ):
        for gap in gaps:
            await iface.reset()
            collides = MUL_LATENCIES[first] == gap + MUL_LATENCIES[second]
            wait = int(collides and squash != -1)
            stalls += wait
            # The result FIFO adds a cycle after the product. The squashed
            # multiply is the younger of the two.
            expected = [(gap + wait + MUL_LATENCIES[second] + 1, 2, second)]
            # A short product may have reached the FIFO by the flush edge.
            # We sample its head before applying this cycle's flush.
            first_due = MUL_LATENCIES[first] + 1
            if squash is None or first_due <= gap + squash:
                expected.append((first_due, 10, first))
            received = []
            for cycle in range(16):
                iface.clear_issue()
                iface.clear_partial_flush()
                iface.clear_mul_accepted()
                result = iface.read_mul_fu_complete()
                if result["valid"]:
                    received.append((cycle, result["tag"], result["value"]))
                    iface.drive_mul_accepted()
                if cycle == 0:
                    iface.drive_issue(True, 10, _op(first), a, b)
                if squash is not None and cycle == gap + squash:
                    iface.drive_partial_flush(flush_tag=5, head_tag=0)
                if gap <= cycle <= gap + wait:
                    # The RS holds its registered opcode even when ready masks valid.
                    iface.drive_issue(False, 2, _op(second), a, b)
                    await Timer(1, unit="ns")
                    busy = iface.read_busy()
                    assert busy == (cycle < gap + wait), (first, second, gap, squash)
                    iface.drive_issue(not busy, 2, _op(second), a, b)
                await iface.step()
            assert received == [
                (cycle, tag, getattr(alu_model, name.lower())(a, b))
                for cycle, tag, name in sorted(expected)
            ], (first, second, gap, squash)
    assert stalls


@cocotb.test()
async def test_mul_low_latency_and_back_to_back(dut: Any) -> None:
    """Verify exact 64-bit MUL latency, corner products, and back-to-back throughput."""
    iface = await setup(dut)
    corners = (
        (0x8000_0000_0000_0000, 0xFFFF_FFFF_FFFF_FFFF),
        (0xFFFF_FFFF_FFFF_FFFF, 0xFFFF_FFFF_FFFF_FFFF),
        (0x7FFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0001),
        (0xFEDC_BA98_7654_3210, 0x8123_4567_89AB_CDEF),
    )
    mul_latency = MUL_LATENCIES["MUL"]
    # Single MUL arrives at mul_latency + 1 (buffered FIFO adds one cycle).
    for idx, (a, b) in enumerate(corners):
        await iface.reset()
        iface.drive_issue(True, idx + 1, _op("MUL"), a, b)
        await iface.step()
        iface.clear_issue()
        for elapsed in range(1, mul_latency + 2):
            result = iface.read_mul_fu_complete()
            assert result["valid"] == (elapsed == mul_latency + 1), (
                idx,
                elapsed,
                result,
            )
            if result["valid"]:
                assert (result["tag"], result["value"]) == (
                    idx + 1,
                    alu_model.mul(a, b),
                )
            await iface.step()

    # Four back-to-back MULs stream with zero stalls and complete consecutively.
    await iface.reset()
    iface.drive_mul_accepted()
    received = []
    for cycle in range(mul_latency + 7):
        result = iface.read_mul_fu_complete()
        if result["valid"]:
            received.append((cycle, result["tag"], result["value"]))
        if cycle < len(corners):
            a, b = corners[cycle]
            iface.drive_issue(False, 10 + cycle, _op("MUL"), a, b)
            await Timer(1, unit="ns")
            assert not iface.read_busy(), (cycle, "unexpected busy on back-to-back MUL")
            iface.drive_issue(True, 10 + cycle, _op("MUL"), a, b)
        else:
            iface.clear_issue()
        await iface.step()
    assert received == [
        (mul_latency + 1 + i, 10 + i, alu_model.mul(a, b))
        for i, (a, b) in enumerate(corners)
    ], received


@cocotb.test()
async def test_mixed_word_full_random_backpressure(dut: Any) -> None:
    """Check that each mixed-width operation completes once on the correct port.

    Accept results with probability 1/4 until all operations have issued,
    then drain them. Issue divides only while o_div_busy is low.
    """
    iface = await setup(dut)
    rng = random.Random(0x6432)
    names = (
        "MUL",
        "MULH",
        "MULHSU",
        "MULHU",
        "MULW",
        "CLMUL",
        "CLMULH",
        "CLMULR",
        "DIV",
        "DIVU",
        "REM",
        "REMU",
        "DIVW",
        "DIVUW",
        "REMW",
        "REMUW",
    )
    corners = (0, 1, 0xFFFF_FFFF, 0x8000_0000, (1 << 64) - 1, 1 << 63)
    for _batch in range(24):
        expected: dict[int, tuple[bool, int]] = {}
        pending = []
        for tag in range(16):
            name = rng.choice(names)
            a, b = (
                rng.choice(corners) if rng.randrange(3) == 0 else rng.getrandbits(64)
                for _ in range(2)
            )
            pending.append((tag, name, a, b))
        for cycle in range(4000):
            iface.clear_mul_accepted()
            iface.clear_div_accepted()
            for is_mul, read, accept in (
                (True, iface.read_mul_fu_complete, iface.drive_mul_accepted),
                (False, iface.read_div_fu_complete, iface.drive_div_accepted),
            ):
                result = read()
                if result["valid"]:
                    tag = result["tag"]
                    assert tag in expected, ("duplicate or unissued", result)
                    assert (is_mul, result["value"]) == expected[tag], (tag, result)
                    if rng.randrange(4) == 0 or not pending:
                        del expected[tag]
                        accept()
            iface.clear_issue()
            if pending:
                tag, name, a, b = pending[0]
                iface.drive_issue(False, tag, _op(name), a, b)
                await Timer(1, unit="ns")
                is_div = name.startswith(("DIV", "REM"))
                if not iface.read_busy() and not (is_div and iface.read_div_busy()):
                    expected[tag] = (
                        not is_div,
                        getattr(alu_model, name.lower())(a, b),
                    )
                    iface.drive_issue(True, tag, _op(name), a, b)
                    pending.pop(0)
            await iface.step()
            if not expected and not pending:
                break
        else:
            raise AssertionError(("lost completion", pending, expected, cycle))
        iface.clear_mul_accepted()
        iface.clear_div_accepted()
        for _ in range(MAX_LATENCY):
            await iface.step()
            assert not iface.read_mul_fu_complete()["valid"]
            assert not iface.read_div_fu_complete()["valid"]


@cocotb.test()
async def test_word_flush_every_pipeline_position(dut: Any) -> None:
    """Kill a short operation on its issue cycle, in flight, as it completes, or held."""
    iface = await setup(dut)
    for name, latency in WORD_LATENCIES:
        for full_flush in (False, True):
            for flush_delay in range(latency + 3):
                await iface.reset()
                iface.drive_issue(True, 10, _op(name), 0xDEAD_BEEF_8000_0000, 3)
                if flush_delay:
                    await iface.step()
                    iface.clear_issue()
                    for _ in range(flush_delay - 1):
                        await iface.step()
                if full_flush:
                    iface.drive_flush()
                else:
                    iface.drive_partial_flush(flush_tag=5, head_tag=0)
                await iface.step()
                iface.clear_issue()
                iface.clear_flush()
                iface.clear_partial_flush()
                for _ in range(MAX_LATENCY):
                    assert not iface.read_mul_fu_complete()["valid"]
                    assert not iface.read_div_fu_complete()["valid"]
                    await iface.step()
                assert not iface.read_busy() and not iface.read_div_busy()


@cocotb.test()
async def test_carryless_products(dut: Any) -> None:
    """Check each monomial pair, dense operands, and full-width random products."""
    iface = await setup(dut)
    rng = random.Random(0xBC)
    corners = (0, 1, 1 << 63, (1 << 64) - 1, 0xAAAAAAAAAAAAAAAA, 0x5555555555555555)
    cases = [(1 << a, 1 << b) for a in range(64) for b in range(64)]
    cases += [(a, b) for a in corners for b in corners]
    cases += [(rng.getrandbits(64), rng.getrandbits(64)) for _ in range(128)]
    for name in ("CLMUL", "CLMULH", "CLMULR"):
        for a, b in cases:
            iface.drive_issue(True, 3, _op(name), a, b)
            await iface.step()
            iface.clear_issue()
            result = await wait_for_mul_complete(iface)
            assert (result["tag"], result["value"], result["exception"]) == (
                3,
                getattr(alu_model, name.lower())(a, b),
                False,
            ), (name, a, b, result)


@cocotb.test()
async def test_carryless_mixed_flush_and_tag_reuse(dut: Any) -> None:
    """Preserve older mixed completions and discard younger results before tag reuse."""
    iface = await setup(dut)
    for old_name in ("CLMUL", "CLMULH", "CLMULR"):
        for full_flush in (False, True):
            for delay in range(7):
                await iface.reset()
                expected = {}
                for tag, name in (
                    (30, old_name),
                    (31, "MULH"),
                    (0, "CLMULH"),
                    (1, "MULW"),
                ):
                    a, b = 0xFEDCBA9876543210 ^ tag, 0xA5A5A5A5A5A5A5A5
                    iface.drive_issue(False, tag, _op(name), a, b)
                    await Timer(1, unit="ns")
                    for _ in range(10):
                        if not iface.read_busy():
                            break
                        await iface.step()
                    assert not iface.read_busy()
                    iface.drive_issue(True, tag, _op(name), a, b)
                    if tag in (30, 31) and not full_flush:
                        expected[tag] = getattr(alu_model, name.lower())(a, b)
                    await iface.step()
                    iface.clear_issue()
                for _ in range(delay):
                    await iface.step()
                if full_flush:
                    iface.drive_flush()
                else:
                    iface.drive_partial_flush(31, 30)
                await iface.step()
                iface.clear_flush()
                iface.clear_partial_flush()
                reused = False
                for _ in range(MAX_LATENCY):
                    iface.clear_mul_accepted()
                    result = iface.read_mul_fu_complete()
                    if result["valid"]:
                        assert result["tag"] in expected, (
                            old_name,
                            full_flush,
                            delay,
                            result,
                        )
                        assert result["value"] == expected.pop(result["tag"])
                        iface.drive_mul_accepted()
                    iface.clear_issue()
                    if not reused:
                        iface.drive_issue(
                            False, 0, _op("CLMULR"), 1 << 63, 0x123456789ABCDEF0
                        )
                        await Timer(1, unit="ns")
                        if not iface.read_busy():
                            expected[0] = 0x123456789ABCDEF0
                            iface.drive_issue(
                                True, 0, _op("CLMULR"), 1 << 63, expected[0]
                            )
                            reused = True
                    await iface.step()
                assert reused and not expected, (old_name, full_flush, delay, expected)


@cocotb.test()
async def test_carryless_pipeline_and_divide_recovery(dut: Any) -> None:
    """Flush each carry-less stage beside an older busy or held divide result."""
    iface = await setup(dut)
    for name in ("CLMUL", "CLMULH", "CLMULR"):
        for delay in range(4):
            for div_held in (False, True):
                for full_flush, flush_tag in ((False, 31), (False, 0), (True, 31)):
                    await iface.reset()
                    younger_tag = (flush_tag + 1) % 32
                    a, b = 0xFEDCBA9876543210, 0xA5A5A5A5A5A5A5A5
                    iface.drive_issue(True, 30, _op("DIVU"), a, 37)
                    await iface.step()
                    iface.clear_issue()
                    if div_held:
                        for _ in range(MAX_LATENCY):
                            await iface.step()
                        assert iface.read_div_fu_complete()["valid"]
                    else:
                        assert iface.read_div_busy()
                    expected = (
                        {}
                        if full_flush
                        else {
                            30: (False, alu_model.divu(a, 37)),
                            31: (True, getattr(alu_model, name.lower())(a, b)),
                        }
                    )
                    iface.drive_issue(True, 31, _op(name), a, b)
                    for cycle in range(delay):
                        await iface.step()
                        iface.clear_issue()
                        if cycle == 0 and delay > 1:
                            iface.drive_issue(True, younger_tag, _op("CLMUL"), a, 3)
                    if full_flush:
                        iface.drive_flush()
                    else:
                        iface.drive_partial_flush(flush_tag, 30)
                    await iface.step()
                    iface.clear_issue()
                    iface.clear_flush()
                    iface.clear_partial_flush()
                    pending = [(younger_tag, "CLMULR", 1 << 63, 0x123456789ABCDEF0)]
                    if full_flush:
                        pending.append((30, "DIVU", 1009, 37))
                    for cycle in range(3 * MAX_LATENCY):
                        iface.clear_mul_accepted()
                        iface.clear_div_accepted()
                        for is_mul, result, accept, period in (
                            (
                                True,
                                iface.read_mul_fu_complete(),
                                iface.drive_mul_accepted,
                                3,
                            ),
                            (
                                False,
                                iface.read_div_fu_complete(),
                                iface.drive_div_accepted,
                                5,
                            ),
                        ):
                            if result["valid"]:
                                tag = result["tag"]
                                assert tag in expected, (name, delay, div_held, result)
                                assert (is_mul, result["value"]) == expected[tag]
                                if cycle >= 10 and cycle % period == 0:
                                    del expected[tag]
                                    accept()
                        iface.clear_issue()
                        if pending:
                            tag, op, src1, src2 = pending[0]
                            iface.drive_issue(False, tag, _op(op), src1, src2)
                            await Timer(1, unit="ns")
                            is_div = op == "DIVU"
                            if not iface.read_busy() and not (
                                is_div and iface.read_div_busy()
                            ):
                                expected[tag] = (
                                    not is_div,
                                    getattr(alu_model, op.lower())(src1, src2),
                                )
                                iface.drive_issue(True, tag, _op(op), src1, src2)
                                pending.pop(0)
                        await iface.step()
                    assert not pending and not expected, (
                        name,
                        delay,
                        div_held,
                        full_flush,
                        flush_tag,
                        pending,
                        expected,
                    )


def _exception_pairs(
    width: int, signed: bool
) -> list[tuple[str, int, int, str, int, int]]:
    """Pair exact divisors with products carrying across DSP tile boundaries."""
    sign = 1 << (width - 1)
    large = sign - 1 if signed else 2 * sign - 1
    near = 1 << 17
    return [
        ("min/-1", sign, -1, "MULHU", (1 << 54) - 1, (1 << 35) - 1),
        ("zero", sign + 3, 0, "MULH", (1 << 63) - 1, (1 << 63) - 1),
        ("smaller", -near if signed else near, near + 1, "MULW", 0x7FFFFFFF, 3),
        (
            "larger",
            near,
            1 - near if signed else near - 1,
            "MULHSU",
            -(1 << 35) - 1,
            (1 << 54) + 1,
        ),
        ("power-1", large, near - 1, "MUL", (1 << 27) - 1, (1 << 35) + 1),
        ("power+1", large, near + 1, "CLMULH", (1 << 63) + 1, (1 << 54) - 1),
        ("pow2", large, 1 << 4, "MULH", (1 << 63) - 1, (1 << 63) - 1),
        ("div1", large, 1, "MULW", 0xFFFFFFFD, 0x80000001),
        ("long", large, 3, "MULW", 0xFFFFFFFD, 0x80000001),
    ]


@cocotb.test()
async def test_exceptional_completion_races(dut: Any) -> None:
    """Align short or long divide and multiply outputs, then stall or kill.

    All issue offsets come from operand magnitudes, memo state, and configured
    pipeline lengths. Include kills on either side of the memo write.
    No DUT done signal is used to decide when to flush.
    """
    iface = await setup(dut)
    rng = random.Random(cocotb.RANDOM_SEED)
    mask64 = (1 << 64) - 1
    pairs = []
    for width, signed, remainder in product((32, 64), (True, False), (True, False)):
        div = (
            ("REM" if remainder else "DIV")
            + ("" if signed else "U")
            + ("W" if width == 32 else "")
        )
        for shape, a, b, mul, x, y in _exception_pairs(width, signed):
            noise = [rng.getrandbits(32) for _ in range(4)]
            for invert in range(2 if width == 32 or mul == "MULW" else 1):
                operands = [a, b, x, y]
                for i, value in enumerate(operands):
                    word = width == 32 if i < 2 else mul == "MULW"
                    if word:
                        high = noise[i] ^ (0xFFFFFFFF if invert else 0)
                        operands[i] = high << 32 | (value & 0xFFFFFFFF)
                    else:
                        operands[i] = value & mask64
                dividend, divisor, mx, my = operands
                op = Operation(dividend, divisor, signed, width == 32, remainder)
                races = [("mul-first", 0), ("div-first", 0)]
                # A flush at due-1 can coincide with a fast divide, a
                # memo hit or the issue of a one-cycle multiply.
                races.extend(product(("kill-mul", "kill-div", "full"), (-1, 0, 1)))
                for race, delay in races:
                    key = (div, shape, mul, invert, race, delay)
                    pairs.append((key, op, mx, my))

    rng.shuffle(pairs)

    # A six-cycle DIVUW ties MULHU in either multiplier configuration.
    # Use a fresh key. Kill on the first held edge, repeat and kill one
    # edge later, then read the cached remainder with the same magnitudes.
    for div, race, delay in (
        ("DIVUW", "full", 0),
        ("DIVUW", "kill-div", 1),
        ("REMUW", "div-first", 0),
    ):
        op = Operation(0xFFFF_FFFF, 0x1_FFFD, False, True, div == "REMUW")
        pairs.append(((div, "memo", "MULHU", 0, race, delay), op, mask64, mask64))

    bins = CheckedBins(
        "mixed issue", ((p[0], port) for p in pairs for port in ("mul", "div"))
    )
    in_flight_kills = suppressed = same_edge_mul = simultaneous = memo_hits = 0
    memo: tuple[int, int] | None = None
    for key, op, mx, my in pairs:
        div, _, mul, _, race, delay = key
        a_mag, b_mag, _, _, _ = operand_classification(op, XLEN)
        cold_latency, _ = expected_latency(op, XLEN, memo=None)
        div_latency, writes_memo = expected_latency(op, XLEN, memo=memo)
        if cold_latency > 1 and div_latency == 1:
            memo_hits += 1
        mul_latency = MUL_LATENCIES[mul]
        # Equal latencies share one issue port. Start the divide first
        # and hold its result until the multiply reaches the FIFO.
        due = max(div_latency, mul_latency) + int(div_latency == mul_latency)
        div_issue = 0 if div_latency == mul_latency else due - div_latency
        mul_issue = due - mul_latency
        ready = {"div": div_issue + div_latency, "mul": due}
        # The younger operation wraps across a branch at tag 31. Its age
        # need not match its issue order.
        mul_tag, div_tag = (0, 30) if race == "kill-mul" else (30, 0)
        flush = due + delay if race in ("kill-mul", "kill-div", "full") else None
        expected = {
            "mul": (mul_tag, getattr(alu_model, mul.lower())(mx, my)),
            "div": (div_tag, reference(op, XLEN)),
        }
        take = {"mul": due + 2, "div": due + 5}
        if race == "div-first":
            take["mul"], take["div"] = take["div"], take["mul"]
        drop = {port for port in take if race in ("kill-" + port, "full")}
        suppress_div = "div" in drop and div_issue == flush
        seen: dict[str, list[int]] = {"mul": [], "div": []}
        for cycle in range(due + 9):
            iface.clear_mul_accepted()
            iface.clear_div_accepted()
            iface.clear_issue()
            if cycle == flush:
                if "div" in drop:
                    assert iface.read_div_busy() == (not suppress_div), (key, cycle)
                if race == "full":
                    iface.drive_flush()
                else:
                    iface.drive_partial_flush(31, 30)
            issue = None
            if cycle == div_issue:
                issue = ("div", div_tag, div, op.dividend, op.divisor)
            if cycle == mul_issue:
                issue = ("mul", mul_tag, mul, mx, my)
            if issue is not None:
                port, tag, name, a, b = issue
                iface.drive_issue(False, tag, _op(name), a, b)
                await Timer(1, unit="ns")
                assert not iface.read_busy(), (key, cycle)
                if port == "div":
                    assert not iface.read_div_busy(), (key, cycle)
                iface.drive_issue(True, tag, _op(name), a, b)
            if cycle == take["mul"] and "mul" not in drop:
                iface.drive_mul_accepted()
            if cycle == take["div"] and "div" not in drop:
                iface.drive_div_accepted()
            await iface.step()
            if issue is not None:
                bins.accept((key, issue[0]))
            iface.clear_flush()
            iface.clear_partial_flush()
            for port, result in (
                ("mul", iface.read_mul_fu_complete()),
                ("div", iface.read_div_fu_complete()),
            ):
                end = flush if port in drop else take[port]
                assert end is not None
                if port == "div":
                    assert iface.read_div_busy() == (div_issue <= cycle < end), (
                        key,
                        cycle,
                    )
                assert result["valid"] == (ready[port] <= cycle < end), (
                    key,
                    cycle,
                    result,
                )
                if result["valid"]:
                    assert (result["tag"], result["value"]) == expected[port], (
                        key,
                        cycle,
                        result,
                    )
                    assert not result["exception"] and not result["fp_flags"]
                    seen[port].append(cycle)
            if cycle == due and all(seen.values()):
                simultaneous += 1
        # The first edge in DONE stores the magnitudes unless killed.
        # With equal latencies DIV finishes one cycle before MUL. A flush
        # at due + 1 then drops the held result after the memo was written.
        capture = ready["div"] + 1
        if writes_memo and (
            "div" not in drop or (flush is not None and capture < flush)
        ):
            memo = (a_mag, b_mag)
        for port in take:
            end = flush if port in drop else take[port]
            assert end is not None
            bins.check((key, port), seen[port], list(range(ready[port], end)))
            if port in drop:
                if port == "div" and suppress_div:
                    suppressed += 1
                elif port == "mul" and mul_issue == flush:
                    same_edge_mul += 1
                else:
                    in_flight_kills += 1
    assert simultaneous and in_flight_kills
    assert suppressed > 0, "no divide start suppressed on a flush edge"
    if min(MUL_LATENCIES.values()) == 1:
        assert same_edge_mul > 0, "no multiply killed on its issue edge"
    cocotb.log.info(
        "Simultaneous results=%d in-flight kills=%d suppressed starts=%d "
        "multiply issue kills=%d taken=%d memo_hits=%d",
        simultaneous,
        in_flight_kills,
        suppressed,
        same_edge_mul,
        len(pairs) * 2 - in_flight_kills - suppressed - same_edge_mul,
        memo_hits,
    )
    bins.finish()


# ============================================================================
# RVY: the capability unit behind MUL_RS, completing on the divider's port
# ============================================================================
if RVY:
    _cap = rvy_cap_model
    _MASK64 = (1 << 64) - 1
    _next_tag = [0]

    async def _cap_op(
        iface: IntMulDivShimInterface,
        name: str,
        src1: int = 0,
        src2: int = 0,
        imm: int | None = None,
    ) -> int:
        """Issue one capability-unit operation and return its whole result."""
        _next_tag[0] = (_next_tag[0] + 1) % 32
        tag = _next_tag[0]
        iface.drive_issue(
            valid=True,
            rob_tag=tag,
            op=_op(name),
            src1_value=src1,
            src2_value=src2,
            imm=imm or 0,
            use_imm=imm is not None,
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        result = await wait_for_div_complete(iface)
        assert result["tag"] == tag, f"{name}: tag {result['tag']} != {tag}"
        assert not result["exception"], f"{name} raised an exception"
        return int(result["value"])

    def _check_wellformed(name: str, value: int) -> None:
        """Check that a result carries the derived fields of its own metadata."""
        expect = _cap.pack(_cap.addr_of(value), _cap.meta_of(value), _cap.tag_of(value))
        assert value == expect, f"{name}: derived fields {value:#x} != {expect:#x}"

    @cocotb.test()
    async def test_rvy_yhir_reads_metadata(dut: Any) -> None:
        """YHIR returns the metadata bits unchanged, as an integer, for any capability."""
        iface = await setup(dut)
        sealed = _cap.ROOT_META | (1 << _cap.CT_BIT)
        patterns = (
            _cap.ROOT_META,
            0,
            sealed,
            # Reserved bits and the reserved P bit set: fails integrity.
            0x0FE0_17FF_F000_0000,
            _cap.ROOT_META | (1 << _cap.P_BIT),
            _cap.P_INVALID_META,
            # An exponent-0 capability (EF = 1) with T and B low bits in TE/BE.
            (_cap.ROOT_META & ~0x7FF_FFFF)
            | (1 << 26)
            | (0x155 << 17)
            | (0x5 << 14)
            | 0x2AA,
            # Negative exponent: malformed bounds.
            (_cap.ROOT_META & ~0x7FF_FFFF) | (0x7 << 14) | 0x7,
            _MASK64,
        )
        for meta in patterns:
            for tag in (False, True):
                value = await _cap_op(iface, "YHIR", _cap.pack(0x8000_1234, meta, tag))
                assert value == meta, f"YHIR({meta:#x}) = {value:#x}"
        # YHIW writes exactly what YHIR reads back, and never a tag.
        for meta in patterns:
            written = await _cap_op(
                iface, "YHIW", _cap.pack(0x4000, _cap.ROOT_META), meta
            )
            assert written == _cap.pack(0x4000, meta, False), f"YHIW {written:#x}"
            assert await _cap_op(iface, "YHIR", written) == meta

    @cocotb.test()
    async def test_rvy_inspection(dut: Any) -> None:
        """The read operations report the reference decode of their operand."""
        iface = await setup(dut)
        rng = random.Random(cocotb.RANDOM_SEED)
        root = _cap.pack(0x1_2345_6000)
        caps = [root, 0, _cap.pack(0x99, 0, False)]
        # Capabilities derived by the unit itself, at several sizes.
        for length in (1, 0x40, 0x1000, 0x1_2340, 1 << 33, (1 << 50) + 0x1000):
            caps.append(await _cap_op(iface, "YBNDSRW", root, length))
        # Arbitrary metadata: most fail integrity and decode to zero.
        for _ in range(24):
            caps.append(
                _cap.pack(
                    rng.getrandbits(64), rng.getrandbits(64), bool(rng.getrandbits(1))
                )
            )
        for cap in caps:
            addr, meta = _cap.addr_of(cap), _cap.meta_of(cap)
            d = _cap.decode(addr, meta)
            length = d.top - d.base
            assert await _cap_op(iface, "YBASER", cap) == d.base
            assert await _cap_op(iface, "YTOPR", cap) == min(d.top, _MASK64)
            assert await _cap_op(iface, "YLENR", cap) == min(length, _MASK64)
            assert await _cap_op(iface, "YPERMR", cap) == _cap.perms_word(meta)
            assert await _cap_op(iface, "YTAGR", cap) == int(_cap.tag_of(cap))
            assert await _cap_op(iface, "YTYPER", cap) == (meta >> _cap.CT_BIT) & 1
            assert await _cap_op(iface, "YEQ", cap, cap) == 1
            assert await _cap_op(iface, "YEQ", cap, cap ^ (1 << 128)) == 0

    @cocotb.test()
    async def test_rvy_set_bounds(dut: Any) -> None:
        """Set-bounds results decode to the request, exactly or rounded outwards."""
        iface = await setup(dut)
        root = _cap.pack(0x8000_0010)
        for name, base, length, imm in (
            ("YBNDSW", 0x8000_0010, 0x100, None),
            ("YBNDSW", 0x8000_0000, 0x10_0000, None),
            ("YBNDSRW", 0x8000_0010, 0x12_3457, None),
            ("YBNDSW", 0x8000_0010, 0x1000, 0x1000),
            ("YBNDSW", 0x8000_0010, 0x7F, 0x7F),
        ):
            src = _cap.pack(base)
            value = await _cap_op(iface, name, src, length, imm)
            _check_wellformed(name, value)
            d = _cap.decode(_cap.addr_of(value), _cap.meta_of(value))
            assert _cap.tag_of(value), f"{name} lost its tag"
            assert d.base <= base and d.top >= base + length
            if name != "YBNDSRW":
                assert (d.base, d.top) == (base, base + length)
        # A length that needs rounding: the exact form clears the tag.
        inexact = await _cap_op(iface, "YBNDSW", root, 0x12_3457)
        assert not _cap.tag_of(inexact)
        # Narrowing is monotonic: a request outside the source's bounds fails.
        small = await _cap_op(iface, "YBNDSW", root, 0x100)
        assert _cap.tag_of(small)
        assert not _cap.tag_of(await _cap_op(iface, "YBNDSW", small, 0x101))
        # An untagged or sealed source never yields a tag.
        assert not _cap.tag_of(await _cap_op(iface, "YBNDSW", root ^ (1 << 128), 0x100))
        sealed = await _cap_op(iface, "YSEALE", 0, root)
        assert _cap.tag_of(sealed) and await _cap_op(iface, "YTYPER", sealed) == 1
        assert not _cap.tag_of(await _cap_op(iface, "YBNDSW", sealed, 0x100))
        # YAMASK of a length is the alignment its rounded bounds need.
        # Exactly representable maximum length for each alignment and
        # the first length that rounds up to the next alignment.
        for shift in range(3, 55):
            last = 1023 << shift
            for length, bits in ((last, shift), (last + 1, shift + 1)):
                mask = await _cap_op(iface, "YAMASK", length)
                assert mask == (_MASK64 << bits) & _MASK64, (length, mask)
        assert await _cap_op(iface, "YAMASK", 4095) == _MASK64
        assert await _cap_op(iface, "YAMASK", 4096) == _MASK64 ^ 7
        mask = await _cap_op(iface, "YAMASK", 0x12_3457)
        rounded = await _cap_op(iface, "YBNDSRW", _cap.pack(0x8000_0000), 0x12_3457)
        d = _cap.decode(_cap.addr_of(rounded), _cap.meta_of(rounded))
        assert d.base & ~mask & _MASK64 == 0 and (d.top - d.base) & ~mask & _MASK64 == 0

    @cocotb.test()
    async def test_rvy_permissions_and_sealing(dut: Any) -> None:
        """YPERMC, YSEALE, YUNSEALS, YBLD and YSS follow their tag rules."""
        iface = await setup(dut)
        root = _cap.pack(0x2000)
        # Clearing W also clears SL, which depends on it; the tag stays.
        no_w = await _cap_op(iface, "YPERMC", root, 1 << _cap.PERM_W)
        _check_wellformed("YPERMC", no_w)
        assert _cap.tag_of(no_w)
        perms = await _cap_op(iface, "YPERMR", no_w)
        assert perms == _cap.perms_word(_cap.ROOT_META) & ~(
            (1 << _cap.PERM_W) | (1 << _cap.PERM_SL)
        )
        # A source failing integrity: no tag, no permissions, and G cleared.
        bad_meta = _cap.ROOT_META | (1 << 30)
        bad = await _cap_op(iface, "YPERMC", _cap.pack(0x2000, bad_meta), 0)
        assert not _cap.tag_of(bad)
        assert (_cap.meta_of(bad) >> _cap.G_BIT) & 1 == 0, "G survived a malformed cs1"
        assert (_cap.meta_of(bad) >> _cap.AP_LO) & 0xFF == 0
        assert (_cap.meta_of(bad) >> 60) == 0
        # P alone makes a capability fail integrity: the reserved bit, or with
        # Zyhybrid P without X.
        with_p = _cap.pack(0x2000, _cap.P_INVALID_META)
        assert not _cap.tag_of(await _cap_op(iface, "YPERMC", with_p, 0))
        assert await _cap_op(iface, "YPERMR", with_p) == _cap.PERM_ONES
        # Sealing; a sealed capability keeps its tag through YPERMC only if no
        # permission changes (G may).
        sealed = await _cap_op(iface, "YSEALE", 0, no_w)
        assert _cap.tag_of(sealed)
        assert not _cap.tag_of(await _cap_op(iface, "YSEALE", 0, sealed))
        assert _cap.tag_of(await _cap_op(iface, "YPERMC", sealed, 1 << _cap.PERM_G))
        assert not _cap.tag_of(await _cap_op(iface, "YPERMC", sealed, 1 << _cap.PERM_R))
        # Unsealing needs an unsealed superset authority.
        unsealed = await _cap_op(iface, "YUNSEALS", root, sealed)
        assert unsealed == no_w
        assert not _cap.tag_of(await _cap_op(iface, "YUNSEALS", no_w, root | 0))
        small = await _cap_op(iface, "YBNDSW", no_w, 0x40)
        assert not _cap.tag_of(await _cap_op(iface, "YUNSEALS", small, sealed))
        # Subset and build.
        assert await _cap_op(iface, "YSS", root, small) == 1
        assert await _cap_op(iface, "YSS", small, root) == 0
        assert await _cap_op(iface, "YSS", root, small ^ (1 << 128)) == 0
        rebuilt = await _cap_op(iface, "YBLD", root, small ^ (1 << 128))
        assert rebuilt == small
        assert not _cap.tag_of(await _cap_op(iface, "YBLD", small, root ^ (1 << 128)))
        # YBLD never grants a tag to a capability failing integrity.
        forged = _cap.pack(0x2000, _cap.P_INVALID_META, False)
        assert not _cap.tag_of(await _cap_op(iface, "YBLD", root, forged))

    if RVY_HYBRID:

        @cocotb.test()
        async def test_rvy_ypermc_keeps_the_pointer_mode_with_x(dut: Any) -> None:
            """With Zyhybrid, YPERMC keeps P while X stays and clears it with X."""
            iface = await setup(dut)
            root = _cap.pack(0x2000)
            assert (_cap.meta_of(root) >> _cap.P_BIT) & 1, (
                "the root is not in integer pointer mode"
            )
            no_w = await _cap_op(iface, "YPERMC", root, 1 << _cap.PERM_W)
            _check_wellformed("YPERMC", no_w)
            assert _cap.tag_of(no_w) and (_cap.meta_of(no_w) >> _cap.P_BIT) & 1
            no_x = await _cap_op(iface, "YPERMC", root, 1 << _cap.PERM_X)
            _check_wellformed("YPERMC", no_x)
            assert _cap.tag_of(no_x)
            assert (_cap.meta_of(no_x) >> _cap.P_BIT) & 1 == 0, "P survived X"
            assert (_cap.meta_of(no_x) >> (_cap.AP_LO + _cap.AP_ASR)) & 1 == 0
            # A capability in capability mode stays there.
            cap_mode = _cap.pack(0x2000, _cap.ROOT_META & ~(1 << _cap.P_BIT))
            kept = await _cap_op(iface, "YPERMC", cap_mode, 1 << _cap.PERM_W)
            assert _cap.tag_of(kept) and (_cap.meta_of(kept) >> _cap.P_BIT) & 1 == 0
            # P without X fails integrity, so YPERMC clears it with the tag.
            bad = await _cap_op(
                iface, "YPERMC", _cap.pack(0x2000, _cap.P_INVALID_META), 0
            )
            assert not _cap.tag_of(bad) and (_cap.meta_of(bad) >> _cap.P_BIT) & 1 == 0

        @cocotb.test()
        async def test_rvy_ymoder_and_ymodew(dut: Any) -> None:
            """YMODER reads and YMODEW writes the pointer mode as the model does."""
            iface = await setup(dut)
            rng = random.Random(cocotb.RANDOM_SEED)
            root = _cap.pack(0x8000_1000)
            cap_mode = _cap.pack(0x8000_1000, _cap.ROOT_META & ~(1 << _cap.P_BIT))
            no_x = await _cap_op(iface, "YPERMC", root, 1 << _cap.PERM_X)
            sealed = await _cap_op(iface, "YSEALE", 0, root)
            caps = [
                root,
                cap_mode,
                root ^ (1 << 128),
                no_x,
                sealed,
                _cap.pack(0x2000, _cap.P_INVALID_META),
                _cap.pack(0x2000, _cap.ROOT_META | (1 << 30)),
                0,
            ]
            for _ in range(16):
                caps.append(
                    _cap.pack(
                        rng.getrandbits(64),
                        rng.getrandbits(64),
                        bool(rng.getrandbits(1)),
                    )
                )
            for cap in caps:
                meta = _cap.meta_of(cap)
                mode = await _cap_op(iface, "YMODER", cap)
                assert mode == _cap.ymoder(meta), f"YMODER({cap:#x}) = {mode}"
                for rs2 in (0, 1, 2, _MASK64):
                    written = await _cap_op(iface, "YMODEW", cap, rs2)
                    _check_wellformed("YMODEW", written)
                    expect = _cap.ymodew(cap, rs2)
                    assert written == expect, (
                        f"YMODEW({cap:#x}, {rs2:#x}) = {written:#x}, not {expect:#x}"
                    )
            # The root switches to capability mode and back, keeping its tag.
            to_cap = await _cap_op(iface, "YMODEW", root, 0)
            assert _cap.tag_of(to_cap) and await _cap_op(iface, "YMODER", to_cap) == 0
            back = await _cap_op(iface, "YMODEW", to_cap, 1)
            assert back == root
            # No X: the mode cannot be set, and the tag stays.
            assert await _cap_op(iface, "YMODEW", no_x, 1) == no_x
            # Sealed: the tag is cleared and P is unchanged.
            assert await _cap_op(iface, "YMODEW", sealed, 0) == sealed ^ (1 << 128)

    @cocotb.test()
    async def test_rvy_shares_divider_port(dut: Any) -> None:
        """A divide and capability operations complete on one port, each with its tag."""
        iface = await setup(dut)
        iface.drive_issue(
            valid=True, rob_tag=3, op=_op("DIVU"), src1_value=1000, src2_value=7
        )
        await RisingEdge(iface.clock)
        iface.drive_issue(
            valid=True,
            rob_tag=4,
            op=_op("YTAGR"),
            src1_value=_cap.pack(0x10),
            src2_value=0,
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        seen = {}
        for _ in range(2):
            result = await wait_for_div_complete(iface)
            seen[result["tag"]] = int(result["value"])
        assert seen == {3: 1000 // 7, 4: 1}, seen

    @cocotb.test()
    async def test_rvy_mask_fifo_across_wrap(dut: Any) -> None:
        """Hold a mask, keep an ordinary result and kill a later mask across tag wrap."""
        iface = await setup(dut)
        for tag, op, src in (
            (31, "YAMASK", 8192),
            (0, "YHIR", _cap.pack(0x1234)),
            (1, "YAMASK", 4096),
        ):
            iface.drive_issue(
                valid=True, rob_tag=tag, op=_op(op), src1_value=src, src2_value=0
            )
            await RisingEdge(iface.clock)
            iface.clear_issue()
            await FallingEdge(iface.clock)
            assert iface.read_div_fu_complete()["valid"] == (tag == 1)
        for _ in range(3):
            result = iface.read_div_fu_complete()
            assert result["tag"] == 31 and result["value"] == _MASK64 ^ 15
            await RisingEdge(iface.clock)
            await FallingEdge(iface.clock)
        iface.drive_partial_flush(flush_tag=0, head_tag=31)
        await RisingEdge(iface.clock)
        iface.clear_partial_flush()
        for tag, value in ((31, _MASK64 ^ 15), (0, _cap.ROOT_META)):
            await FallingEdge(iface.clock)
            result = iface.read_div_fu_complete()
            assert result["valid"] and (result["tag"], result["value"]) == (tag, value)
            iface.drive_div_accepted()
            await RisingEdge(iface.clock)
            iface.clear_div_accepted()
        for _ in range(4):
            await FallingEdge(iface.clock)
            assert not iface.read_div_fu_complete()["valid"]

    @cocotb.test()
    async def test_rvy_partial_flush_drops_result(dut: Any) -> None:
        """A capability operation younger than a partial flush never completes."""
        iface = await setup(dut)
        iface.drive_issue(
            valid=True,
            rob_tag=9,
            op=_op("YTAGR"),
            src1_value=_cap.pack(0x10),
            src2_value=0,
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        iface.drive_partial_flush(flush_tag=5, head_tag=2)
        await RisingEdge(iface.clock)
        iface.clear_partial_flush()
        for _ in range(12):
            await FallingEdge(iface.clock)
            assert not iface.read_div_fu_complete()["valid"]
        assert not iface.read_busy()

    @cocotb.test()
    async def test_rvy_distinct_held_ownership_and_flush(dut: Any) -> None:
        """Hold distinct consecutive cap ops, verify tags/bounds/values, then squash only the younger."""
        iface = await setup(dut)
        root = _cap.pack(0x8000_0000)
        no_w = await _cap_op(iface, "YPERMC", root, _MASK64 ^ _cap.PERM_W)
        assert _cap.tag_of(no_w)
        p_with_w = _cap.perms_word(_cap.meta_of(root))
        p_no_w = _cap.perms_word(_cap.meta_of(no_w))
        assert p_with_w != p_no_w

        # 1. Back-to-back distinct YPERMR (with and without W) while holding the first completion.
        iface.drive_issue(
            valid=True, rob_tag=5, op=_op("YPERMR"), src1_value=root, src2_value=0
        )
        await RisingEdge(iface.clock)
        iface.drive_issue(
            valid=True, rob_tag=6, op=_op("YPERMR"), src1_value=no_w, src2_value=0
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        for _ in range(8):
            await FallingEdge(iface.clock)
            if iface.read_div_fu_complete()["valid"]:
                break
            await RisingEdge(iface.clock)
        # Hold the first result for two extra cycles before accepting.
        for _ in range(2):
            res = iface.read_div_fu_complete()
            assert res["valid"] and res["tag"] == 5 and int(res["value"]) == p_with_w
            assert not res["exception"]
            await RisingEdge(iface.clock)
            await FallingEdge(iface.clock)
        iface.drive_div_accepted()
        await RisingEdge(iface.clock)
        iface.clear_div_accepted()
        res2 = await wait_for_div_complete(iface)
        assert res2["tag"] == 6 and int(res2["value"]) == p_no_w
        assert not res2["exception"]

        # 2. Back-to-back exact YBNDSW lengths 16 and 32 while holding the first tagged result.
        iface.drive_issue(
            valid=True, rob_tag=10, op=_op("YBNDSW"), src1_value=root, src2_value=16
        )
        await RisingEdge(iface.clock)
        iface.drive_issue(
            valid=True, rob_tag=11, op=_op("YBNDSW"), src1_value=root, src2_value=32
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        for _ in range(8):
            await FallingEdge(iface.clock)
            if iface.read_div_fu_complete()["valid"]:
                break
            await RisingEdge(iface.clock)
        res_b16 = iface.read_div_fu_complete()
        assert res_b16["valid"] and res_b16["tag"] == 10
        v16 = int(res_b16["value"])
        _check_wellformed("YBNDSW16", v16)
        assert _cap.tag_of(v16), "YBNDSW(16) lost its tag"
        d16 = _cap.decode(_cap.addr_of(v16), _cap.meta_of(v16))
        assert (d16.base, d16.top) == (0x8000_0000, 0x8000_0010)
        await RisingEdge(iface.clock)
        iface.drive_div_accepted()
        await RisingEdge(iface.clock)
        iface.clear_div_accepted()
        res_b32 = await wait_for_div_complete(iface)
        assert res_b32["tag"] == 11
        v32 = int(res_b32["value"])
        _check_wellformed("YBNDSW32", v32)
        assert _cap.tag_of(v32), "YBNDSW(32) lost its tag"
        d32 = _cap.decode(_cap.addr_of(v32), _cap.meta_of(v32))
        assert (d32.base, d32.top) == (0x8000_0000, 0x8000_0020)

        # 3. Hold an older exact YBNDSW while issuing a younger one, then squash just the younger.
        iface.drive_issue(
            valid=True, rob_tag=12, op=_op("YBNDSW"), src1_value=root, src2_value=16
        )
        await RisingEdge(iface.clock)
        iface.drive_issue(
            valid=True, rob_tag=13, op=_op("YBNDSW"), src1_value=root, src2_value=32
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        iface.drive_partial_flush(flush_tag=12, head_tag=10)
        await RisingEdge(iface.clock)
        iface.clear_partial_flush()
        kept = await wait_for_div_complete(iface)
        assert kept["tag"] == 12 and int(kept["value"]) == v16
        for _ in range(8):
            await FallingEdge(iface.clock)
            assert not iface.read_div_fu_complete()["valid"]
            await RisingEdge(iface.clock)

        # 4. Full flush drops in-flight capability operations cleanly.
        iface.drive_issue(
            valid=True, rob_tag=14, op=_op("YBNDSW"), src1_value=root, src2_value=16
        )
        await RisingEdge(iface.clock)
        iface.clear_issue()
        iface.drive_flush()
        await RisingEdge(iface.clock)
        iface.clear_flush()
        for _ in range(8):
            await FallingEdge(iface.clock)
            assert not iface.read_div_fu_complete()["valid"]
            await RisingEdge(iface.clock)
        assert not iface.read_busy()

        # 5. On Zyhybrid, check distinct back-to-back YMODEW / YMODER with held completion.
        if RVY_HYBRID:
            cap_m1 = await _cap_op(iface, "YMODEW", root, 1)
            cap_m0 = await _cap_op(iface, "YMODEW", root, 0)
            assert _cap.tag_of(cap_m1) and _cap.tag_of(cap_m0)
            iface.drive_issue(
                valid=True,
                rob_tag=20,
                op=_op("YMODER"),
                src1_value=cap_m1,
                src2_value=0,
            )
            await RisingEdge(iface.clock)
            iface.drive_issue(
                valid=True,
                rob_tag=21,
                op=_op("YMODER"),
                src1_value=cap_m0,
                src2_value=0,
            )
            await RisingEdge(iface.clock)
            iface.clear_issue()
            for _ in range(8):
                await FallingEdge(iface.clock)
                if iface.read_div_fu_complete()["valid"]:
                    break
                await RisingEdge(iface.clock)
            hm1 = iface.read_div_fu_complete()
            assert hm1["valid"] and hm1["tag"] == 20 and int(hm1["value"]) == 1
            await RisingEdge(iface.clock)
            iface.drive_div_accepted()
            await RisingEdge(iface.clock)
            iface.clear_div_accepted()
            hm0 = await wait_for_div_complete(iface)
            assert hm0["tag"] == 21 and int(hm0["value"]) == 0
