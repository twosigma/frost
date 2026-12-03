# Memory capture validation

The capture applications are opt-in. Each named RTL group uses shift 3,
16 KiB L1, 256 KiB L2, 256 MiB DDR and one execution. The service sweep is
38, 80 and 160 cycles with jitter and reordering disabled. A complete sweep
contains 30 executions and 114 measured windows. No existing calibration
parameter changes as a result of this capture.

Revision 2 supersedes every earlier execution: source-2 DMA qualification,
row changes in every bank group, explicit draining before windows, and the
preceding cache snapshot bank change the observations. Only framing=2 logs
with matching source identities enter the revised matrix. Half streams have
a drained boundary with retained cache contents. Legacy pc[0..105] include
setup; instret, HPM and cache counters exclude profiling-array readout.

Simulation collection: 0/30 executions, 0/114 windows.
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
