# Vector load-to-store forwarding

Let a retired vector store start in the memory unit's second context while
the load that writes its source registers is still in flight, and gather each
source register on the cycle after that load's last write to it lands. A
unit-stride copy then overlaps the store's acceptance and sector setup with
the load's cache latency instead of starting them after the load completes.
This note specifies the rule, its proof obligations, its interaction with
faster sector production, the expected cycles of the copy and memset pairs,
the timing risk at the target clock and the scalar exactness requirement. It
changes no RTL.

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
sectors; the second load sector writes at `a+30`, the store needs two
five-cycle sector gathers, and a pair takes 44 cycles (**M**). Store
descriptors reach the VMU 3 to 12 cycles after their load is accepted (**M**),
well before the load's data.

Every m1 call is a fixed part plus its pairs: `F + sum of the first n-1 pair
periods + X`, where `X` is the last pair's offset from load acceptance to
store request. `F = 78` cycles: 53 from the start of the window to the first
load acceptance, the last store's 29-cycle acknowledgement and 12 cycles of
fence and counter read, less the 16 marker cycles the benchmark excludes
(**D**). The formula reproduces all three measurements (**D**):

| VLEN | Calculation | Cycles | Measured |
|---:|---|---:|---:|
| 128 | 78 + 33 + 7×38 + 7×34 + 38 | 653 | 654 |
| 256 | 78 + 7×34 + 34 | 350 | 350 |
| 512 | 78 + 3×44 + 44 | 254 | 254 |

The scalar copy takes 217 cycles. A single-register vector copy would need
(217 - 78) / 16 = 8.7 cycles per pair at VLEN 128 and 17.4 at VLEN 256 to beat
it, against a load latency of 25 cycles from acceptance to VRF write. No change
that keeps one load in flight per register group can close those two widths;
see [What stays out of scope](#what-stays-out-of-scope).

## 1. The forwarding rule

### Eligibility

A store may enter the free context while a load is live in the other context
and its source group meets that load's destination group when all of these
hold:

- Both are retired ordinary spans (`i_free_vmt_on_done`): unmasked unit-stride
  accesses to cached memory with nonzero `vl` and zero `vstart`, completed at
  the ROB head.
  Masked, strided, indexed, segment, whole-register, mask and fault-only-first
  forms, element runs and partial launches keep today's rule.
- The store's VMT segments meet no sector of the live load, of another live
  store or of the posted-store record below. The memory write-after-read and
  same-sector store orders stay local to the VMU, as today.
- The issue datapath is idle, the store has been presented for a cycle and the
  registered check is clear, as for any overlapped command.

The vector-unit gate in front of the VMU is unchanged: the descriptor still
waits until the registered reservations of older executing arithmetic,
including every live FP context, no longer meet its group, and for the cycle
after an arithmetic issue. Forwarding relaxes only the VMU's own load-to-store
register conflict.

### When the store may start and what it waits for

The store runs its sector stages (`VMU_SEC_BASE`, `VMU_SEC_MASK`,
`VMU_SEC_ALLOC`) at once. Before each VRF beat it waits until register `r`,
the absolute register that beat reads, has no pending write from a live load.
A write of `r` is pending while any of these holds:

- a valid load identity of a live load context covers `r`
  (`vd + reg_lo <= r <= vd + reg_hi` for that slot);
- the writeback machine is in `WB_BEAT` on `r`;
- the registered VRF write (`xw_en_q`) targets `r`.

The live load has issued all its sectors before the store is accepted (one
issue datapath, instruction order), so no new pending write can appear while
the store waits. The VMU computes the verdict for the register the next beat
will read from next-state values: a slot that frees on this edge and a write
that lands on this edge no longer count. It raises the port-4 read request on
the cycle the verdict predicts clear. The arbiter grants one cycle later, so
the read is issued on the cycle after the load's last write of `r` and returns
the written data (the VRF read is registered). While waiting the store does not
request port 4, so head-service and off-head reads keep their access.

Reading through the VRF rather than from the response buffers keeps the
store's byte routing unchanged and makes every byte correct whatever the two
instructions' `vl`, EEW or alignment: bytes the load does not write (tail,
prestart, a wider store group) come from older writers, which the
reservations and the load-ordering rule have already completed.

The store keeps reporting its group in `o_store_mask` from acceptance until
capture, and the load keeps its group in `o_load_mask` until completion. The
vector unit's hazard checks therefore keep blocking younger arithmetic that
writes the store's sources or reads the load's destination.

Register granularity is the first step. At VLEN 512 an m1 register spans two
sectors, so the store's first sector waits for the load's second sector. A
byte-range variant compares the store beat's VRF byte range with each load
slot's range instead and lets the first store sector go after the first load
sector; it is worth 4 more cycles per pair at VLEN 512 only (section 4).

### The posted-store record

A posted store holds a context until its last acknowledgement, 27 to 29 cycles
after its last request (**M**). With forwarding, the next pair's store wants
the context about 4 cycles after the next load is accepted, while the previous
store still waits for its acknowledgement. With two contexts alone the next
store waits for that acknowledgement, and the pairs at VLEN 256 alternate 28
and 38 cycles instead of 28 (**D**).

Add one posted-store record: segments, VMT index, the free-VMT flag and a
valid bit. When a store has captured its last byte and the record is free, it
moves into the record, its store identities are re-tagged to the record, and
the context completes without releasing the VMT entry. A captured store that
finds the record busy stays in its context and moves when the record frees.
The record releases the VMT entry on the edge after its last acknowledgement.
`o_store_busy`, `o_idle`, `o_idle_next` and the segment check of every later
command include the record. A record release and a context completion on the
same edge are serialized inside the VMU: the context goes first, the record a
cycle later, so the VMT keeps its two release sources.

### Masks, tails and prestart

Masked spans never take this path. For unmasked spans with short `vl`, the
load writes only active bytes and leaves tail bytes undisturbed; the store
gathers its active bytes after every pending load write to the register, so
any byte it reads that the load did not write is the value an older writer
left. Zero `vstart` is part of eligibility; a prestart span uses today's rule.

### Faults and fault-only-first

Retired spans have completed translation, PMA and fault checks at the head, so
neither command can take an architectural fault in the VMU. A response error
still raises the sticky hart fatal error: the issue machine enters
`VMU_FATAL` on that edge, the waiting store never completes its gather and no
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
as RVWMO requires for a data dependence. Same-sector order against older
stores, against the record and against older live loads is unchanged, so the
coherence home sees the same per-sector request order as today. Another agent's
probe or write to the source can land between the load's response and the
store's request, as it can today between the load and a later store.

An optional second step lets a store to the same sector as the record start
once the record's requests have all been accepted by the line client, relying
on the home applying same-sector writes in acceptance order. It saves 10
cycles on every second pair at VLEN 128 only (section 4) and needs that home
ordering proved first (section 2), so it is not part of the first change.

## 2. Proof obligations

Extend `vec_vmu_ctx` (two contexts, three commands in program order, VLEN
128) with the posted record and a forwarded store, and add a VLEN 512 task so
one register spans two sectors. Its route mode gains a one-byte VRF model: the
harness remembers the last write to a watched VRF byte and returns it on reads
of that register, with all other read data free. Responses stay arbitrary in
order and timing; safety assumes no fairness.

| Property | Target | Covers | Planted bug and the property that must catch it |
|---|---|---|---|
| `p_gather_after_pending_write`: no VRF read of `r` by a store while an older live load has a pending write to `r` (replaces `p_gather_after_older_load`) | `vec_vmu_ctx` | store waits at least one cycle beside its load; read on the cycle after the last write; second load sector answered first | ignore the registered-write term, so the read lands a cycle early; check only the first load slot; compare `reg_lo`/`reg_hi` without adding `vd` |
| `p_fwd_route_data`: a watched destination byte of a store request equals the byte the load's response carried for the watched source byte | `vec_vmu_ctx` route mode, VLEN 128 and 512 | store accepted before the load's response and the byte delivered end to end | take store bytes from the response buffer before `buf_ready` |
| `p_store_after_dependent_response`: a store request carrying bytes of `r` follows the response of every older load sector covering `r` | `vec_vmu_ctx` | a store request one edge after the last load response's write | count an identity as pending only once its response has arrived, so the store reads the register's older value |
| `p_owner_conservation`: every valid identity belongs to exactly one live context or the record, and `p_two_contexts` becomes two contexts plus the record; `p_posted_vmt`: the record frees its VMT index only on the edge after its last acknowledgement | `vec_vmu_ctx` | store moves into the record and a new command takes its context; record, live load and forwarded store all live; record release and context completion on one edge | release the VMT on the record's first acknowledgement; leave identities tagged to the context after the move |
| `p_store_busy`, `p_idle_empty` and `p_serial_alone` extended to the record | `vec_vmu_ctx` | serial command waiting only for the record | drop the record from `o_store_busy`; drop it from the unit-empty test |
| `p_after_older_store` extended to the record; `p_store_after_older_load` retained | `vec_vmu_ctx` | forwarded store waiting for a same-sector record | omit the record's segments from the acceptance check |
| `p_write_after_older_gather` retained: a later load's write of `r` never precedes an older store's capture of `r` | `vec_vmu_ctx` | next load accepted on the edge after the capture | accept the next load when the older load completes instead of after the capture |
| FP reservation rule: `p_reservations_disjoint`, `p_no_vmu_load_write_fp_rw` and `p_no_vmu_store_read_fp_wr` keep holding when the VMU accepts a store beside a live load; the `vec_unit` assertion that arithmetic reservations never meet `vmu_load_mask` or `vmu_store_mask` keeps holding | `vec_fp_mem_overlap` queue mode with the production VMU | forwarded store waiting while an FP context is live | grant the exemption by removing the store's group from `o_load_mask`, so an FP reader of the load's destination issues early |
| Response error: no store request and no completed gather after an error | `vec_vmu`, `vec_vmu_ctx` | error on the load sector a forwarded store waits for | let the gather finish in `VMU_FATAL` |
| Vector-idle inertness: with no command presented, every VMU output equals the unit without forwarding | miter of the two `vec_vmu` builds | none | reset the record's valid bit to 1 |

Same-sector pipelining, if pursued later, first needs a proof over
`coherence_dma_ingress` and the home that two writes from the hart line
client to one sector are applied in acceptance order under probes, retries
and evictions; its planted bug swaps two same-sector writes.

Put the mutations in `tests/test_vec_vmu_fwd_mutations.py`, each naming the
assertion that must fail with a counterexample; a timeout, a syntax error or a
vacuous pass does not count. Rerun `vec_vmu`, `vec_vmu_ctx`,
`vec_scalar_boundary`, `vec_vrf_read_arbiter`, `vec_unit_prepare` (including
the admission tasks) and `vec_fp_mem_overlap`, and the
`vec_vmu`, `vec_unit_memorder`, `vec_unit_offhead` and `vec_head_controls`
benches at all widths. Add VMU bench cases for a copy loop under arbitrary
response delay and order, a second load sector answered first, same-sector
stores at VLEN 128 and a record that is busy when a store captures. Run the
vector memory programs in both memory tiers, vector TestRIG with nonzero
trace counts and the paired performance gate.

## 3. Interaction with faster sector production

Faster sector production (section 1 of the study at this revision, rank 2 in
its earlier ranking) pipelines the sector stages to one load sector per cycle
and one single-word store sector per two cycles. The two changes remove
different waits:

- Forwarding removes the load-to-store latency wait. It helps every pair whose
  store reads the preceding load's registers, including one-sector m1
  commands at VLEN 128 and 256, where faster production has nothing to
  shorten.
- Faster production shortens multi-sector commands: m8 copies, memset and m1
  at VLEN 512. Without forwarding the store starts after the load completes,
  so its whole production time is exposed. With forwarding part of it hides
  behind the load's latency, and what remains is set by the store's own rate:
  a sector every 5 or 7 cycles, while the home answers load sectors every 4 to
  5 cycles.

Their savings overlap in m8 copies. At VLEN 128 `memcpy_256` saves 42 cycles
with forwarding alone, about 24 with faster production alone (12 per
128-byte store) and about 58 with both (**E**, section 4). In the m1 copy at
VLEN 512 they add: 40 with byte-range forwarding, 12 with faster production,
52 with both.

Forwarding should come first. It reaches the listed m1 copies at every width,
it is local to the acceptance check, one wait condition and the record, and
its proofs extend the existing `vec_vmu_ctx` model. Faster production
restructures the issue pipeline and needs new stability proofs.

Neither makes the other cheaper to build. Faster production already has to
freeze an occupied stage under backpressure, and the forwarding wait becomes
one more freeze condition on its gather stage, so building it after
forwarding needs no separate mechanism; the order only decides which change
carries that condition. The record frees contexts for any later overlap,
including the line transfers of the study's section 2.

## 4. Expected cycles

Assumptions behind every **E** number below:

1. Service latencies as traced: load request to response 17 to 22 cycles, with
   the home answering a stream of load sectors every 4 to 5 cycles; store
   request to acknowledgement 27 to 29 cycles.
2. Store descriptors arrive 3 to 15 cycles after their load is accepted (as
   traced), so arrival never delays a forwarded store.
3. Next-state verdict and early read request: a store reads `r` on the cycle
   after the load's last write of `r`. A fully registered verdict instead adds
   two cycles per dependent pair.
4. One posted-store record, register-granularity waits, same-sector store order
   kept, unless a row says otherwise.
5. The fixed part of each call (startup, final acknowledgement, fence and
   counter read) is unchanged.

### m1 copy (`memcpy_m1_word_256`)

With forwarding the store reads `v0` at `t_w`, captures at `t_w+1`, queues
its sector at `t_w+2` and has its request accepted at `t_w+3`. The load
completes at `t_w+1`, the registered check clears at `t_w+2` and the next
load is accepted at `t_w+3`. An independent pair therefore takes
`25 + 3 = 28` cycles instead of `25 + 9 = 34` (**D**).

- VLEN 256: every pair is independent: `78 + 7×28 + 28 = 302` (**E**).
- VLEN 128: a pair whose store opens a new sector takes 28 cycles (27 for the
  first pair, whose load was answered a cycle sooner). A pair whose store
  shares the previous store's sector still waits for that store's
  acknowledgement: the previous request is accepted on the edge `a` that
  accepts this pair's load, it is acknowledged at `a+29`, and the pair takes 38
  cycles as today: `78 + 27 + 7×38 + 7×28 + 38 = 605` (**E**). With
  same-sector pipelining every pair takes 28: `78 + 27 + 14×28 + 28 = 525`
  (**E**).
- VLEN 512, register granularity: the store reads `v0` after the second load
  sector's write at `a+30`, queues its two sectors at `a+32` and `a+37`, and
  the next load is accepted at `a+38`: `78 + 3×38 + 38 = 230` (**E**). With
  byte-range waits the first store sector goes after the first load sector:
  34 cycles per pair, `78 + 4×34 = 214` (**E**). Faster production then saves
  the 3 cycles between the store's two sectors; the home still answers the two
  load sectors 4 cycles apart, so a pair takes about 31: `78 + 4×31 = 202`
  (**E**).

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
| Second load registers written | 154 to 169 | 133 to 149 |
| Second store's last request accepted | 201 | 159 |
| Last acknowledgement | 228 | 186 |

The first store now waits at most for the load's writes and then produces a
sector every 7 cycles; the second load's fourth sector still waits three
cycles for the slot of the first store's second sector. The saving is 42 cycles (**E**): `memcpy_256` 227 → 185,
`memcpy_m8_word_256` 212 → 170, `memmove_256` 233 → 191. With faster
production as well, the store is bound by the load's writes instead of its
own 7-cycle rate, and `memcpy_256` reaches about 169 (**E**).

VLEN 256 and 512, one command of eight sectors (**M** at VLEN 512; VLEN 256
measures the same 184/175/187 and has the same one-word sectors): the load
issues six sectors, waits for slots, and queues its last sector at 86; it
completes at 114; the store is accepted at 116 and queues a sector every 5
cycles; its last request is accepted at 158 and acknowledged at 185. With
forwarding the store is accepted at 87, finds each register already written,
waits two cycles for the slot its own first sector holds until acknowledged,
and has its last request accepted at 130 (**D**). The saving is 28 cycles
(**E**): `memcpy_256` 184 → 156, `memcpy_m8_word_256` 175 → 147,
`memmove_256` 187 → 159. With faster production the store follows the load's
sector stream, but its seventh and eighth sectors still wait for the
acknowledgements of its first two (six identities, 27-cycle acknowledgements):
last request at about 123, about 149 for `memcpy_256` (**E**).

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
| `memcpy_m1_word_256` | 128 | 217 | 654 | 605 | 605 |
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

Of today's listed copy, memset and string pairs, these would leave
`known_slower.json` once measured (an exception is removed only on a measured
strict win):

- Forwarding alone: `memcpy_256` at VLEN 128 (about 185 against 191).
- With byte-range waits: `memcpy_m1_word_256` at VLEN 512 (about 214 against
  217; the 3-cycle margin is inside the estimate's error).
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
kind into the acceptance state.

New paths and their depth (**D**, six-input LUT levels):

| Path | Depth | Containment |
|---|---:|---|
| Per-slot cover bits: slot absolute register range against the next beat's register | 2 | Store each slot's absolute range at allocation from the registered preparation fields; register the cover bits |
| Read request: cover bits, next-state slot validity and the writeback term into the port-4 arbiter's priority register | 3 to 4, plus 1 in the arbiter | Use `wb_state_q == WB_BEAT` and the beat's register, never the byte-enable decode on the tightest VMU path; fall back to a registered verdict (two cycles per dependent pair) if the path misses |
| Acceptance exemption and the record's segments in the conflict check | as today, into `cmd_clear_q` | The check is already registered; the record adds two segment comparators in parallel |
| Move into the record, identity re-tagging | 2 | Registered transfer on the capture edge |
| Record in `o_idle`, `o_idle_next`, `o_store_busy` | +1 input | Driven from the record's valid flop |
| Record release | 1 | Serialized behind context completion inside the VMU; the VMT interface is unchanged |

To keep the vector unit's count flat:

- Forward through the VRF. A response-buffer or writeback-beat bypass into
  `st_sec_data_q` would widen the 158-endpoint gather path.
- Take no new input from the descriptor registers. Eligibility uses the
  existing retired-span bit, so the admission build's fan-out on
  `vmem_head_q` and `vmem_tail_q` does not grow.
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

- CoreMark and `csr_test` contain no vector memory instructions. Their cycle
  counts must stay exact in BRAM and DDR, default and vector-enabled, at all
  three widths, with identical program hashes.
- The paired suite's scalar halves run with the vector unit idle; every scalar
  count must stay exact.
- With vector traffic, scalar timing may change only through existing
  vector-to-scalar interactions: VMT range holds, fence and trap drains, the
  shared line client and the walk guard on `o_store_busy`. The record keeps
  each of them live until the store's last acknowledgement, as the store's
  context does today.
  Where a scalar count in a mixed program changes, find the first divergent
  scalar request with an isolated replay before accepting it.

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
