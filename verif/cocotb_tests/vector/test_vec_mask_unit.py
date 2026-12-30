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

"""Check vec_mask_unit against a Python model of each mask instruction.

Random instructions of one to eight steps run in bursts with bubbles, so the state that
spans the steps of one instruction restarts on every first step. Each step's
mask result and scalar are compared two cycles after the cycle that takes it.
Directed eight-word runs reach the largest count and first-set index.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.boundary import Bins, masks

from .pipeline import issue_slots

LATENCY = 2
M64 = (1 << 64) - 1
OPS = {
    "AND": 0,
    "NAND": 1,
    "ANDN": 2,
    "XOR": 3,
    "OR": 4,
    "NOR": 5,
    "ORN": 6,
    "XNOR": 7,
    "CPOP": 8,
    "FIRST": 9,
    "SBF": 10,
    "SIF": 11,
    "SOF": 12,
    "IOTA": 13,
    "ID": 14,
}


def run_instruction(
    op: str, sew: int, steps: list[tuple[int, int, int]]
) -> list[tuple[int, int]]:
    """Return (result, scalar) for each step of one instruction."""
    out = []
    count = 0
    found = False
    index = 0
    base = 0
    n = 64 // (8 << sew)
    w = 8 << sew
    for a, b, act in steps:
        x = a & act
        result = 0
        scalar = 0
        if op in ("AND", "NAND", "ANDN", "XOR", "OR", "NOR", "ORN", "XNOR"):
            result = {
                "AND": a & b,
                "NAND": ~(a & b),
                "ANDN": a & ~b,
                "XOR": a ^ b,
                "OR": a | b,
                "NOR": ~(a | b),
                "ORN": a | ~b,
                "XNOR": ~(a ^ b),
            }[op] & M64
        elif op == "CPOP":
            count += bin(x).count("1")
            scalar = count
        elif op == "FIRST":
            if not found and x:
                found = True
                index = base + (x & -x).bit_length() - 1
            base += 64
            scalar = index if found else M64
        elif op in ("SBF", "SIF", "SOF"):
            if not found:
                if x:
                    low = x & -x
                    below = low - 1
                else:
                    low, below = 0, M64
                result = {"SBF": act & below, "SIF": act & (below | low), "SOF": low}[
                    op
                ]
            found = found or bool(x)
        elif op == "IOTA":
            run = 0
            for k in range(n):
                result |= ((count + run) & ((1 << w) - 1)) << (w * k)
                run += (x >> k) & 1
            count += run
        elif op == "ID":
            for k in range(n):
                result |= ((index + k) & ((1 << w) - 1)) << (w * k)
            index += n
        out.append((result & M64, scalar & M64))
    return out


def mask_word(rng: random.Random) -> int:
    """Return a mask word, often sparse or empty so the first-bit cases occur."""
    pick = rng.random()
    if pick < 0.2:
        return 0
    if pick < 0.5:
        return 1 << rng.randrange(64)
    if pick < 0.6:
        return M64
    return rng.getrandbits(64)


@cocotb.test()
async def test_vec_mask_unit_random(dut: Any) -> None:
    """Random mask instructions in bursts with bubbles."""
    rng = random.Random(2028)
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_first.value = 0
    dut.i_op.value = 0
    dut.i_sew.value = 0
    dut.i_a.value = 0
    dut.i_b.value = 0
    dut.i_act.value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # Logical operations ignore i_act even when every bit is inactive.
    # (first, op, sew, a, b, act, result, scalar)
    feed = [(True, "XNOR", 0, 0, 0, 0, M64, 0)]
    names = list(OPS)
    for i in range(1500):
        op = names[i % len(names)] if i < 4 * len(names) else rng.choice(names)
        sew = rng.randrange(4)
        steps = [
            (
                mask_word(rng),
                rng.getrandbits(64),
                rng.choice([M64, rng.getrandbits(64)]),
            )
            for _ in range(rng.randint(1, 8))
        ]
        for j, ((a, b, act), (r, sc)) in enumerate(
            zip(steps, run_instruction(op, sew, steps))
        ):
            feed.append((j == 0, op, sew, a, b, act, r, sc))

    pending = {}
    checked = 0
    for cycle, index in enumerate(issue_slots(len(feed), LATENCY)):
        if index is not None:
            first, op, sew, a, b, act, r, sc = feed[index]
            dut.i_valid.value = 1
            dut.i_first.value = int(first)
            dut.i_op.value = OPS[op]
            dut.i_sew.value = sew
            dut.i_a.value = a
            dut.i_b.value = b
            dut.i_act.value = act
            pending[cycle] = (op, sew, a, act, r, sc)
        else:
            dut.i_valid.value = 0
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        origin = cycle - LATENCY
        assert int(dut.o_valid.value) == int(origin in pending), (
            f"cycle {cycle}: incorrect valid for input cycle {origin}"
        )
        if origin in pending:
            op, sew, a, act, r, sc = pending.pop(origin)
            got_r, got_s = int(dut.o_result.value), int(dut.o_scalar.value)
            assert got_r == r, (
                f"{op} sew={8 << sew} a={a:#x} act={act:#x}: result {got_r:#x} want {r:#x}"
            )
            if op in ("CPOP", "FIRST"):
                assert got_s == sc, f"{op}: scalar {got_s:#x} want {sc:#x}"
            checked += 1
        await FallingEdge(dut.i_clk)
    assert not pending and checked == len(feed)
    dut._log.info(f"{checked} steps checked")


@cocotb.test()
async def mask_unit_reset_midstream(dut: Any) -> None:
    """Ignore bubbles with i_first set and flush in-flight mask steps on reset."""
    Clock(dut.i_clk, 2, unit="ns").start()

    async def step(
        *,
        valid: bool = False,
        first: bool = False,
        op: str = "CPOP",
        bits: int = 0,
        reset: bool = False,
        count: int | None = None,
    ) -> None:
        dut.i_rst.value = int(reset)
        dut.i_valid.value = int(valid)
        dut.i_first.value = int(first)
        dut.i_op.value = OPS[op]
        dut.i_sew.value = 0
        dut.i_a.value = bits
        dut.i_b.value = M64
        dut.i_act.value = M64
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == (count is not None)
        if count is not None:
            assert int(dut.o_scalar.value) == count
        await FallingEdge(dut.i_clk)

    await step(reset=True)
    await step(valid=True, first=True, bits=0b1011)
    await step(first=True, op="FIRST", bits=M64)
    await step(valid=True, bits=0b1001, count=3)
    await step(first=True, op="IOTA", bits=M64)
    await step(valid=True, bits=0b111, count=5)
    # Reset with a continuation in flight and another on the input.
    await step(reset=True, valid=True, bits=M64)
    for _ in range(LATENCY + 1):
        await step(first=True, op="IOTA", bits=M64)

    await step(valid=True, first=True, bits=0b100)
    await step(valid=True, bits=0b10001)
    await step(count=1)
    await step(count=3)
    await step()


@cocotb.test()
async def mask_word_boundaries(dut: Any) -> None:
    """Run eight words through vcpop, vfirst and the three prefix operations."""
    patterns = masks(512)
    for bit in (63, 64, 127, 128, 255, 256, 447, 448):
        patterns[f"bit{bit}"] = 1 << bit
    cases = [
        (op, pattern, masked)
        for op in ("CPOP", "FIRST", "SBF", "SIF", "SOF")
        for pattern in patterns
        for masked in (False, True)
    ]
    bins = Bins("mask", ((*case, i) for case in cases for i in range(8)))
    bins.rng.shuffle(cases)
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    for case in cases:
        op, pattern, masked = case
        bits = patterns[pattern]
        words = [(bits >> (64 * i)) & M64 for i in range(8)]
        steps = [
            (M64 if masked else word, bins.rng.getrandbits(64), word if masked else M64)
            for word in words
        ]
        expected = run_instruction(op, 0, steps)
        if op == "CPOP" and pattern == "on":
            assert expected[-1][1] == 512
        if op == "FIRST" and pattern == "last":
            assert expected[-1][1] == 511
        for cycle in range(8 + LATENCY + 1):
            dut.i_valid.value = int(cycle < 8)
            dut.i_first.value = int(cycle == 0)
            dut.i_op.value = OPS[op]
            dut.i_sew.value = 0
            if cycle < 8:
                dut.i_a.value, dut.i_b.value, dut.i_act.value = steps[cycle]
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if cycle < 8:
                bins.accept((*case, cycle))
            index = cycle - LATENCY
            assert int(dut.o_valid.value) == int(0 <= index < 8)
            if 0 <= index < 8:
                result, scalar = expected[index]
                got = int(dut.o_result.value)
                if op in ("CPOP", "FIRST"):
                    assert got == result
                    bins.check((*case, index), int(dut.o_scalar.value), scalar)
                else:
                    bins.check((*case, index), got, result)
            await FallingEdge(dut.i_clk)
    bins.report()
