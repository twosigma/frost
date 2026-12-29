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

from .test_vec_fp_rolling import Bench, Op, emit, image, stream, VLEN, FP32_PER_REG


def single(value: int) -> int:
    """Pack a small exact integer as binary32."""
    return int.from_bytes(struct.pack("<f", value), "little")


@cocotb.test()
async def deadline(dut: Any) -> None:
    """Change only the optional response at the third swap, after a good match."""
    bench = Bench(dut)
    stalls = tuple(range(4, 29))
    n = FP32_PER_REG
    beats = n // 2
    due = 29 + 3 * beats - 2
    op = Op("macc", vl=4 * n, lm=4, vd=8, vs2=12, vs1=4)
    for invalid in (False, True):
        words = [0] * 32
        for i in range(4 * n):
            words[4 + i // n] |= single(1) << (32 * (i % n))
            bits = 0x7F800001 if invalid and i == 3 * n else single(i + 1)
            words[12 + i // n] |= bits << (32 * (i % n))
        for fault in range(9):
            (rec,) = await bench.run(
                [op], words, stalls=stalls, trace=True, fault=fault, fault_at=due
            )
            assert bench.reports == [(rec.write_edges[-1], 0x10 if invalid else 0)]
            if bench.rolling:
                assert due - 1 in bench.matches
                assert (due in bench.matches) == (fault == 0)
                assert bench.samples[due - 2] == (15 | (7 << 5) | (11 << 10))
                assert bench.misses == ([due] if fault else [])
                assert [t for t, _ in bench.captures] == [
                    3,
                    due - 2 * beats,
                    due - beats,
                    due + 5 if fault else due,
                ]
                next_launch = due + (6 if fault else 2)
                assert rec.launches == list(range(29, due + 2)) + list(
                    range(next_launch, next_launch + beats)
                )
                assert rec.write_edges[-1] == next_launch + beats + rec.latency
                if fault:
                    assert [row[1] for row in bench.trace[due + 2 : due + 7]] == [
                        4,
                        5,
                        6,
                        7,
                        15,
                    ]
                    assert bench.samples[due + 3] == bench.samples[due - 2]
            else:
                assert rec.launches == [
                    29 + (beats + 3) * g + j for g in range(4) for j in range(beats)
                ]
                assert (
                    not bench.misses
                    and rec.write_edges[-1] == 29 + 4 * beats + 9 + rec.latency
                )
            emit(
                "identity",
                fault=fault,
                invalid=invalid,
                captures=bench.captures,
                flags=bench.reports,
            )
        for edge in (
            *range(due - 1, due + 8),
            *(due + beats + d for d in (11, 12, 15, 17)),
        ):
            await bench.run(
                [op], words, stalls=stalls, reset_at=edge, fault=1, fault_at=due
            )


@cocotb.test()
async def ordered_control(dut: Any) -> None:
    """Check the first element past the register boundary in both sum paths."""
    bench = Bench(dut)
    words = [0] * 32
    words[8], words[9] = single(1), single(2)
    n = FP32_PER_REG
    op = Op("redosum", lm=2, vl=n + 1, vd=5, vs2=8, vs1=3)
    assert op.pins()["i_rw_mask"] == 0x328
    (rec,) = await bench.run([op], words, trace=True, fault=4)
    if bench.sum_unit:
        # The sum opens at SNAP and receives its first pair at +4.
        # Reading v9 overlaps feedback from the first register.
        assert rec.launches == [5 + 4 * i for i in range(n + 1)]
        assert bench.ordered_returns == [9 + 4 * i for i in range(n + 1)]
        boundary = 4 + n // 2
        assert bench.trace[boundary - 1][2] == n - 2
        assert [row[1] for row in bench.trace[boundary : boundary + 4]] == [5, 6, 7, 15]
        assert [t for t, _ in bench.captures] == [3, boundary + 2]
        write = 5 + 4 * (n + 1) + 1
    else:
        boundary = 11 + 4 * n
        assert rec.launches == [*range(10, boundary - 1, 4), boundary + 6]
        assert bench.trace[boundary - 5][2] == n - 2
        assert bench.ordered_returns == [t + 4 for t in rec.launches]
        assert [row[1] for row in bench.trace[boundary : boundary + 6]] == [
            4,
            5,
            6,
            7,
            8,
            9,
        ]
        assert [t for t, _ in bench.captures] == [3, 7, boundary + 3]
        write = boundary + 12
    assert not bench.misses and not bench.rolls
    assert bench.writes == [(write, 5, 15)] and bench.reports == [(write, 0)]
    assert bench.model.regs[5] == single(3)


@cocotb.test()
async def canceled_producer(dut: Any) -> None:
    """Wait for the final high-half bytes before sampling the sum inputs."""
    bench = Bench(dut)
    words = [0] * 32
    n = FP32_PER_REG
    words[9] = single(1) << (VLEN - 32)
    words[13] = 0x3C000000 << (VLEN - 32)
    producer = Op("wmacc", lm=2, vl=2 * n, vd=16, vs2=8, vs1=12)
    consumer = Op("redosum", lm=2, vl=2 * n, vd=5, vs2=18, vs1=3)
    first, second = await bench.run(
        [producer, consumer], words, stalls=(5, 6), trace=True
    )
    # The two-beat schedule cancels on a stall. A longer group holds
    # the request and incurs no refills on the remaining three rows.
    short = VLEN == 256 and bench.rolling
    assert bench.cancels == ([5] if short else [])
    start = 5 if short else 4
    # After one refill the short schedule resumes read-ahead.
    refill = 4 if short else 0 if bench.rolling else 12
    last = start + 2 + refill + n + first.latency
    assert first.write_edges[-2:] == [last - 1, last]
    assert second.edge == last
    if bench.sum_unit:
        assert second.launches == [last + 5 + 4 * i for i in range(2 * n)]
        write = last + 5 + 2 * n * 4 + 1
    else:
        # The serial path spends seven extra clocks refilling v19.
        assert second.launches == [
            last + 10 + 4 * i + 7 * (i // n) for i in range(2 * n)
        ]
        write = last + 10 + 2 * n * 4 + 7 + 2
    assert second.write_edges == [write]
    assert bench.model.regs[5] == single(1)
    assert bench.reports == [(last, 0), (write, 0)]


@cocotb.test()
async def early_miss(dut: Any) -> None:
    """Recover at the first boundary even when more requests would follow."""
    bench = Bench(dut)
    for name, sew, q in (("wmacc", 32, 2), ("mul", 32, 4), ("macc", 16, 8)):
        q *= VLEN // 256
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
