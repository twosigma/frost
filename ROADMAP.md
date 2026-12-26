# FROST Roadmap

[Prof. John Goodacre](https://github.com/goodacre-manchester) is helping to
set the direction of this roadmap. [Near-term work](#near-term-work) comes
before the [work held until RVY is integrated](#held-until-rvy-is-integrated).
The later sections give the detail.

## Current state

The hardware described here is built with default feature switches. These
include `FROST_ZFBFMIN=1`, `FROST_VECTOR_ZVFBFMIN=1`, `FROST_VECTOR_ZVFBFWMA=1`,
`FROST_VECTOR_ZVFH=1`, hardware misaligned access on the VCU118 and the RTL
setting `FROST_VECTOR_DOT4=1` for the packed dot products.

FROST is a single-hart, two-wide out-of-order RV64GCB core with Sv39 virtual
memory, machine, supervisor and user modes, and the RVV 1.0 vector extension.
The [README](README.md#supported-risc-v-extensions) lists the supported
extensions and the [profile strings](README.md#profile-strings).

The X3 has VLEN 256 and can be built without the vector unit (`--no-vector`).
The VCU118 is scalar by default, and its `--vector` build takes VLEN 128, 256
or 512. Vector builds include `Zvfh`, `Zvbc`, the `Zvkng` and `Zvknc`
cryptography suites and the draft `Zvdot4a8i` integer dot products (formerly
`Zvqdotq`). The default vector device trees advertise both names.

Misaligned loads and stores in cached memory run in hardware. The core
implements the `Zicbom`, `Zicbop` and `Zicboz` cache-block extensions, scalar
`Zfh`, `Zbc`, `Zbkb`, `Zbkc` and `Zbkx`, AIA (`Smaia`, `Ssaia`), state enables,
`Sscofpmf`, pointer masking (`Ssnpm`, `Supm`), `Svpbmt` (with the VCU118's
uncached DDR alias above 4 GiB) and `Svvptc`. BF16 (`Zfbfmin`, and on vector
builds `Zvfbfmin` and `Zvfbfwma`) is on by default, with `=0` build opt-outs.

The SoC has a coherent 10GbE NIC, and Debian 13 boots from an NFS root. A
[standalone C++ Verilator runner](hw/sim/native/README.md) simulates the RTL
and has a demo container. A
[two-hart coherence protocol model](verif/smp/model/README.md) checks the
rules that a shared home has to keep. CI splits formal proofs across jobs
and reuses passing simulation and proof results whose inputs are unchanged.

## Near-term work

### Single-hart performance, closure and profiles

- Turn on the performance features that the RTL has and leaves off by default,
  each once it passes the regression and meets the target clock.
- Optimize floating point, vector arithmetic, vector cryptography, division
  and branch prediction without restructuring the caches, MMU or load-store
  path. [Single-core performance](#single-core-performance) and
  [Linux performance](#linux-performance) list candidates.
- Close the X3 design at its target clock. See
  [X3 closure at the target clock](#x3-closure-at-the-target-clock).
- Qualify the [profile strings](README.md#profile-strings) on the X3, as
  described under
  [RVA23 profile and the vector extension](#rva23-profile-and-the-vector-extension).

### Vector unit for language-model inference

Inference with quantized weights sets the order of the next vector work. Until
RVY is integrated, these steps leave the caches, MMU and load-store path as they
are. Keep matrix tiles in the vector registers and use the existing vector
load/store path for all tile loads and stores.

1. Measure first. For `Q4_0` and `Q8_0` at VLEN 256 and 512, report useful 8-bit
   integer multiply-accumulates per cycle next to
   [tokens per second](#cpu-integrated-ai-isa).
2. Give VLEN 512 the same support as VLEN 256. Only VLEN 256 can read ahead to
   the next group of registers during eligible floating-point and BF16
   operations, or run selected floating-point instructions alongside packed dot
   products. Extend those features to VLEN 512, close the gaps in its tests,
   proofs and boot images, and include it in the design of `Zvvm`.
3. Let the integer multiply lanes grow with VLEN. The same four lanes serve
   VLEN 256 and 512 today. Try eight for VLEN 512.
4. [Model two memory channels](#memory-system) with 16 to 48 outstanding reads.
   Any hardware changes for a second memory channel must wait until RVY is
   integrated.
5. Start with `Zvvi4i32mm` for four-bit weights, ahead of the other `Zvvm`
   instructions.

The [FP lane choice](docs/vector_fp_lanes.md) lets VCU118 use two lanes
by default to save space while X3 keeps four.

If the measurements support it, a second dot-product pipeline and a larger
multiply array for `Zvvm` come next. Both would read from and write to the
vector registers.

### ISA alignment

- Extend the conformance tests for `Zvdot4a8i` (draft 0.7).
- Add the Integrated Matrix Extension (IME),
  [`Zvvm` 0.9.0](https://github.com/riscv/integrated-matrix-extension/tree/v0.9.0):
  the `Zvvi4i32mm`, `Zvvi8i32mm`, `Zvvi16i32mm` and `Zvvbf16fp32mm` matrix
  multiply-accumulates, the `Zvvmtls` tile loads and stores and the
  `Zvvmttls` transposing tile loads and stores. Tiles stay in the vector
  register file and move through the vector load/store path, so that RVY
  capability checks apply to them.

### RVY (CHERI) integration

Add CHERI capabilities (RVY), following version 0.9.10.1 of the RISC-V CHERI
specification, with a capability tag controller and a software revoker, so
that the toolchains and Linux work for other RISC-V CHERI cores also apply to
FROST. The design will build in three configurations:

- without RVY;
- RVY hybrid, the intended default, which runs both integer-pointer RISC-V
  code and CHERI code;
- RVY purecap.

Shorten Verilator builds and CI so that CI covers all three. Close the design
at its target clock, including the RVY load/store and register capability
paths.

Software for the hybrid build is expected to use the
[profile strings](README.md#profile-strings) with `_zyhybrid_zylg` appended,
and `-mabi=lp64d` for integer pointers or `-mabi=l64pc128d` for pure
capabilities. This combined `-march` spelling is provisional until a named
CHERI toolchain accepts the full strings with both ABIs. GCC 16 and Clang 23
do not accept these extension names, so RVY software needs a CHERI toolchain.
The hybrid build will run purecap programs as well; only the purecap build
will be limited to them.

## Held until RVY is integrated

The following wait for RVY integration, so that the units they add or rewrite
support capabilities from the start.

- A second hart, the proposed next major architecture step after RVY. Work on
  it does not start until RVY has landed and the single-hart checkpoint—with
  performance work, cleanup, CI and closure at the target clock—is complete.
  Whether to proceed, and in what form, is
  [decided at that checkpoint](#second-hart).
- Three-wide superscalar issue.
- Major restructuring of the caches, MMU or load-store path.

## RVA23 profile and the vector extension

Qualify the [profile strings](README.md#profile-strings) on the X3 with default
feature switches: RVA23U64 for user mode, and RVB23S64 with the vector and
other options for supervisor mode. The supervisor strings cover every RVA23S64
requirement except `Sha`, the augmented hypervisor extension, which includes H
and its companion requirements. FROST implements `Ssstateen`, one of those
requirements, separately.
Extend floating-point, vector, privilege and profile-property coverage and
check Zkt and Zvkt through whole-core scheduling, retirement and dependent use.
Use the [profile inventory](verif/targets/rva23_non_h.json) and the
[execution-unit contracts](formal/operand_independence.md) to track the work.

Make the [X3 qualification run](verif/targets/rva23_non_h_tests.json)
reproducible. Pin the design revision, elaborated parameters, device tree,
simulator, architectural-test and reference-model revisions, seed, DDR
aperture and backing capacity. Use both the X3 PMA and VLEN 256 reference
overlays. Give each comparison limitation a directed test, comparison or
scoped proof, and record the reasons for any skipped cases. Use permitted
outcome sets where the architecture allows differences in translation,
interrupt timing or partial stores.

Check the shared-memory contracts on the real X3 hierarchy.

- Race aligned 16-bit and 32-bit instruction replacement against fetch at
  sector, line and aperture boundaries for qualifying memory attributes.
  Require complete old or new instructions before synchronization and the
  published instructions after `FENCE.I`.
- Check AMO values and ordering with a coherent DMA observer. Check permitted
  SC failures and constrained LR/SC progress under stated fairness and
  interference conditions.
- Qualify split scalar integer, floating-point and vector accesses on cached
  DDR across sectors and pages, including fault address, write suppression on
  precheck failure, masked elements, restart and DMA interference. Keep the
  trapping cases for misaligned atomics, BRAM and devices. Check cache-block
  zero, clean, flush and invalidate at the coherence point, including both
  sectors and the neighboring bytes.
- Check publication of dirty page tables to instruction and data walkers
  after the required fences, including ASID and global matches, NAPOT
  subpages, stale responses, PMA and A/D failures, and invalid-to-valid
  visibility. If a second hart proceeds, extend the applicable checks to remote
  instruction synchronization, shootdowns and inter-hart interference during
  bring-up.

Optional profile work includes SM3 and SM4 for `Zvksg` and reserved-encoding
and contained-trap qualification for `Ssstrict`. Other optional choices are
`Zabha`, `Zacas`, `Ziccamoc`, `Zama16b`, `Zicfilp`, `Zicfiss`, `Sv48`, `Sv57`,
`Zkr`, `Svadu`, `Sdtrig` and `Sspm`.

Svpbmt: NC and IO mappings over DDR reach it through an alias region, which
takes physical addresses outside the PMA map (on the VCU118, a 33rd address
bit). An internal uncached attribute that keeps the real address would remove
the alias and that cost; it is deferred.

Cached vector reads train the L2 stream prefetcher. Once RVY is integrated,
improve the vector memory path with paired 64-byte transfers within one
authorized command, full-line store allocation without fetching old data, and a
filter at the home that skips L1D read probes on a proved absence (by default
the L1D's own
[probe page filter](hw/rtl/lib/cache/README.md#probe-page-filter) already
answers eligible probes for absent pages without an array lookup).
Keep the 32-byte fallback and preserve ordering and partial faults in paired
transfers. Extend checked runs to overlap work across sector boundaries.
The [vector memory study](docs/vector_memory_next.md) describes the designs
and their checks. Settle these interface choices before replicating the hart's
line client.

Close the remaining vector losses against scalar at VLEN 128, 256 and 512
in [`vec_perf_bench`](sw/apps/vec_perf_bench/README.md). Keep the required
comparisons and remove [exceptions](sw/apps/vec_perf_bench/known_slower.json)
as the pairs recover.

Target `>=80%` useful-work hardware utilization for each supported vector
and vector-crypto datatype and instruction class. Divide useful active-lane
or beat cycles by total lane or beat capacity over the full loop window
(per-cycle capacity times loop cycles). Include inter-group serialization
and final drain stalls in the window.

Widen the integer datapath and pipeline admission for auxiliary integer and
cryptographic operations that wait for an idle engine. Once RVY is integrated,
serve vector hits from the local L1D with continuous sector delivery and the
same ownership and invalidation checks as other coherent requests.
Narrow LMUL-wide dependency reservations to the referenced register for
single-register mask and selector operands. Include the `vcompress.vm`
selector, `vs1` and `vs2` of mask-logical instructions, `vs2` of `viota.m`
and `vmsbf.m`, and `vs1` of `OP-VE`.

### CPU-integrated AI ISA

1. **Saturate the existing RVV execution and memory path.** Finish the RVV
   pipeline improvements to sustain high lane utilization. Vector memory work
   on prefetch, sector coalescing, full-line vector stores and coherent L1D
   hits follows once RVY is integrated. Alongside `vec_perf_bench`, profile
   `llama.cpp`/`ggml` with `stories15m` and one worker on physical hardware
   running Linux. Measure compute utilization, DDR traffic and sustained
   DDR bandwidth to distinguish compute limits from bandwidth limits.
   Compare baseline and updated token generation rates in tokens/s for
   each supported quantization format, including `Q4_0`, packed Q4 and
   `Q8_0`. Keep hardware, model, prompt and generation settings fixed within
   each comparison.
2. **Use targeted integer and mixed-precision instructions.** With the default
   `FROST_VECTOR_DOT4=1`, vector builds execute the draft `Zvdot4a8i` packed
   4×8-bit integer dot products, with 32-bit accumulation, in the integer
   vector lanes. Use the profile to measure their effect on `Q4` and `Q8`
   matrix-vector inference. Use the default BF16 widening fused
   multiply-add (`Zvfbfwma`) in the FP vector lanes for mixed-precision
   kernels. Route all operands and results through the CPU's coherent vector
   load/store path.
   [RISC-V integer dot-product proposal](https://github.com/riscv/riscv-isa-manual/pull/2576)
3. **Balance single-core vector width against multi-hart scaling.** Use
   measured sustained DDR bandwidth to compare a wider single-core vector
   engine with the throughput gained from a second hart before prioritizing
   a second hart for AI workloads. VCU118 can use 512-bit registers.
   Evaluate wider execution paths at that width and the [IME](#isa-alignment)
   tile loads, stores and multiply-accumulates. The optional Zvvm `vtype`
   state accepts VLEN 128 and 256 today. Develop the tile loads and stores on
   the existing vector load/store path. That work can proceed before RVY
   integration if the path stays unchanged. Wait until RVY is integrated to
   evaluate wider memory transfers in hardware. Keep tiles in the architectural
   vector register file and reuse the vector multipliers and memory path.
   Compare inference throughput per unit area to balance scalar,
   vector/matrix and memory resources.

## Memory system

The [performance model](perf-modeling/README.md#read-credits-and-memory-channels)
finds large inference loads limited by the vector unit's six sector IDs and two
command slots and by the L2 home's eight fill slots and lookup rate; which limit
matters most depends on read latency. While the home has eight fill slots, more
than eight DDR reads in flight change nothing. For later memory-path work it
sizes the read window of a unit that can offer a read every clock at 21 reads
for one channel and 43–44 for two, at 16 bytes per core clock per channel and an
assumed 80-clock read latency; the counts grow with latency. Wait until RVY is
integrated before making any hardware changes for a second channel. If the
channel is added, verify the sizing on the memory system that will use it.

Alongside [Linux hit-path and streaming-load work](#linux-performance), fill
or install both 32-byte sectors of a 64-byte line at once on the private path.
Recover kernel throughput on the following workloads.

- Recover the slower `ddr_bench` copy and write kernels at low DDR latency,
  and the slower L2-resident `store_fill_bench` `memcpy`, without undoing the
  fix that ends a stream prefetch's decision on a same-cycle store push.
- Check 48-byte partial-line store fills against the original cold and
  L2-resident baselines across DDR latencies. Recover the remaining aliased
  and plain stream, copy and stride read losses while keeping `memcpy`
  throughput.
- Recover the slower `ddr_bench` sequential reads and the slower scalar
  reference kernels in `vec_perf_bench` at each vector length that the recent
  cache, fetch and integer-issue changes left.
- Recover the slower `ddr_bench` copy and write kernels at some DDR latencies
  and the slower `store_fill_bench` points left by keeping load misses ahead of
  look-ahead beside borrowed stores and by the head store's write-back credit
  wait, while preserving FFT and partial-line store throughput. Recover the
  remaining scalar integer stride losses in `vec_perf_bench` at VLEN 512.

Associativity changes remain an option for workloads that collide after
hashing.

## Verification

Extend the proofs and reach the uncovered schedules below.

Measure the extra coverage from control-signal toggles across whole-SoC
workloads using the [coverage report](tests/README.md#coverage) before
extending CI use.

- Budget a dedicated `l2_capacity_chase` simulation with a 4 MiB L2 and
  1, 3, 4 and 5 MiB working sets. Use the full cycle allowance of the
  standalone workload.
- Add a long-run lane for `amo_irq_torture`, `amo_irq_torture_jitter` and
  `tick_torture` at their full iteration counts. Measure each workload
  and size its watchdog accordingly.
- Exercise live packet transfer with `frost_nettest` using a second port
  or compatible hardware loopback.
- Run the vector-absent and vector-present modes of `frost_isa_probe` on
  scalar and vector targets with matching kernel support. Check the
  reported ISA and vector length against the target.
- Run the memory-error debugfs selftest on hardware with changing counters
  and verify their values by explicit readback.
- Exercise `crypto_selftest.py` against a live RISC-V guest on supported
  kernels. Check module loading, `/proc/crypto` and the guest kernel log.
- Add synchronized interrupt events at architectural instruction boundaries
  to the Sail differential protocol. Replay the instruction interrupted
  before execution.
- Scope Verilator `UNOPTFLAT` waivers in each build to reviewed packed-signal
  dependencies and have lint reject new combinational loops.
- Run directed Vivado simulations of the XPM branches of `sdp_ram_byte_en`
  and `sdp_packed_tag_uram` on a host with the XPM simulation libraries.

Extend the unbounded `coherence_l1d_home` and `coherence_l1d_link`
compositions to discharge the CPU-side contracts and cover four-way
replacement and 32-byte home lines.

The earlier 32-byte home-line snapshot induction failure at `p_snap_op_wb_2`
was a reset-reachable bug in `coherence_l1d` (`look_snapshot_valid_q` and
`look_valid_q` were not invalidated on `store_twin_alloc`, letting look-ahead
select a `cbo.zero` twin using stale conflict bits behind a live write-back).
It is fixed for 32-byte home lines while leaving 64-byte builds unchanged,
covered by the `cbo_zero_twin_waits_for_live_writeback` regression in
`verif/cocotb_tests/cache/test_coherence_cbo_zero.py`, and closed by the
32-byte unbounded induction chain (`owned_prove_32`, `match_prove_32`,
`snapshot_prove_32`, `prove_32`) in `formal/coherence_l1d_grant_line.sby` (the
same eight-endpoint, one-way standalone geometry with eight store records,
without four-way replacement, delayed links or home composition).

Extend the `coherent_hart_cache` and `coherence_store_home` proofs to cover
arbitrary concurrent stores, byte masks and stalls under explicit progress
assumptions. Include page-table walk-cache effects in the coherent-hart proof.

Close the remaining unbounded eight-endpoint L1D control checks. Prove that
prefetch acquires only within its window, that failure and fill handling
preserve live, unanswered read ownership where required, and that endpoint
0 completes only after any required installation.

`data_mem_request_router` has depth-16 BMC and cover tasks
(`bmc_var_uncached` and `cover_var_uncached`) for `VARIABLE_UNCACHED=1`.

Run the full-block `tomasulo_wrapper` checks with the shipped combination of
`SPLIT_RS_DISPATCH`, `ROB_SHARED_LINK_BANK`, `REGISTERED_SECTOR_MATCH`,
`MEM_RESPONSE_ERRORS`, `CACHE_NORMAL_MEMORY`, `CMO_HOME`, `VECTOR`,
`L0_CACHE_DEPTH`, `LQ_PROBE_LAUNCH`, `L0_STORE_DEFER`, `STORE_WBUF` and
`PERF_COUNTERS`. Extend the safety checks far enough to exercise the four
early-load-wakeup implications. Prove that the ROB and `cpu_ooo` enforce the
store queue's precise uncached store issue contract.

Open: restore the four-record store-boundary partitions
(`coherence_store_boundary:bmc_four_control`, `bmc_four_value_0_w0` through
`bmc_four_value_0_w3`, `bmc_four_value_1`, `bmc_four_value_2_w0` through
`bmc_four_value_2_w3`, and `bmc_four_value_3`,
currently at depth 114 with the L1D hit path) to depth 120, and further
shorten `bmc_intervening_other_value`. Restoring depth 120 needs additional
lemmas, smaller check cones, or model refinement to keep every partition
under 15,840 s.

Open: two directed L1D schedules in the standalone harness for full-line
paths that the bounded control checks do not reach. One forms a full pair
behind an older pending head from eight scalar writes, grants it on a
borrowed load endpoint, and retires the head and the pair, covering the data
twin's `TwinOp` and the endpoint's Done. In `coherence_grant_history`, check
the data twin's safety properties on the borrowed full-pair history through
completion, including retention of the acquisition endpoint through
`TwinOp` and withholding Done until installation. The other installs a
Modified upper sector through ordinary requests, then forms a different full
pair in the same set, covering the twin's victim freeze and checking a
watched byte through installation and write-back. No free-input trace of
40 cycles or fewer reaches the first, and a store-only search found none
for the second.

Preserve free starting values for registers without a reset, including AMO
operands and SC table registers, in `coherence_l1d.sby`,
`coherence_store_boundary.sby` and the original unbounded pair of
`coherent_hart_cache.sby`. Use `-keepdc` for the other plain `opt` and
`memory_map` passes tracked in `DONT_CARE_OPEN`, and check that later passes
preserve the free state. Re-measure solver costs and fit each job within
its CI limits. See the
[formal script rules](formal/README.md#adding-a-new-formal-target).

Resolve the zero starts in `rs_payload_twin.sby`, the purge in `immu_bare.sby`,
store-home peephole optimization, and the ABC and mux passes in the compact
store-home, home and link composition, and SC/write-back covers. Check the
load-queue capture ABC pass after cutting its flops, the result-valid ABC
mapping, the AXI bridge assertion mapping, and the L1D conflict proofs'
optimization and SAT after cutting their flops.

Every RTL block that instantiates Xilinx primitives under
`FROST_XILINX_PRIMS` now has a registered
[comparison](formal/README.md#primitive-twins). Keep the registry in
`tests/test_prim_twins.py` current when adding a primitive block.

## ASIC-ready RTL

1. Reset. Finish auditing ASIC state that relies on declared initial values.
   Give each such register a reset or document why its starting value is
   irrelevant. Check that the multi-seed register and RAM startup tests
   cover the audited state, including two-state fields with explicit
   initializers.
2. Memory wrappers. Provide full-depth flip-flop or latch implementations
   for arrays with asynchronous reads, such as the backing BTB tags. The
   ASIC top uses data-only instruction memory with PC metadata disabled. See
   the [SRAM-instance list](asic/README.md#instances-built-from-sram-macros).
3. Remaining memories in the [ASIC flow](asic/README.md). Replace the
   remaining single-row mocks with full memories, including TAGE and ITTAGE
   tables and history copies, the backing BTB payload and update RAMs, ROB
   and integer reservation station banks, and
   the MAC's registered packet-length memory. Supply the macro layouts for
   GDS and move to a manufacturable foundry flow.
4. Clock domains. The JTAG debug transport crosses between `jtag_tck` and
   the CPU clock (`cpu_clk` in split mode, `core_clk` in common mode).
   The [ASIC flow](asic/README.md#timing-constraints) bounds JTAG toggles
   and held DMI payloads at `0.8` of the faster clock period in both CPU
   clock modes. Matching the X3's separate `1.5` allowance for held
   payloads would require distinguishing them from the toggles.

## Single-core performance

The near-term work includes
[single-hart performance](#single-hart-performance-closure-and-profiles).
Items that restructure the caches, MMU or load-store path wait for RVY
integration. Qualify CoreMark changes with runs of at least ten seconds and
passing CRCs for both official seed sets. Record the compiler flags, the
`sw.bin` hash, and memory and cache settings as described in the
[CoreMark README](sw/apps/coremark/README.md).

1. Branch prediction. Reduce the remaining mispredictions. A full flush
   without a live ROB head restores the retired return stack and clears
   speculative push/pop replay. Check predictions after interrupt and fence
   flushes, including an interrupt coinciding with a commit-time jump miss.
2. Lower pointer-chasing latency. Take a cycle out of load-to-use latency,
   then evaluate associativity where conflict counters show collisions in
   the hashed, direct-mapped L0 (512 entries with Normal caching and a 128-entry
   default otherwise). Measure dropped fills when a deferred store update
   takes the write port, and evaluate dependent-load prefetching. The Normal
   L0 resolves the store tag at drain launch and accounts for competing
   writes and invalidations before the next cycle's RAM write. A displaced
   fill can leave that doubleword missing while other sector entries remain
   valid. Evaluate an earlier lookup from the store queue's next drain
   address if the current lookup limits the clock.
3. Back-to-back integer issue. `INT_RS` port 1 issues ALU operations woken
   from both stage-2 ALU results by default (`B2B_PORT1=INT_B2B_WAKEUP`).
   Evaluate earlier wakeup for integer ALU results consumed by FP_RS, which
   already uses the registered CDB, eligible staged loads and early pipelined
   FP tags. The guard closes early integer ALU wakeup when FP work or pending
   results overlap two or more resident MEM_RS entries while MEM_RS holds an
   FP store (`MemRsFpStoreScope=1'b1`). It reopens after 16 consecutive cycles
   without overlap (`MemRsFpCooldownShort=1'b0`) and uses a separate enable
   from early load wakeup. Preserve memory issue order around FP stores while
   removing that guard.
   Recover the scalar strided, one-word copy and half-precision dot-product
   loops affected by the guard.
4. Fewer front-end bubbles. The 16-halfword parcel queue can pair instructions
   across two-word fetch windows when the parcels and slot controls allow.
   Sequential fetch can step four bytes at the end of a line to realign
   after the protected entry line. Compare a tagged predecode cache with a stream
   buffer. Reduce PD correction costs and investigate remaining bubbles on
   spanning instructions and stalled fetches. Preserve behavior with
   variable-latency memory.
5. Cheaper 32-bit operations on RV64. Use instruction traces to evaluate
   fusion or elimination at rename. Any such transformation must keep precise
   exceptions, retirement counts, and debug single-step behavior, and be
   formally verified.
6. Queue capacity where counters show pressure. Revisit larger INT RS, ROB
   and load-queue sizes or a second memory port where those resources limit
   workloads. Consider a third lane after RVY integration, and only if
   front-end and memory work leave issue width as the limit.
7. Dispatch at a nearly full reorder buffer. When a two-instruction bundle is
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

Reduce the costs of stores, address translation, branch prediction, and
arithmetic in Linux workloads.

1. Stores. Taking ownership of a single 32-byte sector without fetching its
   64-byte home line would need per-sector L2 validity tracking. Revisit
   store-miss overlap only if workloads spend a large share of their time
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
4. Branch prediction. Evaluate steering fetch from a backing-BTB hit before
   PD. Measure the redirect cycles saved and keep the fetch loop within the
   target clock. Traces of dynamically linked Linux programs show repeated
   indirect jumps outside the fast BTB's 4 GiB region, including calls into
   shared libraries. ITTAGE now predicts the full Sv39 target in PD.
   Evaluate predicting these targets in the first-cycle BTB to save the
   redirect bubbles without lengthening the fetch PC path.
5. Floating point. Use workload traces to guide the next scalar
   floating-point changes.
6. Integer multiply and divide. Use instruction traces to evaluate lower
   latency for dependent operations.
7. Load queue depth. Explain the CoreMark slowdown with a deeper memory
   reservation station before revisiting it. Increase station or load queue
   depth where workload counters show capacity pressure.
8. Streaming loads. Increase the number of cached loads in flight or share
   read slots among loads to a sector, so a stream can cover more sectors.
   Extend returning-data service to eligible home fill waiters and to
   instruction, page-table and DMA requests that repeat the lookup after
   installation. Reduce the waits between L1D endpoint acquisition, request
   launch and the home lookup.
9. L1D read hits. Try issuing to the hit port directly from the L1D input
   if the core-to-array path fits the target clock. Extend safe retries to
   more bank refusals while preserving controller read merges. Today a new
   load replaces a retained offer, and an LR or AMO clears it. Narrow probe
   blocking to the matching sector and start misses from the hit path's tag
   result where the controller would otherwise repeat that lookup.
10. Compressed code. Try staged target-buffer lookahead for an unpaired
    16-bit instruction at the start of a fetch word and measure loop and
    jump alignment (`-falign-loops`, `-falign-jumps`) for self-built software.
    Measure across link orders before enabling compressed instructions by
    default in CoreMark.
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
    and debug single-step behavior. Evaluate L0 associativity on working
    sets that fit in the cache alongside the
    [pointer-chasing work](#single-core-performance).

## Core area

If a second hart is added, it adds a second core (matching the first or
smaller) and its own L0 and L1 caches while sharing the L2, DDR controller,
NIC and DMA engine. Measure and reduce the remaining area in fetch and its
predictors, the integer reservation station, the ROB and both ALUs.

Reduce DMA byte-mask logic by comparing line address prefixes once and
decoding the first and last byte offsets within the line. Preserve the
exclusive end including its carry, the address and overflow checks, byte
strobes, burst behavior and backpressure. Keep the NIC and DMA functionality.

## X3 closure at the target clock

Keep the [X3 CPU clock](boards/x3/x3_frost.sv) at `CPU_CLK_DIV=1`. Compare
changes on matched builds and preserve the issue, forwarding, commit and
fetch cycles. Check setup, hold, pulse width and constraint coverage on the
implemented design.

Start with the independent grant, credit and control paths.

1. Separate endpoint-zero and nonzero L1D grant choices through bypass,
   response selection and service state. Compute read, array and next-state
   choices in parallel and preserve grant priority and response ordering.
2. Shorten the store write buffer's drain-to-L1D-credit path. Form the
   ordinary store push enable alongside the byte mask and compute separate
   credits for push and no push from registered occupancy. Select the credit
   with the push enable and update pending dwords locally at acceptance.
   Preserve merge claims, twin allocation, zero stores and atomic exclusion.
3. The vector issue queue predecodes source masks at insertion. FP contexts
   compute separate conflicts for the current, arriving and next queued head
   before head selection. Check the remaining paths into vector issue.
4. Form home victim protection per engine and way, then use the late veto
   only to select the matching Put entry's state and lookup action.
5. After the store-credit change, remeasure the drain paths. Where they
   still limit the clock, split the buffer's payload capture from its
   acceptance bookkeeping and form drain and SQ invalidation matches in
   parallel before load lookup, issue and wakeup.

Work through the remaining margin changes in this order.

1. Decode each fill's write-back owner before the home probe reply and match
   the reply address in parallel with its identity, ahead of sector selection.
2. Select per-slot invalidation verdicts for cached returns and keep fill
   permission and kill local to each L0 bank. Precompute the deferred store
   verdicts for simultaneous fill and no fill.
3. Form cached and fast return metadata and L0 valid-bit updates in parallel
   before selecting with uncached response ownership.
4. Precompute local-bus write completion by burst and capture returned
   words by lane. Zero unwritten lanes when assembling the response.
5. Carry each dispatch slot's resource demand through its existing queue
   register. Precompute ROB and rename destinations and use local copies
   of the same bundle accept decision.
6. Group atomic entry causes on their existing capture edge and prepare
   trap, misaligned-assist and L1D choices before selecting by protection.
7. Group load-queue candidate matches ahead of store-queue checks and give
   address, hold, replacement and probe logic local final acceptance gates.

Recheck the remaining control paths as the design changes.

- Shorten the path from completion endpoint release to the L1D read-wait
  flags and the vector queue head's remaining paths into the engine and
  integer execution state machine.
- Apply the data MMU's partial-flush cancel at the final walk-request
  decision alongside the DTLB and S1 leaf-cache miss checks. Preserve
  cycle behavior and check the path into the second-level TLB.
- Register the ROB head conditions for trap and xRET requests and remove
  the live single-step term from commit-hold capture. If needed, add an
  entry cycle to trap and xRET while preserving ordinary retirement.
- Localize remaining rare-event fanout from single-step, `fence.i`, LR,
  probe, fatal stop and reset where their latency permits. Apply reset at
  the flops.
- If the deferred L0 store comparison still limits the clock, try using
  the SQ's next drain address to compute the tag hit a cycle earlier.
  Preserve the write edge and correct for intervening fills, writes and
  invalidations.
- Recheck the UART status readback and the walker's MMIO classification
  on the integrated build.
- Enable `MEMORY_LINK_STAGES=1` in the X3 top (`boards/x3/x3_frost.sv`) and
  extend `fpga/build/build.py`'s currently VCU118-only `--memory-link-stages`
  switch only if needed to meet the target clock. Check the L2 hit and miss
  cost and repeat the linked protocol and performance checks.

## Second hart

Work on a second hart starts only after RVY integration has landed and the
single-hart checkpoint—with performance work, cleanup, CI and closure at the
target clock—is complete. It also waits for single-hart profile qualification,
vector memory work and hardware misaligned-access qualification. Before
changing RTL for any second-hart design, rerun the vector comparisons,
reconcile the exception list, and freeze the requester's line-client IDs,
masks, errors and backpressure contract. Keep the single-hart build
cycle-identical through bring-up.

Both whether to add a second hart and which form it takes remain open at that
checkpoint: two matching harts under one shared kernel (SMP), a separate kernel
on each hart, two unequal harts (for example, only one with the
vector and matrix units, with one running Linux and the other a single
dedicated program), or staying with one hart. That choice depends on the
workloads and the isolation they need, which memory the harts must share,
single-hart latency and throughput measurements, and whether the design fits
and meets the target clock.

### SMP

The plan below describes the SMP option on the X3.

Use one shared L2 and DDR interface at the
[CPU boundary](hw/rtl/cpu_top/README.md). Put shared data, atomics, stacks,
page tables and mailboxes in coherent DDR, and enforce one-hart ownership
of writable BRAM. Plan for four harts by widening source, hart and transaction
identities and resizing endpoint tables beyond the two-hart configuration.
Include three-hart routing checks to catch assumptions about a unique peer.

1. Keep the [protocol model](verif/smp/model/README.md) ahead of the RTL.
   It explores independently scheduled request, probe, reply, write-back,
   grant, completion and release channels with finite queues, and checks
   ownership, the newest bytes, invalidation before conflicting grants,
   write-back accounting and progress under stated fairness assumptions. The
   RTL has to provide the service that the model assumes, and its proofs have
   to show it.
2. Carry hart identity through requests, reply routing, home completion
   slots, line clients, `mhartid` and private CSRs. Check identity reuse,
   same-number transactions from different harts and independent,
   fair request and completion arbitration.
3. Make the home probe every required L1D for hits, fills, atomics and
   maintenance, including cold writes and both halves of full-line operations.
   Accept each hart's probe replies independently and give write-back
   acknowledgements independent return capacity, including with opposing
   probe orders and full queues. Merge dirty data into the home before
   granting permission. Carry peer invalidation through L0,
   pending fills and returned loads until retirement, including replay and
   LR/SC reservation loss.
4. Verify two real L1Ds against the shared home in a cluster bench and bounded
   proofs before duplicating the CPUs. Cover crossing reads, upgrades and
   write-backs, cross-hart atomics, DMA and delayed replies with saturated
   queues. Check returned bytes and drain through release, and compose the
   checks with the CPU's observation and invalidation logic.
5. Integrate two CPUs with per-hart timer compares and software interrupts,
   APLIC and IMSIC routing, debug selection and secondary bare-metal start.
   Keep probe and completion service available when a hart is parked or
   halted. Check reset, private state and uncached response routing.
6. Run two-hart bare-metal and debug tests and check RVWMO litmus outcomes
   against a pinned model. Exercise cross-hart ordering, LR/SC and AMOs,
   remote instruction and translation fences, DMA and simultaneous vector
   and misaligned accesses. Run the peer-atomic cases with two independently
   retiring harts and their L1Ds on one coherent home. Track peer ownership
   probes, reservation invalidations and each hart's completions.

   - Exercise word and doubleword acquire, release and RCsc ordering. In
     release/acquire message passing, require the published data when the
     reader sees the flag. Forbid both reads seeing zero in the store-buffering
     tests, using release AMOs followed by acquire AMOs in one test and stores
     and loads around `aqrl` AMOs in the other. Exercise both word lanes and
     cold and resident lines.
   - Require SC failure without a write after any peer store in the
     reservation set, even when the peer restores the byte. Confirm both
     stores install between LR retirement and SC selection. Test the reserved
     address and the last byte of the set, with the first byte outside the set
     as a control. Verify unrelated bytes by coherent readback.
   - Require a constrained LR/SC loop to succeed while its peer reads with
     ordinary loads or LR alone. Race two constrained increment loops and
     require at least one success. Match installed increments to retired
     successes and require distinct original values for successful SCs.

7. Build and validate the two-hart X3 at the fixed target clock. Compare
   direct and registered memory links, including their effect on latency.
   Exercise cold and warm reset, debug, DMA, the NIC and recovery on the image
   used for the performance measurements.
8. Start the secondary through OpenSBI and test start, stop and restart.
   Generate the device tree for both harts and boot Linux SMP through Debian
   with concurrent work and interrupts on both CPUs.
9. Measure reader latency, DMA throughput and queue pressure in the
   always-probe design, then tune home capacity and arbitration. Prototype
   filtering if exposed read-probe stalls suggest at least 5% of elapsed
   cycles are recoverable. Use a conservative per-hart
   indication that an L2 sector may be Modified. Skip a peer probe on a
   resident `GetS` or LR only on a proved negative covering pending grants,
   replacements and write-back. Keep normal probes for uncertain state and
   retain all write-side invalidations. Require a repeatable end-to-end gain
   of at least 3% on two relevant workloads over the tuned reference at the
   target clock. Defer exact tag mirrors, earlier grants and direct L1D
   transfers until measurements justify their separate ownership and
   recovery work.

Report single-hart cost and multi-hart scaling separately. Qualify the
chosen image with at least eight hours of sustained two-hart Debian load,
including vector, memory, network and DMA traffic and repeated recovery
exercises.

## Possible future work

- Inspect a hart after a fatal memory-error stop. The stop holds commit and
  the front end, and the debug module reports the hart as unavailable, so a
  debugger can neither halt it nor read its registers. Inspection needs the
  debug path exempt from the commit hold, the front-end stall and the
  blocking of memory requests, while the program under debug stays stopped.
- Provide instruction BRAM readback through the JTAG programming port.
  Replace the loader's probe that distinguishes targets by their zero or
  echo responses before enabling reads.
- Synchronize the PHY management reset into the MDIO sequencer clock domain.
- Check the VCU118 QSFP1 `MODPRSL` direction through the level shifter.
  Once verified as an FPGA input, invert and synchronize it to drive
  `PHY_STATUS.MODULE_PRESENT`.
- Extend the network receive test beyond the default ring size so it checks descriptor wrap.
- The second DDR4 interface on the VCU118 could have its own memory
  controller.
- Bound the debug transport's cancel handshake crossings on the VCU118, to
  match `boards/x3/constr/cpu_clock_boundary.tcl`.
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
- Routing the ASIC flow in CI again, through a hierarchical flow: large
  blocks hardened separately and placed as macros.
- A redesign three or four instructions wide, after RVY integration, sized
  first with a performance model
- The hypervisor (H) extension
- Complete scalar Zkn and Zks with Zknh, Zkne, Zknd, Zksh and Zksed.
