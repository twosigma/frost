# FROST

**F**PGA **R**ISC-V **O**pen-sourced in **S**ystemVerilog by **T**woSigma

FROST is an open-source RISC-V processor and system-on-chip for FPGAs, written
in SystemVerilog. Its single core executes instructions out of order, up to two
per cycle.
It reaches **7.09 [CoreMark®/MHz](#coremark)** on bare metal from DDR with the
MMU off (tuned flags and a CoreMark branch profile), and **6.41** on Debian
Linux.

By default, the core has two modes:

- **Integer pointer mode**, the mode after reset, implements RV64GCBV: RV64GC
  with bit manipulation and vectors. Existing RISC-V software runs unchanged.
- **Capability pointer mode** implements RV64Y, the base ISA of
  [RVY](#rvy-cheri) (RISC-V CHERI), with the same extensions except `Zcd`,
  whose encodings become capability loads and stores.

Both modes include vector crypto and parts of the Integrated Matrix Extension
(IME). The RVY and IME specifications are drafts. On the AMD Alveo X3522PV
(X3), Ubuntu and Debian boot with their unmodified distribution kernels, load
FROST's network driver and mount their NFS roots over 10 Gigabit Ethernet.

[![FROST X3 with a two-wide out-of-order RISC-V core, vector unit, RVY program counter capability (PCC) and default data capability (ddc), Sv39, caches, tag controller and peripherals](docs/diagrams/frost-architecture.svg)](docs/diagrams/frost-architecture.svg)

The X3 configuration.

## Highlights

- A 10 Gigabit Ethernet controller, including MAC and PCS, with a Linux driver
  ([NIC guide](hw/rtl/peripherals/nic/README.md)).
- The core and its caches form one reusable module with an AXI4 memory port
  ([integration guide](hw/rtl/cpu_top/README.md)). DMA is coherent with the data
  caches ([cache guide](hw/rtl/lib/cache/README.md)).
- Simulation, synthesis checks and formal proofs with open-source tools in one
  Docker image ([test guide](tests/README.md)).
- [TestRIG](verif/testrig/README.md) compares FROST with the Sail RISC-V model on
  random instruction sequences.
- Source-level debugging over JTAG with GDB, or from
  [VS Code](tools/vscode-frost/README.md).

## Supported architecture

The default builds for both boards have these features
([full list](hw/rtl/README.md#supported-risc-v-extensions)):

| Area | Supported |
| --- | --- |
| Scalar | RV64GC (integer pointers) or RV64Y with the same extensions except `Zcd` (capability pointers); B, `Zbc`, `Zbkb`, `Zbkc`, `Zbkx`, half precision (`Zfh`), `Zfa`, BF16 conversions (`Zfbfmin`) |
| Vectors | V with 256-bit registers, half precision (`Zvfh`), BF16 (`Zvfbfmin`, `Zvfbfwma`). [Other builds](fpga/README.md#vector-unit) have 128-bit or 512-bit registers |
| Vector crypto | AES, SHA-2 and GCM (`Zvkng`), `Zvbb`, `Zvbc` |
| Matrices and dot products | Tile loads and stores; INT4, INT8 and INT16 products summed in INT32, BF16 in FP32 (`Zvvm`, draft IME 0.9.0); 4×8-bit integer dot products (`Zvdot4a8i`, draft 0.7) |
| Privilege | Machine, supervisor and user modes, Sv39 (`Svpbmt`, `Svnapot`, `Svinval`, `Svade`, `Svvptc`), AIA interrupts (`Smaia`, `Ssaia`), `Sstc` timers |
| Profiles | With integer pointers, compilers can target [RVA23U64](verif/README.md#profile-strings) (user) and RVB23S64 with options (supervisor); conformance testing is [not finished](verif/README.md#non-h-rva23-target) |
| Hints and waits | Prefetch (`Zicbop`) and locality (`Zihintntl`) hints do nothing; `Zawrs` waits return at once, and `wrs.nto` can trap (`mstatus.TW`) |
| Not included | A second hart, the hypervisor extension (H), physical memory protection (PMP), hardware breakpoints (`Sdtrig`), Sv48, Sv57, scalar AES and SHA |

## CoreMark®

The best of the 13 scores is 7.09 CoreMark/MHz. Each is a single-threaded
CoreMark® 1.0 run of at least ten seconds on the X3, compiled with GCC 16.2.0,
and each program passed CoreMark's validation run. The hardware was built with
[RVY](#rvy-cheri), and the programs use integer pointers. The CPU ran at half
of its 322 MHz target clock, where DDR is faster relative to the core.

| CoreMark/MHz | Tuned flags and a CoreMark profile | Tuned flags, no profile | Plain `-O3` | Plain `-O3`, compressed instructions |
| --- | ---: | ---: | ---: | ---: |
| Bare metal, DDR with the MMU off | 7.09 | 6.53 | 6.11 | - |
| Bare metal, on-chip memory | 6.92 | 6.10 | 5.83 | - |
| Bare metal, DDR with the MMU on | 6.60 | 6.22 | 5.82 | - |
| Debian Linux | 6.41 | 6.06 | 5.63 | 5.72 |

The [CoreMark guide](sw/apps/coremark/README.md#benchmark-results) has the flags
and the full reporting lines.

CoreMark is a registered trademark of the Standard Performance
Evaluation Corporation (SPEC).

## Quick start

You don't need an FPGA to try FROST. On x86-64 Linux you need Git, Docker with
BuildKit and Python 3.12 or later as `python3`. Check Docker access with
`docker info`. Allow about 3 GB for the recursive clone, 6 GB for the image and
extra space for build layers.

```bash
git clone --recurse-submodules https://github.com/twosigma/frost.git
cd frost
docker build -t frost .                   # build the toolchain image
./scripts/frost.py doctor                 # check the host setup
./scripts/frost.py cocotb hello_world     # simulate the SoC running Hello World
```

We estimate three hours for the first image build on a four-core GitHub-hosted
runner. Docker builds GCC, Verilator, Yosys, the RVY compiler and the Sail model
from source. `frost.py` runs the tools in the image. The last command takes a few
minutes to build the SoC model with Verilator. Look for `Frost: Hello, world!`
twice on the simulated UART, once per boot.

List tests with `./scripts/frost.py cocotb --list-tests` or try
`./scripts/frost.py cocotb trap_unit` for one module. The
[native simulator](hw/sim/native/README.md#running-applications) runs the SoC
model as a standalone C++ program. Its
[demo](hw/sim/native/README.md#standalone-demo-image) draws a ray-traced image in
the terminal.

### On an FPGA

FROST supports two FPGA boards, the X3 and AMD's VCU118 evaluation kit. The main
Linux on the X3 is Ubuntu 26.04 LTS, with Debian 13 as the second option.
Our X3 board tests boot both.

| | X3 | VCU118 |
| --- | --- | --- |
| CPU clock target | 322 MHz (timing closure underway) | 125 MHz (build default; current timing not verified) |
| L1I, L1D, L2 and DDR4 | 64 KiB, 128 KiB, 2 MiB and 1 GiB | 32 KiB, 128 KiB, 4 MiB and 2 GiB |
| What has run with RVY | Test programs in both modes, Ubuntu 26.04 LTS and Debian 13, at half the target clock | Test programs in both modes, Debian 13 and CheriBSD |

The builds need Vivado 2025.2 and the
[RISC-V toolchain](docs/tooling.md#shared-risc-v-toolchain) on the host.
Programming and loading software use JTAG. Run the commands on the host.

```bash
# 1. Build the bitstream (takes hours)
./fpga/build/build.py x3 --cpu-clock-div 2

# 2. Program the FPGA
./fpga/program_bitstream/program_bitstream.py x3

# 3. Load software; this doesn't touch the bitstream
FROST_CPU_CLK_HZ=161132812 ./fpga/load_software/load_software.py x3 hello_world
```

This is a quick-running build with a high timing margin: the CPU runs at half
of its 322 MHz clock. Restoring timing closure at 322 MHz after the RVY merge
is underway.

The program prints to the board's UART at 115200 baud, 8N1. The
[FPGA guide](fpga/README.md) covers cables, debugging and
[resource use](fpga/README.md#fpga-resource-utilization).

## RVY (CHERI)

[CHERI](https://www.cl.cam.ac.uk/research/security/ctsrd/cheri/) replaces pointers
with capabilities, which carry bounds, permissions and a validity tag. FROST
follows draft version 0.9.10.1 of the
[RISC-V CHERI specification](https://github.com/riscv/riscv-cheri) with selected
corrections through
[`f24621e3`](https://github.com/riscv/riscv-cheri/commit/f24621e3afec059dc7a20f940e7df6a6ec6198a1).

Implemented:

- RV64Y with 128-bit capabilities in registers and memory, including sentry
  sealing, capability atomics in cached DDR, and the local and global
  capabilities of `Zylg`.
- `Zyhybrid`: both modes in one core. An operating system can turn RVY on for user
  programs after firmware allows it.
- Checks on instruction fetch, on scalar loads and stores, and on each active
  element of a vector or matrix access.
- One tag per 16 bytes, carried through the L1D and L2 caches and stored in the
  top 1/128 of DDR, which software cannot access. Every reset clears the tags.
- The capability field of Sv39 page-table entries, with the `Svyrg` generation
  bit that revocation uses.

Scope and limits:

- The optional extensions `Zyseal` and `Zybndsrdw`, which are outside the
  specification's version 1 package, are left out.
- Vector registers hold no tags, as specified, and vector stores clear memory
  tags. Preserving capabilities requires capability loads and stores.
- Capability loads and stores fault on device registers and on uncached (`NC` or
  `IO`) pages, and capability atomics need cached DDR. That is a limit of FROST,
  not an RVY rule. Ordinary aligned loads and stores work there.
- Pointer masking works in integer pointer mode only.
- Debian runs in integer pointer mode. CheriBSD has booted on the VCU118 with the
  vector unit hidden in its device tree. Its setup is not in this repository.
- Version 0.9.11 of the specification and a software revoker are on the
  [roadmap](ROADMAP.md#rvy-cheri-integration).

CI proves bounds decoding, bounds setting and permission reads against a reference
generated from Sail RISC-V merged with the CHERI Alliance's model
([formal guide](formal/README.md#execution-units-and-cdb)).
[TestRIG](verif/testrig/README.md#rv64y-register-comparison) compares capability
register operations in integer pointer mode.

Simulations and [FPGA builds](fpga/README.md#rvy-design) enable RVY with
`Zyhybrid` by default. The quick start uses integer pointers. This command builds
and runs Hello World with capability pointers on the same core:

```bash
FROST_PURECAP=1 ./scripts/frost.py cocotb hello_world
```

To leave RVY out, set `FROST_RVY=0` for a simulation or pass `--no-rvy` to
`build.py`. The [tooling guide](docs/tooling.md#rvy-compiler) covers the RVY
compiler.

## Guides

| Guide | What it covers |
| --- | --- |
| [Tools](docs/tooling.md) | Setup, tool versions and compilers |
| [Hardware overview](hw/rtl/README.md) | Structure, extensions, memory map and debug |
| [CPU](hw/rtl/cpu_and_mem/cpu/README.md) and [back end](hw/rtl/cpu_and_mem/cpu/tomasulo/README.md) | Fetch, branch prediction, translation, scheduling and commit |
| [FPGA](fpga/README.md) and [boards](boards/README.md) | Building, loading and debugging on the X3 and the VCU118 |
| [Linux](linux/README.md), [Ubuntu](docs/ubuntu_nfsroot.md) and [Debian](docs/debian_nfsroot.md) | Firmware, drivers and NFS roots |
| [Software](sw/README.md) | Bare-metal libraries, test programs, FreeRTOS and CoreMark-PRO |
| [Tests](tests/README.md) and [formal proofs](formal/README.md) | Test runners, CI jobs and what each proof covers |
| [ASIC](asic/README.md) | Chip area and timing estimates with OpenROAD on FreePDK45. The simplified netlist cannot verify the CPU |
| [Performance model](perf-modeling/README.md) | A cycle-approximate model of the core and its memory system |
| [Roadmap](ROADMAP.md) | Current state and planned work |

## Contributing

`./scripts/frost.py check` runs the lint hooks, which can edit files, and the
fast Python tests. A maintainer starts CI on a pull request with the `run-ci`
label ([CI jobs](tests/README.md#ci-integration)).

See [CONTRIBUTORS.md](CONTRIBUTORS.md).

## License

FROST is licensed under the [Apache License 2.0](LICENSE). The Linux drivers are
dual-licensed under GPL-2.0-only or BSD-2-Clause, and the U-Boot drivers use
GPL-2.0-or-later. Third-party code in submodules keeps its own license.
