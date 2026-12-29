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

"""Check vec_mul_lane against a Python model of each operation.

Each valid cycle presents an operation, width and operand triple.
Each result is compared six cycles after the cycle that takes its input,
which also checks the fixed latency. Directed operands (zero, one, all ones,
the signed limits) are mixed in so the sign and overflow cases of every
element width are reached. The wide products are checked at SEW 8, 16, 32 and 64
for the three signedness forms. Packed dots sweep every pair of input bytes
under all four sign combinations and check simultaneous wrap limits in both words.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from .pipeline import issue_slots

LATENCY = 6
OPS = {"MUL": 0, "MULH": 1, "MULHU": 2, "MULHSU": 3, "MACC": 4, "NMSAC": 5}


DOTS = {"DOT_UU": 8, "DOT_US": 9, "DOT_SU": 10, "DOT_SS": 11}


def signed(x: int, w: int) -> int:
    """Return x as a signed w-bit value."""
    return x - (1 << w) if x >> (w - 1) else x


def lane(op: str, sew: int, x: int, y: int, z: int) -> tuple[int, int]:
    """Return the lane's (result, wide) for one input."""
    if op in DOTS:
        words = 0
        for shift in (0, 32):
            total = (z >> shift) & 0xFFFFFFFF
            for j in range(shift, shift + 32, 8):
                a, b = x >> j & 255, y >> j & 255
                total += (signed(a, 8) if op[-2] == "S" else a) * (
                    signed(b, 8) if op[-1] == "S" else b
                )
            words |= (total & 0xFFFFFFFF) << shift
        return words, 0
    w = 8 << sew
    n = 64 // w
    mask = (1 << w) - 1
    xs = op in ("MULH", "MULHSU")
    ys = op == "MULH"
    result = 0
    wide = 0
    for k in range(n):
        ex = (x >> (w * k)) & mask
        ey = (y >> (w * k)) & mask
        ez = (z >> (w * k)) & mask
        px = signed(ex, w) if xs else ex
        py = signed(ey, w) if ys else ey
        prod = (px * py) & ((1 << (2 * w)) - 1)
        if op == "MUL":
            r = prod & mask
        elif op in ("MULH", "MULHU", "MULHSU"):
            r = prod >> w
        elif op == "MACC":
            r = (ez + prod) & mask
        else:
            r = (ez - prod) & mask
        result |= r << (w * k)
        wide |= prod << (2 * w * k)
    return result, wide


SPECIAL = [
    0,
    1,
    0xFF,
    0x80,
    0x7F,
    0x8000,
    0x7FFF,
    0x80000000,
    0x7FFFFFFF,
    1 << 63,
    (1 << 63) - 1,
    (1 << 64) - 1,
]


def operand(rng: random.Random) -> int:
    """Return a random or directed 64-bit operand."""
    pick = rng.random()
    if pick < 0.25:
        return rng.choice(SPECIAL)
    if pick < 0.35:
        return int.from_bytes(
            bytes(rng.choice([0x00, 0xFF, 0x80, 0x7F]) for _ in range(8)), "little"
        )
    return rng.getrandbits(64)


@cocotb.test()
async def test_vec_mul_lane_random(dut: Any) -> None:
    """Check random bursts, every byte pair and packed dot accumulator limits."""
    rng = random.Random(2027)
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_op.value = 0
    dut.i_sew.value = 0
    dut.i_x.value = 0
    dut.i_y.value = 0
    dut.i_z.value = 0
    dut.i_late_z_en.value = 0
    dut.i_late_z.value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    names = list(OPS)
    sweep = 8 * len(names)
    dots = list(DOTS)
    # Exercise both word adders on the same cycle. Seed the low word
    # exactly at wrap and the high word one below it. Mixed-sign dots
    # reach opposite ends of the signed range in the two words.
    limits = []
    for op, x, y in (
        ("DOT_UU", 0xFFFFFFFF_FFFFFFFF, 0xFFFFFFFF_FFFFFFFF),
        ("DOT_US", 0xFFFFFFFF_FFFFFFFF, 0x80808080_7F7F7F7F),
        ("DOT_SU", 0x80808080_7F7F7F7F, 0xFFFFFFFF_FFFFFFFF),
        ("DOT_SS", 0x80808080_80808080, 0x7F7F7F7F_80808080),
    ):
        sums, _ = lane(op, 2, x, y, 0)
        z = ((~sums) & 0xFFFFFFFF00000000) | (-sums & 0xFFFFFFFF)
        assert lane(op, 2, x, y, z)[0] == 0xFFFFFFFF_00000000
        limits.append((op, x, y, z))
    random_and_pairs = 5000 + len(dots) * 65536
    count = random_and_pairs + len(limits)
    pending = {}
    checked = 0
    for cycle, index in enumerate(issue_slots(count, LATENCY)):
        if index is not None:
            if index < sweep:
                op, sew = names[index % len(names)], (index // len(names)) % 4
            else:
                op = rng.choice(names + dots)
                sew = 2 if op in DOTS else rng.randrange(4)
            x, y, z = operand(rng), operand(rng), operand(rng)
            if index >= random_and_pairs:
                op, x, y, z = limits[index - random_and_pairs]
                sew = 2
            elif index >= 5000:
                pair, mode = divmod(index - 5000, len(dots))
                op, sew = dots[mode], 2
                # Four equal products hit both reduction limits. Keep
                # unrelated bytes above them to catch inter-word carry.
                x = (x << 32 & 0xFFFFFFFF00000000) | (pair >> 8) * 0x01010101
                y = (y << 32 & 0xFFFFFFFF00000000) | (pair & 255) * 0x01010101
            dut.i_valid.value = 1
            dut.i_op.value = DOTS[op] if op in DOTS else OPS[op]
            dut.i_sew.value = sew
            dut.i_x.value = x
            dut.i_y.value = y
            dut.i_z.value = z
            pending[cycle] = (op, sew, x, y, z) + lane(op, sew, x, y, z)
        else:
            dut.i_valid.value = 0
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        origin = cycle - LATENCY
        assert int(dut.o_valid.value) == int(origin in pending), (
            f"cycle {cycle}: incorrect valid for input cycle {origin}"
        )
        if origin in pending:
            op, sew, x, y, z, r, wide = pending.pop(origin)
            got_r = int(dut.o_result.value)
            assert got_r == r, (
                f"{op} sew={8 << sew} x={x:#018x} y={y:#018x} z={z:#018x}: "
                f"result {got_r:#018x}, want {r:#018x}"
            )
            if op in ("MULH", "MULHU", "MULHSU"):
                got_w = int(dut.o_wide.value)
                assert got_w == wide, (
                    f"{op} sew={8 << sew}: wide {got_w:#034x}, want {wide:#034x}"
                )
            checked += 1
        await FallingEdge(dut.i_clk)
    assert not pending and checked == count
    dut._log.info(f"{checked} operations checked")


@cocotb.test()
async def test_vec_mul_lane_late_z(dut: Any) -> None:
    """Verify per-byte Stage-5 late-z accumulator substitution across all ops and SEWs."""
    rng = random.Random(0x1A7E2)
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_op.value = 0
    dut.i_sew.value = 0
    dut.i_x.value = 0
    dut.i_y.value = 0
    dut.i_z.value = 0
    dut.i_late_z_en.value = 0
    dut.i_late_z.value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    all_ops = list(OPS) + list(DOTS)
    en_patterns = [0x00, 0xFF, 0x0F, 0xF0, 0x55, 0xAA, 0x01, 0x80]
    count = 2000
    pending: dict[int, tuple[str, int, int, int, int]] = {}
    checked = 0
    for cycle, index in enumerate(issue_slots(count, LATENCY)):
        if index is not None:
            op = all_ops[index % len(all_ops)] if index < 64 else rng.choice(all_ops)
            sew = (
                2
                if op in DOTS
                else (index // len(all_ops)) % 4
                if index < 64
                else rng.randrange(4)
            )
            x, y, z = operand(rng), operand(rng), operand(rng)
            dut.i_valid.value = 1
            dut.i_op.value = DOTS[op] if op in DOTS else OPS[op]
            dut.i_sew.value = sew
            dut.i_x.value = x
            dut.i_y.value = y
            dut.i_z.value = z
            pending[cycle] = (op, sew, x, y, z)
        else:
            dut.i_valid.value = 0

        origin = cycle - LATENCY
        if origin in pending:
            late_en = (
                en_patterns[checked % len(en_patterns)]
                if checked < 64
                else rng.randrange(256)
            )
            late_z = operand(rng)
        else:
            late_en = rng.randrange(256)
            late_z = rng.getrandbits(64)
        dut.i_late_z_en.value = late_en
        dut.i_late_z.value = late_z

        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_valid.value) == int(origin in pending), (
            f"cycle {cycle}: incorrect valid for input cycle {origin}"
        )
        if origin in pending:
            op, sew, x, y, z = pending.pop(origin)
            eff_z = 0
            for b in range(8):
                byte_val = (
                    (late_z >> (8 * b)) & 0xFF
                    if (late_en >> b) & 1
                    else (z >> (8 * b)) & 0xFF
                )
                eff_z |= byte_val << (8 * b)
            want_r, want_w = lane(op, sew, x, y, eff_z)
            got_r = int(dut.o_result.value)
            assert got_r == want_r, (
                f"late_z {op} sew={8 << sew} en={late_en:#04x} x={x:#018x} y={y:#018x} "
                f"z={z:#018x} late_z={late_z:#018x}: got {got_r:#018x}, want {want_r:#018x}"
            )
            if op in ("MULH", "MULHU", "MULHSU"):
                got_w = int(dut.o_wide.value)
                assert got_w == want_w, (
                    f"late_z {op} sew={8 << sew}: wide {got_w:#034x}, want {want_w:#034x}"
                )
            checked += 1
        await FallingEdge(dut.i_clk)
    assert not pending and checked == count
    dut._log.info(f"{checked} late-z operations checked")
