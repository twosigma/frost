# Frontend validity and decoded bundles

These two `cpu_ooo` submodules sit between the in-order front end and
dispatch. `frontend_validity_tracker` decides which packets in IF, PD, and ID
are real instructions. `decoded_bundle_queue` lets decode run ahead of
dispatch by buffering decoded two-instruction bundles. The
[CPU README](../../README.md) shows where they fit in the front end.

## Validity tracker

A two-stage valid chain (`if_valid_q`, `pd_valid_q`) follows packets from IF
to ID, so the NOP bubbles after a flush or reset, including the one-cycle
post-flush holdoff, never reach dispatch. ID's registered `is_real` bit marks
each slot that holds a real instruction rather than a bubble (PD's
`inject_nop`), which also rules out the PD-redirect bubbles. A bundle is valid
if either slot is real, and slot 2 dispatches only when it is. A NOP in the
program is a real instruction: it dispatches, retires, and counts in
`instret`. Dispatch, not the tracker, applies the recovery kill.

The tracker also finds unpredicted control flow. An unpredicted indirect jump
in slot 1 of IF (while a stall holds it there), PD, or ID feeds the
control-flow serialization stall in `ooo_pipeline_control`, which holds the
front end while a conditional branch or JALR is unresolved. That stall only
limits wrong-path fetch past the jump; recovery does not depend on it. IF
supplies slot 1's indirect class from the instruction memory's predecode
metadata, so the tracker does not decode the fetched parcel. PD and ID give no
class to a reserved compressed parcel or a fetch fault, including a refusal
by the PCC. Both trap.
Reserved `0x8002` (`C.JR` with `rs1 = x0`) expands to a JALR, and a faulted
packet can hold any opcode. The PD and ID per-class signals (conditional
branch, JAL, indirect) feed only [profiling counters](../perf/README.md) 20 to
22.

## Decoded bundle queue

The queue holds decoded bundles from ID until dispatch takes them. Its depth
is the `DEPTH` parameter (module default `4`; wired from `cpu_ooo`'s
`DECODED_QUEUE_DEPTH`, default `riscv_pkg::DecodedQueueDepth` = 4). The
remaining parameters have module defaults `WIDTH = 32`, `SHADOW_WIDTH = 1`,
`SPLIT_SHADOW_STALL = 0`, and `STALL_LATE_COPIES = 1`
(`decoded_bundle_queue.sv`); `cpu_ooo.sv` overrides all four
(`WIDTH = 2 * $bits(decoded_packet)`,
`SHADOW_WIDTH = 2 * $bits(producer_ctrl) + $bits(producer_vlc) + 4`, plus 5
with `MOV_LOAD_STEER`,
`SPLIT_SHADOW_STALL = 1`, and
`STALL_LATE_COPIES = riscv_pkg::FetchPaHoldCopies`). A nonzero depth must be
a power of two of at least 2.
The vector unit needs the queue. In a scalar build, depth 0 removes it.
ID then feeds dispatch directly. Dispatch back-pressure stalls the front
end, and ID replays its held bundle when the stall clears. One exception
applies in that mode: if an unrelated stall already held ID when a CSR
dispatched, ID still holds that CSR, so `ooo_pipeline_control` releases it
with one cycle in which ID advances but nothing dispatches. Otherwise the CSR
would dispatch twice. With the queue, the consumed bit below covers this
case.

| Case | Behavior |
|------|----------|
| Queue empty | The bundle in ID's output register reaches dispatch in the same cycle; the queue stores it only if dispatch does not take it |
| Queue full | `o_full` comes from registered occupancy, so dispatch has no combinational ready path back to fetch. A full queue refuses a new bundle even in a cycle when dispatch pops one, and the front end stalls on a full queue rather than on dispatch back-pressure |
| Dispatch | Pops a whole bundle when slot 1 allocates its ROB entry (`rob_alloc_req.alloc_valid`); slot 2, if present, fires in the same cycle |
| Flush | Any pipeline flush (trap, xRET, FENCE-class, or misprediction recovery, early or at commit) empties the queue, as does reset |

The head packet register has a separate nonempty bit for each group of up
to 64 bits. An empty queue or a pop enables every group. The load data
comes from the second row when there are at least two rows and from ID
otherwise. The 1,588-bit packet uses 25 groups. The final group has 52
bits. All copies load the same next occupancy on the same edge.

ID's output register can hold one bundle for several cycles while an
unrelated front-end stall keeps ID from advancing. A consumed bit records that
the queue has already accepted that bundle, so it is never enqueued twice; the
bit clears when ID advances. ID must not advance past a valid bundle the queue
has not accepted, and an assertion checks this.

Queued bundles hold decode results and prediction metadata, not operand
values. Dispatch reads the register files and RAT with the head bundle's
register fields (for a steered pair, below, the read index beside them) in the
cycle it dispatches, so renaming always sees every older instruction. After a
CSR dispatches, dispatch takes nothing more from the queue until the CSR has
committed and any register result is written back, because a CSR's CDB broadcast
carries only its write operand.

The decoded queue also registers the branch pairing veto. ID computes it
for both outcomes of the late stall decision. For the advancing packet,
the first slot checks the branch encoding and jump flags alongside the PD
illegal flag. A jump writes a link if its destination is nonzero. This
keeps the general destination classification out of that check. The
second slot checks only the encodings that can block pairing. It applies
PD's illegal bit to branches, jumps and fences, and uses the same atomic
width, base register and mode checks as ID. The core compares this veto
with the full decoded flags even when the first slot cannot branch.
Held packets use their own decoded flags. A stored bundle uses its own veto.
Empty bypass uses the veto of the next ID registers, including on hold,
reset and flush. Dispatch checks the result
against the corresponding branch class, predicted direction, link write
and slot-2 serializing fields. Resource checks and recovery stay in
dispatch. Before the optional address index, the shadow contains 176 bits
without RVY and 178 with RVY. Each of the two operation codes gains one bit.

The queue takes every bundle with a real instruction in either slot. It also
reports any queued unpredicted JALR (`o_indirect_pending`), except reserved
`0x8002`, to the control-flow serialization stall. Dispatch reads a register
copy of the head bundle rather than the queue RAM, and takes its narrow control
fields from a register (`o_shadow`) loaded a cycle early from ID's next-cycle
value (`o_from_id_to_ex_next`). `btb_correct_non_jalr` comes from the head
bundle instead: ID's target compare sets it late in the cycle, and dispatch only
stores it in the branch's RS entry. `cpu_ooo` keeps further copies of the shadow's
source-register fields (from `o_shadow_next`) for the INT and FP RAT lookups
and the register files' commit-bypass compares. The memory station also
gets a copy of the first operation from the same shadow input on every edge.
Dispatch gives fetch faults and illegal instructions the same priority on
both paths. Alongside these fields a single bit marks an identity ADDI
and a dependent integer LD. `cpu_ooo` checks
the expanded encodings, nonzero registers and base dependency in parallel
with ID, excluding faults in either slot (including the PCC checks), illegal
parcels and bubbles. It registers the
match with ID and the queue head, including the advancing and held outcomes
on empty bypass. Both outcomes clear the bit on reset, even when ID stalls,
because the queue's output shadow has no reset of its own.
[Dispatch](../../tomasulo/dispatch/README.md#source-operands)
uses it to select the copy's pre-rename operand in integer pointer mode.
In capability pointer mode, the LD waits for the untagged integer result of
the ADDI. The source's capability cannot authorize that load.

`cpu_ooo`'s `MOV_LOAD_STEER` parameter also matches
`add rd,x0,rs`, the form `c.mv` expands to, ahead of an integer LD on `rd`,
under the same qualification and with all three registers nonzero. It is on
by default in ordinary and hybrid builds. A purecap-only build refuses it.
In a hybrid build ID selects `rs` only in integer pointer mode, where the
address is unchanged and DDC authorizes the load. In capability pointer
mode LD must read the untagged result in `rd`. A pointer mode switch or
a trap flushes younger packets and their indices before refetch. Five more
shadow bits then carry slot 2's rs1 read index: `rs` for such a pair, otherwise
the instruction's own rs1. The register files, both RAT lookups, the
commit-bypass compares and dispatch's intra-bundle check read this index. The
instruction words keep their original fields. The index bits sit at the end of
each late-stall group (44, 45, 90, 135 and 180 of 181 in an ordinary
build, 45, 90, 91, 137 and 182 of 183 in a hybrid build), so every
other bit keeps the stall copy it uses without them.

The move and a steered LD read `rs` through different register-file read ports.
Each port has its own RAM copy, so the ports agree on a register the program has
not yet written only if the copies start with equal contents. The RAMs start as
zero, except in `FROST_RANDOM_START` simulations, which randomize each copy, and
in an ASIC, where their contents at power-up are unknown. On such a target any
two reads of an unwritten register can differ, with the parameter on or off, and
a steered LD's address can also differ from the value its move wrote. Software
there must write a register before it reads it.

The shadow also carries
slot 1's four vector legality classes (`vec_lmul_legality`), formed in
`cpu_ooo` from each copy of ID's output, which dispatch uses in builds without
the vector unit. A simulation assertion checks all four bits against the
shadow's instruction and decode outcome. With the unit, `vec_dispatch_legality`
registers the head's arithmetic legality from the shadow's instruction
and tracked `vtype`. Packed dots also use the restart index, which the
tracker predicts as zero after an earlier vector allocation. Vector
arithmetic waits one cycle at the head for the registered verdict.
Two instruction-only bits accompany the legality classes. One selects the
nonzero-`vstart` exception check for slot 1. The other marks a vector
instruction in slot 2 so dispatch can serialize it. Each producer copy
forms both bits before the queue captures its shadow.
Dispatch derives the vill and arithmetic-legality classes from the registered
operation and applies the fetch-fault and illegal-instruction overrides.
It combines these classes with the current vector state in its existing
allocation cycle. A simulation assertion checks that the queued restart bit
still describes the valid output packet.
When ID supplies separate next values for advancing and holding, the primitive
implementation combines early and late stall terms once per late-stall group.
Each shadow bit then selects head data, producer hold data, or producer advance
data in one LUT5. Queue ownership and producer advance data reach that final
selection directly. The generic form uses the equivalent head-select and
stall-select expression.

## Verification

The `decoded_bundle_queue` formal target proves FIFO order, payload
preservation, the consumed-bit rule, occupancy, and flush behavior at depths 2
and 4 with an 8-bit symbolic payload. It assumes an initial reset, legal pops,
and no producer overwrite before acceptance. The `decoded_bundle_queue` and
`decoded_bundle_queue_depth2` cocotb targets run randomized traffic with
bypass, wraparound, full queues, held bundles, reset, and flushes of live
entries. Assertions in `cpu_ooo` check the integration rules in whole-core
simulation. The `cpu_top_writethrough` test `reset_stalled_copy_ld_shadow`
pulses reset for one cycle with a stalled ADDI/LD pair in ID. It checks
the announced and bypass shadows against ID on the first cycle after reset.
The `cpu_top_mov_load_steer` target builds with `MOV_LOAD_STEER` on. It repeats
that check for a steered pair, and checks which pairs steer, the values they
retire, and a steered load restarted by a DMA write. In a hybrid build it also
checks an integer load before a mode switch and a load capability fault on
the same pair after the switch. It checks that a
steered load takes its bytes from a store held in the write buffer, waits when a
younger partial store overlaps that dword, also while that store moves from the
store queue to the buffer, and takes a store below DDR from the store queue.
Each of these runs beside the same program with the pair split.
The `decoded_exception_classes` target checks the queued restart check against
the full output packet through twelve cycles of arbitrary stalls, pops,
flushes and producer data, with the vector unit off and on. It assumes only
an initial reset; covers reach a full pop, a valid-output flush and a restart
exception class.
The `decoded_bundle_queue_split_stall` and
`decoded_bundle_queue_split_stall_depth2` targets also drive the separate
advance/hold values, early and late stall terms, and flush override. The
depth-four test uses a 1,588-bit packet with four late-stall copies across
181 shadow bits. The depth-two test uses a 32-bit packet with three copies
across eleven shadow bits.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
