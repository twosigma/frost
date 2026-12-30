# FROST Tomasulo Out-of-Order Back-End

This directory is the out-of-order half of the FROST CPU. The in-order front
end fetches and decodes up to two instructions per cycle. The back end renames
them, parks them in reservation stations (RS) until their operands are ready,
executes them out of order, and retires them in program order from a 32-entry
reorder buffer (ROB), so exceptions stay precise. The core implements RV64GCBV
plus Zicntr, Zihpm, Zicond, Zbc, Zbkb, Zbkc, Zbkx, Zfh, Zfa, Zihintpause,
Zihintntl, Zimop, Zcb, Zcmop, Zawrs, Zicboz, Zicbom, Zicbop, and the vector
sub-extensions, profile properties, and supervisor extensions listed in the
[ISA table](../../../../../README.md#supported-risc-v-extensions).

Dispatch, rename, the common data bus (CDB), and commit are all two wide. Four
reservation stations feed seven functional-unit (FU) slots, or eight with
the vector unit. The integer station issues two operations per cycle to two
ALUs, with branches and JALR only on the first. Every other station issues
one. Up to five operations can therefore start in one cycle. A result on
either CDB lane can wake a waiting RS entry and let it issue in the same
cycle. All four stations also accept a staged load result through an idle
lane before its registered CDB broadcast. INT_RS, MEM_RS and MUL_RS also
wake entries from the ALU operations in INT_RS's two stage-2 registers and
take the ALU results, so an operation that depends on a single-cycle integer
result can issue in the cycle after its producer. This early wakeup is deferred
while FP work or results remain active and at least two MEM_RS rows are
occupied, one of them by an FP store. It resumes after 16 consecutive cycles
without that overlap, or after 4 with `MEM_RS_FP_COOLDOWN_SHORT=1` in the
wrapper. Reset starts with early wakeup enabled.

![FROST Tomasulo back-end showing parallel allocation, independent arithmetic and translated-memory execution, two-lane completion, and precise retirement](../../../../../docs/diagrams/tomasulo-backend.svg)

Dispatch allocates ROB, RS, and LQ/SQ entries before issue. Arithmetic results
reach the CDB through per-unit adapters. Memory operations translate their
addresses and go through the load and store queues. A non-faulting cached
store, buffered write-through store, or Zicbom operation (and any
uncached store when `MEM_RESPONSE_ERRORS=0`) marks its ROB entry done directly
and never uses the CDB; loads, atomics, SC results, precise uncached-store
completions, and store faults complete through the MEM slot. The diagram shows
selected logical paths rather than pipeline timing; matching `A` and `S`
badges identify allocation and store-retirement connections.

## Directory contents

| Submodule | Role |
|-----------|------|
| [`tomasulo_wrapper/`](tomasulo_wrapper/README.md) | Instantiates the blocks below, except `dispatch` and the page-table walker, which `cpu_ooo` instantiates, and holds the glue between them |
| [`../mmu/`](../mmu/) | Sv39 translation. The data MMU (`dmmu`, with a 16-entry fully associative `dtlb`) sits in the wrapper between address generation and the LQ/SQ, bypassed while translation is off. The read-only page-table walker (`ptw`) lives in `cpu_ooo` and serves both the data and instruction MMUs. |
| [`dispatch/`](dispatch/README.md) | Two-wide rename and resource allocation |
| [`reorder_buffer/`](reorder_buffer/README.md) | In-order commit, precise exceptions, serializing instructions |
| [`register_alias_table/`](register_alias_table/README.md) | INT and FP rename tables, branch checkpoints |
| [`reservation_station/`](reservation_station/README.md) | Generic RS, instantiated four times |
| [`load_queue/`](load_queue/README.md) | Loads, L0 cache, MMIO, LR/AMO |
| [`store_queue/`](store_queue/README.md) | Stores, store-to-load forwarding, drain to memory |
| [`cdb_arbiter/`](cdb_arbiter/README.md) | Two-lane CDB priority arbiter |
| [`fu_cdb_adapter/`](fu_cdb_adapter/README.md) | Per-FU holding buffer (two-entry FIFO on ALU2, one-entry on all other slots) |
| [`fu_shims/`](fu_shims/README.md) | Adapters from RS issue ports to the functional units |

Some blocks split out helper modules, such as `rob_serializer` and
`sq_forwarding_unit`; each parent README documents its helpers.

The CPU top level, `../cpu_ooo/cpu_ooo.sv`, instantiates the front end,
`dispatch`, and `tomasulo_wrapper`. Logic that spans the front and back ends,
such as branch recovery and memory-port routing, lives in `cpu_ooo`'s own
submodules (`branch_recovery/`, `memory_if/`, and others). See the
[CPU README](../README.md).

## Cross-cutting design notes

### Conservative memory disambiguation

Loads can execute out of order with respect to other loads. With probe
launch enabled, an eligible cached load can start a memory read while
checking older stores. The next cycle's verdict keeps the read only if
the older store addresses are known and neither the SQ nor the write buffer
reports a conflict. It discards a conflicting read and uses forwarded data
or checks again. If the SQ reports a match, the SQ result takes precedence.
Otherwise the youngest buffered match can forward if it is a plain write
that covers every byte. A partial overlap in the SQ or the buffer, a buffered
zero of the block or an overlapping store entering the buffer can require a
retry. A load of other bytes of a buffered dword can hit the L0 or read
memory without filling it. See the
[store queue](store_queue/README.md#store-to-load-forwarding)
for the forwarding rules and the
[load queue](load_queue/README.md#launch-during-the-probe) for the verdict.

Cached stores and buffered write-through stores drain after commit.
With the post-commit write buffer, the SQ frees a cached plain store or
cached `cbo.zero` on the buffer's acknowledgement. The buffer drains to
the L1D separately. Write-through stores keep the SQ entry until the AXI B
response. So do stores through Svpbmt NC and IO mappings of eligible low
BRAM, which drain after commit but carry Device attributes on the bus.
Device and other precise uncached stores in `cpu_top`
execute at the ROB head behind the interrupt and debug shield and retire
after B, allowing precise access faults. Loads classified as MMIO issue
at the ROB head. The router waits for the shield and the committed-store
drain before accepting a read from a physical device or a PBMT=IO
mapping over memory. NC memory reads retain live acceptance.

### Two-tier branch recovery

Every branch, JAL, and JALR takes one of twelve checkpoints at dispatch: a
snapshot of both RATs plus the return-address stack's top-of-stack pointer,
valid count, and top entry. While all twelve are in use, a branch or jump
waits at dispatch; other instructions still dispatch.

Conditional-branch and JALR mispredictions can recover early. When `branch_jump_unit`
resolves one, `early_misprediction_recovery` (in `cpu_ooo/branch_recovery/`)
captures it. The next cycle it redirects the front end and restores the RAT,
and the cycle after that it removes younger back-end work with an age-based
partial flush.

An early JALR restore maps its integer link register to the jump's ROB tag
and replays its return-stack operation. A mispredicted JAL (no BTB
prediction, or a stale BTB target) is known when it allocates: a staging
register holds it, and it launches the same recovery, with the same link and
return-stack handling, in any cycle in which no checkpointed branch or JALR
issues and the JAL is not at the ROB head (`riscv_pkg::EarlyJalRecovery`),
without waiting for older unresolved checkpoints to resolve. A JALR with `EarlyJalrRecovery`
cleared, a JAL with `EarlyJalRecovery` cleared, or a misprediction that could
not start early recovery recovers at commit. After the jump or branch
retires, every uncommitted instruction in the back end is younger and is
flushed. Exceptions cause a full flush at commit under the trap unit's
privilege and delegation rules.

### Serializing instructions

`rob_serializer` holds most of these instructions at the ROB head until their
side effects are safe. The LQ and SQ order atomics instead (last row).

| Class | Ordering |
|-------|----------|
| WFI | Waits at the head for a pending interrupt, Debug Mode, or an armed single step. TestRIG can bypass or limit the wait. |
| CSR | Runs its read/update handshake at the head. The value read reaches the register file through a delayed writeback at commit, and the front end holds younger instructions until then, because the CDB carries the CSR's write operand, not the value it reads. Translation CSRs also wait for committed stores to drain. |
| FENCE / FENCE.I / SFENCE.VMA | Wait for committed stores to drain. FENCE.I and SFENCE.VMA then wait for instruction-copy writes and L1I invalidation, and flush fetch; SFENCE.VMA also invalidates the TLBs and the page-table walker. |
| xRET | Handshakes with the trap unit and returns to `mepc`, `sepc`, or `dpc`. |
| AMO / LR / SC | LR and AMO issue from the LQ at the ROB head after the committed-store drain and older vector memory operations, including loads. SC issues from MEM_RS like a store and is selected at the head with the committed-store drain empty and the VMT quiet. Atomics use these issue checks directly. See the [wrapper](tomasulo_wrapper/README.md#store-conditional-resolution). |

The ROB marks a CSR instruction as a translation CSR at allocation: any
`satp` access, or an `mstatus` or `sstatus` access that writes. Like FENCE.I
and SFENCE.VMA, its retirement is followed by a full flush, which discards
instructions decoded under the old FS or TW value. Legal `menvcfg` and `senvcfg`
writes use ordinary CSR serialization: their CBZE, CBCFE and CBIE bits affect
only lower privilege. `senvcfg.PMM` selects U-mode pointer masking, including
MPRV accesses with MPP = U. ID holds younger instructions until the write
commits, and the CSR file captures the legalized PMM on that edge before a
younger store can allocate an early address. The trap, xRET or debug
transition flushes decode when the executing mode's `cbo.zero`, Zicbom or
`wrs.nto` permission changes (ID reads them as registered gates). The CSR file
invalidates the page-table walker and walk cache on its own on every `satp`
access and on an `mstatus` write that changes MPRV (or MPP while MPRV is set);
it also flushes all TLB entries on an MPRV (or MPP-under-MPRV) change or on a
`satp` write that changes the root PPN under the same ASID, leaving ASID-tagged
TLB entries intact on other `satp` accesses. SUM and MXR are
applied at lookup, so their changes need only the full flush.

The trap unit holds off interrupts for an AMO from one cycle after it
reaches the ROB head. Device reads and precise uncached stores arm the
interrupt shield before request acceptance. Svpbmt NC and IO reads of low
BRAM or the DDR alias bypass the caches. IO reads use the shield, so
interrupts and debug halts wait for an accepted IO load to retire. NC
memory reads can replay on return. Synchronous exceptions stay enabled,
so a failed transaction can report a precise access fault. See the
[load queue](load_queue/README.md) for details.

### CDB priority and tag reuse

[`cdb_arbiter`](cdb_arbiter/README.md) grants up to two completions each
cycle in fixed priority.

```
MUL  >  MEM  >  ALU  >  ALU2  >  DIV  >  FP_DIV  >  FP_MUL  >  FP_ADD
```

The FP engine and divider complete on the `FP_ADD` slot; the vector-config unit
(`vsetvli`, `vsetivli`, `vsetvl`, with the vector unit present) on the `FP_MUL`
slot; and, with the vector unit, off-head vector-to-scalar completions
(`vmv.x.s`, `vfmv.f.s`, `vcpop.m`, `vfirst.m`) and head-executed
`VARITH_C`, `VARITH_M`, `VLOAD`, and `VSTORE` completions on the `FP_DIV` slot, through its
test input, which `cpu_ooo` drives from the vector unit. The FP pipeline also
completes on `FP_DIV`, whenever that input presents nothing. A completion that loses waits in its
[`fu_cdb_adapter`](fu_cdb_adapter/README.md) and competes again the next
cycle; the pipelined MUL path presents its result directly, and the divider
holds its result until its adapter is free. On a full flush the arbiter's
`i_kill` suppresses both lanes.

ROB tags are reused as soon as the tail rewinds. The ROB tolerates a stray
completion only while its entry is free. Once the tag is reallocated, the ROB
cannot reliably tell a late completion for a squashed instruction from the
result of the new instruction holding that tag. Every producer therefore
drops squashed work at its own boundary:

- The shims mark squashed operations in their trackers and queues and drop
  them when they emerge, or, for the FP engine, kill them in the unit; see
  [fu_shims](fu_shims/README.md#flushes).
- The adapters compare held and passing results against the flush point by
  age.
- The LQ drops memory responses and staged CDB results for squashed loads.
- The arbiter suppresses both lanes on a full flush.

Allocation follows the same rule. The LQ and SQ allocation enables carry the
ROB's flush gate (`!i_flush_all && !i_flush_en`), so the ROB, LQ, and SQ all
drop a request presented during a flush. Dispatch can present one on a trap,
xRET, or FENCE-class flush, because the front-end kill arrives a cycle late.
If a queue accepted it, the queue would hold an entry for a tag the ROB never
allocated, and a later reuse of that tag would put two entries with the same
tag in the queue.

Each completion must also broadcast exactly once: a duplicate that arrives
after the first copy retired the instruction lands on a freed or reallocated
entry. An instruction with a CDB completion must also broadcast before its tag
can be reused. A JALR is done on its branch update, when port 0 presents it,
while its link still has to reach the CDB; when MUL and MEM take both lanes,
the ALU adapter holds the link. The wrapper marks the entry whose result the
adapter holds, the ROB does not count a marked head as done, and slot 2 does
not retire head+1 while the adapter holds its result, so the link never
reaches a reallocated tag. Other entries are not done while their result is
held. The MEM slot needs care here, because store faults, SC results,
uncached-store completions, and load results share it, in that priority order.
The LQ pops its result exactly when the MEM mux presents it. Outside a full
flush, a presented MEM result always wins a lane, because only MUL outranks MEM
on a two-lane bus. The MEM adapter is therefore never left holding a result. A
store fault, which its register presents for only one cycle, is broadcast
unless a flush squashes it; an SC result waits in its register only behind a
store fault, and an uncached-store completion waits in the SQ behind store
faults and SC results.

### Reservation station routing

| RS         | Depth | Instructions |
|------------|-------|--------------|
| `INT_RS`   | 16 (`INT_RS_DEPTH`) | ALU ops including LUI and AUIPC, shifts, Zba/Zbb/Zbs/Zbkb/Zbkx, Zicond, conditional branches, JALR, CSR\*, ECALL, EBREAK, PAUSE (a NOP with no operands), Zimop, Zcmop, Zihintntl, Zawrs (`wrs.nto`/`wrs.sto`), Zicbop (`prefetch.*`), with `VECTOR=1` OP-V integer/mask/slide/OPFVV vector arithmetic (`VARITH` and `VARITH_X`), and the illegal-instruction and fetch-fault markers |
| `MUL_RS`   | 4     | MUL/MULW/MULH\*/CLMUL/CLMULH/CLMULR/DIV\*/REM\*, and with `VECTOR=1` `vsetvli`, `vsetivli`, and `vsetvl` |
| `MEM_RS`   | 8     | All loads and stores (INT and FP), AMO\*, LR.W, LR.D, SC.W, SC.D, FENCE.I, SFENCE.VMA, `cbo.zero`, `cbo.clean`, `cbo.flush`, `cbo.inval`, and `sinval.vma` |
| `FP_RS`    | 6     | Every F, D, Zfh, and Zfa compute instruction: FADD/FSUB, FMUL, FMA (3-source), FDIV, FSQRT, FMIN/FMAX, FMINM/FMAXM, FEQ/FLT/FLE, FLEQ/FLTQ, FCVT\*, FCVTMOD.W.D, FROUND/FROUNDNX, FLI, FMV.{X.H,H.X,X.W,W.X,X.D,D.X}, FCLASS, FSGNJ\*, and the scalar operand of `VARITH_F` |
| (none)     | n/a   | JAL, WFI, MRET, SRET, DRET, FENCE, `sfence.w.inval`, `sfence.inval.ir`, and with `VECTOR=1` `VTOX`, `VTOF`, `VARITH_C`, `VARITH_M`, `VLOAD`, and `VSTORE`: ROB (and VMT for `VLOAD`/`VSTORE`) only, no reservation-station entry |

FENCE.TSO and reserved FENCE modes use the ordinary FENCE store drain.
FENCE and FENCE.I ignore rd and rs1. FENCE.I also ignores its immediate.

Dispatch checks MEM_RS capacity for both FENCE and FENCE.I. The wrapper
omits the MEM_RS allocation for plain FENCE, including `sfence.w.inval` and
`sfence.inval.ir` which decode to FENCE. FENCE.I still takes a row. Neither
uses the LQ or SQ. Both are complete at ROB allocation, and the serializer
performs their store drain and any required instruction synchronization.
SFENCE.VMA and `sinval.vma` use MEM_RS to deliver their operands to the ROB.
FP activity overlapping at least two resident MEM_RS entries, one of them an FP
store, uses normal CDB wakeup, including the 16-cycle reopening delay. In the
wrapper, `MEM_RS_FP_STORE_SCOPE=0` drops the FP-store condition, and
`MEM_RS_FP_COOLDOWN_SHORT=1` shortens the delay to 4 cycles. INT_RS selects oldest-first with branch priority on port 0 (`AGE_BRANCH_SCHED=1`)
and oldest remaining ready non-branch across all entries on port 1
(`ISSUE2_WINDOW=INT_RS_DEPTH`), with back-to-back integer wakeup enabled on both
issue ports (`B2B_PORT1=INT_B2B_WAKEUP`). MUL_RS, MEM_RS and FP_RS select the
lowest-index ready entry; MEM_RS enables `ONEHOT_INDEX_ISSUE=1` to export one-hot
pre-issue candidates to the LQ (see the wrapper's
[memory issue selection](tomasulo_wrapper/README.md#memory-issue-selection)).

`INT_RS_DEPTH` must be a power of two from 2 to 32. Under `AGE_BRANCH_SCHED=1`,
the INT RS's second issue port considers all `INT_RS_DEPTH` entries (in
lowest-index mode, a nonzero `ISSUE2_WINDOW` can limit port 1 to the lowest
entries; zero or a value at least as large as `INT_RS_DEPTH` scans the full
station).

Mixed INT/FP instructions such as FCVT.W.S, FMV.X.W, and FLW with an INT base
read each source from the RAT that matches that source slot.

### FP rounding modes

If an FP instruction's `rm` field is DYN, dispatch substitutes the current
`frm` value into the RS entry. The front end holds younger instructions while
any CSR instruction is in flight, so the substituted value is always the one
in program order, and a later `frm` write cannot affect an FP operation
already dispatched. A DYN instruction that finds a reserved `frm` (5 to 7) is
illegal: the ROB records the fault at allocation (see its
[README](reorder_buffer/README.md#legality-checks-at-allocation)), so the
instruction traps and its result never retires.

### 2-wide dispatch

The 64-bit fetch aligner delivers one or two instructions per cycle,
compressed or full size, including pairs that straddle two fetch words. It
can pair a conditional branch with its sequential successor. A queued
branch, JAL x0 or return through ra can also pair with its predicted target.
In either case slot 2 must be a non-control instruction. PD discards that
partner on a direction change. Neither slot may be serializing, and slot 2 must have all its
parcels available and cannot be an FP compute op or a vector instruction.

Dispatch fires the pair as a unit after checking that every target structure
has room for both, so slot 2 never allocates alone. Slot 2 has its own RAT
lookups, rename, ROB entry, and RS packet. A slot-2 source that reads slot 1's
destination is redirected to the ROB tag slot 1 allocates in the same cycle,
so a dependency inside the pair behaves like any other renamed dependency.

A renamed source whose producer has already completed has missed that
producer's CDB broadcast. Dispatch therefore registers a done-repair query for
each renamed source (channels 1 to 3 for slot 1, 4 and 5 for slot 2; channel 6
stays idle because slot 2 never carries an FP compute op). One cycle
later the wrapper checks the ROB and, if the producer is done, wakes the RS
entry with its value.

Each bundle contains at most one branch or jump. Its checkpoint excludes
slot 2's rename when the branch is in slot 1 and includes slot 1's rename
when the branch is in slot 2. See [dispatch](dispatch/README.md) for the
bundle rules.

### 2-wide commit

The ROB retires up to two instructions per cycle. The head and head+1 retire
together when both are done, neither raised an exception, and neither is
serializing or vector (CSR, FENCE, FENCE.I, SFENCE.VMA, WFI, xRET, AMO, LR, SC,
or any vector instruction). A
correctly predicted branch may retire in either slot; a mispredicted or
early-recovered branch retires alone from the head. The RAT and SQ have second
commit ports for slot 2, and a correctly predicted branch in slot 2 trains the
predictors through its own capture path. The INT and FP register files each
have two write ports, built from two-write-port distributed RAM with a live
value table that steers reads to the slot-2 write when both slots write the
same register.

### Same-cycle bypasses

A matching CDB result can feed retirement in the same cycle. At the ROB
head the bypass handles ordinary non-exceptional completions. Branches
and jumps, CSRs, fences, WFI and xRETs use their usual completion paths.
At head+1 either lane's non-exceptional match feeds done and result data.
The two-wide hazard gate and slot-2 permission determine whether that
entry can retire.

The LQ has bypasses of its own. MEM_RS signals its next issue one cycle
early, so the LQ registers the address-update match in advance and the entry
is address-valid in the cycle MEM_RS issues. With translation on, the
look-ahead tag and load qualifier come from a surviving DMMU S1 operation,
or from the live issue when S1 is empty or killed. The LQ can prepare the
match before the DTLB lookup settles. A clean hit in any eligible entry
enters S2 directly. Other operations pass through S1. Only S2's address-update
pulse makes the matched entry address-valid. When the LQ's CDB staging
register is free and no stored result is waiting for it, a load's data from
memory, the L0 cache, or an SQ forward goes straight into the staging register
instead of through the entry's data field. See the
[load queue](load_queue/README.md).
