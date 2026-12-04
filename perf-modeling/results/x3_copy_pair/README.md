# Memory-service capture constraints

Archived R4 status: **BLOCKED for pipeline recalibration**. The independent
acquisition passes its gates. The R4 model failed the full-line-write traffic
gate, had no coherent DMA schedule/pause implementation, and could not produce
the measured refresh tail with its constant-latency endpoint. The optional
[R5 candidate](../memory_service_r5/README.md) corrects full-line traffic and
adds DMA and service hypotheses; these R4 evidence files remain unchanged.
Historical RTL and
regression failures remain visible in the [residual audit](../../docs/memory_residuals.md).
No default configuration is changed and no per-kernel correction is applied.

## Inputs and provenance

- `manifest.json`: hardware and program revisions, source hashes, generated
  DDR configuration, executable/assembly/capture/ECC identities, and accepted
  versus excluded window counts. CPU units use the recorded period. All
  comparisons use cycles, without substituting another platform's clock.
- `measurements.jsonl`: 190 accepted windows, every raw PAIR line and counter,
  and the complete-handler duty observations. Five executions cover each
  of 38 application/kernel groups. The original 30 periodic windows remain
  explicitly excluded by identity; only their corrected replacements enter
  this file. Input qualification status and the exclusion reason are retained.
- `refresh_samples.json`: five complete histograms and ordered sample prefixes.
- `service_calibration.json`: counter-derived endpoint estimates, per-kernel
  medians/ranges, all pair and DMA ratios, row/bank contrasts, refresh tails,
  and a drained model transaction-count witness at three service latencies.
- `model_validation.json`: rerun of all ten historical RTL comparisons.
- `historical_service_bound.json`: rerun of the conditional historical
  regression bound with the merged source identities.
- `checks.json`: commands, source/output identities, software checks and
  unchanged historical residuals. Numerical acceptance and software checks
  have separate results.

The hardware revision is `816a109e98801dbb7272e49db90393d74bf5ffe4`. The corrected
periodic program is `1e9dcafc03f551b114af126bd32395842e745cd4`. The accepted
nonperiodic observations come from the first acquisition, not the superseded
periodic observations in the same input file. All 15 per-execution ECC reports
are clean. File hashes retain provenance without importing generated IP source.

## Calibration boundary

Matched-source serial simulation controls measure fill-slot residence as
`DDR_MODEL_LATENCY + 12`, apart from zero/one occupied-slot boundary edge.
The write control measures sent-slot residence as `DDR_MODEL_LATENCY + 5`.
Counter 120 is fill occupancy; counter 134 is sent writeback occupancy;
counter 117 counts accepted writes. Neither occupancy is silently treated
as the controller's latency parameter.

The clean random chase gives a read parameter **41.00984**, and the
read-dirty write responses give **28.97302**. Rounded behavioral RTL inputs
would be 41 and 29. The calibration uses no application throughput target.
These are constraints for a correctly staged model, not a ready-to-load
`model_config.json`. The historical model's transport allowances and the new
main protocols must be reconciled before adopting an execution profile.

The L38/L80 interpolation in the report is explicitly a control calculation.
It is not a new simulation, a pipeline prediction, or validation of distinct
read/write parameters. Original controls share the two latencies.

## Reproduction

From the repository root, run inside the repository image:

```sh
python3 perf-modeling/tools/memory_service_calibration.py \
  --store-witness --out /tmp/service_calibration.json
python3 perf-modeling/tools/lookahead_validation.py \
  --out /tmp/model_validation.json
python3 perf-modeling/tools/board_calibration.py \
  --data-set perf-modeling/results/vcu118_sync10i --out /tmp/calibration.json
python3 perf-modeling/tools/residual_study.py \
  --data-set perf-modeling/results/vcu118_sync10i --out /tmp/residual_study.json
python3 perf-modeling/tools/schedule_bound.py \
  perf-modeling/results/l1d_lookahead_r3/schedule_L80_stream.json \
  perf-modeling/results/l1d_lookahead_r3/schedule_L160_copy.json \
  --out /tmp/historical_service_bound.json
python3 -m pytest tests/test_perf_memory_service.py
```

The historical RTL validation intentionally exits 1 while three comparisons
exceed 5%. Successful service analysis writes constraints; its exit zero does
not mean pipeline acceptance. The measured full-line write has at most one
read across 8,192 lines, whereas the R4 model acquired about one memory
line per written line. This violates the 0.02-read-per-line absolute gate
regardless of a scalar service adjustment. R5 adds the required full-line
path, but complete coherent DMA and refresh/bank scheduling still need
validation before claims of closing U04 or U07.
