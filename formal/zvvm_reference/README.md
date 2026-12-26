# Zvvm comparison sources

These files freeze the vector-configuration and CSR modules from
`2d4197c1b81312e72a9bd8867a98c3bc6438de17` under `hw/rtl/cpu_and_mem/cpu/`:

- `baseline_vec_cfg_unit.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_cfg_unit.sv`)
- `baseline_vec_vtype_tracker.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_vtype_tracker.sv`)
- `baseline_int_muldiv_shim.sv` (`hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/int_muldiv_shim.sv`)
- `baseline_csr_file.sv` (`hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv`)

Each snapshot keeps its original body and changes only the module name (and the
internal `baseline_vec_cfg_unit` instance name in `baseline_vec_vtype_tracker`
and `baseline_int_muldiv_shim`).

Keep these snapshots fixed when editing production logic. `zvvm_off_equiv`
compares them against the current modules with all Zvvm switches at their
default (0) at VLEN 128, 256 and 512. The explicit-zero tasks run at VLEN 256
and 512.
