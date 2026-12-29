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

"""Decoded bundle ownership with independent and pipeline-driven queue controls."""

import random
from collections import deque
from typing import Any

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def test_ownership_order_and_flush(dut: Any) -> None:
    """Compare the queue with a FIFO model under random stalls, pops, resets, and flushes.

    The run must cover a full queue, a bypass, a flush of live entries, an
    accepted bundle held in ID, and a same-cycle push and pop on a non-empty
    queue.
    """
    rng = random.Random(0xDEC0DE)
    depth = len(dut.u_queue.live_q)
    queued: deque[tuple[int, bool]] = deque()
    consumed = False
    # Change all payload groups and all shadow controls. An incrementing
    # counter in a short run leaves the upper mirror groups at zero.
    data = random.Random(0xB00D1E)
    width = len(dut.i_packet)
    packet = data.getrandbits(width)
    following = data.getrandbits(width)
    valid = True
    indirect = False
    counts = {"full": 0, "bypass": 0, "flush_live": 0, "held": 0, "replace": 0}
    dut.i_clk.value = 0
    dut.i_coupled.value = 0
    dut.i_if_valid.value = 0
    dut.i_dispatch_ready.value = 0
    for cycle in range(4000):
        reset = cycle == 0 or cycle == 1800
        flush = cycle in (35, 40, 400, 1801) or rng.random() < 0.015
        full = len(queued) == depth
        # Long producer/consumer stalls deliberately fill, drain, and wrap.
        advance = not full and (cycle % 100 < 75)
        candidate = bool(queued) or (valid and not consumed)
        pop = candidate and cycle % 100 >= 15 and rng.random() < 0.8
        if reset or flush:
            pop = False
        dut.i_rst.value = reset
        dut.i_flush.value = flush
        dut.i_advance.value = advance
        dut.i_valid.value = valid
        dut.i_packet.value = packet
        shadow_mask = (1 << len(dut.i_shadow)) - 1
        dut.i_shadow.value = packet & shadow_mask
        dut.i_shadow_next.value = (
            following if advance or reset or flush else packet
        ) & shadow_mask
        dut.i_shadow_next_go.value = following & shadow_mask
        dut.i_shadow_next_hold.value = packet & shadow_mask
        stall_early = not advance and bool(rng.getrandbits(1))
        stall_late = not advance and (not stall_early or bool(rng.getrandbits(1)))
        dut.i_stall_early.value = stall_early
        dut.i_stall_late.value = ((1 << len(dut.i_stall_late)) - 1) if stall_late else 0
        dut.i_stall_flush.value = reset or flush
        dut.i_indirect.value = indirect
        dut.i_pop.value = pop
        await Timer(5, unit="ns")
        if not reset:
            assert int(dut.o_full.value) == full, f"full at cycle {cycle}"
            assert int(dut.o_valid.value) == candidate, f"valid at cycle {cycle}"
            if candidate:
                expected = queued[0][0] if queued else packet
                assert int(dut.o_packet.value) == expected, f"packet at cycle {cycle}"
                if cycle > 0:
                    assert int(dut.o_shadow.value) == expected & shadow_mask, (
                        f"shadow at cycle {cycle}"
                    )
            assert bool(dut.o_indirect_pending.value) == any(item[1] for item in queued)
        if reset or flush:
            counts["flush_live"] += bool(queued)
            queued.clear()
            consumed = False
        else:
            accepted = valid and not consumed and not full
            counts["full"] += full
            counts["held"] += consumed and not advance
            counts["replace"] += bool(queued) and accepted and pop
            counts["bypass"] += not queued and accepted and pop
            if accepted:
                queued.append((packet, indirect))
            if pop:
                queued.popleft()
            consumed = False if advance else consumed or accepted
        dut.i_clk.value = 1
        await Timer(5, unit="ns")
        dut.i_clk.value = 0
        if advance or reset or flush:
            packet, following = following, data.getrandbits(width)
            valid = rng.random() < 0.9
            indirect = rng.random() < 0.2
    assert all(counts.values()), counts


@cocotb.test()
async def test_dbq_flush_held_id_no_replay(dut: Any) -> None:
    """Flush a held producer after a buffered JALR or an empty bypass pop."""
    # Two PC tags per packet. Shadow bits 0 and 1 mark real slots and bit 2
    # marks an unpredicted JALR. Keep even these bits live through recovery.
    old = (0x0000_1040, 0x555)
    new = (0x2084_2080, 0x2AB)
    dut.i_clk.value = 0
    dut.i_coupled.value = 1
    dut.i_advance.value = 0
    dut.i_valid.value = 0
    dut.i_indirect.value = 0
    dut.i_pop.value = 0

    async def cycle(
        image: tuple[int, int] = old,
        *,
        reset: bool = False,
        fetch: bool = False,
        early: bool = False,
        late: bool = False,
        flush: bool = False,
        ready: bool = True,
        go: tuple[int, int] = old,
        candidate: bool = False,
        pending: bool = False,
        allocations: int = 0,
    ) -> None:
        packet, shadow = image
        dut.i_rst.value = reset
        dut.i_if_valid.value = fetch
        dut.i_flush.value = flush
        dut.i_dispatch_ready.value = ready
        dut.i_packet.value = packet
        dut.i_shadow.value = shadow
        dut.i_shadow_next_hold.value = shadow
        dut.i_shadow_next_go.value = go[1]
        dut.i_shadow_next.value = shadow if (early or late) and not flush else go[1]
        dut.i_stall_early.value = early
        dut.i_stall_late.value = (1 << len(dut.i_stall_late)) - 1 if late else 0
        dut.i_stall_flush.value = flush
        await Timer(5, unit="ns")
        if not reset:
            assert int(dut.u_queue.i_advance.value) == (flush or not (early or late))
            assert int(dut.o_valid.value) == candidate
            assert int(dut.o_indirect_pending.value) == pending
            assert int(dut.o_alloc_valid.value) == allocations
            assert int(dut.u_queue.i_pop.value) == (allocations & 1)
            if candidate:
                assert int(dut.o_packet.value) == packet
                assert int(dut.o_shadow.value) == shadow
            if allocations:
                mask = 0xFFFF_FFFF if allocations == 0b11 else 0xFFFF
                assert int(dut.o_alloc_pcs.value) & mask == packet & mask
        dut.i_clk.value = 1
        await Timer(5, unit="ns")
        dut.i_clk.value = 0

    for buffered in (True, False):
        await cycle(reset=True)
        await cycle(fetch=True)
        await cycle(fetch=True)
        assert int(dut.o_pd_valid.value) and int(dut.o_if_valid.value)

        # Accept without advancing ID. The bypass case has already allocated
        # its single slot, while the buffered head still awaits dispatch.
        await cycle(
            late=True,
            ready=not buffered,
            go=new,
            candidate=True,
            allocations=0 if buffered else 1,
        )
        assert int(dut.u_queue.consumed_q.value)
        assert int(dut.u_queue.count_q.value) == int(buffered)
        await cycle(
            early=True,
            ready=not buffered,
            go=new,
            candidate=buffered,
            pending=buffered,
        )
        assert int(dut.o_pd_valid.value)
        # Dispatch is ready. A buffered candidate is still visible before the
        # edge, but neither allocation may fire on the flush.
        await cycle(late=True, flush=True, candidate=buffered, pending=buffered)
        assert not int(dut.u_queue.live_q.value) and not int(
            dut.u_queue.consumed_q.value
        )
        assert not int(dut.o_pd_valid.value) and not int(dut.o_if_valid.value)
        assert int(dut.o_holdoff.value) == 1

        # Even a valid-looking IF response during holdoff must not revive ID.
        await cycle(fetch=True)
        assert not int(dut.o_holdoff.value) and not int(dut.o_if_valid.value)
        await cycle(fetch=True)
        assert int(dut.o_if_valid.value) and not int(dut.o_pd_valid.value)
        await cycle(go=new)
        assert int(dut.o_pd_valid.value)
        await cycle(new, late=True, candidate=True, allocations=0b11)
        await cycle(new, early=True)
        await cycle(new)
        await cycle()
