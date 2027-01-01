# FROST

**F**PGA **R**ISC-V **O**pen-sourced in **S**ystemVerilog by **T**woSigma

FROST is an open-source RISC-V processor and system-on-chip for FPGAs, written
in SystemVerilog. Its single core executes instructions out of order, up to two
per cycle.
It reaches **7.09 [CoreMark®/MHz](#coremark)** on bare metal from DDR with the
MMU off (tuned flags and a CoreMark branch profile), and **6.41** on Debian
Linux.

The core implements RV64GC with bit manipulation, vectors and vector crypto
([full list](hw/rtl/README.md#supported-risc-v-extensions)). It also implements
[RVY](#rvy-cheri), the RISC-V form of CHERI capabilities, and parts of the
Integrated Matrix Extension (IME). Both specifications are drafts. On the AMD
Alveo X3522PV (X3), Debian 13 boots with the unmodified 7.3 kernel from
Debian's backports. The boot image loads FROST's network driver and mounts the
NFS root over 10 Gigabit Ethernet.

[![FROST X3 with a two-wide out-of-order RISC-V core, vector unit, RVY program counter capability (PCC) and default data capability (ddc), Sv39, caches, tag controller and peripherals](docs/diagrams/frost-architecture.svg)](docs/diagrams/frost-architecture.svg)

The X3 configuration.

## Highlights

- On builds with the vector unit, user programs with integer pointers can
  target the [RVA23U64 profile](verif/README.md#profile-strings). Conformance
  testing is [not finished](verif/README.md#non-h-rva23-target), and there is no
  hypervisor extension.
- Vector registers of 128, 256 or 512 bits (256 on the X3). FROST loads and
  stores matrix tiles in vector registers. It accumulates INT4, INT8 or INT16
  products in INT32 and BF16 products in FP32. These `Zvvm` instructions follow
  draft IME version 0.9.0 ([vector unit](fpga/README.md#vector-unit)).
- CHERI capabilities of 128 bits in registers and memory, with tags in the caches
  and DDR ([RVY](#rvy-cheri)).
- 64 KiB L1I, 128 KiB L1D and 2 MiB L2 on the X3. DMA is coherent with the data
  caches ([cache guide](hw/rtl/lib/cache/README.md)).
- A 10 Gigabit Ethernet controller, including MAC and PCS, with a Linux driver
  ([NIC guide](hw/rtl/peripherals/nic/README.md)).
- The core and its caches form one reusable module with an AXI4 memory port
  ([integration guide](hw/rtl/cpu_top/README.md)).
- Simulation, synthesis checks and formal proofs with open-source tools in one
  Docker image ([test guide](tests/README.md)).
- [TestRIG](verif/testrig/README.md) compares FROST with the Sail RISC-V model on
  random instruction sequences.
- Source-level debugging over JTAG with GDB, or from
  [VS Code](tools/vscode-frost/README.md).
- OpenROAD estimates chip area and timing on FreePDK45. Its simplified netlist
  cannot reliably run software or verify the CPU ([ASIC guide](asic/README.md)).

## CoreMark®

The best of the 13 scores is 7.09 CoreMark/MHz. Each is a single-threaded
CoreMark® 1.0 run of at least ten seconds on the X3, compiled with GCC 16.2.0,
and each program passed CoreMark's validation run. The hardware was built with
[RVY](#rvy-cheri), and the programs use integer pointers.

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

FROST supports two FPGA boards, the X3 and AMD's VCU118 evaluation kit. Their
builds need Vivado 2025.2 and the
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
[resource use](fpga/README.md#fpga-resource-utilization). The
[Debian guide](docs/debian_nfsroot.md) covers booting Linux.

## RVY (CHERI)

[CHERI](https://www.cl.cam.ac.uk/research/security/ctsrd/cheri/) replaces pointers
with capabilities, which carry bounds, permissions and a validity tag. The CPU
checks them on instruction fetches and data accesses. RVY is the RISC-V extension
for this. FROST follows draft version 0.9.10.1 of the
[RISC-V CHERI specification](https://github.com/riscv/riscv-cheri) with selected
corrections through
[`f24621e3`](https://github.com/riscv/riscv-cheri/commit/f24621e3afec059dc7a20f940e7df6a6ec6198a1).

Implemented:

- RV64Y with 128-bit capabilities in registers and memory, including sentry
  sealing, capability atomics in cached DDR, and the local and global
  capabilities of `Zylg`.
- `Zyhybrid`: the core starts in integer pointer mode, where existing RISC-V
  software runs unchanged. The operating system can enable RVY for user programs
  if firmware enables it first.
- Checks on instruction fetch, on scalar loads and stores, and on each active
  element of a vector or matrix access.
- One tag per 16 bytes, carried through the L1D and L2 caches and stored in the
  top 1/128 of DDR, which software cannot access. Every reset clears the tags.
- The capability field of Sv39 page-table entries, with the `Svyrg` generation
  bit that revocation uses.

Not implemented:

- Version 0.9.11 of the specification, and a software revoker. Both are on the
  [roadmap](ROADMAP.md#rvy-cheri-integration).
- `Zyseal`, `Zybndsrdw`, and capability loads and stores to device memory or
  uncached pages.
- Tags in vector registers. A capability copied with vector loads and stores
  loses its tag.
- An operating system that uses capabilities. Debian runs in integer pointer
  mode, and the repository has no CheriBSD or CHERI Linux setup.

CI proves that bounds decoding, bounds setting and permission reads match a
SystemVerilog reference. It is generated from upstream Sail RISC-V merged with
the CHERI Alliance's model
([formal guide](formal/README.md#execution-units-and-cdb)).
[TestRIG](verif/testrig/README.md#rv64y-register-comparison) compares
capability register operations in integer pointer mode. It reads back tags,
bounds, permissions and sealing state after the operations.

Simulations and [FPGA builds](fpga/README.md#rvy-design) enable RVY with
`Zyhybrid` by default. The quick start uses integer pointers. This command builds
and runs Hello World with capability pointers on the same core:

```bash
FROST_PURECAP=1 ./scripts/frost.py cocotb hello_world
```

Set `FROST_RVY=0` to simulate without RVY. The
[tooling guide](docs/tooling.md#rvy-compiler) shows how to use the image's RVY
compiler or build it on the host for FPGA work.

## Guides

| Guide | What it covers |
| --- | --- |
| [Tools](docs/tooling.md) | Setup, tool versions and compilers |
| [Hardware overview](hw/rtl/README.md) | Structure, extensions, memory map and debug |
| [CPU](hw/rtl/cpu_and_mem/cpu/README.md) and [back end](hw/rtl/cpu_and_mem/cpu/tomasulo/README.md) | Fetch, branch prediction, translation, scheduling and commit |
| [FPGA](fpga/README.md) and [boards](boards/README.md) | Building, loading and debugging on the X3 and the VCU118 |
| [Linux](linux/README.md) and [Debian](docs/debian_nfsroot.md) | Firmware, drivers and the NFS root |
| [Software](sw/README.md) | Bare-metal libraries, test programs, FreeRTOS and CoreMark-PRO |
| [Tests](tests/README.md) and [formal proofs](formal/README.md) | Test runners, CI jobs and what each proof covers |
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
