# Copy attribution and independent experiments

**BLOCKED. No new default and no all-pass landing claim.**
[gap_audit.md](gap_audit.md) gives every historical comparison and published
budget, and separates observed discrepancies from conditional model effects.
[acceptance.md](acceptance.md) retains all native failures with their values
and causes. The [current residual audit](../../docs/memory_residuals.md)
reports U04, U07 and U08 before and after.

## Inputs and scope

- `copy_pair_instructions.jsonl.gz` is the unchanged retired instruction
  stream already identified by the
  [capture manifest](../capture_simulation/manifest.json)'s
  `instruction_capture` entry. Its SHA-256 is
  `edb8c56fc7a98153cbc3f363365dfb1903f869ec8211ad99ff1f8e9ea80227c6`.
  The source inventory is rooted at `cf4736435`; the recorded trace header's
  unknown revision is preserved, not silently replaced with another commit.
  The header retains `memory_tier=bram`. This replay uses BRAM for instruction
  fetch and routes the observed source/destination operand addresses
  (`0x82200000` / `0x82600000`) through the cached DDR hierarchy.
- `copy_pair.jsonl.gz` contains the companion aggregate events, compressed
  without modification. The uncompressed digest is
  `e6d7438e291d8f99a75026dba722836263436577f97bfb8fea17c89b0cd61e7b`,
  also in that manifest. The replay checks this digest, cycle bracket,
  retirement total, request/reply counts and read-only traffic against
  `instruction_reference.json` before running.
- The reference is an isolated 64 KiB copy: 88,207 cycles, 43,019 retired
  instructions, 1,554 DDR reads and one local instruction request. It is
  separate from the grouped copy-clean measurement. No grouped-window
  cycle count or traffic counter is substituted.
- `instruction_attribution.json` records eight conditional experiments,
  their input and source identities, configuration, retirement/drained
  counters and pipeline/frontend statistics. Four instruction
  representations run with and without full-line allocation. All use the
  existing executed/drained preparation, the same cache geometry, home
  setting and constant DDR input of 80. The ten-cycle home data setting
  comes from the separate R5 L2-chase control; no copy result chooses it.
  Empty initial CPU queues/L0 and resident code are explicit approximations;
  this is not a reconstruction of the entire captured initial state.
  The read observer restores the physical base removed by the SoC's DDR
  decoder and separates source from destination traffic. Its per-region sum
  must equal the endpoint read counter. Adding it leaves every cycle,
  retirement/drain counter and pipeline result unchanged in all eight cases.
- `model_validation.json`, `residual_study.json` and `calibration.json`
  are fresh executions of the repository's three historical comparison
  scripts. Their numerical predictions match R5, including all failures.
- `acceptance.json` is a fresh application of the existing gates to the
  R6 historical runs and retained R5 native predictions. Native replay is
  not repeated: all source and measurement hashes are checked unchanged.
  The 38 groups reuse 36 distinct scalar executions, as documented in R5.
- `gap_audit.json` adds the cycles-per-line ledger, conditional instruction
  interaction, model controls and explicit non-attributions. Its generator
  verifies source identities and the independent DDR profile's identity
  against the retained candidate. A zero exit means report generation,
  not numerical acceptance.
- `rule_scope.json` records source digests and protocol/port token counts
  at `699b7068` and `816a109e9`. Zero occurrences in the historical protocol
  and L1D establish that GetMZero and PREFETCH_PORT cannot explain that
  target's residual. Counts are not dynamic execution measurements.
- `checks.json` records validation commands and outcomes. Software test
  results are kept separate from the failed accuracy gates.

## Independent options

`configs/l1d_full_line_experiment.json` selects only the full-line option;
`configs/ddr4_service_experiment.json` selects only the retained experimental
DDR fields. Paths are relative to `perf-modeling/`. Both load constructor
defaults for other settings. They do not constitute accepted calibrated
profiles, and the DDR option by itself does not reproduce the full native
candidate's cache/home/workload setup. Default constructors and the
historical calibration profile remain unchanged.

The protocol tests load the public option and exercise incomplete and
conflicting acquisitions. A separate native-size witness verifies the
1/8,192 read count against the accepted observations. The service test loads
both options independently
and executes a request through the selected endpoint.

## Reproduction

Run from the repository root in its image. Historical comparison failure
is expected and must not be treated as a successful accuracy check.

```sh
./scripts/frost.py run python3 perf-modeling/tools/copy_instruction_attribution.py \
  --instructions perf-modeling/results/memory_service_r6/copy_pair_instructions.jsonl.gz \
  --events perf-modeling/results/memory_service_r6/copy_pair.jsonl.gz \
  --reference perf-modeling/results/memory_service_r6/instruction_reference.json \
  --out /tmp/instruction-attribution.json
./scripts/frost.py run python3 perf-modeling/tools/lookahead_validation.py \
  --out /tmp/model-validation.json
./scripts/frost.py run python3 perf-modeling/tools/residual_study.py \
  --data-set perf-modeling/results/vcu118_sync10i --out /tmp/residual-study.json
./scripts/frost.py run python3 perf-modeling/tools/board_calibration.py \
  --data-set perf-modeling/results/vcu118_sync10i --out /tmp/calibration.json
./scripts/frost.py run python3 perf-modeling/tools/u08_gap_audit.py \
  --study /tmp/residual-study.json --rtl /tmp/model-validation.json \
  --instructions /tmp/instruction-attribution.json \
  --out /tmp/gap-audit.json --markdown /tmp/gap-audit.md
./scripts/frost.py run python3 perf-modeling/tools/memory_service_report.py \
  --captures perf-modeling/results/memory_service_r5/captures.json \
  --rtl /tmp/model-validation.json --study /tmp/residual-study.json \
  --out /tmp/acceptance.json --markdown /tmp/acceptance.md
./scripts/frost.py run python3 -m pytest tests/test_perf_full_line.py \
  tests/test_perf_service_replay.py -q
FROST_VEC_PERF_BASE=6e006ad685f7c5ce3c2f6a03b0a5ccf77d03a189 ./scripts/frost.py check
```

The standalone attribution tool deliberately uses the existing instruction,
scalar-execution and frontend implementations. Its model-counterfactual
differences must not be transferred numerically to the older Linux target.
No model multiplier, endpoint refit or tolerance change is introduced.

The full root fast suite reports 5,238 passes and one vector-history failure:
its implicit `origin/main` base now contains unmerged vector baseline
additions. R6 changes none of the vector baseline, exception or checker files.
The explicit predecessor above uses CI's push-predecessor semantics; all
37 vector-history tests pass with it. The full-suite failure and this focused
resolution are both retained in `checks.json`; no clean full-suite rerun is
claimed. The separate trace suite and all 347 model/trace tests pass.
