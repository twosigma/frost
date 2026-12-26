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

"""Drive the single-step sum as a serial reduction with gaps between launches."""

import os
import random
from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

from .test_vec_fcvt import FRAC, fp_value
from .test_vec_fp_exec import element

FORMATS = ((16, 16), (32, 32), (16, 32), (64, 64), (32, 64))
# Exactly half of one destination ulp at 1.0, encoded in the source format.
HALF_ULP = {
    (16, 16): 0x1000,
    (32, 32): 0x33800000,
    (16, 32): 1,
    (64, 64): 0x3CA0000000000000,
    (32, 64): 0x25000000,
}


def sequences(aw: int, dw: int, rng: random.Random) -> list[tuple[int, list[int]]]:
    """Build destination seeds and source elements, including non-associative ties."""
    sign = 1 << (aw - 1)
    inf = sign - (1 << FRAC[aw])
    one = (inf - (1 << FRAC[aw])) // 2
    dest_sign = 1 << (dw - 1)
    dest_inf = dest_sign - (1 << FRAC[dw])
    dest_one = (dest_inf - (1 << FRAC[dw])) // 2
    half = HALF_ULP[aw, dw]
    snan, qnan = inf | 1, inf | (1 << (FRAC[aw] - 1)) | 3
    directed = [
        (dest_sign, [sign, 0, sign, 0]),
        (dest_one, [half, 0, sign | one, half]),
        (dest_one | 1, [half, sign | one, sign | half, 0]),
        (dest_sign | dest_one, [sign | half, one, sign, half]),
        (dest_one, [half, snan, qnan, 0]),
        (dest_one, [qnan, 0, sign | snan, one]),
        (dest_inf | 1, [one, sign, 0, one]),
        (dest_inf, [sign | inf, one, inf, 0]),
        (dest_inf - 1, [inf - 1, 0, snan, 1]),
        (0, [1, sign | 1, (1 << FRAC[aw]) - 1, 1]),
    ]
    return directed + [
        (fp_value(rng, dw), [fp_value(rng, aw) for _ in range(8)]) for _ in range(32)
    ]


@cocotb.test()
async def ordered_reductions(dut: Any) -> None:
    """Match each return and the running OR of exception flags to SoftFloat."""
    rng = random.Random(0xADD5)
    negative = os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_aw.value = 2
    dut.i_dw.value = 2
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    accepted = checked = 0
    seen: dict[tuple[int, int, int], int] = {}
    sticky = set()
    groups = [sequences(aw, dw, rng) for aw, dw in FORMATS]
    # The width comparison must be registered before launch and held until
    # return. Alternate native and widening reductions at the earliest boundary.
    for rm, group in product(range(5), zip(*groups, strict=True)):
        for (aw, dw), (seed, values) in zip(FORMATS, group, strict=True):
            key = aw, dw, rm
            dut.i_aw.value = aw.bit_length() - 4
            dut.i_dw.value = dw.bit_length() - 4
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_valid.value), key
            native = aw == dw
            latency = (2 if dw == 16 else 3 if dw == 32 else 4) + (0 if native else 2)
            actual_acc = expected_acc = seed
            actual_flags = expected_flags = 0
            for index, a in enumerate(values):
                context = (key, index, hex(a), hex(expected_acc))
                # The block has no ready pin. Idle inputs represent pauses in
                # the caller, including a long gap after an inexact first sum.
                for _ in range((0, 5, 1, 0)[index % 4]):
                    await FallingEdge(dut.i_clk)
                    assert not int(dut.o_valid.value), context
                dut.i_valid.value = 1
                dut.i_rm.value = rm
                dut.i_acc.value = actual_acc
                dut.i_a.value = a
                await FallingEdge(dut.i_clk)
                assert int(dut.i_valid.value) and not int(dut.o_valid.value), context
                accepted += 1
                expected_acc, flags = element(
                    "redosum" if native else "wredosum", aw, a, expected_acc, 0, rm
                )
                expected_flags |= flags
                dut.i_valid.value = 0
                # A widening request holds its operands and rounding mode through
                # the cycle that returns its result. A same-width one needs them
                # for one cycle.
                if native:
                    dut.i_rm.value = (rm + 1) % 5
                    dut.i_a.value = rng.getrandbits(64)
                    dut.i_acc.value = rng.getrandbits(64)
                for age in range(1, latency + 1):
                    await FallingEdge(dut.i_clk)
                    assert int(dut.o_valid.value) == (age == latency), (context, age)
                actual_acc = int(dut.o_result.value)
                step_flags = int(dut.o_flags.value)
                if negative and not native and flags & 16:
                    step_flags ^= 16
                actual_flags |= step_flags
                actual = actual_acc, step_flags, actual_flags
                expected = expected_acc, flags, expected_flags
                assert actual == expected, (context, actual, expected)
                checked += 1
                seen[key] = seen.get(key, 0) | step_flags
                if actual_flags == 17 and not step_flags:
                    sticky.add(key)
                # The next widening request waits out the returning cycle. A
                # same-width one may start in it.
                if not native:
                    await FallingEdge(dut.i_clk)
                    assert not int(dut.o_valid.value), context
    for _ in range(14):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_valid.value)
    assert sticky == {(aw, dw, rm) for aw, dw in FORMATS for rm in range(5)}
    for aw, dw, rm in sticky:
        # A tiny positive addend at the largest destination value can
        # overflow even a widening sum when rounding toward +infinity.
        assert seen[aw, dw, rm] == (0b10101 if aw == dw or rm == 3 else 0b10001)
    assert accepted == checked == 5 * len(FORMATS) * (10 * 4 + 32 * 8)
    dut._log.info(
        "accepted=%d checked=%d sticky NV+NX groups=%d", accepted, checked, len(sticky)
    )


@cocotb.test()
async def pipelined_same_width_adds(dut: Any) -> None:
    """Back-to-back 1 op/cycle same-width launches across FP16, FP32 and FP64."""
    rng = random.Random(0x51A9)
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_aw.value = 1
    dut.i_dw.value = 1
    dut.i_rm.value = 0
    dut.i_a.value = 0
    dut.i_acc.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    checked = 0
    for width, enc, latency in ((16, 1, 3), (32, 2, 4), (64, 3, 5)):
        dut.i_aw.value = enc
        dut.i_dw.value = enc
        await FallingEdge(dut.i_clk)
        pending: dict[int, tuple[int, int, str]] = {}
        stream = [
            (fp_value(rng, width), fp_value(rng, width), k % 5) for k in range(256)
        ]
        for cyc in range(len(stream) + latency + 4):
            reset = cyc == 120
            valid = not reset and cyc < len(stream) and (cyc % 19 != 18)
            dut.i_rst.value = int(reset)
            dut.i_valid.value = int(valid)
            if reset:
                pending.clear()
            if valid:
                a, acc, rm = stream[cyc]
                dut.i_a.value = a
                dut.i_acc.value = acc
                dut.i_rm.value = rm
                res, fl = element("redosum", width, a, acc, 0, rm)
                pending[cyc + latency] = (res, fl, f"FP{width} c={cyc} rm={rm}")
            await FallingEdge(dut.i_clk)
            want = cyc + 1 in pending
            assert int(dut.o_valid.value) == int(want), (width, cyc)
            if want:
                res, fl, ctx = pending.pop(cyc + 1)
                got = (int(dut.o_result.value), int(dut.o_flags.value))
                assert got == (res, fl), f"{ctx}: got {got} expected {(res, fl)}"
                checked += 1
        assert not pending
    assert checked > 700
    dut._log.info("pipelined same-width FP16/32/64 checks=%d", checked)
