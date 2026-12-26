# CoreMark®

[EEMBC® CoreMark®](https://github.com/eembc/coremark), unmodified in `coremark/`,
with FROST's bare-metal port in `core_portme.c` and `core_portme.h` or the
upstream POSIX port on Linux.

## Build

The default bare-metal build runs from on-chip RAM (BRAM) with its workspace on
the stack and without compressed instructions. The compiler is Bootlin's GCC
16.2.0 (2026.08-1 bleeding-edge bundle), pinned in the Docker image, at `-O3`
with the RV64 hard-float ABI. The build uses branch profiles trained on the
official profile data set (1,200 bytes, seeds 8/8/8) and these tuning flags:

```text
--param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo
```

The architecture flags include Zbc and Zbkc for carry-less multiplication.
CoreMark's UART report lists the common RISC-V flags, including the
architecture and ABI, along with the tuning and debug flags. The build
command also includes `EXTRA_CFLAGS`. Retain the compiler and linker
command lines for the run defines, any extra C flags and the linker options.
The build fails if GCC refuses a branch profile, including one from an
incompatible compiler version. See the [Spike guide](iss/README.md) for profile training.

| Build variable | Purpose |
| --- | --- |
| `COREMARK_PGO=0` | Build without the branch profiles, with `-mtune=sifive-7-series` and static-layout and LTO flags instead (default `1`) |
| `COREMARK_PLAIN=1` | Use GCC's `-O3` without tuning, profiles or explicit loop unrolling. The final `-fstrict-aliasing` cancels the common flags' `-fno-strict-aliasing` |
| `MEM_CONFIG=ddr` | Place code and static data in cached DDR. The default scalar stack stays in BRAM |
| `COREMARK_DDR_STACK=1` | Place the stack and workspace in cached DDR too. Requires `MEM_CONFIG=ddr`. The program reports `DDR (stack)`. The reservation is `FROST_DDR_STACK_BYTES` (default 1 MiB) |
| `COREMARK_SV39=1` | Run in user mode with Sv39 translation. Requires `MEM_CONFIG=ddr` and selects the DDR stack |
| `APP_TUNE_FLAGS` | Replace the tuning flags |
| `COREMARK_SEED_SET` | `performance` (default) or `validation`, the two official seed sets |
| `COREMARK_COMPRESSED=1` | Build with compressed instructions |
| `COREMARK_SOURCE_ORDER` | Reorder the benchmark's translation units |
| `ITERATIONS` | Timed iterations (default 20,000) |

The Sv39 entry maps the first 2 MiB of DDR and the UART page at their
physical addresses with 4 KiB pages, except for one probe page. A read through
this alias of the root page table checks that translation works before timing
starts. The program reports `Sv39 DDR (stack)`. It enables user access to `cycle` and
enters the benchmark with `mret`. The port omits the machine profiling
snapshots in this mode. A trap prints the cause, PC, trap value and
`<<FAIL>>`. The code, data and stack must fit in the mapped DDR range.

For a one-iteration CRC check, run `./scripts/frost.py cocotb coremark_ddr_stack`
or `./scripts/frost.py cocotb coremark_sv39` from the repository root.

## Linux

From the repository root, `make -C sw/apps/coremark linux` builds a static
`coremark-linux.elf` with the same architecture, ABI and optimization options.
Set `RISCV_PREFIX` to the Linux toolchain prefix. Select `COREMARK_PGO=0` or
`COREMARK_PLAIN=1` as for bare metal. Add `COREMARK_COMPRESSED=1` to the
plain build to enable the C extension. Both plain builds use
`-mcmodel=medany`. The POSIX entry point takes arguments,
so GCC reports a source location mismatch for `main` with branch profiles.
The build rejects profile mismatches in the timed functions.

Run the following commands on Debian in the directory containing the executable.
The first three arguments select the seeds. The fourth sets the iteration
count. Increase it if either run takes less than ten seconds. The last three
arguments select all algorithms, one context and the standard 2,000 bytes
on the stack.

```bash
./coremark-linux.elf 0 0 0x66 30000 7 1 2000
./coremark-linux.elf 0x3415 0x3415 0x66 30000 7 1 2000
```

The POSIX port counts milliseconds. Use its elapsed seconds for throughput
and the CPU frequency for normalization.

## Measuring

Run both standard data sets for at least ten seconds each and retain both
UART logs showing successful validation and the expected seed, list, matrix
and state CRCs. Use the performance run's throughput for the score. Divide
that score by the CPU clock in MHz for CoreMark/MHz. The CPU-facing code and
data BRAM ports run at the same clock as the CPU (1:1). Use a hardware build
without the optional profiling counters.

On the X3, with the [hardware regression environment](../../../fpga/README.md#hardware-regression)
set up:

```bash
ITERATIONS=25000 COREMARK_SEED_SET=performance ./fpga/hw_regression.py --board x3 coremark
ITERATIONS=25000 COREMARK_SEED_SET=validation ./fpga/hw_regression.py --board x3 coremark
```

The examples use 25,000 iterations to allow some margin over the ten-second
minimum. Check the duration of each run. Set `ITERATIONS` to adjust the duration
and keep the other build settings the same across the two runs. The runner judges
each data set independently. It requires the benchmark's validation line, matching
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

CoreMark® 1.0 on the X3 (Alveo X3522PV): the 17 builds of one comparison, from
highest to lowest. All rows use the same hardware build, without the optional
profiling counters, one CoreMark context (one benchmark thread) and Bootlin's GCC
16.2.0 (2026.08-1). The score is the throughput of the first completed run with
the performance data, divided by the core clock. The last column gives the
throughput of the validation run on the same scale. Every run took at least ten
seconds and passed validation.

| Where it runs | How it is compiled | CoreMark/MHz | Validation iterations/s/MHz |
| --- | --- | ---: | ---: |
| Bare metal, on-chip memory | Tuned flags and a CoreMark profile | 6.68 | 6.63 |
| Bare metal, DDR | Tuned flags and a CoreMark profile | 6.43 | 6.31 |
| Bare metal, DDR with the MMU on | Tuned flags and a CoreMark profile | 5.98 | 5.90 |
| Bare metal, on-chip memory | Tuned flags, no profile | 5.95 | 5.89 |
| Bare metal, DDR | Tuned flags, no profile | 5.94 | 5.90 |
| Bare metal, on-chip memory | `COREMARK_PGO=0` flags, no profile | 5.77 | 5.74 |
| Debian Linux | Tuned flags and a CoreMark profile | 5.73 | 5.67 |
| Bare metal, DDR with the MMU on | Tuned flags, no profile | 5.68 | 5.63 |
| Bare metal, DDR | `COREMARK_PGO=0` flags, no profile | 5.55 | 5.52 |
| Bare metal, DDR | Plain `-O3` | 5.54 | 5.48 |
| Bare metal, on-chip memory | Plain `-O3` | 5.53 | 5.49 |
| Debian Linux | Tuned flags, no profile | 5.42 | 5.37 |
| Bare metal, DDR with the MMU on | `COREMARK_PGO=0` flags, no profile | 5.33 | 5.28 |
| Bare metal, DDR with the MMU on | Plain `-O3` | 5.30 | 5.23 |
| Debian Linux | Plain `-O3`, compressed instructions | 5.14 | 5.10 |
| Debian Linux | Plain `-O3` | 5.07 | 5.05 |
| Debian Linux | `COREMARK_PGO=0` flags, no profile | 5.03 | 4.98 |

How it is compiled, without compressed instructions unless the row says so:

- **Tuned flags and a CoreMark profile:** the tuning flags of the default build
  described above. GCC uses the same training profile for the Linux build and
  warns that the source locations for `main` changed.
- **Tuned flags, no profile:** the same optimization and CPU tuning options
  without `-fbranch-probabilities`, `-fprofile-correction` and
  `-Wno-missing-profile`. The Linux build also drops
  `-Wno-error=coverage-mismatch`.
- **`COREMARK_PGO=0` flags, no profile:** the options that this build variable
  selected at the time of the measurement. The Linux build used the same
  options. They add link-time optimization and other code-layout flags and use a
  different `-mtune`.
- **Plain `-O3`:** the architecture and ABI flags and `-O3`, without
  `-funroll-loops`, tuning flags or a profile. Strict aliasing stays on, as
  `-O3` implies.
- **Plain `-O3`, compressed instructions:** the same with the C extension in
  `-march` and with GCC's default code model.

Where it runs. CoreMark's 2,000-byte work buffer is on the stack in every row:

- **Bare metal, on-chip memory:** machine mode, with code, data and stack in BRAM.
- **Bare metal, DDR:** machine mode, with code, data and stack in cached DDR4. The
  MMU, which translates virtual addresses, is off.
- **Bare metal, DDR with the MMU on:** the same in user mode with Sv39
  translation. The benchmark's pages are 4 KiB, and virtual and physical
  addresses are equal.
- **Debian Linux:** a program on one CPU under Debian 13 with Debian's riscv64
  kernel, statically linked with glibc. Its code, data and stack are in cached
  DDR4, with the MMU on.

Bare metal uses FROST's port and counts CPU cycles. Linux uses CoreMark's own
POSIX port and `clock_gettime`. Bare metal ran 20,000 timed iterations for each
data set. On Linux, CoreMark itself chose 11,000.

The bare-metal DDR builds put the stack in DDR with
`-Wl,--defsym=__frost_ddr_stack_bytes=0x100000`. The bare-metal launcher that
turns the MMU on and the scripts that build and start the Linux programs are not
part of this repository.

The CPU-facing on-chip memory ports and the L1 and L2 caches run at the core
clock (1:1). The DDR4 memory clock was 8.3 times the core clock. Scores from DDR
depend on that ratio.

<details>
<summary>The same results in CoreMark's reporting format</summary>

Each line gives the compiler's target and optimization flags, the run settings,
the memory placement and the clock ratios. The lines leave out include paths,
linker script arguments and defines of the port, such as the clock, the memory
sizes and the text that the program prints about itself.

```text
CoreMark/MHz 1.0 : 6.68 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.43 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.98 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--wrap=main --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.95 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.94 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.77 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fno-crossjumping -freorder-blocks-and-partition -flto --param max-completely-peeled-insns=0 --param max-completely-peel-times=0 -mtune=sifive-7-series / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.73 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -Wno-error=coverage-mismatch -mtune=generic-ooo -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.68 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--wrap=main --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.55 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fno-crossjumping -freorder-blocks-and-partition -flto --param max-completely-peeled-insns=0 --param max-completely-peel-times=0 -mtune=sifive-7-series / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.54 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -fstrict-aliasing / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.53 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -fstrict-aliasing / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.42 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.33 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--wrap=main --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fno-crossjumping -freorder-blocks-and-partition -flto --param max-completely-peeled-insns=0 --param max-completely-peel-times=0 -mtune=sifive-7-series / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.30 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--wrap=main -fstrict-aliasing / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.14 / GCC 16.2.0 -O3 -march=rv64imafdc_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -static -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.07 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.03 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fno-crossjumping -freorder-blocks-and-partition -flto --param max-completely-peeled-insns=0 --param max-completely-peel-times=0 -mtune=sifive-7-series -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
```

</details>

CoreMark is a registered trademark of the Standard Performance Evaluation
Corporation (SPEC). The results follow the benchmark's
[run and reporting rules](https://github.com/eembc/coremark#run-rules).

The default build in on-chip memory in detail, 20,000 iterations per data set.
Only the run with the performance data gives a CoreMark score:

| Data set | `seedcrc` | Iterations/s/MHz | UART iterations/s | Cycles/iteration | Total ticks | Elapsed (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Performance | `0xe9f5` | 6.68 (6.682513) | 1076.772108 | 149,644.30 | 2,992,886,066 | 18.574 |
| Validation | `0x18f2` | 6.63 (6.633589) | 1068.888808 | 150,747.96 | 3,014,959,292 | 18.711 |

The single-iteration Verilator BRAM correctness run for that configuration
measured 157,726 ticks.
