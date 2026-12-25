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

"""Check the vector adapter's arithmetic, boxing, formats and reset ownership."""

import random
from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from ..fma_cases import RANDOM_SUBNORMAL_FMAS, subnormal_fmas
from .test_vec_fma import functions, random_operation, reference

# The sampling edge produces the first of the scalar core's seven registers.
LAST = 6


def directed_cases() -> list[tuple[int, int, int, int, int, int, int, int, str]]:
    """Exercise adapter-specific signs, ignored operands, boxing and format runs."""
    cases = []
    for width in (32, 64):
        sign = 1 << (width - 1)
        one = 0x3F800000 if width == 32 else 0x3FF0000000000000
        snan = 0x7F800001 if width == 32 else 0x7FF0000000000001
        for rm in range(5):
            for a, b in product((0, sign), repeat=2):
                cases.append((width, 1, 1, 0, rm, a, b, 0, "negated zero product"))
            for np, na in product(range(2), repeat=2):
                cases.append(
                    (
                        width,
                        1,
                        np,
                        na,
                        rm,
                        one,
                        one,
                        snan,
                        "multiply ignores signaling addend",
                    )
                )
                cases.append(
                    (
                        width,
                        2,
                        np,
                        na,
                        rm,
                        one,
                        snan,
                        one,
                        "add ignores signaling multiplier and product sign",
                    )
                )
    for upper in product((0, 0x7FFFFFFF, 0xFFFFFFFE, 0xFFFFFFFF), repeat=3):
        a, b, c = tuple(
            (hi << 32) | lo
            for hi, lo in zip(upper, (0x3F800000, 0x40000000, 0x40400000))
        )
        for rm, op in product(range(5), range(3)):
            cases.append((32, op, 1, 0, rm, a, b, c, "raw vector upper halves"))
    for widths in ((64,) * 7 + (32,), (32,) * 7 + (64,)):
        for rm in range(5):
            for index, width in enumerate(widths):
                one = 0x3F800000 if width == 32 else 0x3FF0000000000000
                cases.append(
                    (
                        width,
                        index % 3,
                        index % 2,
                        (index // 2) % 2,
                        rm,
                        one,
                        one,
                        one,
                        "asymmetric format transition",
                    )
                )
    return cases


@cocotb.test()
async def adapter_corners(dut: Any) -> None:
    """Check the deterministic adapter matrix at one launch per clock."""
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_valid.value = 0
    dut.i_half.value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    cases = directed_cases()
    pending: dict[int, tuple[int, int, int, str]] = {}
    fns = {width: functions(width) for width in (32, 64)}
    checked = 0
    for cycle in range(len(cases) + LAST + 1):
        dut.i_valid.value = cycle < len(cases)
        if cycle < len(cases):
            width, op, np, na, rm, a, b, c, label = cases[cycle]
            mask = (1 << width) - 1
            result, flags = reference(
                fns[width], width, op, np, na, rm, a & mask, b & mask, c & mask
            )
            context = f"{label}: {width=} {op=} {np=} {na=} {rm=} {a=:x} {b=:x} {c=:x}"
            pending[cycle + LAST] = width, result, flags, context
            for name, value in (
                ("i_double", width == 64),
                ("i_op", op),
                ("i_neg_prod", np),
                ("i_neg_add", na),
                ("i_rm", rm),
                ("i_a", a),
                ("i_b", b),
                ("i_c", c),
            ):
                getattr(dut, name).value = value
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        expected = pending.pop(cycle, None)
        assert int(dut.o_valid.value) == int(expected is not None)
        if expected is not None:
            width, result, flags, context = expected
            assert int(dut.o_double.value) == int(width == 64), context
            assert (int(dut.o_result.value), int(dut.o_flags.value)) == (
                result,
                flags,
            ), context
            checked += 1
        await FallingEdge(dut.i_clk)
    assert checked == len(cases) and not pending
    dut._log.info("Directed F/D adapter: %d exact corner cases", checked)


@cocotb.test()
async def shared_fd_arithmetic(dut: Any) -> None:
    """Check general and subnormal FMAs per format, then mixed formats and resets."""
    Clock(dut.i_clk, 2, unit="ns").start()
    for name in (
        "i_valid",
        "i_double",
        "i_half",
        "i_op",
        "i_neg_prod",
        "i_neg_add",
        "i_rm",
        "i_a",
        "i_b",
        "i_c",
    ):
        getattr(dut, name).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    fns = {w: functions(w) for w in (32, 64)}
    for fixed, general in ((32, 60000), (64, 60000), (0, 16000)):
        rng = random.Random(7301 + fixed)
        boundary = subnormal_fmas(fixed, 0xFD00 + fixed) if fixed else []
        count = general + len(boundary)
        pending: dict[int, tuple[int, int, int, str]] = {}
        checked = 0
        for cycle in range(count + LAST + 1):
            reset = fixed == 0 and count // 2 <= cycle < count // 2 + 3
            dut.i_rst.value = reset
            if reset:
                pending.clear()
            valid = (
                cycle < count and not reset and (fixed != 0 or rng.randrange(8) != 0)
            )
            dut.i_valid.value = valid
            if valid:
                width = fixed or (32 if cycle % 2 == 0 else 64)
                if cycle >= general:
                    op = neg_prod = neg_add = 0
                    rm, a, b, c = boundary[cycle - general]
                else:
                    op, neg_prod, neg_add, rm, a, b, c = random_operation(
                        rng, fns[width], width
                    )
                result, flags = reference(
                    fns[width], width, op, neg_prod, neg_add, rm, a, b, c
                )
                context = f"FP{width} op={op} np={neg_prod} na={neg_add} rm={rm} a={a:#x} b={b:#x} c={c:#x}"
                pending[cycle + LAST] = (width, result, flags, context)
                dut.i_double.value = width == 64
                dut.i_op.value = op
                dut.i_neg_prod.value = neg_prod
                dut.i_neg_add.value = neg_add
                dut.i_rm.value = rm
                # Arbitrary upper halves of raw FP32 vector elements must not
                # be mistaken for malformed scalar NaN boxes.
                for name, value in (("i_a", a), ("i_b", b), ("i_c", c)):
                    getattr(dut, name).value = value | (
                        (rng.getrandbits(32) << 32) if width == 32 else 0
                    )
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            expected = pending.pop(cycle, None)
            assert int(dut.o_valid.value) == int(expected is not None), (
                f"unexpected valid at {fixed=} {cycle=}"
            )
            if expected is not None:
                width, result, flags, context = expected
                assert int(dut.o_double.value) == int(width == 64), context
                got = int(dut.o_result.value), int(dut.o_flags.value)
                assert got == (result, flags), f"{context}: {got} != {(result, flags)}"
                checked += 1
            await FallingEdge(dut.i_clk)
        assert not pending
        if fixed:
            assert checked == count
            dut._log.info(
                "FP%d adapter checked %d directed and %d random subnormal FMAs",
                fixed,
                len(boundary) - RANDOM_SUBNORMAL_FMAS,
                RANDOM_SUBNORMAL_FMAS,
            )
        else:
            assert checked > 13000
        dut._log.info(
            "Shared F/D adapter: %d operations matched SoftFloat, format %s",
            checked,
            fixed or "mixed/reset",
        )
