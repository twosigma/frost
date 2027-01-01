# Reservation Station

A reservation station holds renamed instructions until their source operands
are available, then issues them to a functional unit. `reservation_station.sv`
is one parameterized module, and the
[Tomasulo wrapper](../tomasulo_wrapper/README.md) instantiates it four times.
Each instance accepts up to two instructions per cycle from dispatch, wakes
waiting operands from both lanes of the common data bus (CDB), and issues the
selected ready entry through a stage-2 register. The integer station has a
second issue port for a second ALU. The integer, memory and multiply stations
also wake operands from both of the integer station's stage-2 registers, so an
operation can issue as soon as the ALU result is ready.
The wrapper defers this early wakeup while FP work is active and at least
two memory-station rows are occupied, one of them by an FP store, with a
16-cycle reopening delay. Clearing its `MEM_RS_FP_STORE_SCOPE` parameter drops
the FP-store condition, and `MEM_RS_FP_COOLDOWN_SHORT` shortens the delay to 4
cycles.

| Instance | Entries | Issues to |
|----------|---------|-----------|
| INT_RS | 16 (`INT_RS_DEPTH`) | `int_alu_shim` on port 0, a second `int_alu_shim` (ALU2) on port 1 |
| MUL_RS | 4 | `int_muldiv_shim` |
| MEM_RS | 8 | Address generation for the LQ and SQ, through the data MMU when translation is on |
| FP_RS | 6 (`riscv_pkg::FpRsDepth`) | `fp_shim` (three sources, for FMA) |

The [routing table](../README.md#reservation-station-routing)
lists which instructions go to which station.

An entry's life: dispatch writes it into a free slot, its sources become
ready, issue moves it into the stage-2 register and frees the slot, and the
functional unit takes it from stage 2.

## Dispatch

Each instance has two dispatch ports, one per dispatch slot. Slot 1 takes the
lowest-index free entry. Slot 2 takes the next free entry, or the lowest one
when slot 1 is not using this station. FP_RS ties slot 2 off, because
dispatch never puts an FP compute op in slot 2. MUL_RS's divide gate also
holds back `vsetvli`, `vsetivli` and `vsetvl`, which share it with the
divider: one of them issues only while neither unit holds an operation or an
untaken result.

`o_full` and `o_full_for_2` are registered. All `FULL_COPIES` bits of `o_full`
sample the same decision and reset together. `o_full_for_2` means at most one
entry is free; dispatch checks it when both slots target the same station.
The INT and MUL stations compute the full flags for all issue-count outcomes.
Issue acceptance selects the result after dispatch-width decoding. Flush uses
a separate count of surviving entries, independent of issue acceptance.
A previous count can miss both slots of the last dispatch. Reserves of zero
or one therefore use exact next counts. A reserve of at least two permits
conservative flags based on the previous occupancy alone.

A flush has priority over dispatch: in a flush cycle the station accepts no
dispatch and moves no new entry into stage 2.

## Operand wakeup

A source that is not ready at dispatch gets its value in one of three ways.
INT_RS, MEM_RS and MUL_RS can also issue an entry on an ALU producer that has
not yet reached the CDB (see [back-to-back wakeup](#back-to-back-wakeup)).

### From the CDB

Every cycle, each valid entry compares its unready source tags against both
CDB lanes. A match captures the value and sets the source ready at the clock
edge. The same comparison feeds the ready check, so an entry can issue in the
cycle its last operand is broadcast, taking the value straight from the CDB.
Both lanes feed this bypass in every instance (`LANE1_ISSUE_BYPASS`). The two
lanes never carry the same tag, so at most one lane matches a given source.
The wrapper can place a staged load result into an idle input lane for INT_RS,
MUL_RS, MEM_RS, and FP_RS. The same capture and issue rules apply to that early token;
see [early load wakeup](../tomasulo_wrapper/README.md#early-load-wakeup).

### During the dispatch cycle

A broadcast in the dispatch cycle would miss the new entry, which becomes
resident only at the next edge. The station records a pending bit and a lane
select for that source and registers both lane values; on the next edge the
source takes the registered value and becomes ready. This case costs a cycle,
and in exchange the CDB compare stays out of the dispatch write.

While a source is pending, its same-cycle bypass is off. Otherwise a
broadcast that reused the ROB tag in the delivery cycle could issue the entry
with another producer's value. Current pipeline depths cannot reuse a tag
that quickly; the pending bit rules it out regardless.

### Done repair

Dispatch marks every renamed source not ready, because the RAT does not know
whether the producer has completed, and a producer that completed before
dispatch will not broadcast again. Dispatch therefore registers the tag of
every renamed source, and one cycle later the wrapper reads the ROB's done bit
and value for each tag and returns them on six repair channels (`i_repair_*`):
1 to 3 for slot 1's sources, 4 to 6 for slot 2's.

A station consumes the channels in one of three ways:

- By tag match, the module default: every resident entry compares its source
  tags against all six channels. `DISPATCH_REPAIR_BYPASS` also applies a match
  as the entry is written, and `ISSUE_REPAIR_BYPASS` lets a match satisfy the
  ready check and supply the value at issue. No production instance uses this
  form.
- By allocation (`ALLOC_INDEXED_REPAIR=1`), on INT_RS, MUL_RS, and MEM_RS. The
  station remembers the entry each dispatch slot allocated, as a one-hot
  token, and one cycle later channels 1 to 3 write that slot-1 entry's sources
  and channels 4 to 6 the slot-2 entry's. The source becomes ready in the same
  cycle as with a tag match, without comparing six tags against every entry.
  Tokens are taken only on dispatches that commit an entry and are dropped on
  any flush. This mode requires both bypass parameters off.
- Not at all: FP_RS ties the channels to zero. Its packets wait in a
  one-entry buffer in the wrapper, which applies the repair before the packet
  enters the station (see the
  [FP dispatch buffer](../tomasulo_wrapper/README.md#fp-dispatch-buffer)).

A repair response and a deferred dispatch-cycle delivery can reach the same
source on the same edge, and both then carry the same producer's result
(simulation asserts this). In allocation-indexed stations the two share one
data bus per slot and source, and the deferred delivery takes priority over
live CDB, repair, and dispatch writes.

## Issue

MUL_RS, MEM_RS and FP_RS select the lowest-index ready entry; INT_RS enables
`AGE_BRANCH_SCHED=1` to schedule oldest-first with branch priority on port 0
and oldest remaining ready non-branch across all entries on port 1 (see
[dual issue](#dual-issue-int_rs)). When `ONEHOT_INDEX_ISSUE` is enabled (MEM_RS
in the core), each row's
mask excludes rows that have a lower-index ready row, producing a one-hot
lowest-index winner for both issue selection and every pre-issue candidate so
the payload encoder and LQ (`PREISSUE_READY_ONEHOT=1`) avoid another priority
scan. This option requires the generic single-issue selector (`DUAL_ISSUE`,
`PREPARE_ISSUE_CONTROLS` and `CAPTURE_PRIMARY_EFFECTIVE_OPERANDS` are off).
Readiness diagnostics and the contention counter still count every eligible
row, independently of selection priority.

Index is not age: allocation reuses the lowest free entry, so a younger
instruction can sit below an older one. Without `AGE_BRANCH_SCHED`, INT_RS
finds the lowest-index ready entry in two
levels, the lowest ready entry in each group of four and then the lowest
group that has one, which gives the same index as a serial priority encoder.
With `AGE_BRANCH_SCHED=1`, `rs_age_branch_selector` supplies the folded four-entry
group pick and group index for the oldest ready branch (or oldest ready non-branch
when no branch is ready).
The same winner selects the resident value by index and its forwarding flags
by one-hot grant when issue controls are prepared.
The selected operand prefers lane 0, then lane 1, then CDB or resident/repair
data. Coincident CDB matches retain the existing bitwise OR of their values.
This preserves the integer station's grouped operand-selection structure
alongside the registered admission guard.

An entry issues when it is ready, `i_fu_ready` is high, and the stage-2
register is empty or being emptied this cycle. At the clock edge the entry
moves into stage 2 and its slot frees; the functional unit sees it on
`o_issue` in the next cycle. For an RVY address change, stage 2 holds
the packet for an extra cycle while the shim forms the new address.
During that cycle the port cannot refill or wake any local or external
consumer. The other port remains independent. Ordinary integer operations
and YMV need no preparation. INT_RS stores the need for that extra cycle
in each row at dispatch. Both ports select it alongside the opcode so
the decision to wake a consumer does not wait for opcode decode.

`o_issue_staged` (`o_issue_2_staged` on port 1) means a packet is present
and has finished any preparation. The station asserts `o_issue.valid`
when both `o_issue_staged` and `i_fu_ready` are high. `o_issue_is_jalr`
repeats `o_issue.is_jalr` outside the packet for logic that computes
`i_fu_ready` from what stage 2 holds.

The stage-2 valid bits (`stage2_valid`, and `stage2b_valid` for port 1) set on
an issue and clear on reset, on a flush that covers the packet, and when the
functional unit accepts the packet without a refill. The payload registers
behind them have no reset and load on every cycle with `i_fu_ready`
(`i_fu_ready_2` for port 1) outside preparation. While a packet is held
they do not change, so a valid packet always carries the
values captured when it issued. A few registers keep the issue-only load:
`stage2_is_jalr` (`o_issue_is_jalr`), `stage2_op` on the station built with
`DIVIDE_ISSUE_GATE` (see [Divide gate](#divide-gate-mul_rs)), `stage2_is_sc`,
and the copies of the stage-2 ROB tag used by the branch side RAM and by
`o_branch_predicate_tag`.

In capability builds MEM_RS registers `o_mem_bounds_pending` with src1,
including on a bypass from either CDB or ALU lane. It is set for tagged,
unsealed, well-formed authorities with finite bounds. It follows the
same hold and refill as the operand. The wrapper uses it to decide
whether to wait for the range comparison. Hybrid integer mode uses
the DDC decision instead. This output requires indexed repair without
forward wakeup or primary effective operand capture.

The contract for readers: every stage-2 payload output other than
`o_issue_is_jalr` (and `o_issue.op` on the station built with
`DIVIDE_ISSUE_GATE`) may change in any cycle in which stage 2 holds no
packet. A reader must qualify those outputs with the valid (`o_issue.valid`,
`o_issue_staged`, or the port-1 equivalents) before using them, including
for busy, stall or ready logic.

For indexed operand repair, the Xilinx implementation prepares resident,
CDB and pending-delivery priority before applying the two ROB repair-valid
inputs in the final write-select LUTs. For each of the first two INT_RS
operands, three banks decode both repair channels in parallel from the
same priority terms. MEM_RS and MUL_RS similarly bank the two dispatch
selects for each operand. Deferred CDB delivery takes priority, followed by
resident CDB, resident repair and dispatch writes.
In a capability build with free-entry broadcast, the two dispatch masks
already exclude occupied entries. Both possible slot 2 targets are
checked for space before slot 1 intent arrives. Only pending delivery
can override a prefill. For the first two operands, a free entry writes
every cycle.
In the capability builds of INT_RS, MUL_RS and MEM_RS, a waiting
operand writes every cycle. Without a matching delivery the masked data
bus writes zero, including a clear capability tag. Only a qualified
delivery sets ready. An issue on the wakeup edge takes the forwarded
value. An uncached store response still prevents an early load from
overriding a live broadcast or repair. The payload register enable
does not depend on that response. In MUL_RS each bank can enable the
first free row before slot 1 intent arrives. Only writing a second free
row needs that intent. Recovery and single-step completion prevent a
paired write on the same edge that they block dispatch.

### Progress under low-index reuse

A ready INT entry at the ROB head stops retirement until it issues and
completes. A lower entry frees on selection into stage 2, but its ROB tag
stays allocated. Each competing instruction can take a station slot to
stage 2 only once. With no recovery, at most 31 other instructions can
pass the head, counting future allocations into free ROB slots. That gives
at most **15 lost dual-issue selections**, or **31 lost port-0 opportunities**
if only one competitor issues at a time. The stage-2 transfer to a ready
sink takes one further clock. Port 0 sees every row, including rows outside
the second port's window.

A partial flush prevents selection and dispatch on that edge. It can free
younger tags, so the 31-instruction count starts afresh. Rewinds cannot
continue forever while the same entry waits. Number younger ROB positions
from the waiter toward the tail. The first younger position cannot be
replaced while the waiter stays in the station. Each subsequent position
can be replaced only by recovery from an earlier position. Each instance
of a branch or jump can redirect early at most once, and the redirect
retains that instruction. Induction over the finite ROB therefore bounds
all refills. Older instructions can retire only once, and recovery that
discards the waiter ends the wait.

These bounds count competition for issue while the entry is eligible.
They exclude operand and sink stalls. In `cpu_cdb_progress`, a multiply
wakes all 16 rows. Dependent and independent adds refill low rows as row 15
reaches the ROB head. The test checks the younger tags that pass it and its
delivery to the ALU. The eight-entry unit test also recycles tags independently
of retirement for 2,048 clocks to check the selector and drain.

## Divide gate (MUL_RS)

MUL_RS feeds a pipelined multiplier and a divider that takes one operation at
a time. The vector-config ops (`vsetvli`, `vsetivli`, `vsetvl`) count as
divides here: the shim's single vector-config result register shares the
gate. `i_fu_ready` covers only the multiplier, since lowering it for a
waiting divide would also stop the multiplies behind it. Instead MUL_RS
(`DIVIDE_ISSUE_GATE=1`) keeps a divide bit per entry, which stage 2 carries,
and treats a divide entry as not ready while `i_divider_busy` is high or stage
2 holds a divide. Multiplies issue past waiting divides.

A presented divide therefore always finds the divider idle: a divide enters
stage 2 only while the divider is idle and no other divide is in stage 2, and
the divider leaves idle only by starting the divide that stage 2 presents. The
stage-2 term covers the cycle a divide leaves stage 2, when the busy input is
still low. The gate requires `DUAL_ISSUE=0`. Waiting divides still hold
entries, so a station full of divides stops dispatch.

`DIVIDE_ISSUE_GATE` also marks the station that feeds the multiply/divide shim
(`int_muldiv_shim`), which decodes `o_issue.op` into its busy output without
`o_issue.valid`. On that station `stage2_op` keeps the issue-only load, so
`o_issue.op` stays at the last issued operation while stage 2 is empty and an
unready entry cannot raise the shim's busy output. Any station that feeds that
shim must set the parameter.

## Forward wake (FP_RS)

FP_RS uses `FWD_WAKE=1`. The FP shim names a pipelined operation
(`i_fwd_wake_*`) one cycle before its result reaches the FMA or direct-path
fast-pipe tail register (`i_fwd_value`). A source whose tag matches counts as
ready that cycle, like a CDB bypass, and an entry issued on it records a
per-source forward mask in stage 2. In the next cycle, when `o_issue` presents the packet, the operand
comes from `i_fwd_value`; a packet still held after that cycle uses a copy
captured at its end. A matching entry that stays resident schedules a capture
when neither flush input is asserted on the wake edge. It captures
`i_fwd_value` on the following edge even during a flush, making the source
ready. The wake comes from registers, and its producer is never squashed
unless the consumer is too (the consumer is younger), so a stale wake cannot
reach a reused tag. Entries that miss a wake, such as survivors of a flush on
the wake edge or entries dispatched in the wake cycle, use the surviving
producer's CDB broadcast. The station checks that each source's forward and
CDB selects are mutually exclusive. The wrapper checks both FP station lanes
in the wake cycle and the next cycle. `FWD_WAKE` requires the generic station form.

`FP_ENGINE_GATE` makes the divide gate's class the FP operations the pipeline
does not execute, so pipelined operations issue past a waiting divide, square
root or conversion.

## Dual issue (INT_RS)

INT_RS uses `DUAL_ISSUE=1`, `AGE_BRANCH_SCHED=1`, `ISSUE2_WINDOW=INT_RS_DEPTH`,
and `B2B_PORT1=INT_B2B_WAKEUP`. Its second issue port
(`o_issue_2`, `i_fu_ready_2`) has its own payload storage and stage-2 register
and shares the four-way CDB-cofactored `rs_age_branch_selector` with port 0.
Port 1 feeds ALU2.

- With `AGE_BRANCH_SCHED=1`, a strict lower-triangular age matrix (`age_tri`,
  `DEPTH * (DEPTH - 1) / 2` flip-flops, 120 for 16 entries) records allocation
  order on 0/1/2-wide dispatches (slot 2 younger than slot 1) without clearing
  on flush. Port 0 selects the oldest ready branch-class entry, or the oldest
  ready non-branch entry when no branch is ready. Port 1 selects the oldest
  ready non-branch entry across all `DEPTH` entries other than port 0's pick
  (so entry 0 can issue on port 1 when a higher-index branch or older entry
  takes port 0). With `B2B_PORT1=1`, both port 0 and port 1 wake from both
  back-to-back ALU lanes and capture forwarded operands through a post-select
  bypass mux and shift-amount override.
- With `AGE_BRANCH_SCHED=0` (legacy lowest-index mode), port 1 selects the
  lowest-index ready non-branch other than port 0's pick. `ISSUE2_WINDOW`
  limits the search to entries below that index. The default `0` and values
  at least `DEPTH` search the whole station. With `B2B_PORT1=0`, port 1
  excludes back-to-back-only entries and port 0's lane-inclusive pick
  (`LOWER_READY`).
- Conditional branches and JALR issue only on port 0, which has the only path
  into branch resolution and the ROB's branch update.
- Both modes exclude port 0's pick from port 1 even when port 0 is stalled, so
  the two ports never take the same entry.

`rs_age_branch_selector` (in [`coherent_rs_issue2_selector.sv`](coherent_rs_issue2_selector.sv))
ranks the four CDB-valid combinations in parallel
(`PREPARE_ISSUE_CONTROLS=1`, `PRE_SPLIT=0`). For each row, every branch
outranks a non-branch and age breaks ties within a class. These comparisons
can run before wakeup completes. A ready row wins port 0 if no higher-ranked
row is ready. The back-to-back and CDB forwarding flags start as row
zero's, and the one-hot bit flips those that differ in the picked row. An
empty mask thus keeps the encoded pick's row-zero fallback. Operand data
still uses the four-entry group pick and index.

Port 1 compares non-branches by age. It can select the oldest non-branch
beside a branch, or use the candidate with exactly one older ready
non-branch when port 0 takes the oldest. Triple reductions share the
presence and population checks. The station prepares the ready
non-branches together with each ready mask, since the class is known from
dispatch. Live CDB validity selects the prepared
outputs. The live one-hot grant drives the first operand, the shift
amount and the entry clear. Its `MAX_FANOUT` target of 48 allows
synthesis to replicate the grant near those consumers.

With prepared controls and Xilinx primitives, each row has a separate
four-way select for each 32-bit slice of the second operand. The last
select drives the high 26 bits of a capability and the nine opcode bits
of the prefilled payload. Other fields still use the shared grant.
Portable logic and the direct selector use that grant for both operands.
With capabilities, each prepared pick of either port also reads its row's
address preparation bit, so that bit does not wait for the live grant.
Both ports read three bits per group and combine the group hits. In a
16-entry station the six group hits fit in one final reduction.

Each entry chooses between its two CDB lanes and its stored value before
the grant arrives. The wide mux uses a kept select for each source and
lane after checking CDB validity. This keeps the unqualified tag match
off the data bits. The grant then reads three entries per group, and an OR
of the groups gives the operand. `KEEP` on both levels stops synthesis
from chaining the grant through the entries. The shift amount and the
back-to-back selects use the same two levels.

The simulation checks the one-hot winner against a selector
that ranks the two classes separately using live readiness. The local proof
uses split inputs for its independent port 1 reference.

Port 0 prepares separate low and high half-word selects for CDB and
back-to-back forwarding. Port 0 forms the common data bus (CDB) and ALU
candidates alongside the stored operand read. The final choice fits in one
six-input lookup table per bit. Port 1 prepares such selects for
back-to-back forwarding, with the low select also feeding the shift amount.
Each pair has identical
logic. During synthesis, `KEEP` preserves the mux boundary and `MAX_FANOUT`
requests 32 loads per driver. Leaving off `DONT_TOUCH` allows implementation
to remove a buffer between copies. Simulation checks each pair on issue.

In legacy lowest-index mode (`AGE_BRANCH_SCHED=0`),
[`rs_issue2_selector.sv`](rs_issue2_selector.sv) computes port 1's pick with a
balanced tree, and `coherent_rs_issue2_selector` computes it with prefix
eligibility and `mask & (~mask + 1)` isolation for each of the four CDB-valid
combinations.
Each combination also selects the immediate-use bit and ROB tag (plus port-1
back-to-back lane flags and shift-immediate decode when `B2B_PORT1=1`) before
live CDB validity. In the INT form with internal lanes, every valid nonbranch row
has its writeback hint set, so port 1 uses each combination's presence result
as its selected hint, which is zero when nothing is selected. Other station
configurations select the hint with the winner mask.
The secondary clear mask applies port permission to the winner mask. A zero
winner mask clears no entry.

The integer, multiply and memory stations use first-free and second-free
one-hot masks for allocation controls and repair targets. Index zero is the
fallback when the requested free entry is absent. Slot 2 selects its mask from
dispatch intent. In MEM_RS and MUL_RS each row qualifies both possible tag writes
with capacity before applying intent. Slot 2 wins a shared row. These
speculative writes do not make the row valid.

With `PREPARE_ISSUE_CONTROLS=1`, the station computes the shift amount for
each entry before winner selection. The entry chooses its immediate or
effective second operand. The occupancy count selects among the four issue
outcomes after dispatch arithmetic; flush selects the surviving-entry count.

Port 1's stage-2 register captures each operand's final value at issue (back-to-back
ALU lane 0, back-to-back ALU lane 1 when `B2B_PORT1=1`, CDB lane 0, CDB lane 1,
then the resident or repair value), so ALU2 reads its operands straight from
flip-flops. Port 1 also registers a six-bit shift amount, `o_issue_shift_amount_2`:
the immediate's low six bits for an immediate shift, otherwise the low six bits
of the final src2 value (including any post-select back-to-back ALU result when
`B2B_PORT1=1`), decoded by `riscv_pkg::projected_shift_controls` as in the ALU.
ALU2 shifts by this amount. In capability builds INT_RS also captures
`o_issue_shift_amount` from port 0's selected immediate or final src2 on
the same edge as its operands. Each entry picks its immediate, a CDB lane or
its stored src2 first. The primary winner mask then reads that value in the
same two levels, and a back-to-back result replaces it last unless the
winner takes its immediate. Both ports keep their amounts on stalls.
Without capabilities port 0's ALU derives its own amount.

## Back-to-back wakeup

INT_RS, MEM_RS and MUL_RS use `B2B_WAKEUP=1`. The wrapper temporarily
clears `i_b2b_allow` while at least two MEM_RS rows are occupied and FP work
waits, executes, or holds a result. With the wrapper's
`MEM_RS_FP_STORE_SCOPE=1`, the default, one of those rows must also hold an FP
store: `TRACK_FP_STORE=1` keeps one class bit per entry, written with the row's
allocation, and `o_has_fp_store` is high while a valid entry has it set.
Both the registered occupancy count and that flag exclude
the memory stage-2 packet. Those stations then use normal CDB wakeup, avoiding early integer-derived addresses
that reorder memory issues around FP stores. The admission input defaults to
one and changes neither resident source capture nor the exported producer
lanes. Early wakeup resumes after 16 consecutive cycles (4 with
`MEM_RS_FP_COOLDOWN_SHORT=1` in the wrapper) with either fewer
than two MEM_RS rows occupied, no FP store in them when the scope is on, or the FP station (including its buffer and
any held stage-2 packet), pipeline, engine, and result adapters all idle.
Reset starts with admission enabled. With `B2B_REGISTER_ADMISSION=1`, INT_RS
registers a separate admitted-valid copy using `i_b2b_allow_next` and the
producer validity for that edge. With capabilities the copy excludes
the preparation cycle of an address-changing instruction. Both ports
include this veto in the data presented to the admission registers.
The raw export is masked for that same cycle. Held packets are qualified
again every cycle, including guard closure and reopening. MEM_RS and
MUL_RS read the admitted copies on `i_b2b_lane_admitted`. The raw lane
exports stay available.
The wrapper supplies the same next guard to these copies and its reference
admission register, preserving the original issue cycles.

A CDB broadcast reaches the stations in the cycle after its unit produces
the result, so a consumer woken by the CDB issues two cycles after its
producer. Each of INT_RS's stage-2
registers is therefore also a wakeup lane: with admission enabled, while it
holds a packet that writes the CDB, a waiting source with that packet's ROB
tag counts as ready, and an entry issued on it captures that lane's ALU result (`i_b2b_value` for port 0's
packet, `i_b2b_value_2` for port 1's) as its operand on the same edge. An ALU
operation, a load or store (address base or store data) or a multiply that
depends on a single-cycle integer operation issues in the cycle after its
producer, whichever port the producer used. In INT_RS, port 0 always accepts
lane wakes and port 1 also accepts them when `B2B_PORT1=1` (the wrapper default
whenever `INT_B2B_WAKEUP=1`; see [dual issue](#dual-issue-int_rs)).

- The ALU computes its result from the stage-2 payload, which does not change
  while the unit holds the packet, so a lane has no ready term: the result is
  final in every cycle the packet is in stage 2. A load, store or multiply can
  issue and complete while the unit still holds its producer; the producer's
  CDB broadcast later carries the same word.
- A ready source, or one with a deferred dispatch-cycle delivery, does not
  match, as for the CDB lanes. A packet in stage 2 has not broadcast, so a
  source a stage-2 lane wakes matches neither the other stage-2 lane nor a CDB
  lane.
- The wake changes no resident state. An entry that matches a lane but does
  not issue in that cycle waits for its producer's CDB broadcast.
- Nothing issues in a flush cycle or while the wrapper's recovery hold blocks
  issue. A flush that removes a producer also removes its consumers, which
  are younger.
- INT_RS compares its issue tags against one of `ISSUE_CDB_TAG_BANKS`
  register copies of each lane's valid bit (stage-2 valid with the CDB-write
  hint) and ROB tag, and keeps `B2B_LANE_EXPORTS` more copies for the other
  stations, on `o_b2b_lane_valid` and `o_b2b_lane_tag`. The copies load with
  the terms of the stage-2 registers they copy. Every packet port 1 issues
  writes the CDB, so each lane-1 valid copy equals port 1's stage-2 valid bit
  and has a flat next state: it holds while port 1's unit is not ready, takes
  the current winner's presence when it is ready and no flush blocks issue,
  and clears on reset or when the held packet is flushed. The tag copies keep
  their load on every ready cycle, including idle ones. MEM_RS and MUL_RS read
  their copy on `i_b2b_lane_valid` and `i_b2b_lane_tag` (`B2B_EXTERNAL_LANES`).
- MEM_RS and MUL_RS store the ALU result in the stage-2 operand register that
  otherwise holds the resident or repair value. With RVY, MUL_RS also
  selects the CDB value before this register so MULW and the vector
  length calculation see the final operand directly. MEM_RS's pre-issue look-ahead
  counts the lanes in every candidate ready vector, so the load queue's match
  still names the entry that issues.

Conditional branches do not write the CDB and wake nothing. FP_RS wakes on
integer ALU results from the CDB only; its FP forward wake is unchanged.

## Storage

Fields that every entry compares or updates in parallel live in flip-flops:
valid and ready bits, source tags and values, the ROB tag, and the few bits
the port-1 selector and shift amount need. Fields written once at dispatch and
read once at issue live in payload storage with one write port per
dispatch slot: the operation, immediate, JALR offset, rounding mode,
prediction bits, memory-op flags, CSR address and immediate, checkpoint ID,
compressed flag, and a branch-class predecode. Port 0 uses distributed RAM
except for the INT station's opcode, which uses a register bank
read by the primary winner's one-hot mask. The INT station reads port 1's
register bank with its own one-hot winner. Without capabilities, both
register banks write on dispatch and slot 2 wins a same-row collision.

With capabilities the INT station shares port 1's opcode field and the low
six immediate bits with port 0. Each free row captures a packet and its
address preparation bit on every edge. The first free row takes slot 1 when
it targets INT. All other free rows take slot 2. When slot 2 is alone it
also takes the first free row. Accepted slots have space and distinct rows.
Only acceptance makes a row valid, and occupied rows hold through stalls and
flushes. Port 0's other fields still write on dispatch.

Stations with `PREPARE_ISSUE_CONTROLS=0` read port 1's payload from a
separate distributed-RAM copy.
INT_RS splits port 0's RAM fields into groups of four entries that follow the
two-level issue select. The valid bits gate every read, so stale payload
behind a free entry is never used.

### Branch payload side RAM (INT_RS)

The per-entry payload carries no 64-bit branch words. Dispatch reuses the
immediate for values ID precomputes from the PC: a conditional branch's
target, AUIPC's `pc + imm`, a fetch-fault pseudo-op's xtval, and JALR's link
address (JALR's 12-bit offset travels in `jalr_imm`). The remaining three
words, `pc`, `link_addr`, and `predicted_target`, live in a 32-row side RAM
indexed by ROB tag (`TAG_INDEXED_BRANCH_PAYLOAD`). Both dispatch slots write
their rows at their own ROB tags, and port 0 reads the row for the tag in its
stage-2 register. Only early misprediction recovery (the redirect and BTB
update) and branch resolution's JALR target check use them; a conditional
branch checks its predicted target with the one-bit `predicted_target_ok`
that ID computes. Port 1 and the other stations drive the three fields to
zero.

The side RAM relies on one rule: dispatch never reuses a ROB tag that is still
live in the station, as a resident entry or in stage 2. It holds because an
instruction cannot commit, and so free its tag, until it has executed, which
happens as it leaves stage 2; a flush that frees the tag earlier clears the
entry or stage-2 packet on the same edge. A row is therefore read only by the
packet whose dispatch wrote it. The standalone formal target assumes the
rule, and the wrapper formal target, which contains the real ROB, asserts it.

## Pre-issue look-ahead

In the cycle an entry is selected for stage 2, each station outputs its ROB
tag and `needs_lq` bit (`o_pre_issue_rob_tag`, `o_pre_issue_needs_lq`), a
cycle before the earliest transfer. Only MEM_RS uses these outputs. If
stage 2 stalls, the wrapper repeats the staged load's tag on each hold
edge. The [load queue](../load_queue/README.md) can then use its registered
match in the cycle MEM_RS transfers the address. Under data translation
the wrapper substitutes the data MMU's look-ahead tag.

With `PREISSUE_VALID_COFACTOR`, a one-bit register per entry keeps the load
class alongside the payload RAM. A one-hot mask of the first ready entry
reads those bits directly for `o_pre_issue_needs_lq`, in parallel with the
payload address encoder. Both dispatch ports update the copies on the same
edge and with the same priority as the payload RAM; issue and address-update
cycles are unchanged.

With early load wakeup, MEM_RS's winner depends on which registered CDB lanes
and early-load token are valid, and those arrive late. MEM_RS
(`PREISSUE_VALID_COFACTOR`, `PREISSUE_RAW_WAKEUP`, `PREISSUE_READY_EXPORT`)
therefore exports a ready vector for each of the eight combinations on
`o_pre_issue_ready`, plus its entry tags on `o_pre_issue_entry_tags`, and
`o_pre_issue_sel` names the actual combination. The LQ compares its own tags
against the entry tags, finds each candidate's match from its ready vector,
and registers the match chosen by `o_pre_issue_sel`. With both lanes valid
the token changes nothing, so candidates 3 and 7 share a vector.

## Flushes

A partial flush (`i_flush_en`, `i_flush_tag`) invalidates every entry whose
ROB tag is younger than `i_flush_tag`, measured from `i_rob_head_tag`; older
entries survive. A full flush (`i_flush_all`) empties the station. Both
stage-2 registers follow the same rules.

`o_issue.valid` is not masked by a flush in the same cycle, so the packet in
stage 2 is presented in the flush cycle even when the flush kills it; a
packet the flush spares transfers as usual. Consumers must ignore a killed
packet, and the current ones do: the LQ and SQ match it by ROB tag against
entries the same edge removes, CDB results for flushed tags are discarded,
and the data MMU applies the flush-age check itself.

## Diagnostics

Every instance answers a ROB-tag query (`i_head_query_tag`) with whether it
holds that tag, whether that entry is ready, and whether the tag is in a
stage-2 register. The wrapper queries with the ROB head tag and feeds INT_RS's
answers to the [performance counters](../../cpu_ooo/perf/README.md), which
split `head_wait_int` into operand wait, ready but not issued, in stage 2, and
past the station. `o_perf_two_ready_one_issued` flags cycles where port 0
issued while another entry was also ready; the wrapper exports it for MEM_RS.

## Parameters

| Parameter | Default | Wrapper setting | Effect |
|-----------|---------|-----------------|--------|
| `DEPTH` | 8 | Per instance (table above) | Number of entries |
| `PREPARE_ISSUE_CONTROLS` | 0 | 1 on INT, MUL | Compute issue controls, count and full flags from prepared outcomes; use prefix eligibility, arithmetic selection and per-entry shift values for port 1 |
| `HAS_SRC3` | 1 | 1 on FP, 0 elsewhere | Third source operand, for FMA |
| `DUAL_ISSUE` | 0 | 1 on INT | Second issue port |
| `B2B_REGISTER_ADMISSION` | 0 | 1 on INT/MEM/MUL | Qualify producer validity at its register edge; external consumers use admitted lane copies |
| `ONEHOT_INDEX_ISSUE` | 0 | 1 on MEM | Produce a one-hot lowest-index ready winner for issue and pre-issue candidates; requires the generic single-issue selector |
| `ISSUE2_WINDOW` | 0 (all entries) | `INT_RS_DEPTH` on INT | Port 1 considers only entries below this index; `AGE_BRANCH_SCHED=1` requires full-depth `ISSUE2_WINDOW == DEPTH` (or `0`) |
| `AGE_BRANCH_SCHED` | 0 | 1 on INT | Oldest-first, branch-first dual-issue scheduling via a lower-triangular age matrix (`age_tri`) and `rs_age_branch_selector`; requires `DUAL_ISSUE=1`, `ONEHOT_INDEX_ISSUE=0`, and full-depth `ISSUE2_WINDOW` |
| `B2B_PORT1` | 0 | `INT_B2B_WAKEUP` on INT | Allow port 1 to wake and capture operands and variable shift amounts from both back-to-back ALU lanes; requires `DUAL_ISSUE=1` and `B2B_WAKEUP=1` |
| `LANE1_ISSUE_BYPASS` | 1 | Default everywhere | CDB lane 1 feeds the same-cycle issue bypass; off, a lane-1 result wakes consumers a cycle later |
| `DISPATCH_CDB_2_VIEW` | 0 | `CL_PRODUCT_WAKEUP && EARLY_LOAD_WAKEUP` on INT | Dispatch compares its sources with `i_dispatch_cdb_2_valid` and `i_dispatch_cdb_2_tag` instead of `i_cdb_2`, so an early completion on lane 1 is neither matched nor deferred at dispatch |
| `TAG_INDEXED_BRANCH_PAYLOAD` | 0 | 1 on INT | Branch side RAM; off, port 0 drives `pc`, `link_addr`, and `predicted_target` to zero |
| `FWD_WAKE` | 0 | 1 on FP | Forward wake from the FP pipeline (above) |
| `FP_ENGINE_GATE` | 0 | 1 on FP | The divide gate's class is every non-pipelined FP operation |
| `B2B_WAKEUP` | 0 | 1 on INT, MEM and MUL (`INT_B2B_WAKEUP`, `MEM_B2B_WAKEUP`, `MUL_B2B_WAKEUP`) | [Back-to-back wakeup](#back-to-back-wakeup) from INT_RS's two stage-2 registers; INT_RS's own lanes require `PREPARE_ISSUE_CONTROLS`, `CAPTURE_PRIMARY_EFFECTIVE_OPERANDS`, `DUAL_ISSUE` and `TRACK_INT_WRITEBACK_HINT`; both forms require `HAS_SRC3` and `FWD_WAKE` off |
| `B2B_EXTERNAL_LANES` | 0 | 1 on MEM and MUL | With `B2B_WAKEUP`, read the lanes from `i_b2b_lane_valid` and `i_b2b_lane_tag` instead of this station's stage-2 registers; requires `DUAL_ISSUE` off |
| `B2B_LANE_EXPORTS` | 0 | One per MEM or MUL station using INT's lanes (2 by default) | Register copies of both lanes on `o_b2b_lane_valid` and `o_b2b_lane_tag` |
| `DIVIDE_ISSUE_GATE` | 0 | 1 on MUL, FP | A divide entry is not ready while `i_divider_busy` is high or stage 2 holds a divide; `stage2_op` loads only on issue, for `int_muldiv_shim`; requires `DUAL_ISSUE=0` |
| `TRACK_INT_WRITEBACK_HINT` | 0 | 1 on INT | Drives `o_issue_writes_cdb_hint`, set for every op except conditional branches; `int_alu_shim` raises a completion only when it is set |
| `ALLOC_INDEXED_REPAIR` | 0 | 1 on INT, MUL, MEM | Done repair by allocation instead of tag match |
| `DISPATCH_REPAIR_BYPASS` | 1 | 0 on INT, MUL, MEM | Tag-matched repair applies as the entry is written |
| `ISSUE_REPAIR_BYPASS` | 1 | 0 everywhere | Tag-matched repair satisfies the ready check at issue |
| `PREISSUE_VALID_COFACTOR` | 0 | `EARLY_LOAD_WAKEUP` on MEM | One look-ahead winner per combination of CDB lane valids |
| `PREISSUE_RAW_WAKEUP` | 0 | 1 on MEM | Eight look-ahead candidates (lane valids and the early-load token) instead of four |
| `PREISSUE_READY_EXPORT` | 0 | `EARLY_LOAD_WAKEUP` on MEM | Export the candidate ready vectors and entry tags to the LQ |
| `TRACK_FP_STORE` | 0 | `MEM_RS_FP_STORE_SCOPE` on MEM | Record which entries hold FP stores and drive `o_has_fp_store`; off, the output is 0 and nothing is stored |
| `DISPATCH_STATUS_RESERVE` | 0 | Default everywhere | 0 or 1 uses exact next occupancy. At least 2 reserves that many rows against the previous count |
| `FORMAL_STANDALONE_ENV` | 1 | 0 everywhere | Formal only. 1 (standalone target): assume the dispatch rules and the side-RAM tag rule, and enable covers. 0 (wrapper target): assert the tag rule against the real ROB instead |

These parameters change how the logic is built for timing, not what the
station does:

| Parameter | Default | Wrapper setting | Effect |
|-----------|---------|-----------------|--------|
| `TRUST_DISPATCH_VALID` | 0 | 1 on INT, MUL, MEM | Skip the local room check; dispatch valids already include it (simulation asserts the two agree) |
| `SPECULATIVE_DATA_WRITES` | 0 | 1 on INT, MUL, MEM | Write tags and values into the target free entry before dispatch is confirmed; only `rs_valid` commits the entry |
| `BROADCAST_FREE_SOURCE_VALUES` | 0 | 1 on INT, MEM | Write slot 1's source values into every free entry and slot 2's into its target; requires speculative writes |
| `ISSUE_CDB_TAG_SHADOW` | 0 | 1 on INT | A second src1/src2 tag bank used only by the same-cycle bypass; equal to the main tags for every valid entry |
| `ISSUE_CDB_META_ANCHORS` | 0 | 1 on INT and MUL | The issue compares use separate valid and tag inputs (`i_issue_cdb_*`). Both stations can merge early load tags into the registered lanes. INT can also wake on an early multiply product |
| `ISSUE_CDB_TAG_BANKS` | 1 | Up to 4 on INT, limited by `INT_RS_DEPTH` | With `ISSUE_CDB_META_ANCHORS`, entry e's issue compares read copy `e * ISSUE_CDB_TAG_BANKS / DEPTH` of the issue tags (`i_issue_cdb_tag_bank`, `i_issue_cdb_2_tag_bank`), so each copy serves one contiguous group of entries, an equal share when `ISSUE_CDB_TAG_BANKS` divides `DEPTH`; each `i_issue_cdb_tag_bank` copy must equal `i_issue_cdb_tag` and each `i_issue_cdb_2_tag_bank` copy `i_issue_cdb_2_tag` (simulation asserts both). 1 uses the single tags |
| `CAPTURE_PRIMARY_EFFECTIVE_OPERANDS` | 0 | 1 on INT and, with RVY, MUL | Port 0 registers final src1/src2 values at issue instead of muxing CDB values after stage 2; requires `HAS_SRC3=0` |
| `BRANCH_PREDICATE_TAG_ANCHOR` | 0 | 1 on INT | A copy of the stage-2 ROB tag drives `o_branch_predicate_tag` for branch resolution's checkpoint and age compares; off, the output is the stage-2 tag |

## Verification

- `rs_mem_onehot` checks the eight-entry MEM configuration with
  `ONEHOT_INDEX_ISSUE=1`: an unbounded check proves the masked ready vector is
  one-hot and matches the lowest-index ready entry, and separate tasks check
  every raw-wakeup candidate, exported winner, selected ready vector, held
  stage-2 payload and captured early-lane word. The existing station targets
  remain enabled.

- The `reservation_station` cocotb bench builds an eight-entry station with
  dual issue, indexed repair, speculative and broadcast writes, the tag
  shadow, and the branch side RAM, and covers dispatch, deferred delivery,
  repair, wakeup, issue, stalls, flushes, and tag reuse. Random flushes
  check the surviving issue packets against the model. The capacity case
  exercises port 1 alone and both ports together. The bench leaves
  `TRUST_DISPATCH_VALID` and `ISSUE_CDB_META_ANCHORS` off.
- The `rs_mem_broadcast` formal target compares two copies of the eight-entry
  MEM station with free-entry operand broadcasts enabled and disabled. The
  operands of every occupied row and every staged packet agree, including
  while the functional unit stalls. The load queue's ready vectors, entry
  tags, candidate tags and selector agree on every cycle. Covers follow a
  surplus dispatch write to a free row through allocation and issue, flushes
  and dual dispatch.
- The `rs_mem_progress` formal target follows any row of the MEM station
  whose operands are both resident. With the admission guard, lanes, CDB,
  issue port and flushes free, the row is selected into the issue stage after
  at most 38 selections of other rows: 31 later instructions fit in the ROB
  beside it, which `rob_occupancy` proves, and seven other rows can be
  resident. If the issue port also blocks for at most four consecutive waiting
  cycles, the row is selected within 195 cycles. A partial flush that spares
  the row restarts both counts, and neither covers the time in the issue
  stage. Without a limit on the ROB or the port, the target also checks
  `o_has_fp_store` against the resident FP stores by ROB tag, and that a
  dispatched operation is selected at most once and then accepted at most once,
  under its own tag. `rs_mem_cooldown` proves the same bounds for a ready FP
  store in the wrapper, with the real guard and lanes at either reopening delay.
- `rs_int_equiv` compares every output and all stored state with the frozen
  original INT station at 16 rows, four banks and two exports, with an
  eight-entry second-port window, age scheduling disabled and `B2B_PORT1=0`.
  The core enables both and uses the full 16-entry window.
  The opcode/hint and lane-valid relations are assertions proved from reset,
  with no issue delay or validity masking of idle output payloads. Its covers
  include lane consumers, stalls, deferred delivery, both flush kinds, full
  windows and row reuse. See the formal guide for the reset and dispatch contract.
- `rs_age_branch_selector` (formal) compositionally proves strict transitivity
  of `age_tri` from reset across 0/1/2-wide allocations, issues, and flushes,
  and proves unbounded equivalence of `rs_age_branch_selector` (`USE_POP1=1`,
  `FAST_VALID=1`, `B2B_PORT1=0/1`, `PRE_SPLIT=0/1`) against a golden reference
  at up to 16 entries. Selector equivalence assumes transitivity on port 0's
  ready rows and, with `B2B_PORT1=0`, that port 1's ready rows are a subset of
  port 0's. Covers reach branch preemption, oldest-first ordering, 2-wide
  allocation order and partial-flush preservation. The `rs_age_branch_b2b`
  cocotb bench exercises the same four behaviors and port-1 back-to-back wakeup
  (both lanes, both sources, and variable/immediate shifts) on the 16-entry
  INT_RS configuration. With all 16 rows full it forwards to a branch and a
  shift, holds the shift, and then cuts, resets or drains while CDB results
  arrive for the older rows.
  Both issue ports also capture ALU forwards from both lanes and both CDB
  lanes on one edge, each source in each operand position.
  The last two rows also combine a saved lane-1 value with indexed
  repair across ROB tag wrap. The bench checks both issued operands
  on each port and the held shift amount on port 1.
- `rs_b2b_wakeup` (formal) builds INT_RS with back-to-back wakeup and the two
  ALU shims that compute its forwarded results, with four entries for the
  bounded checks (`bmc`, `bmc_age_p1`) and eight for the covers (`cover`,
  `cover_age_p1`). It checks the lane copies, the
  exported ones included, that a source a lane wakes matches no other lane or
  CDB lane, that port 1 issues no entry on a lane when `B2B_PORT1=0` or captures
  the woken lane result on both sources when `B2B_PORT1=1`, that each port-0
  issue captures the woken ALU result,
  and that a producer whose result a consumer took stays in its stage-2
  register, with the packet its ALU read, until the unit takes it or a flush
  removes it, so the unit takes the same result. Covers reach port-0 and port-1
  issues on each lane, a capture from a held producer, and three dependent
  operations issued in consecutive cycles. Its `mem_*` and `mul_*` tasks build
  MEM_RS and MUL_RS with the lanes, words, and early-wakeup admission on free
  inputs, and check the same
  one-wakeup rule and that an entry issued on a lane presents that lane's
  word.
  The `tomasulo_b2b_wakeup` bench checks the issue cycles in the wrapper (see
  the [wrapper README](../tomasulo_wrapper/README.md)).
- `rs_issue2_selector` (cocotb and formal) checks port 1's selector against a
  serial reference. The `rs_issue2_shamt` bench checks the shift amount and
  primary opcode selection through stalls, row reuse, and full flushes.
- The `reservation_station` formal target checks the module defaults and the
  INT configuration; the `tomasulo_wrapper` target checks the 16-entry INT
  station against the real allocator. `rs_divide_gate` checks the MUL and FP
  gates against a busy engine. The FP check uses the actual opcode RAM, and
  `fp_engine_op_class` proves that FP_RS's engine-gate opcode list and
  `fp_shim`'s pipelined opcode list agree for every opcode.
  Smaller targets check the restructured select, repair, and look-ahead
  logic against plain references.
- `rs_stage2_payload_equiv` proves, without a bound and for each station's
  configuration, that a valid stage-2 or stage-2b packet's payload equals a
  copy loaded only on issue. `rs_payload_twin` checks two wrappers whose idle
  stage-2 payloads differ freely for a few cycles after reset; the formal
  guide gives its scope.
- `rs_issue_tag_banks` (formal) proves that INT_RS with four issue-tag
  copies, each driven by its lane's tag, has the same outputs and next state
  as INT_RS with the single tags, for any state and input, in the portable
  and the Xilinx-primitive builds. Both use an eight-entry second-port
  window with age scheduling and back-to-back wakeup disabled. The core enables
  both and uses the full 16-entry window. The `tomasulo_wrapper` target asserts
  that the wrapper's copies equal the tags, and `rs_issue_tag_copies` proves by
  induction that each copy equals its tag after one clock edge, from any
  initial state.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
