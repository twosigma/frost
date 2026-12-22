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
from .test_vec_fp_rolling import Bench, stream, emit, image


@cocotb.test()
async def backpressure(dut: Any) -> None:
    """Throttle the real lanes, including a missed first swap and a held crossing."""
    b = Bench(dut)
    for sew, name, q in ((32, "wmacc", 2), (32, "add", 4), (16, "macc", 8)):
        tests = [
            (5, 6),
            (6,),
            (5, 6, 8, 9),
            (7, 8),
            (5 + q - 2,),
            (5 + q - 1, 6 + q - 1),
            (5 + 2 * q - 2, 6 + 2 * q - 2),
            (5 + 2 * q - 1,),
            (5 + 3 * q - 2, 6 + 3 * q - 2),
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
                            if b.trace[t][1] == 15 and (b.trace[t][2] % 4 == 0)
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
                        i for i in range(5, b.steps[-1] + 1) if i not in stalls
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
                assert [t for t, *_ in b.trace if b.trace[t][1] == 4] == [9, 16, 23]
                assert rec.launches == [7, 8, 14, 15, 21, 22, 28, 29]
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
    """Hold either active lane on first, due, crossing and trailing pairs."""
    b = Bench(dut)
    for name, sew, q in (("wmacc", 32, 2), ("mul", 32, 4), ("macc", 16, 8)):
        op = stream(name, sew, 4, 0)
        pairs = op.vl // 2
        edges = {5, *range(5 + pairs - 6, 5 + pairs)}
        edges.update(5 + k * q + j for k in range(1, pairs // q) for j in (-2, -1))
        for lane_mask in (1, 2, 3):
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
                            q == 2 and (edge - 5) % q == 0 and edge < 5 + pairs - q
                        )
