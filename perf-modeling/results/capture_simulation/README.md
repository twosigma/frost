# Memory capture validation

The capture applications are opt-in. Each named RTL group uses shift 3,
16 KiB L1, 256 KiB L2, 256 MiB DDR and one execution. Service settings are
38, 80 and 160 cycles with jitter and reordering disabled. A complete sweep
contains 30 executions and 114 measured windows. No calibration parameter
changes as a result of this capture.

Simulation collection: 16/30 executions, 42/114 windows.
Revision 3 replaces the periodic workload with 1,024 bytes every 65,536 cycles,
preserving its average byte rate and the strict 0.5% whole-interrupt duty gate.
The observer still includes save/restore, MRET and adjacent normal stalls.
The executable prints its schedule and the parser rejects the former schedule.
See [the program rationale](../../../sw/apps/copy_pair/README.md).

Revision 2 corrected source-2 attribution, bank row changes, pre-window drains
and the preceding snapshot bank. All collected logs use framing=2 and preserve
source identities. Half streams drain separately and retain cache contents.
Legacy pc[0..105] include setup; instret, HPM and cache counters exclude the
profiling readout. Functional success, the complete ordered kernel set, all
141 counters, refresh samples, observed quiescence and instruction windows
are required. Overlap and interrupt duty remain separate analysis gates.

`default_equivalence.json` records 15 Yosys/slang component proofs against the
starting main commit, with source and log hashes. The tracked reproducer is
[`check_capture_equivalence.py`](../../tools/check_capture_equivalence.py).
From a clean checkout, run this in the repository image; choose a fresh output
directory because the command refuses to overwrite prior evidence:

```sh
./scripts/frost.py run python3 perf-modeling/tools/check_capture_equivalence.py \
  --base 5d65b43b9d3f8cdf828e4b6a920926fcbf397051 \
  --out /tmp/capture-equivalence \
  --report /tmp/capture-equivalence-report.json
```

The command archives the reference sources itself and regenerates all inputs,
elaborations, contracts and logs. PERF_COUNTERS is zero throughout. Both
ENABLE_COHERENCE=0 and 1 are covered; MEMORY_LINK_STAGES remains at its default
zero. Each component retains its sequential logic. Child outputs are common
arbitrary inputs; child inputs are compared outputs. Memory parameters and
initial contents match and every memory interface is compared. The source
guard checks the unchanged-child premise and the package's added fields.

The default home, cluster, cache, core, hart and CPU contracts prove all added
producer bits zero and all added consumer bits irrelevant. The profiling
aggregator is absent in both default CPU configurations. Checks use
`check -assert`, structural/simple equivalence, two-step induction and
`equiv_status -assert`, without undriven-net substitution. Inverting the home
readiness output must fail the same proof. Directed simulations separately
check enabled counters, delayed clean recalls, blocked prefetches, both DMA
opcodes and source identities, and both snapshot banks. No untracked evidence
directory is required to reproduce these checks.

Revision 2 checks each corrected behavior separately:

| Concern | Check |
| --- | --- |
| DMA attribution | Both read/write opcodes count for source 2 and remain excluded for source 0. |
| Writeback events | External write requests/responses agree with sent occupancy; delayed clean recalls have valid occupancy above frozen occupancy; blocked prefetches add no slot-decline event. |
| Bank groups | Every access changes its bank's open row at shifts 0 through 3; lines remain unique and each group uses seven L1 sets. |
| Phase boundaries | Named captures observe zero valid writebacks at each quiescence marker. L80 read_dirty has 1,024 writes and exactly 87,040 sent-slot cycles. |
| Counter windows | Current/preceding snapshot tests cover indices 134 through 140. Retirement observations exclude profiling readout; legacy counters remain diagnostics. |
| Interrupt boundary | Interrupts are masked before the final cycle read and snapshot; status, abort and drain follow. |
| Warm and half streams | The L2 warm pass starts with clean priming. Each half drains separately while retaining cache contents, matching model preparation phases. |
| Failure retention | A compiled C runner with controlled counter reads rejects both an earlier zero-cycle window followed by a positive window and a final zero-cycle window. |
| Session gates | Command-line tests reject invalid overlap, refused starts, persistent spread and missing duty evidence; a repeat request exits nonzero. |

The C verdict regression substitutes the architecture-specific memory kernels
and counter interface while executing the application's runner and final
verdict directly from its source. Full executable behavior is checked by the
named RTL captures. The two fast suites are `pytest tests -m 'not cocotb and
not synthesis and not formal and not slow'` and `pytest perf-modeling/tests`,
both run in the repository image.

The fresh main suite recorded 5,092 passes and one history-check failure:
`origin/main` had removed vector exceptions after this branch's base, while
this branch left that policy unchanged. The affected check is rerun with
`FROST_VEC_PERF_BASE=5d65b43b9d3f8cdf828e4b6a920926fcbf397051`, the fixed
branch base. `validation.json` retains the original full-run exit code and
log identity alongside the separate rerun result and unresolved-failure count.


## Revised program and collection evidence

`program_equivalence.json` records clean builds of the previous and revised C
source with masks 0x001, 0x007, 0x018, 0x020, 0x040 and 0x100 at shift 3.
Loaded bytes, entry point and every PT_LOAD segment (including BSS extent)
are identical. Each reused ELF's loaded bytes and segments match the current build;
original ELF hashes are retained because unloaded metadata can differ. A
separate periodic comparison proves that C formatting changed no loaded bytes.
All other recorded sources must match the current tree. Both complete
applications also build at shifts 0 and 3. No RTL changed in revision 3, so
the 15 default-build proofs retain their exact source identities.

The steady L80 simulator passed, but a wrapper edit shifted its read offset
and overwrote the UART log after completion. `collection_faults.json` retains
the PASS XML identity, wrapper exit 127 and saved executable identities. None
of that execution's eight measurements is collected; a separate replacement
runs in the continuation. The successful XML cannot recover the missing per-window measurements
or supply their model ratios.

The superseded L80 periodic observation is retained in
`superseded_periodic.json`: all six former duty bounds failed at 0.61%–0.93%.
It is excluded from the revised matrix because its workload changed, not
because a failed gate was waived. The new L80 observation is in
`measurements.json`; native captures still lack whole-interrupt evidence.
Exit 4 can accept acquisition with only that gap, never periodic calibration.
Exit 1 fails known gates, exit 3 requires more runs, and only exit 0 accepts
all analysis gates. The C-body lower bound alone can disprove the duty gate.

| Revised L80 window | Interrupts | Whole-interrupt duty |
| --- | ---: | ---: |
| copy_dmap_h1 | 12 | 0.4404% |
| copy_dmap_h2 | 12 | 0.4556% |
| read_dmap_h1 | 6 | 0.3184% |
| read_dmap_h2 | 6 | 0.3197% |
| stride16_dmap | 5 | 0.2976% |
| stride32_dmap | 4 | 0.2890% |

The separate copy_clean capture contains 43,019 validated
instructions and 16,384 eight-byte DDR accesses,
covering the entire 65,536-byte source and destination once each. Its sealed
instruction count matches aggregate retirements, its saved ELF matches the
stream identity, and its instruction window excludes counter-array readout.
The isolated source archive has no Git metadata, so the raw trace reports
`rtl_commit=unknown`; the result instead binds its source parent and an exact
comparison of the archived simulator and RTL sources with this tree. C source
formatting differences are covered by the saved loaded-program comparison.
No trace header was rewritten. `validation.json` includes this result and both fresh fast suites.

## Outstanding executions

The matrix is incomplete (`measurements.json.complete=false`). The exact
remaining cases and their units are recorded in `manifest.json`; persistent
units continue to retain logs, results and executable identities.

| Case | Required before |
| --- | --- |
| `copy_pair_main_chases_L160` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_chases_L38` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_dma_cont_L160` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_dma_cont_L38` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_dma_periodic_L160` | Accepting this periodic service setting or periodic calibration |
| `copy_pair_main_dma_periodic_L38` | Accepting this periodic service setting or periodic calibration |
| `copy_pair_main_pairs_L160` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_pairs_L38` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_steady_L160` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_steady_L38` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_steady_L80` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_strides_L160` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_strides_L38` | Interpreting its model ratio or accepting a new fit |
| `copy_pair_main_strides_L80` | Interpreting its model ratio or accepting a new fit |

These cases can wait during independent native acquisition because acquisition
saves new observations without fitting or validating a model. All DRAM groups
have completed at all three settings; representative copy pairs, chases and
continuous DMA have completed at L80, and revised periodic duty is checked
there directly. The remaining nonperiodic executables are unchanged at the
loaded-byte level and share the verified drain/snapshot library. Long-stream
cases extend working-set coverage; L38/L160 cases extend service sensitivity.
Neither completed cases nor native observations stand in for those missing
checks. Their ratios remain unaccepted, periodic native duty stays unmeasured,
and U08 remains open. Complete the corresponding cases before any fit or
closure claim. Failed simulations or failed measured gates are never deferred. The separately
recorded log-collection fault has a successful simulator XML but supplies no
measurements until its replacement completes.
