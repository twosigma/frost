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
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from .test_vec_fma import functions, reference, special

# The sampling edge produces the first of the scalar core's seven registers.
LAST = 6


@cocotb.test()
async def shared_fd_arithmetic(dut: Any) -> None:
    """Check 60,000 operations per format, then alternating formats and resets."""
    Clock(dut.i_clk, 2, unit="ns").start()
    for name in (
        "i_valid",
        "i_double",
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
    for fixed, count in ((32, 60000), (64, 60000), (0, 16000)):
        rng = random.Random(7301 + fixed)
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
                frac = 23 if width == 32 else 52
                exp = width - 1 - frac
                op = rng.choice((0, 0, 0, 1, 2))
                neg_prod, neg_add, rm = (
                    rng.getrandbits(1),
                    rng.getrandbits(1),
                    rng.randrange(5),
                )
                a, b, c = (special(rng, exp, frac) for _ in range(3))
                if op == 0 and rng.random() < 0.2:
                    product, _ = reference(
                        fns[width], width, 1, neg_prod, 0, 0, a, b, 0
                    )
                    c = (
                        product
                        ^ ((1 << (width - 1)) if not neg_add else 0)
                        ^ rng.getrandbits(3)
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
        else:
            assert checked > 13000
        dut._log.info(
            "Shared F/D adapter: %d operations matched SoftFloat, format %s",
            checked,
            fixed or "mixed/reset",
        )
