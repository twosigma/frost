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


"""CPU result and issue arbitration during a long head instruction."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.test_helpers import DUTInterface
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import unpack_fu_complete
from cocotb_tests.tomasulo.reservation_station.rs_interface import unpack_rs_issue
from encoders.instruction_encode import (
    CSRAddress,
    enc_b,
    enc_csrrs,
    enc_fcvt_d_w,
    enc_fsqrt_d,
    enc_i,
    enc_i_load,
    enc_lui,
    enc_r,
)


SQRT2_BITS = 0x3FF6_A09E_667F_3BCD


def _program(
    recover: bool, *, refill: bool, age_sched: bool = False
) -> tuple[list[int], int]:
    """Return the program and the index of the long-latency instruction."""
    # Offset the refill program so its PCs stay distinct from the FP test.
    # Recovery runs also force both direction predictors low across random start.
    words = [0x13] * 16 if refill else []
    # Enable FS and convert 2 to double (irrational sqrt(2.0), avoiding the
    # exact-power-of-four and zero-remainder early exits in fp_div_unit).
    words += [
        enc_lui(1, 6),
        enc_csrrs(0, CSRAddress.MSTATUS, 1),
        enc_i(2, 0, 0, 2),
        enc_fcvt_d_w(1, 2, 0),
    ] + [0x13] * 12
    if not refill:
        # Occupy the root unit while younger requests fill the ROB. Track
        # the second root from the retirement of the first.
        words.append(enc_fsqrt_d(3, 1, 0))
    sqrt_index = len(words)
    words.append(enc_fsqrt_d(2, 1, 0))
    if refill:
        # Hold x3 across ten multiplies so both recoveries finish and all 16
        # INT_RS rows populate before waking together.
        for i in range(10):
            if recover and i in (3, 7):
                words.extend([enc_b(2, 2, 0, 8), enc_i(0x777, 2, 0, 31)])
            words.append(enc_r(1, 2, 3 if i else 2, 0, 3))
        words += [enc_i(i + 42, 3, 0, 6 + i) for i in range(12)]
        words += [
            enc_i(42, 3, 0, 6),
            enc_i(43, 3, 0, 7),
            enc_r(1, 2, 3, 0, 8),
            enc_i_load(0, 0, 3, 9),
        ] * 2
        if not age_sched:
            # The chain keeps port 0 busy while low rows refill. Independent
            # adds then contend on both ports, with more than a ROB left to fetch.
            words += [enc_i(1, 6, 0, 6)] * 15
        # Under oldest-first scheduling, refill freed low rows immediately with
        # ready younger adds so they actively compete against older row 15.
        words += [enc_i(42, 3, 0, 6), enc_i(43, 3, 0, 7)] * 40
    else:
        # Seven dependent multiplies produce x3 = 256 and wake a burst
        # across INT_RS, MUL_RS and MEM_RS as the second root reaches slot 4.
        for i in range(7):
            words.append(enc_r(1, 2, 3 if i else 2, 0, 3))
        stream = [
            enc_i(42, 3, 0, 6),
            enc_i(43, 3, 0, 7),
            enc_r(1, 2, 3, 0, 8),
            enc_i_load(0, 3, 3, 9),
        ] * 12
        # Both taken branches must resolve while the tracked root is head.
        for i, inst in enumerate(stream):
            if recover and i in (8, 10):
                words.extend([enc_b(2, 2, 0, 8), enc_i(0x777, 2, 0, 31)])
            words.append(inst)
    return words, sqrt_index


@cocotb.test()
@cocotb.parametrize(recover=[False, True])
async def test_cdb_oldest_fp_add_progress(dut: Any, recover: bool) -> None:
    """A head square root survives two-lane competition from younger instructions."""
    cpu = DUTInterface(dut)
    cpu.instruction = 0x13
    Clock(dut.i_clk, 10, unit="ns").start()
    await cpu.reset_dut()
    b = dut.device_under_test.u_tomasulo
    start = int(dut.o_pc.value)
    words, sqrt_index = _program(recover, refill=False)
    sqrt_pc = start + sqrt_index * 4
    last_pc = start + (len(words) - 1) * 4
    head = None
    held = None
    granted = None
    first_request = None
    recoveries = lost = deliveries = retired = peak = 0
    loss_flushes = 0
    # With a stationary head, only recovery can recycle a younger tag.
    generations = [0] * 32
    winners: set[tuple[int, int]] = set()
    sources = 0
    front = dut.device_under_test.if_stage_inst
    if recover:
        front.dir_taken_f0.value = Force(0)
        front.f1_tage_cov.value = Force(0)
    try:
        for cycle in range(2048):
            index = (int(dut.o_pc.value) - start) // 4
            cpu.instruction = words[index] if 0 <= index < len(words) else 0x13
            await ReadOnly()
            commits = [
                int(sig.value)
                for lane, sig in enumerate(
                    (dut.o_debug_commit_pc, dut.o_debug_commit_2_pc)
                )
                if int(dut.o_debug_commit_valid.value) & (1 << lane)
            ]
            if sqrt_pc - 4 in commits:
                head = int(b.o_head_tag.value)
            if head is not None and not retired:
                if sqrt_pc not in commits:
                    assert int(b.o_head_tag.value) == head
                assert not b.i_flush_all.value
                count = int(b.o_rob_count.value)
                peak = max(peak, count)
                if b.i_early_recovery_flush.value:
                    branch = int(b.i_early_recovery_tag.value)
                    distance = (branch - head) % 32
                    assert 0 < distance < count
                    discarded = [
                        (head + offset) % 32 for offset in range(distance + 1, count)
                    ]
                    dut._log.info(
                        "cycle=%d branch=%d discarded=%s",
                        cycle,
                        branch,
                        [(tag, generations[tag]) for tag in discarded],
                    )
                    for tag in discarded:
                        generations[tag] += 1
                    recoveries += 1
                raw = int(b.cdb_arb_in_4.value)
                req = unpack_fu_complete(raw)
                grant = int(b.o_cdb_grant.value)
                sources |= grant
                if held is not None and granted is None:
                    assert raw == held
                if req["valid"]:
                    assert granted is None and req["tag"] == head
                    assert req["value"] == SQRT2_BITS and not req["exception"]
                    if held is None:
                        first_request = cycle
                    held = raw
                    others = [
                        unpack_fu_complete(int(getattr(b, f"cdb_arb_in_{slot}").value))
                        for slot in range(8)
                        if slot != 4
                    ]
                    busy = sum(packet["valid"] for packet in others) >= 2
                    assert bool(grant & (1 << 4)) == (not busy)
                    if busy:
                        assert grant.bit_count() == 2
                        lost += 1
                        loss_flushes += int(b.i_early_recovery_flush.value)
                        for bus in (b.cdb_bus_comb, b.cdb_bus_2_comb):
                            winner = unpack_cdb_broadcast(int(bus.value))
                            assert winner.valid and winner.tag != head
                            key = (winner.tag, generations[winner.tag])
                            assert key not in winners
                            winners.add(key)
                    else:
                        granted = cycle
            # Only the tracked root uses slot 4 after the first one retires.
            # Continue checking through the final retirement, including tag reuse.
            matches = []
            for bus in (b.cdb_bus, b.cdb_bus_2):
                packet = unpack_cdb_broadcast(int(bus.value))
                if head is not None and packet.valid and packet.fu_type == 4:
                    matches.append(int(bus.value))
            if granted is not None and cycle == granted + 1:
                assert held is not None and matches == [(held << 3) | 4]
                deliveries += 1
            else:
                assert not matches
            if sqrt_pc in commits:
                assert deliveries == 1
                dut._log.info(
                    "head=%d first=%d grant=%d retire=%d",
                    head,
                    first_request,
                    granted,
                    cycle,
                )
                retired += 1
            if last_pc in commits:
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError("Younger traffic did not drain")
    finally:
        if recover:
            await FallingEdge(dut.i_clk)
            front.dir_taken_f0.value = Release()
            front.f1_tage_cov.value = Release()
    dut._log.info(
        "recoveries=%d lost=%d peak=%d sources=%#x retired=%d",
        recoveries,
        lost,
        peak,
        sources,
        retired,
    )
    assert retired == deliveries == 1 and lost > 0
    # Both integer units, multiply and memory must participate.
    required = (1 << 0) | (1 << 7) | (1 << 1) | (1 << 3)
    assert peak >= 31 and sources & required == required
    assert recoveries == (2 if recover else 0)
    assert len(winners) == 2 * lost
    # A rewind keeps the head and the branch, and admits no replacements
    # on that edge. Every denial on that edge spends two more live tags.
    assert loss_flushes <= 15
    assert 2 * lost <= 31 + 30 * loss_flushes


@cocotb.test()
@cocotb.parametrize(recover=[False, True])
async def test_ready_last_int_row_at_head(dut: Any, recover: bool) -> None:
    """Check recovery before a full wakeup and track the last INT row to issue."""
    cpu = DUTInterface(dut)
    cpu.instruction = 0x13
    Clock(dut.i_clk, 10, unit="ns").start()
    await cpu.reset_dut()
    b = dut.device_under_test.u_tomasulo
    rs = b.u_int_rs
    age_sched = bool(hasattr(rs, "AGE_BRANCH_SCHED") and int(rs.AGE_BRANCH_SCHED.value))
    ready_sig = rs.entry_ready_unranked
    last = len(ready_sig) - 1
    start = int(dut.o_pc.value)
    words, _ = _program(recover, refill=True, age_sched=age_sched)
    tag = head_cycle = selected = sel_port = delivered_cycle = prev_dist = None
    ready_cycle = -1
    passed: set[int] = set()
    rows: set[int] = set()
    held_payload: int | None = None
    held_cycles = 0
    issue_ready_forced = False
    dual = recoveries = deliveries = beaten_younger_lower = 0
    front = dut.device_under_test.if_stage_inst
    if recover:
        front.dir_taken_f0.value = Force(0)
        front.f1_tage_cov.value = Force(0)
    try:
        for cycle in range(2048):
            # Let the selected row enter stage 2 before blocking its delivery.
            if age_sched and selected == cycle - 1:
                b.int_rs_issue_ready_base.value = Force(0)
                issue_ready_forced = True
            elif issue_ready_forced:
                b.int_rs_issue_ready_base.value = Release()
                issue_ready_forced = False
            index = (int(dut.o_pc.value) - start) // 4
            cpu.instruction = words[index] if 0 <= index < len(words) else 0x13
            await ReadOnly()
            ready = int(ready_sig.value)
            head = int(b.o_head_tag.value)
            if selected is not None:
                if not age_sched:
                    packet = unpack_rs_issue(int(rs.o_issue.value))
                    matches = packet["valid"] and packet["rob_tag"] == tag
                    assert matches == (cycle == selected + 1)
                    if head == tag:
                        await FallingEdge(dut.i_clk)
                        continue
                    assert not b.i_flush_all.value
                    assert (
                        head_cycle is not None and dual > 0 and len(rows) < len(passed)
                    )
                    assert len(passed) <= 31 and dual <= 15
                    assert selected - head_cycle == len(passed) - dual
                    dut._log.info(
                        "recoveries=%d row=%d tag=%d ready=%d head=%d selected=%d delivered=%d "
                        "younger issues=%d dual losses=%d distinct lower rows=%d",
                        recoveries,
                        last,
                        tag,
                        ready_cycle,
                        head_cycle,
                        selected,
                        selected + 1,
                        len(passed),
                        dual,
                        len(rows),
                    )
                    return
                port_sig = rs.o_issue if sel_port == 0 else rs.o_issue_2
                staged_sig = rs.o_issue_staged if sel_port == 0 else rs.o_issue_2_staged
                raw = int(port_sig.value)
                packet = unpack_rs_issue(raw)
                matches = packet["valid"] and packet["rob_tag"] == tag
                if delivered_cycle is None:
                    assert int(staged_sig.value) == 1 and packet["rob_tag"] == tag
                    # rs_issue_t packs valid above all other fields.
                    payload = raw & ((1 << (len(port_sig) - 1)) - 1)
                    if held_payload is None:
                        held_payload = payload
                    assert payload == held_payload, (
                        "staged issue payload changed before delivery"
                    )
                    if issue_ready_forced:
                        assert not packet["valid"], "staged issue ignored backpressure"
                    if not packet["valid"]:
                        held_cycles += 1
                    if matches:
                        delivered_cycle = cycle
                        deliveries += 1
                else:
                    assert not matches
                assert not b.i_flush_all.value and not b.i_early_recovery_flush.value
                assert tag is not None and prev_dist is not None
                dist = (tag - head) % 32
                if dist > prev_dist or dist >= int(b.o_rob_count.value):
                    assert deliveries == 1 and delivered_cycle is not None
                    assert dual > 0 and len(passed) <= last
                    assert held_cycles > 0
                    assert beaten_younger_lower > 0
                    assert selected - ready_cycle == len(passed) - dual
                    dut._log.info(
                        "recoveries=%d row=%d tag=%d ready=%d selected=%d port=%d delivered=%d "
                        "older issues=%d dual issues=%d beaten younger lower=%d",
                        recoveries,
                        last,
                        tag,
                        ready_cycle,
                        selected,
                        sel_port,
                        delivered_cycle,
                        len(passed),
                        dual,
                        beaten_younger_lower,
                    )
                    return
                prev_dist = dist
                await FallingEdge(dut.i_clk)
                continue
            if tag is None:
                recoveries += int(b.i_early_recovery_flush.value)
                if ready == (1 << (last + 1)) - 1:
                    assert recoveries == (2 if recover else 0), (
                        f"{recoveries=}, {recover=}"
                    )
                    tag = int(rs.rs_rob_tag[last].value)
                    ready_cycle = cycle
            if tag is not None:
                assert ready & (1 << last) and int(rs.rs_rob_tag[last].value) == tag
                assert not rs.i_flush_all.value and not rs.i_flush_en.value
                if not age_sched:
                    if head == tag:
                        if head_cycle is None:
                            head_cycle = cycle
                        # From here retirement cannot recycle even one younger tag.
                        assert rs.issue_fire.value
                        first = int(rs.issue_idx.value)
                        if first == last:
                            selected = cycle
                            sel_port = 0
                        else:
                            winners = [first]
                            if rs.issue_fire_2.value:
                                winners.append(int(rs.issue_idx_2.value))
                                dual += 1
                            for row in winners:
                                other = int(rs.rs_rob_tag[row].value)
                                assert (
                                    row < last and other != tag and other not in passed
                                )
                                passed.add(other)
                                rows.add(row)
                    else:
                        assert head_cycle is None
                        assert (
                            not rs.issue_fire.value or int(rs.issue_idx.value) != last
                        )
                else:
                    # Under oldest-first scheduling (with no younger branches),
                    # row `last` progresses continuously behind only strictly
                    # older entries and beats ready younger refills in lower rows.
                    assert rs.issue_fire.value
                    tag_age = (tag - head) % 32
                    first = int(rs.issue_idx.value)
                    second = int(rs.issue_idx_2.value) if rs.issue_fire_2.value else -1
                    assert not (first == last and second == last)
                    if first == last:
                        selected = cycle
                        sel_port = 0
                        prev_dist = tag_age
                    elif second == last:
                        selected = cycle
                        sel_port = 1
                        prev_dist = tag_age
                        other = int(rs.rs_rob_tag[first].value)
                        assert (other - head) % 32 < tag_age and other not in passed
                        passed.add(other)
                        dual += 1
                    else:
                        winners = [first]
                        if second >= 0:
                            winners.append(second)
                            dual += 1
                        for row in winners:
                            other = int(rs.rs_rob_tag[row].value)
                            assert (other - head) % 32 < tag_age and other not in passed
                            passed.add(other)
                    if selected == cycle:
                        for row in range(last):
                            if ready & (1 << row) and row not in (first, second):
                                other = int(rs.rs_rob_tag[row].value)
                                assert (other - head) % 32 > tag_age, (
                                    "older ready row remained queued",
                                    row,
                                    other,
                                    tag,
                                    head,
                                )
                                beaten_younger_lower += 1
            await FallingEdge(dut.i_clk)
        raise AssertionError("Last INT row did not reach the head and issue")
    finally:
        if recover or issue_ready_forced:
            await FallingEdge(dut.i_clk)
        if issue_ready_forced:
            b.int_rs_issue_ready_base.value = Release()
        if recover:
            front.dir_taken_f0.value = Release()
            front.f1_tage_cov.value = Release()
