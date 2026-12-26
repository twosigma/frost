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

"""Exercise on-edge identity, fresh reads and the ordered feedback."""

import struct
from typing import Any

import cocotb

from .test_vec_fp_rolling import Bench, Op, emit, image, stream


def single(value: int) -> int:
    """Pack a small exact integer as binary32."""
    return int.from_bytes(struct.pack("<f", value), "little")


@cocotb.test()
async def deadline(dut: Any) -> None:
    """Change only the optional response at the third swap, after a good match."""
    bench = Bench(dut)
    stalls = tuple(range(4, 29))
    op = Op("macc", vl=32, lm=4, vd=8, vs2=12, vs1=4)
    for invalid in (False, True):
        words = [0] * 32
        for i in range(32):
            words[4 + i // 8] |= single(1) << (32 * (i % 8))
            bits = 0x7F800001 if invalid and i == 24 else single(i + 1)
            words[12 + i // 8] |= bits << (32 * (i % 8))
        for fault in range(9):
            (rec,) = await bench.run(
                [op], words, stalls=stalls, trace=True, fault=fault
            )
            assert bench.reports == [(rec.write_edges[-1], 0x10 if invalid else 0)]
            if bench.rolling:
                assert 38 in bench.matches
                assert (39 in bench.matches) == (fault == 0)
                assert bench.samples[37] == (15 | (7 << 5) | (11 << 10))
                assert bench.misses == ([39] if fault else [])
                assert [t for t, _ in bench.captures] == [
                    3,
                    31,
                    35,
                    44 if fault else 39,
                ]
                assert rec.launches == list(range(29, 41)) + list(
                    range(45, 49) if fault else range(41, 45)
                )
                assert rec.write_edges[-1] == (58 if fault else 54)
                if fault:
                    assert [row[1] for row in bench.trace[41:46]] == [4, 5, 6, 7, 15]
                    assert bench.samples[42] == bench.samples[37]
            else:
                assert rec.launches == [
                    29 + 7 * g + j for g in range(4) for j in range(4)
                ]
                assert not bench.misses and rec.write_edges[-1] == 63
            emit(
                "identity",
                fault=fault,
                invalid=invalid,
                captures=bench.captures,
                flags=bench.reports,
            )
        for edge in (38, 39, 40, 41, 42, 43, 44, 45, 46, 54, 55, 58, 60):
            await bench.run([op], words, stalls=stalls, reset_at=edge, fault=1)


@cocotb.test()
async def ordered_control(dut: Any) -> None:
    """Check the ninth element across the register boundary in both sum paths."""
    bench = Bench(dut)
    words = [0] * 32
    words[8], words[9] = single(1), single(2)
    op = Op("redosum", lm=2, vl=9, vd=5, vs2=8, vs1=3)
    assert op.pins()["i_rw_mask"] == 0x328
    (rec,) = await bench.run([op], words, trace=True, fault=4)
    if bench.sum_unit:
        # The sum opens at SNAP and receives its first pair at +4.
        # Reading v9 overlaps feedback from the first eight elements.
        assert rec.launches == [5 + 4 * i for i in range(9)]
        assert bench.ordered_returns == [9 + 4 * i for i in range(9)]
        assert bench.trace[7][2] == 6
        assert [row[1] for row in bench.trace[8:12]] == [5, 6, 7, 15]
        assert [t for t, _ in bench.captures] == [3, 10]
        write = 42
    else:
        assert rec.launches == [*range(10, 39, 4), 49]
        assert bench.trace[38][2] == 6
        assert bench.ordered_returns == [*range(14, 43, 4), 53]
        assert [row[1] for row in bench.trace[43:49]] == [4, 5, 6, 7, 8, 9]
        assert [t for t, _ in bench.captures] == [3, 7, 46]
        write = 55
    assert not bench.misses and not bench.rolls
    assert bench.writes == [(write, 5, 15)] and bench.reports == [(write, 0)]
    assert bench.model.regs[5] == single(3)


@cocotb.test()
async def canceled_producer(dut: Any) -> None:
    """Wait for the final high-half bytes before sampling the sum inputs."""
    bench = Bench(dut)
    words = [0] * 32
    words[9] = single(1) << 224
    words[13] = 0x3C000000 << 224
    producer = Op("wmacc", lm=2, vl=16, vd=16, vs2=8, vs1=12)
    consumer = Op("redosum", lm=2, vl=16, vd=5, vs2=18, vs1=3)
    first, second = await bench.run(
        [producer, consumer], words, stalls=(5, 6), trace=True
    )
    assert bench.cancels == ([5] if bench.rolling else [])
    # Two-pair read-ahead needs EXTRACT after SNAP. Account for both
    # stalls. After one ADDRESS/READ/READ2/CAPTURE refill the last
    # three groups stream continuously when read-ahead is enabled.
    start = 5 if bench.rolling else 4
    refills = 1 if bench.rolling else 3
    last = start + 2 + 7 + 4 * refills + first.latency + 1
    assert first.write_edges[-2:] == [last - 1, last]
    assert second.edge == last
    if bench.sum_unit:
        assert second.launches == [last + 5 + 4 * i for i in range(16)]
        write = last + 5 + 16 * 4 + 1
    else:
        # The serial path spends seven extra clocks refilling v19.
        assert second.launches == [last + 10 + 4 * i + 7 * (i // 8) for i in range(16)]
        write = last + 10 + 16 * 4 + 7 + 2
    assert second.write_edges == [write]
    assert bench.model.regs[5] == single(1)
    assert bench.reports == [(last, 0), (write, 0)]


@cocotb.test()
async def early_miss(dut: Any) -> None:
    """Recover at the first boundary even when more requests would follow."""
    bench = Bench(dut)
    for name, sew, q in (("wmacc", 32, 2), ("mul", 32, 4), ("macc", 16, 8)):
        for fault in range(1, 9):
            first = 5 if q == 2 and bench.rolling else 4
            edge = first + q - 2
            await bench.run(
                [stream(name, sew, 4, 0)],
                image(17),
                fault=fault,
                fault_at=edge,
                trace=True,
            )
            assert bench.misses == ([edge] if bench.rolling else [])
            if bench.rolling:
                assert [row[1] for row in bench.trace[edge + 2 : edge + 7]] == [
                    4,
                    5,
                    6,
                    7,
                    15,
                ]
                assert not bench.cancels
