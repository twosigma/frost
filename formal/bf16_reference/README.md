# BF16 comparison sources

These files freeze the changed execution and decode logic from
`cfd615e66d16564be211f963f2ba7e5afd9bed5c` under `hw/rtl/cpu_and_mem/cpu/`.
Each module starts at its declaration, uses a `baseline_` prefix for its
name and the executor's lane instantiations, and keeps the original body.
The decoder uses `baseline_rules::vector_fp_ok`. The five functions in
`baseline_rules` are copied from that revision's `riscv_pkg.sv`. The rest of
the package, including the selected binary16 setting, and unchanged units
are common inputs to the two sides. The default binary16 setting is one.

The lane snapshot computes FP16 multiply-adds in a separate `vec_fma`. The
production lane computes them in the pipeline it shares with FP32 and FP64, so
a comparison with FP16 arithmetic in flight spans both units. The target
`fp16_fma_fold_equiv` compares them directly.

The induction tasks of `bf16_off_equiv` read `current_vec_fp_lane.sv` in place
of the lane snapshot. It is the current lane without its BF16 additions, under
the snapshot's module name, so its registers pair with the production lane's.
It was derived from `hw/rtl/cpu_and_mem/cpu/vector/vec_fp_lane.sv` of
`0fad8a4a6c27ac727e6f0eea8426e6ca46775e67` and incorporates the four-stage
pipelined estimate changes (fixed unit depth 4, lane latency 6, pipelined
ready/selector contract) and pad-free FP16/widening execution (`MetaDepth = 9`,
depth-2 widening operand line, direct FP16 FMA launch at lane latency 9,
widening FMA at lane latency 11, and widening `vfwcvt.f.f` at lane latency 4).
Apart from the header comment and the module name,
three edits separate the two: `unit_depth` has no arm for kind 7, the BF16
converter and its signals are gone, and the result selection has no arm for
kind 7.

The induction compares symbolic instructions under the harness's execution
restrictions. The harness can exercise reserved widening at SEW=8, which
dispatch rejects. The frozen lane's separate FP16 unit handles that form
differently from the shared pipeline. The single reset-frame bounded check
and directed cover tasks still read the frozen `baseline_vec_fp_lane.sv`
snapshot; the directed covers do not exercise estimates, and a multi-cycle
comparison against that frozen lane covering estimates would require a
latency-aware reference.

Keep the snapshots fixed when editing production logic. A comparison with
the half switch off uses that same switch on both sides. The comparison
observes valid data, flags, byte writes, tags and control, including recovery.
The connected retirement partitions separately observe trap and CSR state.
