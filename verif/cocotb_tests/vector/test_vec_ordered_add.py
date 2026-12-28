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

"""Compare each add pipeline with SoftFloat, including its exact valid schedule."""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from .test_vec_fma import functions, reference, special


def pairs(width: int) -> list[tuple[int, int, int]]:
    """Cover signed specials, each alignment distance, ties and cancellation."""
    frac = 10 if width == 16 else 23 if width == 32 else 52
    exp = width - frac - 1
    bias = (1 << (exp - 1)) - 1
    sign = 1 << (width - 1)
    inf = ((1 << exp) - 1) << frac
    one = bias << frac
    values = [
        0,
        1,
        2,
        (1 << frac) - 1,
        1 << frac,
        (1 << frac) + 1,
        one - 1,
        one,
        one + 1,
        inf - 1,
        inf,
        inf | 1,
        inf | (1 << (frac - 1)),
    ]
    values += [x | sign for x in values]
    cases = [(a, b, rm) for rm in range(5) for a in values for b in values]
    # Cross the six-bit saturation boundary in both directions for FP64.
    last_distance = 65 if width == 64 else min(frac + 8, bias)
    for rm in range(5):
        for distance in range(last_distance + 1):
            for tail in (0, 1, (1 << frac) - 1):
                a = one | tail
                b = ((bias - distance) << frac) | tail
                for signs in range(4):
                    x = a ^ (sign if signs & 1 else 0)
                    y = b ^ (sign if signs & 2 else 0)
                    cases.extend(((x, y, rm), (y, x, rm)))
        # Odd retained LSB at an exact halfway tie, and the half-ulp boundary
        # where rounding the largest finite value may overflow.
        for a, b in (
            (one | 1, (bias - frac - 1) << frac),
            (inf - 1, ((1 << exp) - 3 - frac) << frac),
        ):
            for s in (0, sign):
                cases.extend(((a | s, b | s, rm), (b | s, a | s, rm)))
        # Small and large binades, exact and near cancellation down to one ulp.
        for e in (1, 2, bias, (1 << exp) - 2):
            for tail in (0, 1, 2, (1 << frac) - 1):
                a = (e << frac) | tail
                for difference in (-2, -1, 0, 1, 2):
                    b = a + difference
                    cases.extend(((a, b ^ sign, rm), (a ^ sign, b, rm)))
    rng = random.Random(64032 + width)
    for k in range(60000):
        a, b = special(rng, exp, frac), special(rng, exp, frac)
        if k % 3 == 0:
            b = a ^ sign ^ rng.getrandbits(rng.randrange(1, frac + 1))
        cases.append((a, b, k % 5))
    return cases


@cocotb.test()
async def test_ordered_add(dut: Any) -> None:
    """All results and flags match; bubbles and resets cancel exactly their pairs."""
    width = len(dut.i_a)
    latency = 2 if width == 16 else 3
    fns = functions(width)
    cases = pairs(width)
    expected: dict[int, tuple[int, int, str]] = {}
    old_expected: dict[int, tuple[int, int, str]] = {}
    checked = old_checked = flags_seen = 0
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_rm.value = 0
    dut.i_a.value = 0
    dut.i_b.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    source = 0
    cycle = 0
    while source < len(cases) or expected or old_expected:
        # Resets are confined to the random portion, so every directed pair
        # gets checked. Random bubbles also exercise both pipeline drains.
        reset = source > len(cases) - 60000 and cycle % 997 == 0
        valid = not reset and source < len(cases) and cycle % 13 != 12
        dut.i_rst.value = reset
        dut.i_valid.value = valid
        if reset:
            expected.clear()
            old_expected.clear()
        if valid:
            a, b, rm = cases[source]
            source += 1
            dut.i_a.value = a
            dut.i_b.value = b
            dut.i_rm.value = rm
            result, flags = reference(fns, width, 2, 0, 0, rm, a, 0, b)
            context = f"FP{width} rm={rm} a={a:#x} b={b:#x}"
            expected[cycle + latency] = (result, flags, context)
            old_expected[cycle + 14] = (result, flags, context)
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        for prefix, pending in (("o_", expected), ("o_reference_", old_expected)):
            assert int(getattr(dut, prefix + "valid").value) == (cycle in pending)
            if cycle in pending:
                result, flags, context = pending.pop(cycle)
                actual = (
                    int(getattr(dut, prefix + "result").value),
                    int(getattr(dut, prefix + "flags").value),
                )
                assert actual == (result, flags), (
                    f"{prefix} {context}: {actual} expected {(result, flags)}"
                )
                if prefix == "o_":
                    checked += 1
                    flags_seen |= flags
                else:
                    old_checked += 1
        await FallingEdge(dut.i_clk)
        cycle += 1
    assert flags_seen == 0b10101, "NV, OF and NX must all be exercised"
    assert checked > 60000 and old_checked > 60000
    dut._log.info(
        "FP%d: %d new and %d reference-path pairs match SoftFloat; latency %d",
        width,
        checked,
        old_checked,
        latency,
    )
