# Dispatch

Dispatch moves instructions from the in-order front end into the
out-of-order back end. Each cycle it takes a bundle of up to two decoded
instructions and, for each one it fires, allocates a ROB entry, looks up its
sources in the RAT, renames its destination, sends it to a reservation
station, and saves a checkpoint if it is a branch or jump. It also checks LQ
and SQ room for memory operations; the wrapper allocates those entries from
the MEM_RS packet. When a needed resource is full, the bundle waits.

Bundles come from the head of the decoded queue that ID fills
(`DECODED_QUEUE_DEPTH`, four bundles by default), or straight from the ID
pipeline register when the queue is disabled. Dispatch is combinational apart
from the registered done-repair request (see
[Source operands](#source-operands)): the fire decision and every packet are
same-cycle functions of the bundle and the back end's resource status.
[`dispatch.sv`](dispatch.sv) is instantiated in `cpu_ooo.sv`, beside the
[Tomasulo back end](../README.md) it feeds.

## 2-wide bundle rules

Slot 2 fires only when slot 1 does, and a bundle fires or stalls as a unit.
If a valid slot 2 lacks room in a structure it needs, the whole bundle waits
and is presented again next cycle, so slot 2 never reaches the back end
alone. A bundle holds at most one branch or jump. IF and PD can pair a
conditional with a non-control, non-serializing instruction on the final
predicted path. A queued JAL x0 or return through ra can carry the first
instruction at its predicted target. Dispatch requires a jump in such a
pair to be predicted taken and to have no link destination. With the decoded
queue, `cpu_ooo` sets `REGISTERED_PAIR_BLOCK` and supplies this entire
branch pairing veto in the queue's registered shadow. Dispatch checks the
bit against the packets even when resources stall the head. A direct ID
connection computes the same predicate locally.

FP-compute ops (bound for FP_RS) and vector instructions stay out of slot 2;
FP loads and stores go to MEM_RS and may use either slot. The instruction
aligner advances past slot 1 alone when the next instruction is an FP-compute
op or a vector instruction, so that instruction arrives later as slot 1.
Dispatch backs this up by treating an FP-compute slot 2, or (with `VECTOR=1`) a
vector slot 2, as absent so slot 1 fires alone. With `REGISTERED_QUEUE_CLASSES=1`, dispatch also takes
pre-registered slot-1 station selects and vector restart permissions from the
decoded queue.

Every bit of `i_fp_rs_full` reports the same registered FP station status
with the pending packet's repair interlock. Bit zero feeds ROB admission.
Separate copies qualify queue control and shadow updates, the queue packet
mirror, the direction index, the return stack snapshot, vector allocation,
rename, and the second slot of each integer, multiply and memory station.
All destinations take the same bundle on the same edge.

Slot 2's room checks account for slot 1. The ROB check always uses
`i_rob_full_for_2`. A station, the LQ, or the SQ uses its "full for 2" status
when slot 1 needs the same structure, and its plain full status otherwise.
The checkpoint check is plain `i_checkpoint_available`, since a bundle saves
at most one checkpoint. When slot 2 is the branch,
`o_checkpoint_save_for_slot2` tells the RAT to include slot 1's same-cycle
rename in the snapshot. A branch in slot 1 instead saves the map before
either rename. On a direction or target miss, recovery discards the younger
ROB entry and any load or store queue entry it allocated.

With the decoded queue (the default), cpu_ooo sets `SLOT2_VALID_FROM_BUNDLE`,
and dispatch takes slot 2's presence from the bundle's `is_real` bit (a real
instruction rather than a bubble) instead of `i_valid_2`. The queue drives
`i_valid_2 == i_valid && is_real`, and an assertion checks it.

Because a bundle fires as a unit, slot 2 fires exactly when the bundle does
and slot 2 is present. Dispatch also exports each slot's destination and slot
2's checkpoint need before the fire decision (`o_alloc_has_dest`,
`o_alloc_has_dest_2`, `o_checkpoint_slot2_candidate`). The RAT gates its
rename writes with the bundle fire, and its checkpoint snapshot uses the
slot-2 candidate directly, which is safe because a checkpoint save implies
the fire.

Resource checks form separate bundle, station and checkpoint decisions.
Slot 1 checks the hold, ROB and checkpoint conditions in parallel with
its queue requests. Slot 2 checks the LQ, SQ and checkpoint separately,
then combines those results with its presence, pairing veto and ROB
status. Its station checks run in parallel with these capacity checks.
Slot-1 validity qualifies each completed decision and every allocation valid
output.

## Source operands

Each source reads the INT or FP RAT, as the `uses_int_rs*` and `uses_fp_rs*`
flags from ID select, and becomes an RS operand:

- A source that is not renamed is ready, with its value from the register
  file. With `RAW_INT_RF_VALUES` (set by `cpu_ooo`) an INT value comes from
  the bypassed register-file read that also feeds the RAT, with x0 masked to
  zero. Otherwise it comes from the RAT lookup. Its tag is meaningless and
  must not take part in wakeup or done repair.
- A source the instruction does not use is ready. Its value and tag are
  ignored. The combined packet sets its value to zero. A split MUL_RS packet
  can carry a nonzero register value for an unused source. INT_RS and MEM_RS
  (base) packets carry the INT lookup tag unmasked because wakeup acts only
  on operands waiting for a value.
- A renamed source carries the producer's ROB tag and waits for the CDB. The
  producer may have broadcast already, so dispatch also sends a registered
  done-repair request (channels 1 to 3 for slot 1, 4 and 5 for slot 2;
  channel 6, slot 2's FP source 3, stays idle because slot 2 never carries
  an FP compute op). One cycle later the wrapper checks whether that ROB
  entry is done and, if so, wakes the RS entry with the ROB's value.
  For channels 1, 2, 4 and 5, the core captures each repair tag separately
  for bank selection, the link bank and the two result banks. These address
  registers sample the same tag as the station copies.
- A slot-2 source that reads slot 1's destination normally gets slot 1's new
  ROB tag because the RAT lookup ran before slot 1's rename. For a legal
  `addi rd,rs,0` followed in the same bundle by `ld rt,offset(rd)`, with
  all three registers nonzero, `i_copy_ld` selects the copy's input as the
  base. Both consumers take the same bypassed RF value or the same old
  producer tag, including done repair on channels 1 and 4. This also works
  if the load overwrites `rs`. The ADDI still allocates, renames, executes
  and retires normally. ADDIW can sign-extend and never qualifies.
- Both shortcuts require integer pointer mode. A load in capability
  pointer mode waits for the move's untagged result in `rd`.
- `add rd,x0,rs` ahead of the same LD needs no select here. When ID steers
  the pair with `MOV_LOAD_STEER`, `i_rs1_addr_2` already names `rs`, so the
  LD takes `rs`'s ordinary lookup and channel 4 repairs the producer that
  channel 2 repairs for the move. If `rs` is `rd` the intra-bundle check still
  matches, and the LD waits for the move.

For an FP instruction with `rm = DYN`, dispatch writes the current `frm` into
the RS entry. Every CSR instruction keeps younger instructions out of
dispatch until its CSR write and register writeback are done, so this is the
rounding mode in program order.

## Stalls

Dispatch stalls when a resource it needs is exhausted: the ROB, the target
station, the LQ (loads, LR, AMOs), the SQ (stores, SC, `cbo.zero`, Zicbom), or
the checkpoint pool (branches and jumps). ID registers whether an instruction
needs an LQ or SQ entry (`needs_lq`, `needs_sq`, from the operand classifier).
An illegal instruction, an FS=Off FP load or store among them, or a fetch fault
needs neither, whatever its bytes decode as: it goes to INT_RS to raise its
exception, so it never waits for a full queue. The external `i_hold` input
blocks firing during early back-end recovery, a misaligned-access engine
hold, or interrupt qualification after a CSR write. `o_status` gives each slot-1 resource its own flag, plus
`slot2_block_*` flags for cycles where slot 2 alone holds the bundle, so the
[counter aggregator](../../cpu_ooo/perf/perf_counter_aggregator.sv) can count
those causes directly. The external hold has no flag of its own.

`o_stall` is `dispatch_valid && !bundle_fire_ok`: a valid bundle is blocked.
`o_status.stall` has the same value and feeds the counters. With the decoded
queue, the front end stalls on the queue's full flag, and a bundle leaves the
queue only when it allocates.

Without the queue, pipeline control uses `o_stall` to stall the front end and
replay the blocked ID packet, and there it must stay qualified by validity. A
stall on resource status alone can make an instruction dispatch twice: X
dispatches while another stall holds ID, and the next cycle ID still holds
X's image, now invalid. If X's resource has filled by then, the unqualified
stall replays X as valid, and X dispatches again once room returns. A
resource-only term may drive the front-end hold, but the replay must use the
qualified one, and registering the stall needs somewhere to keep the blocked
packet, such as a one-entry ID-to-dispatch skid buffer.

## RS routing

ID pre-decodes each instruction's station (`rs_type`); the
[back-end overview](../README.md#reservation-station-routing) has the table.
Dispatch emits one packet per station for each slot and sets
`valid` only on the selected one. Plain FENCE has the MEM_RS class for
admission. The wrapper discards that packet before station allocation
because the ROB serializer handles the entire operation.

JAL, WFI, MRET, SRET, DRET, and (with `VECTOR=1`) `VTOX`, `VTOF`,
`VARITH_C`, `VARITH_M`, `VLOAD`, and `VSTORE` have no station (`rs_type == RS_NONE`) and
allocate a ROB entry (plus a VMT entry for `VLOAD` and `VSTORE`). JAL is done at allocation, since its link
address and target are known then. WFI and the xRETs are also done at
allocation and wait at the ROB head in the serializing FSM (see "Serializing
instructions" in the same overview, and in the
[ROB](../reorder_buffer/README.md#serializing-instructions)).

`VARITH_F` uses FP_RS to capture the f-register scalar, including dependencies
on older FP writes. It has no scalar destination; its completion value carries
the operand through the ROB into the committed vector queue.

For a fetch-fault pseudo-op, dispatch clears the JAL, JALR, FENCE, FENCE.I, WFI
and MRET class bits in the ROB request. These masks protect the allocation
interface. ID passes faulting fetches to that interface as decoded NOPs with
the fault and PC attached. Dispatch also clears `is_amo` on illegal
instructions and fetch faults so an illegal `OPC_AMO` encoding does not raise
the atomic interrupt shield or count as an atomic head wait.

## PC-derived immediates

The RS immediate word carries values ID precomputes from the PC, so the ALU
never needs the PC:

| Instruction | `imm` carries |
|-------------|---------------|
| Conditional branch | `branch_target_precomputed`, the taken target |
| AUIPC | PC + U-immediate |
| JALR | The link address; the 12-bit offset travels in `jalr_imm` |
| Fetch-fault pseudo-op | The xtval: the PC, or PC + 2 when only the second halfword of a page-straddling instruction faulted |

`jalr_imm` holds the I-immediate bits of every instruction. `fp_shim` reads the
half-precision format of an FP operation from it
(`riscv_pkg::FpHalfFmtBit`).

A conditional branch also gets `predicted_target_ok`: ID's comparison of its
target with the prediction, from the same source as `predicted_target` (PD's
target after a taken PD redirect, otherwise the RAS if it predicted, else the
BTB). Branch resolution checks this one bit instead of comparing addresses,
and a simulation check compares it with the full comparison for every
dispatched conditional branch predicted taken. JALR compares its computed
target with `predicted_target` at execute.

The INT station keeps `pc`, `link_addr`, and `predicted_target` in a
ROB-tag-indexed side RAM for branch resolution and early recovery (see the
[reservation station](../reservation_station/README.md)). The ROB request
carries its own copies of the PC, link address, and targets for commit-time
recovery and predictor training.

## Verification

The `dispatch` cocotb target covers stalls, station routing, source
resolution and renaming, two-slot bundles, checkpoints, immediates, and
rounding modes. A stalled integer pair retries across the tag wrap. Both
station packets and the registered repair requests are checked against the
last writer of each source in program order. Two more pairs check that the
second instruction waits for the first only on a register of the same file.
Back-to-back FP packets check all three registered repair channels. An FMA
queries its renamed second and third sources. A square root queries only
its first source, and only when renamed.
The `dispatch_admission` formal target checks the bundle admission equations
with `SLOT2_VALID_FROM_BUNDLE` off and on.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.

The decoded queue carries one instruction-only restart check beside its
control shadow. It includes the fetch-fault and illegal-instruction overrides.
`QUEUED_RESTART_CHECK` uses this registered bit; direct dispatch computes the
check locally. The vill and arithmetic-legality classes use the existing
registered operation, with the fault overrides applied after classification.
The current `vtype`, arithmetic legality and `vstart` still qualify the classes
at dispatch. Queue bypass, stalls and pops move the restart check with the
instruction, so dispatch and allocation retain their existing cycles.
