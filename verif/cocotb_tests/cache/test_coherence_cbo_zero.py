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

"""Line-scope cbo.zero through the L1D and the home (see the cache README).

Drive one L1D cbo.zero write per 64-byte block beside CPU loads, stores
and agent DMA. Check data, memory traffic and forward progress when an
older store evicts the dirty upper sector.
"""

from typing import Any

import cocotb
import pytest
from cocotb.triggers import First, RisingEdge

from cocotb_tests.cache.test_coherence_cluster import Cluster
from cocotb_tests.cache.test_coherence_home import unpack

BLOCK = 64
PATTERN = 0x1122334455667788


def line_pattern(line_bytes: int, seed: int) -> int:
    """Return a nonzero line image of 64-bit words seeded by seed."""
    value = 0
    for word in range(line_bytes // 8):
        value |= ((PATTERN ^ (seed * 0x0101010101010101 + word)) & ((1 << 64) - 1)) << (
            64 * word
        )
    return value


class ZeroCluster(Cluster):
    """Drive the cluster with cbo.zero writes and count twin installations."""

    def __init__(self, dut: Any) -> None:
        """Count the L1D's twin installations under a GrantMZero."""
        super().__init__(dut)
        self.twin_installs = 0
        self.twin_owed = 0

    async def tick(self, count: int = 1) -> None:
        """Advance, counting each GrantMZero whose twin the L1D then owes."""
        for _ in range(count):
            await super().tick()
            owed = int(self.dut.hart.twin_fill_q.value)
            if owed and not self.twin_owed:
                self.twin_installs += 1
            self.twin_owed = owed

    def preload(self, block: int, seed: int) -> None:
        """Fill the memory lines of a block with a nonzero pattern."""
        for line in range(block, block + BLOCK, self.line):
            self.memory[line] = line_pattern(self.line, seed + line)

    async def cbo_zero(self, address: int) -> None:
        """Issue the store queue's cached cbo.zero write and wait for its done.

        Like the store queue, the write follows the cycle whose readiness it
        uses: a zero write lowers readiness on its own cycle.
        """
        await self.wait("o_store_ready")
        await self.tick()
        await self.set(
            i_address=address & -BLOCK,
            i_write_data=0,
            i_write_mask=255,
            i_write_atomic=0,
            i_write_sc=0,
            i_write_zero=1,
            i_write_tag=5,
        )
        await self.tick()
        await self.set(i_write_mask=0, i_write_zero=0)
        await self.wait("o_write_done")
        await self.tick()

    async def store(
        self, address: int, value: int, mask: int = 255, atomic: bool = False
    ) -> None:
        """Present a scalar store on the cycle after the readiness it uses."""
        assert not atomic
        await self.wait("o_store_ready")
        await self.tick()
        await self.set(
            i_address=address,
            i_write_data=value,
            i_write_mask=mask,
            i_write_atomic=0,
            i_write_sc=0,
            i_write_zero=0,
            i_write_tag=7,
        )
        await self.tick()
        await self.set(i_write_mask=0)
        await self.wait("o_write_done")
        await self.tick()

    def reads_of(self, block: int) -> int:
        """Count memory reads of a block's lines."""
        return sum(1 for a in self.memory_reads if block <= a < block + BLOCK)

    async def check_block(
        self, block: int, expect: dict[int, int] | None = None
    ) -> None:
        """Read every dword of a block through the L1D and the agent."""
        expect = expect or {}
        for offset in range(0, BLOCK, 8):
            want = expect.get(offset, 0)
            got = await self.read(block + offset)
            assert got == want, f"{block + offset:#x}: {got:#x} != {want:#x}"
        for sector in (0, 32):
            data = await self.dma(block + sector)
            for word in range(4):
                want = expect.get(sector + 8 * word, 0)
                got = (data >> (64 * word)) & ((1 << 64) - 1)
                assert got == want, f"DMA {block + sector + 8 * word:#x}: {got:#x}"


@cocotb.test()
async def cbo_zero_fill_reads_no_memory(dut: Any) -> None:
    """Install a block the home lacks as zeros without a memory read."""
    b = ZeroCluster(dut)
    await b.reset()
    block = 0x80000400
    b.preload(block, 1)
    await b.cbo_zero(block)
    await b.wait("o_pending_store", 0)
    assert b.reads_of(block) == 0
    assert b.twin_installs == (1 if b.line == 64 else 0)
    await b.check_block(block)
    assert b.reads_of(block) == 0


@cocotb.test()
async def cbo_zero_dma_write_in_window(dut: Any) -> None:
    """Race a DMA write to the upper sector against a cbo.zero at every delay.

    The write reaches the home before the block's GetMZero, during it, or after
    it. A write that reaches the home first misses and reads the block from
    memory. Without that read the block was zero-filled before the write, so
    the write's bytes must survive: zeros installed again after the zero fill
    would leave 0, D, 0.
    """
    b = ZeroCluster(dut)
    await b.reset()
    zero_filled = 0
    for delay in range(0, 48, 3):
        block = 0x80004000 + 0x200 * delay
        b.preload(block, 0x40 + delay)
        written = line_pattern(32, 0x5A + delay)
        await b.cbo_zero(block)
        await b.tick(delay)
        await b.dma(block + 32, written)
        await b.wait("o_pending_store", 0)
        upper = await b.read(block + 32)
        kept = upper == written & ((1 << 64) - 1)
        assert kept or upper == 0, f"delay {delay}: {upper:#x}"
        if b.reads_of(block) == 0:
            zero_filled += 1
            assert kept, f"delay {delay}: the upper zeros were performed twice"
        expect = (
            {32 + 8 * w: (written >> (64 * w)) & ((1 << 64) - 1) for w in range(4)}
            if kept
            else {}
        )
        await b.check_block(block, expect)
    assert zero_filled > 0


@cocotb.test()
async def cbo_zero_dma_read_during_install(dut: Any) -> None:
    """Read the upper sector by DMA during the operation: old data or zeros.

    A read that returns zeros follows the block's zeros; one that returns the
    old data precedes them, and its line came from memory. The block then
    reads as zeros.
    """
    b = ZeroCluster(dut)
    await b.reset()
    for delay in range(0, 48, 3):
        block = 0x80008000 + 0x200 * delay
        b.preload(block, 0x80 + delay)
        upper = block + 32
        old = (b.memory[upper & -b.line] >> (8 * (upper & (b.line - 1)))) & (
            (1 << 256) - 1
        )
        await b.cbo_zero(block)
        await b.tick(delay)
        data = await b.dma(upper)
        assert data in (0, old), f"delay {delay}: {data:#x}"
        if data == old:
            assert b.reads_of(block) != 0
        await b.wait("o_pending_store", 0)
        await b.check_block(block)


@cocotb.test()
async def cbo_zero_upgrades_stale_shared_copy(dut: Any) -> None:
    """Upgrade a Shared copy that outlived the home's line to the twin's zeros."""
    b = ZeroCluster(dut)
    await b.reset()
    block = 0x80000C00
    b.preload(block, 4)
    upper = block + 32
    stale = (b.memory[upper & -b.line] >> (8 * (upper & (b.line - 1)))) & (
        (1 << 64) - 1
    )
    assert await b.read(upper) == stale
    # Keep both the raw index and its tag hash unchanged to replace the
    # four-way home set while L1D keeps its clean upper-sector copy.
    sets = 512 // (b.line * 4)
    for k in range(1, 6):
        await b.read(block + k * b.line * sets * sets * 4)
    await b.tick(40)
    reads = b.reads_of(block)
    await b.cbo_zero(block)
    await b.wait("o_pending_store", 0)
    await b.check_block(block)
    assert b.reads_of(block) == reads


@cocotb.test()
async def cbo_zero_dirty_resident_block(dut: Any) -> None:
    """Zero a block held dirty in both sectors through Modified hits."""
    b = ZeroCluster(dut)
    await b.reset()
    block = 0x80001000
    b.preload(block, 5)
    await b.store(block + 8, 0xAAAA)
    await b.store(block + 40, 0xBBBB)
    await b.wait("o_pending_store", 0)
    await b.cbo_zero(block)
    await b.wait("o_pending_store", 0)
    assert b.twin_installs == 0
    await b.check_block(block)


@cocotb.test()
async def cbo_zero_stores_and_loads_in_program_order(dut: Any) -> None:
    """Zero blocks back to back with stores before and after and loads behind."""
    b = ZeroCluster(dut)
    await b.reset()
    blocks = [0x80001400 + BLOCK * k for k in range(4)]
    for k, block in enumerate(blocks):
        b.preload(block, 6 + k)
    await b.store(blocks[0] + 16, 0x1111)
    await b.cbo_zero(blocks[0])
    await b.cbo_zero(blocks[1])
    await b.store(blocks[0] + 48, 0x2222)
    await b.cbo_zero(blocks[2])
    await b.store(blocks[2] + 8, 0x3333)
    await b.cbo_zero(blocks[3])
    await b.cbo_zero(blocks[3])
    assert await b.read(blocks[0] + 48) == 0x2222
    assert await b.read(blocks[0] + 16) == 0
    await b.wait("o_pending_store", 0)
    await b.check_block(blocks[0], {48: 0x2222})
    await b.check_block(blocks[1])
    await b.check_block(blocks[2], {8: 0x3333})
    await b.check_block(blocks[3])
    # The first block's store misses before its cbo.zero; the others start
    # with a cbo.zero and read no memory.
    for block in blocks[1:]:
        assert b.reads_of(block) == 0, f"{block:#x} read memory"


@cocotb.test()
async def cbo_zero_with_dma_traffic_on_both_sectors(dut: Any) -> None:
    """Land DMA writes beside a run of blocks in an order consistent with each.

    Each DMA write races a cbo.zero of its block; afterwards each written
    sector holds either all of its write or all zeros, consistently for the L1D
    and the agent.
    """
    b = ZeroCluster(dut)
    await b.reset()
    blocks = [0x80002000 + BLOCK * k for k in range(6)]
    for k, block in enumerate(blocks):
        b.preload(block, 20 + k)
    written = {}
    for k, block in enumerate(blocks):
        sector = block + (32 if k % 2 else 0)
        data = line_pattern(32, 0x30 + k)
        written[block] = (sector - block, data)
        await b.cbo_zero(block)
        await b.dma(sector, data)
    await b.wait("o_pending_store", 0)
    for block in blocks:
        offset, data = written[block]
        first = await b.read(block + offset)
        whole = first == (data & ((1 << 64) - 1))
        assert whole or first == 0, f"{block + offset:#x}: {first:#x}"
        expect = (
            {offset + 8 * w: (data >> (64 * w)) & ((1 << 64) - 1) for w in range(4)}
            if whole
            else {}
        )
        await b.check_block(block, expect)


class UpperSectorDeadlockError(AssertionError):
    """The queued DMA read blocks the PutM needed by its own predecessor."""


async def _expect_store_request(b: ZeroCluster, addr: int, *, zero: bool) -> None:
    """Check the home admission on either D port and record its cycle."""
    await b.wait("home_d_taken")
    opcode, q, address, _ = unpack(b.get("home_d_taken_d"), (4, 9, b.p, 299))
    assert opcode == (10 if zero else 1) and address == addr
    b.dut._log.info(
        "cycle %d %s %#x q=%#x", b.cycle, "GetMZero" if zero else "GetM", addr, q
    )


async def _zero_behind_miss(b: ZeroCluster, block: int) -> int:
    """Hold a look-ahead GrantMZero behind a miss that will evict its upper sector."""
    if b.line != BLOCK or len(b.dut.o_live_stores) < 3:
        pytest.skip("requires a two-sector grant and store look-ahead")
    await b.reset()
    upper = block + 32
    # A 256-byte stride aliases this four-way L1D. Make upper the dirty
    # victim, then miss in the same set but the other home set (bit 6 XOR 9).
    await b.store(upper, PATTERN)
    await b.wait("o_pending_store", 0)
    for _ in range(2):
        for k in range(1, 4):
            await b.read(upper + k * 0x100)
    head = upper + 0x600
    b.read_delay = 64
    await b.store(head, 1)
    await _expect_store_request(b, head, zero=False)
    await b.wait("o_mem_req_valid")
    assert not b.get("o_mem_req_write") and b.get("o_mem_req_addr") == head & -BLOCK
    b.dut._log.info("cycle %d memory read %#x", b.cycle, b.get("o_mem_req_addr"))
    await b.tick()
    await b.cbo_zero(block)
    await _expect_store_request(b, block, zero=True)
    await b.wait("g_valid", limit=50)
    opcode, _, tid, addr, _, error = unpack(b.get("grant"), (3, 9, 6, b.p, 256, 1))
    assert opcode == 6 and addr == block and not error and b.get("g_ready")
    b.dut._log.info("cycle %d GrantMZero %#x tid=%d", b.cycle, block, tid)
    await b.tick()
    assert int(b.dut.hart.ep_grant_valid.value) & ~1
    return tid


@cocotb.test()
async def cbo_zero_upper_read_after_writeback(dut: Any) -> None:
    """Let the same dirty eviction drain before admitting the DMA read."""
    b = ZeroCluster(dut)
    block = 0x80000000
    await _zero_behind_miss(b, block)
    await b.wait("w_valid")
    put = unpack(b.get("put"), (1, 1, 1, b.p, 256, 1))
    assert put[3:5] == (block + 32, PATTERN)
    await b.wait("w_ready")
    assert b.get("w_valid")
    dut._log.info("cycle %d PutM %#x accepted", b.cycle, put[3])
    await b.wait("o_pending_store", 0)
    await b.wait("o_held_puts", 0)
    assert await b.dma(block + 32) == 0
    dut._log.info("cycle %d upper DMA read returned zeros", b.cycle)


@cocotb.xfail(
    reason="L2REV 1 queued upper-sector DMARead blocks PutM and GetMZero",
    raises=UpperSectorDeadlockError,
)
@cocotb.test()
async def l2rev_1_queued_upper_read(dut: Any) -> None:
    """L2REV 1. A DMA read behind GetMZero must let the twin's PutM drain."""
    b = ZeroCluster(dut)
    block = 0x80000000
    upper = block + 32
    tid = await _zero_behind_miss(b, block)
    # The normal DMA driver supplies the clock through Grant, Done and
    # Release. Observe its edges without holding any response channel.
    await b.set(i_agent_g_ready=1, i_agent_u_ready=1)
    slots = dut.home.completions
    before = int(slots.live.value)
    read = cocotb.start_soon(b.dma(upper))
    dma_mask = 0
    first_put = None
    stalled_since = None
    while not read.done():
        await First(RisingEdge(dut.i_clk), read.complete)
        if read.done():
            break
        if b.get("i_agent_valid") and b.get("o_agent_ready"):
            assert b.responses and not b.get("o_held_puts")
            dut._log.info(
                "cycle %d DMARead %#x, head reply due %d",
                b.cycle,
                upper,
                b.responses[0][0],
            )
        if int(dut.home.o_accepted.value):
            assert int(dut.home.o_accepted_opcode.value) == 7
            assert int(dut.home.o_accepted_addr.value) == upper
            dma_mask = int(slots.live.value) & ~before
            assert dma_mask.bit_count() == 1
        if b.get("i_mem_resp_valid"):
            dut._log.info(
                "cycle %d memory reply id=%d", b.cycle, b.get("i_mem_resp_id")
            )
        if b.get("g_valid") and b.get("g_ready"):
            op, _, granted, addr, _, error = unpack(
                b.get("grant"), (3, 9, 6, b.p, 256, 1)
            )
            assert not error
            dut._log.info("cycle %d Grant op=%d %#x tid=%d", b.cycle, op, addr, granted)
        if b.get("home_c_valid") and b.get("home_c_ready"):
            _, done, addr, _, _ = unpack(b.get("home_c"), (9, 6, b.p, 2, 1))
            dut._log.info("cycle %d Done %#x tid=%d", b.cycle, addr, done)
        if b.get("u_valid") and b.get("u_ready"):
            _, released, addr = unpack(b.get("release_message"), (9, 6, b.p))
            dut._log.info("cycle %d Release %#x tid=%d", b.cycle, addr, released)
        if b.get("w_valid") and first_put is None:
            first_put = b.get("put")
            put = unpack(first_put, (1, 1, 1, b.p, 256, 1))
            assert put[3:5] == (upper, PATTERN)
            dut._log.info("cycle %d PutM %#x data=%#x", b.cycle, upper, put[4])

        # Only the sustained three-way wait is an expected failure. A
        # different stall still trips the driver's ordinary timeout.
        stalled = (
            b.get("w_valid")
            and not b.get("w_ready")
            and b.get("put") == first_put
            and int(dut.hart.twin_fill_q.value)
            and int(dut.hart.pending_blocked.value)
            and int(dut.home.put_busy.value)
            and not b.responses
            and not b.get("o_mem_req_valid")
        )
        if not stalled:
            stalled_since = None
            continue
        if stalled_since is None:
            stalled_since = b.cycle
        if b.cycle - stalled_since == 256:
            assert int(dut.hart.pending_addr_q.value) == upper
            assert int(dut.hart.twin_wb_ok.value) and not int(dut.hart.twin_ready.value)
            assert int(dut.home.put_selected_q.value) and not int(
                dut.home.put_blocked.value
            )
            assert dma_mask and int(slots.put_sector_live_q.value) == dma_mask
            assert int(slots.live.value) == dma_mask | (1 << tid)
            dma_slot = dma_mask.bit_length() - 1
            assert int(slots.predecessors_q[dma_slot].value) == 1 << tid
            dut._log.info(
                "cycles %d..%d PutM W=1/0 busy=1 twin_ready=0 live_stores=%#x "
                "DMA slot=%d predecessor tid=%d",
                stalled_since,
                b.cycle,
                b.get("o_live_stores"),
                dma_slot,
                tid,
            )
            raise UpperSectorDeadlockError("queued DMARead blocked PutM and GetMZero")

    assert await read == 0, "DMA ordered after GetMZero must see zeros"
    await b.wait("o_pending_store", 0)
    await b.wait("o_held_puts", 0)


@cocotb.test()
async def cbo_zero_twin_waits_for_live_writeback(dut: Any) -> None:
    """Keep a cbo.zero twin from looking ahead past a live write-back of its sector.

    With 32-byte home lines, look-ahead may acquire a cbo.zero twin once its
    conflict snapshot is valid. Hold a dirty eviction of the upper sector in
    wb_live, warm all four store-buffer slots with an unrelated address, stall
    the head store on an endpoint, and push cbo.zero. The twin allocation must
    not reuse the slot's previous conflict bits to launch GetMZero beside the
    live write-back.
    """
    b = ZeroCluster(dut)
    await b.reset()
    block = 0x80003000
    upper = block + 32
    stale = 0xDEADBEEF_CAFEBABE
    # Fill three ways of upper's L1D set with clean lines first, then install
    # upper as the fourth way (Modified) so upper is the youngest in the home
    # while clean lines sit ahead of it for non-inclusive home replacement.
    for k in range(1, 4):
        await b.read(upper + 0x100 * k)
    await b.store(upper, stale)
    await b.wait("o_pending_store", 0)
    # Re-touch the three clean lines in the L1D so upper becomes the L1D victim.
    for k in range(1, 4):
        await b.read(upper + 0x100 * k)

    # Hold W acceptance so evicting the dirty upper sector freezes it in wb_live.
    await b.set(i_hold_write=1)
    upper_in_wb = False
    for k in range(4, 12):
        await b.read(upper + 0x100 * k)
        wb_live = int(b.dut.hart.wb_live.value)
        wb_addr = int(b.dut.hart.wb_addr.value)
        for slot in range(2):
            if (wb_live & (1 << slot)) and (
                ((wb_addr >> (b.p * slot)) & ((1 << b.p) - 1)) == upper
            ):
                upper_in_wb = True
                break
        if upper_in_wb:
            break
    assert upper_in_wb, "dirty upper sector was not frozen in wb_live"
    await b.wait("o_pending_store", 0)
    await b.wait("o_write_inflight", 0)

    # Overwrite every store-buffer slot's address with an unrelated sector in a
    # different home set so stale snapshot bits would report no conflict.
    unrelated = 0x800030C0
    for _ in range(4):
        await b.store(unrelated, 0x11112222_33334444)
        await b.wait("o_pending_store", 0)
        await b.wait("o_write_inflight", 0)

    # Stall the head store on endpoint 0, then queue cbo.zero for block.
    saved_delay = b.read_delay
    b.read_delay = 50
    try:
        head_addr = 0x80003500
        await b.store(head_addr, 0x55556666_77778888)
        for _ in range(40):
            if int(b.dut.hart.store_acquired.value) != 0:
                break
            await b.tick()
        assert int(b.dut.hart.store_acquired.value) != 0
        await b.cbo_zero(block)

        # While the write-back of upper stays frozen in wb_live, look-ahead must
        # not select upper or acquire it on a nonzero store endpoint.
        for _ in range(80):
            wb_live = int(b.dut.hart.wb_live.value)
            wb_addr = int(b.dut.hart.wb_addr.value)
            wb_holds_upper = any(
                (wb_live & (1 << slot))
                and (((wb_addr >> (b.p * slot)) & ((1 << b.p) - 1)) == upper)
                for slot in range(2)
            )
            assert wb_holds_upper, "write-back drained while i_hold_write was asserted"
            phase_q = int(b.dut.hart.phase_q.value)
            if (
                phase_q not in (5, 6)
                and int(b.dut.hart.look_valid_q.value)
                and (int(b.dut.hart.look_addr_q.value) >> 5) == (upper >> 5)
            ):
                raise AssertionError(
                    "look-ahead selected twin sector while its write-back was live"
                )
            await b.tick()
    finally:
        b.read_delay = saved_delay
        await b.set(i_hold_write=0)

    await b.wait("o_pending_store", 0)
    await b.check_block(block)
