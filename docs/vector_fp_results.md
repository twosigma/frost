# Shared vector arithmetic and overlap summary

These are historical notes on the revisions named below. Current executor
behavior, including ordered sums and retired CSR tracking, is described in the
[vector unit notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md).

The shared F/D arithmetic revision is `c6f94f886a1472eed676e632463e879f35d0b46c`,
compared with the two-lane checkpoint `192b8945d603925825c34cd6f4c5096ab77c7fdc`.
Both retain two lanes and execute the same frozen benchmark image. The
[implementation design](vector_fp_next.md) describes the shared F/D pipeline,
the separate FP16 path, and instruction overlap.

Reproducibility metadata is retained in
[vector_fp_results.json](vector_fp_results.json).

## Shared arithmetic conclusions

- All FP32, FP64, and widening FP16 workloads improve across VLEN 128, 256, and
  512 relative to the two-lane checkpoint. Pure-FP16 workloads are unchanged
  because FP16 retains its separate FMA core.
- F/D reductions run faster through their unchanged sequential controller, using
  the replacement arithmetic with the same rounding order. No reduction tree or
  dedicated ordered adder is introduced in this checkpoint.
- All non-FP pairs and all scalar counts match both the original base and the
  preceding two-lane checkpoint.
- The VLEN 128 and 256 gates pass; at VLEN 512, only the inherited `memset_256`
  failure remains on this checkpoint (later resolved on `main` by scalar
  changes).
- Replacing each lane's separate FP32 and FP64 FMA cores with one shared
  `fp_fma_pipe` and adapter reduces per-lane and complete two-lane executor
  LUT, register, and DSP usage at VLEN 256 while retaining two lanes.

## Numerical checks, scalar controls and repository checks

- The shared F/D adapter passes 135,127 SoftFloat comparisons (133,967 random
  cases plus 1,160 deterministic corner cases), covering mixed formats, every
  rounding mode, exceptional values, flags, bubbles, and reset.
- The standalone FP16 core passes 60,000 cases on retained arithmetic, and
  120,000 FP32/64 cases test the uninstantiated reference cores.
- All six executor configurations pass 79,560 instruction cases and 2,112
  initiation checks across VLEN 128, 256, and 512 and both VRF register
  variants. `vec_fp_test` and `vec_dot_fp` pass at every width.
- All ten CoreMark and `csr_test` configurations match the original base across
  BRAM, DDR, and vector-enabled DDR runs at all three widths.
- On `8a54b7049c75949d14b84f06380ff623f0466d6b`, the arithmetic checkpoint
  passes 18 Yosys 0.70 parse scopes (including the explicit WFI source list),
  the physical comparison, 131 probe bindings, 65 visibility checks, repository
  hooks, and the fast suites (4,790 passed, two skipped with submodules; 4,787
  passed, five skipped without submodules; 2,021 deselected).

## Instruction overlap conclusions

The overlap RTL revision is `b929124590b3e522392b5dbeb47d0c63d58cfaf0`. It
retains both lanes and the shared F/D arithmetic. Two instruction contexts
track register ownership, tagged writes, and precise flags while one operand
producer feeds the existing VRF ports. Mixed fixed-latency returns stay ordered
through reserved return positions. A pending broadcast write yields to returned
arithmetic, and the producer may accept new work on its final formatting edge.
FP admission also uses the existing VMU register hazard mask; memory launch and
service are unchanged. Iterative operations and reductions retain exclusive FP
sequencing and the original reduction rounding order.

- Most FP workloads improve over shared arithmetic and none regress. The
  largest gains appear in softmax, layer normalization, and explicit-widening
  FP16 dot.
- Using simulator signal tracing across all 15 traced scalar/vector pairs at
  each width, the analyzer verifies tagged completion, register-mask
  independence, and VMU admission for every instruction:
  - Softmax exhibits both two-context FP overlap and FP/VMU overlap.
  - Layer normalization has no two-context overlap; its improvement comes from
    FP/VMU overlap and the shorter instruction-completion sequence.
  - Explicit-widening FP16 dot exhibits two-context overlap at VLEN 256 and
    VLEN 512, and FP/VMU overlap at all three widths.
  - Broadcast producer release reduces instruction spacing.
- `dot_f16_widen_n64` beats scalar at VLEN 256, so its exception is removed.
  The VLEN 128 and 256 gates pass; VLEN 512 retains only the inherited
  `memset_256` failure on this historical checkpoint.
- All non-FP vector counts and all FP scalar counts match shared arithmetic and
  the original base. One unrelated scalar kernel (`sha256_block_64` at VLEN 512)
  shifts slightly due to ordinary store-queue address-bank alignment following
  the earlier vector count change; both runs retire the same PCs, destinations,
  and flags.
- At VLEN 256, overlap control and return-selector metadata add small control
  logic relative to shared arithmetic, while total two-lane executor LUT,
  register, and DSP usage remains below the original two-lane checkpoint.

## Completed overlap, assertion and formal checks

- The shared F/D adapter passes 135,127 SoftFloat cases (133,967 random plus
  1,160 deterministic corner cases), the retained FP16 FMA core passes 60,000
  cases (with 120,000 separate cases on uninstantiated FP32/64 reference cores),
  and all six executor configurations pass 79,560 instruction cases and 2,112
  initiation checks with RTL assertions, line/branch coverage, and toggle
  coverage enabled. Every rounding mode, signed zeros, subnormals, infinities,
  quiet/signaling NaNs, and exact exception flags remain covered. All six FP
  program configurations and all ten CoreMark/CSR controls pass.
- Deterministic corner cases cover negated signed-zero multiplication with all
  rounding modes, signaling NaNs in ignored FMUL/FADD operands with sign
  controls, FP32 upper halves `0`, `0x7fffffff`, `0xfffffffe`, and `0xffffffff`
  on every input, and seven-to-one format transitions in both directions. All
  nine widening lane operations use actual narrow/wide operand and accumulator
  widths at both source widths and every rounding mode.
- The mixed-unit lane run checks 9,814 exact returns (and 10,637 returns in the
  expanded run covering all nine widening operations at both widths and every
  rounding mode), every fixed latency, a 1,024-transaction consecutive-launch
  streak, widening reentry, and reset.
- The context test checks 3,453 ordered completions and 6,730 blocked
  admissions. Each of the three composed overlap benches checks 288
  completions, broadcast/arithmetic write contention, masked and widened
  register hazards, precise flags, and reset with both contexts live. FP/VMU
  tests cover disjoint and conflicting loads/stores at all widths, plus a
  scalar read waiting for its destination write while an unrelated younger FP
  owner drains. Off-head and split-engine regressions pass at all widths.
- The `vec_fp_contexts` formal harness proves register hazard exclusion, ordered
  completion and flags, exact pending-write accounting, and synchronous reset
  via a 16-frame bounded check, unbounded k-induction, and ten covers, each
  with a 300-second allowance in SBY and the registered runner. All four WFI
  commit-guard proof/cover tasks pass under SBY.
- The six executor and nine support benches run under the CI coverage, toggle,
  and assertion configuration, with allowances covering at least 2.2 times each
  wall measurement and keeping the unit jobs below 80% of their 360-minute
  timeouts (including 600 seconds of setup each). The [unit plan](../tests/README.md)
  and both allowance fixtures record the same totals.
- Eighteen Yosys 0.70 parse scopes, repository hooks, physical comparison, and
  the fast suites pass (4,790 passed, 2 skipped with submodules; 4,787 passed,
  5 skipped without submodules; 2,029 deselected).
