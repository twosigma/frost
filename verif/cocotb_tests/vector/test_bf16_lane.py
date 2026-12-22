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

"""BF16 conversion pipeline and direct FP32 lane reuse with two numerical references."""

from collections.abc import Iterator
from itertools import product
import random
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, Timer

from models.bf16_ref import CONVERSIONS, MAC_CASES, NARROW, VV, WIDEN, arithmetic
from models.bf16_softfloat import softfloat

from .test_vec_engine import start_clock_in_reset


def _vectors() -> Iterator[tuple[str, int, int]]:
    for op, x, rm, result, flags in CONVERSIONS:
        assert arithmetic(op, x, rm=rm) == (result, flags)
        yield op, x, rm
    rng = random.Random(65537)
    for rm in range(5):
        for hi in range(65536):
            yield WIDEN, hi, rm
            for low in (0, 1, 0x4000, 0x4001, 0x8000, 0x8001, 0xC000, 0xC001):
                yield NARROW, hi << 16 | low, rm
        for _ in range(2048):
            for low in (0x3FFF, 0x7FFF, 0xBFFF, 0xFFFE, 0xFFFF, rng.getrandbits(16)):
                yield NARROW, rng.getrandbits(16) << 16 | low, rm


def _triples() -> Iterator[tuple[int, int, int, int]]:
    for x, y, z, rm, result, flags in MAC_CASES:
        assert arithmetic(VV, x, y, z, rm) == (result, flags)
        yield x, y, z, rm
    patterns = [0, 1, 127, 128, 0x3F7F, 0x3F80, 0x3F81, 0x7F7F, 0x7F80, 0x7FC1, 0x7F81]
    short = [s | x for s, x in product((0, 0x8000), patterns)]
    long = [x << 16 for x in short] + [1, 0x7FFFFF, 0x3F7FFFFF, 0x7F7FFFFF, 0x7F800001]
    yield from product(short, short, long, range(5))
    for seed, rm in product((1, 17, 257, 65537), range(5)):
        rng = random.Random(seed)
        for _ in range(1024):
            yield rng.getrandbits(16), rng.getrandbits(16), rng.getrandbits(32), rm


@cocotb.test()
async def continuous_pipeline(dut: Any) -> None:
    """Score all widen inputs, sampled narrows or a busy lane with mixed latencies."""
    lane = hasattr(dut, "i_kind")
    dut.i_valid.value = 0
    start_clock_in_reset(dut, 10)
    for _ in range(2):
        await FallingEdge(dut.i_clk)
    due: dict[int, tuple[int, int]] = {}
    cycle = 0

    async def tick(valid: bool = False, reset: bool = False) -> None:
        nonlocal cycle
        dut.i_valid.value = int(valid)
        dut.i_rst.value = int(reset)
        want = due.pop(cycle, None)
        assert int(dut.o_valid.value) == int(want is not None), cycle
        if want is not None:
            got = int(dut.o_result.value), int(dut.o_flags.value)
            assert got == want, (cycle, got, want)
        if reset:
            due.clear()
        await FallingEdge(dut.i_clk)
        cycle += 1

    if not lane:
        for op, x, rm in _vectors():
            expected = arithmetic(op, x, rm=rm)
            assert expected == softfloat(op, x, 0, 0, rm), (op, x, rm, expected)
            if cycle % 257 == 0:
                await tick()
            dut.i_data.value = x
            dut.i_rm.value = rm
            dut.i_narrow.value = int(op == NARROW)
            due[cycle + 7] = expected
            await tick(True)
    else:
        dut.i_signed.value = dut.i_neg_prod.value = dut.i_neg_add.value = 0

        async def launch(
            kind: int,
            op: int,
            widths: tuple[int, int, int],
            operands: tuple[int, int, int],
            rm: int,
            result: tuple[int, int],
            latency: int = 9,
        ) -> None:
            dut.i_kind.value = kind
            dut.i_op.value = op
            dut.i_aw.value, dut.i_bw.value, dut.i_dw.value = widths
            dut.i_a.value, dut.i_b.value, dut.i_c.value = operands
            dut.i_rm.value = rm
            await Timer(1, unit="ns")
            assert int(dut.o_latency.value) == latency and int(dut.o_ready.value)
            assert not due or max(due) < cycle + latency
            due[cycle + latency] = result
            await tick(True)

        for delay in range(9):
            await launch(0, 0, (2, 2, 2), (0x7F810000, 0, 0), 0, (0x7FC00000, 16))
            for _ in range(delay):
                await tick()
            await tick(reset=True)
        for x, y, z, rm in _triples():
            expected = arithmetic(VV, x, y, z, rm)
            assert expected == softfloat(VV, x, y, z, rm)
            if cycle % 127 == 0:
                # An older half widening FMA uses the shared pipe at +9.
                await launch(
                    0,
                    0,
                    (1, 1, 2),
                    (0x3C00, 0x4000, 0x3F800000),
                    0,
                    (0x40400000, 0),
                    18,
                )
                dut.i_aw.value = dut.i_bw.value = 2
                for gap in range(1, 10):
                    await Timer(1, unit="ns")
                    assert int(dut.o_ready.value) == int(gap != 9)
                    assert int(dut.o_ready_next.value) == int(gap != 8)
                    await tick()
            await launch(0, 0, (2, 2, 2), (x << 16, y << 16, z), rm, expected)
            if cycle % 17 == 0:
                await launch(
                    7, 0, (1, 1, 2), (x, 0, 0), rm, arithmetic(WIDEN, x, rm=rm)
                )
                await launch(
                    7, 1, (2, 1, 1), (z, 0, 0), rm, arithmetic(NARROW, z, rm=rm)
                )
                await tick()
    for _ in range(24):
        await tick()
    assert not due
    dut._log.info("Scored %d pipeline edges including bubbles", cycle)
