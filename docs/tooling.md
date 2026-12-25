# Development tooling

The `frost` Docker image pins CI's build, lint, simulation, synthesis-check, and
formal tools. Build it and check your setup from the repository root.

```bash
docker build -t frost .
./scripts/frost.py doctor      # read-only check of Docker, the image, submodules, file ownership, and the cache
./scripts/frost.py check       # CI's lint and fast Python test jobs (including strict RTL elaboration)
```

Rebuild the image whenever its inputs change. FPGA builds and board tools
run natively on the host, where the loader also builds software payloads.
The ASIC flow prepares sources in `frost` and runs the physical flow
in the OpenROAD-flow-scripts image pinned by digest. See the
[ASIC guide](../asic/README.md).

## Tool versions

The [Dockerfile](../Dockerfile) pins the image's tools and their download
checksums, [`.pre-commit-config.yaml`](../.pre-commit-config.yaml) pins the
lint hooks, and [`pyproject.toml`](../pyproject.toml) and the
[extension lockfile](../tools/vscode-frost/package-lock.json) pin language
dependencies. The [README](../README.md#toolchain) summarizes the versions.

The image uses Python 3.14.9, pip 26.2.2 and setuptools 84.2.1. Its build
helpers are CMake 4.4.4, Meson 1.12.1 and Ninja 1.13.2. Python checks use
pre-commit 4.7.0, Ruff 0.17.2 and mypy 2.4.0. Cocotb 2.1.0 supports Python
through 3.14.

The image supplies clang, clang-format and clang-tidy 23.1.4, plus
Verible 0.0-4296-g0f262651. The C/C++ format hook uses the image's
clang-format binary.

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

Formal checks use Z3 5.3.2 and Boolector 3.2.4. Boolector links Lingeling
rel-1.0.0 and btor2tools 1.0.4 at the commits pinned in the Dockerfile.

The Linux boot emulator is QEMU 11.1.2.

The extension build uses Node.js 26.12.1 and npm 12.2.1. TestRIG uses the
Sail RISC-V 0.16 reference model. QuickCheckVEngine builds with GHC 9.10.3
and cabal-install 3.18.2.0 on Ubuntu 26.04. The riscv-vector-tests generator
(`tests/test_riscv_vector_tests.py`) builds with Go 1.24.4 in its own stage;
the image keeps the generator, its merger and `pspike`, not the Go toolchain.

Vivado runs on the host and is validated with 2025.2. Native Python scripts
need Python 3.12 or later. The VS Code extension needs VS Code 1.106 or
later; the image supplies its build tools.

## Workflows

```bash
./scripts/frost.py cocotb hello_world
./scripts/frost.py pytest -m cocotb_unit -v
./scripts/frost.py formal --target trap_unit
./scripts/frost.py synthesis --target generic
./scripts/frost.py lint
./scripts/frost.py run python3 sw/apps/build_all_apps.py
./scripts/frost.py shell
```

The wrapper runs the container as your user, so the files it creates stay
yours. The container entrypoint normally initializes missing submodules.
Initialize the submodules used by lint before running `check`, which skips
automatic initialization. `doctor` reports submodule status. The wrapper
caches tool downloads under
`$XDG_CACHE_HOME/frost/container` (by default `~/.cache/frost/container`).
`cocotb` and `pytest` run `make clean` in `tests/` first; `pytest` runs the
targets registered in `tests/test_run_cocotb.py`.

Variables starting with `COCOTB_` or `FROST_`, plus `WAVES`,
`DDR_MODEL_LATENCY`, and a few other build and proxy variables, pass through
to the container. `FROST_CI_PROFILE` selects a registered architectural build
profile from `tests/ci_config.py` (defaulting unset/blank to the active Tier-0
profile; see
[multi-configuration tiered CI](../tests/README.md#multi-configuration-tiered-ci)).
Weekly full sweeps for enabled secondary and purecap profiles run in the
standalone `.github/workflows/multi-config-sweep.yml` workflow triggered by
`.github/workflows/multi-config-weekly.yml`. `check` keeps going after a
failed phase unless you add `--fail-fast`, and its lint hooks may modify
files. Run `./scripts/frost.py --help` for every option.

The fast Python suite, dedicated frontend CI job, and manual
`slang-frontend` hook share the [strict elaboration matrix](../tests/README.md#strict-systemverilog-elaboration).
It checks default tops, the X3 and opt-in VCU118 vector configurations,
simulation vector lengths 128, 256, and 512, and formal source views.
Declarations must precede every use, including references in vector-only
branches.
The [frontend equivalence workflow](../tests/README.md#automatic-frontend-equivalence)
also checks the functions and state transitions produced by the native and
slang readers on the synthesis module variants. Its scheduled pass checks
the complete inventory; ordinary changes select touched modules, their
descendants and integration ancestors. Measured times and memory peaks pack
the selection into up to 128 shards (more when many variants are unmeasured, up to the 256-job matrix limit), with one to four isolated workers each.
All main, manual and pull-request runs share one execution queue with six
runner slots; weekly complete passes have their own queue with two slots.
Both gates cover image setup, preparation, proofs, cleanup and baseline
recording, so frontend work holds at most eight runners across overlapping runs.
The image's retention covers the 35-day workflow limit, including runner waits;
cleanup deletes only that run's image after its consumers finish, before the
passing-commit marker is saved.
Memory port pairing folds only invariant
bits of bank-stride products and address sums; it does not infer array bounds
or general address relations. For example, stride 5 with a three-bit inner
index leaves no constant bits for banks 2 and 3 in a five-bit address.
If shared names and invariant bits cannot uniquely match ports, their order
is retained. Non-power-of-two strides therefore need not pair.
A retry that needs whole-memory mapping
first checks a 262,144 state/mux-bit budget per reader, summed across the remaining arrays;
oversized retries name every reader over budget, the memory that crosses its
limit and that memory's mapping reason, and retain their original
counterexample. The [comparison guide](../tests/README.md#automatic-frontend-equivalence)
defines the estimate and its scope.

A register of a two-state type (`bit`, `int`, or an enum based on them) states
its initial value: IEEE 1800 starts it at zero, which slang and Verilator
apply and native Yosys, sv2v and Vivado do not.
Connect a parameterized primitive's output to a packed vector,
not to an element of an unpacked array: native Yosys drops that connection
and reads the array as undefined. Native Yosys also drops the array dimension
of a variable declared with a packed struct type, so an array of records
holds plain vectors. An out-of-range bit-select on a four-state vector reads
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
Debian module builds and the Linux regression programs. The standalone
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
- The Debian kernel and its headers must match the driver modules' ABI.
- OpenOCD is Ubuntu's package, and `OPENOCD_VERSION` is the upstream release
  it must report. The image build fails when a base-image change or an
  archive update brings another release; update the ARG and the README row,
  then run `debug_openocd_test`.
- riscv-vector-tests builds in its own stage with the Go release in
  `GO_VERSION`, whose archive checksum is `GO_SHA256`; `go.sum` in the suite
  pins its Go modules, and `RISCV_VECTOR_TESTS_COMMIT` pins the suite and,
  through its submodule entry, the riscv-test-env it uses. `pspike` is built in
  the final image against its Spike, so a Spike update rebuilds it. The suite's
  Go code needs a C compiler for its TestFloat cases, which the build stage
  installs. After an update, run
  `./scripts/frost.py run python3 tests/test_riscv_vector_tests.py --pattern '^vadd\.vv$'`.
- QuickCheckVEngine builds in its own stage with Ubuntu's GHC, which must
  report `GHC_VERSION`; `QCVENGINE_HACKAGE_INDEX_STATE` fixes its Haskell
  dependencies. A Sail release can change the configuration schema or its
  defaults: the fast tests validate
  [`sail_frost.json`](../verif/testrig/sail_frost.json), and a
  [TestRIG](../verif/testrig/README.md) run checks the rest.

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
