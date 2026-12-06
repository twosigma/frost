# FP software shape measurements

**Ready:** Both retained FP software methods strictly beat scalar at VLEN
128, 256, and 512, and replace the vector implementations (`gemm_v` and
`softmax_v`) of `gemm_f32_8x8x8` and `softmax_poly6_f32_n64` in `vec_perf_bench`
while preserving the exact scalar functions (`gemm_s` and `softmax_s`) and
original image layout via `.vstr_early.fp`. The four variants that remained
slower than scalar at one or more widths (`gemv_f32_8x64_tile4`,
`softmax_poly6_f32_n64_hoist`, `layernorm_f32_n64_hoist`, and
`layernorm_f32_n64_group16`) are dropped from both the bench rows and source.

`gemm_f32_tile4` scales LMUL to `e32, m2` at VLEN 128 (`vlenb < 32`) so all
eight columns fit in one vector strip while retaining the four-row loop and
exact `k = 0..7` FMA order, and uses `e32, m1` at VLEN 256 and 512.

Measurements were taken with the warmed schema-3 method in cached DDR
(latency 80, zero jitter/reordering, seed 1, zero initialization).

Every cell below is **vector / scalar cycles (ratio)**.

## Companion `vec_perf_bench_shapes` (strict scalar gate, 0 exceptions)

| Method | VLEN 128 | VLEN 256 | VLEN 512 |
| --- | ---: | ---: | ---: |
| `gemm_f32_8x8x8_tile4` | 2142 / 3256 (0.658) | 1748 / 3256 (0.537) | 1748 / 3256 (0.537) |
| `softmax_poly6_f32_n64_group16` | 3108 / 3285 (0.946) | 2590 / 3285 (0.788) | 2341 / 3285 (0.713) |

All three widths pass 1,025 numerical checks (`<<PASS>>` printed):
`gemm_f32_tile4` matches `gemm_s` bit-exactly across all five rounding modes and
subnormal/exceptional inputs; `softmax_f32_group16` and
`softmax_f32_group16_n64` stay within `1e-5 * (1 + abs(ref))` across all five
rounding modes, NaN/infinity inputs, lengths `0/1/3/17/63/64/65`, and
leading/tail destination guards.

## Existing `vec_perf_bench` (77 rows, updated `gemm_v` and `softmax_v`)

| Row | VLEN 128 | VLEN 256 | VLEN 512 |
| --- | ---: | ---: | ---: |
| `gemm_f32_8x8x8` | 2140 / 3128 (0.684) | 1746 / 3128 (0.558) | 1746 / 3128 (0.558) |
| `softmax_poly6_f32_n64` | 3107 / 3236 (0.960) | 2589 / 3236 (0.800) | 2340 / 3236 (0.723) |

All three widths of `vec_perf_bench` pass 77/77 pairs with `known_slower.json`
shrunk from `origin/main`'s 96 (`36/31/29`) to 81 (`32/27/22`, 15 entries out,
0 in):
- Ten entries recovered on merged hardware: `dot_f16_fwma_n64` and
  `dot_f16_widen_n64` at VLEN 128, 256, and 512; `dot_f16_fma_n64`,
  `dot_f32_fma_n64`, `gemv_f32_8x64`, and `softmax_poly6_f32_n64` at VLEN 512.
- Five additional entries leave with the updated `gemm_v` and `softmax_v`
  implementations: `gemm_f32_8x8x8` at VLEN 128, 256, and 512, and
  `softmax_poly6_f32_n64` at VLEN 128 and 256.

Container elapsed durations and CI shard allowances (at least 2.2x measured,
total shard plan below 80% of 240-minute timeout and within the 8,000-second
ordinary planning limit):

| CI case | Measured seconds | Allowance seconds |
| --- | ---: | ---: |
| `vec_perf_bench_v128` | 886 (fresh build) | 1980 |
| `vec_perf_bench_v256` | 1066 (fresh build) | 2346 |
| `vec_perf_bench_v512` | 1208 (fresh build) | 2700 |
| `vec_perf_bench_shapes_v128` | 401 (fresh build) | 2700 |
| `vec_perf_bench_shapes_v256` | 434 (fresh build) | 2760 |
| `vec_perf_bench_shapes_v512` | 521 (fresh build) | 3240 |
