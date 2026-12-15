# Full-line stores and constrained memory service

**BLOCKED; no recalibrated default is adopted.** The optional full-line path
matches the accepted cold-write count, one read per 8,192 lines. The candidate
also adds coherent DMA with the measured probe/pause rules and an explicit
memory-service hypothesis. End-to-end gates remain separate from mechanism
tests. See [every comparison](acceptance.md) and the
[current residual audit](../../docs/memory_residuals.md).

## Evidence

- `rtl_probe.patch` / `rtl_probe.json`: L1D masks, gather/pair waits, sibling
  exclusions, twin installation and home GetMZero allocation in `816a109e9`.
  All eleven `coherence_full_line_pressure` tests pass. Counts span their
  independent resets, not one performance window.
- `dma_probe.patch` / `dma_probe.json`: the full-line instrumentation plus
  resident DMA decision, probe, reply, update and grant observations. All
  eleven tests pass; 328 read and 15 write decisions have 343 probe handshakes.
  Slower dirty-sector observations are retained, although the capture adapter
  explicitly supports only buffers disjoint from CPU buffers.
- `fit_trials.json` retains the exploratory eight-trial search and its source identities.
  `endpoint_fit.json` selects its smallest worst endpoint error, without using
  application cycles. The final captures re-evaluate those means with the
  final source; neither selected mean is rounded into a passing result.
  The retained selection input keeps the exploratory configuration for provenance;
  the replay reads its `fit.parameters` and `configuration.l2_data_cycles`.
  `captures.json` records the actual selected configuration used for every holdout.
- `fit_seed.json`: independently constrained R/W seed observations and the
  four-point matched-RTL home-hit sensitivity. The chosen ten-cycle data
  component gives 63,570 versus 64,627 cycles (-1.64%) for the L80 L2 chase.
- `captures.json`: candidate configuration, source and measurement identities,
  endpoint-fit history, executed/drained preparation, and all 36 distinct
  scalar capture bodies. The accepted acquisition contains 38 groups because
  the two random DRAM chases also appear in the other application; those
  duplicate bodies are not independent additional model executions.
  `captures_streams.json`, `captures_dma.json` and `captures_remaining.json`
  retain the completed batches. Their merged source, configuration and input
  identities agree; `execution_batches` records their content hashes.
- `acceptance.json` / `acceptance.md`: endpoint means, every traffic/cycle
  failure, copy pairs, continuous/periodic DMA ratios, row/bank contrasts,
  sampled-tail limitation, historical RTL matrix and all published ceilings.
- `model_validation.json`: the ten historical `699b7068` controls, with their
  deliberately fixed DDR settings and full-line stores disabled.
- `traffic_witness.json`: the final drained native-size write witness, with
  exactly one read and no remaining store, fill or ownership records.
- `instruction_order.json`: captured assembly identity/order and the scalar
  operation counts, showing why these bodies are not instruction replay.
- `bram_calibration.json`: binary-bound replay remains 190,556 cycles and
  satisfies its unchanged 10% IPC tolerance.
- `checks.json`: commands, result codes, log/source identities and disposition.

The accepted input set is [the R4 archive](../x3_copy_pair/README.md). All 190
qualified windows and their five-run gates remain unchanged. Read and write
endpoint targets are 41.00984 and 28.97302 cycles, derived from occupied-slot
counters and matched RTL boundaries. Fixed components fit those means only;
row, bus-direction and refresh settings come from the generated configuration.
Neither application cycles nor DMA effects choose a fit parameter. The fit's
half-cycle mean gate is fixed before evaluation. Failed trials remain visible.
The bounded search is not a proof that no other endpoint parameters could
match the means; independent held-out scheduling and tail gates also fail.

The optional DDR implementation is an open-row, shared-bus abstraction. It
omits complete ACT/column command scheduling and undocumented queue/batch or
refresh-postponement policies. Scalar bodies also omit sampled CSR brackets,
histogram updates and interrupt instructions. The endpoint histogram cannot
validate the native sampled-load histogram. No jitter or kernel multiplier is
introduced to conceal these differences. The model retains its historical
translation and home/controller limitations.

## Reproduction

Use the model checkout at `6e006ad68` and run from its root using the
repository image. The board tools in that checkout use the opt-in
stream, recall, and coherent home settings for these comparisons. Save
outputs under the checkout so subsequent invocations can read them. Exit
zero means the reports were written. Read `acceptance.json` for the
gate results.

```sh
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/full-line-service.XXXXXX)
./scripts/frost.py run python3 perf-modeling/tools/memory_service_replay.py \
  --fit --parameters perf-modeling/results/memory_service_r5/fit_seed.json \
  --out "$results_dir/service-captures.json"
./scripts/frost.py run python3 perf-modeling/tools/lookahead_validation.py \
  --out "$results_dir/lookahead-validation.json"
./scripts/frost.py run python3 perf-modeling/tools/board_calibration.py \
  --data-set perf-modeling/results/vcu118_sync10i --out "$results_dir/calibration.json"
./scripts/frost.py run python3 perf-modeling/tools/residual_study.py \
  --data-set perf-modeling/results/vcu118_sync10i --out "$results_dir/residual-study.json"
./scripts/frost.py run python3 perf-modeling/tools/memory_service_report.py \
  --captures "$results_dir/service-captures.json" --rtl "$results_dir/lookahead-validation.json" \
  --study "$results_dir/residual-study.json" --out "$results_dir/acceptance.json" \
  --markdown "$results_dir/acceptance.md"
./scripts/frost.py run python3 -m pytest \
  tests/test_perf_full_line.py tests/test_perf_service_replay.py
./scripts/frost.py run python3 perf-modeling/tools/memory_service_calibration.py \
  --store-witness --full-line-stores --shift 0 --latencies 41 \
  --out "$results_dir/full-line-traffic.json"
```

The final model suite passes all 346 tests and the trace suite passes both tests.
The full fast suite initially reports 5,235 passes and two stale source-identity
failures. After the binary replay and numerical studies were rerun and their
identities refreshed, both failing tests passed in the complete model-suite
rerun. The initial full-suite exit remains recorded as 1; no failure or
tolerance is erased from the check record.

The historical validation exits 1 because three comparisons exceed 5%.
To replay retained service parameters without fitting again, replace `--fit`
and the seed path with `--parameters` pointing to `captures.json`.

To reproduce either probe, use a separate detached worktree at
`816a109e98801dbb7272e49db90393d74bf5ffe4`, apply the corresponding patch with
`git apply --unidiff-zero`, then run
`./scripts/frost.py cocotb coherence_full_line_pressure` there. Apply each patch
independently to the uninstrumented source; the DMA patch already includes the
full-line probe. The wrapper cleans `tests/` before simulation. The JSON
records retain source, image and log identities, test outcomes and stage
counts. The source tree used for model changes contains no probe RTL edits.

The two fast-suite commands are:

```sh
./scripts/frost.py run python3 -m pytest tests \
  -m "not cocotb and not synthesis and not formal and not slow" -q -p no:cacheprovider
./scripts/frost.py run python3 -m pytest perf-modeling/tests -q -p no:cacheprovider
./scripts/frost.py run pre-commit run --all-files
```
