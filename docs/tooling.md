# Development tooling

The `frost` Docker image pins CI's Python, build, lint, simulation,
synthesis-check, and formal tools.

## Getting started

Use an x86-64 Linux host with Git, Docker with BuildKit, and Python 3.12 or
newer available as `python3`. `docker info` checks access to the Docker daemon.
Build the image and simulate the SoC running Hello World.

```bash
git clone --recurse-submodules https://github.com/twosigma/frost.git
cd frost
docker build -t frost .
./scripts/frost.py doctor
./scripts/frost.py cocotb hello_world
```

The first image build compiles GCC, Verilator, Yosys, QEMU, Spike, the
[RVY compiler](#rvy-compiler) and other tools from source and can take a while.
`doctor` checks Docker, the image, submodules, file ownership, and the cache
without modifying the checkout. It reports when a Dockerfile change calls for a
rebuild. The simulation command builds the program and prints
`Frost: Hello, world!` from the simulated UART.

Run this Python-only check of the wrapper from the repository root.

```bash
./scripts/frost.py run python3 -m pytest -q tests/test_frost_script.py::test_run_requires_a_command
```

Rebuild the image whenever its inputs change. FPGA tools run on the host.
The loader builds software payloads there.
The ASIC flow prepares sources in `frost` and runs the physical flow
in the OpenROAD-flow-scripts image pinned by digest. See the
[ASIC guide](../asic/README.md).

## Tool versions

The [Dockerfile](../Dockerfile) pins the image's tools and their download
checksums, [`.pre-commit-config.yaml`](../.pre-commit-config.yaml) pins the
lint hooks, and [`pyproject.toml`](../pyproject.toml) and the
[extension lockfile](../tools/vscode-frost/package-lock.json) pin language
dependencies.

| Category | Tool | Version |
|----------|------|---------|
| **Image** | Ubuntu | 26.04 |
| **Runtime** | Python | 3.14.9 |
| | Node.js / npm | 26.12.1 / 12.2.1 |
| **Compiler** | Native GCC / G++ | 16.2.0 |
| | Clang / clang-tidy / clang-format | 23.1.4 |
| | [RVY compiler](#rvy-compiler) (Clang and LLD) | LLVM 20 fork at `0fe2e9c432335ff4f98ce92d5e92cc083d1becd0` |
| | RISC-V GCC for bare metal, OpenSBI and Linux (Bootlin musl) | 16.2.0 (2026.08-1 bleeding-edge) |
| | pip / setuptools / wheel | 26.2.2 / 84.2.1 / 0.48.0 |
| **Build** | CMake / Meson / Ninja | 4.4.4 / 1.12.1 / 1.13.2 |
| | Buildroot / OpenSBI | 2026.08.1 / 1.9 |
| | Ubuntu Linux kernel | 7.0.0-43.43.1 (`7.0.0-43-generic`, resolute) |
| | Debian Linux kernel | 7.3.4-1~bpo13+1 (`7.3.4+deb13-riscv64`, trixie-backports) |
| **Testbench** | Cocotb / pytest / pytest-cov | 2.1.0 / 9.1.1 / 7.1.0 |
| **Simulator** | Verilator / QEMU | 5.054 / 11.1.2 |
| | Spike | `02b1dc182164bb73b19b050676dd89f0834f8b2e` |
| | Sail RISC-V model / QuickCheckVEngine | 0.17.1-frost-rvy / `5e15965a819ca1be9f14d2e8e319e98fd89a557f` |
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

The C/C++ format hook uses the image's clang-format binary.

Cocotb models built through `tests/Makefile` and the
[native runner](../hw/sim/native/README.md) (`hw/sim/native/Makefile`) default
to that `clang++`. In CI, `test-native` pins `FROST_NATIVE_CXX=g++` (and the
standalone Ethernet harnesses under `tests/net10g/` keep their own `g++`
Makefile), so a full CI run still builds the design with both compilers.
`FROST_SIM_CXX=g++` builds the `tests/Makefile` cocotb models with GCC, and
`FROST_NATIVE_CXX=g++` is the portable rollback to GCC for the native runner
across `scripts/frost.py` and CI (for direct `make -C hw/sim/native`,
command-line `CXX=g++` overrides an inherited `FROST_NATIVE_CXX`, while
environment `CXX=g++` has lower precedence and is not forwarded by
`scripts/frost.py`; see [environment](../tests/README.md#environment-and-output)).

Boolector links Lingeling rel-1.0.0 and btor2tools 1.0.4 at the commits
pinned in the Dockerfile. QuickCheckVEngine builds with GHC 9.10.3 and
cabal-install 3.18.2.0. The riscv-vector-tests generator builds in a separate
stage. The runtime image includes the generator, its merger and `pspike`.
The VS Code extension requires VS Code 1.106 or later.

## Workflows

```bash
./scripts/frost.py pytest
./scripts/frost.py pytest -m cocotb_unit -v
./scripts/frost.py formal --target trap_unit
./scripts/frost.py synthesis --target generic
./scripts/frost.py lint
./scripts/frost.py run python3 sw/apps/build_all_apps.py
./scripts/frost.py shell
```

The wrapper runs the container as your user, so the files it creates stay
yours. The container entrypoint normally initializes missing submodules.
If you cloned without `--recurse-submodules`, run
`git submodule update --init --recursive` from the repository root before
running `check`, which skips automatic initialization. The
[native demo image](../hw/sim/native/README.md#standalone-demo-image) needs the
CoreMark submodule. `doctor` reports submodule status. The wrapper
caches tool downloads under
`$XDG_CACHE_HOME/frost/container` (by default `~/.cache/frost/container`).
The `cocotb` and `pytest` shortcuts run `make clean` in `tests/` before a test.
Standalone `cocotb --list-tests` and `cocotb --help` keep build output and skip
submodule initialization. The `pytest` shortcut selects cocotb targets from
`tests/test_run_cocotb.py`. Use `run python3 -m pytest` with a `path::test_name`
node ID for a plain Python test.

The wrapper mounts the checkout at `/workspace`. For a clone inside the
container, run the same `python3 -m pytest` command from the clone's root.
Node IDs work with checkout names such as `frost-dev`. `--collect-only`
lists items without running item setup.

Variables starting with `COCOTB_` or `FROST_`, plus `WAVES`,
`DDR_MODEL_LATENCY`, and a few other build and proxy variables, pass through
to the container. An empty `FROST_RVY_LLVM` is forwarded and overrides the
image's setting, disabling the RVY compiler for that command. To select a
custom [RVY compiler](#rvy-compiler) inside the container, set its path at
or under `/workspace`. For any other host path, the wrapper prints a note and
keeps the image's `/opt/rvy-llvm`.
`FROST_CI_PROFILE` selects a registered architectural build
profile from `tests/ci_config.py` (defaulting unset/blank to the active Tier-0
profile; see
[multi-configuration tiered CI](../tests/README.md#multi-configuration-tiered-ci)).
Weekly full sweeps for enabled secondary and purecap profiles run in the
standalone `.github/workflows/multi-config-sweep.yml` workflow triggered by
`.github/workflows/multi-config-weekly.yml`.

`./scripts/frost.py check` runs lint and then one pytest command with CI's
test directories and marker filter. The Python step can take more than an
hour. See [fast checks](../tests/README.md#fast-checks) for CI's four-worker
command. `check` continues after an ordinary lint failure unless you add
`--fail-fast`. A Docker launch failure or an interrupt stops
the checks. The lint hooks may edit files. Run `./scripts/frost.py --help` to
list workflows and `./scripts/frost.py check --help` for check options.

The fast Python suite, dedicated frontend CI job, and manual
`slang-frontend` hook share the [strict elaboration matrix](../tests/README.md#strict-systemverilog-elaboration).
It checks default tops, the X3 and opt-in VCU118 vector configurations,
simulation vector lengths 128, 256, and 512, and formal source views.
Declarations must precede every use, including references in vector-only
branches.
The [frontend equivalence guide](../tests/README.md#automatic-frontend-equivalence)
describes source selection, memory-port pairing, and proof resource limits.

Give every register with a two-state type an explicit initializer, including
`bit`, `int`, and enums with a two-state base. Slang applies the language's
zero default, while native Yosys can leave the register uninitialized. The
frontend equivalence check compares those initial values.

Collect a parameterized primitive's outputs on a packed wire before
assigning an unpacked array element or slice. Native Yosys can lose the
connection when a black box drives a bit or element of an unpacked
`logic` or `reg` array directly. The fast test
`test_rtl_has_no_primitive_array_outputs` in `tests/test_run_yosys.py`
scans `hw/rtl` and `boards` for direct selects of explicitly declared
arrays. It recognizes input pins from black-box declarations and treats
an undeclared external pin as a possible output. It skips unpacked nets
and branches excluded by `YOSYS`.

Native Yosys also drops the array dimension of a variable declared with a
packed struct type, so an array of records holds plain vectors.
Fill a local struct and return it as a whole because native Yosys rejects
member selects on the implicit return value of a function.
An out-of-range bit-select on a four-state vector reads
`X`, and native Yosys and slang can elaborate different logic around it. Give
every encoded index a defined value, as the vector memory unit does by padding
its six slot flags to eight entries.
Top-level synthesis also rejects implicit nets (`Synth 8-11241`) and
names used before their declarations (`Synth 8-6901`). These message
guards are set after vendor IP synthesis runs finish.

## Shared RISC-V toolchain

The toolchain is Bootlin's 2026.08-1 bleeding-edge musl bundle, with
GCC 16.2.0, binutils 2.46.1 and GDB 17.1.

One compiler, Bootlin's `riscv64-linux-` musl toolchain, builds bare-metal
applications, OpenSBI, and Linux userspace. Its debugger is
`riscv64-linux-gdb`. The image includes it. For native FPGA work, put the
checksummed Bootlin archive pinned in the Dockerfile on your PATH, or use the
copy a Buildroot build leaves behind:

```bash
export PATH="$PWD/linux/build-mmu/host/bin:$PATH"
riscv64-linux-gcc --version
riscv64-linux-gdb --version
```

The bare-metal Python build and load helpers look on PATH first, then in
`linux/build-mmu/host/bin`. Use `RISCV_PREFIX` for bare-metal Make builds.
`FROST_LINUX_CROSS_COMPILE` selects the prefix for standalone OpenSBI and
the test initramfs module builds and the Linux regression programs. The standalone
helpers also accept `--cross`. Buildroot's defconfig pins the external
toolchain for its userspace. `linux_boot` prefers that toolchain for firmware
and modules. For the boot shim, `linux_boot` tries `RISCV_PREFIX`,
`riscv64-linux-` on PATH, then Buildroot's toolchain. The Linux image packer
uses the prebuilt Debian kernel by default. The VS Code extension's
`frost.gdbPath` setting names the debugger explicitly.

Bare-metal programs link statically, without PIE, against FROST's own startup
code, linker scripts, and runtime. CoreMark-PRO takes its math routines from
musl's `libc.a` but brings its own minimal runtime; it does not use Linux
startup code or system calls.
The official `coremark_pro` cjpeg image puts the program and full Rose256 data
in DDR. Its boot stub and stack use on-chip memory. See the
[DDR linker script](../sw/common/link_ddr.ld).

## RVY compiler

The `frost` Docker image builds the
[CHERI Alliance LLVM fork maintained by Capabilities Limited](https://github.com/Capabilities-Limited/cheri-alliance-llvm-project)
from commit `0fe2e9c43233` of `rvy-0910-upstream`. The installation at
`/opt/rvy-llvm` contains Clang, LLD, LLVM binary tools and compiler-rt builtins
for `l64pc128` and `l64pc128d`. The image sets `FROST_RVY_LLVM` to that
directory. The release Clang is the `clang` on `PATH`.

Simulations use the hybrid RVY core by default. It starts in integer pointer
mode, so Hello World runs with its usual integer ABI. Set `FROST_PURECAP=1`
to compile the program with capability pointers. Its startup code switches
to capability pointer mode on the same core.

```bash
FROST_PURECAP=1 ./scripts/frost.py cocotb hello_world
```

`FROST_PURECAP=1` requires RVY and the default `MEM_CONFIG=bram` configuration,
which runs the program from on-chip memory. The compiler generates scalar
code for capability pointers.

To run the integer program on a core without RVY, set `FROST_RVY=0`.

```bash
FROST_RVY=0 ./scripts/frost.py cocotb hello_world
```

`frost.py` passes both settings through to the simulator. See
[simulation settings](../tests/README.md#environment-and-output) for how
they interact with Verilator arguments. The
[RVY directed programs](../sw/apps/rvy_directed) select their program ABI by
profile. Use the hardware configuration for the selected profile.

### Building it outside the image

Install the compiler on the host for native builds of capability programs,
including those built by the FPGA tools. With Git, CMake, Ninja, Python 3 and
a C++ compiler, fetch the source into the ignored `downloads/` directory.

```bash
git init -q downloads/rvy-llvm/src
git -C downloads/rvy-llvm/src fetch --depth 1 \
  https://github.com/Capabilities-Limited/cheri-alliance-llvm-project.git \
  0fe2e9c432335ff4f98ce92d5e92cc083d1becd0
git -C downloads/rvy-llvm/src checkout -q FETCH_HEAD
```

Build Clang, LLD, the binary tools and compiler-rt's builtins, then export the
install directory.

```bash
cd downloads/rvy-llvm
cmake -G Ninja -S src/llvm -B build \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PWD/install" \
  -DLLVM_ENABLE_PROJECTS="clang;lld" -DLLVM_TARGETS_TO_BUILD=RISCV \
  -DLLVM_DEFAULT_TARGET_TRIPLE=riscv64-unknown-elf \
  -DLLVM_INCLUDE_TESTS=OFF -DLLVM_PARALLEL_LINK_JOBS=2 \
  -DLLVM_DISTRIBUTION_COMPONENTS="clang;clang-resource-headers;lld;llvm-ar;llvm-nm;llvm-objcopy;llvm-objdump;llvm-ranlib;llvm-size;llvm-strip"
cmake --build build --target install-distribution

tools=$PWD/install/bin
for abi in rv64ymac:l64pc128 rv64ymafdc:l64pc128d; do
  flags="-march=${abi%:*}_zicsr_zifencei_zylg -mabi=${abi#*:} -mno-relax -ffreestanding -fno-stack-protector -O2"
  cmake -G Ninja -S src/compiler-rt/lib/builtins -B "build-${abi%:*}" \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_SYSTEM_NAME=Generic \
    -DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY -DLLVM_RUNTIMES_BUILD=ON \
    -DCMAKE_INSTALL_PREFIX="$PWD/install/lib/rvy-builtins/${abi%:*}-${abi#*:}" \
    -DCMAKE_C_COMPILER="$tools/clang" -DCMAKE_ASM_COMPILER="$tools/clang" \
    -DCMAKE_AR="$tools/llvm-ar" -DCMAKE_RANLIB="$tools/llvm-ranlib" -DCMAKE_NM="$tools/llvm-nm" \
    -DCMAKE_C_COMPILER_TARGET=riscv64-unknown-elf -DCMAKE_ASM_COMPILER_TARGET=riscv64-unknown-elf \
    -DCMAKE_C_FLAGS="$flags" -DCMAKE_ASM_FLAGS="$flags" \
    -DCOMPILER_RT_DEFAULT_TARGET_ONLY=ON -DCOMPILER_RT_BAREMETAL_BUILD=ON \
    -DCOMPILER_RT_OS_DIR=baremetal -DLLVM_ENABLE_PER_TARGET_RUNTIME_DIR=OFF \
    -DCOMPILER_RT_BUILTINS_ENABLE_PIC=OFF -DCOMPILER_RT_BUILD_CRT=OFF \
    -DCOMPILER_RT_INCLUDE_TESTS=OFF
  cmake --build "build-${abi%:*}" --target install
done
export FROST_RVY_LLVM=$PWD/install
cd ../..
```

## Maintaining the image

Keep the pins in the Dockerfile, the CI workflow, the lint configuration, and
the language lockfiles consistent. Some constraints that are easy to break:

- cocotb needs a Python built as a shared library. The image builds one in
  `/usr/local/bin/python3` for repository commands and keeps the
  distribution's Python for system tools.
- Buildroot needs GNU `install`, and Clang builds, including the
  `tests/Makefile` cocotb models and `hw/sim/native` builds, use the GCC
  installed in `/opt/gcc`.
- Yosys and SymbiYosys versions must stay compatible. The reorder-buffer proof
  uses Boolector's `btormc`. Boolector needs the Dockerfile's CMake policy
  setting, and Lingeling uses C17.
- Docker and Buildroot must use the same checksummed Bootlin archive. After a
  compiler change, rebuild Buildroot in a fresh output directory.
- `opensbi_smoke` and a normal `linux_boot` build check OpenSBI's
  configuration, source, build options and toolchain on every `make`. A
  changed input or missing build stamp causes a build in an empty firmware
  output directory. With `FROST_LINUX_PREBUILT=1`, `linux_boot` checks for
  staged images and derives `sw64.mem` without invoking the firmware builder.
  `opensbi_smoke`'s `clean` keeps matching firmware. `distclean` removes it.
- Each distribution's kernel and headers must match the driver modules' ABI.
  [Ubuntu setup](ubuntu_nfsroot.md), [Debian setup](debian_nfsroot.md)
- OpenOCD is Ubuntu's package, and `OPENOCD_VERSION` is the upstream release
  it must report. The image build fails when a base-image change or an
  archive update brings another release. Update the ARG and the
  [version table](#tool-versions), then run `debug_openocd_test`.
- riscv-vector-tests builds in its own stage with the Go release in
  `GO_VERSION`, whose archive checksum is `GO_SHA256`; `go.sum` in the suite
  pins its Go modules, and `RISCV_VECTOR_TESTS_COMMIT` pins the suite and,
  through its submodule entry, the riscv-test-env it uses. `pspike` is built in
  the final image against its Spike, so a Spike update rebuilds it. The suite's
  Go code needs a C compiler for its TestFloat cases, which the build stage
  installs. After an update, run
  `./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --pattern '^vadd\.vv$'`.
- The [RVY compiler](#rvy-compiler) builds in its own stage, `rvy_llvm`, from
  the commit in `RVY_LLVM_VERSION`. The install contains the tools named in
  `LLVM_DISTRIBUTION_COMPONENTS`. The stage verifies the pinned Clang revision
  and the tool entry points. After an update, run
  `./scripts/frost.py run python3 -m pytest -q tests/test_fpga_rvy_build.py`
  (which compiles the 25 purecap programs) and run the RVY directed programs.
- QuickCheckVEngine builds in its own stage with Ubuntu's GHC, which must
  report `GHC_VERSION`; `QCVENGINE_HACKAGE_INDEX_STATE` fixes its Haskell
  dependencies. The `sail_riscv` stage builds one simulator from the pinned
  RISC-V and CHERI Alliance source archives with Sail 0.20.3.
  [The build script](../scripts/prepare_sail.py) integrates RV64Y register
  operations with upstream RVFI-DII and vector support. The fast tests validate the
  [Sail configuration](../verif/testrig/sail_frost.json) and its overlays.
  A [TestRIG](../verif/testrig/README.md) run checks the combined behavior.

To validate an update, run `doctor` and `check`, unit and program simulations
in both memory tiers, formal and synthesis checks, regenerate the Spike
reference results, run the extension's tests, and rebuild the Linux images
from scratch. CI boots the Linux image under QEMU with QEMU's own OpenSBI
and with FROST's at 256 MiB, then with FROST's at 3 GiB. Every boot must print
`FROST_NET10G_MODULE_PASS`, `FROST_MEMERR_MODULE_PASS`, and
`FROST_USERSPACE_STRESS_PASS` and reach a login prompt. The 3 GiB boot must
allocate kernel node data above 4 GiB. To check how a
compiler update affects benchmarks, use the
[Spike instruction-count harness](../sw/apps/coremark/iss/README.md) and
matched benchmark runs. QEMU and simulation do not replace the
[hardware regression](../fpga/README.md#hardware-regression).
