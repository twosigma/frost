# Tomasulo Wrapper

`tomasulo_wrapper.sv` assembles the out-of-order back-end. `cpu_ooo`
instantiates it once. It contains the reorder buffer (ROB), register alias
table (RAT), four reservation stations, the load and store queues (LQ, SQ),
the data MMU, the two-lane CDB arbiter, and the functional-unit shims and CDB
adapters, plus the logic that connects them: commit and CDB registration,
flush distribution, store-conditional resolution, the dispatch buffer for the
FP station, and the early store-address path. The
[back-end overview](../README.md) explains how the pieces fit together.

## What it instantiates

| Block | Count | Notes |
|-------|-------|-------|
| [`reorder_buffer`](../reorder_buffer/README.md) | 1 | |
| [`register_alias_table`](../register_alias_table/README.md) | 1 | |
| [`reservation_station`](../reservation_station/README.md) | 4 | INT, MUL, MEM, FP |
| [`load_queue`](../load_queue/README.md), [`store_queue`](../store_queue/README.md) | 1 each | |
| [`dmmu`](../../mmu/dmmu.sv) | 1 | Sv39 data translation between MEM_RS issue and the LQ/SQ address updates, bypassed while translation is off. The page-table walker lives in `cpu_ooo`, reached through the `*_walk_*` ports. |
| [`cdb_arbiter`](../cdb_arbiter/README.md) | 1 | Two lanes |
| [`fu_cdb_adapter`](../fu_cdb_adapter/README.md) | 7 (8 with `VECTOR=1`) | One per FU slot (ALU, ALU2, MUL, DIV, MEM, FP engine/div, FP pipe, plus vector-config on slot 5 when `VECTOR=1`) |
| [FU shims](../fu_shims/README.md) | 4 | `int_alu_shim` ×2, `int_muldiv_shim` (feeds both the MUL and DIV slots), `fp_shim` |

The MEM slot's adapter has no shim: its input is a mux of the registered store
fault, the registered SC result, the held uncached-store completion, and the
LQ result. INT_RS's port-0 issue
packet also goes out on `o_rs_issue` to branch resolution in `cpu_ooo`, and
`o_rs_issue_branch_predicate_tag` is a separate register copy of its ROB tag
that branch resolution uses only for its checkpoint and age compares.

Glue that is large enough to stand alone lives in submodules:

| Submodule | Directory | Contents |
|-----------|-----------|----------|
| `commit_bus_pipeline` | `commit_bus/` | Registers of both ROB commit slots and their decoded fields |
| `dispatch_rs_router` | `dispatch_routing/` | Per-station dispatch valids for both slots, and the slot-1 intent signals |
| `sq_early_addr_pipeline` | `store_addr/` | Early store addresses for both dispatch slots, with persistent repair |
| `sc_pending_unit` | `atomics/` | Store-conditional table and fire decision |
| `lq_coherence_port` | `coherence/` | The core's side of the DMA coherence handshake: holds atomics off an admitted line, invalidates the LQ's copies, and marks loads that observed the line for replay (see the [cache library](../../../../lib/cache/README.md)) |
| `mem_wakeup_merge` | `wakeup/` | Early load wakeup for INT_RS, MUL_RS, MEM_RS, and FP_RS |
| `tomasulo_perf_counters` | `perf/` | The back-end profiling counters |

The rest stays in `tomasulo_wrapper.sv`: CDB registration, flush
distribution, the MEM-slot input mux, the FP dispatch buffer, and the shim and
adapter wiring.

## Parameters

| Parameter | Default | Effect |
|-----------|---------|--------|
| `SPLIT_RS_DISPATCH` | 0 | 1: per-station dispatch packets for both slots, as the CPU uses. 0: the single-slot `i_rs_dispatch` bus, decoded by `rs_type`, for wrapper benches |
| `ENABLE_DISPATCH_DONE_REPAIR` | 0 | Answers dispatch's done-repair queries from the ROB (see the [reservation station](../reservation_station/README.md#done-repair)) |
| `ROB_SHARED_LINK_BANK` | 0 | Shares the ROB value memories' allocation link bank when dispatch allocates at most one branch per pair. Enabled by `cpu_ooo` |
| `INT_RS_DEPTH` | 16 (`riscv_pkg::IntRsDepth`) | INT_RS entries: a power of two from 2 to 32, the ROB depth. It changes only INT_RS and the width of its occupancy count; with `AGE_BRANCH_SCHED=1`, port 1 scans all `INT_RS_DEPTH` entries |
| `EARLY_LOAD_WAKEUP` | 1 (`riscv_pkg::EarlyLoadWakeup`) | [Early load wakeup](#early-load-wakeup) |
| `INT_B2B_WAKEUP` | 1 | INT_RS [back-to-back wakeup](#back-to-back-integer-issue): while the FP admission guard permits it, dependent ALU operations can issue on both port 0 and port 1 (`B2B_PORT1=INT_B2B_WAKEUP`) in the cycle after their producers |
| `MEM_B2B_WAKEUP` | 1 | With `INT_B2B_WAKEUP` and the FP admission guard open, MEM_RS wakes from INT_RS's stage-2 registers: a load or store can issue in the cycle after the ALU operation that computes its address base or store data |
| `MUL_B2B_WAKEUP` | 1 | With `INT_B2B_WAKEUP` and the FP admission guard open, MUL_RS wakes from INT_RS's stage-2 registers: a multiply can issue in the cycle after the ALU operations it reads |
| `MEM_RS_FP_STORE_SCOPE` | 1 (`riscv_pkg::MemRsFpStoreScope`) | 1: FP work closes the admission guard only while MEM_RS holds at least two operations and one of them is an FP store. 0: any two operations close it |
| `MEM_RS_FP_COOLDOWN_SHORT` | 0 (`riscv_pkg::MemRsFpCooldownShort`) | 1: the admission guard reopens after 4 consecutive cycles without the overlap that closes it. 0: after 16 |
| `CL_PRODUCT_WAKEUP` | 0; 1 in `cpu_ooo` | With `EARLY_LOAD_WAKEUP`, INT_RS can wake a consumer of any completing multiply a cycle before the product's registered broadcast when [lane 1 is idle, no load result is staged, and the FP admission guard is open](#early-carry-less-products) |
| `PREPARE_LOAD_WHILE_BUSY` | 1 (`riscv_pkg::PrepareLoadWhileBusy`) | LQ: stage a load while the memory port is busy; the wrapper may separately permit unrelated L0 hits during buffered Normal stores and older Normal reads |
| `LQ_PROBE_LAUNCH` | 0; 1 in `cpu_ooo` when `CACHED_TIER_EN` is set | LQ `PROBE_LAUNCH`: an ordinary cached load reads memory during its store-queue probe ([load queue](../load_queue/README.md#launch-during-the-probe)) |
| `CACHE_NORMAL_MEMORY` | 0 | FROST enables the optional Normal read-cache/write-through policy outside the pages occupied by the debug slice |
| `NORMAL_MEMORY_WRITER` | 0 | A second port can update Normal data during execution. Enable the read-fence and acquire (`LR.aq`/`LR.aqrl`, `SC.aqrl`) load hold and clear L0 when one reaches the ROB head under Normal caching. |
| `CMO_HOME` | 0 | Route cached-DDR Zicbom CMOs to the coherent hierarchy (`store_queue` `CMO_HOME`) |
| `MEM_RESPONSE_ERRORS` | 0 | Enable memory response errors in the LQ, precise uncached stores in the SQ (`PRECISE_UNCACHED`), and uncached L0 bypass (`CACHE_UNCACHED_DATA=0`); `cpu_ooo` passes `VARIABLE_UNCACHED` |
| `L0_CACHE_DEPTH` | 128 (`riscv_pkg::LqL0Depth`) | LQ L0 entries; FROST passes 512 with Normal read caching |
| `L0_STORE_DEFER` | 0 | Deferred LQ L0 store write (load queue README, L0 cache); FROST sets it with Normal read caching |
| `ENABLE_L0_CACHED_STORE_UPDATE` | 1 (`riscv_pkg::NormalL0CachedStoreUpdate`) | With `CACHE_NORMAL_MEMORY`, a plain cached store (not SC, `cbo.zero`, NC or IO) updates a matching L0 dword or allocates a full one at its router write, except during a coherent cut hold; see the [load queue](../load_queue/README.md#cached-stores). 0 clears the dword |
| `CACHED_TIER_EN` | 1 | Pass the hart's cached-tier availability to the load queue for its DDR access check |
| `CACHED_BASE`, `CACHED_SIZE_BYTES` | `riscv_pkg::DdrBase`, `riscv_pkg::DdrCapacityBytes` | Cached (DDR) region, for LQ and SQ tier tagging |
| `PERF_COUNTERS` | 1 | 0 leaves out `tomasulo_perf_counters`; `o_perf_counter_data` then reads zero |
| `VECTOR` | 0 | 1 enables vector CSR legality at ROB allocation while `mstatus.VS` is not Off, runs `vsetvli`/`vsetivli`/`vsetvl` in `int_muldiv_shim` through `u_vcfg_adapter` on CDB slot 5, exports `o_vcfg_commit` and `o_vcfg_in_flight`, and passes `VECTOR` to `load_queue` for vector low-BRAM store invalidations (`i_vec_inval_*`) |
| `VLEN` | 256 | Vector register width in bits (128, 256, or 512), passed to `int_muldiv_shim` for `vec_cfg_unit` when `VECTOR=1` |
| `REGISTERED_SECTOR_MATCH` | 0 | Register the LQ's same-sector matches against coherent L1D store pushes and atomic state; `cpu_ooo` sets 1 |

`cpu_ooo` sets `SPLIT_RS_DISPATCH=1`, `ENABLE_DISPATCH_DONE_REPAIR=1`,
`ROB_SHARED_LINK_BANK=1`, and `REGISTERED_SECTOR_MATCH=1`, passes
`VARIABLE_UNCACHED` to `MEM_RESPONSE_ERRORS`, and passes its own values for the
rest. Its `PERF_COUNTERS` defaults to 0; FPGA builds choose it with
`build.py --perf-counters`.

## Dispatch routing

`dispatch_rs_router` turns the dispatch packets into a valid bit per station
and slot, and a slot-1 intent bit per station that each station uses to pick
slot 2's entry early. All of them are gated by `i_backend_recovery_hold`. Each
station reports full and full-for-2 status to dispatch; for FP_RS the
wrapper adds its one-entry dispatch buffer to that count. The LQ and SQ
allocate from the MEM_RS packets of both slots, slot 1 first.
The wrapper passes live SQ slots with their beat keys, and the post-commit
write buffer's beat sets and veto, to the
[LQ capture check](../load_queue/README.md#staging-and-the-sq-check).
These are physical addresses, so the shortcut also works under translation.
Probe and forwarding results still merge as usual.

Dispatch checks MEM_RS capacity for `FENCE` and `FENCE.I`. Both are complete
at ROB allocation and use neither queue. The ROB serializer handles store
drain and instruction synchronization. Plain `FENCE` retirement leaves
younger work in place, so an unissued row could outlive its ROB tag. The
wrapper excludes it from both MEM_RS slots and from slot-1 intent, leaving
the first free entry for a paired slot-2 operation. `FENCE.I` still takes a
row and its retirement flushes any remaining work. `SFENCE.VMA` delivers
its address and ASID operands through MEM_RS to the ROB.

With strict Normal reads or `NORMAL_MEMORY_WRITER=1`, the wrapper selects the
oldest live instruction among qualifying read fences, `LR.aq`, `LR.aqrl` and
`SC.aqrl`, counting from the ROB head across wrap. Both dispatch lanes record
this class by ROB tag (AMOs already block younger loads via `older_amo_dep`,
and Zalrsc permits `SC.aq` without `rl` to behave like plain `SC`), and the
ROB valid vector removes retired and flushed entries.
The [load queue](../load_queue/README.md#read-fences)
holds younger loads while that instruction is live. The shared and split dispatch tests check store draining, instruction sync,
SFENCE operand capture, and mixed fence/store pairs at MEM_RS capacity.

## Flush coordination

The wrapper receives four flush inputs and distributes them, with the ROB head
tag for age comparisons, to every block.

| Input | Raised for | Effect |
|-------|------------|--------|
| `i_flush_en`, `i_flush_tag` | Branch misprediction recovery | Partial flush: removes work younger than `i_flush_tag` |
| `i_flush_all` | Trap, xRET, and FENCE-class recovery (FENCE.I, SFENCE.VMA, a translation CSR write) | Full flush of everything, including the ROB and RAT |
| `i_flush_after_head_commit` | Commit-time recovery, after the mispredicted instruction retired at the head | Everything left is younger, so the speculative blocks take it as a full flush |
| `i_early_recovery_flush` | Execute-time (early) branch recovery | The LQ's partial-flush input |

The speculative blocks (the stations, adapters, FU shims, data MMU, SC table,
FP dispatch buffer, coherence port, and the CDB arbiter's `i_kill`, which
suppresses both lanes on a full flush) use two derived terms:
`speculative_flush_all = i_flush_all || i_flush_after_head_commit` and
`speculative_flush_en = i_flush_en && !i_flush_after_head_commit`. The LQ takes
`speculative_flush_all` as its full flush and `i_early_recovery_flush` as its
partial flush. The ROB, the SQ, and the store early-address path take the raw
inputs; the ROB and SQ handle commit-time recovery themselves, and the SQ keeps
committed stores through it. The RAT takes `i_flush_all` only, because
misprediction recovery restores a RAT checkpoint through its own interface.

Since commit-time recovery becomes a full flush, every partial flush that
reaches the speculative blocks and the LQ comes from early recovery. The
wrapper asserts that `i_early_recovery_flush` equals `speculative_flush_en`
whenever `speculative_flush_all` is low. When they differ, the LQ's full-flush
input is also high and clears everything visible.

The FP shim enables `LAUNCH_SQUASH`: a launch that a flush covers is killed
in its first decode cycle, and busy stays low for that discarded cycle. This
relies on FP_RS issuing nothing in the cycle after a flushed issue, which
holds because the station and the shim use the same speculative flush
signals and ROB head tag.

`i_backend_recovery_hold` is not a flush. While it is high, the wrapper blocks
dispatch into every station, blocks issue, and holds the FP dispatch buffer.
A fatal memory error stops architectural retirement and new data-side requests
from its latched flag, on the cycle after the failure. Front-end admission
stops through local fatal registers one clock later. The execution-only
hold also reaches the wrapper one clock later, keeping
the fatal flag out of the branch completion path; results produced in that
interval cannot retire or launch new side effects.
The early-recovery controller registers the combined execution hold on the
same edge as its early-recovery pending bit. A full flush cancels the early
request but leaves a sampled fatal request asserted. Reset clears both.

Some wide payload registers are written even when the write will be
discarded. The SQ writes a store's address and data payload even if the store
faults or a flush kills it, and the SC table writes a tag and address even
when a same-cycle flush vetoes the entry. The coherence observation table
also writes a pending line even if reset or flush discards the observation.
A separate valid bit, which does see reset, flush, or fault, is the only
thing that makes each payload observable; a later insertion overwrites the
payload on the same edge that sets its valid bit. The data MMU's pre-kill
result pulses follow the same pattern: the SQ uses
`dmmu_out_sq_capture_valid` for payload only, the SC table uses
`dmmu_out_sq_capture_valid && dmmu_out_is_sc` for its physical-address payload
while keeping `sct_addr_valid` gated by `dmmu_store_ok && dmmu_out_is_sc`, uses
`mem_rs_issue_staged && mem_rs_issue_is_sc` for issue-time payload capture into
free slots (keeping the original VA in distributed RAM for coherent fault
reporting), and
the LQ uses
`dmmu_out_lq_capture_valid` as its address-update valid because a flush clears
the targeted LQ entry on the same edge.

## Commit and CDB registration

The ROB's commit outputs are combinational. `commit_bus_pipeline` registers
both commit slots, and every internal consumer (RAT commit, SQ commit, SC
discard, the LR reservation clear, and the coherence port) uses the registered
view. The combinational buses are also exported (`o_commit_comb`,
`o_commit_comb_2`) for `cpu_ooo`'s same-cycle misprediction detection.

The registered commit valids are masked by the full flush (`i_flush_all`) in
the flush cycle itself. The valid register clears on the flush edge, but
without the mask its old value would stay visible for that cycle, and a
commit overlapping a trap, xRET, or FENCE-class flush could perform one more
architectural side effect. The SQ's forwarding scan uses the unmasked copies
(`*_valid_raw`); its result is discarded on a flush cycle anyway.

The SQ also receives the ROB's raw store-commit pulses for both slots
(`i_commit_valid_comb`, `i_commit_valid_comb_2`), a cycle before the registered
commit reaches it. They keep its committed-empty status from reading empty
while a just-committed store is still on its way, which a trap such as a timer
interrupt could otherwise act on and squash the store (see the
[store queue](../store_queue/README.md)).

`o_fence_class_flush_event`, `o_translation_csr_commit_shadow`, and
`o_fence_i_flush` come straight from the ROB; `o_fence_i_flush` is the
registered fence event. For FENCE.I and SFENCE.VMA it coincides with the
instruction in the registered commit bus, whose `is_fence_i` bit is set. For a
translation CSR write it arrives a cycle after the CSR has left that bus, with
`is_fence_i` clear. So a registered `is_fence_i` implies `o_fence_i_flush`, but
not the reverse. `cpu_ooo`'s early recovery relies on the forward direction,
which the wrapper formal target checks. `o_tlb_invalidate` is the ROB's
SFENCE.VMA window OR the CSR file's `i_csr_translation_flush_req`.

Both CDB lanes are registered once after the arbiter. The ROB and stations
receive the registered lanes; INT_RS, MUL_RS, MEM_RS, and FP_RS also receive
early load results as described below. The grants stay combinational, so an
adapter can clear its holding register in the cycle it is granted. The
wrapper also keeps copies of each lane's register for particular consumers
(per-station tag copies, INT_RS and MUL_RS copies with their own issue-compare
tags, INT_RS's issue-compare valid, four further copies of that tag for
INT_RS's entry compares (two in a two-entry INT_RS), the ROB's head-match tags,
and a 64-bit copy for the store early-address path). Simulation assertions
check that the station and SQ copies always match the main register.

A registered ALU result does not store a second copy of the ALU output. For
other sources the registered value comes from the arbiter's value tree. For a
live ALU or ALU2 result the wrapper registers only a select bit, and after the
edge takes the value from that ALU adapter's holding register, which captured
the same result on the same edge. This works because the adapter captures
every valid ALU result, which follows from the rule in the next section. The
[CDB arbiter](../cdb_arbiter/README.md) describes the live-value path.

## CDB adapters

| Slot | Adapter | `ALLOW_GRANT_REFILL` | `REGISTER_OUTPUT` | Other |
|------|---------|----------------------|-------------------|-------|
| 0 | ALU | 1 (default) | 0 | `ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0` |
| 7 | ALU2 | 1 (default) | 0 | `DEPTH=2` two-entry FIFO with `INPUT_YOUNGER_PRECOMPUTED=1`; `o_result_pending` marks occupancy >= 1 and `o_result_full` marks occupancy 2 |
| 1 | MUL | 0 | 0 | `ALWAYS_GRANTED=1`: highest priority; pending is constant zero; `DIRECT_MUL=1` presents the tracker tail without a FIFO (see the [adapter proof](../fu_cdb_adapter/README.md)) |
| 2 | DIV | 0 | 1 | |
| 3 | MEM | 0 | 0 | `ALWAYS_GRANTED=1`: second priority on a two-lane bus; pending is constant zero |
| 4 | FP engine and divider | 0 | 1 | |
| 6 | FP pipeline | 0 | 0 | Fed by `fp_shim`'s result FIFO, which pops whenever the adapter holds nothing |

Slot 5 (`FU_FP_MUL`) carries the vector-config unit's results through its own
registered adapter when `VECTOR` is set. The wrapper keeps a side record per ROB
tag of each vector-config result (new `vtype`, `vl`, VLMAX, whether rs1 was
x0) and, when that tag commits, presents the `vl`/`vtype` update to the CSR
file on `o_vcfg_commit`. Slot 6 (`FU_FP_DIV`) carries the FP pipeline's adapter
and `cpu_ooo`'s test input, which the vector unit drives with its off-head
vector-to-scalar results and ROB-head completions (held until granted) and
which is zero without the unit. The test input takes the
slot first: the arbiter sees it whenever it is valid, and the FP pipeline
adapter's grant is slot 6's grant without it; slot 5's test input does the same without
the unit.

With refill off, a granted adapter always returns to idle.
`REGISTER_OUTPUT=1` removes the same-cycle pass-through, adding a cycle to
every DIV, FP engine/divider, and vector-config result (the FP pipeline adapter
keeps `REGISTER_OUTPUT=0`). The [adapter README](../fu_cdb_adapter/README.md)
describes each parameter.

A pending ALU adapter and a full ALU2 adapter receive no input. The
common enable `int_rs_issue_ready_base` requires `i_rs_fu_ready` and
no `i_backend_recovery_hold`. It gates both issue and refill on both ports.
When enabled, either empty stage-2 register can refill regardless of
adapter occupancy.

- Port 1 can issue a staged packet at ALU2 occupancy zero or one.
- Port 0 can issue if the ALU adapter is idle or the packet is a
  non-writing conditional branch. When the ALU adapter is pending,
  a non-`JALR` writer can issue through ALU2 if port 1 is empty and ALU2
  has space (`alu_result_via_alu2`). The older result keeps the ALU slot.
- A `JALR` waits for the ALU adapter because its branch update marks it
  done before its link broadcast. Keeping its link in the ALU slot lets
  the held-result mask below guard retirement.

The wrapper uses the registered stage valid, writeback and JALR signals
to select the port and form admission and adapter input valids. The issue
packets depend on ready. The ALU adapter uses
`ALLOW_GRANT_REFILL_PAYLOAD_WRITE=0` and captures each valid result.
ALU2 captures idle arrivals for live restore. At occupancy one or two
the arbiter takes the held front value through its fallback tree so a
replacement on grant cannot disturb the registered broadcast.

While the ALU adapter holds a result, the wrapper marks that entry in the
ROB's `i_result_held`, a register with one bit per entry beside the adapter's
pending bit, and the ROB does not count a marked head as done. While the
adapter holds head+1's result, the wrapper keeps slot 2 from retiring
(`i_widen_commit_ok`). Only a JALR, done on its branch update, can be done
while its result is held; the
[tag-reuse rule](../README.md#cdb-priority-and-tag-reuse) explains why it must
wait. The mask joins the per-entry done bits rather than cpu_ooo's commit
hold, which arrives late in the cycle. Simulation checks that no entry retires
while either ALU adapter holds its result, and that the mask matches the
adapter; formal checks both for the ALU adapter.

Test inputs `i_fu_complete_0` to `i_fu_complete_7` also feed the arbiter slots.
Slots 0 to 5 and 7 fall through to `i_fu_complete_*` only when that slot's
adapter presents nothing (always for slot 5 when `VECTOR=0`). On slot 6,
`i_fu_complete_6` takes priority over `u_fp_pipe_adapter`; `cpu_ooo` connects
`i_fu_complete_6` to the vector unit's scalar and ROB-head completions and ties
the other seven ports to zero.

## FP dispatch buffer

FP_RS does not take dispatch packets directly. A one-entry buffer in the
wrapper captures the packet, applies done repair to it, and then passes it to
the station, so the station ties its own repair inputs to zero. Only slot 1
carries FP compute ops, so the buffer uses repair channels 1 to 3, one per
source (an FMA takes three).

With done repair disabled (the standalone default), the incoming packet
snoops both registered CDB lanes on the capture edge. This includes a refill
as the previous packet enters FP_RS. Already-ready sources keep their values,
and lane 0 has priority for each unresolved source.

With done repair enabled, as in the CPU, the buffer captures the raw packet.
The ROB records a coincident broadcast and supplies its value in the next
cycle (E1), marked by `fp_pending_repair_capture_q`.

- If a source is unresolved and was queried, the buffer holds the packet
  through E1, merges the response, and passes it on in E2 at the earliest. A
  packet with nothing to repair can pass in E1.
- Both CDB lanes update a buffered packet in every cycle it waits. Lane 0 wins
  over lane 1, and both win over the repair response.
- Repair responses are accepted only in E1, so a packet held longer by
  recovery or a full station cannot take a later query's response for the
  same tag.
- The buffer decides at capture whether to hold in E1, from its
  unresolved-source bits alone. That relies on dispatch querying every
  unresolved source, which production dispatch does. It can take a new packet
  in the cycle it passes one on, except during the repair window.
- A full flush empties the buffer, and so does a partial flush when the
  buffered packet is younger than the flush tag. No packet passes during a
  flush or `i_backend_recovery_hold`.

## Store address pipeline

A store's address can reach the SQ before MEM_RS issues the store while
pointer masking is off. When a store dispatches with its base register ready,
`sq_early_addr_pipeline` registers the
base and immediate, adds them in the next cycle, and writes the address into
the store's SQ entry, matched by ROB tag. Each dispatch slot has its own
registers, adders, and SQ update port. Each sum's device-region flag is formed
beside its adder: the test that the upper half is zero reads the operands bit by
bit and waits only for the low half's carry.

With Ssnpm masking enabled, stores receive their addresses at MEM_RS issue.
The issue base is sign-extended from bit 56 or 47 before addition. For the
supported physical maps and Sv39, every accepted address equals the ignore
transformation of the effective address; rejected sums can differ in the
ignored bits. The store PMA check and the test that an untranslated store
completes at issue take the base as issued and apply the mode only to terms
of the operands (`coherent_store_pm_select`). With FROST's bounded map the
page decoder's upper-bit qualifiers are whole groups of base bits, and the
mode chooses the groups each masked base needs; the completion test reads
the sum's low bits, which are the same for every mode, and decides the upper
bits from the operands bit by bit, with the mode choosing between the terms
of each base. The other conditions of the store's issue, among them the
permission check of the capability builds, meet the region test and the page
verdict in one last gate. Data fault values use the exact transformation, and
the misaligned-access engine starts from that value. A senvcfg write updates the
registered PMM on the CSR write edge, before a younger store can allocate.
CSR serialization and full flushes prevent an early-address candidate from
surviving a mode change.

The CSR file registers six copies of the data translation mode. They drive
the early SQ selection, each early address bus, the SQ address and data
updates, and the LQ update. All six sample the same privilege and satp state
as the data MMU on every edge, including a trap or a CSR write.

A store whose base is not ready becomes the slot's repair candidate. Dispatch
asks the ROB about its base, and the answer arrives on the slot's own
done-repair channel (1 for slot 1, 4 for slot 2) in the next cycle. When the
answer reports the base done, the match is registered with the store's ROB tag
and immediate beside the channel's base, and the following cycle adds them the
way a ready store's base and immediate are added: the address reaches the SQ
two cycles after dispatch, even if a newer store has replaced the candidate in
between. Otherwise the candidate watches both CDB lanes (lane 0 first), adds
the matching value to its immediate, and latches the address with its ROB tag
into the slot's hold register. A fresh ready-base store takes the slot's SQ
port first, then the hold, then an own-answer address; an own-answer address
that finds the port taken moves to the hold when the hold is free. A candidate
is replaced by a newer unready store on the same slot (the old store then gets
its address from its own answer or at MEM_RS issue), cancelled when MEM_RS
issues the store (the issue delivers the address anyway), and cleared by any
flush; MEM_RS issue also cancels a waiting hold with that ROB tag. Cancelling at
issue keeps a stale candidate or hold from writing into a later store that
reuses the ROB tag: a store cannot complete, and so its tag cannot be reused,
before MEM_RS issues it.

Under data translation the early address goes through the
data MMU's opportunistic lookup and is dropped unless that lookup hits and
passes every store check; MEM_RS issue translates every store anyway and
reports any fault.

The pipeline supplies two separate address copies (one per store-queue half)
and a device flag for each SQ port.
Their select terms include the current translation enable directly: the copies
equal the early packet fields when translation is inactive and zero when it is
active. The wrapper combines each copy with the translation-qualified MMU
result.
The MMU virtual address and its two-cycle packet delay use the original fields.

## Memory authority with RVY

The queues allocate at dispatch. Before an address update, MEM_RS checks
the base capability or, in Integer Pointer Mode, the default data capability.
Invalid authorities and the root take the direct path. For finite bounds
the wrapper registers both corrections of the base and top, their
selector and the first and last byte addresses together. It checks
each pair in parallel and selects one verdict with that selector.
A cache block that needs only an overlap also needs nonempty bounds
in the selected pair. A malformed source fails both checks. In
Integer Pointer Mode the default data capability supplies its decoded
bounds in the first pair.

Without translation, stage 2 holds the operands for one cycle. Another
stall can overlap that cycle. With translation, the data MMU takes the
operation at once. A pending check suppresses the one-cycle issue bypass.
The answer arrives alongside the S1 lookup or follows the packet into
the skid register behind an older miss. Hits can still issue every cycle.
A refused miss suppresses the walk immediately and resolves on the next
cycle if no translation result was ready. A covering flush discards the
packet and its check.

A bare store waiting only for the bounds check can write the address
and data of an unresolved entry. The write leaves both valid bits
unchanged. The store may have an early address but cannot publish
data, forward, complete or commit. A load cannot launch until checked.
A refusal parks a fault in the load queue or takes the store fault path.
It takes precedence over alignment, page and physical access faults.

For a bare store, the wrapper checks permission, offset, alignment and
memory region while it compares the bounds. Both store queue valid bits
require the selected range check to pass when due, along with the physical
memory check. A bounds failure still reports an authority fault even if
the capability access also fails alignment or the region check.

A bare capability access uses the same physical map check as an
ordinary store. On the standard map, the base address also selects
the memory region in parallel. A signed offset cannot cross the gap
between regions. Atomics require DDR, and no capability access can
use a device.

A capability-width load or store always uses S1 under translation.
The data MMU checks the physical region on the DTLB hit, S1 cache hit
or walk result. An atomic needs cached memory. LY and SY may also use
local RAM on platforms that store tags there. A store page rule takes
priority over a physical access fault, which takes priority over a
stale read generation. S2 reports the original virtual address for
each fault.

## Store-conditional resolution

MEM_RS issues an SC like a store: its address and data go to the SQ. The SC
completes after `sc_pending_unit` selects it at the ROB head. Selection
requires a known physical address, an empty committed-store drain including
the write buffer and L1D, and a quiet VMT. The VMT check includes retired
vector loads even to other addresses. The MEM result slot must also be free
of an LQ result, a pending MEM adapter result, a registered store fault and
an earlier SC result. A pending interrupt can block new SC selection and
LQ atomic issue with `i_atomic_start_hold`. A cached SC that matches the
reservation waits for atomic protection before selection. An already
selected SC can always accept its result when the MEM slot is free.

Coherent atomic candidate selection compares each source tag with the ROB head
before selection. SC has priority over AMO. A qualified candidate carries the
head tag; an invalid candidate's tag is unqualified.

Coherent SC completion supplies a zero-value flag from the selected success
or fault-address source. The uncached store permit uses this flag with the
completion valid bit and cached-region classification.

The coherent SC table stores physical addresses in a two-write-port distributed
RAM (allocation and MMU PA fill) and latches the ROB-head SC into a single-entry
head register once its physical address is known. Cached-region classification,
reservation comparison, and DMA coherence line queries read that single head
register. Aligned power-of-two cached regions use an address mask; empty,
unaligned, non-power-of-two or wrapping regions use the unsigned range
comparison.

Every SC requires the exact physical address and W/D size recorded by LR.
An SC.W to the other word in the same doubleword fails in both BRAM and
DDR. The reservation set is a 32-byte sector. Local
writes and DMA invalidations to that sector clear it; read probes preserve
it. The SC table holds the virtual address for access-fault completion.
A selected SC owns an immutable request and result context independently
of the speculative SC table. Its completion requires the matching local or home
result and an available result slot, independently of SQ committed-empty
status. The CPU arms interrupt/debug protection before
request presentation. Local Modified classification or home CheckSC checks
the reservation; the conditional write rechecks it. A successful cached SC retires before its tagged SQ write;
that write blocks younger retirement and drain completion until it finishes.
The reservation stays valid during the registered SC write-done pulse and
clears on the following rising edge when the load queue samples the pulse. A failed SC drops
its SQ entry without a write. Ungranted AMO and LR candidates yield probes.

An uncached SC requires the exact physical address and width of its LR.
With `MEM_RESPONSE_ERRORS=1`, a reservation match authorizes the SQ write.
The SC waits for the AXI B response before reporting success or an access
fault. When Normal caching permits an L0 update, the wrapper saves the
physical write address at launch. The first cycle of a faulting SQ completion
passes that address to the LQ and clears the pending flag. The LQ registers
the request and applies it once on L0 port 2 the next cycle, even if the
completion waits for the adapter. The trap flush discards younger loads
that saw the update before the clear. An OKAY response leaves the update in
place. A reservation mismatch reports failure without issuing a write. At
its commit, `sc_discard` makes the SQ drop that entry.

The pending table is keyed by ROB tag because MEM_RS issues SCs out of order:
a speculated LR/SC retry loop can issue several SCs before the oldest reaches
the head. Each waits in the table until it is at the head, so a younger SC can
never block the one that must complete first. The table has `SqDepth`
(sixteen) entries. That is enough because every waiting SC also holds an SQ
entry, so at most `SqDepth` can wait at once. An SC that found the table full
would never fire; a simulation assertion checks that every issuing SC finds a
free entry. A partial flush clears only entries younger than the flush tag,
since an older SC may still be waiting for the head; a full flush clears the
table.

Store PMA classification keeps the page-offset carry separate from the
permission decoder. For the default bounded map, the decoder classifies the
low 33 address bits and applies the high-address match afterward, including
the full-width wrap from the last page into page zero. Wider or relocated
maps retain the full configured predicate. SC and `cbo.zero` select the
atomic map, which excludes devices. The bounded decoder prepares the memory
and device verdicts for both carries, and the operation joins them in the
gate that applies the carry. Both implementations preserve the same
combinational permission and fault priority.

The MEM adapter's input gives priority to the registered store fault, then the
registered SC result, then a held uncached-store completion, then the LQ
result. (The SC result's valid bit has
separate copies for the adapter mux, LQ result acceptance, MEM_RS issue
readiness, and the early-wakeup enable, which an assertion keeps equal.) The
fault register cannot wait, because another store fault can arrive the next
cycle, so a colliding SC result waits behind it. An SC that faults completes through the fault path: the
registered fault strobe kills its table entry before it can fire. Each SC
result must reach the CDB exactly once, since a second broadcast could land on
a reused ROB tag; simulation assertions check this, and they are also part of
the wrapper formal target.

The SC completion checker starts disarmed and arms on the first rising edge
that samples reset. Run the local probe with
`./scripts/frost.py cocotb tomasulo_wrapper_sc_checker`. It clocks inconsistent
completion state before reset and then runs a successful LR/SC sequence with
assertions enabled. Set `FROST_RANDOM_START_SEED` to exercise randomized startup.
Set `COCOTB_PLUSARGS=+frost_corrupt_sc_result` to corrupt the live SC value and
trip `p_sc_completion_payload_exact`.

A pending uncached-store completion also inhibits early load wakeup: the
early token may only announce the load selected for the actual MEM broadcast.
The Xilinx INT issue path prepares the other load-eligibility conditions and
applies the uncached-store completion in the final valid-bit selection.
Packet payloads come from the shared merge's registered-lane selection.
The SQ supplies each station with its own registered copy of the completion
valid bit. Reset and full flush clear all copies. A final response takes
priority over acceptance of the previous result on the same edge. Otherwise
the bits hold until the MEM adapter takes the result.

## Bus-fault trap values

A load, LR or AMO whose bus response fails, and a precise uncached store, SC
or `cbo.zero` whose write response fails, complete with an access fault and a
zero value: the LQ and SQ entries hold only the physical address. Sstvala
requires the virtual address in `mtval` or `stval`, so the wrapper keeps it
by ROB tag. A 32-entry distributed RAM records `rs1` plus the offset one cycle
after issue, before a response can arrive. The staged LQ and SQ allocation
bits qualify the write so a fence cannot overwrite a fault address. A register names the oldest live
instruction whose LQ or SQ result is such a fault (the LQ marks it with
`o_fu_complete_bus_error`; every SQ uncached-store fault is one). It is set
while the result is presented to the MEM adapter, so no later than the ROB
records the exception, and a full flush, or a partial flush that kills that
instruction, clears it. When it names the ROB head, `o_head_bus_fault` is set
and `o_head_bus_fault_va` is the RAM's entry for it, which cpu_ooo writes to
`mtval` or `stval` for cause 5 or 7. Nothing on the issue, result or retire
path waits for either.

## Early load wakeup

With `EARLY_LOAD_WAKEUP=1` (the default), a staged load result can wake its
dependents in INT_RS, MUL_RS, MEM_RS, and FP_RS one cycle before the registered
CDB broadcast through per-station merges. Like INT_RS, MUL_RS registers its
issue-compare lane tags one edge earlier via `issue_lane_tag_bit` (with
`LANE1=1` on lane 1 since MUL_RS does not take early multiply wakeup) so its
tag compares start at flops. The ROB and the SQ receive the registered result.

`mem_wakeup_merge` places the LQ's staged, nonfaulting result into an idle
registered CDB lane on each station's inputs. Valid registered broadcasts
have priority. If both lanes are busy, dependents wait for the registered
load result. The merge requires the LQ result to own the MEM adapter's input,
with no store fault, SC result, or uncached-store completion ahead of it and
the adapter idle.

With RVY, MEM_RS takes the lane payloads from this merge and computes
their valid bits separately. A registered result always keeps its lane.
Otherwise the first free lane can take a staged load. All eligibility
checks except the uncached store reply run in parallel with it. The
reply has final priority over the load on either lane.

INT_RS merges the token into its local CDB copies. Its issue tag inputs are
registers that make the same lane selection one edge earlier, from the next
CDB valids and the LQ's next staged tag, so the issue compares start at a
flop. Each tag register has four copies loaded from the same next value (two
in a two-entry INT_RS), and each copy serves the compares of an equal group of
entries (`ISSUE_CDB_TAG_BANKS`). A simulation assertion in INT_RS and the
wrapper's formal target check that every copy equals its tag, and
`rs_issue_tag_copies` proves by induction that each copy equals its tag after
one clock edge, from any initial state. Both issue ports capture the final
operands in stage 2, including the early load value. A stalled packet holds
those operands. An assertion checks that issue and resident wakeup see
matching valid bits, and matching tags on a valid lane.

The merged lanes also decide MEM_RS's next issue. MEM_RS exports one
look-ahead candidate per combination of lane valids, and the LQ selects among
them after registering (see the
[reservation station](../reservation_station/README.md#pre-issue-look-ahead)).

This is safe because:

- Outside recovery, the early token is a real broadcast, not a prediction: a
  presented MEM result always wins a CDB lane, since only MUL outranks MEM and
  the CDB is two lanes wide. The wrapper asserts that every injected packet is
  also broadcast in the same cycle.
- The token is built from registered LQ state and ignores recovery. During
  recovery INT_RS, MUL_RS, MEM_RS, and FP_RS accept no dispatch and select no
  entry for stage 2.
  A packet in stage 2 captured its operands earlier, so a token in a
  recovery cycle can only mark sources ready in surviving resident entries. A
  surviving consumer is older than the recovery point, so its producer load is
  too; that load is delayed, not discarded, and its staged value is final. A
  consumer of a discarded load is younger than it and is discarded in the same
  cycle.
- The early packet never repeats the tag of a valid registered lane: an
  accepted load leaves the LQ's staging register before its registered
  broadcast, and in-flight tags are unique. When the registered broadcast
  arrives a cycle later, the source is already ready or about to receive the
  same value, so the duplicate has no effect.

## Early carry-less products

With `CL_PRODUCT_WAKEUP=1` and `EARLY_LOAD_WAKEUP=1`, any completing multiply result (`MUL`, `MULH*`,
`MULW`, `CLMUL`, `CLMULH`, or `CLMULR`) wakes its INT_RS dependents in the
cycle the CDB arbiter grants it, one cycle before the registered broadcast. A
dependent ALU operation resident in INT_RS is then eligible to issue one cycle
sooner. With the defaults this is two cycles after a `MULW` or a
carry-less multiply, five after a `MUL` and seven after a high product.
With `MULW_TWO_STAGE=0` the interval is four cycles for `MULW`.
With `MUL_LOW_EARLY=0` it is seven for `MUL`. Whether it issues
then depends on selection priority and port availability. Every other station
and the ROB keep the registered broadcast.

The product uses INT_RS's lane 1 whenever

- registered lane 1 is idle (registered lane 0 may carry a broadcast, including
  a preceding multiply's registered broadcast),
- a cycle earlier the LQ neither held nor took a load result, so none is
  staged, and
- the registered FP admission guard of
  [back-to-back issue](#back-to-back-integer-issue) is open. It closes after FP
  activity overlaps at least two occupied MEM_RS rows, one of them holding an FP
  store, and reopens after 16 consecutive cycles without that overlap.

Otherwise its dependents wait for the registered broadcast. The lane's issue tag
must already be in a register. In the cycle before, the shim's
`o_mul_next_tag` takes the place of the LQ's staged tag when the LQ holds no
result, and a registered flag records that the LQ neither held nor took one.
The penultimate tracker entry supplies the tag if live. Otherwise only a
one-cycle word or carry-less multiply can complete next, and its issue tag
is in the station. The CDB grant passes through one gate per tag bit.

This is safe because:

- MUL has the highest CDB priority (always lane 0) and `DIRECT_MUL` completions
  never wait in the shim, so the arbiter grants a live product's request on
  lane 0 in its own cycle unless a flush kills it. The early packet is that
  grant, with the same tag and value.
- The registered broadcast follows on lane 0. A source that took the early
  packet is ready by then, and the duplicate has no effect. Consecutive
  completing multiplies both wake early when lane 1 is idle and no load is
  staged: the first broadcasts on lane 0 while the second wakes INT_RS on
  lane 1. A busy lane 1 refuses the second early packet.
- Dispatch does not see the early packet (`DISPATCH_CDB_2_VIEW`). A source
  dispatched in the grant cycle is written unready, so it can use the next
  registered broadcast without an extra deferred-capture cycle. Actual issue
  still depends on priority and port availability.
- The offer is built from registers and ignores recovery. Only a flush in the
  grant cycle can drop an offered product. INT_RS selects no entry for stage 2
  in that cycle, and every row that reads the product is younger than it, so
  the same flush removes those rows. In any other recovery cycle the product is
  a real completion, and a surviving row keeps its value until it can issue.

An early wakeup can change which ready entry INT_RS selects in the next cycle,
so a program's issue order can differ from the registered schedule.

`cl_product_wakeup` proves the packet, tag, lane and drop rules, and that
dispatch's view of lane 1 omits the product, in the portable and Xilinx forms
with every other unit's outputs free subject to the load-queue contract, and in the Xilinx form
also with two-stage carry-less multiplies. After reset, when neither a load
completion is staged nor the queue captures a completion tag on an edge,
no load completion is staged in the next cycle. The proof also checks that
flush, recovery and hold inputs reach
the offer only through registers. `rs_dispatch_defer` proves the station's match
and deferral equations on dispatch's view. The `tomasulo_cl_product_wakeup`
simulation checks issue cycles and operands end to end, and simulation asserts
that each early packet is granted unless a flush drops it.

## Back-to-back integer issue

With `INT_B2B_WAKEUP=1` (the default), INT_RS wakes its entries from both of
its stage-2 registers as well as from the CDB, and with `MEM_B2B_WAKEUP` and
`MUL_B2B_WAKEUP` (also the defaults) MEM_RS and MUL_RS wake from the same two
registers (see the
[reservation station](../reservation_station/README.md#back-to-back-wakeup)).
INT_RS exports one register copy of its lanes for each of the other two
stations. The wrapper feeds each ALU shim's result to the three stations
(`i_b2b_value` from `u_alu_shim`, `i_b2b_value_2` from `u_alu2_shim`). The
shims compute from the stage-2 payload, so the forwarded word is the result
that port's adapter takes when the unit accepts the packet, including a
port-0 result that passes through the ALU2 adapter. A load, store or
multiply can therefore issue and complete while port 0 still holds its
producer behind a pending ALU adapter.

The integer stage-2 lanes remain exported while FP work is active. The INT,
MEM, and MUL stations use ordinary CDB wakeup when at least two MEM_RS rows
are occupied and the FP station or its dispatch buffer, stage-2 packet
(including one held by backpressure), engine, pipeline, result FIFO, or
either result adapter is active. With `MEM_RS_FP_STORE_SCOPE=1`, the default,
one of the rows must also hold an FP store. The registered MEM_RS count excludes
its stage-2 packet. This overlap clears the saturating quiet counter and closes
the registered admission bit.
Admission reopens after 16 consecutive cycles without the overlap, or after 4
with `MEM_RS_FP_COOLDOWN_SHORT=1`: FP may remain active when fewer than two
MEM_RS rows are occupied. A new overlap restarts the whole interval.
Reset starts with admission enabled, so integer-only work does not
wait through an initial idle interval. The `tomasulo_b2b_wakeup` regression
checks the two-row threshold, CDB delivery while admission is closed, every
quiet cycle with FP either active or idle, and
consecutive dependent issue after admission reopens. INT_RS registers
admitted-valid copies alongside raw producer validity using the next guard.
The stations compare source tags against those copies, so the separate
admission register does not feed their ready selection through the ALU lanes.
It does gate the [early multiply product](#early-carry-less-products) on
INT_RS's lane 1. Assertions compare the admitted exports with raw validity
qualified by the reference guard.

The guard does not change a station's fixed priority among ready entries.
Blocking an early ALU lane delays that wakeup to the CDB broadcast, so it can
change which entry is ready and therefore which one issues first. The quiet
interval keeps short gaps between FP operations from changing that order. It is
a performance choice and does not bound how long a store waits: younger loads
can pass a ready store at any interval, until the ROB is full. The
`rs_mem_progress` proof leaves the guard free and bounds the wait of a memory
operation whose operands are both resident, through its selection into the
issue stage. The `cdb_fp_progress` proof covers only the presentation of an FP
result at the arbiter's input. It assumes the ROB completion budget, in which
at most 62 other results are delivered during the wait, in an interval without
recovery and with the vector input to slot 6 idle. The arbiter then passes the
result over in at most 31 cycles before it grants a lane. The proof does not
cover the FP pipeline, the result FIFO, the adapters, the slot-6 multiplexer
or competing vector results, so it does not bound the latency of an FP
operation.

`rs_mem_guard` checks the overlap, the quiet counter and lane admission
against this description with `MEM_RS_FP_STORE_SCOPE` at 0 and at 1.
`rs_mem_cooldown` repeats those checks with the 4-cycle interval. It also
proves the `rs_mem_progress` bounds for a ready FP store in the wrapper, with
the real guard, lanes and station parameters, at both intervals.

In simulation the wrapper checks, for every ROB tag, that each consumer of a
producer, in any of the three stations, takes the same word, that the
producer's ROB entry stays live, and that the producer's CDB broadcast
carries that word, until the broadcast or a flush that removes the producer.

## Memory issue selection

MEM_RS selects the lowest-index ready entry. It enables `ONEHOT_INDEX_ISSUE=1`
so the station exports a one-hot winner for each LQ pre-issue candidate; the
LQ reduces the matching row directly and retains entry-zero fallback for an
empty mask.

Without translation, a stalled stage-2 load repeats its registered tag on
the LQ's direct input each cycle. A stall prevents stage-2 refill. When the
load transfers, the LQ already has its match and the station can announce
the next winner on that same cycle. Under translation the direct input
always carries the data MMU's look-ahead.

## Performance counters

With `PERF_COUNTERS` nonzero, `perf/tomasulo_perf_counters.sv` keeps the
back-end counters: ROB head-wait and commit-blocked cycles and their
breakdowns, per-FU back-pressure, memory disambiguation, occupancy sums, L0
hits and fills, and two-wide commit opportunities and blockers. A snapshot is
captured one cycle after the `mperfctl` trigger, on the same cycle as the
top-level and cache counter blocks. See the
[counter reference](../../cpu_ooo/perf/README.md) for indices and definitions.

## Verification

- `tomasulo_wrapper` (cocotb) runs the integration tests with done repair
  enabled: FP buffer repair timing, CDB contention, SC flows and store-fault
  collisions, flushes, and stale-tag probes. `tomasulo_wrapper_no_early_load`
  runs the same suite with early load wakeup off,
  `tomasulo_wrapper_probe_launch` with `LQ_PROBE_LAUNCH=1`, and
  `tomasulo_wrapper_split_rs` tests per-station dispatch as the CPU uses it.
  The split test holds an FP completion with three more in the FIFO and
  checks a slot-two store's base and FP data through done repair, partial
  flush and reuse of younger MEM_RS rows and ROB tags.
  `tomasulo_issue_default` checks FP buffer capture, refill and held FP
  packets. `tomasulo_issue_split` checks fault addresses across FENCE tag
  reuse and load selection on release from an SC hold. With RVY the test
  supplies a tagged root capability at each memory address so that the
  requests reach the memory queues.
  `tomasulo_load_wakeup` covers integer, multiply, and memory wakeup, both
  integer issue ports, operand capture, lane contention, stalls, recovery, and
  tag reuse through retirement wraparound. `tomasulo_cl_product_wakeup` covers
  early multiply products (`CLMUL`, `CLMULH`, `CLMULR`, `MUL`, and `MULW`) on
  idle CDB lane 1: each operation on both sources and both ports, a dependent
  chain, MUL_RS consumers on the registered schedule, lane 0 busy with lane 1
  idle vs both lanes busy, consecutive products, a product right behind one that
  a flush drops, dispatch in and around the grant cycle, stalls and recovery
  holds, flushes in every cycle from issue past the broadcast, and random
  programs checked against a reference. `tomasulo_b2b_wakeup` covers back-to-back
  integer issue: a five-operation chain on consecutive cycles, both port 0 and
  port 1 woken by producers on either ALU port (including variable shifts on
  port 1), port 1 issuing the entry beside port 0's lane
  wake, loads, stores and multiplies that issue the cycle after their
  producers (a multiply on both lanes at once), a load that issues on the
  result of a producer port 0 holds, and partial flushes in the cycle a
  consumer would issue. It also checks CDB wakeup while FP work overlaps
  two resident MEM_RS rows, activity after FP_RS empties, and reopening
  after the quiet interval when FP drains or memory occupancy falls below two.
  With a live ADD on the reopening edge, the test restores the second memory
  row one edge earlier, on that edge or one edge later, and checks that the
  dependent XOR issues once with the right operand and broadcasts one correct
  result.
  Its memory-order case fills the SQ, reuses a low MEM row behind older
  waiting loads, runs a partial flush, and checks that ready loads still issue
  in index order.
  One case keeps loads and an integer store resident while an FP store
  arrives, is flushed with its producer, and arrives again and issues, and
  compares the guard with its rule on every edge.
  Another case squashes an FP store and the FP addition it waits for, at each
  cycle of that addition's latency and just after the store has captured its
  result, and gives their ROB tags and MEM row to another pair. The surviving
  store must stay unready until its own producer broadcasts: neither the data
  captured earlier in that row nor a squashed result that reaches the end of
  the FP pipeline under the reused tag may wake it. Younger loads then take
  each row that frees below that store until the ROB is full, and the store
  must be selected within the `rs_mem_progress` bounds, hold through a blocked
  port, issue with its own data and write memory once. Every memory operation
  in the case must issue exactly once.
  The last guard case keeps a ready FP store in row 7 behind ready loads.
  The memory port opens on the edge when tracked dependent loads can
  select the address base from an admitted lane. FP additions close the
  guard several times. The store must be selected within the
  `rs_mem_progress` bounds and write memory once. A second run holds the quiet
  counter full, so that the guard reopens at once, and checks the same bounds.
  `tomasulo_b2b_wakeup` clears `MEM_RS_FP_STORE_SCOPE`.
  `tomasulo_b2b_wakeup_fp_store_scope` runs all of these cases with it set, and
  `tomasulo_b2b_wakeup_fp_cooldown_short` with `MEM_RS_FP_COOLDOWN_SHORT=1` as
  well.
  `tomasulo_coherence` and `tomasulo_coherence_l0_256` cover DMA coherence races.
  They sweep partial flushes across a store-to-load forward, check its
  tag, address and value, and verify that DMA invalidation leaves a reused
  tag free of replay.
- `tomasulo_wrapper_wbuf` holds the acknowledgement of a cached store after
  its SQ entry frees, with the external cache reporting no pending stores.
  A word load forwards, while a doubleword load must discard a stale probe
  response and retry. The bench checks FENCE and FENCE.I, LR, AMOADD, SC,
  Zicbom requests and MMIO writes through release. A cached CBO.ZERO
  can enter the buffer early but must drain alone. Short programs against a
  byte-accurate cache move a load's address across the cycles in which an
  older store enters the buffer. They check when the load may skip the store
  check and the bytes it returns, for disjoint, equal and colliding beats,
  merges, zero blocks and Sv39 aliases. A random program checks every load
  against program order. At the CPU boundary
  `cpu_top_writethrough` checks a device load that parks in the router
  while the buffer drains and then pops the device exactly once.
- The `tomasulo_wrapper` formal target checks the combinational commit
  ports, flush composition, INT_RS's side-RAM tag rule against the real ROB,
  and the SC and CDB-copy assertions above, with translation off. Its
  `fp_repair_bmc` task checks the FP buffer's repair timing and values.
- `tomasulo_wrapper_commit_bus` checks the registered commit effects on the
  RAT's stored mappings, same-cycle rename priority, and fence flushes.
- The FP forward checker follows each live offer through the pipeline tail,
  result FIFO, adapter and registered CDB. It checks the forwarded word on
  either result lane, tag allocation, and recovery of its consumers. FP_RS
  checks all three source selects against both of its wakeup lanes. These
  checks run after reset in simulation and in the composed formal target.
- In Verilator simulation, the wrapper logs CDB broadcasts that target a free
  ROB entry, naming the FU that produced each, to help track down results
  that escaped a flush.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.

The `coherent_cut_fabric` bench connects the private cache's probe and cut
channels to the wrapper. It exercises dirty invalidation, held replies,
returned L1 and L0 observations, SQ forwarding, delayed load and LR responses,
flush and tag reuse, and both retirement lanes. CPU read responses have
independent timing controls at the wrapper boundary. The private cache's
modified line is installed through D/G/C/U before its probe response is
checked. The bench controls cut admission and invalidation delays at their
handshake boundary.
