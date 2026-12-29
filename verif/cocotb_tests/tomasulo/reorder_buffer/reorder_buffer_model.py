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

"""ROB reference model for allocation, completion, retirement, and serialization."""

from dataclasses import dataclass
from enum import Enum, auto
from collections import deque

from config import MASK_XLEN

# Match RTL parameters
REORDER_BUFFER_DEPTH = 32
MASK32 = (1 << 32) - 1
MASK64 = (1 << 64) - 1


class SerialState(Enum):
    """Serializing instruction state machine states."""

    IDLE = auto()
    WAIT_SQ = auto()  # Waiting for store queue to drain (FENCE/FENCE.I)
    CSR_EXEC = auto()  # Waiting for CSR execution
    MRET_EXEC = auto()  # Waiting for MRET completion
    WFI_WAIT = auto()  # Waiting for interrupt (WFI)
    TRAP_WAIT = auto()  # Waiting for trap handling
    FENCE_I_SYNC = auto()  # Waiting for the FENCE.I cache sync
    CSR_TRANSLATION_DRAIN = auto()  # CSR done; waiting for committed SQ drain


@dataclass
class ReorderBufferEntry:
    """Model an entry's flag vectors and distributed-RAM fields in reorder_buffer.sv."""

    # Core fields
    valid: bool = False
    done: bool = False
    exception: bool = False
    exc_cause: int = 0

    observed_sector: int | None = None
    replay: bool = False
    sfence_ready: bool = True

    # Instruction identification
    pc: int = 0

    # Destination register
    dest_rf: int = 0  # 0=INT, 1=FP
    dest_reg: int = 0  # rd
    dest_valid: bool = False

    # Result value
    value: int = 0  # FLEN-wide

    # Store tracking
    is_store: bool = False
    is_fp_store: bool = False

    # Branch tracking
    is_branch: bool = False
    branch_taken: bool = False
    branch_target: int = 0
    predicted_taken: bool = False
    predicted_target: int = 0
    mispredicted: bool = False  # From branch_update(), or from allocate() for JAL
    is_call: bool = False
    is_return: bool = False
    is_jal: bool = False
    is_jalr: bool = False

    # Checkpoint
    has_checkpoint: bool = False
    checkpoint_id: int = 0

    # FP flags
    fp_flags: int = 0
    has_fp_flags: bool = False

    # Serializing instruction flags
    is_csr: bool = False
    is_fence: bool = False
    is_fence_i: bool = False
    is_wfi: bool = False
    is_mret: bool = False
    is_sret: bool = False
    is_dret: bool = False
    is_sfence_vma: bool = False
    is_amo: bool = False
    is_lr: bool = False
    is_sc: bool = False
    is_compressed: bool = False
    csr_addr: int = 0
    csr_op: int = 0
    csr_write_data: int = 0
    csr_write_intent: bool = False

    @property
    def csr_may_change_translation(self) -> bool:
        """True for any satp access or a write to mstatus or sstatus."""
        return self.is_csr and (
            self.csr_addr == 0x180
            or (self.csr_write_intent and self.csr_addr in (0x100, 0x300))
        )


# AllocationRequest.link_addr default: take the fall-through PC. id_stage
# computes link_address = pc + (is_compressed ? 2 : 4) for every instruction,
# and the ROB stores it as the entry's fall-through PC.
FALLTHROUGH_LINK = -1


@dataclass
class AllocationRequest:
    """Allocation request from dispatch."""

    pc: int = 0
    rs_type: int = 0
    dest_rf: int = 0
    dest_reg: int = 0
    dest_valid: bool = False
    is_store: bool = False
    is_fp_store: bool = False
    is_fp_instruction: bool = False
    fp_dyn_rm: bool = False
    is_branch: bool = False
    predicted_taken: bool = False
    predicted_target: int = 0
    branch_target: int = 0
    is_call: bool = False
    is_return: bool = False
    link_addr: int = FALLTHROUGH_LINK
    is_jal: bool = False
    is_jalr: bool = False
    is_csr: bool = False
    is_fence: bool = False
    is_fence_i: bool = False
    is_wfi: bool = False
    is_mret: bool = False
    is_sret: bool = False
    is_dret: bool = False
    is_sfence_vma: bool = False
    is_amo: bool = False
    is_lr: bool = False
    is_sc: bool = False
    is_compressed: bool = False
    csr_write_intent: bool = False
    csr_addr: int = 0
    csr_op: int = 0
    csr_write_data: int = 0
    has_fp_flags: bool = False
    insn_bits: int = 0

    def __post_init__(self) -> None:
        """Derive the default link_addr from pc and is_compressed."""
        if self.link_addr == FALLTHROUGH_LINK:
            self.link_addr = (self.pc + (2 if self.is_compressed else 4)) & MASK_XLEN


@dataclass
class CDBWrite:
    """CDB write to mark entry done."""

    tag: int
    value: int
    exception: bool = False
    exc_cause: int = 0
    fp_flags: int = 0


@dataclass
class BranchUpdate:
    """Branch resolution update."""

    tag: int
    taken: bool
    target: int
    mispredicted: bool = False


@dataclass
class ExpectedCommit:
    """Expected commit output for verification."""

    valid: bool = True
    tag: int = 0
    dest_rf: int = 0
    dest_reg: int = 0
    dest_valid: bool = False
    value: int = 0
    is_store: bool = False
    is_fp_store: bool = False
    exception: bool = False
    pc: int = 0
    exc_cause: int = 0
    fp_flags: int = 0
    has_fp_flags: bool = False
    misprediction: bool = False
    has_checkpoint: bool = False
    checkpoint_id: int = 0
    redirect_pc: int = 0
    predicted_taken: bool = False
    branch_taken: bool = False
    branch_target: int = 0
    is_branch: bool = False
    is_call: bool = False
    is_return: bool = False
    is_jal: bool = False
    is_jalr: bool = False
    csr_addr: int = 0
    csr_op: int = 0
    csr_write_data: int = 0
    is_csr: bool = False
    is_fence: bool = False
    is_fence_i: bool = False
    is_sfence_vma: bool = False
    is_wfi: bool = False
    is_mret: bool = False
    is_amo: bool = False
    is_lr: bool = False
    is_sc: bool = False
    is_compressed: bool = False


@dataclass(frozen=True)
class Retirement:
    """One combinational decision, consumed at the next edge."""

    ready: bool
    state: SerialState
    wfi_wake: bool = False


class ReorderBufferModel:
    """Track ROB state and produce expected commits for the monitors.

    Usage:
        model = ReorderBufferModel()
        tag = model.allocate(request)
        model.cdb_write(CDBWrite(tag=tag, value=result))
        expected = model.advance()  # once per cycle, even on a stall
    """

    def __init__(
        self, depth: int = REORDER_BUFFER_DEPTH, *, sfence_operands: bool = False
    ):
        """Initialize reorder buffer model with given depth."""
        self.sfence_operands = sfence_operands
        self.depth = depth
        self.tag_mask = depth - 1

        self.entries: list[ReorderBufferEntry] = [
            ReorderBufferEntry() for _ in range(depth)
        ]

        # Pointers (with wrap bit for full/empty detection)
        self.head_ptr: int = 0
        self.tail_ptr: int = 0

        # Serializing state
        self.serial_state: SerialState = SerialState.IDLE
        self.wfi_wake = False

        # External coordination (inputs to model)
        self.sq_committed_empty: bool = True
        self.fence_i_sync_done: bool = True
        self.csr_done: bool = False
        self.mret_done: bool = False
        self.trap_taken: bool = False
        self.interrupt_pending: bool = False
        self.commit_hold: bool = False
        self.early_recovery_en: bool = False
        self.flush_en: bool = False
        self.flush_all_active: bool = False
        self.flush_after_head_commit: bool = False
        self.mepc: int = 0
        self.sepc: int = 0
        self.dpc: int = 0

        # Expected output queues
        self.expected_commits: deque[ExpectedCommit] = deque()
        self.expected_alloc_responses: deque[tuple[bool, int]] = deque()  # (ready, tag)

        # Statistics
        self.total_allocations: int = 0
        self.total_commits: int = 0
        self.total_flushes: int = 0
        self.mispredictions: int = 0

    # =========================================================================
    # Pointer and Status Properties
    # =========================================================================

    @property
    def head_idx(self) -> int:
        """Head index (without wrap bit)."""
        return self.head_ptr & self.tag_mask

    @property
    def tail_idx(self) -> int:
        """Tail index (without wrap bit)."""
        return self.tail_ptr & self.tag_mask

    @property
    def full(self) -> bool:
        """Check if buffer is full."""
        return (self.tail_ptr ^ self.head_ptr) == self.depth

    @property
    def empty(self) -> bool:
        """Check if buffer is empty."""
        return self.tail_ptr == self.head_ptr

    @property
    def count(self) -> int:
        """Number of valid entries."""
        return (self.tail_ptr - self.head_ptr) % (2 * self.depth)

    @property
    def head_entry(self) -> ReorderBufferEntry:
        """Entry at head of buffer."""
        return self.entries[self.head_idx]

    # =========================================================================
    # Allocation
    # =========================================================================

    def allocate(
        self,
        req: AllocationRequest,
        *,
        exception: bool = False,
        exc_cause: int = 0,
    ) -> int | None:
        """Allocate a new entry.

        ``exception`` and ``exc_cause`` model faults decided from the live
        privilege/CSR state at allocation. Those inputs live outside the
        packed dispatch request, so directed tests pass the pre-composed
        result.

        Returns the allocated tag, or None if full.
        """
        if self.full:
            self.expected_alloc_responses.append((False, 0))
            return None

        tag = self.tail_idx
        # Each allocation gets a new object. A delayed cut retains the old
        # generation even if this tag has since wrapped or been flushed.
        entry = self.entries[tag] = ReorderBufferEntry()
        entry.is_sfence_vma = req.is_sfence_vma
        entry.sfence_ready = not (self.sfence_operands and req.is_sfence_vma)
        entry.valid = True
        entry.done = False
        entry.exception = exception
        entry.exc_cause = exc_cause if exception else 0
        entry.pc = req.pc & MASK_XLEN
        entry.dest_rf = req.dest_rf
        entry.dest_reg = req.dest_reg
        entry.dest_valid = req.dest_valid
        entry.value = 0
        entry.is_store = req.is_store
        entry.is_fp_store = req.is_fp_store
        entry.is_branch = req.is_branch
        entry.branch_taken = False
        entry.branch_target = req.branch_target & MASK_XLEN if req.is_jal else 0
        entry.predicted_taken = req.predicted_taken
        entry.predicted_target = req.predicted_target & MASK_XLEN
        entry.mispredicted = False  # Set below for JAL, otherwise by branch_update.
        entry.is_call = req.is_call
        entry.is_return = req.is_return
        entry.is_jal = req.is_jal
        entry.is_jalr = req.is_jalr
        entry.has_checkpoint = False
        entry.checkpoint_id = 0
        entry.fp_flags = 0
        entry.is_csr = req.is_csr
        entry.is_fence = req.is_fence
        entry.is_fence_i = req.is_fence_i
        entry.is_wfi = req.is_wfi
        entry.is_mret = req.is_mret
        entry.is_sret = req.is_sret
        entry.is_dret = req.is_dret
        entry.is_amo = req.is_amo
        entry.is_lr = req.is_lr
        entry.is_sc = req.is_sc
        entry.is_compressed = req.is_compressed
        entry.csr_addr = req.csr_addr
        entry.csr_op = req.csr_op
        entry.csr_write_data = req.csr_write_data & MASK_XLEN
        entry.csr_write_intent = req.csr_write_intent
        entry.has_fp_flags = req.has_fp_flags

        # Handle JAL: done immediately, value is link address
        if req.is_jal:
            entry.done = True
            entry.value = req.link_addr & MASK_XLEN
            entry.branch_taken = True
            entry.mispredicted = (not req.predicted_taken) or (
                (req.predicted_target & MASK_XLEN) != (req.branch_target & MASK_XLEN)
            )
        elif req.is_jalr:
            # JALR: value is link address but not done until branch resolves
            entry.value = req.link_addr & MASK_XLEN

        # Serializing instructions are done at dispatch. The serializer gates
        # their commit.
        if req.is_wfi or req.is_fence or req.is_fence_i or req.is_mret:
            entry.done = True

        self.tail_ptr = (self.tail_ptr + 1) % (2 * self.depth)
        self.total_allocations += 1

        self.expected_alloc_responses.append((True, tag))
        return tag

    def set_checkpoint(self, tag: int, checkpoint_id: int) -> None:
        """Set checkpoint info for a branch entry."""
        if self.entries[tag].valid:
            self.entries[tag].has_checkpoint = True
            self.entries[tag].checkpoint_id = checkpoint_id

    # =========================================================================
    # CDB Write
    # =========================================================================

    def cdb_write(self, write: CDBWrite) -> None:
        """Handle CDB write to mark entry done."""
        entry = self.entries[write.tag & self.tag_mask]

        if not entry.valid:
            raise ValueError(f"CDB write to invalid entry {write.tag}")

        # RTL accepts a valid-tag CDB write even when allocation already marked
        # the entry done (for example, a serializing instruction).
        entry.done = True
        entry.value = write.value & MASK64
        # A normal completion must preserve an allocation-time fault and cause.
        # An exceptional completion replaces the cause. In the core, only a
        # fetch fault can replace an allocation fault with a different cause;
        # it has priority over illegal-instruction.
        if write.exception:
            entry.replay = False
            entry.observed_sector = None
            entry.exception = True
            entry.exc_cause = write.exc_cause
        entry.fp_flags = write.fp_flags

    def store_complete(self, tag: int) -> None:
        """Handle direct plain-store completion."""
        entry = self.entries[tag & self.tag_mask]

        if not entry.valid:
            raise ValueError(f"Store completion to invalid entry {tag}")

        if entry.done:
            return

        entry.done = True

    # =========================================================================
    # Branch Update
    # =========================================================================

    def branch_update(self, update: BranchUpdate) -> None:
        """Handle branch resolution update."""
        entry = self.entries[update.tag & self.tag_mask]

        if not entry.valid:
            raise ValueError(f"Branch update to invalid entry {update.tag}")

        if not entry.is_branch:
            raise ValueError(f"Branch update to non-branch entry {update.tag}")

        entry.branch_taken = update.taken
        entry.branch_target = update.target & MASK_XLEN
        entry.mispredicted = update.mispredicted

        # Mark done (for conditional branches and JALR)
        # JAL is already done from allocation
        if not entry.is_jal:
            entry.done = True

        if update.mispredicted:
            self.mispredictions += 1

    # =========================================================================
    # Commit Logic
    # =========================================================================

    @property
    def retire_permit(self) -> bool:
        """Return whether retirement is permitted.

        Mirrors the serializer's head-independent guards: no commit hold,
        early-recovery pulse, or flush.
        """
        return not (
            self.commit_hold
            or self.early_recovery_en
            or self.flush_en
            or self.flush_all_active
            or self.flush_after_head_commit
        )

    def observe_load(self, tag: int, physical_address: int) -> None:
        """Record a physical observation for the current load generation."""
        entry = self.entries[tag]
        assert entry.valid and not entry.is_store
        if not entry.exception:
            entry.observed_sector = physical_address >> 5

    def cut(self, physical_address: int) -> dict[int, ReorderBufferEntry]:
        """Snapshot the observed generations before the invalidation edge."""
        return {
            i: e
            for i, e in enumerate(self.entries)
            if e.valid and e.observed_sector == physical_address >> 5
        }

    def apply_cut(self, observations: dict[int, ReorderBufferEntry]) -> None:
        """After same-edge retirement, faults and kills, replay surviving loads."""
        for tag, entry in observations.items():
            if self.entries[tag] is entry and entry.valid and not entry.exception:
                entry.replay = entry.exception = True
                entry.exc_cause = 24  # ExcMemReplay, restart at this instruction

    @property
    def trap(self) -> tuple[int, int] | None:
        """Return expected restart PC and cause at a faulting head."""
        if (
            not self.empty
            and self.head_entry.exception
            and self.head_entry.done
            and (
                self.serial_state == SerialState.TRAP_WAIT
                or not (self.commit_hold or self.early_recovery_en)
            )
        ):
            return self.head_entry.pc, self.head_entry.exc_cause
        return None

    @property
    def sfence_window(self) -> bool:
        """The operand-qualified translation sync window."""
        return (
            self.serial_state == SerialState.FENCE_I_SYNC
            and self.head_entry.is_sfence_vma
        )

    def retirement(self) -> Retirement:
        """Predict retirement and next state without advancing the clock."""
        state = self.serial_state
        permit = self.retire_permit
        if self.flush_all_active:
            return Retirement(False, SerialState.IDLE)
        if self.empty or not self.head_entry.done:
            return Retirement(False, state)
        e = self.head_entry
        if state == SerialState.IDLE:
            if not permit:
                return Retirement(False, state)
            if e.exception:
                return Retirement(False, SerialState.TRAP_WAIT)
            if e.is_wfi and not self.interrupt_pending:
                return Retirement(False, SerialState.WFI_WAIT)
            if e.is_csr:
                return Retirement(False, SerialState.CSR_EXEC)
            if e.is_mret:
                return Retirement(False, SerialState.MRET_EXEC)
            if not e.sfence_ready:
                return Retirement(False, state)
            if e.is_fence or e.is_fence_i:
                if not self.sq_committed_empty:
                    return Retirement(False, SerialState.WAIT_SQ)
                if e.is_fence_i:
                    return Retirement(False, SerialState.FENCE_I_SYNC)
        elif state == SerialState.WAIT_SQ:
            if not self.sq_committed_empty:
                return Retirement(False, state)
            if e.is_fence_i:
                return Retirement(False, SerialState.FENCE_I_SYNC)
        elif state == SerialState.CSR_EXEC:
            if not self.csr_done:
                return Retirement(False, state)
            if e.csr_may_change_translation:
                return Retirement(False, SerialState.CSR_TRANSLATION_DRAIN)
        elif state == SerialState.TRAP_WAIT:
            return Retirement(False, SerialState.IDLE if self.trap_taken else state)
        elif state == SerialState.WFI_WAIT:
            # Only a waiting head owns a wake. A pulse during a retirement
            # hold stays with that instruction until it retires or is flushed.
            wake = self.interrupt_pending or self.wfi_wake
            if not (wake and permit):
                return Retirement(False, state, wfi_wake=wake)
        elif not {
            SerialState.FENCE_I_SYNC: self.fence_i_sync_done and permit,
            SerialState.CSR_TRANSLATION_DRAIN: self.sq_committed_empty and permit,
            SerialState.MRET_EXEC: self.mret_done,
        }[state]:
            return Retirement(False, state)
        return Retirement(permit and not e.exception, SerialState.IDLE)

    def can_commit(self) -> bool:
        """Observe the current edge without consuming the decision."""
        return self.retirement().ready

    def commit(self) -> ExpectedCommit:
        """Consume a successful retirement, leaving stalls untouched."""
        decision = self.retirement()
        if not decision.ready:
            raise RuntimeError("Cannot commit - check can_commit() first")
        self.serial_state = decision.state
        self.wfi_wake = decision.wfi_wake
        return self._retire()

    def advance(self) -> ExpectedCommit | None:
        """Clock the serializer exactly once, including stalled edges."""
        decision = self.retirement()
        self.serial_state = decision.state
        self.wfi_wake = decision.wfi_wake
        return self._retire() if decision.ready else None

    def _retire(self) -> ExpectedCommit:
        entry = self.head_entry

        # The misprediction flag comes from the branch unit (branch_update), or
        # from allocate() for JAL. The model does not recompute it here.
        misprediction = entry.is_branch and entry.mispredicted
        redirect_pc = 0
        if entry.is_mret:
            target = (
                self.dpc if entry.is_dret else self.sepc if entry.is_sret else self.mepc
            )
            redirect_pc = target & MASK_XLEN
        elif entry.is_branch:
            # The next PC also supplies the interrupt resume address when
            # the branch prediction was correct.
            if entry.branch_taken:
                redirect_pc = entry.branch_target
            else:
                redirect_pc = (entry.pc + (2 if entry.is_compressed else 4)) & MASK_XLEN

        commit_value = entry.value

        expected = ExpectedCommit(
            valid=True,
            tag=self.head_idx,
            dest_rf=entry.dest_rf,
            dest_reg=entry.dest_reg,
            dest_valid=entry.dest_valid,
            value=commit_value,
            is_store=entry.is_store,
            is_fp_store=entry.is_fp_store,
            exception=entry.exception,
            pc=entry.pc,
            exc_cause=entry.exc_cause,
            fp_flags=entry.fp_flags,
            has_fp_flags=entry.has_fp_flags,
            misprediction=misprediction,
            has_checkpoint=entry.has_checkpoint,
            checkpoint_id=entry.checkpoint_id,
            redirect_pc=redirect_pc,
            predicted_taken=entry.predicted_taken,
            branch_taken=entry.branch_taken,
            branch_target=entry.branch_target,
            is_branch=entry.is_branch,
            is_call=entry.is_call,
            is_return=entry.is_return,
            is_jal=entry.is_jal,
            is_jalr=entry.is_jalr,
            csr_addr=entry.csr_addr,
            csr_op=entry.csr_op,
            csr_write_data=entry.csr_write_data,
            is_csr=entry.is_csr,
            is_fence=entry.is_fence,
            is_fence_i=entry.is_fence_i,
            is_sfence_vma=entry.is_sfence_vma,
            is_wfi=entry.is_wfi,
            is_mret=entry.is_mret,
            is_amo=entry.is_amo,
            is_lr=entry.is_lr,
            is_sc=entry.is_sc,
            is_compressed=entry.is_compressed,
        )

        entry.valid = False
        self.head_ptr = (self.head_ptr + 1) % (2 * self.depth)
        self.total_commits += 1

        self.expected_commits.append(expected)
        return expected

    # =========================================================================
    # Flush
    # =========================================================================

    def flush_partial(self, flush_tag: int) -> int:
        """Drop younger entries and return their count.

        A live branch survives a partial flush. When recovery follows its
        retirement, every remaining entry is younger. The retired tag then
        equals head - 1, also the youngest live tag in a full ROB.
        """
        if self.flush_after_head_commit:
            return self.flush_all()

        flushed = 0

        # Invalidate entries from flush_tag+1 to tail
        idx = (flush_tag + 1) & self.tag_mask
        while idx != self.tail_idx:
            if self.entries[idx].valid:
                self.entries[idx].valid = False
                flushed += 1
            idx = (idx + 1) & self.tag_mask

        # Rebuild the tail from the flushed entry's age so the wrap bit stays
        # consistent: flush_age = flush_tag - head_idx (mod depth), and
        # new_tail = head_ptr + flush_age + 1 (mod 2*depth).
        flush_age = (flush_tag - self.head_idx) & self.tag_mask
        self.tail_ptr = (self.head_ptr + flush_age + 1) % (2 * self.depth)

        self.total_flushes += 1
        return flushed

    def flush_all(self) -> int:
        """Full flush: invalidate all entries.

        Returns number of entries flushed.
        """
        flushed = 0

        for entry in self.entries:
            if entry.valid:
                entry.valid = False
                flushed += 1

        self.tail_ptr = self.head_ptr
        self.serial_state = SerialState.IDLE
        self.wfi_wake = False

        self.total_flushes += 1
        return flushed

    # =========================================================================
    # Reset
    # =========================================================================

    def reset(self) -> None:
        """Reset model to initial state."""
        for entry in self.entries:
            entry.valid = False
            entry.done = False

        self.head_ptr = 0
        self.tail_ptr = 0
        self.serial_state = SerialState.IDLE
        self.wfi_wake = False

        self.sq_committed_empty = True
        self.fence_i_sync_done = True
        self.csr_done = False
        self.mret_done = False
        self.trap_taken = False
        self.interrupt_pending = False
        self.commit_hold = False
        self.early_recovery_en = False
        self.flush_en = False
        self.flush_all_active = False
        self.flush_after_head_commit = False
        self.mepc = 0
        self.sepc = 0
        self.dpc = 0

        self.expected_commits.clear()
        self.expected_alloc_responses.clear()

        self.total_allocations = 0
        self.total_commits = 0
        self.total_flushes = 0
        self.mispredictions = 0

    # =========================================================================
    # Debug
    # =========================================================================

    def dump_state(self) -> str:
        """Return string representation of current state."""
        lines = [
            "ReorderBufferModel State:",
            f"  head_ptr={self.head_ptr} (idx={self.head_idx})",
            f"  tail_ptr={self.tail_ptr} (idx={self.tail_idx})",
            f"  count={self.count}, full={self.full}, empty={self.empty}",
            f"  serial_state={self.serial_state.name}",
            "  Valid entries:",
        ]

        for i, entry in enumerate(self.entries):
            if entry.valid:
                lines.append(
                    f"    [{i}] pc={entry.pc:08x} rd={entry.dest_reg} "
                    f"done={entry.done} val={entry.value:016x}"
                )

        return "\n".join(lines)
