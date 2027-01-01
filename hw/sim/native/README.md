# Native RTL Simulation

`hw/sim/native` compiles the full `frost` SystemVerilog SoC from
[`hw/rtl/frost.f`](../../rtl/frost.f) into a standalone C++ Verilator executable
(`frost-native`) with no Python or VPI layer in the simulation loop.
Every simulated clock cycle evaluates the hardware model in software, so RTL
simulation runs far slower than the hardware.

`frost-native` instantiates `frost` with the default parameters of
[`tests/Makefile`](../../../tests/Makefile): the two-wide out-of-order RV64GCB
processor, instruction and data MMUs, L0 load-queue cache, coherent L1
instruction and data caches, shared L2 coherence home, 256 KiB of on-chip BRAM,
behavioral AXI memory model, UART, CLINT timer, APLIC and IMSIC interrupt
controllers, memory error unit, and 10 Gigabit Ethernet subsystem.
[`main.cpp`](main.cpp) initializes the idle ports and reset synchronizers to
match `prepare_program_start` in
[`verif/cocotb_tests/test_real_program.py`](../../../verif/cocotb_tests/test_real_program.py),
loads the compiled `sw.mem`, `sw64.mem`, and `sw_ddr.mem` images at time zero
through the RTL `$readmemh` blocks, drives the clocks and cold-reset sequence,
and writes UART bytes to standard output as the CPU produces them.

[`frost_native.vlt`](frost_native.vlt) exposes only the internal signals that
[`main.cpp`](main.cpp) accesses: the CPU UART write strobe and byte, three
reset-synchronizer registers, the reorder buffer's retirement-log file
descriptor, NIC access and reset signals, four read-only activity signals for `--stats`, and two read-only
reorder-buffer head PC signals for `--regions` (below).
Keeping the rest of the hierarchy internal lets Verilator inline and partition
combinational and sequential logic across C++ translation units without VPI
signal tables.

On full CI runs, `test-native` builds the native runner with `g++`
(`FROST_NATIVE_CXX=g++`) and compares BRAM and DDR `hello_world` and BRAM
CoreMark against live unseeded `clang++` cocotb runs of this tree. It compares
the three staged memory images by SHA-256, the measured cycle total, CoreMark
ticks and each byte written by the CPU in Run 1. It also checks the program's
verdict and summary. These checks do not compare individual retirements or
establish when the last serial bit left the TX pin. `test-demo-image` builds
and runs the packaged demo container. The full local suite adds DDR CoreMark
and cached-tier `hello_world` checkpoint replay with both BRAM and DDR images. See
[Verification and Portability](#verification-and-portability).

Both [`tests/Makefile`](../../../tests/Makefile) (`TOPLEVEL=frost`) and
`hw/sim/native/Makefile` (`ASSERTIONS=1`, the default) build
[`hw/sim/sim_assertions.cpp`](../sim_assertions.cpp) with
`--assert +define+FROST_SIM_ASSERTIONS`. Cocotb uses `+verilator+noassert`
at startup and enables assertions after the driven cold reset. The native
runner disables assertions before model construction. On a cold start it arms
assertions after the 18th rising edge of `i_clk` (zero-based edge 17). That is
the fifth `i_clk_div4` rise overall and the third after power-on reset releases.
In the native runner, either `--no-assert` or `+verilator+noassert` keeps
assertions disabled.

Both full-chip builds use `+define+FROST_DDR_SOC` to bind
[`ddr_line_monitor.sv`](../ddr_line_monitor.sv) to `soc_top`. It checks
the complete DDR requests, including WLAST, AxSIZE and AxBURST, before
the memory model discards those signals.

Both Makefiles also run
[`hw/sim/fix_verilator_mtask_ids.py`](../fix_verilator_mtask_ids.py) after
verilation on multithreaded builds to shift every 0-based `*_mtaskK` graph's
`Verilated::mtaskId(K)` calls up by one to 1-based IDs (`K + 1`), keeping
`mtask0` out of the sentinel `0` ("outside any mtask") in
`VerilatedThreadMsgQueue::post()`. `frost-native` itself is unaffected by the
`$stop` deadlock because [`main.cpp`](main.cpp) sets
`VerilatedContext::fatalOnError(false)`, so `vl_stop()` never calls
`vl_fatal()`, `runExitCallbacks()`, or `threadPoolShutdown()`;
`hw/sim/native/Makefile` still runs the pass so both multithreaded flows treat
`mtask0` uniformly and remain safe if that setting changes.

Remaining build and runtime differences from [`tests/Makefile`](../../../tests/Makefile)
and [`tests/test_run_cocotb.py`](../../../tests/test_run_cocotb.py) for the
`frost` top level:

- `hw/sim/native/Makefile` builds a C++ executable (`--cc`, `--exe`, `--MMD`,
  `-o frost-native`, linking `main.cpp` alongside `hw/sim/sim_assertions.cpp`)
  with selective signal visibility in [`frost_native.vlt`](frost_native.vlt)
  and retirement-trace support compiled in, whereas `tests/Makefile` builds
  `--vpi -o Vtop` with `verilator.cpp`, `hw/sim/sim_assertions.cpp`,
  `-lcocotbvpi_verilator`, `+define+FROST_NO_RETIRE_TRACE` (unless
  `FROST_RETIRE_TRACE=1`), and
  [`frost_cocotb_visibility.vlt`](../frost_cocotb_visibility.vlt) plus
  `-fico-change-detect` (or `--public-flat-rw` when toggle coverage, the
  hang probe, or `FROST_FULL_VISIBILITY=1` is selected).
- `hw/sim/native/Makefile` passes `-O3` to Verilator, whereas `tests/Makefile`
  leaves Verilator at its default HDL optimization level.
- `hw/sim/native/Makefile` passes `--threads $(THREADS)` and adds
  `-Wno-UNOPTTHREADS` when `THREADS` exceeds one. In `tests/Makefile`,
  selective-visibility `frost` builds without waveforms or coverage cap
  `FROST_VERILATOR_THREADS` at `NUMBER_OF_CPU_CORES` and the available CPUs.
  This Makefile passes both flags when the effective count exceeds one.
  With `WAVES=1` or `FROST_COVERAGE=1` it uses one simulation thread.
- `ASSERTIONS=1` (the default) matches `tests/Makefile` by passing
  `--assert +define+FROST_SIM_ASSERTIONS`; setting `ASSERTIONS=0` omits both
  flags and leaves runtime assertions disabled for the whole run, whereas
  `tests/Makefile` always compiles `TOPLEVEL=frost` with them and passes
  `+verilator+noassert` in `COCOTB_PLUSARGS` for initial startup.
- When `SAVABLE=1`, `hw/sim/native/Makefile` passes `--savable` and includes
  [`checkpoint_serializers.h`](checkpoint_serializers.h) with `-FI`. The
  header supplies the stream operators Verilator 5.054 needs for queues
  and wide elements. Checkpoints preserve pending AXI monitor transactions
  and the bridge checker's optional sparse memory history.
- `hw/sim/native/Makefile` defaults to `clang++` when it is on `PATH` and falls
  back to `g++` otherwise. `FROST_NATIVE_CXX=g++` is the portable rollback
  across `scripts/frost.py` and `make`; direct command-line `make CXX=g++`
  overrides an inherited `FROST_NATIVE_CXX` (unless a non-empty
  `FROST_NATIVE_CXX` is also passed on the command line), while environment
  `CXX=g++` applies when `FROST_NATIVE_CXX` is unset or empty and is not
  forwarded by `scripts/frost.py`. It passes `-CFLAGS` (`-march=native`, or
  `-march=x86-64` when `PORTABLE=1`, `-std=c++17`, `-DFROST_COMPILED_THREADS`,
  assertion/savable defines, and under Clang `-Wno-unknown-warning-option
  -Wno-parentheses-equality`), preserves `-Wall -Wextra` alongside Verilator's
  warning-option set strictly on `main.o` and `sim_assertions.o` (with
  Verilator's include paths rewritten to `-isystem`), compiles `Vtop.mk` with
  `OPT_FAST=-O3`, `OPT_SLOW=-O0`, and `OPT_GLOBAL=-O2` (plus Clang's
  `-include-pch` and `.gch` PCH settings when using Clang), and links
  `libstdc++`, `libgcc`, and `libatomic` statically when `STATIC_RUNTIME=1`.
- One `frost-native` elaboration uses the `tests/Makefile` default parameters
  across applications, whereas the `hello_world` entry in
  `tests/test_run_cocotb.py` passes `-GCLK_FREQ_HZ=3686400` to check serial TX
  pin timing.
- `frost-native` loads `sw.mem`, `sw64.mem`, and `sw_ddr.mem` at time zero via
  the RTL `$readmemh` initial blocks. It asserts `i_power_on_rst` after main
  rising edge 0, clears it after edge 7 and raises `i_rst_n` after edge 19.
  On a warm boot the first rise schedules assertion of `i_rst_n`. The next
  20 rises sample it low. The divided clock runs continuously across boots.
  Program boots hold the external `i_ddr_axi_rst_n` high. The behavioral
  DDR model uses system reset.
  When built with `RANDOM_START=1`, [`frost_native_random_start.vlt`](frost_native_random_start.vlt)
  exposes `tdp_bram_dc_byte_en.sim_load_image` and
  `axi_behavioral_memory.sim_load_image` so [`main.cpp`](main.cpp) reloads
  `sw64.mem` and `sw_ddr.mem` after cold-reset writes drain at the 18th rising
  edge. It also exposes the instruction memory's banks and
  `imem_predecode.init_mem`, their image from `sw.mem`. The first evaluation
  runs every clocked process on random registers, so it can store a random
  programming write in each parity. `main.cpp` copies every row from that
  image again on the same edge. Together this matches `load_program_images` in
  [`verif/cocotb_tests/test_real_program.py`](../../../verif/cocotb_tests/test_real_program.py).

  `tests/test_native_random_start.py` overwrites the real instruction banks
  before the reload and checks both the fetch port and the backing-word
  readback. It covers the savable program boot and the unsavable startup smoke
  path.
  The same visibility file exposes the simulation-only assertion probes
  on the cached tier's NIC engine and DMA bridge. The common visibility
  file exposes the SoC reset request and DMA front's reset history.
  Cocotb drives its own cold reset and loads memory with `sim_load_image`
  and a Python instruction-memory predecode loader.
- Program boots hold the NIC MAC clocks and clock-OK inputs low. A
  post-reset `soc.nic_access_q` pulse fails the boot immediately, including
  during the UART observation window. Programs that need the MAC clocks
  use cocotb with `FROST_NIC_MAC_CLOCKS=1`.
  Startup smoke drives both clock-OK inputs high and toggles TX and RX
  together every 2,625 ps. On the cached tier, startup smoke and program
  boots clear `nic.u_front.reset_seen_q` after cold-start settling and check
  the system reset request. The front must see reset before release, even
  when random initialization is off. Restores preserve the saved history.
- By default (`RANDOM_START=0`, `RUNTIME_DDR=0`), `frost-native` omits
  `+define+FROST_RUNTIME_DDR` and `+define+FROST_RANDOM_START`, fixing the
  behavioral AXI memory model timing at elaboration (`DDR_MODEL_LATENCY=80`)
  and using deterministic power-up state (matching unseeded local cocotb runs),
  whereas `tests/Makefile` compiles `TOPLEVEL=frost` with
  `+define+FROST_RUNTIME_DDR` so cocotb can pass per-job DDR timing plusargs
  (`+DDR_MODEL_LATENCY`, `+DDR_MODEL_LATENCY_JITTER`, `+DDR_MODEL_REORDER`),
  independent channel phases, request stalls and response scheduling. CI cocotb
  jobs draw per-job memory timing and startup seeds from `FROST_DDR_MODEL_SEED`
  and `FROST_RANDOM_START_SEED`.
  Setting `RANDOM_START=1` adds `--x-assign unique --x-initial unique
  --x-initial-edge +define+FROST_RANDOM_START`, tags the model directory with
  `_r1`, defaults `VerilatedContext::randReset(2)` before model construction,
  and accepts `+verilator+rand+reset+<0|1|2>` / `+verilator+seed+<N>` (or
  `FROST_RANDOM_START_SEED` / `FROST_RANDOM_START_VERILATOR_SEED` via `make run`)
  without recompiling across seeds.
  Both runners pass an empty instance name to Verilator. The scope name
  contributes to the initial values of randomized registers, including
  the predictor write controls that can update tables on the first edge.
  Setting `RUNTIME_DDR=1` adds `+define+FROST_RUNTIME_DDR`, tags the model
  directory with `_d1`, and forwards runtime DDR timing/stress plusargs
  (`FROST_DDR_TIMING_ARGS`, `FROST_DDR_PROFILE_ARGS`, or individual `+ddr_*`
  settings). Leaving `RUNTIME_DDR` unset while passing any individual
  `DDR_MODEL_STRESS`, `DDR_MODEL_MAX_STALL`, `DDR_MODEL_WATCHDOG`, or
  `DDR_MODEL_SEED_*` variable implicitly enables the same runtime DDR mode,
  while explicitly passing `RUNTIME_DDR=0` together with any of those
  individual runtime DDR knobs is rejected by Make. `DDR_MODEL_LATENCY`
  (default `80`) is always validated unconditionally as an unsigned ASCII
  decimal integer in `0..65535`, even when `DDR_MODEL_LATENCY_JITTER` and
  `DDR_MODEL_REORDER` are unset (GNU Make's command-line parser strips leading
  whitespace after `=` before exposing values to the Makefile, whereas
  environment variables preserve leading whitespace and are rejected); setting
  `DDR_MODEL_LATENCY_JITTER` or `DDR_MODEL_REORDER` appends the matching `-G`
  elaboration overrides and enforces the 16-bit total delay bound
  (`DDR_MODEL_LATENCY + DDR_MODEL_LATENCY_JITTER + 7*DDR_MODEL_REORDER <=
  65535`). Capture UART bytes with `--uart-out`
  when `+define+FROST_RUNTIME_DDR` is enabled so the memory model's startup
  `$display` lines stay separate from UART output.
  The generated vector runner (`tests/rvv_simulator.py`) adds
  `+define+FROST_RUNTIME_DDR` through `FROST_VERILATOR_EXTRA_ARGS` so a shared
  executable accepts the three timing plusargs at launch while keeping native
  channel defaults and `--uart-out` capture.

## Running Applications

The default model has RVY with Zyhybrid and starts in Integer Pointer Mode.
Ordinary applications use the integer ABI. Set `FROST_PURECAP=1` for a purecap
program that enters Capability Pointer Mode at startup. Set `FROST_RVY=0` for
an integer program on a model without RVY. The model build and `stage-app`
use the same setting, so pass it to both if you run them separately.

From the repository root, [`scripts/frost.py`](../../../scripts/frost.py)
compiles the RISC-V application, builds `frost-native` inside the `frost`
Docker image if needed, and runs the simulation:

```bash
./scripts/frost.py native hello_world
./scripts/frost.py native coremark --threads 4
./scripts/frost.py native hello_world --mem-config ddr
./scripts/frost.py native coremark --mem-config ddr --threads 4
FROST_PURECAP=1 ./scripts/frost.py native hello_world
FROST_RVY=0 ./scripts/frost.py native hello_world
```

The first run compiles the SoC model. A repeat run can reuse the model for
the same configuration.

To run another bare-metal application, pass its name from
[`sw/apps/`](../../../sw/apps/). Select a model that provides the hardware
the application expects. The native shortcut builds and stages the program
without applying the cocotb registry's hardware settings.

```bash
./scripts/frost.py native isa_test --threads 4
./scripts/frost.py native csr_test
./scripts/frost.py native ddr_heap_test --mem-config ddr --threads 4
./scripts/frost.py native freertos_demo --max-cycles 2000000
FROST_VERILATOR_EXTRA_ARGS='-GVECTOR=1 -GVLEN=128 -GVECTOR_ADVERTISE=1' \
    ./scripts/frost.py native vec_smoke
```

The native runner and `make stage-app` use the model's `VECTOR`, `VLEN`
and `FROST_VECTOR_ZVVM_*` settings for programs that check `vtype`. To
disable matrix support, set all four switches to zero in the environment
or in `FROST_VERILATOR_EXTRA_ARGS`. Conflicting settings fail the build.
The X3 vector OpenSBI smoke image requires VLEN 256 and advertised V.
With V hidden the smoke test uses the scalar payload and device tree.

`stage-app` compiles the application for `bram` or `ddr` and copies `sw.mem`,
`sw64.mem`, and `sw_ddr.mem` into
`hw/sim/native/sim_build/apps/<app>_<mem_config>/`. All build directories stay
under `hw/sim/native/sim_build`, separate from `tests/sim_build`.

The Makefile runs `hello_world` through 10,000 drain cycles after
`Hello, world!`. The runner requires exactly the first timestamped greeting
line.
Other applications must emit one terminal `<<PASS>>` marker. It can start
the output or follow a whitespace byte, including a space after a label.
When waiting for `<<PASS>>`, the native and cocotb runners fail as soon as
`store_fill_bench` repeats its `=== store-stream benchmark ===` banner
within one boot. A reset between runs starts a fresh UART transcript.
The Makefile and raw demo pass `--expect hello_world` or `--expect coremark`
to require the corresponding greeting or report. `--expect hello_world`
requires `--stop 'Hello, world!'` and `--expect coremark` requires
`--stop '<<PASS>>'`, which is the raw runner's default. A conflicting stop
value exits with status 2 before simulation starts.

The runner rejects a second machine-mode retirement (`csr_priv == 3`) at
the reset PC (zero) within one boot, even during the drain or after a
checkpoint restore. Both BRAM startup and the DDR boot stub begin there.
The guard ignores all supervisor- and user-mode retirements at virtual
address zero. This includes genuine restarts, such as a delegated trap to
`stvec=0` with translation disabled or an `mret` to `mepc=0` with MPP set
to supervisor or user mode. The summary reports `program_restart`. A
limit-only capture (`--stop ""`) records the history without stopping. The
separate `--startup-smoke` check runs a jump to itself and requires the
first two retirements to be at PC zero with no trap after reset.

A PASS starts a bounded check for immediate trailing output. The window is
32 cycles for the generic marker and 512 for CoreMark. An explicit drain
counts toward that window. Only CR and LF bytes may follow a generic
marker, in any number or order, matching the cocotb program bench.
CoreMark requires the
exact `\r\n<<PASS>>\r\n` ending. The runner checks every CPU write and rejects
any surplus bytes. A failure marker wins even when it starts before a
checkpoint and ends after restore.
Guests must complete their checks before printing a verdict since the
runner cannot observe writes after the window.

The runner exits nonzero on a UART failure, HDL error, early HDL `$finish`
or a timeout before the verdict completes. When an HDL finish coincides with
the final byte of a failure marker, the runner reports the UART failure.
The default limit is 5,000,000 cycles including any restored prefix and
observation cycles. Use `0` for unlimited. For a limit-only run, stage the
application and invoke `frost-native` directly with `--stop ""`. Omit
`--expect` for these captures. A limit-only run or a successful
checkpoint save with `--save-at` equal to `--max-cycles` can exit zero with
`"passed": false` in the JSON summary.

Applications with a custom UART completion string can be run through
`make -C hw/sim/native` inside the `frost` image.

```bash
./scripts/frost.py run make -C hw/sim/native run \
    APP=hello_world MEM_CONFIG=bram THREADS=4 \
    STOP_MARKER="Hello, world!" DRAIN_CYCLES=10000
```

The simulation thread writes and flushes each new CPU UART byte to standard
output. `--uart-out` holds the cumulative binary stream, including any
restored prefix. These are writes before the TX FIFO. The separate cocotb
hello check decodes 8N1 at a reduced UART clock, waits for the FIFO and
transmitter to become idle and compares the entire decoded sequence.

| Make / CLI variable | Default | Meaning |
| --- | --- | --- |
| `APP` | `hello_world` | Application name passed to `sw/apps/compile_app.py` |
| `MEM_CONFIG` / `--mem-config` | `bram` | Memory tier (`bram` or `ddr`) |
| `THREADS` / `--threads` | `1` (or compiled partition count when invoking `frost-native` directly) | Verilator partition and worker thread count |
| `MAX_CYCLES` / `--max-cycles` | `5000000` | Cycle limit per boot (`0` runs without a cycle limit) |
| `--runs <N>` | `1` | Repeat the workload across `N` boots (`1..100`) with a 20-cycle warm reset between boots (preserving BRAM/DDR images, continuous `i_clk_div4` phase, and armed RTL assertions) and per-boot verdict validation. For N greater than one, use a nonempty `--stop` and omit `--save`, `--save-at`, `--restore`, `--stats`, `--regions`, and `--startup-smoke`. |
| `--startup-smoke` | off | Run cold reset plus 300 post-reset cycles on a `RANDOM_START=1 ASSERTIONS=1` build and require armed assertions, `reset_synchronized == 0`, no trap during the 300 cycles, at least two retirements, and the first two retired PCs equal to `0` (`STARTUP_SMOKE_PASS`). |
| `--startup-control <name>` | off | With `--startup-smoke`, inject the cached tier's `bridge` or `nic_reset` violation eight edges after reset release. Each must trigger its RTL error. Only `bridge-withheld` skips arming and requires the same bridge injection to complete without an error. Missing probes fail the run. |
| `STOP_MARKER` | `<<PASS>>` (`Hello, world!` for `hello_world`) | UART stop text. Use the default for `hello_world` and `coremark`. For other apps, an empty string captures through `MAX_CYCLES`. |
| `DRAIN_CYCLES` | `0` (`10000` for `hello_world`) | Extra cycles simulated after `STOP_MARKER` appears |
| `ASSERTIONS` | `1` | Compile SystemVerilog assertions (`1` or `0`) |
| `SAVABLE` | `0` | Compile Verilator `--savable` checkpoint support (`1` or `0`) |
| `RANDOM_START` | `0` | Enable Verilator seeded random power-up state (`--x-assign unique --x-initial unique --x-initial-edge +define+FROST_RANDOM_START`), cycle-18 reload of the instruction, data and DDR images via `frost_native_random_start.vlt`, and `_r1` model tagging (`1` or `0`). Seed runs with `FROST_RANDOM_START_VERILATOR_SEED`, `FROST_RANDOM_START_SEED`, or direct `+verilator+rand+reset+2 +verilator+seed+<N>` plusargs without rebuilding. Checkpoints (`--save`, `--save-at`, `--restore`) require saved cycle `>= 19` (after the cycle-18 reload). |
| `RUNTIME_DDR` | `0` | Compile with `+define+FROST_RUNTIME_DDR` and `_d1` model tagging (`1` or `0`) so runtime `+DDR_MODEL_*` / `+ddr_*` plusargs (including `FROST_DDR_TIMING_ARGS` and `FROST_DDR_PROFILE_ARGS`) select DDR timing, stalls, watchdogs, and channel seeds without rebuilding. Leaving `RUNTIME_DDR` unset implicitly enables it when any individual `DDR_MODEL_STRESS`, `DDR_MODEL_MAX_STALL`, `DDR_MODEL_WATCHDOG`, or `DDR_MODEL_SEED_*` variable is set; explicitly passing `RUNTIME_DDR=0` alongside any of those knobs is rejected by Make. |
| `DDR_MODEL_LATENCY` | `80` | Behavioral DDR base latency (`-GDDR_MODEL_LATENCY`). Always validated unconditionally as an unsigned ASCII decimal integer in `0..65535`, even when `DDR_MODEL_LATENCY_JITTER` and `DDR_MODEL_REORDER` are unset. |
| `DDR_MODEL_LATENCY_JITTER`, `DDR_MODEL_REORDER` | unset | Optional elaboration overrides (`-GDDR_MODEL_LATENCY_JITTER` in `0..65535`, `-GDDR_MODEL_REORDER` in `0..1`, validated together with `DDR_MODEL_LATENCY` against the 16-bit total delay limit `<= 65535`). Omitted when unset so default builds stay unchanged. |
| `DDR_MODEL_STRESS`, `DDR_MODEL_MAX_STALL`, `DDR_MODEL_WATCHDOG`, `DDR_MODEL_SEED_{RD,WR,AR,AW,W}` | unset | Optional runtime DDR stress, backpressure stall, watchdog, and nonzero 16-bit channel LFSR seeds (`1..65535`) emitted as `+ddr_*` plusargs when set. Mutually exclusive with `FROST_DDR_PROFILE_ARGS`. |
| `PORTABLE` | `0` | Use baseline `-march=x86-64` (`1`) instead of `-march=native` (`0`) |
| `STATIC_RUNTIME` | `0` | Link `libstdc++`, `libgcc`, and `libatomic` statically (`1` or `0`) |
| `FROST_NATIVE_CXX` | `clang++` if on `PATH`, else `g++` | C++ compiler for `frost-native`: one bare executable name or absolute path without spaces or shell metacharacters. Forwarded by `scripts/frost.py` (`FROST_NATIVE_CXX=g++` is the portable rollback). For direct `make` invocations, command-line `CXX=g++` overrides an inherited `FROST_NATIVE_CXX` (unless a non-empty `FROST_NATIVE_CXX` is also passed on the command line), while environment `CXX` has lower precedence than `FROST_NATIVE_CXX` and is not forwarded by `scripts/frost.py`. |
| `EXTRA_RUN_ARGS` | empty | Extra flags forwarded to `frost-native` (`--uart-out`, `--summary-json`, `--save`, `--restore`, `--retire-trace`, `--stats`, `--stats-interval`, `--regions`, `--no-assert`, `+verilator+...`, `+DDR_MODEL_*`, `+ddr_*`) |

Verilator embeds the thread partition count into each generated model
(`Vtop::threads()`), so `Makefile` keys each build directory by thread count,
assertion mode, savable mode, opt-in random-start / runtime-DDR modes, target
architecture, and runtime linkage, and records the Verilator version, C++
compiler, and compiler flags in `.build-config` (cleaning stale objects and
precompiled headers automatically when the configuration changes).

## Completion and measurements

`--summary-json <path>` writes one JSON object. A successful workload has
`stop_reason="marker"`, `passed=true`, `failed=false` and positive
`advanced_cycles`. Check the exit status as well. A diagnostic capture can
exit zero with both booleans false and no CoreMark ticks. This includes
`--stop ""` at the limit (`capture`), reaching a custom stop text
(`custom_marker`) and stopping at `--save-at` equal to `--max-cycles` before
completion (`checkpoint`). A restore that advances no cycles reports
`no_progress` and fails if a marker was required. Other reasons include
`timeout`, `missed_save`, `interrupted`, `uart_failure`, `invalid_verdict`,
`nic_access`, `nic_reset`, `hdl_error` and `hdl_finish`.

The measured endpoint is `cycles = marker_cycle + drain_cycles` for a
successful run. `reset_cycles` gives the configured cold reset length.
`advanced_cycles` excludes the saved prefix. `verdict_check_cycles` counts
the extra observation edges after the measured endpoint. Checkpoints,
retirement traces and activity counts stop at the measured endpoint.
The UART capture and wall time include the observation window. Multi-boot runs
record `runs_requested`, `runs_completed` and `total_cycles`. The top-level
`uart_bytes` counts the whole `--uart-out` file. Each entry in `boots` gives
the length of one consecutive transcript. The top-level marker and cycle
fields describe the final boot. `--startup-smoke`
writes `reset_synchronized`, `total_retired`, and `retired_pcs` in its summary
JSON. The startup control sets the matching RTL plusarg and drives the probe
after checking the simulator assertion state. The sweep checks each armed
failure for `hdl_error` and the expected diagnostic. A passing reverse
control reports `assertions_armed=false` and `STARTUP_WITHHELD_ASSERTIONS_PASS`.

At the end of a run, `frost-native` writes a summary block to standard error
(leaving standard output clean for raw UART bytes):

```text
--- FROST RTL simulation summary ---
Stop reason      : marker
Verdict check    : 512 extra cycles
Simulated cycles : <cycles>
CoreMark ticks   : <ticks>
RTL assertions   : enabled after reset
Wall time        : <seconds> s
Simulation speed : <rate> cycles/s (threads: <N>)
```

The verdict check line appears only for extra observation edges.
For runs with a post-marker drain such as `hello_world`, `Simulated cycles`
breaks out the active cycles before the stop marker and the drain window
(`<total> (<active> to stop marker + 10,000 drain)`).

| Summary field | Meaning |
| --- | --- |
| `Simulated cycles` | Rising edges of `i_clk` from time zero through the measured endpoint, including the 20-cycle cold reset sequence before `i_rst_n` releases (plus any post-marker drain cycles, and advanced cycles when resuming from a checkpoint) |
| `CoreMark ticks` | Validated value of `Total 64-bit ticks` from the simulated CPU's cycle counter around the timed loop, excluding C startup and UART printing |
| `RTL assertions` | Runtime assertion state (`enabled after reset` in checked runs once cold reset completes, `disabled` when `--no-assert` or `+verilator+noassert` is passed, `disabled (not compiled)` when built with `ASSERTIONS=0`) |
| `Wall time` | Host elapsed time spent in the simulation loop, excluding software and Verilator compilation |
| `Simulation speed` | Advanced cycles divided by `Wall time`, summed across boots and excluding any restored prefix |

On every simulated clock cycle, host software evaluates the combinational and
sequential logic of the SoC in C++, depending on host processor, thread count,
and memory-tier activity; RTL simulation is far slower than hardware.

Bare-metal CoreMark prints `Baremetal Coremark 1 iterations, assuming 10000 Hz
FPGA clock` because simulation builds compile CoreMark with `ITERATIONS=1` and
a nominal 10 kHz constant to satisfy CoreMark's minimum-time check in a single
iteration. The raw UART seconds and throughput use that synthetic frequency.
The runner reports CoreMark ticks in its text and JSON summaries after checking
the single-iteration banner, upstream validation line, reference CRCs,
both UART tick counts and the final PASS line.
A completed CoreMark run that fails those checks exits with an error.

## Standalone Demo Image

[`demo/Dockerfile`](../../../demo/Dockerfile) packages checked, portable
`frost-native` binaries (`1`, `4`, and `8` threads), the presenter `frost-show`
([`demo/frost_show.cpp`](../../../demo/frost_show.cpp)), prebuilt `hello_world`
and `coremark` images (`bram` and `ddr`), the ray tracer
([`sw/apps/raytrace`](../../../sw/apps/raytrace), 76x44 and 24x12 pixels) into a small `ubuntu:26.04` container with
no compiler, Python runtime, or repository checkout inside the runtime stage. The demo runs bare-metal programs only: Linux boots in this simulator,
but reaching a shell prompt takes tens of millions of simulated cycles and each
shell command then takes minutes, so an interactive Linux session is not
offered as part of the demo.

Build `frost-demo:local` from the repository root on x86-64 Linux. It needs the
local `frost` development image (`docker build -t frost .`) and the CoreMark
submodule. The build compiles three simulator binaries before the demo can run.

```bash
git submodule update --init --recursive sw/apps/coremark/coremark
docker build -f demo/Dockerfile -t frost-demo:local .
docker run --rm -it -e COLORTERM frost-demo:local
```

Use `--quick` for a smaller picture on the first run. For a non-interactive
run, omit `-it` to get plain-text output.

[`demo/run_demo.sh`](../../../demo/run_demo.sh) selects 4 simulator threads
when at least 4 effective CPUs are available after CPU affinity and cgroup
`--cpus` limits (`1` otherwise). Allow about five minutes for the default
demonstration on a four-core host. `--threads N` accepts a positive decimal
integer and selects the largest bundled build with at most that many threads.
By default it starts `frost-show`, which runs two programs in BRAM, each in its
own `frost-native` process with `--stats`:

1. The ray tracer (a glossy red sphere and a glossy blue sphere on a cream and teal
   tiled floor under a sunset, one ray a pixel, 8 bits a color channel, in the scene
   header `scene_sunset.inc`) draws its 76x44-pixel picture in the terminal as the
   simulated CPU sends it over the UART: a coarse pass of one pixel in every
   4x4 block first, redrawn in place row by row in full detail when the
   terminal is tall enough, and checks the frame's CRC-32 against its host
   reference. On a terminal a status line under the
   picture, redrawn in place and cut to the terminal's width, shows the pixel
   rows received, an estimate of the time left from the measured simulation
   rate, and, over a recent window of cycles, instructions per cycle, the share
   of branches predicted correctly, reorder-buffer occupancy, and cycles that
   retired two instructions. If the rate measured in the first seconds means
   the full picture would take more than six minutes, `frost-show` says so,
   stops it, and runs the small picture instead; `--full` keeps the full
   picture.
2. CoreMark runs one iteration; once CoreMark has validated its results,
   `frost-show` prints the iteration count, that every CRC was correct, and
   the cycle count by CoreMark's own tick count. It computes no score: the
   published scores are in the top-level README.

A table of what the core did in each program (instructions, cycles,
instructions per cycle, dual-retirement share, average reorder-buffer
occupancy of the 32 entries as built, branches and the share predicted
correctly) closes the run. It counts the ray tracer's rendering (without
start-up and without sending the picture's characters) and CoreMark's timed
loop, whose cycles are the ones CoreMark reports; the totals for the whole
programs stay in the lines above and below it. Every figure comes from the
guest's UART output or the `--stats` counters. Both programs must exit
cleanly with a terminal PASS and exactly one final counter sample. A failed
self-check ends the run with exit status 1 and one sentence.
`frost-show` and `run_demo.sh` accept `--color auto|truecolor|256|none`.
`--truecolor` and `--256` select explicit modes. An explicit mode overrides
color detection. In `auto`, a nonempty `NO_COLOR`, redirected output or an
unset or unrecognized `TERM` (such as `tty33`, `dumb`, or `unknown`) selects
plain text. On a recognized terminal,
`COLORTERM=truecolor`, `COLORTERM=24bit` or a direct-color `TERM` such as
`xterm-direct` selects 24-bit color. Otherwise the picture falls back to
xterm palette entries 16–255 and shows how to select full color with
`-e COLORTERM=truecolor` or `--truecolor`. The 256-color mode chooses the
nearest of the 6x6x6 cube and the gray ramp in CIELAB, giving the squared
lightness difference twice the weight of either chromatic component. It uses
no dithering. `frost-show` reads the window size via `ioctl` and leaves
terminal modes intact.

With `docker run -t`, Docker defaults to `TERM=xterm`. Pass `-e TERM` or
`-e COLORTERM` to forward the setting from your shell. With
`-e COLORTERM=truecolor`, Docker sets the value explicitly.

Live status and cursor updates in any color mode require a terminal of a
recognized type (not redirected output) with `NO_COLOR` unset or empty.
Recognized terminal families include
xterm and relatives, screen, tmux, rxvt, vt100 and later, linux, alacritty,
kitty, foot, wezterm, ghostty, konsole, gnome, st, iterm and iterm2. The program
ignores dash suffixes and accepts names beginning with `xterm`, `screen`,
or `rxvt`. A picture wider than the terminal is scaled down by a whole factor
by averaging blocks of pixels, and prose wraps to the terminal's width. The
full picture requires 77 columns at its original size and 39 when scaled
down. The quick picture requires 25 columns. A sentence replaces the picture
below the minimum width for the selected size. The demo requires the guest's
final frame checksum verdict and a validated CoreMark report with matching CRCs.
Missing or malformed final counters also make `frost-show` exit 1. `--quick` runs
the 24x12 picture instead. `--raw` runs `hello_world`
and the single-iteration CoreMark with their unfiltered UART output and the
runner's summaries, and `--app` runs one of them; `--mem-config` and
`--max-cycles` apply to those:

```bash
docker run --rm -it -e COLORTERM frost-demo:local --quick
docker run --rm -it -e COLORTERM=truecolor frost-demo:local --threads 8
docker run --rm -it frost-demo:local --256
docker run --rm -it frost-demo:local --raw
docker run --rm -it frost-demo:local --threads 1 --app hello_world
docker run --rm -it frost-demo:local --mem-config ddr --app coremark
docker run --rm frost-demo:local --help
```

With `--raw` or `--app`, the entry point joins simulator standard error to
standard output before launching the simulator. UART bytes and summaries share
one container output pipe, so log readers receive the complete UART marker
before the summary.

The demo binaries are compiled with `ASSERTIONS=1`, `PORTABLE=1`
(`-march=x86-64` across all C++ files, with `-O3` on hot model files and C++
runner sources `main.cpp` and `sim_assertions.cpp`, `-O0` on cold/initializer
files, and `-O2` on the Verilator runtime), and `STATIC_RUNTIME=1` so RTL
checks stay enabled and `libstdc++`, `libgcc`, and `libatomic` are linked
statically for baseline 64-bit x86 Linux hosts.

## Assertions, Retirement Trace, and Checkpoints

| Mechanism | Behavior |
| --- | --- |
| Assertions (`ASSERTIONS=1`) | Default for `hw/sim/native/Makefile`, `./scripts/frost.py native`, `demo/Dockerfile`, and `tests/test_native_sim.py`. Verilator compiles immediate and concurrent SystemVerilog assertions (`--assert +define+FROST_SIM_ASSERTIONS`) and links [`hw/sim/sim_assertions.cpp`](../sim_assertions.cpp), matching `tests/Makefile` (`TOPLEVEL=frost`). `main.cpp` starts every run with `VerilatedContext::assertOn(false)` before model construction and time-zero evaluation so uninitialized state during cold reset cannot trip assertions, and calls `frost_sim_assertions_enable()` after the 18th rising edge of `i_clk`, two edges before it raises `i_rst_n`. Pass `--no-assert` or `+verilator+noassert` to keep runtime assertions disabled in a checked build; in an `ASSERTIONS=0` build, assertions are neither compiled nor enabled. |
| Retirement trace | Outside synthesis and when `FROST_NO_RETIRE_TRACE` is undefined, `reorder_buffer.sv` opens `retire_trace.log` in an `initial` block and calls `$fwrite(retire_trace_fd, ...)` on each retired instruction. `main.cpp` constructs the model inside a private temporary staging directory, closes `retire_trace_fd` and sets it to `0` before cycle 0 (for descriptor `0`, Verilator discards `$fwrite` output without writing a file), and removes the temporary directory. The native runner retains a trace only when `--retire-trace <path>` is passed. With `--restore`, the requested trace opens after checkpoint deserialization. |
| Activity counters (`--stats <path>`) | Once per `i_clk` cycle after reset releases, `main.cpp` adds up `cpu_ooo`'s retired-instruction, retired-branch and misprediction counts (the inputs of HPM counters 10, 3 and 4) and the reorder buffer's occupancy (`count`). These are existing RTL signals; `frost_native.vlt` makes them readable and nothing in the RTL changes for them. Every `--stats-interval` cycles (default 10,000) and when the run ends it writes one line of cumulative counts: `cycle`, `instructions`, `branches`, `mispredicts`, `rob_occupancy_sum`, `retired0`, `retired1`, `retired2` (cycles that retired zero, one, or two or more instructions), `uart_bytes`, and `final=1` on the last line. After `--restore`, `cycle` and `uart_bytes` include the saved run. Activity and region counters start at zero. For IPC after a restore, use the cycles elapsed since the checkpoint. With `--regions <file>` the same counts are also kept over one region of the run and written as `region_cycles`, `region_instructions`, `region_branches`, `region_mispredicts`, `region_rob_occupancy_sum` and `region_retired0` to `region_retired2`, together with `rob_depth` (the reorder buffer's size). The file holds `start <pc>` (counting begins after the cycle in which that PC retires), `end <pc>` (the cycle in which that PC retires is the last one counted; a start and an end that retire in the same cycle bound an empty region), `skip <lo> <hi>` (cycles that end in the retirement of an instruction in the range are left out, the stall before an instruction being charged to it) and `rob_depth <N>`. `frost_native.vlt` also exposes the reorder buffer's head PCs for this (sampled one clock before the registered retirement count they are charged to, so the width, the branch events and the PCs that select the region all come from the same retirement; when the two instructions of a pair fall on different sides of a skipped range, two branch events count one and a single event goes with the first); the program and its timing are not touched. [`demo/make_regions.py`](../../../demo/make_regions.py) writes the file from a program's ELF symbols at image build. The demonstration image's `frost-show` reads these lines for its status line and closing table. |
| SPI flash (`--spi-flash <file>`) | `spi_flash_peer.h` serves an image from `fpga/flash/make_flash_image.py` on the top's SPI pins from flash address `0x0400_0000`. It supports read identifier and read with a four-byte address, in the wire order of `verif/cocotb_tests/spi_flash_model.py`. It also drives `i_ddr_status` to 3 (calibrated and scrubbed), which a Verilated top's inputs do not take from the port default. A top without the SPI pins refuses the option. `flash_boot.py` uses it to run the boot ROM, the FSBL and small stand-in payloads. Like `uboot_boot.py`, it runs integer programs on Zyhybrid by default or with `--hybrid`. Both accept `FROST_RVY=0` to disable RVY and `--purecap` to select the purecap-only design. `uboot_boot.py --purecap --hybrid` runs the purecap OpenSBI and U-Boot built with `FROST_PURECAP_HYBRID=1` on Zyhybrid. Both scripts give a capability design the sparse DDR model with the VCU118's 2 GiB aperture, which holds the tag table at its top. Without `--spi-flash` the pins are idle. |
| Checkpoints (`SAVABLE=1`) | Enables `--save <path>`, `--save-at <cycle>` and `--restore <path>`. The checkpoint includes the serialized Verilator model with its AXI checker state, BRAM and behavioral AXI memory, the UART prefix and the stop request with its end edge. Savable builds use OpenSSL libcrypto for SHA-256 and Linux `/proc/self/exe` for executable identity. |

### Restoring a checkpoint

Reuse the **same executable**, thread count, NUMA settings, assertion options
and ordered plusargs. The runner checks the format version, file integrity,
executable, build-time source and configuration digests, assertion state and
falling-edge time before resuming. Older checkpoints are incompatible. Use
trusted files only. A checksum detects corruption but does not prove authorship.

The checkpoint records the SHA-256 of each original image. On restore,
`--mem-dir` verifies all three files against those digests. Omit it to run
without image files. In either case, initialization uses placeholders so that
only the checkpoint supplies the restored memory. Allow temporary space for a
private copy of the checkpoint.

- Keep both `--stop` and `--drain` unchanged to continue an unfinished drain
  from the saved marker edge. Replaying an already completed stop exits nonzero.
  Changing either option requires a match ending on a newly emitted byte.
  A marker can straddle the cut, and `<<FAIL>>` always takes precedence.
- `--max-cycles` and `--save-at` count from reset, including the saved cycles.
  Missing a save target or timing out before the required marker and drain
  finish causes a nonzero exit. With `--stop ""` or a successful cut where
  `--save-at` equals `--max-cycles`, an incomplete run can exit zero. Its JSON
  `passed` and `failed` are both false. In `RANDOM_START=1` builds, checkpoints
  (`--save`, `--save-at`, and `--restore`) require saved cycle `>= 19` so the
  cycle-18 cold-reset image reload has already completed; pre-reload cuts or
  checkpoints (`<= 18`) exit with status 2.
- With `--save`, omitting `--save-at` or setting it to zero saves at a clean
  stop, including a diagnostic run with `--stop ""`. The checkpoint records
  the measured endpoint. After the stop and its verdict checks complete,
  the runner renames the unique temporary file in the destination directory
  into place. A missing marker, unfinished drain, failed verdict or interrupt
  before publication discards the staged file.
- `--uart-out` includes the saved prefix followed by newly emitted UART bytes.
  Standard output shows only the new bytes. Use fresh `--retire-trace` and
  `--stats` paths. The runner truncates existing files at those paths on
  restore and starts recording again from the checkpoint.
- A checked result requires `passed`, positive `advanced_cycles`, armed
  assertions and `unchecked_prefix=false`. Resuming a prefix that ran past
  the arming boundary without checks requires the same disabled settings and
  reports `unchecked_prefix=true`.

Save the checkpoint under the mounted build directory so it is available to
the restore command in a separate container.

```bash
./scripts/frost.py run make -C hw/sim/native build SAVABLE=1 THREADS=4
./scripts/frost.py run make -C hw/sim/native stage-app APP=coremark MEM_CONFIG=bram
./scripts/frost.py run hw/sim/native/sim_build/model_t4_a1_s1_host/frost-native \
    --mem-dir hw/sim/native/sim_build/apps/coremark_bram \
    --threads 4 --max-cycles 150000 --stop "" \
    --save hw/sim/native/sim_build/coremark_150k.ckpt --save-at 150000
./scripts/frost.py run hw/sim/native/sim_build/model_t4_a1_s1_host/frost-native \
    --restore hw/sim/native/sim_build/coremark_150k.ckpt --threads 4 --stop "<<PASS>>"
```

## Verification and Portability

[`tests/test_native_sim.py`](../../../tests/test_native_sim.py) checks that
`hw/sim/native/Makefile` matches `tests/Makefile`'s `frost` top-level
parameters and differs from `tests/Makefile`'s Verilator flags only by the
documented native runner options. A scripted test exercises assertion
arming, HDL `$finish`, conflicting verdict options, split markers, partial
and doubled CR tails, changed stops and UART ordering through a delayed
container log relay. Both comparison modes run the test. The checkpoint
checks cover incompatible saves, a `<<FAIL>>` marker spanning save and
restore, and failed stops that discard staged saves. Replay also checks
the order and full width of queued entries and a wide associative array
entry populated before the checkpoint.

Each live run writes binary `cpu.uart` and a single `summary.json` into a fresh
`FROST_NATIVE_CAPTURE` directory. No console text is filtered or decoded to
reconstruct UART bytes. The cocotb program count includes the reset-release
edge, so its marker must equal that count plus the preceding 19 edges. The
suite checks the reset, marker, drain and extra observation counts and
requires one reference and one comparison for each selected case, including
under optimized Python.

- **CI mode (`--ci`, run by `test-native` in
  [`.github/workflows/ci.yml`](../../../.github/workflows/ci.yml) with
  `FROST_NATIVE_CXX=g++`):** runs live
  unseeded cocotb simulations of BRAM and DDR `hello_world` and BRAM `coremark`,
  builds the checked 4-thread portable static binary (`ASSERTIONS=1 SAVABLE=0
  PORTABLE=1 STATIC_RUNTIME=1`, or 1 thread when fewer than 4 CPUs are
  available), checks `readelf -d`, verifies equal cycle totals, CoreMark ticks
  and CPU UART bytes between the native runner and those three live
  cocotb runs alongside each program's own pass conditions (`Frost: Hello,
  world!`; CoreMark's `2K performance run` banner, all five CRC lines, `"Correct
  operation validated."`, `<<PASS>>`, and a present non-zero tick count) and
  summary invariants, and exercises `demo/run_demo.sh` (`--app hello_world`).
  Alongside `test-native`, `test-demo-image` builds `demo/Dockerfile` into
  `frost-demo:local` and runs the quick demonstration (`--quick`, checking
  its self-check sentences), the unfiltered two-program run (`--raw`, with
  CoreMark's CRC lines) and a single-application invocation (`--threads 1
  --app hello_world`). The scripted test exercises checkpoints in CI.
  DDR `coremark` and full SoC checkpoints run in full comparison mode.
- **Full comparison mode (`--all`, the CLI default and the `slow` pytest
  target):** runs live unseeded cocotb simulations of `hello_world` and
  `coremark` in both `bram` and `ddr`, builds the checked native runner,
  verifies equal cycle totals, CoreMark ticks and CPU UART bytes
  against those four live cocotb runs alongside the program and summary
  invariants, and compares `ENABLE_CACHED_TIER=1 SAVABLE=1` mid-execution
  and mid-drain checkpoint replays against the live BRAM and DDR `hello_world`
  references.

```bash
./scripts/frost.py run python3 -m tests.test_native_sim --all
```

The separate seeded DDR test runs CoreMark with a fixed power-up seed
and two DDR profiles, one with request stalls and one without. It checks
the image hash, reset and PASS cycles, observation window, validated ticks
and CPU UART bytes against a live cocotb run for each profile.

```bash
./scripts/frost.py run python3 -m pytest tests/test_native_sim.py::test_seeded_ddr_coremark_parity
```

Portability scope:

- Tested on x86-64 Linux inside Docker (`frost` development container and
  `frost-demo:local` runtime container on Ubuntu 26.04).
- Not tested natively outside Docker, on `linux/arm64` hosts, on macOS (Docker
  Desktop Linux VMs or Apple Silicon emulation), or on Windows / WSL2.
