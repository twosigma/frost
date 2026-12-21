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

"""Check a hart and DMA under fill, eviction and store pressure at the home."""

from collections import Counter
from collections.abc import Callable
from typing import Any

import cocotb

from cocotb_tests.cache.coherence_oracle import merge
from cocotb_tests.cache.l2_index import l2_alias
from cocotb_tests.cache.test_coherence_cbo_mgmt import FLUSH
from cocotb_tests.cache.test_coherence_cluster_fill_cycle import FillCycle
from cocotb_tests.cache.test_coherence_cluster_stress import BASE, DmaRequest

LINE = 64
SECTOR = 32
HOME_BYTES = 2 * 1024 * 1024
HOME_WAYS = 4
HOME_SETS = HOME_BYTES // (HOME_WAYS * LINE)
FILL_SLOTS = 8
L1D_ENDPOINTS = 8
STORE_RECORDS = 8
BORROWED_SLOTS = 3
WRITEBACK_SLOTS = 4
WORD_SLOT = 0
DWORD_SLOT = 1
WORD_MASK = (1 << 32) - 1
SECTOR_MASK = (1 << (8 * SECTOR)) - 1
PRESSURE_LIMIT = 256
DRAIN_LIMIT = 512
WORD_LOAD_LIMIT = 12


class ProductionHome(FillCycle):
    """Use the cluster peer drivers and sample overlapping resource use."""

    def __init__(self, dut: Any) -> None:
        """Track the reference line image and the pressure witnesses."""
        super().__init__(dut)
        self.expected: dict[int, int] = {}
        self.dirty: set[int] = set()
        self.replies: dict[int, int] = {}
        self.checked_dma_reads = 0
        self.watch_pressure = False
        self.peak_fills = 0
        self.peak_borrowed = 0
        self.peak_records = 0
        self.peak_writebacks = 0
        self.saturated_cycles = 0
        self.eviction_overlap_cycles = 0
        self.disjoint_hits = 0

    @property
    def borrowed(self) -> int:
        """Count live home store acquisitions on the nonzero hart endpoints."""
        return (self.get("o_live_stores") >> 1).bit_count()

    async def edge(self) -> None:
        """Sample accepted results and resource occupancy only outside reset."""
        in_reset = self.get("i_rst")
        if not in_reset and self.get("o_read_valid") and self.get("i_read_ready"):
            slot = self.get("o_read_id")
            assert slot not in self.replies and not self.get("o_read_error")
            self.replies[slot] = self.get("o_read_data")
        if not in_reset and self.watch_pressure:
            fills = int(self.dut.home.fill_live_q.value).bit_count()
            writebacks = int(self.dut.home.wb_frozen_q.value).bit_count()
            records = self.hget("store_count")
            borrowed = self.borrowed
            self.peak_fills = max(self.peak_fills, fills)
            self.peak_writebacks = max(self.peak_writebacks, writebacks)
            self.peak_records = max(self.peak_records, records)
            self.peak_borrowed = max(self.peak_borrowed, borrowed)
            if (fills, records, borrowed) == (
                FILL_SLOTS,
                STORE_RECORDS,
                BORROWED_SLOTS,
            ):
                self.saturated_cycles += 1
                self.eviction_overlap_cycles += writebacks == WRITEBACK_SLOTS
                if self.hget("path_take") and self.hget("path_id_q") == WORD_SLOT:
                    assert self.hget("path_clear_q")
                    assert self.hget("rd_store_blocked") & (1 << WORD_SLOT)
                    assert writebacks == WRITEBACK_SLOTS
                    self.disjoint_hits += 1
        await super().edge()

    def check_dma_read(self, dma: DmaRequest, data: int) -> None:
        """Compare every DMA grant against the exact sector image."""
        base = dma.sector & -LINE
        expected = self.expected[base] >> (8 * (dma.sector - base)) & SECTOR_MASK
        assert data == expected, (hex(dma.sector), hex(data), hex(expected))
        self.checked_dma_reads += 1

    def preload(self, lines: tuple[int, ...]) -> None:
        """Give each doubleword distinct data, including untouched bytes."""
        for line in lines:
            self.memory[line] = sum(
                self.pattern(line // 8 + word) << (64 * word)
                for word in range(LINE // 8)
            )
        self.expected = self.memory.copy()

    async def until(
        self, condition: Callable[[], int | bool], name: str, limit: int
    ) -> None:
        """Advance through at most the specified number of edges."""
        deadline = self.cycle + limit
        while not condition():
            assert self.cycle < deadline, f"cycle {self.cycle}: waiting for {name}"
            await self.step()

    async def push(
        self, address: int, data: int, mask: int = 0xFF, *, combine: bool = False
    ) -> None:
        """Use registered store credit and track exactly the enabled bytes."""
        assert address % 8 == 0
        await self.set(i_next_same=int(combine))
        await self.until(
            lambda: self.get("o_store_ready"), "store credit", PRESSURE_LIMIT
        )
        await self.step()
        await self.set(
            i_address=address, i_write_data=data, i_write_mask=mask, i_next_same=0
        )
        assert self.hget("store_push")
        assert bool(self.hget("store_combined")) == combine
        self.record_store(address, data, mask)
        line = address & -LINE
        offset = address - line
        self.expected[line] = merge(
            self.expected[line], data << (8 * offset), mask << offset
        )
        self.dirty.add(line)
        await self.step()
        await self.set(i_write_mask=0)

    async def offer_load(self, address: int, size: int, slot: int) -> None:
        """Offer a single ordinary load at the hart's cache interface."""
        await self.set(
            i_read_valid=1, i_address=address, i_read_size=size, i_read_id=slot
        )
        await self.step()
        await self.set(i_read_valid=0)

    def seats(self, address: int) -> int:
        """Return the number of active home requests seated on this fill."""
        live = int(self.dut.home.fill_live_q.value)
        for index in range(FILL_SLOTS):
            if (
                live >> index & 1
                and int(self.dut.home.fill_addr_q[index].value) == address
            ):
                return int(self.dut.home.fill_seat_count_q[index].value)
        return 0

    async def flush(self, address: int) -> None:
        """Wait for a block flush to finish writing its dirty bytes to memory."""
        await self.set(i_cmo_valid=1, i_cmo_kind=FLUSH, i_cmo_addr=address)
        await self.until(
            lambda: self.get("o_cmo_ready"), "flush admission", DRAIN_LIMIT
        )
        await self.step()
        await self.set(i_cmo_valid=0)
        await self.until(
            lambda: self.get("o_cmo_done"), "flush completion", DRAIN_LIMIT
        )
        await self.step()


@cocotb.test()
async def stores_and_disjoint_word_rmw_under_home_pressure(dut: Any) -> None:
    """Drain the store stream and check both words of a resident doubleword."""
    b = ProductionHome(dut)
    assert b.line == LINE and b.mem.fills == FILL_SLOTS
    assert b.mem.writebacks == WRITEBACK_SLOTS
    assert (
        len(dut.hart.live) == L1D_ENDPOINTS
        and len(dut.hart.store_valid) == STORE_RECORDS
    )
    assert len(dut.home.array_exclude) == HOME_WAYS
    assert 1 << len(dut.home.array.set_q) == HOME_SETS

    # Every DMA miss targets a different fully dirty set.
    cold_reads = tuple(BASE + 0x1000 + i * 0x800 for i in range(WRITEBACK_SLOTS))
    victims = tuple(
        tuple(
            l2_alias(line, line + way * HOME_BYTES, HOME_BYTES, addr_width=b.p)
            for way in range(1, HOME_WAYS + 1)
        )
        for line in cold_reads
    )
    stream = tuple(BASE + 0x4000 + LINE * index for index in range(STORE_RECORDS))
    borrowed_lines = stream[1 : 1 + BORROWED_SLOTS]
    hot = stream[-1]
    lines = (*stream, *cold_reads, *(line for group in victims for line in group))
    b.preload(lines)
    await b.reset()
    await b.until(
        lambda: int(dut.home.array_init_done.value), "home reset walk", HOME_SETS
    )
    for line in (hot, *(line for group in victims for line in group)):
        await b.push(line + 24, b.pattern(line))
        await b.until(
            lambda: not (b.get("o_pending_store") or b.get("o_live_stores")),
            "dirty line setup",
            DRAIN_LIMIT,
        )
    assert not b.mem.writes
    initial_stores = b.pushed
    initial_borrowed = b.coverage["borrowed_installs"]
    assert b.acks == b.installed == initial_stores

    # Delay refill responses to accumulate the stores and write responses to
    # keep all four dirty victims live until the overlapping load has completed.
    start = b.cycle
    b.watch_pressure = True
    b.hold_reads = b.hold_writes = True
    for index, line in enumerate(stream[:-1]):
        await b.push(line, b.pattern(index), mask=0xA5)
    await b.push(hot, 0x00CC00A5, mask=0x05)
    assert not b.get("o_store_ready")
    await b.until(
        lambda: b.borrowed == BORROWED_SLOTS and set(stream[:4]) <= b.read_addresses,
        "head and three borrowed fills",
        PRESSURE_LIMIT,
    )
    for agent_id, line in enumerate((*cold_reads, *borrowed_lines)):
        b.read(line, agent_id=agent_id)
    await b.until(
        lambda: (
            all(b.seats(line) == 2 for line in borrowed_lines)
            and set(cold_reads) <= b.read_addresses
            and len(b.mem.writes) == WRITEBACK_SLOTS
        ),
        "replacement fills and DMA readers seated behind borrowed stores",
        PRESSURE_LIMIT,
    )
    assert b.eviction_overlap_cycles, (
        "dirty evictions did not overlap full fills and stores",
        b.peak_fills,
        b.peak_records,
        b.peak_borrowed,
        b.peak_writebacks,
    )

    # A word load can read the high word while the low word's store is buffered.
    # The dependent masked write combines with that older store at full occupancy.
    expected_word = b.expected[hot] >> 32 & WORD_MASK
    word_issue = b.cycle
    await b.offer_load(hot + 4, size=2, slot=WORD_SLOT)
    await b.until(
        lambda: WORD_SLOT in b.replies, "disjoint word reply", WORD_LOAD_LIMIT - 1
    )
    word_cycles = b.cycle - word_issue
    word = b.replies[WORD_SLOT] >> 32 & WORD_MASK
    assert word == expected_word and b.disjoint_hits == 1
    assert b.borrowed == BORROWED_SLOTS and b.installed == initial_stores
    await b.push(hot, ((word ^ 0x59A3B7D1) & WORD_MASK) << 32, mask=0xF0, combine=True)
    assert b.hget("store_count") == STORE_RECORDS and b.borrowed == BORROWED_SLOTS

    # Reading both words still waits for the buffered writes to install.
    await b.offer_load(hot, size=3, slot=DWORD_SLOT)
    await b.step(WORD_LOAD_LIMIT)
    assert DWORD_SLOT not in b.replies and b.installed == initial_stores
    release = b.cycle
    assert release - start <= PRESSURE_LIMIT
    b.hold_reads = b.hold_writes = False
    await b.until(
        lambda: (
            not (
                b.get("o_pending_store")
                or b.get("o_live_stores")
                or b.dmas
                or b.mem.live
            )
            and DWORD_SLOT in b.replies
        ),
        "store, load and DMA drain",
        DRAIN_LIMIT,
    )
    b.watch_pressure = False
    assert b.replies[DWORD_SLOT] == b.expected[hot] & ((1 << 64) - 1)
    assert b.installed == b.acks == b.pushed == initial_stores + STORE_RECORDS + 1
    assert b.checked_dma_reads == len(cold_reads) + BORROWED_SLOTS
    borrowed_installs = b.coverage["borrowed_installs"] - initial_borrowed
    assert borrowed_installs >= BORROWED_SLOTS
    evicted = [op.address for op in b.mem.writes]
    assert len(evicted) == len(victims) and all(
        set(evicted) & set(group) for group in victims
    )
    dut._log.info(
        "Pressure: %d setup cycles, %d drain cycles, %d fill slots, %d store records, "
        "%d borrowed endpoints, %d dirty writebacks, %d fully occupied cycles, "
        "%d overlapping eviction cycles, %d borrowed installs, %d disjoint hits "
        "with a reply in %d cycles, %d store acknowledgements, %d store installs "
        "and %d DMA reads",
        release - start,
        b.cycle - release,
        b.peak_fills,
        b.peak_records,
        b.peak_borrowed,
        b.peak_writebacks,
        b.saturated_cycles,
        b.eviction_overlap_cycles,
        borrowed_installs,
        b.disjoint_hits,
        word_cycles,
        b.acks - initial_stores,
        b.installed - initial_stores,
        b.checked_dma_reads,
    )

    # Read every byte coherently, then flush and compare the backing image too.
    for line in lines:
        b.read(line, agent_id=0)
        b.read(line + SECTOR, agent_id=1)
        await b.until(lambda: not b.dmas, "final DMA readback", DRAIN_LIMIT)
        if line in b.dirty:
            await b.flush(line)
    assert b.memory == b.expected
    assert Counter(op.address for op in b.mem.writes) == Counter(b.dirty)
    assert b.checked_dma_reads == len(cold_reads) + BORROWED_SLOTS + 2 * len(lines)
    dut._log.info(
        "Readback: %d complete lines, %d dirty lines written once",
        len(lines),
        len(b.dirty),
    )
