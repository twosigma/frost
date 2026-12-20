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

"""Score the restoring divider at its extended-operand interface."""

import os
import random
from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

from .test_vec_engine import signed

MASK64 = (1 << 64) - 1
LATENCY = 64


def reference(a: int, b: int, width: int, is_signed: bool, rem: bool) -> int:
    """Divide SEW-sized integers toward zero and return the uncut lane result."""
    if is_signed:
        a, b = signed(a, width), signed(b, width)
    if b == 0:
        return (a if rem else -1) & MASK64
    quotient = abs(a) // abs(b)
    if (a < 0) != (b < 0):
        quotient = -quotient
    # MIN / -1 gives +2**(SEW-1), which wraps back to MIN when cut to SEW.
    return (a - quotient * b if rem else quotient) & MASK64


@cocotb.test()
async def divide_and_cancel(dut: Any) -> None:
    """Check each edge, including a busy offer, a killed return and immediate reuse."""
    rng = random.Random(0xD174)
    negative = os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    assert not int(dut.o_valid.value)
    accepted = checked = cancelled = 0
    for width, is_signed, rem in product((8, 16, 32, 64), (False, True), (False, True)):
        high = 1 << (width - 1)
        mask = 2 * high - 1
        edges = (0, 1, 2, 3, high - 1, high, high + 1, mask - 2, mask - 1, mask)
        pairs = list(product(edges, repeat=2))
        pairs.extend(
            (rng.getrandbits(width), rng.getrandbits(width)) for _ in range(128)
        )
        # Reset on an early, middle or final iteration. Each replacement starts
        # the very next cycle and spans the killed operation's old due date.
        cases: list[tuple[int, int, int]] = []
        for age in (1, 32, LATENCY):
            cases.extend(((high + 1, 3, age), (23, 7, 0)))
        cases.extend((a, b, 0) for a, b in pairs)
        for a, b, kill in cases:
            context = (width, is_signed, rem, hex(a), hex(b), kill)
            expected = reference(a, b, width, is_signed, rem)
            dut.i_rst.value = 0
            dut.i_valid.value = 1
            dut.i_signed.value = is_signed
            dut.i_rem.value = rem
            dut.i_a.value = (signed(a, width) if is_signed else a) & MASK64
            dut.i_b.value = (signed(b, width) if is_signed else b) & MASK64
            await FallingEdge(dut.i_clk)
            assert int(dut.i_valid.value) and not int(dut.o_valid.value), context
            accepted += 1
            # After launch the divider must own its operands and opcode.
            dut.i_a.value = 17
            dut.i_b.value = 5
            dut.i_signed.value = not is_signed
            dut.i_rem.value = not rem
            for age in range(1, (kill or LATENCY) + 1):
                dut.i_rst.value = age == kill
                dut.i_valid.value = age == 13 and bool(a & 1)
                await FallingEdge(dut.i_clk)
                valid = int(dut.o_valid.value) ^ int(negative and age == LATENCY - 1)
                assert valid == (age == LATENCY and not kill), (context, age, valid)
            if kill:
                cancelled += 1
            else:
                actual = int(dut.o_result.value)
                assert actual == expected, (context, hex(actual), hex(expected))
                checked += 1
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_valid.value)
    assert checked == 16 * (3 + 100 + 128) and cancelled == 16 * 3
    assert accepted == checked + cancelled
    dut._log.info("accepted=%d checked=%d cancelled=%d", accepted, checked, cancelled)
