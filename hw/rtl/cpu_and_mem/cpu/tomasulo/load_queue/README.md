# Load Queue

The load queue (LQ) tracks every load, LR and AMO from dispatch until its
result leaves for the CDB. It has eight entries (`riscv_pkg::LqDepth`) and two
allocation ports, one per dispatch slot. For each load it decides when the
load may read memory and where the data comes from: an older store in the
store queue (SQ) or post-commit write buffer, a configurable L0 cache that
answers in the same cycle, or the data-memory router (uncached Normal memory,
NC memory, devices and the cached hierarchy). Ordinary loads issue out of
order. NC and IO loads, device loads, LRs and AMOs wait for the head of the
reorder buffer (ROB). The LQ also holds the LR reservation, runs each AMO's
read-modify-write, and reports loads to the DMA coherence logic.

An entry's life: allocate at dispatch, receive its address, check the SQ,
take a forwarded value, hit the L0, or read memory, move into `cdb_stage`,
and free.

The queue is [`load_queue.sv`](load_queue.sv). Issue selection is in
[`coherent_lq_issue_selector.sv`](coherent_lq_issue_selector.sv) (checked in
simulation and formal against [`lq_issue_selector.sv`](lq_issue_selector.sv)),
the L0 in [`lq_l0_cache.sv`](lq_l0_cache.sv), and [`load_unit.sv`](load_unit.sv)
extracts and sign-extends bytes, halfwords and words from a 64-bit beat.

## Parameters

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `CACHE_NORMAL_MEMORY` | 0; 1 in FROST | Allow L0 caching of Normal write-through memory outside the pages occupied by the debug slice |
| `DEPTH` | `riscv_pkg::LqDepth` (8) | Queue entries |
| `L0_CACHE_DEPTH` | `riscv_pkg::LqL0Depth` (128) | L0 entries (see [L0 cache](#l0-cache)) |
| `L0_STORE_INDEX_IN` | 0; 1 in the core | The store source supplies the hashed index through `i_cache_invalidate_index_lo`. It comes from the SQ for direct writes and the write buffer for its drains. |
| `L0_STORE_DEFER` | 0; 1 in the core with Normal caching | The L0 writes a store one cycle after its launch (see [L0 cache](#l0-cache)) |
| `ENABLE_L0_FAST_PATH` | 1 | Complete loads from the L0 |
| `ENABLE_SQ_FORWARD_FAST_PATH` | 0; 1 in the core | Complete loads by store-to-load forwarding. With 0, a load that overlaps an older store waits for it to drain |
| `PREPARE_LOAD_WHILE_BUSY` | `riscv_pkg::PrepareLoadWhileBusy` (1) | Stage the next load while the memory port is busy |
| `PREISSUE_CANDIDATES`, `PREISSUE_SEL_WIDTH` | 0, 2; 1, 3 in the core | Capture all 2^`PREISSUE_SEL_WIDTH` look-ahead matches with their selector, then select the captured match (early load wakeup) |
| `PREISSUE_READY_PICK`, `PREISSUE_RS_DEPTH` | 0, 8; 1, 8 in the core | Compare RS entry tags first, then select a match using each candidate's ready vector |
| `PREISSUE_READY_ONEHOT` | 0; 1 in the core | The producer supplies at most one ready winner per candidate, allowing direct reduction of the matching row |
| `MEM_RESPONSE_ERRORS` | 0; 1 in the SoC | Capture memory read and AMO-write bus errors into `cdb_stage` so the ROB raises an access fault |
| `CACHE_UNCACHED_DATA` | 1; 0 in the SoC | Allow L0 caching of uncached local-BRAM reads; with 0, uncached AXI reads bypass the L0 |
| `CACHED_TIER_EN` | 1 | With the tier absent, reject reads to the cached region and its Svpbmt alias before forwarding or launch |
| `CACHED_BASE`, `CACHED_SIZE_BYTES` | `riscv_pkg::DdrBase`, `riscv_pkg::DdrCapacityBytes` | Cached (DDR) region |
| `REGISTERED_SECTOR_MATCH` | 0; 1 in the core | Register each entry's same-sector matches against coherent L1D holders and store pushes (described below) |
| `STORE_STRB_PMA_CHECKED` | 0; 1 in `tomasulo_wrapper` | The producer gates `i_cache_store_strb` (the wrapper passes a write-through or plain cached store's byte enables, see [Cached stores](#cached-stores)); 0 applies the write-through PMA check here |
| `PROBE_LAUNCH` | 0; 1 in the core when `CACHED_TIER_EN` is set | An ordinary cached load reads memory in its probe cycle ([Launch during the probe](#launch-during-the-probe)) |
| `VECTOR` | 0; passed from `tomasulo_wrapper` | Accept head-serialized vector low-BRAM store invalidations (`i_vec_inval_*`) on L0 port 2 and the LR reservation register |

FROST passes a 512-entry L0 when Normal read caching is enabled; the raw LQ
and strict CPU profile retain the 128-entry default. Cache depth does not
change the number of in-flight loads or coherence observation entries.

The L0 reads the indexed valid bit while the tag comparison, memory type
and invalidations determine whether the access can hit. Both results must
be true for a hit. The lookup is combinational. Primitive builds select among up to
32 bits per level within one slice, four-way LUT6 selections feeding MUXF7,
MUXF8 and MUXF9, so a 512-entry L0 takes two levels; they keep the selection
hierarchy and the selector pin assignments.

In the CPU, the staged load's same-sector hold reads registered matches: each
entry keeps its sector and registers its match against every coherent L1D
holder from its next address, and against a store the CPU's write port pushes
into the L1D's store buffer, so a record that turns valid with that push
matches through the pushed line. The staged load keeps its own copy of its
entry's matches, registered with `sq_check_idx` from the next matches of the
entry it takes, so the hold reads no select by the index. These copies read
stored matches for the held index. For the candidate they prepare head data
at the shared head index and gather stored/merged ring data before selecting
the source. Empty rings retain the encoder's index-zero default. Raw head
masks need not be one-hot: head data uses the encoded index even when tags
repeat. Address-update valid and head priority select the prepared candidate
data and write match; capture take then selects a stored or shared update match
at the final selector. Entry flags and payloads keep their encoded writes.
The raw LQ compares the staged address with the holders directly. Both
implementations qualify the sector matches with the current word masks.
An aligned byte, halfword or word load selects one 4-byte word. Each holder
checks that word and the pair of words in parallel. Each group of four
holders also applies the pair result for doubleword loads.
Each matching record can block the load, including
after a combine adds bytes without changing the address. LR, AMO and Device
accesses check the whole sector. Misaligned accesses wait for all records
because they can cross a sector boundary. Holder zero covers the entire
atomic sector and retains the conservative hold on ownership changes.

A matching holder always stops a memory read, including a read during
the probe. It need not stop an aligned ordinary cached load from taking
a local result. In the core, nonzero checked L0 strobes on a store push
identify a plain cached write by this hart. One bit records whether every
push since the holders were empty qualifies, including combines. A zero
block, its second push, an atomic or an unclassified write disables this
exception until all records drain. A coherent cut still blocks local
results. The exception also excludes admission, active locks, line and
block invalidations and the second invalidation port.

For a qualifying load, the staged SQ check keeps running. Phase 2 can
forward only after every older address is known and the newest overlapping
store supplies all requested bytes. The SQ still wins over the buffer.
A partial match blocks the L0 as well. A hit needs the usual proof that
no older store overlaps and the L0 masks both a writing store and its
deferred update. A local result reports the usual coherence observation.
A miss keeps the load pending and can launch as soon as the hold ends.
A speculative read that meets the hold at its verdict is discarded even
if the load completes locally.

A response returns the entire dword. A load that passes a same-sector store
can therefore receive stale bytes outside its result. The launch sets the
slot's invalidation bit for any matching buffered store, same-edge store
push, or same-edge L0 invalidation, suppressing the L0 fill through the
response even if that store drains in the meantime.

## Allocation and capacity

Each dispatch slot takes the next free entry at or after `tail_ptr`.
Completed and flushed entries leave holes that allocation refills, so
physical order is not program order: age always comes from ROB tags, and
`tail_ptr` only marks where the free-entry search starts. An entry frees when
its result enters `cdb_stage`, before the CDB broadcast. The next valid bits
are the bits kept through the cycle's flushes and frees, ORed with the new
allocations, so the allocation enable, which arrives last from dispatch, meets
them in the final term. A new generation also clears its entry's address-valid,
issued, response-error and forwarded flags: each flag's value from this cycle's
other updates meets the allocation valids and the free-entry masks in one final
gate on the flop's D input.

Allocation requests on a flush cycle are dropped, as the ROB drops them.
Dispatch can present one on a trap, xRET, or FENCE-class flush, because the
front-end kill arrives a cycle late, and accepting it would create an entry
for a ROB tag that was never allocated.

Dispatch sees the registered `o_dispatch_full` and `o_dispatch_full_for_2`,
which take no credit for this cycle's frees or flushes: they may stall
dispatch a cycle longer than needed but never report room that is not there.
`o_full` and `o_full_for_2` are exact.

## Issue

MEM_RS (or the data MMU, under address translation) sends each load's address
with its ROB tag (`i_addr_update`), and a CAM on the entries' ROB tags finds
the entry. The highest matching entry supplies the write index even when
issue stalls. The packet valid bit gates the write, including the vector
sector registers. The look-ahead arrives exactly one cycle before each
address transfer, so the LQ registers the match and selects the load as
its address arrives. If MEM_RS stage 2 stalls without translation, the
wrapper repeats the staged tag for every cycle of the hold.
The scalar mode compares `i_pre_issue_rob_tag`. Candidate mode registers
all candidate matches with `i_pre_issue_sel`, then selects the corresponding
match from those registers. In the core
(`PREISSUE_READY_PICK=1`) the LQ compares its tags against every MEM_RS entry
tag, and each candidate's ready vector picks the compare result of that
candidate's winner (entry 0 when nothing is ready). For a held load or
under translation it compares `i_pre_issue_direct_tag` instead. The DMMU can announce a load before
its lookup settles. The registered match takes effect only when the load's
address-update packet arrives.

With `PREISSUE_READY_ONEHOT=1`, the producer (`MEM_RS` with
`ONEHOT_INDEX_ISSUE=1`) exports each candidate's ready vector as one-hot or
empty. The LQ reduces the matching row directly and checks the contract in
simulation. The default uses a priority selector for an arbitrary ready
vector. Both forms retain entry-zero fallback when the vector is empty.

[`lq_issue_selector.sv`](lq_issue_selector.sv) orders entries by registered
ROB-head-relative age (`lq_entry_age_q[i] = lq_rob_tag[i] - i_rob_head_tag`,
with physical index as tie-break) and finds, in parallel: the oldest entry
holding a result, which moves into `cdb_stage`; the oldest entry ready for
memory (address known or arriving, not issued, not staged, and clear of the
older AMO, [fence and acquire](#read-fences), and vector range holds); and the
ROB-head load if it is ready for memory and not held, which wins. A device load may be staged
before it reaches the ROB head, but device loads, LRs and AMOs neither probe
the SQ nor leave the LQ until they are at the head.

The capture, issue and forwarding control banks compute memory candidates for
both SQ drain states in
[`coherent_lq_issue_selector.sv`](coherent_lq_issue_selector.sv). The live
drain flag selects between those results. Each memory scan input combines a
prepared class permission with the entry's valid, issued, data-valid and
in-flight bits. Each combination uses one LUT5 when primitives are enabled.
Each case also reads the
staged load's age at its winning masks, in three-entry groups. The winning
masks are preserved at each group's inputs. Each group uses one LUT6 when
primitives are enabled. The ROB-head entry's age is compared directly from its
tag, since at most one entry matches the head. The selector passes each drain
case's groups and head-candidate flags to the LQ. Normally each case's
enable meets its groups in one kept term and the four terms and the head
term meet in the next. With RVY the authority check can hold an address
update. The queue prepares both outcomes of the head and scan choice for
each drain state, leaving the address update to select the final result.
Both forms use
the same ROB-head-relative age order and ROB-head priority. Each entry has a
precedence mask derived from pairwise comparisons of `lq_entry_age_q`, broken
by physical index. An eligible entry wins when none of its predecessors is
eligible. Scan indices and tags decode from the winning-entry masks. Selection
is combinational. The coherent memory identity uses the merged age-order mask
when an address update is valid and the stored mask otherwise. For a valid
update, the scan takes the arriving payload if the merged winner differs
from the stored winner. Both scans use the same order, so an entry that
wins both keeps its stored payload. The LQ compares the masks in groups
of three entries. Eligible ROB-head entries precede the age-order scan.
The coherent scan index and ROB tag decode from the selected age-order
mask. Head matches use the head selector's index and tag.

Staging capture uses candidate presence independently of age ordering.
A helper prepares capture and clear outcomes
for launch hold, an unheld miss and an unheld hit. These outcomes include the
staged head match, SQ drain and forwarding permissions, memory-busy and
L0-hit permission, phase and cut hold. Held implies miss, and miss implies
hit, so two bits encode each outcome class. Each pending copy supplies
vacancy independently; candidate presence and the capture gate qualify its
capture outcomes. Fault release has separate qualification for CDB
availability, completion priority, response bypass and launch hold. The
release class, launch hold, L0 hit, qualified fault and replacement meet at
explicit final LUTs in the primitive build, with equivalent portable logic.
Each in-flight mask bit combines capture, clear and partial flush at a final
LUT. Other staged controls select capture values or separately computed hold
values. Replacement selects
stored and arriving age predicates with ROB-head priority. Stored, arriving
and head conditions form separate class permissions. Final eligibility
requires the class permission, a valid row, and clear issued, data-valid and
staged or parked flags. The LQ checks the stored address with its selected
size. In parallel, it checks the arriving address against every row's size
and selects the alignment bit at the winning update index. The chosen
payload and its alignment bit enter the staging register together.
The capture helper combines staging validity with issue and forwarding
eligibility in each prepared outcome, with fault eligibility kept separate. An older pending
AMO contributes to both capture and clear. A parked load permits replacement
and vetoes release. The local exception above vetoes memory release but
allows release on a complete forward or permitted hit. Fault release requires both cut
and sector permission. Cached-AMO protection qualifies memory and forwarding
release inside each unheld outcome. Address faults, sector blocking and
older-AMO capture permission are independent of that protection. Issue,
forwarding and probes require staging validity; issue and forwarding also
apply the older-AMO veto.

Coherent issue,
forwarding and SQ-probe predicates decode address faults before applying
the cut and same-sector holds. The coherent memory launch computes permission
before applying the L0-hit result. Issue and SQ-probe permission are computed for both
head-match outcomes. Separate expressions cover non-atomic loads and the ROB
head with an empty committed SQ. The head comparison and committed-store drain
select between them. Cached-AMO protection qualifies issue and SQ-probe permission
after this selection.
Forwarding
requires an ordinary load and has no head-match dependency.
Each coherent address slot stores PMA permission, PBMT-alias membership,
Normal-memory classification and cache-region classification with its address.
Stored and arriving payloads compute these classes before address-source
selection. Staging selects the classes from the stored or arriving address.
Alias membership permits only MMIO loads without AMO or LR semantics.
Each row combines its LR and AMO flags before the stored and arriving
indices select the atomic flags used for permission checks.
The arriving address's permission is formed from its uncached,
cached-DDR and device range checks, which meet the source select and the
atomic flag in one final term. The captured Normal-memory class supplies
L0-hit eligibility.
Staging captures misalignment with the address and size. Fault checks apply
the live trap setting to that captured result. Candidate presence is
independent of age ordering and the selected payload.
For a staged cache hit, the queue combines the tag match, permission and
completion eligibility while L0 selects the valid bit. Separate gates use
that bit to capture the issue tag and the CDB payload. Both also admit the
same non-cache completions, including forwarded results and faults.
The result RAM also applies the selected valid bit at the write enable.
Each 32-bit group makes its own selection between cache and forwarded data.
Each entry's data-valid update selects its local result and qualifies the
memory reply in parallel. The final selector combines the two results and
clears data-valid if either allocation port takes the entry. The primitive
build uses a LUT for this selector; portable logic implements the same
function. The result-RAM write enables use the same cycle's lookup and
completion signals.

### Age-ordered replacement and ROB-head priority

Holes make physical slot order differ from program age, so issue selection
orders eligible entries by their registered ROB-head-relative age
(`lq_entry_age_q`). Whenever a younger load Y holds the single staging register
(for example, waiting on an unresolved older store S) and any older ready load O
becomes eligible, O wins the age-ordered scan even if a younger load Z reused a
lower physical slot, so `sq_check_replace` evicts Y for O without waiting for O
to reach the ROB head.

Age order prevents a staging deadlock. Suppose a younger load Y holds the
staging register while it waits on an older store S that overlaps it but cannot
forward (S covers only part of Y, say). If S has not committed, it is younger
than the ROB head H, so it cannot commit or drain until H retires, and Y never
leaves. Under physical ring order, a load Z younger than Y but ahead of H in
the ring could win the scan every cycle without being able to evict Y, so H
would never be selected. With age-ordered selection, an eligible head load H
(including a head device load, or a head LR or AMO once the committed-store
queue is empty) is in the normal scan at age 0, so age order always selects H
ahead of every younger entry and evicts Y. The dedicated ROB-head path selects
the same head-matched entry directly. Evicting Y for H is always safe: every
store older than H has committed and drains on its own. A head AMO or LR
becomes eligible only once the committed-store queue is empty.

### Staging and the SQ check

The LQ prepares memory launch controls for both committed-store drain
states. The live drain flag selects
those outcomes. Local holds qualify memory launch after drain selection.
Capture and clear classes include pending validity, per-copy vacancy,
candidate presence and local holds. The helper encodes the held, unheld-miss
and unheld-hit outcomes in two bits. Qualified fault release and replacement
join the final hold and hit selection.

The staging register (`sq_check_*`) holds the selected load while the SQ
and the optional post-commit write buffer check for older stores in
parallel. With probe launch enabled an eligible cached load can start the
read during the check. The next cycle's verdict keeps it only if all
older store addresses are known and there is no conflicting write. The
SQ result takes precedence if it matches. If the youngest matching SQ
store covers the load and its data is ready, the load extracts its bytes
with its own `load_unit`. If the SQ reports no match, the youngest
buffered match can forward when it is a plain store covering the load's
bytes. A buffered store that holds only some of them, a matching zero
or an overlapping store entering the buffer can require the load to
check again. Without a match the load can use an L0 hit or read memory.
A read of other bytes of a buffered dword can return that dword's old
bytes, so `i_wbuf_fill_veto` at its launch keeps the beat out of the L0.
Forwarding also needs every older store address known, because an older store
with an unknown address could overlap the load and be newer than the store
the SQ picked. The
[store queue](../store_queue/README.md#store-to-load-forwarding) documents
which stores count. Device loads, LRs and AMOs never forward.

A store's registered commit reaches the SQ one cycle after the store retires,
when the ROB head has already moved past it. A load can probe, launch and use
its verdict in that cycle. The SQ ranks ages against the ROB head registered
one cycle earlier and counts a store named by either commit port as committed,
so a retiring store stays older than every load in the queue until its entry
leaves the SQ.

An empty SQ and write buffer at capture let a load skip the probe. With no
write buffer, this check uses the SQ alone. A second case applies to
naturally aligned LB/LBU, LH/LHU, LW/LWU and LD with `CACHE_NORMAL_MEMORY`.
The physical address must be eligible for private write-through caching
or lie in the enabled cached DDR range with cached PMA permission.
The check requires no address fault and no MMIO classification, including
Svpbmt NC and IO. Each load fits in one eight-byte beat. Every potentially
older store in the SQ must have a known, disjoint beat, and the write buffer
must not hold the load's beat. Different bytes of the same beat force a probe.

Each LQ row starts with all SQ slots possible. On the first live cycle,
this includes every older store still pending, even a paired store, a
committed store or either commit in transit. A paired younger store can
also count. Intersecting with live SQ slots each cycle removes a slot
permanently for this load once the store leaves. Both allocators require
a free slot, so a gap in validity separates successive owners. An invalid
load rearms all slots. A surviving load retains this history across a
partial flush.

One cycle before address delivery, `lq_sq_exclusion` records each store's
address bits `[8:3]` and single-beat status once. For each load it records
the remaining dependencies and whether the load is eligible. On address
delivery, all loads share the store comparisons for bits `[6:3]` and
`{[8:7],[5:4]}`. The tests for the common bits `[5:4]` feed both groups.
Both queues supply physical addresses, with or without Sv39. All six
key bits lie in the page offset. Two virtual aliases of the same beat
therefore match both groups, regardless of their page numbers.
These registers have no reset. The LQ clears its address pre-match on reset
and full flush so `i_match` is zero on the following cycle.
An unknown address, a block operation, SC, MMIO or a misaligned store
matches every key. A miss across all dependencies in either group proves a different beat.
Two stores matching different groups can force an unnecessary full probe.
A known store address cannot change, and later stores are younger, so
a waiting load can retain a proven miss with its address.

Every store in the write buffer is older than every load, so the buffer
supplies one pair of sets for all loads, over the same two bit groups. A
[veto](../store_queue/README.md#write-buffer) covers a zero block, which
the sets name only in part. The arriving address must miss both the
load's dependencies and the buffer. A store
keeps its SQ slot until the buffer's sets or the veto name its beat, so it is
never missing from both. Capture does not look at the buffer again: an older
store absorbed in the meantime was in the SQ with a known, different beat when
the address arrived.

Each row masks the low three address bits by its size to qualify its
pre-match in parallel with the key lookup. A byte accepts every offset,
a halfword accepts even offsets, a word accepts 0 or 4 and an LD accepts
only 0. The arriving address and every possible stored winner must all
pass. The stored candidates and the arriving load's alignment and beat
misses are checked in parallel with PMA and MMIO classification. Capture
first considers an empty SQ or clear stored candidates with no update.
With a live update and a nonempty SQ, every stored candidate must be clear,
the new address must pass the checks and the fault field must be clear.
The region and the fault can arrive in either order.
The exclusion test runs alongside issue selection.
It only initializes `sq_check_no_older_store_q` and `sq_check_phase2`
on the usual capture or replacement edge. A veto uses the original
probe, forwarding and retry timing. Both shortcuts honor the coherence,
invalidation, flush and launch interlocks.

The staging register can take the next load in the cycle the current one
launches. A probe costs one more cycle. The fixed-latency local-BRAM fixture
permits a launch each cycle, whereas the AXI Normal path keeps its one owner
through the response.
With `PREPARE_LOAD_WHILE_BUSY=1` a load may be staged while the memory port
is busy (`i_mem_bus_busy`). The wrapper can separately permit an unrelated L0 hit while an ordinary
Normal store launches or drains, or while an older Normal read waits for its
response. Store disambiguation and same-dword invalidation still apply.
AMOs, precise store launches, recovery, and a pending Device handoff block
this overlap; external read launches still wait for the port. A cache hit
and an older read response can write distinct LQ entries on the same edge,
and both results subsequently reach the CDB.
A staged head AMO does not wait for
younger stores' addresses (`sq_head_amo_clear`), since no store older than it
exists.

A fault cannot use a local store's permission to bypass a sector hold.
With RVY, the result bus decision for that fault also controls release
of the staged load. An atomic write acknowledgement can still block a
local data result. It does not change the fault decision.

### Forwarding results captured on a flush cycle

The SQ's forwarding result register captures under
`o_sq_check_capture_valid`, which is `o_sq_check_valid` without the flush
terms. On a cycle with no
capture the register reads "addresses not known, no match", so each result is
visible for exactly one cycle. The verdict for a cached read already in
flight checks the registered SQ results directly. The normal issue and L0
hit path (`sq_can_issue`) and the forwarding path (`sq_do_forward`) require
`sq_check_phase2`. This bit is set at capture when the SQ and write buffer are
empty or the exclusion check proves a miss. Either shortcut ignores any
forwarding payload. For an already staged load, a fully gated
`o_sq_check_valid` or empty SQ and write buffer can set the bit. A full
flush or a partial flush that kills the staged load clears the phase bit
and discards the result.

This is why the SQ's scan may use unmasked commit pulses on a full-flush
cycle. A partial flush that spares the staged load does not discard that
cycle's result, which is safe: it kills only stores younger than the flush
point, and so younger than the load.

### Launch during the probe

With `PROBE_LAUNCH=1`, an ordinary load to the cached tier that misses the L0
launches its read in the cycle it probes the SQ, one cycle before the
verdict. Device loads, LRs, AMOs, misaligned loads and loads outside the
cached tier do not launch during the probe. Faulting loads complete without
a memory request. Whether the staged load may launch this way
(`probe_launch_ok`) is formed from the already-registered
stage class, so the probe cycle's launch adds only the probe's own live terms
beside the phase-2 launch, and the L0 hit meets the memory port last.
The launch takes a cached slot marked `cs_spec` for the next cycle, the
verdict cycle:

| Verdict | The load then | Its read |
|---------|---------------|----------|
| No older store overlaps, and the load misses the L0 | Is issued; it leaves the stage as after a launch | Kept |
| No older store overlaps, and the L0 now hits | Completes from the L0 | Dropped |
| An older store forwards to it | Completes from the forwarded value | Dropped |
| Anything else (an overlap that cannot forward, an unknown address, a hold, a flush, or the stage taken by an older load) | Is no longer issued; it probes or is staged again, unless the flush removes it | Dropped |

A dropped read's slot is drop-marked (`cs_drop`) and its response is drained:
it never writes the LQ data, enters the CDB stage (so it wakes no
dependent) or fills the L0. A response that arrives in the verdict cycle
itself is drained the same way, and the load, no longer issued, is staged
again. If every probe-launched read returns in the verdict cycle, a load that
still needs the cached read is staged again on every retry and never completes.
The integrated L1D answers at least two cycles after launch, so its responses
arrive after the verdict. If an older load takes the stage on the launch edge,
the read is dropped on that edge and the load stays unissued.

The verdict covers older stores the read might miss. The SQ and optional
write buffer both capture on the probe edge. A store remains in the SQ
until the buffer acknowledges absorption or, on the direct path, the L1D
accepts the write. The buffer remains visible to probes until the L1D
acknowledges its drain. In `cpu_ooo`, buffered cached `store_ack`
(`i_cached_write_inflight && i_cached_write_done`) is decoupled from `i_mem_bus_busy` and router
`write_port_busy` so an unrelated cached load can launch on the `store_ack`
cycle (atomic writes continue to hold `i_cached_write_inflight` without
`i_cached_write_done`). A store that pushed into the L1D on the prior cycle is
covered on that `store_ack` cycle by the registered `push_prev_q` branch of
`coherent_sector_hold`; a store pushed earlier is covered by the holder-address
match. Both paths check the live word masks. A store in the SQ that overlaps the
load makes the verdict forward or block.

A cached `cbo.zero` initially matches through the SQ. After absorption it
matches the entire 64-byte block in the write buffer until the L1D has
acknowledged the upper record. On the direct path the SQ retains it until
that acknowledgement. The L1D installs the two sector records separately.
The phase-2 check respects the pending zero and the same-sector holds.
The probe launch precedes the verdict, so a separate hold blocks that
launch from the lower record's push through the upper record's push. It
also blocks probe launches on a block invalidation from `cbo.zero`,
`cbo.flush` or `cbo.inval`. The other store-side
operations need no hold of their own: an AMO older than the load keeps it
from launching (`older_amo_write_pending`); an SC, store or Zicbom operation
in the SQ that overlaps the load's dword or block makes the verdict drop the
read. After handoff to the L1D, a store blocks reads from memory
for its written words and an SC keeps the port busy until its write completes. A store
never spans two sectors, since a misaligned access runs on the
misaligned-access engine while nothing younger is in flight.

A dropped read is otherwise an ordinary L1D read: it can miss and fill a line,
train the stream prefetcher, count in the L1D and home event counters, and
record an observation for DMA coherence, which can make the load replay.

## Memory tiers

| Tier | Addresses | Response | In flight |
|------|-----------|----------|-----------|
| Normal outside the DDR cache | Configured PMA region (FROST low BRAM) | Optional L0 hit, otherwise variable AXI R latency | One external read until response consumed |
| NC memory | Svpbmt NC over low BRAM or the DDR alias | Uncached AXI R response with Device attributes after ROB-head issue, replayable on interruption | One external read until response consumed |
| Device | Configured PMA device regions and Svpbmt IO loads over low BRAM or the DDR alias | Variable AXI R latency after head/shield admission | One, and it blocks every other handoff |
| Cached (DDR) | `CACHED_BASE`, `CACHED_SIZE_BYTES` | Variable: an L1D hit after a few cycles, a miss after a fill round trip | Up to eight (`riscv_pkg::CachedLoadSlots`), answered in any order |

Every response uses an aligned 64-bit container. Optional Normal read-cache
fills return a full dword; strict uncached and Device responses guarantee
only their requested bytes (see the
[memory map](../../../../README.md#memory-map) and the
[data-tier bus contract](../../../../README.md#data-tier-bus-contract)).
Uncached Normal, NC and device loads share one in-flight tracker (`mem_outstanding` and
the `fast_*` registers); each cached load holds a `cs_*` slot whose id travels
with the request (`o_mem_read_id`) and the response (`i_mem_read_is_cached`,
`i_mem_read_id`). The coherent L1D also receives the request kind, size and
ROB tag. The kind distinguishes ordinary loads, LRs and AMOs. The fourth
encoding, `LqReadDevice`, tells the router to protect a PBMT=IO load. A
separate bit, `o_mem_read_is_mmio`, marks every load the DMMU classified as
MMIO, NC included, so its transfer carries Device attributes. The
walker redirects IO over DDR to its uncached alias or faults. A simulation
check in `cpu_ooo` rejects this kind on a valid L1D read. A launch
copies the load's attributes into its tracker or slot, so the response
path does not read the entry's fields. While every slot is busy, or for a
cycle after the router held a cached response behind a fast one
(`i_cached_resp_held`), a registered hold stops every launch, low-BRAM and
device ones included; L0 hits and forwards continue. The one-cycle hold keeps
back-to-back fast launches from starving the held response.

L1D stream look-ahead uses coherent request endpoints without allocating
LQ rows, cached response slots or observation entries. A demand may wait on
such an endpoint, but its response ID and observation belong to the demand.
After a fill it repeats the L1D permission lookup. Invalidations cover these
demand observations through retirement and replay them under the same
load-load ordering checks as other cached loads.

A flushed cached load's slot is drop-marked (`cs_drop`) and stays busy until
its response arrives, which is then drained. The load's entry frees at once
and may already hold a new load, so a later flush must never judge a
drop-marked slot by its stale index and ROB tag (`cs_flushed` requires
`!cs_drop`). Doing so could clear the issued bit of the entry's new load,
which would launch twice and could hand its second response to the next load
in that entry. Likewise the fast tracker's flush kill reads its own copy, not the
response mux, so a cached response in the flush cycle cannot hide it.

## Device loads

Device reads can have side effects (clear-on-read registers, FIFO pops), so a
device load runs exactly once and leaves the LQ only at the ROB head.
This rule applies to physical devices and to Svpbmt IO pages over RAM.
The DMMU marks both NC and IO as MMIO for head-only issue, cache bypass
and store-forwarding exclusion. It also sends the winning leaf's IO bit
alongside the address. The LQ captures it per entry and forwards it with
the same address update or stored entry into `sq_check_pbmt_io_q`. This
bit only selects the read kind, leaving the cache hit path unchanged.

The router recognizes physical devices by address and PBMT=IO by
`LqReadDevice`. It holds the kind and the MMIO bit with the address even if
the live port changes. The MMIO bit gives an NC or IO read of low BRAM its
Device attributes and does not park the request. Only physical device
addresses generate peripheral read strobes.
NC memory reads use the ordinary load kind. They can be accepted live
without waiting for unrelated committed stores and can replay after an
interrupt or debug halt. Cached and ordinary low-BRAM loads also retain
their live path.

A device load may probe the SQ and hand off to the
[data-memory router](../../cpu_ooo/memory_if/data_mem_request_router.sv)
while older committed stores still drain, since neither step touches the
device. A device-quadrant load outside the MMIO, APLIC, and IMSIC windows reads
nothing: it faults instead (see [Completion](#completion)).

The router parks every device request in its one-entry request register and
accepts it only once the request is armed behind the interrupt shield
(below), the write port is free, and every committed store has been written
(`i_sq_committed_empty`). Being at the ROB head is not enough, because older
stores have committed but may not have drained, and matching addresses is not
enough, because a device can expose one register at two addresses (the SiFive
CLINT window aliases the timer registers). The router must use the SQ's
registered status directly; registering it again would leave a cycle in which
it sees an empty queue after a store has committed.

The router's pending bit (`i_mem_request_pending` here) is part of the
wrapper's `i_mem_bus_busy` and stays high through the accept cycle, so no
second handoff can overwrite the parked request. A device load with an
address fault (see [Completion](#completion)) completes inside the LQ with
its exception and no handoff. A bus error on an accepted read still raises
a precise access fault.

In practice only an interrupt (or a debug halt request) can flush a parked
device load: xRET, FENCE-class and commit-time recovery cannot pass an
incomplete load at the ROB head, and a partial flush never reaches the oldest
instruction. The router cancels an unaccepted request on the LQ's own full
flush (`i_flush_all`), and the LQ, which still sees the pending bit on that
edge, owes no response. After accept the read has happened and must not be
repeated; that is the shield's job.

### Device-read interrupt shield

An interrupt between accept and commit would flush the load and repeat the
read, and a flush armed on the accept edge arrives too late to cancel it. The
trap unit therefore holds interrupts while `i_device_read_at_head` is set.
cpu_ooo raises this shield from the router's registered device-pending output
and drops it at the next commit, which must be the device load's own: the
load is at the ROB head, and an incomplete head cannot commit.

The router arms a request only after a full pending cycle, tracked in its own
`device_request_pending_q`, so the shield is up before any accept without a
signal from cpu_ooo back into the router:

| Cycle | Event |
|-------|-------|
| N | The LQ hands off the load at the ROB head; the router's pending bit sets at the edge |
| N+1 | `o_device_request_pending` is high; cpu_ooo's `device_read_shield_q` and the router's `device_request_pending_q` set at the edge |
| N+2 | The trap unit sees the shield; `device_accept_armed_q` sets at the edge |
| N+3 | Accept, with interrupts already held; the response arrives after variable AXI R latency (or at N+4 with `VARIABLE_UNCACHED=0`) |

An interrupt taken at N+1 or earlier flushes by N+2, which blocks arming and
cancels the request with no response owed. From N+2 until the load commits,
interrupts wait; exceptions stay enabled. Arming only adds a precondition: the
flush, write-port and drain conditions are checked again at accept.

A take that is already armed goes first. While the trap unit reports an armed
interrupt or halt take (`o_int_take_armed`), `cpu_ooo` prevents the next device
access from acquiring the shield: the router keeps a held request parked without
reporting it pending, so the shield does not rise and the request does not arm,
and a precise uncached store does not raise the shield either. During the
registered drain wait before the take arms (as well as while armed), a deferred
SC also cannot acquire the store-side device shield, whereas a previously
admitted SC can still acquire or retain the store-side shield, start its precise
store, and finish before the take. The take follows once committed stores drain,
and its flush cancels the parked
access, which executes again after the handler. The hold bounds interrupt
latency in loops of closely spaced device accesses, where each access would
raise the shield again before the take found it down with the committed stores
drained. An access already under the shield completes before the take.

While the shield defers an interrupt, the trap unit holds commit only while
that interrupt arms. The vector unit's queue-pressure hold applies only to
arithmetic that enters its issue queue. The scalar access under the shield
and scalar instructions after it launch and retire without that hold.
The handler can therefore make progress while long vector arithmetic runs.
A parked Device read waits for older committed stores to complete before
arming, and a precise uncached store waits for them under the same shield
before it launches. Progress requires those stores and the access's own
response to complete. An interrupt take waits for committed stores and
retired vector memory operations to drain whether or not the shield is up.
The simulation watchdog in `cpu_ooo` counts each shielded cycle once: toward
65,536 cycles while that drain is incomplete (`sq_committed_empty_for_trap`
low), which covers cache initialization such as the L2's reset sweep, and
otherwise toward 4,096 cycles, the time the shield alone defers interrupts.
Both counts are per access: each accumulates its phase's cycles until reset,
shield release or the access's commit, so device accesses back to back,
which keep the shield up from one to the next, each start a new count.

## L0 cache

`cpu_top` sets `CACHE_UNCACHED_DATA=0`: strict uncached and Device accesses
bypass L0 and cannot fill it, because unused narrow AXI byte lanes are not
valid data. It defaults to 1, which the unit benches use.
The independent `CACHE_NORMAL_MEMORY` option permits caching the configured
Normal region outside the 4 KiB pages touched by the debug slice. Its AXI
adapter fetches complete aligned dwords there. FROST enables this option,
while standalone `cpu_top` defaults it off. Device traffic always bypasses L0.

The L0 is direct-mapped with 8-byte (dword) lines: valid bits in flip-flops,
tags and data in LUTRAM. Above 64 entries the LUTRAMs are split into 64-entry
banks, and each bank's write enable is one gate over bank selects decoded
from the store and fill indices. The response ID selects the cached slot
address for the coherent cut, DMA and store comparisons. The fast and
cached response trackers each compare the SQ and write-buffer addresses
in parallel. The drain bit selects the matching result for the fill kill,
which enters the same gate. The staged load looks it up
combinationally alongside the SQ check, and a hit completes the load in the
cycle the SQ answer allows. Every load size can hit, FLD included. Device
loads, LRs and AMOs never hit or fill.

The L0 index is hashed: index bits [2:0] are address bits [5:3] XOR the three
lowest tag bits (physical address bits [14:12] at 512 entries); the upper
index bits stay address bits [11:6]. A dword moves only within its 64-byte
block, so block and line groups, bank selects and contiguous data map as with
an unhashed index. At 512 entries, the same offset in pages with distinct
low three physical page-number bits maps to separate entries. This lets the
same-offset and one-line-per-page walks keep those entries in L0. Each address
register that reaches the L0 (the staged load, each cached slot and the fast
snapshot, the AMO write) has a three-bit register beside it with the hashed
bits. The SQ
derives its bits from the registered direct-write address. The write buffer
registers its bits with the drain address. The L0 uses those inputs for
lookup, fill and store updates.

The hash has one known limit. A walk whose stride is one page plus one dword
(for example a column of a matrix padded to 513 dwords per row) can map
consecutive nodes to one entry, depending on the starting address. The
unhashed index would keep those nodes apart. In simulation such a
dependent-load chain of 2 to 16 nodes over
eight page colours takes 7.01 cycles per load with the hash and 3.01 with the
unhashed index (8.01 and 4.01 under Sv39). The same-offset and line-per-page
walks the hash serves go the other way, from 7.01 to 3.01 (8.01 to 4.01 under
Sv39) over 2 to 8 pages.

A word invalidation at the entry being replaced compares against the
incoming tag. Other entries use their old validity and the tag match
from the corresponding invalidate port. A store takes the first port's
address and tag, so only the second port can clear its new word.
Line and block invalidations clear both old and incoming words.
The fill and its late cancellation still select eight entries at a time.

With `L0_STORE_DEFER` (the core sets it with Normal caching,
`riscv_pkg::NormalLqL0StoreDefer`) the L0 writes a store one cycle after its
launch. The launch cycle reads and compares the store's tag and registers a
verdict. With update permission, a full-dword store can allocate and a
partial store can update a hit. Without permission a hit clears the entry.
A simultaneous port 2 invalidation or fill of the store's own dword can
also force a clear when the entry's state is uncertain.
The L0 computes two verdicts in parallel. If a fill replaces the entry,
only a full store can update it. Otherwise the old tag or the previous
store can supply a hit. The fill selects the replacement verdict only
when it wins the RAM port at this index and survives the late kill.
This keeps the response owner's validity out of the store hit comparison.
The next cycle applies the verdict through the store port, so every store
term at an L0 LUTRAM write port or valid bit comes from a register, and the
store's tag hit no longer selects the write address of every LUTRAM bank. A
lookup of the store's dword misses in both cycles. A pending update also
answers the coherence line query, and a cbo.zero block clear stays in the
launch cycle.

A memory response fills its line with the whole beat, except on a full-flush
cycle, when the response is being drained (apart from the partial-flush case
below), when a store or DMA write hit the line while the load was in flight,
or when the write buffer held or absorbed bytes of the dword at the read's
launch (`i_wbuf_fill_veto`). The Normal response tracker remembers
overlapping stores through the response edge, including same-cycle
invalidation, so an old read cannot replace newer L0 store data.
Head-serialized operations share port 2.

| Source | Granule | When |
|--------|---------|------|
| Direct SQ write or plain write-buffer drain | Dword | Launch suppresses a hit on the dword. Normal write-through stores update the enabled bytes on a hit and can allocate with a full-dword write. A Normal SC can update L0 unless a full clear takes priority. With Normal caching and `NORMAL_MEMORY_WRITER=1`, `SC.aqrl` clears L0 even on success. Outside a coherent cut hold, eligible plain cached stores update matching bytes and can allocate on a full-dword write (see [Cached stores](#cached-stores)). Stores with zero L0 strobes clear a matching entry. The update or clear occurs in the launch cycle with `L0_STORE_DEFER=0` and one cycle later with `L0_STORE_DEFER=1`. |
| Rejected Normal SC | Dword | `i_sc_fault_valid` captures a clear for the saved physical dword. Port 2 applies it one cycle later, before trap redirect. |
| Cached `cbo.zero` | 64-byte block (eight entries, tag-blind) | At the direct SQ launch or the buffer drain, suppress same-cycle hits and clear the block. An in-flight load of the block fills no L0 entry. |
| SQ cbo.flush / cbo.inval | 64-byte block (eight entries, tag-blind) | The cycle the entry frees, without a write; as for cached cbo.zero, including an in-flight load of the block |
| AMO write / vector low-BRAM store (`VECTOR=1`) | Dword | When the AMO write completes, or on `i_vec_inval_valid` (both head-serialized on L0 port 2) |
| DMA write | 32-byte line (four entries, tag-blind) | On the coherence port's invalidation edge; a same-cycle hit is suppressed |

The wrapper passes the byte enables of a store with the registered
write-through PMA, from the SQ on direct writes and from the buffer on
drains, and of a plain cached store, described next. Every other store
gets zero strobes.
A Normal SC can update L0 unless a full clear takes priority. With Normal
caching and `NORMAL_MEMORY_WRITER=1`, `SC.aqrl` clears L0 even on success.
Otherwise, SC.W merges into a matching dword and SC.D can allocate one before
B, and an OKAY response leaves those bytes in place. SC entries never forward,
so the SQ holds overlapping loads until the SC completes. On a precise
write error, the wrapper pulses `i_sc_fault_valid` on the first cycle of the
SQ result. The LQ registers the pulse, physical address and low hash bits.
Port 2 clears the dword on the next edge, even across a pipeline flush.
The MEM result still has to reach the ROB before the fault can redirect
fetch. The SC stays at the head and no younger instruction can retire.
The trap squashes any younger load that read the rejected bytes between
SQ completion and the clear, including a hit on the clear edge itself.

Older stores drained before launch. The faulting head excludes a new SQ
write, AMO write or vector store on both cycles. A matching read fill
loses to the clear. A different tag replacing the entry cannot expose the
SC data, and the independent DMA port can only clear more valid bits.
SC launch already snooped the reservation. The registered clear leaves the
live AMO and vector reservation compare independent of the SC address.
A standalone LQ with `STORE_STRB_PMA_CHECKED=0` checks the invalidate address
itself. A full-dword store can allocate a new entry. A partial miss leaves
the entry invalid to avoid allocating unknown bytes. Store updates take the RAM port ahead of a simultaneous read
fill. Port 2 and DMA invalidations take priority over both.

With `PREPARE_LOAD_WHILE_BUSY`, the LQ can prepare an SQ check while the
port is busy. With Normal caching, the wrapper can allow an eligible L0
hit during a buffered Normal write, a plain cached drain or a store's
response wait. SQ disambiguation still applies. Every memory read launch,
including a probe launch, requires a free port. A write absorbed by the
write buffer uses no memory-port cycle.

The L0 survives pipeline flushes. Committed stores invalidate or update their
dword, and filtered successful loads fill with what memory returned, so a
mispredict leaves no speculative store data in the L0. A branch recovery
cannot kill a precise SC that has launched at the ROB head. CPU reset
invalidates the L0.
With Normal read caching and an independent writer, a read fence or acquire
`LR`/`SC.aqrl` at the ROB head also clears all valid bits. The second BRAM port
can change a dword without a store or DMA snoop. At this point all older loads
have completed, and the registered fence hold still prevents younger hits and
fills.
A response that arrives with the
partial flush that kills its load may therefore still fill. A lookup sees a
fill only from the next cycle; forwarding the fill would put the flush logic
on the data-memory read-address path.

### Cached stores

In the core (`tomasulo_wrapper` `ENABLE_L0_CACHED_STORE_UPDATE`, set by
`riscv_pkg::NormalL0CachedStoreUpdate`), a plain cached store also passes
its byte enables when its write reaches the router port, from the SQ on a
direct write or from the write buffer on a drain. It updates a matching
dword or allocates one with a full-dword write, as a write-through store
does. SC, `cbo.zero`, NC and IO stores keep zero strobes
(`riscv_pkg::l0_cached_store_update_ok` reads the write's registered class
bits). With the parameter at 0 a cached store clears a matching dword.

The L0 can then hold store bytes that the L1D installs later. They are the
hart's newest values for those bytes. Another writer (DMA or a vector
store) cuts the line before its write. The cut's L0 line query, in the
cycle after the probe capture, sees a pending deferred update. No store
gets update permission while `i_coherent_cut_hold` is high, from the
capture through the end of the cut, so a store launched then only clears
its dword. No store makes an entry of the line valid between the query and
the invalidation, and a clean answer stays true until the hold ends.
A store that updates the L0 after the cut installs after that write, so
its bytes remain the newest. An older read still in flight cannot fill
over the store (see the response tracking above).
`formal/lq_l0_store_update.sby` checks every L0 hit on a tracked byte
against the newest value under this ordering. A capability lookup must
miss between scalar hits on the same dword. A clean answer must stay true
through the hold.

`frost` passes down `L0_CACHE_DEPTH`, a power of two from 8 through 2^28.
The index needs at least one bit above a four-dword DMA line. The hash needs
three tag bits, so `riscv_pkg::PhysAddrBits - 3 - $clog2(L0_CACHE_DEPTH)`
must be at least three. With 32 physical address bits this limits the
depth to 2^26 entries. A depth of 2^28 requires at least 34 physical
address bits. The L0 regressions exercise 8, 128, 256 and 512 entries.
Larger depths have not been evaluated for resource use or timing.

```bash
# CoreMark in simulation with a 256-entry L0
FROST_VERILATOR_EXTRA_ARGS=-GL0_CACHE_DEPTH=256 ./scripts/frost.py cocotb coremark
```

## Atomics

### LR and SC

The LR reservation (`o_reservation_valid`, `o_reservation_addr`) lives here.
Launching an LR clears the previous reservation. Only an accepted,
successful response without a matching invalidation sets the new one.
Separate registers capture the set event, clear event and held validity.
Their combined output gives clears priority on that same edge. A full flush
clears the reservation on its edge; commit-time branch recovery preserves it.
Like an AMO, it launches at the ROB head once the SQ has no committed store
left to write (`i_sq_committed_empty`), so every store whose write clears the
reservation comes after the LR in program order. An older store to the other
word of the LR's dword does not overlap the LR, so nothing else would hold the
LR until that store writes.
Devices hold no reservations, so an LR to the device quadrant faults instead
(see [Completion](#completion)), with no read and no reservation.
The reservation records the exact physical address and W/D size. Its set
covers the aligned 32-byte sector. Writes and invalidations to that sector
clear it. An invalidation probe supplies its sector address at capture.
Matching response slots suppress LR reservations and L0 fills on that edge
and throughout the cut. Responses on other sectors keep their eligibility.
A trap, xRET or FENCE-class flush clears the reservation; a
branch recovered at commit preserves it. The SC goes through the SQ and
[`sc_pending_unit`](../tomasulo_wrapper/atomics/sc_pending_unit.sv).
Both cached and uncached SC selection require the exact LR address and size.
The cached path repeats that check locally for a Modified sector or at home.
An SC that completes without trapping returns 0 on success or 1 on failure.

### AMO sequence

An AMO issues at the ROB head once the SQ has no committed store left to write
(`i_sq_committed_empty`), so no other memory access interleaves with it. Its
read launches like a load. An AMO to the device quadrant never launches: it
faults instead (see [Completion](#completion)), so AMOs only read and write
BRAM and cached DDR. At the response, SWAP, ADD, XOR, AND and OR capture the
old value and `rs2`, spend a cycle in `AMO_COMPUTE`, and enter
`AMO_WRITE_ACTIVE`; MIN and MAX compare during the capture and enter
`AMO_WRITE_ACTIVE` directly. The write uses the LQ's own port
(`o_amo_mem_write_*`, with a registered cached-tier flag) and stays
stable until `i_amo_mem_write_done`. The request router launches a cached AMO
write from a register armed in the cycle the write appears, so it reaches the
L1D one cycle later than a store would, from a flop. Only then does the AMO complete with the
old value, invalidate its L0 line, and release younger loads. `.W` forms
compute on the addressed word and return it sign-extended; the write
replicates the word across the beat.

A flush that cleared `AMO_WRITE_ACTIVE` after the write launched would orphan
the write, and the AMO would then execute a second time. The registered
interrupt drain hold and an armed interrupt take have priority when a new
atomic reaches the ROB head. In this case the wrapper holds SC and keeps
the LQ's committed-store drain gate closed until entry or withdrawal.
Otherwise the trap unit defers interrupts during the admitted atomic
(`trap_unit.i_amo_at_head`). Synchronous exceptions remain enabled.
Address faults stop the access before launch. With `MEM_RESPONSE_ERRORS`,
a failed read suppresses the AMO write. A failed read or uncached write
raises a store/AMO access fault (cause 7). A simulation check reports any
full flush that reaches an active AMO write. A flush that arrives earlier, including in
`AMO_COMPUTE`, cancels the AMO without writing memory. `AMO_COMPUTE` has already freed the
response slot. A cached AMO holds either the L1D service engine or its home
lock through write installation and ownership release. CPU protection also
waits for retirement.

The registered head shield covers LR, SC and AMO through raw retirement.
Once a halt or interrupt take is armed, the shield cannot pass to a new
atomic. Without a shielded head, the CPU blocks fresh LQ reads and coherent
atomic acquisition until the take fires or disarms. An already protected
atomic can finish, including a successful SC. If it retires while the take
is armed, younger instructions cannot retire or seed a WFI successor PC
while committed stores or coherent ownership drain. The first legal
boundary therefore saves the PC directly after the atomic, even in a loop
of LR, a cached store and a predicted branch. The take need not wait for a
matching SC after an LR. The trap itself satisfies the constrained LR/SC
loop progress rule.


### Read fences

With strict Normal reads or `NORMAL_MEMORY_WRITER=1`, the wrapper selects the
oldest live instruction among qualifying read fences, `LR.aq`, `LR.aqrl` and
`SC.aqrl`, counting from the ROB head across wrap. Qualifying read fences have
a nonempty predecessor mask and a read or input successor (the input successor
covers fences that FIOM can extend to memory reads), while AMOs already
interlock younger loads through `older_amo_dep`. The ROB retires these fences
and acquire atomics only after older instructions and committed stores have
completed.

For every live LQ entry, `fence_hold_d` compares its tag with that fence's
tag relative to the ROB head. It joins the AMO and vector holds in
`issue_block_q`. An address can arrive while blocked. Even if it stages
on the first valid cycle, the hold applies at the first SQ check and the
entry gives up the stage without launching, forwarding or taking an L0
hit. After retirement or recovery removes the last older fence, the hold
clears at the next edge. A younger fence cannot block an older load.

### Older-AMO fence

An AMO's write is invisible to SQ disambiguation (AMOs allocate no SQ entry),
so the LQ orders younger loads behind pending AMOs itself. Each entry has a
registered dependency row: the entries holding AMOs that are older than it by
ROB tag and have not finished their write. The row is built from ROB tags when
the entry becomes valid, and an AMO's column clears when its write completes.
Ring position cannot replace this: holes are reused, so a younger load can sit
ahead of an older AMO in ring order and would read memory before the AMO wrote
it.

A freed or flushed entry's row and column clear during the cycle the entry
spends invalid, and allocation never reuses an entry on the edge that frees
it, so no stale dependency reaches a new load. A fenced load cannot launch,
forward or hit the L0, and if it is staged it gives up the staging register
(`older_amo_write_pending`) so the AMO can reach the memory port.

### Vector range holds

Vector loads and stores do not pass through the LQ or SQ; the vector unit's
memory table lists them in program order with the physical range each one
touches (up to two pages, as 32-byte sector spans), or an unknown range until
it is computed. [`vec_hold_rows.sv`](../../vector/vec_hold_rows.sv) gives each LQ
entry a second row: the table entries older than it, built in the entry's first
valid cycle like the AMO row (retired table entries count as older without a
tag compare), and cleared bit by bit as table entries finish. An entry is held
while a row entry is live and its range is unknown, the entry's own address is
unknown, or the two ranges share a sector; LRs, AMOs and NC/IO loads are held
by every older live entry. NC/IO aliases may carry a different PPN from the
cached backing address. The address update captures `is_mmio` before the
registered overlap becomes usable, so the unknown-address hold covers that
transition. Younger vector entries never cause the hold. The hold joins
the older-AMO hold and the fence/acquire hold in one registered per-entry block,
`issue_block_q`, which the issue selector reads in place of the AMO block
(including for the ROB-head entry, since a retired vector store can still be
writing) and which releases a staged entry like the AMO fence does. With the
table idle the hold is always 0.

## Coherent memory interface

The LQ supplies request kind, size and ROB tag to the coherent L1D. Cached
AMOs require effective ROB-head protection before launch. Arming checks the
staged translation, PMA and alignment results independently of that protection.
Address faults complete through the exception path without arming ownership.
Simulation assertions check the captured exception's ROB tag at trap entry.
An atomic fault can release its context only after local or home ownership ends. LR
records its exact physical address and W/D size with a 32-byte reservation set. An ordinary
store or AMO write to that set, or a matching cut, clears the reservation.
A successful cached SC clears it when its tagged write completes. A precise
uncached SC that passes the reservation check clears it on the SQ write
snoop before B and retirement. An SC returning failure clears it at commit
(`i_sc_clear_reservation`), as does an uncached SC on the legacy path.
The delayed-response suppression flag prevents an invalidated LR from
recreating the reservation.

The local cut hold blocks L0 hits, forwarding and memory-read launch during
capture. Returned-load observations remain replayable after their LQ rows
are released. Eight registered L1D holds name the pending store records,
or a selected atomic while the store records are empty. Matching loads
that cannot try a local result are parked until a holder changes. Other
rows remain eligible for issue.

## DMA coherence

A DMA agent below the L1D can write memory the core is reading. The wrapper's
[`lq_coherence_port.sv`](../tomasulo_wrapper/coherence/lq_coherence_port.sv)
has three reusable entries (`riscv_pkg::DmaCoherenceLocks`), but the current
hart uses slot 0 for one coordinated invalidation at a time: the L1D's
invalidation cut clears L0 copies and reservations and marks affected loads
for replay before the L1D acknowledges the home. The
[cache library](../../../../lib/cache/README.md) describes the whole write
sequence. The LQ's part, all on 32-byte lines:

- Admission. The port records the L1D's invalidation cut. The wrapper ties
  the port's LQ busy-query and SC-window inputs low; the home orders DMA
  with LR, AMO and SC requests by sector. `o_coh_query_held` reports
  whether the LQ holds anything for the admitted line: an L0 entry at one
  of its dword indices, a cached load or a reservation on it. With nothing
  held and no live observation, the port answers clean and the L1D skips
  the invalidation.
- Launch hold. A staged AMO or LR on an admitted line does not launch until
  the line is released (`i_coh_block_*`). The admitted-line comparison is
  registered, so a newly staged AMO or LR also waits a cycle for its own
  compare. `i_coh_admit_pulse` holds every staged AMO or LR while an admission
  answer is presented and for a cycle after it fires. The home orders a DMA
  write to the same sector before or after the atomic.
- Invalidation (`i_coh_inval_*`). The LQ clears the line's four L0 entries,
  stops in-flight cached loads of the line from filling and in-flight LRs from
  setting a reservation, and clears a matching reservation. It does not
  squash in-flight loads: reading memory before the DMA write is a legal
  order.
- Observation (`o_coh_observe_*`). Each load in the cached region that hits
  the L0, forwards, or launches (AMOs excluded) reports its ROB tag and
  address, and the port keeps it until the load retires or is flushed. If a
  DMA write then invalidates the line, the ROB replays the load from the head
  (a restart at its own PC, with no architectural side effect). A younger load
  that read the line before the DMA write therefore never retires after an
  older load that read it afterwards, which gives FENCE, acquire and
  same-address ordering without serializing loads.

## Flushes

| | Partial flush (`i_flush_en`, `i_flush_tag`) | Full flush (`i_flush_all`) |
|---|---|---|
| Source | Early branch recovery | Trap, xRET, FENCE-class recovery, or a branch recovered at commit |
| Entries, staged load, `cdb_stage` | Those younger than the flush tag are dropped | All dropped |
| Fast-tier load in flight | If killed, its response is drained, now or later (`drop_mem_response_pending`) | Still parked in the router: canceled, nothing owed. Accepted: response drained, now or later |
| Cached slots | Killed ones drop-marked | All drop-marked, except one still parked in the router, which is freed |
| Reservation | Kept | Cleared, except for a branch recovered at commit (`i_full_flush` low) |
| L0 | Kept | Kept; a response on this cycle does not fill |

In the core, `i_flush_en` is the registered early-recovery pulse. It matches
the architectural partial flush except on full-flush cycles, so `i_flush_all`
must take priority over `i_flush_en` everywhere. Address updates are not
flush-gated either: one that arrives on a flush cycle may write an entry's
address payload, but the same edge clears or blocks the entry's control state.

## Completion

Results leave through `cdb_stage`, a one-entry register in front of the MEM
CDB adapter (`o_fu_complete`, advanced by `i_result_accepted`). A memory
response, L0 hit or forwarded value goes straight into it when it is free and
the selector is not filling it, and the entry frees at once; otherwise the
result waits in the data RAM. An AMO that does not fault completes through the
data RAM, and nothing enters `cdb_stage` on a partial-flush cycle. When
several results are ready, `cdb_stage` takes a queued completion first, then
a memory response, a fault, an SQ forward, and an L0 hit.
The payload mux prepares its nonresponse fault arm independently of the
response decision, then selects a response at the final mux unless a queued
completion has priority. This preserves the same capture edge and result.

The early issue tags advance on the same capture edge. They combine queued
results, responses, faults and forwards independently of the L0 lookup.
A hit can then enable capture directly when the stage is ready and the
staged load is eligible.

The completion-valid output is the stage-valid bit gated by `!i_flush_en`.
Outside a partial flush, an available stage sets valid for either a queued
result or a bypass.
Only the payload and entry release need the winner. This keeps the late
L0 hit out of the priority chain for the valid bit. A stalled stage
holds its result unless a flush discards it.
Partial-flush tag comparisons determine whether the staged result is discarded.
The wrapper's CDB arbiter suppresses full-flush broadcasts.

Bypass eligibility combines response, fault, forwarding and hit sources
independently of payload priority. Entry release applies completion readiness
and queued-result priority after comparing each completion index. With
`FROST_XILINX_PRIMS`, the source summary and each entry's release use one LUT5.
Allocation has priority over freeing, and reset and full flush clear every
valid bit.
Cached response slots each qualify their live entry and AMO kind before
response selection. The uncached tracker supplies its own qualification.

Bypass payloads use the staged address-fault and
forwarding predicates before cut and sector holds. Staged-load capture applies
those holds; responses and queued completions use their own eligibility.
Value, exception and cause match the qualified selections whenever the
completion stage captures them. The coherent cause selection combines queued
completion and bypass causes before the stage capture enable.

A load that faults (misaligned when `i_trap_misaligned_accesses` is set,
outside the physical memory map, an AMO or LR to the device quadrant, or with
a fault the data MMU parked on the entry) never reaches memory. It completes
from the staging register with its cause (a store/AMO cause for an AMO) and
the faulting address, which becomes the trap value. A parked fault takes
priority. The data MMU checks page permissions before physical access
permissions. In Bare and translated accesses alike, an access
fault (cause 5, or 7 for an AMO) takes priority over misalignment.

With `MEM_RESPONSE_ERRORS=1`, a failed R response completes its matching load
with cause 5, or cause 7 for an AMO. It neither installs L0 data, establishes
an LR reservation nor launches an AMO write. Failed AMO writes also report
cause 7. The entry stores only the physical address, so the completion's value
is zero and `o_fu_complete_bus_error` marks it; the wrapper supplies the
virtual address for the trap value (see the
[wrapper](../tomasulo_wrapper/README.md)). Responses for flushed owners drain
without faulting a newer instruction.

## Storage

What the parallel scans and flushes read at once is in flip-flops: control
bits, ROB tag, size, and a 4-bit AMO operation code (encoding the nine AMO
operations one-to-one). The code is written one cycle after allocation, always
before the AMO can launch (checked in simulation). The address and the AMO
`rs2` operand are in LUTRAM, read only after `lq_addr_valid` is set; the
address CAM matches ROB tags, not addresses. Results are in one `ValW`-bit LUTRAM
with two write ports (memory responses on port 0; L0 hits, forwarded values
and AMO completions on port 1), so a response for one load and a hit for the
next can land in the same cycle. A dword load stores the whole beat, other
loads the value `load_unit` extracted and sign- or zero-extended (FLH/FLW
their raw halfword/word). FLH and FLW results are NaN-boxed at every CDB
path, including store forwarding and the L0 and memory response bypasses.

With RVY, a capability load takes the full granule and stored tag from
memory or a forwarding store. Each source applies its own load authority
before the result can bypass or enter the RAM. AMOSWAP.Y retains that
register value until its write completes. An active AMO owns the second
RAM port throughout the wait. The wide result and address are selected
in advance, and only the acknowledgement enables the write. On that
edge AMOSWAP.Y invalidates the whole L0 block to cover both dwords.
The block decoder uses the swap address while the store tag RAM
continues to read the SQ address.

Applying the load rules at the two sources keeps the register format
identical on the immediate and queued paths without delaying a scalar
load. Address faults and bus errors carry scalar values.

## Performance counters

The LQ drives `o_l0_hit`, `o_l0_fill`, `o_mem_outstanding` (a live fast
request or an occupied cached slot), and diagnostics about the load at the
ROB head. The wrapper's counters split the ROB's `head_wait_mem_load` cycles
into a request in flight, address pending, SQ disambiguation, bus blocked
(with finer causes below it), waiting for the CDB, and already out of the LQ.
See the [counter reference](../../cpu_ooo/perf/README.md).

## Verification

The `load_queue` cocotb suite tests the queue in isolation,
`load_queue_no_prepare_busy` reruns it with `PREPARE_LOAD_WHILE_BUSY=0`, and
`load_queue_sq_forward` with `ENABLE_SQ_FORWARD_FAST_PATH=1`, as in the core,
and `load_queue_probe_launch` with that and `PROBE_LAUNCH=1`.
Random low-BRAM traffic checks occupancy across flushes, request addresses
and sizes, and the completing tags and extended values against the model.
`lq_l0_cache_8`, `lq_l0_cache_128`, `lq_l0_cache_256` and `lq_l0_cache_512`
test the L0 alone, including a tag-blind `cbo.zero` block clear against every
word's concurrent lookup and fill. The eight-word case covers an L0 whose
entire capacity is one zero block, and
`lq_stale_slot_probe` is a full-core program that drives two partial flushes
and ROB-tag reuse against slow, reordered DDR responses.

The `coherent_cpu_faults` interrupt sweeps count AXI read handshakes while
moving an interrupt one cycle at a time across scalar IO and NC loads.
They check that IO reads occur once and NC memory reads replay when
interrupted before retirement. The formal handoff check restricts MMIO
to the ROB head, and the probe excludes MMIO. ABC BMC3 checks 12 frames
with CaDiCaL for the default, probe, and core-configuration queue tasks,
and with Glucose for the split AMO tasks.

`tomasulo_coherence`, `data_mem_request_router` and the other wrapper and
router tests check connected handshakes. Simulation assertions check cached-slot
identity, AMO write stability, the device-read shield, registered ROB-head-relative
age order and oldest-eligible Phase A/B selection (with no entry eligible in
its first valid cycle), and that every launched
load other than an AMO stays tracked (by the fast tracker or a cached slot)
until its data is valid or a flush removes it. In coverage builds,
[cover points](../../../../../../tests/README.md#cover-points) count corner
cases such as a DMA write that cancels the LR reservation or hits a load in
flight, the ROB-head load or an older non-head load evicting a younger staged
load, and non-head memory or CDB selection picking an older load at a higher
physical slot than a younger eligible load. The L0's cover
points count a response fill that coincides with a DMA or AMO invalidation,
and a store update that takes the RAM port from a fill at another index.

Formally, `load_queue` checks queue invariants from reset, its `bmc_age_order`
task (with `F_LQ_AGE_ORDER_PROOF`) checks registered-age order, first-cycle
ineligibility, and oldest-eligible Phase A/B selection, and its
`bmc_probe_launch` and `cover_probe_launch` tasks repeat the queue checks with
`PROBE_LAUNCH=1`: a dropped response reaches neither the LQ data, the CDB
stage nor the L0, each verdict keeps or drops the read as above,
`p_probe_block_inval_no_launch` and `p_probe_zero_twin_no_launch` pin the
global `cbo.zero` pending-twin and block-invalidation hold, with sole-blocker
covers for the pending twin, post-flush hold, block invalidation, and
release-then-launch; the independent check of the L1D contract remains
`p_zero_pending_twin_no_read_req` in `coherence_l1d.sv`. Covers also reach a
launch followed by a forward, a keep, a block and relaunch, a replaced stage, a
response in the verdict cycle, a store accepted on the launch edge, a non-head
older load evicting a younger staged load, and non-head memory and CDB
selection picking an older load at a higher physical slot than a younger
eligible load.
`coherent_cpu` repeats all five unbounded `coh_lq_*` prove tasks with
`PROBE_LAUNCH=1`. `lq_sq_commit_window` checks loads around a store's registered
commit with the production SQ, a buffered or direct drain and a modeled
L1D. Each scalar task has a matching `rvy_hybrid_` task. The hybrid BMCs
check both dwords and the tag at the SQ output and follow a byte from
either half of a capability store to a scalar load. The exclusion check
must see each store's beat until its bytes are in an L1D record.
`coherence_store_boundary` checks composed SQ, router, L1D,
and LQ ordering with `PROBE_LAUNCH=1` and decoupled `store_ack`
(`bmc_load_same_probe_launch`, `bmc_probe_kept_other_flow`,
`bmc_probe_kept_other_value`, `bmc_probe_kept_same`, and
`cover_probe_kept_{other,same}`). The other-sector flow and load-value tasks
partition the original 23 assertions at depth 80 without assuming one
another's results. `tests/test_probe_launch_mutations.py`
registers four negative controls covering the twin hold, flush persistence,
one-cycle-late SQ probe, and `push_prev_q` sector hold.
`load_queue_amo_compute` the AMO datapath with no reset or admission
assumptions, `lq_l0_cache` the L0, and the small `lq_*` targets each prove one
optimized structure equal to its reference form.

```bash
./scripts/frost.py cocotb load_queue
./scripts/frost.py formal --target load_queue
```

See the [test runner](../../../../../../tests/README.md) and the
[formal guide](../../../../../../formal/README.md) for commands, scope and
assumptions.

A cached response coincident with a `cbo.zero` block invalidation suppresses
both the L0 RAM fill write and its valid bit for every dword in the block.
`test_cached_response_with_zero_block_does_not_fill_l0` exercises all eight
positions and verifies that a response from the adjacent block still fills.
