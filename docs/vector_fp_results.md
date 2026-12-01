# Shared vector arithmetic measurements

The E7 arithmetic revision is `c6f94f886a1472eed676e632463e879f35d0b46c`,
compared with the two-lane checkpoint `192b8945d603925825c34cd6f4c5096ab77c7fdc`.
Both retain two lanes and execute the same frozen benchmark image. Smaller
vector/scalar cycle ratios are better. The [implementation design](vector_fp_next.md)
describes the shared F/D pipeline and the separate FP16 path.

Exact counts and reproducibility metadata are retained in the accompanying
[results JSON](vector_fp_results.json).

## Frozen cycle comparisons

| FP workload | VLEN 128 (two → e7) | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| dot_f32_ord_n64 | 6.396648 → 5.204842 | 4.549348 → 3.476723 | 3.700186 → 2.687151 |
| dot_f32_fma_n64 | 4.046185 → 3.724900 | 2.399598 → 2.142570 | 1.909639 → 1.588353 |
| dot_f64_ord_n64 | 10.553606 → 9.056530 | 6.686160 → 5.438596 | 4.908382 → 3.785575 |
| dot_f64_fma_n64 | 7.550898 → 7.007984 | 4.025948 → 3.706587 | 2.548902 → 2.293413 |
| saxpy_f32_n64 | 5.393145 → 5.135081 | 2.764113 → 2.635081 | 1.578629 → 1.514113 |
| axpy_f64_n64 | 11.031315 → 10.496868 | 5.586639 → 5.319415 | 3.133612 → 3.000000 |
| gemv_f32_8x64 | 4.417806 → 4.060564 | 2.586938 → 2.301144 | 2.042143 → 1.684901 |
| gemm_f32_8x8x8 | 3.481494 → 3.140047 | 1.791722 → 1.620828 | 1.791722 → 1.620828 |
| softmax_poly6_f32_n64 | 3.262177 → 2.800361 | 1.965123 → 1.657246 | 1.342754 → 1.111846 |
| layernorm_f32_n64 | 5.367809 → 4.349449 | 3.643207 → 2.820685 | 2.869645 → 2.145043 |
| dot_f16_fma_n64 | 0.414709 → 0.414709 | 0.316990 → 0.316990 | 0.361253 → 0.361253 |
| dot_f16_fwma_n64 | 1.483849 → 1.373883 | 0.870790 → 0.782818 | 0.650859 → 0.540893 |
| dot_f16_widen_n64 | 1.978412 → 1.866992 | 1.139972 → 1.050836 | 0.808496 → 0.697075 |

Thirty-six FP comparisons improve and three pure-FP16 comparisons are unchanged.
F/D reductions also run faster through their unchanged sequential controller,
using the replacement arithmetic with the same rounding order. No reduction
tree or dedicated ordered adder is introduced here.
All 120 non-FP pairs and all 159 scalar counts are exact against both the
original base and the preceding two-lane checkpoint. The exception roster is
unchanged by E7. The official VLEN 128 and 256 gates pass. At VLEN 512, the sole
gate failure is inherited `memset_256`: 150 vector cycles versus 132 scalar
cycles on both the original base and E7. No exception is added for it. Later
scalar changes on main produce 152 scalar cycles and explain its earlier
removal from main's roster; this branch has not incorporated those changes.

## Numerical checks and scalar controls

The shared F/D adapter passes 133,967 SoftFloat comparisons, including mixed
formats, every rounding mode, exceptional values, flags, bubbles and reset.
The existing FP16/32/64 arithmetic suites pass 180,000 additional cases.
All six executor configurations pass 79,560 instruction cases and 2,112
initiation checks across VLEN 128/256/512 and both VRF register variants.
The FP and dot programs pass at every width.

All ten CoreMark/CSR configurations match the original base. CoreMark reports
200,627 ticks and 303,588 total run cycles in BRAM, and 243,861 ticks and
353,909 total run cycles in DDR. CSR totals are 49,898/49,652 for the two BRAM
reset runs and 50,523 in DDR. Enabling vectors at any of the three widths
leaves the DDR controls exact.

## Resource measurements

Both lanes have the same F/D arithmetic counts. These are hierarchical
optimized-netlist counts; the complete adapter is the comparison boundary.
The scalar reference alone does not include the vector interface.

| Arithmetic in each lane | LUTs | Registers | DSPs |
|---|---:|---:|---:|
| Previous separate FP32 and FP64 cores | 5,323 | 3,632 | 11 |
| Shared F/D adapter, including core | 3,495 | 1,956 | 10 |
| Shared core within that adapter | 3,494 | 1,955 | 10 |
| Earlier scalar F/D reference | 3,378 | 1,948 | 10 |

The complete adapter saves 1,828 LUTs, 1,676 registers and one DSP per lane.
Interface optimization changes the surrounding logic as well, so complete-lane
and executor totals are reported separately:

| Scope | LUTs before → E7 | Registers before → E7 | DSPs before → E7 |
|---|---:|---:|---:|
| Lane 0 | 15,257 → 13,574 | 11,437 → 9,835 | 12 → 11 |
| Lane 1 | 14,781 → 13,098 | 11,438 → 9,836 | 12 → 11 |
| Complete two-lane executor | 37,573 → 34,208 | 25,788 → 22,586 | 24 → 22 |

The two-lane executor saves 3,365 LUTs, 3,202 registers and two DSPs relative
to the preceding two-lane checkpoint. The second lane is retained together
with this arithmetic replacement, with further replication still deferred.

## Repository checks

The arithmetic checkpoint passes 18 Yosys 0.70 parse scopes, including the
explicit WFI source list, and its physical comparison. The full fast run found
two profile-support defects: unsorted visibility rules and relative probe
paths that the static checker could not resolve. The corrected declarations
preserve all 131 probe bindings and the exact visibility-rule set; all 65
visibility checks now pass. No arithmetic RTL changed in this repair.

The full repository hooks pass. On `8a54b7049c75949d14b84f06380ff623f0466d6b`,
the complete fast suites pass with submodules (4,790 passed, two skipped) and
without submodules (4,787 passed, five skipped); both deselect 2,021 long or
separately run cases. Public text is clean. The arithmetic RTL is identical
to the numerical and physical revision above. This completes E7's checks,
with the inherited benchmark failure explicitly retained as reported above.
Instruction overlap is the following checkpoint.
