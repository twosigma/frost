# CPU integration boundary

`cpu_top` contains the RV64 CPU pipeline, MMUs and page-table walker, L0/L1D/L1I/L2 caches, fetch buffers, coherence sequencing, machine and supervisor IMSIC files, and outgoing AXI master. It has one clock and no board memory, external interrupt controller, debug transport, DMA engine, NIC, or power controller. Compile `cpu_top.f` with `ROOT` set to the repository root. `platform_top` connects it to the FROST `soc_top`.

## Internal structure

`cpu_top` composes one `frost_hart` with one `frost_cluster_memory`.
The hart and shared memory communicate through coherent channels and the
uncached data and instruction ports.

| Module | Contents |
| --- | --- |
| `frost_hart` | `cpu_ooo` with its MMUs, walker, L0 and IMSIC files; the instruction fetch providers; `coherent_hart_cache` with the S/M L1D, L1I, walker bridges, Zicbom requester and FENCE.I sequencing; the line client; and `cpu_uncached_adapter` |
| `frost_cluster_memory` | The DMA ingress queue; `coherence_home` with independent completions, the L2 array and victim ownership; and `cpu_memory_fabric` with its AXI master |

The line client is a `coherence_dma_ingress` under the hart's own source and
port class 3, with `LINE_CLIENT_IDS` request identities (two without `VECTOR`;
eight with `VECTOR`: two for the misaligned-access engine and six for the
vector memory unit). It makes sector reads and masked sector writes that the
home serves as it serves DMA: it probes the hart's own L1D, merges dirty data
and applies the byte mask. It has its own D, G, C and U channels. In
`frost_cluster_memory` its D and C take the last port of the home's arbiters,
so while it is idle the other ports' rotation is unchanged. G and U for
hart source 0, class 3, IDs below `HartLineIds` return to the line client.
Class 3 ID `CmoId` returns to the Zicbom requester on the hart's coherent
link. With `MISALIGNED_HW`
or `VECTOR` set, the misaligned-access engine and the vector memory unit issue
their sector reads and writes on it (never concurrently). A registered owner
selects the requester after older vector memory drains and before the
misaligned engine finishes translation. Registered request controls track the
engine's issue transitions without delaying a sector request. If both options
are disabled, nothing in the hart uses it.

The D/P/R/W/WA/G/C/U channels carry requests, probes, dirty data, grants
and completion ownership. Dirty data merges through L2. `cpu_top` latches
fatal indications and addresses from the hart, shared cache and uncached
adapter. It supplies cache performance events to the hart's counters.
`ENABLE_CACHED_TIER=0` omits the L1 and L2 caches and ties off their channels.

### Hart and cluster-memory links

`MEMORY_LINK_STAGES` (default 0) puts that many register stages on every
channel between `frost_hart` and `frost_cluster_memory`. At 0 every link is a
wire and the tile is unchanged. Boards pass the parameter through
`platform_top` and `frost`. The simulation default is zero. For a system
test with top `frost`, run
`MEMORY_LINK_STAGES=1 ./scripts/frost.py cocotb ddr_bench` to add one stage.
Component tests use link-stage parameters from their test configuration.
Each channel uses one kind of `coherence_link`
([cache library](../lib/cache/README.md#hart-and-home-links)):

| Channel | Direction | Link kind |
| --- | --- | --- |
| D, C | hart to home | credit: the requester's handshake happens when the link takes the message |
| R | hart to home | always taken: a reply always finds its prober waiting |
| W | hart to home | mirrored: the put endpoint's handshake follows the home's acceptance |
| P | home to hart | credit with one entry: the L1D serves one probe at a time |
| G, U, WA | home to hart | always taken: the requester or put slot waits for each one |
| line client D, C; G, U | hart to home; home to hart | credit; always taken, as for the L1D's channels |
| fatal stop, L2 events | both | always taken |
| coherent DMA request, response | SoC to cluster memory and back | Requests use credits. With stages, acceptance requires enabled coherence and cached tier and a cached, 32-byte-aligned address. Reset clears the link's credits. After a fatal stop the link can still take requests on any remaining credits. They wait until CPU reset discards them. Responses are always taken. |
| memory request, response | home to `cpu_memory_fabric` and back | credit, always taken |

The hart's uncached data and instruction ports are not staged: they reach
`cpu_memory_fabric` directly, so Normal (BRAM) and Device accesses keep their
latency. With stages, the L1D also stops presenting a put on W once a probe has
absorbed it (`WITHDRAW_ABSORBED_W`), so no delayed copy of a cancelled put can
reach the home.

The hart and the home share one CPU clock. The staged channels are synchronous
credit and pulse protocols: a message or a returned credit is a one-cycle pulse
that the other side samples on the next clock edge. A link is not an
asynchronous FIFO and cannot join two clock domains.

A link that crosses an SLR boundary in a multi-die FPGA needs
`MEMORY_LINK_STAGES` of at least 2, with the first stage register on the sending
side and the next one on the receiving side. Each crossing then leaves a
register and enters a register. On valid and return bits, one LUT beside the
receiving register can add the reset or, on P, hold a waiting probe. At one
stage the register drives the receiver's logic directly, and that logic shares
the crossing's clock period. The [VCU118 build](../../../boards/vcu118/README.md#cluster-memory-in-slr1)
sets the stage count and can place the two sides in different SLRs.

Each stage adds one cycle to every message on a staged channel: an L2 hit
completes 2 cycles later (D and G), an L2 miss 4 (D, G and the memory request
and response), an instruction refill or page-table read 4 (it also probes the
L1D), a home AMO 4 and a home SC 6. A coherent DMA access completes 4
cycles later (its request, its probe of the L1D and its response), and 2 more
when it misses the L2. A put reaches
the home 1 cycle later and holds its slot 2 cycles longer, and the W channel
accepts one put per 2N+1 cycles for N stages. Fatal stops and L2 events arrive
one cycle later per stage. CPU reset clears the event link's valid bits.
The hart sees zero L2 events and write statistics until the first valid
sample arrives after reset, even if the link is deeper than the reset duration.

## Clock, reset and boot

The CPU tile runs on the rising edge of `i_clk`. Its integrating wrapper
synchronizes external controls and interrupt levels and supplies coherent
snapshots of multibit inputs.

- `i_rst` is the active-high CPU reset. In a standalone tile, hold it high
  for at least two clock edges. With `RESET_NEXT=0` and `RESET_LEAVES=1`
  (the defaults), the local resets in the tile, hart and cluster memory
  assert and release two rising edges after changes on `i_rst`. With
  `RESET_LEAVES=0`, the reset copies feed those loads directly and the
  delay is one edge. The DDR tag controller, when present, resets on
  the same edge as the home, memory links and fabric.
- With `RESET_NEXT=1`, connect `i_rst_next` to the value that `i_rst`
  will take at the next rising edge. The reset leaves or copies load
  `i_rst_next` directly so the local resets track `i_rst` in either
  `RESET_LEAVES` setting. `platform_top` connects these inputs to
  `soc_top.o_cpu_rst_next` and `soc_top.o_cpu_rst`, respectively, to align
  the CPU and DMA bridge resets. `i_rst_next` defaults to zero and may be
  omitted with `RESET_NEXT=0`.
- `RESET_ASYNC=1` applies with `RESET_NEXT=1`. On an independent CPU clock,
  supply `i_rst_next` and `i_rst` from adjacent stages of the reset
  synchronizer. Both assert asynchronously, so the local reset copies or
  leaves assert even with the CPU clock stopped. `i_rst_next` releases
  one CPU edge before `i_rst`, and the local resets release with `i_rst`.
  `platform_top` sets `RESET_ASYNC=0` and drives `i_rst` / `i_rst_next`
  from registered `core_clk` reset logic in `soc_top`.
- Keep the halfword-aligned `i_boot_addr` stable through the local reset.
  The shared fetch PC and interrupt resume PC sample it on reset edges.
  The predictor lookup registers capture the corresponding address bits.
  Both fetch providers use the shared PC. A halt at reset release saves
  the boot address in DPC. After release, cache initialization and normal
  fetch handshakes determine when execution starts. `o_rst_done` clears on
  reset and rises after 255 rising edges without CPU reset. It indicates
  reset duration. It does not gate execution or indicate fabric idle.
- On a common clock, supply a synchronous transport reset. The outer `frost` wrapper isolates the hardware DDR pins during reset detection.
- `i_axi_rst` resets **both sides** of the AXI connection. Assert it during initial system reset and whenever the fabric discards outstanding transactions. The CPU must discard its owners before the transport accepts new work. On the first common-clock fabric reset edge, the transport blocks outgoing VALID and incoming READY. The SoC sets the CPU and DMA bridge reset registers on that edge. Both discard their owners on the next edge, and the CPU remains in reset for one edge after the bridge reset clears. Transport reset releases synchronously to `i_clk`.
- A CPU-only reset does not withdraw an already presented AXI request. The master completes outstanding AW/W/AR handshakes and drains R/B responses from the old CPU epoch before issuing new hart traffic. A stale DDR alias read or write can require the home to issue memory traffic during this drain, as described below. A previously accepted device access can still have its side effect.
- CPU reset invalidates caches and discards dirty lines in the writeback region. The Normal read-cache policy creates no dirty lines. Drain stores and write back cached data that must survive reset before asserting it; reset itself performs no cache writeback.
- CPU reset does not clear the integer or floating-point register files. Apart from hardwired `x0`, software must initialize register values before using them; integration must not assume zeroed GPRs after reset.
- `o_axi_idle` covers the master's queued requests, fabric transactions, buffered responses, and reset drain. It does not prove that all dirty cache lines have reached memory, and it is not a clock-gating permission by itself.

FROST's SoC combines external reset, DDR transport reset, the Debug Module's `ndmreset`, and SYSRESET for CPU reset. The Debug Module survives both CPU-only reset requests. Its board and JTAG clock crossings belong to `soc_top` and `frost`.
With `ASYNC_CPU_CLOCK=1`, FROST runs the Debug Module and the core side of
its transport on the CPU clock. Debug data CSR reads and writes therefore
share the same clock. The SoC boundary carries memory and DMA AXI channels
through asynchronous FIFOs, interrupt levels through two-flop synchronizers,
and the writable timer through a snapshot handshake. The standalone CPU's
ports and reset-drain contract are independent of that option.

## Outgoing AXI4 master

The flat `o_axi_*` / `i_axi_*` ports are one AXI4 master. Addresses are full physical byte addresses; `cpu_top` never subtracts a platform base. Address width is `riscv_pkg::PhysAddrBits`. Data width is `8 * L2_LINE_BYTES` (default 512 bits; 256 bits with 32-byte L2 lines). `AXI_ID_BITS` defaults to 6; supported widths are 6 through 8 bits. AW and W handshake independently.

Every transaction has AxLEN=0, AxBURST=INCR, AxLOCK=0, and WLAST/RLAST=1. A wrapper must preserve AxADDR, AxSIZE, AxCACHE, AxPROT, WSTRB, IDs and RRESP/BRESP. Device data accesses and all non-writeback stores use their original byte address and size (1, 2, 4 or 8 bytes). Data and strobes occupy the addressed lanes of the wide bus. With the standalone default `CACHE_NORMAL_MEMORY=0`, uncached Normal data also retains its original size, and instruction fetch uses aligned 8-byte reads without next-block prefetch. The optional Normal read-cache policy is described below. Device memory is never fetched, prefetched, or line-filled.

| Traffic | AxCACHE | AxPROT[2] | Size |
| --- | --- | --- | --- |
| Shared writeback cache fills/writebacks | `1111` | 0 | One L2 line |
| Uncached Normal data | `0010` | 0 | Original access size |
| Device data, and every scalar or vector data access through an Svpbmt NC or IO mapping of memory | `0000` | 0 | Original access size |
| Uncached instruction memory | `0010` | 1 | 8 bytes |
| Optional Normal read-cache data fill, except through an NC or IO mapping | AR `1110` | 0 | Aligned 8 bytes |
| Optional Normal write-through store, except through an NC or IO mapping | AW `0110` | 0 | Original access size |
| Optional Normal instruction-cache fill | AR `1110` | 1 | Aligned 32 bytes |

The cache is a unified physical memory domain below its private levels: a downstream cache fill can serve instruction, data, walker, or coherent-agent requests. Its AXI transactions use the configured `AXI_MEMORY_PROT` (default `011`, privileged and Non-secure). This is the tile's bus security domain, **not** a reflection of the current RISC-V privilege mode. The CPU's MMUs enforce RISC-V permissions before cache access. An external security firewall must trust that domain; translating AxPROT into the hart's current privilege would mislabel outstanding walks and writebacks. Uncached instruction requests set bit 2 on that domain value.

| AXI ID | Owner |
| --- | --- |
| 0–31 | L2 fill/writeback ownership |
| 32 | Normal/Device data adapter, including optional write-through traffic |
| 34–35 | Two Normal instruction fetch slots |

ID 33 and IDs above 35 are unused. An ID stays owned until its CPU-side response is consumed. Different IDs may complete out of order; each response is matched to its owner. ID values do not select cacheability, device behavior, ordering or address routing.

The master holds a presented AR until the slave accepts it. On FROST, an
uncached DDR alias read (ID 32) can need a cache fill on that same channel.
The [SoC slave](../soc_top/README.md) can queue both BRAM fetches (IDs 34
and 35) behind the active alias and still accept the fill. The master
never has to withdraw a stalled address to make progress.

An alias read or write in transit at CPU reset can reach the SoC after
reset and miss in the newly initialized cache. A narrow store needs the
old line to preserve the other bytes. The fabric remembers whether the
last ID 32 request accepted by the master used the alias. While that
alias request is stale, the fabric reserves the register for the home
and the cluster holds both cached hart demand ports. Once all old fills
and writebacks have returned, the master can issue home requests on free
IDs 0–31. Waiting for fetch IDs 34–35 here could block the fill because
those reads can be queued behind the alias. The home receives the fill
and merges the written bytes for a store. The master discards the stale
ID 32 R or B response and waits for any remaining stale IDs before issuing
new hart traffic.

Instruction-fetch IDs belong only to reads. The fabric keeps a dedicated copy of the fetch slot ID, captured with the master's R ID and held through either reset. Data and error status use the master's registered R payload directly. For an accepted owned R response, the fabric captures the word-lane selection with the R payload; this metadata holds with the buffered response. Shared R/B arbitration records the winning channel as the buffers refill. A stall holds that choice even if the other channel arrives. A one-hot copy selects the uncached response flags. The read-publication flag qualifies fetch-ID decoding. The fetch payload is consumed only when that arbitration publishes its ID.

The R-data payload write condition uses incoming RVALID and either buffer
vacancy or selected-read readiness. Captures during reset or for unowned
responses cannot set read validity. A buffered read holds its data under
backpressure.

An internal request register separates client arbitration from the master's ID and channel availability checks. It holds the complete address, attributes, ID, data and strobes under backpressure and permits simultaneous dequeue and replacement. CPU reset discards this request if it has not reached the master; already presented AXI traffic still drains. `o_axi_idle` includes this register.

On a successful response, the uncached adapter may enqueue its next waiting
request into that register on the same edge. The master releases the previous
ID's ownership before accepting the replacement. Read and write completions
are registered, and held read responses stay stable. When both a queued write
and a pending read wait together, queued writes win response-turnover
decisions ahead of the read; this standalone component behavior is bounded in
the core because `data_mem_request_router` (`write_port_busy` including
`i_uncached_write_inflight`) and the vector uncached grant do not admit an
uncached read while an uncached write is in flight. Uncached writes originate
from ordinary buffered SQ drains over the finite committed store queue,
head-serialized precise uncached stores that can launch before commit at the
ROB head, router uncached AMO writes (`amo_uncached_write_launch`), and optional
vector write strobes (`vec_unc_write_launch`), each with its own serialization.

`AXI_USER_BITS` is a positive width, default 1. AWUSER, ARUSER and WUSER are zero. RUSER and BUSER are ignored. A wrapper may omit USER or carry its own metadata without changing CPU semantics. AxQOS and AxREGION are zero. AXI exclusive transactions and ATOP extensions are not used.

Attribute encodings follow the [Arm AXI specification](https://developer.arm.com/-/media/Arm%20Developer%20Community/PDF/IHI0022H_amba_axi_protocol_spec.pdf).

## Completion, faults and ordering

The [memory error response tests](../../../tests/README.md#cpu-memory-error-responses)
check rejected store-conditionals, vector element faults and the physical
sector address reported for a failed split store.

External reads and writes complete only on their R or B response. Backpressure has no fixed deadline. A request is presented once and is never retried automatically; holding a response does not repeat a device side effect. Device reads and precise uncached stores execute at the ROB head behind the interrupt/debug shield. Scalar Svpbmt IO loads have the same protection over low BRAM and the DDR alias. NC memory loads carry Device attributes too, but can replay on return from an interrupt or debug halt: the attributes name the transfer class, not the replay policy. Successful uncached store-conditionals and AMOs wait for B before retiring, including when Normal read caching is enabled. Failed store-conditionals perform no write. With write-through enabled, plain scalar stores to eligible low BRAM can retire before B, including through Svpbmt NC and IO mappings. The store queue retains ownership until the response.

Misaligned loads, stores and atomics trap in the CPU before issuing an AXI
request, including before firmware installs `mtvec`. The standalone interface
does not split misaligned accesses into multiple transactions. With
`MISALIGNED_HW` set, plain misaligned loads and stores to cached DDR are
performed by the CPU's misaligned-access engine through the coherent line
client instead; other regions still trap.

RRESP/BRESP SLVERR and DECERR propagate as access faults for data reads,
precise uncached stores/AMOs, instruction fetch and page-table walks.
Read-fill errors never install cache data or executable instruction-cache
entries. A fetch error belongs only to the current candidate window and its
next line. Accepted branch steering releases abandoned error records even
without a recovery redirect, so a later visit retries memory. A response
still owed by the current window preserves its fault, including through a
stall or a coincident redirect to that same address. Every one of these
access faults reports the faulting virtual
address in `xtval`, as Sstvala requires: the load, store or atomic's address
(`rs1` plus the offset), the misaligned-access engine's first byte of the
failed part, or the fetch address of the failed instruction parcel. See the
[privileged architecture](https://docs.riscv.org/reference/isa/priv/machine.html).

With `CACHE_NORMAL_MEMORY=0`, a registered retarget discards buffered
instruction bytes and outstanding fills. An error returning on that edge
keeps its tag if the PC is unchanged and the old and new translations
still require the failed line. This includes word 1 of a straddling pair.
An explicit flush such as FENCE.I takes precedence and discards the error.

For a vector element run at the reorder-buffer head, a failed cache fill
reports a load or store access fault at the first byte of the lowest
failing part of the element or segment field. A fault-only-first load
past element zero retires with a shorter `vl`. The
[vector memory rules](../cpu_and_mem/cpu/README.md) describe restart,
split fields and sector groups.

Buffered cached stores may already have retired when a writeback or
write-allocated refill fails. Failed sector responses on retired vector
loads or stores and on first-page elements executed ahead of a second-page
fault also take the fatal path. Such failures retain any dirty cache
ownership, suppress further vector register writes, assert sticky
`o_fatal_error`, record `o_fatal_addr`, and stop further CPU retirement and
new side effects. They do not fabricate a precise exception for an
instruction that has already retired. The wrapper must handle the fatal
indication and eventually reset the CPU. There are no automatic retries.

A failed store response to the misaligned-access engine also stops the
hart. The engine records a fatal diagnostic with the physical base of the
failed sector on `o_fatal_addr`, in either response order for a split store.

Fetch delivery and frontend backpressure use local fatal-stop registers and
stop one edge after the incoming fatal indication. The providers sample
their own local copies. Retirement and data-side request suppression keep
their direct fatal controls, so the extra frontend cycle cannot retire an
instruction or launch a new data-side request after fatal stop.

The same fatal contract applies to a failed B response for a store that retired before it: a write-through store, or a store through an Svpbmt NC or IO mapping of eligible low BRAM, which carries Device attributes. Its adapter ownership is retained, later requests are blocked, and fences cannot complete past the failure. SC/AMO and writes to physical Device regions remain precise and do not use this buffered-store error path. Retirement and new data-side requests stop on the cycle after the failure, from the latched flag. Fetch delivery, frontend admission, and provider window suppression follow their local fatal registers one cycle later, together with the internal execution hold; any intervening execution result cannot retire.

Fences cannot pass an uncached store waiting for B. The request router drains older committed stores before a device read. FENCE.I waits for committed-store installation, invalidates L1I and the fetch buffers, and discards old fetch responses before refetch. Instruction refills and page-table reads probe L1D through the home, including dirty resident and evicted data. `i_imem_sync_done` must be high before fence completion; it reports completion of earlier instruction-copy writes outside the home. It may lag by a cycle, because the fence samples it at least two cycles after the last older store response. It defaults high for fabrics whose store responses already guarantee instruction visibility. Ordinary FENCE orders accesses; it is not a flush of all dirty L2 data to external memory. Agents accessing cached memory must use the coherent ingress below. A noncoherent agent cannot assume that an ordinary fence makes private dirty data visible on AXI.

## Optional Normal read caching and write-through stores

`CACHE_NORMAL_MEMORY=0` is the standalone default. FROST's `platform_top` and `frost` enable it by default to avoid paying an AXI round trip for every BRAM instruction and repeated data load. It applies only to the configured Normal region named by `FROST_PMA_UNCACHED_BASE` / `..._BYTES`; it does not reclassify Device regions or route BRAM through the DDR writeback caches.

With this option, Normal data reads fetch an aligned dword into L0 except on
the 4 KiB pages that contain any part of the 1 KiB debug slice. Data accesses
on those pages bypass L0 and remain precise. Reads retain their original
address and size. The default slice ends at `0x17fff`, so `0x18000` is
cacheable. If `FROST_CPU_DEBUG_BASE` is `0x17fe0`, both pages from `0x17000`
through `0x18fff` bypass L0. Svpbmt NC and IO loads bypass L0 even over
Normal memory. Every scalar or vector load and store through an NC or IO
mapping leaves with Device AXI attributes and its own translated byte
address and access size, as an access to a physical device does. Whether a
store can retire before B depends on its physical region, not on the page
type. Peripheral read strobes depend on the physical address.

`L0_CACHE_DEPTH` defaults to 512 entries (4 KiB) with this option and 128 entries (1 KiB) otherwise. An explicit override selects either profile's capacity. Ordinary stores remain narrow write-through transactions. They update matching L0 bytes. A full-dword store can allocate an entry, but a partial store cannot allocate unknown bytes. A read that overlaps a newer store may complete to its original load but cannot reinstall stale L0 data.

A Normal SC can update L0 unless a full clear takes priority. With Normal caching and `NORMAL_MEMORY_WRITER=1`, `SC.aqrl` clears L0 even on success. Otherwise, with Normal caching, the CPU applies eligible SC updates one cycle after write launch. SC.D can allocate a dword and SC.W can merge bytes on a hit. After OKAY, a load can hit that entry.
On a write error, the first SQ result cycle arms an L0 invalidation for
the next cycle. The dword clears before the store access fault redirects
fetch. The SC blocks younger retirement until the trap squashes any
speculative reads of the rejected bytes. The handler reads unchanged RAM.

Executable Normal memory uses a direct-mapped instruction cache with `NORMAL_FETCH_LINES` 32-byte lines (default 256 lines, or 8 KiB). The same parameter is exposed by `frost`, `platform_top`, and the X3 subsystem and wrapper; it has no effect when `CACHE_NORMAL_MEMORY=0`. Two fill slots serve instruction windows and permitted next-line prefetches. The prefetch address must remain executable under the configured PMA. Branches retain these entries; FENCE.I, CPU reset, and debug GO requests invalidate them and discard old fills.

The first halt enters the park loop without a GO. The Debug Module presents
the halt request once the park instruction is visible to fetch. A pending
first halt can extend hart reset through publication of the park loop.
`dmcontrol.ndmreset` reads back the requested reset bit.

With Normal instruction caching enabled, `debug_fetch_barrier` captures each debug GO target and issues a registered invalidation pulse before releasing GO to the CPU. The requester makes debug instruction writes visible before asserting GO and holds the request until acknowledgement or cancellation. Withdrawal cancels a pending GO even if its invalidation has already occurred. A held request cannot replay after acknowledgement and must drop for a clock edge before another request. CPU reset clears the barrier and the Debug Module withdraws any outstanding GO. The uncached profile connects GO directly to the CPU. Every accepted GO target must be executable uncached Normal memory below 4 GiB. Cached debug execution would also need L1I maintenance and is unsupported.

Direct-cache tag comparisons use the line bits above the entry index. A valid entry's low line bits equal that index because each fill writes the entry selected by its own line address. Error records compare their complete line identities.

Each direct-cache word has local busy and discard copies. The tag has
a separate group. Reset, invalidation, discarded responses and failed
responses suppress every payload write, including writes to invalid entries.

The direct Normal provider captures data, predecode, physical line, slot,
error, ownership and discard state together. Installation and release of
the slot take one more clock, including for a fault. The other slot can
return on the installation edge. A pipeline stall can delay publication
without blocking either response. Invalidation before receipt, at receipt
or at installation discards the pending fill. A redirect can abandon a
pending fault. Resident hits, the cached provider and strict uncached
fetches keep their original latency.

Data and predecode are organized by word position within a line. The two words of a fetch window have opposite parity, so each bank reads the line index of the word with matching parity. This also applies to windows crossing a line or translated page boundary within one memory tier. If adjacent virtual pages map to different tiers, the front end ends the window at the page boundary. The second provider fetches the next word, including any remaining halfword of an instruction. Each provider restricts fills to its own tier. Each bank has one asynchronous read address. A fill writes all word positions on the same edge.

With 32-byte lines and at least four rows the direct Normal provider
divides each word's data and predecode into even and odd line banks.
Each engine drives its own half's address and checks its own ready bits.
The saved ID selects which half writes. Its locked row address agrees
with the saved physical line used for the shared tag and valid bit.
Each read uses its line index to select a half. This relies on adjacent
word offsets within a page, including wrap. Only the cached provider can
borrow the opposite engine, so it keeps the original shared address.

Use Normal caching only for private or externally coordinated memory. The coherent ingress covers the separate writeback region. With the default `NORMAL_MEMORY_WRITER=0`, external data writes require CPU reset before cached data is reused. FROST's board image loaders hold the CPU in reset while replacing BRAM contents. Executable-memory changes require FENCE.I or reset before execution.

On a strict Normal port or with `NORMAL_MEMORY_WRITER=1`, the load queue holds younger loads behind each live FENCE with a nonempty predecessor mask and R or I in its successor mask, and behind each live `LR.aq`, `LR.aqrl`, or `SC.aqrl` (AMOs already block younger loads in `load_queue`). Including I covers FIOM conservatively. With Normal caching enabled, these fences and acquire atomics also invalidate L0 at the ROB head. This permits a coordinated handoff from an independent writer. The VCU118 platform enables this setting for its boot controller. This protocol does not provide continuous coherence. Present limitation: VCU118 boot SRAM writes through port A do not invalidate CPU reservations. Keep the writer off every byte of the target from `LR.W` or `LR.D` through its `SC`. After programming, wait for bit 1 of `0x40023004` to clear and execute `FENCE I,R` before reading the data. Begin any LR/SC update with a fresh `LR`.

This policy creates no dirty BRAM cache lines. FENCE waits for the B response of each earlier write-through store. FROST's BRAM slave responds only after the RAM write, so a successful fence leaves those BRAM bytes updated. An external AXI fabric may acknowledge write-through traffic at an intermediate buffer; it must preserve ordering with subsequent accesses and drain those buffers before resetting or powering down that fabric. B completion alone does not prove final-memory visibility in such a fabric. Reset can still discard unissued store-buffer entries; software must drain writes whose persistence it requires before requesting CPU reset. Already presented AXI writes drain across CPU-only reset as specified above.

## Static address map and PMA configuration

The CPU map is a build configuration shared by all modules using `riscv_pkg`. Supply compiler definitions, or set `FROST_CPU_CONFIG` to a quoted header path containing the definitions. A wrapper does not edit CPU RTL to change these values.

| Definition | FROST default | Meaning |
| --- | --- | --- |
| `FROST_PMA_CACHED_BASE` | `0x80000000` | Cached Normal memory, executable and atomic-capable |
| `FROST_DDR_CAPACITY_LOG2_BYTES` | 30 | Size of that region, as a power of two |
| `FROST_PMA_UNCACHED_BASE` | 0 | Uncached Normal memory base |
| `FROST_PMA_UNCACHED_BYTES` | 262144 | Uncached data/atomic-capable size |
| `FROST_PMA_UNCACHED_EXEC_BYTES` | 131072 | Executable prefix of the uncached region |
| `FROST_PMA_DEVICE0_BASE` / `..._BYTES` | `0x40000000` / `0x31000` | First Device region |
| `FROST_PMA_DEVICE1_BASE` / `..._BYTES` | `0x44000000` / `0x400000` | Second Device region |
| `FROST_PMA_DEVICE2_BASE` / `..._BYTES` | `0x48000000` / `0x200000` | Third Device region |
| `FROST_PMA_LEGACY_DEVICE_STORES` | 1 | Select FROST-specific decoding on the default map, including the DDR alias for supported apertures. Set 0 for generic region decoding |
| `FROST_CPU_DEBUG_BASE` | `0x17c00` | Debug execution slice; the whole nonwrapping 1 KiB must avoid cached DDR. When debug is used, map it into executable uncached Normal memory below 4 GiB |
| `FROST_RVY` | undefined (off) / 1 | The default build sets this and `FROST_RVY_HYBRID` to 1. It sizes the register value paths for capabilities (`riscv_pkg::ValW`). Omit both for ordinary widths |
| `FROST_RVY_EXTERNAL_TAGS` | undefined (0) / 1 | Where an RVY build keeps the capability tags of main memory. 0: a tag controller keeps them in a table in the top 1/128 of main memory, and every CPU reset clears them all. 1: no table; each line's tags leave and return on the AXI user bits (`EXTERNAL_TAGS`), and the memory beside the AXI port stores them. The design does not clear externally stored tags. The memory must clear them on every CPU reset, warm resets included, or capabilities from before the reset stay valid. No board in this repository uses the external setup. |
| `FROST_RVY_HYBRID` | undefined (off) / 1 | Zyhybrid provides integer pointer mode alongside capability pointer mode. Elaboration stops if only one RVY define is present or either has a value other than 1 |

Regions use nonoverlapping, page-aligned half-open intervals; elaboration checks alignment, overflow and overlap. A zero size disables an uncached or Device region. The cached region always has its configured power-of-two size. The executable uncached prefix must fit within its data region. Physical width is derived from the highest region limit, with a minimum of 32 bits and a maximum of 56 bits. Device addresses may be above 4 GiB. There is one cached region and one uncached memory region in this implementation; it is not a runtime-programmable PMA table.

Bare and translated stores to unmapped physical addresses raise a store access fault before issuing an AXI write. Devices permit loads/stores, prohibit instruction fetch and atomics, and bypass every cache including L0. Page tables must reside in the configured cached region; the walker coherently probes L1D and reads through L2.

The external AXI slave defines the UART, FIFO and APLIC register map.
The core decodes legacy UART RX and FIFO read pulses at `MMIO_ADDR` plus
`0x4`, `0x8` and `0xC` for the fixed-latency fixture. `frost_hart` leaves
these pulse outputs unconnected. The SoC's peripheral map and its linker
scripts use the platform addresses.

## Interrupt and debug controls

`i_interrupts` is the packed `riscv_pkg::interrupt_t` value `{meip, mtip, msip}`. `i_interrupts.meip` and `i_seip` supply the machine and supervisor APLIC direct lines to the local IMSIC files. These are synchronous level inputs; hold them until the interrupt source is serviced. CSR enables, delegation and privilege determine delivery. Reset clears the CPU's enables, not the external source. `i_mtime` supplies the synchronous 64-bit time value for the time CSR; the wrapper provides any timer and any required coherent clock crossing.

Each hart owns two 63-identity IMSIC files beside `csr_file` in `cpu_ooo`.
`i_msi_valid`, `i_msi_level` and `i_msi_id[10:0]` accept one MSI on each edge,
with level zero for machine and one for supervisor. There is no backpressure.
The ingress registers a one-hot identity per file before updating pending
state. The files register their output lines into the CPU's interrupt inputs.
Reset clears pending and enabled identities and selects APLIC direct delivery
with `eidelivery = 0x40000000` at both levels.

The hart implements `miselect`, `mireg`, `mtopei`, `mtopi`, `mvien`, `mvip`,
`siselect`, `sireg`, `stopei` and `stopi`. Select registers retain values up to
`0x1ff` and map larger writes to `0x1ff`. Their implemented register decodes
are flops written with the selects. Major priorities and `mvien` read zero.
`mtopi` reports the highest pending, enabled, undelegated major interrupt in
MEI, MSI, MTI, SEI, SSI, STI, LCOFI order. `stopi` reports delegated SEI, SSI,
STI and LCOFI in that order. Both report priority 1 and ignore global interrupt enables.
`mvip` exposes the software SSIP and SEIP bits and the software STIP bit while
STCE is clear. A `*topei` write claims its reported identity; a pure read has
no side effect. The [IMSIC guide](../peripherals/imsic/README.md) gives the
indirect register map and simultaneous-event rules.

The Debug Module interface uses the core clock:

- `i_dbg_haltreq`: halt-request level; CPU entry is precise at the architectural boundary. A fatal stop ignores it until reset.
- `i_dbg_go` and `i_dbg_go_addr`: hold the request and 32-bit execution address until `o_dbg_go_taken` pulses. Go releases a parked hart to its debug code. The address must be halfword-aligned (bit 0 zero). The fetch PC retains bit 0 of an odd address, and the fetched packet starts at the halfword-aligned address. The debug module supplies aligned addresses.
- `i_dbg_data`: stable 64-bit debug data input. Without RVY every committed ddata access pulses o_dbg_data_we. With RVY only writes pulse it. On a pulse, `o_dbg_data_wdata` carries the written value (a plain read without RVY writes back the value it read). With RVY both are `riscv_pkg::DbgDataW` bits: the address, the capability metadata and the capability tag.
- `o_debug_mode` is high throughout Debug Mode; `o_dbg_parked` is high there while no debug command runs. `o_dbg_cmd_err` latches a debug-command exception until the next accepted go or CPU reset. All three clear on CPU reset. Transport and Debug Module state belong outside the tile.

An integration without debug ties the input controls/data low and supplies ordinary executable memory at its boot address. The optional commit and IRQ-status outputs are passive observations, not execution-control handshakes.

## Optional coherent ingress

`ENABLE_COHERENCE=0` is the supported default for an independent CPU. All coherent inputs may be tied low. Regardless of those input values, request-ready, response-valid, response-error, response-ID and response-data remain zero; no inbound traffic enters the hierarchy.

With `ENABLE_COHERENCE=1`, `i_coherent_req_*` / `o_coherent_resp_*` expose
the FROST 32-byte line protocol. This **incoming** interface is separate
from the CPU's outgoing memory master and does not implement ACE or CHI.
Requests carry full physical addresses, 256-bit data, 32 byte strobes,
write/read selection and a 4-bit ID. Hold a request until valid/ready
acceptance. In normal operation each accepted request produces one response
pulse with the same ID, data and an error flag. There is no response-ready
signal, so the agent must always be able to consume responses. IDs cannot
be reused while outstanding.

The ingress holds eight accepted requests with independent completion.
It preserves all four ID bits and presents requests to the home in acceptance
order. Different sectors may complete out of order. A read responds once the home's grant carries its data; a write
responds after the home's completion release. An ID remains occupied until both its response and that release, so a
request that reuses an ID right after its response may wait for acceptance. The queue holds payloads through
backpressure and permits admission while another request executes.

When fatal stop reaches `frost_cluster_memory`, the ingress stops accepting
requests and starting D offers. An offer already waiting for ready stays
valid until acceptance or reset. With link stages, the SoC can still spend
request credits before the link fills. A request waiting in the link or
the ingress queue can remain there until reset.

Keep consuming responses during fatal stop. Once the ingress takes a
read grant or a write release, it still returns exactly one response for
that ID unless reset intervenes. Other requests may never reach that
point, so the wrapper must be able to reset the cluster and DMA masters
without waiting for all outstanding responses.

CPU reset clears the ingress queue and cancels inbound requests and responses.
The SoC resets the AXI bridge, mux and internal DMA masters as part of
the reset sequence. External DMA ports use the SoC interface reset.
Requests accepted before reset are not guaranteed a response. Outgoing AXI
transactions already presented drain as described above.

Requests must be aligned to 32 bytes and remain within the configured cached
memory region. The port rejects invalid addresses. With
`MEMORY_LINK_STAGES=0`, an invalid offer also triggers a simulation
assertion after reset. The ingress queues requests; the coherence home
probes the L1D
and orders their service. The L1D coordinates invalidations with the load
queue, and the home orders DMA with atomic and SC operations. FROST connects
its NIC and DMA test engine, both AXI4 masters, through `axi_mux` and
`axi_coherent_bridge` in `soc_top`
([AXI library](../lib/axi/README.md)). External masters accessing cached
memory must use this path; bypassing it on the external AXI fabric is
noncoherent. AMOs use CPU serialization and this coherence protocol, not AXI
exclusives. Uncached atomic memory must be private to the hart or protected
by the integrating system from competing noncoherent masters.

`i_coherent_req_non_alloc` defaults to zero. When asserted, it steers
misses to L2 way 0. If a hit pins way 0 in that set after the first
lookup, retries use normal replacement. Hits in every way and probes of private
caches are coherent. The AXI bridge derives this hint from each channel's
allocation attribute.

L2 is inside this single-hart `cpu_top`. The outgoing AXI master does not
provide coherence between separate CPU instances.

`frost_hart` contains `coherent_hart_cache`, and `frost_cluster_memory`
contains `coherence_home`. The [cache interface](../lib/cache/README.md#coherent-one-hart-cache-path)
uses S/M permissions for one hart. The home admits twenty-four requests,
four of them kept for its stream prefetcher, with eight probe/data engines and
`L2_NUM_MSHR` fill controls (eight by default). Valid victims reserve one of
`L2_NUM_WB` write-back slots (four by default). Engines share image storage
with eight result credits, and a ninth result buffer holds a grant forwarded
from a fill. Two ordinary PutM controls drain independently.
Identities and way pins last through Release.
There is no E permission or second hart. `ENABLE_COHERENCE` controls DMA
ingress. `ENABLE_CACHED_TIER=0` omits the cache hierarchy.

Reset and fatal handling cover the whole cluster. Debug halt and WFI leave
cache, probe and completion service running.

## BRAM-only profile

`ENABLE_CACHED_TIER=1` is the default. FROST's BRAM-only simulation profile
sets `ENABLE_CACHED_TIER=0`, which builds no L1 or L2 cache and no coherent
agents. The load queue rejects scalar DDR loads, LR and AMOs before
store forwarding, an L0 hit or a memory request. Loads and LR take a load
access fault (cause 5). AMOs take a store/AMO access fault (cause 7).
Vector DDR loads and stores take cause 5 and 7 respectively when the
platform returns DECERR on the uncached port. Each fault reports the
original address in `xtval`.

Plain scalar DDR stores still discard their data. Cached instruction fetch and
page-table walks have no provider. Keep code and data in BRAM and use
Bare addressing in this profile. External integrations should keep the
cached tier enabled even if their boot code resides in uncached memory.

## Verification

Run tests in the pinned repository container:

```sh
./scripts/frost.py cocotb cpu_top_boundary
./scripts/frost.py cocotb cpu_top_custom_map
./scripts/frost.py cocotb cpu_top_strict_map
./scripts/frost.py cocotb cpu_top_vec_ff_irq
./scripts/frost.py cocotb cpu_top_writethrough
./scripts/frost.py cocotb cpu_top_writethrough_custom_map
./scripts/frost.py cocotb cpu_top_memory_errors
./scripts/frost.py cocotb cpu_writethrough_adapter
./scripts/frost.py cocotb cpu_debug_slice_cross_page
./scripts/frost.py cocotb load_queue_writethrough
./scripts/frost.py cocotb fetch_provider_direct
./scripts/frost.py cocotb soc_axi_slave
./scripts/frost.py cocotb cluster_alias_two_fetch_progress
./scripts/frost.py cocotb cluster_alias_redirect
./scripts/frost.py cocotb memory_cdc_late_alias_core_reset
./scripts/frost.py cocotb ptw_errors
./scripts/frost.py cocotb cpu_axi_master
./scripts/frost.py cocotb cpu_memory_fabric
./scripts/frost.py cocotb cpu_uncached_adapter
./scripts/frost.py cocotb frost_cache_hierarchy_errors
./scripts/frost.py cocotb fetch_provider_errors
./scripts/frost.py cocotb fetch_provider_uncached
./scripts/frost.py cocotb tomasulo_wrapper_axi
./scripts/frost.py cocotb hello_world
```

The standalone bench executes real instructions while an external AXI model varies channel readiness and response latency. It checks every aligned byte, halfword, word and dword lane for uncached Normal memory and Device traffic, including retained RAM across reset and exact AXI sizes/attributes. Unit benches separately exercise ownership, reset draining, held responses, cache faults, narrow strobes, and precise uncached store completion. Fetch tests cover replay handoff between cached and uncached memory, including delivery of an instruction-page fault without issuing a memory read.

In both `cpu_top_boundary` and `cpu_top_writethrough`,
`instruction_bus_error_on_same_pc_retarget` delays a branch with a load
and returns one SLVERR for its target as the branch redirects there.
The bench checks response ownership, the first trap and the absence of
a second read of the target.

| Interface requirement | Directed coverage |
| --- | --- |
| Cached traffic and uncached instruction fetch | `cpu_top_boundary` boots real code and exercises the cache. `fetch_provider_uncached` checks memory-tier handoff, page faults and response ownership across redirects and flushes |
| Abandoned MRET refill | `cpu_top_boundary` holds one cached fill, borrows the other engine for MRET and interrupts to low memory. The cached error and the handler reply arrive together with the same local ID. The handler entry retires once without a fetch fault. |
| Narrow MMIO and side-effecting reads | `cpu_top_boundary` and `cpu_uncached_adapter` check all aligned sizes/lanes, exact attributes/strobes, and one side effect per accepted access |
| Debug data | `cpu_debug_slice_cross_page` checks narrow reads on both pages of a relocated slice. `cpu_top_writethrough` checks narrow access and a precise store fault at the last debug byte and a cacheable fill on the following page. |
| Backpressure and response ownership | `cpu_axi_master` and `cpu_memory_fabric` stall channels, reorder responses, and check stable payloads and IDs |
| DDR alias progress | `soc_axi_slave` checks all address orders and repeated local IDs. `cluster_alias_two_fetch_progress` and `cluster_alias_redirect` check alias and fetch data through the cluster and the running hart. `memory_cdc_late_alias_core_reset` checks a cold fill during reset drain and the load after reboot |
| DDR alias stores across reset | `memory_cdc_late_alias_core_reset` checks that a queued store updates one byte, the master discards the stale response and the rebooted hart reads the result without repeating the store |
| AXI errors | `cpu_top_boundary` checks precise instruction/data/device faults and a fatal buffered-store failure. `cpu_top_memory_errors` checks handler readback after rejected Normal SC.W and SC.D writes. `ptw_errors` checks walker failures. |
| Ordering and fences | `cpu_top_boundary`, `data_mem_request_router_axi`, and `tomasulo_wrapper_axi` check store draining, delayed B responses, and store-conditional completion |
| Loads after a read fence | `cpu_top_boundary` checks the flag and data retired after a peer publishes data, and checks the peer's read of an older store against the hart's data load. It covers R,R, TSO, I,I with FIOM, I,R, W,R and O,R. Empty predecessor and NOP controls allow early reads. |
| Loads after acquire `LR`/`SC.aqrl` | `cpu_top_strict_map` (and `cpu_top_boundary`) checks `LR.W/D.aq`, `LR.W/D.aqrl`, successful `SC.W/D.aqrl`, and failed `SC.D.aqrl` against an ordered peer and a `FENCE R,R` control on the strict Normal port. |
| Boot port and cached Normal data | `platform_dma_reset` and `platform_dma_reset_async` wait for the VCU118 boot writer to drain, then check that a load after `FENCE I,R` sees the programmed word both cold and after a prior L0 fill. |
| Instruction visibility | `cpu_top_boundary` warms a 32-bit instruction split across noncontiguous Sv39 frames, rewrites both halfwords, executes FENCE.I and checks the new result |
| Indirect calls and jumps | `cpu_top_boundary` trains ITTAGE to override a taken fast BTB hit above an older link. A call must leave exactly one inner link and predict the matching RET correctly. A plain jump must leave just the older link. Both cases check the architectural link register and target sequence. |
| Interrupts | `cpu_top_boundary` asserts an interrupt during side-effecting reads and writes and checks that it waits for completion without replaying the access. `cpu_top_writethrough` checks saved CSRs, handler-visible results and both retirement slots across WFI wake, writes to interrupt controls and privilege returns |
| Checked vector load error | `cpu_top_vec_ff_irq` holds a timer interrupt pending across a masked fault-only-first DDR read error and checks retirement, the saved PC, vector CSRs and destination bytes |
| Debug and interrupt retirement boundaries | `cpu_top_boundary` checks DPC, DRET and the first resumed PC for a halt during reset, at reset release or with the boot fetch outstanding. It checks a timer interrupt between LR.D and SD in a predicted loop and before the WFI following a cached or uncached SC.D or AMOADD.D. |
| Reset and boot address | `cpu_top_boundary`, `cpu_axi_master`, and `cpu_memory_fabric` distinguish queued cancellation from draining presented transactions, check retained external RAM, and boot at a new address |
| Disabled DMA ingress | `cpu_top_boundary` checks that the disabled ingress remains inactive while outgoing traffic runs |
| Configurable PMA | `cpu_top_custom_map` checks relocated regions. `cpu_top_boundary` and `cpu_top_strict_map` check rejection outside the device windows with both address decoders |
| Optional Normal read caching | `cpu_top_writethrough` repeats the shared boundary cases and checks FENCE.I, read faults, precise SC/AMO errors, fatal buffered writes and a device read parked behind the post-commit write buffer. `cpu_top_writethrough_custom_map` relocates the regions above 4 GiB |
| Committed write buffer | `cpu_top_writethrough` holds L1D store credit after absorption to check fence retirement before a UART write, hashed L0 invalidation on byte-store drain, and load priority when the SQ and buffer both match |
| Read-cache coherence and fills | `load_queue_writethrough` prevents stale responses from replacing newer store data; `lq_l0_cache_128` / `256` / `512` check byte updates and invalidation priority; `fetch_provider_direct` checks hits, conflicts, straddles, late fills and executable-region limits |

When SEIP is already pending and `i_mtime` reaches `stimecmp` on SRET or
the write setting SIE, the interrupt tests accept either entry order. They
check both saves and vectors within one 256-clock test timeout. If SEI enters
first, STI interrupts the S handler. If STI enters first, the M handler masks
STIE and returns so SEI can enter at the original resume PC.

The interrupt suite also checks these entry and retirement boundaries.

- SSI enabled by a write to `sie` waits for an older store to drain and
  enters before a queued SC.D or AMOADD.D can update memory.
- Enabling MSIE takes MSI at the queued instruction's PC and leaves it
  unretired, whether it is a WFI or a misaligned LR.D.
- After MRET, LCOFI enters M ahead of SSI when STIP clears before the
  [CPU rechecks pending sources](../cpu_and_mem/cpu/README.md#aia-interrupt-files).
  The steady-timer control expects STI.

The WFI wake tests require the timer interrupt to save the queued
successor's PC before a queued SC.D, AMOADD.D or ADDI retires or changes
architectural state.

The full-platform `debug_openocd_test` additionally checks halt and resume at WFI,
single-step, breakpoints, register/memory access, privilege, and reset through
the external Debug Module and transport. Set `FROST_REQUIRE_OPENOCD=1` when
running it to require the OpenOCD and GDB sessions. GDB checks register and
memory access, software breakpoints, and single stepping.
