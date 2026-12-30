# FROST CPU core file list: RV64GCB, in-order IF/PD/ID front end,
# Tomasulo out-of-order back end

# Shared cache and CPU types.
$(ROOT)/hw/rtl/lib/cache/cache_perf_pkg.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/misaligned/ma_pkg.sv

# Pipeline Stage 1: Instruction Fetch (IF)
-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.f

# Pipeline Stage 2: Pre-Decode (PD)
-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/pd_stage/pd_stage.f

# Pipeline Stage 3: Instruction Decode (ID)
-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/id_stage/id_stage.f

# Register file (one generic module, instanced for integer and FP)
-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/wb_stage/regfile.f

# Tomasulo wrapper (ROB, RAT, RS, CDB, FU shims, LQ, SQ)
-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f

# Dispatch unit
$(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.sv

# Branch/jump resolution (combinational, wrapped by branch_resolution.sv)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/branch_jump_unit.sv

# CSR file and local AIA interrupt files
-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/csr/csr.f

-f $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vector.f

$(ROOT)/hw/rtl/peripherals/imsic/imsic_priority.sv
$(ROOT)/hw/rtl/peripherals/imsic/imsic_file.sv

# Trap unit (exception/interrupt handling)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/control/trap_unit.sv

# Page-table walker shared by both MMUs (the data MMU and DTLB are in the
# wrapper's list)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/ptw.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/l2tlb.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/walk_request_select.sv
$(ROOT)/hw/rtl/lib/line_align.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/misaligned/ma_engine.sv

# cpu_ooo glue submodules
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/pipeline_control/ooo_pipeline_control.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/register_files/ooo_register_files.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/data_mem_request_router.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/recovery/ex_comb_synthesizer.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/perf_counter_aggregator.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/frontend_validity_tracker.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/decoded_bundle_queue.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/commit/commit_actions.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/branch_resolution.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/early_misprediction_recovery.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/misprediction_flush_controller.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/ras_flush_checkpoint.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/tage_history.sv

# RVY program counter capability state (instantiated only with FROST_RVY)
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/rvy/rvy_pcc.sv

# OOO CPU top-level integration
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/coherent_atomic_guard.sv
$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.sv
