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

"""The hart's line client against the L1D and the home.

The line client makes sector reads and masked sector writes under the hart's
own source. A read must see the L1D's dirty data; a write must replace the
bytes it masks, keep the others, and leave the L1D without a stale copy.
Every check compares with a byte-level reference memory.
"""

from collections import deque
from dataclasses import dataclass
import random
from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_cluster import Cluster

SECTOR = 32
BASE = 0x8000_0000


@dataclass
class Transfer:
    """Keep the offer, acceptance snapshot and pulse together across ID reuse."""

    ident: int
    address: int
    data: int | None
    mask: int
    expected: int
    accepted: int
    replied: int = -1
    result: tuple[int, int, int] | None = None


class LineCluster(Cluster):
    """The cluster bench with the line client's request and response ports."""

    def __init__(self, dut: Any) -> None:
        """Track a byte-level reference memory beside the cluster's state."""
        super().__init__(dut)
        self.ref: dict[int, int] = {}
        self.live: dict[int, Transfer] = {}
        self.history: list[Transfer] = []
        self.replies: deque[Transfer] = deque()
        self.dma_grants: list[int] = []

    async def tick(self, count: int = 1) -> None:
        """Capture every non-backpressured pulse, including inside DMA and ready waits."""
        for _ in range(count):
            if not self.get("i_rst"):
                if self.get("o_agent_g_valid") and self.get("i_agent_g_ready"):
                    self.dma_grants.append(self.cycle)
                if self.get("o_line_resp_valid"):
                    ident = self.get("o_line_resp_id")
                    assert ident in self.live, ("stray line reply", self.cycle, ident)
                    op = self.live.pop(ident)
                    data = self.get("o_line_resp_data")
                    error = self.get("o_line_resp_error")
                    op.replied = self.cycle
                    op.result = (ident, data, error)
                    assert not error, op
                    if op.data is None:
                        assert data == op.expected, op
                    else:
                        for i in range(SECTOR):
                            if op.mask >> i & 1:
                                self.ref[op.address + i] = (op.data >> (8 * i)) & 255
                    self.replies.append(op)
            await super().tick()

    def ref_byte(self, address: int) -> int:
        """Return the reference byte at address (memory starts zero)."""
        return self.ref.get(address, 0)

    def ref_bytes(self, address: int, count: int) -> int:
        """Return count reference bytes from address, little-endian."""
        return sum(self.ref_byte(address + i) << (8 * i) for i in range(count))

    async def line_request(
        self, address: int, ident: int, data: int | None = None, mask: int = 0
    ) -> None:
        """Present one request, allowing an older use of its ID to finish."""
        assert 0 <= ident < 8 and address % SECTOR == 0
        assert (data is None and not mask) or (data is not None and 0 < mask < 1 << 32)
        await self.set(
            i_line_req_valid=1,
            i_line_req_write=int(data is not None),
            i_line_req_addr=address,
            i_line_req_data=data or 0,
            i_line_req_mask=mask,
            i_line_req_id=ident,
        )
        await self.wait("o_line_req_ready")
        assert ident not in self.live
        # Pipelined operations use independent sectors. A read's allowed bytes
        # are fixed now, even if its pulse comes after several later requests.
        assert all(r.address != address for r in self.live.values())
        op = Transfer(
            ident, address, data, mask, self.ref_bytes(address, SECTOR), self.cycle
        )
        await self.tick()
        self.live[ident] = op
        self.history.append(op)
        await self.set(i_line_req_valid=0)

    async def line_response(self) -> tuple[int, int, int]:
        """Wait for one response and return (id, data, error)."""
        for _ in range(2000):
            if self.replies:
                result = self.replies.popleft().result
                assert result is not None
                return result
            await self.tick()
        raise AssertionError(f"missing line response: {self.live}")

    async def line_read(self, address: int, ident: int = 0) -> int:
        """Read one sector through the line client."""
        await self.line_request(address, ident)
        rid, data, error = await self.line_response()
        assert rid == ident and not error
        return data

    async def line_write(
        self, address: int, data: int, mask: int, ident: int = 0
    ) -> None:
        """Write the masked bytes of one sector through the line client."""
        await self.line_request(address, ident, data, mask)
        rid, _, error = await self.line_response()
        assert rid == ident and not error

    async def l1d_store(self, address: int, value: int, mask: int) -> None:
        """Store through the L1D, wait for installation, and record the bytes.

        The core uses the line client only once every older store has left
        the L1D's store records (its committed-empty status), so the bench
        waits for the same condition.
        """
        assert 0 < mask < 256
        await self.store(address, value, mask)
        await self.wait("o_pending_store", 0)
        for i in range(8):
            if (mask >> i) & 1:
                self.ref[address + i] = (value >> (8 * i)) & 0xFF

    def check_sector(self, address: int, data: int) -> None:
        """Compare a sector read with the reference."""
        expected = self.ref_bytes(address, SECTOR)
        assert data == expected, (hex(address), hex(data), hex(expected))


async def setup(dut: Any) -> LineCluster:
    """Reset the cluster with its line-client inputs idle."""
    cluster = LineCluster(dut)
    await cluster.reset()
    return cluster


@cocotb.test()
async def read_sees_dirty_l1d_data(dut: Any) -> None:
    """Check that a line read returns the bytes the L1D holds Modified."""
    cluster = await setup(dut)
    address = BASE + 0x1000
    await cluster.l1d_store(address + 8, 0x1122_3344_5566_7788, 0xFF)
    await cluster.l1d_store(address + 24, 0xA5, 0x01)
    cluster.check_sector(address, await cluster.line_read(address))


@cocotb.test()
async def write_replaces_masked_bytes_and_cuts_l1d_copy(dut: Any) -> None:
    """Check that a line write merges with dirty L1D data and later reads see it."""
    cluster = await setup(dut)
    address = BASE + 0x2040
    await cluster.l1d_store(address, 0x0102_0304_0506_0708, 0xFF)
    assert await cluster.read(address) == cluster.ref_bytes(address, 8)
    data = int.from_bytes(bytes(range(0x40, 0x60)), "little")
    mask = 0x00F0_0F3C
    await cluster.line_write(address, data, mask)
    for offset in range(0, SECTOR, 8):
        value = await cluster.read(address + offset)
        assert value == cluster.ref_bytes(address + offset, 8), hex(offset)
    cluster.check_sector(address, await cluster.line_read(address, ident=1))


@cocotb.test()
async def two_identities_in_flight(dut: Any) -> None:
    """Keep two of the eight identities outstanding and check each answer."""
    cluster = await setup(dut)
    first, second = BASE + 0x3000, BASE + 0x3020
    await cluster.l1d_store(second, 0xDEAD_BEEF, 0x0F)
    data = int.from_bytes(bytes(range(0x80, 0xA0)), "little")
    await cluster.line_request(first, 0, data, 0xFFFF_FFFF)
    await cluster.line_request(second, 1)
    seen: dict[int, tuple[int, int]] = {}
    for _ in range(2):
        rid, rdata, error = await cluster.line_response()
        assert not error and rid not in seen
        seen[rid] = (rdata, error)
    assert set(seen) == {0, 1}, seen
    cluster.check_sector(second, seen[1][0])
    cluster.check_sector(first, await cluster.line_read(first))


@cocotb.test()
async def random_mix_with_l1d_traffic(dut: Any) -> None:
    """Mix random L1D loads and stores with line reads and writes."""
    cluster = await setup(dut)
    rng = random.Random(11)
    sectors = [BASE + 0x4000 + SECTOR * i for i in range(8)] + [BASE + 0x8000]
    for _ in range(120):
        sector = rng.choice(sectors)
        choice = rng.random()
        if choice < 0.3:
            offset = 8 * rng.randrange(4)
            await cluster.l1d_store(
                sector + offset, rng.getrandbits(64), rng.randrange(1, 256)
            )
        elif choice < 0.55:
            offset = 8 * rng.randrange(4)
            value = await cluster.read(sector + offset)
            assert value == cluster.ref_bytes(sector + offset, 8), hex(sector + offset)
        else:
            # Group independent sectors only. Drain before the next scalar
            # operation and snapshot each ID separately, in acceptance order.
            ids = rng.sample(range(8), rng.randint(1, 8))
            for ident, addr in zip(ids, rng.sample(sectors, len(ids)), strict=True):
                if rng.randrange(2):
                    await cluster.line_request(
                        addr, ident, rng.getrandbits(256), rng.randrange(1, 1 << 32)
                    )
                else:
                    await cluster.line_request(addr, ident)
            assert {(await cluster.line_response())[0] for _ in ids} == set(ids)
            assert not cluster.live and not cluster.replies
    for sector in sectors:
        cluster.check_sector(sector, await cluster.line_read(sector))


@cocotb.test()
async def full_client_and_stalled_reuse(dut: Any) -> None:
    """Hold the ninth request until an early reply and Release free its ID."""
    b = await setup(dut)
    b.read_delay = 40
    addresses = [BASE + 0x9000 + 64 * i for i in range(9)]
    for i, address in enumerate(addresses):
        b.memory[address] = (1 + i) * 0x102030405060708
        for byte in range(8):
            b.ref[address + byte] = b.memory[address] >> (8 * byte) & 255
    for ident in range(8):
        await b.line_request(addresses[ident], ident)
    assert len(b.live) == 8 and not b.get("o_line_req_ready")
    await b.line_request(addresses[8], 0)
    assert b.history[0].replied < b.history[8].accepted and b.replies
    for _ in addresses:
        await b.line_response()
    assert not b.live and not b.replies
    assert all(r.result is not None for r in b.history)


@cocotb.test()
async def consecutive_packets_across_reset(dut: Any) -> None:
    """Fill all credits, reset with the last packet in flight, then use every ID."""
    b = await setup(dut)
    b.read_delay = 80
    for ident in range(8):
        await b.line_request(BASE + 64 * ident, ident)
        if ident == 0:
            assert b.get("o_line_d_valid")
    assert len(b.live) == 8 and not b.get("o_line_req_ready")
    assert b.history[-1].accepted == b.history[0].accepted + 7

    # The old memory service and requester both discard outstanding work.
    b = await setup(dut)
    assert not b.get("o_line_d_valid")
    addresses = [BASE + 0x5000 + 64 * i for i in range(8)]
    for i, address in enumerate(addresses):
        payload = int.from_bytes(bytes(range(32 * i, 32 * i + 32)), "little")
        await b.line_request(address, 7 - i, payload, 0xFFFF_FFFF ^ (1 << i))
        if i == 0:
            assert b.get("o_line_d_valid")
    assert b.history[-1].accepted == b.history[0].accepted + 7
    # The last packet still has to reach its four banks. Change every
    # request field with valid low while the saved transfer writes.
    await b.set(
        i_line_req_valid=0,
        i_line_req_id=7,
        i_line_req_addr=BASE + 0x7000,
        i_line_req_write=0,
        i_line_req_data=0,
        i_line_req_mask=0,
    )
    await b.tick()
    assert {(await b.line_response())[0] for _ in addresses} == set(range(8))
    for i, address in enumerate(addresses):
        b.check_sector(address, await b.line_read(address, i))
    assert not b.live and not b.replies


@cocotb.test()
async def line_request_beside_dma(dut: Any) -> None:
    """Run a DMA write while a line read is in flight, on adjacent sectors."""
    cluster = await setup(dut)
    line_sector, dma_sector = BASE + 0x5000, BASE + 0x5020
    await cluster.l1d_store(line_sector, 0x55AA_55AA, 0x0F)
    await cluster.line_request(line_sector, 0)
    data = int.from_bytes(bytes(range(0xC0, 0xE0)), "little")
    await cluster.dma(dma_sector, data)
    for i in range(SECTOR):
        cluster.ref[dma_sector + i] = (data >> (8 * i)) & 0xFF
    rid, rdata, error = await cluster.line_response()
    assert rid == 0 and not error
    cluster.check_sector(line_sector, rdata)
    cluster.check_sector(dma_sector, await cluster.line_read(dma_sector, ident=1))
    # Give another dirty-sector read a head start, keeping the DMA
    # handshake inside the line request's lifetime.
    await cluster.l1d_store(line_sector, 0xAA55_AA55, 0x0F)
    await cluster.line_request(line_sector, 2)
    await cluster.tick(20)
    assert 2 in cluster.live
    await cluster.dma(dma_sector, data)
    rid, rdata, error = await cluster.line_response()
    assert rid == 2 and not error
    cluster.check_sector(line_sector, rdata)
    assert cluster.history[-1].replied < cluster.dma_grants[-1]

    # Reverse the order with a cold line read beside a hot DMA sector.
    cluster.read_delay = 100
    cold = BASE + 0x6040
    await cluster.line_request(cold, 7)
    await cluster.dma(dma_sector, data ^ 0xFF)
    cluster.ref[dma_sector] ^= 0xFF
    rid, rdata, error = await cluster.line_response()
    assert rid == 7 and not error
    assert cluster.dma_grants[-1] < cluster.history[-1].replied
    cluster.check_sector(cold, rdata)
    cluster.check_sector(dma_sector, await cluster.line_read(dma_sector))


@cocotb.test()
async def recall_line_and_dma_writes(dut: Any) -> None:
    """Evict two dirty sectors after the line client and DMA update the same one."""
    b = await setup(dut)
    address = BASE + 0x8000
    original = bytes(range(2 * SECTOR))
    assert b.line == len(original)
    b.memory[address] = int.from_bytes(original, "little")
    b.ref.update(enumerate(original, address))
    await b.l1d_store(address + 24, 0xABCD_9876_5432_10EF, 0xFF)

    # The two writers touch disjoint bytes of the dirty sector. The
    # reference is independent of which request the home takes first.
    line = int.from_bytes(bytes(range(0x80, 0xA0)), "little")
    dma = bytes(range(0xC0, 0xE0))
    line_mask, dma_mask = 0xC000_03C3, 0x1800_0C3C
    assert not line_mask & dma_mask
    await b.line_request(address, 7, line, line_mask)
    assert 7 in b.live
    await b.dma(address, int.from_bytes(dma, "little"), dma_mask)
    for i, value in enumerate(dma):
        if dma_mask >> i & 1:
            b.ref[address + i] = value
    ident, _, error = await b.line_response()
    assert ident == 7 and not error

    # Give each half a newer private image. Force a home eviction with
    # line reads so the scalar cache keeps both copies until recall.
    await b.l1d_store(address + 16, 0xA5, 1)
    await b.l1d_store(address + 56, 0xFE << 56, 0x80)
    expected = b.ref_bytes(address, b.line)
    before = len(b.probe_replies)
    for i in range(1, 9):
        alias = b.home_alias(address, address + 0x1000 * i)
        assert await b.line_read(alias, ident=7) == 0
        if b.mem.writes:
            break
    assert len(b.mem.writes) == 1
    write = b.mem.writes[0]
    dirty = [(r[4], r[8]) for r in b.probe_replies[before:] if r[7]]
    assert sorted(dirty) == [
        (sector, b.ref_bytes(sector, SECTOR)) for sector in (address, address + SECTOR)
    ]
    assert (write.address, write.data) == (address, expected)
    b.check_sector(address, await b.dma(address))
    assert b.memory[address] == expected
    b.check_sector(address + SECTOR, await b.line_read(address + SECTOR, ident=7))
    assert await b.read(address + 24) == b.ref_bytes(address + 24, 8)
