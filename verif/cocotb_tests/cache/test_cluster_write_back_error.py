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

"""A write-back that memory refuses, through the home and the tag controller.

The home writes back a dirty line whose capability tags differ from those
memory last held for it. Memory keeps its old bytes and answers with an error.
The tag controller has recorded the new tags by then, so the old bytes must
never be read with them: the home raises its fatal error, keeps the line's
write-back slot, and answers nothing for the line until a reset, which also
clears every tag.
"""

from typing import Any

import cocotb

from cocotb_tests.cache.l2_index import l2_alias
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_frost_cluster_memory import (
    CTAG_BITS,
    GET_M,
    GET_S,
    ClusterMemoryBench,
)
from config import RVY

LINE = 0x8000_4000
# A line of another set, not read before.
OTHER = 0x8005_5140
L2_BYTES = 2048
GRANT_M = 2
SECTOR_MASK = (1 << 256) - 1
OLD_BYTES = int.from_bytes(bytes(range(0x20, 0x40)), "little")
NEW_BYTES = int.from_bytes(bytes(range(0xA0, 0xC0)), "little")
# The tags of the sector's two granules in the accepted and the refused write.
OLD_TAGS, NEW_TAGS = 0b01, 0b10
HELD = 1 << 40


class WriteBackBench(ClusterMemoryBench):
    """Add a hart that writes lines back and the core's latched fatal stop."""

    def __init__(self, dut: Any, stop: bool) -> None:
        """Choose whether the fatal error comes back as i_fatal_error."""
        super().__init__(dut)
        self.stop = stop
        external_tags = bool(int(dut.EXTERNAL_TAGS.value))
        cached_tier = bool(int(dut.ENABLE_CACHED_TIER.value))
        self.tagged = bool(RVY) and not external_tags and cached_tier
        if self.tagged:
            assert hasattr(dut, "gen_tag_controller"), (
                "internal-tag RVY configuration is missing gen_tag_controller"
            )
        self.evictions = 0

    def stored_line_tags(self, address: int) -> int:
        """Read the capability tags currently held in the tag controller cache."""
        controller = self.dut.gen_tag_controller.tag_controller
        ddr_base = int(controller.DDR_BASE.value)
        off_bits = int(controller.OffBits.value)
        pos_bits = int(controller.PosBits.value)
        set_bits = int(controller.SetBits.value)
        ctag_bits = int(controller.CtagBits.value)
        tag_bits = int(controller.TagBits.value)
        granules = int(controller.Granules.value)
        line_idx = (address - ddr_base) >> off_bits
        tag_line = line_idx >> pos_bits
        pos = line_idx & ((1 << pos_bits) - 1)
        cache_set = tag_line & ((1 << set_bits) - 1)
        cache_ctag = tag_line >> set_bits
        entry = int(controller.cache_ram.ram[cache_set].value)
        valid = (entry >> (tag_bits + ctag_bits + 1)) & 1
        dirty = (entry >> (tag_bits + ctag_bits)) & 1
        ctag = (entry >> tag_bits) & ((1 << ctag_bits) - 1)
        assert valid == 1 and dirty == 1 and ctag == cache_ctag, (
            f"tag cache set {cache_set} for {address:#x} holds "
            f"valid={valid} dirty={dirty} ctag={ctag:#x} (expected {cache_ctag:#x})"
        )
        return (entry >> (pos * granules)) & ((1 << granules) - 1)

    def c_packet(self, grant: tuple[int, ...], written: bool = False) -> int:
        """Report the write of every GrantM."""
        return super().c_packet(grant, written or grant[0] == GRANT_M)

    async def tick(self, count: int = 1) -> None:
        """Latch a fatal error into the stop input, one edge later, until reset."""
        for _ in range(count):
            fatal = self.get("o_cache_fatal")
            await super().tick()
            if self.stop and fatal and not self.get("i_rst"):
                await self.set(i_fatal_error=1)

    async def request(self, opcode: int, address: int, slot: int) -> tuple[int, ...]:
        """Complete one hart demand and return its grant."""
        await self.offer(opcode, address, slot)
        for _ in range(400):
            if self.hart_grants and self.hart_releases:
                self.hart_releases.popleft()
                return self.hart_grants.popleft()
            await self.tick()
        raise AssertionError(f"demand {opcode} of {address:#x} did not finish")

    async def offer(
        self, opcode: int, address: int, slot: int, cycles: int = 200
    ) -> bool:
        """Present a hart demand until the home takes it, or for some cycles."""
        _, packet = self.hart_d_packet(opcode, address, slot=slot)
        await self.set(i_coherent_d_valid=1, i_coherent_d=packet)
        taken = False
        for _ in range(cycles):
            taken = bool(self.get("o_coherent_d_ready"))
            await self.tick()
            if taken:
                break
        await self.set(i_coherent_d_valid=0)
        return taken

    async def put(self, address: int, data: int, tags: int) -> None:
        """Write back an owned sector to the home."""
        packet = pack(
            (1, 0),
            (1, 0),
            (1, 0),
            (self.p, address),
            (256, data),
            (1, 0),
            (CTAG_BITS, tags if CTAG_BITS else 0),
        )
        await self.set(i_coherent_w_valid=1, i_coherent_w=packet)
        for _ in range(100):
            taken = bool(self.get("o_coherent_w_ready"))
            await self.tick()
            if taken:
                break
        else:
            raise AssertionError("the home did not take the write-back")
        await self.set(i_coherent_w_valid=0)
        self.image[address] = data
        for _ in range(100):
            if self.get("o_coherent_wa_valid"):
                await self.tick()
                return
            await self.tick()
        raise AssertionError("the home did not acknowledge the write-back")

    async def evict(self) -> int:
        """Read other lines of the set until the line is written to memory."""
        for _ in range(16):
            self.evictions += 1
            other = l2_alias(
                LINE,
                0x8010_0000 + 0x3000 * self.evictions,
                L2_BYTES,
                addr_width=self.p,
            )
            await self.request(GET_S, other, 1)
            await self.tick(20)
            for cycle, address in self.axi_writes:
                if address == LINE:
                    return cycle
        raise AssertionError("the line was not evicted")

    def write_outstanding(self, address: int) -> bool:
        """Report whether a write of this line is sent and not answered."""
        return any(a == address for _, a in self.axi_writes) and bool(self._b_queue)

    async def restart(self, axi_reset: int) -> None:
        """Reset the cluster, with or without the bus, keeping memory."""
        # With registered leaves, the sources still owe their held offers
        # on the edge that samples the reset request.
        await self.set(i_rst=1)
        if not self.dut.memory_fabric.i_rst.value:
            await self.tick()
        assert self.dut.memory_fabric.i_rst.value
        for queue in (
            self.requests,
            self.image,
            self.dma_live,
            self.hart_grants,
            self.hart_releases,
            self._hart_c_queue,
            self._r_replies,
        ):
            queue.clear()
        if axi_reset:
            self._r_queue.clear()
            self._b_queue.clear()
        await self.set(
            i_axi_rst=axi_reset,
            i_fatal_error=0,
            i_coherent_d_valid=0,
            i_coherent_req_valid=0,
        )
        await self.tick(4)
        await self.set(i_rst=0, i_axi_rst=0)
        self.fatal_expected = False
        for _ in range(8192):
            await self.tick()
            if int(self.tier.home.array_init_done.value) and (
                not self.tagged
                or int(self.dut.gen_tag_controller.tag_controller.ready_q.value)
            ):
                return
        raise AssertionError("the cluster did not come out of reset")


@cocotb.test()
@cocotb.parametrize(stop=[True, False], axi_reset=[0, 1])
async def refused_write_back_never_pairs_old_bytes_with_new_tags(
    dut: Any, stop: bool, axi_reset: int
) -> None:
    """Refuse a write-back, read its line before and after the error, and reset.

    With stop the fatal error returns as the stop input, as in cpu_top;
    without it the home must contain the error alone. Every violation is
    collected, so one failure does not hide another.
    """
    b = WriteBackBench(dut, stop)
    await b.reset()
    old_tags = OLD_TAGS if b.tagged else 0

    # An accepted write-back first: memory and the tags hold the old pair.
    await b.request(GET_M, LINE, 0)
    await b.put(LINE, OLD_BYTES, OLD_TAGS)
    await b.evict()
    await b.tick(40)
    assert b.memory[LINE] & SECTOR_MASK == OLD_BYTES
    if b.tagged:
        assert b.stored_line_tags(LINE) & 0b11 == OLD_TAGS
    grant = await b.request(GET_S, LINE, 0)
    assert (grant[4], grant[6]) == (OLD_BYTES, old_tags)

    # New bytes and tags, whose write-back memory will refuse. Hold its answer.
    await b.request(GET_M, LINE, 0)
    await b.put(LINE, NEW_BYTES, NEW_TAGS)
    b.axi_writes.clear()
    b.axi_write_payloads.clear()
    b.refused_writes.add(LINE)
    b.axi_write_delay = HELD
    sent = await b.evict()
    line_writes = [
        (wdata, wstrb)
        for cycle, address, wdata, wstrb in b.axi_write_payloads
        if cycle == sent and address == LINE
    ]
    assert line_writes, f"no refused AXI write payload recorded for {LINE:#x}"
    wdata, wstrb = line_writes[-1]
    assert wstrb == (1 << b.line) - 1, f"unexpected write strobes {wstrb:#x}"
    assert (wdata & SECTOR_MASK) == NEW_BYTES, (
        f"refused write-back carried {wdata & SECTOR_MASK:#x}, expected NEW_BYTES"
    )
    assert b.memory[LINE] & SECTOR_MASK == OLD_BYTES
    assert not b.get("o_cache_fatal")
    if b.tagged:
        # The hazard is real: the controller already holds the new tags.
        controller = dut.gen_tag_controller.tag_controller
        assert int(controller.fifo_count_q.value) == 0
        # StIdle is encoded as 1 (StSweep is 0).
        assert int(controller.state_q.value) == 1
        actual_tags = b.stored_line_tags(LINE) & 0b11
        assert actual_tags == NEW_TAGS, (
            f"tag controller holds {actual_tags:#04b} for {LINE:#x}, "
            f"expected {NEW_TAGS:#04b} before releasing SLVERR"
        )

    problems: list[str] = []
    b.image[LINE] = None
    b.hart_grants.clear()
    b.hart_releases.clear()

    # The first read of the line is requested while the answer is outstanding.
    # A read of another line, requested after it, completes meanwhile, so the
    # line is blocked and not the port.
    if not await b.offer(GET_S, LINE, 2):
        problems.append("the home did not take the read before the error")
    await b.tick(20)
    before = len(b.axi_reads)
    if not await b.offer(GET_S, OTHER, 4):
        problems.append("the home did not take the read of another line")
    await b.tick(200)
    grants = [(reply[3], reply[4]) for reply in b.hart_grants]
    if (OTHER, b.expected_sector(OTHER)) not in grants:
        problems.append("a read of another line did not finish meanwhile")
    if all(address != OTHER for _, address in b.axi_reads[before:]):
        problems.append("the read of another line did not reach memory")
    if any(reply[3] & -64 == LINE for reply in b.hart_grants) or any(
        a == LINE and c > sent for c, a in b.axi_reads
    ):
        problems.append("a read passed the outstanding write-back")
    if not b.write_outstanding(LINE):
        problems.append("the write-back was answered too early")

    # Memory answers with an error.
    b.fatal_expected = True
    b.axi_write_delay = 3
    b._b_queue = [(b.cycle, axi_id, resp) for _, axi_id, resp in b._b_queue]
    await b.tick(60)
    if any(resp for _, _, resp in b._b_queue):
        problems.append("the error was not delivered")
    if not b.get("o_cache_fatal"):
        problems.append("the error did not set o_cache_fatal")
    elif b.get("o_cache_fatal_addr") != LINE:
        problems.append(f"fatal address {b.get('o_cache_fatal_addr'):#x}")

    # The second read is requested after it, from the hart and from DMA. Each
    # source holds its request until it is taken or the cluster is reset.
    if b.get("i_coherent_d_valid"):
        problems.append("the hart's port is still busy")
    _, packet = b.hart_d_packet(GET_S, LINE, slot=3)
    await b.set(
        i_coherent_d_valid=1,
        i_coherent_d=packet,
        i_coherent_req_valid=1,
        i_coherent_req_addr=LINE,
        i_coherent_req_id=5,
    )
    for _ in range(900):
        taken = {
            "i_coherent_d_valid": b.get("o_coherent_d_ready"),
            "i_coherent_req_valid": b.get("o_coherent_req_ready"),
        }
        await b.tick()
        await b.set(**{name: 0 for name, ready in taken.items() if ready})

    for cycle, address in b.axi_reads:
        if address == LINE and cycle > sent:
            problems.append(f"a read of the line reached memory in cycle {cycle}")
    for reply in b.hart_grants:
        if reply[3] & -64 == LINE:
            kind = {OLD_BYTES: "old", NEW_BYTES: "new"}.get(reply[4], "other")
            problems.append(f"a grant returned {kind} bytes with tags {reply[6]:#04b}")
    for reply in b.dma_responses:
        problems.append(f"DMA returned {reply[1]:#x}")
    if not b.get("o_cache_fatal"):
        problems.append("o_cache_fatal did not stay set")

    # Only a reset releases the line: the old bytes, with no tag.
    reads = len(b.axi_reads)
    await b.restart(axi_reset)
    b.image[LINE] = None
    if b.get("o_cache_fatal"):
        problems.append("o_cache_fatal survived the reset")
    for address in (LINE, LINE + 32):
        grant = await b.request(GET_S, address, 0)
        expected = OLD_BYTES if address == LINE else b.expected_sector(address)
        if (grant[4], grant[5], grant[6]) != (expected, 0, 0):
            problems.append(
                f"after reset {address:#x} returned {grant[4]:#x} "
                f"with tags {grant[6]:#04b}"
            )
    if all(address != LINE for _, address in b.axi_reads[reads:]):
        problems.append("the read after reset did not reach memory")
    assert not problems, "; ".join(problems)
