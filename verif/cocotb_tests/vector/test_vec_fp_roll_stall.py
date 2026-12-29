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

"""Pressure the registered lanes without changing the arithmetic pipeline."""

from typing import Any
import cocotb
from .test_vec_engine import start_clock_in_reset
from .test_vec_fp_overlap import Instruction, OverlapBench
from .test_vec_fp_rolling import Bench, Op, stream, emit, image, VLEN


@cocotb.test()
async def backpressure(dut: Any) -> None:
    """Throttle the real lanes, including a missed first swap and a held crossing."""
    b = Bench(dut)
    for sew, name, q in ((32, "wmacc", 2), (32, "add", 4), (16, "macc", 8)):
        q *= VLEN // (128 * b.lanes)
        # SNAP enters STREAM directly except for two-pair read-ahead.
        first = 5 if q == 2 and b.rolling else 4
        tests = [
            (5, 6),
            (6,),
            (5, 6, 8, 9),
            (7, 8),
            (first + q - 2,),
            (first + q - 1, first + q),
            (first + 2 * q - 2, first + 2 * q - 1),
            (first + 2 * q - 1,),
            (first + 3 * q - 2, first + 3 * q - 1),
        ]
        for stalls in tests:
            op = stream(name, sew, 4, 0)
            (rec,) = await b.run([op], image(111), stalls=stalls, trace=True)
            if b.rolling:
                assert b.total_stalls > 0
                if q == 2:
                    missed = next(
                        (
                            t
                            for t in stalls
                            if b.trace[t][1] == 15
                            and (b.trace[t][2] % (2 * b.lanes) == 0)
                        ),
                        None,
                    )
                    assert b.cancels == ([] if missed is None else [missed]), (
                        stalls,
                        b.cancels,
                    )
                    if missed is not None:
                        assert [s for _, s, *_ in b.trace[missed:] if s == 4]
                        assert len(b.cancels) == 1
                if not b.cancels:
                    assert b.steps == [
                        i for i in range(first, b.steps[-1] + 1) if i not in stalls
                    ]
            emit(
                "stall",
                q=q,
                blocked=stalls,
                cancels=b.cancels,
                actual=b.total_stalls,
                launches=rec.launches,
                writes=rec.write_edges,
                active=len(rec.operands),
                captures=b.captures,
                end=b.reports[-1][0] + 1,
                flags=b.reports[-1][1],
            )
    emit("block", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def short_group(dut: Any) -> None:
    """Distinguish a canceled two-pair request from a held last pair."""
    b = Bench(dut)
    for stalls in ((), (5, 6), (6,)):
        (rec,) = await b.run(
            [stream("wmacc", 32, 2, 0)], image(112), stalls=stalls, trace=True
        )
        words = [8 + (g >> 1) + ((g >> 1) << 5) + ((16 + g) << 10) for g in range(4)]
        assert [a for t, a in b.captures] == words
        if b.rolling:
            assert [b.samples[i] for i in (1, 3, 5)] == words[:3]
            if stalls == (5, 6):
                assert b.cancels == [5]
                # Refill once through ADDRESS, READ, READ2 and CAPTURE.
                assert [t for t, state, *_ in b.trace if state == 4] == [9]
                assert rec.launches == [7, 8, *range(13, 19)]
            else:
                assert not b.cancels
                delta = int(bool(stalls))
                assert [t for t, _ in b.captures] == [3, 5, 7 + delta, 9 + delta]
                assert (
                    b.samples[6 + delta] == words[2]
                    and b.samples[7 + delta] == words[3]
                )
                assert rec.launches == [5] + list(range(6 + delta, 13 + delta))
        emit(
            "stall",
            q=2,
            blocked=stalls,
            cancels=b.cancels,
            actual=b.total_stalls,
            launches=rec.launches,
            writes=rec.write_edges,
            active=len(rec.operands),
            captures=b.captures,
            end=b.reports[-1][0] + 1,
            flags=b.reports[-1][1],
        )
    emit("block", inputs=b.digest.hexdigest(), **b.stats)


@cocotb.test()
async def individual_lanes(dut: Any) -> None:
    """Hold individual lanes across pairs and in a dependent chain."""
    b = Bench(dut)
    for name, sew, q in (("wmacc", 32, 2), ("mul", 32, 4), ("macc", 16, 8)):
        op = stream(name, sew, 4, 0)
        q *= VLEN // (128 * b.lanes)
        pairs = op.vl // b.lanes
        first = 5 if q == 2 and b.rolling else 4
        edges = {first, *range(first + pairs - 6, first + pairs)}
        edges.update(first + k * q + j for k in range(1, pairs // q) for j in (-2, -1))
        for lane_mask in (*[1 << i for i in range(b.lanes)], (1 << b.lanes) - 1):
            for length in (1, 2, 3, 7, 24):
                for edge in sorted(edges):
                    (rec,) = await b.run(
                        [op],
                        image(edge),
                        stalls=tuple(range(edge, edge + length)),
                        blocked_lanes=lane_mask,
                    )
                    assert len(rec.launches) == pairs
                    if b.rolling:
                        assert b.total_stalls == length
                        assert bool(b.cancels) == (
                            q == 2
                            and (edge - first) % q == 0
                            and edge < first + pairs - q
                        )

    # A late second result leaves a gap in a forwarded vector. The consumer
    # may start with beat zero but must wait for the next beat to arrive.
    n = VLEN // 32
    ops = [
        Op("macc", vl=n, vd=16, vs2=8, vs1=24),
        Op("add", vl=n, vd=20, vs2=16, vs1=24),
    ]
    producer, consumer = await b.run(
        ops,
        image(627),
        stalls=(5, 6, 7, 8),
        blocked_lanes=1,
        trace=True,
    )
    first, second = consumer.launches[:2]
    assert first < producer.write_edges[1] <= second, (
        producer.launches,
        producer.write_edges,
        consumer.launches,
    )
    assert b.trace[first + 1][1] == 8  # EXTRACT waits for a forwarded operand.
    assert len(consumer.launches) == n // b.lanes


@cocotb.test()
async def forwarded_sum_producer(dut: Any) -> None:
    """Check source release, pair order and flags on a forwarded sum."""
    lanes = int(dut.LANES.value)
    assert (VLEN, lanes) in ((256, 2), (512, 4))
    assert int(dut.SUM_UNIT.value)
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    dut.i_refill_fault.value = 0
    dut.i_block_next.value = 0
    producer = Instruction("add", vl=6, vd=2, vs2=8, vs1=12)
    reduction = Instruction("redusum", vl=6, vd=5, vs2=2, vs1=3)
    last = 4 + 5 // lanes
    b = OverlapBench(dut)
    await b.tick(reset=True)
    await b.tick(reset=True)
    b.memory[3] = 0x4E800000  # +2**30
    b.memory[8] = (0xCE800000 << 96) | (0x3F800000 << 128)
    b.model.regs = b.memory.copy()
    await b.send(producer, next_head=reduction)
    for t in range(1, 64):
        if await b.tick(reduction):
            break
        if t == last:
            # The final launch frees v8 and v12 but still owns v2.
            assert int(dut.o_rw_mask.value) == 1 << 2
            assert int(dut.o_wr_mask.value) == 1 << 2
    else:
        raise AssertionError("reduction was never admitted")
    launch = b.accepted_cycles[0]
    assert b.launches == [(launch + t, lanes * (t - 4)) for t in range(4, last + 1)]
    # The bench checks every pair and the final NX pulse. The sum
    # (-2**30 + 1) rounds to -2**30 before meeting the seed.
    await b.drain()
    assert b.completed == 2
    assert b.memory[5] == 0
    assert b.forwarded_admissions == 1


@cocotb.test()
async def stalled_add_chain(dut: Any) -> None:
    """Check that an add can inherit a gap even with all lanes ready."""
    start_clock_in_reset(dut, 10)
    dut.i_rdata.value = 0
    dut.i_refill_fault.value = 0
    lanes = int(dut.LANES.value)
    producer = Instruction("add", vl=6, vd=2, vs2=8, vs1=12)
    consumer = Instruction("add", vl=6, vd=5, vs2=2, vs1=3)
    for delay in (0, 1):
        b = OverlapBench(dut)
        b.fill(25)
        dut.i_block_next.value = 0
        await b.tick(reset=True)
        await b.tick(reset=True)
        await b.send(producer, next_head=consumer)
        for offset in range(1, 5):
            # Lane zero is denied on the second beat of the producer.
            dut.i_block_next.value = int(delay and offset == 4)
            assert not await b.tick(consumer)
        dut.i_block_next.value = 0
        await b.send(consumer)
        await b.drain()
        assert b.completed == 2
        assert b.forwarded_admissions == 1
        beats = (6 + lanes - 1) // lanes
        assert len(b.launches) == 2 * beats
        for start in (0, beats):
            first = b.launches[start][0]
            assert b.launches[start : start + beats] == [
                (first + i + (delay if i else 0), i * lanes) for i in range(beats)
            ]
