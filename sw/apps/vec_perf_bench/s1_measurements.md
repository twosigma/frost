# S1 software measurements

This is the archived VECS1B snapshot. Its separate crossover exception policy
is superseded: all 30 crossover workloads now use the fixed 32-cycle additive
bound, with no added ordinary exceptions. The reviewed gate supplies the
corrected immutable baseline. The counts below describe the earlier executable.

The original known-slower ledger shrank from **118 to 104**: nine pairs moved into the bounded early-exit class, and 5 original pairs recovered strict wins. The 30 new crossover workloads add 32 measured initial losses in a separate shrinking ledger, for **136 ordinary known-slower pairs total**. Four new grouped workloads are strict at every width. Five of the 70 additional methods also have strict performance checks; the other 65 remain exploratory. The universal strict-win goal remains open.

All ratios below are vector/scalar; the displayed counts are vector/scalar cycles. Equality fails a strict comparison. Every row produced the correct result. Complete counts are in [s1_measurements.json](s1_measurements.json); the historical counts are retained in [s1_measurements.json](s1_measurements.json).

One executable, built for minimum VLEN 128, ran unchanged on fixed main `5274a8a45125dccbf01cfb4256ce013cc378e8bc` and this software branch at VLEN 128, 256 and 512. The RTL trees match; the branch retains its existing additional simulator visibility declarations. Each of the six runs has a fresh passing UART correctness report; the saved full UART is also checked by the current strict gate after establishing the crossover snapshot. The collector uses the unchanged UART harness from that main revision; the final branch width also passes the normal in-simulation performance gate. CI retains that gate.

ELF SHA-256: `1542f88c2ce78249f3fd1359f8b4ee5ee6c815fce03d615164d504d7c0433448`. Loadable DDR binary SHA-256: `68a33b302e78398e0125d8cc8127da92a82bb801c3b8fa30260d207985478c1b`. The image pins GCC 16.2.0, Verilator 5.054 and cocotb 2.1.0. Seed 1, cached DDR latency/jitter/reorder 80/0/0, zero register initialization, one warm call and one measured completed call per side with a final fence. The compiler output has one non-inlined measurement function called by both sides; no register saves occur between its counter reads. All builds and runs used the repository image via the supplied wrapper. At most two task containers ran concurrently; each admission checked at least 40 GiB available.

## Identical-binary main versus branch

**0 of 471 ratios changed.** Both tables contain 87 `PAIR` and 70 `VARIANT` workloads per width; five of the alternatives also have strict performance checks. This control establishes reproducibility across the two source snapshots with an identical executable. The software comparison below uses the frozen pre-S1 measurements.

## Fixed early-exit bound

Only `strlen_empty`, `strcpy_empty`, and `memcmp_first_256`, at each width, use vector <= scalar + 32. They have no ordinary exception entries. All other gated workloads retain the strict threshold.

| Workload | VLEN | Scalar | Vector | Vector minus scalar |
|---|---:|---:|---:|---:|
| memcmp_first_256 | 128 | 62 | 67 | +5 |
| strcpy_empty | 128 | 43 | 52 | +9 |
| strlen_empty | 128 | 43 | 68 | +25 |
| memcmp_first_256 | 256 | 62 | 76 | +14 |
| strcpy_empty | 256 | 43 | 52 | +9 |
| strlen_empty | 256 | 43 | 68 | +25 |
| memcmp_first_256 | 512 | 60 | 76 | +16 |
| strcpy_empty | 512 | 43 | 52 | +9 |
| strlen_empty | 512 | 43 | 68 | +25 |

The largest observed overhead is 25 cycles. The fixed 32-cycle allowance leaves 7 cycles for small call/branch layout differences under the pinned setup, while rejecting the former thousands-of-cycles vector startup. The allowance is fixed in the checker, independent of VLEN, measured ratios, input length and exception files. Empty and first-mismatch inputs remain present.

## Four added strict methods

| Workload | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| add_i32_m8_n64 | 439/447 (0.982) | 287/447 (0.642) | 283/447 (0.633) |
| dot_i8_m4_n64 | 262/301 (0.870) | 242/299 (0.809) | 233/299 (0.779) |
| dot_u8_m4_n64 | 259/303 (0.855) | 241/303 (0.795) | 230/303 (0.759) |
| dot_su8_m4_n64 | 265/352 (0.753) | 244/352 (0.693) | 236/352 (0.670) |

Five additional wrapping methods also beat scalar at every width: `dot_i8_acc2_m2_n64`, `dot_i8_acc2_m4_n64`, `dot_i16_acc2_m4_n64`, `dot_i8_acc2_m8_n64`, `dot_i16_acc2_m8_n64`. They keep their `VARIANT` labels and now have strict regression checks. Their counts are retained in the full variant table below.

## Crossover rows

Memory sizes are bytes. String suffixes count non-NUL characters; copying includes one additional terminator byte. The first/last cases preserve their corresponding 255/256 distributions. Every case uses the existing scalar implementation and build flags.

| Workload | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| memcpy_16 | 108/104 (1.038) | 108/104 (1.038) | 97/104 (0.933) |
| memset_16 | 118/89 (1.326) | 111/89 (1.247) | 111/89 (1.247) |
| memmove_16 | 97/140 (0.693) | 97/125 (0.776) | 97/121 (0.802) |
| memcmp_equal_16 | 195/170 (1.147) | 180/152 (1.184) | 180/147 (1.224) |
| strlen_16 | 113/92 (1.228) | 107/92 (1.163) | 110/92 (1.196) |
| strchr_miss_16 | 141/132 (1.068) | 141/132 (1.068) | 123/132 (0.932) |
| strcpy_16 | 108/122 (0.885) | 104/120 (0.867) | 108/120 (0.900) |
| memcmp_first_16 | 72/45 (1.600) | 79/70 (1.129) | 78/45 (1.733) |
| memcmp_last_16 | 197/144 (1.368) | 240/151 (1.589) | 240/148 (1.622) |
| strchr_last_16 | 96/121 (0.793) | 100/120 (0.833) | 100/133 (0.752) |
| memcpy_32 | 78/119 (0.655) | 78/97 (0.804) | 78/97 (0.804) |
| memset_32 | 90/72 (1.250) | 90/72 (1.250) | 96/72 (1.333) |
| memmove_32 | 78/206 (0.379) | 78/198 (0.394) | 78/193 (0.404) |
| memcmp_equal_32 | 224/205 (1.093) | 214/205 (1.044) | 214/205 (1.044) |
| strlen_32 | 129/157 (0.822) | 129/157 (0.822) | 129/157 (0.822) |
| strchr_miss_32 | 152/220 (0.691) | 152/220 (0.691) | 152/220 (0.691) |
| strcpy_32 | 181/218 (0.830) | 193/212 (0.910) | 193/218 (0.885) |
| memcmp_first_32 | 69/39 (1.769) | 59/39 (1.513) | 59/39 (1.513) |
| memcmp_last_32 | 215/226 (0.951) | 212/213 (0.995) | 212/204 (1.039) |
| strchr_last_32 | 145/196 (0.740) | 145/196 (0.740) | 145/196 (0.740) |
| memcpy_64 | 91/101 (0.901) | 91/114 (0.798) | 91/114 (0.798) |
| memset_64 | 86/103 (0.835) | 86/103 (0.835) | 86/103 (0.835) |
| memmove_64 | 101/309 (0.327) | 101/310 (0.326) | 101/310 (0.326) |
| memcmp_equal_64 | 197/382 (0.516) | 193/382 (0.505) | 190/386 (0.492) |
| strlen_64 | 165/245 (0.673) | 165/245 (0.673) | 165/245 (0.673) |
| strchr_miss_64 | 236/348 (0.678) | 236/348 (0.678) | 236/348 (0.678) |
| strcpy_64 | 322/329 (0.979) | 322/331 (0.973) | 328/332 (0.988) |
| memcmp_first_64 | 57/36 (1.583) | 57/36 (1.583) | 57/36 (1.583) |
| memcmp_last_64 | 203/403 (0.504) | 199/403 (0.494) | 196/405 (0.484) |
| strchr_last_64 | 239/310 (0.771) | 239/310 (0.771) | 239/310 (0.771) |

## Every changed original ratio

159 of the original 159 ratios differ from the frozen pre-S1 program. This is a software comparison on unchanged hardware. It includes code-placement and scalar costs as well as kernel changes; scalar denominators and all old methods are retained. Changes use exact cross-products of counts, so a displayed rounded ratio can remain the same.

| Workload | VLEN | Original vector/scalar (ratio) | S1 vector/scalar (ratio) |
|---|---:|---:|---:|
| dot_i8_n64 | 128 | 515/391 (1.317) | 513/317 (1.618) |
| dot_u8_n64 | 128 | 511/319 (1.602) | 510/320 (1.594) |
| dot_su8_n64 | 128 | 510/316 (1.614) | 513/381 (1.346) |
| dot_i16_n64 | 128 | 951/381 (2.496) | 906/386 (2.347) |
| dot_i32_n64 | 128 | 1835/386 (4.754) | 1834/329 (5.574) |
| dot_i64_n64 | 128 | 3527/329 (10.720) | 3526/325 (10.849) |
| dot_i8_wrap_n64 | 128 | 471/329 (1.432) | 477/451 (1.058) |
| dot_i16_wrap_n64 | 128 | 860/337 (2.552) | 865/449 (1.927) |
| dot_i32_wrap_n64 | 128 | 1628/317 (5.136) | 1631/385 (4.236) |
| dot_i64_wrap_n64 | 128 | 3162/383 (8.256) | 3167/381 (8.312) |
| dot_f32_ord_n64 | 128 | 5275/543 (9.715) | 5270/520 (10.135) |
| dot_f32_fma_n64 | 128 | 3470/501 (6.926) | 3462/506 (6.842) |
| dot_f64_ord_n64 | 128 | 6759/515 (13.124) | 6760/517 (13.075) |
| dot_f64_fma_n64 | 128 | 4817/497 (9.692) | 4815/502 (9.592) |
| memcpy_256 | 128 | 300/186 (1.613) | 309/198 (1.561) |
| memset_256 | 128 | 217/127 (1.709) | 220/169 (1.302) |
| memmove_256 | 128 | 311/1332 (0.233) | 324/1092 (0.297) |
| memcmp_equal_256 | 128 | 333/1083 (0.307) | 378/1351 (0.280) |
| strlen_255 | 128 | 8627/746 (11.564) | 7201/822 (8.760) |
| strchr_miss_255 | 128 | 11994/1121 (10.699) | 10176/1112 (9.151) |
| strcpy_255 | 128 | 8749/1098 (7.968) | 7611/1109 (6.863) |
| memcmp_first_256 | 128 | 215/46 (4.674) | 67/62 (1.081) |
| memcmp_last_256 | 128 | 355/1091 (0.325) | 400/1346 (0.297) |
| strchr_last_255 | 128 | 12017/1096 (10.964) | 10047/1097 (9.159) |
| strlen_empty | 128 | 4320/45 (96.000) | 68/43 (1.581) |
| strcpy_empty | 128 | 4362/43 (101.442) | 52/43 (1.209) |
| memcpy_8 | 128 | 134/93 (1.441) | 57/88 (0.648) |
| add_i32_n64 | 128 | 2273/471 (4.826) | 2273/470 (4.836) |
| stride2_i32_n64 | 128 | 3148/338 (9.314) | 3152/342 (9.216) |
| sum_i32_n64 | 128 | 920/269 (3.420) | 931/263 (3.540) |
| max_i32_n64 | 128 | 921/251 (3.669) | 927/250 (3.708) |
| saxpy_f32_n64 | 128 | 4236/466 (9.090) | 4236/496 (8.540) |
| axpy_f64_n64 | 128 | 6572/481 (13.663) | 6572/484 (13.579) |
| gemv_f32_8x64 | 128 | 27432/3576 (7.671) | 27432/3577 (7.669) |
| gemm_f32_8x8x8 | 128 | 22954/3221 (7.126) | 22958/3027 (7.584) |
| softmax_poly6_f32_n64 | 128 | 27816/3231 (8.609) | 27817/3271 (8.504) |
| layernorm_f32_n64 | 128 | 18007/1633 (11.027) | 18007/1632 (11.034) |
| dot_i32_vwmacc_n64 | 128 | 1629/381 (4.276) | 1631/329 (4.957) |
| dot_i32_vwmul_n64 | 128 | 1833/351 (5.222) | 1826/296 (6.169) |
| dot_i32_vmacc_n64 | 128 | 1627/304 (5.352) | 1631/365 (4.468) |
| memcpy_m8_word_256 | 128 | 291/200 (1.455) | 304/195 (1.559) |
| memcpy_m1_word_256 | 128 | 1492/173 (8.624) | 1495/182 (8.214) |
| dot_f16_fma_n64 | 128 | 2900/2929 (0.990) | 2902/2915 (0.996) |
| dot_f16_fwma_n64 | 128 | 4749/1472 (3.226) | 4743/1456 (3.258) |
| dot_f16_widen_n64 | 128 | 6562/1447 (4.535) | 6568/1436 (4.574) |
| popcount_u64_n64 | 128 | 3205/381 (8.412) | 3200/380 (8.421) |
| aes128_expand | 128 | 1171/4500 (0.260) | 1170/4554 (0.257) |
| aes256_expand | 128 | 1676/5929 (0.283) | 1673/6101 (0.274) |
| aes128_encrypt_16 | 128 | 1168/5272 (0.222) | 1173/5202 (0.225) |
| aes256_encrypt_16 | 128 | 1546/7355 (0.210) | 1546/7215 (0.214) |
| ghash_64 | 128 | 616/110685 (0.006) | 607/110667 (0.005) |
| sha256_block_64 | 128 | 4251/3381 (1.257) | 4244/3339 (1.271) |
| aes128_gcm_64 | 128 | 8717/171679 (0.051) | 8715/172377 (0.051) |
| dot_i8_n64 | 256 | 304/391 (0.777) | 305/317 (0.962) |
| dot_u8_n64 | 256 | 303/319 (0.950) | 302/320 (0.944) |
| dot_su8_n64 | 256 | 302/316 (0.956) | 305/381 (0.801) |
| dot_i16_n64 | 256 | 535/381 (1.404) | 510/386 (1.321) |
| dot_i32_n64 | 256 | 1003/386 (2.598) | 1002/329 (3.046) |
| dot_i64_n64 | 256 | 1863/329 (5.663) | 1862/325 (5.729) |
| dot_i8_wrap_n64 | 256 | 285/329 (0.866) | 291/451 (0.645) |
| dot_i16_wrap_n64 | 256 | 486/337 (1.442) | 489/449 (1.089) |
| dot_i32_wrap_n64 | 256 | 878/317 (2.770) | 881/385 (2.288) |
| dot_i64_wrap_n64 | 256 | 1660/383 (4.334) | 1665/381 (4.370) |
| dot_f32_ord_n64 | 256 | 4531/543 (8.344) | 4526/519 (8.721) |
| dot_f32_fma_n64 | 256 | 2882/501 (5.752) | 2874/506 (5.680) |
| dot_f64_ord_n64 | 256 | 5271/515 (10.235) | 5272/517 (10.197) |
| dot_f64_fma_n64 | 256 | 3467/497 (6.976) | 3465/502 (6.902) |
| memcpy_256 | 256 | 202/186 (1.086) | 211/198 (1.066) |
| memset_256 | 256 | 146/127 (1.150) | 158/169 (0.935) |
| memmove_256 | 256 | 213/1332 (0.160) | 226/1092 (0.207) |
| memcmp_equal_256 | 256 | 225/1083 (0.208) | 263/1351 (0.195) |
| strlen_255 | 256 | 8545/743 (11.501) | 7195/822 (8.753) |
| strchr_miss_255 | 256 | 11897/1121 (10.613) | 10164/1112 (9.140) |
| strcpy_255 | 256 | 8630/1100 (7.845) | 7595/1109 (6.849) |
| memcmp_first_256 | 256 | 248/46 (5.391) | 76/62 (1.226) |
| memcmp_last_256 | 256 | 217/1091 (0.199) | 268/1351 (0.198) |
| strchr_last_255 | 256 | 11928/1104 (10.804) | 10035/1097 (9.148) |
| strlen_empty | 256 | 8538/45 (189.733) | 68/43 (1.581) |
| strcpy_empty | 256 | 8572/43 (199.349) | 52/43 (1.209) |
| memcpy_8 | 256 | 118/93 (1.269) | 57/88 (0.648) |
| add_i32_n64 | 256 | 1153/471 (2.448) | 1153/470 (2.453) |
| stride2_i32_n64 | 256 | 2644/338 (7.822) | 2648/342 (7.743) |
| sum_i32_n64 | 256 | 501/269 (1.862) | 503/263 (1.913) |
| max_i32_n64 | 256 | 505/251 (2.012) | 511/250 (2.044) |
| saxpy_f32_n64 | 256 | 3065/466 (6.577) | 3065/496 (6.179) |
| axpy_f64_n64 | 256 | 4236/481 (8.807) | 4234/484 (8.748) |
| gemv_f32_8x64 | 256 | 22728/3576 (6.356) | 22730/3577 (6.354) |
| gemm_f32_8x8x8 | 256 | 18911/3221 (5.871) | 18915/3030 (6.243) |
| softmax_poly6_f32_n64 | 256 | 24736/3231 (7.656) | 24737/3271 (7.563) |
| layernorm_f32_n64 | 256 | 15959/1633 (9.773) | 15959/1632 (9.779) |
| dot_i32_vwmacc_n64 | 256 | 881/381 (2.312) | 883/308 (2.867) |
| dot_i32_vwmul_n64 | 256 | 999/351 (2.846) | 994/296 (3.358) |
| dot_i32_vmacc_n64 | 256 | 878/304 (2.888) | 881/365 (2.414) |
| memcpy_m8_word_256 | 256 | 193/200 (0.965) | 206/211 (0.976) |
| memcpy_m1_word_256 | 256 | 768/173 (4.439) | 765/187 (4.091) |
| dot_f16_fma_n64 | 256 | 2780/2929 (0.949) | 2782/2915 (0.954) |
| dot_f16_fwma_n64 | 256 | 4161/1472 (2.827) | 4159/1456 (2.856) |
| dot_f16_widen_n64 | 256 | 5894/1447 (4.073) | 5900/1436 (4.109) |
| popcount_u64_n64 | 256 | 1621/381 (4.255) | 1612/380 (4.242) |
| aes128_expand | 256 | 1171/4500 (0.260) | 1170/4550 (0.257) |
| aes256_expand | 256 | 1676/5929 (0.283) | 1673/6101 (0.274) |
| aes128_encrypt_16 | 256 | 1168/5272 (0.222) | 1173/5202 (0.225) |
| aes256_encrypt_16 | 256 | 1546/7355 (0.210) | 1546/7215 (0.214) |
| ghash_64 | 256 | 612/110756 (0.006) | 607/110667 (0.005) |
| sha256_block_64 | 256 | 4251/3381 (1.257) | 4240/3339 (1.270) |
| aes128_gcm_64 | 256 | 8717/171846 (0.051) | 8703/172375 (0.050) |
| dot_i8_n64 | 512 | 212/391 (0.542) | 211/317 (0.666) |
| dot_u8_n64 | 512 | 211/319 (0.661) | 208/320 (0.650) |
| dot_su8_n64 | 512 | 210/316 (0.665) | 211/381 (0.554) |
| dot_i16_n64 | 512 | 347/381 (0.911) | 332/386 (0.860) |
| dot_i32_n64 | 512 | 627/386 (1.624) | 626/329 (1.903) |
| dot_i64_n64 | 512 | 1111/329 (3.377) | 1110/325 (3.415) |
| dot_i8_wrap_n64 | 512 | 207/329 (0.629) | 211/451 (0.468) |
| dot_i16_wrap_n64 | 512 | 322/337 (0.955) | 326/449 (0.726) |
| dot_i32_wrap_n64 | 512 | 546/317 (1.722) | 549/385 (1.426) |
| dot_i64_wrap_n64 | 512 | 992/383 (2.590) | 997/381 (2.617) |
| dot_f32_ord_n64 | 512 | 4199/543 (7.733) | 4194/519 (8.081) |
| dot_f32_fma_n64 | 512 | 2802/501 (5.593) | 2794/506 (5.522) |
| dot_f64_ord_n64 | 512 | 4607/515 (8.946) | 4608/517 (8.913) |
| dot_f64_fma_n64 | 512 | 2959/497 (5.954) | 2957/502 (5.890) |
| memcpy_256 | 512 | 202/186 (1.086) | 211/198 (1.066) |
| memset_256 | 512 | 142/127 (1.118) | 154/169 (0.911) |
| memmove_256 | 512 | 213/1332 (0.160) | 226/1101 (0.205) |
| memcmp_equal_256 | 512 | 221/1083 (0.204) | 257/1351 (0.190) |
| strlen_255 | 512 | 16993/743 (22.871) | 7192/822 (8.749) |
| strchr_miss_255 | 512 | 23673/1121 (21.118) | 10158/1112 (9.135) |
| strcpy_255 | 512 | 17078/1098 (15.554) | 7588/1109 (6.842) |
| memcmp_first_256 | 512 | 244/46 (5.304) | 76/60 (1.267) |
| memcmp_last_256 | 512 | 213/1091 (0.195) | 262/1351 (0.194) |
| strchr_last_255 | 512 | 23704/1104 (21.471) | 10029/1097 (9.142) |
| strlen_empty | 512 | 16986/45 (377.467) | 68/43 (1.581) |
| strcpy_empty | 512 | 17020/43 (395.814) | 52/43 (1.209) |
| memcpy_8 | 512 | 118/93 (1.269) | 53/88 (0.602) |
| add_i32_n64 | 512 | 657/471 (1.395) | 657/470 (1.398) |
| stride2_i32_n64 | 512 | 2416/338 (7.148) | 2420/342 (7.076) |
| sum_i32_n64 | 512 | 313/269 (1.164) | 315/263 (1.198) |
| max_i32_n64 | 512 | 317/251 (1.263) | 323/250 (1.292) |
| saxpy_f32_n64 | 512 | 2545/466 (5.461) | 2545/496 (5.131) |
| axpy_f64_n64 | 512 | 3193/481 (6.638) | 3193/484 (6.597) |
| gemv_f32_8x64 | 512 | 22088/3576 (6.177) | 22090/3577 (6.176) |
| gemm_f32_8x8x8 | 512 | 18911/3221 (5.871) | 18915/3030 (6.243) |
| softmax_poly6_f32_n64 | 512 | 23304/3231 (7.213) | 23308/3271 (7.126) |
| layernorm_f32_n64 | 512 | 15079/1633 (9.234) | 15079/1632 (9.240) |
| dot_i32_vwmacc_n64 | 512 | 553/381 (1.451) | 555/309 (1.796) |
| dot_i32_vwmul_n64 | 512 | 623/351 (1.775) | 618/296 (2.088) |
| dot_i32_vmacc_n64 | 512 | 546/304 (1.796) | 549/365 (1.504) |
| memcpy_m8_word_256 | 512 | 193/200 (0.965) | 206/211 (0.976) |
| memcpy_m1_word_256 | 512 | 448/173 (2.590) | 442/177 (2.497) |
| dot_f16_fma_n64 | 512 | 3088/2929 (1.054) | 3090/2915 (1.060) |
| dot_f16_fwma_n64 | 512 | 4041/1472 (2.745) | 4039/1456 (2.774) |
| dot_f16_widen_n64 | 512 | 5734/1447 (3.963) | 5740/1436 (3.997) |
| popcount_u64_n64 | 512 | 917/381 (2.407) | 908/380 (2.389) |
| aes128_expand | 512 | 1171/4500 (0.260) | 1170/4554 (0.257) |
| aes256_expand | 512 | 1676/5929 (0.283) | 1673/6101 (0.274) |
| aes128_encrypt_16 | 512 | 1168/5272 (0.222) | 1173/5202 (0.225) |
| aes256_encrypt_16 | 512 | 1546/7355 (0.210) | 1570/7215 (0.218) |
| ghash_64 | 512 | 612/110756 (0.006) | 607/110667 (0.005) |
| sha256_block_64 | 512 | 4251/3381 (1.257) | 4240/3339 (1.270) |
| aes128_gcm_64 | 512 | 8717/171846 (0.051) | 8715/172377 (0.051) |

## All other S1 methods

These alternative methods have the same completed-call and correctness checks. The five all-width wrapping winners also have strict performance checks. The other 65 are exploratory. No alternative replaces an original method or creates an ordinary exception. Larger LMUL can increase final FP reduction work; the measurements retain those losses. Ordered methods still use ordered reductions.

| Method | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| add_i32_m2_n64 | 1194/460 (2.596) | 661/460 (1.437) | 408/460 (0.887) |
| stride2_i32_m2_n64 | 2666/341 (7.818) | 2425/341 (7.111) | 2310/341 (6.774) |
| sum_i32_m2_n64 | 562/222 (2.532) | 426/222 (1.919) | 388/222 (1.748) |
| max_i32_m2_n64 | 569/235 (2.421) | 414/235 (1.762) | 396/234 (1.692) |
| saxpy_f32_m2_n64 | 3093/470 (6.581) | 2540/470 (5.404) | 2277/472 (4.824) |
| axpy_f64_m2_n64 | 4300/461 (9.328) | 3187/461 (6.913) | 2666/461 (5.783) |
| popcount_u64_m2_n64 | 1678/358 (4.687) | 918/358 (2.564) | 562/355 (1.583) |
| gemv_f32_m2_8x64 | 24801/3576 (6.935) | 25887/3576 (7.239) | 32020/3576 (8.954) |
| gemm_f32_tile4_m2_8x8x8 | 17554/3024 (5.805) | 18157/3024 (6.004) | 19437/3024 (6.428) |
| add_i32_m4_n64 | 693/462 (1.500) | 413/450 (0.918) | 282/450 (0.627) |
| stride2_i32_m4_n64 | 2436/311 (7.833) | 2308/311 (7.421) | 2252/311 (7.241) |
| sum_i32_m4_n64 | 393/215 (1.828) | 309/215 (1.437) | 337/215 (1.567) |
| max_i32_m4_n64 | 378/230 (1.643) | 316/230 (1.374) | 366/230 (1.591) |
| saxpy_f32_m4_n64 | 2567/470 (5.462) | 2277/470 (4.845) | 2142/470 (4.557) |
| axpy_f64_m4_n64 | 3235/464 (6.972) | 2664/464 (5.741) | 2397/464 (5.166) |
| popcount_u64_m4_n64 | 985/359 (2.744) | 581/359 (1.618) | 388/359 (1.081) |
| gemv_f32_m4_8x64 | 25969/3577 (7.260) | 32050/3577 (8.960) | 46264/3577 (12.934) |
| gemm_f32_tile4_m4_8x8x8 | 18193/3024 (6.016) | 19440/3010 (6.458) | 22000/3010 (7.309) |
| stride2_i32_m8_n64 | 2318/316 (7.335) | 2252/316 (7.127) | 2245/316 (7.104) |
| sum_i32_m8_n64 | 270/215 (1.256) | 256/215 (1.191) | 336/215 (1.563) |
| max_i32_m8_n64 | 279/230 (1.213) | 289/230 (1.257) | 369/230 (1.604) |
| saxpy_f32_m8_n64 | 2297/469 (4.898) | 2144/469 (4.571) | 2144/469 (4.571) |
| axpy_f64_m8_n64 | 2700/464 (5.819) | 2397/464 (5.166) | 2262/464 (4.875) |
| popcount_u64_m8_n64 | 621/358 (1.735) | 390/358 (1.089) | 292/358 (0.816) |
| gemv_f32_m8_8x64 | 32149/3576 (8.990) | 46327/3576 (12.955) | 46267/3576 (12.938) |
| gemm_f32_tile2_m8_8x8x8 | 20146/3006 (6.702) | 22657/3006 (7.537) | 27777/3006 (9.241) |
| softmax_poly6_f32_m2_n64 | 21530/3313 (6.499) | 20836/3313 (6.289) | 21230/3313 (6.408) |
| layernorm_f32_m2_n64 | 15916/1575 (10.105) | 15068/1575 (9.567) | 14840/1575 (9.422) |
| softmax_poly6_f32_m4_n64 | 20738/3376 (6.143) | 20916/3385 (6.179) | 22219/3376 (6.581) |
| layernorm_f32_m4_n64 | 15052/1558 (9.661) | 14760/1558 (9.474) | 14924/1558 (9.579) |
| dot_i8_m2_n64 | 371/302 (1.228) | 239/324 (0.738) | 230/324 (0.710) |
| dot_u8_m2_n64 | 346/303 (1.142) | 239/303 (0.789) | 230/303 (0.759) |
| dot_su8_m2_n64 | 366/359 (1.019) | 242/359 (0.674) | 233/359 (0.649) |
| dot_i16_m2_n64 | 600/389 (1.542) | 386/365 (1.058) | 285/365 (0.781) |
| dot_i32_m2_n64 | 1110/306 (3.627) | 682/306 (2.229) | 497/306 (1.624) |
| dot_i32_wacc2_m2_n64 | 1006/294 (3.422) | 612/294 (2.082) | 438/294 (1.490) |
| dot_i16_m4_n64 | 429/365 (1.175) | 318/365 (0.871) | 300/365 (0.822) |
| dot_i32_m4_n64 | 764/305 (2.505) | 506/305 (1.659) | 383/305 (1.256) |
| dot_i32_wacc2_m4_n64 | 706/297 (2.377) | 486/297 (1.636) | 407/297 (1.370) |
| dot_i8_acc2_m2_n64 | 328/426 (0.770) | 245/426 (0.575) | 223/426 (0.523) |
| dot_i16_acc2_m2_n64 | 550/433 (1.270) | 355/433 (0.820) | 273/433 (0.630) |
| dot_i32_acc2_m2_n64 | 999/366 (2.730) | 615/366 (1.680) | 418/366 (1.142) |
| dot_i64_acc2_m2_n64 | 1874/366 (5.120) | 1080/366 (2.951) | 734/366 (2.005) |
| dot_f32_ord_m2_n64 | 4545/503 (9.036) | 4202/503 (8.354) | 4031/503 (8.014) |
| dot_f32_acc2_m2_n64 | 3139/496 (6.329) | 3275/496 (6.603) | 4043/496 (8.151) |
| dot_f64_ord_m2_n64 | 5330/503 (10.596) | 4614/503 (9.173) | 4273/503 (8.495) |
| dot_f64_acc2_m2_n64 | 3627/498 (7.283) | 3203/498 (6.432) | 3345/498 (6.717) |
| dot_f16_acc2_m2_n64 | 3278/2938 (1.116) | 4026/2903 (1.387) | 5802/2903 (1.999) |
| dot_i8_acc2_m4_n64 | 263/426 (0.617) | 237/426 (0.556) | 225/426 (0.528) |
| dot_i16_acc2_m4_n64 | 405/430 (0.942) | 293/430 (0.681) | 274/430 (0.637) |
| dot_i32_acc2_m4_n64 | 685/365 (1.877) | 458/365 (1.255) | 363/365 (0.995) |
| dot_i64_acc2_m4_n64 | 1256/366 (3.432) | 796/366 (2.175) | 591/366 (1.615) |
| dot_f32_ord_m4_n64 | 4208/503 (8.366) | 4030/503 (8.012) | 3945/503 (7.843) |
| dot_f32_acc2_m4_n64 | 3303/496 (6.659) | 4068/496 (8.202) | 5839/496 (11.772) |
| dot_f64_ord_m4_n64 | 4628/501 (9.238) | 4272/501 (8.527) | 4102/501 (8.188) |
| dot_f64_acc2_m4_n64 | 3234/495 (6.533) | 3362/495 (6.792) | 4125/495 (8.333) |
| dot_f16_acc2_m4_n64 | 4033/2905 (1.388) | 5805/2905 (1.998) | 5801/2905 (1.997) |
| dot_i8_acc2_m8_n64 | 260/423 (0.615) | 234/426 (0.549) | 222/426 (0.521) |
| dot_i16_acc2_m8_n64 | 345/428 (0.806) | 295/428 (0.689) | 271/428 (0.633) |
| dot_i32_acc2_m8_n64 | 548/365 (1.501) | 411/365 (1.126) | 363/365 (0.995) |
| dot_i64_acc2_m8_n64 | 952/364 (2.615) | 662/364 (1.819) | 540/364 (1.484) |
| dot_f32_ord_m8_n64 | 4033/503 (8.018) | 3965/503 (7.883) | 3965/503 (7.883) |
| dot_f32_acc2_m8_n64 | 4058/496 (8.181) | 5825/496 (11.744) | 5817/496 (11.728) |
| dot_f64_ord_m8_n64 | 4279/500 (8.558) | 4101/500 (8.202) | 4016/500 (8.032) |
| dot_f64_acc2_m8_n64 | 3366/495 (6.800) | 4126/495 (8.335) | 5902/495 (11.923) |
| dot_f16_acc2_m8_n64 | 5814/2903 (2.003) | 5804/2903 (1.999) | 5800/2903 (1.998) |
| dot_f16_wacc2_m2_n64 | 4530/1448 (3.128) | 5294/1448 (3.656) | 7070/1448 (4.883) |
| dot_f16_convert_m2_n64 | 5757/1435 (4.012) | 6055/1435 (4.220) | 6893/1435 (4.803) |
| dot_f16_wacc2_m4_n64 | 5326/1435 (3.711) | 7075/1435 (4.930) | 7067/1435 (4.925) |
| dot_f16_convert_m4_n64 | 6048/1436 (4.212) | 6881/1436 (4.792) | 6877/1436 (4.789) |
