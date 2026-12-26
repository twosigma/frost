# CoreMark

[EEMBC CoreMark](https://github.com/eembc/coremark), unmodified in `coremark/`,
with FROST's port layer in `core_portme.c` and `core_portme.h`.

## Build

CoreMark runs from BRAM with its workspace on the stack, without compressed
instructions, and with the profiling counters left out of the bitstream. The
compiler is Bootlin's GCC 16.2.0 (2026.08-1 bleeding-edge bundle), pinned in
the Docker image, at `-O3` with the RV64 hard-float ABI. The default build
uses branch profiles trained on the official profile data set (1,200 bytes,
seeds 8/8/8) and these tuning flags:

```text
--param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo
```

The architecture flags include Zbc and Zbkc for carry-less multiplication.
CoreMark's UART report lists the common RISC-V flags, including the
architecture and ABI, along with the tuning and debug flags. The build
command also includes `EXTRA_CFLAGS`. Retain the compiler and linker
command lines for the run defines, any extra C flags and the linker options.
See the [Spike guide](iss/README.md) for profile training.

| Build variable | Purpose |
| --- | --- |
| `COREMARK_PGO=0` | Build without the branch profiles, with `-mtune=sifive-7-series` and static-layout and LTO flags instead (default `1`) |
| `APP_TUNE_FLAGS` | Replace the tuning flags |
| `COREMARK_SEED_SET` | `performance` (default) or `validation`, the two official seed sets |
| `COREMARK_COMPRESSED=1` | Build with compressed instructions |
| `COREMARK_SOURCE_ORDER` | Reorder the benchmark's translation units |
| `ITERATIONS` | Timed iterations (default 20,000) |

## Measuring

Run both standard data sets for at least ten seconds each and retain both
UART logs showing successful validation and the expected seed, list, matrix
and state CRCs. Use the performance run's throughput for the score. Divide
that score by the CPU clock in MHz for CoreMark/MHz. The CPU-facing code and
data BRAM ports run at the same clock as the CPU (1:1).

On the X3, with the [hardware regression environment](../../../fpga/README.md#hardware-regression)
set up:

```bash
COREMARK_SEED_SET=performance ./fpga/hw_regression.py --board x3 coremark
COREMARK_SEED_SET=validation ./fpga/hw_regression.py --board x3 coremark
```

Set `ITERATIONS` in the environment to adjust the duration and keep the
other build settings the same across the two runs. The runner judges each
data set independently. It requires the benchmark's validation line, matching
CRCs and at least ten seconds' worth of CPU ticks. The performance stage uses
the completed iteration count and elapsed ticks from UART to calculate its
rate. The validation stage reports its verdict.

`scripts/coremark_sweep.py` runs and archives cycle-exact simulations across
seed sets, link orders, compressed code and memory tiers. Each simulation
uses one iteration and a synthetic timer. The sweep compares the cycle
counts of validated runs. These diagnostics are ineligible for benchmark
scoring.

The native simulator and demo require the UART log to open with the port's
blank line and a single startup banner. The banner must agree with the
reported iteration count and simulation clock. Upstream validation must
precede the terminal `<<PASS>>` line.

## Benchmark results

On X3, CoreMark 1.0 ran with GCC 16.2.0 and PGO, with code and stack in BRAM,
profiling counters absent, and the default scalar performance switches enabled.
Both data sets passed CRC verification over 20,000 iterations each.

| Data set | `seedcrc` | CoreMark/MHz | UART iterations/s | Cycles/iteration | Total ticks | Elapsed (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Performance | `0xe9f5` | 6.68 (6.683119) | 1076.869729 | 149,630.74 | 2,992,614,753 | 18.572 |
| Validation | `0x18f2` | 6.63 (6.628636) | 1068.090755 | 150,860.60 | 3,017,212,001 | 18.725 |

The single-iteration Verilator BRAM correctness run for that configuration
measured 157,726 ticks.
