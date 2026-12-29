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

"""Pipelined reciprocal estimates: table indices, blz boundaries, mixed o_fmt, and reset."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from .test_vec_fp_exec import FLAGS, ROUNDING, fp_call

FMT_CODE = {16: 1, 32: 2, 64: 3}
FRAC_BITS = {16: 10, 32: 23, 64: 52}
EXP_BITS = {16: 5, 32: 8, 64: 11}
READY_MASK = 0b1110


def _softfloat_estimate(width: int, rsqrt: int, rm: int, value: int) -> tuple[int, int]:
    """Return (expected_bits, expected_flags) from SoftFloat."""
    ROUNDING.value = rm
    FLAGS.value = 0
    op = "rsqrte7" if rsqrt else "recip7"
    result = int(fp_call(width, op, value))
    return result, int(FLAGS.value)


def _format_boundary_values(width: int) -> list[int]:
    """Build boundary values covering normals, subnormals (blz=0..3), zeros, Infs, NaNs."""
    frac = FRAC_BITS[width]
    exp = EXP_BITS[width]
    maximum = (1 << exp) - 1
    bias = maximum // 2
    values: set[int] = {
        (e << frac) | (index << (frac - 7)) | low
        for e in (0, 1, 2, bias, bias + 1, maximum - 2, maximum - 1, maximum)
        for index in range(128)
        for low in (0, (1 << (frac - 7)) - 1)
    }
    # Explicit subnormal blz=1,2,3 (lz53=1,2,3) and smallest-normal (blz=0) edges.
    values.update((1 << bit) for bit in range(frac))
    values.update((1 << bit) - 1 for bit in range(frac + 1))
    values.update(
        {
            1 << frac,  # smallest normal (blz=0 -> out_exp=2*bias-2)
            1 << (frac - 1),  # subnormal blz=1 -> out_exp=2*bias-1 (finite)
            (1 << frac) - 1,  # max subnormal (blz=1)
            1 << (frac - 2),  # rec7 at blz=2: maximum normal exponent, no OF or NX
            (1 << (frac - 1)) - 1,  # max blz=2 subnormal (no OF)
            1 << (frac - 3),  # subnormal blz=3 -> out_exp=2*bias+1 (OF | NX)
            (1 << (frac - 2)) - 1,  # max blz=3 subnormal (OF | NX)
            (maximum << frac) | 1,  # sNaN
            (maximum << frac) | (1 << (frac - 1)),  # canonical qNaN
            ((maximum - 1) << frac),  # max normal exponent, subnormal estimate
            ((maximum - 2) << frac),  # 2*bias-1 normal (out_exp=0 -> >>1 subnormal)
        }
    )
    return sorted(values)


async def _reset_dut(dut: Any) -> None:
    """Start clock and reset the 4-stage estimate pipeline."""
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_fmt.value = 0
    dut.i_rsqrt.value = 0
    dut.i_rm.value = 0
    dut.i_a.value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


async def _stream_cases(
    dut: Any,
    cases: list[tuple[int, int, int, int, int, int, int]],
    *,
    latency: int = 4,
    negative: bool = False,
) -> int:
    """Stream (width, fmt, rsqrt, rm, raw_input, want_res, want_flags) back-to-back."""
    pending: dict[int, tuple[int, int, int, str]] = {}
    cycle = 0
    checked = 0
    total = len(cases)

    for idx in range(total + latency + 2):
        if idx < total:
            width, fmt, rsqrt, rm, raw, want_res, want_flags = cases[idx]
            if negative and idx == 0:
                want_res ^= 1
            dut.i_valid.value = 1
            dut.i_fmt.value = fmt
            dut.i_rsqrt.value = rsqrt
            dut.i_rm.value = rm
            dut.i_a.value = raw
            due = cycle + latency - 1
            pending[due] = (
                fmt,
                want_res,
                want_flags,
                f"w={width} rsqrt={rsqrt} rm={rm} a={raw:#x}",
            )
        else:
            dut.i_valid.value = 0
            dut.i_fmt.value = 0
            dut.i_rsqrt.value = 0
            dut.i_rm.value = 0
            dut.i_a.value = 0

        await RisingEdge(dut.i_clk)
        await ReadOnly()

        assert int(dut.o_ready.value) == READY_MASK, "unexpected o_ready"
        assert int(dut.o_ready_next.value) == READY_MASK, "unexpected o_ready_next"
        assert int(dut.o_pmu_normalize.value) == 0, "o_pmu_normalize must stay low"

        expected = pending.pop(cycle, None)
        assert int(dut.o_valid.value) == int(expected is not None), (
            f"cycle {cycle}: o_valid={int(dut.o_valid.value)}, expected={expected is not None}"
        )
        if expected is not None:
            want_fmt, want_res, want_flags, ctx = expected
            got = (
                int(dut.o_fmt.value),
                int(dut.o_result.value),
                int(dut.o_flags.value),
            )
            assert got == (want_fmt, want_res, want_flags), (
                f"{ctx}: got {got} != expected {(want_fmt, want_res, want_flags)}"
            )
            checked += 1

        await FallingEdge(dut.i_clk)
        cycle += 1

    assert not pending, f"missing outputs: {pending}"
    return checked


@cocotb.test()
async def estimates_against_softfloat(dut: Any) -> None:
    """Stream every table index, boundary, rounding mode, and sign back-to-back."""
    width = int(os.getenv("FROST_ESTIMATE_WIDTH", "32"))
    fmt = FMT_CODE[width]
    latency = 4 + int(os.getenv("FROST_VECTOR_LATENCY_NEGATIVE", "0"))
    negative = bool(int(os.getenv("FROST_VECTOR_NEGATIVE_CONTROL", "0")))
    values = _format_boundary_values(width)

    await _reset_dut(dut)
    cases: list[tuple[int, int, int, int, int, int, int]] = []
    # Stamp nonzero garbage above narrow formats to ensure clean truncation.
    upper_garbage = (
        0xDEAD_BEEF_CAFE_0000
        if width == 16
        else 0xA5A5_5A5A_0000_0000
        if width == 32
        else 0
    )
    for rsqrt in (0, 1):
        for rm in range(5):
            for sign in (0, 1):
                for value in values:
                    val = value | (sign << (width - 1))
                    want_res, want_flags = _softfloat_estimate(width, rsqrt, rm, val)
                    cases.append(
                        (
                            width,
                            fmt,
                            rsqrt,
                            rm,
                            val | upper_garbage,
                            want_res,
                            want_flags,
                        )
                    )
    checked = await _stream_cases(dut, cases, latency=latency, negative=negative)
    assert checked == len(cases)
    dut._log.info(
        "FP%d pipelined estimate: %d back-to-back cases matched (lat=%d)",
        width,
        checked,
        latency,
    )


@cocotb.test()
async def test_vec_fp_estimate_mixed_format_pipeline(dut: Any) -> None:
    """Interleave FP16/FP32/FP64 every cycle and verify pipelined o_fmt and blz=0..3."""
    await _reset_dut(dut)
    cases: list[tuple[int, int, int, int, int, int, int]] = []
    widths = (16, 32, 64)
    # Build targeted corner vectors per format (blz=0,1,2,3, subnormal out, specials).
    per_width: dict[int, list[int]] = {}
    for w in widths:
        frac = FRAC_BITS[w]
        exp = EXP_BITS[w]
        maximum = (1 << exp) - 1
        sign_bit = 1 << (w - 1)
        base = [
            0,  # +0.0
            sign_bit,  # -0.0
            1,  # min subnormal (blz=frac -> OF|NX for rec7, normal for rsqrt7)
            1 << (frac - 3),  # blz=3 (OF|NX for rec7)
            (1 << (frac - 2)) - 1,  # max blz=3 (OF|NX for rec7)
            1 << (frac - 2),  # rec7 at blz=2: maximum normal exponent, no OF or NX
            (1 << (frac - 1)) - 1,  # largest input with blz=2
            1 << (frac - 1),  # blz=1 (out_exp=2*bias-1)
            (1 << frac) - 1,  # max subnormal (blz=1)
            1 << frac,  # smallest normal (blz=0 -> out_exp=2*bias-2)
            ((maximum - 2) << frac) | (3 << (frac - 7)),  # out_exp=0 (>>1 subnormal)
            ((maximum - 1) << frac) | (5 << (frac - 7)),  # out_exp=-1 (>>2 subnormal)
            maximum << frac,  # +Inf
            sign_bit | (maximum << frac),  # -Inf
            (maximum << frac) | 1,  # sNaN
            (maximum << frac) | (1 << (frac - 1)),  # qNaN
            sign_bit
            | (1 << (frac - 2)),  # negative blz=2 (no OF for rec7, NV for rsqrt7)
            sign_bit
            | (1 << (frac - 3)),  # negative blz=3 (OF|NX for rec7, NV for rsqrt7)
        ]
        per_width[w] = base

    # Interleave FP16 -> FP32 -> FP64 -> FP64 -> FP16 -> FP32 across all rm and ops.
    pattern = (16, 32, 64, 64, 16, 32)
    step = 0
    for rsqrt in (0, 1):
        for rm in range(5):
            for idx in range(len(per_width[16])):
                w = pattern[step % len(pattern)]
                step += 1
                val = per_width[w][idx]
                upper = (
                    0xBEEF_CAFE_1234_0000
                    if w == 16
                    else 0xFEED_FACE_0000_0000
                    if w == 32
                    else 0
                )
                want_res, want_flags = _softfloat_estimate(w, rsqrt, rm, val)
                cases.append(
                    (w, FMT_CODE[w], rsqrt, rm, val | upper, want_res, want_flags)
                )
                # Also emit the other two widths on consecutive cycles for this corner.
                for other_w in widths:
                    if other_w == w:
                        continue
                    oval = per_width[other_w][idx]
                    oup = (
                        0x1357_2468_ABCD_0000
                        if other_w == 16
                        else 0xCAFE_BABE_0000_0000
                        if other_w == 32
                        else 0
                    )
                    ores, ofl = _softfloat_estimate(other_w, rsqrt, rm, oval)
                    cases.append(
                        (other_w, FMT_CODE[other_w], rsqrt, rm, oval | oup, ores, ofl)
                    )

    checked = await _stream_cases(dut, cases, latency=4)
    assert checked == len(cases)
    dut._log.info("Mixed-format pipelined stream: %d cases matched", checked)


@cocotb.test()
async def test_vec_fp_estimate_pipeline_reset(dut: Any) -> None:
    """Mid-flight reset flushes all 4 stages with zero leaked valid pulses."""
    await _reset_dut(dut)

    # Fill all 4 stages so o_valid is high before asserting synchronous reset.
    inflight = [
        (1, 0, 1, 0x0001),  # FP16 min subnormal (RTZ overflow)
        (2, 1, 3, 0x80000000),  # FP32 -0.0 rsqrt7 (-Inf, DZ)
        (3, 0, 0, 0xFFF0000000000000),  # FP64 -Inf rec7 (-0.0)
        (1, 0, 0, 0x0100),  # FP16 rec7 completes the four-input burst.
    ]
    for idx, (fmt, rsqrt, rm, val) in enumerate(inflight):
        dut.i_valid.value = 1
        dut.i_fmt.value = fmt
        dut.i_rsqrt.value = rsqrt
        dut.i_rm.value = rm
        dut.i_a.value = val
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == int(idx == 3)
        assert int(dut.o_ready.value) == READY_MASK
        assert int(dut.o_ready_next.value) == READY_MASK
        await FallingEdge(dut.i_clk)

    # Pulse reset while all 3 stages hold live operations and o_valid is high.
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    assert int(dut.o_valid.value) == 0
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # Confirm 5 idle cycles emit zero stale outputs.
    for _ in range(5):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == 0
        assert int(dut.o_ready.value) == READY_MASK
        assert int(dut.o_ready_next.value) == READY_MASK
        await FallingEdge(dut.i_clk)

    # Follow with a fresh back-to-back mixed-format burst and verify exact results.
    fresh_specs = [
        (16, 0, 0, 0x0100),  # FP16 rec7: maximum normal exponent, no OF or NX
        (16, 0, 1, 0x0080),  # FP16 blz=3 RTZ -> max finite, OF|NX
        (32, 0, 0, 0x00200000),  # FP32 rec7: maximum normal exponent, no OF or NX
        (64, 1, 0, 0x8000000000000000),  # FP64 -0.0 rsqrt7 -> -Inf, DZ
    ]
    fresh_cases = [
        (w, FMT_CODE[w], rsqrt, rm, val, *_softfloat_estimate(w, rsqrt, rm, val))
        for w, rsqrt, rm, val in fresh_specs
    ]
    checked = await _stream_cases(dut, fresh_cases, latency=4)
    assert checked == len(fresh_cases)
