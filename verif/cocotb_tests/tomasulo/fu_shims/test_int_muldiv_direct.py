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

"""Cycle-accurate direct multiply completions under mixed issues and flushes."""

import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.ex_stage.test_divider import Operation, expected_latency, reference
from models import alu_model
from .test_int_muldiv_shim import MUL_LATENCIES, SHORT_WORD_OPS, _op, setup

MASK64 = (1 << 64) - 1


def _is_younger(tag: int, flush_tag: int, head: int) -> bool:
    """Match int_muldiv_shim.is_younger 6-bit modular age comparison."""
    return ((tag - head) & 63) > ((flush_tag - head) & 63)


@cocotb.test()
async def test_direct_completion_schedule(dut: Any) -> None:
    """Match raw shim results and exact collision-only busy across tag reuse."""
    iface = await setup(dut)
    iface.drive_mul_accepted()
    rng = random.Random(0xD1EC7)
    names = tuple(MUL_LATENCIES)
    corners = (
        0,
        1,
        MASK64,
        1 << 63,
        0x80000000,
        0xFFFFFFFF,
        (1 << 27) - 1,
        1 << 35,
        (1 << 54) - 1,
    )
    expected: dict[int, tuple[int, int, str]] = {}
    issued = completed = killed = collisions = 0
    max_live = 0
    for cycle in range(4096 + 8):
        live_before_pop = len(expected)
        if live_before_pop > max_live:
            max_live = live_before_pop
        result = iface.read_mul_fu_complete()
        want = expected.pop(cycle, None)
        assert result["valid"] == (want is not None), (cycle, result, want)
        if want is not None:
            assert (result["tag"], result["value"]) == want[:2], (cycle, result, want)
            assert bool(dut.o_mul_is_cl.value) == want[2].startswith("CLMUL")
            assert not result["exception"] and result["fp_flags"] == 0
            completed += 1
        # Busy is evaluated combinationally from the registered tracker state
        # before the current cycle's flush edge takes effect.
        pre_flush_due = set(expected)
        iface.clear_issue()
        iface.clear_flush()
        iface.clear_partial_flush()
        full = cycle < 4096 and rng.randrange(43) == 0
        partial = cycle < 4096 and rng.randrange(11) == 0
        head, flush_tag = rng.randrange(32), rng.randrange(32)

        def squashed(tag: int) -> bool:
            return full or (partial and _is_younger(tag, flush_tag, head))

        if full:
            iface.drive_flush()
        if partial:
            iface.drive_partial_flush(flush_tag, head)
        survivors = {
            due: entry for due, entry in expected.items() if not squashed(entry[0])
        }
        killed += len(expected) - len(survivors)
        expected = survivors
        if cycle < 4096:
            name = names[cycle % len(names)] if cycle < 512 else rng.choice(names)
            a, b = (
                rng.choice(corners) if rng.randrange(2) else rng.getrandbits(64)
                for _ in range(2)
            )
            tag = rng.randrange(32)
            due = cycle + MUL_LATENCIES[name]
            expected_busy = due in pre_flush_due
            iface.drive_issue(False, tag, _op(name), a, b)
            await Timer(1, unit="ns")
            busy = iface.read_busy()
            assert busy == expected_busy, (
                cycle,
                name,
                due,
                busy,
                expected_busy,
                sorted(pre_flush_due),
            )
            if not busy:
                iface.drive_issue(True, tag, _op(name), a, b)
                issued += 1
                if squashed(tag):
                    killed += 1
                else:
                    assert due not in expected, (cycle, due, expected)
                    expected[due] = (tag, getattr(alu_model, name.lower())(a, b), name)
            else:
                collisions += 1
        # Score the tag one clock before the independently scheduled result.
        # A one-cycle operation can also supply this preview on its issue edge.
        if cycle + 1 in expected:
            await Timer(1, unit="ps")
            assert int(dut.o_mul_next_tag.value) == expected[cycle + 1][0], cycle
        await iface.step()
    assert not expected
    assert issued == completed + killed, (issued, completed, killed)
    assert max_live == 6, f"Expected full 6-entry pipeline occupancy, got {max_live}"
    assert completed > 1000 and killed > 100 and collisions > 100
    if (
        MUL_LATENCIES["MUL"] == 4
        and MUL_LATENCIES["MULH"] == 6
        and MUL_LATENCIES["CLMUL"] == 1
    ):
        if SHORT_WORD_OPS and MUL_LATENCIES["MULW"] == 1:
            assert (issued, completed, collisions) == (3273, 2568, 823), (
                issued,
                completed,
                collisions,
            )
        elif not SHORT_WORD_OPS and MUL_LATENCIES["MULW"] == 6:
            assert (issued, completed, collisions) == (3265, 2407, 831), (
                issued,
                completed,
                collisions,
            )
    dut._log.info(
        "direct MUL: issued=%d completed=%d squashed=%d busy=%d max_live=%d",
        issued,
        completed,
        killed,
        collisions,
        max_live,
    )


@cocotb.test()
async def test_direct_sustained_throughput_64(dut: Any) -> None:
    """Verify 1/cycle sustained admission on 64-op homogeneous streams at every latency."""
    iface = await setup(dut)
    iface.drive_mul_accepted()
    rng = random.Random(0x64C1E)

    for op_name in ("MUL", "MULH", "MULHSU", "MULHU", "MULW", "CLMUL"):
        latency = MUL_LATENCIES[op_name]
        expected: dict[int, tuple[int, int]] = {}
        start_cycles: list[int] = []
        max_live = 0
        # Start near tag 28 so every 64-op burst wraps ROB tags 31 -> 0 twice.
        for cycle in range(64 + latency + 2):
            live = len(expected)
            if live > max_live:
                max_live = live
            result = iface.read_mul_fu_complete()
            want = expected.pop(cycle, None)
            assert result["valid"] == (want is not None), (op_name, cycle, result, want)
            if want is not None:
                assert (result["tag"], result["value"]) == want, (
                    op_name,
                    cycle,
                    result,
                    want,
                )
                assert not result["exception"] and result["fp_flags"] == 0
            if (cycle + 1) in expected:
                next_tag = int(dut.o_mul_next_tag.value)
                assert next_tag == expected[cycle + 1][0], (
                    op_name,
                    cycle,
                    next_tag,
                    expected[cycle + 1][0],
                )
            iface.clear_issue()
            if cycle < 64:
                tag = (28 + cycle) & 0x1F
                a = rng.getrandbits(64)
                b = rng.getrandbits(64)
                iface.drive_issue(False, tag, _op(op_name), a, b)
                await Timer(1, unit="ns")
                assert not iface.read_busy(), (
                    f"{op_name} stalled at cycle {cycle} (live={live})"
                )
                iface.drive_issue(True, tag, _op(op_name), a, b)
                start_cycles.append(cycle)
                expected[cycle + latency] = (
                    tag,
                    getattr(alu_model, op_name.lower())(a, b),
                )
            await iface.step()
        assert not expected
        assert len(start_cycles) == 64
        assert start_cycles[-1] - start_cycles[0] == 63, (
            op_name,
            start_cycles[0],
            start_cycles[-1],
        )
        assert max_live == latency, (op_name, max_live, latency)
        dut._log.info(
            "sustained 64x %s: latency=%d issue_span=%d max_live=%d",
            op_name,
            latency,
            start_cycles[-1] - start_cycles[0],
            max_live,
        )


@cocotb.test()
async def test_direct_collision_gaps_and_retrying_driver(dut: Any) -> None:
    """Sweep directed collision/non-collision gaps and run a retrying mixed driver."""
    iface = await setup(dut)
    iface.drive_mul_accepted()

    # Directed collision vs adjacent non-collision gap sweeps.
    gap_cases: list[tuple[str, str, int]] = [
        ("MULH", "MUL", MUL_LATENCIES["MULH"] - MUL_LATENCIES["MUL"]),
        ("MULH", "CLMUL", MUL_LATENCIES["MULH"] - MUL_LATENCIES["CLMUL"]),
        ("MUL", "CLMUL", MUL_LATENCIES["MUL"] - MUL_LATENCIES["CLMUL"]),
    ]
    if SHORT_WORD_OPS:
        gap_cases.extend(
            [
                ("MULH", "MULW", MUL_LATENCIES["MULH"] - MUL_LATENCIES["MULW"]),
                ("MUL", "MULW", MUL_LATENCIES["MUL"] - MUL_LATENCIES["MULW"]),
            ]
        )

        # Equal latencies cannot collide. Exercise consecutive issues in
        # both orders, including tag wrap and all three result slices.
        for name in ("CLMUL", "CLMULH", "CLMULR"):
            delta = MUL_LATENCIES[name] - MUL_LATENCIES["MULW"]
            gap_cases.extend(((name, "MULW", delta), ("MULW", name, -delta)))

    for first_op, second_op, collision_gap in gap_cases:
        for gap in range(max(1, collision_gap - 1), collision_gap + 2):
            a1, b1 = 0x1234_5678_9ABC_DEF1, 0xFEDC_BA98_7654_3213
            a2, b2 = 0x8000_0000_0000_0007, 0x0000_0000_FFFF_FFFB
            tag1, tag2 = 31, 0  # Wrap 31 -> 0
            expected: dict[int, tuple[int, int]] = {}
            second_issued = False
            stalled_cycles = 0
            for cycle in range(gap + 12):
                result = iface.read_mul_fu_complete()
                want = expected.pop(cycle, None)
                assert result["valid"] == (want is not None), (
                    first_op,
                    second_op,
                    gap,
                    cycle,
                    result,
                    want,
                )
                if want is not None:
                    assert (result["tag"], result["value"]) == want
                iface.clear_issue()
                if cycle == 0:
                    iface.drive_issue(False, tag1, _op(first_op), a1, b1)
                    await Timer(1, unit="ns")
                    assert not iface.read_busy()
                    iface.drive_issue(True, tag1, _op(first_op), a1, b1)
                    expected[cycle + MUL_LATENCIES[first_op]] = (
                        tag1,
                        getattr(alu_model, first_op.lower())(a1, b1),
                    )
                elif cycle >= gap and not second_issued:
                    iface.drive_issue(False, tag2, _op(second_op), a2, b2)
                    await Timer(1, unit="ns")
                    busy = iface.read_busy()
                    if cycle == gap:
                        assert busy == (gap == collision_gap), (
                            first_op,
                            second_op,
                            gap,
                            collision_gap,
                            busy,
                        )
                    if busy:
                        stalled_cycles += 1
                    else:
                        iface.drive_issue(True, tag2, _op(second_op), a2, b2)
                        due = cycle + MUL_LATENCIES[second_op]
                        assert due not in expected
                        expected[due] = (
                            tag2,
                            getattr(alu_model, second_op.lower())(a2, b2),
                        )
                        second_issued = True
                await iface.step()
            assert second_issued and not expected
            assert stalled_cycles == (1 if gap == collision_gap else 0), (
                first_op,
                second_op,
                gap,
                stalled_cycles,
            )

    # Retrying mixed-op driver (holds blocked op until !o_fu_busy) with tag wrap
    # and periodic flushes; scores exact one-for-one live completions.
    rng = random.Random(0xAE781)
    names = tuple(MUL_LATENCIES)
    queue: list[tuple[str, int, int, int]] = []
    for idx in range(512):
        # Mix bursts of homogeneous 6-stage ops with random mixed ops so occ 6
        # and every collision class are exercised under retry.
        if 64 <= idx < 96:
            name = "MULH"
        elif 128 <= idx < 160:
            name = "MUL"
        else:
            name = rng.choice(names)
        queue.append(
            (name, (28 + idx) & 0x1F, rng.getrandbits(64), rng.getrandbits(64))
        )

    expected_retry: dict[int, tuple[int, int]] = {}
    q_idx = 0
    retry_stalls = 0
    retry_completed = 0
    retry_killed = 0
    max_live = 0
    cycle = 0
    while q_idx < len(queue) or expected_retry:
        assert cycle < 4096, "retrying driver timed out"
        max_live = max(max_live, len(expected_retry))
        result = iface.read_mul_fu_complete()
        want = expected_retry.pop(cycle, None)
        assert result["valid"] == (want is not None), (cycle, result, want)
        if want is not None:
            assert (result["tag"], result["value"]) == want
            retry_completed += 1
        pre_flush_due = set(expected_retry)
        iface.clear_issue()
        iface.clear_flush()
        iface.clear_partial_flush()
        do_partial = q_idx < len(queue) and cycle % 37 == 19
        head = (28 + max(0, q_idx - 6)) & 0x1F
        flush_tag = (head + rng.randrange(6)) & 0x1F
        if do_partial:
            iface.drive_partial_flush(flush_tag, head)
            survivors = {
                due: entry
                for due, entry in expected_retry.items()
                if not _is_younger(entry[0], flush_tag, head)
            }
            retry_killed += len(expected_retry) - len(survivors)
            expected_retry = survivors
        if q_idx < len(queue):
            name, tag, a, b = queue[q_idx]
            due = cycle + MUL_LATENCIES[name]
            expected_busy = due in pre_flush_due
            iface.drive_issue(False, tag, _op(name), a, b)
            await Timer(1, unit="ns")
            busy = iface.read_busy()
            assert busy == expected_busy, (cycle, name, busy, expected_busy)
            if busy:
                retry_stalls += 1
            else:
                iface.drive_issue(True, tag, _op(name), a, b)
                if do_partial and _is_younger(tag, flush_tag, head):
                    retry_killed += 1
                else:
                    assert due not in expected_retry
                    expected_retry[due] = (tag, getattr(alu_model, name.lower())(a, b))
                q_idx += 1
        await iface.step()
        cycle += 1
    assert retry_completed + retry_killed == len(queue)
    assert max_live == 6 and retry_stalls > 0
    dut._log.info(
        "retrying driver: ops=%d completed=%d killed=%d stalls=%d max_live=%d",
        len(queue),
        retry_completed,
        retry_killed,
        retry_stalls,
        max_live,
    )


@cocotb.test()
async def test_direct_flush_every_position_and_wrap(dut: Any) -> None:
    """Verify full/partial flush at every pipeline stage (occ 6, wrap 31->0) and flushed-slot overwrite."""
    iface = await setup(dut)
    iface.drive_mul_accepted()
    head = 29
    tags = [(head + i) & 0x1F for i in range(6)]  # 29, 30, 31, 0, 1, 2
    operands = [
        (0xFFFF_FFFF_FFFF_FF00 | (i + 1), 0x8000_0000_0000_0010 | (i + 3))
        for i in range(6)
    ]

    # 1. Full flush at occupancy 6 across wrap 31 -> 0.
    for i in range(6):
        iface.drive_issue(False, tags[i], _op("MULH"), *operands[i])
        await Timer(1, unit="ns")
        assert not iface.read_busy()
        iface.drive_issue(True, tags[i], _op("MULH"), *operands[i])
        await iface.step()
    # Now occupancy is 6: tags[0] is at stage 5 (completing), tags[5] at stage 0.
    assert iface.read_mul_fu_complete()["valid"]
    assert iface.read_mul_fu_complete()["tag"] == tags[0]
    iface.clear_issue()
    iface.drive_flush()
    await iface.step()
    iface.clear_flush()
    # First post-flush cycle must be empty and immediately admit a fresh MULH;
    # none of the six flushed entries may emerge while the fresh MULH drains.
    post_flush_tag = 3
    post_a, post_b = 0x7123_4567_89AB_CDEF, 0x0000_0000_1234_5679
    post_want = alu_model.mulh(post_a, post_b)
    assert not iface.read_mul_fu_complete()["valid"]
    iface.drive_issue(False, post_flush_tag, _op("MULH"), post_a, post_b)
    await Timer(1, unit="ns")
    assert not iface.read_busy(), "Full flush left o_fu_busy high on next cycle"
    iface.drive_issue(True, post_flush_tag, _op("MULH"), post_a, post_b)
    await iface.step()
    iface.clear_issue()
    for step_idx in range(1, 8):
        result = iface.read_mul_fu_complete()
        if step_idx == 6:
            assert result["valid"]
            assert (result["tag"], result["value"]) == (post_flush_tag, post_want), (
                result,
                (post_flush_tag, post_want),
            )
        else:
            assert not result["valid"], (step_idx, result)
        await iface.step()

    # 2. Partial flush targeting every pipeline position (0..5) across wrap 31 -> 0.
    for keep_idx in range(6):
        flush_tag = tags[keep_idx]
        expected: dict[int, tuple[int, int]] = {}
        for i in range(6):
            iface.drive_issue(False, tags[i], _op("MULH"), *operands[i])
            await Timer(1, unit="ns")
            assert not iface.read_busy()
            iface.drive_issue(True, tags[i], _op("MULH"), *operands[i])
            expected[i + 6] = (tags[i], alu_model.mulh(*operands[i]))
            await iface.step()
        # Cycle 6: tags[0] completes at stage 5; drive partial flush with flush_tag.
        result = iface.read_mul_fu_complete()
        want = expected.pop(6)
        assert result["valid"] and (result["tag"], result["value"]) == want
        iface.clear_issue()
        iface.drive_partial_flush(flush_tag, head)
        # Filter entries still in stages 0..4.
        expected = {
            due: entry
            for due, entry in expected.items()
            if not _is_younger(entry[0], flush_tag, head)
        }
        await iface.step()
        iface.clear_partial_flush()
        for cycle in range(7, 15):
            result = iface.read_mul_fu_complete()
            want_opt = expected.pop(cycle, None)
            assert result["valid"] == (want_opt is not None), (
                keep_idx,
                cycle,
                result,
                want_opt,
            )
            if want_opt is not None:
                assert (result["tag"], result["value"]) == want_opt
            await iface.step()
        assert not expected

    # 3. Overwrite a flushed predecessor stage without stalling (no stale data/tag),
    # checking both distinct-tag substitution and immediate reuse of the killed tag.
    overwrite_ops = ["MUL", "CLMUL"] + (["MULW"] if SHORT_WORD_OPS else [])
    for short_op in overwrite_ops:
        short_lat = MUL_LATENCIES[short_op]
        gap = 6 - short_lat
        if gap <= 0:
            continue
        killed_tag = 0  # Younger than flush_tag=31 with head=30
        kill_a, kill_b = 0xDEAD_BEEF_CAFE_BABE, 0x0123_4567_89AB_CDEF
        for fresh_tag, fresh_a, fresh_b in (
            (31, 0x0000_0000_0001_0003, 0x0000_0000_0002_0005),
            (killed_tag, 0x0000_0000_0003_0007, 0x0000_0000_0005_000B),
        ):
            # Issue MULH at cycle 0 and squash it on the same cycle.
            iface.drive_partial_flush(31, 30)
            iface.drive_issue(True, killed_tag, _op("MULH"), kill_a, kill_b)
            await iface.step()
            iface.clear_partial_flush()
            iface.clear_issue()
            # Advance until the flushed MULH reaches the predecessor stage of short_op.
            for _ in range(gap - 1):
                assert not iface.read_mul_fu_complete()["valid"]
                await iface.step()
            # Present short_op: flushed predecessor MUST NOT cause o_fu_busy!
            iface.drive_issue(False, fresh_tag, _op(short_op), fresh_a, fresh_b)
            await Timer(1, unit="ns")
            assert not iface.read_busy(), (
                f"Flushed predecessor stalled {short_op} at gap {gap}"
            )
            iface.drive_issue(True, fresh_tag, _op(short_op), fresh_a, fresh_b)
            await iface.step()
            iface.clear_issue()
            want_val = getattr(alu_model, short_op.lower())(fresh_a, fresh_b)
            for step_idx in range(1, short_lat + 3):
                result = iface.read_mul_fu_complete()
                if step_idx == short_lat:
                    assert result["valid"], (short_op, fresh_tag, step_idx, result)
                    assert (result["tag"], result["value"]) == (fresh_tag, want_val), (
                        short_op,
                        fresh_tag,
                        result,
                        (fresh_tag, want_val),
                    )
                else:
                    assert not result["valid"], (short_op, fresh_tag, step_idx, result)
                await iface.step()


@cocotb.test()
async def test_replace_middle_product_after_partial_flush(dut: Any) -> None:
    """Retry two short operations around a squashed reservation across tag wrap."""
    iface = await setup(dut)
    iface.drive_mul_accepted()
    # Three high products reserve cycles 6, 7 and 8. The middle one
    # issued out of order and lies beyond the branch at tag 31.
    first, second = ("MULW" if SHORT_WORD_OPS else "CLMULH"), "CLMULR"
    if MUL_LATENCIES[first] < MUL_LATENCIES[second]:
        first, second = second, first
    cut = 6 - MUL_LATENCIES[first]
    retry = cut + 1
    next_try = max(retry + 1, 7 - MUL_LATENCIES[second])
    last = 9 - MUL_LATENCIES[second]
    assert 3 <= cut < retry < next_try < last
    launches = {
        0: (27, "MULH"),
        1: (0, "MULHU"),
        2: (28, "MULHSU"),
        retry: (29, first),
        last: (30, second),
    }
    results: dict[int, tuple[int, int, bool]] = {}
    for cycle in range(12):
        result = iface.read_mul_fu_complete()
        assert result["valid"] == (6 <= cycle <= 9), (cycle, result)
        if result["valid"]:
            assert (
                result["tag"],
                result["value"],
                bool(dut.o_mul_is_cl.value),
            ) == results.pop(cycle), cycle

        iface.clear_partial_flush()
        iface.clear_issue()
        if cycle == cut:
            iface.drive_partial_flush(31, 27)
        # First stall behind tag 27, then replace tag 0. The next
        # operation must wait for the remaining live reservations.
        attempt = launches.get(cycle)
        if cycle == cut:
            attempt = launches[retry]
        elif next_try <= cycle < last:
            attempt = launches[last]
        if attempt is not None:
            tag, name = attempt
            a = 0x8000_0000_8123_4567 ^ tag
            b = 0xCDEF_0123_FFFF_FFFD
            args = (tag, _op(name), a, b)
            iface.drive_issue(False, *args)
            await Timer(1, unit="ns")
            assert iface.read_busy() == (cycle not in launches), (cycle, tag, name)
            if cycle in launches:
                iface.drive_issue(True, *args)
                if tag != 0:
                    due = cycle + MUL_LATENCIES[name]
                    value = getattr(alu_model, name.lower())(a, b)
                    results[due] = (tag, value, name.startswith("CLMUL"))
        if cycle + 1 in results:
            await Timer(1, unit="ps")
            assert int(dut.o_mul_next_tag.value) == results[cycle + 1][0], cycle
        await iface.step()
    assert not results


@cocotb.test()
async def test_direct_reset_and_divide_replay(dut: Any) -> None:
    """Reset six live products with the divider iterating or holding a result."""
    iface = await setup(dut)
    iface.drive_mul_accepted()
    full = ("MULH", "MULHU", "MULHSU") * 2
    # A three-cycle MULW can collide with MUL. The final CLMULR also
    # competes with a longer product in the default configuration.
    mixed = ("MULHSU", "CLMULH", "CLMUL", "MUL", "MULW", "CLMULR")

    async def run(word: bool, cancel: bool) -> None:
        # REMUW ignores the nonzero high word of the divisor. DIVU runs
        # all 16 digits. Neither result can leave until accepted.
        if word:
            name, a, b = "REMUW", 0x0123_4567_8000_0001, 1 << 32
        else:
            name, a, b = "DIVU", MASK64, 3
        op = Operation(a, b, signed=False, word=word, rem=word)
        ready, _ = expected_latency(op, 64)
        answer = reference(op, 64)
        assert not iface.read_div_busy()
        iface.drive_issue(True, 28, _op(name), a, b)
        await iface.step()
        assert not iface.read_div_fu_complete()["valid"]
        assert not iface.read_mul_fu_complete()["valid"]

        products = full if cancel else mixed
        due: dict[int, tuple[int, int, bool]] = {}
        issued = 0
        for cycle in range(1, 7 if cancel else 23):
            iface.clear_issue()
            if issued < len(products):
                name = products[issued]
                tag = (29 + issued) % 32
                a = 0x8000_0001_8000_0000 | (issued + 1)
                b = MASK64 - 2 * (issued + 1)
                slot = cycle + MUL_LATENCIES[name] - 1
                # Hold the candidate and its tag through each collision.
                iface.drive_issue(False, tag, _op(name), a, b)
                await Timer(1, unit="ns")
                assert iface.read_busy() == (slot in due), (cycle, name, slot, due)
                if slot not in due:
                    iface.drive_issue(True, tag, _op(name), a, b)
                    value = getattr(alu_model, name.lower())(a, b)
                    due[slot] = (tag, value, name.startswith("CL"))
                    issued += 1
            else:
                await Timer(1, unit="ns")
                assert not iface.read_busy()
            if cycle in due:
                assert int(dut.o_mul_next_tag.value) == due[cycle][0]
            await iface.step()
            mul = iface.read_mul_fu_complete()
            assert mul["valid"] == (cycle in due), (cycle, mul, due)
            if mul["valid"]:
                carryless = bool(dut.o_mul_is_cl.value)
                assert (mul["tag"], mul["value"], carryless) == due.pop(cycle)
                assert not mul["exception"] and not mul["fp_flags"]
            div = iface.read_div_fu_complete()
            assert iface.read_div_busy()
            assert div["valid"] == (cycle >= ready), (cycle, ready, div)
            if div["valid"]:
                assert (div["tag"], div["value"]) == (28, answer)
                assert not div["exception"] and not div["fp_flags"]

        iface.clear_issue()
        assert issued == len(products)
        if cancel:
            assert len(due) == 5
            dut.i_rst_n.value = 0
        else:
            assert not due
            iface.drive_div_accepted()
        await iface.step()
        dut.i_rst_n.value = 1
        iface.clear_div_accepted()
        assert not iface.read_div_busy()
        assert not iface.read_mul_fu_complete()["valid"]
        assert not iface.read_div_fu_complete()["valid"]

    for word in (False, True):
        await run(word, cancel=True)
        # Reuse all seven tags starting on the first edge after reset.
        await run(not word, cancel=False)


@cocotb.test()
async def test_direct_divide_held_across_six_products(dut: Any) -> None:
    """A memo hit can wait for the DIV adapter beside a full direct pipeline."""
    port = await setup(dut)
    magnitude = 1 << 31
    divisor = 11
    mask32 = (1 << 32) - 1
    for name in ("DIV", "DIVU", "REM", "REMU", "DIVW", "DIVUW", "REMW", "REMUW"):
        a = magnitude if "U" in name else -magnitude & MASK64
        b = divisor
        if name.endswith("W"):
            a = 0xBEEF_0000_0000_0000 | (a & mask32)
            b |= 0xDEAD_0000_0000_0000
        answer = getattr(alu_model, name.lower())(a, b)
        for recovery in ("older", "younger", "reset"):
            await port.reset(cycles=1)
            port.drive_mul_accepted()
            # Prime the magnitude pair with a full-width unsigned divide.
            port.drive_issue(True, 25, _op("DIVU"), magnitude, divisor)
            await port.step()
            port.clear_issue()
            for _ in range(20):
                if port.read_div_fu_complete()["valid"]:
                    break
                await port.step()
            cold = port.read_div_fu_complete()
            assert cold["valid"] and cold["tag"] == 25
            assert cold["value"] == magnitude // divisor
            port.drive_div_accepted()
            await port.step()
            port.clear_div_accepted()
            assert not port.read_div_busy()

            # The branch at 31 separates the two sets of live ROB tags.
            # Issue high products out of order to interleave both ages.
            young = recovery == "younger"
            div_tag = 0 if young else 29
            tags = (1, 28, 2, 3, 4, 30)
            survive = {27, 28, 29, 30} if recovery != "reset" else set()
            port.drive_issue(True, div_tag, _op(name), a, b)
            await port.step()
            port.clear_issue()
            assert port.read_div_busy() and not port.read_div_fu_complete()["valid"]
            products = {}
            for cycle, tag in enumerate(tags, 1):
                left, right = MASK64 - 31 * tag, (tag + 1) << 55
                products[cycle + 6] = tag, (left * right) >> 64
                port.drive_issue(True, tag, _op("MULHU"), left, right)
                await Timer(1, unit="ns")
                assert not port.read_busy()
                assert not port.read_mul_fu_complete()["valid"]
                await port.step()
                held = port.read_div_fu_complete()
                assert held["valid"] and port.read_div_busy(), (name, recovery, cycle)
                assert (held["tag"], held["value"]) == (div_tag, answer)

            # The first completion is visible on the cut itself. Its
            # adapter qualifies it; the shim must suppress later dead tags.
            port.clear_issue()
            if recovery == "reset":
                dut.i_rst_n.value = 0
            else:
                port.drive_partial_flush(31, 27)
            for cycle in range(7, 14):
                expected = products.get(cycle)
                mul = port.read_mul_fu_complete()
                visible = expected is not None and (
                    cycle == 7 or expected[0] in survive
                )
                assert mul["valid"] == visible, (name, recovery, cycle, mul)
                if visible:
                    assert (mul["tag"], mul["value"]) == expected
                div = port.read_div_fu_complete()
                div_live = cycle == 7 or (div_tag in survive and cycle <= 12)
                assert div["valid"] == port.read_div_busy() == div_live
                if div_live:
                    assert (div["tag"], div["value"]) == (div_tag, answer)
                if cycle == 12 and div_live:
                    port.drive_div_accepted()
                await port.step()
                dut.i_rst_n.value = 1
                port.clear_partial_flush()

            # Reuse tag zero with different operands. In particular a
            # squashed or reset divider must not report the old answer.
            port.clear_div_accepted()
            port.drive_issue(True, 0, _op("REMUW"), 0x8000_0001, 0)
            await port.step()
            port.clear_issue()
            assert not port.read_div_fu_complete()["valid"]
            await port.step()
            fresh = port.read_div_fu_complete()
            assert fresh["valid"] and fresh["tag"] == 0
            assert fresh["value"] == 0xFFFF_FFFF_8000_0001
            port.drive_div_accepted()
            await port.step()
            assert not port.read_div_busy() and not port.read_mul_fu_complete()["valid"]
