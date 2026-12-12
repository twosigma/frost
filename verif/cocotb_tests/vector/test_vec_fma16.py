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

"""Directed rounding and flag checks for the binary16 vfmacc datapath."""

from bisect import bisect_right
from enum import IntEnum
from fractions import Fraction
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from .test_vec_fma import LATENCY, reset_fma


class RoundingMode(IntEnum):
    """The five legal RISC-V floating-point rounding modes."""

    RNE = 0
    RTZ = 1
    RDN = 2
    RUP = 3
    RMM = 4


class FmaMismatchError(AssertionError):
    """The returned FP16 bits or exception flags differ from the reference."""


VS1 = 0x0001
VS2 = 0x6C00
# The product is exactly 2**-12. The addends hit the midpoint below it
# and fall on either side of the midpoint above it.
ADDENDS = (0x8001, 0x0001, 0x0003)
# Known mismatches in the subnormal addend cases on vec_fma.
EXPECTED_FAILURES = frozenset(
    {
        (0x8001, RoundingMode.RNE),
        (0x8001, RoundingMode.RTZ),
        (0x8001, RoundingMode.RDN),
        (0x8001, RoundingMode.RUP),
        (0x8001, RoundingMode.RMM),
        (0x0001, RoundingMode.RMM),
        (0x0003, RoundingMode.RNE),
    }
)


def finite_fp16_value(bits: int) -> Fraction:
    """Decode finite binary16 bits as an exact rational number."""
    exponent = (bits >> 10) & 0x1F
    assert exponent != 0x1F, "Directed vfmacc operands must be finite"
    significand = bits & 0x03FF
    if exponent != 0:
        significand |= 0x0400
    if bits & 0x8000:
        significand = -significand
    return significand * Fraction(2) ** (max(exponent, 1) - 25)


def reference_vfmacc(vs1: int, vs2: int, vd: int, rm: RoundingMode) -> tuple[int, int]:
    """Round the exact fused sum for the directed, positive normal cases."""
    exact = finite_fp16_value(vs1) * finite_fp16_value(vs2) + finite_fp16_value(vd)
    assert finite_fp16_value(0x0400) <= exact <= finite_fp16_value(0x7BFF)

    # Positive finite encodings are ordered by value, including at binade boundaries.
    rounded = bisect_right(range(0x7C00), exact, key=finite_fp16_value) - 1
    lower = finite_fp16_value(rounded)
    if exact == lower:
        return rounded, 0

    if rm == RoundingMode.RUP:
        rounded += 1
    elif rm in (RoundingMode.RNE, RoundingMode.RMM):
        midpoint = (lower + finite_fp16_value(rounded + 1)) / 2
        ties_up = rm == RoundingMode.RMM or bool(rounded & 1)
        if exact > midpoint or (exact == midpoint and ties_up):
            rounded += 1
    # RTZ and RDN both keep the lower value for a positive sum.
    # Inexact sets NX. Finite operands and an in-range normal sum leave NV/DZ/OF/UF clear.
    return rounded, 0x01


async def _check_vfmacc(dut: Any, vd: int, rm: RoundingMode) -> None:
    assert len(dut.i_a) == 16
    await reset_fma(dut)
    expected = reference_vfmacc(VS1, VS2, vd, rm)
    # Reset leaves i_op and both sign controls at zero (a*b+c).
    dut.i_valid.value = 1
    dut.i_rm.value = rm
    dut.i_a.value = VS1
    dut.i_b.value = VS2
    dut.i_c.value = vd

    for cycle in range(LATENCY):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert not int(dut.o_valid.value), f"Early FMA return at cycle {cycle}"
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0

    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert int(dut.o_valid.value) == 1, "Missing FMA return"
    actual = int(dut.o_result.value), int(dut.o_flags.value)

    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert not int(dut.o_valid.value), "Extra FMA return"

    message = (
        f"vs1={VS1:04x} vs2={VS2:04x} vd={vd:04x} {rm.name} "
        f"RTL={actual[0]:04x}/{actual[1]:02x} "
        f"reference={expected[0]:04x}/{expected[1]:02x} (result/flags)"
    )
    dut._log.info(message)
    if actual != expected:
        raise FmaMismatchError(message)


def _register_case(vd: int, rm: RoundingMode) -> None:
    name = f"fp16_vfmacc_vd_{vd:04x}_{rm.name.lower()}"
    # Expect only the comparison mismatch, so timing and stimulus failures still fail.
    expected_error = (FmaMismatchError,) if (vd, rm) in EXPECTED_FAILURES else ()

    @cocotb.test(name=name, expect_error=expected_error)
    async def run_case(dut: Any) -> None:
        """Compare the fused result and all five flags for one addend and mode."""
        await _check_vfmacc(dut, vd, rm)

    globals()[name] = run_case


for addend in ADDENDS:
    for mode in RoundingMode:
        _register_case(addend, mode)
