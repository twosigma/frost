# FROST CPU

The FROST CPU is an RV64 core with an in-order front end that fetches,
predicts, and decodes up to two instructions per cycle, and a Tomasulo back end
that renames them in order, executes them out of order, and retires them in
program order. `cpu_ooo/cpu_ooo.sv` is the top level. The sections below
describe the front end, instruction address translation, Debug Mode, and the
glue in `cpu_ooo`; renaming, the reservation stations, the load and store
queues, and commit are in the [back-end README](tomasulo/README.md).

The [CPU and system architecture diagram](../../../../docs/diagrams/frost-architecture.svg)
shows the front end, Sv39 translation, the memory interfaces, and in-order
commit. The [back-end diagram](../../../../docs/diagrams/tomasulo-backend.svg)
expands renaming, execution, result broadcast, and load/store ordering.

## Directory contents

| Path | Contents |
|------|----------|
| [`cpu_ooo/`](cpu_ooo/) | `cpu_ooo.sv` and its glue submodules |
| [`tomasulo/`](tomasulo/README.md) | Back end: dispatch, rename tables, reservation stations, load and store queues, ROB |
| `if_stage/` | Fetch PC control, branch prediction, instruction alignment |
| `pd_stage/` | Slot-1 instruction from the native word or its predecoded RVC expansion, early source fields, the PD branch redirect |
| `id_stage/` | Decode for both slots |
| `mmu/` | Instruction MMU (16-entry ITLB), data MMU (16-entry DTLB), 2,048-entry second-level TLB with a 32-entry superpage side array, shared page-table walker |
| `misaligned/` | Misaligned-access engine (`ma_engine`) and its checks (`ma_pkg`) |
| `csr/` | CSR file; CSR instructions execute at commit |
| `control/trap_unit.sv` | Traps, delegation, interrupts, Debug Mode entry, and the no-CSR take that starts the misaligned-access engine |
| `ex_stage/` | ALU, multiplier and divider, FPU, branch unit |
| `wb_stage/` | Register file module used for the INT and FP files |
| `vector/` | Vector unit control, legality, register file, execution units, VMT, and VMU (see [Vector state](#vector-state)) |
| `riscv_pkg.sv` | Shared parameters, types, and predecode functions |

`cpu_ooo/cpu_ooo.f` is the authoritative CPU source list.

## Inside cpu_ooo

`cpu_ooo.sv` instantiates the IF, PD, and ID stages, `dispatch`,
`tomasulo_wrapper` (the back end), `csr_file`, two IMSIC interrupt files,
`trap_unit`, the page-table
walker (`mmu/ptw`), and these glue submodules from [`cpu_ooo/`](cpu_ooo/):

| Submodule | Directory | Role |
|-----------|-----------|------|
| `ooo_pipeline_control` | `pipeline_control/` | Front-end stalls, CSR and control-flow serialization, unresolved-branch tracking, post-flush holdoff, the registered trap and xRET redirect, prediction disable |
| `frontend_validity_tracker` | `frontend_control/` | Marks which IF/PD/ID packets are real instructions and classifies unpredicted control flow ([README](cpu_ooo/frontend_control/README.md)) |
| `decoded_bundle_queue` | `frontend_control/` | Queue of decoded two-instruction bundles between ID and dispatch, four deep by default ([README](cpu_ooo/frontend_control/README.md)) |
| `ooo_register_files` | `register_files/` | INT and FP architectural register files, two write ports each for two-wide commit, and a bypass that forwards a same-cycle commit to dispatch; with `EXTRA_READ_PORT` (set when `MISALIGNED_HW` or `VECTOR` is enabled), one more read port on each file for the misaligned-access engine and head-executed vector memory base reads |
| `commit_actions` | `commit/` | Register writes at commit, the delayed CSR writeback, the misaligned-access engine's load result on port 0, the retire valid, and the instret increment |
| `branch_resolution` | `branch_recovery/` | Resolves conditional branches and JALRs from INT_RS with `branch_jump_unit` and reports them to the ROB, ignoring a branch whose checkpoint was reused. A JAL resolves when the ROB allocates it |
| `early_misprediction_recovery` | `branch_recovery/` | Redirects fetch and restores the RAT one cycle after a checkpointed conditional branch or enabled JALR resolves as mispredicted. A staged mispredicted JAL can also launch recovery while behind the ROB head. |
| `misprediction_flush_controller` | `branch_recovery/` | Commit-time mispredictions, full and partial flush priority, checkpoint restore and free. Fetch samples the combined flush on the same edge as the individual recovery pulses |
| `tage_history` | `branch_recovery/` | Path and direction history recovery, conditional-branch and JALR lookup snapshots, JAL history snapshots when `EarlyJalRecovery` is set, and training at commit |
| `ex_comb_synthesizer` | `recovery/` | Builds IF's redirect, BTB-update, and RAS-restore bus from early recovery, commit-time recovery, and correct-branch commits, in that priority |
| `data_mem_request_router` | `memory_if/` | Data-port arbitration (SQ writes, then AMO writes, then LQ reads), staged device reads, tagged completion for the cached tier; see the [data-tier bus rules](../../README.md#data-tier-bus-contract) |
| `perf_counter_aggregator` | `perf/` | Top-level and cache profiling counters and the counter read mux, present only with `PERF_COUNTERS=1` ([counter reference](cpu_ooo/perf/README.md)) |

The tagged cached reads and stores connect directly to `coherent_hart_cache`
in `frost_hart.sv`. In `data_mem_request_router`, committed store-queue writes
(`i_sq_mem_write_en`) take priority over a parked load (`test_disjoint_writes_over_parked_read`
drives 2,048 back-to-back standalone writes before releasing). In `cpu_ooo`, for
live loads still in the ROB and for head-serialized Device reads (which launch
only at the ROB head and wait for `i_sq_committed_empty` and
`device_accept_armed_q`), the store queue holds only finite already-committed
stores, so once they drain—and while a blocked load occupies the 32-entry ROB
head—no new committed stores can enter ahead of it. However, that ROB-head
argument does not bound a parked cached load whose cached slot is marked
`cs_drop` by an early partial branch recovery (`i_flush_en`): the router's
held-request bit (`lq_mem_request_valid`) clears only on acceptance or a full
flush (`i_flush_all`), whereas early partial recovery drops the speculative
load from the ROB (while suppressing duplicate commit-time recovery for that
branch) so the load can no longer reach the ROB head or prevent committed SQ
writes from replenishing ahead of a held router entry. (In `cpu_ooo`,
`cached_write_busy` and `i_mem_bus_busy` avoid parking ordinary cached reads at
the router, leaving Device reads as the live parked class, while the router-level
`cs_drop` partial-flush state remains outside the ROB-head bound.)
`cached_tier_adapter` (`cpu_ooo/memory_if/`)
has no live hardware instantiation because `frost_hart` connects directly to
`coherent_hart_cache`, so its low-index group priority over sparse openings
(`test_sparse_openings_recycle_low_group`) applies to component-bench traffic
only.

`cpu_ooo.sv` itself keeps the logic that ties these blocks together:

- the decoded-queue hookup, including the register copy of the head bundle's
  control fields that dispatch reads;
- a per-ROB-entry table of each branch's predict-time bimodal index, and
  bimodal training at commit;
- the `tage_history` hookup: the branches PD hands to ID, the registered
  dispatch allocations, the commit taps, and a simulation check that each
  committing branch trains from the entry PD saved for it;
- branch checkpoint bookkeeping: which branch holds each checkpoint, and
  freeing the checkpoints of flushed branches;
- the registered write enables and addresses for the register-file bypass;
- commit and trap glue: the commit hold while a trap or xRET waits, the
  vector unit's commit hold, which does not hold the device access under the
  interrupt shield, the interrupt shields that stop an interrupt from
  re-executing an AMO or device read that has already started, the hold that
  gives an armed interrupt priority over a new atomic or device access,
  the quiet window around
  [translation-changing CSR writes](#csr-writes), and the interrupt resume PC
  (reset loads the boot address, and trap entry and xRET preset their target
  because a halt or interrupt can precede the first retirement there).
- the page-table walker arbitration (`walk_request_select.sv` arbitrates
  the instruction and data MMUs, and the top-level mux adds the
  misaligned-access engine and vector head translator).
- the Debug Mode single-step engine and the status bits the debug module
  reads;
- a reset-done counter, and the `dbg_*` signals that cocotb tests read.

## Front end

### Pipeline

IF is decoupled around a 16-halfword, 8-window parcel queue (`fetch_parcel_queue`)
with zero-cycle empty and partial bypass. It runs in three loosely coupled parts:

- **Fetch (`F0`)**: `fetch_pc_decoupled` drives the live fetch PC (`o_pc`) ahead
  of decode while instruction memory, `immu`, the two-bank fast BTB
  (`fetch_btb_2w`), the four-bank bimodal direction predictor (`fetch_dir_4b`),
  `backing_btb`, `tage_predictor`, and `ittage_predictor` look up the 64-bit
  window `{W+1, W}` in parallel. The instruction MMU takes `o_immu_pc`,
  a separate register with the same boot address, next PC and update enable.
  The predictor keeps its own register for the word address.
  A taken fast-BTB hit steers `o_pc` to the
  predicted target immediately on the launching edge (or steps to `W+2` first
  for a 32-bit branch spanning out of the upper halfword of `W+1`).
  Sequential fetch normally realigns at the last word of a 32-byte fetch
  line, supplying only `W` and stepping four bytes. Selected control-flow
  entries retain a complete first line to preserve useful instruction pairs.
  When two executable words map to different memory tiers, each provider
  supplies its own word. Even at a protected entry, F0 skips prediction
  and consumes only `W` from this window. It steps four bytes so the other
  provider then serves `W+1` as its leading word. The usual halfword carry
  joins a split instruction.
  The source PC's bare PMA class supplies a grouping hint, including under
  translation: in the uncached class, predicted returns keep a complete first
  line and other predicted branches, jumps, and calls keep a complete first line
  on a stable path without conditional fall-through recovery; in the cached
  class, jumps, calls, and conditional branches keep a complete first line
  unless a strongly-taken word-aligned conditional branch fires while recent
  multi-cycle fetch waits are active (back-end stalls clear the wait detector
  and hold a short cooldown), and predicted returns use the calling path's
  recovery state while also keeping complete windows for well-predicted
  returns when no fetch waits are active. EX and PD redirects other than pure
  calls retain a complete first line, as do cached EX call redirects to
  halfword-aligned targets and bare-mode cross-tier uncached-to-cached PD call
  redirects. Reset, traps, instruction fences, and non-retargeting flushes allow
  immediate realignment.
  This speculative hint neither selects the physical provider nor certifies
  response bytes or virtual/physical pairing.
  A collapsed transfer that changes a boundary request from short to complete
  pulses `o_fetch_cached_retarget`, including a same-PC target, so the provider
  reloads its word-1 requirement. In strict uncached mode with
  `CACHE_NORMAL_MEMORY=0`, that pulse also invalidates the uncached slots.
- **Validate (`F1`)**: When the 64-bit window arrives with its predecode
  sideband, F1 compares the provider's registered served-word tag against the
  launched request (`f1_req_q.pc`), walks the four halfwords' instruction
  boundaries (carrying a spanning 32-bit instruction across sequential windows),
  validates any F0 fast-BTB prediction against real instruction boundaries,
  size, control-flow opcode class, and fetch faults, and pushes 1 to 4 packed
  halfword parcels plus one window metadata entry into `fetch_parcel_queue`. A
  served-word mismatch, an uncertified complete boundary response (lacking
  both `i_instr_word1_ready` and `i_instr_fault0`), or a false fast-BTB hit
  triggers an F1 resteer (or rejects a collapsed-lead response and launches F0
  so the provider reloads word 1).
  A short line-end window pushes only the one or two halfwords remaining in
  `W`, carries an incomplete instruction from its upper halfword, and vetoes
  predictions that need `W+1` through the registered `btb_veto` qualifier.
  A non-spanning prediction may retain the complete window when the matching
  response certifies word 1. That effective width controls parcel count, carry,
  sequential recovery and drain availability together. An F0 span-fault veto
  suppresses the speculative RAS operation. A fault returned on a launched
  spanning tail cancels the prediction and restores its RAS checkpoint.
  The prepared queue drain uses the same effective width, including
  certified expansion, so it cannot emit or pop unavailable parcels.
- **Drain**: Drain views the head four parcels of `fetch_parcel_queue` (bypassing
  directly from F1 with zero added cycles when the queue is empty or holds fewer
  than four halfwords), aligns and pairs slot 1 and slot 2 across window
  boundaries, assembles 32-bit instructions that span words or windows, expands
  slot 2 from the predecode sideband, computes PD's split target candidates, and
  advances the queue by 1 to 4 halfwords when PD accepts the bundle.

The parcel banks retain the four-bank payload ring and registered row addresses.
A four-entry logical head register holds only raw compression, fault, pairing,
and end-of-window controls; refills beyond that head read each bank's next row.
Every unused head-control entry is masked by occupancy. Compression comes from
the raw halfword, including faulted arrivals, rather than its predecode sideband.

A 16-bit thermometer and four low-count one-hot flags describe parcel occupancy.
Each bank has its own occupancy and write permission. IF computes the available
instruction lengths in parallel with jump validation and target move detection.
Jump validation tests JAL x0, C.J and C.JR ra alongside a full JALR x0, 0(ra)
match. The latter needs a following halfword with every bit zero.
For the second slot, IF checks available bytes, hold and flush for each
arrival case before applying the two pairing permissions. The backing
hit applies those permissions separately after its region check.
The first instruction's length selects the possible second start. Pairing
permission and the available lengths then determine separate one-hot drains
for no arrival and an arriving window. The two registered F1 arrival shapes
index completed updates. The arrival drain selects both updates together
with the head controls and read position. A final selection chooses no
arrival, an untaken arrival, or a taken arrival.
Metadata keeps its two-bank RAM, address mirrors, and bypasses. Parcel backpressure
uses the occupancy after draining, while metadata backpressure includes the
arrival before retirement. Empty and partial bypass still add no fetch cycle.

PD resets or clears packet validity (`inject_nop`) at the register. Its payload
loads on an unstalled edge and otherwise holds. In both slots ID substitutes
a NOP for bubbles and fetch faults, including a refusal by the program
counter capability (PCC). A fetch fault keeps `is_real`, its PC
and its fault qualifiers, so dispatch selects the fault operation without
letting the fetched bytes set the ROB's AMO interrupt shield.

Fetch providers expand compressed instructions as part of predecode (see
[Instruction fetch providers](#instruction-fetch-providers)). IF builds slot 2
from the RV64C expansion, PD does the same for slot 1 and extracts source
registers early, and ID decodes both slots. Decoded bundles wait in the
[decoded bundle queue](cpu_ooo/frontend_control/README.md) until dispatch
renames them. While `mstatus.FS` is Off, ID decodes every F/D instruction as
illegal, so it reaches dispatch as an illegal-instruction marker and never
touches memory or FP state; the [CSR-write flush](#csr-writes) keeps that
decode in step with FS.

Reset loads `o_pc` with the boot address at the flop and clears the parcel queue.
`fetch_pc_decoupled` picks the next fetch PC in this priority: trap or xRET,
FENCE-class flush (FENCE.I, SFENCE.VMA, or a
[translation-changing CSR write](#csr-writes)), misprediction recovery, unstalled
PD redirect, F1 validation resteer (served-word tag mismatch or false fast-BTB
hit), hold when neither an F0 launch nor a collapsed-lead accept fires,
spanning-branch BTB target completion, F0 or collapsed-lead fast-BTB taken
prediction, then the sequential next window: the current word address plus
eight bytes, or plus four bytes for a short line-end window when the entry
policy allows realignment or the words use different ports. F1's sequential
resteer advances by the width it actually consumed,
including certified complete predicted windows. The sequential direction
index uses that same increment; predicted history and RAS events retain their
existing transfer and recovery owners.

Beside `o_pc` the controller registers `o_pc_page_cross`, set when the PC is
the last word of its 4 KiB page, so word 1 lies on the next page. Each arm
supplies the bit with its target: the fast BTB tests its stored target bits
or the RAS top, F1 resteer tests the request PC without the adder, and the
sequential arm reaches a page's last word only from the word at offset
`0xff4`. Reset loads the boot address's bit. The IMMU reads it in place of a test of the
PC's offset bits for word 1's page, its faults and the split hint.

The IMMU uses PC bit 12 to select the registered first-word fault and
port-change bits for F0 while it compares the full page tags. If both
pages share that bit, a saved hit requires the primary verdicts to agree
for the live window. Bare mode uses the live PMA check. F0 computes the
sequential PC, both even predictor indices
and the required window width before the tag match. A matching translation
enables launch and request capture. A provider cannot publish an unresolved
pair. A stalled entry uses the tag-qualified port change to release protection,
and a collapsed response uses the width captured on the stall.

The PC's span and prediction qualifiers omit the served-word comparison from
span cancellation. When that comparison fails on a valid F1 response, the
higher-priority resteer selects the PC instead. Request capture and RAS updates
retain the complete cancellation condition. This keeps the same state updates
and fetch cycles while computing the lower-priority PC arms independently.

### Branch prediction

| Structure | Size | Predicts | Trained by |
|-----------|------|----------|------------|
| Fast BTB (`fetch_btb_2w`) | 256 entries by default, direct-mapped in two 128-entry even/odd word banks, 2-bit counters; 512 entries as a [build option](#fast-btb-size); paired with a 512-entry (2 x 256) 6-bit-tagged F0 global-history direction override table | First taken branch, JAL, or JALR across both adjacent words `W` and `W+1` of a 64-bit fetch window; typed as a call, return, or swap | Fast BTB: mispredicted conditional branches, JALs, and JALRs; correctly predicted conditional branches at commit (registered one cycle); weak-install at commit for returns and eligible direct jumps (`JAL`/`C.J`) when `ColdReturnRedirect` is set. F0 GHR override table: allocated weakly on TAGE-qualified PD direction redirects and updated on matching PD-accepted conditional branches |
| Backing BTB (`backing_btb`) | 1024 entries, two-way set-associative | Target of a JAL or JALR in any of the window's four halfwords that the fast BTB did not predict taken, through a PD redirect | Mispredicted JALs and JALRs at recovery. Each live qualifying backing hit in PD requests a refresh of replacement state |
| Return address stack (`return_address_stack`) | 16 entries (`RasDepth`) | Target of a fast-BTB hit typed as a return (`jalr x0, 0(ra)`, `c.jr ra`) or coroutine swap (`jalr t0, 0(ra)`), and of a backing BTB redirect for one. With `ColdReturnRedirect` set, the default, also of one that neither BTB predicts | Speculative F0 calls/returns (registered one cycle); restored uniformly from EX recovery, unstalled PD redirects, or F1 resteers/span-tail faults |
| Bimodal direction predictor (`fetch_dir_4b`) | 1024 2-bit counters in four halfword banks | Direction of slot-1 conditional branches without a taken BTB prediction or a tagged match, and of slot-2 ones with `Slot2BimodalFallback` set (looked up for all four halfwords in F0 and carried with each parcel) | Each conditional branch at commit |
| Tagged direction predictor (`tage_predictor`) | Four tables of 1024 entries, hashed with 6, 18, 54 and 128 bits of direction history; 10-bit tags, 3-bit counters, 2-bit usefulness | Direction of conditional branches in either slot whose lookup matches a tag, either way (captured per window in F1 and carried in parcel-queue metadata) | Each conditional branch whose saved lookup covered its word, at commit using the saved indices |
| Indirect target predictor (`ittage_predictor`) | Three tables of 256 entries, hashed with 8, 24 and 64 bits of path history; 11-bit tags, 2-bit confidence | Target of a non-return JALR in either slot, with a PD redirect on a hit unless a taken fast-BTB prediction matches the full indirect target | Each non-return JALR whose saved lookup covered its word, at commit using the saved indices |

A return is predicted like any BTB hit, from the lookup at its fetch window, but
its entry is typed, so its target is the top of the return address stack
while the stack holds an entry (the BTB target, the return's last target,
otherwise). Any other JALR, such as an indirect call through a function
pointer or a `switch` jump table, predicts the target it had when it last
trained the BTB, unless the indirect target predictor has an entry for it
(see below). A JALR always takes its computed target. A missing or wrong
prediction can start checkpoint recovery one cycle after resolution. A surviving
misprediction redirects at commit if recovery was busy or `EarlyJalrRecovery` was
off. With RVY, the core checks the JALR source against the program counter
capability (PCC). In Capability Pointer Mode the source is `rs1`. In Integer
Pointer Mode it is the PCC with the address from `rs1`. The source and PCC must
both be tagged and their metadata must match after any unsealing. The source
address must be representable and the sum must be even and representable before
bit zero is cleared. A failed check forces a redirect at commit even on a
correct prediction. While an unpredicted JALR is in the front end (slot 1 of IF,
PD, or ID, or the decoded queue) and a conditional branch or JALR is unresolved,
`ooo_pipeline_control` stalls the front end to limit wrong-path fetch.

The fast BTB (`fetch_btb_2w`) splits its 256 entries into even (`PC[2]=0`) and
odd (`PC[2]=1`) word banks of 128 entries each so a single F0 lookup inspects
both adjacent words `W` and `W+1` in parallel without separate slot-2 BTB
copies. Tags include `PC[1]`, so lower and upper halfwords never alias. Hits in
`W` require `tag_hw >= o_pc[1]`; hits in `W+1` are suppressed when `W+1` wraps
into the next tag block, which covers as many words as the table has entries.
Word `W` has priority over `W+1` when both predict taken. A predicted-taken
32-bit branch starting in the upper halfword of `W+1` (position 3) flags
`o_is_span`. F0 steps to `W+2` for the upper halfword and steers to the target
when the tail request launches or F1 accepts its collapsed response. Other taken
hits steer `o_pc` on their F0 launch edge with zero fetch bubble. F1 truncates
parcels after the predicted branch.
A JAL that misses both the fast BTB and the backing BTB mispredicts once;
recovery trains both tables so its next execution hits. With `EarlyJalRecovery`
set, a mispredicted JAL stages at allocation. It can launch early recovery
while behind the ROB head as soon as the recovery payload is free, without
waiting for older unresolved checkpoints (an older branch that mispredicts
during the two-cycle recovery window falls back to commit-time recovery). A
mispredicted JAL that reaches the head before launch recovers at commit.

BTB tags are fetch PCs, with no ASID or translation mode. F1 validates every
taken fast-BTB hit against the fetched window's real instruction boundaries,
compressed/native size, control-flow opcode class, and fetch faults, cancelling
any stale hit on an interior halfword or non-control instruction and resteering
fetch sequentially.

A 512-entry direction table in `fetch_btb_2w` lets F0 anticipate PD
redirects on history-correlated branches. It has two banks of 256 rows in
distributed RAM. Each entry holds a valid bit, a halfword bit, a 6-bit tag
and a 2-bit saturating counter. F0 mixes the PC with locally registered
folds of the newest 24 global direction bits. A matching entry overrides
a conditional fast-BTB hit only at `2'b11` or `2'b00`. Reset or invalidation
starts a 256-cycle scrub that writes zeros to both banks and both copies.
The scrub blocks overrides and training writes.

A TAGE-qualified PD direction redirect can allocate a weak entry. Accepted
branches update matching entries through a two-stage pipeline with forwarding.
Training uses TAGE on a hit and the raw bimodal bit on a miss, including for
slot 2 when its PD bimodal fallback is disabled.

For TAGE usefulness, the fast BTB separately selects the winner its PC-only
counters predict. A taken first word blocks the second even if the first
fails tier or instruction validation. IF checks that winner's own position,
size, opcode, window width and faults and marks only its starting parcel.
`o_tage_base_taken` combines that bit with the slot's bimodal prediction
(enabled for slot 2 only with `Slot2BimodalFallback`). When there is no
shorter tagged match, the FTQ saves this direction as the alternate even
if the history override steers fetch with the provider.

#### Fast BTB size

`FAST_BTB_INDEX_BITS` on `cpu_ooo` and `if_stage` sets the number of fast BTB
entries. A build selects it with `-DFROST_FAST_BTB_INDEX_BITS=<width>`.

| | 8 (default) | 9 |
|---|---|---|
| Entries | 256 | 512 |
| Rows in each of the two banks | 128 | 256 |
| Row index | `PC[9:3]` | `PC[10:3]` |
| Tag | `PC[63:10]` and `PC[1]` | `PC[63:11]` and `PC[1]` |
| Distance between words that share an entry | 1 KiB | 2 KiB |

The even bank takes its row index from a register beside the PC, which holds the
row of `W+1` when the window starts at an odd word. `fetch_pc_decoupled` loads
that register from the low bits of the direction predictor's 8-bit even index,
so neither size needs another adder. `if_stage` rejects other widths. Two
branches in one word share an entry at either size, because only the tag tells
their halfwords apart. The backing BTB, the return stack and the direction and
indirect predictors do not depend on this parameter.

The 512-entry size is experimental. It has not been qualified for timing or on
hardware.

#### Fast-lookup training, flushes, and safety guards

The fast BTB learns from three prioritized sources selected by
`ex_comb_synthesizer` and registered one cycle in `if_stage`: early
misprediction recovery (conditional branches, JALRs when `EarlyJalrRecovery` is
set, and allocated JALs when `EarlyJalRecovery` is set), commit-time
misprediction recovery (conditional branches, JALs, and JALRs), and correctly
predicted conditional branches at commit. Only taken updates allocate new fast
BTB entries. When the target stays in the branch's region (4 GiB at the default
physical address width), a not-taken update steps a matching entry's counter
down and leaves another branch's entry untouched on a tag miss. Any update
(taken or not taken) whose target lies in another region clears the indexed
row's valid bit without comparing the tag, so an aliasing entry in that row is
also cleared. With `ColdReturnRedirect` set, the
third source also installs correctly predicted returns. Whenever the selected
update comes from the recovery of a JAL or JALR, it also trains the backing BTB.
With `ColdReturnRedirect` set, correctly predicted JALs at commit also install
into the fast BTB through the same weak-install path without strengthening an
existing counter or writing the backing BTB.
Training before retirement is by
design: an early recovery writes the fast BTB (and, for a JAL or JALR, the
backing BTB) as soon as recovery fires, while older instructions in the reorder
buffer are uncommitted.

A later redirect from an older branch or jump does not clear the BTB or
cancel an update already registered for it, so an entry trained by an
instruction that is later flushed remains in the table. A full flush
cancels any early recovery still waiting to fire, and clears both BTBs
only on the events after which the code or address space under an
entry may differ: FENCE.I, SFENCE.VMA, a `satp` access, a trap, xRET, or
Debug Mode entry that switches fetch between bare (M-mode) and Sv39
addresses, and every take into or within Debug Mode, since a go runs
program-buffer and abstract-command words the debug module may have
rewritten. The clear holds for four cycles, dropping any training write
still in flight from the old code. The fast BTB is empty after the first of
them. The backing BTB clears one of its 512 sets per cycle after the last,
and makes no predictions and takes no training until all are clear. An
event during that time starts its clear again. `mstatus` and `sstatus`
writes, and traps or returns that stay on one side of the bare-versus-Sv39
switch (same-side M-to-M, S-to-S, S-and-U under one `satp`, or bare
S/U-to-M), keep both BTBs, so an entry written by a flushed instruction
before such a flush remains live.

An entry left in the BTB by a flushed instruction can cost cycles only,
never architectural correctness, because four guards hold:

1. Only fault-free, legally decoded conditional branches, JALs, and JALRs can
   enter early recovery; allocation checks each JAL target and branch
   resolution checks the direction and full target of every conditional branch
   and JALR, turning any stale direction or target into a recovery redirect.
2. If wrong-path fetch trains an entry at the interior halfword of a 32-bit
   instruction, at a size mismatch, or at a non-control instruction, F1
   boundary and opcode validation cancels `btb_predicted_taken` on all pushed
   parcels, pushes the full window unchanged, restores the speculative RAS
   checkpoint, and resteers `o_pc` to the next sequential window (or cancels a
   pending spanning target).
3. Under Sv39 without a `satp` change, supervisor and user execute permissions
   are disjoint. At F0 lookup time, fetch suppresses fast-BTB predictions
   whenever `o_pc`'s first word faults or is outside executable PMA memory
   (`pma_fetch_ok`, excluding device and MMIO regions), and `immu` and
   `fetch_provider` deliver a fault-tagged window without issuing a bus read
   for any non-executable or unmapped target. At F1 validation, any fault on a
   predicted branch's bytes cancels the fast-BTB hit, and at drain assembly
   `if_stage` clears `btb_predicted_taken` in both slots whenever `fetch_fault`
   is set (including an upper-half 32-bit instruction whose second word faults
   across a page boundary), so PD and the return address stack take no
   prediction side effect from a faulted packet.
4. Every architecturally fenced code or translation-space change clears both
   BTBs and holds the clear for four cycles so no in-flight pre-flush update
   can reinstall an entry from old code.

A wrong backing BTB entry is safe too, because PD acts on a backing hit only
when the live, non-faulting, legally decoded instruction in that slot is a
JAL or JALR of the same size, and branch resolution or commit recovery checks
every jump target. The indirect target predictor has no clear, so its entries
outlive these events. PD uses one only for a JALR that is not a return, and
branch resolution checks its target.

Debug Mode fetches program-buffer words that the debug module can rewrite.
There the backing BTB neither trains nor refreshes, and PD uses no
backing-BTB or ITTAGE hit and redirects no cold return.

Code rewritten without FENCE.I, or a valid executable mapping replaced
without SFENCE.VMA, clears neither BTB. A stale taken BTB hit on a different
control-flow instruction at the same address and size then costs a
misprediction recovery, while a stale hit on a non-control instruction is
caught and resteered in F1.

PD can change the direction fetch followed for a conditional branch in either
slot, and redirects a JAL or JALR that the BTB did not predict taken when the
backing BTB holds it (see [Backing BTB](#backing-btb)).
IF reads two direction predictors at the fetch PC and passes their
directions along with the packet. For slot 1, a tagged direction, when the
branch's lookup matches a tag, is used either way; otherwise the bimodal
direction can only turn a branch without a taken BTB prediction (a miss, or
a hit predicted not-taken) to taken. Slot 2 uses the tagged predictor only: a
tagged match can turn a slot-2 branch without a taken BTB prediction to taken,
or veto a taken slot-2 BTB prediction. `riscv_pkg::Slot2BimodalFallback` gives
slot 2 the same bimodal rule as slot 1, from the bit of its own halfword. It
is 0 by default: IF then sends a zero bit and PD ignores it. When the chosen
direction differs from fetch's, PD redirects fetch to PC + offset, or for
not-taken to the next instruction, at a cost of two bubbles, and ID gives the
branch the new prediction so the branch unit checks the path fetch follows.
Commit trains the bimodal entry at the carried halfword index
(`PC[BpDirIdxBits:1]`), which IF forms from each slot's own PC and passes
through the pipeline. A slot-2 branch's training waits, one deep, for a cycle
in which slot 1 does not train; a newer one replaces it.

The tagged predictor (`tage_predictor`) follows TAGE. Four tables hash the
branch's word address with the newest 6, 18, 54 and 128 bits of the global
direction history (described below). Each table is two 512-entry banks split
by PC[2], so one lookup reads both words of the fetch window; the lookup
registers and is compared with the tags the next cycle. The longest-history
table whose tag matches provides the direction, and the next shorter match
is the alternate. An entry has a 10-bit tag, a 3-bit counter and a 2-bit
usefulness counter; a mispredicted branch allocates weak entries in up to two
shortest tables above its provider whose entries are not useful
(`ALLOC_MAX = 2`), and when no candidate allocates, each candidate's usefulness
counts down, which ages out entries that stop being useful (a
periodic halving of every counter changed no workload by more than 0.04
mispredictions per 1,000 instructions in the trace model, so there is none).

`ALLOC_MAX` can be zero (no allocation) through four (all tables).
Both `tage_predictor` and `tage_history` require positive history lengths
in nondecreasing order, up to the direction history width. That width is
`HIST_BITS` in the predictor and `DIR_BITS` in the history unit. The loop
predictor also requires `HIST1 = 6` when enabled.

With `UPDATE_ALT_ON_WEAK=1`, commit also trains the alternate tagged counter
if both entries still match the branch and the provider has a weak counter and
zero usefulness. The update applies only to the alternate's direction counter. A
16-entry bank of 4-bit saturating signed `use_alt_on_na` counters (`[-8, +7]`,
indexed by bits `[3:0]` of table 0's tag; `USE_ALT_ON_NA = 1`) tracks whether
shorter tagged alternates outperform weak, unuseful providers: when the counter
is non-negative and a tagged alternate hits, `select_match` emits the alternate
direction. At training, when the saved direction equals the alternate and the
provider still owns its entry, `tage_predictor` estimates the provider's own
direction from the current training-copy counter (`read_entry[prov].ctr[2]`) so
provider usefulness and `use_alt_on_na` update without widening the FTQ; if an
intervening write (for example an older branch stepping an owned alternate via
`UPDATE_ALT_ON_WEAK`) flipped `ctr[2]` between lookup and commit, this
training-time estimate can mis-attribute usefulness or selector credit without
affecting architectural correctness.

Beside `select_match`, `tage_predictor` instantiates a post-flop 64-entry
two-way tagged loop predictor (`loop_predictor.sv`, 2 banks × 16 sets × 2 ways;
`LOOP_PRED_EN = 1`). It extracts a 13-bit history-free PC key (4-bit set and
9-bit tag, with the bank supplying `PC[2]`) from table 0's index and tag, using
tag bit 0 to separate lower and upper halfwords when `HALFWORD_KEY` is set.
Commit training uses the TAGE tables' two-stage read and registered write
pipeline with write-through bypass. On a misprediction with no matching entry,
it allocates an invalid or zero-age way. If neither way qualifies, it
decrements both ways' 2-bit age counters. A mispredicted exit can establish a
trip count for a matching entry when confidence is zero. A
matching exit raises confidence up to its limit on a misprediction while
learning or on a correct prediction once ready. A different nonzero,
nonsaturated trip replaces the old count and clears nonzero confidence. An
override requires a trip of at least four and confidence at or above the
threshold. The loop predictor precomputes
override enable and direction at write time, overrides matched TAGE predictions
at learned exit iterations (and safe body iterations), and self-heals on
mispredicted overrides or exceeded trip counts. Because any TAGE-hit branch can
be overridden without widening the FTQ, training with `LOOP_PRED_EN = 1`
unconditionally estimates the provider's own direction from its current owned
training-copy counter (`read_entry[prov].ctr[2]`), keeping TAGE usefulness and
`use_alt_on_na` immune to in-flight loop confidence clears or evictions; as
with `use_alt_on_na`, an intervening commit that flips a weak `3 <-> 4` counter
before a younger re-fetched instance commits can mis-attribute heuristic
usefulness credit without affecting architectural correctness.

Two branches can start in the two halfwords of one word. Fetched together,
they look up with the same history, so if they shared entries, each would train
the other's counter, and both would keep mispredicting when they go opposite
ways. `riscv_pkg::TageHalfwordKey`, 1 by default, gives each halfword its own
entries. An instruction that starts in the upper halfword, including a 32-bit
one that ends in the next word, looks up and trains with bit 0 of every
table's tag inverted. The predictor compares each entry it reads with both tags
and returns two results per word. `if_stage` carries both with the window, in 14
more bits, and uses the one of the halfword where an instruction starts. The
lookup it saves for the branch holds the inverted tag in every table, matching
or not, so commit trains and allocates that halfword's entries without knowing
the halfword. Both halfwords use the same index, so they compete for one row
in each table. With the switch at 0, both use the word's tag.
The path history: every taken control-flow instruction shifts bits [3:2] of
its target into a 64-bit history, which the indirect target predictor
hashes. `tage_history` pushes the target bits the cycle after
`fetch_pc_decoupled` loads a predicted target. The controller captures push
and restore events with the PC load and captures zero for a held PC.
A trap, xRET, FENCE-class flush, or commit-time recovery
takes the history of the retired instructions. Early recovery or a PD
redirect takes the branch's own lookup history, plus its target when taken.
F1 resteers leave the path history unchanged. A served-window resteer
from variable-latency fetch can look up a branch again with its earlier
predicted target in the history. When F1 rejects a fast-BTB hit and
resteers, the rejected target's bits stay in the history. Both cases can
reduce prediction accuracy.

The tagged predictor hashes a global direction history rather than the path
history: each conditional branch shifts in one bit, its final predicted
direction, taken or not, and each jump its predicted target's bit 2. PD forms the
possible history bits for each slot before the fast prediction chooses between them.
It captures the two control-flow flags and the slot-1 backing or cold-return
choice with the packet. A flush during a stall holds the flags with the
stalled instruction and clears the backing choice with the prediction.
`tage_history` pushes a packet's bit when PD passes the packet to ID, from a
register, so a lookup sees every packet PD passed up to two fetches before
it. While the backing BTB clears, the fast BTB, ITTAGE or a cold return
can predict a jump. A cold return in either slot uses bit 2 of the
saved stack top. A jump without a prediction during the clear shifts in 0.
Not-taken branches enter the direction history, which is what loop exits
and correlated branches need. Early recovery
restores the instruction's PD-time direction history and shifts in the
resolved conditional outcome or bit 2 of
the resolved jump target. Each of the four folded table indices shifts in that
same bit, using the instruction's saved direction history. A trap, xRET, FENCE-class flush or commit-time
recovery takes the retired direction history (each retired branch's outcome
and each jump's target bit 2), with the same registered arms as the path history. A PD redirect needs no restore: the redirecting
branch was pushed with its new direction, and nothing younger was passed.
The path history above stays for the indirect target predictor and its
saved-lookup restores. In the trace model this takes CoreMark-PRO loops from
9.96 to 0.18 mispredictions per 1,000 instructions, nnet from 3.18 to 0.54
and radix2 from 1.08 to 0.59; core rises from 2.10 to 2.87 with two tables,
which the four tables recover (0.92).

The indirect target predictor (`ittage_predictor`) follows ITTAGE. Three
tables hash a JALR's word address with the newest 8, 24 and 64 bits of the
64-bit path history; each table is two 128-entry banks split by
PC[2] and is looked up, registered and checked together with the tagged
predictor, so the same coverage check applies. An entry holds a tag and
target bits `[IttAddrBits-1:1]`. By default this stores bits 38 through 1,
including the Sv39 sign bit. PD sign-extends the target and clears bit 0.
`IttAddrBits` is the larger of 39 and `PhysAddrBits + 1`, so even the
widest bare or M-mode physical address keeps a zero above its top bit.
Each entry also holds a 2-bit confidence counter and a usefulness bit.
The longest-history match provides the target.
When the provider's target is wrong its confidence drops, and at zero
confidence the new target replaces it. The entry then loses its usefulness,
unless the predictor's `IttageReplaceClearsUseful` parameter, set by default,
is cleared.
PD redirects a non-return JALR on an ITTAGE hit unless a taken fast-BTB
prediction matches bits `[IttAddrBits-1:1]`. PD compares up to three bits
at a time and reduces the registered equality results. At execution,
`branch_resolution.sv` compares the full resolved and predicted targets
for a JALR predicted taken.

The redirect costs two bubbles and ID gives the JALR the new target to check.
IF restores the pre-window return stack, discarding any speculative push by
the fast BTB. It then pushes the link once for a call and leaves the checkpoint
unchanged for a plain indirect jump. An eligible hit supplies the jump's
history bit directly because the comparison includes bit 2. At commit the provider's confidence
rises only when all stored target bits match the resolved target. A wrong prediction lowers confidence
or replaces the target if confidence is zero. A mispredicted JALR allocates in the
shortest table above its provider whose entry is not useful. If the training
row belongs to another tag, both copies receive that row. Because the BTB
keeps only the last target, the indirect target predictor avoids repeated
mispredictions on multi-target switches such as CoreMark-PRO core's state
machine.

When PD passes a conditional branch, a JALR, or (with `EarlyJalRecovery` set)
a JAL to ID, its lookup (for a branch the indices, tags, which tables matched,
the alternate direction, and the history; for a JALR that is not a return the
indirect target lookup; for a JAL only the history) goes to a 64-entry circular
buffer. Dispatch sees them in the same order, so it gives each entry the same
index from a pointer of its own and records it by ROB tag; every flush that
drops entries in between rewinds both pointers to the same entry. When a
commit-time full flush retires the owner at the commit pointer, both speculative
pointers rewind to the retiring row while the commit pointer advances to the
next row. The first new lookup reuses that row after any training read on the
recovery edge. Commit trains conditional branches and non-return JALRs whose
saved lookups covered their words, one per cycle, holding deferred slot-2
trainings up to two deep in an oldest-first hold FIFO (`DUAL_HOLD=1`, each slot
invalidated if its FTQ row is reused before draining),
and frees JAL entries without training. The provider's direction counter
moves toward the outcome. When the provider and alternate disagree, the
two-bit usefulness counter moves up for a correct provider and down for an
incorrect one, saturating at either end. When the provider is owned, unuseful,
and weak, an owned alternate tagged provider's counter also moves toward the
outcome without changing its usefulness. A misprediction allocates weak
entries in up to two shortest eligible tables above the provider whose rows
are free. If no table allocates, each candidate’s
nonzero usefulness counter decreases by one. Slot-2
branches are trained the same way, from the prediction left after any PD
override. Each table bank keeps two copies, one read by lookups and one by
training, and every write goes to both. When the provider's entry in the
training copy does not hold the branch (another training replaced it after
the lookup, or the copies powered up with different contents), training
writes that entry back as read. With equal copies this changes nothing; with
unequal ones it gives the lookup copy the training copy's entry, so no
prediction keeps coming from an entry that training never updates.

A tag present only in the training copy can stay hidden. A lookup miss
has no provider for that row, and a matching training tag prevents a new
allocation there. If usefulness is zero, repeated misses for the same key
can leave the row untouched. A write to the row brings the copies back
into agreement. This affects prediction coverage when the two memories
start with different contents.

### Backing BTB

`backing_btb` is a second BTB level with 1024 entries in two ways (four for
measurement, through `riscv_pkg::BackingBtbWays`). It holds jumps, calls and
returns only: the BTB updates of JALs and JALRs train it, so it holds every
jump that has mispredicted unless replacement has since taken it, or an
update was dropped because the update one stage ahead writes the same set.
An illegal compressed parcel reaches ID with its trap and cannot steer or allocate history. When an illegal compressed parcel or `c.ebreak` is in slot 1, PD also discards slot 2, including when reserved `C.JR x0` expands to a JALR; reserved 32-bit `OPC_BRANCH` `funct3` encodings (`010` and `011`) are excluded from conditional-branch prediction in both slots. A backing hit can redirect a live jump of the stored size. When both slots hit, a stale entry on a slot-1 ALU instruction leaves the slot-2 jump’s target and return type in control.
PD requests a refresh for every live JAL or JALR with a size-matched backing
hit and no taken fast-BTB prediction. This includes hits while PD holds the
packet, hits on packets later squashed, and hits when ITTAGE supplies the
redirect target. An accepted refresh changes only replacement state, making
the hit way the most recently used in its set. The sets are indexed
by the PC's word, like the BTB. An entry's tag holds the PC bits above the
index and PC[1], with its size and whether it was trained on a return; the
target is kept in a separate array. A miss allocates an invalid way or the
way the set's replacement state names; a target in another `2^PhysAddrBits`-byte
region (4 GiB at the default 1 GiB DDR aperture) invalidates the entry, as in
the BTB. A reset or a BTB invalidation (see
[Fast-lookup training, flushes, and safety guards](#fast-lookup-training-flushes-and-safety-guards))
clears one set per cycle, and the backing BTB makes no predictions until
every set is clear. A lookup made in that time returns no hit and a zero
size, return type and target. PD takes a jump's direction-history bit from
the target and return type without checking the hit, so an entry the clear
has not reached adds nothing to the history.

The lookup follows the fetch PC (`o_pc`): the set of `o_pc`'s word and the set
after it read on the edge that launches the 64-bit window. When that window
arrives in F1, `backing_btb`'s window-lookup outputs (`o_win_hit`,
`o_win_compressed`, `o_win_return`, `o_win_target`) compare the registered tags
against all four halfwords of `f1_win_pc` (`W` and `W+1`), and `if_stage` packs
each halfword's backing hit, size, return type, and target into its
`fetch_parcel_queue` parcel (or holds the lookup in `f1_pred_hold_q` across
multi-cycle fetch misses). Because each parcel carries its own backing result
through the queue, stalls and cross-window pairing preserve the exact backing
hit without re-reading the array; `if_stage` still exposes slot 2's return type
and target by slot-1 size directly from the head parcel views (`view1` for
compressed slot 1, `view2` for native slot 1) and gates `o_backing_hit[1]` on
staying within slot 1's `2^PhysAddrBits`-byte physical-address region. A fetch redirect discards
outstanding reads. PD registers a candidate for a slot-1 or slot-2 JAL or JALR
whose backing entry has the instruction's size.
When PD selects the backing target, the redirect costs two bubbles and ID
gives the instruction the prediction. The ROB checks
a JAL's target at allocation, and the branch unit a JALR's at execution, as
for any prediction. The instruction's own encoding, by the rules recovery
uses, names its return address stack operation: a call pushes its link
address, a return pops, and a coroutine swap does both. An entry trained on
a return targets the top entry of the packet's recovery point while the
stack holds an entry, and its stored target otherwise; an entry whose type
does not match the instruction at its PC costs only a misprediction. IF
performs the restore and post-restore operation on the unstalled cycle that
releases the redirecting bundle from PD (see [Return
address stack recovery](#return-address-stack-recovery)). Asserting
`i_disable_branch_prediction` suppresses fast-BTB steering and masks
backing-BTB hits, ITTAGE hits and cold returns in PD. Debug Mode masks the same
three in PD but leaves fast-BTB steering on. Bimodal and tagged direction
predictions can still redirect through PD in both cases. With
`ColdReturnRedirect` clear, a jump the backing BTB predicts is not copied into
the fast BTB: its correct prediction sends no update, so the fast BTB keeps the
entry in that slot and the jump costs the PD redirect for as long as that entry
stays. With `ColdReturnRedirect` set, correctly predicted returns and eligible
direct jumps (`JAL`/`C.J`) can install into the fast BTB at commit as described
next, while correctly predicted non-return JALRs still send no update.

`riscv_pkg::ColdReturnRedirect` (1 by default) adds a PD redirect for a cold
return: a return or coroutine swap that the fast BTB does not predict and for
which the backing BTB has no entry at its PC. PD sends it to the top entry of the
packet's recovery point, at the two-bubble cost of a backing redirect, and
applies its stack operation. The stack must hold an entry. A backing entry of
the other instruction size blocks the redirect, and so does the mask above, which
PD receives as `i_jump_predict_ok`. That permission is registered with the hit
flags, which a flush clears even while a stall holds the packet. A cold return
uses no backing entry and requests no refresh. With the switch clear, the return
recovers after execution like any other unpredicted jump.

With the switch set, the commit of a correctly predicted return or eligible
checkpointed direct jump (`JAL`/`C.J`) also requests a fast-BTB weak install,
allowing later fetches to predict at F0 without a PD redirect while the entry
remains resident. A higher-priority recovery or slot-1 commit in the same cycle
can take that write (see [BTB training order](#btb-training-order)), and a
target outside the fast BTB's `2^PhysAddrBits`-byte region cannot be installed;
in either case the jump redirects from PD again. IF recognizes the install as a
jump update without a recovery (`branch_taken` clear). It does not train the
backing BTB. An entry that predicts taken keeps its counter, and any other entry
becomes weakly taken, because IF reads a strong jump as one that recovered
repeatedly. Promoted direct calls preserve their call classification for RAS
pushes and are never marked as returns; correctly predicted non-return JALRs do
not install.

### Two-wide fetch and dispatch

IF pairs two instructions only when all of these hold:

- A control transfer in slot 1 can pair only with a non-control instruction
  on the selected path, under the rules below.
- Slot 1 is not a native SYSTEM, MISC-MEM, or AMO instruction (CSR accesses,
  ECALL, EBREAK, xRET, WFI, SFENCE.VMA, FENCE, FENCE.I, and atomics including
  LR/SC). The Zimop may-be-operations (SYSTEM with funct3 100) are the
  exception: they write zero to rd and touch no other state, so they pair
  like an integer instruction, in either slot.
- Slot 2 is not a native SYSTEM (other than a may-be-operation), MISC-MEM,
  AMO, FP-compute (OP-FP or fused multiply-add) or vector instruction (OP-V, OP-VE,
  or LOAD-FP and STORE-FP with a vector width). After a non-control
  instruction it may be a branch or jump. The fast BTB, tagged direction
  predictor and backing BTB can predict control flow in slot 2. The bimodal
  fallback covers slot 1 only, unless `Slot2BimodalFallback` is set.
- Enough parcels are available in `fetch_parcel_queue` (including zero-cycle
  empty and partial bypass from the arriving F1 window) to cover both
  instructions' halfwords. Because the queue stitches parcels across 64-bit
  window boundaries, a pair can straddle two consecutive windows without a
  window-boundary bubble.
- Neither slot 1 nor slot 2 carries a fetch fault (a faulting slot 2 is
  deferred and emitted alone as slot 1 on the next cycle so the fault attaches
  to the right PC).

With `riscv_pkg::PairBranchFallthrough` enabled (the default), a conditional
branch can lead its sequential successor. A validated fast taken prediction
can instead pair a queued conditional, JAL x0 or JALR x0, 0(ra) with the
first instruction at the predicted target. The corresponding compressed
encodings are eligible too. Calls and other indirect jumps end a bundle.

A taken prediction truncates its own push. At the head of an empty queue
it stays single. It also stays single if the transfer spans two windows,
since a target would need a third metadata record. A jump must pass the
position, length, class and fault checks on a launched request. IF reserves
a move at the start of a predicted target for a possible dependent load in
the next pair. This filter recognizes C.MV in either halfword and ADDI
rd, rs, 0 or ADD rd, x0, rs at word alignment.

The transfer keeps its own window's lookup history. The target carries
its own window's return stack checkpoint. If a return retires and the
target traps, recovery preserves the pop and restores the caller's link. The IF slot-2 PC
always feeds a sequential position to the speculative branch adders.
On a taken pair PD loads the architectural slot-2 PC from the full
prediction in slot 1. A tagged reversal in either direction or a taken
bimodal correction on the sequential path discards the partner before ID.
The registered decision holds through a stall.

A CSR instruction reads and writes its CSR at commit, and its CDB broadcast
carries only its write operand, so dispatch holds everything younger until the
CSR's result is written back. A slot-2 partner would slip past that hold. The
predecode puts CSR accesses in one serializing class with the other native
SYSTEM instructions (all but the may-be-operations), MISC-MEM, and AMO
instructions, and that class never leads a pair.
Retirement checks the two oldest ROB entries even if they came from separate
fetch bundles. PAUSE, legal WRS hints and completed cache-block operations
can retire with their neighbor. Atomics and the serialized operations that
use the ROB's head-only machinery retire alone. FP-compute instructions stay
out of slot 2 to keep FP
reservation-station back-pressure off the slot-1 dispatch path, and vector
instructions so that at most one reaches the ROB per cycle; the next bundle
takes them as slot 1.

Dispatch treats a bundle as a unit: slot 2 fires only with slot 1, and if slot
2 lacks a resource the whole bundle waits. A pair can contain at most one
control instruction, which owns the checkpoint. A slot-1 branch saves the
map before slot 2's rename so a direction or target miss discards the
partner's result. The
[dispatch README](tomasulo/dispatch/README.md) has the resource checks, and
the [ROB README](tomasulo/reorder_buffer/README.md) covers two-wide commit.

### Instruction fetch providers

`frost_hart` feeds IF from two instances of `fetch_provider`, selected using the
configured physical-memory attributes:

| Provider | Serves | Response |
|----------|--------|----------|
| Uncached, 8-byte blocks | Executable uncached Normal memory | Narrow AXI reads, two owned slots, no victim cache or next-block prefetch |
| Optional Normal cache, 32-byte lines | Same Normal region with `CACHE_NORMAL_MEMORY=1` | Two AXI fill slots and a direct-mapped cache, 256 lines by default |
| Cached, 32-byte lines | Executable cached Normal memory | Two L1I fill engines, next-line prefetch, a 64-line direct-mapped cache (2 KiB), and opposite-engine borrowing for a missing xRET return demand behind an unrelated fill |

FROST low BRAM sits behind the SoC AXI slave. Both providers generate their
predecode metadata from returned instruction bytes. A bus error creates an
instruction access fault and never installs a cache entry; direct-mode fault
records remain indexed by physical line parity so an unrelated response cannot
overwrite a live demand fault. Device regions
cannot be fetched. FROST enables the optional Normal cache; its entries survive
branches and invalidate on FENCE.I, reset, and debug GO requests. The
[debug GO contract](../../cpu_top/README.md#optional-normal-read-caching-and-write-through-stores)
orders invalidation before CPU acceptance. Next-line prefetches require
an executable successor in the same tier and within the physical address width.
A carry out of the last line suppresses prefetch even if address zero is
executable. A demand across a page still uses the translated second PA.
The standalone
CPU defaults to strict uncached access. The `low_bram_fetch_presenter` serves
the RVFI fixtures and component tests.

At a translated page boundary, the two words may use different providers.
Each fills its own physical line. A jump within the first page can reuse
a resolved crossing translation even when the new window no longer crosses.
The IMMU qualifies the split it captured with the page pair and fault bits
by the PC's registered page-end bit, so it indicates a split before the
virtual page comparison finishes.
The hart holds fetch on a change of word-0 owner or split state. On the
following cycle a registered change involving a split suppresses any held
reply and reloads both providers at the same PC. Only the full translation
can authorize reads. The IMMU prevents a direct change between split
windows on different pages. Even two splits with the same owners pass
through a single-owner selection. Bare fetch can split only at adjacent
executable regions.
For a split, the hart waits for both responses and
selects the bytes, predecode sideband and access fault of each word from its
owner. Word 0 supplies the virtual window tags. A translation fault needs
no read for the faulted word, so the word-0 provider carries the fault.
The real-memory RVFI fixture joins the low BRAM and cached responses the
same way. The directed `hart_mixed_page_word1` and
`presenter_mixed_page_word1` tests check both directions, including loops
from a spanning branch at `…ffa` or a compressed branch at `…ffc` back to `…ff4`.
For the compressed branch, fetch falls through to `…000` eight times, and each
time it takes a capture: that page is in the other PMA tier from the `…ffc`
word, so the saved window cannot supply it. Instruction delivery holds on every
exit. If a speculative backedge reaches `…ffc` again, the final redirect to
`…ffe` captures its starting parcel, and the following step to `…000` captures
that page.

Both `fetch_provider` instances use the front end's 32-byte realignment
boundary (`FETCH_LINE_BYTES`). A provider may fill or prefetch only its
own tier. A BRAM-to-DDR crossing therefore uses the coherent instruction
path for DDR after FENCE.I, even when the new bytes reside in a dirty L1D
line. Within a tier, IF requests word 1 at protected entry-line
crossings and for non-spanning F0 predictions that need it.
Cached return recovery suppresses optional predicted-word waits. The provider
captures this requirement with the owed virtual PC, physical word pair and
faults; a live predictor change cannot change a held request. Such a request
waits for both words or an owned fault. Other same-tier boundary requests
may publish word 0 alone.
The registered `o_instr_word1_ready` certificate accompanies the response
identity and denotes resident word-1 bytes or its fault. F1 can expand a
short predicted window only with that certificate. A word-1 fault remains
attached to word 1 and suppresses any prediction that uses it; an unconsumed
following-line fault belongs to a later window. A reload with translation
pending retains the fault until the resolved candidate lines can be compared
with its physical tag. A retarget or invalidation still clears the old record.
Away from a boundary, both words of a 32-byte provider window share a line.

IF tolerates any provider latency. When no valid window arrives, F0 holds `o_pc`
and F1 retains its launched request (`f1_req_q` and `f1_pred_hold_q`) while the
provider completes the owed fetch. Drain supplies complete instructions from
buffered or arriving parcels. If only the non-faulting low half of a 32-bit
instruction is available at the head, drain emits a NOP bubble until the upper
half arrives, even when the queue is nonempty. A collapsed-lead fetch (when a
miss arrives while `f1_req_valid_q` is clear) arms `collapsed_armed_q` and
accepts the returning window without adding a launch cycle. Redirects and F1
resteers retarget the provider via `o_fetch_redirect` /
`o_fetch_cached_retarget`. `fetch_pc_decoupled` also
registers `o_fetch_xret_retarget` on an xRET arm-1 redirect (`MRET`, `SRET`, or
`DRET`). In the cached direct-mapped `fetch_provider`, a published xRET window
arms a registered hint that is spent only on `i_retarget && i_xret_retarget` to
enable opposite-engine borrowing for the return target; intervening non-xRET
retargets (such as a PD redirect, an F1 resteer, or a collapsed-boundary
retarget on the path fetched past the xRET) clear any active refill priority
without consuming the hint. On an `i_retarget` or `i_invalidate` cycle,
`fetch_provider` suppresses miss fills and victim copies from its stale
registered ask so abandoned pre-redirect lines do not occupy fill slots ahead
of the recovery target.

`cpu_ooo` drives `i_fetch_trap_hold` from `fetch_trap_hold_q` for unconditional
traps, xRET, and selected fence and CSR instructions. While the hold is
asserted, IF marks both slots as NOPs and pauses F0 launches, parcel-queue
drain, and next-line prefetch (`o_fetch_line_after_ok`). A recovery redirect,
a PD redirect, or reset clears the hold.

On IF acceptance into PD, `if_s1_trap_hold_set` detects a slot-1 fetch fault,
a compressed trap such as `C.EBREAK` (`0x9002`) or the illegal parcel `0x0000`,
and the 32-bit encodings for `ECALL`, `EBREAK`, `MRET`, `SRET`, `DRET`,
`FENCE.I`, `SFENCE.VMA`, `SINVAL.VMA`, `satp` accesses, and write-intent
`mstatus`/`sstatus` accesses. The hold asserts on the next cycle. IF leaves
slot 2 empty for a slot-1 fetch fault or one of these serializing 32-bit
instructions. PD suppresses slot 2 for the compressed traps.

Slot-1 32-bit instructions first found illegal in ID can arrive in a pair.
After ID registers the decoded packets, `id_slot1_uncond_trap` covers these
slot-1 traps and `id_slot2_uncond_trap` covers slot-2 traps. With
uninterrupted pipeline advance, the hold asserts three cycles after IF
acceptance. IF can deliver up to two more wrong-path bundles in the two
intervening drain cycles. Each instruction pair consumes two to four 16-bit
parcels, for a maximum of eight parcels total. A PD redirect from younger
work can clear the hold before the trap reaches the ROB head. Recovery
flushes all younger wrong-path work, preserving the trap save, architectural
register state, and retirement order.

Every 32-bit word carries 86 bits of predecode metadata. Eighteen bits
describe instruction size, pairing, control flow, conditional branches
and slot-2 eligibility. Each halfword also has its full RV64C expansion,
illegal flag and indirect-jump flag (JALR, C.JR, C.JALR). The expansion's
source-register fields are stored separately, and PD takes a compressed
instruction's register fields from them. CPU fetch fills compute the metadata
with `riscv_pkg::imem_make_sideband`. The generator
`sw/common/generate_imem_predecode_init.py` mirrors that function for the
optional instruction-memory metadata banks used by component tests.

### Operation encoding

FROST traps on the reserved SLLIW, SRLIW and SRAIW encodings with `imm[5]` set.

Compressed HINTs execute as their base instruction expansions. In particular,
`C.NTL` expands to `ADD x0, x0, rs2` and leaves a live LR reservation intact.

`id_stage/instr_decoder.sv` maps each instruction to an eight-bit (nine-bit
in an RVY build) `riscv_pkg::instr_op_e` value, while `id_stage/instr_operand_classifier.sv`
extracts its reservation station, register-operand flags and serialization
flags directly from the 32-bit instruction word in parallel. Explicit anchors
in `instr_op_e` (`ROL = 76` and `ADDIW = 170`) hold `ROL..RORI` and
`SLLIW..RORIW` at the ordinals `riscv_pkg::projected_shift_controls` decodes by
bit position, while `SLL..SRAI` precede any folded member. New members are
appended after the last member so an insertion or deletion never disturbs the
shift ordinals (an insertion among the word shifts or a deletion ahead of
`SRAI` compiles and is caught only by `alu.sv`'s simulation assertions and the
`alu_shift_hint` formal check).

In both slots of an RVY build ID clears the atomic, LR and SC classes for
any illegal encoding in the ordinary or capability atomic space (including
reserved encodings, `x0` as a capability base and capability atomics with Y
disabled). They trap as illegal instructions without marking the ROB head
as atomic. `YUNSEALT` (`Zyseal`) and `YBNDSRDW` (`Zybndsrdw`) are not
implemented and also trap as illegal.

Operations use one `instr_op_e` value per operation across widths and CSR
source forms when width, sign or CSR operation travels in fields already
carried to the consumer (`mem_size`, `mem_signed`, the ROB's
`csr_op` field, or `vec_unit`'s per-tag instruction copy). Scalar integer and
floating-point loads and stores, load-reserved, store-conditional and each
atomic read-modify-write function share one operation across widths and
signedness, taking width from `mem_size` (`funct3[1:0]`) and, for integer loads
and `LR`, load sign from `mem_signed` (`!funct3[2]`, zero for floating-point
loads and AMOs). Register and immediate CSR accesses use two operations
(`CSR_REG` and `CSR_IMM`); dispatch writes `funct3` into the ROB entry's
`csr_op` field (clearing `csr_op[1:0]` when a set or clear form has `rs1` or
`uimm` equal to zero), and `csr_file` reads `rob_commit.csr_op` at commit.
Vector instructions use class operations (`VARITH`, `VARITH_X`, `VARITH_F`,
`VARITH_C`, `VARITH_M`, `VTOX`, `VTOF`, `VLOAD`, `VSTORE`) alongside `VSETVLI`,
`VSETIVLI`, and `VSETVL`, with `vec_unit` keeping its own per-tag instruction
copy
written at allocation from `from_id_to_ex.instruction`. Half-precision
arithmetic, comparisons, classification, sign injection, rounding and integer
conversions use the single-precision operations, so FADD.H decodes to `FADD_S`.
`fp_shim` reads the format from instruction bit 26, which FP_RS carries in
`jalr_imm` (`riscv_pkg::FpHalfFmtBit`). The other scalar floating-point compute
operations are the next candidates for folding, as they differ by `funct7` and
`rs2`, which the same field holds.

## Address translation

`if_stage` uses `mmu/immu` to translate the fetch PC into the physical
addresses of the window's two words, with a fault flag for each word. In Bare
mode and in M-mode, word 0 takes the low `PhysAddrBits` bits of the PC. Word 1
uses the next aligned word address, wrapping at that same width. Both addresses
are available combinationally, and the Bare PMA checks use the full XLEN
address.

Under Sv39, `FETCH_PAGE_KEYS=2` keeps a primary window and a saved
window. Both compare the full virtual page and share a privilege and ASID.
The saved window supplies a page only when its PMA tier matches that of the
primary window's word 0, so a move to the other tier takes a capture.
With capabilities, the hart uses this registered primary tier for
translated word 0 while the IMMU selects the physical page. It decodes
the presented physical address in Bare mode or when the cached region
ends partway through a page. The tier is valid even on a miss. The
translation and fault checks still determine whether the fetch can proceed.
A hit takes the live page offset without a bubble. A window crossing a
4 KiB boundary also requires the exact starting PC, including the parcel
offset. A miss takes one capture cycle and can need another for the next-page
sample. An ITLB miss stalls IF until the walk returns.

The primary tracks the walk. The three low virtual page bits select the
address payload in parallel with the full tag checks. Two pages whose
numbers differ by a multiple of eight share a bank. Capturing either one
replaces the other, even if the displaced page was used last. Otherwise
the most recently used window survives a miss to a third page.
Recapturing a crossing replaces the key for its own page. The saved
window holds the joined physical pages and both fault verdicts. Refused
walks stay on the primary and fault memo paths. `FETCH_PAGE_KEYS=1` keeps
just the primary.

A privilege change, deactivation, full flush or translation invalidation
discards both old results. This includes every satp access and all
SFENCE.VMA and SINVAL.VMA filters. The ITLB still applies the requested
ASID, global and address filters. SUM and MXR affect data accesses only.
Fetch requires execute permission and a matching U bit.

Each ITLB entry checks fetch permissions, PMA and the superpage successor
before winner selection. The
instruction-side instance disables unused data permission and PMA verdicts.
Walk responses supply a separate successor candidate. A window within one page
uses word 0's physical page and faults for both words.
The word-1 address uses the sampled next-page VA on a fault from the separate
page lookup. A captured selector chooses that address. The primary
window's word-1 page is captured as the hit's stored PPN bits and its superpage size,
and the sampled next-page VA supplies a superpage's low page bits when the
address is read. The first-word fault is the last verdict the ITLB settles, so
the registers that take it on a capture (word 1's fault and its cause, the
VA-placeholder select and the neighbor-miss flag) form their clear, capture or hold choice,
the crossing and the next-page verdict first, and take the first-word fault
and the superpage successor in one final LUT each.

On Sv39 issue the data MMU compares the address base and offset with all
16 DTLB tags. For each nine-bit VPN field the stored tag determines the
carry required at every bit. Adjacent carry checks run in parallel, with
one shared carry into each field. The leaf level selects which fields must
match. The lowest matching slot has the same priority as the S1 lookup.

The bypass checks sign extension in parallel with the tag comparisons.
For each possible sign, the two operands determine what carry each high
bit needs and what it passes to the next bit. The sign bit of the sum
selects the result, so the check can finish before the upper sum bits.
A capability refusal independently blocks the bypass.

On Xilinx the two matches in each pair select the clean and device verdicts
in one LUT each. The IO bit follows the PPN in parallel with these checks.

A clean, uniform hit enters S2 directly if the skid is empty and S1 is
empty or killed. Its PPN comes from the winning entry, with VPN offset
bits substituted for a superpage. S2 captures three groups of PPN candidates,
the S1 result and a one-hot choice together, then selects the PPN from those
registers in that same cycle. This preserves the one-cycle bypass and all
output payloads, including cycles without a valid result. Permission or PMA refusals, mixed
superpages, noncanonical addresses and trapping misalignment resolve in
S1. A refill on the issue edge also sends the operation through S1 so it
sees the replacement. Translation invalidation suppresses direct hits.

Each entry stores load and store permission for the effective data
privilege, SUM and MXR. The live ASID selects local and global entries.
A permission-context change suppresses direct hits until the next edge
refreshes the verdicts. A fill registers its permissions and PMA together.

S1 checks PMA at the translated 4 KiB page base. Every 4 KiB entry therefore
qualifies its registered device and atomic flags for the whole leaf. A superpage
qualifies when no data PMA or uncached-alias boundary lies inside its physical
range. A superpage containing a device window and an unmapped page has its
whole-leaf flag clear. Both interfaces report PPN bits above the physical
width separately from the PMA flags.

The issue VA is the base-plus-offset sum. The lookup stage's advance, which
depends on the DTLB hit, and the skid choice for the lookup stage each select
between a held VA and that sum in one LUT per bit after the full sum, so
neither enters the adder's operands.

The 16-entry ITLB and the data side's 16-entry DTLB share one read-only
page-table walker in `cpu_ooo`. Inside `dmmu.sv`, a 2-way, 128-set (256-entry,
1 MiB) distributed-RAM S1 4 KiB translation cache sits alongside the DTLB on
the S1 lookup stage. Clean 4 KiB leaves returned by the walker can fill the
DTLB and enter the S1 cache one cycle later. Invalidation blocks capture of a
new S1 fill. A captured fill writes with its saved ASID unless
`i_tlb_flush.en` cancels the write. A leaf evicted from the 16-entry DTLB
can resolve in S1 with live permission and Svpbmt/PMA checks, without
requesting the L2 TLB or walker. Such a hit writes the leaf back into the
DTLB on the next cycle, so the page's later accesses take the issue bypass
again and its stores the early address lookups, which read only the DTLB.
The refill takes the DTLB's install port for that cycle (a walk
response arriving then is for an operation already killed and can still
fill the S1 cache). An invalidation, flush or ASID change in that cycle
drops the refill into the DTLB. Selective page flushes
clear the addressed set; ASID-only and full flushes clear the S1 cache valid
bits in one cycle. `walk_request_select` picks the requester from
registered state: the data side while its S1 holds an op without a walk, the
instruction side otherwise. An instruction request that the data side turned
away, in a cycle where the port was ready and the data op did not ask, goes
first on the next ready cycle if it is still waiting.
`test_data_walk_train` checks 2,048 consecutive
accepted D walks followed by one idle-select handoff across stalls; in `cpu_ooo`,
the single-outstanding page-table walker lowers `i_ready` after each miss,
`dmmu` asserts `o_walk_hold` only once per `S1` miss until accepted (`s1_walk_asked_q`),
and finite ROB/LSQ capacity bounds concurrent data ops while an `S1` hit, fault,
or kill drops `i_d_valid` and—when the data side is selected and the shared port
is ready on that cycle—grants instruction priority for a waiting `I` request on
the next ready cycle.
The misaligned-access engine (`MISALIGNED_HW=1`) and vector head translator
(`VECTOR=1`) run at the ROB head and each have their own input to the shared
L2 TLB and walker. When `walk_hold` is clear, `cpu_ooo` gives priority to a
misaligned-access request, then to a vector head request, then to the output
of `walk_request_select`. The walker leaves PTE writes to software (Svade).
A leaf with A=0, or a store to a leaf with D=0, raises a page fault. SFENCE.VMA,
`satp` accesses, and `mstatus` writes that change MPRV (or MPP under MPRV)
discard any walk in flight and clear the walker's pointer cache. The
"Address-space IDs and SFENCE.VMA" section below describes which TLB entries
they remove.

A 4-way, 512-set second-level TLB (`l2tlb.sv`, 2,048 entries, 8 MiB of 4 KiB
pages, block RAM) sits between the shared request port and the walker. While
idle with no real walk request, `cpu_ooo` drives a speculative pre-read from
the registered fetch PC. When the following cycle's walk request matches that
pre-read's VPN and ASID, a hit answers one cycle after the request fires and a
miss reaches the walker on the request cycle itself; otherwise a hit answers
two cycles after the request fires and a miss reaches the walker one cycle
later. The request port is ready again on the registered hit-response cycle so
the next lookup or speculative pre-read starts without a bubble. It stores the
clean 4 KiB translations that the walker returns. Clean 2 MiB and 1 GiB leaves
go to a 32-entry fully associative superpage side array beside it
(`SP_ENTRIES`): tags, ASIDs, global bits and levels in flops, compared
level-masked in the same cycle as the block RAM ways, and PPNs and permissions
in distributed RAM, read in the same compare cycle, so a superpage hit has the
same latency as a 4 KiB hit for any page of its region. Neither array holds
negative entries, so once the store has drained, the next walk sees a PTE
that changed from invalid to valid without SFENCE.VMA (Svvptc). SUM and MXR
stay out of the entries, so toggling them needs no flush. `cpu_ooo` takes
`L2TLB_SETS` (0 removes both arrays; any other value must be a power of two of
at least 2, as must the way count).

### Address-space IDs and SFENCE.VMA

`satp.ASID` is nine bits wide (ASIDLEN = 9): writing all ones to the field and
reading it back, the way Linux probes it, returns `0x1FF`. Every L1 and L2 TLB
entry carries the ASID it was installed under and the leaf's global bit (the
walker ORs the bit over the levels it descended). A lookup matches an entry of
its own ASID, or a global entry under any ASID.

- A `satp` write that changes the ASID leaves every entry in place, so a
  context switch between two address spaces whose pages are resident walks
  nothing. The walker's pointer cache is untagged and still empties.
- A `satp` write that changes the root under the same ASID flushes every
  entry, for software that never assigns ASIDs. An `mstatus` write that
  changes MPRV (or MPP under MPRV) flushes every entry.
- SFENCE.VMA reads rs1 (the virtual address) and rs2 (the ASID) exactly as the
  privileged spec defines. rs1 = x0 and rs2 = x0 flush everything; rs1 only
  flushes the entries covering that page in every ASID, global included;
  rs2 only flushes the entries of that ASID that are not global; both flush
  the non-global entries of that ASID covering that page. A superpage entry
  covers every page it maps.
- The operands travel with the SFENCE.VMA: dispatch tags the instruction with
  which registers are not x0, the MEM_RS holds it for rs1 and rs2 and hands
  both to the ROB when it issues, and the ROB serializer keeps the instruction
  at the head until they have arrived. The ROB exports the head's filter for
  the length of the SFENCE window.
- In the second-level TLB, a page flush (with or without an ASID) reads one
  set, an ASID flush without a page scans all 512 sets, and flush-all clears
  the valid bits in one cycle. The superpage
  side array applies the flush's filter to all its entries in the flush's
  first cycle; a page flush removes the superpage whose region holds the page.
  While a flush runs the arrays accept no request.
- Svinval's `sinval.vma` shares the `SFENCE_VMA` operation, selective VA/ASID
  filter, serializer drain and U-mode/`mstatus.TVM` check; `sfence.w.inval`
  and `sfence.inval.ir` decode as `FENCE` in M and S modes (regardless of
  `mstatus.TVM`) and raise illegal-instruction in U-mode through ID's
  registered `i_priv_is_u` gate.

Svnapot. A level-0 leaf with N (bit 63) set and PPN[3:0] = 1000 maps a
64 KiB range. The walker replaces PPN[3:0] with VPN[3:0] and returns the
requested 4 KiB page; both TLB levels store it as a level-0 entry. Every
other encoding with N set is a page fault, including non-leaf pointers and
superpage leaves. A range update requires fences covering all sixteen
pages, or an address-space fence. One address fence removes the named
page's entry with the usual ASID and global filters. The walker reads the
requested PTE slot and does not compare the range's other PTEs. A clear A
bit faults the walk; a clear D bit faults a store at the requesting MMU.
The hardware does not update either bit.

Svpbmt. The walker checks a leaf's PBMT field (PTE bits 62:61) against
`menvcfg.PBMTE`, sampled when the walk starts: with PBMTE clear any nonzero PBMT is a
page fault, and with it set PBMT 3 in a leaf and any nonzero PBMT in a non-leaf are
page faults. Set bits in 60:54 also cause page faults except for bit 58 in RVY leaves and bits 57:55 in RVY leaves with `mstatus.YRGE=1`. An NC or IO leaf over
cached DDR answers the PPN of the uncached alias of DDR after any Svnapot
PPN substitution (riscv_pkg "Svpbmt":
bit 30 for 1 GiB of DDR, bit 32 for the 2 GiB window of the VCU118 map,
and bit c for a 2^c-byte window of c >= 32, which leaves its top 2 GiB
without an alias and makes an NC or IO leaf there an access fault). DDR
windows below 1 GiB and custom maps disable the alias. The walker refuses an
NC or IO leaf if any part overlaps DDR without an alias, the alias window
itself or, at 2 GiB, the addresses between DDR and the window.
This includes a 2 MiB or 1 GiB superpage beginning below a relocated DDR
window, since a single TLB entry would authorize every page in the leaf.
Svnapot still installs only the requested 4 KiB page. Page-permission faults
take precedence over this PMA refusal. Device mappings outside those ranges
are unaffected. The alias window is not in the PMA map: an untranslated
access there, or a leaf of any PBMT whose own PPN is there, is an access
fault. An NC or IO leaf over DDR that the walker moved into the window is a
device page in the DTLB's per-entry checks and the walk-response checks, so
the DMMU classifies the op MMIO, and the load queue's PMA check accepts the
window for MMIO entries. NC/IO loads over the DDR alias or low BRAM issue at the
ROB head and bypass L0, L1D and store forwarding. Every NC or IO data
access, scalar or vector, leaves the core with Device attributes
(`AxCACHE=0000`) and its own byte address and size. The physical address
selects them for the DDR alias. Low BRAM is Normal memory by address, so
the MMIO bit that travels with a scalar load or store, or the page class
of a vector beat, selects them there. IO is non-idempotent
even when backed by RAM. The DMMU selects the IO bit with the translated
PPN, including on a direct DTLB hit. The LQ carries that bit in the read
kind. The router parks IO loads until older committed stores drain and
the [interrupt shield](tomasulo/load_queue/README.md#device-read-interrupt-shield)
is active. An interrupt or debug halt can cancel a parked request before
acceptance. After acceptance, the trap unit waits for the IO load to retire.
NC memory reads can issue immediately and replay on return from a trap or
debug halt. Both scalar queues hold NC/IO accesses behind every older live vector memory
owner, including a cached backing range with a different PPN. Younger vector
entries do not hold an older scalar access.

Store completion depends on the physical region, not on the attributes or
the page type. DDR alias stores wait for
the bus response. With `CACHE_NORMAL_MEMORY` enabled, plain scalar NC and IO
stores to write-through BRAM can retire before the response. A late SLVERR
or DECERR stops the hart with a sticky fatal error at the physical address.
The adapter retains the write and a following fence cannot retire. Stores to
the debug pages and physical devices remain precise regardless of PBMT.

Each DDR alias access bypasses the hart's private data caches. The SoC sends
a single AXI beat at the real DDR address and original access size through
the coherent DMA port. The home probes L1D and merges dirty data.
The bridge translates `AxCACHE=0000` into the `non_alloc` placement hint.
A streaming miss installs the line in L2 way 0
unless a new hit pins that way in the same set and a retry uses normal
replacement. A hit can use any resident way. On systems with a coherent DDR
cache, CPU and device accesses to DDR share L2. Non-cacheable and I/O reads
of DDR can still hit there. Consequently, two loads separated by
`fence iorw, iorw` each reach the home, but only the first needs an external
DDR read if it fills a cold line that stays resident; software cannot use an
NC or IO mapping of DDR to bypass L2 straight to DRAM, and NC/IO stores or
coherent device writes can remain dirty in L2 until written back. Every
permitted `cbo.inval` therefore executes as `cbo.flush` at every privilege
so an invalidation never discards those writes. Switching
between cacheable and uncached views still requires the Svpbmt sequence
`fence iorw, iorw; cbo.flush; fence iorw, iorw`, with the flush naming that
location.

The walk response carries the field (`ptw_resp_t.pbmt`). The second-level TLB
(4 KiB array and superpage array), the DTLB and the ITLB store it and return
it on a hit. Over low BRAM, which has no alias, the DTLB's per-entry checks
and the walk-response checks apply the field: the page is MMIO and refuses
AMOs. AMO, LR, SC and `cbo.zero` on an NC or IO page
are access faults, and so is an instruction fetch (PMA overrides the Svpbmt
chapter permits). The walk cache holds only pointers, whose PBMT field must be
zero.

With RVY, capability loads and stores can use cached DDR and low BRAM, and
capability atomics only cached DDR. On device memory and on NC or IO pages they
raise an access fault, with cause 5 for a load or `LR.Y` and cause 7 for a
store, `SC.Y` or `AMOSWAP.Y`.

With the misaligned-access engine, a misaligned load or store to a permitted
NC/IO DDR page raises an access fault (cause 5 or 7). The X3 and VCU118 maps
have an uncached DDR alias. Misaligned NC/IO accesses to low BRAM or mapped
device registers raise an address-misaligned exception (cause 4 or 6). Vector
loads and stores follow the same NC/IO rules per element.
Without the engine, otherwise permitted scalar NC/IO loads and stores trap
for misalignment after translation.

The walker keeps a walk cache of upper-level pointers: 16 level-1 pointers
(the level-0 table of a 2 MiB region) and 4 root pointers (the level-1 table
of a 1 GiB region). A walk looks both up in one registered cycle and starts
at level 0 or level 1 on a hit, so it makes one or two dependent line reads
instead of three. Only a valid non-leaf PTE that a walk descends through fills
it; an invalid or faulting PTE never does (Svvptc), and the walk invalidate
empties it. The cache is on the miss path only. The data MMU stores no
refusals, and an operation takes one only from a walk it requested itself
(`s1_walk_asked_q`). A refusal read for a flushed operation leaves a later
operation on the same page in `S1`, still asking for its own walk, because a
store between the two may have made the PTE valid. A clean leaf read for the
flushed operation does resolve the later one. The instruction MMU expires
its fault memo and completed registered refusals every 64 clocks, so wrong-path faults
cannot retain invalid PTEs indefinitely. Full flushes drop verdicts even
when a response arrives on the flush edge. A clean retarget captured exactly
as an old refusal expires retries one clock later; held clean translations
remain valid. A known first-word fault completes a crossing window
without waiting for a missing neighbor, so slow refused walks cannot
alternate indefinitely as negative-cache entries expire. A partial result is
not expired, preserving a first-page response that arrives on the expiry
edge beside a warm faulting neighbor. The [RTL overview](../../README.md) lists the supported
page sizes, and the [cache README](../../lib/cache/README.md) describes the
walker's port into the cache hierarchy.

### Ordering page-table stores

Software must execute SFENCE.VMA between a store to a PTE and an access that
needs the new value. A page-table walk is an implicit read, and the privileged
specification does not order implicit reads with the hart's own earlier
stores. The data and instruction MMUs request a walk for a miss without
waiting for older stores to leave the store queue, so the walk can read the
PTE as it was before the store. The access then uses the old translation or
takes a page fault, and the specification allows both. SFENCE.VMA waits for
committed stores to drain, discards any walk in flight and the TLB entries it
names, and refetches the instructions after it, which therefore see the new
PTE. The Svinval sequence `sfence.w.inval`, `sinval.vma`, `sfence.inval.ir`
orders them the same way.

Svvptc removes the fence for one change only: a PTE that goes from invalid to
valid becomes visible to later walks within a bounded time. An access right
after the store can still take a page fault, so the handler must retry it. A
trap waits for committed stores to drain, and nothing keeps the refusal across
it, so the first retry reads the new PTE (`asid_test` allows one fault). Every
other translation-affecting change whose new value must be observed needs the
fence.

The vector head translator and the misaligned-access engine do wait for older
stores before they walk. Software must not rely on that.

## Misaligned accesses

`misaligned/ma_engine.sv` performs one misaligned plain load or store in
cacheable DDR as one or two 32-byte sector transactions. `cpu_ooo`
instantiates it when the `MISALIGNED_HW` parameter is set. The parameter
defaults to 0 at the core and requires the cached tier. The X3, VCU118 and
simulation builds enable it by default.
FROST uses the lower alignment priority allowed by the privileged ISA
(synchronous exception priority table). For scalar loads, stores, LR, SC and
AMOs, translation and page permissions take precedence over physical access
checks, which take precedence over alignment. For example, a denied Sv39
leaf raises cause 13 or 15. A permitted leaf naming an unmapped address
raises cause 5 or 7, as it would in Bare mode. Both cases report the
original effective address. Without the engine, an otherwise permitted
misaligned access raises cause 4 or 6.

With the engine, a plain load or store whose address-misaligned exception
reaches the ROB head is an assist. LR, SC and AMOs keep the exception, and
so does any access in Debug Mode, which parks as before. The
trap unit takes an assist like a memory replay, without CSR effects: it
flushes the pipeline, redirects fetch to the instruction after the access and
starts the engine with the head's address, size, sign, register numbers and
FP flag. While the engine runs, dispatch is held, so nothing younger enters
the ROB, and interrupts and halt requests wait behind the same shield as an
AMO. The engine reads a store's data through an extra read port on each
register file, translates through the page-table walker when translation is
on, and makes its sector requests on the hart's line client. A load's result
is written through commit port 0, one cycle after completion, and the access
counts as one retired instruction (`minstret` and a single step). Half- and
single-precision FP loads are NaN-boxed to 64 bits; FP stores transfer the
low bits for their access size. If a part faults, the engine's exception is taken as the instruction's own, with its
cause and trap value, and `mepc` or `sepc` holds the access's PC.

The engine waits for older vector memory work before it uses the shared line
client. The registered owner selects its requests before the first sector
issues. A simulation check pairs each accepted engine request with a request
of the same identity at the shared port.

An access is split at the first sector boundary it crosses. `ma_pkg` checks
each part in architectural order: page fault, then access fault (a physical
address outside the map), then region. Only cached DDR is served; another
mapped region gives the address-misaligned exception. The lower part's
verdict is decided first. The trap value is the original virtual address,
except for a page or access fault of the upper part, which reports the upper
part's first byte (the page base when the access crosses a page). The engine
issues no memory request until both parts have passed, so a faulting store
writes nothing. It then issues the lower sector's request before the upper
one and waits for both responses. A load response error gives a load access
fault whose trap value is the first byte of the lowest failed part: the
original virtual address when the lower part failed, otherwise the upper
part's first byte. A store response error and a hart stop are terminal at
once, with no further request. A failed write sets `o_fatal_error` and records
the failing sector's physical base from the response identity until reset,
even if the hart stops on the same edge. A hart stop alone leaves the flag
clear and makes even an idle engine busy until reset. The registered dispatch
hold samples the stop on the same edge as the engine, so neither dispatch
slot allocates in that terminal state.
`hw/rtl/lib/line_align.sv` moves the access between register order and the two
sectors.

A fatal stop holds dispatch, issue, commit, the front end, interrupt entry,
and debug halt in every configuration, with or without the misaligned-access
engine.
Frontend admission uses a local copy of the stop and closes one clock later.
A halt or step request after the stop is ignored, and the debug module reports
the hart as unavailable until the reset that clears the stop. An exception
latched in the cycle before the stop may still enter its handler state once;
nothing retires and no new data-side request leaves the hart afterwards.

## Debug Mode

FROST implements Debug Mode from the RISC-V Debug Specification 0.13.2. The
[RTL overview](../../README.md#debug) describes the debug module and its JTAG
transport. Inside the CPU the work is divided like this:

| Module | Debug Mode role |
|--------|-----------------|
| `csr/csr_file.sv` | Holds `dcsr`, `dpc`, `dscratch0`, `dscratch1`, and `ddata` (the debug module's data0/data1). On entry it saves `dpc` and `dcsr.cause`/`prv` and switches to M privilege; `dret` restores `dcsr.prv` and clears MPRV when returning below M |
| `control/trap_unit.sv` | Treats Debug Mode as a third trap target: halt requests and step completion (ahead of all interrupts), the debug module's `go` redirect, `ebreak` routing by `dcsr.ebreakm/s/u`, and re-parking without CSR side effects on any exception in Debug Mode. Masks M and S interrupts in Debug Mode and while a step is armed |
| ROB | Runs `dret` through the MRET path, and raises illegal-instruction for `dret` or a debug CSR outside Debug Mode |
| `cpu_ooo.sv` | The single-step engine, and the status the debug module reads (`o_debug_mode`, `o_dbg_parked`, `o_dbg_cmd_err`). BRAM stores reach the debug module from the memory side, where they are accepted |

When `EBREAK` or `C.EBREAK` traps to M or S mode, FROST records the
instruction PC in both `xepc` and `xtval`.

The core fixes `dcsr.mprven` at one and `stepie`, `stopcount` and
`stoptime` at zero. The counter inhibits still apply in Debug Mode.
Both WRS instructions and WFI retire as NOPs there.

Reset seeds the interrupt resume PC with `i_boot_addr`. A halt request
at reset release therefore saves the boot address in `dpc` before the
first instruction executes. A `dret` without a debugger edit resumes at
that first instruction.

A halt request can take priority over an EBREAK waiting for a store to
drain. The halt saves the EBREAK address in `dpc`, so resuming at that
address still executes the breakpoint.

A `dret` with `dcsr.step` set arms a single step. The first retirement after
that (a commit, an xRET, or a trap that does not enter Debug Mode) completes
the step, and the trap unit halts before the next instruction. While a step is
armed, commit is one-wide, and a `wfi` runs as a `nop`, so a step over the
instruction before a `wfi` halts at the `wfi`. Because trap entry presets the
interrupt resume PC to the trap target, a stepped instruction that traps halts
with `dpc` at the handler's first instruction, as the specification requires.

## AIA interrupt files

The machine and supervisor IMSIC files live beside the CSR file inside
`cpu_ooo`. Each has 63 identities and a registered MSI ingress. APLIC direct
lines pass through at reset. The CSR file implements Smaia and Ssaia,
including exact major-interrupt selection in `mtopi` and `stopi`, read-only
zero major priorities and `mvien`, and `mvip` aliases of software pending
bits. The Sscofpmf local counter-overflow interrupt (13) has the lowest
default priority in both; `mvip` bit 13 reads zero because `mvien` bit 13
does. The trap unit samples the locally enabled sources for each target
and registers one source, cause and vector offset per target. On the take
edge it rechecks that source's pending bit, enable and delegation. The
live check can cancel the take. Only the registered choice supplies the
cause and vector offset. The trap unit prepares both vector addresses
while it checks the sources. A single selection gives priority to debug,
then M, then S. With no ready interrupt, the entry address is the
exception target and the redirect can select an xRET address.

If the armed choice withdraws while another sampled source survives,
commit stays held and no head exception or xRET enters. The trap unit
registers the highest-priority survivor for the next cycle. Each further
withdrawal costs one cycle and removes at least one source from the same
set. A returning level cannot starve a steady request by rejoining that
set. If the set empties, only sources present in both the latest sample
and the current levels can continue the retry. Debug requests retain
priority, and the AMO and device-read shields still allow retirement.

The M priority block is sampled alongside the sources. An M request
already sampled blocks an armed S interrupt even while M arms. When the
last M source falls, S waits one cycle for the block to clear. If MTIP
first rises on the edge that would take an armed delegated STI over a
head ECALL, STI enters. MTIP participates at the next interrupt decision.

Progress assumes level-sensitive sources. If different M sources pulse
on alternate cycles with no overlap, every sample blocks S but no M
source survives to its take edge. That pattern can hold an armed S
interrupt until one M level persists or a sample has no M request.

The simulation watchdog checks for a take, raw head retirement, or withdrawal
of the armed request. It reports a stall on the 4,096th consecutive sample with
a live pick, the trap drain empty, and any admitted scalar, coherent,
misaligned or vector work serviced. A deferred atomic owes no result. After a
single step completes, the watchdog excludes the next scalar head, including
an atomic, while debug entry is pending. It samples service independently of
the shield outputs, so a shield left asserted after service can still time out.
With `FROST_SIM_ASSERTIONS`, the diagnostic follows the simulator's runtime
assertion setting. The device shield also has its own
[drain and service watchdog](tomasulo/load_queue/README.md#device-read-interrupt-shield).

The cycle after a CSR commit refreshes that sample before any M or S
interrupt can enter. Two kinds of updates need one extra cycle because
their interrupt lines are registered.

- After a write to `mireg` or `sireg` or a claim through `mtopei` or
  `stopei`, the IMSIC registers its new line. A newly enabled external
  interrupt can outrank a timer already armed at the same privilege.
- After a write to `stimecmp`, the timer registers the result of
  `mtime >= stimecmp`. The extra sample lets an enabled STIP outrank
  a simultaneous LCOFIP. The comparator runs continuously, so changing
  `menvcfg.STCE` only selects between this result and the software STIP
  bit and needs no extra cycle.

At CSR commit the core registers a dispatch hold for the entire refresh
if any source is pending. A level can first rise during
the refresh, even after an unrelated CSR. To cover that case the core
also reserves the cycle when a local enable is set or the CSR writes
`mie` or `sie`, provided the hart is below M or `mstatus.MIE` is set.
Status writes already cause a full flush. This keeps a younger atomic
operation from acquiring its interrupt shield ahead of the interrupt.

The trap unit checks the updated state during the refresh, including new
arrivals. Only its drain request extends the hold through arming and store
drain. Without that request the reservation costs at most one dispatch
cycle for ordinary CSRs and two for the updates above. The first cycle
overlaps register writeback when the CSR has a destination.
The refresh leaves the CSR's own retirement and the exception, debug and
xRET take paths unchanged.

The ROB samples indirect-access legality at allocation. Serialized
select writes prevent a younger access from using stale legality. The files
report `*topei` and their lines from their registers a cycle late. CSR commits
never come in consecutive cycles, which a simulation assertion checks, so
every CSR access sees the effect of the one before it.
See the [CPU interface](../../cpu_top/README.md#interrupt-and-debug-controls).

## State-enable CSRs

FROST implements Smstateen and Ssstateen v1.0 for M/S/U operation.
The [ratified specification](https://docs.riscv.org/reference/isa/v20260120/priv/smstateen.html)
and the [AIA access rules](https://github.com/riscv/riscv-aia/blob/main/src/CSRs.adoc#access-control-by-the-state-enable-csrs)
define the following fields. All eight registers reset to zero.

| CSR | Address | Writable mask | Controlled state below M |
|---|---|---|---|
| `mstateen0` | `0x30C` | `0xDC00000000000000` | SE0 (63): `sstateen0`; ENVCFG (62): `senvcfg`; CSRIND (60): `siselect` and `sireg`; AIA (59): `stopi` and indirect priorities; IMSIC (58): `stopei` and indirect interrupt-file registers |
| `mstateen1` | `0x30D` | `0x8000000000000000` | SE1 (63): `sstateen1` |
| `mstateen2` | `0x30E` | `0x8000000000000000` | SE2 (63): `sstateen2` |
| `mstateen3` | `0x30F` | `0x8000000000000000` | SE3 (63): `sstateen3` |
| `sstateen0`–`sstateen3` | `0x10C`–`0x10F` | `0` | No implemented user state requires these enables |

With RVY, bit 3 (TIDC) of `mstateen0` and `sstateen0` is also writable.
Below M, `stidc` and `utidc` need `mstateen0`.TIDC, and `utidc` in U-mode
also needs `sstateen0`.TIDC, which reads zero while `mstateen0`.TIDC is zero.

All other bits are read-only zero. In state-enable register 0, C (0) has
no custom state accessible below M: profiling CSRs require M and `ddata`
requires Debug Mode. FCSR (1) reads zero because `misa.F=1`; F/D use FS,
and V uses VS. JVT (2), CTR (54), SRMCFG (55), P1P13 (56) and CONTEXT (57)
read zero because Zcmt, Smctr/Ssctr, Ssqosid, H and Sdtrig are absent.
Reserved bits read zero, including the entire remaining contents of
registers 1–3. The upper halves of the S views read zero. RV32 high-half
addresses and every `hstateen` address are absent and trap in every mode.

Each SE bit is writable even though its matching S view contains no
writable fields. This allows firmware to grant S access without emulation.
A clear controlling bit raises illegal-instruction on both reads and writes
from S; U cannot access any of these privileged CSRs. M access bypasses the
state gates. Every `sireg` access requires CSRIND; selectors `0x30`–`0x3F`
also require AIA and `0x70`–`0xFF` also require IMSIC. Reserved selector
checks apply. The enables control CSR access, preserving stored state and
interrupt delivery when access is denied.

Machine firmware must enable the state it grants S before entering S.
The pinned OpenSBI probes Smstateen/Ssstateen and initializes the applicable
controls. CSR serialization prevents younger accesses from using the old
gates; allocation legality records traps before retirement. State-enable
writes use the CSR sequence without a translation flush.

`ssstateen_test` checks reset, every bit and write form, all M/S/U access
combinations, independent SE gates, AIA selectors, absent H/high halves,
trap values and denied-write effects. It leaves every machine enable set
so the second reset run checks that hardware clears them. The saved TestRIG trace
`verif/testrig/traces/ssstateen.S` compares the state modeled by Sail;
AIA-specific masks and accesses are covered by the CPU application because
Sail lacks AIA. S and U probes check FCSR access with the machine enables clear.

## CSR reset and write choices

FROST starts in M with FS Initial, VS Off, MIE and MPRV clear, and
`mcause` zero for every reset source. The `misa` CSR accepts writes and
keeps its build-time value. With RVY, `misa.Y` reads one. Zyhybrid keeps
`misa.C` set because Integer Pointer Mode provides compressed floating-point
transfers (Zcd). In Capability Pointer Mode the same encodings transfer
capabilities. Zca and 16-bit instruction alignment apply in both modes.
Both counter-enable registers reset
to `0x7ff`, `mcountinhibit` to zero and `stimecmp` to all ones.

| Field | FROST readback |
|---|---|
| `mstatus.MPP`, `dcsr.prv` | Encoding 2 writes U |
| `mtvec`, `stvec` | Keep BASE and bit 0, clear bit 1 |
| `mepc`, `sepc`, `dpc` | Keep bit 1, clear bit 0 |
| `medeleg` | Writable mask `0xb3ff`. Bit 0 is writable even though IALIGN=16 precludes instruction-address-misaligned traps |
| `mideleg` | Writable mask `0x2222` for supervisor interrupts and counter overflow |
| `sip` | Only delegated bits are visible. SSIP and LCOFIP are writable when delegated. STIP and SEIP are read-only |
| `mip.SEIP` | Reads include the external signal. Set and clear instructions modify the software bit alone |
| `mcause`, `scause` | Keep all 64 bits on a software write, even for codes the hart never raises |
| `mtval`, `stval` | Keep all 64 bits on a software write, including noncanonical addresses |
| `satp` | Bare and Sv39 keep the low nine ASID bits and all 44 PPN bits. Software must write zero for Bare. Other MODE values leave the entire CSR unchanged |
| `miselect`, `siselect` | Values above `0x1ff` read back as `0x1ff` |
| `menvcfg.CBIE`, `senvcfg.CBIE` | Writing `10` stores `00`; `01` and `11` read back as written. Every permitted `cbo.inval` executes as `cbo.flush` at every privilege |
| `senvcfg.PMM` | `00` disables masking, `10` masks seven bits and `11` masks sixteen. Writing `01` keeps the previous field value |
| `mhpmevent3` through `mhpmevent10` | An unsupported event code reads back as zero. OF and the M, S and U inhibit bits remain writable |
| `vtype` | Bit 63 and bits 7:0 hold the base vector fields. With [matrix state](vector/README.md#integrated-matrix-extension-switches-and-vtype-state) enabled, bits 62:60 depend on SEW and bits 59:57 hold the format controls. Setting `vill` clears all other bits |

## CSR writes

CSR instructions execute one at a time at commit, sequenced by the ROB
serializer (see the [ROB README](tomasulo/reorder_buffer/README.md)). A CSR
commit never coincides with a trap or xRET, and `cpu_ooo` sets `csr_file`'s
`COMMIT_EXCLUDES_CONTROL_TAKE` so the CSR file can rely on that and drop take
priority from its write paths; simulation assertions in both modules check the
rule. Trap entry updates the CSRs through one-hot enables from `trap_unit` (an
M-side save, an S-side save, or Debug Mode entry), which it builds beside the
take decision rather than from it.

A write to `fflags`, `frm`, or `fcsr` sets `mstatus.FS` to Dirty even if
the stored value stays the same. CSRRS and CSRRC with `rs1=x0`, and CSRRSI
and CSRRCI with a zero immediate, read these registers and preserve FS.
When FS is Off, accesses to all three registers trap.

Fetch translation is registered from the next `satp` mode and privilege,
so it changes on the same edge as a CSR write, trap or return. In the integrated
profile, the CSR file prepares that complete flag for MRET, SRET and neither
return, then selects with the return inputs while preserving write, debug
and trap priority.

A CSR instruction that accesses `satp`, or writes `mstatus` or `sstatus`, can
change address translation or `mstatus.FS`, which ID's decode reads, so
everything after it must be refetched under the new state. The ROB serializer
waits for committed stores to drain and then retires the CSR. The write lands
in `csr_file` the next cycle, from the registered commit bus, and a full
pipeline flush follows one cycle after that. It is the same FENCE-class flush
that FENCE.I uses, so it also drops the fetch provider's buffered lines. Across those two cycles `cpu_ooo` blocks trap,
Debug Mode, and xRET takes and ignores exceptions, so no younger instruction
can overwrite the CSR write or act on the old translation. Separately,
`csr_file` raises a one-cycle translation-changed pulse (it suppresses direct data
hits, clears the instruction result and discards the walker's walk) for every `satp` access, and
for an `mstatus` write only when MPRV changes (or MPP while MPRV is set). A
second pulse asks the TLBs to drop every entry when the `satp` root changes
under the same ASID, or MPRV changes. SUM and MXR changes keep the TLB entries
resident. Each data lookup applies the live SUM, MXR and effective privilege
to the raw leaf permissions. The DTLB qualifies its registered permissions
with the same context. Linux toggles SUM around every user copy, so this keeps
both TLBs warm across syscalls.

Ssnpm uses `senvcfg.PMM` for effective scalar U-mode data accesses, including MPRV
with MPP=U, unless MXR is set. The field supports PMLEN 0, 7 and 16, resets to
zero, and preserves its value on a reserved encoding. SUM does not select the
masking mode. A `senvcfg` write captures the legalized PMM in the registered
mode on the write edge, before a younger store can allocate an early address.
Writes to mstatus or sstatus, traps, xRETs and debug transitions flush the
pipeline while the mode updates. An assisted misaligned access receives the
exact transformed address so that its faults and split parts use the same
address interpretation. The trap unit latches a data fault's address before
the transform, together with the mode and translation state, and applies the
transform to the latched value. The vector head unit applies the exact
transform (sign extension under Sv39, zero extension under Bare) to each
vector element address after the element-address addition, and to the first
and last byte of a span, before translation; a vector memory
fault's xtval is the transformed address.

Both designs implement `senvcfg.PMM`. With RVY, pointer masking applies to
accesses made in Integer Pointer Mode. Capability Pointer Mode ignores it.
`csr_file` registers the masking mode off for Capability Pointer Mode, together
with the pointer mode itself, which changes only at a full flush. The `ddc`
check, address validity included, is made on the transformed address, and a
CHERI load or store fault reports it, as the riscv-cheri draft proposes (its
pointer-masking text is not ratified). Without translation the masked address
space ends at 2^57 or 2^48 bytes; an access that runs past that end is within
infinite bounds only, as one that runs past 2^64 is without masking. The vector
head checks each field of a segment on its own there.

## Vector state

With `VECTOR=1`, `csr_file` holds the vector state: `mstatus.VS` (bits 10:9,
with its `sstatus` view), `vstart`, `vxsat`, `vxrm`, `vcsr`, and the read-only
`vl`, `vtype` and `vlenb`. VS resets to Off and has the four FS states. While it
is Off, the ROB marks every vector CSR access illegal at allocation; writing
`mstatus` or `sstatus` is followed by the full flush described above, so no
younger instruction keeps a legality decision made under the old VS. A write
to `vstart`, `vxsat`, `vxrm` or `vcsr` sets VS to Dirty, and SD is set while
FS or VS is Dirty. A read that does not write, such as `csrr`, leaves VS
unchanged. `vstart` keeps log2(`VLEN`) bits, `vlenb` reads `VLEN/8`, `vl` resets
to 0 and `vtype` to vill.

`vsetvli`, `vsetivli` and `vsetvl` configure the vector unit. While VS is
Off (always, with `VECTOR=0`) ID decodes vector instructions as illegal.
Configuration instructions dispatch in slot 1 only and go to MUL_RS,
which issues them through its divide gate to the vector-config unit
(`vector/vec_cfg_unit.sv`) in the muldiv shim. The unit computes the new
`vtype` (vill for a reserved or unsupported type), VLMAX and `vl`. The
result is `min(AVL, VLMAX)` for an immediate AVL or a nonzero `rs1`. With
`rs1 = x0` and a nonzero `rd`, the register forms request VLMAX. The unit
returns `vl` to `rd` on CDB slot 5. The wrapper keeps the result per ROB tag.
When the instruction retires (never beside a second instruction), the CSR
file installs `vtype` and `vl`, clears `vstart` and sets VS to Dirty.
With matrix state (the default at all three vector widths), register-form `vsetvl` also accepts
bits 62:57 of the requested type. The wrapper carries a write indicator
and the three stored format bits to retirement. The tracker needs only
the low eight bits and `vill` for speculative register group checks.
With both registers `x0`, the instruction preserves `vl` when the old type
is valid and VLMAX stays the same. The ISA reserves this form if `vill` was
set or VLMAX changes. For a supported new type in this form, FROST clamps
the previous `vl` to the new VLMAX.
For ordinary AVL requests in the ISA's flexible middle interval, FROST
grants VLMAX.

The vector integer and floating-point instructions listed for `vec_engine`
below also execute. ID decodes them as `VARITH` (or `VARITH_X` with an
x-register scalar operand), which dispatch sends to INT_RS only to hand the
scalar operand to the ROB, or as `VARITH_F` with an f-register scalar operand,
which uses FP_RS to capture its scalar operand; `vfmv.f.s` is `VTOF`. OP-VE element
groups are `VARITH_C` and Zvvm matrix multiply-accumulate ops are `VARITH_M`;
neither takes a scalar reservation station. Legality
that depends on `vtype` (vill, register-group alignment, mask-destination
overlap, a masked write of v0) is decided at allocation from the `vtype` in
effect at that point, which a tracker beside the rename checkpoints keeps
(vector arithmetic waits at dispatch while a register-form `vsetvl` leaves it
unknown). Configuration allocation restarts the three-cycle wait for an
empty configuration pipeline before the registered ROB in-flight indication
arrives. The tracker reloads architectural `vtype` only after that wait,
allowing the retiring CSR update to arrive. A simulation check records the
tracked `vtype` at the allocation of each vector arithmetic instruction, including
cryptographic groups, and each vector-to-scalar instruction and requires the CSR file's
`vtype` to equal it when the instruction retires.
`vector/vec_dispatch_legality.sv` evaluates the EEW, EMUL, alignment and
overlap rules (`vector/vec_arith_legality.sv`) for the instruction at the
decoded queue's head under the tracked `vtype`, from the queue's registered
head shadow and the tracker's registers into one register. An instruction of
the vector arithmetic opcode other than a configuration instruction (the
integer, carry-less multiply and floating-point families, `vmv.x.s`, `vcpop.m`, `vfirst.m`,
`vfmv.f.s`, and encodings that decode rejects) and OP-VE wait one cycle at the head
for that result, and dispatch
takes it into the allocation's illegal-instruction check. Scalar instructions
and vector loads, stores and configuration instructions do not wait, and the
decode stages and the queue are those of a build without the unit, except that
only `VECTOR=1` decodes the floating-point, packed dot and crypto forms. Only the
floating-point forms count as FP instructions. The queue head registers the
restart classes with arithmetic legality. For a vector build, the queue also
samples four reservation station selects on the same edge as the head control
fields. Paired dispatch uses those selects when it checks station capacity
before saving a rename checkpoint.
In dispatch, configuration has already bounded `vl`. The remaining checks
use bit tests. Register groups are 2-bit size codes from tables of LMUL and SEW, alignment is a test
of a register number's low bits, and two aligned groups overlap exactly when
their register numbers agree above the larger group's size. Without the unit,
dispatch uses the four LMUL classes of `vector/vec_lmul_legality.sv` that the
queue carries, and ID rejects every OP-V instruction anyway.
Sources that overlap at different element widths are reserved; this includes
using v0 as both a mask and an integer or floating-point data source.
Widening multiply-accumulate, integer or floating point, also reads its old
double-width destination, so a narrow source may not overlap that
accumulator.
The tracker also checkpoints whether
`vstart` is nonzero, clearing it for each dispatched vector instruction. A
checkpoint also records whether an allocation owns that prediction, so a delayed
architectural `vtype` reload cannot overwrite a younger load/store's clear. A
later CSR access or full flush discards the prediction before reloading the
architectural state. The ownership bit adds no dispatch wait, including after
immediate configuration instructions. Most arithmetic rejects nonzero `vstart`,
which the specification permits. Whole-register moves, carry-less
multiply and packed dots honor the start index.
`vmv<nr>r.v` traps with `vill`. On an otherwise valid move, FROST writes no elements for the reserved case `vstart >= nr * VLEN / SEW`.
A packed dot checks the architectural index when the tracker predicts a
nonzero start. An index at or above VLMAX traps, while an index in the tail
leaves `vd` unchanged. Cryptographic element groups restart at multiples of four.
AES, SHA-2 and GHASH use four-element groups. The registered geometry check
requires room for a complete group even when `vl` is zero. SHA-512 at VLEN 128
uses LMUL 2 or larger. A scalar AES key occupies the first group of its
source register, which may be unaligned to LMUL and must be outside the
destination group. SHA-2 requires its destination to be disjoint from both
sources. OP-VE rejects masked encodings, unsupported widths and partial
groups with an illegal-instruction exception. The head checks the low two
bits of architectural `vl` and `vstart` before retirement. A legal dispatch
with an issue queue reservation may check them while older arithmetic drains.
If arithmetic retires on that edge, the check uses the unchanged `vl` and the
cleared `vstart` from that retirement. Other heads wait for the CSR updates.
A pending CSR write or live memory head still blocks the check. A dispatch
fault waits for the backend to drain. The engine reads
all four elements of each source before writing the group, preserves prestart
and tail elements, and uses a fixed sequence for a given instruction and
configuration. Masked carry-less multiply suppresses only the destination write.
The scalar extracts `vmv.x.s` and `vfmv.f.s` read element zero regardless of
`vstart` and `vl`. FROST rejects `vmv.s.x` and `vfmv.s.f` at any nonzero
`vstart`, even with an empty body. At zero start they write element zero
only for nonzero `vl`. When arithmetic retires,
`vec_unit` queues it with its scalar and the architectural `vl`, `vtype`,
`vstart`, `vxrm` and `frm`, and the engine executes it after commit; the CSR
file clears `vstart` and sets VS Dirty. `vmv.x.s`, `vcpop.m`,
`vfirst.m` and `vfmv.f.s` execute off the ROB head once older vector writes to
their source registers (and older `vl` updates for `vcpop.m` and `vfirst.m`)
have drained, returning their registered result on CDB slot 6 without waiting
for the rest of the vector backend to empty; they retire alone in slot 1
because `vec_unit` observes only the slot-1 commit bus for `o_vtox_commit`
(`vtype` legality is checked at dispatch). Only `vcpop.m` and `vfirst.m` take
extra cycles to mask, count or scan and combine the 64-bit blocks.
An early partial flush pauses off-head scalar writeback for its cycle. The
vector unit removes younger work at the edge and retains an older result for
the next grant, keeping the circular age comparison outside CDB selection.
The ROB records an allocation fault and waits for completion before taking
the exception. The fault clears the VIQ consumer flag. FP scalar-operand
arithmetic (`VARITH_F`) captures its scalar through FP_RS and completes on
CDB slot 6 through `fp_shim`'s pipelined fast scalar FP path. Crypto element groups (`VARITH_C`)
and matrix multiply-accumulates (`VARITH_M`) use the vector unit's head
service, and `VTOX` and `VTOF` use off-head service. `VARITH` and
`VARITH_X`, including vector-vector FP, complete through the integer
reservation station even when allocation has recorded a fault.
Scalar integer programs, including CoreMark, do not enter these states.
Retiring these scalar-result instructions clears
`vstart`, dirtying VS only if that changes it. Saturation from active,
committed elements sets sticky `vxsat`. CSR accesses wait for the older vector
effects they can observe or overwrite: `vxsat` and `vcsr` wait for saturation,
and `fflags` and `fcsr` wait for FP flags. An `mstatus` or `sstatus` read that
returns a value, or a full write, waits for both classes because those effects
can dirty VS or FS and change SD. A set/clear with no result waits only for the
classes selected by its VS and FS write masks. Unrelated CSR accesses,
including a no-result set/clear of MIE, can proceed during a long vector
division. The status-write translation drain and refetch described above still
apply independently.

The pending-effect mask covers retirement, the registered queue handoff, every
queued instruction and the active arithmetic instruction through its final
flag pulse. Retired work retains this protection across a flush. The two vector
memory contexts and posted stores reserve no saturation or FP effects, so their
occupancy alone does not hold these CSR accesses. Configuration and rounding
state are captured at vector retirement; later CSR changes do not alter an
older instruction's operands.

Floating-point arithmetic uses the same queue. A vector FP instruction is an FP
instruction for `mstatus.FS` (Off makes it illegal, at ID and again at
allocation). FROST traps on reserved `frm` for dynamic rounding, including
sum reductions, square root and reciprocal estimate, even with no active
elements. Moves, slides, merge, min/max, sign, compares, class, reciprocal
square-root estimate, fixed RTZ/ROD and exact widening conversions other
than BF16 ignore `frm`. BF16 widening (`vfwcvtbf16.f.f.v`, subcode 13) is
exact. The specification reserves its use with an invalid `frm`, and FROST
traps in that case. A `VARITH_F` instruction obtains its f-register operand
through FP_RS, including ordinary producer dependencies and flush handling. The
pipelined fast scalar FP path in `fp_shim` returns the raw scalar bits on CDB
slot 6 with zero flags; retirement carries
that value into the committed vector queue. The vector lane applies NaN boxing
and raises flags only for active elements. `vfmv.f.s`
executes off the ROB head like `vmv.x.s` and returns element zero on CDB slot 6,
NaN-boxed when SEW is 16 or 32; it writes the f register when it retires and
clears `vstart`. The engine collects the exception flags of an instruction's
active elements and, when the instruction finishes, sends them to the CSR file
in one pulse if any is set; the CSR file ORs them into `fflags`. FS is set
Dirty by `vfmv.f.s`'s register write and by a flag pulse, also when `fflags`
already held those flags; a vector FP instruction that raises no flag and
writes no f register leaves FS as it was, Initial or Clean included. The pending
FP-effect check makes a read of `fflags` see the flags of every older vector
instruction and none of a younger one, in program order with scalar FP
instructions, whose flags accrue as they retire. Simulation checks in
`cpu_ooo` enforce the dependency rules above at CSR commit. Independent CSR
writes may coincide with a vector flag pulse; `csr_file` checks flag
accumulation and dirty-state updates for those collisions. FROST executes `vfmv.f.s` with nonzero `vstart`,
where Spike traps it. With every element masked off,
`vfredusum` returns its seed unchanged and raises no flag even for a signaling
NaN, where Spike returns the canonical NaN and raises invalid.

ID decodes the unit-stride, strided and indexed loads and stores (each with
one to eight fields), the fault-only-first loads, and the whole-register and
mask loads and stores as `VLOAD` and `VSTORE` (illegal with VS Off); they
dispatch in slot 1 only with `RS_NONE` and take an entry in the vector memory
table (`vector/vec_vmt.sv`), holding the next one while all four entries are
live. In `id_stage/instr_decoder.sv`, `vector_mem_ok` rejects `mew = 1`,
reserved `lumop`/`sumop` values, masked (`vm = 0`) whole-register and mask
forms, whole-register field counts other than 1, 2, 4 or 8 (`nf` outside
`{0, 1, 3, 7}`), nonzero `nf` on mask forms, and nonzero widths on
whole-register stores and mask forms before dispatch; only legal bit encodings
of those forms reach `vec_head_mmu`, which checks register-group alignment and
`vtype`. Neither `instr_decoder` nor `vec_head_mmu`'s legality predicate
depends on `VLEN`. Without the unit, ID decodes only the one-field unit-stride, the
whole-register and the mask forms that way, and the others are illegal there.
The table lists the vector memory instructions in flight in program order for
the load and store queues' range holds (including 64-byte block holds on
Zicbom entries), marks an entry retired on the edge the ROB head passes it, and
frees unretired entries one cycle after a flush removes them. Head zero/run
completion and final VMU service each decode their index into a four-bit mask;
the OR releases both owners if they finish on the same edge, including an
entry retiring on that edge. Allocation uses only entries free before the
edge, so a completion cannot free a reused generation. Its registered
"no live retired entry" output holds the serializer's FENCE, FENCE.I and
SFENCE.VMA drain, the store-conditional unit's firing and arming, the
misaligned-access engine before
its first access, and interrupt and debug-halt takes (`sq_committed_empty_for_trap`).
At the ROB head, `vector/vec_head_mmu.sv` samples the head metadata and
head-match predicate in local registers. Ordinary unmasked unit-stride
loads/stores with nonzero `vl` and zero `vstart` may prepare legality, base,
span and translation while older vector work drains. Masked, indexed,
strided, segment, whole-register, mask and fault-only-first forms keep their
serialized admission. The build option `FROST_VEC_STRIDE_SPAN`, on by
default, also lets unmasked single-field strided word loads with a nonzero `vl`
and a zero `vstart` prepare. See [stride-8 word loads as
spans](vector/README.md#stride-8-word-loads-as-spans).
Preparation does not read `v0`. Ordinary unmasked
zero-`vstart` spans derive the first and last element directly from `vl`,
skipping the two mask-search states while retaining registered address sums
and page checks. Empty spans still perform no memory access.
Whole-register loads and stores use `evl = NFIELDS * VLEN / EEW` even with `vill`. FROST makes no memory access for an otherwise valid transfer with the reserved `vstart >= evl`.

With RVY the head checks every active element's bytes against the authorising
capability, `rs1`'s or, in Integer Pointer Mode, `ddc`, before translating or
accessing them. It decodes the capability once per instruction into registered
bounds. A span is checked whole, by its first and last active byte, in
`HM_RVY_SPAN`; a refused span runs as elements, so those ahead of the first
refused one are performed. An element, or a whole segment, is checked in
`HM_RUN_SPLIT`, and the rest of a grouped sector separately in `HM_CHECK_P0`,
where an element whose group is refused goes alone. The refused element raises
a CHERI load or store access fault (cause 33 or 34) with `vstart` naming it and
`xtval` its address, ahead of alignment and page faults; a fault-only-first
load trims `vl` instead above element 0. Nothing of a refused segment is
performed, and `xtval` is its first refused field's address. Elements masked
off, ahead of `vstart` or past `vl` are not checked. A vector store clears the
tag of each 16-byte granule it writes a byte of, and vector registers hold no
tags. The check adds two cycles to an ordinary unmasked span whose endpoints
the head registers at decode, one to other spans and none to an element.

A completed preparation waits in `HM_PREPARED` when the backend is busy;
an already-ready result bypasses that holding state. The head retains the last
legal ordinary load and store decode descriptors. Their keys include the
operation, encoding modifiers and `vtype`. A different scalar base or vector
register group can reuse the decode when the new group is aligned for EMUL. The head registers the scalar base register number and
element width with the candidate, then selects the stride register at decode
for a strided instruction. A match
uses the first wait cycle to settle the scalar base read.
The following decode cycle rechecks the sampled configuration and registers
both span addresses from the read response. A newly decoded Bare span can
also capture both addresses here when the scalar store queue has drained and
the backend grants credit. Its first wait cycle still checks the head. A
blocked or translated cold span retains the separate address stage.
A Bare span with its endpoints already registered checks PMA alongside the
page split. For a single-page span, when the store queue has drained and
the backend grants admission, the same edge reserves the range and sets the
head shield. Range publication and CDB completion still have separate cycles.
Translated spans, faults and uncached fallbacks retain their page checks. Cold
descriptors keep the extra head-check cycle. The candidate's tag comparison
remains registered, and every instruction samples its own base and CSRs and
repeats translation with a fresh preparation epoch. A prepared span that
translated to cached DDR without a fault also leaves that state once
`vec_unit` admits it (`i_span_admit`, registered): one of the two retired
descriptor entries is free, and every older arithmetic instruction has left
the queue. The last issue may grant the next cycle's credit if the commit
registers hold no new arithmetic. Arming reserves that entry before VMT publication; the reservation
lasts through retirement or cancellation. Only this head can consume it.
Both retired descriptors survive younger flushes and carry their complete
routing payload, register group and VMT index. The private head record may
prepare another command while either entry waits. The span then
arms, publishes its range, completes and retires while older vector work
still executes. Its descriptor waits until the memory unit can accept another
command and the registered reservations of older executing arithmetic, those
of every live FP context included, no longer meet its
register group (read or written for a load, written for a store). The cycle
after an arithmetic issue is also excluded, because its registers reach the
registered reservations a cycle later. The build option
[`FROST_VEC_EARLY_LOAD`](vector/README.md#early-retired-loads), on by default,
also admits a span while older arithmetic is queued. A retired load then enters
the memory unit at once, and only its register write waits. Prepared success,
fault and uncached-fallback metadata stays private: no VMT publication,
CDB completion, shield, fault indication, data request or VRF write. Context
or vector-configuration changes, pending CSR writes, head replacement,
interrupt/debug arming, partial/full flush and translation invalidation
cancel unpublished work throughout preparation. A cancelled walker owner
remains pending until its response or shared-walker discard, blocking epoch
reuse even for the same VPN. Faults resume through the guarded fault arm
and settle states. Uncached/element and partial execution waits for the full
older backend, including pending VRF writeback, before resuming its original
service path. It rechecks the match after admission and before raising the
interrupt shield. Once an element run has started (`run_started_q`), a head
mismatch without a full flush or fatal stop holds every non-response run state
(`HM_RUN_SEEK`, `HM_RUN_IDX`, `HM_RUN_IDX_CAP` while preserving the single
captured VRF index word, `HM_RUN_IDX_ADD`, `HM_RUN_ADDR`, `HM_RUN_SPLIT`,
`HM_CHECK_P0/P1`, `HM_WALK_REQ_P0/P1`, `HM_WALK_EVAL_P0/P1`, `HM_RUN_ARM`,
`HM_RUN_SETTLE`, `HM_RUN_LAUNCH`, `HM_RUN_UNC_RD`, `HM_RUN_UNC_PRE`,
`HM_RUN_TRIM`, `HM_RUN_TRIM_SETTLE`, `HM_FAULT_ARM`, and `HM_FAULT_SETTLE`)
rather than advancing without a matching head or returning to idle and replaying
elements from `vstart`, while states waiting on already-accepted work
(`HM_WALK_WAIT_P0/P1`, `HM_RUN_WAIT`, `HM_RUN_UNC_WAIT`, `HM_RUN_UNC_WB`,
`HM_CDB_OK/FAULT`, and `HM_WAIT_RETIRE`) continue to consume accepted responses
without launching new requests or reading the VRF. Preparation cancellation and
the `HM_PREPARED` park apply only before a run starts, so neither can release a
held run. A suppressed first launch returns to idle; a suppressed later launch
waits for the same head and emits its descriptor once. The matching-head path
gains no service cycle. In `cpu_ooo.sv` (`i_head_safe`, `i_head_tag`,
`i_rob_empty`, and `mispredict_recovery_pending` in
`misprediction_flush_controller.sv`), an admitted vector memory op at `tag_q`
cannot retire ahead of its CDB completion and no branch can commit at the ROB
head ahead of it, so a mid-run head mismatch before `HM_WAIT_RETIRE` without
`flush_q` or `fatal_q` stays unreachable (checked by simulation and formal
assertions; the head-control unit bench defines `FROST_TEST_VEC_HEAD_MISMATCH`
to drive such mismatches directly). A flush suppresses walks and publications
immediately and clears the local state on the following edge; the trap's `vstart` sideband
remains available on the trap-taking edge. The vector line requester and
the scalar request router each sample the controller's full-flush events
and reset on the same edge. Vector run cancellation therefore still
precedes line acceptance in the flush cycle. A local CDB acknowledgement
suppresses duplicate completion while the state machine enters its retirement
or trap wait. The unit reads `rs1` through the integer register file's extra
read port and checks `vill` (except on whole-register forms), EMUL in
`[1/8, 8]` and register-group alignment. On masked element loads and stores,
the data group and any index group must exclude `v0`. Unmasked,
whole-register, and mask transfers do not read `v0`; their integer base read
does not wait for the vector read-port grant. Port 4 has a registered owner
shared by head mask/index/uncached-store reads, VMU store gathering, and
off-head vector-to-scalar reads. A read retains its owner through synchronous
capture. Retired VMU gathering has priority at the next free boundary;
nonowners stall. Off-head readers reserve ownership while waiting for operand
hazards or VMU drain, so releasing a hazard adds no arbitration cycle; the
actual read still obeys those hazards and the existing head claim. The arbiter samples request priority and the
previous owner separately, with one registered bit selecting retention after
a read. This preserves the grant edge and synchronous capture while keeping
the late hazard verdict on a data input. Older-ROB hazards reduce through
kept groups of four. Register-group membership compares independent prefix
parts, and a balanced reduction joins the ROB groups with backend and VL
checks. Uncached admission remains serialized behind the whole backend. On indexed stores, data
and index groups may overlap only at equal element widths. Both checks cover
every data field of a segment. The unit then computes the active byte span
from `vl`, `vstart` and `v0`. Mask transfers index bytes up to
`ceil(vl / 8)`. Whole-register transfers use `NFIELDS * VLEN / EEW`
elements regardless of `vl`. The ISA reserves a whole-register restart
at or beyond this length. FROST retires it without accessing memory.
The unit uses its own input to the shared L2 TLB and
page-table walker to translate the one or two touched pages, then records the
physical page segments in `vec_vmt`. It completes on CDB slot 6 to retire
alone in slot 1, clearing `vstart` and setting VS Dirty on loads and when
`vstart` was nonzero. Translated walk admission first waits for a registered
verdict that all older committed scalar stores and vector stores have drained.
The vector summary covers retirement handoff, both descriptor entries and active
stores through final acknowledgement; unpublished preparation does not count
as its own predecessor. The final arm also requires committed scalar stores
to be empty. These checks preserve invalid-to-valid PTE visibility without an
intervening translation fence. The head unit receives the registered commit one cycle after the
table retires the entry. A simulation check forbids a full flush in that
cycle because it would mask the registered commit. While a synchronous vector
memory fault is pending for the matching ROB head (`HM_CDB_FAULT` and
`HM_WAIT_TRAP`), the head unit raises `o_vmem_head_fault`, which excludes the
faulting vector memory op from `cpu_ooo`'s misaligned-access assist without
relying on the interrupt shield (which stays high through `HM_WAIT_RETIRE` for
non-faulting vector ops). For a page or access fault found during translation,
`xtval` holds the virtual address of the first active byte in the faulting
page. If an element straddles two pages and the second page faults, this
address is the base of the second page. If earlier whole
elements lie on a valid first page before a faulting second page, `vec_vmu`
executes those first-page elements before a synchronous machine or supervisor
trap records the first unexecuted element in `vstart`. The CSR file registers
that entry and writes `vstart`, and sets VS Dirty, on the following edge;
nothing retires or writes a CSR in between. Machine or supervisor interrupts
and Debug Mode halts between elements of a strided, indexed, segment,
fault-only-first, or uncached element run use the same `vstart` path; a
partial-load fault in Debug Mode re-parks without that `vstart` update. After retirement,
`vector/vec_vmu.sv` splits the access into 32-byte sectors across six
line-client identities (IDs 2..7) to the coherence home, freeing the `vec_vmt`
entry once all sector responses and VRF writes finish. Each command owns one
of two instruction contexts until it completes, and every identity records
its context, request kind, sector, byte mask and VRF routing, so a response
never uses another command's state; contexts complete one per cycle. One
pipelined datapath forms the sectors of one command at a time, in instruction
order, across address, mask, allocation and store-gather stages into a
two-entry request queue: loads issue up to one sector per cycle, and stores
stream VRF reads across beats of a sector and overlap the next sector's word-0
read with the previous sector's final capture once that sector has spent a
cycle in stage L (back-to-back across multi-word sectors at VLEN 128; two
cycles of three for one-word sectors at VLEN 256 and 512). A store sector's 32 bytes are
copied into its queue entry when the last VRF beat is captured, and the entry
is free again when the line client takes the request. Forwarding cover masks
for up to three VRF registers per sector are computed in the mask stage and
shifted as reads advance in the gather stage. Idle command registers, free
context payloads and the empty queue entry may sample their inputs before
admission;
ownership and valid flags expose them on the accepting edge. A live context's
register group stays fixed, with separate flags reporting it through load
completion or store capture. The build option
[`FROST_VEC_FAST_TURN`](vector/README.md#faster-memory-context-turnaround),
on by default, drops a load's flag with its last register write and lets a
context take its next command in the cycle in which it reports completion.
A retired span may start in the free
context while the other command drains, once a registered check made a cycle
after the descriptor appears finds no conflict: its registers must not meet
a live load's destination group, and its VMT sectors must not meet a live
store's, or for a store a live load's. With `FROST_VEC_EARLY_LOAD=1` a
retired load may share registers with an older one, and writes them once that
load has freed them. The descriptor captures its register
group mask alongside its other fields; the integrated VMU uses that mask
directly, with an independent decoder checking the handoff in simulation.
Standalone VMU users retain the local decoder by default. Selecting the next
descriptor after an acceptance invalidates the cached verdict; its next check
includes the newly allocated context. An enqueue behind the selected
descriptor leaves that selection and its payload unchanged. A store is
therefore posted: once
its payload is captured, the next span starts while the store waits for its
acknowledgements, and its VMT entry, which holds scalar accesses to its
sectors and every fence-like drain, stays live until the last of them; the
Svvptc walk guard waits for it through the unit's store-busy output. A
retired store may also start while the retired load that writes its source
registers is live in the other context (load-to-store forwarding): before
each VRF beat it waits until no load identity, writeback beat or registered
write still has to write a byte of that register in the store sector's
32-byte VRF window, requesting the read port on the cycle a next-state
verdict says the last such write lands, so it reads the register on the
cycle after. A load sector that writes only other bytes of the register (the
other half of a VLEN 512 register, or the part of a register past a window
that starts mid-register) does not hold the read. A store never forwards
from a serial load. Once
a retired store has captured every byte while it still waits for an
acknowledgement, it moves into a one-entry posted-store record, which frees
its context without completing it and completes the store, with its VMT
release, after the last acknowledgement; the record counts as a live store
for the sector check, the store-busy output and the idle outputs, and serial
stores never move. [Load-to-store forwarding](../../../../docs/vector_load_store_forwarding.md)
describes the rule and its checks. Element runs and partial launches start only in an empty
unit (record included), and uncached accesses wait for the whole unit to drain. The unit reports the
registers its live loads own until their last write and the registers its
live stores read until every byte is captured, and the vector unit orders
younger arithmetic against them, so arithmetic may overwrite a store's
source while the store waits for its acknowledgements. A failed sector
response after retirement, or during a partial first-page run ahead of a
second-page fault, suppresses further VRF writes and raises a sticky hart
fatal error alongside `o_cache_fatal`.

For a cached element run the instruction is still at the ROB head. The VMU
checks each element, segment field or sector group before reporting completion.
If a load field spans two sectors, both replies must succeed before either
part can write the VRF. On an error the VMU drains the command and reports
the failure to the head unit. The head stops the run with a load or store
access fault (cause 5 or 7), or trims a fault-only-first load past element
zero. A split store can already have written the successful part. No later
field or element issues.

Vector loads and stores reach every region a scalar load or store of the same
width and kind can (cached DDR, low BRAM, the device windows, and Svpbmt NC/IO
pages), with scalar PMA, Sv39 permission, and alignment rules. Sv39 page and
access faults determined by the registered walker response, permissions, PPN
range, and PBMT leave the walk-wait state immediately, with no extra evaluation
cycle. Cached translations also leave that state immediately. The remaining
non-PMA PBMT leaves and non-cached PMA leaves register their classification and
physical page before evaluating the multi-window PMA checks, keeping those
comparators off the L2TLB response path. Unit-stride,
whole-register, and mask accesses whose translated span stays in cached DDR
(`PBMT = PMA`) use `vec_vmu`; if either span page maps to an uncached region,
or when an element of a strided, indexed, segment, or fault-only-first run
targets an uncached region, `vec_head_mmu` executes each uncached beat one at a
time at the ROB head over the shared uncached data port after draining committed
stores and settling the head interrupt shield. A beat to an NC or IO page
carries Device attributes, also over low BRAM. Uncached device reads never
speculate, and single-element device reads never replay. After a bus error on
segment field `k > 0`, restarting a segment load may read fields `0..k-1`
again, and restarting a segment store to a device writes those fields again.
A fault-only-first segment trim can also cause those reads to repeat if
software restarts the load. Low-BRAM vector stores invalidate the scalar L0
read cache and any overlapping LR/SC reservation. In the bare-metal DDR layout,
a program built with the vector extension places its stack in cached DDR for
cached throughput and hardware misaligned stack accesses. In the BRAM layout,
its static data and stack are in low BRAM, where naturally aligned vector
accesses execute (see the
[software memory configuration](../../../../sw/README.md#memory-configuration)).

Strided and indexed loads and stores run their active elements in order at
the ROB head, except the stride-8 word loads that `FROST_VEC_STRIDE_SPAN=1`
turns into spans. A strided form reads its stride `rs2` through the same extra read
port after `rs1` and forms element `i`'s address as `rs1 + i * rs2` by a running
sum. An indexed run reads a register of `vs2` when its first active index
is needed. The head keeps that register and its three-bit position in the
index group. Later active indices in the same register use the saved bytes
in `HM_RUN_SEEK`, skipping the read, capture and separate add states. Each
address still adds one zero-extended index to `rs1`. Only a started run can
reuse a register. A restart reads the first required register again, even
at nonzero `vstart`. A legal overlapping load preserves all future indices.
For each element the unit
applies pointer masking, translates the one or two pages of the element's
bytes, and then either gives `vec_vmu` a descriptor for the element or its eligible
sector group (for cached DDR) or issues a single-beat request on the head uncached data port (for
low BRAM, device windows, and Svpbmt NC/IO pages), waiting for its completion
before the next element, so the ordered and unordered indexed forms both run in
element order. For unordered and strided stores, this last-active-writer
behavior is a FROST policy. Indexed-ordered stores require it architecturally.
For stride zero, FROST emits one access per active element even with `rs2 = x0`.
The ISA requires that count for a nonzero register containing zero.

#### Translation reuse across vector instructions

The vector head keeps four successful Sv39 translations in
`vec_page_reuse`. Both spans and element runs consult it. Repeated strips
of a loop can use the same source and destination pages even when the
vector length changes. The table relies on the same translation discard
signal as the shared walker. It has no local ASID or page-table root.

The following invariants apply to every lookup.

- **Identity.** A resident entry names one pointer-masked 4 KiB VPN.
  Each slice of a 2 MiB, 1 GiB or NAPOT leaf has its own normalized frame.
  Both page addresses must pass the usual canonicality checks.
- **Admission.** Only a live walk owner can fill a slot. The response must
  match the requested VPN and preparation epoch in the corresponding
  page wait state. A cancelled, reissued, faulting, disallowed or out-of-range
  reply cannot fill it. Only normal PMA cached DDR qualifies. Bare addresses,
  uncached BRAM, devices and Svpbmt NC or IO pages take their usual paths.
- **Rights.** The walker has checked the accessed bit. The head derives
  load and store permissions separately from the returned PTE and sampled
  context. Loads need R or MXR with X. Stores need W and D. A U page needs
  U mode or SUM. Supervisor pages are inaccessible to U mode. Missing a
  right requires a new walk and can result in a precise fault.
- **Lifetime.** Reset, translation invalidation, full flush, fatal stop,
  disabled translation or a change of effective privilege, SUM, MXR or
  pointer masking clears all four slots and both registered results.
  This includes the registered flush and fatal cleanup cycles. A write to
  `satp`, SFENCE.VMA or SINVAL.VMA discards the whole table even for
  selective invalidation.
  Trap and debug entry use the full squash path. A published exception, a
  fault-only-first trim, or entry into tile element-run startup (for a
  non-linear tile or a linear tile span restart) also clears the table.
  A clear wins over a simultaneous lookup and fill.
  Partial recovery cancels unpublished preparation. Ordinary retirement,
  `vsetvli` and data fences alone do not change the translation context.
- **Replacement.** Fills advance the victim in round-robin order and
  remove any other entry with the same VPN. Each lookup copies the full
  payload before replacement. Page 1 can use this copy even when page 0
  replaces its slot on the same edge.
- **Ordering and faults.** A hit avoids the shared walk. A miss still
  waits for the registered drain of older scalar and vector stores.
  Launch ordering and the interrupt shield are unchanged. Invalidation
  between a run element's first check and its arm restarts both checks
  without repeating completed elements. Fault-only-first loads still
  trap on element zero and trim at a later failing element. Software must
  [order page-table changes](#ordering-page-table-stores).

#### Element register groups

A strided form's legality is that of the unit-stride form. An
indexed form's data has EEW SEW and EMUL LMUL and its index group the width
field's EEW and the matching EMUL, which must lie in `[1/8, 8]`; both groups
must be aligned, and a load's destination may overlap the index group only with
equal EEWs, at the index group's lowest register when the destination EEW is
smaller, or at the destination group's highest register when it is larger and
the index EMUL is at least 1. A masked load's destination group may not contain
`v0`. The mask is a source with EEW 1, so a masked store cannot use `v0` as data
and a masked indexed load or store cannot use it as an index. An indexed store
may read overlapping data and index groups only when SEW equals the index EEW.
The head raises an illegal-instruction exception for these reserved encodings
before accessing memory. A segment form has 2 to 8 fields and treats each
segment as one element. For a unit-stride segment the stride is NF * EEW. Its
fields lie one after another from the segment's address, the segment's one or
two pages are translated first, and each field then either gets its own
`vec_vmu` descriptor (when cached) or executes as a single uncached beat on the
head uncached data port (when uncached), for register
group `vd + f * EMUL` (EMUL at least one register), so translation, permission,
PMA, and alignment faults on a segment are reported before any of its fields is
accessed. If any page requires natural alignment, an address-misaligned
trap (cause 4 or 6) reports the segment base in `xtval`. All fields have
the same alignment. During these checks a page or access fault on the
second page reports its base. RVV leaves partial segment accesses before a trap
implementation-defined. In FROST, a cached or uncached response error on
field `k > 0` occurs after fields `0..k-1` have completed. That error
reports the failing field or portion in `xtval` as described below.
In all cases `vstart` holds the segment index on a trap. A
fault-only-first load past segment zero suppresses the trap and trims `vl`
to the segment index.
Restarting a segment load or store at the reported `vstart` starts at field
`0`. NF * EMUL may not exceed 8, the
last field group may not pass `v31`, and an indexed segment load's field groups
may not overlap the index group. The first access waits for older committed
scalar stores to drain. Before launching each element, segment, or sector group, the unit
raises the interrupt shield, keeping it up across all fields or grouped elements and
dropping it once the group completes (holding it through retirement on the
final active element). While the shield is down between elements, the head unit
advertises the next element index on the `vstart` sideband so a pending,
enabled interrupt or a debug halt stops the instruction precisely at that
boundary, writes `vstart` and sets VS Dirty, and resumes from `vstart` after
`mret`, `sret`, or `dret`; one armed before the first access is taken first,
and the instruction then runs from its initial `vstart`. A fault on
element `i` is reported on the same sideband with `vstart = i` after elements
`vstart..i-1` are performed. A translation fault reports the element's
transformed address in `xtval`, or the second page's base if that page
faults. On a response error, `xtval` holds the virtual address of the first
byte of the failing element or segment field. If the field spans two
32-byte sectors and only the upper part fails, `xtval` holds the upper
sector's virtual base. This includes splits across a 64-byte line within
one page and splits across pages. If both parts fail, the field's start
address wins in either reply order. The instruction never writes a range
into `vec_vmt`, so every younger scalar load and store waits
until the entry is freed, which happens when the instruction retires after its
last element. A load whose head-executed part (an element of a run, or the
first-page run ahead of a second-page fault) writes the VRF reports it to the
CSR file, which sets VS Dirty then, so a fault that re-parks the hart in Debug
Mode leaves VS Dirty.

Aligned, non-segmented fault-only-first loads and stride-8 word loads group
active elements from one cached 32-byte sector per command. The page permission
and PMA/PBMT verdict must authorize cached access before publication; the group
never crosses a page or sector. Its mask and element bounds preserve prestart,
masked and tail bytes. Four fixed word selectors compact stride-8 responses
before the existing byte writeback. Other strides, unaligned elements, segment
fields and uncached accesses retain their element path. The next sector starts
only after every write from the previous group completes. A failed checked
sector writes no bytes and reports its first active element as the access fault
or FF trim index. A pending interrupt waits for the group to complete and
restarts at the next element. Cancellation drops unpublished run requests,
drains issued responses and prevents further VRF writes from the command.
Retired spans survive cancellation. The run's VMT entry is still released only by
head retirement or the existing flush path. With `FROST_VEC_STRIDE_SPAN=1` an
unmasked stride-8 word load inside one cached page is a retired span instead
of a run. Its sectors use the same word selectors.

A fault-only-first load (`vle<eew>ff.v`, `vlseg<nf>e<eew>ff.v`) runs as a
unit-stride (segment) form. A fault on element 0 traps like any load's; a fault
on element `i > 0` (an absolute index, so also when `vstart = i`) ends the run
before element `i` without an exception, and the instruction completes and
retires with `vl` set to `i`. The CSR file installs it on the edge of the load's
registered commit, one edge after the reorder buffer passes the load. Later
instructions read the architectural `vl` after that edge (arithmetic at its own
registered commit, memory instructions at the head, `vcpop.m` and `vfirst.m`
off the head once the load retires, and `vsetvli x0, x0` at its commit); a
vector arithmetic instruction right behind the load reads it on the next edge,
with no cycle to spare.
FROST preserves `vl` when a fault-only-first load completes without a fault.

The X3 and VCU118 vector builds set `VECTOR=1` and `VECTOR_ADVERTISE=1`,
so `misa.V` reads one. X3 uses VLEN 256. VCU118 enables V with `--vector`
and defaults to 256 bits. Its `--vlen` option selects one of the sizes
below. Software enables vector state through `mstatus.VS` and reads
`vlenb` to find the size of one vector register.

| VLEN in bits | `vlenb` in bytes | Largest Zvl in the device tree |
|---|---|---|
| 128 | 16 | `Zvl128b` |
| 256 | 32 | `Zvl256b` |
| 512 | 64 | `Zvl512b` |

The device tree includes all smaller length guarantees down to `Zvl32b`.
The X3 and VCU118 vector trees advertise V and share the extension list
[`X3_VECTOR_EXTENSIONS`](../../../../linux/buildroot-external/board/frost/frost_boot_image.py).
By default it includes both packed dot-product names (`Zvdot4a8i` and
`Zvqdotq`), `Zvfbfmin`, `Zvfbfwma` and the six implemented Zvvm extensions.
The generator adjusts the length guarantees and filters optional names
for the selected build and publication settings. See
[Advertised ISA](../../../../linux/README.md#advertised-isa).

With `VECTOR=1`, the test setting `VECTOR_ADVERTISE=0` hides the unit
from software probing `misa` while keeping its instructions and CSRs.
[V 1.0](https://docs.riscv.org/reference/isa/unpriv/v-st-ext.html)
requires a hart that implements `misa` and supports full V to set `misa.V`.

With `VECTOR=0` the vector CSRs do not exist, VS reads zero and `misa.V`
reads zero. This configuration requires `VECTOR_ADVERTISE=0`. Advertising
V without the vector unit is an elaboration error.

The vector unit's datapath blocks live in `vector/`, each with its own
unit bench. `vec_int_lane` is one 64-bit integer lane: add, subtract and
reverse subtract, the logical operations and `vandn`, signed and unsigned
minimum and maximum, shifts and rotates, merge and move, the Zvbb bit and byte
reversals and counts, and the eight compares, at SEW 8, 16, 32 or 64. Its
result appears a fixed three cycles after the cycle that takes its input, for
every operation and operand, as Zvkt requires. A 72-bit adder with a
separator bit after each byte serves every element width: a separator inside
an element propagates the carry, one at an element boundary stops it and
yields the element's carry out, which the compares and minimum and maximum
use. Compares write one bit per element to `o_mask`. Bitwise operations,
minimum, maximum, merge and move share one input to the final result mux.
Each byte selects a truth table for its operand bits. One segmented barrel
handles both directions. To shift or rotate left, the lane reverses its
data bits on entry and exit. It reads the shift amounts in reverse element
order without reversing the bits of each amount. The narrow port packs
the shift result on every operation, including a rotate right for
non-shift operations.
Byte counts combine into wider leading, trailing and population counts.
`vec_mul_lane` forms each element's full product with the signedness the
operation selects and returns the low or high half, or an accumulate; its full
products feed the widening multiplies. The
[packed byte dot product](vector/README.md#packed-byte-dot-products) also uses
this lane for two 32-bit accumulations per beat. `vec_mask_unit` runs the mask-register
logical operations, `vcpop.m`, `vfirst.m`, `vmsbf.m`, `vmsif.m`, `vmsof.m`,
`viota.m` and `vid.v` as a series of one-cycle steps, 64 mask bits or one
64-bit word of elements each, keeping the running count, the first-bit flag and
the element index from one step of an instruction to the next. The integer
executor (`vec_int_exec`) uses `vec_mask_unit` for 64-bit streaming on scans
(`vmsbf.m`, `vmsif.m`, `vmsof.m`), `viota.m` and `vid.v`; `vec_mask_bit`
remains as the standalone scalar (one-bit, SEW64) reference. Packed logic
still writes from both snapshots, using the `vs2` snapshot for both operands
when both mask sources name one register. The vector unit handles scalar count
and first separately.
`vec_red_unit` runs the integer reductions and the widening sums,
parameterized over `LANES` 64-bit words per step (`LANES` in `{1, 2, 4}`):
per-node active flags skip inactive elements without widening them to 64-bit
identities, lower tree levels carry narrowed element widths while sharing one
comparator across minimum and maximum forms, and a pipelined tree reduces each
beat before it meets the running value, exiting early for wider SEWs when
`LANES` is 2 or 4.
`vec_xbar` moves bytes within one element group: a crossbar whose output byte
takes any input byte or zero, for the gathers, slides and compress that the
sequencer turns into byte indices, and a rotator for slides by whole bytes and
the alignment of unit-stride data to and from memory.
`vec_clmul_lane` is one 64-bit carry-less multiply lane for `vclmul` and
`vclmulh`. Two Karatsuba splits reduce the work to nine 16-bit carry-less
products. The lane registers these products together, then combines them
with shifted XORs to return the full product and the selected half.
`vec_ghash_shared` combines three lanes with Karatsuba multiplication and
folds the 256-bit product modulo the GCM polynomial for `vghsh.vv` and
`vgmul.vv`. Raw carry operations reuse the low and middle lanes (`u_ll` and
`u_mid`) to execute two independent 64-bit products per cycle without byte
reversal.
`vec_ghash_group` wraps the same implementation for standalone group users.
`vec_aes_group` runs the Zvkned operations on one 128-bit element group: the
encryption and decryption rounds, round zero, and both key-schedule steps,
in two fixed stages. The first registers the S-box results. The second
combines byte permutation with round-key addition and the column transforms,
or produces the next key. All operands follow the same schedule.
`vec_sha2_group` runs `vsha2ms`, `vsha2cl` and `vsha2ch` on one element group of
four 32-bit (SHA-256) or 64-bit (SHA-512) words: each round's sums use
carry-save stages followed by a carry adder. Each sum uses only the
stages needed for its operand count. The two rounds, like the message
schedule's two dependent word pairs, take four fixed cycles.
The executor reads a 128-bit AES, SHA-256 or GHASH group per beat at VLEN 128
and two such groups per aligned 256-bit beat at VLEN 256 or 512. A 256-bit
SHA-512 group takes one read at VLEN 256 or 512 and two 128-bit reads at
VLEN 128. Each carry-less multiply beat reads two 64-bit elements at VLEN 128
or four at VLEN 256 or 512, with independent lane enables for range and mask.
The executor captures the scalar AES key group from the instruction's first
read response, including after a restart.
Each read carries its destination and slice through extraction, arithmetic
and byte-enabled writeback. All four cores launch from extraction.
AES forwards at distances two and three. GHASH, carry-less multiply
and non-split SHA-2 forward after four clocks.
A shared register aligns their results for writeback. Pending writes
extend forwarding through eight clocks. Split SHA-512 at VLEN 128
forwards after eight to ten clocks and captures both source halves
before either result half writes. Each lane takes the youngest matching
value. Adjacent instructions can share the
[crypto pipeline](vector/README.md#crypto-groups) when the issue queue
checks their layout and dependencies.
`vec_vrf` is the vector register file: its depth, width and numbers of read and
write ports are parameters, so it serves an architectural file or a larger
physical one. Each writer has one memory with a port for each reader.
A live-value table records the last writer of each byte. Each bank of
eight bytes matches pairs of rows on all but one address bit. That bit
selects which row can receive each enabled byte. The banks use different
bits in turn to distribute the address decode across the word. Reads are
registered and see the file before that edge's writes. When two ports write
one byte together the higher-numbered port wins. An unwritten byte has one
unspecified value across readers and cycles. A partial write preserves that
value for each disabled byte. Physical read replicas require identical
initial contents and writes. If the number of writers is not a power of two, unused table
codes on unwritten bytes select writer 0.

The engine uses ports 0 and 1 for `vs2` and `vs1`, port 2 for
the old destination and port 3 for `v0`. These four responses pass through
one more register before execution. [Port 4](vector/README.md#vector-register-file-read-port-4)
serves store gather, head memory operations, scalar moves and mask reductions.

`vec_fma` is the standalone reference fused multiply-add for one IEEE 754
format, chosen by its exponent and fraction widths (FP16, FP32 or FP64). It
computes multiply-add, multiply and add with a single rounding in any of the
five rounding modes and returns the fflags bits, with canonical NaNs and
tininess detected after rounding. Its fixed latency is fourteen cycles. The unit
bench checks it bit for bit against Berkeley SoftFloat. The vector unit computes
all three formats in `vec_fd_fma` instead, and the sequencer forms the vector
forms by choosing operands and signs.

`vec_fp_misc` holds the same format's non-arithmetic operations: the
comparisons behind `vmfeq`, `vmflt` and `vmfle` (with `vmfne`, `vmfgt` and
`vmfge` formed by inverting or swapping), `vfmin` and `vfmax`, the three sign
injections and `vfclass`, with the fflags each raises. Its latency is one
cycle.

The standalone conversion references are parameterized by their source and
destination widths so one source serves every same-width, widening and
narrowing form: `vec_f2i` converts a format to signed or unsigned integers of
a given width with the RISC-V saturating results, `vec_i2f` converts integers
to a format, and `vec_f2f` converts between two formats, exactly when
widening and with rounding (including round to odd for `vfncvt.rod.f.f`) when
narrowing. Their latencies are five, seven and eight cycles. `vec_f2f_widen` is
the unit the lanes and the ordered sums use for exact FP16-to-FP32 and
FP32-to-FP64 widening. It takes one cycle.

`vec_fdivsqrt` is the standalone per-format reference for `vfdiv`, `vfrdiv`
and `vfsqrt`: after normalizing subnormal operands it runs a restoring digit
recurrence through one subtractor, one result bit per cycle, and rounds like
the other blocks. It takes one operation at a time, signals when it is free,
and returns each result a fixed P + 10 cycles later (P is the format's
precision: 21, 34 and 63 cycles for FP16, FP32 and FP64).

`vec_engine` combines the register file with registered execution blocks, with
engine-side throughput and latency shaped by John Goodacre's vector performance
study. Group ALU operations run through a six-stage, one-group-per-cycle
pipeline (with registered VRF read data between the read and execute stages)
with per-register RAW hazard stalls, skipping register groups outside
`vstart..vl` and chaining element groups across multi-register LMUL operations.
Whole-register moves feed the encoded source through the same pipeline's
move operand. They copy one register per cycle using the encoded count
independently of `vl` and LMUL. A restart skips complete registers and
preserves the prestart bytes of the first partial register. Both groups
must be aligned to the count, so legal overlap can only be a self-copy.
Widening integer add/subtract, `vwsll` and narrowing right shifts issue
one wide register per cycle. Each narrow operand supplies two successive
halves for expansion into the existing lanes. Narrowing packs the low
half of each shifted element and enables bytes in just the corresponding
half of the destination. Mask, tail and restart checks use the element
index of the wide group. No extra register file port is needed.
`vec_int_exec` streams single-width and widening integer multiplies,
multiply-accumulates and packed dots at one destination register per beat.
VLEN 512 defaults to eight 64-bit lanes and supports four lanes at two
beats per register. Eight lanes also stream fractional multiply.
See the [lane counts](vector/README.md#integer-multiply-and-reduction).
Multiply-accumulates can forward active destination bytes over ten clocks. The
multiply stream bounds register groups and high beats using `vstart` and `vl`.

Averaging, saturation, scaling shifts, narrowing clips and fractional
multiply process one 128-bit destination beat at VLEN 128 or one 256-bit
beat at VLEN 256 and 512. Each enabled byte contributes to writeback
and only enabled elements can set saturation. The fixed-point path
drains before the next instruction can use the executor. Fractional
multiply reuses the packed multiply lanes. Carry, borrow and extension
use the same beat size. A mask result accumulates a bit per element and
writes once after the last beat. Extensions consume a fraction of a source
register per beat. Integer scalar insert presents its low-element write
two clocks after issue. FP scalar insert unboxes in PRE and presents its
write three clocks after issue. Neither writes for an empty body.

Integer and widening-sum reductions use a pipelined tree with two 64-bit lanes
at VLEN 128 or four at VLEN 256 and 512. Packed mask logical forms from
`vmand.mm` through `vmxnor.mm` and their aliases (`vmmv`, `vmclr`, `vmset`,
`vmnot`) process 64 mask bits per beat, as do the three prefix scans.
`viota.m` and `vid.v` produce one 64-bit destination word per beat. When both
mask sources name one register, the packed logic uses the `vs2` snapshot for
both operands. This makes `vmset` and `vmclr` independent of the initial
contents of the register file's read-port copies.
The VLEN-128 `vec_int_exec_mask` formal target compares the packed mask path
with per-bit truth tables, checking restart and tail preservation, empty
bodies and source/destination overlap; its covers require every logical
opcode and assembler alias to complete (see the
[formal guide](../../../../formal/README.md)).

Slides and scalar gathers produce one destination register per clock once
their pipelines are full. Vector-indexed gathers and `vcompress.vm` process
one element per clock. Vector-indexed gathers can reuse a source snapshot for
LMUL up to one. Compress visits every source element in range and packs the
selected ones. Divide and remainder use four divider lanes.
`vec_fixed_lane` serves the reference executor in formal comparisons and
has its own arithmetic tests. `vec_div_lane` uses radix-4 restoring division
with leading-zero quotient-length skipping. The first two trial adders
also form the power-of-two mask and triple divisor during preparation.
The doubled divisor is a shift of the captured magnitude.
Fast paths take two cycles,
powers of two take three and the remaining cases take 5 to 36.

`vec_fp_exec` snapshots operand registers and streams independent elements
through two full `vec_fp_lane` instances. With `VECTOR_FP_LANES=4` at
VLEN 256 or 512, two
`vec_fp_fma_lite_lane` instances join them for arithmetic, miscellaneous
operations, comparisons and min/max reductions. These accept up to four
elements per beat. Conversions, estimates, divide and square root use the
two full lanes. A 32-entry destination
FIFO associates each beat with its instruction context, destination format,
aligned element index and active slots. Returned elements pack into one write
through the existing VRF port. Two instruction contexts retain destination masks,
pending writes and accumulated flags through ordered completion. A single
operand producer releases its snapshots after its final launch, so a register-
independent FP instruction can enter while older results drain when the context
permits overlap. Same-width FP16 sums retain exclusive ownership through
completion. Admission checks RAW and WAW against both contexts. With
`FROST_VEC_SUM_UNIT=0` it also checks WAR through each context's conflict
with the VIQ head. With the unit enabled, all FP instructions consume
their sources before admitting a younger FP writer and release source-only
reservations on producer finish. Each live owner registers its conflict
on allocation, on FP issue and on insertion into an empty queue. Other
issue paths wait for FP idle except when a paired dot or group uses
separate saved masks. The integer group's final read cannot affect the FP
check.
Stream launches read lane readiness, tag space and the in-order return check
registered a cycle ahead. The return join uses a registered nonempty flag.
Both tag flags include simultaneous launches and returns. Each context
also registers whether it can forward with the new occupancy, including
the forwarding class of a new owner on allocation. A returning beat
selects that flag by head context. Direct snapshot and capture compute the
next byte offsets while checking forwarding. A retry selects the current
offsets for extraction.
Qualified unmasked FP32/64 arithmetic can also consume rounded
beats from a finished producer before its writes drain. Both instructions must
start at element zero, write one register, and use the same element width; the
consumer cannot require more active elements than the producer supplies. Other
dependencies retain the register interlock. `vec_fp_forward` retains each
owner's rounded beats until reuse, and each consumer registers the selected
values before arithmetic launch. Completion can coincide with the final VRF
write, while flags remain registered and ordered. Admission uses registered
producer finish state, and no further reservation may follow that finish.
Each owner computes its allocation block independently; retirement removes that
owner's block on the same edge as before. The caller qualifies the executor's
issue pulse with readiness, and the FSM selects its entry state from that pulse.

Ordinary streaming work captures its first source group alongside the mask.
While those snapshots serve the current instruction, the free read addresses
can prepare a qualified queue candidate. Eligibility and producer length checks
are registered during preparation. Standalone executors without registered
context conflicts query hazards from the registered descriptor, which must match
the current candidate before admission with live owners; empty executors retain
direct acceptance. The instruction, register masks, width, length and start
position must stay stable across the VRF read latency with no external hazard;
conflicting writes restart it unless a rounded result supplies that source. A
prepared admission captures these operands and its decode together. Other
admissions retain the initial register-read stages for decode and scalar
NaN-box preparation. The [forwarding design](../../../../docs/vector_fp_forward.md)
details ownership and the preparation interlocks. The lane
registers each accepted operand set before enabling an arithmetic unit; returned
tags and results pass through another register before write formatting.
A per-lane metadata calendar selects each fixed-latency result. The executor
reserves strictly increasing return positions, preserving FIFO order across
mixed units and formats while equal-latency streams keep one beat per cycle.
When an equal-width FP stream finishes a register and its ports are free
of operand preparation, the final beat advances `vs2`, `vs1` and `vd`
addresses for general element-wise streams, `vs2` and `vs1` only for
streamed mask comparisons (`vmfeq`..`vmfge`), and `vs2` only for
streamed `vfredmin.vs`/`vfredmax.vs` reductions. Mixed widths use the
general address stage.

Unmasked `vfmv.v.f` broadcasts copy a prepared register pattern per transfer;
`vl` and `vstart` bound the byte enables. A tagged pending broadcast write waits
behind packed arithmetic writes. The final formatting edge can admit an
independent instruction while the old payload drains. FP mask comparisons
stream up to four elements per cycle, gather active bits into a
snapshot of old `vd`, and emit one final write when at least one element is
active (and no write when empty or fully masked). With two or four lanes, `vfredmin.vs`
and `vfredmax.vs` stream one element per lane per cycle
into a `LANES + 1` entry partial pool seeded from raw `vs1[0]`, collapse remaining
partials, and emit one final write when `vstart < vl` (preserving raw `vs1[0]`
with zero flags when all elements are masked, and writing nothing for
`vl == 0`). Masked `vfmerge.vfm` and slides retain sequential service. The
[floating-point accumulation guide](vector/README.md) describes sum order,
masking, and the serial path selected by `FROST_VEC_SUM_UNIT=0`.

Each `vec_fp_lane` shares one seven-stage `fp_fma_pipe` across FP16, FP32
and FP64 through `vec_fd_fma`, which boxes raw FP32 inputs and strips
result boxing. FP16 fields enter at the FP32 positions with their own
bias. Both the vector lane and the pipelined scalar shim enable the
`ENABLE_FP16` rounder and supply the half-format qualifier. Widening
arithmetic adds two stages before the shared multiply-add pipeline.
See [lane return ownership](vector/README.md#lane-return-ownership) for
the arithmetic and conversion latencies at the lane interface.

Each full lane has one `vec_fp_misc_multi`, `vec_fdivsqrt_multi`,
`vec_fp_estimate_multi`, `vec_f2i_multi` and `vec_i2f_multi`. Each fixed
pipeline accepts a new format every cycle and returns its registered format.
`vec_fp_estimate_multi` runs as a four-stage fixed-latency pipeline (unit depth
4, lane latency 6) across FP16, FP32 and FP64 with `o_pmu_normalize` tied low.
`vec_fdivsqrt_multi` uses separate radix-4 divide and square-root subtractors.
Special cases take three unit clocks. Power-of-two divisors and power-of-four
radicands take seven. An exact residual can also end iteration early. Maximum
latencies are 13, 20 and 34 unit clocks for FP16, FP32 and FP64 respectively,
plus two lane clocks. Probes for other formats retain independent ready bits.
Two `vec_f2f_widen` units do exact widening of either operand, and
the `vec_f2f` pairs do rounded narrowing.
A widening operation carries conversion invalid through the seven F/D stages.
Only the executor specialization can omit the already-wide B bypass. Widening
reductions use the ordered adder. The standalone lane keeps both bypasses.
The standalone broadcast cursor assumes `vstart << log2(EEW/8)` fits in 16 bits.
The CPU's `vstart` CSR stores only `clog2(VLEN)` bits (at most nine), and dispatch
rejects nonzero `vstart` for `vfmv.v.f`. Thus the standalone overflow values
`0x8000`, `0x4000` and `0x2000` for FP16, FP32 and FP64 cannot reach it through
the CPU. `vec_fp_test` checks CSR truncation and broadcast restart traps at all
three VLENs, including preserved destinations and flags.
Widening sum reductions accumulate at twice SEW. Compares merge their
result bit into the destination mask. `vec_fp_estimate_multi` computes `vfrec7` and
`vfrsqrt7` from the specification's 128-entry tables in a four-stage pipeline
that normalizes subnormal inputs via leading-zero count without a multiplier. Inactive elements raise no
flags. Only `riscv_pkg::VectorZvfh` enables half arithmetic, estimates
and half/integer conversions. It also makes SEW=16 FP arithmetic
legal; the FP16/FP32 conversions of Zvfhmin are always present.

Group ALU instructions, including whole moves and mixed-width add, subtract
and shift operations, stream through `vec_engine` back to back. They stall
on RAW hazards and while a compare builds its mask. Compares merge active result bits into the destination mask. The next
instruction can start setup during the compare's final accumulation and mask
write. A masked instruction reading that mask or a compare merging into the
same destination waits for the write before reading it. Register-independent
instructions pop from the VIQ and run concurrently with `vec_vmu`. A load
reserves its destination against reads and writes, and a store reserves its
source against writes. Whole moves reserve both encoded groups, and each
mixed-width operand reserves its own effective register group.
A group instruction can also issue while a single older
retired descriptor waits for acceptance. Its register mask must have passed
the same dependency check on the preceding cycle, and the head must have no
reserved descriptor entry. A second waiting descriptor holds group issue.
With `FROST_VEC_EARLY_LOAD=1`, arithmetic that is older than the waiting
descriptor issues without these conditions.
The next VIQ head's overlaps with each memory
context and the context's ownership after retirement are sampled separately
on the same edge. Their narrow registered verdicts combine for issue, so a
completed load or captured store releases its registers without another cycle.
Integer multiply, MAC, packed dot and reduction instructions can share
[`vec_int_exec`'s pipeline](vector/README.md#integer-multiply-and-reduction)
in issue order. Each MAC reserves its inputs until replacement or
completion. Other streams release their inputs on the last VRF read.
Crypto moves a streamable instruction's destination ownership into a
`tail_wr` slot on its last VRF read (`tail_wr_q[2..9]` for non-split streams
and `tail_wr_q[0..9]` for VLEN 128 split SHA-512) and clears its active source
and write masks on that edge; non-streaming crypto instructions keep their
full reservation until idle. All destinations stay reserved through
the last write. Other integer operations reserve all named registers
for the duration of execution. Independent FP instructions can overlap in
`vec_fp_contexts`. The default sum unit can finish a sum with an FP32 or FP64
result beside a younger FP instruction. Other exclusive reductions and
iterative FP instructions hold their context until completion. The executor
exports every live FP context's write and read/write masks through `vec_engine`
alongside the group pipeline's pending
write and read reservations so overlapping `vec_vmu` loads and stores preserve
all RAW, WAW and WAR dependencies. With `FROST_VEC_SUM_UNIT=1` a context exports its
read/write mask until it has read its sources, and its write mask after that.
Element results write only active body bytes, preserving tails and inactive
elements, and element-at-a-time mask results merge one bit into the previous
destination byte. The packed mask logical path writes each 64-bit beat whole and
puts the previous destination bits back outside `vstart..vl`. Widening and
narrowing operations permit the overlaps specified by their source and destination EEWs; reductions read
their seed before writing their scalar result. Each operand value follows the
same sequence of states for its instruction and configuration. A registered
read port and a byte-enabled write port serve the memory side.

## Subtle cases

These front-end hazards are easy to reintroduce. The code comments at each
site have the details.

### F1 fast-BTB validation, spanning branches, and false-BTB resteer

F0 predicts from `fetch_btb_2w` before instruction bytes return, so F1 checks
every arriving window's registered fast-BTB hit (`f1_req_q`) against the real
instruction stream before pushing parcels into `fetch_parcel_queue`:

- **Boundary, size, and opcode check**: Walking the four halfwords from the
  window's entry halfword (`f1_start_off_q` or `f1_carry_hi_q` from a spanning
  32-bit instruction in the prior window), F1 requires the predicted halfword
  `f1_btb_pos` to be a real instruction start, match `f1_src_btb_comp`, decode
  as a control-flow opcode, and be fault-free. If wrong-path code trained an
  entry on the interior halfword of a 32-bit instruction or a non-control
  instruction, F1 clears `btb_predicted_taken` on every pushed parcel, pushes
  all parcels of the window unchanged, restores the window's RAS checkpoint,
  and triggers an F1 resteer (`arm 5`) to the next sequential window: plus
  eight bytes from the current word, or plus four after a short window
  (or cancels a pending spanning target if `btb_is_span` was set). A short
  window rejects positions 2 and 3 and a 32-bit prediction at position 1
  unless the response certifies the complete non-spanning predicted window.
  Expansion clears only the width veto; it never clears a fault or span veto.
- **Spanning 32-bit branches**: A predicted-taken 32-bit branch starting at
  halfword 3 (`W+1` upper halfword) flags `btb_is_span`. F0 records its target
  and call/return metadata in `span_btb_pending_q` and steps sequentially to
  `W+2` for its upper halfword. `o_pc` steers to the predicted target when
  the `W+2` request launches, or when F1 accepts the response on the
  collapsed path. The `span_tail` contributes one parcel to the queue ahead
  of any target parcels, so PD receives the complete branch first. If `W+2`
  faults at F0 (`f0_span_fault_veto`), F0 suppresses the spanning redirect and any
  RAS push/pop and tags `f1_req_q.span_veto`. F1 marks the upper halfword
  faulting (`fetch_fault_hi`, `xtval = PC + 2`) and clears
  `btb_predicted_taken` at drain.

### Parcel-queue backpressure, zero-cycle bypass, and stalls

`fetch_parcel_queue` holds up to 16 halfwords across four parity-interleaved FF
banks and 8 window metadata records across two distributed-RAM banks. When the
queue is empty or holds fewer than four halfwords, drain bypasses parcels and
window metadata directly from F1 in the same cycle so CoreMark-critical paths
incur zero added fetch latency. Registered backpressure `o_stop_fetch` asserts
once next parcel occupancy reaches `STOP_PARCEL_THRESH` (8) or metadata
occupancy reaches `STOP_META_THRESH` (7), guaranteeing headroom for both the
arriving F1 window and one in-flight fetch. While `i_pipeline_ctrl.stall` is
high, drain leaves the queue head in place (`q_pop_count = 0`), and PD holds
its registers. F0/F1 can still fill the queue subject to backpressure, and
arriving parcels can bypass into an incomplete head bundle and make slot 2
valid before the stall clears. Any flush (`any_redirect` or reset) clears all
queue pointers, occupancy, and `o_stop_fetch` synchronously at the flop.

### Served-window tag check and retries

A provider can present a stale window after a redirect or cache miss. F1
compares both providers' registered 62-bit served-word tags
(`i_served_word_low` / `i_served_word_high`) against `f1_req_q.pc[XLEN-1:2]`
in parallel chunked trees. A mismatch drops the arriving window without pushing
to `fetch_parcel_queue`, leaves `o_fetch_live_claim` low, restores RAS, and
resteers `o_pc` back to `f1_req_q.pc` (`arm 5`), suppressing F0 prediction on
the retried launch (`f1_resteer_nopred_q`). The `served_window_resteer_fetch_fuzz`
test exercises this path under randomized fetch-latency fuzzing.

### Return address stack recovery

F0 updates `return_address_stack` speculatively on a launched call, return, or
coroutine swap predicted by `fetch_btb_2w` (or completed by a spanning branch),
suppressing any RAS operation when `o_pc`'s first word faults or a redirect or
F1 restore fires. Each F0 operation is registered by one cycle (`f0_ras_push_q`,
`f0_ras_pop_q`, `f0_ras_link_q`) to match `return_address_stack`'s pending-op
contract, so `o_top`/`o_tos`/`o_valid_count` reflect the prior cycle's op with
zero-cycle bypass while supplying the exact pre-op recovery point for the
launching window. Each window stores its pre-window RAS checkpoint
(`ras_ckpt_tos`, `ras_ckpt_cnt`, `ras_ckpt_top`) in `fetch_parcel_queue`
metadata and forwards it to PD and ROB dispatch.

Three sources restore the stack through one unified registered restore stage
(`ras_restore_q`, in priority order): EX misprediction or full-flush recovery
(`i_from_ex_comb.ras_misprediction`), an unstalled PD redirect (`pd_ras_restore`,
firing once on the cycle that releases the redirecting bundle from PD and
replaying the redirecting call/return/swap), and an F1 resteer or spanning-tail
fault (`f1_ras_restore_comb`). While `ras_restore_q` commits into `u_ras`,
`if_stage` forwards the post-restore top, pointer, count, and cached-region
shadow bit for non-pure-pop restores (and gates F0 prediction during a pure-pop
restore while reading the live stack on the next cycle). The `ras_cached_q`
flip-flops hold one bit per stack entry, its cached-region membership, in
lockstep with `u_ras` so `fetch_btb_2w`'s bare-mode tier check stays off
`u_ras` RAM. On a full flush, `u_ras_flush_checkpoint` unconditionally takes
ownership of RAS recovery (suppressing any stale checkpoint restore or
call/return replay from a coincident commit-time misprediction) and restores
either the live ROB head's pre-instruction pointer, valid count, and full
return address or, when the ROB is empty or a trap squashes a retiring ROB
head, its commit-tracked 16-entry architectural retired RAS pointer, valid
count, and top return address without replaying any discarded operation.

### BTB training order

BTB writes come from early recovery, commit-time recovery, and the correct
commits of conditional branches and, with `ColdReturnRedirect` set, of returns
and JALs.
Each is a read-modify-write of a 2-bit counter.
`ex_comb_synthesizer` picks one per cycle in priority order — early recovery,
commit-time recovery, slot-1 commit training, the deferred slot-2 BTB hold
register (`btb_s2_hold_*_q` in `misprediction_flush_controller`), and direct
slot-2 commit capture — and `if_stage`
registers the update by one cycle before writing `fetch_btb_2w`, so training
lands in order and back-to-back updates see each other via parallel early/late
counter RMW banks. When a slot-2 BTB update is blocked by recovery or slot-1
BTB training, `misprediction_flush_controller` moves it into the compact
BTB-only hold register (kept decoupled from one-shot slot-2 checkpoint freeing
and cleared on reset or a full flush), letting two consecutive dual-branch
commits train both slot-2 BTB entries without dropping the first. A slot-1
correct-commit update that loses its cycle is dropped, and a third overlapping
slot-2 update overwrites the capture slot; both cost accuracy only. The backing
BTB registers the selected JAL/JALR recovery update
(or a registered PD refresh), reads its set, finds its way, and writes the set
two cycles later; a refresh that misses writes nothing.

A JAL or JALR can train both the fast BTB and the backing BTB on early recovery
before retirement. If an older instruction subsequently traps on
the same side of bare-versus-Sv39 fetch, the trained target remains in both
tables after the jump is squashed (see
[Fast-lookup training, flushes, and safety guards](#fast-lookup-training-flushes-and-safety-guards)).
Neither table carries a privilege tag; a matching jump can use a surviving
entry and recover if its target differs, just as for an entry trained at
retirement.

### Target region limit

The fast and backing BTBs store the low `PhysAddrBits` bits of a target
(32 bits at the default 1 GiB DDR aperture, 33 with 2 GiB or 4 GiB, and
wider from 8 GiB up). They supply the upper bits from the PC, so they
cannot install targets outside the branch's `2^PhysAddrBits`-byte region
(4 GiB by default). Training with a target in another region clears
the indexed row's valid bit in the fast BTB without comparing the tag.
Even a not-taken tag miss can evict an aliasing branch in that row.
The fast BTB cannot supply a truncated target.

ITTAGE can predict a non-return JALR across that
boundary, for example a call through the procedure linkage table into a
shared library. The correction arrives in PD and costs two bubbles.
A matching low address in a different region still needs that correction.

A taken crossing conditional branch can also be predicted in PD. A
crossing JAL mispredicts. The return address stack holds full addresses
and can predict a crossing return.
Conditional branches (offsets up to ±4 KiB) and JALs (up to ±1 MiB) cross a
boundary only near one.

## Verification

`cpu_ooo` checks completion ownership on every active edge after observing
reset. Every valid ROB entry with stored `done=0` must have a physical owner:
an RS row or issue register, the FP dispatch buffer, a live FU pipeline or
result adapter, an addressed load queue, address-translation stage, addressed
pending SC, precise uncached store or memory completion stage, vector
extraction allocation, pending or active state, or a vector head-service flag.
With RVY, the capability unit's two stages and its result FIFO are owners
too.
Both registered CDB lanes, direct store completion and branch resolution
count on the edge that writes done. The exact ROB flush-clear predicate
also counts, so a partial flush does not excuse a surviving older entry.
A completed single step with the registered retirement hold set also owns
all remaining entries on behalf of the pending debug-entry squash. RS admission
and issue stop in this state, but younger ROB allocations can still arrive.
Each station has a separate copy of the completed-step bit for admission.
The copies set with the retirement hold and clear when Debug Mode entry
flushes the remaining entries. If a fatal stop prevents entry, reset
clears the hold and its copies. Debug Mode, halt requests,
fatal stops and armed steps by themselves do not excuse missing owners.
Ordinary stores waiting for retirement, committed stores and commit-only
vector metadata cannot own a ROB completion. Address-less load and SC slots
also cannot own it: the RS or translation stage must retain that work until
the address arrives. A precise uncached SQ entry needs both address and data;
an SC additionally needs its success permit or an already-sent request.
Misaligned assists start from an already-completed exceptional head and remove
it by flush before executing outside the ROB.

The assertion reports the missing tag, current head, head PC and
exception bit. It is under `ifndef SYNTHESIS`, including its reset arming
register and combinational masks. Checked simulation builds enable it with
`--assert`, which is the default for `TOPLEVEL=frost` and the native simulator.
`-DSYNTHESIS` excludes it, including in `formal/wfi_commit_guard.sby`;
no current formal target checks this assertion. There are no synthesized
ports, registers or datapath changes.
The check establishes retained ownership, not bounded progress: a retained
owner can still wait indefinitely for an external response or a broken
scheduler. It also does not check retirement of already-completed entries.
`vec_alloc_fault_test` exercises the faulted vector classes through the full
core; removing their completion-class flags makes this check fail as soon
as the allocated entry has no owner. The negative probes
`completion_owner_drop_debug` and `completion_owner_drop_step` suppress INT RS
admission during Debug Mode and before a single step completes. Run
`pytest tests/test_frost_signal_visibility.py -k completion_owner` through the
container to require the ownership assertion in both cases.

The [simulation cover points](../../../../tests/README.md#cover-points)
of the page-table walker count a walk discarded on the edge that accepts
or answers its PTE read, and a bus error on an interior PTE read. Those of
the data MMU count a matching walker response that arrives with a TLB hit
or on a recovery flush, and a walker fault that arrives while the live
operation holds a different VPN. Those of the trap unit count an interrupt
that takes priority over a memory-order replay, and WFI woken by a raw
pending source with no interrupt latched.

`ptw_bus_fault_test` makes PTE reads fail at both interior levels and
checks the load and store access faults that result, their trap values
and PCs, and that access succeeds once the mapping is repaired. Two loads
of adjacent L1D sectors then share one failed L2 fill, and the test checks
the older load's access fault and its address in `mtval`. `sstvala_fault_test`
checks the address of every bus-response access fault software can provoke
in simulation, in each privilege mode, delegated and not, bare and through
Sv39. Its registry entry injects the bus errors in the simulated DDR
model. The runner supplies the configured misaligned-access setting.
A misaligned DDR load must reach ECALL with the engine enabled and trap
at the load with it disabled. Only the enabled build runs the six extra
split-load fault checks.

`ptw_recovery_test` sweeps the cycle in which a branch resolves while a
load on its predicted path walks the page table for an unmapped page. Each
case first runs the branch not taken with a mapped load, to train the
predictor, and then taken; the taken target loads from a mapped page, with
or without an SFENCE.VMA first. The test checks the loaded data and that no
wrong-path page fault reaches the trap handler.

`timer_replay_test` sweeps a timer deadline across a coherent DMA write
that invalidates a speculative load, so that some deadlines bring the
interrupt to the ROB head with the load's memory-order replay. Older
divides hold retirement, and committed stores delay the replay at the ROB
head. The test checks one interrupt per transfer, its cause and saved
privilege mode, the stored data, and the DMA result.

The unit benches check the outcome of each of these cases at the module's
interface. The programs reach them in the whole SoC and check the architectural results,
and the [coverage report](../../../../tests/README.md#coverage) shows
whether they still reach them.

The fast-lookup training contract is pinned per mechanism:

| Mechanism | Proofs and tests |
|-----------|------------------|
| Decode admission and branch resolution | `early_redirect_completion` and `branch_prediction_resolution` formal proofs, plus `fast_btb_contract_test` (entries surviving same-side M-to-M traps/returns and `mstatus` writes, with the retired-PC check `next_pc_expected_q` armed and per-case reach assertions) |
| Parcel-queue FIFO, bypass, and false-BTB resteer | `fetch_parcel_queue` formal proof (FIFO order, metadata ownership, zero-cycle empty and partial bypass, `o_stop_fetch` threshold assertion, flush clearing, and free-bank write enables under caller headroom assumptions), `if_prediction_walk_past` formal proof (interior-halfword / size / opcode / fault false-BTB resteer, slot-2 ordering, drain-availability exactness, and emitted PC continuity), `if_stage` simulation headroom assertions and unit bench, `odd_halfword_pred_test`, and `fast_btb_contract_test` |
| Fault suppression and fault-packet veto | `if_fault_ras_veto` formal proof (`bmc`, `cover`, `prove`, and `prove_slot2_veto_redundant` proving intact `if_stage` never pairs a faulting slot 2, clears `btb_predicted_taken` on fetch faults, vetoes F0 spanning RAS ops on word-0 faults, and restores RAS on spanning second-word faults), `if_stage` unit bench, and `odd_halfword_pred_test` |
| Invalidation events and four-cycle hold | `btb_invalidate_hold` formal proof, `if_stage` unit bench (`test_btb_invalidate_four_cycle_hold`), `btb_mode_alias_test` (bare/Sv39 switch), `smc_predict_test` (`FENCE.I`), `debug_progbuf_btb_test` (Debug Mode), and `fast_btb_contract_test` (`SFENCE.VMA` and `satp` writes, with the retired-PC check `next_pc_expected_q` and reach assertions) |
| Backing BTB clear on every invalidation | `btb_invalidate_hold` formal proof (the clear request), `backing_btb` and `backing_btb_twin` formal proofs (a clear that starts at any time), `backing_btb_precompare_twin` formal proof (zero fields from every lookup during the clear), `if_stage` unit bench (every set, an invalidation during the clear and in its last cycle, a flush without one, and the fields PD receives during the clear), `cpu_top_boundary` (the direction-history bit of a jump rewritten under an old entry), and `fast_btb_contract_test` (`FENCE.I` over a rewritten jump, and a clear after each invalidation and at no other time) |
| Backing BTB and ITTAGE in Debug Mode | `if_stage` unit bench (no training, and no refresh on either edge of Debug Mode) and `debug_progbuf_btb_test` (no hit reaches PD) |
| Backing BTB hit vetoes | `pd_backing_redirect` formal proof (`prove_indirect`), `pd_stage` bench (non-jump, illegal, fault, bubble, and size-mismatch vetoes in both slots), and live `p_pd_redirect_registered_veto_exact` and `p_pd_redirect_target_boundary_exact` in `pd_stage` |
| Halfword key of the tagged direction predictor (`TageHalfwordKey`) | `tage_predictor_twin` (`*_halfword_key` tasks: both halfwords' matches), `if_prediction_walk_past` (`tage_start_prove`: each slot's lookup belongs to its start) and `if_slot2_precompute` (`if_slot2_halfword_bmc`: the precomputed slot-2 selection), the `tage_predictor` and `if_stage` benches against a scalar predictor with the switch off and on (`*_halfword_key`), and the opposite branch pairs of `odd_halfword_pred_test` |
| Cold return redirect and commit-time jump install (`ColdReturnRedirect`) | `pd_backing_redirect` (`prove_cold_return` and `bmc_cold_return`) and `pd_id_slot2_redirect` (`pd_id_cold_return_bmc`) formal proofs with the switch set, `pd_history_twin` (`prove_cold_return`: outputs unchanged on traces that exclude every cold-return pattern, including one in the data of a slot-2 bubble), `pd_stage_cold_return`, `ex_comb_synthesizer_cold_return` and `if_stage_cold_return` benches (each blocking condition in both slots, return and JAL weak-installs from either commit slot, 100 visits to one return, and promoted call/non-call JAL installs), and `cpu_top_boundary` (the return behind an `ECALL`, in either build) |
| Indirect jumps between Sv39 regions | `odd_halfword_pred_test` counts misses and cycles for fixed and alternating calls with equal low addresses and a jump back to the caller's region. Case 6 selects the target without branching and requires fewer than 64 misses per 128 calls in each loop. Case 7 adds an alternating BEQ, reports whether the same limit holds and allows one extra miss per call. |
| ITTAGE overrides of taken fast hits | `pd_backing_redirect` proves the push and pop controls in both slots. `pd_history_twin` checks the replayed link. `cpu_top_boundary` checks the restored stack on a call and a plain jump and the matching RET prediction. |

Most front-end modules and `cpu_ooo` glue submodules have their own cocotb
bench, such as `if_stage`, `backing_btb`, `return_address_stack`, `tage_predictor`,
`ittage_predictor`, `fetch_provider`, `immu`, and `decoded_bundle_queue`.
Whole-program tests run the integrated core; the `*_fetch_fuzz` variants, such as
`branch_pred_test_fetch_fuzz`, `odd_halfword_pred_test_fetch_fuzz`, and
`served_window_resteer_fetch_fuzz`, add random fetch gaps with
`FETCH_VALID_FUZZ=1`.
The `if_stage` bench covers reset, zero-cycle empty and partial bypass across
native, compressed, and cross-window spanning instructions, parcel-queue
buffering and `o_stop_fetch` backpressure under stall, multi-cycle fetch gaps
and collapsed-lead acceptance, served-word tag-mismatch resteers, F0 fast-BTB
prediction and spanning-branch completion, interior-halfword false-BTB resteers,
RAS call/return/restore, fetch faults and slot-2 fault deferral, PD redirect
stall gating and trap priority, four-cycle BTB invalidation hold, and backing
BTB window lookups, clears, and Debug Mode masks. Boundary cases cover
compressed jump-table entries, return targets followed by a jump, unpredicted
native pairs, native instructions entered at the last halfword, and complete
later-line predictions with word-1 faults. Provider benches vary the live width
hint during a delayed held request and check both partial and complete
publication.
Formal targets cover the decoupled parcel queue (`fetch_parcel_queue`), packet
and predecode contracts (`predictor_fetch_contract`, `if_slot2_precompute`,
`if_prediction_walk_past`, `if_fault_ras_veto`), RV64C predecode
(`rvc_predecode` checks every 16-bit parcel against the reference decompressor),
the TLBs and walker, and the CSR file and trap unit.

A simulation check in `cpu_ooo` follows the architectural PC across every
retirement, so it runs in every whole-program test. Each instruction that
retires must sit at the next PC of the one before it: the sequential PC, or
the resolved target of a taken branch or jump. Slot 2 must sit at slot 1's
next PC. A trap, interrupt or Debug Mode entry must save that next PC, and an
xRET must sit at it. The trap or xRET target then becomes the next PC, and
reset restarts the check. Two takes save a different PC: an interrupt or halt
request taken while a legal WFI waits at the head saves the PC past the WFI
(a second WFI held behind the woken WFI has yet to execute),
and a fault of the misaligned-access engine saves the PC of the instruction
its assist took. The check tracks both cases itself rather than reading the
core's own state for them. A Debug Mode go discards its saved PC and is not
checked. The first wrong retirement stops the simulation with the PC that
retired, the expected PC, and the last retirements.

The same block checks the contracts that the `rob_retire_successor` proof
assumes on the ROB's ports: each allocation is at the predicted next PC of
the one before it until a barrier, each branch entry gets one branch update whose
misprediction flag matches the prediction the entry was allocated with, and
the other port rules listed in the [formal guide](../../../../formal/README.md).
The proof is bounded: it checks six cycles from reset, and it holds early
misprediction recovery off. The bounded check has a 60-minute timeout and
cover has a 5-minute timeout. Both share the 240-minute
`Payload twin and retire` CI job with `rs_payload_twin_bmc_commit_2`.
Retirement order across early recovery, and across longer sequences, rests
on the simulation check alone.

The front end keeps allocating behind an instruction that traps or carries a
fetch fault, and those allocations need not follow the predicted next PC: an
illegal or `c.ebreak` compressed slot 1 drops its slot-2 partner, and fetch
steps past a faulting instruction by a size taken from arbitrary bytes, which
can differ from the size its parcel decodes to. An allocation may leave the
order when the allocation before it, which for slot 2 is slot 1, has not
completed without an exception. That entry is the barrier: the check requires
that it never completes without an exception while it is valid, so it traps,
and every allocation behind it is free until the flush that removes it. A
partial flush that keeps the barrier, the early recovery of a younger branch,
leaves it in force. The proof shows that nothing allocated behind a barrier
retires; it covers only commit-time recovery, which empties the reorder
buffer, so the barrier across an early recovery rests on the simulation check
alone.

See the [test runner](../../../../tests/README.md) for commands and the
[formal guide](../../../../formal/README.md) for proof scope and assumptions.
