# FROST Performance Modeling & Architectural Exploration

This directory provides a **fast, cycle-approximate architectural performance model of the FROST platform** (`platform_top` = `cpu_top` + `soc_top`).

---

## 1. Objectives & Executive Summary

1. **Simulation Speedup**:
   - Full-system Verilator RTL simulation runs at ~1.7 kHz (simulated cycles per second).
   - An archived analytical CoreMark run executed at **65,372 simulated cycles/s**. This is an earlier implementation's host rate. Instruction replay requires instruction records with dependencies; aggregate calibration events are rejected.
   - This speed enables broad design space sweeps and bottleneck sensitivity analyses that would be computationally prohibitive in cycle-accurate RTL.

2. **RTL Cycle Correlation**:
   - CoreMark has an aggregate IPC comparison against RTL. The Tomasulo microarchitectural suite and DDR MLP stress test have validated event captures without model IPC comparisons.
   - The archived CoreMark comparison records model IPC **1.0045**, within **+2.6%** of that capture's **0.9786 IPC** (239,452 RTL cycles). These historical figures precede the current hit-path model; section 12 records its load-kernel calibration.
   - A VCU118 board data set (`results/vcu118_sync10i/`) compares the memory path with sequential, strided, store and chase benchmarks measured on an FPGA build under Linux (section 13).
   - Represents the Load Queue direct-mapped L0 data cache, early load wakeup (`EARLY_LOAD_WAKEUP = 1`), and the single-channel 512-bit AXI memory system. Binary-bound BRAM replay uses the production 512-entry L0 and measured three-cycle dependent hit path; the synthetic sweep defaults retain their earlier abstractions.

3. **Modular SoC / Core Boundary**:
   - Reflects the structural hierarchy of `platform_top.sv`:
     - `CpuTopModel` (`cpu_top.sv`): 2-wide out-of-order execution engine (ROB, RS, LQ, SQ, L0 D-cache, L1I, coherent L1D, 32B-to-64B sector adapter, and L2 home with its stream prefetch agent).
     - `SocTopModel` (`soc_top.sv`): `soc_axi_slave.sv` physical address decode (local BRAM/MMIO vs. DDR) and a swappable single-channel 512-bit AXI DDR controller (`SingleChannelDdrController`) modeled after `axi_behavioral_memory.sv`.
   - Connected via an explicit 6-bit-ID, 512-bit (64B) AXI4 interface (`SocTopPort`), enabling independent exploration of alternative memory controllers, interconnects, or multi-core fabrics without modifying the CPU core model.
   - The RTL's CPU caches use the coherent hierarchy: an MSI L1D with buffered
     stores and probes, connected to the shared L2 coherence home.
     `L2_NUM_MSHR` sets its fill count, eight on X3, and `L2_PREFETCH` enables
     data and instruction stream prefetching into the home.
     The model's L1D follows the coherent L1D's controller, independent
     load hit path, request endpoints, stream look-ahead and store records,
     and its prefetcher
     follows the home's data prefetch agent (section 8). The L2 and L1I are
     generic line caches, so DDR forecasts need calibration against the
     coherent path.

4. **Optional RTL Observations**:
   - The model runs independently of RTL. Memory captures add seven observations
     under `PERF_COUNTERS`; default elaborations preserve the existing behavior.

---

## 2. Directory Structure

```
perf-modeling/
├── frost_perf_model.py          # Unified architectural model (CLI: run, memory-run, replay, explore, sweep, audit, selftest, report)
├── memory_workloads.py          # Address and dependency generators for the DDR benchmark kernels
├── board_workloads.py           # Loop bodies of the board memory benchmarks behind a board data set
├── capture_workloads.py         # Paired streams, dependent chases and row/bank access patterns
├── README.md                    # This document
├── docs/
│   ├── rtl_correlation_guide.md # Comprehensive guide for RTL correlation and trace capture
│   └── memory_residuals.md     # Memory residuals, probe evidence and every before/after error
├── calibration/
│   ├── trace_schema.json        # JSON Schema for cycle-accurate trace validation
│   ├── trace_contract.py        # Python validator enforcing the trace contract
│   └── ci_baseline.json         # Stored CoreMark figures and tolerance of the CI calibration check
├── tools/
│   ├── run_calibration.py       # Calibration tool: validates traces, compares metrics, generates calibration.json
│   ├── refresh_baseline.py      # Recaptures CoreMark and rewrites the figures in ci_baseline.json
│   ├── board_calibration.py     # Runs a board data set's benchmarks and records the model's residuals
│   ├── capture_home_lookup.py   # Captures shared lookup service from a selected RTL revision
│   ├── memory_service_calibration.py # Derives endpoint constraints from qualified captures
│   ├── residual_study.py        # Compares sourced constraints and diagnostic controls without fitting
│   ├── lookahead_validation.py  # Compares all ten historical copy/read/write/chase windows
│   ├── summarize_l1d_lookahead.py # Checks stream hint observations
│   ├── summarize_recall.py      # Checks recall ownership, local turns and home admission
│   └── sweep_memory.py          # Sweeps cache resources and physical-channel service with explicit configurations
├── rtl/
│   └── frost_perf_probe.sv      # Simulation-only Verilog event monitor mapping RTL handshakes to JSONL
├── tests/
│   └── test_trace_contract.py   # Automated unit tests for trace validation and ID roundtripping
├── traces/                      # Curated benchmark execution traces (head slices for rapid regression tests)
│   ├── coremark_head5k.jsonl
│   ├── tomasulo_perf_head5k.jsonl
│   └── ddr_mlp_head5k.jsonl
└── results/                     # Calibration evidence packages, reports, and sweep outputs
    ├── multi_benchmark_correlation_report.md # Correlation and wall-time findings across 3 benchmarks
    ├── FROST_perf_model_report.md            # Architectural configuration study and sweep report
    ├── coremark_optimization_report.md       # Design space exploration and bottleneck analysis
    ├── coremark_exploration.json             # CoreMark design-variant exploration behind the optimization report
    ├── frost_perf_selftest.json              # Model self-test verification artifact (14/14 checks pass)
    ├── frost_perf_rtl_alignment.json         # Static RTL alignment audit artifact
    ├── frost_perf_sweep.json                 # Baseline configuration parameter sweep
    ├── coremark/                             # Complete CoreMark RTL calibration evidence package
    │   ├── manifest.json                     # Git commit, toolchain, binary checksums, and timing
    │   ├── coremark_timed.jsonl              # 20 MB cycle-accurate JSONL execution trace
    │   ├── pipeline_counters.json            # Hardware-measured stall, dispatch, commit, and AXI counters
    │   ├── calibration.json                  # Model vs RTL correlation comparison record
    │   ├── model_coremark_output.json        # Model's CoreMark workload run, the calibration's --model-run input
    │   └── findings.md                       # Deep-dive bottleneck analysis and reproduction guide
    ├── coremark_bram_calibration/            # BRAM instruction replay calibration
    │   └── preservation.json                 # Exact before/after replay counters and source identities
    ├── l1d_lookahead/                        # First hint audit, workload and reference windows
    ├── l1d_lookahead_r2/                     # Recall/admission probes and full residual comparison
    ├── x3_copy_pair/                        # Qualified memory-service and DMA observations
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

The archived RTL results and model comparison below precede the hit-path extension. They cover three benchmarks under Verilator. CoreMark has a model IPC comparison; the other two captures validate event records:

| Benchmark | Workload Characteristic | Timed RTL Cycles | Retired Uops | Hardware RTL IPC | Calibrated Model IPC | Correlation Delta | Status |
|---|---|---:|---:|---:|---:|---:|:---:|
| **CoreMark** | General compute / integer pipeline | 239,452 | 234,317 | **0.9786** | **1.0045** | **+2.6%** | PASS (CRC verified) |
| **tomasulo_perf** | 14 directed microarchitecture benchmarks | 487,313 | 175,025 | **0.3592** | Not available | Not compared | PASS (14/14 sub-benchmarks) |
| **ddr_mlp_test** | Memory-level parallelism & AXI queueing | 94,010 | 30,427 | **0.3237** | Not available | Not compared | PASS |

### Wall-Time & Simulation Speed Comparison

These host-rate measurements are archived with the earlier implementation.
The current synthetic CoreMark fixture uses 7,288 cycles; its runtime depends
on the host and is not an RTL accuracy measurement.

| Benchmark / Model | Simulated Cycles | Wall-Clock Time | Simulated Cycles / Sec | Micro-Ops / Sec | Relative Speedup |
|---|---:|---:|---:|---:|---:|
| **CoreMark (Verilator RTL)** | 239,452 | 140.40 s | 1,705 cyc/s | 1,668 uop/s | **1.0x (Baseline)** |
| **tomasulo_perf (Verilator RTL)** | 487,313 | 277.67 s | 1,755 cyc/s | 630 uop/s | **1.0x (Baseline)** |
| **ddr_mlp_test (Verilator RTL)** | 94,010 | 56.63 s | 1,660 cyc/s | 537 uop/s | **1.0x (Baseline)** |
| **FROST Perf Model (Aggregate Trace Replay)** | Rejected | Not available | Not available | Not available | Not available |
| **FROST Perf Model (Analytical CoreMark)** | 9,286 | 0.142048 s | **65,372 cyc/s** | **65,667 uop/s** | **38.3x cycle-rate ratio** |

---

## 4. How to Extract Traces from Verilator RTL

Trace extraction is integrated into the FROST test infrastructure (`verif/cocotb_tests/calibration_trace.py`, called from the real-program bench in `verif/cocotb_tests/test_real_program.py`). Aggregate event output is limited to the timed region. The observers read signals without driving the RTL.

`FROST_INSTRUCTION_TRACE_PATH` additionally captures a separate compressed
instruction stream tied to the loaded binary. Its observer follows register
writes before the window to resolve data addresses. The
[instruction evidence contract](docs/instruction_capture.md) describes the
fields, prediction tiers, integrity checks, and CI capture policy.

### Step 1: Execute Simulation with Trace Capture

Run the benchmark using `./scripts/frost.py cocotb <benchmark>` with the calibration environment variables:

```bash
# Example: Capture CoreMark timed-region trace
FROST_CALIBRATION_TRACE_PATH=perf-modeling/results/coremark/coremark_timed.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=perf-modeling/results/coremark/pipeline_counters.json \
FROST_CALIBRATION_MANIFEST_PATH=perf-modeling/results/coremark/manifest.json \
FROST_INSTRUCTION_TRACE_PATH=perf-modeling/results/coremark/instructions.jsonl.gz \
FROST_GIT_COMMIT=$(git rev-parse HEAD) \
./scripts/frost.py cocotb coremark
```

CoreMark's window runs from the return of `start_time` to the entry of `stop_time`, which the capture finds in the program's `sw.S`, so it follows changes of the code layout. `FROST_CALIBRATION_START_PC` and `FROST_CALIBRATION_STOP_PC` override either end; for other programs they set the window, which is otherwise the whole run. Without `FROST_GIT_COMMIT`, the capture takes the commit from git. A relative path in a `FROST_CALIBRATION_*_PATH` variable starts at the repository root.

### Step 2: Validate the Trace and Run Correlation

Validate trace integrity against the schema contract and compute correlation metrics against the model:

```bash
python3 perf-modeling/tools/run_calibration.py \
    --trace perf-modeling/results/coremark/coremark_timed.jsonl \
    --out perf-modeling/results/coremark/calibration.json \
    --rtl-commit $(git rev-parse HEAD) \
    --model-run perf-modeling/results/coremark/model_coremark_output.json
```

---

## 5. Trace Format & Contract Specifications

Traces use line-delimited JSON (`JSONL`). The initial record is a `meta` header, followed by cycle-by-cycle events:

```json
{"cycle": 0, "event": "meta", "source": "frost_perf_probe", "rtl_commit": "411dee2224700a3d9d325a4f2df8bcbe83a9bed5", "clock_domain": "cpu", "memory_configuration": "axi_behavioral_memory"}
{"cycle": 29456, "event": "dispatch", "uops": 2, "source": "rob"}
{"cycle": 29456, "event": "retire", "uops": 2, "source": "rob"}
{"cycle": 29457, "event": "axi_request", "axi_id": 1, "address": 2147483712, "is_write": false, "bytes": 64, "source": "axi"}
{"cycle": 29487, "event": "axi_response", "axi_id": 1, "ok": true, "source": "axi"}
```

### Supported Trace Events

| Event | Mandatory Fields | RTL Source Signal / Handshake |
|---|---|---|
| `dispatch` | `cycle`, `uops` | `dbg_rob_alloc_valid` (ROB allocation of 1 or 2 uops) |
| `retire` | `cycle`, `uops` | `dbg_commit_valid` (ROB retirement of 1 or 2 uops) |
| `cache_request` | `cycle`, `cache`, `address`, `is_write`, `request_id` | L1I / L1D / L2 input request valid-and-ready |
| `cache_response` | `cycle`, `cache`, `request_id`, `ok` | Cache data/completion return |
| `mshr_allocate` | `cycle`, `cache`, `slot`, `line_address` | MSHR entry allocation on cache miss |
| `mshr_release` | `cycle`, `cache`, `slot` | MSHR entry release on fill completion |
| `axi_request` | `cycle`, `axi_id`, `address`, `is_write`, `bytes` | `o_axi_arvalid` / `o_axi_awvalid` (512-bit / 64B transfer) |
| `axi_response` | `cycle`, `axi_id`, `ok` | `i_axi_rvalid` / `i_axi_bvalid` |
| `backpressure` | `cycle`, `resource`, `reason` | Pipeline/dispatch stall (`dbg_dispatch_stall`, `dbg_pipeline_stall`) |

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
Evaluate 20+ microarchitectural design variants against a workload or replayed trace to pinpoint bottlenecks and rank optimizations:
```bash
python3 perf-modeling/frost_perf_model.py explore \
    --workload coremark \
    --out perf-modeling/results/coremark_exploration.json \
    --report perf-modeling/results/coremark_optimization_report.md
```

### 4. Configuration Parameter Sweep
Run comprehensive parameter sensitivity sweeps across multiple workloads:
```bash
python3 perf-modeling/frost_perf_model.py sweep \
    --out perf-modeling/results/frost_perf_sweep.json

python3 perf-modeling/frost_perf_model.py report \
    --sweep perf-modeling/results/frost_perf_sweep.json \
    --out perf-modeling/results/FROST_perf_model_report.md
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
   *Expected output: Emits source-grounded alignment table citing specific `hw/rtl/` files and line ranges for all baseline parameters.*

4. **Verify Synthesizable RTL Isolation**:
   ```bash
   git diff hw/rtl/
   ```
   *Expected output: Completely empty. No synthesizable RTL files are modified.*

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
validates both contracts and their common binary, run and window identity,
requires equal retirement counts, and checks current replay IPC within 10%
of measured RTL IPC. Required dispatch, retirement and AXI events and the
pipeline counter cross-check remain in place. The baseline retains its
measured ten-cycle dependent local-BRAM load path and production 512-entry L0.
Two cycles occupy the local port; eight account for the remaining pipeline stages. Pass or fail,
the check prints current and stored figures and deltas. To check a local capture:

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

- **Modifying Core Parameters**: Adjust `ModelConfig` in `frost_perf_model.py` (`rob_depth`, `mem_rs_depth`, `int_rs_depth`, `lq_depth`, `sq_depth`, `l0_cache_depth`, `l1d_mshrs`, `l2_mshrs`, etc.).
- **Modifying SoC / Interconnect**: Adjust `SocConfig` in `frost_perf_model.py` (`ddr_capacity_bytes`, `local_bram_latency`, address decode boundaries) or plug in a custom `SocTopPort` implementation.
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
| L0 data entries | 256 dwords |
| L1I / L1D / L2 capacity | 16 KiB / 128 KiB / 2 MiB |
| Cache associativity | 4 ways |
| L1 / L2 line bytes | 32 / 64 |
| L1D request endpoints / L2 miss slots | 8 / 8 |
| L1D stream look-ahead endpoints / window / hints issued | 2 / 8 sectors / on (registered, validation incomplete) |
| L1D store records / read slots | 4 / 8 |
| L1D / L2 writeback slots | 2 / 2 |
| L2 waiter seats per miss | 2 |
| L2 prefetch streams / identities / distance | 4 / 3 / 8 lines |
| L1D / L2 internal ID bits | 4 / 5 |
| CPU / DDR AXI ID bits | 6 / 5 |
| AXI outstanding transaction limit | 32 |

`cpu_top` passes eight L2 fills (`L2_NUM_MSHR`), as does the model, and a 512-entry L0 with Normal read caching; the model keeps 256 L0 entries, and a configuration file states the RTL's values, as the board data set does for its fills.

`configs/vcu118_l2_4mib.json` selects the VCU118's 4 MiB L2 through
`--config-file`. It overrides capacity only; the remaining settings retain
the model defaults and do not calibrate the VCU118's memory latency.

Caches reserve a victim way while a fill is pending. Same-line requests share a bounded miss record. The coherent L1D sends GetS/GetM first, then freezes a modified victim during grant installation after the acquisition response. Only endpoint 0 reserves writeback credit at acquisition, including upgrades and clean victims. A head store that finds no credit pays only for its initial lookup and sets a pending-miss flag; it yields the controller until a slot frees, allowing younger store look-ahead acquisitions. Nonzero endpoints acquire without that credit and wait for a free slot before starting GrantOp; a dirty victim takes the slot then. PutM retains the victim address and slot until acknowledgement. Endpoint 0 also retains its reserved credit through installation if PutM acknowledges sooner, and releases unused credit at installation. The home overlaps the replacement read with recalls, then sends a dirty victim after Detach. L1D victims remain visible to probes and the hit port until installation. Ordinary controller reads still exclude reserved ways, an earlier exclusion than in RTL. Cache responses are pipelined at one per cycle after their configured latency.

MEM_RS frees an entry when it issues one load or store per cycle (`reservation_station.sv`), and the LQ frees an entry when its result reaches the CDB stage (`load_queue.sv`). An ordinary store is done at issue and retires without waiting for memory. A committed store keeps its SQ entry until it drains: cached stores launch one at a time, at most every `store_drain_cycles`, into the L1D's store records, and the L1D's acknowledgement a cycle later frees the entry (`store_queue.sv`). The SQ is full while the records are, so SQ depth and the records' installation rate set a store stream's throughput.

The L1D follows `coherence_l1d.sv` with `l1d_hit_path=true` by default. Eight `l1d_read_slots` accept at most one new load per cycle, independently of the controller. A load is offered once to the hit port in the following cycle; it samples a tag copy and every way's data together, completes a hit's read slot four cycles after arrival, and uses the normal serialized response port. The port refuses active probe service, a controller data-bank claim, a same-set array update, or a sector held by buffered stores or frozen writebacks. A refused offer falls back to the controller. The path can answer hits while a miss or store occupies the controller. A hit-port replacement touch yields to an array replacement write, even to another set. `l1d_request_cycles=1` covers MEM_RS launch to L1D arrival, `l1d_response_cycles=2` covers a ready slot to the read response, and `l1d_return_cycles=2` covers the response to the CDB. Thus a dependent cached hit takes nine launch-to-launch cycles, including the four-cycle hit path. These stages apply to cached loads only; BRAM and L0 bypass them.

One controller still serves one operation at a time: in its Idle priority, an offered probe, a grant's installation, the head store, a lent store endpoint, a load, then stream look-ahead, subject to credited read turns. A read selected while the hit path holds it, including a stage-3 hit, uses a tags-only shadow lookup: it neither reads data nor touches replacement state, and answers nothing if either path hits. A double miss uses that lookup to enter the miss path; a shadow whose tags alone hit leaves its read pending for a later normal lookup. A lookup holds the controller for `l1_tag_cycles + 3` cycles (Idle, Lookup, the tag read and the reply), a hit for `l1_data_cycles` more, an acquisition for one more, and an installation or store update for `l1_write_cycles + 2` beyond the lookup; a dirty victim adds its data read and the freeze. `l1d_mshrs` request endpoints carry acquisitions: endpoint 0 the head store's GetM, the others load misses, the lowest free one first. A demand grant answers its load in its lookup cycle; loads that attached to the endpoint look up again after the installation, one of them ahead of the next grant. The hit port sees an installed tag/data image on the array write edge, while the way remains reserved through the controller's update wait. Each endpoint stays live until U, `coherence_release_cycles` after installation. Up to four store records hold committed stores; only the youngest unsealed record combines another store to its sector, a record seals at its head's lookup, and every record installs at the head, with one load endpoint lent to a younger record's GetM. A read of a sector with a buffered store waits. `l1d_hit_path=false` disables the hit port while retaining independent read slots and circular controller selection. Invalidating probes, atomics and maintenance are still outside the workload model.

Stream look-ahead follows `coherence_read_stream.sv`. Three adjacent first-lookup demand sector misses confirm a stream; nonadjacent misses replace it. Confirmed streams advance on adjacent hits as well. The cursor stays within eight sectors of the frontier and its 4 KiB page. A registered hint buffer consumes and checks ownership while the controller is busy, then competes at the lowest Idle priority. LookupWait and Acquire recheck eligibility. The historical PrefetchOp reads tags and data before deciding; newer `PREFETCH_PORT` behavior is outside this reconstruction. Hints use the highest `l1d_lookahead_endpoints` load endpoints (2 with at least four endpoints, 1 with three), with ownership held through U; demands may use every load endpoint. Read slots are captured independently of the hit port and selected in circular order, including released attached reads. The default now enables these hints; `l1d_lookahead_hints=false` is an ablation. The [residual audit](docs/memory_residuals.md) confirms this mechanism with an L1D-side probe at `699b7068`, but also records failed accuracy checks. This default is not an accepted throughput calibration.

Replacement recalls now enter the L1D as offered ProbeRead operations. They exclude local controller selection through accepted R and then credit eligible local work for one turn; four consecutive probes can credit a pending read. Any offered probe also cancels a hint at LookupWait or Acquire. Ownership is sampled through the lookup-conflict register. The home reserves a writeback slot for every valid victim, sends both sector probes, and releases a clean slot only after both replies and its row read complete at Detach. A dirty slot remains owned until the write response. Memory reads overlap these recalls. These mechanisms are source-derived; the remaining scheduling abstractions and failed accuracy gates are listed in the residual audit.

The L2 prefetcher follows the home's data prefetch agent (`coherence_prefetch_agent.sv`, `l2_stream_prefetcher.sv`). Its four-entry stream table trains on every ordinary L1D request the L2 accepts, hits included, confirms a stream on two consecutive lines, and requests up to `l2_prefetch_distance` lines after its last line, never past the page. GetMZero does not train it. A request loads only while more than a quarter of the L2 miss slots are free and one of `l2_prefetch_inflight` identities is free; the home answers it after one lookup, and its identity returns through the modeled minimum result/G/C/U stages while any fill continues. The home fills only when two ways of the set are available and, for a valid victim, every writeback slot is free; otherwise, or for an in-flight line, the prefetch does nothing. A resident prefetch touches replacement state without fetching data. The instruction prefetch table is not modeled. The optional `CoherentDma` capture adapter pauses new offer loading through seven idle home edges; observations and already registered offers continue. Its DMA buffers must be disjoint from CPU buffers.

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

`l2_clock_cycles` sets the home period in CPU cycles (one by default). D acceptance trains the stream through two registers, before its tag decision. The table advances every matching entry from the same old register image used for request loading. Request and endpoint/D-arbiter stages precede the home lookup; minimum result/G/C/U stages retain prefetch identities after the decision. `l2_lookup_interval_cycles=null` and `l2_prefetch_room_delay_cycles=null` select five home cycles per lookup and one home cycle for sampled room; explicit CPU-cycle overrides remain available. The live allocation check protects reserved fills. Full completion and channel arbitration, completion way pins, and the conservative Select-to-Reply fill-room register remain approximations.

Replacement follows the tree-PLRU walk in `frost_cache.sv`. An invalid unreserved way takes priority; otherwise the walk avoids reserved subtrees. Hits update the tree. An allocation updates it unless bimodal insertion is enabled and the low five bits of the free-running insertion LFSR are nonzero. The LFSR starts at `0xACE1` and uses the RTL's feedback taps. The model samples it at its allocation decision, not at fill completion. `l1d_bimodal_insert` defaults to true; `l2_bimodal_insert` defaults to false. Tag-stage timing is an abstraction, so the insertion phase is not calibrated cycle by cycle to RTL. The model still uses this tree-PLRU policy with 1-in-32 bimodal insertion for all caches, whereas the coherent L1D RTL (`coherence_array.sv` with `BIMODAL_INSERT && WAYS > 1`) uses 1-bit per-way NRU with 1/128 bimodal insertion.

The `699b7068` validation reference still uses tree-PLRU and 1-in-32 insertion. The newer replacement policy therefore does not explain errors against that reference.

`early_load_wakeup` lets an accepted, nonfaulting load wake a dependent memory operation one modeled cycle before its registered memory wakeup. It requires an idle registered CDB lane and supplies at most one early token per cycle, following `mem_wakeup_merge.sv`. Integer consumers use the ordinary dependency path. The model omits uncached-store completion arbitration and speculative recovery.

`axi_id_pool_size` limits the total outstanding AXI transactions. Read and write transactions share this ownership pool. `axi_id_bits` sets the DDR port width and must cover `l2_id_bits`. The bridge carries each internal cache ID unchanged, as `line_port_axi_bridge.sv` does, and releases it on its response, including an error response. It does not renumber IDs. Cache slot counts and internal ID widths are separate fields. Widths beyond the production defaults describe architectural experiments and require corresponding RTL changes.

## 9. Configurable memory controllers

`DdrConfig(controller="behavioral")` selects the default single-channel endpoint. Its read and write queues are independent, and each has `max(num_slots, l2_mshrs, l2_wb_slots, 8)` entries. It models the configurable delay, LFSR jitter, and cross-ID completion reordering of `axi_behavioral_memory.sv`.

`DdrConfig(controller="interleaved")` selects physical channels with address interleaving. `channels` sets their count, and `interleave_bytes` sets the stripe size. The channel is `(DDR_offset // interleave_bytes) % channels`. Each channel has `num_slots` read entries and `num_slots` write entries, independently of the cache resources. Reads and writes share one line of service every `cycles_per_line` core cycles after `latency_cycles` has elapsed. Jitter and reordering use the same controls as the behavioral endpoint.

The shared AXI return port carries at most one read response and one write response per cycle across all physical channels. A second physical channel can increase aggregate service bandwidth only within this port limit. The interleaved controller has no bank, row, refresh, or bus-turnaround model. Its service rate is an explicit experiment input, not a board measurement.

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
without that candidate's cache, home and workload settings. Neither this
profile nor full-line stores are adopted as defaults while accuracy gates fail. The historical profile remains unchanged:
U08 is **-18.92%**, sequential read **-4.60%**, with three failed RTL cycle
comparisons and four failed regression budgets. The
[current audit](docs/memory_residuals.md) records the measured constraints,
all residuals, and the reasons calibration remains blocked.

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

The replay still packs fixed eight-byte windows. It does not model the RTL's
short window at a fetch line's last word or the following four-byte step,
so use RTL measurements to assess the gain from odd-word entry realignment.

Recorded F0, PD direction/backing/ITTAGE, and execution decisions determine
when the correct-path successor can be fetched. Execution recovery waits for
the branch's dependencies and the RTL stage-2/registered-recovery path. The replay does
not execute wrong-path instructions or model their cache pollution. It starts
with empty pipeline and data-cache state at the window boundary. These limits
remain visible in the residual; the comparison does not establish exact
cycle equivalence or DDR fetch accuracy.

The real dependency stream also requires scalar execution stages absent from
the pressure generators: a combinational ALU plus registered RS stage 2 takes
two selection-to-wakeup cycles, full-width multiply takes eight, and word or
carry-less multiply takes five (including the registered CDB edge). Resident L0 dependent loads take three cycles,
as measured by the directed chase. Synthetic workloads retain their existing
abstract execution settings. A completed producer still live in the ROB needs
registered operand repair when its consumer dispatches: selection waits until
the second cycle after dispatch. A resident consumer can still issue on a live
CDB broadcast, and a retired producer supplies the register-file value directly.
Branches use integer issue port 0; port 1 accepts only non-branches in the
lowest eight INT_RS slots. Conditional branches bypass CDB, JAL has no station,
and multiply uses its own four-entry station. Entries release at issue;
dispatch admits a complete bundle using registered resource availability.
Replay rejects operand-dependent division until
that service is implemented. The [calibration evidence](docs/frontend_calibration.md)
records the before/after comparison and source references; tolerance remains 10%.

`memory_workloads.py` supplies the three timed bodies of `ddr_mlp_test` and all nine `ddr_bench` kernels. It preserves their data addresses, strides, address-generator seeds, record sectors, accumulator chains, copy dependencies, and serialized chase dependencies. Arithmetic and loop-control operations are representative, not a compiled instruction trace. The MLP ring is prepared and evicted before the modeled region. DDR bench data is zero, matching the behavioral memory's initial contents. Setup, eviction, profiling, UART, and verification are outside the modeled region.

`memory-run` starts with cold data and warm instruction fetches. `--scale-shift` applies the DDR bench's size divisor and defaults to 4. `--mlp-lines` defaults to 512. `--passes` repeats a body while sharing cache contents. A production-cache RTL comparison of the MLP bodies requires an eviction sequence that reaches those caches' capacity or conflicting sets.

`--config-file` on `run` and `memory-run` reads a JSON object with `ModelConfig` fields and nested `ddr` and `soc` objects. Omitted fields use their defaults. For example, `{"axi_id_pool_size": 8, "ddr": {"controller": "interleaved", "channels": 2, "cycles_per_line": 4}}` selects two physical channels with a shared eight-transaction AXI limit.

The generic `replay` command accepts JSONL records with `kind`, `fetch_address` or `pc`, `data_address`, `depends_on`, and `mispredict`, or CSV records with the equivalent fields. The supported kinds are `alu`, `branch`, `load`, and `store`. IDs are consecutive from zero, and dependencies refer to earlier IDs. Memory operations require a data address. IDs and addresses accept integers or integer strings, including hexadecimal strings. Floating-point numbers and booleans are rejected. Zero addresses are preserved. Unknown kinds, forward dependencies, malformed records, and aggregate calibration events are rejected.

Calibration events contain dispatch and retirement counts and AXI handshakes. They do not contain an architectural instruction stream or its dependencies. They are suitable for trace validation and observed counters, not for reconstructing a program's cache accesses. The stored Tomasulo and DDR MLP calibration files contain observed trace totals and no model comparison. The [correlation guide](docs/rtl_correlation_guide.md) describes capture and comparison.

## 11. Model experiment commands

Run Python commands in the repository's `frost` Docker image. Store experimental measurements and generated reports outside versioned documentation.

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

## 12. Model tests and calibration scope

The Fast Python Tests job collects `tests/test_perf*.py`, including the look-ahead observer checks, plus `tests/test_instruction_trace.py` and `tests/test_calibration_trace.py`. They cover model invariants, deterministic results, trace contracts, calibration checks, memory channel service, AXI ownership, kernel addresses and dependencies, and controller saturation. The JSON files under `results/` are regression fixtures, not independent RTL validation.

```bash
./scripts/frost.py run pytest tests/test_perf*.py tests/test_instruction_trace.py \
    tests/test_calibration_trace.py -q -p no:cacheprovider
```

A model change that alters the stored results regenerates the corresponding JSON files with `run`, `explore`, `sweep`, `selftest`, and `audit`. The CoreMark fixture uses seed 11 and the default configuration. The exploration and sweep fixtures use their command defaults. Wall-clock fields are excluded from regression comparisons.

The report renderers reproduce `results/FROST_perf_model_report.md` and `results/coremark_optimization_report.md` from the corresponding sweep and exploration results. The model tests compare both documents with that output.

CI captures the BRAM CoreMark timed region and its separate compressed
instruction stream in the same simulation. The comparator verifies matching
binary hashes, RTL commit, run, memory tier, window, and retirement count
before accepting the replay's IPC. Missing instruction evidence fails the
comparison. `calibration/ci_baseline.json` retains the measured figures and
stream identity with a 10% tolerance. `tools/refresh_baseline.py` recaptures
and compares before updating any figures. A passing check calibrates only
this workload and BRAM configuration.

For the current 226,801-instruction capture, RTL takes 200,797 cycles
(IPC 1.1295) and replay takes 190,556 cycles (IPC 1.1902), a +5.37% IPC gap.
The reviewed implementation was +9.78% on its previous capture.
The former 3,128-operation synthetic BRAM workload missed this RTL by -13.71%.
The separate synthetic `coremark` workload remains in the DDR sweeps.

```bash
python3 perf-modeling/tools/run_calibration.py \
    --trace tests/calibration/coremark.jsonl \
    --instructions tests/calibration/coremark_instructions.jsonl.gz \
    --counters tests/calibration/coremark_counters.json \
    --manifest tests/calibration/coremark_manifest.json \
    --baseline perf-modeling/calibration/ci_baseline.json \
    --rtl-commit <capture-commit> --out tests/calibration/coremark_calibration.json
python3 perf-modeling/frost_perf_model.py run --workload coremark_bram \
    --instruction-trace tests/calibration/coremark_instructions.jsonl.gz \
    --config-file /tmp/ci-replay-config.json --out /tmp/coremark_replay.json
```

The standalone replay config equivalent to CI is
`{"soc":{"local_turnaround_cycles":1},"local_load_pipeline_cycles":8,"l0_cache_depth":512}`. CI captures
predictions anew as RTL changes; a standalone stream retains its recorded
predictor behavior. The generic instruction replay and synthetic sweeps do
not acquire this calibration automatically.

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

The L1D calibration capture of BRAM CoreMark contains 223,556 ticks with
matching CRCs; its timed window is 223,549 cycles and 226,801 retired
micro-ops. This capture predates slot-2 tagged direction overrides in PD.
The CI model workload contains 3,219 cycles and 3,128 retired micro-ops (IPC
0.9717), within 4.22% of that capture's RTL IPC; these are historical figures preceding the binary-bound replay calibration.

## 13. Board calibration data sets

A board data set records benchmarks measured on hardware, with the platform's model configuration. `tools/board_calibration.py` runs each benchmark's loop body from `board_workloads.py`, starting with every cache full of unrelated lines (modified ones behind store streams), measures the steady state once the body's warm-up share has retired, and writes each figure, the model's, and their residual to the set's `calibration.json`. Points marked `fit` supplied the original latency calibration; their error can drift after implementation corrections. `--fit` searches those latencies again, and `--set FIELD=JSON` overrides a configuration field for a sensitivity study. The residual study never calls the fitter.

```bash
./scripts/frost.py run python3 perf-modeling/tools/board_calibration.py \
    --data-set perf-modeling/results/vcu118_sync10i \
    --out perf-modeling/results/vcu118_sync10i/calibration.json
```

The data set predates the L1D hit path. Its configuration explicitly disables that path and retains the earlier cached-load stages (`l1d_request_cycles=0`, `l1d_response_cycles=1`, `l1d_return_cycles=0`) for the controller-only comparison below; these figures do not calibrate the current hit path. The predictions include the corrected post-grant victim writeback order and home-clock prefetch cadence.

`results/vcu118_sync10i/` is an archived platform dataset that records its revision, platform configuration, and raw benchmark measurement references in `manifest.json` (with parsed measurements in `measurements.json`), using the 2:1 CPU-to-SoC clock relationship under Linux. Its model configuration (`model_config.json`) models the RTL's eight home fills, sets `l2_clock_cycles=2` for the prefetch agent, scales the home's tag stage and C-to-U interval by the CPU/home ratio, and retains the dataset's archived `l2_data_cycles` and `ddr.latency_cycles` parameters (with the DDR parameter reflecting unmodeled page-walk overhead because the model has no page walker).

| Benchmark | Board | Model | Residual | Role |
|---|---:|---:|---:|---|
| Sequential 8-byte read | 132.2 MB/s | 126.1 MB/s | -4.60% | prediction |
| Stride 16 B | 209.4 MB/s | 192.2 MB/s | -8.23% | prediction |
| Stride 32 B | 327.5 MB/s | 266.4 MB/s | -18.64% | prediction |
| Stride 64 B | 518.1 MB/s | 429.6 MB/s | -17.08% | prediction |
| Stride 128 B | 1108.0 MB/s | 918.7 MB/s | -17.08% | prediction |
| Sequential 8-byte write | 97.7 MB/s | 65.3 MB/s | -33.20% | prediction |
| memcpy | 172.3 MB/s | 139.7 MB/s | -18.92% | prediction |
| memset | 97.6 MB/s | 65.3 MB/s | -33.14% | prediction |
| DRAM chase | 818.6 ns | 880.2 ns | +7.53% | fit |
| L2 chain | 181.9 ns | 184.5 ns | +1.44% | fit |

The L1D and home probes at `699b7068` establish global hint exclusion during replacement probes and reply-driven clean-victim slot ownership. The default represents those rules, local-service credits and registered home admission/training. **Round-six acceptance remains blocked.** The optional full-line path reproduces the measured cold-write traffic; full-line and constrained DDR experiments are independently selectable. The default is unchanged. A new replay of 43,019 recorded copy instructions removes 2,342 cycles, only 4.72% of the newer isolated copy window's model excess, leaving 47,225 cycles and a traffic discrepancy. It does not identify causal shares of historical U08's 34.67831 excess cycles per line. The [attribution audit](results/memory_service_r6/gap_audit.md), [residual audit](docs/memory_residuals.md) and [complete candidate comparisons](results/memory_service_r6/acceptance.md) preserve all failures. Unchanged failures do not meet the requested all-pass landing condition.

Sequential read remains -4.60% and memcpy -18.92%. Three RTL comparisons still exceed 5%, and stride-64, write, memset and DRAM-chase agreement still exceed the regression budget. Full home/controller arbitration, early primary forwarding, the separate W/WA path and late L1D victim selection remain incomplete. Five home cycles of lookup occupancy and one home cycle of sampled room remain defaults; historical fitted latencies remain unchanged. Treating the historical 148-cycle fit as literal service still gives a conservative 883.8 ns/load floor, beyond the 861.1 ns regression ceiling. The new bare-metal capture has different RTL and clocks and cannot isolate that historical fit's page-walk contribution. The independent acquisition requirement is satisfied; implementation and validation remain open. BRAM CoreMark remains 190,556 cycles within its unchanged 10% IPC tolerance.

```bash
./scripts/frost.py run python3 perf-modeling/tools/residual_study.py \
    --data-set perf-modeling/results/vcu118_sync10i \
    --out /tmp/residual_study.json
./scripts/frost.py run python3 perf-modeling/tools/capture_home_lookup.py \
    --rtl-commit 699b7068 --expected-interval 5 --out /tmp/home_lookup.json
```


### Open items

- U08 remains open: -18.92% before and after R6, 139.7 against 172.3 MB/s. Matching the measured integer-copy target instead of libc removes only 0.69308 of 34.67831 excess cycles/line. Home, hint/controller, instruction and translation shares remain unidentified; neither historical noise nor a transfer from the newer capture is measured. The full-line option retains the verified 1/8,192 cold-write read count, but that protocol is absent from the historical target. Sequential read stays -4.60%. See the [residual audit](docs/memory_residuals.md).
- U04 is unchanged in R6. It has an optional coherent DMA replay and prefetch pause, with mandatory absent-sector probes confirmed in simulation. Periodic captures pause for 8.68–9.46% of the cycle bracket, with up to 8.28% read slowdown. The candidate predicts +0.43% / -0.10% for the two periodic-read halves versus +8.20% / +8.28% measured; both ratio gates fail. The [pair comparisons](results/memory_service_r5/acceptance.md#pair-and-dma-ratios) retain failures; neither transport approximations nor these schedules establish Ethernet duty.
- U07 is unchanged in R6 and has an independently selectable experimental service profile. The fixed-latency reference has zero samples above mode + 20 cycles versus a measured 2.21%; the candidate endpoint histogram measures a different interval and cannot close that gap. Read/write means are 41.717/29.635 versus targets 41.010/28.973, outside the half-cycle fit gate; the one-bank penalty is zero versus 1.022 cycles/load measured. Complete command scheduling, refresh policy and bus-direction validation remain open.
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
workload. Qualification requires a whole-interrupt window bound below 0.5%
and a bound per complete interrupt period at most 0.4%, reserving 20% for
service variation across L38/L80/L160. See the program README for the measured
reason for this schedule; it is not a fitted service parameter.
The periodic executable now reports a firmware deadline-to-resume bound in
`CAPTURE_DUTY`. Its checkpoints and accounting are included in the measured
workload. Earlier executables with only `isr_cycles` cannot establish native
whole-interrupt duty. Repetition groups separate the observation methods.
`tools/memory_service_replay.py` executes these schedules with the optional
`CoherentDma` adapter, including mandatory probes for absent L1D sectors and
home pins through C/U. It rejects CPU/DMA buffer sharing, whose invalidation
and dirty snapshots are not implemented. It assumes a clean CPU admission cut
for disjoint buffers; that integrated path is not established by the component
probe. The scalar arithmetic is representative; sampled refresh work also omits
CSR brackets and histogram updates. Replay the captured executable for
instruction-exact comparisons. Accepted endpoint means alone do not validate
these CPU or home approximations.

`DdrConfig.write_latency_cycles` independently selects the behavioral
controller's write-response service. `None`, the default, uses
`latency_cycles` and preserves existing configurations. Neither field is
fitted by these workload generators. Full-line and DMA rule tests pass, but
their end-to-end accuracy remains subject to the recorded acceptance gates.
