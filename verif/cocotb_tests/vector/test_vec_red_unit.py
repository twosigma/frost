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

"""Check vec_red_unit against a Python model of each reduction.

Mask pairs, widening limits and random data run in bursts with bubbles. Each step's
running value is compared at its SEW-dependent pipeline latency after the cycle
that takes it (fixed 5 cycles for LANES=1; 2..5 cycles for LANES=2 and 3..5
cycles for LANES=4). Inactive elements must act as the operation's identity,
and the scalar operand enters only on an instruction's first step.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from .pipeline import issue_slots

LATENCY = 5
OPS = {
    "SUM": 0,
    "AND": 1,
    "OR": 2,
    "XOR": 3,
    "MINU": 4,
    "MIN": 5,
    "MAXU": 6,
    "MAX": 7,
    "WSUMU": 8,
    "WSUM": 9,
}


def signed(x: int, w: int) -> int:
    """Return x as a signed w-bit value."""
    return x - (1 << w) if x >> (w - 1) else x


def step_latency(lanes: int, sew: int) -> int:
    """Cycles after the capture edge when o_valid reports a step of width sew."""
    if lanes == 2:
        return (5, 4, 3, 2)[sew]
    if lanes == 4:
        return (5, 5, 4, 3)[sew]
    return LATENCY


def reduce_steps(
    op: str, sew: int, init: int, steps: list[tuple[int, int]], lanes: int = 1
) -> list[int]:
    """Return the running value after each step."""
    w = 8 << sew
    n = (64 * lanes) // w
    widen = op in ("WSUMU", "WSUM")
    aw = 2 * w if widen else w
    sgn = op in ("MIN", "MAX", "WSUM")
    acc = signed(init & ((1 << aw) - 1), aw) if sgn else init & ((1 << aw) - 1)
    out = []
    for word, act in steps:
        for k in range(n):
            if not (act >> k) & 1:
                continue
            e = (word >> (w * k)) & ((1 << w) - 1)
            if sgn:
                e = signed(e, w)
            if op in ("SUM", "WSUMU", "WSUM"):
                acc = acc + e
            elif op == "AND":
                acc &= e
            elif op == "OR":
                acc |= e
            elif op == "XOR":
                acc ^= e
            elif op in ("MINU", "MIN"):
                acc = min(acc, e)
            else:
                acc = max(acc, e)
        out.append(acc & ((1 << aw) - 1))
    return out


def word_value(rng: random.Random, lanes: int = 1) -> int:
    """Return an element word with frequent extreme values."""
    if rng.random() < 0.3:
        return int.from_bytes(
            bytes(rng.choice([0, 0xFF, 0x80, 0x7F]) for _ in range(8 * lanes)),
            "little",
        )
    return rng.getrandbits(64 * lanes)


@cocotb.test()
async def test_vec_red_unit_random(dut: Any) -> None:
    """Check both inputs of each tree level, widening limits and random data."""
    lanes = len(dut.i_word) // 64
    act_bits = 8 * lanes
    act_full = (1 << act_bits) - 1
    rng = random.Random(2029 + lanes)
    Clock(dut.i_clk, 2, unit="ns").start()
    for sig in ("i_valid", "i_first", "i_op", "i_sew", "i_word", "i_act", "i_init"):
        getattr(dut, sig).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    feed = []
    # Drive every leaf to the same limit. The seed makes the first
    # beat wrap at the widened sign or carry bit. A fully masked beat
    # must preserve the sum for the next full beat.
    for sew in range(3):
        w = 8 << sew
        top = 1 << (w - 1)
        wide_top = 1 << (2 * w - 1)
        for op, value, init in (
            ("WSUM", top, wide_top),
            ("WSUM", top - 1, wide_top - 1),
            ("WSUMU", 2 * top - 1, 2 * wide_top - 1),
        ):
            word = sum(value << bit for bit in range(0, 64 * lanes, w))
            steps = [(word, act_full), (word, 0), (word, act_full)]
            results = reduce_steps(op, sew, init, steps, lanes)
            for j, ((word, act), acc) in enumerate(zip(steps, results)):
                feed.append((j == 0, op, sew, word, act, init, acc))

    # Put the signed minimum and maximum in opposite subtrees at each
    # level. Their unsigned order is reversed. Exercise both pass-through
    # directions, an empty pair and the operation on both values.
    for sew in range(4):
        w = 8 << sew
        top = 1 << (w - 1)
        ones = 2 * top - 1
        seeds = {"AND": ones, "MIN": top - 1, "MAX": top, "MINU": ones}
        for level in range((64 * lanes // w).bit_length() - 1):
            other = 1 << level
            word = top | ((top - 1) << (other * w))
            for op in OPS:
                if sew == 3 and op in ("WSUM", "WSUMU"):
                    continue
                init = seeds.get(op, 0)
                for act in (0, 1, 1 << other, 1 | (1 << other)):
                    acc = reduce_steps(op, sew, init, [(word, act)], lanes)[0]
                    feed.append((True, op, sew, word, act, init, acc))

    names = list(OPS)
    for i in range(1500):
        op = names[i % len(names)] if i < 4 * len(names) else rng.choice(names)
        sew = rng.randrange(3) if op in ("WSUMU", "WSUM") else rng.randrange(4)
        init = word_value(rng, 1)
        steps = [
            (
                word_value(rng, lanes),
                rng.choice([act_full, rng.getrandbits(act_bits), 0]),
            )
            for _ in range(rng.randint(1, 8))
        ]
        for j, ((word, act), acc) in enumerate(
            zip(steps, reduce_steps(op, sew, init, steps, lanes))
        ):
            feed.append((j == 0, op, sew, word, act, init, acc))

    pending: dict[int, tuple[str, int, int, int, int, int]] = {}
    checked = 0
    last_out_cycle = -1
    if lanes == 1:
        schedule = list(issue_slots(len(feed), LATENCY))
    else:
        # Respect minimum inter-SEW spacing so variable-latency exit taps stay
        # strictly ordered, matching vec_int_exec's PRE interlock.
        schedule = []
        raw_slots = list(issue_slots(len(feed), LATENCY))
        cur_cycle = 0
        for index in raw_slots:
            if index is None:
                schedule.append(None)
                cur_cycle += 1
                continue
            lat = step_latency(lanes, feed[index][2])
            while cur_cycle + lat <= last_out_cycle:
                schedule.append(None)
                cur_cycle += 1
            schedule.append(index)
            last_out_cycle = cur_cycle + lat
            cur_cycle += 1
        while cur_cycle <= last_out_cycle + 1:
            schedule.append(None)
            cur_cycle += 1

    for cycle, index in enumerate(schedule):
        if index is not None:
            first, op, sew, word, act, init, acc = feed[index]
            dut.i_valid.value = 1
            dut.i_first.value = int(first)
            dut.i_op.value = OPS[op]
            dut.i_sew.value = sew
            dut.i_word.value = word
            dut.i_act.value = act
            dut.i_init.value = init
            out_cycle = cycle + step_latency(lanes, sew)
            assert out_cycle not in pending, f"duplicate output cycle {out_cycle}"
            pending[out_cycle] = (op, sew, word, act, init, acc)
        else:
            dut.i_valid.value = 0
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == int(cycle in pending), (
            f"cycle {cycle}: incorrect valid"
        )
        if cycle in pending:
            op, sew, word, act, init, acc = pending.pop(cycle)
            got = int(dut.o_acc.value)
            assert got == acc, (
                f"lanes={lanes} {op} sew={8 << sew} word={word:#x} act={act:#x} init={init:#x}: {got:#x} want {acc:#x}"
            )
            checked += 1
        await FallingEdge(dut.i_clk)
    assert not pending and checked == len(feed)
    dut._log.info(f"lanes={lanes}: {checked} steps checked")


@cocotb.test()
async def red_unit_reset_midstream(dut: Any) -> None:
    """Ignore bubbles and restart a reduction with a fresh seed after reset."""
    Clock(dut.i_clk, 2, unit="ns").start()

    async def step(
        *,
        valid: bool = False,
        first: bool = False,
        op: str = "SUM",
        word: int = 0,
        seed: int = 0,
        reset: bool = False,
        acc: int | None = None,
    ) -> None:
        dut.i_rst.value = int(reset)
        dut.i_valid.value = int(valid)
        dut.i_first.value = int(first)
        dut.i_op.value = OPS[op]
        dut.i_sew.value = 0
        dut.i_word.value = word
        dut.i_act.value = 0b11
        dut.i_init.value = seed
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == (acc is not None)
        if acc is not None:
            assert int(dut.o_acc.value) == acc
        await FallingEdge(dut.i_clk)

    await step(reset=True)
    await step(valid=True, first=True, word=0x0201, seed=10)
    await step(first=True, op="XOR", word=0xFFFF, seed=200)
    await step(valid=True, word=0x0403, seed=200)
    for _ in range(LATENCY - 3):
        await step(first=True, op="AND", seed=200)
    await step(first=True, op="AND", seed=200, acc=13)
    await step(first=True, op="XOR", seed=200)
    await step(valid=True, word=0x0605, acc=20)
    # The second output retired, but the next continuation is still in flight.
    await step(reset=True, valid=True, word=0xFFFF)
    for _ in range(LATENCY + 1):
        await step(first=True, op="AND", word=0xFFFF, seed=200)

    await step(valid=True, first=True, word=0x0807, seed=30)
    await step(valid=True, word=0x0A09, seed=200)
    for _ in range(LATENCY - 2):
        await step()
    await step(acc=45)
    await step(acc=64)
    await step()
