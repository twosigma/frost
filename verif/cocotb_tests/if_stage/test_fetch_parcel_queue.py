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

"""Check the parcel queue's cycle-by-cycle interface against an independent FIFO."""

import random
from collections import deque
from typing import Any

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def test_parcels_metadata_and_backpressure(dut: Any) -> None:
    """Exercise every push/pop count with stalls, bypass, wrap, reset and flush."""
    rng = random.Random(0xFAC7)
    parcels: deque[tuple[int, bool]] = deque()
    metadata: deque[int] = deque()
    parcel_width = len(dut.i_push_parcels) // 4
    parcel_mask = (1 << parcel_width) - 1
    stop = False
    counts: set[tuple[int, int]] = set()
    seen = dict.fromkeys(
        ("full", "empty_bypass", "partial_bypass", "shift", "flush_live", "reset_live"),
        0,
    )
    drained = 0
    dut.i_clk.value = 0
    for cycle in range(6000):
        reset = cycle in (0, 2000, 4000)
        flush = cycle > 0 and rng.random() < 0.008
        shift = bool(rng.getrandbits(1))
        push_count = rng.randint(1, 3 if shift else 4)
        push = (
            rng.random() < 0.8 and len(parcels) + push_count <= 16 and len(metadata) < 8
        )
        raw = [rng.getrandbits(parcel_width) for _ in range(4)]
        meta = rng.getrandbits(len(dut.i_push_meta))
        arriving = [
            (raw[k + shift], k == push_count - 1)
            for k in range(push_count if push else 0)
        ]
        view = list(parcels) + arriving
        pop = rng.randint(0, min(4, len(view))) if cycle % 80 >= 20 else 0
        dut.i_rst.value = reset
        dut.i_flush.value = flush
        dut.i_push_valid.value = push
        dut.i_push_count.value = rng.randrange(8)
        dut.i_push_shift.value = shift
        dut.i_push_parcels.value = sum(
            v << (k * parcel_width) for k, v in enumerate(raw)
        )
        dut.i_push_meta.value = meta
        # Production uses both prepared interfaces. Poison the raw counts and
        # vary the unused shape, including the zero taken shape, independently.
        taken = bool(cycle & 1)
        unused_shape = cycle % 8
        dut.i_pop_count.value = rng.randrange(8)
        dut.i_push_count_notaken.value = unused_shape if taken else push_count
        dut.i_push_count_taken.value = push_count if taken else unused_shape
        dut.i_push_taken.value = taken
        dut.i_drain_hot_np.value = 1 << (rng.randrange(5) if push else pop)
        dut.i_drain_hot_p.value = 1 << (pop if push else rng.randrange(5))
        await Timer(5, unit="ns")
        if cycle:
            assert int(dut.o_avail.value) == len(view), f"availability at {cycle}"
            assert int(dut.o_count_ge.value) == (1 << min(4, len(parcels))) - 1
            assert int(dut.o_avail_ge.value) == (1 << min(4, len(view))) - 1
            assert int(dut.o_count_eq1.value) == (len(parcels) == 1)
            assert int(dut.o_count_ge2.value) == (len(parcels) >= 2)
            assert int(dut.o_stop_fetch.value) == stop
            observed = int(dut.o_view_parcels.value)
            last = int(dut.o_view_last.value)
            for k, (data, is_last) in enumerate(view[:4]):
                assert (observed >> (k * parcel_width)) & parcel_mask == data, (
                    f"parcel {k} at {cycle}"
                )
                assert bool(last & (1 << k)) == is_last, f"last {k} at {cycle}"
                expected_ctl = (
                    (((data >> 4) & 1) << 4)
                    | (int((data & 3) != 3) << 3)
                    | (((data >> 2) & 1) << 2)
                    | (3 if (data >> 3) & 1 else 0)
                )
                assert (int(dut.o_view_ctl.value) >> (5 * k)) & 31 == expected_ctl
                if k < len(parcels):
                    assert (int(dut.o_head_ctl.value) >> (5 * k)) & 31 == expected_ctl
            for k in range(4):
                if k >= len(parcels):
                    assert (int(dut.o_head_ctl.value) >> (5 * k)) & 31 == 0
            for k, (_, is_last) in enumerate(list(parcels)[:2]):
                assert bool(int(dut.o_ring_last.value) & (1 << k)) == is_last
            assert int(dut.o_meta0.value) == (metadata[0] if metadata else meta)
            assert int(dut.o_meta1.value) == (
                metadata[1] if len(metadata) > 1 else meta
            )

        if reset or flush:
            seen["reset_live" if reset else "flush_live"] += bool(parcels)
            parcels.clear()
            metadata.clear()
            stop = False
        else:
            counts.add((push_count if push else 0, pop))
            seen["full"] += len(parcels) == 16
            seen["empty_bypass"] += not parcels and push and pop > 0
            seen["partial_bypass"] += 0 < len(parcels) < 4 and pop > len(parcels)
            seen["shift"] += push and shift
            stop = len(view) - pop >= 8 or len(metadata) + push >= 6
            parcels.extend(arriving)
            if push:
                metadata.append(meta)
            for _ in range(pop):
                _, is_last = parcels.popleft()
                if is_last:
                    metadata.popleft()
            drained += pop
        dut.i_clk.value = 1
        await Timer(5, unit="ns")
        dut.i_clk.value = 0
    assert counts == {(push, pop) for push in range(5) for pop in range(5)}, counts
    assert all(seen.values()), seen
    assert drained > 16 * 100, drained
    dut._log.info("Queue coverage: %s; %d parcels drained", seen, drained)
