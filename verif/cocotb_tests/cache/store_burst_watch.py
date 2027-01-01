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

"""Follow the cached_store_burst_test stores from retirement to installation."""

from collections import Counter, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests.cpu_structs import COMMIT_FIELDS, ROB_TAG_WIDTH
from config import VAL_W, XLEN
from utils.packed_structs import unpack_struct

ECALL_FROM_M = 11
CELLS = 0x81080000
MODIFIED = 3
READ_AMO = 2
HEADER = [("valid", 1), ("tag", ROB_TAG_WIDTH)]
ALLOC_FIELDS = HEADER + [
    ("fp", 1),
    ("size", 2),
    ("sc", 1),
    ("zero", 1),
    ("cmo", 1),
    ("kind", 2),
    ("addr_valid", 1),
    ("address", XLEN),
    ("mmio", 1),
]
ADDRESS_FIELDS = HEADER + [("address", XLEN), ("mmio", 1)]
# sq_data_update_t holds a full integer value, including capability metadata.
DATA_FIELDS = HEADER + [("data", VAL_W)]


@dataclass
class Beat:
    """One dword with only the enabled lanes populated."""

    address: int
    mask: int
    data: int

    def check(self, address: int, mask: int, data: int) -> None:
        """Compare the address, strobes and every written byte."""
        assert (address, mask) == (self.address, self.mask), (self, hex(address), mask)
        assert data & expanded(mask) == self.data, (self, hex(data))


def expanded(mask: int) -> int:
    """Expand byte enables to a bit mask."""
    return sum(255 << (8 * i) for i in range(mask.bit_length()) if mask >> i & 1)


def program_stores() -> Iterator[Beat]:
    """Ordinary cached stores in the program, excluding SC and AMO writes."""
    for i in range(64):
        yield Beat(CELLS + i * 8, 255, i)
    # Merged load, FENCE.I, ECALL, LR/SC, AMOADD. The final two bursts
    # leave word 5 untouched. Only ECALL also writes a fresh page.
    for iteration in range(1, 17):
        for phase, count in enumerate((1, 4, 4, 3, 3), start=1):
            low = 8 * (iteration - 1) + phase
            data = (iteration << 56) + low
            for word in (0, 1, 4, 5)[:count]:
                yield Beat(CELLS + word * 8, 255, data + word * 256)
            if phase <= 2:
                yield Beat(CELLS + 1, 2, low << 8)
                yield Beat(CELLS + 2, 12, low << 16)
            if phase == 3:
                yield Beat(CELLS + iteration * 4096, 255, data + 6 * 256)


@dataclass
class Sector:
    """The newest contributor wins each byte until the record seals."""

    address: int
    data: int = 0
    mask: int = 0
    count: int = 0
    sealed: bool = False
    pending: set[int] = field(default_factory=set)

    def add(self, beat: Beat) -> None:
        """Retain the merged bytes even while individual drains await done."""
        offset = beat.address & 24
        self.pending.add(offset)
        self.count += 1
        self.mask |= beat.mask << offset
        self.data &= ~(expanded(beat.mask) << (offset * 8))
        self.data |= beat.data << (offset * 8)

    def drain(self) -> Beat:
        """Send the lowest outstanding dword once."""
        self.sealed = True
        offset = min(self.pending)
        self.pending.remove(offset)
        return Beat(
            self.address + offset,
            (self.mask >> offset) & 255,
            (self.data >> (8 * offset)) & ((1 << 64) - 1),
        )


class StoreBurstWatch:
    """Predict SQ, write buffer and L1D ownership independently of pending."""

    def __init__(self, dut: Any) -> None:
        """Locate the production drain and store ownership signals."""
        self.hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.cpu = self.hart.cpu_inst
        self.cache = self.hart.gen_coherent_tier.hart_cache.l1d
        self.capacity = len(self.cache.o_block_valid)
        self.sq = self.cpu.u_tomasulo.u_sq
        self.wb = self.cpu.u_tomasulo.gen_store_wbuf.u_wbuf
        self.rob = self.cpu.u_tomasulo.u_rob
        self._reset()

    def _reset(self) -> None:
        self.hits: Counter[str] = Counter()
        self.edge = 0
        self.expected = deque(program_stores())
        self.sizes: dict[int, int] = {}
        self.operands: dict[int, Beat] = {}
        self.committed: deque[tuple[int, Beat]] = deque()
        self.commit_tags: list[int | None] = [None, None]
        self.absorbed = False
        self.buffer: deque[Sector] = deque()
        self.send: Beat | None = None
        self.last = False
        self.ack: bool | None = None
        self.age = self.idle = 0
        self.force = self.blocked = False
        self.records: deque[Sector] = deque()
        self.head = 0
        self.install: int | None = None
        self.fence_wait = self.trap_wait = False

    def _retire(self, debt: bool) -> None:
        """Bind each committed tag to its own address and program bytes."""
        for alloc in (self.sq.i_alloc, self.sq.i_alloc_2):
            request = unpack_struct(ALLOC_FIELDS, int(alloc.value))
            if request["valid"]:
                # Reallocation discards any speculative data from a killed tag.
                self.operands.pop(request["tag"], None)
                self.sizes[request["tag"]] = 1 << request["size"]
        update = unpack_struct(ADDRESS_FIELDS, int(self.sq.i_addr_update.value))
        if update["valid"]:
            tag, addr = update["tag"], update["address"]
            src = unpack_struct(DATA_FIELDS, int(self.sq.i_data_update.value))
            assert src["valid"] and src["tag"] == tag
            size = self.sizes[tag]
            mask = ((1 << size) - 1) << (addr & 7)
            data = (src["data"] << (8 * (addr & 7))) & expanded(mask)
            self.operands[tag] = Beat(addr, mask, data)
        for lane, (bus, valid, tag_port) in enumerate(
            (
                (
                    self.cpu.rob_commit_comb,
                    self.sq.i_commit_valid,
                    self.sq.i_commit_rob_tag,
                ),
                (
                    self.cpu.rob_commit_comb_2,
                    self.sq.i_commit_valid_2,
                    self.sq.i_commit_rob_tag_2,
                ),
            )
        ):
            # Registered retirement transfers the cached store to the SQ.
            if self.commit_tags[lane] is not None:
                assert (
                    int(valid.value) and int(tag_port.value) == self.commit_tags[lane]
                )
                self.commit_tags[lane] = None
            op = unpack_struct(COMMIT_FIELDS, int(bus.value))
            if not op["valid"] or op["exception"]:
                continue
            if op["is_fence_i"] or op["is_fence"] or op["is_amo"] or op["is_sc"]:
                assert not debt and not self.committed, (self.edge, op)
                if op["is_fence_i"] and self.fence_wait:
                    self.hits["fence_commit"] += 1
                    self.fence_wait = False
            elif op["is_store"] or op["is_fp_store"]:
                tag = op["tag"]
                beat = self.operands.pop(tag)
                # A DDR-linked image also stores globals outside the cells array.
                if beat.address >= 0x80000000:
                    if CELLS <= beat.address < CELLS + 17 * 4096:
                        expected = self.expected.popleft()
                        assert beat == expected, (self.edge, tag, beat, expected)
                    self.commit_tags[lane] = tag
                    self.committed.append((tag, beat))
                    self.hits["commit"] += 1

    def _transfer(self) -> Beat | None:
        """Consume exactly one matching committed operation at the SQ port."""
        w = self.wb
        if self.absorbed:
            assert int(self.sq.i_mem_write_done.value)
        if not int(w.i_sq_write_en.value):
            return None
        if not int(w.i_sq_write_is_cached.value) or int(w.i_sq_write_sc.value):
            return None
        tag, beat = self.committed.popleft()
        assert int(w.i_sq_write_tag.value) == tag
        beat.check(
            int(w.i_sq_write_addr.value),
            int(w.i_sq_write_byte_en.value),
            int(w.i_sq_write_data.value),
        )
        return beat

    def _load_wait(self) -> bool:
        """Detect a load that forces the youngest matching dword to drain."""
        w = self.wb
        if int(w.i_check_capture_valid.value):
            addr = int(w.i_check_addr.value)
            size = 1 << int(w.i_check_size.value)
            need = ((1 << size) - 1) << (addr & (8 - size))
            for record in reversed(self.buffer):
                mask = (record.mask >> (addr & 24)) & 255
                if record.address == addr & -32 and mask:
                    return mask & need != need
        return False

    def _buffer(self, beat: Beat | None) -> None:
        """Gather for four idle cycles and issue in order under L1D credit."""
        w = self.wb
        assert int(w.o_count.value) == len(self.buffer)
        assert int(self.sq.i_coherent_store_pending.value) == bool(
            self.buffer or self.records
        )
        if self.ack is not None or self.buffer:
            assert int(w.i_write_done.value) == (self.ack is not None)
        entry = next((r for r in self.buffer if r.pending), None)
        forced = self.force or self.age >= 16
        self.force = self._load_wait() or bool(int(w.i_sq_waits_drain.value))
        yielding = self.blocked and len(self.buffer) < 3 and not forced
        self.blocked = bool(int(w.i_lq_launch_blocked.value))
        youngest = self.buffer[-1] if self.buffer else None
        next_beat = None
        if entry is not None:
            gathering = (
                entry is youngest
                and not forced
                and (beat is not None or (not entry.sealed and self.idle < 4))
            )
            if not gathering and not yielding and int(w.i_l1d_store_ready.value):
                next_beat = entry.drain()
        self.age = self.age + 1 if entry and not next_beat else 0
        self.idle = 0 if beat else self.idle + 1
        if beat:
            base = beat.address & -32
            if (
                youngest is None
                or youngest.sealed
                or youngest.address != base
                or (entry is youngest and forced)
            ):
                youngest = Sector(base)
                self.buffer.append(youngest)
            else:
                self.hits["gather"] += 1
            youngest.add(beat)
        if self.ack:
            assert not self.buffer.popleft().pending
        self.ack = self.last if self.send else None
        self.send = next_beat
        self.last = entry is not None and not entry.pending
        self.absorbed = beat is not None

    def _ownership(self) -> bool:
        """Check pre-edge ownership through the last completed installation."""
        c = self.cache
        n = len(self.records)
        assert int(c.o_pending_store.value) == bool(n), (self.edge, self.records)
        assert int(c.store_count.value) == n
        assert int(c.tail_q.value) == (n > 1)
        atomic = int(c.o_atomic_live.value)
        if not atomic:
            valid = sum(1 << ((self.head + i) % self.capacity) for i in range(n))
            assert int(c.o_block_valid.value) == valid
        if n:
            width = len(c.o_block_addr) // self.capacity
            for i, record in enumerate(self.records):
                slot = (self.head + i) % self.capacity
                addr = (int(c.o_block_addr.value) >> (slot * width)) & (
                    (1 << width) - 1
                )
                assert addr == record.address, (self.edge, slot, hex(addr), record)
                assert (
                    int(c.store_contributors.value) >> (slot * 6)
                ) & 63 == record.count
            if n > 1:
                self.hits["two"] += 1
            if (
                int(self.cpu.trap_pending.value)
                and int(self.rob.o_trap_cause.value) == ECALL_FROM_M
            ):
                self.hits["trap"] += 1
                self.trap_wait = True
            if int(self.rob.head_f_is_fence_i.value):
                self.hits["fence"] += 1
                self.fence_wait = True
        debt = bool(n or self.buffer or self.committed or self.absorbed)
        if debt:
            assert not int(self.sq.o_committed_empty.value)
            assert not int(self.sq.o_committed_empty_rob.value)
            assert not int(self.sq.o_committed_empty_trap.value)
            assert not int(self.sq.o_committed_empty_lq.value)
            assert not atomic
            assert not (int(c.i_sc_valid.value) and int(c.o_sc_ready.value))
            assert not (
                int(c.i_read_valid.value) and int(c.i_read_kind.value) == READ_AMO
            )
        if int(self.cpu.trap_taken.value):
            assert not debt, "trap taken with a pending cached store"
            if self.trap_wait:
                self.hits["trap_taken"] += 1
                self.trap_wait = False
        return debt

    def _cache(self, beat: Beat | None) -> None:
        """Predict physical records and retire only a completed array write."""
        c = self.cache
        mask = int(c.i_write_mask.value)
        assert bool(mask and not int(c.i_write_atomic.value)) == bool(beat), (
            self.edge,
            beat,
            mask,
        )
        if beat:
            beat.check(int(c.i_address.value), mask, int(c.i_write_data.value))
            self.hits["beat"] += 1
        array = c.array
        pop = self.install == self.edge
        assert int(c.store_pop.value) == pop, (self.edge, self.install, self.records)
        if pop:
            assert int(array.o_update_done.value)
            self.hits["installed_beats"] += self.records.popleft().count
            self.hits["install"] += 1
            self.head = (self.head + 1) % self.capacity
            self.install = None
        if (
            self.records
            and int(array.i_update_valid.value)
            and int(array.o_update_ready.value)
            and int(array.i_update_state.value) == MODIFIED
            and int(array.i_update_mask.value)
        ):
            head = self.records[0]
            assert head.sealed and self.install is None
            assert int(array.i_update_addr.value) == head.address
            assert int(array.i_update_mask.value) & head.mask == head.mask
            assert int(array.i_update_data.value) & expanded(head.mask) == head.data
            # A masked write completes two edges after acceptance.
            # With overlap the array blocks another write through that edge.
            self.install = self.edge + 2
        combined = False
        if beat:
            base = beat.address & -32
            combined = bool(
                self.records
                and not self.records[-1].sealed
                and self.records[-1].address == base
            )
            if not combined:
                self.records.append(Sector(base))
                assert len(self.records) <= self.capacity
            record = self.records[-1]
            record.add(beat)
            if record.count == 32:
                record.sealed = True
        assert int(c.store_combined.value) == combined
        if int(c.store_seal.value):
            self.records[0].sealed = True
        if int(c.store_acquire.value) and int(c.pair_acquire_q.value):
            # Look-ahead may acquire a pair behind the current head.
            age = (
                int(c.store_buffer.i_acquire_index.value) - self.head
            ) % self.capacity
            lower, upper = self.records[age], self.records[age + 1]
            assert lower.address % 64 == 0 and lower.address + 32 == upper.address
            assert lower.mask == upper.mask == (1 << 32) - 1
            upper.sealed = True
        if int(c.o_sc_write_done.value):
            self.hits["sc"] += 1
        if int(c.atomic_done_q.value) and not int(c.atomic_sc_q.value):
            self.hits["amo"] += 1

    async def run(self) -> None:
        """Sample every CPU cycle across both reset-separated program runs."""
        while True:
            await FallingEdge(self.hart.i_clk)
            if int(self.hart.rst_self.value):
                self._reset()
                continue
            self.edge += 1
            debt = self._ownership()
            self._retire(debt)
            beat = self.send
            self._buffer(self._transfer())
            self._cache(beat)

    def verify(self) -> None:
        """Require a complete drain and actual retirement after both waits."""
        cocotb.log.info("Store burst events %s", self.hits)
        assert not (self.expected or self.committed or self.buffer or self.records)
        assert not (
            self.absorbed
            or self.send
            or self.install
            or self.fence_wait
            or self.trap_wait
        )
        assert self.ack is None and self.hits["installed_beats"] == self.hits["beat"]
        for event in (
            "two",
            "trap",
            "trap_taken",
            "fence",
            "fence_commit",
            "install",
            "sc",
            "amo",
        ):
            assert self.hits[event], f"store burst missed {event}: {self.hits}"
