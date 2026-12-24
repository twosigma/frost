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

Keep the snapshots fixed when editing production logic. A comparison with
the half switch off uses that same switch on both sides. The comparison
observes valid data, flags, byte writes, tags and control, including recovery.
The connected retirement partitions separately observe trap and CSR state.
