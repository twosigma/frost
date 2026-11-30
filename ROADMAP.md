# FROST Roadmap

[Prof. John Goodacre](https://github.com/goodacre-manchester) is helping to
set the direction of this roadmap. The sections are in priority order.

## RVA23 profile and the vector extension

FROST is working toward the RVA23 profile without the hypervisor extension:
the RVA23U64 user profile and every RVA23S64 supervisor extension except H.
The mandatory scalar and supervisor extensions are implemented in hardware,
and the supplied Linux image exposes the `Supm` tagged-address ABI. Two
larger pieces come before the second hart:

- A vector unit. The profile requires V with Zvfhmin, Zvbb and Zvkt. The optional
  cryptography extensions include Zvbc and Zvkng. The vector length
  is a build parameter from 128 to 512 bits; 512 bits is one L2 line. Vector
  loads and stores go through the coherent memory system, so they are
  ordered with the scalar load and store queues and the caches, and they
  take precise faults. The unit is a build option, and a configuration
  without it is unchanged. The vector state (`mstatus.VS` and the vector
  CSRs) is in place behind the `VECTOR` build parameter, and so are the
  unit's datapath blocks with their unit benches. The core executes
  `vsetvli`, `vsetivli` and `vsetvl`, the vector integer arithmetic, logical,
  fixed-point, multiply/divide, mask, reduction, permutation and Zvbb instructions,
  the vector floating-point instructions at SEW 16, 32 and 64 (Zvfh, and with it
  the Zvfhmin conversions), `vmv.x.s`, `vcpop.m`, `vfirst.m` and `vfmv.f.s`, and
  every vector load and store form. Guided by John Goodacre's vector
  performance study, the vector engine pipelines single-width ALU operations at
  one register group per cycle (skipping groups beyond `vl` and overlapping
  register-independent arithmetic with active `vec_vmu` transfers), streams
  integer multiply/MAC through a shared 64-bit multiply lane in pipelined
  64-bit beats (skipping groups and upper beats beyond `vl`) with pipelined
  integer reductions, and runs `vmv.x.s`, `vfmv.f.s`, `vcpop.m` and `vfirst.m`
  off the ROB head once older writes to their source registers drain. The X3
  build includes the unit. It also
  executes vector carry-less multiply, AES rounds and key schedules, SHA-256
  and SHA-512 compression and message schedules, and GHASH. The X3 sets
  `misa.V` with `VECTOR_ADVERTISE=1` and `VLEN=256`. Its device tree advertises
  V, Zvbb, Zvbc, Zve32f, Zve32x, Zve64d, Zve64f, Zve64x, Zvfh, Zvfhmin, Zvkb,
  Zvkg, Zvkn, Zvknc, Zvkned, Zvkng, Zvknha, Zvknhb, Zvkt, Zvl32b, Zvl64b,
  Zvl128b and Zvl256b. Strided, indexed, segment, fault-only-first, and
  uncached loads and stores run one element at a time and take pending
  interrupts and debug halts between elements (or between segments for segment
  forms), with `vstart` naming the next element and execution resuming from
  `vstart` after `mret`, `sret` or `dret`. Vector loads and stores reach every
  region a scalar load or store of the same width and kind can (cached DDR,
  low BRAM, the device windows, and Svpbmt NC/IO pages), with scalar PMA, Sv39
  permission, and alignment rules. In the bare-metal DDR layout, a program
  built with the vector extension keeps its stack in cached DDR for cached
  throughput and hardware misaligned stack accesses; in the BRAM layout, its
  static data and stack are in low BRAM, where aligned vector accesses
  execute.
- Misaligned loads and stores in hardware. The CPU's misaligned-access
  engine performs plain misaligned loads and stores to cached DDR by default
  on the X3 and VCU118 and in simulation (`MISALIGNED_HW`), including
  TestRIG builds. Misaligned accesses to low BRAM raise the
  address-misaligned exception. The RVFI-DII recorder reports the engine's
  retirements, writes, and second-part faults against Sail.

The table below lists the mandatory extensions of RVA23U64 and RVA23S64
(excluding Sha, the hypervisor profile extension) and the RVA23 optional
extensions implemented on `main` or planned with the vector unit:

| Extension | Status | Where it is tested |
| --- | --- | --- |
| RV64I | Implemented | `riscv-arch-test` (`I`), `riscv-tests` (`rv64ui`), `riscv-torture`, TestRIG, `reorder_buffer.sby` |
| M | Implemented | `riscv-arch-test` (`M`), `riscv-tests` (`rv64um`), TestRIG, `divider.sby`, `int_muldiv_shim.sby` |
| A | Implemented | `riscv-arch-test` (`A`), `riscv-tests` (`rv64ua`), `rv64_amo_test`, `ddr_atomic_test`, TestRIG (`--atomics`), `load_queue_amo_compute.sby`, `coherence_l1d.sby` |
| F | Implemented | `riscv-arch-test` (`F`), `riscv-tests` (`rv64uf`), `fpu_test`, `fp_dyn_rm_test`, TestRIG, `fp_engine_twin.sby`, `fp_shim.sby` |
| D | Implemented | `riscv-arch-test` (`D`), `riscv-tests` (`rv64ud`), `fpu_test`, `fpu_assembly_test`, TestRIG, `fp_engine_twin.sby`, `fp_shim.sby` |
| C | Implemented | `riscv-arch-test` (`C`, `D_Zcd`), `riscv-tests` (`rv64uc`), `c_ext_test`, `cf_ext_test`, TestRIG, `rvc_predecode.sby`, `fetch_parcel_queue.sby` |
| B | Implemented | `riscv-arch-test` (`B`), `riscv-tests` (`rv64uzba`, `rv64uzbb`, `rv64uzbs`), `isa_test`, TestRIG, `alu_shift_hint.sby` |
| Zicsr | Implemented | `riscv-tests` (`rv64mi`, `rv64si`), `csr_test`, `csr_rmw_test`, TestRIG, `csr_file.sby` |
| Zicntr | Implemented | `csr_test`, `instret_test`, `zihpm_test`, TestRIG (`instret_nops.S`), `csr_file.sby` |
| Zihpm | Implemented | `zihpm_test`, `sscofpmf_test`, `csr_test`, TestRIG (`hpm_counters.S`, `--sscofpmf`), `csr_sscofpmf.sby` |
| Ziccif | Implemented | `ifread_test`, `ddr_exec_test`, `smc_fencei_test`, `coherent_hart_cache.sby`, `immu_twin.sby` |
| Ziccrse | Implemented | `rv64_amo_test`, `ddr_atomic_test`, TestRIG (`--atomics`), `coherence_l1d.sby`, `coherence_home.sby` |
| Ziccamoa | Implemented | `riscv-arch-test` (`A`), `riscv-tests` (`rv64ua`), `rv64_amo_test`, TestRIG (`--atomics`), `load_queue_amo_compute.sby`, `coherence_l1d.sby` |
| Zicclsm | Implemented in hardware by default on the X3 and VCU118 and in simulation, including TestRIG | `misaligned_test`, `riscv-tests` (`ma_data`), `test_ma_engine.py`, TestRIG (`--misaligned`), `ma_engine.sby`, `ma_pkg.sby` |
| Za64rs | Implemented | Verified by construction (32-byte sector and 64-byte line reservations); LR/SC functional tests in `rv64_amo_test`, `ddr_atomic_test`, `coherence_l1d.sby`, `coherence_home.sby` |
| Zihintpause | Implemented | `riscv-arch-test` (`hints`), `pause_test`, TestRIG |
| Zic64b | Implemented | `cbo_zero_test`, `cbo_mgmt_test`, `riscv-arch-test` (`CMO`), TestRIG (`Zicboz`, `Zicbom`), `store_queue.sby` |
| Zicbom | Implemented | `cbo_mgmt_test`, TestRIG (`zicbom_ops.S`), `csr_file.sby`, `reorder_buffer.sby` |
| Zicbop | Implemented | `zicbop_test`, TestRIG |
| Zicboz | Implemented | `cbo_zero_test`, `cbo_zero_pages`, `riscv-arch-test` (`CMO`), `riscv-tests` (`rv64mzicbo`), TestRIG, `test_coherence_cbo_zero.py`, `store_queue.sby` |
| Zfhmin | Implemented | `riscv-arch-test` (`Zfh` loads, stores, moves and conversions), `fs_off_test`, `fp_dyn_rm_test`, `test_ma_engine.py`, TestRIG (`--fp-ext`), `fp_launch_squash.sby`, `ma_pkg.sby` |
| Zkt | Implemented | Verified by reading (fixed-latency ALU, 6-stage/3-stage multiplier, and 3-cycle carry-less multiplier; division is excluded by Zkt); functional tests in `verif/testrig/crypto.py` (`Zbkb`, `Zbkc`), `cl_multiplier.sby`, `int_muldiv_shim.sby` |
| V | Implemented with `VECTOR=1`; advertised by the X3 with `VLEN=256` | `vec_state_test`, `vec_vsetvl_test`, `vec_arith_test`, `vec_integer_test`, `vec_fp_test`, `vec_mem_test`, `vec_stride_test`, `vec_index_test`, `vec_segment_test`, `vec_ff_test`, `vec_uncached_test`, `vec_uncached_grant_test`, `vec_vstart_irq_test`, `vec_debug_partial`, `vec_vstart_reload_test`, `vec_operand_widths`, `test_vec_integer_exec.py`, `test_vector_legality_reference.py`, `test_vector_integer_corners.py`, `test_riscv_vector_tests.py` ([original shared-process FP runs](tests/README.md#test_riscv_vector_testspy) at three vector lengths), `test_vec_*.py`, `vec_hold_rows.sby`, `vec_lmul_legality_equiv.sby`, `vec_vtype_tracker.sby`, `vec_vmt.sby`, `vec_head_mmu.sby` |
| Zvfhmin | Implemented with `VECTOR=1` (`vfwcvt.f.f.v` and `vfncvt.f.f.w` at SEW 16); advertised by the X3 | `vec_fp_test`, `test_vec_fcvt.py`, `test_vec_fp_exec.py`, `test_riscv_vector_tests.py` ([original shared-process FP runs](tests/README.md#test_riscv_vector_testspy), one program per form at three vector lengths) |
| Zvbb | Implemented with `VECTOR=1` (including `vwsll`); advertised by the X3 | `test_vec_int_lane.py`, `test_vec_engine.py`, `test_vec_integer_exec.py` |
| Zvkt | Implemented with `VECTOR=1` (data-independent execution latency for the listed vector instructions); advertised by the X3 | `test_vec_int_lane.py`, `test_vec_mul_lane.py`, `test_vec_engine.py`, `test_vec_integer_exec.py`, `test_vec_crypto_exec.py` |
| Zihintntl | Implemented (hints execute as no-ops) | `riscv-arch-test` (`hints`), `rvc_predecode.sby`, TestRIG (`--zcb`) |
| Zicond | Implemented | `riscv-arch-test` (`Zicond`), `isa_test`, TestRIG |
| Zimop | Implemented | `riscv-arch-test` (`Zimop`), `mops`, `test_id_stage.py`, TestRIG (`--zcb`), `instr_operand_classifier.sby` |
| Zcmop | Implemented | `mops`, `test_rvc_decompressor.py`, TestRIG (`--zcb`), `rvc_predecode.sby` |
| Zcb | Implemented | `riscv-arch-test` (`C`), `test_rvc_decompressor.py`, TestRIG (`--zcb`), `rvc_predecode.sby` |
| Zfa | Implemented | `riscv-arch-test` (`F_Zfa`, `D_Zfa`), `fs_off_test`, `fp_dyn_rm_test`, `vec_fp_test`, TestRIG (`--fp-ext`, `vector_fli_h.S`), `fp_launch_squash.sby`, `instr_operand_classifier.sby` |
| Zawrs | Implemented | `zawrs_test`, TestRIG, `reorder_buffer.sby` |
| Supm | Implemented through Ssnpm (`senvcfg.PMM`, PMLEN 7 and 16) and exposed by the pinned Debian 7.3 Linux kernel (`CONFIG_RISCV_ISA_SUPM`) through `prctl(PR_SET_TAGGED_ADDR_CTRL)` | `pm_test`, `frost_supm_probe`, TestRIG (`ssnpm_pmm.S`), `pointer_masking.sby`, `pm_mode_select.sby`, `coherent_store_pma_twin.sby` |
| Zifencei | Implemented | `riscv-arch-test` (`Zifencei`), `smc_fencei_test`, `ddr_smc_test`, TestRIG, `coherent_hart_cache.sby` |
| Ss1p13 | Implemented | `riscv-tests` (`rv64si`), `smode_test`, `umode_test`, `vm_test`, TestRIG, `csr_file.sby`, `trap_unit.sby` |
| Svbare | Implemented | `pa_width_test`, `pma_fault_test`, TestRIG, `immu_bare.sby`, `dmmu_twin.sby` |
| Sv39 | Implemented | `vm_test`, `asid_test`, `mmu_reach`, `riscv-tests` (`-v`), TestRIG, `ptw.sby`, `immu_memo.sby`, `dmmu_twin.sby`, `l2tlb.sby` |
| Svade | Implemented | `ad_fault_test`, `vm_test`, `riscv-tests` (`-v`), TestRIG, `ptw.sby`, `dmmu_twin.sby` |
| Ssccptr | Implemented | `vm_test`, `ptw_coherence_test`, `asid_test`, `coherent_cpu.sby`, `coherence_home.sby` |
| Sstvecd | Implemented | `smode_test`, `csr_test`, `csr_file.sby`, `trap_unit.sby` |
| Sstvala | Implemented | `sstvala_test`, `sstvala_fault_test`, `ad_fault_test`, `misaligned_test`, TestRIG (`sstvala_illegal.S`, `access_fault_tval.S`), `trap_unit.sby` |
| Sscounterenw | Implemented | `zihpm_test`, `sscofpmf_test`, `csr_test`, TestRIG (`scounteren`), `csr_file.sby` |
| Svpbmt | Implemented (NC/IO DDR mappings require an uncached alias; the VCU118's 2 GiB map has none, raises access faults on NC/IO DDR mappings and omits `svpbmt` from its device tree, with device mappings unaffected) | `svpbmt_test`, `svpbmt_test_2g`, `svpbmt_bus_error`, TestRIG (`svpbmt_pbmte.S`), `ptw.sby`, `dmmu_mmio.sby`, `tlb.sby`, `l2tlb.sby` |
| Svinval | Implemented | `svinval_test`, TestRIG, `instr_operand_classifier.sby` |
| Svnapot | Implemented (64 KiB ranges use ordinary 4 KiB TLB entries) | `svnapot_test`, TestRIG (`svnapot_leaf.S`), `ptw.sby`, `tlb.sby`, `l2tlb.sby` |
| Sstc | Implemented | `sstc_test`, `irq_take_latency`, TestRIG (`stimecmp`), `csr_file.sby` |
| Sscofpmf | Implemented | `sscofpmf_test`, TestRIG (`--sscofpmf`), `csr_sscofpmf.sby` |
| Ssnpm | Implemented (`senvcfg.PMM`, PMLEN 0, 7 and 16) for scalar accesses and for vector element addresses | `pm_test`, `debug_test`, `vec_stride_test`, `vec_index_test`, TestRIG (`ssnpm_pmm.S`), `pointer_masking.sby`, `pm_mode_select.sby`, `coherent_store_pma_twin.sby`, `csr_commit_cofactor.sby`, `vec_head_mmu.sby` |
| Ssu64xl | Implemented | `smode_test`, `umode_test`, TestRIG (`mstatus`, `sstatus`, `ssu64xl_uxl.S`), `csr_file.sby` |
| Zbc (optional) | Implemented | `riscv-arch-test` (`B`), `riscv-tests` (`rv64uzbc`), TestRIG, `cl_multiplier.sby` |
| Svvptc (optional) | Implemented | `vm_test`, `asid_test`, TestRIG, `ptw.sby`, `immu_memo.sby`, `dmmu_twin.sby` |
| Zvfh (optional) | Implemented with `VECTOR=1` (every vector floating-point instruction at SEW 16; optional in the profile); advertised by the X3 | `vec_fp_test`, `test_vec_fma.py`, `test_vec_fcvt.py`, `test_vec_fdivsqrt.py`, `test_vec_fp_misc.py`, `test_vec_fp_estimate.py`, `test_vec_fp_exec.py`, `test_riscv_vector_tests.py` ([original shared-process FP runs](tests/README.md#test_riscv_vector_testspy), one program per form at three vector lengths and 50 programs chosen by group) |
| Zvbc (optional) | Implemented with `VECTOR=1` (`vclmul` and `vclmulh`, vector and scalar forms at SEW 64); advertised by the X3 | `vec_crypto_exec_test`, `test_vec_clmul_lane.py`, `test_vec_crypto_exec.py` |
| Zvkng (optional) | Implemented with `VECTOR=1` (AES rounds and key schedules, SHA-256 and SHA-512, GHASH and GMUL, with Zvkb and Zvkt); advertised by the X3 | `vec_crypto_exec_test`, `test_vector_legality_reference.py`, `test_vec_crypto_exec.py`, `test_vec_aes_group.py`, `test_vec_sha2_group.py`, `test_vec_ghash_group.py` |

Supervisor and user modes decode no non-standard instructions or CSRs
(`Ssstrict`, optional, unadvertised). The other RVA23 optional extensions
(`Zvksg`, `Zabha`, `Zacas`, `Ziccamoc`, `Zama16b`, `Zfh`, `Zicfilp`,
`Zicfiss`, `Zfbfmin`, `Zvfbfmin`, `Zvfbfwma`, `Sv48`, `Sv57`, `Zkr`,
`Svadu`, `Sdtrig`, and `Sspm`) are not implemented.

Svpbmt: a platform with devices that have read side effects outside the physical device quadrant would need the page type to control request parking, committed-store draining and interrupt shielding.

Svpbmt: NC and IO mappings over DDR reach it through an alias region, which the VCU118's 2 GiB map lacks; the VCU118 device tree omits `svpbmt`. An internal uncached attribute that keeps the real address would remove the alias and that limitation; it is deferred.

Vector memory path: the vector unit's cached loads and stores bypass the L1D
and reach the L2 through the coherent DMA port. Every such request probes the
L1D, with no filter for lines the L1D cannot hold. The L2's stream prefetcher
does not train on these requests, and vector stores reach the L2 as 32-byte
halves, so a miss fetches the 64-byte line before merging. Planned work adds a
filter so coherent DMA requests skip the probe when the L1D cannot hold the
line, prefetch training on vector reads, full-line writes from vector stores,
and faster sector issue in `vec_vmu` beyond the concurrent-context and
request-queue work in John Goodacre's vector performance study.

## SMP

Two harts on the X3 first, sharing one L2, with RVWMO litmus tests and Debian
running on both. The coherence design is to scale to four harts, so nothing
in it may assume exactly two.
`cpu_top` holds one hart with its L0, L1D, L1I, and L2, and
its outgoing AXI4 master is not coherent, so two `cpu_top` instances on
shared memory do not form an SMP system. Its coherent ingress gives DMA and
the NIC access to one tile's caches; it is not a protocol between tiles (see
the [CPU boundary](hw/rtl/cpu_top/README.md)). Inside `cpu_top`, the
per-hart block `frost_hart` holds the core with its MMUs and its L0 and L1
caches, and `frost_cluster_memory` holds the DMA ingress queue, the shared
L2 with its coherence home, and the memory master, which stays plain AXI4.
The single-hart `cpu_top` keeps its integration interface by composing one of
each. They communicate through coherent request, probe, grant and completion
channels, which a second hart would also use. An L2 in every hart instead
would need its own coherence design between the private L2s.

Coherence is ordered at the shared L2, the ordering point for all traffic
below the L1s. Its home takes the requests for each 32-byte sector in turn.
It probes the L1D for instruction reads, page-table walks, DMA, atomic and SC
operations, and replacement victims; the L1D's own reads, store upgrades and
LRs need no probe while it is the only L1D. The L1D holds sectors in I, S or
M states and has up to eight requests in flight to the home, seven of them
for loads. With more than one hart, the
home would probe the other L1Ds, and dirty data would still pass through the L2
rather than directly between the L1Ds. A coherence unit at the L1 level can
follow if measurements show that the probes or the trip through the L2 limit
performance: it would keep a copy of each L1D's tags, so that a request probes
only the caches that hold the line, and move lines directly between the L1Ds.

The coherence design covers everything a hart can hold: L0 data, outstanding
fills, executed but unretired loads, AMOs, LR/SC reservations, and DMA.
Snooping live load-queue entries is not enough, because an entry is freed as
soon as its result is staged for the common data bus, before the load retires,
so returned loads stay observable until they retire. A store acquires M before
it writes. Probe data and acknowledgements must keep making progress when every
queue is full. The store queue pipelines cached plain stores at one write per
cycle with in-order completion and gathering hints. The L1D keeps eight ordered
store records, combines stores to one sector (including claimed writes at seven
and eight records), acquires fully written 64-byte blocks with `GetMZero` so L2
misses allocate without reading memory, and installs Modified-sector hits with
masked writes. Waiting reads share array service with buffered store hits. Store
acquisitions overlap on borrowed load endpoints, and each read slot holds one
load. The home has eight
fills and a stream prefetcher. Two instruction-refill slots can overlap;
instruction and page-table readers capture data and errors at the grant and
hold their identities through release. Instruction, page-table and DMA
reads leave a Modified sector in the L1D. When the L1D holds newer
bytes, the home collects them before granting the read. A later store
that hits the Modified sector reuses its permission. An AMO or SC on a
Modified sector completes in the L1D once endpoint 0 and that sector are
free. Other AMOs drain every L1D request and go through the home.
Further work targets reader latency and DMA throughput. The single-hart
queue sizes and lane choices will need revisiting for the second
hart's memory traffic.

Writable BRAM stays private to one hart. Its read caches are outside the
coherent ingress, and its instruction and data copies are separate, so a
store to it does not reach another hart's cached copies, and an AMO on it is
not atomic between harts. Data the harts share lives in DDR.

The SoC has an AIA 1.0 APLIC with machine and supervisor domains, five
wired interrupt sources, and direct and MSI delivery. Each CPU contains
machine and supervisor IMSIC files with 63 identities and Smaia/Ssaia
CSRs. The SoC decodes a 2 MiB device window into registered per-hart MSI
inputs. Files reset to direct APLIC delivery for existing programs.

The generated device tree advertises both IMSIC levels and links the APLIC
domains with `msi-parent`. OpenSBI uses the machine IMSIC for IPIs and
delegates the wired sources to the supervisor APLIC. Linux uses supervisor
IMSIC delivery for IPIs and wired interrupts. The build connects one hart;
the decoder and APLIC retain their hart-count parameters.

Today the home probes only the one L1D, and several request and reply
paths are fixed to hart 0. The steps to the second hart keep the single-hart
build cycle-identical until the two-hart configuration exists:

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

CPU resets (`ndmreset` and SYSRESET) discard dirty cache lines; preserving modified data and restoring mutable boot images for a complete reboot remain software responsibilities.

The L1D, L1I, and L2 are 4-way set-associative, one design for every target.
The L1I and L2 use tree pseudo-LRU replacement; the L1D uses 1-bit per-way NRU
with bimodal insertion: a fill promotes its way only on an upgrade hit, one time
in 128, or when a read waits on it or another miss of its set has not installed.
A working set somewhat larger than the L1D so keeps part of itself resident
instead of evicting each line just before its next use. The L1I and the L1D read every
way's data at the tag decision, which keeps their hit latency at that of a
direct-mapped cache, and the L1D's hit path reads a copy of the tags and every
way's row of a load's set on one edge. In UltraRAM builds the L2 banks its
data array by way, reads every way of a demand lookup's set in parallel with
the tag lookup, and selects the way on the final tag-read cycle; block-RAM
and SRAM-macro builds read the selected way from a single data array after
the tag lookup.

The L2 uses 64-byte lines, following John Goodacre's design. The home maps
each 32-byte request from the L1 caches, the page-table walker, and the DMA
port onto its half of a line. The L2 writes back only whole lines, each as a
single 512-bit AXI transfer that the X3's ECC DDR4 controller takes without
a read-modify-write, and a 32-byte DMA write that misses fetches its line and
merges into it. DMA requests marked non-allocating restrict miss placement
to L2 way 0 and can hit in any way. The AXI bridge takes read allocation from
ARCACHE[2] and write allocation from AWCACHE[3].

The physical address width follows the configured DDR aperture, from 1 GiB,
the default and the X3's, to 128 GiB, through the fetch and data paths, the
MMUs and page-table walker, the caches, the DMA engine, and the NIC. The DMA
engine and the NIC keep their original descriptor formats and add
full-width ones. Accesses outside the aperture fault or are rejected rather
than alias lower addresses. Simulation, formal checks, and a Linux boot in
QEMU cover addresses above 4 GiB; on hardware, the X3 build uses a 1 GiB
aperture.

Software sees memory errors through the memory error unit. On the X3 a
reader polls the DDR controller's ECC registers about once a millisecond and
passes on corrected and uncorrectable errors with their physical addresses,
the cache hierarchy's AXI bridge passes on every error response, and Linux
logs both and shows the counts in sysfs (`linux/frost-memerr`). The driver
also scrubs: it rewrites each line with a reported corrected error, so the L2
writes the corrected data back to DDR with fresh ECC, and a background patrol
reads all of memory, once a day by default, to find errors in data that
nothing else reads.

Profiling of the previous cache hierarchy measured the L2's two write costs
on the X3. A 32-byte write to a line the L2 lacked read the line from DDR
first, and a write to the other half of a line with a read in flight waited
for that read and held up the L2. Writes held behind reads were rare: at most
three in any run measured. Write fills were negligible for programs running
from DDR: none in `ddr_bench`, at most 0.02% of the L2's misses in any
CoreMark-PRO workload, and about 0.3% under Linux. NIC receive raised them to
about 6% of the L2's misses and of the cycles its miss slots were held in a
512 MiB NFS read, and to about 4.5% in a UDP stream. Those counters excluded
maintenance traffic, so the Linux figures did not include write fills from
the L1D writebacks that `sfence.vma` triggered.

In the coherent home only DMA writes allocate write fills, because the L1D's
dirty-sector writebacks (PutM messages) update resident L2 lines. Its
write-fill counters count those fills and the cycles they occupy; the
write-read wait counters are not implemented and read zero.

The [performance model](perf-modeling/README.md) is a cycle-approximate
model of `cpu_top` and `soc_top` that CI compares with a CoreMark trace from
the RTL. Its sweep of the previous hierarchy showed that a second memory
channel needs about 16 reads in flight to use its bandwidth. In the coherent
path, `L1D_NUM_MSHR` sets the L1D's request endpoints, eight on X3, so up to
seven load misses go to the home. `L2_NUM_MSHR` sets the home's fills, eight
on X3, and the home's stream prefetcher adds up to four requests of its own.

Alongside the hit-path and streaming-load work in Linux performance, items 8
and 9, one controller handles the L1D's misses, fills, and store updates in
turn, and fills 32-byte sectors against the L2's 64-byte lines. Planned work
would fill or install both sectors of a line at once, and let fills and store
updates go ahead without holding up lookups.

In `ddr_bench`'s `streams_aliased_read`, four streams that map to the same L2
sets lose most of their prefetches with 4-way sets. Planned work evaluates a
hashed L2 set index or more ways, measured against the `streams_aliased_read`
kernel in `ddr_bench`.

## Verification

Each started main CI run checks one generated vector program per form
on the native RTL simulator at VLEN 128, 256 and 512. Pull requests
with the `run-ci` label check one twentieth of that selection. A
manual CI run can check the full suite at all three lengths.

FROST is tested with formal proofs of individual modules, unit benches, full
programs, the RISC-V architecture tests and riscv-tests, riscv-torture
programs against Spike, TestRIG against the Sail model in scalar and vector
CI jobs, and Debian on the X3. The whole-SoC cocotb jobs draw DDR latency,
jitter and completion order from a seed that a failing test names.
The native vector shards share one DDR seed. CI merges line coverage of
simulations that contribute most to it, the toggle coverage of the unit benches, and the counts of
cover points for microarchitectural corner cases, such as a DMA write to a
line that an executed, unretired load has read, into one
[report](tests/README.md#coverage) of what the tests reach. Local runs can
add toggle coverage of control signals to the whole-SoC simulations, which
slows them by about a quarter where full toggle coverage slows them about
sixfold.

Most of the eight-endpoint L1D's control assertions are proved without a
depth bound. A few are checked only to a depth, among them the hit path's slot
and answer checks and the prefetch acquisition window checks. Unbounded proofs
of those need more endpoint protocol lemmas, such as that a failing or filled
read is owned and unanswered and that endpoint 0 completes only after its
installation.

The [commit-bus proof](formal/README.md#reservation-stations-and-the-tomasulo-wrapper)
checks the ROB, commit pipeline and RAT together. It covers the stored
mapping clears and rename priority, and distinguishes the native fence flush
from a delayed translation CSR flush.

Open: partition the four 18,000-second L1D zero/full-line control proofs
into exhaustive state cases without reducing depth or adding assumptions.
Their 360-minute CI jobs retain 86.11% allowance plans (86.67% for zero with
its buffer-state dependencies). The [formal guide](formal/README.md) records
the earlier measurements and margin debt; the merged-tree long batch must
provide current measurements before the partitions can be sized.

Open: shipped parameter values for the full-block proofs:
`data_mem_request_router` with `VARIABLE_UNCACHED=1`, and `tomasulo_wrapper`
with the core's `SPLIT_RS_DISPATCH`, `ROB_SHARED_LINK_BANK`,
`REGISTERED_SECTOR_MATCH`, `MEM_RESPONSE_ERRORS`, `CACHE_NORMAL_MEMORY`,
`CMO_HOME`, `VECTOR` and `L0_CACHE_DEPTH`. The wrapper's depth also misses its
four early-load-wakeup checks. The store queue's precise uncached rule is
checked in simulation only, not proved of the ROB and cpu_ooo.

Open: restore the four-record store-boundary partitions
(`coherence_store_boundary:bmc_four_control`, `bmc_four_value_0_w0` through
`bmc_four_value_0_w3`, and `bmc_four_value_1` through `bmc_four_value_3`,
currently at depth 114 with the L1D hit path) to depth 120, and further
shorten `bmc_intervening_other_value`. Splitting by assertion partition,
load-issue window, and watched-store / sector case brought every partition
under 15,840 s; restoring depth 120 needs additional lemmas, smaller check
cones, or model refinement.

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
behaviors from their checks. With every register starting free, the
store-boundary BMCs take about 3.5 times as long per frame, more than the
long tasks' limits hold; starting them from the state after the reset
cycle does not shorten them, because the added state is registers without
a reset that the load tasks never load, such as the AMO operand and SC
table registers. A word-level engine is slower still: in twenty minutes
smtbmc with Boolector checks the sound load BMC's first 38 steps, where
CaDiCaL checks 75 frames and main's script all 80 in seven minutes.
The hart task `coh_hart_maint_owned_reset_prove` checks ownership by
induction from the state after reset with every other register free.
Two PDR tasks check maintenance with unspecified initial values left
free. One proves all 286 ownership facts. The other assumes those
facts and proves the remaining 89 assertions.
Thirty-nine other `.sby` files run such an optimization after their own
`setundef` or without one, and nineteen files in `DONT_CARE_OPEN` (one of
them without `opt`: `coherence_read_capture.sby`) run a plain `memory_map`.
Planned: `-keepdc` in those files, re-measured. In every command of every script, the fast check
of the scripts accepts only Yosys command forms that, apart from edits the
script names itself, keep the unknown starting value of registers and
memories and never merge two free inputs, and for each task of a script it
lists as open it pins every other command, in order. It also pins commands
that read undefined bits as defined, in the scripts above and in the
17 in-script comparisons (which run `equiv_simple` after opening both
forms with `free_undefined.ys` and prove every point).
`rs_payload_twin.sby` starts both copies from a zero state; `immu_bare.sby`
runs `opt -purge`; the store-home BMCs run `peepopt`, and both its compact
covers and `coherence_sc_wa.sby`'s covers run `abc` and
`opt -keepdc -mux_bool -fine`, which merges equal multiplexer output bits;
the load-queue capture checks run `abc` after cutting every flip-flop; and
the AXI bridge's partitions map their assertions with a file of their own. In
files named above, the L1D conflict proofs run `opt -full` and `sat` after
cutting every flip-flop. The hart reset-state task starts from `sim`'s
state after the reset cycle. The original two hart maintenance covers
zero undefined constants. The retained-snapshot cover and the two
free-state maintenance PDR tasks preserve those initial values.

No list of forms keeps undefined constants, which SymbiYosys also makes
free only after the script. Passes inside the forms the check accepts fuse
or fix them: `opt_muxtree`, `opt_expr`, `opt_merge` and `opt_reduce` in
`opt` and `prep`, `proc_rom`, `proc_dlatch` and `proc_dff` in `proc` and
`prep`, and the default `techmap`'s shift templates
([formal/README.md](formal/README.md#adding-a-new-formal-target) gives
each case). All 232 scripts in `formal/` open undefined values before optimization.
215 scripts require the shared opening (`hierarchy -top` or
`hierarchy -check -top` followed by `script free_undefined.ys`) across
every task; `free_undefined.ys` lowers processes pass by pass, frees the
undefined inputs of every multiplexer and the undefined bits of every
connection with `setundef -anyseq` before `proc_dlatch` and every other
undefined bit before `proc_dff`, and then runs `proc`'s own closing
`opt_expr`. No undefined constant of the sources is then left in a cell
port, a connection or a register when those passes run. Commands that a
script's open entry pins are the exception: a plain `memory_map`, for one,
writes x for words that nothing writes, and a plain `opt` after it can read
them before SymbiYosys frees them. The other 17 scripts (the 30 in-script
equivalence tasks declared in `TWIN_COMPARISONS`) open both forms with
`free_undefined.ys`, check matching compiled ports and initializers in
`twin_ports.json`, cut every register, pin their free-cell counts and
point floors, and prove every point with unrestricted `equiv_simple` and
`equiv_status -assert`. The fast check enforces the opening across all
232 scripts; both `UNDEFINED_OPENING_PENDING` and
`UNDEFINED_OPENING_TWINS` in `tests/test_run_formal.py` are empty.

Before the opening, a dump of every registered task's model
before the first two `opt_muxtree` steps of each `opt` without `-fast` and
each `prep`, and before every other `opt_muxtree`, found no constant-x
multiplexer select; it cannot see the `opt_expr` case where it acts. In 17 of
26 sampled models of scripts that are not open, identical cells hold
constant-x inputs before the first `opt_merge`, which makes each such group one
cell.

The FPGA build's hand-instantiated primitives are compared with their
portable forms by [equivalence checks](formal/README.md#primitive-twins).
Open: a few primitive blocks in the load queue, the Tomasulo wrapper, and the
SoC top have no comparison yet; `NOT_COVERED` in `tests/test_prim_twins.py`
gives the reason for each.

## ASIC-ready RTL

The RTL is portable: Xilinx primitives sit behind `FROST_XILINX_PRIMS`, and
builds without it use portable versions. CI checks the portable build two
ways: Yosys's generic synthesis through its coarse stage, which stops before
memories and logic are mapped to gates, and the [ASIC flow](asic/README.md)'s
synthesis and floorplanning, which map it to standard cells and SRAM macros;
the whole flow, run outside CI, also places and routes it. To be ready for
an ASIC, the RTL also needs:

1. Reset. An FPGA loads declared initial values into registers at
   configuration; ASIC synthesis ignores them. Every register that relies on
   one needs a reset or a documented reason its starting value does not
   matter, checked by simulations that start registers and memories at
   random values, across several seeds.
2. Memory wrappers. The CPU's memories use the wrappers in `hw/rtl/lib/ram`,
   the instruction memory's block RAMs and PC-metadata overlays included,
   and the ASIC flow
   [lists the instances](asic/README.md#instances-built-from-sram-macros)
   that it builds from SRAM macros. The wrappers' arrays read without a
   clock, such as the PC-metadata overlays and the BTB tags, have no macro
   form (item 3).
3. The remaining memories in the ASIC flow. The [ASIC flow](asic/README.md)
   synthesizes, places, and routes the design with OpenROAD's flow scripts on
   FreePDK45 (their Nangate45 platform), from synthesis to GDS with
   `./asic/orfs.py run` on a machine with enough memory, and reports its area
   and timing; CI runs its synthesis and floorplanning on every merge and on
   labeled pull requests. The RAM wrappers' memories are dual-port SRAM macros
   that OpenRAM generates, since FROST's block RAMs have two ports and
   bsg_fakeram models only single-port memories. Its L2 holds 256 KiB, an
   eighth of the X3's, which keeps the flow's die and memory smaller. The flow
   still mocks the other memories larger than 4,096 bits as a single row of
   flip-flops: the arrays read without a clock, such as the BTB tags, the TAGE
   tables, and the instruction memory's PC-metadata overlays, which need
   flip-flop or latch arrays rather than SRAM macros.
   The final GDS leaves the macros' cells empty, since their layouts are not
   in the repository
   ([results](asic/README.md#results-with-the-sram-macros)).
   FreePDK45 is not a manufacturable process, so the flow shows that the RTL
   maps onto standard cells and SRAM macros and estimates its area and
   timing; it does not replace a foundry flow.
4. Clock domains. By default `cpu_top` runs on the same clock as `soc_top`.
   With `ASYNC_CPU_CLOCK=1` the CPU cluster runs on its own clock behind an
   asynchronous boundary in `soc_top`: asynchronous FIFOs on its memory
   master and DMA ingress, and synchronizers for its interrupts, timer and
   reset, as an ASIC with an independent CPU clock or a multi-die FPGA with
   the cluster on its own die needs. The X3 keeps one clock, which spares its
   cache misses the crossing's latency.
   Open: align `asic/constraint.sdc`'s JTAG debug-transport bounds with the X3
   constraints (`0.8` on toggle synchronizer inputs and `1.5` on held DMI
   payloads across `jtag_tck` and `core_clk` in both clock modes).

## Single-core performance

FROST runs CoreMark at 5.24 CoreMark/MHz, past the goals of 4 and 5
CoreMark/MHz. Further single-core work is paused while memory performance
on the coherent hierarchy and timing margin at the target clock are
restored. A score counts only from a run of at least ten seconds that
passes the CRC checks for both official seed sets, with the compiler flags,
the `sw.bin` hash, and memory and cache settings recorded; see the
[CoreMark README](sw/apps/coremark/README.md).

5 CoreMark/MHz is 200,000 cycles per iteration; FROST now takes about 190,800.
A model driven by the CoreMark instruction trace gives these estimates for
each change on its own, for the design before load results woke integer
consumers early and before Zbc. It treats the BRAM as attached directly to
the core, without the instruction and data read caches in front of it, so its
baseline is 4.27:

| Change | Estimated CoreMark/MHz |
| --- | --- |
| None | 4.27 |
| Perfect branch prediction, every direction and target | 4.73 |
| Load-to-use latency one cycle shorter | 4.58 |
| Ideal fetch: two instructions per cycle up to a taken branch, no bubbles | 4.58 |
| Dependent integer operations issued back to back | 4.50 |
| Half the remaining mispredictions | 4.48 |
| Two-instruction fetch in straight-line code | 4.47 |
| No bubble after a taken slot-2 prediction | 4.34 |
| A second memory port | 4.34 |
| Word multiplies two cycles faster | 4.29 |
| A 64-entry ROB, 16 checkpoints, and 16-entry load and store queues | 4.28 |

For that design, no single change reaches 5. Perfect prediction alone stops
near 4.7, and the back end as built stops near 5.1 even with perfect
prediction and ideal fetch. Reaching 5 takes about three changes together:
two-instruction straight-line fetch, a cycle off load-to-use latency, and half
the remaining mispredictions give about 5.1, as does the same set with
back-to-back integer issue in place of the load-latency cut.

Priorities, guided by the performance counters and timing reports:

1. Branch prediction. PD overrides conditional-branch directions in both
   slots when the four-table direction predictor matches (slot 1 also keeps
   the bimodal fallback). PD also predicts non-return indirect jumps from
   three tables indexed with path history.
2. Pairing across fetch windows. The front end pairs two instructions only
   when both fit in one 64-bit fetch window, and after a redirect the fetch
   address advances four and eight bytes in turn, so straight-line code
   alternates two-instruction and one-instruction packets. The instruction in
   such a one-instruction packet is the window's second word. A held backing
   BTB read or its second image covers that word. A three-word fetch window
   (returning a third 32-bit word alongside the 64-bit window to pair across
   the boundary) is parked because qualifying the third word and its
   predictions lengthens the next-PC and fetch-control paths at the target
   clock, so the front end stays at a two-word window. Any future
   fetch-width change should be measured on compressed code across different
   code layouts: CoreMark runs without compressed instructions, and should
   use them once throughput is stable across link orders.
3. Lower pointer-chasing latency. Response bypass, early wakeup of dependent
   loads, and load preparation while the memory port is busy are in place.
   Next, take a cycle out of load-to-use latency, try associativity in the
   load queue's L0 cache if its conflict counters justify it, then
   prefetching for dependent loads. The L0 holds 512 entries because its
   misses to BRAM cross the AXI boundary. The L0 has one write port, and a
   committed store update takes it ahead of a load-response fill, which is
   then dropped, so the next load of that line misses the L0 again.
4. Back-to-back integer issue. Dependent integer operations issue two cycles
   apart because the stations wake from the registered CDB, so serial chains,
   such as the table-driven CRC code GCC generates for CoreMark, run at half
   rate. Issuing them back to back needs wakeup at selection, with the ALU
   result forwarded to the dependent operation.
5. Fewer front-end bubbles. Beyond the four-bundle decoded queue and the
   instruction read cache in front of BRAM, compare a tagged predecode cache
   with a stream buffer. A taken slot-2 prediction costs one bubble and a PD
   redirect two. Fetch must keep working with variable-latency memory.
6. Cheaper 32-bit operations on RV64. `MULW` takes three arithmetic cycles
   and word division or remainder takes up to nineteen, though CoreMark gains
   little from a faster `MULW`. Use instruction traces to evaluate fusion or
   elimination at rename. Any such transformation must keep precise
   exceptions, retirement counts, and debug single-step behavior, and be
   formally verified.
7. Queue capacity where counters show pressure. Sixteen INT
   reservation-station entries capture the measured benefit; larger INT RS,
   ROB, and load-queue sizes currently show little gain, and a second memory
   port would add little. A third lane is worth considering only if front-end
   and memory work leave issue width as the limit.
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

Linux built without profile-guided optimization runs at an IPC of about 0.2
to 0.3. It depends much more than CoreMark on stores, address translation,
branch prediction, and floating point. Measurements with sysbench, `perf`,
and targeted microbenchmarks give these items:

1. Stores. The store queue overlaps cached plain writes at one store per cycle
   and sends gathering and same-sector hints; the L1D keeps eight ordered store
   records, combines stores into the youngest record through eight occupied
   records when claimed, overlaps acquisitions on borrowed load endpoints, and
   installs only from the head. Adjacent fully masked lower and upper records
   acquire a 64-byte block with `GetMZero`, allocating on an L2 miss without
   reading DRAM and installing both sectors before release; stores to Modified
   sectors use masked writes, and waiting reads share array service with
   buffered hits. In simulation with the DDR-boot build of `store_fill_bench`
   and a fixed 80-cycle DDR model, a sequential `sd` stream over 64 KiB takes
   28.3 cycles per 64 bytes cold and 14.9 cycles after the L2 warm-up. A
   streaming copy spends about 25% of its cycles stalled on store-queue
   capacity;
   streaming scale, add and triad loops spend less than 0.3%. Taking
   ownership of a single 32-byte sector without fetching its 64-byte home
   line would still need per-sector L2 validity tracking.
   Hiding store-miss latency is still open. A first version checked the
   next store record's sector on the hit port while the head record
   installed, and gave a record that would miss the look-ahead turn first.
   It gained much less than estimated and made the target clock harder to
   meet, so it was not merged; a lighter version may still be worth
   building.
2. Data translation. Under Sv39, a clean hit in any of the 16 DTLB entries
   sends a load or store directly to DMMU stage S2. Faults, concurrent
   refills and mixed-attribute superpages go through S1.
   On a DTLB miss, a 256-entry S1 4 KiB translation cache answers resident
   4 KiB leaves in S1 without asking the second-level TLB and refills the
   DTLB on the next cycle. On a miss in both
   the DTLB and that cache, the shared 2,048-entry second-level TLB waits for
   S1 to report the miss; starting that lookup on the bypass miss whenever the
   port is idle would remove that wait while keeping instruction-TLB priority.
3. TLB reach. The DTLB and ITLB have 16 entries each, with a 256-entry S1
   4 KiB translation cache inside the data MMU, backed by a 2,048-entry
   second-level TLB, ASIDs with global pages, selective `sfence.vma`, and a
   walker cache of upper-level page-table pointers. In simulation a
   dependent load takes 4 cycles on a DTLB hit, 5 on a DTLB miss that hits
   the S1 4 KiB cache, and 7 when it misses both and hits the second-level
   TLB; an instruction page visit that misses the ITLB and hits the
   second-level TLB takes 14 cycles against 12 on an ITLB hit. During
   decompression the instruction TLB misses about eight times per thousand
   retired instructions, and the shared page walker is busy about 9% of
   cycles. A miss in all of them walks, and the walker cache takes the walk to
   one dependent read; for a data miss the second-level lookup comes first, so
   a dependent load that walks takes 26 cycles, one more than without the
   array. Starting the walk in parallel with the second-level
   lookup and cancelling it on a hit would remove that cycle. A 32-entry
   superpage side array in the second-level TLB holds 2 MiB and 1 GiB leaves.
   Svnapot 64 KiB ranges use ordinary 4 KiB TLB entries. Coalescing those
   entries and extending 4 KiB-page reach beyond 8 MiB would be next steps.
   A selective `sfence.vma` that reaches the second-level TLB while it is
   still running an earlier flush becomes a full flush: correct, but it
   discards entries the selective form would have kept. Handling a second
   flush selectively during the scan would preserve unrelated entries; that
   change waits because the behavior is already correct and affects only
   performance.
4. Branch prediction. A misprediction costs about 7 cycles. Graph search
   incurs about 21 to 27 branch mispredictions per thousand retired
   instructions, and decompression about 18 to 20. The BTB has 256
   direct-mapped entries, and a 1024-entry two-way backing BTB behind it
   predicts the jumps, calls and returns it misses through a PD redirect, at
   that redirect's cost of two bubbles. In Linux-like traces the 256-entry
   BTB misses on 44 to 46% of lookups, and a 1024-entry two-way one on 7 to
   11%. PD redirects a conditional branch in either slot when the tagged
   direction predictor disagrees with the BTB (and, in slot 1, when the
   bimodal fallback predicts taken on a BTB miss or not-taken entry), at the
   same two-bubble cost; a slot-2 branch without a tagged match keeps the
   BTB's direction and recovers from execution if wrong. The backing BTB
   uses its second image for a packet one word beyond the read. PD uses
   8, 24 and 64 bits of path history for non-return indirect targets and
   12, 24, 64 and 128 bits of direction history for conditional branches. A backing hit served
   from IF would save a bubble, but its correction would sit on the fetch
   loop, one of the hardest paths at the target clock. In bare-metal
   microbenchmarks a taken branch costs about 5 cycles, and a loop of four
   additions runs at 0.6 IPC with translation off; those small-loop costs
   come from fetch coverage and packet formation, not BTB capacity.
5. Floating point. A six-entry station issues independent single- and
   double-precision add, subtract, multiply and fused multiply-add operations
   to a seven-stage pipeline. A dependent operation can take its operand
   directly from the final stage. A radix-16 divider handles scalar division.
   Independent pipelined operations can issue during a divide or square root.
   The scalar engine handles square root, comparisons, moves, min/max,
   classification, sign injection and conversions.
6. Integer multiply and divide. The full-width multiplier has six stages;
   its integrated completion bypasses the result FIFO. The CDB and
   reservation station each contribute a cycle, giving eight cycles to a
   dependent use. Word and carry-less multiplies take three arithmetic
   cycles and five cycles to a dependent use. The radix-4 divider captures
   magnitudes, counts leading zeros and aligns the dividend before producing
   two quotient bits per cycle. It takes up to 35 cycles, or 19 for a W form.
   Divide by zero, full-width overflow and smaller dividends take two cycles.
7. Load queue depth. DDR latency dominates many Linux workloads. The memory
   reservation station and load queue each have eight entries. A proposed
   16-entry memory reservation station (`MemRsDepth = 16`) uses a balanced
   two-level pick, with selection depth growing only with the logarithm of
   the entry count. Measured against eight entries, it leaves
   the DDR memory kernels unchanged, slows one memory-bound workload by about
   2%, in part from L0 fill collisions (see Single-core performance, item
   3), and lengthens paths among the hardest at the target clock, so the
   station stays at eight entries.
8. Streaming loads. The load queue and the L1D track eight cached loads, so
   their demand requests for a sequential stream of 8-byte loads cover only
   two 32-byte lines at a time. The home's prefetch agent reads ahead into the
   shared L2. The L1D also tracks up to four ascending streams; after three
   adjacent load misses on one, it requests lines ahead of that stream, up to
   eight lines ahead and within the 4 KiB page, through its four highest-numbered
   load endpoints. More cached loads in
   flight or one read slot per line for loads to the same line would let one
   stream keep more lines in flight. In simulation, a dependent load that
   misses the L1D and hits the L2 takes 24 cycles. In a serial pointer
   chase, a working set that overflows the L1D into the L2 adds about 15
   cycles per step, and one that overflows the L2 adds about 41 more. The
   L1D answers a load from its grant, and registered stages and arbitration
   add the rest. The home grants the load or store that misses
   first from the arriving line; requests that join its fill, and instruction,
   page-table and DMA reads, repeat the tag lookup and data read after the
   line installs. Four waits on that path are gone. The home starts the L2
   tag lookup as it accepts a request and, on the FPGA builds, starts the
   speculative L2 data read in the same cycle. The L1D answers the core
   straight from the arriving fill when nothing else is waiting, and the
   hart's idle request arbiter passes a lone request straight through. Two
   waits remain between the L1D and the home: after the L1D acquires an
   endpoint, and for the controller's own lookup.
9. L1D read hits. In simulation, a dependent load that hits in the L1D takes
   about seven cycles from one load launch to the next. A hit path beside the
   coherent L1D's controller answers loads that hit, straight into the read
   output register when nothing else is waiting.
   Offering the hit port directly from the L1D input instead of its input
   registers would remove a cycle on hits, at the risk of crossing the
   core-to-cache boundary into the cache arrays in one cycle at the target
   clock. It refuses a load whose arrival meets a lookup that reads data, a
   probe or a holder of its sector; retrying refused loads, and refusing only
   for probes to the load's sector, would answer more of them. The controller
   still shadows a load that it selects while the hit path holds it, which
   starting misses from the hit path's tag result would avoid. An ordinary
   buffered store checks its tags while a load reads another sector.
   Look-ahead stores and prefetch hints still reserve the data banks during
   their tag lookups.
10. Compressed code. Linux and its user space are built with the C
    extension. CoreMark's score uses a build without compressed instructions;
    built with them (`COREMARK_COMPRESSED=1`) it takes about 8% more cycles
    in BRAM simulation (230,538 vs 213,390 ticks) and about 7% more in DDR
    (292,579 vs 273,302 ticks). Both builds retire the same instructions, so
    the extra cycles are not code generation. Slot-1 fast-BTB prediction
    serves 32-bit branches and calls at odd halfword addresses and keeps a
    four-byte fetch lead on non-crossing pending handoffs to odd targets. The
    remaining gap is fetch and dispatch width on mixed 16-bit and 32-bit
    code: a 32-bit instruction starting at an odd halfword spans both words
    of the 64-bit fetch window, leaving only one 16-bit parcel for slot 2 so
    a following 32-bit instruction cannot pair. A three-word fetch window is
    parked because it lengthens the next-PC and fetch-control paths at the
    target clock (see Single-core performance, item 2); adding a parcel queue
    between fetch and pre-decode is open. Two further options are open: a
    staged target-buffer lookahead for a 16-bit instruction at
    the start of a fetch word that does not pair with the next one, and
    alignment flags (`-falign-loops`, `-falign-jumps`) for self-built
    software.
11. Cached load launch. By default in the CPU and SoC tops
    (`LQ_PROBE_LAUNCH=1`, gated by `CACHED_TIER_EN`), an ordinary cached DDR
    load that misses the L0 launches its read during the store-queue probe
    when the store queue is not empty. If the verdict finds no overlapping
    older store and the load misses the L0, the read is kept; if an older
    store forwards, blocks or has an unknown address, or if the L0 hits or a
    flush occurs, the speculative read is discarded. Device loads, LRs, AMOs,
    misaligned or faulting loads, and low-BRAM loads still wait for the
    verdict. An optional filter to skip early launch on matching older store
    addresses if forwarding discards too many reads remains open. A
    combinational store-queue probe at load
    staging is an alternative that would also cover low-BRAM loads, but
    places the store-queue compare, L0 lookup and capture in one cycle and
    carries higher risk at the target clock.
12. Dependent load address chains. On pointer-chasing and array-indexing
    loops, core address calculation and wakeup add latency alongside the
    memory hierarchy. Building Linux workloads with `Zba` replaces
    shift-and-add address sequences (`slli` followed by `add`) with
    indexed-add instructions such as `sh3add` without RTL changes; for
    binaries built without `Zba`, fusing `slli` and `add` into `sh3add` at
    decode or rename would shorten the chain, subject to front-end paths at
    the target clock and preserving precise exceptions, retirement counts,
    and debug single-step behavior. Back-to-back integer
    issue (see Single-core performance, item 4) would shorten dependent
    integer steps in the same chain. Waking the memory reservation station
    early from ALU results, rather than from the registered CDB, would also
    take a cycle off address generation, at the cost of wider look-ahead
    comparison in that station. L0 associativity (see Single-core
    performance, item 3) helps working sets that fit in the 512-entry L0,
    not larger working sets that overflow it.

## Core area

A second hart duplicates the core and its L0 and L1 caches and shares the
L2, the DDR controller, the NIC, and the DMA engine, so each LUT cut from the
core is saved once per hart. The largest blocks are the fetch stage and its
predictors, the integer reservation station, the ROB, and the two ALUs.

## Possible future work

- Inspect a hart after a fatal memory-error stop. The stop holds commit and
  the front end, and the debug module reports the hart as unavailable, so a
  debugger can neither halt it nor read its registers. Inspection needs the
  debug path exempt from the commit hold, the front-end stall and the
  blocking of memory requests, while the program under debug stays stopped.
- A check that corrects a fast-BTB taken prediction on an instruction that
  is not control flow. The BTB is tagged by fetch PC alone and is cleared
  wherever software must fence a change to the code or translation under
  it: FENCE.I, SFENCE.VMA, `satp` writes, takes between bare and Sv39
  fetch, and takes into or within Debug Mode. Software that changes code
  without FENCE.I, or replaces a valid executable mapping without
  SFENCE.VMA, may see the old or the new instruction under the ISA, but a
  stale entry can make the hart skip the instructions after the new one.
  The check could sit in PD, redirecting to the fall-through as PD does
  when the tagged predictor overrides a taken prediction, with a separate
  case for slot 2, or at retirement, retiring the instruction alone and
  restarting after a full flush.
- Synchronize the PHY management reset into the MDIO sequencer clock domain.
- Extend the network receive test beyond the default ring size so it checks descriptor wrap.
- The second DDR4 interface on the VCU118. The target has RJ-45 SGMII
  Ethernet and 10GBASE-R on QSFP1 lane 0, using the NIC's registers,
  descriptors, driver, and coherent DMA. It uses one DDR4 interface; the
  other could have its own memory controller.
- Clocking the `BSCANE2` debug transport and bounding its toggle and held DMI
  payload crossings on the VCU118, where the debug transport remains without
  those bounds, to match `boards/x3/constr/cpu_clock_boundary.tcl`.
- A PCIe Gen3 x4 root complex between `soc_top` and PIPE, the PHY interface
  that ASIC PCIe PHYs also use, with a small wrapper for the FPGA's
  transceivers, so that Linux finds NVMe drives and other devices with its
  standard drivers. The X3's PCIe lanes go to its host connector, where
  FROST is the device rather than the root, so hardware tests of the root
  complex need a board with a downstream slot or connector. `soc_top` exposes
  external coherent AXI4 DMA slave ports behind register slices
  (`EXT_DMA_PORTS`) on the DMA mux into `cpu_top`'s coherent ingress and an
  external 16 KiB AXI4-Lite peripheral window (`EXT_AXIL_WINDOW` at
  `0x4002_4000`–`0x4002_7FFF`); the root complex itself and wider PCIe
  configuration and device BAR apertures belong to this item.
- Storage beyond the NFS root: NVMe drives through the root complex, a block
  device that the host serves through the X3's PCIe Gen4 x8 host interface
  with FROST as the endpoint, or iSCSI with ext4. NFS is the supported root
  filesystem.
- A frame buffer with HDMI output for a local display, in dual-ported on-chip
  memory such as UltraRAM so that refresh traffic stays off DDR, with a
  clock-domain crossing from the SoC clock to the pixel clock. It needs a
  board or bridge board with an HDMI output.
- Enough timing margin at 322.265625 MHz that a single default placement
  meets timing. Changes held for that work:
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
  - Compute the load queue's L0 store tag hit a cycle early from the store
    queue's next drain address, registering the entry hit and prior-cycle
    write and invalidation corrections so L0 write selects and enables depend
    on registered state rather than a same-cycle tag lookup, shortening
    store-to-L0 paths that limit the clock with cycle-identical behavior. It
    waits for work toward the target clock because it changes the
    store-queue, load-queue, and L0 interfaces and their verification
    harnesses solely to shorten those paths.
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
