# Vector load-to-store forwarding

Let a retired vector store start in the memory unit's second context while
the load that writes its source registers is still in flight, and gather each
store sector's bytes of a source register on the cycle after the load's last
write of those bytes lands. A
unit-stride copy then overlaps the store's acceptance and sector setup with
the load's cache latency instead of starting them after the load completes.
This note specifies the rule, its proof obligations, its interaction with
faster sector production, the expected cycles of the copy and memset pairs,
the timing risk at the target clock and the scalar exactness requirement.
`vec_vmu.sv` implements it (parameter `FORWARD`, on by default); section 4
gives the estimates and the counts measured on the implementation.

The baseline is the admission-overlap revision
`eec6e71ab418cc5e1f461fbde6b610c75028c90d` (two retired descriptor entries,
concurrent VMU contexts, posted stores, the vector floating-point reservation
rule) and [the vector memory study](vector_memory_next.md) at the same
revision. **M** marks measurements from the named revision's UART output or
trace. **D** marks values derived from the RTL state sequence and measurements.
**E** marks estimates.

## Where a copy spends its cycles

On the pinned baseline, `memcpy_m1_word_256` runs `memcpy_m1_rvv`. Its loop uses
`vsetvli e8,m1`, `vle8.v v0`, two
scalar adds, `vse8.v v0`, an add and a branch, for 16, 8 and 4 iterations at
VLEN 128, 256 and 512. Every store reads the register the load before it
writes, and every load writes the register the store before it reads.
The current paired callback sets e8/m1 once and issues independent
byte loads into separate registers before their stores. Each pass
takes one group from each 64-byte block, keeping consecutive 16-byte
loads in distinct sectors at VLEN 128. The separate `BENCH` probe
still measures the original byte loop.

On the baseline, `vec_vmu` accepts a retired span into its free context once
the issue datapath is idle and a registered check finds no conflict. A store
whose registers meet a live load's destination group waits for that load's
context to complete. A posted store keeps its context and sectors until its
last acknowledgement, and a later command waits for any shared store sector.
A later load into the same register also waits for the older load's completion
and, through the in-order issue datapath, for the store's capture. On main, an
eligible retired store with disjoint sectors can start in the second context
while the retired load drains, once the admission checks clear.

The baseline schedule below is for a pair with disjoint sectors at VLEN 128
and 256. Edge `a` is the VMU's load acceptance. The `vec_perf_bench` CSV
provides the command and line-client events. The VRF write edge follows from
the RTL sequence. See [Reproducing the measurements](#reproducing-the-measurements).

| Event | Edge | Basis |
|---|---:|---|
| Load accepted | `a` | **M** |
| Load request accepted by the line client | `a+4` | **M** |
| Load response captured (service latency 18) | `a+22` | **M** |
| VRF write of `v0` (`t_w`) | `a+25` | **D** |
| Load context completes | `a+26` | **M** |
| Store accepted | `a+28` (`t_w+3` by derivation) | **M** |
| Store request accepted, next load accepted | `a+34` | **M** |
| Store acknowledgement (latency 29) | `a+63` | **M** |

At VLEN 128 two consecutive 16-byte stores share a 32-byte sector, so every
second store also waits for the previous store's acknowledgement: it is
accepted at `a+32` and the next load at `a+38`. The 16 pairs alternate 34 and
38 cycles (**M**: 33, 38, 34, 38 and so on). At VLEN 512 an m1 command is two
sectors. The load's two writes land at `a+26` and `a+30` and the store needs
two five-cycle sector gathers (**D**). A pair takes 44 cycles (43 for the first,
**M**). Store descriptors reach the VMU 3 to 12 cycles after their load is
accepted (**M**), well before the load's data.

Every m1 call is the last store request's edge plus 26 cycles: the window
starts 53 cycles before the first load is accepted, the final store's
acknowledgement takes 27 cycles (no load follows it), fence and counter read
take 15, and the benchmark excludes 16 marker cycles (**M**). A pair-level
model of the VMU's acceptance, gather and context rules with these latencies
(**D**, listed under [Reproducing the measurements](#reproducing-the-measurements))
reproduces all three measurements exactly:

| VLEN | Baseline pair periods (model) | Cycles | Measured |
|---:|---|---:|---:|
| 128 | 33, then 38 and 34 alternating | 654 | 654 |
| 256 | 33, then 34 | 350 | 350 |
| 512 | 43, then 44 | 254 | 254 |

The scalar copy takes 217 cycles. A single-register vector copy would need
(217 - 79) / 16 = 8.6 cycles per pair at VLEN 128 and 17.3 at VLEN 256 to beat
it, against a load latency of 25 cycles from acceptance to VRF write. No change
that keeps one load in flight per register group can close those two widths;
see [What stays out of scope](#what-stays-out-of-scope).

## 1. The forwarding rule

### Eligibility

A store presented to the VMU may enter the free context while a load is live
in the other context and the store's source group meets that load's
destination group when all of these hold:

- **Producer:** the live load's context holds a retired span
  (`ctx_free_vmt_q[c] == 1`). The head MMU marks every retired cached span
  this way (`o_desc_free_vmt_on_done = !partial_launch && !run_q`), so masked,
  nonzero-`vstart`, whole-register and mask loads are producers too, after
  their serialized admission. Strided, indexed, segment, fault-only-first and
  Case C partial launches have the flag clear and never forward. The
  exception is a stride-8 word load that `FROST_VEC_STRIDE_SPAN=1` runs as a
  span. Each of its sectors writes at most the first 16 bytes of its 32-byte
  VRF window, so the window test below can only hold a store longer.
- **Consumer:** the presented store is a retired span
  (`i_free_vmt_on_done == 1`). Masked, nonzero-`vstart`, whole-register and
  mask stores are prepared only while the vector backend is idle
  (`prepare_eligible == 0`, and `vec_backend_idle` includes `vmu_idle`), so in
  practice the consumer is an ordinary unmasked span, but the rule does not
  rely on that.
- **Memory:** the store's VMT segments meet no sector of the live load, of a
  live store context or of the posted-store record below.
- **Acceptance:** the issue datapath is idle and the registered check is
  clear, as for any overlapped command. The exemption reads `cmd_fwd_q`, a
  registered copy of the store's kind and retired-span flag, so it applies
  from the store's second cycle of presentation. Stores are presented 3 to 12
  cycles after their load is accepted, well before its data, so this costs no
  cycles.

The check needs no new descriptor field. Reading every source byte through
the VRF makes the data correct for any producer form: a sector whose elements
are all inactive allocates no identity and writes nothing, and inactive, tail
and prestart bytes keep the values older writers left, which the reservations
and the load-ordering rule have already completed. Absolute register numbers
stay below 32 for every legal register group, so `vd + reg_hi` does not wrap.

The vector-unit gate in front of the VMU is unchanged: the descriptor still
waits until the registered reservations of older executing arithmetic,
including every live FP context, no longer meet its group, and for the cycle
after an arithmetic issue. Forwarding relaxes only the VMU's own load-to-store
register conflict. The `FROST_VEC_EARLY_LOAD` option (on by default) exempts
retired loads from this gate and holds back their register writes instead.
Stores keep it.

### What the store waits for

The store prepares each sector across the four-stage issue pipeline (address
stage A, mask stage M, allocation stage L and streaming store-gather stage G;
see the `vec_vmu.sv` header). Before each VRF beat it waits until no live load
still has to write a byte of the register that beat reads inside the store
sector's 32-byte VRF window.

Each load identity records its absolute register range
`[buf_abs_lo_q[s], buf_abs_hi_q[s]]` and the first byte of its 32-byte VRF
window in the whole register file, `buf_abs_base_q[s]`, at allocation from the
stage-L preparation fields (`l_abs_base_q`, latched from `m_abs_base_q` on the
stage-M to stage-L edge, which holds `vd` times VLENB plus the window's first
byte in the group). When a store sector advances from stage M into stage L,
each identity's window is tested against `m_abs_base_q`:
`l_meet_q[s] = |buf_abs_base_q[s] - m_abs_base_q| < 32`. Stage M also forms
the up to three consecutive absolute registers a sector can span (`m_abs_lo`,
`m_abs_r1`, `m_abs_r2`), registers them into stage L (`l_abs_lo_q`,
`l_abs_lo_p1_q`, `l_abs_lo_p2_q`), and registers three per-slot cover vectors:
`l_cover0/1/2_q[s] = (buf_abs_lo_q[s] <= abs_reg <= buf_abs_hi_q[s]) && slot_meet[s]`.
The writeback machine records its absolute register, `wb_abs_reg_q`, when it
picks a slot and increments it per beat.

For any stage register `target_r` with its registered cover vector `cover` and
window-meeting mask `meet`, a load write is still pending when:

```text
pending(target_r, cover, meet) =
    OR over identities s of
        buf_valid_q[s] && !buf_store_q[s] && cover[s]
        && !(wb_state_q == WB_BEAT && wb_slot_q == s && last beat)
  || (wb_state_q == WB_BEAT && wb_abs_reg_q == target_r && meet[wb_slot_q])
```

`!buf_store_q[s]` is required: a store identity keeps the register fields of
whichever load used that slot before, and without the qualifier a store could
wait on its own stale entry. Only the other context can hold a live load, and
that load has queued all its sectors before the store is accepted, so no new
pending write appears while the store waits.

Two registered read verdicts gate store reads:

- In stage L, `l_fwd_ready_q` clears on every entry from M into L and
  otherwise registers `!l_pending0` (against `l_abs_lo_q`, `l_cover0_q`,
  `l_meet_q`). On stage G's last-capture edge (`g_last_cap`), if a non-empty
  store hands off (`l_handoff`), `l_fwd_ready_q` is set and `i_xr_grant` is
  high, word 0 streams on that edge (`l_stream_rd_fire`). A hand-off into an
  empty stage G, such as every store's first sector, never streams because
  `l_stream_rd_fire` also needs `g_last_cap`: G requests word 0 and reads it
  later.
- In stage G, the sector keeps `g_meet_q` and shifts `l_cover0/1/2_q` through
  `g_cover_cur_q`, `g_cover_next_q` and `g_cover_next2_q` as beats read. At
  hand-off, `g_fwd_ready_q` registers `!l_pending1` when word 0 streamed and
  the sector spans more than one register, or `!l_pending0` when word 0 did
  not stream; on subsequent cycles in G it registers `!g_pending_next` when a
  read fires (`g_rd_fire`) and `!g_pending_cur` otherwise.
- `o_xr_req` requests when active for stage G's current register
  (`g_rd_valid_q && !g_pending_cur`) or for word 0 of a sector handed off on
  this edge (`l_handoff && !l_pending0`). An active read retains the arbiter's
  grant for the next cycle, so streamed reads need no separate request.
- `o_xr_en = g_rd_fire || l_stream_rd_fire`, with
  `g_rd_fire = (issue_state_q == VMU_ACTIVE) && g_rd_valid_q && i_xr_grant && g_fwd_ready_q`
  and `o_xr_addr = g_rd_valid_q ? g_rd_abs_q : l_abs_lo_q`. The VMU is then
  locally safe for any grant sequence, including an unconstrained grant in a
  proof harness.

Because `l_fwd_ready_q` clears on entry to L, a sector cannot stream word 0 on
its first cycle in L: multi-word sectors at VLEN 128 still read back to back
across sectors (one VRF read per cycle), while one-word sectors (every aligned
sector at VLEN 256 and 512) read on two cycles of three.

The verdict is computed from next-state values: an identity whose last beat
issues on this edge and the registered write that lands on this edge no
longer count. The request rises on the cycle before the last write of `r`
that the sector waits for lands, the arbiter grants on the next cycle, and
the read address is taken on the edge after the write (the VRF returns the
value written on an earlier edge). For a two-register sector at VLEN 128, the
first register is read on the cycle its neighbour's write is in flight, and
the second a cycle later.
Withholding the request while waiting keeps the grant aligned with the first
cycle the data is valid; it does not give other owners the port, since
off-head reads wait for an idle VMU and head-service reads for an idle
backend.

The store keeps reporting its group in `o_store_mask` from acceptance until
capture, and the load keeps its group in `o_load_mask` until completion, or
with `FROST_VEC_FAST_TURN=1` until its last register write. The
vector unit's hazard checks therefore keep blocking younger arithmetic that
writes the store's sources or reads the load's destination.

Two 32-byte windows that meet share a byte of every register both include,
and two that do not meet share none, so a store sector never reads before a
write of a byte it captures. The test ignores where each window is cut to its
command's bytes, so it can wait for a load sector whose window meets the store
sector's only outside both commands' bytes; it never misses a shared byte. A
register-granular wait would hold the store for every load identity writing
the register: at VLEN 512 an m1 register spans two sectors, so the store's
first sector would wait for the load's second sector, and a window that starts
mid-register splits a register between two load sectors at every width. The
first change waited by register; byte-range waits followed it (section 4).

### The posted-store record

A posted store holds a context until its last acknowledgement, 27 to 29
cycles after its last request (**M**). With forwarding, the next store wants a
context while the current load holds one and the previous store, waiting for
its acknowledgement, holds the other. With two contexts only, every store
after the first takes the load's context once the load completes, so pairs
stay at the baseline length (**D**, model: 648, 344 and 245 cycles at VLEN
128, 256 and 512).

The record holds one captured retired store until its acknowledgements
arrive. Its state is `rec_valid_q`, `rec_done_q`, `rec_seg0_q`, `rec_seg1_q`
and `rec_vmt_idx_q`. Each identity and queued request retains its context bit
(`buf_ctx_q` or `pay_ctx_q`) and has a separate record-owned bit (`buf_rec_q`
or `pay_rec_q`).

- **Who moves:** only a store context holding a retired span
  (`ctx_store_q[c] && ctx_free_vmt_q[c]`). Serial stores (Case C partial
  page-0 stores, element-run stores) stay in their context and complete there
  after their last acknowledgement. `HM_PARTIAL_RUN` and `HM_RUN_WAIT` rely
  on that `o_done`.
- **When a store has captured every byte**, it can move while it still owns a
  valid identity or queued request and the record is free. The capture-edge
  path uses `g_last_cap_q` for the final capture or skips the final empty
  sector. The deferred path uses registered capture and ownership state.
  The live fatal interlock, including the current response error, gates both
  paths. A store whose identities have all drained completes in its context,
  as does a store with every sector inactive.
- **The move edge:** `rec_valid_q` sets and the record takes the context's
  segments and VMT index. Every valid identity of the context, including one
  allocated on that edge, and every queued request of the context become
  record-owned; an acknowledgement on the same edge still clears its
  identity. `ctx_live_q[c]` clears directly, without `ctx_done_q` and without
  `o_done`, and the context takes a new command from the next cycle.
- **Drain priority** on the same edge is context 0, then context 1, then the
  record. The record is eligible to complete on the edge after its last
  acknowledgement. When it completes, `rec_valid_q` clears and `rec_done_q`
  sets for one cycle. The VMU presents `o_done`, `o_vmt_done_valid` and
  `o_vmt_done_idx = rec_vmt_idx_q`, gated by
  `!i_fatal_stop && !resp_error_now && issue_state_q != VMU_FATAL`. Each store
  therefore completes exactly once, and the VMT keeps one VMU release per
  cycle.
- **Outputs:** `o_idle` and the unit-empty test include
  `!rec_valid_q && !rec_done_q`; `o_idle_next` includes `!rec_valid_q`;
  `o_store_busy` includes `rec_valid_q`; every presented command's segment
  check includes the record's two segments while `rec_valid_q`.
- **Checks:** the request-in-range assertion uses the record's segments for a
  record-owned queued request, since the freed context's segments are
  overwritten by the next command.
- **Errors:** a response error on a record-owned identity raises the fatal
  error with `o_fatal_addr` from that identity. No `o_done` or VMT
  release follows.

At VLEN 256 the deferred move is the steady state: a store captures at `a+27`
while the record still holds the previous store, whose acknowledgement
arrives at `a+29`. It moves a few cycles later, and the next store, which
needs a context only by `t_w - 3 = a+50`, is not delayed (**D**).

### Faults and fault-only-first

Retired spans have completed translation, PMA and fault checks at the head, so
neither command can take an architectural fault in the VMU. A response error
still raises the sticky hart fatal error: the issue machine enters
`VMU_FATAL` on that edge, a waiting store never completes its gather and no
request leaves the unit. Fault-only-first loads execute as head-owned runs.
Eligible cached runs group naturally aligned elements within one checked
32-byte sector. Other cases use element service. The run keeps its
head-owned descriptor and is excluded from retired-span forwarding. A
following store sees any `vl` trim at the load's retirement.

### Flushes, traps, interrupts and fences

Both commands are retired, so partial and full flushes do not touch them, and
the posted record is retired state too. Interrupt and debug-halt takes, FENCE,
FENCE.I, SFENCE.VMA, store-conditional firing and the misaligned-access engine
already wait for the VMT's registered "no live retired entry"; the record keeps
its VMT entry live until the last acknowledgement, so those waits are
unchanged. Uncached vector accesses, element runs and partial launches still
start only when the unit, now including the record, is empty.

### Memory order

The store's request leaves only after the load's response for every byte it
carries has been written, so the load is performed before the dependent store,
as RVWMO requires for a data dependence. The VMU's reads are DMARead
transactions answered only with the home's final grant data, so no early or
replayed response can reach the VRF. Same-sector order against older stores,
against the record and against older live loads is unchanged, so the
coherence home sees the baseline's per-sector request order. Another
agent's probe or write to the source can land between the load's response and
the store's request, as it can on the baseline between the load and a later store.

An optional later step lets a store to the same sector as the record start
once the record's requests have all been accepted by the line client, relying
on the home applying same-sector writes in acceptance order. It saves 10
cycles on every second pair at VLEN 128 only (section 4) and needs that home
ordering proved first (section 2).

## 2. Proof obligations

Extend `vec_vmu_ctx` (two contexts, three commands in program order, VLEN
128) with the record and a forwarded store, and add a VLEN 512 task so one
register spans two sectors. Its commands gain partial active masks, including
all-inactive sectors, nonzero first elements and multi-register groups, so
every producer form above is exercised. The harness instantiates the
production `vec_vrf_read_arbiter` with free requests on its other two ports,
so `o_xr_req` is checked through the real grant timing; a second task keeps an
unconstrained grant to check the registered read gates `g_fwd_ready_q` and
`l_fwd_ready_q`. Its route mode
gains a one-byte VRF model that returns the last write of a watched byte on a
read of that register, read-first on the write's edge, with all other read
data free. Responses stay arbitrary in order and timing; safety assumes no
fairness. An error-enabled task removes the baseline's `i_lc_resp_error = 0`
tie-off.

| Property | Target | Covers | Planted bug and the property that must catch it |
|---|---|---|---|
| `p_gather_after_pending_write` (replaces `p_gather_after_older_load`), from interface observations only and byte by byte: when the VMU reads `r` for a store sector, every older load sector with a byte of `r` in that sector's window has had its response, and no older load writes one of those bytes on that edge or later | `vec_vmu_ctx` | store waits beside its load; read on the edge after the last write; second load sector answered first; a read while the load sector of the register's other bytes is still outstanding (VLEN 128 and 512) | omit the `WB_BEAT` term, so the read collides with the write and returns the old byte; beat 1 reads with beat 0's cover vector and verdict in stage G, so beat 1 of a two-register sector reads early; compare `reg_lo`/`reg_hi` without `vd`; test only windows that start at or after the store sector's; keep the first sector's window test for the next sector; count a load identity as pending only until its response arrives, so the store reads before the writeback; test the writeback beat against the window of the identity next to allocate |
| `p_fwd_route_data`: a watched destination byte of a store request equals the byte the load's response carried for the watched source byte | `vec_vmu_ctx` route mode, VLEN 128 and 512 | byte delivered end to end with the store accepted before the load's response | the two bugs above, through the read-first VRF model |
| `p_store_after_dependent_response`: a store request follows the response of every older load sector that shares a byte with it | `vec_vmu_ctx` | store request offered two edges and accepted three edges after the load's last write of the store's first register | count an identity as pending only once its response has arrived |
| `p_fwd_progress` (fairness stated: the arbiter grants each request a cycle later): a waiting store reads its register within two cycles once no write to it is still to come from an older load identity whose 32-byte window meets the store sector's (the unit's rule, on ghost state) | `vec_vmu_ctx` | store reads on the cycle after the write | omit `!buf_store_q[s]`, so the store waits on its own stale identity; wait by register, ignoring the windows; count the writeback beat for any window |
| `p_owner_conservation`: every valid identity and queued request belongs to exactly one live context or the record; `p_two_contexts` becomes two contexts plus the record | `vec_vmu_ctx` | move on the capture edge; deferred move after the record frees, with a new load in the other context; move while the last request is still queued and a new command takes the freed context | leave identities or the queued request tagged to the context after the move |
| `p_done_once` checks that every command stays owned until its single completion. `p_posted_vmt` requires release to follow the final acknowledgement. A moved store becomes eligible on the next edge and waits behind any completing context. `o_done` and the record's VMT release pulse together. | `vec_vmu_ctx` | record and context draining on the same edge | pulse `o_done` on the move; drop or overwrite the record's completion when a context completes on the same edge; release on the first acknowledgement |
| `p_serial_stays`: a store with `i_free_vmt_on_done == 0` never enters the record and completes only after its last acknowledgement | `vec_vmu_ctx` | serial store beside a busy record | let serial stores move |
| `p_store_busy`, `p_idle_empty` and `p_serial_alone` extended to the record | `vec_vmu_ctx` | serial command waiting only for the record | drop the record from `o_store_busy`; drop it from the unit-empty test |
| `p_after_older_store` extended to the record; `p_store_after_older_load` retained | `vec_vmu_ctx` | forwarded store waiting for a same-sector record | omit the record's segments from the acceptance check |
| `p_write_after_older_gather` retained: a later load's write of `r` never precedes an older store's capture of `r` | `vec_vmu_ctx` | next load accepted on the edge after the capture | accept the next load when the older load completes instead of after the capture |
| Producer flag: a store never reads `r` beside a live serial load | `vec_vmu_ctx` | serial load followed by a retired store | test `i_free_vmt_on_done` of the store only, not `ctx_free_vmt_q` of the load |
| Response errors: after a load-sector error while a forwarded store waits, no store request and no completed gather; after an acknowledgement error on a record-owned identity, `o_fatal_addr` names that sector and no `o_done` or VMT release follows | `vec_vmu_ctx` error task | both errors | let the gather finish in `VMU_FATAL`; release the record's VMT entry on an error |
| FP reservation rule: `p_reservations_disjoint`, `p_no_vmu_load_write_fp_rw` and `p_no_vmu_store_read_fp_wr` hold when the VMU accepts a store beside a live load; the `vec_unit` assertion that arithmetic reservations never meet `vmu_load_mask` or `vmu_store_mask` holds | `vec_fp_mem_overlap` queue mode with the production VMU | forwarded store waiting while an FP context is live; `p_q_store_summary` with the store only in the record | grant the exemption by removing the store's group from `o_load_mask`, so an FP reader of the load's destination issues early |
| Admission ownership: the owner invariants of `VEC_UNIT_ADMIT_OWNER_PROOF` (`p_owner_ctx0`, `p_owner_ctx1`, `p_owner_distinct`) cover `rec_valid_q`, `rec_done_q` and `rec_vmt_idx_q`; its two loads and two dependent stores now forward | `vec_unit_prepare` admission tasks | a forwarded store in the record during admission | omit the record from the invariants (induction must fail) |
| Vector-idle inertness: with no command presented, every VMU output equals the unit without forwarding | miter of the two `vec_vmu` builds | none | reset the record's valid bit to 1 |

Same-sector pipelining, if pursued later, first needs a proof over
`coherence_dma_ingress` and the home that two writes from the hart line
client to one sector are applied in acceptance order under probes, retries
and evictions; its planted bug swaps two same-sector writes.

Put the mutations in `tests/test_vec_vmu_fwd_mutations.py`, each naming the
assertion that must fail with a counterexample; a timeout, a syntax error, a
failed cover or a vacuous pass does not count. Rerun `vec_vmu`, `vec_vmu_ctx`,
`vec_scalar_boundary`, `vec_vrf_read_arbiter`, `vec_unit_prepare` (including
the admission tasks) and `vec_fp_mem_overlap`, and the `vec_vmu`,
`vec_unit_memorder`, `vec_unit_offhead` and `vec_head_controls` benches at all
widths. Add VMU bench cases for a copy loop under arbitrary response delay and
order, a second load sector answered first, masked and nonzero-`vstart`
producer loads, same-sector stores at VLEN 128 and a record that is busy when
a store captures. Run the vector memory programs in both memory tiers, vector
TestRIG with nonzero trace counts and the paired performance gate.

## 3. Interaction with faster sector production

Faster sector production (section 1 of the study at this revision, rank 2 in
its earlier ranking) pipelines the sector stages to one load sector per cycle
and one single-word store sector per two cycles. The two changes remove
different waits: forwarding removes the load-to-store latency wait, which
helps every pair whose store reads the preceding load's registers, including
one-sector m1 commands at VLEN 128 and 256; faster production shortens the
gaps between the sectors of one command.

A row-level model of the unit on the forwarding implementation shows how
little of that gap is exposed. It runs the VMU's issue datapath, six
identities with the circular allocator, the request queue, the writeback
machine and the forwarding wait cycle by cycle against a home with one rule.
It reproduces every line-client request of the traced m8 copy and memset
windows at VLEN 128, 256 and 512 and of the m1 copy at VLEN 512, and the
measured counts of all of them (**D**). The rule:

- The modeled home serves the hart line client one sector transaction at a
  time in request order. A read occupies it for 5 cycles on an idle home and
  then alternately for 4 and 5. A write occupies it for 5 cycles. A read is
  answered 17 cycles after it starts and a write is acknowledged 27 cycles
  after it starts (**D**, from the recorded handshakes). The traced windows
  fit this rule, with a 2-cycle acknowledgement delay when a read follows a
  write within four cycles.
- Six identities with 27-cycle write acknowledgements bound an eight-sector
  store: its seventh and eighth sectors wait for its first two
  acknowledgements.

Before pipelined production, the issue rate was one load sector every 3 cycles
and one single-word store sector every 5, matching or beating the home's.
Only the two-word store sectors at VLEN 128, 7 cycles each, are slower.
Faster production therefore shortens the VLEN 128 copies and memset only, by 12 to 15 cycles (**E**,
section 4), and leaves the VLEN 256 and 512 copies and memset, the m1 copy at
every width, `memcpy_8` and the two-load loops unchanged:

- In the eight-sector copies the load's reads are answered at the home's rate
  whatever the issue rate, the store's sectors take the identities the load
  frees at that rate, and its last two sectors wait for the first two
  acknowledgements, whose time the home's write queue sets.
- In the m1 copy at VLEN 512 the store's second sector would go 3 cycles
  sooner, and so would the next load, but that load's reads queue at the home
  behind the store's two writes, so its data arrives on the same cycle.
- `memcpy_8` and, at VLEN 128 and 256, the two-load loops issue one sector per
  command. At VLEN 512 the loops' two-sector loads are answered at the home's
  rate; where the next loads do wait for the issue datapath (`saxpy_f32_n64`,
  `axpy_f64_n64`), their reads queue behind the store's writes at the home.

On these single-warmup counts, no listed pair leaves `known_slower.json` on
faster production alone. With one VRF read per cycle in the store gather as
well, `memset_256` at VLEN 128 reaches about 142 against 145 (**E**).
Byte-range waits (section 1) are what moves the m1 copy at VLEN 512: the store
sector reads as soon as the load sector with its bytes has written, so its
first write reaches the home a read earlier. With the warmed benchmark
(section 4), warming brings the scalar word copy to 168 cycles and the scalar
memset to 128, and also shortens the vector memset prologue so faster
production with streaming gather lets `memset_256` beat scalar at VLEN 128 and
leave `known_slower.json`, while `memcpy_m1_word_256` stays listed at all three
widths. The pipelined unit also trims a few cycles from the VLEN 512 runs of
the two-load floating-point loops (`axpy_f64_n64`, `saxpy_f32_n64`) as well as
`softmax_poly6_f32_n64` and `layernorm_f32_n64`, and from `sha256_block_64` at
every width, which the row model above treated as unchanged. What the home serves, not how fast the
unit issues, limits the rest; the study's line transfers, which move a 64-byte
line in one transaction, address that.

## 4. Expected cycles

Assumptions behind every **E** number below:

1. Service latencies as traced: load request to response 17 to 22 cycles, with
   the home answering a stream of load sectors every 4 to 5 cycles; store
   request to acknowledgement 27 to 29 cycles. The faster-production estimates
   come from the row model of section 3, whose home serves one sector
   transaction at a time.
2. Store descriptors arrive 3 to 15 cycles after their load is accepted (as
   traced), so arrival never delays a forwarded store.
3. The read request uses the next-state verdict, and the registered verdict
   enables the read in the cycle after the load's last write of `r`. If the
   request waited for the registered verdict, it would add one cycle per
   dependent pair.
4. One posted-store record, register-granularity waits, same-sector store order
   kept, unless a row says otherwise.
5. The fixed part of each call (startup, final acknowledgement, fence and
   counter read) is unchanged.

### m1 copy (`memcpy_m1_word_256`)

With forwarding, the load's final VRF write lands at `t_w`. The store enables
its read of `v0` in the following cycle, which the VRF samples at `t_w+1`.
The store captures and queues the sector at `t_w+2`, and the line client
accepts the request at `t_w+3` in this schedule. The load completes at `t_w+1`,
the registered check clears at `t_w+2` and the next load is accepted at
`t_w+3`. A pair that opens a new sector therefore takes
`25 + 3 = 28` cycles instead of `25 + 9 = 34` (**D**); the first pair, whose
load is answered a cycle sooner, takes 27. From the pair model (**E**):

- VLEN 256: 27, then 28: 302 cycles.
- VLEN 128: a pair whose store opens a new sector takes 28. A pair whose store
  shares the previous store's sector still waits for that store's
  acknowledgement: the previous request is accepted on the edge `a` that
  accepts this pair's load, it is acknowledged at `a+29`, and the pair takes 38
  cycles as on the baseline. Total 606. With same-sector pipelining every
  pair takes 28, for a total of 526.
- VLEN 512: the store reads `v0` after the second load sector's write at
  `a+30`, queues its two sectors at `a+32` and `a+37`, and the next load is
  accepted at `a+38`: 230 cycles. With byte-range waits the first store sector
  goes after the first load sector: 34 cycles per pair, 214 by the pair model
  (one cycle either way depending on the first pair), and 210 to 213 by the
  row model, which also queues the next load's reads behind the store's
  writes at the home; measured 213. Faster production adds nothing at this
  width: the store's second sector would go 3 cycles sooner, but the next
  load's reads still wait for the home to finish the store's two writes.

### m8 copies (`memcpy_256`, `memcpy_m8_word_256`, `memmove_256`)

On the `eec6e71ab` baseline, all three run the same `memcpy_rvv` loop
(`vsetvli e8,m8`, `vle8.v v0`, `vse8.v v0`). `memmove_256` takes the forward
path because its buffers are disjoint. Their vector windows differ only in
the cycles before the first load. The main-tree versions at the time of
this study used an e8/m8 prefix and a 128-byte scalar tail for aligned
`memcpy_256` and `memmove_256`. `memcpy_m8_word_256` used an e64/m8 prefix
with the same size scalar tail.

On the baseline at VLEN 128, the loop takes two iterations of 128 bytes, with
four sectors per command and two VRF registers per sector.

| Event | Baseline (**M** unless marked) | With forwarding (**D**) |
|---|---:|---:|
| First load accepted | 58 | 58 |
| Its last sector queued | 70 (**D**) | 70 |
| Store presented | 73 | 73 |
| Store accepted | 100 | 75 |
| Load registers written | 82 to 97 (**D**) | 82 to 97 |
| Store sectors queued | 107 to 128 (**D**) | 86, 93, 100, 107 |
| Second load accepted | 129 | 108 |
| Second load registers written | 154 to 169 (**D**) | 133 to 148 |
| Second store's last request accepted | 201 | 159 |
| Last acknowledgement | 228 | 186 |

The first store now waits at most for the load's writes and then produces a
sector every 7 cycles; the second load's fourth sector still waits two cycles
for the slot of the first store's second sector. The saving is 42 cycles
(**E**): `memcpy_256` 227 → 185, `memcpy_m8_word_256` 212 → 170,
`memmove_256` 233 → 191. With faster production as well, the store's sectors
follow the load's writes and the home's write rate instead of its own 7-cycle
rate, and `memcpy_256` reaches about 173 (**E**, row model), 12 cycles sooner;
the other two copies gain the same.

At VLEN 256 and 512, the baseline uses one command of eight one-word sectors
and measures 184/175/187 at both widths. At VLEN 512 the load issues six
sectors, waits for slots and queues its last sector at 86 (**D**). It
completes at 114, and the store is accepted at 116 (**M**). The store queues
a sector every 5 cycles (**D**). Its last request is accepted at 158 and
acknowledged at 185 (**M**). With forwarding the store is accepted at 87,
finds each register already written, waits one or two cycles for the slot
its own first sector holds until acknowledged, and has its last request
accepted at 129 or 130 (**D**). The
saving is 28 cycles (**E**, the conservative end): `memcpy_256` 184 → 156,
`memcpy_m8_word_256` 175 → 147, `memmove_256` 187 → 159. Faster production
changes nothing here (**E**, row model): the load's reads are answered at the
home's rate however fast they are issued, the store's sectors take the
identities the load frees at that rate, and its seventh and eighth sectors
wait for the acknowledgements of its first two, which the home's write queue
sets (six identities, 27-cycle acknowledgements).

### Other rows

- `memcpy_8` uses one 8-byte vector load/store pair on the baseline. The
  store's request moves from `t_w+9` to `t_w+3` with forwarding, giving
  118 → 112, 107 → 101 and 107 → 101 (**E**), against 85 scalar. On main
  the aligned row takes the scalar `ld`/`sd` path.
- `memset_256`: `vmv.v.x` then `vse8.v`, no load, so forwarding does not
  apply: 165, 133 and 130 unchanged. Faster production gives about 150 at
  VLEN 128 (**E**, row model): after the first, each 128-byte command's
  two-word sectors take 4 instead of 7 cycles, so the second `vmv.v.x` starts
  9 cycles sooner, and the home then takes that command's writes 5 cycles
  apart. One VRF read per cycle in the gather would give about 142. At VLEN
  256 and 512 the store already issues a sector every 5 cycles, the home's
  write rate, and its last two sectors wait for the first two
  acknowledgements: unchanged.
- `strcpy_255`: its vector time is fault-only-first element runs
  (`strlen_255`, with no stores, takes 5,809, 5,804 and 5,801). It is unchanged
  at 5,920, 5,905 and 5,902.

### Summary

| Pair | VLEN | Scalar | Baseline (**M**) | Forwarding (**E**) | Forwarding and faster production (**E**, row model) |
|---|---:|---:|---:|---:|---:|
| `memcpy_m1_word_256` | 128 | 217 | 654 | 606 | 606 |
| | 256 | 217 | 350 | 302 | 302 |
| | 512 | 217 | 254 | 230 (214 byte-range) | 230 (210 byte-range) |
| `memcpy_256` | 128 | 191 | 227 | 185 | 173 |
| | 256 | 191 | 184 | 156 | 159 |
| | 512 | 191 | 184 | 156 | 159 |
| `memcpy_m8_word_256` | 128 | 242 | 212 | 170 | 158 |
| | 256 | 245 | 175 | 147 | 150 |
| | 512 | 245 | 175 | 147 | 150 |
| `memmove_256` | 128 | 1,089 | 233 | 191 | 179 |
| | 256 | 1,089 | 187 | 159 | 162 |
| | 512 | 1,089 | 187 | 159 | 162 |
| `memset_256` | 128 | 145 | 165 | 165 | 150 |
| | 256 | 157 | 133 | 133 | 133 |
| | 512 | 157 | 130 | 130 | 130 |
| `memcpy_8` | 128 | 85 | 118 | 112 | 112 |
| | 256 | 85 | 107 | 101 | 101 |
| | 512 | 85 | 107 | 101 | 101 |
| `strcpy_255` | all | 1,092 | 5,920 / 5,905 / 5,902 | unchanged | unchanged |

### Measured on the implementation

`vec_perf_bench` on the implementation, against the same program on
`eec6e71ab` (**M**; vector cycles, VLEN 128 / 256 / 512). Every other pair and
every scalar count is unchanged; no pair is slower.

| Pair | Before | After |
|---|---|---|
| `memcpy_m1_word_256` | 654 / 350 / 254 | 606 / 302 / 230 |
| `memcpy_256` | 227 / 184 / 184 | 185 / 159 / 159 |
| `memcpy_m8_word_256` | 212 / 175 / 175 | 170 / 150 / 150 |
| `memmove_256` | 233 / 187 / 187 | 191 / 162 / 162 |
| `memcpy_8` | 118 / 107 / 107 | 112 / 101 / 101 |
| `axpy_f64_n64` | 2,749 / 1,422 / 867 | 2,072 / 1,082 / 713 |
| `saxpy_f32_n64` | 1,421 / 757 / 477 | 1,081 / 596 / 411 |
| `add_i32_n64` | 1,181 / 619 / 379 | 1,051 / 557 / 338 |
| `aes128_gcm_64` | 5,531 at each width | 5,516 at each width |
| `aes128_expand` | 772 at each width | 766 at each width |

The m1 copy and the VLEN 128 m8 copies match the estimates exactly; the
eight-sector copies at VLEN 256 and 512 save 25 cycles, three fewer than
estimated. The two-load loops (`add_i32_n64`, `saxpy_f32_n64`,
`axpy_f64_n64`) gain from the record: their store no longer holds a context
while it waits for its acknowledgement, so the next iteration's two loads can
both start beside it.

Byte-range waits, against forwarding (**M**; vector cycles, VLEN 128 / 256 /
512). Every other pair and every scalar count is unchanged; no pair is
slower.

| Pair | Forwarding | Byte-range waits |
|---|---|---|
| `memcpy_m1_word_256` | 606 / 302 / 230 | 606 / 302 / 213 |
| `strchr_last_64` | 124 / 129 / 129 | 124 / 129 / 124 |

The m1 copy at VLEN 512 lands at the row model's upper estimate (210 to 213):
the read after the store's same-line write pair, answered a cycle late in
the traces, is now on the path. In the benchmark's aligned copies at VLEN
128 and 256 each register a store reads is written by one load sector, so
nothing waits less there.

Of the listed copy, memset and string pairs, these left or would leave the
single-warmup `known_slower.json` (an exception is removed only on a measured
strict win):

- Forwarding alone: `memcpy_256` at VLEN 128 (measured 185 against 191;
  removed).
- Byte-range waits: `memcpy_m1_word_256` at VLEN 512 (measured 213 against
  217; removed).
- Faster production: none on its own (section 3). With one VRF read per cycle
  in the store gather as well, `memset_256` at VLEN 128 (about 142 against
  145).

`memcpy_m1_word_256` at VLEN 128 and 256, `memcpy_8` at every width and
`strcpy_255` at every width stay listed.

These counts come from the single-warmup benchmark of the revisions named
above. The warmed benchmark at the forwarding merge runs each kernel untimed
until its caches and predictors settle and keeps its fastest timed call,
which shortens the scalar copies most. The table shows measured vector cycles
at VLEN 128 / 256 / 512 on the forwarding merge and its warmed baseline (**M**).

| Pair | Scalar | Pre-forwarding baseline | Forwarding |
|---|---|---|---|
| `memcpy_m1_word_256` | 168 | 663 / 351 / 248 | 598 / 294 / 205 |
| `memcpy_m8_word_256` | 168 | 220 / 169 / 169 | 167 / 142 / 142 |
| `memcpy_256` | 173 | 211 / 169 / 169 | 168 / 142 / 142 |
| `memset_256` | 128 | 147 / 115 / 113 | 147 / 115 / 111 |
| `memcpy_8` | 68 | 101 / 101 / 101 | 93 / 93 / 93 |

On the forwarding merge, `memcpy_m8_word_256` leaves the list at every width
and `memcpy_256` leaves at VLEN 128. Adding pipelined sector production with
streaming store gather shortens `memset_256` at VLEN 128 past scalar so
`memset_256` leaves the list at every width, and further shortens `memcpy_256`,
`memcpy_m8_word_256`, `memmove_256` and `strcpy_255` at VLEN 128,
`axpy_f64_n64`, `saxpy_f32_n64`, `softmax_poly6_f32_n64` and
`layernorm_f32_n64` at VLEN 512, and `sha256_block_64` at every width, with no
pair slower and every scalar count unchanged. `memcpy_m1_word_256` stays listed
at every width, including VLEN 512, where byte-range waits brought it under the
single-warmup scalar count: 205 cycles do not beat the warmed scalar's 168.
`memcpy_8` stays listed at every width.

### What stays out of scope

Closing the m1 copy at VLEN 128 and 256 needs several loads into one register
group in flight at once, which needs renaming or a writeback hold that delays a
younger load's VRF write until an older store has captured the register. Both
change the VMU's ordering contract far more than this rule does. Software
unrolling into independent registers is not a substitute the benchmarks may
use.

## 5. Timing risk

The starting point is the admission change's own timing. Its added
near-critical endpoints are outside the VMU: the clock enables of the head
descriptor register (`vmem_head_q`, 256 active-mask endpoints), its segment
and mask fields, the two entries' mask and page inputs, and the head MMU's
ordinary-span registers (`first_p0_elem_q`, `run_elem_q`, segment page
numbers). The VMU itself has few near-critical endpoints, and the admission
change barely moves them. Its closest paths are the writeback byte-enable
decode into `xw_en_q` (one endpoint, the tightest), the VRF read data into the
store gather register `st_sec_data_q` (158 endpoints) and the descriptor's
kind into the acceptance state: an eight-level path from
`vmem_head_q.is_store` (fan-out 142) to the context clock enables.

New paths and their depth (**D**, six-input LUT levels):

| Path | Depth | Containment |
|---|---:|---|
| Cover bits: each identity's absolute range against `m_abs_lo`, `m_abs_r1` and `m_abs_r2`, ANDed with `slot_meet` | compare plus window test (`slot_meet`, 3 to 4) and stage-M add, into registers (`l_cover0/1/2_q`, shifted through `g_cover_*`) | Ranges stored at allocation; `m_abs_lo = vd_vs3_q + m_reg_lo_q` and `m_abs_r1`/`m_abs_r2` add 1 and 2 in stage M ahead of the compares, and each bit ANDs the unregistered `slot_meet` |
| Read request: slot validity next state (`wb_slot_q` match and last beat), six-way OR, the `WB_BEAT` match against `wb_abs_reg_q`, the stage qualifier (`g_pending_cur` and `l_pending0`) | 4, plus 1 in the arbiter's priority register | Depends on `wb_abs_reg_q`, `g_rd_abs_q` and `l_abs_lo_q` being registered; adding `vd` in front of either compare adds one or two levels. Never use the writeback byte-enable decode |
| Registered read gates (`g_fwd_ready_q`, `l_fwd_ready_q`) | in parallel with the arbiter's priority register | Adds nothing to the request path |
| Acceptance exemption and the record's segments | into the registered `cmd_clear_q` | Four more segment comparators read `vmem_head_q.seg0` and `.seg1` (8 to 12 comparators on those 68 bits). The exemption reads `cmd_fwd_q`, a registered copy of the presented command's kind and retired-span flag taken while the same command was presented the cycle before, so it adds no load on `vmem_head_q.is_store` or `.free_vmt`; a new command is checked without the exemption for its first cycle |
| Unit-empty test with the record | stays one LUT | `rec_busy_q`, one flop equal to `rec_valid_q \|\| rec_done_q`; feeds `o_ready`, `vmu_accept` and the `vmem_head_q` clock enables, and `o_ready` stays shallower than `vmu_cmd_valid` |
| Move into the record using `capture_last = (g_last_cap_q && g_last_q) || (l_skip && l_last_q)` when active and non-fatal and the record-free test into about 80 flops (record fields and ownership bits) | 4 to 5 | Deferred eligibility uses registered capture and ownership state. The live fatal interlock gates both moves. |
| Record in `o_idle`, `o_idle_next`, `o_store_busy` | +1 input | From the record's valid and done flops |
| Record completion | 1 | Serialized behind context completion inside the VMU; the VMT interface is unchanged |
| Byte-range window test: each identity's 16-bit window base against `m_abs_base_q` (a subtraction and two compares) into `l_meet_q` and `l_cover0/1/2_q` | 3 to 4, into registers | Both operands registered; `m_abs_base_q` is its own stage-M register, one adder after the stage-A sector-base sum, off the mask path |
| Writeback-beat term with the window test | +1 (six-way `g_meet_q`/`l_meet_q` select) | In parallel with the register compare; the select reads registered `wb_slot_q` |

To keep the vector unit's count flat:

- Forward through the VRF. A response-buffer or writeback-beat bypass into
  `st_sec_data_q` would widen the 158-endpoint gather path.
- The descriptor registers gain no field and no new load on their kind and
  retired-span bits: the exemption uses `cmd_fwd_q`. A first build that read
  `vmem_head_q.is_store` directly moved the descriptor register's clock
  enables and data inputs, which start at that bit, into the near-critical
  window. The two new segment comparator pairs still read the segments and
  end in `cmd_clear_q`; if they show growth, compare registered copies of the
  presented segments in the same way.
- Register every decision; no new path crosses from the line client or the VRF
  into the VMU's control in one cycle.
- Budget: the vector unit's weighted near-critical count within 2 percent of
  the admission change's, measured on the full design rather than a block
  build. The whole-design timing requirement applies as for any change.

Measure forwarding on top of the admission change only once that change's own
timing is settled, so the two changes' growth can be told apart.

## 6. Scalar exactness

Forwarding is local to `vec_vmu`; `vec_unit`, the VMT, the head MMU, the line
client and every scalar path keep their logic. With no vector memory command
presented, the record stays empty, no verdict is consulted and every VMU
output matches the build without forwarding, as checked by the vector-idle
miter in section 2.

- CoreMark and `csr_test` are built without the vector extension. Their cycle
  counts must stay exact in BRAM and DDR, default and vector-enabled, at all
  three widths, with identical program hashes.
- The paired suite's scalar halves run with the vector unit idle; every scalar
  count must stay exact.
- With vector traffic, scalar timing may change only through existing
  vector-to-scalar interactions: VMT range holds, fence and trap drains, the
  shared line client and the walk guard on `o_store_busy`. The record keeps
  each of them live until the store's last acknowledgement, as the store's
  context does on the baseline. Where a scalar count in a mixed program
  changes, find the first divergent scalar request with an isolated replay
  before accepting it.

## Reproducing the measurements

To reproduce a historical schedule, use its RTL revision and matching
benchmark image. The same capture command on main records the current
instruction streams described in [Expected cycles](#4-expected-cycles).
The benchmark's per-window recorder marks vector windows with `2 × ID + 1`.
The IDs are 15 (`memcpy_256`), 16 (`memset_256`), 17 (`memmove_256`), 27
(`memcpy_8`), 41 (`memcpy_m8_word_256`) and 42 (`memcpy_m1_word_256`).

```bash
FROST_VEC_PERF_TRACE=/workspace/trace_v128.csv \
FROST_VEC_PERF_TRACE_MARKERS=31,33,35,55,83,85 \
    ./scripts/frost.py cocotb vec_perf_bench_v128
```

Use `vec_perf_bench_v512` and a different output path for VLEN 512. The
historical traced runs reproduce the untraced cycle counts exactly. In the
warmed benchmark, warm-up calls carry marker 0. A short kernel shows two
timed windows and reports the faster one.

Read VMU acceptance at the edge on which `vmu_state` leaves `VMU_IDLE` for a
command and completion from `vmu_done`. The line client accepts a request on
the edge after a row with both `lc_req` and `lc_ready`. The VMU captures a
response on the edge after a row with `lc_resp`. Derive VRF reads and writes,
store gather and payload-queue allocation from the RTL sequence, or capture
those signals in a waveform of the same executable to observe the edges
directly.

The row model of section 3 runs the unit cycle by cycle: the issue states of
`vec_vmu` (or pipelined stages, for faster production), six identities taken
in circular order, the two-entry request queue under a line client that takes
a request every cycle, the writeback machine (it picks a slot on the cycle
after the response and writes one register per cycle, landing a cycle
later), the forwarding verdict as the unit registers it, and the home rule of
section 3. Each window starts from its traced first acceptance. In the model,
a copy's next load is accepted two cycles after the store's last capture, and
memset's next store 18 cycles after it, when its `vmv.v.x` has written the
group. On traces of the forwarding implementation (the markers above plus
23, 57, 65, 67 and 79
for `dot_f32_ord_n64`, `add_i32_n64`, `saxpy_f32_n64`, `axpy_f64_n64` and
`dot_i32_vwmul_n64`), it reproduces every line-client request row and the last
acknowledgement of `memcpy_256`, `memcpy_m8_word_256`, `memmove_256` and
`memset_256` at all three widths and of `memcpy_m1_word_256` at VLEN 512, and
the last acknowledgement of the m1 copy at VLEN 256.

The m1 pair model below encodes the rules and latencies above. With no
options it reproduces 654, 350 and 254; the options give the estimates in
section 4 and the two-context comparison in section 1 (`fwd=True` alone:
648, 344 and 245).

```python
def m1_copy(vlen, fwd=False, record=False, byte_range=False, pipe=False):
    """Cycles of memcpy_m1_word_256 and the load-to-load pair periods."""
    nsec = 2 if vlen == 512 else 1
    pairs = {128: 16, 256: 8, 512: 4}[vlen]
    avail = [0, 0]  # edge from which each context takes a command
    rec_free = 0  # edge from which the record takes a store
    prev_sector, prev_release = None, 0
    a, lc = 53, 0  # first load accepted at edge 53, context 0
    periods = []
    for i in range(pairs):
        first, last = i == 0, i == pairs - 1
        w_last = (25 if nsec == 1 else 30) - (1 if first else 0)
        w_first = w_last if nsec == 1 else w_last - 4
        tw_last, tw_first = a + w_last, a + w_first
        load_free = tw_last + 3  # load's context reusable
        oc = 1 - lc
        sector = i // 2 if vlen == 128 else i  # two 16-byte stores per sector
        hold = prev_release if (sector == prev_sector and not pipe) else 0
        ready = max(a + 3 * nsec + 1 if fwd else tw_last + 3, hold)
        s, sc = min((max(ready, avail[oc]), oc), (max(ready, load_free), lc))
        forwarded = s < tw_last + 3
        q = s
        for k in range(nsec):
            need = (tw_first if byte_range and k == 0 else tw_last) if forwarded else 0
            q = max(q + 3, need) + 2  # read on the next edge, then capture and queue
        r_last = q + 1  # line client accepts
        ack = r_last + (27 if last else 29)
        if record and max(q, rec_free) < ack:
            avail[sc] = max(q, rec_free) + 1  # context freed by the move
            rec_free = ack + 3
        else:
            avail[sc] = ack + 3
        if sc != lc:
            avail[lc] = load_free
        prev_sector, prev_release = sector, ack + 3
        if last:
            return r_last + 26, periods
        a_next, lc = min((max(r_last, tw_last + 3, avail[c]), c) for c in (0, 1))
        periods.append(a_next - a)
        a = a_next
```
