# S1 gate reconciliation measurements

This archived snapshot records the bound failures before the library repair.
See [the current measurements](s1d_measurements.md) for the repaired paths.

The reviewed gate `766d1d821` is merged. Its corrected baseline is unchanged. The ordinary exception count is **104**, down from the corrected baseline of 118 and the reviewed gate's current 117. No new ordinary exceptions exist. The 30 crossover workloads are bounded comparisons, alongside the nine original early-exit pairs.

Every bounded comparison uses the unchanged **vector <= scalar + 32 cycles** allowance. Membership is fixed at 33 workload names, or 99 comparisons over VLEN 128/256/512. Other `PAIR` rows and the five protected integer alternatives remain strict. The other 65 alternatives retain correctness and coverage checks.

All 471 results are correct. The three runs use the normal `vec_perf_bench_v128`, `_v256`, and `_v512` registry entries and production performance checker. Each has an isolated run directory, a clean model build, and a separate XML result. One frozen VLEN-agnostic binary was used throughout; its ELF SHA-256 is `a99043646a3cc7190e56b301ddd2585c305d3a2aa40f8d0cc2749c01e17745ef`. The shared measurement function is byte-identical to the reviewed gate, and both positive and negative compiled-boundary controls pass.

The measured source snapshot is `af12df86d8939ac7d8430d9de30b56338794dc1c`; raw RTL tree `611f774a65be32a2c466c434722d4b7830bc49ca`. Landed main `31ac54a1d` was subsequently merged. It changes two documentation files and removes obsolete packaging assertions; all 46 program/shared-source hashes and all 344 hardware-source hashes match the measured snapshot. The final raw RTL tree is `b20c034dc4a0ba0976ac9a3af01adc749d067a45`; this hash also covers documentation. The separate source manifest establishes hardware equivalence. At most two task containers ran, with at least 40 GiB available at each admission. The fixed-start DDR setup is latency/jitter/reorder 80/0/0 with seed 1.

**Performance failures: 4.**

The full fast suite passed 5,196 tests with two skips. The focused reference and gate checks passed 493 tests. Pre-commit and the public text check are recorded with the final commit in the external run logs.

| Workload | VLEN | Scalar | Vector | Overhead | Failure |
|---|---:|---:|---:|---:|---|
| memcmp_first_16 | 128 | 39 | 79 | +40 | fixed bound exceeded |
| memset_32 | 128 | 66 | 104 | +38 | fixed bound exceeded |
| strcpy_16 | 512 | 111 | 145 | +34 | fixed bound exceeded |
| memcmp_first_16 | 512 | 39 | 79 | +40 | fixed bound exceeded |

## All bounded comparisons

Cells show vector/scalar cycles and vector minus scalar; the allowance remains 32. String lengths count non-NUL characters, so copying includes a terminator byte.

| Workload | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| memcmp_equal_16 | 141/144 (-3) | 137/133 (+4) | 140/123 (+17) |
| memcmp_equal_32 | 226/216 (+10) | 229/216 (+13) | 241/216 (+25) |
| memcmp_equal_64 | 216/396 (-180) | 238/396 (-158) | 207/396 (-189) |
| memcmp_first_16 | 79/39 (+40) | 79/61 (+18) | 79/39 (+40) |
| memcmp_first_256 | 68/60 (+8) | 68/60 (+8) | 68/60 (+8) |
| memcmp_first_32 | 65/39 (+26) | 65/37 (+28) | 65/39 (+26) |
| memcmp_first_64 | 61/37 (+24) | 61/37 (+24) | 61/37 (+24) |
| memcmp_last_16 | 124/132 (-8) | 124/131 (-7) | 124/132 (-8) |
| memcmp_last_32 | 211/210 (+1) | 208/210 (-2) | 208/210 (-2) |
| memcmp_last_64 | 247/385 (-138) | 260/385 (-125) | 230/385 (-155) |
| memcpy_16 | 112/132 (-20) | 112/132 (-20) | 112/132 (-20) |
| memcpy_32 | 78/99 (-21) | 83/99 (-16) | 83/99 (-16) |
| memcpy_64 | 110/103 (+7) | 110/103 (+7) | 110/103 (+7) |
| memmove_16 | 95/140 (-45) | 95/124 (-29) | 95/124 (-29) |
| memmove_32 | 78/182 (-104) | 78/182 (-104) | 78/182 (-104) |
| memmove_64 | 96/323 (-227) | 96/316 (-220) | 96/323 (-227) |
| memset_16 | 88/87 (+1) | 88/87 (+1) | 88/87 (+1) |
| memset_32 | 104/66 (+38) | 83/66 (+17) | 83/66 (+17) |
| memset_64 | 83/102 (-19) | 84/102 (-18) | 84/102 (-18) |
| strchr_last_16 | 97/113 (-16) | 97/113 (-16) | 97/113 (-16) |
| strchr_last_32 | 141/207 (-66) | 139/191 (-52) | 139/191 (-52) |
| strchr_last_64 | 226/344 (-118) | 226/344 (-118) | 226/344 (-118) |
| strchr_miss_16 | 113/141 (-28) | 113/134 (-21) | 112/134 (-22) |
| strchr_miss_32 | 153/242 (-89) | 142/245 (-103) | 144/242 (-98) |
| strchr_miss_64 | 235/364 (-129) | 226/364 (-138) | 226/373 (-147) |
| strcpy_16 | 150/121 (+29) | 123/116 (+7) | 145/111 (+34) |
| strcpy_32 | 187/177 (+10) | 188/176 (+12) | 187/177 (+10) |
| strcpy_64 | 301/321 (-20) | 301/321 (-20) | 301/321 (-20) |
| strcpy_empty | 53/40 (+13) | 53/40 (+13) | 53/40 (+13) |
| strlen_16 | 107/109 (-2) | 107/92 (+15) | 104/106 (-2) |
| strlen_32 | 115/165 (-50) | 100/140 (-40) | 100/169 (-69) |
| strlen_64 | 140/248 (-108) | 140/248 (-108) | 140/248 (-108) |
| strlen_empty | 61/49 (+12) | 58/49 (+9) | 58/49 (+9) |

## Complete paired and alternative counts

All ratios are vector/scalar. The full machine-readable record is [s1c_measurements.json](s1c_measurements.json).

| Workload | Class | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---|---:|---:|---:|
| dot_i8_n64 | strict | 510/380 (1.342) | 305/380 (0.803) | 208/380 (0.547) |
| dot_u8_n64 | strict | 513/383 (1.339) | 305/383 (0.796) | 211/383 (0.551) |
| dot_su8_n64 | strict | 516/389 (1.326) | 308/389 (0.792) | 214/389 (0.550) |
| dot_i16_n64 | strict | 904/337 (2.682) | 508/332 (1.530) | 330/332 (0.994) |
| dot_i32_n64 | strict | 1832/328 (5.585) | 1000/330 (3.030) | 624/330 (1.891) |
| dot_i64_n64 | strict | 3527/389 (9.067) | 1863/389 (4.789) | 1110/389 (2.853) |
| dot_i8_wrap_n64 | strict | 478/451 (1.060) | 292/451 (0.647) | 212/451 (0.470) |
| dot_i16_wrap_n64 | strict | 862/440 (1.959) | 488/440 (1.109) | 324/440 (0.736) |
| dot_i32_wrap_n64 | strict | 1626/329 (4.942) | 876/330 (2.655) | 544/330 (1.648) |
| dot_i64_wrap_n64 | strict | 3168/328 (9.659) | 1662/328 (5.067) | 994/328 (3.030) |
| dot_f32_ord_n64 | strict | 5273/522 (10.102) | 4529/522 (8.676) | 4197/522 (8.040) |
| dot_f32_fma_n64 | strict | 3469/501 (6.924) | 2881/501 (5.750) | 2801/501 (5.591) |
| dot_f64_ord_n64 | strict | 6758/515 (13.122) | 5270/515 (10.233) | 4606/515 (8.944) |
| dot_f64_fma_n64 | strict | 4816/497 (9.690) | 3466/497 (6.974) | 2958/497 (5.952) |
| memcpy_256 | strict | 308/189 (1.630) | 215/189 (1.138) | 210/189 (1.111) |
| memset_256 | strict | 221/161 (1.373) | 157/161 (0.975) | 153/161 (0.950) |
| memmove_256 | strict | 326/1100 (0.296) | 228/1100 (0.207) | 228/1100 (0.207) |
| memcmp_equal_256 | strict | 373/1339 (0.279) | 261/1339 (0.195) | 260/1339 (0.194) |
| strlen_255 | strict | 7193/793 (9.071) | 7187/793 (9.063) | 7184/793 (9.059) |
| strchr_miss_255 | strict | 10035/1343 (7.472) | 10023/1343 (7.463) | 10016/1343 (7.458) |
| strcpy_255 | strict | 7611/1092 (6.970) | 7595/1092 (6.955) | 7588/1092 (6.949) |
| memcmp_first_256 | bounded | 68/60 (1.133) | 68/60 (1.133) | 68/60 (1.133) |
| memcmp_last_256 | strict | 418/1346 (0.311) | 286/1346 (0.212) | 280/1346 (0.208) |
| strchr_last_255 | strict | 10032/1322 (7.589) | 10022/1322 (7.581) | 10014/1322 (7.575) |
| strlen_empty | bounded | 61/49 (1.245) | 58/49 (1.184) | 58/49 (1.184) |
| strcpy_empty | bounded | 53/40 (1.325) | 53/40 (1.325) | 53/40 (1.325) |
| memcpy_8 | strict | 55/81 (0.679) | 55/81 (0.679) | 54/81 (0.667) |
| add_i32_n64 | strict | 2273/470 (4.836) | 1152/470 (2.451) | 656/470 (1.396) |
| stride2_i32_n64 | strict | 3153/342 (9.219) | 2648/342 (7.743) | 2420/342 (7.076) |
| sum_i32_n64 | strict | 916/242 (3.785) | 500/242 (2.066) | 315/242 (1.302) |
| max_i32_n64 | strict | 925/244 (3.791) | 509/244 (2.086) | 321/244 (1.316) |
| saxpy_f32_n64 | strict | 4230/489 (8.650) | 3059/489 (6.256) | 2539/489 (5.192) |
| axpy_f64_n64 | strict | 6566/480 (13.679) | 4232/480 (8.817) | 3190/480 (6.646) |
| gemv_f32_8x64 | strict | 27428/3577 (7.668) | 22724/3577 (6.353) | 22084/3577 (6.174) |
| gemm_f32_8x8x8 | strict | 22951/3278 (7.002) | 18911/3274 (5.776) | 18911/3274 (5.776) |
| softmax_poly6_f32_n64 | strict | 27835/3327 (8.366) | 24757/3327 (7.441) | 23302/3327 (7.004) |
| layernorm_f32_n64 | strict | 18009/1628 (11.062) | 15959/1627 (9.809) | 15079/1627 (9.268) |
| dot_i32_vwmacc_n64 | strict | 1631/304 (5.365) | 883/304 (2.905) | 555/304 (1.826) |
| dot_i32_vwmul_n64 | strict | 1831/293 (6.249) | 1002/293 (3.420) | 619/293 (2.113) |
| dot_i32_vmacc_n64 | strict | 1630/329 (4.954) | 880/329 (2.675) | 548/329 (1.666) |
| memcpy_m8_word_256 | strict | 300/212 (1.415) | 201/212 (0.948) | 202/212 (0.953) |
| memcpy_m1_word_256 | strict | 1497/185 (8.092) | 770/185 (4.162) | 450/185 (2.432) |
| dot_f16_fma_n64 | strict | 2901/2922 (0.993) | 2781/2922 (0.952) | 3089/2922 (1.057) |
| dot_f16_fwma_n64 | strict | 4746/1464 (3.242) | 4158/1464 (2.840) | 4038/1464 (2.758) |
| dot_f16_widen_n64 | strict | 6568/1421 (4.622) | 5900/1421 (4.152) | 5740/1421 (4.039) |
| popcount_u64_n64 | strict | 3207/326 (9.837) | 1620/334 (4.850) | 916/326 (2.810) |
| add_i32_m2_n64 | exploratory | 1196/466 (2.567) | 660/463 (1.425) | 407/466 (0.873) |
| stride2_i32_m2_n64 | exploratory | 2662/319 (8.345) | 2421/319 (7.589) | 2303/319 (7.219) |
| sum_i32_m2_n64 | exploratory | 559/225 (2.484) | 427/225 (1.898) | 387/225 (1.720) |
| max_i32_m2_n64 | exploratory | 569/222 (2.563) | 414/220 (1.882) | 395/220 (1.795) |
| saxpy_f32_m2_n64 | exploratory | 3094/471 (6.569) | 2541/471 (5.395) | 2280/471 (4.841) |
| axpy_f64_m2_n64 | exploratory | 4298/441 (9.746) | 3188/441 (7.229) | 2664/441 (6.041) |
| popcount_u64_m2_n64 | exploratory | 1681/306 (5.493) | 919/306 (3.003) | 563/306 (1.840) |
| gemv_f32_m2_8x64 | exploratory | 24781/3569 (6.943) | 25869/3569 (7.248) | 32014/3569 (8.970) |
| gemm_f32_tile4_m2_8x8x8 | exploratory | 17552/3253 (5.396) | 18161/3253 (5.583) | 19441/3253 (5.976) |
| add_i32_m4_n64 | exploratory | 695/468 (1.485) | 414/469 (0.883) | 307/468 (0.656) |
| stride2_i32_m4_n64 | exploratory | 2436/314 (7.758) | 2309/314 (7.354) | 2254/314 (7.178) |
| sum_i32_m4_n64 | exploratory | 367/215 (1.707) | 329/215 (1.530) | 336/215 (1.563) |
| max_i32_m4_n64 | exploratory | 375/222 (1.689) | 315/222 (1.419) | 359/222 (1.617) |
| saxpy_f32_m4_n64 | exploratory | 2563/472 (5.430) | 2277/472 (4.824) | 2142/472 (4.538) |
| axpy_f64_m4_n64 | exploratory | 3235/426 (7.594) | 2665/426 (6.256) | 2397/426 (5.627) |
| popcount_u64_m4_n64 | exploratory | 970/300 (3.233) | 571/309 (1.848) | 380/300 (1.267) |
| gemv_f32_m4_8x64 | exploratory | 25977/3568 (7.281) | 32046/3568 (8.982) | 46261/3568 (12.966) |
| gemm_f32_tile4_m4_8x8x8 | exploratory | 18196/3235 (5.625) | 19443/3235 (6.010) | 22003/3235 (6.802) |
| add_i32_m8_n64 | strict | 437/450 (0.971) | 286/452 (0.633) | 282/450 (0.627) |
| stride2_i32_m8_n64 | exploratory | 2318/317 (7.312) | 2253/317 (7.107) | 2246/317 (7.085) |
| sum_i32_m8_n64 | exploratory | 269/213 (1.263) | 255/213 (1.197) | 335/213 (1.573) |
| max_i32_m8_n64 | exploratory | 277/221 (1.253) | 263/221 (1.190) | 343/221 (1.552) |
| saxpy_f32_m8_n64 | exploratory | 2294/471 (4.870) | 2141/471 (4.546) | 2143/471 (4.550) |
| axpy_f64_m8_n64 | exploratory | 2698/421 (6.409) | 2397/421 (5.694) | 2262/421 (5.373) |
| popcount_u64_m8_n64 | exploratory | 619/299 (2.070) | 406/299 (1.358) | 296/303 (0.977) |
| gemv_f32_m8_8x64 | exploratory | 32144/3568 (9.009) | 46326/3568 (12.984) | 46262/3568 (12.966) |
| gemm_f32_tile2_m8_8x8x8 | exploratory | 20150/3235 (6.229) | 22662/3235 (7.005) | 27782/3235 (8.588) |
| softmax_poly6_f32_m2_n64 | exploratory | 21529/3271 (6.582) | 20833/3271 (6.369) | 21232/3274 (6.485) |
| layernorm_f32_m2_n64 | exploratory | 15914/1580 (10.072) | 15066/1574 (9.572) | 14836/1574 (9.426) |
| softmax_poly6_f32_m4_n64 | exploratory | 20736/3375 (6.144) | 20913/3375 (6.196) | 22217/3372 (6.589) |
| layernorm_f32_m4_n64 | exploratory | 15052/1574 (9.563) | 14756/1574 (9.375) | 14940/1574 (9.492) |
| dot_i8_m2_n64 | exploratory | 346/380 (0.911) | 252/380 (0.663) | 243/380 (0.639) |
| dot_u8_m2_n64 | exploratory | 350/364 (0.962) | 245/364 (0.673) | 234/364 (0.643) |
| dot_su8_m2_n64 | exploratory | 353/382 (0.924) | 268/362 (0.740) | 259/362 (0.715) |
| dot_i16_m2_n64 | exploratory | 604/308 (1.961) | 408/308 (1.325) | 282/308 (0.916) |
| dot_i32_m2_n64 | exploratory | 1112/304 (3.658) | 683/304 (2.247) | 473/304 (1.556) |
| dot_i32_wacc2_m2_n64 | exploratory | 989/293 (3.375) | 609/293 (2.078) | 435/293 (1.485) |
| dot_i8_m4_n64 | strict | 284/358 (0.793) | 244/361 (0.676) | 235/361 (0.651) |
| dot_u8_m4_n64 | strict | 275/356 (0.772) | 241/356 (0.677) | 232/356 (0.652) |
| dot_su8_m4_n64 | strict | 259/358 (0.723) | 239/358 (0.668) | 230/358 (0.642) |
| dot_i16_m4_n64 | exploratory | 448/305 (1.469) | 303/305 (0.993) | 285/305 (0.934) |
| dot_i32_m4_n64 | exploratory | 760/293 (2.594) | 529/293 (1.805) | 383/293 (1.307) |
| dot_i32_wacc2_m4_n64 | exploratory | 702/293 (2.396) | 484/293 (1.652) | 403/293 (1.375) |
| dot_i8_acc2_m2_n64 | strict | 329/426 (0.772) | 235/426 (0.552) | 223/426 (0.523) |
| dot_i16_acc2_m2_n64 | exploratory | 548/442 (1.240) | 359/428 (0.839) | 272/428 (0.636) |
| dot_i32_acc2_m2_n64 | exploratory | 983/312 (3.151) | 598/312 (1.917) | 418/312 (1.340) |
| dot_i64_acc2_m2_n64 | exploratory | 1856/305 (6.085) | 1084/305 (3.554) | 712/305 (2.334) |
| dot_f32_ord_m2_n64 | exploratory | 4553/501 (9.088) | 4205/501 (8.393) | 4035/501 (8.054) |
| dot_f32_acc2_m2_n64 | exploratory | 3135/496 (6.321) | 3271/501 (6.529) | 4039/501 (8.062) |
| dot_f64_ord_m2_n64 | exploratory | 5312/513 (10.355) | 4616/513 (8.998) | 4276/513 (8.335) |
| dot_f64_acc2_m2_n64 | exploratory | 3626/492 (7.370) | 3202/492 (6.508) | 3346/492 (6.801) |
| dot_f16_acc2_m2_n64 | exploratory | 3262/2919 (1.118) | 4027/2918 (1.380) | 5806/2918 (1.990) |
| dot_i8_acc2_m4_n64 | strict | 258/430 (0.600) | 235/430 (0.547) | 220/430 (0.512) |
| dot_i16_acc2_m4_n64 | strict | 412/428 (0.963) | 307/428 (0.717) | 286/428 (0.668) |
| dot_i32_acc2_m4_n64 | exploratory | 681/308 (2.211) | 455/308 (1.477) | 358/308 (1.162) |
| dot_i64_acc2_m4_n64 | exploratory | 1250/305 (4.098) | 795/306 (2.598) | 585/306 (1.912) |
| dot_f32_ord_m4_n64 | exploratory | 4232/501 (8.447) | 4044/501 (8.072) | 3945/501 (7.874) |
| dot_f32_acc2_m4_n64 | exploratory | 3303/492 (6.713) | 4063/488 (8.326) | 5818/488 (11.922) |
| dot_f64_ord_m4_n64 | exploratory | 4642/500 (9.284) | 4286/500 (8.572) | 4116/500 (8.232) |
| dot_f64_acc2_m4_n64 | exploratory | 3228/492 (6.561) | 3356/492 (6.821) | 4141/492 (8.417) |
| dot_f16_acc2_m4_n64 | exploratory | 4034/2903 (1.390) | 5805/2903 (2.000) | 5801/2903 (1.998) |
| dot_i8_acc2_m8_n64 | strict | 258/430 (0.600) | 232/430 (0.540) | 220/430 (0.512) |
| dot_i16_acc2_m8_n64 | strict | 344/423 (0.813) | 294/423 (0.695) | 270/423 (0.638) |
| dot_i32_acc2_m8_n64 | exploratory | 548/308 (1.779) | 411/308 (1.334) | 366/308 (1.188) |
| dot_i64_acc2_m8_n64 | exploratory | 952/293 (3.249) | 664/305 (2.177) | 547/325 (1.683) |
| dot_f32_ord_m8_n64 | exploratory | 4048/501 (8.080) | 3959/501 (7.902) | 3944/501 (7.872) |
| dot_f32_acc2_m8_n64 | exploratory | 4057/492 (8.246) | 5829/492 (11.848) | 5821/492 (11.831) |
| dot_f64_ord_m8_n64 | exploratory | 4299/495 (8.685) | 4102/495 (8.287) | 4017/495 (8.115) |
| dot_f64_acc2_m8_n64 | exploratory | 3383/492 (6.876) | 4143/492 (8.421) | 5930/492 (12.053) |
| dot_f16_acc2_m8_n64 | exploratory | 5814/2903 (2.003) | 5804/2903 (1.999) | 5821/2903 (2.005) |
| dot_f16_wacc2_m2_n64 | exploratory | 4538/1437 (3.158) | 5301/1437 (3.689) | 7069/1437 (4.919) |
| dot_f16_convert_m2_n64 | exploratory | 5759/1421 (4.053) | 6038/1421 (4.249) | 6895/1421 (4.852) |
| dot_f16_wacc2_m4_n64 | exploratory | 5315/1420 (3.743) | 7071/1420 (4.980) | 7064/1420 (4.975) |
| dot_f16_convert_m4_n64 | exploratory | 6050/1421 (4.258) | 6884/1421 (4.844) | 6880/1421 (4.842) |
| memcpy_16 | bounded | 112/132 (0.848) | 112/132 (0.848) | 112/132 (0.848) |
| memset_16 | bounded | 88/87 (1.011) | 88/87 (1.011) | 88/87 (1.011) |
| memmove_16 | bounded | 95/140 (0.679) | 95/124 (0.766) | 95/124 (0.766) |
| memcmp_equal_16 | bounded | 141/144 (0.979) | 137/133 (1.030) | 140/123 (1.138) |
| strlen_16 | bounded | 107/109 (0.982) | 107/92 (1.163) | 104/106 (0.981) |
| strchr_miss_16 | bounded | 113/141 (0.801) | 113/134 (0.843) | 112/134 (0.836) |
| strcpy_16 | bounded | 150/121 (1.240) | 123/116 (1.060) | 145/111 (1.306) |
| memcmp_first_16 | bounded | 79/39 (2.026) | 79/61 (1.295) | 79/39 (2.026) |
| memcmp_last_16 | bounded | 124/132 (0.939) | 124/131 (0.947) | 124/132 (0.939) |
| strchr_last_16 | bounded | 97/113 (0.858) | 97/113 (0.858) | 97/113 (0.858) |
| memcpy_32 | bounded | 78/99 (0.788) | 83/99 (0.838) | 83/99 (0.838) |
| memset_32 | bounded | 104/66 (1.576) | 83/66 (1.258) | 83/66 (1.258) |
| memmove_32 | bounded | 78/182 (0.429) | 78/182 (0.429) | 78/182 (0.429) |
| memcmp_equal_32 | bounded | 226/216 (1.046) | 229/216 (1.060) | 241/216 (1.116) |
| strlen_32 | bounded | 115/165 (0.697) | 100/140 (0.714) | 100/169 (0.592) |
| strchr_miss_32 | bounded | 153/242 (0.632) | 142/245 (0.580) | 144/242 (0.595) |
| strcpy_32 | bounded | 187/177 (1.056) | 188/176 (1.068) | 187/177 (1.056) |
| memcmp_first_32 | bounded | 65/39 (1.667) | 65/37 (1.757) | 65/39 (1.667) |
| memcmp_last_32 | bounded | 211/210 (1.005) | 208/210 (0.990) | 208/210 (0.990) |
| strchr_last_32 | bounded | 141/207 (0.681) | 139/191 (0.728) | 139/191 (0.728) |
| memcpy_64 | bounded | 110/103 (1.068) | 110/103 (1.068) | 110/103 (1.068) |
| memset_64 | bounded | 83/102 (0.814) | 84/102 (0.824) | 84/102 (0.824) |
| memmove_64 | bounded | 96/323 (0.297) | 96/316 (0.304) | 96/323 (0.297) |
| memcmp_equal_64 | bounded | 216/396 (0.545) | 238/396 (0.601) | 207/396 (0.523) |
| strlen_64 | bounded | 140/248 (0.565) | 140/248 (0.565) | 140/248 (0.565) |
| strchr_miss_64 | bounded | 235/364 (0.646) | 226/364 (0.621) | 226/373 (0.606) |
| strcpy_64 | bounded | 301/321 (0.938) | 301/321 (0.938) | 301/321 (0.938) |
| memcmp_first_64 | bounded | 61/37 (1.649) | 61/37 (1.649) | 61/37 (1.649) |
| memcmp_last_64 | bounded | 247/385 (0.642) | 260/385 (0.675) | 230/385 (0.597) |
| strchr_last_64 | bounded | 226/344 (0.657) | 226/344 (0.657) | 226/344 (0.657) |
| aes128_expand | strict | 1170/4197 (0.279) | 1170/4193 (0.279) | 1194/4193 (0.285) |
| aes256_expand | strict | 1668/5555 (0.300) | 1668/5555 (0.300) | 1668/5555 (0.300) |
| aes128_encrypt_16 | strict | 1174/5068 (0.232) | 1174/5068 (0.232) | 1174/5068 (0.232) |
| aes256_encrypt_16 | strict | 1568/7045 (0.223) | 1552/7045 (0.220) | 1551/7045 (0.220) |
| ghash_64 | strict | 607/113661 (0.005) | 607/113661 (0.005) | 607/113659 (0.005) |
| sha256_block_64 | strict | 4231/2859 (1.480) | 4231/2859 (1.480) | 4231/2859 (1.480) |
| aes128_gcm_64 | strict | 8704/175198 (0.050) | 8693/175211 (0.050) | 8693/175206 (0.050) |

## Change from the earlier software snapshot

464 of 471 exact ratios changed from VECS1B. That comparison includes the main merge, reviewed benchmark corrections and scalar short-compare change; it is not an identical-binary hardware comparison. The JSON lists every old and new scalar/vector count. The archived [VECS1B report](s1_measurements.md) retains its earlier control runs and policy for context.
