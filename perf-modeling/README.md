# FROST Performance Modeling & Architectural Exploration

This directory provides a **fast, cycle-approximate architectural performance model of the FROST platform** (`platform_top` = `cpu_top` + `soc_top`).

---

## 1. Objectives & Executive Summary

1. **Simulation Speedup**:
   - The archived Tomasulo and DDR MLP Verilator runs recorded about 1,587 and
     1,732 simulated cycles per second, respectively.
   - The synthetic CoreMark fixture records host throughput for its workload.
     Instruction replay requires separate instruction records with dependencies.
   - This speed enables broad design space sweeps and bottleneck sensitivity analyses that would be computationally prohibitive in cycle-accurate RTL.

2. **RTL Cycle Correlation**:
   - CoreMark has an aggregate IPC comparison against RTL. The Tomasulo microarchitectural suite and DDR MLP stress test have validated event captures without model IPC comparisons.
   - The archived CoreMark model's synthetic IPC is **+4.22%** relative to
     the RTL timed region. The two runs execute different work. The
     binary-bound BRAM comparison in section 12 compares equal work.
   - A VCU118 board data set (`results/vcu118_sync10i/`) compares the memory path with sequential, strided, store and chase benchmarks measured on an FPGA build under Linux (section 13).
   - Represents the Load Queue direct-mapped L0 data cache, early load wakeup (`EARLY_LOAD_WAKEUP = 1`), and the single-channel 512-bit AXI memory system. Binary-bound BRAM replay uses the production 512-entry L0 and measured three-cycle dependent hit path; the synthetic sweep defaults retain their earlier abstractions.

3. **Modular SoC / Core Boundary**:
   - Reflects the structural hierarchy of `platform_top.sv`:
     - `FrostPipeline` models two-wide out-of-order execution. It uses
       `CpuTopMemoryHierarchy` for L0, L1I, coherent L1D, and L2 service.
     - `SocTopModel`, the default `SocTopPort` implementation, decodes BRAM,
       MMIO, and DDR addresses and supplies a swappable DDR controller. The
       default `SingleChannelDdrController` follows `axi_behavioral_memory.sv`.
   - Connected via an explicit 6-bit-ID, 512-bit (64B) AXI4 interface (`SocTopPort`), enabling independent exploration of alternative memory controllers, interconnects, or multi-core fabrics without modifying the CPU core model.
   - The RTL's CPU caches use the coherent hierarchy: an MSI L1D with buffered
     stores and probes, connected to the shared L2 coherence home.
     `L2_NUM_MSHR` sets its fill count, eight on X3, and `L2_PREFETCH` enables
     data and instruction stream prefetching into the home.
     The model's L1D follows the coherent L1D's controller, independent
     load hit path, request endpoints, stream look-ahead and store records,
     and its prefetcher
     follows the home's data prefetch agent (section 8). The L2 uses the
     coherent home's reversible tag-folded set-index hash while keeping a
     generic line-cache miss/waiter abstraction by default (`l2_coherent_home=false`),
     and the L1I is a direct-indexed line cache, so DDR forecasts need
     calibration against the coherent path.

4. **Optional RTL Observations**:
   - The model runs independently of RTL. Memory captures add seven observations
     under `PERF_COUNTERS`; default elaborations preserve the existing behavior.

---

## 2. Directory Structure

```
perf-modeling/
├── frost_perf_model.py          # Unified architectural model (CLI: run, memory-run, replay, explore, sweep, audit, selftest, report)
├── phys_addr_contract.py        # RTL physical-address width, Svpbmt alias, and DMA aperture contract model
├── memory_workloads.py          # Address and dependency generators for the DDR benchmark kernels
├── board_workloads.py           # Loop bodies of the board memory benchmarks behind a board data set
├── capture_workloads.py         # Paired streams, dependent chases and row/bank access patterns
├── memory_service.py            # Opt-in DDR4 open-row/refresh service (Ddr4Service) and coherent DMA replay (CoherentDma)
├── vector_memory.py             # Vector line client, coherent home and stream prefetch timing
├── README.md                    # This document
├── configs/
│   ├── vcu118_l2_4mib.json      # VCU118 4 MiB L2 capacity override
│   ├── l1d_full_line_experiment.json   # Opt-in full-line GetMZero/GrantMZero protocol
│   ├── ddr4_service_experiment.json    # Opt-in DDR4 service controller profile
│   └── vcu118_sync10i_measured_ddr.json # Opt-in measurement-derived DDR profile (rd=115, wr=81)
├── docs/
│   ├── rtl_correlation_guide.md # Comprehensive guide for RTL correlation and trace capture
│   └── memory_residuals.md     # Memory residuals, probe evidence, U08/U04/U07 analysis and budget gates
├── calibration/
│   ├── trace_schema.json        # Field reference for aggregate trace events
│   ├── trace_contract.py        # Python validator enforcing the trace contract
│   └── ci_baseline.json         # Stored CoreMark figures and tolerance of the CI calibration check
├── tools/
│   ├── run_calibration.py       # Calibration tool: validates traces, compares metrics, generates calibration.json
│   ├── refresh_baseline.py      # Recaptures CoreMark and rewrites the figures in ci_baseline.json
│   ├── board_calibration.py     # Runs a board data set's benchmarks and records the model's residuals
│   ├── capture_home_lookup.py   # Captures shared lookup service from a selected RTL revision
│   ├── capture_vector_memory.py # Captures the vector stream and dependent load in RTL
│   ├── memory_service_calibration.py # Derives endpoint constraints from qualified captures
│   ├── memory_service_replay.py # Replays capture kernels with optional Ddr4Service / CoherentDma
│   ├── memory_service_report.py # Aggregates native capture, pair, RTL and budget checks
│   ├── measured_ddr_evaluation.py # Evaluates configs/vcu118_sync10i_measured_ddr.json across budgets and RTL
│   ├── u08_gap_audit.py         # Audits U08 cycle gap and cross-target attribution limits
│   ├── copy_instruction_attribution.py # Measures instruction-representation sensitivity on captured copy
│   ├── residual_study.py        # Compares sourced constraints and diagnostic controls without fitting
│   ├── lookahead_validation.py  # Compares all ten historical copy/read/write/chase windows
│   ├── summarize_l1d_lookahead.py # Checks stream hint observations
│   ├── summarize_recall.py      # Checks recall ownership, local turns and home admission
│   ├── summarize_schedule.py    # Checks home/L1D schedule spans and forward-before-update rules
│   ├── schedule_bound.py        # Computes ROB-aware lower bounds for dependent chase loops
│   ├── sweep_read_credits.py    # Sweeps read credits, channel rates and vector group sizes
│   └── sweep_memory.py          # Sweeps cache resources and physical-channel service with explicit configurations
├── rtl/
│   ├── frost_perf_probe.sv      # Simulation-only Verilog event monitor mapping RTL handshakes to JSONL
│   └── vector_memory_probe.sv   # Vector line client and home monitor for native simulation
├── tests/
│   └── test_trace_contract.py   # Trace contract validation tests
├── traces/                      # Curated benchmark execution traces (head slices for rapid regression tests)
│   ├── coremark_head5k.jsonl
│   ├── tomasulo_perf_head5k.jsonl
│   └── ddr_mlp_head5k.jsonl
└── results/                     # Calibration evidence packages, reports, and sweep outputs
    ├── multi_benchmark_correlation_report.md # Correlation and wall-time findings across 3 benchmarks
    ├── FROST_perf_model_report.md            # Architectural configuration study and sweep report
    ├── coremark_optimization_report.md       # Modeled cycle savings and bottlenecks
    ├── coremark_exploration.json             # CoreMark design-variant exploration behind the optimization report
    ├── frost_perf_selftest.json              # Model self-test verification artifact (14/14 checks pass)
    ├── frost_perf_rtl_alignment.json         # Static RTL alignment audit artifact
    ├── frost_perf_sweep.json                 # Baseline configuration parameter sweep
    ├── read_credits/                         # Read-window bandwidth and saturation estimates
    ├── coremark/
    │   └── model_coremark_output.json        # Synthetic CoreMark regression fixture
    ├── l1d_lookahead/                        # First hint audit, workload and reference windows
    ├── l1d_lookahead_r2/                     # Recall/admission probes and full residual comparison
    ├── l1d_lookahead_r3/                     # Home/L1D scheduling spans (schedule_L160_copy.json)
    ├── memory_service_r5/                    # Full-line/DMA probes and service-model candidate checks
    ├── memory_service_r6/                    # Instruction-replay copy attribution and R6 gap audit
    ├── measured_ddr_profile/                 # Measurement-derived opt-in DDR profile evaluation
    ├── x3_copy_pair/                        # Qualified memory-service, DMA and capture audit observations
    ├── tomasulo_perf/                        # Tomasulo microarchitectural benchmark suite results
    │   ├── manifest.json
    │   ├── tomasulo_perf_timed.jsonl         # 21 MB cycle-accurate JSONL execution trace
    │   ├── pipeline_counters.json
    │   └── calibration.json
    ├── ddr_mlp_test/                         # DDR memory-level parallelism stress test results
    │   ├── manifest.json
    │   ├── ddr_mlp_timed.jsonl               # 3.7 MB cycle-accurate JSONL execution trace
    │   ├── pipeline_counters.json
    │   └── calibration.json
    └── vcu118_sync10i/                       # VCU118 FPGA board memory benchmarks under Linux
        ├── manifest.json                     # Board, build, clocks, programs and raw result files
        ├── measurements.json                 # Measured figures with their raw result lines
        ├── model_config.json                 # The platform's model configuration (--config-file form)
        ├── main_reference.json               # Upstream before results, configuration and source identities
        ├── home_lookup.json                  # Historical RTL lookup intervals and explicit parameters
        ├── residual_study.json               # Ten experiments across every measurement, with counters
        └── calibration.json                  # Model figures and residuals from tools/board_calibration.py
```

---

## 3. Correlation Evidence & Performance Telemetry

### Multi-Benchmark Verification Summary

These archived Verilator captures precede the hit-path extension. The RTL
CoreMark run passed CRC validation. Its aggregate comparison gives a
**+4.22%** difference in synthetic model IPC relative to the RTL timed
region for unequal work, calculated as `100 × (model IPC / RTL IPC − 1)`.
The other two captures validate event records.

| Benchmark | Workload Characteristic | Timed RTL Cycles | Retired Uops | RTL IPC | Status |
|---|---|---:|---:|---:|:---:|
| **tomasulo_perf** | 14 directed microarchitecture benchmarks | 487,313 | 175,025 | **0.3592** | PASS (14/14 sub-benchmarks) |
| **ddr_mlp_test** | Memory-level parallelism & AXI queueing | 94,010 | 30,427 | **0.3237** | PASS |

### Recorded host throughput

The host times below come from the archived RTL counters. Run time depends
on the host and the work simulated.

| Benchmark / Model | Simulated cycles | Wall time | Simulated cycles/s | Retired ops/s |
|---|---:|---:|---:|---:|
| **tomasulo_perf (Verilator RTL)** | 487,313 | 306.881 s | 1,587 | 570 |
| **ddr_mlp_test (Verilator RTL)** | 94,010 | 54.252 s | 1,732 | 561 |

---

## 4. How to Extract Traces from Verilator RTL

Trace extraction is integrated into the FROST test infrastructure (`verif/cocotb_tests/calibration_trace.py`, called from the real-program bench in `verif/cocotb_tests/test_real_program.py`). Aggregate event output is limited to the timed region. The observers read signals without driving the RTL.

`FROST_INSTRUCTION_TRACE_PATH` additionally captures a separate compressed
instruction stream tied to the loaded binary. Its observer follows register
writes before the window to resolve data addresses. The
[instruction evidence contract](docs/instruction_capture.md) describes the
fields, prediction tiers, integrity checks, and CI capture policy.

### Step 1: Execute Simulation with Trace Capture

Use the repository image for the BRAM CoreMark capture. Run both steps from
the repository root in the same shell.

```bash
mkdir -p tests/calibration
capture_dir=$(mktemp -d tests/calibration/coremark.XXXXXX)
rtl_commit=$(git rev-parse HEAD)
FROST_COCOTB_MEM_CONFIG=bram \
FROST_CALIBRATION_TEST=coremark \
FROST_CALIBRATION_TRACE_PATH="$capture_dir/events.jsonl" \
FROST_CALIBRATION_COUNTERS_PATH="$capture_dir/counters.json" \
FROST_CALIBRATION_MANIFEST_PATH="$capture_dir/manifest.json" \
FROST_INSTRUCTION_TRACE_PATH="$capture_dir/instructions.jsonl.gz" \
FROST_GIT_COMMIT="$rtl_commit" \
./scripts/frost.py cocotb coremark
```

CoreMark's window starts one cycle after the return from `start_time`
retires and includes the entire cycle in which the first instruction of
`stop_time` retires. The capture finds both PCs in the program's `sw.S`.
`FROST_CALIBRATION_START_PC` and `FROST_CALIBRATION_STOP_PC` override them.
Other programs default to the whole run. Without `FROST_GIT_COMMIT`, the
recorder tries Git and writes `unknown` if HEAD cannot be resolved. Relative
capture paths start at the repository root.

### Step 2: Validate the Trace and Run Correlation

Run the CI comparison with the files produced by the capture. The manifest
retains the validated UART report and the event trace's SHA-256 digest.

```bash
./scripts/frost.py run python3 perf-modeling/tools/run_calibration.py \
    --trace "$capture_dir/events.jsonl" \
    --counters "$capture_dir/counters.json" \
    --manifest "$capture_dir/manifest.json" \
    --instructions "$capture_dir/instructions.jsonl.gz" \
    --baseline perf-modeling/calibration/ci_baseline.json \
    --rtl-commit "$rtl_commit" --out "$capture_dir/calibration.json"
```

Use the commit recorded in the event header if checking a different capture.
For an aggregate-only comparison, `--model-run` records cycle and retirement
deltas. Generic comparisons require a `benchmark` label in the event header
or the capture's manifest. CoreMark requires a manifest with validated UART
output and a matching trace digest. Event validation accepts unlabeled traces
without a model run, baseline or manifest.
The baseline and counter inputs enable the checks described under
[Calibration Check in CI](#calibration-check-in-ci).

---

## 5. Trace Format & Contract Specifications

Traces use line-delimited JSON (`JSONL`). A `meta` header precedes the
dispatch, retirement, and accepted AXI transfers recorded by the bench.
Cycles with none of these events can be absent.

```json
{"cycle": 0, "event": "meta", "source": "frost_perf_probe", "rtl_commit": "411dee2224700a3d9d325a4f2df8bcbe83a9bed5", "clock_domain": "cpu", "memory_configuration": "axi_behavioral_memory"}
{"cycle": 29456, "event": "dispatch", "uops": 2, "source": "rob"}
{"cycle": 29456, "event": "retire", "uops": 2, "source": "rob"}
{"cycle": 29457, "event": "axi_request", "axi_id": 1, "address": 2147483712, "is_write": false, "bytes": 64, "source": "axi"}
{"cycle": 29487, "event": "axi_response", "axi_id": 1, "ok": true, "source": "axi"}
```

### Supported Trace Events

Every record requires `cycle`, `event`, and `source`. The validator also
accepts cache, MSHR, and backpressure records. The bench reports stalls as
counter totals.

| Event | Additional fields | Meaning |
|---|---|---|
| `meta` | `rtl_commit`, `clock_domain`, `memory_configuration` | Trace header |
| `dispatch` | `uops` | ROB allocation, with a second uop for a real slot-2 packet |
| `retire` | `uops` | Number of valid commit slots |
| `cache_request` | `cache`, `address`, `is_write`, `request_id` | Cache access |
| `cache_response` | `cache`, `request_id`, `ok` | Cache completion |
| `mshr_allocate` | `cache`, `slot`, `line_address` | MSHR entry allocation on a cache miss |
| `mshr_release` | `cache`, `slot`, `line_address` | MSHR entry release |
| `axi_request` | `axi_id`, `address`, `is_write`, `bytes` | Accepted AR or AW. `bytes` is the 64-byte bus width |
| `axi_response` | `axi_id`, `ok` | Accepted R or B |
| `backpressure` | `resource`, `reason` | Resource stall |

The actual AXI transfer size depends on the client.

---

## 6. Workflows & Design Space Exploration

### 1. Fast Workload Simulation
Simulate built-in analytical workloads (`coremark`, `redis_kv`, `http_api`, `faas_cold`, `linux_service`, `memory_stress`):
```bash
python3 perf-modeling/frost_perf_model.py run \
    --workload coremark \
    --out perf-modeling/results/coremark/model_coremark_output.json
```

### 2. Trace Replay
Replay instruction records with architectural addresses and backward dependencies against the baseline or an experimental configuration:
```bash
python3 perf-modeling/frost_perf_model.py replay \
    --trace /tmp/instructions.jsonl \
    --config core_expanded_window \
    --out /tmp/replay_output.json
```

### 3. Rapid Design Space Exploration
Compare modeled cycles and stalls across 20+ parameter variants using a workload or replayed trace.
Write the raw Markdown output to a temporary path for local inspection.

```bash
python3 perf-modeling/frost_perf_model.py explore \
    --workload coremark \
    --out perf-modeling/results/coremark_exploration.json \
    --report /tmp/coremark_optimization_report.md
```

### 4. Configuration Parameter Sweep
Run a parameter sweep across multiple workloads and render its raw report locally.
```bash
python3 perf-modeling/frost_perf_model.py sweep \
    --out perf-modeling/results/frost_perf_sweep.json

python3 perf-modeling/frost_perf_model.py report \
    --sweep perf-modeling/results/frost_perf_sweep.json \
    --out /tmp/FROST_perf_model_report.md
```

---

## 7. Maintainer & Reviewer Guide

### Reviewing this Contribution
Maintainers evaluating this contribution can verify the model with four standard checks:

1. **Run Unit Tests**:
   ```bash
   python3 -m unittest discover perf-modeling/tests
   ```
   *Expected output: All tests pass (`OK`).*

2. **Run Model Architectural Self-Tests**:
   ```bash
   python3 perf-modeling/frost_perf_model.py selftest --out /tmp/selftest.json
   ```
   *Expected output: All 14 microarchitectural assertions pass (ID roundtrip, victim reservation, dirty writebacks, DDR slot scaling, SoC address routing, and determinism).*

3. **Run Static RTL Alignment Audit**:
   ```bash
   python3 perf-modeling/frost_perf_model.py audit --out /tmp/audit.json
   ```
   The audit prints a fixed set of RTL references and model assumptions.
   Check current parameter values against the source. For example, the
   historical RTL reference had four L2 fill slots and 30-cycle behavioral
   DDR. The sweep uses eight slots and 80 cycles, and the current RTL
   defaults to eight L2 fill slots. The model's eight SQ entries also differ
   from the RTL's 16.

4. **Check for RTL source changes** against the checkout's base commit.
   Substitute that commit for `BASE_SHA`.
   ```bash
   git diff --exit-code BASE_SHA -- ':(glob)hw/rtl/**/*.sv' ':(glob)hw/rtl/**/*.svh'
   ```
   An empty diff exits with status zero.

CI's Fast Python Tests job runs the unit tests and the self-test through `tests/test_perf_model.py`, which also validates the sample event traces in `traces/`, rejects them as instruction replay, and checks the model output against the self-test, audit, CoreMark run, CoreMark exploration, and sweep results stored in `results/`, apart from wall-clock fields. To run it locally:

```bash
./scripts/frost.py run pytest tests/test_perf_model.py -v
```

A change to the model that moves those results must rewrite them, with the commands in section 6 and these two:

```bash
python3 perf-modeling/frost_perf_model.py selftest --out perf-modeling/results/frost_perf_selftest.json
python3 perf-modeling/frost_perf_model.py audit --out perf-modeling/results/frost_perf_rtl_alignment.json
```

The Fast Python Tests job also runs `tests/test_perf_memory.py`, `tests/test_perf_workloads.py`, and `tests/test_perf_sweep.py` (section 12), and `tests/test_calibration_trace.py`, which tests the real-program bench's calibration capture (`verif/cocotb_tests/calibration_trace.py`) on a stand-in DUT.

### Calibration Check in CI

CI's BRAM CoreMark shard records aggregate events and a separate compressed
instruction stream during its ordinary CoreMark run. `run_calibration.py`
validates the UART success report and reference CRCs in the manifest and
matches its trace digest to the event file. It checks the instruction stream
against the manifest's binary hashes, run, memory tier, and window PCs. It
checks the RTL commit and retirement count across the streams, requires
dispatch, retirement, and AXI events, and checks aggregate totals against
the counters. Replay IPC must be within 10% of measured RTL IPC.
The baseline selects the full 16-entry integer issue window, branch-first
age scheduling, both ALU bypass ports, a 16-entry store queue and a
512-entry L0. Two of the ten measured dependent BRAM load cycles occupy
the local port. The fast test `test_scalar_replay_matches_elaborated_cpu`
elaborates `frost_hart` with normal-memory caching enabled. It checks
resolved queue and station depths, port counts, multiply depths and
selected issue, recovery, fetch and memory switches. It also checks the
standalone CPU's decoded queue default. The [timing guide](docs/frontend_calibration.md)
separates these parameter checks from the replay timing assumptions.
For a validated capture the calibration command prints
current and stored figures and deltas with the IPC verdict. Run the
following command to check a local capture.

```bash
./scripts/frost.py run python3 perf-modeling/tools/run_calibration.py \
    --trace tests/calibration/coremark.jsonl \
    --counters tests/calibration/coremark_counters.json \
    --manifest tests/calibration/coremark_manifest.json \
    --instructions tests/calibration/coremark_instructions.jsonl.gz \
    --baseline perf-modeling/calibration/ci_baseline.json \
    --rtl-commit "$(git rev-parse HEAD)" \
    --out tests/calibration/coremark_calibration.json
```

After an intentional performance change, refresh the stored baseline with one command:

```bash
./scripts/frost.py run python3 perf-modeling/tools/refresh_baseline.py
```

It runs CoreMark in the BRAM tier with the capture on, writing to `tests/calibration/`, applies the same check, and if the check passes, rewrites the RTL's and the model's figures and their delta in `ci_baseline.json`; the tolerance stays. In a git worktree, where git does not work in the container, set `FROST_GIT_COMMIT` to name the commit. If replay IPC differs by more than 10%, the refresh fails and leaves the baseline unchanged. Investigate the input and modeled structures before refreshing; this calibration retains the 10% tolerance.

### Adopting, Extending, and Refining the Model

As the FROST design evolves, maintainers can easily keep the performance model synchronized:

- **Core parameters.** Set `rob_entries`, `mem_rs_entries`, `int_rs_entries`,
  `load_queue_entries`, and `store_queue_entries` in `ModelConfig`.
- **SoC and interconnect.** Set `ddr_bytes`, `local_bram_read_cycles`,
  `local_bram_write_cycles`, and address decode boundaries in the `soc`
  object (`SocConfig`), or supply a custom `SocTopPort`.
- **Modifying Memory Controller / DDR Timing**: Adjust `DdrConfig` (`latency_cycles`, `num_slots`, reorder jitter) or replace `SingleChannelDdrController`.
- **Adding New Workload Traces**: Supply instruction records with kinds, fetch and data addresses, and dependencies to `--trace`. Cocotb captures selected by `FROST_CALIBRATION_TRACE_PATH` contain aggregate calibration events.

## 8. Memory-system configuration

`ModelConfig` supplies the following reference CPU resource defaults.
Board overrides are separate trial configurations. Latencies are model
assumptions expressed in core cycles.

| Resource | Default |
|---|---|
| Dispatch, retirement, CDB width | 2 |
| ROB / integer RS / memory RS entries | 32 / 16 / 8 |
| Load / store queue entries | 8 / 8 |
| Second integer issue window / branch-first age scheduling / second-port ALU bypass | 8 / off / off |
| L0 data entries | 256 dwords |
| L1I / L1D / L2 capacity | 16 KiB / 128 KiB / 2 MiB |
| Cache associativity | 4 ways |
| L1 / L2 line bytes | 32 / 64 |
| L1D request endpoints / L2 miss slots | 8 / 8 |
| L1D stream look-ahead endpoints / window / hints issued | 2 / 8 sectors / off by default (`l1d_lookahead_hints=true` opts in) |
| L1D store records / read slots | 4 / 8 |
| L1D / L2 writeback slots | 2 / 2 |
| L2 waiter seats per miss | 2 |
| L2 prefetch streams / identities / distance | 4 / 3 / 8 lines |
| L1D / L2 internal ID bits | 4 / 5 |
| CPU / DDR AXI ID bits | 6 / 5 |
| AXI outstanding transaction limit | 32 |

`cpu_top` passes eight L2 fills (`L2_NUM_MSHR`), as does the model, and a 512-entry L0 with Normal read caching; the model keeps 256 L0 entries, and a configuration file states the RTL's values, as the board data set does for its fills.

The coherent RTL defaults to four L2 writeback slots and throttles new
prefetches on both fill and writeback occupancy. The model retains two
writeback slots and samples only fill occupancy for its prefetch room hint.

`configs/vcu118_l2_4mib.json` selects the VCU118's 4 MiB L2 through
`--config-file`. It overrides capacity only; the remaining settings retain
the model defaults and do not calibrate the VCU118's memory latency.

The L2 uses the coherent home's reversible tag-folded set-index hash (`hw/rtl/lib/cache/coherence_l2_index.svh`): for `O = log2(line bytes)`, `S = log2(sets)`, and `W = log2(ways)`, set-index bit `i` is `addr[O + i] ^ addr[O + 2*S + W - 1 - i]` (bits at or above `SocConfig.phys_addr_bits` contribute zero, and a single-set L2 uses index `0`). Tags retain every physical bit above `O + S`, and victim writeback and recall addresses recover the physical line address by reapplying the hash to `{tag, hashed_set}`. L1I and L1D tag and data arrays keep direct indexing, while `CoherentL1d` store-ordering home-set comparisons (`l1d_full_line_stores=true`) compare hashed L2 set indices. Under the default 2 MiB L2 configuration, this spreads `ddr_bench_streams_aliased_read`'s 2 MiB-strided streams across distinct L2 sets (5,865 cycles vs. 6,978 with direct indexing, -15.95%), matching `streams_read` (5,865 cycles) and the RTL's measured direction.

`SocConfig.phys_addr_bits` gives the model's direct PMA width,
`max(32, bit_length(max_direct_limit - 1))`. For a 2 GiB DDR aperture
(`c = 31`) it returns 32 bits. The standard RTL map uses 33 bits to
include the Svpbmt uncached alias `[0x1_8000_0000, 0x2_0000_0000)`.
Use [`MemoryMapSpec.phys_addr_bits`](phys_addr_contract.py) for the RTL
width and the associated DMA aperture contract, including relocated
maps and 56-bit external limits. The checked-in calibrations use smaller
apertures and pin the measured model source until a matched RTL replay.

Caches reserve a victim way while a fill is pending. Same-line requests share a bounded miss record. The coherent L1D sends GetS/GetM first, then freezes a modified victim during grant installation after the acquisition response. Only endpoint 0 reserves writeback credit at acquisition, including upgrades and clean victims. A head store that finds no credit pays only for its initial lookup and sets a pending-miss flag; it yields the controller until a slot frees, allowing younger store look-ahead acquisitions. Nonzero endpoints acquire without that credit and wait for a free slot before starting GrantOp; a dirty victim takes the slot then. PutM retains the victim address and slot until acknowledgement. Endpoint 0 also retains its reserved credit through installation if PutM acknowledges sooner, and releases unused credit at installation. The optional coherent home overlaps the replacement read with recalls, then sends a dirty victim after Detach. With the L1D recall controller enabled, victims remain visible to probes and hit-path lookups until installation. Ordinary controller reads still exclude reserved ways, an earlier exclusion than in RTL. Cache responses are pipelined at one per cycle after their configured latency.

MEM_RS frees an entry when it selects one load or store per cycle
(`reservation_station.sv`). The LQ frees an entry when its result reaches
the CDB stage (`load_queue.sv`). An ordinary store can retire before
memory acknowledges it. It keeps its SQ entry until acknowledgement.
Cached stores launch one at a time, at most every `store_drain_cycles`,
into the L1D's store records. The model releases the SQ entry a cycle
after capture. Full L1D records can stall the drain. Dispatch stalls
when the SQ fills. Full-line mode can combine a matching store into the
youngest unsealed record even when all four modeled records are occupied.
The RTL has eight records and can lend up to three load endpoints to
stores. The model defaults to four records and lends at most one endpoint.

The L1D follows `coherence_l1d.sv` with `l1d_hit_path=true` by default. Eight `l1d_read_slots` accept at most one new load per cycle, independently of the controller. A load is offered once to the hit port in the following cycle; it samples a tag copy and every way's data together, completes a hit's read slot four cycles after arrival, and uses the normal serialized response port. The port refuses active probe service, a controller data-bank claim, a same-set array update, or a sector held by buffered stores or frozen writebacks. A refused offer falls back to the controller, except that the RTL retries a bank refusal during a non-read controller lookup when no new read arrives; the model does not retry. The path can answer hits while a miss or store occupies the controller. A hit-port replacement touch yields to an array replacement write, even to another set. `l1d_request_cycles=1` covers MEM_RS launch to L1D arrival, `l1d_response_cycles=2` covers a ready slot to the read response, and `l1d_return_cycles=2` covers the response to the CDB. Thus a dependent cached hit takes nine launch-to-launch cycles, including the four-cycle hit path. These stages apply to cached loads only; BRAM and L0 bypass them.

With `l1d_recall_controller=false`, an idle controller first tries to
install a grant or serve the head store unless a read has the turn.
Eligible replays and queued reads then have a chance to run. If the
controller is still idle it retries grant or head-store work before trying
a younger store and then a stream hint. The read turn can clear on read
selection or at the end of the load phase. With the recall controller
enabled, offered replacement probes take priority subject to local-service
credits and read turns, and a demand grant can also clear the read turn.
The model selects grants by lowest eligible endpoint number.

A read selected while the hit path holds it, including a stage-3 hit, uses a tags-only shadow lookup: it neither reads data nor touches replacement state, and answers nothing if either path hits. A double miss uses that lookup to enter the miss path; a shadow whose tags alone hit leaves its read pending for a later normal lookup. A lookup holds the controller for `l1_tag_cycles + 3` cycles (Idle, Lookup, the tag read and the reply), a hit for `l1_data_cycles` more, an acquisition for one more, and an installation or store update for `l1_write_cycles + 2` beyond the lookup; a dirty victim adds its data read and the freeze. `l1d_mshrs` request endpoints carry acquisitions: endpoint 0 the head store's GetM, the others load misses, the lowest free one first. A demand grant answers its load in its lookup cycle, or on its acceptance edge when the RTL's bypass conditions are met; the model answers in the lookup cycle only. Loads that attached to the endpoint look up again after the installation, one of them ahead of the next grant. The hit port sees an installed tag/data image on the array write edge, while the way remains reserved through the controller's update wait. Each endpoint stays live until U, `coherence_release_cycles` after installation. Up to four store records hold committed stores; only the youngest unsealed record combines another store to its sector, a record seals at its head's lookup, and every record installs at the head, with one load endpoint lent to a younger record's GetM. A read of a sector with a buffered store waits. With `l1d_recall_controller=false`, `l1d_hit_path=false` disables the hit port and rejects new reads while the controller is busy; with `l1d_recall_controller=true`, `l1d_hit_path=false` retains independent read slots and circular controller selection. Invalidating probes, atomics and maintenance are still outside the workload model.

Stream look-ahead follows `coherence_read_stream.sv`. The model tracks one ascending stream, whereas `coherence_l1d.sv` tracks four streams with eight endpoints. Three adjacent first-lookup demand sector misses confirm a stream; nonadjacent misses replace it. Confirmed streams advance on adjacent hits as well. The cursor stays within eight sectors of the frontier and its 4 KiB page. Hints use the highest `l1d_lookahead_endpoints` load endpoints (2 with at least four endpoints, 1 with three; the RTL's `PrefetchCount` is 4 with six or more endpoints, 2 with four or five, and 1 with three), with ownership held through U; demands may use every load endpoint. By default `l1d_lookahead_hints=false`, `l1d_recall_controller=false`, and `l2_coherent_home=false` preserve the `origin/main` model and every default fixture. Opting into `l1d_recall_controller=true` enables independent read slots with circular selection (even with `l1d_hit_path=false`), replacement recalls, and buffered hint checks (when `l1d_lookahead_hints=true`). Opting into `l2_coherent_home=true` requires `l1d_recall_controller=true` (validated by `ModelConfig.validate()`) so replacement recalls can complete.

With `l1d_recall_controller=true` and `l2_coherent_home=true`, replacement recalls enter the L1D as offered ProbeRead operations: they exclude local controller selection through accepted R and then credit eligible local work for one turn; four consecutive probes can credit a pending read, and any offered probe cancels a hint at LookupWait or Acquire. Ownership is sampled through the lookup-conflict register. `CoherentHome` reserves a writeback slot for every valid victim, sends both sector probes, and releases a clean slot only after both replies and its row read complete at Detach. A dirty slot remains owned until the write response. Memory reads overlap these recalls. The [residual audit](docs/memory_residuals.md) records the probe evidence, remaining scheduling abstractions, and acceptance gates.

The L2 prefetcher follows the home's data prefetch agent (`coherence_prefetch_agent.sv`, `l2_stream_prefetcher.sv`). Its four-entry stream table trains on every ordinary L1D request the L2 accepts, hits included, confirms a stream on two consecutive lines, and requests up to `l2_prefetch_distance` lines after its last line, never past the page. GetMZero does not train it. A request loads only while more than a quarter of the L2 miss slots are free and one of `l2_prefetch_inflight` identities is free; the home answers it after one lookup, and its identity returns through the modeled minimum result/G/C/U stages while any fill continues. The home fills only when two ways of the set are available and, for a valid victim, at least two writeback slots are free (or all slots if the configuration has fewer than two). Otherwise, or for an in-flight line, the prefetch does nothing. A resident prefetch touches replacement state without fetching data. The default scalar model omits vector training and the instruction prefetch table. The vector sweep trains on line-client reads. The optional `CoherentDma` capture adapter pauses new offer loading through seven idle home edges; observations and already registered offers continue. Its DMA buffers must be disjoint from CPU buffers.

`l1d_full_line_stores=true` enables the current GetMZero/GrantMZero path.
The standalone [full-line experiment](configs/l1d_full_line_experiment.json)
selects it over constructor defaults without enabling the experimental DDR
controller. Protocol tests load this option; a separate native-size witness
checks the measured one-read-per-8,192-lines behavior.
Byte masks distinguish complete overwrites from partial or repeated stores.
The youngest record gathers for three cycles while the SQ reports more work;
a complete lower sector waits up to twelve cycles for its adjacent upper
sector. Pair admission checks both masks, existing endpoints, frozen
writebacks and older records. Store look-ahead excludes conflicting older
home-set owners through U. One acquisition installs both sectors, retaining
its endpoint and writeback credit through the upper installation. A complete
home line allocates without a DDR read; partial and conflicting acquisitions
retain GetM. Dirty victims still require recalls and writeback. The
[probe and traffic tests](results/memory_service_r5/README.md) reproduce one
read per 8,192 cold written lines. This switch remains false by default:
end-to-end acceptance gates still fail, and the historical `699b7068`
reference predates the feature.

`l2_clock_cycles` sets the home period in CPU cycles (one by default). By default `l2_lookup_interval_cycles=1` and `l2_prefetch_room_delay_cycles=0` preserve the `origin/main` `CacheLevel` defaults. When opting into `l2_coherent_home=true` (paired with `l1d_recall_controller=true`), D acceptance trains the stream through two registers before its tag decision, advancing every matching entry from the same old register image used for request loading, and `l2_lookup_interval_cycles=null` / `l2_prefetch_room_delay_cycles=null` (or explicit `5 * l2_clock_cycles` / `l2_clock_cycles`) select five home cycles per lookup and one home cycle for sampled room. Full completion and channel arbitration, completion way pins, and the conservative Select-to-Reply fill-room register remain approximations.

All three modeled cache levels use tree PLRU. The victim walk prefers an
invalid unreserved way and avoids reserved subtrees. Hits update the tree.
With bimodal insertion enabled, an allocation updates it only when the low
five bits of the free-running LFSR are zero. The model samples the LFSR at
allocation. By default only L1D uses 1-in-32 bimodal insertion. L2 has a
separate `l2_bimodal_insert` switch, and L1I uses ordinary insertion. The
multiway coherent L1D RTL uses 1-bit per-way NRU with 1-in-128 bimodal
insertion. The L2 home uses tree PLRU.

The `699b7068` validation reference still uses tree-PLRU and 1-in-32 insertion. The newer replacement policy therefore does not explain errors against that reference.

With `early_load_wakeup`, an eligible load in synthetic execution can use
one idle registered CDB lane to wake a dependent memory operation early.
Scalar replay uses that merge for integer and multiply issue. Memory
pre-issue has a third token, so it can see a staged load with both
registered lanes occupied. A buffered BRAM store acknowledgement does
not take the load's completion slot.

`axi_id_pool_size` limits the total outstanding AXI transactions. Read and write transactions share this ownership pool. `axi_id_bits` sets the DDR port width and must cover `l2_id_bits`. The bridge carries each internal cache ID unchanged, as `line_port_axi_bridge.sv` does, and releases it on its response, including an error response. It does not renumber IDs. Cache slot counts and internal ID widths are separate fields. Widths beyond the production defaults describe architectural experiments and require corresponding RTL changes.

## 9. Configurable memory controllers

`DdrConfig(controller="behavioral")` selects the default single-channel endpoint. Its read and write queues are independent, and each has `max(num_slots, l2_mshrs, l2_wb_slots, 8)` entries. It models the configurable delay, LFSR jitter, and cross-ID completion reordering of `axi_behavioral_memory.sv`.

`DdrConfig(controller="interleaved")` selects physical channels with address interleaving. `channels` sets their count, and `interleave_bytes` sets the stripe size. The channel is `(DDR_offset // interleave_bytes) % channels`. Each channel has `num_slots` read entries and `num_slots` write entries, independently of the cache resources. Reads and writes share one line of service every `cycles_per_line` core cycles after `latency_cycles` has elapsed. Jitter and reordering use the same controls as the behavioral endpoint.

The shared AXI return port carries at most one read response and one write
response per cycle across all physical channels. The optional
`read_credits` field limits accepted reads across all channels until
response, independently of writes, per-channel queues, and AXI ID capacity.
When supplied together, `row_hit_rate` and `row_miss_cycles` add latency
to reads classified as row misses by a deterministic address sample.
Service rate and row hit rate are experiment inputs. Bank scheduling,
refresh, and direction changes are outside this endpoint abstraction.

`write_latency_cycles` optionally separates write responses from read service;
`null` retains the common latency. The
[memory-service constraints](results/x3_copy_pair/README.md) use 160 qualified
nonperiodic windows and 30 corrected periodic-DMA windows. Matching home
counter controls give behavioral RTL endpoint parameters of about **41 read
cycles and 29 write cycles**. These are endpoint estimates, not a calibrated
`FrostPipeline` configuration.

`DdrConfig(controller="ddr4", service=...)` selects an explicit experimental
service profile in `memory_service.py`. Fixed read/write components fit only
occupied-slot means. Generated memory settings supply row activation,
precharge, direction changes, and refresh cadence/blackout. The abstraction
has eight open rows and a shared data bus; it does not implement the complete
ACT/column command scheduler or the controller's queue and refresh policies.
The [candidate audit](results/memory_service_r5/acceptance.md) checks it with
executed, drained preparation and records every failed holdout. Endpoint
latencies are not interchangeable with the CSR-bracketed refresh samples.
The standalone [DDR experiment](configs/ddr4_service_experiment.json) selects
these retained parameters without enabling full-line stores or DMA. It changes
only the DDR configuration; it does not reproduce the full native candidate
without that candidate's cache, home and workload settings. Separately,
[`configs/vcu118_sync10i_measured_ddr.json`](configs/vcu118_sync10i_measured_ddr.json)
provides a measurement-derived opt-in profile (`ddr.latency_cycles = 115` from
the `stride_128` Little's-Law bound and `ddr.write_latency_cycles = 81` from
X3's `0.706` write/read ratio, with opt-in look-ahead, recall controller, and
`CoherentHome`). The changed read and write latencies remove 25.494 of the
34.678 excess cycles per copied line. The remaining 9.184 cycles per line
have no measured attribution. `dram_chase` misses its budget and the
historical fixed-latency comparisons still show stream errors. The
[memory residuals](docs/memory_residuals.md) give the measurements and
possible causes.

## 10. Workload models and instruction replay

The sweep workloads remain synthetic instruction and memory-pressure patterns:
`coremark`, `memory_stress`, `redis_kv`, `http_api`, `faas_cold`, and
`linux_service`. Synthetic `coremark` represents selected kernel dependencies
with ready instruction fetches. It is independent of CI's `coremark_bram`,
which now requires the compiled program's instruction stream; there is no
synthetic fallback for that comparison.

`coremark_bram` replays the same dynamic instructions, addresses, dependencies
and recorded predictions as the RTL window. `fetch_frontend.py` implements
the decoupled fetch cursor, F0/F1 predictor and provider overlap, 16-halfword
parcel queue, eight metadata slots, registered 8/7 stop thresholds,
empty/partial bypass, compressed/spanning alignment, PD/ID stages and a real
decoded-bundle queue. Redirect arbitration follows trap/xRET, fence, execute,
PD and F1 validation priority. PD retains its branch and older decoded work;
F1 validation preserves older parcels. Refills retain predictor results and
accept on the returning-data cycle. BRAM cache hits supply a window in one cycle; a 256-line direct cache
services misses through the shared SoC local port.

Replay can pair a conditional branch with a sequential, non-serializing
successor when F0 and PD predict fall-through. A queued conditional,
JAL x0 or return through ra can instead pair with its predicted target.
A fresh predicted head and a spanning prediction stay single. A jump
also needs a launched response. Replay reserves a move at the start of
a predicted target for a possible load. It counts surviving pairs in
`branch_fallthrough_pairs` and `branch_target_pairs`. Each bundle contains
at most one control transfer. An eligible
same-bundle LD can use the source of ADDI rd,rs,0 directly, including
when rd equals rs. ADD rd,x0,rs requires distinct registers.

The replay still packs fixed eight-byte windows. It does not model the RTL's
short window at a fetch line's last word or the following four-byte step,
so use RTL measurements to assess the gain from odd-word entry realignment.

Recorded F0, PD direction/backing/ITTAGE/cold-return, and execution decisions
determine when the correct-path successor can be fetched. Execution recovery
waits for the branch's dependencies and the RTL stage-2/registered-recovery
path. The redirect holds the staged ALUs for one cycle. New issue and
dispatch also wait through the following partial flush.
The replay does not execute wrong-path instructions or model their cache
pollution. It starts with empty pipeline and data-cache state at the window
boundary.

Calibration covers CoreMark in block RAM only. The IPC and cycle-error
examples here use the original scalar replay capture. Use RTL simulation to
size, rank or approve hardware changes. A replay difference cannot establish the
gain of a hardware change. In one test of this approach, replay predicted
about three times the measured gain. A 5% increase in RTL cycles would
move the IPC error from +0.69% to +5.72%. A 5% decrease would move it to
−4.35%. Both would pass the 10% IPC check. Relative to RTL in the
calibrated run, replay cycle error at the head of the ROB is -33.6% for
integer waits, -2.08% for load waits, and -75.4% for store waits. The
cycle error for the second list search loop (`list_find_inf`) is -3.43%
relative to the corresponding RTL loop.

Scalar replay distinguishes selection, execution, result arbitration and
registered broadcast. Resident dependents can issue on either staged ALU
result. An integer consumer can also take a granted product early if the
second registered lane is idle and the load path leaves the tag available.
An operand already done in the ROB at dispatch needs a registered repair,
so selection waits until the second cycle after dispatch. Resident L0
dependent loads take three cycles in the directed chase.

Scalar memory issue selects the lowest ready station slot. The store
queue can receive an address before the data, so a disjoint load may
proceed. On local BRAM, a possible match in both address groups adds
a registered store probe. An overlapping load needs full byte coverage
and valid data from the youngest matching store to forward. Stores remain
visible through write completion. Uncontended local data requests can
start five cycles apart, including two cycles of BRAM service and three
for the reply and next request. The deferred L0 store update takes one
cycle.

The CI configuration gives port 0 the oldest ready branch or else the
oldest ready ALU operation. Port 1 selects the oldest other ready ALU
operation. A restricted second-port window uses the index selector.
Conditional branches bypass the CDB, JAL has no station and multiply
uses a four-entry station. Dispatch admits whole bundles using registered
resource availability. Replay rejects division because the instruction
stream lacks operand values. See [scalar timing and calibration](docs/frontend_calibration.md)
for the cycle counts, RTL sources and capture procedure.

`memory_workloads.py` supplies the three timed bodies of `ddr_mlp_test` and the nine original `ddr_bench` rows. It preserves their data addresses, strides, address-generator seeds, record sectors, accumulator chains, copy dependencies, and serialized chase dependencies. Arithmetic and loop-control operations are representative, not a compiled instruction trace. The MLP ring is prepared and evicted before the modeled region. The DDR bench seeds and flushes the input blocks before timing. Each chase hop mixes in the low 32 bits of the doubleword address index multiplied by `0x9e3779b97f4a7c15`. Setup, eviction, profiling, UART, and verification are outside the modeled region.

`memory-run` starts with cold data and warm instruction fetches. `--scale-shift` applies the DDR bench's size divisor and defaults to 4. `--mlp-lines` defaults to 512. `--passes` repeats a body while sharing cache contents. A production-cache RTL comparison of the MLP bodies requires an eviction sequence that reaches those caches' capacity or conflicting sets.

`--config-file` on `run` and `memory-run` reads a JSON object with `ModelConfig` fields and nested `ddr` and `soc` objects. Omitted fields use their defaults. For example, `{"axi_id_pool_size": 8, "ddr": {"controller": "interleaved", "channels": 2, "cycles_per_line": 4}}` selects two physical channels with a shared eight-transaction AXI limit.

The generic `replay` command accepts JSONL records with `kind`, `fetch_address` or `pc`, `data_address`, `depends_on`, and `mispredict`, or CSV records with the equivalent fields. The supported kinds are `alu`, `branch`, `load`, and `store`. IDs are consecutive from zero, and dependencies refer to earlier IDs. Memory operations require a data address. IDs and addresses accept integers or integer strings, including hexadecimal strings. Floating-point numbers and booleans are rejected. Zero addresses are preserved. Unknown kinds, forward dependencies, malformed records, and aggregate calibration events are rejected.

Calibration events contain dispatch and retirement counts and AXI handshakes. They do not contain an architectural instruction stream or its dependencies. They are suitable for trace validation and observed counters, not for reconstructing a program's cache accesses. The stored Tomasulo and DDR MLP calibration files contain observed trace totals and no model comparison. The [correlation guide](docs/rtl_correlation_guide.md) describes capture and comparison.

## 11. Model experiment commands

Run Python commands in the repository's `frost` Docker image. The committed
sweep records reside under `results/`. Use a scratch directory for other
experiment outputs.

```bash
python3 perf-modeling/frost_perf_model.py run --workload coremark --out /tmp/coremark.json
python3 perf-modeling/frost_perf_model.py memory-run --kernel ddr_bench_random_read --config-file /tmp/config.json --out /tmp/random_read.json
python3 perf-modeling/frost_perf_model.py replay --trace /tmp/instructions.jsonl --out /tmp/replay.json
python3 perf-modeling/frost_perf_model.py explore --workload coremark --out /tmp/exploration.json
python3 perf-modeling/frost_perf_model.py sweep --out /tmp/sweep.json
python3 perf-modeling/frost_perf_model.py report --sweep /tmp/sweep.json --out /tmp/report.md
python3 perf-modeling/frost_perf_model.py selftest --out /tmp/selftest.json
python3 perf-modeling/frost_perf_model.py audit --out /tmp/audit.json
python3 perf-modeling/tools/sweep_memory.py --group all --out /tmp/memory_sweep.json
```

`tools/sweep_memory.py` records source hashes and complete configurations. Its `x3` group varies one resource at a time from the reference defaults. Its `channels` group crosses channel count, latency, service interval, and L2 miss slots. `--kernels`, `--scale-shift`, `--mlp-lines`, and `--passes` select the measured bodies and their sizes.

The `outstanding` group tests 4, 8, 12, and 16 L2 miss slots. Its feeder
profiles vary L1D miss slots, load queue entries, and prefetch concurrency
and distance. It uses the behavioral endpoint and one or two interleaved
channels with a four-cycle service interval per channel. L1D ID widths
cover each profile's miss slots. These are trial configurations;
`ModelConfig` defaults and the other sweep groups are independent of them.

The `controller` group drives a balanced sequential read stream directly through the AXI bridge and memory endpoint. It isolates the outstanding-transaction budget from CPU dependencies and cache misses. Each read owns an ID until completion. The probe reports average throughput between the first and last response, peak occupancy, and integrated occupancy. It requires at least 256 transactions and eight times the outstanding budget. The complete controller grid requires at least 1,024 transactions per point. Finite response windows can end within a channel burst, so throughput is an estimate of sustained service. Its ideal throughput is `min(1, channels / cycles_per_line)` lines per cycle. The latency-bandwidth product is a lower bound on the required outstanding reads. Channel imbalance, queueing, writes, and CPU issue limits can require a different budget. The `all` group includes the `x3`, `channels`, and `controller` groups.

### Read credits and memory channels

The Q4 kernels load weights with LMUL 8 and 4 at VLEN 256, and with
LMUL 4 and 2 at VLEN 512.
The vector memory unit takes one command per group and issues a 32-byte
request for each sector. It can hold two commands and six sector IDs.
The home has eight fill slots and each DDR read owns one, so a larger DDR
read window alone leaves throughput unchanged at this fill count.
[Weight load groups](../sw/apps/vec_dot4_q4_bench/q4_kernels.S#L39)
[Vector issue and allocation](../hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv#L52)

Data reads use the shared tag port and launch a parallel data-array read.
The UltraRAM home can start a lookup every four clocks. A reply that claims
the same set as the incoming lookup adds a clock. This gives adjacent sectors
within each resident line five clocks of spacing and successive sets four.
A resident read probes the private L1D and grants one sector when both the
probe and row return. The read data can reach the VMU before the home releases
the completion. The VMU frees its sector slot after VRF writeback. A fill
serves both sectors, and waiting vector reads run their resident path after
the install. Tag-only prefetches finish their lookup while their fills can
continue independently.

Vector stores (`DMAWrite`) take no speculative data read, keep the L1D
clear-page snapshot mode intact, serialize `ProbeInvalidate` clean cuts on
the L1D probe port, write through the home's shared update arbiter, and
respond after `U`. Unlike `DMARead`, a `DMAWrite` cannot join an in-flight
fill and retries at the tag port until the fill installs. For dependent
copies (`copy`), the VMU forwards loaded sectors per sector as they write
back to the VRF instead of stalling the whole store command.
[Array scheduling](../hw/rtl/lib/cache/coherence_home_array.sv)
[Tag, data and reply capture](docs/rtl_correlation_guide.md#vector-memory-calibration)

The vector study uses the hardware's prefetch sampling and pacing rules.
Eight sector reads can train between memory read launches. Predictions count
pending lookups and occupied fills against the vector prefetch budget (six by
default, with a 15-clock launch interval), with a smaller budget after a
demand fill and a return window to overlap installation. The home always
reserves a quarter of its fills (`fills / 4`) for demand misses. The same
rules apply to resident scans, where a confirmed stream can track successors
without continuing to issue predictions. The RTL capture compares resident
and cold read streams, dependent and independent copies, mixed read/write
streams, and a dependent scalar GetS across VLEN 256 and 512, fill counts,
and simulated DDR delays, plus nine VLEN 256 LMUL 1, 2 and 4 holdout store
points (18 measurements). All 38 stored LMUL 8 read and store stream rates
match native RTL within 5% (worst read deviation 4.95% on the 4-fill cold
read corner; the worst store error rounds to 4.29%). At VLEN 256, 14 of 18
additional rates agree within 5%. At a simulated DDR delay of 60 clocks,
the model overpredicts resident independent copy by 5.19% at LMUL 1 and
8.38% at LMUL 2, resident LMUL 1 mixed by 6.91% and cold LMUL 2 mixed by
5.53%. The feeder assumes ready commands. No stored RTL point varies the
prefetch budget or launch interval. The original probe results include
five VLEN 256 read pairs. The expanded probe added two VLEN 512 read
pairs and twelve LMUL 8 store pairs. Configurable LMUL added nine store
pairs. All use the same RTL and simulator sources. We reconstructed the
build settings. The exact simulation checkouts and any local changes are
unknown.
[Stored RTL results](results/read_credits/vector_memory.json)

The [weight-scan and store controls](results/read_credits/scan-controls.csv)
report useful bytes per core clock and gains for packed Q4_0 and Q8_0
(2 and 4 streams), copy, and mixed traffic across VLEN 256 and 512, LMUL 1,
4, and 8, and 41-, 80-, and 115-clock read-hit latencies. Every comparison
starts from the default geometry: two command slots, six sector IDs, eight
fills, eight read credits, vector prefetch budget six, 15-clock launch
interval, one 16-byte-per-clock channel, and four-clock lookup spacing.

The following ranges cover both stream counts, VLEN 256 and 512, and LMUL 4
and 8 at 80-clock read-hit latency. Every column names its prefetch budget
(`b6` or `b12`) and launch interval (`i15` or `i8`).

| Scan (LMUL 4 & 8, 80 clk) | Base (`8f,b6,i15`) | 48 reads (`8f,b6,i15`) | 16 fills (`16f,r16,b6,i15`) | 2 ch (`8f,b6,i15`) | 2-clk lookup (`8f,b6,i15`) | 16 fills + budget (`16f,r16,b12,i15`) | 16 fills + budget + interval (`16f,r16,b12,i8`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Q4_0 | 3.17–3.28 B/c | 0.0% | +0.7% to +3.4% | −1.2% to +0.9% | +3.7% to +7.1% | +20.2% to +27.5% | +39.1% to +42.3% |
| Q8_0 | 3.31–3.41 B/c | 0.0% | +0.7% to +2.8% | −0.7% to +0.6% | +4.5% to +7.3% | +20.8% to +27.9% | +42.4% to +44.7% |

Keeping the default prefetch budget of six and 15-clock spacing caps
sixteen fills to +0.7% to +3.4% at 80 clocks (LMUL 4 and 8), below a
two-clock lookup (+3.7% to +7.3%) and below combining both at `b6,i15`
(+6.6% to +10.8%). Scaling the vector prefetch budget to match the
non-reserved fills (`fills - fills / 4`) reverses that ranking. Budget and
spacing interact. At LMUL 4 and 8 with 12 fills, 16 credits and eight-clock
spacing, raising the budget from 9 to 12 slows 13 of 16 packed scans at 80
clocks and all 16 at 115. Across all three delays a second channel changes
baseline rates by at most 1.33% and shifts gains with 16 fills, 16 credits,
budget 12 and eight-clock spacing by up to 2.26 percentage points. At
LMUL 1 and 41 clocks, eight command slots lead six of eight packed scans
among single-parameter changes and four of eight across all configurations.

- **Eight fills (`reserve = 2`, ceiling 6):** raising the prefetch budget
  above six with an 8-clock interval (`8f,b8,i8`) regresses LMUL 4 and 8
  scans by −6.4% to −15.0% at 80 clocks and −4.3% to −14.1% at 115 clocks
  (and −14.3% to −33.2% at LMUL 1 across 80 and 115 clocks) because
  prefetches overshoot the home's reserve and are dropped while the stream
  cursor still advances. Keeping `b6` at eight fills with an 8-clock
  interval (`8f,b6,i8`) avoids overshoot and gains +8.0% to +15.6% at 41
  clocks (−0.7% to +3.6% at 80 clocks).
- **12 fills + budget 9 + interval 8 (`12f,r16,b9,i8`):** reaches +12.7% to
  +22.7% at 41 clocks, +32.9% to +39.1% at 80 clocks, and +37.7% to +43.2%
  at 115 clocks across LMUL 4 and 8 (Q4_0 and Q8_0).
- **16 fills + budget 12 + interval 8 (`16f,r16,b12,i8`):** gains +13.0% to
  +22.5% at 41 clocks, +39.1% to +44.7% at 80 clocks, and +62.1% to +76.4%
  at 115 clocks for LMUL 4 and 8 (Q4_0 and Q8_0); with interval 15 held
  fixed (`16f,r16,b12,i15`), gains are +0.7% to +5.0% at 41 clocks, +20.2%
  to +27.9% at 80 clocks, and +44.2% to +57.0% at 115 clocks. Adding a
  two-clock lookup on top of `16f,r16,b12,i8` reaches +63.4% to +75.2% at
  41 clocks, +76.1% to +96.5% at 80 clocks, and +71.1% to +94.8% at 115
  clocks.
- **Reads outstanding:** 16 or 48 read credits gain 0.0% at eight fills
  (`b6,i15`), and 48 read credits gain 0.0% over 16 credits even at
  `16f,b12,i8`.
- **LMUL 1:** at `8f,b6,i15`, eight command slots gain +2.3% to +49.8% at
  41 clocks and reach +26.1% at 80 clocks; at 115 clocks `16f,r16,b12,i8`
  reaches +16.7% to +64.8%.

At LMUL 8 with four clocks per lookup and an 80-clock row hit, twelve
sector IDs with default prefetch give modeled gains of 38.4–40.1% for
copy and 29.1–29.3% for mixed traffic. With twelve IDs and
`16f,r16,b12,i8`, the respective gains are 51.5–53.3% and 48.8–56.3% at
80 clocks, and 64.7–67.1% and 63.0–69.6% at 115 clocks.

These are fixed trial service settings with the home running at the core
clock. A faster tag interval models an available launch opportunity with
the same downstream pipeline. The one-clock case is an idealized launch rate.

The scalar replays gain at most 4.8% in cycles, with 56 of 58 comparisons
within 2%.

#### Transport sizing for a fully fed path

These **model extrapolations** use a synthetic stream that offers one 64-byte
read every core clock. Each entry is the smallest number of reads in flight that
reaches 95% of the attainable rate (the channels' combined rate, capped at the
model's one 64-byte response per clock), with the bytes per core clock reached in
brackets. Read latency is 80 core clocks, the simulator default and not a
measurement, and the counts grow with it: at the 41- and 115-clock values fitted
elsewhere in this directory (`results/x3_copy_pair`,
`configs/vcu118_sync10i_measured_ddr.json`), the 16-byte row becomes 12 and 30
reads for one channel and 24–25 and 60–61 for two.

The two-channel entries list 64-byte then 256-byte stripes.

| Service per channel (B/core clock) | One channel, reads (B/core clock) | Two channels, reads (B/core clock) |
| ---: | ---: | ---: |
| 16 | 21 (15.26) | 43 / 44 (31.01 / 30.71) |
| 32 | 43 (30.99) | 86 / 87 (61.31 / 60.89) |
| 64 | 86 (61.31) | 85 / 86 (60.88 / 61.38), shared read port |

Estimate the credits as
`ceil(mean read latency * attainable rate / 64)`. At the nominal mean of
82 core clocks (80, plus 8 more on the quarter of reads that miss an
open row) it gives 21, 41 or 82 credits for 16, 32 or 64 attainable
bytes per core clock. The exact model thresholds also include FIFO row
delays, stripe imbalance, and startup and drain. At 16 bytes per core
clock per channel and a 75% assumed row hit rate, at 60 clocks the
thresholds move to 17 on one channel and 33–34 on two, and at 100 clocks
to 26 and 52–53. Changing the row hit rate alone at nominal latency
gives 21 on one channel and moves each two-channel threshold by at most
one read.

The CPU-facing port is 512 bits, one 64-byte beat per read. Its AXI address
register takes a new read only when empty, so it issues at most one read every
two core clocks (32 bytes per core clock), and the interconnect allows 16
outstanding reads, below every count in the table. The DRAM moves a 64-byte burst
in 0.48 core clocks, about 132 bytes per core clock at the clock ratio of the
DDR4 calibration; the fill slots, the 16-read limit, the issue rate and the DRAM
controller keep sustained reads below that.
[CPU port width](../fpga/build/x3_ddr_bd.tcl#L60)
[AXI read issue](../hw/rtl/cpu_top/cpu_axi_master.sv#L172)
[Interface capacity](../boards/README.md#architecture-overview)
[DDR4 burst setting](configs/ddr4_service_experiment.json#L15)

#### Experiment and calibration

Run in the repository image. The first command regenerates the committed
transport points and saturation records. The second also writes the full
transport and workload point tables, including the vector controls and
the workload latency and row-rate grid. The third command regenerates
the weight-scan and store controls.

```bash
python3 perf-modeling/tools/sweep_read_credits.py --jobs 8 --out perf-modeling/results/read_credits
python3 perf-modeling/tools/sweep_read_credits.py --jobs 8 --workload-points --out /tmp/read-credits
python3 perf-modeling/tools/sweep_read_credits.py --jobs 8 --group scan-controls --out perf-modeling/results/read_credits
```

A 64-byte stripe alternates lines between channels. A 256-byte stripe
alternates groups of four lines. The channel is
`(DDR_offset // stripe_bytes) % channels`, so the two stripes coincide
on one channel. The transport probe offers 4,096 consecutive lines and
uses 128 controller entries per direction per channel and 8-bit AXI IDs.
It runs every integer budget from 1 to 64 at 16 bytes per core clock per
channel and from 1 to 128 at the two faster rates. Below the nominal
thresholds, the global read window limits transport. Above them, channel
service limits the first two rate rows. At 64 bytes per core clock per
channel, two channels meet the shared-port limit at about half their
aggregate channel peak.

The [committed transport points](results/read_credits/points-transport.csv)
cover each threshold and the budget just below it, the best run, the
largest budget, and the test inputs. They give DDR bandwidth in bytes
per core clock and as percentages of channel service, the shared-path
ceiling, and theoretical pin rate. The optional full table includes
every tested integer budget.
The [saturation records](results/read_credits/knees.csv) distinguish the
first read budget at 95% of the best observed work rate from the first
at 95% of the modeled service ceilings. The workload entries retain model
cycles, traffic, high-water marks and stall counters at the smallest
tested budget for the reference 16-byte service rate. With an eight-fill
home, every larger vector budget follows the same schedule. The archived
runs establish the same invariance by checking for zero read-credit stalls.
The optional point files mark the derived workload rows and include the
feeder controls.

The vector feeder uses aligned LMUL 8, 4 and 1 spans at VLEN 256 and 512.
The read-only scans stream 512 packed blocks per stream, with 32 weights
and an FP16 scale per block. Q4_0 uses 18 bytes per block and Q8_0 uses 34.
Copy issues four load groups followed by their dependent stores. Each
store sector waits for its source data, a free sector slot and payload
space. The mix sends two load groups per
independent store. A captured retired store can move into one posted-store
record, freeing its command slot while its sector identities stay live
through acknowledgment. A captured store waits in its slot if the record
is busy. Store sweeps seed dirty victims at destination group starts and
approximate recall contention. The vector pointer-chase control sends one dependent sector
request per random line for its eight-byte pointer. Its cycle count is
identical across channel counts, stripes and credit budgets for each fixed
service assumption. The RTL calibration also runs a scalar GetS pointer
chase to measure the penalty of a dependent load.

The vector proxy takes translated addresses. It models sector writeback as
a single VRF beat for aligned 32-byte sectors and abstracts vector arithmetic,
front-end scheduling and mixed scalar traffic. The private L1D is disjoint
from the vector buffers. The model drains accepted memory requests and
completions. The 29 scalar workloads use the stored synthetic inputs,
sealed copy instruction stream, VCU118 Linux bodies with cache preparation,
and DDR benchmark loops at
`scale_shift=5`. The DDR MLP loops also use 4 KiB L1D and L2 caches. Each
archived replay covers retirement of its scaled body. All 29 plateau by
eight read credits at every tested geometry at 16 bytes per core clock
per channel, with their archived cache and issue configuration.

The 80-cycle read-hit latency is the simulation default
(`frost_perf_model.py:176`). Nominal write latency is 60 cycles. The
read and write latency sensitivity uses 60/80/100 and 45/60/75 core
clocks at 16 bytes per core clock per channel. Row hit rates are
56.25%, 75% and 93.75%. The address-fixed sample gives a row miss eight
extra cycles of latency and uses the same channel service cadence.
At an 80-cycle hit latency, changing the hit rate moves the mean only
from 80.5 to 83.5 cycles. The experiment models latency sensitivity with
fixed service and omits row scheduling, bank conflicts, turnaround and
refresh.

Hardware comparisons cover scalar workloads on one DDR channel and an
eight-fill home. They used the behavioral and DDR4 endpoints. Peak DDR
read occupancy at the pins was unavailable from the recorded counters.
The closest end-to-end DDR4 candidate was rejected. It missed at least one
accuracy limit in 27 of 38 capture groups and was off by more than 25% in
cycles in 23. Predictions for clean and steady streaming reads were
1.92–1.96 times the measured cycles, and copy predictions were 1.37–1.57
times the measured cycles. Every interleaved result here,
including one-channel results, is an extrapolation without an interleaved
hardware comparison.
[Capture constraints](results/x3_copy_pair/README.md#calibration-boundary)
[Candidate accuracy](results/memory_service_r6/acceptance.md)

## 12. Model tests and calibration scope

The Fast Python Tests job collects `tests/test_perf*.py`, including the look-ahead observer checks, plus `tests/test_instruction_trace.py` and `tests/test_calibration_trace.py`. They cover model invariants, deterministic results, trace contracts, calibration checks, memory channel service, AXI ownership, kernel addresses and dependencies, and controller saturation. The tests check deterministic result tables and compare the vector feeder with independent RTL measurements stored under `results/read_credits/`.

```bash
./scripts/frost.py run pytest tests/test_perf*.py tests/test_instruction_trace.py \
    tests/test_calibration_trace.py -q -p no:cacheprovider
```

A model change that alters the stored results regenerates the corresponding JSON files with `run`, `explore`, `sweep`, `selftest`, and `audit`. The CoreMark fixture uses seed 11 and the default configuration. The exploration and sweep fixtures use their command defaults. Wall-clock fields are excluded from regression comparisons.

The model tests compare the exploration JSON and the RTL alignment audit
byte for byte against the generator output. They check the published
configuration and exploration reports against generator output with the
synthetic CoreMark figures expressed as relative cycle changes. The
exploration report leaves out the cycle, delta, IPC, stall, and
backpressure columns and the micro-op and event counts, which the JSON
comparison covers.

The sweep varies L2 fill capacity starting at eight, with L1D held at eight
endpoints. In the coherent RTL, slot 0 handles the head store and atomics.
Slots 1–7 handle ordinary load misses and can also serve stream hints or a
younger store. The RTL encodes the slot separately from source and port
class. The model's four-bit `{type, slot}` capacity check applies to its
local ID abstraction.

In the CoreMark exploration report, `Modeled cycles saved (%)` divides cycles
saved by the synthetic baseline cycle count and expresses the result as a
percentage. The exploration JSON stores that value under `speedup_pct`.
The DDR variants change the assumed service latency. The 48-entry ROB variant
changes the model's occupancy limit. A 48-entry RTL ROB would need
depth-specific wrap and full detection for its pointers.

CI's BRAM comparison requires both streams and the manifest from the same
simulation, including the full UART report retained in the manifest. The
UART, identity, and counter checks are described in
[Calibration Check in CI](#calibration-check-in-ci).
`calibration/ci_baseline.json` retains the measured figures and stream
identity with a 10% tolerance. `tools/refresh_baseline.py` recaptures and
compares before updating any figures. A passing check calibrates this
workload in the BRAM configuration.

The [CI baseline](calibration/ci_baseline.json) records the RTL commit,
binary identity, event counts, replay source hashes and signed IPC error.
The separate synthetic `coremark` workload remains in the DDR sweeps.

Use the [capture and comparison recipe](docs/frontend_calibration.md#capture-and-reproduction)
for a fresh run. For a saved calibration capture, pass the trace header's
`rtl_commit` value to `perf-modeling/tools/run_calibration.py` as
`--rtl-commit`.

```bash
python3 perf-modeling/frost_perf_model.py run --workload coremark_bram \
    --instruction-trace tests/calibration/coremark_instructions.jsonl.gz \
    --config-file /tmp/ci-replay-config.json --out /tmp/coremark_replay.json
```

For the standalone command, put the baseline's `model_config` in
`/tmp/ci-replay-config.json`, nesting the `soc.` fields under `soc`.
For example, `"soc.local_turnaround_cycles": 1` becomes
`"soc": {"local_turnaround_cycles": 1}`. CI captures predictions anew
as RTL changes. A standalone replay uses the recorded predictions.
The generic replay and synthetic sweeps use their own defaults.

### L1D hit-path RTL calibration

`results/l1d_hit_path/calibration.json` records load microkernels simulated on
`4d2a20a3` in the pinned `frost` image (Verilator 5.052, cocotb 2.1.0).
Code executes from BRAM and data from cached DDR. Chains traverse 16 nodes
spaced 4 KiB apart, so their dwords alias in the 512-entry L0 while their
sectors remain resident in the L1D. Each chain is warmed for two laps;
the measured body contains 512 loads, interleaved across one, two or four
independent chains. Random loads use 1,024 predetermined 8-byte addresses
in 16 KiB, using seed 12345; the third pass is measured. The model
uses the same addresses and dependencies, warm instruction fetches and L1D
contents, and the RTL's 512-entry L0 and eight L2 fills.

The cycle window runs from the first to the last MEM_RS load launch,
excluding setup and final drain. The one-chain trace sets the path's stage
latencies; chain concurrency and random loads check the resulting throughput.

| Kernel | Loads | RTL cycles | Model cycles | Model / RTL minus 1 |
|---|---:|---:|---:|---:|
| Dependent chain | 512 | 4,599 | 4,599 | 0.0% |
| Two chains | 512 | 2,296 | 2,296 | 0.0% |
| Four chains | 512 | 1,146 | 1,146 | 0.0% |
| Random 16 KiB loads | 1,024 | 1,325 | 1,090 | -17.7% |

All 3,421 sampled RTL hit-path hits, including warm-up, complete their slot
four cycles after L1D arrival. The first three windows contain no L0 hits;
the random window mixes L0 and L1D hits and exposes the model's existing
one-cycle L0 and approximate pipeline scheduling. Its residual remains an
explicit limit; the calibrated L1D stages are not adjusted to fit it. The
unit tests retain the three measured chain spans and exercise shadows,
port refusals, read-slot credit, fill visibility and replays, replacement-write
ordering, and stream-report ordering.

The BRAM CoreMark capture taken for L1D calibration passed CRC validation
and predates slot-2 tagged direction overrides in PD. The historical
synthetic model's IPC is **-4.22%** relative to that capture's RTL timed
region. This comparison predates binary-bound replay and uses unequal work.

## 13. Board calibration data sets

A board data set records measurements and the platform's model configuration.
`tools/board_calibration.py` runs the loop bodies in `board_workloads.py` and
preloads L1D and L2 with unrelated lines for all kernels except `l2_chase`.
Each kernel sets the dirty fraction and warm-up share. The steady-state
window starts after that share retires. Points marked `fit` supplied the
original latency calibration. `--fit` searches those latencies again, and
`--set FIELD=JSON` overrides a configuration field for a sensitivity study.

```bash
./scripts/frost.py run python3 perf-modeling/tools/board_calibration.py \
    --data-set perf-modeling/results/vcu118_sync10i \
    --out perf-modeling/results/vcu118_sync10i/calibration.json
```

The data set predates the L1D hit path. Its configuration explicitly disables that path and retains the earlier cached-load stages (`l1d_request_cycles=0`, `l1d_response_cycles=1`, `l1d_return_cycles=0`) for the controller-only comparison below; these figures do not calibrate the current hit path. The predictions include the corrected post-grant victim writeback order and home-clock prefetch cadence.

`results/vcu118_sync10i/` records its platform configuration and raw
measurement references in `manifest.json`, with parsed figures in
`measurements.json`. The Linux target used a 2:1 CPU-to-home clock ratio.
The model uses eight home fills, `l2_clock_cycles=2` for the prefetch agent,
and a tag stage scaled by the clock ratio. The eight-CPU-cycle endpoint
release timer starts when L1D installs an ordinary fill. The configuration
retains the archived data and DDR latencies. The DDR latency was fitted to
a translated chase and can include address-translation costs.

| Benchmark | Board | Default (`origin/main`) | Opt-in `measured_ddr` (`115/81`) | Baseline role | Profile role |
|---|---:|---:|---:|---|---|
| Sequential 8-byte read | 132.2 MB/s | 129.7 MB/s (-1.93%) | 137.8 MB/s (+4.22%) | prediction | holdout |
| Stride 16 B | 209.4 MB/s | 249.9 MB/s (+19.34%) | 207.0 MB/s (-1.12%) | prediction | holdout |
| Stride 32 B | 327.5 MB/s | 462.3 MB/s (+41.16%) | 280.6 MB/s (-14.32%) | prediction | holdout |
| Stride 64 B | 518.1 MB/s | 524.2 MB/s (+1.18%) | 505.1 MB/s (-2.52%) | prediction | holdout |
| Stride 128 B | 1108.0 MB/s | 868.2 MB/s (-21.64%) | 1107.1 MB/s (-0.08%) | prediction | calibration bound (`rd=115`) |
| Sequential 8-byte write | 97.7 MB/s | 100.5 MB/s (+2.90%) | 95.9 MB/s (-1.86%) | prediction | holdout |
| memcpy | 172.3 MB/s | 94.1 MB/s (-45.36%) | 162.3 MB/s (-5.82%) | prediction | holdout |
| memset | 97.6 MB/s | 100.5 MB/s (+3.00%) | 95.9 MB/s (-1.77%) | prediction | holdout |
| DRAM chase | 818.6 ns | 820.2 ns (+0.20%) | 720.2 ns (-12.02%) | fit | holdout |
| L2 chain | 181.9 ns | 182.0 ns (+0.07%) | 184.0 ns (+1.15%) | fit | inherited L2 fit |

The table uses the archived [DDR profile evaluation](results/measured_ddr_profile/evaluation.json).
The later L2 index hash changed sweep counters and source fingerprints.
Stream hints, the recall controller, coherent home, full-line
stores, and the experimental DDR and DMA mechanisms are opt-in. Store
look-ahead is enabled by default.

In the opt-in evaluation, `dram_chase` falls 98.42 ns per load below the
board measurement (-12.02%, beyond its 5.20% budget). Unmodeled address
translation could contribute. In the historical `699b7068` fixed-latency RTL
controls, `copy_steady_h2` at L80 and L160 and `read_steady_h2` at L80 exceed
5% cycle error. The [memory residuals](docs/memory_residuals.md) give the
configuration, budgets and scheduling evidence.

```bash
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/board-memory.XXXXXX)
./scripts/frost.py run python3 perf-modeling/tools/residual_study.py \
    --data-set perf-modeling/results/vcu118_sync10i \
    --out "$results_dir/residual_study.json"
./scripts/frost.py run python3 perf-modeling/tools/measured_ddr_evaluation.py \
    --out "$results_dir/measured_ddr_evaluation.json"
```

### Home lookup calibration

The home lookup command needs a checkout with Git history accessible inside
the container so it can export the selected RTL revision.

The standalone capture builds the selected revision's home array and RAMs in
a fresh directory. When the array includes `coherence_l2_index.svh`, the driver
stages it from that same revision and supplies the staged include directory to
Verilator. A missing required header fails the capture. The driver publishes the
JSON after checking the reported commit and all 12 lookup latencies and 11
initiation intervals. The JSON includes SHA-256 digests for the staged inputs.

The historical `699b7068` capture takes five cycles per lookup. The current
main source set takes four cycles with the same 1 KiB UltraRAM array and
three-cycle tag read. Supply the expected cycle count for the revision being
measured. These commands save the JSON under `sim_build/` in the checkout.

```bash
./scripts/frost.py run python3 perf-modeling/tools/capture_home_lookup.py \
    --rtl-commit 699b7068 --expected-interval 5 --out sim_build/home_lookup.json
./scripts/frost.py run python3 perf-modeling/tools/capture_home_lookup.py \
    --rtl-commit origin/main --expected-interval 4 --out sim_build/home_lookup_main.json
```

To check both source sets, set `FROST_LOOKUP_CALIBRATION_REV` to the current
four-cycle RTL revision and run the opt-in driver test in the frost image.

```bash
FROST_LOOKUP_CALIBRATION_REV=origin/main \
    ./scripts/frost.py run bash -c \
    'cd tests && make clean && pytest -m cocotb test_capture_home_lookup.py'
```

### Measured differences and open items

- **Copy throughput.** With equal 148-cycle read and write inputs, the opt-in
  cache and home configuration had 34.678 excess cycles per copied line.
  Changing the inputs to 115 and 81 saves 25.494 cycles per line. The remaining
  9.184 cycles per line are unassigned. The historical fixed-latency RTL
  probes identify home and L1D scheduling differences as candidates.
- **Periodic DMA.** X3 takes 8.20% and 8.28% more cycles for the two read
  halves and 1.06% more for the second copy half. The median ratios of
  prefetch-pause counts to timed cycles range from 8.68% to 9.46%. The
  pause counter includes work outside the timed interval. The firmware
  interrupt bound has a 0.165% median across all windows and a maximum
  per-kernel median of 0.219%. The
  [pair comparisons](results/memory_service_r6/acceptance.md#pair-and-dma-ratios)
  show the model underpredicts the read penalty.
- **DDR service.** The X3 read and write counter intervals are 53.010 and
  33.973 cycles. Subtracting the RTL control offsets of 12 and 5 gives
  parameter estimates of 41.010 and 28.973. Their ratio of 0.70649 supplies
  the VCU118 write parameter. The measured one-bank penalty exceeds the
  interpolated fixed-latency control by 0.342 cycles per load. The
  `Ddr4Service` profile gives 41.717 and 29.635 cycles, outside the
  half-cycle gates, and predicts zero one-bank contrast.
- Local BRAM service takes two cycles. CI adds eight cycles outside port occupancy to preserve the measured ten-cycle dependent alias chase; the placement of these intermediate pipeline stages remains approximate.
- Synthetic workloads retain a one-cycle dependent L0 hit abstraction. Binary-bound BRAM replay uses the measured three-cycle dependent path.

### Memory capture kernels

`capture_workloads.py` mirrors `sw/apps/copy_pair` and `sw/apps/dram_timing`:
physical regions, scaling, opaque-zero chase dependencies, unscaled line
offsets, row permutations and seven-load bank groups. `build_capture` emits
one window's operations. `build_preparation(ProgramBuilder, name, shift)`
returns named preparation phases. Execute each phase's `operations` on the
same hierarchy and drain the store queue, miss records, fills and DDR writes
before the next phase; retirement alone is insufficient. The L2 chase starts
with clean priming, then a warm pass. A second half includes priming and the
first half, each followed by a drain. The executable also reads counters
between halves; these are separate windows with retained cache contents,
not a continuous stream. Do not concatenate preparation and measured work
in one operation list or substitute a checkerboard of dirty cache lines.
Seven-bank and one-bank groups change rows on every bank access, across all
scales, while preserving seven distinct L1 sets and unique lines. `dma_schedule` describes each window's
single-transfer or periodic traffic and mandatory final abort/drain. Periodic
traffic uses 2,048-byte bursts every 131,072 cycles, preserving the former
average byte rate with fewer interrupts. The burst shape is part of the
workload. Each window needs at least one interrupt and zero refused starts.
The summed deadline-to-resume bound must be below 0.5% of the window and at
most 0.4% of `interrupts × 131072` cycles. The second gate averages over
the complete periods represented by the interrupt count. See the program
README for the measured reason for this schedule.
The periodic executable now reports a firmware deadline-to-resume bound in
`CAPTURE_DUTY`. Its checkpoints and accounting are included in the measured
workload. Earlier executables with only `isr_cycles` cannot establish native
whole-interrupt duty. Repetition groups separate the observation methods.
`tools/memory_service_replay.py` executes these schedules with the optional
`CoherentDma` adapter, including mandatory probes for absent L1D sectors and
home pins through C/U. Use disjoint CPU and DMA buffers. The model checks
each DMA sector at service time and raises an error if L1D holds it in a
valid line, store record, writeback, or live endpoint. The capture kernels
use representative operations and omit the refresh sampler's CSR brackets
and histogram updates. For instruction-level comparisons, collect the
instruction stream and aggregate events from the same window. The
[isolated copy comparison](results/memory_service_r6/README.md) supplies an
example from simulation.

`DdrConfig.write_latency_cycles` independently selects the behavioral
controller's write-response service. `None`, the default, uses
`latency_cycles` and preserves existing configurations. Neither field is
fitted by these workload generators. Full-line and DMA rule tests pass, but
their end-to-end accuracy remains subject to the recorded acceptance gates.
