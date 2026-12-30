# FROST

**F**PGA **R**ISC-V **O**pen-sourced in **S**ystemVerilog by **T**woSigma

FROST is a two-wide, out-of-order RISC-V processor for FPGAs, written in
SystemVerilog. It reaches **7.10 [CoreMark®/MHz](#coremark)** on bare metal
with DDR and the MMU off, using tuned flags and a CoreMark branch profile. Its
best score on Debian Linux is 6.41.

It implements RV64GCB with machine, supervisor, and user modes and Sv39 virtual
memory. The board builds add V with VLEN 256 and the RVY (CHERI) capability
instructions with Zyhybrid: the hart leaves reset in integer pointer mode,
where existing software runs unchanged. `--no-rvy` builds without RVY (see the
[FPGA guide](fpga/README.md#rvy-design)). The VCU118 build accepts `--vlen`
128, 256, or 512. The AMD Alveo X3522PV configuration boots Debian 13 with
Debian's unmodified riscv64 kernel, mounting its root filesystem over NFS
through its own 10 Gigabit Ethernet NIC.

[![FROST architecture: two-wide out-of-order CPU, Sv39 translation, X3 cache hierarchy, and system peripherals](docs/diagrams/frost-architecture.svg)](docs/diagrams/frost-architecture.svg)

The diagram shows the X3 configuration; click it for the full-size version.

## Highlights

- Debian 13 with systemd on an NFS root filesystem; the
  [Debian guide](docs/debian_nfsroot.md) walks through the setup. A Linux
  driver for the memory error unit reports DDR ECC errors, scrubs corrected
  lines, and patrols memory in the background.
- A 10 Gigabit Ethernet NIC with FROST's own MAC and PCS, descriptor-ring DMA
  that is coherent with the data caches, and a Linux driver. It supports
  scatter-gather transmit, checksum offload, TCP segmentation, configurable
  receive buffering, 802.3x flow control, and packet and error counters.
- Continuous testing of architecture, simulation, formal, and synthesis.
  See the [test guide](tests/README.md#ci-integration) for the job selection.
- A reusable CPU: `cpu_top` packages the core, its MMUs, and the caches as one
  single-clock module with an AXI4 memory master. In the SoC, the NIC and the
  DMA test engine attach over AXI4: their DMA bursts enter the coherent data
  caches through a bridge, and their registers sit on AXI4-Lite.
- An open-source flow: simulation (Verilator and cocotb), synthesis checks
  (Yosys), and formal proofs (SymbiYosys) run in a pinned Docker image, and
  OpenROAD takes the design from synthesis to GDS on the FreePDK45 process,
  with SRAM macros that OpenRAM generates for the caches, the instruction and
  data memories, and the NIC's buffers; the [ASIC guide](asic/README.md) lists
  what the flow reduces or mocks. AMD Vivado is needed only for the FPGA
  itself: building bitstreams and programming and loading the board.
- A cycle-approximate [performance model](perf-modeling/README.md) of the CPU
  and memory system for design-space sweeps, with RTL event capture and a
  CoreMark IPC comparison against the RTL. Architectural HPM counters 3-10
  report retired branches, mispredictions, L1 instruction TLB misses, data MMU
  walk requests (misses past both the DTLB and its S1 cache), L1D permission
  misses, store-queue capacity stalls, cycles, and retired
  instructions. Alternate events on counters 3–8 cover L1I refills, L2
  demand and prefetch misses, page-walker busy cycles, `sfence.vma` and
  `sinval.vma` TLB invalidations, and CSR requests to flush translation state.
  CSR flush requests can preserve TLB entries. Linux `perf` uses the
  OpenSBI PMU mapping, with Sscofpmf overflow interrupts for `perf record`
  sampling and per-privilege filtering. Optional custom profiling counters
  report stall causes, occupancy, and cache traffic.
- FreeRTOS and all nine EEMBC CoreMark-PRO workloads.
- A [VS Code extension](tools/vscode-frost/README.md) that programs the FPGA,
  builds and loads software, and debugs it with source breakpoints and a
  two-way serial console, locally or over Remote-SSH.
- Native SystemVerilog rather than RTL generated from Chisel or SpinalHDL,
  with optional Xilinx primitives and board integration kept separate.
- The Apache 2.0 license.

## CoreMark®

| CoreMark/MHz | Where it runs | How it is compiled |
| ---: | --- | --- |
| 7.10 | Bare metal, DDR with the MMU off | Tuned flags and a CoreMark profile |
| 6.92 | Bare metal, on-chip memory | Tuned flags and a CoreMark profile |
| 6.56 | Bare metal, DDR with the MMU on | Tuned flags and a CoreMark profile |
| 6.53 | Bare metal, DDR with the MMU off | Tuned flags, no profile |
| 6.41 | Debian Linux | Tuned flags and a CoreMark profile |
| 6.22 | Bare metal, DDR with the MMU on | Tuned flags, no profile |
| 6.11 | Bare metal, DDR with the MMU off | Plain `-O3` |
| 6.10 | Bare metal, on-chip memory | Tuned flags, no profile |
| 6.06 | Debian Linux | Tuned flags, no profile |
| 5.84 | Bare metal, on-chip memory | Plain `-O3` |
| 5.83 | Bare metal, DDR with the MMU on | Plain `-O3` |
| 5.73 | Debian Linux | Plain `-O3`, compressed instructions |
| 5.63 | Debian Linux | Plain `-O3` |

These single-threaded CoreMark® 1.0 results use GCC 16.2.0 on one X3 build.
Code, data and stack are together in on-chip memory (1:1 memory/core) or
cached DDR4 (8.3:1). Bare-metal DDR and Debian scores depend on that ratio.
The caches run at 1:1. With the MMU on, the bare-metal program sets up Sv39
in machine mode, then runs CoreMark in user mode. Debian runs the static
POSIX program.

Tuned builds enable loop unrolling and change inlining, register allocation
and scheduling. Profile-guided builds also use branch counts from CoreMark's
separate training data. The [full guide](sw/apps/coremark/README.md#benchmark-results)
adds the validation throughput for all 13 configurations. The
[record](sw/apps/coremark/scores.json) identifies the measured FROST revision
(`c2ea4375b0d8`) and gives its flags, image hashes and timings.

With plain `-O3` on Debian, CoreMark scored 5.73 with the C extension enabled
for its sources and 5.63 with it disabled. All other rows use the latter
setting for the benchmark sources. CoreMark uses a 2,000-byte work buffer.
These results cannot predict your program's throughput.

<details><summary>Full reporting lines</summary>

Each line gives the performance score, compiler options, memory placement
and clock ratios. It omits include paths (`-I`), linker scripts (`-T`), UART
and profiling counter settings, the CPU clock, capacity defines, the DDR
capacity symbol and the strings that the port prints about itself.

```text
CoreMark/MHz 1.0 : 7.10 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.92 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.56 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DCOREMARK_SV39 -Wl,--gc-sections -lgcc -Wl,--wrap=main -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.53 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.41 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -fbranch-probabilities -fprofile-correction -Wno-missing-profile -mtune=generic-ooo -Wno-error=coverage-mismatch -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.22 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DCOREMARK_SV39 -Wl,--gc-sections -lgcc -Wl,--wrap=main -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.11 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -fstrict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU off, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.10 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -funroll-loops -fno-strict-aliasing --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 6.06 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB -fstrict-aliasing -fselective-scheduling -mtune=generic-ooo -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.84 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -fstrict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -Wl,--gc-sections -lgcc / On-chip code, data and stack, 1:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.83 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -Wall -Wextra -nostdlib -nostartfiles -ffreestanding -static -fno-pie -no-pie -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables -ffunction-sections -fdata-sections -O3 -fno-strict-aliasing -fstrict-aliasing -DITERATIONS=20000 -DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DCOREMARK_SV39 -Wl,--gc-sections -lgcc -Wl,--wrap=main -Wl,--defsym=__frost_ddr_stack_bytes=0x100000 / DDR4 code, data and stack, MMU on, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.73 / GCC 16.2.0 -march=rv64imafdc_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -fstrict-aliasing -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
CoreMark/MHz 1.0 : 5.63 / GCC 16.2.0 -march=rv64imafd_zicsr_zicntr_zifencei_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause -mabi=lp64d -mcmodel=medany -static -O3 -fstrict-aliasing -DMEM_METHOD=MEM_STACK -DMULTITHREAD=1 / DDR4 code, data and stack, Debian Linux, 8.3:1 memory, 1:1 cache
```

</details>

CoreMark is a registered trademark of the Standard Performance
Evaluation Corporation (SPEC).

## Quick Start

You don't need an FPGA to try FROST. On an x86-64 Linux host with Git, Docker,
and Python 3.12 or newer:

```bash
git clone --recurse-submodules https://github.com/twosigma/frost.git
cd frost
docker build -t frost .                   # build the toolchain image
./scripts/frost.py doctor                 # check the setup (read-only)
./scripts/frost.py cocotb hello_world     # simulate the SoC running Hello World
```

The first image build compiles GCC, Verilator, Yosys, QEMU, Spike, and other
tools from source, so expect it to take a while; `doctor` reports when a
change to the Dockerfile calls for a rebuild. The last command compiles the
program, simulates the full SoC in Verilator, and prints `Frost: Hello, world!`
from the simulated UART. `scripts/frost.py` runs each tool inside the image as
your user, so build outputs stay yours. Use it for every simulation, formal,
and lint run.

Other programs to simulate:

```bash
./scripts/frost.py cocotb directed_traps      # directed M-mode trap and interrupt tests
./scripts/frost.py cocotb isa_test            # ISA self-test
./scripts/frost.py cocotb coremark            # CoreMark benchmark
./scripts/frost.py cocotb coremark_pro_core   # CoreMark-PRO core workload
./scripts/frost.py cocotb freertos_demo       # FreeRTOS demo
./scripts/frost.py cocotb ddr_heap_test       # multi-MB malloc through the caches into DDR
./scripts/frost.py cocotb frost_cache         # cache hierarchy unit bench
./scripts/frost.py cocotb --list-tests        # every simulation target

# Run a program from cached DDR instead of on-chip BRAM
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb hello_world

# Write waveforms (tests/dump.fst)
WAVES=1 ./scripts/frost.py cocotb directed_traps

# Open a shell inside the image
./scripts/frost.py shell
```

## Try it without an FPGA

A standalone C++ Verilator runner simulates the `frost` SystemVerilog RTL with
live UART output and no Python in the clock loop. On full CI runs, `test-native`
compares BRAM and DDR `hello_world` and BRAM CoreMark with live, unseeded
cocotb runs. It checks the staged images, measured cycle totals, CoreMark ticks
and every Run 1 CPU UART write before the TX FIFO. Each run must also meet
its workload's completion and validation checks.
Run `./scripts/frost.py run python3 tests/test_native_sim.py --all` for the
full comparison, which adds DDR CoreMark and `hello_world` checkpoint replay
in both memory configurations.

```bash
./scripts/frost.py native hello_world
./scripts/frost.py native coremark --threads 4
./scripts/frost.py native coremark --mem-config ddr --threads 4
```

With the `frost` development image built first (`docker build -t frost .`, see
[Quick Start](#quick-start)) and the CoreMark submodule initialized,
`demo/Dockerfile` packages baseline x86-64 simulator binaries (`1`, `4`, and `8`
threads) and prebuilt programs into a small standalone runtime container
(`frost-demo:local`). On full CI runs, `test-demo-image` builds and runs it.

```bash
git submodule update --init --recursive sw/apps/coremark/coremark
docker build -f demo/Dockerfile -t frost-demo:local .
docker run --rm -it -e COLORTERM frost-demo:local
```

The container runs for about five minutes on four cores. A
[ray tracer](sw/apps/raytrace) draws its picture (a glossy red sphere and a
glossy blue sphere on a tiled floor under a sunset) in the terminal row by row as
the simulated CPU computes it, while a status line shows the rows done, the
time left, and the core at work (instructions per cycle, branch predictions
that hit, reorder-buffer entries in use, cycles that retire two instructions).
One CoreMark iteration follows, reported as passed and in how many cycles,
then a table of what the core did in each program, counted over the ray
tracer's rendering and CoreMark's timed loop. Both
programs check their own results. A computer too slow to draw the full picture
in about six minutes gets the small one and says so (`--full` keeps the full
one). `--quick` runs the small picture. `--raw` prints the UART output of
both `hello_world` and CoreMark. Use `--app hello_world` or `--app coremark`
to select one. `--help` lists the options.

The demo recognizes the `TERM` families `xterm`, `screen`, `tmux`, `rxvt`,
`vt100` and later, `linux`, `alacritty`, `kitty`, `foot`, `wezterm`, `ghostty`,
`konsole`, `gnome`, `st`, `iterm`, and `iterm2`. The check ignores dash
suffixes and accepts any name starting with `xterm`, `screen`, or `rxvt`.

On a recognized terminal, automatic mode uses 24-bit color if `COLORTERM` is
`truecolor` or `24bit` or `TERM` names direct color. Otherwise it uses the
nearest fixed xterm palette entries (16–255) without dithering. When it draws the
picture in this fallback mode, it prints a hint below it to use
`-e COLORTERM=truecolor` or `--truecolor`. In automatic mode, a nonempty
`NO_COLOR`, an unset or unrecognized `TERM` (such as `tty33`, `dumb`, or
`unknown`), or redirected stdout gives plain text. `--truecolor` and
`--256` explicitly select color even in these cases, with cursor controls
disabled.

With `docker run -t`, Docker sets `TERM=xterm` by default. Pass `-e TERM` to
forward the shell's value. `-e COLORTERM` forwards the shell's color setting,
and `-e COLORTERM=truecolor` sets it explicitly.

The renderer reads the terminal width and scales the picture down by a whole
factor to fit. The full picture needs 77 columns at its original size and 39
when scaled down. The quick picture needs 25 columns. Below the minimum width
for the selected size, the renderer omits the picture.

Every clock cycle evaluates the hardware model in software; RTL simulation is
far slower than hardware. See [hw/sim/native/README.md](hw/sim/native/README.md)
for what runs, how it compares with the cocotb flow, what the summary figures
mean, and how to run other applications.

## Running on the FPGA

FPGA builds and board tools run natively on a host with Vivado 2025.2 and the
[RISC-V toolchain](docs/tooling.md#shared-risc-v-toolchain):

```bash
# 1. Build the bitstream (takes hours)
./fpga/build/build.py x3

# 2. Program the FPGA
./fpga/program_bitstream/program_bitstream.py x3

# 3. Load software; this doesn't touch the bitstream
./fpga/load_software/load_software.py x3 hello_world
./fpga/load_software/load_software.py x3 coremark
./fpga/load_software/load_software.py x3 isa_test

# CoreMark-PRO: -v1 validates results, -v0 measures performance
./fpga/load_software/load_software.py x3 coremark_pro_core -v1
./fpga/load_software/load_software.py x3 coremark_pro_radix2 -v1
```

The UART console runs at 115200 baud, 8N1; the VS Code extension has a
built-in serial terminal. The [FPGA guide](fpga/README.md) covers target
selection, debugging, and the hardware regression, and the
[Debian guide](docs/debian_nfsroot.md) covers booting Linux.

## Architecture

### Supported RISC-V Extensions

The table summarizes the supported extensions and privilege modes. G comprises
IMAFD, Zicsr, and Zifencei. The Linux device tree for a vector build advertises
`Zve32x`, `Zve32f`, `Zve64x`, `Zve64f`, `Zve64d`, and the `Zvl*b` extensions
through the configured VLEN.

X3 uses four vector floating-point lanes by default. VCU118 uses two
when vectors are enabled. The [FP lane setting](fpga/build/README.md)
controls how many elements can run together at a given VLEN.

| Extension        | Description                                    |
|------------------|------------------------------------------------|
| **RV64I**        | Base 64-bit integer instruction set |
| **M**            | Integer multiply/divide                        |
| **A**            | Atomic memory operations (LR/SC, AMO; word and doubleword) |
| **F**            | Single-precision floating-point (32-bit)       |
| **D**            | Double-precision floating-point (64-bit)       |
| **Zfh, Zfhmin**  | Half-precision floating-point (16-bit), and its subset of loads, stores, moves and conversions to and from single and double precision |
| **Zfbfmin**      | Scalar BF16 conversions to and from single precision (`fcvt.s.bf16`, `fcvt.bf16.s`); enabled by default (`FROST_ZFBFMIN=0` opts out on scalar builds; vector builds also require `FROST_VECTOR_ZVFBFWMA=0`) |
| **Zfa**          | Additional floating-point instructions: `fli`, `fminm`/`fmaxm`, `fround`/`froundnx` and `fleq`/`fltq` at half, single and double precision, and `fcvtmod.w.d` |
| **C**            | Compressed instructions (16-bit encodings) |
| **Zcb**          | Compressed byte/halfword loads and stores, `c.zext.*`, `c.sext.*`, `c.not`, `c.mul`, expanded at instruction fill |
| **Zcmop**        | Compressed may-be-operations `c.mop.n`, which write no register |
| **B**            | Bit manipulation (B = Zba + Zbb + Zbs)         |
| **V**            | Vector extension (ELEN 64). X3 has VLEN 256 bits. VCU118 vector builds support VLEN 128, 256, or 512 bits (default 256). Integer, fixed-point, floating-point, mask and permutation instructions and every vector load and store form. |
| **Zvfhmin**      | Vector half-precision floating-point conversions (`vfwcvt.f.f.v`, `vfncvt.f.f.w`) |
| **Zvfh**         | Vector half-precision floating-point arithmetic, compares, reductions, moves and conversions at SEW 16 |
| **Zvfbfmin**     | Vector BF16 conversions to and from single precision (`vfwcvtbf16.f.f.v`, `vfncvtbf16.f.f.w`); enabled by default on vector builds (`FROST_VECTOR_ZVFBFMIN=0` with `FROST_VECTOR_ZVFBFWMA=0` opts out) |
| **Zvfbfwma**     | Vector BF16 widening fused multiply-accumulate (`vfwmaccbf16.vv`, `vfwmaccbf16.vf`); enabled by default on vector builds (`FROST_VECTOR_ZVFBFWMA=0` opts out) |
| **Zvbb, Zvkb**   | Vector basic bit-manipulation (`vandn`, `vbrev`, `vbrev8`, `vrev8`, `vclz`, `vctz`, `vcpop`, `vrol`, `vror`, `vwsll`) and its cryptography subset (`Zvkb`) |
| **Zvbc**         | Vector carry-less multiplication (`vclmul`, `vclmulh`) at SEW 64 |
| **Zvkned**       | Vector AES encryption/decryption rounds and key schedules (`vaes*`) |
| **Zvknha, Zvknhb** | Vector SHA-256 (SEW 32) and SHA-512 (SEW 64) compression and message schedules (`vsha2*`) |
| **Zvkg**         | Vector GCM/GMAC carry-less multiply-accumulate (`vghsh.vv`, `vgmul.vv`) |
| **Zvkt**         | Data-independent execution latency for the Zvkt vector instructions |
| **Zvkn, Zvknc, Zvkng** | Vector NIST cryptography suites (`Zvkn` = `Zvkned` + `Zvknhb` + `Zvkb` + `Zvkt`, `Zvknc` = `Zvkn` + `Zvbc`, `Zvkng` = `Zvkn` + `Zvkg`) |
| **Zvdot4a8i** | Draft vector packed 4x8-bit integer dot products with 32-bit accumulation at SEW 32 (formerly `Zvqdotq`). The `vdot4a*` mnemonics share encodings with the earlier `vqdot*` mnemonics. |
| **Zvvmtls, Zvvmttls** | Order-preserving and transposing vector tile loads and stores (`vmtl.v`, `vmts.v`, `vmttl.v`, `vmtts.v`) |
| **Zvvi16i32mm, Zvvi8i32mm, Zvvi4i32mm** | Integer matrix multiply-accumulate with 32-bit results (`vwmmacc.vv`, `vqmmacc.vv`, `v8wmmacc.vv`) |
| **Zvvbf16fp32mm** | BF16 matrix multiply-accumulate with FP32 results (`vfwmmacc.vv`) |
| **Zicsr**        | CSR access instructions                        |
| **Zicntr**       | Base counters (cycle, time, instret)           |
| **Zihpm**        | Performance counters `hpmcounter3`-`10`, gated by `mcounteren`/`scounteren` |
| **Zifencei**     | Instruction fence                              |
| **Zicond**       | Conditional zero                               |
| **Zbkb**         | Bit manipulation for crypto                    |
| **Zbc**          | Carry-less multiplication (clmul, clmulh, clmulr) |
| **Zbkc**         | Carry-less multiplication for crypto (clmul, clmulh) |
| **Zbkx**         | Crossbar permutations of nibbles and bytes (xperm4, xperm8) |
| **Zihintpause**  | Pause hint for spin-wait loops                 |
| **Zihintntl**    | Non-temporal locality hints (`ntl.*`, `c.ntl.*`), retired as no-ops |
| **Zimop**        | May-be-operations `mop.r.n`/`mop.rr.n`, which write zero to rd |
| **Zawrs**        | `wrs.nto`/`wrs.sto` retire at once; `wrs.nto` traps below M with `mstatus.TW` set |
| **Zicboz**       | Cache-block zero (`cbo.zero`, 64-byte blocks of cached DDR and low BRAM) |
| **Zicbom**       | Cache-block management for 64-byte blocks of coherent DDR through cacheable, NC, or IO mappings. Every permitted `cbo.inval` executes as `cbo.flush` at every privilege, so `cbo.clean`, `cbo.flush` and `cbo.inval` all write dirty coherent data back to DDR before completing, and `cbo.flush` and `cbo.inval` evict coherent data copies. Below M-mode, the applicable `menvcfg.CBIE` and `senvcfg.CBIE` fields still gate legality (`00` traps, `10` stores `00`, `01` and `11` are permitted) and keep reading back `11` when written. On systems with a coherent DDR cache, CPU and device accesses to DDR share L2. Non-cacheable and I/O reads of DDR can still hit there: writing dirty data back on `cbo.inval` prevents an invalidation from discarding an NC/IO store or coherent device write held in L2. The device tree declares `riscv,cbom-block-size = <64>`. Instruction-cache synchronization uses `fence.i`. |
| **Zicbop**       | Cache-block prefetch hints (`prefetch.i/r/w`), executed as no-ops |
| **Machine Mode** | M-mode privilege (mret, wfi, ecall, ebreak)    |
| **Supervisor Mode** | S-mode privilege, trap delegation, Sv39 virtual memory, Sstc timers |
| **Smaia, Ssaia** | AIA CSRs and machine/supervisor IMSIC files with 63 identities |
| **Smstateen, Ssstateen** | Machine state-enable controls for supervisor environment, AIA and state-enable CSRs; `sstateen0`-`3` are read-only zero |
| **Sscofpmf**     | HPM counter overflow (OF, `scountovf`, local counter-overflow interrupt 13) and MINH/SINH/UINH privilege filtering on counters 3..10 |
| **Ssnpm**        | With MXR clear, `senvcfg.PMM` selects PMLEN 0, 7 or 16 for effective U-mode data accesses, including MPRV with MPP=U. Scalar loads, stores, AMOs, LR/SC, CBOs and vector element accesses replace the top PMLEN address bits by sign extension under Sv39 or zeros under Bare. MXR disables masking. Instruction fetch ignores PMM. In the hybrid RVY build it applies in integer pointer mode only, ahead of the `ddc` check; the purecap RVY build has no pointer masking and `senvcfg.PMM` reads zero. |
| **Supm**         | U-mode pointer masking supplied by Ssnpm and exposed by the pinned Debian 7.3 Linux kernel (`CONFIG_RISCV_ISA_SUPM`) through `prctl(PR_SET_TAGGED_ADDR_CTRL)` |
| **Sstvala**      | An illegal-instruction exception writes the faulting instruction's bits to `mtval` or `stval`, a compressed instruction's 16 bits zero-extended; an instruction or data access, misaligned or page fault, a failed bus response included, writes the faulting virtual address |
| **Ssu64xl**      | UXLEN is 64: `mstatus.UXL` and `sstatus.UXL` read 2 and cannot change |
| **Svade**        | Software-managed accessed and dirty bits: an access that needs one set raises a page fault |
| **Svinval**      | Fine-grained address-translation cache invalidation (`sinval.vma`, `sfence.w.inval`, `sfence.inval.ir`) |
| **Svnapot**      | 64 KiB NAPOT leaf PTEs (N = 1, PPN[3:0] = 1000 at level 0): each page translates with PPN[3:0] = VA[15:12] and fills the TLBs as a 4 KiB entry; every other N encoding is a page fault |
| **Svpbmt**       | With `menvcfg.PBMTE` enabled, PTE bits 62:61 select the memory type. Scalar NC and IO loads issue uncached at the ROB head. Interrupts and debug halts wait for an accepted IO load to retire. They can interrupt and replay an NC memory load. DDR mappings require a configured alias into the coherent DMA port: on systems with a coherent DDR cache, CPU and device accesses to DDR share L2. Non-cacheable and I/O reads of DDR can still hit there. The X3 and VCU118 maps configure one, the VCU118's above 4 GiB. Device mappings need none. AMO/LR/SC, `cbo.zero` and fetch on NC or IO pages are access faults |
| **Svvptc**       | A PTE changed from invalid to valid becomes visible to the walker within a bounded time without `sfence.vma`; an access right after the store can still take a page fault and must be retried. Every other translation-affecting change whose new value must be observed needs `sfence.vma` ([details](hw/rtl/cpu_and_mem/cpu/README.md#ordering-page-table-stores)) |
| **Zic64b, Ziccif, Ziccrse, Ziccamoa, Zicclsm, Za64rs, Zkt, Ssccptr, Sstvecd, Sscounterenw** | RVA22 profile properties: 64-byte cache blocks, instruction fetch, LR/SC, AMOs and misaligned loads and stores in cached memory (performed in hardware by default on the X3 and VCU118), reservation sets of at most 64 bytes, data-independent latency for the Zkt instructions, page-table walks of cached memory, direct-mode `stvec`, and a writable `scounteren` bit for each counter that is not read-only zero |
| **User Mode**    | U-mode privilege and system calls |

### Profile Strings

These `-march` strings select the standard profile and the listed
extensions for vector builds at VLEN 256 or 512. The
[verification target](verif/README.md#non-h-rva23-target) tracks profile
qualification. Using these profile names without
experimental switches takes GCC 16 or Clang 20 or later. An older compiler needs
the extensions spelled out, starting from `rv64imafdcv`, and has to recognize
each of them.

On VCU118, Linux and flash device trees for VLEN 512 advertise `Zvl512b`.
The packed Q4 benchmark and vector utilization matrix accept this width.
Execution width varies by instruction, and the vector memory path transfers
32-byte sectors. FP read-ahead and port sharing between packed dots and FP
are available at VLEN 256 and 512. Sharing requires packed dots. Two FP
lanes use a separate BF16 read-ahead setting when `Zvfbfmin` is enabled.
Four lanes use the general FP read-ahead setting.
The registered BRAM tests for the architecture profile use VLEN 128 and 256.
See the [vector performance events](docs/vector-pmu.md)
for the work per beat and the [simulation guide](tests/README.md) for coverage
by width.
The [glibc comparison](docs/vector_libc.md) gives simulated cycles for
scalar and vector string routines by length and alignment at VLEN 256.

The defaults include
[`FROST_ZFBFMIN=1`, `FROST_VECTOR_ZVFBFMIN=1`, `FROST_VECTOR_ZVFBFWMA=1` and `FROST_VECTOR_ZVFH=1`](fpga/README.md#vector-and-floating-point-switches),
hardware [misaligned access](fpga/README.md#misaligned-accesses) on the VCU118
and the RTL setting `FROST_VECTOR_DOT4=1` for packed dot products.
The draft dot products and the [Integrated Matrix Extension](hw/rtl/cpu_and_mem/cpu/vector/README.md#integrated-matrix-extension-switches-and-vtype-state)
are outside these compiler strings. Vector builds at VLEN 128, 256 and 512
enable all six Zvvm 0.9.0 extensions by default.

For `FROST_VECTOR_ZVFH=0`, remove `_zvfh` from the user and GCC supervisor
strings below. In the Clang supervisor string replace `_zvfh` with
`_zvfhmin` to retain the two vector half-precision conversions. The user
profile and GCC 16's `rvb23s64` already include `Zvfhmin`.

Remove the corresponding suffix for each disabled BF16 switch. Vector
builds with `FROST_ZFBFMIN=0` or `FROST_VECTOR_ZVFBFMIN=0` also require
`FROST_VECTOR_ZVFBFWMA=0`.

```text
# User mode
-march=rva23u64_zvl256b_zfbfmin_zvfbfmin_zvfbfwma_zvfh_zvbc_zvkng_zvknc_zfh_zbc_zbkb_zbkc_zbkx

# Supervisor mode, Clang
-march=rvb23s64_v_zvl256b_zfbfmin_zvfbfmin_zvfbfwma_zvfh_zvbb_zvbc_zvkng_zvknc_zfh_zbc_zbkb_zbkc_zbkx_smaia_ssaia_smstateen_ssstateen_ssnpm_supm_svvptc

# Supervisor mode, GCC
-march=rvb23s64_v_zvl256b_zfbfmin_zvfbfmin_zvfbfwma_zvfh_zvbc_zvkng_zvknc_zfh_zbc_zbkb_zbkc_zbkx_smaia_ssaia_smstateen_ssstateen_ssnpm_svvptc
```

The user compiler target is RVA23U64, which includes V, `Zvfhmin`, `Zvbb`, `Zvkt`, `Zfhmin`,
`Zfa`, `Zicond`, `Zimop`, `Zcmop`, `Zcb`, `Zawrs`, `Zihintntl` and `Supm`. The
suffixes add a VLEN of at least 256 bits (`Zvl256b`, which VLEN 256 and 512
meet), BF16 conversions and widening multiply-accumulate (`Zfbfmin`,
`Zvfbfmin`, `Zvfbfwma`), vector half-precision arithmetic (`Zvfh`), vector
carry-less multiplication (`Zvbc`), the `Zvkng` and `Zvknc` cryptography suites,
scalar half-precision arithmetic (`Zfh`), and scalar `Zbc`, `Zbkb`, `Zbkc` and
`Zbkx`.

Supervisor mode builds on RVB23S64 because RVA23S64 requires the hypervisor
extension. FROST provides `senvcfg.PMM` and `sstateen0` through `sstateen3`.
It lacks the `henvcfg.PMM` settings required by RVA23S64 for `Ssnpm` and the
hypervisor state required by `Sha`, including `hstateen0` through `hstateen3`.
RVB23S64 leaves V, `Zvbb`, `Zfhmin`, `Supm`, `Ssnpm` and `Svvptc` optional.
The Clang string names five of these explicitly, with `Zfh` implying
`Zfhmin`. It also selects AIA (`Smaia`, `Ssaia`) and state enables
(`Smstateen`, `Ssstateen`). GCC 16's `rvb23s64` includes `Zfhmin`,
`Zvfhmin`, `Zvbb` and `Supm` beyond the profile. GCC rejects repeated
extensions, so its string leaves `Zvbb` and `Supm` out.

RVB23S64 also includes `Svpbmt`, which uses the uncached DDR alias on both the
X3 and the VCU118 (above 4 GiB on the VCU118's 2 GiB map). The X3
`--no-vector` build and the scalar VCU118 build have no vector unit and meet
none of the strings.

### Microarchitecture

- Tomasulo out-of-order execution with two-wide decode, rename, and commit, a
  32-entry reorder buffer, and precise exceptions.
- Four reservation stations, two integer ALUs, and an integer multiply/divide
  unit with carry-less multiplication. With the default multiply pipelines, a
  dependent instruction can issue through the registered result bus after
  six cycles for `MUL`, eight for `MULH*`, and three for both `MULW` and
  carry-less products. An eligible integer ALU consumer can issue one cycle
  sooner for each. Disabling `MUL_LOW_EARLY` adds two cycles for `MUL`. The radix-16
  divider takes up to 19 cycles, or 11 for W forms. A load result can wake
  dependent integer, multiply, memory, and floating-point operations a cycle
  before the common data bus broadcasts it.
- Half-, single-, and double-precision floating point on four paths. A
  seven-stage pipeline runs add, subtract, multiply, and fused multiply-add
  and accepts one operation per cycle. It wakes dependents a cycle before the
  result reaches the final register, so they can read the operand from that
  register. A two-stage scalar pipeline accepts one operation per cycle. It
  handles comparisons, moves, min/max, classification, sign injection and
  floating-point constants encoded in instructions. It also supplies the scalar
  FP operand for vector instructions. When the FMA path leaves the wake
  port free, a waiting FP instruction can use a direct fast result two
  cycles after launch. For normal operands, a unified
  divider/square-root unit runs
  radix-16 division in 9, 12, and 19 cycles (half, single, and double
  precision) and radix-8 square root in 8, 12, and 22 cycles. Power-of-two
  divisors take five cycles and exact power-of-four roots take four.
  A zero remainder can end division after seven cycles or a root after
  six. The engine handles conversions and rounding. Integer-to-FP conversion
  takes four cycles, or two for zero.
  FP-to-integer conversion takes three cycles for zero, NaN, infinity and
  inputs rejected by the exponent and sign check. Other inputs take five
  cycles, including overflows detected after rounding. `FCVTMOD.W.D` uses a
  separate path. Normal FP-to-FP widening takes three cycles, and normal-range
  narrowing takes four.
- Branch prediction with a 256-entry BTB, a 1024-entry two-way backing BTB
  whose jump, call and return predictions redirect fetch from predecode.
  A strong early history match can steer a conditional BTB hit. Predecode
  also uses a bimodal and a tagged global direction-history predictor with
  an alternate selector, a 64-entry two-way loop predictor, a tagged
  path-history indirect target predictor, and a 16-entry return stack. A
  mispredicted conditional branch or JALR redirects fetch and
  restores the rename tables the cycle after it resolves. A mispredicted JAL
  can recover early once the recovery path is free, without waiting for older
  unresolved branches or JALRs. If it reaches the ROB head before early
  recovery launches, it recovers at commit.
- Sv39 virtual memory with hardware page-table walks, separate 16-entry
  instruction and data TLBs, a 256-entry S1 4 KiB translation cache in the data
  MMU, a shared 2,048-entry second-level TLB with a 32-entry superpage array,
  and nine-bit ASIDs with global pages and selective `sfence.vma`. Intra-page
  instruction translation uses the live page offset without a fetch bubble.
  Eligible loads and stores can bypass the lookup stage on a hit in any data
  TLB entry.
- Separate instruction and data paths into a cache hierarchy. X3 has a
  64 KiB L1I, a 128 KiB L1D and a 2 MiB L2, all four-way. The load queue
  has a 512-entry L0 cache. The L1D holds 32-byte sectors in I, S or M states, with eight
  read slots and up to eight requests in flight to the L2, seven of them for
  load misses. A read-hit pipeline serves eligible loads while the controller
  handles misses or stores. Eight ordered store records install Modified-sector
  hits with masked writes and give waiting reads turns between stores.
  The L2's coherence home orders the L1s, page-table walks and DMA by sector
  and has eight fills with data and instruction stream prefetching. The build
  connects one hart. Low BRAM uses an 8 KiB instruction cache and L0 data
  reads with write-through stores.
  DMA is coherent with the data caches. Streaming misses prefer L2 way 0
  and can use another way if hits keep pinning it. Hits can use any way.
- X3 has 256 KiB of on-chip BRAM and a 1 GiB cached DDR4 aperture. The default
  dense cocotb DDR model uses the X3 [memory map](sw/README.md#memory-map) with
  64 MiB of backing storage. Reads beyond the backing return zero and may warn.
  A strobed write beyond the backing fails simulation. Increase
  `DDR_MODEL_BYTES` for a larger dense working set.
- UART, CLINT-compatible timer, an APLIC interrupt controller that delivers
  interrupts directly or as MSIs to the CPU's IMSIC files, a memory error
  unit, and 10GBASE-R Ethernet.
- JTAG debugging with halt, resume, and single-step through OpenOCD and GDB.

The [design documentation](#design-documentation) below explains how each
part works.

## Supported FPGA Boards

| Board | FPGA | Ethernet | Cache hierarchy → main memory |
|---|---|---|---|
| Alveo X3522PV | UltraScale+ (xcux35) | 10GBASE-R | 128 KiB L1D + 64 KiB L1I → 2 MiB URAM L2 → 1 GiB DDR4 |
| VCU118 Evaluation Board | Virtex UltraScale+ (xcvu9p) | 1 Gb/s RJ-45 and 10GBASE-R on QSFP1 lane 0 | 128 KiB L1D + 32 KiB L1I → 4 MiB URAM L2 → 2 GiB DDR4 |

See the [board guide](boards/README.md) for pinouts, clocking, and adding a board.

<!-- FPGA_UTILIZATION_START -->

### FPGA Resource Utilization

**Alveo X3522PV** (UltraScale+ xcux35; final report)

| Resource | Used | Available | Util% |
|----------|-----:|----------:|------:|
| CLB LUTs | 461,894 | 1,029,600 | 44.9% |
|   LUT as Logic | 431,379 | 1,029,600 | 41.9% |
|   LUT as Distributed RAM | 29,269 | - | - |
|   LUT as Shift Register | 1,246 | - | - |
| CLB Registers | 259,005 | 2,059,200 | 12.6% |
| Block RAM Tile | 290 | 2,112 | 13.7% |
| URAM | 66 | 352 | 18.8% |
| DSPs | 120 | 1,320 | 9.1% |
| CARRY8 | 6,918 | 128,700 | 5.4% |
| F7 Muxes | 248 | 514,800 | 0.1% |
| F8 Muxes | 57 | 257,400 | 0.0% |
| Bonded IOB | 132 | 364 | 36.3% |
| MMCM | 1 | 11 | 9.1% |
| PLL | 3 | 22 | 13.6% |

<!-- FPGA_UTILIZATION_END -->

## Development

### Tests and Checks

```bash
./scripts/frost.py check                     # Local lint and fast Python checks
./scripts/frost.py pytest                    # the cocotb targets registered for pytest
./scripts/frost.py cocotb directed_traps     # a single target
./scripts/frost.py formal                    # formal proofs
./scripts/frost.py synthesis                 # open-source synthesis checks (Yosys)
./asic/orfs.py run                           # OpenROAD flow from synthesis to GDS
```

The lint hooks in `check` can modify files, so review the diff afterwards.
Use `./scripts/frost.py lint` for lint alone, or add `--fail-fast` to `check`
to stop at the first failing phase.

CI runs on pushes to `main`. A pull request starts no CI run by itself.
Adding `run-ci` to a pull request targeting `main` runs CI. The `run-asic`
label runs OpenROAD synthesis and floorplanning. The
[CI test matrix](tests/README.md#ci-integration)
covers the workflows, selection, and commands. See
[frontend equivalence](tests/README.md#automatic-frontend-equivalence),
[coverage](tests/README.md#coverage), and
[generated vector programs](tests/README.md#generated-vector-programs-in-ci)
for the corresponding manual runs.

### Building Software

Simulation, FPGA loading, and bitstream builds compile applications
automatically. To compile by hand:

```bash
./scripts/frost.py run make -C sw/apps/hello_world         # one application
./scripts/frost.py run python3 sw/apps/build_all_apps.py   # ordinary standalone applications
```

Add `--include-linux-boot` to the bulk build to include the Linux image. Use
the dedicated test runners for the parameterized suites.

For native builds outside the container, initialize the submodules first with
`git submodule update --init --recursive`.

## Repository Layout

| Directory | Contents |
|-----------|----------|
| [hw/rtl/](hw/rtl/README.md) | CPU, caches, peripherals, and reusable hardware blocks |
| [hw/sim/native/](hw/sim/native/README.md) | Standalone C++ Verilator runner for the SoC RTL |
| [demo/](demo/Dockerfile) | Runtime Docker image: the ray tracer and CoreMark on the RTL, presented by `frost-show`, and `hello_world` and CoreMark unfiltered |
| [sw/](sw/README.md) | Bare-metal libraries, applications, and benchmarks |
| [linux/](linux/README.md) | Linux boot images, firmware, and NIC driver |
| [fpga/](fpga/README.md) | FPGA build, programming, and software-loading tools |
| [boards/](boards/README.md) | Board wrappers and pin constraints |
| [tests/](tests/README.md) | Test runners |
| [verif/](verif/README.md) | Cocotb tests, reference models, and monitors |
| [formal/](formal/README.md) | Formal verification |
| [perf-modeling/](perf-modeling/README.md) | Cycle-approximate performance model of the CPU and SoC, with RTL event capture and a CoreMark IPC check |
| [asic/](asic/README.md) | OpenROAD flow on FreePDK45 and its OpenRAM SRAM macros |
| [tools/vscode-frost/](tools/vscode-frost/README.md) | VS Code extension |
| [docs/](docs/) | Debian setup and toolchain guides; diagrams |
| [scripts/](scripts/) | Docker wrapper and development tools |

### Design Documentation

| Document | Covers |
|----------|--------|
| [RTL overview](hw/rtl/README.md) | SoC structure, memory map, and the data bus rules |
| [CPU integration boundary](hw/rtl/cpu_top/README.md) | Standalone CPU AXI, PMA, reset, debug and coherent ingress contract |
| [SoC wrapper](hw/rtl/soc_top/README.md) | MMIO decode, peripherals, and the AXI4 DMA and AXI4-Lite register paths |
| [CPU](hw/rtl/cpu_and_mem/cpu/README.md) | Front end, branch prediction, address translation, and debug |
| [Out-of-order back end](hw/rtl/cpu_and_mem/cpu/tomasulo/README.md) | Renaming, scheduling, memory ordering, and commit, with a README for each block |
| [Cache hierarchy](hw/rtl/lib/cache/README.md) | Caches, coherence, and the DMA port |
| [NIC](hw/rtl/peripherals/nic/README.md) and [MAC/PCS](hw/rtl/net10g/README.md) | 10 Gigabit Ethernet |

## Toolchain

The Docker image pins the tools CI uses. Vivado is installed separately on the
host, and the ASIC flow runs in OpenROAD-flow-scripts' own image, which
[asic/orfs.py](asic/README.md#the-orfs-image) pins.
[docs/tooling.md](docs/tooling.md) covers native toolchain setup and updating
the image.

| Category | Tool | Version |
|----------|------|---------|
| **Image** | Ubuntu | 26.04 |
| **Runtime** | Python | 3.14.9 (native scripts support 3.12+) |
| | Node.js / npm | 26.12.1 / 12.2.1 |
| **Compiler** | Native GCC / G++ | 16.2.0 |
| | Clang / clang-tidy / clang-format | 23.1.4 |
| | RISC-V GCC for bare metal, OpenSBI and Linux (Bootlin musl) | 16.2.0 (2026.08-1 bleeding-edge) |
| | pip / setuptools / wheel | 26.2.2 / 84.2.1 / 0.48.0 |
| **Build** | CMake / Meson / Ninja | 4.4.4 / 1.12.1 / 1.13.2 |
| | Buildroot / OpenSBI | 2026.08.1 / 1.9 |
| | Debian Linux kernel | 7.3.4-1~bpo13+1 (`7.3.4+deb13-riscv64`, trixie-backports) |
| **Testbench** | Cocotb / pytest / pytest-cov | 2.1.0 / 9.1.1 / 7.1.0 |
| **Simulator** | Verilator / QEMU | 5.054 / 11.1.2 |
| | Spike | `02b1dc182164bb73b19b050676dd89f0834f8b2e` |
| | Sail RISC-V model / QuickCheckVEngine | 0.16 / `5e15965a819ca1be9f14d2e8e319e98fd89a557f` |
| | riscv-vector-tests (built with Go) | `f76bff121dce91b6b23e1d37be77a5e44af914c3` (Go 1.24.4, build stage only) |
| **Synthesis** | Yosys / sv2v | 0.70 / 0.0.13 |
| **Formal** | SymbiYosys / Z3 / Boolector | 0.70 / 5.3.2 / 3.2.4 |
| **Debug** | OpenOCD | 0.12.0 (Ubuntu package) |
| **FPGA** | Vivado (native, separately installed and validated) | 2025.2 |
| **ASIC** | OpenROAD-flow-scripts (its own image) | 26Q4 |
| **Linting** | pre-commit / Ruff / mypy | 4.7.0 / 0.17.2 / 2.4.0 |
| | Verible | 0.0-4296-g0f262651 |
| **CLI** | Click | 8.5.0 |
| **Extension** | TypeScript / vsce | 7.0.2 / 4.0.0 |

## Status and Roadmap

FROST supports one hart on the Alveo X3522PV and VCU118 evaluation boards.
Both provide coherent Ethernet DMA and the JTAG/OpenSBI boot path for Debian
with an NFS root. The VCU118 has RJ-45 and QSFP1 Ethernet interfaces and can
start OpenSBI and an interactive U-Boot console from SPI flash. See the
[VCU118 guide](boards/vcu118/README.md) for its boot paths and
[ROADMAP.md](ROADMAP.md) for project work.

## Contributors and License

[CONTRIBUTORS.md](CONTRIBUTORS.md) lists contributors. FROST is licensed under
the [Apache License 2.0](LICENSE). The Linux drivers are dual-licensed under
GPL-2.0-only or BSD-2-Clause. The U-Boot drivers use GPL-2.0-or-later,
and third-party code in submodules keeps its own license.
