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

"""Score the pipelined fixed-point lane, including its untruncated result."""

import os
import random
from collections import Counter, deque
from collections.abc import Iterator
from itertools import chain, product
from typing import Any, NamedTuple

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

from .test_vec_engine import signed
from .test_vec_integer_exec import rounded

# vec_pkg::extra_op_e port encodings, in declaration order.
OPS = "ADDU ADD SUBU SUB AADDU AADD ASUBU ASUB SSRL SSRA CLIPU CLIP SMUL ADC MADC SBC MSBC ZEXT SEXT".split()
CARRY = {"ADC", "MADC", "SBC", "MSBC"}
CLIP = {"CLIPU", "CLIP"}
EXTEND = {"ZEXT", "SEXT"}
MASK64 = (1 << 64) - 1
LATENCY = 4


class Case(NamedTuple):
    """One element with source and destination widths in bits."""

    op: str
    sew: int
    aw: int
    rm: int
    a: int
    b: int
    carry: int


def reference(case: Case) -> tuple[int, bool]:
    """Round exact integers before clamping to the architectural range."""
    op, w, aw, rm, a, b, carry = case
    x, y = signed(a, aw), signed(b, w)
    if op in {"ADDU", "ADD", "SUBU", "SUB"}:
        left, right = (a, b) if op.endswith("U") else (x, y)
        value = left + right if op.startswith("ADD") else left - right
    elif op in {"AADDU", "AADD", "ASUBU", "ASUB"}:
        left, right = (a, b) if op.endswith("U") else (x, y)
        value = rounded(left + right if op.startswith("AADD") else left - right, 1, rm)
    elif op in {"SSRL", "SSRA", "CLIPU", "CLIP"}:
        value = rounded(x if op in {"SSRA", "CLIP"} else a, b % aw, rm)
    elif op == "SMUL":
        value = rounded(x * y, w - 1, rm)
    elif op in CARRY:
        value = a + b + carry if op in {"ADC", "MADC"} else a - b - carry
        if op == "MADC":
            value = int(value >= 1 << w)
        if op == "MSBC":
            value = int(value < 0)
    elif op in EXTEND:
        value = x if op == "SEXT" else a
    else:
        raise AssertionError(op)

    if op in {"ADDU", "SUBU", "CLIPU"}:
        lo, hi = 0, (1 << w) - 1
    elif op in {"ADD", "SUB", "CLIP", "SMUL"}:
        lo, hi = -(1 << (w - 1)), (1 << (w - 1)) - 1
    else:
        return value & MASK64, False
    clipped = max(lo, min(value, hi))
    return clipped & MASK64, clipped != value


def byte_pairs() -> Iterator[Case]:
    """Visit every byte pair in every mode, including both carry inputs."""
    for op in OPS:
        if op in EXTEND:
            continue
        # Clips always consume a double-width source. Also exercise its
        # high byte and every effective shift in the boundary stream.
        aw = 16 if op in CLIP else 8
        for carry in (0, 1) if op in CARRY else (0,):
            for a, b, rm in product(range(256), range(256), range(4)):
                yield Case(op, 8, aw, rm, a, b, carry)


def edges(w: int) -> tuple[int, ...]:
    """Include the neighbors of zero and of both signed endpoints."""
    high = 1 << (w - 1)
    return (0, 1, 2, high - 2, high - 1, high, high + 1, 2 * high - 2, 2 * high - 1)


def boundaries() -> Iterator[Case]:
    """Mix widths, modes, saturation edges, ignored shift bits and exact ties."""
    widths = (8, 16, 32, 64)
    for op, w in product(OPS, widths):
        if op in EXTEND:
            for aw in widths:
                if aw < w:
                    for a, rm in product(edges(aw), range(4)):
                        yield Case(op, w, aw, rm, a, 0, 0)
            continue
        aw = 2 * w if op in CLIP else w
        if aw > 64:
            continue
        carries = (0, 1) if op in CARRY else (0,)
        for a, b, rm, carry in product(edges(aw), edges(w), range(4), carries):
            yield Case(op, w, aw, rm, a, b, carry)
        if op not in {"SSRL", "SSRA", "CLIPU", "CLIP"}:
            continue
        # For clips, a rounding increment can be the only cause of saturation.
        high = 1 << (w - 1)
        for shift in range(1, aw):
            half = 1 << (shift - 1)
            for kept, delta in product(
                (-high - 1, -2, -1, 0, 1, high - 1, 2 * high - 1), (-1, 0, 1)
            ):
                a = ((kept << shift) + half + delta) % (1 << aw)
                for rm in range(4):
                    yield Case(op, w, aw, rm, a, shift, 0)
                    yield Case(op, w, aw, rm, a, shift + aw, 0)


@cocotb.test()
async def fixed_arithmetic(dut: Any) -> None:
    """Require one result and the right saturation bit four edges after each input."""
    negative = os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    directed = list(boundaries())
    random.Random(0xF17ED).shuffle(directed)
    pending: deque[Case | None] = deque([None] * LATENCY)
    saturated: set[tuple[str, int, int]] = set()
    exhaustive: Counter[tuple[str, int, int]] = Counter()
    accepted = checked = 0

    async def cycle(case: Case | None) -> None:
        nonlocal accepted, checked
        dut.i_valid.value = case is not None
        if case is not None:
            op, w, aw, rm, a, b, carry = case
            # The exhaustive sweep issues all four modes consecutively.
            # Hold the other pins when only the rounding mode changes.
            if accepted < len(directed) or rm == 0:
                dut.i_op.value = OPS.index(op)
                dut.i_sew.value = w.bit_length() - 4
                dut.i_aw.value = aw.bit_length() - 4
                dut.i_a.value = a
                dut.i_b.value = b
                dut.i_carry.value = carry
                if op == "SMUL":
                    # The multiplier is outside this DUT.
                    dut.i_product.value = (signed(a, w) * signed(b, w)) % (1 << 128)
            dut.i_vxrm.value = rm
        await FallingEdge(dut.i_clk)
        sampled = int(dut.i_valid.value)
        assert sampled == (case is not None)
        accepted += sampled
        pending.append(case)
        due = pending.popleft()
        assert int(dut.o_valid.value) == (due is not None), (accepted, due)
        if due is not None:
            expected = reference(due)
            actual = (
                int(dut.o_result.value),
                int(dut.o_sat.value) ^ int(negative and expected[1]),
            )
            assert actual == expected, (due, actual, expected)
            if actual[1]:
                saturated.add((due.op, due.sew, due.rm))
            if checked >= len(directed):
                key = due.op, due.rm, due.carry
                assert (due.a, due.b) == divmod(exhaustive[key], 256), due
                exhaustive[key] += 1
            checked += 1

    for index, case in enumerate(chain(directed, byte_pairs())):
        if index % 257 == 1:
            await cycle(None)
        await cycle(case)
    for _ in range(LATENCY + 2):
        await cycle(None)
    assert saturated == {
        (op, w, rm)
        for op, w, rm in product(
            ("ADDU", "ADD", "SUBU", "SUB", "CLIPU", "CLIP", "SMUL"),
            (8, 16, 32, 64),
            range(4),
        )
        if op not in CLIP or w != 64
    }
    assert exhaustive == {
        (op, rm, carry): 65536
        for op, rm in product(OPS, range(4))
        if op not in EXTEND
        for carry in ((0, 1) if op in CARRY else (0,))
    }
    assert accepted == checked == len(directed) + 84 * 65536
    dut._log.info(
        "checked=%d byte pairs=%d boundary cases=%d",
        checked,
        exhaustive.total(),
        len(directed),
    )
