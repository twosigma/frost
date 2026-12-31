# FROST Software

Bare-metal software for FROST's RV64 core: a small freestanding C runtime in
`lib/`, the shared build rules, linker scripts, and startup code in `common/`,
and the applications in `apps/`. The applications range from Hello World,
CoreMark®, and CoreMark-PRO to directed tests, many of them minimal
reproducers of specific hardware bugs. See [Linux](../linux/README.md) for
operating-system images and [CONTRIBUTING.md](CONTRIBUTING.md) to add an
application or library.

## Building

Simulation and the FPGA loader build applications on demand. The FPGA build
also compiles its initial BRAM program. To build by hand, run the
[pinned toolchain](../docs/tooling.md#shared-risc-v-toolchain) through
`scripts/frost.py`:

```bash
./scripts/frost.py run python3 sw/apps/compile_app.py hello_world                   # one app, low BRAM
./scripts/frost.py run python3 sw/apps/compile_app.py hello_world --mem-config ddr  # one app, cached DDR
./scripts/frost.py run python3 sw/apps/build_all_apps.py                            # every ordinary app
./scripts/frost.py run python3 sw/apps/build_all_apps.py --list                     # what it builds and skips
```

`compile_app.py` always cleans first and builds the simulation variant
(CoreMark, for example, runs one iteration). The simulation defaults to RVY
with Zyhybrid and starts in Integer Pointer Mode. Ordinary programs keep the
integer ABI. Use `--purecap` for a compatible bare-metal BRAM program such as
`rv64_amo_test`. Its startup switches to Capability Pointer Mode. `cap_test`
always uses the purecap ABI. To build for a simulation without RVY, run
`FROST_RVY=0 ./scripts/frost.py run python3 sw/apps/compile_app.py hello_world`.

`build_all_apps.py` cleans and
builds every app directory with a Makefile except the parameterized
compliance and torture suites, which have their own
[test runners](../tests/README.md), and `linux_boot`, whose first build
downloads a toolchain and kernel (`--include-linux-boot` adds it).
`clean_all_apps.py` runs `make clean` in every app.

To invoke Make directly in the image, use
`./scripts/frost.py run make -C sw/apps/hello_world`. For native builds, first
run `git submodule update --init --recursive`. With the toolchain on your PATH,
`make -C sw/apps/<app>` works natively.
Incremental builds track the compiler command, flags, memory tier, linker
script, CoreMark-PRO workload and the non-system headers that the dependency
scan finds with `CFLAGS`. Clean before rebuilding after a system header
changes or after a change to a header included only through `APP_TUNE_FLAGS`.

### Build options

| Variable | Default | Purpose |
|----------|---------|---------|
| `RISCV_PREFIX` | `riscv64-linux-` | Toolchain prefix |
| `MEM_CONFIG` | `bram` for most applications | Select `bram` or `ddr` for program placement |
| `OPT_LEVEL` | `-O3` | Optimization level |
| `UNROLL_LOOPS` | `-funroll-loops` | Set empty to disable loop unrolling |
| `MABI` | `lp64d` | ABI |
| `FPGA_CPU_CLK_FREQ` | `sw/common/common.mk` default | CPU clock in Hz; the FPGA loader sets it from the board, or from `FROST_CPU_CLK_HZ` for a [divided-clock build](../fpga/README.md#divided-clock-builds) |
| `FROST_DEBUG` | `0` | `1` builds with `-Og -g3` for source debugging |
| `FROST_DEBUG_FRAME_POINTER` | `1` | Keep frame pointers in debug C builds |
| `APP_TUNE_FLAGS` | empty | Compiler flags placed after the defaults, so they override them |
| `EXTRA_CFLAGS` / `EXTRA_LDFLAGS` | empty | Additional compile and link flags |
| `EXTRA_ASM_SRC` | empty | Assembly sources linked with the C startup code |
| `LINKER_SCRIPT` | set by `MEM_CONFIG` | Replaces the common linker script |
| `GENERATE_IMEM_INIT` | `0` | `1` also writes the split instruction-BRAM init files for Vivado |

Build the official `coremark_pro` cjpeg image with this command.

```bash
make -C sw/apps/coremark_pro WORKLOAD=cjpeg-rose7-preset COREMARK_PRO_OFFICIAL=1
```

The official cjpeg image defaults to DDR. Setting `MEM_CONFIG=bram` fails
before compilation because the Rose256 preset exceeds the on-chip ROM budget.
The small simulation build uses `COREMARK_PRO_OFFICIAL=0` and defaults to BRAM.

`-march` is `rv64` followed by `FROST_MARCH_EXTENSIONS`, which defaults to
`imafdc_zicsr_zicntr_zihpm_zifencei_zicbop_zicboz_zfa_zfh_zimop_zcb_zba_zbb_zbc_zbs_zicond_zbkb_zbkc_zihintpause_zawrs`. An app
sets it, or `APP_TUNE_FLAGS`, before including `common.mk`. The `FROST_DEBUG=1`
flags come after the tuning flags, so debug builds stay debuggable. Backends
that build their own flags take the names from `common/arch.mk`:
`FROST_XLEN_PREFIX` (`rv64`), `FROST_INT_ABI` (`lp64`), `FROST_FP_ABI`
(`lp64d`), and `FROST_LD_EMULATION` (`elf64lriscv`).

### Vector configuration

The vector crypto interrupt application compares AES, CLMUL and SHA results
against independent expected values while sweeping the interrupt boundary.

The [FPGA guide](../fpga/README.md#vector-unit) lists the vector configurations.
See [advertised ISA](../linux/README.md#advertised-isa) for the extensions
and vector lengths in the device tree. Bare-metal vector code enables
`mstatus.VS` before using the vector registers or CSRs. Keep Zvksed and
Zvksh out of target compiler flags. The Spike reference tests can exercise
SM4 and SM3 instructions that raise illegal-instruction exceptions on FROST.

The FPGA loader builds matrix tests for the selected
[matrix switches](../fpga/README.md#vector-and-floating-point-switches).
`vec_tile_lsu_test` needs tile transfers. `vec_matrix_test` needs integer
or BF16 matrix products.

The `vec_smoke` and `vec_state_test` programs use `VEC_ADVERTISE` for the
expected `misa.V` bit; the simulation runner supplies it from `VECTOR` and
`VECTOR_ADVERTISE`. Direct builds default to advertised V for `vec_smoke`
and for `vec_state_test` with nonzero `VEC_VLEN`; use
`EXTRA_CFLAGS=-DVEC_ADVERTISE=0` for an unadvertised unit.

Cocotb supplies `VEC_VLEN` to `vec_smoke`, `vec_vsetvl_test` and
`vec_device_shield_test` as an independent width expectation. The FPGA loader
supplies the selected width to the programs in
[`VEC_VLEN_APPS`](../fpga/load_software/load_software.py), including
`vec_vsetvl_test`, `vec_matrix_test` and `vec_tile_lsu_test`. Without the macro,
a direct FROST build of `vec_smoke` checks the exact Makefile `VLEN` (default 128),
while Spike reference portability builds (`-DVT_SPIKE`) check `vlenb >= VLEN/8`
and adapt to the runtime `vlenb`. Use `make VLEN=256` or `make VLEN=512` for
wider FROST units. In direct builds without the macro, `vec_vsetvl_test` and
`vec_device_shield_test` use the runtime `vlenb`.

The [vector profile checks](../tests/README.md#vector-profile-checks) build
`vec_crypto_irq_test` with `ARCH_VLEN` set to 128 or 256. The firmware also
accepts `ARCH_VLEN=512` and records all 64 bytes of each result register.
The cocotb bench checks the BRAM length and crypto signature as well as the
UART result.

### Packed 4-bit kernels

`vec_dot4_q4_bench` uses two kernels at both widths to multiply a packed 4-bit matrix by
8-bit activations at VLEN 256 or 512. Both read the layout described in
[`q4_kernels.h`](apps/vec_dot4_q4_bench/q4_kernels.h) and return the same FP32
words and FP flags. `dot4_32` finishes the dots of 32 columns before their FP
work. `dot4_split` does that FP work between the dots of the next 32 columns.
Both use the same 32-row tiles at either VLEN. Build with `VLEN=512`
to use two e32 registers per tile and one e16 register for scales.
`FROST_DOT_FP_PAIR=1` lets an independent FP instruction join a dot.

At VLEN 512, a third kernel calls `mv4_512` once per 32-row weight tile.
It packs the shared activation words before their scales. Align the
input to eight bytes for the 64-bit loads in the bias calculation.

The default selection times every available kernel on a small matrix at
startup and uses the fastest one. Select the timed kernels with
`FROST_Q4_KERNEL` when building.

| `FROST_Q4_KERNEL` | Kernel timed |
|-------------------|--------------|
| `auto` (default) | The fastest kernel in the startup comparison |
| `dot4_32` or `dot4_split` | The named kernel at either width |
| `mv4_512` | The VLEN 512 panel kernel |
| `both` | All kernels for the selected width, including a selection check |

Every setting first compares the kernels for the selected width with a scalar
reference. Both memory configurations place the matrices in cached DDR. To
compare the kernels with FP port sharing, run the following commands.

```bash
FROST_DOT_FP_PAIR=1 FROST_Q4_KERNEL=both ./scripts/frost.py cocotb vec_dot4_q4_bench_v256
FROST_DOT_FP_PAIR=1 FROST_Q4_KERNEL=both ./scripts/frost.py cocotb vec_dot4_q4_bench_v512
```

Each BENCH line measures two calls after one warm-up call. Compare the
same kernel, shape and VLEN when changing execution options.

### Useful MACs per cycle

`vec_dot_macs` multiplies 32 weight rows of 288 or 768 columns by one or
four Q8_0 input rows. Each group of 32 samples has its own FP16 scale.
The commands below run the same BRAM program through cocotb with
Verilator. Run them from the repository root.

```bash
./scripts/frost.py cocotb vec_dot_macs_v256
./scripts/frost.py cocotb vec_dot_macs_v512
DDR_MODEL_LATENCY=160 ./scripts/frost.py cocotb vec_dot_macs_v512
```

One useful MAC is one required weight times one activation. Divide
`32 × K × inputs` by all elapsed cycles around the call, including loads,
Q4 unpacking, reductions, conversion, scaling and the final store drain.
The numerator excludes all that extra work. Packing, warming, checks and
UART output are outside the interval. The generator computes expected
FP32 words from the signed samples before packing them. It uses scales in
eighths so the sums are exact. The Q8_0 data include adjacent pairs of
−128 × −128. Each call checks every result word, 16 guard words on each
side and the product counts. A packed beat covers 32 products with four
multiply lanes or 64 with eight lanes at VLEN 512. The program infers
the lane count once from a full group and requires consistent counts
on all subsequent calls. Direct Q8_0 widens 32 byte products per
instruction and can use all eight lanes. Direct Q4_0 and both repacked
kernels widen only 16 products, so four lanes suffice for one beat.

Simulated useful MACs per cycle for **768 columns, cold weights** with
warm activations. These measurements use the native Verilator runner
(`frost-native`), BRAM code, cached DDR data, the default 80-cycle DDR
latency without jitter, reordering or stress, four integer multiply lanes
and two FP lanes.

| Kernel | Inputs | Q4_0 at 256 | Q4_0 at 512 | Q8_0 at 256 | Q8_0 at 512 |
|---|---:|---:|---:|---:|---:|
| ggml row dot | 1 | 0.231 | 0.231 | 0.275 | 0.275 |
| ggml 16×1 | 1 | 1.051 | 1.052† | 0.550 | 0.568† |
| Packed dot MV | 1 | 4.851 | 5.248 | 3.019 | 2.917 |
| Packed dot MM | 4 | 7.316 | 8.354 | 7.877 | 8.564 |

† The row dots and repacked 16×1 functions use the RVV paths from
ggml in llama.cpp revision
`08c00f2becc85024ef5cb4d705e402bf9a65b0a0`. Its dispatcher selects
16×1 at VLEN 256 and falls back to row dots at 512. The marked calls
force 16×1 at 512, using 16 of 32 available elements.

The packed kernels use four-byte weight panels, `vdot4a` and 32-bit
accumulators. Each loads weights for the next block before finishing
the current one. The layouts and schedules differ.

- Q4_0 MV at 256 uses the [split kernel](#packed-4-bit-kernels). It
  alternates integer accumulators to overlap the previous block's FP
  work. It and the extra serial control read raw Q8_0 blocks with two
  halfword loads per input word. The shared assembly defaults to VLEN
  256 for this single image. The serial control accumulates all 32 rows
  in v4 through v7. At 512 a separate kernel alternates two
  512-byte weight banks and uses one 32-output accumulator. Both widths
  correct the low nibble bias with a scalar sum inside the timed call.
- The 512-bit Q4_0 MV and both Q8_0 MV kernels use aligned input words
  followed by the FP16 scales. The Q4_0 MV needs eight-byte alignment
  for its input. Q8_0 at 256 alternates two 256-byte
  weight banks, refilling both before scaling. At 512 it rotates three
  512-byte banks, refilling one while using the other two.
- Both MM kernels interleave the aligned input words and scales across
  four inputs. They load scales halfway through the dots and start
  the next weight load before conversion. At 256, one eight-register
  conversion and one fused multiply-add cover four sets of 16 outputs.
  At 512, four two-register groups each cover 32 outputs. Both widths
  clear all eight accumulator registers together.

Each `MAC` row gives the kernel, format, column count, input count, weight
placement, useful MACs, multiply and dot beats, DDR prefetch and demand
reads, FP beats, port conflicts, elapsed cycles, VMU starvation cycles
and **1,000 times** the useful MACs per cycle, rounded to the nearest
integer. [Vector counter events](../docs/vector-pmu.md) can overlap.
The first call reads untouched DDR weights. The second uses a separate
copy warmed by vector reads into L2. The third also warms that copy by
scalar reads into L1D. Vector loads use the coherent line client even
when the scalar copy is in L1D.

### Short row groups

`vec_dot_rows` uses one Q8_0 input and 1, 2, 4 or 8 output rows.
The column counts are 288 and 768. Enable packed byte dots
(`Zvdot4a8i`, `FROST_VECTOR_DOT4=1` by default). The 32-row controls use the MV
kernels above. A separate 16-element e32 multiply identifies four or
eight physical multiply lanes before timing starts. With four lanes,
each packed dot processes up to eight destinations per beat. With
eight lanes it processes up to sixteen.
Run the native simulator from the repository root.
Substitute 512 for 256 to run the same software with wider registers.

```bash
./scripts/frost.py run make -C hw/sim/native run APP=vec_dot_rows \
    ASSERTIONS=1 RUNTIME_DDR=1 FROST_VERILATOR_EXTRA_ARGS="-GVECTOR=1 -GVLEN=256" \
    MAX_CYCLES=3500000
```

Each `ROW` record gives the function, weight bits, columns, output rows,
weight warm-up and the eight counters from multiply beats through VMU
starvation in the order above. Divide columns times rows by elapsed
cycles. `DDR` starts with cold weights, `L2` with a prior vector sweep
and `L1` after an additional scalar sweep. Vector loads use the coherent
line client in all three cases. The call starts with packed inputs and
includes Q4 unpacking, multiplication of each pair of FP16 scales into
FP32, FP32 accumulation and completion of the output stores.
The checks compare every output bit and surrounding guard word.
The final status is `<<PASS>>` or `<<FAIL>>`.

The widening kernels interleave weights by byte and add each signed
product into a 32-bit subtotal. The packed `rows4` and `rows8` kernels
interleave by four-byte word. Two alternating buffers hold consecutive
blocks. Two independent dot chains share one vector addition per 32
columns before scaling. The FP32 accumulator stays in a register
across blocks. At VLEN 256, eight outputs fill a register, so one
whole-register group load supplies all the weight words of a block.
Shorter prefixes use separate loads.

For one, two or four outputs, `fold4` and `fold8` group up to eight
successive 32-column blocks of each row. Vector-vector dots share the
activation across rows. Pairwise additions reduce each signed block
before scaling. Each row accumulates eight FP32 partial sums. At 288
columns, the ninth block updates just the first lane. Tail-undisturbed
accumulation preserves the other seven lanes for the final reduction.
At 768 columns all three groups use all eight lanes.

Count the last group separately for each dot. For example, at 288
columns each of the two Q4 dots covers 32 destinations in the first
group and four in the tail. This takes ten beats per row on four
multiply lanes and six on eight. The corresponding Q8 dot covers
64 and eight destinations, taking nine or five beats per row.

For `fold4`, the first halves of the activation blocks precede all the
second halves within each group. The `fold8` kernel takes the same
input layout as `rows8`. Reordering additions can affect rounding.
The fixtures bound every partial sum so the expected result is exact.

Simulated cycles for 768 columns with warm input, cold weights and
the default 80-cycle DDR latency. VLEN 256 uses four multiply lanes
and VLEN 512 uses eight. Both use four FP lanes. Short prefixes
can waste lanes and load bandwidth.
At VLEN 512, eight rows fill half a register. The Q8_0 kernel at
VLEN 256 can load the eight registers together.

| Rows and kernel | Q4_0 at 256 | Q4_0 at 512 | Q8_0 at 256 | Q8_0 at 512 |
|---|---:|---:|---:|---:|
| 1 packed | 3069 | 3066 | 4342 | 4342 |
| 1 folded | 918 | 890 | 873 | 829 |
| 2 packed | 3139 | 3139 | 4800 | 4799 |
| 2 folded | 1203 | 1124 | 1426 | 1346 |
| 4 packed | 3235 | 3234 | 4026 | 4027 |
| 4 folded | 1987 | 1819 | 2284 | 2039 |
| 8 widening | 17783 | 17783 | 21936 | 21936 |
| 8 packed | 3613 | 3229 | 3938 | 4067 |
| 32 packed | 4718 | 4537 | 7983 | 8442 |

Across both column counts and all three warm-up conditions, grouping
blocks saved 61.8–85.0% of the cycles for one row, 38.2–74.0% for two
rows and 0.6–51.3% for four rows against the packed row kernels in
the same executable. These numbers exclude the change of activation
layout. Reuse the prepared input across groups to amortize that cost.

### Packing four inputs

`vec_pack_q8` converts four FP32 rows into signed bytes for use with
`dot4_group`. For each group of 32 columns the output contains four
FP16 scales and eight groups of four words. Word *i* of a group holds
four consecutive samples of input *i*. The scalar and vector methods
use the FP32 scale for the reciprocal. Both round halfway values away
from zero, including negative ties. See the [input contract](apps/vec_pack_q8/pack.h).

The vector path normalizes 32 values at a time. A register gather puts
the words of the four rows in memory order before one contiguous store.
At VLEN 512 each row contributes only the first eight words of a
sixteen-word register. The gather skips the other eight.

Run either width by setting VLEN to 256 or 512.

```bash
./scripts/frost.py run make -C hw/sim/native run APP=vec_pack_q8 \
    ASSERTIONS=1 RUNTIME_DDR=1 FROST_VERILATOR_EXTRA_ARGS="-GVECTOR=1 -GVLEN=256" \
    MAX_CYCLES=1800000
```

Each `Q8` row gives the method, columns per input, cycles, FP beats
and port and issue conflicts. The interval covers one call on warm
inputs and the following fence. The test checks the result byte for
byte, guards on both sides, the rounding mode and accrued exceptions.
Inputs include signed zero, an exact subnormal half scale, positive
and negative ties, and the FP32 neighbours of a tie.

### Streaming packed weights

`vec_dot_stream` compares two orders for the same signed 4-bit matrix
and one Q8_0 input. Each block covers 32 columns in a tile of 32 rows.
`tiles` puts the scales after the payload of each tile. `stream` puts all
payloads first and all scales last, in matching tile, block and row
order. Both use exactly 18 bytes per row and block. In the stream the
next tile can start loading during the last block of this tile. The
last tile skips that refill.

At VLEN 256 the comparison runs `dot4_split` and `dot4_stream`. At
VLEN 512 it runs `mv4_512` once per tile and `mv4_stream_512` once
for the matrix. See the [packing contract](apps/vec_dot4_q4_bench/q4_kernels.h).
Align the input to eight bytes for both VLEN 512 kernels.
Each call needs the layout for exactly the rows it will process.
For example, to split work between two calls, pack a separate payload
and scale array for each. A pointer into the middle of a longer
stream would select the wrong scales.

Run this native check from the repository root with packed dots
enabled. Substitute 512 for 256 to change register width.

```bash
./scripts/frost.py run make -C hw/sim/native run APP=vec_dot_stream \
    ASSERTIONS=1 RUNTIME_DDR=1 FROST_VERILATOR_EXTRA_ARGS="-GVECTOR=1 -GVLEN=256" \
    MAX_CYCLES=3500000
```

Each `Q4` data row prints the layout, columns, rows, multiply beats,
dot beats, DDR prefetch and demand reads, FP beats, port and issue
conflicts, cycles and VMU starvation. The cycle count covers the call
through the store drain. The input starts warm and the two weight
copies start cold. Single-input runs exclude input and weight packing.
Compare layouts at the same shape. A single tile has no next tile to
preload and can take more cycles in the stream kernel.
Keep the tile kernel for that case.

For two or four inputs the program also compares two ways to use the
original tiled weights. All methods write one output row per input.
Each row has guards on both sides. The interval includes any change
from the supplied input layout to the kernel's working layout.

- `twice` runs a single-input kernel for each of two successive Q8_0
  inputs. `pair` uses `dot4_pair` to align the input words once, then
  keeps two sums per output while consuming each weight tile once.
  This case accepts up to 768 columns per input.
- `separate` extracts each of four interleaved inputs before multiplying.
  `grouped` uses `dot4_group` on the interleaved inputs directly. At
  VLEN 256 each pass covers 16 outputs. At 512 it covers all 32.
  The four sums stay independent. The input layout is the one produced
  by [the four-row packer](#packing-four-inputs).

Compare methods with matching input counts and matrix sizes. The
two- and four-input runs use up to 288 outputs, including the first
288 outputs of the 1,024-row matrix. With cold weights at VLEN 256,
two calls to `dot4_split` can take fewer cycles than `pair`, which
also copies the two inputs. Time the intended matrix size and input
order before choosing a kernel.

The test checks every FP32 bit against signed products rounded after
each block, the accrued FP flags, 16 guard words on each side and
the multiply and dot beat counts. The first 32-by-32 control identifies
the number of products per full beat. One, two and three blocks
exercise both register rotations and the refill boundaries before the
longer scans. Check for the final `<<PASS>>`.

### Attention and vector reductions

`vec_decode` checks a 48-feature attention head with FP16 or FP32 key
and value storage. In modes 0 to 2, four dot products share a tree of
pairwise additions.
FP16 storage supports both FP32 inputs and queries and probabilities
rounded to FP16. The sums use FP32. At VLEN 512 these modes use only
the first register of each key subtotal. Concatenating those four registers
avoids slides of partially filled groups. The checks cover a partial group,
non-unit row padding, a late softmax maximum, fully masked rows, layer
and RMS normalization, rotary pairs with two nonzero products and
first-maximum greedy selection. The short cases guard both ends of each
output and in-place buffer. The checks compare with scalar results
and print `<<PASS>>` or `<<FAIL>>`.

Use round-to-nearest with ties to even. Softmax subtracts the maximum
before applying the scale and discards exponential terms below exp(−87).
It keeps maxima and exponential sums in lanes until the last chunk.
Each pass ends with one reduction over the first chunk's lane count.
The kernels assume finite, in-range inputs except for masked scores.
Floating-point addition order can affect results. See
[`decode.h`](apps/vec_decode/decode.h) for the argument conventions.
Each `HEAD` line reports the mode, repeat flag and simulated cycles for
key products, softmax, value accumulation and their sum. Mode 0 uses FP16
storage with FP32 queries and probabilities. Mode 1 also rounds those two
inputs to FP16. Mode 2 uses FP32 throughout. Mode 3 uses the same
precision and data as mode 0. It loads a whole key at once and computes
four scores together at VLEN 256 or eight at 512. It pairs consecutive
value loads and keeps each FP32 sum in position order. Both paths widen
finite half values by subtracting positive zero. For incomplete score
groups or an odd count of values, see the fallback rules in
[`decode.h`](apps/vec_decode/decode.h). Short cases also compare exact
FP32 words and exception flags and check the sign of a zero score.

The driver times 128 live positions at stride 288 with a warm query.
Each mode has separate key and value arrays. The score row and output
in cached DDR are shared. Each first pass is followed by a repeat on
the same arrays. Stage times include a vector drain, fence and clock
read. The paired value stage can take more cycles on a first pass.
Compare both the individual stages and the sum at the same repeat
flag. Every result is checked against a double-precision reference
after timing.

Run at VLEN 256 or substitute 512.

```bash
./scripts/frost.py run make -C hw/sim/native run APP=vec_decode \
    ASSERTIONS=1 RUNTIME_DDR=1 FROST_VERILATOR_EXTRA_ARGS="-GVECTOR=1 -GVLEN=256" \
    MAX_CYCLES=3500000
```

### Memory configuration

The cached-DDR atomic self-test checks sign-extended word load reservations
and verifies the memory change from each successful store-conditional.

| `MEM_CONFIG` | Linker script | Placement |
|--------------|---------------|-----------|
| `bram` | `common/link.ld` | Code and data in low BRAM; only opt-in `.ddr_*` sections and the heap in DDR |
| `ddr` | `common/link_ddr.ld` | The whole program in DDR, entered through a boot stub in low BRAM, so code and static data go through the caches |

The common linker scripts place the stack in low BRAM by default. With
`MEM_CONFIG=ddr`, `common.mk` reserves `FROST_DDR_STACK_BYTES` (1 MiB by
default) between the cached DDR program and heap if
`FROST_MARCH_EXTENSIONS` has `v` in its single-letter extensions or includes
a `zve` subset. Scalar CoreMark requests the same reservation with
`COREMARK_DDR_STACK=1`. The common DDR linker script puts the stack in that space.
The Makefile uses `FROST_MARCH_EXTENSIONS` to make this decision even when
`APP_TUNE_FLAGS` overrides `-march`. The custom `vec_perf_bench` linker
script places some code in the reservation and requires at least 64 KiB of
stack space.

Vector loads and stores support misaligned accesses in cached DDR. Low BRAM,
device windows and Svpbmt NC/IO mappings require natural alignment. DDR
mapped as NC or IO uses the board's coherent DDR alias. VCU118 places
that alias above 4 GiB. With `MEM_CONFIG=bram`, use
a `.ddr_*` section or the heap for vector data that needs misaligned access.
Select the tier with `FROST_COCOTB_MEM_CONFIG=ddr` in simulation or `--ddr`
on the FPGA loader. Several interrupt and trap tests force
`MEM_CONFIG=ddr` in their Makefiles, and apps with their own linker scripts,
such as `opensbi_smoke`, keep a fixed layout.

### Build outputs

Application builds write to the application directory. For the initial BRAM
program, `fpga/build/build.py` puts all images, the configuration stamp and
the dependency file in the build's `work/hello_world/` directory, including
when the program is `bootrom`. This leaves prebuilt loader images and their
settings together in the application directory.

| File | Contents |
|------|----------|
| `sw.elf` | Executable, with DWARF when `FROST_DEBUG=1` |
| `sw.mem` | Low-BRAM image for `$readmemh`, in 32-bit words |
| `sw64.mem` | The same image in 64-bit words, for the 64-bit data BRAM |
| `sw.txt` / `sw.bin` | Low-BRAM image for the JTAG loader / raw binary |
| `sw_ddr.mem` / `sw_ddr.txt` / `sw_ddr.bin` | DDR image for simulation / the JTAG loader / raw, relative to `0x80000000` |
| `sw.S` | Disassembly |
| `sw_imem_*.mem` | Split instruction-BRAM init files for Vivado, with `GENERATE_IMEM_INIT=1` |

When a program places nothing in DDR, `sw_ddr.mem` holds one zero word, so
`$readmemh` always finds a file, and `sw_ddr.txt` is empty. The JTAG images
are dense 32-bit hex words with no address records.

## Memory map

Simulation and the board use the same address map. The default
[linker script](common/link.ld) divides it as follows:

| Region | Address | Size | Use |
|--------|---------|------|-----|
| ROM | `0x00000000` | 95 KiB | Code and read-only data |
| DEBUG | `0x00017C00` | 1 KiB | Reserved for the debug module's execution area |
| RAM | `0x00018000` | 160 KiB | Data, BSS, and stack |
| DDR | `0x80000000` | 1 GiB by default, 64 MiB in default simulation | Cached code and data, then the heap |

The common linkers take `FROST_DDR_USABLE_LOG2_BYTES` (30 through 37).
Keep it within the hardware aperture and installed capacity; software
builds refuse `FROST_DDR_CAPACITY_LOG2_BYTES` outside 30 through 37
(including 512 MiB).
An RVY design keeps its capability tags in the top 1/128 of DDR, where every
access faults ([ddr_layout.mk](common/ddr_layout.mk)). For its builds
(`FROST_RVY=1` or `FROST_PURECAP=1`, without `FROST_RVY_EXTERNAL_TAGS=1`), a
link window that spans the whole bank, the default 1 GiB window of a 1 GiB
bank included, ends below the table, and so does the heap. Assembly-only and
CoreMark-PRO builds clip their default 1 GiB window or `FROST_SIM_DDR_BYTES`
backing below the table on a 1 or 2 GiB bank. A section that reaches the
table fails to link. This covers the common, `bootrom`/`fsbl` purecap,
assembly-only and CoreMark-PRO builds. Programs that probe the end of memory take their
addresses from [ddr_layout.h](common/ddr_layout.h): data ends below the table,
while probes of the address width and of addresses outside DDR keep the
bank's raw end.
`compile_app.py` also caps common images and their heaps at the power-of-two
`DDR_MODEL_BYTES` backing size. The sparse wide-DDR test model instead uses
the selected physical aperture. Standalone compliance and torture runners
assume at least 64 MiB unless their linker region is reduced too. For manual
simulation builds pass `FROST_SIM_DDR_BYTES` matching the model. DDR code,
heaps, page walks and cached data require `ENABLE_CACHED_TIER=1`. A 128 KiB
standalone or ASIC top cannot run the standard 256 KiB low-memory images.
Keep the low backing, PMA and stack/signature limits consistent.

`bootrom`, `fsbl`, `ddr_test` and `ecc_scrub_test` require BRAM placement.
Their Makefiles ignore an inherited DDR tier and reject an explicit
`MEM_CONFIG=ddr`. The latter two rely on their test data at the start of DDR.
Vector stacks in DDR must have a positive size divisible by 16 and fit before
the region end. FreeRTOS and physical riscv-tests benchmarks reserve at least
8 KiB of BRAM stack.

ROM, DEBUG, and RAM make up the 256 KiB low BRAM. FROST caches its instruction
reads and ordinary data loads, with narrow write-through stores. The 4 KiB
page containing DEBUG bypasses the data read cache. This optional policy
creates no dirty BRAM cache lines; fences still wait for store responses.
The standalone CPU defaults to strict uncached Normal memory. See the
[CPU interface](../hw/rtl/cpu_top/README.md#optional-normal-read-caching-and-write-through-stores).
Instruction fetch reaches only its first 128 KiB, which holds ROM and DEBUG;
a fetch above that raises an instruction access fault. The linker reserves
112 KiB of RAM for the stack and fails the link if data and BSS reach into
it. DDR holds `.ddr_text`, `.ddr_rodata`, `.ddr_data`, and
`.ddr_bss`, followed by the heap, which runs to the end of the region. The
lowest loaded DDR section must start at `0x80000000`, because the JTAG image
is dense from the region base. Move a large object to DDR with a `.ddr_*`
section attribute, such as `__attribute__((section(".ddr_rodata")))`, or a
per-object linker rule.

Low BRAM keeps separate instruction and data copies, so ordinary stores never
change the code being fetched. Self-modifying code must live in DDR and run
`fence.i` after writing it; `fence.i` drains committed stores and invalidates
the L1I and fetch buffers. Instruction refills obtain dirty L1D bytes through
home probes. Stores made in Debug Mode, such as a debugger's software
breakpoints, are mirrored into the BRAM instruction copy. FENCE.I waits for
these instruction-copy writes before completing.

### Peripheral addresses

| Peripheral | Address | Description |
|------------|---------|-------------|
| UART_TX | `0x40000000` | UART transmit register (write-only) |
| UART_RX_DATA | `0x40000004` | Pops one byte when `UART_RX_STATUS[0]` indicates data is available |
| FIFO0 | `0x40000008` | 32-bit FIFO. A word store (or doubleword store's low word) pushes one word. A load pops one word or returns zero when empty. |
| FIFO1 | `0x4000000C` | 32-bit FIFO. A word store pushes one word. A load pops one word or returns zero when empty. |
| MTIME_LO | `0x40000010` | Machine timer, low 32 bits |
| MTIME_HI | `0x40000014` | Machine timer, high 32 bits |
| MTIMECMP_LO | `0x40000018` | Timer compare, low 32 bits |
| MTIMECMP_HI | `0x4000001C` | Timer compare, high 32 bits |
| MSIP | `0x40000020` | Machine software interrupt pending |
| UART_RX_STATUS | `0x40000024` | Bit 0: receive data available |
| UART_TX_STATUS | `0x40000028` | Bit 0: TX ready, at least 64 more bytes fit in the transmit FIFO |
| NS16550 | `0x40001000` | [16550-compatible UART registers](../hw/rtl/README.md#memory-map), `0x40001000` to `0x4000101C`. DLL and DLM retain writes for readback. The serial engines use a fixed 115200 baud |
| CLINT | `0x40010000` | SiFive CLINT-compatible alias of MSIP, `mtimecmp`, and `mtime`, for Linux |
| DMA test engine | `0x40020000` | Coherent DMA copy and fill engine ([transfer behavior](../hw/rtl/README.md#dma-test-engine)) |
| Memory error unit | `0x40021000` | DDR ECC counts and last reported addresses, AXI read and write error counts, and the direction, response and ID of the last AXI error |
| RJ-45 NIC (VCU118) | `0x40022000` | 4 KiB page for 1G Ethernet control, descriptor rings, and counters, APLIC source 2 |
| Flash boot (VCU118) | `0x40023000` | SPI flash, boot status and boot SRAM registers through `0x40023014` |
| SYSRESET | `0x4002F000` | Stores at this address with both low byte strobes set and low 16 bits `0x7777` request CPU reset, including doubleword stores; upper data bits are ignored and reads return zero |
| NIC | `0x40030000` | 10G Ethernet control, descriptor rings, and counters |
| IMSIC | `0x48000000` | 2 MiB device window; M/S pages at +0/+0x100000 with 4 KiB hart stride and 63 identities |
| APLIC | `0x44000000` | AIA direct and MSI delivery: 4 MiB window, M domain at +0 and S domain at +0x8000, one IDC each for hart 0 |

Pushing a 32-bit word requires all four byte strobes of the addressed word to
be set. Byte and halfword stores do not push. A doubleword store at FIFO0
pushes only the low word into FIFO0.
Each FIFO holds 512 words and exposes no full flag to software. A push to a
full FIFO overwrites the oldest word and increments the count past capacity.
Further pushes can wrap the count to zero. Software must keep at most 512
words queued in each FIFO.

On VCU118 (`ENABLE_1G_ETH=1`), the boot controller's SRAM programming port
(`0x40023010`/`0x40023014`) writes low BRAM through port A while the hart
executes. Present limitation: VCU118 boot SRAM writes through port A do not
invalidate CPU reservations. Keep the writer off every byte of the target
from `LR.W` or `LR.D` through its `SC`. After programming, wait for bit 1 of
`0x40023004` to clear and execute `FENCE I,R` before reading the data. Begin
any LR/SC update with a fresh `LR`. Executing new code also requires
`FENCE.I`.

[`mmio.h`](lib/include/mmio.h) defines `volatile` accessors named after the
native registers, `UART_TX` through `UART_TX_STATUS`. Use naturally aligned
accesses. In `cpu_top` and the full SoC, alignment is always checked regardless
of `mtvec`. With `MISALIGNED_HW=1` (the X3, VCU118, and default simulation
setting), plain misaligned loads and stores to cached DDR complete in hardware;
misaligned accesses to low BRAM, devices, and atomics raise address-misaligned
traps. See
the [RTL bus contract](../hw/rtl/README.md#data-tier-bus-contract) for access
widths, ordering, and device-read side effects.

## Startup sequence

`common/crt0.S` sets `sp` and `gp`, copies `.data` and `.sdata` together,
zeroes `.sbss`, `.bss`, and `.ddr_bss`, and calls `main()`, spinning if it
returns. For a compiler target with V or a Zve subset, startup enables
`mstatus.VS` before calling `main()`. The BRAM linkers preserve the RAM alignment gap before `.sdata`
in the ROM load image. A DDR build copies in place and needs a fresh preload
to restore modified initializers.
`.ddr_data` is loaded in place and never copied. With `MEM_CONFIG=ddr`, a
boot stub at address 0 jumps to `_start` at `0x80000000`. Standalone assembly
apps supply their own `_start`. The compliance suites, FreeRTOS, and OpenSBI
use their own linker scripts on the same memory map.

The FreeRTOS demo uses the integer-only ABI because its context switch
saves integer registers. Set `FROST_MTIME_HZ` to the effective timer frequency
when it differs from `FPGA_CPU_CLK_FREQ`. Deadlines accumulate fractional
timer counts across ticks. The scheduler starts with only MTIE enabled.

## Libraries

Each header in [lib/include/](lib/include/) documents its API. The runtime is
freestanding. Add the matching `lib/src/*.c` file to `SRC_C` for `uart`,
`string`, `ctype`, `stdlib`, `memory`, `sprintf`, and `fix`. For
`perf_capture.h`, link `perf_capture.c`, `tomasulo_profile_cache.c` and
`uart.c` as in [copy_pair](apps/copy_pair/Makefile). See
`tomasulo_profile.h` for the profiling library's source requirements.
For the vector memory and string routines, add
[rvv_string.S](lib/src/rvv_string.S) to `EXTRA_ASM_SRC` and enable vector
state before calling them. For the FP32 routines add
[rvv_f32.S](lib/src/rvv_f32.S) and enable both FP and vector state.
The remaining headers are self-contained.

`stdlib.c` calls into `ctype.c`,
`memory.c` and `sprintf.c` call into `string.c`, and `strdup` needs
`memory.c`.

| Header | Purpose |
|--------|---------|
| [uart.h](lib/include/uart.h) | Console I/O and `uart_printf`; the hardware UART runs at 115200 baud, 8N1 |
| [string.h](lib/include/string.h), [ctype.h](lib/include/ctype.h) | String and memory functions, character classification |
| [rvv_f32.h](lib/include/rvv_f32.h) | Single-precision ordered sum and dot product and fused AXPY on RV64V with Zba |
| [rvv_string.h](lib/include/rvv_string.h) | Explicit memory and string calls for RV64V with Zbb, including forward and reverse byte searches |
| [stdlib.h](lib/include/stdlib.h) | Numeric conversion using the toolchain integer limits |
| [memory.h](lib/include/memory.h) | Arena allocator and a coalescing `malloc`/`free` heap in DDR |
| [sprintf.h](lib/include/sprintf.h) | `sprintf`/`snprintf` without stdio; link with `EXTRA_LDFLAGS := -lgcc` |
| [aplic.h](lib/include/aplic.h) | AIA APLIC domain, source, and MSI address configuration registers |
| [cache_evict.h](lib/include/cache_evict.h) | Cache geometry constants, hashed L2 collision addresses and line-eviction helpers for test programs |
| [flash_boot.h](lib/include/flash_boot.h) | Shared flash-image header layout and offsets for the VCU118 boot stages |
| [imsic.h](lib/include/imsic.h) | IMSIC indirect registers, claims and MSI stores for machine and supervisor files |
| [timer.h](lib/include/timer.h), [csr.h](lib/include/csr.h) | Cycle timing, counters, and CSR access |
| [trap.h](lib/include/trap.h) | Trap handlers, interrupt enables, `mtime`/`mtimecmp`, and software interrupts |
| [sync.h](lib/include/sync.h) | `fence` and `fence.i` |
| [mmio.h](lib/include/mmio.h) | Peripheral register names |
| [fifo.h](lib/include/fifo.h) | The two MMIO FIFOs |
| [nic.h](lib/include/nic.h), [dma_engine.h](lib/include/dma_engine.h), [memory_error.h](lib/include/memory_error.h) | NIC, DMA test engine, and memory error unit registers |
| [fix.h](lib/include/fix.h) | FIX timestamp and price parsing |
| [tomasulo_profile.h](lib/include/tomasulo_profile.h) | [Performance-counter API](../hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/README.md); prints through `uart.c`, and the report and cache-counter functions need `tomasulo_profile_cache.c` |

Library limits:

- `uart_printf` handles `%c`, `%s`, signed and unsigned decimal, and hex,
  including `l` and `ll` for integers. Fields are right-aligned up to a
  width of 255 and integers support zero padding. String width limits the
  padding scan. The formatter transmits the complete null-terminated
  string. `%f` requires `UART_PRINTF_ENABLE_FLOAT=1` and truncates the
  binary64 fraction to the requested precision, capped at nine digits.
  Finite magnitudes at or above 2^64 print as `ovf` or `-ovf`.
- `snprintf` supports integer, floating-point, string, character, and pointer
  conversions, the standard flags, `*` width and precision, and the
  `hh`/`h`/`l`/`ll`/`z`/`t` modifiers. Floating-point output is correctly
  rounded to nearest (ties to even) for every finite double; the dynamic
  rounding mode in `frm` does not change it. If the full output would be
  longer than `INT_MAX`, `snprintf` returns -1 and still terminates a
  nonempty buffer.
- `strtol` accepts base 0 or 2 to 36 and saturates on overflow. An invalid
  base or a string with no digits returns 0 and sets `endptr` to the input.
- A failed `arena_alloc` returns `start == NULL` and zero capacity. `malloc`
  returns `NULL` for zero-size, overflowing, or oversized requests without
  consuming heap.
- `aplic_enable_machine_source()` requires direct delivery at both the
  machine APLIC and hart. It returns zero without reconfiguring sources in
  MSI mode. Check its result before enabling interrupts or waiting for
  delivery. Use `aplic_select_machine_direct()` for an intentional domain
  switch, then configure the direct targets.
- CSR and interrupt helpers order ordinary memory accesses at compile time.
  Use `rdcycle64_after(value)` to include a register-only result in a timed
  interval. Device ordering still requires the appropriate hardware fences.
- `rdcycle()`, `rdtime()`, and `rdinstret()` return the low 32 bits, and the
  `*64()` forms read the whole counter; use the 64-bit forms for long intervals
  so 32-bit wrap does not corrupt measurements. RV64 has no `cycleh`-style
  CSRs, and reading one traps. `time` reads `mtime`, which software can rewrite
  and simulation can speed up, so measure intervals with `cycle`.

## Testing and debugging

The ISA self-test checks full-width arithmetic, packing and sign extension
and requires the expected case count for each instruction group. The memory
self-test checks disjoint live blocks, freed-address reuse and overflow
rejection.

Test apps print `<<FAIL>>` on failure. Print `<<PASS>>` just once, at the end
of the last UART line after every check. The [application bench](../verif/README.md#application-bench)
checks for late failures during a bounded drain. The default budget to reach
the endpoint is 500,000 cycles. Apps can have their own budgets.
`COCOTB_MAX_CYCLES` changes the default.
Hello World uses its greeting. Both `memerr_test` and `ecc_scrub_test`
must reach a fatal writeback stop.
The execution-latency probe uses completion PCs checked by its dedicated bench.

The `uart_echo` simulation checks the echo of injected input and builds with
`UART_ECHO_RX_TEST` for separate valid-frame and break trials. In this build
the firmware enables RX interrupts before the prompt. It waits 32 UART bit
times on the SoC timer before reading the 16550 registers. The runner derives
the wait from the simulation's `CLK_FREQ_HZ` and `SIM_TIMER_SPEEDUP` parameters.
The bench checks for one RX interrupt in
each trial and one zero byte with LSR.FE and LSR.BI on break. Read LSR
before RBR to see the [break status](../hw/rtl/README.md#memory-map)
for the current byte.

`vec_arith_test` compares vector results against independent scalar images
as well as algebraic identities. `vec_mem_reserved_forms_test` checks the
exact transfer extent, neighboring vector registers and memory guard bytes
for whole-register transfers and partial-byte mask lengths.

In the BRAM tier the harness runs most programs twice, with a reset but no
reload in between, so a program must reinitialize its own state. `crt0.S`
restores `.data` and clears the BSS sections, but `.ddr_data` is not
reinitialized and may still hold writes from the first run. DDR-tier programs
run once, and so do the registry entries that
[tests/README.md](../tests/README.md#test_run_cocotbpy) lists, among them the
long CoreMark-PRO simulations.

The `hello_world_period` simulation checks greetings 0 and 1, the reported
cycle delta and the measured spacing between UART writes. The FreeRTOS
demo checks successful queue sends, ordered data and exclusive UART
ownership under contention.

The BRAM regressions run `coremark_pro_core` and `coremark_pro_nnet` to
their success markers. The
[simulation settings](../tests/README.md#environment-and-output) list
CoreMark-PRO's cycle budget and progress tracing controls.

```bash
./scripts/frost.py cocotb hello_world                               # simulate from low BRAM
FROST_COCOTB_MEM_CONFIG=ddr ./scripts/frost.py cocotb hello_world   # simulate from cached DDR
./fpga/load_software/load_software.py x3 hello_world --debug        # debug build on the board (native)
```

Debug builds (`FROST_DEBUG=1`, or the loader's `--debug`) use `-Og -g3`;
don't report benchmark scores from them. `isa_test` builds without frame
pointers because its tests clobber `s0`, and hand-written assembly, trap
handlers, and FreeRTOS context switches can cut a backtrace short. The
[debugger guide](../tools/vscode-frost/README.md) lists which applications
can be debugged and where each one first stops.

## Applications

The DDR benchmark initializes and checks each source and destination from a
distinct address-derived pattern. The latency probes check every reported
row against its retired instruction count and minimum cycles. The dependent
load probes also check the final address and its successor, and the
floating-point probe checks the exact result bits or ring pointer.

`./scripts/frost.py cocotb --list-tests` lists the simulation targets, and
`load_software.py --help` lists the applications the FPGA loader accepts.

| App | Description |
|-----|-------------|
| `alulat_probe/` | Cycles per operation along chains of dependent adds, subtracts, logic operations, W forms and shifts. Check both result registers, the retired count and minimum cycles. With `-DALULAT_LIMITS` (in CI) each chain, shifts included, must take at most 1.1 cycles per operation and two independent chains 1.05 |
| `ad_fault_test/` | Sv39 A/D faults: after a live PTE's A or D bit is cleared and fenced, the next access that needs the bit must page-fault (the walker never sets A or D) |
| `rva23_priv_test/` | RVA23 Sstvecd BASE patterns and Direct/Vectored dispatch, exact Sstvala trap values, Ssu64xl U-mode arithmetic, and Sscounterenw supervisor writes and counter access gates. The [optional DDR companions](apps/rva23_priv_test/README.md) check privilege state, counters and supervisor traps. |
| `rva23_u_exec/` | RVA23U64 base and 33 mandatory extensions in U mode, with Sv39, counter and cache gates, tagged pointers and trap recovery. The [cocotb checker](../verif/cocotb_tests/rva23_u_exec.py) verifies retirement and the per-boot signature. Linux discovery runs separately. |
| rva23_u_edge/ | Trap and restart checks bind original parcels, split fetch, vector page repair, fault-only-first and a partial strided-load timer retry. |
| rva23_u_mem/ | Split scalar and vector accesses, atomic ordering, cache policy, coherent COPY and FILL and two fenced code publications use one ordered trap log. |
| rva23_u_state/ | Three U contexts must preserve register files across traps, with exact FS, VS and tagged-address controls. |
| rva23_dma_progress/ | A coherent DMA fill hands a payload to the hart through a flag behind a retargeted alias (AMOOR.W.AQ poll, ordinary payload loads), a translated LR.W and LR.D restart after a load page fault is repaired, and a real HPM overflow, a past STIMECMP and an engine interrupt through APLIC and IMSIC meet at one SRET into supervisor and user continuations, all in one ordered trap log. `FROST_RVA23_SLICE` selects slice 0 (default, used by CI) or the manual DDR-only slices 1 to 3. The [cocotb checker](../verif/cocotb_tests/rva23_dma_progress.py) verifies the per-boot signature. |
| walk_epoch_cross/ | Bare and Sv39 root changes with ASID reuse, MODE 9 and 10 writes that leave `satp` alone, a 64 KiB Svnapot group at `0x401f0000` replaced under global and VA-and-ASID invalidations, Svade repair of sixteen entries, nested supervisor and machine traps with a younger illegal instruction, a split fetch, `MRET` from M to M and tagged pointers after a root change use one ordered trap log. `FROST_RVA23_SLICE` selects slice 0 (default, used by CI) or the manual DDR-only slices 1 to 3: ASID and canonical-edge loads, every invalidation form, and the flag-variant sweep. The [cocotb checker](../verif/cocotb_tests/rva23_walk_epoch.py) verifies the per-boot signature. |
| parcel_publish_16_32/ | Aligned halfword and word code publication at page ends, same-address PBMT PMA, NC and IO changes, cache-block ownership and a fenced RAM doorbell use one ordered trap log. `FROST_RVA23_SLICE` selects slice 0 (default, used by CI) or the manual DDR-only slices 1 to 3. The [cocotb checker](../verif/cocotb_tests/rva23_publish.py) verifies the per-boot signature. |
| operand_retirement/ | Counter-enable writes, overflow requests, the overflow shadow and the pending bit are checked against a model of two counters that retire isolated supervisor and user bodies, with counter reads from both modes under two enable masks, retirement timing of five dependent pairs compared across matched operand sets, and the supervisor interrupt file revoked while an identity and an overflow request are pending. `FROST_RVA23_SLICE` selects slice 0, the only one. The [cocotb checker](../verif/cocotb_tests/rva23_retirement.py) verifies the per-boot signature. |
| `rva23_vm_test/` | RVA23 Svade A/D matrix for S/U loads, stores and fetches, exact Sstvala page faults, and Ssccptr/Svinval ordered data/instruction remaps at all three Sv39 levels |
| `vm_retry_test/` | X3 DDR Svade repair and retry, coherent walks, scoped Svinval, Svvptc, Svpbmt aliases and S/U pointer masking with vector restart. The [cocotb signature check](../verif/cocotb_tests/vm_signature.py) is required for a verdict. |
| `amo_irq_torture/` | Checks every cached-DDR AMO counter and padding word under timer interrupts. Cocotb checks each returned value and requires a timer trap deferred by an unfinished AMO |
| `arch_test/` | Pinned riscv-arch-test cases and local companions built with `TEST_SRC`. The bench reads signatures from low BRAM and checks them against Spike, Sail for DDR misalignment, or X3 expectations for Sv39 and FLI.H. See the [architecture-test runner](../tests/README.md#test_arch_compliancepy). |
| `bootrom/` | Stage-1 VCU118 SPI NOR flash boot ROM: initializes UART and SPI flash, validates and loads the FSBL into on-chip SRAM with CRC-32 verification, and jumps to it |
| `branch_pred_test/` | Checks that each of 45 branch, loop, call and indirect-jump cases passes exactly once |
| `btb_mode_alias_test/` | One address holds a taken `beq` under Sv39 S-mode fetch and an `addi` under bare M-mode fetch, or the reverse: after S-mode training and a trap, or M-mode training and an `mret` or `sret`, the other mode's BTB entry must not redirect the `addi` |
| `fast_btb_contract_test/` | Exercises the fast-BTB and backing-BTB contract in full-system simulation with per-case reach assertions: same-side M-mode trap/return and `mstatus` write survival, flushed interior-halfword walk-past, Sv39 `SFENCE.VMA` and `satp` BTB invalidation, and a backing-BTB clear on `FENCE.I` over a rewritten jump |
| `c_ext_test/` | Ordered visits and link PCs through mixed 16- and 32-bit calls, RV64C arithmetic, and compressed loads and stores cross-checked with ordinary accesses |
| `cache_counter_target/` | Makes L2 write fills with DMA, prints the cache counters from its own snapshot, then sleeps in `wfi` without touching the caches until a UART byte starts a second run, which the JTAG reader (`fpga/debug/cache_counters.py`) measures; runs from low BRAM in either memory configuration |
| `cached_store_burst_test/` | Cached-DDR store-burst and subword merging (`sd`, `sb`, `sh` followed by `ld`) with trap checking |
| `call_stress/` | Repeated and nested calls built with compressed instructions, with exact visit order, counts, and formatted UART lines checked in simulation |
| `cbo_mgmt_test/` | Zicbom `cbo.clean`, `cbo.flush` and `cbo.inval`: every permitted `cbo.inval` executes as `cbo.flush` and `CBIE` reads back `11` when written with `11` (`EXPECT_CBIE` defaults to 3 in the ordinary, purecap and hybrid builds), so data stay intact in cached DDR and low BRAM, dirty DDR stores and a finished coherent DMA write survive `cbo.inval`, device windows are no-ops. In S and U, CBCFE gates clean and flush. For inval, any applicable CBIE of 00 traps. Writing 10 stores 00, and 01 and 11 read back as written. Load-permission translation (read-only, D-clear and X-with-MXR pages execute) and store page/access faults report `mtval` = `rs1`, and program order holds with loads, stores, DMA, LR/SC, AMOs and repeated flushes interrupted by a timer |
| `cbo_zero_bench/` | Cycles to clear 64 KiB and 1 MiB of cold and warm cached DDR with an `sd` loop and with `cbo.zero`; prints one `FROST_CBO_BENCH` line per run |
| `cbo_zero_pages/` | S-mode Sv39 Linux-style `clear_page` loops using 64-byte `cbo.zero` blocks from cached DDR across 1 GiB linear and 4 KiB page-table mappings; each round uses at least eight pages in colliding hashed L2 sets and must write the first page's marked block back to DDR |
| `cbo_zero_test/` | Zicboz `cbo.zero`: the 64-byte block containing an unaligned `rs1` in cached DDR and low BRAM, neighbours untouched, younger loads and stores in program order, LR/SC reservation invalidation in both cached sectors with successful no-zero controls, the CBZE gate across adjacent environment-CSR writes and privilege returns, forbidden lower-privilege CSR accesses with exact fault PCs, and store access and page faults with `mtval` = `rs1` |
| `cf_ext_test/` | Compressed double-precision FP loads and stores (Zcd) |
| `clint_test/` | Byte through doubleword writes reach the aliased timer, advancing mtime reads fall between native samples, and the timer interrupt respects the programmed deadline |
| `copy_pair/` | Paired cached-DDR copy, write, read, stride and chase measurements with optional continuous or periodic DMA. |
| `coremark/` | EEMBC CoreMark v1.02, built without the C extension by default. See its [README](apps/coremark/README.md) and [Spike tools](apps/coremark/iss/README.md). |
| `coremark_pro/` | All nine EEMBC CoreMark-PRO workloads, loaded as `coremark_pro_<workload>`; the heap and large datasets live in DDR. `COREMARK_PRO_CACHE_COUNTERS=1` prints the cache counters' deltas over the timed region as one `FROST_CACHE_COUNTERS` line |
| `csr_rmw_test/` | Old and new values for `csrrw`/`csrrs`/`csrrc`, including the same-register `mscratch` swap that OpenSBI's trap entry uses |
| `csr_test/` | Checks `mstatus.MPP` and `MIE` after clearing and setting MIE with all sources masked. Covers the M-mode counter controls including `mcountinhibit`, 64-bit `mcycle`/`minstret` writes, HPM counter storage and fixed-event selectors, pure reads checked against the independent timer/retirement count, and the Zicsr rule that a `minstret` write replaces the writing instruction's own increment |
| `ddr_atomic_test/` | Word LR/SC and AMOs on cached DDR, printing a progress letter before each step |
| `ddr_bench/` | Memory-bound kernels on cold cached-DDR regions (sequential, strided, interleaved, interleaved within one cache set, random, dependent, copy, write). In the optimized benchmark, the two extra rows repeat the reads after flushing the data and shift the hot-loop entries by 16 bytes modulo 32. The original loop bytes, entry addresses, row names and order are preserved. Separate cycle reads bracket each kernel, with both profiling snapshots outside that interval. Instruction and cache-counter deltas span the snapshots, including the starting snapshot's read loop; `DDR_BENCH_SHIFT` shrinks the kernels for simulation |
| `ddr_exec_test/` | Code in DDR: calls into BRAM, recursion, a multi-line straight-line body, cold and warm runs |
| `ddr_heap_test/` | Multi-MiB `malloc` from the DDR heap, checked for address aliasing |
| `ddr_hpm_refill_test/` | Full-SoC HPM refill events on cached DDR (`mhpmevent3=19` L1I refills, `mhpmevent6=20` L2 demand misses, `mhpmevent5=21` L2 prefetch misses) |
| `ddr_mlp_test/` | Independent cold DDR loads must overlap their L1D misses, measured with the profiling counters; a pointer chase is the control. The default eviction window targets 4 KiB caches. `DDR_MLP_FULL_CACHE=1` constructs hash collisions for the 128 KiB L1D and configured L2 (`FROST_L2_CACHE_BYTES`, 2 MiB by default); the local `ddr_mlp_test_full_cache` diagnostic selects this mode for a single boot |
| `ddr_smc_test/` | Self-modifying code in DDR: store, `fence.i`, then execute cold and warm |
| `ddr_test/` | Cached-DDR byte and halfword strobes, doubleword stores and lane readback, neighboring data, evictions, the preloaded `.ddr_rodata` image and AMOs |
| `ddr_walk/` | BRAM-only [DDR walk](apps/ddr_walk/main.c) with an X3 zero sweep and walking bits, and flushed byte tags across both halves of X3 and VCU118 DDR. For designs without RVY: it reaches the last line of DDR |
| `debug_target/` | Debuggee with known symbols for JTAG flag writes and a WFI park loop for halt and resume checks |
| `device_shield_test/` | With the hardware's L2 reset sweep (`SIM_FAST_MAINT=0`), a device store at the ROB head waits under the interrupt shield for cached-DDR stores held by the sweep and a device read for later stores' cache misses, a timer interrupt due during the store's wait is taken once, the data reads back intact, and 1,024 device stores back to back with interrupts off stay within the shield check's per-access bound; `-DSTALL_EXTERNAL_WINDOW` sends the store to the external AXI4-Lite window, which the bench never answers, for the shield check's negative probe |
| `dma_torture/` | DMA test engine against the CPU caches, including visibility, overlapping copy order, byte-masked multi-line fills with guards, atomics and evictions racing engine writes, completion interrupts, restart without ACK, abort and reuse. Directed loops check local load results during a store miss and alternating stores before and after cache replacement and DMA. |
| `drain_trapframe_test/` | Trap-frame stores to DDR must survive the L1D evicting their line during a timer interrupt |
| `dram_timing/` | DDR pointer chases, row hits and conflicts, per-hop timing samples and bank parallelism. |
| `ecc_scrub_test/` | In simulation, eight atomic no-op writes preserve a patterned line. A subsequent `cbo.clean` forces one DDR writeback without eviction. Evicting a clean line writes nothing. |
| `fencei_bench/` | `fence.i` and refetch cost for JIT-style code generation in cached DDR |
| `fencei_jit_bench/` | `fence.i` and refetch cost in a JIT-style write, `fence.i` and call loop: patch size sweep, straight-line and one-line-per-hop layouts, and a small patch inside a hot unmodified region |
| `fetch_align_probe/` | Cycles of an 8 KiB straight-line stream of independent 32-bit operations from cached DDR and the executable text region (low BRAM in the default link), entered at word 0, word 1, word 7 and halfwords 28 and 30 of a 32-byte line. Both runs check four sums, retired instructions and minimum cycles. With `-DFETCH_ALIGN_LIMITS` (in CI) each cached entry must run within 1/16 + 48 cycles of the even entry |
| `fetch_lead_repro/` | A call into a cold cached line whose first bundle advances 6 bytes, followed by a 32-bit instruction split across fetch words |
| `fetch_stall_repro/` | 32-bit instructions near cache-line boundaries, fetched cold from DDR; a PC+2 mis-step traps |
| `fp_dyn_rm_test/` | F, D, Zfh and Zfa instructions with an `rm` field trap on reserved dynamic and static rounding modes. Static modes and a valid `frm` work, instructions without the field ignore `frm`, and reserved half-precision encodings trap. Halfway additions and conversions distinguish RNE and RMM. Illegal instructions preserve both clear and preset flags |
| `fplat_probe/` | FP cycles per operation: dependent FADD/FSUB, FMUL, FMA (through the addend and through the multiplicand), FDIV, FSGNJ, and FMIN/FMAX chains, dependent half, single and double square roots, FSQRT/FADD pairs, and independent FADD, FMUL and FMA streams at both precisions, and FP load-to-use (`fld` + `fmv.x.d` per ring node, against `ld`); the registered `-DFPLAT_LIMITS` build checks dependent add, multiply and FMA (7.50 cycles per operation), independent add, multiply and FMA streams (1.50), dependent fast-pipe sign-injection and min/max (2.50), dependent divide (16 single and 26 double), and double FP load-to-use (9.50 per node) |
| `fpu_assembly_test/` | Checks exact FADD.D and FSGNJ.D bits and the surviving load across four load-use and wrong-path cases. Cocotb drives fall-through predictions and requires a decoded FLD squash for both the branch and JAL on every boot. |
| `exec_latency_probe/` | Straight-line dependent and independent MUL, MULW, FADD.D, FMUL.D and FMADD.D sequences with arithmetic checks and named ranges for cycle tracing; the explicit `exec_latency_probe` target runs finite normal inputs, and `exec_latency_short` selects zero, infinity, NaN and cancellation chains |
| `fpu_test/` | Subnormals, fused multiply-add, rounding, XLEN conversion results, signaling NaNs and all five exception flags in isolation and across operations |
| `fsbl/` | Stage-2 VCU118 flash bootloader. Polls DDR4 calibration and ECC scrub, flushes the DDR address probes before verifying them, and loads OpenSBI, U-Boot and device-tree payloads from SPI NOR flash into DRAM |
| `freertos_demo/` | FreeRTOS V11.3.2 integer-only LP64 tasks passing data through a queue and sharing the UART under a mutex, while worker tasks increment one counter with `amoadd.w` and the 1 ms tick time-slices them; a tick inside a critical section must defer its task switch |
| `vec_state_test/` | Vector reset state, VLEN and vector configuration reset values, `vstart` width, `vxrm`/`vxsat`/`vcsr` aliasing, VS and SD updates, read-only CSR write traps, and vector memory legality and faults, including vill, low-BRAM alignment, single and paired whole-register data and guard words, and unmapped accesses. The program clears VS through `mstatus` and `sstatus`, checks precise traps for vector CSR forms and vector instructions from M, S and U, and checks state after re-enabling VS. `VEC_VLEN=0` checks a core without the vector unit. |
| `vec_cfg_recovery_test/` | A surviving `vsetvli` and a squashed `vsetvl` across ROB wrap under CDB contention. The bench checks placement and a fall-through prediction. The program checks the result, consumer, preserved destination and vector CSRs. |
| `vec_vsetvl_test/` | `vsetvli`, `vsetivli` and `vsetvl` across VLEN 128, 256 and 512 check `rd`, `vl`, `vtype` and `vstart` against a reference model. Cocotb verifies each back-to-back result and immediate dispatch while x19 awaits retirement. At VLEN 256 it checks an ordered checksum of grants across all policies, including both sides of the upper AVL boundary. The program checks `vl`-preserving forms, VS Dirty, VS-Off and reserved-opcode traps, and reserved immediate bits that set vill. The default vector runs exercise the upper Zvvm state when matrix support is enabled. The state-only VLEN 128 and 256 cases also check traps for disabled instruction groups. |
| `vec_arith_test/` | Single-width vector integer arithmetic, logical, shift, min/max, compare, mask-scalar (`vmv.x.s`, `vcpop.m`, `vfirst.m`) and Zvbb instructions checked by algebraic identities |
| `vec_csr_order_test/` | CSR reads, write-after-write clears, rounding-mode snapshots, and status-bit updates ordered against queued vector work. Checks final-element saturation at VLMAX, including trap entry and branch recovery, and NX from the last active element of a masked narrowing conversion. |
| `vec_order_test/` | Vector stores followed by instruction fences, translation fences, and the SoC DMA START doorbell; concurrent DMA copies and vector loads/stores on shared and separate lines, including DMA reads started on cold sectors before a younger vector store. Checks ordered indexed and reverse-stride loads and stores in BRAM and DDR, including masked segments and restart at a page fault |
| `vec_mem_test/` | Unit-stride, whole-register and mask vector loads and stores across `VLEN` 128, 256 and 512 in cached DDR: all widths and legal EMULs across sector, line and page boundaries, masking, `vstart`, tail undisturbed, zero-active pointers, `mstatus.VS`, head legality, ordering after older scalar stores, holds on younger overlapping scalar loads and stores, and fence/atomic waits, Zicbom/Zicboz, Sv39 `MPRV` faults and demand-paging resumption, speculative squashes, misaligned scalar interleaving, and timer interrupts. Masked aligned 16 B and 32 B loads check active, inactive and tail elements, including the upper half of a sector. At VLEN 256, Bare checks cover `x0` stride, narrow index extension, and segments at the BRAM boundary. |
| `vec_crypto_exec_test/` | Known register images for AES encrypt and decrypt rounds, all 32 immediate encodings of both AES key schedules, SHA-256 and SHA-512, GHASH, GMUL and carry-less multiply. Checks restart, precise traps for unsupported SM3 and SM4 forms, group capacity, VS Off and FS independence at each vector length. Register images use cached DDR in both linker layouts. |
| `vec_crypto_irq_test/` | Machine-timer interrupts swept one cycle at a time across vector crypto ROB-head service and post-retirement execution. A separate slot 6 sweep in `grant.c` checks SHA-512 and GHASH under two-lane contention and tag reuse. |
| `vec_device_shield_test/` | A FIFO0 push and pop each retire once at the ROB head while the vector issue queue is full. Each phase arms a timer in the warmed instruction sequence that queues seven dependent divides. The program checks `mepc` at the branch immediately after the FIFO access and checks every quotient element. Cocotb checks queue pressure at access and handler retirement |
| `vec_mem_reserved_forms_test/` | Exhaustive legality check over all 8,192 unit-stride-class (`mop = 00`) vector load and store encodings (all 32 `lumop`/`sumop`, 8 `nf`, both `mew`, four vector widths, both `vm`) against 470 defined combinations with tiles and 214 without them, all 256 whole-register alignments across `v0..v31` under `vill = 1`, and state-preservation checks (`vstart`, `mstatus.VS`, memory and destination registers unchanged) for every reserved class beside legal transfers |
| `vec_mem_source_eew_test/` | Vector loads and stores that would read one register at two element widths (a masked form's data or index group containing `v0`, an indexed store's data overlapping its index at a different EEW) raise illegal-instruction traps with memory and the destination unchanged; legal neighbors execute |
| `vec_page_reuse_test/` | Translated strided, indexed and segment vector loads and stores sharing up to four page translations across instructions. Cases include a fifth fill during a split element, a page per element and every index width, a 2 MiB leaf, an invalid PTE made valid by a store without a fence and retried from `vstart`, a lost write permission, elements alternating with an Svpbmt NC page, and the canonical boundary, checked through scalar accesses. Prints cycle counts of warm same-page forms in Sv39 and Bare. At VLEN 256, S-mode loads check data, fault CSRs and `vstart` at the low canonical boundary. |
| `vec_stride_test/` | Strided vector loads and stores across `VLEN` 128, 256 and 512: every element width and EMUL with positive, negative, zero, misaligned and page-sized strides, masks, `vstart` and tail elements, faults part-way through with `vstart`, `mtval` and resumption, scalar accesses on element addresses on both sides, pointer masking, illegal forms, timer interrupts during long element runs, and unmasked 32-bit loads with a stride of 8 bytes |
| `vec_index_test/` | Indexed vector loads and stores, ordered and unordered: data SEW 8 to 64 with every legal index width, reversed, scattered, page-crossing and repeated offsets, masks and `vstart`, the permitted and reserved overlaps of the destination and the index group, faults part-way through with resumption, scalar ordering, pointer masking, illegal forms, and timer interrupts, also during a gather into its own index group |
| `vec_segment_test/` | Segment loads and stores with unit-stride, strided and indexed addressing: NF 2 to 8 at every EEW, single- and multi-register fields, segments across page boundaries, masks and `vstart`, faults reported before any field of the faulting segment with resumption, and the reserved field-group layouts |
| `vec_ff_test/` | Fault-only-first loads against a mapped page followed by an unmapped one: a fault on element k > 0 sets `vl` to k without a trap, a fault on element 0 traps and keeps `vl`, `vstart` = k loads nothing and sets `vl` to k, masked-off elements on the unmapped page keep `vl`, segment forms, and readers of `vl` right behind the trimming load. Checks all bytes of v8 through v15 across m8 register boundaries at the configured `VEC_VLEN` |
| `vec_bf16_test/` | Raw scalar and vector BF16 conversions and widening fused MAC. Checks boxing, precise illegal-instruction traps, restart, inactive bytes, high and low overlap and accrued flags under independent build switches. With widening MAC it varies masks, lengths, restart positions, rounding and inputs across eight sequences with interleaved loads and stores. After passing, it prints the three verified BF16 switches as a `BF16 ISA` line. The vector cases read `vlenb` and accept VLEN 256 or 512. At any other width the program reports the mismatch and stops before them. |
| `vec_fp_test/` | Floating-point arithmetic, fused, compare, min/max, sign-injection, classify, estimate, merge, move, slide, conversion and reduction forms at SEW 16, 32 and 64 through the committed engine, with register images read through scalar moves and `fflags` checked after each instruction. Covers f-register scalar dependencies and discarded consumers, bounded softmax and layer-normalization numerical cases, compares writing their own `v0` mask, `vfmv.f.s` boxing, precise insert restart traps, active-only flags and their order, VS dirtying, FS updates from raised vector flags and `vfmv.f.s`, scalar FP CSR reads that preserve Initial or Clean and writes that set Dirty, and traps for FS or VS Off, reserved dynamic `frm` and unary encodings, widths and geometry. Checks that raising an already-sticky NV dirties Clean FS and that exact addition preserves Clean FS and NV. Inputs vary within each register to expose skipped operations. `VEC_VLEN` selects 128, 256 or 512. |
| `vec_dot4_test/` | Packed byte dot vv and vx forms, scalar oracle, register overlap, seeded operands and masks, m8 instruction-boundary timer interrupts, explicit `vstart` resume and precise traps. The timer distance at which an interrupt gets past the dot differs between memories and builds, so each run finds it by a bounded search, sweeps the distances around it, and fails if it finds none. Set `FROST_DOT4_TEST_SEED` at build time to vary the input. Use `MEM_CONFIG=ddr` for the whole-register sweep. Build with `-DDOT_DISABLED=1` to check a core compiled with `FROST_VECTOR_DOT4=0` |
| `vec_integer_test/` | 149 integer, fixed-point, mask and permutation forms through the committed engine with register images read through scalar moves. Inputs vary within each register to expose skipped operations. `VEC_VLEN` selects 128, 256 or 512 |
| `vec_vtype_handoff_test/` | Register-form `vsetvl` immediately followed by `vadd.vv` from reset `vill`, checking every 64-bit sum at VLEN 128, 256 and 512 |
| `vec_vstart_irq_test/` | Machine and delegated supervisor timer interrupts mid-run on strided, indexed and segment vector loads and stores, plus fault-only-first loads. Checks cover `vstart` boundary capture, prestart preservation, interrupt latency below half an uninterrupted run, resumption via `mret`/`sret`, fault-only-first trimming, and agreement with synchronous page faults |
| `vec_uncached_test/` | Vector loads and stores to low BRAM, side-effecting MMIO devices (`FIFO0`, `FIFO1`, `MTIME`), and Svpbmt NC/IO pages across all addressing forms: element order, zero duplicate device reads, interleaved scalar-vector MMIO order, wrong-path non-speculation, low-BRAM L0 coherence and LR/SC invalidation, alignment/PMA/permission faults with `vstart`, mixed cached/uncached crossings, and mid-run timer interrupts |
| `vec_uncached_grant_test/` | Buffered scalar low-BRAM stores immediately followed by uncached vector loads and stores across forms and widths (exercising the registered uncached-port grant while buffered writes are in flight in the adapter), plus retiring vector memory operations immediately followed by scalar misaligned cached-DDR accesses |
| `vec_vstart_reload_test/` | Configuration and vstart writes followed by masked/unmasked loads/stores and arithmetic, including delayed reload, restart values 1 and vl-1, and surviving and discarded load clears across branch recovery |
| `vec_source_eew_test/` | Precise traps for masked v0 data sources, mixed-width accumulators and reserved FP broadcasts, with destination, `vstart` and `mstatus.VS` preservation |
| `vec_alloc_fault_test/` | Allocation-fault traps for `VARITH`, `VARITH_C`, `VARITH_F`, `VTOX` (`vmv.x.s`, `vcpop.m`, `vfirst.m`) and `VTOF` (`vfmv.f.s`), checking exact `mcause`, `mtval`, `mepc` and `vstart`. With older divides filling the vector issue queue, the program checks trap state and preserved results for `.vf` forms fed by a scalar divide, plus legal slide and compare controls. `VEC_VLEN` selects 128, 256 or 512. |
| `vec_common/` | Shared by the vector bring-up programs below: the check and trap-recording helpers in `vec_test.h` (UART output on FROST, HTIF console on Spike with `-DVT_SPIKE`), and the Spike start-up, linker script and makefile in `spike/` |
| `vec_smoke/` | `vsetvli`, `vsetivli` and `vsetvl` for every SEW and LMUL, reserved `vtype` setting `vill`, `vstart`, `vxrm`, `vxsat` and `vcsr`, `mstatus.VS` states, and traps confined to read-only writes and a VS-Off operation. Legal reconfiguration checks `vstart`, `vl`, `vtype` and the destination |
| `vec_ldst/` | Unit-stride, mask, whole-register, strided, indexed and segment loads and stores, fault-only-first, masked forms, and precise faults reporting `vstart` and `mtval` |
| [`vec_libc/`](apps/vec_libc/) | Test the vector library with page boundaries, unaligned pointers and overlapping moves. Compare complete calls with scalar code. |
| `vec_string/` | Vector `memcpy`, `memmove`, `memset`, `memcmp`, `strlen`, `strchr` and `strcpy`, including strings at the end of a mapped page. `-DVT_QUICK` steps the main copy, fill and string loops by 7. The page-end string loop goes up to 200, move and compare use their own length schedules, and directed boundary cases extend to 513 bytes. |
| `vec_string_sweep/` | String-correctness sweep using the shared `vec_string` routines, partitioned for regular CI. Includes every early offset through 80, seven fill values and 63-, 64- and 65-byte `memmove` calls at 21 displacements. |
| `vec_dot_int/` | int8, uint8, mixed-sign, int16, int32 and full-width int64 dot products, including widening and tail-undisturbed methods. Both 64-element int64 methods combine a vector reduction with two scalar sums. |
| [`vec_f32/`](apps/vec_f32/) | Check ordered FP32 reductions and fused AXPY against scalar operations in all rounding modes. Measure warmed calls at eight lengths. |
| `vec_dot_fp/` | Bit-exact float32 and float64 dot products against a scalar model and fixed signatures, including partial ordered strips and banked float64 loads. Grouped float16 dot products use an integer fused-rounding reference for Zvfh or conversions only with `-DVT_NO_ZVFH`. |
| `vec_crypto/` | AES-128 and AES-256 key schedule, encryption and decryption, AES-GCM, and a SHA-256 block, against published answers and a scalar implementation |
| `vec_zvbb/` | Zvbb and Zvbc: `vandn`, rotates, bit and byte reversal, count leading and trailing zeros, population count, `vwsll`, and carry-less multiply |
| `vec_tile_lsu_test/` | Zvvm tile loads and stores, including transpose, masking, address translation, fault and timer restart. Uses DDR and uncached BRAM. |
| `vec_matrix_test/` | The matrix test checks the available integer and BF16 products, register groups, tails, illegal instructions, BF16 rounding and flag ordering, and timer interrupts. The m2 trap checks compare all 32 vector registers and the floating-point state. Set `FROST_MATRIX_TEST_SEED` at build time to vary the input. The standalone default is VLEN 256. Managed builds set the width and the program checks it at startup. |
| `vec_matrix_bench/` | Checked int4, int8 and BF16 matrix products, packed dots and widening multiply-adds at VLEN 128 and 256. Use `FROST_MATRIX_COMPARE=rvv` for ordinary integer vector kernels. See [simulated throughput](../hw/rtl/cpu_and_mem/cpu/vector/README.md#simulated-matrix-throughput) |
| `vec_util_matrix/` | [Vector HPM utilization](apps/vec_util_matrix/README.md) at VLEN 256 and 512, with shared bare-metal and Linux kernels and exact integer grading |
| `vec_perf_bench/` | [Vector/scalar performance suite](apps/vec_perf_bench/README.md): memory and strings, integer and FP dots, reductions, axpy, GEMV/GEMM, small-model inference and crypto, plus the original engine instruction probes, at VLEN 128/256/512 in cached DDR |
| `vec_perf_bench_shapes/` | FP32 GEMM and softmax methods checked against scalar reference results and compared by cycle count at VLEN 128, 256 and 512. |
| `vec_stream_bench/` | Streaming vector memory benchmark in cached DDR: 256- and 4096-byte copies at `m1` (one register, and two registers per iteration), `m4` and `m8`, and 64- and 1024-element i32 add strips (two loads, an add and a store per strip), each timed after a warming run against a scalar loop. The interval has no completion fence; every destination byte is checked after the final counter read |
| `vec_dot4_q4_bench/` | Packed 4-bit matrix-vector kernels at VLEN 256 and 512. The benchmark checks every FP32 word, the FP flags and the vector CSRs against a scalar reference for one to four blocks of 32 columns in all five rounding modes. It times two matrices. [`FROST_Q4_KERNEL`](#packed-4-bit-kernels) selects the kernel to time |
| `vec_dot_macs/` | [Useful MACs per cycle](#useful-macs-per-cycle) for Q4_0 and Q8_0 matrix-vector and matrix-matrix products at VLEN 256 and 512 |
| `vec_dot_rows/` | [Short row groups](#short-row-groups) for Q4_0 and Q8_0 with widening multiplies and packed dots across rows or across blocks |
| `vec_pack_q8/` | [Packing four inputs](#packing-four-inputs) into interleaved signed bytes with FP16 scales |
| `vec_dot_stream/` | [Streaming packed weights](#streaming-packed-weights) across 32-row tiles and reusing weights for two or four inputs |
| `vec_decode/` | [Attention and vector reductions](#attention-and-vector-reductions) with FP16 and FP32 inputs and per-stage cycle counts |
| `vector_memory_probe/` | Native simulation of reads, copies, mixed traffic and scalar pointer tours at VLEN 256 and 512 with the DDR image seeded by capture_vector_memory.py. |
| `fs_off_test/` | F, D, Zfh and Zfa instructions with `mstatus.FS` Off: illegal-instruction ahead of access and misaligned faults, no device read by a trapping FP load, and `mstatus.FS` writes, through `mstatus` or `sstatus`, that apply from the next instruction, including retention of a NaN payload and `fcsr` through Off and Initial. Checks FP dirty state for every half-precision instruction, halfword store forwarding, Zcd denials and, with FS enabled, FCLASS.H, reserved half-precision encodings and FCVTMOD rounding controls |
| `full_line_test/` | Full-line cached-DDR stores without fill and overlapping store-queue writes: gapped, unaligned and partial memset and copy streams, stores squashed inside a gathered line by a mispredicted branch or a faulting load, ordering after overlapped stores (store-to-load forwarding, `fence`, `fence.i`, `cbo.clean`/`flush`/`inval`/`zero`, LR/SC), and DMA reads and writes racing the no-fill window |
| `hello_world/` | Prints a numbered greeting and the cycle-count delta once a second by default. The opt-in periodic simulation uses a shorter period. This is the initial BRAM program (VCU118 boots `bootrom`) |
| `ifread_test/` | Cached-DDR instruction refills and translation-invalidating recovery under Sv39 |
| `instret_test/` | `minstret` counts NOPs, `mret`, `fence.i`, `sfence.vma`, a timer-ended `wfi`, and timer takes across a device load; 96 WFI deadlines and 48 device-load deadlines at four padding phases cover AXI latency, with each take's count equal to the instructions before `mepc` |
| `irq_mie_window/` | A single `csrsi`/`csrci` pulse with MTIP pending must take exactly one timer trap with MPIE set and `mepc` at the clear |
| `irq_take_hold_test/` | Machine timer interrupts taken within 500 ticks in device store loops and across LR/SC on uncached BRAM. Requires a take at the SC, its failure after return, and one increment on retry. Also checks LR/SC and AMO in read-cached BRAM. |
| `irq_take_latency/` | Delegated STI, LCOFI and SEI take latency in S-mode across device, atomic, fence, SIE-toggle, DDR-miss and WFI loops. Ordinary patterns allow 200 cycles in BRAM or `200 + max(0, R - 80)` in DDR, where `R = latency + jitter + (reorder ? 7 : 0)` covers one pending instruction fill. Chase and mixed each have 100-cycle caps. The store stream allows `ceil(1.4 * M)` for a monotone upper envelope `M`: maxima across startup seeds and lower latency, jitter and reorder settings, followed by an upper hull in latency to bridge phase dips. It retains L2 prefetch overlap (eight lines ahead, three requests in flight). The measured fill-slowdown detection floor is 175 extra cycles per DDR read or more at all three DDR control corners (80/0/1, 154/0/1, 160/31/1), at least 2% above the cap for all three control seeds; see [test limits](../tests/README.md) |
| `isa_test/` | Self-checks for RV64IMAFDCB, Zicsr, Zicntr, Zifencei, Zicond, Zbc, Zbkb, Zbkc, Zbkx, and Zihintpause, plus M-mode CSR readbacks, masked `mip.MSIP` transitions and traps |
| `itlb_test/` | Sv39 instruction translation in S- and U-mode: superpages, page-crossing instructions, fetch faults, `sfence.vma` and `satp` changes. Set `L1I_TEST_BYTES` to size the code that evicts a stub from the L1I. Command-line `EXTRA_CFLAGS` add compiler options alongside this setting. |
| `jal_target_seam/` | A 4-byte `jal` entered as a taken-branch target at dword offset 4; needs the cached fetch path (`FROST_COCOTB_MEM_CONFIG=ddr`) |
| `linux_boot/` | Debian's riscv64 kernel, OpenSBI, and a Buildroot initramfs, packed for loading; see the [Linux guide](../linux/README.md) |
| `linux_clksrc_faithful/` | An M-mode Linux kernel's CLINT timer sequence (MTIE, then an RV32-style torn `mtimecmp` write; handler re-arm) under DDR traffic, idling in `wfi` with interrupts enabled |
| `linux_irq_active_ddr_test/` | Timer interrupts landing in active DDR code with a Linux-style trap frame; `ra` must stay valid |
| `linux_irq_ddr_test/` | Linux-style timer interrupt path from `wfi` idle, with code, data, and stack in DDR |
| `linux_irq_find_next_slot_test/` | Timer interrupts swept across a `_find_next_bit`-shaped loop whose saved-`ra` slot is poisoned |
| `linux_irq_stack_slot_test/` | A timer interrupt inside a callee whose saved-`ra` stack slot was poisoned beforehand |
| `l1i_set_test/` | Fill, hit, patch and clear every L1I set. Check residence, five lines in one upper set, an Sv39 page crossing and two virtual addresses for the same physical line. `L1I_TEST_BYTES` selects 16384 (default), 32768 (VCU118) or 65536 (X3). Command-line `EXTRA_CFLAGS` add options alongside this setting. X3 uses a 48 KiB footprint and 16 KiB conflict stride. It also reads a fourth region twice, which at 32 and 64 KiB checks the data of the fourth way. |
| `l2_capacity_chase/` | Dependent-load cycles over checked random cycles of 64-byte lines. `L2CC_SIZES_KIB` selects 1 to 16384 KiB working sets (default 1024, 3072, 4096, 5120). The local `l2_capacity_chase` measurement uses all four defaults in order. CI checks short rings with a 4 MiB L2 and counts retired pointer loads and ring DDR reads below and above a reduced L2 capacity on each boot |
| `ldlat_probe/` | Load-to-use cycles of dependent-load rings with translation off and under Sv39 over 1, 2, 4 and 16 pages: one node per page at distinct or equal page offsets, and random 64-byte lines (the 16-page random ring spans 64 KiB, within the default 128 KiB L1D); with `-DLDLAT_LIMITS` (its CI entry) each ring must meet its cycle limit (L0 hit 3.1, L1D hit 9.1, plus one cycle for every Sv39 case at every page count) |
| `lq_stale_slot_probe/` | Cached-load results must reach the right load across two partial flushes and ROB-tag reuse, with slow, reordered DDR responses; eviction aliases preserve the hashed set and follow `FROST_L2_CACHE_BYTES` (2 MiB by default, 4 MiB on VCU118) |
| `mem_divergence_probe/` | Cold versus warm reads of cached DDR (both dword halves, 64-bit reads, store forwarding) |
| `x3_ecc_capture_order/` | BRAM UART partner for [X3 ECC injection](../fpga/ddr_ecc/README.md) with corrected-data checks, precise read faults and per-poll capture checks. For designs without RVY |
| `memerr_readback/` | The memory error unit on the X3: the ECC reader is active and polling, and a DDR write and readback twice the L2's size reports no error |
| `memerr_test/` | The memory error unit in simulation: DDR error responses injected by the model and ECC reports from the bench reach its counters, addresses, and APLIC interrupt; a refused load reaches its fault once the handler has masked the interrupt that preempts it; dependent conflict reads after FENCE.I evict the fatal-writeback line |
| [`x3_ue_each_ddr_read/`](apps/x3_ue_each_ddr_read/README.md) | X3 DDR response check for two uncorrectable demand reads and a corrected read, with firmware trap and counter checks |
| `memory_test/` | Arena allocator and `malloc`/`free`/`calloc`/`realloc`, including a full neighbor canary after coalescing and byte preservation across successful and failed growth |
| `misaligned_test/` | Misaligned loads and stores in cached DDR checked byte by byte (all sizes, FP and compressed forms, across doubleword, sector, line and page boundaries), a load to and a store of `x0`, the `minstret` count, the address-misaligned trap in low BRAM, Sv39 page crossings and lower-, upper- and both-page faults through MPRV and in S and U modes (with non-adjacent physical frames, direct and delegated traps, `SUM`, `MXR` and global leaves in S and U modes), and accesses under timer interrupts at varying phases; needs `MISALIGNED_HW` |
| `mmu_reach/` | Sv39 TLB capacity, page-walk depth, and address-space switch latency loops |
| `mmu_resident/` | Sv39 timing of 4 KiB working sets that fit the DTLB, before and after superpage traffic pushes them out of it: a 32 KiB pointer chase, and a patrol-style scan through a superpage that stores each word it reads to a 4 KiB stack page |
| `mret_drain_deadlock/` | Counts 16 returns to the programmed `mepc` and checks four cached-DDR words. The simulator requires a committed store drain wait at the head of the ROB. |
| `mret_timer_resume_test/` | A timer pending as `mret` drops to U-mode must save the U-mode entry point in `mepc` |
| `mtimer_stress/` | Sweeps machine timer interrupts across a 20,000-iteration memory/ALU loop. Checks `mcause`, delivery in the first and last quarters, loop progress and the accumulator within 2,000,000 simulation cycles. |
| `nic_bench/` | Full-duplex NIC loopback throughput benchmark for external loopback cables or transceiver loopback modules |
| `nic_dma_stress/` | Two rounds of 15 queued 1518- and 64-byte NIC loopback frames per mode, each overlapping a 4 KiB DMA copy, in plain and burst modes; requires DMA busy at the first RX completion, checks every frame byte and copied word, and requires zero MAC RX overflow |
| `nic_echo/` | Interrupt-driven Ethernet echo; needs a link partner, which the simulation bench provides |
| `nic_cmo_loopback/` | NIC loopback while the CPU cleans the same packet blocks, with frame data, receive guards and descriptor checks |
| `nic_loopback/` | NIC loopback with a 16-byte guard before each receive buffer and a 32-byte guard after the padded frame, descriptor rings, interrupts, filtering and reset during traffic |
| `nic_rate/` | Simulation TX rate benchmark running the rate cases of `nic_sg_loopback` with cold buffers |
| `nic_sg_loopback/` | Scatter-gather and offload NIC loopback test comparing every received byte over MAC or PMA loopback with fixed DDR rings |
| `node_reuse_test/` | Slab-like reuse of sixteen 256-byte cached-DDR nodes with distinct physical tags and matching hashed L2 sets, mixing `memset`, `memcpy`, `cbo.zero`, and partial stores, checking sampled readbacks (`+0x80` free pointers, 0-11 destination words per copy, and random 8-word load passes) and a final full scan of all nodes against a shadow copy |
| `ns16550_irq_console_test/` | Console output written one byte per machine external interrupt, with exact APLIC claims, IER readback, and a complete serial transcript checked in simulation |
| `ns16550_test/` | Linux 8250 initialization, register readback, LSR.THRE and LSR.TEMT timing, and the banner and verdict decoded at the serial pin |
| `odd_halfword_pred_test/` | Pinned-alignment odd-halfword 32-bit loop branches and `jal ra` calls predicted by slot 1, even jumps to 32-bit odd targets, cache-line- and Sv39-page-spanning calls (with the second page unmapped for an `xtval = P + 2` fault and RAS check, then mapped and retried), overlapping 32-bit instructions across odd BTB entries, and two compressed branches in one 32-bit word that mostly go opposite ways, plus fixed and alternating indirect calls between Sv39 pages with equal low 32 address bits. Case 6 selects targets arithmetically. Case 7 measures the same calls with an alternating conditional branch. |
| `opensbi_smoke/` | OpenSBI boots a bare S-mode payload that checks SBI services, raw PMU event queries, APLIC delegation, exact DBCN console output and misaligned accesses, including half-precision loads and stores. Vector builds also check masked and whole-register emulation in low BRAM (`opensbi_smoke_vector_v256` in local simulation). Uses a fixed layout that ignores `MEM_CONFIG` |
| `pa_dma_test/` | Full-top 64-bit MMIO and coherent DMA to high DDR using `FROST_WIDE_DDR_TEST`. Checks rejection of the raw DDR end and an out-of-width alias, and checks all words in the last usable cache line at 2 through 32 GiB. |
| `pa_nic_mmio_test/` | Full-top wide NIC ring-base MMIO readback. At 2 through 32 GiB, checks rejection of out-of-width writes and updates the RX base with the TX base held fixed. |
| `pa_nic_packet_test/` | Full-top high-DDR NIC descriptors, coherent NIC DMA, and MAC loopback using `FROST_WIDE_DDR_TEST` |
| `pa_vm_fetch_test/` | Sv39 4 KiB instruction fetch with distinct results from the low and last usable DDR pages under `FROST_WIDE_DDR_TEST` |
| `pa_width_test/` | Bare CPU data, atomics and fetch across 1 GiB to 128 GiB DDR apertures. The intermediate CI sweep also requires a load access fault at the raw DDR end (`FROST_PA_CHECK_BOUNDARY`). |
| `packet_parser/` | Parses a FIX message from the MMIO FIFOs, checks all 32 tags in order and the populated fields (including both order IDs, timestamps and prices), and reports parse time in cycles |
| `pause_test/` | The cocotb entry requires profiling counters and checks zero fence-blocked cycles for `pause` and nonzero cycles for seven FENCE encodings. Standalone builds can skip the drain checks when profiling is disabled |
| `pde_return_hazard/` | A return value computed from `s1` just before the epilogue restores `s1` (Linux `pde_subdir_find` shape) |
| `perf_off_test/` | With profiling disabled, `misa.X` is clear and all `mperf*` CSRs read zero. `mperfsel` and `mperfctl` ignore writes. Writes to `mperfcount`, `mperfdata` and `mperfdatah` trap with the exact cause, PC and instruction bits. `cycle` and `instret` keep counting. |
| `ssstateen_test/` | Smstateen/Ssstateen reset and WARL masks, M/S/U access with all CSR write forms, independent state gates, AIA selectors, absent H/high halves and denied-access side effects |
| `imsic_csr_test/` | Smaia and Ssaia select legality, indirect registers, write-intent claims, virtual pending aliases, SEIP read-modify-write with a live interrupt, major-interrupt priority and per-access S/U privilege checks |
| `imsic_msi_test/` | MSI stores in both byte orders, repeated claims with a refreshed lower identity, ignored access sizes, translated accesses, delivery masks, thresholds, WFI and trap claims |
| `imsic_aplic_coexist_test/` | UART and DMA direct delivery at reset and supervisor direct delivery alongside machine MSIs, locked MSI destinations and APLIC forwarding |
| `imsic_collision_test/` | Burst of APLIC MSIs overlapping IMSIC claims and pending-bit clears, checking identity coalescing |
| `aplic_test/` | APLIC direct delivery, both domains, delegation, level claims, thresholds, forced interrupts, machine interrupt entry, and 32-bit access enforcement |
| `pm_test/` | Ssnpm pointer masking for U-mode: `senvcfg.PMM` reads back 00, 10 and 11 and keeps its value on the reserved 01; loads, stores, AMOs, LR/SC and `cbo.zero` through tagged pointers in U and through MPRV for PMLEN 7 and 16, under Sv39 (low and upper-half pages) and Bare, over DDR and BRAM; a store and a load through different tags forward and order; masked faults report the transformed address; signed instruction offsets cross the retained-field boundaries, split accesses check upper-page faults, timer interrupts surround mode changes and interrupt genuine U-mode store loops (simulation also requires an interrupt pending with stores queued at each PMLEN), delegated faults check `stval`, tagged permission faults check read-only and supervisor leaves, actual S-mode accesses stay unmasked, and tagged NC/IO mappings preserve data and report transformed atomic-fault addresses; S, M, MXR and fetch stay unmasked; where `misa.V` is set (the `pm_test_v256` configuration builds with `VEC_VLEN=256` and requires it), tagged `vle64.v`, `vse64.v`, `vlse64.v`, `vluxei32.v` and `vle32ff.v` run in U and with MPRV under Sv39 and Bare: one page and a page boundary through two tags, a fault on the second page or on one element reports `vstart` and the transformed `mtval` (or delegated `stval`), and `vle32ff.v` trims `vl` at the faulting element. Without `misa.V` the vector section is skipped |
| `pma_fault_test/` | Access faults for fetch, load, store, AMO, and LR outside the physical map (including fetch above the low BRAM code region and loads and stores in device-quadrant gaps) and for AMO, LR, and SC to device registers, with exact `mepc` and `mtval`. Offsets with no register inside the device windows read zero and drop stores without reaching a neighbouring register |
| `print_clock_speed/` | Prints the build setting `FPGA_CPU_CLK_FREQ`. The bench checks the exact UART frequency line before the pass marker |
| `probe_zero_twin/` | Sweeps upper-sector loads while the second `cbo.zero` record waits, then checks the full 64-byte block, adjacent guards and the three preceding stores |
| `ptw_bus_fault_test/` | Injects a DDR read error on level-1 and level-0 page tables and checks exact fault cause, VA, and recovery after repair |
| `bus_error_test/` | Uses simulated DDR read errors to check fetch, misaligned and vector page walks, plus L2 prefetch error counters and a subsequent demand fault |
| `ptw_coherence_test/` | Sv39 walks must see page-table stores that have drained but are still dirty in the L1D, without `sfence.vma` |
| `ptw_recovery_test/` | Taken branches and `sfence.vma` discarding speculative page-table walks across varied resolution cycles |
| `raytrace/` | Ray tracer in 64-bit fixed-point arithmetic, the demonstration image's first program (a sunset scene with a glossy red and a glossy blue sphere, in `scene_sunset.inc`, 8 bits a color channel): streams a coarse pass and then each pixel row to the UART and checks the frame's CRC-32 against the value `host_reference.c` computes on the host; `RAYTRACE_SIZE=small` (24x12, the default) or `full` (76x44) |
| `ras_repair_bench/` | Return address stack repair: a mispredicted branch whose wrong path returns and then calls, overwriting the entry the correct path's return needs; the calibrated flush count must stay within 25 cycles above control (`PERF_COUNTERS=1`). Cocotb observes the overwritten slot and checks the saved link, stack pointer and depth on recovery |
| `bpred_probe/` | Front-end prediction probe: mispredictions (`mhpmcounter4`) and cycles for a return or jump in the first fetch packet after a call's redirect, a slot-2 conditional branch, a jump through a table (indirect target predictor) and a branch correlated with the one before it. Each first-packet call phase checks the instruction count for 256 calls and allows at most 32 misses including warmup |
| `mispen_probe/` | Reports cycles, retired instructions and mispredictions for predictable and varying branch, jump, call and return targets, including indirect transfers behind older multiplies. Cocotb checks all 30 rows for cycle and instruction progress and requires more conditional misses with varying outcomes than predictable ones. |
| `pd_itt_slot2/` | A not-taken slot-1 redirect keeps its fall-through with a trained indirect call in the killed second slot. Checks 1,000 calls and every return address. |
| `bpred_trap_pair_test/` | Fetch pairing and branch prediction around `ebreak`, `c.ebreak`, `ecall`, `mret`, `sret`, `dret`, trapping `wfi`, and reserved compressed and 32-bit encodings across both halfword positions, both instruction orders, and ITTAGE and TAGE hits; verifies zero spurious ITLB walks and exact trap metadata. The `satp` writes around each probe clear both BTBs |
| `fefuzz/` | Front-end fuzzer: `fe_gen.py` writes a program for `FE_SEED` (about `FE_TARGET` operations) with conditional branches, direct and indirect calls, jump tables, returns and loops in mixed encodings and alignments, and the signature it must return. The real-program bench checks the seed reported by UART and counts predictor hits, redirects and early recoveries within the generated code on each boot |
| `ras_slot_bench/` | Return prediction with the call and the return in either slot of their fetch bundle, and through chains of 12, 16 and 24 nested calls, checked by flush-recovery cycles (profiling counter 3, which forced return redirects must advance first; `PERF_COUNTERS=1`). The control and the four slot phases (200 pairs each) must total fewer than 50 cycles, and the 12- and 16-call chains (32 passes each) fewer than 16. Each pass of the 24-call chain overwrites eight entries of the 16-entry return stack, so its total must be at least 256, one cycle for each, and below 272 |
| `ras_stress_test/` | Return-address-stack stress: calls mixed with branches, function pointers, a checked memory/call sum and two 50-iteration runs checked against a fixed CRC |
| `ras_test/` | Return-address stack: deep nesting, overflow and underflow, coroutine swaps, compressed returns, and calls at halfword offsets |
| `restore_window_stress/` | Timer interrupts swept across 800 Linux-style M-mode exception returns; none may be taken between `csrci` and `mret`. Simulation allows 3M cycles for cold DDR and restore latency |
| `riscv_tests/` | Upstream riscv-tests ISA suites, built per test with `TEST_SRC` (including the DDR p Svnapot adapter), and benchmarks, built with `Makefile.bench`; also builds the generated riscv-vector-tests for `tests/test_riscv_vector_tests.py --rtl` |
| `riscv_torture/` | Random RV64 programs built with `TEST_SRC`. Committed cases compare registers, floating-point status, and final data with Spike. Paged runs probe a nonidentity Sv39 alias. Use `RVTEST_PASS` or `j _torture_test_end` for explicit success in adapted raw assembly. An `ecall` reports success only with `a7 == 93` and `a0 == 0`. The raw adapter checks section placement, directive names, statement characters and result-word cells before wrapping a program. |
| `rv64_amo_test/` | Doubleword AMOs, LR.D/SC.D and word AMOs on a dword cell, including both operand orders for signed and unsigned min/max with 64-bit readback |
| `rv64_smoke/` | The smallest RV64I program: W-form operations, 6-bit shift amounts, and 64-bit loads and stores |
| `satp_drain_test/` | A store committed just before a `satp` or `mstatus` write must drain before that write retires and flushes the pipeline |
| `sum_toggle_test/` | Checks the cause, PC and virtual address of every SUM and MXR fault, verifies that toggling the live bits preserves resident TLB entries and reports the toggle cost |
| `asid_test/` | S-mode `satp.ASID`, global pages, the SFENCE.VMA forms against resident TLB entries, and immediate `Svvptc` invalid-to-valid leaf PTE stores followed in the next instruction by a data load or instruction fetch under a retry-only handler: two address spaces keep separate entries for one VA, a context switch walks nothing when both are resident, the global page serves every ASID, each SFENCE.VMA form flushes what the privileged spec names, and ASIDLEN is reported the way Linux probes it. A switch also replaces a trained non-return JALR with an ADDI at the same virtual PC. The code-page walk counts include the address-space switch or page invalidation, and each window enters and leaves the code page with SRET, so no indirect jump runs inside it and the indirect-target predictor's power-up contents cannot add a walk. |
| `svinval_test/` | Selective `sinval.vma` forms and batched PTE updates with `sfence.w.inval`/`sfence.inval.ir` on resident DTLB and ITLB entries, ITLB walk counts across fetch restarts and zero-walk checks for resident code pages, `mstatus.TVM` trapping `sinval.vma` while leaving the two fence forms legal, U-mode traps, and reserved register fields |
| `served_window_resteer/` | A BTB-predicted loop branch to an upper-half target; `served_window_resteer_fetch_fuzz` uses uncached Normal fetches and requires AXI fuzz delays and predicted-target waits on each reset run, with count/sum checks across 2,000 iterations. The IF-stage unit bench explicitly checks stale-window rejection and retry |
| `slot2_fault_test/` | A fetch fault on the second instruction of a fetch pair, one whose bytes encode a NOP included, must trap at that instruction with exact `mepc` and `mtval` |
| `slot2_tage_bench/` | History-correlated conditional branch in the second bundle slot with 3:1 taken and 3:1 not-taken 4-step periods, checked against retired branches and misses in both directions. Forced return redirects must advance `mhpmcounter4` before the low-miss phases |
| `smc_fencei_test/` | Self-modifying code with `fence.i` across store-to-fence gaps, warm and cold L1D, and tight loops |
| `smc_predict_test/` | A `ret`, a direct jump, a non-return indirect jump and an always-taken `beq`, each trained and then rewritten as an `addi`, must not follow their old predictions after `fence.i`. The driver runs from low BRAM by default and places its rewritten target buffer in cached DDR (requires a DDR-enabled target). |
| `smc_stale_test/` | Rewritten code that is dirty in the L1D over an older L2 copy runs after `fence.i` |
| `smc_torture/` | Random code mutation under trained predictors: leaf functions in DDR are trained, then patched in place or regenerated in a new layout, and after each `fence.i` an interpreter checks them; `-DSMC_SEED=<n>` varies the stream |
| `smode_test/` | S-mode: delegation, `sret`, TSR/TVM/TW in M and S, `fence.i` in S and U, supervisor CSRs, counter permissions, CSR existence (including all six CSR forms for all ten absent trigger and context CSRs in M, S and U), writable machine HPM counter 3, zero-only counter 31, user-alias permissions, and interrupts |
| `spanning_test/` | 32-bit instructions that straddle a fetch-word boundary |
| `split_fetch_stall_test/` | S-mode loops that cross from the last word of one page into the next, with one page in low BRAM and the other in cached DDR, in both directions. The fetch queue is full at the crossing for a swept number of instructions, and each loop must end with exact counts |
| `sprintf_test/` | 344 `sprintf` and `snprintf` checks for output, return values, truncation, buffer guards and `%n` stores. Some floating-point checks allow one character to differ by one. The simulation budget is 2 million cycles. |
| `sstc_test/` | Sstc: `menvcfg.STCE`, `stimecmp` access rules, and an S-mode timer interrupt through `stimecmp`; also the writable `menvcfg` and `senvcfg` bits |
| `hpm_perf_event_test/` | Profiling events on `mhpmcounter3`-`10`: codes `0x100 + index` match the profiling counters over a region with `PERF_COUNTERS=1`, MINH filters them, non-selectable codes read zero, and without the counters they read zero and count nothing |
| `sscofpmf_test/` | Sscofpmf: `mhpmevent` OF/MINH/SINH/UINH fields, OF and `mip.LCOFIP` on a counter wrap, LCOFI taken in M and delegated to S, `scountovf` filtering by `mcounteren`, per-privilege counting of instructions and cycles, pending-clear races through `mip` and delegated `sip`, and interrupt priority after enabling a pending SSI through `mie`/`sie` |
| `sstvala_fault_test/` | Sstvala for access faults from failed bus responses (the registry makes one DDR line answer SLVERR): doubleword, word and byte loads, LR and AMOs, misaligned loads the misaligned-access engine splits, a fetch from the line and an instruction whose second halfword starts it, in M, S and U, delegated and not, bare and through Sv39 where the virtual address differs from the physical one, each with exact cause, `xepc` and `mtval` or `stval`. The bench supplies the expected `MISALIGNED_HW` setting. Including the probe, 34 cases must run with the engine and 28 without it |
| `sstvala_test/` | Sstvala: every illegal-instruction source in M, S and U, delegated and not, writes the faulting instruction's bits to `mtval` or `stval` (a compressed instruction's 16 bits zero-extended), including an instruction second in its fetch pair, one across a line or page boundary, and one reached after a mispredicted branch |
| `store_fill_bench/` | Cycles, `mhpmcounter7` L1D permission misses, and `mhpmcounter8` store-queue-full stall cycles to write 64 KiB of cold and L2-resident cached DDR with `memset` (`sd` and `sw`), 48-byte partial-line, `memcpy` (`8x ld` then `8x sd`), interleaved-load `memcpy_ld`, and `cbo.zero` streams, checking written bytes and known backgrounds afterwards; prints one `FROST_STORE_BENCH` line per pass. Cycles include the kernel's final store-draining fence. L2 preparation reads each 32 KiB slice of a 256 KiB eviction area twice, promoting the eviction lines through reuse despite bimodal insertion and preserving the target in L2; copy sources are warmed separately. All preparation stays outside the cycle interval. The cocotb test enables `STORE_BENCH_CHECK_RESIDENCY` and profiling counters: a shuffled target probe requires at least 95% L1D misses and 95% L2 hits before each L2 pass, then repeats eviction before the measured kernel |
| `strings_test/` | `string.h`, `ctype.h`, and `stdlib.h` functions, plus `memcpy` and `memset` at block-edge lengths and every source/destination offset 0 to 7 with guard bytes (`tests/test_libc_memcpy.py` runs the same checks under Spike for every length 0 to 80 and for 1,048,113) |
| `svnapot_test/` | Svnapot: S/U loads, stores and AMOs across a 64 KiB range; measured second-level TLB residency; all reserved level-0 N encodings, superpages and pointers; per-page remap; Svade and RSW preservation; split loads, stores and fetch across 4 KiB and 64 KiB boundaries with upper-page trap values; NC/IO NAPOT aliases |
| `svpbmt_test/` | Svpbmt: PBMTE and reserved PTE faults, NC and IO coherence and mixed-view ordering, U-mode data access, 4 KiB/2 MiB/1 GiB leaves, atomic/zero/fetch access faults, TLB attribute retention, alias PMA protection, and `sfence.vma` after clearing PBMTE. The `svpbmt_test_2g` variant runs at 2 GiB, whose alias is above 4 GiB, and checks NC and IO pages of each size over both ends of DDR (below the capability tag table of an RVY design, where a 1 GiB NC or IO leaf that reaches the table is refused), PMA overrides, refused leaves, page-permission precedence and device PBMT; `svpbmt_bus_error` injects alias read and write errors and checks the original virtual address in the trap value. |
| `svpbmt_cmo_test/` | Zicbom through Svpbmt: `cbo.inval`, `cbo.clean` and `cbo.flush` executed through a cacheable, an NC and an IO mapping of a DDR line whose cacheable copy is dirty retire without a trap; all three write the dirty line back to DDR before completing (each CBO's window is checked against the DDR model) and keep the data in every view, and `CBIE` reads back `11` when written with `11` (`EXPECT_CBIE` defaults to 3 in the ordinary, purecap and hybrid builds); an IO store followed by a CBO reaches the next cacheable load after all three operations; NC and IO stores (store and reload through the same mapping) and a finished coherent DMA write each survive `fence`, `cbo.inval`, `fence` and reload while writing back to DDR. Each opcode also precedes a load with no intervening fence across all nine pairs of PMA, NC and IO mappings; nine hashed-set eviction windows check the marked DDR word, strobes, address, response and all eight words after reload |
| `sysreset_test/` | Invalid keys, byte writes and neighbouring writes leave the core running; word and halfword reset requests each restart the program, reset `mscratch` and both halves of `mtimecmp`, and preserve its BRAM marker across reset; every image load clears the marker |
| `tick_torture/` | CLINT timer re-arming and lost-tick detection under DDR traffic, with a required timer wake past `wfi` and an independent check of the DDR reduction |
| `timer_replay_test/` | Timer interrupts overlapping coherent DMA load replay while committed stores drain |
| `tomasulo_perf/` | IPC of dependent and independent integer and FP instruction chains, and of a load/AMO loop; `-DTOMASULO_PERF_ENABLE_PROFILE=1` adds profiling-counter reports and fails the run unless the head-load counter split adds up and the reserved counters read 0. Simulation allows 750,000 cycles for all 14 benchmarks and reports |
| `tomasulo_test/` | RAW/WAR/WAW hazards, register renaming and out-of-order execution with full-width integer results, exact FP64 bits and exception flags |
| `trap_s2l_fwd/` | A counter a timer handler stores to cached DDR must be visible to later loads (Linux `handle_exception` pattern) |
| `uart_burst/` | Back-to-back UART stores into an idle transmitter. The bench requires exactly the same fixed 23 bytes on the write port and serial TX after drain |
| `uart_echo/` | Interactive UART receive demo with `echo`, `hex`, and `count` commands |
| `umode_test/` | Checks privilege, cause, PC and trap value for U-mode `ecall`, timer preemption, illegal CSR and `mret` access, and `mcounteren` gating |
| `vm_test/` | Sv39 data translation through MPRV: page sizes, permissions, Svade, malformed PTEs, `sfence.vma`, atomics, MMIO, and precise stores to the same unmapped device address in Bare and Sv39 modes |
| `wfi_drain_mepc_test/` | A timer interrupt at `wfi` while a cached store drains must set `mepc` past the `wfi` |
| `wfi_lost_tick/` | The Linux idle loop (`wfi` with MIE toggling and CLINT re-arm) must not lose timer ticks; a 24..535-cycle deadline sweep covers immediate re-entry and return after AXI handler accesses |
| `wfi_mepc_test/` | Check the machine timer interrupt cause and the next instruction address in `mepc` at `wfi` |
| `wfi_seed_recovery/` | An older WFI holds a direct JAL and its fall-through WFI in the ROB. The bench wakes the older WFI and checks that the interrupt resume PC holds the JAL target while the younger WFI is flushed |
| `walk_past_test/` | Overlapping odd and even instruction starts preserve a non-idempotent successor and its fall-through after BTB training |
| `window_skip_repro/` | After a branch trained taken resolves not-taken, fetch must not skip the fall-through window; all 6,000 calls run with a 4M-cycle simulation budget (8M with fetch-latency fuzzing) |
| `writecount_probe/` | `lr.w` sign extension on both dword halves in the Linux `i_writecount` sequence, with `sc.w` and `amoadd.w` |
| `zawrs_test/` | Zawrs: `wrs.nto`/`wrs.sto` in M, S and U with `mstatus.TW`, LR/SC around `wrs.nto`, and the Linux `__cmpwait` loop |
| `zfh_test/` | Every Zfh arithmetic, comparison, classification and conversion instruction and the Zfa half-precision forms. Results, NaN boxes and flags are compared with literals (special values, subnormals, ties, saturation, malformed boxes and all 32 `fli.h` constants) and with double-precision arithmetic rounded once to half in the five rounding modes. Dependent half, single, double and integer operations run back to back and match the same operations run one at a time |
| `zicbop_test/` | Zicbop: `prefetch.i/r/w` (ORI with `rd` = x0) retire with no exception and no state change in M, S and U, on null, device, beyond-DDR, non-canonical, unmapped and supervisor-only addresses |
| `zihpm_test/` | Zihpm: `hpmcounter3`..`31` privilege gating by `mcounteren`/`scounteren` in M, S and U, shadows of `mhpmcounter`, M-only and zero-only counters |
