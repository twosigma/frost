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

"""Compare multi-stream hint sequences with a sector-list model under colliding events."""

import random
from typing import Any

import cocotb
from cocotb.triggers import Timer
from cocotb_tests.byte_coverage import Cases


class StreamModel:
    """Reference model for N-stream coherence_read_stream."""

    def __init__(self, streams: int) -> None:
        """Initialize empty stream slots."""
        self.streams = streams
        self.reset()

    def reset(self) -> None:
        """Clear all stream state."""
        self.seeded = [False] * self.streams
        self.pair_seen = [False] * self.streams
        self.confirmed = [False] * self.streams
        self.frontier = [0] * self.streams
        self.cursor = [0] * self.streams
        self.emit_rr = 0
        self.plru = [0, 0, 0]
        self.victim_rr = 0

    def stream_valid(self, s: int) -> bool:
        """Return whether stream s has a valid lookahead hint in its 4 KiB page."""
        return (
            self.confirmed[s]
            and self.cursor[s] // 128 == self.frontier[s] // 128
            and 0 < self.cursor[s] - self.frontier[s] <= 8
        )

    def emit(self) -> tuple[bool, int]:
        """Return (valid, stream_id) for round-robin emission."""
        for offset in range(self.streams):
            s = (self.emit_rr + offset) % self.streams
            if self.stream_valid(s):
                return True, s
        return False, self.emit_rr

    def replace_slot(self) -> int:
        """Return the slot chosen for replacement."""
        if self.streams == 1:
            return 0
        for s in range(self.streams):
            if not self.seeded[s]:
                return s
        if self.streams == 4:
            return (self.plru[0] << 1) | (
                self.plru[2] if self.plru[0] else self.plru[1]
            )
        return self.victim_rr

    def touch(self, idx: int) -> None:
        """Update tree-PLRU for a 4-stream tracker."""
        if self.streams == 4:
            self.plru[0] = 1 - ((idx >> 1) & 1)
            if not ((idx >> 1) & 1):
                self.plru[1] = 1 - (idx & 1)
            else:
                self.plru[2] = 1 - (idx & 1)

    def comb(
        self,
        valid: bool,
        miss: bool,
        address: int,
        hit_valid: bool = False,
        hit_addr: int = 0,
    ) -> dict[str, Any]:
        """Compute combinational outputs before the clock edge."""
        sector = address // 32
        hit_sector = hit_addr // 32
        same = [
            self.seeded[s] and sector == self.frontier[s] for s in range(self.streams)
        ]
        adj = [
            self.seeded[s]
            and sector == self.frontier[s] + 1
            and sector // 128 == self.frontier[s] // 128
            for s in range(self.streams)
        ]
        hit_adj = [
            self.seeded[s]
            and hit_sector == self.frontier[s] + 1
            and hit_sector // 128 == self.frontier[s] // 128
            for s in range(self.streams)
        ]
        replacement = valid and miss and not any(same) and not any(adj)
        rep_id = self.replace_slot()
        emit_valid, emit_id = self.emit()
        demand_same_idx = next((s for s in range(self.streams) if same[s]), 0)
        demand_adj_idx = next(
            (s for s in range(self.streams) if adj[s] and (self.confirmed[s] or miss)),
            None,
        )
        hit_adj_idx = next(
            (s for s in range(self.streams) if self.confirmed[s] and hit_adj[s]), None
        )
        return dict(
            valid=emit_valid,
            stream_id=emit_id,
            addr=(self.cursor[emit_id] * 32) if emit_valid else None,
            confirmed=any(self.confirmed),
            confirmed_vec=sum(
                (1 << s) for s in range(self.streams) if self.confirmed[s]
            ),
            replace=replacement,
            replace_id=rep_id,
            demand_same_any=any(same),
            demand_same_idx=demand_same_idx,
            demand_adj_idx=demand_adj_idx,
            hit_adj_idx=hit_adj_idx,
            sector=sector,
            hit_sector=hit_sector,
        )

    def step(
        self,
        reset: bool,
        cancel: bool,
        valid: bool,
        miss: bool,
        address: int,
        consume: bool,
        hit_valid: bool = False,
        hit_addr: int = 0,
    ) -> None:
        """Advance state across one active clock edge."""
        c = self.comb(valid, miss, address, hit_valid, hit_addr)
        if reset or cancel:
            self.reset()
            return
        if consume and c["valid"]:
            self.emit_rr = (c["stream_id"] + 1) % self.streams
        if c["replace"]:
            self.victim_rr = (c["replace_id"] + 1) % self.streams
            self.touch(c["replace_id"])
        elif valid and c["demand_adj_idx"] is not None:
            self.touch(c["demand_adj_idx"])
        elif valid and c["demand_same_any"]:
            self.touch(c["demand_same_idx"])
        elif hit_valid and not valid and c["hit_adj_idx"] is not None:
            self.touch(c["hit_adj_idx"])

        for s in range(self.streams):
            if c["replace"] and c["replace_id"] == s:
                self.seeded[s] = True
                self.pair_seen[s] = False
                self.confirmed[s] = False
                self.frontier[s] = c["sector"]
                self.cursor[s] = c["sector"] + 1
            else:
                adv = valid and c["demand_adj_idx"] == s
                hadv = hit_valid and not valid and c["hit_adj_idx"] == s
                cur = self.cursor[s]
                if consume and c["valid"] and c["stream_id"] == s:
                    cur += 1
                if adv:
                    if not self.confirmed[s] or cur <= c["sector"]:
                        cur = c["sector"] + 1
                    self.confirmed[s] = self.confirmed[s] or self.pair_seen[s]
                    self.pair_seen[s] = True
                    self.frontier[s] = c["sector"]
                elif hadv:
                    if not self.confirmed[s] or cur <= c["hit_sector"]:
                        cur = c["hit_sector"] + 1
                    self.confirmed[s] = self.confirmed[s] or self.pair_seen[s]
                    self.pair_seen[s] = True
                    self.frontier[s] = c["hit_sector"]
                self.cursor[s] = cur


@cocotb.test()
async def bounded_stream_reference(dut: Any) -> None:
    """Exercise confirmation, replacement, consume/advance collisions and page ends."""
    rng = random.Random(93)
    streams = len(dut.o_confirmed_vec)
    model = StreamModel(streams)
    dut.i_clk.value = 0
    pages = [0x123456780000, 0x123456781000, 0x80000000, 0x80001000, 0x80002000]
    for cycle in range(3000):
        reset = cycle == 0 or cycle % 311 == 0
        cancel = cycle % 97 == 0
        valid = bool(rng.randrange(4))
        miss = bool(rng.randrange(3))
        hit_valid = bool(rng.randrange(5) == 0)
        consume = bool(rng.randrange(2))
        seeded_slots = [s for s in range(streams) if model.seeded[s]]
        if not seeded_slots or rng.randrange(7) == 0:
            address = rng.choice(pages) + rng.choice([0, 32, 4032, 4064])
        else:
            s = rng.choice(seeded_slots)
            address = model.frontier[s] * 32 + rng.choice(
                [0, 0, 32, 32, 32, -32, 64, 4096]
            )
        if not seeded_slots or rng.randrange(4) == 0:
            hit_addr = rng.choice(pages) + rng.choice([0, 32, 64])
        else:
            s = rng.choice(seeded_slots)
            hit_addr = model.frontier[s] * 32 + rng.choice([0, 32, 32, 64])
        dut.i_rst.value = int(reset)
        dut.i_cancel.value = int(cancel)
        dut.i_demand_valid.value = int(valid)
        dut.i_demand_miss.value = int(miss)
        dut.i_demand_addr.value = address
        dut.i_hit_valid.value = int(hit_valid)
        dut.i_hit_addr.value = hit_addr
        dut.i_consume.value = int(consume)
        await Timer(1, unit="ns")
        c = model.comb(valid, miss, address, hit_valid, hit_addr)
        if cycle:
            assert bool(dut.o_valid.value) == c["valid"], cycle
            assert bool(dut.o_replace.value) == c["replace"], cycle
            assert bool(dut.o_confirmed.value) == c["confirmed"], cycle
            assert int(dut.o_confirmed_vec.value) == c["confirmed_vec"], cycle
            if c["valid"]:
                assert int(dut.o_addr.value) == c["addr"], cycle
                assert int(dut.o_stream_id.value) == c["stream_id"], cycle
            if c["replace"]:
                assert int(dut.o_replace_id.value) == c["replace_id"], cycle
        model.step(reset, cancel, valid, miss, address, consume, hit_valid, hit_addr)
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")


@cocotb.test()
async def isolated_record_pairs_and_confirmation(dut: Any) -> None:
    """Reject isolated pairs at either alignment and confirm on the third miss."""
    dut.i_clk.value = 0
    dut.i_hit_valid.value = 0
    dut.i_hit_addr.value = 0

    async def step(
        address: int, miss: bool = True, cancel: bool = False, consume: bool = False
    ) -> None:
        dut.i_rst.value = 0
        dut.i_cancel.value = int(cancel)
        dut.i_demand_valid.value = 1
        dut.i_demand_miss.value = int(miss)
        dut.i_demand_addr.value = address
        dut.i_consume.value = int(consume)
        await Timer(1, unit="ns")
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")

    for alignment in (0, 32):
        await step(0, cancel=True)
        for offset in (0x100, 0x700, 0x300, 0xB00):
            base = 0x123456780000 + offset + alignment
            await step(base)
            await step(base + 32, miss=False)
            assert not int(dut.o_confirmed.value) and not int(dut.o_valid.value)
            await step(base + 32)
            for address, miss in (
                (base + 32, True),
                (base + 40, False),
                (base + 64, False),
            ):
                await step(address, miss=miss)
                assert not int(dut.o_confirmed.value) and not int(dut.o_valid.value)
        await step(base + 64)
        assert int(dut.o_confirmed.value) and int(dut.o_addr.value) == base + 96
        await step(base + 96, miss=False)
        assert int(dut.o_confirmed.value) and int(dut.o_frontier.value) == base + 96
        await step(base + 128, cancel=True)
        for index in range(3):
            await step(base + 160 + 32 * index)
            assert bool(dut.o_confirmed.value) == (index == 2)


@cocotb.test()
async def four_concurrent_streams_confirm_and_emit_round_robin(dut: Any) -> None:
    """Confirm four interleaved ascending streams without replacing each other."""
    streams = len(dut.o_confirmed_vec)
    if streams < 4:
        return
    dut.i_clk.value = 0
    dut.i_rst.value = 1
    dut.i_cancel.value = 0
    dut.i_demand_valid.value = 0
    dut.i_demand_miss.value = 0
    dut.i_demand_addr.value = 0
    dut.i_hit_valid.value = 0
    dut.i_hit_addr.value = 0
    dut.i_consume.value = 0
    await Timer(1, unit="ns")
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    dut.i_clk.value = 0
    dut.i_rst.value = 0
    await Timer(1, unit="ns")

    bases = [0x80000000 + 0x8000 * i for i in range(4)]
    for step_idx in range(3):
        for s in range(4):
            dut.i_demand_valid.value = 1
            dut.i_demand_miss.value = 1
            dut.i_demand_addr.value = bases[s] + 32 * step_idx
            await Timer(1, unit="ns")
            assert bool(dut.o_replace.value) == (step_idx == 0)
            dut.i_clk.value = 1
            await Timer(1, unit="ns")
            dut.i_clk.value = 0
            await Timer(1, unit="ns")

    assert int(dut.o_confirmed_vec.value) == 0b1111
    emitted: list[tuple[int, int]] = []
    dut.i_demand_valid.value = 0
    dut.i_demand_miss.value = 0
    dut.i_consume.value = 1
    for _ in range(8):
        await Timer(1, unit="ns")
        assert int(dut.o_valid.value) == 1
        emitted.append((int(dut.o_stream_id.value), int(dut.o_addr.value)))
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")

    assert [s for s, _ in emitted[:4]] == [0, 1, 2, 3]
    assert [a for _, a in emitted[:4]] == [b + 96 for b in bases]
    assert [s for s, _ in emitted[4:8]] == [0, 1, 2, 3]
    assert [a for _, a in emitted[4:8]] == [b + 128 for b in bases]


@cocotb.test()
async def test_byte_stream_edges(dut: Any) -> None:
    """Consume or hold the final legal hint beside replacement and cancellation."""
    cases = Cases(
        dut,
        "stream",
        (
            (high, cancel, consume, last)
            for last in (False, True)
            for high in (0, 1)
            for cancel in (False, True)
            for consume in (False, True)
        ),
    )
    dut.i_clk.value = 0
    dut.i_hit_valid.value = 0
    dut.i_hit_addr.value = 0

    async def edge(
        addr: int,
        *,
        cancel: bool = False,
        consume: bool = False,
        reset: bool = False,
        replace: bool = False,
    ) -> None:
        dut.i_rst.value = int(reset)
        dut.i_demand_valid.value = int(not reset)
        dut.i_demand_miss.value = 1
        dut.i_demand_addr.value = addr
        dut.i_consume.value = int(consume)
        dut.i_cancel.value = int(cancel)
        await Timer(1, unit="ns")
        if not reset:
            assert bool(dut.o_replace.value) == replace, hex(addr)
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")

    for key in cases.order:
        high, cancel, consume, last = key
        page = (high << 55) | (cases.rng.getrandbits(42) << 12)
        boundary = page + 4096
        await edge(0, reset=True)
        for back in (128, 96, 64):
            await edge(boundary - back, replace=back == 128)
        assert dut.o_valid.value and int(dut.o_addr.value) == boundary - 32
        if last:
            await edge(boundary - 32, consume=consume)
            assert not dut.o_valid.value and dut.o_confirmed.value, key
        await edge(boundary, cancel=cancel, consume=consume, replace=True)
        cases.accept(key)
        # A canceled replacement cannot seed a pair. A held old hint can
        # still issue, but consuming it must never step into the new page.
        assert bool(dut.o_confirmed.value) == (not cancel), key
        assert bool(dut.o_valid.value) == (not cancel and not consume and not last), key
        if dut.o_valid.value:
            assert int(dut.o_addr.value) == boundary - 32
        await edge(boundary + 32, consume=True, replace=cancel)
        assert not dut.o_valid.value, key
        await edge(boundary + 64)
        assert bool(dut.o_valid.value) == (not cancel), key
        if cancel:
            await edge(boundary + 96)
        assert dut.o_valid.value
        assert int(dut.o_addr.value) == boundary + (128 if cancel else 96), key
        cases.check(key)
    cases.finish(16)
