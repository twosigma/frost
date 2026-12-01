# Short-input library measurements

The fixed allowance remains **32 cycles**; the largest observed overhead across all 99 bounded comparisons is **30 cycles**. The ordinary exception list contains **104** entries, compared with 104 before this change. No new exceptions are permitted. All 471 outputs are correct. The three normal production-gate runs use main `31ac54a1d` and one frozen executable, ELF SHA-256 `a374ab8ee087079b74ced3bd75b766bc3fabc324a149feeed9eaaf92bd528caf`.

**Remaining failures: 0.**

## Scalar boundaries and their evidence

The thresholds are VLEN-independent. The earlier [VECS1C measurements](s1c_measurements.md) supply the before counts; the tables below supply the after counts at all three widths.

- `memcmp`: retain the 32-byte scalar limit and an eight-byte scalar prefix for longer inputs. The earlier 32-byte equal/last cases met the bound at every width, while the vector 64-byte equal/last cases beat scalar. A first-byte mismatch now falls through to a local return before dispatch. Aligned inputs then compare bounded scalar words; shifts select the exact first differing byte. Byte fallbacks handle other alignments and remainders. No load extends beyond the requested length.
- `memset`: retain scalar stores through 64 bytes. Its earlier 64-byte scalar path won at every width, so that row stays on the scalar path. Packed-register word stores and a pointer-end loop remove repeated length updates from the 32-byte case. Inputs above 64 retain the exact original entry and vector-block bytes.
- `strcpy`: retain a scalar prefix of 65 bytes, covering 64 characters plus NUL. An isolated 17-byte return tier still cost 155 vector cycles against 111 scalar at VLEN512 and was rejected. The selected aligned path probes page-contained eight-byte words, tests for NUL, and stores a whole word only when all eight bytes are nonzero. A detected NUL word is copied byte by byte through the terminator. Unaligned inputs retain an unrolled byte prefix. The earlier 64-character scalar path won at all widths, so this boundary retains those inputs in scalar code. Empty input returns before word probing. The first vector chunk remains 16 bytes, and later chunks 64.

Function footprints retain the earlier placement. Every function address and every DDR loadable byte outside the three edited routines is unchanged; the `memset` vector block and `strcpy` vector block are byte-identical. This isolates the library edit while retaining the existing scalar implementations, shared measurement function, inputs and build flags.

## All bounded rows

Cells show vector/scalar cycles and vector minus scalar. String sizes count non-NUL characters.

| Workload | VLEN128 | VLEN256 | VLEN512 |
|---|---:|---:|---:|
| memcmp_equal_16 | 118/144 (-26) | 109/133 (-24) | 111/123 (-12) |
| memcmp_equal_32 | 107/216 (-109) | 118/216 (-98) | 125/216 (-91) |
| memcmp_equal_64 | 186/396 (-210) | 214/396 (-182) | 216/396 (-180) |
| memcmp_first_16 | 69/39 (+30) | 69/61 (+8) | 69/39 (+30) |
| memcmp_first_256 | 61/50 (+11) | 61/50 (+11) | 61/50 (+11) |
| memcmp_first_32 | 59/37 (+22) | 59/39 (+20) | 59/37 (+22) |
| memcmp_first_64 | 57/37 (+20) | 57/37 (+20) | 57/37 (+20) |
| memcmp_last_16 | 100/133 (-33) | 100/132 (-32) | 100/133 (-33) |
| memcmp_last_32 | 106/206 (-100) | 113/206 (-93) | 106/206 (-100) |
| memcmp_last_64 | 247/371 (-124) | 210/371 (-161) | 207/371 (-164) |
| memcpy_16 | 112/133 (-21) | 112/132 (-20) | 112/111 (+1) |
| memcpy_32 | 78/95 (-17) | 83/95 (-12) | 83/95 (-12) |
| memcpy_64 | 110/103 (+7) | 110/99 (+11) | 110/99 (+11) |
| memmove_16 | 95/140 (-45) | 95/124 (-29) | 95/120 (-25) |
| memmove_32 | 78/182 (-104) | 78/182 (-104) | 78/182 (-104) |
| memmove_64 | 96/338 (-242) | 96/338 (-242) | 96/338 (-242) |
| memset_16 | 77/87 (-10) | 77/87 (-10) | 77/87 (-10) |
| memset_32 | 90/66 (+24) | 94/66 (+28) | 73/66 (+7) |
| memset_64 | 86/102 (-16) | 86/102 (-16) | 86/102 (-16) |
| strchr_last_16 | 95/108 (-13) | 95/108 (-13) | 95/108 (-13) |
| strchr_last_32 | 141/207 (-66) | 137/193 (-56) | 137/189 (-52) |
| strchr_last_64 | 223/344 (-121) | 223/344 (-121) | 223/344 (-121) |
| strchr_miss_16 | 113/141 (-28) | 113/134 (-21) | 112/134 (-22) |
| strchr_miss_32 | 153/245 (-92) | 142/241 (-99) | 143/245 (-102) |
| strchr_miss_64 | 243/363 (-120) | 230/364 (-134) | 230/372 (-142) |
| strcpy_16 | 118/121 (-3) | 107/123 (-16) | 93/111 (-18) |
| strcpy_32 | 113/177 (-64) | 111/196 (-85) | 113/177 (-64) |
| strcpy_64 | 166/319 (-153) | 162/319 (-157) | 166/319 (-153) |
| strcpy_empty | 48/40 (+8) | 48/40 (+8) | 48/40 (+8) |
| strlen_16 | 107/109 (-2) | 107/92 (+15) | 104/106 (-2) |
| strlen_32 | 118/170 (-52) | 118/140 (-22) | 118/170 (-52) |
| strlen_64 | 140/250 (-110) | 140/248 (-108) | 140/248 (-108) |
| strlen_empty | 61/49 (+12) | 58/49 (+9) | 58/49 (+9) |

## Required previous winners

97 comparisons previously won and are required to retain their wins: strict rows, original workloads, and 64-byte-or-larger memory/string rows. The full JSON lists every before/after count. Raw cycle increases are shown separately below, even when the scalar comparison remains a win.

| Workload | VLEN | Previous vector/scalar | New vector/scalar |
|---|---:|---:|---:|
| memset_64 | 128 | 83/102 | 86/102 |
| strchr_miss_64 | 128 | 235/364 | 243/363 |
| memcpy_m8_word_256 | 256 | 201/212 | 202/212 |
| memset_64 | 256 | 84/102 | 86/102 |
| strchr_miss_64 | 256 | 226/364 | 230/364 |
| memset_64 | 512 | 84/102 | 86/102 |
| memcmp_equal_64 | 512 | 207/396 | 216/396 |
| strchr_miss_64 | 512 | 226/373 | 230/372 |

## Complete results

| Workload | Class | VLEN128 | VLEN256 | VLEN512 |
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
| memcmp_equal_256 | strict | 352/1339 (0.263) | 240/1339 (0.179) | 234/1339 (0.175) |
| strlen_255 | strict | 7193/793 (9.071) | 7187/793 (9.063) | 7184/793 (9.059) |
| strchr_miss_255 | strict | 10035/1343 (7.472) | 10023/1343 (7.463) | 10016/1343 (7.458) |
| strcpy_255 | strict | 7421/1092 (6.796) | 7405/1092 (6.781) | 7398/1092 (6.775) |
| memcmp_first_256 | bounded | 61/50 (1.220) | 61/50 (1.220) | 61/50 (1.220) |
| memcmp_last_256 | strict | 390/1343 (0.290) | 261/1343 (0.194) | 255/1343 (0.190) |
| strchr_last_255 | strict | 10032/1322 (7.589) | 10022/1322 (7.581) | 10014/1322 (7.575) |
| strlen_empty | bounded | 61/49 (1.245) | 58/49 (1.184) | 58/49 (1.184) |
| strcpy_empty | bounded | 48/40 (1.200) | 48/40 (1.200) | 48/40 (1.200) |
| memcpy_8 | strict | 55/79 (0.696) | 55/79 (0.696) | 54/79 (0.684) |
| add_i32_n64 | strict | 2273/470 (4.836) | 1152/470 (2.451) | 656/470 (1.396) |
| stride2_i32_n64 | strict | 3153/342 (9.219) | 2648/342 (7.743) | 2420/342 (7.076) |
| sum_i32_n64 | strict | 916/242 (3.785) | 500/242 (2.066) | 314/242 (1.298) |
| max_i32_n64 | strict | 925/244 (3.791) | 509/244 (2.086) | 321/244 (1.316) |
| saxpy_f32_n64 | strict | 4230/489 (8.650) | 3059/489 (6.256) | 2539/489 (5.192) |
| axpy_f64_n64 | strict | 6566/480 (13.679) | 4233/480 (8.819) | 3190/480 (6.646) |
| gemv_f32_8x64 | strict | 27428/3577 (7.668) | 22724/3577 (6.353) | 22084/3577 (6.174) |
| gemm_f32_8x8x8 | strict | 22951/3278 (7.002) | 18911/3274 (5.776) | 18911/3274 (5.776) |
| softmax_poly6_f32_n64 | strict | 27835/3327 (8.366) | 24757/3327 (7.441) | 23302/3327 (7.004) |
| layernorm_f32_n64 | strict | 18009/1628 (11.062) | 15959/1627 (9.809) | 15079/1627 (9.268) |
| dot_i32_vwmacc_n64 | strict | 1631/304 (5.365) | 883/304 (2.905) | 555/304 (1.826) |
| dot_i32_vwmul_n64 | strict | 1831/293 (6.249) | 1002/293 (3.420) | 619/293 (2.113) |
| dot_i32_vmacc_n64 | strict | 1630/329 (4.954) | 880/329 (2.675) | 548/329 (1.666) |
| memcpy_m8_word_256 | strict | 298/212 (1.406) | 202/212 (0.953) | 202/212 (0.953) |
| memcpy_m1_word_256 | strict | 1497/185 (8.092) | 770/185 (4.162) | 450/185 (2.432) |
| dot_f16_fma_n64 | strict | 2901/2922 (0.993) | 2781/2922 (0.952) | 3089/2922 (1.057) |
| dot_f16_fwma_n64 | strict | 4746/1464 (3.242) | 4158/1464 (2.840) | 4038/1464 (2.758) |
| dot_f16_widen_n64 | strict | 6568/1421 (4.622) | 5900/1421 (4.152) | 5740/1421 (4.039) |
| popcount_u64_n64 | strict | 3207/326 (9.837) | 1620/334 (4.850) | 916/326 (2.810) |
| add_i32_m2_n64 | exploratory | 1196/466 (2.567) | 660/463 (1.425) | 407/466 (0.873) |
| stride2_i32_m2_n64 | exploratory | 2662/319 (8.345) | 2421/319 (7.589) | 2303/319 (7.219) |
| sum_i32_m2_n64 | exploratory | 559/225 (2.484) | 427/225 (1.898) | 387/225 (1.720) |
| max_i32_m2_n64 | exploratory | 569/222 (2.563) | 411/220 (1.868) | 395/220 (1.795) |
| saxpy_f32_m2_n64 | exploratory | 3094/471 (6.569) | 2541/471 (5.395) | 2280/471 (4.841) |
| axpy_f64_m2_n64 | exploratory | 4298/441 (9.746) | 3188/441 (7.229) | 2664/441 (6.041) |
| popcount_u64_m2_n64 | exploratory | 1681/306 (5.493) | 919/306 (3.003) | 563/306 (1.840) |
| gemv_f32_m2_8x64 | exploratory | 24781/3569 (6.943) | 25869/3569 (7.248) | 32014/3569 (8.970) |
| gemm_f32_tile4_m2_8x8x8 | exploratory | 17552/3253 (5.396) | 18161/3253 (5.583) | 19441/3253 (5.976) |
| add_i32_m4_n64 | exploratory | 695/468 (1.485) | 414/469 (0.883) | 282/468 (0.603) |
| stride2_i32_m4_n64 | exploratory | 2436/314 (7.758) | 2309/314 (7.354) | 2254/314 (7.178) |
| sum_i32_m4_n64 | exploratory | 367/215 (1.707) | 307/215 (1.428) | 357/215 (1.660) |
| max_i32_m4_n64 | exploratory | 400/222 (1.802) | 315/222 (1.419) | 359/222 (1.617) |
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
| popcount_u64_m8_n64 | exploratory | 619/299 (2.070) | 414/299 (1.385) | 296/303 (0.977) |
| gemv_f32_m8_8x64 | exploratory | 32144/3568 (9.009) | 46326/3568 (12.984) | 46262/3568 (12.966) |
| gemm_f32_tile2_m8_8x8x8 | exploratory | 20150/3235 (6.229) | 22662/3235 (7.005) | 27782/3235 (8.588) |
| softmax_poly6_f32_m2_n64 | exploratory | 21529/3271 (6.582) | 20833/3271 (6.369) | 21232/3271 (6.491) |
| layernorm_f32_m2_n64 | exploratory | 15914/1580 (10.072) | 15066/1574 (9.572) | 14836/1574 (9.426) |
| softmax_poly6_f32_m4_n64 | exploratory | 20736/3375 (6.144) | 20913/3375 (6.196) | 22217/3372 (6.589) |
| layernorm_f32_m4_n64 | exploratory | 15052/1574 (9.563) | 14756/1574 (9.375) | 14927/1574 (9.483) |
| dot_i8_m2_n64 | exploratory | 346/380 (0.911) | 252/380 (0.663) | 255/380 (0.671) |
| dot_u8_m2_n64 | exploratory | 350/364 (0.962) | 245/364 (0.673) | 234/364 (0.643) |
| dot_su8_m2_n64 | exploratory | 366/382 (0.958) | 281/362 (0.776) | 272/362 (0.751) |
| dot_i16_m2_n64 | exploratory | 604/308 (1.961) | 408/308 (1.325) | 282/308 (0.916) |
| dot_i32_m2_n64 | exploratory | 1112/304 (3.658) | 683/304 (2.247) | 497/304 (1.635) |
| dot_i32_wacc2_m2_n64 | exploratory | 989/293 (3.375) | 609/293 (2.078) | 435/293 (1.485) |
| dot_i8_m4_n64 | strict | 284/361 (0.787) | 244/361 (0.676) | 235/361 (0.651) |
| dot_u8_m4_n64 | strict | 275/356 (0.772) | 241/356 (0.677) | 232/356 (0.652) |
| dot_su8_m4_n64 | strict | 259/358 (0.723) | 239/358 (0.668) | 230/358 (0.642) |
| dot_i16_m4_n64 | exploratory | 430/305 (1.410) | 303/305 (0.993) | 285/305 (0.934) |
| dot_i32_m4_n64 | exploratory | 760/293 (2.594) | 529/293 (1.805) | 383/293 (1.307) |
| dot_i32_wacc2_m4_n64 | exploratory | 702/293 (2.396) | 484/293 (1.652) | 403/293 (1.375) |
| dot_i8_acc2_m2_n64 | strict | 329/426 (0.772) | 235/426 (0.552) | 223/426 (0.523) |
| dot_i16_acc2_m2_n64 | exploratory | 548/442 (1.240) | 359/428 (0.839) | 272/428 (0.636) |
| dot_i32_acc2_m2_n64 | exploratory | 983/312 (3.151) | 598/312 (1.917) | 418/312 (1.340) |
| dot_i64_acc2_m2_n64 | exploratory | 1856/305 (6.085) | 1084/305 (3.554) | 712/305 (2.334) |
| dot_f32_ord_m2_n64 | exploratory | 4553/522 (8.722) | 4205/522 (8.056) | 4035/501 (8.054) |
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
| dot_f32_ord_m8_n64 | exploratory | 4045/501 (8.074) | 3959/501 (7.902) | 3944/501 (7.872) |
| dot_f32_acc2_m8_n64 | exploratory | 4057/492 (8.246) | 5829/492 (11.848) | 5821/492 (11.831) |
| dot_f64_ord_m8_n64 | exploratory | 4299/495 (8.685) | 4102/495 (8.287) | 4017/495 (8.115) |
| dot_f64_acc2_m8_n64 | exploratory | 3383/492 (6.876) | 4143/492 (8.421) | 5905/492 (12.002) |
| dot_f16_acc2_m8_n64 | exploratory | 5814/2903 (2.003) | 5804/2903 (1.999) | 5821/2903 (2.005) |
| dot_f16_wacc2_m2_n64 | exploratory | 4538/1437 (3.158) | 5301/1437 (3.689) | 7069/1437 (4.919) |
| dot_f16_convert_m2_n64 | exploratory | 5759/1421 (4.053) | 6038/1421 (4.249) | 6895/1421 (4.852) |
| dot_f16_wacc2_m4_n64 | exploratory | 5315/1420 (3.743) | 7071/1420 (4.980) | 7064/1420 (4.975) |
| dot_f16_convert_m4_n64 | exploratory | 6050/1421 (4.258) | 6884/1421 (4.844) | 6880/1421 (4.842) |
| memcpy_16 | bounded | 112/133 (0.842) | 112/132 (0.848) | 112/111 (1.009) |
| memset_16 | bounded | 77/87 (0.885) | 77/87 (0.885) | 77/87 (0.885) |
| memmove_16 | bounded | 95/140 (0.679) | 95/124 (0.766) | 95/120 (0.792) |
| memcmp_equal_16 | bounded | 118/144 (0.819) | 109/133 (0.820) | 111/123 (0.902) |
| strlen_16 | bounded | 107/109 (0.982) | 107/92 (1.163) | 104/106 (0.981) |
| strchr_miss_16 | bounded | 113/141 (0.801) | 113/134 (0.843) | 112/134 (0.836) |
| strcpy_16 | bounded | 118/121 (0.975) | 107/123 (0.870) | 93/111 (0.838) |
| memcmp_first_16 | bounded | 69/39 (1.769) | 69/61 (1.131) | 69/39 (1.769) |
| memcmp_last_16 | bounded | 100/133 (0.752) | 100/132 (0.758) | 100/133 (0.752) |
| strchr_last_16 | bounded | 95/108 (0.880) | 95/108 (0.880) | 95/108 (0.880) |
| memcpy_32 | bounded | 78/95 (0.821) | 83/95 (0.874) | 83/95 (0.874) |
| memset_32 | bounded | 90/66 (1.364) | 94/66 (1.424) | 73/66 (1.106) |
| memmove_32 | bounded | 78/182 (0.429) | 78/182 (0.429) | 78/182 (0.429) |
| memcmp_equal_32 | bounded | 107/216 (0.495) | 118/216 (0.546) | 125/216 (0.579) |
| strlen_32 | bounded | 118/170 (0.694) | 118/140 (0.843) | 118/170 (0.694) |
| strchr_miss_32 | bounded | 153/245 (0.624) | 142/241 (0.589) | 143/245 (0.584) |
| strcpy_32 | bounded | 113/177 (0.638) | 111/196 (0.566) | 113/177 (0.638) |
| memcmp_first_32 | bounded | 59/37 (1.595) | 59/39 (1.513) | 59/37 (1.595) |
| memcmp_last_32 | bounded | 106/206 (0.515) | 113/206 (0.549) | 106/206 (0.515) |
| strchr_last_32 | bounded | 141/207 (0.681) | 137/193 (0.710) | 137/189 (0.725) |
| memcpy_64 | bounded | 110/103 (1.068) | 110/99 (1.111) | 110/99 (1.111) |
| memset_64 | bounded | 86/102 (0.843) | 86/102 (0.843) | 86/102 (0.843) |
| memmove_64 | bounded | 96/338 (0.284) | 96/338 (0.284) | 96/338 (0.284) |
| memcmp_equal_64 | bounded | 186/396 (0.470) | 214/396 (0.540) | 216/396 (0.545) |
| strlen_64 | bounded | 140/250 (0.560) | 140/248 (0.565) | 140/248 (0.565) |
| strchr_miss_64 | bounded | 243/363 (0.669) | 230/364 (0.632) | 230/372 (0.618) |
| strcpy_64 | bounded | 166/319 (0.520) | 162/319 (0.508) | 166/319 (0.520) |
| memcmp_first_64 | bounded | 57/37 (1.541) | 57/37 (1.541) | 57/37 (1.541) |
| memcmp_last_64 | bounded | 247/371 (0.666) | 210/371 (0.566) | 207/371 (0.558) |
| strchr_last_64 | bounded | 223/344 (0.648) | 223/344 (0.648) | 223/344 (0.648) |
| aes128_expand | strict | 1170/4197 (0.279) | 1170/4193 (0.279) | 1194/4193 (0.285) |
| aes256_expand | strict | 1668/5555 (0.300) | 1668/5555 (0.300) | 1668/5555 (0.300) |
| aes128_encrypt_16 | strict | 1174/5068 (0.232) | 1174/5068 (0.232) | 1174/5068 (0.232) |
| aes256_encrypt_16 | strict | 1568/7045 (0.223) | 1552/7045 (0.220) | 1551/7045 (0.220) |
| ghash_64 | strict | 607/113659 (0.005) | 607/113661 (0.005) | 607/113659 (0.005) |
| sha256_block_64 | strict | 4231/2859 (1.480) | 4231/2859 (1.480) | 4231/2859 (1.480) |
| aes128_gcm_64 | strict | 8704/175198 (0.050) | 8693/175211 (0.050) | 8693/175206 (0.050) |

116 of 471 exact ratios changed from VECS1C; [s1d_measurements.json](s1d_measurements.json) records every old and new numerator and denominator. No RTL or scalar baseline changed. All simulations and checks used the supplied container wrapper, with at most two active task containers and at least 40 GiB available at each admission.

## Correctness and checks

The string reference suite passes at VLEN 128, 256 and 512, including the 128-bit-build/256-bit-runtime and 128-bit-build/512-bit-runtime configurations. It covers zero and one-byte inputs, all eight start alignments, every early mismatch, page-crossing starts and guard bytes. The full fast suite repeats these checks on the final tree and passes: 5,196 passed, two skipped.

Matched-ISA reference instruction counts for the CLI `VT_QUICK` string sweep are:

| VLEN | Reference instructions |
|---|---:|
| 128 | 85,519,537 |
| 256 | 85,515,427 |
| 512 | 85,514,893 |

The CLI correctness-test watchdog becomes 860,000,000 cycles under the existing ten-cycles-per-instruction rule, rounded up to ten million. This planning ceiling is independent of the unchanged 32-cycle performance allowance and the unchanged performance-run watchdog.
