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

"""Exercise store resource pressure through the production home."""

from random import Random
from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_cbo_mgmt import FLUSH, CmoCluster, word
from cocotb_tests.cache.test_coherence_cluster import Cluster
from cocotb_tests.cache.test_coherence_home import CTAG_BITS, unpack


@cocotb.test()
async def frozen_victims_release_and_probe_progress(dut: Any) -> None:
    """Drain ordered stores and a load with both victim slots occupied."""
    b = Cluster(dut)
    await b.reset()
    a = 0x80000000
    for offset, value in ((0, 0x11), (64, 0x22)):
        await b.store(a + offset, value)
        await b.wait("o_pending_store", 0)
    await b.tick(20)
    await b.set(i_hold_wa=1, i_hold_release=1)
    await b.store(a + 128, 0x33)
    await b.store(a + 192, 0x44)
    for _ in range(500):
        if int(dut.hart.wb_live.value) == 3 and not b.get("o_pending_store"):
            break
        await b.tick()
    else:
        raise AssertionError("both dirty victim slots did not become occupied")
    assert b.get("o_live_stores").bit_count() == 2
    await b.store(a + 256, 0x55)
    await b.store(a + 320, 0x66)
    await b.set(
        i_address=a + 384,
        i_read_valid=1,
        i_read_kind=0,
        i_read_id=0,
        i_read_size=3,
        i_read_ready=0,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.tick(80)
    assert not b.get("o_read_valid") and b.get("o_pending_store")
    assert int(dut.hart.wb_live.value) == 3
    await b.set(i_hold_release=0)
    await b.tick(20)
    assert await b.dma(a + 128) & ((1 << 64) - 1) == 0x33
    assert int(dut.hart.wb_live.value) == 3
    await b.set(i_hold_wa=0)
    await b.wait("o_read_valid")
    assert not b.get("o_read_error") and b.get("o_read_data") == 0
    await b.set(i_read_ready=1)
    await b.tick()
    await b.set(i_read_ready=0)
    await b.wait("o_pending_store", 0)
    assert await b.dma(a + 256) & ((1 << 64) - 1) == 0x55
    assert await b.dma(a + 320) & ((1 << 64) - 1) == 0x66
    assert await b.dma(a) & ((1 << 64) - 1) == 0x11
    assert await b.dma(a + 64) & ((1 << 64) - 1) == 0x22


class Pressure(CmoCluster):
    """Count transfers at the L1D and home with bounded memory delays."""

    def __init__(self, dut: Any) -> None:
        """Keep the memory schedule independent of the runner's random seed."""
        super().__init__(dut)
        self.rng = Random(0xC0ED)
        self.acks = 0
        self.installs: list[tuple[int, int]] = []
        self.reads: list[tuple[int, int, int]] = []
        self.wa: list[tuple[int, int]] = []
        self.grants: list[tuple[int, int, int]] = []
        self.releases: list[tuple[int, ...]] = []

    def check_pressure(self, dma_addr: int) -> None:
        """Witness full victims and a borrowed, unfinished store on each release."""
        h = self.dut.hart
        assert self.get("wa_valid") and self.get("wa_ready")
        assert int(h.wb_live.value) == self.get("o_held_puts") == 3
        borrowed = self.get("o_live_stores") & int(h.live.value) & ~1
        assert borrowed & int(h.ld_store_q.value) & ~int(h.ld_done_q.value)
        assert self.get("o_pending_store") and h.pending_miss_q.value
        if not self.wa:
            assert int(h.rd_valid_q.value) & int(h.rd_miss_q.value) & (1 << 2)
            assert h.load_grant_waiting.value and not self.reads
        self.dut._log.info(
            "cycle %d DMA %#x, borrowed %#x, victims full, head %#x, load waiting %d",
            self.cycle,
            dma_addr,
            borrowed,
            int(h.pending_addr_q.value),
            int(h.load_grant_waiting.value),
        )

    async def tick(self, count: int = 1) -> None:
        """Return the two held credits separately on competing DMA grants."""
        h = self.dut.hart
        for _ in range(count):
            self.read_delay = self.rng.randint(5, 17)  # writes take 31 cycles
            hold_again = False
            if not self.get("i_rst"):
                self.acks += self.get("o_write_done")
                if h.store_pop.value:
                    self.installs.append((self.cycle, int(h.pending_addr_q.value)))
                if self.get("o_read_valid") and self.get("i_read_ready"):
                    assert not self.get("o_read_error")
                    self.reads.append(
                        (self.cycle, self.get("o_read_id"), self.get("o_read_data"))
                    )
                if self.get("o_agent_g_valid") and self.get("i_agent_g_ready"):
                    _, q, tid, addr, _, error, _ = unpack(
                        self.get("o_agent_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS)
                    )
                    assert not error
                    self.grants.append((q, tid, addr))
                    if self.get("i_hold_wa"):
                        self.check_pressure(addr)
                        hold_again = not self.wa
                        await self.set(i_hold_wa=0)
                if self.get("o_agent_u_valid") and self.get("i_agent_u_ready"):
                    self.releases.append(unpack(self.get("o_agent_u"), (9, 6, self.p)))
                if (
                    self.get("wa_valid")
                    and self.get("wa_ready")
                    and not self.get("i_hold_wa")
                ):
                    ack = unpack(self.get("ack"), (1, 1, 1, self.p, 1, 6, 1))
                    assert not ack[-1]
                    self.wa.append((self.cycle, ack[3]))
            await super().tick()
            if hold_again:
                await self.set(i_hold_wa=1)


@cocotb.test()
async def borrowed_store_dma_progress(dut: Any) -> None:
    """Free frozen victims beside DMA, then drain a demand and two stores."""
    b = Pressure(dut)
    await b.reset()
    base = 0x80000000
    lines = [base + 64 * n for n in range(7)]
    for i, addr in enumerate(lines):
        b.preload(addr, i + 1)
    # Each pair fills the same two sets. The first replacements freeze both
    # victims. Let the endpoints release so a new store can borrow one.
    for i, addr in enumerate(lines[:4]):
        if i == 2:
            await b.set(i_hold_wa=1)
        await b.store(addr, i + 1)
        await b.wait("o_pending_store", 0)
        await b.wait("o_live_stores", 0)
    await b.store(lines[4], 5)
    await b.store(lines[5], 6)
    await b.set(
        i_address=lines[6], i_read_valid=1, i_read_size=3, i_read_id=2, i_read_ready=1
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.tick(80)
    assert not b.reads and len(b.installs) == 4
    dma = [base + 0x2000 + 64 * n for n in range(4)]
    # The first grant returns one slot to the waiting demand. Its dirty
    # victim fills that slot again before the second grant returns the last
    # original WA to the still-blocked head store.
    for i, addr in enumerate(dma):
        b.preload(addr, i + 8)
        expected = b.memory[addr] & ((1 << 256) - 1)
        assert await b.dma(addr) == expected

    # Budget from the first credit, independent of setup and the final
    # flushes. Include the whole DMA train and look for late duplicates.
    assert len(b.wa) >= 2
    deadline = b.wa[0][0] + 320
    assert b.cycle < deadline
    await b.set(i_agent_g_ready=1, i_agent_u_ready=1)
    await b.tick(deadline - b.cycle)
    dut._log.info("WA %s, read %s, installs %s", b.wa, b.reads, b.installs)
    assert not b.get("o_pending_store") and not b.get("o_live_stores")
    assert not dut.hart.live.value and not dut.hart.wb_live.value
    assert b.acks == 6 and [addr for _, addr in b.installs] == lines[:6]
    assert len(b.reads) == 1 and b.reads[0][1:] == (2, word(7, 0))
    assert b.wa[0][0] < b.reads[0][0] and b.wa[1][0] < b.installs[4][0]
    assert sorted(addr for _, addr in b.wa[:2]) == lines[:2]
    assert sorted(addr for _, addr in b.wa) == lines[:4]
    assert [addr for _, _, addr in b.grants] == dma and b.grants == b.releases
    for addr in lines[:6]:
        await b.cmo(FLUSH, addr)
    for i, addr in enumerate(lines + dma):
        expected_words = [word(i + 1, d) for d in range(8)]
        if i < 6:
            expected_words[0] = i + 1
        b.expect_memory(addr, expected_words)
