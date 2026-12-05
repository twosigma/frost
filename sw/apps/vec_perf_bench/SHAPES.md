# FP software shape measurements

**Checkpoint blocked:** 9 of the 18 new method/VLEN pairs still lose to
scalar on the merged vector floating-point hardware with warmed measurements
(up from 0/18 winning on the earlier single-lane base to 9/18 winning here).
The strict paired gate rejects the remaining 9 losing rows. On the existing
77-workload `vec_perf_bench` suite, 10 pairs now beat scalar relative to
`origin/main` (`known_slower.json` shrinks from 96 to 86: 34/29/23 at VLEN
128/256/512; 0 added). New rows cannot enter `known_slower.json`, so the
companion shard gate remains blocked until all 18 new pairs beat scalar.

Measurements were taken after merging `origin/main` (`088e4831f`, including
warmed schema-3 measurement) and `6140d0582` (multi-lane overlapping vector FP
hardware). Both programs use cached DDR, latency 80, zero jitter/reordering,
seed 1, zero initialization, and warmed adaptive repetitions with minimum
selection (`bench.c`).

Every cell below is **vector / scalar cycles (ratio)**.

| New method | VLEN128 | VLEN256 | VLEN512 |
| --- | ---: | ---: | ---: |
| `gemv_f32_8x64_tile4` | 4196 / 3563 (1.178) | 2548 / 3563 (0.715) | 1980 / 3563 (0.556) |
| `gemm_f32_8x8x8_tile4` | 3162 / 3248 (0.974) | 1737 / 3253 (0.534) | 1737 / 3248 (0.535) |
| `softmax_poly6_f32_n64_hoist` | 5747 / 3272 (1.756) | 3360 / 3271 (1.027) | 2330 / 3271 (0.712) |
| `softmax_poly6_f32_n64_group16` | 3109 / 3352 (0.928) | 2592 / 3352 (0.773) | 2342 / 3352 (0.699) |
| `layernorm_f32_n64_hoist` | 4540 / 1615 (2.811) | 2764 / 1613 (1.714) | 2008 / 1613 (1.245) |
| `layernorm_f32_n64_group16` | 2483 / 1558 (1.594) | 2123 / 1558 (1.363) | 2505 / 1558 (1.608) |

All three companion programs pass 2,966 numerical checks (`<<PASS>>` printed):
`gemm_f32_8x8x8_tile4` is bit-exact against scalar; `gemv_f32_8x64_tile4` is
bit-exact on the benchmark inputs and matches the per-lane ordered model on
arbitrary inputs; softmax and layernorm stay within `1e-5 * (1 + abs(ref))`
across all five rounding modes, exceptional inputs, and general lengths.

On the original 77-workload `vec_perf_bench`, all three widths pass with
`known_slower.json` updated to 86 entries (`34/29/23` vs `36/31/29` on
`origin/main`):
- VLEN128 removes `dot_f16_fwma_n64` (`1202/1451`, `0.828`) and
  `dot_f16_widen_n64` (`1303/1422`, `0.916`).
- VLEN256 removes `dot_f16_fwma_n64` (`690/1451`, `0.476`) and
  `dot_f16_widen_n64` (`745/1421`, `0.524`).
- VLEN512 removes `dot_f16_fma_n64` (`958/2909`, `0.329`),
  `dot_f16_fwma_n64` (`458/1451`, `0.316`), `dot_f16_widen_n64`
  (`509/1421`, `0.358`), `dot_f32_fma_n64` (`441/480`, `0.919`),
  `gemv_f32_8x64` (`3329/3563`, `0.934`), and `softmax_poly6_f32_n64`
  (`2361/3267`, `0.723`).

The four corresponding original FP rows in `vec_perf_bench` measured:

| Original method | VLEN128 | VLEN256 | VLEN512 |
| --- | ---: | ---: | ---: |
| `gemv_f32_8x64` | 8237 / 3563 (2.312) | 4715 / 3563 (1.323) | 3329 / 3563 (0.934) |
| `gemm_f32_8x8x8` | 6830 / 3128 (2.184) | 3574 / 3128 (1.143) | 3574 / 3128 (1.143) |
| `softmax_poly6_f32_n64` | 5955 / 3267 (1.823) | 3455 / 3267 (1.058) | 2361 / 3267 (0.723) |
| `layernorm_f32_n64` | 4528 / 1621 (2.793) | 2752 / 1621 (1.698) | 1996 / 1621 (1.231) |

Container elapsed durations and CI shard allowances (at least 2.2x measured,
total shard plan below 80% of 240-minute timeout and within the 8,000-second
ordinary planning limit):

| CI case | Measured seconds (merged) | Allowance seconds |
| --- | ---: | ---: |
| `vec_perf_bench_v128` | 886 (fresh build) | 1980 |
| `vec_perf_bench_v256` | 975 (fresh build) | 2346 |
| `vec_perf_bench_v512` | 1208 (fresh build) | 2700 |
| `vec_perf_bench_shapes_v128` | 500 (cached build; 1222 prior fresh) | 2700 |
| `vec_perf_bench_shapes_v256` | 397 (cached build; 1245 prior fresh) | 2760 |
| `vec_perf_bench_shapes_v512` | 897 (fresh build; 1461 prior fresh) | 3240 |
