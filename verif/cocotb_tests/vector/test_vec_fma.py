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

"""Check vec_fma bit for bit against Berkeley SoftFloat.

The reference is Spike's build of SoftFloat in the frost image
(/usr/local/lib/libsoftfloat.so), called through ctypes: f16/f32/f64 mulAdd,
mul and add with softfloat_roundingMode set to the operation's rounding mode
and softfloat_exceptionFlags read afterwards (the same bit order as fflags).
Operands mix random values with zeros, infinities, quiet and signaling NaNs,
subnormals, the largest finite values and addends close to minus the product,
so cancellation, subnormal results, overflow and every rounding mode are
reached. Extra FMAs pair subnormal addends with products near the smallest
normal and check cancellation to the least subnormal and half the smallest
normal. A separate test crosses exact ties and both flanks at the range
limits, dominant addend clamps and NaN precedence at the build format.
"""

import ctypes
import os
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from ..fma_cases import RANDOM_SUBNORMAL_FMAS, subnormal_fmas
from ..fp_boundaries import (
    FUSED_SIGNS,
    Case,
    Coverage,
    Format,
    arithmetic_cases,
    boundary_rng,
)
from .pipeline import issue_slots

LATENCY = 14
LIB = ctypes.CDLL("/usr/local/lib/libsoftfloat.so")
ROUNDING = ctypes.c_uint8.in_dll(LIB, "softfloat_roundingMode")
FLAGS = ctypes.c_uint8.in_dll(LIB, "softfloat_exceptionFlags")
TININESS = ctypes.c_uint8.in_dll(LIB, "softfloat_detectTininess")


def functions(width: int) -> tuple[Any, Any, Any]:
    """Return SoftFloat's mulAdd, mul and add for a format width."""
    ctype = {16: ctypes.c_uint16, 32: ctypes.c_uint32, 64: ctypes.c_uint64}[width]
    name = {16: "f16", 32: "f32", 64: "f64"}[width]
    mul_add = getattr(LIB, f"{name}_mulAdd")
    mul = getattr(LIB, f"{name}_mul")
    add = getattr(LIB, f"{name}_add")
    for f in (mul_add, mul, add):
        f.restype = ctype
    mul_add.argtypes = [ctype, ctype, ctype]
    mul.argtypes = [ctype, ctype]
    add.argtypes = [ctype, ctype]
    return mul_add, mul, add


def reference(
    fns: tuple[Any, Any, Any],
    width: int,
    op: int,
    neg_prod: int,
    neg_add: int,
    rm: int,
    a: int,
    b: int,
    c: int,
) -> tuple[int, int]:
    """Return (result, flags) as SoftFloat computes them."""
    mul_add, mul, add = fns
    sign = 1 << (width - 1)
    TININESS.value = 1  # after rounding, as RISC-V specifies
    ROUNDING.value = rm
    FLAGS.value = 0
    if op == 0:
        r = mul_add(a ^ (sign if neg_prod else 0), b, c ^ (sign if neg_add else 0))
    elif op == 1:
        r = mul(a ^ (sign if neg_prod else 0), b)
    else:
        r = add(a, c ^ (sign if neg_add else 0))
    return int(r), int(FLAGS.value)


def special(rng: random.Random, exp: int, frac: int) -> int:
    """Return a random value, often a special or boundary one."""
    w = 1 + exp + frac
    emax = (1 << exp) - 1
    s = rng.getrandbits(1) << (w - 1)
    pick = rng.random()
    if pick < 0.05:
        return s  # zero
    if pick < 0.08:
        return s | (emax << frac)  # infinity
    if pick < 0.10:
        return (
            s | (emax << frac) | (1 << (frac - 1)) | rng.getrandbits(frac - 1)
        )  # quiet NaN
    if pick < 0.12:
        return s | (emax << frac) | (rng.getrandbits(frac - 1) | 1)  # signaling NaN
    if pick < 0.25:
        return s | rng.getrandbits(frac)  # subnormal
    if pick < 0.30:
        return s | ((emax - 1) << frac) | rng.getrandbits(frac)  # largest binade
    if pick < 0.40:
        return (
            s | (rng.randrange(1, 4) << frac) | rng.getrandbits(frac)
        )  # smallest binades
    return s | (rng.randrange(1, emax) << frac) | rng.getrandbits(frac)


def random_operation(
    rng: random.Random, fns: tuple[Any, Any, Any], width: int
) -> tuple[int, int, int, int, int, int, int]:
    """Draw general vector arithmetic, including heavily cancelling FMAs."""
    frac = {16: 10, 32: 23, 64: 52}[width]
    exp = width - 1 - frac
    op = rng.choice((0, 0, 0, 1, 2))
    neg_prod, neg_add, rm = rng.getrandbits(1), rng.getrandbits(1), rng.randrange(5)
    a, b, c = (special(rng, exp, frac) for _ in range(3))
    if op == 0 and rng.random() < 0.2:
        p, _ = reference(fns, width, 1, neg_prod, 0, 0, a, b, 0)
        c = p ^ ((1 << (width - 1)) if not neg_add else 0) ^ rng.getrandbits(3)
    return op, neg_prod, neg_add, rm, a, b, c


async def reset_fma(dut: Any) -> None:
    """Start the clock, reset the pipeline and leave its inputs idle."""
    Clock(dut.i_clk, 2, unit="ns").start()
    for sig in (
        "i_valid",
        "i_op",
        "i_neg_prod",
        "i_neg_add",
        "i_rm",
        "i_a",
        "i_b",
        "i_c",
    ):
        getattr(dut, sig).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


@cocotb.test()
async def test_vec_fma_softfloat(dut: Any) -> None:
    """Check SoftFloat results and exact return cycles through issue bubbles."""
    width = len(dut.i_a)
    fns = functions(width)
    rng = random.Random(2036 + width)
    await reset_fma(dut)

    boundary = subnormal_fmas(width, 0xF00 + width)
    fmt = Format(width)
    f, n = fmt.frac, fmt.n
    # minsub * 2**(f+1) minus (2*n-1) subnormal units leaves
    # exactly one. The internal magnitude has just bit two set.
    least = (1, fmt.one + (f + 1) * n, fmt.sign | (2 * n - 1))
    # Leave exactly half the smallest normal at the longest left
    # shift limited by the exponent. Half cannot encode 2**(2*f).
    if width == 16:
        # (n+1)**2 - n*(n+2) = 1 at a product exponent of five.
        scaled = fmt.one + 5 * n
        half = (fmt.one + 1, scaled + 1, fmt.sign | (scaled + 2))
    else:
        half = (1, fmt.one + 2 * f * n, fmt.sign | ((f + 1) * n - 1))
    for (a, b, c), exact in ((least, 1), (half, n // 2)):
        assert fmt.value(a) * fmt.value(b) - fmt.value(c ^ fmt.sign) == fmt.value(exact)
        boundary.extend((rm, a, b, c) for rm in range(5))
    count = 60000 + len(boundary)
    pending: dict[int, tuple[int, int, int, int, int, int, int, int, int]] = {}
    checked = 0
    mismatches = []
    for cycle, index in enumerate(issue_slots(count, LATENCY)):
        if index is not None:
            if index < len(boundary):
                op = neg_prod = neg_add = 0
                rm, a, b, c = boundary[index]
            else:
                op, neg_prod, neg_add, rm, a, b, c = random_operation(rng, fns, width)
            dut.i_valid.value = 1
            dut.i_op.value = op
            dut.i_neg_prod.value = neg_prod
            dut.i_neg_add.value = neg_add
            dut.i_rm.value = rm
            dut.i_a.value = a
            dut.i_b.value = b
            dut.i_c.value = c
            r, f = reference(fns, width, op, neg_prod, neg_add, rm, a, b, c)
            pending[cycle] = (op, neg_prod, neg_add, rm, a, b, c, r, f)
        else:
            dut.i_valid.value = 0
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        origin = cycle - LATENCY
        assert int(dut.o_valid.value) == int(origin in pending), (
            f"cycle {cycle}: o_valid does not match the issue schedule"
        )
        if origin in pending:
            op, neg_prod, neg_add, rm, a, b, c, r, f = pending.pop(origin)
            got_r, got_f = int(dut.o_result.value), int(dut.o_flags.value)
            if got_r != r or got_f != f:
                mismatches.append(
                    f"op={op} np={neg_prod} na={neg_add} rm={rm} a={a:#x} b={b:#x} c={c:#x}: "
                    f"{got_r:#x}/{got_f:#04x} want {r:#x}/{f:#04x}"
                )
            checked += 1
        await FallingEdge(dut.i_clk)
    for m in mismatches[:20]:
        dut._log.error(m)
    assert not mismatches, (
        f"{len(mismatches)} of {checked} operations disagreed with SoftFloat"
    )
    assert checked == count and not pending
    dut._log.info(
        "FP%d matched SoftFloat on %d operations including %d directed FMAs and %d random subnormal FMAs",
        width,
        checked,
        len(boundary) - RANDOM_SUBNORMAL_FMAS,
        RANDOM_SUBNORMAL_FMAS,
    )


@cocotb.test()
async def test_fp_boundaries(dut: Any) -> None:
    """Check fused ties, clamp edges and NaN precedence across bubbles."""
    width = len(dut.i_a)
    cases = arithmetic_cases(width)
    coverage = Coverage(dut, cases)
    boundary_rng(dut).shuffle(cases)
    fns = functions(width)
    await reset_fma(dut)
    pending: dict[int, tuple[Case, tuple[int, int]]] = {}
    for cycle, index in enumerate(issue_slots(len(cases), LATENCY)):
        dut.i_valid.value = index is not None
        if index is not None:
            case = cases[index]
            op = {"mul": 1, "add": 2}.get(case.op, 0)
            np, na = FUSED_SIGNS.get(case.op, (0, 0))
            dut.i_op.value = op
            dut.i_neg_prod.value = np
            dut.i_neg_add.value = na
            dut.i_rm.value = case.rm
            dut.i_a.value = case.a
            dut.i_b.value = case.b
            dut.i_c.value = case.c
            pending[cycle + LATENCY] = (
                case,
                reference(fns, width, op, np, na, case.rm, case.a, case.b, case.c),
            )
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        if index is not None:
            # No ready input on this pipeline. Every valid edge accepts.
            assert int(dut.i_valid.value)
            coverage.accept(cases[index])
        assert int(dut.o_valid.value) == int(cycle in pending), cycle
        if cycle in pending:
            returned, expected = pending.pop(cycle)
            actual = int(dut.o_result.value), int(dut.o_flags.value)
            coverage.compare(returned, actual, expected)
        await FallingEdge(dut.i_clk)
    assert not pending
    coverage.finish()


if "-GEXP=5" in os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "").split():

    @cocotb.test()
    async def half_fma_min_subnormal_rounds_to_nearest(dut: Any) -> None:
        """Check element 10 of the VLEN 256 vfmacc.vf regression."""
        assert len(dut.i_a) == 16
        # In units of 2^-24 the exact sum is -8216 + 1. Neighbors
        # -8208 and -8216 are seven and one units away, respectively.
        expected = (0x9003, 1)
        assert reference(functions(16), 16, 0, 0, 0, 0, 1, 0xF003, 1) == expected
        await reset_fma(dut)
        dut.i_a.value = 1
        dut.i_b.value = 0xF003
        dut.i_c.value = 1
        for cycle in range(LATENCY + 3):
            dut.i_valid.value = int(cycle == 0)
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert int(dut.o_valid.value) == int(cycle == LATENCY)
            if cycle == LATENCY:
                actual = int(dut.o_result.value), int(dut.o_flags.value)
                assert actual == expected
            await FallingEdge(dut.i_clk)
