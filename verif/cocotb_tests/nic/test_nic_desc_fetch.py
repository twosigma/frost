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

"""Drive one descriptor ring with a software producer and a delayed DMA port."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.boundary import Bins
from cocotb_tests.nic.dma_model import Memory, desc_addr, post_desc, post_desc64

SIZE = 8


class _Ring:
    def __init__(self, dut: Any, wide: bool, bins: Bins) -> None:
        self.dut, self.wide, self.bins = dut, wide, bins
        self.base = 0xA_8010_0000 if wide else 0x8010_0000
        self.mem = Memory()
        self.head = self.tail = 0
        self.posted: dict[int, tuple[int, int]] = {}
        # Each cached descriptor owns a reference to its granted tag.
        self.cached: dict[int, int] = {}
        self.pending: tuple[int, int, list[int]] | None = None
        self.present = False

    def post(self, count: int) -> None:
        for _ in range(count):
            assert (self.tail + 1) % SIZE != self.head
            addr = self.bins.rng.getrandbits(64 if self.wide else 32)
            flags = self.bins.rng.getrandbits(32)
            self.posted[self.tail] = addr, flags
            write = post_desc64 if self.wide else post_desc
            write(self.mem, self.base, self.tail, addr, flags)
            self.tail = (self.tail + 1) % SIZE

    async def step(
        self,
        *,
        issue: bool = False,
        reply: bool = False,
        error: bool = False,
        take: bool = False,
        invalidate: bool = False,
        restart: bool = False,
        reset: bool = False,
    ) -> None:
        dut = self.dut
        dut.i_rst.value = reset
        dut.i_sim_hold.value = 0
        dut.i_enable.value = not (invalidate or restart or reset)
        dut.i_wide_mode.value = self.wide
        dut.i_size_log2.value = 3
        dut.i_base.value = self.base
        dut.i_tail.value = self.tail
        dut.i_invalidate.value = invalidate
        dut.i_restart.value = restart
        dut.i_rd_ready.value = issue
        dut.i_desc_take.value = take
        dut.i_resp_valid.value = reply
        dut.i_resp_error.value = error
        tag, data, indices = self.pending or (0, 0, [])
        dut.i_resp_tag.value = tag
        dut.i_resp_rdata.value = (2**256 - 1) if error else data
        await ReadOnly()
        if reset:
            await FallingEdge(dut.i_clk)
            return

        assert int(dut.o_head.value) == self.head
        assert bool(dut.o_pending.value) == (self.pending is not None)
        assert bool(dut.o_desc_valid.value) == self.present
        assert not take or self.present
        if self.present:
            word0, flags = self.posted[self.head]
            actual = int(dut.o_desc_word0.value)
            assert int(dut.o_desc_word1.value) == flags
            status = desc_addr(self.base, self.head) + (12 if self.wide else 8)
            assert int(dut.o_desc_status_addr.value) == status
            if take:
                key = self.wide, self.head
                self.bins.accept(key)
                self.bins.check(key, actual, word0)
            else:
                assert actual == word0

        # The ordered prefix already supplied by memory determines the next
        # address. A partial line freed by a take still occupies its slot.
        cursor = (self.head + len(self.cached)) % SIZE
        live = set(self.cached.values())
        request = (
            cursor != self.tail
            and len(live) < 2
            and self.pending is None
            and not (invalidate or restart)
        )
        assert bool(dut.o_rd_valid.value) == request, (cursor, self.tail, self.cached)
        assert not issue or request
        if request:
            address = desc_addr(self.base, cursor) & ~31
            assert int(dut.o_rd_addr.value) == address
            grant = int(dut.o_rd_tag.value)
            assert grant in {0, 1} - live
            if issue:
                # Freeze both line data and eligibility at the handshake.
                eligible = [cursor]
                if cursor % 2 == 0 and cursor + 1 != self.tail:
                    eligible.append(cursor + 1)
                self.pending = grant, self.mem.read_line(address), eligible

        self.present = self.head in self.cached and not (take or invalidate or restart)
        if take:
            del self.cached[self.head]
            del self.posted[self.head]
            self.head = (self.head + 1) % SIZE
        if invalidate or restart:
            indices.clear()  # The reply is still owed but can authorize nothing.
            self.cached.clear()
            if restart:
                self.head = self.tail = 0
                self.posted.clear()
        if reply:
            assert self.pending is not None
            if not error:
                self.cached.update(dict.fromkeys(indices, tag))
            self.pending = None
        await FallingEdge(dut.i_clk)

    async def fetch(self) -> None:
        await self.step(issue=True)
        await self.step(reply=True)

    async def consume(self) -> None:
        await self.step()  # Registered head lookup.
        await self.step(take=True)


@cocotb.test()
async def ring_generations(dut: Any) -> None:
    """Check narrow and extended heads, stale line returns and odd-slot refetch."""
    bins = Bins(
        "desc_fetch", [(w, i) for w in (False, True) for i in (*range(8), 0, 1, 0, 1)]
    )
    Clock(dut.i_clk, 10, unit="ns").start()
    for wide in (False, True):
        ring = _Ring(dut, wide, bins)
        await ring.step(reset=True)
        await ring.step(reset=True)
        ring.post(1)
        await ring.step()  # Withhold a grant.
        await ring.step(issue=True)
        ring.post(1)  # The first read cannot supply the newly posted odd half.
        await ring.step(reply=True)
        await ring.fetch()
        await ring.consume()
        await ring.consume()

        ring.post(5)
        await ring.fetch()
        await ring.fetch()
        for _ in range(3):
            await ring.step()  # Both slots full with another line posted.
        await ring.consume()
        await ring.consume()
        await ring.step(issue=True)  # Descriptor 6 outstanding, 4 and 5 cached.
        ring.post(2)  # TAIL wraps to 1 on the invalidating edge.
        await ring.step(invalidate=True)
        ring.tail = ring.head
        ring.post(5)  # New contents at all five addresses, same tail.
        await ring.step()
        await ring.step(reply=True)  # Orphan after re-enable.
        await ring.step(issue=True)
        await ring.step(reply=True, error=True)
        await ring.fetch()
        await ring.fetch()
        await ring.consume()
        await ring.consume()
        await ring.fetch()
        for _ in range(3):
            await ring.consume()
        assert ring.head == ring.tail == 1

        ring.post(3)
        await ring.step(issue=True)
        await ring.step(invalidate=True, reply=True)
        await ring.fetch()
        await ring.consume()
        await ring.step(issue=True)
        await ring.step(restart=True)
        ring.base += 0x2000
        ring.post(2)
        await ring.step(reply=True)
        await ring.fetch()
        await ring.consume()
        await ring.consume()
        await ring.step()
        assert not ring.posted and ring.pending is None
    bins.report()
