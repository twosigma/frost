# Memory capture validation

The named RTL groups use shift 3, 16 KiB L1, 256 KiB L2, 256 MiB DDR and one
execution at each of 38, 80 and 160 cycles, with jitter and reordering disabled.
A full matrix contains 30 executions and 114 measured windows. No calibration
parameter changes as a result of this capture.

Simulation collection: 20/30 executions, 64/114 windows.
Revision 4 uses 2,048 bytes every 131,072 cycles, preserving the average offered
byte rate while reserving at least 20% of the steady interrupt-duty budget.
The observer still spans the last normal retirement before entry through the
first normal retirement after return, including save/restore, MRET and adjacent
stalls. Qualification requires at least one interrupt, zero refused starts,
and a summed bound below 0.5% of the window. For the steady-duty check,
divide the same sum by `interrupts × 131072` cycles. This window average
must be at most 0.4%.
See [the measured rationale](../../../sw/apps/copy_pair/README.md).

All six periodic windows are collected and gate-checked at L38, L80 and L160.
Every copy group now has a complete L80 representative, including all eight
steady/offset windows and both stride windows. All DRAM groups have completed
at all three settings. Only the ten nonperiodic sensitivity extensions may
remain during independent native acquisition; each is listed below.

Revision 2 corrected source-2 attribution, bank row changes, pre-window drains
and the preceding snapshot bank. All collected logs use framing=2 and preserve
source identities. Half streams drain separately and retain cache contents.
Legacy pc[0..105] include setup; instret, HPM and cache counters exclude the
profiling readout. Functional success, ordered kernels, all 141 counters,
refresh samples, quiescence and instruction windows are required. Overlap and
interrupt duty remain separate analysis gates.

`default_equivalence.json` records 15 Yosys/slang component proofs against the
starting main commit, with source and log hashes. The tracked reproducer is
[`check_capture_equivalence.py`](../../tools/check_capture_equivalence.py).
Reproduce the component checks at `ff38f773f` in a clean standalone checkout
with the listed base available to Git inside the container. The source guard
allows the capture RTL changes and Markdown. Later RTL changes in the guarded
paths make that historical comparison fail.

```sh
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/capture-equivalence.XXXXXX)
./scripts/frost.py run python3 perf-modeling/tools/check_capture_equivalence.py \
  --base 5d65b43b9d3f8cdf828e4b6a920926fcbf397051 \
  --out "$results_dir/proofs" \
  --report "$results_dir/report.json"
```

The command creates the `proofs` subdirectory, archives the reference
sources and regenerates all inputs, elaborations, contracts and logs.
PERF_COUNTERS is zero throughout. Both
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

An earlier main suite recorded 5,092 passes and one history-check failure:
`origin/main` had removed vector exceptions after this branch's base, while
this branch left that policy unchanged. The affected check is rerun with
`FROST_VEC_PERF_BASE=5d65b43b9d3f8cdf828e4b6a920926fcbf397051`, the fixed
branch base. `validation.json` retains the original full-run exit code and
log identity alongside the separate rerun result and unresolved-failure count.


## Program and collection evidence

`program_equivalence.json` compares clean builds of the previous and revised C
source for masks 0x001, 0x007, 0x018, 0x020, 0x040 and 0x100 at shift 3. Loaded
bytes, entry and every PT_LOAD segment, including BSS extent, are identical.
The archived copy ELF comparisons, including the periodic observations,
are against the builds recorded in the validation files. Original ELF
hashes are kept because unloaded metadata may differ. Both complete
applications also built at shifts 0 and 3. The matrix source hashes and
default proof hashes match the sources at `ff38f773f`.

The earlier steady L80 simulator passed, but a wrapper edit lost its UART log.
`collection_faults.json` retains the PASS XML identity and wrapper exit 127.
Its eight measurements were never accepted. The separate replacement has now
completed with its original wrapper unchanged; all eight windows are parsed
and gate-checked in `measurements.json`.

`superseded_periodic.json` preserves both prior schedules: the 32,768-cycle
schedule failed all six L80 duty bounds; the 65,536-cycle schedule passed its
window gate but left only 1.3% steady reserve in copy_dmap_h2. Both are excluded
from the revised workload matrix because the program changed. Neither a failed
gate nor the narrow reserve is waived. The following observations use the new
schedule and the unchanged conservative observer. Steady duty divides total
observed interrupt cycles by `interrupts * 131072`; reserve is the remaining
fraction of the 0.5% budget, not a discount from an incomplete final period.

| Service | Window | Interrupts | Cycles/interrupt | Window duty | Steady duty | Budget reserve |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| L38 | copy_dmap_h1 | 5 | 286.60 | 0.2041% | 0.2187% | 56.3% |
| L38 | copy_dmap_h2 | 5 | 273.40 | 0.1942% | 0.2086% | 58.3% |
| L38 | read_dmap_h1 | 2 | 216.00 | 0.1182% | 0.1648% | 67.0% |
| L38 | read_dmap_h2 | 2 | 238.50 | 0.1305% | 0.1820% | 63.6% |
| L38 | stride16_dmap | 2 | 221.00 | 0.1361% | 0.1686% | 66.3% |
| L38 | stride32_dmap | 1 | 230.00 | 0.0916% | 0.1755% | 64.9% |
| L80 | copy_dmap_h1 | 6 | 326.17 | 0.2388% | 0.2488% | 50.2% |
| L80 | copy_dmap_h2 | 6 | 320.17 | 0.2262% | 0.2443% | 51.1% |
| L80 | read_dmap_h1 | 3 | 204.00 | 0.1416% | 0.1556% | 68.9% |
| L80 | read_dmap_h2 | 3 | 235.00 | 0.1687% | 0.1793% | 64.1% |
| L80 | stride16_dmap | 2 | 231.00 | 0.1295% | 0.1762% | 64.8% |
| L80 | stride32_dmap | 2 | 225.50 | 0.1632% | 0.1720% | 65.6% |
| L160 | copy_dmap_h1 | 9 | 406.00 | 0.2998% | 0.3098% | 38.0% |
| L160 | copy_dmap_h2 | 10 | 373.50 | 0.2747% | 0.2850% | 43.0% |
| L160 | read_dmap_h1 | 4 | 240.75 | 0.1571% | 0.1837% | 63.3% |
| L160 | read_dmap_h2 | 4 | 222.50 | 0.1447% | 0.1698% | 66.0% |
| L160 | stride16_dmap | 3 | 267.67 | 0.1612% | 0.2042% | 59.2% |
| L160 | stride32_dmap | 2 | 220.50 | 0.1208% | 0.1682% | 66.4% |

The separate copy_clean capture contains 43,019 validated instructions
and 16,384 eight-byte DDR accesses covering the full 65,536-byte source and
destination once each. Its sealed count matches retirements. The saved ELF
matches the stream identity and the recorded loaded-program comparison.
The window excludes counter-array readout. The isolated source archive was
based on `cf4736435` and had no Git metadata, so the trace header records
`rtl_commit=unknown`.
`validation.json` retains this check, both fresh fast suites, directed duty and
mixed-group parser checks, procedure fixtures and pre-commit.

The original native UART logs recorded handler-body cycles. The corrected
periodic firmware emits `CAPTURE_DUTY` with a deadline-to-resume bound.
With `--check-gates`, exit 4 means duty is unmeasured, exit 3 requests more
retained runs, and exit 1 means a measured gate failed. The
[corrected periodic series](../x3_copy_pair/README.md#periodic-duty-repair-and-qualification)
passed with exit 0 and replaces the original periodic inputs for calibration.

## Outstanding executions

The matrix is incomplete (`measurements.json.complete=false`). Persistent
units retain logs, return codes, executables and source identities for these
exact cases. All have a completed, gate-checked L80 representative.

| Case | Windows | Completed representative | Check still required |
| --- | ---: | --- | --- |
| `copy_pair_main_chases_L160` | 3 | `copy_pair_main_chases_L80` | All three copy chase windows are captured and gate-checked at L80, and the separate DRAM chase groups at all three settings. This extension checks the copy executable at another service setting; its model ratios and any fit using them remain unaccepted. |
| `copy_pair_main_chases_L38` | 3 | `copy_pair_main_chases_L80` | All three copy chase windows are captured and gate-checked at L80, and the separate DRAM chase groups at all three settings. This extension checks the copy executable at another service setting; its model ratios and any fit using them remain unaccepted. |
| `copy_pair_main_dma_cont_L160` | 6 | `copy_pair_main_dma_cont_L80` | All six continuous-DMA windows are captured and gate-checked at L80, including full-window overlap. This extension checks overlap and service sensitivity at another latency; no L80 result substitutes for its own overlap gate or model ratios. |
| `copy_pair_main_dma_cont_L38` | 6 | `copy_pair_main_dma_cont_L80` | All six continuous-DMA windows are captured and gate-checked at L80, including full-window overlap. This extension checks overlap and service sensitivity at another latency; no L80 result substitutes for its own overlap gate or model ratios. |
| `copy_pair_main_pairs_L160` | 6 | `copy_pair_main_pairs_L80` | Clean/dirty copy, write and read pairs are captured and gate-checked at L80, with identical loaded programs. This extension checks service sensitivity; its cycle/counter ratios and any fit using them remain unaccepted. |
| `copy_pair_main_pairs_L38` | 6 | `copy_pair_main_pairs_L80` | Clean/dirty copy, write and read pairs are captured and gate-checked at L80, with identical loaded programs. This extension checks service sensitivity; its cycle/counter ratios and any fit using them remain unaccepted. |
| `copy_pair_main_steady_L160` | 8 | `copy_pair_main_steady_L80` | All eight steady and offset windows are captured and gate-checked at L80, including drain boundaries and retained cache state. This extension checks service sensitivity of the long streams; its model ratios and any fit using them remain unaccepted. |
| `copy_pair_main_steady_L38` | 8 | `copy_pair_main_steady_L80` | All eight steady and offset windows are captured and gate-checked at L80, including drain boundaries and retained cache state. This extension checks service sensitivity of the long streams; its model ratios and any fit using them remain unaccepted. |
| `copy_pair_main_strides_L160` | 2 | `copy_pair_main_strides_L80` | Both stride windows are captured and gate-checked at L80 with observed boundaries and complete counters. This extension checks prefetch sensitivity at another service setting; its model ratios and any fit using them remain unaccepted. |
| `copy_pair_main_strides_L38` | 2 | `copy_pair_main_strides_L80` | Both stride windows are captured and gate-checked at L80 with observed boundaries and complete counters. This extension checks prefetch sensitivity at another service setting; its model ratios and any fit using them remain unaccepted. |

These extensions can run alongside independent native acquisition, which saves
observations without fitting or validating a model. L80 representatives cover
each executable and working set, while the three periodic service settings
qualify the interrupt budget now. Remaining cases measure sensitivity to DDR
service, and their own ratios, overlap checks and fits remain blocked until
they complete. Native observations do not substitute for missing simulations.
No failed simulation or measured gate is deferred. U08 remains open until its
model mechanisms and residuals meet the separate plan acceptance conditions.
