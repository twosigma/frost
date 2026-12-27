# Two-lane FP measurements and next steps

These are historical notes on the two-lane checkpoint named below. Current
executor behavior, including ordered sums and retired CSR tracking, is described
in the [vector unit notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md).

The two-lane measurements isolate element throughput from memory and
instruction costs. The [lane guide](vector_fp_lanes.md) lists the supported
lane counts and gives area measurements for each.

## Revisions, controls and validation

The base is `60f01300b22d0d765a7c31e78ba6da857feb6cdb`; the two-lane RTL is
`192b8945d603925825c34cd6f4c5096ab77c7fdc`. All 344 RTL files match the
validated candidate in the profiling snapshots.

The benchmark comes from `d6d685858dee34b5b4259dab0ce158bdb9b71580`. Every
run uses the same loadable image, SHA-256
`071c35802b671e3560415f4c4544738f78d4d5ad5de8fac1cdf3943f18eb33f0`, at VLEN
128, 256, and 512. Runs use cached DDR, latency 80, zero jitter and reordering,
seed 1, and zero register initialization. The container is
`frost:toolchain-linux`, image
`sha256:a02697a10cea69edee047b2b28bdd356b6427398a8924e79a9a2b6a5f4636f78`, with
GCC 16.2.0, Verilator 5.054, and cocotb 2.1.0. Each cocotb invocation starts
with a clean build directory; compatible compiled models may be imported.

The two-lane validation passed:

- 79,560 SoftFloat executor cases across VLEN 128, 256, and 512 and both VRF
  read latency settings, plus 2,112 lane initiation checks. Coverage includes
  all rounding modes, signed zero, subnormal and exceptional values, sNaNs,
  flags, masking, tails, unaligned starts, supported aliases, and reset.
- 60,000 standalone FP16 FMA differential cases on retained arithmetic, plus
  120,000 cases on the uninstantiated FP32 and FP64 reference cores.
- `vec_fp_test` and `vec_dot_fp` at all three widths.
- All 13 FP workloads improve across all three widths. All non-FP comparisons
  and all scalar counts match the base.
- CoreMark and `csr_test` match the base across BRAM, DDR, and vector-enabled
  DDR runs (ten control configurations in total).
- At that checkpoint, `memset_256` at VLEN 512 remained a gate failure inherited
  from the base; later scalar changes on `main` resolved that entry.

## Profiling method

The optional `FROST_VEC_FP_PROFILE` recorder samples named signals after each
CPU edge. It observes instruction admission, lane/core launch and return, VMU
commands and cache handshakes, ROB head/retirement, FP scalar transport, and
the benchmark's CSR cycle reads. Marker overhead samples are removed using the
two cycle-read values rather than a guessed offset. Every partition reconciles
to the corresponding printed vector count, and scalar windows are also
reconciled. The profiler leaves all benchmark counts unchanged.

The profile separates execution into a disjoint occupancy partition, with FP
execution taking priority, then VMU, memory admission, integer-vector execution,
issue, scalar operand wait, and scalar control/configuration. Inclusive queue
waits are tracked separately because they overlap the work blocking admission.
No FP/VMU execution overlap or overlapping FP instruction contexts occurred in
the two-lane checkpoint.

- **Element wait** is the exposed executor wait/drain while an arithmetic
  result remains outstanding. Ordered and unordered reduction waits are tracked
  separately.
- **FP setup/stream/write** includes operand capture, extraction, launch,
  reduction feedback between elements, result formatting, writeback, and flag
  completion.
- **Memory admission** counts head-MMU activity while neither FP nor VMU is
  active; it includes descriptor, address/check, and retirement steps, not only
  translation.
- **Issue/int** includes VIQ admission/bookkeeping and the integer vector
  executor.
- **Control/config** includes scalar work, vector front-end gaps, calls, the
  measurement wrapper, and vector configuration.

## Conclusions

- Element beats launch on consecutive cycles within an instruction, while the
  next FP instruction waits for the previous instruction to complete. GEMM
  uses eight active columns at both VLEN 256 and VLEN 512.
- Ordered and unordered sum reductions both use the sequential lane path in this
  checkpoint, so changing element launch width does not shorten reduction
  chains.
- Memory service and admission form the largest component in the streamed dot,
  axpy, GEMV, and GEMM kernels.
- Independent instruction opportunities are concentrated in softmax, layer
  normalization, and the explicit-widening half dot. Every other FP target has
  no observed independent FP or VMU queue waits in these windows.
- FP scalar operand transport runs through the scalar engine and mostly overlaps
  other execution, so removing transport alone leaves most targets unchanged.

## Follow-up priorities

These priorities follow from the two-lane profile. The accepted next sequence is
[floating-point instruction ownership](vector_fp_next.md).

1. **Vector-memory item: reduce command/admission cost and overlap independent
   transfers.** This addresses the largest component in streamed kernels and
   belongs to the separate vector-memory item rather than FP lane replication.
2. **Ordered-reduction adder: shorten ordered addition without reassociation.**
   This is first priority for ordered-dot kernels. The dedicated adder uses
   four or five stages and a four-to-five-cycle recurrence, as described in the
   [ordered accumulation notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md).
3. **Vector FP datapath: fixed unordered reduction tree on the existing two
   lanes.** This targets softmax and layer normalization for operations whose
   contract permits reassociation while keeping ordered sums sequential. It
   remains deferred.
4. **Vector FP datapath: reuse the seven-stage scalar F/D pipeline for
   elementwise operations.** Replacing the separate FP32 and FP64 FMA cores in
   each lane reduces arithmetic latency and duplicated area. This change is
   accepted in [vector_fp_next.md](vector_fp_next.md).
5. **Vector FP datapath: admit independent instructions while previous work
   drains.** Checking RAW, WAW, and WAR against live FP contexts and the VMU
   hazard mask targets the blocked independent work in softmax, layer
   normalization, and widening FP16 dot. This change is accepted in
   [vector_fp_next.md](vector_fp_next.md).
6. **Vector control/software item: reduce exposed loop and setup work, and
   scalar FP transport.** Both are lower priority than memory, reductions,
   shared arithmetic, and overlap.

Wider beat execution beyond two lanes remains deferred because instruction,
memory, and reduction waits dominate.

## Reproducing and checking the profile

Use the frozen 53-pair benchmark image identified above with the recorder and
analyzer from `4cc6e4a868125edd657d82f00e7898148645365a`. In that checkout,
set `FROST_VEC_FP_PROFILE` to a CSV path under `/workspace` when running the
registered benchmark. This example captures VLEN 256 and saves the UART log.

```bash
FROST_VEC_FP_PROFILE=/workspace/fp256.csv \
    ./scripts/frost.py cocotb vec_perf_bench_v256 > fp256.log
```

Keep the `sw.S` disassembly from the same executable. Analyze the saved files
in that checkout, setting `--vlen` to the width used for the capture.

```bash
./scripts/frost.py run python3 tests/analyze_vector_fp.py \
    --trace fp256.csv --disassembly sw/apps/vec_perf_bench/sw.S \
    --uart fp256.log --vlen 256 --output fp256.json
```

The analyzer checks all 13 FP pairs and both memory references, both
scalar/vector windows, exact cycle boundaries, consecutive samples, and
matched lane/cache handshakes.
