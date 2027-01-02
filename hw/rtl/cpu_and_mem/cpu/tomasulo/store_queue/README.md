# Store Queue

The SQ holds stores from dispatch until their in-order acknowledgement. It
has sixteen entries (`riscv_pkg::SqDepth`) and two allocation ports. Stores
write cached memory after commit, in program order. With `PRECISE_UNCACHED=1`
(as in `cpu_top`), Device and strict uncached stores execute at the ROB head
with the interrupt and debug shield armed, and retire only after the AXI B
response. While an interrupt take is armed, cpu_ooo keeps that shield from
rising for a new precise store; during the registered drain wait before the take
arms (as well as while armed), a deferred SC cannot acquire the store-side
device shield either. An SC previously admitted under the atomic shield can
still acquire or retain the store-side shield, start its precise store, and
finish before the take. `CACHE_NORMAL_MEMORY=1` permits ordinary stores to the
configured Normal read-cache region to commit before draining as narrow
write-through transactions. SC and debug-page stores remain precise. The SQ also answers
the load queue's store-to-load forwarding checks.

After allocation, a cached or buffered write-through entry receives its
address and data, commits, writes memory and frees. A precise entry waits
at the ROB head, writes memory, then sends
a successful or faulting completion to the ROB; it never launches speculatively.

## Store-to-load forwarding

Unless the [load queue](../load_queue/README.md#staging-and-the-sq-check)
has already ruled out overlap, it probes the SQ for older stores at the
load address. With probe launch enabled, an eligible cached load can
start its read alongside the probe and the verdict decides whether to
keep it.

For the advance check, each live slot supplies the registered address bits
`[8:3]` and whether they identify a single, naturally aligned beat. Unknown,
conditional, Device, misaligned and block stores veto exclusion. Sent and
committed slots count until they leave the queue. After a gap in validity,
the slot's next store is younger than a load that tracked the previous
owner. The advance check uses the live slots sampled at the prior edge.
The write buffer names the beats of the stores that have left the queue
(see [Loads](#write-buffer)).

The scan in [`sq_forwarding_unit.sv`](sq_forwarding_unit.sv) follows the
[data-tier bus contract](../../../../README.md#data-tier-bus-contract).
Two scalar accesses conflict when they fall in the same aligned dword
and their byte masks intersect.

With RVY the scan compares the block address once per entry and uses the
low six bits to determine overlap within it. If either access transfers a
capability, both dwords of its 16-byte granule conflict. Only a capability
store can forward a capability load, including the stored tag. A scalar
store to either half makes the capability load wait for memory. A scalar
load also waits behind a capability store.

Scalar loads take their bytes from the shifted low dword. A capability
store is aligned to a granule. The forwarding unit takes its high dword
and tag directly from the same RAM row alongside the aligned low dword.
The winning store and the permission to forward are the same for both.

| Outcome | When | The load then |
|---------|------|---------------|
| Forward | The newest conflicting older store covers every byte the load reads and has its data | Takes the store's aligned-dword image and extracts its bytes, as for a memory response |
| Wait | That store covers only some of the bytes or has no data yet, or an older store's address is unknown | Checks again later |
| No conflict | No older store overlaps | Reads the L0 cache or memory |

The result is registered: the LQ sees it one cycle after presenting the
check (`i_sq_check_capture_valid`). The forwarding unit registers the winning
slot index and byte offset, and `store_queue` reads the raw payload from its
distributed-RAM forwarding copy (`u_sq_data_fwd`) during the LQ consume cycle.

Two ordering rules decide which stores count:

- A store is older than the load by ROB-tag age, and a committed store is
  always older.
- Among conflicting stores, the newest is decided by ring position (allocation
  order), not by ROB-tag age. A committed store can still be waiting to drain
  after its ROB tag has been reused, and tag age would then rank it newest and
  forward stale data.

Ring position needs no age comparison: every entry below the ring head was
allocated after every entry at or above it, and within each half a higher
index is newer. The unit therefore takes the highest-index conflict below the
head when there is one and the highest-index conflict at or above the head
otherwise, two fixed-priority picks formed in parallel from the conflict mask
and the registered head.

MMIO stores and store-conditionals never forward. An SC can fail and write
nothing, so a load behind it waits for the SC to drain and then reads memory.
A cbo.zero entry conflicts with every load in its 64-byte block, whatever
the load's bytes, and never forwards: the load waits until the block's write
frees the entry, then reads the zeros from memory. A younger store
covering the load still forwards over the older block. A Zicbom entry
(`cbo.clean`, `cbo.flush`, `cbo.inval`) takes the same block conflict, so a
younger load of its block waits until the entry frees, even where a store
between them covers the load. The comparisons with the load and with older
vector ranges use the physical DDR block through cacheable, NC and IO mappings.

On a full-flush cycle the scan can treat a squashed store's commit as visible.
This is harmless because the LQ discards any forwarding result captured on a
full-flush cycle (see the [load queue](../load_queue/README.md)). Committed-state
tracking uses the flush-masked commit pulses.

## Allocation and capacity

Stores always allocate at the tail: slot 1, or slot 2 on its own, takes the
tail entry, and slot 2 takes the next one when both slots allocate. Ring order
is therefore program order. The SQ never refills a hole left by a discarded
SC, because a younger store would then drain before an older one. The hole
holds its capacity until the head passes it.

Dispatch uses the registered `o_dispatch_full` and `o_dispatch_full_for_2`
flags. They count this cycle's allocations but give no credit for this cycle's
drains, flushes, or SC discards, so they err only on the side of stalling;
early credit would let dispatch send a store the SQ cannot accept. `o_full`
and `o_full_for_2` give the exact combinational status, and a pair of per-half
live counters (lower and upper eight entries) drive `o_count` and `o_empty`.
Each counter forms its half's removal from the queue's state and the flush and
tag inputs first; the SC discard and the write completion apply next, and the
registered commit pulses last.

Addresses arrive from the early-address pipeline or from MEM_RS issue, and
data from MEM_RS issue, matched to entries by ROB tag. Each early-address slot
supplies two identical address copies, one for the lower half of the queue
(`i_early_addr_update*.address`) and one for the upper half
(`i_early_addr_hi*`). Each unresolved entry selects its own address source.
A MEM_RS issue and both early slots can update three different entries on the
same edge, regardless of their ring positions. When sources target the same
entry, MEM_RS issue wins, followed by early slot 1 and early slot 2. Only a
valid packet from the selected source makes the address visible. With translation on,
an early address is captured only together with a successful translation.

A pre-kill DMMU result or a bare store waiting for its RVY bounds check
can write a payload before its valid bit is set. This capture takes the
same priority as issue over a simultaneous early address for the same
entry. It cannot set a valid bit. Acceptance writes any unresolved
payload again and sets its valid bit. Forwarding and the drain read a
payload only after its valid bit is set.

## Draining to memory

A drain cursor points at the oldest entry not yet sent. It launches when that
entry is eligible and has its address and data, and it never skips ahead.
An entry also waits while an older vector memory instruction that overlaps it,
or whose range is not known yet, is still live in the vector unit's memory
table; SC and NC/IO stores wait for every older live one, including a cached
backing range whose PPN differs from the NC/IO alias (the load queue README, "Vector
range holds", describes the rows; the SQ enables `CURSOR_ONLY=1` so every entry
tracks its older-VMT row while sector derivation and range overlap run only for
the drain cursor, and registers the hold before the drain check). The unknown
overlap holds the cursor while its address and `is_mmio` mature; the conservative
NC/IO hold then continues without changing the forwarding address.
Cached and buffered write-through entries require commit. Precise uncached
entries require ROB-head permission and the shield.
Entry, ordering and FIFO checks prepare launch and cursor completion before
coherent store credit arrives. Credit qualifies the cached arm last.
Explicit store credit and precise-store permission enter the final launch and
cursor-completion selection directly; implicit SC credit is prepared separately.
When the SQ writes an entry's address, it records whether the address is
cached and whether it permits write-through. NC and IO mappings of eligible
low BRAM retain write-through permission but exclude concurrent L0 hits. Aligned
power-of-two cached regions use a mask comparison; other maps retain the
general range comparison, including empty or wrapping ranges.
Each entry checks the cursor, commitment and ordering before applying its
address class. The queue reduces the eligible serial and overlapping writes
separately for each completion source. FIFO space, including a slot returned
by a simultaneous completion, qualifies each group once after reduction.
A precise uncommitted entry is uncached and cannot use buffered overlap, so
its permission does not pass through the overlapping launch checks. Shared
ROB-head permission and shield checks qualify the precise arm after its
per-entry decisions have been reduced. Uncached
completion includes the last-beat decision before address classification.
A cached launch advances the drain cursor. Its acknowledgement frees the SQ
entry.
A scalar store uses one 64-bit beat. Sub-dword data is replicated across the
beat and the byte strobe selects the lanes. With RVY, an SY or successful
SC.Y writes both dwords and the tag of one aligned granule. It invalidates
the whole L0 block so the high dword cannot retain stale data. The L1D
zero-write flag stays clear.

A `cbo.zero` entry keeps `rs1` as its address. A cached block launches one
write at the naturally aligned block base with zero data, every strobe set
and `o_coherent_write_zero`.
With the write buffer, its acknowledgement frees the SQ entry before the
buffer sends the block write to the L1D. Without the buffer, the L1D
acknowledges the SQ once it allocates the upper sector record. At the actual
L1D write launch, the block invalidation covers all eight L0 dwords and
clears an LR reservation on either sector. See the
[cache library](../../../../lib/cache/README.md#line-scope-cbozero).
An uncached (BRAM) block drains as eight zero beats with every strobe
set, at the block base plus 0, 8, ... 56. Its entry stays the drain cursor
through all eight launches; each beat takes a completion-FIFO slot and
invalidates its L0 dword, and only the eighth beat's completion frees the
entry. The beat counter prepares its local next value before coherent credit
selects advance or hold. Its fixed-width increment wraps after the eighth
uncached beat; a cached zero write restarts it immediately.
A precise uncached block reports its completion, and any beat's error,
with the eighth response. A Zicbom entry keeps `rs1` and its kind and has no
data: it never becomes data-valid, so the write launch never selects it.
It starts committed, at the drain cursor, not held by an older vector memory
entry over its 64-byte block, with no write in flight or on the bus and no
L1D store record pending, so every older store has installed in the L1D or
completed. With `CMO_HOME` (set when the hart has the coherent hierarchy), a
block in cached DDR goes first to the hart's Zicbom requester (`o_cmo_valid`,
`o_cmo_kind`, `o_cmo_addr`, held until `i_cmo_ready`), and the entry proceeds
on `i_cmo_done`: the home has recalled every L1D copy, written a dirty line to
memory and received its B (clean, flush) or dropped it (inval). A CMO through
an NC or IO mapping names the uncached alias of DDR and acts on the real
block. Any other block (low BRAM, a device window, or every block without
`CMO_HOME`) proceeds one cycle after it starts, as an ordered no-op. The entry
is then marked sent without a write and frees on the next cycle from
registered state, as a completed write does; the next entry drains behind it,
and a second Zicbom entry waits until the first has freed. A flush or inval
pulses the block-wide L0 invalidation at `rs1` on the cycle it frees.
The ROB marks a Zicbom op done at issue wherever its block lies: cached DDR,
low BRAM or a device window. The write outputs are registered,
including `is_cached` for cached routing and `is_mmio` for Device bus
attributes. An NC or IO store to low BRAM also sets `is_mmio`. The router
uses the physical address to select the local BRAM byte lanes. `o_mem_write_buffered` identifies
an ordinary Normal store that permits concurrent L0 hits. The wrapper uses
the registered write-through permission and SC flag to identify retired
uncached stores for AXI error handling. This includes NC and IO mappings
of write-through memory, which exclude concurrent L0 hits. On direct writes
the SQ supplies the L0 address and registers its write-through PMA with it.
Normal SC uses the same L0 byte strobes as an ordinary store. With
`PRECISE_UNCACHED=1` it launches alone at the ROB head. The wrapper saves
its physical address at launch. The first cycle of a precise error result
arms a one-cycle delayed L0 invalidation in the load queue. Holding the
result for the MEM adapter does not repeat the clear. The SC still blocks
younger retirement. Cached writes absorbed by the buffer update or
invalidate L0 at the buffer's drain launch.

With `PRECISE_UNCACHED=0`, plain BRAM stores complete one
cycle after launch with up to two writes in flight. In `cpu_top`, every
Normal/Device store keeps its SQ entry until B. A precise store's
SLVERR/DECERR becomes cause 7, whose trap value, the store's virtual
address, the wrapper supplies; successful SC completion is likewise delayed
until B. If a retired write-through store fails, the adapter retains
ownership and raises the tile's fatal indication. The same applies to
retired stores through Svpbmt NC and IO mappings of low BRAM, whose
transfers carry Device attributes. Completions carry no tag,
so the memory side must return them in launch order: each one frees the
oldest in-flight write. Up to two plain cached writes may be in flight.
Each acknowledgement arrives in order on the cycle after the buffer takes
the write or, on the direct path, after the L1D accepts it. A cached SC,
cached `cbo.zero` or MMIO store launches alone, and later SQ writes wait
for its acknowledgement. The buffer drains independently after accepting
ordinary cached stores.
The in-flight class resolves completion of the previous write before launch
credit arrives. A new launch selects its class last and takes priority over
a simultaneous completion, without adding state or cycles.
Launching the last write for an entry or draining a Zicbom operation sets
the sent bit at the drain cursor. Either takes priority over an allocation
that clears the previous owner's sent bit on the same edge.

With the write buffer enabled, the SQ registers the write pulse, cached
flag and sector address separately for the router on the original launch
edge. The local outputs still serve the buffer. A drain replaces the same
fields together with the rest of its packet.

Each cached write carries `o_coherent_write_more` when another unsent
plain store waits behind it. The SQ registers `o_coherent_next_same` when
its next committed cached plain store matches the sector of its last plain
cached write. On the direct path the L1D uses these hints for gathering and
combining credit. With the write buffer, the L1D uses the hints from the
buffer's drain stream. See the
[cache library](../../../../lib/cache/README.md#full-line-stores).
The sector match runs per entry in parallel with the cursor scan and, for an
aligned power-of-two cached region, compares only the sector offset bits within
the cached region. The post-launch scan selects the first valid unsent entry
other than the cursor. If the scan is empty, the head can contribute only when
allocation clears its sent bit. Without a launch the queue can also keep its
current cursor. The head and allocation tests run alongside the sector
comparison. Dispatch valids apply next, and the write launch selects last.

A plain cached write is acknowledged when the write buffer takes it, or
when a direct write reaches one of the L1D's eight ordered sector records.
L1D credit permits further drains while accepted bytes await installation.
The committed-store status includes pending work in the buffer and the L1D
for fences, Device accesses, traps and serializers. Uncached writes and SC
wait for those stores. A cached SC carries its selected ROB tag and
completes after the conditional cache update. The selected context blocks
younger retirement through that write, including flush-producing
instructions.

An SQ entry stays visible to forwarding until the acknowledgement. After
handoff, the buffer and L1D preserve load ordering.

## Write buffer

When `CACHE_NORMAL_MEMORY` and `CMO_HOME` are enabled and
`riscv_pkg::NormalStoreWbuf` is set, the wrapper can send committed stores
through the coalescing [write buffer](store_wbuf.sv). The buffer holds
bytes pending handoff to L1D, which acquires coherence permissions.

At reset the buffer owns the cached write port. Each retired FENCE ends
an interval and resets its counters. The route changes only if the interval
had eligible stores, the SQ and buffer are empty and no write is pending.
When choosing a route, the wrapper selects the direct SQ path for fewer than
16 eligible stores, a vector configuration commit, or a cycle with a
retired vector memory operation in flight during that interval. A stream of
16 or more eligible stores with only register arithmetic on the vector unit
selects the buffered route.

The direct path avoids waiting for the last sector to close before a fence
or a vector memory operation.
It uses L1D credit, SQ lookahead, L1D completion and SQ invalidation. The
buffer sees neither a request nor a response and passes the SQ payload
through its idle drain mux. The wrapper enables the write port for a
registered drain or an SQ write that goes direct or cannot be absorbed.
Only buffered intervals use the following absorption and drain rules.

- **Absorb.** The buffer acknowledges a cached plain store or cached
  `cbo.zero` to the SQ one cycle after absorption. This frees the SQ entry
  and preserves in-order completion and two-write overlap. The SQ's
  cached-write credit becomes the buffer's room. An absorbed write uses no
  data-port cycle, so an independent load can still launch or hit the L0.
- **Entries.** Four entries in program order, each one 32-byte L1D sector
  (a zero entry: one 64-byte block). A plain store merges into the youngest
  entry when that entry is of the same sector, unsealed and not a zero entry;
  otherwise it allocates at the tail. Byte masks keep the latest value of
  each byte. With RVY, each dword prepares its data and strobes beside
  the sector match. A capability writes both halves of one granule.
  Allocation replaces the masks. Merging updates just the selected bytes.
- **Drain.** The oldest unsent entry writes one dword per cycle (the 64-bit
  beat and strobe of the data-tier bus) under the L1D's store credit, with at
  most two writes outstanding; a zero entry writes its block alone, with
  `o_coherent_write_zero`, and nothing follows until its done. If the L1D
  records are full, the zero waits for twin allocation before the L1D
  acknowledges it. The buffer keeps the entry pending throughout. The first write
  seals the entry, and the entry frees on the L1D's done for its last write.
  `o_coherent_write_more` and `o_coherent_next_same` describe the buffer's
  next write. The youngest entry stays open while stores still merge into it
  (normally four idle cycles). A 32-bit mask records which bytes have
  received byte stores in the current sector. A repeated byte gets five
  idle cycles to allow another merge. A first write to any other byte
  still gets four. A retired fence, a sector change, a wider write or
  a pass-through write clears the history. Age and demand overrides are
  unchanged. The buffer yields for a cycle after a staged load
  found the port busy (`o_mem_launch_blocked`), unless there are at least
  three entries or a forced drain. A 16-cycle wait, a load waiting on the
  buffer, or an uncached store, SC or Zicbom waiting at the SQ cursor forces
  even an open youngest entry to drain when the port allows it. Each drain
  carries its own registered L0 index bits and write-through permission.
  For direct writes, the SQ registers the write-through permission and
  derives the index bits from the registered address.
- **Pass-through.** SC, MMIO, uncached and Svpbmt NC/IO writes go straight to
  the router. The buffer's valid entries join the L1D's store records in the
  SQ's `i_coherent_store_pending`, so those writes launch only with the buffer
  empty, and committed-empty, and with it every fence, trap, SC, AMO, LR,
  Zicbom, device and vector ordering rule, also waits for the buffer.
- **Loads.** The buffer answers the LQ's `sq_check` beside the SQ, registered:
  a plain entry holding one of the load's bytes, or a zero entry of its block,
  conflicts; the newest conflicting entry forwards when it is plain and
  covers the load's bytes, otherwise the load waits. A check captured while
  an overlapping store is absorbed also reports a match, without forwarding;
  the load checks again after that store becomes a buffer entry. This closes
  the capture-cycle gap before the deferred L0 invalidation. The SQ's result wins
  when it matches, since its stores are younger. A load of other bytes of a
  buffered dword can hit the L0 or read the L1D, whose beat can hold the
  dword's old bytes. `o_fill_veto` keeps that beat out of the L0: it is high
  in every cycle in which an entry holds, or the buffer absorbs, any byte of
  the checked dword (for a zero, its block), and the LQ records it with the
  read's launch. An entry vetoes until the L1D's done, after its drain wrote
  the L0. A store is visible to loads in the SQ until the cycle after its
  write. The buffer holds the store from that cycle until the L1D's done,
  after which the L1D's sector record holds the sector.
- **Probe shortcuts.** A load skips both checks when the SQ and the buffer are
  empty, or when neither holds its beat. For the second case the buffer drives
  two registered 16-bit sets, the values of address bits `[6:3]` and
  `{[8:7],[5:4]}` over every buffered dword (`o_exclude_present_a` and
  `o_exclude_present_b`), and a veto (`o_exclude_block`) that stays up while a
  zero entry is held, because the sets name only the low sector of its block.
  The sets follow the entries by one cycle, both for a new entry and for a
  merge that adds a dword. The SQ still holds a store in the cycle after its
  absorption, so the load's sampled dependencies include the store until
  the buffer's sets name it.
  In every other cycle with a low veto, a beat missing from either set is not
  buffered. A beat leaves the sets one cycle after its entry frees.
- **RVY capability lanes.** With RVY each entry also holds a capability lane
  and a tag for each 16-byte granule of its sector. An absorbed capability
  store fills both dwords of its granule and sets the lane with the tag to
  store; a scalar store merged into the granule clears the lane, so the
  granule drains as plain dwords and the L1D clears its tag. A granule with
  its lane set drains as one capability write (both dwords and the tag, the
  shape of the SQ's own capability store) and pulses a block invalidation.
  A capability load conflicts with any entry holding a byte of its granule
  and forwards only from a set lane; a scalar load forwards bytes as above.

Store order is program order between entries. Within one sector entry, the
dwords drain back to back with `o_coherent_next_same`, normally into one L1D
record; if the L1D seals the record between two of them, two stores to
different dwords of the sector may become visible out of program order, which
RVWMO allows without a fence. A DMA probe acts on the L1D only: like a
committed SQ store, a buffered store performs later and is ordered after the
DMA access.

## Commit and flush

Cached and buffered write-through stores commit through two ports, one per
ROB commit slot. Precise uncached stores report completion before retirement
and free their SQ owner after B. Commit slot 2 can carry a plain store,
`cbo.zero` or Zicbom operation. SCs and AMOs retire alone. The committed-empty
base status is a register, with copies for its distant consumers (the ROB,
the trap unit, and the LQ). Each output is qualified with
pending ordinary stores, the selected SC write and the registered cached
write strobe. Each commit port has a combinational copy
(`i_commit_valid_comb*`) that feeds it directly, so the status turns
non-empty at the edge that ends the commit cycle, when the registered commit
arrives, and a fence, SC, trap, or device read never sees an empty committed
queue while a just-committed store is still on its way in.

A partial flush removes uncommitted stores younger than the flush point; the
commit-time recovery flush removes all uncommitted stores. Committed stores
survive both, and the tail moves back over the removed entries one cycle
later. The flush also spares entries that match the registered commit ports,
whose committed bits are not yet set. The core does not depend on that guard:
no store retires in the cycle before either flush, and the ROB never commits
in a flush cycle.

A full flush (trap, xRET, or FENCE-class recovery) empties the SQ. Those events
first wait for committed stores to drain, so no committed write is lost.

Allocation requests in a flush cycle are dropped, as the ROB drops them.
Dispatch can present one on a trap cycle because the front-end kill arrives a
cycle late; accepting it would leave an entry for a ROB tag that was never
allocated. In the following cycle, while the tail moves back, dispatch must
not allocate at all. The SQ does not block this itself; the front end's
refill delay after a flush guarantees it, and a simulation check flags any
violation.

When a store-conditional fails, the ROB signals an SC discard and the SQ drops
the entry without writing memory. The LR reservation lives in the LQ.

## Storage

Control fields are flip-flops, because the address CAM, the forwarding scan,
and flushes read every entry at once. Store data lives in two distributed RAM
copies written together via the same nibble-encoded ROB-tag match index:
`u_sq_data_drain`, read by the drain at `drain_idx_q`, and `u_sq_data_fwd`,
read by the forwarding path at the forwarding unit's registered winning slot
index. The LQ
sends four identical copies of the check address (`i_sq_check_addr` and
`_b`, `_c`, `_d`), each compared against a quarter of the entries (four).

## Verification

The `store_wbuf` cocotb target checks merging, forwarding and per-byte order
against a byte model with variable in-order acknowledgement delays. In every
cycle it also compares the beat sets and the veto for the LQ with the model's
entries. Directed tests check the gather interval after repeated byte writes, a
sector change and a retired fence, and step the sets and the veto through
allocation, merging, a zero block and the last completion. A waiting SQ cursor
forces a drain even when a load is blocked. The test fills both credits, reuses
a credit on the first completion and checks forwarding until a late final
completion.

`formal/store_wbuf.sby` checks a symbolic byte at depths 14 and 20, with
23 assertions and 11 covers within depth 24. The assertions include matching
a load in the absorption cycle. The environment assumes the SQ credit contract
and permits the oldest outstanding beat to complete after any delay. It
excludes pass-through writes. Its `scan_bmc` task compares the load verdict, the
forwarded bytes and `o_fill_veto` with a byte-by-byte walk of the entries over
one edge from any buffer state, and `scan_cover` reaches five scenarios.
With RVY, `rvy_scan_bmc` checks the forwarded tag and the data and mask
of an arbitrary byte after allocation, merging or no write.
`formal/tomasulo_wbuf_fill.sby` runs the real LQ, L0 and buffer in the wrapper
and proves by induction that a cached read launched beside a buffered byte of
its dword never fills the L0, even after the entry is freed.
`formal/store_wbuf_exclusion.sby` proves by unbounded induction, with no
assumption on any input, that both beat sets or the veto name every buffered
dword that a load reads from, except for a write absorbed in the last
cycle. There it models the store's SQ slot.
`formal/lq_sq_commit_window.sby` checks scalar loads around stores with
the real queue. Its `rvy_hybrid_` tasks allow capability stores. Their
bounded checks compare both dwords and the tag at the registered SQ
write and check the byte seen by the load. The hybrid exclusion tasks
count both beats of an absorbed
capability store and cover a read of its high beat before the sets name
it. They also check a capability load with buffered data in the upper
beat alone. Such a load always probes. The real SQ blocks every key for
a capability store.
The `tomasulo_wrapper_wbuf` bench checks forwarding, loads beside a buffered
word and drain ordering with the real SQ, LQ and ROB, including pass-through
SC and MMIO stores, and loads that arrive in each cycle around a store's move
from the SQ to the buffer.

The `store_queue` cocotb target covers two-wide allocation, updates,
forwarding, pipelined drain, flushes, and SC discard. Inline formal properties
check live-count consistency, write prerequisites, in-flight bounds,
forwarding (including an independent capture-time payload reference around
`u_sq_data_fwd`), and that committed stores survive a partial flush.
The nine-cycle `store_queue:rvy_bmc` task checks the unshifted upper bits
from the selected row and the block invalidation for capability writes.
It also checks that no live capability store advertises just one beat.
The `sq_forwarding_unit` target proves the forwarding rule by four-step
induction at eight and sixteen entries (`prove` and `prove_cpu`) and runs
a six-step `cover` at sixteen. With RVY, `rvy_prove` and `rvy_cover` check
the capability forwarding rule at eight entries. The `tree_equiv` task
uses three-step induction to compare the fixed-priority newest pick with
the linear formal selector at the core's `SqDepth`.

See the [test runner](../../../../../../tests/README.md) for commands and the
[formal guide](../../../../../../formal/README.md) for proof scope and assumptions.
