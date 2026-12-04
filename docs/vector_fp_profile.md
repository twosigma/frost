# Two-lane FP measurements and next steps

These are historical measurements of the revisions named below. Current executor
behavior, including ordered sums and retired CSR tracking, is described in the
[vector unit notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md).

The two-lane implementation is retained. Full beat width is deferred: every FP
pair improves, but extra element throughput does not remove the dominant memory
and instruction costs. This report separates measured occupancy from conditional
projections for subsequent work. No projected change is implemented here.

## Revisions, controls and validation

The base is `60f01300b22d0d765a7c31e78ba6da857feb6cdb`; the two-lane RTL is
`192b8945d603925825c34cd6f4c5096ab77c7fdc`. Later changes import the frozen gate,
add optional observation and analysis, and record these results. All 344 RTL
files match the validated candidate in the profiling snapshots.

The benchmark comes from `d6d685858dee34b5b4259dab0ce158bdb9b71580`. Every
measurement uses the same loadable image, SHA-256
`071c35802b671e3560415f4c4544738f78d4d5ad5de8fac1cdf3943f18eb33f0`,
at all three VLENs. Runs use cached DDR, latency 80, zero jitter/reordering,
seed 1 and zero initialization. The container is `frost:toolchain-linux`, image
`sha256:a02697a10cea69edee047b2b28bdd356b6427398a8924e79a9a2b6a5f4636f78`,
with GCC 16.2.0, Verilator 5.054 and cocotb 2.1.0. Each cocotb invocation
starts with a clean build directory; compatible compiled models may be imported.

The two-lane validation passed:

- 79,560 SoftFloat executor cases across VLEN 128/256/512 and both VRF read
  latency settings, plus 2,112 lane initiation checks. Coverage includes all
  rounding modes, signed zero, subnormal and exceptional values, sNaNs, flags,
  masking, tails, unaligned starts, supported aliases and reset.
- 60,000 standalone FP16 FMA differential cases on retained arithmetic, plus
  120,000 cases on the uninstantiated FP32/64 reference cores.
- `vec_fp_test` and `vec_dot_fp` at all three widths.
- All 39 FP comparisons improve. All 120 non-FP comparisons retain both counts,
  and all 159 scalar counts match the base.
- CoreMark retains 200,627 BRAM ticks and 243,861 DDR ticks. Its complete runs
  retain 303,588/353,909 cycles. `csr_test` retains 49,898 and 49,652 cycles for
  its two BRAM runs, and 50,523 for DDR. Vector-enabled DDR configurations at
  every VLEN retain the same DDR CoreMark and CSR counts: ten control
  configurations in total.

Four obsolete half-precision exceptions are removed, leaving 113 listed pairs.
The then-current main roster's unlisted `memset_256/VLEN512` loss was inherited:
150 vector / 132 scalar cycles on both base and candidate. Main removed that
exception after scalar changes made its scalar count 152. The named two-lane
checkpoint did not restore it and still needed those scalar changes for that
gate entry. Its VLEN 512 ratchet failure is recorded as a failure.

## Measured ratios

Each entry is base → two lanes, vector cycles divided by scalar cycles. Values
below one win. The exact integer counts and derived metrics are in
[the accompanying data](vector_fp_profile.json).

| Kernel | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| dot_f32_ord_n64 | 6.456 → 6.397 | 4.609 → 4.549 | 3.760 → 3.700 |
| dot_f32_fma_n64 | 4.110 → 4.046 | 2.464 → 2.400 | 1.974 → 1.910 |
| dot_f64_ord_n64 | 10.616 → 10.554 | 6.749 → 6.686 | 4.971 → 4.908 |
| dot_f64_fma_n64 | 7.615 → 7.551 | 4.090 → 4.026 | 2.613 → 2.549 |
| saxpy_f32_n64 | 5.458 → 5.393 | 2.829 → 2.764 | 1.643 → 1.579 |
| axpy_f64_n64 | 11.098 → 11.031 | 5.653 → 5.587 | 3.200 → 3.134 |
| gemv_f32_8x64 | 4.489 → 4.418 | 2.658 → 2.587 | 2.114 → 2.042 |
| gemm_f32_8x8x8 | 3.567 → 3.481 | 1.877 → 1.792 | 1.877 → 1.792 |
| softmax_poly6_f32_n64 | 3.339 → 3.262 | 2.042 → 1.965 | 1.420 → 1.343 |
| layernorm_f32_n64 | 5.466 → 5.368 | 3.741 → 3.643 | 2.968 → 2.870 |
| dot_f16_fma_n64 | 0.426 → 0.415 | 0.328 → 0.317 | 0.372 → 0.361 |
| dot_f16_fwma_n64 | 1.506 → 1.484 | 0.893 → 0.871 | 0.673 → 0.651 |
| dot_f16_widen_n64 | 2.045 → 1.978 | 1.207 → 1.140 | 0.875 → 0.808 |

## Cycle accounting

The optional `FROST_VEC_FP_PROFILE` recorder samples named signals after each
CPU edge. It observes instruction admission, lane/core launch and return,
VMU commands and cache handshakes, ROB head/retirement, FP scalar transport,
and the benchmark's actual CSR cycle reads. Each marker has 17 extra samples;
these are removed using the two read values, not a guessed offset. Every
reported partition sums to the corresponding printed vector count. Scalar
windows are also reconciled. The profiler leaves all benchmark counts unchanged.

The table is a disjoint occupancy partition, with FP execution taking priority,
then VMU, memory admission, integer-vector execution, issue, scalar operand
wait, and scalar control/configuration. Inclusive queue waits are reported
separately. They overlap the work blocking admission and must not be added to
the table. No FP/VMU execution overlap or overlapping FP instruction contexts
was observed in these windows.

“Element wait” is the exposed executor wait/drain while an arithmetic result
remains outstanding. Ordered and unordered reduction waits are separate.
“FP setup/stream/write” includes operand capture, extraction, launch, reduction
feedback between elements, result formatting, writeback and flag completion.
“Memory admission” counts head-MMU activity while neither FP nor VMU is active;
it includes descriptor, address/check and retirement steps, not only translation.
“Issue/int” includes VIQ admission/bookkeeping and the integer vector executor.
“Control/config” includes scalar work, vector front-end gaps, calls, the
measurement wrapper, and vector configuration. It is not all loop overhead.

### VLEN 128

| Kernel | Total | Load | Store | Memory admission | Element wait | Ordered wait | Unordered wait | FP setup/stream/write | Issue/int | Scalar operand | Control/config |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| dot_f32_ord_n64 | 3435 | 832 | 0 | 416 | 256 | 1088 | 0 | 656 | 47 | 0 | 140 |
| dot_f32_fma_n64 | 2015 | 832 | 0 | 416 | 256 | 68 | 0 | 266 | 33 | 0 | 144 |
| dot_f64_ord_n64 | 5414 | 1664 | 0 | 832 | 512 | 1088 | 0 | 1024 | 79 | 0 | 215 |
| dot_f64_fma_n64 | 3783 | 1664 | 0 | 832 | 512 | 34 | 0 | 466 | 49 | 0 | 226 |
| saxpy_f32_n64 | 2675 | 832 | 560 | 624 | 256 | 0 | 0 | 240 | 16 | 0 | 147 |
| axpy_f64_n64 | 5284 | 1664 | 1120 | 1248 | 512 | 0 | 0 | 448 | 32 | 0 | 260 |
| gemv_f32_8x64 | 15829 | 6656 | 0 | 3328 | 2048 | 544 | 0 | 2128 | 264 | 0 | 861 |
| gemm_f32_8x8x8 | 10441 | 3328 | 560 | 1872 | 2048 | 0 | 0 | 1920 | 144 | 0 | 569 |
| softmax_poly6_f32_n64 | 10850 | 1283 | 1120 | 1040 | 2048 | 0 | 1340 | 3466 | 258 | 1 | 294 |
| layernorm_f32_n64 | 8771 | 1248 | 560 | 832 | 1280 | 0 | 2176 | 2160 | 178 | 0 | 337 |
| dot_f16_fma_n64 | 1218 | 416 | 0 | 208 | 128 | 136 | 0 | 178 | 25 | 0 | 127 |
| dot_f16_fwma_n64 | 2159 | 832 | 0 | 416 | 400 | 68 | 0 | 266 | 33 | 0 | 144 |
| dot_f16_widen_n64 | 2841 | 832 | 0 | 416 | 576 | 68 | 0 | 746 | 65 | 0 | 138 |

### VLEN 256

| Kernel | Total | Load | Store | Memory admission | Element wait | Ordered wait | Unordered wait | FP setup/stream/write | Issue/int | Scalar operand | Control/config |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| dot_f32_ord_n64 | 2443 | 416 | 0 | 208 | 128 | 1088 | 0 | 472 | 31 | 0 | 100 |
| dot_f32_fma_n64 | 1195 | 416 | 0 | 208 | 128 | 136 | 0 | 178 | 25 | 0 | 104 |
| dot_f64_ord_n64 | 3430 | 832 | 0 | 416 | 256 | 1088 | 0 | 656 | 47 | 0 | 135 |
| dot_f64_fma_n64 | 2017 | 832 | 0 | 416 | 256 | 68 | 0 | 266 | 33 | 0 | 146 |
| saxpy_f32_n64 | 1371 | 416 | 280 | 312 | 128 | 0 | 0 | 136 | 8 | 0 | 91 |
| axpy_f64_n64 | 2676 | 832 | 560 | 624 | 256 | 0 | 0 | 240 | 16 | 0 | 148 |
| gemv_f32_8x64 | 9269 | 3328 | 0 | 1664 | 1024 | 1088 | 0 | 1424 | 200 | 0 | 541 |
| gemm_f32_8x8x8 | 5368 | 1664 | 280 | 936 | 1024 | 0 | 0 | 1088 | 72 | 0 | 304 |
| softmax_poly6_f32_n64 | 6536 | 659 | 560 | 520 | 1024 | 0 | 1340 | 2122 | 130 | 1 | 180 |
| layernorm_f32_n64 | 5953 | 624 | 280 | 416 | 640 | 0 | 2176 | 1416 | 154 | 0 | 247 |
| dot_f16_fma_n64 | 931 | 208 | 0 | 104 | 64 | 272 | 0 | 158 | 21 | 0 | 104 |
| dot_f16_fwma_n64 | 1267 | 416 | 0 | 208 | 200 | 136 | 0 | 178 | 25 | 0 | 104 |
| dot_f16_widen_n64 | 1637 | 416 | 0 | 208 | 288 | 136 | 0 | 450 | 41 | 0 | 98 |

### VLEN 512

| Kernel | Total | Load | Store | Memory admission | Element wait | Ordered wait | Unordered wait | FP setup/stream/write | Issue/int | Scalar operand | Control/config |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| dot_f32_ord_n64 | 1987 | 248 | 0 | 104 | 64 | 1088 | 0 | 380 | 23 | 0 | 80 |
| dot_f32_fma_n64 | 951 | 248 | 0 | 104 | 64 | 272 | 0 | 158 | 21 | 0 | 84 |
| dot_f64_ord_n64 | 2518 | 496 | 0 | 208 | 128 | 1088 | 0 | 472 | 31 | 0 | 95 |
| dot_f64_fma_n64 | 1277 | 496 | 0 | 208 | 128 | 136 | 0 | 178 | 25 | 0 | 106 |
| saxpy_f32_n64 | 783 | 248 | 164 | 156 | 64 | 0 | 0 | 84 | 4 | 0 | 63 |
| axpy_f64_n64 | 1501 | 496 | 328 | 312 | 128 | 0 | 0 | 136 | 8 | 0 | 93 |
| gemv_f32_8x64 | 7317 | 1984 | 0 | 832 | 512 | 2176 | 0 | 1264 | 168 | 0 | 381 |
| gemm_f32_8x8x8 | 5368 | 1664 | 280 | 936 | 1024 | 0 | 0 | 1088 | 72 | 0 | 304 |
| softmax_poly6_f32_n64 | 4466 | 384 | 328 | 261 | 512 | 0 | 1340 | 1450 | 66 | 1 | 124 |
| layernorm_f32_n64 | 4689 | 372 | 164 | 208 | 320 | 0 | 2176 | 1044 | 202 | 0 | 203 |
| dot_f16_fma_n64 | 1061 | 124 | 0 | 52 | 32 | 544 | 0 | 196 | 19 | 0 | 94 |
| dot_f16_fwma_n64 | 947 | 208 | 0 | 104 | 100 | 272 | 0 | 158 | 21 | 0 | 84 |
| dot_f16_widen_n64 | 1161 | 208 | 0 | 104 | 144 | 272 | 0 | 326 | 29 | 0 | 78 |


## What the handshakes show

The vector FMA core has a measured 15-cycle launch-to-return latency; the scalar
F/D core takes seven. The vector lane takes 17 cycles for ordinary FMA and
26 for widening FP16-to-FP32 FMA. Explicit half-to-single conversion takes
11 lane cycles. Element beats launch one cycle apart within an instruction,
but the next FP instruction waits for the previous instruction's completion.
For example, a four-element FP32 FMA at VLEN 128 takes 32 cycles from admission
to idle. Only two of those cycles launch the two-lane beats. At VLEN 256,
eight elements take 34 cycles. GEMM still uses eight active columns at VLEN
512, explaining its identical VLEN 256/512 counts.

Ordered and unordered sum reductions both use the sequential lane path in this
checkpoint. Their dependent launches are 21 cycles apart: 17 through the lane
and four through feedback/setup. Thus `dot_f32_ord` and `dot_f64_ord` each spend
1,088 cycles in reduction-result waits at every VLEN. Layer normalization has
2,176 such cycles in unordered sums at every width; changing launch width did
not change that chain. Softmax's unordered wait is 1,340 cycles: 1,088 for sums
and 252 for 63 maximum comparisons through the four-cycle miscellaneous lane.

Memory is the largest component in the streamed dot, axpy, GEMV and GEMM cases.
At VLEN 128, `dot_f32_fma` spends 1,248 of 2,015 cycles in memory service and
admission (61.9%); `axpy_f64` spends 4,032 of 5,284 (76.3%). The m1 256-byte
copy takes 1,493/765/445 cycles at VLEN 128/256/512, or 93.31/47.81/27.81 cycles
per 16 B. At VLEN 128, each load is active in the VMU for 26 cycles and each
store for 35, plus 13 admission cycles per command. Cache request-to-response
latency is 17 cycles for those loads and 27 for stores. These are warm-cache
measurements, not an estimate from the configured DDR latency. The m8 reference
takes 292/193/193 cycles for the same 256 bytes.

Independent instruction opportunities are concentrated in softmax, layer
normalization and the explicit-widening half dot. The table below counts queued
instructions blocked despite disjoint register masks. Every other FP target
has zero observed independent FP or VMU waits under that test. This does not
prove that software rescheduling could never create more independence; it
limits what merely allowing the current queue to overlap can achieve.

FP scalar operand transport runs through the scalar engine for two cycles per
request. There are 385/193/129 transport requests across the vector FP windows
at the three widths. Only softmax exposes one otherwise-idle ROB-head wait
cycle at each width. GEMM's additional scalar-operand head waits overlap VMU
loads. Removing transport alone therefore projects a one-cycle softmax saving
(about 0.000301 in its ratio) and zero exposed savings in the other targets.

The exposed loop/setup column counts integer setup, branch/call and vector
configuration cycles when the executor/memory work is not occupying the cycle.
Most of the larger residual control count is vector front-end/retirement work,
not the loop branch. These counts avoid assigning overlapped scalar instructions
an extra latency charge. Layer normalization also has 104 exposed scalar-FP
control cycles, including its scalar square-root work; they remain outside the
loop estimate.

| Kernel | Independent FP / VMU blocked cycles, 128; 256; 512 | Exposed loop + setup cycles, 128/256/512 | FP scalar transport calls, 128/256/512 |
|---|---|---:|---:|
| dot_f32_ord_n64 | 0/0; 0/0; 0/0 | 19/19/19 | 0/0/0 |
| dot_f32_fma_n64 | 0/0; 0/0; 0/0 | 34/26/22 | 0/0/0 |
| dot_f64_ord_n64 | 0/0; 0/0; 0/0 | 18/18/18 | 0/0/0 |
| dot_f64_fma_n64 | 0/0; 0/0; 0/0 | 50/34/26 | 0/0/0 |
| saxpy_f32_n64 | 0/0; 0/0; 0/0 | 27/19/15 | 16/8/4 |
| axpy_f64_n64 | 0/0; 0/0; 0/0 | 44/27/19 | 32/16/8 |
| gemv_f32_8x64 | 0/0; 0/0; 0/0 | 204/140/108 | 0/0/0 |
| gemm_f32_8x8x8 | 0/0; 0/0; 0/0 | 34/28/28 | 128/64/64 |
| softmax_poly6_f32_n64 | 1072/944; 552/472; 292/280 | 50/33/25 | 129/65/33 |
| layernorm_f32_n64 | 96/400; 48/200; 24/120 | 51/34/26 | 80/40/20 |
| dot_f16_fma_n64 | 0/0; 0/0; 0/0 | 35/31/29 | 0/0/0 |
| dot_f16_fwma_n64 | 0/0; 0/0; 0/0 | 34/26/22 | 0/0/0 |
| dot_f16_widen_n64 | 400/400; 216/200; 124/100 | 16/16/16 | 0/0/0 |

## Ranked changes and conditional ratio projections

These are the historical profile scenarios. The accepted next sequence is
[shared arithmetic, then instruction overlap](vector_fp_next.md). The dedicated
ordered-reduction adder uses four or five stages and a four-to-five-cycle
recurrence; the three-stage ordered-addition scenario is the original estimate.

The columns below change one measured component at a time. They are planning
estimates, not new simulation results, and are not additive: earlier changes
can expose other waits or remove opportunities counted by later changes.
The order prioritizes the largest losses and observed service costs; the
per-kernel projections show where a narrower change takes priority. In
particular, a shorter FMA and a reduction tree affect the same reduction chain
when combined. No scalar denominator is changed.

1. **Vector-memory item: reduce command/admission cost and overlap independent
   transfers.** The working estimate **halved memory service** halves exposed VMU plus memory
   admission cycles, leaving all other measured cycles intact. A 40–60% savings
   range is more appropriate than the displayed precision. The approximately
   96-to-45 cycles/16 B target motivates that range. On the measured m1/128
   copy, halved memory service gives 797 cycles, or 49.81 per 16 B; reaching 45 would require
   hiding 55.5% of its measured memory component. It is not proof that each
   kernel or width realizes the same fractional saving. Wider commands already
   amortize overhead. Area risk is medium (additional command/context storage);
   path and routing risk is high at descriptor admission, VRF arbitration and
   cache request/response control. This work belongs to the vector-memory item,
   not further FP lane replication.
2. **Ordered-reduction adder: shorten ordered addition without reassociation.** **three-stage ordered addition** assumes
   a three-stage F/D adder in place of each measured 15-stage FMA used for
   ordered addition: twelve cycles saved per ordered element, with the existing
   operand and feedback stages retained. The measured sum launch interval is
   21 cycles (15 core, two wrapper, four feedback/setup); this replacement
   alone leaves nine cycles between dependent launches. The feedback protocol
   therefore also needs attention in the dedicated adder before claiming a scalar-beating
   ordered chain. A two-to-four-stage implementation
   gives a thirteen-to-eleven-cycle saving range. FP16 is unchanged in this
   estimate. This is first priority for the ordered-dot kernels, even though
   it is narrower in scope than memory work. Area risk is medium for dedicated
   adders; normalization and rounding in fewer stages carry high path-depth
   risk. This task makes no change to that path.
3. **Vector FP datapath: reduce unordered sums/min/max with a fixed tree on the existing
   two lanes.** **paired reduction tree** retains the measured lane latency and fixed setup/write
   costs. This models the measured m1 reductions; a general implementation
   also needs bounded partial storage and validation for larger LMUL. For each
   reduction, replace its measured extraction/operand/launch/
   wait/advance body with a two-lane tree: each level costs lane latency plus
   `ceil(number_of_nodes / 2) + 2` cycles for issue and registered boundaries;
   then one final seed node costs lane latency plus three. Odd absent nodes
   bypass; masked positions retain their layout. This is a conservative level
   schedule, not a combinational tree. It primarily helps softmax and layer
   normalization. It changes only operations whose contract permits
   reassociation; ordered sums keep their original order. Area risk is medium
   (partial results, masks and tags, reusing arithmetic); selection and result
   routing risk is medium to high. Numerical/flag verification must model the
   tree explicitly, including empty inputs, sNaNs and signed zeros.
4. **Vector FP datapath: reuse the seven-stage F/D arithmetic for elementwise operations.**
   **shared arithmetic** saves eight exposed tail cycles per measured FP32/64 arithmetic
   instruction, including widened FP16 arithmetic with an FP32 destination.
   It saves eight per instruction, not per independent element. Conversion
   latency and all operand/write stages remain; FP16 arithmetic and reductions
   are unchanged in this scenario. Replacing the two separate F/D FMA cores in
   each lane could reduce arithmetic area before adapters: the measured cores
   total 5,323 LUTs, 3,632 registers and 11 DSPs per lane, versus 3,378 LUTs,
   1,948 registers and 10 DSPs for the scalar F/D pipeline. This comparison
   excludes division, conversion and other retained lane functions. Adapter,
   format selection, tags and result fanout create medium path/routing risk;
   arithmetic equivalence still requires the full differential checks.
5. **Vector FP datapath, coordinated with memory: admit independent instructions while
   previous work drains.** **instruction overlap** takes half of an optimistic overlap bound:
   for each queued FP instruction, cap its independent FP/VMU blocking cycles
   by that instruction's measured service duration, then sum. Register masks
   check RAW, WAW and WAR conflicts against the active FP instruction; the
   existing VMU hazard mask checks memory independence. This is an opportunity
   bound, not a schedule proof. The 50% realization is a planning allowance,
   with zero to the full bound as the uncertainty range. Most kernels have no
   observed eligible waits. Multiple descriptors, operand snapshots, result
   tags and precise flag completion add medium area and high VRF/result
   arbitration risk. Different operation latencies also require tagged return
   handling; the present FIFO assumes a single instruction's fixed latency.
6. **Vector control/software item: reduce exposed loop and setup work.** **halved control overhead**
   halves only observed integer loop/setup, branch/call and vector-configuration
   cycles while the vector units are idle. It leaves scalar memory, scalar FP,
   wrapper and vector front-end waits intact. This is a bound on a relatively
   small opportunity, not a recommendation to change the frozen benchmark.
   Software scheduling has low hardware area/path risk; changing vector
   configuration/retirement logic is a separate control item with medium risk.

FP scalar operand transport is lower priority than these changes. Its measured
engine service is two cycles, and most of it overlaps other execution. Removing
the engine transport alone cannot claim all queue or memory admission cycles.

**Wider beat execution remains deferred.** The added complete lane already costs
14,781 LUTs, 11,438 registers and 12 DSPs. Another increase in element throughput
would leave the observed instruction, memory and reduction waits in place.

### VLEN 128

| Kernel | Two lanes | halved memory service | three-stage ordered addition | paired reduction tree | shared arithmetic | instruction overlap | halved control overhead |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| dot_f32_ord_n64 | 6.397 | 5.235 | 4.966 | 6.397 | 6.158 | 6.397 | 6.379 |
| dot_f32_fma_n64 | 4.046 | 2.793 | 3.950 | 4.046 | 3.789 | 4.046 | 4.012 |
| dot_f64_ord_n64 | 10.554 | 8.121 | 9.057 | 10.554 | 10.055 | 10.554 | 10.536 |
| dot_f64_fma_n64 | 7.551 | 5.060 | 7.503 | 7.551 | 7.040 | 7.551 | 7.501 |
| saxpy_f32_n64 | 5.393 | 3.361 | 5.393 | 5.393 | 5.135 | 5.393 | 5.366 |
| axpy_f64_n64 | 11.031 | 6.823 | 11.031 | 11.031 | 10.497 | 11.031 | 10.985 |
| gemv_f32_8x64 | 4.418 | 3.025 | 4.311 | 4.418 | 4.132 | 4.418 | 4.389 |
| gemm_f32_8x8x8 | 3.481 | 2.521 | 3.481 | 3.481 | 3.140 | 3.481 | 3.476 |
| softmax_poly6_f32_n64 | 3.262 | 2.745 | 3.262 | 3.096 | 2.954 | 3.060 | 3.255 |
| layernorm_f32_n64 | 5.368 | 4.560 | 5.368 | 4.898 | 4.976 | 5.304 | 5.352 |
| dot_f16_fma_n64 | 0.415 | 0.308 | 0.415 | 0.415 | 0.415 | 0.415 | 0.409 |
| dot_f16_fwma_n64 | 1.484 | 1.055 | 1.451 | 1.484 | 1.396 | 1.484 | 1.472 |
| dot_f16_widen_n64 | 1.978 | 1.544 | 1.945 | 1.978 | 1.889 | 1.700 | 1.973 |

### VLEN 256

| Kernel | Two lanes | halved memory service | three-stage ordered addition | paired reduction tree | shared arithmetic | instruction overlap | halved control overhead |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| dot_f32_ord_n64 | 4.549 | 3.968 | 3.119 | 4.549 | 4.430 | 4.549 | 4.532 |
| dot_f32_fma_n64 | 2.400 | 1.773 | 2.207 | 2.400 | 2.271 | 2.400 | 2.373 |
| dot_f64_ord_n64 | 6.686 | 5.470 | 5.189 | 6.686 | 6.437 | 6.686 | 6.669 |
| dot_f64_fma_n64 | 4.026 | 2.780 | 3.930 | 4.026 | 3.770 | 4.026 | 3.992 |
| saxpy_f32_n64 | 2.764 | 1.748 | 2.764 | 2.764 | 2.635 | 2.764 | 2.745 |
| axpy_f64_n64 | 5.587 | 3.482 | 5.587 | 5.587 | 5.319 | 5.587 | 5.558 |
| gemv_f32_8x64 | 2.587 | 1.890 | 2.373 | 2.587 | 2.444 | 2.587 | 2.567 |
| gemm_f32_8x8x8 | 1.792 | 1.311 | 1.792 | 1.792 | 1.621 | 1.792 | 1.787 |
| softmax_poly6_f32_n64 | 1.965 | 1.704 | 1.965 | 1.674 | 1.811 | 1.864 | 1.960 |
| layernorm_f32_n64 | 3.643 | 3.239 | 3.643 | 2.791 | 3.447 | 3.611 | 3.633 |
| dot_f16_fma_n64 | 0.317 | 0.264 | 0.317 | 0.317 | 0.317 | 0.317 | 0.312 |
| dot_f16_fwma_n64 | 0.871 | 0.656 | 0.805 | 0.871 | 0.827 | 0.871 | 0.862 |
| dot_f16_widen_n64 | 1.140 | 0.923 | 1.073 | 1.140 | 1.095 | 0.995 | 1.134 |

### VLEN 512

| Kernel | Two lanes | halved memory service | three-stage ordered addition | paired reduction tree | shared arithmetic | instruction overlap | halved control overhead |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| dot_f32_ord_n64 | 3.700 | 3.372 | 2.270 | 3.700 | 3.641 | 3.700 | 3.682 |
| dot_f32_fma_n64 | 1.910 | 1.556 | 1.524 | 1.910 | 1.845 | 1.910 | 1.888 |
| dot_f64_ord_n64 | 4.908 | 4.222 | 3.411 | 4.908 | 4.784 | 4.908 | 4.891 |
| dot_f64_fma_n64 | 2.549 | 1.846 | 2.357 | 2.549 | 2.421 | 2.549 | 2.523 |
| saxpy_f32_n64 | 1.579 | 1.006 | 1.579 | 1.579 | 1.514 | 1.579 | 1.564 |
| axpy_f64_n64 | 3.134 | 1.948 | 3.134 | 3.134 | 3.000 | 3.134 | 3.114 |
| gemv_f32_8x64 | 2.042 | 1.649 | 1.613 | 2.042 | 1.971 | 2.042 | 2.027 |
| gemm_f32_8x8x8 | 1.792 | 1.311 | 1.792 | 1.792 | 1.621 | 1.792 | 1.787 |
| softmax_poly6_f32_n64 | 1.343 | 1.196 | 1.343 | 0.959 | 1.266 | 1.289 | 1.339 |
| layernorm_f32_n64 | 2.870 | 2.642 | 2.870 | 1.734 | 2.772 | 2.854 | 2.862 |
| dot_f16_fma_n64 | 0.361 | 0.331 | 0.361 | 0.361 | 0.361 | 0.361 | 0.356 |
| dot_f16_fwma_n64 | 0.651 | 0.544 | 0.519 | 0.651 | 0.629 | 0.651 | 0.643 |
| dot_f16_widen_n64 | 0.808 | 0.700 | 0.675 | 0.808 | 0.786 | 0.731 | 0.803 |


The conditional projections still leave most FP32/64 pairs above one. The paired reduction tree
softmax/VLEN512 projection crosses one, but it is not a measured recovery and
its exception remains. Each proposed implementation needs the same frozen
comparison, numerical checks and independent physical qualification before
its gain can be used by the gate.

## Reproducing and checking the profile

Use `FROST_VEC_FP_PROFILE` with the registered benchmark tests and preserve the
matching `sw.S` disassembly and complete UART log. The analysis command is
shown in the [benchmark README](../sw/apps/vec_perf_bench/README.md). It checks
all 13 FP pairs and both memory references, both scalar/vector windows, exact
cycle boundaries, consecutive samples and matched lane/cache handshakes. The
published JSON retains counts, instruction latency histograms, queue waits,
control categories and the savings used by each scenario.

The initial VLEN 128 capture selected three outdated row IDs. It is excluded
from these results; the corrected replay captures all requested kernels and
reproduces every original count. No benchmark instructions were changed to
collect the profile.
