# Zvvm comparison sources

These files freeze the vector-configuration and CSR modules from
`2d4197c1b81312e72a9bd8867a98c3bc6438de17` under `hw/rtl/cpu_and_mem/cpu/`:

- `baseline_vec_cfg_unit.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_cfg_unit.sv`)
- `baseline_vec_vtype_tracker.sv` (`hw/rtl/cpu_and_mem/cpu/vector/vec_vtype_tracker.sv`)
- `baseline_int_muldiv_shim.sv` (`hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/int_muldiv_shim.sv`)
- `baseline_csr_file.sv` (`hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv`)

The decoder and the original memory snapshot use `376203ecee1f71383fb5a7e0c83d7af9db9c5183`.

- `baseline_instr_decoder.sv` (`hw/rtl/cpu_and_mem/cpu/id_stage/instr_decoder.sv`)
- The memory comparison now uses `ordinary_vec_head_mmu.sv`. This is the
  non-tile head from the same revision with the separate translation
  and index capture policies described below. The comparison shares `vec_page_reuse`
  with the production head.

Each fixed snapshot keeps its original body and changes only the module name (and the
internal `baseline_vec_cfg_unit` instance name in `baseline_vec_vtype_tracker`
and `baseline_int_muldiv_shim`).

Keep these snapshots fixed when editing production logic. `zvvm_off_equiv`
compares them against the current modules with all four switches set to
zero at VLEN 128, 256 and 512.

## Ordinary memory comparison

The original two-entry head clears its translation cache between
instructions. Each instruction requests a walk for its first page that
needs translation.
A comparison against those exact request cycles would reject intended
changes to ordinary memory timing. The ordinary reference applies the
four-entry permission and lifetime rules to that pre-tile algorithm.
It derives both rights directly from PTE bits. It retains the original
non-tile address, admission and execution paths. The comparison still
checks every external output, all valid bits, both registered hits and
the replacement pointer. It compares each valid entry's VPN, frame and
permissions, and each saved result with a registered hit. On a reset
edge the production table can capture a reply in an invalid entry.
A separate assertion checks that reset clears all valid bits and hits
in both copies. No tile instruction is enabled in this reference.
The standalone page proofs check the shared helper.

For indexed accesses the reference branches directly on the element's
register offset and the saved offset. A matching active index after the
first launch uses the original captured register. The state comparison
includes that offset as well as all the captured data. The head tests
and indexed proofs check register boundaries and interrupt restart.
