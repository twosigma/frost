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

"""Check vec_vrf against a Python model of a byte-enabled register file.

The random case first writes every entry in full, then drives every write port and
read port every cycle with random addresses, data and byte enables, often
aimed at a few entries so ports collide. A read returns the entry as it was
before the writes on the same edge; when two ports write the same byte on one
edge, the higher-numbered port wins. A directed case holds all ports on one
row across complementary and overlapping byte writes at both ends of the file.
"""

import random
from itertools import combinations
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.boundary import Bins, masks
from cocotb_tests.clock_start import start_clock_low


def pack(values: list[int], width: int) -> int:
    """Pack values, element 0 lowest."""
    return sum(v << (width * i) for i, v in enumerate(values))


@cocotb.test(stage=-1)
async def unwritten_reads(dut: Any) -> None:
    """Check aliases, a byte collision and untouched bytes across readers."""
    nw = len(dut.i_we)
    width = len(dut.i_wdata) // nw
    nr = len(dut.o_rdata) // width
    abits = len(dut.i_waddr) // nw
    start_clock_low(dut, 2, i_we=0)

    async def read(rows: list[int]) -> int:
        dut.i_raddr.value = pack(rows, abits)
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        return int(dut.o_rdata.value)

    # Sample one initial value per row. Each subset reads the row of
    # its lowest port on a different edge.
    initial = await read(list(range(nr)))
    own = [(initial >> (p * width)) & ((1 << width) - 1) for p in range(nr)]
    for size in range(2, nr + 1):
        for ports in combinations(range(nr), size):
            rows = [ports[0] if p in ports else p for p in range(nr)]
            assert await read(rows) == pack([own[row] for row in rows], width), ports

    # All readers see the old byte on the write edge and the winner on the
    # next edge. The remaining bytes keep their initial values.
    dut.i_we.value = (1 << nw) - 1
    dut.i_waddr.value = 0
    dut.i_wbe.value = pack([1] * nw, width // 8)
    dut.i_wdata.value = pack([own[0]] * (nw - 1) + [own[0] ^ 0xFF], width)
    assert await read([0] * nr) == pack([own[0]] * nr, width)
    dut.i_we.value = 0
    assert await read([0] * nr) == pack([own[0] ^ 0xFF] * nr, width)

    # Move the partially written row between readers on successive edges.
    # No other reader addresses it, so a same-edge alias cannot hide a
    # difference in the untouched bytes.
    for port in range(1, nr):
        rows = list(range(nr))
        rows[0], rows[port] = rows[port], 0
        value = (await read(rows) >> (width * port)) & ((1 << width) - 1)
        assert value & 0xFF == (own[0] ^ 0xFF) & 0xFF
        assert value >> 8 == own[0] >> 8, (
            f"reader {port} saw {value:#x}, expected {own[0] ^ 0xFF:#x}"
        )


@cocotb.test()
async def test_vec_vrf_random(dut: Any) -> None:
    """Random concurrent reads and byte-enabled writes."""
    nw = len(dut.i_we)
    width = len(dut.i_wdata) // nw
    nr = len(dut.o_rdata) // width
    depth = 1 << (len(dut.i_waddr) // nw)
    nbytes = width // 8
    abits = (depth - 1).bit_length()
    rng = random.Random(2035)
    Clock(dut.i_clk, 2, unit="ns").start()
    model = [0] * depth

    async def edge(writes: list[tuple[int, int, int, int]], reads: list[int]) -> None:
        dut.i_we.value = pack([w[0] for w in writes], 1)
        dut.i_waddr.value = pack([w[1] for w in writes], abits)
        dut.i_wdata.value = pack([w[2] for w in writes], width)
        dut.i_wbe.value = pack([w[3] for w in writes], nbytes)
        dut.i_raddr.value = pack(reads, abits)
        await RisingEdge(dut.i_clk)

    for a in range(depth):  # fill every entry through port 0
        data = rng.getrandbits(width)
        writes = [(1, a, data, (1 << nbytes) - 1)] + [(0, 0, 0, 0)] * (nw - 1)
        await FallingEdge(dut.i_clk)
        await edge(writes, [0] * nr)
        model[a] = data

    checked = 0
    for _ in range(3000):
        await FallingEdge(dut.i_clk)
        hot = [rng.randrange(depth) for _ in range(2)]
        writes = []
        for _w in range(nw):
            we = int(rng.random() < 0.7)
            addr = rng.choice(hot) if rng.random() < 0.5 else rng.randrange(depth)
            writes.append((we, addr, rng.getrandbits(width), rng.getrandbits(nbytes)))
        reads = [
            rng.choice(hot) if rng.random() < 0.5 else rng.randrange(depth)
            for _ in range(nr)
        ]
        expect = pack([model[a] for a in reads], width)  # before this edge's writes
        await edge(writes, reads)
        await ReadOnly()
        got = int(dut.o_rdata.value)
        assert got == expect, f"read {got:#x} want {expect:#x}"
        checked += 1
        for we, addr, data, be in writes:  # ascending port order: higher wins
            if we:
                for b in range(nbytes):
                    if (be >> b) & 1:
                        mask = 0xFF << (8 * b)
                        model[addr] = (model[addr] & ~mask) | (data & mask)
    dut._log.info(
        f"{checked} read cycles checked at depth {depth}, width {width}, {nr}R{nw}W"
    )


@cocotb.test()
async def row_mask_boundaries(dut: Any) -> None:
    """Read the same row during and after consecutive colliding writes."""
    nw = len(dut.i_we)
    width = len(dut.i_wdata) // nw
    nr = len(dut.o_rdata) // width
    abits = len(dut.i_waddr) // nw
    lanes = width // 8
    patterns = masks(lanes)
    rows = (0, (1 << abits) - 1)
    cases = [
        (row, name, overlap)
        for row in rows
        for name in patterns
        for overlap in (False, True)
    ]
    bins = Bins("row", cases)
    Clock(dut.i_clk, 2, unit="ns").start()
    for row in rows:
        dut.i_raddr.value = pack([row] * nr, abits)
        dut.i_waddr.value = pack([row] * nw, abits)
        dut.i_we.value = (1 << nw) - 1
        old = bytearray(bins.rng.randbytes(lanes))
        dut.i_wdata.value = int.from_bytes(old, "little")
        dut.i_wbe.value = patterns["on"]
        await RisingEdge(dut.i_clk)
        previous = None
        for r, name, overlap in cases:
            if r != row:
                continue
            await FallingEdge(dut.i_clk)
            enables = [patterns[name]] * nw
            if not overlap:
                enables[-1] ^= patterns["on"]
            data = [bytes((x + port + 1) % 256 for x in old) for port in range(nw)]
            dut.i_wdata.value = pack([int.from_bytes(d, "little") for d in data], width)
            dut.i_wbe.value = pack(enables, lanes)
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            observed = int(dut.o_rdata.value)
            expected = int.from_bytes(old * nr, "little")
            if previous is not None:
                bins.check(previous, observed, expected)
            else:
                assert observed == expected
            previous = (row, name, overlap)
            bins.accept(previous)
            for i in range(lanes):
                winner = next(
                    (p for p in reversed(range(nw)) if enables[p] >> i & 1), None
                )
                if winner is not None:
                    old[i] = data[winner][i]
        await FallingEdge(dut.i_clk)
        dut.i_we.value = 0
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert previous is not None
        bins.check(previous, int(dut.o_rdata.value), int.from_bytes(old * nr, "little"))
        await FallingEdge(dut.i_clk)
    bins.report()
