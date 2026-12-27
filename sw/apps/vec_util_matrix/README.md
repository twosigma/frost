# Vector useful-work matrix

This benchmark runs at VLEN 256 and 512. It requires the vector [HPM events](../../../docs/vector-pmu.md)
and packed dot instructions. Each line in `matrix.def` selects a kernel, a
counter, a reference result and the number of occupied slots in its beats.
The bare-metal and Linux builds assemble the same `kernels.S` with scalar
control code compiled with `-fno-tree-vectorize`.

The expected beat count for arithmetic that uses the whole FP bank depends
on the hardware. The default is four lanes. For a two-lane unit, set
`FROST_VECTOR_FP_LANES=2` for the bare-metal or Linux build. Clean before
switching configurations. When running the simulator, also set
`FROST_VERILATOR_EXTRA_ARGS=-GVECTOR_FP_LANES=2` to select matching hardware.
Division, square root, estimates and conversions use two lanes either way.

At VLEN 512 the default is eight integer multiplier lanes. For a four-lane
configuration set `FROST_VEC_MUL_LANES=4` when building either program and
`FROST_VERILATOR_EXTRA_ARGS=-DFROST_VEC_MUL_LANES=4` in simulation.
The setting affects multiply, packed dot and packed fixed-point beats.
VLEN 256 always uses four multiplier lanes.

## Bare metal

From the repository root run these commands in the FROST image.

```sh
./scripts/frost.py run make -C sw/apps/vec_util_matrix
./scripts/frost.py cocotb vec_util_matrix
```

The DDR image runs the B0 M-mode matrix at VLEN 256 or 512. It reads
`vlenb` to select the full group size, expected HPM beats and memory
strides. The registered simulation uses VLEN 256. For B1, set
`FROST_VEC_UTIL_PAGE=bare`, `4k` or `2m` before either command. The measured
leaf runs in S-mode and returns through ECALL. MINH excludes the M-mode
entry and handler. The Sv39 variants identity-map the first 4 MiB of DDR.
The same physical code and data are used for both page sizes. Pass C
counts page-walker busy cycles, which can be zero after warmup.

The default simulation uses a fixed cached DDR profile and checks 106
cases in one boot. A1 gets 33 trips, except for the four m4 multiply
rows and the m4 dot chain at VLEN 512. These run 65 trips for either
multiplier width to amortize the 16-sector result store. The gate still
charges the full elapsed time. Other tiers get nine trips. The optional
B1 simulation runs only `vle32_m8_warm` for a quick comparison.
Full builds run 257 trips and include a separate 2 MiB streaming load.
The stream runs 256 trips at VLEN 256 or 128 trips at VLEN 512. Its short
control warms the first 32 groups. The stream provides a larger working
set without assuming an empty cache.

## Linux

```sh
./scripts/frost.py run make -C sw/apps/vec_util_matrix linux
```

The toolchain prefix defaults to `riscv64-linux-`. Override `RISCV_PREFIX`
to match the target libc. The dynamic executable and the empty startup
control need the corresponding loader. Use a vector device tree with
the raw event mapping and a kernel permitting per-task user perf events.
For example, on the target run

```sh
taskset -c 0 ./vec_util_matrix_linux_static --mode persistent --alloc mlock
./vec_util_matrix_linux_static --mode syscall --kernel fp32_fma_m8 --pmu passA
time sh -c './vec_util_matrix_linux_dyn --oneshot --pmu none'
time sh -c './vec_util_matrix_empty'
```

- B2 uses a persistent worker. `--alloc malloc` uses aligned heap storage,
  `thp` requests huge pages with `madvise` and `mlock` locks current and
  future mappings. Check the target's mapping sizes when exercising THP.
- B3 adds a pair of wall-time measurements of 256 short calls, first
  alone and then with a non-vDSO `getpid` after each call. The normal
  PMU windows run separately. No live vector result crosses a syscall.
- B4 selects one kernel, defaulting to `int_alu_e32_m4`. With `--pmu none`
  this runs one short call without warmup. Compare wall time for the
  dynamic, static and empty binaries from the same filesystem, then
  repeat locally. Internal `rdtime` readings exclude process startup.

`--kernel NAME` selects one matrix entry. `--pmu` takes `all` (default),
`passA`, `passB`, `passC` or `none`. The last setting checks results without
opening perf events. The driver pins each eight-event group, allocates
constrained selectors first, reads by ID and rejects short, inactive or
multiplexed groups. It counts user cycles only. Convert `rdtime` ticks
using the platform timebase before comparing wall time to CPU cycles.

## Measurement and grading

Each kernel seeds v0, v8, v16 and v24, executes an unrolled train, writes
v24–v31, issues a zero-length vector load, fences and waits four more
instructions. Perf enables the group before the call and disables it
after return. Bare metal uses `mcountinhibit` around the same call. A
one-trip control precedes each long sample. Both runs must pass bitwise
checks on the specified output words or memory positions. Crypto checks
the first 64 bits against the instruction models, including both streams
of the AES/GHASH pair. Poisoning the destination catches missing writes.

| UART record | Fields after the kernel name |
| --- | --- |
| `VECUTIL_CSV` | tier, environment, trips, elapsed cycles, active cycles, useful beats, percent, threshold, largest B count by name, status |
| `VECUTIL_DELTA` | long minus short elapsed cycles, active cycles and useful beats for pass A |
| `VECUTIL_B` | cycles, active, issue, dependency, port, descriptor, memory, executor |
| `VECUTIL_C` | cycles, retired instructions, walk busy, L2 demand misses, L2 prefetch misses, L1D misses, concurrent writes, configuration and trap events |
| `VECUTIL_TIME` | Linux environment, selector in slot 4, trips, elapsed timebase ticks, user cycles |
| `VECUTIL_SYSCALL` | calls, syscall flag, ticks |
| `VECUTIL_ONESHOT` | short-call ticks |

In the full matrix simulation, each graded CSV row immediately follows
three compact records named `DELTA`, `B` and `C`. They omit the repeated
kernel name to keep the transcript inside the 16 KiB transmit FIFO.
The checker requires the complete ordered group and checks the byte budget.

A reads cycles, active cycles, group, product, packed dot, FP, crypto and
load beats. Store rows substitute stores for dots. The load/dot pair
substitutes concurrent writes for crypto and grades dot throughput.
The dot pulse must also appear in the product count. Both windows must
match the instruction geometry, including 32 group beats from seeding
and one store beat per 32 bytes of saved results when those counters
are used.

**Utilization is 100 × payload beats / (elapsed cycles × divisor).**
The numerator removes the seed or result traffic measured by the control.
Elapsed time includes the entire long window, including the loop, seeding,
result store and drain. Subtracting short-window cycles can yield more than
100% when the control incurs an extra miss. The paired differences remain
available separately for studying overhead. Active cycles are a diagnostic.

The divisor is one for full beats. It is two for alternating e8 lanes,
32 useful prefix bits in a 64-bit mask beat at VLEN 256, or 16 useful bytes
of a 32-byte memory beat. One e32 element per memory beat uses a divisor
of eight. Saturating add, narrowing clip, fractional multiply, add with carry
and zero extension count one destination beat per register by default.
Four multiplier lanes at VLEN 512 take two beats per register. Fractional multiply counts product beats on
eight lanes and group beats on four lanes.
Narrowing reads two source registers per destination register. Integer
division counts each collected element. Serial FP operations count each
enabled element launch. Their low
percentages reflect the interval between launches. These ratios do not
measure the fraction of cycles spent inside an iterative unit. Masks,
strides and unroll counts are fixed so partial occupancy is known.

A1 requires `5 × useful ≥ 4 × elapsed × divisor` on B0 and B2 using
unrounded counts. A2 tracks candidates for improvement, B mixes memory
and compute, and C diagnoses individual operations. All tiers require
valid windows, expected counts and correct results. The largest B count
describes an observed condition. It can overlap useful execution and
other conditions. Summing B counts does not partition the elapsed time.
When pass B is omitted the reason is `none`.
