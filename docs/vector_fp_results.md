# Shared vector arithmetic measurements

These are historical measurements of the revisions named below. Current executor
behavior, including ordered sums and retired CSR tracking, is described in the
[vector unit notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md).

The shared F/D arithmetic revision is `c6f94f886a1472eed676e632463e879f35d0b46c`,
compared with the two-lane checkpoint `192b8945d603925825c34cd6f4c5096ab77c7fdc`.
Both retain two lanes and execute the same frozen benchmark image. Smaller
vector/scalar cycle ratios are better. The [implementation design](vector_fp_next.md)
describes the shared F/D pipeline and the separate FP16 path.

Exact counts and reproducibility metadata are retained in the accompanying
[results JSON](vector_fp_results.json).

## Frozen cycle comparisons

| FP workload | VLEN 128 (two → shared arithmetic) | VLEN 256 | VLEN 512 |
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
unchanged by shared arithmetic. The official VLEN 128 and 256 gates pass. At VLEN 512, the sole
gate failure is inherited `memset_256`: 150 vector cycles versus 132 scalar
cycles on both the original base and shared arithmetic. No exception is added for it. Later
scalar changes on main produce 152 scalar cycles and explain its earlier
removal from main's roster. The named shared-arithmetic checkpoint predates
those main changes.

## Numerical checks and scalar controls

The shared F/D adapter passes 133,967 SoftFloat comparisons, including mixed
formats, every rounding mode, exceptional values, flags, bubbles and reset.
The standalone FP16 core passes 60,000 additional cases on retained arithmetic.
Another 120,000 FP32/64 cases test the uninstantiated reference cores; those
cases do not validate the shared F/D datapath.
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

| Scope | LUTs before → shared arithmetic | Registers before → shared arithmetic | DSPs before → shared arithmetic |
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
to the numerical and physical revision above. This completes shared arithmetic's checks,
with the inherited benchmark failure explicitly retained as reported above.
The following checkpoint adds instruction overlap without changing this arithmetic.

## Instruction overlap results

The overlap RTL revision is `b929124590b3e522392b5dbeb47d0c63d58cfaf0`.
It retains both lanes and the shared F/D arithmetic. Two instruction contexts track
register ownership, tagged writes and precise flags while one operand producer
feeds the existing VRF ports. Mixed fixed-latency returns stay ordered through
reserved return positions. A pending broadcast write yields to returned
arithmetic, and the producer may accept new work on its final formatting edge.
FP admission also uses the existing VMU register hazard mask; memory launch and
service are unchanged. Iterative operations and reductions retain exclusive FP
sequencing, including the original reduction rounding order.

| FP workload | VLEN 128 (shared arithmetic → instruction overlap) | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| dot_f32_ord_n64 | 5.204842 → 5.202980 | 3.476723 → 3.474860 | 2.687151 → 2.685289 |
| dot_f32_fma_n64 | 3.724900 → 3.722892 | 2.142570 → 2.140562 | 1.588353 → 1.586345 |
| dot_f64_ord_n64 | 9.056530 → 9.054581 | 5.438596 → 5.436647 | 3.785575 → 3.783626 |
| dot_f64_fma_n64 | 7.007984 → 7.005988 | 3.706587 → 3.704591 | 2.293413 → 2.291417 |
| saxpy_f32_n64 | 5.135081 → 5.135081 | 2.635081 → 2.635081 | 1.514113 → 1.514113 |
| axpy_f64_n64 | 10.496868 → 10.496868 | 5.319415 → 5.319415 | 3.000000 → 3.000000 |
| gemv_f32_8x64 | 4.060564 → 4.058331 | 2.301144 → 2.298912 | 1.684901 → 1.682668 |
| gemm_f32_8x8x8 | 3.140047 → 3.140047 | 1.620828 → 1.620828 | 1.620828 → 1.620828 |
| softmax_poly6_f32_n64 | 2.800361 → 2.409802 | 1.657246 → 1.461515 | 1.111846 → 1.006314 |
| layernorm_f32_n64 | 4.349449 → 4.269890 | 2.820685 → 2.780294 | 2.145043 → 2.124235 |
| dot_f16_fma_n64 | 0.414709 → 0.414368 | 0.316990 → 0.316650 | 0.361253 → 0.360912 |
| dot_f16_fwma_n64 | 1.373883 → 1.373196 | 0.782818 → 0.782131 | 0.540893 → 0.540206 |
| dot_f16_widen_n64 | 1.866992 → 1.576602 | 1.050836 → 0.894150 | 0.697075 → 0.607242 |

Thirty FP comparisons improve over shared arithmetic and nine remain equal. No FP pair gets
slower; all 120 non-FP vector counts and 158 scalar counts remain exact against
shared arithmetic and the original base. The sole scalar difference is `sha256_block_64` at
VLEN 512: 3,321 → 3,320 cycles, with its vector count unchanged at 4,249.
The complete instruction overlap replay reproduces all 53 rows, including this one-cycle scalar
improvement. All FP scalar counts remain exact.

The independent paired trace confirms ordinary SQ address-bank contention
caused by its different ring position after earlier benchmark/output work.
The first different empty SQ position is observed after the explicit-widening
dot's printed vector count changes from 1,001 to 872. At scalar SHA entry both
queues are empty, with head/tail positions 13 versus 11. Warm-up and fences
drain work without resetting that position.

At marker +119, shared arithmetic's normal address update to SQ slot 4 uses bank 0 and its
early update to slot 8 uses bank 2; both succeed. Instruction overlap instead uses slots 2 and 6,
both in bank 0. Normal issue wins, leaving slot 6's address unknown until +130.
At +126 the first input-byte load sees unknown-older-address mask zero versus
`0x40`; at +128 only shared arithmetic permits and settles the load probe. Its first `lbu`
retires at +134 versus +147. Subsequent byte-load interleaving settles to a
one-cycle instruction overlap lead at instruction 267 and retains it through the final counter
read. The SQ, forwarding, LQ and wrapper sources are identical.

Both marker windows retire the same 3,682 PCs, destinations and flags. The only
recorded value difference is the restored saved counter timestamp in `s1` at
`0x80004082`; all SHA data agree. The earlier trace's 3,679 PCs inside the exact
counter interval also match, with 145 branches and 11 mispredictions. Scalar FP,
vector FP and VMU are idle throughout both windows. Each diagnostic reproduces
all 52 observed rows from its complete run and verifies the unchanged images
and every compiled source. This is an existing scalar memory scheduling effect;
the measured one-cycle change remains recorded without a scalar-memory edit.

`dot_f16_widen_n64` at VLEN 256 recovers to 1,284 vector
cycles versus 1,436 scalar cycles, so its exception is removed. The first run's
stale-exception rejection is retained, followed by a passing official rerun.
The VLEN 128 gate passes. VLEN 512 retains only the inherited `memset_256`
failure described above, with no new exception.

### Measured instruction and memory overlap

These counts come from simulator signals on the same frozen binaries. Each
window matches both architectural `rdcycle` reads and the printed cycle count;
the analyzer verifies tagged completion, register-mask independence and VMU
admission for every instruction. All 15 traced scalar/vector pairs are checked
at each width. The table focuses on the three requested workloads.

| Workload | VLEN | shared arithmetic → instruction overlap cycles | Two live FP contexts | FP and VMU active | Admission during arithmetic drain |
|---|---:|---:|---:|---:|---:|
| softmax_poly6_f32_n64 | 128 | 9314 → 8015 | 288 | 880 | 16 |
| softmax_poly6_f32_n64 | 256 | 5512 → 4861 | 144 | 440 | 8 |
| softmax_poly6_f32_n64 | 512 | 3698 → 3347 | 72 | 244 | 4 |
| layernorm_f32_n64 | 128 | 7107 → 6977 | 0 | 96 | 0 |
| layernorm_f32_n64 | 256 | 4609 → 4543 | 0 | 48 | 0 |
| layernorm_f32_n64 | 512 | 3505 → 3471 | 0 | 24 | 0 |
| dot_f16_widen_n64 | 128 | 2681 → 2264 | 0 | 384 | 0 |
| dot_f16_widen_n64 | 256 | 1509 → 1284 | 16 | 192 | 8 |
| dot_f16_widen_n64 | 512 | 1001 → 872 | 24 | 96 | 4 |

Activity columns overlap and are not additive cycle savings. Admission can
coincide with an older completion, so admission during an older lifetime does
not by itself prove two simultaneously live contexts. Softmax exhibits both
FP-context and FP/VMU overlap. Layer normalization has no two-context cycles;
its smaller improvement comes from FP admission during independent memory
activity and the shorter instruction-completion sequence. The explicit-widening
dot shows actual two-context cycles at the larger widths, while all widths
benefit from FP/VMU overlap. Broadcast producer release also reduces instruction
spacing; the directed registered-VRF check measures a four-cycle admission
interval. The numerical and program checks still verify each owning
instruction's flags and destination image.

### Resources after overlap

Resource measurements use VLEN 256 for every revision. Counts include the
complete lane or executor boundary; the F/D adapter comparison above excludes
other retained operations. The overlap control and return-selector metadata
add the following resources relative to shared arithmetic:

| Scope | LUTs shared arithmetic → instruction overlap | Registers shared arithmetic → instruction overlap | DSPs shared arithmetic → instruction overlap |
|---|---:|---:|---:|
| Lane 0 | 13,574 → 13,706 | 9,835 → 9,907 | 11 → 11 |
| Lane 1 | 13,098 → 13,232 | 9,836 → 9,907 | 11 → 11 |
| Complete two-lane executor | 34,208 → 35,800 | 22,586 → 22,911 | 22 → 22 |

Lane 0's shared F/D adapter contains 3,481 LUTs, 1,956 registers and 10 DSPs.
Lane 1's shared F/D adapter contains 3,481 LUTs, 1,956 registers and 10 DSPs.

Relative to the original two-lane executor, the bundled shared arithmetic/instruction overlap result changes
-1,773 LUTs, -2,877 registers, -2 DSPs.

### Completed overlap checks

The adapter again passes 133,967 SoftFloat cases, the retained FP16 FMA core
passes 60,000 cases (with 120,000 separate cases on uninstantiated FP32/64 cores), and all six executor configurations pass 79,560 instruction
cases and 2,112 initiation checks. Every rounding mode, signed zeros,
subnormals, infinities, quiet/signaling NaNs and exact exception flags remain
covered. All six FP program configurations pass. All ten CoreMark/CSR controls
remain cycle-exact, including the vector-enabled runs at each width.

The original mixed-unit lane run checked 9,814 exact returns, every fixed latency,
a 1,024-transaction consecutive-launch streak, widening reentry and reset.
The context test checks 3,453 ordered completions and 6,730 blocked admissions.
Each of the three composed overlap benches checks 288 completions, real
broadcast/arithmetic write contention, masked and widened register hazards,
precise flags and reset with both contexts live. FP/VMU tests cover disjoint
and conflicting loads/stores at all widths, plus a scalar read that waits for
its destination write while an unrelated younger FP owner is still draining.
The existing off-head and split-engine regressions also pass at all widths.

Eighteen Yosys 0.70 parse scopes, the full repository hooks and the physical
comparison pass. The complete fast suites pass with submodules
(4,790 passed, 2 skipped) and without submodules
(4,787 passed, 5 skipped); both deselect 2,029 separately run cases.
The final support changes correct the broadcast-contention test window,
add the pending scalar-read check, reject overlap traces in the historical
single-owner analyzer and correct the FP/VMU admission comment. They do not
alter the circuit logic used for the numerical, frozen-cycle or resource
measurements. The exception roster only shrinks.

## Assertion and formal coverage

All six executor configurations run the complete 79,560-case instruction
matrix and 2,112 initiation checks with RTL assertions, line/branch coverage
and toggle coverage enabled. The matrix keeps every opcode, element width,
LMUL, rounding, mask, tail, alias and restart combination; each VRF variant
exercises its own registered-read boundary.

The shared F/D adapter passes 1,160 deterministic corner cases in addition to
133,967 random cases, totaling 135,127. The table explicitly crosses negated
signed-zero multiplication with all rounding modes; signaling NaNs in ignored
FMUL/FADD operands with sign controls; FP32 upper halves 0, 0x7fffffff,
0xfffffffe and 0xffffffff on every input; and seven-to-one format transitions
in both directions. All nine widening lane operations use actual narrow/wide
operand and accumulator widths at both source widths and every rounding mode.
The retained standalone FP16 core supplies 60,000 further cases. Another
120,000 standalone FP32/64 cases check uninstantiated reference cores.

The context controller's separate formal harness proves register hazard
exclusion, ordered completion and flags, exact pending-write accounting and
synchronous reset. A 16-frame bounded check and unbounded k-induction pass.
All ten covers are reached, including both owners live with writes pending,
the three dependency classes, a younger finished owner waiting behind the
head, concurrent events and reset during outstanding work. The harness states
the producer's mask and return-credit contracts explicitly. Each task has a
300-second allowance in SBY and the registered runner, above 2.2 times its
measured duration. All four WFI commit-guard proof/cover tasks pass under SBY.

The six executor and nine support benches are measured using the CI coverage,
toggle and assertion configuration. Allowances include at least 2.2 times each
complete wall measurement. The unit jobs remain below 80% of their
360-minute timeouts, including 600 seconds of setup each. The
[unit plan](../tests/README.md) and both allowance fixtures record the same
totals. Production RTL is unchanged by these verification and CI corrections.

The expanded mixed-lane run checks 10,637 exact returns, including all nine
widening operations at both widths and every rounding mode.
