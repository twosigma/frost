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

"""Score the radix-4 vector divider at its extended-operand interface."""

import os
import random
from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

from .test_vec_engine import signed

MASK64 = (1 << 64) - 1
SEW_MAX_AGE = {8: 7, 16: 11, 32: 19, 64: 35}


def extend_operand(val: int, width: int, is_signed: bool) -> int:
    """Sign- or zero-extend a SEW-sized operand to 64 bits."""
    return (signed(val, width) if is_signed else (val & ((1 << width) - 1))) & MASK64


def reference(a: int, b: int, width: int, is_signed: bool, rem: bool) -> int:
    """Divide SEW-sized integers toward zero and return the uncut lane result."""
    if is_signed:
        a, b = signed(a, width), signed(b, width)
    else:
        mask = (1 << width) - 1
        a, b = a & mask, b & mask
    if b == 0:
        return (a if rem else -1) & MASK64
    quotient = abs(a) // abs(b)
    if (a < 0) != (b < 0):
        quotient = -quotient
    # MIN / -1 gives +2**(SEW-1), which wraps back to MIN when cut to SEW.
    return (a - quotient * b if rem else quotient) & MASK64


def expected_age(a: int, b: int, width: int, is_signed: bool) -> int:
    """Return exact FallingEdge ticks after launch until o_valid asserts."""
    aa = extend_operand(a, width, is_signed)
    bb = extend_operand(b, width, is_signed)
    mag_a = (-aa) & MASK64 if (is_signed and (aa >> 63)) else aa
    mag_b = (-bb) & MASK64 if (is_signed and (bb >> 63)) else bb
    # ST_PREP fast exits: div-by-zero, |a| < |b|, |b| == 1 (before pow2), |a| == |b|.
    if mag_b == 0 or mag_a < mag_b or mag_b == 1 or mag_a == mag_b:
        return 1
    # ST_ALIGN power-of-two fast exit.
    if (mag_b & (mag_b - 1)) == 0:
        return 2
    lz_a = 64 - mag_a.bit_length()
    lz_b = 64 - mag_b.bit_length()
    steps = ((lz_b - lz_a) >> 1) + 1
    return 3 + steps


def directed_pairs(width: int) -> list[tuple[int, int]]:
    """Build targeted corner-case operand pairs for one element width."""
    high = 1 << (width - 1)
    mask = 2 * high - 1
    edges = (0, 1, 2, 3, 4, 5, 7, 8, high - 1, high, high + 1, mask - 2, mask - 1, mask)
    pairs: list[tuple[int, int]] = [(a, b) for a in edges for b in edges]
    # Unsigned (h**2 - 1) / (h + 1) gives a quotient of all
    # threes in radix 4. The second pair gives a leading one,
    # all zeros below it and the largest remainder for that divisor.
    h = 1 << (width // 2)
    pairs.extend(((mask, h + 1), (mask - 1, h - 1)))
    # Around one quarter of the range, q itself takes the power-of-two
    # shortcut. With q+1 the final trial maximizes T-D and T-2D.
    # With q-1 the final trial reaches T-3D = q-2 or T = 0.
    q = 1 << (width - 2)
    pairs.extend(((mask, q + 1), (mask - 4, q - 1), (mask - 3, q - 1)))
    # The largest remainder after digit two uses D = mask / 3.
    pairs.append((mask - 1, mask // 3))
    # Signed magnitudes stop at high (the most negative dividend).
    # Its quarter has different neighbors from the unsigned limit.
    quarter = high // 4
    pairs.extend(
        (
            (high, quarter + 1),
            (high - 5, quarter - 1),
            (high - 4, quarter - 1),
        )
    )
    # Signed negative dividends with power-of-two divisors (truncation toward zero
    # and remainder sign matching dividend sign).
    neg_dividends = [(-v) & mask for v in (1, 3, 5, 7, 9, 15, 17, high - 1, high)]
    pow2_divisors = []
    shift = 1
    while shift < width:
        p = 1 << shift
        pow2_divisors.append(p & mask)
        pow2_divisors.append((-p) & mask)
        shift += 1
    for na in neg_dividends:
        for pb in pow2_divisors:
            pairs.append((na, pb))
    if width == 64:
        # 67-bit subtractor threshold (d1 > 0xaaaa_aaaa_aaaa_aaaa), ctz=63 pow2,
        # and align_shift_q == 0 (32-step max run).
        pairs.extend(
            (
                (0xC000_0000_0000_0002, 0xC000_0000_0000_0001),
                (0xC000_0000_0000_0001, 0xC000_0000_0000_0001),
                (0xAAAA_AAAA_AAAA_AAAC, 0xAAAA_AAAA_AAAA_AAAB),
                (0xFFFF_FFFF_FFFF_FFFF, 0xAAAA_AAAA_AAAA_AAAB),
                (0xFFFF_FFFF_FFFF_FFFF, 0xC000_0000_0000_0001),
                (0xFFFF_FFFF_FFFF_FFFF, 0xD555_5555_5555_5555),
                (0xFFFF_FFFF_FFFF_FFFF, 0xFFFF_FFFF_FFFF_FFFE),
                (0xFFFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000),
                (0x8000_0000_0000_0001, 0x8000_0000_0000_0000),
                (0x8000_0000_0000_0000, 0x8000_0000_0000_0000),
                (0x7FFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000),
                (0xFFFF_FFFF_FFFF_FFFF, 3),
                (0x8000_0000_0000_0000, 3),
                (0x8000_0000_0000_0000, 2),
                (0x8000_0000_0000_0000, MASK64 - 1),
                (0x8000_0000_0000_0000, MASK64),
            )
        )
    return pairs


def cancel_cases(width: int) -> list[tuple[int, int, int]]:
    """Build mid-flight reset cases covering fast-path, pow2, align, run, and sign."""
    high = 1 << (width - 1)
    max_age = SEW_MAX_AGE[width]
    mid_age = max(3, max_age // 2)
    cases: list[tuple[int, int, int]] = [
        # Kill on fast-path ST_PREP (age=1): div-by-zero and |b| == 1.
        (high, 0, 1),
        (high, 1, 1),
        # Kill on pow2 ST_PREP (age=1) and ST_ALIGN (age=2).
        (high, 2, 1),
        (high, 2, 2),
        # Kill on general ST_PREP (1), ST_ALIGN (2), ST_RUN (3, mid, last), ST_SIGN (max).
        (high, 3, 1),
        (high, 3, 2),
        (high, 3, 3),
        (high, 3, mid_age),
        (high, 3, max_age - 1),
        (high, 3, max_age),
    ]
    # Follow every cancelled op with an immediate next-cycle valid division.
    interleaved: list[tuple[int, int, int]] = []
    for a, b, kill in cases:
        interleaved.append((a, b, kill))
        interleaved.append((23, 7, 0))
    return interleaved


@cocotb.test()
async def divide_and_cancel(dut: Any) -> None:
    """Check variable latency, SEW bounds, corner cases, reset kills, and reuse."""
    rng = random.Random(0xD174)
    negative = os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
    Clock(dut.i_clk, 2, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    assert not int(dut.o_valid.value)

    accepted = checked = cancelled = 0
    saw_fast = saw_pow2 = saw_run = 0
    saw_max_sew = {w: False for w in SEW_MAX_AGE}
    saw_back_to_back = False

    for width, is_signed, rem in product((8, 16, 32, 64), (False, True), (False, True)):
        pairs = directed_pairs(width)
        pairs.extend(
            (rng.getrandbits(width), rng.getrandbits(width)) for _ in range(128)
        )
        cases = cancel_cases(width)
        cases.extend((a, b, 0) for a, b in pairs)

        for idx, (a, b, kill) in enumerate(cases):
            exp_age = expected_age(a, b, width, is_signed)
            assert 1 <= exp_age <= SEW_MAX_AGE[width], (
                width,
                is_signed,
                hex(a),
                hex(b),
                exp_age,
            )
            context = (width, is_signed, rem, hex(a), hex(b), kill, exp_age)
            expected = reference(a, b, width, is_signed, rem)

            dut.i_rst.value = 0
            dut.i_valid.value = 1
            dut.i_signed.value = is_signed
            dut.i_rem.value = rem
            dut.i_a.value = extend_operand(a, width, is_signed)
            dut.i_b.value = extend_operand(b, width, is_signed)
            await FallingEdge(dut.i_clk)
            assert int(dut.i_valid.value) and not int(dut.o_valid.value), context
            accepted += 1

            # After launch the divider must own its operands and opcode, and
            # ignore spurious i_valid pulses while busy.
            dut.i_a.value = 17
            dut.i_b.value = 5
            dut.i_signed.value = not is_signed
            dut.i_rem.value = not rem
            limit = kill or exp_age
            busy_offer_age = max(1, min(limit - 1, (idx % 5) + 1)) if limit > 1 else 0
            for age in range(1, limit + 1):
                dut.i_rst.value = age == kill
                dut.i_valid.value = (
                    busy_offer_age != 0 and age == busy_offer_age and bool(a & 1)
                )
                await FallingEdge(dut.i_clk)
                valid = int(dut.o_valid.value) ^ int(
                    negative and not kill and age == exp_age
                )
                assert valid == (age == exp_age and not kill), (context, age, valid)

            if kill:
                cancelled += 1
            else:
                actual = int(dut.o_result.value)
                assert actual == expected, (context, hex(actual), hex(expected))
                checked += 1
                if exp_age == 1:
                    saw_fast += 1
                elif exp_age == 2:
                    saw_pow2 += 1
                else:
                    saw_run += 1
                if exp_age == SEW_MAX_AGE[width]:
                    saw_max_sew[width] = True

    # Verify back-to-back launch on the exact cycle o_valid asserts (state == ST_IDLE).
    b2b_seq = [
        (64, False, False, 0xC000_0000_0000_0002, 0xC000_0000_0000_0001),
        (64, True, True, (-5) & MASK64, 2),
        (64, True, False, 0x8000_0000_0000_0000, MASK64),
        (64, False, False, 0xFFFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000),
        (64, False, False, 0xFFFF_FFFF_FFFF_FFFF, 3),
    ]
    dut.i_rst.value = 0
    for step_idx, (w, sgn, rm, a, b) in enumerate(b2b_seq):
        exp_age = expected_age(a, b, w, sgn)
        expected = reference(a, b, w, sgn, rm)
        dut.i_valid.value = 1
        dut.i_signed.value = sgn
        dut.i_rem.value = rm
        dut.i_a.value = extend_operand(a, w, sgn)
        dut.i_b.value = extend_operand(b, w, sgn)
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_valid.value), ("b2b_launch", step_idx)
        accepted += 1
        dut.i_valid.value = 0
        for age in range(1, exp_age + 1):
            await FallingEdge(dut.i_clk)
            assert int(dut.o_valid.value) == (age == exp_age), (
                "b2b",
                step_idx,
                age,
                exp_age,
            )
        actual = int(dut.o_result.value)
        assert actual == expected, ("b2b", step_idx, hex(actual), hex(expected))
        checked += 1
    saw_back_to_back = True

    dut.i_valid.value = 0
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_valid.value)
    assert saw_fast > 0 and saw_pow2 > 0 and saw_run > 0 and saw_back_to_back
    assert all(saw_max_sew.values()), saw_max_sew
    assert accepted == checked + cancelled
    dut._log.info(
        "accepted=%d checked=%d cancelled=%d fast=%d pow2=%d run=%d",
        accepted,
        checked,
        cancelled,
        saw_fast,
        saw_pow2,
        saw_run,
    )
