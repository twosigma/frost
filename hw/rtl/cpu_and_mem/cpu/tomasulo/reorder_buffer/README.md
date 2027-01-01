# Reorder Buffer

The reorder buffer (ROB) tracks every in-flight instruction from dispatch
until it retires. Instructions complete out of order but retire from the
head in program order, which makes exceptions precise and lets a mispredicted
branch discard everything younger. The ROB has 32 entries
(`riscv_pkg::ReorderBufferDepth`), shared by integer and FP instructions, and
allocates and retires up to two per cycle. An entry's index is its ROB tag,
the name the rest of the back end uses for the instruction: the RAT maps
registers to tags, reservation stations wait on tags, and the CDB broadcasts
results by tag.

An entry's life: allocate at dispatch, complete, retire at the head.

[`reorder_buffer.sv`](reorder_buffer.sv) holds the entries, and
[`rob_serializer.sv`](rob_serializer.sv) pins the head while an instruction
there waits on something outside the ROB. The
[back-end overview](../README.md) shows how the ROB fits with the other
blocks.

## Structure

Head and tail pointers carry an extra wrap bit to tell full from empty.
`dest_rf` selects the register file an entry writes.

The external `o_empty` status is registered from the exact next occupancy,
including accepted allocations, both retirement slots and recovery. It equals
the current pointer comparison on every cycle after reset. The logic compares
occupancy for each possible retirement width before selecting the result, so
vector commit backpressure reads the register directly. The `rob_empty_status`
proof checks this equality without an occupancy bound, and the full ROB proof
and simulation assertion check it alongside the entry state.

Multi-bit fields live in distributed RAM: PC, fall-through PC, destination
register, checkpoint ID, head metadata, value, exception cause, FP flags,
branch target, the CSR address, op, and write data, and the instruction
bits. A RAM with several
write ports keeps one bank per port and a live value table (LVT) that records
which bank holds each entry's newest value. Allocation-only fields have two
write ports, one per dispatch slot, and share one packed memory and LVT (the
head+1 copy leaves out the CSR fields and the instruction bits). The FP-flag and exception-cause RAMs
add one port per CDB lane. The branch target is split by producer: JAL
targets go into an allocation-written RAM, and branch and JALR targets into a
single-port RAM written on branch update, and the head selects between the
two. Single-bit state (`valid`, `done`, `exception`, the replay flag, and the
branch flags) stays in flip-flops, so reset and flushes can clear any set of
entries at once.

The head pointer advances by the number of instructions retiring together
and holds across a full flush. The core uses the same incrementer and
enable to supply separate head tags to store-conditional tracking, the
multiply and divide unit, load ordering, data translation and vector. Other users
keep the primary tag.

The value field has eight copies with identical writes and different read
addresses: head, head+1, and six dispatch done-repair reads (three sources
per slot). With `SharedLinkBank=0` (the module default), each copy has four
banks and accepts any pair of allocations. With `SharedLinkBank=1`,
`rob_link_value_ram` uses three: one allocation bank shared by both slots for
link addresses, and one per CDB lane; a non-branch allocation selects zero
through the LVT. The shared bank's write port follows slot 1's branch flag,
so slot 2 may allocate behind a branch only if it needs no link write.
Only `cpu_ooo` enables it (through the wrapper's `ROB_SHARED_LINK_BANK`).
`rob_link_dispatch.sby` proves that dispatch issues at most one control
instruction per pair and a simulation assertion checks this in the ROB. The
head and head+1 copies of this memory also need the ROB's one-hot head masks
to match their binary read addresses.

The core supplies four copies of the read address for repair channels
1, 2, 4 and 5. Copy zero selects the bank and checks for a pending link.
The link bank and each result bank have a separate copy. The head reads,
source 3 and standalone configurations use a single address per port.

In capability builds the shared bank captures each enabled branch's
link, including its metadata and tag, in a pending register. A read of
that row sees the pending word immediately when the LVT selects a link.
The write reaches RAM on the following edge, alongside the staged LVT
update. On consecutive writes to the same row the newer link forwards
while the older one drains. Flush and CDB priority are unchanged.
Without capabilities the link goes directly to RAM.

The shared-link memory has separate staged allocation-address registers for
the LVT write decode and read overrides. Each dispatch read shares the two
halves of its LVT lookup across the word. Each group of up to 32 data bits
has its own address copies, allocation matches and final bank select. The
one-hot head reads use one address pair each to override individual rows.
All copies sample the allocation addresses on every edge, including reset
and flush. Their initial values are unspecified until the first edge.

Both value implementations update their LVT one cycle after an allocation,
which imposes one rule: no CDB write may target an entry in the cycle after
its allocation, or the live write would win the LVT over the staged
allocation and corrupt the new entry. No real completion is that fast. A
simulation check flags violations; the unit bench, which drives the CDB
directly, turns it off with `DrainWindowCheck=0`.

A CDB write reaches a free entry only if it is stale: a completion for a tag
that was flushed or has already retired (a JALR's wakeup broadcast can trail
its retirement unless `i_result_held` marks the JALR while its link waits).
If it lands in the cycle that entry is reallocated, the allocation wins in
every field. The state bits and the exception cause take CDB writes only for
valid entries, the value copies resolve the collision in the staged LVT, and
the FP-flag RAMs number their allocation ports above their CDB ports. A store,
JAL or conditional branch, which never completes on the CDB, therefore retires
with zero FP flags.

## Allocation

Slot 1 takes the tail entry and slot 2 the next, so ring order is program
order, which retirement and checkpoint age comparisons rely on. Slot 2
allocates only with slot 1, and only when two entries are free
(`full_for_2`). Allocation is gated off in flush cycles.

The flip-flops that hold the instruction class for retirement use one
write enable per entry. Consecutive tags have opposite parity, even when
the second tag wraps to zero. The low bit of the tail therefore selects
which slot supplies the even entries and which supplies the odd ones.
Each entry accepts slot 1 at the tail or slot 2 at the next tag, subject
to the same allocation and flush checks as the metadata RAM. A valid bit
qualifies each entry, so the class bits need no reset.

Dispatch stalls on registered full flags (`o_full`, `o_full_for_2`, and the
`full` field of each allocation response). They count this cycle's
allocations but not its retirements, so they err toward stalling; on a flush
they use the exact number of surviving entries. They are computed from the
raw request valids, which is safe because dispatch obeys rules the RTL
asserts: slot 1 is never presented while the ROB is full or flushing, and
slot 2 only with slot 1 and never while `full_for_2` is set.

### Legality checks at allocation

Scalar legality and the dispatch vector fault are reduced separately and joined
at the allocation edge. The exception bit and cause still update together, with
the existing CDB and replay priorities. `rob_alloc_legality` compares both slots
with a combined reference that enumerates the RV64 CSR map independently
of the RTL decoder and package addresses. It checks all 4,096 addresses
with and without the vector unit and accepts arbitrary allocation inputs
and resolved CSR gates. The CSR file determines the gate values.

Privileged ISA 1.13 reserves accesses to nonexistent CSRs. FROST takes
an illegal-instruction exception in every mode, including for RV32
counter high halves and the unused machine counter address `0xB01`.

The ROB decides at allocation whether an instruction is illegal and records
it as an exception with cause `ExcIllegalInstr`. The check covers privilege
level, counter enables, `mstatus` TVM, TW, and TSR, S-mode `stimecmp` access
without `menvcfg.STCE` or `mcounteren.TM`, AIA `mireg`/`sireg`/`stopei`
legality, Smstateen gates for supervisor state-enable/environment/AIA CSRs,
Debug-only instructions and CSRs, unimplemented CSRs,
writes to read-only CSRs, FP use while `mstatus.FS` is Off, vector CSR
accesses while `mstatus.VS` is Off (with `VECTOR=1`; without it the vector
CSRs do not exist), dispatch-time vector legality (`vec_illegal`, covering
tracked `vtype` and nonzero `vstart`), and an FP
instruction with dynamic rounding while `frm` holds a
reserved value (5 to 7), which traps like the reserved static modes do.
Dispatch marks such an instruction with the request's `fp_dyn_rm` bit: an F/D
instruction whose `funct3` is `111`, or (with `VECTOR=1`) a vector FP
instruction for which `riscv_pkg::vector_fp_uses_frm` is true. For F/D instructions,
`funct3` `111` is always an `rm` field set to dynamic, since every legal F/D
instruction without an `rm` field has a `funct3` of `101` or less.

Deciding at allocation is exact because that state cannot change under a
live entry: every CSR instruction keeps younger instructions out of dispatch
until its CSR write is done (only CSR writes change `frm`), traps, xRETs, and
Debug Mode transitions flush younger work, and hardware never sets
`mstatus.FS` to Off (it only sets Dirty).

A normal CDB completion leaves an allocation-time fault in place, while an
exceptional one sets the exception and replaces the cause. ID marks F/D
instructions illegal while `mstatus.FS` is Off, so no FP load or store
reaches the memory pipeline and takes a memory fault. ID decodes a fetch
fault as a NOP while preserving the fault and PC, so the raw instruction
bytes cannot create a CSR access. Exceptional completions set the exception
bit and cause only while the entry is valid, so a stale write for a recycled tag cannot
overwrite the cause of the entry allocated there in the same cycle.

## Completion

Most entries allocate not done and become done when their result arrives on
either CDB lane; the two lanes always carry different tags. The others:

| Instruction | Becomes done |
|-------------|--------------|
| JAL | At allocation: ID computes its link address and target |
| JALR, conditional branch | On its branch update |
| FENCE, FENCE.I, SFENCE.VMA, WFI, xRET | At allocation; the serializer handles them at the head |
| Cached store, buffered write-through store, or Zicbom (and uncached stores when `MEM_RESPONSE_ERRORS=0`), other than SC | When it issues without a fault, on a direct store-completion port instead of the CDB (with `MEM_RESPONSE_ERRORS=1`, precise Device and strict uncached stores complete on the MEM CDB slot after their write response) |

Allocation writes the link address into the value field of every branch and
jump, so JAL and JALR hold their register result from the start. It also
writes every entry's link address, which ID computes as pc + 2 or pc + 4, into
a fall-through PC RAM. Commit reads that RAM for the not-taken redirect and
for the next-PC outputs (the interrupt resume PC and the FENCE.I target), so
no adder sits after the head's PC read. A simulation check compares each
allocation's link address with its PC and size.

### Same-cycle CDB bypass

A CDB write sets `done` at the next clock edge, so on its own the head would
retire a cycle after its result arrives. The bypass matches both CDB lanes
against the head and head+1 tags and feeds a hit straight into retirement.
At the head it applies only to ordinary completions: exceptions, branches and
jumps, CSRs, fences, WFI, and xRETs keep their usual paths. CSRs, xRETs,
branches and jumps must stay excluded there, because `o_csr_start`,
`o_mret_start` and the misprediction and correct-branch strobes read the
stored done bit (an assertion checks this). At head+1 the bypass excludes
only exceptional completions, since the two-wide hazard gate below already
keeps the serializing classes off slot 2.

## Retirement

The head retires when it is valid and done, has no exception, the serializer
does not stall it, and retirement is permitted: no commit hold from cpu_ooo,
no early-recovery pulse, and no flush. An entry marked in `i_result_held`,
whose result a CDB adapter still holds, does not count as done at the head and
cannot use the head bypass. Only a JALR, done on its branch update, can be
done while its result is held; the Tomasulo wrapper marks it so that it waits
for its link (see the
[tag-reuse rule](../README.md#cdb-priority-and-tag-reuse)). Any other marked
entry is not done, so a mark never takes away a head the serializer owns. An
exceptional head never retires; it traps. Nothing retires in a flush cycle,
and the store queue relies on that: its flush logic has no guard for a store
committing in the same cycle, so that store's write would be lost.

### Two-wide commit

Head and head+1 retire together when both are ready and both pass the hazard
gate, unless slot 2 is held off with `i_widen_commit_ok`. cpu_ooo does that
during a debugger single step, so exactly one instruction retires before the
halt, and the Tomasulo wrapper does it while the ALU adapter holds head+1's
result. Slot 2 has no serializer, trap, or redirect path, so the gate keeps on
slot 1 anything that needs one: CSRs, FENCE, FENCE.I, SFENCE.VMA, WFI, xRETs,
AMO, LR, SC, vector instructions, exceptions, a mispredicted branch at the
head, and a mispredicted or early-recovered branch at head+1.

Slot 2 carries the register write, store commit, and RAT clear, plus branch
and checkpoint fields for a correctly predicted branch; its strobe
`o_commit_correct_branch_2_raw` frees the checkpoint and trains the
predictors. Its `misprediction` bit is always 0, and for a branch its
`redirect_pc` is the next PC. Fields that slot 2 retires have a `_next`
memory copy that reads head+1. Slot 2 never retires an exception or a CSR, so the exception-cause and CSR
fields have no head+1 copy.

When both slots write the same register, slot 2 holds the newer value. The
register files (two write ports merged by an LVT) give its write priority.
The RAT cannot still map the register to slot 1, because slot 2 renamed it
later, so only slot 2's commit can clear the mapping, and only if nothing
younger has renamed the register since.

The store queue's second commit port accepts a plain store, `cbo.zero`, or a
Zicbom operation marked done in the ROB. SCs and AMOs retire alone.

### Commit buses

Each slot has a combinational commit bus (`o_commit_comb`, `o_commit_comb_2`)
and a registered copy (`o_commit`, `o_commit_2`). The full core leaves the
registered copies unconnected: the wrapper registers the combinational buses
in `commit_bus_pipeline`, and the register files, RAT, store queue, SC logic,
and CSR file use that view. The misprediction flush controller in cpu_ooo
acts in the retirement cycle, on the combinational buses and the strobes
`o_commit_misprediction_raw`, `o_commit_correct_branch_raw`, and
`o_commit_correct_branch_2_raw`.

The registered bus also drives `instret`, through cpu_ooo's `commit_actions`.
A full flush masks that bus a cycle after it is raised, so four retirements
never reach it, and `cpu_ooo` counts them separately: an xRET, which never
commits; a FENCE.I or SFENCE.VMA, whose own flush masks its registered
commit; a WFI that a halt or interrupt takes over at the head, where the
take saves the PC after the WFI; and a misaligned load or store completed by
the misaligned-access engine (`ma_done`).

### Early-recovered branches

[`early_misprediction_recovery`](../../cpu_ooo/branch_recovery/early_misprediction_recovery.sv)
starts recovery one cycle after a checkpointed conditional branch or JALR
resolves as mispredicted. A staged mispredicted JAL can launch early recovery
while behind the ROB head as soon as the recovery payload is free, without
waiting for older unresolved checkpoints to resolve. Recovery marks the entry `early_recovered`
(`i_early_recovery_en`, `i_early_recovery_tag`) so it can retire without
redirecting again. A JALR recovers at retirement when `EarlyJalrRecovery`
is cleared, and a JAL recovers at retirement if early recovery did not launch.
If another recovery is active, an older JALR records its resolved target and
misprediction in the ROB. It redirects at retirement if it survives until then.

## Serializing instructions

[`rob_serializer.sv`](rob_serializer.sv) pins the head while it waits for a
drained store queue, a cache sync, a CSR handshake, the trap unit, or an
interrupt.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> IDLE
    IDLE --> WAIT_SQ: fence, SQ busy
    IDLE --> FENCE_I_SYNC: sync fence, SQ empty
    WAIT_SQ --> FENCE_I_SYNC: sync fence, SQ empty
    WAIT_SQ --> IDLE: FENCE, SQ empty
    FENCE_I_SYNC --> IDLE: sync done, permit
    IDLE --> CSR_EXEC: CSR
    CSR_EXEC --> CSR_TRANSLATION_DRAIN: done, translation CSR
    CSR_EXEC --> IDLE: done, ordinary CSR
    CSR_TRANSLATION_DRAIN --> IDLE: SQ empty, permit
    IDLE --> MRET_EXEC: xRET
    MRET_EXEC --> IDLE: xRET done
    IDLE --> WFI_WAIT: WFI, no interrupt
    WFI_WAIT --> IDLE: live or saved wake and retirement allowed
    IDLE --> TRAP_WAIT: exception
    TRAP_WAIT --> IDLE: trap taken
```

State names omit the RTL's `SERIAL_` prefix. `SQ empty` means committed
stores have drained (`i_sq_committed_empty`); the wrapper also holds it low
while a retired vector memory instruction is still accessing memory, so the
serializer's FENCE, FENCE.I, SFENCE.VMA, CSR-translation and xRET drains wait
for those accesses too (`i_vmem_quiet`). `sync fence` is FENCE.I or
SFENCE.VMA (the ROB treats SFENCE.VMA as a subtype of FENCE.I). `permit`
means retirement is allowed: no commit hold, early-recovery pulse, or flush.
`xRET` covers MRET, SRET, and DRET. A comma joins conditions that must all
hold.

The FSM leaves IDLE only for a ready head with retirement permitted, and an
exception outranks the instruction's class. Reset or a full flush returns it
to IDLE. A plain FENCE with committed stores drained, and a WFI with an
interrupt pending, retire straight from IDLE.

The serializer has two stall outputs. Retirement uses
`o_commit_stall_for_retire`, which in FENCE_I_SYNC and CSR_TRANSLATION_DRAIN
omits the permit terms that every retirement condition already has.
Performance counters and assertions must use `o_commit_stall`, which keeps
them, so blocked cycles in those states still count.

### CSRs

Entering CSR_EXEC raises `o_csr_start`. Once any relevant vector effects
have cleared, cpu_ooo returns `i_csr_done` on the next cycle. An ordinary
CSR retires on that pulse if retirement is permitted. Otherwise the
serializer returns to IDLE and retries if the same head survives. Only a
successful retirement puts the access on the registered commit bus.
The CSR file performs the access the next cycle while cpu_ooo holds
retirement. A nonzero destination register receives the read value a
cycle later. Even with `rd=x0`, a write takes its operand from the commit
packet's `value` field. An immediate operand is zero-extended. For CSRRS and
CSRRC, dispatch clears `csr_op[1:0]` when `rs1=x0`. A nonzero register
number preserves the operation even if the register holds zero.

A CSR that may change address translation needs everything after it
refetched. The ROB classifies these conservatively at allocation: any `satp`
access, and any `mstatus` or `sstatus` access with write intent. On
`i_csr_done` such a CSR moves to CSR_TRANSLATION_DRAIN unconditionally, so
the one-cycle done pulse is never lost, and it retires once committed stores
have drained and retirement is permitted. The drain is required because the
recovery ends in a full flush, which empties the store queue.

### Fences and FENCE-class recovery

FENCE, FENCE.I, and SFENCE.VMA wait at the head for committed stores to
drain. FENCE.I and SFENCE.VMA then hold FENCE_I_SYNC, asserting
`o_fence_i_sync_req` until `i_fence_i_sync_done` and retirement permission
coincide. By then the committed stores have been installed, instruction-copy
writes have completed, and the L1I has invalidated. Refills probe L1D through
the home, so code fetched after the fence sees the stores before it.

For SFENCE.VMA, `o_sfence_window` is high for exactly the same cycles.
The wrapper uses it to invalidate the TLB and page-table walker. The drain
and the invalidate together order PTE stores before later page-table walks.
See [Ordering page-table stores](../../README.md#ordering-page-table-stores).

An SFENCE.VMA also carries its rs1 and rs2 values. With `SfenceOperands` set
(`tomasulo_wrapper` does), the MEM_RS holds the instruction until both
registers are ready and, when it issues, hands the page number (rs1[38:12]),
the ASID (rs2[8:0]) and two flags (rs1 and rs2 are not x0) to
`sfence_operand_store` under its ROB tag. The store clears an entry's ready bit
when the ROB allocates the tag, so a flushed SFENCE.VMA leaves nothing behind.
The serializer leaves IDLE for an SFENCE.VMA only when its entry is ready, and
the head entry is registered into `o_sfence_flush`, a `tlb_flush_t` whose `en`
is `o_sfence_window`. The head is pinned throughout FENCE_I_SYNC, so the
filter is stable for the whole window.

FENCE.I, SFENCE.VMA, and translation CSRs end in a full flush and refetch.
`o_fence_class_flush_event` marks the event, and `o_fence_i_flush`, the same
signal a cycle later, requests the flush:

| Retiring instruction | Cycle T | T+1 | T+2 |
|----------------------|---------|-----|-----|
| FENCE.I, SFENCE.VMA | Retires; `o_fence_class_flush_event` | `o_fence_i_flush` | |
| Translation CSR | Retires | Registered commit bus writes the CSR file; `o_fence_class_flush_event`, `o_translation_csr_commit_shadow` | `o_fence_i_flush` |

The extra cycle lets the CSR write land before the flush, and cpu_ooo stalls
the trap unit from the shadow cycle through the flush. The CSR file requests
the page-table-walker and walk-cache invalidate itself for every `satp` access
and for an `mstatus` write that changes MPRV (or changes MPP while MPRV is
set); it also requests a full TLB flush on an MPRV (or MPP-under-MPRV) change
or on a `satp` write that changes the root PPN under the same ASID, retaining
ASID-tagged TLB entries on other `satp` accesses.
SUM and MXR changes need no invalidate, because every TLB lookup applies them
live. The ROB's broader classification decides only the drain and the flush.

### xRET, WFI, and exceptions

An xRET enters MRET_EXEC and requests the return with `o_mret_start`
(`o_mret_start_is_sret` and `o_mret_start_is_dret` say which). The trap unit
takes it only in a cycle where committed stores have drained, so the ROB
raises `o_mret_start` only while they have. It can rise in MRET_EXEC as well
as in IDLE: an xRET that reaches the head while stores are still draining
enters MRET_EXEC first and raises the start once they finish. A start that
could rise only on entry would never rise then, leaving the FSM stuck. The
trap unit redirects to `mepc`, `sepc`, or `dpc`, and its full flush, which
arrives with `i_mret_done`, clears the ROB, xRET included.

WFI always traps in U. In S with `mstatus.TW` set it traps immediately,
even with an interrupt pending. TW leaves M execution unchanged.
Any pending interrupt can wake a legal WFI, even if disabled or delegated.
In WFI_WAIT the serializer remembers a wake across retirement holds
and younger branch recovery. It ignores a pulse that ends while the
instruction is still held in IDLE. Retirement consumes the wake and a
full flush discards it.

For an interrupt or halt that takes over a waiting WFI, cpu_ooo saves
PC+4 and counts one retirement. A WFI behind a retiring store still
seeds the resume PC with PC+4 while the store drains and counts as
retired on entry. A second WFI exposed by
the retirement of a waking WFI cannot advance that PC or count during
the same interrupt hold.

An exception at the head raises `o_trap_pending` with `o_trap_pc`,
`o_trap_cause`, and `o_trap_value`, and waits in TRAP_WAIT until the trap's
full flush removes it. `o_trap_value` is the entry's value field, where the
producer parks the faulting virtual address for instruction access and page
faults (the INT ALU shim) and for misaligned, access, and page faults on
data (the load and store paths). cpu_ooo writes it to `mtval` or `stval` for
those causes, except for a data access fault from a failed bus response: that
entry's value is zero, and cpu_ooo takes the virtual address from the
wrapper's table of issue addresses instead. `o_trap_insn` is the head entry's instruction bits, which
dispatch stores in the head-only allocation memory (a compressed
instruction's 16 bits zero-extended). cpu_ooo writes them to `mtval` or
`stval` for an illegal-instruction exception, whichever stage raised it.

For the misaligned-access engine, the ROB also presents the head's memory
fields: funct3 and the store's `rs2` (from the `csr_op` and `csr_addr` fields,
which dispatch writes for every instruction), the destination register, file
and valid bit, the integer and FP store flags, an LR/SC/AMO flag, and the
fall-through PC.

### Memory-order replay

When a DMA write invalidates a line, the wrapper's
[coherence port](../tomasulo_wrapper/coherence/lq_coherence_port.sv) flags
matching live cached-load observations (`i_replay_set_mask`). An observation
can come from an issued read that still awaits its response, an L0 hit or
store forwarding. A flagged entry becomes exceptional with cause
`ExcMemReplay`, and at the head the trap unit restarts the load at its own PC,
with no CSR or privilege change. Otherwise a younger load that read the line before the DMA write
could retire after an older load that read it afterward. The flag is set
only on a valid entry with no stored exception, and clears on allocation,
retirement, flush, or an exceptional completion.

### Atomics

AMO, LR, and SC have no serializer state. The LQ issues an LR or AMO only
at the head after committed stores and older vector memory operations have
drained. `sc_pending_unit` also selects at the head, with an empty
committed-store drain and a quiet VMT. These checks include older vector
loads, irrespective of address. A selected cached SC completes when its
reply and the MEM result slot are ready.

## Performance counters

The ROB drives the head-wait, commit-blocked, and two-wide commit events in
the [counter reference](../../cpu_ooo/perf/README.md): `head_wait_total` and
per-class `head_wait_*` events, `commit_blocked_*` for cycles the serializer
holds a ready head, and the two-wide funnel (`head_and_next_done`,
`head_plus_one_done`, `commit_2_opportunity`, `commit_2_fire_actual`, and the
`commit_2_blocked_*` causes). A head that completes and retires in the same
cycle does not count as waiting.

## Verification

The mixed-traffic bench requires 50 accepted instructions. It checks PCs,
tags, destinations, results, FP flags and branch outcomes across both slots.

The `reorder_buffer` cocotb bench covers allocation, completion, branch
resolution, two-wide commit, serialization (including translation CSRs),
allocation-time faults, flushes, and tag reuse. It checks the CSR address,
operation and write operand after a blocked acknowledgement and retry,
including writes with `rd=x0`. At the tag wrap it checks
a load page fault on either lane beside a successful head, the trap
payload until it is taken or reset, wrong-path cancellation after a
redirect and both registered commit packets. Random traffic checks both
retirement slots against the model in order, including PCs and results,
and compares the live entries and pointers after a partial flush.
The `reorder_buffer` formal
target checks pointer and occupancy invariants, allocation into free entries,
retirement, serializer invariants, and FENCE-class event timing. The
`rob_occupancy` target proves by induction that the buffer never holds more
than its 32 entries. For any live entry, at most 31 allocations are accepted
behind it before it retires or a flush.
Smaller `rob_*` targets check restructured control and storage against
reference equations.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
