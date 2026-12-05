# Vector load-to-store forwarding

Let a retired vector store start in the memory unit's second context while
the load that writes its source registers is still in flight, and gather each
source register on the cycle after that load's last write to it lands. A
unit-stride copy then overlaps the store's acceptance and sector setup with
the load's cache latency instead of starting them after the load completes.
This note specifies the rule, its proof obligations, its interaction with
faster sector production, the expected cycles of the copy and memset pairs,
the timing risk at the target clock and the scalar exactness requirement.
`vec_vmu.sv` implements it (parameter `FORWARD`, on by default); section 4
gives the estimates and the counts measured on the implementation.

The baseline is the unmerged admission-overlap revision
`eec6e71ab418cc5e1f461fbde6b610c75028c90d` (two retired descriptor entries,
concurrent VMU contexts, posted stores, the vector floating-point reservation
rule) and [the vector memory study](vector_memory_next.md) at the same
revision. Numbers are marked as in that study: **M** measured on this
revision, **D** derived from the RTL state sequence and the measurements,
**E** estimated.

## Where a copy spends its cycles

`memcpy_m1_word_256` runs `memcpy_m1_rvv`: `vsetvli e8,m1`, `vle8.v v0`, two
scalar adds, `vse8.v v0`, an add and a branch, for 16, 8 and 4 iterations at
VLEN 128, 256 and 512. Every store reads the register the load before it
writes, and every load writes the register the store before it reads.

`vec_vmu` accepts a retired span into its free context once its single issue
datapath is idle and a registered check, made a cycle after the command is
presented, finds no conflict. A store whose registers meet a live load's
destination group is a conflict, so today the store starts only after the
load's context completes. A posted store keeps its context and its sectors
until its last acknowledgement, and no command may touch a sector of a live
store. A later load into the same register waits for the older load's
completion and, through the in-order issue datapath, for the store's capture.

`vec_perf_bench` traces of this revision (`FROST_VEC_PERF_TRACE`, see
[Reproducing the measurements](#reproducing-the-measurements)) give the
following steady-state schedule for one independent pair at VLEN 128 and 256
(**M**; `a` is the edge on which the VMU accepts the load):

| Event | Edge |
|---|---:|
| Load accepted | `a` |
| Load request accepted by the line client | `a+4` |
| Load response captured (service latency 18) | `a+22` |
| VRF write of `v0` (`t_w`) | `a+25` |
| Load context completes | `a+26` |
| Store accepted (`t_w+3`) | `a+28` |
| Store request accepted, next load accepted | `a+34` |
| Store acknowledgement (latency 29) | `a+63` |

At VLEN 128 two consecutive 16-byte stores share a 32-byte sector, so every
second store also waits for the previous store's acknowledgement: it is
accepted at `a+32` and the next load at `a+38`. The 16 pairs alternate 34 and
38 cycles (**M**: 33, 38, 34, 38 and so on). At VLEN 512 an m1 command is two
sectors; the load's two writes land at `a+26` and `a+30`, the store needs two
five-cycle sector gathers, and a pair takes 44 cycles (43 for the first,
**M**). Store descriptors reach the VMU 3 to 12 cycles after their load is
accepted (**M**), well before the load's data.

Every m1 call is the last store request's edge plus 26 cycles: the window
starts 53 cycles before the first load is accepted, the final store's
acknowledgement takes 27 cycles (no load follows it), fence and counter read
take 15, and the benchmark excludes 16 marker cycles (**M**). A pair-level
model of the VMU's acceptance, gather and context rules with these latencies
(**D**, listed under [Reproducing the measurements](#reproducing-the-measurements))
reproduces all three measurements exactly:

| VLEN | Pair periods today (model) | Cycles | Measured |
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
  Case C partial launches have the flag clear and never forward.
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
register conflict.

### What the store waits for

The store runs `VMU_SEC_BASE`, `VMU_SEC_MASK` and `VMU_SEC_ALLOC` at once.
Before each VRF beat it waits until the register that beat reads has no
pending write from a live load. The register the next read will use,
`next_r`, is:

| State | Condition | `next_r` |
|---|---|---|
| `VMU_SEC_ALLOC` | store, sector has active bytes, slot and queue entry free (today's early-request condition) | `vd_vs3_q + prep_reg_lo_q` |
| `VMU_ST_ADDR` | waiting for or holding the grant | `vd_vs3_q + st_reg_cur_q` |
| `VMU_ST_CAP` | `st_reg_cur_q != st_reg_hi_q` | `vd_vs3_q + st_reg_cur_q + 1` |

There is no early request in `VMU_ST_CAP` on a sector's last beat; the next
read is at least three cycles away and is requested again from
`VMU_SEC_ALLOC`. In `vec_unit` no other port-4 owner requests while the VMU
is busy, so removing that request changes no schedule.

`next_r` is held in a pre-added register, `st_next_abs_reg_q`, loaded one
state ahead of its use. Each load identity records its absolute register range
`[buf_abs_lo_q[s], buf_abs_hi_q[s]]` at allocation from the registered
preparation fields, and the writeback machine records its absolute register,
`wb_abs_reg_q`, when it picks a slot and increments it per beat. From these,
with per-slot cover bits `cover_q[s] = (buf_abs_lo_q[s] <= next_r <=
buf_abs_hi_q[s])` registered with `st_next_abs_reg_q`:

```text
pending_next = OR over identities s of
                   buf_valid_q[s] && !buf_store_q[s] && cover_q[s]
                   && !(wb_state_q == WB_BEAT && wb_slot_q == s && last beat)
             || (wb_state_q == WB_BEAT && wb_abs_reg_q == next_r)
```

`!buf_store_q[s]` is required: a store identity keeps the register fields of
whichever load used that slot before (`VMU_ST_CAP` does not rewrite them), and
without the qualifier a store could wait on its own stale entry. Only the
other context can hold a live load, and that load has queued all its sectors
before the store is accepted, so no new pending write appears while the store
waits.

- `o_xr_req` is today's request, qualified by the table above and by
  `!pending_next`.
- `fwd_ready_q <= !pending_next` is registered on the same edge on which the
  port-4 arbiter registers its priority.
- `o_xr_en = (issue_state_q == VMU_ST_ADDR) && i_xr_grant && fwd_ready_q`, and
  `VMU_ST_ADDR` advances to `VMU_ST_CAP` on the same condition. The VMU is then
  locally safe for any grant sequence, including an unconstrained grant in a
  proof harness.

The verdict is computed from next-state values: an identity whose last beat
issues on this edge and the registered write that lands on this edge no
longer count. The request rises on the cycle before the last write of `r`
lands, the arbiter grants on the next cycle, and the read address is taken on
the edge after the write (the VRF returns the value written on an earlier
edge). For a two-register sector at VLEN 128, the first register is read on
the cycle its neighbour's write is in flight, and the second a cycle later.
Withholding the request while waiting keeps the grant aligned with the first
cycle the data is valid; it does not give other owners the port, since
off-head reads wait for an idle VMU and head-service reads for an idle
backend.

The store keeps reporting its group in `o_store_mask` from acceptance until
capture, and the load keeps its group in `o_load_mask` until completion. The
vector unit's hazard checks therefore keep blocking younger arithmetic that
writes the store's sources or reads the load's destination.

Register granularity is the first step. At VLEN 512 an m1 register spans two
sectors, so the store's first sector waits for the load's second sector. A
byte-range variant compares the store beat's VRF byte range with each load
identity's range and lets the first store sector go after the first load
sector. It saves 16 cycles at VLEN 512 only (section 4) and is not part of the
first change.

### The posted-store record

A posted store holds a context until its last acknowledgement, 27 to 29
cycles after its last request (**M**). With forwarding, the next store wants a
context while the current load holds one and the previous store, waiting for
its acknowledgement, holds the other. With two contexts only, every store
after the first takes the load's context once the load completes, so it is
not forwarded and pairs stay at today's length (**D**, model: 648, 344 and 245
cycles at VLEN 128, 256 and 512).

The record holds one captured retired store until its acknowledgements
arrive: `rec_valid_q`, `rec_done_q`, `rec_seg0_q`, `rec_seg1_q` and
`rec_vmt_idx_q`. Identities and queued requests carry an owner code (context
0, context 1 or record) in place of `buf_ctx_q` and `pay_ctx_q`.

- **Who moves:** only a store context holding a retired span
  (`ctx_store_q[c] && ctx_free_vmt_q[c]`). Serial stores (Case C partial
  page-0 stores, element-run stores) stay in their context and complete there
  after their last acknowledgement, as today; `HM_PARTIAL_RUN` and
  `HM_RUN_WAIT` rely on that `o_done`.
- **When:** after the store has captured every byte, while it still owns a
  valid identity or queued request (`!ctx_drained[c]`), and while
  `!rec_valid_q && !rec_done_q`. On the capture edge the condition uses
  `capture_last`; a deferred move uses registered state only and never
  `i_lc_resp_valid`. A store with no identities (every sector inactive) or
  whose identities all drained completes from its context as today.
- **The move edge:** `rec_valid_q` sets and the record takes the context's
  segments and VMT index. Every valid identity of the context, including one
  allocated on that edge, and every queued request of the context become
  record-owned; an acknowledgement on the same edge still clears its
  identity. `ctx_live_q[c]` clears directly, without `ctx_done_q` and without
  `o_done`, and the context takes a new command from the next cycle.
- **Drain:** when the record owns no valid identity and no queued request,
  `rec_valid_q` clears and `rec_done_q` sets for one cycle, unless a context
  completes on that edge (order: context 0, context 1, record); the record
  then waits a cycle. In the `rec_done_q` cycle the VMU presents `o_done`,
  `o_vmt_done_valid` and `o_vmt_done_idx = rec_vmt_idx_q`, gated like today by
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
  error as today, with `o_fatal_addr` from that identity; no `o_done` or VMT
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
request leaves the unit. Fault-only-first loads run as element runs that start
only when the unit is empty, and a store after one waits for the trimmed `vl`
to commit before its span is prepared. Neither can be a forwarding producer or
consumer.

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
coherence home sees the same per-sector request order as today. Another
agent's probe or write to the source can land between the load's response and
the store's request, as it can today between the load and a later store.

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
unconstrained grant to check the local `fwd_ready_q` gate. Its route mode
gains a one-byte VRF model that returns the last write of a watched byte on a
read of that register, read-first on the write's edge, with all other read
data free. Responses stay arbitrary in order and timing; safety assumes no
fairness. An error-enabled task removes today's `i_lc_resp_error = 0`
tie-off.

| Property | Target | Covers | Planted bug and the property that must catch it |
|---|---|---|---|
| `p_gather_after_pending_write` (replaces `p_gather_after_older_load`), from interface observations only: when the VMU reads `r`, every sector of every older load covering `r` has had its response, and no older load writes `r` on that edge or later | `vec_vmu_ctx` | store waits beside its load; read on the edge after the last write; second load sector answered first | omit the `WB_BEAT` term, so the read collides with the write and returns the old byte; keep beat 0's `next_r` and cover bits through `VMU_ST_CAP`, so beat 1 of a two-register sector reads early; compare `reg_lo`/`reg_hi` without `vd` |
| `p_fwd_route_data`: a watched destination byte of a store request equals the byte the load's response carried for the watched source byte | `vec_vmu_ctx` route mode, VLEN 128 and 512 | byte delivered end to end with the store accepted before the load's response | the two bugs above, through the read-first VRF model |
| `p_store_after_dependent_response`: a store request carrying bytes of `r` follows the response of every older load sector covering `r` | `vec_vmu_ctx` | store request offered two edges and accepted three edges after the load's last write of the store's first register | count an identity as pending only once its response has arrived |
| `p_fwd_progress` (fairness stated: the arbiter grants each request a cycle later): a waiting store whose register has no ghost-pending write reads it within two cycles | `vec_vmu_ctx` | store reads on the cycle after the write | omit `!buf_store_q[s]`, so the store waits on its own stale identity |
| `p_owner_conservation`: every valid identity and queued request belongs to exactly one live context or the record; `p_two_contexts` becomes two contexts plus the record | `vec_vmu_ctx` | move on the capture edge; deferred move after the record frees, with a new load in the other context; move while the last request is still queued and a new command takes the freed context | leave identities or the queued request tagged to the context after the move |
| `p_done_once`: every command completes exactly once; a moved store's `o_done` and VMT release come one edge after its last acknowledgement; `p_posted_vmt`: the record never releases before then | `vec_vmu_ctx` | record and context draining on the same edge | pulse `o_done` on the move; drop or overwrite the record's completion when a context completes on the same edge; release on the first acknowledgement |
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
different waits:

- Forwarding removes the load-to-store latency wait. It helps every pair whose
  store reads the preceding load's registers, including one-sector m1
  commands at VLEN 128 and 256, where faster production has nothing to
  shorten.
- Faster production shortens multi-sector commands: m8 copies, memset, m1 at
  VLEN 512, and the two-sector loads of reductions and dot products. Without
  forwarding the store starts after the load completes, so its whole
  production time is exposed. With forwarding part of it hides behind the
  load's latency, and what remains is set by the store's own rate: a sector
  every 5 or 7 cycles, while the home answers load sectors every 4 to 5
  cycles.

Their savings overlap in m8 copies. At VLEN 128 `memcpy_256` saves 42 cycles
with forwarding alone, about 24 with faster production alone (12 per
128-byte store) and about 58 with both (**E**, section 4). In the m1 copy at
VLEN 512 they add: 40 with byte-range forwarding, 12 with faster production,
52 with both.

Forwarding should come first. It reaches the listed m1 copies at every width,
it is local to the acceptance check, one wait condition and the record, and
its proofs extend the existing `vec_vmu_ctx` model. Faster production
restructures the issue pipeline and needs new stability proofs. It should
follow directly: beyond `memset_256` at VLEN 128, several listed non-copy
pairs are within a few percent of scalar and use multi-sector loads
(`dot_u8_n64` at VLEN 128, 323 against 319; at VLEN 512 `sum_i32_n64`, 267
against 256; `dot_f32_ord_n64`, 549 against 534; `dot_i32_vwmul_n64`, 372
against 355, **M**). Keep byte-range waits and same-sector pipelining out of
the first landing; measure forwarding and faster production first.

Neither makes the other cheaper to build. Faster production already has to
freeze an occupied stage under backpressure, and the forwarding wait becomes
one more freeze condition on its gather stage, so building it after
forwarding needs no separate mechanism; the order only decides which change
carries that condition. The record frees contexts for any later overlap,
including three-command overlap in two-load loops and the line transfers of
the study's section 2.

## 4. Expected cycles

Assumptions behind every **E** number below:

1. Service latencies as traced: load request to response 17 to 22 cycles, with
   the home answering a stream of load sectors every 4 to 5 cycles; store
   request to acknowledgement 27 to 29 cycles.
2. Store descriptors arrive 3 to 15 cycles after their load is accepted (as
   traced), so arrival never delays a forwarded store.
3. Next-state verdict and early read request: a store reads `r` on the cycle
   after the load's last write of `r`. Registering the verdict before the
   request instead adds one cycle per dependent pair.
4. One posted-store record, register-granularity waits, same-sector store order
   kept, unless a row says otherwise.
5. The fixed part of each call (startup, final acknowledgement, fence and
   counter read) is unchanged.

### m1 copy (`memcpy_m1_word_256`)

With forwarding the store reads `v0` at `t_w`, captures at `t_w+1`, queues
its sector at `t_w+2` and has its request accepted at `t_w+3`. The load
completes at `t_w+1`, the registered check clears at `t_w+2` and the next
load is accepted at `t_w+3`. An independent pair therefore takes
`25 + 3 = 28` cycles instead of `25 + 9 = 34` (**D**); the first pair, whose
load is answered a cycle sooner, takes 27. From the pair model (**E**):

- VLEN 256: 27, then 28: 302 cycles.
- VLEN 128: a pair whose store opens a new sector takes 28. A pair whose store
  shares the previous store's sector still waits for that store's
  acknowledgement: the previous request is accepted on the edge `a` that
  accepts this pair's load, it is acknowledged at `a+29`, and the pair takes 38
  cycles as today. Total 606. With same-sector pipelining every pair takes 28:
  526.
- VLEN 512: the store reads `v0` after the second load sector's write at
  `a+30`, queues its two sectors at `a+32` and `a+37`, and the next load is
  accepted at `a+38`: 230 cycles. With byte-range waits the first store sector
  goes after the first load sector: 34 cycles per pair, 214 (one cycle either
  way depending on the first pair). Faster production then saves the 3 cycles
  between the store's two sectors; the home still answers the two load sectors
  4 cycles apart, so a pair takes about 31: about 202.

### m8 copies (`memcpy_256`, `memcpy_m8_word_256`, `memmove_256`)

All three run the same `memcpy_rvv` loop (`vsetvli e8,m8`, `vle8.v v0`,
`vse8.v v0`); `memmove_256` takes the forward path because its buffers do not
overlap. Their vector windows differ only in the cycles before the first load.

VLEN 128, two iterations of 128 bytes, four sectors per command, each sector
two VRF registers (**M** unless marked):

| Event | Today | With forwarding (**D**) |
|---|---:|---:|
| First load accepted | 58 | 58 |
| Its last sector queued | 70 | 70 |
| Store presented | 73 | 73 |
| Store accepted | 100 | 75 |
| Load registers written | 82 to 97 | 82 to 97 |
| Store sectors queued | 107 to 128 | 86, 93, 100, 107 |
| Second load accepted | 129 | 108 |
| Second load registers written | 154 to 169 | 133 to 148 |
| Second store's last request accepted | 201 | 159 |
| Last acknowledgement | 228 | 186 |

The first store now waits at most for the load's writes and then produces a
sector every 7 cycles; the second load's fourth sector still waits two cycles
for the slot of the first store's second sector. The saving is 42 cycles
(**E**): `memcpy_256` 227 → 185, `memcpy_m8_word_256` 212 → 170,
`memmove_256` 233 → 191. With faster production as well, the store is bound
by the load's writes instead of its own 7-cycle rate, and `memcpy_256`
reaches about 169 (**E**).

VLEN 256 and 512, one command of eight sectors (**M** at VLEN 512; VLEN 256
measures the same 184/175/187 and has the same one-word sectors): the load
issues six sectors, waits for slots, and queues its last sector at 86; it
completes at 114; the store is accepted at 116 and queues a sector every 5
cycles; its last request is accepted at 158 and acknowledged at 185. With
forwarding the store is accepted at 87, finds each register already written,
waits one or two cycles for the slot its own first sector holds until
acknowledged, and has its last request accepted at 129 or 130 (**D**). The
saving is 28 cycles (**E**, the conservative end): `memcpy_256` 184 → 156,
`memcpy_m8_word_256` 175 → 147, `memmove_256` 187 → 159. With faster
production the store follows the load's sector stream, but its seventh and
eighth sectors still wait for the acknowledgements of its first two (six
identities, 27-cycle acknowledgements): last request at about 123, about 149
for `memcpy_256` (**E**).

### Other rows

- `memcpy_8`: one 8-byte pair. The store's request moves from `t_w+9` to
  `t_w+3`: 118 → 112, 107 → 101 and 107 → 101 (**E**), against 85 scalar.
- `memset_256`: `vmv.v.x` then `vse8.v`, no load, so forwarding does not
  apply: 165, 133 and 130 unchanged. Faster production gives about 141 at
  VLEN 128, where each 128-byte command's four two-word sectors take 4 instead
  of 7 cycles and the second `vmv.v.x` starts 12 cycles sooner, and about 126
  and 123 at VLEN 256 and 512, where the six identities and 27-cycle
  acknowledgements then bind (**E**).
- `strcpy_255`: its vector time is fault-only-first element runs
  (`strlen_255`, with no stores, takes 5,809, 5,804 and 5,801). It is unchanged
  at 5,920, 5,905 and 5,902.

### Summary

| Pair | VLEN | Scalar | Today (**M**) | Forwarding (**E**) | Forwarding and faster production (**E**) |
|---|---:|---:|---:|---:|---:|
| `memcpy_m1_word_256` | 128 | 217 | 654 | 606 | 606 |
| | 256 | 217 | 350 | 302 | 302 |
| | 512 | 217 | 254 | 230 (214 byte-range) | 202 (byte-range) |
| `memcpy_256` | 128 | 191 | 227 | 185 | 169 |
| | 256 | 191 | 184 | 156 | 149 |
| | 512 | 191 | 184 | 156 | 149 |
| `memcpy_m8_word_256` | 128 | 242 | 212 | 170 | 154 |
| | 256 | 245 | 175 | 147 | 140 |
| | 512 | 245 | 175 | 147 | 140 |
| `memmove_256` | 128 | 1,089 | 233 | 191 | 175 |
| | 256 | 1,089 | 187 | 159 | 152 |
| | 512 | 1,089 | 187 | 159 | 152 |
| `memset_256` | 128 | 145 | 165 | 165 | 141 |
| | 256 | 157 | 133 | 133 | 126 |
| | 512 | 157 | 130 | 130 | 123 |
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

Of today's listed copy, memset and string pairs, these leave or would leave
`known_slower.json` (an exception is removed only on a measured strict win):

- Forwarding alone: `memcpy_256` at VLEN 128 (measured 185 against 191;
  removed).
- With byte-range waits: `memcpy_m1_word_256` at VLEN 512 (about 214 against
  217; the margin is inside the estimate's error).
- With byte-range waits and faster production: `memcpy_m1_word_256` at
  VLEN 512 (about 202). `memset_256` at VLEN 128 (about 141 against 145)
  leaves on faster production alone.

`memcpy_m1_word_256` at VLEN 128 and 256, `memcpy_8` at every width and
`strcpy_255` at every width stay listed.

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
| Cover bits: each identity's absolute range against `st_next_abs_reg_q` | 2, into registers | Ranges stored at allocation and `next_r` pre-added, so no adder precedes a compare |
| Read request: slot validity next state (`wb_slot_q` match and last beat), six-way OR, the `WB_BEAT` match against `wb_abs_reg_q`, the state qualifier | 4, plus 1 in the arbiter's priority register | Depends on `wb_abs_reg_q` and `st_next_abs_reg_q` being registered; adding `vd` in front of either compare adds one or two levels. Never use the writeback byte-enable decode. Fallback: register `!pending_next` before the request, one cycle per dependent pair |
| `fwd_ready_q` | in parallel with the arbiter's priority register | Adds nothing to the request path |
| Acceptance exemption and the record's segments | into the registered `cmd_clear_q` | Four more segment comparators read `vmem_head_q.seg0` and `.seg1` (8 to 12 comparators on those 68 bits). The exemption reads `cmd_fwd_q`, a registered copy of the presented command's kind and retired-span flag taken while the same command was presented the cycle before, so it adds no load on `vmem_head_q.is_store` or `.free_vmt`; a new command is checked without the exemption for its first cycle |
| Unit-empty test with the record | stays one LUT | `rec_busy_q`, one flop equal to `rec_valid_q \|\| rec_done_q`; feeds `o_ready`, `vmu_accept` and the `vmem_head_q` clock enables, and `o_ready` stays shallower than `vmu_cmd_valid` |
| Move into the record: `capture_last` (a 9-bit compare and the beat compare) and the record-free test into about 80 flops (record fields, owner codes) | 4 to 5 | Deferred moves use registered state only |
| Record in `o_idle`, `o_idle_next`, `o_store_busy` | +1 input | From the record's valid and done flops |
| Record completion | 1 | Serialized behind context completion inside the VMU; the VMT interface is unchanged |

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
output is identical to today's, which the vector-idle miter in section 2
proves.

- CoreMark and `csr_test` are built without the vector extension. Their cycle
  counts must stay exact in BRAM and DDR, default and vector-enabled, at all
  three widths, with identical program hashes.
- The paired suite's scalar halves run with the vector unit idle; every scalar
  count must stay exact.
- With vector traffic, scalar timing may change only through existing
  vector-to-scalar interactions: VMT range holds, fence and trap drains, the
  shared line client and the walk guard on `o_store_busy`. The record keeps
  each of them live until the store's last acknowledgement, as the store's
  context does today. Where a scalar count in a mixed program changes, find
  the first divergent scalar request with an isolated replay before accepting
  it.

## Reproducing the measurements

The traces use the benchmark's per-window recorder on this revision. Vector
windows are marked `2 × ID + 1`; the IDs are 15 (`memcpy_256`), 16
(`memset_256`), 17 (`memmove_256`), 27 (`memcpy_8`), 41
(`memcpy_m8_word_256`) and 42 (`memcpy_m1_word_256`):

```bash
FROST_VEC_PERF_TRACE=$PWD/trace_v128.csv \
FROST_VEC_PERF_TRACE_MARKERS=31,33,35,55,83,85 \
    ./scripts/frost.py cocotb vec_perf_bench_v128
```

and the same with `vec_perf_bench_v512`. The traced runs reproduce the
untraced cycle counts exactly. Acceptance is the edge on which `vmu_state`
leaves `VMU_IDLE`; a request is accepted on the edge after a row with both
`lc_req` and `lc_ready`; a response is captured on the edge after a row with
`lc_resp`.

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
            q = max(q + 3, need) + 2  # read, capture, queue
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
