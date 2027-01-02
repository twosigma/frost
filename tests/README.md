# Test Infrastructure

The scripts in this directory run every FROST regression: cocotb simulations
of RTL blocks, the CPU, and whole programs under Verilator; the
riscv-arch-test, riscv-tests, and torture suites against reference results;
Yosys synthesis; and SymbiYosys proofs. The `test_*.py` runners in the table
support pytest. Run `test_vector_reference.py`, `test_fplat_probe.py`, and
`test_yosys_equivalence.py` with `./scripts/frost.py run pytest tests/<file> -v`.
The other listed `test_*.py` runners also have command-line entry points.
Other test modules cover the repository's scripts and tooling (see
[Fast checks](#fast-checks)).
Run the tests from the repository root through the pinned `frost` image
(see [tooling setup](../docs/tooling.md)). The AXI checker four-state
cases use [host Icarus Verilog](#ci-integration). For native Vivado
builds and FPGA regression, see the
[FPGA guide](../fpga/README.md#hardware-regression).

| Runner | Checks |
|--------|--------|
| [`test_run_cocotb.py`](#test_run_cocotbpy) | Block benches, directed CPU tests, and applications in simulation |
| [`test_arch_compliance.py`](#test_arch_compliancepy) | Architecture signatures against Spike, Sail and X3 expectations |
| [`test_riscv_tests.py`](#test_riscv_testspy) | riscv-tests ISA suites and benchmarks |
| [`test_riscv_vector_tests.py`](#test_riscv_vector_testspy) | Generated, self-checking vector instruction tests (riscv-vector-tests) on Spike or the simulated core |
| [`test_vector_reference.py`](#test_vector_referencepy) | The vector bring-up programs on Spike at three vector lengths |
| [`test_fplat_probe.py`](test_fplat_probe.py) | Scalar FP target links and LP64D callee-saved registers across the throughput loops on Spike |
| [`test_riscv_torture.py`](#test_riscv_torturepy) | Random RV64IMAFDC programs against Spike references |
| [`test_testrig.py`](#test_testrigpy) | Random instruction sequences against the Sail RISC-V model, one instruction at a time (TestRIG) |
| [`test_run_yosys.py`](#test_run_yosyspy) | Portable and Xilinx synthesis |
| [`test_yosys_equivalence.py`](#test_yosys_equivalencepy) | Portable and yosys-slang equivalence |
| [`yosys_slang_equiv.py`](#automatic-frontend-equivalence) | Changed-module and weekly complete frontend comparison in measured, memory-bounded shards |
| [`test_run_formal.py`](#test_run_formalpy) | Formal proofs |
| [`net10g/`](net10g/README.md) | Standalone Ethernet MAC/PCS simulation and synthesis |

The cocotb benches, models, and monitors themselves live in
[`verif/`](../verif/README.md).

The `axil_reg_bridge` unit bench covers register writes at every strobe
value, read-pair alignment throughout its window, independent AW/W timing,
concurrent reads and writes, response backpressure, and reset cancellation.
Each byte offset sees delays of zero through three cycles. The AXI4-Lite
peer checks for withdrawn, changed and duplicate responses between accesses
as well as during them.
With both responses accepted immediately, `continuous_writes_allow_pending_read`
checks that one write wins, the waiting read is accepted on cycle 6, and
all 1,024 writes complete.
The `soc_axil` bench and its asynchronous variants check that only aligned
word reads can claim an APLIC interrupt and only aligned word writes with
the matching local byte strobes can change its configuration.
The `soc_axil` bench drives the CPU-facing SoC AXI port to check both
register banks, ignored partial wide stores, error responses, CPU
backpressure, subsystem reset during reads and writes, and instruction-mirror
coherence when a Debug-Mode store's write address is accepted during an
instruction read and its write data arrives after a core reset clears Debug
Mode. The bench also checks the no-reset case and runs both cases with an
asynchronous CPU clock in `soc_axil_async_7000`. A common-clock case changes
Debug Mode in both directions while AWVALID is stalled. The mode on the
first AWVALID cycle determines whether the store pushes a mirror and
updates the instruction copy. On common and independent clocks, the
bench writes every bit of the 32-bit MSIP word through each alias. It
checks that the other alias returns only bit 0 and that the same bit
reaches the hart. Its common-clock
`timer_alias_atomic_rollover` case holds R and B over low-word carries,
compares loads with the value at read capture, counts timer write pulses
and checks half writes at carry and a high/low/high retry. Both `soc_axil` and
`soc_axil_no_cached_tier` check the NIC-access guard.
`soc_axil_no_cached_tier` also builds the hang report
(`ENABLE_HANG_TRIAGE=1`), and `core_reset_triage_report` resets the core on
each edge of its first bytes and checks which bytes reach the UART. The
standalone `hang_triage` test checks every byte of two reports with UART
stalls, including the saved timer and PC fields, the live histogram and
the delay before a second snapshot. One case retires the last second-slot
instruction on the same edge as a console write. The
`axi_register_slice` and `axil_register_slice` benches check full-rate
streaming, stalls and reset clearing across all five channels, and
`soc_ext_plugins` and `soc_ext_axil_bram` exercise `EXT_DMA_PORTS`,
`EXTERNAL_MAC` and `EXT_AXIL_WINDOW` on `soc_top`. Both require CPU and external read
address handshakes before reset, one OKAY response with all eight bytes zero,
and a successful readback after reset.

With RVY, `soc_bram_tags` checks the registered requests from both data
RAM ports. It queues a same-granule read behind a capability store and a
byte overwrite, then stalls each response to check the tag and bytes
together. `soc_bram_tags_split_clock` checks the sweep across clock domains.

`soc_vcu118` checks both NIC windows, flash transfers and executable SRAM.
It drives all five interrupt sources through the SoC, including each input
to shared source 2 and a stalled DDR error. It checks direct claims in the
supervisor APLIC, switches to MSI with the same five active levels, and
checks identities, order and selective rearming.

`soc_axil` and its asynchronous variants check byte and halfword timer
stores across the CLINT and native aliases, tick and compare timing,
atomic 64-bit `o_cpu_mtime` snapshots and sign-boundary MTIP updates, and
narrow stores to the local, memory-error, DMA and NIC registers. The
common-clock rollover case also clocks the debug writer through reset so
earlier mirror completions cannot leak into the timer test.

The same targets cover the UART and MMIO FIFOs, which keep their contents
through a core reset. `core_reset_input_reads` and `core_reset_output_writes`
move the reset one SoC clock at a time across UART, RBR, FCR and FIFO
accesses. They require quiet strobes during core reset and intact unread
input after it. A strobe that registers before the edge that raises
`rst_core` must complete. With a 1300 ps CPU clock this includes a read that
executes after the CPU has entered reset. `core_reset_held_reads` blocks a
read behind a DDR address, releases it in each cycle around the end of
reset, and checks that only a read issued after reset takes the input or
acknowledges a BREAK. With separate clocks it repeats this with the CPU
clock stopped during the reset pulse.
`sysreset_keeps_input` checks type-ahead across SYSRESET.
`cold_start_strobes` sets every strobe register before the first clock edge.
`short_reset_slice_writer` pulses the external reset for one clock at each
phase of the divided clock with a tagged store queued behind a DDR write. It
releases the store on each clock around the reset, and on a common clock until
the slice writer has restarted. A store cancelled by the reset must return
SLVERR. Any other must reach the instruction copy before its OKAY.

The standalone `axil_checker` bench drives the AXI4-Lite checker directly.
Its five legal traces cover independent AW and W acceptance, B and R
backpressure after accepted requests, a stalled AR, and reset while all five
channels are held. Unit Tests A runs all five traces. The matched assertion
probes drop VALID while stalled or flip one payload field on the accepting
edge. The wrapper requires the exact channel diagnostic from `axil_checker.sv`
after the selected pin change. Run the legal traces and the assertion probes
locally with these selections.

```bash
./scripts/frost.py cocotb axil_checker
./scripts/frost.py run pytest tests/test_frost_signal_visibility.py -k axil_checker -v
```

Select a single probe with a node ID such as
`tests/test_frost_signal_visibility.py::test_axil_checker_rejects_held_change[aw.addr]`.
The wrapper sets `FROST_AXIL_CHECKER_VIOLATION` to that `channel.field` and
runs the `axil_checker_violation` registry entry in a fresh simulation. The
required `negative` CI job runs all 14 probes. Fast Python checks the wrapper's
diagnostic matching.

`trap_unit` checks steady MTIP under alternating MEIP and delegated
STI, SSI and LCOFI under alternating SEIP. The withdrawal cases check
that commit stays closed and that a head exception or xRET cannot pass
the interrupt during the one-cycle retry. They check the surviving
timer's cause and PC on the next cycle, including MTI over delegated
SSIP. Other cases alternate higher-priority levels in opposite phases,
restore withdrawn levels during repeated retries and vary the arrival
of MTIP relative to an armed STI and a head ECALL. When MTIP first rises
on the STI take edge, the test keeps STIP asserted with SIE clear. It
checks the two commit holds and MTI entry at the S handler PC four
cycles after STI. The vectored-entry test checks both targets for every
cause, including a carry out of the low four word-address bits. Another
case holds SEIP through a store drain, then checks both destinations
and the save and return strobes when SEIP persists or drops as an
xRET starts. A data-fault boundary test arbitrates sampled interrupts
against held exceptions across store drain, checking pointer-masking
sign/zero extension and trap return.
When the last source in a retry set drops, a timer sampled during the
retry must beat a returning external interrupt. The test checks the
commit hold, destination, cause and vector for both trap targets.

The `mops` bench executes every Zimop and Zcmop variant in M, S and U modes,
checks dependent consumers and unchanged register, CSR and memory state, and
checks the original compressed encoding in `mtval` for reserved neighbors.
It also runs uncontended LR.D/SC.D retry loops with each native and
compressed NTL hint immediately before the SC, alongside NOP controls.
The decompressor bench compares all 65,536 inputs with a specification oracle
and the Python predecode mirror.

The `ssstateen_test` application checks all eight Smstateen/Ssstateen CSRs
in M, S and U, every WARL bit, reset, all write forms, independent SE gates,
AIA selector permissions, absent H/high halves and denied-write effects.
Run it with `./scripts/frost.py cocotb ssstateen_test`. CI includes it in
the Interrupts shard for both memory tiers and in the DDR toggle partition.

`cpu_top_writethrough` also checks the registered branch pairing rule.
`link_and_fallthrough_pair_shadow` puts a conditional fall-through
between linking jumps. It checks the exact retired PCs across the two
redirects while dispatch checks the queue decision against both packets.

The `cpu_top_writethrough` interrupt suite checks SSI after an older store
drains, retained SEI and newly eligible STI at SRET or SIE enable, MSI ahead
of a queued WFI or misaligned LR.D, and M-mode counter overflow taking
priority over SSI at Sstc timer rollover. The tests check saved trap state,
retirement and handler-visible values.

The `timer_interrupt_arrival_sweep` case runs in `cpu_top_writethrough`.
It samples MTIP on every cycle from eight before to 24 after the
predecessor's reference retirement, then either holds MTIP through trap
entry or withdraws it after two edges. The uncached SC case keeps the
LR/ADDI/SC sequence adjacent. Arrival sweeps for the cached store and
destructive MMIO load span a full write buffer draining to empty, and
the CSR write runs with one older store. A bounded store-credit stall
creates the backlog while all AXI responses remain live. Each run
checks the retirement-derived `mepc`, timer `mcause`, bounded trap or
withdrawal progress, and exactly-once memory and CSR effects.

`./scripts/frost.py cocotb cpu_top_vec_ff_irq` also exercises these
interrupt and debug boundaries at VLEN 256. Use `--testcase` to select a
case, including its parameter suffix or a matching regular expression.

| Case | Checks |
| --- | --- |
| `single_step_vector_store_before_uncached_amo` | A stepped vector store drains with a disjoint uncached AMO at the ROB head. Both the vector interlock and the backend hold block issue. Debug saves the AMO PC and the AMO executes once after DRET. |
| `timer_during_uncached_amo` | MTIP arrives during the AMO read, write or retirement, alone or with haltreq. The AMO retires once. A simultaneous halt wins and the pending timer takes after DRET. |
| `timer_wake_uncached_amo` | MTIP wakes WFI and defers the following AMO. A sustained request saves the AMO PC. Withdrawal releases the same ROB entry without a flush. |
| `delegated_interrupt_during_fetch_stall` | Delegated SEIP and STIP each save the first S-mode PC while AXI holds its fetch address. SRET restores S-mode execution at that PC. |
| `timer_at_full_l1d_store_buffer` | MTIP arrives at a fence with all eight L1D store records occupied. The test checks the retirement hold through drain, ten distinct store installs and readback after MRET. |

Run `./scripts/frost.py cocotb control_hazard_storm` for three VLEN 256
checks on `cpu_top` with cached DDR and hardware misaligned accesses.

- HPM3 counts cycles with committed stores pending. Its overflow raises
  LCOFIP zero to eight cycles after a supervisor `stimecmp` write with four
  write-buffer entries occupied. Check both interrupt refresh cycles,
  STI priority, the LCOFI fallback with STIE masked, saved PC, vector
  flags and coherent readback of all four stores.
- A divide delays the exit of a trained loop. Count actual partial-flush
  cancellations in all seven active off-head states (operand check, mask
  read, move capture, active mask, per-block capture, reduction and
  output). Check the older scalar result and both wrong-path
  destinations.
- A cold vector store delays a misaligned load and store. Check MTIP
  before assist entry and a branch redirect that discards both speculative
  accesses. The forward branch uses static prediction so random predictor
  contents cannot hide the redirect. The trap gate waits for vector memory
  to drain before starting an assist. To exercise `S_ORDER` through the
  registered assist flush, the bench delays only the engine's completion
  input for 12 cycles. MTIP raised during this wait must remain pending
  until the assist finishes. Check the return PC, each memory request
  and the final bytes.

## Direct peripheral checks

Run `./scripts/frost.py cocotb <key>` from the repository root. These keys
compile the production blocks directly and run without an application.
To select the added cases in the existing fixtures, use
`debug_slice_writer --testcase mixed_write_wrap` or
`uart_rx_backpressure --testcase frame_timing`.

| Key | Boundary and required observations |
| --- | --- |
| `debug_slice_writer` | Mixed writes and mirrors across FIFO and counter wrap with random loader occupancy. Compare every physical write and check `o_all_done` on every core edge after two programming edges and two return samples. The independent 4 ns and 10.6 ns clocks exercise digital edge order only. Hardware still requires phase-related clocks for the binary `dc_fifo` pointers. |
| `dma_test_engine_axi` | Program copies and fills over AXI4-Lite. Change the fill registers during a stall and check masked endpoints, pattern wrap and status on the final data line. Score every strobe and selected byte on full-line transfers and four-beat bursts with AW or W leading. Poison unused read lanes and rotate through all WRAP starts. Check CTRL, IRQ, completed lines, ACK and absence of later requests on errors at each R position, a data B or the status B. |
| `uart_rx_backpressure` | At 16 clocks per bit, vary start phase and bit duration by ±1.75%. Check valid at the synchronized stop midpoint, false starts, bad stops and retention through a second frame. Move ready and clear across normal and BREAK publication and reset during a stalled frame. |
| `dc_fifo` | Use the UART transmit FIFO's write-side clear snapshot at a reduced depth of 128. Clear a stalled output at every phase of the divided clock, discard any concurrent write and drain the following bytes in order. |
| `uart_tx_min`, `uart_tx` | Decode 8N1 on the pin at one and 699 clocks per bit. Check every cycle from acceptance through the extra mark clock at the end of stop, continuous offers, ready and a reset in a low data bit. |
| `jtag_tap` | Traverse both TMS choices in all 16 states. Check five-high reset, TRST during a DMI scan with TCK stopped, instruction capture and installation, all 32 opcodes, bypass latency, TDO after every falling edge in every state, pause and exactly one DR update per data scan. The TAP has no TDO output enable, so a pad on a shared scan chain must add one. |
| `imsic_decode`, `imsic_decode_limits` | Compare the registered hart, level and identity before and after each edge. Sweep both byte orders and every 64-ID boundary on three harts with 191 IDs and four harts with 2047 IDs. Reject unimplemented pages, registers and out-of-range identities. |

The IMSIC decoder accepts qualified word writes. Its low two address bits
are unused. Check access width and alignment through the SoC with
`./scripts/frost.py cocotb interrupt_boundaries --testcase imsic_store_lanes`.
For the complementary arbitrary-mask proof and covers run
`./scripts/frost.py formal --target imsic_priority`.

## Interrupt and timer boundaries

The `interrupt_boundaries` bench loads short RV64 programs through the BRAM
programming port of `frost`. Run them with
`./scripts/frost.py cocotb interrupt_boundaries`, or select a case with
`--testcase`. They complement `imsic_csr_test`, `imsic_msi_test`,
`imsic_collision_test` and `clint_test`.

| Case | Checks |
| --- | --- |
| `imsic_page_access_filter` | Store widths, misalignment, AMO faults and both word byte orders at the M and S pages |
| `imsic_store_lanes` | Every byte and halfword lane, all six unaligned word offsets and adjacent valid stores to both byte orders on each privilege page |
| `imsic_page_read_zero` | Zero reads from active and unused pages with both pending words preserved |
| `imsic_topei_write_intent` | Register and immediate CSR forms, discarded results and U-mode traps |
| `imsic_topei_next_access` | Retirement adjacency, file access spacing and the next winner after a claim, clear, disable or threshold write |
| `imsic_topei_msi_order` | APLIC source 2 edges timed around M and S claims, including a duplicate MSI |
| `imsic_rv64_ireg_exception` | Illegal odd array selectors, reserved controls and absent even words |
| `imsic_predecode_producer` | The hart's registered select and MSI bitmaps against their binary inputs |
| `timer_compare_steps` | Unsigned comparison through wrap, time rewrites, guarded and unguarded compare updates, registered MTIP and the hart's mip.MTIP |
| `timer_alias_accesses` | Native and CLINT timer loads and stores in both half orders, sign extension and misaligned doubleword traps |

`timer_compare_steps_3` reruns the compare case with three ticks per SoC
edge so a tick can cross the deadline without sampling equality.
Alongside the `imsic`, `imsic_default` and `imsic_limits` unit benches,
`imsic_predecode_alignment` compares registered and internal decode for
63 identities at each level with consecutive MSIs, idle cycles and claims.
The plan allows 720 seconds for each full-system interrupt and timer
configuration and 45 seconds for the IMSIC alignment bench pending hosted
measurements. Unit Tests C runs the IMSIC alignment and interrupt boundary
cases. Unit Tests D runs the three-tick timer case.

## CPU error and debug access regressions

`ma_engine` checks a split SD with a successful lower write and a failed
upper write. The engine stays busy and reports the error until reset, whether
the hart stops on the failed response, stops one cycle later or keeps running.
When both writes fail after both requests have issued, the first error
sets the fatal flag and saves the failed sector address. The second response
leaves both unchanged.

`cpu_debug_slice_cross_page` places the debug slice at `0x17fe0`. With Normal
caching enabled, byte reads at `0x17fff` and `0x18003` must keep their addresses,
size 0 and cache bits `0010`. Halfword, word and dword reads on the second
page also retain their addresses and sizes with cache bits `0010`.
With the default base, `cpu_writethrough_adapter` checks that a byte read
at `0x18003` still permits an aligned dword fill.
`cpu_top_writethrough` reads the last debug byte and checks that a failed
store to it raises a precise store access fault with `o_fatal_error` clear.
To exercise a second debug page, run
`FROST_VERILATOR_EXTRA_ARGS=-DFROST_CPU_DEBUG_BASE=98272 ./scripts/frost.py cocotb cpu_top_writethrough`.

In `cpu_top_writethrough`, `wfi_wake_before_sc` and `wfi_wake_before_amoadd`
require the waking timer interrupt to precede the queued atomic. The ADDI
control checks the same retirement boundary.

## Fast checks

[test_smp_order.py](test_smp_order.py) checks RVWMO litmus outcomes and
memory-order traces using the [SMP litmus guide](../verif/smp/litmus/README.md).

The "RVA23 privilege properties" CI selection runs `rva23_priv_test`,
`rva23_vm_test`, the [userspace programs](#rva23u64-userspace-execution),
[`parcel_publish_16_32`](#rva23s64-system-publication),
[`rva23_dma_progress`](#rva23s64-dma-progress),
[`walk_epoch_cross`](#rva23s64-walk-epochs) and
[`operand_retirement`](#rva23s64-operand-retirement)
in both memory tiers with the declared non-H architectural
parameters. Their exact outcomes and coverage routes are recorded in
[`rva23_non_h_tests.json`](../verif/targets/rva23_non_h_tests.json).
Run each program with `./scripts/frost.py cocotb <name>`. Select DDR with
`FROST_COCOTB_MEM_CONFIG=ddr`. The CSR/trap cases cover Sstvecd, Sstvala,
Ssu64xl and Sscounterenw. The translation cases cover Ssccptr, Svade,
Sstvala and Svinval ordering, using cached DDR page tables in both tiers.

The measured privilege and translation matrix covers the first two programs.
The manual `x3-vm-ddr` shard runs two additional X3 tests with a 64 KiB
L1I and a 1 GiB DDR model. Both select DDR automatically. Run them separately with
`./scripts/frost.py cocotb vm_retry_test` and
`./scripts/frost.py cocotb rv64ssvnapot_ddr`. A UART completion marker
triggers an independent [low RAM signature check](../verif/cocotb_tests/vm_signature.py).
The `vm_signature_tests` section of the target selection lists the bodies.
The weekly schedule also runs the Svnapot case in `x3-svnapot-ddr`.
These tests are separate from the measured CI matrix above.

* `vm_retry_test` is a FROST companion. It checks Svade repair and retry,
  coherent walks at all levels, all four Svinval scopes, bounded Svvptc
  publication without invalidation, Svpbmt aliases and Ssnpm privilege changes.
  Supm coverage uses actual U-mode PMLEN 16 strided and indexed vector
  loads and stores. The masked element stays unmapped and the completed
  prefix changes before restart at element 2. This covers the bare-metal
  access behavior only. Linux ABI checks remain separate.
* `rv64ssvnapot_ddr` uses the [riscv-tests adapter](#test_riscv_testspy).
  Initialize the pinned riscv-tests submodule and its nested environment first.

The [non-H RVA23 target check](../verif/README.md#non-h-rva23-target) compares
the extension inventory, build defaults, device tree and verification
configurations. Its known coverage gaps remain explicit even when the
configuration is consistent.

```bash
./scripts/frost.py doctor   # read-only check of Docker, the image, submodules, and file ownership
./scripts/frost.py check    # Local lint and fast Python checks
```

`check` normally reports both checks. `--fail-fast` stops after the first failure. The
lint hooks can modify files, so review the working tree afterward. The
whitespace fixers skip the board UART captures in `tests/fixtures/*.log`,
which must keep their exact bytes. Run just the fast Python tests with CI's
four worker slots.

```bash
./scripts/frost.py run python3 tests/ci_fast_python.py --workers 4 -- \
    pytest tests fpga/ooc/tests -m "not cocotb and not synthesis and not formal and not slow" -v
```

The runner accounts for each collected test. Fixtures that launch independent
subprocesses use the worker slots allocated to their test file or shard.

`test_combinational_reset.py` reads the synthesized view of `hw/rtl` and fails
on a reset term outside an `always_ff` block that
`combinational_reset_allowlist.txt` does not list, and on an entry whose term is
gone.

`test_prim_twins.py` checks the [primitive comparison registry](../formal/README.md#primitive-twins)
for every `FROST_XILINX_PRIMS` block in `hw/rtl`. All logic blocks have checks.
`NOT_COVERED` is empty and `NON_LOGIC` records guards for attributes and
memory selection. Fast Python checks registration and rejects stale entries.
Run `./scripts/frost.py run pytest tests/test_prim_twins.py -m slow` to
exercise the LUT and clock-enable mutations in private copies of the RTL.

`test_smp_model.py` builds the
[two-hart coherence protocol model](../verif/smp/model/README.md) with `g++`. It
visits every state of the small configurations, reverses each protocol rule and
requires the result that the model's README lists, and replays legal, reordered,
forged and damaged packet logs.

`test_asic_macro_placement.py` elaborates `platform_top` with the ASIC flow's
sources, defines, canonicalization script and Make-expanded parameters
in both CPU clock modes. It checks the 512 distinct rows of each cached
fetch array and the RX packet lengths before ORFS can shrink large memories.
It uses Yosys without running the full flow. Allow a
few minutes for this check. It fails when a RAM wrapper's memory of more
than 4,096 bits becomes an array where an SRAM macro is expected, naming the
memory (the BTB's two 512-row payload images and its update memory are
listed in [`array_exceptions.txt`](../asic/array_exceptions.txt)),
when a macro's instance
count differs from the table in [`asic/README.md`](../asic/README.md#sram-macros),
and when [`macro_placement.tcl`](../asic/macro_placement.tcl) cannot select,
place or fit the macros that elaboration found. The script names a group
whose count is wrong, including the old four-bank data memory in place
of the required eight banks. Separate cases elaborate the home and L1D
arrays and the predictor memories. The platform test compares the
hook's SRAM inventory with an independent walk of the Yosys JSON
hierarchy. The placement and post-PDN tests use those same instances.
The tests also check the eight low data tiles, the order of the L1D tag
rows and rejection of undersized low RAM and raw loopback with separate
MAC clocks. The post-PDN cases include missing L1I data columns, renamed or duplicate
blocks, swapped masters with unchanged counts, unexpected or missing
large wrapper arrays, and incorrect or missing supply bindings.

`test_asic_sram.py` checks macro generation, including signal exits and
publication of complete view sets. `test_asic_flow.py` checks retries,
input and clock changes, interrupted runs, reporting, clock units and path
selection. It checks that the runner rejects unsafe NIC FIFO clock ratios,
including on resume. It evaluates the SDC with a small connectivity model. The
I/O-reference cases cover merged and renamed registers, different
library pin names, dual-clock memories, multiple
endpoints, missing and ambiguous ports, empty input and output cones, and
wrong clock domains, including a macro whose wrong-domain clock pin sorts
first. Cone queries enforce input/output direction. All six reference
ports and the conditional reset scope are checked against the RTL,
including the separate-CPU UART reference. The tests check the two-sided
FIFO period limits, both directions of the NIC, DMI and optional CPU/SoC
crossings, and the external TAP reset window. Reset exceptions must match
both asynchronous control pins in every selected chain, excluding sibling
scopes sharing its prefix. The ASIC workflow
exercises these queries in the pinned OpenROAD image on the synthesized
design. The lookup's flow-specific assumptions are documented in
[`asic/README.md`](../asic/README.md#timing-constraints).

### RVA23U64 userspace execution

Four workers share the model in each tier. Each program uses two BRAM boots
and one DDR boot. For ordered signatures, set `FROST_RVA23_EVIDENCE_DIR` to
a fresh absolute mounted directory and use the same unique `FROST_RVA23_RUN_ID`
for both tiers. Pass the directory as `--observed` to `tests/rva23_reference.py`
with the matching suite and slice 0. Keep the three boot directories together.
Replay checks the tier images, ELF, toolchain, source digests, timing arguments,
reset identities, ordered logs and projections. A standalone reference checks Spike only.
The enabled vector path has a scalar LW control in the target and reference.
Its input word `0x9bfee1c4` must produce `0xffffffff9bfee1c4` in an XLEN consumer.

| Ordered signature | Records | Bytes | Cycles per boot | Spike rows |
| --- | ---: | ---: | ---: | ---: |
| rva23_u_state | 19 | 24,632 | 600,000 | 8 |
| rva23_u_mem | 52 | 22,504 | 800,000 | 28 |
| rva23_u_edge | 31 | 13,432 | 1,000,000 | 9 |
| walk_epoch_cross | 15 | 5,280 | 450,000 | 0 |
| parcel_publish_16_32 | 34 | 20,168 | 650,000 | 0 |
| rva23_dma_progress | 8 | 5,544 | 250,000 | 0 |
| operand_retirement | 26 | 22,568 | 500,000 | 0 |

`rva23_u_exec` checks RV64I and the 33 mandatory extensions with
`VECTOR=1`, `VLEN=256`, `VECTOR_ADVERTISE=1`, `MISALIGNED_HW=1` and
`ENABLE_CACHED_TIER=1`. Each run uses the 64 MiB default DDR backing.
The BRAM image boots twice across reset and DDR boots once. The watchdog
allows 500,000 cycles per boot. Its sole `FROST_RVA23_SLICE` value is
`0` (default). It selects all families and their protection controls.

```bash
./scripts/frost.py cocotb rva23_u_exec
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb rva23_u_exec
./scripts/frost.py cocotb rva23_cached_memory
./scripts/frost.py run python3 -m pytest tests/test_rva23_u_exec.py tests/test_rva23_linux.py
./scripts/frost.py run python3 tests/rva23_reference.py --suite rva23_u_exec --slice 0 --out /tmp/reference
```

#### User trap and restart checks

The `bindings` table under `rva23_u_edge` in
[`rva23_non_h_tests.json`](../verif/targets/rva23_non_h_tests.json) maps each
family to direct sites, named companions and their required observations.
Collect each on its own route. The BRAM vector profile checks the X3's
advertised VLEN 256, including the exact `vlenb` and VLMAX at each element
width. The profile uses 1 GiB of backing and requires 16 results and 12
illegal groups. For IRQs either run the full sweep or keep both masks
`0x038` and `0x1c7`. SM denials leave Zvksg
partial. Timing and broad vector crosses still require separate evidence.

`rva23_u_edge` compares the first trap and both closers for each phase.
In `302/3`, `vle32ff.v` loads elements 0–2 and trims `vl` to 3. The checker
verifies that FROST preserves the seeded values in elements 3–7 of `v8`
and rejects a bit flip in each of those elements independently.
An S calibration produces up to 16 distinct timer delays. Only a timer at
the strided load with a partial prefix, followed by an exact retry through
poisoned source data, can finish the timed trial. Every boot must have
70 plus the number of attempts in raw events. The reference checks only
nine portable outcomes, including two armed halfword recoveries.

#### Ordered user memory checks

`rva23_u_mem` distinguishes 13 scalar assist redirects from 52 saved
S traps and 52 final M entries. The split LW at B+29 uses the same high-bit
word as the aligned control. The checker verifies all 64 result bits,
all 18 selected AMO words, bounded LR/SC success, cache controls, both
DMA transfers at the SoC edge and both RX executions through one alias.
The `cpu_top` companions `rva23_cached_memory`, `rva23_parcel_edges`,
`rva23_atomic_edges` and `rva23_walk_edges` select the X3's 64 KiB L1I.
The separate `rva23_cached_memory` selection requires seven passing DDR
cases, including both byte-interference checks. Those cases supply
external cache, DMA, refill and reservation observations.

#### User execution signature

The UART `<<PASS>>` marker triggers an independent check of 80 ordered
records (22,472 bytes) in low BRAM at `0x1c000`. Each boot must overwrite the trailer,
execute the required ELF sites at their U aliases, retire dependent
instructions in both slots and deliver the expected S and M exceptions.
The checker compares raw results and protected bytes, then injects a
specific mismatch per family and checks the original again. For the split
load and store it checks the raw misalignment redirects, the two retired
successors and the full data. Each Zvkt input uses an explicit eight-bit
mask with readback. The selection
and rejection list are in [`userspace_companions`](../verif/targets/rva23_non_h_tests.json).
The sparse DDR companion checks reservation interference, writer order,
instruction publication and cache effects through DMA and AXI. It also
reverses the observed reservation and dirty writeback outcomes to test
both external checks. The Spike
command checks the deterministic subset in a fresh output directory.
The [vector memory cases](#test_riscv_testspy), [FP checks](#test_vector_referencepy),
[architecture tests](#test_arch_compliancepy) and [CI budgets](#ci-integration)
describe complementary coverage. Functional operand pairs leave latency,
broad publication, progress and complete profile qualification open.

#### Linux payloads and discovery

The optional build writes a static `rv64gc_zicntr` launcher, eight payloads,
their objects and audits, a missing-interpreter control and `build.json` into
an empty directory. The default Linux package and discovery programs
do not link these probes. Use a mounted output directory to keep the files.

```bash
./scripts/frost.py run python3 tests/rva23_linux.py build --libc musl --out /workspace/build/rva23
```

For a glibc root, use `--libc glibc --prefix <gnu-cross-prefix> --sysroot <matching-root>`
and a separate output directory. Copy the directory to an isolated matching
RV64 Linux root. Provide the firmware identifier in `FROST_RVA23_FIRMWARE`
if the device tree lacks a bootloader version. Use the release selected in
[`linux/debian_kernel.py`](../linux/debian_kernel.py) with the V and Supm
kernel options enabled. The launcher uses
`sha256sum`, the kernel configuration from `/proc/config.gz` or
`/boot/config-$(uname -r)`, CPU 0 and its device tree node.
Run the launcher in the guest from the copied directory.

```bash
./frost_rva23_launch --suite rva23_u_exec --manifest ./build.json > run.jsonl
```

Place the transcript beside the build artifacts and run the checker.

```bash
./scripts/frost.py run python3 tests/rva23_linux.py verify --suite rva23_u_exec --manifest /workspace/build/rva23/build.json --records /workspace/build/rva23/run.jsonl
```

The checker verifies the launcher, executable and mapped library hashes.
It requires 34 unique rows and a C checksum per compiler, optimization
and link form. The mapped libraries must be the build sysroot's files, so a
root with a stripped C library, such as the packaged Buildroot root, needs those
files copied over it.

The pinned kernel's default user-access policy denies direct `rdcycle` and
`rdinstret` reads, direct `hpmcounter3` reads and `cbo.inval`. The `Zicntr`,
`Zihpm` and `Zicbom` rows therefore have to raise `SIGILL` at that instruction
with memory untouched. The `Zicntr` row reads `time` before the marked
`rdcycle` instruction so a fault on the allowed read has a different address.
The `Zicbom` row runs `cbo.clean` and `cbo.flush` first.
The reported fault address has to be the instruction's offset from where the
binary's file offset 0 is mapped.
The report marks those requirements denied, and the bare-metal suite runs the
instructions from U-mode with access granted. Missing advertisement, any other
denial, unexpected signals or missing loader evidence leave Linux qualification
open. Bare-metal success alone cannot establish Linux process behavior.

Use `tests/rva23_linux.py verify-campaign --campaign CAMPAIGN.json` (optionally
with `--require-full`) to verify a multi-boot campaign linking `rva23_u_exec`
and `rva23_u_state` bundles, digests, caller-supplied `boot_id` labels,
nonces, raw and canonical transcript uniqueness, and non-zero verified record
counts; see [`linux/README.md`](../linux/README.md#opt-in-rva23-user-state)
for the exact nested schema, loader live-map rules, and v1 `exec` boot-binding
scope.

### RVA23S64 system publication

`parcel_publish_16_32` runs in the same CI selection, memory tiers, reset
schedule and 64 MiB default DDR backing as the userspace programs, and its
signature is in the table above. Its machine-mode driver enters S and U
probes and records one trap-log entry per phase.
[`rva23_publish.py`](../verif/cocotb_tests/rva23_publish.py) derives every
result word and the retirement order without using the program's own count.
There are no Spike rows for this program; the independent checker is its
only reference.
Zifencei and Svpbmt are its primary requirements. Ziccif, Zic64b, Zicbom,
Zicboz and Zicbop keep their earlier evidence and gain only the intersecting
publication and no-side-effect witnesses. The `system_companions` entry in
[`rva23_non_h_tests.json`](../verif/targets/rva23_non_h_tests.json) records
the routes, roles, slices, negative controls and remaining gaps.

Slice 0 covers:

- An aligned halfword at offsets 30 and 4094 and an aligned word at offsets 32
  and 4092 of the last page of the backing and of an interior page. Each site
  is called three times. One aligned store through a writable alias, then a
  fence and a local `FENCE.I`, replaces the code before the second call. A
  coherent DMA copy from an aligned staging line replaces it before the
  third. Every call must land on its own pad exactly once, and the link
  register, the replaced block, its guard block and the staged image must
  match the host model.
- A two-parcel instruction across two pages. With execute permission removed
  from the second page the fetch must page-fault with the trap value at the
  second parcel and the exception PC on the first page. After the permission
  is restored the retry must succeed once.
- Clean, flush, invalidate and zero on a page-end block and an interior
  block. The hart's readback, the coherent copy, a read through a
  non-cacheable alias and both neighbouring blocks are compared against the
  dirty and baseline patterns. The alias read enters through the coherent
  ingress, so it agrees with the coherent views after every operation,
  including the zeros after `CBO.ZERO`. Raw write-back to the backing memory is
  checked by `rva23_parcel_edges`, whose block operations compare that memory
  byte for byte.
- One translated address changed from PMA through NC and IO and back, and
  through IO and NC and back, on a 4 KiB leaf, with each view compared with
  a host byte model and the physical copy. A load with PBMT disabled, a
  reserved PBMT value, an AMO on NC memory and an LR on IO memory must trap
  with causes 13, 13, 7 and 5 and leave memory unchanged.
- A U-mode doorbell in coherent RAM. Eight payload stores precede
  `fence o,o` and the flag store with `FIOM` set in `senvcfg` only, in
  neither CSR and in `menvcfg` only. The hart's view and the coherent DMA
  copy must never show a new flag with an old payload.
- PREFETCH.I, PREFETCH.R and PREFETCH.W on valid and revoked mappings, and
  PREFETCH.W on a dirty block, must retire without a trap.

`FROST_RVA23_SLICE` selects the program's slice when the image is built and
when the log is parsed. CI uses only slice 0, and no registry entry or
workflow sets another value. Slices 1 to 3 are manual runs on the DDR tier
(`FROST_RVA23_SLICE=n` with `FROST_COCOTB_MEM_CONFIG=ddr`) that need their own
images and are not budgeted in CI.

- Slice 1 runs clean, flush, invalidate and zero at block offsets 0, 31, 32
  and 63 from U mode and from S mode with `SUM` set (32 trials). Nine more
  trials clear CBZE, CBCFE and CBIE one at a time in three settings: in
  `senvcfg` for U mode while `menvcfg` grants, in `menvcfg` for S mode, and in
  `menvcfg` for U mode while `senvcfg` still grants. Each must raise an illegal
  instruction at the operation, with the instruction word as the trap value, and
  leave the dirty block unchanged (41 trials in all).
- Slice 2 runs the PMA, NC, IO, PMA, PMA, IO, NC, PMA cycle on a 2 MiB leaf at
  the middle level and on a 1 GiB leaf at the root (16 trials). A warm
  permission change is not covered.
- Slice 3 starts the DMA engine from S mode (group 430) and again from U mode
  (group 431) behind `fence w,o` and `fence i,r` with both FIOM bits clear,
  behind `fence w,w` and `fence r,r` with `menvcfg.FIOM` set, behind the same
  memory-only fences with only `senvcfg.FIOM` set, and behind `fence iorw,iorw`
  on both sides (4 variants in each mode, 8 trials). Only U mode applies
  `senvcfg.FIOM`, so from S mode that variant acts as a control. The copy must
  equal the dirty block and the completion fence must retire after the engine
  reports done. Memory-only fences with both FIOM bits clear are not exercised.

```bash
./scripts/frost.py cocotb parcel_publish_16_32
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb parcel_publish_16_32
FROST_RVA23_SLICE=1 FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb parcel_publish_16_32
./scripts/frost.py run python3 -m pytest tests/test_rva23_publish.py tests/test_rva23_events.py
```

Two benches stay outside ordinary CI and each runs one named test:

- `./scripts/frost.py cocotb rva23_parcel_edges` runs on `cpu_top` with the
  integration bench's sparse AXI memory. It replaces parcels and operates on
  cache blocks from M mode at both ends of coherent DDR. The internal tag
  table reserves the top 8 MiB of the 1 GiB memory. The bench compares the
  backing memory byte for byte after each operation. Clean, flush and
  invalidate write back the dirty block. Zero leaves the old bytes in the
  backing memory until a later write-back. A coherent RAM peer checks
  doorbell ordering in both directions.
  The default selection covers four pages and four blocks.
  With the internal tag table, `FROST_RVA23_EDGES_FULL=1` covers 26 pages
  with 676 parcel races and 32 blocks with 512 block operations. With
  external tags or without RVY the full 1 GiB is usable, and the same
  sweep covers 38 pages with 988 races and 50 blocks with 800
  operations. The bench reports races in which the writer missed the fetch
  window separately. The fast tests compare each
  selection with the expected page and block sets, every parcel and block
  operation at each offset, and both doorbell directions at both ends.
- `./scripts/frost.py cocotb rva23_alias_device` runs one S-mode program on
  `platform_top` with external DDR. A dirty cached store followed by an NC
  alias read of the same line must return the stored doubleword. Two cold alias
  reads, one NC and one IO, are held at the DDR slave while a machine timer
  interrupt fires. Each read must retire once, the IO read must reach DDR once,
  and the summary line states whether the interrupt landed before the request,
  inside the window or after the response. The DMA engine then copies the dirtied
  line while its START store waits behind the held IO read. START must be
  written once, after the response, only the polled status may move from BUSY to
  DONE, and the copied bytes must equal the ordered memory image.

These checks sample the physical aperture. They do not cover multi-hart
ordering, Linux or firmware publication, an unbounded fair-service proof, a
warm permission change on large leaves or alias-window devices beyond the one
DMA leg. This core drains its fences strongly, so the tests show that nothing
breaks, not that a fence was needed. It stores FIOM without using it, so only
the stored value and the ordering safety are checked. The program observes
coherent views only. Raw DDR write-back by clean and flush, and the old bytes
that `CBO.ZERO` leaves in the backing memory until write-back (implementation
behavior), are seen only by `rva23_parcel_edges`, from M mode. The DMA start and
the FIOM doorbell checks observe the completed producer, not store visibility at
the moment of the start or of the flag. IO and NC scalar accesses are not told
apart by their words alone; the alias bench checks that the IO read reaches DDR
once. Publication always drains with a full fence before `FENCE.I`, so there is
no `FENCE.I`-only variant, and a split instruction is not replaced after it has
already executed. Spike has no model of the DMA engine or PBMT aliases.

### RVA23S64 DMA progress

`rva23_dma_progress` runs in the same CI selection, memory tiers, reset
schedule and 64 MiB default DDR backing as the other ordered programs, and its
signature is in the table above. Its machine-mode driver enters S probes and
records one trap-log entry per phase. [`rva23_dma_progress.py`](../verif/cocotb_tests/rva23_dma_progress.py)
derives every result word, the device event order and the retirement order
without using the program's own count. There are no Spike rows. Sstc is its
primary requirement; the atomic, reservation and counter rows keep their earlier
evidence. The `system_companions` entry in
[`rva23_non_h_tests.json`](../verif/targets/rva23_non_h_tests.json) records the
routes, roles, slices, negative controls and remaining gaps.

Slice 0 covers:

- A DMA handoff. A flag word is polled through a virtual alias that the hart
  retargets from a poisoned page to a new page, then fenced, and a
  neighbouring doubleword in the flag's sector is dirtied. The engine fills 64
  bytes with an incrementing pattern and writes one status word into the
  polled word, once at word offset 0 and once at offset 4 of an aligned
  doubleword. The hart polls with `AMOOR.W.AQ` and, when the status appears,
  reads the 16 payload words with ordinary loads that do not depend on the flag. The
  payload must be new, the neighbour and the old page unchanged, and the
  engine must write the status once, after all data responses, with the strobe of
  its lane.
- A restarted LR. A translated `LR.W.AQ` or `LR.D.AQ` on an invalid leaf takes a
  load page fault. The handler maps another page and the same LR restarts and
  retires once with the new page's value. The following `SC.RL` succeeds, the
  old page and the guard page stay unchanged and the fault never retires the LR.
- An interrupt rendezvous, in two rearmed rounds for each continuation.
  The program delegates the supervisor timer, external and counter-overflow
  interrupts, wraps HPM3 with a counted supervisor loop, starts a DMA fill whose
  completion raises the engine interrupt through APLIC and IMSIC, puts `stimecmp`
  in the past and holds all three pending with `SIE` clear. `SRET` then enters a
  marked continuation, once from a direct `stvec` that returns to S and once from a
  vectored `stvec` that returns to U. The three interrupts must arrive in
  priority order and only after the `SRET`. Each handler claims the IMSIC
  identity once, acknowledges the engine and sees the request fall, writes
  `stimecmp` to all ones, or clears `sip` bit 13 while the overflow bit stays set.
  The continuation markers retire once each and a take never moves backwards.

`FROST_RVA23_SLICE` selects the program's slice when the image is built and
when the log is parsed. CI uses only slice 0. Slices 1 to 3 are manual runs on the
DDR tier that need their own images and are not budgeted in CI. The trailer poison
check runs when the first probe instruction retires at either alias, so slices 1
and 2, which run no user-mode probe, are checked like the others.
The DMA progress and parcel publication host tests check the expectations
and both linked layouts for the selected slice.

- Slice 1 repeats the handoff with the engine in burst mode, and with
  single-beat transfers and a relaxed `LW` poll followed by `FENCE R,R` (4 trials).
- Slice 2 restarts the LR with a supervisor timer interrupt between the fault and
  the successful attempt, and with an address- and ASID-specific `SFENCE.VMA`
  for the repair (4 trials).
- Slice 3 delays IMSIC delivery, delays the timer, uses a user continuation, and
  runs a direct APLIC twin that delivers by `CLAIMI` with an empty IMSIC file
  (4 trials).

```bash
./scripts/frost.py cocotb rva23_dma_progress
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb rva23_dma_progress
FROST_RVA23_SLICE=1 FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb rva23_dma_progress
./scripts/frost.py run python3 -m pytest tests/test_rva23_dma_progress.py
./scripts/frost.py cocotb rva23_atomic_edges
```

`rva23_atomic_edges` stays outside ordinary CI and runs one named test on
`cpu_top` with the integration bench's sparse AXI memory. After an Sv39 alias
change it passes a payload and a flag between the hart and a coherent peer in
both directions at the first and last aligned doubleword of coherent DDR. The flag
is the low word, the high word or the whole doubleword, the hart releases it with
`AMOXOR.RL` or reads it with `AMOOR.AQ`, the peer races the hart or follows
its completion, and every observed pair must be in a Python-enumerated set of
legal histories. It also runs `LR.W` and `LR.D` through a repaired alias, holds back
the line that contains the `SC`, writes one overlapping byte from the peer
before the first `SC`, and requires a lost first attempt, a new byte on retry, one
success and a bounded retry. The default selection is bounded and
`FROST_RVA23_EDGES_FULL=1` adds a staggered peer start; the log ends with the exact
counts executed.

These checks cover one hart and one DMA engine. They do not cover multi-hart
ordering or fairness, other engine modes or lengths, or wider interrupt priority and
threshold combinations. The page-fault repair is exercised only by the program; the
bench starts from a repaired translation. Spike has no model of the DMA engine,
APLIC or IMSIC.

### RVA23S64 walk epochs

`walk_epoch_cross` runs in the same CI selection, memory tiers, reset
schedule and 64 MiB default DDR backing as the other RVA23 programs, and its
signature is in the table above. Before each trial its machine-mode driver
rebuilds a few small Sv39 tables, enters an S or U probe and records one
trap-log entry per phase.
[`rva23_walk_epoch.py`](../verif/cocotb_tests/rva23_walk_epoch.py) keeps its
own little-endian image of every table and code pad, translates through an
independent Sv39 model with Svnapot, Svade and pointer masking, models the
status updates of every trap and return, and checks the retirement order of
every labeled probe site. The program's own words are only compared with that
result. There are no Spike rows; the independent checker is the only
reference. Ss1p13, Svbare, Sv39, Svade, Ssccptr, Sstvecd, Sstvala, Svinval,
Svnapot, Ssnpm and Ssu64xl are its primary requirements. C, Zicsr, V and Supm
keep their earlier evidence. The `system_companions` entry in
[`rva23_non_h_tests.json`](../verif/targets/rva23_non_h_tests.json) records
the routes, roles, slices, negative controls and remaining gaps.

Slice 0 is the bounded default used by CI and covers:

- Bare, Sv39 root A, root B, root B under root A's ASID after an
  invalidation, and Bare again. After each change the first instruction, a
  data read and a second fetch must come from the new translation, with the
  three views distinguishable by their code markers and data.
- MODE 9 and 10 written to `satp` from Bare and from Sv39 with a different PPN
  and ASID: no exception, the old `satp` reads back unchanged and the old
  mapping still serves fetch and data. Legal MODE 0 and 8 writes read back
  with nine ASID bits and 44 PPN bits.
- A 64 KiB Svnapot group in entries 496 to 511 of one L0 table at
  `0x401f0000`, with an ordinary neighbor at `0x40200000` under the next
  table. The first, last and neighbor pages are read as instruction, scalar
  and four-element vector data, then every subpage is read (the low four VPN
  bits replace PPN nibble 8). The group is replaced by a second region once
  with a global invalidation and once with a VA-and-ASID invalidation, with
  ordered stores and a local `FENCE.I` around each change, and every subpage is
  read again. The sixteen new entries are compared with the model.
- Svade: setting `menvcfg.ADUE` reads back zero. A load with A clear and a
  store with D clear on all sixteen entries must raise cause 13 or 15 with every
  entry unchanged. After one consistent repair and an invalidation the same
  instruction retires once and has one effect.
- A user load page fault, a younger illegal instruction (`0xfedcba8b`) and an
  undelegated ECALL to M between the two delegated traps. M checks the S trap
  CSRs, installs a prepared alternate root and returns, S invalidates and the
  `SRET` retries the load, which must read the new page exactly once. The
  program reports the older fault first, the ECALL, the younger trap, the
  sentinel `0x89abcdef01234567` and the status words after every trap and
  return.
- A two-parcel instruction whose second page has no execute permission, an
  `MRET` from M to M that keeps `MPRV`, a user load of a supervisor-only page
  between two good accesses, and a tagged load right after a root change with
  PMLEN 7 and with masking off.

Slices 1 to 3 are manual DDR-only runs selected with `FROST_RVA23_SLICE`. They share the
program, the checker and the record layout of slice 0 and add no case to ordinary CI:

- Slice 1 (13 records). Root A, root B and root B again are changed under ASIDs 0
  and 511 and under raw ASIDs `0xfe01` and `0x8002`, whose bits above the nine
  implemented ones must read back as zero, each followed by the `SFENCE.VMA` that
  names the new root's ASID. Ten user loads then cover the last doubleword of the
  positive half (`0x3ffffffff8`), the first doubleword of the negative half
  (`0xffffffc000000000`) and the last of the address space through three-level
  chains, two non-canonical neighbors that would translate if the sign extension
  were ignored (`0x4000000000`, `0xffffffbffffffff8`), VA 0 under a
  supervisor-only gigapage, and a 1 GiB leaf and a 2 MiB leaf, each aligned and
  misaligned.
- Slice 2 (17 records). The 16-entry 64 KiB Svnapot replacement of slice 0 runs
  from region A to B and from B to A under eight invalidation forms:
  `SFENCE.VMA` with no operand, an address, an ASID and both, and the Svinval
  bracket `SFENCE.W.INVAL`, `SINVAL.VMA` with the same four operand choices and
  `SFENCE.INVAL.IR`. The Svinval words are written as encodings. After the second
  invalidation of each form the first, last and neighbor pages and all sixteen
  subpages must come from the new region. A last user load of the sentinel page gives
  the harness the user-mode retirement it needs to treat the boot as complete.
- Slice 3 (24 records). One user load through a 4 KiB leaf for each flag variant:
  RSW 1 to 3 (ignored), accessed clear (a Svade fault), dirty clear (a load needs
  no D), write without read, execute only, no U bit, not valid, each leaf bit
  from 54 to 60 alone (under RVY with `mstatus.YRGE` clear, leaf bit 58 is
  `pte.y` and leaves ordinary access permissions unchanged while bits 54 to 57
  and 59 to 60 still fault; with `FROST_RVY=0`, all seven fault), PBMT 3, N set on a
  PPN that is not `0b1000` in its low nibble, read-write-execute and
  read-execute; then four tagged loads, PMLEN 7 and PMLEN 16 each with an
  all-ones and an alternating tag.

The commands are:

```bash
./scripts/frost.py cocotb walk_epoch_cross
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb walk_epoch_cross
FROST_RVA23_SLICE=2 FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb walk_epoch_cross
./scripts/frost.py cocotb rva23_walk_edges
./scripts/frost.py run python3 -m pytest tests/test_rva23_walk_epoch.py tests/test_rva23_walk_events.py
```

One bench stays outside ordinary CI and runs one named test.
`./scripts/frost.py cocotb rva23_walk_edges` runs on `cpu_top` with the integration
bench's sparse AXI memory and takes its program and every oracle from
[`rva23_walk_events.py`](../verif/cocotb_tests/integration/rva23_walk_events.py). A
page-table entry sits at the first and last doublewords of coherent DDR.
The first address is `0x80000000`. The last is `0xbf7ffff8` with the internal
tag table and `0xbffffff8` without it. At each address the entry
serves as the root, middle and leaf entry. An instruction fetch, a scalar
load and a four-element vector load each walk it. In the 18 publish
images the hart stores the new entry with one aligned dirty store, fences and runs
`SFENCE.VMA` with no cache-block operation, so the walker's request for the entry line
must return the new word while the raw backing still holds the old one and no block is
written back. In the 18 discard images an instruction walk of the page behind an
unresolved taken branch goes down an old cold path with its fill held, the root changes
under the same ASID, `SFENCE.VMA` discards the walk, and the next use must come from a
fresh walk of the extreme entry with its own response; six more instruction trials run the
first-end image again at a second position in the branch page and the last-end image with an
invalid old leaf. Each discard image is binned by
when the old-path reply came back relative to the `satp` write and `SFENCE.VMA`
(`late_reply_across_discard`, `reply_after_root_write`, `drained_before_change`) or as
`no_wrong_path_walk` when the branch never launched that walk, and the log ends with the exact
counts. Four on-target counterexamples (the new entry stored at the other end of the aperture
and an invalidation with no root change, two of each) and mutated copies of the captured
observations (a discarded response tagged as the fresh one, the first and final entries
exchanged) must all be rejected.

The program does not cover the privileged CSR form ledger with TVM, TW and TSR, the
pointer-masking matrix beyond the tagged loads above (the trap value of a tagged fault and a tag
whose sign-extension bit is set), store, fetch, SUM and MXR variants of the slice 3 flag sweep, or the allocation overlap
of the older fault and the younger instruction. A walker reply that arrives after
`SFENCE.VMA` has retired is reported by `rva23_walk_edges` but is not required to occur. Unfenced
TLB retention after a MODE 9 or 10 write is neither required nor observed.

### RVA23S64 operand retirement

`operand_retirement` runs in the same CI selection, memory tiers, reset
schedule and 64 MiB default DDR backing as the other ordered programs, and its
signature is in the table above. Machine mode enters each isolated supervisor
or user body by `MRET`, so only the body retires below M while the
retired-branch counter 3 and the retired-instruction counter 10 are released
with `MINH` set in their event words. It then freezes every counter and records
the counters, the event words, `scountovf`, the pending bit and the return trap.
[`rva23_retirement.py`](../verif/cocotb_tests/rva23_retirement.py) runs its own
model of the two counters (event selection, mode filters, inhibit bits, a carry
into OF and the single pending request) over the same ordered scenario and
requires every recorded word and every retired program counter of the bodies to
match it. There are no Spike rows for this program; the independent checker is
its only reference. Sscounterenw and Sscofpmf are its primary requirements.
Zkt, Zvkt, Zicsr, Zicntr and Zihpm keep their earlier evidence and gain the
retirement witnesses. The `system_companions` entry in
[`rva23_non_h_tests.json`](../verif/targets/rva23_non_h_tests.json) records the
routes, roles, slices, negative controls and remaining gaps.

Slice 0 (26 records, 95 launched bodies) covers:

- Case 720. `scounteren` and `mcounteren` are written one HPM bit (3 to 10) at
  a time from M and read back, then with all ones, zero and 2, and
  `mcountinhibit` with all ones must read back `0x7fd`. S then writes
  `scounteren` from an isolated body and U attempts the same write, which must
  raise an illegal instruction before any readback.
- Case 700, in S (phase 0) and in U (phase 1). Thirteen rounds seed counter 3 three
  below the wrap and counter 10 seven below it, so the body's three branches and
  seven instructions wrap both. The checks cover the double wrap with both OF
  bits and the pending bit set, `scountovf` read under three `mcounteren`
  masks (illegal from U), the pending bit cleared through `sip` (illegal from
  U), a wrap while OF is still set (no new request), one rewritten event word
  re-arming only its counter, single-counter wraps, both OF bits cleared by
  event rewrites while the pending bit stays set, counter 3 filtered in the
  mode of the body so that it keeps its seed, and counter 3 inhibited by
  `mcountinhibit` while it is selected and seeded and counter 10 wraps.
- Case 701. S enables `SIE` after a sled of sixteen NOPs and takes the delegated
  overflow interrupt with `sepc` at the first instruction after the enable,
  reads `scause`, `sepc`, `sip` and `scountovf`, clears the pending bit through
  `sip` and returns; the handler's instructions are counted in S. A wrap with
  OF still set is silent, and rewriting the event word re-arms the counter so
  the interrupt is taken again.
- Case 710. `hpmcounter3`, `hpmcounter10`, `hpmcounter11` and `scountovf` are read
  from U (7 trials) and from S (8 trials) under pairs of `mcounteren` and
  `scounteren` values, with both counters frozen at known values and both OF bits
  set. U needs both enable bits, S needs `mcounteren` only, `hpmcounter11` traps
  below M and `scountovf` is S-only and masked by `mcounteren`.
- Case 730, one record for each of five dependent pairs: `XOR` then `ADD`, `MUL`
  then `XOR`, `VADD.VV` then `VXOR.VV`, `VMXOR.MM` then `VMOR.MM` (e8, m8, 256
  elements) and `VMV.X.S` then `ADD`. Each record holds twelve windows. M loads
  and settles the operands and enters a five-instruction supervisor body by
  `MRET`: a marker `ADDI`, the producer, the dependent consumer, a trailing
  marker `ADDI` and an `ECALL`. Every counter is inhibited and no interrupt is
  enabled. For each of two data pairs (zero against all ones, a low against a
  high one-hot) the body runs two warm-up windows and then operand sets A, A, B
  and A. The checker takes the commit slot and the cycle counted from the first
  marker for every event. It accepts a comparison only when the public words are
  equal, the calibration windows carry equal operands and A and B differ in
  their operands and on both result paths, and then requires A against A, A
  against B and B against A to match exactly. An independent integer model
  checks the results of every window.
- Case 740, run twice. The overflow wrap of case 700 leaves the pending bit set
  and identity 24 is raised in the supervisor interrupt file, in phase 0 by a
  message store and in phase 1 by a software-pending source of the supervisor
  APLIC domain in MSI mode. Delivery to S stays masked. M clears bit 58 of
  `mstateen0`, and the S-mode `CSRRW` to `stopei` that would claim the identity
  must trap with cause 2 and its instruction word in `mtval`, retire nothing and
  leave the destination, `siselect`, the pending, enable, threshold and delivery
  words of the file, the counters, the event words and `scountovf` as they were.
  M reads the file without claiming and restores the bit. The same `CSRRW` then
  retires once, returns identity 24 and clears `SEIP`, and the next read returns
  zero.

```bash
./scripts/frost.py cocotb operand_retirement
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb operand_retirement
./scripts/frost.py run python3 -m pytest tests/test_rva23_retirement.py
```

The program drives counters 3 and 10 and their retired-branch and
retired-instruction events only; counters 4 to 9, the cycle counter and other
event selections are not driven. The overflow interrupt is delivered to S after
a sled. Delivery from a user body, with `SIE` already set or with two counters
overflowing in the same cycle is not observed, and a counter overflow in machine
mode and a counter write racing with a retirement are not covered. The timing
chains compare only the commit slot and cycle of each instruction and of the
trap. Allocation, issue, result broadcast, vector register write and consumption
intervals are not observed, and paired clean-start runs with full visibility are
not part of this program. Only two data pairs, a producer and consumer back to
back and one warm-up depth are driven. The revoke covers the IMSIC bit of
`mstateen0` at `stopei` only: the other state-enable bits and `siselect`,
`sireg` and `stopi` accesses are not crossed, and the identity is never taken as
an interrupt because delivery to S stays masked. The APLIC path uses one
detached source of the supervisor domain in MSI mode. Spike has no model of
these events.

### Strict SystemVerilog elaboration

`load_queue_probe_inval` runs with a 512-entry Normal-memory L0. It
invalidates an outstanding load's line on the same edge that another
cached load launches during its SQ probe. Both loads complete and only
the second response fills the L0. The [formal guide](../formal/README.md)
describes the complementary `lq_state_pins` comparison of the portable
and FPGA implementations.

The fast Python suite executes [`slang_frontend.py`](slang_frontend.py)
inside FROST's pinned Yosys, without nested Docker. The dedicated CI job and
manual hook use the same checker. The CI job reuses the shared FROST image
and skips unrelated submodule initialization. A missing Yosys or `read_slang`, a source
error, or any nonzero frontend exit fails the check; there are no tolerated
source errors. Each frontend invocation has a ten-minute watchdog, and a
source projection has a two-minute watchdog. Run the checker directly or
through the manual hook:

```bash
./scripts/frost.py run python3 tests/slang_frontend.py
./scripts/frost.py run pre-commit run slang-frontend --hook-stage manual
./scripts/frost.py run python3 tests/slang_frontend.py --case 'formal/immu_bare/*'
```

The `store_completion_cofactor` views generate their assertion cone from
the staged wrapper source with the same projection as the proof runner.

Declarations must precede **every** reference, including assertion/debug
code and primitive instances inside generates. Put parameters and localparams
in dependency order. When fixing order, preserve initializers, attributes,
and continuous assignments; never move declarations across preprocessor or
generate scopes. Use the same rule in simulation and proof code.

The checker uses full `read_slang --ast-compilation-only --error-limit=0`
elaboration, with strict declaration checking. It checks `cpu_top` and
`platform_top` under `SYNTHESIS` in all four combinations of
`FROST_XILINX_PRIMS` and `FROST_SRAM_MACROS`. Typed primitive declarations
cover LUT1–LUT6, LUT6_2, FDRE, MUXF7/8/9, and CARRY8. The SRAM views read
the real wrappers and generated macro models. Two additional default-top
cases import RTLIL processes with `--no-proc --best-effort-hierarchy
--ignore-initial`; source initialization still receives semantic checking,
while the import omits initial state and image-loading work.

The X3 and opt-in VCU118 `frost` views both enable the vector unit
(`VECTOR=1`, `VLEN=256`) and advertise `misa.V` (`VECTOR_ADVERTISE=1`).
Both use Xilinx primitives, the external DDR port, BSCAN debug, and hardware
support for misaligned accesses. The X3 view selects a 64 KiB L1I.
The VCU118 view selects a 32 KiB L1I, a 4 MiB
L2, a 2 GiB DDR aperture, and 1 Gb/s Ethernet. Simulation cases cover VLEN
128, 256, and 512. All these cases elaborate the vector engine with the same
declaration rules as the default tops. They check FROST's RTL without
elaborating vendor IP or board clock and transceiver wrappers.

The `scalar-x3` view elaborates the `x3_frost` board top with `VECTOR=0` and
`VECTOR_ADVERTISE=0`, the generics of `build.py x3 --no-vector`, under the same
warning rules. It reads the board sources and the Xilinx subsystem, with
port-only declarations ([`slang/x3_board_ip.sv`](slang/x3_board_ip.sv)) or
simulation stand-ins for the Vivado-generated cores and the clock, transceiver
and BSCAN primitives.

The same four simulation variants, without `SYNTHESIS`, check both complete
tops and 24 independent module roots, including the load queue and L1D.

Formal views are extracted from top-level `formal/*.sby` files. Task tags, independent read
commands and their `FORMAL`/`SYNTHESIS` defaults, persistent defines, include
paths, and final-top parameter overrides are preserved and deduplicated.
Tasks that stage the same files share the resolved path map.
Secondary-module parameter rewrites, renames, cutpoints, and solver commands
are outside this check. Child types deliberately deleted by a proof get
typed interfaces from their actual module headers; other unknown modules
fail. `$initstate` gets a typed extension declaration, and the asynchronous
FIFO gets a containing standard global clocking scope for `$global_clock`.

All formal views and tasks are required, including every hart-cache
maintenance configuration. The checker inventories the complete matrix,
with no deferred views or source-error exceptions. To record diagnostics
and elapsed times for every case:

```bash
./scripts/frost.py run python3 tests/slang_frontend.py --report /workspace/slang-results.json
```

Production synthesis views promote `implicit-net`, `port-width-expand`,
`port-width-trunc`, `width-trunc`, `inferred-latch`, `case-overlap`,
`case-incomplete`, `unconnected-input-port`, and `shift-count-overflow` to
errors. Simulation and proof views retain their existing warning severities:
their partial-port harnesses and narrow abstract geometries need a separate
warning audit. Noisy sign/arithmetic and intentional empty-output warnings
remain advisory throughout. This checker complements synthesis and proof
execution; it does not use standalone `slang --lint-only`.

## Test runners

### `test_run_cocotb.py`

Both dispatch targets run in Unit Tests F.
`./scripts/frost.py cocotb dispatch` takes INT operand values from the RAT
lookup. `./scripts/frost.py cocotb dispatch_raw_int_rf` sets
`RAW_INT_RF_VALUES=1`, as the processor does, and takes them from the bypassed
integer register file.

The bench drives distinct values on the lookup and register file inputs to
check the four INT read ports, x0 masking and slot-2 read-after-write
dependencies. Both slots check the FP station's integer source with `fmv.d.x`.
Slot 2 checks the operand multiplexer while FP compute issue is held for slot 1.
The bench checks both forms of a move paired with a load, including
an older renamed source and a move onto itself. A seeded run varies register
addresses, producers and station routing across 128 bundles per mode. The
log counts the directed and random port checks, including split packet
readiness and registered repair requests.

Run the scalar floating-point checks with `./scripts/frost.py cocotb <target>`.

| Target | Checks |
| --- | --- |
| [`fp_engine_equiv`](../verif/cocotb_tests/ex_stage/test_fp_engine.py) | Result bits and flags at half, single and double precision against Berkeley SoftFloat, including boxed neighbors of exact cancellation, each upper bit of a half box, half ties on both sides of the normal boundary, RV32/RV64 clipping and multiply and divide rounding boundaries. Later exact digits cover subnormal midpoint quotients, exact binary squares and their neighbors. A separate case measures engine latency against per-operation limits and requires exactly three cycles for normal H-to-S, H-to-D and S-to-D conversions. |
| [`fp_div_equiv`](../verif/cocotb_tests/ex_stage/test_fp_engine.py) | The same SoftFloat comparisons and kill checks with scalar FDIV and FSQRT routed to the unified radix-16/radix-8 `fp_div_unit`, including root digit transitions, the early return cycle for exact roots and quotients at later digits, and cancellation during subnormal normalization. |
| [`fp_fma_pipe_equiv`](../verif/cocotb_tests/ex_stage/test_fp_fma_pipe.py) | Half-, single- and double-precision adds, subtracts, multiplies and fused operations streamed through the pipeline. The bench checks result bits, flags and seven-cycle slot order across a bubble and a reset with two operations in flight. |
| [`fp_shim`](../verif/cocotb_tests/tomasulo/fu_shims/test_fp_shim.py) | Fast-path latency, issue after completion, result tags, flush handling and the format each unit takes from the instruction bits. |
| [`fplat_probe`](../sw/apps/fplat_probe) | Dependent chains (including H/S/D square root), independent streams and pointer walks check results, retired instructions and minimum cycles in the full processor. The registered build bounds dependent and independent add, multiply and FMA, dependent fast-pipe sign-injection and min/max, dependent divide at both precisions, and double-precision load-to-use. |

Both FP equivalence targets exercise kill and reset and change the live opcode, rounding mode and
operands after launch. They check one completion from the selected unit
per surviving request, including results already visible when a kill or
reset arrives. The cancellation sweep launches a different operation at
the first idle cycle, checks its distinct result and flags, watches 400
quiet cycles, then replays the original request. A separate generated pass
chooses kill delays from 0 through 31 cycles.

The following targets also run `test_fp_boundaries` alongside their existing
sweeps. To select just the directed cases on one target, run
`./scripts/frost.py cocotb vec_fp_lane --testcase test_fp_boundaries`.
Replace `vec_fp_lane` with any target in the table. Set
`FROST_FP_BOUNDARY_SEED=1729` before the command to replay a different
order. The default is `0x5eed`. Every seed must accept and check every
[directed case](../verif/cocotb_tests/fp_boundaries.py). The log records
the seed and counts for accepted requests and checked returns.

| Target | Additional checks |
| --- | --- |
| `fp_engine_equiv`, `fp_div_equiv` | Signed fused ties and their neighbors, conversion midpoints and adjacent source encodings, integer clipping, division residuals and squared midpoint brackets for square root. |
| `fp_fma_pipe_equiv` | Interleaved H/S/D requests across alignment gaps, clamp edges, cancellation limits, NaN payloads and malformed boxes. |
| `vec_fma16`, `vec_fma32`, `vec_fma64` | Both retained parities and signs at zero, minimum normal and overflow, all four fused sign combinations near minimum normal, tininess after rounding, dominant addends and active versus ignored NaNs. |
| `vec_fp_lane` | H/S/D arithmetic and NaN classification, exact and adjacent quotients and square roots, signed and unsigned conversions and FP narrowing including round to odd. |
| `vec_fp_overlap_v{128,256,512}`, `vec_fp_overlap_reg_v{128,256,512}` | First and last beat exceptions, masked lanes, reset after a forwarded launch and mixed-width operands. |

The lane and standalone FMA checks also reject copies of a return with
a corrupted result bit or inexact flag. The overlap checks track NV,
UF+NX and OF+NX for each instruction separately. Only complete unmasked
FP32/64 operations can forward. The masked dependency must wait for
writeback. A reset cancels each pending owner and the bench checks
24 quiet clocks. The producer retires as the consumer launches its last
forwarded beat. At VLEN 128 the two FP64 lanes share a single beat, so
even a reset after the first launch cancels only the consumer.

`vec_operand_widths` checks EEW=1 mask-source aliases, vector versus scalar
source fields and the old destination read by widening multiply-accumulate,
on `vec_arith_legality`, the legality module that dispatch's registered check
uses. Both width benches check matrix operand alignment and overlap. The
accumulator uses eight registers at VLEN 256 and sixteen at VLEN 512.
The cases cover both ends of the destination group and adjacent sources.
The legal controls include an upper-half overlap for widening addition,
which does not read the destination as an accumulator.
The `verif/testrig/vector_source_widths_integer.S` trace checks these classes
against the architectural reference with `test_testrig.py --trace
../verif/testrig/vector_source_widths_integer.S --vlen 128` from `tests/`.
The registry entry sets `FROST_VECTOR_TEST_FP`, which adds the floating-point
cases: FP vector and scalar source fields, reduction seeds and the wide
destination read by widening fused operations. The companion
`vector_source_widths_fp.S` trace checks them against the reference. Its
`vfwmsac.vf` pair checks a legal disjoint source and an illegal overlap
between the narrow source and the wide accumulator.

`TEST_REGISTRY` defines every simulation target: benches for CPU and SoC
blocks, directed CPU tests, and applications from `sw/apps/`, which the
runner compiles first. A failing RTL assertion fails the simulation.

`./scripts/frost.py cocotb cpu_top_vector_store_routes` checks CPU-level
vector stores at VLEN 128 across direct, buffered, and direct scalar store
drains in succession. It observes the older scalar store's route and the
vector descriptor's admission, then checks that dependent scalar loads
see the vector data, the untouched tail word, and a younger scalar
overwrite. Loads after the fence check the drained contents again. The same
target runs the vector memory-region checks at the end of low BRAM and on
Svpbmt BRAM pages, listed in the table below. It also
follows the older store's own drain: its write reaching the L1D, the L1D's
store count showing it in flight, then the count and the L1D's pending-store
flag clearing and the write buffer reporting empty. The store queue folds the
flag and the buffer state into its committed-empty output, so the bench reads
them directly, along with the count the flag is derived from. None of them may
show a drain in progress from the cycle the vector unit commits to the store
until its descriptor is admitted, and the drain must finish before that commit.

`./scripts/frost.py cocotb x3_wave1_combo` runs three cases at VLEN 256
with a 64 KiB L1I, coherent cached memory and 64-byte L2 lines. The first checks the
data in every vector lane across a page boundary, then exercises prefetch
aging and rearming. The second streams up to the last DDR line and checks
accepted AXI reads and responses. The third checks that coherent DMA,
scalar doubleword and byte stores, loads of other lines, and cache block
maintenance preserve the expected data while L2 prefetch and L1D write
overlap are active. DMA repeats its writes until the first read of the flag
retires. A fence orders the racing scalar stores before that poll. The vector
copies follow the poll.

| Peripheral test | What it checks |
| --- | --- |
| `uart_echo` | Interactive echo, then fresh boots for a valid 8N1 byte and a 10.25-bit low. The bench checks the synchronized start and stop samples, one FIFO transfer, LSR, IIR, RBR and one APLIC source 1 interrupt per trial. The valid frame delivers `0xa5` with no errors. The break delivers one zero with FE and BI and no extra byte on release. |
| `uart_mmio_repro` | Directed BRAM SoC checks for empty RX reads, 16550 FIFO clears, DLAB divisor-latch accesses, and line-status/RX/THRE interrupt priority. Under a held break, both a native `UART_RX_DATA` pop and a 16550 FCR RX clear reset the break acknowledgement. The queue stays empty while RX remains low, and a fresh break reports line status after mark. |
| `dma_errors` | Read, data-write and status-write errors, interrupt lifetime on accepted and rejected restarts with an ACK control, and two-line copies with disjoint and overlapping buffers. The responder makes writes visible on completion. |
| `dma_torture` | Cached DDR copies, CPU coherence, atomics, completion interrupts, abort and reuse. The app checks byte-granular fill masks and guard bytes in both beat modes, local loads during a store miss, and alternating stores interleaved with cache replacement and DMA writes. The bench samples raw APLIC source 3 across two starts without ACK and checks write completion before the second source read in both overlap directions and a disjoint copy. |

[`directed_traps`](../verif/cocotb_tests/test_directed_traps.py) checks
ECALL, EBREAK and illegal instructions against an addressed program in
`cpu_tb`. In the return tests each handler reads the saved PC, cause and
trap value, advances `mepc` by four and returns to a unique marker.
A separate FP program checks all five accrued flags across two pairs of
retirements, including a comparison targeting x0. Its handler checks that
only the older divide raised flags, clears them and checks a new inexact
result. The timer sweeps sample
both retirement ports on every clock. They repeat the ALU and load streams
with a serializing `mscratch` read to force stalled fetches and require MTIP
injection during backpressure. The next
unretired PC, including NOPs, determines the exact interrupt `mepc`.

With RVY enabled, `directed_traps` resets the core as a register write or jump
retires and checks the restored register tags and PCC. It checks that a
refused instruction fetch cannot select an atomic, a jump or the paired
copy/load path, and that SC.Y, SC.D and LR.D with the reserved base x0 trap
with no atomic flags at the ROB head. A refused branch or jump must not add
a branch-history entry or train fetch, including when a younger branch
redirects before the fault retires. The test covers first-slot JAL and JALR
and checks that a permitted branch still owns one entry and trains fetch
beside a refused ADDI. A loop ends in a
compressed jump just below the PCC's exclusive top. The test requires a
predicted pair and checks that the second slot uses the in-bounds target at 16
even though the sequential PC is 48.

| Branch prediction test | What it checks |
|---|---|
| `ittage_predictor` | Indirect target allocation, provider confidence, usefulness across a target replacement, lookup capture and convergence of independently initialized table copies. |
| `bpred_probe` | Checks the retired count and at most 32 mispredictions per 256-call phase. Reports slot-2, jump-table and correlated-branch results. |
| `tage_predictor`, `tage_predictor_halfword_key` | Tagged direction hashing over `(6, 18, 54, 128)` history bits, dual-table allocation (`ALLOC_MAX=2`), weak-provider alternate-counter updates (`UPDATE_ALT_ON_WEAK=1`), dynamic `use_alt_on_na` weak-provider override (`USE_ALT_ON_NA=1`, saturation bounds, hold stability, and reconstructed raw-provider usefulness training), post-flop 64-entry 2-way tagged loop predictor (`LOOP_PRED_EN=1`, fixed-trip learning, exit and safe-body overrides, iter-0 direction flip, exceeded-trip reset, false-exit and lagged-exit self-healing, 2-way age eviction, halfword isolation, hold stability, and unconditional owned-counter raw-provider usefulness training across delayed commits after loop confidence clears and evictions), provider and usefulness counters, forwarding between back-to-back trainings and table copies. Random rows and 6,000 random clocks of lookups and trainings are compared with a scalar predictor ([`scalar_tage.py`](../verif/cocotb_tests/scalar_tage.py)) that looks up one instruction at a time, for all four halfwords of a window. The first key clears `HALFWORD_KEY`, so the halfwords of a word share entries. The second sets it, as in the core, which gives them separate entries. |
| `mispen_probe` | Requires all 30 UART rows, positive cycle and instruction counts, and more conditional misses in the varying run than in the predictable run. |
| `pd_itt_slot2` | Checks that a slot-1 branch veto keeps its fall-through when a killed slot-2 JALR has a trained target. The callee checks its return address and call count. |
| `bpred_trap_pair_test` | Checks fetch pairing, PD redirect suppression, and exact trap/return state across `ebreak`, `c.ebreak`, `ecall`, `xret`, trapping `wfi`, and reserved compressed and 32-bit encodings in both slots and both orders under ITTAGE and TAGE hits. |
| `fefuzz_1`, `fefuzz_4`, `fefuzz_7`, `fefuzz_11`, `fefuzz_13`, `fefuzz_19`, `fefuzz_22`, `fefuzz_23` | Front-end fuzzer, one generated program per seed: conditional branches, direct and indirect calls, jump tables, returns and loops in mixed encodings and alignments. The UART seed and signature must match the requested program. Each boot requires at least one accepted indirect-target hit, one fetch redirect each from direction slot 1, direction slot 2, backing BTB and indirect prediction, and one early recovery inside the generated code. Reset separates the two BRAM counts. The generator does not exercise traps, interrupts or FENCE.I, or compare restored direction history or return-stack contents. |

`directed_traps` checks the first saved cause and vectored target when a
timer becomes pending as an IMSIC update retires. In M and S mode it checks
that enabling delivery, lowering the threshold, enabling an identity or
setting its pending bit gives the external interrupt priority. With delivery
off, clearing or claiming the identity must leave the timer eligible.

The same bench aligns an HPM counter overflow with a `stimecmp` commit in
M and S mode. It checks when the registered comparison raises STIP, then
checks the saved cause, return PC and vectored target. STIP wins with STIE
set and LCOFI wins with STIE clear. A `stimecmp` read, an STCE change and
an `mscratch` write each keep the single-cycle interrupt refresh.

`test_irq_aliases_before_mret` uses 96 seeded instruction sequences in
`directed_traps`. While M interrupts are globally masked, the hart sets
pending and enable bits, edits their S aliases and reads both TOPI CSRs.
An independent model checks the readbacks, the first interrupt taken on
return to U, the saved PC, status and cause, and the direct or vectored
target. The test holds interrupt levels stable across MRET.

It also checks that a one-cycle MTIP wakes a WFI while a younger taken BEQ
recovers. That case zeroes the BEQ's bimodal counter and the TAGE tables
after reset, so the BEQ predicts not taken even under random-start table
initialization.

The [raytrace test](raytrace_uart.py) checks CPU UART writes on every run.
It expects the selected dimensions (24x12 by default or 76x44 for the full
picture), then the numbered preview and final rows in order. Each group of
four base64 characters encodes one RGB pixel. The preview samples must match
the top left of each 4x4 block. Only final rows contribute to the received
CRC-32, which must match the fixed reference for that size. The guest must
also report that checksum and pass.

The [demo tests](test_demo_show.py) send host-rendered frames and damaged
streams to both receivers. The presenter applies the same checks to a pipe,
a live display and a terminal too narrow to draw. Its closing table requires
final statistics with measured cycles and retired instructions for both
rendering and the CoreMark® timed loop. The loop cycles must equal CoreMark's ticks.
The staging check follows `hw/rtl/frost.f` and its nested filelists to verify
that their inputs reach the Docker build paths. It also checks the active
Makefile includes for the demo's native and application builds and the project
modules statically imported by `sw/apps/compile_app.py`.

`wfi_seed_recovery` disables fast-BTB steering and masks backing-BTB hits,
ITTAGE hits and cold returns in PD. It holds the JAL's allocation-time recovery
request (`jal_launch`) low so the jump recovers at commit, and holds retirement
at an older WFI.
The bench raises the external interrupt once the direct JAL and its
fall-through WFI are both in the ROB. Each run must see the younger WFI at
the valid head during commit recovery and see it flushed. The interrupt
resume PC must hold the linked JAL target until that target retires. Each
run has a 20,000-cycle limit. If the bench never wakes the older WFI, the
timeout reports the expected ROB sequence with all three instruction PCs.

`vec_vtype_tracker` checks register and immediate configuration allocation,
the delayed ROB in-flight indication, architectural reload, full flushes
and checkpoint restore. `vec_vtype_handoff_test_v128/v256/v512` execute a
register-form `vsetvl` immediately followed by `vadd.vv` from the reset
`vill` state. They check for spurious traps and save all three register
images to check every 64-bit sum. With the vector unit,
a simulation check in `cpu_ooo` compares the tracked nine-bit geometry at
allocation with the CSR geometry at retirement. Configuration and CSR
tests check the architectural upper bits separately.

`vec_vstart_reload_test_v128/v256/v512` check that register/immediate
configuration and a CSR write of nonzero vstart, followed by a vector load
or store, do not make the next legal arithmetic instruction trap. They use
mixed masks and restart values 1 and vl-1, and retain delay controls around
the CSR write. A delayed branch with immediate or register configuration
checks that a surviving load clears `vstart` for a target add. When the load
and a vill-setting `vsetvl` are discarded, the target add traps with
`vstart=1` and the original configuration survives. The tracker bench also
checks allocation while architectural reload is pending. `vec_vtype_tracker.sby`
checks the surviving clear through
reload and checkpoint recovery, and the tracked `vtype` in every cycle.

`vec_state_test_v128/v256/v512` clears VS through `mstatus` and `sstatus`
and runs all six CSR instruction forms on all seven vector CSRs, plus
`vsetvli` and `vmv1r.v`, from M, S and U. It checks precise illegal traps,
unchanged destinations, and the CSR values after re-enabling VS.

`vec_vsetvl_test_v128/v256/v512` checks that the reserved configuration
opcode traps and preserves vector state and `rd`. Reserved immediate type
bits retire with vill, zero `rd`, `vl` and `vstart`, and Dirty VS.

`vec_source_eew` rejects v0 data operands in masked instructions and checks
legal scalar-zero operands, unmasked v0 sources and mask destinations, on the
four-class `vec_lmul_legality` that builds without the vector unit use.
`vec_source_eew_test_v128/v256/v512` check illegal-instruction cause and
fault PC, trap value, unchanged destination registers, `vstart` and
`mstatus.VS` for masked instructions that use v0 as data, mixed-width
accumulator aliases and FP broadcasts with a nonzero vs2.
`vec_mem_source_eew_test_v128/v256/v512` do the same for vector loads and
stores that read one register at two widths. They check masked stores of v0,
masked indexed accesses with v0 as the index, and indexed stores whose data
and index groups overlap at different widths. Each has a legal neighbor.
Reserved loads preserve every destination register, including both segment
fields, and reserved stores preserve the entire range they could write. The
`verif/testrig/vector_source_widths_memory.S` trace checks those encodings
against the architectural reference.
`vec_mem_reserved_forms_test_v128/v256/v512` exhaustively enumerate the 8,192
unit-stride-class (`mop = 00`) vector load and store encodings across both
opcodes, all 32 `lumop`/`sumop` values, all 8 `nf` values, both `mew` values,
all four vector widths and both `vm` values. The sweep checks the fault PC,
cause and `mtval` for every reserved word and executes every defined word.
With tile transfers enabled at e64,m1 the counts are 7,722 reserved and
470 defined. Otherwise they are 7,978 and 214. All configurations test
256 whole-register alignments under `vill = 1` (136 legal and 120 illegal),
including unchanged memory, destination registers, `vstart` and `mstatus.VS`
on traps. A Spike negative control forces a trap in the fast legal table
and requires failure even when diagnostic replay succeeds. CI runs the
default and tile-only cases at VLEN 256. The other lengths are available
by name. Spike and Sail use base vector encodings at all three lengths.

Whole-register transfers under `vill` and mask transfers at partial-byte
lengths check the exact write extent, adjacent registers and guard bytes.

Run the memory-region checks with `./scripts/frost.py cocotb <target>`.

| Target | Memory-region check |
| --- | --- |
| `cpu_top_writethrough` | Sv39 NC and IO stores to write-through BRAM retire before the error response. SW checks SLVERR. S-mode SD checks both SLVERR and DECERR. The hart must latch the store's physical address and stop without retrying the store, retiring the fence or issuing the following load. |
| `cpu_top_writethrough` | IO loads at PAs `0x18003` and `0x18006` each issue one Device read with the original byte or halfword size and `ARCACHE=0000`. |
| `cpu_top_writethrough` | Fetch at the end of executable low BRAM, Bare and Sv39: a compressed parcel at `0x1fffe` and a word at `0x1fffc` execute, while a word split across `0x20000` and sequential fetch past it raise cause 1 with `mtval=0x20000`. |
| `cpu_top_writethrough` | AMOADD.D and LR.D return the last doubleword below `0x40000`. AMOADD.D also issues a write and updates the full doubleword. Both raise access faults at `0x40000`, causes 7 and 5 respectively. A misaligned LW raises cause 4 at `0x3fffe` and cause 5 at `0x40001`. No faulting access reaches the bus. |
| `cpu_top_writethrough` | A Svpbmt NC byte load and NC and IO byte stores to write-through BRAM each issue one transfer with the original byte address and size and `AxCACHE=0000`. |
| `cpu_top_vector_store_routes` | VLE64 and VSE64 that run past `0x40000` load both complete doublewords or update all 16 bytes before element 2 faults with cause 5 or 7, `vstart=2` and `mtval=0x40000`. |
| `cpu_top_vector_store_routes` | e32 vector loads and stores to Svpbmt NC and IO pages of write-through BRAM issue one four-byte transfer per element, in element order, with `AxCACHE=0000`. The test checks all four returned or written elements. |
| `ddr_dma_reset` | Two fenced S-mode loads through an Sv39 NC or IO alias must reach the coherent home separately. The first fills a cold line in L2 way 0, and the second hits that line without another DDR read (on systems with a coherent DDR cache, CPU and device accesses to DDR share L2, and non-cacheable and I/O reads of DDR can still hit there). Separate cases verify that an NC store, an IO store (store and reload through the same mapping) and a finished coherent DMA fill each survive `fence`, `cbo.inval`, `fence` and reload while writing back to DDR. |
| `platform_asic_bram` | With the ASIC SRAM macros and the default platform RAM size, loads at `0x1fff8` and `0x20000` must both return OKAY before the terminating ECALL. |
| `platform_no_cached_tier` | At `0x80000000`, LD (including after an SD to that address) and LR.W fault locally with cause 5. AMOADD.W faults locally with cause 7. VLE64 faults on DECERR with cause 5. Each trap must report the faulting PC and the DDR address in `mtval`. |
| `rvfi_no_cached_tier` | The standalone RVFI platform must return the programmed doublewords at `0x20000` and `0x3fff8` with its default RAM size. VLE64 and VSE64 at `0x80000000` must receive DECERR without returning low BRAM data or enabling a BRAM write. Their fault causes are 5 and 7 respectively. |

The standalone `frost_cache_errors` bench checks full-line no-fetch installs
on a cache with no probe port. It holds an older dirty write-back, checks
that a replacement of the same line waits, and verifies both generations
at the downstream bus. It also holds invalidate-all across a failed
read and a late fill, then checks that the next load fetches fresh data.
The hierarchy bench drives dword stores on its probed CPU port.

The Zicbom programs and cluster benches run the following cases.

The programs read back `CBIE` as `3` (`11`) and execute every permitted
`cbo.inval` as `cbo.flush`. On systems with a coherent DDR cache, CPU and
device accesses to DDR share L2. Non-cacheable and I/O reads of DDR can still
hit there, so writing dirty data back on `cbo.inval` prevents discarding
NC/IO stores and coherent device writes. The nine hashed-set evictions check
the word at offset 16 and reload the complete line after successful DDR
write-back.

| Registry entry | Checks |
| --- | --- |
| `cbo_mgmt_test`, `cbo_mgmt_test_assert` | Cacheable DDR, low BRAM and device accesses, S/U privilege gates, `CBIE=11` readback with flush-on-inval dirty-line write-back, finished coherent DMA write surviving `cbo.inval`, translation faults, and ordering with stores, atomics, DMA and timer interrupts. |
| `svpbmt_cmo_test` | Cacheable, NC and IO mappings of the same physical block, with per-operation DDR write checks confirming that `cbo.clean`, `cbo.flush` and `cbo.inval` all write dirty data back to DDR, plus NC/IO stores (store and reload through the same mapping) and a finished coherent DMA write surviving `fence`, `cbo.inval`, `fence` and reload. Each opcode runs immediately before a load for all nine pairs of cacheable, NC and IO mappings. The monitor checks dirty bytes and requires a successful DDR response before the home offers the grant. Nine eviction windows check writeback and reload. |
| `nic_cmo_loopback` | Eight transmitted payloads and descriptor completions while the CPU cleans packet blocks that DMA is reading, in both memory tiers. |
| `coherence_home`, `coherence_home_equal` | An older DMA fill, a management request and a younger DMA read complete in order with 64-byte and 32-byte home lines. |
| `coherence_cbo_mgmt`, `coherence_cbo_mgmt_fast_tag` | Dirty private and home copies, either dirty sector, absent blocks in fully dirty sets, clean lines, DMA and write-backs in flight, with default and direct tag launch in the home. |
| `coherence_cbo_mgmt_misses`, `coherence_cbo_mgmt_equal_lines`, `coherence_cbo_mgmt_links` | The same data and ordering checks with three miss endpoints, 32-byte home lines or registered links. |

The Svpbmt and `cbo_zero_pages` benches check the marked physical block and
its contents against the program's store patterns and freelist addresses.
The watch observes the hart's CMO request and completion or the L2 victim
selection on the CPU clock. On the DDR clock it pairs AW and W in either
order, checks every byte and strobe and requires a successful B by ID for
each dirty home line before CMO completion and the fenced window close.
A 64-byte block can require two separate 32-byte write-backs.

The `coherence_endpoints`, `coherence_endpoints_single`, and
`coherence_endpoints_wide` unit benches exercise channel layout, delayed grants,
identity reuse, independent probe queues, keyed PutAck cancellation, errors,
and cluster reset. The wide case uses 56-bit physical addresses and 16 fill
identities. Admission checks cover every request identity and opcode in both
epochs, including each hart's eight class-3 line-client identities and its
dedicated Zicbom identity.
The `coherence_endpoints_local` and
`coherence_endpoints_local_wide` benches apply the same checks to request
endpoints with separate phase occupancy registers.
`test_coherence_endpoint_build.py` elaborates and synthesizes these geometries, checks the six-bit home-ID capacity boundary, rejects invalid
parameters, and checks cached, cache-disabled and DMA-disabled CPU builds.
All CPU configurations use the coherent interfaces and their ordinary source
filelists.

`imem_predecode_line` compares generated metadata with RTL for every 16-bit
parcel in both halfword positions. Its slot-2 checks exclude native SYSTEM
except funct3=100, MISC-MEM, AMO, FP-compute, OP-V and OP-VE instructions. Zimop
instructions can lead a pair or start slot 2. `imem_predecode_fast_replica`
and `imem_predecode_capacity` enable the optional metadata banks and apply
that rule through programming writes, bank swaps and overlay boundaries.
The fast replica bench holds both resets before the first simulation step
and checks that reset preserves every physical memory row.

Run the following app-free benches with `./scripts/frost.py cocotb <key>`.
Unit Tests H runs every key with coverage. Each run requires all the listed
cocotb functions to pass. The directed cases use seed `20261219` by default.
The log reports accepted and checked cases. To exercise the comparator,
set `FROST_BOUNDARY_NEGATIVE` to the control name in the last column.
For example, `FROST_BOUNDARY_NEGATIVE=cdc_reset_sync ./scripts/frost.py cocotb cdc_synchronizers`
must fail in `stopped_clock_release`.

| Registry keys | Function and scope | Negative control |
|---|---|---|
| `imem_sideband_scalar_bank` | `scalar_overlay` checks all seven predicates per parity against the predecode software model. With independent 7 ns write and 11 ns read clocks it loads a sparse image, reads all four rows, repeats misses, checks disabled reads and programs both stored and alias addresses. The fixture drives the previous response directly. The parent retains its phase-related clocks. | `imem_sideband_scalar_bank` |
| `generic_regfile`, `generic_regfile_int`, `generic_regfile_fp` | `register_array` checks the default 2R1W file and the 64-bit 4R2W integer and 6R2W FP files. It checks every read port before and after writes, all enable masks, stall and highest-port priority. Each protected row-zero copy must retain its unspecified initial value. FP row zero is writable. | `generic_regfile` |
| `sdp_dist_ram_init_min`, `sdp_dist_ram_init`, `sdp_dist_ram_init_wide` | `image_and_overwrites` checks the first and last rows in a 2×32 RAM and sparse images in 8192×1 and 8192×32 RAMs. It checks initial asynchronous reads, disabled writes, overwrites and independent read and write addresses. Image holes have no expected value. | `sdp_dist_ram_init` |
| `cdc_synchronizers` | `sampled_levels` compares four independent bits with destination-edge history across single-bit transitions and synchronous resets. `stopped_clock_release` checks asynchronous assertion, restart offsets, early taps and a second pulse just before release. Both sweep stages 2 through 5, including the two depths used in the design. Digital simulation does not model metastability. | `cdc_sync`, `cdc_reset_sync` |

The [distributed RAM proof](../formal/README.md#distributed-ram-readback)
checks `sdp_dist_ram` from its normal all-zero startup state.
The IMEM and initialized RAM benches drive write clocks and enables
idle before HDL evaluation so that a randomized initial clock cannot
overwrite the image. Set `FROST_RANDOM_START_SEED=3731` to exercise
random power-up with the same directed inputs.

`coherence_dma_ingress` and `coherence_dma_ingress_8` issue all four or eight credits before G and check reordered
G/C/U, full identities, streaming hints and reset at response presentation.
They check stop before the first stalled edge, hold a stalled D through
stop and keep its queued successor off D. When two write releases compete
with a read during stop, the tests check the order, data and error bit of
all three responses. `frost_cluster_memory` pulses reset for one edge and
checks the home, links, fabric and RVY tag controller together. It also
checks that the ingress and
home accept the same selected read or write on the first stop edge. It
also checks for exactly one response when stop follows a read grant or
coincides with a write release, then verifies ID reuse after reset. The
`coherent_axi_ingress` benches connect the AXI bridge to that ingress with
independent home peers. They hold four results behind C, fill four or eight
credits with U blocked, and present another request. The peers check stalled
line, D and C offers, all 20 main TIDs, read responses from G+2 and outstanding
responses due at U+1. Both standalone and connected bridge benches predict
segments, byte effects, allocation hints and AXI response eligibility from the
accepted AXI transfers. They stall R with every read ID occupied, track IDs
through each segment's last R transfer, and watch for duplicates after drain.
`FROST_DDR_MODEL_SEED` varies these peer schedules and the Python AXI memory's
reset and mux traffic reproducibly. Leaving it unset keeps the per-test seeds.

The connected and standalone `axi_coherent_bridge` tests predict each
ordered line segment from accepted AXI inputs. They check the exact mask
and enabled bytes, snapshot reads in line acceptance order, and check every
B and R offer outside reset against earlier handshakes. During reset the
master discards held responses and continues drawing BREADY and RREADY
so the seeded traffic schedule stays the same. The bridge's handling of stray
strobes has a separate malformed-input test. `axi_mux` checks the granted
port, ID prefix, W stream and full byte image. Its direct peer tests also
exercise W before AW, simultaneous AW/W and next-cycle responses.

Set `FROST_DDR_MODEL_SEED` to replay the Python peers' randomized schedules.
Without it each scenario has a fixed seed. The mux peer allows ordered ID
reuse and interleaves R beats across IDs. The platform DMA reset peer reserves
a bridge ID on AW or AR until the corresponding response. The
`line_port_axi_bridge` suite drives adjacent R and B replies and simultaneous
offers with a held B. At the board DDR boundary, `soc_axi_slave` issues
eight reads and four writes before any response, then checks reordered
IDs, data and errors while B stalls across R transfers. These schedules
use external cocotb memory peers.
The SystemVerilog behavioral DDR used by the L2-line suite still inserts a
bubble between responses on the same channel.

Two explicit cocotb targets check DDR alias reads overlapping BRAM instruction
fetches on a common clock. `cluster_alias_two_fetch_progress` drives
`cluster_alias_read_tb`, which connects the read channels of
`frost_cluster_memory` to `soc_axi_slave`. The bench supplies DDR and
BRAM data and sends the local alias read back through the cluster's
coherent ingress. The slave must accept one or two fetches before a
cold fill reaches DDR. A warm read with two fetches requires no
further fill. All replies must match and the fabric must drain.

`cluster_alias_redirect` runs a hart on `platform_top`. The bench forces the
cold conditional branch to predict not taken by holding the bimodal direction
low and masking tagged predictor hits. It releases both controls when the
execute redirect reaches the target. It sweeps 2, 4, 6, 8, 10, 12, 14 and
16 dependent adds before the taken branch, records from AXI handshakes
whether the fill reaches DDR before or after the second target fetch leaves,
and fails if either order is missing. Both fetches must queue
while the alias owns the local port. The fill, load, fetch lines and UART
byte must match the programmed images.
Run either target by name with `./scripts/frost.py cocotb`.

The `soc_axi_slave` unit bench tries all 24 address orders with local
replies delayed until DDR responds. It also checks same-ID reads across
backpressure, simultaneous dequeue and replacement, and reset of a full queue.

`coherence_home_array` and its BRAM and packed-tag variants check concurrent
tag decisions, explicit row reads and masked updates, including the banked
UltraRAM form. They track the token and row at each read and update stage
and verify that `o_resp_spec` holds through stage
`DATA_READ_LATENCY - 1` and clears at stage `DATA_READ_LATENCY`. They exercise physical-row
aliases, live victim exclusions, continuous read/write contention and reset
with responses in flight. The `coherence_array_reset_*` and
`coherence_home_array_reset_*` benches exercise both reset modes in block RAM
and UltraRAM. They check every set and way after cold and populated resets,
replacement choices for every exclusion mask, preservation of data RAM, and
a write in flight through reset, including a five-cycle home data write.
The private-array benches alternate data and skipped-data hits, hold replies,
and check replacement choices at the following lookup in each set.
For an early reply they hold ready low through the data return. A miss
requesting only hit data and a hit requesting only victim data must both
report an available way and keep the reply stable with data valid low.
They check duplicate-tag priority, modified-only data service, both skip
flags, maintenance visits and excluded matching ways. Data-valid and complete
held responses are checked alongside exact tag-only and data-read cycles.

`coherence_prefetch` and `coherence_prefetch_equal` connect the prefetch
agent and its four endpoints to the home at both line sizes, with the
shipping cap of three data identities. They check identity occupancy
through G, C and U with C and U held, the GrantAck of each lookup before
its fill's memory response, fills that install on their own, a failed fill
that installs nothing, errors, reset and fatal stop, demand joins, dirty recalls, a PutM
accepted beside live prefetches of its line, marked DMA fills, progress
with every hart and DMA completion slot, every engine's result buffer and both
PutM controls full, and instruction and data
streams on one line, where no line is requested twice while an identity
holds it. Each vector line ID trains on consecutive L2 lines. The tests
check repeated sectors, the eight-read sampling limit, restart on refill,
six overlapping fills with two demand slots available, page transitions,
the cached DDR limit, dirty data, interleaved scalar streams and a paused prefetch
of a line modified by DMA. Misaligned reads, vector
writes and external DMA reads cannot train the table.
The transport driver admits DMA at D and models the ingress's response
pulses after read G or write U. Production admits a DMA request at the
ingress, a stage before D, and its pause starts there; the pause proof
covers the production credit accounting. Directed cases hold
DMA C and U beyond the pause interval: reads allow prefetch admission after
their response, while writes keep admission paused until their release and
response.
The `coherence_prefetch_contention*` benches report demand service for competing
streams, dirty replacement, DMA and combined dirty/DMA pressure with
prefetch enabled or disabled.

`coherence_stream_dirty` injects a failed L1D hint grant with and without an
attached load or LR. It checks the Error completion and release, then checks
that the demand acquires the sector again and responds to its own grant.

The standalone `cpu_top_vector_store_retry` and `cpu_top_vector_store_retry_link1`
cases run a 480-byte e8/m8 store at VLEN 512 followed by four scalar misses
in the final sector's L2 set. They check all 15 sector writes and replies, a
same-ID retry with all four ways pinned, the following load and the full
512-byte image including the untouched tail. The companion
`coherence_cluster_vector_retry` and `coherence_cluster_vector_retry_link1`
cases replay the sector arrivals at the line client with eight L1D and eight
home miss slots. They sweep eight refill phases with 128 more scalar loads,
check service during contention, then check drain and readback. Each includes
an all-ready control. The suffix selects one memory link stage instead of zero.

The Cocotb runner accepts `L1D_STORE_RECORDS` overrides of 2, 4 or 8 for the
cluster fixture. The store ring wraps at the width of its binary index.
With RVY, `coherence_store_buffer` changes a younger record's tag as a pop
promotes it. It checks the new tag, the bytes forwarded to the head and
the same bytes after the staged write reaches RAM.

`coherence_home_completions`, `coherence_home`, `coherence_home_rowread`, `coherence_home_equal`,
`coherence_cluster` and `coherent_cut` check the one-hart S/M controller, inclusion, pending writes, atomic bridges
and CPU observation cuts; `coherence_home_rowread` runs the UltraRAM home with `PARALLEL_READ=0` so row reads after the decision and probe replies ahead of row data are exercised, and `coherence_cluster_misses` runs the cluster cases with three L1D request endpoints. `coherence_cluster_misses_link1` and `coherence_store_pressure_link1` repeat their cases with one register stage between the L1D and the home (the harness's `LINK_STAGES`). Home cases hold every memory fill while resident
requests execute, preserve waiter order across an older writer, check
current data on waiter reentry, sweep fills, puts and dirty probe updates
across parallel way reads of a set, verify that `DMAWrite` and Zicbom lookups
skip parallel way reads with `FAST_TAG_LAUNCH` off and on, and run back-to-back
hit lookups across and within a set.
With RVY, the home checks that a dirty reply replaces the tags of its
own sector, that the other sector retains its array tags and that a
stalled victim write holds its tags together with its bytes.
A standalone home case writes two different images of one dirty sector
in separate PutM slots. It checks that the second slot cannot update
the array until the first acknowledgement transfers, then reads back
the second image after both acknowledgements.
Two DMA reads with an intervening clean,
flush or invalidate check that the later reader leaves the fill's way
available to the management request. Streaming cases check way-0 miss placement,
CPU line residency, dirty hits in other ways and progress after a pinned
way is released, including a live prefetch fill in another way. A masked
DMA write uses a spare way after a new hit pins way 0. Reusing its slot
must restore the original streaming preference. Prefetch
cases check the completion slots
kept for prefetches, the no-fill flag, prefetch fills, the fill reserve and
the last way and write-back slot, and PutM and replacement beside live
prefetches. Clean and dirty recalls, hits, invalid-way fills and a demand
eviction share a window with delayed write responses returned in reverse
order. Data and instruction streams each hold an offer through write-back
pressure and resume after a response. The cluster bench runs prefetches
through its agent port. These tests run in the unit shard. The program shards
exercise the coherent hierarchy in both memory configurations. Whole-L1D
maintenance is active in simulation. Synthesis checks cover both line sizes
at 32-bit and 56-bit physical widths. A four-way L1D geometry check
elaborates the tag RAMs at 32, 48, 49 and 56 bits. The block RAM
configuration also checks all four copies for the hit port.
It checks the change from two packed banks to four when the tag entry
grows from 36 to 37 bits.

Unit Tests G runs the home progress tests. The stale-line, cluster
stress and fill-cycle tests span several jobs. Unit Tests A, D and E run
`ddr_dma_reset`, `ddr_dma_reset_link` and `ddr_dma_reset_stopped`,
respectively.
See the [unit-bench shard budgets](#unit-bench-shard-budgets).
The stress cases vary memory response order and delay, grant and release
backpressure, and masked CPU and DMA writes. They check that every DMA read
matches an installed record boundary in the CPU store stream, using the
probe snapshot when present. They check each buffered record and CPU
loads, store acknowledgements, contributor counts and final sector data.
The cluster stress and home store progress benches ignore acknowledgements,
read replies and coverage events during reset. Outputs can retain their
initial values until the first synchronous reset edge.
A hart load can see a DMA write's merged bytes from write acceptance onward.
A load issued after the write's grant must include that write, subject to
later overlapping writes. The array update occurs between acceptance and
grant. Release retires the DMA request.
A DMA request orders later hart and DMA requests to the same 32-byte sector
at its result, after probe service and the array update, as described in the
[cache README](../hw/rtl/lib/cache/README.md#coherent-one-hart-cache-path).

Each pinned profile requires DMA reads during the store stream, including reads
whose acceptance-to-grant window contains an installed store to the same
sector. The disjoint-byte phase ends with a masked DMA write and three hart reads of
the written doubleword while release is held. Each profile requires a
hart read issued to the same sector strictly between write grant and
release. The profiles also require combined stores, held younger grants
and store installs from borrowed endpoints. The direct-mapped and wide
profiles require two simultaneously live write-backs. The wide profile
also requires AMOs and non-allocating DMA reads.
DMA reads sample up to eight queued scalar writes near the install frontier,
so their acceptance-to-grant windows overlap stores draining from an eight-record
buffer. Cold and random-sector reads remain in the mix. The direct-mapped
profile retains 4000 writes and its floor of seven same-sector DMA windows.

A separate phase races an AMO with a DMA write to the same bytes. The
invalidation orders the two writes. The AMO read and final DMA read must
agree with that order. Memory requests and CPU read responses stall
independently, and cut admission waits zero to three stalled edges.

`coherence_home_store_progress` uses one hart's L1D and DMA with the four-way
128 KiB L1D and four-way 2 MiB home. It requires all eight home fills and
eight store records to be occupied alongside three borrowed store endpoints
and four dirty evictions. Three DMA reads seat behind borrowed stores while
other DMA misses compete for fills. A resident word load must pass the
buffered write to the other word of its doubleword. Its dependent masked
write combines while the store buffer is full, and a load of both words
waits for the writes. The bench bounds the drain after memory resumes and
checks every byte through DMA and in backing memory after flush.

| Registry entry | Seed | Scalar writes | Configuration |
| --- | ---: | ---: | --- |
| `coherence_cluster_stress` | 1 | 3000 | Three L1D endpoints and four home fills |
| `coherence_cluster_stress_direct_mapped` | 11 | 4000 | Three L1D endpoints and direct-mapped caches |
| `coherence_cluster_stress_wide` | 41 | 1500 | Eight L1D endpoints, a larger address range, AMOs and non-allocating DMA |

```sh
./scripts/frost.py cocotb coherence_cluster_stress
FROST_CLUSTER_STRESS_SEEDS=1,2 ./scripts/frost.py cocotb coherence_cluster_stress
./scripts/frost.py cocotb coherence_cluster_fill_cycle_2
./scripts/frost.py cocotb coherence_cluster_fill_cycle_4
./scripts/frost.py cocotb coherence_cluster_fill_cycle_8
./scripts/frost.py cocotb coherence_cluster_completion_reserve
./scripts/frost.py cocotb coherence_full_line_pressure --testcase fence_pair_upper_put_behind_reader
./scripts/frost.py cocotb coherent_zero_c0
./scripts/frost.py cocotb coherent_zero_c0_link1
./scripts/frost.py cocotb fence_pair_drain
./scripts/frost.py cocotb fence_i_pair_drain
./scripts/frost.py cocotb coherence_home_progress
./scripts/frost.py cocotb coherence_home_progress_full
./scripts/frost.py cocotb frost_cluster_memory --testcase streaming_miss_with_dma_ingress
./scripts/frost.py cocotb coherence_home_progress_cpu
./scripts/frost.py cocotb coherence_cluster --testcase stores_combine_behind_a_held_grant
```

`FROST_CLUSTER_STRESS_SEEDS` selects a comma-separated list of seeds and
`FROST_CLUSTER_STRESS_STORES` sets the scalar write count. The registered seed and
store count must meet their profile's coverage floors. Exploratory runs with
a different seed or count report missed bins while retaining data, ownership
and progress checks.
`FROST_CLUSTER_STRESS_TRACE` writes the L1D state before each rising edge to
a path inside the container. Relative paths start in `tests/`. The
[read-turn trace](fixtures/coherence_cluster_read_turn_trace.txt) records
the seed-1 sequence in which an installed load grant must discharge the
read debt before the next store lookup.

The directed fill cases hold younger store grants and seat DMA readers in their
fills: one younger fill with three L1D endpoints (two or four home fills) and
three borrowed fills with eight L1D endpoints and four home fills. The head
store takes the remaining fill, every store drains, and the seated readers
observe the younger stores' data. The completion reserve case gives the home
the fewest completions the harness allows with eight L1D endpoints: ten, one
more than the identities of the hart's demand link. Three younger stores take
borrowed endpoints and seven DMA readers of their sectors compete for the
remaining completions while the head store waits for endpoint 0. The head
store enters the home while readers still wait, and every store and reader
drains. The cluster combining case holds
a store grant and checks the performance events and data for two stores
that combine behind it.

The component cache suites run without an application. Select a full suite
by key. The runner checks that every required case ran, so omit `--testcase`.

```sh
./scripts/frost.py cocotb frost_cache_sequences_32
./scripts/frost.py cocotb frost_cache_sequences_64
./scripts/frost.py cocotb cache_dma_peer
./scripts/frost.py cocotb lq_coherence_port
```

Both `frost_cache_sequences_*` keys use `frost_cache_test_harness` with
32-byte L1 lines, direct-mapped L1D, two prefetch IDs and reordered DDR
responses (seed 3731). The suffix selects the L2 line size in bytes.

* `test_cluster_prefetch_reorder` checks concurrent L1D, L1I, walk, DMA
  and prefetch requests by ID against a byte image. It requires an actual
  out-of-order fill and checks the masked update after a fence.
* `test_maintenance_last_fill` holds a dirty maintenance writeback behind
  the final instruction fill of its L2 line and checks each sector afterward.
* `test_hart_dirty_eviction` swaps the walker and DMA probe targets during
  eviction. It checks walker priority, dirty writeback data and completion,
  probe acknowledgements, releases and requester IDs.
* `test_dma_line_hold` uses the DMA fixture's line-aware load queue. It
  delays invalidate-done by 24 cycles and checks replay, LR cancellation
  and exclusion of matching atomics until the release after L2 acceptance.

`cache_dma_peer` connects the DMA sequencer directly to the load queue,
`lq_coherence_port` and `sc_pending_unit`. The bench drives dispatch, the
probe responder and memory. `test_dma_atomic_windows` holds an older AMO
or successful SC while a different line proceeds. For an SC it checks
both immediate and delayed commit. An empty queue before commit cannot
release the line. Admission waits for the committed store to drain,
then reserves the line before the probe. `test_dma_admit_inval_release_same_line` checks the
exact replay mask and cancellation of a matching LR before the DMA write
can enter L2. `test_dma_late_reply` checks that a stale reply cannot refill
L0 and that a new LR or AMO waits for release. This pairing exercises the
component interface independently of the CPU's home-based coherence path.

`lq_coherence_port` drives the port alone. On its load queue invalidation
pulse, `test_pending_observation` presents a load's first observation.
The next cycle compares the line while this observation is still in
the pipeline register. The test checks the exact replay mask at done
for every tag, with matching and unrelated lines in both the register
and the table.

In the hart, the L1D holds the load queue from probe capture through
replay marking. This blocks L0 hits, store forwarding and both normal
and speculative read launches. No observation can arrive on the
invalidation pulse. Live observations at comparison time are already in
the table. A clean admission skips invalidation entirely.

`coherence_full_line_pressure` delays one store miss that will replace a
dirty upper sector. Eight consecutive stores to the original block acquire
both sectors on a borrowed endpoint. The control returns the miss at
GrantMZero. The reader case waits for the home to admit a DMA read behind
GetMZero. The replaced line must write back so the upper sector can install.
One completion and release must follow both installations, and the reader
must see all four new upper doublewords.

Unit Tests F runs `coherent_zero_c0` and `coherent_zero_c0_link1` with
`cbo.zero` on `cpu_top` using the 128 KiB, four-way L1D and eight endpoints.
Delayed AXI read responses for two independent DMA reads and one side load
place a DMA completion on the same edge that the home arbiter stalls GetMZero
C0, next to a control run that completes GetMZero C0 first with a single
arbiter selection cycle. The bench starts from delays calibrated against the
control run and tries their neighbours, nearest first and at most 25 in all,
until the two completions meet. That run checks the exact C transfer order.
The control run checks that C0 comes first and each DMA read completes once,
in either order: the reads name different lines, and the L1D's page filter can
answer the second snapshot early. Both runs check zero release, dirty
upper-sector writeback and reload, DMA read payloads, and zero data returned to
the hart.

`fence_pair_drain` and `fence_i_pair_drain` replay both schedules on
`cpu_top`. They check the fence PC at the ROB head while the upper sector
is pending, committed-store drain, one retirement, eight retired load
values and a final marker PC. Only FENCE.I requests instruction-cache
sync, after drain and through sync completion. The tests sample both ROB
retirement lanes before the FENCE.I flush masks the registered commit bus.

`coherence_cbo_zero_misses` and `coherence_cbo_zero_links` queue an upper
DMA read behind a look-ahead GetMZero with a dirty eviction pending, across
zero and two link stages. W must transfer while the reader waits, and the
reader must return zeros after Release. With 32-byte home lines,
`coherence_cbo_zero_equal_lines` queues the read behind the upper record's
separate acquisition. The control waits for eviction and installation first.

`coherence_home_progress` checks CleanBlock behind two load fills with DMA
waiters. The `_full` variant fills a six-slot main partition before returning
the reads. Both require a drain within 1,024 cycles of the last load reply.
The two-reader tests check ordinary PutM service both with free-running W
and with W held until both grants and both dirty victims are live. The
one-reader control runs freely and again with W held for recall to check
absorption. In every case
the clean must persist the dirty data before GrantAck.

The same benches rotate hits to the two sectors of way 0 around an accepted
streaming DMA miss. It must first retry, allocate once in a spare way and
release during traffic within 1,024 cycles. `frost_cluster_memory` repeats
the check with production DMA ingress, a single outstanding probe and a
24-cycle reply delay. The bench seeds the AXI lines and the expected
32-byte sectors from the same initial data, then checks DMA replies
independently of AXI writebacks. `coherence_home_progress_cpu`
runs the ingress and the hart together during WFI. The two tests allow
4,096 and 6,144 cycles respectively and check one correct external
response per request.

With RVY, `coherence_l1d` alternates stores to two Modified sectors and
checks both tag transitions when a store reuses the way of an earlier hit.
`coherence_l1d` checks that a row hit with seven peers produces eight hits
even when the CPU reuses each read ID immediately after its response.
`coherence_l1d_stream_3`, `coherence_l1d_stream_4` and `coherence_l1d_stream_8`
also check miss accounting when loads attach to a fill at acquisition or
in stage 1. Both benches repeat the bursts with idle gaps and compare the
drained hit and miss totals with the requests issued. The three multi-load
configurations also return two grants back to back. They check a different-set
lookup during write retirement, same-set blocking, reset on the commit edge
and exactly one response per surviving read while C and U are delayed.
With two load grants and a store grant waiting, the store gets the second
turn even if the first load reports an error. A store on a borrowed
endpoint can already have installed the line when a store-conditional
arrives. The bench withdraws the reservation before releasing the store
and checks for one failed result with no change to the bytes.

The local `coherence_l1d_overlap_races` bench requires an idle cold read
to present GetS four clocks after acceptance and hold it under backpressure.
It checks slot reuse on a hit, two live misses, a second read of the same
sector, a racing masked store and reset at each stage of the hit-port lookup.
A dirty-sector probe arriving after endpoint selection defers the direct
GetS. The probe must return the dirty bytes, the cold load must finish once
and the invalidated sector must refetch those bytes from home.

The bench uses four endpoints and
`WRITE_OVERLAP=1`. For hits and misses, a store push at `Update` or in the
first `UpdateWait` cycle must block the read launch. A push at commit
comes too late to cancel it. The bench also checks dirty probe replies
at three write stages, grant errors and write-back credit, hit-port and
`cbo.zero` interlocks, and reset during a read or store handoff.
Alternating Modified sectors exercise way reuse across ring wrap, including
two different tags in the same set. A recall during a reused store must
see its bytes and exclude younger bytes. A merge on the promotion edge
must supply the newest byte. A return to the first of two Modified sectors
combines a last-dword merge with an immediate recall and checks both
sectors byte for byte. A fatal stop on that edge must keep the
promoted store from writing before reset. Run the bench with
`./scripts/frost.py cocotb coherence_l1d_overlap_races`.

`perf_csr_half` drives dispatch independently of CSR commit to check HPM3
when it switches from disabled or dispatch to L1I access. With L1I idle,
both the early and later counter reads must stay at zero. The control
inhibits HPM3 across the switch and checks that the next L1I access counts.
It also checks all `mtopi`/`stopi` delegation partitions, Zicsr interrupt
aliases across `stimecmp` sign boundaries and external SEIP, nested M/S
privilege stacks across traps and returns, fixed-counter vs HPM inhibit
masking, and mixed M/S/U HPM overflow histories against reference sums.
The `misa` checks cover C at reset and after writes. Both designs retain C.

`pmu_accounting` also runs the
[compressed indirect-jump checks](../verif/cocotb_tests/integration/test_cpu_top_pred_fence.py)
from executable memory. After two aligned C.NOPs, slot 1 sees reserved
`0x8002`, which expands to a JALR but must trap. The test checks the
illegal-instruction trap, the serialization request and that the live
`PRED_FENCE_INDIRECT` counter does not change. The counter measures cycles, so
the legal C.JR control puts an untaken branch in ID while C.JR is in PD. ID
has priority, leaving one cycle to count C.JR before the target reports
success. Two more cases hold `0x8002` or a legal C.JR in either slot of the
decoded queue behind an unresolved branch. Only the legal jump may stall the
front end. The last case fetches a JALR whose upper half faults and checks
that it traps without being counted.

`coherence_l1d` holds a probe reply across a grant and checks single grant
application, ordered read errors and installation of the following store.
Its probe service case supplies P after the home bytes are ready. It checks
the first and repeated reads and a fast-cut invalidation of both a retained
Modified copy and a downgraded Shared copy. A local AMO or successful SC
between reads makes the next snapshot supply the new bytes.
A held load also occupies the reply port while a local AMO reads a
different word. The bench checks both replies and the updated line.
During a line clean an invalidating probe can take the frozen dirty
bytes before the put is accepted. The bench checks the probe data,
the invalidated tag and the wait for the matching acknowledgement.
Its buffered-store cases check overlapping byte masks, same-sector order,
held sector coverage, probe-driven reacquisition, frozen writeback conflicts
and fatal acquisition errors. Stream cases witness registered LR/AMO cancellation
at hint acceptance, complete atomic drain through U, and check used or empty
read opportunities between grants. Held probe replies preserve unused credit.
The two-, four- and eight-endpoint cases also compare grant order, frozen
write-back slots and fill promotion at specific clock edges. The
`coherence_l1d_grant_pressure` bench primes dirty victims in 16 separate sets
and tracks a borrowed store while loads, probes and periodic write-back
acknowledgements continue. The `coherence_cluster_lr_credit` bench repeats
the private LR credit check with a connected home and one outstanding put.
The composed stream bench checks reservation suppression when a cut overtakes
an attached LR response. Both the stream and hit-path benches track each load
through its CDB packet and both retirement lanes. A replay must trap at the
load PC without retiring and read fresh bytes on reissue.
The `coherent_cut` bench returns distinct beats to accepted slots in reverse
order on consecutive edges, including killed loads. It delays old load responses
across acceptance, acknowledgement and installation of partial stores, then
checks that a subsequent load cannot use their stale data from L0.
`hitpath_probe_order` sweeps an invalidating probe across a younger load's
L1D hit path, then issues an older load to the same word, which reads the
new value; a younger load that read the old value must replay instead of
retiring. `hitpath_probe_order_probe_launch` and
`coherent_stream_order_probe_launch` repeat those two harness benches with
`LQ_PROBE_LAUNCH=1`.
`cached_store_burst_test` checks masked stores, machine-mode ECALL,
FENCE.I, SC and AMO. Each trap burst ends with a store to a fresh
cached line. The stores and ECALL share one instruction-cache line.
The program checks the stored word after trap return. Its CPU monitor
requires accepted stores during the ECALL and FENCE.I waits. It follows
each committed cached store through the store queue, write buffer and
L1D records. It checks the bytes at array acceptance and requires the
write completion pulse when the record retires two edges later. Trap
entry, fence retirement and atomic admission wait for the last installation.

`irq_take_latency` measures delegated STI, LCOFI, SEI and nested STI from
23 supervisor instruction mixes. Every trial must take its interrupt.
Ordinary patterns keep a 200-cycle limit in BRAM mode. In DDR mode their
limit is `200 + max(0, R - 80)`, with
`R = DDR_MODEL_LATENCY + DDR_MODEL_LATENCY_JITTER + (DDR_MODEL_REORDER ? 7 : 0)`.
Here `R` is the largest delay draw before scheduling. The IRQ registry entry
retains the calibrated DDR phases, presentation cycle and capacity-only READY
policy even with a job seed. Contention and backpressure can extend service.
That extra allowance covers one already accepted instruction fill delaying the
handler's first `time` read after a prompt trap redirect. BRAM fetches never
use DDR, so they receive no instruction-fill allowance.

`chase` and `mixed` each have a separate 100-cycle limit. Only `st_stream`
uses a multi-store drain budget: `ceil(7 * M / 5)`, a fixed 40% margin over
a monotone upper envelope `M`. `fixtures/irq_take_latency_profile.json`
records maxima from multiple startup seeds at DDR latencies 1, 38, 80,
144, 154 and 160, jitter 0 and 31, and reorder off and on, for BRAM and DDR
code. Each envelope knot takes the maximum over seeds and every lower or
equal latency, jitter and reorder setting, within its program memory tier.
Every knot has at least three startup seeds; points with large variation
receive additional samples. For each latency curve, the reference then uses
the smallest concave curve above those knots, rounded up. This upper hull
bridges dips between observed peaks, protecting nearby settings when startup
seeds or compiled limits move a peak. `irq_latency_limits.py` interpolates
linearly in latency and jitter using exact arithmetic. The budget never
decreases as latency, jitter or reorder increases. Raw measurements can dip
with cache, prefetch and DDR delay phases; those dips cannot lower the envelope.
Calibration is committed data, never the result of the current test run.
Automatic limits cover the CI domain of latency 1..160 and jitter 0..31;
other memory settings require an explicit `STREAM_LIMIT_CYCLES` override.
It includes the controller floor at fast DDR and the measured overlap from
the default L2 prefetcher (eight lines ahead, three data requests in flight)
in addition to the head and lookahead L1D acquisitions. Counting ten
serialized DDR responses for 16 SQ stores and four L1D records would miss
that prefetch overlap and hide its loss.

Trap entry stops retirement and waits for committed SQ entries and L1D store
records; cold partial stores can need DDR fills to acquire ownership. It does
not require every dirty cache line to be written back to DDR. The profile is
a regression envelope for the default prefetch-enabled configuration and the
program's four trial phases, not an architectural bound.

The measured fill-slowdown detection floor is **175 additional cycles per
DDR read**, or more, at every DDR control corner: 80/0/1, 154/0/1 and
160/31/1 (latency/jitter/reorder). It uses the worst `st_stream STI` latency
across four trials per seed. The control adds the same delay to every DDR
read serving the store-stream region, including prefetch fills, with the
declared memory parameters unchanged. All nine combinations of the three
control seeds and three corners must exceed their caps by at least 2%.
The measurements and seeds are recorded in
`fixtures/irq_take_latency_fill_controls.json`.

Changing the delay also shifts prefetch and jitter phases: +125 exceeded
all nine caps by at least 2%, but +150 stayed below one cap. The floor is the
smallest uniform slowdown in the tested 25-cycle steps starting at 100 whose
measurements and all higher tested steps clear every cap by at least 2%.
Higher steps are checked through at least 300 cycles and at least 100 cycles
above the floor. Smaller stalls can fit within the allowance for normal
startup-seed variation; the limits retain their
fixed 1.4 multiplier on the monotone envelope. Prefetch disabled and prefetch
distance reduced to one line must also fail at all three control corners.
These are measured regression controls for this configuration, not an
architectural guarantee for every workload.

The runner applies the same defaults, seed draw, registry pins and external
overrides to the program budget and simulator. Empty `DDR_MODEL_LATENCY`
selects the 80-cycle default; numeric sized Verilog literals are normalized
to decimal. Prior runner-owned response-budget definitions in `EXTRA_CFLAGS`
are replaced, while other flags and explicit `LIMIT_CYCLES`,
`CHASE_LIMIT_CYCLES`, `MIXED_LIMIT_CYCLES` and `STREAM_LIMIT_CYCLES` overrides
remain available. `LIMIT_CYCLES=0` reports without enforcing limits.
A manual build defaults to the 80/0/0 BRAM reference; configured simulation
runs receive their store-stream budget from the runner.

`l2_capacity_chase_smoke` checks the dependent-load measurement program
with 8, 16 and 32 KiB working sets and a 4 MiB L2 in the real-program shards.
For the full local measurement, run
`FROST_VERILATOR_EXTRA_ARGS=-GL2_CACHE_BYTES=4194304 ./scripts/frost.py cocotb l2_capacity_chase`.
Check for exactly four `L2CC` lines in order (1024, 3072, 4096 and 5120 KiB)
followed by the firmware's `<<PASS>>`. The single XML result cannot confirm
the ring sizes.
`l2_capacity_chase_capacity` uses a 32 KiB L2, 4 KiB private caches and a
16-entry L0 so the 8 KiB ring reaches L2. A fence orders setup stores
before the checked warm walk. Each boot must retire 128
dependent loads on the warmed 8 KiB ring and 2,048 on the 128 KiB ring. Only
DDR reads within each ring count toward the respective limits of zero and at
least 256. Fast Python tests
also compile and execute the C helpers against invalid sizes, short cycles,
misaligned pointers and out-of-bounds pointers.
Local Modified-sector AMO and SC cases hold each probe class across lookup,
result, write and release, check exact reservations and preauthorization loss,
and preserve installed bytes through accepted and absorbed dirty evictions.
`coherence_local_atomics` and `coherence_local_atomics_8` keep an unrelated
same-set grant uninstalled during local ownership, with three and eight
endpoints and one and four ways respectively.

`coherence_l1d_probe_filter` acts as the home of an L1D with the probe page
filter active (PROBE_FILTER 2). Once the defer mode is on, snapshots and victim
recalls to untouched pages answer on the cycle after capture, and scalar hits
keep their full rate beside a snapshot stream. Dirty sectors, a live GetS, a
waiting store record, a live put slot, a colliding bucket, an LR reservation,
line maintenance and an AMO acquisition each take the full path with the exact
reply, and a ProbeInvalidate of an absent page runs the same cut with the defer
mode on and off. A Python reference of the bucket counts, saturation and defer
register predicts every would-skip, skipped and forced pulse.
`coherence_l1d_probe_filter_observe` and `coherence_l1d_probe_filter_off` run
the same cases with PROBE_FILTER 1 and 0 as the timing reference,
`coherence_l1d_probe_filter_endpoints` runs them with four request endpoints,
so load misses occupy nonzero endpoints, and
`coherence_l1d_probe_filter_saturation` uses 2-bit counts, so a bucket of four
sectors stays forced until every L1D sector is invalid.

The cluster bench holds all eight CPU read identities occupied during dirty
DMA reads and writes. Its invalidation case delays cut completion and checks
response rotation and byte-write preservation.

`debug_test` exercises JTAG control, memory access and BRAM instruction
mirroring. The debugger executes both words of an aligned doubleword patch.
It steps over a misaligned `ld` and `sd` to DDR, each retiring as one
instruction through the misaligned-access engine, and checks that the same
load from the program buffer, in Debug Mode, reports an exception.
It also checks abstract transfers to absent trigger CSRs, precise
program-buffer termination on a trigger CSR read, and single-step stops at
the probe and its illegal-instruction trap handler. A running probe waits
for an older cached store to drain, and a probe allocated on a squashed
branch path leaves the trap state intact. In each of M, S and U, stepping
an EBREAK checks its own `dcsr` enable against the other two enables.
Only resuming in M retains MPRV across the breakpoint step. A separate
test steps MRET to S, SRET to U and one user instruction with a delegated
software interrupt pending. It checks the restored privilege and status
after each return, then takes the interrupt with stepping disabled.
With the matching bit clear, the step stops at the trap handler before
its first instruction, including on a delegated breakpoint. Stepping a
jump to an unmapped page defers the fetch fault to the next step. A U-mode
step to a tagged PC checks that pointer masking leaves the instruction
address, trap value and handler address intact. The program buffer also
checks `dcsr` write masks and observes `mcycle` and `minstret`
across WFI and both WRS instructions with counting enabled and inhibited.
Single steps also check one retirement for each wait instruction.

Both `debug_test` and the OpenOCD session in `debug_openocd_test` require
a waiting WFI at `park_forever` when HALTREQ arrives, a saved PC four bytes
past that WFI and another wait after resume. A UART failure remains fatal
across reset.

`debug_fence_test` and `debug_fence_async` warm BRAM and cached DDR
instructions, patch both executed words, execute FENCE.I, and call the patch
in one command. Both clock configurations hold the BRAM store response and
fence until both mirror words drain after a programming-port stall.
They also allow isolated openings between loader writes to a different row.
Adjacent halfword stores straddle a word boundary, and the test
checks the preserved neighbours and the resumed `dpc` at `c.ebreak`. The cached
DDR case checks L1I warming and refill across FENCE.I, a dirty L1D line with
zero DDR writebacks or BRAM mirror writes, and the first resumed call. A
two-word BRAM store stalls its second mirror half while a younger debug store
waits before completing in order.
The pressure tests run 22 consecutive doubleword stores with the port free
and 24 with the port held for 128 SoC clocks, covering all four phases of
the divided clock at the first BRAM store. The asynchronous run holds the
port for 16 SoC clocks. Each burst checks every store, both mirror words,
each response, fence ordering and execution of the new instruction.
The sibling-store sweep writes the two halves of one BRAM row in both
orders, varying the delay and issuing zero,
one or five preceding stores. Each trial checks port-B strobes, a drained
writer at each store, the port-A `MirrorRead` sample and instruction writes,
and the execution result after FENCE.I. A program-buffer word store also
presents AW and W together while a fetch holds the local port. The jump to
the store stub depends on the countdown reaching zero, preserving the cold
fetch window across loop-branch mispredictions. The slave accepts both AW and W
before `dmcontrol.ndmreset` clears Debug Mode. The test checks that the
address and data stay buffered until the local port accepts the tagged
write after Debug Mode clears. The separate SoC tests also drive W after
reset with only AW buffered.
Both this case and its no-reset control require one mirror push, updated
data and execution of the new instruction. `debug_fence_async` runs the
patch and sibling-store checks with `FROST_CPU_PERIOD_PS=7000`.
`debug_progbuf` checks abstract register transfers, both autoexec data
halves, autoexec after replacing and reading a program word, explicit
and implicit breaks, precise exceptions, and Debug Mode
CSR access. After a 32-bit GPR read, the program sets, clears and swaps
bits in the 64-bit `ddata` CSR. The test checks each old value and reads
both words through DMI before another transfer can overwrite them.
It checks that WFI retires without a pending interrupt and checks
interrupt masking and MPRV translation with a timer interrupt
pending. It also checks BRAM and DDR byte lanes through resume and fences
across stalled FIFO responses.
`debug_progbuf_btb_test` trains the BTB with taken branches and checks that
the `addi` instructions that replace them each retire once, even with a
delayed instruction fill and a slice write overlapping the rewrite. It also
runs an indirect jump from the program buffer until ITTAGE hits on it, and
checks that no ITTAGE or backing-BTB hit reaches PD in Debug Mode.
`./scripts/frost.py cocotb debug_rvy_test` selects the purecap build of
Hello World so its startup code sets the program counter capability permissions.
The bench halts the hart and uses abstract commands over JTAG to read and write an
integer register as a capability (128 bits, and 128 bits with the capability
tag), `dpc`, `dscratch0`, `drootc` and `mscratch`, checking address, metadata
and tag. This bench requires RVY.
The debug-module unit bench checks stalled slice requests and overlapping
program-buffer writes. The reservation-station unit checks capacity after
second-port issue, dual issue, simultaneous dispatch and issue, and flush.
Its randomized flush test compares issued tags and operands with the model,
including the last staged packet.

The `coherent_cpu_faults` bench injects SC refill errors after clean replacement.
With RVY, `tagged_store_reuses_way` checks the old and pending tags on reuse
and the tag read after each burst (scalar B then tagged SY to A, and tagged SY
to B then scalar SD to A), verifying the next registered tag on each reuse and
reporting each LY/YTAGR result separately.
Its `pbmt_io_interrupt_sweep` maps a byte register with Sv39 PBMT=IO over
physical MMIO, the DDR alias and low BRAM. For each mapping it raises MSIP
on every cycle from 20 cycles before the uninterrupted AXI read handshake
through four cycles after load retirement, one trial per cycle. It checks
the saved PC, one accepted read, one retirement and the original byte after
`mret`. The corresponding `pbmt_nc_interrupt_sweep` checks that NC
loads from memory replay in the interrupt window and the physical device
still sees one read. A separate test delays the DDR alias response by 500
cycles. Both IRQ and debug entry must precede the NC reply and cause a
second read on return. For IO, both must wait for retirement.
`pbmt_alias_window_leaf_store_faults` checks that a store through an NC leaf
whose own PPN is in the DDR alias window takes cause 7 with the VA in `mtval`,
sends nothing to the window and leaves the DDR word unchanged. `cpu_top` has no
alias decode, so the bench sees the address of any transfer to the window.
`ptw_walk_cache` holds the walker's cases for NC and IO leaves of all three
sizes.
Successful local atomic cases inject interrupt and debug requests at every
ownership phase, check a younger exception, and compare warm, fresh-sector and
SC latency after a DMA read of a Modified sector.
Every AMO operator runs at W/D widths, both word offsets and all aq/rl encodings.

`coherent_cpu_local_contention` checks reservation width and replacement
in both memories, SC after a taken branch and trap return, and a conflicting
load with and without a coherent DMA write.

`coherent_cpu_local_contention` holds an older load from a different set
until the younger load has an outstanding read. The older reply lets SC
reach the ROB head. The bench offers DMA when SC arms and returns the
younger read when the L1D accepts SC. With an interrupt or debug request
pending, the same-set grant and DMA probe must stay blocked in `Update`,
`UpdateWait` and `LocalRelease` (phases 5, 6 and 13). The CPU retires SC
and supplies its tagged write before control entry.

A second case also waits for the dependent loads or stores to queue
before returning the older read. It holds a DMA write's invalidating
probe behind a local SC in `LocalWaitWrite`. It releases the younger read
when the SC arms. Aligned load access faults or registered misaligned
store faults then deny the first SC result slot.
With and without a machine software interrupt (MSIP) drain, the
case checks that the held probe overlaps the slot denial and that the tagged
write completes before the cache captures the probe and returns `R` within
bounded cycles. With MSIP pending, it also checks that the drain overlaps the
held-probe denial and protected SC commit before trap entry.

The same-address control writes the operand by DMA for 256 clocks and
checks the order of the DMA and SC writes against a full-sector read.
Instruction fetches after the initial LR gate receive normal service,
including speculative requests during a replay. A Device read supplies
the next PC. It points back to the wait loop until DMA has drained and
the first increment has been checked. The same hart must then complete
a second LR/SC loop on a different code page and increment the value
read back after the first loop.

The fault bench checks exact address and W/D size matching for both cached and
uncached SC, including the stored value after each operation.
It checks architectural trap cause, EPC and virtual fault address with and without
translation. A delayed SC refill also checks that debug entry follows the
exact selected write and release. Single-step cases execute LR before SC or
AMO in cached and private uncached memory. They check the retired instruction,
debug PC, absence of following atomic ownership and unchanged memory. A
subsequent debug command reports DPC through a Device write and parks again.
DMA reads and byte writes check dirty-line service during debug halt and WFI.
A reset case delays a victim write response and checks ownership at request
and AW acceptance. The stale response cannot complete a post-reset victim,
and the case checks data after reset.
The Tomasulo coherence fixture models CPU atomic protection and home SC
results through tagged write completion. Admission races cover both probe-first
and atomic-first ordering. The CPU and cache benches exercise the guard and
home hardware that implement those fixture handshakes.
The FENCE.I program checks dirty-code visibility through home probes.
`amo_irq_torture_sim` runs 256 bursts of 64 AMOs. Each of 2,048 counters
must reach eight with its padding intact. Cocotb checks the old value at
each AMO retirement and requires an armed interrupt to overlap an unfinished
AMO at the ROB head and remain armed through a machine timer trap.

```bash
./scripts/frost.py cocotb --list-tests                                        # every target, with a description
./scripts/frost.py cocotb hello_world                                         # one target
./scripts/frost.py cocotb directed_traps                                     # directed M-mode traps and interrupts
./scripts/frost.py cocotb isa_test                                           # ISA self-test
./scripts/frost.py cocotb coremark                                           # CoreMark benchmark
./scripts/frost.py cocotb coremark_pro_core                                  # CoreMark-PRO core workload
./scripts/frost.py cocotb freertos_demo                                      # FreeRTOS demo
./scripts/frost.py cocotb ddr_heap_test                                      # multi-MiB allocations from cached DDR
./scripts/frost.py cocotb frost_cache                                        # cache hierarchy unit bench
WAVES=1 ./scripts/frost.py cocotb directed_traps                              # write tests/dump.fst
./scripts/frost.py cocotb cdb_arbiter --random-seed 12345                     # reproduce a random seed
./scripts/frost.py cocotb cdb_arbiter --testcase test_random_multi_fu_stress  # one cocotb test function
./scripts/frost.py cocotb cdb_arbiter --seed-sweep 20 --max-workers 4         # 20 seeds, 4 at a time
./scripts/frost.py pytest -m "cocotb and cocotb_unit" -v                      # unit benches collected by pytest
./scripts/frost.py pytest -m "cocotb_real_program and not coremark_pro"       # applications except CoreMark-PRO
```

The `cocotb` and `pytest` shortcuts clean `tests/` before running a test.
Standalone `cocotb --list-tests` and `cocotb --help` also work in a checkout
with uninitialized submodules and keep test output. With pytest, `-k`
and `-m` select registry targets. For `--testcase`, quote the function regex
in the shell, for example `--testcase '(test_first|test_second)'`.
The runner appends `$` before setting `COCOTB_TEST_FILTER`.
`--seed-sweep` takes a positive count and draws distinct seeds. Each run
gets its own build directory. The sweep prints a reproduction command for
each failing seed to run from the image's `tests/` directory. From the
repository root, use `./scripts/frost.py cocotb <target> --random-seed=<seed>`
with the same options as the failing run.

Some targets fix a test filter or a random seed in the registry. A supplied
selection must match the registry value exactly. `--testcase` takes precedence
over `COCOTB_TEST_FILTER` after the runner appends `$`. `--random-seed` takes
precedence over `COCOTB_RANDOM_SEED`. Omit the conflicting option or variable
to use the target's selection. Fixed-seed targets such as `vec_perf_bench_v128`
reject `--seed-sweep` before building the program.

For AXI, a seed selects separate streams for stimulus and peer behavior.
The log identifies each stream and prints request and handshake digests.
Unseeded runs retain the named fixed regression sequences. `--random-seed`
and each `--seed-sweep` worker also seed DDR unless the job explicitly supplies
`FROST_DDR_MODEL_SEED`. In that case DDR stays pinned and the string makes
the list of sweep seeds repeatable. Replay with the printed seed and the same
job environment. IRQ sweeps build the program with each worker's own budget.
If `FROST_DDR_MODEL_SEED` is set and no cocotb seed is, the runner also derives
`RANDOM_SEED` from it, so cocotb seeds Python's `random` from the job's seed
and not from the time. The named fixed sequences do not depend on it.

The following unit targets include directed operand cases alongside their
random traffic. Run a target normally for both, or select the new functions
with `COCOTB_TEST_FILTER=boundaries`. For example,
`COCOTB_TEST_FILTER=boundaries ./scripts/frost.py cocotb vec_vmu_v256 --random-seed 173`
replays the split accesses. The directed generator uses seed `20261219` by
default. The seed changes data, order or service timing while retaining all
required cases. Each log reports the seed, required bins, accepted inputs
and checked outputs. Missing, duplicate or mismatched transfers fail the run.
For a negative control, run
`FROST_BOUNDARY_NEGATIVE=mask ./scripts/frost.py cocotb vec_mask_unit --testcase mask_word_boundaries`.
This flips the low bit of the observed result before comparison and must fail.

| Registry targets | Directed entry points | Checks |
|---|---|---|
| `vec_vmu_v{128,256,512}` | `split_context_boundaries` | Overlapping loads of changing bytes, store exclusion and reload across sector, line and page boundaries |
| `vec_integer_exec_v{128,256,512}` | `fixed_point_boundaries`, `mask_alias_boundaries` | Rounding and saturation on a single enabled or disabled lane, and masked writes across beats and registers with separate and aliased destinations |
| `vec_mask_unit` | `mask_word_boundaries` | Counts through 512 and first-set indices through 511, including empty words and both sides of word boundaries |
| `vec_vrf`, `vec_vrf_3w` | `row_mask_boundaries` | Consecutive same-row reads and writes with complementary and overlapping byte enables |
| `vec_crypto_exec_v{128,256,512}`, `vec_crypto_exec_reg_v{128,256,512}` | `group_boundaries` | Zero, ones, repeated lanes, equal, complementary and opposite inputs, walking bits and SHA-2 carries |
| `nic_rx_engine`, `nic_tx_engine` | `rx_page_boundaries`, `tx_page_boundaries` | Both descriptor layouts, immediate reuse at DONE and byte guards at page edges |
| `async_fifo`, `dc_fifo` | `async_fifo_boundaries`, `dc_fifo_boundaries` | Reset with a full queue, stalled reads and repeated payloads straddling pointer wrap |
| `sram_macros_*` | `sram_boundaries` | Last, first and last addresses across each tile with walking, inverted and repeated words, disabled writes and single lanes where supported |

The standalone `vec_mask_unit` returns all 64 logical result bits
independently of `i_act`. The caller selects which bits to keep. The
random instruction test starts with XNOR of two zero words and no active
bits and requires all ones. The prefix operations clear inactive bits.

With precise uncached stores enabled, `store_queue_axi` checks all
eight writes of an uncached `cbo.zero`. It injects an error at each
position and errors on two writes in one block. The queue must report
one result after the last reply, preserve it until accepted and start
the next block with the error cleared.

The standalone `load_queue`, `reservation_station` and `store_queue` suites
include `test_capacity_rejection_and_recovery`. It offers a pair with one
vacancy, then each slot alone and both together at full capacity. These
offers deliberately trigger nonfatal warnings. Only slot 1 of the first
pair may enter. After releasing one or two rows, the test refills them
without reset and drains all accepted work. It checks resident ROB tags,
load requests and completions, both issue lanes and the bytes written by
each committed store. The test uses the standalone capacity gates. Trusted
dispatch configurations rely on the caller to withhold excess work.

Run the case alone to check the warning counts as well. The transcript
check ignores unrelated warnings. Other cases in a full suite can trigger
the same diagnostics.

```bash
set -eo pipefail
for unit in load_queue reservation_station store_queue; do
    ./scripts/frost.py cocotb "$unit" --testcase test_capacity_rejection_and_recovery 2>&1 |
        tee /dev/stderr | python3 tests/check_capacity_warnings.py "$unit"
done
./scripts/frost.py run pytest tests/test_verification_helpers.py -k capacity
```

The Python controls drop an admitted row, overwrite a live row with a
refused tag while the count stays full, and remove or change a warning.
Each corrupted observation must fail its check.

The arbitration tests hold a request through sustained competition and
check delivery during contention or after release. Reproduce a case with
`./scripts/frost.py cocotb <target>`. In `frost_cache_errors`, the cold fill
must lose at least one arbitration turn and at most three under writes,
four under reads or one under queued acknowledgements. The bench also
requires the fill to complete while hit traffic continues.

The result and issue tests compare a stream that recycles tags at the unit
inputs with a single window of 32 distinct ROB tags. Only the former can
keep both lanes busy for thousands of clocks. See the [CDB
arbiter](../hw/rtl/cpu_and_mem/cpu/tomasulo/cdb_arbiter/README.md) and
[reservation station](../hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/README.md)
for the limits that retirement and recovery impose on a running program.

| Contention | Targets |
| --- | --- |
| Cache fill, shared line ports, lookup and home placement | `frost_cache_errors`, `line_port_arbiter_fixed`, `coherence_l1d`, `l1d_lookup_cpu`, `coherence_home` |
| Pending reads, store traffic and instruction walks | `cpu_uncached_adapter`, `data_mem_request_router`, `cached_tier_adapter`, `walk_request_select` |
| Result lanes, head square-root progress, age priority over lower INT rows and held issue packets | `cdb_arbiter`, `reservation_station`, `tomasulo_wrapper`, `cpu_cdb_progress` |
| Head fault, store conditional and aged writes | `load_queue`, `tomasulo_wrapper`, `store_wbuf` |
| PAUSE and data frames | `nic_pause_tx`, `nic_pause_tx_gmii` |
| Gather reads, head and off-head service and sector writeback | `vec_vrf_read_arbiter`, `vec_unit_offhead_v128`, `vec_vmu_v128` |
| Fixed interrupt priority, mirror copies in isolated openings and writes queued behind mirrors | `imsic_default`, `imsic_msi_test`, `debug_slice_writer`, `debug_fence_test` |

The portable and Xilinx `data_mem_response_mux` benches check that a parked
load keeps its address and slot ID through serialized SQ and AMO writes
and while the cached adapter finishes an outstanding write. Randomized
traffic holds a cached AMO's request through its completion edge and
requires both `0x0F` and `0xF0` AMO.W strobes on BRAM and cached writes.

The `cpu_axi_master` bench checks admission while old responses drain after
CPU reset. A request needs a drain mark, a free ID, and an available issue
slot during the drain. Directed cases stall marked requests behind AR, AW,
and W independently and retire B while a stale read remains outstanding.
A stale ID stays blocked until its response arrives.

After either a partial or full flush, `reorder_buffer` also checks that the
invalid-tag branch warning is masked for one more edge and then rearmed.

The `reorder_buffer` bench checks that an S-mode access captures the allocation
permission of `stimecmp`. It checks the trap cause, PC and instruction bits
for a blocked read and checks CSR issue for permitted `stimecmp` and
unrelated `sscratch` reads.

The explicit `exec_latency_probe` target records arithmetic issues, unit results,
adapter results and CDB broadcasts in `.exec_latency/baseline.jsonl`. `FROST_EXECLAT_TRACE`
selects another path, relative to `tests/` or absolute. ROB allocation maps issue
tags to program addresses, since arithmetic issue packets omit their PCs. The
bench checks the program's completion PC and fails on its failure PC or timeout.
It derives the number of results and issue intervals from each instruction
range in the linked program and records every multiplier tracker stage.
The probe saves both dependent results and checks them after the independent
multiply stream. This keeps speculative control recovery out of the measured chains.
The integer chains check dependent issue two cycles after each multiply's
latency. Expect six cycles for 64-bit `MUL` (eight with `MUL_LOW_EARLY=0`) and three
cycles for `MULW` (five with `MULW_TWO_STAGE=0`).
Each selected instruction's unit, adapter and CDB results are checked against
the integer or exact double-precision vector, including flags and exceptions.
The `exec_latency_short` variant selects zero, infinity, NaN and cancellation
chains and writes `.exec_latency/short.jsonl`. Both targets run once and are
excluded from pytest collection.

Within a pytest run, a target reuses generated files only when its build
settings match, and the files of a failed Verilator build are removed before
the next target. pytest collects the applications grouped by their Verilator
arguments, in registry order within each group, so a run builds each
configuration once.

Whole-CPU simulations, synthesis, and FPGA builds use the CPU configuration in
`riscv_pkg`, and also default `LQ_PROBE_LAUNCH=1` across `cpu_ooo`,
`frost_hart`, `cpu_top`, `platform_top`, `frost`, and `frost_rvfi_platform`
(gated inside `cpu_ooo` by `CACHED_TIER_EN`, so every cached-tier SoC,
`cpu_top`, ASIC, FPGA, native simulator, and TestRIG build launches cached
ordinary loads during the store-queue probe while builds without the cached
tier stay off). Standalone `load_queue`, `tomasulo_wrapper`, and
`tomasulo_coherent_cut_test_harness` keep probe-cycle launch off by default.
The `tomasulo_wrapper_no_early_load` and `load_queue_no_prepare_busy` targets
cover early load wakeup and busy-port load preparation turned off,
`load_queue_sq_forward` runs the load-queue bench with store-to-load forwarding
on, as the core builds it. `load_queue_probe_launch` sets
`PROBE_LAUNCH=1`. `tomasulo_wrapper_probe_launch`,
`coherent_stream_order_probe_launch` and `hitpath_probe_order_probe_launch`
set `LQ_PROBE_LAUNCH=1` on their top modules. `probe_zero_twin` loads the
upper sector of a block whose `cbo.zero` waits for its second store-buffer
record, and `coremark_profile` runs CoreMark with the profiling counters.
`coremark_ddr_stack` and `coremark_sv39` each run one iteration with code,
data and stack in cached DDR. The second uses user mode and 4 KiB pages.
Both check the standard CRCs and final pass line. They select DDR directly
and run once in the CoreMark shard on the BRAM axis.

Run these app-free back-end checks with `./scripts/frost.py cocotb <target>`.
Unit Tests A runs `tomasulo_wrapper_split_rs`, E runs
`tomasulo_wrapper_no_perf` and C runs the other five configurations.

| Target | Checks |
| --- | --- |
| `dispatch_rs_router`, `dispatch_rs_router_split` | All 25 pairs of integer, multiply, memory, floating-point and no-station destinations, both valid bits and recovery hold. Only split routing has a second slot. Slot-one intent follows the type even with valid clear. |
| `tomasulo_perf_counters` | Registered event pulses, per-cycle snapshot deltas, reserved indices, reset and capture timing across the four banks. |
| `tomasulo_wrapper_no_perf`, `tomasulo_wrapper_split_rs` | The wrapper selects the decoded or split payloads, respectively. The same stalled head checks disabled outputs and live counting. |
| `sfence_operand_store`, `reorder_buffer_sfence` | Check allocation priority and late filter capture by tag. The second target enables `SfenceOperands` in the ROB and checks the retiring filter after a full flush and reuse of either allocation slot. It also cancels FENCE.I and SFENCE.VMA on the cache acknowledgement edge. |

The `rob_link_value_ram` and `rob_link_value_ram_onehot` benches compare
shared-link reads with four
reference banks across allocation, staged-drain and CDB collisions.
`load_queue_writethrough` checks probe timing and returned values for
independent aligned integer loads of all four widths. A warm DDR load
hits one cycle after capture with disjoint stores in the SQ and the write
buffer, and two cycles after capture with a buffer veto. A matching store in
either place forwards over the warm hit.
Cases include unknown
stores, partial-key aliases, PBMT overrides, faults, misaligned loads,
a coherence cut and tag reuse after a partial flush. Random queued and
buffered beats, many one key bit from the load's, check the lookup. A waiting
load keeps a saved miss when the buffer fills afterwards. Across tag wrap,
a load disjoint from scalar stores still waits for an older read fence or
a retired vector store covering its sector on the second page of a split
range. After invalidation and release, the load skips the scalar store
probe and fetches fresh bytes.
`cpu_top_writethrough` maps two Sv39 pages to one DDR page. It checks
forwarding across aliases and an immediate L0 hit on a disjoint beat.

In `load_queue_writethrough`, a rejected Normal SC exercises a younger
hit on the delayed clear edge, tag reuse after flush, simultaneous fill and
DMA invalidation, and reservation preservation until the trap. For both
fast reads and tagged DDR reads, the bench checks that only an overlapping
store from the selected SQ or drain port suppresses the L0 fill. The load
must still complete with the returned data.

`tomasulo_wrapper_shared_link` adds the CPU's shared link bank to the
`tomasulo_wrapper_split_rs` configuration. It checks both CDB lanes when
held ALU results span a tag wrap, then checks JAL link repair and retirement
after early recovery, a full flush and recovery at branch retirement.
`reservation_station_fp` uses six entries and one issue port. It checks FMA
source 3 when a partial flush coincides with the forward wake or the
following data word. A surviving entry can use the delayed CDB broadcast,
and a discarded entry must stay absent after row reuse.

The `cl_product_wakeup` bench checks the issue clock and result of integer
consumers after a low product, word product and each of the three signedness
combinations for a high product. Carry-less cases check both source positions,
both issue ports and a dependent chain.

The `tomasulo_wrapper` LR.W/SC.W cases check sign extension at broadcast
and retirement and the exact store-queue transfers. A successful SC.W
writes one word. After an intervening SW, only that SW may write.
Each AMO.W operation checks both word lanes, the write width, the preserved
neighbor and the signed old value. LWU provides an unsigned control.

`store_wbuf` checks merging, byte ordering and load forwarding while two
drains can await delayed completions. In every cycle it compares the beat
sets and the veto for the load queue's exclusion check with its model. Its two
merge-rate benchmarks keep next-cycle acknowledgements for comparable drain
counts. A stalled L1D exercises the ordinary store stream's drain deadline.
`tomasulo_wrapper_wbuf` enables the post-commit buffer, deferred L0 store
writes and probe-cycle launches. It checks load forwarding and retries
with stale probe data, then holds a drain response across fences, atomics,
Zicbom, CBO.ZERO and MMIO stores. It also loads the word beside a buffered
one, before and after the drain, and checks that the load neither waits nor
leaves its old beat in the L0. The wrapper checks the store port's address,
width, byte lanes and tag, and checks the full AMOADD.W write payload before
acknowledging it. Its exclusion tests move a load across the cycles in which
an older store enters the buffer and check when the load may skip the store
check. Two random programs, one through Sv39 aliases, compare every load and
the final memory with program order. Installation tests keep an L1D
record live across a buffer forward, a newer store and a deferred L0
update. They check that an incomplete word pair, a cut and an unknown
holder still block the load. A CBO.ZERO accepted for another sector revokes
local completion while the matching ordinary holder is live. The load
returns the merged L0 value once its holder clears, while the zero is
still pending.

`l1d_lookup_cpu` also races plain cached stores that update or allocate L0
dwords with coherent DMA writes to their 32-byte sector, started at a range
of cycle offsets from the store's retirement, some behind two cold-line
stores. Loads while the hart waits for the DMA see each byte change at most
once, from the old or stored value to the DMA's; loads after it must match
a coherent DMA readback. Its controls check that the stored dwords lose to a later DMA
write, also after `cbo.clean` or `cbo.flush`, and to `cbo.zero`, that an AMO
reads the stored value, and that an SC passes no L0 strobes. The CLI-only
`l0_cached_store_race` runs every offset with and without the DMA strobe
covering the store's bytes.

The `speculative_dma` case of `l1d_lookup_cpu` runs 24 rounds of a fetched
program. Without RVY, the full suite skips this case. The standalone
`coherent_dma_random` run then has no executed test and the runner rejects
its report. Forcing `--testcase speculative_dma` bypasses the skip and
traps on a capability register read.
After an AMO, cache maintenance and a store burst, the device
offers a coherent read one cycle after the fence retires. It checks all
64 bytes in two 32-byte requests. Writes use the same sector size, with
full or partial byte strobes. One races a load on a predicted branch path.
A second writes bytes disjoint from a store in the write buffer.

Each accepted device register read must match the instruction at the ROB
head. It consumes a unique value. The device delays the reply until the
matching DMA operation finishes. Dependent loads check the updated bytes
before a fence can clear L0. Capability loads check the data and tags of
all four 16-byte granules in each line. A racing doubleword load may read
either complete version during a write. After seeing the new version it
cannot return to the old one.

The bench checks both retirement slots against the generated path. It
requires a fence to wait for stores. DMA must overlap a later cancelled
load, a modified cache line and a buffered store. The bench varies AR,
AW and W readiness and R and B latency independently. Run
`./scripts/frost.py cocotb l1d_lookup_cpu --testcase speculative_dma`
for the fixed sequence. `./scripts/frost.py cocotb coherent_dma_random`
runs 64 rounds. Set `FROST_DMA_SEED` to replay a different program and
bus schedule. The log gives the seed, fence PCs, write masks and overlap
counts.

The test counts 13 events across the run. The fixed program requires
at least eight occasions when a DMA write is accepted with a load in
flight. At least four of those loads must later be cancelled. It also
requires seven cancelled device loads, 14 probes of modified sectors,
eight writes to buffered sectors and eight fences waiting for stores.
Both programs require full and partial writes and delays on all five
AXI channels. The 64-round program requires each event at least once.
The predictor's initial state can affect the counts in either program.

Unit Tests H runs `l0_cached_store_vector` at VLEN 256. It checks 72
combinations of six scalar store cases, three access orders and gaps of
0, 1, 3 or 6 instructions. Two of the cases queue the scalar store behind two
older stores to a cold line, so that its write waits on the L1D while the
vector store's coherent write cuts the line. A vector store precedes or follows
the scalar store, or a vector load copies the sector after the scalar store.
The bench checks scalar loads before and after a fence, the copy, coherent DMA
readback and L0 update and invalidation events.
The second case checks LR/SC around vector memory operations on cached DDR
and low BRAM, cached AMO ordering and message passing with coherent DMA.
Run the whole target so both registered case names appear in the report.

Unit Tests I runs `l0_cached_store_aliases` at VLEN 256 with the misaligned
engine enabled. It has four cases. Each compares every load and a coherent DMA
readback of the sector with a byte-exact sequential model.
`l0_store_vs_ma_engine_same_sector` follows a plain cached `sd` or `sb` that
updates L0 dword 0 with a misaligned `ld` or `sd` across dwords 0 and 1 on the
misaligned engine, at gaps of 0, 1, 2 and 4 instructions. It also runs a
misaligned `sd` ahead of aligned loads of both dwords, and vector stores with a
misaligned load or store ahead of or behind them. Each trial reads all four
dwords before and after a fence and reads the sector back through coherent DMA.
Every cycle it checks that no write on the router port gets the L0 store
permission under a coherent cut hold.
`l0_store_vs_svpbmt_nc_io_pa_alias` enables Sv39 and `menvcfg.PBMTE` and maps
one physical sector as cached, NC and IO. The bench stands in for the SoC's
alias bridge: it turns each alias AXI transfer into a coherent DMA transfer of
the real address. NC and IO stores must never get the L0 store permission.
Reads through the mapping that stored, and reads after a fence or around
`cbo.clean` and `cbo.inval`, return exactly the newest bytes. An unfenced read
through the other mapping may return the old or the new dword, as the ISA does
not order them.
`speculative_l0_hit_probe_inval_branch_flush` runs a slow `div` and a
mispredicted `bne`. Each trial boots at a new address, because the predictor
keeps what it learned across the reset, and a trial whose branch it still
guesses right is run again. The divide waits on a device read that the bench
answers only once the memory port is idle, so that no instruction fetch delays
the DMA probe when the branch flushes. On the wrong path are a store to the
sector, two loads of L0 dword 0 whose address depends on the divide, and a jump
to itself. The loads hit the L0 before the flush kills them. Trials without DMA
add instructions ahead of the loads or of the branch until a hit comes in the
flush cycle, and one of the four variants then adds two more ahead of the
branch, to move the flush past the hits. A coherent DMA write to dword 0 then
aims its line invalidate from three cycles before the flush to three after,
correcting each start by the invalidate that the previous trial measured. The
The case identifies the test branch's partial flush from its redirect PC.
Across DMA trials it requires a hit one cycle before a flush and invalidate
that share a cycle, and a hit and flush one cycle before the invalidate.
Every trial checks that a lookup hit never shares a cycle with its line
invalidate. The RTL assertions catch a missing flush gate on the L0 fast path. The wrong path must never
retire and every correct-path load must return the DMA data. The case ends
with the queued variants of the `l1d_lookup_cpu` store and DMA race.
`l0_store_drain_during_cut_hold` holds a device read ahead of a plain cached
`sd` or `sb` to a warm L0 dword, then starts a coherent DMA write to the
neighbouring byte right after returning that read so the store's write-buffer
drain lands inside the active coherent cut hold. It verifies that the drain
clears its warm L0 dword instead of updating it, refills the combined bytes on
reload, and matches the sequential byte model and coherent DMA readback.

Unit Tests I also runs `cpu_top_mov_load_steer`, which builds `cpu_top` with
`MOV_LOAD_STEER` on. It checks which `mv` and `ld` pairs read the move's source
as the load's base, in 32-bit and compressed form, and every value they retire.
Eleven other pairs each fail one condition of the match, and their second
instruction must keep its own base register. A pair repeated across
`fence.i` must steer both times. A hybrid build switches to capability
pointer mode before the second pair. That LD must fault on the untagged
base written by the move. Three programs run once as a steered pair
and once with a NOP splitting the pair. In the first, the load
takes the bytes of an `sd` held in the write buffer. In the second, a younger
`sb` replaces one of those bytes, and the load waits while the `sb` is in the
store queue, in every cycle of the hand-over to the buffer, and until the buffer
drains. In the third, the `sd` is below DDR and passes the buffer by, so the
store queue forwards it. A coherent DMA write restarts a completed steered load
that has not retired, and a one-cycle reset clears the read index of a stalled
pair.

`cpu_uncached_adapter` replaces a store in a full queue on the oldest
store's response edge. It checks the next request under backpressure and
distinguishes precise errors from a retired store's fatal error.
`cpu_top_boundary` and `cpu_top_writethrough` check SLVERR and DECERR on
fetches, loads and stores, including a load error accepted alongside a
successful writeback. Both vary the first store's response cycle during
the handoff from an SD to an AMOADD.D on the other memory tier. In the
strict Normal configuration, B offsets `-4..+8` relative to the AMO
reaching the ROB head are unreachable in this sweep. The SD waits for
B before the AMO can reach the head.
`cpu_top_writethrough` also checks device-read acceptance at the router,
suppression of L0 fills on Normal read errors and precise SC and AMO faults.

The `tomasulo_wrapper` random tests predict the lowest ready slot from
dispatch operands and common data bus broadcasts. They check each memory
and floating-point issue against its expected cycle, ROB tag and operand
values, including wakeups that coincide with station insertion. Both tests
check the valid bits, order, destinations, PCs and values on both retirement
lanes before and after registration. The test supplies memory completions
independently of issue. The FP pipeline computes `FMADD.D` and the test
checks each result against the arithmetic reference. After the random work
drains, each test waits for two ready requests to issue. The younger one
finishes first and both must retire together in program order. The tests
check that the ROB and stations are empty before the final flush.

`cpu_top_boundary` checks accrued floating-point flags and `mstatus.FS`
when retirement overlaps branch recovery, after a squash and at ECALL
entry. Both floating-point engines check malformed single-precision boxes
on divide and square root against SoftFloat.

`cpu_top_boundary` checks a [backing-BTB call](../verif/cocotb_tests/integration/test_cpu_top.py)
on the wrong path of an older branch. The test holds the bimodal direction low
and masks tagged predictor hits so the conditional branch predicts not taken
even under random-start table initialization. Early and commit recovery coincide
with PD release, follow it by one cycle, or release PD after a stall. The
bench delays a fetch reply for the sequential PC or the call target and
checks PC selection, exactly one retirement at the correct successor and
continued retirement. With the older prediction correct, PD must redirect
once and the call must retire.

At a cold JAL behind a device read, the bench checks the timer interrupt
at the head of the ROB in two ways. An older BRAM load keeps the preceding
return in the ROB until the cold JAL launches. This keeps the return's
checkpoint occupied while the call allocates its own. The device supplies
a byte that makes the older branch correct for either predicted direction.
A younger branch depends on a separate Device read so it cannot take
the recovery port from the call. That read must occur once, after the trap.
With normal early recovery the call redirects past the unresolved branch
and has no commit miss. For the collision case the bench holds the
conditional predictions low and the early JAL slot empty. The interrupt
and commit miss must coincide. A raw commit moves the head to a younger
entry, so the bench checks that the trap selects the retired stack even
if that entry has an identical snapshot. It must ignore the freed
checkpoint, any data in an empty return stack and the squashed push.
Both paths restore the caller's retired link and return the same result.

A [return behind an ECALL](../verif/cocotb_tests/integration/test_cpu_top_frontend.py)
runs in a system-call stub that neither BTB has seen, while the trap handler
makes a call of its own. No PD redirect precedes the trap. PD sends the handler's
inner return and then the stub's return to their callers, once each, and neither
mispredicts. In a build with `ColdReturnRedirect` cleared both resolve at
execution.

The bench also checks the [direction history](../verif/cocotb_tests/integration/test_cpu_top_frontend.py)
while the backing BTB clears. A program trains a jump, rewrites it and runs
FENCE.I. PD receives the rewritten JAL in slot 2 before the clear reaches the
old entry, with no fast-BTB hit. The JAL must shift in 0 for either value of
bit 2 of the old target. When the old jump was a return, it must do so for
either value of bit 2 of the top return address.

The [mixed-width program](../verif/cocotb_tests/integration/frontend_stream.py)
runs under Spike and on `cpu_top_boundary`. It places each of the four
adjacent width combinations at every halfword offset within a 64-byte
line. The bench checks both commit PCs and integer results in program
order through back-to-back dependencies, alternating indirect targets and
wrong-path recovery. Each `instret` read must return its instruction index,
since this CPU starts at the first instruction of the program. The test
checks the delayed CSR write separately from ordinary ROB values.

The bench predicts each bimodal update from the retiring PCs and the
register values written by preceding instructions in the Spike trace.
It evaluates each conditional branch and checks that the resulting PC
matches Spike. Slot 1 has priority. A deferred slot 2
precedes a fresh slot 2, and two retiring branches can replace the
deferred update. The test checks the index, direction and valid bit at
fetch, including cycles without a retiring instruction.

For each update to the fast branch target buffer, the
[target checker](../verif/cocotb_tests/integration/frontend_targets.py)
checks the instruction width, jump and stack hints, and the displacement
of a direct branch or jump. A late update must describe a PC and successor
seen in the retiring program. Early recovery can train a younger instruction
that is later discarded. The checker applies the retiring calls, returns
and swaps in order to a list and checks the retired stack depth and top.

Two [seeded loops](../verif/cocotb_tests/integration/frontend_random.py)
use the same checks. They alternate calls through the two link registers,
re-enter a coroutine, and visit branches 2 KiB apart with opposite
outcomes at one direction index. The generator bounds each loop and
initializes every register it reads.

A fourth program alternates entry at a 32-bit LUI and at its upper
halfword, which encodes a compressed branch. The first LUI straddles
a page boundary. Both the compressed branch and a native branch target
the next instruction. The operand-based checker exercises both outcomes
at every halfword offset in a 64-byte line for each branch width.

`cpu_top_writethrough` checks device-read acceptance at the router. Its
[fetch tests](../verif/cocotb_tests/test_real_program.py) drive the AXI port
of `cpu_top` with Normal read caching enabled. They return a second-page
fetch error before the first page completes and compare a short MRET window
with a full window after a mispredicted branch. In the branch case, the test
holds the bimodal direction low and masks tagged predictor hits until execute
recovery redirects to the split fetch PC. Both paths must save an
instruction access fault with the split PC in `mepc` and the second parcel
address in `mtval` before any retry. The short window checks that the
provider retains the error while the next translation is pending. With an
invalid second page, `split_fetch_interrupt` raises MTIP while an older store
drains. For both `0x0013` and `0x202f`, the AMO shield must stay clear, the
timer must win at drain and the page fault must follow MRET.

The same group places C.EBREAK or the illegal halfword `0x0000` in either
slot of an aligned compressed window with prediction disabled. The bench
checks the next IF drain, the trap save and the first handler retirements.
Slot 1 pauses fetch immediately. For slot 2, the bench requires both
wrong-path drains before the ID hold, then a pause on the third cycle. The
handler must store both original register values in all four cases.

Its `wfi_wake_before_*` tests wake a waiting WFI with a machine timer interrupt.
The handler must see the queued ADDI, SC.D or AMOADD.D as the resume PC,
with its destination register and memory unchanged. The same bench
enables a pending supervisor software interrupt ahead of SC.D and AMOADD.D
while an older store drains. A timer interrupt during an AMOADD.D refill
or on the first retirement of two consecutive AMOADD.D instructions must
observe exactly one update.

Unit Tests F runs these directed issue and wakeup regressions. Run any of
them by name with `./scripts/frost.py cocotb <target>`.

| Target | Directed checks |
| --- | --- |
| `tomasulo_issue_default` | FP buffer entry and simultaneous refill with done repair off, both registered CDB lanes, and forwarding blocked under FP backpressure |
| `tomasulo_issue_split` | A faulting LD retains its VA across FENCE tag reuse, and a load held by SC completion keeps its LQ look-ahead |
| `rs_reserve_one` | Two-wide MEM dispatch with `DISPATCH_STATUS_RESERVE=1` reports full after the last pair and accepts one store after one row frees. In RVY builds the range check request stays with resident and bypassed src1 through a stall |

By default, `frost` builds expose top-level ports and the internal signals in
`hw/sim/frost_cocotb_visibility.vlt`, pass Verilator's `-fico-change-detect`
flag (requiring Verilator 5.052 or newer), and omit `reorder_buffer.sv`'s
`retire_trace.log` writer. Direct lookup of an unlisted internal signal and the
`_get_signal`, `_first_signal`, and `calibration_trace._signal` helpers raise
`AttributeError` naming `hw/sim/frost_cocotb_visibility.vlt` and
`FROST_FULL_VISIBILITY=1`; raw `hasattr` or `getattr(..., None)` probes outside
those helpers return `False` or `None`, and `tests/test_frost_signal_visibility.py`
statically resolves every `frost` bench path against the RTL hierarchy and the
visibility file, requiring `public_flat_rw` for writes and rejecting unresolvable
f-string paths. The file uses one directive per exact module and variable pair.
`public_flat_rw` covers both reads and writes. For shared modules the test follows
direct `COCOTB_TOPLEVEL` comparisons when resolving module-level imports and test
definitions. The test also requires one read-only constant for each package that
declares both functions and constants, because a coverage build registers the
points inside a package's functions only if the package has a public variable.
A bench whose every registry configuration forces full VPI still
requires valid RTL paths, but does not require selective visibility rules.
Imported helpers continue to require those rules. Waveform (`WAVES=1`) runs and
line and branch coverage (`FROST_COVERAGE=1` with `FROST_COVERAGE_TOGGLE=0`) keep
selective VPI visibility and run single-threaded; toggle coverage
(`FROST_COVERAGE_TOGGLE=1` or `control`), hang-probe (`FROST_HANG_PROBE`),
`FROST_FULL_VISIBILITY=1`, and default unit-bench builds expose
every signal (`--public-flat-rw`) and run single-threaded.
`FROST_VERILATOR_THREADS` selects the Verilator partition and worker count for
selective-visibility `frost` builds without waveforms or coverage (default 1), capped at
`NUMBER_OF_CPU_CORES` and Python's available CPU count. That count honors
`PYTHON_CPU_COUNT` when Python supports the override. In CI, `tests/ci_verilator.py`
sets `verilator_threads` to `4` on eligible indivisible single-worker, coverage-off
`test-verilator` rows (including the DDR tier of `Vector programs, CSR ordering`,
while its covered BRAM tier stays at `1`) and `1` on all multi-worker, covered,
toggle-coverage, and other CI jobs. Because Verilator 5.054 emits 0-based `Verilated::mtaskId(0)`
in `*_mtask0` while its threaded message queue reserves `0` for calls outside
any mtask, `tests/Makefile` runs `hw/sim/fix_verilator_mtask_ids.py` after
verilation on multithreaded local builds to shift 0-based mtask IDs to 1-based
before C++ compilation, so assertion `$stop` calls in `mtask0` queue cleanly
for `evalEnd()` on the main thread instead of deadlocking.
`FROST_RETIRE_TRACE=1` compiles and writes `tests/retire_trace.log` in `frost`
runs.

The `int_muldiv_shim`, [`fp_shim_pipe`](../verif/cocotb_tests/tomasulo/fu_shims/test_fp_shim_pipe.py)
and `coherence_home_array` benches
compare each stage against a Python queue through an isolated pulse, a gap,
three consecutive inputs and a full drain. The FP bench checks each ROB tag
from issue through forward wake, the result cycle and FIFO completion.
Its partial-flush case overlaps queued fast results and in-flight fast
operations, then checks each surviving tag, word and set of flags.
The multiplier check uses
`MULHU` to exercise all four tiles and each reduction level even when short
word operations are enabled. To repeat these checks with selective VPI and
two simulation threads, add the [unit probes](../verif/cocotb_tests/pipeline_visibility.vlt)
to the system visibility list and override cocotb's `--public-flat-rw` flag.

```bash
for key in int_muldiv_shim fp_shim_pipe coherence_home_array; do
    FROST_VERILATOR_EXTRA_ARGS='--no-public-flat-rw -fico-change-detect ../hw/sim/frost_cocotb_visibility.vlt ../verif/cocotb_tests/pipeline_visibility.vlt --threads 2 -Wno-UNOPTTHREADS' \
        ./scripts/frost.py cocotb "$key"
done
```

PD packet tests treat `inject_nop` as the only invalidation state. Payload
loads or holds without a reset or bubble clear. The PD bench checks held
payload across stalled reset, and ID checks that poisoned fault and illegal
status on a bubble produces no fault or real instruction. A paired AUIPC
takes its full target PC across a hold. A tagged reversal drops it, including
when the branch falls through across address wrap. Dispatch checks that
a branch or linkless jump owns the checkpoint across ROB tag wrap.
The composed
transition proof in `formal/check_pd_payload_equivalence.py` checks both
scalar and vector decode. Its negative controls include payload and validity
errors, an unqualified output and a missing ITTAGE call push.

The `decoded_bundle_queue` and `decoded_bundle_queue_depth2` benches run
the FIFO scoreboard at depths four and two. The
`decoded_bundle_queue_split_stall` and `decoded_bundle_queue_split_stall_depth2`
variants use separate early and late stall inputs for the shadow controls.
The depth-four split case drives two 794-bit packets and 181 shadow bits.
It checks replacement across all 25 groups of the head register and all
four late-stall copies. The depth-two split case uses three copies.
All four also connect the queue to pipeline control, the frontend validity
tracker and dispatch. With a tagged bundle held in ID, they flush a buffered
indirect jump or a consumed bypass, check both ROB allocation requests through
holdoff, and require the next two-slot bundle to dispatch exactly once.

Run `./scripts/frost.py cocotb <key>` to select one of these app-free
front-end benches. Unit Tests A runs the return stack, G runs `if_stage`
and `id_stage`, and H runs `pd_stage`, `fetch_dir_4b`, `instruction_type_decoder` and
`id_stage_vector`.
Unit Tests F runs `if_stage_btb_512`. Unit Tests I runs
`if_stage_halfword_key`, the two `_cold_return` variants and the two
`_slot2_bimodal` variants.

| Key | Checks |
| --- | --- |
| `return_address_stack` | Crosses pending and replayed calls, returns, swaps and idle cycles at empty, one entry and every full-stack pointer. Checks the visible pending result, repairs a damaged top, drains every surviving link in order and resets during a full-stack pop. |
| `backing_btb`, `backing_btb_four_way` | Train all four halfwords in a two-word fetch window. Check hits, sizes, return flags and targets, suppression on redirect and the last set boundary with both way counts. |
| `fetch_dir_4b` | Compares the four predictions before and after commit training with a banked saturating-counter model. One-hot predictions distinguish the two word orders, including the last row wrapping to row zero. A fixed-seed stream mixes collisions with unrelated writes. |
| `instruction_type_decoder` | Checks all 32,768 opcode, funct3 and funct5 combinations against a raw class table. Additional cases vary atomic ordering and rs2, CSR address and immediate, privileged encodings and return-stack hints. |
| `id_stage` | Checks both registered operations against the scalar encodings in Spike's `riscv/encoding.h` with FS enabled and VS off. Rechecks accepted words with FS off. Includes fixed-bit neighbors, all rounding modes, and every OP and OP-32 function pair. Rejected words must have no operands, destination or memory queue requests. Checks the load width carried in funct3 and legality in both slots. Reserved LOAD/111 retains its raw unsigned and load flags but cannot allocate a load queue entry. Both access and page faults check the fault address and prediction match at address wrap. |
| `id_stage_vector` | Checks OP-V, OP-VE and vector memory in both slots against Spike's fixed fields, the packed dot product encodings and a memory field table. FS off must reject floating-point arithmetic without disabling vector transfers. VS off must reject each accepted vector word. The Zvvm reference model selects matrix operations and tile transfers for the active profile. These default to enabled at VLEN 128, 256 and 512. Register group, overlap and vtype checks occur downstream. |
| `if_stage` | A nested return followed by a simulated target trap restores the outer link for the next prediction. Resets with a partial instruction and again when a stalled queue stops fetch. The replacement stream starts at an odd halfword and exercises both widths under stalls and memory gaps. Checks that a spanning branch keeps its launch direction across a simultaneous write, stall and release. Flushing a held packet discards it, and an alias fetch sees the updated counter. Filling, overwriting and emptying the return stack keeps each entry's cached-region bit matched to its return address. Over 12,000 random clocks of memory waits, stalls, redirects, faults and training, the tagged lookup of every delivered instruction equals a scalar predictor's lookup of its own PC, with the history and tables of the clock that fetched its window. The case requires each start, bank, window word and queue source in both slots, lookups that do not cover their word, allocation after a miss, and entries lost before training. For both sizes of slot 1 and of a slot-2 branch, slot 2's bimodal bit reads zero although its counter predicts taken. The entry clears `TAGE_HALFWORD_KEY` and `COLD_RETURN`; the two rows below each set one and take the core's setting of the other. |
| `if_stage_halfword_key` | Runs the `if_stage` cases with `TAGE_HALFWORD_KEY=1`, where each halfword of a word has its own tagged entries. |
| `if_stage_cold_return` | Runs the `if_stage` cases with `COLD_RETURN=1`, where the bench trains each jump with a recovery. Over 100 visits to one return, only the first needs a PD redirect. Each visit commits a correct return. Its fast-BTB counter stays weakly taken and the backing BTB gets no entry. An install keeps the counter of an entry that predicts taken and writes any other entry weakly taken. A return or JAL targeting another 4 GiB region gets no entry and removes the one at its index. The conflicting branch sits one fast-BTB table span away from the return PC. Promoted JAL installs write weakly taken, leave the backing BTB untouched, and push the RAS only for calls without marking them as returns. |
| `if_stage_slot2_bimodal` | Runs the `if_stage` cases with `SLOT2_BIMODAL=1`. Slot 2's bimodal bit follows the counter of its own halfword while the window's other three counters predict the opposite, on the empty-queue bypass and from the queue. |
| `pd_stage` | With RVY, moves the PCC upper bound one byte at a time across both slots at both instruction lengths. Checks spanning taken branches and fall-through overrides across address wrap. A held slot-2 backing prediction checks the target, refresh PC and return address for both predecessor sizes, with a plain jump as the no-push control. The entry clears `COLD_RETURN`, so no return without a BTB prediction redirects. Every combination of fast, tagged and bimodal predictions for a slot-2 branch gives the expected final direction and redirect, in both sizes and both offset signs. In this build the bimodal bit changes nothing. |
| `pd_stage_cold_return` | Runs the `pd_stage` cases with `COLD_RETURN=1`. A return without a BTB prediction goes to the top of slot 1's stack snapshot from either slot, in both sizes and as a coroutine swap. An empty stack, a fast prediction, a backing entry of the other size, disabled jump predictions, a bubble and a fetch fault each block it. A stall holds the redirect until it is used once, and a flush withdraws it, also during the stall. |
| `pd_stage_slot2_bimodal` | Runs the `pd_stage` cases with `SLOT2_BIMODAL=1`. A slot-2 branch without a tag hit or a taken fast prediction redirects to its target when its bimodal bit is set, and a tagged not-taken direction overrides the bit. A bubble, a fetch fault, another instruction or an older slot-1 redirect blocks it. A stall holds the redirect until it is used once, and a flush withdraws it, also during the stall. |

The fast BTB cases of `if_stage` fill every entry, find which words share one,
train and clear the last row of each bank, and take a spanning jump's upper half
from the next tag block. They follow the table size, and `if_stage_btb_512` runs
every `if_stage` case with the 512-entry table (`FAST_BTB_INDEX_BITS=9`).
`FROST_VERILATOR_EXTRA_ARGS=-GFAST_BTB_INDEX_BITS=9` gives the coupled fetch
benches `if_fetch_provider` and `if_fetch_provider_direct` that size, and
`FROST_VERILATOR_EXTRA_ARGS=-DFROST_FAST_BTB_INDEX_BITS=9` gives it to a
program.

The [formal guide](../formal/README.md#fetch-and-branch-prediction)
describes the immediate and target proofs and the separate checks on the
former redirect and capture helpers.

The `fetch_parcel_queue` bench compares parcel data, window metadata, occupancy
flags and registered backpressure against a FIFO model. It checks every legal
push/pop count pair, empty and partial bypass, shifted arrivals, pointer wrap,
full queues, and reset or flush with live entries. It instantiates the production
prepared-drain interface, independently varies the unused arrival and drain
cases, and checks raw control projections and masking of empty head entries.
The registered formal target also checks the default scalar-drain interface
with `bmc_raw` and `cover_raw`. The `if_stage` bench covers the same queue
integrated with fetch validation and instruction pairing. It checks
fall-through and target pairs, history selection across windows, delayed
spanning predictions, recovery after short and certified false hits, and
redirects while a split instruction awaits its upper half.

The fetch instance uses `PREPARED_DRAIN`: separate one-hot drains describe
no arrival and an arriving window. Registered arrival shapes select completed
parcel updates before the drain and arrival choices. The default scalar
interface uses `i_pop_count`. Both retain zero-cycle empty and partial bypass.

Run the queue representation and integrated IF checks with:

```bash
./scripts/frost.py run python3 formal/check_fetch_queue_refinement.py --actual --name actual
./scripts/frost.py run python3 formal/check_fetch_queue_refinement.py --integrated --name integrated
./scripts/frost.py run python3 formal/check_fetch_queue_refinement.py --integrated --fast-btb-index-bits 9 --name integrated_btb_512
```

These relate every stored bit, check reset and an arbitrary transition for
each represented occupancy and ring head, and retain source snapshots and
counterexamples under `sim_build/fetch_queue_refinement/`. Queue occupancies
range from 0 through 16 and metadata occupancies from 0 through 8; unreachable
overflow encodings are outside this relation. The integrated check also proves
caller headroom and compares IF outputs and paired next state. It gives both
sides one fast BTB size, 256 entries unless `--fast-btb-index-bits 9` selects
512, and refuses to compare two different sizes. Raw and native
frontend modes, the selected arrival-shape proof, and negative controls are
described in `formal/README.md`. A supplied queue snapshot with the same state
encoding can additionally be compared over all states and inputs using
`formal/check_fetch_queue_transition.py`. With `--actual`, this check reads
parcel and metadata widths from the elaborated fetch stage and verifies
both standalone queues use those widths.

Applications run from low BRAM by default. To run them from cached DDR:

```bash
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb hello_world
```

The `32 and 64 KiB L1I` job runs in both tiers. The `ifread_test` and
`smc_fencei_test` variants use `_l1i32` for VCU118 and `_l1i64` for X3.
The X3 cases use the hardware reset sweep. Run
`./scripts/frost.py cocotb l1i_set_test_l1i64_hw_sweep` to check all 512
sets, a 48 KiB warm footprint, the data of a fourth line in each set, a
five-line conflict at set 389 and two Sv39 aliases of physical set 426. The
32 KiB cases are `l1i_set_test_l1i32` and `l1i_set_test_l1i32_hw_sweep`. The
unsuffixed programs retain the 16 KiB default. Unit Tests I checks the same
board capacities with `frost_cache_l1i32` and `frost_cache_l1i64`, including
hardware initialization, instruction invalidation and the data of every L1I
way. A fence issued on reset release must wait for the longer instruction
tag sweep. The fence tests also hold the request after completion to check
that the acknowledgement stays high until the request drops.

Block benches ignore this setting, and so do applications with a fixed
layout, such as `opensbi_smoke`. In the DDR tier, pytest skips the programs
in `DDR_TIER_EXCLUDE`: the DDR probes (`ddr_*`), which already target DDR,
the fetch fuzzers (`*_fetch_fuzz`), which use their own build,
`rvfi_memory`, `rvfi_memory_l1i32`, `hart_mixed_page_word1`,
`presenter_mixed_page_word1` and `split_fetch_stall_test`, which already run
from DDR,
`vec_dot4_v256` and `vec_dot4_disabled_v256`, which select their own layouts,
`vec_string_<part>_v*` correctness sweeps, which CI runs in the BRAM tier,
`fencei_jit_bench`, whose generated code already runs in DDR,
`zfh_test`, whose operations use only registers,
and `vec_perf_bench_v*`, `vec_perf_bench_shapes_v*` and `vec_util_matrix`, which always
place the program in cached DDR. It also skips
`ecc_scrub_test`, `cache_counters_openocd` and `hw_debug_check_openocd`, whose
programs run from BRAM in either tier. `device_shield_test` (with
`SIM_FAST_MAINT=0`) needs its device store to wait for the L2's reset
sweep; a program in DDR cannot start before the sweep ends, so it runs in
the BRAM tier only.

`zfh_test` compares all 26 saved words from a dense mixed-precision FP
sequence with a sequence separated by flag reads. It initializes each
result buffer with a different marker so an omitted store in either
sequence fails before the two results are compared for equality.

`./scripts/frost.py cocotb ddr_walk` starts a BRAM program with a 256 KiB
DDR model. Its own regular-CI shard preserves the other DDR probes' startup
sample counts. Its position uses a 1200-second estimate until a hosted
duration is available. A simulation-only zero image supplies the initialized
memory contents.
The program checks all 4,096 lines before writing, walks eight bit positions
in both polarities per boundary line, then checks 256 distinct byte tags
after flushing four lines. The bench supplies clean ECC polls. The model
allows reordered replies with latency jitter and disables prefetch so the
L2 overlap counter must advance on demand misses. Set
`FROST_DDR_CAPACITY_LOG2_BYTES=31` to exercise the VCU118 tag-only path
in the same reduced model. The bench checks the corresponding counts
and the pass marker. The full walk and actual controller offsets and ECC
checks are described in the
[FPGA guide](../fpga/README.md#ddr-walk).

`served_window_resteer_fetch_fuzz` turns off the optional Normal read caches
so that its loop meets the SoC's AXI instruction-delay model. Each reset run
must see both injected AXI delays and predicted-target fetch waits and finish
all 2,000 iterations with correct counts and sums. Because the AXI provider
holds its delayed request, the program does not require a stale-window
resteer; the `if_stage` bench supplies stale window tags directly and checks
rejection, retry, and delayed-target handling.

Run `c_ext_test` or `call_stress` to check ordered call records. The former
checks each recorded link PC and crosses compressed loads and stores with
ordinary accesses. The latter checks the three call counts and both printf
sections. The `c_ext_test_fetch_fuzz` and `call_stress_fetch_fuzz` entries run
the same checks with randomized fetch latency from BRAM.

`hello_world` checks the first greeting at the serial pin. The application
with its normal one-second period also serves as the boot image for reset
and reload tests. To run the opt-in periodic check, use
`./scripts/frost.py cocotb hello_world_period` with the desired memory tier.
It sets a 65,536-cycle period, requires greetings 0 and 1 with one complete
cycle-count report between them, and checks both that delta and the observed
spacing between UART writes. The reported delta can exceed the period by
up to 4,096 cycles. The greeting spacing can differ by up to 8,192 cycles
to allow for formatting and sending the report and second greeting,
including cold DDR fetches. The observer also decodes TX.

`ns16550_test` and `ns16550_irq_console_test` compare the complete decoded
serial transcript with fixed bytes at the normal UART clock. The first test
also checks LSR timing. The interrupt test checks each machine external
cause and APLIC claim and requires the final interrupt to clear IER.

In the BRAM tier the default is two boots with a reset in between. The
second boot starts from what the first leaves for the reset to clear, such as
dirty L1D and L2 lines, interrupt enables and pending interrupts, a CLINT
compare, the NIC or the DMA test engine set up, a fatal writeback stop with
the memory-error log set, and FPU state, and with the branch predictor's
tables trained, which the reset does not clear. The DDR tier defaults to
one boot because the application changes its image in DDR. Entries with
`rerun_after_reset=False` run once in both tiers. The registry can also
set `COCOTB_NUM_RUNS=1` directly, as for `nic_dma_stress`. The
`fatal_stop_irq` and
`fatal_stop_irq_with_engine` tests boot once per combination of machine
external, timer, or software interrupt and arrival at or after the fatal stop,
and the last boot also checks that a halt request does not enter Debug Mode
after the stop.

`fencei_jit_bench` has its own regular-CI shard and runs once in the BRAM
tier, with `SIM_FAST_MAINT=0` and an eleven-million-cycle budget (about twice
its measured 5.38 million cycles). The driver runs in BRAM, but all generated
code runs in cached DDR and exercises the L1I's one-cycle valid clear. Moving
the driver to DDR adds no invalidation case, so the DDR tier skips it. The
benchmark retains its full default sections and iteration count. The cycle
budget ends a hung run before the CI job's four-hour limit.

`vm_test` and its aperture configurations use a three-million-cycle
budget. `ptw_recovery_test` uses twelve million cycles for its complete
branch-delay and walker-discard matrix. Their SFENCE.VMA operations drain
committed stores, invalidate L1I and flush fetch and translation state.

`sysreset_test` runs in both memory tiers and checks word and halfword reset
requests, invalid writes, reset state and BRAM retention. Its marker is
part of both load images, so loading the program clears state from an
earlier invocation without clearing it on the resets under test.
The local `sysreset_test_hw_init` runs the same cases with `SIM_FAST_MAINT=0`.
It traces the L2 set walk after each external reset and each SYSRESET write.
In the BRAM tier a SYSRESET can interrupt the preceding walk. The bench
waits for the final walk after each reload.

Run `./scripts/frost.py cocotb vcu118_boot_chain` for the OpenSBI and
SYSRESET case and `./scripts/frost.py cocotb vcu118_boot_checks` for
the other five cases. In CI the two jobs run only when someone starts
the workflow manually with `extended_cocotb` enabled. Pushes to `main`
and pull requests skip both jobs.

The test starts `frost` in the BRAM boot ROM. A mode-0 SPI NOR
serves an image packed by `fpga/flash/make_flash_image.py` with the FSBL,
the compiled VCU118 device tree and small OpenSBI and U-Boot stand-ins.
At each board clock period the test checks the SPI startup sequence and
compares SCK with both the firmware divider and the limit in the matching
scalar or vector device tree. The divider uses each stage's recorded build
clock and must allow the MISO round trip in the board constraints.
The test checks the bytes received by the ROM and the first firmware
retirement in either slot. It checks the address, data and byte enables of
each FSBL probe and restore before checking the three clear ranges.
The marker occupies the last DDR block, outside both probe passes and
the cleared regions. The `vcu118_boot_chain` entry selects external tags
so that the marker at `0xffffffc0` stays accessible. The stand-ins check
the images with CPU loads, write back a marker and a changed entry word,
request SYSRESET, and check the reload. If the core retries a U-Boot load
after a cache flush, the monitor checks that it retires at the same PC
without a machine trap save. Bad OpenSBI bounds must halt before copying.
A bad CRC must halt after the copy, fence and readback, before the DTB
or U-Boot copy.

The fast test in [test_vcu118_flash.py](test_vcu118_flash.py) compares
the bench's expectations with SPI control writes from both boot stages,
the FSBL stores through the start of the first clear and the marker
written by the U-Boot stand-in. It runs the compiled code in Spike.
It also checks the build clocks against the RTL and device trees, pins
the original probe pattern and checks clear ranges against the linker
layout and flash capacities.

The ROM writes each word to `BOOT_SRAM_DATA_REG`, waits for SRAM busy to
clear, then stores the same word through the CPU. It also polls SRAM busy
before programming and after the copy. The bench requires programming
port A to write before CPU port B for every word and rejects same-edge
writes to overlapping bytes. It reports the minimum B minus A separation
by request phase, with phase 0 on a rising `i_clk_div4` edge. A short
FSBL fixture also reserves port A through the loader input
for the final word, checks the ROM's busy poll and executes that word
after FENCE.I. The shared-clock signature checks vary the reset release
phase across boots to cover all four request and FIFO acceptance phases.

Two shorter runs isolate the SRAM copy with the loader idle. Both use the
scalar board's clock period, UART setting, 32 KiB L1I and 4 MiB L2.
They drive only top-level pins and check the four-clock local response.

- `./scripts/frost.py cocotb vcu118_boot_sram` checks the write order on the
  shared CPU and SoC clock used by the VCU118.
- `./scripts/frost.py cocotb vcu118_boot_sram_async` uses FROST's optional
  independent CPU clock (3,000 ps period, 700 ps offset) and checks the
  same ordering across the AXI clock crossing. The VCU118 wrapper leaves
  `ASYNC_CPU_CLOCK` at zero.

Equal data on the two buses cannot establish the result in physical RAM.
All three runs use sparse 2 GiB behavioral DDR with both ready bits asserted
and the scalar core. The full chain uses simulation cache sizes and sets
`CLK_FREQ_HZ` to 3,686,400 for the timer and UART so that the serial drain
fits the progress deadline. The board clock generator, STARTUPE3, real
DDR initialization, clock skew and flash startup in continuous-read or
deep-power-down mode are outside the simulation.

`opensbi_smoke` uses a twenty-million-cycle budget for firmware boot and
its S-mode payload. It requires the SRST extension and checks that shutdown
returns `SBI_ERR_NOT_SUPPORTED`. The observer compares the DBCN message bytes
and the payload checks the returned byte count. Phase F checks that PMU
event-info accepts mapped raw selectors and rejects unmapped ones. It also
checks that misaligned `FLH` NaN-boxes the halfword, `FSH` preserves adjacent
bytes, and compressed stores preserve their guards in S and U mode. Its
misaligned accesses to DDR use the misaligned-access engine.
`opensbi_smoke_no_misaligned_hw` exercises the same checks with the engine
disabled, so OpenSBI emulates those accesses, as it does for low BRAM.
The local `./scripts/frost.py cocotb opensbi_smoke_vector_v256` target
also checks active and masked bytes, store guards, whole-register transfers
and preservation of `vl` and `vtype` on misaligned low BRAM accesses.

`opensbi_reset_cold` and `opensbi_reset_warm` each have a covered BRAM-only
CI shard. Run them locally with
`./scripts/frost.py cocotb opensbi_reset_cold` and
`./scripts/frost.py cocotb opensbi_reset_warm`. A small supervisor payload
checks SRST probing, rejected shutdown/type/reason requests, and a real reboot
through OpenSBI. The bench checks the 64-cycle request, surviving debug and
memory transport, first retired boot instruction and the shim's request for a
fresh BRAM and DDR preload before firmware can run again. It returns directly
from its final ReadOnly phase without the ordinary application's final-edge
wrapper.

These tests shorten firmware setup with a tree containing the boot hart,
DDR, a 256-byte persistent region, console and SYSRESET, and DDR model
latency 1. The payload dirties four blocks. The bench matches each sentinel
on the DDR write channels and requires a successful response for each
before SYSRESET rises. They use the same firmware
cache, guarded build rule and boot messages as `opensbi_smoke`; changing the
payload or packer does not bypass the firmware input checks. The reset request
has a ten-millisecond simulated-time budget.
In this design OpenSBI routes both the cold and the warm reboot request to the
same SYSRESET register, so the two tests exercise the same hardware reset and
differ only in the SBI reset type the firmware must accept.
They cover the reset call, boot entry and reload guard. A second Linux boot
requires fresh images. `opensbi_smoke` retains the full device
setup.

`mmu_reach` is a manual benchmark, excluded from the pytest application
matrix. It runs dependent data and instruction chains at 1, 4, 16, 20, 32,
and 64 pages after warmup traversals, plus a data control at fixed offsets.
Separate data chains use leaves at each Sv39 level to measure walk depth.
Its address space switch loop alternates two roots mapping the same virtual
addresses to distinct physical data. Untimed checks verify each page's pointer
and signature; instruction checks verify the visit counter and terminating PC. The
application reports cycle counts through UART and runs once. Setting
`FROST_MMU_REACH_TRACE` to an absolute output path captures MMU presentations,
accepted operations, physical translation results, retirements, cancellations,
invalidations, walks, coherent reads, and L0 events as JSONL. Allocation identities
distinguish reused ROB tags. Fetch events identify page transitions. Set the
variable inside the container invocation.

`mmu_resident` is a manual benchmark too. Each of its loops warms a 4 KiB
working set that fits the DTLB, optionally loads once from 16 superpages,
which install in the DTLB and push the set out of it, and then times a
32 KiB DCPerf-style pointer chase or a 1,024-line scan through a superpage
that stores each word it reads to a 4 KiB stack page. Because an S1 cache hit
refills the DTLB, the sweep costs a few cycles; without the refill, every
access to the pushed-out pages would resolve in S1 and the stack page's
stores would lose their early address. It checks the chase's final index and
the scan's counters, reports cycles through UART, and marks each timed window
in `sscratch` as `mmu_reach` does.

`FROST_PTW_COHERENCE_TRACE` captures PTE addresses and responses, accepted
ReadOncePTW requests, and home probe data as JSONL without application markers.

`freertos_demo` runs twice in BRAM to check that its private linker script
and startup code reinitialize the kernel, heap, and application state.
Each run requires five successful queue sends and receives the values 1
through 5 in order. The first send wakes the higher-priority consumer while
the producer owns the UART mutex. The consumer must see that contention and
the ownership canary must stay exclusive throughout the protected sections.
The simulation budget is three million cycles.

Each boot of `mret_drain_deadlock` must retire the linked return target
after all 16 MRETs, with four cached DDR stores per return. At least one
MRET must wait at the ROB head with committed stores still draining. The
program checks that the last stores left all four words zero.

The `mtimer_stress` budget is two million cycles for all 20,000 iterations
of its memory and ALU loop. The observer counts both stores per iteration
across both retirement slots. It matches the machine timer trap count and
the first nonzero and last interrupted iterations against UART, requiring
delivery during iterations 1–4,999 and 15,000–19,999. Each handler must
return to the interrupted PC. The final loop index must be 19,999 and the
accumulator must be `0x16f3eb0a`.

`irq_mie_window` requires one pending timer
trap at the clear of a single MIE pulse with MPIE set. `tick_torture_sim`
checks for a timer trap returning past WFI after the first DDR sweep,
even if that sweep reached the tick target. It recomputes the expected
reduction from the completed sweep count.

The table covers applications collected by pytest that run once because
the registry sets `rerun_after_reset=False` or `COCOTB_NUM_RUNS=1`.
Standalone benches such as [`cpu_top_memory_errors`](#cpu-memory-error-responses)
reset the CPU themselves for each case.

| Entries that run once | Reason |
| --- | --- |
| `ddr_walk` | The zero sweep must precede all DDR writes. CPU reset retains the patterns from the first boot. |
| `hart_mixed_page_word1`, `presenter_mixed_page_word1` | One boot of the fixed DDR image exercises both crossing directions and four same-page loops. The bench checks each retirement sequence through the final trap. |
| `split_fetch_stall_test` | One boot of the fixed DDR image sweeps the full-queue stop across both page ends, checks the F1 owner and refetch PC, and requires a single-owner F1 bypass. |
| `vec_arch_test_v256`, `vec_arch_test_v128` | One BRAM signature and timer sweep at each width. |
| `vec_util_matrix` | Checks vector HPM pulses and useful work at VLEN 256 with fixed cached DDR. Runs once on the BRAM axis. |
| `vec_perf_bench_v128`, `vec_perf_bench_v256`, `vec_perf_bench_v512`, `vec_perf_bench_shapes_v128`, `vec_perf_bench_shapes_v256`, `vec_perf_bench_shapes_v512` | One application boot with warmed scalar and vector measurements. Each width forces cached DDR and skips the duplicate tier. |
| `coremark_pro_loops`, `coremark_pro_nnet`, `fencei_jit_bench`, `fetch_align_probe`, `fplat_probe`, `irq_take_latency`, `ldlat_probe`, `lq_stale_slot_probe`, `vec_stride_test_v256`, `vec_index_test_v256`, `vec_segment_test_v256`, `vec_ff_test_v256`, `vec_vstart_irq_test_v256`, `vec_uncached_test_v256`, `vec_uncached_grant_test_v256`, `vec_crypto_irq_test_v128_sha512`, `vec_crypto_irq_test_v128_aes_sha256`, `vec_crypto_irq_test_v256_sha512`, `vec_crypto_irq_test_v256_aes_sha256`, `vec_device_shield_test_v256`, `vec_csr_order_test_v256`, `vec_page_reuse_test_v256`, `zfh_test` | Run time |
| `opensbi_smoke`, `opensbi_smoke_no_misaligned_hw` | The shim refuses to re-enter mutable OpenSBI state without a fresh preload |
| `opensbi_reset_cold`, `opensbi_reset_warm` | Each bench issues its own S-mode reset, checks PC zero and waits for the reload request |
| `amo_irq_torture_sim`, `coremark`, `coremark_link1`, `coremark_ddr_stack`, `coremark_sv39`, `coremark_profile`, `coremark_pro_core`, `coremark_pro_linear_alg`, `coremark_pro_radix2`, `itlb_test` (and its aperture variants), `pde_return_hazard`, `restore_window_stress`, `sprintf_test`, `tick_torture_sim`, `tomasulo_perf`, `wfi_lost_tick`, `window_skip_repro` | Each kind of state it leaves for the reset is also left by a shorter application that runs twice, and where CI collects its coverage, its second run reaches no coverage point that another application misses |
| `vec_string_<part>_v128`, `vec_string_<part>_v256`, `vec_string_<part>_v512` | Bounded string-correctness programs; each runs the application once and its cycle ceiling is measured |
| `nic_dma_stress` | The registry sets `COCOTB_NUM_RUNS=1` and an 800,000-cycle budget. |
| `sysreset_test` | Its harness reloads the same memories over all three stale markers and checks both reset widths on each load. |

Entries with `nic_mac_clocks=False` run as on a board with no NIC link
clock: both MAC clocks absent and their clock-OK levels low, so the NIC keeps
its MAC domains in reset ([NIC](../hw/rtl/peripherals/nic/README.md#reset-and-clock-domains)),
and the simulation saves the evaluations of the MAC clocks' edges. Application
entries using this setting never touch the NIC's registers, DMA, interrupt,
or link status. The SoC's simulation-only NIC-access monitor detects register
transactions after local reset, with or without the cached tier. A run fails if such an
application loads or stores in the NIC's register window. The NIC programs,
`opensbi_smoke`, and
`pma_fault_test`, which loads from the NIC's window to check a PMA boundary,
keep the clocks. The standalone `linux_*` instruction-pattern tests run
without them. Registry entries default to keeping the clocks.
`FROST_NIC_MAC_CLOCKS=1` overrides a clock-free default for comparisons;
`FROST_NIC_MAC_CLOCKS=0` selects the guarded clock-free mode explicitly.

`misprediction_flush_controller` checks that the registered fetch flush
matches the individual recovery pulses on every edge. It exercises early and
retired mispredictions together with traps, xRETs, native and translation
fences, reset, one-shot slot-2 checkpoint freeing across checkpoint reuse, and
the decoupled slot-2 BTB pending-hold register across back-to-back dual-branch
commits, early/commit recovery, full flushes, and `COLD_RETURN` policies.

`tage_history` checks path and direction history updates (including incremental
folded table indices over the `(6, 18, 54, 128)` direction history lengths),
reset, predecode and early recovery, and retirement restores. It covers saved
lookup training for conditional branches and JALRs, the two-deep oldest-first
slot-2 training hold FIFO (including same-cycle shift on drain, tail replacement
on overflow, and per-slot FTQ reuse invalidation/compaction), and freeing JAL
entries. With `FROST_VERILATOR_EXTRA_ARGS=-GDUAL_HOLD=0`, the ordering case
checks replacement in a one-entry hold and the three two-entry cases are
marked skipped.
The commit recovery cases drive a registered conditional or JAL miss on the
flush edge. They check the restored histories, training for the retiring
conditional, and training after reuse of the squashed branch's ROB tag. Both
speculative pointers and the first new owner use the retiring row while the
commit pointer advances to the next row, including across the 63-to-0 wrap.

The `tage_history_owners` formal target proves the four FTQ owner and
read-after-write checks on the history module's internal signals. The real
predecoder and dispatcher see independent packets. The predecode packets
follow the fetch pairing rule, including a conditional branch with its
fall-through instruction. A symbolic ROB window supplies legal tags for
allocation, early resolution and retirement on each edge. The six-frame
cover includes concurrent reads with a wrapped slot-2 write and a paired
conditional branch at both stages. A fast test compares the predicates and
enables to the simulation RTL.

The `early_redirect_completion` proof connects the early redirect and flush
controllers. An accepted redirect flushes fetch and the next backend flush
carries its ROB tag, unless an older full flush discards the entire window.
The simulation check observes the same signals in the core.

The `flush_rat_bridge` formal target checks eight frames of checkpoint
ownership from dispatch through early or commit recovery to the RAT.
It checks the controller's registered mask and its effect on occupied slots
separately. A commit can free an ID one edge before the mask arrives, and a
save on that edge must survive. The cover uses the same circular ROB model
and reaches a branch that saves while its fall-through instruction renames.
Fast tests check the controller connections through `tomasulo_wrapper` and
require matching sources, commands and depths for each safety and cover pair.

The `ras_flush_checkpoint` formal target checks that a full flush restores
the latest snapshot dispatched to a surviving ROB head, or the retired stack
when the ROB is empty or a trap squashes the head's commit. It checks that the flush
suppresses push and pop replay regardless of the checkpoint payload. Its
covers exercise both allocation slots, head-tag wrap and the retired fallback.

`ex_comb_synthesizer` checks the selected BTB update and return-stack
operation for an early direct or indirect jump, call, return, or coroutine swap,
along with late BTB priority ordering (`recovery > slot 1 > slot-2 hold > slot 2`)
and non-training slot-1 bypass.
It checks both instruction lengths and the full link address for a push.
The entry clears `COLD_RETURN`, so correct returns and JALs train nothing. With
`COLD_RETURN=1`, in `ex_comb_synthesizer_cold_return`, a correct return or JAL
installs its fast-BTB entry from slot 1, the deferred slot-2 hold, or slot 2,
after slot-1 training and every recovery, while non-return JALRs still train
nothing.
`early_misprediction_recovery` checks execute-time branch and JALR recovery as
well as allocation-time JAL staging, launch conditions, and fallback to
commit-time recovery. `cpu_top_early_jal_ras_flush` builds `cpu_top` with
`EarlyJalrRecovery` cleared and `EarlyJalRecovery` set and checks that an older
load fault restores the return stack after a younger direct call has launched
early recovery.

`debug_fetch_barrier` checks invalidation before GO, retained targets, request
withdrawal, acknowledgement without replay, and reset in each request phase.
Its fetch-provider composition checks cached windows and old responses arriving
on or after the invalidation edge. A Normal refill installs one edge
after receipt and publishes on the next unstalled edge. The tests check
single-cycle resident reads, replacement on both parities, and consecutive
replies in both orders across same-row and different-row boundaries. They
also check request and publication stalls, a fence cancelling both replies,
reset with a full register, and fault cancellation on redirect.
`debug_slice_writer` interrupts each mirror phase with one or four loader
cycles. It checks that each half of a BRAM row reaches the instruction copy
once and leaves the data copy alone. It resets the writer for one clock and
for 32 clocks with a request staged, queued, in either cycle of the completion
delay or crossing back in Gray code. Requests and completion must wait until
the divided side has left reset. Each case checks both copies of eight new
program-buffer words and the final counts for all four release phases. The
mixed traffic case
also drains the queue at 255 and 256 writes to catch completion count aliasing.
`dtm_core` checks sticky status and hard reset with outstanding requests,
including a coincident reply and a replacement queued while the core is held.
The first DMI scan after power-on reset must capture zero address,
data and status before the first update. The test shifts in a NOP and
checks that it sends no request. It repeats the check after resetting
during a failed or unanswered access and checks the idle hint, address
width and version in `dtmcs` each time. A successful read returns the
full seven-bit address alongside its data. The test also checks all
41 bits after hard reset with and without an outstanding transaction.
A soft status clear preserves both a pending read and its result.
The test also captures busy while shifting in a write. It checks that
an idle edge with DTMCS selected preserves busy before resetting the TAP.
Sticky busy clears, the pending read returns its data and the write never
reaches the module. On every DMI update the driver checks that a new
request and a busy transport cannot coincide after a normal capture.
`debug_module` checks the complete active DMI address map after
activation, after writes to implemented words and absent addresses,
and after reactivation. It checks that both hart reset bits clear together
on acknowledgement and return if reset persists. It also probes every unsupported command type
in both running and halted states and checks individual error clears.
Further tests check DMI replies, cancellation of a pending write, byte
enables across program-buffer words, read and write autoexec for each
program word, attempts to clear errors while busy,
halt priority with a prior resume acknowledgement and a full-width `ddata`
write following a narrow read. Access Register with bit 23 set reports
`cmderr=2` before checking hart availability. A command write during
busy reports `cmderr=1` ahead of a program exception, mirror overflow
or a fatal stop on the same clock. Colliding reads and writes across
`data0`, `data1` and `progbuf0..7` while busy latch `cmderr=1`, ignore
later `command` writes until W1C clear, and re-run only the original
command via `abstractauto`; with `transfer` clear, `write`, `aarsize`
and `regno` are ignored, while 128-bit register transfers without RVY
report `cmderr=2`. On an RVY build the bench checks the eleven data registers,
the capability-wide transfer sizes, and the tag and metadata the module presents
to the hart for each kind of command.
A running hart ignores a resume request and queues nothing for the
next halt. In a write that keeps the module active, `resumereq` without
`haltreq` clears `resumeack` even on the edge that observes an earlier
Debug Mode exit. The bench checks every resume stage, both with and
without `ndmreset`, and checks that `haltreq` suppresses the clear.
The slice writer must present the initial words at fixed addresses and
generate the correct instructions for all 32 GPRs with and without
program-buffer execution. The registered GO tests check slice completion
after reactivation, stable targets, acknowledgement, reset and module
deactivation. The first halt waits for slice publication. The write that
activates the module ignores `haltreq`, `ndmreset` and `resumereq`,
and repeating it applies them. A first halt during `ndmreset` release or an
independent core reset checks reset and halt levels, control readback and
availability through publication, halt cancellation, deactivation and
non-assertion on a running hart.
Core reset cancels commands and resumes awaiting GO acceptance. `ndmreset`
cancels them on the clock after its write, with the core reset arriving 1, 3 or
9 clocks later, and a resume in the same write never raises GO. On the clock
where an earlier resume completes, a write with `resumereq` and `ndmreset`
with `haltreq` clear leaves `resumeack` clear. A write with `ndmreset` alone or
with `haltreq` keeps the acknowledgement, whether the earlier resume's GO
was taken or still pending. A command
whose GO the hart takes on the `ndmreset` write runs to completion after the
reset, and a take one clock later is cancelled. Reset, fatal stop and
deactivation leave an interrupted resume unacknowledged at every stage. A
program that a deactivation left running returns by its own `dret` while a
resume waits for the slice or presents GO: the resume is acknowledged, no GO
stays pending, and a later halt is not resumed. The bench also drives the
hart's fatal-stop input and checks the unavailable `dmstatus` and `haltsum0`
report, a refused command with `cmderr` 4, a command in flight ending with busy
clear, a resume in flight ending without acknowledgement, and a lone
`resumereq` that clears the acknowledgement and starts nothing.
`debug_conformance` checks RISC-V External Debug 0.13.2 over JTAG on
`platform_top` with a BRAM program at `BOOT_ADDR=0x1000`. It checks the
generic TAP's IDCODE after TAP reset, `dmihardreset` while system reset
delays a DMI reply, and `dmstatus` while the debug module is inactive.
Hart checks cover halt priority, narrow register reads, busy accesses to
`abstractcs` and the program buffer, zero `command` readback after both a
successful command and one with a nonzero unsupported type, and unsupported
options on a running hart. Back-to-back `dmcontrol` writes pulse `ndmreset`
with `haltreq` held, both while running and after an injected fault latches
a fatal stop. The hart parks with `dpc` at `BOOT_ADDR`, both `havereset` bits
stay set until `ackhavereset`, and the first boot store reaches BRAM exactly
once after resume. Separate cases with `USE_BEHAVIORAL_DDR=0` hold the
programming port busy from activation through reset release for `ndmreset`,
`SYSRESET` and external DDR fabric reset (`i_ddr_axi_rst`), and also land a
JTAG halt write on the last common-clock CPU reset edge and its neighboring
edges for `SYSRESET` and `i_ddr_axi_rst`. A halt accepted by the final CPU
reset edge saves the boot address without executing the store. A request one
clock later lets the store execute once and halts the hart in its loop.
With `haltreq` clear, a halted hart runs after `ndmreset`:
it repeats its boot store, sets `havereset` and leaves `resumeack` clear.
`ndmreset` cancels a resume requested in the same write, or one still waiting
for a program-buffer word, before the hart sees GO. System reset without
power-on reset clears a held `haltreq`, the program buffer and `data0`, and a
DMI read started during it returns the inactive value afterwards.
Run `./scripts/frost.py cocotb debug_conformance_async` for checks with
independent CPU and SoC clocks. The six common-clock edge cases return
immediately in this configuration.
After the hart stores to `progbuf7`, the test compares DMI readback with what
the hart loads and executes. A separate control checks the countdown with
and without a data read while busy. Set `FROST_DMI_TRACE=1` to log DMI reads
and writes. The transport reset test logs its raw scan results directly.
`debug_fatal_stop` and `debug_fatal_stop_with_engine` run `memerr_test` through
the JTAG debug module without and with the misaligned-access engine. A hart the
debugger halted, and a running hart, stop on a real cached writeback error. The
debugger then sees the hart as unavailable, `haltreq` does not enter Debug Mode,
an abstract command ends with `cmderr` 4 and busy clear, and after `ndmreset`
the hart halts and a register access works. Clearing and setting `dmactive`
leaves the hart unavailable, and a `resumereq` after the stop clears the
acknowledge of an earlier resume. A last case raises the stop, through forced
flops, as a single step completes; the hart does not enter Debug Mode and no
further step completes. OpenOCD cannot reach the fatal
stop in `debug_openocd_test`, whose program raises no memory error, so no
OpenOCD run covers the unavailable state.
`debug_test` drives the JTAG debug module directly. It checks the first park
fetch with the programming port stalled, deactivation and core reset during run
control, and completion of a program-buffer SYSRESET on re-park. For a reset
in the JTAG scan immediately after resume, it follows GO, DRET and the resume
acknowledgement. The DM reports the hart unavailable once it requests reset and
keeps the acknowledgement after the hart becomes available again. When a program
that a deactivation left running returns by its own `dret` while a resume waits
for the slice, the resume is acknowledged, no GO follows and a later halt stays
halted. It also checks precise halt and resume with a cached store, AMO or
device read outstanding in each privilege mode. The bench extends DDR latency
for a cold refill and delays a FIFO reply by clearing and restoring its
registered valid bit while checking the data stays stable.
A halt request that arrives while an
`ebreak` waits for an older store enters Debug Mode first, with `dpc` at the
`ebreak`, and the next resume reports the breakpoint. When a device read's
reply is held for longer, `dmstatus` polls still complete and report the hart
running, and it halts once the reply arrives. The older-load-fault case checks
both the return stack and the architectural state of a younger indirect call
discarded by the trap. The branch fall-through test watches both ROB allocation
and retirement ports for paired arithmetic, load, store and illegal instructions.
It checks both outcomes and steps a branch with a younger store. The separate
compressed-breakpoint case checks Debug Mode entry at the fall-through PC and
execution at the target when the branch is taken.
`debug_openocd_test` runs
OpenOCD and GDB sessions through `remote_bitbang`, `cache_counters_openocd`
reads the cache profiling counters that way with `fpga/debug/cache_counters.py`,
and `hw_debug_check_openocd` runs the debug-port check and confirmation
procedures of `hw_regression.py` (`fpga/debug/hw_debug_check.tcl`: dtmcs, halt,
dpc, resume, and separate running-state confirmation) on the simulated core.
The bench suppresses one raw DMI reply pulse to keep the request outstanding
at `dmihardreset`. It also checks that the second reset finds DMI idle. Both
resets require a cleared capture and a successful `hartinfo` read.
If OpenOCD is missing, cocotb marks each affected session skipped in XML.
Missing `${RISCV_PREFIX}gdb` skips only the GDB session. The CLI and pytest
report a skip when every selected session skips. CI sets
`FROST_REQUIRE_OPENOCD=1` to fail on a missing tool and requires both
sessions of `debug_openocd_test`. GDB checks registers, memory,
software breakpoints, and single stepping through OpenOCD. OpenOCD's
simulation configuration uses a 60-second RISC-V command deadline for
program-buffer cache maintenance. With full toggle coverage,
`debug_openocd_test` allows 240 seconds for that command, 8 or 20 seconds
for halt waits, 480 seconds for GDB server startup and remote replies,
and 7,200 seconds for the GDB session. The
[memory-response tests](../verif/cocotb_tests/cpu_ooo/memory/README.md) cover
the portable and Xilinx builds of the load-data mux.

The `dmmu` and `dmmu_1g` benches check translated hits, walk responses and
early store lookups against an independent memory-map reference. Device
cases cover the MMIO, APLIC and full IMSIC windows, their boundary pages,
permissions, atomic-access faults and superpage offsets.
Warm-buffer checks cover one-cycle load/store/SC/LR/AMO routing, successive
tags and payloads, LQ look-ahead, permission changes, invalidation and remapping.
A partial flush overlaps a killed S1 resolution with an older bypass.
A refusal read for a flushed operation leaves a later load or store on the
same page waiting for its own walk, and a clean leaf read for it resolves
that operation. A store arriving with the refusal follows the replacement
load through translation. After DTLB eviction and an S1 refill, both early
store ports must distinguish that NC or IO mapping from plain BRAM.
In an RVY build with the tag table (the top 1/128 of DDR), the gigapage
cases need a gigapage of DDR clear of the table, which 1 GiB of DDR does not
have: `dmmu_rvy_4g` runs them at 4 GiB, and a gigapage that covers the table
must fault on the table's pages and never take the one-cycle bypass.
The [data-MMU driver](../verif/cocotb_tests/mmu/dmmu_driver.py) also supplies
the last-page bench with issue and walk helpers and the store-buffer bench
with its leaf type. Those benches can load the driver without collecting
the data-MMU tests or loading their memory-map reference.
`ptw_leaf_change` builds `cpu_top` with `PTW` and small L1/L2 caches and checks
Sv39 wrong-path page walks whose leaf PTE is overwritten by `sd` and
invalidated by a targeted `sfence.vma va, asid` before an architectural
reload. Each sub-run disables branch prediction and holds the bimodal direction
low while masking tagged predictor hits so the forward branch recovers at
execute even under random-start table initialization. It sweeps memory-controller and PTW response latency so old acceptance
and responses land before, on, and after invalidation across 4 KiB pages, 2 MiB
superpages, and page-crossing instruction fetches whose second page changes,
while plain branch recovery with no mapping change retains its clean fill.

Unit Tests H runs `cpu_top_misaligned_no_assist` and
`cpu_top_misaligned_assist` with hardware assistance disabled and enabled,
respectively. Each checks `mcause`, `mepc` and `mtval` for misaligned
`lw`, `sw`, `lr.w`, `sc.w` and `amoswap.w`. An unmapped physical address
raises an access fault in Bare mode and through a read-write Sv39 mapping.
An execute-only Sv39 mapping must raise a page fault first. The bench
also checks that no transaction reaches the unmapped address.

In both builds, `misaligned_atomics_after_lr` first reserves an aligned
word or doubleword in writable DDR or BRAM. A following `lr.aq`, `sc.rl`
or `amoswap.aqrl` straddles a 4 KiB boundary. The handler reports the
misaligned address, cause and faulting PC, the original LR result, the
unchanged destination and both doublewords around the boundary.

Run the standalone Sv39 physical address map checks with
`./scripts/frost.py run bash -ec 'cd tests && make clean && pytest -v test_pmap.py'`.
This wrapper and the manual `cpu-pmap` shard run `cpu_top_pmap_32`,
`cpu_top_pmap_55` and `cpu_top_pmap_56` with 1 GiB of DDR and generic
region decoding. The matrix checks
the highest implemented PPN bit on fetch, load and S1-cache DTLB refill, excess
bits on narrower maps, and the first reserved PTE bit. The 32-bit build also
maps a 2 MiB leaf and a 1 GiB leaf across the DDR base at `0x8010_0000`. It
checks cached service and unmapped-half faults across warm DTLB hits, Device 1
MMIO with the disabled bit-30 alias, permission-fault priority, and access-fault
refusal of NC/IO mappings overlapping DDR on both cold and follow-up walks.

#### CPU memory error responses

Run the [standalone AXI bench](../verif/cocotb_tests/integration/test_cpu_top_memory_errors.py)
with `./scripts/frost.py cocotb cpu_top_memory_errors --random-seed 1`.
Unit Tests F runs this target with `VECTOR=1` and `MISALIGNED_HW=1` added to
the `cpu_top_writethrough` configuration.
The AXI slave returns SLVERR for selected addresses. It leaves rejected
writes out of RAM. Cached accesses use 64-byte line fills for 32-byte sectors.

The following traces show cycles counted from the start of each reset.
The bench checks the events and data independently of the cycle numbers.
For an accepted Normal SC, the readback must use the entry allocated by
SC.D or updated by SC.W. At `0x30000` the only AXI reads are LR.D at cycle
50 or the priming LD and LR.W at cycles 45 and 80. A rejected write must
produce one port 2 clear one cycle after the SQ fault pulse. The test
checks that the trap follows the clear and the handler misses L0.

| Instruction and failing response | Observed trace | Expected result |
| --- | --- | --- |
| Normal SC.D at `0x30000` | B at 127, SQ fault at 130, L0 clear at 131, cause 7 at 133, no handler L0 hit, final read request at 165 | Read unchanged RAM value `0x1122334400000055` |
| SC.W on the primed dword | B at 155, SQ fault at 158, L0 clear at 159, cause 7 at 161, no handler L0 hit, final read request at 195 | Read the same unchanged dword |
| `vlseg2e32ff.v` at `0x80000038`, segment 1, field 0 | First two sector replies at 152 and 179, R at 219, retire at 232 | Retire with `vl=1`, both fields of segment 1 unchanged |
| Same load, segment 0, field 0 | R at 129, trap at 143 | Cause 5 at `0x80000038` with `vstart=0` |
| `vlseg2e32ff.v` at `0x80000034`, segment 1, field 1 | Field 0 reply at 211, R at 244, retire at 257 | Retire with `vl=1`, keeping field 0 of segment 1 |
| `vlseg2e32ff.v` at `0x8000003b`, segment 0, field 1 split across lines | Upper R at 189, trap at 204 | Cause 5 at `0x80000040` with `vstart=0`, keeping field 0 |
| `vluxei32.v` at `0x8000003c`, offsets 0 and 4 | R at 234, trap at 248 | Cause 5 at `0x80000040` with `vstart=1` |
| `vluxei32.v` at `0x8000003b`, element 1 split across lines | Upper R at 239, trap at 254 | Cause 5 at `0x80000040` with `vstart=1` |
| `vle32ff.v` at `0x8000003f`, element 0 split across lines | Upper R at 135, trap at 158 | Cause 5 at `0x80000040` with `vstart=0` |
| `vle32ff.v` at `0x8000003b`, element 1 split across lines | Upper R at 194, retire at 208 | Retire with `vl=1` |
| `vsoxseg2ei32.v` or `vsuxseg2ei32.v` at `0x80000ff4`, offsets 0, 8 and 16 | Field 1 of segment 1 fails, trap at 342 | Cause 7 at `0x80001000` with `vstart=1`, no segment 2 store |
| SD at `0x8000003c`, lower allocation R | Accept IDs 0 and 1 at 66 and 67. ID 0 fails at 101, fatal names `0x80000020` at 102. With ID 1 successful first, ID 0 fails at 181 and the same address latches at 182 | Stop with `o_fatal_addr=0x80000020` |
| Sv39 SD at `0x200ffc`, lower allocation R | ID 0 fails at 391 or 471. Fatal names `0x80000fe0` one cycle later in both orders | Stop with `o_fatal_addr=0x80000fe0` |

The vector load cases seed `v8` and `v9` before each load and read back both
registers and `vl` at retirement or in the trap handler. They also check the
VMU byte enables on failure. A failed field keeps its original bytes, even
on a split access, and earlier fields of the same segment stay written.
The bench repeats the `vle32ff.v`, `vlseg2e32ff.v` and `vluxei32.v` splits
with a word starting at `0x80000fff`. Successful loads retire with `vl=2`.
An error on the upper line traps with `mtval=0x80001000` and `vstart=0`
for both fault-only-first loads or `vstart=1` for the indexed load.
Both indexed stores preserve the completed first segment.
The split-store address is a `cpu_top` output. Software has no fatal-address
CSR. The bench checks successful transfers and the physical base of a
failed sector with Bare and Sv39 addressing. The cross-page Sv39 upper
failure names `0x80005000`, including when the lower write succeeds first.
When both writes fail, the first address stays latched through the second
error. Adjacent Sv39 split stores reuse both sector IDs after the first
store retires. The fatal address identifies the second store's failing
sector. The `ma_engine` bench checks physical sector bases against its
reference model and delivers late write errors after a local fatal error
and a hart stop.

#### Repeated program entry

A trap with `mtvec=0` can restart a program without a reset. The second
execution could print the expected UART marker even if the first failed.
The cocotb boot benches and the native runner check both retirement
slots for a second machine-mode (`csr_priv == 3`) execution of the
instruction at PC zero. This is the BRAM entry point and the start of
the low-memory jump stub for DDR. The commit PCs are virtual, so
filtering on machine mode allows translated supervisor code at virtual
address zero (for example `rv64si/icache-alias`). Whenever a trap or
privilege return changes `csr_priv`, the same rising edge sets
`flush_all` and masks both registered commit-valid signals.
`hw/sim/native/frost_native.vlt` exposes `cpu_ooo.csr_priv` for the
native runner. The check runs through verdict observation and starts
over on reset. It adds no instructions to the program. Native
checkpoints preserve the count even when taken during a capture with no
stop marker.

No ordinary program is exempt. The startup smoke tests have their own
harnesses and deliberately retire a jump to itself at zero. TestRIG
supplies instructions directly. The guard ignores all supervisor- and
user-mode retirements at virtual address zero. This includes genuine
restarts, such as a delegated trap to `stvec=0` with translation
disabled or an `mret` to `mepc=0` with MPP set to supervisor or user
mode. It also does not detect jumps into the middle of startup or a trap
before the first boot instruction retires.

#### Random power-up state

`FROST_RANDOM_START_SEED` enables random power-up state for SoC and unit
simulations. Its value is a seed string; each run prints that string and the
derived Verilator seed. Repeating the string reproduces the power-up draw
for the same compiled design. Because Verilator's seeded initialization depends
on the compiled variable set, `WAVES=1`, `FROST_HANG_PROBE`, `FROST_COVERAGE=1`,
`FROST_COVERAGE_TOGGLE`, and `FROST_FULL_VISIBILITY=1` change the draw; reproduce
a run with its exact model settings and `FROST_VERILATOR_THREADS`. The startup draw is independent
of DDR timing. To vary cocotb stimulus while keeping DDR fixed, set
`FROST_DDR_MODEL_SEED` explicitly when using `--seed-sweep`.

The `vec_perf_bench_v128`, `vec_perf_bench_v256`, `vec_perf_bench_v512` and
corresponding `vec_perf_bench_shapes_v*` entries, along with `vec_util_matrix`,
pin default initialization and fixed memory settings for comparable
cycle counts. These entries and both `bf16_legacy_vec_perf_bench_shapes_v*`
variants force `FROST_RVY=0` to match the recorded cycle counts, even if the
shell sets it to `1`. Their registry settings override the job's randomization.

The paired vector and FP shape validators also accept saved UART output
with `tests/vector_perf.py check-log` and `tests/vector_perf_shapes.py check-log`.
Supply the program output through its final `<<PASS>>` line. The final
line ending is optional. Both checks reject mixed or repeated verdicts,
trailing output, and any nonzero failure count in the firmware summary.

```bash
FROST_RANDOM_START_SEED=1 ./scripts/frost.py cocotb hello_world
FROST_RANDOM_START_SEED=1 FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb hello_world
```

Drive every top-level input in a unit bench, including idle inputs.
With random startup, an undriven input without a declared default can
take a seeded random value. The `start_clock_low` helper drives the clock
and reset with `Immediate` before the first HDL evaluation, then starts the
clock low. A resetless bench can hold its write and clear enables inactive
in the same way. Sample outputs after the first clock edge with reset asserted.

The mode uses `--x-initial unique`, `--x-assign unique`, `--x-initial-edge`,
and Verilator's seeded random reset. Initial edges let an asynchronous reset
that starts asserted trigger its consumers while their clock is stopped.
`FROST_RANDOM_START` selects unknown values for hardware
declaration initializers. Verilator turns those unknowns into random bits.
RAM wrappers, live-value tables, and the store queue forwarding array fill
each row with seeded random words, including every bit of wide entries.
Assertion-history initializers and program image loads execute normally,
including instruction predecode metadata. Arrays loaded by their parent
skip random fill as well as arrays with their own image file.
Instruction-image padding is zero in every packed copy, matching the
generated bank images. The benches establish idle programming clocks
before HDL initialization, then assert power-on reset after the
first HDL evaluation. This supplies an assertion edge to asynchronous reset
logic even when the input's arbitrary initial value was high. Both modes use
this pulse alongside the ordinary system-reset sequence. Warm resets leave
the transport handshake intact. Changing only the seed reuses the compiled
model; enabling or disabling the mode rebuilds it.

The shared bench holds power-on reset for eight SoC clock edges and at least
four CPU clock edges. Divided-clock generation continues while it waits for
a slow or delayed CPU clock. System reset stays asserted through that wait.
The FPGA wrapper's system and programming reset pipelines start asserted in
both modes. They supply reset at the `platform_top` boundary and are outside
the ASIC design. Random-start mode seeds the registers and memories inside
that boundary, including its reset pipelines.

The shared SoC bench loads program images after eighteen SoC clock edges,
while system reset is held. The memory controllers have completed cold reset
and programming writes have drained. Instruction programming enables must
be idle during the load. The load covers instruction words, predecode
metadata, data BRAM, data SRAM and behavioral DDR. Instruction banks use the
packing functions in `sw/common/generate_imem_predecode_init.py`, including
the scalar metadata copies and the SRAM tiles. The image load does not repeat
on warm reset.

The cocotb Makefile passes `--assert` to Verilator for every toplevel.
Only `frost` starts with runtime assertions disabled before the first HDL
evaluation (`+verilator+noassert`). The shared bench enables them after eighteen SoC
clock edges and the driven cold-reset pulse's four CPU edges. The CPU wait
also covers a slow or delayed CPU clock. A local reset register's random
initial value cannot enable the checks. Runtime `$error` diagnostics are
immediate assertion actions, so they obey the same simulator control.
Static parameter checks remain active from time zero. The control and the
diagnostic wrappers are absent from synthesis and formal verification.

Consistency checks that depend on reset state and functional cover points
also require their local reset history. Coherent cache, load-queue,
store-queue, decoded-bundle-queue, fetch-provider, hart boot-address, L0
and CPU memory-interface checks use local reset history for combinational and
clocked assertions. AXI response checks require both CPU and transport reset
histories. NIC engine, descriptor and DMA-front checks require both the
NIC reset and its AXI transport reset histories. The transport history reaches
the NIC checks through simulation-only ports. These ports are absent under
`FORMAL`. Simulation reset-history gates are constant true under `FORMAL`
and absent from synthesis. Parameter checks and stateless combinational
identities need no reset history. Load-queue storage and selection helpers
observe the queue reset through simulation-only ports. The checks are active
in ordinary and random-start simulations. Full-board simulation with power-on
reset tied inactive uses configuration initializers and does not arm the DTM ownership
assertions. Transport verification requires a power-on reset pulse.

Combinational consistency checks that compare independently evaluated logic
sample the settled inputs and outputs on each consuming clock's rising edge
in simulation. Their `FORMAL` branches retain the original `always_comb`
checks, including checks made while idle; no predicate, reset gate, or input
assumption is added. Helpers without a functional clock have a simulation-only
`i_clk` port connected to their caller's clock. That port and its connections
are absent under `SYNTHESIS` and `FORMAL`. The standalone branch-resolution and
EX-combination benches pulse it after each input update has settled.
Reference calculations shared with another clocked process remain
combinational. The frontend validity and fabric startup benches carry each
checked input state through a rising edge, including states before reset.

Immediate checks in `always_comb` can observe intermediate values from other
combinational processes. Coverage instrumentation exposed this in the grant
selector when nonzero-endpoint credit became available. In Verilator 5.054,
`assert final` still evaluated this case before settling, so it is not used
as a substitute for edge sampling. Formal continues to prove all five grant
identities for every input valuation at 2, 4, and 8 endpoints. See the
[combinational assertion audit](../docs/combinational_assertions.md) for the
reviewed locations and the checks that remain combinational.

The whole-SoC program bench holds clocks low through the initial HDL
evaluation. Production registers keep their seeded state until the driven
reset reaches them. Runtime assertions stay enabled across warm resets;
their local reset conditions apply during those resets. Unit benches start
with assertions enabled and drive reset at their module boundaries.
The system bench requires the reset request at startup and verifies after
cold reset that every NIC response checker has observed reset, including
the optional second NIC and the RVFI platform.
After the initial 1 ps settle, while clocks are low, the bench clears each
NIC front's simulation-only reset history. The cold-reset postcondition
therefore requires evidence from the driven reset, not an initial scheduling edge.

CI enables `FROST_STARTUP_SWEEP=1` for system models in the Cocotb,
physical-address and scalar TestRIG jobs. The Cocotb unit shards,
physical-address `Unit boundaries` shard, vector performance entries and
the separate scalar TestRIG WFI step turn it off. The default TestRIG
build supplies the sweep for the WFI shard. After a successful simulation
with the sweep enabled, the runner reuses the system model for short
startup checks. Programs sharing an executable, DDR timing and startup base
share its completed check. By default the planner divides an estimated
180-second job budget across configurations. It uses the effective build
settings, including the capped Verilator thread count, along with runtime
DDR timing and startup base. It fixes the seed count before the checks run.
An explicit startup override must be exactly `1` to include a build in
the allocation. The CI plan comparison uses each job's own environment
and clears an old scratch plan before evaluating that job.
SRAM and large-cache models use their own per-seed cost estimates.
Mixed jobs size the seed count from the cocotb builds. Native-only jobs
use the same geometry estimates for seed selection. The reported estimate
adds 0.25 seconds for each native start, including controls, per model,
seed base and set of runtime DDR plusargs. In mixed jobs the estimate
can exceed the seed allocation. The cumulative limit covers both backends.
Each cached-tier model runs three controls: two assertion cases that must
fail after reset with their original diagnostics and one that must complete
with arming deliberately withheld. Cocotb controls are reserved before
allocating seeds. Native controls are included in the reported estimate.
BRAM-tier models run no controls. The runner adds up the wall time of the sweeps
across a job's models, including time spent competing with other builds and
simulations. With neither an explicit seed count nor a timeout override, the
hard limit is 300 seconds per active worker, up to 1,200 seconds. All workers
share this limit.
`tests/ci_parallel.py` exports the active count in `FROST_PARALLEL_WORKERS`.
The 180-second estimate used to select seeds stays the same at every worker
count. Each process gets at most 120 seconds or the remaining job allowance,
whichever is smaller. A timeout fails the check and identifies the limit
that expired.

For a successful cocotb start, including the control with assertions withheld,
the fresh simulator report must show `startup_smoke` as the sole executed
case. A skipped or unrelated case cannot satisfy the check even if the log
contains a pass marker.

Each seed comes from `random.Random(f"{base}:startup:{index}")`, with a draw
from 1 through 2**31 - 1. The base is `FROST_RANDOM_START_SEED`, or
`frost-startup` when that variable is absent. CI preserves the job's base in
`FROST_STARTUP_SEED_BASE`, including for registry tests that pin their own
program seed. CI therefore rotates the seed sets with the seeds of its jobs,
and local runs repeat them. Logs print the base, index and
Verilator seed, and a failing run prints its exact command for the image.
`FROST_STARTUP_SEEDS=201` selects the full sweep in the same CI check.
An explicit count from 1 through 201 sets a 1,800-second estimate budget,
including controls. The serial cumulative limit defaults to 1,800 seconds
for these runs. `FROST_STARTUP_TIMEOUT_SEC` sets the serial limit. When a seed
count or timeout is set, the runner multiplies the serial limit by `1.00`,
`1.35`, `1.75`, or `2.10` for one through four workers and rounds up to a whole
second. Jobs with more than four workers use the four-worker multiplier.
`FROST_STARTUP_TIMEOUT_SEC=300` gives a four-worker job a 630-second shared
limit.
A selected set that cannot fit one seed and its controls, or the requested
full sweep, fails before starting its samples. Restrict the selected builds
or run one compiled model directly for a full sweep that exceeds the job allocation.

After building with `FROST_RANDOM_START_SEED` set, run the same check directly:

```bash
./scripts/frost.py run python3 tests/random_start_sweep.py \
    --test hello_world --count 201
```

Use the registry entry and environment that produced the model. `--seed N`
selects one explicit Verilator seed. The check writes self-loop images with consistent instruction metadata.
Each process drives idle external inputs, starts the CPU and NIC clocks,
applies reset, installs the loop entry, and runs 600 system cycles across the
SoC (`platform_top`), `FROST_RVFI_DII` (`u_rvfi_dii` with an empty injected
stream), and `FROST_RVFI_MEMORY` (`instruction_memory` with fetch metadata)
models. Ordinary seeds must leave core reset and retire the entry jump at PC 0
twice within that interval. In an RVY build 256 of these cycles clear the tags
of the on-chip memory before the first fetch. The empty DII stream must advance
through compressed NOPs at PCs 0 and 2. Seeds are runtime arguments. A pass also
requires assertion arming, a completion marker, and a fresh passing cocotb
report. Per-seed logs, XML reports, executable digest, failures and elapsed
time go to `tests/startup_sweep/` (override with `--output`). `--baseline`
measures a model with checks enabled from its first evaluation.

After the seeded starts, the cached-tier cocotb check deliberately violates the
NIC AXI single-beat response check and the NIC reset identity assertion in
separate processes, keeping `+verilator+noassert` so assertions arm only after
cold reset just like the seeded starts. Each control requires a matching
`+frost_startup_assertion_control=bridge` or
`+frost_startup_assertion_control=nic_reset` plusarg, the matching
`FROST_STARTUP_ASSERTION_CONTROL` environment value, and a bench write to
the simulation-only probe after assertion arming and reset. Ordinary starts
omit these controls. A passing process, a timeout, or a different diagnostic
fails the control. `--baseline` skips them.
The third process uses the bridge violation with the additional
`+frost_startup_withhold_assertions=1` plusarg and matching
`FROST_STARTUP_WITHHOLD_ASSERTIONS=1` environment value. The bench withholds
arming and reads back the disabled simulator switch after reset and after
the injected violation. This process must complete with a passing cocotb
report and no assertion diagnostic. Both directions run in the simulator;
the Python unit tests also use mocked outcomes to check failure classification.

Native startup smoke drives aligned TX and RX MAC clocks with both
clock-OK inputs high. For each cached-tier native configuration, it
clears the NIC DMA front's reset history after initial settling and
requires `reset_seen_q` before reset release. A trap during any of the 600
post-reset cycles fails the check, even if execution returns to PC zero.
The sweep runs the same two probes and the withheld bridge control with
the first seed. It checks the original RTL error after each armed
injection. The withheld run must finish all 600 cycles with assertions
disabled and retire the entry jump twice. Native summaries and control
transcripts go to `tests/startup_sweep/`.
Calibrated vector runs use `RANDOM_START=0` and skip startup sweeps.

TestRIG shard 3 requires a summary of both assertion failures and the
withheld-arming completion for its seed base and current fixture. Its final
CI step fails if any control is absent, even when no startup sample ran.
The summary is printed and included in the job summary. This requirement
uses the shard's compiled model and adds no build or CI job.

This is a two-state power-up test. It does not model metastability, reset
recovery or removal timing, SRAM analog behavior, or power-domain sequencing.
Sparse external-memory models return their defined default for absent keys.

#### Adding a target

Register a bench in `TEST_REGISTRY`:

```python
"new_feature": CocotbRunConfig(
    python_test_module="cocotb_tests.path.test_new_feature",
    hdl_toplevel_module="new_feature",
    description="New feature unit tests",
),
```

Assign a [registry owner](#cocotb-registry-ownership) for each spelling,
including entries with `include_in_pytest=False`. For a named CI test, set
`required_cases` to the complete list of passing XML names after filtering
and parameter expansion. Include its cold allowance in the job budget.

Check discovery with `./scripts/frost.py cocotb --list-tests`, then run
`./scripts/frost.py cocotb new_feature`. If a `frost`-toplevel bench reads or
drives an internal RTL signal, list it in `hw/sim/frost_cocotb_visibility.vlt`
and run `pytest tests/test_frost_signal_visibility.py`. Put rules used by
ordinary programs and shared helpers in the first block. The guarded
`FROST_RVY` block adds the signals used only by the tag controller and
capability device monitors. In each block, sort by module and variable
within the writable rules and then within the read-only rules.
A bench that forces
`FROST_FULL_VISIBILITY=1` in every registration needs no selective rules for its
own file; the same check still validates its RTL paths and imported helpers.
An RTL change that gives a package both functions and constants adds a
`public_flat_rd` rule for one of the constants.

#### Network block tests

These app-free targets drive production blocks at their ports.
Run `./scripts/frost.py cocotb <target>` from the repository root.
The data generators default to seed 20261219. Use `--random-seed` to
replay a different seed. To flip one observed bit before comparison,
set `FROST_BOUNDARY_NEGATIVE` to the control name. The TX block comparison
must fail when you run
`FROST_BOUNDARY_NEGATIVE=pcs_tx ./scripts/frost.py cocotb eth10g_pcs_tx`.

| Target | Control | Checks |
| --- | --- | --- |
| `eth10g_pcs_rx` | `pcs_rx` | Candidate slips and lock at 64 headers, the 16th invalid header in and across lock windows, two full BER windows, local faults, errors, termination lookahead and recovery |
| `eth10g_pcs_tx` | `pcs_tx` | Every Clause 49 table format, random data and illegal words through sink stalls. The serial scrambler advances once per accepted word |
| `nic_desc_fetch` | `desc_fetch` | Both descriptor layouts on a 36-bit port, late posting, two live cache slots, ring wrap, read error retry, invalidate and restart with a read outstanding |
| `nic_pause_rx` | `pause_rx` | Commit-time destinations, pause interval and event timing, interrupted delivery and exact FIFO words under stalls |
| `nic_pause_tx`, `nic_pause_tx_gmii` | `pause_tx` | Data admission, received intervals at 8 or 64 enabled ticks per quantum, a stalled request over refresh, station changes and one zero-quanta release |

The receive filter gets the destination decision from the MAC. The bench
generates the two tag bits at commit and can change the live address
before delivery. Short untagged prefixes exercise forwarding outside the
MAC's normal length guarantee. A reset interrupts a tagged transfer after
the interval but before the final beat. The wire observer has its own
framing and CRC checks in `nic_pause_rx_wire`.

Run `./scripts/frost.py formal --target nic_tx_beat_merge` for byte-stream
conservation and `./scripts/frost.py formal --target nic_reset_split_equiv`
for both reset controllers. Each command runs induction and reachability.
The [formal guide](../formal/README.md#peripherals) lists their assumptions.

The NIC targets include `nic_engine`, `nic_tx_segment`, `nic_rx_fifo_limit`, `nic_top_rx_fifo`,
`nic_pause_gmii`, `nic_pause_10g`, and `nic_pause_rx_wire`, alongside the engine and whole-NIC benches.
`nic_rx_engine` checks status write order through ring wrap. It checks buffer
byte lanes and preserved descriptor fields in both checksum layouts, including
the status address and mask on failed attempts and their retries. The RX and TX
rate checks verify six 1514-byte payloads and their completions at each memory
latency before computing bytes per cycle.
The RX bench interrupts both filtered frames and bad buffers with a MAC
abort or a stop. A stopped discard must be idle on the next edge.
During flush the test checks the outstanding write before idle.
A stream beyond the MAC frame limit checks that the standalone
engine saturates the reported length. `nic_irq` checks expiry and rearming
at the maximum delay with one clock per tick.
The short-buffer cases start 1, 7 or 31 bytes before a page end. Capacities
and lengths end one byte short, exactly there or one byte beyond. Zero is
a bad descriptor and must generate no data request. The bench stalls each
final data request and status for four cycles and rewrites each reusable slot
on visible DONE, before the successful status reply. It compares both lines
around the page boundary, the complete ring, completion flags and lengths
and the TX stream.
The other registered tests cover segmentation headers, FIFO capacity, pause crossings, independent
domain restarts, wire-side PAUSE validation during congestion, and cancellation under backpressure.
`nic_engine` checks PARAM lifetime, IPv4 segmentation metadata and TX completion
counters against the descriptor status, interrupts and outgoing stream. It restarts
open TX chains through TX_BASE and checks that a new frame transmits after a stalled
segmented-chain abort transfers or TX-domain READY loss cancels it. It also checks
external-MAC carrier and the PAUSE low watermark limit. On loss of RX
readiness it checks the aborted descriptor, IRQs and counters. It waits
for the FIFO limit to cross to the MAC with both short and extended
mailbox delays, reenables RX and verifies the next frame in the next slot.
`nic_dma_front` checks tagged requests in both directions during 4,096-cycle
streams. The port accepts requests every 3, 5, 7 or 11 cycles, or repeats a
31-cycle schedule of eight ready pulses three cycles apart followed by a
ten-cycle gap. An adversarial port favors the peer until a deadline of up
to 64 cycles, then accepts whatever is offered. The tests measure service
from the point when the waiting engine gains priority.
`nic_mac_cdc` stops either MAC clock with queued words, resets
the subsystem, and varies the first returning edge relative to clock-OK.
It checks fresh application, reset hold, READY, empty FIFOs, event totals
and one new tagged transfer each way. It also parks RX with a high
clock-OK pin, high FIFO demand and a received 0xffff interval, with and
without the core clock. It interrupts mailbox recovery at each command.
`nic_top_unrelated_clocks` checks carrier and interrupt changes with both
MAC clocks parked and the pins still high. Standalone `integration` and
`integration_sram_macros` check Remote Fault on the reconciled and decoded
wire streams after a silent stop during a long frame. They inject a fault
just after frame start, hold stalled input beats through recovery and check
both directions after a remote fault followed by a local fault.
The two MAC-level PAUSE benches measure the gap after a busy transmitter, the last start
after PAUSE reception and the spacing of refresh FCS ends under load. They use
enabled GMII bytes at all three speeds and enabled XGMII words with lane offsets.
The receive tests check the full interval after transmission, immediate
counting on idle, zero-quanta release during a frame and the start deadline
for buffered packets. With both banks held, local requests, refreshes and
releases must pass queued data even if a packet filled the last bank
during the interframe gap.
The refresh tests bound short-interval gaps and check the documented minimum
with two full banks and a jumbo staged. They use `pause_ready.vlt` to hold
MAC READY low for eight ticks. The benches also check TX replay with RX demand
held, live station writes during a stalled TX beat or queued RX frame, and
enable with new thresholds. `nic_top` compares counter 18 with promiscuous DMA
and writes PAUSE_HIGH_WATER and PAUSE_CTRL while RX_FIFO_LIMIT is crossing.
`nic_top_rx_fifo` also changes MAC_LO through AXI-Lite with PAUSE beat zero stalled.
Both MAC PAUSE benches require RX lock and TX link status. After part of a
jumbo frame is accepted they check TX ready drops on clock loss and both
domains recover before sending a fresh frame.
`nic_mac_gmii` checks signal loss mid-frame, including RX recovery with and
without a successor. Signal loss during transmission must allow the
active frame to finish and prevent the next start until recovery.
The two PAUSE benches also check threshold clamping and rejection of
short or corrupt control frames.
`nic_top` and `nic_top_unrelated_clocks` check the zeroed 10G diagnostic slots and
descriptor-starved MAC overflow. The unrelated-clock bench also checks LINK and
its interrupt across resets with the MAC clocks stopped and with only clock-OK low.
It checks that RX enable fails during a receive limit transfer and that
short buffers, zero capacity and failed writes set the right flags and
counters. The shared-clock builds check descriptor order across ring wraps,
overflow interrupts and damaged frames followed by a good frame.
`nic_top_gmii_diag` checks GMII and PHY event
counts at the same register offsets.
`nic_cmo_loopback`, `nic_sg_loopback` and `nic_rate` are
registered real programs in both memory tiers. See the
[NIC verification table](../hw/rtl/peripherals/nic/README.md#verification) for the target list.
`nic_bench` also runs in both tiers with `NIC_BENCH_QUICK`: eight-entry rings,
repeated producer wraparound, short and jumbo frames, and raw MAC loopback.
This mode checks descriptor replenishment and error reporting; its printed rates
are not performance measurements. CI selects it in the NIC stress shard.
`test_frost_net10g_driver.py` checks packaging and the descriptor ABI, and compiles selected
driver helpers against C fixtures for DMA teardown, reconfiguration, GSO fallback,
RX fragment sizes, copybreak boundaries and sync ordering. Its register model
replays READY loss on both ports and descriptor layouts, including steady carrier,
LINK changes, delayed RX configuration acknowledgement, silent recovery with
carrier down, and close during retry.
Kernel execution and page-pool reference counting need separate testing.

### Compliance and torture runners

The architecture, riscv-tests ISA and benchmark, and riscv-torture programs
do not use the NIC. These runners default to `FROST_NIC_MAC_CLOCKS=0` and
use the application bench's register-window guard. A simulator failure
fails the run even when a signature matches. `FROST_NIC_MAC_CLOCKS=1` runs
the same programs with the MAC clocks.

For each riscv-tests or riscv-torture case, the runner requires a zero
simulator exit, a fresh XML report showing that `test_real_program` ran
and passed, and one UART capture for the selected application. The bench
writes the capture to a private JSON file after its checks. Simulator logs
are diagnostic only. The guest must end with one `<<PASS>>` line. A
`<<FAIL>>` anywhere in the capture fails the case.

The ISA runners below share application and simulator build directories.
Run one at a time, with the default `--parallel 1`, and clean `tests/` before
each invocation:

```bash
./scripts/frost.py run make -C tests clean
./scripts/frost.py cocotb arch_compliance --all
```

The examples below leave out the clean step. Each runner's pytest entry
point is marked `slow`:

```bash
./scripts/frost.py run bash -c 'cd tests && make clean && exec pytest test_riscv_tests.py -v -m slow'
```

### `test_arch_compliance.py`

Runs the selected riscv-arch-test programs and two local companions. Most
signatures use a committed Spike reference under
`sw/apps/arch_test/references/`, which mirrors the suite's directory layout.
Eight DDR misalignment tests compare with Sail. Sv39, FLI.H and Zcmop use
independent X3 expectations in `sw/apps/arch_test/target_reference.py`.
At the end of a test, `RVMODEL_HALT` (`sw/apps/arch_test/model_test.h`)
prints `<<PASS>>` over the UART, and the bench then reads the signature from
the data copy of low BRAM. The `bram` and `icache` tiers keep the signature
there. The `ddr` tier keeps it in DDR, behind the write-back L1D and L2, so
`RVMODEL_HALT` first copies it to the top of low BRAM with ordinary loads and
stores. A fence before the marker waits until every store has reached the
BRAM. Each test runs once; the application jobs cover reset and rerun in the
BRAM tier. Both startup stubs initialize `a4`, which the pinned suite's
`RVTEST_INIT_GPRS` omits but its hints signatures record. This makes the
initial state match Spike without assuming GPRs clear on reset.
The extensions are I, M, A, F, D, C, B (including Zbc), K (Zbkb and Zbkx),
Zicond, Zifencei, privilege, D_Zcd, hints, CMO (`cbo.zero`), F_Zfa, D_Zfa, Zfh,
Zimop and Zcmop. Zcf exists only on RV32. Most tests come from the suite's
`rv64i_m` directory; F and D also run the RV64-compatible tests that the suite
keeps directly under `rv32i_m/F/src` and `rv32i_m/D/src`. Zfh runs 104 of its
RV64-compatible files from both directories. This covers every move, load,
store, sign injection, classification, conversion and square root file.
The other operations run the flat special-value and rounding sets. Every test runs with
XLEN=64 and FLEN=64. Three additional DDR selectors are described below.

`tests/architecture_manifest.json` lists sources relative to the pinned
`riscv-test-suite` and `isa` directories. A `local/` path is relative to
`sw/apps/arch_test`. The inventory covers ACT's RV64 tree, all RV64-declaring
programs under `rv32i_m`, the two local companions, and every riscv-tests
RV64 ISA source. It records 2,817 ACT paths in two profiles and 197 ISA
paths in three, including an explicit reason for every exclusion. The profile
names combine the memory tier with the M-mode ACT harness or the p/v ISA
environment. Expand the reviewed selections and exclusion reasons with
`python3 tests/suite_guard.py --inventory expected.jsonl`. A reviewed BRAM overflow
must reach the linker and report that specific skip. The CI jobs pass
`--outcomes architecture.jsonl` to compare the executed files with their
assigned profile and shard. The Coverage Report job checks the full union
with `python3 tests/suite_guard.py --reconcile architecture-outcomes` after
downloading the outcome artifacts into separate subdirectories. Missing,
extra and duplicate records, wrong tiers or references, unexpected skips
and absent body evidence fail the check. Each passing signature in these
ACT selections must differ from the initial data in its linked image.

Run the three DDR selections in the image with the following commands.
Each cocotb shortcut cleans the simulator build before starting the runner.

```bash
./scripts/frost.py cocotb arch_compliance --extensions b15 vm_sv39 --mem-config ddr --outcomes scalar.jsonl
./scripts/frost.py cocotb arch_compliance --extensions Zfa_H --mem-config ddr --outcomes half.jsonl
./scripts/frost.py run python3 sw/apps/arch_test/generate_references.py --extensions b15 --parallel 1
./scripts/frost.py run pytest tests/test_suite_guard.py tests/test_arch_compliance.py tests/test_riscv_tests.py -m "not slow"
```

* `b15` discovers 200 single and 532 double programs in nested directories.
  The DDR sample runs one entire file per operation and precision, including
  zero, subnormal and large operands. The pinned files all use dynamic RNE.
  A local companion adds signed zero, infinity, NaN, halfway, underflow and
  overflow cases for both precisions under all five rounding modes. Spike
  supplies the results and FCSR words. Reference paths retain the subdirectory.
* `vm_sv39` runs 34 of the 36 programs. The target header in
  `sw/apps/arch_test/sv39` maps code at its link address and uses the pinned
  PTE flags, levels, loads, stores, jumps and CSR sequences. M records every
  trap, including the return ECALLs. The checker verifies the cause, exact
  fault PC, trap value, return address and signature data for S and U tests
  of canonical addresses, invalid and non-leaf PTEs, reserved RWX, MPRV and
  MXR, plus S-mode SUM, TVM and satp access. It uses X3's nine ASID bits.
  The target logs the address and readback of each test PTE in the unused
  framework trap buffer. A missing mapping and a malformed leaf can cause
  the same trap, so the checker compares both the mapping and the trap log.
  Svade checks both A and D at each level. Other cases cover RSW and global
  mappings, U access to supervisor pages, misaligned superpages, leaf PTE
  bits 60 through 54 (under RVY with `mstatus.YRGE` clear, leaf bit 58 is
  `pte.y` and leaves ordinary access permissions unchanged while bits 54
  through 57 and 59 through 60 still fault; with `FROST_RVY=0`, all seven
  fault), PBMT with PBMTE clear, MPRV with SUM set and clear,
  Bare and both ends of the virtual address space. The NAPOT source assumes
  a core without Svnapot. Its encoding is valid on X3, so the target checks
  successful access to the first subpage of a 64 KiB mapping. The global
  tests leave mappings unchanged and allow a full flush. Only the two
  supervisor big-endian programs are excluded because the core fixes SBE
  to zero.
  Even files with zero `inst_` labels cost at least one unit when sharding.
* `Zfa_H` enables V at VLEN 256. It checks all 32 NaN-boxed FLI.H constants,
  flags, FS updates, VS Off, execution with a reserved rounding mode and
  illegal traps for FS Off and a reserved encoding.

```bash
./scripts/frost.py cocotb arch_compliance --extensions I M A
./scripts/frost.py cocotb arch_compliance --extensions Zcmop --mem-config bram
./scripts/frost.py cocotb arch_compliance --test rv64i_m/I/src/addw-01.S
./scripts/frost.py cocotb arch_compliance --test rv32i_m/F/src/fadd_b1-01.S
./scripts/frost.py cocotb arch_compliance --extensions I --mem-config icache
./scripts/frost.py cocotb arch_compliance --extensions F D --mem-config bram --shard 1/3
```

| Memory tier | Code | Data and signature |
|-------------|------|--------------------|
| `ddr` (default) | DDR | DDR |
| `bram` | BRAM | BRAM |
| `icache` (diagnostic) | DDR | BRAM |

The pytest entry point reads the tier from `FROST_ARCH_MEM_CONFIG`. Extension
runs leave out tests with more than 5,000 cases (`SIM_MAX_TEST_CASES`) unless
you pass `--no-sim-filter`. `--test` runs any one test. If a test in the
`bram` or `icache` tier reports SKIP for exceeding low BRAM (95 KiB of code,
1 KiB reserved for debug, and 160 KiB of data and stack), select
`--mem-config ddr` in a separate run. `--shard K/N` runs part K of N of each
selected extension, with the parts balanced by case count. A selected test
without a reviewed reference fails. Run
`sw/apps/arch_test/generate_references.py` in the frost image to generate
Spike references. The X3 oracles for Sv39 and FLI.H use linked instruction
addresses and independently specified results and trap streams.
The eight RV64 Zcmop files each copy the signature pointer to the register
under test before each of seven C.MOP instructions. The runner checks the
linked instruction encodings and compares all seven pointers with the address
of the first data slot in that executable, including the x1 alias case.
Both canaries and the alignment padding must match.

In the `ddr` tier the misaligned-access engine performs misaligned loads and
stores, which the pinned Spike cannot model, while low BRAM still traps them.
The eight privilege tests of the load and store address-misaligned trap
(`misalign-lh` through `misalign-sd`, `DDR_MISALIGNED_TESTS`) therefore use a
second reference in that tier, under `sw/apps/arch_test/references_ddr/`.
Sail RISC-V 0.17.1-frost-rvy produces those signatures using the TestRIG configuration
(`verif/testrig/sail_frost.json`) with misaligned loads and stores supported
in the DDR region (`generate_references.py --ddr-misaligned`; `--all` makes
both sets). The `bram` and `icache` tiers, whose data is in low BRAM, compare
them with the Spike references, which record the trap.

The vector crypto tests in `rv32i_m/Zvk` also declare RV64. The repository
carries 32 Spike signatures at VLEN 128. Five cover unsupported ShangMi
instructions and are excluded from selection and reference generation. The
27 selected tests exercise bit manipulation, carry-less multiply, AES,
SHA-2 and GHASH. Use
`--test rv32i_m/Zvk/src/<name>.S --mem-config ddr` on a core built with
`FROST_VERILATOR_EXTRA_ARGS='-GVECTOR=1 -GVLEN=128'`. The default scalar
matrix excludes this directory. Five upstream tests have no signature:
`vandn.vx`, `vrol.vx` and `vror.vx` overwrite their data pointer, and
`vsha2ch-e32` and `vsha2cl-e32` use reserved overlapping registers. The
suite skips cases whose AVL times SEW exceeds VLEN. That guard skips
all 17 cases in each of the three e64 SHA files at VLEN 128. Standalone
`--test` rejects those unchanged signatures. Each also has a destination
overlap reachable at VLEN 256. Use the separate
[vector profile checks](#vector-profile-checks) for SHA-512.

Enable `arch_zvk` in regular manual CI to run the counted DDR shards at
VLEN 128, 256 and 512. Those shards apply local operand corrections, use
width-matched Spike references and check retirements. The VLEN 128 SHA-512
fill controls require zero retirements and an unchanged signature.

Regular CI assigns 747 files to BRAM and 470 to DDR, including the
44 cases in the b15, Sv39 and FLI.H DDR samples. Ordinary stores
cannot reach the separate instruction BRAM, so CI runs Zifencei in DDR.
The runner reports Zifencei as SKIP in BRAM so `--all --mem-config bram`
passes. Three BRAM jobs share F and D through `--shard K/3`. They attempt
all 322 files within the case limit. Of those, 308 fit and the 14 in
`FD_BRAM_OVERFLOW` may skip on linker overflow. Any other F/D BRAM overflow
fails CI. Seven I files also overflow BRAM (the six conditional branches
and JAL). Their DDR runs must pass. The I B C BRAM group collects line
and branch coverage and cover points. The `icache` tier runs locally.

Enable `arch_ddr` on a regular manual CI run to check the twelve files
above the case limit (`FD_LONG`) and all fourteen BRAM overflows in DDR.
Together the BRAM and optional DDR shards cover all 334 supported F/D
files. Each of the three existing DDR jobs adds one `FD_DDR_SHARDS`
selection, for 496 DDR files in total including the 44 DDR samples. The shards
have four long files each and are balanced by measured wall time.
Every named file must pass against its complete committed Spike signature.
A SKIP fails the shard.
Run the same selection locally with

```bash
set -e
for shard in 1/3 2/3 3/3; do
    ./scripts/frost.py run make -C tests clean
    ./scripts/frost.py cocotb arch_compliance --mem-config ddr --fd-ddr-shard "$shard"
done
```

Regular CI allows 1,200 seconds per simulation. The optional step uses
`FROST_ARCH_SIM_TIMEOUT_SEC=3600`, a 10,000,000-cycle watchdog and a
195-minute step limit within a 315-minute job. Enabling both `arch_ddr`
and `arch_zvk` gives each DDR job 360 minutes. The dependency job checks
the extensions, shards and source assignments against the pinned suite.
Fast Python checks the manual selection and rejects missing and duplicate
paths, skipped or mislabeled results and invalid signatures in
`test_ci_result_guards.py`. An extension group fails if a requested,
supported extension runs no tests.

In many of the pinned F and D sources, most `NAN_BOXED` data constants run
the intended hex value together with its own decimal digits, less the first:
`0x7f7fffff` appears as `0x7f7fffff139095039`. The assembler would truncate
each one with a warning, so those cases would load other operands than their
comments name. `sw/apps/arch_test/repair_constants.py` restores the intended
values. The FROST build and `generate_references.py` both compile the
repaired copy, so the committed references come from it too.

The pinned `NAN_BOXED(value,16,FLEN)` emits a halfword and a doubleword
before padding. That takes 16 bytes at FLEN 64, while the next load is
only eight bytes away. Both builds box the half in a 32-bit word first
and use the macro's 32-bit path for the rest. This keeps the upstream
data offsets and gives each half the required 48 upper ones. Independent
checks of the committed FCLASS.H, FCVT.D.H, FCVT.S.H and FCVT.W.H results
catch a shared input error even when both simulators agree.

### `test_riscv_tests.py`

Runs the self-checking riscv-tests ISA suites and benchmarks, which print
`<<PASS>>` or `<<FAIL>>` over the UART. `--list` prints the suites and
benchmarks, `--all` runs every ISA suite, and `--all-benchmarks` every
benchmark. `--list` and `--all` follow the selected tier and environment.

DDR p also selects `rv64ssvnapot/napot` outside the shared CI suite lists.
Use `--test rv64ssvnapot/napot --mem-config ddr --env p` or
`--suites rv64ssvnapot --mem-config ddr --env p`. The
[adapter](../sw/apps/riscv_tests/napot_ddr.S) includes the pinned source,
rejects its optional store-fault exit, requires 42 at offset `0x1010`
and zero at `0x8010`, then tries a reserved N encoding. Only that last
store may fault. Its cause, PC, VA and unchanged data are checked.
The adapter also requires fresh passing cocotb XML and the completed
guest's UART verdict. When it runs alongside a CI suite, `--outcomes`
records the shared CI selections and the adapter reports its signature
separately.

The ISA runner captures TESTNUM at the final pass ECALL and checks the
number on the terminal line of the guest UART. Each floating-point test
must reach its expected final case. The paged environment
fails an illegal FSSR instead of treating missing FP as success. In the M-mode
`scall` test the ECALL at `do_scall` reaches the upstream cause and EPC checks
before the separate result ECALL. The `rv64uzfh` suite covers Zfh. Run it
physically or under the Sv39 pager with

```bash
./scripts/frost.py cocotb riscv_tests --suites rv64uzfh --mem-config ddr --env p
./scripts/frost.py cocotb riscv_tests --suites rv64uzfh --mem-config ddr --env v
```

Each simulation has a wall-clock limit that includes the model build: two
hours for an ISA test, one hour for a benchmark and 220 minutes for `mm`. The
CI benchmark jobs allow 88 minutes for the small benchmarks and 240
minutes for `mm`, including setup time.

The physical test environment copies initialized data when its load and run
addresses differ. DDR images already place data at its run address and skip
that copy; BRAM images retain the ROM-to-RAM copy.

```bash
./scripts/frost.py run python3 tests/test_riscv_tests.py --suites rv64ui rv64um
./scripts/frost.py run python3 tests/test_riscv_tests.py --test rv64ui/add
./scripts/frost.py run python3 tests/test_riscv_tests.py --all --mem-config ddr
./scripts/frost.py run python3 tests/test_riscv_tests.py --suites rv64ui --mem-config ddr --env v
```

`--mem-config bram` is the default. `--env p` runs the physical variants, with
no kernel and each test in the mode its RVTEST macro selects (user mode for
`rv64u*`). `--env v` runs the user-level suites under the demand-paged Sv39
supervisor in `sw/apps/riscv_tests/env_v/`. The virtual environment needs DDR,
and it sets page-table A and D bits from page faults (Svade).

`ISA_SKIP_TESTS` leaves out `breakpoint`, which needs debug triggers, and
`pmpaddr`, which needs PMP. In BRAM, `ISA_SKIP_TESTS_BRAM` also leaves out
`fence_i`, `icache-alias`, and `dirty`, which need DDR for instruction storage
or page tables. It leaves out `ma_data` because low BRAM raises the
address-misaligned exception. In DDR, `ma_data` runs in both environments.
Under `--env v` its accesses cross demand-paged Sv39 pages.

The DDR physical suite includes `rv64si/dirty`. The image links at the
pinned test's `DRAM_BASE` of `0x80000000`. The harness requires the store
faults with SUM clear, with D clear, and with the malformed superpage. The
pinned handler sets D in software, executes `SFENCE.VMA`, and retries the
second store before testing the malformed superpage. To run it individually,
use `--test rv64si/dirty --mem-config ddr --env p`.

The weekly vector workflow runs `vec_order_test_v128` and `vec_order_test_v512`
in separate BRAM jobs. Regular CI runs `vec_order_test_v256`.

The `vec_order_test_v128`, `vec_order_test_v256`, and `vec_order_test_v512`
programs check vector stores before instruction fetch, page walks, and the
SoC DMA START register. Their observer tracks retired vector memory through
line replies, VRF writes and owner release. It checks quiet, fence stall,
sync and retirement each cycle, and counts overlapping vector/DMA requests
on shared and separate lines and balanced completions.
It distinguishes each pairing of vector loads/stores with DMA reads/writes.
DMA writes racing vector loads must return a complete old or new sector image;
the observer requires concurrent requests to a shared sector for this case.
The reverse race flushes the DMA source sectors, starts DMA, then issues the
vector store without an intervening fence and checks complete old or new DMA
sector images. START precedes the store because scalar NC/IO accesses wait for
older vector memory owners; placing START afterward would serialize the race.
The observer requires shared-sector overlap for both race directions.
It checks each sector against client intervals and home admission order.
A separate race requires the vector and DMA writers to overlap on a shared
sector with different patterns. After both writers drain, a vector readback
checks the last writer's bytes for every sector.

After readback, each boot runs masked and unmasked ordered indexed and
reverse-stride loads and stores with one or two fields in BRAM and cached
DDR. Each operation faults halfway through on a missing Sv39 leaf. The
program checks the prefix, changes the data, maps the page and retries
the same instruction at the saved `vstart`. It compares both registers
and memory against a scalar model. The observer checks each active field
request and reply, including repeated indices, against a separate sequence.
It checks each store's bytes and strobes even when a later lane overwrites it.
It requires the preceding reply before another field issues, matching the
implementation of these forms.
The BRAM operands use two pages at `0x28000`, beyond the linker limit for
BSS and well below the stack pointer in this program. The DDR operands
use the pages at `0x83450000`, separate from the page tables and DMA buffers.

`test_vec_element_order.py` tests the observer with bad field sequences
and runs the guest checks on Spike with corrupted trap state, register
values and memory. It also forces a retry from zero and an empty retry
to check that the program notices repeated and skipped elements.
The VLEN 256 memory and ordering programs run in the Vector programs, memory and strides CI shard.
`FROST_VEC_ORDER_CHECK_WAITS=0` disables only the observer's wait assertions
for negative tests. The program still checks the three fence results, the
DMA races and the translated operations.

The `vec_vmu_v*` benches time the first request from an idle unit. They
expect two cycles after acceptance for a retired 16- or 32-byte contiguous
load with a nonempty mask that starts at element zero, begins at a 16-byte
boundary and stays within a sector. A short tail, restart, sector crossing
or page crossing still takes four cycles in the directed cases. The byte
model also checks the reply.

The `vec_vmu_v*` and `vec_head_mmu_v*` unit benches check sector byte masks,
response reordering, backpressure, stalled VRF read grants, optional mask-read
suppression, fatal errors on retired and partial spans, two-page translation,
split element responses in both orders across sectors, lines and pages,
cached field faults and partial-fault descriptors, including an enabled suffix whose first element straddles the faulting page.
The VMU bench also cancels on the same edge that an upper request gains
ready and a lower error returns. Only the lower request may be accepted.
The cancelled operation must drain without a write, error or VMT release.
For strided, indexed and segment runs, they check descriptor order (one per
checked sector, individual cached element or segment field), one VRF read
per index register needed through the first fault (including masked gaps
and nonzero `vstart`),
precise faults with the faulting element's `vstart` and failing-part address, pointer
masking and the VS-dirty report. `FROST_VEC_STRIDE_SPAN=1` turns some of the
strided runs into spans, as described below.
At VLEN 128, 256 and 512 the head bench checks the two physical frame
numbers and their conflict ranges for a word load crossing at byte 4088.
The head issues one walk at a time. The integrated
`test_reversed_page_replies` in `vec_unit_memorder_v*` uses the same mapping
and holds the cached data replies until all sectors from both pages have
issued. It returns them in reverse order and checks IDs, register bytes,
write enables and the release of the tracking entry.

The head tests also remap a page during its physical attribute check,
verify both frames and the retry order of a split access, and switch
between cached and uncached ports within one segment. They check the
fault address when a misaligned word reaches an uncached alias and the
trimmed length when a fault-only-first load restarts at a nonzero element.

`test_indexed_segments_after_index_reload` uses a masked indexed load to
replace elements of its last index register. The bench supplies the loaded
indices to a two-field indexed store without resetting the head. The store
uses the two retained translations, crosses each edge of a Normal or IO
uncached page and checks field order, grants, strobes and data. With the
cached tier disabled, the test checks the first BRAM writeback and the
faulting DDR load's address and restart index. Run this variant alone.

```bash
FROST_VERILATOR_EXTRA_ARGS=-GCACHED_TIER_EN=0 ./scripts/frost.py cocotb vec_head_mmu_v128 --testcase test_indexed_segments_after_index_reload
```

`test_unit_stride_pm_span_and_straddle`, `test_ff_trim_with_pointer_masking`,
`test_uncached_fallback_with_pointer_masking` and `test_pm_tagged_irq_resume`
repeat the unit-stride, fault-only-first, uncached and interrupt-resume forms with
tagged bases in U mode under `pm_mode` 2 (PMLEN 7, tag `0x5A`) and 3 (PMLEN 16,
tag `0xBEEF`). Sv39 low and upper-half pages sign-extend bit `63 - PMLEN` and
Bare zero-extends it. The tests check the walked page numbers, descriptor and VMT
range frames, and `xtval` of a first-page, second-page and non-canonical fault,
including PMLEN 7 bits 56:48. They also check the trim point and `vstart` of a
fault-only-first load, the masked and translated uncached beat addresses with
their mid-run faults, and a mid-run interrupt that resumes from the same tagged
base and `vstart`.

`test_fault_only_first_runs` checks eight-field e16,mf4 segments with a
page fault or a cached read error on field seven. The first active segment
traps at index zero and trims `vl` at a later index even if all earlier
segments were masked off or before `vstart`. An empty mask skips the walk.
For synchronous traps, the cached strided, indexed, segment and fault-only-first
cases distinguish page faults (causes 13 and 15) from late data access faults
(causes 5 and 7) and check both the fault address and the restart index.

`test_line_stride_read_routing` checks a load from four consecutive 64-byte
lines. Only cached DDR produces VMU descriptors that can train the L2.
BRAM, device and Svpbmt NC/IO reads issue exact-width uncached beats.
`test_uncached_all_forms_and_widths` and `test_uncached_faults_svpbmt_and_irq`
cover unit-stride, whole-register, mask, strided, indexed and mixed
cached/uncached segment beats across widths. They require `i_unc_port_ready`
in the cycle before every beat and check alignment, PMA, Svpbmt NC/IO and
bus-error faults with exact `xtval` and `vstart`, fault-only-first trimming,
the pending head-fault flag (`o_vmem_head_fault`) and mid-run interrupt
boundaries (`vstart == last_beat_elem + 1`).
For a misaligned segment crossing between cached DDR and BRAM in either
direction, the alignment trap names the segment base. With a second-page
NC DDR alias, the access fault names the page boundary.
`test_segment_device_replay` checks that a fault in translation, permission
or alignment on a later field prevents all transfers for that segment. It
also models a device that fails the second field after accepting the first.
Reissuing the store at the reported `vstart` repeats a FIFO write, and
continuing after a fault-only-first trim repeats a FIFO read.
With `vill` set, the bench checks the last whole-register element and verifies
that no walk or transfer occurs at or beyond the effective length.
`test_mask_and_whole_store_restart` restarts `vsm.v` and `vs2r.v` after
an unmapped prefix. It checks the two remaining bytes, the byte index and
address on a store error, and an empty restart at the effective length.
`test_checked_stride_to_svpbmt_io` follows a masked stride-eight load
from the last cached sector of one page to a Svpbmt IO page. It stalls the
uncached grant and checks the two active IO words' addresses, widths, register
bytes and order through a single completion and retirement.
Every uncached beat's NC/IO bit (`o_unc_req_pbmt`) must match the leaf of its own
page. `test_segment_beats_follow_their_page_type` checks it on segment loads and
stores whose fields cross between low BRAM pages of different PBMT types.
`test_walk_fault_cause_and_latency` checks page/access fault priority,
load/store causes, `xtval`, `vstart`, and a single decision edge after a
registered walker response on either page, including straddling elements and
partial execution. It covers walker-rejected leaves, permissions, PPN range,
and non-PMA PBMT faults alongside successful U/S, SUM, MXR, and D controls.
`test_run_interrupt_boundaries` takes an interrupt in `HM_RUN_TRIM` after
the first two elements of a fault-only-first load complete. The interrupted
load leaves `vl=4` and reports `vstart=2` without a synchronous fault.
Restarting at element 2 retires with `vl=2`.
The `vec_vmu_v*` bench holds the first response until nine later sectors
have issued across two contexts. It checks ID reuse and every register
byte as the remaining slots cycle through writeback.
Another case returns two lower IDs before ID 7 so that ID 7 has to compete
for writeback even when an earlier reply starts alignment on arrival.
For a single short load, the bench checks the memory wait indication on
the response edge and the first VRF write two cycles after the later of
reply and destination release.
It also runs random programs of loads and stores on shared
registers and sectors through both contexts, holding each command for random
cycles and answering requests after random delays in random order. Every
accepted sector must match its command's next address, direction, byte enables
and enabled store data. The final comparison covers all registers and the
complete sparse memory map, including guards at partial sectors and page
boundaries. Serial commands must run alone. The bench requires two live
commands at once, a store that releases its source registers while waiting
for acknowledgements, and a later command that starts beside a posted store. Copies whose
store windows line up with or straddle their load's, with a register split
between two load sectors, must have a store sector read a register while the
load sector of the register's other bytes is still outstanding, and still
match in-order execution. Copies through `v0` at page offsets that are not
multiples of 32 start their first sector windows below `v0`'s first byte, so
the window test compares negative bases; they must forward and match too.
The directed VMU programs model the head's clipped prefix or disabled suffix
and resume at element one. At EEW 8 the span can cross a boundary between
elements. At EEW 16, 32 and 64 each interior byte split is exercised.
The two loads use distinct destinations and the same active bytes. A peer
changes those bytes after sampling each older read, delaying the older
reply by at least 80 cycles. A store to those sectors and a subsequent
reload must wait for conflicting traffic. The VMU receives translated
descriptors here. Fault detection itself is checked in the head benches.
The head-control bench additionally cancels unpublished preparation across
span, walk and holding phases on head/configuration/privilege/interrupt/flush
changes. It delays obsolete replies across cancellation, checks store drain
before translation and holds prepared faults and uncached/partial fallbacks
until the older backend drains, while an admitted fault-free cached span arms
beside it. Repeated ordinary spans exercise retained decode, configuration
changes and cancellation. Changing the base and vector registers checks that
the warm path reads the new operands and registers the new addresses. With
the grant and admission credit ready, a cold single-page Bare span has three
cycles to register its addresses and eight through retirement.
A repeated span has two and seven cycles respectively, measured from its
first operand wait.
The off-head bench checks consecutive scalar-result handoffs under grant
backpressure and partial flush. The composed unit bench checks that an admitted store retires
while the load before it is still in flight and launches on the first idle
cycle.
Both the VMU and memory-order program benches predict the sector set and
active bytes of every command from the instruction stream. They check
stalled offers, ID ownership, posted-store conflicts and completion of the
correct VMT generation after its replies and load writebacks.
The `vec_unit_memorder_v*` benches run retired programs of vector loads,
stores and arithmetic on shared registers through the production unit, with
stalled requests and responses returned after random delays in random order,
and compare every stored byte with an in-order reference. They check the
PMU load and store pulses against the two-edge handshake history, the
priority between stall reasons and the packed dot subset. At LMUL 8,
loads with immediate replies target the last two source registers of a
packed add with carry and a sign extension. The stores after each load
must preserve the arithmetic result computed from the older operands.
The ordinary and tile drivers also retire a single `vmv.v.x` into an
idle unit. The pre-edge idle indication does not include the commit on
that edge. Both drivers wait for the broadcast to drain and check the
value with `vmv.x.s`.
In both drivers a table release on the last edge of a program must
remain available to the next program. The tests check all four vector
memory table entries after drain.
The benches require independent multiply-adds to issue while a load is in
flight, loads to start while older arithmetic on other registers runs, two
independent loads to be in the memory unit at once, arithmetic to overwrite
a store's source registers once the store has captured them, and a copy
loop's load to start beside the previous strip's posted store, with a load
of a just-stored sector and two stores to one sector in the same program. A
separate result range preserves the loaded version. Mixed streams include
strided and fault-only-first loads. The scalar operand port returns the
requested register on the following cycle, and a directed line-client test
exercises the earliest response edge. Integer streams check continuous issue
through independent multiply-adds and reductions, repeated accumulator
reads, one-beat returns, mask and seed dependencies and a flush while
retired writes drain. Crypto programs compare issue and write cycles for two
operand sets, exercising independent and dependent streams, all three vector
source ports, a scalar key inside an earlier destination, memory and integer
dependencies, and flush during writeback. A carry-less multiply stream
checks that an empty body at zero length or at `vstart == vl` leaves no
dependency while a real producer enforces the ten-cycle separation. An older
load feeding a multiply retains its base across a younger branch redirect
but reads it again on a configuration change.

A delayed-response test fills both memory contexts and queues a third load.
A register-disjoint add issues while that load is still waiting. Stores check
the independent result and the sum from a second add that reads the load.
Masked `vredsum`, `vwredsum`, `vfredosum` and `viota.m` also run in the
random streams. Directed pairs retire before a full flush. A younger load
targets the seed, mask or last source register, or a store captures the
result. The bench requires a blocked memory launch across the flush and
checks each written element once, saved registers and memory.
An FP divide case holds both memory contexts live across a flush, checks CSR
pending through the flag pulse, and verifies both the posted store's captured
bytes and the subsequent FP result. A delayed-response case fills both
execution contexts and both retired descriptor entries, flushes younger work,
and checks that both queued stores retain their ownership and loaded source
bytes through completion. A fatal case fails a waiting load's response on the
edge another load is accepted, and checks that the unit stops with the failed
sector's address and never requests the dropped load's sector.
Checked fault-only-first and stride-two loads traverse the descriptor queue
and feed arithmetic and stores; the memory-order test checks exact sector
request counts at four offsets. Cancellation covers descriptor handoff,
queued requests, pending responses and the first write. A retired span after
cancellation waits for the checked response to drain, including an error on
that discarded response, then publishes every expected byte and one VMT
release. In a separate case a checked stride-eight load reuses the cancelled
load's ROB tag and VMT index while the old response is pending. The bench
returns the old error, then checks the new data, one completion and one VMT
release at retirement. The VMU and head benches cover sector mapping, masks,
restart, odd-word gathers, permission boundaries and uncached fallbacks at
every VLEN.

The build option `FROST_VEC_STRIDE_SPAN` runs an unmasked stride-8 word load
inside one page as [one span](../hw/rtl/cpu_and_mem/cpu/vector/README.md#stride-8-word-loads-as-spans).
The default is one, and the runner accepts only an explicit zero or one. CI
runs the default. These selectors cover the option at VLEN 128, 256 and 512:

* `vec_head_mmu_stride_span_v*` and `vec_vmu_stride_span_v*` set the module
  parameter and run every test of the two unit benches. `test_stride_span`
  compares descriptors, ranges and faults of loads at every word of a sector,
  of one element to a whole register group and at the end of a page. Masks,
  other strides, stores, a nonzero `vstart`, a halfword base, a second page and
  a device page must keep the element run. `test_stride_spans` compares memory
  and registers with in-order execution, with other loads and stores in flight.
* `vec_unit_memorder_v*` and the programs take the build option. For example,
  run `FROST_VEC_STRIDE_SPAN=1 ./scripts/frost.py cocotb vec_stride_test_v256`.

The benches expect a span or a run according to the build. The cancellation
cases of `vec_unit_memorder_v*` and the run cases of `vec_head_controls_v*`
need a checked run, so with the option on their stride-8 loads cross a page or
restart at element 1. `vec_head_controls_v*` takes the option as
`FROST_VERILATOR_EXTRA_ARGS=-GSTRIDE_SPAN=1`, the parameter of its top module.
The option also makes `stride2_i32_n64` faster than its scalar pair at VLEN
512, so `known_slower.json` no longer lists that pair.

`cpu_top_vec_ff_irq` runs the interrupt and debug cases above and a
masked `vle32ff.v` at VLEN 256. The second
cached DDR sector receives an AXI read error with a machine timer interrupt
pending under the shield. The test checks that the trim retires first, the
handler reads the successor PC, `vl=10` and `vstart=0`, and all 16 destination
words retain the expected values, including the entire failed sector.
Job D runs this bench with a 326-second allowance and a 6.5 GB reservation.
A clean local toggle coverage run of the masked load with four compile jobs took 646.75 seconds
and peaked at 8.34 GB. Job E runs `nic_pause_gmii`, G runs
`coherence_home_progress_full` and B runs `vec_integer_exec_v256`.

`./scripts/frost.py cocotb cpu_top_operand_timing` runs a
[straight-line program](../verif/cocotb_tests/integration/test_operand_timing.py)
on the same VLEN 256 model. The program covers the implemented Zkt and Zvkt
forms, both Zicond operations, AES, SHA-2 and GHASH. The test disassembles
the binary and matches scalar issue by ROB tag and retirement PC. It
compares the actual operations after compressed expansion and counts
the instruction words at each vector execution path. The [input
checks](test_operand_forms.py) separately validate the form selectors
against the scalar and auxiliary vector proof assumptions. Four inputs run under
each of two AXI schedules. The test checks both integer issue slots, multiply,
memory and FP issue, result-bus grants, vector dispatch, register-file reads
and writes, vector performance events, retired PCs and all five AXI
channels on every clock through WFI and bus drain. It compares vector
read ownership on every clock and checks active row addresses. AXI
payloads are compared while valid, including stalls. Only the verified
input word is removed from the comparison. This finite VLEN 256
regression is not a whole-core constant-time proof; it complements the
[unbounded component proofs](../formal/operand_independence.md).

`cpu_top_debug_vector` checks Debug Mode against the vector unit through
`cpu_top` at VLEN 256. The bench plays the debug module: it holds `haltreq`
until the hart parks, runs program-buffer words with GO and resumes through
the `DRET` word, and every halt compares the retirement stream and `dpc` with
the program order. `halt_and_step_during_vmem_head_shield` asserts `haltreq`
inside the head shield of a two-page `vle32.v` (up for four to six cycles,
whatever the DDR latency) and of a strided `vlse32.v`, whose element run keeps
the shield up for 89 cycles with 40-cycle DDR reads. Debug Mode must never
start with the shield up, `vstart` and the first loaded element must match, and
`v8` to `v15` must be bit-exact after `DRET`. The same program is then
single-stepped through the load, `vadd.vv` and `vse32.v`.
`halt_during_fp_and_vxsat_drain` halts after `vfdiv.vv` (inexact and
divide-by-zero lanes) and `vsadd.vv` retire, in the cycle of their `fflags` and
`vxsat` pulses and after them. `fcsr`, `fflags` and `vxsat` read from the
program buffer must show the flags of the retired operations and the resumed
program must read the same values. `halt_during_active_ov_state_q` halts in
`OV_CHK`, `OV_CAP_MV` and `OV_OUT` for `vmv.x.s` and in `OV_CHK`, `OV_RD0`,
`OV_ST1`, `OV_ST2`, `OV_REDUCE` and `OV_OUT` for the masked `vcpop.m`. The unit
must go idle with no late completion, `x5` and `x6` must keep their old values
or the final result, and each result is stored once.
`progbuf_vector_exec_and_csr_rw` reads `vl`, `vtype` and `vlenb`, round-trips
`vstart`, `vxsat`, `vxrm` and `vcsr`, checks that only writes move `mstatus.VS`
from Initial to Dirty, and runs `vsetvli`, `vadd.vv` and `vmv.x.s` from the
program buffer before restoring `vtype`, `vl`, `vstart` and `x5` for the resume.
`ndmreset_with_live_vmu_line_client_misses` resets the CPU (the AXI side stays
live) while six sectors of a `vle64.v` wait for DDR, delivers the old replies
during and after the reset, and checks that the new boot sees the new memory
content at the same and at new addresses with no slot, reply or vector unit
left busy.
A clean standard container build and run with four compile jobs took
213 seconds (62 seconds of simulation) and 210 seconds with
`FROST_RANDOM_START=1`, and peaked at 9.16 GB. Job I runs this bench with a
469-second allowance.

`vec_debug_partial` runs in the Vector programs,
memory and strides CI shard in both BRAM and DDR tiers. It checks that partial unit-stride and
strided vector loads in Debug Mode write the completed elements before a page
fault re-parks the hart and leave `mstatus.VS` Dirty.

String correctness runs in regular CI as `vec_string_<part>_v128`,
`vec_string_<part>_v256` and `vec_string_<part>_v512`. These entries build
`sw/apps/vec_string_sweep`, whose assembly shim and header include the shared
`sw/apps/vec_string` routines without copying their implementation. The
[string partition table](fixtures/vector_string_shards.json) selects a routine,
length range and, for the dense prefix comparisons, source and direction.
Each entry runs with one simulator thread and prints its section cycles,
check count, case count and case signature.
Case-local input seeds make a case identical in the combined reference sweep
and in an independently built piece. `test_string_shards_preserve_every_case`
runs both forms on Spike and requires an exact partition without duplicates.

Full-buffer equality checks compare aligned scalar words followed by any
remaining bytes. The combined Spike run flips each byte in turn at all three
buffer lengths and checks the boundary of each region. These checks run
outside the measured sections and leave their case and check counts intact.

The `VT_QUICK` grid covers all seven memset values, every memmove displacement
at lengths 63, 64 and 65, and every prefix length, alignment, early match and
mismatch through 80. Ordinary buffers stay in BRAM; page-crossing and page-end
buffers stay in cached memory. Setup initializes every source byte and
destination guard that its checks read.

The CLI-only dot-product sweeps retain the original watchdog limits. The
planning runs used ten times the largest matched-ISA instruction count at
VLEN 128/256/512, rounded up to ten million cycles. Those counts predate
the full-width integer inputs, independent strip checks and fused half
reference.

| Program | Original maximum reference instruction count | Cycle ceiling |
|---|---:|---:|
| vec_dot_int | 8,604,058 | 90,000,000 |
| vec_dot_fp | 5,229,393 | 60,000,000 |

These are planning ceilings; string correctness limits use measured RTL
cycles, and the paired performance program uses separate measured limits
for each vector length.

String cycle ceilings retain the established measurements. New or revised
ceilings reserve 2.2 times the largest observed complete-program count across
the three widths, rounded up to 10,000 cycles.
Each execution allowance uses 2.2 times the largest observed program build
and complete execution across the three widths, rounded up to 30 seconds.
The observations include any simulator model build triggered by the run.
The `build-sim-models` job builds one model per width once, and each string
job downloads and restores them. Each CI job reserves 600 seconds for setup,
which covers that download.

<!-- vector-string-ci-table -->

| Coverage family | Pieces per width | Largest cycle ceiling | Largest allowance (s) |
|---|---:|---:|---:|
| memcpy | 2 | 2,490,000 | 1440 |
| Aligned copies | 1 | 510,000 | 330 |
| memmove | 7 | 2,040,000 | 1710 |
| memset | 1 | 1,780,000 | 1020 |
| memcmp | 2 | 2,180,000 | 1410 |
| strlen, strchr, strcpy | 2 | 2,580,000 | 1890 |
| Page-end strings | 1 | 360,000 | 210 |
| Scalar-prefix boundaries | 421 | 6,930,000 | 1890 |
| Page-crossing destinations | 2 | 2,060,000 | 1380 |
| Callable entries and dispatch | 7 | 4,390,000 | 840 |

The 15 BRAM jobs run all 446 pieces at VLEN 128, 256 and 512, for 1,338
cases with coverage collection disabled. Each job runs four workers. The
planner takes pieces in decreasing order of allowance and puts all three
widths in the first job that fits. It applies the 1.15 contention factor
to each case and caps the four-worker bound at 9,300 seconds. Including
setup, each plan fits within 10,000 seconds.

Each job shares one startup and DDR seed base across its cases. The startup
sweep runs 18 samples plus assertion controls for each of the three models.

| CI job | Pieces | Parallel execution plan (s) | Setup seconds | Timeout (min) |
|---|---:|---:|---:|---:|
| Vector strings 001 | 6 | 9,289 | 600 | 300 |
| Vector strings 002 | 9 | 9,289 | 600 | 300 |
| Vector strings 003 | 11 | 9,289 | 600 | 300 |
| Vector strings 004 | 14 | 9,289 | 600 | 300 |
| Vector strings 005 | 17 | 9,289 | 600 | 300 |
| Vector strings 006 | 20 | 9,289 | 600 | 300 |
| Vector strings 007 | 23 | 9,289 | 600 | 300 |
| Vector strings 008 | 26 | 9,289 | 600 | 300 |
| Vector strings 009 | 30 | 9,289 | 600 | 300 |
| Vector strings 010 | 34 | 9,289 | 600 | 300 |
| Vector strings 011 | 37 | 9,289 | 600 | 300 |
| Vector strings 012 | 41 | 9,211 | 600 | 300 |
| Vector strings 013 | 48 | 9,289 | 600 | 300 |
| Vector strings 014 | 60 | 9,289 | 600 | 300 |
| Vector strings 015 | 70 | 8,564 | 600 | 300 |

<!-- /vector-string-ci-table -->

The `vec_page_reuse` bench compares all four entries and both page results
with a cycle model. It checks simultaneous replacement and lookup, held
copies, same-page refills, separate load and store rights, and clear
priority over fills. The head bench sends successive translated loads
and stores without reset. It checks that a hit can skip the older-store
walk guard while a miss waits, a change of context cannot recover an old
frame, and faults and first-fault trims clear the table. Only positive
cached translations enter. The tests distinguish 4 KiB, 2 MiB and 1 GiB
leaves, uncached BRAM and Svpbmt NC and IO. Each index width is covered.
A split element's fifth fill evicts its second page on the lookup edge.
A split store also evicts a page retained by a previous load. A writable
page can use the saved frame. A read-only page faults at element two,
then the store resumes through an IO mapping with two masked BRAM writes.
Each launch must use pages answered since the last invalidation, with their
own frames. Further cases give each 4 KiB page of a 2 MiB leaf its own
frame, fault on a noncanonical first or second page whose 27-bit page number
is in the table, and invalidate in a page-0 check holding a hit, in each walk
wait, after page 0 took a hit and before the arm.

The `vec_vmt` bench retires in order and checks all six distinct completion
pairs on a retirement edge with and without a simultaneous flush. It checks
pre-edge allocation, generation wrap, random lifecycle traffic and a one-edge
reset with a retired entry and pending flushes. The composed formal proof uses the production two-producer
completion merger; its dropped-completion mutation must produce a safety
counterexample.

The vector performance goal is a strict win over scalar for every kernel at
every supported VLEN. `vec_perf_bench_v128`, `vec_perf_bench_v256` and
`vec_perf_bench_v512` compare 81 `PAIR` workloads and 79 alternative methods with compiler-generated
`-O2` scalar code, including word-copy library baselines. See the
[benchmark guide](../sw/apps/vec_perf_bench/README.md) for inputs, numerical
contracts and measurement boundaries. The program prints vector/scalar ratios;
the real-program bench checks exact cycle counts after successful completion.
Equality is not a win, and rounded ratios never decide the gate.

`memcpy_m8_word_256` exercises the fixed-size aligned copy in `vec_string`.
Its vector side issues a 128-byte e64/m8 load and store before copying the
tail with scalar words. The scalar side uses a 64-bit word loop.
The timed fence includes completion of both kinds of stores. This row
sums the best samples at eight matched entry offsets per side. The strict
comparison of those totals is equivalent to comparing unrounded means.

The nine additional memcpy, memmove and memset probes at 16/32/64 bytes
report measured results without a performance requirement. The three original
early-exit workloads and all 24 admitted short-string workloads remain strict.
The measured memory probes cannot appear in the exception list or replace
an admitted workload. An unlisted ordinary loss
or tie fails; a listed loss that beats scalar fails until removed.
The refreshed schema-3 baseline started at 96 pairs (36/31/29 at VLEN
128/256/512) out of 231 total across 77 workloads, using warmed
measurements so predictor and cache state come from the measured kernel itself.
The six remaining exceptions cover `memcpy_m1_word_256` and
`popcount_u64_n64` at VLEN 128, 256 and 512.
Wider dot products, reuse of centered values in layer normalization
and overlapping scalar work with vector operations remove 15 exceptions.
The original scalar callbacks and the thresholds for a win are unchanged.

One fewer cycle per dependent FP64 addition recovers
`dot_f64_ord_n64` at VLEN 256. Starting
alignment on an arriving load reply recovers `gemv_f32_8x64` at VLEN 128. A shorter path
for writing element zero from a scalar recovers `dot_f64_fma_n64` at
VLEN 256. Starting short aligned loads in the allocation stage recovers `dot_f32_ord_n64` and `dot_f32_fma_n64`
at VLEN 128 and `dot_i32_vwmacc_n64` at VLEN 256. Enabling early retired
loads, single-span stride-8 word loads and faster VMU context turnaround
by default recovers 14 pairs from the prior count of 48 (18/17/13).
Continuous integer multiply and reduction
feed recovers `dot_i32_wrap_n64` and `dot_i32_vmacc_n64` at VLEN 128
and 256. Whole-register bursts recover
`layernorm_f32_n64` at VLEN 512. Reusing ordinary decode across aligned
operands and overlapping admission recovers `dot_i8_n64` at VLEN 128 and
`dot_f32_ord_n64` at VLEN 512. The 512-bit `saxpy_f32_n64` remains faster
than scalar. Checked cached-sector runs remove the
255-byte strlen, strcpy and strchr miss/last exceptions at every VLEN. The
earlier single-warmup schema-2 counts are superseded while preserving full
workload coverage. The
[known-slower list](../sw/apps/vec_perf_bench/known_slower.json) only shrinks
against that baseline. No new workload may
establish an ordinary exception. The separate added exception file is forbidden.
The four grouped strict methods have no exceptions. `VARIANT` rows remain
separately visible and require complete coverage, valid ratios and correct
results; five wrapping alternatives also retain strict performance checks.
The other 74 remain exploratory and cannot replace strict rows.

`test_vector_perf.py` checks the ledger against `FROST_VEC_PERF_BASE` (the
PR base or push predecessor in CI, `origin/main` locally), retaining
historical measurements and workload coverage within a schema epoch. Missing
history fails instead of skipping this check.
Negative controls cover the closed set of measured memory probes,
ordinary ties, recoveries, rounded ratios, missing/duplicate rows, wrong widths,
incorrect results, missing manifests, reassigned classes and re-added exceptions.
The layout test also rejects a scalar argument, a false instruction boundary
and a duplicate address when relocating a vector callback.
The disassembly check requires vector transfers for m1 copy and popcount
and rejects scalar data loads and stores in either callback.

The companion `vec_perf_bench_shapes_v128`, `_v256` and `_v512` entries test
the two retained FP software methods (`gemm_f32_8x8x8_tile4` and
`softmax_poly6_f32_n64_group16`), which also serve as the `vec_perf_bench`
vector implementations via `.vstr_early.fp`, using the same scalar source and
measurement wrapper. GEMM tiles four rows (`m2` at VLEN128, `m1` at
VLEN256/512); softmax hoists Horner constants over 16 logical elements
(`m4`/`m2`/`m1`). Their own CI shards each run once without coverage on the
BRAM matrix axis, forcing cached DDR. The companion checks arbitrary FP inputs,
all five rounding modes and tails as well as the paired n64 results: GEMM is
bit-exact against scalar, and softmax retains the existing
`1e-5 * (1 + abs(reference))` tolerance. `vector_perf_shapes.py` applies the
existing paired gate with no exceptions for companion rows. See the
[FP shape notes](../sw/apps/vec_perf_bench/SHAPES.md) for method descriptions,
numerical checks, image identity and CI allowances.

All three original-program widths run in Vector programs, scalar comparisons.
This shard selects the BRAM matrix axis once, forces cached DDR and skips the duplicate
DDR-axis run. The entries pin DDR latency/jitter/reorder
to 80/0/0 with compatibility timing and fixed phases, use cocotb seed 1 and
default zero register initialization to match
the archived samples, disable startup sweeps, and carry 2.2x measured cycle
limits (`_VECTOR_PERF_CYCLE_LIMITS`). Because each width shares its 4-thread,
default-initialization, coverage-off Verilator configuration with the
corresponding `vec_perf_bench_shapes_v*` shard, `build-sim-models` builds (or
restores from cache) all three models once and both `Vector programs, scalar
comparisons` and the shapes shards download them instead of building locally.
The ordinary shard plan reserves 7,526 seconds (1,980, 2,346 and 2,700 seconds
plus 500 seconds of job overhead), within the 8,000-second planning allowance
for a four-hour job, and is omitted from the optional toggle-coverage matrix.
Those per-width allowances keep at least 2.2 times fresh-build local container
runs (which included simulator builds); refresh them from hosted measurements
once available. CSV capture is optional and disabled by default.
The utilization matrix shares the VLEN 256 model and uses its own single-worker
job with coverage disabled, a 6,600,000-cycle limit and one boot.
The [measurement guide](../sw/apps/vec_util_matrix/README.md) describes the
three passes, result checks, slot weights and 80% threshold. The cocotb
checker rejects incomplete output and recomputes the grades from the counters.

The FP companion entries use a twelve-million-cycle ceiling for their numerical
checks and separate per-width jobs, as recorded in the FP shape notes.

The `vec_hold_rows` and `vec_hold_rows_direct` unit benches use the load and
store queue address interfaces, respectively. Their reference model rolls
back the ROB tag on a flush, keeps retired vector memory entries live until
completion, and frees flushed table entries on the cleanup edge. Both benches
require an overlapping surviving scalar entry that stays unheld during
cleanup, a scalar allocation on the cleanup edge, and reuse of a cleaned
table index on the following edge.

The `vec_page_reuse_test_v128`, `vec_page_reuse_test_v256`, and
`vec_page_reuse_test_v512` programs run translated strided, indexed and
segment loads and stores whose element runs reuse earlier page
translations, under MPRV with MPP = S, and check every loaded element and
stored byte through scalar accesses: one, two and three pages, a page per
element, every index width, a third element whose first page replaces the
entry its second page reads, a 2 MiB leaf, an invalid PTE made valid by a
store without a fence and retried from `vstart`, a store after write
permission is removed (which faults and writes nothing), elements
alternating with an Svpbmt NC page in low BRAM, and an element straddling
into the noncanonical `0x40_0000_0000` after one at `0xffff_ffc0_0000_0010`
with the same 27-bit page number. They then print the cycles of five
back-to-back warm same-page instructions of each form, translated and bare.
The observer checks each walk. In a translated group, the first instruction
walks once per page and the next four reuse those frames. The bare group
must issue no walk.
At VLEN 256, the program also runs S-mode fault-only-first, strided, indexed,
whole-register and mask loads at the low Sv39 canonical boundary. The checks
cover `vl` trimming, data loaded before a fault, and `mepc`, `mcause`, `mtval`
and `vstart` in the M-mode handler. `vec_mem_test_v256` checks Bare `x0` stride,
zero extension of narrow indices, and the fault address and alignment of a
four-field segment at the end of low BRAM. The `vec_mem_test` variants check
masked aligned 16 B and 32 B loads at each element width, including 16 B loads
from the upper half of a sector. Empty, full, sparse and last-element
masks check loaded, inactive and tail elements against scalar values.

The `vec_stride_test_v128`, `vec_stride_test_v256`, and `vec_stride_test_v512`
programs check strided vector loads and stores: every element width and EMUL
with positive, negative, zero, misaligned and page-sized strides across sector,
line and page boundaries; masks, `vstart` and tail elements; faults on an
element in low BRAM and Sv39 page faults part-way through, on a straddling
element and with a negative stride, with `vstart`, `mtval`, the elements
performed before the fault and resumption at `vstart`; scalar loads, stores,
an AMO and LR/SC on element addresses on both sides; pointer masking under
MPRV with MPP = U in Bare and Sv39; illegal forms; and timer interrupts during
long element runs. Zero stride uses both `rs2=x0` and a nonzero register
containing zero. The head MMU bench checks each active element descriptor,
including the accesses required in the latter case. A last section loads
32-bit elements eight bytes apart without a mask, from several offsets in a
sector and at every LMUL, up to and past the end of a page, between older and
younger stores to the same words, from low BRAM, and under Sv39 with page
faults and a tagged pointer. It passes with either value of
`FROST_VEC_STRIDE_SPAN`.

The `vec_index_test_v128`, `vec_index_test_v256`, and `vec_index_test_v512`
programs check indexed vector loads and stores, ordered and unordered: data
SEW 8 to 64 with every index width whose EMUL is legal, with reversed,
scattered, page-crossing and repeated offsets; masks and `vstart`; the register
overlaps between the destination and the index group that the specification
permits and the ones it reserves; faults on an element in low BRAM and an Sv39
page fault part-way through, with resumption; scalar ordering on element
addresses; pointer masking; illegal forms; timer interrupts during long
gathers; and a gather whose destination is its own index group under timer
interrupts, verifying mid-run interruption at an element boundary with
`vstart` set and resumption without re-reading overwritten indices.
Every offset pattern runs in both orders. The last active writer must win
for indexed-ordered stores. FROST also guarantees this for indexed-unordered
and strided stores.

The `vec_segment_test_v128`, `vec_segment_test_v256`, and
`vec_segment_test_v512` programs check segment loads and stores with
unit-stride, strided and indexed addressing: NF 2 to 8 at every EEW, fields of
one and of several registers, field order, segments across page boundaries,
masks and `vstart`; Sv39 faults on a straddling segment and on a strided
segment store part-way through, before any field of the faulting segment, with
resumption; and the reserved field-group layouts. Each instruction runs from a
small code buffer built at run time, so one routine covers every encoding.

The `vec_ff_test_v128`, `vec_ff_test_v256`, and `vec_ff_test_v512` programs
check fault-only-first loads against an Sv39 page that is mapped followed by one
that is not: a fault on element k > 0 sets `vl` to k without a trap and loads
elements 0 to k - 1, at every element width and for segment forms; a fault on
element 0 traps and keeps `vl`; with `vstart` = k nothing is loaded and `vl`
becomes k; a masked-off element on the unmapped page keeps `vl`; and `csrr vl`,
a tail-undisturbed `vadd.vi`, `vsetvli x0, x0` and `vcpop.m` placed right behind
a trimming load all see the trimmed `vl`. The runner supplies the expected
`VEC_VLEN` for the register and element counts. Checks cover all of v8 through
v15, including prestart and disabled elements, and trims immediately before,
at and after each e8,m8 register boundary. Exact trimming and preservation
from the faulting segment onward are FROST policies.

The `vec_vstart_irq_test_v128`, `vec_vstart_irq_test_v256`, and
`vec_vstart_irq_test_v512` programs take machine and delegated supervisor timer
interrupts during strided, indexed and segment loads and stores, plus
fault-only-first loads. The supervisor cases cover a strided load and
store, an indexed load, a two-field segment store and a fault-only-first
load. The handlers verify `mepc`/`sepc`, `0 < vstart < vl`,
`mstatus.VS` Dirty, latency below half the uninterrupted run, completion of elements below
`vstart`, poisoning of prestart locations so resumption cannot rewrite them,
fault-only-first trimming after resumption, and agreement with synchronous page
faults on the same instruction. The interrupt program measures an empty
instruction (`vl = 0`) to separate trampoline and timer-arming work from the
vector body, recording completion before the return from S-mode. Short
single-interrupt bodies arm at half of the measured vector body instead of a
quarter. Multi-interrupt cases also measure the empty (`vl = 0`) M-mode
trap-exit path from `mtimecmp` re-arming through `mret` and add that overhead
to each re-armed interval so short bodies advance `vstart` between consecutive
deliveries.
`vec_debug_partial` also asserts JTAG `haltreq`
mid-run on strided, indexed and segment loads and stores, as well as
fault-only-first loads. It checks `dpc`, `dcsr.cause`, `vstart`,
`mstatus.VS`, prestart preservation and completion after `dret`. It
single-steps over multi-element strided loads and stores to verify the
whole instruction completes before halting. At each
halt the test samples the prestart elements at index 0 and at `vstart` - 1: one
element when `vstart` is 1 (both indices are 0) and two otherwise. It poisons
each sampled element with the complement of the value it carries: the source
bytes for a load, the destination bytes for a store. A resumed run that moves
a sampled element again cannot reproduce the expected byte at any halt point.
The fault-only-first cases initialize only the elements below their fault and
compare a sentinel in the page above the mapped frame after each
initialization. The `DEBUG_HALT` log line reports each case's uninterrupted
run, halt latency and their margin. An e32 m2 FP add crosses a register
boundary on its ninth and last active element. The step checks the next PC,
the invalid flag from that element, a preserved divide-by-zero flag and all
16 destination words, including seven tails. Another single-step case steps
a partial S-mode vector load across `mret` with enabled `SSIP` pending
(`stepie=0`), repairs the second page and poisons the completed prefix,
verifies restart with preserved `vstart`, and checks post-step `SSIP`
delivery.

The `vec_uncached_test_v128`, `vec_uncached_test_v256`, and
`vec_uncached_test_v512` programs exercise unit-stride, mask, whole-register,
strided, indexed and segment transfers and fault-only-first loads. Targets
include low BRAM, side-effecting MMIO devices (`FIFO0`, `FIFO1`, `MTIME`)
and Svpbmt NC/IO pages. Low-BRAM indexed cases use 16-bit indices for
ordinary loads and stores and 32-bit indices for segments. A mixed gather
uses 64-bit indices across DDR, BRAM and both FIFOs. The programs check
element order, zero duplicate or speculative device pops, program order with scalar
MMIO, low-BRAM L0 coherence and LR/SC invalidation, alignment/PMA/permission
faults with `vstart`, mixed cached/uncached crossings, and mid-run timer
interrupts during uncached runs. The `vec_uncached_grant_test_v128`,
`vec_uncached_grant_test_v256`, and `vec_uncached_grant_test_v512` programs
place buffered scalar low-BRAM stores immediately before uncached vector loads
and stores across forms and widths (so the registered uncached-port grant must
wait for in-flight buffered writes) and place scalar misaligned cached-DDR
accesses directly behind retiring vector memory operations.

### `test_riscv_vector_tests.py`

The chipsalliance riscv-vector-tests generator writes assembly at VLEN 128,
256 or 512. The suite's patched Spike records expected values, and its merger
writes those checks into the program. By default the finished program runs on
Spike. The frost image supplies the pinned tools in `/opt/riscv-vector-tests`.
[Upstream suite](https://github.com/chipsalliance/riscv-vector-tests)

`--rtl` selects the extensions in the core's vector ISA that the pinned
generator supports (`V`, `Zvfhmin`, `Zvfh`, `Zvbb`, `Zvbc`, `Zvkg`, `Zvkned`,
`Zvknha`, `Zvfbfmin` and `Zvfbfwma`). The generator omits `Zvknhb`. Each vector
length has 3,036 generated files across 669 instruction forms. The classes
are `float` (1,262), `integer` (1,043), `load-store` (487), `mask-permute-reduce`
(163), `bitmanip` (63) and `crypto` (18). Spike also runs the SM3 and SM4
configurations outside the RTL selection.

The BF16 set has three splits for each conversion, ten for scalar-vector
widening multiply-accumulate and three for vector-vector widening
multiply-accumulate. Each of these 19 programs must include an unmasked
operation with nonzero AVL. The runner checks every e16 target instruction,
the store of its destination and the number of comparisons against Spike,
including fractional groups.

The generator masks every case in the final splits of each conversion
and the scalar-vector operation. At VLEN 128 both requested lanes are
disabled in all 120 cases across these three splits. The runner retains
these checks for undisturbed data and repeats the first case of each
split without masking before generating the Spike comparisons. To replay
the set, use
`./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --rtl --simulator native --pattern bf16 --vlen 256`.
The generator checks whole-register results. The directed
[`vec_bf16_test`](../sw/apps/vec_bf16_test) also checks floating-point flags.
The local `vec_bf16_test_rolling_v256` run enables the 30 checks from
`formal/bf16_retire.sv` on the running processor. A reproducible stream
of eight masked and unmasked widening MAC pairs overlaps source replacement
with loads and saves both versions of each destination with stores.
It checks the stored elements, untouched tails and the whole register
file. This simulation complements the six-cycle startup search.

The narrowing and widening floating-point conversions each include the raw
operands from both V and Zvfhmin. Each extra conversion starts at RNE with cleared flags and a distinct byte pattern
throughout the destination. The program checks both registers for widening
and checks `fflags` explicitly. Quiet NaNs and exact widening raise no flags.
Tiny inexact narrowing raises UF and NX.

The generator starts a separate process for each instruction form. Each
form starts its own TestFloat operand sequence, so selecting a form alone
produces the same data as selecting it in a full run. The measured BF16
one-per-form programs and the corresponding complete BF16 splits must
have identical memory images at the same VLEN.

Each test compares whole registers against Spike. A legal choice such as the
tail bits of a mask result or the granted `vl` for an AVL between VLMAX and
twice VLMAX can affect these comparisons. The generated memory tests include
fault-only-first instructions. Directed tests also exercise faults, `vstart`,
and register overlap.

The unordered floating-point sums, `vfredusum.vs` and `vfwredusum.vs`, may
add the seed and active elements along any binary tree and round each node in a
format with range and precision at least as great as the destination format.
Arbitrary operands can have several legal results.
Spike adds in element order and FROST adds in a tree. Before Spike records the
results, [`rvv_sum_operands.py`](rvv_sum_operands.py) replaces operands for
`vl > 0` with ones that give one result and flag set across reduction trees.
The cases exercise exact sums, tiny and half-ulp addends, overflow, infinities,
NaNs, signed zeros and subnormals. Widening range-end sums with active elements
raise NX. They also raise OF when rounding toward infinity of the seed's sign.
Inactive and tail slots hold signaling NaNs, including both source groups at
`vl = 0`. Every sum checks `fflags`.
`pytest tests/test_riscv_vector_tests.py -k sum_` enumerates small trees and
samples larger trees, including both folds, at destination precision. It also
checks the operand constraints for higher precision and the flag checks on Spike.

```bash
# Run one class in full on the native RTL simulator.
./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
    --rtl --simulator native --vlen 128 --class bitmanip --rtl-jobs 2

# Run one split of each instruction form using the default cocotb backend.
./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
    --rtl --vlen 256 --one-per-form --results-jsonl results-256.jsonl

# Run shard 3 of 20 at VLEN 512.
./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
    --rtl --simulator native --vlen 512 --shard 3/20 --results-jsonl shard-3.jsonl
```

`--pattern` matches the dotted instruction name, for example
`--pattern '^vadd\.vv$'`. `--list` prints the selected names. Selection applies
the class and pattern first. `--one-per-form` picks a numbered split using
the form's checksum and the vector length. The split order follows the
generator's register-group sweep. `--shard K/N` assigns the most expensive
remaining split to the shard with the least assigned work. The default estimate
counts setup lines and the register words checked by Spike. To use measured
cycles, give each shard the same `--cycle-profile previous.jsonl`. Passing
records at the requested VLEN supply exact weights and calibrate estimates
for the other splits.

Main CI and the complete campaign use `--shard-profile` with measured
program wall times in milliseconds. Each selection has its own profile. See
[Generated vector programs in CI](#generated-vector-programs-in-ci).

Each result records the SHA-256 of the exact profile bytes (empty input for
estimates alone) and the SHA-256 of the complete selection before sharding.
The latter hashes the compact JSON array of VLEN and sorted test names.
Merge the files from one VLEN and simulator with the following command.
It verifies both identities, rejects repeated names and checks that the union
contains the entire selection. A complete merge retains failed tests and
exits nonzero if any failed.

```bash
./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
    --merge-results part-*.jsonl --results-jsonl complete.jsonl
```

The standalone DDR memory bench also uses `FROST_DDR_MODEL_SEED` for address order and data.

Both RTL backends build a core at the selected VLEN, use cached DDR and arm
RTL assertions after reset. The simulated DDR defaults to 8 MiB with an
80-cycle base delay. `--ddr-bytes` (or `DDR_MODEL_BYTES`) sizes both the
model and the linker region, including zero-initialized data and heap.
Use a positive multiple of the DDR line size (64 bytes by default). The
dense array accepts non-power-of-two capacities and fails simulation on a
strobed write beyond its end.
`--jobs` controls reference generation and parallel image builds. Each
`--rtl-jobs` worker runs one program in its own process. `--workdir DIR`
keeps the images, per-test logs and simulator build. Use a separate directory
for each concurrent invocation.

Cocotb counts cycles through the verdict marker and monitors another 10,000 CPU
cycles for a late failure or additional output beyond the line ending.

A prep job can build the portable native executable once per VLEN. Transfer
both the executable and its adjacent `.json` file to each shard, preserve its
execute permission, and use the same RTL revision and model settings.

```bash
./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
    --rtl --simulator native --vlen 256 --build-sim models/v256/frost-native
./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
    --rtl --simulator native --vlen 256 --prebuilt-sim models/v256/frost-native \
    --rtl-jobs 2 --one-per-form --shard 1/8 --results-jsonl part-1.jsonl
```

`--sim-threads` selects threads per native model at build time (default 1).
The prebuilt check verifies the executable's SHA-256, model settings, Verilator
version and working source tree against the build manifest. The tree SHA-256
covers relative paths and file contents under `hw`, including uncommitted
edits. It skips Markdown and the native Makefile's generated
`hw/sim/native/sim_build` directory. The RTL file list under `hw/rtl` is supplemented by
`hw/sim/ddr_line_monitor.sv` for DDR request checks. The manifest also lists
individual hashes for the native Makefile, `main.cpp`,
`coremark_report.h`, `frost_native.vlt`, the DPI glue in
`hw/sim/sim_assertions.cpp`, the DDR monitor and `hw/sim/fix_verilator_mtask_ids.py`. Build and
consume artifacts in the pinned frost image.
`FROST_DDR_MODEL_SEED` selects repeatable latency, jitter and reordering
at launch in both backends. The native RVV build can serve different seeds.
An explicit `DDR_MODEL_LATENCY` also sets the compiled default, so it must
match between build and use. Only cocotb uses the additional channel phases,
stalls and response scheduling. Native simulations use synchronous clocks
and a cold reset.

Native counts through the marker and observes 32 more cycles within the
limit to catch an immediate failure. A pass requires a fresh binary CPU
UART capture containing exactly `<<PASS>>` and the guest's newline, one
successful marker summary with positive progress and armed assertions, and a
clean exit. See the [native runner](../hw/sim/native/README.md) for the hello
and CoreMark comparisons.

`--results-jsonl` writes one line per completed test. Each line identifies
the name, class, VLEN, simulator, SHA-256 of the three memory files,
verdict, program cycles, process wall seconds and observed assertion state.
The hash covers `sw.mem`, `sw64.mem` and `sw_ddr.mem` in that order, with
each file preceded by its byte length as an eight-byte big-endian integer.
The cycle count starts at reset release and includes the final UART marker.
Fields unavailable on a build or simulator failure are null. A failed or
empty run exits nonzero.

Generated programs must print the pass marker after their last check.

#### Generated vector programs in CI

A main push covers all 2,007 one-per-form programs, 669 at each VLEN. Its
24 vector jobs share a pool of 20 runners and require at least two waves. A
shard whose inputs are unchanged [reuses its last pass](#reusing-simulation-results)
and uploads that pass's archive for the campaign check.

Main and complete runs assign the longest program to the lightest shard
first. The wall-time profile needs at least one measurement at the
selected VLEN. For each program missing a row at that VLEN, the runner
uses the largest measured time for the width and prints one warning
line naming the program on standard error.

| Main VLEN | Jobs | Inner deadline (min) | Step limit (min) | Job limit (min) |
| ---: | ---: | ---: | ---: | ---: |
| 128 | 4 | 93 | 96 | 148 |
| 256 | 7 | 92 | 95 | 147 |
| 512 | 13 | 97 | 100 | 152 |

To refresh the main profile, download the vector artifacts from the
calibration runs and verify their published SHA-256, revision, native
invocation, VLEN and DDR seed. For each one-per-form program, take its
assertion-armed PASS row from each run that finished it. Check the image
SHA-256 when both runs have the same program. Round each `wall_seconds`
up to integer milliseconds and write the two observations to `main_ms`
and `complete_ms` in VLEN and name order. Leave an unavailable observation
empty. Each program uses its larger available measurement. A passing
local native run can supply a provisional `main_ms` value in whole
milliseconds, rounded up. Replace it with the hosted measurement in its
run's column when available. See the
[main run](https://github.com/twosigma/frost/actions/runs/44695684644),
[complete run](https://github.com/twosigma/frost/actions/runs/44655272352)
and [main wall-time profile](fixtures/rvv_ci_form_times.csv).

The BF16 weights are provisional measurements from local native runs at
all three widths. The one-per-form and complete selections ran separately
with the same DDR seed and assertion-enabled four-thread simulator.
Replace each observation in its own column when hosted data are available.

Model build time runs from the start of the vector step to publication
of its simulator manifest. Guest preparation uses the largest remaining
step time after model build and program execution on shards that finished.
Each width uses the two separate maxima rounded up, plus two seconds each
for artifact timestamp resolution. The layout uses the fewest shards
whose modeled inner time stays below 54 minutes at each width. Each width's
inner deadline is 1.8 times its longest modeled inner time, rounded up to
a whole minute.
The vector step gets three additional minutes for container startup and
saving partial results. The job limit is the vector step limit plus 47
minutes for the five setup steps (5, 2, 5, 30 and 5 minutes) and five
minutes for the summary and artifact upload. Actual times depend on the
runner and DDR seed.

The complete campaign assigns all 9,108 programs to 45 vector jobs.
The weekly and manual complete campaigns run at most nine shards at
a time, leaving eleven of the account's 20 runner slots available
for pushes and other jobs.
With nine slots available throughout the campaign, the 45 jobs fit in
five waves. Four waves at the longest job limit leave room to start
the final wave within the 24-hour queue window if there are no other
scheduling delays.

| Complete VLEN | Jobs | Inner deadline (min) | Step limit (min) | Job limit (min) |
| ---: | ---: | ---: | ---: | ---: |
| 128 | 7 | 299 | 302 | 354 |
| 256 | 11 | 297 | 300 | 352 |
| 512 | 27 | 295 | 298 | 350 |

The complete profile weights each measured program by its process wall time.
Each width uses its largest measured model build. Guest preparation uses
the larger of the longest measured preparation and the highest measured
preparation per program times the new layout's largest batch. Both
allowances include two seconds for timestamp resolution. The layout uses
the fewest jobs that keep the modeled inner time below 180 minutes and
the job limit at or below 360 minutes. The same deadline, step and job
rules as main keep every modeled shard below 60% of its inner deadline.

To refresh the complete profile, verify the complete run's artifacts and
invocation as for main. Check each VLEN's selected-name digest and an
assertion-armed passing record for every selected name. Round each
`wall_seconds` up to milliseconds in `complete_ms`, leave `main_ms` empty
and sort by numeric VLEN and name. A passing local native run can supply
a provisional `complete_ms` value rounded up to whole milliseconds.
Update the measured totals, build and preparation inputs
and limits in the fast shard-budget test when refreshing the layout.
A stale time can unbalance the shards. See the
[complete wall-time profile](fixtures/rvv_ci_complete_times.csv).

`SLICES_PER_MAIN_RUN` in `.github/workflows/ci.yml` is set to 20, which
selects the full one-per-form layout above. A value N from 1 through 19
runs N consecutive slices in three vector jobs per slice. The first
zero-based slice is `(main_run * N) % 20`, wrapping after slice 19. The
gate counts main pushes that start, except those marked
[`[no-rtl]`](#landing-without-rtl), keeps the count on a rerun and
restarts at zero if its cached count is lost or may be out of date. If the
gate supplies no count, the workflow uses its run number.

Adding the `run-ci` label to a pull request runs the PR number modulo 20
as its slice. Regular manual CI uses the workflow run number modulo 20
with `integer_corners` off, `campaign` set to `rotation` and `slice` empty.
Each slice runs 99 to 102 programs in three jobs. The 20 slices partition
the one-per-form selection using source weights.

Every labeled PR run also selects one fixed crypto shard per width. These
shards run eight `.vv` forms apiece, even when a rotating slice already
includes one. They cover AES encrypt-middle, all three SHA-256 operations,
GHASH, GMUL, CLMUL and rotate right. Each split needs a nonzero AVL,
unmasked target instruction and merged Spike comparison in the generated
assembly, plus an assertion-enabled RTL pass. To replay a fixed shard, use
`./scripts/frost.py run python3 tests/rvv_ci.py run 256 crypto all`
with 128, 256 or 512 as the width. SHA-512 uses the dedicated profile tests.

Selecting `reprove` on regular manual CI forces fresh
formal and synthesis checks.

To replay one slice, keep `rotation` and set `slice` to 0 through 19.
Only the image build and three vector shards run. To run all 9,108
programs, choose `complete` and leave `slice` empty. The image build,
one simulator build per width, the complete vector shards and the
campaign report run. To compare directed integer corners with Spike, enable
`integer_corners` with `campaign` at `rotation` and `slice` empty. Each of
VLEN 128, 256 and 512 runs four DDR shards with fresh Verilator builds.
Each shard runs both wide and fractional programs for its instructions,
then flips one expected value and requires the guest to fail that check.

* Averaging subtraction runs eight `vasub` and `vasubu` programs.
* Signed clipping runs six `vnclip.wi`, `vnclip.wv` and `vnclip.wx` programs.
* Unsigned saturation runs ten `vsaddu.vi`, `vsaddu.vv`, `vsaddu.vx`,
  `vssubu.vv` and `vssubu.vx` programs.
* Fractional multiply and arithmetic right shift run ten `vsmul.vv`,
  `vsmul.vx`, `vssra.vi`, `vssra.vv` and `vssra.vx` programs.

In the image, run `pytest tests/test_riscv_vector_tests.py -k integer_corner_multiply_shift`
to check all 96 Spike results per multiply and shift program against exact
signed arithmetic. This covers minimum times minimum, extreme shifts and all
four rounding modes at e64,m1 and e8,mf8. Use `-k integer_corner_unsigned_saturation`
for the corresponding unsigned checks.

Each manual vector dispatch gets its own concurrency group and skips
regular CI jobs, including lint, fast Python tests,
formal and synthesis, even with `reprove` selected. Each dispatch draws
a DDR seed from its run ID. Rerunning failed jobs repeats that seed. A
complete run keeps the shared image, shared vector simulators and
shard artifacts for 14 days so the report and reruns can use the same
image after the last shard finishes. Other runs keep the shared image
for one day. After it expires, check out the tested commit and run the
command in the shard summary.

[The weekly workflow](../.github/workflows/rvv-weekly.yml) requests the
same complete campaign every Saturday at 03:17 UTC. One run must cover
all 9,108 distinct width and split pairs. The collector checks the merged
names and profile digest against the complete wall-time profile. At each
width it requires all 669 push cases and the 1,161 floating-point splits
outside that selection, bringing the floating-point total to 1,262.

Each one-per-form, slice, crypto or complete-campaign shard uses a
four-thread simulator. Shards at the same width share one build. A lone shard builds locally. Each checks the executable and
source manifest and runs one program at a time. Before sharding, the
selection must contain 669 programs per width for one per form,
eight for the fixed crypto selection or 3,036 for the complete suite.
An empty shard, missing results or a pass without armed assertions
fails the job. Each program has a
20,000,000-cycle limit and a 7,200-second process timeout. Main and
complete runs use the limits in their tables above. Slice replays,
rotations and crypto shards have a 90-minute inner deadline, a 100-minute
step and a 152-minute job limit. Integer-corner shards have a 60-minute
step and a 112-minute job limit. Each job reserves time to publish partial
results.

For one-per-form, slice and complete-campaign runs, the shard summary gives
the DDR seed and local command. After the image expires, check out the tested
commit and run that command. Each failed or unfinished program has a command
with `--test NAME` for its exact split.

A successful run writes `manifest.json` with the width, mode, part, DDR seed and
SHA-256 of the summary, selected names, results, simulator manifest and suite
log. CI checks the seed and those files before packing them once into
`rvv-v<width>-<job-index>.zip`. A failed or interrupted simulation keeps its
verdict and publishes available diagnostics, including failure logs. The
upload remains required on every non-cancelled job.

The [upload action](../.github/actions/rvv-upload/index.js) checks the
commit-pinned `actions/upload-artifact` distribution against its SHA-256.
The client download allows six 20-second attempts, with 5-, 10-, 20-, 40-
and 80-second pauses after transient failures. A checksum mismatch fails
immediately. The ten-minute step also allows up to 140 seconds per upload
attempt so the client can use its own HTTP backoff.
It sends the ZIP directly and can repeat the transfer once after a
recognized network error. It checks the ZIP before each attempt. CI
requires an artifact ID and a returned digest matching the original ZIP.
The fixed PR crypto shards use the same manifest and upload checks. Both
the main and complete campaigns check the downloaded digests, each shard
manifest and the full set of parts. The `rvv-forms` artifact on main and
`rvv-complete` on a scheduled or manually dispatched complete campaign
merge every width's results,
reject duplicate, missing or inconsistent program identities and record
the commit, tools and simulator inputs. A rotation checks its exact
selection against the source weights in `fixtures/rvv_ci_profile.csv`.

The fast Python tests run a Spike sample at VLEN 128 and 256. The required
reference job checks the complete inventory, one-per-form source weights and
all rotation slices at VLEN 128, 256 and 512. The local cocotb sample requires
`FROST_RVV_TESTS_RTL=1`. `FROST_RVV_TESTS_VLEN` selects its vector length.


The original floating-point execution runs used one generator process per
instruction-group pattern and VLEN. Those results describe that generation's
operand data. At `-split=1000`, cocotb ran one complete program for each of
101 FP forms at each width. Among splits with active elements, it ran the
first at 128 bits, the middle at 256 and the last at 512. At the suite's
ordinary `-split=10000`, cocotb ran 50 programs chosen by instruction group,
30 at VLEN 128 and 10 each at 256 and 512. The groups covered arithmetic,
fused operations, divide and square root, estimates, min/max, sign injection,
compares, classify, merges and moves, conversions including FP16, reductions
and widening arithmetic. Both selections excluded bfloat16.

##### Regenerating the cycle profile

For standalone runs with `--cycle-profile`, the repository includes a
[cycle profile](fixtures/rvv_ci_profile.csv) calibrated from a hosted
[one-per-form run](https://github.com/twosigma/frost/actions/runs/44490257076).
To regenerate it, download the `rvv-v*` artifacts from a successful full one-per-form
main run. Keep each shard's `results.jsonl` separate to calculate its
rate. Use the run's revision and matching frost image to generate a source
directory for each VLEN.

```bash
for vlen in 128 256 512; do
    ./scripts/frost.py run python3 tests/test_riscv_vector_tests.py \
        --rtl --list --vlen "$vlen" --workdir "profile-v$vlen" > /dev/null
done
```

For each program, get its source weight from `cycle_weight(path, vlen)`
in `tests/test_riscv_vector_tests.py`, with `path` pointing to
`profile-v<VLEN>/stage1/<name>.S`.

For a source-only refresh, generate the assembly from the current revision
with the matching frost image. Recompute `source_weight` for the affected
one-per-form rows. Keep the measured columns unchanged.
The four BF16 rows per width use the same formula with the four local
one-per-form measurements as a single shard pending hosted calibration.

1. Use one passing, assertion-armed hosted result per form and VLEN.
   For each shard, `shard_rate` is the sum of `cycles` divided by the
   sum of `wall_seconds`. For each result, let `u` be Python's
   `round(wall_seconds * shard_rate)`. Write its VLEN, name, measured
   cycles, `115 * u`, `150 * u` and source weight, in that column order.
2. Rows with an empty `form_weight` store the raw `cycles` for additional
   measured splits. To refresh those counts, use the hosted run's
   `FROST_DDR_MODEL_SEED` with `--rtl --simulator native --vlen VLEN`,
   `--test NAME` and `--results-jsonl FILE`. For each split that passes
   with assertions armed, find the hosted row for the same VLEN and form
   (the name before the final hyphen). Write the split's VLEN, name and
   measured cycles. Its `shard_weight` is the larger of
   `host.form_weight * split_source_weight // host.source_weight` and
   `host.shard_weight * split_cycles // host.cycles`. Leave the final two
   columns empty.
3. Write `tests/fixtures/rvv_ci_profile.csv` with its column header and
   LF line endings. Sort by numeric VLEN, then by program name. When
   refreshing the calibration, verify each width's `selection_sha256`
   and cycle sum from the measured rows before updating their expected
   values in `tests/test_rvv_ci.py::test_ci_profile_matches_form_selection`.

The suite selects program names before reading their weights. A recorded
name keeps its weight even if its execution time changes, so a stale
profile can produce uneven jobs. Obsolete names stay out of the
selection. A split without a row uses its form's scale at that VLEN.
Sharding fails if the split has neither a row nor a form scale. A
zero-byte profile uses source estimates for every split.

### `test_vector_reference.py`

Builds the vector bring-up programs in `sw/apps/vec_*` for Spike and runs
them: each program at 128, 256 and 512 bits, and the 128-bit build on 256- and
512-bit Spike, plus `vec_dot_fp` without Zvfh. Each program checks itself and
prints `<<PASS>>`. The same programs build for FROST with their ordinary
`Makefile`s. A program that fails on Spike is wrong rather than the core, so
this runs in the Fast Python job and needs no vector hardware.

```bash
./scripts/frost.py run pytest tests/test_vector_reference.py -v
```

[`vec_f32`](../sw/apps/vec_f32/) checks ordered single-precision reductions
and fused AXPY under all five rounding modes on Spike. It checks output
bits, accrued flags, exact aliases and memory bounds. Its DDR build
prints cycle counts for eight lengths. It has no cocotb registry entry.

[`vec_libc`](../sw/apps/vec_libc/) checks all pairs of byte offsets modulo
64 and both directions of overlapping moves on Spike. It also places
each input next to an inaccessible page and checks the first differing
byte, terminator, search result and destination bounds. Its native DDR
build reports cycle counts for the twelve library calls. This program
runs in the Spike suite and has no cocotb registry entry.

For programs in the cocotb registry, each vector length is available as
`vec_<program>_v<VLEN>`, for example
`./scripts/frost.py cocotb vec_smoke_v128` (`VLEN` 128, 256 or 512).
`vec_smoke` and `vec_vsetvl_test` check `vlenb` and compute expected results from
the registered width. The smoke test permits traps only on its explicit illegal
instructions and checks `vl`, `vtype`, `vstart` and writable destinations after
reconfiguration. The configuration sweep checks three consecutive writebacks
individually. Its monitor requires both immediate forms to dispatch with the
immediate source ready while the x19 producer is done and still in the ROB.

The `vec_smoke`, `vec_ldst`, `vec_string`, `vec_dot_int`, `vec_dot_fp`,
`vec_crypto` and `vec_zvbb` bring-up programs are command-line entries.
Extended Cocotb runs `vec_smoke_v128` and `vec_zvbb_v128` from BRAM.
The complete string sweep uses the regular-CI partitions listed above, including
`./scripts/frost.py cocotb vec_string_aligned_copy_v512`.
Vector loads and stores
reach low BRAM, device windows, and Svpbmt NC/IO pages as well as cached DDR,
requiring natural alignment outside cached DDR just as scalar accesses do.
Because `vec_ldst` exercises misaligned vector accesses on its static and stack
buffers, `vec_ldst_ddr_v128`, `vec_ldst_ddr_v256` and `vec_ldst_ddr_v512` run
`vec_ldst` in the DDR tier, where a program built with the vector extension
places both its static data and its stack in cached DDR.

The `vec_engine_v128` and `vec_engine_v256` benches issue 600 integer
instructions each. The engine must be idle before each offer and return
to idle within 500 clocks. The bench then compares all 32 vector registers
with the reference model.

The Vector programs job selects `vec_dot4_v256` and `vec_dot4_disabled_v256`
once on the BRAM axis. Its arithmetic and crypto group covers both in toggle
runs. The `vec_dot4_v128` and `vec_dot4_v512` variants stay CLI-only. All
three enabled tests keep whole register images in cached DDR. They check all
seven encodings of the `Zvdot4a8i` packed byte dot products (formerly `Zvqdotq`),
both source orders for mixed-sign vv, all e32 groups, mask and tail
policies, wraparound, `vstart` and precise illegal traps. Sums worked out by
hand cover byte extremes, lane order and accumulator wrap at m2. Each
encoding must also trap with SEW 8, 16 or 64, with `vill` set, with a restart
at VLMAX and with `mstatus.VS` Off, which leaves `vstart` and the destination
unchanged. Misaligned m2, m4 and m8 groups trap. A masked instruction that
reads v0 as a source traps and an unmasked one succeeds. An empty body clears
`vstart` without writing, a dot marks the vector state dirty and a set
`vxsat` stays set.
`FROST_DOT4_TEST_SEED` selects a 64-bit decimal or hexadecimal seed for the
generated operands and masks at build time. The enabled program prints the
seed at startup.
At m1 and m4 the accumulator can alias either vector source or both.
An unmasked write to v0 must succeed. A masked write must trap at the dot
instruction and leave the entire destination group intact.
For `vdot4a.vv` and `vdot4aus.vx` at m8, the machine timer sweep must
record `mepc` at the dot and at the following instruction. The test checks
that `vstart` is zero on entry and after return and each word accumulates once.
Separate `csrw vstart` cases start at element 1, one element into the
second register, the last element and `vl`. The empty case uses
`vl = VLMAX - 1` because a start at VLMAX traps. Each case checks the
prestart and tail sentinels, the active sums and the cleared `vstart`.
`vec_dot4_disabled_v256` uses BRAM with `FROST_VECTOR_DOT4=0` and checks that
all seven encodings trap. All four tests reject the reserved unsigned/signed vv
word. With VS enabled and `VECTOR=0`, `id_stage` rejects these words
in both slots with either mask setting. `vec_mul_lane` checks fixed
latency and all 65,536 byte pairs for
each sign combination. `vec_operand_widths` covers every vtype and lengths
outside the range that vector configuration can produce. The
`vec_unit_memorder_v*` tests include dependent dot accumulations and a
flush while committed work drains.
The packed-dot and MAC distance sweeps each require an active accumulator
bypass. In the m1 reduction train, the first read follows the last MAC read
by four, three or two clocks at VLEN 128, 256 or 512. Further reductions
start every two clocks. At VLEN 512 both beats read on consecutive clocks.

`vec_dot4_q4_bench_v256` is CLI-only. The firmware also accepts VLEN 512
and selects the shared 32-output panel kernel at that width. The registered
VLEN 256 case runs the two
[packed 4-bit kernels](../sw/README.md#packed-4-bit-kernels) from cached DDR,
compares them with a scalar reference and prints their cycle counts. No fixed
cycle count is required. It checks every output and all 16 guard words on each
side, and its correctness sweep checks that the kernels preserve all eight
starting `vcsr` values. With `FROST_Q4_KERNEL=both` it does compare the two:
it fails if the kernel that `auto` selects takes more than 17/16 of the other's
cycles on either timed matrix. `FROST_DOT_FP_PAIR` selects the hardware build
and `FROST_Q4_KERNEL` the kernel to time.

`vec_dot_macs_v256` and `vec_dot_macs_v512` are CLI-only. They report
[useful MACs per cycle](../sw/README.md#useful-macs-per-cycle) for Q4_0
and Q8_0 with Q8_0 activations. The same program runs at both widths.
Code lives in BRAM. The matrices and results live in cached DDR. Each
call checks every output against a scalar reference and verifies the
multiply and packed dot counts. There is no speed threshold.

The `vec_integer_test_v128`, `vec_integer_test_v256` and
`vec_integer_test_v512` entries exercise 149 integer, fixed-point, mask and
permutation instruction forms without vector memory, reading register images
through scalar moves, and reserved forms, one of them right behind a legal
form so that dispatch judges it on its own registered legality. Each
reserved form must trap at its own PC. The executor benches check the exact write cycle and byte
enables for `vmv.s.x` and `vfmv.s.f`. They also check that an empty body
or nonzero start produces no register write. The common `vmv.s.x` cases require a precise
trap on any nonzero restart and check every destination word.
`test_vector_reference.py` checks the expected images on Spike at all three
lengths. At VLEN 128 it also flips one expected bit and requires the program
to fail. Both the integer and FP programs retain their original images and add
inputs that vary within each register for forms that can leave all words and
flags unchanged.
Each form needs at least one distinguishing result or flag at each length.
The new images check guard registers and use integer calculations for exact
results, including the accumulator seeds. Spike controls omit an integer
average and an FP add to verify that the checks detect skipped operations.

Run the following app-free benches with `./scripts/frost.py cocotb <key>`.
Each key requires its named case to pass in the XML report. Unit Tests F
runs all six with coverage.

| Key | Direct check |
| --- | --- |
| `vec_cfg_unit_v128`, `vec_cfg_unit_v256`, `vec_cfg_unit_v512` | All three vset forms, all 256 low bytes of `vtype`, every reserved bit, all immediate AVLs and every register AVL from zero through twice VLMAX, plus high-bit probes. Check `vill`, type, x0 selection, VLMAX and VL before the CSR file handles `rd=x0`. |
| `vec_fixed_lane` | All 65,536 byte pairs in each `vxrm` mode for each binary operation at SEW 8, with both carry and borrow settings where applicable. Clips use a double-width source. Wider boundaries include every effective scaling and clipping shift, halfway neighbors, signed limits, multiply saturation and extensions. Check each full result and saturation bit four clocks after launch, including gaps in the stream. |
| `vec_div_lane` | Signed and unsigned division and remainder at SEW 8 through 64 with extended operands. Check exact variable radix-4, power-of-two, and fast-path latencies, SEW worst-case cycle bounds, 67-bit high-divisor thresholds, mid-flight reset in every state, and immediate reuse. |
| `vec_ordered_sum` | Alternate native FP16, FP32 and FP64 (three, four and four clocks) with FP16-to-FP32 and FP32-to-FP64 sums (six clocks). Also issue same-width adds on consecutive cycles at each width, checking bubbles and reset with results in flight. Compare every step with SoftFloat in all five rounding modes, including signed zeros, NaNs and ties. Pause between launches, feed back each observed result and check the running OR of the returned flags. Widening requests hold their operands until they return, and same-width ones change them a cycle after launch. The FP executor checks the final hardware flag pulse. |

Set `FROST_VECTOR_NEGATIVE_CONTROL=1` on the same command to require a
deliberate mismatch. The fixtures flip a reserved-type verdict, a saturation
bit or a widening invalid flag, or report division one cycle early. Each
such run should fail its comparison. The [leading-zero proof](../formal/fp_pipe_lzc.sby)
runs separately with `./scripts/frost.py formal --target fp_pipe_lzc`.

The direct `vcompress.vm` cases exercise two complete register writes with
the destination sharing the mask source or data source, and with v0 as the
destination. They check both write addresses, byte masks and every register.

The fixed lane, split engine, integer stream and integer execution benches
share [the integer reference](../verif/cocotb_tests/vector/integer_reference.py).
The vector memory unit and head translation benches share
[clock and input helpers](../verif/cocotb_tests/vector/memory_ports.py).
Changes to these helpers invalidate the simulation passes of all their
readers. Editing a test case in one suite affects only jobs that use it.

The `vec_integer_exec_v*` engine benches compare completion times for the
base-vector and Zvbb forms covered by Zvkt with opposite vector, mask and scalar
operands. They separately compare all registers,
tails, inactive elements and saturation against an element model across SEW,
LMUL and rounding modes. `compare_narrow_copy_widen` issues a compare into
`v0`, a masked narrowing shift, a four-register copy through `v31` and a
masked widening shift at the first ready cycles. It checks the intermediate
writes and the entire register file. The nonzero compare restart exercises
the standalone engine only. CPU dispatch requires zero for this compare.

In `integer_families`, eight cases reach the
second data register with a reduction seed, mask input or mask destination
in `v31`. These operands still occupy one register at LMUL 2. The regular
and widening sums start at 5 and add 7 and 11 across the register boundary.
For scaling shifts and narrowing clips, the directed
cases use source width `w`, counts 0, 1, 2, w−1, w, w+1 and 2w−1 in register
forms and the subset that fits five bits in immediate forms. They check
both retained parities, ties and adjacent representable remainders, signed
and unsigned clip limits and the saturation contribution to `vxsat` for every
`vxrm`. A one-bit shift admits only remainders zero and one. Saturating
addition and subtraction cover both sides of the limit through SEW 64,
including the width that cannot be a narrowing destination.
The `div_pool_4x` case checks signed-minimum division and remainder by −1
with vector and scalar divisors at e64, including VLEN 128.
The `packed_carry_and_extension` test checks all 84 combinations of
encoding, mask mode and legal element width at each VLEN. It checks exact
write and idle cycles, byte enables and all registers, including a mask
result in v0 and a narrow input overlapping the high end of the result.
The `fixed_beat_stream` test compares the ordered writes, active bytes,
per-beat saturation and final register contents for packed operations.
It includes empty and restarted bodies, source overlap, masked saturation
and a short shift followed by a fractional multiply. The
`vec_unit_memorder_v*` programs also check dependencies between packed
saturation, register gather, loads, stores, floating-point work and
cryptographic operations.

`test_integer_write_order` in `vec_unit_memorder_v*` checks the queued
configuration, each enabled byte and the saturation flag on each write against
Python integer models. A long divide keeps the unit busy while seven
instructions enter the issue queue, the most reachable under registered
backpressure. Later instructions reuse destinations, so a final register
dump alone could miss a wrong result. The test checks these cases.

- Carry and borrow instructions update bits 0 through 64 in a single
  write. The last byte must retain its seven upper bits. Adding
  127 and 128 with carry-in must write the original carry bits back
  into `v0`. A later three-element operation writes just the low byte.
- A second prefix sum issues on the final write of the first. Three
  successive scans feed compressions of 63, 64 and 65 elements, then
  a slide and gather read the new last element.
- A multiply writes `v30` and `v31`. A reduction must use the new
  seed in `v31` before a comparison turns that row into a packed mask.
- Each extra reduction beat allows the first read one clock closer to
  a preceding product. An e8 product updates seven bytes of an e64
  accumulator. At VLEN 512 the test covers the tenth clock of forwarding
  and the first register-file read on the eleventh. Eight multiply
  lanes process 64 bytes per beat. For distances 9 through 11 the test
  inserts a three-beat product in independent registers.
- All 16 OP-VE forms write the same destination in turn. Packed dots,
  whole moves and crypto operations also resume from a nonzero start.
- Fixed-point cases use every supported SEW and LMUL pair under all four
  tail and mask policies. An alternating mask disables odd elements.
  Two-element groups use separate lengths to expose the masked element
  and the tail. FROST preserves inactive bytes even when the
  policy permits changing them. Four narrowing clips give identical
  bytes with alternating saturation flags. Inserting a single minimum
  value before a fractional multiply places saturation on the last
  beat. Shortening the same operation by one element removes it.

`test_integer_reset` interrupts eleven kinds of live work with synchronous
reset. These include busy divider lanes, four simultaneous remainder
results, the last mask comparison, a saturating fractional product,
dot accumulation, reduction, gather, a partial compressed row, a prefix
sum, a partially assembled carry mask and SHA-512. A three-bit carry
mask after reset must discard the previous byte enables. The test
checks for stray writes, completions and CSR
effects after reset, then reuses a tag and destination. The register
file itself has no reset.

`test_integer_restarts` sweeps active start indices at each supported
capacity for whole moves, packed dots, carry-less products and OP-VE.
The OP-VE positions are multiples of four elements. The sweep varies
the operation at each position. For each active whole-move start it
uses the smallest legal LMUL with VLMAX above that index. The move
must still reach the end of its register group. The whole moves cover
all four policies for every legal SEW and LMUL pair. The test also
checks empty bodies, including whole moves with `vl` greater than
the transfer length. Across VLEN 128, 256 and 512 there are 3,954
active starts and 172 empty cases.

The same test checks `vcpop.m` and `vfirst.m` through the maximum length
at e8,m8. The mask can select bit 63, bit 64 or the very last bit of
a register. For `vmv.x.s` the low element still determines the signed
result when `vl` is zero. The test alternates the sign as it walks
every m8 start at each element width. The three widths check a total
of 2,016 scalar results.

`test_integer_spike` compares a mixed integer program with the Spike
library in the project image. It shuffles all 22 SEW and LMUL pairs
and inserts dependent products, mask operations, permutations,
reductions and crypto. At every size a carry or borrow mask replaces
`v0` or the low register of a source. A dependent instruction reads
the result. The group instructions can also read the preceding
result twice, broadcast a single register within it or overwrite it,
as each opcode allows. Each instruction starts with explicit vector
bounds and rounding mode. The reference enables arithmetic restart
for the forms accepted with a nonzero start. It clears `vxsat` before
each instruction to isolate that instruction's flag.

After each instruction the Python model and Spike must agree on all
32 vector registers, `vl`, `vtype`, `vstart` and `vxsat`. The unit's
enabled writes are checked against those Spike results, with saturation
checked on the corresponding writes. Stores verify the final register
image. The activity log counts input elements from the pre-instruction
mask. The `empty`, `full` and `mixed` counts describe predicated bodies
with no enabled elements, all enabled, or some of each. Carry and
borrow inputs are counted separately. The differential program uses
undisturbed policies. Directed tests use all four policies and check
the packed dot extension separately.

The default program seed is `0xf057 + VLEN`. To replay one or more
seeds, supply a comma-separated list of decimal or prefixed integers.
This selects the input data and instructions independently of the
simulator initialization seed.

```bash
FROST_VEC_INT_SEEDS=0x1270000,0x1270001 ./scripts/frost.py cocotb vec_unit_memorder_v256 --testcase test_integer_spike
```

For all 46 multiply, MAC, packed dot and reduction forms, the unit benches
check consecutive lane launches, tagged write addresses and byte
enables, including fractional groups, restart boundaries and legal overlap.
The divide-pool cases drive four consecutive launches with staggered radix-4
step counts. They require all four lanes to return in the same cycle,
track each result from its launch lane to the element selected as the
buffers drain, and compare all registers with the element model.
`mask_unit_64b_stream` compares each registered write address and byte
enable for packed mask prefixes, `viota.m` and `vid.v`, including masked-off
beats, partial beats and register crossings. It starts a zero-mask
`viota.m` on the first idle cycle after an all-ones-mask `viota.m` and checks
both destinations after the pair.
`reset_before_arithmetic_write` resets the pool with one to four held
results, then cancels a saturating product. Both reset tests sample
the saturation condition just before the write edge. Eight lanes use
the multiply pipeline. Two or four lanes use the packed path.
The arithmetic test then checks a masked narrowing clip and an in-place
fractional multiply. The clip of -257 shifted by one
returns -128 in every rounding mode. Only RDN and ROD should saturate.

At VLEN 512 the benches use the configured integer multiply lane count.
Eight-lane fractional multiply checks all four rounding modes with the
only saturating product in the upper half, both enabled and suppressed
by masking, restart or the tail. Opposite inputs must take equal time.

The `vec_vrf` and `vec_vrf_3w` benches start with `unwritten_reads`.
The clock and write enables are driven low before HDL evaluation to keep
the rows unwritten until the directed write.
Every subset of two or more readers addresses the same unwritten entry
for one cycle. The expected value comes from a separate read by the lowest
numbered port in the subset. A final one-byte collision checks visibility
on the write edge and the next edge. Each other port then reads the row
alone. Only the byte that won the collision may differ from the initial read.

The `vec_engine_split_v*` tests check a stream of eight independent
one-register compares. One starts every four clocks. The next setup
can coincide with the final group in E1, then the new mask takes its
seed on the old mask's write edge. Separate bursts check that the
intervening reads wait for either source, old destination or v0.
`reduction_handoffs` issues a reduction on the last read of an older
reduction for all 16 pairs of element widths, or of a multiply for
each new width. It checks the exact write cycles, enabled bytes and
values with partial and empty masks. At VLEN 512 the two-register
multiply takes two reads with eight lanes or four with four lanes.
The following reduction reads at most 256 bits in either case.
For `vmul.vv` followed by `vmacc.vv`, the producer and consumer swap
between m1 and m2 and change element width between 8 and 32 bits or
16 and 64 bits in both directions. The test compares all registers
against a serial model, including when a short or masked producer
updates only part of the next accumulator element.
At the split engine inputs, a widening multiply feeds a regular
multiply-accumulate on the next beat. The test checks the number of
bytes forwarded directly and the final register values. With a short
product, the last addend must still come from the register file.
Before the bench fills the register file, `first_equal_reads` checks
`vxor`, `vsub` and `vssub` of a register with itself, including the
saturation output. It checks that `vfsgnjx` clears every sign, `vmflt`
clears every active mask bit and `vclmul` leaves every odd bit clear.
It holds the memory-side write port idle and checks that writer's
storage across startup.
Two more cases make the old destination equal to `vs2` for `vnmsac.vx`
with a multiplier of one and to `vs1` for `vghsh.vv`. Both must yield zero.
A slide and an add snapshot an unwritten register through `vs2`. After
a one-byte write, a move reads it through `vs1` and checks every tail
byte against those snapshots.
Run `FROST_RANDOM_START_SEED=12345 ./scripts/frost.py cocotb vec_engine_split_v256 --testcase first_equal_reads`
to exercise independent power-up values.

Mask-register logical instructions process 64 packed bits per cycle. The
engine benches check all eight operations and the `vmmv`, `vmclr`, `vmset`
and `vmnot` aliases against a bitwise truth-table model at every VLEN. They
cover source/destination overlap (including `v0`), every bit as a restart
and end boundary, empty bodies, partial bytes, and random intervals and
operands. For nonempty bodies, completion cycles must equal the number of
body beats plus a fixed overhead. Bits before `vstart` and tail bits are
retained. Keeping tail bits is permitted under the mask destination's
always-tail-agnostic policy, regardless of `vta`.

`first_mask_logic` checks that the memory-side writer's storage survives
startup. Before the bench loads any register values, it checks the active
byte of `vmset.m v0` and full-length equal-source operations on separate
sources. Each operation takes four cycles plus one
cycle per 64-bit beat. To replay with a fixed power-up state,
run `FROST_RANDOM_START_SEED=12345 ./scripts/frost.py cocotb vec_integer_exec_v256 --testcase first_mask_logic`.

`vec_mask_unit` and `vec_red_unit` compare running results with scalar
models. `mask_unit_reset_midstream` and `red_unit_reset_midstream` insert
invalid steps with a different operation and the first-step flag set,
then reset with a continuation in flight. They check output validity
through reset and the result of a fresh instruction.

Each of `vec_fp_test_v128`, `vec_fp_test_v256` and `vec_fp_test_v512` runs
100 register-image cases across SEW 16, 32 and 64. Each row selects one
vtype. The program reads register images through scalar moves and checks
`fflags` after each instruction. Directed cases cover f-register scalar
operands, `vfmv.f.s` boxing and
`vstart`, active-only flags and their order against `fflags` clears, VS
dirtying, FS updates from raised vector flags and `vfmv.f.s`, FS Off, VS Off,
and reserved widths and geometry. They also
check that a vector add dirties Clean FS when it raises NV again, and that
an exact add preserves Clean FS and sticky NV. Scalar FP CSR reads
preserve Initial and Clean. Writes set Dirty even when the value is
unchanged. `test_vector_reference.py` checks
the expected images, flags and FS states on Spike at all three lengths.
It also requires failure at VLEN 128 with one wrong expected bit.
Masked `vmfne.vv` and `vmflt.vv` write into their own predicate `v0` with a
partial final mask byte. The cases check active quiet NaNs, disabled signaling
NaNs, unchanged masked bits and FROST's preservation of neighbouring tail bits.

Four explicit cocotb selectors check within-instruction FP read-ahead at
VLEN 256. Append `_v512` to each name for VLEN 512. The stall bench
uses four lanes there to preserve two-beat FP64 coverage. The other
executor benches use two lanes and the unit uses its production lane
count. Run each once with `FROST_VEC_FP_ROLLING=0` and again with
`FROST_VEC_FP_ROLLING=1`. The default is `1` (auto-gated off on scalar or
128-bit vector cores). The runner rejects empty,
bare, conflicting and nonnumeric settings before invoking Verilator.
`test_vec_fp_rolling.py` checks those rejections. It also elaborates `cpu_ooo`
with default settings and with explicit read-ahead, port sharing and BF16
read-ahead overrides on cores that have no hardware for them, requiring clean
auto-gating by default and one error for each explicit override.

* `vec_fp_random` checks SoftFloat results, write strobes, return ownership,
  mask and tail preservation, launch dates and completion flags. It sweeps
  fractional and whole groups, boundary lengths, alternating empty pairs,
  first- and last-active masks and restarts at the execution interface.
  The expected lane latency includes both interface registers. Native
  FP16/32/64 multiply-add takes nine clocks and widening takes eleven.
  The checker follows source release at the final stream beat with the
  sum unit enabled. It matches writes by owner even if a younger result
  passes a sum, then checks completions in order.
* `vec_fp_roll_stall` reduces lane readiness with its matching prediction
  and checks cancellation and retention of the last pair. The first
  pair issues four clocks after acceptance. Two-pair read-ahead needs
  one more clock for extraction. A stall when a short group needs the
  next word forces a fresh address. The test checks that read-ahead
  restarts and launches consecutive beats through the remaining rows.
  At VLEN 256 and 512 the bench checks that an FP32 add releases its
  sources on the final launch while retaining its destination. It checks
  forwarding to an unordered sum, including the add pairs, result and flags.
  A second add consumes forwarded results with and without a one-cycle
  denial of the first add's second beat. Both adds must launch their
  beats in order and exhibit the same gap.
  A stalled producer leaves a gap between two forwarded beats. A dependent
  add starts with the first result and waits for the second before issuing
  its next beat.
  The four-lane overlap bench checks a short FP64 add followed by
  independent FP32 and FP64 minimum, maximum, sign and class operations.
* `vec_fp_refill_identity` perturbs a response only at consumption and
  checks the veto, fresh read, ordered sum and dependent reduction.
  With the separate sum unit, fetching the next register overlaps
  feedback. Set `FROST_VEC_SUM_UNIT=0` to check the serial path.
* `vec_fp_roll_unit` uses the committed vector queue and physical VRF to
  check complete register masks, final writes and flags across redirects.
  Four more seeds each retire 1,024 mixed FP operations and 128 delayed
  loads. The checker follows issue order, source values, per-element
  results, flags, byte writes, pending status and queue drain.

Unit Tests H runs `vec_fp_roll_stall_v512` and
`vec_fp_refill_identity_v512` on the longer registers. The former
checks cancellation in the two-beat FP64 schedule. The latter checks
how the two-lane reader handles a response with a stale tag.
`vec_bf16_stream_short_v512` runs the dedicated two-lane reader with
`FROST_BF16_BOUNDARIES=1`. It includes the lengths just below, at
and just above each register boundary. The full stream sweep stays
available as `vec_bf16_stream_rolling_two_v512`.

For CPU and Spike comparisons, `vec_fp_transcript_v256` and
`vec_fp_transcript_v512` run `sw/apps/vec_fp_transcript` at the indicated
width. The program records complete destination
groups, `fcsr` and `vstart` after each masked operation. The second pass
seeds DZ and runs the same three instructions without barriers. The
Spike test in `test_vector_reference.py` checks both passes at VLEN 128, 256 and 512. The next ten
lines capture two destination groups, vl, fcsr and vstart after seeded
12-instruction FP32 programs spanning all five rounding modes. Compare
the `FP` and `RAND` rows byte for byte at the same VLEN.

Four more selectors run `test_vec_dot_fp_pair` on `vec_unit` at VLEN 256.
Append `_v512` for the full local 512-bit versions.
Unit Tests H runs `vec_dot_fp_panels_v512` with the three cases
`directed_conflicts`, `mixed_panels` and `partial_panels`.
`vec_dot_fp_pair` lets packed dots, FP and group forms share the register file
ports with FP read-ahead and BF16 disabled. `vec_dot_fp_all` enables port
sharing, ordinary FP read-ahead and BF16 operations. Four lanes also use
ordinary read-ahead for BF16. CI runs both in Unit Tests J. The local `vec_dot_fp_serial` control
runs the same programs as `vec_dot_fp_pair` with exclusive ports.
`vec_dot_fp_pair_sum` uses the `vec_dot_fp_pair` arguments and adds
`-DFROST_VEC_SUM_UNIT=1` for a separate sum write owner. An in-order reference
checks issue order, registers, memory and the flags of each FP instruction, with
SoftFloat for the FP results and an exact integer model for BF16.

- Fourteen directed programs place one register conflict or one restarted dot
  at a time. Each runs twice. In a paired build the second pass flushes a live
  pair in the ten programs that can join. The checks identify the instructions
  that join or issue beside it. At 512 they run with two and
  four registers per panel. `mixed_panels` exercises all four size
  combinations, including a later read of the upper half of an FP result.
  `partial_panels` checks that a short dot or FP instruction cannot join,
  even with 32 results in an m4 group.
- An FP instruction waits behind a live pair, once with separate registers and
  twice with a register in conflict. Event 0x029 must count the wait in the
  last two cases and not in the first.
- A trap flushes younger instructions while an FP result waits for the write
  port, at five points of that wait. The program then restarts a dot at a
  nonzero `vstart`, which must run without sharing.
- Programs delay an FP instruction clock by clock against the dots around
  it. They hit a held dot, a dot issued at the 32-clock limit and a load
  started while the limit holds. At least one completed write must queue
  and no more than two may wait in these programs.
- A full m4 dot alone blocks the first FP issue for 15 clocks by default
  or 19 clocks with four multiplier lanes at VLEN 512. The bench tries
  every join from offset 2 through 14 or 18 respectively and two solo controls. With read-ahead enabled, a multiply
  followed by FP work cannot join in the last ten clocks. With a second dot or a load
  in place of the second FP instruction, it must join at all ten offsets.
- The first FP operation launches at +4, or +5 for two-beat read-ahead.
  A conversion takes 16 or 32 two-lane beats. Multiply takes 8 or 16
  four-lane beats.
  Without read-ahead each of the three refills takes three clocks,
  or four for widening. A dependent follower waits for writeback, adding
  ten clocks for conversion, nine for FP32 multiply-accumulate or eleven
  for widening multiply. A joined instruction always refills and holds
  the pair through writeback and any flag pulse. The bench also checks
  the lost read grant for the first two join offsets with four dot reads
  or the first six with eight reads.
- In `vec_dot_fp_all`, `vfwmul.vf`, a `vfmacc.vv` that reads ahead and a BF16
  accumulate follow one dot in each order, with and without dependencies and a
  full flush. `vfwmul.vf` or `vfmacc.vv` joins the dot when it comes first. The
  BF16 operation never joins.
- Forty random programs mix the sharing forms with other arithmetic, loads,
  stores and flushes. The run fails unless they reach a join, a dot and a
  group form beside a live FP instruction, simultaneous launches, a delayed FP
  write, the limit on that delay, a memory command and a flush. The BF16
  accumulates take part when they are enabled.

`test_vec_unit_four_state.py` runs `vec_unit` in Yosys simulation, where every
register is unknown after reset. Single-word writes leave tail bytes unknown,
and a packed dot accumulates into registers that no instruction has written.
The checks on write port 0 must accept these bytes. Copies of the checks that
use plain equality must fail, which shows that the program produces them. CI
runs this test with the synthesis checks:

```bash
./scripts/frost.py run pytest tests/test_vec_unit_four_state.py -m synthesis -v
```

The standalone stall and response controls are compiled only for the
test adapter. For example, run
`FROST_VEC_FP_ROLLING=1 ./scripts/frost.py cocotb vec_fp_refill_identity`.

The `vec_unit_memorder_v*`, `vec_unit_offhead_v*` and `vec_fp_vmu_v*` benches
check retired vector loads with `FROST_VEC_EARLY_LOAD=0` and
with `FROST_VEC_EARLY_LOAD=1`, the default. They read the setting from the design. With the
option on, `test_early_load_write_order` requires a younger load into the same
registers to be answered first and to write last. It holds the first
sector for 128 cycles so a single-sector load can overlap its successor
at VLEN 128. The remaining requests keep their random delays.
`test_write_hold_survives_younger_flush` and
`test_response_error_while_write_held` keep a load's register writes held
across a younger flush and a response error. The runner applies the same value
checks as for `FROST_VEC_FP_ROLLING`. For the `vec_vmu_v*` benches, set the
unit's parameter with `FROST_VERILATOR_EXTRA_ARGS=-GEARLY_LOAD=1`. They then
also hold back the register writes of random loads, and
`test_overlapping_loads_of_different_widths` requires a younger load of another
element width to write no register before the older load it shares a register
with. In `test_load_replacement_beside_partial_write` one load completes
after its peer has written only its first word. The replacement targets
a disjoint register, the released register or the partially written register.
The test exercises both context orders. To combine early loads, same-cycle
replacement and a stride-8 peer, run the case with the three parameters set.

```bash
FROST_VERILATOR_EXTRA_ARGS="-GEARLY_LOAD=1 -GFAST_TURN=1 -GSTRIDE_SPAN=1" \
  ./scripts/frost.py cocotb vec_vmu_v128 --testcase test_load_replacement_beside_partial_write
```

The `vec_fp_exec_v*` engine benches compare every FP form, width and rounding
mode with SoftFloat, including registers, tails, inactive elements, flags from
active elements only, and one flags pulse per instruction that raises a flag
and none for one that raises none. They also check simultaneous two-lane
launches, consecutive beats, one packed write per active beat for element-wise
streams (and one final write when nonempty for streamed compares and min/max
reductions), register-wide broadcasts without lane transactions, legal widening
and narrowing aliases, sum reductions, and reset with live elements followed
by a new instruction, with both VRF read configurations. Directed sums cover
all rounding modes, signed special values, cancellation, alignment, ties,
subnormals, overflow, and all-inactive signaling-NaN seeds. Reset during each
ordered and unordered form checks that no partial result or flag survives.
For randomized comparison and min/max tests, the length respects the chosen
SEW and LMUL. Directed comparisons also place signaling NaNs before a
nonzero start or under the mask. With finite active operands, they require
the invalid flag to stay clear.

Divide and square root checks count launches and completed beats independently.
With operands ready, full iterations must start 14, 21 or 35 clocks apart
for FP16, FP32 or FP64. A pair of special cases takes four clocks between
launches. Other cases hold underflow, overflow and inexact flags in either
lane while the other finishes. Alternating masks check each divider's
launch interval across disjoint beats. A younger divide by zero finishes
before an inexact divide, then waits while the next beat requests its
lane. The test checks each flag update against SoftFloat and resets with
two live tags, including a younger saved result.

`bf16_narrow_read_ahead` checks launch, write and flag cycles for three
consecutive conversions at LMUL 1, 2 and 4 at each VLEN and with both
VRF read configurations. With registered reads at VLEN 256 or 512,
the bench requires the selected ordinary FP read-ahead mode. The cases include
masked tails, in-place conversion and a destination ending at v31.
With four lanes and read-ahead at VLEN 256 or 512, `bf16_wide_read_ahead`
repeats the timing and tail checks on widening
conversions and both multiply-adds.

At every VLEN, `bf16_context_reuse` crosses a narrowing conversion
with a separate scalar-vector widening MAC, then consumes both results.
It checks lane and instruction flags, both directions of legal register
overlap, and preservation of masked and tail elements across six operations.

With the default sum unit, dependent same-width ordered additions start
three clocks apart at FP16 and four apart at FP32 and FP64 when operands
are ready. Two-element ordered widening sums check seven clocks between
launches at both widths, including two for conversion and one for relaunch.
For unordered sums the reference constructs the tree before examining
any operand or mask. It derives arrivals from the register read schedule,
source and destination widths and `vl`, starting with the seed. It evaluates
each node with SoftFloat or copies its only live input. The bench compares
the operand sequence, write cycle, destination and flags, including pairs
that differ only in the mask of an exact zero. With `FROST_VEC_SUM_UNIT=0`
both forms follow the serial reference. `vec_fp_exec_sum_v*` explicitly set
`SUM_UNIT=1` and can be run by name.

Each configuration runs 13,300 reference cases, 900 directed sum cases,
two LMUL=8 widening sums with the only signaling NaN in the last lane of
v15, and 180 directed widening cases with either `vs1` or `vs2` occupying the
highest registers of the destination group. This gives 86,292 cases across
six configurations, plus 574 sum corner cases per configuration. Each
complete active group in the multiply and
accumulate throughput checks must launch consecutive beats.
All six executor configurations enable RTL assertions and run the full
generated set in CI. They sweep legal instruction forms, widths, LMULs and
rounding modes. Boundary cases sample lengths, masks, register overlap and
restarts with a seed fixed by VLEN.

The VLEN 256 seed exercises a half-precision rounding boundary in
`vfmacc.vf`. Element 10 of v8 evaluates `0x0001 * 0xf003 + 0x0001`. With RNE
the exact value is −8215 × 2⁻²⁴ and the nearest result is `0x9003` with NX.
Both VLEN 256 executor runs require the reference register values and flags.
The named `vec_fma16` case checks the same input and the exact result cycle in
the standalone FP16 core.

The core program also checks OPFVF traps for FS Off, VS Off and nonzero
`vstart`. At both zero and positive `vl`, reserved `frm` values 5 through 7
trap on `vfadd.vv` and `vfrec7.v`. Static conversions, exact widening,
moves, slides, compares, sign injection, min reduction, class and rsqrt7
run with the same results and flags as under RNE.
The dynamic cases and the reserved unary and scalar-extract encoding cases check
one illegal-instruction trap, the instruction word in `mtval`, and preserved
destinations and flags. The unary and scalar-extract cases also run legal
neighbouring encodings. The common `vfmv.s.f` checks cover nonzero restart traps,
zero-start insertion, empty bodies and preservation of the entire tail.
Both programs check the saved restart value. On FROST the FP program also
compares fixed and exact operations under reserved and legal rounding modes.
The pinned Spike traps on all 17 reserved-mode probes, even moves and fixed
conversions. The same instructions run on both targets. For every expected
trap the program checks the saved PC, cause, instruction, restart value,
unchanged flags and destination.
Its implementation-specific broadcast cases write the three standalone cursor
overflow values to `vstart`, verify truncation to `clog2(VLEN)` bits, and check
that each nonzero stored restart traps before modifying the destination or
flags. These cases run at VLEN 128, 256 and 512. Spike omits the FROST-specific
mask tail, CSR truncation and arithmetic restart checks.
`vec_ordered_add32` and `vec_ordered_add64` compare the dedicated add pipeline
and the standalone reference FMA add operation against SoftFloat. Directed signed special
values, all five rounding modes, every relevant alignment distance, rounding
ties with even and odd retained LSBs, both alignment operand orders, both
cancellation sign orders and the finite-to-infinite rounding boundary complement
60,000 random pairs per format. The bench
checks valid on every clock, including bubbles and reset with pending results.
The `vec_fp_stream` formal target checks destination and flag ownership in the
production vector FP executor with independent divide returns and ordered
retirement. Its unbounded proof and twenty reachability covers run
with both VRF read latencies. They include disjoint launches, an early
younger result, retirement from saved slots, three tags, reset with two
tags, two-slot writes, narrowing conversions, merge,
both scalar slides and accumulator forwarding. Two further cover tasks reach
a full 32-entry destination ring. The proof also shows that one sum
addition is in flight at a time, fed by the previous active element's rounded
result. They complement the arithmetic reference cases; the lane and adder
abstraction does not replace their rounding, exception or initiation interval
checks. The six streaming tasks have 2,280 seconds of total allowances.
`vec_fd_fma` compares the shared F/D adapter with SoftFloat across mixed
formats, rounding modes, exceptional values, bubbles and reset. Its 1,160
directed cases cover negated zero products, signaling NaNs in ignored operands,
all four FP32 upper-half boundary patterns on each input, and asymmetric
seven-to-one FP32/64 format runs. `vec_fp_lane`
mixes arithmetic, conversion and pipelined fixed-latency-6 estimate returns,
including widened arithmetic reentry, with exclusive divide and square-root
returns at all three FP widths.
It predicts return cycles, ready and next-ready signals, exact results and flags.
It checks consecutive launches and issues an FMA on the first cycle after each
iterative return. All nine widening operations draw their inputs and accumulator
at the actual operand widths, and each launches at both source widths and every
rounding mode. The conversion sweep includes 8-bit integer operands and results.
`vec_fma16`, `vec_fma32` and `vec_fma64` each run 60,000 general SoftFloat
comparisons. All three cores are standalone references: no vector lane
instantiates them, since each lane computes FP16, FP32 and FP64 in
`vec_fd_fma`. The FP32 and FP64 cores also serve as references for ordered
addition.
The 15 individually named FP16 `vfmacc` cases check the result and all five
flags against one rounding of the exact rational sum in every rounding mode.

Each of these three benches, the shared `vec_fd_fma` adapter and the scalar
`fp_fma_pipe_equiv` bench also check 120 directed and 6,000 randomized FMAs
per format against Berkeley SoftFloat. The directed inputs combine both
product and addend signs, all five rounding modes and addend magnitudes of
one and three least subnormals with products at one, four and eight times
the smallest normal. Random inputs vary the subnormal factor's leading
zeros and compensate with the other factor's exponent to keep the product
near the normal boundary while the addend remains subnormal.

The `vec_fp_contexts` and `vec_fp_vmu_v*` benches drive the clock low and
assert synchronous reset before the first HDL evaluation. This keeps a
random initial clock edge from triggering assertions on uninitialized FP state.

`vec_fp_contexts` checks register hazards, qualified forwarding, pending
writes, owner reuse on the final write, and ordered per-instruction completion
against a queue model.
The `vec_fp_overlap_v*` and `vec_fp_overlap_reg_v*` benches exercise two live
owners, RAW/WAW/WAR stalls, and a half add followed by a widening
conversion. A signaling NaN in either instruction checks both directions
of flag isolation. Each case checks the blocked launch, consecutive lane
results, enabled write bytes and the clock of the single invalid pulse.
With ordinary read-ahead selected at four-lane VLEN 256, the order-stall
case measures every younger launch from the older add. FP32 streams 16
beats from clock +6. FP64 launches at +6, refills and streams the other
seven beats from +11. The bench also checks each beat's element index.
The benches also check masked and widened register groups, mixed return
latencies, competing broadcast and arithmetic writes, precise flags and
reset. Both the default
benches and the explicit `vec_fp_overlap_sum_v*` variants use the dedicated
sum unit. With `FROST_VEC_SUM_UNIT=0`, FP32 and FP64 sums, including widening
forms, wait for older FP work and hold younger instructions until the sum
writes. With the unit enabled, sums must overlap independent FP work.
Readers and writers of a sum's result wait for its write. The benches with
the sum unit also check that sums release their sources and mask once the
elements are read. They forward elements and seeds from a producer in flight, move a
sum's result across lane returns and broadcast writes, run random conflicting
mixes, and reset at each clock of a multiply, its sum and a younger addition.
`switch_sum_order_while_busy` queues an ordered widening sum and an
unordered FP64 sum in both orders. The second waits for the first to
release the adder. A broadcast overwrites `v0` once the last source is
captured. The checks distinguish the ordered sum's inexact flag from
the unordered sum's invalid flag.
At LMUL 8 the FP16 checks interrupt ordered sums while the 32-beat input
queue blocks the source, or on the last beat when the group cannot fill it.
An immediate masked unordered sum reuses the registers, changes result width
and rounds a tie. Only the canceled operation sees active signaling NaNs.
`vec_fp_vmu_sum_v*` repeat the memory hazards below with that unit, where an FP
instruction holds a load only until it has read its sources. Rounded dependent chains
sweep FP32/64 arithmetic, vector and scalar forms, all rounding modes,
exceptional values, scalar NaN boxing, source aliases and repeated destination
reuse. Prepared candidates check first-beat recurrence, rounded return-to-launch
distance, replacement, changed geometry, withdrawal and intervening writes.
The 24-operation chains launch ten clocks apart when the consumer can
capture the rounded return immediately. With four lanes a full FP32
register at VLEN 512 takes four beats. In the two-lane configuration
it requires eight beats. From the third operation on, writes to the
same destination invalidate the prepared read. For eight beats, setup
then takes four clocks and first beats launch twelve clocks apart.
Incomplete producers, mismatched element widths, and longer, masked or restarted
consumers check the dependency fallback. Directed multi-producer cases check
shrinking writers to one register followed by an intermediate-length consumer,
and a consumer reading two destinations through a VRF refresh and rounded
forwarding. At VLEN 512 the younger FP32 producer sends three or four
beats with four lanes, seven or eight with two. The consumer issues
on the older producer's last write except in the eight-beat case,
where the last launch pushes admission back one clock.
The `vec_fp_overlap_reg_v*` configurations build `vec_fp_exec` in
the CPU's `REGISTERED_HAZARD=1` and `PREDECODED_OVERLAP=1` mode, drive the
`i_next_a`/`i_next_b` queue-head interface, and assert both fast and forwarded
admissions. The
`vec_fp_vmu_v*` benches check independent progress and conflicting load/store
masks, plus a scalar read waiting for its FP destination while unrelated FP
work continues. A directed sequence overlaps an NV-raising FMA, a flag-free
broadcast and an OF/NX-raising FMA, checking ordered completion, CSR-pending
coverage and release after drain. Additional directed WAR cases hold loads
targeting either live FP context's read-only source, including an LMUL-4
widening-FMA plus `vfmin.vv` sequence where delayed younger source reads
expose a missing read reservation as corrupted architectural data. These
composed checks run at VLEN 128, 256 and 512. The same models check BF16
widening and multiply-accumulate across multiple registers, including the
launch masks and every destination byte. In addition to the default widths,
`vec_fp_vmu_two_v256` and `vec_fp_vmu_two_v512` require two FP lanes at the
executor. At VLEN 256 and 512, both variants check which read-ahead
path advances. Two lanes use the dedicated reader and four lanes use the
general reader.
The synthesis test `test_vec_fma_normalizing_shift` checks the native Yosys
netlist's stage-9 right-shift amount against signed integer arithmetic for
FP16, FP32 and FP64. It checks a zero head explicitly and proves the clamp
for every head value, including the negative saturation boundary. Run it with
`./scripts/frost.py run pytest tests/test_yosys_equivalence.py -k vec_fma_normalizing_shift -v`.
`vec_fp_estimate16`, `vec_fp_estimate32` and `vec_fp_estimate64` drive
`vec_fp_estimate_multi` back-to-back at one operation per cycle (4-cycle fixed
latency), covering every reciprocal-estimate table index, normal and subnormal
exponent boundaries (including `L=1..3`), mixed-format interleaved `o_fmt`,
special values, flags, all five rounding modes and mid-flight pipeline reset.
`vec_fdivsqrt16`, `vec_fdivsqrt32` and `vec_fdivsqrt64` compare division and
square root against SoftFloat, changing inputs while busy, launching again at
first readiness, resetting on the second return edge and checking a fresh
result at the documented latency.
Run `./scripts/frost.py cocotb vec_fdivsqrt_multi` to exercise the shared
divider locally with mixed FP16, FP32 and FP64 operands. The run checks
operation capture while busy, reset and restart, and compares the result,
format, exception flags and return cycle with the directed and randomized
references.

The `vec_alloc_fault_test_v128/v256/v512` programs exercise vector allocation
exceptions through the full core on BRAM or DDR. Sixteen cases cover integer,
crypto and FP arithmetic, `vmv.x.s`, `vcpop.m`, `vfirst.m` and `vfmv.f.s` under
reset `vill`, nonzero `vstart`, SEW 8 and reserved `frm=5`. Every case checks
its setup and exactly one illegal-instruction trap, including `mcause=2`,
`mtval`, `mepc` and entry `vstart`. A second set queues dependent e8, m8
divides, then produces an FP scalar with `fdiv`. It checks precise traps for
widening, slide and compare instructions with reserved geometry, VS or FS
Off, reserved `frm`, nonzero `vstart` or vill, including cases with `vl=0`.
It checks the destination, restart state, flags and older divide results.
Legal slide and compare controls use the scalar produced by `fdiv`.
BRAM runs again after reset; DDR runs once because its memory persists across
reset. VLEN 256 belongs to the vector-program CI shard.

The `vec_crypto_exec_test_v*` programs run the crypto forms through the core.
They transfer register images through cached memory and check known answers,
partial-group traps, restart, and scalar operands. A `vsetivli`, a
`csrw vstart` or a fault-only-first load that trims vl directly before an
element-group instruction must leave the ROB head judging the new value. The
AES, GHASH and key-schedule forms whose destination group aliases a source
group must match the same instruction on separate copies, with a vector add
directly behind them. The five SM3 and SM4 forms trap with the instruction
word in `mtval` and preserve their destinations at e32, m2, `vl=8`.
An AES round-zero instruction at the same configuration retires and writes
its result. `test_vector_reference.py`
checks the register images on Spike at the three vector lengths. The VLEN 128
and 256 programs run with the other vector programs in CI; VLEN 128 is the only
length with SHA-512 groups across two registers and with element groups too
wide for some legal register groups. The VLEN 512 program is command-line only.

The `vec_unit_offhead_v128`, `vec_unit_offhead_v256` and
`vec_unit_offhead_v512` benches also check an allocation-faulted crypto
instruction's head completion. Its CDB result must survive backpressure and
arrive after older queued execution drains. A divide burst creates queue
pressure: a following arithmetic head waits, while faulted crypto and scalar
heads do not. The faulted instruction must never enter the VIQ. A load that
retires into the second retired descriptor entry, behind a store waiting for
an older load, must hold a younger off-head `vmv.x.s` of its register until
the load writes it; the move must return the loaded value. With translation
on, a store in the second entry, behind a load waiting for an older load to
the same register, must hold the next instruction's page-table walk until the
store's write is acknowledged.

The `vec_crypto_exec_v128`, `vec_crypto_exec_v256` and `vec_crypto_exec_v512`
benches compare carry-less multiply, AES, SHA-2 and GHASH with independent
element and group models. Each pair of runs uses different data at the same
configuration and checks both the register image and completion time.
Every legal group boundary is exercised as both a restart and a tail across
the supported LMUL register groups. Interior boundaries also combine a nonzero
restart with an active body and a tail, including SHA-512 and both carry-less
multiply forms. GHASH and GMUL use distinct registers for zero and field-identity
keys, with nonzero multiplicands and explicit expected products. The benches
check each write address and byte enable: a contained crypto group writes once,
while SHA-512 at VLEN 128 writes two 128-bit beats. For AES `.vs` the bench
checks the key address on the first read and the parked port thereafter.
Unused words, prestart
elements and tails must receive no write enables. The
`vec_crypto_exec_reg_v*` variants repeat these checks with the engine's extra
VRF output register. Every case checks the exact latency for its active
group count, including empty bodies, masked elements and split SHA-512
transfers. `stream_bypass_hazards` exercises dependent AES rounds, initial
key XOR and both key schedules at distance two, including repeated chains.
Pairs also exercise the distance-three and shared taps. Queue tests check
that a low-half key expansion and an older full-width producer can supply
different halves at issue offsets 0, 2 and 4. The executor checks non-split
SHA producers from
distance four through nine and split SHA-512 from eight through eleven.
An alternating `vsha2cl`, `vsha2ch`, `vsha2cl` chain reads the preceding
result at distance four and the other state register at distance eight.
Single SHA-256 groups exercise reset and reuse at each active
cycle. `reset_group_writes` interrupts SHA-512, GHASH, AES and masked
carry-less multiply at every edge of a restarted operation. It checks
the writes visible through the reset edge and immediately reuses the
destination for a broadcast AES round with a fresh key.
The split-engine tests put dependent crypto and ALU operations
immediately after those writes. `stream_bypass_hazards` compares overlapping
AES, GHASH, carry-less multiply and SHA operations with an independent model.
It issues two writes to the same register two clocks apart. When the second
write covers only part of the register, the test checks that a later read uses
the newest value for each part. It also checks dependent split SHA-512
operations issued eight to eleven clocks apart. The direct-VRF case checks the
register image and requires stream readiness to stay low.
The benches build with assertions on, so the engine's element-group bounds and
key-register checks run against every case, and all three run in CI.

The `vec_crypto_irq_test_v*` programs arm a machine-timer interrupt at each
cycle offset from before a crypto instruction to past its last write, so the
interrupt arrives during its service at the ROB head and in each cycle of its
execution in the engine. The handler records `mepc`, vl, vtype and vstart,
saves and overwrites the vector registers, changes vl and vtype, and restores
everything. The registers it saves must be the instruction's sources when
`mepc` is at or before the instruction and its complete result when `mepc` is
after it. The result, vl, vtype and vstart after the handler must equal an
uninterrupted run's. The program checks that run against the AES round-key
XOR or fixed carryless-product and SHA answers, including unchanged tails.
The cases are `vaesz.vs`, `vaesz.vs` directly after
`csrw vstart`, `vclmul.vv`, and `vsha2ms/ch/cl` at e32/m2 and e64/m2.
For each SHA-512 form the simulation monitor requires an accepted timer interrupt
between the two operand beats and between the two result beats at VLEN 128.
Those cases also sweep the observed crossing in reverse order, changing the
probe history to cover read gaps that cached instruction fetch can skip in an
ascending sweep.
At every VLEN it also requires a timer interrupt, an ECALL and a flush while
each SHA form is active at both element widths. The program varies the younger
ECALL distance, including an immediately following ECALL, and compares the
handler snapshot and final result with the uninterrupted run. It additionally
drains older stores with FENCE, then holds an older WFI ahead of each SHA
form, four full-width NOPs and an ECALL.
An adjacent ECALL or a software delay alone cannot guarantee overlap: the short
single-group SHA-256 executor may finish before the younger trap is accepted.
The bench waits until all six younger instructions are allocated and the five
scalar instructions are complete, including the ECALL's exception, before
asserting a globally masked software interrupt to wake WFI. The crypto
instruction performs its usual operand and legality work at the ROB head.
Fetch stalls therefore finish before the crypto
instruction retires; the ready NOPs place ECALL acceptance inside its executor.
The monitor requires this overlap once per form and element width, checks the
faulting PC and cause, and retains every timer, beat-gap and distance-sweep
requirement. The architectural program checks all 156 expected ECALLs. A distant
timer permits standalone execution; a bench timeout rejects a missing software
wake or exceptional completion.
`vec_crypto_irq_gate_v256` runs just these six gated cases for focused checks
and exception mutation controls; it is excluded from the default program shard.
It reads v16
after SHA-256 and v17 after SHA-512 without an intervening vector CSR read.
The VLEN 128 and 256 programs run in a dedicated CI shard split into two
disjoint case masks per width (`vec_crypto_irq_test_v{128,256}_sha512` with
`0x038` and `vec_crypto_irq_test_v{128,256}_aes_sha256` with `0x1c7`, union
`0x1ff`), so all four halves run concurrently across the runner's four cores
while keeping every two-beat, ECALL-gate, and distance-sweep check intact. The
full single-run `vec_crypto_irq_test_v{128,256,512}` targets remain registered
for standalone local runs. The split-engine bench drives `i_crypto_valid` between ALU
producers and dependent ALU/integer consumers, checking all registers after each
burst.

The standalone `vec_crypto_irq_test_v{128,256,512}_grant_{vsha2ms,vsha2ch,vsha2cl,vghsh}`
variants use a separate loop in `grant.c`. Two dependent scalar adds delay
the crypto head until younger integer operations can request both lanes.
Both CDB lanes must be busy while
the crypto result waits on slot 6. The timer sweep covers denied and winning
requests, registered completion, retirement and register writes, then repeats
after ROB tag reuse. A handler reads the vector CSRs and destination and
stores the full active group. The watcher checks both images against the
group reference, along with exactly one retirement and execution per trial.
After a pre-commit trap, the replay must win slot 6 and broadcast its own
completion, including when it gets the original ROB tag. Hart reset clears
the sweep and releases any timer interrupt still forced by the watcher.
The registered variants complete one boot. The watcher requires every
timing phase on each boot, so a changed contention schedule can make a
manual repeat report `undecided`.

The standalone `vec_cfg_recovery_test` runs at VLEN 128. An older `vsetvli`
waits for slot 5 while both CDB lanes are busy. A mispredicted branch between
the two configurations kills the younger `vsetvl` in the multiply-divide shim
across ROB wrap. The registered build gives the older configuration tag 30,
the branch tag 31, and the younger configuration tag 0. Placement depends on
the startup instruction count modulo 32. Fetch slot 2 ignores the bimodal
direction counter (`Slot2BimodalFallback` is 0). TAGE can predict the branch
taken after a random startup match or training, so the simulation masks TAGE
metadata for the branch's fetch window. The watcher checks the tags and the
fall-through prediction at allocation and reports `undecided` if either
precondition fails. After hart reset, the watcher collects fresh coverage. It
requires one broadcast, retirement and CSR update, then reuse of the discarded
tag by the correct-path consumer. The program checks both destinations, the
consumer, `vl`, `vtype`, `vstart` and VS Dirty.

The `vec_device_shield_test_v*` programs drain the operand loads and warm
the trap entry before arming a timer in the instruction sequence that fills
the vector issue queue. One `vdivu.vv` at e8/m8 runs while six dependent
divides queue behind it. The sequence ends with a FIFO0 push or pop followed
by a four-byte branch that holds the interrupt resume PC. The handler
advances past the branch. The program checks FIFO0 and every quotient
element. The monitor checks all seven queue admissions, issues and
completions per phase. It requires six waiting divides and a busy engine
at FIFO retirement, first handler retirement and first handler CSR
retirement. The six entries reach the pressure threshold because the commit
pipeline reserves two slots. Each timer trap coincides with interrupt
arming, with the first handler instruction and CSR retiring within 256
cycles. The interrupt can become pending after the device read shield
clears. `device_shield_test` and `device_shield_stall_probe` exercise
deferral while the shield is active.
CI runs VLEN 256. VLEN 128 and 512 are also registered. This
command forwards the build flag into the image to make all seven divides long.

```bash
EXTRA_CFLAGS=-DVDS_LONG_DIVIDES=7 ./scripts/frost.py cocotb vec_device_shield_test_v256
```

`vec_csr_order_test_v*` checks results after queued saturation,
FP divide by zero, a restarted whole-register move and configuration.
It covers `vxsat`, `vcsr`, `fflags`, `fcsr`, `mstatus` and `sstatus` FS/VS/SD,
`vstart`, `vl`, `vtype`, `vxrm` and `frm`, including independent CSR accesses
across vector completion, write-after-write clears, fractional multiply and
narrowing saturation, and snapshots of both rounding modes. The status
transition check begins Clean and uses only unrelated status-bit writes.
An e8, m8 add at VLMAX saturates only on its final element. The program checks
the immediate CSR reads and clear, the flag at ecall entry, and the clear flag
after a counted branch misprediction discards the add.
A masked FP narrowing conversion raises NX at its last active element.
An immediate `csrrw` returns the seeded flags with NX and clears `fflags`
for the following read. A control masks every inexact input.
CI runs VLEN 256. The [ordering and writer
audit](../docs/vector-retirement.md) explains which effects require a wait.

### Vector memory context turnaround

The build option `FROST_VEC_FAST_TURN` lets the vector memory unit
[free a load's registers and reuse a context one cycle sooner](../hw/rtl/cpu_and_mem/cpu/vector/README.md#faster-memory-context-turnaround).
The default is one, and the runner accepts only an explicit zero or one. CI
runs the default. These selectors cover the option at VLEN 128, 256 and 512:

* `vec_vmu_fast_turn_v*` set the module parameter and run every test of the
  memory unit's bench.
* `vec_unit_memorder_v*`, `vec_unit_offhead_v*`, `vec_fp_vmu_v*` and the
  programs take the build option. For example, run
  `FROST_VEC_FAST_TURN=1 ./scripts/frost.py cocotb vec_unit_memorder_v256`.

Four tests read the setting from the design and check in which cycle a waiting
instruction starts. `test_load_replacement_beside_partial_write` checks whether
a new load takes the completing context on the same edge.
`memory_hazards` checks when an FP instruction can start behind a
single load. `test_load_drains_with_store` makes a load and a store request
completion on the same edge. The store wins. With the option on, the
waiting add must still issue in the cycle after the load's last register write.
`test_load_reuses_released_register` puts a second load of the same register
behind that load. With the option on, the replacement must start one cycle
after the first load writes, while the store reports completion and the
first load is still live. The stimulus leaves the older posted-store record
occupied and times the other store's last reply to hit the collision.

### Vector profile checks

The `test-verilator` CI matrix runs `vec_arch_test_v128` and
`vec_arch_test_v256` in the BRAM **Real Programs (Vector profile checks)**
shard. Its BRAM and DDR **Real Programs (Vector crypto interrupts)** shards
run both interrupt case masks at each width and compare the computed crypto
results with the firmware's known answers. The profiles reuse the crypto
interrupt program with BRAM code and signature storage and vector operands
in cached DDR. Both builds seed all three 16-word input images once before
running their checks. The signature oracle reconstructs the first eight words
of each image for the two-group restart cases. To replay one width locally,
run the corresponding command.

```bash
./scripts/frost.py cocotb vec_arch_test_v256
./scripts/frost.py cocotb vec_arch_test_v128
```

The first selects the advertised X3 vector parameters and 1 GiB DDR aperture.
The second changes VLEN to 128 for cross-register groups. The program
records all of `misa`, `vlenb` and LMUL=1 VLMAX for e8/e16/e32/e64.
Both profiles require `misa=0x800000000034112f` for RV64 IMAFDC, B, S, U
and V with H clear. A build with the custom profiling counters must
add just the X bit. The X3 checker requires 32 bytes and capacities
32/16/8/4. It checks the Zvl32b, Zvl64b, Zvl128b and Zvl256b lower
bounds independently.
Fast Python tests in `test_arch_compliance.py` supply smaller-width
fixtures and corrupt individual capacities and signature words.

Each profile run requires 16 results checked against the vector unit benches'
Python models and scalar bit operations. Fast Python reconstructs the operands
from the firmware seed, generator and image layout and compares them with the
oracle. It also compares the firmware's fixed CLMUL and SHA-2 answers with the
oracle's active result words and checks that the CI shards select both profile
widths and all four ordinary interrupt slices. Zvkn functional coverage
requires AES, ANDN, ROR and SHA-256 and SHA-512 MS, CH and CL together.
Zvknc adds CLMUL and CLMULH. Zvkng adds GHASH and GMUL. Whole-core Zvkt
timing remains separate. These are FROST companions outside both pinned ISA
suites.

For SHA-512, the independent comparisons include the uninterrupted images
used by the timer and younger ECALL sweeps, at 256/m1 and 128/m2.
All three forms check a short group, unaligned restart and both destination
overlaps with exact trap state and preserved data. At 128, e64/m1 must
also trap with vl=0. Each form checks an empty restart and doubles LMUL
for an active restart at element four with an untouched prefix. The
program checks vstart, vcsr and floating-point flags. The timer monitor
requires interrupt, ECALL and flush events per form and both beat gaps
at 128. The ordinary interrupt entries keep their original m2 geometries.

### `test_riscv_torture.py`

Runs a committed corpus of random RV64IMAFDC programs. A full run requires
one Spike reference per source and rejects orphan references. A selected
case with no reference fails. Generation keeps the old pairs if compilation
or Spike fails.
Each UART capture must contain one full signature followed by the pass
marker. The runner compares the signature with the program's Spike reference.
The runner fails a case on a failure marker or timeout.
In adapted raw assembly, `RVTEST_PASS` and `j _torture_test_end` enter
the signature footer. An `ecall` succeeds only with full-width `a7 == 93`
and `a0 == 0`. Use an explicit success marker for unconditional completion
in older inputs. `RVTEST_FAIL` and `RVTEST_CODE_END` enter the failure
footer. Execution that falls through the accepted code enters the failure
footer. The adapter checks the generator's section and
result-word forms, and allows instruction statements in `.text`.
Behind its labels, a statement may contain letters, digits, blanks and
`_ . $ , ( ) + -`. The adapter reports rejected preprocessor lines,
continuations, statements and unsupported directive names with their
line numbers.

```bash
./scripts/frost.py run python3 tests/test_riscv_torture.py --all
./scripts/frost.py run python3 tests/test_riscv_torture.py --test test_001
./scripts/frost.py run python3 tests/test_riscv_torture.py --all --mem-config ddr --paged
```

`bram` is the default tier. `--paged` requires DDR and runs in S-mode
under Sv39. A load at `0x18000` must read a marker at `0x80018000` despite
zero at the physical BRAM address. The program and devices stay identity
mapped and the probe runs before register initialization, so all tiers use
the same Spike reference.

Each UART signature contains 387 little-endian 32-bit words. Words 0–63
hold GPRs, including the original `x5`, and 64–127 hold FPRs. Only `sp`,
`gp`, `x30` and `x31` are excluded as layout-dependent addresses. Word 128
holds the final FCSR. Words 129 and 130 check clean flags after exact
division and a sticky divide-by-zero flag after a fused operation.
Words 131–386 hold the 1 KiB block named `_torture_data`. They are zero when the input lacks that symbol.

To regenerate the corpus and references with the pinned compiler and Spike
(the committed corpus uses seed 20260803):

```bash
./scripts/frost.py run python3 sw/apps/riscv_torture/generate_tests.py --generate --count 20 --seed 20260803
```

### `test_testrig.py`

Runs [TestRIG](../verif/testrig/README.md): QuickCheckVEngine sends random
instruction sequences to the Sail RISC-V model and to the simulated SoC over
RVFI-DII and compares each retired instruction's destination register, store,
next PC, trap, and privilege mode. The `rvfi_dii` entry of the test registry
builds the SoC with the simulation-only injection harness, and the image
provides Sail and the engine. The reference requires the default hybrid
RVY core. The RVFI platform stores tags alongside DDR data in both the
injected and real-memory configurations. The entire DDR aperture is addressable.
DII disables fast-BTB steering, masks backing-BTB hits, ITTAGE hits and cold
returns in PD, and omits the cached instruction provider. Bimodal and tagged
direction predictions can still redirect through PD. These comparisons
check retirement and recovery. The separate
`rvfi_memory` cocotb entry runs the same timer alias and interrupt program as
`clint_test` from real DDR in the fixture, with prediction enabled. It
requires the selected 64-line direct provider, nonzero cached fills and
hits, and reports provider and L1I geometry.
`rvfi_memory_l1i32` repeats that check with a 32 KiB L1I. Both smoke
configurations use a 4 KiB L1D and 16 KiB shared cache to limit setup cost.
They force full VPI visibility to inspect fixture geometry and fetch activity.
Both also use JTAG to patch the upper word and then both words of a BRAM
doubleword through an Sv39 NC leaf. A physical read and single steps check
the data and the instruction mirror. A program buffer that stores into
itself checks the debug module's copy.
The fixture keeps response-error reporting disabled; production provider and
memory-error benches cover that policy.

`presenter_mixed_page_word1` runs an Sv39 program on the real-memory fixture.
`hart_mixed_page_word1` runs the same image on the production hart. Both
check split instruction bytes in each direction between BRAM and DDR and
count eight iterations of each same-page loop at a mixed boundary. When the
final NOP crosses into the next page, translation and instruction delivery
wait for that page, including a direct exit that did not revisit the loop
branch. Each configuration runs once on the BRAM axis of CI with a fixed
DDR driver.
`split_fetch_stall_test` crosses the same kind of boundary with a full fetch
queue, which makes F0 launch the page's last window after both of its replies
have arrived. Unless redirected, each split launch must be accepted by its
registered F1 owner or refetched at the same PC. The bench exercises both
directions and counts single-owner F1 bypasses after live F0 valid drops.
It checks that each fence-class flush suppresses both live delivery and
the registered owner's bypass on the flush cycle.
Simulation assertions in `frost_hart.sv` check the six core-level assumptions
of `fetch_owner_lead` outside reset in every simulation of the full hart that
runs with assertions.

```bash
./scripts/frost.py run make -C tests clean
./scripts/frost.py run python3 tests/test_testrig.py
./scripts/frost.py run python3 tests/test_testrig.py --include '^(mem|pte)$' --tests 500
./scripts/frost.py run python3 tests/test_testrig.py --trace verif/testrig/traces/access_fault_tval.S
./scripts/frost.py run python3 tests/test_testrig.py --trace-dir verif/testrig/traces
./scripts/frost.py run python3 tests/test_testrig.py --sscofpmf
./scripts/frost.py run python3 tests/test_testrig.py --capabilities 20 --seed 42
./scripts/frost.py run python3 tests/test_testrig.py --crypto 50
./scripts/frost.py run python3 tests/test_testrig.py --vector 12 \
  --vector-source-widths --vector-directed --seed 42 --vlen 256
./scripts/frost.py run python3 tests/test_testrig.py --atomics 200
./scripts/frost.py run python3 tests/test_testrig.py --fp-ext 60 --test-length 250
./scripts/frost.py run python3 tests/test_testrig.py --zcb 50
./scripts/frost.py run python3 tests/test_testrig.py --misaligned
./scripts/frost.py run python3 tests/test_testrig.py --page-transitions
./scripts/frost.py run python3 tests/test_testrig.py --page-transition-controls
./scripts/frost.py run python3 tests/test_testrig.py --wfi
```

`--vector N` replays generated vector traces from `verif/testrig/vector.py`
with both implementations configured for `--vlen` (128, 256 or 512) and
advertising `misa.V=1`.
`--vector-source-widths` includes the directed integer, FP and memory
source-width traces. `--vector-directed` includes the `misa.V`, vector CSR,
scalar-result, fractional LMUL, base FP, `fli.h`, fused multiply-add, FP comparison,
FP conversion, cached DDR load and store, misaligned DDR, unit-stride memory, strided memory,
indexed memory, fault-only-first load, nonzero-`vstart` resumption, uncached memory,
scalar NC/IO ordering behind cached vector stores, vector PTE publication before
translated loads without a fence, page translation reuse, posted-store ordering,
integer comparison,
widening and narrowing integer, fixed-point, single-width FP, whole-register
memory, widening FP, permute, reduction, carry/borrow, mask-register,
integer multiply-add and integer scalar/merge traces. `--vector-segments`
replays the five seeded generated segment traces from
`verif/testrig/vector_segments.py` (generated at CI time with SHA-256
digests pinned in `tests/test_testrig_vector.py`) alongside
`verif/testrig/vector_segment.S`, covering all 252 base-V segment loads
and stores across `nf = 2..8` and 8/16/32/64-bit widths independent of
`SEW`. `--vector-ext` replays all eight directed RVA23 vector extension
traces (`vector_zvfhmin.S`, `vector_zvbb.S`, `vector_zvbc_zvkned_zvkg.S`,
`vector_zvknhb.S`, `vector_zvfh_arith_fma.S`, `vector_zvfh_cmp_misc_red.S`,
`vector_zvfh_widen.S` and `vector_zvfh_cvt.S`), covering all thirty-seven
non-base-V encoding slots and all 101 FP16 operating modes.
The vector store traces check traps or verify stored bytes. Posted-store
ordering traces let the next memory operation run before checking the
bytes. In the atomic case the AMO and LR results expose the original words,
and scalar loads check final contents after the AMO and SC. CI compares the
`core`, `segment` and `ext` shards at each length.
The VLEN 128 shards inject one incorrect value in each control replay and
require TestRIG to report each mismatch.

`--atomics` replays random A-extension tests from `verif/testrig/atomics.py`
in place of the engine's templates, from a seed the runner prints. A mismatch
is shrunk by default to a short counterexample
in `tests/testrig_failures/`, which `--trace` replays; the logs and the
engine's coverage table go to `tests/testrig_logs/`. The pytest entry point
replays the saved counterexamples and directed cases in
`verif/testrig/traces/`. The
[scalar bit-manipulation trace](../verif/testrig/traces/bitmanip_conditional.S)
also specifies each register result explicitly. It covers RV64 Zba, Zbb,
Zbs and Zicond, packing, per-byte reversal and crossbar permutations.
The conditional operations alias a source with the destination and
distinguish a high-half condition from zero.
`--misaligned` replays five directed traces from `verif/testrig/misaligned.py`
covering hardware misaligned loads and stores in cached DDR across every width,
misaligned offset, and 8-byte, 32-byte, 64-byte, and 4 KiB page boundary,
second-page faults, and region misaligned traps.
`--page-transitions` replays four directed Sv39 traces that remap, refuse and
restore translations already in use, and checks every reply on both sides
against expected values. `--page-transition-controls` alters one reply in each
of five copies and passes only if every one is rejected. See
[Page transitions](../verif/testrig/README.md#page-transitions).
`--wfi` replays directed wait, wake, and trap cases with a simulation-only
wake timeout and compares them with Sail's normalised WFI replies. See the
[WFI checks and limits](../verif/testrig/README.md#wfi).
Each successful session ends with `TestRIG PASS: compared <traces> traces
and <instructions> instructions`, followed by the required minimum counts
and log directory. The runner counts instruction requests and both peers'
RVFI replies, excluding version negotiation, halt tokens, and the reset
preamble. Completed QuickCheck size-zero cases count as traces; the session
must compare at least one instruction. The engine's output is saved in
`tests/testrig_logs/engine.log`.
Non-halt execution packets count with either value of the RVFI `valid` byte,
matching the engine's use of the received records.

An empty run fails with a nonzero exit status and a `TestRIG FAIL` line
stating the expected and actual work. Missing directories, directories
without `.S` files, instruction-free replay files, empty template selections,
short generator output, and missing instruction replies fail. All explicit
counts and instruction limits must be positive. Replay requires every input
instruction and every requested trace; generated runs require the requested
tests per selected template. Paths in the examples above resolve from the
repository root. A direct invocation from `tests/` uses
`python3 test_testrig.py --trace-dir ../verif/testrig/traces`.

The reference memory map includes the MMIO, APLIC and full 2 MiB IMSIC
windows, backed by the injection harness's device RAM. Their aligned loads
and stores succeed; AMOs, LR and SC fault. The saved IMSIC trace checks an
aligned doubleword load inside that window.

### `test_run_yosys.py`

The synthesis command and `slang_frontend.py --top` select RVY with
Zyhybrid by default. Set `FROST_RVY=0` to omit both defines. When
`FROST_DDR_CAPACITY_LOG2_BYTES` selects more than 2 GiB, synthesis with RVY
also sets `FROST_RVY_EXTERNAL_TAGS=1`, because the internal tag table serves at
most 2 GiB. The module defaults describe that table, so Yosys then elaborates
each module only with the parameters that the design sets. The Slang matrix
without `--top` checks the views recorded for each case.

Synthesizes `platform_top` (the CPU tile, SoC memory system, and NIC, from
`hw/rtl/frost.f`) with portable coarse synthesis (`generic`) and with full
Xilinx UltraScale+ synthesis. Both fail on unresolved modules or latches.
sv2v converts the NIC, MAC, PCS and BF16 matrix pair sources for Yosys
first. In `vec_matrix_bf16_pair`, native field selects on indexed arrays
of packed structs would otherwise leave both lanes' product metadata
undriven. A focused `check -assert` covers the pair after conversion. Generic
synthesis does not check device mapping or timing. Each Xilinx synthesis run
has a three-hour timeout, which `FROST_YOSYS_XILINX_TIMEOUT_SEC` overrides; CI
gives each partition two hours.

Pytest runs the Xilinx target in partitions, `test_xilinx_partition[<name>]`,
each with its own pass marker. Yosys's LUT mapping (`abc9`) spends time on
every module, and that time grows with the size of the design it runs on; a
partition keeps that design small. Each partition elaborates the whole design
from `platform_top`, so every module has its full-chip parameters, then
synthesizes its root module and everything below it, with the roots of the
other partitions as black boxes. `synth_xilinx` maps each module on its own
(it does not flatten the design), so a module goes through the same steps as
in one run of the whole target. Its netlist can still differ a little: the
top of a partition gets I/O buffers, global clock buffers follow the clock
loads that synthesis sees, and ABC's choice of LUTs follows the order of the
netlist, which depends on the names synthesis generates across the design. A
root other than `platform_top` must elaborate to exactly one module, or its
partition fails. `XILINX_PARTITIONS` lists them:

| Partition | Root | Synthesizes |
| --- | --- | --- |
| `top` | `platform_top` | `platform_top`, `soc_top` without the NIC, and `cpu_top` and `frost_hart` without the roots below |
| `nic_engine` | `nic_engine` | The core-domain NIC engine (CSRs, IRQs, RX/TX DMA engines, AXI bridges) |
| `nic_mac` | `nic_mac_10g` | The 10GBASE-R MAC/PCS and its CDC crossing shell |
| `cluster_memory` | `frost_cluster_memory` | The coherence home, prefetch agent and CPU memory fabric |
| `hart_cache` | `coherent_hart_cache` | The hart's instruction cache and L1 data cache |
| `core` | `cpu_ooo` | The core without its out-of-order back end |
| `core_backend` | `tomasulo_wrapper` | The back end: reservation stations, reorder buffer, load and store queues, register alias table and functional units |

Every module below `platform_top` is mapped by the partition of the nearest
root above it. The fast check `test_xilinx_partitions_cover_the_design`
builds each partition's script without running Yosys and checks that
together they read every source of the whole target's script, that each is
that script with only its partition's commands after elaboration, and that a
module is a black box only where it is the root of another partition, so no
module is a black box in every partition.
`test_xilinx_partition_gaps_are_found` checks that the same function reports
a source that no partition reads, a module that no partition maps, and scripts
that break these rules. The synthesis test
`test_every_module_maps_in_a_xilinx_partition` elaborates the design once and
checks with Yosys that the modules the partitions map are together every
module of the elaboration, and that each partition maps a module that no
other one does. `test_synthesis_jobs_select_each_test_once` checks that CI's
synthesis jobs run each synthesis test once; a partition added to
`XILINX_PARTITIONS` also goes into the `pytest_filter` of one of those jobs.

```bash
./scripts/frost.py synthesis                    # both targets, each in one run
./scripts/frost.py synthesis --target generic   # portable synthesis only
./scripts/frost.py synthesis --partition core   # one Xilinx partition
```

`test_read_verilog_element_selects`, also marked `synthesis`, elaborates
small modules with Yosys's own SystemVerilog reader (`read_verilog`) and with
yosys-slang and proves the two netlists equal with a SAT miter: element
selects of packed arrays declared at module scope or in a function, of a
multidimensional array in a generate block used only in port connections,
and of a flat vector in a generate block selected with one part-select per
element. It also checks forms `read_verilog` reads wrongly: an element
select of a multidimensional packed array declared in a generate block and
assigned there can stop with an error, and when the array's type is a
typedef the select can become a bit select of the flattened vector. The fast
check `test_rtl_generate_blocks_have_no_multidimensional_packed_arrays` reads
the text of `hw/rtl` and flags each declaration in a generate block with two
or more packed dimensions, counting those of a typedef declared in the same
file or in a package that the file imports or names, or with a named type
and packed dimensions of its own. It matches source text and is not a full
SystemVerilog parser.

Yosys 0.70 can also reject a multidimensional packed local in an unnamed
procedural block. The integer executor declares its three multiply operand
views at module scope.
Fast Python Tests runs `test_yosys_native_read.py` in the project image.
It uses `read_verilog -sv -DSYNTHESIS` to read the two vector executors,
their direct execution units and selected SoC modules outside the default
platform hierarchy. Its source check covers ungrouped unary operators before
literal, named and common expression widths. Group the cast first, as in
`~(Bits'(1))`, so the native reader complements the mask. It can otherwise
complement the width. The source check also guards against arrays of packed
structs or unions in the vector issue queue, FP executor and FP sum pipeline.
Packed words retain the full entry width and depth when indexed. The reader
can collapse an array of packed structs into a single entry and treat a
field write as an assignment to an implicit one-bit wire.

The `synthesis` test `test_register_alias_table_checkpoint_epoch_reads`
bounds the number of indexed reads of the ROB generation vector. Checkpoints
save the vector once for both integer and floating-point mappings.

The `synthesis` test `test_vec_clmul_lane_lut_budget` maps the isolated
carry-less multiplier with `synth_xilinx`. Its LUT budget allows mapping
variation around the nine small partial products and their XOR trees.

The `synthesis` test `test_lq_sq_exclusion_lut_budget` maps the comparison
of eight loads against sixteen stores. The limit includes its reductions
and catches replication of a full address table for each load.

`test_vec_sha2_group_lut_budget` maps the direct-input SHA-2 group and
bounds the cost of the round and message schedule logic. Short sums
can stop at the first or second carry-save stage.

`test_vec_div_lane_carry4_budget` limits the mapped carry chains in
the radix-4 divider. The first two trial adders also prepare the
power-of-two mask and the triple divisor.

Two `synthesis` tests check area in the vector integer lane.
`test_vec_int_lane_result_mux` limits the number of full-width choices
after Yosys merges identical result arms. `test_vec_int_lane_lut_budget`
maps the isolated lane with `synth_xilinx` and checks that the LUT count
stays within the budget for one shared shifter.

`test_vec_fp_sum_flat_words` checks the packed dimension of the sum
queue that Vivado needs for RAM inference. At both FP lane counts,
`test_vec_fp_sum_beat_ram` checks that Yosys sees a single memory
marked for distributed RAM with a whole-beat asynchronous read and
a synchronous write.

`test_completion_dispatch_storage` checks the 24-slot completion table
with delayed D data. Four 72-bit distributed memories hold 64 data and
8 mask bits each, with one read at dispatch and one write per bank.

`test_nic_byte_buffer_paths` checks the eight single-read, single-write byte
banks in the transmit header and the logic feeding the receive window
and DMA write data registers. The oldest receive beat comes from a
dedicated register. An empty request slot samples DMA write data while
the admission checks decide whether to set its valid bit.

`test_local_response_inputs` checks that the local response data register
uses the registered read source and leaves the device handshakes to
the controller.

`test_cache_flash_valid_storage` checks that the 64 KiB instruction
cache stores its per-way valid bits in one distributed memory. One
read supplies the lookup and the other preserves the untouched bits
of a row during an update.

`test_coherent_l0_flags_lut_budget` maps the 512-entry valid update
logic. Its LUT limit allows for the grouped fill and the final store
choice while checking for duplicated invalidation logic.

The multiply lane check `test_vec_mul_lane_byte_dsps` verifies that the
DSP inference attribute reaches every byte product.

`test_vec_engine_byte_enables` and `test_axi_bridge_read_ids`, also marked
`synthesis`, evaluate two selects of the design whose index is computed from
a loop variable. A size cast keeps the sign of its operand, so an index cast
from an `int` is negative once its top bit is set, and the select is out of
range and reads `x`. Verilator has no `x` and wraps the index, so simulation
does not show the difference. Both tests elaborate the real module with
`read_verilog` and with yosys-slang and evaluate it in Yosys, which keeps
`x`. The first checks the vector engine's byte write enables at VLEN 128, 256
and 512 for each element width. The second checks the line ID that a DMA
read takes in the AXI bridge, for every set of busy IDs and every starting
ID:

```bash
./scripts/frost.py run pytest tests/test_run_yosys.py -k "byte_enables or read_ids" -v
```

The fast check `test_vector_rtl_has_no_whole_unpacked_array_assignments`
requires explicit element copies in the vector unit, including every
unpacked dimension of a subarray. Native `read_verilog` rejects assignments
such as `pm[0] <= m_comb` when `pm` has two unpacked dimensions. The check
recognizes dimensions written on declarations, including comma-separated
names, and checks both sides of blocking, nonblocking and continuous
assignments. It ignores comments and strings; dimensions hidden in unpacked
typedefs are outside this source-text check. Its regression cases include
the multiplier's operand and product pipeline copies and their element-wise
replacements.

The standalone Ethernet MAC/PCS has its own
[simulation and synthesis checks](net10g/README.md).

### `test_yosys_equivalence.py`

The Generic and checks synthesis shard compares the portable flow
(`read_verilog`, with sv2v for the NIC, MAC and BF16 pair) with `read_slang` on
the generic `SYNTHESIS` view of `hw/rtl/frost.f`. The native read defers
elaboration to `hierarchy`, which builds the reachable parameterizations.
The eager read in `test_run_yosys.py` covers modules outside that hierarchy
and the defaults of modules instantiated with parameter overrides.
Both frontends elaborate the default `platform_top`. Before loading the cuts,
each case checks both elaboration logs for their respective Verilog-2005 and
SLANG frontend execution headers. The cases cover `soc_top`, `tage_history`,
`dmmu`, `branch_jump_unit`, `axi_mux`, `fetch_btb_2w`, `lq_coherence_port`, `store_queue`,
`coherence_home_completions`, `cpu_ooo`, `coherence_l1d`, `load_queue`, and
`coherence_home`. Each case selects an instance from that hierarchy to
use its elaborated parameters. The comparison includes the selected module's
logic and its connections to direct children. Child outputs become shared
inputs and child inputs become compared outputs. Slang uses typed black
boxes for the image-loading children `axi_behavioral_memory`,
`imem_predecode`, and `tdp_bram_dc_byte_en`.

Yosys maps the selected module's memories to registers and read/write logic
with `memory_map -keepdc`. Out-of-range read addresses use undefined data
where mapping leaves undriven branches. A SAT miter checks observable outputs
and next-state data for arbitrary defined inputs and matching register and
memory contents. Defined bits in the slang reference must match. Its
undefined bits are don't-cares. The proof checks the initialization of each
paired bit. Uninitialized contents start from arbitrary matching values.
The miter compares clock and asynchronous reset controls. Synchronous
reset is part of the next-state logic, with reset inputs left free.
Unpaired flop bits are independent arbitrary inputs to the two models.
The same output and paired next-state checks must hold for every value of
those bits. Yosys encodes the undefined-bit checks with `xprop` before
ABC reduces the Boolean miter and SAT verifies the assertion.

The banked scalar `fetch_btb_2w.btb_valid` array needs an explicit state
alias: `read_verilog` maps it to 256 scalar words, while slang maps it to
two 128-bit words. For its ascending unpacked dimensions, native word
`bank * 128 + entry` corresponds to slang word `bank`, bit `127 - entry`.
The test derives the entry count from the mapped words and adds a public
wire in common bank/entry order, checking that every bit is distinct flop
state. This pairs all 256 valid bits and compares their initialization,
controls and next-state functions without changing either circuit or
constraining the inputs. Small banked-memory cases verify this mapping with
asymmetric initialization and require failures for changed bank/row reads,
write data, reset values and initial contents.

```bash
./scripts/frost.py run pytest tests/test_yosys_equivalence.py -m synthesis -v
```

The runner writes the Yosys scripts, complete logs and any SAT witness to
the pytest temporary directory. Set `FROST_YOSYS_EQUIV_DIR` to an empty
directory to keep the files at a chosen path. CI uploads the scripts, logs
and witnesses from the generic shard. Each frontend has 900 seconds to
elaborate. Each memory lowering has 180 seconds and each proof has 420 seconds.

### Automatic frontend equivalence

The separate [frontend equivalence workflow](../.github/workflows/yosys-equivalence.yml)
compares `read_verilog -sv` and `read_slang` before technology mapping. It
runs on `main` after the `CI` workflow finishes (whether `CI` passed or failed,
but not if `CI` was cancelled), for pull requests labeled `run-ci`, and for manual
dispatches. A separate [weekly workflow](../.github/workflows/yosys-equivalence-weekly.yml)
starts the complete pass every Sunday at 04:23 UTC. Main runs
triggered after `CI` check out the `CI` run's commit and compare against the
last passing `main` commit cached by the workflow (or select the complete
inventory if no passing ancestor is cached); pull requests compare against their
base's merge ancestor. The checker selects touched modules, their descendants
and integration ancestors, including every elaborated parameter variant.
Package, interface, include, filelist, ASIC configuration, image, reader,
shared helper and comparison workflow changes select all five views.
RTL sources absent from a view select its complete inventory. Manual and
scheduled runs always select the complete inventory. Before exporting the
matrix the workflow checks each inventory and both reader outputs and
recomputes the selection. A main baseline can advance after successful
comparisons or a verified `no-relevant-change` decision against a specific
ancestor, such as a documentation-only change. A skipped comparison
cannot satisfy a nonempty plan.

On `main`, CI-triggered and manual runs share one queue: a started run finishes
and at most one waiting run stays queued behind it. A newer pending run replaces
the older pending run. Cancelled CI events
skip in separate groups without displacing waiting main work. Pull requests
keep one run per label and cancel earlier runs on the same label.

All ordinary runs then share one repository-wide execution group, independent
of branch, pull-request number, label or manual ref. A runner-free calling job
holds that group for the entire [reusable pipeline](../.github/workflows/yosys-equivalence-run.yml):
image build, preparation, proof matrix, image cleanup and baseline recording.
Only one ordinary pipeline executes at a time, with `max-parallel: 6` across
its proof views.
The weekly workflow holds a separate execution group and uses
`max-parallel: 2`. Its scheduled passes cannot be displaced by ordinary traffic.
Setup, cleanup and recording are serial before and after each matrix. Total
frontend usage is at most six plus two runners in every combination of phases,
leaving twelve of the twenty standard runners available for other workflows.
Additional pull requests and manual runs wait without occupying runners.

GitHub supports [concurrency on reusable-workflow calling jobs](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#supported-keywords-for-jobs-that-call-a-reusable-workflow).
Both execution groups use [concurrency `queue: max` with cancellation disabled](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency):
one active pipeline and up to 100 pending entries, without replacing older
pending entries. Arrivals beyond that platform limit are cancelled. Ordinary
traffic cannot consume the weekly queue. The main and pull-request policies
above still apply outside the ordinary execution group.

Two weekly slots preserve six for ordinary work while keeping the combined
limit at eight. On 2026-12-12,
[run 48935664500](https://github.com/twosigma/frost/actions/runs/48935664500)
used 34.82 runner-hours over 8.01 h elapsed on the ordinary queue. Under the
previous limits, 96 ordinary equivalence attempts reached 180 s and 32
word-level SAT attempts reached 600 s. If all of them use the full increase,
the extra allowance is `96 * (400 - 180) + 32 * (1260 - 600) = 42,240 s`,
or 11.73 runner-hours. Using the observed cutoff elapsed times gives 42,231 s.
Holding the workload, shard packing and other costs fixed gives a reference
ceiling of about 46.55 runner-hours.

Use actual job durations and queue wall time from the next complete hosted
pass to update the forecast. Estimates after admission to an execution group
assume its runner slots are available. Earlier queued work and contention
from other workflows add wait time. Nine of thirteen sampled main commit runs
selected the complete pass. The latest three CI-triggered runs in that sample
lacked a valid baseline. A docs-only selection with a valid baseline costs
about 0.065 runner-hours and 3.9 minutes after admission.
The marker and cleanup jobs each have an unmeasured ten-second forecast allowance.

The 1.7 GB `frontend-frost-image` has 35-day retention, covering GitHub's
[maximum workflow lifetime, including waits](https://docs.github.com/en/actions/reference/limits).
An image-job preflight rejects a repository retention limit below 35 days;
otherwise the upload action would shorten the requested retention. The
`cleanup` job depends on image build, preparation and the entire proof matrix,
with `always()` conditions for failures and cancellations. The passing-commit
marker requires successful cleanup. Cleanup removes the image after the last
consumer, while still holding the execution gate. Normal storage therefore
contains at most the two active pipelines'
images (about 3.4 GB), without accumulating images from completed daily runs.

Cleanup uses a [pinned deletion action](https://github.com/GeekyEggo/delete-artifact/blob/176a747ab7e287e3ff4787bf8a148716375ca118/src/index.ts)
that reads no `token` input. The job has no repository token permissions
(`permissions: {}`). Its artifact client uses
the current run's runtime credentials; `useGlob: false` selects only the literal
`frontend-frost-image` name. It cannot select another run or delete the selection,
elaborations or proof evidence. Deletion errors fail cleanup. If a forced stop
or service failure prevents cleanup, the 35-day expiry is the fallback.
After cleanup, use **Re-run all jobs** to build a new image; rerunning only failed
shards cannot restore a deleted image. The smaller design/selection artifacts
and proof evidence retain their existing seven-day policy.

`tests/yosys_slang_equiv.py` elaborates `platform_top` twice for each view:

| View | Defines and top parameters |
| --- | --- |
| Generic synthesis | `SYNTHESIS`, default parameters |
| Widest synthesis aperture | Generic view with `FROST_DDR_CAPACITY_LOG2_BYTES=37`, the aperture of the PA-width synthesis job |
| Xilinx synthesis | `SYNTHESIS`, `FROST_XILINX_PRIMS`, `ENABLE_CACHED_TIER=1`, `USE_BEHAVIORAL_DDR=0` |
| ASIC synthesis | `SYNTHESIS`, `FROST_SRAM_MACROS`, `ENABLE_CACHED_TIER=1`, `USE_BEHAVIORAL_DDR=0`, `L2_CACHE_BYTES=262144`, `MEM_SIZE_BYTES=262144`, `MAC_CLOCKS_SHARED=0`, `RAW_LOOPBACK=0` |
| Vector synthesis | `SYNTHESIS`, `VECTOR=1`, `VLEN=256`; includes one shared FP16, FP32 and FP64 multiply-add pipeline (`vec_fd_fma`) per vector lane |

Both readers see `YOSYS`, as native `read_verilog` defines it implicitly.
The native path uses the production sv2v conversion for the NIC, MAC and
BF16 matrix pair. The conversion receives `SYNTHESIS` and the view's defines, without `YOSYS`.
Slang reads their original SystemVerilog with `YOSYS` defined. Native Xilinx
reads use Yosys's primitive library as opaque cells; slang uses the typed
interfaces. SRAM macro pins come from the ASIC flow's Liberty files for both readers; their
behavioral simulation models are excluded. Each opaque cell's
effective parameters, including LUT initialization, must agree on every
instance. Slang receives an explicit
`string'` conversion only at the three RAM wrappers' `$readmemh` filename
arguments: its importer rejects their packed filename parameters without
that conversion. The initial blocks and circuit expressions remain in the
comparison. Source line directives preserve the original file identities.
Relative source paths in hierarchy metadata are resolved against the
elaborator's working directory, independently of the project root used to
classify sources. Absolute source paths are not rebased.

Preparation saves both complete RTLIL designs, hierarchy metadata and native
parameter records. It walks both instance graphs together, rejecting added,
missing or differently typed children, and selects each reachable module
pair once. Proof jobs copy those exact specializations and expose every
direct child's ports. Exact child paths match first. Differing paths may
match after removing unindexed anonymous `genblkN` scope components, as
needed for the readers' different nesting of chained generate `else if`
branches. Loop indices and instance names remain intact; missing or
ambiguous matches fail. Normalized paths must also avoid the canonical
paths of siblings already matched by exact path. The inventory records each
cell rename, which is applied before exposing child ports. Module identities,
effective parameters and every child connection are still checked. Vendor
primitive and SRAM library cells are external boundaries; their interfaces are compared.
The synthesis-empty AXI protocol
monitors must contain no cells or processes and have only input ports in
both designs. Their instances are omitted from parent proofs because they
have no synthesized behavior. Other black boxes fail preparation.

Memories with identical names, dimensions, port semantics and initial contents
stay symbolic. Their read words become shared arbitrary inputs; every read
address and control, write address, data, mask and clock becomes a compared
output. Disabled writes mask their data and addresses; clocks on asynchronous
ports are ignored. Active synchronous clocks are always compared. Matching
initial contents establish the memory relation, and matching
transactions preserve it. This avoids expanding large FIFO or cache arrays
into individual state bits. `memory_share -nosat -nowiden` merges duplicate
reads and compatible byte writes while preserving array dimensions. Slang can
store a two-dimensional unpacked array as one word per outer index, reading
each element with `$bmux` and enabling its write with `$demux`; native
`read_verilog` gives each element a word. Before the first `check`, such a
memory gets the native layout, with every port's data and the stored state
unchanged. `fetch_provider`'s direct-mapped arrays hold 256 elements per
word, and the check pass's loop analysis is quadratic in port width. A write
port whose enables are all constant zero never writes; it is removed, with
its priority, transparency and collision relations, before the port semantics
are compared, unless it is part of a wide write, whose parts take their
address and clock from the first. Native `read_verilog` keeps such a write as
its own port with an undefined address, where slang merges it into the live
port. Native `read_verilog` also sizes address ports from the index
expression, and slang from the array depth; both are zero-extended to the
wider width, which keeps every address value. These changes apply to copies:
a memory that is not abstracted is mapped with its own ports. Independent
ports are aligned by shared address or clock names only when no priority,
forwarding, collision or wide-port relationships would be reordered. An
address bit without a shared name, such as another memory's read data, still
separates its port from constant-address ports. Where names do not tell the
ports apart or pair them, address bits that arithmetic holds constant for
every value of its signal inputs take their place. Constant `$mul` bank
offsets are folded and propagated through `$add` sums independently of cell
order. A variable bank multiplied by a constant stride also retains its
invariant bits; products with two variable operands remain unknown. This
only matches invariant bit patterns, without inferring array bounds or
general address relations. Non-power-of-two strides pair only when enough
bits distinguish ports: stride 5 plus a three-bit inner index leaves no
constant bits for banks 2 and 3 in a five-bit address. An odd stride times
a full-width variable bank can likewise leave no constant bits. Without
unique matching shared names or bit signatures, ports retain their original
order. These hints only choose port pairs; the full transactions still
have to prove equal. No address bit of
`fetch_provider`'s `direct_data_q` and `direct_sb_q` reads has a name in both
readers: slang's unpacked layout puts each read's bank in constant bits, and
native `read_verilog` adds the bank's offset to the line index, so the sum's
high bits hold the bank. Ports that remain indistinguishable keep their
order. Any order is sound, because each pair's
addresses, enables and write data are compared, but the readers can list
such ports differently: slang lists `fetch_parcel_queue`'s row and next-row
reads bank by bank, and native `read_verilog` statement by statement. When a
counterexample breaks the comparisons of a memory whose ports did not align,
the proof runs once more with that memory mapped to explicit state, within
the time the first attempt left. Before either reader maps any memory in
the retry, the checker estimates each remaining memory's cost as
`SIZE * (WIDTH + total read-data width + total write-data width)`, in
state/mux bits. The sum per reader must be at most **262,144**. This includes
other layouts already left for mapping, so several smaller arrays cannot
bypass the budget. Exceeding it fails immediately, reporting every reader
over budget and its full total. Each reader's diagnostic names the memory
that crosses the limit, its dimensions, port widths, estimate and mapping
reason: unaligned ports selected for retry, a differing memory layout, or
differing port semantics. The first attempt's logs and
counterexample remain in the `.abstracted` directory. Align the ports or
split the memory before retrying. The mapped 65,536-bit `direct_data_q`
with eight reads and eight writes costs 1,114,112 by this estimate and
exhausted a 16 GiB runner. The limit permits less than a quarter of that
expansion, leaving space for both readers, undefined-bit encoding and SAT;
it is a conservative work budget, not a solver memory guarantee. The guard
only applies to retries: large memories with aligned ports remain symbolic
and keep the same proof model. Read and write route mutations verify this
alignment. Different layouts use explicit memory mapping, including
non-power-of-two packed inner dimensions that cannot use the element-port
normalization above, and the banked-scalar alias described above.
Aliases also relate ascending unpacked arrays packed into wider words by
slang, preserving the bits within each element. An array assigned whole can
be one vector in either reader, with element 0 in its most significant word:
slang keeps `async_fifo`'s two-entry skid array as one register, where native
`read_verilog` makes one per element. Native flat words that optimization
removed because nothing reads them leave gaps in the numbering; the words
that remain are related. These aliases propose a
state relation whose initial values and complete next-state functions must
still agree. Descending packed inner dimensions can produce the opposite
layout: native keeps `store_wbuf` data as four 256-bit words while slang
uses sixteen 64-bit words. The relation follows the normalized inner-element
order; every data-state bit is paired and its transition checked.
Memory regressions check read and write addresses, write data
and enable, clocks and initial contents.

Slang gives `bit`, `int` and enum variables based on them the zero initial
value that IEEE 1800 specifies for two-state types. Native `read_verilog`,
sv2v and Vivado give them none. A register of such a
type therefore states its initial value, or the comparison reports
different initialization.

The proof uses the state and initialization checks described above, then
`equiv_make`, `equiv_simple -undef`, and `equiv_status -assert` on the
combinational transition model. Next-state data uses groups of at most 32
bits so unrelated registers do not form one large solver query. Every paired
state bit remains compared. This avoids multiplication-heavy Boolean
preprocessing and needs no temporal induction or reset reachability
assumption. When every equivalence cell proves, the transition is equivalent.
Otherwise a SAT miter checks every observable output and paired next-state bit
with undefined-bit tracking. A synthesis `keep_hierarchy` attribute on the
module is removed first, so the miter flattens both designs. The checker
folds complementary Boolean rails in the defined-input constraints from
undefined-bit tracking. It proves the resulting constraints by SAT before
removing them. Each subsequent query selects the complete input cone of its
output group. A cut with more than 4,096 observed
ports compares each large family of them, names that differ only in their
indices, in groups of up to 256 bits: the Xilinx view's `coherence_home`
observes 21,437 ports, most of them single pins of per-bit LUT primitives,
and one query each does not fit the stages' allowances. Word-level queries
come first: they keep shared arithmetic merged and prove most groups quickly.
Each query has 20 seconds. Groups that it leaves open, or that the stage's
allowance does not reach, go to a second stage that proves the same
comparison in two parts,
on one netlist that holds gold, the gate and a refined copy of the gate and
gets the miter's passes. First, the gate must be defined wherever gold is,
as the miter's undefined-bit tracking reads both designs. Second, the refined
copy, in which every undefined mux input and constant takes a defined value
(`opt_expr -mux_undef`, `setundef -zero`), must equal gold wherever gold is
defined. Where the gate is defined, every refinement has its value, so the
two parts together are the original comparison. That holds only when every
gate cell propagates undefined values: `$eqx`, `$nex` and `$bweqx` can be
defined for an undefined input, so a gate with one is compared unrefined.
Native `read_verilog` makes
a function's result undefined outside the branch that calls it; in
`eth10g_mac_rx` and `nic_pause_rx_wire` those undefined values interleave the
CRC chains, which then share no structure with slang's, and SAT on the
combined comparison does not finish. Their refined parts prove at word level,
where the second stage queries each part first, 20 seconds per query within
120 seconds. The bit-level fallback maps the cones of up to 32 open
observation groups at a time. It reduces operand widths after encoding
undefined bits. Gate mapping folds shift and part-select amounts with few
run-time bits, and ABC merges equivalent Boolean nodes. This bounds the
number of cones mapped together when a datapath has wide shifts or
variable-index selects. Every open definedness and value check must reach
a partition and report a completed proof. `observations.json` maps groups
back to the original ports. This fallback
permits different internal wires without accepting a different transition.
Do not add `equiv_simple -short`: the signed FMA regression passes
incorrectly with that option in the pinned tool. Unsupported state layouts,
mismatched initialization, tool errors and unresolved proofs fail the job.

The [shard planner](yosys_equivalence_shards.py) uses the
[recorded job and memory measurements](fixtures/ci_yosys_equivalence_shards.json)
to pack the 4,833 comparisons from the 2026-12-12 hosted reference run into
128 jobs. It groups comparisons by source view and safe worker count, allocates
shards by measured work, and places the longest comparisons first on the
least-loaded worker lanes.
Partial selections scale the shard count by their estimated work relative to
that complete pass, retaining at least one shard per selected view/memory class.
A small selection in one class shares one shard; an empty selection creates none.
All views share one matrix; the reusable proof workflow creates one job per
shard. Module lists travel in the selection artifact, keeping matrix outputs
small. New, unmeasured variants run serially with the full per-comparison
time estimate. If 128 shards would exceed a job's time budget, the planner
adds shards up to the 256-job matrix limit. A selection that still does
not fit fails with the headroom error. Changes to the planner or its fixtures
select a complete pass.

The reference matches the selection matrix and all five design inventories
from [run 48935664500](https://github.com/twosigma/frost/actions/runs/48935664500)
by view and case ID. Shards 0–25 each ran one previously unmeasured comparison.
The planner uses the supervisor's elapsed time (6.310–766.216 s) from each
passing `results.json` row. Each worker receipt reports a pass for the same
case and `resources.json` confirms one worker.

The fixture retains the earlier job and artifact IDs, timings and local
memory samples. Proof-step times from runs 48473471898 and 48620883036
exclude image download and checkout. Matching five-module selections use
the mean step time distributed by recorded per-module durations. Changed
selections use their own receipts.

For the 26 single-comparison shards, `peak_bytes` is the container's cgroup
high-water mark, at least the tool peak in the worker receipt. Sixteen have
complete memory evidence. In each view, `store_wbuf` hit the old ordinary
equivalence limit and `tomasulo_wrapper` hit the old word-level SAT limit.
These ten keep their times and observed peaks but reserve one worker and
the full container until measured under the raised limits. Earlier Yosys
logs need a peak for every tool exit. A complete local process-tree sample
can supply missing memory evidence.

Each shard uses one to four isolated worker processes. Its planned memory is
256 MiB for the supervisor plus, per worker, 1.5 times the largest measured
comparison peak in the shard and 512 MiB of interpreter allowance. The peak
is the maximum of historical Yosys peaks, local process-tree RSS and any
single-comparison container peak, including page cache. Worker counts keep
that reservation within 14,000,000,000 bytes. Docker enforces the same
ceiling with swap disabled, leaving at least 2 GB for the host on standard
[16 GB Linux runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
A variant with unknown or incomplete memory measurements reserves the whole
comparison budget and runs alone.
The retry state/mux-bit budget remains a separate work bound, not a RAM bound.

Each extraction, collection and optional memory mapping retains 180 seconds.
The ordinary equivalence attempt has 400 seconds, word-level SAT has 1,260
seconds and the second stage has 1,200 seconds, including its word-level queries.
Each comparison also has a 4,000-second supervisor watchdog (all 3,940 seconds
of stage allowances plus 60 seconds of bookkeeping). Predicted shard time plus
600 seconds of setup must stay below 80% of the 360-minute job ceiling. A
350-minute shard deadline records every unfinished or unstarted module as a
failure and leaves time to upload evidence. These are estimates of normal
execution, not a guarantee that all modules can exhaust every stage allowance
in one job. Preparation retains its sixteen 900-second allowances plus setup,
below 80% of the 330-minute limit. Every Yosys process retains the
14,000,000,000-byte address-space ceiling and its own process group.

Each worker writes a separate log and result receipt. The supervisor requires
both a zero exit and a matching passing receipt, records each module's name
and instance, and finishes the remaining comparisons after individual
failures. A worker timeout, signal, missing result or exhausted shard deadline
fails the shard. Cleanup kills the worker and all tool process groups in
its session, including tools orphaned by a killed worker. The always-run
artifact upload retains aggregate results, receipts, logs, scripts and witnesses.
The aggregate inventory is written atomically before workers start and tracks
pending and running modules, so killing the supervisor cannot leave a stale
passing subset as the only evidence.
Receipts also include the worker and waited-tool high-water RSS, including
tools killed before printing a Yosys memory footer. `resources.json` records
the shard's worker count, planned memory, and actual container peak and limit
when cgroup v2 exposes them, so hosted runs can validate the memory margin.

For a representative local run, use a new output directory:

```bash
./scripts/frost.py run python3 tests/yosys_slang_equiv.py prepare \
  --directory tests/sim_build/frontend-sample --view vector --only vec_fd_fma
./scripts/frost.py run python3 tests/yosys_slang_equiv.py prove \
  --directory tests/sim_build/frontend-sample --view vector \
  --cases '["<id from vector/inventory.json>"]'
./scripts/frost.py run pytest tests/test_yosys_slang_equiv.py -m synthesis -v
```

The `plan` command repacks the saved matrix's selection, including an empty
selection, without adding unselected modules. If there is no saved matrix,
it uses every entry in the saved inventories:

```bash
# Repack the saved selection, then run a shard with reduced local parallelism.
./scripts/frost.py run python3 tests/yosys_slang_equiv.py plan \
  --directory tests/sim_build/frontend-sample
./scripts/frost.py run python3 tests/yosys_slang_equiv.py shard \
  --directory tests/sim_build/frontend-sample --shard 0 --workers 1
```

`prepare --base <commit>` supplies the workflow's baseline and also supports
targeted local investigation. The fast planner tests require exact coverage of
the selected modules, balanced worker lanes for a complete pass, and no tools
or shards for a no-RTL selection. The [selection fixture](fixtures/ci_yosys_equivalence_selections.json)
records recent empty, partial and complete runs with their setup costs; missing
passing baselines made the recent CI-triggered selections complete passes.
Supervisor tests inject nonzero exits, kills, timeouts, missing or stale
receipts and exhausted shard deadlines, including an orphaned tool process.

The regression tests restore the original signed FMA clamp, both vector
executor `~16'(...)` masks and the JALR `~XLEN'(1)` mask in scratch sources.
They also cover two declarations that native `read_verilog` misreads: an
array of a packed struct type loses its dimension (`tomasulo_wrapper`'s
vector-config records), and a parameterized primitive's output connected to
an element of an unpacked array is dropped (`coherence_read_select`'s choice
arrays and `store_queue`'s per-entry write addresses with Xilinx primitives).
Each restored spelling must fail; each corrected spelling must pass.
FMA and JALR use the actual modules; the 16-bit test isolates both pending
executor expressions in a small cut. The local receipt also checks the full
pending executor, with its real child interfaces, corrected and reverted.
Checker regressions cover a `keep_hierarchy` cut, memory ports beside an
indexed read, a dead write port, differing address widths, packed arrays
with removed words or a whole-array vector, a two-dimensional array that
slang packs, read ports the readers list in different orders, with and
without an address name in both readers, non-power-of-two bank strides that
retain distinguishing bits and odd strides that fall back to port order,
signed and unknown stride products, a large symbolic memory above the retry
budget, an oversized misaligned memory rejected before mapping, inclusive
and aggregate retry budgets (including duplicate memory names), mapping
reasons and all readers over budget, two-state
register initial values, both parts of the second stage, a gate that
tests for an undefined value, x-producing cells outside
`UNDEFINED_OBSERVERS` (`$div`, `$shiftx`, `$pmux`), a single final
`check -assert` per lowering, `unpack_memories` ignoring synthesized
cells, stopped retries past the deadline, and grouped observations; each
fix regression fails with its fix reverted. Unit tests keep the dead parts of a wide write and the ports of a
memory that is not abstracted, and a bounded check shows that an unpacked
memory returns every read of the packed one.

The [budget fixture](fixtures/ci_yosys_slang_equiv_budgets.json) records
representative durations of completed stages and Yosys peak memory.
[GitHub Actions run 48935664500](https://github.com/twosigma/frost/actions/runs/48935664500)
supplied the longest completed extraction, ordinary equivalence and word-level
SAT attempts. Its longest second stage took 248.54 s and its highest Yosys
peak was 4,073.81 MiB. Local measurements still hold the longest native
elaboration (180.25 s), longest second stage (538.71 s) and overall peak
(7,990.59 MiB). Local samples include every ASIC variant requiring
generate-path normalization.

A fast test checks the source and phase of all 13 required hosted receipts.
Only elaboration, lowering and the second stage require a limit of at least
2.2 times each recorded duration. Ordinary equivalence (`equivalence`) and
word-level SAT (`proof`) are bounded preliminary attempts. On timeout,
ordinary equivalence falls through to word-level SAT, which passes any
remaining obligations to the second stage.
Elapsed times at whole-stage cutoffs are lower bounds on completion times.
Applying a rolling 2.2× margin to these attempts would keep raising their
limits as longer attempts finish near each new cutoff.

Production inventories, exact proof scripts, logs and result records are
uploaded as workflow artifacts. Local validation samples modules rather
than running the complete workflow inventory.

### `test_run_formal.py`

See the [formal guide](../formal/README.md) for the targets, what each one
proves, and its assumptions. The `tage_predictor_twin` and `ittage_predictor_twin`
targets compare every prediction and RAM port with the original predictors.
The `*_halfword_key` tasks compare the upper halfword's results as well, with
the direction predictor's `HALFWORD_KEY` set.
The `pd_history_twin` target compares PD and history together across the register
boundary, including both decode packets and all training outputs. CI runs
induction and cover for all three profiles. The local twelve-cycle `bmc`
provides reset traces for the default profile's mutation tests. When
ITTAGE overrides a fast-taken call, the original PD omits the stack push.
The twin uses the reference packet to check that the corrected PD pushes
the address just past the call. Its `prove_cold_return` task sets the candidate's
`COLD_RETURN` and requires the same outputs on traces that exclude every
cold-return pattern, including one in the data of a slot-2 bubble. Its
`*_slot2_bimodal` tasks set the candidate's `SLOT2_BIMODAL`, exclude the slot-2
branches that only their bimodal bit predicts taken, and require the same
outputs for all other packets.
The `backing_btb_twin` target covers held and shifted reads and all five RAM interfaces.
The `predictor_fetch_contract` target checks the real fetch stage’s packet and
registered PC outputs. The PD comparison reads those same packet and restore
assertions from `predictor_fetch_contract.sv` and uses them as input assumptions.
The `vec_int_exec_mask` target checks the production executor's packed mask
logical instructions at VLEN 128 against independent bit truth tables. Its
depth-12 BMC includes restart and empty-body cases, tail preservation,
arbitrary register overlap and independent read copies for equal sources.
The 24 covers require all eight operations and four
aliases, a positive restart and a partial beat to complete. Both tasks run in
the `test-formal` matrix of `.github/workflows/ci.yml`, with allowances and
parallel budgets checked against `tests/fixtures/ci_formal_budgets/` (see the
formal guide).

```bash
./scripts/frost.py formal                          # every CI task
./scripts/frost.py formal --list-targets           # targets and their tasks
./scripts/frost.py formal --target reorder_buffer  # one target
./scripts/frost.py formal --target pd_backing_redirect --task prove_indirect  # both indirect slots
./scripts/frost.py formal --task bmc               # one task on every CI target that declares it
```

Each CI target and task pair is a separate pytest case. Select
`LOCAL_FORMAL_TARGETS` or a CI target's extra `local_tasks` with `--target`.
For example, `./scripts/frost.py formal --target coherence_l1d_overlap`
runs all six tasks. CI runs `overlap_array_prove`, `overlap_l1d_prove` and
`overlap_array_cover`. It also runs both proofs and both covers for
`coherence_l1d_local_overlap`, which checks write completion and owner
handoffs with independent update readiness in one-way and four-way caches.

`./scripts/frost.py formal --target coherence_l1d_sc_acquire` runs the
single-endpoint read checks. `prove` and
`prove_prims` check the portable and Xilinx LUT phase decoders by induction.
`cover` and `cover_prims` exercise the SC.D collision and retry for LW and
LR.W, a load ahead of queued AMO or maintenance, and each credit stall.
The [formal guide](../formal/README.md#ci-task-budgets) describes the
assumptions and witness traffic.

CI runs the 25-frame `vec_dot_exec` BMC and cover for
packed byte dot products at VLEN 256 and 512, and both
`rob_wrap` pairs. The 34-frame pair checks two reclaimed tags. The
45-frame `successor_bmc` and `successor_cover` pair follows twelve
redirected instructions through CDB completion and retirement, including
stale writes on the reallocation edge.

The 16-frame `vec_mul512` tasks check all multiply widths on a full
source register with an arbitrary mask, including both widening writes.
A decoder comparison checks the registered groups and scalar forms.

Fast checks compare all tasks with the SBY files and match the dot and
wrap witnesses to their safety models and bounds.
For `lq_l0_store_update` and the local `store_wbuf_responses` diagnostic,
they compare the resolved model commands, staged files, property counts
and depths for each BMC and cover pair. For both `vec_sector` modes,
they check the 90-frame bound and the exact assumptions that restrict
the directed covers relative to the byte-value BMC. For the combinational
`data_mem_response_mux`, they require one frame, one assertion and no state
or assumptions in each portable and Xilinx width variant.
Selecting no matching task is an error.
Fast checks require disjoint, exhaustive placement of CI cases across the `test-formal`
matrix in `.github/workflows/ci.yml` and enforce at least 2.2 times the
measured runtime under parallel load, as documented in the formal guide.
`rs_payload_twin:cover_cmo_request` requires a simultaneous CMO request from
both copies at the second commit comparison’s depth. The cover uses the
real integer arithmetic. The six safety tasks share free arithmetic values
only for matching inputs. The general task also checks the operation, tag
and operand connections at issue. Run `python3 tests/rs_payload_twin_partition.py`
in the formal image to inspect the compiled comparisons and run the cover.

Run `./scripts/frost.py run python3 tests/vector_options.py` for the JSON
inventory of vector options. It lists the top, task mode, CI status, top
overrides, package values and direct switch bindings for each formal view
and registered unit bench, including those available only by name.
One proof may read more than one design. Compare
`modules` with `shipped` to see which stand-alone defaults differ from
the values passed by the core. `missing_ci_proof` lists uncovered RTL
consumers and `missing_by_target` shows gaps at individual proof targets,
including local checks. The list in `missing_by_target` is for information
only. `gated` identifies FP options disabled by the width, lane count or
interface. The executor supports sums with two or four lanes. With registered
data at VLEN 256 and 512, both lane counts support general read-ahead and,
with the shared read mux and registered hazards, pairing. Only two lanes
use the dedicated BF16 reader. Check the task's assumptions for the instructions
and schedules it exercises.

`test_vector_options.py` checks that a CI safety task uses all shipped
switch values together at each option-bearing boundary. It checks the
eleven tracked package defaults separately because a proof that inherits a new value
can need new invariants. The known-open set tracks local pairing and
read-ahead proof targets and must shrink when they gain CI safety tasks.
Unit benches and reachability tasks provide separate evidence.

The memory checks include the stride-8 decoder, bare and translated
loads, element runs and preparation in `vec_head_stride_span`.
In `vec_vmu_ctx`, CI keeps the ordered routing and 512-bit checks, the
ordered error and context covers, a cover with just early loads enabled
and `ctx_fast_cover` with all three shipped options enabled. CI also runs
`early_bmc`, `ctx_fast_bmc` and `err_fast_bmc` with those options and
production grants, free grants and error responses respectively. Each
checks 18 frames, including single completion across the two contexts
and the store record. A context cannot complete while its own write
lands. The commands are contiguous. The overwrite program checks
byte routing with both loads owning one destination. Stride-8 data is
checked in `vec_sector`. The early
`vec_unit_prepare` arithmetic BMC checks one arithmetic instruction and
one memory operation. The `vec_fp_release` memory checks allow a load
to start while conflicting FP work is still queued. The `stale_clear`
mutation uses alternating loads and stores at one address and
`stolen_credit` stalls dequeue in the admission queue model. Both require
a named assertion failure and a VCD with early loads enabled.

At VLEN 256 the [issue and memory checks](../formal/README.md#vlen-256-issue-and-memory-traffic)
follow nonzero restart state to the engine, compare each VMU writeback
byte and check two-command routing. The shared-port FP case checks the
effective register reservations beside loads. The queue and VMU writeback
checks use induction. The two traffic models check 14 frames each.

In formal CI, `test_predictor_mutations.py` changes one
expression, condition, or register assignment in a private copy of the RTL for
John Goodacre's backing BTB and TAGE/ITTAGE predictor design. It corrupts the
direction table's external folded index, reverses target correctness in the
owned indirect provider's read-stage update, removes redirect from the backing
BTB held-read validity clear, corrupts the lookup direction-history fold, and
flips the registered PD indirect-eligibility flag. Three cases cover the
backing BTB's clear: one takes the BTB invalidation out of the request that IF
makes, one keeps a training stage valid through a clear, and one keeps the
second image's write index through a clear. Four cases change the cold return in
a build with `COLD_RETURN` set: it refreshes a backing entry, it redirects while
jump predictions are disabled, its permission stays with a packet that is
flushed during a stall, and a backing entry of the other size does not block it.
Three cases cover slot 2's bimodal fallback: PD uses the bit in the default
build, the bit overrides a tagged not-taken direction, and IF takes it from the
wrong halfword. Two cases exchange bits 4 and 3 in PD's second-slot rs1 or
rs2 after IF supplies the input fields. Each requires a counterexample at the
corresponding early source assertion.
The fetch case inverts the branch flag on the served second slot and requires
the packet checker to identify that flag. Three cases break the direction
predictor's halfword key in the fetch stage: slot 2 takes the lower halfword's
match, a table that missed keeps the word's tag, and the key is applied twice.
Each anchor must match exactly once, and each case requires a counterexample at
a named assertion and a saved solver trace.

In formal CI, `test_fp_forward_wake_mutations.py` injects isolated
RTL faults into private staged copies of the proofs for John Goodacre's
pipelined scalar FP execution and forward-wake design (`fp_engine_op_class`,
`fp_forward_wake`, and `rs_divide_gate`). The cases cover opcode-class
agreement, FIFO credit and payload tracking, CDB route retention and grant
delivery, FP station engine gating, wrapper forward-word delivery on both
lanes, wakeup-lane and source-select exclusion, consumer flush coverage, fresh
tag issue, ROB tag reallocation, and busy-input transitions. Each case requires
a counterexample at its target assertion and a saved solver trace, with a
360-second runner allowance.

In formal CI, `vec_unit_prepare` checks the same six store-to-walk
assertions through 75 frames for a cached unit-stride, uncached unit-stride,
or cached masked strided second load. Each scenario has a BMC, a matching
bound cover and an unbound binding certificate: `store_walk_bmc`,
`store_walk_uncached_bmc` and `store_walk_serial_bmc`, with corresponding
`*_inputs_prove` tasks and `store_walk_assert_cover`, `store_walk_uncached_cover`
and `store_walk_serial_cover`. Each certificate proves all 48 substituted
values: 43 input ports and five blackboxed engine outputs. The bound covers
reach every assertion trigger across the three scenarios, including serial
acceptance and both head VRF ports. `store_walk_cover` runs only two unbound
cached scenario covers at depth 90: a walk after overlapping preparation and
a translated load's VMU write after retirement.
`test_vec_store_walk_mutations.py` uses the cached bound model and depth to
reject three bugs with both ABC and SMT: bypassing the older-store walk guard,
omitting the VMU from the store summary, and dropping the posted-store busy
report before acknowledgement. ABC must report failure and save `trace.aiw`;
SMT must fail `p_walk_after_vector_ack` and save a VCD trace. Fast checks require
complete certificate coverage and identical models and depths for each
bound BMC/cover pair. CI also runs the eight `vec_head_admission` and
`vec_issue_admission` tasks.

In formal CI, `test_vec_vmu_fwd_mutations.py`
plants each bug of the vector memory unit's load-to-store forwarding design in
a private staged copy of the RTL or proof code and runs the one task of
`vec_vmu_ctx`, `vec_vmu_fwd_idle`, `vec_fp_mem_overlap` or `vec_unit_prepare`
that must catch it: forwarding waits that miss a pending write or a byte of
a store sector's window, or that wait for bytes the sector does not read, the
posted-store record's ownership and completion, response errors, the idle
comparison of the builds with and without forwarding, an exemption that
lets an FP reader issue early, and the record left out of the admission
invariants. A case fails only through its named assertions, with a saved
trace; assertions that report the same defect earlier are removed from that
run, and two cases fix a copy loop or a two-register copy so their deeper
witnesses stay fast.

In formal CI, `test_vec_vmu_pipe_mutations.py` plants fifteen pipeline
and streaming-gather bugs in private staged copies of `vec_vmu.sv` and runs
`vec_vmu:bmc` or `vec_vmu_ctx` (`ctx_bmc`, `route_bmc`, `err_bmc`) to verify
that each fails its named assertion with a saved solver trace: stage A or M
advancing into a frozen downstream stage, stage L ignoring slot or queue
occupancy, premature `ctx_issuing_q` release, stale cover bits or verdicts at
store hand-off, unmasked gather data carried across sectors, request addresses
taken from stage A, an empty final sector retaining its store report, occupied
stages surviving a fatal stop, `o_ready` asserting while stages remain occupied,
a streaming hand-off verdict taken from the current register instead of the next
register, and stage G's last-capture or stage L's empty flag never set.

In formal CI, `test_vec_fp_options_mutations.py` plants nine bugs in private
staged copies of the vector RTL and runs the `prove` task of `vec_fp_exclusive`,
`vec_int_idle` or `vec_fp_due` as a bounded check from reset. Each must fail its
named check with a saved trace. The bugs let an instruction that joined a packed
dot read ahead, let instructions issue beside each other that must not, report
the integer executor idle too early, or load the FP operand registers at a wrong
position.

`test_pa_bridge_mutation.py` runs the 64 GiB proof on a private fixture for
each AXI address channel and requires a counterexample at that channel's
full-offset assertion. `test_probe_launch_mutations.py` runs four registered
formal negative controls against `load_queue:bmc_probe_launch` (removing
`!probe_zero_hold`, clearing `twin_wait_q` on flush) and
`coherence_store_boundary` (delaying the SQ forwarding match by one cycle, and
removing the `push_prev_q` push-match term from `coherent_sector_hold`).
Each control requires a failure at a named assertion and a saved Yosys witness.
The two load-queue mutations use `smtbmc boolector` on the word-level design
in private copies of the depth-12 BMC. Both fail at step 5. Each allows
660 seconds for model preparation, the search and witness replay.
The copies retain the full probe-launch configuration, assumptions and
assertions. The unmodified proof runs with ABC.
`test_lq_port1_amo_mutations.py` runs four registered formal negative controls
against `load_queue:prove_port1_amo`: dropping `older_amo_block_d` from
`issue_block_q` (testing both SQ-forward and L0-hit collisions and unmodified
induction rejection) and clearing the allocation-time `older_amo_dep_d` rebuild.
Each negative control has a 180-second subprocess limit. The positive
`prove_port1_amo` proof has a 360-second limit.
`test_rvy_cap_mutation.py` does the same for the RVY capability proofs: each
case changes one expression of a capability helper or of the operand classifier
and requires the proof that covers it to fail at the assertion named.
`test_coherence_l1d_path_mutations.py` plants two bugs in a private copy of
`coherence_l1d.sv`. Each stage that proves the L1D hit-path read-slot facts,
and each stage that assumes them, must fail `p_route_path_request` with a
counterexample, so the assumed facts do not hide either bug. Both bugs fail
`coherence_l1d_link:s1_path_prove` and `s1_controller_prove` and
`coherence_l1d_home:path_prove` and `prove`. The direct `prove` task checks
the path request alongside the home premises and uses the other conclusion
groups' previous-cycle checks. The first bug lets every read kind raise the
hit-path request. The second lets the response port free the slot of an
unanswered request held through a non-read lookup. The first bug fails at
step 3, beyond the direct home stages' reset base cases. The second fails at
step 8, beyond every stage's reset base case. In those cases, the test keeps
the stage's premises and targets and runs a bounded check deep enough to
reach the bug.

`test_coherence_l1d_lemma_mutations.py` plants bugs in the store buffer
against the helper lemmas that the one-endpoint zero-line, full-line and
withdrawn-put control BMCs and the zero stream line BMC assume: a twin
allocation that leaves its sector unrecorded must fail
`coherence_l1d:coh_l1d_buffer_lemma_prove` (run as an 8-frame bounded search
from reset), and an upper-sector flag set across blocks, which keeps every
lemma, must still fail `coherence_l1d:coh_l1d_zero_bmc` and
`coherence_l1d:coh_l1d_zero_stream_line_bmc` with the lemmas assumed.
The standalone `aplic_msi_mutations.py` diagnostic
checks the baseline and isolated mutants with both cocotb and formal.
Tests that relocate a checkout proof use `sby_config.stage_proof` to copy the
proof's `[files]` inputs in checkout-relative layout before applying edits.
This includes files read by nested Yosys scripts. Inline `[file]` sections
travel with the proof.

On a regular manual CI run, select `aplic_msi_mutations` to add one job
per [APLIC MSI fault](../hw/rtl/peripherals/aplic/README.md#verification).
CI runs all five faults (`supervisor_shift`, `retire_at_accept`,
`unlocked_writes`, `generator_ie` and `fixed_priority`). Run one locally with
`./scripts/frost.py run python3 tests/aplic_msi_mutations.py --fault supervisor_shift`
or omit `--fault` to run all five serially.

Each job stages the runners, fixtures, bench and proof under `sim_build/`.
The unmodified `aplic_msi` bench and `aplic:msi_prove` must pass before
the runner plants the fault in a separate copy. The directed cocotb test
must fail its expected assertion and `aplic:msi_bmc` must report a
counterexample at the corresponding RTL assertion. For `retire_at_accept`,
a second bounded check omits the pending transition assertion in a fresh
copy and requires a counterexample at the conservation assertion.
CI saves the logs and XML reports for each fault.

`formal_selection.py` lists exact pytest node IDs for the workflow's
**Other tasks** shard. Pass one or more repository paths to select cases that
read those proof files or their declared inputs. The list includes fixture
cases such as the two AXI mutations. With no paths, it lists the whole shard.
Use `--shard` to select another formal job.

```bash
./scripts/frost.py run python3 tests/formal_selection.py formal/free_undefined.ys
./scripts/frost.py run bash -o pipefail -c '
  python3 tests/formal_selection.py formal/line_port_axi_bridge.sby |
    xargs -r -d "\n" python3 -m pytest -m formal -v --durations=0
'
```

CI runs the
[fetch sideband delivery checks](../formal/README.md#fetch-sideband-delivery).
The three commands below run
all five safety and cover pairs. The storage and hart checks use induction.
The queue and PD checks use the same six frames for safety and cover.
`test_fetch_sideband_delivery` guards the paired models, property counts,
array sizes and cuts at the storage and translation boundaries.

```bash
./scripts/frost.py formal --target fetch_sideband_store
./scripts/frost.py formal --target fetch_sideband_delivery
./scripts/frost.py formal --target fetch_parcel_delivery
```

The default runner timeout is 40 minutes; per-task SBY and runner overrides
live in `formal/*.sby`, `tests/test_run_formal.py`, and
`tests/fixtures/ci_formal_budgets/`, and current shard assignments and job
limits live in the `test-formal` matrix of `.github/workflows/ci.yml`. The
scheduled local real-array checks cover 80 cycles in three complementary
partitions: `coh_l1d_local_data_bmc` checks byte preservation and deferred
probe data, `coh_l1d_local_hold_bmc` checks wide payload identities and holds,
and `coh_l1d_local_control_bmc` checks every other assertion. None assumes
facts from the others. A fast test checks that the models match the scheduled
local cover, the assertion selections cover every property, and each task runs
in exactly one CI job.

The scripted stream checks use the same complementary property split through 42
cycles: `coh_l1d_stream_bmc` retains every assertion except five wide payload
identity and hold assertions, checked by `coh_l1d_stream_hold_bmc`. The
free-input no-store stream model uses the same split at depth 24
(`coh_l1d_stream_free_nostore_hold_bmc` and `coh_l1d_stream_free_nostore_bmc`).
Fast tests enforce the model match and complete property coverage.

Five depth-32 free-input stream tasks with stores enabled check 226
assertions covering endpoint distinctness, stores, grants, snapshots
and the remaining control logic. Unbounded proofs cover the other 16
read, hit-path, shadow and lookup checks. The partition test checks the
[dependencies and assertion counts](../formal/README.md#ci-task-budgets).

The three-endpoint atomic phase induction uses the acquisition proof and
a store-pop premise checked for 40 frames. Together they check the four
original phase assertions for 40 frames.

The four-record store-boundary BMC runs to depth 114 as twelve independent
tasks. One checks control for all watched stores. The value check uses four
load-issue windows each for stores 0 and 2 and two for store 1. Store 3 has
one unrestricted task. The depth-120 cover task reaches handoff at frame 57 and
drain at frame 92 (restoring the BMC to depth 120 is an open
[verification item](../ROADMAP.md#verification)). The intervening-load BMC
keeps depth 140 as five BMC tasks and a sticky-fatal induction. The
same-sector and different-sector AMO assertions, fatal/sticky checks,
probe-launch checks, SC checks, and direct/linked store-home checks run as
independent tasks without cross-partition assumptions. `--verbose` prints
solver output.

`coherent_hart_cache:coh_hart_maint_owned_prove` proves the 286 ownership
facts by induction for `coh_hart_maint_prove`. In the free-state pair,
`coh_hart_maint_free_owned_prove` proves ownership by PDR and
`coh_hart_maint_free_prove` assumes those facts to check the remaining
89 assertions. The separate snapshot ownership and residual PDR tasks
check ownership and visibility independently. Every formal job declares a
worker count (`workers: 1..4`) and budget convention,
enforced by `test_atomic_proof_pairs_and_formal_shards` against the per-case
records in `fixtures/ci_formal_budgets/`. Formal jobs run through
`tests/ci_parallel.py formal`. One worker keeps pytest collection order.
With several workers, the scheduler picks the longest waiting task that
fits the concurrent memory budget. It uses the largest `memory_peak_bytes`
or `peak_bytes` from each task record and its retained observations.
`FORMAL_MEMORY_BUDGET_BYTES` in `tests/ci_formal.py` sets the default
budget of 12.0 GB, leaving 4 GB on a 16 GB hosted runner. Tasks without
a recorded peak or with a peak above the budget run alone.

Parallel shards require a recorded peak for every task and enough time
for both task and job margins after adjusting for contention. Each job
allows at least 2.2 times its planned wall time within the 360-minute cap.
A job with a Coherence L1D task among several has a 330-minute cap.
The `workers` field controls concurrency even when the job name includes
`serial`. The [formal guide](../formal/README.md#ci-task-budgets)
describes how the cases are assigned and where a new case goes.
`test_parallel_formal_jobs_follow_their_memory_plan` replays every parallel
job through the workers' queue and compares it with the budget plan.
For parameterized mutations, `collected_case_budget` in
`ci_formal.py` applies the test module's `mutation_timeout_s`
when a parameter has a tighter limit than the function's backstop.

The store acquisition BMC fills a whole job with a 360-minute limit.
The three-stage L1D link joint proof (`coherence_l1d_link_s3_prove`) runs
in a one-worker job with a 7,800-second task limit. The other link tasks
run in two- or three-worker jobs. The one-stage joint proof has a
4,500-second task limit, and the home store-pair proof has a 1,260-second
task limit. The task costs include the restored local completions and
the largest applicable historical completed observations.

Each formal queue passes `--memory-records` to write a JSON line with the
peak memory for each freshly passed task. The queue report determines
whether the job must upload a `formal-memory-<memory_index>` artifact.
The matrix assigns each shard a stable index so reordering preserves upload
names. A job that reuses every proof needs no upload. The scheduler tracks
each task's maximum concurrency (`max_overlap`) at slot claims and releases,
counting failed and timed-out tasks toward other tasks' overlap while they hold
their slots. Only passed tasks emit memory records.
`tests/import_formal_memory.py --run <run id>` writes `memory_peak_bytes`
into `fixtures/ci_formal_budgets/measurements/`. By default, it takes the
largest adjusted peak for each task with an exact peak or bound. A larger
plain sample can raise that value. Use `--accept-sampled` for tasks that
have only plain samples. A record with `max_overlap` above 1 excludes the
whole file by default. `--accept-overlapped` makes every record in that file
eligible, including later solo tasks and exact records. A later solo task's
lifetime bound can inherit the combined peak of earlier overlapping tasks.
Use `--allow-lower` to permit lowering a recorded value.
Recorded peaks let the scheduler run tasks in parallel. The
[formal guide](../formal/README.md) gives the method and its measured error.
`FROST_PARALLEL_CLAIM_TIMEOUT_SEC` makes a worker that has
waited that long for a slot fail instead of polling forever; the parallel-runner
tests set it. Every collected case needs a measurement record, including cases in jobs
that sum allowances, with at least a 2.2x per-task and per-job margin under
parallel load. For a hosted duration measured with overlapping tasks, record
the observed `max_overlap` as `parallel_workers`. For example,
`coh_l1d_multi_data2_bmc` has `"parallel_workers": 2` in a two-worker job.
Its duration already includes contention at that worker count. For tasks
that can overlap, `tests/ci_formal.py` applies the full contention factor
when the job has more workers than the measurement. A three-worker job
uses 1.28 times a one- or two-worker measurement. The two L1D jobs
(indices 7 and 8) with three workers allow 330 minutes each. The other
three-worker jobs (indices 24, 64, 65 and 72) allow 360 minutes each.
In each of these six queues, the three largest retained memory bounds
sum to less than 12.0 GB. The workflow lists each queue's worker count
and memory index.

The two-worker L1D queues use measured durations and memory bounds for
packing. A long case can share a runner with work that fits beside it under
the 12.0 GB budget. The job order uses the resulting memory-aware plans.

The load-queue core-configuration and busy-port-disabled BMCs, L1D control
proofs and other-sector probe proofs use independent assertion
groups at their original depths. `test_formal_control_partitions.py`
checks their actual elaborated assertion unions against the original models,
including identical assumptions and covers. See the formal guide for the
per-group measurements and budgets.

The formal budget fixture stores one named JSON record per file so independent
task additions merge with ordinary Git. Add a file under
`fixtures/ci_formal_budgets/measurements/<test-module>/` whose single key is the
complete pytest node ID and whose value contains `seconds` and `source`:

```json
{
  "tests/test_run_formal.py::TestFormalVerification::test_formal[example_prove]": {
    "seconds": 10,
    "source": "example-source"
  }
}
```

Name the file after the case, for example
`test_run_formal/TestFormalVerification.test_formal.example_prove.json`.
Reuse an existing source or add one named record in its own file under
`fixtures/ci_formal_budgets/sources/`. Retained aggregate observations use one
file per job under `fixtures/ci_formal_budgets/job_measurements/`.
When refreshing a task, keep its earlier observations in an `observations`
array in that record. Set `seconds` and `source` to the largest retained
completed measurement so the policy check preserves the earlier margin.
Refresh every slower completed case before sizing its job. Compute the job
cost from those per-case maxima plus the setup allowance; an older fixture
sum does not cover slower measurements that have not yet been recorded.
A completed run that took longer than the case's limit divided by 2.2 cannot
set `seconds` until the limit is raised. Keep it in `observations` and size the
job with it. Add a run only if the proof still has the engines, options and
script that it ran with. Added source files do not matter.
An observation measured before an optimization that made the task much faster
may carry a `superseded` reason; it stays in the history but no longer sets
`seconds`, which is the largest completed measurement that is not superseded.
Keep interrupted runs in `observations` with `kind` set to
`timeout_lower_bound`. Each task still needs a completed measurement.
The task allowance, the job plan and the workers' longest-first ordering
use the greater of the completed time and any retained timeout lower
bound before applying the worker factor. Mark an obsolete bound
`superseded` with the reason when an optimization removes that cost.
`ci_formal.load_formal_budgets()` assembles the same `sources`, `measurements`
and `job_measurements` dictionaries used by the policy checks and rejects
duplicate record keys across files. No shared index or merge driver is needed.

## Environment and output

`scripts/frost.py` forwards `COCOTB_*` and `FROST_*` variables by name.
Simulations default to RVY with `Zyhybrid`. The core starts in integer pointer
mode. Ordinary programs use the integer ABI. For example, these commands run
Hello World with integer pointers, with capability pointers on the same core,
and with integer pointers on a core without RVY.

```bash
./scripts/frost.py cocotb hello_world
FROST_PURECAP=1 ./scripts/frost.py cocotb hello_world
FROST_RVY=0 ./scripts/frost.py cocotb hello_world
```

With `FROST_RVY` unset, explicit RVY defines select the hardware unless the
test fixes its own configuration. Conflicting defines are rejected. Other
options such as `-GVECTOR=1` work with either setting.

The simulation shortcuts also inherit these host settings when set.

- `cocotb` and `pytest` pass `OPT_FAST`, `OPT_SLOW`, `OPT_GLOBAL` and
  `VERILATOR_NUMA_STRATEGY`.
- [`native`](../hw/sim/native/README.md#running-applications) passes
  `ASSERTIONS`, `SAVABLE`, `PORTABLE`, `STATIC_RUNTIME`, `CXX_OPT_FAST`,
  `CXX_OPT_SLOW`, `CXX_OPT_GLOBAL`, `NATIVE_LDFLAGS` and `VERILATOR_NUMA_STRATEGY`.

For example, `SAVABLE=1 ./scripts/frost.py native hello_world` builds a
model with checkpoint support. With the general `run` command, pass these
settings to the tool directly, as in
`./scripts/frost.py run make -C hw/sim/native build SAVABLE=1`.

| Variable | Purpose |
|----------|---------|
| `COCOTB_TEST_FILTER` | Test-function regex. The runner appends `$` to the value passed through `--testcase`. |
| `COCOTB_RANDOM_SEED` | Cocotb stimulus seed. The CLI's `--random-seed` sets it and supplies a DDR timing seed when `FROST_DDR_MODEL_SEED` is unset. |
| `FROST_BOUNDARY_NEGATIVE` | Set to the directed case name in the boundary log (for example `mask`) to inject a result mismatch. |
| `FROST_COCOTB_MEM_CONFIG` | Application memory tier (`bram` default, or `ddr`) |
| `FROST_RVY` | Simulated hardware. `1` (default) defines both `FROST_RVY=1` and `FROST_RVY_HYBRID=1` for Verilator. `0` omits both defines. |
| `FROST_PURECAP` | Program ABI. `0` (default) uses integer pointers. `1` builds a capability program using the [RVY compiler](../docs/tooling.md#rvy-compiler) in the image. This requires RVY and `bram`. |
| `EXTRA_CFLAGS` | Additional firmware compiler flags. `scripts/frost.py` forwards them to the container. |
| `FROST_RANDOM_START_SEED` | Seed string enabling random register and memory power-up state; each run prints the string and Verilator seed |
| `FROST_DDR_MODEL_SEED` | Draws latency (1 to 160 cycles), jitter and reorder for whole-SoC and direct DDR simulations. Selects independent DDR channel phases and AXI streams. The runner prints the effective settings including pinned terms. It also seeds the cocotb AXI traffic, response timing, and reordering, and cocotb itself unless `COCOTB_RANDOM_SEED` or `RANDOM_SEED` is set. Cache harnesses keep their compiled timing triple. |
| `FROST_DDR_STRESS` | Defaults to 1 with a DDR seed, 0 otherwise. Enables next-edge and consecutive responses. The IRQ and archived vector comparisons retain compatibility timing. |
| `FROST_DDR_MAX_STALL` | Maximum consecutive injected stalls on each of AR, AW and W independently (0..65535, default 3 in stress mode, otherwise 0). A full queue can still block requests. |
| `FROST_DDR_{RD,WR,AR,AW,W}_SEED` | Override individual service or READY phases with values from 1 to 65535. |
| `FROST_DDR_WATCHDOG` | AR no-progress limit in cycles (default 1024, 0 disables). Deliberate READY stalls, outstanding countdowns and response backpressure do not count. |
| `WAVES=1` | Write `dump.fst` in the simulation working directory, which defaults to `tests/` |
| `FROST_COVERAGE=1` | Build with line and branch coverage and the cover points (see [Coverage](#coverage)) |
| `FROST_COVERAGE_TOGGLE` | With `FROST_COVERAGE=1`: `0` (the default) disables toggle coverage, `1` collects the default set, and `control` selects control signals. Both toggle sets build `frost` with `--public-flat-rw`. |
| `FROST_COVERAGE_DIR` | Where each run writes its coverage file (default `tests/coverage`; a relative path starts at the repository root) |
| `NUMBER_OF_CPU_CORES` | Parallel Verilator build jobs (default: every core; a seed sweep divides them among its workers) |
| `FROST_VERILATOR_PREBUILT_RT` | Defaults to `0`. Set to `1` for the [image runtime comparison](#build-products) on clean cocotb builds. |
| `FROST_SIM_CXX` | C++ compiler for `tests/Makefile` cocotb simulation models: one bare executable name or absolute path without spaces or shell metacharacters. Unset or empty selects `clang++` when it is on `PATH`, else `g++`. The [native runner](../hw/sim/native/README.md) reads `FROST_NATIVE_CXX` (or `CXX`) instead, and standalone `tests/net10g/` harnesses build with `g++`. |
| `FROST_NATIVE_CXX` | C++ compiler for the [native runner](../hw/sim/native/README.md) (`hw/sim/native/Makefile`): one bare executable name or absolute path without spaces or shell metacharacters. Forwarded by `scripts/frost.py` (`FROST_NATIVE_CXX=g++` is the portable rollback). In direct `make` calls, command-line `CXX` overrides an inherited `FROST_NATIVE_CXX` unless a non-empty `FROST_NATIVE_CXX` is also passed on the command line; environment `CXX` applies only when `FROST_NATIVE_CXX` is unset or empty and is not forwarded by `scripts/frost.py`. When both are unset or empty, selects `clang++` if on `PATH`, else `g++`. |
| `FROST_NATIVE_BENCHMARKS` | `1` (default) runs audited coverage-off scalar and vector programs on prebuilt, assertion-enabled `frost-native` models. Set `0` for cocotb. These programs check NIC reset history on the cached tier, guard clockless NIC access and observe 10,000 cycles after each PASS. A label may precede PASS if separated by whitespace. Only CR and LF may follow it. Both BRAM and DDR CoreMark stay on cocotb. Vector strings, performance, utilization and software shapes use the same UART validators as cocotb on every boot. Profiles advertising `misa.V` use cocotb. |
| `FROST_NATIVE_CAPTURE` | A nonempty directory selects the cocotb Run 1 reference for native parity. Calibration trace paths and watcher requests also select cocotb, including any nonempty `FROST_FULL_LINE_WATCH`, `FROST_BP_COUNT` or branch trace range, skip or cycle setting. |
| `FROST_FULL_VISIBILITY=1` | Build `frost` with `--public-flat-rw` instead of `hw/sim/frost_cocotb_visibility.vlt` |
| `FROST_VERILATOR_THREADS` | Verilator `--threads` count for selective-visibility `frost` builds without waveforms or coverage (default 1, capped at `NUMBER_OF_CPU_CORES` and Python's available CPU count). `WAVES=1`, `FROST_COVERAGE=1`, full visibility, and unit tops use one thread. |
| `FROST_RETIRE_TRACE=1` | Enable `tests/retire_trace.log` from the reorder buffer in `frost` runs (default 0). Unit tops that include the reorder buffer enable its writer by default. |
| `COCOTB_MAX_CYCLES` | Cycle budget per application run (default 500,000); some targets set their own |
| `COCOTB_COREMARK_MAX_CYCLES` | CoreMark and CoreMark-PRO cycle budget (default 15,000,000; the registry sets 20,000,000 for `coremark_pro_loops`) |
| `COCOTB_AMO_TORTURE_MAX_CYCLES` | AMO interrupt workload cycle budget (default 6,000,000; the registry sets 12,000,000 for `amo_irq_torture_sim`) |
| `FROST_COREMARK_IF_CHECK` | Set to `1` to check both dispatched instructions against `sw.S`, each at its own PC. A jump can enter the selected function in the second slot. |
| `FROST_COREMARK_RETIRE_TRACE_PATH` | Trace up to 20,000 retired instructions in the selected function. |
| `FROST_COREMARK_IF_CHECK_SYMBOL`, `FROST_COREMARK_RETIRE_TRACE_SYMBOL` | Select the function for the corresponding diagnostic. Both default to `core_bench_matrix`. Choose another symbol present in `sw.S` if the build inlines it. |
| `COCOTB_COREMARK_PROGRESS_INTERVAL` | CoreMark progress diagnostics interval in cycles (default 500,000); `0` disables the optional per-cycle Python observer, as CI does for CoreMark-PRO |
| `COCOTB_NUM_RUNS` | Positive boot count in the shared program bench, with a reset between boots. The bench checks the completed count. The default is 2. The runner sets 1 in DDR and for entries with `rerun_after_reset=False`. Some entries set the value directly. |
| `FROST_CALIBRATION_TRACE_PATH` | Records a calibration trace of one run for the [performance model](../perf-modeling/README.md); the other `FROST_CALIBRATION_*` variables choose the run, the window, and more output files |
| `FROST_CALIBRATION_TEST` | Limits the calibration capture to the runs of the registry test it names |
| `FROST_CPU_PERIOD_PS` | Enables `ASYNC_CPU_CLOCK=1` in `frost` builds; the real-program and debug benches drive the independent CPU clock with this period in ps |
| `FROST_CPU_PHASE_PS` | Initial CPU clock phase in ps when the independent clock is selected; default 700 |
| `FROST_ASYNC_CPU_CLOCK` | `1` enables the independent CPU boundary in `test_run_yosys.py` synthesis tests |
| `FROST_YOSYS_EQUIV_DIR` | Empty directory for frontend equivalence scripts, logs and witnesses (default is a pytest temporary directory) |
| `FROST_REUSE_DIR` | Turns on [reuse](#reusing-formal-and-synthesis-results) of formal and synthesis passes, with pass markers in this directory (a relative path starts at the repository root); unset or empty, every task runs and no marker is read or written |
| `FROST_SKIP_IMAGE_ON_ALLHIT` | Set the Actions repository variable to `0` to load the image for every simulator producer. The default is `1`. |
| `FROST_REUSE_TOOLS_ID` | The tool image's identity, required with `FROST_REUSE_DIR` (`python3 tests/ci_reuse.py image-id --archive <archive.tar>`) |
| `FROST_REUSE_FORCE` | `true` or `1` runs every task and refreshes its marker |
| `FROST_REUSE_MAIN_RUN` | The count of `main` runs; markers are reused only within a block of ten counts, and not in its first run |
| `FROST_REUSE_MAIN_LIFETIME` | The run that started the count of `main` runs; markers of another lifetime are not reused |
| `FROST_REUSE_NO_RTL` | `true` for a push marked [`[no-rtl]`](#landing-without-rtl); it reuses markers of the last ten counts |
| `FROST_REUSE_CANARY_SEED` | Run number (on `main`, the count of `main` runs) that selects the canary tasks |
| `FROST_REUSE_REPORT` | File that collects one JSON line per task: proved, reused, canary, failed |
| `FROST_NIC_MAC_CLOCKS` | Overrides the whole-SoC program or TestRIG default. `1` starts both NIC MAC clocks. `0` holds the clocks and clock-OK inputs low. The program bench fails on NIC register access in this mode. TestRIG uses harness RAM for device accesses and has the NIC port tied off. The ISA, torture and TestRIG runners default to `0`. |
| `MEMORY_LINK_STAGES` | Register stages between the hart and the cluster memory in `frost` builds (default 0). The `*_link1` registry entries run the memory-system programs with one stage |
| `MISALIGNED_HW` | Enables hardware completion of plain misaligned loads and stores to cached DDR. Defaults to 1 with the cached tier and 0 without it. Set to 0 to exercise firmware handling with either memory layout |
| `SIM_FAST_MAINT` | Clears coherent-array tags, coherence states and replacement bits in one simulation cycle and bulk-clears the L1I tag and replacement RAMs on reset and every invalidate-all (default 1). L1I invalidate-all clears the live flags for all rows of valid bits in one cycle in either mode. Data RAM is not cleared. Hardware uses 0. Coherent fences leave dirty L1D data available to home probes. The Physical address aperture (1 GiB / Bare access) CI job uses 0 with randomized start values to cover the real reset sweep |

### DDR timing and replay

Unit Tests A runs the standalone DDR timing variants. Their short runs fit
alongside the longer builds within the unit-shard memory and time budgets.

For whole-SoC runs, the last `-GDDR_MODEL_LATENCY`, `-GDDR_MODEL_LATENCY_JITTER`
and `-GDDR_MODEL_REORDER` values win individually. The runner applies registry
arguments before `FROST_VERILATOR_EXTRA_ARGS`. The `DDR_MODEL_LATENCY`
environment variable pins the base delay unless overridden by a parameter.
An empty value pins the default (80 cycles for the SoC). With no seed or
pins, the SoC uses 80, 0 and 0. Use these inputs for overrides. The runner
rejects raw DDR timing plusargs to keep the IRQ budget, calibration manifest
and simulator in sync. The HDL checks the effective values at startup.
Reorder must be 0 or 1 and the maximum delay draw must fit in 16 bits,
including up to 7 extra cycles with reorder enabled.

For an idle channel with READY high, the earliest response transfer is
`max(1, draw)` cycles after slot allocation in stress mode and one cycle
later in compatibility mode. See [the DDR service rules](../hw/rtl/lib/cache/README.md)
for queueing and pairing. The `axi_behavioral_memory_*` timing cases check
request, first offer and transfer edges against fixed schedules with distinct
read and write IDs. The reorder case also checks that an overtaking B response
stays stable under backpressure. The dense, DII and wide storage cases match
split-write responses by BID and check data readback. The Python AXI and line
peers draw 1 through `max_eligibility_delay` cycles to eligibility. Their
`timings` records separate this from the first offer and accepted beats.
Burst serialization, arbitration and backpressure can postpone transfers.

### Build products

See the [tooling guide](../docs/tooling.md#tool-versions) for the C++ compiler
defaults and overrides. CI takes `FROST_SIM_CXX` and `FROST_NATIVE_CXX` from the workflow's `env`,
which the planner, the model producers and every consumer read, so changing one
setting there moves all of them together with the model bundle keys and the
simulation reuse keys. `test_run_cocotb.py` cleans a build made by the other
compiler (and `hw/sim/native/Makefile` cleans stale objects and precompiled
headers when `.build-config` changes). A direct `make` in `tests/` does not, so
run `make -C tests clean` after switching.
Both the Tier-1 non-RTL digest (`tests/ci_config_identity.py`) and the
model bundle cache key (`tests/ci_sim_models.py`) include
`tests/cocotb_test_filter.mk`. `tests/ci_sim_reuse.py` also tracks it
through `tests/Makefile` and `tests/net10g/Makefile`.

The CI and multi-config sweep workflows pass `FROST_VERILATOR_PREBUILT_RT`
to both the image build and the simulation jobs. Leave it at `0` until hosted
comparisons include image build and transfer costs and cold simulation keys.
With `1`, the image builds six individual Verilator runtime objects in an
empty directory. The [runtime helper](verilator_runtime.py) checks the pinned
manifest, object bytes and ordered compiler arguments. Clang must select the
recorded target, resource directory, GCC installation and ordered include
paths after the clean model directory. Dependencies, symlinks and their
ancestors must match the recorded paths, belong to root and exclude group
and world writes. Direct CI consumers run as the checkout owner.

Only clean Clang `-Os` GNU C++17 coverage builds with VPI can use the objects.
The generated link order, model, harness and precompiled headers belong to
each build. The helper checks the values and origins of `SHELL` and
`.SHELLFLAGS` with the build's make flags before previewing compiler commands
with `make -n`. The default goal, `Vtop` and all six runtime targets must use
GNU make's defaults. The generated fragment checks them again before
installation. The only inherited assignments allowed in `MAKEFLAGS` are the exact
`frost` and `cocotb_tests.test_real_program` pair from the architecture
runners. The seeded DDR parameters are runtime inputs when they exactly
match the three timing settings filtered out of the Verilator command.
Additional make options, missing objects, writable paths, extra
inputs, trace, SystemC and scheduled delays use the stock generated rules.
The switch participates in the model and simulation reuse keys. Run
`make -C tests clean` when changing modes.

To qualify a tool update, use a scratch checkout and an image built with
`--build-arg FROST_VERILATOR_PREBUILT_RT=1`. Inside that image, review the
recipe, input paths and dependency and object digests. Run
`sha256sum /opt/frost-verilator-rt/v2/manifest.json` and set `MANIFEST` in the
scratch copy of `tests/verilator_runtime.py` to the candidate digest before
running `pytest tests/test_verilator_runtime.py` as the non-root checkout
owner. Confirm that `test_live_runtime` runs and passes. It checks the pin
before comparing stock, isolated and image builds. Adopt the candidate pin
only after verifying the three builds and reviewing their inputs.

The local native runner caches executables in `tests/sim_build_native/`.
It uses the CI model key with the checkout sources, build settings and
local tool versions. A different runtime seed can use the same executable.
Workers sharing `FROST_COCOTB_LOCAL_CACHE` use the same checks there.
A build publishes its executable and configuration together under a lock.
Run `make clean-local` in `tests/` to remove both default build directories.

Cocotb builds go to `tests/sim_build/`, and cocotb writes JUnit results to
`tests/results.xml`. A cocotb run passes only if the simulator
exits with status 0 and writes a fresh report with no failures or errors.
At least one test must run. If you specify `--testcase` or
`COCOTB_TEST_FILTER`, at least one executed case must match your regex
and any filter set by the registry. When invoking the runner outside
the `cocotb` and `pytest` shortcuts, clean `tests/` first
(`./scripts/frost.py run make -C tests clean`). If `doctor` reports a missing
tool or a version that differs from the Dockerfile, rebuild the image. If a
long program runs out of cycles, first measure a complete passing run with
an extended limit, then set its budget with headroom.

The small-L2 stress entries set per-run cycle budgets of 1,000,000 for
`drain_trapframe_test`, 3,000,000 for `restore_window_stress`, and 4,000,000
for `pde_return_hazard` through `COCOTB_MAX_CYCLES`.
`linux_irq_find_next_slot_test` sets a 1,000,000-cycle budget through the
same variable.

`memerr_test_seeded` pins both the DDR timing and random-start seeds to
`41317470809-test-verilator-10`. It checks fatal writeback twice with a
20-cycle reset between runs in BRAM, and once in DDR. The Cache management and memory
errors shard runs this entry alongside `memerr_test`, whose seeds come from the job.

Job C runs `test_memerr_decerr_rd_preserved_retry` with a 510-second
allowance. It injects a DDR DECERR and checks that the faulting load
preserves its destination register and retries the fill after MRET.
Job D takes `vec_fp_exec_v128` from Job C to keep the plans within budget.
The eviction addresses depend on a CSR result after FENCE.I and on each
preceding read, so speculative fills cannot warm the eviction set before
the target store installs.

The `bus_error_test` program has four registry entries that inject a DDR
read error. `ptw_fetch_bus_error_test` checks S-mode fetch walks at each Sv39
level and the trap address for a straddling 32-bit instruction.
`ptw_misaligned_bus_error_test` checks the upper-page trap address and
preservation of both halves of a split store.
`vec_ptw_bus_error_test_v256` checks the faulting element's `vstart` on
`vle8.v` and the trimmed `vl` on `vle8ff.v`.
`l2_prefetch_bus_error_test` trains L2 with dependent loads one line apart.
It checks the read-error counter and sticky status bit before a demand to
the same line checks the precise access fault and another counted read error.

The `async_hello_world`, `async_nic_loopback` and `async_dma_torture`
program configurations exercise equal periods with a phase offset, a
faster CPU, and a slower CPU. They run in both memory configurations in the
DMA, NIC and coherence shard. `axi_cdc` and `axi_cdc_256` stream all five
channels at 512 and 256 bits with 6/17 ns, 17/6 ns and phase-shifted 10/10 ns
clocks. They check six outstanding beats per stalled channel, progress on
the other channels, and ordered delivery through FIFO
wraparound and single-cycle READY pulses. Their reset cases flush traffic
at the RAM read, skid arrival and a stalled head in both assertion and
release orders, including a second pulse during release. `axi_cdc_reset_pair`
repeats the queued-traffic reset with either clock stopped.
`cdc_mailbox` checks coherent snapshots, cancellation of a stalled
receive, and handshake masking during reset.
`cdc_reset_pair` checks reset release with a stopped clock. It steps each
clock separately to check asynchronous assertion and the one-edge lead of
each synchronized reset tap. The unit
budgets allow 30 seconds for `axi_cdc_256` and 24 seconds for
`axi_cdc_reset_pair` pending hosted measurements. The
`soc_axil_async_1300`, `soc_axil_async_3000` and `soc_axil_async_7000`
targets check register mapping, subsystem reset, fabric reset, and
AWUSER-tagged Debug-Mode store mirroring across core reset at those CPU
periods in ps, with a SoC period of 3000 ps. The
7000 ps configuration runs in the unit-test CI job. The manual
`soc-clock-and-timer` shard runs the other two. These targets and
common-clock `soc_axil` check that a debug write to the unmapped address
`0x4003_1000` returns one stable DECERR response across an external core
reset. The controls check the same write without reset and without the
debug tag, respectively.
The mirrored BRAM store cases separate the instruction read and write
addresses by at least one SoC period and check that the write address
arrives while the read still owns the port. Their write response bounds
allow for the divided programming clock when the CPU runs faster than the SoC.
`soc_async_reset` checks retained writes and requires acceptance of a younger
debug write address while the second mirror word is stalled. After a reset
cancels that word, the bench checks the error response and watches through
a fresh mirror to ensure the cancelled word never reaches instruction memory.
`frost_async_reset` checks paired system reset with a stopped CPU or SoC
clock, the CPU edges on which the registered fabric and core resets assert
and release, and power-on reset with a stopped SoC clock. Both targets check that
cold reset waits for a delayed CPU clock while programming clocks continue.

`dma_cdc_reset` starts with a pending alias read and checks the first SoC
edge, all five FIFO reset pairs and both sides of each channel. It also
stops the SoC clock during `ndmreset` with a partial write and a stalled
read. The CPU stops after four or five release edges. Both clocks must
sample both pins high before either releases. Reusing the IDs must return
only fresh data and responses. `dma_cdc_reset_seeded` runs the first-edge
case with random startup state and no deposits. The bench parks the
clocks during initialization and asserts power-on reset before driving
the first clock edge. To repeat with another draw, set
`FROST_RANDOM_START_SEED` and run `dma_cdc_reset` with
`--testcase dma_cdc_first_soc_edge`.

`x3_ddr_init` and `vcu118_ddr_init` retain the board initializers' 16-write
limit. A peer accepting eight writes on ID zero holds off the next address
and data until B and checks release only after the last response.

`low_bram_fetch_presenter` checks retries, retargets and publication
holds. When readiness drops after a slow response is claimed, an unheld
successor must reach the memory pins without repeating the claimed response.

`memory_error_unit` checks saturation of all five counters, reports that
coincide with a write-one-to-clear on each status bit, corrected address
retention and reset during active writes and reports.

`x3_ecc_consumer` connects the poller to the real MMIO unit. It samples
reports on the consumer edge and checks sticky UE across boots, split
maintenance writes, delayed SLVERR and DECERR responses, interrupt enable
and simultaneous STATUS clear. The reader checks both errors on the
enable and subsequent reads. Both targets also inject EXOKAY, which is
invalid on AXI4-Lite, to check that the poller stops on any nonzero code.
The board peer permits only ECC_ON_OFF before core release.

The board reset benches use the physical tops with clock and DDR peers and a
four-word sweep. `vcu118_ddr_init_reset` interrupts split writes with SW5
and lock loss. It interrupts a pending CPU read and JTAG write, then the
replacement sweep, with UI reset on RVY or SW5 otherwise. With RVY it
checks the 16 CPU/4 edges and three CPU edges before transport release.
It sweeps calibration bounces around the release threshold
at all four CPU/4 phases. It stalls either half of a DDR JTAG write through
calibration loss and checks completion without a new write. It also checks
all four LED outputs across heartbeat
transitions, button presses and lock loss.
`x3_frost_reset` and `x3_frost_reset_div2` exercise the GTY clock path.
`x3_frost_reset_div3` and `x3_frost_reset_div4` select the MMCM. They stop
and restart clocks with pending writes and ECC reads, check the resets
and AXI offers at the interconnect, and test recalibration. A second UI reset
interrupts both the last divided hold edge and the release sequence. The X3 peer
shortens the poll interval to 16 cycles. It binds the production BRAM
loader, with models of its two generated AXI cores and a quiet time of 16 CPU
clocks. The bench checks the first uninterrupted reset interval, offers
write address and data in either order with stalls, and offers writes around
the release command. It stalls that command and cuts it off with a board
reset, after which the CPU stays held unless it had already left reset. It
also stops the clocks with half a write accepted or a write strobe high. A
write may reach the BRAM only after the CPU has been held for the full quiet
time; board reset during the clock stop blocks unsampled strobes, while a
staged write to the instruction copy whose strobe was already sampled before
the stop can still complete on the first returning CPU/4 edge while reset
holds the CPU.
The bench reads the command address while the core runs and while it is held.
It stalls and then accepts the AXI read response in both cases and checks
that the image-load reset state stays the same. The loader currently returns
zero on reads.
Three more loader cases run with both orders of the BRAM controller: strobes
after it accepts a write, and strobes before that, as in the generated core. A
write without byte enables directly behind the release command must keep the
CPU held until a new command. A release command holds the CPU until its OKAY
response is accepted. A write above the image must
not reach the BRAM, and the release key at an address that differs from the
command's in any upper bit must not end the hold. A fourth case runs with
both strobe orders and checks that EXOKAY, SLVERR and DECERR leave the hold
in place until another release command succeeds.
Two more cases (`test_reset_during_write_after_key_keeps_hold` and
`test_reset_during_half_write_after_key_keeps_hold`) model skewed asynchronous
reset arrival during a full or single-channel write directly behind the release
key and verify that the CPU remains held until a fresh release key. In addition,
`tests/test_image_load_hold.py` runs an unbounded SBY ABC PDR proof
(`test_hold_survives_reset_skew_proof`) across every skewed reset arrival order
within one CPU/4 clock. Without RVY it proves that the hold survives and that an
uninterrupted key with no new write offered ends it exactly two CPU/4 edges
after the key's OKAY response. Only a write offer can restore the hold after
release. The proof rejects design logic outside the reset synchronizer
and startup timer that reads an unskewed reset at any of its three stages.
Planted-fault negative controls
(`test_hold_proof_catches_planted_faults`) check the proof itself.
`test_ddr_image_interlock` exercises the RVY loader and DDR guard at both
board capacities. It checks refused bursts, status access, a stalled CPU
response, and a release command while the DDR address channels stall.
`bram_ownership` connects the loader, at its default quiet time, to `soc_top`
and the CPU's AXI master. It holds a CPU store to low BRAM behind a cache
writeback whose DDR address, data or both stall for 4,500 or 9,000 CPU clocks,
then writes the same row over JTAG. The store must land first, the JTAG data
must remain, and a second image load must wait again. The hold command must be
answered only after such a store has landed. With RVY it also waits for
the outstanding write response after address and data acceptance.
With a DDR that never accepts,
nothing is written. The BRAM controller's model uses the generated core's order.
Both boards require 20 good CPU clocks after the last sampled calibration
drop. X3 also checks at least 16 overlapping CPU/4 reset edges, including
after a second UI reset with both CPU clocks running. It checks loss of a
pending ECC read on a controller UI reset and a delayed reply through
calibration loss alone. A separate negative control discards accepted sweep
work without signaling reset and verifies that the CPU stays held. The
models exercise these inputs independently of the generated IP. Missing
setup, early releases and timeouts fail the run.

The clock cases in Unit Tests H use the same board fixtures. Their registry
entries set `-DFROST_BOARD_CLOCKS`, `--timing` and `--assert` to compile
the production clock modules in place of the directly driven clock ports.
Run one configuration with `./scripts/frost.py cocotb <key>`.

* `vcu118_clock_<hz>` accepts `100000000`, `162500000`, `200000000`,
  `240000000`, `250000000` and `280000000` for `<hz>`. A digital MMCM
  derives both output clocks from the configured multipliers and divisors.
  It starts them during acquisition and requires four feedback edges for
  lock. The test counts CPU, CPU/4 and free-running 150 MHz edges over 480
  reference periods at startup, after reference loss and after pressing
  SW5 with the reference running or stopped. It checks DDR reset and
  rejects a deliberate swap of the two CPU clock counts.
* `x3_cpu_clock_gty_div1` and `x3_cpu_clock_gty_div2` drive the wizard
  through both calibration orders, two timeouts, stale completion, loss
  of completion with TXOUTCLK stopped and running, and loss of the
  calibrated lock alone. The fixture scales the timeout to 24 supervisor
  cycles and reset-all to five. It offsets the two TX pulses per supervisor
  cycle from the sampling edges. The test checks both user-clock enables,
  the clock ratios, lock on the second qualified CPU edge, its loss on the
  edge that stops the buffers and the exact reset intervals. Its negative
  control shortens a recorded reset pulse by one cycle.

These fixtures check digital wiring and sequencing. The acquisition times,
clock phases and generated IP responses are simulation choices. Run
`./scripts/frost.py pytest -k test_board_clock_guard` for the separate
Fast Python checks. Each legal configuration must advance past time zero.
An unsupported rate, divider outside 1–4 or pulse width outside 1–24 must
stop with the corresponding clock module's diagnostic.

`frost_reset_release` checks the reset pipelines in FROST. Its explicit
external-DDR variants `frost_reset_release_x3` and
`frost_reset_release_vcu118` use the respective 64 and 32 KiB instruction
caches. They exercise the 30- and 31-bit apertures with the core held
during scrub responses. BRAM programs then demand a line,
dirty it and force its eviction. The X3 variant also replays short pulses
directly at FROST, checking the first BRAM byte delivered to the UART
with initially empty FIFOs. The VCU118 variant holds a read SLVERR and
a write-back DECERR under backpressure in separate boots without an ECC
reader. It also checks DMA and scrub read errors, a fatal writeback
during an active fill and recovery after a core reset. Unit Tests A runs
the X3 variant and Unit Tests C runs the VCU118 variant.
Initial local runs including
compilation took 134 seconds for X3 and 91 seconds for VCU118. Run them with
`./scripts/frost.py cocotb <name>`.

`ddr_reset_distribution` and `ddr_reset_distribution_async` check the external
DDR reset with common and independent CPU clocks. Both entries enable RTL
assertions. They pulse fabric reset with the SoC clock stopped and repeat
the request during release. With a common clock the five output
controls isolate immediately. With independent clocks both CPU resets
assert by the third CPU edge. The bench scores both sampler stages and
distribution on each returning edge. For a single settled pulse the raw
mask drops after edge 5, distribution after edge 8, the bridge after
edge 9 and the CPU after edge 10.

`platform_dma_reset` and `platform_dma_reset_async` run a DMA copy from
BRAM firmware with the external DDR transport active. Each interrupts a
pending coherent read or write with a core-only reset lasting one SoC
clock. The common-clock test also straddles a single edge with a 2 ps
pulse. The independent-clock test pulses reset for one simulation tick
entirely between edges, and requires each reset it raises on the third
edge of that reset's clock. Both check the bridge and ingress reset edges,
compare all CPU reset leaves with the SoC's CPU reset, reuse the read and
write IDs after release, and check the copied byte and the returned credits.
The independent-clock bench also interrupts a live read or write with a
DDR-only pulse between clock edges and checks reset in both domains.
`platform_dma_reset_async_hw_init` runs the same cases with the hardware
L2 set walk. `frost_reset_release` checks the reset synchronizers and their
consumer edges, then runs a cached load from BRAM firmware. Its L2 monitor
starts after the startup reset pipeline settles (five divided-clock rising
edges), while the platform and L2 array are still in reset, and checks one
complete initialization walk.
The `frost_reset_release_hw_init` variant checks all 8,192 L2 sets and
covers the load reaching the home during the walk. Both benches arm RTL
assertions while L2 is still in reset, immediately before releasing the DDR
and system reset inputs, and check that they remain armed after the load.
The hardware-initialization keys are CLI-only because each needs a separate
full-platform or full-system build. They log initialization cycles and
request offers observed during the walk.

`platform_ext_ddr_reset` and `platform_ext_ddr_reset_link` interrupt external
DMA and AXI4-Lite traffic with a DDR reset. The CLI-only
`platform_ext_dma_b_visibility` uses the same external DMA path and a
32-byte L2 line build. It holds the real home's last Release for a four-beat
write, checks the stalled response and immediate byte-for-byte readback,
and checks that a last-line fill error produces one SLVERR B.

`platform_ext_ddr_reset` and `platform_ext_ddr_reset_link` distinguish a
stalled external DMA fill AR from an accepted DDR read with the old data
queued. A conflicting streaming write forces a dirty victim. Separate pulses
interrupt AW alone, W alone and a paired DDR write waiting for B. The tests
reuse the external DMA IDs and check fresh data, with zero or one link stage.

`ddr_dma_reset` and `ddr_dma_reset_link` interrupt a coherent read or write
when its completion is due, or a fresh DMA request when the bridge offers it.
They use external DDR, zero or one coherent link stage, and pulses of one,
two, three and eight clocks. Each checks the old owner and credits, then
requires restarted firmware to copy a new byte through the same IDs.
They also exercise an outstanding request, a stalled DMA register read
and the hart's translated Svpbmt non-cacheable loads and stores. The
store case between AW and W observes the buffered W at the coherent
bridge, since the mux can accept both channels together from the hart.
`ddr_dma_reset_stopped` exercises those paths through `frost` with a
reset pulse entirely inside a clock stop and checks the first resumed edges.
It also stalls a DDR read until the decoder buffers the address, then
holds ARREADY high across the clock stop. The external DDR request VALIDs
and response READYs must drop before any clock edge and remain low on the
first resumed edge through the sampled transport reset. Restarted firmware must copy a fresh byte.

`./scripts/frost.py cocotb memory_cdc_late_alias_core_reset` tests
`platform_top` with a 1.3 ns CPU clock, a 3 ns SoC clock and external DDR.
A non-cacheable Sv39 leaf sends a byte load to
`0xC000_0000` (AXI ID 32). With no reset it must fetch the cold line at
`0x8000_0000` and deliver `0xa5`. A CPU-only reset during local state 6 must
drain the aborted reply without publishing it and allow the rebooted hart
to repeat the load.

The [original queued-read trace](fixtures/memory_cdc_late_alias_core_reset_trace.txt)
shows how the boot fetch once blocked the cold fill. The queued read and
store pulse CPU reset after pushing the request into the crossing, with
the SoC clock paused. When it restarts, the request reaches the slave
while both core resets are held. The queued-at-release cases hold the
slave's local port busy until the resets release. The SoC clears the
abort before starting the alias. The read test
requires a DDR fill and its `0xa5` data while ID 32 is stale. The master
must discard the old alias reply before issuing the reboot fetch. The new
hart must repeat the page walk and receive `0xa5` from the resident line
within 4,096 CPU cycles. The test checks both coherent reads and the
single DDR line fill.

The stalled-AR cases hold DDR ARREADY low with an older speculative cold
read in the SoC's AR skid buffer and the alias queued behind it in the
crossing's AR FIFO. The no-reset control releases ARREADY and completes
the original alias load. The reset case holds the core-reset request
high for 24 SoC clocks while DDR ARREADY stays low. It releases ARREADY
after both core resets fall. The bench records CPU-side AXI read
transfers and their replies. The stale mask must match the unanswered
reads abandoned by core reset, including any queued fetch. A reply
accepted on the first reset edge retires its ID on that edge. All old
responses must drain before the reboot fetch, and the older DDR response
must drain before the alias fills its line. The rebooted load returns
`0xa5` from the line filled by the old alias.

The store cases write `0x39` to the same byte. A fenced BRAM marker
makes the rebooted hart skip the store. A halfword load checks the
target byte and its unchanged neighbor (`0xd2`). With no reset the
store must complete normally. Reset at the start of state 6
aborts the store before it reaches the coherent ingress, leaving `0xa5`.
With AW and W still queued at reset, the home must fill the line and
merge the byte once if the alias starts after release. Only the old B
response can retire stale ID 32. The test checks that the master discards
it, the rebooted hart issues no write and its load returns `0xd239`
without another fill of that line. A separate case lets the queued store
start while the SoC's core reset is asserted. It requires an aborted B,
no coherent write and a rebooted read of the original `0xd2a5`.

`./scripts/frost.py cocotb memory_late_alias_core_reset` runs cold loads
and byte stores through the DDR alias with an external DDR model and a
shared CPU and SoC clock. A one-edge reset at master acceptance lets
the old access fill the line. The active-alias reset and the two- and
twenty-edge acceptance resets abort the old access before it reaches
the coherent home. The old reply drains before the restarted core
fetches instructions. The controls run without reset.

On restart, a BRAM marker skips the store. Two alias reads check every byte
of the two home responses. The line includes the changed byte after a
completed store and its original contents after an abort. The core publishes
the corresponding halfword from each sector. Short pulses exercise behavior
below the platform's 20-clock reset minimum. The common-clock cases run in the manual
[Extended Cocotb alias-core-reset shard](#extended-cocotb-cache-checks).
The split-clock cases run in Unit Tests G.

### Board PHY interfaces

Select one app-free case with `./scripts/frost.py cocotb <key>`. Unit
Tests H runs these cases with assertions enabled. The same board fixtures
connect the real wrappers to the subsystem ports. The full wrappers keep the
production timer values.

* `vcu118_eth1g` connects the Clause 22 PHY peer to the management pad
  and drives a digital PCS. It checks the reset and settle intervals,
  bootstrap writes, receive-counter polling and the two clock-OK pins over
  all combinations of TX lock, RX lock, PCS reset and clock enable before
  and after initialization. It compares GMII bytes, errors, status and
  registered link loss mid-frame at 1, 10 and 100 clocks per byte.
  It repeats the bootstrap after SW5 and MMCM lock loss entirely inside
  a stopped management clock interval.
* `x3_nic_gty_supervisor` and `vcu118_nic_gty_supervisor` use short timers
  to move synchronized block lock across the first and tenth retry and
  collide RX-only completion with a one-sample or persistent PLL loss.
  A one-sample loss during drain, loopback settle or the reset pulse must
  also trigger a full restart without shortening an active pulse.
  The tests change loopback at PCS completion and at the last drain
  sample, request a PHY reset with a loopback change or during settling,
  and check the new drain interval and the selected reset pulse.
* `x3_nic_gty_mac` and `vcu118_nic_gty_mac` connect the production
  supervisors to the 10G MAC in raw loopback. They stop the receive clock at
  each point of a frame, drop RX reset done for 100 ps and resume after gaps
  shorter and longer than the clock watch. Words written to the receive FIFO
  after the loss must not reach the core, including a frame end held in the
  pipeline and a beat waiting for a full FIFO. The next frame must arrive
  intact. They also write on the first returning receive edge, with room in
  the FIFO, while the NIC sees the clock-OK fall later than the XDC bounds on
  that path allow. They restart the MAC before, during and after the last beat
  of a transmitted frame. Every TX valid, ready, buffer write and flag must
  change on a TX clock edge, and the FIFO, the MAC and its frame buffer must
  agree on every beat.
* `x3_nic_gty` and `vcu118_nic_gty` connect the production supervisors
  and raw registers to the wizard ports. A digital cable returns sampled
  TX words under an independent RX clock. It drops one bit then 63 bits
  in a stream of 64b/66b sync headers and payloads. The test checks both
  registers, walking bits, continuous validity, loopback encoding, clock
  permission edges, PHY reset and the first block with signal permission
  after each recovery. It also drops RX completion briefly while the
  recovered clock is stopped. RX clock-OK must fall at once and stay low
  for the whole stretch, and signal permission must fall when that clock
  returns. The cable injects slip because the wrappers expose
  raw data. The soft PCS handles block alignment.

Use `./scripts/frost.py pytest -k test_x3_nic_gty_supervisor_guard` for
the separate configuration checks. The minimum legal settings reach time
one. Short millisecond and timeout settings stop at the corresponding
guard. Zero retries cause Verilator to reject the zero-width cast before
simulation. The test checks that diagnostic on the full module and runs
the declaration and initial block verbatim with zero and one retry.
The [supervisor proofs](../formal/README.md#gty-supervisors) check retry
and reset ordering with short timers.

## Coverage

`FROST_COVERAGE=1` builds simulations that use `tests/Makefile` with
Verilator line and branch coverage and the [RTL cover points](#cover-points).
`FROST_COVERAGE_TOGGLE=1` adds toggle coverage, which counts each bit's
rises and falls for every signal of at most 256 bits, Verilator's default
limit, including the elements of unpacked arrays.
`FROST_COVERAGE_TOGGLE=control` limits it to control
signals of at most 8 bits: scalar ports and scalar registers written by
nonblocking assignments whose names match the patterns in
[coverage_toggle.json](coverage_toggle.json), and enum state registers. It
leaves out clocks, formal, debug, reference and coverage bookkeeping, and
`hw/sim/`, as well as data buses, memories, counters and combinational
temporaries. Other declarations on a source line with a selected signal or
a covered statement are included too, within the same limit. To select
them, `coverage_toggle.py` elaborates the design and writes a Verilator
configuration file, `coverage_control.vlt`, into the simulation build
directory. Both toggle settings preserve line and branch coverage and the
cover points.

These switches apply to the cocotb backends, including TestRIG. For generated
vector programs use `--rtl --simulator verilator` to collect coverage. Each
covered run writes a file named after its test to `tests/coverage/` or
`FROST_COVERAGE_DIR`. The `cocotb` and `pytest` shortcuts leave those files
in place when cleaning. Parallel workers write into
`w0/`, `w1/` and so on and share a single `runs.txt` in the selected
directory. Pass that directory to `coverage_report.py merge` with
`--require-runs` to check every launch. Use `coverage_report.py report`
to summarize the files.

```bash
FROST_COVERAGE=1 FROST_COVERAGE_TOGGLE=1 ./scripts/frost.py cocotb load_queue
FROST_COVERAGE=1 FROST_COVERAGE_TOGGLE=control ./scripts/frost.py pytest -k '[dma_torture] or [nic_loopback]'
FROST_COVERAGE=1 ./scripts/frost.py run python3 tests/test_testrig.py --tests 20
./scripts/frost.py run python3 tests/coverage_report.py report tests/coverage
```

The report goes to `tests/coverage_report/`. `coverage.dat` is the merged
data, which `verilator_coverage` reads, and `coverage.info` holds its line and
branch coverage in lcov format, with paths relative to the repository root,
for `genhtml` or an editor. `summary.md` gives the totals, each module's
line, branch, and toggle coverage, and every cover point with its hits, in
all runs and in whole-SoC runs (the programs, the ISA suites, and TestRIG),
naming the cover points that no run hits and those that only unit benches
hit. A module's figures combine every parameter set it was built with.
A toggle point is one direction of one bit. The report counts each point
once, adding its hits across runs, and its whole-SoC toggle figures use
only the points that whole-SoC builds collected. A point that a run
collected but never hit is uncovered, and a point that no run collected is
left out of the total, so whole-SoC figures from the control set cover
control signals only.
`--annotate` also writes copies of the sources with each line's count.
Annotation requires the source files at the paths recorded in `coverage.dat`.
The report lists all missing source paths together and exits before annotation.
`merge` combines files without the report. Both commands count each resolved
input file once, even when the supplied paths overlap.

```bash
./scripts/frost.py run python3 tests/coverage_report.py merge tests/coverage --output all.dat
```

Coverage builds run single-threaded. With `FROST_COVERAGE_TOGGLE=0`, a `frost`
build exposes only the signals in `hw/sim/frost_cocotb_visibility.vlt`, as a
plain build does, and keeps each `always` block whole (`-fno-split`). Toggle
coverage and unit benches expose every signal (`--public-flat-rw`). Both kinds
of `frost` build register the same line, branch, and user points. Between them,
compare whether a point was hit, not its count, because each evaluates
combinational logic on its own schedule. Splitting the blocks would also change
which branches are counted before the logic settles at time zero.

Coverage builds can take several times longer than plain builds, depending on
the workload and host load. The full toggle set adds substantially more
simulation overhead and can produce coverage files of hundreds of megabytes.
With `FROST_COVERAGE_TOGGLE=control`, CoreMark simulates about a quarter
slower than with `FROST_COVERAGE=1 FROST_FULL_VISIBILITY=1`.

### Cover points

Cover points mark microarchitectural corner cases that a test can pass
without reaching. Each is a `cover property` named `cover_<event>`, with a
comment that describes it, inside `` `ifndef SYNTHESIS `` and
`` `ifdef FROST_COVERAGE ``. Only a `FROST_COVERAGE=1` build defines
`FROST_COVERAGE`, so synthesis, the formal targets, and simulations without
coverage never see the cover points. The count of a module with several
instances, such as the L1D, L1I, and L2 instances of `frost_cache`, adds up
all of them.

| Module | Cover point | Event |
| --- | --- | --- |
| `lq_coherence_port` | `cover_dma_write_replays_load` | A DMA write invalidates a line that an executed, unretired load read, and the load is flagged for replay |
| `lq_coherence_port` | `cover_dma_write_replays_pending_observation` | A load observation arrives on the invalidation pulse and matches one cycle later. Only the standalone unit test drives this case. The hart holds the load queue throughout invalidation |
| `lq_coherence_port` | `cover_dma_admission_waits_for_atomic` | A DMA write's admission waits for an AMO or LR between its read and its write |
| `lq_coherence_port` | `cover_dma_admission_clean` | A DMA write's admission finds its line clean |
| `lq_coherence_port` | `cover_dma_admission_held` | A DMA write's admission finds its line held |
| `lq_coherence_port` | `cover_dma_admission_waits_for_sc` | A DMA write's admission waits for an SC at the ROB head or still draining |
| `lq_coherence_port` | `cover_sc_held_by_dma_write` | An SC at the ROB head waits because a DMA write holds its line |
| `load_queue` | `cover_dma_write_clears_reservation` | A DMA write to the reserved line cancels the LR reservation |
| `load_queue` | `cover_dma_write_hits_lr_in_flight` | A DMA write to the line of an LR in flight, which then sets no reservation |
| `load_queue` | `cover_dma_write_hits_load_in_flight` | A DMA write to the line of a cached load in flight, whose data then does not fill the L0 |
| `load_queue` | `cover_head_load_evicts_staged_load` | The ROB-head load takes the staging register from a younger staged load |
| `load_queue` | `cover_nonhead_load_evicts_staged_load` | An older non-head load takes the staging register from a younger staged load |
| `load_queue` | `cover_oldest_higher_slot_selected` | An older non-head eligible load at a higher physical index beats a younger lower-index load |
| `load_queue` | `cover_cdb_oldest_higher_slot_selected` | An older data-ready load at a higher physical index beats a younger lower-index load for CDB issue |
| `load_queue` | `cover_staged_load_yields_to_amo` | A staged load gives up the staging register to an older AMO that has not written |
| `load_queue` | `cover_load_waits_for_unforwardable_store` | A load overlaps an older store that cannot forward to it, so it waits |
| `load_queue` | `cover_cached_load_slots_full` | Every cached-load slot is busy, so no load launches |
| `load_queue` | `cover_flushed_cached_load_drained` | The response of a flushed cached load arrives and is drained |
| `load_queue` | `cover_cached_response_held` | The router holds a cached response behind a low-BRAM or device response |
| `dispatch` | `cover_store_waits_for_full_sq` | A store waits at dispatch, in either slot, because the store queue is full |
| `dispatch` | `cover_load_waits_for_full_lq` | A load waits at dispatch, in either slot, because the load queue is full |
| `data_mem_request_router` | `cover_flush_cancels_parked_device_read` | A full flush cancels a device read parked before accept |
| `trap_unit` | `cover_memory_order_replay_taken` | A memory-order replay restarts the load at the ROB head |
| `trap_unit` | `cover_interrupt_waits_for_device_read` | An armed interrupt waits while a device read is at the ROB head |
| `trap_unit` | `cover_interrupt_waits_for_amo` | An armed interrupt waits while the atomic shield is active |
| `wfi_commit_guard` | `c_wfi_armed_before_atomic` | A waiting interrupt arms after WFI retires and holds the next atomic before issue |
| `wfi_commit_guard` | `c_wfi_admitted_atomic_retained` | An admitted atomic keeps its shield and stays unheld while a take is armed |
| `wfi_commit_guard` | `c_wfi_back_to_back_atomic_deferred` | Drain wait holds the next atomic when the prior commit and inherited shield are both set |
| `wfi_commit_guard` | `c_wfi_precise_gap` | A deferred head atomic with a pending uncached store stays unshielded across the drain-wait-to-armed gap |
| `wfi_commit_guard` | `c_wfi_admitted_store_shield_under_irq` | An already-admitted head atomic acquires the store-side device shield (with no parked device read) while an interrupt drains or arms |
| `wfi_commit_guard` | `c_deferred_store_take`, `c_parked_take` | An armed interrupt takes with an SC held at the pre-arm boundary or a parked device read hidden by the start hold |
| `wfi_commit_guard` | `c_load_service`, `c_store_service`, `c_atomic_service` | A shielded load, precise store or coherent atomic retires at the five-cycle deadline |
| `wfi_commit_guard` | `c_vector_service`, `c_assist_release`, `c_home_release`, `c_withdrawal` | An armed request reaches the deadline and takes after service or is withdrawn |
| `wfi_commit_guard` | `c_timer_withdrawal_releases_atomic` | MTIP withdrawal drops the arm and releases the same held atomic before any trap, flush or retirement |
| `wfi_commit_guard` | `c_step_takes_after_vector_drain` | A single-step halt waits behind vector memory and then takes at the following AMO head |
| `wfi_commit_guard` | `c_m_masked_pending`, `c_s_masked_pending` | An armed interrupt or debug halt takes at the deadline while an M- or S-target class has a globally masked pending source |
| `frost_cache` | `cover_read_takes_waiter_seat` | A read of a line with a pending miss takes a waiter seat |
| `frost_cache` | `cover_read_takes_later_waiter_seat` | A second read joins a miss slot that already has a waiter (the L2) |
| `frost_cache` | `cover_read_waits_for_waiter_seat` | A read waits because every seat of its line's miss slot is taken |
| `frost_cache` | `cover_miss_waits_for_way` | A miss waits because a miss slot owns every way of its set |
| `frost_cache` | `cover_write_merges_into_miss` | A write merges into the pending write-allocate miss of its line |
| `frost_cache` | `cover_fill_waits_for_writeback` | A miss waits to fetch until a writeback of its own line is acknowledged |
| `frost_cache` | `cover_writeback_takes_starvation_turn` | A writeback takes the request register from a pending fill on its starvation turn |
| `frost_cache` | `cover_fill_withheld_by_probe` | A held PROBE_INVAL withholds the fill of a miss on its line (the L1D) |
| `frost_cache` | `cover_probe_waits_for_writeback` | A probe waits for a writeback of its line (the L1D) |
| `frost_cluster_cache` | `cover_demand_read_meets_prefetch` | An L1D read reaches the L2 while the prefetcher's read of the same L2 line is outstanding |
| `line_port_arbiter` | `cover_starved_port_granted` | A port that waited through the starvation limit wins over a request of higher priority |
| `frost_cache` | `cover_write_merge_on_fill` | A store merges into its miss slot on the successful fill-response edge |
| `frost_cache` | `cover_waiter_on_fill` | A reader attaches to its miss slot on the successful fill-response edge |
| `frost_cache` | `cover_fill_retries_tag_lookup` | A fill installation crosses a delayed tag response for the same set and forces a retry |
| `frost_cache` | `cover_read_error_with_waiter` | A failed read fill has an attached reader that must also receive the error |
| `lq_l0_cache` | `cover_dma_invalidation_overrides_fill` | DMA invalidation clears the four indexed dwords while a response fills one of them |
| `lq_l0_cache` | `cover_amo_invalidation_overrides_fill` | AMO invalidation and a response fill target the same dword |
| `lq_l0_cache` | `cover_store_update_displaces_fill` | A store update takes the RAM port from a response fill at another index |
| `dmmu` | `cover_tlb_hit_with_walk_response` | A DTLB hit resolves an operation while a matching walker response arrives |
| `dmmu` | `cover_stale_walk_fault_with_live_op` | A walker fault arrives while a live operation holds a different VPN, or the same VPN before its own request is accepted |
| `dmmu` | `cover_flush_on_walk_response` | Recovery kills the operation on its matching walker-response edge |
| `ptw` | `cover_discard_on_read_accept` | A PTE read is accepted on the edge that discards its walk |
| `ptw` | `cover_discard_on_read_response` | A PTE read response arrives on the edge that discards its walk |
| `ptw` | `cover_interior_pte_read_error` | A PTE read fails after the walker follows a valid parent pointer |
| `trap_unit` | `cover_interrupt_over_memory_replay` | An interrupt takes priority over a pending memory-order replay |
| `trap_unit` | `cover_wfi_wakes_without_enabled_interrupt` | A raw pending source wakes WFI while neither interrupt class is latched |
| `imsic_file` | `cover_msi_reasserts_claimed_identity` | An MSI sets the identity that a same-cycle claim clears |
| `imsic_file` | `cover_msi_over_eip_clear` | An MSI sets a pending bit that a same-cycle CSR write clears |
| `pd_stage` | `cover_pd_slot2_taken_redirect` | A slot-2 conditional branch redirects to its target on a tagged match (or, with `SLOT2_BIMODAL` set, on its bimodal bit) against a not-taken BTB prediction |
| `pd_stage` | `cover_pd_slot2_not_taken_veto` | A slot-2 tagged conditional-branch match vetoes a taken BTB prediction to the fall-through |
| `pd_stage` | `cover_pd_slot2_redirect_held_through_stall` | A slot-2 conditional-branch direction redirect is asserted during a front-end stall |
| `pd_stage` | `cover_pd_slot2_candidate_lost_to_flush` | A registered slot-2 conditional-branch direction candidate is cleared by a pipeline flush |
| `backing_btb` | `cover_backing_btb_s1_slot1_hit` | A shifted lookup serves slot 1 from image 1 |
| `backing_btb` | `cover_backing_btb_s1_slot2_hit` | A shifted lookup serves a same-word slot 2 from image 1 |

Only the load queue's unit bench reaches two of them, because the whole SoC
never builds the state they check. For `cover_dma_write_hits_lr_in_flight`,
the coherence port admits a DMA write only when no LR on its line is in
flight, and the load queue holds LR launches on the line until the write is
released. For `cover_staged_load_yields_to_amo`, dispatch allocates
load-queue entries in program order, so a load's older AMOs are already
pending when it is allocated, and a load blocked by one is never staged.

Three cover points can be reached only from their unit benches. The trap
unit's WFI point checks its standalone interface: `cpu_ooo` ties that
interface's start input low and handles WFI in the ROB. In the integrated
core an AMO cannot meet an L0 fill: older loads have responded before the
AMO reaches the ROB head, younger loads wait for its write, its own read
does not fill the L0, and a response whose saved drop flag is set cannot
fill it. The data MMU's hit with a matching walk response checks a
defensive priority: the shared walker serves one request at a time, the
data MMU requests a walk only on a miss, and only a successful data-walk
response installs a DTLB entry.

To add one, write the `cover property` in its module's cover-point block,
or start one at the end of the module, and add a row here.

## CI Integration

The [CI workflow](../.github/workflows/ci.yml) uses the pinned Docker
image for most jobs. The ASIC flow uses its own image in a separate
[workflow](../.github/workflows/asic.yml).

A pull request starts no run by itself. Adding the `run-ci` label runs the CI
workflow, and `run-asic` the ASIC flow's synthesis and floorplanning, on the
commit that merges the pull request's current head into `main`, which a pull
request's run checks out. For CI and ASIC, other labels run only their job
selection; adding a label again cancels that workflow's run in progress on the
pull request. To run again after a later
push, remove the label and add it again, or start a manual run of the workflow
on the branch. The separate [frontend equivalence workflow](../.github/workflows/yosys-equivalence.yml)
also follows `run-ci`, selects changed modules against its baseline, and checks
the complete inventory weekly. Pushes to `main` run regular CI; after `CI` completes on `main` (unless
cancelled), both the ASIC flow and frontend equivalence run on that `CI` commit.
They can overlap the next CI run. Frontend equivalence serializes all ordinary
runs behind a six-runner gate, with a separate two-runner weekly queue; setup,
image cleanup and recording also fit inside those gates, bounding total usage at eight.
Its outer main queue preserves an active run and the latest waiting run, and
pull requests cancel earlier runs on the same label. Main CI and ASIC also retain
one running and one waiting main run. In CI, a push that is marked
[`[no-rtl]`](#landing-without-rtl) runs beside them in a group of its own. The
ASIC flow and the equivalence workflow queue its commit like any other.
Use `./scripts/frost.py check` for local lint and the fast Python test
selection used in CI. CI prepares the lint dependencies and supplies
the vector performance baseline for its run.

The AXI Checker Four-State job runs on Ubuntu in regular CI. It installs
`iverilog` (which supplies `iverilog` and `vvp`) and `python3-pytest`.
Run the same eight required cases from the repository root with both
simulator commands on `PATH`.

```bash
python3 tests/ci_required.py axi-four-state
```

The required runner checks for one executed pass per case and rejects
any skip. Fast Python skips the cases when an Icarus command is absent.

Regular CI also runs `tests/ci_required.py` in the image. The `negative`
group requires all 19 expected failures, including the 14 AXI4-Lite checker
probes, to produce the intended diagnostic.
The `reference` group runs the integer, FP and crypto legality checks and
three full vector inventories, including all 20 rotation selections
at each width. It requires all nine legality comparisons across VLEN 128,
256 and 512. The `controls` group sets
`FROST_RVV_TESTS_RTL=1` to check native parity, corrupt data and modified
RTL. The `dependencies` group fetches CoreMark, CoreMark-PRO, the architecture
suite and riscv-tests including its environment. It builds all four static
Linux CoreMark programs and tests rejected profiles on both ports. It checks
the release/debug rebuild, image bytes and bounds, references and source
inventories. It also runs all 17 [benchmark fault-injection cases](test_riscv_benchmark_checks.py)
on Spike. Each case requires the original driver to pass and the driver
with an injected fault to fail. The Linux producer runs the `kernel` group
on the actual Debian kernel. Each named pytest ID needs an executed pass.
The `bridge` job requires every collected Linux serial test to pass. It also
requires a nonempty Node suite with zero failures, skips, cancellations or TODOs.

### Cocotb registry ownership

Fast Python [checks every registry key](test_ci_ownership.py), including
cases excluded from pytest. Each key needs one primary owner in regular
CI, a manual job or `LOCAL_ONLY`. DDR and toggle reruns must have a BRAM
owner. Six exact aperture unit checks repeat ordinary coverage. Service
captures belong to their ten manual jobs. The six failure probes use
19 required pytest checks that validate the expected diagnostics.

`LOCAL_GROUPS` lists each local spelling and the reason for keeping it
local. It includes specialized clock, visibility, cache and vector builds
that still need separate cold timings, and the DMA lock and cache
measurements used for local comparisons. Three full soaks exceed the scope
of the bounded simulation jobs. `amo_irq_torture` runs 24,000 bursts of
64 AMOs per boot and `amo_irq_torture_jitter` fixes DDR jitter at 19 cycles.
`tick_torture` needs at least 589,824 timer periods of 8,192 clocks per boot.
Regular CI runs `amo_irq_torture_sim` and `tick_torture_sim` instead.

The audit also checks slow and Cocotb pytest discovery under both
`tests/` and `fpga/ooc/tests/` against these jobs
and standalone runners. Some developer checks stay local.
`test_primitive_pin_fault` injects LUT or clock-enable
faults into private copies of the [primitive comparisons](../formal/README.md#primitive-twins).
CI runs the unmodified proofs and covers. `test_rtl_sample` exercises a small
subset of the generated vector campaign. `test_home_lookup_calibration` checks lookup latency and
initiation interval at two RTL revisions and uses `FROST_LOOKUP_CALIBRATION_REV`
to select the current revision. `test_native_exactness_and_checkpoints`
requires a separate savable build and an extra live CoreMark run.
`test_seeded_ddr_coremark_parity` compares native and cocotb runs of DDR
CoreMark locally with the same power-up seed, with and without request
stalls. The native CI job checks the portable runner with `--ci`. The
[Linux stress suite](test_linux_stress.py) boots one-hart QEMU guests from
a locally built Buildroot image to check perf counters and vector context.
`test_scrub_recovers_from_amo_access_fault` boots the pinned RISC-V kernel
under QEMU with Zicbom and checks AMO access faults, a cache-clean page
fault and concurrent scrubbing.
`test_refused_reads_under_linux` boots the same kernel with two CPUs and a
model of the memory error unit. It checks that refused reads reach their
fault, also while the driver is removed and bound again.

### Physical address aperture jobs

The 15 regular jobs exercise 1, 64 and 128 GiB. At 64 GiB the unit job
runs both `dma_test_engine_wide_64g` and `dma_test_engine_wide`. They share
an elaboration and each needs its own passing result. At every aperture
the bench checks that the legacy source, destination and status words
are read-only in wide mode. It aborts stalled reads, fills and status
writes with and without acceptance on the abort edge. Only accepted
requests need a response before the error interrupt. The next copy must
complete without a reset.

Enable `pa_width_sweep` on regular manual CI to add 20 jobs, with two
running at a time. Each of 2, 4, 8, 16 and 32 GiB gets four serial shards.

| Shard | Minutes | Checks |
| --- | ---: | --- |
| Bare access and DMA | 45 | Bare CPU access and coherent DMA |
| Translated fetch and NIC | 45 | Sv39 fetch and NIC register MMIO |
| Fault, translation and packet | 90 | PMA faults, Sv39 walks and NIC packet loopback |
| Unit boundaries | 30 | DMA engine last-line copies, status and range errors |

The three program shards use one shared sparse DDR model per capacity.
Firmware and the model use the same aperture exponent. Each BRAM program
requires a fresh `test_real_program` pass. The engine builds locally for
its address width. The unit bench rejects a DDR alias on each of the source,
destination and status registers before any line request. At 2 GiB,
`dma_test_engine_wide_2g` uses the SoC's 33-bit port so the alias fits.
The same shard runs `dma_test_engine_wide_min_2g` with the minimum 32-bit
port, where the alias is above the port width. Both check the end of DDR,
crossing transfers, overflow and addresses above the port width.
Each job uploads a `pa-results-<capacity>-<index>`
report with the outcome and wall time of each exact name.

The bare program checks data and atomics in the last usable cache line, a
distinct low DDR word, and a load access fault with the full address at the raw
DDR end. The Sv39 program uses one virtual address with two physical mappings
and requires distinct markers from the low page and the last usable page. The
DMA program checks every word in the last usable cache line and verifies
rejection at the raw DDR end and at an invalid address that aliases a low
address. The NIC program checks both halves of the RX and TX ring bases,
verifies rejection of out-of-width writes, and changes RX while checking that
TX retains its base.

The internal tag table reserves the top 1/128 of DDR
([ddr_layout.h](../sw/common/ddr_layout.h)). For 2 GiB starting at
`0x80000000`, usable memory ends at `0xff000000` and raw DDR ends at
`0x100000000` (both exclusive). Whole-SoC tests above 2 GiB and
`fetch_prefetch_physical_limit_carry`, which probes the last page of the
2 GiB aperture, automatically use external tags. With external tags or RVY
disabled, the full aperture is usable.

Use the exact registry keys to run the 2 GiB cases locally.

```bash
FROST_COCOTB_MEM_CONFIG=bram ./scripts/frost.py cocotb pa_width_test_2g
FROST_COCOTB_MEM_CONFIG=bram ./scripts/frost.py cocotb pa_vm_fetch_test_2g
FROST_COCOTB_MEM_CONFIG=bram ./scripts/frost.py cocotb pa_dma_test_2g
FROST_COCOTB_MEM_CONFIG=bram ./scripts/frost.py cocotb pa_nic_mmio_test_2g
```

The initramfs integration test
`test_real_unmkinitramfs_and_modinfo_check_a_real_initramfs` stays local
to Linux hosts with both `unmkinitramfs` and `modinfo`. The CI image
lacks these host utilities. Fast Python still checks the driver and
initramfs validation logic with fixtures.

| Suite | Configurations |
| --- | --- |
| Cocotb applications | BRAM and DDR where supported; multi-test shards run up to four independent tests concurrently via `tests/ci_parallel.py` with isolated per-worker work directories, shared job-local Verilator builds (serialized onto all four cores so coverage builds stay near 4.5 GiB), and per-worker coverage directories merged at the end of the job. Matrix rows are ordered longest-first by median hosted duration ([`fixtures/ci_hosted_job_seconds.json`](fixtures/ci_hosted_job_seconds.json)), and the matrix is meant to start them in that order ([job order](#job-order-and-setup-cost)). The three longest CoreMark-PRO workloads (`core`, `loops`, `nnet`) share the three-worker `CoreMark-PRO / long` shard and the other six share one; `lq_stale_slot_probe`, `cbo_zero_pages`, `full_line_test`, and `node_reuse_test` share the four-worker `Memory and cache benchmarks` shard; eligible indivisible single-worker coverage-off shards run with `FROST_VERILATOR_THREADS=4`; the `Vector crypto interrupts` shard runs its four disjoint case-mask halves (`v128`/`v256` x `sha512`/`aes_sha256`) in parallel; the two OpenSBI smoke jobs remain single-test shards because cold OpenSBI boot to S-mode payload entry accounts for ~97% of their runtime (leaving ~3% across all eight S-mode sections); the memory-system programs with one register stage between the hart and the cluster memory (`*_link1`) have three shards |
| Zicboz applications | Basic and eviction configurations have separate BRAM/DDR shards. The pages benchmark runs in `Memory and cache benchmarks`. The two 4 MiB cache configurations select their own BRAM or DDR program layout in one additional shard. The clearing benchmark has its own shard |
| Cocotb unit benches (ten jobs with up to 4 workers and an 11.5 GB cap each, split by the `cocotb_unit_a` through `cocotb_unit_j` marks and sized by their [measured budgets](#unit-bench-shard-budgets)), DDR probes, fetch fuzzers, programs on the SRAM macros, OpenSBI smoke and reset, cache counters over OpenOCD | BRAM only: tier-independent or fixed-layout runs |
| Physical address apertures | Software boundary, fetch, translation, DMA, and NIC checks at 1, 64, and 128 GiB (multi-test shards run up to four cases in parallel via `tests/ci_parallel.py`); generic synthesis at 128 GiB with external RVY tags, with the Yosys jobs covering the 1 GiB default |
| Without RVY | `test-rvy-off` runs `tests/ci_rvy_off.sh` with `FROST_RVY=0` on every full CI run. Slang checks `frost` and `cpu_top`. Verilator lints the design and Yosys reads the generic hierarchy. Two BRAM programs, four unit benches and four directed CSR probes then run with a private simulator cache. The six ordinary tests also keep their usual jobs. The [step budget](fixtures/ci_rvy_off_budgets.json) includes setup and a per-step allowance. |
| RVY build | `test-rvy-hybrid` defines both `FROST_RVY=1` and `FROST_RVY_HYBRID=1`. One shard runs Verilator lint with internal and external tags and runs unit benches. The other runs vector benches. The job also runs the programs `rvy_inva_jump` and `memerr_test`. `tests/test_rvy_directed.py` checks the lane lists and limits against `fixtures/ci_rvy_hybrid_budgets.json`. |
| Architecture compliance | BRAM and DDR both include CMO's Zicboz `cbo.zero`. Zifencei, b15, Sv39 and FLI.H run in DDR. F and D share three BRAM shards. Manual `arch_ddr` adds [three DDR shards](#test_arch_compliancepy) for all 26 long or BRAM-overflowing F/D files. Only I B C in BRAM collects coverage. |
| riscv-tests | Physical mode in BRAM and DDR (including `rv64mzicbo`), user-level Sv39 tests in DDR, and benchmarks in both (ordered longest-first with `mm` first); each job runs a group of suites or benchmarks on one Verilator build; a fast check compares the workflow's suites with the runner's supported suites |
| Torture | All 20 source and golden signature pairs in BRAM, DDR, and paged DDR |
| Vector programs on Spike | In the fast Python job: the bring-up programs at three vector lengths, and a sample of riscv-vector-tests at VLEN 128 and 256 |
| TestRIG vector | Three jobs (`core`, `segment` and `ext`) at each of VLEN 128, 256, and 512 (nine jobs total) on main pushes and pull requests labelled `run-ci`. Across the three shards, each vector length compares 12 seeded vector traces, source-width and directed vector traces (state and scalar-result, fractional LMUL, base FP, `fli.h`, fused multiply-add, FP comparison, FP conversion, cached DDR load and store, misaligned DDR, unit-stride, strided, indexed, fault-only-first, nonzero-`vstart` resume, uncached region, scalar NC/IO ordering behind cached vector stores, vector PTE publication before translated loads without a fence, page translation reuse, posted-store ordering, integer comparison, carry/borrow, mask-register, integer multiply-add, integer scalar/merge, widening and narrowing integer, fixed-point, single-width FP, whole-register, widening FP, permute, reduction, and `vector_segment.S` plus five generated segment matrix traces), and all eight RVA23 vector extension traces against Sail, plus VLEN 128 result-control checks |
| Vector RTL | [Native shards](#generated-vector-programs-in-ci) at VLEN 512, 256 and 128. Pushes run all forms, labeled PRs run one slice plus fixed crypto shards, and the weekly campaign runs all splits. |
| TestRIG | Four jobs at the default 1 GiB aperture compare FROST with Sail using `--tests 100`, `--capabilities 20`, `--atomics 200`, `--mmu 40`, `--cmo 80`, `--fp-ext 60`, and `--zcb 50`, dispatched three at a time via `tests/ci_parallel.py commands`. The first job also replays the saved counterexamples and runs `--misaligned`, `--page-transitions`, `--page-transition-controls`, `--crypto 50`, `--svinval 50`, and `--sscofpmf` through the same dispatcher, then runs `--wfi` as a separate step |
| Ethernet | Standalone MAC/PCS simulation and portable synthesis |
| Frontend equivalence | Both Yosys readers on changed synthesis module variants, their descendants and integration ancestors; a scheduled complete pass covers generic, PA-width, Xilinx, ASIC SRAM and vector views. Selected modules share up to 128 measured shards (up to 256 when many variants are unmeasured) with one to four workers each. Ordinary runs share six runner slots, weekly runs have two, and all phases stay within the combined eight-runner limit |
| Tooling | Lint, fast Python tests (which include the ASIC flow's macro mapping and placement checks) and synthesis; the Xilinx target's partitions run in two synthesis jobs and the other synthesis tests in a third; the generic target and each Xilinx partition [reuse](#reusing-formal-and-synthesis-results) earlier passes |
| Formal verification | Jobs group independent tasks by area and appear longest first by estimated duration. The 73 jobs use 56 two-worker, 6 three-worker and 11 one-worker queues. `tests/ci_parallel.py formal` applies a 12.0 GB concurrent memory budget. Parallel jobs require a recorded peak for every task. Tasks without a peak or above 12.0 GB run alone. The 360-minute cap includes the 2.2x job margin. See the [formal guide](../formal/README.md) for the task partitions and budgets. Tasks [reuse](#reusing-formal-and-synthesis-results) earlier passes |
| ASIC flow | [OpenROAD](../asic/README.md) synthesis and floorplanning on Nangate45, with OpenRAM's SRAM macros, in a separate workflow started after `CI` completes on `main` (unless cancelled), which a newer run on `main` does not cancel; the rest of the flow, to GDS, runs with `./asic/orfs.py run` outside CI |
| Linux | Firmware and root filesystem build, extracted kernel banner check, and three QEMU boots that each require ordered `frost_sigprobe` results and completion before stress, SUPM and login. The 3 GiB boot checks Linux memory use above 4 GiB |
| Coverage | One job merges coverage from 48 jobs into a report |

On `main`, the simulation jobs other than scalar TestRIG, Ethernet and the
native runner also [reuse](#reusing-simulation-results) earlier passes.

The software aperture tests also have registry entries for 2, 4, 8, 16,
and 32 GiB, available through `./scripts/frost.py cocotb <test_name>`.
The AXI bridge unit tests cover all eight power-of-two capacities in CI.
They check the last line reachable through both ports. In the default
equal-width build the nonzero base makes the input address the limit.
The standalone `test_ddr_width_config.sv` and `test_ptw_high_addr.sv`
harnesses are not registered with the test runners or invoked by CI.

The Build simulator jobs compile the Verilator configurations used more than
once in the run. The workflow derives them from the selected shards, registry
arguments, coverage and toggle modes, visibility, retirement-trace and thread
settings, random-start mode, clock selection, memory geometry and compiler. The
image builder runs `ci_sim_plan.py` through `ci_plan_python.py` on the hosted
runner, whose compilers are not the image's, so the planner takes the compiler
from `FROST_SIM_CXX` (`clang++` when unset or empty).
The launcher takes the image archive, the planner path and its arguments.
It reads the pip layers of the exported archive into a temporary zip of Python
sources. Isolated Python with site packages disabled imports the image's pytest
and YAML parser from that zip. The planner maps absolute Verilator inputs to
the image's `/workspace` before computing model keys. The registry loads native
cocotb libraries only for simulation builds. This saves a Docker load in the
builder and keeps the same archive and image identity for every consumer.

Shared configurations are packed by `tests/ci_sim_plan.py` into bounded builder
batches (at most five models, 80 MiB estimated binary total, and 300 s estimated
build time per batch), grouping consumers with overlapping models while keeping
vector TestRIG models unbatched and packing native `rvv-*` widths together.
Single-model artifacts keep `sim-<key>` names and multi-model batches upload a
single `sim-batch-<16hex>` archive; consumers copy and validate only the keys in
their `shared` list. Passing `--max-builders 0` or exporting
`FROST_SIM_MAX_BUILDERS=0` to the planner CLI disables batching and restores
exact-user-set bundles.

Compiled models are cached across runs with `actions/cache` via the
`sim-model-cache-restore` and `sim-model-cache-save` composite actions
(`tests/ci_sim_models.py` `cache-keys` and `build-or-restore`). Each batch with
up to five models uses independent per-model cache slots. Larger bundles
use one whole-bundle key. The v2 path is `sim-model-cache/<cache-key>` in
every slot and workflow. Only exact hits qualify. Each key hashes the
image identity (`tools_id`), Verilator release, compiler flags, model configuration,
`tests/Makefile`, and only the active checkout inputs for that toplevel: the
five non-`frost.f` shared harnesses hash their exact `.f` manifests and headers
(failing closed to `hw/` on unrecognized flags or missing inputs), `frost.f`
and native `rvv-*` builds hash `hw/`, explicit `FROST_VERILATOR_EXTRA_ARGS`
sources and file lists are hashed directly, and `boards/`, `tests/fixtures/`,
and `asic/sram/` enter the key only when selected by the toplevel or
`FROST_SRAM_MACROS`. The generated-vector CLI, simulator launcher, operand
generator and shared RVV build flags enter the binary key for builds that
invoke that CLI. A generated vector test result continues to depend on the
full suite inputs. Native benchmark and generated-vector builds also hash
the native benchmark runner and verdict reader. Cocotb producers compile
the normalized model configuration with `make`.

Tier 0, Tier 1 and sweep producers restore the slots before transferring the
image. When every requested slot is an exact hit for a normalized cocotb
configuration, `restore-allhit` validates private copies on the runner.
It never runs a restored executable. The image builder exports the compiler
environment and the SHA-256 digests of the configuration and its enclosing
manifest, when present. Docker can identify the loaded image by either
digest, depending on its image store. Producers and consumers verify this
match before using the image. The run scope always uses the exported
configuration digest. Reuse keys use the layers and environment from that
same configuration.

Both paths check the cache schema, key, platform, models, file hashes,
compiler settings, recorded Verilator command and checkout sources. Each
command must include the Makefile parameters and planned overrides in the
order used by the consumer after normalization. Paths under `/workspace`
refer to the checkout and relative paths start in `tests/`. Only
`fp_engine_equiv_harness` and `fp_fma_pipe_equiv_harness` may use the exact
SoftFloat include and linker options from the image recipe. The runner
publishes the whole batch by renaming a staged directory after validation
and stamping each manifest with the run, image ID and revision. Only a
successful probe with `ready=true` skips image transfer. A failed probe
or missing output selects the image. Cancellation stops both paths.
Set the Actions variable `FROST_SKIP_IMAGE_ON_ALLHIT=0` to bypass the probe.

For a miss, a failed check, a whole-bundle key or a batch containing native
or RVV models, `build-or-restore` runs in the image. It validates each restored
slot, checks native configurations and compares each restored `frost` command
with the expanded make recipe. It compiles only missing or
rejected slots. Only fresh builds without an exact cache hit request a cache
save. The step writes its outputs in `sim-model-step/`, separate from the
optional cache. A cache save failure leaves the fresh artifact available for
upload.

Real Programs jobs on tiers 0, 1 and 3 look up at most the first five sorted
local `frost` keys after the job's pass decision. The descriptor includes
effective simulation threads. In the run's image, the runner checks the key,
target platform, files, expanded Make command and effective assertion mode
before giving a cached model
the current scope and marking it ready. The recorded build directory must be
`/workspace/tests/sim_build` or the `sim_build` directory in a numbered
`/workspace/.ci-cocotb-w<worker>-<pid>_<timestamp>` worktree. One worker or
several use the same job-local directory. A missing model builds only on first use under its key
lock and the heavy build lock. Successful main-branch jobs can save complete
exports. An absent hit list allows lazy exports. Before staging any model,
the runner checks the plan, hit list and every slot's `.miss` and `.save`
paths. Malformed metadata or a non-regular file at any of these paths
discards all optional imports and export requests. Workers run cold in
that case. The save action validates every slot before publishing any
outputs, so one damaged save marker cancels all saves for the job.
Cache diagnostics are best effort. A failed export leaves the worker's
executable available for simulation. Test execution, coverage and result
recording must succeed independently of the cache.

Set the repository variable `FROST_LOCAL_SIM_MODEL_CACHE` to `0` to skip
local restores and saves on both workflows. The same environment setting
disables lookup planning and seeding in direct runs. The shared builders,
pass checks, program runs and coverage requirements are independent of this
switch. JSON events report lookup attempts, validated hits, rejects, builds
saved on first use, payload bytes and seconds for validation, staging and
cache transfers.

Simulator downloads make up to four attempts per artifact, each limited to
40 seconds, with 10-, 30- and 80-second backoffs. GitHub rate limits can
retry, including rate-limit responses with HTTP 403. Errors such as missing
artifacts, unavailable credentials, denied access and local disk failures
stop the download immediately.
Each attempt extracts into a fresh temporary directory; only a completed
download is copied into the model store. Retry allowances fit within the
existing job setup budgets, including the vector job's five-minute fetch step.
The download policy lives in `ci_transfers.py` and is loaded by consumers
that fetch simulator artifacts. Changing that policy alone preserves model
cache keys. The consumer still verifies the downloaded model before use.

Cocotb consumers verify the run, checkout, Docker image, compiler arguments,
source contents and checksums of the executable and its Verilator build
record. Adjacent decimal overrides of distinct named parameters can appear in
either order. Repeated overrides of one parameter keep their original order.
Each job runs its own programs, startup checks and coverage collection.
The program image and memory tier are selected at runtime. Decimal DDR latency,
jitter and reordering overrides reach the behavioral memory as plusargs. The
registry and environment use the same parameter precedence for local and CI
runs. A missing or incompatible artifact fails the job. Each vector
TestRIG shard requires the producer for its VLEN. An unrelated failed
producer does not skip the fetch or the comparison.

Generated vector shards that share a vector length download the four-thread
native executable for that width. A single shard for a width compiles it
locally. The native runner checks its source, configuration and executable
digest before running the selected programs.

The generated vector shards share a DDR seed and use a cold reset.
The whole-SoC cocotb shards and Unit Tests A through J randomize power-up
state and, where applicable, DDR model timing. The workflow sets
`FROST_DDR_MODEL_SEED` and `FROST_RANDOM_START_SEED` from the run ID, the
job, and its matrix index. The ordinary Cocotb jobs use the memory tier and
shard name in place of the index, so reordering the matrix preserves each
job's draws. On `main`, a job that can [reuse a pass](#reusing-simulation-results)
takes both seeds from its key. They change with its inputs and with each block
of ten counted runs.
Registry entries can pin these settings; the vector performance comparisons
use the archived benchmark configuration described above.
A failing test's output names both draws, and rerunning the job repeats
them. To reproduce a job's power-up draw locally, pass both seeds with the
job's `FROST_VERILATOR_THREADS`, `FROST_COVERAGE`, and
`FROST_COVERAGE_TOGGLE` settings and leave
`WAVES=1`, `FROST_HANG_PROBE`, and `FROST_FULL_VISIBILITY=1` unset. These
checks run in the pull-request and merge jobs. Each program runs
once per configured reset sequence; random power-up adds no simulation runs.

Unit Tests A through J use one power-up seed per shard with the startup
sweep disabled. For example, to replay a Unit Tests A run, set both seeds
to `<run-id>-test-verilator-bram-Unit Tests A`, or for a run on `main` to the
seed in the job's log, and set
`FROST_VERILATOR_THREADS`, `FROST_COVERAGE`, and `FROST_COVERAGE_TOGGLE` to
`1`. The separate physical address aperture unit checks keep ordinary power-up.

In the BRAM job of the CoreMark shard, the `coremark` test also records a
calibration trace of CoreMark's timed region and saves the validated UART
report in its manifest. A later step requires that report and its trace hash
before comparing measured IPC with the model. The comparison prints the
figures and deltas and checks the trace contract, required event classes
and tolerance in `perf-modeling/calibration/ci_baseline.json`. See the
[`perf-modeling/` calibration check](../perf-modeling/README.md#calibration-check-in-ci).

The coverage selection comes from a report covering 34 simulating jobs that
retained 99.9% of the line, branch and cover points, with no cover point lost.
The crypto interrupt sweep now has a separate covered shard, retaining those
programs and adding the VLEN 128 sweep. The covered jobs are Arch Tests
(I B C / bram); the Real Programs jobs Debug and UART, Debug and UART (OpenOCD and GDB),
Debug program buffer, both OpenSBI smoke
configurations, cold and warm OpenSBI reset,
NIC stress, Memory stress, Cache management and memory errors, Self-modifying code and
fence.i, Runtime benchmarks, Vector programs (memory and strides, CSR ordering, BF16 and the remaining
vector programs), Vector crypto interrupts, the three Fetch and branch prediction shards,
ISA, NAPOT and pointer masking,
Runtime and other, and
SRAM macros in BRAM and C library and RTOS, DMA NIC and coherence, Interrupts,
Memory link stage (other programs) and Privilege and MMU in DDR; four Physical address aperture jobs
(1 GiB / Bare access, 1 GiB / Unit boundaries, 128 GiB / DMA, 128 GiB / NIC);
riscv-tests (all suites / bram / p); riscv-torture (ddr / paged); TestRIG
shards 1, 2 and 4; and all ten unit-bench jobs. Debug and UART collects
`irq_take_hold_test` in BRAM. Interrupts collects it in DDR. Coverage can
substantially increase build and simulation time, so the other jobs build
without it. The `coverage` field of a matrix entry sets `FROST_COVERAGE` and
enables the merge and upload steps.

In both jobs, `irq_take_hold_test` sweeps machine timer deadlines across
LR/SC to an uncached BRAM word and runs an LR/SC and AMO control in
read-cached BRAM. The program checks the saved PC, the word seen by the
handler, and the result after returning and retrying. The simulation also
requires the timer to take while an SC is deferred and checks the full
sequence of writes to the word.

When a change adds a job or moves tests between jobs, check the points
the report reaches and move the field if a job it relied on no longer
contributes. In regular CI the unit-bench jobs also set
`FROST_COVERAGE_TOGGLE=1`. The control set is for local runs. Each
contributing job records every launch in `tests/coverage/runs.txt` and
merges its files into a `coverage-job-*` artifact. The CI merge requires
one fresh, readable file with valid records per launch. The report checks
line and branch instrumentation, whole-SoC cover points and actual toggle
points on every job that requested toggles. It verifies an annotation for
every recorded source. These checks impose no hit-rate threshold.
Coverage Report checks the downloaded artifacts against the selected matrix
after the other jobs finish, including jobs that fail. A missing artifact or
one without a coverage payload fails the job. With all inputs present, the job
merges them into the `coverage-report` artifact (the [report](#coverage) with
annotated sources) and shows the summary on the job's page. A single pass over
the merged records counts points, copies line and branch records for LCOV and
indexes the original bytes by source for annotation. The report job
regenerates generated HDL sources into `tests/sim_build/` through
`make -C tests coverage-sources` using the same Makefile rules used by the unit
benches. A parallel cocotb worker records its generated sources under its
`.ci-cocotb-w*-*` directory, which stands in for `tests/`, and a build run in
`tests/` records relative paths; the report maps both to the files under
`tests/` and the repository root, and fails if one is missing. Only the
default `sim_build/` layout is regenerated; a worker with another build
directory fails the report. Annotated sources that share a file name (the
generated `riscv_pkg.sv` and the original) are written to
`annotated/duplicate-<n>/` instead of overwriting each other.

The manual `toggle_coverage` input runs the shared image build, the ten
unit-bench jobs, the whole-SoC Verilator shards selected for toggle coverage,
and Coverage Report. It requires 48 coverage inputs and takes precedence
over the vector and proof inputs.
Each full OpenSBI smoke boot must fit its own toggle-mode job budget as a
single workload. The smoke configurations with and without misaligned hardware
run only in regular coverage. The cold and warm reset tests collect toggles
in separate jobs, each with its own toggle-mode time limit.

The toggle budgets use hosted per-job and per-program wall times. Where a
part records a local measurement, its program allowance must cover that
run. For `vec_order_test_v256` this includes a clean model build and both
BRAM boots with full toggle coverage. The planner accounts for up to four
parallel workers per runner via `tests/ci_parallel.py`. Split a
toggle shard above 216 minutes (60 percent of the hosted limit), and account
for cold model builds, extra startup sweeps and artifact uploads in the
new shards. The timeout is 2.2 times the planned parallel wall time, rounded up
to minutes, floored at 45 minutes and capped at 360 minutes. Record the
per-program and per-job costs and the partitions in
[ci_toggle_budgets.json](fixtures/ci_toggle_budgets.json).
The fast checks require each selected program to run once per covered tier.
The toggle program jobs allow a cumulative 40 minutes serially (scaled by the
same worker contention factor under `tests/ci_parallel.py`) for startup seeds
and assertion controls across the simulator builds in each job.

The [Verilator matrix](ci_verilator.py) has the exact job filters for regular
CI. The named real-program shards select
applications by name, and the "Runtime and other" shard runs every
application they don't list. NIC stress holds the NIC benchmarks, and Memory
stress holds the L2 capacity checks, misaligned accesses and DDR reset checks.
Cache management and memory errors holds the cache management and memory fault
checks, Self-modifying code and fence.i holds the self-modifying code programs
and the fence.i benchmark, and ISA, NAPOT and pointer masking holds the
ISA extension, Svnapot, Sstvala, Svpbmt CMO and pointer-masking checks.
Fetch and branch prediction runs together in DDR. In BRAM the trap pair,
probes and fuzz jobs each have four workers, a full startup sweep and a
required coverage artifact. In [hosted job 144869385410](https://github.com/twosigma/frost/actions/runs/47263193237/job/144869385410)
the trap pair took 1,435 seconds, so it shares a runner with only the
three shortest fuzz seeds. The fast budget test charges the measured calls
serially at 6.2 times their duration, plus startup and setup, and requires
each part to fit within 80 percent of four hours.
Runtime benchmarks groups the PAUSE and RAS benchmarks by
their shared builds. Vector programs, memory and strides holds the vector
memory ordering, strided, indexed, segment, fault-only-first, mid-run interrupt
and debug checks.
Vector programs, CSR ordering runs `vec_csr_order_test_v256` separately on
both memory tiers, with BRAM coverage (single-threaded) and 4-thread Verilator
on coverage-off DDR. Its complete local BRAM run took
1,081 seconds including the simulator build, so its allowance is 2,400
seconds. The DDR case has a 1,800-second allowance and took 818 seconds in
that local run. Vector programs, BF16 runs the default VLEN 256 program
on one worker and one simulation thread per tier. Its measurements
include a clean build with two covered BRAM boots or one uncovered DDR
boot. Each tier reserves 2.2 times its measured time plus setup.
The current plans including setup are listed in
[`ci_real_program_budgets.json`](fixtures/ci_real_program_budgets.json).
Vector crypto interrupts holds the SHA-256, AES and SHA-512 interrupt and
exception sweeps, split into four slices across `VLEN=128/256` and disjoint
case masks (`0x038` for SHA-512 and `0x1c7` for AES and SHA-256) so four
workers run all four slices in parallel on one runner.
Vector profile checks runs the [two profile cases](#vector-profile-checks)
on the BRAM axis with two workers and no coverage instrumentation. Its
9,475-second plan uses the SHA-512 sweep allowances as lower bounds and
reserves 2,000 seconds for setup and both simulator builds. The startup
sweep plans 29 samples per build plus the assertion controls.
Vector programs, scalar comparisons selects all three performance widths
(`workers: 1`, 4-thread Verilator runs, planned at 7,526 seconds using
per-width allowances from fresh-build local container runs plus 500 seconds of
overhead). Vector programs, FP software shapes VLEN128, VLEN256 and VLEN512 each
run their companion `vec_perf_bench_shapes_v*` width in its own single-worker
(`workers: 1`), 240-minute BRAM-axis shard without coverage, forcing cached
DDR. Because each pair shares its 4-thread Verilator configuration, CI builds
the three models once in `build-sim-models` and downloads them into both jobs.
Vector programs selects every remaining pytest registry name that starts
with `vec_`. "Runtime and other" excludes the same prefix. The BRAM row
requests seven startup seeds per build and its arithmetic and crypto
toggle job requests 18. These counts cover the separate build with
packed dot instructions disabled. Other toggle jobs and the DDR row
use the default allocation. In regular CI, multi-test
shards run up to four independent cases concurrently via `tests/ci_parallel.py`
in isolated worker directories with a shared local model cache and serialized
full-SoC Verilator builds, and `tests/ci_verilator.py` orders matrix entries
longest-first by median hosted duration, with the planned wall time for a job that
has none recorded. Each job shares a fixed random-start allocation across its
build configurations. `tests/test_ci_job_order.py` checks each program's
startup sample floor. Each real-program job has a four-hour timeout,
including setup and coverage uploads, unless its shard sets `timeout_minutes`.
Size the timeout at 1.8 times the planned parallel wall
time (with every local measurement retaining at least 2.2 times its measured
4-CPU parallel duration), rounded up to whole minutes. The real-program ceiling
is 300 minutes. Vector crypto interrupts, Vector profile
checks, Vector strings and both OpenSBI smoke variants use that ceiling.
`CoreMark-PRO / long` packs `coremark_pro_core`, `coremark_pro_loops`, and
`coremark_pro_nnet` onto three workers within the default 240-minute timeout,
so no real-program shard exceeds the 300-minute ceiling. `Memory and cache
benchmarks` packs `lq_stale_slot_probe`, `cbo_zero_pages`, `full_line_test`,
and `node_reuse_test` onto four workers with `startup_seeds: 69` per tier so
both the default-DDR and pinned latency-150 DDR startup configurations keep
their 69-sample floor.
`debug_openocd_test` runs alone in its own 1-worker shard
(`Debug and UART, OpenOCD and GDB`, 240-minute default
timeout, single-threaded) so OpenOCD and GDB retain full runner headroom for the 1800-second
real-time GDB session limit, while the remaining 12 Debug and UART tests run at
four workers under the 240-minute default. Debug program buffer runs
`debug_progbuf` and `debug_progbuf_btb_test` together in both memory tiers,
with BRAM coverage. The two cases share one job-local model configured for
handshake forcing and one startup sweep. The ordinary and toggle plans
include the local build cost. FP load squash runs `fpu_assembly_test` alone
in each memory tier with a Verilator overlay for forced fall-through
predictions. Its dedicated build gets 69 startup samples per tier, and
the CPU and fetch builds continue to get 33 samples each. Both FP load squash
jobs download the same simulator artifact from `build-sim-models`. The plan
rounds up 2.2 times the hosted run step and 2.2 times the remaining job time
for allowances of 421 seconds in BRAM and 302 seconds in DDR.
The OpenSBI smoke boots stay
single-test shards because cold OpenSBI boot before S-mode `main()` accounts
for 97 percent of simulation time, so splitting test sections saves under two
percent of wall time while duplicating the boot across runners.

The fast budget check combines the job overhead with the longest-first parallel
schedule (`parallel_plan_seconds`) over the selected programs in that memory
tier, applying a 1.15x contention factor to multi-worker real-program cases not
directly measured under 4-worker load. The wall-time inputs come from hosted
job elapsed times, pytest call durations, and 4-CPU/15 GiB container runs, with
estimates for configurations that lack a complete measurement. Record each
program's cost and every shard's parallel `shard_planned_seconds` for the tiers
where it runs in `tests/fixtures/ci_real_program_budgets.json`. The node-reuse plan uses
successful hosted maxima of 1,149 seconds for BRAM and 658 seconds for DDR,
including setup conservatively, with 2.2-times allowances rounded up to
2,528 and 1,448 seconds. The fixture records the source jobs, and fast tests
check the multiplier for every recorded local and hosted measurement. Include any extra model
build in the cost. Refresh the inputs when a complete hosted run measures the
selection. If the ceiling prevents the 1.8 multiplier, the recorded plan caps
the selection's total cost.
The `local_measurements` entries record elapsed times and the build costs
included in each run. The fast check requires each recorded tier's allowance to
be at least 2.2 times its measurement. The allocation-fault program's current
325-second BRAM and 292-second DDR runs have 800- and 650-second allowances.
The separate CSR-ordering toggle job retains its 2,400-second estimate and
1,346 seconds for its build and setup; ordinary runs do not measure toggle
execution.

Formal jobs have a 360-minute cap. In regular CI the ten cocotb unit jobs
select 360 minutes explicitly. Jobs without a configured timeout, including
the physical-address, riscv-tests, torture, Lint and Fast Python jobs,
inherit the 360-minute default.

Give each program that boots OpenSBI its own BRAM-only shard with coverage,
including variants that disable a hardware feature or exercise reset through
firmware. Give programs with a cycle limit above 10 million, including bench
defaults, or at least 30 minutes of planned wall time a named shard. When
adding a named selection, exclude it from "Runtime and other" on both tiers.
The fast checks in
`test_ci_real_program_shards.py` require collection and exactly one selection
per supported tier for every registered CI program, and keep OpenSBI and long
programs out of the complement. Entries with
`include_in_pytest=False` remain available through the command line. To see
what a filter selects without running it:

```bash
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py pytest --collect-only -q \
  -m "cocotb and cocotb_real_program and not coremark_pro" -k '[coremark]'
```

The pytest markers:

| Marker | Selects |
| --- | --- |
| `cocotb` | Simulation targets |
| `cocotb_unit` | Unit benches |
| `cocotb_unit_a` .. `cocotb_unit_j` | The unit benches of CI's ten unit-test jobs (A through J) |
| `cocotb_real_program` | Application tests |
| `coremark_pro` | CoreMark-PRO workloads |
| `synthesis` | Yosys checks |
| `formal` | SymbiYosys checks |
| `slow` | Long-running tests |

The `pytest` shortcut collects only `tests/test_run_cocotb.py`; select the
other markers with `./scripts/frost.py run pytest tests -m <marker>`.

### Extended Cocotb cache checks

Enable `extended_cocotb` on a regular manual dispatch to run the cache
checks below and additional boot, CPU, SoC, vector and VM checks. The
[selector](ci_verilator.py) assigns 16 shards with up to eight jobs at
once. The original eight retain their 60-minute limits. The added shards
allow 45 to 360 minutes each. Each runs its keys serially with a clean
build per key, coverage off and no random startup sweep.

On the weekly schedule this job runs the alternate-width element-order
programs, the combined matrix engine at VLEN 512 and the Svnapot test in
DDR. Each gets a separate build. The manual selection above stays available.

The [named job budgets](fixtures/ci_named_cocotb_budgets.json) list the
extended shards and changed aperture jobs. `case_seconds` gives the cold
allowance per key. Entries without a `local_seconds` measurement use
estimates alone. Local times include the simulator build for a clean
CLI run or the elapsed task in a clean, serial aperture job. Aperture
tasks can reuse a matching model within the job. The
[budget check](test_ci_unit_budgets.py) charges all cases, 600 seconds of
setup and upload, and 300 seconds for startup on each added aperture
program shard. Each plan must use less than 80% of its job timeout.

For the two VCU118 boot jobs, `local_seconds` measures container CPU
time (user plus system), including the four-job build and single-thread
simulation. Each job reserves five times that cost, rounded up to a
whole second, plus setup and upload.

| Registry keys | Checks |
| --- | --- |
| `coherence_stale_line_misses8`, `coherence_stale_line_stages`, `coherence_stale_line_prefetch` | Replay all three node reuse, copy and zero-twin programs with the selected endpoint, link or prefetch setting. |
| `coherence_full_line_perf_on`, `coherence_full_line_perf_off` | Pair hinted and unhinted stores with full-line stores and home service events enabled or disabled. Both builds check the written data and the DMA acceptance pulses. The enabled build also runs the full-line functional cases. |
| `fence_speed_slow`, `fence_speed_fast` | At full cache sizes, check writeback followed by one cycle of L1I invalidation, tagged instruction refetches and idle state after maintenance. |
| `l2_slots_8x2`, `l2_slots_16x4` | Hold the downstream port while cold misses accumulate, then check data, IDs, the 1,000-cycle wait bound and quiescence. |
| `memory_late_alias_core_reset` | Check stale-response drain, merged cold-line store and reload with a CPU-only reset on a common clock. |
| `vcu118_boot_chain` | Boot through OpenSBI and check the complete reload across SYSRESET. |
| `vcu118_boot_checks` | Check both SPI startup profiles, SRAM programming and FSBL rejection of bad CRCs and lengths. |
| `compressed`, `directed_atomics`, `tomasulo_wrapper_sc_checker` | Check compressed retirement, LR/SC and the filtered SC success flow. |
| `coherence_cluster_vector_retry`, `coherence_cluster_vector_retry_link1` | Exercise line-client retries with zero and one link stage. |
| `cpu_top_pmap_32`, `cpu_top_pmap_55`, `cpu_top_pmap_56` | Check generic address maps with 18, 4 and 3 executed tests, respectively. |
| `soc_async_reset`, `soc_axil_async_1300`, `soc_axil_async_3000`, `hello_world_period` | Check reset, 29 SoC AXI cases at each CPU period and the greeting timer interval. |
| `vec_smoke_v128`, `vec_zvbb_v128` | Check vector configuration and bit manipulation at VLEN 128. |
| `rv64ssvnapot_ddr`, `vm_retry_test` | Check independent DDR signatures for the pinned Svnapot test and translation retries. |

Run a case locally with
`./scripts/frost.py cocotb <key>`. Only the VM shard uses DDR. Run the entire
key without `--testcase`. The runner requires a passing XML result for
each expected Cocotb test after any registry filter and clock or width skips.
The job uploads the XML, cycle-count logs and slot reports. Compare the
`FULL_LINE_PERF` and `FENCE_I_MAINT_CYCLES` rows across the paired builds.

### Unit-bench shard budgets

Unit Tests A through J each run once on the BRAM axis with line, branch,
cover-point and toggle coverage in regular CI and manual toggle runs.
Regular CI gives each unit job 360 minutes. Manual toggle runs calculate a
timeout for each unit job with `toggle_job_minutes` and cap it at 360
minutes. Keep each planned job below 288 minutes and reserve a timeout of at
least 2.2 times the plan, which includes setup and coverage uploads.
`unit_shard` on a registry entry selects its job. The remaining assignments use
`UNIT_TESTS_IN_JOB_B` through `UNIT_TESTS_IN_JOB_I` in
[test_run_cocotb.py](test_run_cocotb.py); every other collected unit bench
joins A. Budget new benches before adding them to CI and move work to a lighter
job when needed.

The following hosted runs supplied the `--durations=0` measurements, including
local simulator compilation within each pytest call. Job totals include setup
and coverage uploads; all figures are minutes.

| Run / commit | A test step / job | B test step / job |
| --- | ---: | ---: |
| [46098319719](https://github.com/twosigma/frost/actions/runs/46098319719) / `9854cd25d` | 249.0 / 253.8 | 159.8 / 163.0 |
| [46152220109](https://github.com/twosigma/frost/actions/runs/46152220109) / `328985ff1` | 224.8 / 229.3 | 124.3 / 129.8 |
| [46209746620](https://github.com/twosigma/frost/actions/runs/46209746620) / `7da410852` | 311.1 / 316.9 | 159.0 / 162.5 |

In the latest run, A spent 28.1 and 26.3 minutes on
`coherence_stale_line_pressure` and `coherence_stale_line`, respectively, and
29.1 minutes on `ddr_dma_reset`, `ddr_dma_reset_link` and
`ddr_dma_reset_stopped`. The platform DMA/DDR reset families took another
35.0 minutes, `frost_reset_release` 9.7 minutes, and the five CPU-top cases
40.3 minutes. The stale-line cases came from `91085aff1` (slab-like node reuse)
and `f6e73af21` (copy beside a stream); the DDR-DMA reset cases came from
`d8b34dc98` (reset coherent DMA owners together).

Between the last two runs A gained 12 benches, all through the default A
assignment: `4570d8807` added the registered-VRF FP/crypto and off-head variants
(12.1 minutes), and `26bd4e08a` added the split-issue engine variants
(2.6 minutes). Both landed in `3091a7bd0`. Existing A tests accounted for
the remaining 71.5 minutes of the increase. B's selection stayed at 180 tests,
yet its test step grew by 34.8 minutes. Median per-test elapsed ratios were
1.34 for existing A tests and 1.30 for B. The unchanged cache benches also
slowed: both stale-line cases ran identical simulated lengths in all three
runs, but together grew from 42.8 to 54.3 minutes between the last two. The
logs therefore indicate variation in hosted execution speed as well as new
vector coverage; the added benches alone do not explain the increase.

The ten jobs run 635 benches, with 77 in A, 24 in B, 16 in C, 69 in D, 48 in E,
126 in F, 93 in G, 132 in H, 48 in I and two in J. Hosted Clang CI run
[51719284497](https://github.com/twosigma/frost/actions/runs/51719284497)
(`a4bb297f5`, three workers, full line/branch/cover-point/toggle coverage,
random start) measured all 591 benches in Unit Tests A through I (589 passing;
the two failed `coherent_zero_c0*` benches in F retain their conservative prior
allowances and 8.1 GB reservations, and the two `vec_dot_fp_*` benches in J
retain their local coverage budgets and two-worker plan). Under Clang, container
peak memory across all nine A-I jobs stayed at 4.70-6.21 GiB (highest single
bench RSS 6.06 GB on `perf_vector_and_store_accounting`), allowing all nine A-I
shards to run with four workers under the unchanged 11.5 GB concurrent memory
cap while keeping heavy full-core builds (`frost`, `platform_top`, `cpu_top`,
`cpu_tb`) serialized on `heavy-build.lock`. `Unit Tests B` pairs
`vec_integer_exec_v512` (5,580 s hosted Clang duration) with 23 other benches
whose three sibling workers are projected by the scheduler model to finish
inside its duration (14.2-15.0 minutes of projected headroom at 1.00x-1.05x
scaling; not yet measured on a hosted four-worker run). `Unit Tests G` remains
scalar-only (93 benches, including the coalesced `platform_dma_reset_async` and
`memory_cdc_late_alias_core_reset` pair so zero identical model keys are split
across unit shards), and `Unit Tests J` remains vector-only (two benches). The
shard checks require each unit bench to appear once.

| Shard | Workers | Benches | Planned seconds (`shard_planned_seconds`) | Notes |
| --- | ---: | ---: | ---: | --- |
| Unit Tests A | 4 | 77 | 2,512 | Default complement shard |
| Unit Tests B | 4 | 24 | 7,017 | Includes `vec_integer_exec_v512`, `immu_pa56`, `ptw_pa56`, `ptw_relocated_ddr` |
| Unit Tests C | 4 | 16 | 2,562 | Includes `coherent_cpu_faults`, `bf16_scalar_boxes` |
| Unit Tests D | 4 | 69 | 2,891 | Includes `cpu_top_operand_timing`, `cpu_top_vec_ff_irq` and `cpu_top_writethrough` |
| Unit Tests E | 4 | 48 | 3,692 | Includes `dmmu_pa56`, tile and matrix tests at all three widths |
| Unit Tests F | 4 | 126 | 6,660 | Both dispatch operand modes and conservative budgets for `coherent_zero_c0*` |
| Unit Tests G | 4 | 93 | 2,422 | Scalar benches including `platform_dma_reset_async` and `memory_cdc_late_alias_core_reset` sharing a build |
| Unit Tests H | 4 | 132 | 3,595 | Four VLEN 512 FP checks plus `rs_age_branch_b2b`, `cpu_top_vector_store_routes`, `l0_cached_store_vector`, `vec_bf16_mac`, `vec_bf16_widths` |
| Unit Tests I | 4 | 48 | 2,925 | Includes `x3_wave1_combo`, `cpu_top_debug_vector`, `l0_cached_store_aliases` |
| Unit Tests J | 2 | 2 | 4,491 | Vector-only (`vec_dot_fp_pair`, `vec_dot_fp_all`); local coverage budgets |

The `case_extensions` entry in `ci_unit_budgets.json` records extra
simulation time for checks that share a build. Each case budget adds
2.2 times that estimate, rounded up to whole seconds. The ECC targets
include the nonzero response codes in their estimates. The five
`coherence_cbo_mgmt` configurations share the dirty-set miss estimate.
The shared-clock NIC configurations use the same overflow and damaged-frame
estimate. Only `nic_top_unrelated_clocks` includes the limit transfer case.

The `cpu_top_operand_timing` budget allows 455 seconds. This estimate
uses local measurements for the new test. It takes
the larger of 2.2 times the measured cold run and the hosted cost of
`cpu_top_vec_ff_irq` plus 2.2 times the measured simulation. Both cases
use the same Verilator parameters. The local run includes instruction
path checks and samples the vector performance events on every cycle.

The `vec_cfg_unit_v*` budgets keep the hosted allowance and add 2.2 times
the measured local simulation time for the full AVL sweep, rounded up.
The expanded checks reuse the same RTL build.
The `vec_head_mmu_v*` budgets add 2.2 times the larger of two local simulation
totals for the fault-only-first, device replay and uncached forms cases to
each hosted measurement, then round up to whole seconds.

The `vec_unit_memorder` programs run the same integer subtests in
the default and tile configurations. The allowances add 2.2 times
the one-CPU simulation time of those subtests at the corresponding
VLEN to each previous allowance, rounded up. The
`vec_unit_memorder_subtests` record in `ci_unit_budgets.json` lists
the local measurements by width. The historical measurements stay
unchanged.

The four X3 reset configurations use clean covered builds with seeded
startup. The per-case allowances round up 2.2 times the recorded wall time
and keep at least the earlier allowance.

The estimate benches in F and H share a 2 GB reservation for
`vec_fp_estimate_multi`. This conservative estimate allows for the wider
pipeline above the 1.2 GB allowance of the single-format top. The hosted
case times and RSS samples describe the single-format measurements.

`sync_dist_ram_fifo` in H drives the 512-entry, 32-bit configuration shared
by both MMIO FIFOs. A Python queue checks each readable head, the flags,
empty reads with and without a write, full replacement through pointer wrap,
drain and a reset during simultaneous read and write. The
[bounded FIFO proof](../formal/sync_dist_ram_fifo.sby) checks an eight-entry
instance. The unit budget includes 2.2 times the simulation and clean build
time with coverage.

#### Historical pre-Clang (`g++`, three-worker) calibration notes for F through I

Before the Clang migration (`51719284497`) and four-worker rebalance, Unit Tests
F through I had smaller rosters, three workers, and 8.1-10.5 GB pre-Clang `g++`
memory reservations. The paragraphs and tables below are retained as historical
provenance for the local clean-build records still stored under
`local_measurements` in [`ci_unit_budgets.json`](fixtures/ci_unit_budgets.json)
(including the preserved `coherent_zero_c0*` budgets in F). Refer to the current
table above and `shard_planned_seconds` for the active four-worker layout and
budgets.

Historically, Unit Tests F originally ran `coherent_zero_c0`,
`coherent_zero_c0_link1`, `control_hazard_storm`, `cpu_top_memory_errors`,
`rs_reserve_one`, `tomasulo_issue_default` and `tomasulo_issue_split`, along
with the three `vec_cfg_unit_v*` configurations, `vec_fixed_lane`,
`vec_div_lane`, `vec_ordered_sum`, `dma_cdc_reset`, `dma_cdc_reset_seeded`,
`x3_ecc_consumer`, `x3_ecc_reader`, `x3_nic_gty_supervisor`,
`vcu118_nic_gty_supervisor` and `nic_pause_10g`. Under pre-Clang `g++`, the six
vector benches took 17.83 to 184.18 seconds with full coverage and peaked below
0.76 GB per container, and the seven DMA, ECC, GTY supervisor and 10G pause
benches kept the historical 9,361-second plan for F unchanged and kept H within
the 9,818-second cap:

| Bench | Standard (s) | Full coverage (s) | Peak cgroup (GB) | Allowance (s) | Planned memory (GB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `dma_cdc_reset` | 40.55 | 73.97 | 1.55 | 163 | 1.8 |
| `dma_cdc_reset_seeded` | 39.75 | 68.24 | 1.55 | 151 | 1.8 |
| `x3_ecc_consumer` | 13.65 | 12.66 | 1.60 | 31 | 1.7 |
| `x3_nic_gty_supervisor` | 12.99 | 13.19 | 1.54 | 30 | 1.7 |
| `vcu118_nic_gty_supervisor` | 13.71 | 13.26 | 1.54 | 31 | 1.7 |
| `x3_ecc_reader` | 18.64 | 18.35 | 1.60 | 42 | 1.7 |
| `nic_pause_10g` | 51.15 | 81.81 | 2.05 | 180 | 2.2 |

Historically, Unit Tests G originally ran `cluster_alias_redirect`,
`cluster_alias_two_fetch_progress`, `coherence_home_progress_cpu`,
`memory_cdc_late_alias_core_reset`, `uart_mmio_repro` and
`uart_rx_backpressure`. Each pre-Clang allowance in G rounded up 2.2 times the
slower of the clean standard and full coverage runs in the pinned image.
Clean coverage runs of `coherent_zero_c0` and `coherent_zero_c0_link1` took
755.13 and 778.80 seconds (standard runs 245.26 and 256.46 seconds),
stayed below 7.90 GB cgroup peak memory, and set allowances of 1,662 and
1,714 seconds (still preserved in F because those two cases failed in hosted
Clang run `51719284497`).

Under pre-Clang `g++`, the `control_hazard_storm` allowance rounded up 2.2
times the slower cold run with default or random startup (four compiler jobs
without coverage), and its historical 10.5 GB reservation kept the build alone
in F; those historical plans including setup and coverage uploads were 9,361
seconds for F and 9,574 seconds for G, below the 9,818-second cap.

For each four-way C0 bench, the fast tests still check the rounded allowance
using the latest standard and coverage measurements for that bench.

Historical pre-Clang clean standard and full coverage runs of
`uart_rx_backpressure` took 11.62 and 15.72 seconds, and `debug_slice_writer`
took 13.15 and 17.03 seconds, which set historical allowances of 35 seconds in G
and 38 in A under the earlier 9,814-second plan for A.

Historically, Unit Tests H originally ran 41 benches with three workers under
pre-Clang `g++`. Under that historical 11.5 GB layout,
`cpu_top_vector_store_routes` and `l0_cached_store_vector` each reserved 10 GB
and ran alone, the two misaligned access benches could not run together, and the
ordinary and toggle jobs shared a historical 9,355-second plan. The historical
estimate for `l0_cached_store_vector` used the ratio of full coverage to
standard run time for `cpu_top_vector_store_routes`. The historical table below
shows those pre-Clang clean BRAM measurements (allowances rounded up at least
2.2 times the longest measured or estimated run; the two misaligned access
benches used full coverage measurements only):

| Bench | Standard (s) | Full coverage (s) | Peak cgroup (GB) | Allowance (s) | Planned memory (GB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `cpu_top_vector_store_routes` | 279.12 | 1,046.36 | 8.37 | 2,302 | 10.0 |
| `l0_cached_store_vector` | 226.00 | — | 5.17 | 2,302 | 10.0 |
| `cpu_top_misaligned_no_assist` | — | 508.98 | 8.26 | 1,120 | 8.5 |
| `cpu_top_misaligned_assist` | — | 554.62 | 7.95 | 1,221 | 8.1 |
| `coherence_home_store_progress` | 88.71 | 223.59 | 2.87 | 492 | 3.5 |
| `cache_dma_peer` | 36.07 | 58.69 | 1.16 | 130 | 1.6 |
| `frost_cache_sequences_32` | 43.65 | 85.06 | 1.52 | 188 | 1.6 |
| `frost_cache_sequences_64` | 50.49 | 232.46 | 1.62 | 512 | 1.8 |
| `dma_test_engine_axi` | 12.66 | 17.81 | 0.64 | 40 | 1.6 |
| `imsic_decode` | 12.03 | 16.47 | 0.65 | 37 | 1.6 |
| `imsic_decode_limits` | 11.50 | 16.79 | 0.64 | 37 | 1.6 |
| `jtag_tap` | 11.50 | 16.28 | 0.64 | 36 | 1.6 |
| `uart_tx` | 12.32 | 16.78 | 0.64 | 37 | 1.6 |
| `uart_tx_min` | 12.51 | 16.20 | 0.64 | 36 | 1.6 |
| `vcu118_clock_100000000` | 22.57 | 27.33 | 0.73 | 61 | 1.6 |
| `vcu118_clock_162500000` | 25.32 | 28.81 | 0.73 | 64 | 1.6 |
| `vcu118_clock_200000000` | 20.62 | 29.37 | 0.73 | 65 | 1.6 |
| `vcu118_clock_240000000` | 22.83 | 30.67 | 0.67 | 68 | 1.6 |
| `vcu118_clock_250000000` | 22.34 | 27.30 | 0.72 | 61 | 1.6 |
| `vcu118_clock_280000000` | 20.90 | 31.13 | 0.69 | 69 | 1.6 |
| `x3_cpu_clock_gty_div1` | 19.50 | 40.74 | 0.70 | 90 | 1.6 |
| `x3_cpu_clock_gty_div2` | 22.56 | 37.35 | 0.73 | 83 | 1.6 |
| `fetch_dir_4b` | 17.52 | 23.71 | 0.64 | 53 | 1.6 |
| `instruction_type_decoder` | 22.84 | 28.11 | 0.64 | 62 | 1.6 |
| `eth10g_pcs_rx` | 11.60 | 14.02 | 1.11 | 31 | 1.6 |
| `eth10g_pcs_tx` | 9.55 | 10.28 | 1.13 | 23 | 1.6 |
| `nic_desc_fetch` | 10.06 | 13.26 | 1.12 | 30 | 1.6 |
| `nic_pause_rx` | 9.18 | 11.99 | 1.05 | 27 | 1.6 |
| `nic_pause_tx` | 10.20 | 12.15 | 1.13 | 27 | 1.6 |
| `nic_pause_tx_gmii` | 9.75 | 11.74 | 1.09 | 26 | 1.6 |
| `vcu118_eth1g` | 16.91 | 27.79 | 1.12 | 62 | 1.6 |
| `vcu118_nic_gty` | 18.44 | 29.18 | 1.08 | 65 | 1.6 |
| `x3_nic_gty` | 19.12 | 31.97 | 1.09 | 71 | 1.6 |
| `cdc_synchronizers` | 12.56 | 15.60 | 0.64 | 35 | 1.6 |
| `generic_regfile` | 11.16 | 16.52 | 0.64 | 37 | 1.6 |
| `generic_regfile_fp` | 14.41 | 16.78 | 0.65 | 37 | 1.6 |
| `generic_regfile_int` | 16.98 | 15.32 | 0.65 | 38 | 1.6 |
| `imem_sideband_scalar_bank` | 20.98 | 23.61 | 0.76 | 52 | 1.6 |
| `sdp_dist_ram_init` | 11.97 | 14.49 | 0.64 | 32 | 1.6 |
| `sdp_dist_ram_init_min` | 13.01 | 15.28 | 0.64 | 34 | 1.6 |
| `sdp_dist_ram_init_wide` | 11.14 | 15.05 | 0.64 | 34 | 1.6 |

Historically, Unit Tests I originally ran twenty benches with three workers
under pre-Clang `g++`. Under that historical 11.5 GB layout, the three large
benches in the table below each reserved 10.5 GB or 10.0 GB and ran alone,
while fifteen small benches (`bram_ownership`, `x3_nic_gty_mac`,
`vcu118_nic_gty_mac`, `if_stage_halfword_key`, `tage_predictor_halfword_key`,
the three `_cold_return` benches, the two `_slot2_bimodal` benches and the five
probe page filter benches) reserved 1.6 GB to 2.6 GB so up to three could run
together after the larger builds. For `x3_wave1_combo`, clean pre-Clang BRAM
runs without coverage took 176.51 seconds with default initialization and
173.88 seconds with random start, peaking at 5.61 GB of cgroup memory; its
historical 2,302-second allowance used the measured full coverage cost of
`cpu_top_vector_store_routes` as a floor. The same pre-Clang runs of
`l0_cached_store_aliases` took 308.00 seconds with default initialization and
300.00 seconds with random start, peaking at 5.17 GB, and used the same floor.
`cpu_top_debug_vector` had clean standard runs only (its peak was the sampled
container cgroup `memory.current`, which includes page cache), giving a
historical provisional 469-second allowance until hosted Clang run
`51719284497` measured it with full coverage. Those historical ordinary and
toggle plans each totaled 9,032 seconds including setup and coverage uploads.
`cpu_top_mov_load_steer` historically reserved the 8.1 GB `cpu_top` estimate
(1,347-second allowance, 2.2 times its clean full coverage run) and
`tomasulo_wrapper_wbuf` historically had a 309-second allowance and 3.0 GB
estimate, adding 246 seconds under the earlier 9,818-second cap.

In the historical table below, the peaks of the two `_halfword_key` and the
three `_cold_return` benches are the largest sampled sums of resident memory
over each bench's processes with full coverage; the three `COLD_RETURN=1`
benches used one full coverage run each (with `ex_comb_synthesizer_cold_return`
keeping the margin of a slower earlier run); and the two `SLOT2_BIMODAL=1`
benches recorded the larger resident peak of their two runs:

| Bench | Standard (s) | Full coverage (s) | Peak memory (GB) | Allowance (s) | Planned memory (GB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `x3_wave1_combo` | 176.51 | — | 5.61 | 2,302 | 10.5 |
| `cpu_top_debug_vector` | 212.86 | — | 9.16 | 469 | 10.0 |
| `l0_cached_store_aliases` | 308.00 | — | 5.17 | 2,302 | 10.0 |
| `cpu_top_mov_load_steer` | 236.35 | 612.18 | — | 1,347 | 8.1 |
| `x3_nic_gty_mac` | — | 47.16 | 1.98 | 104 | 2.2 |
| `vcu118_nic_gty_mac` | — | 47.31 | 1.97 | 105 | 2.2 |
| `bram_ownership` | — | 66.36 | 2.17 | 146 | 2.6 |
| `if_stage_halfword_key` | 47.37 | 81.80 | 1.75 | 180 | 2.0 |
| `tage_predictor_halfword_key` | 27.87 | 34.83 | 1.30 | 77 | 1.6 |
| `if_stage_cold_return` | — | 76.71 | 1.60 | 169 | 2.0 |
| `pd_stage_cold_return` | — | 28.53 | 1.08 | 63 | 1.6 |
| `ex_comb_synthesizer_cold_return` | — | 11.47 | 0.97 | 30 | 1.6 |
| `if_stage_slot2_bimodal` | 38.18 | 67.31 | 1.67 | 149 | 2.0 |
| `pd_stage_slot2_bimodal` | 19.06 | 34.30 | 1.19 | 76 | 1.6 |

#### Unit Tests H at VLEN 512

Four checks run in both coverage matrices. The local times include a
clean build with four compiler jobs, one simulation thread, random
initialization and toggle coverage. Each allowance rounds 2.42 times
the measured wall time up to a whole minute. The four-worker plan uses
the measured container peaks and the 11.5 GB concurrent memory limit.

| Bench | Seconds | Peak bytes | Allowance (minutes) |
| --- | ---: | ---: | ---: |
| `vec_bf16_stream_short_v512` | 89.212 | 435,830,784 | 4 |
| `vec_dot_fp_panels_v512` | 590.785 | 2,016,796,672 | 24 |
| `vec_fp_refill_identity_v512` | 57.187 | 447,852,544 | 3 |
| `vec_fp_roll_stall_v512` | 120.859 | 507,645,952 | 5 |

#### Unit Tests J and PA56 notes

Unit Tests J continues to run `vec_dot_fp_pair` and `vec_dot_fp_all` with two
workers (unmeasured in hosted Clang run `51719284497`). Their coverage builds
need more memory than the 2.0 GB estimate for `vec_unit`, so each has its own.
The ordinary and toggle plans each total 4,491 seconds including setup and
coverage uploads. In `ci_toggle_budgets.json`, Unit Tests J points to
`ci_unit_budgets.json#/local_measurements/41`, which contains both benches; the
table below preserves that historical local measurement (recorded against
`verif/cocotb_tests/vector/test_vec_dot_fp_pair.py` SHA-256 prefix `7506327d`)
and should not be read as a fresh measurement of later test-source revisions
without re-running the coverage benches. The peak is the largest sum of
resident memory over the processes of the coverage run.

`test_doc_reference_audit.py` resolves each unit coverage measurement
reference and checks that its named cases belong to the declared unit shard.

| Bench | Standard (s) | Full coverage (s) | Peak resident (GB) | Allowance (s) | Planned memory (GB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `vec_dot_fp_pair` | 196.85 | 715.80 | 3.41 | 1,575 | 3.8 |
| `vec_dot_fp_all` | 179.41 | 850.17 | 3.28 | 1,871 | 3.8 |

Unit Tests B runs `immu_pa56`, `ptw_pa56` and `ptw_relocated_ddr`. Unit
Tests E runs `dmmu_pa56`. The PA56 benches cover Sv39 translation at the
last physical page, including walk and TLB reuse. The relocated-DDR bench
checks Svpbmt NC and IO at the new DDR base across page sizes. The registry
sets the DDR base for these benches on the BRAM CI axis. Clean coverage runs took
10.19 to 15.04 seconds and peaked below 1.12 GB per container. Each new
case has a 23- to 34-second allowance and uses its existing 1.5 GB
toplevel estimate. Historically, moving `mops` from B to C kept the pre-Clang three-worker
planned jobs at 9,781 seconds for B, 9,752 for C and 9,796 for E, including
setup and coverage uploads.

[ci_unit_budgets.json](fixtures/ci_unit_budgets.json) records the source jobs
and the original per-test allowances from the largest elapsed times across
the three runs, rounded up to seconds. The GMII PAUSE bench uses a local
full-suite measurement of 1,235 seconds after adding refresh and held-frame
cases. The expanded crypto transfer benches also record local clean-build
measurements, with a 2.2-times allowance in their planned seconds. The same
allowance covers the split-engine crypto handoff cases and clean coverage
runs of `store_wbuf`, `tomasulo_wrapper_wbuf`, `cpu_top_writethrough` and the
six back-end benches in Unit Tests C and E. `store_wbuf`,
`load_queue_writethrough` and `tomasulo_wrapper_wbuf` add 2.2 times the extra
simulation time of their exclusion cases.
The expanded `coherence_store_pressure` and `coherence_store_pressure_link1`
take allowances of 185 and 168 seconds from their clean coverage measurements.
Unit Tests A runs both store-pressure variants. `cpu_top_writethrough` uses a
960-second serial planning allowance. Its hosted worker duration includes
the simulator build and fits the allowance after the parallel multiplier for
Unit Tests D. The fixture records that duration under `hosted_measurements`.
Each job also receives ten minutes for setup and coverage uploads, more
than the observed overhead of the hosted unit jobs listed above. The initial
allowances for `coherence_cluster_lr_credit` and `coherence_l1d_grant_pressure`
are 120 and 60 seconds respectively. The service counter bench
uses 120 seconds based on the other home variants. The initial allowances
for `fetch_parcel_queue`, `cpu_debug_slice_cross_page` and `nic_mac_cdc` are
60, 45 and 60 seconds, respectively, pending hosted measurements.
`debug_conformance` allows 600 seconds, based on the other `platform_top`
builds. The four X3 reset benches use the coverage measurements above.
The expanded VCU118 reset bench allows
36 seconds pending hosted measurements. The memory-order
benches at VLEN 128, 256 and 512 each allow 120 seconds, against local runs
of 27.4, 36.2 and 41.5 seconds. The shared-link wrapper uses the 144-second
split-RS wrapper allowance. The six-entry FP station uses the 24-second
reservation station allowance. `ptw_leaf_change` uses a provisional 625-second
allowance pending hosted measurements.
The 256-entry `lq_l0_cache_256_pre_index`
bench has a provisional 90-second allowance for deferred stores, caller-supplied
index bits and upper DDR addresses. The page-reuse unit bench has a provisional
60-second allowance pending hosted measurements. `vec_integer_exec_v128`, `_v256` and `_v512` allowances (380, 680 and 1,820
seconds) are at least 2.2 times their local times with packed mask logic, also
pending hosted measurements. Each `coherence_home_progress` cluster
configuration allows 180 seconds. The staged `coherence_cbo_zero_links`
case shares a build with `coherence_cbo_mgmt_links` and adds a 17-second
allowance. The two fence retirement tests share a CPU build and allow
500 seconds for the first test and 20 for the second pending hosted
measurements. The CPU result-arbitration bench uses the
379-second allowance of the existing `directed_traps` CPU build. The five
smaller arbitration benches allow 25–30 seconds each until hosted timings
are available. Pending hosted measurements, the two external-DDR reset
cases allow 600 seconds each based on `frost_reset_release`. The three
memory-region cases allow 560 seconds each based on the platform reset
builds. The PMU accounting case allows 840 seconds based on
`cpu_top_writethrough`. The `l1d_lookup_cpu` budget includes the generated
DMA program in the shared CPU build. The AXI4-Lite checker allows 40
seconds pending a hosted measurement. The table shows
earlier shard plans. Find the current plan in `shard_planned_seconds` in
[`ci_unit_budgets.json`](fixtures/ci_unit_budgets.json).

| Assignment | A planned minutes | B planned minutes | C planned minutes | D planned minutes | E planned minutes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Before moving the five benches | 322.9 | 172.6 | — | — | — |
| Two-way rebalance | 239.4 | 256.1 | — | — | — |
| Three-way split (serial) | 193.4 | 194.0 | 172.4 | — | — |
| Five-way split (448 benches, 3/2 workers, 11.5 GB cap) | 163.0 | 162.9 | 161.2 | 78.5 | 133.9 |
| Five-way split (464 benches, 3/2 workers, 11.5 GB cap) | 158.0 | 162.9 | 157.8 | 158.9 | 158.4 |

Each unit job (A through I) runs up to four benches concurrently (J runs two
benches with two workers) via `tests/ci_parallel.py` under an 11.5 GB
concurrent memory budget (`--memory-budget-bytes 11500000000`). Heavy
full-core/platform Verilator builds (`frost`, `platform_top`, `cpu_top`, `cpu_tb`,
peaking at 3.00-6.06 GB RSS under Clang with toggle coverage) serialize on all
four runner cores via `heavy-build.lock`, while lighter unit benches backfill
beside them within the 11.5 GB ceiling (leaving ample headroom for host OS,
Docker and the hosted runner agent on 16 GB runners). In
[ci_unit_budgets.json](fixtures/ci_unit_budgets.json),
`toplevel_memory_peak_bytes` lists 208 unit tops. Of these, 204 have
measurements in `memory_peak_measurements` and four have estimated
reservations. The 1.4 GB reservation for `lq_coherence_port` includes
headroom over a 1.10 GB local peak RSS with toggle coverage.
`case_memory_peak_bytes`
records bench-specific reservations for the 9 vector full-core builds
(6.5-7.0 GB), the two failed `coherent_zero_c0*` benches (8.1 GB conservative
prior ceiling) and the two Unit Tests J benches (3.8 GB). Benches without either
estimate run alone. `tests/ci_parallel_worker.py` logs each test's sampled
cgroup and process-tree RSS peaks. [ci_verilator.py](ci_verilator.py) scales
hosted three-worker Clang unit measurements to four workers with
`UNIT_PARALLEL_3_TO_4_FACTOR = 1.15` (and serial-measured benches with
`UNIT_PARALLEL_FACTOR = 2.08`) before memory-aware longest-first scheduling
(`memory_parallel_plan_seconds`); heavy tasks that cannot pair with any
remaining task run solo on all cores at their serial budget. The regular CI
timeout is at least 2.2 times each job's planned parallel wall time.

The three cluster stress entries use paired clean builds against `e9bd53603`,
with a four-CPU quota, four compiler jobs, one simulation thread, and CI's line,
branch, user and full toggle coverage. The 3000-, 4000- and 1500-store runs took
188.83, 219.87 and 159.52 seconds; main's 1200-, 1500- and 1500-store runs took
144.29, 162.04 and 145.60 seconds. Scaling the earlier CI maxima by those paired
ratios gives 168.82, 177.75 and 158.86 seconds. The fixture takes the larger of
the local duration, scaled CI estimate and prior CI maximum, adds 10%, then
rounds up to ten seconds: 210, 250 and 180 seconds. These are conservative
plans pending fresh CI measurements. The fixture records all inputs.
The merged seeds 1, 11 and 41 reached 59, 72 and 26 same-sector DMA windows,
respectively, against unchanged floors of 6, 7 and 6.

The fast shard check evaluates the actual mark and keyword selectors, requires
exactly one selection and a budget for every unit bench, and enforces both the
80% limit and the 2.2-times parallel budget margin. The reuse planner's keyword
selection searches registry IDs and pytest marker names. The roster check
compares that selection with pytest collection, including a filter that matches
a unit marker. Refresh the per-test measurements when workloads or compilation
costs change. The unit entries in
[ci_toggle_budgets.json](fixtures/ci_toggle_budgets.json) record the same
parallel planned totals in `observed_seconds`, with their own source runs; the
remaining toggle entries retain the file's original source run. All ten
manual unit jobs use `toggle_job_minutes` within the 360-minute limit. The
216-minute split policy above applies to toggle program jobs; unit benches
follow the 288-minute policy here.

The `platform_ext_ddr_reset_async` case stops the CPU clock during DDR reset
with a stalled external DMA read reply and a partial write. It reuses both
IDs and checks AXI across the clock crossing and DDR contents across reset.
At boot it waits up to 16 SoC cycles for both the SoC and CPU resets to release.
Job A runs the split-clock case with a 553-second allowance. Job E runs
the probe-invalidation case with a 50-second allowance. Job I runs
`tomasulo_wrapper_wbuf`, whose 309-second allowance would not fit in A or E.

### Reusing formal and synthesis results

Formal proofs and synthesis are deterministic, so a CI job skips a formal task,
or the generic target or a Xilinx partition of `test_run_yosys.py`, when its
inputs are unchanged since a run in which it passed. `tests/ci_reuse.py`
computes a key for each one, a SHA-256 over:

- for a formal task, the `.sby` file and the path and content of every file
  in its `[files]` section; for synthesis, the Yosys script the test
  generates, every `read_verilog` source (including the sv2v output for the
  NIC, MAC and BF16 matrix pair), and every file other than Python and Markdown in the working
  directory, the source directories and the `-I` directories, where Yosys
  resolves includes and `$readmemh` names;
- the task's timeout, and the source of `tests/test_run_formal.py` or
  `tests/test_run_yosys.py` without its top-level `test_*` functions and the
  registry tables, whose entries for the task enter the key by value. Each
  formal key also includes the task's entry in `tests/formal_define_inputs.json`
  and hashes `tests/sby_config.py`, `tests/sby_dump.sby`,
  `tests/formal_model.cc`, `tests/formal_predicates.py` and `tests/formal_process.py`.
  The `rs_int_equiv`, `dmmu_ppn_equiv` and `l0_store_boundary_twin` keys
  include the Python validator for the corresponding elaborated model. The
  reuse tests copy these validators into their fixtures after `stage_proof`.
  The `coh_home_cmo_cover` and `coh_home_cmo_fast_cover` keys also include
  their Python replay helper. Both
  `store_completion_cofactor` keys include their source projection helper.
  All six `zvkt_vtox` keys include `tests/zvkt_vtox_projection.py` and the
  production `hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv` that it reads.
  `stage_proof` copies the replay and projection helpers and their source inputs.
- `tests/conftest.py`, the pytest settings in `pyproject.toml`, other pytest
  configuration files (present or absent), and `scripts/frost.py`;
- the identity of the tool image (a digest of its layers and environment,
  which the image build job computes and each job checks after loading the
  image), a schema version and a salt constant in `tests/ci_reuse.py`.

Editing `scripts/frost.py` changes both kinds of keys. The values of the
simulation shortcut settings and random startup seeds do not enter either
key. Synthesis settings such as `FROST_DDR_CAPACITY_LOG2_BYTES` and
`FROST_YOSYS_GENERIC_TIMEOUT_SEC` enter through the generated script and
timeout.

A `[files]` entry must be one relative path to a file in the repository, and
a synthesis source or include directory must lie in the repository or the
test's temporary directory; anything else fails the test. The key does not
depend on the checkout's location or on the order of the `[files]` lines.

A pass marker is written only after the task passes in that job, its key
recomputed after the run is unchanged, and the tool's output ends with
SymbiYosys's `DONE (PASS, rc=0)` (for synthesis, Yosys's end-of-script line).
A failure, timeout, cancellation or skip writes none. Markers are small JSON
files in `.ci-reuse/`, saved in the Actions cache as one entry per job and run.
Runs on `main` read only `main`'s entries; a pull request reads its own and
`main`'s, and its entries are visible to that pull request only. A lost entry
only means that its tasks are proved again.

The key covers the inputs a change normally touches, not every conceivable
one; a missed input is bounded three ways:

- **Canary.** In every run, a task with a marker is proved again when a hash of
  its name modulo 20 equals the run's number modulo 20 (on `main`, the count
  of `main` runs). A canary that fails fails its job, names the run that wrote
  the marker, and removes the marker.
- **Every tenth `main` run.** The gate job counts pushes to `main` in the
  Actions cache, except those marked [`[no-rtl]`](#landing-without-rtl). A
  rerun whose own count entry is still in the cache keeps its count. The cache
  can return an older count, so `tests/ci_main_runs.py` compares the restored
  one with GitHub's list of the newest 100 CI runs. The query rejects GraphQL
  errors, duplicate run or attempt IDs, unrecognized attempt statuses, and
  missing required timestamps. The count continues only if GitHub lists the
  current run and every run since the one that began the block of ten, the
  count knows each of them whose gate ended, this run has not already been
  counted, and this run is not older than the block. If a rerun's own count
  entry was evicted, the step fails closed so that reuse is disabled for that
  rerun without advancing or overwriting a newer run's count. If another
  continuity check fails, or after a successful lookup with no match, a
  lifetime starts at count 0. That run proves everything and saves fresh passes
  for run 1 once the gate confirms the count was saved. If the lookup fails,
  GitHub does not list the runs (including the current run), or the gate cannot
  verify the count, the gate still succeeds and each job reports that it proves
  every check without reading or writing markers. Within a lifetime, a `main`
  run reuses only markers from its own block of ten counts written at or before
  its count. The first run of each block reuses nothing. Unfinished checks stay
  due, so a stale pass can be reported by at most nine consecutive counted runs.
- **Forcing.** Start a full manual CI run on a branch with `reprove`
  set, or push to `main` a head commit that contains `[reprove]` (a pull
  request's commits do not carry it to the run). Changing `SALT` in
  `tests/ci_reuse.py` makes every key new; change `SCHEMA` when the meaning of
  a key or a marker changes.

A forced proof, or the proof at a new block, of a task with a marker that
fails is reported as a canary failure. Every fresh synthesis run needs
Yosys's end-of-script line. Before skipping the image download a formal job
verifies its cached selection against the independently budgeted node IDs
for the shard. It requires a nonempty, duplicate-free selection for the
same `-k` expression, test modules, workflow and image, with a reusable
marker for every task and no canaries. Invalid records force collection.
The formal queue records the same live collection it gives to its workers.
A failed collection clears the previous selection record.
Each fresh formal pass must have a memory record. A skipped proof must
have a matching reuse decision. Every job's summary lists each task as proved, reused
(with a link to the run that proved it), proved again as a canary, or failed,
and says when the run proves everything again.

The formal and synthesis jobs check out the repository without submodules and
set `FROST_SKIP_SUBMODULE_INIT=1`; none of their inputs is in a submodule.

### Reusing simulation results

On `main`, a simulation job is skipped if it passed before with the same
inputs. This covers the Cocotb, aperture, architecture, riscv-tests, benchmark,
torture, vector TestRIG and generated vector jobs. The BRAM job of the CoreMark
shard always runs, because it captures the calibration trace of its commit, and
so does scalar TestRIG, which draws other sequences in every run. Pull requests
and manual runs simulate everything.

`tests/ci_sim_reuse.py` gives each job a key, a SHA-256 over:

- the mode and contents of the tracked files selected for the job's checkout,
  including the commit of every submodule. The runner `tests/test_run_cocotb.py`
  and the two files of time budgets enter only with their modes and the parts
  named below;
- the registry entry and the scheduling budgets of each test that the job
  collects or that its scripts look up;
- the parameters, id and marks of each collected test, and whether it skips
  itself;
- the runner without the statements that only spell out tests;
- the job's matrix row and its Verilator settings;
- the workflow's definitions of the job and of every job that it needs, except
  for their matrices, and the settings that all jobs share;
- the environment variables that can change a simulation, which are the ones
  that `scripts/frost.py` passes to the image and those of the compilers and of
  Python;
- the identity of the tool image, the run that began the current block of ten
  counted `main` runs, a schema version and a salt constant.

The planner refuses an expression or shell variable in the workflow definition
of these jobs, the shared simulator builder, or any of their local actions
(including `sim-reuse` and `sim-record`) if it can differ between two runs with
one key. Interpolations (`${{ ... }}`) are scanned with single-quote awareness
(so quoted `}}` inside string literals cannot end a scan early, and unclosed or
nested `${{` templates fail closed), and forbidden context lookups (such as
unkeyed matrix properties, run variables, and wildcard filters) match
case-insensitively to mirror GitHub Actions' context lookup rules. An expression
can use constants of the repository and the event, keyed properties of the
matrix row (excluding wildcard filters such as `matrix.*`), and workflow-defined
variables (excluding run variables and wildcard `env.*`). `RUN_VALUES` scopes
every other value — such as `github.sha`, `strategy.job-index`, bare `matrix`,
naming-only matrix fields omitted from keys (`matrix.artifact_index`),
workflow/composite-action `inputs.*`, or step outputs — to one `(job or action,
step, field)`. `sim-reuse` must define its `outputs` map with `key`, `run`, and
`seed` pinned to their exact `steps.select`/`steps.decide` expressions. These
scoped entries choose steps, name artifacts or cache entries, fetch
digest-checked images or simulators, pass each job's own matrix output, or wire
the reuse actions themselves. Seed fallbacks (`steps.reuse.outputs.seed ||
format(...)`, optionally guarded by a keyed matrix condition around the
parenthesized fallback, and the shared vector `campaign_seed` fallback) are
validated structurally over a single complete `${{ ... }}` interpolation and
permitted only in the verified seed fields of simulation steps preceded by an
unconditional `sim-reuse` step (or `test-rvv`'s job environment). Duplicate step
identities are refused across all steps in a job or action (including
manual-only steps), and step `if:` fields validate interpolation syntax
(refusing unclosed, nested, or mixed expression/text templates) before
filtering manual-only steps. `RUN_STATEMENTS` likewise scopes the permitted shell
run-variable statements to their exact `(job or action, step)`. A job reuses and
records nothing if GitHub gave it another matrix row than the planner.

Before a pruned job simulates, it deletes every tracked file outside its
selected view from its working tree, and the job that builds the shared
simulators does the same. Code that directly opens, imports or reads a missing
required tracked file then fails. Git's own directory names every tracked file
and holds its contents, so the key does not cover a simulation that asks Git
for them. These files stay:

- `hw/` and `asic/sram/`, the HDL in `boards/`, the shared software,
  `tests/Makefile`, the fixtures, `Dockerfile` and most other files that are
  neither Python nor Markdown, so a change to any RTL file runs all of these
  jobs;
- the directories in `sw/apps` that its tests build and those that their files
  name;
- the Python files that its workflow steps, Makefiles and benches import or
  name (including a heuristic for chained `pathlib` `/` literal expressions
  such as `ROOT / "fpga" / "debug" / "openocd_sim.cfg"` or
  `Path("fpga/debug") / "openocd_sim.cfg"`), and those that these
  files import or name in turn;
- `tests/cocotb_clock_allowlist.txt` and `tests/combinational_reset_allowlist.txt`
  only when selected Python modules, Makefiles, workflow steps or actions
  name them, including by basename. The fast Python checks read both in
  the full checkout;
- `tests/test_riscv_vector_tests.py` and `tests/rvv_sum_operands.py` for
  `test-rvv` and the corresponding `vlen` simulator builds. Other models
  keep these files only when a separate import or literal names them.
  Before pruning a planned checkout, the `build-sim-models` job requires
  its batch in `MODELS` and refuses a mix of generated-vector and other
  models;
- all non-Markdown files of a directory in `OTHER_TREES`, expanded in `files()`
  after `closure()` if one of those selected Python files is in it. `fpga/` is
  listed by immediate subdirectory (`fpga/build/`, `fpga/common/`,
  `fpga/ddr_ecc/`, `fpga/debug/`, `fpga/flash/`, `fpga/load_software/`,
  `fpga/ooc/`, `fpga/program_bitstream/`), so importing `fpga/common/bf16.py`
  keeps `fpga/common/` rather than all of `fpga/`, and top-level scripts such
  as `fpga/hw_regression.py` keep only themselves and the files they reference.
  Non-Python, non-Markdown files placed directly under `fpga/` or inside an
  unlisted `fpga/` subdirectory enter every key;
- the runner and the two files of time budgets. They stay whole, so for these
  three files the key depends on the rules that pick the parts that a job uses.

A job that must directly open, import or read a file that these rules miss
fails because the file is not there; name the file in the code that uses it, or
extend the rules. That check does not cover optional probes, globs, directory
listings, import fallbacks or existence-dependent configuration, which can
silently change behavior when a file disappears and still pass. Submodules,
generated outputs, container image contents and Git's `.git` object store also
sit outside checkout pruning. The jobs of a pull request delete the same files
so missing required inputs show before landing.

The job's seeds come from its key. A job with the same key repeats the same
memory timing, power-up state and cocotb random values. The shards of the
generated vector campaign share one seed, which their report compares.

A skipped job downloads neither the image nor the simulators. It uploads the
coverage, the reports and the vector archive of the pass that it stands for, so
the coverage report and the campaign check cover every job. The logs of the
vector TestRIG jobs are not part of a pass, so a skipped one uploads none. Its
summary links to the run that simulated it.

A job that simulated saves a record of its pass in the Actions cache if

- its checkout matches its key after the last download and again at the end:
  every file has its contents, mode and type, nothing was added to the index or
  the working tree, and each submodule that was fetched is there with its commit
  and unchanged files. Only files that a `.gitignore` names, the job's outputs
  and those of a compiler can be added. A change that is undone between the two
  checks is not seen;
- its environment matches its key;
- it left each file that it uploads, and those files are in the cache.

The record only describes the pass. Whether it counts follows from GitHub's
list of the newest 100 CI runs, which has the result of every attempt of a job,
including one that was cancelled, ran out of time or lost its runner. The
GraphQL query uses a 45-second timeout (leaving headroom inside the two-minute
generated-vector lookup step) and fails closed on GraphQL `errors` (even with
exit status 0), duplicate workflow run or attempt IDs (across all runs),
unrecognized attempt statuses, truncated attempt lists, missing or invalid
timestamps, or impossible completed intervals (`completedAt < startedAt`).
Attempt start and end times are parsed into exact UTC chronological instants
before comparing whether a failed attempt ended at or after the recorded pass
began. A job that finds a record asks for the attempts of its own name in the
pushes to `main`.
It is skipped only if

- the list has every run from the one that began the block of ten through the
  newest listed run, with the block start present in the returned interval;
- the list shows this job as running (in a run at or after the block start),
  and the job that recorded the pass as passed to its last step;
- every attempt that ended at or after that job had begun passed too, whatever
  its key was;
- no other attempt is running. Recognized unstarted statuses (`QUEUED`,
  `WAITING`, `PENDING`, `REQUESTED`) do not count; any unrecognized status
  forces simulation.

Otherwise it simulates. It also does so if GitHub does not answer or times out.
The order in which jobs save records does not matter, and a lost or old cache
entry cannot bring back a pass that a later attempt ended. A skipped job saves
nothing.

Inputs that the key misses, such as a change of the hosted runner, are bounded
as they are for proofs. The first run of each block of ten simulates everything
with other seeds, so at most nine later counted runs can use a stale pass.
Marked runs can use it until the second run of the next block. In every run,
about one job in 20 is simulated although its pass is valid, chosen by a hash of
its name and the commit. If it fails, the job names the run in which it had
passed. A head commit message that contains `[resim]` runs every simulation,
`[reprove]` also runs every proof and synthesis check, and rerunning a job runs
its simulation. Changing `SALT` in `tests/ci_sim_reuse.py` changes every key.

### Landing without RTL

In the `CI` workflow, pushes to `main` share one concurrency group. A push waits
for the run in progress and takes the place of a waiting one. Pushes whose head
commit message contains `[no-rtl]` share a group of their own. Such a push waits
only for another marked one, and the waiting run of an RTL change keeps its
place. The ASIC flow and the frontend equivalence workflow run after `CI` in
groups of their own, which make no difference between marked and other pushes.

A marked push may change regular non-executable Markdown files anywhere. The
same rule allows other supported text, figures and recorded data in `docs/`,
`perf-modeling/docs/` and `perf-modeling/results/`, and the test files that
`HOST_TESTS` in `tests/ci_landing_guard.py` lists. Only the Fast Python job runs
those tests. Every other job names its own test files, and no other file names
one of these.

Such a test must not have a mark that another job selects. A mark can come from
any code that runs while pytest loads the file and collects its tests. The check
therefore reads all of that code, both in the commit before the change and in
the one after it. It allows only what this list describes and refuses everything
else, also syntax that it does not know. The constants that it names are at the
top of `tests/ci_landing_guard.py`.

- **The test file.** It imports pytest only as `import pytest`, uses it only as
  `pytest.<name>`, and uses only the marks in `HOST_MARKS`. Only `def` and
  `class` define tests in it: no assignment, `from` import or other statement
  binds a name that starts with `test`, `Test` or `pytest`, and no function is
  called `pytest_*`. Its tests and fixtures have only `pytest` decorators, and a
  fixture has just one. Its classes inherit only from each other and from
  builtins, and only a `class` statement may bind the name of a base class. A
  test class and the classes that it inherits from define no special methods.
  The file does not build code, load code or look attributes up by a computed
  name.
- **The files that count.** These are the test file, each `conftest.py` above
  it, every file that one of these imports while it loads, and the `__init__.py`
  files above all of them. Imports inside plain functions and classes count too,
  unless these are part of a function that is not plain. So do files that the
  functions in `LOADERS` or `importlib.import_module` load by a literal name. An
  absolute import stands for every file and package of the repository that its
  name could mean, because `sys.path` is not known. So does a relative import
  from a package without `__init__.py`, because Python merges all directories
  with the name of such a package. All other imports must be in
  `STANDARD_MODULES` or `PACKAGE_MODULES`. A module inside a package needs its
  own entry, because it could be a program, such as `unittest.__main__`. From an
  installed package a file may also import classes and the names that these
  rules know. The repository must not contain compiled Python, the metadata of
  an installed package, or a file with a name in `RESERVED`, which Python could
  load instead of its own module. Each file that counts is a regular file in
  UTF-8. No `.gitattributes` may set `filter`, `ident` or
  `working-tree-encoding`, because Git then checks out another text than the
  commit has.
- **Statements.** A file may import names, but not with `*`. It may define
  functions, classes and types, assign to names, add to a list that it made with
  a literal or a comprehension, and add or remove directories of the repository
  in `sys.path`. It may set one attribute of another package, `PATCHED`.
  Conditions, loops, `with`, `try` and `match` need plain code in their headers;
  a condition may also compare with `is` or look into `sys.path`. Everything
  else must be plain code as a whole. A block under
  `if __name__ == "__main__":` without `else` does not run then and does not
  count.
- **Plain code** computes data. Each name in it stands for plain code of the
  repository or for a name in `PLAIN_NAMES`. Each attribute that it uses is in
  `PLAIN_ATTRIBUTES` or `SPECIAL_NAMES`, or only classes of the repository have
  it. A function or class counts with everything in it, so it does not matter
  which of its methods, properties, defaults or decorators run. Plain code may
  not name a test of the test file, a test class or a class that a test class
  inherits from, because pytest reads more from these than their marks. It may
  not name a hook of a `conftest.py` either, because attributes of a hook change
  how pytest calls it. Apart from the calls that this list names, loading a file
  calls only plain code.
- **Text that has an effect.** With some arguments, functions of Python write a
  file, run a text as code or set an attribute that only a text names. Plain
  code may use these functions only in the ways that `PLAIN_USES` lists. It
  calls `replace` and `copy` only with the arguments that texts and containers
  take, because the methods of a path move and copy files. It sets no attribute
  called `name`, because `dataclasses` makes code from the name of a field. It
  uses `__init__` only as `super().__init__` in an `__init__` method without a
  decorator. The bases of a plain class are `class` statements or names of
  Python. A plain enumeration has a member with a constant, no `_ignore_` and no
  base class of the repository, because Python makes a new class when code calls
  an enumeration without members.
- **Stored values.** Marks, parameters with marks, functions, classes and
  modules are not plain. A file may give them names, put them in new lists,
  tuples and dictionaries, and pass them to a mark or to a function in
  `STORING`, which only keep them. It may not pass them to plain code.
- **Definitions.** Decorators, defaults, annotations and base classes run when
  Python defines a function or class, or when something reads them. A decorator
  is plain together with its function, or it is a mark, `pytest.fixture`, a name
  in `DECORATORS`, or a function that only defines and returns functions, which
  may have `functools.wraps` with one name as a decorator. In a test class each
  part counts by itself, so the first kind is not enough for a decorator of the
  class. A default is plain or stored. An annotation is plain, a name, or a
  combination of types. A class that is not plain has no keywords and inherits
  only from classes of the repository and from `BASES`. A name with two leading
  underscores must be in `SPECIAL_NAMES`, or in `INSTANCE_NAMES` for a method of
  a class that is not plain. The one other such binding is `__test__ = False`.
  So no class has `__set_name__` or `__init_subclass__`, for example. A class
  may also not have a private name such as `__load`, not even in code that never
  runs. In a class `Late`, Python reads that name as `_Late__load`, and pytest
  and other code can use it under that name.
- **Parameters.** All marks in the parameters of a test, and in those of each
  fixture that it gets, must be in `HOST_MARKS`. The `ids` are plain, and a
  function may compute them only if all the parameters are plain. If the code of
  another file computes the data in them, neither that file nor a file that it
  loads may import pytest anywhere, even in code that never runs.
- **The name of pytest in a text.** In those files, a call counts like an import
  of pytest if the word `pytest` or `_pytest` stands in a text or in bytes
  between its parentheses, at any depth. So does a class statement. Only two
  kinds of calls are exempt, because they clearly load nothing. A part of a
  plain call counts as plain here. The first kind is a plain call of a function
  or class of the repository, of a name in `PLAIN_NAMES`, as in
  `shutil.which("pytest")` or `str.index("pytest", "t")`, or of a method of a
  text, as in `" ".join(["-m", "pytest"])`. The second kind calls a method of
  another object that has a name, as in `words.index("pytest")`. Such a call is
  plain too, or its method is in `TEXT_METHODS`, its arguments are plain and it
  stands in a plain function, class or comprehension, but not in a class that is
  not plain. No class in those files may then define the name of the method or a
  name in `ACCESS_METHODS`, no assignment may set such an attribute and no call
  may have such a named argument.
- **What an exempt call relies on.** For both kinds, the plain code and all code
  that it names must be in those files and have no import statement. That
  includes names of the repository in annotations. The only exception is a name
  that a `class` statement gives while the file loads, such as `Load` in
  `value: Load | None`. Such a class may have no decorator except
  `dataclasses.dataclass`, under an imported name and without positional
  arguments. For the first kind, the files must show every value that the called
  name can have, and a call of each must be exempt. So a call is not exempt if a
  parameter, an item of a list, an expression such as `a or b` or the result of
  another call gives the function that it runs. The same goes for a name that
  the function around the call declares as `global` or `nonlocal`. A metaclass
  can give the names in the body of a class other values. So a call directly in
  such a body is exempt only if the class is plain or loading the file defines
  it. No call is exempt in a file whose main program imports names with `*`.
- **What this rule does not see.** It reads only the text in the call. It does
  not see a name that code puts together, such as `"py" + "test"`, or one that a
  variable or a default holds or a function returns. Other syntax that can run a
  method, such as `sys.modules["pytest"]`, is not a call. The rule does not know
  which other packages import pytest. Plain code counts as it stands in the
  file: the rule does not follow what other code passes to it or changes in it.
- **Fixtures.** The check follows every fixture that a test, `usefixtures` or
  another fixture requests, and every one with `autouse`. For a test, a fixture
  of its file replaces one of a `conftest.py` if it is defined directly in the
  module or class, nothing else there binds its name, and no other class
  inherits from the class. For another fixture, the one of the `conftest.py`
  counts as well, because a fixture can reach the one that it replaces through
  others. If one `parametrize` sets some parameters itself and passes others to
  fixtures, fixtures with the names of the first ones count too, because some
  versions of pytest follow them. An unknown fixture fails the check. Apart from
  `params` and `ids`, the arguments of `pytest.fixture` are constants. A `name`
  is a text, because `1` and `"1"` are two names for pytest. The test file may
  not take a fixture or a `unittest` test case from another file.
- **Hooks.** A `conftest.py` may define `pytest_configure(config)` to register
  marks, and `pytest_collection_modifyitems(items)` to read the names and the
  parameters of the tests. Each has exactly this one parameter, without a
  default, because pytest does not always pass a value for another kind. Its
  only decorator is `pytest.hookimpl`, with constants for `tryfirst` and
  `trylast`. Only a run with `FROST_STARTUP_SWEEP=1` may call other code from
  the second one. A `conftest.py` may not set `collect_ignore` or
  `collect_ignore_glob`, because pytest calls a method of each value in them.
- **Configuration.** The seven files that pytest 9 can read in the directories
  above the test may set only `PYTEST_OPTIONS`, or an empty `usefixtures` or
  `required_plugins`. None of them and no `setup.py` there may name `pytest11`,
  the entry point of plugins. `pythonpath` may name only directories of the
  repository. The words of `addopts` must match `ADDOPTS`, apart from
  `-p no:cacheprovider`.

In these rules a name stands for every value that the file ever gives it,
whatever the order, so the check also refuses some harmless files. The failed
job prints the reason. The check covers a run that gives pytest the test file by
its name. If pytest collects the whole directory, it also loads the other test
files and the `conftest.py` files next to them. A marked push cannot change
those, apart from other listed tests, and the check does not read them for this
one.

This static check is paired with explicit test-file lists in the synthesis jobs
and actual pytest collection checks
(`test_host_tests_have_no_mark_of_another_job` and
`test_synthesis_jobs_select_each_test_once`). A push without the marker adds a
file to the list, or takes it off if another file starts to use it.

The `check-no-rtl` job fails the run if the push changes anything else. It
starts at the last push without the marker for which GitHub lists a CI run.
A marked run may never have started, and a push can start no run at all, for
example because a commit message contains `[skip ci]`, because a workflow made
the push with the repository's own token, or because CI was disabled. The
messages do not decide this. The job passes over every push that GitHub's list
of runs lacks, and GitHub's list of pushes tells where each of these began.
Every commit since then counts, on merged branches too, even if a later commit
takes its change back. The job fails if either list is missing, does not reach
far enough or is ambiguous. A listed run can be one that waits or that a later
unmarked push replaced. Check a branch before it lands with

```bash
python3 tests/ci_landing_guard.py --before origin/main --head HEAD
```

This needs the `gh` command with access to GitHub.

The marker does not select jobs. A marked push has the same jobs as any other
push, and each of them decides from its inputs what it reuses. The run is
outside the count of `main` runs. It uses the proof markers of the last ten
counts and the simulation results of the current block of ten. If the newest
count is 10, 20 and so on, it uses the simulation results of the block before,
because the run with that count may be simulating everything. This lasts until
the next counted run, even if the run with that count has ended. It reuses
nothing if the count may be out of date. A marked run saves neither a count nor
proof markers, because a counted run could be repeating the same check at the
same time. It records the simulations that it runs. While one of them runs, and
after it failed, no run reuses an older pass of that job. A canary proof that
fails there fails the run and leaves the marker for the counted runs.

### Job order and setup cost

Each job that runs in the image checks out the repository and loads the image
before it does its work, which took about 160 seconds in the 140 Real Programs
jobs of main run 48467437493. The gate job skips the image. A formal job
can skip download and load when it reuses its whole selection, and a
simulation job skips them when it reuses its pass. Synthesis
jobs load the image before pytest checks the pass markers.

The image installs its entrypoint, the input files for `frost.py doctor`,
and the workspace directory in one layer with fixed timestamps on the files
and directories it creates or writes into. Checkouts with the same image
inputs can share the tool identity when their upstream layers match. Reuse
keys include every layer's digest and the image environment. Each job that
loads the image checks the exact exported archive.

- The image is stored in the run as one zstd file (`/tmp/frost-dev.tar.zst`),
  uploaded without deflating it again (`compression-level: 0`), alongside its
  SHA-256 digest and exact byte length (`image_sha256` and `image_bytes`). The
  archive is 1.6 GB, against 1.8 GB as a zip of the 5.8 GB tar, and unpacks as
  fast as `docker load` reads it. Jobs that stream the image use the
  [load-image action](../.github/actions/load-image/action.yml)
  (`tests/ci_transfers.py load-image`), which reads the STORE ZIP local file
  header directly from the redirected artifact stream and pipes exact
  `image_bytes` synchronously into both `hashlib.sha256` and
  `zstd -dc | docker load`, verifying the digest, pipe completion, child exit
  codes, and `docker image inspect` after both processes exit, and running
  best-effort `docker rmi -f` on any unsuccessful exit after `docker load`
  starts. Transient HTTP (`408, 429, 500, 502, 503, 504`) and transport
  interruptions allow up to three attempts with pauses of 20 and 110 seconds.
  The socket has a 180-second idle timeout. A 600-second stream deadline also
  stops both child processes if a write or flush blocks. After the final byte,
  the child processes have at least 180 seconds to finish. The 30-minute step
  limit bounds the combined attempts. A missing token or GitHub API HTTP 403
  falls back to
  `actions/download-artifact` plus `tests/ci_transfers.py load-local` with
  the same size and digest checks.
- The [submodule action](../.github/actions/submodules/action.yml) fetches
  only the named submodules, shallow and up to eight at a time. It checks
  gitlink revisions, including nested ones for riscv-tests. A transport
  error, including Git's low-speed abort, allows up to two retries. Each
  fetch has a 240-second limit including clone helpers, within a 285-second
  total allowance. Each retry clears the partial checkout and its object
  store using the logical name in `.gitmodules`. This action and the image
  transfers wait 20 and 110 seconds between attempts. The staged image
  download limits transfers to 650 seconds of the 12-minute step, leaving
  70 seconds for hashing and publishing. Lint allows 240 seconds per
  attempt to install hook dependencies. It uses the same pauses after
  transient installation errors, then runs the hooks once.
  Real Programs shards request FreeRTOS, CoreMark, CoreMark-PRO or OpenSBI
  only when their applications use it. Unit and aperture jobs need none.
  Arch Tests alone fetch riscv-arch-test. The riscv-tests, benchmark,
  torture and generated vector jobs fetch riscv-tests and its environment.
  The manual `x3-vm-ddr` and weekly `x3-svnapot-ddr` shards fetch this recursive tree.
  Lint uses those headers, FreeRTOS and both CoreMark trees. The native
  and demo jobs use CoreMark. The Linux image build uses Buildroot and OpenSBI.
  These jobs pass `FROST_SKIP_SUBMODULE_INIT=1` to the development image
  because its entrypoint otherwise fetches every missing submodule. The
  demo image has its own entrypoint.
  A job whose programs need another submodule fails on the missing
  file, and `tests/test_arch_compliance.py`, `tests/test_riscv_tests.py` and
  `tests/test_riscv_torture.py` exit with an error when their submodule is
  absent or when no test ran, so a suite cannot pass after zero tests.
  `tests/test_ci_job_order.py` ties each job's set to the programs it runs; it
  reads each program's own build files and `sw/common/*.mk`, and does not follow
  makefiles they include from elsewhere.

The Cocotb and formal matrices each admit up to 20 jobs, ordered longest
first by measured or estimated hosted duration.
`tests/fixtures/ci_hosted_job_seconds.json` records successful hosted Cocotb
durations, using the rounded-up median when several runs are sampled.
The vector string jobs use measured durations for ordering and keep their
separate execution allowances for packing. The three BRAM fetch jobs,
BRAM Vector programs and Unit Tests F, G, H, I and J use projected durations
until measured separately.
Formal jobs use the memory-aware task plan plus 600 seconds of setup,
rounded up to whole seconds. The `estimated` entries record each plan.
Equal estimates follow increasing `memory_index`.
These estimates determine job order and do not set deadlines.
Refresh both the file and the formal matrix order when durations change.
A formal shard keeps its `memory_index` for uploads. Retired indices stay
reserved. The ordinary Cocotb indices in `fixtures/ci_cocotb_artifacts.json`
determine coverage upload names and the order in which the simulator
planner groups builds. Keep retired slots as reservations and append shards
to reserve their indices. Jobs without
a reservation receive slots after the list in declaration order. Toggle jobs
keep their separately planned order.

Matrix order alone cannot prioritize jobs across the simulator fan-out.
In main run 48973327847 all 24 generated vector jobs started before the
first Cocotb job. On main, the eight competing simulation matrices now
admit at most 18 jobs between them. Generated vectors get seven concurrent
jobs for about 15–16 runner-hours of work. Architecture, both TestRIG
matrices and PA get two each. PA needs two to keep its 15 jobs from delaying
the coverage report in replay. ISA, benchmarks and Torture get one each.
Including the single native job, these families can fill at most 19 of 20 slots.
Long Cocotb jobs can compete with the remaining formal work as slots free
up. Other workflows can still occupy runners and GitHub does not guarantee
start order. Manual runs and pull requests retain the full fan-out.

A job runs one random-start sweep with a fixed allocation, shared by the build
configurations of its programs, so the grouping of programs into jobs and the
settings the workflow gives a job change how many samples each program gets.
`tests/fixtures/ci_startup_samples.json` records the sample floors per build
for each program in the ordinary and toggle coverage matrices, starting with
main at commit 031f7b698. It also lists the programs that have no sweep.
`tests/test_ci_job_order.py` plans the sweep of every job from the workflow's own
step environment and fails when a program is missing from the fixture, loses
its sweep, or plans fewer samples than its floor. `python3
tests/test_ci_job_order.py` adds new programs to the fixture and requires
`--allow-reduction` to lower or drop a floor.

The standalone legality sweep compares the decoder and the dispatch
legality module (`vec_arith_legality`) with the installed Spike instruction
implementations. It covers all 231 integer arithmetic forms, and with
`--forms fp` the 101 floating-point forms (Spike configured with Zfh and
Zvfh), or with `--forms crypto` the 20 Zvbc and element-group forms. It tests
all 512 vtype encodings (reserved configurations normalize to
vill), both mask encodings where permitted, each register field and pairwise
alias/adjacent layouts, at VLEN 128/256/512. Each binary checks its
elaborated VLEN against the reference. The integer sweep includes all 64
`vror.vi` immediates at SEW 64. The requested length is four elements for OP-VE and
one otherwise, with vstart zero and a valid rounding mode; the tracker and dispatch proofs cover restart policy, and
`vec_fp_test` the reserved rounding modes. The crypto forms are also compared at requested lengths of
0, 6, 8 and 32 elements and at vstart values of 1, 2, 4, 8 and 12, with the ROB head's element-group
bounds check added to the RTL side and Spike set to accept a nonzero arithmetic vstart, as FROST does
for OP-VE and carry-less multiply. Run
`python3 tests/test_vector_legality_reference.py --vlen 256` in the image.
The comparator source is under `hw/sim/vector_reference/` and builds against the
image's reference libraries and generated RTL header. Spike omits the general
source/source EEW reservation in the vector specification's Vector Operands
section. The comparator checks that rule separately from the instruction
functions, using operand names and the reference's SEW/LMUL, and reports those
cases as `reserved_width`. Those counts are specification checks, not agreements
with Spike. All other outcomes in the Spike sweep must agree with the reference.
The integer comparator also checks `vl=0` directly against the register
rules for `vrgatherei16.vv`, `vwaddu.vv`, `vwmaccu.vv`, `vnsrl.wv` and
`vmseq.vv`. Each `EMPTY` line counts all register triples and both mask
settings across the 22 legal SEW/LMUL pairs with undisturbed policies.

The crypto comparator checks every OP-V bits 31:12 pattern against the
three reference form lists plus configuration, BF16 and packed dots. It
also checks 32,768 vector load/store control combinations (including mew
and all four addressing modes) for rejection or routing as a load or store.
This is decode only, before register geometry and memory permissions.

The same run checks all 32,768 combinations of OP-VE funct6,
vm, funct3 and vs1 against the supported reference match masks at e32,m1.
Each of the 202 recognized combinations also exercises lengths zero through
four and start indices zero through three. This checks both decode and the
final legality decision, including rejection of unsupported SM instructions.
These checks are separate from the Spike execution totals. Use
`--negative-control` to check that a flipped outcome fails the comparison.

`python3 tests/test_vector_integer_corners.py --vlen 256 --rtl` adds fixed-point
and divide files with explicit boundary operands, at e64,m1 and e8,mf8. Narrowing
clips use e32,m1 with 64-bit sources, since 128-bit elements are unsupported.
The reference patcher records destination bytes and vxsat for every case; both
mask modes and all four fixed-point rounding modes run. Mixed-lane cases
distinguish divide results and check active, masked, tail and sticky saturation.
The manifest records nominal pairs and effective operands. Use `--resume` to retain
an existing prepared corpus and completed results. Use `--test` with exact
program stems to select a subset. With `--rtl --resume`, `--negative-control`
reruns the first program with a flipped Spike expectation. Clean `tests/` before
the RTL run and set `FROST_VERILATOR_EXTRA_ARGS` to `-GVECTOR=1 -GVLEN=256` (or the
chosen length), as for the main generated-suite runner.

The `vec_head_controls_v*` benches check both single-element loads (stride
12 bytes) and checked 32-byte sectors (stride 8 bytes with 32-bit words).
An interrupt between descriptors sees `vstart` one past the last completed
element, including on the flush edge. A final sector keeps the shield up
through retirement. A head mismatch cancels the first launch, holds a later
launch until it can publish exactly once, and lets an accepted descriptor
finish while new work remains held. An indexed load crosses a register
boundary and checks the original index after a stall through capture,
address generation or either page check. Uncached stores lose the head
during setup and must read fresh data after losing the VRF grant.
Reusing a cached decode with x0 as the new base must read address zero
even when the scalar port still holds the old address.
Other cases withdraw the head before a restarted load can trim its
length, invalidate a split access while a walk is outstanding and check
that a fatal event keeps publication stopped after the input clears.
The benches drive the ROB head directly,
so they define `FROST_TEST_VEC_HEAD_MISMATCH` to drop the system-level check
that a started run never sees such a mismatch.
The five run-hold mutation checks use unrestricted transition witnesses: a
launch advanced without its head, preparation cancellation or parking without
the started-run guard, a recaptured index word and a store-data read during a
hold. The control benches separately reach those launch boundaries from reset.

### Explicit memory capture groups

The `copy_pair_main_{pairs,steady,chases,dma_cont,dma_periodic,strides}` and
`dram_timing_main_{chases,rows,refresh,banks}` entries run in the
`test-service-captures` job when a regular CI dispatch enables
`service_captures`. Each mask runs in its own shard, with at most two shards
running at once. The steady and DMA shards receive larger wall-clock timeouts
based on clean-build measurements. Each builds one BRAM image with profiling,
16 KiB private caches, a 256 KiB L2, a 256 MiB DDR model, a scale shift of 3 and a
120-million-cycle ceiling. Each requires a passing `test_real_program` result
in fresh cocotb XML and reads the disassembly from its own build.

The job pins DDR latency at 80 cycles with jitter and reordering disabled.
To reproduce one shard from the repository root, run the simulator and then
validate its report. The `cocotb` shortcut cleans `tests/` before the run.
For capacity-only READY in the manual run, set `FROST_DDR_STRESS=0` and
leave the phase and stall overrides unset.

```bash
set -o pipefail
FROST_VERILATOR_EXTRA_ARGS='-GDDR_MODEL_LATENCY=80 -GDDR_MODEL_LATENCY_JITTER=0 -GDDR_MODEL_REORDER=0' \
  ./scripts/frost.py cocotb copy_pair_main_pairs 2>&1 | tee copy_pair_main_pairs.log
./scripts/frost.py run python3 perf-modeling/tools/capture_results.py copy_pair_main_pairs.log \
  --service-case copy_pair_main_pairs --check-gates --out copy_pair_main_pairs.json
```

The report checks the selected mask, ordered marker pairs, writeback drain,
retired work, payload and movement. Both DMA masks require completed lines
and prefetch pause activity in every window. Only `copy_pair_main_dma_periodic`
links `timer_handler` and requires timer observations. The job saves the log,
validated JSON, cocotb XML, ELF and disassembly. The program READMEs describe
the compile-time masks and capture data.

Unit Tests B runs `coherence_home_service_counters` with `PERF_COUNTERS=1`
and `FROST_TEST_SERVICE_COUNTERS=1`. The runner requires individual passes
for `service_counter_windows` (including independent memory handshakes),
`service_counter_dma_sources` and `service_counter_clean_recall`. Other
home configurations mark these functions skipped.
The aggregator bench checks all seven appended counter increments and the
original indices. The prefetch pause belongs to the cluster event bundle;
the standalone home reports zero for that field.

`perf_held_jalr_link` checks that a held JALR link counts as a second-slot
commit opportunity and that retirement waits for the link.
`perf_vector_and_store_accounting` checks vector head waits during a page
walk, store accounting after the store queue empties, and CSR snapshot
readback for write-buffer occupancy and drains during a multi-entry burst.
It also checks that the drain event is rejected as an HPM selector.

The vector memory-order benches also hold a posted store and a second memory
context through an FP divide and a full flush after retirement. They check
CSR-pending on every cycle through flag publication, release after completion,
and byte-exact readback before and after the FP destination overwrite at all
three supported vector lengths.

The manual coverage matrix gives translation reuse its own vector-program
part. Its 1,250-second program estimate retains the same allowance as before
the split, while the state/restart part stays below the 216-minute split
threshold with room for changes to the other programs.

### BF16 checks

CI covers default-on BF16 in `Unit Tests C` (`bf16_scalar_boxes`, checking
`Zfbfmin` scalar conversions in five rounding modes, NaN-boxing, kill,
reset and 4-cycle latency) and `Unit Tests H`
(`vec_bf16_mac` and `vec_bf16_widths`, checking `Zvfbfmin`/`Zvfbfwma` lane
arithmetic, legacy widening reentry, geometry and restart bounds) without
explicit `-DFROST_*BF16*` build overrides.

The Vector programs, BF16 job runs `vec_bf16_test_absent_v256` in BRAM
and DDR. Neither the core nor the firmware overrides the BF16 switches.
The program reports the expected ISA after checking instructions,
traps and all destination bytes. To repeat with the dedicated BF16
reader off, run `./scripts/frost.py cocotb vec_bf16_test_v256` or
`./scripts/frost.py cocotb vec_bf16_test_v512`. Insert `_absent` before
`_v512` for the 512-bit default profile.
Insert `_off`, `_scalar`, `_convert`, `_minima`,
`_nohalf`, `_convert_nohalf`, `_default_half`, `_convert_default_half`,
`_novector`, `_disabled_novector` or `_rolling` before the width suffix to select
another profile. The two default half cases omit the Zvfh switch from
both RTL and firmware. Prefix a listed legacy vector
case in the BF16 registry loop with `bf16_legacy_` to repeat it with all
three BF16 extensions enabled. These extended and opt-out profiles remain local.

Use the same wrapper locally for `bf16_scalar_equiv`, `bf16_convert_equiv`,
`vec_bf16_mac`, `vec_bf16_widths`, `vec_bf16_vmu_v256` and
`vec_bf16_stream_v256`. The last test has ordinary VLEN 128 and 512
controls. Both 256 and 512 accept the `_rolling` and `_unreg` variants.
Use `_rolling_two` at either width for the dedicated two-lane reader.
At 512 also run `vec_bf16_widths_v512` and `vec_bf16_vmu_v512`. With
registered reads, a widening conversion or MAC starting at zero can use
ordinary FP read-ahead beyond eight elements at VLEN 256 or 16 at VLEN
512 when the dedicated reader is off.
The four-lane executor can also read ahead for narrowing on the
ordinary path. With two lanes, narrowing uses the dedicated BF16 path.
BF16 multiply-accumulate can use either path. Set
`FROST_BF16_EXHAUSTIVE=1` for the long stream sweep. Conversion tests exhaust widening and sample narrowing.
Use `vec_bf16_vmu_default_v256` to check memory reservations with the
shipped early loads and fast turnaround. The local
`vec_bf16_dot_default_v256` case mixes BF16, packed dots and FP
read-ahead with and without a flush, with the same default switches.
The executor checks writes and untouched bytes against an integer model.
The VMU test checks the v16 through v23 source group of a narrowing
conversion even at vl=1. A whole-register load waits for backend idle.
With the sum unit, the final pair releases the sources while v8 through
v11 stay reserved for writes. The load sees this change one cycle later.
Without the sum unit both masks persist until completion. A full-length
conversion keeps the read reservation live when a load to v23 arrives.
The bench counts requests and writes to v23. A whole register takes one
256-bit transfer at VLEN 256 and two at VLEN 512. Each line has distinct
bytes selected by its address, so the readback checks the order as well
as the number of writes. An early load can
fetch its data but must wait to write v23. With early loads disabled the
descriptor itself waits. After each case slides and scalar reads check
every word of v8 through v11 and v23. Distinct FP32 inputs, nonzero load
data and seeded tails check both operations and untouched elements,
including the result from the old v23 in the upper half of v11.

```sh
./scripts/frost.py run python3 -m pytest -q tests/test_bf16.py
./scripts/frost.py run python3 tests/bf16_references.py /workspace/tests/sim_build/bf16-references --image "$(docker image inspect frost --format '{{.Id}}')"
```

The second command writes per-probe inputs, model logs, signatures and
counts. Save these before another clean. Spike checks start zero. Its probe
loads at the start of RAM and only payload x5 writes contribute to the
signature. Sail receives the probe separately from its setup and uses the
arithmetic restart override only for these traces. The probes check exact
flags on inactive scalar operands and illegal-instruction traps on widening
operations whose destination group exceeds m8. Reports distinguish
unsupported Spike probes and Spike source-width differences from
unexplained outcomes. Only ISA comparisons
permit whole-element ones for eligible inactive or tail data, including
legal mixed-width overlap. Empty bodies and prestart elements always
preserve the original data.

After the clean runs, `python3 tests/bf16_mutations.py /tmp/bf16-mutation-logs`
checks 17 individual RTL faults in a disposable local clone of the current
commit. The clone copies objects so the temporary directory can be on a
different filesystem. On the host it invokes `scripts/frost.py` for every case. Inside the
project image it runs the same test drivers directly, including
`make clean` before each simulation.
Use `--case stall` to isolate the rolling swap during a stopped beat.
The script requires an unmodified baseline for each selected command and
keeps build failures and inconclusive results separate from detections.

### Multi-configuration tiered CI

`tests/ci_config.py` defines the declarative registry of architectural build
configurations (`ConfigProfile`) and selects a profile via `FROST_CI_PROFILE`
(defaulting unset/blank to the sole enabled Tier-0 profile). Profiles are
assigned across four CI tiers so multi-configuration coverage stays well
within GitHub Actions runner limits without duplicating formal proofs or
coverage across every architecture:

- **Tier 0 (default full CI, every push to `main` and `run-ci` PR):** Runs the
  full simulation, coverage, synthesis, formal, and Linux matrices on the
  single enabled Tier-0 profile, `rvy-hybrid`. Regular simulations use the
  default hybrid RVY core and integer ABI without extra Verilator flags or
  environment settings. Tier-0 jobs leave `FROST_CI_PROFILE` unset so reuse
  keys and shared simulator model caches remain independent of secondary tiers.
- **Tier 1 (secondary regression, downstream of `plan-configs` in `ci.yml`):**
  The `non-rvy` profile sets `FROST_RVY=0` and stays disabled. The default
  TestRIG reference requires RVY. To run an individual simulation without RVY,
  [set `FROST_RVY=0`](#environment-and-output). When a Tier-1 profile is enabled,
  `tests/ci_sim_plan.py --secondary --image-root /workspace` plans the scalar
  DDR program matrix (`29` strictly scalar rows when `supports_vector=False`,
  `30` when `supports_vector=True`, plain without coverage), four scalar
  TestRIG shards (using the profile's `sail_config` base JSON and optional
  `FROST_SAIL_RISCV_SIM` executable), optional
  config-specific unit benches (`tier1_unit_mark`), and scoped simulator
  artifacts (`sim-t1-<profile>-<key>`). Every secondary and weekly job exports
  the profile's `profile_env` via `tests/ci_config.py write-env` so build and
  runtime environments stay identical.
- **Multi-model Tier-1 identity check (`tests/ci_config_identity.py`):** When
  `identity_check=True`, `check-config-identity` reconciles every distinct
  Tier-1 DDR model configuration (both shared and local Cocotb configurations
  and, under `FROST_NATIVE_BENCHMARKS=1`, both shared and local `frost-native`
  specifications) against `tier1_verilator_matrix`, failing closed on any
  unrecognized descriptor key, spec mismatch, or `FROST_NATIVE_BENCHMARKS`
  drift. It runs Verilator-only elaboration through `tests/Makefile` (Cocotb)
  and `hw/sim/native/Makefile` (native), stopping before C++ compilation,
  hashes single-pass lexically normalized generated C++ (preserving ordinary
  and C++ raw string literals verbatim) plus each native spec's normalized
  `.build-config`, compiler settings, and native harness sources together with
  a closed non-RTL input digest (runner and compiler scripts, cocotb tests,
  `hw/sim/native/` non-Markdown sources, runtime libraries, apps, production
  DDR budgets, workflow/action definitions, submodule commit SHAs, and
  compiler settings), and validates any restored `ci-config-id-v2` pass marker
  against complete GitHub Actions history on `main` through the current run
  (requiring explicit completed `SUCCESS`/`SKIPPED` evidence on intervening
  push runs and failing closed on pull requests, missing `main_run` or
  current-run history, force flags, canary triggers, `FULL_RUN_PERIOD`
  boundaries, or any non-passing attempt). Native harness hashing rejects
  symlinked files and directories, including `hw`, `hw/sim` and
  `hw/sim/native`. Pass markers are recorded only by the push-only
  `record-config-identity` job after all Tier-1 DDR shards
  succeed on `main`.
- **Tier 2 (purecap elaboration + weekly regression):** On every push and
  `run-ci` PR, `test-purecap-elab` runs strict `yosys-slang` elaboration
  (`tests/slang_frontend.py --top <elab_top> --define ...`) and a Verilator
  compile check for each enabled Tier-2 `rv64y_purecap` profile. The weekly
  `test-purecap-weekly` job specifies strict elaboration, Verilator compilation
  and 100 generic TestRIG cases. The purecap profile is disabled. The
  [RVY compiler](../docs/tooling.md#rvy-compiler) is available in the common image.
- **Tier 3 (weekly / manual full sweep):** `.github/workflows/multi-config-weekly.yml`
  (Wednesday 03:41 UTC) invokes the standalone reusable workflow
  `.github/workflows/multi-config-sweep.yml`, which plans via
  `tests/ci_sim_plan.py --tier3 --image-root /workspace` and runs the full
  scalar BRAM + DDR programs plus all non-empty BRAM unit shards (`81` Verilator
  rows when `supports_vector=False`, omitting all-vector unit shards such as
  `Unit Tests J` and rewriting mixed-shard `pytest_filter` expressions to
  preserve all `484` scalar unit tests across the remaining `9` unit shards;
  `84` rows including all `10` unit shards when `supports_vector=True`), PA
  boundary checks, scalar architecture compliance
  (`10` rows when `supports_vector=False`, `11` with `Zfa_H` when
  `supports_vector=True`), riscv-tests/benchmarks/torture, scalar TestRIG, and
  profile-scoped coverage (`coverage-tier3-<profile>-*`).

The secondary and weekly planners report ordinary simulation costs per
selected profile on standard error. Planned seconds and hosted seconds
are separate estimates from the default profile's job fixtures. Each
filtered unit row counts as a whole shard. These sums exclude simulator
builders, TestRIG, purecap elaboration and other jobs.

Secondary and weekly TestRIG jobs run `tests/ci_testrig.py`. Use the same
entry point for local profile runs and set `FROST_CI_PROFILE`. Standalone
`tests/test_testrig.py` keeps the default configuration. The profiled
entry point resolves the registered base JSON in `verif/testrig/` before
applying the vector, WFI and platform overlays and setting DDR capacity.
The workflow passes `FROST_SAIL_CONFIG` from the matrix. A mismatch with
the registered file fails, as does a missing file. This setting belongs to
the workflow and cannot be supplied through `profile.env`. The secondary
identity key includes the base file's contents, path, ABI and vector
support. The JSON does not change the compiled simulator key.

#### Activating additional configurations

1. **Step 1 (initial secondary and purecap activation):** Set `enabled=True`
   and supply the profile's `verilator_extra_args`, `slang_defines`, `sail_config` and any
   `FROST_SAIL_RISCV_SIM` override in `tests/ci_config.py`. Register any
   configuration-specific formal proofs in `FORMAL_TARGETS` with explicit
   defines/parameters inside each `.sby` `[script]` section and
   `tests/formal_define_inputs.json`.
2. **Step 2 (vector support enabled on secondary profile):** Flip
   `supports_vector=True` on the Tier-1 profile in `tests/ci_config.py` to
   include vector-enabled DDR rows, vector unit tests in Tier 3, and `Zfa_H`.
3. **Step 3 (promoting the secondary profile to Tier 0):** Swap `tier=0` and
   `tier=1` (and their `verilator_extra_args`) in `tests/ci_config.py` once the
   RTL default changes. Save the old Sail settings for the demoted profile and
   put the promoted settings in `sail_frost.json`.

## Integrated Matrix Extension (`Zvvm` 0.9.0) checks

The [matrix switch table](../fpga/README.md#vector-and-floating-point-switches)
lists the default settings by vector width.

`tests/test_zvvm.py` checks the shared `fpga/common/zvvm.py` settings,
complete accept/reject elaboration oracle across VLEN 128, 256, and 512,
bit-exact `verif/models/zvvm_ref.py` reference, `CocotbRunner` and
`build_step.tcl` switch validation, and `cpu_ooo` elaboration rejection checks.

```sh
./scripts/frost.py run python3 -m pytest -q tests/test_zvvm.py
./scripts/frost.py cocotb vec_cfg_unit_zvvm_v256
./scripts/frost.py formal --target zvvm_off_equiv
./scripts/frost.py formal --target zvvm_decode_equiv
```

`vec_cfg_unit_zvvm_v128` and `vec_cfg_unit_zvvm_v256` exercise `vec_cfg_unit`
with `FROST_VECTOR_ZVVM_STATE=1`. The low-byte and single-upper-bit sweep
accepts 94 sampled `vsetvl` values and 88 for each immediate form.
`vec_vsetvl_test_zvvm_v128` and `vec_vsetvl_test_zvvm_v256`
run `vec_vsetvl_test` with only the state switch enabled, including the `vtype`
field transitions and illegal-instruction traps on each disabled group of
matrix and tile words. The two immediate tests also require a completed
but unretired producer for the encoded register number x19.
The runner rejects a mismatch between the simulator's VLEN and the unit
oracle or an explicitly sized `vec_vsetvl_test` image. Geometry parameters
accept both `-G` and `--G` with decimal or based literals. The runner
normalizes those values before Make and preserves quoting in other arguments.
If a registered case specifies `EXTRA_CFLAGS`, that setting replaces the
caller's value before the runner synchronizes the matrix option.
`zvvm_off_equiv` compares against frozen sources with all four switches at
zero for VLEN 128, 256 and 512.
`zvvm_decode_equiv` proves the package decode and legality predicates and
the enabled `vec_cfg_unit`/`csr_file` `vtype` state rules. Its default cases
check all three datapaths and the state at VLEN 128, 256 and 512.

The ordinary vector build enables all three datapaths at VLEN 128, 256
and 512. Setting all four switches to zero selects base vector state. The
tile-only configurations isolate transfers from both compute groups.

The board program `vec_matrix_test` also runs in simulation as
`vec_matrix_test_v128`, `vec_matrix_test_v256` and `vec_matrix_test_v512`
(explicit selections).
It uses the supported compute shape, e32 with λ = 1. The number of rows
is VLEN/32. Each register group from LMUL 1 through 8 supplies full,
partial and empty column counts. The scalar reference checks int4, int8
and int16 with both signs of each operand, and BF16 products with exactly
representable sums. `FROST_MATRIX_TEST_SEED` selects a 64-bit decimal or
hexadecimal seed for the generated operands at build time. The program prints
the seed at startup. Readback covers all 32 registers. An illegal nonzero
`vstart` must trap at the multiply and preserve the data. FROST rejects the
four unsupported opcodes and five reserved or unsupported `vm=0` encodings,
which include microscaling forms. The test
also requires FROST to report the instruction in `mtval` and trap BF16
operations for reserved `frm` values, alongside `mstatus.VS`/`FS` Off,
non-BF16 `altfmt`, `vd` misalignment and overlap, `vl % LMUL != 0`, and
non-e32, fractional or `vill` settings. The BF16 cases check `FS`, a
signaling NaN in an inactive column, zero signs, round-to-odd
intermediates and ties under five rounding modes, including identical
inputs at both `bs=0` and `bs=1`. They read `NV`, `OF|NX` (`5`), `UF|NX`
(`3`) and `NX`, verify sticky flag preservation, check the saturated
overflow result, and read zero after an adjacent clear. They also test
adjacent `fflags` and independent adjacent `mstatus` reads after a
multiply, and check that an in-flight multiply keeps its old rounding
mode when followed by a change to round toward positive infinity while
the new mode reads back `3` and governs the next multiply. A timer
interrupt must occur strictly between the first and last multiply. The
handler saves the vector state, clears `bs` and both `altfmt` bits,
selects the maximum length for e32,m8 and overwrites all 32 registers
with four `vmv.v.x` instructions. The test checks restoration of all 32
registers, `vl`, `vtype`, `vstart`, `fcsr` and `vcsr`, including a
separate interrupt with nonzero `vstart`. Each opcode must take at least
one interrupt within the load, multiply and store sequence across the
sweep.
With `vstart=0` and LMUL 2, an incomplete column must trap. BF16 also
checks all three reserved input-format combinations at zero and nonzero
length and the three reserved rounding modes. The program checks the trap
PC and instruction bits, sticky flags and all 32 vector registers.
The simulations run the program from cached DDR. The
[FPGA runner](../fpga/README.md) selects the
available groups and runs the separate tile test on images with the
memory extension.

Use `vec_head_mmu_zvvm_tile_v128` or `_v256` for the address and register
walk, `vec_unit_memorder_zvvm_tile_v128` or `_v256` for dependencies and
`vec_tile_lsu_test_v128` or `_v256` for whole-core transfer, fault and
interrupt checks. The CLI case `vec_tile_lsu_test_v512` also checks
the largest e8,m8 transfer, including restarts at elements 255 and 511.
The default `vec_head_mmu_v512` and `vec_unit_memorder_v512` cases
exercise the walker and memory ordering at full width. The
programs also check adjacent scalar and tile accesses
to dirty lines with no fence in between. The unit checks include a masked
element at the end of a transposed line. Both head tests also check
misaligned 16-, 32- and 64-bit elements across page boundaries, including
the physical page, fault address and restart index for either half.

The head tests also place the fourth e16 column of each C tile row on an
unmapped page. With `ta,ma` they compare every uncached transfer, store
strobe and load byte enable for a masked tile and a shortened tile.
Enabling the fourth column in the first row must cause a page fault at
index three after three successful transfers.

`vec_mem_reserved_forms_test_zvvm_tile_v256` checks the
8,192-word sweep including 256 legal tile encodings at e64,m1.
The tile profile admits 470 encodings and rejects 7,722. With tiles
disabled it admits 214 and rejects 7,978. The runner supplies
the effective switches to firmware that checks the full `vtype` value.
The whole-core RVV architecture, reference and random differential
tests run with the matrix extension switched off. The vector unit's
`test_integer_spike` runs in the standard and tile configurations.
It uses ordinary vector types with the upper `vtype` fields clear.
It does not check matrix operations or changes to those fields.
`zvvm_tile_equiv` checks decode priority, walk progression and span
eligibility in the vector formal job at 128 and 256 bits. The same
job runs the 512-bit decoder with stride spans. The 512-bit walk
and the decoder without spans are CLI tasks. The span-exit and run covers are
explicit CLI tasks. The default PMA map reaches eleven exits. The remaining
exit requires an uncached region directly above cached DDR.
The `zvvm_off_equiv` tasks `zvvm_vhead_on_v128_stride_prove` and
`zvvm_vhead_on_v256_stride_prove` compare ordinary loads and stores with
tiles enabled against the original memory controller. They exclude tile
instructions at the input and check both the common state and the outputs.
Use `vec_unit_memorder_zvvm_tile_legacy_v128` and `_v256` to exercise
the same memory checks with early loads, stride spans and fast turn off.

`cpu_top_debug_zvvm_v128`, `_v256` and `_v512` replay a
straight-line program with a separate software interrupt and debug halt in
each observed operation state. Both handlers switch vector configuration
and restore the interrupted state. The checks compare the resume PC,
memory results and vector CSRs with an uninterrupted execution.
For uncached tiles the test also requests each event after the first
store reaches memory and before its response. It checks the saved
store PC and `vstart=1`, then checks every accepted read and write
in order to catch skipped or repeated accesses.
A second program releases a burst of multiplies and scalar address
calculations from one load. It checks that both ALU2 result slots fill,
narrows two FP32 registers per operand, runs a BF16 matrix product and
narrows its first two columns. It checks the stored bytes and flags.
A third program reads both ends of a full int4 tile with
`vmv.x.s` in all four signedness modes and both halves of the file.

`vec_matrix_exec_v128`, `_v256` and `_v512` check int4, int8 and
int16 against the integer reference. Every int4 shape and signedness
runs with the first and last aligned accumulator group. The
`vec_matrix_engine` cases at all three widths cover shared register
ports. The VLEN 128 and 256 `vec_matrix_unit` configurations check head
legality, format capture and dependencies on the last accumulator register.
The memory ordering case compares loads and stores around matrix issue
with an in-order register and memory model. It also checks that a disjoint
load can write its result while the matrix unit owns its operands. When
tiles are enabled, with early loads enabled a transposed tile load
overlaps BF16 execution and replaces source B at all three widths, a
transposed store reads the final two accumulator registers after BF16
execution, and a transposed tile load overlaps integer execution and
replaces those final two accumulator registers at all three widths.
With early loads enabled, both streams must have a load waiting to
write a register reserved by the busy matrix engine. Both streams check
for premature writes, compare flag values and pulse counts, require
pending on each flag pulse and verify all 8 KiB of memory including the
store at +0xd00. At VLEN 128 the load replacing the final pair was
pending for the last busy cycle and requested data on the first idle
cycle. A matrix product supplies the mask
for the following stores. The test also checks linear `e8,m1` transfers
and eight active positions in both masked `e8,m8` layouts, including
element `VLEN-1`.
The `vec_matrix_dual_unit_v128`, `_v256` and `_v512` handoff
case checks all registers against a sequential model after mixed vector
and matrix work. It exercises exact and inexact division, packed
saturation, integer multiply and dot products, and dependent AES,
GHASH and SHA groups at the two- and four-cycle forwarding distances.
The `_off_v256` executor and engine checks exercise disabled configurations.
`zvvm_int_equiv` proves the arithmetic lanes and the two stages of the
production `vec_matrix_int_reduce` with independent products in all four
positions. CI checks the VLEN 128 executor schedule with independent C rows.
The VLEN 256 partitions and covers are available by name.
The unit tests hold the completion port and flush at each clock before
and after retirement, then read every accumulator register.

`vec_matrix_bf16_pair` checks the round-to-odd pair sum. The
`vec_matrix_bf16_{exec,engine,unit}_v{128,256}` checks cover BF16 alone.
Run `vec_matrix_engine_v512`, `vec_matrix_bf16_engine_v512` and
`vec_matrix_dual_engine_v512` from the CLI for integer, BF16 and
combined builds. Each checks a full 16-column product with disjoint
m8 sources at v0 and v8 and the accumulator at v16.
The `dual` unit and engine cases use the default build. CI checks the
combined executor and unit at all three widths, the engine at 128 and
256 and the disabled engine at 256. The weekly schedule also runs
the combined engine at 512. The BF16 formal selection includes
the pair, both lanes, a VLEN 256 sequencer partition and the shared
integer/BF16 ownership check. Use the CLI for additional partitions,
the debug sweeps, isolated BF16 execution, the arithmetic covers and
`zvvm_v512_matrix` (bounded VLEN 512 matrix sequencing and inductive
`vec_unit` half-register-file reservation and pending-flag checks).
The `zvvm_decode_all` tasks exercise the three datapaths together.

For a BF16 product with both sources in `v8` through `v11`, run
`zvvm_bf16_exec_v256_m2_bmc` and `zvvm_bf16_exec_v256_cover` under
`zvvm_bf16_equiv`. With LMUL=4 and vl=12, the last pass uses a
signaling NaN in `v11`. The result must raise NV, produce canonical NaNs
in row zero of the three active columns and throughout column zero, and
preserve the five tail columns.
The other LMUL=4 cases in this proof use at most two columns.
