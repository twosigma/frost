# Cache library

The CPU cache hierarchy has a private S/M L1D and L1I above a shared L2
home. The home orders acquisitions by sector, probes the L1D, merges dirty
replies through L2 and orders DMA against CPU accesses. Page-table walks
use the same home. FENCE.I drains committed stores, invalidates L1I and waits
for instruction-copy writes before flushing fetch buffers and refetching.
Refills obtain dirty private data through home probes.

The library also contains a generic nonblocking line cache, line arbiters,
size adapters, an AXI bridge and a behavioral memory model. Component
benches compose these modules independently of the CPU hierarchy.

| File | Role |
|------|------|
| `coherent_hart_cache.sv` | CPU private L1D and L1I, instruction and walker bridges, and maintenance arbitration |
| `coherence_cmo_agent.sv` | Sends a Zicbom operation to each home line in a 64-byte block and signals completion after the final release |
| `coherence_l1d.sv` | MSI data cache with probes, tagged reads and eight ordered store records |
| `coherence_l1d_page_filter.sv` | Counting page filter that answers snapshots and victim recalls for absent pages without an array lookup |
| `coherence_home.sv` | Shared L2 home with sector ordering, dirty-data merge, configurable fills, lookup-only Prefetch service and streaming DMA placement |
| `coherence_dma_ingress.sv` | Independent request lifetimes, read responses after grant and write responses after release, for the SoC's DMA port and a hart's line client |
| `frost_cache.sv` | Generic line cache, used by the CPU L1I and the component hierarchy benches |
| `frost_hart_cache.sv` | Private caches in the line-cache component hierarchy: the L1D and the L1I, the walker port's coherence sequencer, the probe injection register that the walker and DMA probes share into the L1D, and `fence.i` sequencing |
| `frost_cluster_cache.sv` | Shared level in the line-cache component hierarchy: the L1D, walker, L1I, and DMA ports and the stream prefetcher over the arbiter tree, the DMA coherence sequencer, the line-size adapter, and the L2 |
| `frost_cache_hierarchy.sv` | Component hierarchy for the line-cache unit benches |
| `line_size_adapter.sv` | Places each L1-line request in its sector of a wider L2 line and returns that sector of the response; an outstanding-transaction table holds each request's sector by id |
| `line_port_arbiter.sv` | N:1 tagged arbiter: fixed priority by port index, optional starvation bound, port index prefixed to ids |
| `dma_coherence_sequencer.sv` | Takes each DMA request through the L1D, and each DMA write through the load queue as well, before it reaches the L2 |
| `walker_coherence_sequencer.sv` | Probes the L1D before each page-table walk read reaches the L2; one read in flight |
| `l2_stream_prefetcher.sv` | Reads ahead of ascending L2 line streams. The component hierarchy has one table and the coherent agent has two. Only confirmed vector streams can cross pages |
| `coherence_prefetch_agent.sv` | The coherent home's source 3: two stream tables, for the hart's data requests and its instruction refills, choose lines that Prefetch requests read into the L2 through four request endpoints |
| `coherence_prefetch_pause.sv` | Holds new prefetch requests while DMA is offered or outstanding and for seven idle cycles after |
| `line_port_axi_bridge.sv` | Line port to single-beat AXI4 master; line ids become AXI ids, and each response carries the error bit of its RRESP or BRESP. The NIC's DMA master is one |
| [`axi_behavioral_memory.sv`](../../../sim/axi_behavioral_memory.sv) | Simulation-only DDR model: concurrent transactions, latency and jitter settings, optional out-of-order completion, and injected error responses |
| `cache_perf_pkg.sv` | Per-cache access, hit, miss, writeback, refill and identified-prefetch pulses. L1D tracks hit-path hits, hit-under-miss, outstanding misses, two stall classes and would-skip, skipped and forced probes. A component L2 records writes that fetch a missing line or wait on a read of that line. The coherence home leaves the write/read-wait fields zero. |
| `*_test_harness.sv` | cocotb tops: line-cache hierarchy + bridge + memory (with a bench-paced hold on the bridge), arbiter + bridge + memory, and coherence endpoint, cluster, prefetch and reader harnesses |

## Line protocol

In the line-port hierarchy, each port between the CPU-side adapters and the
AXI bridge carries one line per transaction with a transaction id. In the
default geometry, lines are 32 bytes down to the line-size adapter and
64 bytes from there to the bridge (`LINE_BYTES` below):

```
request:  valid  ready  write  addr[ADDR_WIDTH]  wdata[8*LINE_BYTES]  wstrb[LINE_BYTES]  id[ID_BITS]  maintenance
response: valid  id[ID_BITS]  rdata[8*LINE_BYTES]  error
```

- A request fires on a cycle with `req_valid && req_ready`, and the slave
  captures the payload then. Slaves act only on the fire, so a master may
  change or withdraw a request that has not fired. `addr` is a full byte
  address, used line-aligned.
- A slave's ready may depend on the presented request. The bridge, for
  example, accepts a read while a write's channels are still busy.
- `resp_valid` is a one-cycle pulse at least one cycle after the fire,
  carrying the request's id. `rdata` is the line for a read and don't-care
  for a write; a write's response is its completion acknowledgement.
- There is no response backpressure. A master issues only what it can sink,
  so every response has somewhere to go.
- A master may have any number of requests in flight, each with an id unique
  among its own in-flight requests. A slave may respond in any order.
- A cache applies requests to the same line in acceptance order: a write
  accepted before a read of the line is visible to the read, and a read
  accepted before a write never sees it. Each cache is the ordering point for
  its level and never relies on the level below to order a read against a
  write. The AXI bridge gives no such order (it can issue a read while an
  earlier write still waits), so same-line ordering is the hierarchy's job.
- Writes carry byte strobes. A write that sets every strobe of the cache's
  line allocates without fetching it. With the default geometry, an L1D
  eviction covers half an L2 line. An L2 that lacks the line fetches it and
  merges the written half (see The L2 line size). A full-line write would
  install even while a probe withholds the line's fills (see Probes), so a
  cache with `NUM_PROBE > 0` must not receive one on its upstream port. In
  the component hierarchy that is the L1D, so callers driving its upstream port
  must not issue full-line writes (limiting writes to partial beats, such as
  8-byte stores).
- `maintenance` exists on cache and arbiter ports, not on the hierarchy's
  upstream ports or the bridge. It marks `fence.i` writeback traffic, which
  lower levels leave out of every performance event. It never changes how a
  request is handled.

Masters do use this freedom: the arbiters re-select among their ports every
cycle, and the walker withdraws a read when its walk is discarded. A new slave
must take no action on a request until it fires.

## Coherent endpoint library

`coherence.f` supplies the channel endpoints and their programmable harness.
`cache.f` supplies the coherent controllers and line-cache components.
The CPU filelists include their ownership and issue-control dependencies.
The endpoints provide transport and ownership bookkeeping for the home
and hart controllers.

`coherence_pkg` defines opcodes, request identity, and home identity ranges.
`FROST_COHERENCE_TYPES(P)` in `coherence_types.svh` declares packed payloads
with physical address width P, from 32 through 56 bits. Fields appear in the
following order, most significant first. Each channel also has one-bit valid
and ready signals. A transfer occurs when both are asserted. Senders hold valid
and every payload bit during a stall. Addresses name aligned 32-byte sectors.

| Channel | Direction | Packed fields and widths | Payload bits |
| --- | --- | --- | --- |
| D | Requester to home | opcode 4, q 9, addr P, offset 5, size 3, mask 32, aq 1, non_alloc 1, maintenance 1, wdata 256 | P + 312 |
| P | Home to hart | opcode 2, tid 6, epoch 1, addr P, requester 2, reason 2, check_q 9, offset 5, size 3 | P + 30 |
| R | Hart to home | opcode 2, tid 6, epoch 1, hart 1, addr P, state 2, clear 1, data_valid 1, data 256, absorbed 1, put_id 1, put_epoch 1, sc_valid 1, error 1, [ctag 2] | P + 275 [+ 2] |
| W | Hart to home | hart 1, put_id 1, epoch 1, addr P, data 256, maintenance 1, [ctag 2] | P + 260 [+ 2] |
| WA | Home to hart | hart 1, put_id 1, epoch 1, addr P, absorbed 1, tid 6, error 1 | P + 11 |
| G | Home to requester | opcode 3, q 9, tid 6, addr P, data 256, error 1, [ctag 2] | P + 275 [+ 2] |
| C | Requester to home | q 9, tid 6, addr P, status 2, write_done 1 | P + 18 |
| U | Home to requester | q 9, tid 6, addr P | P + 15 |

Bracketed fields exist only in an RVY build (`FROST_RVY=1`): `ctag` bit g is
the capability tag of the 16-byte granule at bytes 16g to 16g+15 of the
sector's data. `coherence_types.svh` selects the member by macro and
`coherence_pkg` sizes the payloads (`ChRBits`, `ChWBits`, `ChGBits`).

Request identity q contains src 2, port_class 2, id 4, and epoch 1. Sources
0 and 1 name harts, 2 names DMA, and 3 names prefetch. Classes 0, 1, 2, and 3
name data, instruction fetch, page-table walk, and agent traffic. Hart data
IDs are 0 through 7, and fetch and walk IDs are 0 and 1. A hart uses class 3
for its line client and its Zicbom requester. IDs 0 through `HartLineIds - 1` belong to the line client (two for the
misaligned-access engine and six for the vector memory unit). They send
DMARead and DMAWrite requests. The home probes the hart's L1D, merges dirty
data and applies the write mask. The next ID, `CmoId`, sends CleanBlock,
FlushBlock and InvalBlock. A line client's request
keeps same-sector ordering until its U, as hart requests do. DMA IDs are opaque
four-bit values; prefetch IDs are 0 through 3, one for each request endpoint
of the prefetch agent. Admission limits are the ingress's credits for DMA,
eight in the cluster, and the agent's endpoints for prefetch:
`L2_PREFETCH_INFLIGHT` data identities, three by default, and one instruction
identity. Admission arbitration is external to the endpoint slots.

Home tid is six bits. For H harts, `completion_count(H)` is `12*H+12`: twelve
identities per hart, eight DMA credits and four prefetch identities. Line-client
requests share the main partition with the hart's other requests and DMA;
when every main slot is live a request waits on D, and the live slots finish
without new D admission. The
last four slots take only prefetch requests, as many as the prefetch
identities, so a prefetch never takes a hart or DMA slot.
`fill_base(H)` equals this count, `put_base(H,F)` adds F fill controls, and
`home_count(H,F)` adds two PutM controls per hart. H is 1 or 2. Home identities
must fit 64 values. Elaboration rejects invalid geometry and identity
parameters, including values that would truncate to another identity. A completion endpoint's TID is in the completion range;
fill and PutM controls have separate lifetimes. The epoch denotes cluster
reset. Every endpoint resets together, and its epoch input is stable during
operation. No coherent packet may survive reset. External response debt must
be drained or discarded before identities are reused.

The request and PutM endpoints, line bridges, channel arbiters, the L1D, the
home's completion table and endpoints, the arrays and the DMA ingress apply
reset at their flops, and their combinational outputs have no reset term. An
output can be live in the first reset cycle, when every receiver on the same
reset ignores it. The arrays' tag and replacement writes, the home's memory
request and the DMA ingress's request readiness keep a reset term, because those
RAMs have no reset, the AXI bridge can keep running through a CPU reset, and a
DMA requester has its own reset.

| Encoding | Values |
| --- | --- |
| D opcode | 0 GetS, 1 GetM, 2 LoadReserved, 3 Atomic, 4 StoreConditional, 5 ReadOnceIF, 6 ReadOncePTW, 7 DMARead, 8 DMAWrite, 9 Prefetch, 10 GetMZero, 11 CleanBlock, 12 FlushBlock, 13 InvalBlock |
| P opcode | 0 ProbeRead, 1 ProbeInvalidate, 2 CheckSC, 3 ProbeSnapshot |
| R opcode | 0 ProbeAck, 1 ProbeData, 2 CheckAck |
| G opcode | 0 GrantS, 1 GrantE, 2 GrantM, 3 GrantData, 4 GrantAck, 5 GrantFail, 6 GrantMZero |
| C status | 0 Consumed, 1 Killed, 2 Error |
| MESI state | 0 Invalid, 1 Exclusive, 2 Shared, 3 Modified |
| Probe reason | 0 Read, 1 Write, 2 Replace, 3 Check |

Unlisted values are reserved. W, WA, C, and U implicitly mean PutM, PutAck,
Done, and Release. Size is log2 bytes. Offset and mask select bytes within a
sector. Hart write operands stay local; DMA writes use D.wdata and D.mask.
ProbeData and data-bearing grants carry a complete sector. Error overrides
permission installation. GrantFail grants no permission. GetMZero and
GrantMZero carry a cbo.zero block or a block that store records cover
completely (see Line-scope cbo.zero and Full-line stores). These encodings
describe messages; the endpoint library does not implement MESI transitions.

`coherence_request_endpoint` reserves one request identity, a grant register,
and completion storage at local request acceptance. SOURCE, PORT_CLASS, and
SLOT select that identity. Separate instances provide independent D, IF, and
PTW credits. The local caller reserves installation storage before
presenting a request. The L1D's endpoint 0 also reserves a dirty-victim slot
through installation; a nonzero endpoint's grant installs only while a slot is free. The endpoint holds D through acceptance and
captures a matching G by q and address. The local grant consumer then sends
Done. The endpoint keeps its identity through C and the matching U, including
killed reads. GetM, Atomic, and StoreConditional reject killed completion and
require write_done for a successful operation that grants permission.

`LOCAL_PHASE_UPDATES` selects separate phase occupancy registers. Each
handshake updates its departing and arriving phases. The default selects
an encoded phase register. The L1D selects local phase updates for every
endpoint when stream requests are enabled. Both forms have the same
handshake boundaries and payload lifetime. The endpoint equivalence harness
compares both forms against an independent encoded reference after reset,
including ready signals, phase occupancy and payloads on invalid cycles.

`coherence_home_endpoint` reserves one TID at D acceptance. Its programmable
service sees `o_work` and supplies `i_result`, a complete G payload held until
`o_result_ready`. That transfer is the G transfer. The service reserves the
result source before admitting D. The completion record stores metadata;
Grant data stays in the service's reserved source until the requester's grant
register captures it. The dispatcher prevents duplicate live q values across
records. A record accepts C only after G and emits U only after C and every
registered absorbed-PutAck dependency. It becomes available on U consumption.
The caller owns the line lock and destination pin through that edge.
The pending mask is empty in Idle and SendU. Reset clears the mask, and each
accepted absorption or cancellation updates its keyed bit.
Completion identity and address comparisons use parallel three-bit groups.
Hart completion payloads select with local endpoint phase indications, which
are the endpoints' channel valid signals.

The home service registers an absorbed R through `i_absorb` after preserving
its dirty image in a reserved sink. This port records cancellation metadata;
it does not store R.data. `i_cancel_valid` denotes the successful consumption
of an absorbed WA. It is an event, with the WA payload on `i_cancel`.
Matching includes hart, put_id, epoch, address, and TID. The record remembers cancellation before or on the absorption
notification edge. The service registers all absorptions before or on the G
transfer edge. Repeated absorption of one slot
within a completion is rejected. A failed WA leaves its dependency pending.

`coherence_put_endpoint` freezes one full sector until WA. HART and SLOT
select one of two slots per hart. An ordinary W transfer wins a simultaneous
absorption claim. An absorbed slot keeps W presented, and the home must mask
ordinary selection until the absorbed WA handshake cancels it. The L1D stops presenting an absorbed slot when register
stages separate it from the home (see Hart and home links). WA ready
certifies removal of that exact slot on the edge. A separate address copy
loads when the sector freezes and serves only the WA comparison. The
endpoint compares its bytes in parallel with slot identity and phase, including the
absorbing transaction ID when required. The home uses the handshake to
select its DMA merge mask. `o_cancel_valid` reports successful cancellation.
Another slot may keep the shared W port valid.
Ordinary WA is accepted only after W. Error WA preserves the frozen bytes
and asserts fatal until reset. The home holds an ordinary PutM's line lock
through successful WA consumption.

Error C and every completion of an error grant require `i_error_disposed` at
both endpoints, including killed reads. The service asserts it
only for an error whose ownership is safely disposed. Dirty data and failed
retired stores require fatal handling with ownership held through cluster
reset. Error grants cannot complete as Consumed. A killed read can discard
its grant without installing permission.

`coherence_channel` is a one-entry registered queue with no fall-through or
simultaneous refill. Separate instances hold P and R independently of demand
and PutM slots. Probe service, grant production, completion delivery, and
release delivery require independent service resources. Debug halt and WFI
must not stop those resources in an integration.

### Hart and home links

`coherence_link` carries one channel between the hart and the cluster memory
through `STAGES` register stages; at `STAGES = 0` it is wires for every kind.
cpu_top's `MEMORY_LINK_STAGES` sets the count. Payload registers have no reset
and load every cycle, except the one-entry credit kind's last register; valid,
credit and sequence bits reset with the tile, so no message survives reset.

- Always (`KIND = 0`): a pipe with no ready. The receiver must take every
  message it presents, except after a fatal stop, when it may drop it. R, G,
  U and WA use it: the home's prober waits in ProbeWait from its P handshake;
  a request endpoint or line bridge waits in WaitG from its D handshake and in
  WaitU from its C handshake; a put slot is Accepted from its W handshake, or
  Present and absorbed with the absorbing tid, before its WA can arrive.
- Credit (`KIND = 1`): the sender's ready is a credit count, and the message
  waits in a receiver buffer of `CREDITS` entries (default `2*STAGES+1`, which
  sustains one message per cycle). The sender's handshake happens when the
  link takes the message, before the receiver sees it; the credits appear
  on the cycle after reset, so the link is not ready in reset. D and C use it, as do
  the coherent DMA request and the home's memory request. P uses one credit:
  the probe waits in the last stage register, and the L1D serves one probe at
  a time.
- Mirror (`KIND = 2`): the sender presents its offer as without the link; the
  receiver sees a copy `STAGES` cycles old, tagged with a sequence bit that
  toggles on each completed sender handshake, and its acceptance returns
  through `STAGES` registers as the sender's ready. A copy of an offer already
  accepted is masked. W uses it, so a put stays Present, and a probe can still
  absorb it, until the home has really taken it. The home takes no W of a
  sector while a probe of that sector is outstanding (from the P handshake to
  the R consumption) and issues no probe of a sector while it holds a put of
  it (from W to WA), so no probe reaches the L1D between the home's acceptance
  and the put endpoint's handshake.
- With stages, the L1D does not present a put slot once a probe has absorbed
  it (`WITHDRAW_ABSORBED_W`). The last delayed copy of the absorbed offer
  reaches the home before the absorbing reply does, while the home still
  masks the sector; without this rule a copy could arrive after the home's
  mask ends at the absorbed WA.

A home message emitted after another one's handshake still arrives after it:
G, U and WA take exactly `STAGES` cycles and P at least that many, and the
home probes a sector only after the earlier G, U and WA of that sector. A
probe can now arrive after a G, U or WA of a different sector emitted later.
Without stages the same order arises when the L1D holds off P (busy with an
earlier probe or local work) while its endpoints take G, U and WA, which they
do independently of probe service; a grant that installs and evicts the
probed sector meets the probe through absorption, as without stages.

## Coherent one-hart cache path

`coherent_hart_cache` contains the L1D, read-only L1I, instruction and walker
bridges, and maintenance arbitration. `coherence_home` contains the shared
L2 controller and `coherence_home_array`, whose tag, data-read and masked-update
ports have independent service. The L1D's `coherence_array` admits one
controller lookup and can retire one masked update alongside it. Its data
array has a block RAM bank per way, with rows indexed by set. The final
tag-read cycle selects the private way. A lookup that owns the banks reads
the set's row in each way. The banks' output registers supply the second
cycle of the read latency, and a way multiplexer passes the
selected way's row to the response. With `HIT_PORT`, the array also has a
hit port: a copy of the tags, written with them, and the banks' read address
when no controller lookup owns the address. A request
taken with `o_hp_ready` reads the copy and every bank's row of its set on one
edge; `o_hp_hit` and the hit way's dword on `o_hp_dword` show two cycles later,
and `o_hp_data` registers `o_hp_dword` a cycle after that, all as of that edge.
The port waits while the controller owns the address, during a write to its
set and until the reset sweep ends.

`WRITE_OVERLAP` defaults on in the L1D with multiple request endpoints and
`GRANT_LAUNCH`. The standalone array defaults to serial operation. Only the
hit-port configuration with one tag cycle, two data read cycles and one
write cycle supports overlap. The reset sweep always drains first.

* On edge t, `i_update_valid && o_update_ready` writes both tag copies,
  replacement metadata and enabled data bytes together. An update offer
  blocks new hit-port reads of its set, including residency hints, and
  waits for older reads of that set in either pipeline stage. A refused
  port request samples a different, unused data row on a write. An update
  discards the hint check for its set. Other sets keep their hit-port
  opportunities and per-way touch priority.
* At t+1, `o_req_ready` allows a controller lookup of another set. The
  entire written set, including the victim, stays locked on both ports
  through the commit edge. A second update waits for the token to retire.
* `o_update_done` marks t+2 for a masked block RAM write and t+1 for a
  tag-only update. The L1D retains the update image, permission, way and
  grant identity while the successor uses the lookup address. The saved
  reader, head, twin and writeback actions belong to the retiring operation.
  Only commit can pop that head or mark a successful grant installed.
  A waiting completion channel cannot delay the write or reserve a lookup.

Victim selection uses the tag request's matching replacement response.
With `BIMODAL_INSERT && WAYS > 1` (the L1D),
the array keeps one NRU reference bit per way in independent single-bit RAMs:
hits set the accessed way's bit to 1; victim selection picks the lowest
eligible invalid way, else the lowest eligible way with NRU bit 0 (falling
back to the lowest eligible way when all eligible ways are 1); an insertion
sets the filled way's bit to 1 on an upgrade hit, `i_update_touch`, or when
the insertion LFSR's low seven bits are zero. Accepted insertions advance
the LFSR. Other insertions set the bit to 0. A
miss fill into a full set whose NRU bits are all 1 clears the other ways to 0.
When all ways are eligible, way 0 is the victim of an all-ones set.
An explicit promotion (`i_update_touch`) of way 0 also clears the others
if their bits are all 1.
Promoting a higher way that was the last with bit 0 leaves every bit at 1: the
next miss replaces the lowest eligible way and clears the other ways,
so the set keeps its history until that miss.
The controller decides this clear from its own copy of the set's bits: the row
the lookup read, plus the hit-port touches to the same set after tag selection,
up to the edge before insertion. Those touches count toward the clear without
changing the chosen victim. As far as that copy holds the set's history, an
explicitly promoted line survives the next miss when every way is eligible and
no access to the set comes in between. The copy omits a hit-port touch that
writes its bit on the lookup's read edge, on the tag-selection edge or on the
insertion edge, where it follows the per-way write priority below. After a
promotion of way 0, such a touch can leave every bit at 1, and the next miss
then replaces the promoted line. With write overlap, the array holds the write
until same-set hit-port reads drain, so no touch lands on the insertion edge.
Without `BIMODAL_INSERT` (or with one way), the array keeps tree pseudo-LRU state with
one RAM per tree bit, and a touch writes only the bits on its way's path. A
controller hit writes from the registered way during data service or the
reply, before another request or update can enter. A hit-port hit writes its
way's NRU bit in its third cycle unless the controller writes that same way's
NRU RAM in that cycle (touches to distinct ways proceed concurrently, and the
controller suppresses no-op `1 -> 1` NRU writes on hits and promoted or upgrade
insertions when the tracked NRU bit is already 1 so they leave the port free
for hit-port touches). In
tree pseudo-LRU configurations (`!(BIMODAL_INSERT && WAYS > 1)`), any
controller replacement write in that cycle drops the hit-port touch. A
lookup marked `i_req_no_touch` leaves replacement state unchanged on a hit.
The L1D marks stream-hint lookups and shadow lookups this way. The hit path
updates the line's age for a shadow lookup, and a look-ahead store's
permission lookup touches its line on a hit. `i_update_touch` makes one
insertion promote its filled line. The L1D sets it for a fill with a read
attached to its endpoint or another miss of its set not yet installed. This
moves the fill off its set's next-victim position in the controller's
recorded history when all ways are eligible. Promotion stays with the fill
through victim capture and installation, even if the CPU reuses an attached
read ID after its early answer. Any other fill keeps bimodal insertion.
The insertion sampler
retains the production reset seed and advances once per accepted insertion,
including upgrade and explicit-touch insertions. Idle clocks and ordinary hit
updates leave it unchanged, so equal insertion sequences use equal samples
across different request spacing.
An insertion update uses the most recent lookup's set and selected way;
the controller completes that update before issuing another lookup.
The L1D asserts this pairing for each grant installation.
The response-valid bit registers beside the response, on the tag-result edge
for a reply without data or on the data-capture edge for a reply with data.
Response data is meaningful only with `o_resp_data_valid`. A tag-only or
skipped read keeps the prior response data without reading the data array.
A lookup marked `i_req_tags_only` reads no data and replies after the tag
read, so it leaves the banks to the hit port.
An ordinary buffered store or a lookahead store sets `i_req_no_bank` when
checking ownership.
The array registers bank ownership at acceptance. The lookup leaves the data
address available to the hit port and returns no valid row. A miss still
spends the ordinary data-read cycles before its reply. The scratch register
can then hold another set's row. The installed store supplies its own bytes
and mask, and a lookahead lookup uses only the tag state. A visit or a request
for hit, Modified or victim data retains the banks. DMA, cache-block operations
and the L2 stream prefetcher reach the L1D through home probes, which retain
their existing ownership.
A lookup marked `i_req_data_if_hit` needs data only on a hit, and one
marked `i_req_data_if_victim_modified` only when it misses and its selected
victim is Modified and owes bytes to the home. A maintenance visit always
waits for its data.
Otherwise such a lookup replies without data in the first data-read cycle,
from the registered tag result, and its data read goes unused; a reply held
past that cycle keeps its contents until consumed. The L1D marks CPU read
lookups with the first flag, so a read miss is known after the tag read,
and grant installation lookups with the second, so only an installation
that freezes a Modified victim waits for the data read.
The L1D uses 32-byte sectors; the L2 supports 32-byte or 64-byte lines.

Reset clears every set's tags, coherence states and replacement bits in both
coherent arrays, then drains the metadata writes before accepting requests.
Data RAM is not cleared. In simulation, `SIM_FAST_MAINT=1` clears that metadata
in one cycle after an observed reset. Its write drain covers the data RAM
input pipeline before requests resume. Hardware uses the per-set sweep with
`SIM_FAST_MAINT=0`.

The L1D has I, S and M states. Reads use S or M. Eight ordered committed
store records hold the accepted writes to 32-byte sectors. The L1D
acknowledges each accepted plain write. With the write buffer enabled, the
SQ gets a separate acknowledgement from the buffer and the L1D receives
buffer drains. A write combines only with the newest unsealed record for
the same sector. Byte masks select the most recent value of each byte.
A record holds at most 32 contributors and seals at that limit or when
selected as the head for installation. A simultaneous
contributor is included before sealing. A, B, A stores occupy separate records.
The buffer decodes the next free record and the youngest matching record
from the address and pointers before the write strobe selects the record. A zero write always allocates and aligns its
lower record to the 64-byte block.
Launch credit reserves an arriving scalar without comparing its address or
borrowing a simultaneous installation. The buffer computes space with and
without an arriving write in parallel with the full-buffer merge check.

When the head store misses, an overlapping load can wait behind that miss
and every older store. Keeping scattered writes upstream lets the store
queue and write buffer forward their bytes. From the first sampled head
miss until 1,024 consecutive cycles without one, the buffer normally limits
new launch credit to four records. Reset restores unrestricted credit.

Streams can still use all eight records. A combining claim or a run of
stores permits deeper credit. With no arriving write, a fully masked
youngest record also qualifies. Each new store allocation records whether
it followed the previous record in the same 64-byte line or the next one
within a 4 KiB page. The six-bit line step wraps within a page, so a jump
from the last line to the first of that page also qualifies. Crossing into
another page ends the run. These decisions use registered history, so
already granted writes and pending `cbo.zero` twins still arrive in order.

The lookahead scheduler samples physical record conflicts before selecting
by age. Queue changes invalidate that sample except for a write that combines
into the youngest record with full-line stores enabled. Physical slot
comparisons account for wrap at the head.
The scheduler finds the oldest eligible record and the oldest eligible record
in another home row in parallel. The winning one-hot mask selects the address
and encodes the index independently.

Only the head installs. A Modified hit uses a tag-only lookup and the array's
byte enables. At the end of a masked store hit, a plain store selected
as the immediate successor can reuse the Modified way of either of the
last two store hits in the same uninterrupted run. The full physical
sector address must match. The successor takes its own sealed bytes and
mask from the promoted head and skips the two cycles waiting for tags.
It waits for the same write acceptance and completion as a tag hit.
An intervening probe, fill, miss or return to Idle ends the run.
Registered read demand gives a waiting data read a
turn between store selections, including permission misses. While the read
selector's current pick (`rd_pick`) is a load in hit-path stage 1 or stage 2,
that pick does not assert read demand for the store turn even if another read
waits; once the selector picks a read outside stages 1 and 2 (such as a load
that missed past stage 2 or an atomic read), demand asserts normally. Because
`coherence_read_select` picks by round-robin distance without prioritizing
known misses, a waiting read can stay masked while fresh hitting loads keep
taking the pick, and in speculative out-of-order issue an unretired load slot
can hold a request outside stages 1 and 2 without stalling retirement. To bound
that masking in the standalone controller as well, `read_masked_stores_q` counts
store continuations and Idle store turns taken while `rd_candidate` is masked by
`read_path_active` under `store_read_turn_q`. On the eighth masked store
selection it asserts `read_masked_defer_q` into `path_store_defer`, so
`coherence_read_select` skips hit-path stage 1 and stage 2 slots and surfaces
the waiting read until the store buffer empties, a non-yielded `ReadOp` lookup
completes, or no non-deferred waiter remains. `p_store_read_service_bound` resets its
store-selection counter whenever `read_service_waiting` drops and
`p_store_yields_read` narrows the same way. Eligible demand load grants share that
turn. A speculative grant that answers an attached demand load clears the turn
only when the head store already holds a waiting grant and either another load
grant is eligible or no read candidate waits; store lookups, look-ahead lookups
and store grant pops set the turn, while an unattached speculative grant leaves
it intact. When a waiting store grant competes with an eligible demand load
grant (including a speculative endpoint that already has an attached demand
load), `store_grant_open` registers the combined read and demand grant
decision. It includes grants accepted into endpoints on the preceding
edge, even on a probe reply.
The same decision sees a demand attaching to a prefetch and credit returned
by a successful PutM acknowledgement or the end of a reservation on that
edge. After one demand turn, even if the load failed,
`grant_store_turn_q` gives the head the next turn through any gaps in
write-back credit. The registered
`store_grant_head_waiting` tracks the next head and grants entering and
leaving each endpoint together. When the head grant is open, lower nonzero
endpoints cannot pass it in selection or bypass. This also applies when the
only competitor is an unattached prefetch.
Lookahead lookups and store grant installations also
yield to waiting reads. Probes and atomic operations have priority. A selected
array operation completes before probe capture; queued bytes and held grants
are excluded from probe replies.

Each of the eight records exports its sector and eight word bits. A bit
is set if any of its four bytes is enabled. The buffer updates the bits
from the next byte mask on allocation and combining, so the extra state
costs 64 bits and needs no extra RAM read ports. An aligned local load waits
for any matching record that covers a word it reads when local completion
cannot answer it (for example, while a store record installs or on a cache
miss); local L0/forwarding hits can complete without waiting for an
installing store to another word. An atomic owner uses all eight bits of the
first hold while the store records are empty.
The first hold captures store and atomic addresses on their ownership edges
and restores the stored sector address when atomic ownership releases.
The head reads sector data, byte mask and tag from distributed RAM. The
selected acquisition reads only the byte mask. The youngest record's mask,
sector address and contributor count stay in registers for fast combining.
A push or zero twin updates its mask and word interlocks immediately.
With RVY it also sets or clears the tags of the 16-byte granules written.
A capability load waits for every matching sector. One register stage
carries the destination, 32 byte enables and 64 bits of data to the RAM,
or 128 bits with RVY so both halves of a capability travel together.
Until the write reaches RAM, matching head bytes come from this stage.
This includes a merge on the edge that promotes
the next head for a repeated Modified hit. A zero record enables all bytes
and supplies zero at each word position.
Per-(read slot, store record) sector matches register on read and store-record
allocation so store-buffer blocking reduces to a two-level AND-OR over record
validity, leaving `coherence_read_select` with only the atomic holder and two
write-back slots.
The L1D's readiness reserves room for the next cycle's registered write,
accounting for an arriving write and a simultaneous maintenance request.
A simultaneous pop supplies no speculative credit. With the post-commit
write buffer, this readiness controls buffer drains and the SQ uses the
buffer's own credit. The LQ gets its L0 invalidation at drain launch for a
buffered cached write, or at the SQ's launch for a direct cached write.
Fences and publication drains wait for buffered writes and L1D record
installation. A resident Modified atomic needs
endpoint 0 and its own sector free; home SC and AMO acquisitions and
maintenance wait for every request endpoint to release. LR uses the
committed-store drain and its endpoint and sector checks.

There are eight unmerged CPU read slots, two frozen PutM slots and `MISSES`
request endpoints, set by `L1D_NUM_MSHR` and eight on X3. Endpoint 0 carries
the head store's GetM, LR, AMO and SC acquisitions, and ordinary loads when it
is the only endpoint; the others carry ordinary load misses and optional
speculative GetS requests. With at least three endpoints, nonzero endpoints can
carry store acquisitions (`GetM` or `GetMZero`): lookahead stores borrow a
nonzero endpoint, and with at least four endpoints a head store whose endpoint
0 is still releasing an installed request (`C` to `U`) can also borrow one when
no waiting load miss holds the allocation turn. Up to three nonzero
endpoints are lent to stores when `MISSES >= 5` (two when `MISSES == 4`, one
when `MISSES == 3`), leaving at least one load endpoint available. Each lent
endpoint can hold an uninstalled store acquisition alongside the head store's.
While a borrowed store is live, load misses come ahead of
lookahead: a load miss does not yield its allocation to lookahead, and
lookahead does not start while a registered flag records a waiting load miss.
The flag follows the read slots a cycle late, so a lookahead can still start
in the first cycle a load miss waits for an endpoint. Otherwise a loop that
loads each sector before storing to it keeps its load misses ahead of its own
stores, as with one lent endpoint, and a store stream without load misses
still lends every endpoint it may. If the rest of the system eventually
serves every D, G, C and U message and every writeback, and arbitrates
fairly, every continuously eligible load miss acquires an endpoint and
every borrowed store installs. A holder of the same 18 sector index bits
(address bits 22 through 5) makes a read ineligible, even if the tags differ.
A source that keeps replacing such stores can delay the read indefinitely.
For a live load in the hart, only a finite set of older stores can drain
ahead of it. Younger stores cannot retire past the load.
Lookahead can wait for as long as load misses keep waiting while
borrowed stores are live, but a store it does not reach acquires when it
becomes the head. `coherence_l1d_progress` checks bounded progress for a finite
scalar burst under channel deadlines, including a lookahead turn after load
priority clears. Arbitrary traffic under eventual service remains outside
that bounded check.
There are at most four live store acquisitions with five or more endpoints
(three with four, two with three), including installed requests awaiting `U`.
A reader ordered behind a lookahead store can keep that store's
home fill occupied until the store completes, so the head store's acquisition
needs another fill. `cpu_top` requires one home fill for the head store and
one for each endpoint that can be lent to a store, or
`1 + coherence_pkg::borrowed_store_limit(L1D_NUM_MSHR)` in all (two with three
L1D endpoints, three with four, four with five or more). The cluster test
harness also exercises smaller homes. It caps `STORE_BORROW_LIMIT` at
`HOME_FILLS - 1` to leave the head one fill in those configurations.
A granted borrowed acquisition also keeps its home completion until the head
store completes, and so does every request ordered behind it, such as a DMA
read of the same block, so no count of borrowed stores bounds the completions
they hold. Instead each identity of the hart's demand link keeps one of the
home's demand completions: the D fast path admits the line client's and DMA's
requests only while they hold fewer than the rest (`coherence_d_fast_path`
`OTHER_COMPLETIONS`). The home's duplicate check holds each identity in one
completion at most, so a hart demand, the head store's among them, finds a
free completion when it is presented, and so does a held selection of the
other sources; no request waits at the home's D port for one. While the line
client and DMA hold all of theirs, one whose offer waits claims the next to
free, in turn, so neither can keep the other out. The full-size
home has 24 completions: four for prefetches (one per prefetch identity), 13
kept for the hart's link (eight L1D, two fetch, two walker and the Zicbom
requester) and seven shared by the line client and DMA. The cluster test
harness keeps one for each L1D endpoint and its Zicbom requester and rejects a
home that leaves none for the other sources. The fast path's proof checks the
count against its own model of the home's releases; it does not show that the
count equals the real home's completion table, or that the whole system makes
progress, and the formal compositions with reduced homes run without the
reserve. In simulation, the cluster test harness asserts that the count equals
the home's live completions of the line client and DMA, and the harness and
the cluster memory assert that a request presented on the home's D port finds
a free completion. The home admits hart D requests from source 0
only (it rejects source 1; sources 2 and 3 carry DMA and prefetch requests),
so this covers one hart; a home shared by two harts is outside its interface.
Each endpoint owns its grant and completion metadata through U; a popped queue
record can be reused independently.

Lookahead prefers another home row over the head's sibling sector. Before
lending the endpoint to a sibling, it lets an unacquired, unchecked independent
row with no owner conflict finish gathering within the existing gather or pair
window. The sibling fallback remains available when no such row is gathering.
Only the oldest queued record of a sector may acquire, and no live endpoint
or frozen PutM may hold that sector. A younger different row cannot acquire in the same
home set as an older queued or live store. `HOME_CACHE_BYTES`, `HOME_WAYS` and
`HOME_LINE_BYTES` match the connected home. A lookahead Modified hit waits
for a fresh lookup at the head. A miss classification proceeds directly to
endpoint capture without an intervening private installation.

Store-head eligibility is checked before priority. A registered store-owner mask
follows the head on installation and includes accepted acquisitions.
A registered head address follows empty insertion and head promotion.
Grant selection reads each endpoint's grant phase flop. Nonzero grant
candidates share free writeback
credit; endpoint zero uses its reserved credit. `coherence_grant_select` applies that shared credit after
choosing the first nonzero candidate. For binary inputs, its outputs match a priority scan over
all credit-qualified candidates. The same selection qualifies the endpoint
failure bit. Owner, failure and error fields and the packet use the nonzero
priority decision before shared credit qualification. Endpoint zero's selection
takes the packet ahead of it. An idle decision reads endpoint zero's fields,
and a packet without a selection goes unread.
Acquisition retry and store continuation use grant availability for each
outcome of the store turn. Closing the turn allows only eligible loads.
Opening it allows the head store and excludes nonzero loads if a head
grant is waiting. A credited endpoint-zero load is eligible in either
case. The packet selector retains priority over the eligible endpoints.
A younger store grant waits
in its endpoint while the head and eligible reads continue. Endpoint 0
reserves a free dirty-victim slot through installation. A nonzero endpoint
requires a free slot when its grant is selected. Endpoint 0 does not take the
last free slot from a waiting load grant, a nonzero endpoint in its grant phase
that carries a load. `coherence_miss_credit` computes this permission and the
Load, LR and AMO retry credits from that indication, endpoint ownership,
writeback occupancy and drain state. LR and AMO retries read their credits from
a flop per read slot, and their lookups recheck the credit before acquiring.
An LR also rechecks when reserving the slot in Acquire. If a load grant
arrived on the LR's lookup edge and needs the last slot, the LR returns to
Idle to let that grant install first. Each frozen slot retains its own
victim address and data through WA. A later eviction from the same physical
way can use the other slot while the first PutM is still outstanding.
A head store that misses while every writeback slot is live or reserved
waits in Acquire for endpoint 0's permission, which an acknowledgement returns,
so a lookahead lookup does not take the controller ahead of it and the head
does not look up again; a probe, a selectable grant or a waiting read ends the
wait, and the head then looks up again once the permission returns. When a slot
is free but a waiting load grant holds it, the head returns to Idle and the
grant installs first. A store error stops the hart without read completion or
error disposal.

A successful ordinary-load grant on a nonzero endpoint can answer on its
Idle acceptance edge when every valid read slot already has an endpoint owner,
no other ordinary demand grant is queued, and the response register is free.
Queued demand grants use the captured answer path to preserve their service
order; a queued store or prefetch grant does not prevent the early answer.
Each endpoint selects its returned dword from its held request offset before
grant arbitration. The accepted grant records that its load has answered, so
later installation cannot answer it again. Otherwise, a nonzero endpoint's
demand grant answers its load from the captured grant in its first lookup
cycle, before installation. The answered slot can hold a later read while the
line installs. That read becomes selectable when installation completes. For a
nonzero endpoint, the same lookup cycle answers every attached ordinary load
from its own dword of the grant, including on a speculative grant. On endpoint
0 the update handshake records whether a read is due. The selected slot
captures its data on write completion. A load
endpoint's Done, and the waits of LR and other loads on it, follow installation.

With `GRANT_LAUNCH` (the default), a grant that Idle accepts while the array is
ready starts its installation lookup in that Idle cycle, as a probe does, so
its first lookup cycle is LookupWait. The array address in Idle comes from the
probe input under probe priority and from the selected grant otherwise; only a
launch requests from Idle. The endpoint's own load leaves on the response
register in the answering cycle when no other response is ready and the
register is free, and its slot ends there; attached loads answer through their
ready flags. An acceptance-edge answer does not change the installation or
endpoint release protocol. Backpressure retains the ordinary captured-grant
answer path.

During the first wait cycle of an eligible store or load fill, the L1D
can accept one independent nonzero load grant and start its tag read.
The L1D samples the selected grant on the write edge if no new G arrives
and checks writeback credit again at t+1. The endpoint holds the grant
through the preceding commit. The new grant answers from the captured
packet in LookupWait.

An ordinary load or a ready store head can instead take the turn at t+1
and use its registered address at t+2. The controller checks the sampled
load against the resident stores and any deferred twin allocation before
applying the incoming store veto. Any enabled write byte cancels the load
in that same cycle, even on a different line. Reads already attached, retrying
or served by the hit port stay on their normal paths. The next result
always follows commit. A queued probe, atomic work, maintenance, an owed
twin, a read credit or a conflicting set can prevent early dispatch. When
the next record has acquired permission, a popping head leaves grant
arbitration to Idle so the new head keeps its turn. Store continuation
and the existing writeback credit rules still apply. Turning off
`WRITE_OVERLAP` restores the serial schedule, including the Idle grant
launch when enabled.

With stream look-ahead enabled, a successful demand installation
with a reader waiting on that endpoint gives an eligible ordinary read one
service turn before another load grant. The circular read selector chooses
the read but keeps its pointer, so a read that misses on this turn keeps its
place for the next ordinary selection.
The credit is consumed at the first probe-free grant-deferral opportunity,
read lookup start or grant acceptance. An empty opportunity lasts one edge.
Probe ownership preserves unused credit, and its following local turn bypasses
deferral. Atomic work and maintenance cancel the credit. While a grant is
selectable, a credited read may hit or attach to a live endpoint; its miss
waits to start an acquisition.

No two live endpoints hold the same sector. A load miss on a sector held by
an endpoint attaches to it. A nonzero endpoint's grant answers an attached
ordinary load. An attached LR or a load attached to endpoint 0 waits for
installation, and a read that attaches after installation, when the installed
sector has been replaced, waits for release. Each waiting read then looks up
again.

With multiple endpoints, an active atomic blocks new load and lookahead
acquisitions. Waiting AMO, SC and maintenance requests reach the miss
decision through the registered drain flag. A miss selected as the request
appears can still acquire on the next edge. Its endpoint drains before the
home atomic issues. In the hart an AMO issues at the ROB head after older
loads finish and holds younger loads from allocation. A discarded read can
still occupy a slot. A pending SC can overlap a younger disjoint load,
including one in its cache line. For overlapping bytes the store queue
blocks the load and never forwards the conditional data.
With one endpoint, a load or LR can look up a line while an SC
waits for a write-back slot. If a slot frees during the lookup, the SC still
gets endpoint 0 first. A read that misses retries after the SC's release.
With no borrowed store live, contending eligible load misses and lookahead
acquisitions alternate successful allocations. Once a borrowed store is
live, a waiting read goes first. A load miss does not yield, and lookahead
takes only Idle turns that no read wants. Permission lookups precede
endpoint-allocation arbitration.
A lookahead miss that yields its allocation remains eligible for another lookup.
Read hits do not clear the allocation turn. They permit
store borrowing when no eligible load miss waits. Miss demand qualifies ordinary
loads separately from AMO selection, so it is independent of the atomic guard.
It applies the same ownership, waiting, retry and address-blocking conditions.
With no borrowed store live, a read miss can finish a lookup
before yielding endpoint allocation to lookahead; when it yields, the circular
read pointer is restored to that read's slot so it keeps the next ordinary
selection. A lookahead Modified hit
consumes no endpoint and yields its allocation turn. A yielded read miss reserves
lookahead service ahead of head-store hits. The reservation ends after lookahead
service, endpoint allocation, record promotion or removal, or an atomic or
maintenance drain request. Each acquired
store record contributes to the outstanding-miss count until installation.
The L1D registers read ownership from acquisition, installation and release
events. `coherence_read_owners` computes the same mask from parallel endpoint
contributions as a checking reference. Endpoint zero excludes stores and SC;
nonzero endpoints exclude stores, hints and installed requests. Duplicate
endpoint slot indices combine by OR. The binary mask matches an indexed
endpoint scan. A read's wait for another acquisition of its line, the flag for
a free load endpoint and the flags for waiting LR and AMO reads register from
the same kind of events.
SC acceptance and local atomic admission do not read the SQ's write decode:
the CPU presents an atomic only after its committed stores drain, so no store
arrives beside them.

An ordinary load's lookup also serves the other ordinary loads of its sector
that are unanswered, unowned and not waiting, and that held their reads on
the cycle before the response: a hit answers each from its own dword of the
row, and an attachment attaches each to the same endpoint. When a demand load
miss enters `Acquire` on a nonzero endpoint (`!grant_retry_q`), those merged
same-sector loads attach to the newly acquired endpoint on the acceptance edge
as well (`acquire_merge_attach`), so they do not spend another controller
lookup after the endpoint goes live. In addition, while the controller is busy
(`phase_q != Idle`), hit-path stage 1 checks a newly arriving unblocked
ordinary load (`path_req_q`) against the pending nonzero non-store endpoints
that have not yet received or accepted a grant (for speculative endpoints, once
at least one demand lookup has attached) and against a demand load acquiring
the same sector on that cycle; on a match (`path_attach`), stage 1 suppresses
the array hit-port offer and attaches the slot directly to that endpoint so its
grant answers it without a controller lookup. Like a merge, the early
attachment leaves out the slot of the read under service: once the hit path has
answered a shadow lookup's read, that slot can take a new read before the
lookup ends, and the read under lookup never waits. The sector and
hold comparisons register on that cycle, while the lookup's address holds. A
store record, the atomic or a frozen write-back that holds the sector index,
as in read selection, excludes every merge. A store that arrives on the
sampled cycle or later reaches only reads allocated before it, which need not
see it. A merge takes no slot that the hit path holds in stages 2 to 4: the
sampled comparison leaves out the slots it will hold on the response cycle,
so the hit path answers those slots itself. A shadow lookup's row answers
nothing. When both lookups miss and the read attaches to an older
endpoint, the merged loads attach with it. A direct GetS already owns its
slot when the shadow reply arrives, so that reply makes no attachment.
The attached loads that a grant answers are outside the hit path (lookup
and acquire merges exclude hit-path slots, and stage-1 early attachments
suppress the hit-port offer).

The read selector excludes the stage 3 slot on a hit and any stage 4
slot waiting for its answer. It decodes the slot directly from the hit
pipeline, independently of which endpoint supplies a grant response.

A fatal stop reaches the L1D controller through one flop and takes effect on
the cycle after it rises, so no selection or capture enable starts at the
fatal logic. The CPU's retirement stop takes effect on the cycle after the
failure. An endpoint accepts every acquisition while idle, so the
controller reads the endpoint's idle state for acceptance. The lookup address,
selected read slot and grant payload have no reset and capture on every Idle
cycle, because nothing reads them until a selection leaves Idle. The lookup
address is prepared for both values of the store head's readiness, which
selects between them last; in that readiness, the gather hold, endpoint 0's
write-back credit and the head's write-back address comparison join the terms
read directly from registers in one final step. In each
prepared address the read address joins last: the priority conditions above a
read are prepared separately, so read eligibility controls that selection
without passing through the non-read address priority chain. Read eligibility
and SC readiness both take the grant selection last. The phase and the
operation that the Idle selection assigns are prepared the same way, from
every source except the store head's readiness and the read selector's found
output, which select last. A ready head on its turn takes the store operation,
and a found read the read operation: a credited read turn ahead of the head,
an ordinary read turn only without a ready head. Both late signals enter one
final selection at the operation register's input, and their Lookup phase is
the controller's last assignment to the phase.

On Xilinx, the controller computes the store miss, multi-endpoint read miss
and Acquire hold decisions in parallel with the other phase transitions.
Each can contribute only Acquire or Idle. Idle encodes zero, so these
decisions combine with the separately prepared Idle selection and the
remaining transitions by bitwise OR before the final phase selector.

Each read slot's kind registers on its allocation edge, so selection reads the
slot's kind without selecting from the buffered payload. Each slot has a local
data-source selection for the hit path, array row, grant and local atomic
image. Controller answers take priority over the hit path, which takes priority
over a failed-read clear.

Ready read slots share one response register in circular slot order. Each
selection advances the pointer past that slot. When the response register can
accept and no buffered ready read is waiting, a stage-3 hit-path hit, a fill
answer or a controller hit loads the response register directly and retires its
slot in `coherence_read_flags` on the same edge, bypassing `rd_data_q` and
`rd_ready_q`; otherwise it stages into `rd_data_q` and `rd_ready_q` (via stage
4 for a hit-path hit) and drains in circular slot order. Once a slot is
continuously ready, at most seven other buffered selections and one
response already in the output register can precede its transfer.
A bypass into an empty register leaves the circular pointer unchanged.
With backpressure, the bypassed ID can be consumed, reused and selected
again before the waiter. While any ready slot waits, no new bypass can
enter the register. Each buffered selection moves the pointer past its
winner, so no ID can pass the waiter twice from the buffer. Backpressure
can extend the wait in cycles.
Grant answers, merged answers and read-hit answers use this same order.

Read status uses per-slot masks for allocation, response transfer, lookup
results, merges and grant completion. Completion and miss sets dominate allocation
clears. Allocation sets dominate response clears of valid bits. A failed
read completes on the cycle after its grant, from registers that hold its slot
and error bit, and its waiters' waits end on the same cycle. Each valid bit
is the OR of its allocation and the old valid bit after response clearing.
The allocation mask is decoded in parallel with the response. For miss,
ready and error bits, the allocation pulse selects between outcomes computed
with and without allocation.
Lookup history and wait flags also compute their updates with and without
allocation. Allocation clears lookup history and, with multiple request
endpoints, the wait flag. These clears take priority over lookup and wait
attachment updates on the same edge. The attachment endpoint and release flag
capture independently of this clear.

`coherence_read_stream` tracks four independent ascending streams (with tree
pseudo-LRU replacement and round-robin emission) from CPU permission lookups.
Three adjacent ordinary load misses confirm a stream. Before confirmation, an
adjacent miss advances the seed and an adjacent hit leaves it unchanged. Demand
hits and misses on the next sector advance a confirmed stream; a nonadjacent
miss allocates a free stream or replaces the pseudo-LRU victim.
Repeated accesses and retry lookups do not advance a stream. Look-ahead stays
within eight sectors and within the current 4 KiB physical page.
`STREAM_PREFETCH` defaults to zero in the generic L1D. The hart's cached
window is the Normal DDR PMA region, and the hart enables look-ahead when
both ends of that window are page aligned.

At most four of the highest-numbered load endpoints carry speculative GetS
requests when at least six endpoints are configured (two with four or five
endpoints, one with three; smaller caches disable look-ahead).
Demand may use every load endpoint. Eligible foreground work precedes hint
selection. Registered hints check live acquisitions, every valid store record,
a waiting `cbo.zero` twin and
frozen dirty writebacks, with conflicts rechecked before acquisition.
The recheck reads a registered comparison, and any offered probe excludes the
hint. A store that arrives on the acquisition edge or the edge before it is
not compared. It waits for the endpoint like any store that arrives while the
endpoint is live.
Nonzero endpoints receive GetS payloads with zero write masks for demand
loads and speculative hints. A borrowed endpoint receives GetM or GetMZero
with the store record's byte mask, for a look-ahead store or an eligible
head store. Demand size and offset follow the selected load. Endpoint zero
serves head store, LR, AMO and SC acquisitions, and loads when it is the
only endpoint.
Only the speculative endpoint pool uses the conditional hint acceptance
guard. Endpoint zero and the demand-only endpoints use demand admission.
The hint and selected lookup have separate comparisons against live ownership.
The registered lookup comparison qualifies the tag decision and endpoint
acceptance. Only the prefetch can start an acquisition or a writeback while it
runs, so that comparison covers live ownership at acceptance.
A speculative tag decision checks the page and look-ahead window. The selected
address and demand frontier stay fixed through acquisition, which checks
cancellation at endpoint acceptance.
A resident hint needs no acquisition and leaves the sector's replacement
state unchanged. Accepted speculative identity lasts through U, including
when a CPU load attaches to the endpoint.

Speculative grants install Shared data through the ordinary victim and
probe service. They own no read ID. In its first lookup cycle a speculative
grant answers the ordinary loads attached to its endpoint; an attached LR
repeats permission lookup after installation. A clean speculative read error
is disposed through C and U; an attached demand then retries and determines
its own result. Dirty
writeback errors are fatal. Registered admitted LR or AMO work, selected
atomics, SC, local maintenance, reset and fatal stop cancel unaccepted hints.
A hint offered to its endpoint on the cycle a fatal stop rises is accepted,
because the stop takes effect on the next cycle.
One hint may be accepted on the LR or AMO admission edge. Its endpoint owns
the request through D, G, C and U, including channel backpressure. LR may attach to a speculative
fill; home AMO and SC acquisitions and local maintenance use the endpoint
drain rules.

An L1D grant belongs to a live request endpoint. Its endpoint compares the
grant's full address in parallel byte groups before qualifying acceptance
with the request identity and opcode. A partial final byte is included.
SC acceptance requires
endpoint 0 to be idle and excludes a selected grant. Grant processing and
SC acceptance are mutually exclusive. Probe capture and service own local arbitration through R
acceptance. A probe page filter answer owns it only in its Lookup cycle.
Invalidation admission starts on P capture and keeps the captured
address until the CPU accepts admission. Ready grants, writes and maintenance request one local selection
edge after R acceptance. An eligible read requests a turn after three completed
probe replies. A filter answer that R accepts after its Lookup cycle while another
probe waits on P gives the same turn, so a held P and a slow R cannot pass over
ready local work. A stopped controller gives no turn. Grants and atomic writes take priority within that turn. A waiting data read
can use the turn between hit-store installations. A selected local operation
completes its array service before P is accepted. A local Modified atomic holds
service from lookup through write installation and a registered release edge.
This includes SC result consumption and retirement. Resource retries and home
permission waits release the probe port. A withdrawn local offer releases its
turn after one edge.
The array uses the highest matching valid way for hit state and modified-only
data service, including a matching way in the replacement exclusion mask.
A miss has no modified hit. Skip-on-hit suppresses hit data even for a
modified-only request; a maintenance visit always reads its selected row.
Read-slot address, size and tag writes pass through a one-record buffer. The
buffer captures the payload and a slot mask each cycle. Reset clears the slot
mask through its data input. The mask identifies the allocated slot and is zero
without an allocation. It qualifies forwarding and writes to the slot storage.
The forwarding mux makes each allocation visible on the allocation edge. Each
slot keeps its allocated payload until reset or another allocation to that
slot.
Allocation marks an empty slot valid. Controller read eligibility compares
each physical slot with pending, atomic and frozen
writeback sectors on 18 sector index bits. An alias waits for its holder like
a match, and holders do not wait for reads. The comparisons use the stored slot addresses and the
buffered allocation's address, and the slot mask selects between their
results. Availability and load-miss demand prepare waiting status and retry
credits before applying ownership and address exclusion. Each slot prepares
its stored-address and buffered-write candidates; groups of three reduce
candidate presence and load-miss demand. Circular priority selects a qualified
slot and its address.
Sector comparisons use six three-bit equality groups followed by two halves
and a balanced holder reduction. Circular priority prepares the winner for
both outcomes of the shared buffered-address exclusion. Each slot compares
its circular precedence with the other slots in groups of three. The index
and address use balanced one-hot reductions; the buffered-address exclusion
selects between the prepared results. Native LUTs preserve these bounded
reductions and the selector's module boundary.
The controller prepares the two ordinary grant choices alongside the
direct load endpoint. Both ordinary choices hold the previous endpoint
in Lookup. The final selector keeps it on an adjacent read offer.
An owed zero twin and a credited read turn also hold the endpoint, and a
returning twin lookup leaves it unchanged. Twin address selection stays
ahead of grant selection.
Loads also have a hit path beside the controller. In the cycle after a load
arrives, the L1D offers it to the array's hit port from registers, unless a
probe is in service, an owner holds its slot, or a holder blocks the read.
On the first offer, an aligned ordinary load can pass buffered stores
to disjoint words in its sector. The L1D samples the word conflicts on
arrival and keeps the sector hold if a store push or zero-twin allocation
could change them on the same edge. Atomic owners, frozen writebacks
and pending zero twins still block the sector. Attachments, misses, merges
and controller retries keep their sector checks through the masked write.
A bank refusal during a non-read controller lookup keeps the offer for another
attempt if no new load arrives. A refusal during a read lookup falls back to
the controller, so delayed hit-path retries do not add shadow lookups to
multi-stream read selection. A new load replaces a retained offer; the older load
remains in the read queue. An allocated store, a pending zero twin or a
writeback holding its sector blocks the retained offer, which then falls back
to the controller.
A hit on an immediately accepted offer bypasses `o_hp_dword` straight to the
read output register three cycles after arrival when it can accept and no
buffered ready read waits, retiring the slot directly; otherwise it advances to
stage 4 (`o_hp_data`) and completes the slot four cycles after arrival, leaving
like any other ready read. Retained offers start that pipeline when the hit
port accepts them. Both stage-3 hits and stage-4 slots are excluded from read
selection. A buffered store miss (while a 6-bit confidence counter stays in
32..63: reset and reloaded to 63 on stage-3 hits, decremented by 1 on stage-3
misses while a store miss is pending down to a floor at 31), four or more
occupied store records, or a live store miss with at least two buffered store records
(as of the previous cycle) also leaves out the load at stage 1, including a
retained offer, and the stage-2 slot, leaving the controller available for
store lookups and grants instead of taking shadow lookups ahead of the store
work. Read eligibility also feeds the registered read priority. A dropped offer
or an unselected stage-3 miss returns the load to ordinary read selection.
A controller read selected while the hit path holds it gets a shadow
lookup. It reads tags only, leaves replacement state alone and answers
nothing if either lookup hits.

When Idle selects the same load as the hit port, the two tag reads have
no intervening array write. With multiple endpoints the controller can
select a free load endpoint in Lookup and admit GetS on the stage-3 miss.
D then presents four clocks after an idle load arrives, two clocks sooner.
The shadow reply still counts the miss. It cannot acquire again or attach
the read to itself. A conflicting live endpoint, buffered or incoming store,
probe, drain, atomic, maintenance request or grant retry keeps the normal
path. An adjacent read offer, a new allocation in Lookup or an older hit-port
answer also keeps the original merge opportunity. An earlier hit-port miss
never authorizes a later request.
Hit-path hits train the stream detector through two entries on its second
input, which it compares apart from the controller's load reports and takes
in cycles without one; a hit only advances a confirmed stream, and one that
finds both entries full is dropped.
There are no E grants, silent upgrades or sharer hints.
The L1D has eight read slots and `L1D_NUM_MSHR` request endpoints.
The home has `L2_NUM_MSHR` fills and `L2_NUM_WB` victim write slots.
The CPU requires one fill for the head store plus one for each borrowed
lookahead store, up to 16 fills. Each fill has three read waiter seats. `L2_PREFETCH`, `L2_PREFETCH_DISTANCE`, `L2_PREFETCH_INFLIGHT`,
`L2_VECTOR_PREFETCH_INFLIGHT` and `L2_VECTOR_CROSS_PAGE` configure the home's
prefetcher (see The home's prefetcher).

L1D performance events count scalar CPU requests. CPU reads count at their
first permission lookup; a read that the hit path answers counts as an access
and a hit when it is answered, and its shadow lookup adds nothing. A merged
load without an earlier lookup counts as an access at its merge: a hit when
the row answers it, a miss when it attaches. Its events wait for a cycle
without another access event. The serializer captures merge identities and
the outstanding count together. It tracks how many deferred hits resolved
under a miss at that lookup and emits those hits first among deferred hits.
When hits from two lookups are pending, a counter read can include a newer
hit under a miss while an older hit with no miss outstanding still waits.
A later miss or completion leaves their classification unchanged. The
outstanding count continues to sample each cycle independently. Slot reuse
preserves captured events, and reset clears both captured and owed events.
The first write in a record counts at its first permission lookup, or at its
reused Modified write when consecutive store reuse skips that lookup (unless
a lookahead already counted the record). Each additional write combined by
the L1D counts as an access and a buffer hit
on acceptance, even before permission arrives. With the post-commit
write buffer, the L1D sees drain writes. Stores that merge into a single
drain contribute one write to this accounting. Cached SC
counts its first definitive classification: a Modified hit, including a failed
reservation, is a hit; a home acquisition is a permission miss. A first store
to S requires permission and counts as a miss. AMOs on Modified sectors count
as hits; other AMOs count as permission misses. Repeated lookups, probes,
speculative lookups and maintenance do not add demand events. Outstanding misses include unresolved
read misses, acquired store records, the head store waiting to acquire after
a miss, and a home SC until its result is presented. A failed SC waiting
for endpoint release has already resolved. L2 events
count shared demand lookups, the L1D's speculative GetS lookups, prefetch
lookups and non-maintenance PutM lookups. Private writeback events include
speculative fills that evict dirty sectors. Its fill count, prefetch fills
included, is at most `L2_NUM_MSHR`. The home counts a conflict when work in
progress blocks the requested line or the selected way of an otherwise
eligible fill. A maintenance hit uses the requested line as its selected way.
A PutM holding a victim can therefore count both a conflict and a slot-full
stall on the same demand retry. A hit that can proceed beside a PutM to the
other sector counts neither. Prefetch and maintenance follow the same
conflict rule. Demand slot-full stalls exclude both. A clean that retries
solely because no writeback slot is free counts neither stall. A DMA write
miss contributes a write-fill event. Probe data merges add no demand.
Events are registered at their source and use the cache-counter ABI.

The refill pulses count line reads rather than lookup misses. The L1I
counts allocations that fetch data from below, including the fetch
provider's next-line requests. The home counts each memory read at its
acceptance handshake, even if the read later fails or service stops before
acceptance. It classifies the read by the request that allocated the fill;
a demand joining a prefetch fill does not change its class. Zero fills send
no read. The coherent L1D leaves both refill fields zero. These events feed
the alternate HPM selectors described in the
[counter guide](../../cpu_and_mem/cpu/cpu_ooo/perf/README.md).

The generic `frost_cache` interface has no prefetch tag. Every allocation
that fetches a line contributes to `fill`, including stream-prefetch reads
in the generic cluster's L2 with `L2_PREFETCH`; `fill_prefetch` stays zero.
The SoC's L2 HPM events come from the coherence home, which distinguishes
prefetch requests from demand.

The hart uses source 0 and classes 0, 1 and 2 for data, instruction and walker
requests. The data class has one request identity per L1D endpoint, IDs 0
to `L1D_NUM_MSHR - 1`. The instruction and walker classes each use IDs 0
and 1 for two bridge slots. Each IF slot saves its L1I MSHR ID separately
from its coherent identity. IF and PTW data and errors register at G, after the
home has merged dirty probe data. Each slot completes C and U independently
of its reader response and accepts another request only after U. The IF and PTW
slots share `coherent_hart_cache`'s D and C arbiters with the L1D endpoints and
the Zicbom requester (the D arbiter passes through when idle and latches on
backpressure; the C arbiter is staged), and each class returns at most one
response per cycle.
Their G readiness uses the registered phase and full q match. The home admits
at most one live request per q and returns that request's address in G.
An assertion checks the address of every accepted grant.
`coherence_line_bridge` defaults to a response after U for other users.

Source 2 and class 3 identify
DMA, whose four-bit ingress ID occupies q.id. `coherence_dma_ingress` has
`SLOTS` admission credits, eight in the cluster, and holds each opaque ID
until its slot frees. For DMA, each slot decodes readiness and the free
slot index ahead of request valid. Four banks write the DMA packet on the
acceptance edge. In the FPGA implementation, a separate two-input LUT
drives each bank. The ingress presents requests in acceptance order without
waiting for earlier grants or releases. Each slot independently owns its request, grant, completion,
release and external response. G matches a slot by q alone: every live slot's q holds the
ingress's source, class and epoch 0 with a distinct ID. U also matches the
granted tid. An assertion checks that a matched G or U carries its slot's
address and a G its grant opcode. A slot offers C from the cycle after its G, and a fair
arbiter captures the selected slot's C metadata and holds its presentation. A
read's G carries its final data, so the read becomes eligible to respond on the
cycle after its G and pulses its registered response from two cycles after G; a
write responds on the cycle after its U. One response goes out per cycle, the U's slot first,
so no response comes later than the cycle after its U. A slot and its opaque ID
return at the later of the response edge and the U.
Different sectors can complete out of order. The AXI bridge buffers read lines
by ID and presents AXI read beats and write responses in burst order.

Fatal stop immediately lowers the ingress's request ready and prevents it
from starting another D offer. A D already waiting for ready keeps its valid
and payload until acceptance or reset. The cluster arbiter can already hold
that packet, and the home can take it on the first stop edge. In that case
the ingress advances the head to Sent on the same edge. The remaining
queued requests wait for reset.

Stop leaves G, C, U and the response register active for existing slots.
A read grant supplies the final data and error status. A write becomes
eligible on release. The ingress still sends each eligible response once
with its original ID, even if stop coincides with selection or the pulse
itself. Reset cancels any work still outstanding.

The hart line client reserves the slot and ID on the request handshake.
It captures the packet, destination slot and acceptance bit together.
The same four bank gates use this saved transfer one clock later, even
when the next request stalls or is cancelled. A request that becomes
the head immediately uses the captured packet on D. If D stalls, the
slot supplies the same bits on the following clocks. The register uses
the reserved slot's credit. It adds neither a credit nor a cycle before D.

Each slot in Sent samples the grant data while the ingress checks the
identity. Only the matching grant moves the slot into HaveGrant, so
the final sample stays fixed through the response. Both the hart line
client and the DMA port register the selected slot with the ID, error
and valid bits. Each doubleword uses its own copy of that selection.
Only HaveGrant and WaitRelease can supply a response, so the selected
data cannot change on the selection edge.

Channel arbiters capture the payload with the selected input and hold both
through a stalled presentation.
The home's probe, tag, update and PutAck arbiters use their captured
selection for validity. Each selected source holds its offer through acceptance.
For an absorbed reply, the engine saves the put ID and epoch for PutAck.
The held probe address and transaction ID supply the matching fields.
The reply check requires hart zero, and only a successful absorption can
produce this acknowledgement.
An idle engine that receives `i_work_valid` without an error offers its tag
lookup on that dispatch cycle and holds the offer in `Lookup` until the tag
arbiter accepts it. With `PARALLEL_READ`, an engine lookup that needs data
requests a parallel read of its set's ways (`i_req_spec`), while a prefetch,
`DMAWrite`, or Zicbom (`CleanBlock`, `FlushBlock`, `InvalBlock`) lookup reads
tags alone on both the tag-arbiter path and the `FAST_TAG_LAUNCH` direct-launch
path; a resident decision that needs data takes the parallel read
(`o_take_spec` / `i_resp_keep`) and skips the row-read port. A hit service with
no probe (`GetS`, `LoadReserved`, `GetM`, `GetMZero`) offers a quick result in
the cycle its row data arrives and enters `Result` holding the same payload. Its data valid is one flop, the array's registered
data valid for its token (`o_read_valid_onehot`), and its phase alone selects
the arriving sector for the result, so the arrival reaches only its offer.
Every offering engine's result is taken on its offer cycle: an engine's ready
is its offer, its registered slot match (`o_result_match`, set for every
offering engine, which the completions check against the slot table) and the
home's run flop. The completions take each engine's offer and result directly
(`RESULT_BY_ENGINE`): result buffer e belongs to engine e and loads its
engine's offer while it holds no ready result. Each slot updates from
every qualified offer carrying its TID, regardless of which offer supplies
the grant register. The home presents the lowest
offering engine's result, which an idle grant register loads on its offer's
edge (a ready buffer's grant goes first), so a quick hit's grant loads on its
arrival edge; the other offers wait ready in their buffers, which the grant
register serves in rotation. Each engine registers its result handshake
(`result_taken_q`) and leaves `Result` on the next cycle, offering nothing
meanwhile, so the handshake loads one flop per engine rather than the
engine's phase or the image registers. A free engine samples the write data
on each edge. A local copy of the Free state enables just these bytes. The
copy clears on dispatch and sets on reset, a retry or result retirement.
The dispatch edge captures the same packet as the control fields, and the
engine holds the bytes while busy.
An idle grant register loads on every
cycle (a ready buffer's grant, else the presented result) and is selected
when a buffer is ready or an engine offers.
A stop reaches the home through one flop. A home failure stops the home on
the edge that sets its fatal indication, and the fatal stop input takes effect
on the cycle after it rises. The stop suppresses probe and PutAck validity and
further array requests. Internal home and engine state changes are qualified
by that stop alone. Reset clears the control state, so a retained image or
write payload cannot start work.
Read arbitration selects pending read offers with its held one-hot mask in
four-port groups, then combines the group results.
Home stop clears its unaccepted selection. Accepted reads keep their tokens
through physical completion. A local fatal transition cancels an unaccepted
read.

The home admits twenty-four requests with distinct identities: twenty
hart and DMA requests, and four prefetches in four slots kept for them, so
neither kind waits for the other's capacity. Eight engines
share their image storage with the result credits. An engine hands its image
to completion ownership before G. A ninth result buffer, the forward buffer,
holds a fill's forwarded result, and its sector waits in a register of the
home. An idle grant register captures an accepted
result directly when no older result awaits selection; otherwise it takes the
next waiting result in rotation over the nine result buffers, whose stored
tid names the slot. The grant register presents G while it holds a grant. G
acceptance returns that image credit; the identity and physical way pin last
through U. Each request waits for
earlier requests to the same 32-byte sector: for a hart request's U, and for a
DMA request's result. A DMA requester keeps no copy, and its result follows its
probe service and array update, so its G, C and U order nothing after it. A
prefetch changes nothing a client sees, so it neither waits for nor orders
other requests.

The completion table records each slot's predecessors and the accepted
U release separately on the same edge. The release masks its column
in every row before the next dependency check. A per-slot flag records
whether the resulting row is empty, so a release can make a waiter
eligible on the next cycle even if the released slot is reused.

With `FAST_D` the home has a second D port, which takes the hart cache's
demands on the cycle they are presented (`coherence_d_fast_path`). Its
readiness, `o_fast_ready`, reads registers only: the home is running, a main
slot is free, no work is selected or eligible and, with `FAST_TAG_LAUNCH`, an
engine buffer is free. A demand presented while it is set takes the lowest free
main slot on that edge without the D port's checks, which the requester's
contract replaces: a legal hart demand, never `DMAWrite`, whose identity no live
slot holds (simulation checks each one). A free slot's order state
(predecessors, CMO dependence, no-fill mark) is cleared on every cycle, so the
demand takes none on its admission edge, and on the next cycle the completions
capture its order and its CMO dependence from the registered request.
With `FAST_TAG_LAUNCH` the demand is also selected on its admission edge.
The home compares up to fifteen block-address bits with each live, unhanded
main slot, three bits at a time. It registers the combined matches on that
edge in groups of five slots. Every earlier request that orders the demand is
a match. Any group with a match cancels dispatch and selection on the next
cycle. The demand then waits in the table with its exact order. Without
`FAST_TAG_LAUNCH` the group keeps the slot out of the table's eligibility
for that cycle. No work is dispatched on the cycle
after a fast admission but the demand itself, so the no-fill marks it sets on
live prefetches of its block, also on that cycle, precede every prefetch
dispatch. Write data and byte masks follow every header by one cycle
(`D_DATA_LATE`).

The completion table records the slot of each accepted header and writes
the ordinary D port's 256 data bits and 32 mask bits to that row on the
following edge. This works even when the fast port presents the next
header. Dispatch reads one row of distributed RAM. A direct demand can
be selected before that write. If the slot was idle on both preceding
edges, a shared sample supplies the same early value as the endpoint.
Each doubleword and its eight mask bits use a local copy of the selected
slot to read their bank and select the early sample. All copies load
with the work slot and hold while work waits for an engine.
A DMA write always waits for its own data. Tags travel with the header.
The parallel waiter records keep their full interface. The home uses
only their identity, address and opcode, so synthesis can remove the
unused per-slot data and mask registers.

The coherent L2 hashes its set index with `coherence_l2_index.svh`. For
`S = log2(sets)`, `W = log2(ways)` and `O = log2(line bytes)`, index bit `i`
is address bit `O+i` XOR address bit `O+2*S+W-1-i`; a bit beyond the physical
address width contributes zero. Bits above the whole cache capacity change
the upper set bits, spreading streams separated by a cache-sized stride.
Addresses within one aligned capacity-sized region retain their set relationships.
The tag remains the full physical address above `O+S`. XORing the same mask into a stored
set recovers the physical index for queries, victims, probes and writebacks.
Capacity, associativity and line sizes are unchanged.

The home, array ports and hazards, completion pins, and L1D store-ordering
checks use this same mapping. L1D's own tag and data arrays retain their
original index. The prefetch agent, directory and probe engines carry
physical line or sector addresses; they need no address translation.

`coherence_home_array` has separate tag-decision, data-read and masked-update
ports. Each request carries a response token, and the read data's valid is
also registered per token (`o_read_valid_onehot`). With `ULTRA` and without
`FROST_SRAM_MACROS`, and with `TAG_READ_LATENCY + 2 <= DATA_READ_LATENCY`,
the data array has a bank per way, indexed by set, and a
lookup with `i_req_spec` reads every way of its set on its acceptance cycle
while no data write of that set is in the write pipeline or on offer.
An unresolved parallel-read stage blocks data writes to its set until the
response keeps the selected way (`i_resp_keep`), drops the read, or the stage
expires.
An open parallel read can be kept only before stage `DATA_READ_LATENCY`.
`o_resp_spec` is restricted to open stages `0` through `DATA_READ_LATENCY - 1`;
an open read at output stage `DATA_READ_LATENCY` has no successor, produces no
valid data, and drops. Reaching stage `DATA_READ_LATENCY` open requires a
stalled Reply. The home drives response ready with `run`, which stays low after
a stop until reset clears the read pipeline. A clocked assertion checks that
the home never keeps an open read at the output stage.
The home control proofs check the keep invariant with `p_keep_before_final`
in the composed home, where a stop holds until reset.
In `ULTRA` builds without `FROST_SRAM_MACROS`, way selection reads the tag
RAM's fabric output register on the final tag-read cycle and presents the
response on the following cycle. Block-RAM and SRAM-macro builds use a single
`{way, set}` data array read after the decision and a registered `Select` cycle.
Replacement state changes when the consumer claims a tag decision. An
available miss response selects an unpinned way. Way claims enter through the
tag response port. Put and writeback address hazards are checked at response
acceptance. Tag updates exclude an unresolved lookup of the same physical
packed row. A pending tag update blocks further lookups to that row until the
update is accepted. Data hazards cover the read sample and the write input
registers through completion. Contending reads and writes alternate service
while prior operations drain. Masked updates preserve sibling sectors.
The capture proofs leave RAM outputs free, so the array's byte proofs cover
row and bank addresses by checking the returned bytes.

The D channel's `non_alloc` hint steers streaming DMA misses to way 0.
A single held pin makes the miss retry. If a hit pins way 0 in the same
hashed set after the request's first tag decision, the completion slot
remembers that event until Release. Subsequent dispatches of that request
use normal replacement, so alternating hits cannot keep an otherwise
available way idle indefinitely. An attempt already in flight keeps its
placement policy. The single-way configuration has no alternative way.

Hits always use their resident way. All attempts respect completion pins,
active fills, puts and victim conflicts. Streaming DMA reads and writes
probe private caches and merge dirty bytes just like allocating requests.
Misses still fetch and install cache lines.

A miss can retry indefinitely if other requests keep every way of its set
pinned or claim the available victim on each retry, even when every earlier
holder eventually releases its way.

`L2_NUM_MSHR` fill controls own memory-read IDs 0 to `L2_NUM_MSHR - 1`. A
fill has three read waiter seats. A demand fill's primary request, the
request whose decision allocated it, takes the first; a prefetch's fill
starts with none. Parked requests release their engine and
image credit. A request waiting for a way or resource retries from completion
metadata. A reader admitted behind a management request to the same home
line waits for predecessor release before taking a waiter seat. This lets
the earlier fill give up its way so the management request can recall it.

A primary GetS, LoadReserved, GetM or GetMZero, whose hit service would read
the row and send no probe, is granted from the fill's line (Zicbom CMOs also
return GrantAck through the forward buffer; see Zicbom write-back). Once the fill holds its
line and its victim handling has let the install begin, the fill offers the
primary's sector; fills that may forward take turns. The selector forms its
blockers in groups of three ready/preferred pairs before reducing the groups.
Each fill records its primary's identity at allocation, so the forward's
result comes from the fill's registers. The completion table accepts the
forward while its forward buffer is free: the primary's slot leaves its seat
and takes its result, its completion pin on the fill's way and the forward
buffer on one edge, and its G follows as any buffered result's.
The fill blocks its whole line until the install completes, so a
PutM, a probe or a replacement of the line waits for the install, and the
G can precede it. Every other primary, and every waiter, takes the path
below.

A successful fill wakes its waiters on the cycle after the array
accepts its installation update, and admits no waiters from then on. The
wake leaves out a primary that waits for its forward; that primary keeps its
seat, and the fill its line, until the forward is accepted. A waiter
whose tag decision precedes the installation's completion finds the fill
blocking its line and retries without parking. Waiters reenter array and probe
service in sector order and sample the current resident bytes.
A successful fill's way pin lasts until its install completes and its final
waiter, or its forwarded primary, has taken a completion pin. A failed fill
wakes every seat, its primary included, with the error, transfers its error
to completion metadata and releases its control before the waiters dispatch
in sector order.

Fill waiter ranks are independent of the available-seat count. A balanced
prefix network counts up to three eligible entries before each candidate. Each
fill stores its occupied seat count beside the seat mask. Allocation, joining
readers, handoff, a forward and error cleanup update both on the same edge.
Seat joins, retirements and error cleanup keep their priority over allocation.
The mask prepares the allocation and non-allocation outcomes before selecting
between them. Whether a decision is a reader that can join a fill is the
decision's last term to settle, so each fill's added seats and their count, its
mask and the parked set are formed for both values of that term (a fill that is
ready to join reserves the joining seat in one selection and not in the other),
and the term selects last. A fill's image takes the memory response or the zero
fill's clear, through its data input. The clear is registered: it takes effect
on the edge after the zero fill's allocation, while the fill waits in
FillMemory or FillRecall and neither installs nor forwards, so the allocation
decision reaches one flop per fill rather than the image bits. A joining engine
uses one seat before the queued waiters. Ready work precedes other eligible
work. Both classes compute their circular priorities independently before
selecting a one-hot position and an encoded winner. Parking capture and the
selected-slot mask read the one-hot position directly. The prefetch slots share
one place in that rotation, after the other slots; it offers a prefetch slot
chosen in rotation among them on the previous cycle, leaving out the slot being
dispatched. Work selection captures a one-hot slot mask beside the slot index;
waiter eligibility and the prefetch offer exclude that registered mask without
decoding the index. Work selection also captures the selected slot's next
parking state in groups of two slots beside its slot index. Each group combines
its park inputs with qualifiers computed independently of those inputs. The
parking table also combines each park event with precomputed priority and hold
terms. Dispatch reduces the registered groups four at a time before its final
selection and stop gate. While a selection is held, the groups follow its
slot's parking updates and only that slot's group may be set. Idle group values
are unobserved. A selection captured with a simultaneous fill park is canceled
before allocating an engine or image credit. The tag decision carries its
captured query address through conflict and replacement checks. Engine address
pins exclude only valid victim lines. The write-back comparison also uses
an invalid way's stored tag. A miss that selects the way retries while a
write-back of the line named by that tag awaits B. A successful B releases the
write-back, and a failed B is fatal. Physical way pins and fill claims also
govern an invalid way's reuse.

Two ordinary PutM controls have frozen payload storage and independent array
service. The completion table reports all live non-prefetch matches for the
selected 32-byte sector (`o_put_busy`). Only issued matches (`o_put_issued`)
hold W. Dispatch or forwarding starts that protection and retry or Release
ends it. A queued request can wait for a predecessor that needs to drain W.
A PutM accepted before or alongside dispatch blocks the later tag decision
through WA. A retry that parks behind a fill still observes the fill's block
and victim locks. Probes already in service retain their absorption path.

Round-robin arbitration rotates tag decisions, row reads, masked
updates, probes and acknowledgements; results are taken as they are offered. Once the RAM samples a row,
a masked update can proceed while its read result travels to the engine.
An unresolved parallel read holds every way of its set.
Resident data reads overlap
probes. Dirty probe bytes override the resident snapshot regardless of arrival
order. DMA byte enables apply after that merge. The final service edge
combines every completed input before the masked update or result becomes
eligible. The engine prepares separate byte masks for service with and
without an acknowledgement. Only the first mask needs the write-ack
handshake to enable the merge. Error replies preserve dirty ownership.
Probe replies have separate ownership from CPU reads, pending stores and
PutM presentation.
A pending probe reply prevents local grant selection until R acceptance,
except for a probe page filter answer. After its Lookup cycle, Idle can select
local work while R waits, unless another probe waits on P.
Grant application requires the private request endpoint to accept the grant.
ReadOnceIF, ReadOncePTW and DMARead use ProbeSnapshot. It returns the
installed sector and grants the reader no data-cache permission. A resident
M sector keeps M. Its first snapshot supplies all 32 bytes and marks the
tag home-current. The home persists those bytes in L2 before GrantData.
A repeat snapshot of that version acknowledges M without reading private
data. Each local data installation clears the bit. A displaced M sector
needs a PutM only if its installed bytes are owed to the home. A matching
frozen PutM supplies its full image and keeps its identity through WA.
Keeping M saves a later successful SC a permission request.
When the array is ready, a snapshot of newer resident bytes takes
two data-read clocks and one tag-update clock to mark the sector
home-current.
A home replacement or `cbo.clean` that recalls a resident M sector
uses the same two data-read clocks and one tag-update clock to
downgrade it to S.
A store fill that displaces an M victim whose bytes are owed to the
home takes two clocks to read them and one to freeze them for PutM
when the writeback slot is ready.
A ProbeRead of M merges dirty bytes and leaves S. ProbeInvalidate leaves I
after the CPU cut. CheckSC returns the selected reservation result.
An ordinary probe starts its tag request on P capture when the array is ready,
unless the probe page filter's defer mode moves a snapshot or read probe's
request to Lookup.
Its reply forms on the edge that applies its state update, or on the lookup
edge when no state changes, once the required cut is done. A state-only array
update needs no data-write wait. A held R preserves its payload and prevents
another P capture.
The reply's set condition is prepared from the lookup, update and reply phases
before R readiness clears its valid bit. A simultaneous new reply takes priority
over acceptance; reset clears the valid bit in its own flop.
CheckSC samples the reservation after capture.
Probe lookups read private data only for an M hit. A clean read probe leaves
the tag and bytes untouched. The first snapshot of an M version, a downgrade
from M and an invalidation of a resident copy update only the tag.

### Probe page filter

`coherence_l1d_page_filter` lets the L1D answer a ProbeSnapshot, or a
ProbeRead that recalls a victim (reason Replace, which a `cbo.clean` recall
also uses), for an absent 4 KiB page without an array lookup. Up to 256 buckets, one
per set for smaller L1Ds, each count the valid tags of the pages that hash
to them. The hash folds the page number by XOR,
so each aligned block of as many pages as buckets takes every bucket once,
though not in page order (with 256 buckets, pages 255 and 256 take buckets
255 and 1). The counts follow the array's
tag write port. A shadow holds each way's validity and bucket, one block RAM
per way. The tag write reads its set. The next stage takes the replaced
way's entry, forwarded when the previous edge wrote that way, writes the new
entry, increments the new bucket and decrements the old. Increments and
decrements accumulate in two arrays modulo `2**PROBE_FILTER_COUNT_BITS`
(eight bits by default, which count one fully resident page's 128 sectors
exactly), so a count is their difference. An increment that would reach the
modulus sets the bucket's sticky saturation bit, which clears only on reset
or when no tag is valid, no tag write is in flight and nothing is live. A
bucket is clear when its count is zero, it has not saturated, no registered
tag write to it is in flight, and no request endpoint, store record or
write-back slot holds a sector of a page in it. The L1D asks only from Idle,
which never updates a tag, so no write on the tag port shares the answer's
cycle.

The filter's answer reaches only flip-flop inputs. The P ready signal,
the capture condition and the hit path see no new logic. Defer mode is a register that
the previous snapshot or read probe's answer sets. A snapshot or victim
recall captured in defer mode whose bucket is clear is answered by the
filter. R is valid on the next cycle with ProbeAck, Invalid and no data.
The controller makes no array request, and the probe never holds off the
hit path. In defer mode a snapshot or read probe does not launch its lookup at
capture, so one whose bucket is not clear launches from Lookup a cycle later,
as a probe captured while the array is busy does. Atomics, an LR
reservation, maintenance, an owed `cbo.zero` twin and a cut in progress keep
every probe on the full path. ProbeInvalidate always takes it, with the CPU
cut that clears L0 entries and reservations. CheckSC takes the full path
and checks the reservation without starting a cut. Only ordinary Lookup
requests are suppressed on a fast reply. Idle launches and all three
write successors still use the array request handshake. A stalled fast
reply holds every R bit and blocks new probes and write overlap. Independent
local work can resume after its Lookup cycle. If a stop freezes Lookup,
the request stays canceled until the controller advances, even if R has
already accepted the answer.

`PROBE_FILTER` selects the mode, by default from the `FROST_L1D_PROBE_FILTER`
macro (2). Mode 0 removes the filter. Mode 1 counts what the filter would
answer without changing any reply or timing. Mode 2 answers. An L1D with one
set builds no filter. `o_probe_filter_events` pulses `would_skip` for a
captured probe the filter clears, `skipped` for one it answers and `forced`
for a captured snapshot or read probe that takes the lookup.
`coherent_hart_cache` passes them out as `o_l1d_probe_filter_events`, which
no hardware performance counter selects yet. Simulation prints totals since the last reset if the
filter records a lookup or a probe it can skip.

Every M sector has a resident L2 merge destination, or a fill that blocks
its line until the destination is installed. Clean S and L0 copies
may outlive an L2 replacement. Replacement recalls every victim sector
without a directory hint, merges dirty replies, and freezes the complete
victim image before reusing its row. A valid victim reserves one of the
`L2_NUM_WB` (four by default) writeback slots before its first recall. Detached
writes use memory IDs `16` through `16 + L2_NUM_WB - 1` (16 through 19 by default).
The physical address stays locked until
a successful memory B response. A failed fill cannot expose the detached
victim tag. Grants pin their destination through C and U. An absorbed PutM
keeps its exact slot and epoch until WA cancellation. A completion with no
pending cancellations becomes eligible for U on the following cycle. A fair
arbiter holds each U presentation through acceptance. An ordinary PutM
owns its control through WA. DMA reads collect dirty private data; DMA
writes merge only their selected bytes after invalidation.

A single register holds the most recent recall reply and a bit per
writeback sector marks where it belongs. A matching reply is part of the
image immediately and takes precedence over a simultaneous array return.
The held image incorporates it on the next edge, including after a recall
error stops new work. A later array return can replace only sectors still
eligible for array data. The owner must finish recall and pass through
`FillDetach` before memory can select the frozen slot. No pending reply
remains for that slot, so memory reads the held image directly.
With RVY the two capability tags of each sector follow the same registered
reply destination and array selection as its bytes.

An L2-resident DMA read with no dirty probe data returns the resident image
without a data-array write. Fills and dirty replies reach the array before
the home grants the read.
A resident DMA write reads the L2 tag and writes its byte enables without
reading the data array. A dirty probe supplies the complete private sector
before those byte enables apply. The engine checks each address byte and
both halves of the transaction ID in parallel, comparing at most three
bits in each group. The update preserves bytes outside its mask and every
byte in the sibling sector. A miss reads the victim and fills the
requested row before applying the write. GrantAck has zero data.

The home arbitrates held probe packets from engines and fill controls.
The L1D registers one copy of the R transaction ID and sector address
(`addr[P-1:5]`) per resident engine on the same edge as the reply.
These keys clear with the reply and hold with it under backpressure.
The direct link carries them on separate wires. A registered link supplies
the keys from the arriving R packet. Fill recalls use the shared R fields.
Each engine checks the full address and identity and selects the replying
sector separately for each 64-bit word. On the same edge a dirty reply
overrides the row read, and a completing DMA write overrides just its
enabled bytes.

The fatal stop qualifies probe service. The L1D checks probe validity, opcode,
probe and reply occupancy, the local turn and the registered stop condition
in parallel with the Idle decode. An eligible invalidation in Idle asserts the
cut hold on the capture cycle. A resident cut holds it until CutDone.
While the hold is up, the CPU gives no cached store L0 update permission
([load queue](../../cpu_and_mem/cpu/tomasulo/load_queue/README.md#cached-stores)),
so no store makes an L0 entry of the line valid between the cut's L0
query and its invalidation.

The CPU cut stops local load launches at invalidation-probe capture.
It does not retire an outstanding GetS. After release a load may attach
to a miss allocated before the cut if the sector still waits for its grant.
For example, a GetS held on D during a DMA invalidation enters the home
after the DMA write has taken its place in the sector order. Both reads
use the bytes from that ordered grant.

The same attachment is possible at the cache ports during a FlushBlock.
The home finishes the flush, including the backing write response, before
granting a GetS ordered behind it. In the issuing hart older loads have
retired before `cbo.flush` drains and the store queue holds younger loads
of that block until completion. A discarded read can remain in the table.

The capture address marks matching response owners before
that edge, preventing an L0 fill or LR reservation from a crossing response.
An unrelated LR keeps its reservation eligibility.
Invalidation covers L1D, L0, live read slots, reservations
and returned-load observations held until retirement. Delayed invalidated
LR responses cannot establish a reservation, and stale responses cannot
refill L0. Matching loads that cannot try a local result, or loads blocked
by a selected atomic, are parked until a holder changes so that unrelated
rows can issue. Cut admission and replay marking run in parallel with the
probe's array lookup and state update. The probe reply
waits for both operations. An admission answer is clean when the CPU holds
nothing for the line: no L0 entry at its dword indices, no cached load or
reservation on it, and no live or pending observation of it. A clean cut
skips the CPU invalidation and its wait: its global issue gate ends at the
clean answer, since nothing needs replay marking, and its reply still waits
for the array lookup, the state update and any write-back absorption.
Otherwise the global issue gate ends after replay marking is effective. In
both cases the matching-sector gate lasts through reply acceptance.

The atomic guard arms when idle on a candidate whose tag is the valid ROB
head, unless an entry vetoes it in that cycle. An active guard retires on its
commit and releases once retired or faulted with the home idle. The guard
registers those inputs as they arrive, at the end of the ROB head's commit,
trap and xRET logic, and forms its active and retired outputs from the
registered values on the next cycle, which equals registering its next state.
The atomic guard captures the candidate tag while idle and holds it while
active. Only an active context qualifies the tag.

Cached SC and AMO requests on resident Modified sectors complete locally.
The L1D checks registered lookup results after older stores have installed,
with endpoint 0 idle and no same-sector acquisition or frozen writeback.
It holds the service engine through the read, tagged write, array installation
and registered release. Probes, grant installation, replacement and maintenance
wait during that interval. The saved sector image supplies the masked write.
A local atomic allocates no home identity and sends no C or U.
A Modified hit blocked by a same-sector endpoint or frozen writeback repeats
its lookup until that conflict clears. SC retries take priority over reads
between those lookups, which can delay unrelated array service.
The atomic address, size and tag are captured at SC acceptance or AMO
classification. A local AMO also captures its read slot. The owned context
holds through installation and release.

The CPU arms a tagged ROB-head context before cache presentation. The active,
unretired context identifies a valid ROB head. Interrupt and debug entry
cannot cancel that context. Protection ends after both retirement and release.
A fault in the selected instruction releases the context only after cache
ownership ends. A completed single step prevents the following atomic from
acquiring ownership.

Local SC checks its exact physical reservation address and W/D size before
success. Failure returns one result without a write. Success holds pending-write
ownership through result delivery, retirement and the tagged SQ write. An
interrupt or debug drain cannot stall the protected owner's retirement. The
reservation stays valid through the registered SC write-done pulse and clears
on the next rising edge when the load queue samples that pulse. The CPU's older-store drain, AMO
load dependencies and invalidation replay rules order every aq/rl encoding.

All other atomics acquire through the home after draining the endpoints.
SC checks its reservation after home resource entitlement; a passing CheckSC
uses a self-ProbeRead to collect dirty data without cancelling its reservation.
The home lock spans the SC's tagged SQ write or the AMO read/compute/write.
C reports the completed write. U releases home ownership; CPU protection
also waits for retirement.
Clean faults dispose C/U before precise exception entry. Dirty errors hold
ownership and raise the cluster fatal indication until reset.

Walker reads use ReadOnce.PTW and instruction refills use ReadOnce.IF.
The home probes the L1D and merges dirty resident or absorbed PutM data into
its response. FENCE.I and SFENCE.VMA drain older committed stores through
L1D installation, invalidate L1I and reset the fetch generation. Dirty L1D
lines can remain resident. L1I drains both MSHRs and pending refill and response
stages before its invalidation sweep. A pre-fence fill cannot install after
that sweep. A bridge that already answered its reader can finish C/U after
fence completion without returning another response. Fence completion also
waits for instruction-copy writes outside the home through `i_imem_sync_done`.
FENCE, Device publication and serializer drains include pending committed
stores and the selected SC write. They do not require all dirty L2
bytes to reach external memory.

The `coherent_hart_cache` formal target composes its maintenance controller,
IF/PTW bridges, the walker and the home service engine. Small private-cache
models represent eight ordered combining records, delayed installation, dirty eviction,
PutM absorption and two instruction fills that drain during invalidation.
The driver accepts one, two or four scalar stores before checking maintenance.
A separate 240-cycle schedule supplies 67 scalar stores and holds installation
until four of the eight records are occupied (the single-sector model combines
32 stores per record, so filling all eight records would require 194 stores and
exceed the 240-cycle maintenance budget; full eight-record occupancy is covered
directly by `coherence_store_buffer` and `coherence_l1d`). Its final scalar supplies distinct PTE
bits. The schedule checks store drain, fence completion and the final value
returned to instruction and page-table consumers.
Modified hits merge locally; acquisitions merge with captured grant data.
An independent byte-mask reference checks the installed image. Stores wait
for pending writeback completion before acquisition or installation. A resident
sector can be evicted while another store remains buffered. The home contract
has one entry per IF slot and a third shared by other classes. It preserves
full identities and same-sector ordering through U while the service engine
processes requests serially. The proof tracks a stored PTE version
through the home and the returned IF/PTW data, response IDs, discarded walks
and access-fault classification. Component targets check array storage,
endpoint ownership and arbitrary-byte merges.
Covers exercise discarded responses, two outstanding instruction fills,
fence completion with an answered IF transaction awaiting U, reused MSHR IDs,
installation before U, local store hits, partial-store reacquisition, and
IF/DMA/NIC contention with delayed completions. Store/writeback covers check
post-fence visibility after ordinary PutM acknowledgement and probe absorption.

### The home's prefetcher

`coherence_prefetch_agent` is the home's source 3, one of four inputs to the
cluster's D and C arbiters alongside the hart cache, the DMA ingress and the
hart's line client. Two `l2_stream_prefetcher` tables read a registered copy
of the home's D acceptance, which adds no load to D readiness. The four data
streams train on hart 0's class 0 GetS and GetM requests and selected class 3
DMARead requests, including L2 hits. The two instruction streams train on
hart 0's ReadOnce.IF refills.

Only the VMU's cached read IDs 2 through 7 can train from class 3. The
misaligned-access engine uses IDs 0 and 1, and external DMA uses source 2.
Vector writes do not train the table. Device and uncached transfers bypass
the line client. To limit redundant lookups on hot streams, the agent samples
eight accepted VMU reads after reset or a registered memory read event
(`fill` or `fill_prefetch`). A new event restarts sampling, so prefetch
refills keep a cold stream advancing even when demands hit. A read accepted
during a restart uses the previous count. After eight samples an exact
successor can still advance a confirmed vector entry without creating a
stream or making new predictions. This keeps the page history through a
run of hits near a boundary. A sampled advance resumes prediction. Scalar
and instruction observations have no sample limit.

Two consecutive L2 lines confirm a stream. A second sector of the same
line counts as a sample but cannot advance the stream. A vector advance
makes the entry a vector stream. A scalar observation of the current or
next line clears vector ownership and page history, as does replacement.
The table requests up to `L2_PREFETCH_DISTANCE` (8) lines ahead, each line
once while the entry holds the stream.

With `L2_VECTOR_CROSS_PAGE=1`, a vector stream can read into the next
physical 4 KiB page after two consecutive page transitions. Each transition
requires a vector read of the last line followed by one of the first line
of the next page in that stream. The agent checks the cached DDR range
`[DdrBase, PmaCachedLimit)` before tracking a vector read (equal to
`[DdrBase, DdrLimit)` without an RVY tag table). The table requires
room for the entire next page and can speculate at most eight lines into
it. A prediction grants no permission to a later load. Scalar, instruction
and component streams always stop at the page boundary.

The home must report room to load a scalar or instruction prediction.
This registered hint requires more than `PREFETCH_RESERVE` free fills
and, when the home has multiple write-back slots, at least two free
slots on the previous cycle. It can defer hits and cold misses too.
Loaded offers keep their addresses and identities, and the home checks
allocation at lookup. A lower count of prefetches declined for
write-back pressure can therefore reflect fewer offers reaching the home.
A vector candidate checks `L2_VECTOR_PREFETCH_INFLIGHT` (6). The agent
counts occupied non-maintenance fills plus predictions in the request
registers and endpoints still awaiting a grant. A fill and its lookup
can briefly count together. A demand refill and the next seven cycles
limit the vector candidate to the ordinary data budget and require room.

In a quiet interval, one returned memory read can start the next vector
lookup while the home installs the line. The agent spaces vector lookups
by at least `VECTOR_INTERVAL` cycles (15). A return can advance one
lookup for `RETURN_WINDOW` cycles (8), at most one interval. This keeps
a burst from spending its lookahead on lines that would find the fill
slots full. A lookup never guarantees a fill. The home applies its own
reserve at the allocation decision. A request identity can return well
before its fill finishes, so six fills can overlap without increasing
the number of completions. Setting the vector budget to zero selects the
ordinary room check without pacing.

The instruction table enables `IGNORE_BACKWARD`. A refill up to
`2 * L2_PREFETCH_DISTANCE - 1` lines behind an entry's last line in the
same page leaves the entries in place. Refills farther behind can replace
an entry and train a stream.

Each request goes out through the `coherence_request_endpoint` of its
identity {3, 3, id}. The data table owns the first `L2_PREFETCH_INFLIGHT`
identities, 0 to 2 by default, and the instruction table the identity
after them, 3 by default; each table takes the lowest free identity of its
own. Held
arbiters merge the endpoints' D and C offers. An identity stays occupied
from its D through G, C and U, and returns to its table at U. A predicted
line that a live identity already holds is dropped and its table id
returns at once, and the instruction table yields to a data request for
the same line, so no two live identities hold one line. While a DMA request
is offered or outstanding, and for seven idle cycles after the last one
drains, `coherence_prefetch_pause` holds new requests; admitted ones go on.
Fatal stop blocks training and admission, and occupied identities keep
their protocol state.

A Prefetch is a line-aligned D with no data, and the home answers it with
GrantAck after one lookup. A resident line stays as it is: the prefetch takes
no way pin and sends no probe, read or update; the hit updates replacement
state as any hit does. An absent line gets a fill only if more than
`PREFETCH_RESERVE` fills are free (a quarter of `L2_NUM_MSHR` in the
cluster), at least two ways of the set are available, a valid victim finds
two free write-back slots, and no hart or DMA request for the block was live
before the prefetch's dispatch to an engine. A prefetch therefore never takes
a reserved fill, the last available way or the last write-back slot. In
every other case, a fill of the block in flight or a blocked block included,
it completes having done nothing. It never retries, joins a fill or waits for
one, and it takes no place in the sector order. Its fill starts with no seat
and does not wait for the identity, which may be released first; demand
readers that arrive meanwhile take its seats and wake at the install. Prefetch requests use
normal allocating replacement; the DMA non-allocating way-0 policy does not
apply to them.

The four prefetch completion slots hold source-3 requests alone. Their
grants share the result buffers and the grant register with hart grants,
but the agent takes every G and U for source 3 when it is presented, so the
cluster returns their readiness for source 3 unconditionally and those slots
capture their G without it. An error
response to a prefetch fill frees the fill without an install; the prefetch
itself completes without an error, demand readers seated on the fill wake
with the error, and a later demand miss reads the line again.

An engine serving a prefetch protects no victim, and a prefetch slot never
makes a PutM wait: the completion table's put check leaves the prefetch
slots out, so the agent's live identities hold no PutM back however long
they stay. While a PutM is neither accepted nor absorbed, its Modified
sector keeps a resident L2 merge destination, so a Prefetch of that line
allocates no fill and creates no owner that blocks W acceptance. Repeated
Prefetches of the sector therefore cannot keep the PutM from being accepted
or absorbed. A prefetch fill of another line can take the line as its
victim; replacement then holds the victim through its recall, which absorbs
the pending PutM before the row is reused.

The unit benches `coherence_home_completions`, `coherence_home_completions_fast_tag`, `coherence_home`, `coherence_home_fast_tag`, `coherence_home_rowread`, `coherence_home_equal`, `coherence_cluster`, `coherence_cluster_fast_tag`
and `coherent_cut` cover controller ownership, inclusion, cuts, atomics,
probe service and the DMA sector handoff, parallel way reads beside set writes
and back-to-back lookups, UltraRAM row reads after the decision
(`PARALLEL_READ=0`), direct D selection and direct tag launch into an idle array
(`FAST_TAG_LAUNCH=1`, default `1` through `HOME_FAST_TAG_LAUNCH` in the platform hierarchy and `0` in standalone home and cluster harnesses), the fast D port in both
modes (the cluster and prefetch harnesses use `coherence_d_fast_path`), and a primary granted from its
fill's line before the install completes. Their prefetch cases cover the slot
partition, the no-fill flag, prefetch fills that install, take a demand seat
or fail, the fill reserve, the last available way and the last write-back
slot, PutM beside live prefetches, and a demand that replaces lines held only
by prefetches. `coherence_prefetch` and `coherence_prefetch_equal` run the
agent against the home at both line sizes. `coherence_cluster_misses` repeats the cluster cases with three
L1D request endpoints, including several loads in flight.
`coherence_l1d_stream_*` checks look-ahead capacity, occupied response IDs,
resident hints, error disposal, cancellation and atomic drain. With eight
endpoints it fills all eight store records, starts four store acquisitions
and services four independent read misses before the head grant. It also sweeps
PutM acknowledgements across a load or LR lookup and checks that a waiting
SC acquires its own sector before the read miss retries.
`coherence_stream_dirty` checks frozen dirty ownership and writeback errors.
`coherent_stream_order` composes speculative fills with the LQ and ROB to
check clean invalidation, stale observations and same-address load replay.
`coherence_cluster_stream` enables look-ahead in the shared cluster cases.
`coherence_readers` controls grants and releases around the real L1I, fetch
provider and PTW. It checks overlapping fills, invalidation, discarded fetches
and walks, errors, reset, fatal stop and reuse of reader IDs before U.
It drops a fence after the first invalidation, refills the line and checks
that a reissued fence invalidates it again before acknowledging.
Its L1I eviction test checks that five successful reads of distinct same-set
lines evict the target. When the first two refills fail, the target still
hits after five reads and is evicted on the sixth.
The whole-SoC program configurations use this hierarchy.
`coherence_store_buffer` checks the four-record limit, its expiry and reset,
combining credit, and eight-record full, partial and zero streams during a
head miss. `coherence_l1d_store_stream` checks ordered store installation,
combining, independent grants, duplicate-sector exclusion and read turns.
It checks both overlapping and disjoint loads while a miss holds four
scattered records. It buffers a successful load grant and an endpoint-zero
LR error while a `cbo.zero` lower sector installs, and checks that neither
completes until the owed twin has installed. A completed load grant supplies
read service between resident stores while another read waits. A head store
that misses while both write-back slots
are live acquires on endpoint 0 as soon as one acknowledgement arrives, ahead of
a younger store that lookahead could otherwise have acquired first. A probe, a
read demand or a load grant that becomes selectable ends that wait, and a head
store whose miss finds the free slot held for a waiting load grant returns to
Idle without waiting.
`coherence_store_pressure`
holds both dirty victim slots and delays endpoint releases while ordinary loads
and probing DMA requests use the production home.
A second case in this target and its `_link1` variant returns the two held
writeback acknowledgements on separate DMA grants. It checks that the demand
miss and ordered stores, including a borrowed store, drain within 320 cycles
of the first acknowledgement. It then flushes the stores and checks every
dword in backing memory across the CPU and DMA blocks.
G and U route by message source identity, splitting source 0 between
`coherent_hart_cache` and the hart's line client on `port_class == 3 && id <
HartLineIds`, and routing inside `coherent_hart_cache` by `port_class`. Fair C
arbiters select among the hart cache, DMA ingress, prefetch agent and
line-client inputs in the cluster, and among the L1D, instruction, walker and
Zicbom inputs in `coherent_hart_cache`. Each
arbiter holds its selection during backpressure and acknowledges only that input.
Every C source, including each DMA ingress slot, holds its offer until
acceptance, so these arbiters present their captured selection as C validity.
The hart's D arbiter (`coherent_hart_cache`) uses `HOLD_VALID=1` and
`BYPASS_IDLE=1` so an idle arbiter passes a picked hart demand straight through
on arrival and latches it only on backpressure. In the cluster
(`coherence_d_fast_path` in `frost_cluster_memory`), that demand reaches the
home's fast D port on the same cycle while the cluster's registered D arbiter
holds no selection and the home reports fast room; otherwise it takes that
arbiter, with the DMA ingress, prefetch agent and line client, whose register
feeds the home's D port. The arbiter presents its held selection as D validity
(every D source holds its offer until acceptance). Its payload register loads
the hart's packet while the hart offers with the rotation's priority, else the
other sources' pick, which reads none of the hart's signals; while the fast
port takes such a priority offer, the arbiter latches nothing on that edge (the
other sources offer again on the next cycle), so the fast port's ready reaches
only the held selection. Neither port's readiness depends on the hart's live
packet: the fast port's ready reads home registers only, and the main port's
ready reads the cluster's registered payload with them.

The `coherence_array_equiv` target checks that the serial array matches,
output for output on every cycle, a reference array with one data RAM of
`{way, set}` rows and a replacement RAM written whole, also with hit-port
reads beside the lookups. The `coherence_array` target checks the hit port's
tags and bytes against the values written before its read edge, and that the
port never reads the banks beside a data-reading lookup or a write to its
set. CI runs the array and controller proofs in `coherence_l1d_overlap`
to check write completion, physical row exclusion, hit-port draining and
read ownership. Selecting the target explicitly also checks symbolic
byte preservation. Two load endpoints return consecutive grants with
responses held, covering a second tag read during retirement and a same-set
conflict.
The `coherence_array_progress` target compares the controllers of two
arrays with independent load inputs. The `coherence_store_bank` target
tracks scratch rows through the L1D to masked writes, frozen victims, probe
replies and load answers.

The `coherence_store_buffer` target proves scalar and byte conservation by
induction. It checks the watched byte at the head and its transfer to RAM
on the following edge. A 48-cycle saturation case holds an older record while 33 writes
target one younger byte, then checks the split at 32 contributors and ordered
drain of all records.

The zero-control BMC also uses three buffer-state facts proved separately
with free data, reset and handshake inputs: the next pointer is the head plus the count modulo four,
and occupancy and valid flags agree while no invalid occupancy change has
occurred since reset. The observer records such a change and disables the
last two facts afterwards; it constrains no input. The matching component
cover reaches four occupied records with these facts active. These checks
are enabled only by `STORE_BUFFER_STATE_LEMMAS` in the formal tasks.

Formal targets `coherence_home_completions`, `coherence_control`, `coherence_array`,
`coherence_home`, `coherence_prefetch_agent`, `coherence_prefetch_pause`, `coherence_l1d` and `coherent_cpu` check endpoint service,
representative byte values, bounded controller transitions and CPU ownership.
The `coherence_l1d` target also runs the L1D with three request endpoints and
checks that no two live endpoints hold one sector, that no load endpoint is
live beside a granted home atomic, that the hit path holds valid unanswered
load slots and answers each at most once, also against grant answers and
merges, that a lookup of a slot whose hit it holds is a shadow that agrees
with it, that a local atomic excludes its sector and endpoint
0 while blocking service, and that a load grant installs with a free WB
slot. Its eight-endpoint stream tasks check speculative ownership and
separation from demand response masks, and cover two accepted hints, demand
attachment and simultaneous LR/AMO admission. Three-endpoint grant-turn covers
witness used, empty and cancelled opportunities and a held probe reply followed
by local service. `coherence_read_stream` proves the three-miss confirmation
rule, cancellation and page-bounded cursor, including simultaneous demand
advance and hint consumption and advances from its second hit input.
Separate conflict proofs check both selector values with arbitrary controller
state. They match the control configurations: one and three endpoints without
look-ahead, and eight endpoints with look-ahead. Each control task uses its
matching guarded conflict identity as a lemma. The one-endpoint zero-line,
full-line and withdrawn-put control tasks and the zero stream line task also
assume the store buffer's helper lemmas, which relate its occupancy count,
pointers and valid flags and the single-register copies of the youngest
record's sector and contributor count to the records; three induction tasks
prove them on the same models with no assumption. The consumer guards, acquisition window and protocol checks are
separate assertions.
Separate bounded tasks check ordered head payload, grant-byte merging
and array, probe and hit-path bytes in each 64-bit word through 40 cycles with concurrent
endpoints.
The `coherence_store_boundary` target composes the SQ, request router, L1D and
load queue for bounded checks through 80 to 140 cycles. Its four-record cases
check completion identities and the handoff of accepted stores and protected
reads. Covers require a younger store grant before the head grant. An
intervening-load case checks the value between two stores to one address.
The `coherence_store_home` target connects the L1D and home with delayed memory
responses. It checks a watched byte through two stores and a probing DMA read
for sibling sectors, different rows and conflicting home sets. The conflicting
case preloads the younger row in the home. Its pressure case holds two dirty
victims and endpoint releases while a load grant and probing DMA request wait.
The DMA consumer checks demand, grant, completion and release identities.
Bounded progress assertions require both consumers to finish under the specified
memory-response schedule.
Detached victim validity, address and a watched byte are checked by induction
through B. Cover tasks reach allocation, a delayed B, a blocked refetch,
successful disposal and a failed B with preserved dirty ownership.
The controller bounds assume legal channel peers, cut admission within four
cycles and invalidation acknowledgement within five cycles. They do not bound
external memory response latency.

### Line-scope cbo.zero

`cbo.zero` zeroes a naturally aligned 64-byte block covering two L1D
sectors. A cached block sends one write to the L1D, which allocates two
sector records. With a 64-byte home line, an eligible pair acquires both
sectors with a single `GetMZero`. When the pair cannot acquire together,
its records use ordinary acquisitions as needed. With 32-byte home lines
each sector can acquire its own line with `GetMZero`. A `GetMZero` home
miss installs dirty zeros without a memory read. An uncached BRAM block
uses eight 8-byte beats.

**Store queue.** The cached zero uses one SQ completion slot. With the
write buffer enabled, the SQ is acknowledged on absorption and the buffer
owns the block until the L1D acknowledges the twin allocation. Without
the buffer, the SQ receives that L1D acknowledgement directly. Launching
the write to the L1D invalidates all eight L0 dwords by block index,
suppresses same-cycle hits and in-flight fills of the block, and clears
an LR reservation on either sector. The pending entry matches younger
loads of the whole block without forwarding.

**Store records.** The zero write allocates the lower sector's record, with
every byte zero and masked, sealed, and marked zero. On the next cycle with a
free record it allocates the upper sector's record the same way, marked as
the twin of the lower one, and only then sends the write's done. Between the
two allocations SQ launch readiness is low, so no store falls between the
twin and the lower record, and the lower record cannot be selected for
installation. Sealing keeps every later store out of both records, so each
holds only the block's zeros. The twin carries no contributor of its own.
Each record holds its sector against local loads until it installs. The
twin has no write of its own, so the L1D pulses `o_twin_push` with the twin's
address as its allocation edge; the CPU counts it as a store push, and the
load queue's registered same-sector matches see the twin as they see every
record, one cycle after its push.

**Acquisition.** With 64-byte L2 lines the lower record acquires with
`GetMZero` when its own twin follows it and no live request endpoint, frozen
PutM or older record holds the upper sector; otherwise it acquires with `GetM` and
the twin is an ordinary store record. The next record is its own twin when it
is a twin whose registered upper flag is set: the flag names the record before
it as the lower sector of the same 64-byte block and is always clear at the
head, so a younger lower record in a full eight-record buffer, whose next index
is the head, does not mistake an older head twin for its waiting twin. Each
condition is a registered sample, and none can appear while the controller
serves the record, because only the controller starts acquisitions and freezes
victims. With 32-byte L2 lines
each sector is a whole line, so every zero record acquires with `GetMZero` on
its own. With 64-byte L2 lines a twin never acquires through look-ahead. A lower record may acquire
through look-ahead under the same conditions, so cold blocks overlap their
home transactions as ordinary stores do; the older-record condition keeps a
look-ahead `GetMZero` from holding a sector that an older record still needs.
The endpoint keeps both sectors reserved until release, even after the twin
installation frees the records. If the upper sector is evicted while Done
waits for arbitration, a load miss waits on the store endpoint and looks up
again after release. A store miss cannot borrow an endpoint or issue a
look-ahead request for that sector, and prefetches exclude it too. A hit on
the installed twin still uses the local copy. This exclusion does not depend
on a bound on Done arbitration.

**Home.** With 64-byte lines a `GetMZero` holds both sectors of its line. It
waits for every earlier request to either sector, and every later request to
either sector waits for its U. A `GetMZero` at the lower address leaves an
upper-sector PutM free to proceed. If an older store evicts that dirty
sector, a DMA read queued behind the zero cannot hold W. The PutM drains,
the L1D installs the twin and sends Done, and the DMA read can issue after
Release to collect the newly installed bytes. With 32-byte lines each
sector has its own order and grant.

The home otherwise handles a `GetMZero` like a `GetM` except on a miss.
A `GetMZero` that allocates a fill starts it with its memory read done and
clears its image on the next edge, so no read is sent. The fill recalls and writes back
a valid victim as any fill does, installs the line Modified, because only the
L2 holds the zeros of the upper sector, and forwards the lower sector to its
primary. Its grant, and a hit's, is `GrantMZero` with 64-byte lines and
`GrantM` with 32-byte lines. The home's prefetcher does not train on
`GetMZero`, which never reads memory.

A fully masked store grant or twin with no live read slots captures its dirty
victim in the write-back slot and installs the replacement on the same edge
when the array is ready. The victim and replacement images are already held
separately. The store or twin classification is captured before `Freeze`;
read occupancy and write-back readiness are checked in `Freeze` itself.
Other traffic retains the separate installation edge. If the array is busy,
installation waits in `Update`; completion still waits for the array to finish
writing. The simultaneous victim transfer invalidates the lookahead owner
sample until its conflicts are sampled again.

**Installation.** A `GrantMZero` grants Modified permission for both sectors.
The L1D installs the lower record from the grant, then installs the twin as
Modified zeros over its whole sector (`TwinOp`), in its resident way or in a
replaced one, and only then sends the endpoint's Done. The twin installs
before any other local work, once a write-back slot is free for its victim
and no frozen PutM holds its sector, as for any store; probes keep their
priority meanwhile, and a grant for another endpoint stays in that endpoint
until the twin has installed, since the L1D accepts a grant only on a cycle
that also starts its `GrantOp`. The twin's fill-promotion check excludes
the endpoint that owns the twin. A queued grant on another endpoint still
counts as an uninstalled miss of the twin's set if the sets match.
A twin whose lower record received
`GrantM`, or installed on a Modified hit, is an ordinary sealed store record.

**Invariant: each byte of the block is performed once.** The lower sector's
zeros are performed at the lower record's installation and the upper
sector's at the twin's, both inside the `GetMZero`'s hold on the line:

- With 64-byte home lines, from endpoint acceptance of `GetMZero(X)` through
  its Done handshake, the L1D accepts no request for `X + 32`. This includes
  retries of flushed loads
  that remain live in the L1D. Its own same-block twin holds the upper sector
  until installation; an older head twin in a full buffer supplies no such hold.
- From the `GetMZero`'s dispatch to its U, the home serves no other request
  to either sector and pins the line's way, so no DMA access, PTW or IF read,
  probe or replacement observes the L2's zero image or the L1D's sectors
  before both installations. The L2's zeros become visible only as values the
  L1D's Modified sectors already hold.
- The twin installs exactly once. A `GrantMZero` owes the twin that follows
  the granted lower record; that twin holds only the block's upper zeros, has
  no endpoint, and is installed by `TwinOp` alone: head store selection and
  look-ahead skip it while it is owed.
- A DMA write to the upper sector that the home orders after the `GetMZero`
  probes the L1D's Modified zeros and merges over them; one ordered before it
  is complete before the `GetMZero`'s decision. Neither can be overwritten by
  a later installation of zeros, so the order 0, D, 0 cannot occur.

**Ordering.** Records install in program order at the head, and the twin
installs before any younger record. Older stores to the block are older
records, which install first, or combine into older records. Younger stores
follow the twin, and each younger load waits for its sector record to install.
Fences, FENCE.I and SFENCE.VMA wait
for the records to install. A look-ahead `GetMZero` grants permission early
but writes nothing visible before its records reach the head, as for a
look-ahead `GetM`. The L1I keeps instruction copies until FENCE.I, as for any
store.

### Full-line stores

A store stream that writes every byte of a 64-byte block acquires the block
as a cbo.zero block does: with `GetMZero`, so a home miss fills the line
without reading memory, and the L1D installs the stores' bytes in both
sectors before the home releases the line. `FULL_LINE=0` removes the path.

**Full pair.** Two adjacent store records form a full pair when the older one
holds the block's lower sector with every byte masked and the next one holds
the same block's upper sector with every byte masked, neither is a zero
record, and the upper record has not acquired. Each record keeps a registered
full flag and an upper flag (it holds the upper sector of the block whose
lower sector the record before it holds; the flag clears when that record
pops). When the lower record misses, at the head or through look-ahead, it
acquires with `GetMZero` under the conditions of a lower zero record (no live
request endpoint, frozen PutM or older record holds the upper sector). On the
acquisition edge the upper record seals and becomes the lower record's data
twin, which the twin installation treats as it treats a zero twin: the lower
record installs from the `GrantMZero` with every byte its own, and `TwinOp`
installs the twin's bytes over its whole sector before the endpoint's Done.
With 32-byte home lines every fully masked record acquires with `GetMZero`
on its own. A pair that is not complete when the lower record's lookup
classifies it acquires with `GetM` and fills like any other record.

**Gather window.** Idle selects and seals the head as soon as it is ready,
so without a hold a record would hold one write when it acquires. A plain
buffer drain sets `i_write_more` when it leaves another dword in the entry
or a following plain entry is waiting. On the direct path the SQ sets the
hint when another unsent plain store waits behind it. The L1D keeps a gather
window open from such a write until the next write, or for three cycles
without one, and a pair window for twelve cycles after any write. During
the gather window Idle holds a lone unsealed head unless it is a zero
record or a full upper sector. During the pair window Idle normally holds
a full lower head whose upper record is the youngest, unsealed and
partially written.

Two consecutive full dword writes to offsets 32 and 40, each with
`i_next_same` set, let Idle begin the lower lookup on the next cycle.
The last two dwords can then combine into the upper record during the
lookup. A gap or a partial write can leave bytes uncovered. LookupWait
checks both masks and ownership of the upper sector before selecting
`GetMZero`. A miss with an incomplete pair uses `GetM`.

A store continuation stops before a gathering pair even during that burst,
and look-ahead skips it throughout the pair window (even at full occupancy
while between store-queue combining claims), and skips the upper
record of an unacquired full lower record. A hold needs a recent write into a record that can still grow,
and it ends when the stream moves to another block, a record seals at 32
contributors, or the writes stop. A hold of the head lasts only while at most
two records exist, so store credit stays available; a continuation that stops
before a growing next record holds with up to three, and look-ahead's pair
wait can hold at full occupancy (eight records) while the pair window stays
open for the combining credit below to serve the remaining writes of the upper
sector.

**Combining credit.** Four blocks fill all eight records, so the fourth
block's upper record could otherwise take only its first write. On the
buffered path `i_next_same` remains set between drains when the last drain
left another dword in that entry. On the direct path the SQ registers
whether its next committed cached plain store matches the last plain
cached write's sector. Under that claim the store buffer grants credit
at eight records when the youngest
record is unsealed, not full, below 30 contributors and not a zero record,
and at seven records for a write that brings the claim with it. Nothing
seals the youngest of eight records before that write: Idle and continuation
seal the head or the record after it, a pair seals only a full upper record,
and the contributor limit is excluded. With full-line stores a write that
combines into the youngest record keeps the look-ahead sample.

**Invariant.** As for cbo.zero, each byte of the block is performed once,
inside the `GetMZero`'s hold on the line, and every byte the L1D installs
under it comes from a store record: the zero image that a zero fill leaves in
the L2 is never observed, because the L1D holds both sectors Modified with the
stores' bytes before the home's U. DMA and L2 replacement reach them
through probes. Records still install in program order at the head,
and the two records of a pair are adjacent program-order stores to one block
with no other store between them. Local loads wait for each record's
installation as for any record; SC, AMO, LR and maintenance wait for the
records to drain, which the window cannot delay once writes stop.

### Zicbom write-back

`cbo.clean`, `cbo.flush` and `cbo.inval` act on a naturally aligned 64-byte
block, one or two home lines, with DRAM behind the memory controller as the
point of coherence: every permitted `cbo.inval` executes as `cbo.flush` at
every privilege. Writing `11` to `menvcfg.CBIE` or `senvcfg.CBIE` still
reads back as `11`. Clean, flush and inval each complete only after the
memory write of a dirty line has received B. DDR then contains the dirty
bytes. On systems with a coherent DDR cache,
CPU and device accesses to DDR share L2. Non-cacheable and I/O reads of DDR
can still hit there; flushing on `cbo.inval` ensures that NC/IO stores and
finished coherent device writes held dirty in L2 are written back instead of
discarded.

**Requester.** The store queue hands one block at a time to
`coherence_cmo_agent` in `coherent_hart_cache`, after every older store has
installed in the L1D (its existing drain condition). Because `csr_file`
always selects flush on `cbo.inval`, the CPU issues `CleanBlock` or
`FlushBlock` per home line with the identity `{hart source, class 3, id 8}`
(`CmoId`); `coherence_home` retains `InvalBlock` for unit and formal testing. The requester acknowledges the grant after the home completes the writeback. After the final release it pulses done and
the store queue can free the entry. Younger stores wait behind it, and younger
loads of its block wait for it to free. The L1D holds no CMO state: the home reaches every
L1D copy with probes, as it does for DMA.

For a DDR operand translated through an NC or IO alias, the requester sends
the real physical block to the home. A flush or invalidate probes each
32-byte sector at that address, even on an L2 miss. A matching LR reservation
or L0 copy makes the CPU report the sector held. The L1D waits for the CPU
to invalidate it before replying to the home. The later store-queue
invalidation pulse uses the operand's bus address. By that cycle the home
has already removed the DDR copies and cleared any matching reservation.

**Home.** A CMO holds its home line in the completion table, including
both sectors when the home line is 64 bytes. Both hits and misses allocate a
fill control for the target line and a write-back slot. The request parks on
its primary seat. The fill reads no memory and installs nothing. It
recalls each sector of its home line, with `ProbeRead` for a clean (Modified copies merge
their bytes and stay Shared) and `ProbeInvalidate` for a flush or an inval
(every copy leaves, through the CPU cut: L0 dwords, LR reservations, live
read slots and returned-load observations), absorbing a pending PutM as a
victim recall does. A resident line's row and the merged replies form the
line's image in the write-back slot. At `FillDetach` a dirty image (an L2
Modified line or merged probe data) freezes the slot and goes to memory for a
clean or a flush. Only a raw InvalBlock discards the dirty image. A resident
line's tag is then invalidated. The fill waits in `FillCmo` for the slot's B, then
offers `GrantAck` through the forward buffer in `FillCmoGrant` and frees when
the completion table takes it. A line the L2 lacks has no Modified copy, so
its recall brings no data and the fill writes nothing. A CMO's fill holds only its
primary seat. Readers of its home line wait for its U. A failed memory
write stops the home with the line's address.

A CMO that cannot allocate a fill retries. Between attempts it lets a
matching PutM drain through the ordinary write-back control. This frees a
private write-back slot even if every fill retains a DMA reader behind a
load grant waiting to install. The CMO retries against the updated data.
If the CMO acquires the line first, its recall can absorb the put.

After a clean the L2 holds no copy and the L1D at most a Shared one, so no
cache writes the block again until a later store; after a flush or an inval
no copy remains.

## The line cache

The following sections describe the generic line-cache components.
`frost_cache_hierarchy` connects three `frost_cache` instances for unit
benches. Their default sizes and storage are:

| Instance | Size | Line | Ways x sets | Tags | Data | Miss slots | Waiter seats per miss slot | Writeback slots | Probe slots |
|----------|------|------|-------------|------|------|------------|----------------------------|-----------------|-------------|
| L1D | 128 KiB | 32 B | 4 x 1024 | Block RAM per way, 1-cycle read | Block RAM, a bank per way | 4 | 1 | 2 | 4 |
| L1I | 16 KiB | 32 B | 4 x 128 | Block RAM per way, 1-cycle read | Block RAM, a bank per way | 2 | 1 | 2 (unused) | 0 |
| L2 | 2 MiB | 64 B | 4 x 8192 | UltraRAM, a set's four ways in one 72-bit row, 3-cycle read | UltraRAM | 4 | 1 | 2 | 0 |

The ways are the hierarchy's `L1D_WAYS`, `L1I_WAYS`, and `L2_WAYS`
parameters. `L1D_NUM_MSHR` sets its L1D miss slots. `L2_NUM_MSHR`,
`L2_NUM_WAITERS`, and `L2_NUM_WB` set its L2 capacities.
The downstream IDs are `L2_DOWN_ID_BITS` wide. The default width of 5
holds up to 16 slots of each type.

### Sets and ways

The address bits above the line offset select a set, and a line may sit in
any of the set's `WAYS` ways (a power of 2; 1 is direct-mapped, which the
benches also run). Each way has a tag entry `{valid, dirty, tag}`, and a
request reads every way of its set at once: one block RAM per way in the
L1s, and in the L2 one UltraRAM row per set holding its four entries. The
L1s' data arrays have a bank per way, and the tag decision reads its set's
row in every bank, as a direct-mapped cache reads its one row. The block
RAMs feed a way multiplexer, and a fabric register after it holds the hit
way's line, or the victim's, as the read latency's last cycle. A read hit
answers three cycles after its request fires when nothing holds it, as the
direct-mapped L1s did. The L2's data array holds one line per row,
addressed `{way, set}`, and is read one stage after the tag compare, from
the way it picked, which adds one cycle to its longer lookup.

Each set keeps a tree pseudo-LRU state in `frost_cache` (the L1I and component
line-cache benches), in `coherence_home_array` (the L2), and in non-bimodal or
one-way `coherence_array` instances: one bit per node of a binary tree over the
ways (3 bits for four ways), in a small array read with the tags. Hits and
allocations point the bits on their way's path away from it. Probes, merges
and joining a pending fill leave the tree unchanged. A waiter that reenters
the home as a hit after installation can update the tree again.

With `BIMODAL_INSERT`, `frost_cache` updates
its tree PLRU state on an allocation only one time in 32, chosen by a
free-running LFSR. The component hierarchy enables this option on its L1D.
The shipped L1I disables it. The coherent L1D (`coherence_array` with
`BIMODAL_INSERT && WAYS > 1`) uses 1-bit per-way NRU with bimodal insertion.
Hits set the accessed way's NRU bit. An insertion sets the filled way's bit
on an upgrade hit, `i_update_touch`, or when the insertion LFSR's low seven
bits are zero. Accepted insertions advance the LFSR. A miss fill into a full
set whose NRU bits are all 1 clears the other ways to 0. An insertion into way 0 with `i_update_touch` also clears the other ways
when their bits are all 1. An unpromoted line that is filled and not hit again keeps NRU bit 0 and
stays eligible as its set's next victim. A cyclic working set somewhat larger
than the L1D then keeps part of itself resident, where promoting every fill
would evict each line just before its next use. A miss slot owns its way from
its allocation until it frees: the way's tag stays invalid while the slot fetches, and the fill
installs there. In `frost_cache` and the other tree pseudo-LRU arrays, a miss
replaces the lowest invalid way that no pending miss owns, else the pseudo-LRU
way among the ways no pending miss owns: the walk down the tree turns away from
a subtree whose ways are all owned. In the coherent L1D's per-way NRU array, a
miss replaces the lowest eligible invalid way, else the lowest eligible way
with NRU bit 0 (falling back to the lowest eligible way when all eligible ways
have bit 1). When every way of a set is owned, a miss in that set waits. In a
4-way tree pseudo-LRU set (`frost_cache` without `BIMODAL_INSERT` or the coherent
L2), the next five accesses to the set after an installed line's last access
evict it when they reach the cache, fill five distinct other lines
successfully, and run serially with every way eligible for each miss.
The bound assumes no intervening invalidation in the set. A failed fill leaves its reserved way
invalid. Once the reservation is released, the next miss in a serialized
same-set sequence reuses that way, which can delay eviction. With `BIMODAL_INSERT` in
`frost_cache`, repeated misses can keep replacing the same way. Each evicting
line must also be hit after installation so its way is touched before the
next access in the sequence.

In the 4-way coherent L1D (1-bit per-way NRU with bimodal insertion),
each evicting line must also be hit once it is installed so its NRU
bit becomes 1 (`sw/lib/include/cache_evict.h` reads a line and then hits it),
and up to seven (`2 * WAYS - 1`, `CACHE_EVICTING_LINES`) distinct touched lines
evict any previously installed line, whatever the set's history and whichever
of the fills are explicitly promoted. Without explicit promotions, up to three
fills take the invalid and cold ways, the next finds every bit at 1 and clears
the other ways, and up to three more sweep them. The
`coherence_array_nru_hit_port` bench measures each fill on the RTL and checks
the bound over every sequence.
Start counting after the line's last access and after its way
becomes eligible for replacement. A pending fill keeps its way. In `frost_cache`,
the miss slot still owns its way after installation, through any read responses
and the `MS_FREE_WAIT` cycle before the slot frees. A coherent L2
grant pins its way through the grant's U handshake. The test programs that
force evictions rely on this.

### Requests and misses

A request goes straight to the tag stage, or waits in a one-entry skid
until the tag stage can take it, and reads its set's tags. It is decided
when the tags return (`TAG_READ_LATENCY` cycles), and its side effects land
in a write stage the next cycle. The L1s read the data array at the
decision, the L2 in the write stage.

- A read hit returns data with the data array's output. In `frost_cache`,
  each 64 bits of response data uses a copy of the final read-valid and
  victim bits to select the array or a miss buffer. The same group also
  samples the chosen miss slot and holds it until served. Response valid,
  ID and error each use their own copies of the hit and miss controls.
  Each slot prepares the ID of its primary or first waiter before the
  chosen slot selects the ID. In the L1I, each slot holds a registered
  copy of that ID. It takes the primary ID on allocation and switches
  to its single waiter when the primary is served, even if another
  slot wins the next turn. The arbiter retains the original controls
  and determines when all copies advance. The L1s' one-cycle tags stream
  one hit per cycle. The L2's delayed tags decide one request at a time.
- A write hit writes the strobed bytes and marks the line dirty.
- A miss takes one of `NUM_MSHR` miss-status slots and a victim way, and the
  slots fetch from the level below concurrently. A dirty victim moves into
  one of `NUM_WB` writeback slots and drains independently. With one-cycle
  tags (the L1s) every miss waits for a free writeback slot, whatever its
  victim, so the decision does not wait on the compare and the victim
  choice; with delayed tags (the L2) only a dirty victim does.
- A write miss merges its bytes into the fill: the fill supplies only the
  bytes no store has written, including a store that merges in the same
  cycle the fill arrives.
- A write to a line whose write-allocate slot is pending merges into that
  slot, and a read of a line with a pending miss takes one of the slot's
  `NUM_WAITERS` waiter seats: one by default at every level, or two in the L2
  when `L2_NUM_WAITERS=2` is set beside the stream prefetcher. Anything else aimed at a line in transition waits and
  reads its tags again before deciding, and so does a miss whose set has
  every way owned by pending misses.

Requests to other lines of a set do not wait for a pending miss in it:
they hit the other ways, or miss into a way no pending miss owns. A line is
in at most one way, since only a miss allocates it, and a miss finds no way
holding the line and no slot fetching it. A request waits in the skid while
the tag or write stage holds its set, so it reads the tags and replacement
state after their writes.

Writes, hits and misses alike, are acknowledged once the cache has ordered
them, so a store miss does not wait for its fill. Hits proceed past pending
misses. Downstream ids are `{type, slot}`: type 0 is the fill of a miss slot,
type 1 a writeback slot.

### Writebacks

A line that still sits in a writeback slot is not fetched or installed again
until that writeback is acknowledged:

- A fill of the line waits before fetching, so the cache never relies on the
  level below to order a read against a write.
- A whole-line write that allocates without a fetch waits before
  installing.
- A store to a copy that a probe left valid and clean waits before dirtying
  it again.

No line therefore ever has two writebacks in flight. The level below, or an
AXI fabric, could apply two writebacks of one line in either order and leave
the older data in memory.

These waits need writebacks to make progress. The downstream request
register takes a pending fill before a pending writeback, because a stalled
load or store is waiting on the fill. Preference alone can starve a
writeback: if the level below accepts slowly, fills that complete and
reallocate between its acceptances keep a fill pending at every load of the
register. So a writeback that has lost `WbStarveLimit` (3) loads to fills
takes the next one, and the writeback slots take turns. A pending writeback
is loaded within 4 loads of the register. Any given slot waits at most
`NUM_WB` times 4 loads, however slowly the level below accepts. That gives
8 loads for the line cache's default two slots and 16 when configured
with four. The separate L2 coherence home defaults to four writeback slots.

The miss slots take turns too. The fill pick starts from the slot after the
last one it loaded, so a fill that can issue is loaded within `NUM_MSHR`
fill loads. A fixed order would let low slots that keep reallocating between
the level below's acceptances starve a fill in a high slot.

### Fill installation and response fairness

After a fill returns, the array write ports and the upstream response port
each have a separate rotating miss-slot pick. Each pick holds until served
and then starts after the slot it served. A continuously eligible slot gets
a turn within `NUM_MSHR` picks on that port. A read miss answers its primary
before its waiters, with a separate turn for each answer.

The following bounds count lost cycles **from selection**. A fill must first
finish merging, wait for any victim capture and same-line writeback, and win
the installation pick. A successful read becomes eligible for the response
pick on the edge that installs it.

| Selected operation | Maximum lost cycles before service |
| --- | --- |
| Install a line | 3 |
| Return a miss response with data reads launched from T | `DATA_READ_LATENCY + 2` (4 in the L1s) |
| Return a miss response with data reads launched from W | `DATA_READ_LATENCY + 3` (9 in the generic L2) |

Committed writes and returning hit data keep their scheduled cycles. After
one loss a selected miss response takes the first cycle without hit data,
ahead of queued acknowledgements. If a committed write or returning hit
would cause a second loss on its port, A holds off one new tag lookup. The
skid can still capture a request and T can still retry. T then has no
completed decision either that cycle or the next. This frees W one cycle
later and leaves a gap in returning hits after the data read latency.
Neither port reserves a gap without a waiting miss.

`frost_cache_errors` holds a miss in ID 7 and recycles the other seven IDs
across four hot sets. It checks installation under stores, replies under
read hits and replies competing only with queued store acknowledgements
(at most one loss). The CPU instantiates this cache for the read-only L1I.
With one of `fetch_provider`'s two fill engines waiting on the miss, only
the other can send a hit, and it must wait for its reply before reuse. It
cannot keep the reply port busy every cycle. The write cases exercise the
generic cache ports in isolation.

### Probes

The L1D (`NUM_PROBE > 0`) takes per-line coherence probes on its upstream
port: read-shaped requests flagged `probe`, of two kinds.

- PROBE_CLEAN writes a dirty copy back and leaves it valid and clean.
- PROBE_INVAL writes a dirty copy back and invalidates it.

A probe returns no data. Its response pulse is the acknowledgement, sent only
after the level below has acknowledged any writeback the probe caused, so the
requester can order its own access behind that writeback. Probes go through
the pipeline like any other request and compare every way of the line's
set, so they find the line wherever it sits: a probe aimed at a line in
transition waits, one aimed at a line in a writeback slot waits for that
writeback, and a probe never merges or takes a waiter seat. A probe that
hits waits for a free writeback slot, as an L1 miss does, and is
acknowledged from the write stage when its line is clean.

Each probe holds a probe slot from its decision until the requester releases
it, after the level below has ordered the requester's own access. While a
PROBE_INVAL slot is held, the cache issues no fill of that line. A miss that
follows the invalidation waits in its miss slot and fetches the line after
the release, instead of fetching the old data again. A whole-line write would
install without waiting for the release, and a walk's PROBE_CLEAN could then
write it back ahead of the DMA write, leaving a clean copy older than the
level below's; that is why a probed cache must never receive one (see Line
protocol). A fill of the line allocated before the probe's decision is never
withheld: the probe waits for it and invalidates what it installs.

Pending probe acknowledgements take the response port ahead of ordinary
acknowledgements and hold off new read hits, so a stream of hits cannot
starve them. A probe can consume a store's response slot. In caches with
probes, T then holds new read hits until the ordered store acknowledgements
have drained. In-flight hit data keeps priority and the input skid can
apply backpressure. Caches with no probe slots omit this drain state.
An owed miss response can go first. The next miss must wait behind the probe for its first cycle.

### Maintenance

`fence.i` uses two operations, each of which starts only once every slot and
pipeline stage is empty:

- Writeback-all reads each set's tags, writes its dirty ways back through
  the writeback slots one at a time, rereading the set after each, and
  marks them clean; the lines stay valid. `o_maint_busy` falls once those
  writebacks are acknowledged. The walk covers only the set span dirtied
  since the previous writeback-all.
- Invalidate-all clears every line. With `FLASH_INVALIDATE`, the L1I
  packs up to eight sets of valid bits per distributed RAM row. One
  live flag per row clears on reset or sweep, invalidating every set in
  one cycle. The first write to a cleared row starts with all bits zero,
  so untouched sets and ways stay invalid. A read returns the pre-write
  bits and reset clears the read register. Invalid lines' tag and
  replacement fields do not affect lookup results. Without
  `FLASH_INVALIDATE` it reruns the reset sweep, which clears one set's tags
  and replacement state per cycle. It discards dirty data, so only the
  read-only L1I uses it.

`frost_hart_cache` runs them in order: the L1D writes back first, then the
L1I invalidates, so an instruction fill racing the sequence cannot leave
pre-writeback data in the freshly invalidated L1I. The L2 needs no
maintenance: it sits below both L1s, so everything the L1D writes back is
visible to L1I fills.

A sequence answers only a request held since it started. A full flush can
take the request away mid-sequence (an interrupt taken while `fence.i`
waits); the sequence still runs to its end, since the sweeps cannot be
aborted, but it finishes without raising done. Stores can reach the L1D
after its writeback walk, so a request raised again gets a fresh sequence.

Maintenance and probes never overlap. Maintenance waits for the probe slots
to empty like any other in-flight work, and a probe waits for maintenance
like any other request, parked in the hierarchy's probe injection register.

Reset runs the per-set sweep in every cache, so every reset, including an
image load, discards stale lines instead of writing them back. `SIM_FAST_MAINT=1` (simulation
only) makes the sweep a one-cycle clear and makes writeback-all visit only
sets with dirty lines, with the same functional effect.

## Component hierarchy

The line-cache component hierarchy has two parts. `frost_hart_cache` holds one hart's private
caches: the L1D, the L1I, the walker port's coherence sequencer, and the
probe injection register in front of the L1D. `frost_cluster_cache` holds
the shared level, which puts the L1D's, the walker's, the L1I's, and the DMA
port's traffic and the stream prefetcher's reads over one arbiter tree into
the L2, through the line-size adapter. The L2 is the ordering point for all
traffic below the L1s and drives the AXI bridge. The parts connect through
the L1D's, the L1I's, and the walker sequencer's line ports and the DMA
sequencer's probes into the L1D. Requests and responses pass through the
arbiters and the adapter without a register stage, so the boundary between
the parts adds no cycle.
`frost_cache_hierarchy` composes the two parts for component benches.
The CPU hierarchy uses `coherent_hart_cache`, `coherence_home`,
`coherence_prefetch_agent`, L1D stream prefetch, the hart line client and
Zicbom CMO.

[![FROST cache hierarchy: coherent CPU path (coherent_hart_cache, hart line client, DMA ingress, prefetch agent, L2 coherence home and RVY (CHERI) tag controller) and component-bench line-cache hierarchy (frost_hart_cache and frost_cluster_cache)](../../../../docs/diagrams/cache-hierarchy.svg)](../../../../docs/diagrams/cache-hierarchy.svg)

Section 01 of the diagram shows the coherent CPU cache hierarchy; section 02
shows the line-cache component hierarchy. Arrows follow requests and probes;
responses return by transaction identity or ID prefix.

The arbiter tree is a 2:1 `line_port_arbiter` (walker over L1I) under a 3:1
one (L1D over that pair over DMA). With the stream prefetcher
(`L2_PREFETCH`), a second 2:1 arbiter (DMA over the prefetcher) takes the
DMA port's place under the top one. All are combinational pass-throughs, so
the tree acts as one fixed-priority arbiter ordered L1D, walker, L1I, DMA,
prefetcher. The order follows urgency: L1D misses stall committed work, a
walk unblocks a load that is stalling commit, fetch runs ahead through its
buffer, DMA drains a device's buffers, and a prefetch only reads ahead.

There is no grant lock. A request flows whenever the level below is ready,
so an L1I fill, a walk, an L1D transaction, and a DMA transaction can all be
in flight below the arbiters at once.

The top arbiter bounds starvation (`DMA_STARVATION_LIMIT`, 16 grants). A port
that has watched 16 grants go to other ports while presenting a request wins
over every port that is not starved. Another starved port may win first, so
a port waits at most 17 competing grants. The bound counts grants, not cycles,
so it holds however slowly the L2 accepts, and it gives the DMA port a
progress guarantee under a sustained stream of CPU-side misses.

That bound applies to each **group** at the top arbiter. Both child
arbiters in `frost_cluster_cache` use `STARVATION_LIMIT=0`. Port 1 gets
the first parent acceptance with port 0 absent. There is no finite bound
if the walker or DMA takes every opening, even with idle clocks between
them. `line_port_arbiter_fixed` checks this with 64 openings 32 clocks
apart and a final uncontested grant. Only the `frost_cache_hierarchy`
component bench connects these pairs. The CPU uses `coherent_hart_cache`
with separate instruction and walker endpoints. DMA and prefetch enter
the coherent home as distinct sources, so neither pair arbitrates live
CPU or peripheral traffic.

Each arbiter prefixes its port index to the ids it forwards, so ids stay
unique across all upstream masters without a global plan. The tree yields a
prefix-free code in `UP_ID_BITS + 2` bits:

| Master | Id below the top arbiter | Local id bits (`UP_ID_BITS=4`) |
|--------|--------------------------|--------------------------------|
| L1D | `{2'b00, id}` | 4 |
| Walker | `{2'b01, 1'b0, id}` | 3 |
| L1I | `{2'b01, 1'b1, id}` | 3 |
| DMA port | `{2'b10, id}`; with the prefetcher `{2'b10, 1'b0, id}` | 4; with the prefetcher 3 |
| Prefetcher | `{2'b10, 1'b1, id}` | 3 |

The L2 sees those 6 bits. Its downstream requests carry `{type, slot}`
IDs, `L2_DOWN_ID_BITS` wide. With `UP_ID_BITS=4`, the L1D spends one
bit on the fill/writeback type and has 3 bits available for miss slots.
The L1I has 2 miss slots. The walker keeps one walk in flight and uses
ID 0. `axi_coherent_bridge` uses its full 4-bit line IDs in soc_top. The prefetcher's
3 local ID bits support up to eight outstanding reads; its default
limit is four reads.

The bridge drops any response whose id is not in flight. That is how a
transaction interrupted by an image-load CPU reset drains harmlessly on
hardware, where the DDR controller keeps running through the reset: its
stale response meets a cleared in-flight map. A request the bridge was still
presenting when the reset came stays presented until the controller accepts
it, as AXI requires of a master whose slave is not reset, so a write whose
address was accepted before its data never leaves an orphaned beat behind;
its response is then dropped the same way. A late response would pass for
the response to a new request with the same id, so the reset moves the
in-flight map into a second map of transactions still owed from before it,
which only their responses clear, and the bridge accepts no request until
that map is empty. An image load relies on those transactions completing
promptly in another way. The BRAM loader answers its first write only after
the DDR has accepted the CPU's already presented write addresses and
data. The CPU's accepted writes must land before the loader's first DDR
write because the interfaces provide no ordering between them.

Production `cpu_top` uses `cpu_memory_fabric` and `cpu_axi_master` to combine
cache lines with narrow uncached data and instruction traffic.
Uncached DDR alias reads and writes reach `coherence_home` through the
coherent DMA ingress. A narrow write miss needs a fill to merge the new
bytes with the rest of the line. The fill shares AXI AR with BRAM
instruction reads. The [SoC slave](../../soc_top/README.md) queues both
possible fetches while the alias waits so the fill can reach DDR. If an
old alias request reaches the SoC after CPU reset, the cluster holds
the hart's cached demands while the home services the coherent ingress.
The fabric lets home traffic issue once the old fill and writeback IDs
have drained.

`line_port_axi_bridge` carries the NIC's DMA requests over AXI4 and connects
the component tests' hierarchies to their memory models. ID allocation
and AXI attributes are documented in the [CPU interface](../../cpu_top/README.md).

With `ENABLE_RESPONSE_ERRORS=1`, SLVERR/DECERR on a read fill returns an error
to every waiter and never installs the line. LQ, instruction fetch and the
page-table walker translate that error into an architectural access fault.
Failed writebacks or write-allocated fills retain dirty ownership, latch a
fatal address and stop CPU retirement. They cannot be made precise after a
buffered store has retired. FROST's SoC also counts board DDR error responses
in `memory_error_unit`; `memerr_test` checks the read exception, ECC/APLIC
reporting and final fatal writeback stop. Coherent responses carry errors
through the home and DMA ingress to `axi_coherent_bridge`, which answers
SLVERR to the NIC or the DMA test engine. `ENABLE_RESPONSE_ERRORS`
defaults to 0 in the generic line-cache modules. The CPU enables response
errors on its instruction cache and propagates coherent data errors.

The behavioral DDR model accepts `+axi_rd_error_addr=<hex>` and
`+axi_wr_error_addr=<hex>` for region-relative failed lines. With
`RESP_ERRORS=0`, pass `+axi_error_check=0` to allow intentional non-OKAY
responses through `line_port_axi_bridge` in simulation.
`sw/apps/ecc_scrub_test` observes writebacks with the write form. Evicting a
clean line writes nothing. After eight atomic no-ops, `cbo.clean` writes the
line once without eviction. The injected write error stops the CPU.

The interconnect's own reset is different. While it is in reset, AXI
requires every VALID low, so the bridge takes that reset as a second input
(`frost`'s `i_ddr_axi_rst_n`, which X3 drives from the SmartConnect's
CPU-side reset, the CPU clock's lock). It gates the held VALIDs off in the
cycle the reset arrives and drops those beats, so none is presented after the
interconnect restarts. The behavioral DDR model in simulation uses the
fabric reset.

Reset clears the model's outstanding transactions but preserves its memory
contents, including the initial `sw_ddr.mem` image and completed writes.
This also applies to the sparse storage selected by `FROST_WIDE_DDR_TEST`.
Builds with `FROST_RVFI_DII` skip image loading and clear memory on reset,
so each TestRIG instruction sequence starts with empty storage. The
`axi_behavioral_memory_dii` unit test checks the same reset behavior.

Size the dense array in whole lines with `DDR_MODEL_BYTES`. A positive
non-power-of-two line count works. Out-of-storage reads return zero to
tolerate speculation, with a warning for the first eight. A strobed write
outside the array fails simulation when AW and W pair, even after those
warnings or a reset. Both sparse modes use the complete AXI word address
and can store lines beyond the dense array's limit.

The endpoint checks FROST's shared ID space from the AW or AR handshake
through the B or R handshake, including addresses still waiting for data.
When the full-channel DDR monitor is enabled, each request must hold
through stalls and transfer one aligned INCR beat of the configured line
size with WLAST on writes. L2 writebacks require all strobes.

The cocotb runner logs and checks the DDR timing profile at startup. For a
free read slot, count from the AR handshake. For a write, count from the
edge when both AW and W are available and an execution slot is allocated.
Let `T` be the base latency plus the jitter draw and, with reorder enabled,
another 0 to 7 cycles. In seeded stress mode the earliest transfer on an
idle channel with READY high is `max(1,T)` edges later. The response register
can replace a retiring beat on the same edge, including after backpressure.
Compatibility mode adds one presentation cycle and a gap between transfers.
Either mode holds a stalled presentation stable. Occupied slots retain their
relative age through any number of retirements. Reorder selects the oldest
eligible request, while ordered service waits for the oldest live request.

Seeded runs also vary the read and write phases independently and can stall
each request channel even with free slots. See the
[cocotb controls](../../../../tests/README.md#environment-and-output) for replay.

## The L2 line size

In the default line-cache configuration, the L1s, walker and DMA port
use 32-byte lines. The arbiters, both coherence sequencers and L1D probes
use the same line size. The L2 uses 64-byte lines, each holding two 32-byte lines as
its lower and upper halves, so every DDR transfer is one 512-bit beat, the
width of the X3 DDR4 controller's word. The controller runs ECC without a
data mask, so a write of less than a whole word makes it read the word,
merge, and write it back; the L2 writes back only whole lines.

In general `L2_LINE_BYTES` is a power-of-2 multiple of `L1_LINE_BYTES`, and
each L2 line holds that many L1 lines as sectors. With equal line sizes the
adapter below is left out. `frost` and `cpu_top` take `L2_LINE_BYTES`,
64 by default; at 32 the DDR AXI port is 256 bits wide. The X3 top sets 64,
one line per beat of its block design's 512-bit CPU port.

`line_size_adapter` sits between the top arbiter and the L2. Valid and ready
pass straight through, so a request is accepted by the adapter exactly when
the L2 takes it, and the coherence sequencers' arguments, which order DMA
writes and walks by that acceptance, hold as they do with equal lines. Ids
pass through too. The adapter aligns the address to the L2 line and maps
each request onto its sector in three separate parts: the data goes into
every sector, the strobes into the request's sector only, and the response
returns the request's sector of the line. An outstanding-transaction table
with one entry per id records each request's sector when it fires, and the
response, which carries the same id, reads it back. Responses return in any
order. The table needs no reset: an entry is written when its request fires,
and only that request's response reads it.

The adapter holds no request of its own, so it merges none: reads of one L2
line meet in the L2's miss slot, as below. A merge in the adapter would break
the acceptance order. For example, while an L1I read of one half of a line
misses, a DMA write to the other half is accepted and releases the L1D's
withheld read of that half; merged into the L1I read's fill, the L1D read
would return the line from before the write.

With several L1 lines in one, the L2 works as follows:

- Requests to any sector of an L2 line are applied in acceptance order, a
  stronger order than the L1s need.
- Reads of a missing line share one fill, whether they read one sector or
  two: the first takes the miss slot and each later one a waiter seat. A
  read past the seats waits in the decision stage until the fill installs.
- A write never covers a whole L2 line. One that misses, an L1D eviction of
  a line the L2 has lost or a DMA write to a line it lacks, fetches the line
  and merges its bytes into the fill. A write to another sector of the line
  merges into the same miss slot while that slot has no waiter.
- A write to a line whose miss slot is a read's, or holds a waiter, waits in
  the decision stage until the fill installs. The decision stage takes one
  request at a time, so all L2 traffic waits behind it for that fill.
- An eviction writes the whole line, with every strobe set, in one transfer.

The component hierarchy exports write-fill and write-wait events from
`frost_cache`. A write fill counts on allocation of a slot to fetch the
line for a write miss, and occupied write fills are summed per cycle.
A write that finds its line's slot fetching for a read or holding a read
waiter counts when it starts waiting. The wait-cycle count continues while
the decision stage holds it, up to the decision that completes it. These
events count ordinary writes and omit maintenance.

The CPU gets its L2 events from `coherence_home`. In the
[profiling bank](../../cpu_and_mem/cpu/cpu_ooo/perf/README.md), counters
130 and 131 count DMA-write fill allocations and occupancy respectively.
The home leaves the write-wait fields at zero, so counters 132 and 133 read
zero.

Reset clears the L2's 8,192 sets, one set per cycle on hardware.

DMA coherence works with either line size through the DMA port
(see The DMA port and coherence). A master that reaches DDR below the L2
sees neither cache level. The generic line-cache interface carries ordinary
reads and writes. The CPU's cached atomic operations use local Modified
ownership or the home protocol described above.

## The stream prefetcher

`l2_stream_prefetcher` reads ahead of ascending L1D miss streams into the L2.
`frost_cache_hierarchy` enables it with `L2_PREFETCH=1`, and the coherent
prefetch agent uses two of its tables. A table loads a new request only
while `i_enable` is set; the component hierarchy holds it set. It watches the
L1D's read requests as the top arbiter takes them, which are its misses,
store misses included. A table of 4 streams holds the last L2 line each
stream missed on. A miss on the line after a stream's confirms the stream
and advances it, a miss on its own line leaves it, and any other miss
replaces a stream in rotation. With `IGNORE_BACKWARD=1`, a miss up to
`2 * DISTANCE - 1` lines behind an entry in the same page also leaves the
entries in place. The filter distance is capped at the page's line count
minus one. This option defaults to zero and is enabled for the prefetch
agent's instruction table. For each confirmed stream the prefetcher
reads the lines after its last miss, up to `L2_PREFETCH_DISTANCE` (8) lines
ahead. The component hierarchy stays in the 4 KiB page of that miss.
The coherent data table can also follow the vector streams described above.
Successor matching compares the observed line's registered predecessor
with the table's last line. Only an authorized vector prediction can
carry out of the page offset.

When enabled, the component hierarchy's L2 prefetcher issues ordinary line
reads on its DMA port and defaults to four outstanding reads. The processor's
coherent prefetcher defaults to three data request IDs and one instruction
request ID.
The data table uses `L2_PREFETCH_INFLIGHT` request IDs. Each table selects the
lowest free ID in its configured range. The prefetch responses only free the
prefetcher's ids: the point is the L2 fill, which takes a way and
touches the set's replacement state like a demand fill. A demand read joins
its line's prefetch if the L2 miss slot can take a waiter at the demand's tag
decision. The prefetch is the primary request, and a failed fill returns its
error to seated waiters when `ENABLE_RESPONSE_ERRORS` is set. A demand decided
after the prefetch's slot frees hits the installed line or makes its own read
on a miss. The L1D reads both halves of the line, so line-cache configurations
with the prefetcher set `L2_NUM_WAITERS=2` (from its default of 1). With one
waiter seat, the second half waits in the decision stage, and all L2 traffic
behind it, until the slot frees.

[`ddr_bench`](../../../../sw/apps/ddr_bench/) times memory-bound kernels on
cold DDR regions, among them four streams separated by 2 MiB. These share
one L1D set and would share an L2 set with direct indexing; the L2 hash
spreads them across different sets, with the L2's slot-full and conflict stall counts and its write
costs per kernel. Separate cycle reads bracket the kernel body; both profiling
snapshots stay outside this interval. The instruction and profiling-counter
windows span the snapshots, including the starting snapshot's read loop.

## The page-table walker port

The hardware page-table walker (`ptw.sv`) reads cacheable DDR through the
two bridge slots of `coherent_hart_cache.gen_walk`. Each dependent 8-byte PTE
read is a 32-byte ReadOnce.PTW transaction. One walker serves the DMMU, IMMU,
misaligned-access engine (when `MISALIGNED_HW=1`) and vector head translator
(when `VECTOR=1`) through a requester mux and the L2 TLB (`u_l2tlb`, when
`L2TLB_SETS > 0`) in `cpu_ooo`, with misaligned and then vector requests taking
priority when no data op waits in S1 (`!walk_hold`) and data otherwise winning
over fetch; one walk is in flight at a time. Roots and interior pointers outside cached DDR return an
access fault before a line request. Walks only read: an access that needs a
PTE's A or D bit set takes a page fault (Svade). The walker's walk cache of
upper-level pointers removes one or two of the three reads of a walk; it
holds only valid pointers and empties on SFENCE.VMA and `satp` accesses, so
a newly valid PTE is read from the hierarchy by the next walk.

The home probes L1D for every PTE read. Dirty resident data or an absorbed
PutM overrides the home image, including when the home array returns after
the probe. A bridge slot registers data and errors on G and keeps its
identity through C and U. A dependent PTE request takes an idle slot, so it
waits for an earlier read's U only while both slots are busy. Discarded walks
consume their response while the slot finishes C/U.
The bridge has no preliminary L1D clean. Software can publish a
child table with ordered stores and a parent pointer before SFENCE.VMA;
a walk that observes the published pointer also observes its table stores.
`ptw_coherence_test` establishes a stale home PTE by eviction, then publishes
a dirty child table through an evicted parent pointer.

SFENCE.VMA drains committed stores through L1D installation and runs the
L1I/fetch synchronization handshake. The serializer's SFENCE window holds back
translation installs, bypasses and walk requests, discards any lookup or walk
in flight, and flushes matching VA/ASID entries from the ITLB, DTLB and L2 TLB
(or all entries when neither VA nor ASID is specified). An accepted walk read
consumes G, C and U even if its translation is discarded. Error responses
follow the same drain; a poisoned walk suppresses its translation response.

The component-only `frost_hart_cache` and `frost_cache_hierarchy` benches use
`walker_coherence_sequencer` and the line-port arbiter tree. That sequencer
sends PROBE_CLEAN before each PTE read, orders a dirty writeback at L2, and
releases its probe slot when the read is accepted. Its reserved probe slot
and the arbiter's bounded writeback service let accepted reads drain during
maintenance. Those component hierarchies implement FENCE.I and SFENCE.VMA
with L1D writeback-all followed by L1I invalidation.

## The DMA port and coherence

The DMA port (`dma`) is the hierarchy's fourth upstream port and reaches the
top arbiter through `dma_coherence_sequencer`. The L1D is write-back and the
load queue keeps its own dword copies of loaded data, so a DMA agent that
simply joined the tree below the L1D would neither see the CPU's dirty data
nor invalidate the CPU's stale copies. The sequencer therefore takes every
DMA request through the L1D, and every DMA write through the load queue as
well, before the L2 orders it. It holds up to `NUM_DMA_LOCK` (3)
requests between acceptance and response, one per lock entry, and accepts a
new request only when an entry is free and no active entry holds the same
line.

A DMA write goes through five steps:

1. The load queue admits the line: no AMO or SC on it is between its read
   and its write, and the queue starts no AMO, LR, or SC on it until step 4.
2. A PROBE_INVAL writes a dirty L1D copy back and invalidates the line,
   whichever way of its set holds it (a line is in at most one way). From
   the probe's decision until step 4, the L1D issues no fill of the line: a
   miss that fetched before the write is ordered would bring the old line
   back.
3. The load queue drops its dword copies of the line, flags loads of it that
   have executed but not retired for replay, marks in-flight loads of it as
   not-to-fill and in-flight LRs as reservation-suppressed, and clears a
   matching reservation.
4. The write is presented downstream. Its acceptance by the L2 orders it,
   releases the L1D probe slot so that withheld fills fetch the new line,
   and pulses the release to the load queue. Acceptance is enough because
   the L2 applies same-line requests in acceptance order: a withheld fill
   reaches it behind the write.
5. The L2's completion becomes the DMA port's response.

A DMA read sends a PROBE_CLEAN, which writes a dirty copy back and leaves it
valid and clean, then presents the read. The probe slot is released when the
read is accepted, and the response carries the line as ordered behind any
dirty L1D data.

The sequencer guarantees coherence order, not wall-clock order. An
acknowledged write is visible to every CPU load that observes memory after
it. A load that observed memory before the write may still return the old
value afterwards; that is legal in coherence order, and the load queue's
replay of executed-but-unretired loads keeps program-order consequences
correct. Requests to different lines are not ordered with respect to each
other, so an agent orders dependent writes by waiting for responses. Requests
to the same line serialize in acceptance order, because the second waits for
the first's entry to retire.

Progress: a probe waits only on L1D transients that resolve through the L2
and DDR: a pending fill or writeback of its own line, a free writeback slot,
and requests ahead of it in the tag stage, which wait on the same kinds of
transients. A pending miss of another line of its set does not hold the
probe itself. The probe never withholds a fill of its line allocated before
its decision; such a fill may be withheld by an earlier probe of the line,
and then waits for that probe's release. A withheld fill waits only for the
release, which depends on the load queue and the L2 alone. Nothing below the sequencer
waits on the DMA port. The admit and invalidate handshakes hold a latched
request until the load queue answers, so the core may take several cycles
to answer.

## Verification

| Target family | Coverage |
| --- | --- |
| `coherence_prefetch*` | With 32- and 64-byte lines, the agent and home tests check VMU read selection and sampling, six fills alongside two demands, page transitions and DDR bounds, scalar streams alongside vector reads and DMA, data identities held at C and U, GrantAck at each lookup before the fill's memory response, fills that install on their own, a failed fill, reset and fatal stop, demands joining prefetch fills, dirty replacement, PutM beside live prefetches of its line, marked DMA fills, DMA responses before C and U, progress with every hart and DMA completion slot, every engine's result buffer and both PutM controls full, and instruction and data streams on one line |
| `coherence_prefetch_contention*` | Demand latency and bandwidth with competing streams, dirty victims and DMA, with and without prefetch |
| `coherence_cluster_stress*` | Seeded CPU loads and stores with DMA and delayed channels, whole-prefix store visibility, hart load values bounded by DMA write acceptance and grant, hart reads to a DMA-written sector between grant and release, contributor counts, final sector data, and minimum counts for DMA read overlap and store acquisition scenarios |
| `coherence_cluster_fill_cycle*` | Head store progress with two or four home fills while younger store grants and seated DMA readers hold borrowed fills |
| `coherence_cluster_completion_reserve` | Head store progress with a full partition of non-hart demands and multiple outstanding borrowed stores |
| `coherence_home_progress`, `coherence_home_progress_full` | CleanBlock with one or two seated DMA readers, normal and full main partitions, and streaming misses under alternating sector hits with the real L1D |
| `frost_cluster_memory`, `coherence_home_progress_cpu` | Streaming misses under alternating hits with the production DMA ingress, a delayed probe responder or a hart in WFI, with allocation and Release during traffic |
| `coherence_cbo_zero*` | Line-scope cbo.zero on the hart-and-home cluster with one and three L1D endpoints and 64- and 32-byte home lines: zero fills that read no memory, upper-sector DMA reads and writes at unit-cycle offsets after a cbo.zero, with whole-sector values constrained by home order and installation, a stale Shared copy that the twin upgrades to Modified zeros, dirty resident blocks, and back-to-back blocks with stores and loads in program order |
| `coherence_cbo_zero_misses`, `coherence_cbo_zero_links`, `coherence_cbo_zero_equal_lines` | With three endpoints, compare a DMA read queued behind the zero grant with a read after eviction. Cover direct and two-stage links and the separate upper acquisition with 32-byte lines |
| `coherence_stale_line_prefetch_l2` | `cbo.zero` twin beside an L1D stream or flushed load retry on the cluster with eight L1D request endpoints, stream prefetching and a 64 KiB home: no stream prefetch acquires a sector held by a pending store record or waiting twin (including a `cbo.zero` pushed during the prefetch lookup); while an eighth-slot `cbo.zero`'s twin still waits behind an older head twin, look-ahead requests neither sector of its block, so a dropped wrong-path load retry cannot overwrite the zeroed twin sector, and the block acquires with `GetMZero` once its own twin allocates; no request for the upper sector is accepted while an endpoint holds `GetMZero` through Done |
| `coherence_line_client*` | At zero and one link stage, the hart's line client reads dirty L1D bytes and replaces selected bytes visible to later scalar reads. Tests cover eight outstanding IDs, reset with a packet pending, a change of input while the last packet reaches its banks, stalled reuse, replies before and after a DMA grant and random line and L1D traffic against a byte reference. Disjoint line and DMA writes to one dirty sector precede recall of both sectors and a full writeback. |
| `coherence_cbo_mgmt*` | Zicbom write-back on the hart-and-home cluster with one and three L1D endpoints, direct tag launch in the home, 32- and 64-byte home lines and link stages: clean and flush of L1D-Modified, half-dirty and L2-only dirty blocks write the latest bytes to memory before done, inval leaves memory and the next load at memory's bytes, clean, resident and absent blocks write nothing, no eviction rewrites a cleaned block after a non-coherent write, DMA reads and writes at unit-cycle offsets around a flush, a block whose dirty sector is leaving as a PutM, and stores, loads and CMOs in program order |
| `coherence_full_line*` | Full-line store checks on the hart-and-home cluster cover one or three L1D endpoints and 64- or 32-byte home lines. The pressure case uses a 128-byte direct-mapped L1D with four 32-byte sets. Stores at the SQ cadence and back to back fill blocks without memory reads. A burst into the upper sector starts the lower lookup early and a delayed partial burst preserves the unwritten dword. The same stores without the SQ hint, partial, reversed and byte-written blocks fill; independent partial blocks overlap before a sibling sector acquires, including a final store hint whose following stores are flushed; loads between the stores, DMA writes at unit-cycle offsets with and without an intervening DMA read, stale Shared and dirty copies, and streams through evictions keep every byte; streams with irregular gaps keep the store queue's claim standing between writes and combine claimed writes at eight records; a hint whose stores the store queue flushes holds a record only for its window; a reset with a gathering head, a pair hold or a held look-ahead leaves the cluster clean |
| `coherence_stale_line*` | Slab-like 256-byte node reuse on the hart-and-home cluster runs in the default configuration and in variants covering eight endpoints, link stages and L1D stream prefetch. The pressure case uses a 128-byte direct-mapped L1D with four 32-byte sets. Seeded programs mix memset, memcpy, cbo.zero, rewrites, partial stores and loads that run ahead of older stores. The tests exercise the store queue's ordering and hints, random memory latency, grant, put-ack and release holds, and background DMA reads, DMA writes and L2 prefetches in the same sets. The tests check each load against its program-order value and verify every byte at the end |
| `coherence_array_nru_hit_port` | Streaming insertions choose identical victims and retain identical data with and without idle gaps; controller no-op NRU writes preserve concurrent load touches, including upgrades and explicit-touch insertions. Promotion counts same-set touches during victim service. Promoting the last cold way clears the other ways only from way 0. A resident upgrade above way 0 preserves both `1110` and `1111` histories. Four aliased streams, each filling one explicitly promoted line per pass, fill four different ways in every pass from histories `0000`, `1110` and `1111`, and from the second pass on for every history. A hit-port touch on the lookup's read edge, the tag-selection edge or the insertion edge is not in the controller's copy and can leave a line promoted into way 0 as the next victim. Every history and mix of promoted fills evicts an old line within `CACHE_EVICTING_LINES` fills |
| `full_line_test` (program) | Full-line stores from the production store queue into the L1D on the whole system: gapped, unaligned and partial memset and copy streams, stores squashed by a mispredicted branch or a faulting load inside a gathered line, ordering after two overlapped cached stores (forwarding, fence, fence.i, cbo.clean/flush/inval/zero, LR/SC), and DMA copies and fills of lines the CPU writes whole; `FullLineWatch` requires the write-gathering hints, claims at seven and eight records, overlap, gather and pair holds, head and look-ahead pairs, data twins, flushes in a window, a probe within 64 cycles of the probed block's data twin installation, and a specific DMA follower admitted during a GetMZero hold. The watch follows that request through its post-Release probe, data and response. After twelve mixed rounds, an eight-line sweep starts the CPU at each line in both DMA modes |
| `frost_cache*` | Tagged data, instruction, and walker traffic, maintenance (also on the fast simulation path), out-of-order memory completion, dirty-L1D walker coherence, and one refill event per allocation that reads a line |
| `coherence_home*` | Home service and ownership, with each accepted memory line read producing exactly one demand or prefetch refill pulse, including a held read accepted after fatal stop |
| `frost_cache_concurrency*` | Hits and misses under outstanding misses, merge and waiter paths, a miss waiting for a way of its set, downstream writeback and fill arbitration, and `fence.i`. Continuous read and partial store hits check the generic L1D's four-cycle response and three-cycle installation wait bounds, hit throughput and returned data. |
| `frost_cache_dma*` | Coherent reads and writes, line-aware load-queue admission, invalidation and release, ordering, and concurrent CPU and walker traffic |
| `frost_cache_sequences_32`, `frost_cache_sequences_64` | Concurrent client and prefetch IDs across reordered fills, stalled maintenance, walker and DMA probes during dirty eviction, and same-line atomic exclusion with 32- and 64-byte L2 lines |
| `cache_dma_peer` | DMA sequencer connected to the load queue, coherence port and SC unit. Checks replay, cancellation of LR, late replies, delayed SC commit, and atomic exclusion through L2 acceptance |
| `frost_cache_l2_lines*` | 64-byte L2 lines: both halves of a line sharing one fill and a reader past the waiter seats waiting, write misses that fill and merge in either half, a writeback waiting behind its line's read fill, halves combining in one line, whole-line writebacks, DMA writes changing only their half, L2 ordering across halves, a refill waiting for its line's writeback, `fence.i` into lines the L2 lacks, reset with misses in flight, and every port's misses at once; every AXI transfer checked as one aligned whole-line INCR beat with a unique live ID, paired AW/W and a single successful response. The write-cost events count each write miss that fetches its line once, and no hit, merge, or read miss, and each write held behind a read of its line once, with the cycles from its first decision to the one that completes it, and no merge or waiting read |
| `*_equal_lines` | The data-integrity, concurrency, and DMA suites with 32-byte L2 lines, equal to the L1s', as a control; also DDR load and store, fetch, atomic, DMA, page-table-walk, and `fence.i` programs on the whole system with 32-byte L2 lines and a 256-bit DDR port |
| `*_16x4` | The L2-line, concurrency, and DMA suites with 16 L2 miss slots and 4 writeback slots |
| `frost_cache_l2_lines_waiters2` | The L2-line suite with two waiter seats per L2 miss slot |
| `frost_cache_*_prefetch` | The concurrency and DMA suites with eight L1D miss slots, eight L2 miss slots, two waiter seats per L2 miss slot, and eight prefetch requests |
| `*_ways1` | The data-integrity, concurrency, DMA, and L2-line suites with direct-mapped caches |
| `l2_stream_prefetcher*` | Stream confirmation, read distance, page bounds, response ID reuse, four- and eight-request caps under excess demand, bounded backward instruction refills, and disabled request loading |
| `line_port_arbiter*` | Arbitration and tagged responses |
| `line_port_axi_bridge` | One aligned 64-byte INCR transfer per accepted line, split AW/W across CPU reset, exact response ownership, blocked admission until stale replies drain, AXI reset cancellation of beats and queued replies, and next-cycle and consecutive DDR replies |
| `axi_behavioral_memory_*` | Boot-image loading, distinct offsets in 12 MiB, AW-first and W-first queues, speculative reads beyond dense storage, high sparse addresses and reset persistence or TestRIG clearing, and independent timing checks for seeded stalls, latency boundaries, response reordering and slot age |
| `coherence_full_line_perf_on`, `coherence_full_line_perf_off` | Hint-stream cycles, readback and home DMA acceptance events with full-line stores and service counters enabled or disabled |
| `fence_speed_slow`, `fence_speed_fast` | Full-cache maintenance cycles, writeback before invalidation, and tagged instruction refetches |
| `dma_envelope_lock3`, `dma_envelope_lock4`, `dma_envelope_lock6`, `dma_envelope_lock8`, `dma_envelope_lock3_mem30`, `dma_envelope_lock3_big_l2` | DMA throughput and latency by lock count and scenario; CLI-only |
| `l2_slots_4x2`, `l2_slots_8x2`, `l2_slots_16x4` | L2 miss-slot use with every port missing at once and no read waiting more than 1,000 cycles. The larger geometries check distinct tagged data and quiescence after a downstream stall. |

Select [Extended Cocotb cache checks](../../../../tests/README.md#extended-cocotb-cache-checks)
in a manual CI run for the paired hint and fence builds, larger slot
geometries and three additional stale-line configurations.

Run a target with `./scripts/frost.py cocotb <target>`; `--list-tests` prints
the exact names. The benches live in
[`verif/cocotb_tests/cache`](../../../../verif/cocotb_tests/cache/). The
full-system programs `dma_torture` and `ptw_coherence_test` check DMA and
walker coherence against the running CPU. Formal targets cover the bridge
(`line_port_axi_bridge`: AXI handshakes, also across a CPU reset, VALIDs low
through the AXI side's reset, id conservation, stale-response drops, no
request accepted while a response from before a reset is owed, write
payloads, read data and delivery of each B behind competing R replies),
the line-size adapter (`line_size_adapter`: strobes and data in the request's
sector, error forwarding and the sector of each reply, including when
the next request takes the same ID on that edge), the
arbiter grant (`line_arbiter_grant`), the miss-slot byte merge
(`cache_mshr_payload`), and `frost_cache`'s way choice (`cache_way_choice`: an
allocation takes a way outside the tag stage's ownership mask, the
timing-factored decision equals its reference, a touched way is never the
next pseudo-LRU victim, and the restricted walk picks the pseudo-LRU way
whenever it is unowned), and the L1I's flash invalidate (`cache_flash_valid`:
row writes and clears match a flat array, the registered read returns the
pre-write value, valid reads agree with the bulk-cleared tag RAM after a
sweep, and invalidate-all lasts one cycle); see the
[formal guide](../../../../formal/README.md).
In simulation, assertions check that no two miss slots own one way and that
an allocation never takes a way a miss slot owns. In coverage builds,
[cover points](../../../../tests/README.md#cover-points) count corner cases
such as a read taking a miss slot's second waiter seat, a demand read
reaching the L2 while its line's prefetch is outstanding, and a writeback
taking its starvation turn.
They also count merges and waiter attachments on the fill-response edge,
fill installations that force a delayed tag lookup to retry, and failed
read fills with attached waiters.
