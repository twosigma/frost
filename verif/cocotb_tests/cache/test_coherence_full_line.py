#    Copyright (c) 2026 John Goodacre.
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

"""Full-line stores through the L1D and the home (see the cache README).

Each stream test drives scalar stores the way the store queue launches them: on the
cycle after the readiness they use, at the store queue's cadence, with
i_write_more set while another committed store follows. A 64-byte block that
the stores cover completely acquires with GetMZero and installs without a
memory read. A partial block fills as before. The stream tests check final
values through the L1D and the agent port. The directed pair case checks
both installation edges and a queued reader before any reload.
The ordering tests exercise flushes and zero completions through the cluster harness.
"""

import os
import random
from collections import Counter
from typing import Any

import cocotb
import pytest

from cocotb_tests.cache.sector_race import RaceCluster

from cocotb_tests.cache.fence_pair import (
    STORES,
    UPPER,
    X,
    Z,
    PairTrace,
    backing,
    check_words,
)
from cocotb_tests.cache.test_coherence_cbo_zero import BLOCK, ZeroCluster, line_pattern
from cocotb_tests.cache.test_coherence_cluster_fill_cycle import take_response
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

MASK64 = (1 << 64) - 1


def dword(seed: int, offset: int) -> int:
    """Return a nonzero store value for a block offset."""
    return (
        0x0123456789ABCDEF ^ (seed * 0x9E3779B97F4A7C15) ^ (offset * 0x0101)
    ) & MASK64


class FullCluster(ZeroCluster):
    """Drive store streams and track the expected memory image."""

    def __init__(self, dut: Any) -> None:
        """Track each dword's expected value beside the cbo.zero counters."""
        super().__init__(dut)
        self.expect: dict[int, int] = {}
        self.dones = 0
        self.pushes = 0
        # (cycle, endpoint, opcode, address, mask) of each accepted request.
        self.requests: list[tuple[int, int, int, int, int]] = []

    async def tick(self, count: int = 1) -> None:
        """Advance, counting write completions."""
        for _ in range(count):
            if not self.get("i_rst"):
                if self.get("o_write_done"):
                    self.dones += 1
                accepted = int(self.dut.hart_d_valid.value) & int(
                    self.dut.hart_d_ready.value
                )
                for ep in range(len(self.dut.hart_d_valid)):
                    if accepted >> ep & 1:
                        width = self.p + 312 + CTAG_BITS
                        bits = (int(self.dut.hart_d.value) >> (width * ep)) & (
                            (1 << width) - 1
                        )
                        fields = unpack(
                            bits, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
                        )
                        self.requests.append(
                            (self.cycle, ep, fields[0], fields[2], fields[5])
                        )
            await super().tick()

    def preload(self, block: int, seed: int) -> None:
        """Fill the block's memory lines and record the old dwords."""
        super().preload(block, seed)
        for offset in range(0, BLOCK, 8):
            address = block + offset
            line = address & -self.line
            self.expect[address] = (
                self.memory[line] >> (8 * (address - line))
            ) & MASK64

    async def stream(
        self,
        stores: list[tuple[int, int, int]],
        gap: int = 3,
        more: bool = True,
        more_last: bool = False,
        gaps: list[int] | None = None,
    ) -> None:
        """Launch scalar stores as the store queue does.

        A store writes on the cycle after a cycle with readiness, at least gap
        cycles (gaps[index] when given) after the previous store, with
        i_write_more set when another store of the list follows and more is
        set. more_last also sets it on the last store, as when the store queue
        flushes the uncommitted stores that the hint counted.
        """
        index = 0
        ready_prev = 0
        since = gaps[0] if gaps else gap

        def claim(nxt: int) -> int:
            """Return the store queue's claim that store nxt combines into store nxt - 1."""
            return int(
                more
                and 0 < nxt < len(stores)
                and stores[nxt][0] & -32 == stores[nxt - 1][0] & -32
            )

        while index < len(stores):
            write = ready_prev and since >= (gaps[index] if gaps else gap)
            if write:
                address, value, mask = stores[index]
                await self.set(
                    i_address=address,
                    i_write_data=value,
                    i_write_mask=mask,
                    i_write_atomic=0,
                    i_write_sc=0,
                    i_write_zero=0,
                    i_write_more=int(more and (index + 1 < len(stores) or more_last)),
                    i_next_same=claim(index + 1),
                    i_write_tag=7,
                )
            else:
                await self.set(i_write_mask=0, i_write_more=0, i_next_same=claim(index))
            ready_now = self.get("o_store_ready")
            await self.tick()
            if write:
                for byte in range(8):
                    if mask >> byte & 1:
                        base = address & -8
                        old = self.expect.get(base, 0)
                        shift = 8 * byte
                        new_byte = (value >> shift) & 0xFF
                        self.expect[base] = (old & ~(0xFF << shift)) | (
                            new_byte << shift
                        )
                self.pushes += 1
                index += 1
                since = 1
            else:
                since += 1
            ready_prev = ready_now
        await self.set(i_write_mask=0, i_write_more=0, i_next_same=0)

    async def drain(self) -> None:
        """Wait until every store record installs and every store completed."""
        await self.wait("o_pending_store", 0, limit=4000)
        await self.tick(4)
        assert self.dones == self.pushes, f"{self.dones} dones for {self.pushes} stores"

    async def check(self, block: int) -> None:
        """Compare every dword of a block, through the L1D and the agent."""
        expect = {
            offset: self.expect.get(block + offset, 0) for offset in range(0, BLOCK, 8)
        }
        await self.check_block(block, expect)


def block_stores(
    block: int, seed: int, offsets: range | list[int] = range(0, BLOCK, 8)
) -> list[tuple[int, int, int]]:
    """Return dword stores of a block at the given offsets."""
    return [(block + offset, dword(seed, offset), 0xFF) for offset in offsets]


class FullRace(FullCluster, RaceCluster):
    """Record home and installation edges during directed DMA races."""


@cocotb.test()
async def partial_stream_preserves_independent_lookahead(dut: Any) -> None:
    """Overlap two partial blocks while preserving every untouched byte."""
    for more_last in (False, True):
        b = FullCluster(dut)
        await b.reset()
        await b.tick(2500)
        b.read_delay = 80
        blocks = [0x80180000, 0x80180040]
        for n, block in enumerate(blocks):
            b.preload(block, 0x70 + n)
        stores = [
            store
            for n, block in enumerate(blocks)
            for store in block_stores(block, 0x90 + n, range(0, 48, 8))
        ]
        await b.stream(stores, gap=1, more_last=more_last)
        await b.drain()
        if b.line == 64 and len(dut.hart_d_valid) >= 3:
            addresses = [request[3] for request in b.requests]
            assert addresses[:2] == blocks, (
                "independent block was delayed by its sibling: "
                f"{[hex(address) for address in addresses]}"
            )
        for block in blocks:
            await b.check(block)


@cocotb.test()
async def full_blocks_read_no_memory(dut: Any) -> None:
    """Fully written blocks install without a memory read, at both cadences."""
    b = FullCluster(dut)
    await b.reset()
    blocks = [0x80010000 + 0x400 * n for n in range(6)]
    for n, block in enumerate(blocks):
        b.preload(block, 0x10 + n)
    for n, block in enumerate(blocks[:3]):
        await b.stream(block_stores(block, n), gap=3)
    await b.stream(
        [
            s
            for n, block in enumerate(blocks[3:])
            for s in block_stores(block, 0x40 + n)
        ],
        gap=1,
    )
    await b.drain()
    for block in blocks:
        assert b.reads_of(block) == 0, f"{block:#x} read {b.reads_of(block)} times"
    if b.line == 64:
        assert b.twin_installs >= len(blocks)
    for block in blocks:
        await b.check(block)


@cocotb.test()
async def without_hint_blocks_fill(dut: Any) -> None:
    """Without i_write_more the head seals early; the blocks fill and stay correct."""
    b = FullCluster(dut)
    await b.reset()
    block = 0x80020000
    b.preload(block, 3)
    await b.stream(block_stores(block, 7), gap=3, more=False)
    await b.drain()
    assert b.reads_of(block) > 0
    await b.check(block)


@cocotb.test()
async def partial_and_reversed_blocks_fill(dut: Any) -> None:
    """Partial blocks and an upper-first block keep their unwritten bytes."""
    b = FullCluster(dut)
    await b.reset()
    partial = [0x80030000 + 0x400 * n for n in range(3)]
    reversed_block = 0x80031000
    byte_block = 0x80032000
    for n, block in enumerate(partial + [reversed_block, byte_block]):
        b.preload(block, 0x60 + n)
    # 48 bytes; a full lower sector only; the upper sector only.
    await b.stream(block_stores(partial[0], 1, range(0, 48, 8)))
    await b.stream(block_stores(partial[1], 2, range(0, 32, 8)))
    await b.stream(block_stores(partial[2], 3, range(32, 64, 8)))
    await b.stream(block_stores(reversed_block, 4, list(range(56, -8, -8))))
    # Every byte but one, with byte stores in the last dword.
    stores = block_stores(byte_block, 5, range(0, 56, 8))
    stores += [
        (byte_block + 56 + i, (dword(5, 56 + i) << (8 * i)) & MASK64, 1 << i)
        for i in range(7)
    ]
    await b.stream(stores, gap=1)
    await b.drain()
    # With 64-byte lines every partial block fills; with 32-byte lines only
    # the lines with an unwritten byte do.
    filled = partial + [byte_block] if b.line == 64 else [partial[0], byte_block]
    for block in filled:
        assert b.reads_of(block) > 0, f"{block:#x}"
    for block in partial + [reversed_block, byte_block]:
        await b.check(block)


@cocotb.test()
async def loads_between_stores(dut: Any) -> None:
    """Check that loads of a block between its stores see program order."""
    b = FullCluster(dut)
    await b.reset()
    for n in range(4):
        block = 0x80040000 + 0x400 * n
        b.preload(block, 0x80 + n)
        stores = block_stores(block, 0x90 + n)
        split = 1 + 2 * n
        await b.stream(stores[:split])
        # A written dword reads its store; an unwritten one its old value.
        for offset in (0, 8 * split, 56):
            got = await b.read(block + offset)
            assert got == b.expect[block + offset], f"{block + offset:#x}: {got:#x}"
        await b.stream(stores[split:])
        await b.drain()
        await b.check(block)


@cocotb.test()
async def dma_meets_the_block(dut: Any) -> None:
    """DMA reads and writes of the block during and after its full-line stores.

    A DMA write ordered after the block's GetMZero merges over the stores'
    bytes; one ordered before it is overwritten by them. Without a memory read
    the block was acquired without a fill, so a DMA write to it must come after
    the stores, and its bytes must survive.
    """
    b = FullRace(dut)
    await b.reset()
    nofill = 0
    for prior_read in (False, True):
        for delay in range(64):
            block = 0x80050000 + 0x400 * (delay + 64 * int(prior_read))
            b.preload(block, 0xA0 + delay)
            written = line_pattern(32, 0x5A + delay)
            stores = block_stores(block, 0xB0 + delay)
            if prior_read:
                await b.stream(stores[:4])
                old = sum(b.expect[block + 32 + 8 * i] << (64 * i) for i in range(4))
                assert await b.dma(block + 32) == old
                await b.stream(stores[4:])
            else:
                await b.stream(stores)
            await b.tick(delay)
            await b.dma(block + 32, written)
            await b.drain()
            await b.finish_race()
            sectors = [
                sum(b.expect[block + offset + 8 * i] << (64 * i) for i in range(4))
                for offset in (0, 32)
            ]
            expected = b.images(
                block + 32,
                sectors[1],
                written,
                read=False,
                label="with read" if prior_read else "without read",
            )
            if b.reads_of(block) == 0:
                nofill += 1
                assert expected == {written}, (
                    f"delay {delay}: the stores were performed after the DMA write"
                )
            await b.check_images(block, {0: {sectors[0]}, 32: expected})
    assert nofill > 0
    dut._log.info("Home order %s", b.bins)


@cocotb.test()
async def stale_and_dirty_copies(dut: Any) -> None:
    """Check that a Shared copy upgrades through GetMZero and a Modified block takes hits."""
    b = FullCluster(dut)
    await b.reset()
    shared = 0x80060000
    dirty = 0x80061000
    b.preload(shared, 0xC1)
    b.preload(dirty, 0xC2)
    assert await b.read(shared) == b.expect[shared]
    assert await b.read(shared + 40) == b.expect[shared + 40]
    await b.stream([(dirty + 8, 0x55, 0xFF), (dirty + 40, 0x66, 0xFF)], more=False)
    await b.drain()
    await b.stream(block_stores(shared, 0xD1) + block_stores(dirty, 0xD2), gap=1)
    await b.drain()
    await b.check(shared)
    await b.check(dirty)


@cocotb.test()
async def streams_through_evictions(dut: Any) -> None:
    """Long copy-like streams over many blocks evict dirty blocks and refill."""
    b = FullCluster(dut)
    await b.reset()
    blocks = [0x80070000 + 0x40 * n for n in range(48)]
    for n, block in enumerate(blocks):
        b.preload(block, 0xE0 + n)
    for start in range(0, len(blocks), 8):
        stores: list[tuple[int, int, int]] = []
        for n, block in enumerate(blocks[start : start + 8]):
            offsets = range(0, BLOCK, 8) if (start + n) % 5 else range(0, 40, 8)
            stores += block_stores(block, 0xF0 + start + n, offsets)
        await b.stream(stores, gap=1 + start % 3)
    await b.drain()
    for block in blocks:
        await b.check(block)


class ServiceCluster(FullCluster):
    """Count the home's service-instrumented DMA acceptance pulses."""

    def __init__(self, dut: Any) -> None:
        """Start with no observed DMA acceptances."""
        super().__init__(dut)
        self.dma_accepts = 0

    async def tick(self, count: int = 1) -> None:
        """Sample the registered acceptance pulse after each cycle."""
        for _ in range(count):
            await super().tick()
            # dma_accepted sits immediately above the original write costs.
            self.dma_accepts += (self.get("o_l2_write_perf") >> 8) & 1


@cocotb.test()
async def stream_cycles_with_and_without_hint(dut: Any) -> None:
    """Time each hint workload and check the data in the paired service builds."""
    service = os.environ.get("FROST_FULL_LINE_SERVICE_COUNTERS")
    b = FullCluster(dut) if service is None else ServiceCluster(dut)
    await b.reset()
    # A large home clears its tags one set per cycle after reset.
    await b.tick(2500)
    b.read_delay = 60
    results = []
    unchecked = []
    checked = 0
    blocks_per_stream = 32
    for more in (False, True):
        for gap in (3, 1):
            base = 0x80100000 + (0x10000 if more else 0) + (0x8000 if gap == 1 else 0)
            blocks = [base + 0x40 * n for n in range(blocks_per_stream)]
            stores = [s for n, blk in enumerate(blocks) for s in block_stores(blk, n)]
            start = b.cycle
            twins = b.twin_installs
            reads = len(b.memory_reads)
            await b.stream(stores, gap=gap, more=more)
            await b.drain()
            results.append(
                f"more={int(more)} gap={gap} cycles={b.cycle - start} "
                f"twins={b.twin_installs - twins} reads={len(b.memory_reads) - reads}"
            )
            unchecked.extend(blocks)
    # Word stores: sixteen per block.
    for gap in (3, 1):
        base = 0x80140000 + (0x8000 if gap == 1 else 0)
        blocks = [base + 0x40 * n for n in range(blocks_per_stream)]
        stores = [
            (
                blk + 4 * i,
                (dword(n, 4 * i) << (32 * (i % 2))) & MASK64,
                0xF << (4 * (i % 2)),
            )
            for n, blk in enumerate(blocks)
            for i in range(16)
        ]
        start = b.cycle
        twins = b.twin_installs
        reads = len(b.memory_reads)
        await b.stream(stores, gap=gap, more=True)
        await b.drain()
        results.append(
            f"words gap={gap} cycles={b.cycle - start} "
            f"twins={b.twin_installs - twins} reads={len(b.memory_reads) - reads}"
        )
        for blk in blocks[:2]:
            await b.check(blk)
            checked += 1
        unchecked.extend(blocks[2:])

    if isinstance(b, ServiceCluster):
        for blk in unchecked:
            await b.check(blk)
            checked += 1
        await b.drain()
        await b.tick(32)
        assert not b.responses and not any(
            b.get(signal)
            for signal in (
                "o_mem_req_valid",
                "o_read_valid",
                "o_agent_g_valid",
                "o_agent_u_valid",
            )
        ), "store stream left requests or responses pending"
        expected_blocks = 6 * blocks_per_stream
        assert checked == expected_blocks, (
            f"checked {checked} of {expected_blocks} blocks"
        )
        expected_accepts = 2 * expected_blocks if service == "1" else 0
        assert b.dma_accepts == expected_accepts, (
            f"home DMA service pulses {b.dma_accepts} != {expected_accepts}"
        )
        dut._log.info(
            "FULL_LINE_SERVICE enabled=%s blocks_checked=%d dma_accepted=%d",
            service,
            checked,
            b.dma_accepts,
        )
    for line in results:
        dut._log.info("FULL_LINE_PERF %s", line)


class HoldCluster(FullCluster):
    """Count the L1D's gather, pair and claim states before each edge."""

    def __init__(self, dut: Any) -> None:
        """Start every count at zero."""
        super().__init__(dut)
        self.seen: Counter[str] = Counter()

    def terms(self) -> dict[str, int]:
        """Return the hold and claim terms of this cycle, before its edge."""
        l1d = self.dut.hart
        records = len(l1d.store_valid)
        count = int(l1d.store_count.value)
        head = int(l1d.store_head_index.value)
        grow = int(l1d.gather_grow.value)
        wait = int(l1d.gather_pair_wait.value)
        push = int(l1d.store_push.value)
        youngest = (head + count - 1) % records
        lower = (head + count - 2) % records
        # A look-ahead candidate (never the head) held by the gather window
        # or by a pair wait.
        look_held = (
            int(l1d.gather_open.value) and count >= 2 and grow >> youngest & 1
        ) or (int(l1d.pair_open.value) and count >= 3 and wait >> lower & 1)
        return {
            "hold_head": int(l1d.gather_hold_head.value),
            "hold_next": int(l1d.gather_hold_next.value),
            "pair_wait": int(wait != 0 and int(l1d.pair_open.value)),
            "early_pair": int(
                count == 2
                and wait >> head & 1
                and int(l1d.pair_open.value)
                and int(l1d.store_seal.value)
            ),
            "look_held": int(bool(look_held)),
            "claim_gap": int(int(l1d.merge_claim.value) and not push),
            "merge_four": int(push and count == records),
            "claim_three": int(
                push
                and int(l1d.merge_claim.value)
                and count == records - 1
                and l1d.store_buffer.o_ready.value
            ),
            "pair_acquire": int(l1d.store_acquire.value)
            & int(l1d.pair_acquire_q.value),
        }

    async def tick(self, count: int = 1) -> None:
        """Advance, counting the terms on every cycle out of reset."""
        for _ in range(count):
            if not self.get("i_rst"):
                self.seen.update(self.terms())
            await super().tick()


@cocotb.test()
async def upper_burst_starts_lower_lookup(dut: Any) -> None:
    """Start the lookup before a pair fills and require both masks for GetMZero."""
    for complete in (True, False):
        b = HoldCluster(dut)
        await b.reset()
        if b.line != 64:
            return
        block = 0x801C0000
        b.preload(block, 0x52)
        stores = block_stores(block, 0xA3)
        if complete:
            await b.stream(stores, gap=1)
        else:
            # The same two claims start the lookup. Delay the next write
            # beyond LookupWait and leave the last dword untouched.
            await b.stream(stores[:-1], gaps=[1] * 6 + [6])
        await b.drain()
        assert b.seen["early_pair"], dict(b.seen)
        assert b.seen["pair_acquire"] == int(complete)
        assert b.reads_of(block) == int(not complete)
        await b.check(block)


def mixed_block_stores(
    rng: random.Random, block: int, seed: int, kind: int
) -> list[tuple[int, int, int]]:
    """Return the stores of one block as memset, memcpy or a partial copy issue them.

    Kinds: 0 dwords over the block; 1 words over the block; 2 the first one to
    seven dwords; 3 an unaligned copy (bytes up to a dword boundary, dwords,
    then bytes) that leaves bytes at both ends; 4 dwords upper sector first.
    """
    if kind == 0:
        return block_stores(block, seed)
    if kind == 1:
        return [
            (
                block + o,
                (dword(seed, o) << (32 * (o >> 2 & 1))) & MASK64,
                0xF << (o & 4),
            )
            for o in range(0, BLOCK, 4)
        ]
    if kind == 2:
        return block_stores(block, seed, range(0, 8 * rng.randrange(1, 8), 8))
    if kind == 3:
        start = rng.randrange(1, 8)
        end = BLOCK - rng.randrange(1, 8)
        stores = []
        offset = start
        while offset < end:
            if offset % 8 == 0 and offset + 8 <= end:
                stores.append((block + offset, dword(seed, offset), 0xFF))
                offset += 8
            else:
                lane = offset % 8
                value = (dword(seed, offset) << (8 * lane)) & MASK64
                stores.append((block + offset, value, 1 << lane))
                offset += 1
        return stores
    return block_stores(block, seed, list(range(32, 64, 8)) + list(range(0, 32, 8)))


@cocotb.test()
async def irregular_streams_and_claims(dut: Any) -> None:
    """Check copy- and memset-like streams with irregular gaps and partial last lines.

    The store queue can maintain a claim across a gap. When the buffer
    fills, claimed writes combine into the youngest record. Every byte
    is checked through the L1D and the agent.
    """
    b = HoldCluster(dut)
    await b.reset()
    rng = random.Random(0x5EED)
    blocks = [0x80200000 + 0x40 * n for n in range(60)]
    stores: list[tuple[int, int, int]] = []
    for n, block in enumerate(blocks):
        b.preload(block, 0x300 + n)
        stores += mixed_block_stores(rng, block, 0x500 + n, rng.randrange(5))
    gaps = [rng.choice((1, 1, 1, 2, 2, 3, 4, 5, 7)) for _ in stores]
    for start in range(0, len(stores), 97):
        await b.stream(stores[start : start + 97], gaps=gaps[start : start + 97])
    await b.drain()
    # Counted before the checks, whose reads refill blocks the small home evicted.
    nofill = sum(1 for block in blocks if b.reads_of(block) == 0)
    for block in blocks:
        await b.check(block)
    dut._log.info(
        "FULL_LINE_IRREGULAR nofill=%d/%d %s", nofill, len(blocks), dict(b.seen)
    )
    required = ["claim_gap", "hold_head"]
    # With 64-byte home lines the buffer fills and full pairs acquire.
    # With 32-byte lines each full sector acquires on its own.
    if b.line == 64:
        required += ["merge_four", "claim_three", "pair_acquire"]
        assert nofill > 0
    for term in required:
        assert b.seen[term], f"irregular streams missed {term}: {dict(b.seen)}"


@cocotb.test()
async def flushed_hint_closes_the_window(dut: Any) -> None:
    """Check that a hint whose stores never come holds a record only for its window.

    The store queue counts uncommitted stores in its hint; a flush removes
    them, so the hinted write is the last. The record seals once the window
    closes and installs; the block's remaining stores come later, unhinted.
    """
    b = HoldCluster(dut)
    await b.reset()
    cases = ((3, 0), (4, 1), (6, 2), (4, 5), (7, 9), (5, 30))
    for n, (count, idle) in enumerate(cases):
        block = 0x80300000 + 0x400 * n
        b.preload(block, 0x400 + n)
        await b.stream(
            block_stores(block, n, range(0, 8 * count, 8)), gap=1, more_last=True
        )
        await b.tick(idle)
        await b.stream(
            block_stores(block, 0x40 + n, range(8 * count, BLOCK, 8)),
            gap=5,
            more=False,
        )
        await b.drain()
        await b.check(block)
    assert b.seen["hold_head"], f"no gather hold: {dict(b.seen)}"


def reset_scenarios(base: int) -> dict[str, list[tuple[int, int, int]]]:
    """Return store prefixes that leave a gathering head, a pair hold and a held look-ahead."""
    return {
        "gather": block_stores(base, 1, range(0, 24, 8)),
        "pair": block_stores(base, 2, range(0, 48, 8)),
        "lookahead": block_stores(base, 3, range(0, 16, 8))
        + block_stores(base + 0x400, 4, range(0, 48, 8)),
    }


@cocotb.test()
async def reset_during_holds(dut: Any) -> None:
    """Check a reset with a gathering head, a pair hold and a held look-ahead candidate.

    Each prefix ends with the hint set, and the reset comes zero to two cycles
    later, inside the window. After the reset a full block installs without
    a memory read and every byte of it is right; the RTL assertions hold.
    """
    at_reset: Counter[str] = Counter()
    for n, name in enumerate(("gather", "pair", "lookahead")):
        for delay in range(3):
            b = HoldCluster(dut)
            await b.reset()
            base = 0x80400000 + 0x2000 * (3 * n + delay)
            b.preload(base, 0x600 + n)
            b.preload(base + 0x400, 0x610 + n)
            await b.stream(reset_scenarios(base)[name], gap=1, more_last=True)
            await b.tick(delay)
            terms = b.terms()
            at_reset.update({f"{name}:{k}": v for k, v in terms.items()})
            fresh = HoldCluster(dut)
            await fresh.reset()
            block = base + 0x1000
            fresh.preload(block, 0x620 + n)
            await fresh.stream(block_stores(block, 0x630 + 3 * n + delay), gap=1)
            await fresh.drain()
            reads = fresh.reads_of(block)
            assert reads == 0, f"{name} {delay}: {reads} reads after the reset"
            await fresh.check(block)
    dut._log.info("FULL_LINE_RESET %s", dict(at_reset))
    # Pair waits exist only with 64-byte home lines.
    wanted = ["gather:hold_head"]
    if len(dut.i_mem_resp_data) == 512:
        wanted += ["pair:pair_wait", "lookahead:look_held"]
    for term in wanted:
        assert at_reset[term], f"no reset with {term}: {dict(at_reset)}"


class PairCluster(FullCluster):
    """Run the store stream with just the response for Z held out of service."""

    def __init__(self, dut: Any, reader: bool) -> None:
        """Use the same DMA identity as Cluster.dma."""
        super().__init__(dut)
        self.trace = PairTrace(dut, dut.hart, dut.home, reader, 13)
        self.memory = {block: backing(block) for block in (X, Z & -64)}

    async def tick(self, count: int = 1) -> None:
        """Keep all eligible replies flowing, as in the delayed fill test."""
        for _ in range(count):
            if self.get("i_rst"):
                await super().tick()
                continue
            t = self.trace
            response = take_response(
                self.responses, self.cycle, not t.release_due(), Z & -64
            )
            t.cycle = self.cycle
            if response and not response[1] & 16 and response[3] == Z & -64:
                t.event("Z return", f"id={response[1]}")
            self.cut_age = self.cut_age + 1 if self.get("o_cut_inval_valid") else 0
            await self.set(
                i_mem_resp_valid=int(response is not None),
                i_mem_resp_id=response[1] if response else 0,
                i_mem_resp_data=response[2] if response else 0,
                i_cut_admit_ready=1,
                i_cut_inval_done=int(self.cut_age >= 3),
                i_read_ready=1,
            )
            if self.get("i_agent_valid") and self.get("o_agent_ready"):
                t.event("agent")
            t.observe(self.cycle)
            if self.get("o_mem_req_valid") and self.get("i_mem_req_ready"):
                addr = self.get("o_mem_req_addr")
                ident = self.get("o_mem_req_id")
                write = self.get("o_mem_req_write")
                if write:
                    mask = self.get("o_mem_req_mask")
                    data = self.get("o_mem_req_data")
                    for i in range(self.line):
                        if mask >> i & 1:
                            bits = 255 << (8 * i)
                            self.memory[addr] = (self.memory[addr] & ~bits) | (
                                data & bits
                            )
                reply = (self.cycle + 1, ident, self.memory[addr], addr)
                if not write and addr == Z & -64:
                    t.event("Z read", f"id={ident}")
                self.responses.append(reply)
            await self.set(i_clk=1)
            await self.set(i_clk=0)
            self.cycle += 1
            assert not self.get("o_fatal")
            t.check_drain(True)
            if self.cycle >= 32768:
                t.timeout("run limit")

    async def wait(self, signal: str, value: int = 1, limit: int = 32768) -> None:
        """Let the per-edge setup and drain bounds also cover Cluster.dma."""
        await super().wait(signal, value, limit)


@cocotb.test()
async def fence_pair_upper_put_behind_reader(dut: Any) -> None:
    """Replace a dirty upper sector while a borrowed pair waits behind Z."""
    if (
        int(dut.L1D_MISSES.value),
        int(dut.L1D_CACHE_BYTES.value),
        int(dut.L1D_WAYS.value),
        int(dut.LINK_STAGES.value),
        int(dut.LINE_BYTES.value),
    ) != (3, 128, 1, 0, 64):
        pytest.skip("requires the direct-link coherence_full_line_pressure geometry")
    assert int(dut.HOME_CACHE_BYTES.value) == 512 and int(dut.HOME_WAYS.value) == 4
    assert int(dut.L1D_FULL_LINE.value) and not int(dut.L1D_STREAM_PREFETCH.value)
    for reader in (False, True):
        b = PairCluster(dut, reader)
        await b.reset()
        events = b.trace.events
        await b.stream([(*STORES[0], 255)])
        while "old U" not in events:
            await b.tick()
        await b.stream([(*STORES[1], 255)])
        while "Z read" not in events:
            await b.tick()
        await b.stream([(addr, word, 255) for addr, word in STORES[2:]], gap=1)
        while "X G" not in events:
            await b.tick()
        if reader:
            check_words(UPPER, await b.dma(UPPER))
        while "drained" not in events:
            await b.tick()
        await b.tick(32)


_PRESSURE_L1D = (
    cocotb.is_simulation
    and hasattr(cocotb.top, "hart")
    and len(getattr(cocotb.top, "hart_d_valid", ())) == 3
    and len(getattr(cocotb.top, "i_mem_resp_data", ())) == 512
    and len(cocotb.top.hart.array.i_req_exclude) == 1
    and len(cocotb.top.hart.array.set_q) == 2
)


class FlushOrderCluster(FullCluster):
    """Hold backing write responses for one line and trace CMO/L1D/home events."""

    def __init__(self, dut: Any) -> None:
        """Initialize channel traces and per-line backing write hold."""
        super().__init__(dut)
        self.hold_write_addr: int | None = None
        self.held_writes: list[tuple[int, int, int, int]] = []
        self.backing_image: dict[int, int] = {}
        self.pending_mem_writes: dict[int, tuple[int, int, int]] = {}
        self.home_demands: list[tuple[int, int, int, int]] = []
        self.probes: list[tuple[int, int, int, int]] = []
        self.replies: list[tuple[int, int, int, int, int, int]] = []
        self.cut_releases: list[int] = []
        self.mem_writes: list[tuple[int, int, int, int, int]] = []
        self.grants: list[tuple[int, int, int, int, int]] = []
        self.releases: list[tuple[int, int, int, int, int]] = []
        self.cmo_done_cycles: list[int] = []
        self.read_results: list[tuple[int, int, int, int]] = []
        self.ep_accepts: list[tuple[int, int]] = []
        self.attach_events: list[tuple[int, str, int, int, int]] = []
        self.wait_samples: list[tuple[int, int, int, int, int]] = []

    def release_held_writes(self) -> None:
        """Allow withheld backing write responses to complete immediately."""
        self.hold_write_addr = None
        for _, mem_id, data, address in self.held_writes:
            self.responses.append((self.cycle, mem_id, data, address))
        self.held_writes.clear()

    def _apply_backing_write(self, address: int, data: int, mask: int) -> None:
        """Update the masked non-coherent backing image for a completed write."""
        old = self.backing_image.get(address, 0)
        new_bytes = []
        for idx in range(self.line):
            if mask >> idx & 1:
                new_bytes.append((data >> (8 * idx)) & 0xFF)
            else:
                new_bytes.append((old >> (8 * idx)) & 0xFF)
        self.backing_image[address] = int.from_bytes(bytes(new_bytes), "little")

    async def tick(self, count: int = 1) -> None:
        """Sample L1D, home, and memory handshakes and enforce write holds."""
        for _ in range(count):
            assert self.cycle < 32768, "simulation exceeded 32768-cycle cap"
            if not self.get("i_rst"):
                if self.get("o_cmo_done"):
                    self.cmo_done_cycles.append(self.cycle)
                if self.get("o_cut_release"):
                    self.cut_releases.append(self.cycle)
                if self.get("home_d_taken"):
                    bits = int(self.dut.home_d_taken_d.value)
                    fields = unpack(
                        bits, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
                    )
                    self.home_demands.append(
                        (self.cycle, fields[0], fields[1], fields[2])
                    )
                if self.get("p_valid") and self.get("p_ready"):
                    p = unpack(
                        self.get("probe"),
                        (2, 6, 1, self.p, 2, 2, 9, 5, 3),
                    )
                    self.probes.append((self.cycle, p[0], p[1], p[3]))
                if self.get("r_valid") and self.get("r_ready"):
                    r = unpack(
                        self.get("reply"),
                        (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
                    )
                    self.replies.append((self.cycle, r[0], r[1], r[4], r[7], r[13]))
                if self.get("g_valid") and self.get("g_ready"):
                    g = unpack(self.get("grant"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
                    self.grants.append((self.cycle, g[0], g[1], g[2], g[3]))
                if self.get("u_valid") and self.get("u_ready"):
                    u = unpack(self.get("release_message"), (9, 6, self.p))
                    self.releases.append(
                        (self.cycle, u[0], u[1], u[2], self.get("release_cmo"))
                    )
                if (
                    self.get("o_mem_req_valid")
                    and self.get("i_mem_req_ready")
                    and self.get("o_mem_req_write")
                ):
                    mem_id = self.get("o_mem_req_id")
                    addr = self.get("o_mem_req_addr")
                    data = self.get("o_mem_req_data")
                    mask = self.get("o_mem_req_mask")
                    self.mem_writes.append((self.cycle, mem_id, addr, data, mask))
                    self.pending_mem_writes[mem_id] = (addr, data, mask)
                if self.get("o_read_valid") and self.get("i_read_ready"):
                    self.read_results.append(
                        (
                            self.cycle,
                            self.get("o_read_id"),
                            self.get("o_read_data"),
                            self.get("o_read_error"),
                        )
                    )
                hart = self.dut.hart
                ep_accept = int(hart.ep_accept.value)
                if ep_accept:
                    self.ep_accepts.append((self.cycle, ep_accept))
                if int(hart.wait_attach.value) and int(hart.wait_attach_live.value):
                    ep = int(hart.same_line_ep.value)
                    slot = 1 << int(hart.selected_read_q.value)
                    self.attach_events.append(
                        (
                            self.cycle,
                            "wait",
                            ep,
                            slot | int(hart.merge_attach_slots.value),
                            int(hart.installed_q.value) >> ep & 1,
                        )
                    )
                if int(hart.acquire_merge_attach.value) and int(
                    hart.merge_attach_slots.value
                ):
                    ep = int(hart.acq_ep_q.value)
                    self.attach_events.append(
                        (
                            self.cycle,
                            "acquire_merge",
                            ep,
                            int(hart.merge_attach_slots.value),
                            0,
                        )
                    )
                if int(hart.path_attach_slots.value):
                    ep = int(hart.path_attach_ep.value)
                    self.attach_events.append(
                        (
                            self.cycle,
                            "path",
                            ep,
                            int(hart.path_attach_slots.value),
                            0,
                        )
                    )
                rd_wait = int(hart.rd_wait_q.value)
                if rd_wait & 2:
                    ep1 = int(hart.rd_wait_ep_q[1].value)
                    rel1 = int(hart.rd_wait_release_q.value) >> 1 & 1
                    ld_read = int(hart.ld_read_q[ep1].value)
                    self.wait_samples.append((self.cycle, ep1, rel1, ld_read, rd_wait))
            await super().tick()
            if self.hold_write_addr is not None:
                kept = []
                for resp in self.responses:
                    if (resp[1] & 16) and resp[3] == self.hold_write_addr:
                        self.held_writes.append(resp)
                    else:
                        kept.append(resp)
                self.responses = kept
            active_ids = {r[1] for r in self.responses} | {
                r[1] for r in self.held_writes
            }
            for mem_id in list(self.pending_mem_writes):
                if mem_id not in active_ids:
                    addr, data, mask = self.pending_mem_writes.pop(mem_id)
                    self._apply_backing_write(addr, data, mask)


@cocotb.test(skip=not _PRESSURE_L1D)
async def cbo_flush_two_reads_across_cut(dut: Any) -> None:
    """Check home ordering when two port reads share a miss across FlushBlock."""
    x = 0x80000000
    evict_addr = x + 0x200
    dword0 = 0x1122334455667788
    dword3 = 0x99AABBCCDDEEFF00
    backing_55 = int.from_bytes(bytes([0x55] * 64), "little")
    results: dict[str, str] = {}

    for withhold_b in (False, True):
        mode = "withhold_b" if withhold_b else "control"
        b = FlushOrderCluster(dut)
        await b.reset()
        b.memory[x] = backing_55
        b.backing_image[x] = backing_55
        b.memory[evict_addr] = line_pattern(64, 0x77)
        b.backing_image[evict_addr] = b.memory[evict_addr]
        for off in range(0, 64, 8):
            b.expect[x + off] = 0x5555555555555555

        # 1. Dirty X at offsets 0 and 24, install both stores, then evict X via X+0x200.
        await b.stream([(x, dword0, 0xFF), (x + 24, dword3, 0xFF)], more=False)
        await b.drain()
        assert await b.read(evict_addr, slot=7) == (b.memory[evict_addr] & MASK64)
        await b.wait("o_held_puts", 0, limit=256)
        for _ in range(256):
            if (
                not b.get("o_pending_store")
                and not int(dut.hart.wb_live.value)
                and not int(dut.hart.live.value)
                and not int(dut.home.completions.live.value)
                and not int(dut.hart.rd_valid_q.value)
            ):
                break
            await b.tick()
        else:
            raise AssertionError(f"{mode}: setup did not drain")
        assert b.backing_image[x] == backing_55, "backing updated before flush"
        assert any(addr == x and op == 1 for _, _, op, addr, _ in b.requests), (
            "setup store did not acquire X"
        )
        assert not b.mem_writes, "backing written during setup"

        # Clear setup event logs before the flush window.
        b.requests.clear()
        b.home_demands.clear()
        b.probes.clear()
        b.replies.clear()
        b.cut_releases.clear()
        b.mem_writes.clear()
        b.grants.clear()
        b.releases.clear()
        b.read_results.clear()
        b.ep_accepts.clear()
        b.attach_events.clear()
        b.wait_samples.clear()
        cmo_dones_before = len(b.cmo_done_cycles)

        # 2. Withhold only X's backing write response in the main run, submit FlushBlock(X),
        #    and issue ReadLoad ID 0 at X once FlushBlock(X) is accepted at home.
        if withhold_b:
            b.hold_write_addr = x
        await b.set(i_read_ready=1, i_cmo_valid=1, i_cmo_kind=2, i_cmo_addr=x)
        await b.wait("o_cmo_ready", 1, limit=256)
        await b.tick()
        await b.set(i_cmo_valid=0)
        for _ in range(256):
            if any(op == 12 and addr == x for _, op, _, addr in b.home_demands):
                break
            await b.tick()
        else:
            raise AssertionError(f"{mode}: FlushBlock(X) not accepted at home")
        flush_home_cycle = next(
            cyc for cyc, op, _, addr in b.home_demands if op == 12 and addr == x
        )

        # Issue ReadLoad ID 0 at X before ProbeInvalidate(X) captures the L1D.
        await b.set(
            i_read_valid=1, i_read_id=0, i_read_kind=0, i_read_size=3, i_address=x
        )
        await b.tick()
        await b.set(i_read_valid=0)

        for _ in range(256):
            if b.ep_accepts and b.cut_releases:
                break
            await b.tick()
        else:
            raise AssertionError(
                f"{mode}: missing GetS accept or cut release: "
                f"accepts={b.ep_accepts} probes={b.probes} cut_releases={b.cut_releases}"
            )
        ep_cycle, ep_mask = b.ep_accepts[0]
        assert ep_mask.bit_count() == 1 and ep_mask != 1
        ep0 = ep_mask.bit_length() - 1
        gets_home = [
            cyc for cyc, op, _, addr in b.home_demands if op == 0 and addr == x
        ]
        assert gets_home, f"{mode}: GetS(X) not accepted at home"
        assert flush_home_cycle < gets_home[0], (flush_home_cycle, gets_home)
        probe_cycles = [cyc for cyc, op, _, addr in b.probes if op == 1 and addr == x]
        assert probe_cycles and ep_cycle < probe_cycles[0], (
            f"{mode}: ProbeInvalidate arrived before GetS endpoint capture: "
            f"ep={ep_cycle} probe={probe_cycles}"
        )
        assert b.replies and len(b.cut_releases) == 1
        cut_release_cycle = b.cut_releases[0]
        assert cut_release_cycle - probe_cycles[0] <= 256

        if withhold_b:
            # 3. Issue ReadLoad ID 1 at X+24 after cut release while B is still withheld.
            await b.tick(2)
            assert int(dut.hart.live.value) >> ep0 & 1, "ID 0 endpoint released early"
            assert not (int(dut.hart.ep_grant_valid.value) >> ep0 & 1), (
                "ID 0 endpoint granted before B"
            )
            id1_issue_cycle = b.cycle
            await b.set(
                i_read_valid=1,
                i_read_id=1,
                i_read_kind=0,
                i_read_size=3,
                i_address=x + 24,
            )
            await b.tick()
            await b.set(i_read_valid=0)

            for _ in range(512):
                x_writes = [w for w in b.mem_writes if w[2] == x]
                if x_writes and b.cycle >= max(id1_issue_cycle, x_writes[0][0]) + 32:
                    break
                assert not any(g[1] == 0 and g[4] == x for g in b.grants), (
                    f"GrantS(X) arrived before B: {b.grants}"
                )
                await b.tick()
            else:
                raise AssertionError(
                    f"{mode}: timed out waiting 32 cycles past write req"
                )

            pre_b_wait = list(b.wait_samples)
            pre_b_attaches = list(b.attach_events)
            pre_b_gets = [r for r in b.requests if r[2] == 0 and r[3] == x]
            b.release_held_writes()
        else:
            # Control: return B normally and let ID 0 install and release before ID 1.
            for _ in range(2048):
                cmo_u = [u for u in b.releases if u[4]]
                gets_u = [u for u in b.releases if not u[4] and u[3] == x]
                if (
                    cmo_u
                    and gets_u
                    and len(b.cmo_done_cycles) > cmo_dones_before
                    and not int(dut.hart.live.value)
                ):
                    break
                await b.tick()
            else:
                raise AssertionError(f"{mode}: ID 0 and FlushBlock did not release")
            id1_issue_cycle = b.cycle
            await b.set(
                i_read_valid=1,
                i_read_id=1,
                i_read_kind=0,
                i_read_size=3,
                i_address=x + 24,
            )
            await b.tick()
            await b.set(i_read_valid=0)

        # 4. Drain within 2048 cycles and check all ordering, data, and quiet invariants.
        for _ in range(2048):
            if (
                len(b.read_results) >= 2
                and len(b.cmo_done_cycles) > cmo_dones_before
                and not int(dut.hart.live.value)
                and not int(dut.hart.rd_valid_q.value)
                and not int(dut.home.completions.live.value)
                and not b.pending_mem_writes
            ):
                break
            await b.tick()
        else:
            raise AssertionError(
                f"{mode}: drain timeout results={b.read_results} "
                f"cmo={b.cmo_done_cycles} live={int(dut.hart.live.value):#x}"
            )
        await b.tick(32)
        assert not int(dut.hart.live.value) and not int(dut.hart.rd_valid_q.value)
        assert not b.get("o_read_valid") and not int(dut.cmo_agent.o_error.value)
        assert len(b.cmo_done_cycles) == cmo_dones_before + 1

        # Verify backing write mask and data, CMO release before GrantS(X), and load answers.
        x_writes = [w for w in b.mem_writes if w[2] == x]
        assert len(x_writes) == 1, f"{mode}: writes={x_writes}"
        assert (b.backing_image[x] & MASK64) == dword0
        assert ((b.backing_image[x] >> 192) & MASK64) == dword3
        for byte_off in range(64):
            if 0 <= byte_off < 8:
                want_byte = (dword0 >> (8 * byte_off)) & 0xFF
            elif 24 <= byte_off < 32:
                want_byte = (dword3 >> (8 * (byte_off - 24))) & 0xFF
            else:
                want_byte = 0x55
            got_byte = (b.backing_image[x] >> (8 * byte_off)) & 0xFF
            assert got_byte == want_byte, (
                f"{mode}: backing byte {byte_off}: {got_byte:#x} != {want_byte:#x}"
            )

        cmo_u_cycles = [cyc for cyc, _, _, _, is_cmo in b.releases if is_cmo]
        grant_x_cycles = [
            cyc for cyc, op, _, _, addr in b.grants if op == 0 and addr == x
        ]
        assert len(cmo_u_cycles) == 1 and len(grant_x_cycles) >= 1
        assert cmo_u_cycles[0] < grant_x_cycles[0], (
            f"{mode}: GrantS(X) preceded FlushBlock release: "
            f"cmo_u={cmo_u_cycles} grant={grant_x_cycles}"
        )

        assert sorted(b.read_results, key=lambda r: r[1]) == [
            (
                r0_cyc := next(c for c, i, _, _ in b.read_results if i == 0),
                0,
                dword0,
                0,
            ),
            (next(c for c, i, _, _ in b.read_results if i == 1), 1, dword3, 0),
        ]
        del r0_cyc
        gets_count = sum(1 for _, _, op, addr, _ in b.requests if op == 0 and addr == x)
        joined_ep0 = any(
            ep1 == ep0 and rel1 == 0 for _, ep1, rel1, _, _ in b.wait_samples
        )
        results[mode] = (
            f"{mode} flush_home={flush_home_cycle} gets_ep={ep_cycle}(ep={ep0}) "
            f"gets_home={gets_home[0]} probe={probe_cycles[0]} cut_rel={cut_release_cycle} "
            f"id1={id1_issue_cycle} cmo_u={cmo_u_cycles[0]} grant_x={grant_x_cycles} "
            f"gets_count={gets_count} joined_ep0={joined_ep0} "
            f"attaches={b.attach_events} results={[(i, hex(d)) for _, i, d, _ in b.read_results]}"
        )
        if not withhold_b:
            assert not joined_ep0 and not b.attach_events
        else:
            assert joined_ep0 and gets_count == 1
            assert pre_b_wait and pre_b_attaches and len(pre_b_gets) == 1
            assert cut_release_cycle <= id1_issue_cycle < cmo_u_cycles[0]

    dut._log.info("CBO_FLUSH_CUT %s | %s", results["control"], results["withhold_b"])


class ZeroCArbCluster(FullCluster):
    """Trace L1D C0 stalls, arbiter contention, W/WA transfers, and requests."""

    def __init__(self, dut: Any) -> None:
        """Initialize per-channel cycle logs."""
        super().__init__(dut)
        self.c0_valid_cycles: list[int] = []
        self.c0_stall_cycles: list[int] = []
        self.c0_fire_cycles: list[int] = []
        self.comp_events: list[tuple[int, int | None, int, int]] = []
        self.puts: list[tuple[int, int]] = []
        self.was: list[tuple[int, int]] = []
        self.grants: list[tuple[int, int, int, int, int]] = []
        self.read_results: list[tuple[int, int, int, int]] = []
        self.line_resps: list[int] = []
        self.cmo_dones: list[int] = []

    async def stage_agent_completion(self, address: int) -> int:
        """Accept a DMA read grant and save its C payload for a later edge."""
        q = pack((2, 2), (2, 3), (4, 13), (1, 0))
        request = pack(
            (4, 7),
            (9, q),
            (self.p, address),
            (5, 0),
            (3, 5),
            (32, 0),
            (1, 0),
            (1, 0),
            (1, 0),
            (256, 0),
            (CTAG_BITS, 0),
        )
        await self.set(i_agent_valid=1, i_agent_d=request, i_agent_g_ready=1)
        await self.wait("o_agent_ready")
        await self.tick()
        await self.set(i_agent_valid=0)
        await self.wait("o_agent_g_valid")
        grant = unpack(self.get("o_agent_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
        assert grant[1] == q and grant[3] == address and not grant[5]
        await self.tick()
        await self.set(i_agent_g_ready=0, i_agent_u_ready=1)
        return pack((9, q), (6, grant[2]), (self.p, address), (2, 0), (1, 0))

    async def tick(self, count: int = 1) -> None:
        """Sample L1D C0, 6-port C arbiter, W, WA, G, read, line-client, and CMO events."""
        for _ in range(count):
            if not self.get("i_rst"):
                hart = self.dut.hart
                c_valid = int(hart.o_c_valid.value)
                c_ready = int(hart.i_c_ready.value)
                comp_valid = int(self.dut.completions.i_valid.value)
                comp_ready = int(self.dut.completions.o_ready.value)
                if comp_valid:
                    # With a link stage, every L1D endpoint uses home port 0.
                    # Identify the zero completion by address at that arbiter.
                    addr = None
                    if comp_valid & 1:
                        c0 = self.get("hart_c") & ((1 << (self.p + 18)) - 1)
                        addr = unpack(c0, (9, 6, self.p, 2, 1))[2]
                    self.comp_events.append((self.cycle, addr, comp_valid, comp_ready))
                if c_valid & 1:
                    self.c0_valid_cycles.append(self.cycle)
                    if c_ready & 1:
                        self.c0_fire_cycles.append(self.cycle)
                    else:
                        self.c0_stall_cycles.append(self.cycle)
                if int(hart.o_w_valid.value) and int(hart.i_w_ready.value):
                    put = unpack(
                        int(hart.o_w.value), (1, 1, 1, self.p, 256, 1, CTAG_BITS)
                    )
                    self.puts.append((self.cycle, put[3]))
                if int(hart.i_wa_valid.value) and int(hart.o_wa_ready.value):
                    ack = unpack(int(hart.i_wa.value), (1, 1, 1, self.p, 1, 6, 1))
                    self.was.append((self.cycle, ack[3]))
                if self.get("g_valid") and self.get("g_ready"):
                    g = unpack(self.get("grant"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
                    self.grants.append((self.cycle, g[0], g[1], g[2], g[3]))
                if self.get("o_read_valid") and self.get("i_read_ready"):
                    self.read_results.append(
                        (
                            self.cycle,
                            self.get("o_read_id"),
                            self.get("o_read_data"),
                            self.get("o_read_error"),
                        )
                    )
                if self.get("o_line_resp_valid"):
                    self.line_resps.append(self.cycle)
                if self.get("o_cmo_done"):
                    self.cmo_dones.append(self.cycle)
            await super().tick()


@cocotb.test(skip=not _PRESSURE_L1D)
async def upper_sector_load_before_zero_done_replay(dut: Any) -> None:
    """Check GetMZero completion, upper-sector eviction and reload under C contention.

    The pressure harness has a 128-byte 1-way L1D, three endpoints and a
    six-port home C arbiter. This replay cannot establish reachability on the
    shipped 4-way hart with eight endpoints and 13-port and 4-port C arbiters.
    At home, coherence_home_completions serializes later requests for the
    same block behind GetMZero.
    """
    x = 0x80000000
    upper = x + 32
    evictor = x + 160  # Same set 1 as x+32 in 128B 1-way L1D, distinct home line.
    load2_addr = 0x80001040
    cmo_addr = 0x80001140
    line_addr = 0x80001240
    agent_addr = 0x80001340

    for contend_c in (False, True):
        b = ZeroCArbCluster(dut)
        await b.reset()
        await b.set(i_read_ready=1)
        for addr in (x, x + 128, load2_addr, cmo_addr, line_addr, agent_addr):
            b.preload(addr, 0x10 + ((addr >> 5) & 0xFF))

        pending_agent_c = None
        agent_c_done = not contend_c
        agent_u_done = not contend_c
        if contend_c:
            pending_agent_c = await b.stage_agent_completion(agent_addr)
            # Start the line-client read before cbo.zero(X) to overlap completions.
            await b.set(
                i_line_req_valid=1,
                i_line_req_write=0,
                i_line_req_addr=line_addr,
                i_line_req_id=0,
            )
            await b.wait("o_line_req_ready")
            await b.tick()
            await b.set(i_line_req_valid=0)
            await b.tick(2)

        # Wait until cbo.zero(X) is accepted, then issue evictor load X+160.
        await b.wait("o_store_ready")
        await b.tick()
        await b.set(
            i_address=x,
            i_write_data=0,
            i_write_mask=255,
            i_write_atomic=0,
            i_write_sc=0,
            i_write_zero=1,
            i_write_tag=5,
        )
        await b.tick()
        await b.set(i_write_mask=0, i_write_zero=0)

        for _ in range(256):
            if any(op == 10 and addr == x for _, _, op, addr, _ in b.requests):
                break
            await b.tick()
        else:
            raise AssertionError(f"No GetMZero(X) emitted: {b.requests}")

        # Issue same-set evictor load X+160 on slot 0 immediately.
        await b.set(
            i_read_valid=1,
            i_read_id=0,
            i_read_kind=0,
            i_read_size=3,
            i_address=evictor,
        )
        await b.tick()
        await b.set(i_read_valid=0)

        if contend_c:
            # The second load and CMO start on the cycle after the evictor.
            await b.set(
                i_read_valid=1,
                i_read_id=1,
                i_read_kind=0,
                i_read_size=3,
                i_address=load2_addr,
                i_cmo_valid=1,
                i_cmo_kind=0,
                i_cmo_addr=cmo_addr,
            )

        upper_issued = False
        for _ in range(512):
            if pending_agent_c is not None:
                # Offer the agent C one selection cycle before C0 reaches home.
                # With one link stage C0 enters the link on that edge.
                valid = int(dut.hart.o_c_valid.value) & 1
                if b.get("LINK_STAGES"):
                    due = valid and int(dut.hart.i_c_ready.value) & 1
                else:
                    due = int(dut.hart.done_q.value) and not valid
                if due:
                    await b.set(i_agent_c_valid=1, i_agent_c=pending_agent_c)
                    pending_agent_c = None

            cmo_ack = b.get("i_cmo_valid") and b.get("o_cmo_ready")
            agent_c_ack = bool(b.get("i_agent_c_valid")) and bool(
                b.get("o_agent_c_ready")
            )
            agent_u_ack = contend_c and bool(b.get("o_agent_u_valid"))

            # Issue load to X+32 as soon as PutM(X+32) is emitted.
            if (
                not upper_issued
                and not b.get("i_read_valid")
                and any(addr == upper for _, addr in b.puts)
            ):
                await b.set(
                    i_read_valid=1,
                    i_read_id=2,
                    i_read_kind=0,
                    i_read_size=3,
                    i_address=upper,
                )
                upper_issued = True

            await b.tick()

            if b.get("i_read_valid"):
                await b.set(i_read_valid=0)
            if cmo_ack:
                await b.set(i_cmo_valid=0)
            if agent_c_ack:
                await b.set(i_agent_c_valid=0)
                agent_c_done = True
            if agent_u_ack:
                agent_u_done = True

            if (
                upper_issued
                and not b.get("i_cmo_valid")
                and agent_c_done
                and agent_u_done
                and any(slot == 2 for _, slot, _, _ in b.read_results)
                and not int(dut.hart.live.value)
                and not int(dut.hart.rd_valid_q.value)
                and not int(dut.home.completions.live.value)
                and not int(dut.hart.wb_valid.value)
            ):
                break
        else:
            raise AssertionError(
                f"contend_c={contend_c}: did not finish: reqs={b.requests} "
                f"puts={b.puts} was={b.was} c0_fire={b.c0_fire_cycles} "
                f"res={b.read_results}"
            )

        await b.set(i_agent_u_ready=0, i_agent_c_valid=0, i_agent_g_ready=0)
        await b.tick(16)

        getmzero_d = next(c for c, _, op, a, _ in b.requests if op == 10 and a == x)
        putm_x32 = next(c for c, a in b.puts if a == upper)
        wa_x32 = next(c for c, a in b.was if a == upper)
        upper_ds = [c for c, _, op, a, _ in b.requests if a == upper]
        r_upper = next(d for _, slot, d, e in b.read_results if slot == 2 and e == 0)
        assert r_upper == 0, f"expected 0 for X+32, got {r_upper:#x}"
        assert len(b.c0_fire_cycles) == 1
        c0_fire = b.c0_fire_cycles[0]
        assert not upper_ds or c0_fire < upper_ds[0], (
            f"X+32 D={upper_ds} preceded C0 fire={c0_fire}"
        )
        zero_c = [(c, v, r) for c, addr, v, r in b.comp_events if addr == x]
        assert sum(r & 1 for _, _, r in zero_c) == 1, b.comp_events
        stalls = [(c, v, r) for c, v, r in zero_c if not r & 1]
        other_beats = [(c, v & r) for c, v, r in stalls if v & r & ~1]
        if contend_c:
            # The arbiter takes one selection cycle even with C0 alone.
            assert other_beats and len(stalls) > 1, (
                f"GetMZero C0 did not stall behind another C transfer: {b.comp_events}"
            )
        dut._log.info(
            "ZERO_UPPER_REPLAY contend_c=%d getmzero_d=%d c0_valid=%d..%d "
            "c0_stalls=%d c0_fire=%d home_c0_stalls=%d home_c0=%s other_beats=%s "
            "putm_x32=%d wa_x32=%d upper_d=%s",
            int(contend_c),
            getmzero_d,
            b.c0_valid_cycles[0],
            b.c0_valid_cycles[-1],
            len(b.c0_stall_cycles),
            c0_fire,
            len(stalls),
            [(c, hex(v), hex(r)) for c, v, r in zero_c],
            other_beats,
            putm_x32,
            wa_x32,
            upper_ds,
        )
