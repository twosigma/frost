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

"""Store queue model with a circular buffer and writes in allocation order.

Every size drains in one 64-bit beat (hw/rtl/README.md, "Data-tier bus contract").
"""

from dataclasses import dataclass
from config import FLEN, MASK_XLEN

# Width constants from riscv_pkg
ROB_TAG_WIDTH = 5
SQ_DEPTH = 16

MASK_TAG = (1 << ROB_TAG_WIDTH) - 1
MASK64 = (1 << FLEN) - 1

# mem_size_e values
MEM_SIZE_BYTE = 0
MEM_SIZE_HALF = 1
MEM_SIZE_WORD = 2
MEM_SIZE_DOUBLE = 3


@dataclass
class SQEntry:
    """One store queue entry."""

    sequence: int = -1
    valid: bool = False
    rob_tag: int = 0
    is_fp: bool = False
    addr_valid: bool = False
    address: int = 0
    data_valid: bool = False
    data: int = 0
    size: int = MEM_SIZE_WORD
    is_mmio: bool = False
    committed: bool = False
    sent: bool = False
    is_sc: bool = False


@dataclass
class ForwardResult:
    """Store-to-load forwarding result."""

    match: bool = False
    can_forward: bool = False
    data: int = 0


@dataclass
class MemWriteReq:
    """Memory write request."""

    en: bool = False
    addr: int = 0
    data: int = 0
    byte_en: int = 0


def is_younger(entry_tag: int, flush_tag: int, head: int) -> bool:
    """Check if entry_tag is younger than flush_tag relative to head."""
    mask = MASK_TAG
    entry_age = (entry_tag - head) & mask
    flush_age = (flush_tag - head) & mask
    return entry_age > flush_age


class SQModel:
    """Golden model for the store queue."""

    def __init__(self, depth: int = SQ_DEPTH) -> None:
        """Initialize with empty state."""
        self.depth = depth
        self._ptr_wrap = 2 * depth
        self.reset()

    def reset(self) -> None:
        """Reset owners, delayed recovery and downstream obligations."""
        self.entries = [SQEntry() for _ in range(self.depth)]
        self.head_ptr = 0
        self.tail_ptr = 0
        self.next_sequence = 0
        self.inflight: list[SQEntry] = []
        self.downstream: list[int] = []
        self.selected_sc: int | None = None
        self.registered_idle = True
        self.pullback_pending = False

    @property
    def head_idx(self) -> int:
        """Return the head pointer index within the circular buffer."""
        return self.head_ptr % self.depth

    @property
    def tail_idx(self) -> int:
        """Return the tail pointer index within the circular buffer."""
        return self.tail_ptr % self.depth

    @property
    def count(self) -> int:
        """Return the number of valid entries."""
        return sum(1 for e in self.entries if e.valid)

    @property
    def window_occupancy(self) -> int:
        """Ring window size (tail - head); capacity consumed including holes."""
        return (self.tail_ptr - self.head_ptr) % self._ptr_wrap

    @property
    def full(self) -> bool:
        """Return whether the ring window is full, holes included.

        The RTL allocates only at the tail, so a hole left by a discarded SC
        holds its capacity until the head passes it or a flush reclaims it.
        """
        return self.window_occupancy >= self.depth

    @property
    def empty(self) -> bool:
        """Return whether the store queue is empty."""
        return self.count == 0

    def alloc(
        self,
        rob_tag: int,
        is_fp: bool,
        size: int,
        is_sc: bool = False,
        addr_valid: bool = False,
        address: int = 0,
        is_mmio: bool = False,
    ) -> bool:
        """Allocate a new entry at the ring tail. Returns True if successful."""
        assert not self.pullback_pending, "dispatch during tail recovery"
        if self.full:
            return False
        ptr = self.tail_ptr
        idx = ptr % self.depth
        assert not self.entries[idx].valid, "tail allocation hit a valid entry"
        e = self.entries[idx] = SQEntry(sequence=self.next_sequence)
        self.next_sequence += 1
        e.valid = True
        e.rob_tag = rob_tag & MASK_TAG
        e.is_fp = is_fp
        e.addr_valid = addr_valid
        e.address = address & MASK_XLEN
        e.data_valid = False
        e.data = 0
        e.size = size
        e.is_mmio = is_mmio
        e.committed = False
        e.sent = False
        e.is_sc = is_sc
        self.tail_ptr = (ptr + 1) % self._ptr_wrap
        return True

    @property
    def local_committed_empty(self) -> bool:
        """Check only the entries still owned by the SQ."""
        return not any(e.valid and e.committed for e in self.entries)

    def committed_empty(self, *, cached_strobe: bool) -> bool:
        """Predict all four externally visible committed-empty outputs."""
        return (
            self.registered_idle
            and not self.downstream
            and self.selected_sc is None
            and not cached_strobe
        )

    def advance_edge(self, *, committing: bool = False, flushing: bool = False) -> None:
        """Sample pre-edge state before applying allocations, commits and dones.

        A combinational or registered commit on either slot holds drain low.
        The head freezes through a flush and the following tail recovery.
        """
        self.registered_idle = self.local_committed_empty and not committing
        if flushing:
            return
        if self.pullback_pending:
            self.recover_tail()
        else:
            self.advance_head()

    def sc_discard(self, rob_tag: int) -> None:
        """Discard a failed SC entry."""
        tag = rob_tag & MASK_TAG
        for e in self.entries:
            if e.valid and not e.committed and e.is_sc and e.rob_tag == tag:
                e.valid = False

    def addr_update(self, rob_tag: int, address: int, is_mmio: bool = False) -> None:
        """Update address for matching entry."""
        for e in self.entries:
            if e.valid and not e.addr_valid and e.rob_tag == (rob_tag & MASK_TAG):
                e.addr_valid = True
                e.address = address & MASK_XLEN
                e.is_mmio = is_mmio

    def data_update(self, rob_tag: int, data: int) -> None:
        """Update data for matching entry."""
        for e in self.entries:
            if e.valid and not e.data_valid and e.rob_tag == (rob_tag & MASK_TAG):
                e.data_valid = True
                e.data = data & MASK64

    def commit(self, rob_tag: int) -> None:
        """Mark matching entry as committed."""
        for e in self.entries:
            if e.valid and not e.committed and e.rob_tag == (rob_tag & MASK_TAG):
                e.committed = True
                self.registered_idle = False

    def mem_write_initiate(self) -> SQEntry:
        """Bind a bus launch to the oldest unsent allocation, even across holes."""
        for offset in range(self.window_occupancy):
            entry = self.entries[(self.head_idx + offset) % self.depth]
            if entry.valid and not entry.sent:
                assert entry.committed and entry.addr_valid and entry.data_valid, entry
                assert len(self.inflight) < 2, self.inflight
                entry.sent = True
                self.inflight.append(entry)
                return entry
        raise AssertionError("write without an unsent store")

    def mem_write_done(self, *, transfer: bool = False) -> SQEntry:
        """Free the oldest accepted launch and optionally hand it downstream."""
        assert self.inflight, "completion without a launch"
        owner = self.inflight.pop(0)
        assert owner.valid and owner.sent
        owner.valid = False
        if transfer:
            self.downstream.append(owner.sequence)
        return owner

    def install(self, sequence: int) -> None:
        """Release only the indicated downstream owner."""
        self.downstream.remove(sequence)

    def advance_head(self) -> None:
        """Advance head pointer past freed entries (collapse to tail when empty)."""
        while self.count and not self.entries[self.head_idx].valid:
            self.head_ptr = (self.head_ptr + 1) % self._ptr_wrap
        if self.count == 0:
            self.head_ptr = self.tail_ptr

    def flush_all(self) -> None:
        """Flush speculative stores only after committed work drains."""
        assert self.local_committed_empty and not self.inflight and not self.downstream
        assert self.selected_sc is None
        self.reset()

    def partial_flush(self, flush_tag: int, rob_head_tag: int) -> None:
        """Kill younger uncommitted entries and defer tail recovery one edge."""
        self.pullback_pending = True
        for e in self.entries:
            if (
                e.valid
                and not e.committed
                and is_younger(e.rob_tag, flush_tag & MASK_TAG, rob_head_tag & MASK_TAG)
            ):
                e.valid = False

    def recover_tail(self) -> None:
        """Reclaim the invalid suffix one cycle after the flush."""
        assert self.pullback_pending
        self.pullback_pending = False
        last_survivor_offset = None
        for offset in range(self.depth):
            if self.entries[(self.head_idx + offset) % self.depth].valid:
                last_survivor_offset = offset
        if last_survivor_offset is None:
            self.tail_ptr = self.head_ptr
        else:
            self.tail_ptr = (self.head_ptr + last_survivor_offset + 1) % self._ptr_wrap
