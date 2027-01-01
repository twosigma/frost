# FPGA Build and Deployment

Run these tools on the Linux host. Builds use Vivado 2025.2, Python 3.12+
and the [RISC-V toolchain](../docs/tooling.md#shared-risc-v-toolchain).
Programming and software loading use a JTAG cable. The tools support X3
and VCU118.

The [coupled out-of-context fixtures](ooc/README.md) have a separate source
manifest, frontend sweep, and native checkpoint workflow. Their templates
and generated files stay outside the board build.

## Quick Start

```bash
# Build the bitstream (takes hours)
./fpga/build/build.py x3 --cpu-clock-div 2
# Program the FPGA
./fpga/program_bitstream/program_bitstream.py x3
# Build and load an application
FROST_CPU_CLK_HZ=161132812 ./fpga/load_software/load_software.py x3 coremark
```

This is a quick-running build with a high timing margin: the CPU runs at half
of its 322 MHz clock. Restoring timing closure at 322 MHz after the RVY merge
is underway. [Divided-clock builds](#divided-clock-builds) explains the clock
setting for the loader.

The X3 image starts Hello World. The VCU118 image starts the flash boot ROM.
By default the loader rebuilds the application and writes its DDR payload
before loading low BRAM. It writes only the image ranges. The loader skips an empty DDR image
and transfers even a single word when present. The UART console runs at
**115200 baud, 8N1**.

The X3 block design maps 1 GiB of DDR to the CPU. The build derives
`FROST_DDR_CAPACITY_LOG2_BYTES=30` from that map and passes it to the RTL
and application C flags. Application loads use the same map, so tests such
as `dma_torture` check overruns at the board's DDR boundary. Conflicting
inherited capacity values or C flags are rejected. The board wrapper checks that
FROST's DDR AXI address width matches its 30-bit port, with no address
slice that could alias a high request into low DDR. Resume from an older
netlist checkpoint is rejected unless its capacity is recorded and matches
the board; restart at synthesis after changing the DDR map.

The cache hierarchy uses one coherent hart and an S/M home.
`netlist_config.json` uses schema `x3_netlist_config_v8`. Checkpoint reuse
requires this schema and matching FP lane count, CPU clock divider, DDR capacity, GTY RX
equalization (`FROST_GTY_RX_EQ` / `--gty-rx-eq`), and
[vector and floating-point switches](#vector-and-floating-point-switches).

Start again at synthesis after changing a parameter fixed in the board
RTL, such as the X3 DDR instruction cache size (`L1I_CACHE_BYTES`, 64 KiB).
The saved configuration omits that parameter, so a matching configuration
can still reuse a checkpoint with the old cache. The recorded
`normal_fetch_lines` controls the separate Normal-memory instruction cache.

## Programming the FPGA

```bash
./fpga/program_bitstream/program_bitstream.py x3 --list-targets
./fpga/program_bitstream/program_bitstream.py x3 --target '<serial>'
./fpga/program_bitstream/program_bitstream.py x3 --bitstream path/to/image.bit
```

The programmer and the loader share these options:

| Option | Behavior |
|--------|----------|
| `--list-targets` | List targets matching the board vendor |
| `--target PATTERN` | Select by list index or case-insensitive name/serial substring |
| `--target-exact NAME` | Require the full, case-sensitive target name |
| `--non-interactive` | Fail instead of prompting when the target is ambiguous |
| Positional hostname | Connect to `hw_server` on that host, port 3121 |
| `--hw-server-url HOST:PORT` | Use an already running server instead of starting one |

Both tools filter by vendor before applying the selection options and
automatically select a single match. They open that exact target and require
exactly one FPGA. Both check the device's `PART` in that session against the
requested board (`xcu26_ux35` for X3, `xcvu9p*` for VCU118) before programming
or accessing the loader's AXI masters. The Python loader passes the board as
the seventh argument to `load_software.tcl`. Direct Tcl calls that omit this
argument skip the part check.

For a remote host, start `hw_server -d` there first. Closing a Vivado
connection does not stop the server or release the cable.

## Loading Software

```bash
./fpga/load_software/load_software.py x3 hello_world
./fpga/load_software/load_software.py x3 hello_world --ddr
./fpga/load_software/load_software.py x3 isa_test
./fpga/load_software/load_software.py x3 coremark_pro_core -v1
./fpga/load_software/load_software.py x3 coremark_pro_cjpeg -v1
./fpga/load_software/load_software.py x3 coremark_pro_radix2 -v1
./fpga/load_software/load_software.py x3 coremark_pro_radix2 -v0
./fpga/load_software/load_software.py x3 vec_state_test
./fpga/load_software/load_software.py vcu118 vec_state_test
```

Loading replaces the application in memory while the FPGA keeps its
programmed configuration. Run with `--help` for the list of applications.
CoreMark-PRO needs `-v1` (validation) or `-v0` (performance, with
registry-configured iterations).
VCU118 iteration budgets are estimates derived from the X3 settings. The
single performance sweep warns if a sample lasts less than ten seconds.
See [Collecting CoreMark-PRO results](#collecting-coremark-pro-results)
for the full submission procedure.

The loader defaults `coremark_pro_cjpeg` to DDR, including with `--build-only`
and `--skip-build`. A `MEM_CONFIG=bram` request without `--ddr` fails before
compilation. Loading the official cjpeg image requires a board with DDR.

The loader holds the CPU in reset while writing DDR and low BRAM. It sends
the release command after both images are written. The
[loading protocol](../boards/README.md#jtag-based-software-loading) explains
when the CPU leaves reset and what happens if a load is interrupted.
The loader identifies the JTAG-AXI masters by cell name or protocol before
writing. An ambiguous role or a missing required master stops the load. The
DDR master is required for a DDR payload, preservation of DDR contents, or
loading an image built for a DDR capability tag table.
The Tcl loader skips blank lines. Any other line that is not exactly eight hex
digits stops it with the file name and line number. It checks the whole BRAM
file before opening the target, and also rejects one that has no data words or
more than the low BRAM's 65,536. It checks the whole DDR file after putting the
CPU in reset and before the first DDR write, so a bad DDR file leaves the CPU
in reset like any other failed load. The JTAG memory window holds 1 GiB on
X3 and 2 GiB on VCU118. Images larger than 1 GiB require a verified VCU118
device, even for a direct Tcl call without a board name. The loader rejects
images beyond the window and stops if the word count changes during the
transfer. The DDR helper limits each burst to
256 words or the smaller requested limit and splits it at 4 KiB boundaries.

A design with a [capability tag table](#rvy-design) refuses every JTAG access
to it. When a DDR JTAG-AXI master is present, the loader probes the first word
of the tag table unless a plain image is loading onto a design recorded without
capabilities. It stops if the design does not fit the image: a refusal for a
plain image, or an answer for a capability image. On an unrecorded board another
failure of that read only warns; for a capability image it stops and lists the
master's STATUS properties. A capability image must end below the table, is
written only while the CPU is held, and stops if a write batch fails or cannot
be checked.

| Option | Behavior |
|--------|----------|
| `--ddr` | Build an eligible application to run from cached DDR. `bootrom` runs from BRAM to keep the reset entry fixed. `ddr_test`, `ddr_walk` and `x3_ecc_capture_order` run from BRAM to preserve their DDR test regions. The loader runs `irq_take_hold_test` from BRAM. |
| `--debug` | Debug build (`-Og -g3` for C) |
| `--build-only` | Build without accessing the cable. For single-ELF applications, validate the ELF, build settings and JTAG images and print their build configuration hash. |
| `--skip-build` | Load the existing build after checking its images and build settings |
| `--expected-build-config-sha256 HASH` | With `--skip-build`, require the configuration hash reported by `--build-only` for a single-ELF application |
| `--vlen BITS` | Override `VEC_VLEN` for vector-width applications (`128`, `256`, or `512`; `vec_state_test` also accepts `0` for scalar). With `linux_boot` on a VCU118 `--vector` image built with `build.py --vlen`, names Zvl32b up to Zvl<BITS>b in the device tree |
| `--vec-advertise` / `--no-vec-advertise` | Override `VEC_ADVERTISE` (`1` or `0`) for `vec_state_test` |
| `--rvy-hybrid` / `--no-rvy-hybrid` | Whether the image has the [RVY hybrid design](#rvy-design), `build.py`'s default. The default is the recorded VCU118 image's setting, else on |
| `--vector` / `--no-vector` | Select the VCU118 vector or scalar configuration (default: vector, but scalar with `--no-rvy-hybrid`). Vector mode selects the vector CPU clock (125 MHz default for RVY hybrid; 100 MHz with `--no-rvy-hybrid`), enables the vector-unit applications (except `vec_bf16_test`, which the Python loader selects on X3 only), defaults `VEC_ADVERTISE` to `1`, and advertises V and the implemented Zv extensions in the generated Linux device tree. For X3 the loader always uses the vector configuration and has no option for an image built with `build.py x3 --no-vector`. |

`--debug` and `--skip-build` apply to single-ELF applications. With
`--build-only`, composite applications `linux_boot` and `opensbi_smoke`
skip the single-ELF checks and omit both the configuration hash and
`FROST_ELF`.

Prebuilt applications using `common.mk` need a DDR capacity in `CFLAGS`
matching the board. Applications using `standalone_asm.mk` record assembler
flags instead. Prebuilt images must fit their BRAM and DDR windows.
The dense `sw_ddr.txt` starts at `0x80000000` and must reach the last
initialized DDR byte in the ELF, including gaps between sections. Even
one word needs a working DDR master. The length check does not compare
the file contents to the ELF. `--skip-build` does not check whether
the sources have changed. Rebuild to load the current sources. Keep the
build files in place until the load finishes and debug with the ELF you
loaded. The CoreMark-PRO workloads share a build directory, so building
another one replaces those files.

The applications in the loader's [`VEC_VLEN_APPS`](load_software/load_software.py)
set use the board's vector width and advertisement defaults. For VCU118,
the programmer records the image profile by exact target name and server
endpoint. Programming an image without metadata clears that target's profile.
For a connected VCU118 load with `--vector`, the loader selects the target
once before compiling or validating the application. It uses that target's
recorded VLEN for the listed applications, `linux_boot` and `opensbi_smoke`.

For an offline build, `--build-only --target-exact NAME` with the same server
reads that target's profile without cable discovery. A positional host uses
port 3121. Both connected and offline lookups for a specific target use only
its own record, even if the profile is missing. Without `--target-exact`,
`--build-only` reads a separate offline record and checks the default work
image's verified metadata only if that record is absent. A `--target` pattern
requires discovery and cannot select a profile offline.

With no known vector width, the default is 256 bits. Use `--vlen` to select
a different width for vector-width applications or `linux_boot`.
An explicit width must match the selected profile's VLEN. Use `--vlen 0` for
`vec_state_test` on a scalar core. This clears `VEC_ADVERTISE` and rejects
`--vec-advertise`.
The loader passes `-DVEC_VLEN` (and `-DVEC_ADVERTISE` for `vec_state_test`)
through `EXTRA_CFLAGS`, so `.frost-build-config.bin` and its SHA-256 hash
distinguish each width and advertisement configuration, and `--skip-build`
rejects mismatched prebuilt images. Conflicting `VEC_VLEN` or `VEC_ADVERTISE`
definitions in an inherited `EXTRA_CFLAGS` environment variable are rejected.

## Collecting CoreMark-PRO results

Use a clean checkout with the pinned CoreMark-PRO submodule initialized.
Program the board first. Supply the file that matches the loaded image and
its source revision (defaults to `HEAD`). The sweep hashes the file. It
cannot verify which image is running. Check that the board configuration
matches that image. It takes the clock from a VCU118 image's metadata file
where there is one, and otherwise the clock of the design it loads for: set
`FROST_LINUX_RVY_HYBRID=0` for an image built with `--no-rvy`, and
`FROST_CPU_CLK_HZ` for an image at another clock.

```bash
./fpga/sweep_coremark_pro.py --board x3 --official ~/private/run1 \
    --image "$IMAGE" --image-commit "$REVISION" --iteration-multiplier 3
```

Choose a new directory outside Git. The sweep runs all nine workloads
from DDR with the full reference data and the original MITH entry point.
For a VCU118 vector configuration add `--loader-extra=--vector`. Each pass
runs one verification (`-v1`) followed by three timings (`-v0`) per workload.
Both SingleCore and MultiCore use one context and one worker on a single
core. The second pass measures the best available concurrency separately.

The sweep keeps one UART log per workload. Only a complete run writes
`result.json`, with image and source identifiers, clock, memory, compiler,
flags, sample rates, medians and both marks. As in the upstream Perl tools,
rates round to two decimals before taking each median. Keep these files
private until the owner has submitted the result. Each new figure needs
its own submission.

Every sample must span at least 1,000 timer ticks. Each timing must also
last at least ten seconds. Verification always takes one iteration. The
registry counts suit the regression sweep and are too short for a submission
on X3, so the example triples them. If a timing is still short, start a fresh
run with a larger `--iteration-multiplier`.
`--timeout` covers building, loading and running each sample, including
untimed input preparation. A loader failure, missing report or validation
error stops the sweep.

## Divided-clock builds

`--cpu-clock-div N` divides the CPU clock by N for functional testing. UART,
timers, the loader, and Hello World follow the divided clock; DDR and
Ethernet keep their own clocks. By default the build uses one
`RuntimeOptimized` placement and one `RuntimeOptimized` run per routing step.
A second route can run if optimization after the first route fails to produce
a final checkpoint. Divided-clock builds do not update the
[utilization table](#fpga-resource-utilization).

Loading and hardware regression assume the full-rate clock on X3. For a divided
build, set `FROST_CPU_CLK_HZ` to the actual clock; this also sets the clock in
the Linux device tree. Benchmark scores are compared only where a baseline
matches the board and clocks; BRAM CoreMark scores compare across CPU clocks.
[CoreMark® comparisons](#coremark-results) for DDR workloads use the configured
CPU clock and the DDR clock specified by the board design. Set `actual_hz` in
Hz from the selected build configuration before running the examples below (or
replace the parameter expansion with that integer value).

```bash
./fpga/build/build.py x3 --cpu-clock-div 4
./fpga/program_bitstream/program_bitstream.py x3
FROST_CPU_CLK_HZ="${actual_hz:?Set actual_hz from the selected configuration}" ./fpga/load_software/load_software.py x3 hello_world
FROST_CPU_CLK_HZ="${actual_hz:?Set actual_hz from the selected configuration}" ./fpga/hw_regression.py --board x3 hello_world itlb_test
```

## Misaligned accesses

X3 and VCU118 perform plain misaligned loads and stores to cached DDR in
hardware by default. `./fpga/build/build.py vcu118 --no-misaligned-hw`
disables the engine at synthesis. Those accesses then trap for firmware
to handle. The `misaligned_test` program requires the engine.

## Vector unit

X3 includes the 256-bit vector unit with `misa.V` advertised by default.
`./fpga/build/build.py x3 --no-vector` synthesizes X3 without the unit
(`VECTOR=0`, `VECTOR_ADVERTISE=0`). The setting is recorded with the
synthesized checkpoint: a resumed build must give the same choice, so a plain
`x3` command does not resume a `--no-vector` checkpoint. A `--no-vector` build
does not refresh the [utilization table](#fpga-resource-utilization). The loader and
`hw_regression.py` have no matching option and treat every X3 image as the
vector configuration, including the device tree they build for Linux, so use
the default image for vector applications and Linux.

The [lane build guide](build/README.md) gives the `--vector-fp-lanes` choices
and defaults for each target.
When the Linux device tree gives no vector length, the ISA probe can take
it from the VCU118 image selection or the board's vector parameter binding.

VCU118 includes the vector unit by default, while with `--no-rvy` it leaves the
unit off unless `--vector` is given. The build enables it (`VLEN=256`,
`VECTOR=1`, `VECTOR_ADVERTISE=1`), places
`gen_vector_unit.u_vec_unit` in its own SLR1 pblock (`pblock_vec_slr1`, via
`boards/vcu118/constr/vcu118_vector.xdc`), selects its CPU clock (125 MHz by
default with RVY, 100 MHz without it) in the MMCM, DDR block design, and boot
ROM, and
runs `AggressiveExplore` first-pass routing followed by up to three
`AggressiveExplore` physical-optimization passes after routing. Load
software and run regressions against that FPGA image with `--vector` (and
`--vlen 128` or `512` when built at a non-default width). The VCU118 flash tools
support the scalar configuration and all three vector widths, with default
device trees for the RVY hybrid design and for the design without RVY.
See the [VCU118 guide](../boards/vcu118/README.md).

For X3, `--normal-fetch-lines 256` retains the default 8 KiB instruction cache for Normal memory. `--normal-fetch-lines 512` selects 16 KiB without changing the DDR L1I capacity. The capacity is recorded with the synthesized checkpoint; resumed builds must request the same value. Simulation exposes the corresponding `NORMAL_FETCH_LINES` top-level parameter.

## Vector and floating-point switches

`build.py` passes the selected environment variables to synthesis.
`FROST_VEC_MUL_LANES` accepts `4` or `8` with `--vector --vlen 512`.
Four lanes use two beats per destination register. The remaining switches
accept `0` or `1`. An unset variable uses its default.

| Variable | Default |
| --- | --- |
| `FROST_VEC_MUL_LANES` | `8` at VLEN 512 only |
| `FROST_VEC_FP_ROLLING` | `1` with 256-bit or 512-bit vectors, otherwise `0` |
| `FROST_VECTOR_DOT4` | `1` |
| `FROST_DOT_FP_PAIR` | `1` with 256-bit or 512-bit vectors and `FROST_VECTOR_DOT4=1`, otherwise `0` |
| `FROST_ZFBFMIN` | `1` |
| `FROST_VECTOR_ZVFBFMIN` | `1` |
| `FROST_VECTOR_ZVFBFWMA` | `1` |
| `FROST_VECTOR_BF16_ROLLING` | `1` with 256-bit or 512-bit vectors and `FROST_VECTOR_ZVFBFMIN=1`, otherwise `0` |
| `FROST_VECTOR_ZVFH` | `1` |
| `FROST_VEC_EARLY_LOAD` | `1` |
| `FROST_VEC_STRIDE_SPAN` | `1` |
| `FROST_VEC_FAST_TURN` | `1` |
| `FROST_VEC_SUM_UNIT` | `1` |
| `FROST_VECTOR_ZVVM_STATE` | `0` |
| `FROST_VECTOR_ZVVM_TILE` | `1` with vectors, otherwise `0` |
| `FROST_VECTOR_ZVVM_INT` | `1` with vectors, otherwise `0` |
| `FROST_VECTOR_ZVVM_BF16` | `1` with vectors, otherwise `0` |

An override needs a matching directive in the checked-out CPU or vector
package. Examples inside comments or strings do not make a switch available.

```bash
FROST_VEC_FP_ROLLING=0 ./fpga/build/build.py x3 --stop-after synth
FROST_VEC_FP_ROLLING=0 ./fpga/build/build.py x3 --start-at opt
```

The generated tree lists each enabled BF16 extension in both ISA
properties with either lane count. The default VLEN 256 and 512 vector builds use BF16 read-ahead.
Two lanes use `FROST_VECTOR_BF16_ROLLING` for the dedicated reader.
Four lanes use `FROST_VEC_FP_ROLLING` for all BF16 forms.
X3 defaults to four lanes. VCU118 defaults to two. Both support four
lanes at VLEN 256 and VCU118 supports four at VLEN 512.
Use the same switches for the build and packaging.

Vector builds at VLEN 128, 256 and 512 enable all three matrix datapaths
by default and publish the six implemented matrix extensions. `Zvvbf16fp32mm` is
independent of BF16 read-ahead. Each enabled datapath requests the upper
`vtype` fields. Set `FROST_VECTOR_ZVVM_STATE=1` to request those fields
with the three datapaths off. Set all four `FROST_VECTOR_ZVVM_*` switches
to `0` for the base vector configuration. An explicit `1` requires a vector
unit. See [Linux discovery](../linux/README.md#integrated-matrix-extension)
for the device tree names, packaging override and ISA probe.

Some bare-metal vector programs read `vtype` back or probe reserved words, so
their expected values depend on these switches. They are listed in
`ZVVM_STATE_APPS` in `common/zvvm.py`, and the Python loader compiles them for
the image's switches: a VCU118 image with recorded metadata supplies its own,
and otherwise the loader reads `FROST_VECTOR_ZVVM_*` from the environment with
the defaults above. For an image built with other values, set the same
variables when loading.

The Python loader and regression CLI offer `vec_bf16_test` on
X3 only. Simulation also supports `VLEN=512`. Direct Tcl loading uses the
supplied image and application name. The caller selects the matching width.
The program expects each BF16 instruction to run or
trap according to the switches compiled into it. Without `EXTRA_CFLAGS`, it
expects the three default BF16 extensions (`Zfbfmin`, `Zvfbfmin`, `Zvfbfwma`)
and binary16 (`Zvfh`) to be enabled, matching a default X3 image:

```bash
./fpga/load_software/load_software.py x3 vec_bf16_test
```

For an image built with BF16 disabled, pass matching `=0` definitions in
`EXTRA_CFLAGS`:

```bash
EXTRA_CFLAGS="-DFROST_ZFBFMIN=0 -DFROST_VECTOR_ZVFBFMIN=0 -DFROST_VECTOR_ZVFBFWMA=0" \
  ./fpga/load_software/load_software.py x3 vec_bf16_test
```

For an image built with `FROST_VECTOR_ZVFH=0`, add `-DFROST_VECTOR_ZVFH=0`.
`FROST_VECTOR_BF16_ROLLING` changes nothing the program expects. With
`--skip-build`, changing `EXTRA_CFLAGS` neither rebuilds the program nor checks
it against these settings.

The [vector unit guide](../hw/rtl/cpu_and_mem/cpu/vector/README.md) describes the
hardware they select. `build.py` refuses a non-default value that the RTL
packages in the checkout do not read, since synthesis would ignore it.
`FROST_DOT_FP_PAIR=1` needs RTL that can run an FP instruction beside packed
dots.

`build_step.tcl` uses the environment value or the default and stops if the
Vivado fileset holds a conflicting definition. On targets without the required
hardware, it can omit an unset rolling or pairing macro so the RTL selects
the effective default.

The synthesized checkpoint records the resolved values in `netlist_config.json`
on X3 (`x3_netlist_config_v8`) and `vcu118_netlist_config.json` on VCU118
(`vcu118_netlist_config_v3`). Both record `vector_fp_lanes` as 2 or 4 for a
vector build and 0 for a scalar build. A switch record missing only
`FROST_VECTOR_DOT4` uses the historical value `1`. Both schemas also record the
resolved NIC GTY receive equalizer (`gty_rx_eq`). The mode is `LPM` by default,
including when `FROST_GTY_RX_EQ` is unset or empty. The mode names `LPM` and
`DFE` are case-sensitive. `--gty-rx-eq` must agree with `FROST_GTY_RX_EQ` if
both are set. A resume, fork
(`--snapshot-physopt-from`), sweep, report promotion, or FPGA image handoff must
match the checkpoint's FP lane count, switches and `gty_rx_eq` before opening or copying the
checkpoint or launching Vivado. Older checkpoints without a recorded `gty_rx_eq`
are treated as unknown and require a new synthesis. An X3 build with a
non-default switch, `--vector-fp-lanes 2` or `FROST_GTY_RX_EQ=DFE` does
not refresh the [utilization table](#fpga-resource-utilization).

## Cluster memory links

`./fpga/build/build.py vcu118 --memory-link-stages N` (0 to 3, default 0) sets
the register stages on the links around the cluster memory at synthesis.
`--split-cluster-slr1` also places the cluster memory in SLR1 and checks the
SLR crossings after placement. It needs two or more stages. X3 builds reject a
nonzero stage count and the split. See the
[VCU118 guide](../boards/vcu118/README.md#cluster-memory-in-slr1) and the
[link protocol](../hw/rtl/cpu_top/README.md#hart-and-cluster-memory-links). The
split has been checked on netlist models only. Vivado has not yet run on this
layout.


## RVY design

By default `build.py` builds the RVY (CHERI capability) design with Zyhybrid and
the vector unit: synthesis defines `FROST_RVY=1` and `FROST_RVY_HYBRID=1`. The
hart leaves reset in Integer Pointer Mode, so its programs, firmware and Linux
are the usual RV64 builds, the same as without RVY; capability code turns
Capability Pointer Mode on. The vector unit checks each memory access against
its authorising capability.

FROST follows draft version 0.9.10.1 of the
[RISC-V CHERI specification](https://github.com/riscv/riscv-cheri) with selected
corrections through
[`f24621e3`](https://github.com/riscv/riscv-cheri/commit/f24621e3afec059dc7a20f940e7df6a6ec6198a1).
FROST uses bit 9 for `menvcfg.Y` and `senvcfg.Y` and follows the revised fault
priority for tagged capability stores. With Zyhybrid, the root capability
selects Integer Pointer Mode.

The X3 defaults to CPU clock divider 1 with or without RVY. The VCU118 selects
its default clock from the RVY and vector settings.

| Board | Default (RVY hybrid) | `--no-rvy` |
|---|---|---|
| X3 | 322.3 MHz, vector | 322.3 MHz, vector |
| VCU118 | 125 MHz, vector; 100 MHz with `--no-vector` | 200 MHz, scalar; 100 MHz with `--vector` |

`--no-rvy` alone builds the design without RVY with its own default clocks and
synthesis generics. The
VCU118's `--cpu-clock-hz` takes 100, 125, 150 or 162.5 MHz for an RVY build with
the vector unit, and 100 or 200 MHz for a scalar build. With RVY and the vector
unit the VCU118 build also applies
`boards/vcu118/constr/vcu118_rvy_vector.xdc`, which lets the SoC peripherals,
except the 10G MAC, leave SLR2 to make room there for the capability logic.

`--no-rvy-hybrid` builds the purecap-only design, which runs purecap code only.
The program that initialises its BRAM (the boot ROM on the VCU118, `hello_world`
on the X3) is the purecap build, which needs the
[RVY compiler](../docs/tooling.md#rvy-compiler) (`FROST_RVY_LLVM`).
Design and program are paired by the build: `--bram-program integer|purecap`
states the program explicitly and the wrong pairing is refused, as is a
`FROST_RVY`, `FROST_RVY_HYBRID` or `FROST_PURECAP` in the environment that
disagrees with the command line. All are fixed at synthesis.

The predecode images of the instruction memory are written for the design:
`common.mk` passes `--rvy` to `generate_imem_predecode_init.py`, so 16-bit
instructions are expanded in RV64Y capability mode, and the hybrid design's core
expands them again in Integer Pointer Mode.

The capability tag table takes the top 1/128 of DDR, where every access faults.
For the hybrid design, `load_software.py` ends the programs' and Linux's memory
below it and names the design's extensions in Linux's device tree; a supplied or
prebuilt device tree must name them too, and one of a design without RVY must
not. A prebuilt program must have been built for the design: its build stamp
tells integer from purecap code, and whether an integer program was built for an
RVY design. The VCU118 image's metadata records RVY, the vector length and the
clock; the loader and `hw_regression.py` follow it, and refuse options that
differ from it. A recorded purecap-only design (RVY without Zyhybrid) takes
purecap programs only: set `FROST_PURECAP=1` and `FROST_RVY_LLVM`. The loader
refuses Linux, OpenSBI and integer images on it. Without metadata, as on the X3,
they expect the default image: pass `--no-rvy-hybrid` for one built with
`--no-rvy`, `--no-vector` for a scalar VCU118 one, and set `FROST_CPU_CLK_HZ`
for a clock other than the design's default. `ddr_walk` covers all of DDR and needs an image without RVY. For a
capability design the loader's image checks also require every load segment,
zero fill included, and the heap to end below the tag table. The VCU118 flash
tools require a capability design's device tree, one that names `y` or
`zyhybrid`, to end its memory below the tag table, and the programmer checks
the tree's extensions against the configuration's metadata.
A benchmark score is compared where a baseline matches the board and clocks
(BRAM CoreMark scores compare across CPU clocks) and reported otherwise.

A build resumed from an X3 checkpoint must select the checkpoint's design; on the
VCU118 it takes the design from the checkpoint. An RVY build, or one at a clock
other than the rated one, does not update the
[utilization table](#fpga-resource-utilization).

## Profiling counters

`--perf-counters` includes the `mperf*` profiling counters. They are left out
by default, at any clock, and the counter CSRs then read zero. The setting is
fixed at synthesis. See the
[counter reference](../hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/README.md).

The counters are machine-mode CSRs, so Linux cannot read them.
`debug/cache_counters.py` reads the cache counters over JTAG while anything
runs, halting the hart through OpenOCD only to take each snapshot and read
it. `window` takes a snapshot, runs a command or waits, then takes another
and reads both from the cache block's two snapshot banks, and prints the
deltas with the L2's write costs. It counts the window's cycles with the
`time` CSR, since Linux's perf support can stop and preload `mcycle`.
The Tcl helper requests `riscv autofence off` when supported. If OpenOCD
executes FENCE.I before resume, it drains committed stores, invalidates L1I
and synchronizes instruction-copy writes. Dirty L1D data remains available
to coherent home probes. Stop the Vivado `hw_server` first;
`FROST_JTAG_SERIAL` selects the cable as for `debug/openocd_x3.cfg`:

```bash
./fpga/debug/cache_counters.py window -- ssh root@192.0.2.2 'dd if=/root/big of=/dev/null bs=1M'
./fpga/debug/cache_counters.py window --seconds 30
./fpga/debug/cache_counters.py window --load-waits --seconds 30
```

`window --load-waits` can also bracket `-- COMMAND`. At each boundary a
single capture freezes indices 79, 80 and 120 together. The reader samples
the `time` CSR after the request and saves it with the three values before
resuming the hart. The `FROST_LOAD_START` and `FROST_LOAD_END` lines contain
those values, and `FROST_LOAD_WINDOW` contains their deltas and the elapsed
core cycles.
Indices 79 and 80 split the cycles with an incomplete load at the head of
the reorder buffer by whether the load queue has any memory response
outstanding. Index 120 sums occupied home fill slots, so multiple fills
can contribute in one cycle. The elapsed cycles include the debugger halts
between captures. An absent bank or missing index yields
`FROST_LOAD_WINDOW unavailable` and exit status 1.
An isolated decrease suggests a 64-bit wrap. Multiple decreases suggest a
reset. Either case invalidates the window.

An OpenOCD run stopped between its halt and its resume, by a timeout or
Ctrl-C, can leave the hart halted; `cache_counters.py resume` resumes it.

Bare-metal programs read the counters themselves. CoreMark-PRO built with
`COREMARK_PRO_CACHE_COUNTERS=1` prints the deltas over its timed region as a
`FROST_CACHE_COUNTERS` line, which the loader passes through from the
environment, and `cache_counters.py summarize` reports a sweep's log:

```bash
COREMARK_PRO_CACHE_COUNTERS=1 ./fpga/sweep_coremark_pro.py --board x3 -v0 | tee sweep.log
./fpga/debug/cache_counters.py summarize sweep.log
```

## VS Code debugging

The [FROST extension](../tools/vscode-frost/README.md) handles programming,
loading, debugging, the serial console, and handing the cable between Vivado
and OpenOCD. Run **FROST: Configure Target** after installing it.

To debug from the command line, load a `--debug` build. The CPU is running when
the loader exits, except on an FPGA image that has only the release timer. There
the debug module can stay in reset for a while longer, so wait for the image
reset to release the CPU (1.9 s at full rate, 3.6 s at half rate). Stop the
Vivado `hw_server` that owns the cable, then run:

```bash
openocd -f fpga/debug/openocd_x3.cfg
riscv64-linux-gdb sw/apps/hello_world/sw.elf \
  -ex 'mem 0 0x40000 rw' -ex 'mem 0x80000000 0xc0000000 rw' \
  -ex 'set mem inaccessible-by-default on' \
  -ex 'target extended-remote :3333'
```

The `mem` commands limit GDB to BRAM and DDR, so it never reads a device
register that has read side effects, such as the UART receive register.
Software breakpoints work in BRAM and DDR; hardware breakpoints and
watchpoints are not available. Debugger memory access is slow, so load whole
images with the JTAG loader rather than through GDB. See the
[debugger limits](../tools/vscode-frost/README.md#debugger-scope).

[`.vscode/launch.json`](../.vscode/launch.json) also has a manual
configuration, **FROST: X3 loaded hello_world**, that attaches to an already
loaded image at its current PC, with a matching OpenOCD task that logs to
`.vscode/openocd.log`. To give the cable back to Vivado, pause,
enter `-exec detach`, stop the session, and end the OpenOCD task. Reload the
image after a debugger crash, or when initialized DDR data must be restored.

## Hardware regression

The runner selects the bare-metal checks for the target. It runs the
debug-port check where configured, nine bare-metal CoreMark variants, all
nine CoreMark-PRO workloads and Debian from an NFS root. The CoreMark-PRO
stage uses one performance sample per workload for regression checks. Four
CoreMark variants run after the Debian checks in the same session. The DDR
ECC check runs last where supported.
The cjpeg regression sample uses the loader's DDR default.
Prepare the [Debian export](../docs/debian_nfsroot.md#hardware-regression) and
describe it in the Git-ignored `fpga/site.env`:

```text
FROST_LINUX_NFSROOT=192.0.2.1:/srv/nfs/debian
FROST_LINUX_IP=192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off
```

```bash
./fpga/hw_regression.py --board x3                       # default stages
./fpga/hw_regression.py --board x3 linux_boot            # selected stage
./fpga/hw_regression.py --board x3 copy_pair dram_timing  # opt-in measurements
```

The default `irq_take_hold_test` stage checks that a machine timer interrupt
can enter before a pending uncached store-conditional and that resuming and
retrying it increments the BRAM word exactly once. The same image checks
LR/SC and AMO results in read-cached BRAM.

Use the standalone loader and the interactive fixture procedure for the
[ECC demand-read diagnostic](../sw/apps/x3_ue_each_ddr_read/README.md).

When `linux_boot` is selected, the runner needs local access to the export,
write access to its `usr/local/bin`, and a Linux cross compiler
(`FROST_LINUX_CROSS_COMPILE` overrides discovery). It boots the pinned Debian
kernel with the matching initramfs from the export. `FROST_LINUX_KERNEL`,
`FROST_LINUX_INITRD` and `FROST_LINUX_DTB` (or `--linux-dtb`) override the
packed inputs. The regression adds `systemd.mask=` arguments when it
generates the device tree. Supplied DTBs and prebuilt images use their
existing boot arguments. Environment variables override `site.env`. Before the first
stage the runner builds or reuses the test userspace and firmware and checks
`dtc`, the NFS setup and any supplied DTB's header and size. A preflight failure
exits with status 1. With `--keep-going`, other stages run and `linux_boot`
reports `ENV_FAIL`. A supplied DTB's vector settings are checked when the
runner reaches `linux_boot`. A mismatch stops the run there. The runner also
builds the memory error driver (`linux/frost-memerr`) for the pinned kernel
unless `FROST_MEMERR_MODULE` names a prebuilt module. It installs either
module as `/usr/local/bin/frost_memerr.ko` in the export, regardless of the
source filename. After login it loads the driver and
requires zero memory error counts. On X3 it requires an active ECC reader
with an advancing, unsaturated poll count. A saturated count leaves reader
liveness unknown. On VCU118 it expects zero CPU-visible ECC polls because
the controller's ECC registers are accessed through JTAG. The stage runs the
debugfs scrub self-test and requires its pass line and counters. With
`patrol_seconds=10`, it requires patrol progress and a full pass within 150
one-second waits, then reloads the module at the daily default and checks
that the bound device exposes its patrol line count again.

Before reporting a timeout at a Linux boot deadline after the load marker, or at a
guest CoreMark reply deadline, the runner searches unread console output for a
kernel failure. The search has a two-second wait budget. During Linux CoreMark,
the runner also checks any bytes it read before a console read error. A detected
kernel failure gives `FAIL`. A kernel failure of the new image takes precedence
over a loader error, and the runner prints the loader's last output.
The scanner treats `BUG:` immediately after `DE` as `DEBUG:` output, including
when the `DE` came from an unfinished command echo.

The `debug_port` stage, which follows `hello_world`, reads `dtmcs` and
`dmstatus` through OpenOCD (`debug/hw_debug_check.tcl`). It starts a raw DMI
read and issues `dmihardreset` before collecting the response. It checks the
reset capture and uses the next DMI access to read `hartinfo`. It halts the
running hart, reads `dpc`, resumes it, reads `dtmcs` with sticky status intact,
and repeats the reset and `hartinfo` checks while DMI is idle. Earlier
designs that retain DMI address or data across `dmihardreset` fail this
check cleanly while leaving the hart running. Background polling stays off
during the raw scans so their instructions stay selected. The script restores
polling on every exit path.
The [RTL debug guide](../hw/rtl/README.md#debug) describes DMI capture,
abstract commands and resume acknowledgements.

The script prints one fixed sequence of `FROST_DEBUG key=value` lines on
stdout and then `FROST_DEBUG_DONE`; OpenOCD's own log is on stderr. The check
transcript passes only if OpenOCD exits 0 with no `Error:` or
`FROST_DEBUG_ERR:` line on stderr, stdout is exactly that sequence (any text
before, between or after, a missing, repeated, reordered or malformed line
fails, and the message quotes the first offending line), both readings of
`dtmcs` and of `hartinfo` agree, `dtmcs` has version 1, 7 address bits, no
sticky error and zero reserved bits, `hartinfo` is the debug module's constant,
`dmstatus` reports the halted and then the running state of a single available
hart with nothing else set, and `state_left` is `running`.

Whenever the OpenOCD check process was started, the stage always ends by
running a separate OpenOCD process (`frost_debug_recover`, 30-second limit)
while the host cable lock is still held, including when the stage is
interrupted by `SIGINT` (Ctrl-C) or `SIGTERM`. During the stage, `SIGTERM` is
converted to an interrupt exception and the previous handler is restored on
exit; after confirmation finishes, the interrupt is re-raised. That second
process resumes the hart if it is halted and prints its state. Confirmation
succeeds only if the second process finishes in time, exits 0, prints no error
marker on stdout or stderr, and prints exactly `FROST_DEBUG state_left=running`
followed by `FROST_DEBUG_DONE`. The first transcript never decides the hart's
state on any path. Any other confirmation outcome, or an interrupt during
confirmation itself, reports the hart state as `UNKNOWN` (`FAIL` on normal
return) and prints the manual recovery command:

```bash
FROST_JTAG_SERIAL=<cable serial> ./fpga/debug/cache_counters.py resume
```

Stop Vivado's `hw_server` before running that manual recovery command.

The `debug_port` stage outcomes are `PASS` (primary check passed and the
separate process confirmed the hart running), `SKIPPED` (`FROST_JTAG_SERIAL`
is unset; neither pass nor failure, though a selection of only skipped stages
fails), `ENV_FAIL` (`OPENOCD` is missing or cannot start, or the host lock file
cannot be opened), `TIMEOUT` (the primary check exceeded 60 seconds and the
confirmation process confirmed the hart running), and `FAIL` (`hw_server` held
the cable past three minutes, the primary check failed, an unexpected exception
occurred, or confirmation did not prove the hart running). Any non-signal
exception inside the stage becomes `FAIL` with a masked message, never a
traceback. The stage does not use the UART, so a selection of only `debug_port`
and `ddr_ecc` does not check that the UART is free. `OPENOCD` names the OpenOCD
executable if it is not `openocd` on `PATH`. OpenOCD and Vivado's `hw_server`
cannot share the cable, so the stage waits up to three minutes for `hw_server`
to exit, which it does on its own shortly after its last client, and fails if
it does not. Everything the runner prints, and the text of every setup failure
it raises, masks the cable serial case-insensitively as `<cable serial>`,
because logs get pasted into issues.

The Linux preflight also checks the version of `frost_net10g` inside the
initramfs against `MODULE_VERSION` in `linux/frost-net10g/frost_net10g.c`. The
regression host requires `unmkinitramfs` (from `initramfs-tools-core`) and
`modinfo` (from `kmod`) on `PATH`. The preflight unpacks the initramfs into a
private temporary directory with `unmkinitramfs`, finds every regular file
named `frost_net10g.ko`, `frost_net10g.ko.xz`, `frost_net10g.ko.zst`, or
`frost_net10g.ko.gz`, reads each copy's version with `modinfo -F version`, and
always removes the temporary directory. The search descends into ordinary
directories with these names. `unmkinitramfs` unpacks only the early section
and the first compressed archive (the layout produced by `update-initramfs`).
The preflight success line gives this scope. At least one copy must exist in what
`unmkinitramfs` unpacks, and every copy must report the tree's exact version.
Preflight fails if a tool is missing, exits nonzero, times out, or prints no
version, multiple versions, or a version without a trailing newline. A
module-name symbolic link or special file, an absent module, a version
mismatch, or another error in the module check also fails preflight. The
message names the failing check and gives the required version and rebuild
steps in `docs/debian_nfsroot.md` step 3. A mismatch also gives the version
found in the initramfs. Without `--keep-going`, the run
prints that message as `ERROR: linux_boot: ...` and exits 1 before any stage;
with `--keep-going`, the other stages run and `linux_boot` appears in the
summary as `ENV_FAIL`.

As the authoritative check of the module actually loaded by the kernel, the
Linux stage reads `/sys/module/frost_net10g/version` after reaching its shell
prompt and before running the network test, and requires an exact match against
the tree's `MODULE_VERSION`. A mismatch, missing file, or unreadable output
fails the stage immediately with the same step 3 rebuild instructions.

The Linux stage accepts systemd `running`, or `degraded` when every failed
unit is a `session-N.scope` with `Result=resources`. It logs the tolerated
scopes. Any other failed unit or result fails the stage.
Before NIC loopback, the stage drops dentry and inode caches and copies the
static test to `/dev/shm`. It passes the interface from the kernel's `ip=`
parameter and checks the interface reported by each loopback run. The test
opens its sysfs descriptors while the link is up, then holds it down for
65 seconds to expire NFS's default directory attribute cache. The shell
opens its restoration files before the
test, restores MTU, flags and IPv6 through those descriptors, then writes,
syncs and removes a root file to check NFS recovery.

Stage selection follows `--board`. The `bootrom` stage is specific to VCU118.
`memerr_readback` requires the X3's CPU-visible ECC reader.
The `bootrom` stage requires FSBL, OpenSBI, a device tree and U-Boot in flash.
It requires the ROM's FSBL CRC verification, the FSBL's verified boot chain
and handoff, then the U-Boot banner and `frost=> ` prompt, in that order.
The prompt must remain at the end of the capture for one second of UART
silence. Progress belongs to the most recent ROM startup.
HALT messages, validation failures and trap diagnostics fail the stage.
Its timeout is at least 600 seconds, including compilation, loading, DDR
preparation and flash reads. A larger `--timeout` extends that budget.

On X3 and vector VCU118 builds, the default list includes
`vec_tile_lsu_test` when tile transfers are available and `vec_matrix_test`
when the image has integer or BF16 matrix arithmetic. Each runs as a
bare-metal program and checks its own answers. To run just these stages
on an X3 with the default extensions, use
`./fpga/hw_regression.py --board x3 vec_tile_lsu_test vec_matrix_test`.
For VCU118, pass `--board vcu118 --vector`, which a recorded image's
configuration makes the default. Recorded width and matrix
options select the tests for that image. An explicit request for an
unavailable stage fails before loading the program. The tile test uses
cached DDR, page tables and uncached BRAM even when the program boots
from BRAM.

On X3, `vec_crypto_exec_test` uses cached DDR for its vector operands.
To place the program in cached DDR as well, select the stage with
`./fpga/hw_regression.py --board x3 --loader-extra=--ddr vec_crypto_exec_test`.
`vec_state_test` is registered for both X3 and VCU118. For a VCU118 vector
image without RVY, pass `--no-rvy-hybrid --vector` with `--board vcu118`. The runner adds vector-unit
stages, except `vec_bf16_test`, which only X3 takes, and uses the vector
build's CPU clock. The default list includes `vec_dot4_q4_bench`, which runs
at VLEN 256 and 512. On a 128-bit build, name the stages to run, for example
`./fpga/hw_regression.py --board vcu118 --vector --vlen 128 hello_world vec_state_test`.
Run the CoreMark-PRO sweep directly with
`./fpga/sweep_coremark_pro.py --board vcu118 -v0 --loader-extra=--vector`.
When the runner starts the sweep on VCU118, it forwards an explicit
`--vector` or `--no-vector` as a single argument, either
`--loader-extra=--vector` or `--loader-extra=--no-vector`.

The standalone runner uses the offline VCU118 record and default image
lookup described under [Loading Software](#loading-software). Use `--vlen`
to specify the vector width if the record is unavailable. The runner
checks an explicit width against the recorded VCU118 vector image,
forwards it to vector-width stages and VCU118 vector `linux_boot`, and
forwards `--vec-advertise` or `--no-vec-advertise` only to `vec_state_test`.
It rejects `--vlen 0` alongside vector-unit stages or VCU118 vector
`linux_boot`.

The interactive `debug_target` and [X3 ECC capture diagnostic](ddr_ecc/README.md)
and external-link `nic_echo` and `nic_bench` applications are excluded from the
default sequence. Run `x3_ecc_capture_order` only with its JTAG and UART driver.
On VCU118, load `bpred_probe`, `fplat_probe`, `mispen_probe`, `print_clock_speed`,
and `tomasulo_perf` individually for diagnostics. These applications report
observations without an acceptance limit for that target.
`perf_off_test` checks that the profiling counters are absent, so it fails
against a bitstream built with `--perf-counters`. `--timeout` covers build,
load, and untimed input preparation as well as benchmark execution. A
bitstream at half the standard clock needs
`--timeout 4200 --linux-timeout 3600` to run every application, benchmark
workload, and Linux check.

For each UART application and CoreMark-PRO workload, the loader must exit
successfully within the timeout. Only UART output after the loader prints
the `FROST_LOAD_COMPLETE` line counts. A zero loader exit before the
deadline without that line returns `LOAD_FAIL`. Loader failures and
timeouts show the captured loader output. The summary shows the
`loader_exit` code. A negative code identifies the signal that terminated
the loader. The software loader sends `SIGKILL` to Vivado's programming
process group before reaping its leader. Hardware servers in a separate
group can outlive the loader. An operation already in progress in the
kernel or hardware server may still complete. The boot soak waits for
loader cleanup before reporting Ctrl-C, including repeated interrupts.

Set `FROST_CPU_CLK_HZ` to the build's CPU frequency when overriding the
board default. The CoreMark-PRO stage checks the total score against the
baseline for the selected board and CPU clock. A drop beyond the score
tolerance fails the regression. The summary reports the CPU clock with the
score and warns when the score is informational because a recorded baseline
is unavailable. All workloads must pass.

### CoreMark® results

X3 and both scalar and vector VCU118 configurations run all thirteen
variants. The
[CoreMark guide](../sw/apps/coremark/README.md#measuring) lists the
environment and compiler options for each pair.

```bash
./fpga/hw_regression.py --board x3 coremark
./fpga/hw_regression.py --board x3 --coremark-variant sv39-tuned
./fpga/hw_regression.py --board vcu118 --coremark-variant linux-o3
./fpga/hw_regression.py --board x3 --skip-coremark
```

`coremark` selects the full table including the Debian boot and its checks.
Use `--coremark-variant bram-pgo` for the on-chip check alone or
`--coremark-variant linux-o3-rvc` for plain GCC optimization with compressed
instructions under Debian. Repeat the option for more pairs. With `--keep-going`
each failed pair appears by name in the summary and other pairs still run.
A console timeout or failed Debian check prevents further Linux measurements
for that boot. Other stages can still run. `--skip-coremark` omits
the thirteen pairs and retains CoreMark-PRO and the usual Debian checks.

The default full regression takes one measurement per data set in 26
timed sections. To write or confirm a record, run the full matrix with an
explicit `--coremark-json PATH` or `--coremark-baseline PATH` and supply the
SHA-256 of the programmed image file, which the runner records but cannot
check against the board, as `--coremark-image-sha256 SHA256`.
A record session makes three complete rounds in table order, for 78 timed
sections. Each round runs the bare-metal variants, boots Debian, and runs the
Linux variants. A record loads 54 bare-metal programs and boots Debian three
times. A subset takes one measurement per selected
variant and data set.
Allow additional time for compilation, loading and Debian startup. The
Linux measurements share one boot per round. With a generated DTB, each boot masks
the guest's periodic timers and scheduler services (`apt-daily`,
`apt-daily-upgrade`, `dpkg-db-backup`, `e2scrub_all`, `fstrim`, `logrotate`,
`systemd-tmpfiles-clean`, `cron`, `crond`, `atd`, `anacron`) via
`systemd.mask=` kernel arguments.

Use Buildroot's GCC 16.2 for the static Linux programs. With another GCC
version, the default selection marks a program that fails to build or install
`SKIPPED` and continues. With the reference's version or an explicit
`coremark` or `--coremark-variant` selection, this is a failure.
Unset compiler, data set and memory overrides for these measurements.
Use `--skip-coremark` to keep custom settings for other stages.

Both official data sets must pass the reference CRCs and run for at least
ten seconds each. The application builds check the upstream source
manifest. On bare metal the runner checks the reported memory
placement, build settings and configured CPU clock. On Debian it checks
the guest executable's digest and reported compiler flags against the build.

The runner checks bare-metal CPU ticks against the configured clock and
Linux elapsed seconds against POSIX milliseconds. It compares each duration
with host time from the start banner to the report. A difference above 20%
fails the measurement. Check `FROST_CPU_CLK_HZ` if the reported and elapsed
times disagree.

In a record session, all three runs of each data set must pass the checks
and agree on program digests, iterations and final CRC. The
JSON file's `repetitions` retains the round number, timer ticks, program and
image digests and validation evidence for each run, plus each data set's
spread. Tick counts are CPU ticks for bare metal and POSIX milliseconds for
Debian. The published value is the middle performance run by unrounded
throughput, with the validation result from the same round.
The spread is the percentage by which the slowest score falls below the
fastest. A spread above 1% on bare metal or 2% on Debian appears as
`unstable` in the summary and fails the record session.

The runner prints the FROST revisions for the run and the measured reference.
It checks each data set against the matching entry in the
[X3 record](../sw/apps/coremark/scores.json) or the explicit reference.

| Mode | Measured result | Reference with kept runs | Single-run reference |
| --- | --- | --- | --- |
| Record | Middle performance run and its paired validation | The slowest kept run or the published run less the tolerance, whichever is lower | That run less the tolerance |
| Ordinary regression or subset | One measurement per data set | Slowest kept run for each data set less the tolerance | That run less the tolerance |

The default allowed drop, where one applies, is 0.5% for bare metal and 1% for
Debian and CoreMark-PRO. `--score-tolerance PCT` overrides all of them and
accepts a finite percentage from zero up to but excluding 100. Raise it for a
run that replaces the reference after an intended change, because a missed
threshold leaves only a partial record. A reference with one run per data set
falls in the last column.

On-chip RAM runs at the CPU clock, so the on-chip thresholds apply at
any CPU clock for the same target. DDR latency in cycles depends on the
ratio of the CPU and memory clocks. Cached DDR, Sv39 and Debian therefore
require the same clocks as the reference within one part per million.
The runner reports changes in the compiler or program hash even when it
cannot compare the rates. Linux also includes time
spent on interrupts and scheduling. Without a comparable entry the
runner reports the score and explains why it skips that comparison.
Use `--coremark-baseline PATH` with a complete record from the same target,
vector configuration and applicable clock to enable these checks on
VCU118 or at another X3 clock. A mismatched explicit reference is an error.
Confirming a full record against an explicit reference from the same
revision at matching clocks also requires matching program hashes and
iteration counts. For a subset, the runner reports program hash changes
alongside the usual checks. When reproducing a record, retain the verified
programming evidence alongside the benchmark logs to establish which image ran.

A successful complete run writes `sw/apps/coremark/coremark-results-BOARD.json`,
where `BOARD` is the loader target. It prints two Markdown tables, each
listing all thirteen builds in descending order of performance score. The
first shows CoreMark/MHz. The second also shows validation throughput.
`--coremark-json PATH` selects the output location.

A subset or failed run that reaches the summary writes the sibling
`*.partial.json` file with the evidence collected so far. An interruption
during the stages also writes a partial file once measurement has begun.
Early setup failures can leave both files untouched. Only a successful
complete run replaces the complete
record. To update the X3 reference and both README files,
see the [publication command](../sw/apps/coremark/README.md#measuring).

### DDR ECC status

`ddr_ecc/ddr_ecc_status.py [x3|vcu118]` reads the DDR controller's ECC
registers. It takes the DDR JTAG window from the selected board's DDR block
design. The ECC helper and JTAG programmer check the Hardware Manager
device name before issuing transactions. The X3 name is `xcu26_ux35`.
VCU118 device names start with `xcvu9p`. An ECC report requires a complete
set of 32-bit values at the expected addresses.
The regression stage checks ECC enable, status, and the correctable error
count after application traffic. Use `--clear` to report, clear the status
and count, and read them again. With the NFS and image overrides unset,
`linux_boot_soak.py` repeatedly boots the Buildroot test image on X3 and
VCU118, in the loader's default configuration.

### DDR walk

Select `ddr_walk` explicitly. It overwrites test lines and runs before any
other selected application. On X3 start from a freshly programmed image
running Hello World. A CPU reset or a BRAM reload leaves the old DDR data
in place. On VCU118 let flash boot finish first. Use the matching
`--vector` setting on a vector VCU118.

```bash
./fpga/hw_regression.py --board x3 --no-rvy-hybrid ddr_walk ddr_ecc
./fpga/hw_regression.py --board vcu118 --no-rvy-hybrid ddr_walk ddr_ecc
```

Code, stack and data stay in BRAM, and the loader writes no DDR for this
application. It stops unless cell name or protocol identify both masters.
The walk and its `--check-walk` readback need an image built with `--no-rvy`:
they reach the last line of DDR, where a design with a capability tag table
keeps the table and refuses both. `hw_regression.py` needs `--no-rvy-hybrid`
for X3 and unrecorded VCU118 images of that build.
On X3 the program reads every byte of all 16,777,216 initialized lines
before its first DDR store. It then walks a one and a zero through all
512 positions on each of twelve lines spanning the two bank groups,
four banks, column and row transitions, and the region ends. The CPU must
see advancing ECC polls and no memory errors.

Both boards write four lines of distinct byte tags, flush them with
`cbo.flush` and issue four independent loads before using any result.
When profiling is enabled, L2 misses must overlap. VCU118 uses
`FROST_DDR_CAPACITY_LOG2_BYTES=31` and CPU addresses `0x80000000`,
`0xbfffffc0`, `0xc0000000` and `0xffffffc0`. Its flash boot can write DDR,
so it skips the zero sweep and walking bits. The UART summary gives the
capacity, zero-line and pattern counts, 256 tags, cycles and elapsed
microseconds before `<<PASS>>`. A mismatch or trap prints `<<FAIL>>`.

The runner always follows the walk immediately with `ddr_ecc --check-walk`
(the option belongs to `ddr_ecc_status.py`). In the same JTAG session it
reads the first and last 64-byte lines of each half at controller offsets
`0`, `0x1fffffc0`, `0x20000000`, `0x3fffffc0` on X3 or `0`, `0x3fffffc0`,
`0x40000000`, `0x7fffffc0` on VCU118. All bytes must match before the
usual clean ECC verdict. A separate closing ECC check still runs if
selected after additional applications.

## Building

`build/build.py` compiles `hello_world` on X3 or `bootrom` on VCU118 into the
initial BRAM contents with `MEM_CONFIG=bram` even in a DDR shell, then
runs Vivado: `synth`, `opt`, `place`, `post_place_physopt`, `route`,
`post_route_physopt`, `second_route`, and `post_second_route_physopt`, then
the bitstream. Each step saves a checkpoint, so `--start-at` and
`--stop-after` can resume or stop at any step; `--start-at bitstream` writes
a bitstream from an existing `final.dcp`. Resuming keeps the synthesized
design, so RTL changes need a new synthesis. Promoting a stage removes old
checkpoints and reports from `work/` starting at that stage. This also applies
when a stage writes `final.dcp` early.
After a new synthesis, resume at `opt`. Copy a build directory as a whole.
Resumes verify the saved configuration, checkpoint hashes, Tcl scripts and
constraints back to synthesis. Rebuild from synthesis if those inputs change
or the stage records are missing. VCU118 inherits its recorded vector mode,
width, clock, misalignment policy, link stages and cluster floorplan.
Conflicting options stop the build. Neither board inherits the
[vector and floating-point switches](#vector-and-floating-point-switches): set
them as they were at synthesis.
`build.py --help` describes every step, option, and default.

```bash
./fpga/build/build.py x3 --stop-after place    # build through placement
./fpga/build/build.py x3 --start-at post_place_physopt  # resume from post_place.dcp
```

The router prefers a design that passes setup, hold and pulse width. Each
check requires nonnegative worst and total margins and zero failing endpoints.
A passing route or a passing first physical optimization after routing can
skip the remaining stages. If routing or bus skew fails after the router
writes a checkpoint, look in `work_route_*` or `work_second_route_*` for
diagnostics. The build does not promote that checkpoint to `work/`.

Before writing the image, Vivado reopens the final checkpoint and requires
the expected part and top module, all three timing checks, complete routing
and passing bus skew on both boards. X3 also requires the expected clocks,
internal timing coverage and all expected skew constraints. The X3 CPU
datapath has no false-path or multicycle exceptions.

The VCU118 constraints define `cpu_dtm_tck` on both debug BSCAN pins.
Datapath-only limits cover the first synchronizer inputs of the request,
acknowledgment, cancel and cancel-echo paths between TCK and the CPU clock.
On VCU118, failures of the CPU clock, internal coverage and skew coverage
checks produce warnings. The internal coverage warning lists missing results
and every check with a nonzero count.

A resume checks the required input checkpoint and its ancestry before moving
the current image. On X3 it checks the clock, DDR map, fetch capacity, vector
setting, and vector and floating-point switches against the saved netlist
configuration.
For steps after placement, X3 verifies the placement evidence and checkpoint
lineage. Resuming default X3 placement requires a nonnegative worst setup
margin in the optimization timing report.

After preflight, starting a build, including a partial run, moves the previous
image and its companion files to `work/previous-*`. A failed run leaves the
previous image archived. These directories can include a full checkpoint and
remain until you remove them. The programmer's default path is populated only
after fresh reports, any required debug probes, board metadata and a
`.complete.json` file with the product hashes are ready.
Before selecting a target, the programmer checks the image hash and matches
the recorded GTY equalization mode against the VCU118 image profile. If the
completion record lists a netlist configuration and the file sits beside the
image, the programmer verifies its hash and mode as well. A copied image can
carry its completion record independently of its original build directory.

### Near-critical path report

Collect setup paths and clock interactions from a saved checkpoint, then
summarize them by launch and capture clock:

```bash
vivado -mode batch -source fpga/build/near_critical.tcl -tclargs work/design.dcp near_critical
python3 fpga/build/near_critical.py near_critical_paths.csv \
  --clock-interaction near_critical_clock_interaction.rpt
```

The export selects one worst setup path per endpoint under 1.0 ns. The
summary counts the exported rows and shows the signed minimum and counts
strictly below 0, 0.4, 0.7 and 1.0 ns for each ordered clock pair. Blank clock
fields appear as `<unknown>`. The interaction columns show the constraint,
worst margin and endpoint count from Vivado's clock interaction table. A pair
in `Asynchronous Groups` can have interaction endpoints and zero exported
paths. Use path and interaction files from the same checkpoint and settings.

The summarizer also accepts a path CSV with `start_clock`, `end_clock` and
`slack_ns` columns. For a three-column `report_timing -path_type summary
-no_header` file collected for one pair, pass `--summary-pair LAUNCH CAPTURE`
with the two clocks used to collect it.

### X3 placement

A full-rate X3 build places several candidates from the same post-opt
checkpoint and keeps one:

- A guided candidate. A reference placement (`ExtraNetDelay_high`, 0.325 ns
  setup uncertainty, CPU clock root `X1Y9`, and `MEDIUM` cell bloat on the
  integer reservation station and the memory station's source-2 operand
  cells) is measured, critical registers are moved and LUT inputs swapped in
  up to eight rounds, keeping a change only if setup and hold slack do not
  get worse, and a final `Quick` placement locks those choices in. It needs
  post-opt WNS >= 0.
- A grid of four placer directives at six setup uncertainties, plus a few
  fixed variants (`--directives` and `--num-uncertainties` change the grid
  and drop the guided candidate).

Local guidance expands endpoint queries until the complete count is available.
Register and pair trials reject an increase in that count.

A candidate qualifies when every path's slack immediately after placement,
at zero added uncertainty, prints as -0.201 ns or better (Vivado finds no
path below -0.2015 ns), and its congestion level is below 5. Up to three
qualifiers are quick-routed with `RuntimeOptimized`; a probe must finish
fully routed with no errors.
Probes without a router congestion warning rank first, then routed WNS and
TNS. If no candidate qualifies, the build stops.
`work/post_place_selection.json` records every candidate's result, and later
steps refuse to start unless the selection evidence beside `post_place.dcp`
is complete and unchanged.

The board constraints leave the NIC core and MAC unfenced. Even soft pblocks
can change the CPU's placement and congestion, so evaluate any new floorplan
against an unfenced placement of the current netlist.

### Phys-opt and routing

Each phys-opt step normally ends its directive sweep with a retime-only pass
and repeats while setup improves. After the first route on VCU118 `--vector`,
the default is up to three `AggressiveExplore` passes without retiming.
If a sweep repairs the last routing, hold, pulse-width or bus-skew violation,
the next sweep starts from the best legal checkpoint even if setup got worse.
This applies only while setup is failing, repeats are enabled and the sweep
limit permits another sweep.

On full-rate X3, both route steps try four router directives
(`Explore`, `AggressiveExplore`,
`NoTimingRelaxation`, `AlternateCLBRouting`) and keep the best result, and
`--route-directives` selects any supported router directive list; divided-clock
X3 defaults to `RuntimeOptimized`, and VCU118 runs one directive per route step
(`--route-directive` and `--second-route-directive`). `--jobs N` (default 12)
limits concurrent workers, including out-of-context IP synthesis runs.
It does not set the thread count within a worker. Before optimization or routing,
downstream steps release any temporary locks and one-site pblocks from guided
placement and strip any incremental reuse history present in an input
checkpoint.

When the final X3 phys-opt sweep stalls, the build also optimizes the failing
CPU endpoints in groups, with a temporary 30 ps setup margin. Once at most 24
CPU endpoints fail, it also tries clock optimization of single endpoints,
faster LUT input pins along the critical paths, and rerouting shared nets
with the critical sink first. It keeps only changes that improve
whole-design timing and keep routing, hold, pulse-width, and bus-skew timing
legal. Bitstream generation saves `final_bus_skew.rpt` and refuses a bus-skew
violation.
`FROST_PHYSOPT_SWEEP_ORDER` replaces the directive list. The build removes
any retime entries from a custom list and appends one retime-only pass.
This also applies to VCU118 vector builds. On X3, a custom list omits the
final endpoint passes.

| Variable | Default | Effect |
|----------|---------|--------|
| `FROST_PLACE_CONGESTION_VETO_LEVEL` | `5` | Reject full-rate candidates whose congestion estimate reaches this level; no fallback if all fail |
| `FROST_PLACE_QUICK_ROUTE_COUNT` | `3` | Quick-route up to this many qualifying candidates. `0` disables probes (divided-clock default: `0`) and must be given again on resume |
| `FROST_PLACE_CELL_BLOAT` | unset | Use `LOW`, `MEDIUM`, or `HIGH` cell bloat for every grid candidate, or empty for none. Setting this or the next variable selects the grid only and drops the automatic `LOW` variants |
| `FROST_PLACE_CELL_BLOAT_CELLS` | `*u_tomasulo/u_int_rs` | Cell name patterns to bloat |
| `FROST_PHYSOPT_SETUP_UNCERTAINTY` | 0.5 ns after placement, 0 after routing | X3 only. Adds setup uncertainty to paths from the CPU clock to itself during each phys_opt step. |
| `FROST_GTY_RX_EQ` | `LPM` | NIC transceiver receive equalizer (`LPM` or `DFE`, case-sensitive; unset or empty selects `LPM`). Persisted in netlist metadata and enforced on resume, fork, sweep, report promotion, and FPGA image handoff (also selectable via `--gty-rx-eq`). |

Promoted reports and checkpoints always use zero added uncertainty. Only
full-rate reference X3 builds without RVY in the default directory update the
[utilization table](#fpga-resource-utilization) below. The build passes the
just-completed stage to the summary script. When run directly,
`./fpga/build/extract_timing_and_util_summary.py` uses the last completed
stage recorded in `completed_reports.json`. This includes optimization after
routing and the second route even when the result stays at that stage.
In both cases, the configuration, checkpoint and report hashes must match
the record. With verified reports, both commands require ordered utilization
markers in this guide. A failed table refresh makes the build command exit
with an error after writing its build outputs. The standalone script exits
successfully if there are no reports or record. It exits with an error if it
finds reports or a record but cannot verify a reference build.

To route a finished phys_opt sweep while the original build keeps going, fork
it into a new build directory:

```bash
./fpga/build/build.py x3 --start-at route --stop-after route \
  --snapshot-physopt-from fpga/build/x3/work \
  --build-dir fpga/build/x3/work_early_route --jobs 2
```

The destination must not exist yet. The fork keeps its reports and bitstream
in its own directory and leaves the utilization table alone. Continue it with its
`--build-dir` and a `--start-at` step, without `--snapshot-physopt-from`. If
routing closes timing, the fork writes `final.dcp` and a bitstream even with
`--stop-after route`.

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

The table shows an X3 build made with `--no-rvy`.

## ILA captures

`--debug-ila` adds a Vivado ILA on fetch, translation, commit, and trap
signals, and writes a probes file beside the bitstream. Combine it with
`--cpu-clock-div 2` for a faster build.
With this option, image generation requires the fetch debug core in the
final checkpoint.

```bash
./fpga/build/build.py x3 --cpu-clock-div 2 --debug-ila
./fpga/program_bitstream/program_bitstream.py x3
./fpga/debug/capture_fetch_ila.py x3 hook --offset 5e4   # trigger: fetch fault at this page offset
FROST_ILA_ARM_HOOK=fpga/build/x3/work/ila_arm_hook.tcl \
  FROST_ILA_COLLECT_HOOK=fpga/build/x3/work/ila_collect_hook.tcl \
  FROST_CPU_CLK_HZ="${actual_hz:?Set actual_hz from the selected configuration}" ./fpga/hw_regression.py --board x3 linux_boot
./fpga/debug/fetch_ila_report.py fpga/build/x3/work/fetch_ila.csv --before 200 --only if_ fp_
```

Set `actual_hz` to the selected configuration's CPU clock in Hz before running
`hw_regression.py` (or substitute the integer rate directly).

`hook` arms the capture inside the loader's own Hardware Manager session;
opening a separate session would reset the core and lose the armed trigger.
`capture` is the standalone form. The default trigger keeps 3072 of 4096
samples before the fetch fault.

## Troubleshooting

| Symptom | What to check |
|---------|---------------|
| No target found | Power, the cable, `hw_server`, and `--list-targets` |
| Wrong or ambiguous target | Select one with `--target` or `--target-exact` |
| Timing failure | `build/<board>/work/final_timing.rpt`; try other directives. Changing the CPU clock means changing the board's clock generation (`x3_cpu_clock_gty.sv`, or the MMCM that `--cpu-clock-div` 3 and 4 use) and the build and loader clock settings |
| `Synth 8-11241` or `Synth 8-6901` error | A name is undeclared or used before its declaration. Declare it before its first use. Vivado can bind the use to the later declaration or create an implicit net; inside a generate block the separate net can leave the use or the declaration undriven |
| `Synth 8-605` error | The build treats this Vivado warning as an error. Declare each signal before any generated primitive instance that uses it; a later declaration can leave the primitive on an undriven implicit net |
| `Synth 8-324` error | An array or vector index is out of range. The build rejects this because synthesis can replace the read with a don't-care while simulation silently truncates the index. Check index widths; for a two-entry vector indexed by an `int p` loop variable, use `p ^ 1` for the other entry, since `~p` is negative |
| `Synth 8-327` or unexpected subsystem latch | Check that combinational logic assigns the output on every path. The build also checks for `LDCE*` and `LDPE*` cells in the synthesized FROST subsystem. |
| `Synth 8-6859` or `Synth 8-3352` error | Check for multiple drivers of the same net, including overlapping assignments to slices. |
| Step "ended abnormally" | The Vivado step exited non-zero with no `ERROR:` line and no `Exiting Vivado` line in its log, so the process was killed from outside (another session, the out-of-memory killer) or crashed. The message names the last log line; check `dmesg` and free memory, then rerun from that step |
| Application does not run | The CPU clock setting (`FROST_CPU_CLK_HZ`), that the program fits in low BRAM, and that any DDR image was loaded |

The build promotes these diagnostics to errors during top-level synthesis
for every board. This includes block-design logic synthesized with the top.
Out-of-context IP synthesis runs finish before the script sets these rules.
The [strict elaboration
check](../tests/README.md#strict-systemverilog-elaboration) also checks the
X3 and opt-in VCU118 vector configurations, the X3 board top without the vector
unit, and simulation vector lengths 128, 256, and 512.

To add a board, follow the
[board checklist](../boards/README.md#adding-support-for-new-boards). To add an
application, see [sw/CONTRIBUTING.md](../sw/CONTRIBUTING.md#adding-a-new-application).

## License

Copyright 2026 Two Sigma Open Source, LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
