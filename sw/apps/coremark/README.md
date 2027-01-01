# CoreMark®

[EEMBC® CoreMark® v1.02](https://github.com/eembc/coremark/tree/v1.02) lives in
`coremark/` at upstream commit `96a71e474305e2ba177bcc5427a46f5429582bc8`.
FROST uses `core_portme.c` and `core_portme.h` for bare metal and the
upstream POSIX port for Linux. The `CoreMark 1.0` result label follows the
upstream reporting rules.

## Build

The default integer bare-metal build runs from on-chip RAM (BRAM) with its workspace on
the stack and without compressed instructions. The project image pins
Bootlin GCC 16.2.0 (2026.08-1). The build uses `-O3` and the RV64 hard-float
ABI. The tuning enables loop unrolling and changes inlining, register
allocation and scheduling. The branch counts come from the separate official
profile data set (1,200 bytes, seeds 8/8/8). The build uses these tuning and
profile flags:

```text
--param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo
```

The integer build includes Zbc and Zbkc for carry-less multiplication.
CoreMark's UART report lists the common RISC-V flags, including the
architecture and ABI, along with the tuning and debug flags. The build
command also includes `EXTRA_CFLAGS`. Retain the compiler and linker
command lines for the run defines, any extra C flags and the linker options.
Both builds verify the release's `coremark.md5` list and all six files it
names. Use `make -C sw/apps/coremark COREMARK_PGO=0 check-sources` to run
just the source check.
The build fails if GCC refuses a branch profile, including one from an
incompatible compiler version. See the [profile training guide](iss/README.md).

The bare-metal capability build (`FROST_PURECAP=1`) uses LLVM and its
hard-float ABI. The default and plain variants omit GCC tuning flags and
branch profiles. The port uses floating-point timing output, so both can
disable the optional C99 integer formats that require `inttypes.h`.

CoreMark reserves 16 bytes for each pair of list pointers. A pair of
capabilities takes 32 bytes. A link wrapper gives the list its own aligned
static storage and preserves the upstream node count, data-size argument
and seeds. The memory label includes `+ static list`. The other algorithms
keep their slices of the stack workspace. Use these runs for correctness
checks. They have a different memory layout from the integer measurements.

| Build variable | Purpose |
| --- | --- |
| `COREMARK_PGO=0` | Omit branch profiles. The default is `1` for GCC. The capability build requires `0` and selects it automatically |
| `COREMARK_PLAIN=1` | In the integer build, use GCC's `-O3` without tuning, profiles or explicit loop unrolling. The final `-fstrict-aliasing` cancels the common flags' `-fno-strict-aliasing` |
| `MEM_CONFIG=ddr` | Place code and static data in cached DDR. The default scalar stack stays in BRAM |
| `COREMARK_DDR_STACK=1` | Place the stack and workspace in cached DDR too. Requires `MEM_CONFIG=ddr`. The program reports `DDR (stack)`. The reservation is `FROST_DDR_STACK_BYTES` (default 1 MiB) |
| `COREMARK_SV39=1` | Run in user mode with Sv39 translation. Requires `MEM_CONFIG=ddr` and selects the DDR stack |
| `APP_TUNE_FLAGS` | Replace the entire tuning and profile flag list. For a profiled build, retain the profile flags shown above. Plain builds ignore this variable. |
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
`-mcmodel=medany`. The POSIX entry point takes arguments. The profile guard
allows GCC's source-location warning for that entry point and rejects
profile mismatches in the timed functions.

Run the following commands on Linux in the directory containing the executable.
The first three arguments select the seeds. The fourth sets the iteration
count. These examples use 30,000 iterations. The X3 record uses 20,000.
Increase the count if either run takes less than ten seconds. The fifth
argument, `7`, enables all three algorithms. This build fixes one context
and a 2,000-byte stack buffer at compile time and ignores the last two
arguments.

```bash
./coremark-linux.elf 0 0 0x66 30000 7 1 2000
./coremark-linux.elf 0x3415 0x3415 0x66 30000 7 1 2000
```

The POSIX port counts milliseconds. Use its elapsed seconds for throughput
and the CPU frequency for normalization.

## Measuring

Run both standard data sets for at least ten seconds each. Use a 2,000-byte
buffer with seeds `0,0,0x66` for performance and
`0x3415,0x3415,0x66` for validation. Retain both logs with successful
validation, the seed and algorithm CRCs and the iteration-dependent final
CRC. Use the performance run's throughput for the score. Divide
that score by the CPU clock in MHz for CoreMark/MHz. The CPU-facing code and
data BRAM ports run at the same clock as the CPU (1:1). Use a hardware build
without the optional profiling counters.

Set up the [FPGA runner](../../../fpga/README.md#hardware-regression)
and the [Linux NFS roots](../../../docs/ubuntu_nfsroot.md#coremark-executables).
To match the X3 record, set the
[CPU clock divider](../../../fpga/README.md#divided-clock-builds) to 2
and turn profiling counters off. Export `FROST_CPU_CLK_HZ` with the
value printed for that build. Use 20,000 iterations per data set.
At the default X3 clock only the on-chip thresholds apply.

From the repository root, run the first command for all pairs or the
second for the Linux checks and the plain `-O3` pair with the C extension
disabled for the benchmark sources. Each command selects the configured
Linux systems unless `--linux-system` selects one.

```bash
./fpga/hw_regression.py --board x3 --timeout 4200 coremark
./fpga/hw_regression.py --board x3 --timeout 100 --coremark-variant linux-o3
```

Use any entry in this table with `--coremark-variant`. Repeat the option
to select more than one pair. Each selection runs performance and validation.
The default full regression and subsets measure each selected data set once.
Add `--coremark-json PATH` or `--coremark-baseline PATH` to the full matrix
for a record session and pass the programmed image digest with
`--coremark-image-sha256 SHA256`. Select one Linux system with
`--linux-system`. A record session measures the whole table once in each of
three rounds, with a fresh boot of that Linux system in each round. Both
official data sets must pass validation in every round. The published score
comes from the middle performance run for that build, with validation from
the same round.

| Environment | Tuned with profiles | Tuned without profiles | Plain GCC `-O3` |
| --- | --- | --- | --- |
| On-chip code, data and stack | `bram-pgo` | `bram-tuned` | `bram-o3` |
| Cached DDR code, data and stack, translation off | `ddr-pgo` | `ddr-tuned` | `ddr-o3` |
| Cached DDR in user mode with 4 KiB Sv39 pages | `sv39-pgo` | `sv39-tuned` | `sv39-o3` |
| Linux, single process on CPU 0 | `linux-pgo` | `linux-tuned` | `linux-o3` |
| Linux, compressed instructions on CPU 0 | — | — | `linux-o3-rvc` |

The last row adds compressed instructions to the plain Linux build. Both use
`-mcmodel=medany`. Each Linux system runs its
[NFS root checks](../../../docs/ubuntu_nfsroot.md#coremark-executables) before
its benchmarks. When both run, each has its own result file. A bare-metal
subset requires only the FPGA setup.

Leave compiler, memory and data set overrides unset. The runner uses the
larger of the board's usual iteration count and the count needed for ten
seconds at eight iterations/s/MHz. Set `ITERATIONS` to override the count
on both ports. Elapsed time can vary between runs.

Publication also requires the ABI, code model, carry-less multiply extensions
and default optimization settings described in the benchmark guide.

The [X3 record](scores.json) gives the commit of the checkout that built
the programs, the target, Linux system, CPU and DDR clocks, compiler, flags,
program digests, iterations, time and CRCs. New records retain every round,
its timer ticks and the programmed image digest. The four reference
CRCs cover the seed, list, matrix and state in that order. The final CRC
also depends on the iteration count. The [runner options](../../../fpga/README.md#coremark-results)
cover comparisons and partial records.
The publisher checks the effective optimization level, the profile setting and
the build defines before updating the record and guides. Include paths and
linker scripts can contain text that resembles a compiler option.

For one system the full X3 command writes `sw/apps/coremark/coremark-results-x3.json`
on success. The single-pair command writes
`sw/apps/coremark/coremark-results-x3.partial.json` and leaves any earlier
complete file in place. To update the reference and both README files,
run the full matrix with an explicit `--coremark-json PATH` and the image
digest, confirm that it wrote the complete file, then run
`python3 -m fpga.coremark_docs PATH`.

`scripts/coremark_sweep.py` runs and archives cycle-exact simulations across
seed sets, link orders, compressed code and memory tiers. Each simulation
uses one iteration and a synthetic timer. The sweep archives the sources
and the upstream checksum list with each set of simulated cycle counts.
These diagnostics are ineligible for benchmark scoring. The sweep uses
branch profiles by default. `--pgo 0` keeps the tuning flags and disables
profile use. Both settings archive non-ignored untracked files and check
profile files for edits after each successful simulation. If you use
`--tune-flags`, check the recorded flags to see which options were active.

The source fingerprint covers the Git revision, saved patch, untracked
files, benchmark inputs and any separate copies in `profiles/`. Only
`--pgo 1` creates that directory. Artifact hashes in `result.json` describe
the saved copies. An edit restored between source checks can go undetected,
so the archive cannot establish which bytes a concurrent compiler read.
Set `--output` to an unused path outside the checkout. The sweep puts the
resolved Docker image ID in `manifest.json` and uses that ID for every run.

The native simulator and demo require the UART log to open with the port's
blank line and a single startup banner. The banner must agree with the
reported iteration count and simulation clock. Upstream validation must
precede the terminal `<<PASS>>` line.

## Benchmark results

The [CoreMark® 1.0 record](scores.json) covers the complete CoreMark group
at FROST revision `e56b582c58f1` on the X3 (Alveo X3522PV).
All 13 builds use the same hardware without the optional profiling
counters, one benchmark thread and GCC 16.2.0.
The table sorts the scores by throughput on the performance data, divided by
the CPU clock in MHz. The last column gives the validation throughput on the
same scale. Each run lasts at least ten seconds and passes validation.

| Where it runs | How it is compiled | CoreMark/MHz | Validation iterations/s/MHz |
| --- | --- | ---: | ---: |
| Bare metal, DDR with the MMU off | Tuned flags and a CoreMark profile | 7.09 | 6.99 |
| Bare metal, on-chip memory | Tuned flags and a CoreMark profile | 6.92 | 6.86 |
| Bare metal, DDR with the MMU on | Tuned flags and a CoreMark profile | 6.60 | 6.46 |
| Bare metal, DDR with the MMU off | Tuned flags, no profile | 6.53 | 6.46 |
| Debian Linux | Tuned flags and a CoreMark profile | 6.41 | 6.33 |
| Bare metal, DDR with the MMU on | Tuned flags, no profile | 6.22 | 6.16 |
| Bare metal, DDR with the MMU off | Plain `-O3` | 6.11 | 6.04 |
| Bare metal, on-chip memory | Tuned flags, no profile | 6.10 | 6.08 |
| Debian Linux | Tuned flags, no profile | 6.06 | 6.01 |
| Bare metal, on-chip memory | Plain `-O3` | 5.83 | 5.80 |
| Bare metal, DDR with the MMU on | Plain `-O3` | 5.82 | 5.77 |
| Debian Linux | Plain `-O3`, compressed instructions | 5.72 | 5.67 |
| Debian Linux | Plain `-O3` | 5.63 | 5.55 |

How it is compiled. Only the row marked "compressed instructions" enables
the C extension for the benchmark sources.

- **Tuned flags and a CoreMark profile:** the tuning flags of the default build
  described above. Both ports use the same training profile.
- **Tuned flags, no profile:** the same optimization and CPU tuning options
  without `-fbranch-probabilities`, `-fprofile-correction` and
  `-Wno-missing-profile`. The Linux build also drops
  `-Wno-error=coverage-mismatch`.
- **Plain `-O3`:** the architecture and ABI flags and `-O3`, without
  `-funroll-loops`, tuning flags or a profile. Strict aliasing stays on, as
  `-O3` implies.
- **Plain `-O3`, compressed instructions:** the same with the C extension in
  `-march`.

Where it runs. CoreMark's 2,000-byte work buffer is on the stack in every row:

- **Bare metal, on-chip memory:** machine mode, with code, data and stack in BRAM.
- **Bare metal, DDR with the MMU off:** machine mode, with code, data and stack in
  cached DDR4. The program uses physical addresses directly. When enabled, the
  memory management unit (MMU) translates virtual addresses to physical addresses.
- **Bare metal, DDR with the MMU on:** the port sets up Sv39 in machine mode
  and runs CoreMark in user mode. The benchmark's pages are 4 KiB, and
  virtual and physical addresses are equal.
- **Ubuntu and Debian:** a program on one CPU under the distribution's
  RISC-V kernel, statically linked with musl. Its code, data and stack are
  in cached DDR4, with the MMU on.

Bare metal uses FROST's port and counts CPU cycles. Linux uses CoreMark's own
POSIX port and `clock_gettime`. The record lists the iteration count for
each data set. The bare-metal DDR builds reserve a 1 MiB stack. The CPU-facing
on-chip memory ports and the L1 and L2 caches run at the core clock (1:1).
The DDR4 memory clock is 8.3 times the core clock. Bare-metal DDR and Linux
scores depend on that ratio. The hardware measured here was built with RVY, and
the programs use integer pointers.
These results cannot predict your program's throughput.

<details>
<summary>The same results in CoreMark's reporting format</summary>

<!-- coremark-reports -->

Each line gives the performance score, compiler options, memory placement
and clock ratios. It omits include paths (`-I`), linker scripts (`-T`), UART
and profiling counter settings, the CPU clock, capacity defines, the DDR
capacity symbol and the strings that the port prints about itself.

```text
CoreMark/MHz 1.0 : 7.09 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.92 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.60 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DCOREMARK_SV39 -Wl,--gc-sections -lgcc -Wl,--wrap=main -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.53 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.41 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -Wno-error=coverage-mismatch -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.22 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DCOREMARK_SV39 -Wl,--gc-sections -lgcc -Wl,--wrap=main -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.11 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -fstrict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.10 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.06 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.83 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -fstrict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.82 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -fstrict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DCOREMARK_SV39 -Wl,--gc-sections -lgcc -Wl,--wrap=main -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.72 / GCC 16.2.0 -march=rv64imafdc_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -fstrict-aliasing -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.63 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -fstrict-aliasing -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
```

</details>

CoreMark is a registered trademark of the Standard Performance Evaluation
Corporation (SPEC). The results follow the benchmark's
[run and reporting rules](https://github.com/eembc/coremark/tree/v1.02#run-rules).

### The default build in on-chip memory in detail

Only the run with the performance data gives a CoreMark score.

| Data set | `seedcrc` | Iterations | Iterations/s/MHz | Iterations/s | Cycles/iteration | Total ticks | Elapsed (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Performance | `0xe9f5` | 20,000 | 6.92 (6.920455) | 1115.112363 | 144,499.17 | 2,889,983,420 | 17.935 |
| Validation | `0x18f2` | 20,000 | 6.86 (6.855967) | 1104.721238 | 145,858.35 | 2,917,166,910 | 18.104 |

<!-- /coremark-details -->
