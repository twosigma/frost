# Zvvm comparison sources

These files freeze the vector-configuration and CSR modules from
`2d4197c1b81312e72a9bd8867a98c3bc6438de17` under `hw/rtl/cpu_and_mem/cpu/`:

- `baseline_vec_cfg_unit.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_cfg_unit.sv`)
- `baseline_vec_vtype_tracker.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_vtype_tracker.sv`)
- `baseline_int_muldiv_shim.sv` (`hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/int_muldiv_shim.sv`)
- `baseline_csr_file.sv` (`hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv`)

The memory and decode snapshots use `376203ecee1f71383fb5a7e0c83d7af9db9c5183`.

- `baseline_instr_decoder.sv` (`hw/rtl/cpu_and_mem/cpu/id_stage/instr_decoder.sv`)
- `baseline_vec_head_mmu.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv`, with `vec_page_reuse` omitted so single-unit reads share the production `vec_page_reuse`)

Each snapshot keeps its original body and changes only the module name (and the
internal `baseline_vec_cfg_unit` instance name in `baseline_vec_vtype_tracker`
and `baseline_int_muldiv_shim`).

Keep these snapshots fixed when editing production logic. `zvvm_off_equiv`
compares them against the current modules with all Zvvm switches at their
default (0) at VLEN 128, 256 and 512. The explicit-zero tasks run at VLEN 256
and 512.
