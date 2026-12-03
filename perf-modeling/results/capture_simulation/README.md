# Memory capture validation

The capture applications are opt-in. Each named RTL group uses shift 3,
16 KiB L1, 256 KiB L2, 256 MiB DDR and one execution. The service sweep is
38, 80 and 160 cycles with jitter and reordering disabled. A complete sweep
contains 30 executions and 114 measured windows. No existing calibration
parameter changes as a result of this capture.

Simulation collection: 11/30 executions, 32/114 windows.
Revision 2 supersedes every earlier execution: source-2 DMA qualification,
row changes in every bank group, explicit draining before windows, and the
preceding cache snapshot bank change the observations. Only framing=2 logs
with matching source identities enter the revised matrix. Half streams have
a drained boundary with retained cache contents. Legacy pc[0..105] include
setup; instret, HPM and cache counters exclude profiling-array readout.

The requested matrix is incomplete. Persistent jobs retain raw logs, loaded
executables, disassemblies and source snapshots per group and service setting.
Only executions with a final success marker, the exact ordered kernel set,
all 141 counters, complete refresh samples, observed quiescence and matching
instruction windows are eligible for collection. DMA overlap and interrupt
duty are additional analysis gates; functional success alone is insufficient.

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

The completed L80 periodic capture passes functional checks but does not
establish the duty gate: its whole-handler bounds range from 0.61% to 0.93%,
above the 0.5% limit. No starts were refused. Keep those observations and their
failed analysis gates in the data; they do not authorize periodic calibration.
