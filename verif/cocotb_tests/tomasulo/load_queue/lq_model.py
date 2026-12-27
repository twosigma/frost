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

"""Functional load queue oracle for the standalone fixture.

Track accepted fast and cached reads across slot reuse. The caller supplies
the launch and response edges, SQ verdicts, ROB head and recovery inputs.
"""

from dataclasses import dataclass
from config import MASK32, MASK64, MASK_XLEN, XLEN
from ..fu_shims.fp_shim_interface import _parse_instr_op_enum

_INSTR_OPS = _parse_instr_op_enum()
_MINMAX_OPS = {_INSTR_OPS[f"AMO{kind}"] for kind in ("MIN", "MAX", "MINU", "MAXU")}

# Width constants from riscv_pkg
ROB_TAG_WIDTH = 5
LQ_DEPTH = 8

MASK_TAG = (1 << ROB_TAG_WIDTH) - 1

# mem_size_e values
MEM_SIZE_BYTE = 0
MEM_SIZE_HALF = 1
MEM_SIZE_WORD = 2
MEM_SIZE_DOUBLE = 3


@dataclass
class LQEntry:
    """One load queue entry."""

    generation: int = -1
    error: bool = False
    valid: bool = False
    rob_tag: int = 0
    is_fp: bool = False
    addr_valid: bool = False
    address: int = 0
    size: int = MEM_SIZE_WORD
    sign_ext: bool = False
    is_mmio: bool = False
    issued: bool = False
    data_valid: bool = False
    data: int = 0
    forwarded: bool = False
    is_lr: bool = False
    is_amo: bool = False
    amo_op: int = 0
    amo_rs2: int = 0


@dataclass
class FuComplete:
    """FU completion result."""

    valid: bool = False
    tag: int = 0
    value: int = 0
    exception: bool = False
    exc_cause: int = 0
    fp_flags: int = 0


@dataclass
class SQForwardResult:
    """Store-to-load forwarding result."""

    match: bool = False
    can_forward: bool = False
    data: int = 0


def sign_extend_to_xlen(val: int, width: int) -> int:
    """Sign-extend ``width`` low bits to the configured architectural XLEN."""
    assert 0 < width <= XLEN
    value_mask = (1 << width) - 1
    val &= value_mask
    if val & (1 << (width - 1)):
        val |= MASK_XLEN ^ value_mask
    return val


def sign_extend_byte(val: int, unsigned: bool) -> int:
    """Sign/zero extend a byte to XLEN bits."""
    val &= 0xFF
    return val if unsigned else sign_extend_to_xlen(val, 8)


def sign_extend_half(val: int, unsigned: bool) -> int:
    """Sign/zero extend a halfword to XLEN bits."""
    val &= 0xFFFF
    return val if unsigned else sign_extend_to_xlen(val, 16)


def load_unit_model(size: int, sign_ext: bool, address: int, raw_data: int) -> int:
    """Extract and extend a byte, halfword, word or dword from an aligned 64-bit beat.

    addr[2:0] selects the lane (hw/rtl/README.md, "Data-tier bus contract").
    """
    raw_data = raw_data & MASK64
    if size == MEM_SIZE_DOUBLE:
        return raw_data
    if size == MEM_SIZE_BYTE:
        byte_sel = address & 0x7
        byte_val = (raw_data >> (byte_sel * 8)) & 0xFF
        return sign_extend_byte(byte_val, not sign_ext)
    elif size == MEM_SIZE_HALF:
        half_sel = (address >> 1) & 0x3
        half_val = (raw_data >> (half_sel * 16)) & 0xFFFF
        return sign_extend_half(half_val, not sign_ext)
    else:
        word_sel = (address >> 2) & 0x1
        word_val = (raw_data >> (word_sel * 32)) & MASK32
        return sign_extend_to_xlen(word_val, 32) if sign_ext else word_val


def is_younger(entry_tag: int, flush_tag: int, head: int) -> bool:
    """Check if entry_tag is younger than flush_tag relative to head."""
    mask = MASK_TAG
    entry_age = (entry_tag - head) & mask
    flush_age = (flush_tag - head) & mask
    return entry_age > flush_age


@dataclass
class ReadOwner:
    """One request generation, retained independently of LQ slot reuse."""

    entry: LQEntry
    accepted: bool
    drop: bool = False
    invalidated: bool = False
    suppress_lr: bool = False


def l0_index(address: int) -> int:
    """Hash the dword address in the standalone queue's 128-entry L0."""
    return ((address >> 3) & 127) ^ ((address >> 10) & 7)


def cached(address: int) -> bool:
    """Return whether the standalone fixture routes the read to DDR."""
    return 0x8000_0000 <= address < 0xC000_0000


def load_value(entry: LQEntry, beat: int) -> int:
    """Extract from an aligned response, L0 or SQ image, then box FP loads."""
    signed = entry.sign_ext or entry.is_lr or entry.is_amo
    value = load_unit_model(entry.size, signed, entry.address, beat)
    if entry.is_fp:
        payload = (1 << (8 << entry.size)) - 1
        return (MASK64 ^ payload) | (value & payload)
    return value


FAST = -1  # Untagged fast responses use a separate tracker.
CACHED_SLOTS = 8


class LQModel:
    """Predict ownership and values for the standalone load queue fixture."""

    def __init__(self, depth: int = LQ_DEPTH, *, forwarding: bool = False) -> None:
        """Start with no loads, responses, cache lines or reservation."""
        self.depth = depth
        self.forwarding = forwarding
        self.reset()

    def reset(self) -> None:
        """Reset all state, including accepted reads and L0 contents."""
        self.entries = [LQEntry() for _ in range(self.depth)]
        self.tail_ptr = 0
        self.next_generation = 0
        self.reads: dict[int, ReadOwner] = {}
        self.rob_head_tag = 0
        self.cdb_stage = FuComplete()
        self.cdb_generation: int | None = None
        self.lines: dict[int, tuple[int, int]] = {}
        self.reservation_valid = False
        self.reservation_addr = 0
        self.reservation_size = 0
        self.amo_write: LQEntry | None = None
        self.computing = False

    @property
    def mem_outstanding(self) -> bool:
        """Include accepted reads whose replies are owed only for discard."""
        return bool(self.reads)

    @property
    def count(self) -> int:
        """Return occupancy excluding a detached CDB result."""
        return sum(e.valid for e in self.entries)

    @property
    def full(self) -> bool:
        """Return whether all queue slots are live."""
        return self.count == self.depth

    @property
    def empty(self) -> bool:
        """Return whether the queue has no live entries."""
        return self.count == 0

    def alloc(
        self,
        rob_tag: int,
        is_fp: bool,
        size: int,
        sign_ext: bool,
        is_lr: bool = False,
        is_amo: bool = False,
        amo_op: int = 0,
    ) -> bool:
        """Create a fresh generation even when both the slot and tag repeat."""
        if self.full:
            return False
        while self.entries[self.tail_ptr].valid:
            self.tail_ptr = (self.tail_ptr + 1) % self.depth
        self.entries[self.tail_ptr] = LQEntry(
            generation=self.next_generation,
            valid=True,
            rob_tag=rob_tag & MASK_TAG,
            is_fp=is_fp,
            size=size,
            sign_ext=sign_ext,
            is_lr=is_lr,
            is_amo=is_amo,
            amo_op=amo_op,
        )
        self.next_generation += 1
        self.tail_ptr = (self.tail_ptr + 1) % self.depth
        return True

    def addr_update(
        self,
        rob_tag: int,
        address: int,
        is_mmio: bool = False,
        amo_rs2: int = 0,
    ) -> None:
        """Resolve the address on the live allocation only."""
        for e in self.entries:
            if e.valid and not e.addr_valid and e.rob_tag == (rob_tag & MASK_TAG):
                e.addr_valid = True
                e.address = address & MASK_XLEN
                e.is_mmio = is_mmio
                e.amo_rs2 = amo_rs2 & MASK_XLEN

    def ordered(self) -> list[LQEntry]:
        """Rank live tags from the current ROB head, including across wrap."""
        return sorted(
            (e for e in self.entries if e.valid),
            key=lambda e: ((e.rob_tag - self.rob_head_tag) & MASK_TAG, e.generation),
        )

    def candidate(
        self,
        rob_head_tag: int,
        sq_committed_empty: bool = True,
    ) -> LQEntry | None:
        """Select the oldest eligible read before consulting the SQ or L0."""
        self.rob_head_tag = rob_head_tag & MASK_TAG
        for e in self.ordered():
            if e.data_valid:
                continue
            head = e.rob_tag == self.rob_head_tag
            if e.is_amo:
                # Even an unresolved or issued AMO fences every younger
                # candidate through the end of the write.
                if not (head and sq_committed_empty and e.addr_valid and not e.issued):
                    return None
            if e.is_lr and not (head and sq_committed_empty):
                continue
            if e.is_mmio and not head:
                continue
            if e.addr_valid and not e.issued:
                return e
        return None

    def apply_forward(
        self,
        sq_forward: SQForwardResult,
        *,
        all_older_known: bool,
        rob_head_tag: int,
        sq_committed_empty: bool = True,
    ) -> bool:
        """Apply a permitted SQ forward from the complete aligned dword."""
        e = self.candidate(rob_head_tag, sq_committed_empty)
        if (
            e is None
            or e.is_mmio
            or e.is_lr
            or e.is_amo
            or not self.forwarding
            or not all_older_known
            or not sq_forward.match
            or not sq_forward.can_forward
        ):
            return False
        e.data = load_value(e, sq_forward.data)
        e.forwarded = e.data_valid = True
        return True

    def lookup(self, e: LQEntry) -> int | None:
        """Return a matching warm beat for an ordinary load only."""
        line = self.lines.get(l0_index(e.address))
        if (
            not e.is_lr
            and not e.is_amo
            and not e.is_mmio
            and line is not None
            and line[0] == e.address >> 3
        ):
            return line[1]
        return None

    def cache_hit_complete(
        self,
        all_older_known: bool,
        sq_forward: SQForwardResult,
        *,
        rob_head_tag: int,
        sq_committed_empty: bool = True,
    ) -> bool:
        """Predict and complete an eligible hit from previously returned bytes."""
        e = self.candidate(rob_head_tag, sq_committed_empty)
        if e is None or not all_older_known or sq_forward.match:
            return False
        beat = self.lookup(e)
        if beat is None:
            return False
        e.data = load_value(e, beat)
        e.data_valid = True
        return True

    def issue_to_memory(
        self,
        all_older_known: bool,
        sq_forward: SQForwardResult,
        rob_head_tag: int = 0,
        sq_committed_empty: bool = True,
        *,
        parked: bool = False,
    ) -> dict[str, int] | None:
        """Register a checked handoff, with acceptance delayed if the router parks it."""
        e = self.candidate(rob_head_tag, sq_committed_empty)
        if (
            e is None
            or not all_older_known
            or sq_forward.match
            or self.lookup(e) is not None
            or any(not r.accepted for r in self.reads.values())
        ):
            return None
        free = next((i for i in range(CACHED_SLOTS) if i not in self.reads), None)
        if free is None or FAST in self.reads:
            return None
        key = free if cached(e.address) else FAST
        self.reads[key] = ReadOwner(e, accepted=not parked)
        if e.is_lr:
            # Only the latest LR may pair with an SC, even if its reply
            # is suppressed and cannot establish a new reservation.
            self.reservation_valid = False
        e.issued = True
        return {"addr": e.address, "size": e.size}

    def accept_parked(self, key: int) -> None:
        """Transfer a parked request to memory, creating a response obligation."""
        owner = self.reads[key]
        assert not owner.accepted
        owner.accepted = True

    def mem_response(
        self,
        data: int,
        *,
        key: int | None = None,
        error: bool = False,
        partial_flush: tuple[int, int] | None = None,
    ) -> None:
        """Consume exactly one response for the original generation."""
        if key is None:
            assert len(self.reads) == 1, (
                "ambiguous or unexpected response",
                self.reads,
            )
            key = next(iter(self.reads))
        owner = self.reads[key]
        assert owner.accepted
        already_dropped = owner.drop
        if partial_flush is not None:
            self.partial_flush(*partial_flush)
        del self.reads[key]
        e = owner.entry
        # A safe ordinary response coincident with a partial flush can
        # warm L0. A later discard, full flush or cut must never refill it.
        if (
            not error
            and not owner.invalidated
            and not (e.is_mmio or e.is_lr or e.is_amo)
            and not already_dropped
        ):
            self.lines[l0_index(e.address)] = (e.address >> 3, data & MASK64)
        if owner.drop:
            return
        assert e.valid and e.issued and not e.data_valid, e
        e.data = 0 if error else load_value(e, data)
        e.error = error
        if e.is_amo and not error:
            assert self.amo_write is None
            self.amo_write = e
            self.computing = e.amo_op not in _MINMAX_OPS
            return
        e.data_valid = True
        if e.is_lr and not error and not owner.suppress_lr:
            self.reservation_valid = True
            self.reservation_addr = e.address
            self.reservation_size = e.size

    def amo_compute_complete(self) -> None:
        """Advance a surviving AMO from arithmetic to its write."""
        assert self.amo_write is not None and self.computing
        self.computing = False

    def amo_write_done(self, *, error: bool = False) -> None:
        """Release younger loads at write completion and return the old value."""
        e = self.amo_write
        assert e is not None and e.valid and not self.computing
        self.amo_write = None
        e.data_valid = True
        e.error = error
        self.invalidate(e.address)
        if self.reservation_addr >> 5 == e.address >> 5:
            self.reservation_valid = False

    def invalidate(self, address: int) -> None:
        """Evict a written dword and prevent delayed cached refills."""
        index = l0_index(address)
        if index in self.lines and self.lines[index][0] == address >> 3:
            del self.lines[index]
        for key, owner in self.reads.items():
            if key != FAST and owner.entry.address >> 3 == address >> 3:
                owner.invalidated = True

    def coherence_cut(self, address: int) -> None:
        """Invalidate a sector before or on the response edge of its cached reads."""
        group = l0_index(address) & ~3
        for index in range(group, group + 4):
            self.lines.pop(index, None)
        for key, owner in self.reads.items():
            if key != FAST and owner.entry.address >> 5 == address >> 5:
                owner.invalidated = True
                owner.suppress_lr = True
        if self.reservation_addr >> 5 == address >> 5:
            self.reservation_valid = False

    def sc_clear_reservation(self) -> None:
        """Clear an existing reservation on SC commit."""
        self.reservation_valid = False

    def reservation_snoop_invalidate(self) -> None:
        """Clear an existing reservation on a snoop."""
        self.reservation_valid = False

    def get_fu_complete(self) -> FuComplete:
        """Stage the oldest buffered result if the output is available.

        For simultaneous events call this before adding a new response,
        then again for bypass if the stage is still free.
        """
        if not self.cdb_stage.valid:
            for e in self.ordered():
                if e.data_valid:
                    self.cdb_stage = FuComplete(
                        valid=True,
                        tag=e.rob_tag,
                        value=0 if e.error else e.data,
                        exception=e.error,
                        exc_cause=(7 if e.is_amo else 5) if e.error else 0,
                    )
                    self.cdb_generation = e.generation
                    e.valid = False
                    break
        return self.cdb_stage

    def free_cdb_entry(self) -> None:
        """Consume or squash the staged result."""
        self.cdb_stage = FuComplete()
        self.cdb_generation = None

    def flush_all(self, full: bool = True) -> None:
        """Cancel parked reads and retain accepted debts across either full recovery."""
        for key, owner in list(self.reads.items()):
            if owner.accepted:
                owner.drop = True
            else:
                del self.reads[key]
        for e in self.entries:
            e.valid = False
        self.tail_ptr = 0
        self.amo_write = None
        self.computing = False
        self.free_cdb_entry()
        if full:
            self.reservation_valid = False

    def partial_flush(self, flush_tag: int, rob_head_tag: int) -> None:
        """Drop killed generations without retargeting debts at a reused slot."""
        self.rob_head_tag = rob_head_tag & MASK_TAG
        for e in self.entries:
            if e.valid and is_younger(e.rob_tag, flush_tag, rob_head_tag):
                e.valid = False
        for owner in self.reads.values():
            if not owner.entry.valid:
                owner.drop = True
        if self.amo_write is not None and not self.amo_write.valid:
            self.amo_write = None
            self.computing = False
        if self.cdb_stage.valid and is_younger(
            self.cdb_stage.tag, flush_tag, rob_head_tag
        ):
            self.free_cdb_entry()
