# TestRIG

[TestRIG](https://github.com/CTSRD-CHERI/TestRIG) compares FROST with the
[Sail RISC-V model](https://github.com/riscv/sail-riscv), the executable
formal specification, one instruction at a time. Its verification engine,
QuickCheckVEngine, generates random instruction sequences from templates,
sends each sequence to two implementations over the RVFI-DII protocol, and
compares the trace of every retired instruction, including the destination
register and value, next PC, trap state and privilege mode. For scalar
stores the comparison includes the address, byte mask and data. The vector
comparison clears Sail's payload for nontrapping vector stores and checks
vector data through scalar destinations or memory readbacks in the trace.
By default it shrinks mismatches to short counterexamples.

Directed tests check the behavior their authors chose, and the torture suite
compares end states over a fixed corpus. TestRIG instead generates new
sequences on every run, reaches encodings and orderings that compilers and
directed tests do not produce, and judges each instruction against a
reference that FROST's authors did not write. It found the four
conformance bugs fixed for
[issue #58](https://github.com/twosigma/frost/issues/58).

| Path | Contents |
|------|----------|
| [`tests/test_testrig.py`](../../tests/test_testrig.py) | Runner: starts Sail, the simulation, and the engine |
| [`verif/cocotb_tests/test_rvfi_dii.py`](../cocotb_tests/test_rvfi_dii.py) | RVFI-DII server for the simulated SoC |
| [`hw/sim/frost_rvfi_dii.sv`](../../hw/sim/frost_rvfi_dii.sv) | Simulation-only harness: instruction injection, retirement records, device RAM |
| [`hw/sim/frost_rvfi_platform.sv`](../../hw/sim/frost_rvfi_platform.sv) | Simulation platform with a fixed-latency instruction injection interface and coherent caches |
| [`rvfi_dii.py`](rvfi_dii.py) | RVFI-DII packet formats |
| [`preamble.py`](preamble.py) | Instructions FROST runs after each reset, before a test |
| [`capabilities.py`](capabilities.py) | Seeded RV64Y bounds, tag, permission and sealing checks |
| [`atomics.py`](atomics.py) | Random A-extension tests (see [The A extension](#the-a-extension)) |
| [`fp_ext.py`](fp_ext.py) | Random scalar FP (F, D, Zfh, and Zfa) tests (see [Scalar floating point and Zcb](#scalar-floating-point-and-zcb)) |
| [`compressed_mops.py`](compressed_mops.py) | Random Zcb, Zcmop, Zimop, and Zihintntl tests (see [Scalar floating point and Zcb](#scalar-floating-point-and-zcb)) |
| [`mmu.py`](mmu.py) | Random Sv39 MMU, ASID, SFENCE.VMA, and Sstvala tests (see [Sv39 MMU, cache-block operations, and Sstvala](#sv39-mmu-cache-block-operations-and-sstvala)) |
| [`cmo.py`](cmo.py) | Random Zicbom, Zicboz, Zicbop, Zawrs, device-window, and Sstvala tests (see [Sv39 MMU, cache-block operations, and Sstvala](#sv39-mmu-cache-block-operations-and-sstvala)) |
| [`misaligned.py`](misaligned.py) | Directed misaligned load and store traces across widths, offsets, boundaries, and second-page faults (see [Misaligned loads and stores](#misaligned-loads-and-stores)) |
| [`page_transitions.py`](page_transitions.py), [`page_transitions_oracle.py`](page_transitions_oracle.py) | Directed Sv39 page-transition traces, and their expected values, reply checks and negative controls (see [Page transitions](#page-transitions)) |
| [`vector.py`](vector.py) | Random vector-instruction tests (see [The vector extension](#the-vector-extension)) |
| [`vector_campaign.py`](vector_campaign.py) | Seeded mixed vector, compressed and cache-block tests (see [Mixed random programs](#mixed-random-programs)) |
| [`vector_segments.py`](vector_segments.py) | Seeded deterministic generator for five segment memory matrix traces covering all 252 base-V segment encodings (`--vector-segments`) |
| [`sail_frost.json`](sail_frost.json) | FROST architectural settings with the development harness memory map |
| `sail_frost_vlen128.json`, `sail_frost_vlen256.json`, `sail_frost_vlen512.json` | Overlays on `sail_frost.json` that turn on the vector unit (`V`, `Zvfh`, `Zvfhmin`, `Zvfbfmin`, `Zvfbfwma`, `Zvbb`, `Zvbc`, `Zvkg`, `Zvkned`, `Zvknha`, `Zvknhb`, `Zvkt`) at one vector length; they differ only in `V.vlen_exp` |
| [`traces/`](traces/) | Saved counterexamples and directed traces, replayed in CI |
| [`traces/bitmanip_conditional.S`](traces/bitmanip_conditional.S) | All 40 RV64 Zba, Zbb and Zbs forms, six additional Zbkb and Zbkx forms and both Zicond operations. Each write has an explicit expected value. The trace keeps its entire setup when replaying a failure. |
| [`traces/capability_csrs.S`](traces/capability_csrs.S) | RV64Y reset, delegation, illegal-instruction traps and M/S/U access to instructions and `ddc` |
| [`traces/ssstateen.S`](traces/ssstateen.S) | Smstateen/Ssstateen reset, shared WARL fields and M/S/U access controls, with explicit expected-value and trap assertions |
| [`sscofpmf/controls.S`](sscofpmf/controls.S) | Deterministic Sscofpmf delegation, controls and implemented HPM aliases, replayed with `--sscofpmf` in CI |

Use `--zcb 50` for random Zcb, Zcmop, Zimop and Zihintntl traces
([`compressed_mops.py`](compressed_mops.py)). The generator uses full-width
operands and samples Zcb loads and stores on two cached-DDR bases, MOPs,
NTL hints, integer traffic and reserved neighbors. The directed trace
[`traces/zcb_zimop_zcmop_ntl.S`](traces/zcb_zimop_zcmop_ntl.S) covers the
full MOP list.

Scalar cryptography traces use `--crypto 50`. The generator supplies full-width
operands, source and destination aliases, dependencies, integer multiply and
divide traffic, taken branches, and environment calls. `--seed` makes these
traces reproducible. Besides carry-less multiplication they run XPERM4 and
XPERM8. The Sail configuration enables Zbc, Zbkc and Zbkx.

Smstateen and Ssstateen are enabled in the repository-owned Sail configuration.
The TestRIG projection disables H and the general CSR-indirection extensions.
Sail has no AIA model, and FROST implements the AIA subset of indirect CSRs.
The saved `traces/ssstateen.S` exercises the common fields with CSRIND read-only
zero on the Sail side. `ssstateen_test` checks the full FROST mask and AIA
controls. The pinned riscv-arch-test revision has no state-enable test sources.

## RV64Y register comparison

The scalar and vector suites use the same simulator. The runner checks the
ISA string for RV64Y and Zyhybrid with the selected configuration before
starting either implementation. The image combines
[upstream Sail RISC-V](https://github.com/riscv/sail-riscv/tree/23337e32c831e3cb569f5c3ffd7e3bfea1c62524)
with the [CHERI Alliance register operations](https://github.com/CHERI-Alliance/sail-riscv/tree/f76bb1985d22a779e1131002617d06ddb9cbee3b/model/cheri).
[`prepare_sail.py`](../../scripts/prepare_sail.py) connects those operations
to the integer register file and the CSR and privilege checks. The model
uses Integer Pointer Mode with the reset authority for data and instructions.
It covers `misa.Y`, the `menvcfg.Y` and `senvcfg.Y` gates, `mstateen0.TIDC`
and `sstateen0.TIDC`, the delegation mask and reads of `ddc`. The comparison
does not cover capability memory operations, mode changes, modifying `ddc`,
other capability CSRs, capability fault delivery or the eight Zba+Y
shift-add operations (`ysh1add` through `ysh4add.uw`). The mask test checks
writability of `medeleg` bits 36–32.

The comparison fixes two implementation choices in the RVY draft.
[`misa.Y` is WARL](https://github.com/riscv/riscv-cheri/blob/f24621e3/src/cheri/riscv-priv-integration.adoc#L140-L154)
and stays set here. The execution environment
[initializes `ddc`](https://github.com/riscv/riscv-cheri/blob/f24621e3/src/cheri/riscv-hybrid-integration.adoc#L219-L226)
to a tagged [root capability](https://github.com/riscv/riscv-cheri/blob/f24621e3/src/cheri/riscv-unpriv-integration.adoc#L572-L592)
with all permissions and a zero address. The
[lower privilege enable bits](https://github.com/riscv/riscv-cheri/blob/f24621e3/src/cheri/riscv-priv-integration.adoc#L938-L960)
reset clear. [`capability_csrs.S`](traces/capability_csrs.S) checks both
disabled traps, then retries the operations after setting the enable bits.

`--capabilities` builds each trace from a fresh read of `ddc` and initializes
every operand. The seed chooses registers, addresses, offsets and lengths.
The traces exercise all 24 register operations in the reference. They check
exact and rounded bounds at low and high addresses, alignment masks,
subsets and equality. They also clear single and combined permissions,
attempt to modify sealed capabilities, and try to recover a tag after setting
reserved metadata bits. `YMODEW` changes a register's mode field while the
executing code stays in Integer Pointer Mode.

RVFI-DII reports only the address part of a capability write. Subsequent
integer reads expose the tag, bounds, permissions, mode, type and raw
metadata to the comparison. Explicit assertions check expected results and
trap status. The generic coverage table in `coverage_stats.txt` groups
RVY opcodes under `Unknown`. The generated traces name each instruction
and its assertions.

## Running

The frost image provides Sail RISC-V 0.17.1-frost-rvy (`sail_riscv_sim`) and
`QCVEngine`. Run the commands below from the repository root. Keep the
default hybrid RVY core for both scalar and vector comparisons. If you set
`FROST_RVY=0` for other simulations, unset it first. The reference expects
RV64Y and Zyhybrid even for integer traces.

```bash
./scripts/frost.py run make -C tests clean
./scripts/frost.py run python3 tests/test_testrig.py                       # every default template, 50 tests each
./scripts/frost.py run python3 tests/test_testrig.py --include '^(mem|pte)$' --tests 500
./scripts/frost.py run python3 tests/test_testrig.py --trace verif/testrig/traces/access_fault_tval.S
./scripts/frost.py run python3 tests/test_testrig.py --trace-dir verif/testrig/traces
./scripts/frost.py run python3 tests/test_testrig.py --capabilities 20 --seed 42
./scripts/frost.py run python3 tests/test_testrig.py --atomics 200         # A-extension tests
./scripts/frost.py run python3 tests/test_testrig.py --mmu 40              # Sv39 MMU, ASID, and SFENCE.VMA tests
./scripts/frost.py run python3 tests/test_testrig.py --cmo 80              # CMO, prefetch, Zawrs, and Sstvala tests
./scripts/frost.py run python3 tests/test_testrig.py --fp-ext 60 --test-length 250  # Scalar FP (F, D, Zfh, and Zfa) tests
./scripts/frost.py run python3 tests/test_testrig.py --zcb 50              # Zcb, Zcmop, Zimop, and Zihintntl tests
./scripts/frost.py run python3 tests/test_testrig.py --wfi                 # Directed WFI waits, wakes, and traps
./scripts/frost.py run python3 tests/test_testrig.py --misaligned          # Directed misaligned loads, stores, and second-page faults
./scripts/frost.py run python3 tests/test_testrig.py --page-transitions    # Directed Sv39 remaps, refusals and retries
./scripts/frost.py run python3 tests/test_testrig.py --page-transition-controls  # Their negative controls
./scripts/frost.py run python3 tests/test_testrig.py --sscofpmf           # deterministic counter controls
./scripts/frost.py run python3 tests/test_testrig.py --vector 12 \
  --vector-source-widths --vector-directed --seed 42 --vlen 128
./scripts/frost.py run python3 tests/test_testrig.py --ddr-capacity-log2-bytes 37 --trace-dir verif/testrig/traces
```

`FROST_SAIL_RISCV_SIM` can select a wrapper that stays alive while it runs
Sail. The wrapper must forward `--print-isa-string` and `--rvfi-dii`.
The runner verifies that the listener belongs to the launched process
or one of its children and leaves the connection available to `QCVEngine`.

The TestRIG platform passes tag bits between its AXI bridge and the behavioral
DDR model on the sideband wires. Its entire DDR aperture is addressable.
In particular, the vector fault-only-first tests cross the 1 GiB aperture's
upper boundary at `0xc0000000`. A platform that stores tags in the upper
1/128 of DDR has a different boundary. TestRIG bypasses the hardware tag
controller, its DDR tag table and the PMA guard for that table.

The runner reuses a matching `rvfi_dii` build when available. Changes to
DDR capacity, VLEN or WFI timeout can select a different model or trigger a
clean rebuild. After model preparation the runner writes `sw.mem` and
`sw64.mem` before launching the simulation. These startup images live in
`FROST_COCOTB_WORK_DIR` for a parallel
worker, or `tests/` for a serial run, and each run removes only its own images.
Counterexamples go to
`tests/testrig_failures/`, and the simulation log, Sail's log, and the
engine's output (`engine.log`) and instruction coverage table go to
`tests/testrig_logs/`. A
generated Sail configuration in that log directory records the selected DDR
capacity. The runner gives the same setting to FROST's RTL and enables the
full-width sparse DDR simulation model; the default is 1 GiB. This is a
simulation model, not a physical DDR-controller test. A
counterexample file lists the sequence as `.4byte` words with both traces in
comments; `--trace` replays it, and editing the words is the quickest way to
narrow a bug down. `FROST_RVFI_DII_DEBUG=1` logs every record the harness
collects, preamble included.

A successful run ends with `TestRIG PASS: compared <traces> traces and
<instructions> instructions; expected at least <traces> traces and
<instructions> instructions; logs in <directory>`. The counts come from
the instruction requests and both implementations' RVFI replies. Version
negotiation, halt tokens, and FROST's reset preamble are excluded from the
instruction count. QuickCheck's completed size-zero cases count as traces;
the session must compare at least one instruction.
Every non-halt execution packet counts, including replies with the RVFI
`valid` byte clear. The transport carries the execution record for comparison;
that byte is not a filter for packet counts.

Set `FROST_TESTRIG_COVERAGE_FILE` to write a JSON summary of the FROST
version 2 execution replies alongside the engine's mnemonic table. Use a
distinct path for each run. The summary includes instruction lengths, trapping
opcodes and observed cause reads, plus vector configurations and instruction
forms split by SEW, LMUL, policy, encoded `vm` bit and trap or retirement.
The engine reports some instructions, including vector operations, as
`Unknown`. The reply counters bin vector instructions by their encoding.
Vector memory bins include the encoded EEW and addressing form. Vector
floating-point conversion and selected crypto forms include their subopcode.
Register-form `vsetvl` leaves the configuration unknown until an explicit
`vtype` read or another configuration instruction. A trap cause is counted only when
the next reply uses `csrr` to read the cause CSR for its privilege mode.
The interrupt-marker count describes the RVFI replies. The TestRIG fixture
suppresses interrupt delivery.

Empty runs fail with a nonzero exit status and a `TestRIG FAIL` line stating
what was expected and what was found. Replay requires an existing trace file,
or a directory containing `.S` files, including subdirectories. Every replay
file must contain at least one `.4byte` or `.2byte` instruction. All requested
traces and instructions must be compared, and each implementation must
return every injected instruction. Generated runs require the requested
number of tests for each selected template. The default scalar architecture
and filter require all 20 template names exactly once. Each block must
compare real instructions, though individual size-zero cases are allowed.
A filter or architecture that selects no runnable templates fails. FROST
and Sail must both exit cleanly after the engine disconnects. The runner
checks the fresh `frost.xml` for an executed `test_rvfi_dii` pass.
A failed peer or invalid report returns status 2, keeping it distinct
from the expected status 1 of an injected vector mismatch.
Explicit test counts and instruction
limits must be positive, including counts for every generator option.

Replay paths are relative to the command's working directory. The examples
above run from the repository root. For a direct invocation from `tests/`,
use `python3 test_testrig.py --trace-dir ../verif/testrig/traces`.

The runner selects the two loopback TCP ports while holding both probe
sockets open, then releases them for Sail and FROST to bind. This prevents
the OS from assigning the same ephemeral port to both implementations.

The NIC is instantiated with both MAC clocks and their clock-OK inputs
held low (`nic_mac_clocks=False` in the `rvfi_dii` registry entry).
Device loads and stores use the harness RAM. The NIC and DMA engine
AXI4-Lite request channels are tied low. Accesses to the harness RAM in the
NIC's window are allowed.
`FROST_NIC_MAC_CLOCKS=1` starts the MAC clocks for a comparison run.
The fixture uses `i_clk` for the CPU and SoC and requires
`ASYNC_CPU_CLOCK=0`. The independent CPU boundary belongs to the production
`platform_top` integration.

CI runs four scalar TestRIG shards, with at most two running at once on pushes.
Each draws its own 100 sequences per template, 20 RV64Y register tests,
200 A-extension tests, 40 Sv39 MMU tests, 80 CMO and Sstvala
tests, 60 scalar FP tests (`--fp-ext 60 --test-length 250`), and 50 Zcb, Zcmop,
Zimop, and Zihintntl tests (`--zcb 50 --test-length 200`). Shard 1 also replays
`verif/testrig/traces` and runs `--misaligned`, `--page-transitions`,
`--page-transition-controls`, `--crypto 50`, `--svinval 50`,
`--sscofpmf`, and `--wfi`; shard 3 runs the startup assertion controls
(`tests/random_start_sweep.py --require-controls`). Each job simulates
the SoC with its own DDR model timing (`FROST_DDR_MODEL_SEED`, see
[tests/README.md](../../tests/README.md#environment-and-output)).

| Option | Default | Meaning |
|--------|---------|---------|
| `--arch` | `rv64imfdcs_zicsr_zifencei` | Architecture the templates target (`rv64imafdcs_zicsr_zifencei` with `--atomics`, `--misaligned`, `--mmu` or `--cmo`; `rv64imafdcsv_zicsr_zifencei` with `--vector`, `--vector-segments` or `--vector-ext`) |
| `--tests` | 50 | Tests per template |
| `--ddr-capacity-log2-bytes` | 30 (1 GiB) | Set the DDR aperture for both FROST and Sail; accepted values 30–37 (1–128 GiB) |
| `--capabilities` | off | Replay this many RV64Y register traces |
| `--atomics` | off | Replay this many random A-extension tests instead of the templates |
| `--mmu` | off | Replay this many random Sv39 MMU, ASID, SFENCE.VMA, and Sstvala tests instead of the templates |
| `--cmo` | off | Replay this many random Zicbom, Zicboz, Zicbop, Zawrs, device-window, and Sstvala tests instead of the templates |
| `--wfi` | off | Replay directed WFI traces with a bounded DUT wait and Sail reply normalisation |
| `--crypto` | off | Replay this many scalar cryptography tests |
| `--zcb` | off | Replay this many Zcb, Zcmop, Zimop, and Zihintntl tests |
| `--fp-ext` | off | Replay this many scalar FP (F, D, Zfh, and Zfa) tests |
| `--svinval` | off | Replay this many random Svinval tests (`verif/testrig/svinval.py`) instead of the templates |
| `--page-transitions` | off | Replay the directed page-transition traces and check every reply on both sides (see [Page transitions](#page-transitions)) |
| `--page-transition-controls` | off | Alter one reply in each page-transition control and pass only if every one is rejected as designed |
| `--sscofpmf` | off | Replay the deterministic counter-control trace (`verif/testrig/sscofpmf/controls.S`); `--trace` overrides the trace path |
| `--vector` | off | Replay this many random vector-instruction tests on a core built with the vector unit (see [The vector extension](#the-vector-extension)) |
| `--vector-length` | 20 | Operation groups per generated vector trace |
| `--vector-source-widths` | off | Add the directed integer, FP and memory source-width traces to `--vector` |
| `--vector-directed` | off | Add the directed vector CSR, scalar-result, fractional LMUL, FP, cached DDR and uncached region memory traces to `--vector` |
| `--vector-segments` | off | Replay the five seeded generated segment traces from `verif/testrig/vector_segments.py` plus `verif/testrig/vector_segment.S` |
| `--vector-ext` | off | Replay the directed RVA23 vector extension traces |
| `--vlen` | 256 with `--production-pma`, otherwise 128 with `--vector` / `--vector-segments` / `--vector-ext` | Build FROST with the vector unit at this vector length (128, 256 or 512) and configure Sail to match. Set it for vector replays with `--trace` or `--trace-dir` unless `--production-pma` supplies the width. |
| `--seed` | random (fixed for `--vector-segments`) | Seed for `--atomics`, `--zcb`, `--fp-ext`, `--mmu`, `--cmo`, `--svinval`, `--crypto`, `--vector` and `--vector-segments`; the runner prints the one it used |
| `--test-length` | 200 | Template generator's `-L` setting. For `--zcb` it counts cases after setup. For `--mmu` and `--cmo` it sets a minimum instruction count. |
| `--include`, `--exclude` | see the runner | Template name regexes |
| `--csr-include` | see the runner | CSRs the templates may access |
| `--continue-on-fail` | off | Keep testing after a failure |
| `--no-shrink` | off | Report failures unshrunk |

## Instruction injection

TestRIG supplies instructions by position, not by address: the k-th
instruction to retire or trap must execute the k-th word of the sequence, at
whatever PC the architecture reaches. A branch to itself followed by an add
puts the branch and the add at the same address, one after the other.

The `rvfi_dii` system build defines `FROST_RVFI_DII` through
[`tests/test_run_cocotb.py`](../../tests/test_run_cocotb.py). The
`axi_behavioral_memory_dii` unit test also defines it to check memory reset.
The system build selects `frost_rvfi_platform` in place of `platform_top`.
This fixture enables `VARIABLE_UNCACHED=1`
on `cpu_ooo` and connects the CPU's uncached request/response interface to
`cpu_uncached_adapter` with `CACHE_NORMAL_MEMORY=0`, so the production
`CACHE_NORMAL_MEMORY` parameter is not passed to it and uncached stores launch
precisely at the ROB head. The CPU's uncached read-size output qualifies 32-bit
APLIC reads on the fixture's MMIO path.
The [CPU boundary tests](../../hw/rtl/cpu_top/README.md#verification) cover
the production AXI interface separately.

Cacheable data requests and page-table walks use the coherent hart cache and
shared home. Uncached data accesses pass through `cpu_uncached_adapter`: low
BRAM and device-quadrant accesses resolve locally, and Svpbmt NC/IO DDR alias
accesses enter the shared home through the DMA interconnect as single-beat
coherent AXI transfers at the real DDR address, matching `soc_top`. FENCE.I
drains committed stores, waits for instruction-copy writes, and invalidates L1I.
Cached LR/SC and AMO operations use
the CPU's protected atomic interface. The home serves the DMA ingress and
the vector unit's hart line client through its probe and completion channels.
The line client shares the home with the coherent hart cache and uses
source 0, class 3. The home routes grants and releases by message identity.
The fixture has four-way 4 KiB L1D and L1I caches and a four-way 16 KiB L2.
Whole-SoC program jobs also exercise the production cache capacities.
The retirement timeout bounds cache service, synchronization and recovery.
`FROST_RVFI_DII_HANG_CYCLES` sets the bound, which defaults to
100,000 cycles.

`frost_rvfi_dii.sv` replaces the low-BRAM
instruction memory, and every fetch goes through the low-BRAM presenter. It
answers each fetch window from a layout of the sequence: word r at address R,
the next word right after it, and so on, with C.NOP outside the layout. The
layout changes on the clock edge where the fetch PC loads a redirect from
`fetch_pc_decoupled`:

| Redirect | New layout starts at | With word |
|----------|----------------------|-----------|
| Reset | 0 | 0 |
| Trap, xRET, FENCE-class flush, commit-time misprediction recovery | the redirect target | the number of words already retired or trapped |
| Early misprediction recovery | the redirect target | one past the branch: retired count plus the branch's distance from the ROB head |
| PD redirect | the redirect target | one past the PD branch, found by its PC in the current layout |

This build disables fast-BTB steering and masks backing-BTB and ITTAGE hits
in PD. Bimodal and tagged direction predictions can still redirect through
PD and update the layout. Fetch follows the layout between redirects. A
window is computed from the layout current when it is presented, so a window
presented after a redirect belongs to the new path.

Each requested retirement, xRET, or exception produces one record: PC, next
PC, trap, privilege, the integer destination and its value (FP destinations are not
reported, as in Sail), and the physical address, mask and data of writes
through the store queue and the misaligned-access engine. CSR read values arrive through delayed write-back.
Cached vector stores use the hart line client. Uncached vector stores share
the scalar uncached data port. The runner clears Sail's memory payload for a
retiring vector store. The traces check the trap or verify the stored data
through later memory operations. The posted-store trace checks the next
vector load and checks pre-update words through AMO and LR results before
scalar loads verify the final contents. The instruction word records the consumed
stream word. The other fields expose injection errors. The
harness also checks its own assumptions and reports a violation as a
simulation failure.

The recorder stores the requested trace and one following event for its final
next PC. Filler retirement advances the instruction layout without consuming
record capacity. Completion waits for the requested stores and CSR read
values. The hang bound counts cycles without a requested retirement or a
store or CSR completion, including cycles that retire filler. The
`rvfi_recorder` unit bench checks delayed data, two-store retirement at the
capacity boundary, missing store completion, excessive capacity requests,
misaligned-access engine retirements, cross-page store reporting, second-part
faults, and pre-commit uncached stores with Svpbmt alias-bit stripping.
The bench also checks that filler completions cannot overwrite requested
records, that mixed-width redirects start on an instruction boundary and
that malformed event sequences set the expected sticky error flags.

The build differs from the production core in these ways, all for
simulation only:

- instruction access faults are dropped and page faults kept, because
  injected instructions need no memory and Sail checks only translation for
  them; this also drops the access fault of an instruction page-table walk
  that reads outside DDR, which the default templates never produce;
- misaligned loads and stores always enter the misaligned-access path
  regardless of `mtvec`; plain misaligned loads and stores to cached DDR
  execute in the misaligned-access engine (`MISALIGNED_HW=1`), while accesses
  to low BRAM, device RAM, and atomics raise the address-misaligned exception;
- Legal WFI completes at once with the default build. `--wfi` enables the
  ROB wait and a simulation-only wake timeout. All TestRIG modes suppress
  interrupt delivery to the trap unit.
- loads and stores to the MMIO, APLIC and IMSIC windows read and write a RAM
  instead of the devices; the PMA admits loads throughout all three windows,
  including the full 2 MiB IMSIC window, and rejects atomics and reservations;
- the secondary Ethernet and SPI outputs stay idle, with flash chip select
  inactive; `ENABLE_1G_ETH` does not instantiate board peripherals in this
  fixture;
- the DDR model, the low BRAM data copy, and the device RAM clear on every
  reset.

Every test starts with a reset and the [preamble](preamble.py), which zeroes
the registers, sets the CSRs whose reset values differ from Sail's, and lands
on 0x8000_0000 with `minstret` at zero. Its records are dropped.

## Matching Sail to FROST

The [non-H target](../README.md#non-h-rva23-target) supplies a production PMA
overlay. `--production-pma` selects it at 1 GiB and VLEN 256, enables
Ziccamoa/Ziccrse/Ssccptr, and separates private BRAM and devices from
coherent cached DDR. It still uses injected fetch and emulated devices;
production fetch, interrupt and cache tests remain necessary. The default
map retains the development harness semantics. Both maps allow scalar and
vector misalignment in cached DDR; `vector_misaligned_ddr.S`, included in
`--vector-directed`, checks an unaligned vector load and store across a sector
boundary and observes both results through integer reads.

`sail_frost.json` overrides Sail's default configuration where FROST makes a
different implementation choice:

| Setting | FROST |
|---------|-------|
| Extensions | RV64IMAFDC, B, Zfa, Zfh, Zfhmin, Zfbfmin, Zcb, Zcmop, Zihintntl, Zimop, Zicond, Zbc, Zbkb, Zbkc, Zbkx, Zkt, Zihintpause, Zicntr, Zihpm, Zic64b, Ziccif, Zicclsm, Zicboz, Zicbom, Zicbop, Zawrs, S, U, Sv39, Svade, Svinval, Svnapot, Svpbmt, Ssnpm, Svvptc, Sstc, Sscofpmf, Sscounterenw, Sstvala, Sstvecd; `misa` read-only. The comparison builds omit the custom profiling counters (`PERF_COUNTERS=0`), so `misa.X` is clear on both sides. |
| Memory regions | The development harness PMA map: low BRAM, MMIO, APLIC, IMSIC, and configurable DDR (1 GiB default), the only region page-table walks read |
| Physical addresses | Sail uses a 64-bit physical address setting. The Bare-mode FROST trace checks that an access beyond the configured memory map preserves the high address bits in `mtval`. |
| Misaligned accesses | Sv39 checks translation and permissions before PMA. Bare mode starts with PMA. Both checks take priority over scalar misalignment, including for atomics and builds with `MISALIGNED_HW=0`. The assist handles plain loads and stores to cached DDR (`Zicclsm` in `sail_frost.json`). Permitted misaligned accesses to low BRAM and device windows trap. Atomics bypass `ma_engine`. |
| `mtval` | The faulting instruction's bits for illegal instructions (Sstvala) |
| `mstatus.FS` | Dirty when an FP instruction raises a flag, even one already set |
| `mstatus.VS` | Read-only zero in the scalar fixture. The vector overlays allow all four VS states |
| HPM counters | Machine counters 3..10 have storage; random and saved traces keep their selectors disabled. User aliases 3..10 mirror machine storage; aliases 11..31 read zero in M-mode and trap below M-mode |
| Counter enables | `mcounteren`, `scounteren`: CY, TM, IR and HPM3..10; `mcountinhibit`: CY, IR and HPM3..10 |
| Delegation | `medeleg` mask `0x0000_001F_0000_B3FF` and `mideleg` mask `0x2222` |
| PMP | None |
| LR/SC | 32-byte reservation set, cancelled by a store or AMO from the hart to it and by xRET. See [The A extension](#the-a-extension) for trap and fence handling. |
| WFI | The default configuration completes legal WFI at once. Sail treats WFI as a nop in this configuration and skips the S-mode `mstatus.TW` check. The directed `--wfi` comparison checks legal M-mode and S-mode WFI, the S-mode TW trap, and the U-mode illegal-instruction trap |
| Zawrs | `wrs.nto` and `wrs.sto` complete at once. `wrs.nto` below M with `mstatus.TW` set raises an illegal-instruction trap. Sail's non-nop wait loop enters `Step_Waiting` in RVFI-DII mode with `pc_wdata = 0` and consumes an extra packet, so `sail_frost.json` sets `nto.is_nop` true. `zawrs_test` and `sstvala_test` cover the `mstatus.TW` traps on `wrs.nto` and `wfi`. |
| Sail's CLINT | At 0x2B6D_93F1_0000, outside FROST's map at an address random sequences do not form; Sail requires one for Zicntr |

The `--sscofpmf` replay checks `mideleg`'s full WARL mask and register and
immediate read-modify-write operations, `mhpmevent3..10` OF and inhibit fields
(keeping event selectors disabled), `scountovf`, machine counter storage and
user aliases 9/10. Default random generation can select `mideleg` and
`hpmcounter3..31` and leaves `mhpmevent3..10` out so event selectors stay
disabled. The pinned QuickCheckVEngine lacks a CSR table entry for
`scountovf` and labels its address `reserved`. The default CSR filter excludes
that label. Saved traces replay the CSR accesses encoded in their instructions.
The [Sscofpmf specification](https://docs.riscv.org/reference/isa/v20260120/priv/sscofpmf.html)
assigns local counter overflow interrupt number 13 and specifies that
`mideleg` controls its delegation to S-mode versus M-mode.

Replay a saved counterexample directly with `--trace <file>` (or
`--sscofpmf --trace <file>`); `--sscofpmf` cannot be combined with
`--trace-dir`, `--misaligned`, `--page-transitions`,
`--page-transition-controls`, `--atomics`, `--crypto`, `--zcb`, `--fp-ext`,
`--mmu`, `--cmo`, `--svinval`, `--vector`, `--vector-segments`, `--vector-ext`
or `--wfi`.

## What the comparison leaves out

The engine's default comparison skips source register values and load data;
a load is still checked through its destination register. The runner keeps
the templates and CSRs where FROST and Sail differ by design, or where the
result depends on timing, out of the default run:

| Left out | Why |
|----------|-----|
| `cycle`, `time`, `mcycle` | FROST counts clock cycles; Sail counts instructions |
| `mie`, `mip`, `sie`, `sip` | Sail takes an interrupt in place of an instruction, which the trace cannot express |
| `mtvec`, `stvec` | Reserved MODE values: FROST keeps the low bit, Sail keeps the old MODE |
| `mcause`, `scause` | The cause code is WLRL: FROST keeps any value written, Sail keeps the old value when the code is one it does not support |
| `mhpmevent3..10` | Implementation-defined fixed-event WARL selectors; leaving them untouched keeps counters disabled so `mhpmcounter3..31`, `hpmcounter3..31` and `scountovf` compare directly |
| Unnamed CSR addresses | Include FROST's custom profiling CSRs |
| The `atomic` and `memAmo` templates | They put traps between LR and SC (see [The A extension](#the-a-extension)); `--atomics` covers the A extension instead |
| `unstructured` template | Random 32-bit words reach custom CSRs and other implementation-defined encodings |
| QCVEngine CHERI templates | Unused. [`--capabilities`](#rv64y-register-comparison) generates RV64Y register instructions for Integer Pointer Mode |
| HPM event templates | Not applicable |
| Vector stores that trap part-way | Sail emits the last performed element's store fields on a trapping partial vector store while FROST's RVFI emits none (see [The vector extension](#the-vector-extension)) |

## Directed behavior

`menvcfg.FIOM` and `senvcfg.FIOM` are writable. FENCE orders I/O and memory
regardless of the predecessor and successor bits. `menvcfg.CBZE` and
`senvcfg.CBZE` are writable, and `cbo.zero` zeroes 64-byte blocks of low BRAM
and cached DDR, the regions `sail_frost.json` marks `supports_cbo_zero`.

An AMO write cancels the reservation on its 32-byte line. A branch recovered
at commit preserves the reservation. The directed traces
[`lrsc_amo.S`](traces/lrsc_amo.S) and [`lrsc_jump.S`](traces/lrsc_jump.S)
exercise both rules.

An LR launches at the ROB head after committed stores drain. The trace
[`lrsc_older_store.S`](traces/lrsc_older_store.S) retires six mapped device
stores and a store to the other word of the reserved doubleword before
each LR. It checks both LR values, both SC results, and the final BRAM
and device values.

## WFI

`--wfi` runs one reset-isolated trace per case in [`wfi.py`](wfi.py). Legal
WFI waits with no interrupt pending in M-mode with TW clear or set and in
S-mode with TW clear. A build-time timeout wakes those waits. The default
value of `FROST_RVFI_DII_WFI_TIMEOUT` is zero, which lets legal WFI complete
without waiting. `--wfi` builds the TestRIG simulation with a 4096-cycle
limit. With SSIP already pending, S-mode WFI completes without entering the
wait whether the corresponding `mie` bit is set or clear. With Sstc armed
and STIP initially clear, S-mode WFI enters the wait and wakes when STIP
pends. MIE and SIE stay clear. The S-mode TW trap and U-mode traps with TW
clear and set check `mcause`, `mepc`, and `mtval` in the handler.

Run `--wfi` again to reproduce a directed WFI failure. The case files and
their expected wait and wake observations are deterministic.

The Sail overlay sets `wfi_is_nop=false` and `max_time_to_wait=0`. A legal
WFI emits a wait entry and one synthetic completion. The S-mode TW trap
also uses that two-reply sequence. The Sail-side monitor folds the
completion's next PC and trap bit into the WFI reply and resends the
consumed instruction packet. Unexpected replies and a trace ending on a
waiting WFI fail the comparison. Zawrs uses the model's nop settings.
An interrupt taken by Sail from S-mode has the same `insn=0`, `trap=1`,
`intr=0` completion shape as a TW trap, so only the comparison with the
DUT detects the difference.

The engine compares the normalised WFI and the following instructions.
The DUT also records wait entry, one wake due to a pending source or the
timeout, and WFI retirement at or after wake. The check requires that no
younger instruction retire before WFI wakes and retires. `mip` and `sip`
readbacks, the wait length, the timer's exact expiry, wake from M-level
interrupt lines, interrupt delivery on wake, and the debug and single-step
wake paths are outside this comparison. SEIP and local counter-overflow
sources have no directed WFI cases.

## The A extension

FROST and Sail cancel an LR reservation on an SC, on the hart's own store or
AMO to the reserved 32-byte line, on xRET, and on reset.
[`lrsc_xret.S`](traces/lrsc_xret.S) checks a successful reservation followed by
the cancellation effects of MRET and SRET. QuickCheckVEngine's atomic
templates put traps and FENCE-class flushes between LR and SC. Those events
clear FROST's reservation and can leave Sail's reservation live. The default
template set omits those sequences. Use `--atomics N` to replay N tests
from [`atomics.py`](atomics.py).

The generator samples word and doubleword LR, SC and AMOs with random
`aq` and `rl` bits. It also draws loads, stores, integer operations,
branches, jumps, fences, `ecall` and faulting accesses, including misaligned
accesses, device accesses and unmapped addresses. Between
an LR and the SC that closes it go only operations that cannot trap or flush:
integer operations, branches, JAL and JALR, FENCE, another LR, and loads,
stores, and AMOs to valid aligned addresses, some to the reserved line.
The SC uses the last LR's exact address and width or a different 32-byte line.
The model matches SC by reservation set. FROST requires an
exact physical address and width match in both BRAM and DDR. Differing SC widths
and offsets within a reserved line are covered by the cache and full-CPU
atomic benches.
An LR outside such a window always faults, so no reservation is open where
a trap can happen. Base registers hold fixed addresses in DDR, low BRAM,
the device quadrant, and unmapped space, and only their setup writes them.
Each window and each setup is a `.noshrink` strand, which QuickCheckVEngine's shrinking leaves whole, so
a shrunk counterexample follows the same rules. The memory permissions come
from `sail_frost.json`.

The tests come from a seed: `--seed` repeats a run, and without it the runner
picks one and prints it. They are written to `tests/testrig_logs/atomics/`.

## Svinval

`--svinval N` mixes selective invalidations, live leaf remaps, privilege and
ASID switches, malformed SYSTEM instructions, and Sstc accesses. ASIDs 1 and
2 share one page-table root. Every remap orders the PTE store with
`sfence.w.inval`, invalidates both ASIDs with `sinval.vma`, and ends with
`sfence.inval.ir`. A selective invalidation for the current ASID is followed
by one for the other ASID, using the same VA filter. All four VA/ASID operand
forms remain exercised.

Invalidating only the current ASID lets either side keep the old mapping for
the other ASID until an invalidation covers it. Sail caches translations
in a 64-entry direct-mapped, ASID-tagged TLB that only `SFENCE.VMA` and
`SINVAL.VMA` flush. A later access in that other ASID can differ legally when
one side keeps the old mapping and the other walks the updated table. The
generator must invalidate every ASID that can use a remapped page, and a
`satp` write does not supply the missing ordering. See the [privileged specification, SFENCE.VMA and Svinval](https://docs.riscv.org/reference/isa/v20260120/priv/supervisor.html)
and the [original failure analysis](svinval_failure_20261129.txt).

Each generated trace is one `.noshrink` strand. Removing a fence, a PTE-value
instruction, or a privilege/ASID transition can invalidate the generator's
ordering guarantees. Register results, stores, next PCs, traps, and privilege
modes continue through the ordinary comparison. The ordered fault
trace checks both a full Svinval sequence and `sfence.vma`; socket controls
run the real comparison engine and require stale data or missing page faults
after either sequence to fail.

## Scalar floating point and Zcb

QuickCheckVEngine's `float`, `float64`, `double`, and `double64` templates
initialize FP registers to zero and do not emit Zfh or Zfa instructions.
Its `compressed` template does not emit Zcb, Zcmop, Zimop, or Zihintntl
encodings. `--fp-ext N` replays N tests from [`fp_ext.py`](fp_ext.py), and
`--zcb N` replays N tests from [`compressed_mops.py`](compressed_mops.py).

Each `--fp-ext` test sets `mstatus.FS` to Dirty and initializes a cached-DDR
base in `x9`. The generator draws F, D, Zfh and Zfa operations with
corner, subnormal, signed-zero, infinity, NaN and improperly NaN-boxed
operands and varies static and dynamic rounding. It also samples reserved
rounding modes, non-`rtz` `fcvtmod.w.d`, misaligned FP loads or stores, and
reserved half-precision encodings. The observation helper moves FP results to
integer registers with `fmv.x.d` to compare all 64 bits, including NaN boxing,
and reads and clears `fflags`. Aligned FP stores are checked by the RVFI
store record and an integer load. An optional misaligned store is emitted
without a separate readback.

Each `--zcb` test initializes `x1..x15` with corner and random 64-bit values
and places two 8-byte-aligned cached-DDR bases in `x8` and `x9`. The
generator samples RV64 Zcb loads, stores, unary transforms and `c.mul`. It also draws MOPs,
NTL hints, integer ALU operations and reserved neighbors that trap.

Scalar FP and Zcb exclusions in the Sail comparison:

| Exclusion | Reason |
|-----------|--------|
| FP destination register RVFI channel | `--fp-ext` observes each FP result in integer and memory records through `fmv.x.d`, `fflags`, and stores. |
| `fmvh.x.d` and `fmvp.d.x` | RV32-only Zfa double-precision register-pair moves do not apply on RV64 |

## Misaligned loads and stores

`--misaligned` replays five deterministic traces from
[`misaligned.py`](misaligned.py) covering plain misaligned loads and stores
executed by the misaligned-access engine (`MISALIGNED_HW=1`, `Zicclsm`) in
cached DDR and address-misaligned or access-fault traps outside cached DDR:

- Bare-mode integer loads and stores (`lh`, `lhu`, `lw`, `lwu`, `ld`, `sh`,
  `sw`, `sd`, plus `x0` destination and source) at every misaligned offset
  across 8-byte dword, 32-byte sector, 64-byte cache-line, and 4 KiB page
  boundaries, with aligned readbacks on both sides of each boundary.
- Bare-mode scalar FP (`flh`, `flw`, `fld`, `fsh`, `fsw`, `fsd`) and compressed
  (`c.lh`, `c.lhu`, `c.sh`, `c.lw`, `c.sw`, `c.ld`, `c.sd`, `c.fld`, `c.fsd`,
  `c.lwsp`, `c.ldsp`, `c.fldsp`, `c.swsp`, `c.sdsp`, `c.fsdsp`) misaligned
  loads and stores across those boundaries.
- Sv39 translated misaligned loads and stores across 8-byte, 32-byte, 64-byte,
  and 4 KiB page boundaries (including non-adjacent physical frames and a
  2 MiB superpage) in MPRV S, direct S, and direct U modes, plus `MXR=1` and
  Ssnpm 7-bit pointer masking.
- Sv39 cross-page misaligned loads faulting on the second page (invalid PTE,
  execute-only without `MXR`, user page without `SUM`, supervisor page in U
  mode, `A=0`, reserved `W=1/R=0`, non-canonical upper VA, and unmapped upper
  PA), in M mode and delegated to S mode, alongside first-page faults.
- Low BRAM, MMIO, APLIC, and IMSIC misaligned accesses and misaligned DDR
  atomics (causes 4 and 6), plus unmapped physical addresses (causes 5 and 7),
  in bare and Sv39 modes.

For a translated store crossing a 4 KiB page boundary, Sail splits the
access at the page boundary and reports the upper page's physical base, upper
byte mask, and shifted upper bytes in its single RVFI-DII store record; every
other store reports its starting physical address, full width mask, and
right-aligned data. `hw/sim/frost_rvfi_dii.sv` reports the same payload on the
engine's completion pulse, and the trace set reads back aligned dwords on both
sides of the boundary to verify both halves in memory.

Cases kept out of these traces because Sail cannot model FROST's rule:

| Omitted case | Reason |
|--------------|--------|
| Sv39 cross-page store faulting on the second page | FROST validates both pages before writing and reports `mem_wmask = 0`. Sail writes the lower page before translating the upper page and reports a nonzero `mem_wmask`. [`--page-transitions`](#page-transitions) replays `sd` with a separate check of each side. |
| Sv39 cross-page access in or into low BRAM or a device window | Sail splits at the 4 KiB page boundary before checking per-region `misaligned_exceptions`, allowing accesses with naturally aligned halves (`+0xFFF` for 2 bytes, `+0xFFE` for 4 bytes, `+0xFFC` for 8 bytes). An upper-page alignment trap reports the upper page base in Sail's `xtval`. FROST checks the whole access alignment and uses the original virtual address for an alignment trap. |
| Bare-mode misaligned access straddling the upper edge of DDR into unmapped space | FROST writes the upper sector base to `xtval` for the access fault. Sail writes the starting address. |
| Bare-mode misaligned access straddling the upper edge of low BRAM or a device window into unmapped space | FROST checks the lower part first and raises address-misaligned (4/6). Sail checks whole-range region containment first and raises access fault (5/7). |

## Page transitions

`--page-transitions` replays four deterministic Sv39 traces from
[`page_transitions.py`](page_transitions.py). Each changes a translation that
both implementations have already used, and orders the change with a fence
before the next access that could use it:

| Trace | Transition |
|-------|------------|
| `shared_tags` | A non-global leaf goes from frame A to B and back while ASIDs `0x001` and `0x101` share one root. Both tags read every mapping, and stores through each tag are read through the other tag and the physical address. The remaps use all four operand forms of `sfence.vma`, and of `sinval.vma` inside `sfence.w.inval` and `sfence.inval.ir`. |
| `execute_retry` | A readable leaf loses X. Fetches at `0x00605020` raise cause 12 under both tags while loads from it still succeed. After X is restored, `sret` returns to that PC and an injected marker retires there: `0x30100a13`, where the second refused fetch carried `0x20200a13`. |
| `gigapage_read_only` | A store to `0xc0300020` through a read-only 1 GiB leaf raises cause 15 and leaves memory unchanged. A store that another root permits is then read through the read-only leaf. A 1 GiB leaf with a misaligned PPN raises cause 13 on a load. |
| `split_store` | An `sd` across a page boundary faults on its upper page, for all seven splits. The 3+5 split meets an invalid, a read-only and a `D=0` leaf, and the others one of the three each. After the leaf is repaired, `sret` retries the store at the same PC. |

The runner checks each reply against
[`page_transitions_oracle.py`](page_transitions_oracle.py) on its way to the
engine: the PC, next PC, privilege and trap of every word, its instruction bits
unless the fetch faulted, and a literal value for every labelled read. Both
implementations must therefore match the expected values as well as each other.

At a `split_store` fault, FROST leaves the lower page intact. Sail commits
the lower-page write. The runner checks each side against its own lower image. Then,
in Sail's replies only, it clears the store fields of the trapping `sd` and
replaces the value read back from the lower page with FROST's. The retried
store must leave the same bytes on both sides, and those replies are not
changed.

`--page-transition-controls` replays five copies of these traces and alters one
reply in each:

| Control | Altered value | Rejected by |
|---------|---------------|-------------|
| `stale-tag` | FROST's read through the second tag returns the old frame | Reply check and engine |
| `fetch-cause` | FROST's `scause` is 13 instead of 12 | Reply check and engine |
| `refused-write` | FROST's memory holds the data of the refused store | Reply check and engine |
| `split-frost` | FROST has Sail's lower image | Reply check |
| `split-sail` | Sail has FROST's lower image | Reply check |

The run passes only if each control changed one correct reply, that reply is
the only one rejected, and the engine reports one mismatch for each of the
first three controls and none for the last two. It cannot see those two,
because it is given the replaced value.

Only the first replay of a trace on each side counts. The engine replays a
failing trace twice more to report it, and those replies cannot satisfy a check.
Both modes write `page_transitions.json` to the log directory after every check
has passed.

## The vector extension

QuickCheckVEngine has no vector templates, so `--vector N` replays N tests
from [`vector.py`](vector.py) as raw instruction words, as `--atomics` does.
It needs a core built with the vector unit, which the runner requests with
`-GVECTOR=1 -GVLEN=<--vlen> -GVECTOR_ADVERTISE=1`, and a Sail configuration
for the same length:
`sail_frost.json` with the matching `sail_frost_vlen*.json` overlay, which
turns V on, makes `misa.V` read-only, and lets `mstatus.VS` take all four
states.

Each test enables FS and VS, seeds v0 with a mixed mask, fills v1..v31
with distinct values, clears `vxrm` and `vxsat`, runs random
integer vector operations (arithmetic, logic, shifts, saturation,
multiplication, division and slides) under random SEW, LMUL and AVL values
with tail- and mask-undisturbed policies, and then reads the state out.
Agnostic elements may legally differ between implementations. The test
initializes the vector state after the preamble
because Sail does not reset the vector registers and the first `vsetvli` must
use a non-`x0` AVL while `vtype.vill` is set; both implementations execute it.
The read-out first reads `vl` and `vtype`, then moves every 64-bit element of
v0..v31 into a scalar register with `vmv.x.s` and an in-place `vslidedown.vi`
by one, then reads `vxsat` and `vlenb`. These moves expose the vector
register image in RVFI-DII integer destinations. FROST's trace has no load
data field and the runner clears Sail's vector store payload for comparison.
The setup and the read-out are `.noshrink` strands. The setup also initializes a full-width `.vx`
scalar independently of AVL. Masked arithmetic excludes v0 as data and as
the destination. Reserved aliases are covered by the source-width probes.

The `--vector-source-widths` option adds directed integer, floating-point and
memory traces to the same replay. They check reserved source overlaps and
legal controls. The memory trace checks traps before an access.
[Integer](vector_source_widths_integer.S) · [Floating point](vector_source_widths_fp.S)
· [Memory](vector_source_widths_memory.S)

The `--vector-directed` option replays 32 directed base-V and Zfa traces (the
directed segment trace `vector_segment.S` runs with `--vector-segments`):

| Trace | Instruction family and coverage |
|-------|---------------------------------|
| [`vector_state_results.S`](vector_state_results.S) | `misa.V`, `misa.Y`, tag preservation on a trap and clearing on integer writeback, vector CSRs, `mstatus.VS`, `vsetivli`, `vsetvl`, `vcpop.m`, `vfirst.m`, `vfmv.f.s`, and selected trap outcomes |
| [`vector_fractional_lmul.S`](vector_fractional_lmul.S) | `vl`/`vtype` and arithmetic at `e8/mf8`, `e16/mf4`, and `e32/mf2`, widening, `tu`/`ta`/`ma` readouts, and illegal `e64/mf2` and `e32/mf8` `vill` recovery |
| [`vector_fp_results_flags.S`](vector_fp_results_flags.S) | Single- and double-precision vector add, multiply, and divide results, canonical NaN, all five `fflags`, and masked sNaN flag suppression |
| [`vector_fli_h.S`](vector_fli_h.S) | All 32 Zfa `fli.h` encodings with `mstatus.VS = Off`, NaN-boxing, `frm` independence, `mstatus.FS` dirtying, and nonzero `funct3` / `FS = Off` traps |
| [`vector_fma.S`](vector_fma.S) | Single-width FP32/FP64 vector-vector and vector-scalar FMA single rounding, `RNE`/`RUP` rounding, masked `0 * inf` flag suppression, and canonical NaN |
| [`vector_fp_compare.S`](vector_fp_compare.S) | FP32/FP64 vector-vector and vector-scalar comparisons via mask readback, qNaN/sNaN flags, and masked NaN suppression |
| [`vector_fp_convert.S`](vector_fp_convert.S) | FP/integer and widening/narrowing FP conversions, rounding modes including round-to-odd narrowing, overflow, and mask-undisturbed NaN handling |
| [`vector_cached_load.S`](vector_cached_load.S), [`vector_cached_store.S`](vector_cached_store.S) | Aligned cached-DDR vector loads and stores with scalar initialization and readback |
| [`vector_misaligned_ddr.S`](vector_misaligned_ddr.S) | An unaligned cached-DDR vector load and store across a sector boundary, with both results observed through integer reads |
| [`vector_unit_stride.S`](vector_unit_stride.S) | Aligned cached-DDR unit-stride loads/stores (`e8..e64`, masked/unmasked) and mask transfers (`vlm.v`, `vsm.v`), fractional/multi-register EMUL, page crossings, and scalar store readbacks |
| [`vector_strided.S`](vector_strided.S) | Aligned cached-DDR strided loads/stores (`e8..e64`) with positive, negative, and zero strides, masked/unmasked transfers, page crossings, and scalar store readbacks |
| [`vector_indexed.S`](vector_indexed.S) | Aligned cached-DDR unordered and ordered indexed loads/stores (`8..64`-bit indices), cross-width EMUL, duplicate-index ordering, in-place gathers, page crossings, and scalar store readbacks |
| [`vector_segment.S`](vector_segment.S) | Runs in `--vector-segments`: aligned cached-DDR unit-stride (`vlseg`/`vsseg`) and strided (`vlsseg`/`vssseg`) segment transfers for `nf = 2..8` across `e8..e64`, masked/unmasked, page crossings, and scalar store readbacks |
| [`vector_fof.S`](vector_fof.S) | Aligned `vle{8,16,32,64}ff.v` loads at the `0xC0000000` cached-DDR upper boundary: later-element `vl` trimming, masked fault preservation, and element-0 traps |
| [`vector_vstart_resume.S`](vector_vstart_resume.S) | Nonzero-`vstart` resumption across strided, indexed (including in-place `vd == vs2`), and segment loads and stores, plus fault-only-first loads. Checks cover prestart preservation, `vstart >= vl`, fault-only-first trimming at `i > vstart` and `i == vstart`, fault-triggered resumption, and scalar store readbacks |
| [`vector_uncached.S`](vector_uncached.S) | Uncached vector loads and stores across low BRAM, MMIO, APLIC, and IMSIC windows (unit-stride `e8..e64`, masked, mask `vlm`/`vsm`, whole-register under `vill`, strided, ordered and unordered indexed, mixed DDR/BRAM/MMIO/APLIC gather, unit-stride and strided segments, fault-only-first trimming at `0x40000` and `0x40031000`, alignment and unmapped PMA faults, partial element-1 `vstart` traps, nonzero-`vstart` resume, and scalar store readbacks) |
| [`vector_scalar_nc_io_order.S`](vector_scalar_nc_io_order.S) | Retired cached vector stores followed immediately by scalar NC/IO loads and stores, without an intervening fence or CSR write, with scalar and vector-store value readbacks. This trace's Sv39 NC/IO mappings use the fixture's device shadow RAM. The separate [`svpbmt_nc_io_order.S`](traces/svpbmt_nc_io_order.S) trace exercises DDR aliases and low BRAM |
| [`vector_page_reuse.S`](vector_page_reuse.S) | Aligned translated strided, indexed and segment vector loads whose element runs reuse earlier page translations, with scalar lane readbacks: one page, two-field segments crossing and sharing pages, two pages alternating, a third indexed segment whose first page replaces the entry its second page reads, an invalid PTE made valid by a store without a fence and retried from `vstart`, a store trapping after write permission is removed, a user-mode load of a supervisor page after supervisor ones, elements alternating with an NC page, and loads faulting on a noncanonical second or first page whose 27-bit page number an earlier segment or element translated |
| [`vector_posted_order.S`](vector_posted_order.S) | Retired cached vector memory operations that the memory unit may overlap, each followed at once by the next without a fence: a load of the bytes a store just wrote, into another register; a store over the bytes a load just read; two stores with different byte masks in one sector; a cached store followed by an uncached vector load and store; a cached store before a fence; and a cached store followed by an AMO and an LR/SC pair on its bytes. Every stored word is read back and every loaded word is stored again and read back |
| [`vector_prepare_pte_order.S`](vector_prepare_pte_order.S) | A cached vector store makes an invalid Sv39 leaf valid immediately before a translated vector load, without a fence or CSR write; complete PTE, dependent/independent arithmetic, and cached-to-uncached fallback values have scalar readbacks |
| [`vector_int_compare.S`](vector_int_compare.S) | Vector, scalar, and immediate integer comparisons at `SEW = 32` and `64`, mask-undisturbed preservation, and signed/unsigned ordering |
| [`vector_int_widen_narrow.S`](vector_int_widen_narrow.S) | Widening add/sub/mul/macc, `vzext`/`vsext`, narrowing right shifts, shift-amount masking, legal overlaps, and illegal width/LMUL traps |
| [`vector_fixed_point.S`](vector_fixed_point.S) | Saturating add/sub, averaging add/sub, `vsmul`, scaling shifts, and narrowing clips across all four `vxrm` modes, sticky `vxsat`, and overlap traps |
| [`vector_fp_single.S`](vector_fp_single.S) | Single-width FP32/FP64 add/sub/rsub/mul/div/rdiv/sqrt/rec7/rsqrt7, min/max, sign injection, `vfclass.v`, merge, and scalar-vector moves across all five `frm` modes, `fflags`, NaN-boxing, and traps |
| [`vector_whole_reg.S`](vector_whole_reg.S) | All 16 whole-register loads (`vl{1,2,4,8}re{8,16,32,64}`) and 4 stores (`vs{1,2,4,8}r.v`), `vill`/`vl` independence, page crossings, `vstart` fault resumption, scalar store readbacks, and illegal traps |
| [`vector_fp_widen.S`](vector_fp_widen.S) | All 18 FP32-to-FP64 widening add/sub/mul/FMA encodings across all five `frm` modes, subnormals, overflow, NaN-boxing, overlaps, and traps |
| [`vector_permutes.S`](vector_permutes.S) | `vslideup`/`vslidedown`, `vslide1*`/`vfslide1*`, `vrgather`/`vrgatherei16`, `vcompress.vm`, and `vmv{1,2,4,8}r.v`, out-of-range zeroing, masks, overlaps, and traps |
| [`vector_reductions.S`](vector_reductions.S) | All 16 base-V single-width and widening integer and FP reductions across all five `frm` modes, ordered FP summation, masked identities, `vl == 0`, overlaps, and traps |
| [`vector_carry_borrow.S`](vector_carry_borrow.S) | All 15 base-V `vadc`/`vmadc`/`vsbc`/`vmsbc` encodings across `e8..e64`, carry/borrow propagation, multi-limb chains, `tu`/`ta`, overlaps, and traps |
| [`vector_mask_ops.S`](vector_mask_ops.S) | All 15 base-V mask-register operations (eight logical ops, `vcpop.m`, `vfirst.m`, `vmsbf.m`, `vmsof.m`, `vmsif.m`, `viota.m`, `vid.v`), multi-block masks, overlaps, and traps |
| [`vector_int_mul_add.S`](vector_int_mul_add.S) | All 8 base-V integer multiply-add encodings (`vmacc`, `vnmsac`, `vmadd`, `vnmsub` in `.vv`/`.vx`) across `e8..e64`, wraparound, masks, overlaps, and traps |
| [`vector_int_vx_merge.S`](vector_int_vx_merge.S) | The remaining 18 base-V single-width integer encodings (16 `.vx` ALU/mul/div/rem forms plus `vmerge.vvm` and `vmerge.vxm`) across `e8..e64`, division corners, masks, overlaps, and traps |

The carry/borrow and mask traces compare illegal-instruction traps for
`vmadc` and `vmsbc` whose mask destination overlaps an upper register of
a multi-register source group. They also cover `viota.m` whose source mask
occupies an upper register of the destination group.

Additional vector-extension behaviors are not compared against Sail:

- `Zvkt` data-independent execution timing: Sail is an instruction-level
  functional model and has no cycle counts, so TestRIG cannot observe timing.
  The [relational execution proofs](../../formal/operand_independence.md)
  check completion and handshakes for independent operands, including FP
  slide-one and off-head VMV.X.S, at VLEN 128/256/512. Directed comparisons also run outside TestRIG in
  `vec_integer_exec_v{128,256,512}`
  (`verif/cocotb_tests/vector/test_vec_integer_exec.py:zvkt_arithmetic_latency`),
  `vec_crypto_exec_v{128,256,512}`
  (`verif/cocotb_tests/vector/test_vec_crypto_exec.py:crypto_families`), and
  the `vec_int_lane` and `vec_mul_lane` unit benches.
- `Zvbc` (`vclmul`/`vclmulh`) with nonzero `vstart > 0` and `OP-VE` crypto
  instructions with `vstart >= vl` (for example `vstart == vl == 4`).
  Sail traps these as permitted by RVV 1.0. FROST supports element
  restart on `Zvbc` and empty group restarts on `OP-VE`. Legal `OP-VE`
  restarts with `vstart < vl` (`vstart == 4, vl == 8`) are compared in
  TestRIG; the excluded `vstart` cases are covered outside TestRIG by
  `vec_crypto_exec_test_v{128,256,512}` (`sw/apps/vec_crypto_exec_test/main.c`),
  `vec_crypto_exec_v{128,256,512}`
  (`verif/cocotb_tests/vector/test_vec_crypto_exec.py`), and
  `tests/test_vector_legality_reference.py --forms crypto`.
- Vector stores that trap part-way (after performing one or more elements):
  `verif/testrig/run_stats.py` clears Sail's memory payload only for retiring
  (`trap == 0`) vector stores. On a trapping partial vector store, Sail
  emits the last performed element's store fields while FROST's RVFI emits
  none, so TestRIG cannot check vector stores that trap part-way. These cases
  are covered outside TestRIG by `vec_vstart_irq_test_v{128,256,512}`
  (`sw/apps/vec_vstart_irq_test/main.c`) and `vec_debug_partial`
  (`verif/cocotb_tests/vector/test_vec_debug_partial.py`).

The `--vector-ext` option replays eight directed RVA23 vector extension traces:

| Trace | Extension and coverage |
|-------|------------------------|
| [`vector_zvfhmin.S`](vector_zvfhmin.S) | Both Zvfhmin FP16/FP32 conversions (`vfwcvt.f.f.v`, `vfncvt.f.f.w`) and all 6 base-V `SEW = 16` int16/FP32 conversions. Covers all five `frm` modes for `vfncvt.f.f.w`, plus subnormals, overflow, NaNs, scalar `Zfhmin` NaN-boxing, and traps |
| [`vector_zvbb.S`](vector_zvbb.S) | All 16 Zvbb/Zvkb mnemonics (17 encoding slots: `vandn`, `vbrev8`, `vrev8`, `vbrev`, `vclz`, `vctz`, `vcpop.v`, `vrol`, `vror`, `vwsll`) across `e8..e64`, shift/rotate masking, `imm[5] = 1`, overlaps, and traps |
| [`vector_zvbc_zvkned_zvkg.S`](vector_zvbc_zvkned_zvkg.S) | All 4 Zvbc (`vclmul`/`vclmulh`), 11 Zvkned AES-128/256, and 2 Zvkg GHASH encodings, FIPS-197 and NIST GCM vectors, `vstart = 4 < vl = 8` group restarts, and `OP-VE`/EGW traps |
| [`vector_zvknhb.S`](vector_zvknhb.S) | All 3 Zvknhb SHA-2 encodings (`vsha2ms.vv`, `vsha2cl.vv`, `vsha2ch.vv`) for SHA-256 (`SEW = 32`) and SHA-512 (`SEW = 64`), FIPS-180-4 vectors, `vstart = 4` restarts, and overlap and element-group width traps, including `vl = 0` |
| [`vector_zvfh_arith_fma.S`](vector_zvfh_arith_fma.S) | 29 Zvfh `SEW = 16` modes: 13 arithmetic/div/sqrt/rec7/rsqrt7 encodings and all 16 single-width FMA encodings across all five `frm` modes, FP16 subnormals, canonical NaN, `fflags`, masks, and traps |
| [`vector_zvfh_cmp_misc_red.S`](vector_zvfh_cmp_misc_red.S) | 33 Zvfh `SEW = 16` modes: 17 min/max/sgnj/class/merge/move/slide1, 10 comparison, and 6 reduction encodings across all 10 `vfclass.v` classes, NaN-boxing, `frm` modes, and traps |
| [`vector_zvfh_widen.S`](vector_zvfh_widen.S) | All 18 Zvfh FP16-to-FP32 widening add/sub/mul/FMA modes, with all five `frm` modes for operations that round, plus subnormals, NaN-boxing, masks, overlaps, and traps |
| [`vector_zvfh_cvt.S`](vector_zvfh_cvt.S) | 19 Zvfh conversion modes, with 13 at `SEW = 16` (including `vfncvt.rod.f.f.w`) and all 6 `SEW = 8` int8/FP16 modes. Covers all five `frm` modes for conversions that use dynamic rounding, plus round-to-odd, saturation, masks, and traps |

On main pushes and pull requests labelled `run-ci`, CI runs three vector
TestRIG shards (`core`, `segment` and `ext`) at each of VLEN 128, 256 and 512,
sharing one prebuilt simulator per vector length. On `main`, a shard with
unchanged inputs [reuses its last pass](../../tests/README.md#reusing-simulation-results).
The `core` shard replays
12 generated traces of 20 operation groups from seed 42, the source-width
traces and the directed
state, fractional LMUL, FP, cached DDR, uncached region, integer comparison, widening and
narrowing integer, fixed-point, single-width FP, whole-register memory,
widening FP, permute, reduction, carry/borrow, mask-register, integer
multiply-add and integer scalar/merge traces. The `segment` shard runs
`--vector-segments`, which generates five traces at CI time from the seeded
deterministic generator [`vector_segments.py`](vector_segments.py) (default
seed `0x5e600013`, with per-file SHA-256 digests pinned in
`tests/test_testrig_vector.py`) alongside the directed
[`vector_segment.S`](vector_segment.S) trace. Together those six segment
traces cover all 252 base-V segment load and store encodings (`vlseg`,
`vsseg`, `vlsseg`, `vssseg`, `vluxseg`, `vloxseg`, `vsuxseg`, `vsoxseg` and
`vlseg*ff` across `nf = 2..8` and 8/16/32/64-bit widths), segment field
ordering independent of `SEW`, masked/unmasked execution (`tu`/`mu` and
`ta`/`ma`), `vl == 0` and `VLMAX`, immediate scalar readbacks for every
stored byte, fault-only-first `vl` trimming across element 0 versus later
elements and mid-segment boundaries, non-fault-only-first `vstart` fault
reporting and resumption, and `nf * EMUL <= 8`, register-wrap, indexed
`vd`-group overlap, masked `v0`, alignment and `vill` traps. Together, `core`
and `segment` retire all 627 base-V machine encodings. The `ext` shard runs
`--vector-ext`, replaying all eight RVA23 vector extension traces
(`vector_zvfhmin.S`, `vector_zvbb.S`, `vector_zvbc_zvkned_zvkg.S`,
`vector_zvknhb.S`, `vector_zvfh_arith_fma.S`, `vector_zvfh_cmp_misc_red.S`,
`vector_zvfh_widen.S` and `vector_zvfh_cvt.S`, with `Zvfhmin`, `Zvfh`,
`Zvbb`, `Zvbc`, `Zvkg`, `Zvkned`, `Zvknha`, `Zvknhb` and `Zvkt` enabled in
`sail_frost_vlen*.json`). The [CI workflow](../../.github/workflows/ci.yml)
sets the vector TestRIG job timeout. The `core` shard allows 55 minutes for
replay and 50 minutes for VLEN
128 result controls, the `segment` shard allows 30 minutes for replay and 15
minutes for result controls, and the `ext` shard allows 16 minutes for replay
and 11 minutes for result controls. Both
implementations must return every planned trace and instruction. The
VLEN 128 `core`, `segment` and `ext` shards each reuse their simulator to flip one
bit in a FROST integer destination in each control replay. The `core` shard
checks `vmv.x.s` for integer
source widths, fractional LMUL, base FP results, fused multiply-add, FP
conversions, unit-stride memory, strided memory, indexed memory,
fault-only-first loads, integer comparisons, widening and
narrowing integer operations, fixed-point operations, single-width FP
operations, whole-register memory, widening FP, permute, reduction,
carry/borrow, mask-register, integer multiply-add and integer scalar/merge
operations, and checks `vcpop.m` for state and scalar results and FP
comparisons. The `segment` shard checks `vmv.x.s` for both the directed
segment trace (`segment`) and field 1 of the generated unit-stride segment
control load (`segment-matrix`). The `ext` shard checks `vmv.x.s` for all
eight extension traces (`zvfhmin`, `zvbb`, `zvbc-zvkned-zvkg`, `zvknhb`,
`zvfh-arith`, `zvfh-misc-red`, `zvfh-widen` and `zvfh-cvt`). TestRIG must report
each destination value mismatch.

The unit tests in `tests/test_testrig_vector.py` check the replay inputs
and match generated words against the assembler. They validate the Sail
configurations and use two Sail instances to check trace agreement at each
vector length and sensitivity to a width difference.

## Mixed random programs

`tests/testrig_campaign.py` generates seeded programs and replays them with
TestRIG. The default is one group from each family per trace, in shuffled
order. The groups mix FP16 arithmetic, scalar and vector BF16
conversions, BF16 widening MACs, vector crypto instructions, strided loads
and unit-stride stores, Zcb and Zcmop, cache-block operations, and precise
exceptions.
The generator varies group size, including fractional LMUL, active length,
masking, operand values and FP rounding modes. Undisturbed results are
read back across the whole destination group. Agnostic FP16 readback stores
only defined elements into initialized memory, including the undisturbed
tail under a masked `tu,ma` operation. The engine compares the accrued FP
flags. Trace assertions check `vl` and the cause and value of planned exceptions.

```bash
./scripts/frost.py run make -C tests clean
FROST_RANDOM_START_SEED=start-256 FROST_DDR_MODEL_SEED=ddr-256 \
  ./scripts/frost.py run python3 tests/testrig_campaign.py \
    --seed 42 --vlen 256 --memory ddr --tests 128 --groups 7 \
    --log-dir tests/testrig_logs/campaign-ddr
```

Select VLEN 128, 256 or 512. Use `--memory bram` for low on-chip BRAM
data addresses and `--memory ddr` for cacheable DDR data addresses. Both
use the TestRIG injection fixture. Choose a log directory without an
`inputs` subdirectory. The runner writes the inputs, `execution_coverage.json`,
the engine's mnemonic table and any counterexamples there. Replay with
`tests/test_testrig.py --trace <file> --vlen <bits>` and the original
`FROST_RANDOM_START_SEED` and `FROST_DDR_MODEL_SEED`. Use `--trace-dir <dir>`
to replay the entire corpus.

The standard Sail vector overlays enable vector BF16. The BF16 MAC cases keep
wide destinations separate from narrow sources. The `.vf` operands include
finite values, infinity and both quiet and signaling NaNs.
Cryptographic instructions use the functional comparison with legal
element groups. Tests for execution timing are listed above. A faulting
`cbo.zero` fits the Sail recorder's protocol. Successful block zeroing
uses the standalone Zicboz tests. The Zvvm matrix and packed byte dot
instructions use the scalar oracles in `vec_matrix_test` and
`vec_dot4_test`. Timer interrupt delivery and restart are checked by the
standalone programs.

The mixed memory faults occur at element zero at `0x40000`. The directed
vector tests cover partial faults, nonzero `vstart`, `vxsat` and source
register preservation. The mixed cache-block cases compare retirement
and following load values.

## Sv39 MMU, cache-block operations, and Sstvala

QuickCheckVEngine's default `pte` and `csr` templates run in M-mode, write only
zero to `satp.ASID`, emit only the global `sfence.vma x0, x0` form, and do not
emit Zicbom, Zicboz, `prefetch.w`, or Zawrs encodings. `--mmu N` replays N
tests from [`mmu.py`](mmu.py), and `--cmo N` replays N tests from
[`cmo.py`](cmo.py).

Each MMU test builds two Sv39 page-table hierarchies in cached DDR with 4 KiB
pages, 2 MiB megapages, 1 GiB gigapages, global leaves, non-leaf global
pointers, negative canonical upper-half virtual addresses and mapped device
pages. Across tests, the generator exercises faulting PTEs
(`V=0`, `A=0`, `D=0`, `U=1` under `SUM=0`/`1`, `X`-only under
`MXR=0`/`1`, reserved `W=1,R=0` and bit-54 PTEs, misaligned superpages,
non-leaf `D/A/U`, non-leaf pointers outside cached DDR, and unmapped or
out-of-range leaf PPNs), non-canonical virtual addresses, and the `mstatus.TVM`
and `mstatus.TSR` trap-intercept bits. Strands run across M (`MPRV=1`), S
and U modes, delegate traps selectively to S-mode, and read `mtval`/`stval`,
`mepc`/`sepc` and `mcause`/`scause` into integer registers. Every test
includes an ASID switch without `SFENCE.VMA` while spilling the L1 DTLB into
the S1 4 KiB cache and L2 TLB, a PTE mutation and fault strands. Across tests
the generator varies the fence forms (`(x0, x0)`, `(va, x0)`, `(x0, asid)`
and `(va, asid)`) and can switch roots and wrap the 32-entry superpage side
array. An Svvptc strand retries the access before issuing a fence.

Each CMO test includes setup, Bare and translated CMO strands, and draws
from the Zawrs and Sstvala fault catalog. The generator varies `menvcfg` and `senvcfg`
settings, including reserved `CBIE` legalization. Its strands sample
`cbo.clean`, `cbo.flush`, `cbo.inval` and prefetch hints with stores to
cached DDR, low BRAM and the device window. They also sample `wfi`,
`wrs.sto`, `wrs.nto` and traps where the trace checks `mtval` or `stval`.

Every strand in `mmu.py` and `cmo.py` is marked `.noshrink`, so
QuickCheckVEngine does not shrink counterexamples below whole strands. At the
end of a `--mmu` or `--cmo` run, the runner checks each strand's RVFI record
slice for the expected privilege mode, predicted trap or retirement, exception
cause, and fault-value CSR readback. It prints the per-strand-kind table and
fails on a missed predicted trap or an emitted strand kind that never reaches
its target behavior. With at least 11 MMU tests or 6 CMO tests, it also
requires every strand kind in the corresponding catalog to reach its target.

Several architectural and harness rules keep the comparison deterministic:

- A leading `cbo.inval` in a cached store/load sequence is preceded by
  `cbo.clean`. FROST also executes every permitted `cbo.inval` as `cbo.flush`
  while keeping `CBIE=11` readback, so dirty data are never discarded and both
  implementations agree on post-invalidation values (the home's raw
  `InvalBlock` discard path stays tested by the standalone cache unit benches
  and formal proofs). On systems with a coherent DDR cache, CPU and device
  accesses to DDR share L2. Non-cacheable and I/O reads of DDR can still hit
  there.
- Sail caches translations in a 64-entry direct-mapped, ASID-tagged TLB
  that only `SFENCE.VMA` and `SINVAL.VMA` flush, whereas FROST caches
  translations across its L1 ITLB, L1 DTLB, 256-entry S1 4 KiB data cache,
  2,048-entry L2 TLB, superpage array, and walk cache; without a covering
  invalidation, either side may legally keep an old mapping. Each non-zero ASID
  binds to one root table, valid-PTE edits pair with
  a matching `SFENCE.VMA`, and `Svvptc` invalid-to-valid upgrades install the
  leaf in the fault handler and drain committed stores via `mret` or `sret`
  without a fence.
- When a 32-bit instruction straddles a page boundary onto an unmapped second
  page, FROST writes `PC + 2` to `xtval` while Sail's `rvfi_fetch` passes
  `PC` in `F_Error(e, PC)`. Those strands compare `xepc` and `xcause` and clear
  `xtval`; 16-bit parcels at `0xFFE` followed by a fault at `0x1000` compare
  `xtval` directly.
- Sail's RVFI-DII write recorder asserts a 16-byte maximum write width
  (`core/rvfi_dii.sail`), so retiring a 64-byte `cbo.zero` aborts Sail.
  `cmo.py` exercises `cbo.zero` across `CBZE` privilege gates and Bare and Sv39
  access and page faults; retiring 64-byte zeroing is checked by the Zicboz
  cocotb benches.
- Under Sv39, both FROST and Sail translate scalar accesses before reporting
  misalignment, including atomics and builds without the misaligned-access
  engine. Translated strands place alignment checks on valid pages.

## Saved counterexamples

`traces/` holds directed regression sequences, one per file. The first of
CI's TestRIG jobs replays all of them before its random run.

| Trace | Checks |
|-------|--------|
| [`access_fault_tval.S`](traces/access_fault_tval.S) | Access faults on loads, stores, AMOs and LR write the faulting address to `mtval`, including Bare and Sv39 stores into a device-quadrant gap |
| [`cbo_pending_stores.S`](traces/cbo_pending_stores.S) | `cbo.clean`, `cbo.flush`, `cbo.inval` (including S/U `CBIE=01` and `CBIE=11` flush-on-inval and an S-mode CBIE=00 trap), and Sail-comparable faulting `cbo.zero` paths on lines with pending cached-DDR stores, plus low-BRAM `cbo.inval`, a device-window faulting `cbo.zero`, and an unmapped-PA faulting `cbo.zero` after a pending cached-DDR store |
| [`clint_window_load.S`](traces/clint_window_load.S) | A load just below 2^35 faults at the 1 GiB default and reaches DDR with a 64 GiB configuration; Sail relocates its CLINT above the physical map in both configurations |
| [`envcfg_fiom.S`](traces/envcfg_fiom.S) | `menvcfg.FIOM`, `senvcfg.FIOM` and both CBZE bits are writable |
| [`fence_r0.S`](traces/fence_r0.S) | `fence r,0` retires |
| [`fp_csr_fs.S`](traces/fp_csr_fs.S) | Pure reads of `fflags`, `frm` and `fcsr` preserve Initial and Clean FS, and writes set FS to Dirty even when the value is unchanged |
| [`hpm_counters.S`](traces/hpm_counters.S) | Writable machine counter 3, zero-only machine counter/selector 31, and user alias 11 (M-mode zero read and write trap) |
| [`imsic_window_load.S`](traces/imsic_window_load.S) | An aligned doubleword load in the IMSIC window reaches the TestRIG device RAM without an access fault |
| [`instret_nops.S`](traces/instret_nops.S) | NOP and C.NOP count in `minstret` |
| [`lr_reserved_rs2.S`](traces/lr_reserved_rs2.S) | Reserved `LR.W`/`LR.D` encodings with nonzero `rs2` trap as illegal without creating a reservation; legal `rs2 = 0` forms still pair with `SC` |
| [`lrsc_amo.S`](traces/lrsc_amo.S) | AMOs to the first two doublewords of the reserved line cancel the reservation; an AMO to the next line preserves it |
| [`lrsc_jump.S`](traces/lrsc_jump.S) | A JAL, JALR, or taken branch between LR and SC keeps the reservation |
| [`lrsc_older_store.S`](traces/lrsc_older_store.S) | Mapped device stores and an adjacent BRAM store precede LR/SC at both word positions. Checks retirement, both SC statuses, and BRAM and device readbacks |
| [`pte_nonleaf_dau.S`](traces/pte_nonleaf_dau.S) | A non-leaf PTE with D, A, or U set raises a page fault |
| [`pte_store_load.S`](traces/pte_store_load.S) | PTE stores followed by translated loads across ordered remaps (all four `sfence.vma` forms, full Svinval across both shared-root ASIDs, delayed-data stores, non-leaf and 2 MiB superpage updates, Svvptc invalid-to-valid via `mret`, and valid-to-invalid / read-only faults) and unordered valid-to-valid remaps (no fence, partial Svinval, single-ASID invalidation, and global-leaf ASID-only fence) |
| [`scalar_bf16_rounding.S`](traces/scalar_bf16_rounding.S) | A scalar BF16 halfway conversion under immediate RNE and dynamic RMM checks boxed results, NX and exact widening |
| [`svinval_sstc.S`](traces/svinval_sstc.S) | Svinval encodings, `mstatus.TVM`/U-mode legality, reserved `SYSTEM` `funct3=000` fields, and Sstc `stimecmp` gating across `menvcfg.STCE` and `mcounteren.TM` |
| [`svinval_shared_root.S`](traces/svinval_shared_root.S) | Shared leaf remaps invalidate both ASIDs before switching back; preserves the original seed-1885204601 test with the missing invalidations added |
| [`svinval_ordered_faults.S`](traces/svinval_ordered_faults.S) | Warm a valid translation, clear its PTE, and require a load page fault after a full Svinval sequence or selective `sfence.vma` |
| [`svpbmt_nc_io_order.S`](traces/svpbmt_nc_io_order.S) | Spec-ordered scalar Svpbmt NC and IO loads and stores after cached PMA stores to the same physical 4 KiB page, 2 MiB megapage, 1 GiB gigapage, and low-BRAM page across M (`MPRV=S`), S, and U modes |
| [`svpbmt_pbmte.S`](traces/svpbmt_pbmte.S) | PBMTE readback and PBMT page faults (`svpbmt_nc_io_order.S` checks the spec-ordered NC and IO data path) |
| [`svnapot_leaf.S`](traces/svnapot_leaf.S) | A 64 KiB NAPOT leaf (N, PPN[3:0] = 1000) translates two of its pages with PPN[3:0] = VA[15:12]; N with another PPN[3:0], in a 2 MiB leaf or in a pointer is a page fault |
| [`ssu64xl_uxl.S`](traces/ssu64xl_uxl.S) | `mstatus.UXL`/`SXL` and `sstatus.UXL` read 2 and keep 2 when written with 3, 0 and 1 (UXLEN is 64) |
| [`ssnpm_pmm.S`](traces/ssnpm_pmm.S) | `senvcfg.PMM` WARL (01 keeps the old value); with MPRV and MPP = U, tagged loads, stores and AMOs under Bare (PMLEN 16 and 7) and Sv39, masked faults with the transformed `mtval`, and no masking with MXR set or PMM = 00 |
| [`sstvala_illegal.S`](traces/sstvala_illegal.S) | Illegal 32-bit and 16-bit instructions write their instruction bits to `mtval` |
| [`va_alias_store_load.S`](traces/va_alias_store_load.S) | Stores through one VA and loads through another mapping the same physical page across distinct page colors, delayed-data and delayed-address stores, mixed widths, cross-line and cross-page misaligned accesses, negative canonical VAs, 4 KiB/2 MiB aliases, cross-ASID switches, low BRAM, and S/U transitions |
| [`zawrs_ops.S`](traces/zawrs_ops.S) | `wrs.sto` and `wrs.nto` retire in M, S, and U modes and preserve an active `LR.D` reservation |
| [`zcb_zimop_zcmop_ntl.S`](traces/zcb_zimop_zcmop_ntl.S) | Zcb, Zcmop, Zimop, and Zihintntl encodings in M-mode compared with Sail, plus reserved neighboring encodings that stay illegal |
| [`zicbom_ops.S`](traces/zicbom_ops.S) | `cbo.clean`, `cbo.flush`, and `cbo.inval` across cached DDR, low BRAM, device windows, and unmapped addresses, with `CBIE`/`CBCFE` WARL checks |
