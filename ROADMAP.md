# FROST Roadmap

[Prof. John Goodacre](https://github.com/goodacre-manchester) is helping to
set the direction of this roadmap. The sections are in priority order.

## RVA23 profile and the vector extension

FROST is working toward the RVA23 profile without the hypervisor extension:
the RVA23U64 user profile and every RVA23S64 supervisor extension except H.
[verif/targets/rva23_non_h.json](verif/targets/rva23_non_h.json) gives the
status of each extension, and the fast suite checks it against the X3 build,
its device tree and the test configurations.

All mandatory RVA23 extensions outside H are implemented. Qualifying the
profile needs wider floating-point and vector test coverage,
tests of the privilege and profile properties, and whole-core dependent-use
qualification for Zkt and Zvkt. The [execution-unit proofs](formal/operand_independence.md)
check operand-independent completion and local scheduling interfaces.

Next, improve the vector memory path before adding the second hart.

The remaining RVA23 optional choices are
`Zvksg`, `Zabha`, `Zacas`, `Ziccamoc`, `Zama16b`, `Zfh`, `Zicfilp`,
`Zicfiss`, `Zfbfmin`, `Zvfbfmin`, `Zvfbfwma`, `Sv48`, `Sv57`, `Zkr`,
`Svadu`, `Sdtrig`, `Ssstrict`, and `Sspm`. Claiming `Ssstrict` needs
reserved-encoding and contained-trap qualification.

Svpbmt: a platform with devices that have read side effects outside the physical device quadrant would need the page type to control request parking, committed-store draining and interrupt shielding.

Svpbmt: NC and IO mappings over DDR reach it through an alias region, which the VCU118's 2 GiB map lacks; the VCU118 device tree omits `svpbmt`. An internal uncached attribute that keeps the real address would remove the alias and that limitation; it is deferred.

Vector memory path: plan faster sector issue in `vec_vmu`, paired 64-byte
line transfers, full-line store allocation without fetching old data, a
read-only L1D probe filter, and prefetch training on vector reads. The
[design study](docs/vector_memory_next.md) describes the prerequisite context,
preparation and translation changes and the checks for each step.

Vector against scalar: every kernel pair in
[`vec_perf_bench`](sw/apps/vec_perf_bench/README.md) should run faster as
vector code than as scalar code at VLEN 128, 256 and 512, and
[`known_slower.json`](sw/apps/vec_perf_bench/known_slower.json) lists the
pairs that do not yet. Next come pipelined vector admission with a wider
integer datapath, then vector hits served from the local L1D with a
continuous sector pipeline.

## SMP

Two harts on the X3 first, sharing one L2, with RVWMO litmus tests and Debian
running on both. The coherence design is to scale to four harts, so nothing
in it may assume exactly two.
The second hart will use the coherent request, probe, grant and completion
channels between `frost_hart` and `frost_cluster_memory` (see the
[CPU boundary](hw/rtl/cpu_top/README.md)). An L2 in every hart instead
would need its own coherence design between the private L2s.

With more than one hart, the home would probe the other L1Ds, and dirty
data would still pass through the L2 rather than directly between the L1Ds.
A coherence unit at the L1 level can follow if measurements show that the
probes or the trip through the L2 limit performance: it would keep a copy
of each L1D's tags, so that a request probes only the caches that hold the
line, and move lines directly between the L1Ds.

The coherence design must cover everything a hart can hold: L0 data,
outstanding fills, executed but unretired loads, AMOs, LR/SC reservations, and DMA.
Snooping live load-queue entries is not enough, because an entry is freed as
soon as its result is staged for the common data bus, before the load retires,
so returned loads stay observable until they retire. A store acquires M before
it writes. Probe data and acknowledgements must keep making progress when every
queue is full.
Further work targets reader latency and DMA throughput. The single-hart
queue sizes and lane choices will need revisiting for the second
hart's memory traffic.

Writable BRAM stays private to one hart. Its read caches are outside the
coherent ingress, and its instruction and data copies are separate, so a
store to it does not reach another hart's cached copies, and an AMO on it is
not atomic between harts. Data the harts share lives in DDR.

The steps to the second hart keep the single-hart build cycle-identical until
the two-hart configuration exists:

1. A written two-hart protocol contract, checked in the protocol model,
   before any RTL changes.
2. Hart identity throughout: request sources, reply routing, the home's
   completion endpoints, `mhartid`, and the per-hart CSRs carry a hart
   number.
3. The home probes both L1Ds. Reads, store upgrades, and LRs probe the other
   L1D, and each engine accepts each hart's reply on its own, since two
   engines probing the harts in opposite orders would otherwise deadlock.
4. A two-L1D cluster bench and bounded proofs for the races a second
   requester creates: reads and writes to one sector from both harts, an
   upgrade crossing an invalidation, a write-back crossing a probe, LR/SC
   and AMOs across harts, and DMA against both harts.
5. A two-hart `cpu_top` and SoC: per-hart timer compare and software
   interrupts, APLIC and IMSIC targets for each hart, debug-module hart
   selection, and a boot path that starts the second hart.
6. Two-hart bare-metal tests, RVWMO litmus tests, and multi-hart debug
   tests.
7. A two-hart X3 build and hardware runs.
8. OpenSBI hart start and Linux SMP, up to Debian on both harts.
9. Multi-hart performance work, such as a hint that lets the home skip read
   probes the other hart does not need, and home capacity sized for two
   harts.

Done means Debian running on both harts, multi-hart scaling reported
separately from single-hart performance, and hours of sustained-load testing
that repeatedly exercise the recovery paths.

## Memory system

A second memory channel would need about 16 reads in flight to use its
bandwidth, according to the [performance model](perf-modeling/README.md)'s
sweep of the previous hierarchy.

Alongside the hit-path and streaming-load work in Linux performance, items 8
and 9, planned work would fill or install both 32-byte sectors of a 64-byte
line at once, and let fills and store updates go ahead without holding up
lookups. Four follow-ups remain open to recover kernel throughput:

- Recover the slower `ddr_bench` copy and write kernels at low DDR latency,
  and the slower L2-resident `store_fill_bench` `memcpy`, without undoing the
  fix that ends a stream prefetch's decision on a same-cycle store push.
- Recover the slower 48-byte partial-line store fills, the slower aliased and
  plain stream reads, and the slower copy and stride reads that the latest L1D
  read-path changes left, without losing their `memcpy` gains.
- Recover the slower `ddr_bench` sequential reads and the slower scalar
  reference kernels in `vec_perf_bench` at each vector length that the recent
  cache, fetch and integer-issue changes left.
- Recover the slower `ddr_bench` copy and write kernels at some DDR latencies
  and the slower `store_fill_bench` points left by keeping load misses ahead of
  look-ahead beside borrowed stores and by the head store's write-back credit
  wait, without losing their FFT and partial-line store gains, and the two
  slower integer scalar stride kernels in `vec_perf_bench` at VLEN 512.

Associativity changes remain an option for workloads that collide after
hashing.

## Verification

Next, extend the proofs and reach the uncovered schedules below.

Evaluate optional whole-SoC control-signal toggle coverage using the
[coverage report](tests/README.md#coverage) before extending its CI use.

The unbounded L1D grant-ownership proofs (`coherence_l1d_grant`,
`coherence_l1d_grant_line`) have home-side atomic/probe serialization proved
by `coherence_home_serial` for all eight legal request identities: no
same-address probe after an accepted atomic GrantM until release, and a
checked SC's read probe keeps its identity. Reset covers exercise both rules
for every identity. The `coherence_l1d_home` composition also proves the
same-sector SC/write-back exclusion with eight L1D endpoints, stream
prefetching, `cbo.zero` and full-line stores enabled together, extending the
one-endpoint `coherence_sc_wa` result. Its staged induction discharges all
sixteen original home premises at directly connected L1D inputs and proves
the home's own four input contracts. It uses one-way caches, 64-byte home
lines, three home completions, two engines and two fills. Reset covers reach
SC grants, checked-SC probes, both write-back acknowledgement paths and all
eight live endpoints. `coherence_l1d_link` proves all sixteen home premises as
the L1D sees them through the production shared links with one, two and three
register stages, including atomic/probe serialization, checked-SC identity and
the same-sector SC/write-back exclusion. It also rechecks the unchanged grant
assertion with writeback withdrawal enabled. Reset covers reach both SC
outcomes, ordinary and absorbed writebacks, AMO/probe overlap and grants for
every endpoint at each link depth. CPU-side contracts, four-way replacement
and 32-byte home-line composition remain open.

The earlier 32-byte home-line snapshot induction failure at `p_snap_op_wb_2`
was a reset-reachable bug in `coherence_l1d` (`look_snapshot_valid_q` and
`look_valid_q` were not invalidated on `store_twin_alloc`, letting look-ahead
select a `cbo.zero` twin using stale conflict bits behind a live write-back).
It is fixed for 32-byte home lines while leaving 64-byte builds unchanged,
covered by the `cbo_zero_twin_waits_for_live_writeback` regression in
`verif/cocotb_tests/cache/test_coherence_cbo_zero.py`, and closed by the
32-byte unbounded induction chain (`owned_prove_32`, `snapshot_prove_32`,
`prove_32`) in `formal/coherence_l1d_grant_line.sby` (the same eight-endpoint,
one-way standalone geometry without four-way replacement, delayed links or
home composition).

Unbounded proofs of the remaining eight-endpoint L1D control checks,
including the hit path's slot and answer checks and the prefetch acquisition
window checks, need more endpoint protocol lemmas, such as that a failing or
filled read is owned and unanswered and that endpoint 0 completes only after
its installation.

`data_mem_request_router` has depth-16 bounded model and cover checks
(`bmc_var_uncached` and `cover_var_uncached`) for `VARIABLE_UNCACHED=1`.
Full-block checks for `tomasulo_wrapper` still need the core's
`SPLIT_RS_DISPATCH`, `ROB_SHARED_LINK_BANK`,
`REGISTERED_SECTOR_MATCH`, `MEM_RESPONSE_ERRORS`, `CACHE_NORMAL_MEMORY`,
`CMO_HOME`, `VECTOR` and `L0_CACHE_DEPTH`. The wrapper's depth also misses its
four early-load-wakeup checks. The store queue's precise uncached rule is
checked in simulation only, not proved of the ROB and cpu_ooo.

Open: restore the four-record store-boundary partitions
(`coherence_store_boundary:bmc_four_control`, `bmc_four_value_0_w0` through
`bmc_four_value_0_w3`, `bmc_four_value_1`, `bmc_four_value_2_w0` through
`bmc_four_value_2_w3`, and `bmc_four_value_3`,
currently at depth 114 with the L1D hit path) to depth 120, and further
shorten `bmc_intervening_other_value`. Restoring depth 120 needs additional
lemmas, smaller check cones, or model refinement to keep every partition
under 15,840 s.

Open: `coherence_store_boundary:cover_edges_same_combined` reaches its three
covers on the back-to-back schedule without itself requiring that the two
stores share one record; gate its covers on a seen flag, as the same-sector
AMO covers are gated.

Open: two directed L1D schedules for full-line paths that the bounded control
checks do not reach. One forms a full pair behind an older pending head from
eight scalar writes, grants it on a borrowed load endpoint, and retires the
head and the pair, covering the data twin's `TwinOp` and the endpoint's Done
with the safety properties checked through that completion. The other
installs a Modified upper sector through ordinary requests, then forms a
different full pair in the same set, covering the twin's victim freeze and
checking a watched byte through installation and write-back. No free-input
trace of 40 cycles or fewer reaches the first, and a store-only search found
none for the second.

Open: `coherence_l1d.sby`, `coherence_store_boundary.sby` and the
original unbounded pair of `coherent_hart_cache.sby` run a plain `opt`
before SymbiYosys gives their registers free starting values. A
register without an initial value can then be fixed to the constant it
loads, fused with a register that shares its input, or
folded to a constant x that each reader resolves separately, which drops
behaviors from their checks. Keep registers without a reset free, including
AMO operands and SC table registers. Re-measure solver costs after preserving
those starting states, then size the affected jobs within their CI limits.
Thirty-nine other `.sby` files run such an optimization after their own
`setundef` or without one, and nineteen files in `DONT_CARE_OPEN` (one of
them without `opt`: `coherence_read_capture.sby`) run a plain `memory_map`.
Planned: `-keepdc` in those files, re-measured.
`rs_payload_twin.sby` starts both copies from a zero state; `immu_bare.sby`
runs `opt -purge`; the store-home BMCs run `peepopt`, and both its compact
covers and `coherence_sc_wa.sby`'s covers run `abc` and
`opt -keepdc -mux_bool -fine`, which merges equal multiplexer output bits;
the load-queue capture checks run `abc` after cutting every flip-flop; and
the AXI bridge's partitions map their assertions with a file of their own. In
files named above, the L1D conflict proofs run `opt -full` and `sat` after
cutting every flip-flop.

No list of allowed command forms keeps undefined constants, which SymbiYosys
also makes free only after the script. Passes inside those forms fuse or fix
them: `opt_muxtree`, `opt_expr`, `opt_merge` and `opt_reduce` in
`opt` and `prep`, `proc_rom`, `proc_dlatch` and `proc_dff` in `proc` and
`prep`, and the default `techmap`'s shift templates
([formal/README.md](formal/README.md#adding-a-new-formal-target) gives
each case).

Open: a few primitive blocks in the load queue, the Tomasulo wrapper, and the
SoC top have no [equivalence comparison](formal/README.md#primitive-twins)
yet; `NOT_COVERED` in `tests/test_prim_twins.py` gives the reason for each.

## ASIC-ready RTL

To be ready for an ASIC, the RTL still needs:

1. Reset. An FPGA loads declared initial values into registers at
   configuration; ASIC synthesis ignores them. Every register that relies on
   one needs a reset or a documented reason its starting value does not
   matter, checked by simulations that start registers and memories at
   random values, across several seeds.
2. Memory wrappers. Asynchronous reads, such as reads of BTB tags, still
   need flip-flop or latch arrays. The ASIC top uses data-only instruction
   memory with the PC-metadata overlays disabled. See the ASIC flow's
   [SRAM-instance list](asic/README.md#instances-built-from-sram-macros).
3. The remaining memories in the [ASIC flow](asic/README.md). The flow
   still mocks memories larger than 4,096 bits without a matching macro as a
   single row of flip-flops. These include asynchronous arrays such as the
   TAGE tables and the synchronous payload and update RAMs in the backing BTB.
   The final GDS leaves the macros' cells empty, since their layouts are not
   in the repository
   ([results](asic/README.md#results-with-the-sram-macros)).
   FreePDK45 is not a manufacturable process, so a foundry flow is still needed.
4. Clock domains. An independent CPU clock adds crossing latency to cache
   misses.
   The [ASIC flow](asic/README.md#timing-constraints) bounds JTAG toggles
   and held DMI payloads at `0.8` of the faster clock period in both CPU
   clock modes. Matching the X3's separate `1.5` allowance for held
   payloads would require distinguishing them from the toggles.

## Single-core performance

Further single-core work is paused while memory performance
on the coherent hierarchy and timing margin at the target clock are
restored. A score counts only from a run of at least ten seconds that
passes the CRC checks for both official seed sets, with the compiler flags,
the `sw.bin` hash, and memory and cache settings recorded; see the
[CoreMark README](sw/apps/coremark/README.md).

Priorities, guided by the performance counters and timing reports:

1. Branch prediction. Reduce the remaining mispredictions.
2. Pairing across fetch windows. Fetch normally reads two words and feeds a
   16-halfword parcel queue. The queue can supply a pair from successive
   windows when the required parcels and slot controls allow it. Sequential
   fetch normally steps eight bytes. It can step four bytes at the last word
   of a line to realign the next window once the protected entry line has
   passed. A three-word fetch window is parked because qualifying the third
   word and its predictions lengthens the next-PC and fetch-control paths at
   the target clock. Measure future fetch-width changes on compressed code
   across different layouts. CoreMark runs without compressed instructions
   and should use them once throughput is stable across link orders.
3. Lower pointer-chasing latency. Take a cycle out of load-to-use latency,
   try associativity in the load queue's L0 cache if its conflict counters
   justify it, then prefetching for dependent loads. The L0 holds 512
   entries because its misses to BRAM cross the AXI boundary. The L0 has
   one write port. A committed store update displaces a simultaneous
   load-response fill. A later access to that doubleword can miss unless
   the store or another fill supplied it. Other doublewords in the sector
   have their own entries.
4. Back-to-back integer issue. Let INT_RS port 1 issue ALU operations woken
   from the stage-2 ALU results, fitting its selection and operand capture to
   the target clock. FP_RS uses the registered CDB, an eligible staged load
   on a free lane, and early tags from the pipelined FP unit. Measure which
   dependencies still wait for a registered broadcast. The integer station
   closes back-to-back ALU wakeup when FP work or pending results overlap two
   or more resident MEM_RS entries, because earlier integer operands can
   reorder memory issue around FP stores. It reopens after 16 consecutive
   cycles without the overlap. Early load wakeup has a separate enable.
   A back-to-back path that keeps that memory order would retire
   this guard. Its current form leaves the scalar strided, one-word copy and
   half-precision dot-product loops a few cycles slower than its earlier,
   broader form did.
5. Fewer front-end bubbles. Compare a tagged predecode cache with a stream
   buffer. A taken slot-2 prediction costs one bubble and a PD redirect
   two. Fetch must keep working with variable-latency memory.
6. Cheaper 32-bit operations on RV64. Use instruction traces to evaluate
   fusion or elimination at rename. Any such transformation must keep precise
   exceptions, retirement counts, and debug single-step behavior, and be
   formally verified.
7. Queue capacity where counters show pressure. Larger INT RS, ROB,
   and load-queue sizes are deferred for their small gain beyond sixteen INT
   reservation-station entries, and a second memory port would add little.
   A third lane is worth considering only if front-end and memory work leave
   issue width as the limit.
8. Dispatch at a nearly full reorder buffer. When a two-instruction bundle is
   present and only one reorder-buffer entry is free, neither dispatch slot
   fires, because the bundle needs two entries. Letting the older instruction
   dispatch alone would use that last entry instead of stalling both slots.

Performance changes must improve general workloads, never by recognizing
benchmark code, PCs, or data patterns. They must pass the full regression in
both memory tiers, keep DMA coherent and the core RTL portable, meet the
target clock, and not materially slow CoreMark-PRO or Linux. Changes to the
load queue, its L0 cache, or queue capacities must also update the DMA
coherence argument: the parameter bounds, and why DMA admission and service
still make progress, including for loads that have not yet retired.

## Linux performance

Next, reduce the costs of stores, address translation, branch prediction,
and arithmetic in Linux workloads.

1. Stores. Taking ownership of a single 32-byte sector without fetching its
   64-byte home line would still need per-sector L2 validity tracking.
   Hiding store-miss latency is not planned. A first version checked the
   next store record's sector on the hit port while the head record
   installed, and gave a record that would miss the look-ahead turn first.
   A lighter version reserved one extra look-ahead turn only when an
   ordinary head store completed with another record waiting. Neither gave
   a consistent gain on the store benchmarks, the lighter one changed no
   cycle count on the current set, and both made the target clock harder
   to meet. Revisit only if a workload spends a large share of its time
   waiting on store misses.
2. Data translation. On a miss in both the DTLB and the S1 4 KiB translation
   cache, the shared 2,048-entry second-level TLB waits for
   S1 to report the miss; starting that lookup on the bypass miss whenever the
   port is idle would remove that wait while keeping instruction-TLB priority.
3. TLB reach. Starting the page-table walk in parallel with the second-level
   TLB lookup and cancelling it on a hit would remove a cycle on data misses.
   Coalescing Svnapot 64 KiB ranges, which use ordinary 4 KiB TLB entries,
   and extending 4 KiB-page reach beyond 8 MiB would be next steps.
   A selective `sfence.vma` that reaches the second-level TLB while it is
   still running an earlier flush becomes a full flush: correct, but it
   discards entries the selective form would have kept. Handling a second
   flush selectively during the scan would preserve unrelated entries; that
   change waits because the behavior is already correct and affects only
   performance.
4. Branch prediction. A backing-BTB hit served from IF would save a bubble,
   but its correction would sit on the fetch loop, one of the hardest paths
   at the target clock.
5. Floating point. Use workload traces to guide the next scalar
   floating-point changes.
6. Integer multiply and divide. Use instruction traces to evaluate lower
   latency for dependent operations.
7. Load queue depth. DDR latency dominates many Linux workloads. The memory
   reservation station and load queue each have eight entries. A 16-entry
   memory reservation station (`MemRsDepth = 16`) with a balanced two-level
   pick removed every full-station cycle in CoreMark but made CoreMark
   slower, so the eight-entry station stays. Revisit a deeper station once
   that slowdown is explained, and only where workload counters show
   queue-capacity pressure.
8. Streaming loads. The load queue and the L1D track eight cached loads, so
   their demand requests for a sequential stream of 8-byte loads cover only
   two 32-byte lines at a time. More cached loads in flight or one read
   slot per line for loads to the same line would let one stream keep more
   lines in flight. Requests that join a fill, and instruction, page-table
   and DMA reads, repeat the tag lookup and data read after the line
   installs. Two waits remain between the L1D and the home: after the L1D
   acquires an endpoint, and for the controller's own lookup.
9. L1D read hits. Offering the hit port directly from the L1D input instead
   of its input registers would remove a cycle on hits, at the risk of
   crossing the core-to-cache boundary into the cache arrays in one cycle
   at the target clock. The hit path retries a bank refusal during a non-read
   controller lookup when no new read arrives. A new load replaces the
   retained offer and an LR or AMO drops it. An offer refused during a
   controller read lookup or same-set array update, or blocked by an active
   probe or a holder of its sector, still falls back to the controller.
   Retrying those refused offers and qualifying probes by the load's sector
   would answer more of them. The L1D controller still shadows a load
   that it selects while the hit path holds it, which starting misses from the
   hit path's tag result would avoid.
10. Compressed code. Improve fetch and dispatch width on mixed 16-bit and
    32-bit code. The parcel queue can pair two 32-bit instructions starting
    at an odd halfword when all four parcels are ready and the pair passes
    the slot checks. Options include a staged target-buffer lookahead for a
    16-bit instruction at the start of a fetch word that does not pair with
    the next one, and alignment flags (`-falign-loops`, `-falign-jumps`)
    for self-built software.
11. Cached load launch. An optional filter to skip early launch on matching
    older store addresses if forwarding discards too many reads remains
    open. A combinational store-queue probe at load staging is an
    alternative that would also cover low-BRAM loads, but places the
    store-queue compare, L0 lookup and capture in one cycle and carries
    higher risk at the target clock.
12. Dependent load address chains. On pointer-chasing and array-indexing
    loops, core address calculation and wakeup add latency alongside the
    memory hierarchy. Building Linux workloads with `Zba` replaces
    shift-and-add address sequences (`slli` followed by `add`) with
    indexed-add instructions such as `sh3add` without RTL changes; for
    binaries built without `Zba`, fusing `slli` and `add` into `sh3add` at
    decode or rename would shorten the chain, subject to front-end paths at
    the target clock and preserving precise exceptions, retirement counts,
    and debug single-step behavior. L0 associativity (see Single-core
    performance, item 3) helps working sets that fit in the 512-entry L0,
    not larger working sets that overflow it.

## Core area

A second hart duplicates the core and its L0 and L1 caches and shares the
L2, the DDR controller, the NIC, and the DMA engine, so each LUT cut from the
core is saved once per hart. Next, reduce area in the largest blocks: the
fetch stage and its predictors, the integer reservation station, the ROB,
and the two ALUs.

## Possible future work

- Inspect a hart after a fatal memory-error stop. The stop holds commit and
  the front end, and the debug module reports the hart as unavailable, so a
  debugger can neither halt it nor read its registers. Inspection needs the
  debug path exempt from the commit hold, the front-end stall and the
  blocking of memory requests, while the program under debug stays stopped.
- Synchronize the PHY management reset into the MDIO sequencer clock domain.
- Extend the network receive test beyond the default ring size so it checks descriptor wrap.
- The second DDR4 interface on the VCU118 could have its own memory
  controller.
- Clocking the `BSCANE2` debug transport and bounding its toggle and held DMI
  payload crossings on the VCU118, where the debug transport remains without
  those bounds, to match `boards/x3/constr/cpu_clock_boundary.tcl`.
- A PCIe Gen3 x4 root complex between `soc_top` and PIPE, the PHY interface
  that ASIC PCIe PHYs also use, with a small wrapper for the FPGA's
  transceivers, so that Linux finds NVMe drives and other devices with its
  standard drivers. The X3's PCIe lanes go to its host connector, where
  FROST is the device rather than the root, so hardware tests of the root
  complex need a board with a downstream slot or connector. The root complex
  also needs wider PCIe configuration and device BAR apertures.
- Storage beyond the NFS root: NVMe drives through the root complex, a block
  device that the host serves through the X3's PCIe Gen4 x8 host interface
  with FROST as the endpoint, or iSCSI with ext4.
- A frame buffer with HDMI output for a local display, in dual-ported on-chip
  memory such as UltraRAM so that refresh traffic stays off DDR, with a
  clock-domain crossing from the SoC clock to the pixel clock. It needs a
  board or bridge board with an HDMI output.
- Preserve implementation margin as the default configuration evolves. Changes
  held for that work:
  - Revisit the path from the coherence completion endpoint's registered
    phase to the L1 data cache's read-wait flags when working on this
    clock target.
  - Revisit the paths from the vector issue queue's head into the vector
    engine and into the integer execution state machine when working on
    this clock target.
  - Form the data MMU's walk eligibility without the partial-flush cancel and
    apply that cancel with the DTLB hit check last, shortening a path from
    the ROB head into walk arbitration that limits the clock without changing
    cycle behavior. It waits for work toward the target clock to check
    whether the walk-request path into the second-level TLB needs the change.
  - Drive the ROB's trap and xRET requests from registered head-condition
    flags and feed the single-step commit hold from registered state,
    shortening a path from ROB head state through trap and commit control
    that limits the clock. It adds a cycle to trap and xRET entry while
    leaving ordinary retirement unchanged, and waits for work toward the
    target clock to check whether that path needs the change.
  - Move rare-event controls (single-step `step_done_q`, `fence.i`, LR,
    coherence probe valid, fatal stop, and reset) out of high-fanout core and
    memory-path cones, using local registered copies or separate gating where
    rare-event latency does not affect throughput, to shorten paths that
    limit the clock. It waits for work toward the target clock to determine
    which of those cones need separation.
  - The Normal-memory L0 resolves the store tag at drain launch, accounts
    for competing writes and invalidations, and registers the result for
    the next cycle's RAM write. Moving that decision before launch using
    the store queue's next drain address remains an option if the lookup
    limits the clock. It would change the store-queue, load-queue, and L0
    interfaces and their verification harnesses.
  - Enable the one-stage register link (`MEMORY_LINK_STAGES=1`) in the X3 top
    so every coherent channel between `frost_hart` and `frost_cluster_memory`
    crosses a register stage, shortening cross-boundary paths that limit the
    clock. Because that stage adds latency to L2 hits and misses, it waits
    until work toward the target clock shows whether the X3 needs the
    boundary stage.
- Routing the ASIC flow in CI again, through a hierarchical flow: large
  blocks hardened separately and placed as macros.
- A redesign three or four instructions wide, sized first with a
  performance model
- The hypervisor (H) extension
- CHERI capabilities (RVY), following version 0.9.10.1 of the RISC-V CHERI
  specification, with a capability tag controller and a software
  revoker, so that the toolchains and Linux work for other RISC-V CHERI
  cores also apply to FROST
- Zbkx, Zknh, Zkne, Zknd, Zksh, and Zksed, together with Zbkb and Zbkc,
  complete the Zkn and Zks scalar cryptography suites.
- The Integrated Matrix Extension (Zvvm), after the vector unit is
  complete. Its matrix multiply-accumulate and tile load and store
  instructions keep matrix tiles in the vector registers, so it would
  reuse the vector unit's register file, multipliers and memory path.
