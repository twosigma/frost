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

"""Compare fp_engine values and flags bit for bit with Berkeley SoftFloat.

The harness computes references through DPI-C. Drive directed vectors
through its injection port, run its random generator, and kill
or reset operations in flight. Check unit ownership, a distinct sentinel,
a quiet drain and replay for each cancellation attempt.
"""

import os
import random
import re
import shlex
import struct
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, with_timeout

from cocotb_tests.clock_start import start_clock_low

from ..fp_boundaries import (
    Coverage,
    arithmetic_cases,
    boundary_rng,
    conversion_cases,
    residual_cases,
    scalar_request,
)
from ..tomasulo.fu_shims.fp_shim_interface import _parse_instr_op_enum, fp_operation

CLOCK_PERIOD_NS = 10

# Longest engine latency plus the harness's launch and compare cycles.
VECTOR_CYCLES = 400
# Two original requests, a sentinel and the 400-cycle quiet drain.
KILL_VECTOR_CYCLES = 900
# Cycles the random sweep may take per vector, on average.
SWEEP_CYCLES_PER_VECTOR = 200

ROUNDING_MODES = (0, 1, 2, 3, 4)
MASK64 = (1 << 64) - 1


def sp(value: float) -> int:
    """Return the single-precision bit pattern of *value*."""
    return int(struct.unpack("<I", struct.pack("<f", value))[0])


def dp(value: float) -> int:
    """Return the double-precision bit pattern of *value*."""
    return int(struct.unpack("<Q", struct.pack("<d", value))[0])


def box(bits32: int) -> int:
    """NaN-box a single-precision pattern into a 64-bit register value."""
    return 0xFFFF_FFFF_0000_0000 | (bits32 & 0xFFFF_FFFF)


def box16(bits16: int) -> int:
    """NaN-box a half-precision pattern into a 64-bit register value."""
    return 0xFFFF_FFFF_FFFF_0000 | (bits16 & 0xFFFF)


def hp(value: float) -> int:
    """Return the half-precision bit pattern of *value*."""
    return int(struct.unpack("<H", struct.pack("<e", value))[0])


HP_CORNERS = [
    0x0000,  # +0
    0x8000,  # -0
    0x0001,  # smallest subnormal
    0x8001,
    0x03FF,  # largest subnormal
    0x0200,
    0x0400,  # smallest normal
    0x0401,
    0x7BFF,  # largest normal (65504)
    0xFBFF,
    0x3C00,  # 1.0
    0xBC00,  # -1.0
    0x3C01,  # 1 + ulp
    0x3BFF,  # 1 - ulp/2
    0x7C00,  # +inf
    0xFC00,  # -inf
    0x7E00,  # canonical NaN
    0x7C01,  # signalling NaN
    0x7D55,  # signalling NaN with payload
    0xFE01,  # negative quiet NaN with payload
    0x5555,
    0xAAAA,
]


SP_CORNERS = [
    0x0000_0000,  # +0
    0x8000_0000,  # -0
    0x0000_0001,  # smallest subnormal
    0x007F_FFFF,  # largest subnormal
    0x0040_0000,
    0x0080_0000,  # smallest normal
    0x0080_0001,
    0x7F7F_FFFF,  # largest normal
    0x7F7F_FFFE,
    sp(1.0),
    sp(-1.0),
    sp(1.5),
    sp(3.0),
    0x3F80_0001,  # 1 + ulp
    0x3FFF_FFFF,  # 2 - ulp
    0x3400_0000,  # 2^-23
    0x7F80_0000,  # +inf
    0xFF80_0000,  # -inf
    0x7FC0_0000,  # quiet NaN
    0x7F80_0001,  # signalling NaN
    0xFFC0_0001,  # negative quiet NaN with payload
    0x4F00_0000,  # 2^31
    0x5F00_0000,  # 2^63
]

DP_CORNERS = [
    0x0000_0000_0000_0000,
    0x8000_0000_0000_0000,
    0x0000_0000_0000_0001,
    0x000F_FFFF_FFFF_FFFF,
    0x0008_0000_0000_0000,
    0x0010_0000_0000_0000,
    0x0010_0000_0000_0001,
    0x7FEF_FFFF_FFFF_FFFF,
    0x7FEF_FFFF_FFFF_FFFE,
    dp(1.0),
    dp(-1.0),
    dp(1.5),
    dp(3.0),
    0x3FF0_0000_0000_0001,
    0x3FFF_FFFF_FFFF_FFFF,
    0x3CB0_0000_0000_0000,  # 2^-52
    0x7FF0_0000_0000_0000,
    0xFFF0_0000_0000_0000,
    0x7FF8_0000_0000_0000,
    0x7FF0_0000_0000_0001,
    0xFFF8_0000_0000_0001,
    0x41E0_0000_0000_0000,  # 2^31
    0x43E0_0000_0000_0000,  # 2^63
    0x380F_FFFF_E000_0000,  # rounds to the single-precision minimum normal
    0x47EF_FFFF_F000_0000,  # rounds to single-precision overflow
]

INT_CORNERS = [
    0,
    1,
    2,
    3,
    2047,  # the largest integer with 11 significant bits
    2049,  # a half-precision tie
    4098,
    65504,  # the largest half
    65519,
    65520,  # rounds to half-precision infinity in RNE
    65535,
    65536,
    0x7FFF_FFFF,
    0x8000_0000,
    0xFFFF_FFFF,
    0x1_0000_0000,
    0x100_0001,  # 2^24 + 1
    0x100_0003,
    0x20_0000_0000_0001,  # 2^53 + 1
    0x20_0000_0000_0003,
    0x7FFF_FFFF_FFFF_FFFF,
    0x8000_0000_0000_0000,
    0xFFFF_FFFF_FFFF_FFFF,
    0xFFFF_FFFF_8000_0000,
    0x7FFF_FF80_0000_0000,
    0x7FFF_FF40_0000_0000,
]

TWO_SOURCE_OPS = [
    "FADD",
    "FSUB",
    "FMUL",
    "FDIV",
    "FMIN",
    "FMAX",
    "FEQ",
    "FLT",
    "FLE",
    "FSGNJ",
    "FSGNJN",
    "FSGNJX",
]
FMA_OPS = ["FMADD", "FMSUB", "FNMADD", "FNMSUB"]
ONE_SOURCE_OPS = ["FSQRT", "FCLASS"]
FP_TO_INT_OPS = ["FCVT_W", "FCVT_WU", "FCVT_L", "FCVT_LU"]
INT_TO_FP_OPS = ["W", "WU", "L", "LU"]


_INSTR_OPS = _parse_instr_op_enum()


def _init_inputs(dut: Any) -> None:
    """Drive every harness input to a safe default."""
    dut.i_gen_enable.value = 0
    dut.i_seed.value = 0x0123_4567_89AB_CDEF
    dut.i_ext_valid.value = 0
    dut.i_ext_op.value = 0
    dut.i_ext_half.value = 0
    dut.i_ext_rm.value = 0
    dut.i_ext_a.value = 0
    dut.i_ext_b.value = 0
    dut.i_ext_c.value = 0
    dut.i_kill_enable.value = 0
    dut.i_kill_delay.value = 0
    dut.i_use_reset.value = 0


async def setup(dut: Any, seed: int = 0x0123_4567_89AB_CDEF) -> None:
    """Start the clock and release reset with *seed* loaded into the generator."""
    start_clock_low(dut, CLOCK_PERIOD_NS, i_rst_n=0)
    _init_inputs(dut)
    dut.i_seed.value = seed & MASK64
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    dut.i_rst_n.value = 1
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)


def _failure_text(dut: Any) -> str:
    """Return the harness's latched first mismatch as readable text."""
    if not int(dut.o_fail_valid.value):
        return "no mismatch latched"
    return (
        f"op={int(dut.o_fail_op.value)} half={int(dut.o_fail_half.value)} "
        f"rm={int(dut.o_fail_rm.value)} "
        f"a=0x{int(dut.o_fail_a.value):016X} b=0x{int(dut.o_fail_b.value):016X} "
        f"c=0x{int(dut.o_fail_c.value):016X} "
        f"engine=0x{int(dut.o_fail_dut.value):016X}/"
        f"0x{int(dut.o_fail_dut_flags.value):02X} "
        f"reference=0x{int(dut.o_fail_ref.value):016X}/"
        f"0x{int(dut.o_fail_ref_flags.value):02X}"
    )


class Injector:
    """Feed directed vectors through the harness port, back to back."""

    def __init__(self, dut: Any) -> None:
        """Bind to *dut* and start counting injected vectors."""
        self.dut = dut
        self.count = 0

    async def run(
        self,
        op: str,
        rm: int,
        a: int,
        b: int = 0,
        c: int = 0,
        cycles: int = VECTOR_CYCLES,
    ) -> None:
        """Inject one vector and wait until the harness has compared it."""
        dut = self.dut
        assert int(dut.o_ext_ready.value), f"{op} presented while harness busy"
        start = int(dut.o_vectors.value)
        dut.i_ext_op.value, dut.i_ext_half.value = fp_operation(_INSTR_OPS, op)
        dut.i_ext_rm.value = rm
        dut.i_ext_a.value = a & MASK64
        dut.i_ext_b.value = b & MASK64
        dut.i_ext_c.value = c & MASK64
        dut.i_ext_valid.value = 1
        await RisingEdge(dut.i_clk)
        dut.i_ext_valid.value = 0
        waited = 0
        while int(dut.o_vectors.value) == start:
            await ClockCycles(dut.i_clk, 4)
            waited += 4
            if waited > cycles:
                raise AssertionError(
                    f"{op} rm={rm} a=0x{a:016X} b=0x{b:016X} c=0x{c:016X} did not complete"
                )
        self.count += 1


def _check_counters(dut: Any, expected_vectors: int | None = None) -> None:
    """Fail on any mismatch, timeout or kill problem the harness recorded."""
    mismatches = int(dut.o_mismatches.value)
    timeouts = int(dut.o_timeouts.value)
    vectors = int(dut.o_vectors.value)
    assert mismatches == 0, (
        f"{mismatches} of {vectors} vectors disagreed with SoftFloat; "
        f"first: {_failure_text(dut)}"
    )
    assert timeouts == 0, f"{timeouts} of {vectors} vectors never completed"
    leaks = int(dut.o_kill_leaks.value)
    stuck = int(dut.o_kill_stuck.value)
    assert leaks == 0, f"{leaks} unsolicited or wrong-unit completions"
    assert stuck == 0, f"{stuck} cycles with incorrect idle/busy state"
    starts = int(dut.o_starts.value)
    completed = int(dut.o_completions.value)
    dropped = int(dut.o_kills.value) + int(dut.o_resets.value)
    attempts = dropped + int(dut.o_visible_done.value) + int(dut.o_early_done.value)
    assert attempts == int(dut.o_sentinels.value)
    assert starts == vectors + 2 * attempts
    assert completed + dropped == starts, (starts, completed, dropped)
    assert expected_vectors is None or vectors == expected_vectors, (
        f"expected {expected_vectors} vectors, harness counted {vectors}"
    )


# ============================================================================
# Special and boundary operands
# ============================================================================
@cocotb.test()
async def test_directed_corners(dut: Any) -> None:
    """Every operation on the corner operands at each precision, every rounding mode."""
    await setup(dut)
    inj = Injector(dut)

    operands = {
        "H": [box16(v) for v in HP_CORNERS],
        "S": [box(v) for v in SP_CORNERS],
        "D": DP_CORNERS,
    }
    resize = {"H": "FCVT_D_H", "S": "FCVT_D_S", "D": "FCVT_S_D"}
    for rm in ROUNDING_MODES:
        for suffix, corners in operands.items():
            for i, a in enumerate(corners):
                for op in ONE_SOURCE_OPS:
                    await inj.run(f"{op}_{suffix}", rm, a)
                for op in FP_TO_INT_OPS:
                    await inj.run(f"{op}_{suffix}", rm, a)
                await inj.run(resize[suffix], rm, a)
                for j, b in enumerate(corners):
                    # Every pair for the arithmetic ops; a subset for the rest.
                    ops = TWO_SOURCE_OPS if rm == 0 else TWO_SOURCE_OPS[:4]
                    for op in ops:
                        await inj.run(f"{op}_{suffix}", rm, a, b)
                    fma = FMA_OPS[(i + j) % len(FMA_OPS)]
                    await inj.run(
                        f"{fma}_{suffix}", rm, a, b, corners[(i * 7 + j) % len(corners)]
                    )
        for value in INT_CORNERS:
            for signed_value in (value, (-value) & MASK64):
                for form in INT_TO_FP_OPS:
                    await inj.run(f"FCVT_H_{form}", rm, signed_value)
                    await inj.run(f"FCVT_S_{form}", rm, signed_value)
                    await inj.run(f"FCVT_D_{form}", rm, signed_value)

    # NaN boxing: an improperly boxed single-precision operand reads as the
    # canonical NaN, except that FMV.X.W moves the raw low word.
    for raw in (0x0000_0000_3F80_0000, 0x7FFF_FFFF_3F80_0000, 0xFFFF_FFFE_3F80_0000):
        for op in ("FADD_S", "FMUL_S", "FMIN_S", "FEQ_S", "FSGNJ_S", "FSGNJN_S"):
            await inj.run(op, 0, raw, box(sp(2.0)))
            await inj.run(op, 0, box(sp(2.0)), raw)
        for op in ("FCLASS_S", "FSQRT_S", "FCVT_D_S", "FCVT_W_S", "FMV_X_W", "FMV_W_X"):
            await inj.run(op, 0, raw)
        await inj.run("FMV_D_X", 0, raw)
        await inj.run("FMV_X_D", 0, raw)

    _check_counters(dut, inj.count)
    dut._log.info("directed corner vectors: %d", inj.count)


# ============================================================================
# Half precision: boxes, one-operand operations, conversions between formats
# and moves
# ============================================================================
@cocotb.test()
async def test_half_boxes(dut: Any) -> None:
    """One zero among a half operand's upper 48 bits makes it the canonical NaN."""
    await setup(dut)
    inj = Injector(dut)
    # A negative infinity and a signalling NaN: read without the box check,
    # they would give another value, sign, class or NV flag.
    operands = (box16(0xFC00), box16(0x7C01))
    two = box16(hp(2.0))
    for bit in range(16, 64):
        for good in operands:
            bad = good ^ (1 << bit)
            for op in TWO_SOURCE_OPS + ["FMINM", "FMAXM", "FLEQ", "FLTQ"]:
                await inj.run(f"{op}_H", 0, bad, two)
                await inj.run(f"{op}_H", 0, two, bad)
            for op in ONE_SOURCE_OPS + FP_TO_INT_OPS + ["FROUND", "FROUNDNX"]:
                await inj.run(f"{op}_H", 0, bad)
            fma = FMA_OPS[bit % len(FMA_OPS)]
            for position in range(3):
                sources = [two, two, two]
                sources[position] = bad
                await inj.run(f"{fma}_H", 0, *sources)

    _check_counters(dut, inj.count)
    dut._log.info("half-precision box vectors: %d", inj.count)


@cocotb.test()
async def test_single_boxes(dut: Any) -> None:
    """One zero among a single operand's upper 32 bits makes it canonical NaN on FDIV/FSQRT."""
    await setup(dut)
    inj = Injector(dut)
    operands = (box(0x7F80_0001), box(0x0000_0000), box(0xBF80_0000))
    two = box(sp(2.0))
    for bit in range(32, 64):
        for good in operands:
            bad = good ^ (1 << bit)
            await inj.run("FDIV_S", 0, bad, two)
            await inj.run("FDIV_S", 0, two, bad)
            await inj.run("FSQRT_S", 0, bad)
    _check_counters(dut, inj.count)
    dut._log.info("single-precision div/sqrt box vectors: %d", inj.count)


@cocotb.test()
async def test_half_unary(dut: Any) -> None:
    """FSQRT.H, FROUND.H, FCLASS.H and FCVT to integers across the half range."""
    await setup(dut)
    inj = Injector(dut)
    others = [f"{op}_H" for op in ("FROUND", "FROUNDNX", "FCLASS", *FP_TO_INT_OPS)]
    # Seven has no factor in common with the number of rounding modes.
    for i, h in enumerate(range(0, 1 << 16, 7)):
        rm = ROUNDING_MODES[i % len(ROUNDING_MODES)]
        await inj.run("FSQRT_H", rm, box16(h))
        await inj.run(others[i % len(others)], rm, box16(h))

    # Every binade from 2^-2 to 2^11, at integers, ties and their neighbors.
    for exponent in range(13, 27):
        for fraction in (0, 1, 0x100, 0x180, 0x1FF, 0x200, 0x201, 0x280, 0x300, 0x3FF):
            for sign in (0, 0x8000):
                h = box16(sign | (exponent << 10) | fraction)
                for rm in ROUNDING_MODES:
                    for op in others:
                        await inj.run(op, rm, h)

    _check_counters(dut, inj.count)
    dut._log.info("half-precision one-operand vectors: %d", inj.count)


def _half_boundary_singles() -> list[int]:
    """Single-precision patterns at the half range limits and rounding ties."""
    values = []
    # Around the largest half (65504), the overflow threshold (65520) and the
    # next binade; around the smallest normal, the subnormal steps and half
    # the smallest subnormal (2^-25), the underflow-to-zero tie.
    for centre in (
        65504.0, 65520.0, 65536.0, 2.0**-14, 2.0**-15, 2.0**-24, 2.0**-25,
        3 * 2.0**-25, 2.0**-26, 1.0, 1.0 + 2.0**-11, 1.0 + 3 * 2.0**-11,
        2.0**-14 - 2.0**-25, 2.0**-14 - 2.0**-26, 1.5 * 2.0**-24,
    ):  # fmt: skip
        bits = sp(centre)
        for k in (-2, -1, 0, 1, 2):
            values.append(bits + k)
            values.append((bits + k) | 0x8000_0000)
    return values


@cocotb.test()
async def test_half_conversions(dut: Any) -> None:
    """FCVT.{S,D}.H, FCVT.H.{S,D}, FMV.X.H and FMV.H.X against SoftFloat."""
    await setup(dut)
    inj = Injector(dut)

    # Every half pattern widens exactly to single and double.
    for h in range(1 << 16):
        await inj.run("FCVT_S_H", 0, box16(h))
        if h % 7 == 0:
            await inj.run("FCVT_D_H", 4, box16(h))
    for h in HP_CORNERS:
        for rm in ROUNDING_MODES:
            await inj.run("FCVT_D_H", rm, box16(h))
            await inj.run("FCVT_S_H", rm, box16(h))
        await inj.run("FMV_X_H", 0, box16(h))
        await inj.run("FMV_H_X", 0, h | 0x1234_5678_9ABC_0000)

    # Narrowing in every rounding mode: the half range limits, ties and the
    # single and double corners.
    singles = _half_boundary_singles() + SP_CORNERS
    for h in HP_CORNERS:
        singles.append(sp(struct.unpack("<e", struct.pack("<H", h))[0]))
    for rm in ROUNDING_MODES:
        for s in singles:
            await inj.run("FCVT_H_S", rm, box(s))
            fs = struct.unpack("<f", struct.pack("<I", s & 0xFFFF_FFFF))[0]
            await inj.run("FCVT_H_D", rm, dp(fs))
        for d in DP_CORNERS:
            await inj.run("FCVT_H_D", rm, d)
            # Double-only bits below the single precision: sticky for half.
            if ((d >> 52) & 0x7FF) != 0x7FF:
                await inj.run("FCVT_H_D", rm, d | 1)

    # NaN boxing: an improperly boxed half reads as the canonical NaN (no NV);
    # FMV.X.H moves the raw low half; FMV.H.X boxes; an improperly boxed single
    # source of FCVT.H.S is the canonical NaN.
    for raw in (
        0x0000_0000_0000_3C00,
        0xFFFF_FFFF_FFFE_3C00,
        0x7FFF_FFFF_FFFF_3C00,
        0xFFFF_FFFF_0000_7C01,
        0xFFFF_0000_FFFF_3C00,
    ):
        for op in ("FCVT_S_H", "FCVT_D_H", "FMV_X_H", "FMV_H_X", "FCVT_H_S"):
            await inj.run(op, 0, raw)

    _check_counters(dut, inj.count)
    dut._log.info("half-precision conversion vectors: %d", inj.count)


# ============================================================================
# Zfa: FLI, FMINM/FMAXM, FLEQ/FLTQ, FROUND/FROUNDNX, FCVTMOD.W.D
# ============================================================================
ROUNDING_VALUES = [
    0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.5, 3.5, -0.5, -1.5, -2.5, -0.25, 7.49,
    1e-300, -1e-300, 1e-40, 123456.5, -123456.5, 4503599627370495.5,
    4503599627370496.0, 9007199254740993.0, 8388607.5, 8388608.0, 16777215.0,
    2147483647.0, 2147483647.75, 2147483648.0, -2147483648.0, -2147483648.5,
    -2147483649.0, 4294967296.0 + 7.25, 2.0**63, 2.0**64 + 2.0**12,
    2.0**83 + 2.0**31, 2.0**83, 2.0**84, 2.0**100, -(2.0**70 + 2.0**20),
]  # fmt: skip


@cocotb.test()
async def test_zfa(dut: Any) -> None:
    """Zfa operations against SoftFloat (FCVTMOD.W.D against the Sail algorithm)."""
    await setup(dut)
    inj = Injector(dut)

    for index in range(32):
        await inj.run("FLI_S", 0, index)
        await inj.run("FLI_D", 0, index | 0xABCD_EF00)
        await inj.run("FLI_H", 0, index | 0x1234_5600)

    hp_ops = [box16(v) for v in HP_CORNERS]
    sp_ops = [box(v) for v in SP_CORNERS]
    for suffix, corners in (("H", hp_ops), ("S", sp_ops), ("D", DP_CORNERS)):
        for a in corners:
            for b in corners:
                for op in ("FMINM", "FMAXM", "FLEQ", "FLTQ"):
                    await inj.run(f"{op}_{suffix}", 0, a, b)
        for rm in ROUNDING_MODES:
            for a in corners:
                await inj.run(f"FROUND_{suffix}", rm, a)
                await inj.run(f"FROUNDNX_{suffix}", rm, a)
    for rm in ROUNDING_MODES:
        for value in ROUNDING_VALUES:
            for k in (-1, 0, 1):
                await inj.run("FROUND_D", rm, dp(value) + k)
                await inj.run("FROUNDNX_D", rm, dp(value) + k)
                await inj.run("FROUND_S", rm, box(sp(value) + k))
                await inj.run("FROUNDNX_S", rm, box(sp(value) + k))
    for value in ROUNDING_VALUES:
        for sign in (0, 1 << 63):
            for k in (-1, 0, 1):
                await inj.run("FCVTMOD_W_D", 1, (dp(value) ^ sign) + k)
    for a in DP_CORNERS:
        await inj.run("FCVTMOD_W_D", 1, a)
    for exponent in range(1023 - 2, 1023 + 90):
        await inj.run("FCVTMOD_W_D", 1, (exponent << 52) | 0x000F_EDCB_A987_6543)
        await inj.run("FCVTMOD_W_D", 1, (1 << 63) | (exponent << 52) | 0x8_0000_0001)

    # Improperly boxed single operands read as the canonical NaN.
    for raw in (0x0000_0000_3F80_0000, 0x7FFF_FFFF_3F80_0000):
        for op in ("FMINM_S", "FMAXM_S", "FLEQ_S", "FLTQ_S"):
            await inj.run(op, 0, raw, box(sp(2.0)))
            await inj.run(op, 0, box(sp(2.0)), raw)
        for rm in ROUNDING_MODES:
            await inj.run("FROUND_S", rm, raw)
            await inj.run("FROUNDNX_S", rm, raw)
    # The integer payload crosses bit 31 while upper bits are discarded.
    for word in (0x7FFF_FFFF, 0x8000_0000, 0xFFFF_FFFF):
        for sign in (-1, 1):
            await inj.run("FCVTMOD_W_D", 1, dp(sign * ((1 << 32) + word + 0.5)))

    _check_counters(dut, inj.count)
    dut._log.info("Zfa vectors: %d", inj.count)


# ============================================================================
# Cancellation in add and fused multiply-add
# ============================================================================
@cocotb.test()
async def test_cancellation(dut: Any) -> None:
    """Sums and FMA results that cancel, including an addend one binade above the product."""
    await setup(dut)
    inj = Injector(dut)
    rng = random.Random(0x5EED_0001)

    for _ in range(120):
        a = rng.uniform(0.5, 4.0) * 2.0 ** rng.randint(-60, 60)
        b = rng.uniform(0.5, 4.0) * 2.0 ** rng.randint(-60, 60)
        k = rng.randint(-2, 2)
        rm = rng.choice(ROUNDING_MODES)
        # Double: the addend cancels the rounded product, leaving its rounding
        # error; and a power-of-two addend just above a product below it.
        pd = dp(a * b)
        await inj.run("FMADD_D", rm, dp(a), dp(b), (pd ^ (1 << 63)) + k)
        await inj.run("FMSUB_D", rm, dp(a), dp(b), pd + k)
        near_two = dp(2.0) - 1 - rng.randint(0, 3)
        await inj.run("FMADD_D", rm, near_two, near_two, dp(-4.0) + k)
        await inj.run("FSUB_D", rm, dp(a), dp(a) + k)
        await inj.run("FADD_D", rm, dp(a), (dp(a) ^ (1 << 63)) + k)
        # Single: the product of two singles is exact in double precision, so
        # rounding it to single once gives the rounded single product.
        sa, sb = sp(a), sp(b)
        fa = struct.unpack("<f", struct.pack("<I", sa))[0]
        fb = struct.unpack("<f", struct.pack("<I", sb))[0]
        ps = sp(fa * fb)
        await inj.run("FMADD_S", rm, box(sa), box(sb), box((ps ^ 0x8000_0000) + k))
        await inj.run("FNMSUB_S", rm, box(sa), box(sb), box(ps + k))
        near_two_s = sp(2.0) - 1 - rng.randint(0, 3)
        await inj.run(
            "FMADD_S", rm, box(near_two_s), box(near_two_s), box(sp(-4.0) + k)
        )
        await inj.run("FSUB_S", rm, box(sa), box(sa + k))
        # Half: b keeps five fraction bits so that the product is exact in half
        # precision, and both factors lie in [0.5, 2).
        ha = (rng.getrandbits(1) << 15) | rng.randrange(0x3800, 0x4000)
        hb = (rng.getrandbits(1) << 15) | (rng.randrange(0x3800, 0x4000) & 0xFFE0)
        ph = hp(
            struct.unpack("<e", struct.pack("<H", ha))[0]
            * struct.unpack("<e", struct.pack("<H", hb))[0]
        )
        for op, addend in (("FMADD", ph ^ 0x8000), ("FMSUB", ph), ("FNMSUB", ph)):
            await inj.run(f"{op}_H", rm, box16(ha), box16(hb), box16(addend + k))
        await inj.run("FSUB_H", rm, box16(ha), box16(ha + k))
        await inj.run("FADD_H", rm, box16(ha), box16((ha ^ 0x8000) + k))
        # A tiny subtrahend far below the other operand.
        await inj.run("FSUB_S", rm, box(sa), box(rng.getrandbits(31) & 0x0FFF_FFFF))
        await inj.run("FSUB_D", rm, dp(a), rng.getrandbits(62) & 0x1FFF_FFFF_FFFF_FFFF)

    _check_counters(dut, inj.count)
    dut._log.info("cancellation vectors: %d", inj.count)


# ============================================================================
# Multiply and divide: rounding boundaries, exact quotients, range limits
# ============================================================================
def _sig_patterns(rng: random.Random, bits: int) -> list[int]:
    """Significands (hidden bit included) with dense high, low and all-ones patterns."""
    top = 1 << (bits - 1)
    ones = (1 << bits) - 1
    pats = [top, top | 1, ones, ones - 1, top | (top >> 1), top | (ones >> 2)]
    pats += [top | rng.getrandbits(bits - 1) for _ in range(10)]
    return pats


@cocotb.test()
async def test_root_digit_boundaries(dut: Any) -> None:
    """Check the first radix-8 transitions and the final double-precision trial."""
    await setup(dut)
    inj = Injector(dut)
    for suffix, width, encode in (("H", 16, hp), ("S", 32, sp), ("D", 64, dp)):
        high = MASK64 ^ ((1 << width) - 1)
        for rm in ROUNDING_MODES:
            if suffix == "D":
                # Four input ulps below 4, the last digit starts with
                # Q = 2**52 - 2 and R = 2*Q. The trial for 7 goes
                # negative before adding 16*Q back.
                await inj.run("FSQRT_D", rm, 0x400F_FFFF_FFFF_FFFC)
                # A large prefix with a small residual exercises the
                # opposite end of the signed trial for digit seven.
                await inj.run("FSQRT_D", rm, 0x400F_FFFF_EC67_71EF)
                # For M = 2**53 - 1, the first digit of (M-1)/(2*M)
                # is 7 and the next remainder is 2*M - 16.
                # A subnormal dividend puts the quotient just below
                # the smallest normal. Only RUP rounds up to it.
                await inj.run(
                    "FDIV_D", rm, 0x000F_FFFF_FFFF_FFFF, 0x3FEF_FFFF_FFFF_FFFF
                )
                # At the next digit, these leave D-2, 2 and 4 for
                # D = 2*M, 2*M-8 and 2*M-2 respectively. The last two
                # minimize 16*R - j*D for j=1..5 and j=6..15.
                for a, b in (
                    (0x3FFB_FFFF_FFFF_FFFF, 0x3FFF_FFFF_FFFF_FFFF),
                    (0x3FF3_FFFF_FFFF_FFFD, 0x3FFF_FFFF_FFFF_FFFB),
                    (0x3FF3_FFFF_FFFF_FFFF, 0x3FFF_FFFF_FFFF_FFFE),
                ):
                    await inj.run("FDIV_D", rm, a, b)
            # A prefix of 1 followed by digit d represents (8 + d) / 8.
            # Include the carry from digit 7 to the next binade. Each exact
            # square clears sticky and its two neighbors require rounding.
            for n in range(8, 17):
                square = encode(n * n / 64)
                for delta in (-1, 0, 1):
                    await inj.run(f"FSQRT_{suffix}", rm, high | (square + delta))
            for raw in (1, 2, 3, 7, 8, 9):
                await inj.run(f"FSQRT_{suffix}", rm, high | raw)
            # Division by two puts odd subnormal numerators exactly halfway
            # between adjacent results, with both parities of the lower one.
            for raw in (1, 3, 5, 7):
                await inj.run(f"FDIV_{suffix}", rm, high | raw, high | encode(2.0))
            if high:
                await inj.run(f"FSQRT_{suffix}", rm, encode(2.0))
    _check_counters(dut, inj.count)
    dut._log.info("root digit and division midpoint vectors: %d", inj.count)


@cocotb.test()
async def test_mul_div_boundaries(dut: Any) -> None:
    """FMUL, FMA and FDIV near ties, with exact quotients, and across the range limits."""
    await setup(dut)
    inj = Injector(dut)
    rng = random.Random(0x5EED_0019)

    for rm in ROUNDING_MODES:
        for suffix, frac_bits, ebias, emax in (
            ("D", 52, 1023, 2046),
            ("S", 23, 127, 254),
            ("H", 10, 15, 30),
        ):

            def pack(sign: int, exp_field: int, sig: int, fb: int = frac_bits) -> int:
                width = {52: 64, 23: 32, 10: 16}[fb]
                value = (
                    (sign << (width - 1)) | (exp_field << fb) | (sig & ((1 << fb) - 1))
                )
                return value | (MASK64 ^ ((1 << width) - 1))

            sigs = _sig_patterns(rng, frac_bits + 1)
            for sa in sigs[:8]:
                for sb in sigs[8:]:
                    sign_a, sign_b = rng.getrandbits(1), rng.getrandbits(1)
                    # Exponents: mid range, product and quotient overflow and
                    # underflow, and results in the subnormal range.
                    for ea, eb in (
                        (ebias, ebias),
                        (ebias + 3, ebias - 7),
                        (emax - 1, ebias + 2),
                        (3, ebias - 3),
                        (ebias - frac_bits // 2, 1 + frac_bits // 3),
                        (emax, 1),
                        (1, emax),
                    ):
                        a = pack(sign_a, ea, sa)
                        b = pack(sign_b, eb, sb)
                        await inj.run(f"FMUL_{suffix}", rm, a, b)
                        await inj.run(f"FDIV_{suffix}", rm, a, b)
                        await inj.run(f"FDIV_{suffix}", rm, b, a)
                        c = pack(
                            rng.getrandbits(1),
                            max(1, min(emax, ea + eb - ebias)),
                            sb ^ sa,
                        )
                        await inj.run(f"FMADD_{suffix}", rm, a, b, c)
                        await inj.run(f"FNMSUB_{suffix}", rm, a, b, c)
                    # Subnormal operands.
                    sub = pack(sign_a, 0, sa >> rng.randint(1, frac_bits))
                    await inj.run(
                        f"FMUL_{suffix}", rm, sub, pack(sign_b, ebias + 5, sb)
                    )
                    await inj.run(
                        f"FDIV_{suffix}", rm, sub, pack(sign_b, ebias - 5, sb)
                    )
                    await inj.run(f"FDIV_{suffix}", rm, pack(sign_b, ebias, sb), sub)
            # Exact quotients (remainder zero) and one unit either side of them.
            half = (frac_bits + 1) // 2
            for _ in range(24):
                qs = (1 << (half - 1)) | rng.getrandbits(half - 1)
                bs = (1 << (half - 1)) | rng.getrandbits(half - 1)
                prod = qs * bs
                shift = frac_bits + 1 - prod.bit_length()
                for k in (-1, 0, 1):
                    a = pack(0, ebias + 4, (prod << shift) + k)
                    b = pack(0, ebias - 2, bs << (frac_bits + 1 - half))
                    await inj.run(f"FDIV_{suffix}", rm, a, b)

    _check_counters(dut, inj.count)
    dut._log.info("multiply and divide boundary vectors: %d", inj.count)


# ============================================================================
# Engine latency per operation
# ============================================================================
# Upper bounds on engine cycles (ST_DEC1 to ST_DONE inclusive) for the
# specific normal operands in test_latency_table. Alignment and cancellation
# can make other normal inputs take longer.
LATENCY_LIMITS = {
    "FSGNJ_D": 2,
    "FCVT_S_H": 3,
    "FCVT_D_H": 3,
    "FCVT_D_S": 3,
    "FCVT_S_D": 4,
    "FCVT_H_S": 4,
    "FCVT_H_D": 4,
    "FCVT_W_H": 5,
    "FCVT_WU_H": 5,
    "FCVT_L_H": 5,
    "FCVT_LU_H": 5,
    "FCVT_W_S": 5,
    "FCVT_WU_S": 5,
    "FCVT_L_S": 5,
    "FCVT_LU_S": 5,
    "FCVT_W_D": 5,
    "FCVT_WU_D": 5,
    "FCVT_L_D": 5,
    "FCVT_LU_D": 5,
    "FADD_D": 16,
    "FMUL_S": 11,
    "FMUL_D": 11,
    "FMADD_S": 18,
    "FMADD_D": 18,
    "FDIV_S": 28,
    "FDIV_D": 42,
    "FSQRT_S": 62,
    "FSQRT_D": 84,
    "FADD_H": 16,
    "FMUL_H": 11,
    "FMADD_H": 18,
    "FDIV_H": 28,
    "FSQRT_H": 62,
}


EXPECTED_DIV_UNIT_LATENCY_CHECKS = 30
EXACT_DIV_UNIT_LATENCY_CASES: tuple[tuple[str, int, int, int], ...] = (
    # Normal non-exact FSQRT (8 / 12 / 22)
    ("FSQRT_H", box16(hp(1.375)), 0, 8),
    ("FSQRT_S", box(sp(1.375)), 0, 12),
    ("FSQRT_D", dp(1.375), 0, 22),
    # Exact power-of-4 FSQRT (4 normal, 6 subnormal)
    ("FSQRT_H", box16(hp(4.0)), 0, 4),
    ("FSQRT_S", box(sp(4.0)), 0, 4),
    ("FSQRT_D", dp(0.25), 0, 4),
    ("FSQRT_H", box16(0x0001), 0, 6),  # 2^-24 -> 2^-12
    ("FSQRT_S", box(0x0000_0002), 0, 6),  # 2^-148 -> 2^-74
    ("FSQRT_D", 0x0000_0000_0000_0001, 0, 6),  # 2^-1074 -> 2^-537
    # Subnormal non-pow4 FSQRT (10 / 14 / 24)
    ("FSQRT_H", box16(0x0002), 0, 10),
    ("FSQRT_S", box(0x0000_0001), 0, 14),
    ("FSQRT_D", 0x0000_0000_0000_0002, 0, 24),
    # Exact square rem==0 early-out (6 cycles)
    ("FSQRT_H", box16(hp(9.0)), 0, 6),
    ("FSQRT_S", box(sp(9.0)), 0, 6),
    ("FSQRT_D", dp(9.0), 0, 6),
    # Normal FDIV (9 / 12 / 19)
    ("FDIV_H", box16(hp(1.375)), box16(hp(3.0625)), 9),
    ("FDIV_S", box(sp(1.375)), box(sp(3.0625)), 12),
    ("FDIV_D", dp(1.375), dp(3.0625), 19),
    # Power-of-2 divisor FDIV (5 normal, 6 subnormal)
    ("FDIV_H", box16(hp(1.375)), box16(hp(2.0)), 5),
    ("FDIV_S", box(sp(1.375)), box(sp(2.0)), 5),
    ("FDIV_D", dp(1.375), dp(0.5), 5),
    ("FDIV_H", box16(hp(1.375)), box16(0x0001), 6),
    ("FDIV_S", box(sp(1.375)), box(0x0000_0001), 6),
    ("FDIV_D", dp(1.375), 0x0000_0000_0000_0001, 6),
    # Exact x/x rem==0 early-out (7 cycles)
    ("FDIV_H", box16(hp(3.0)), box16(hp(3.0)), 7),
    ("FDIV_S", box(sp(3.0)), box(sp(3.0)), 7),
    ("FDIV_D", dp(3.0), dp(3.0), 7),
    # Special cases (3 cycles)
    ("FSQRT_H", box16(0x8000), 0, 3),  # sqrt(-0.0) = -0.0
    ("FSQRT_S", box(0xBF80_0000), 0, 3),  # sqrt(-1.0) = qNaN + NV
    ("FDIV_D", dp(1.0), 0, 3),  # 1.0 / 0.0 = +inf + DZ
)
assert len(EXACT_DIV_UNIT_LATENCY_CASES) == EXPECTED_DIV_UNIT_LATENCY_CHECKS


_VERILOG_PARAM_LITERAL_RE = re.compile(
    r"(?:-G)?[A-Za-z_]\w*=\d+'[sS]?[bBoOdDhH][0-9a-fA-F_]+(?=\s|$)"
)


def _tokenize_verilator_args(extra_args: str) -> list[str]:
    """Split Verilator arguments, preserving unquoted Verilog based parameter literals."""
    tokens: list[str] = []
    idx = 0
    length = len(extra_args)
    while idx < length:
        while idx < length and extra_args[idx].isspace():
            idx += 1
        if idx >= length:
            break
        match = _VERILOG_PARAM_LITERAL_RE.match(extra_args, idx)
        if match is not None:
            tokens.append(match.group(0))
            idx = match.end()
            continue
        end = idx
        quote: str | None = None
        while end < length:
            ch = extra_args[end]
            if quote is None:
                if ch.isspace():
                    break
                if ch in ("'", '"'):
                    quote = ch
                elif ch == "\\" and end + 1 < length:
                    end += 1
            elif ch == quote:
                quote = None
            elif quote == '"' and ch == "\\" and end + 1 < length:
                end += 1
            end += 1
        tokens.extend(shlex.split(extra_args[idx:end]))
        idx = end
    return tokens


def _parse_div_unit_build_arg(extra_args: str | None) -> bool:
    """Resolve effective -GDIV_UNIT parameter from Verilator build arguments."""
    tokens = _tokenize_verilator_args(extra_args or "")
    enabled = False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        assignment: str | None = None
        if token == "-G" and i + 1 < len(tokens):
            assignment = tokens[i + 1]
            i += 2
        elif token.startswith("-G"):
            assignment = token[2:]
            i += 1
        else:
            i += 1
            continue
        if assignment.startswith("DIV_UNIT="):
            raw_val = assignment.split("=", 1)[1].strip().lower()
            if raw_val in ("0", "1'b0", "1'd0", "1'h0"):
                enabled = False
            elif raw_val in ("1", "1'b1", "1'd1", "1'h1"):
                enabled = True
            else:
                raise AssertionError(
                    f"unsupported -GDIV_UNIT build value: {assignment!r}"
                )
    return enabled


def _expected_div_unit(env: Mapping[str, str] | None = None) -> bool:
    """Require explicit FROST_EXPECT_DIV_UNIT and verify agreement with build args."""
    env_map = os.environ if env is None else env
    raw = env_map.get("FROST_EXPECT_DIV_UNIT")
    assert raw in ("0", "1"), (
        f"FROST_EXPECT_DIV_UNIT must be explicitly set to '0' or '1' (got {raw!r})"
    )
    expected = raw == "1"
    extra_args = env_map.get("FROST_VERILATOR_EXTRA_ARGS")
    built = _parse_div_unit_build_arg(extra_args)
    assert expected == built, (
        f"FROST_EXPECT_DIV_UNIT={int(expected)} disagrees with build args "
        f"DIV_UNIT={int(built)} (FROST_VERILATOR_EXTRA_ARGS={extra_args!r})"
    )
    return expected


async def _verify_div_unit_latencies(
    dut: Any,
    inj: Any,
    *,
    expect_div_unit: bool,
    cases: Sequence[tuple[str, int, int, int]] = EXACT_DIV_UNIT_LATENCY_CASES,
) -> int:
    """Enforce exact fp_div_unit latency matrix when enabled or explicit disabled mode."""
    if not expect_div_unit:
        assert not hasattr(dut, "g_div_unit"), (
            "FROST_EXPECT_DIV_UNIT=0 but dut.g_div_unit generate scope is present"
        )
        dut._log.info(
            "fp_div_unit disabled (FROST_EXPECT_DIV_UNIT=0); "
            "skipping exact div-unit latency matrix"
        )
        return 0

    assert hasattr(dut, "g_div_unit"), (
        "FROST_EXPECT_DIV_UNIT=1 but dut.g_div_unit generate scope is missing or hidden"
    )
    comparisons = 0
    for op, a, b, expected_lat in cases:
        await inj.run(op, 0, a, b)
        lat = int(dut.o_last_latency.value)
        comparisons += 1
        assert lat == expected_lat, (
            f"{op}(a={a:#x}, b={b:#x}): latency {lat} != {expected_lat}"
        )
    assert comparisons == EXPECTED_DIV_UNIT_LATENCY_CHECKS, (
        f"expected {EXPECTED_DIV_UNIT_LATENCY_CHECKS} fp_div_unit "
        f"o_last_latency comparisons, observed {comparisons}"
    )
    _check_counters(dut, inj.count)
    dut._log.info("verified %d exact fp_div_unit latency cases", comparisons)
    return comparisons


@cocotb.test()
async def test_latency_table(dut: Any) -> None:
    """Report engine cycles per operation and hold them under LATENCY_LIMITS."""
    expect_div_unit = _expected_div_unit()
    await setup(dut)

    inj = Injector(dut)
    operands = {
        "H": (box16(hp(1.375)), box16(hp(3.0625)), box16(hp(-0.75))),
        "S": (box(sp(1.375)), box(sp(3.0625)), box(sp(-0.75))),
        "D": (dp(1.375), dp(3.0625), dp(-0.75)),
    }
    # Measure at the unit ports, independently of any other instruction.
    da, db, _ = operands["D"]
    await inj.run("FSGNJ_D", 0, da, db)
    assert int(dut.o_last_latency.value) == 2

    # Exact fast-conversion latencies for normal operands.
    exact_fast = (
        ("FCVT_S_H", 3),
        ("FCVT_D_H", 3),
        ("FCVT_D_S", 3),
        ("FCVT_S_D", 4),
        ("FCVT_H_S", 4),
        ("FCVT_H_D", 4),
        ("FCVT_W_H", 5),
        ("FCVT_WU_H", 5),
        ("FCVT_L_H", 5),
        ("FCVT_LU_H", 5),
        ("FCVT_W_S", 5),
        ("FCVT_WU_S", 5),
        ("FCVT_L_S", 5),
        ("FCVT_LU_S", 5),
        ("FCVT_W_D", 5),
        ("FCVT_WU_D", 5),
        ("FCVT_L_D", 5),
        ("FCVT_LU_D", 5),
    )
    for op, expected_cycles in exact_fast:
        a, b, c = operands[op[-1]]
        await inj.run(op, 0, a, b, c)
        got = int(dut.o_last_latency.value)
        assert got == expected_cycles, f"{op}: {got} cycles != {expected_cycles}"

    # 127 columns take fifteen shifts by eight and seven by one. A
    # subtraction just below a power of two then needs a left shift.
    # The final case also shifts back to emin before rounding.
    min_d = dp(2.0**-1022)
    for op, a, b, c, cycles in (
        ("FSUB_S", box(sp(2.0)), box(sp(2.0**-126)), 0, 35),
        ("FADD_S", box(sp(2.0)), box(sp(-(2.0**-126))), 0, 35),
        ("FSUB_D", dp(2.0), dp(2.0**-126), 0, 35),
        ("FADD_D", dp(2.0), dp(-(2.0**-126)), 0, 35),
        ("FMSUB_D", dp(2.0), dp(1.0), dp(2.0**-126), 37),
        ("FNMSUB_D", min_d, dp(2.0**-127), min_d, 38),
    ):
        await inj.run(op, 0, a, b, c)
        got = int(dut.o_last_latency.value)
        assert got == cycles, f"{op}: {got} cycles != {cycles}"

    rows = []
    for op in LATENCY_LIMITS:
        a, b, c = operands[op[-1]]
        await inj.run(op, 0, a, b, c)
        engine = int(dut.o_last_latency.value)
        rows.append(f"{op} {engine}")
        assert engine <= LATENCY_LIMITS[op], (
            f"{op}: {engine} cycles > {LATENCY_LIMITS[op]}"
        )
    _check_counters(dut, inj.count)
    dut._log.info("engine cycles: %s", ", ".join(rows))

    await _verify_div_unit_latencies(dut, inj, expect_div_unit=expect_div_unit)


# ============================================================================
# Conversions at integer limits
# ============================================================================
@cocotb.test()
async def test_conversion_limits(dut: Any) -> None:
    """FCVT to and from integers at every range limit, tie, and rounding mode."""
    await setup(dut)
    inj = Injector(dut)

    values = [
        0.0, -0.0, 0.4, -0.4, 0.5, 1.5, 2.5, -0.5, -1.5, -2.5, 0.25, -0.75, 3.0, -3.0,
        2147483647.0, 2147483647.5, 2147483648.0, -2147483648.0, -2147483648.5,
        -2147483648.6, -2147483649.0, 4294967295.0, 4294967295.5, 4294967296.0, -1.0,
        9223372036854775807.0, 9223372036854775808.0, -9223372036854775808.0,
        18446744073709551615.0, 18446744073709551616.0, 1e-30, -1e-30,
    ]  # fmt: skip
    for rm in ROUNDING_MODES:
        for value in values:
            for k in (-1, 0, 1):
                for op in FP_TO_INT_OPS:
                    await inj.run(f"{op}_D", rm, dp(value) + k)
                    await inj.run(f"{op}_S", rm, box(sp(value) + k))
        # Fast-F2I half-precision negative-to-zero, subnormal, and range boundaries.
        for hbits in (
            0x0000,
            0x8000,
            0x0001,
            0x8001,
            0x03FF,
            0x83FF,
            0x3666,
            0xB666,
            0x3800,
            0xB800,
            0x3C00,
            0xBC00,
            0x7BFF,
            0xFBFF,
        ):
            for op in FP_TO_INT_OPS:
                await inj.run(f"{op}_H", rm, box16(hbits))
        for value in INT_CORNERS:
            for k in (-1, 0, 1):
                for form in INT_TO_FP_OPS:
                    await inj.run(f"FCVT_H_{form}", rm, value + k)
                    await inj.run(f"FCVT_S_{form}", rm, value + k)
                    await inj.run(f"FCVT_D_{form}", rm, value + k)

    _check_counters(dut, inj.count)
    dut._log.info("conversion vectors: %d", inj.count)


@cocotb.test()
async def test_fp_boundaries(dut: Any) -> None:
    """Inject rounding cuts and residual neighbors with one measured completion each."""
    await setup(dut)
    inj = Injector(dut)
    cases = conversion_cases(vector=False)
    for width in (16, 32, 64):
        cases.extend(arithmetic_cases(width))
        cases.extend(residual_cases(width))
    coverage = Coverage(dut, cases)
    boundary_rng(dut).shuffle(cases)
    for case in cases:
        await inj.run(*scalar_request(case))
        assert int(dut.o_starts.value) == inj.count, case
        coverage.accept(case)
        assert int(dut.o_completions.value) == inj.count, case
        _check_counters(dut, inj.count)
        coverage.check(case)
    coverage.finish()


# ============================================================================
# Randomized sweep driven by the harness
# ============================================================================
@cocotb.test()
async def test_random_sweep(dut: Any) -> None:
    """Run the harness's random generator to its vector target."""
    seed = int(os.environ.get("FROST_FP_EQUIV_SEED", "0x20260926"), 0)
    await setup(dut, seed=seed)

    target = int(dut.o_vector_target.value)
    dut.i_gen_enable.value = 1
    budget = target * SWEEP_CYCLES_PER_VECTOR + 10000
    elapsed = 0
    while elapsed < budget:
        await ClockCycles(dut.i_clk, 5000)
        elapsed += 5000
        if int(dut.o_done.value) or int(dut.o_mismatches.value):
            break
    dut.i_gen_enable.value = 0
    await RisingEdge(dut.i_clk)

    _check_counters(dut, target)
    dut._log.info(
        "Packed one-ULP cancellations %d, bins %#x",
        int(dut.o_near_count.value),
        int(dut.o_near_bins.value),
    )
    if target >= 100_000:
        assert int(dut.o_near_count.value) >= 8
        assert int(dut.o_near_bins.value) == 0xFF
        assert int(dut.o_half_bins.value) == (1 << 48) - 1
        assert int(dut.o_integer_bins.value) == 0xFFFF
        # Each half-precision operation in each rounding mode.
        assert int(dut.o_half_op_bins.value) == (1 << 160) - 1
        assert int(dut.o_half_near_bins.value) == 3
    dut._log.info(
        "random sweep vectors: %d (seed 0x%X, longest latency %d cycles)",
        target,
        seed,
        int(dut.o_max_latency.value),
    )


# ============================================================================
# Kill behavior
# ============================================================================
@cocotb.test()
async def test_kill_leaves_no_residue(dut: Any) -> None:
    """Killing an operation at any cycle drops it and leaves the next one exact."""
    await setup(dut)
    inj = Injector(dut)
    dut.i_kill_enable.value = 1

    vectors = [
        ("FDIV_D", DP_CORNERS[13], DP_CORNERS[12], 0),
        ("FDIV_S", box(sp(1.0)), box(sp(3.0)), 0),
        ("FSQRT_S", box(sp(2.0)), 0, 0),
        ("FSQRT_D", dp(2.0), 0, 0),
        ("FMADD_D", dp(1.5), dp(3.0), dp(-4.5)),
        ("FMUL_S", box(sp(1.5)), box(0x0000_0003), 0),
        ("FADD_D", DP_CORNERS[2], dp(-1.0), 0),
        ("FCVT_L_D", dp(-12345.75), 0, 0),
        ("FCVT_W_H", box16(hp(-12.5)), 0, 0),
        ("FCVT_S_L", 0x0000_0000_0000_0005, 0, 0),
        ("FCVT_S_D", DP_CORNERS[23], 0, 0),
        ("FCVT_S_D", dp(1.5), 0, 0),
        ("FCVT_D_S", box(sp(1.5)), 0, 0),
        ("FLT_D", dp(1.0), dp(2.0), 0),
        ("FCVT_H_D", dp(65519.0), 0, 0),
        ("FCVT_H_S", box(0x3380_0001), 0, 0),
        ("FCVT_H_S", box(sp(1.5)), 0, 0),
        ("FCVT_S_H", box16(0x0001), 0, 0),
        ("FCVT_S_H", box16(hp(1.5)), 0, 0),
        ("FROUNDNX_D", dp(-2.5), 0, 0),
        ("FCVTMOD_W_D", dp(2.0**70 + 2.0**40), 0, 0),
        ("FDIV_H", box16(hp(1.0)), box16(hp(3.0)), 0),
        ("FSQRT_H", box16(hp(2.0)), 0, 0),
    ]
    # Non-square subnormals visit NORM and SETUP as well as every root step.
    if hasattr(dut, "g_div_unit"):
        vectors.extend(
            [
                ("FSQRT_H", box16(3), 0, 0),
                ("FSQRT_S", box(3), 0, 0),
                ("FSQRT_D", 3, 0, 0),
            ]
        )
    if os.getenv("FROST_TEST_BF16"):
        vectors.extend(
            [
                ("FCVT_S_BF16", box16(0x7F81), 0, 0),
                ("FCVT_BF16_S", box(0x007F8000), 0, 0),
            ]
        )
    # Include every original delay, all intervening cycles through DONE on
    # the long divides and roots, and a late point after ordinary completion.
    for use_reset in (False, True):
        dut.i_use_reset.value = int(use_reset)
        action = "reset" if use_reset else "kill"
        counter = dut.o_resets if use_reset else dut.o_kills
        for op, a, b, c in vectors:
            dropped: list[int] = []
            visible: list[int] = []
            for delay in (*range(90), 144):
                dut.i_kill_delay.value = delay
                before = int(counter.value)
                done = int(dut.o_visible_done.value)
                await inj.run(op, 0, a, b, c, cycles=KILL_VECTOR_CYCLES)
                if int(counter.value) != before:
                    assert int(counter.value) == before + 1
                    assert (
                        int(dut.o_last_kill_op.value) == fp_operation(_INSTR_OPS, op)[0]
                    )
                    assert int(dut.o_last_kill_delay.value) == delay
                    dropped.append(delay)
                if int(dut.o_visible_done.value) != done:
                    visible.append(delay)
            _check_counters(dut, inj.count)
            assert (
                len(visible) == 1 and dropped and dropped == list(range(visible[0]))
            ), (action, op, dropped, visible)
            dut._log.info(
                "%s %s: %d in flight (delays 0..%d), visible DONE at %d",
                action,
                op,
                len(dropped),
                dropped[-1],
                visible[0],
            )

    assert int(dut.o_sentinels.value) == inj.count
    assert int(dut.o_early_done.value) > 0
    dut._log.info(
        "cancellation vectors: %d, kills: %d, resets: %d, early completions: %d",
        inj.count,
        int(dut.o_kills.value),
        int(dut.o_resets.value),
        int(dut.o_early_done.value),
    )


@cocotb.test()
async def test_random_kill_sweep(dut: Any) -> None:
    """Exercise bounded random kill delays separately from the full clean sweep."""
    seed = int(os.environ.get("FROST_FP_EQUIV_SEED", "0x20260926"), 0)
    await setup(dut, seed=seed)
    target = min(int(dut.o_vector_target.value), 1024)
    dut.i_kill_enable.value = 1
    dut.i_gen_enable.value = 1
    hits: Counter[tuple[str, int]] = Counter()
    names = {value: name for name, value in _INSTR_OPS.items()}
    kills = 0
    for _ in range(target):
        await with_timeout(
            RisingEdge(dut.o_ext_ready), KILL_VECTOR_CYCLES * CLOCK_PERIOD_NS, "ns"
        )
        await FallingEdge(dut.i_clk)
        if int(dut.o_kills.value) != kills:
            kills += 1
            assert int(dut.o_kills.value) == kills
            delay = int(dut.o_last_kill_delay.value)
            assert 0 <= delay < 32
            hits[names[int(dut.o_last_kill_op.value)], delay] += 1
    dut.i_gen_enable.value = 0
    await ClockCycles(dut.i_clk, 10)
    _check_counters(dut, target)
    assert int(dut.o_sentinels.value) == target
    assert kills > 0, f"no random in-flight kills, seed={seed:#x}"
    dut._log.info(
        "random kill sweep seed=%#x vectors=%d kills=%d op/delay hits=%s",
        seed,
        target,
        kills,
        dict(sorted(hits.items())),
    )


if os.getenv("FROST_TEST_BF16"):

    @cocotb.test()
    async def bf16_boxes(dut: Any) -> None:
        """Exercise both scalar formats, negative rounding/tininess, boxes and kill."""
        await setup(dut)
        injector = Injector(dut)
        for rm in range(5):
            for op, width, payloads in (
                (
                    "FCVT_S_BF16",
                    16,
                    (0x7F81, 0xFFC1, 0x0001, 0x8000, 0x7F7F, 0x8001, 0xFF7F),
                ),
                (
                    "FCVT_BF16_S",
                    32,
                    (
                        0x7F800001,
                        0x007F8000,
                        0x007FC000,
                        0x7F7FFFFF,
                        0x3F808000,
                        # Negative odd ties, negative overflow, negative tininess.
                        0x807F8000,
                        0x807F8001,
                        0x807FBFFF,
                        0x807FC000,
                        0xFF7FFFFF,
                        0xFF7F8000,
                        0x3F818000,
                        0xBF818000,
                        0xBF808000,
                        0x80000000,
                        0xFF800000,
                    ),
                ),
            ):
                for idx, x in enumerate(payloads):
                    value = box16(x) if width == 16 else box(x)
                    await injector.run(op, rm, value)
                    assert int(dut.o_last_latency.value) == 4
                    # Sweep every upper NaN-box bit on the primary payloads.
                    if idx < 5:
                        for bit in range(width, 64):
                            await injector.run(op, rm, value ^ (1 << bit))
                            assert int(dut.o_last_latency.value) == 4
        _check_counters(dut, injector.count)

        # In-flight kill and reset must flush bf16_convert cleanly without residue.
        dut.i_kill_enable.value = 1
        for use_reset in (False, True):
            dut.i_use_reset.value = int(use_reset)
            counter = dut.o_resets if use_reset else dut.o_kills
            for op, a in (
                ("FCVT_S_BF16", box16(0x7F81)),
                ("FCVT_BF16_S", box(0x807F8000)),
            ):
                dropped: list[int] = []
                visible: list[int] = []
                for delay in range(6):
                    dut.i_kill_delay.value = delay
                    before = int(counter.value)
                    done = int(dut.o_visible_done.value)
                    await injector.run(op, 0, a, 0, 0, cycles=KILL_VECTOR_CYCLES)
                    if int(counter.value) != before:
                        assert int(counter.value) == before + 1
                        dropped.append(delay)
                    if int(dut.o_visible_done.value) != done:
                        visible.append(delay)
                _check_counters(dut, injector.count)
                assert (
                    len(visible) == 1 and dropped and dropped == list(range(visible[0]))
                ), (use_reset, op, dropped, visible)
        dut.i_kill_enable.value = 0
        dut.i_use_reset.value = 0


@cocotb.test()
async def test_late_exact_digits(dut: Any) -> None:
    """Check exact exits at every attainable digit and the encodings on either side."""
    await setup(dut)
    inj = Injector(dut)
    unified = _expected_div_unit()

    async def check(op: str, a: int, b: int, cycles: int) -> None:
        for rm in ROUNDING_MODES:
            await inj.run(op, rm, a, b)
            if unified:
                actual = int(dut.o_last_latency.value)
                assert actual == cycles, (op, rm, hex(a), hex(b), actual, cycles)

    for fmt, width, frac, bias, div_steps, root_steps in (
        ("H", 16, 10, 15, 4, 4),
        ("S", 32, 23, 127, 7, 8),
        ("D", 64, 52, 1023, 14, 18),
    ):
        high = MASK64 ^ ((1 << width) - 1)
        unit = 1 << frac
        for k in range(2, frac):
            # Divide 1.5 * (1 + 2^-k) at the minimum normal exponent
            # by 1.5 * 2^(frac-k+1). In units of the least subnormal
            # the quotient is exactly 2^(k-1) + 1/2. Its neighbors
            # cannot divide exactly because their numerators lack a
            # factor of three. The unrounded significand ratio divided
            # by two needs k+1 bits, four per digit, then a zero check.
            a = 3 * unit // 2 + (3 * unit >> (k + 1))
            b = ((bias + frac - k + 1) << frac) | (unit >> 1)
            digits = (k + 4) // 4
            for delta in (-1, 0, 1):
                steps = div_steps if delta else min(div_steps, digits + 1)
                for sign in (0, 1 << (width - 1)):
                    await check(
                        f"FDIV_{fmt}", high | sign | (a + delta), high | b, 5 + steps
                    )

        for shift in (0, 2):
            # (1 + 2^-k)^2, optionally scaled by 2^(emin-2).
            # The first k bits of the root fraction take ceil(k/3)
            # digits. An adjacent input can have a zero partial
            # remainder with unconsumed radicand bits still to come.
            for k in range(2, (frac - shift) // 2 + 1):
                square = unit + (unit >> (k - 1)) + (unit >> (2 * k))
                a = square >> shift if shift else (bias - 1) * unit + square
                digits = (k + 2) // 3
                for delta in (-1, 0, 1):
                    steps = root_steps if delta else digits + 1
                    await check(
                        f"FSQRT_{fmt}", high | (a + delta), 0, 4 + shift + steps
                    )
    _check_counters(dut, inj.count)
    dut._log.info("exact digits and adjacent encodings: %d vectors", inj.count)
