# Vector memory path: next designs

Pipeline sector production in `vec_vmu`, then add paired 64-byte transfers
within one authorized command. Follow with full-line store allocation and a
conservative read-only L1D probe filter. Vector-read prefetch training is a
separate improvement for cold streams. These designs preserve scalar request
schedules and the vector performance gate at VLEN 128, 256 and 512.

This study is scoped to `origin/main` at
`6d8b088c5ffbc43fd0db256f3288e5bef6649828`. The concurrent-context,
head-preparation, translation-reuse, admission-overlap and checked-sector
coalescing changes described below are **unmerged prerequisites**, not features
of that revision. The proposed order assumes they are integrated and measured
first. This document changes no RTL and adds no new cycle figures (the
implemented section-1 outcome noted below summarizes
[load-to-store forwarding](vector_load_store_forwarding.md), section 4).

## Current implementation and prerequisites

The current cached path is:

```text
ROB head / vec_head_mmu -> descriptor handoff -> vec_vmu
    -> hart line client / coherence_dma_ingress -> coherence home / L2
    -> tagged sector response -> VRF write or store acknowledgement
```

The [CPU implementation](../hw/rtl/cpu_and_mem/cpu/README.md) and
[cache protocol](../hw/rtl/lib/cache/README.md) describe the architectural
ordering and coherence rules. In the pinned revision:

- `vec_head_mmu` waits for the vector backend before admitting an ordinary
  memory span. It computes its active bounds, translates its pages, publishes
  its VMT range, and completes it at the ROB head before the normal cached
  transfer. Element runs retain their precise fault and interrupt boundaries.
- `vec_unit` has one descriptor handoff latch. It survives younger flushes.
  The register-group mask is computed at VMU launch from the descriptor's
  bounds; the active-element mask is already part of the descriptor.
- `vec_vmu` accepts one command context while idle, with one request-payload
  register, `req_data_q`. It can issue up to six sectors from that command
  without waiting for each response. Multiple outstanding sectors do not
  imply multiple command contexts or a request-payload FIFO.
- Sector production passes through `VMU_SEC_BASE`, `VMU_SEC_MASK`,
  `VMU_SEC_ALLOC` and `VMU_ISSUE`. Stores also gather VRF words through
  `VMU_ST_ADDR` and `VMU_ST_CAP`. Production of the next sector starts after
  the current request is accepted. The circular allocator waits for its
  selected slot even if another slot is free.
- Strided and fault-only-first loads use element descriptors, waiting for
  completion before advancing. There is no checked-sector grouping or local
  translation-reuse table in this revision.

The L1D and VMU transfer 32-byte sectors; the normal L2 line is 64 bytes.
The hart line client uses DMARead/DMAWrite semantics under the hart's own
source and class 3. VMU IDs 2..7 and misaligned-access IDs 0..1 share its eight
ingress slots in the vector configuration. This client is distinct from the
external DMA source. G carries the home's grant/data, C completes the client's
use of it, and U releases the home transaction. Reads respond after G; writes
respond after U. An ingress identity remains occupied through the later of
its response and U.

Integrate the following prerequisite changes with their verification before
using them as the baseline for the designs in this study:

| Prerequisite | Behavior required at integration |
|---|---|
| Concurrent VMU contexts and request queue | Two independent command contexts and a two-entry payload queue share the existing six sector identities. Carry the register-group mask in the descriptor. Release a store's source-register reservation after final capture, while retaining its VMT ownership through acknowledgement. |
| Head preparation and translation reuse | Prepare an authorized head span while older vector work drains, with arithmetic read/write reservations, cancellation and stale-walk-response checks. Retain the older committed-store guard before walks and the translation-reuse invalidation rules. |
| Admission overlap | The unmerged implementation already provides two retired descriptor entries, reserves credit before arming the head, retains retired descriptors across younger flushes, and keeps a private preparation record. Ordinary unmasked, zero-`vstart` spans derive bounds directly from `vl` and EEW. A descriptor selection change invalidates the cached conflict verdict. Treat this as prerequisite integration, with no assumed cycle saving. |
| Checked-sector coalescing | The unmerged implementation groups aligned stride-8 word loads and fault-only-first loads within one checked 32-byte cached sector per command. It waits for the group's writes before starting the next sector. Cross-sector overlap remains open. |

These changes have different ownership and completion rules from the current
single-context implementation. Their integration must retain the head's
architectural authorization, precise partial faults, uncached/device ordering,
and VMT holds. None permits data access from speculative preparation.

## Measurements needed before implementation

Use the tracked [paired benchmark contract](../sw/apps/vec_perf_bench/README.md)
and [workload source](../sw/apps/vec_perf_bench/workloads.c). The suite contains
53 workloads at each width, or 159 comparisons. At the pinned main revision,
[known_slower.json](../sw/apps/vec_perf_bench/known_slower.json) contains
114 exceptions: 42, 37 and 35 at VLEN 128, 256 and 512. Read that list again on
the integrated baseline; these counts are not an allowance to restore removed
exceptions. The archived
[baseline.json](../sw/apps/vec_perf_bench/baseline.json) records the initial
ratchet measurements, not current post-integration performance.

Each paired measurement warms both implementations, uses the same compiled
measurement function, and charges a final `fence rw,rw`. Setup and drain are
part of the complete call. A warm, cache-resident pair does not measure cold
memory bandwidth. Preserve its scalar algorithm, inputs and integer-count
comparison. Remove an exception only on a measured strict win; add none for
these optimizations.

After the prerequisites land, collect fresh paired results and profiles at all
widths, including any integrated FP changes. Measure head admission,
descriptor wait reasons, translation waits, sector-production stalls, accepted
requests, responses, VRF writes, context occupancy and final drain. Distinguish
L1D presence/dirty probes, home hits/misses, and G from U. Overlapping state
occupancies are not disjoint latency buckets.

Add controlled warm and cold copy streams at multiple lengths. For copied
bytes `N`, report cycles per 16 copied bytes, meaning one load plus one store,
alongside setup and final drain. A two-size slope is
`(C(N2) - C(N1)) / ((N2 - N1) / 16)`; it applies only to the measured cache,
alignment, dependency and page conditions. Attribute a gain only to exposed
stalls that the new design removes. There is no admission-saving budget or
combined throughput projection in this study: queue depth alone does not
establish either, and line pairing can subsume sector-pipeline savings.

## 1. Feed the existing outstanding sector slots faster

Pipeline unit-stride sector address, mask and allocation stages so the next
sector is prepared while the current one allocates or gathers. An initial
target is one load sector per cycle and one single-word store sector per two
cycles, conditional on free IDs and downstream acceptance. A full sector
assembled from two 128-bit VRF words still needs four gather cycles with the
existing read/capture protocol. Unaligned sectors may need more words.
Preserve first-request latency and the single-sector bypass. Backpressure
freezes each occupied stage's context, ID, address, mask and payload.

Retain the prerequisite's six IDs and two-entry request queue initially.
Replace the circular allocator with a registered free-ID queue only if
measurements show that it strands free slots under reordered responses.
An ID's return to the VMU allocator does not imply that ingress has seen U;
a new offer must still honor line-client ready. Neither a pipeline credit nor
a response may overwrite a held request. Command completion waits for every
request, response and registered VRF write, including the final store
acknowledgement.

For full aligned m1 commands with EEW equal to SEW, only VLEN 512 spans two
sectors; VLEN 128 and 256 have no later sector interval to shorten. Larger
LMULs and misalignment expose more intervals. Any saved production cycles can
remain hidden behind
home service or writeback, so this is a producer-rate target, not an
end-to-end copy-cycle estimate. Widen the identity space only after counters
show that six occupied IDs, rather than production or service, are limiting.

With load-to-store forwarding in place, a row model of the unit and the home
calibrated on traces ([load-to-store forwarding](vector_load_store_forwarding.md),
section 3) finds the saving hidden almost everywhere: the home serves the
hart line client one sector transaction at a time, reads 4 to 5 cycles apart
and writes 5 apart, and today's issue rate already matches that except for
the two-word store sectors at VLEN 128. It estimates 12 to 15 cycles on the
VLEN 128 copies and memset and nothing at VLEN 256 and 512, including the
m1/512 copy. Combining pipelined sector production with streaming store gather
(back-to-back VRF reads across multi-word sectors at VLEN 128, and two cycles
of three for one-word sectors at VLEN 256 and 512) shortens `memset_256` and
the m8 copies at VLEN 128 under the warmed benchmark, removing `memset_256` at
VLEN 128 from `known_slower.json` ([load-to-store forwarding](vector_load_store_forwarding.md), section 4).

**Implementation cost:** pipeline metadata and optional free-ID bookkeeping;
a deeper payload FIFO adds 256 data bits plus mask/address/control per entry.
Preserve the six-by-256 response storage and two-by-256 prerequisite payload
storage as memories. Register store byte selection and owned payload stages.
Keep cache response, allocation and VRF arbitration out of one combinational
ready chain.

**Verification:** extend `vec_vmu` and the prerequisite `vec_vmu_ctx` checks
for conservation, stability, watched-byte routing and completion, plus the
eight-slot `coherence_dma_ingress` tasks. Cover all six IDs live, arbitrary
response permutations, delayed U, a full FIFO, both contexts completing
together, empty masked sectors and sectors crossing VRF words. Retain the
VMU and composed memory-order benches at all widths. Mutations must expose
premature reuse, stalled-payload overwrite and completion before the final
registered write.

## 2. Transfer a complete 64-byte line within one command

Add a vector line adapter for aligned, fully active cached normal-memory
spans. It combines two sectors of the same authorized command, with all
relevant translation and PMA checks complete, using one home tag decision
and one line service. Qualify m1/m2 first; extend to m4/m8 once routing checks
cover register transitions. Masks, tails, partial first/last lines, element
runs and fault-only-first operations retain the sector path. Retaining read
data for another instruction would require a separate coherent-cache design.

Use a line header and two tagged 256-bit beats. Reserve both VMU sector slots
before offering the header. Map the parent identity and beat number back to
those slots. The home admits the line only when both sectors' predecessors
permit it and all beat/return credits are reserved; it must not hold one
sector while waiting to acquire the other. Probe in a fixed order, capture
one 64-byte image, and return two read beats. Release image credit only on
acceptance of the final beat. Send one C after both beats and retain the
parent identity until U. Stores capture both beats before publishing the
line request and acknowledge after the complete update.

This requires a protocol extension in `coherence_pkg` and the message types,
line-client adaptation, and changes to home engine/completion ownership.
The current 256-bit D/G payload and `size=5` ingress cannot transfer a full
64-byte line merely by changing the VMU loop. Coherence still checks both
sectors. Pairing by itself does not eliminate probes or the old-data fill
on a store miss. Existing scalar endpoints and sector operations retain
their request and response schedules.

For fully active unit-stride commands with EEW equal to SEW and a start
aligned to 64 bytes:

| Command coverage | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| m1 bytes | 16 | 32 | 64 |
| m1 sectors / complete lines | 1 / 0 | 1 / 0 | 2 / 1 |
| m2 bytes | 32 | 64 | 128 |
| m2 sectors / complete lines | 1 / 0 | 2 / 1 | 4 / 2 |

Active VL, EEW, masks and address alignment determine actual eligibility.
Three paired lines occupy all six VMU slots, making line-credit progress and
deadlock checks necessary even without increasing the identity count.

**Implementation cost:** one or two 64-byte assembly records per direction,
beat-valid bits and parent/child tags; reuse response storage where possible.
Affected blocks include VMU byte routing, hart ingress, home predecessor
comparisons, image selection and G/C/U arbitration. Register the vector
adapter and retain the scalar bypass. Measure whether reduced service work
exceeds the added transport cost before enabling it.

**Verification:** add a two-beat adapter proof and extend `coherence_home`,
`coherence_home_engine`, `coherence_home_completions`, `coherence_dma_ingress`,
`coherence_snapshot`, `coherence_read_payload` and `vec_vmu_ctx`. Check one
response per child, lower/upper byte routing, ownership of both sectors, and
C/U and identity lifetime. Compose with scalar traffic to either half, dirty
L1D sectors, evictions, CMOs, DMA, fatal/reset and stalled second beats.
Require covers through completion. Mutations swap halves, send C early,
omit one sector's predecessor, or free the parent after its first beat.

## 3. Allocate a full vector store without fetching old data

Extend the complete-line write with a no-read allocation case. A miss may
install the captured 64 bytes directly as dirty only when this one retired
command supplies every byte. Retain victim write-back, coherence
invalidations, scalar observation/replay, and acknowledgement after
installation. An all-ones 32-byte mask is insufficient: L2 validity covers
the whole line and the other sector's bytes must survive. `non_alloc`
restricts replacement placement; it does not suppress fills. `GetMZero`
provides a precedent for whole-line ownership and no-read allocation, but
arbitrary vector data needs its own payload contract.

Dirty private copies must be recalled and ordered before the overwrite;
a late PutM must not restore old bytes. Partial masks, short VL, unaligned
edges and page-boundary fallback retain read/merge behavior. Assembly across
instructions is deferred: the prerequisite's two contexts cannot retain four
waiting m1/128 stores, and waiting for another store can block a fence or
the load that supplies its data.

The allocation-policy benefit is zero for a warm destination. For an eligible
cold destination, if `R` is its exposed fill cost after overlap, eliminating
one read per 64-byte line saves `R/4` cycles per 16 copied bytes. Measure `R`;
the configured memory latency is not necessarily exposed. Require event
counts showing no destination read and the correct final line through dirty
eviction. Source misses and victim write-backs remain separate costs.

**Implementation cost:** a full-coverage bit, allocation class and ownership
states, reusing assembled payloads. Changes affect home fill allocation,
victim handling, array update and completion. Register full-mask decisions
before wide memory enables.

**Verification:** extend `coherence_home`, `coherence_home_array`,
`coherence_store_home`, `coherence_store_boundary` and the new line proof with
a watched byte. Cover resident/missing destinations, clean/dirty victims,
dirty copies of either sector, overlapping scalar/vector stores, byte-mask
holes, page ends and failed victim write-backs. The two full-line L1D
schedules listed as open in the roadmap remain requirements when reusing
those paths; existing bounded checks do not establish them. Mutations ignore
one byte of coverage, allocate 64 bytes from 32, accept a stale put, or
acknowledge before installation. Compare transaction counters with the
optimization disabled as well as checking values.

## 4. Filter read probes only on a proved absence

A vector read currently causes `ProbeSnapshot`; a write causes
`ProbeInvalidate`. Scalar initialization and checks can leave a warm
benchmark's lines in L1D. Assign no warm-pair gain until traces establish
useful negative lookups and exposed probe cost.

Maintain a conservative shadow of L1D residency and every transient that can
still supply dirty data. Add presence before a fill/grant makes a copy
visible; retain it through eviction/write-back acknowledgement, probe
absorption and maintenance. Look up beside the vector home tag decision,
qualify by source/class/ID, and skip a read probe only when the registered
negative remains current under the home's sector ownership. Racing
grants/puts, uncertain updates, reset/rebuild and overflow force a probe.
A false positive costs performance; a false negative loses data.

Start with an exact shadow as the correctness reference. Size it for the
configured sectors, ways, tags and pending grants/write-backs. A hashed filter
needs conservative collision/deletion rules and measured negative rates.
Losing an update invalidates confidence; scalar fills must not stall merely
to keep the shadow current.

A write filter is a later extension. L1D absence alone says nothing about
L0 entries, pending loads, returned-but-unretired observations, LR/SC or
AMOs. Retain `lq_coherence_port` admit/invalidate/release, launch holds and
replay marking when skipping a cache-array lookup. A read-filter proof does
not authorize bypassing write-side scalar coherence work.

**Implementation cost:** shadow storage, an update collision path, pending
owner comparisons and registered home probe selection. Affected blocks
include `coherence_l1d`, `coherent_hart_cache` and `coherence_home_engine`.
Keep updates passive and qualify only vector IDs. Preserve IF, PTW,
misaligned-access and external-DMA schedules.

**Verification:** prove inclusion over the production L1D and transients,
then compare a filtered reader with an always-probed reader for a watched
byte. Extend `coherence_snapshot`, `coherence_observation`, `coherence_l1d`,
`coherence_store_boundary` and load-queue probe-launch checks. Exercise
crossing fills/evictions/probes, delayed dirty puts, reset and maintenance.
For a later write filter, add L0-only and returned-unretired observations.
Mutations lose a fill update, clear presence before eviction completes,
use a stale negative on a racing grant, or skip scalar invalidation.

## 5. Train prefetching on vector reads

`coherence_prefetch_agent` currently trains data streams on hart GetS/GetM
and instruction streams on ReadOnceIF. Vector DMARead does not train it.
Observe accepted cached vector reads under the hart's source, class 3,
IDs 2..7. Deduplicate sectors of one 64-byte line and train a separate small
vector stream table. Preserve scalar table contents, predictions and
arbitration when vector work is absent. Retain the 4 KiB prediction boundary,
demand priority, fill credits and external-DMA pause behavior. Exclude stores,
uncached accesses, faults, speculative preparation and misaligned accesses.

Expect no gain on the warm paired suite. For cold sequential lines, the
possible saving is the avoided exposed source-fill cost; pollution and shared
fill pressure can make performance worse. Measure useful, late and unused
fills on working sets larger than L2 before enabling training.

**Implementation cost:** a separate stream detector, line deduplication and
prefetch arbitration. Shared credits and fairness need checking even when the
table is small.

**Verification:** extend `coherence_prefetch_agent`,
`coherence_prefetch_pause` and the stream-prefetcher checks. Mutations train
the wrong source, train before D acceptance, cross a page, or take the last
credit needed by demand traffic.

## Workloads and implementation order

| Design | Paired workloads and limits |
|---|---|
| Faster sector issue | `memcpy_256`, `memmove_256`, `memcpy_m8_word_256`, `memset_256` and multi-sector dot/elementwise commands; with forwarding, the home's service hides the saving except at VLEN 128 (section 1). Aligned m1/128 and m1/256 commands have one sector. `stride2_i32_n64` uses element descriptors on the pinned baseline; the prerequisite coalesces aligned stride-8 word loads within a sector, leaving cross-sector overlap open. |
| Line transfers | Full m1/512 portions of `memcpy_m1_word_256`, dots, axpy, GEMV, softmax and layer normalization; m8 memory routines follow the larger-LMUL extension. `gemm_f32_8x8x8` uses eight FP32 columns, only 32 bytes even at VLEN 512. Half-precision and widening dots need their actual VL/EEW counts. |
| No-read allocation | Cold variants of eligible copies, `add_i32_n64`, `saxpy_f32_n64`, `axpy_f64_n64` and output passes of `softmax_poly6_f32_n64` and `layernorm_f32_n64`. A read-before-write destination may already be resident. Read-only dots have no destination-fill saving. |
| Probe filter / prefetch | Eligible vector reads in those kernels, plus `memcmp_equal_256`, `memcmp_last_256`, `strlen_255`, `strchr_miss_255`, `strchr_last_255` and `strcpy_255`. Fault-only-first loads are element-serial on the pinned baseline; prerequisite sector coalescing groups aligned loads but still waits at sector boundaries. |

`memcmp_first_256`, `strlen_empty`, `strcpy_empty`, `memcpy_8` and single-block
crypto remain startup/early-exit controls. Ordered reductions and arithmetic
execution have independent costs. Do not scale an entire kernel by a copy
speedup. Larger-LMUL eligibility calculations below do not establish a new
paired workload or a measured result.

First integrate and measure the prerequisites, including FP changes that
affect the same consumers. Then qualify sector production without a
first-sector penalty. Introduce the line adapter, protocol and its consumers
as one usable path with conservative eligibility fallback. Follow with
no-read allocation so eliminated reads can be measured separately. Evaluate
read filtering and prefetch training against probe-absence and cold-stream
evidence; write filtering requires its own scalar-coherence argument.

Each step must pass the paired gate on its own. Register or payload
restructuring must preserve cycles or land with a measured benefit and its
fallback in the same change. Update protocol documentation, code comments,
proof descriptions, registry entries and this study with behavior changes.

## Scalar exactness and verification gates

Keep `VECTOR=0` and vector-idle executions cycle-identical, including cached
loads/stores, L0 fills, early wakeup, forwarding, endpoint arbitration,
translation, IF/PTW traffic and scalar prefetch. Qualify new selection terms
by vector identity and retain the scalar bypass. Compare scalar-facing
request/response/control signals cycle by cycle with vector input absent;
architectural equivalence alone does not establish identical schedules.

With mixed traffic, retain VMT range holds through final response and VRF
write, posted-store holds through acknowledgement, scalar NC/IO ordering,
fence/FENCE.I/SFENCE drains, committed-store-before-walk visibility, LR/SC,
AMOs, partial faults and interrupt/debug boundaries. Source-register release
does not release memory ownership. Retired work survives younger flushes;
errors after retirement retain fatal handling.

Compare CoreMark and `csr_test` in BRAM and DDR, default and vector-enabled
at all widths, with identical program hashes and initialization. Freeze their
exact counts on the integrated main revision, including complete-run cycles
and outputs. Keep every scalar paired-suite count exact. If vector work
changes scalar cache or queue state, locate the first divergent scalar
request with isolated replay and the original image. Do not hide a difference
with averages, exceptions or a changed scalar algorithm.

Existing checks on the pinned revision include `vec_vmu`, `vec_head_mmu`,
`vec_vmt` and `vec_hold_rows` formal targets; the `vec_vmu_v128/v256/v512`,
`vec_head_mmu_v128/v256/v512`, `vec_head_controls_v128/v256/v512` and
`vec_unit_offhead_v128/v256/v512` simulation families; and
[cache probe-launch mutations](../tests/test_probe_launch_mutations.py).
The [formal registry](../tests/test_run_formal.py) and
[simulation registry](../tests/test_run_cocotb.py) define their scope.

The following prerequisite checks are absent from the pinned revision.
Retain them when integrating the corresponding implementations; these names
describe required integration coverage, not available main targets:

| Prerequisite coverage | Required checks at integration |
|---|---|
| Preparation, reuse and run holds | `vec_head_prepare`, `vec_unit_prepare`; `test_vec_head_mmu_run_hold_mutations.py`, `test_vec_head_mmu_lemma_mutations.py`, `test_vec_head_mmu_reuse_mutations.py`, `test_vec_head_prepare_mutations.py` and `test_vec_unit_prepare_mutations.py`. |
| Contexts, completion and VRF arbitration | `vec_vmu_ctx`, `vec_scalar_boundary`, `vec_vrf_read_arbiter`; `test_vec_vmu_mutations.py`, `test_vec_vmt_mutations.py`, `test_vec_vrf_read_arbiter_mutations.py` and `test_vec_scalar_boundary_mutations.py`; composed `vec_unit_memorder_v128/v256/v512` benches. |
| Admission credit and descriptor selection | `vec_unit_admit_formal.sv` with `vec_mem_admit_bindings.ys`, plus `test_vec_mem_admit_mutations.py`. Check reserved credits, publication authorization, generation ownership, selection changes and retired descriptors across flushes. |
| Checked-sector grouping | `vec_sector` and `test_vec_sector_mutations.py`. Retain precise fault-only-first, stride-8 grouping and sector-boundary completion checks. |

Mutation files belong under `tests/`; proof files belong under `formal/`.
Add the mutations listed for each new design. A detected bug requires the
intended named assertion and a counterexample. Syntax errors, timeouts,
missing assertions and vacuous checks do not count. Retain assertion/cover
counts, arbitrary response ordering and arbitrary initial payloads. Extend
bounded checks to reach the new occupancy and completion schedules at all
widths. Safety assumes no response fairness; progress checks state their
fairness requirements separately.

Run short VMU/head/composed benches first, then registered vector memory
families in both memory tiers at all widths, vector TestRIG with nonzero
instruction counts, FP/integer consumers, coherent cluster stress and the
complete paired gate. Add warm/cold streams larger than L1D/L2, set aliasing,
scalar interference, every 32-byte offset, page crossings, short VL, masks,
final fences and delayed/reordered responses. Cold cases report transaction
counts and correctness alongside cycles.

## Reproducible calculations

From the repository root, this calculation reads only the tracked benchmark
files and reproduces the pinned revision's workload/exception counts and the
aligned m1/m2 sector/line table. It does not predict cycle savings. Rerun it
after integration to obtain that revision's exception counts.

```python
import json
from pathlib import Path

bench = Path("sw/apps/vec_perf_bench")
pairs = json.loads((bench / "baseline.json").read_text())["measurements_by_vlen"]
exceptions = json.loads((bench / "known_slower.json").read_text())
for width in (128, 256, 512):
    key = str(width)
    coverage = []
    for lmul in (1, 2):
        size = lmul * width // 8
        coverage.append((size, (size + 31) // 32, size // 64))
    print(width, len(pairs[key]), len(exceptions[key]), *coverage)
# VLEN, workloads, exceptions, (bytes, sectors, complete lines) for m1 and m2
# 128 53 42 (16, 1, 0) (32, 1, 0)
# 256 53 37 (32, 1, 0) (64, 2, 1)
# 512 53 35 (64, 2, 1) (128, 4, 2)
```
