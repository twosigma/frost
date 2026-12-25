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

"""Check the iterative divider against control and integer-arithmetic models.

Check o_idle and o_done each cycle, and o_result while done. Capture,
dividend/divisor leading-zero counts and alignment precede two-bit recurrence
steps sized by the quotient bit length. Divide by zero, full-width and word
signed overflow, smaller dividend, |divisor| == 1, equal magnitudes and
single-entry memo hits finish in two cycles; power-of-two divisors finish in
three cycles. Results stay valid until accepted. W forms use the low operand
halves and sign-extend the result. Vary live inputs during operations to check
that the captured operands are retained.
"""

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge


@dataclass
class Operation:
    """One divide: operands and op flags."""

    dividend: int
    divisor: int
    signed: bool
    word: bool
    rem: bool


def reference(op: Operation, width: int) -> int:
    """Return the RISC-V result of op at the given width."""
    half = width // 2
    size = half if op.word else width
    a = op.dividend & ((1 << size) - 1)
    b = op.divisor & ((1 << size) - 1)
    if op.signed:
        a = a - (1 << size) if a >> (size - 1) else a
        b = b - (1 << size) if b >> (size - 1) else b
    if b == 0:
        quotient, remainder = -1, a
    else:
        quotient = abs(a) // abs(b)
        if (a < 0) != (b < 0):
            quotient = -quotient
        remainder = a - quotient * b
    result = remainder if op.rem else quotient
    if op.word:
        result &= (1 << half) - 1
        if result >> (half - 1):
            result -= 1 << half
    return result & ((1 << width) - 1)


def directed_operations(width: int, rng: random.Random) -> list[Operation]:
    """Corner operands for every op form, power-of-two neighbors, and memo pairs."""
    operations = []
    for word in (False, True):
        size = width // 2 if word else width
        mask = (1 << size) - 1
        top = 1 << (size - 1)
        corners = (0, 1, 2, 3, 7, top - 1, top, top + 1, mask - 1, mask)
        for signed in (False, True):
            for rem in (False, True):
                for a in corners:
                    for b in corners:
                        operations.append(Operation(a, b, signed, word, rem))
        for bit in range(size):
            for delta in (-1, 0, 1):
                b = ((1 << bit) + delta) & mask
                for index, a in enumerate((0, mask, (b - 1) & mask, b, (b + 1) & mask)):
                    signed, rem = bool(index & 1), bool((bit + delta) & 1)
                    operations.append(Operation(a, b, signed, word, rem))
        # Consecutive DIV/REM and sign/width-mixed pairs sharing magnitudes
        # exercise the single-entry memo cache across both recurrence and
        # power-of-two paths.
        pair_cases = (
            (mask, 3),
            (mask - 5, 10 & mask),
            (top + 7, (top >> 1) + 3),
            (top | 0x5, 1 << min(4, size - 1)),
        )
        for a, b in pair_cases:
            if b == 0:
                continue
            operations.append(Operation(a, b, False, word, False))
            operations.append(Operation(a, b, False, word, True))
            operations.append(Operation(a, b, True, word, True))
            operations.append(Operation(a, b, True, word, False))
            operations.append(Operation((-a) & mask, (-b) & mask, True, word, False))
            operations.append(Operation((-a) & mask, b, True, word, True))
    # Cross-width MIN32 memo reuse in both directions, plus fast-exit
    # non-eviction checks (unit divisor and smaller dividend leave memo intact).
    half = width // 2
    half_min = 1 << (half - 1)
    full_mask = (1 << width) - 1
    neg_half_min = (-half_min) & full_mask
    neg_three = (-3) & full_mask
    cross_width_memo = [
        # Word -> full-width reuse on magnitude (2^(half-1), 3)
        Operation(half_min, 3, True, True, False),
        Operation(half_min, 3, False, False, False),
        Operation(neg_half_min, neg_three, True, False, True),
        Operation(half_min, 3, False, True, True),
        # Non-evicting fast exits followed by a memo hit on the prior entry
        Operation(half_min + 5, 1, False, False, False),
        Operation(2, 7, False, False, False),
        Operation(half_min, 3, True, True, True),
        # Full-width -> word reuse on magnitude (2^(half-1), 3)
        Operation(half_min, 3, False, False, False),
        Operation(half_min, 3, True, True, False),
        Operation(half_min, 3, True, True, True),
    ]
    operations.extend(cross_width_memo)
    for op in operations:
        # A W form must ignore the upper halves of its operands.
        if op.word:
            op.dividend |= rng.getrandbits(width // 2) << (width // 2)
            op.divisor |= rng.getrandbits(width // 2) << (width // 2)
    return operations


def random_operation(width: int, rng: random.Random) -> Operation:
    """Draw operands of random magnitude, so quotients of every length appear."""
    return Operation(
        rng.getrandbits(rng.randint(1, width)),
        rng.getrandbits(rng.randint(1, width)),
        rng.random() < 0.5,
        rng.random() < 0.3,
        rng.random() < 0.5,
    )


def operand_classification(
    op: Operation, width: int
) -> tuple[int, int, bool, bool, bool]:
    """Return (a_mag, b_mag, is_div_by_zero, is_overflow, is_smaller)."""
    half = width // 2
    size = half if op.word else width
    mask_size = (1 << size) - 1
    mask_width = (1 << width) - 1
    a = op.dividend & mask_size
    b = op.divisor & mask_size
    if op.word:
        if op.signed and (a >> (half - 1)):
            a = (a - (1 << half)) & mask_width
        if op.signed and (b >> (half - 1)):
            b = (b - (1 << half)) & mask_width
    div_neg = op.signed and bool(a >> (width - 1))
    dvs_neg = op.signed and bool(b >> (width - 1))
    a_mag = ((~a + 1) & mask_width) if div_neg else a
    b_mag = ((~b + 1) & mask_width) if dvs_neg else b

    is_div_by_zero = b == 0
    min_val = (1 << (half - 1)) if op.word else (1 << (width - 1))
    a_check = (a & ((1 << half) - 1)) if op.word else a
    is_overflow = op.signed and (b == mask_width) and (a_check == min_val)
    is_smaller = (a_mag < b_mag) and not is_div_by_zero
    return a_mag, b_mag, is_div_by_zero, is_overflow, is_smaller


def expected_latency(
    op: Operation, width: int, memo: tuple[int, int] | None = None
) -> tuple[int, bool]:
    """Return (post_issue_cycles, writes_memo) for the optimized radix-4 divider."""
    a_mag, b_mag, is_div_by_zero, is_overflow, is_smaller = operand_classification(
        op, width
    )
    is_fast_path = is_div_by_zero or is_overflow or is_smaller
    is_div_by_one = (b_mag == 1) and not is_overflow and not is_smaller
    is_equal = (a_mag == b_mag) and not is_div_by_zero and not is_overflow
    if is_fast_path or is_div_by_one or is_equal:
        return 1, False
    if memo is not None and (a_mag, b_mag) == memo:
        return 1, False
    if (b_mag & (b_mag - 1)) == 0:
        return 2, True
    lz_a = width - a_mag.bit_length()
    lz_b = width - b_mag.bit_length()
    recurrence_steps = ((lz_b - lz_a) >> 1) + 1
    return recurrence_steps + 2, True


def expected_steps(op: Operation, width: int) -> int:
    """Return the number of RUN steps taken by the Radix-4 divider (cold memo)."""
    latency, writes_memo = expected_latency(op, width, memo=None)
    if not writes_memo or latency <= 2:
        return 0
    return latency - 2


@cocotb.test()
async def test_divider_against_model(dut: Any) -> None:
    """Every cycle matches the control model, and every result the reference."""
    width = len(dut.i_dividend)
    mask = (1 << width) - 1
    rng = random.Random(0xD1_71_DE + width)
    operations = directed_operations(width, rng)
    # Kills and the reset hit only the random operations, so every directed
    # result is checked.
    first_random = len(operations)
    operations += [random_operation(width, rng) for _ in range(1500)]
    # One guaranteed long operation is reset five steps before its end, and
    # followed immediately by a repeat of the previously cached entry to check
    # that reset clears memo_valid_q.
    reset_operation = len(operations) - 700
    operations[reset_operation] = Operation(
        (1 << (width - 1)) | 5, 3, False, False, False
    )

    # Model state: "idle", "running" (steps_left more cycles to DONE) or "done".
    state = "idle"
    steps_left = 0
    expected = 0
    memo: tuple[int, int] | None = None
    memo_pending: tuple[int, int] | None = None
    memo_hits = 0
    resets_seen = 0
    started = completed = abandoned = cycle = 0

    dut.i_rst.value = 1
    dut.i_start.value = 0
    dut.i_kill.value = 0
    dut.i_accept.value = 0
    dut.i_is_signed.value = 0
    dut.i_is_word.value = 0
    dut.i_is_rem.value = 0
    dut.i_dividend.value = 0
    dut.i_divisor.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    while started < len(operations) or state != "idle":
        start = kill = accept = reset = False
        # Random operands while nothing starts: a running operation must
        # ignore its inputs.
        op = random_operation(width, rng)
        if state == "idle":
            if started < len(operations) and rng.random() < 0.8:
                op = operations[started]
                start = True
            else:
                kill = rng.random() < 0.1  # Nothing to kill: no effect
        elif state == "running":
            reset = started - 1 == reset_operation and steps_left == 5
            kill = started > first_random and rng.random() < 0.003
        else:
            accept = rng.random() < 0.6
            kill = started > first_random and rng.random() < 0.05

        dut.i_rst.value = int(reset)
        dut.i_start.value = int(start)
        dut.i_kill.value = int(kill)
        dut.i_accept.value = int(accept)
        dut.i_is_signed.value = int(op.signed)
        dut.i_is_word.value = int(op.word)
        dut.i_is_rem.value = int(op.rem)
        dut.i_dividend.value = op.dividend & mask
        dut.i_divisor.value = op.divisor & mask

        # The model's next state, in the divider's priority order.
        if reset:
            resets_seen += 1
            abandoned += int(state != "idle")
            state = "idle"
            memo = None
            memo_pending = None
        elif kill:
            abandoned += int(state != "idle")
            state = "idle"
            memo_pending = None
        elif state == "idle" and start:
            a_mag, b_mag, _, _, _ = operand_classification(op, width)
            cold_lat, _ = expected_latency(op, width, memo=None)
            steps_left, writes_memo = expected_latency(op, width, memo=memo)
            if cold_lat > 1 and steps_left == 1:
                memo_hits += 1
            memo_pending = (a_mag, b_mag) if writes_memo else None
            state = "running"
            expected = reference(op, width)
            started += 1
        elif state == "running":
            steps_left -= 1
            if steps_left == 0:
                state = "done"
        elif state == "done":
            if memo_pending is not None:
                memo = memo_pending
                memo_pending = None
            if accept:
                state = "idle"
                completed += 1

        await RisingEdge(dut.i_clk)
        await ReadOnly()
        idle, done = int(dut.o_idle.value), int(dut.o_done.value)
        assert (idle, done) == (int(state == "idle"), int(state == "done")), (
            f"cycle {cycle}: idle/done {idle}/{done}, model {state}"
        )
        if state == "done":
            actual = int(dut.o_result.value)
            assert actual == expected, (
                f"cycle {cycle}: result {actual:#x}, expected {expected:#x}"
            )
        await FallingEdge(dut.i_clk)
        cycle += 1

    assert (
        abandoned > 20
        and completed > len(operations) // 2
        and memo_hits > 10
        and resets_seen == 1
    )
    dut._log.info(
        "WIDTH=%d: %d results checked (%d memo hits, %d mid-op reset), %d operations killed or reset, %d cycles",
        width,
        completed,
        memo_hits,
        resets_seen,
        abandoned,
        cycle,
    )


@cocotb.test()
async def test_divider_matched_throughput(dut: Any) -> None:
    """Measure exact cycles on a fixed, deterministic 1,000-op operand stream."""
    width = len(dut.i_dividend)
    mask = (1 << width) - 1
    # Fixed independent RNG so this workload is identical across RTL revisions.
    rng = random.Random(0xF1ED_0000 + width)
    fixed_ops = [random_operation(width, rng) for _ in range(1000)]

    dut.i_rst.value = 1
    dut.i_start.value = 0
    dut.i_kill.value = 0
    dut.i_accept.value = 0
    dut.i_is_signed.value = 0
    dut.i_is_word.value = 0
    dut.i_is_rem.value = 0
    dut.i_dividend.value = 0
    dut.i_divisor.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    total_cycles = 0
    for op in fixed_ops:
        expected = reference(op, width)
        dut.i_start.value = 1
        dut.i_accept.value = 0
        dut.i_is_signed.value = int(op.signed)
        dut.i_is_word.value = int(op.word)
        dut.i_is_rem.value = int(op.rem)
        dut.i_dividend.value = op.dividend & mask
        dut.i_divisor.value = op.divisor & mask
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        dut.i_start.value = 0
        total_cycles += 1
        while not int(dut.o_done.value):
            await RisingEdge(dut.i_clk)
            await FallingEdge(dut.i_clk)
            total_cycles += 1
        assert int(dut.o_result.value) == expected
        dut.i_accept.value = 1
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        dut.i_accept.value = 0
        total_cycles += 1

    dut._log.info(
        "MATCHED_THROUGHPUT WIDTH=%d: %d fixed ops, %d total cycles (%.2f cycles/op)",
        width,
        len(fixed_ops),
        total_cycles,
        total_cycles / len(fixed_ops),
    )
