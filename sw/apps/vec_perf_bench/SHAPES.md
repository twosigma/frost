# FP software shape methods

Two FP software methods serve as the vector implementations (`gemm_v` and
`softmax_v`) of `gemm_f32_8x8x8` and `softmax_poly6_f32_n64` in
`vec_perf_bench`, and both beat scalar at VLEN 128, 256 and 512. The scalar
functions (`gemm_s` and `softmax_s`) are shared with the companion.
The vector implementations live in `.vstr_early.fp` inside `.text.vdot_acc2`.
The shared timer refreshes the destination outside each measured interval
and validates every sample before considering its time for the minimum.

- **Four-row tiled GEMM (`gemm_f32_tile4`)**: tiles four rows of `C` together,
  reading each `B` slice once across four independent FMAs per `k` step while
  retaining the exact `k = 0..7` FMA order for each output. It scales LMUL to
  `e32, m2` at VLEN 128 (`vlenb < 32`) so all eight columns fit in one vector
  strip, and uses `e32, m1` at VLEN 256 and 512.
- **Grouped hoisted softmax (`softmax_f32_group16`, `softmax_f32_group16_n64`)**:
  hoists the five reusable Horner polynomial constants outside the exponential
  loop over a 16-element logical strip (`e32, m4` at VLEN 128, `e32, m2` at
  VLEN 256, and `e32, m1` at VLEN 512), keeping the five coefficient groups,
  `x`, and `y` within 28 vector registers at `m4` alongside separate `m1`
  reduction seeds and initializing constants at the full 16-element strip so
  tail strips cannot overwrite them.

Measurements were taken with the warmed schema-3 method in cached DDR
(latency 80, zero jitter/reordering, seed 1, zero initialization).

## Companion `vec_perf_bench_shapes` (strict scalar gate, 0 exceptions)

Both companion methods (`gemm_f32_8x8x8_tile4` and
`softmax_poly6_f32_n64_group16`) strictly beat their same-run scalar
references at VLEN 128, 256, and 512 with zero exceptions.

At all three widths, `gemm_f32_tile4` matches `gemm_s` bit for bit with
subnormal inputs in all five rounding modes, with a separate NaN and infinity
case at round-to-nearest-even. `softmax_f32_group16_n64` checks length 64 in
all five modes. `softmax_f32_group16` checks lengths 0, 1, 3, 17, 63, and 65
at round-to-nearest-even, with a NaN case at length 17 and subnormals at 65.
Every softmax case checks the leading and trailing destination guards.
Finite results must be within `1e-5 * (1 + abs(ref))` of the reference, and
a NaN reference requires a NaN.

## Existing `vec_perf_bench` (updated `gemm_v` and `softmax_v`)

Both `gemm_f32_8x8x8` and `softmax_poly6_f32_n64` strictly beat scalar at VLEN
128, 256, and 512. The shape integration runs passed all 81 `PAIR` and 79
`VARIANT` checks at each width. The list then held 71 entries (`27`, `24`, and
`20` at VLEN 128, 256, and 512). The scalar comparison checks each width's
allowed losses against [`known_slower.json`](known_slower.json). See the
[current counts](README.md).

Container elapsed durations come from fresh-build local runs, and each case
allowance reserves at least 2.2 times the measured duration. Each job adds
500 seconds of overhead, keeping every shard plan below 80% of its 240-minute
timeout and within the 8,000-second ordinary planning limit, with 7,526 seconds
for the three `vec_perf_bench_v*` widths together. In CI, `build-sim-models`
builds or restores each width's 4-thread Verilator model once, and both
`Vector programs, scalar comparisons` and the corresponding `FP software shapes`
shard download it rather than building locally:

| CI case | Measured seconds | Allowance seconds |
| --- | ---: | ---: |
| `vec_perf_bench_v128` | 886 (fresh build) | 1980 |
| `vec_perf_bench_v256` | 1066 (fresh build) | 2346 |
| `vec_perf_bench_v512` | 1208 (fresh build) | 2700 |
| `vec_perf_bench_shapes_v128` | 401 (fresh build) | 2700 |
| `vec_perf_bench_shapes_v256` | 434 (fresh build) | 2760 |
| `vec_perf_bench_shapes_v512` | 521 (fresh build) | 3240 |
