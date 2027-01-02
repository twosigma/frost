# Verification

This directory holds the Python side of FROST's simulation tests: the cocotb
benches in `cocotb_tests/` and the models and encoders they share.
Block benches drive one RTL module and check it against independent models
and assertions. Application tests compile a program from `sw/apps/`, run it
on the whole SoC, and read its result from the UART.
[TestRIG](testrig/README.md) runs random instruction sequences on the SoC and
on the Sail RISC-V model and compares them one retired instruction at a time.
The runners in [`tests/`](../tests/README.md) build the RTL with Verilator and
launch these benches; that README covers commands, memory tiers, the ISA
suites, and CI.

The [SMP litmus guide](smp/litmus/README.md) explains the memory-order model
and simulator trace checks exercised by [test_smp_order.py](../tests/test_smp_order.py).

## Non-H RVA23 target

[`targets/rva23_non_h.json`](targets/rva23_non_h.json) records the default X3
configuration: RV64, one hart, VLEN 256, ELEN 64, hardware misalignment in
1 GiB of coherent cached DDR, and the complete DDR NC/IO alias. It lists every
RVA23U64 and RVA23S64 extension and option, its implementation status,
enabling configuration, software advertisement, test sources and acceptance
route. The Ssnpm and Ssstateen entries describe the S-mode controls.
Full RVA23S64 requires `henvcfg.PMM` for PMLEN 0 and 7 and `Sha`, including
the four hypervisor state-enable CSRs. These are outside the non-H target.
The [profile strings](#profile-strings) select RVA23U64 for
user mode and RVB23S64 with options for supervisor mode.

The checker reads the CSR existence map to verify the supervisor state-enable
registers, `senvcfg` and the absence of their hypervisor counterparts.
An implemented status records source evidence. Qualification remains separate.

The fast suite checks this manifest against the build defaults, generated
device tree, Sail settings and architecture-test selection. Run it directly:

```bash
./scripts/frost.py run python3 verif/rva23.py
./scripts/frost.py run pytest tests/test_rva23_target.py -q
```

The check prints every known qualification gap and fails on configuration
drift. `--strict` also fails on the outstanding gaps. The production Sail
PMA overlay describes private low BRAM and device regions separately from
coherent cached DDR; the development TestRIG map retains its RAM-backed
devices and injected fetch. `--write-sail <path>` writes the composed
production model configuration. Neither that projection nor instruction
comparison establishes physical coherence, interrupt delivery or latency.

[`targets/rva23_non_h_tests.json`](targets/rva23_non_h_tests.json) selects
matching simulator parameters for the existing development runners:

```bash
./scripts/frost.py run python3 verif/rva23.py --run testrig --vector-ext
```

The replay command cleans `tests/` first and selects sparse DDR backing with
full address keys for the declared aperture. It runs a coverage subset and
reports its limitations. The architecture-test configuration records its
legacy vector signatures at VLEN 128. The ten acceptance routes retain the
production tests needed beyond those subsets. Full RVA23S64 includes H, so this target
does not claim complete RVA23S64 conformance.

The `vector_companions` entries select [cocotb checks in regular CI](../tests/README.md#vector-profile-checks)
for T3. `vec_arch_test_v256` checks all 64 bits of the X3 `misa` value,
element capacities and the functional constituents of Zvkn, Zvknc and Zvkng in
one image. `vec_arch_test_v128` uses a separate two-register SHA-512
configuration. Both check independent SHA-512 results during timer and
exception sweeps. All e64 SHA cases in the legacy ACT signatures skip
their bodies at the reference width.

The [Zkt/Zvkt formal inventory](../formal/operand_independence.md) records
execution-unit operand-independence proofs, including scalar multiply and
vector integer, crypto, FP slide-one and off-head VMV.X.S paths. Whole-core dependent-use
qualification remains a separate part of route T10.

[rva23_u_state](cocotb_tests/rva23_u_state.py) checks 19 records per reset epoch.
Three U contexts must preserve register files across traps, with exact FS, VS and tagged-address controls.
Open coverage includes deployed Linux roots and asynchronous schedules.

[rva23_u_mem](cocotb_tests/rva23_u_mem.py) checks 52 records per reset epoch.
Split scalar and vector accesses, atomic ordering, cache policy, coherent COPY and FILL and two fenced code publications use one ordered trap log.
Open coverage includes multi-hart ordering and aperture-wide stress.

[rva23_u_edge](cocotb_tests/rva23_u_edge.py) checks 31 records per reset epoch.
Trap and restart checks bind original parcels, split fetch, vector page repair, fault-only-first and a partial strided-load timer retry.
Open coverage includes broader FP and vector operand crosses and independent timing evidence.

[rva23_dma_progress](cocotb_tests/rva23_dma_progress.py) checks 8 records per reset epoch.
A coherent DMA fill handing a payload to the hart through a flag behind a retargeted alias, a translated LR.W and LR.D restarted after a repaired page fault, and one rendezvous of an HPM overflow, a timer compare and an engine interrupt through APLIC and IMSIC use one ordered trap log.
Open coverage includes multi-hart ordering and fairness, other engine modes and lengths, wider interrupt priority and threshold combinations, and a page-fault repair inside the external-conflict bench.

[walk_epoch_cross](cocotb_tests/rva23_walk_epoch.py) checks 15 records per reset epoch in slice 0, the CI selection.
Bare and Sv39 root changes with ASID reuse, MODE 9 and 10 writes that leave `satp` alone, a 64 KiB Svnapot group replaced under global and VA-and-ASID invalidations, Svade repair of sixteen entries, nested supervisor and machine traps with a younger illegal instruction, a split fetch, `MRET` from M to M and tagged pointers after a root change use one ordered trap log.
Slices 1 to 3 (ASIDs 0, 511 and raw ASIDs, canonical edges and the leaf-size matrix, every invalidation form, the Svade, leaf-bit 54 to 60 where bit 58 follows the RVY build with `mstatus.YRGE` clear, RSW and PBMT variants) are DDR-only manual runs, and the local bench `rva23_walk_edges` checks page-table entries at both physical extremes of coherent DDR.
Open coverage includes the privileged CSR form ledger, the pointer-masking matrix beyond tagged user loads at PMLEN 7 and 16, store, fetch, SUM and MXR variants of the flag sweep, a walker reply after `SFENCE.VMA` retired, and the allocation overlap of an older fault with a younger instruction.

[parcel_publish_16_32](cocotb_tests/rva23_publish.py) checks 34 records per reset epoch.
Aligned halfword and word code publication at page ends, same-address PBMT PMA, NC and IO changes, cache-block ownership and a fenced RAM doorbell use one ordered trap log.
Open coverage includes multi-hart ordering, Linux and firmware publication, a warm permission change on large leaves, alias-window devices beyond one DMA leg, raw DDR write-back by clean and flush (seen only by a local bench, from M mode), store visibility at the moment of a DMA start or doorbell flag, IO against NC scalar accesses by result words alone, a `FENCE.I`-only publication and a split instruction replaced after it has executed.

[operand_retirement](cocotb_tests/rva23_retirement.py) checks 26 records per reset epoch.
Counter-enable writes, overflow requests, the overflow shadow and the pending bit are checked against a model of retired-branch and retired-instruction counters that retire isolated supervisor and user bodies, counter reads from both modes under two enable masks, retirement slots and cycles of five dependent pairs under matched operands, and a claim of the supervisor interrupt file refused by the IMSIC state-enable bit and then retired use one ordered trap log.
Open coverage includes allocation, issue and broadcast timing of the Zkt and Zvkt pairs and the paired clean-start runs with full visibility, operand classes beyond zero against all ones and low against high one-hot, the other state-enable gates and the `siselect`, `sireg` and `stopi` accesses of the interrupt file, taking the claimed identity as an interrupt, counters and events other than counters 3 and 10, overflow interrupt delivery from a user body, with `SIE` already set or from two simultaneous overflows, and counter writes racing with a retirement.

The `userspace_companions` entry for [`rva23_u_exec`](../tests/README.md#rva23u64-userspace-execution)
maps RV64I and the 33 mandatory U extensions to ordered trials in the
"RVA23 privilege properties" job. Both tiers use the same VLEN 256 model
as the privilege and translation programs. Each boot checks raw ELF sites,
both commit slots, S and M trap frames, results and memory guards. The
Zkt and Zvkt pairs compare functions and retired sites only. DMA interference
and dirty writeback require the separate `rva23_cached_memory` tests. Linux
discovery, process policy and loader checks use separate opt-in binaries.

The `system_companions` entry for [`rva23_dma_progress`](../tests/README.md#rva23s64-dma-progress)
maps Sstc (primary) and A, Ziccamoa, Ziccrse and Zihpm (inherited) to ordered trials in the same job and records
its slices, negative controls, remaining gaps and one local-only bench, `rva23_atomic_edges`, which runs only by key.

The `system_companions` entry for [`walk_epoch_cross`](../tests/README.md#rva23s64-walk-epochs)
maps Ss1p13, Svbare, Sv39, Svade, Ssccptr, Sstvecd, Sstvala, Svinval, Svnapot, Ssnpm and
Ssu64xl (primary) and C, Zicsr, V and Supm (inherited) to ordered trials in the same job.
It records slices 0 to 3 (slices 1 to 3 are DDR-only manual runs), the negative controls, the remaining gaps and the local-only bench `rva23_walk_edges`, which runs only by key and adds no case to CI.

The `system_companions` entry for [`operand_retirement`](../tests/README.md#rva23s64-operand-retirement)
maps Sscounterenw and Sscofpmf (primary) and Zkt, Zvkt, Zicsr, Zicntr and Zihpm (inherited) to
ordered trials in the same job. It records the slice, negative controls and remaining gaps.

The `system_companions` entry for [`parcel_publish_16_32`](../tests/README.md#rva23s64-system-publication)
maps Zifencei and Svpbmt (primary) and Ziccif, Zic64b, Zicbom, Zicboz and Zicbop
(inherited) to ordered trials in the same job. It records the slices, negative
controls, remaining gaps and the two local-only benches, `rva23_parcel_edges` and
`rva23_alias_device`, which run only by key and add no case to CI. Together with
the other mandatory supervisor requirements it is checked against the primary
owner table in [`rva23.py`](rva23.py), which partitions the 16 names left after Sha.

The `directed_profile_tests` records in the test selection describe the
bare-metal `rva23_priv_test` (T6/T8) and `rva23_vm_test` (T4/T6/T7) cases,
including their exact expected outcomes and measured allowances. CI's
"RVA23 privilege properties" selection runs both programs in BRAM and DDR
with VLEN 256, vector advertisement, hardware misalignment and coherent
cached DDR enabled. BRAM relocates the program only; all page tables and
tested data/code frames remain in cached DDR in both tiers.

These cases cover every `stvec.BASE` bit, Direct/Vectored trap entry,
supervisor trap values, UXL write attempts followed by U-mode RV64 arithmetic,
and counter-enable writes made in S-mode. The translation program checks
all A/D combinations for S/U loads, stores and instruction fetches, retaining
exact PTEs and failed-store data, then publishes dirty cached PTE edits at
each Sv39 level using the Svinval ordering sequence. Both subsequent loads
and production instruction fetches must use the new mappings. Existing
bus-fault, fetch-straddle, selective invalidation and dirty-walker tests
remain complementary coverage; this finite single-hart selection does not
establish region-wide or multi-hart memory properties.

The qualification passes with the separately merged fetch request identity
correction: both programs in BRAM and DDR at latencies 38, 40, 44, 80 and
160, with jitter 31 and reordering 1. Each BRAM case passes twice across
reset with the recorded initialization seed. Four additional DDR cases use
two independent job seeds, and a source rebuild also passes the original
160/0/0 configuration. The JSON records all 35 completed program runs,
launch arguments, source hashes and measured allowances. Each wall allowance
exceeds 2.2 times a full simulator build plus the slowest case for that
program and memory tier.

The first qualification exposed a fetch-pair assertion in the DDR remap
phase; the separate correction resolves it. The historical
measurements in the test-selection JSON retain their actual settings:
latency 160 for the seeded cases, jitter 0 and reordering 0. Bare
`DDR_MODEL_LATENCY_JITTER` and `DDR_MODEL_REORDER` environment variables were
ignored in those runs.

Use compatibility service with the default phases and no request stalls.
Pin all three DDR parameters through `FROST_VERILATOR_EXTRA_ARGS` for a
qualification run (substitute each of 38, 40, 44, 80 and 160 for latency,
and run each program in BRAM and DDR). Pass the recorded Verilator seed
directly to reproduce the qualification power-up draw.

```bash
FROST_COCOTB_MEM_CONFIG=ddr FROST_VERILATOR_THREADS=1 FROST_DDR_STRESS=0 \
FROST_RANDOM_START_SEED= FROST_RANDOM_START=1 FROST_RANDOM_START_VERILATOR_SEED=658909111 \
FROST_VERILATOR_EXTRA_ARGS="-GDDR_MODEL_LATENCY=160 -GDDR_MODEL_LATENCY_JITTER=31 -GDDR_MODEL_REORDER=1" \
./scripts/frost.py --image frost:toolchain-linux cocotb rva23_vm_test
```

Ordinary CI runs both programs with the job's own `FROST_DDR_MODEL_SEED`,
without the qualification pins. Fast checks verify that the registry keeps
all three settings available to that job's draw.

### Profile strings

These `-march` strings select the standard profile and the listed extensions
for vector builds at VLEN 256 or 512. Using these profile names without
experimental switches takes GCC 16 or Clang 20 or later. An older compiler
needs the extensions spelled out, starting from `rv64imafdcv`, and has to
recognize each of them.

The defaults include
[`FROST_ZFBFMIN=1`, `FROST_VECTOR_ZVFBFMIN=1`, `FROST_VECTOR_ZVFBFWMA=1` and `FROST_VECTOR_ZVFH=1`](../fpga/README.md#vector-and-floating-point-switches),
hardware [misaligned access](../fpga/README.md#misaligned-accesses) on the VCU118,
and `FROST_VECTOR_DOT4=1` for packed dot products. These compiler strings leave
out the dot products (`Zvdot4a8i` 0.7) and the
[Integrated Matrix Extension](../hw/rtl/cpu_and_mem/cpu/vector/README.md#integrated-matrix-extension-switches-and-vtype-state)
(`Zvvm` 0.9.0), whose specifications are still drafts. Vector builds at VLEN
128, 256 and 512 enable the six implemented Zvvm extensions by default.

For `FROST_VECTOR_ZVFH=0`, remove `_zvfh` from the user and GCC supervisor
strings below. In the Clang supervisor string replace `_zvfh` with
`_zvfhmin` to retain the two vector half-precision conversions. The user
profile and GCC 16's `rvb23s64` already include `Zvfhmin`.

Remove the corresponding suffix for each disabled BF16 switch. Vector
builds with `FROST_ZFBFMIN=0` or `FROST_VECTOR_ZVFBFMIN=0` also require
`FROST_VECTOR_ZVFBFWMA=0`.

```text
# User mode
-march=rva23u64_zvl256b_zfbfmin_zvfbfmin_zvfbfwma_zvfh_zvbc_zvkng_zvknc_zfh_zbc_zbkb_zbkc_zbkx

# Supervisor mode, Clang
-march=rvb23s64_v_zvl256b_zfbfmin_zvfbfmin_zvfbfwma_zvfh_zvbb_zvbc_zvkng_zvknc_zfh_zbc_zbkb_zbkc_zbkx_smaia_ssaia_smstateen_ssstateen_ssnpm_supm_svvptc

# Supervisor mode, GCC
-march=rvb23s64_v_zvl256b_zfbfmin_zvfbfmin_zvfbfwma_zvfh_zvbc_zvkng_zvknc_zfh_zbc_zbkb_zbkc_zbkx_smaia_ssaia_smstateen_ssstateen_ssnpm_svvptc
```

The user compiler target is RVA23U64, which includes V, `Zvfhmin`, `Zvbb`,
`Zvkt`, `Zfhmin`, `Zfa`, `Zicond`, `Zimop`, `Zcmop`, `Zcb`, `Zawrs`,
`Zihintntl` and `Supm`. The suffixes add a VLEN of at least 256 bits
(`Zvl256b`, which VLEN 256 and 512 meet), BF16 conversions and widening
multiply-accumulate (`Zfbfmin`, `Zvfbfmin`, `Zvfbfwma`), vector half-precision
arithmetic (`Zvfh`), vector carry-less multiplication (`Zvbc`), the `Zvkng`
and `Zvknc` cryptography suites, scalar half-precision arithmetic (`Zfh`),
and scalar `Zbc`, `Zbkb`, `Zbkc` and `Zbkx`.

Supervisor mode builds on RVB23S64 because RVA23S64 requires the hypervisor
extension. FROST provides `senvcfg.PMM` (ignored in capability pointer mode) and
`sstateen0` through `sstateen3` (read-only zero without RVY; with RVY,
`sstateen0.TIDC` is writable while `mstateen0.TIDC` is set).
RVB23S64 leaves V, `Zvbb`, `Zfhmin`, `Supm`, `Ssnpm` and `Svvptc` optional.
The Clang string names five of these explicitly, with `Zfh` implying `Zfhmin`.
It also selects AIA (`Smaia`, `Ssaia`) and state enables (`Smstateen`,
`Ssstateen`). GCC 16's `rvb23s64` includes `Zfhmin`, `Zvfhmin`, `Zvbb` and
`Supm` beyond the profile. GCC rejects repeated extensions, so its string
leaves `Zvbb` and `Supm` out.

RVB23S64 also includes `Svpbmt`, which uses the uncached DDR alias on both the
X3 and the VCU118 (above 4 GiB on the VCU118's 2 GiB map). All three strings
require the vector unit. The X3 `--no-vector` build and scalar VCU118 build
use scalar targets.

## Architecture

```mermaid
flowchart LR
    Blocks[Block benches] --> RTL[Verilator RTL]
    Programs[Compiled applications] --> RTL
    ISA[ISA and torture cases] --> RTL
    RTL --> Checks[Assertions and directed checks]
    RTL --> UART[UART output]
    RTL --> Memory[Low-BRAM contents]
    UART --> Pass[Application pass/fail]
    UART --> Signatures[Signature comparison]
    Memory --> Signatures
    Spike[Committed Spike references] --> Signatures
    Engine[TestRIG instruction sequences] --> RTL
    Engine --> Sail[Sail RISC-V model]
    RTL --> Compare[Per-instruction comparison]
    Sail --> Compare
```

Most architecture tests compare signatures with committed Spike references.
The eight DDR misalignment tests use committed Sail results. Sv39, FLI.H
and Zcmop use target-specific expectations derived from the linked program
and architectural rules. The counted Zvk shards run Spike at the selected
vector length and check active instruction retirements.

## Directory Structure

| Path | Purpose |
|------|---------|
| `cocotb_tests/` | Block benches, directed CPU tests, application harness, TestRIG's RVFI-DII server |
| `models/` | Integer, floating-point, and memory models |
| `encoders/` | Instruction encoders and operation tables |
| `utils/` | Memory-access helpers, data types, struct packing, assertions |
| [`smp/model/`](smp/model/README.md) | Explicit-state model of the coherence protocol for two harts, and the replay of packet logs against it |
| [`testrig/`](testrig/README.md) | TestRIG support: RVFI-DII packets, the reset preamble, the Sail configuration, the A-extension test generator, and saved counterexamples |
| `config.py` | Constants (`XLEN=64`) and configurable DUT signal paths |
| `verification_types.py` | Shared `NewType` wrappers |

## Running Tests

```bash
./scripts/frost.py cocotb --list-tests                                      # every registered target
./scripts/frost.py cocotb directed_traps                                    # one target
./scripts/frost.py cocotb directed_atomics --testcase test_directed_lr_sc   # one test function
./scripts/frost.py cocotb hello_world                                       # an application, from BRAM
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb hello_world           # the same, from cached DDR
```

`TEST_REGISTRY` in `tests/test_run_cocotb.py` defines the targets. Always use
the wrapper, which cleans `tests/` and runs the pinned image. Running `make`
in `tests/` with no arguments runs the `directed_traps` suite. Pass a quoted
regex to `--testcase`. The runner anchors the regex at the end and sets
`COCOTB_TEST_FILTER`.
Targets with a fixed filter or seed reject conflicting selections. At least
one matching test must execute. The
[environment table](../tests/README.md#environment-and-output) lists the
cycle budgets and run counts for applications.

`frost_reset_release` checks the two `i_rst_n` reset synchronizers in the
default `frost` clock configuration. Both have three stages. The main-clock
path includes an output register and releases on the fourth rising edge.
The divided-clock path releases on the third rising edge. The first
divided-clock rise after `i_rst_n` is released occurs while main-clock reset
is asserted. The test checks the release edge and reset levels at both
outputs and at the reset ports of the CPU and memory subsystem, the MMIO
FIFOs, the UART transmitter and receiver, and both sides of the UART
clock-crossing FIFOs. The L2 monitor starts after the startup reset pipeline
settles (five divided-clock rising edges), while the platform and L2 array are
still in reset, and checks one complete initialization walk. BRAM firmware then
reports a cached load through the UART.

## Directed CPU tests

The directed suites drive instruction words into `cpu_tb`, the core with a
fetch driver and a data memory model, and check results by waiting on commit
events and reading the architectural register files through `DUTInterface`.
They follow the out-of-order core's own timing rather than fixed pipeline
offsets. (`cpu_tb` packs sequential 32-bit instruction words into 64-bit fetch
windows with `riscv_pkg::imem_make_sideband` metadata, serves single-word
short windows at 32-byte fetch-line ends when `o_fetch_need_word1` is low,
and holds an unclaimed window until `o_fetch_live_claim` or a redirect.)
`directed_traps` checks the fault PC, cause, handler entry and MRET recovery
for ECALL, EBREAK and each illegal encoding. For illegal instructions it
also checks the original word in `mtval`. The `compressed` random stream
checks both results of a packed pair in retirement order, including when
the two instructions write the same register. The riscv-torture suite
checks compiled random programs against Spike.

| CPU harness target | Status |
|--------------------|--------|
| `directed_traps`, `mops` | Run in CI |
| `directed_atomics`, `compressed` | Run by name in the manual Extended Cocotb job |

The following commands run the two WFI regressions, the `mideleg` write
followed by LR.D and MRET, interrupt priority after MTIP withdrawal and
the profiling check.

```bash
./scripts/frost.py cocotb directed_traps --testcase test_second_wfi_after_wake_keeps_its_pc
./scripts/frost.py cocotb directed_traps --testcase test_wfi_wake_survives_branch_recovery
./scripts/frost.py cocotb directed_traps --testcase test_mideleg_clear_traps_before_lr
./scripts/frost.py cocotb directed_traps --testcase test_withdrawn_mtip_keeps_m_ahead_of_s
./scripts/frost.py cocotb perf_csr_half --testcase test_profiling_sets_misa_x
```

| Component | Role |
|-----------|------|
| `TestState` | Register and PC state, counter shadows, LR/SC reservation, expected-store queue |
| `DUTInterface` | Signal access through `DUTSignalPaths` |
| Memory monitor | Checks each store's address, replicated beat and exact byte mask against the expected queue. The monitor leaves reads and reference memory updates to the driver |

`encoders/op_tables.py` pairs encoders with reference evaluators for
operations such as integer ALU instructions, loads and word AMOs. The store,
branch, jump and LR/SC tables contain encoders. The directed LR/SC bench
models reservation and writeback itself. Other suites cover supervisor
instructions. `TestConfig` in
`cocotb_tests/test_common.py` supplies the reset, clock, and coverage options.

## Directed timing and operand coverage

The following tests run with their existing suites. For example, run
`./scripts/frost.py cocotb perf_csr_half --testcase test_fp_csr_flag_edges --random-seed=1729`
to select one. Omit `--testcase` and its argument to include the other tests
in the suite. Use the seed from cocotb's “Seeding Python random module”
message for replay. Each test logs its derived seed and requires the
accepted and checked counts to match every planned case, including masked
and killed operations.

| Suite key | Test | Observations |
|-----------|------|--------------|
| `perf_csr_half` | `test_fp_csr_flag_edges` | Old value, delayed rd write and FP aliases before, on and after a flag pulse |
| `perf_csr_half` | `test_counter_edge_carries` | HPM3 overflow, inhibit, selector and flush edges, both half orders across snapshot generations |
| `compressed` | `test_csr_compressed_consumers` | Zicsr write intent, dependent compressed instructions and architectural readback |
| `compressed` | `test_unchanged_and_restoring_pairs` | Both retire slots and integer write ports for unchanged results, restoring pairs, hints and shift endpoints |
| `tomasulo_b2b_wakeup` | `test_wrap_recovery_wakeup` | Both CDB lanes, checkpoint restore, same-register rename at tag wrap and dependent issue |
| `int_muldiv_shim`, `int_muldiv_shim_full_width` | `test_exceptional_completion_races` | Exceptional and long divides aligned with multiply results, stalls and cancellation |
| `imsic_default`, `imsic`, `imsic_limits` | `test_winner_contention` | Winning bit across claims, pending writes, timed MSIs and threshold equality in each file |

The CSR harness can inject a vector completion alongside a write to
`frm` or `mscratch`. For `fflags` and `fcsr` the same-edge test probes
the scalar bypass at the CSR input. The CPU serializes those operations.
The counter test preloads the read-only profiling counter's live register
through the simulator before counting. All captures and half reads use the
CSR interface.

## Application bench

Most applications and the architecture-test, riscv-tests and torture
runners use `cocotb_tests/test_real_program.py`. It normally boots the
program `COCOTB_NUM_RUNS` times with a reset between runs. For each boot
the program must print a single terminal `<<PASS>>` after its checks.
The cycle count ends at that marker. The monitor watches another 10,000
CPU cycles and rejects further output except line endings. A `<<FAIL>>`
at any point through the drain or serial TX check fails the boot.

`hello_world` starts the same drain at its first greeting and may keep
printing. `uart_echo` uses an interactive exchange. CoreMark stops exactly
at the marker for comparison with the native simulator and requires its
validation report. For `print_clock_speed`, the exact frequency for
`FPGA_CPU_CLK_FREQ` must precede the success marker. `memerr_test` and
`ecc_scrub_test` require `<<EXPECT_FATAL>>`, the expected writeback error and a stopped CPU.
The `fatal_stop_irq` and `fatal_stop_irq_with_engine` tests each boot once per interrupt case.
SYSRESET and OpenSBI reboot tests use dedicated benches.

The shared bench checks the formatted lines from `call_stress` and the DBCN
message from `opensbi_smoke`. `hello_world_period` also checks the cycle
report and the spacing between greetings. `ns16550_test` and
`ns16550_irq_console_test` decode the full serial output and compare it with
the expected transcripts.

With the default shared clock, the run loop, divided-clock generator and
UART monitor wake on edges of the same clock. With `FROST_CPU_PERIOD_PS`
set, the run loop counts `i_cpu_clk` edges and the other two follow the
SoC clock `i_clk`. Opt-in diagnostics and some application drivers add
their own coroutines.

Verilator's evaluation of the model takes most of the simulation time.
cocotb's own clocks deposit their edges, and Verilator applies a deposit only
after the evaluation that opens the time step, so every clock edge would cost
an evaluation that changes nothing. After the first rising edge of each
clock, `start_clocks` writes the core and NIC clock edges without delay so
the first evaluation can take the edge. Selected applications hold the MAC clocks low to model operation without
a link clock. `hold_nic_without_mac_clocks` fails if they access the NIC's
registers. The architecture, riscv-tests ISA and
benchmark, and riscv-torture runners select this mode by default.
`FROST_NIC_MAC_CLOCKS=1` starts the MAC clocks for a comparison run.
The debug and BRAM-reload benches start their
core clock the same way and leave the MAC clocks off. These tests run under
`takes_last_edge`, so that the model takes the edge a test returns or fails in
before the simulation stops. The docstring of `start_clocks` gives the
conditions under which the simulation stays the same as with cocotb's clocks:
no combinational logic reads the simulation time or a sampled value, and no
timer callback reads a clock or changes an input at an edge time.

The TestRIG bench also holds the MAC clocks and clock-OK inputs low by
default. Its device accesses use the harness RAM, and `frost_rvfi_platform`
ties the NIC's AXI4-Lite register port low, so the bench passes no access
signals to `hold_nic_without_mac_clocks`. Loads and stores to
the RAM at addresses in the NIC's window are valid TestRIG stimuli. The same
environment override starts the MAC clocks in this bench.

## Extending the Framework

- Add encoder and evaluator pairs to `encoders/op_tables.py`.
- Add monitors as coroutines started by the test.
- In a whole-SoC bench that uses `start_clocks`, change inputs from
  clock-edge callbacks, not timers, and run the test under `takes_last_edge`
  (see [Application bench](#application-bench)).
- Before the first wait in a unit bench, call `start_clock_low(dut, period_ns)`
  from `cocotb_tests.clock_start` to hold `i_rst` high while starting `i_clk`
  low. Drive idle inputs, wait for the required rising edges under reset,
  then release reset. Pass the input levels by name for a different reset
  pin, a packed reset control, or a resetless unit's write inhibits. The
  CPU and memory units can check RVY state on the first rising edge, so
  their reset input must already be asserted on that edge. Keep the returned
  clock handle when a test stops and restarts it between scenarios.
  The fast clock startup check tracks direct `Clock` calls in cocotb benches.
  Record direct calls in `tests/cocotb_clock_allowlist.txt` when a bench needs
  a separate clock sequence. The first-slot BNE trap case uses
  `predict_fallthrough.vlt` to keep the fall-through partner across startup
  seeds. It checks a younger branch recovery while the refused instruction
  waits to retire.
- Override `DUTSignalPaths` for hierarchy differences instead of hardcoding
  paths in test logic.
- When a `frost`-toplevel bench reads or drives an internal RTL signal, list
  it in `hw/sim/frost_cocotb_visibility.vlt` (`public_flat_rd` or
  `public_flat_rw`) and check `pytest tests/test_frost_signal_visibility.py`.
- Keep shared constants in `config.py` and per-run behavior in `TestConfig`.
- Reuse CPU port layouts from `cocotb_tests/cpu_structs.py` and serialization
  helpers from `utils/packed_structs.py`; keep stimulus defaults in each bench.
- Register new benches in `TEST_REGISTRY` as described in the
  [test guide](../tests/README.md#adding-a-target). Give each exact key a
  [CI owner or a documented local reason](../tests/README.md#cocotb-registry-ownership).
  Keep the registered memory tier, filters and reset runs. Route expected
  failures through the diagnostic wrappers in `tests/ci_required.py`.
