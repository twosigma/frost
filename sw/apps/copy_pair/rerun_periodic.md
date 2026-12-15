# Complete the periodic capture

The completed X3 session at hardware/software revision
`816a109e98801dbb7272e49db90393d74bf5ffe4` returned exit 4 because its 30 periodic
windows lacked complete interrupt observations. The other 160 windows passed
the five-run gates; retain the original data. The
[audit and calibration limits](../../../perf-modeling/results/x3_copy_pair/README.md)
explain which comparisons are supported.

Use the software SHA in `PERFCAPTURE R5 READY` and the existing identified
profiling image. Rerun only `copy_pair` group 7, five times, with
`EXTRA_CFLAGS='-DCOPY_PAIR_KERNELS=0x080 -DCOPY_PAIR_SHIFT=0'`.
Record the hardware and software revisions separately. This repair needs no
RTL change or new synthesis. The operator's session procedure contains the
image digest, compiler selection, cable selection, persistent-unit commands,
ECC checks and exact native invocations. Do not rerun `dram_timing`, steady
copies or strides without DMA to repair the missing observation.

Keep new logs and executables in a fresh directory. Parse each run with
`--check-gates`; a successful run has six matching
`CAPTURE_DUTY ... method=deadline_resume_v1 ... clock_ok=1` records. At the end:

```sh
./scripts/frost.py run python3 perf-modeling/tools/capture_results.py \
  <new-run-directory>/copy_pair_run[1-5].log \
  --out <new-run-directory>/measurements.json --check-gates --min-runs 5
```

The required final exit is **0**, with no failed, repeat or unmeasured gates.
Each capture must have application `copy_pair`, shift 0, mask `0x080`, default
DMA length, method `deadline_resume_v1`, period 131072 and burst 2048. Every
window needs at least one interrupt and zero refused starts. The sum of the
firmware bounds must be below 0.5% of the window cycles and at most 0.4%
of `interrupts × 131072` cycles. The second limit uses the window's average
bound per interrupt. A
`<<PASS>>` marker alone does not establish duty. Exit 1 rejects measured gates,
2 rejects malformed output, 3 requests additional retained repetitions and
4 still lacks complete duty evidence; none accepts this rerun.

For an exit-3 spread request, retain the first five and acquire ten more with
identical software and settings, then check all fifteen together. Preserve
and report functional, ECC, refusal and measured-duty failures before retrying.
Do not discard slow runs or include old periodic logs in the new repeat series.

The firmware bound spans each timer deadline through a checkpoint after MRET.
It includes pending entry, save/restore, return recovery and normal work before
the checkpoint. An excess cannot be dismissed as observer overhead. The clock
check requires the common CPU/SoC clock of the identified image.

Checkpoint instructions are part of the new periodic workload and its measured
cycles. Keep the new series separate and use the saved executable for exact
predictions. The DMA schedule is unchanged. Existing nonperiodic observations
remain independent inputs; this repair does not establish U08 model closure.
