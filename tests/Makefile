#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

# Verilator build for cocotb. TOPLEVEL selects sources below; unlisted tops,
# including frost and cpu_tb, use hw/rtl/frost.f.

# Simulation configuration:
SIM             := verilator
TOPLEVEL_LANG   ?= verilog
TOPLEVEL        ?= cpu_tb
# Python test module(s) to run (comma-separated for multiple)
COCOTB_TEST_MODULES ?= cocotb_tests.test_directed_traps
# Git repository root (with fallback for Docker/non-git contexts)
ROOT            ?= $(shell git rev-parse --show-toplevel 2>/dev/null || echo /workspace)
WAVES           ?= 0
SIM_BUILD       ?= sim_build

# Generated HDL sources built into $(SIM_BUILD) by specific unit benches.
# Coverage annotation regenerates every entry through the same Makefile rules.
X3_CONE := $(SIM_BUILD)/x3_ddr_cone.sv
VCU118_CONE := $(SIM_BUILD)/vcu118_ddr_cone.sv
EARLY_JALR_OFF_PKG := $(SIM_BUILD)/riscv_pkg.sv
EARLY_JALR_OFF_CPU_F := $(SIM_BUILD)/cpu_ooo_early_jalr_off.f
EARLY_JALR_OFF_TOP_F := $(SIM_BUILD)/cpu_top_early_jalr_off.f
GENERATED_COVERAGE_SOURCES := $(X3_CONE) $(VCU118_CONE) $(EARLY_JALR_OFF_PKG)

export TOPLEVEL COCOTB_TEST_MODULES TOPLEVEL_LANG SIM ROOT

# RTL sources by toplevel
ifeq ($(TOPLEVEL),coherence_endpoints_test_harness)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_prefetch_test_harness)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence_home.f \
        $(ROOT)/hw/rtl/lib/cache/l2_stream_prefetcher.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_prefetch_agent.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_prefetch_pause.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_prefetch_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_home_completions)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence_home.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_array)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        $(ROOT)/hw/rtl/lib/cache/cache_tag_merge.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_array.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_home_array)
COMPILE_ARGS := -I$(ROOT)/hw/rtl/lib/cache \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        $(ROOT)/hw/rtl/lib/cache/cache_tag_merge.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_home_array.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),frost_tag_controller)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        $(ROOT)/hw/rtl/lib/cache/frost_tag_decide.sv \
        $(ROOT)/hw/rtl/lib/cache/frost_tag_controller.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_l1d)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence_home.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_home)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence_home.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_cluster_test_harness)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence_home.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherence_readers_test_harness)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/frost.f \
        $(ROOT)/hw/rtl/lib/cache/coherence_readers_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),sfence_operand_store)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/sfence_operand_store.sv
else ifeq ($(TOPLEVEL),dispatch_rs_router)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/dispatch_routing/dispatch_rs_router.sv
else ifeq ($(TOPLEVEL),tomasulo_perf_counters)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/perf/tomasulo_perf_counters.sv
else ifeq ($(TOPLEVEL),reorder_buffer)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),register_alias_table)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/register_alias_table/register_alias_table.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),reservation_station)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),rs_issue2_selector)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/rs_issue2_selector.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),cdb_arbiter)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/cdb_arbiter/cdb_arbiter.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),fu_cdb_adapter)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/fu_cdb_adapter/fu_cdb_adapter.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),cache_dma_peer)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.f \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/atomics/sc_pending_unit.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/coherence/lq_coherence_port.sv \
        $(ROOT)/hw/rtl/lib/cache/dma_coherence_sequencer.sv
VERILOG_SOURCES := $(ROOT)/verif/cocotb_tests/cache/cache_dma_peer.sv
else ifeq ($(TOPLEVEL),load_queue)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),sq_early_addr_pipeline)
COMPILE_ARGS :=
VERILOG_SOURCES := $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/store_addr/sq_early_addr_pipeline.sv
else ifeq ($(TOPLEVEL),store_wbuf)
COMPILE_ARGS :=
VERILOG_SOURCES := $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_wbuf.sv
else ifeq ($(TOPLEVEL),store_queue)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),int_alu_shim)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fu_shims.f
VERILOG_SOURCES := $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv
else ifeq ($(TOPLEVEL),int_muldiv_shim)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fu_shims.f
VERILOG_SOURCES := $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv
else ifeq ($(TOPLEVEL),fp_shim)
# FP shim unit test, with the FP engine behind it
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/fu_shims.f
VERILOG_SOURCES := $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv
else ifeq ($(TOPLEVEL),fp_engine_equiv_harness)
# FP engine against Berkeley SoftFloat: Spike's build of the library, installed
# in the frost image, supplies the reference through DPI-C.
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/dsp_tiled_multiplier_unsigned.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/bf16_convert.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_engine.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_div_unit.sv \
        $(ROOT)/hw/sim/fp_equiv_stimulus_pkg.sv \
        $(ROOT)/hw/sim/fp_engine_equiv_harness.sv \
        $(ROOT)/hw/sim/fp_softfloat_ref.c \
        -CFLAGS -I/usr/local/include \
        -LDFLAGS '-L/usr/local/lib -Wl,-rpath,/usr/local/lib -lsoftfloat'
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_cfg_unit)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_cfg_unit.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_div_lane)
VERILOG_SOURCES := $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_div_lane.sv
else ifeq ($(TOPLEVEL),vec_matrix_bf16_pair)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_matrix_bf16_pair.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_matrix_exec)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_ordered_add.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_matrix_bf16_pair.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_matrix_int_reduce.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_matrix_exec.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_fixed_lane)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_fixed_lane.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_ordered_sum)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_ordered_add.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_f2f_widen.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_ordered_sum.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_ordered_add_equiv_harness)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_ordered_add.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_fma.sv \
        $(ROOT)/hw/sim/vec_ordered_add_equiv_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),fp_fma_pipe_equiv_harness)
# Pipelined FP multiply-add against Berkeley SoftFloat, one operation per cycle.
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_fma_pipe.sv \
        $(ROOT)/hw/sim/fp_equiv_stimulus_pkg.sv \
        $(ROOT)/hw/sim/fp_fma_pipe_equiv_harness.sv \
        $(ROOT)/hw/sim/fp_softfloat_ref.c \
        -CFLAGS -I/usr/local/include \
        -LDFLAGS '-L/usr/local/lib -Wl,-rpath,/usr/local/lib -lsoftfloat'
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),dispatch)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),branch_jump_unit)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/branch_jump_unit.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),commit_actions)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/commit/commit_actions.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),ex_comb_synthesizer)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/recovery/ex_comb_synthesizer.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),early_misprediction_recovery)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/early_misprediction_recovery.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),misprediction_flush_controller)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/misprediction_flush_controller.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),tage_history)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/tage_history.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),branch_resolution)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/ex_stage/branch_jump_unit.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/branch_recovery/branch_resolution.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),data_mem_response_mux_tb)
# Data-memory response mux bench: a request router fed the mux's merged payload,
# compared with a reference router fed the separate inputs on every cycle
# after two startup reset edges
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/data_mem_request_router.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/data_mem_response_mux.sv \
        $(ROOT)/hw/sim/data_mem_response_mux_lut_models.sv \
        $(ROOT)/hw/sim/data_mem_response_mux_tb.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),data_mem_request_router)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/memory_if/data_mem_request_router.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),trap_unit)
# Trap unit interrupt/MRET arbitration unit test
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/control/trap_unit.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),frontend_validity_tracker)
# CPU OOO frontend validity/control-flow tracker unit test
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/frontend_validity_tracker.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),decoded_bundle_queue_tb)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/dispatch/dispatch.f \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/pipeline_control/ooo_pipeline_control.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/frontend_validity_tracker.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/frontend_control/decoded_bundle_queue.sv
VERILOG_SOURCES := $(ROOT)/hw/sim/decoded_bundle_queue_tb.sv
else ifeq ($(TOPLEVEL),perf_counter_aggregator)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/cache/cache_perf_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/perf_counter_aggregator.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),perf_csr_half_test_harness)
# Preselected perf-counter CSR half against the full-width read (aggregator,
# commit bus pipeline, commit actions and csr_file)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/cache/cache_perf_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/perf/perf_counter_aggregator.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/commit/commit_actions.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/commit_bus/commit_bus_pipeline.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/csr/rvy_csr_caps.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv \
        $(ROOT)/hw/sim/perf_csr_half_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),ooo_pipeline_control)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/pipeline_control/ooo_pipeline_control.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),generic_regfile)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/ram/mwp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/wb_stage/generic_regfile.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),ooo_register_files)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/ram/mwp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/wb_stage/generic_regfile.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/register_files/ooo_register_files.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),return_address_stack)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/return_address_stack.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),backing_btb)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_block_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/backing_btb.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),fetch_dir_4b)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/fetch_dir_4b.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),tage_predictor)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/loop_predictor.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/tage_predictor.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),ittage_predictor)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/branch_prediction/ittage_predictor.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),dmmu)
# Data-MMU resolution, pipeline throughput, and recovery tests
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/dtlb.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),immu_test_harness)
# Instruction MMU behind a model of the fetch-PC register
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/dtlb.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/immu.sv \
        $(ROOT)/hw/sim/immu_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),rvc_decompressor)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/c_extension/rvc_decompressor.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),fetch_parcel_queue)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/fetch_parcel_queue.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),if_stage)
# IF-stage top-level integration test (the ITLB's generic TLB module comes
# from the mmu directory; the full-core lists get it via tomasulo_wrapper.f)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_block_ram.sv \
        $(ROOT)/hw/rtl/lib/stall_capture_reg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/dtlb.sv \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),if_fetch_provider_tb)
# Coupled IF-stage + cached fetch_provider boundary-width integration bench
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_block_ram.sv \
        $(ROOT)/hw/rtl/lib/stall_capture_reg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/dtlb.sv \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.f \
        $(ROOT)/hw/rtl/cpu_and_mem/imem_predecode_line.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/fetch_provider.sv
VERILOG_SOURCES := $(ROOT)/hw/sim/if_fetch_provider_tb.sv
else ifeq ($(TOPLEVEL),pd_stage)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/if_stage/c_extension/rvc_decompressor.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/pd_stage/pd_target_high_precompute.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/pd_stage/pd_redirect_next.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/pd_stage/pd_stage.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),instruction_type_decoder)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/id_stage/instruction_type_decoder.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),id_stage)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/id_stage/id_stage.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),tomasulo_coherent_cut_test_harness)
VERILOG_SOURCES += $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_coherent_cut_test_harness.sv
COMPILE_ARGS += -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f \
        -f $(ROOT)/hw/rtl/lib/cache/coherence_home.f
else ifeq ($(TOPLEVEL),tomasulo_wrapper)
# Tomasulo integration wrapper block test (ROB + RAT + RS + CDB arbiter)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),sdp_packed_tag_uram)
# Width-generic packed tag UltraRAM unit bench
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/sdp_packed_tag_uram.sv
VERILOG_SOURCES :=
else ifneq ($(filter $(TOPLEVEL),sdp_ram_byte_en sdp_block_ram sdp_block_ram_dc \
                sdp_block_ram_dc_init tdp_bram_dc_byte_en),)
# RAM wrapper unit benches (the ASIC flow's SRAM macros)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/$(TOPLEVEL).sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),frost_cache)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        $(ROOT)/hw/rtl/lib/cache/cache_perf_pkg.sv \
        $(ROOT)/hw/rtl/lib/cache/frost_cache.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),frost_cache_test_harness)
# Cache hierarchy unit bench (L1/L2 + AXI bridge + behavioral memory)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cache/cache.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),jtag_tap)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/jtag_tap.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),dtm_core)
# Debug transport module unit bench (dtmcs/dmi registers, request handshake)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/dtm_core.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),debug_module)
# Debug module unit bench (the DMI face)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/debug_dirty_next.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/coherent_debug_request_count.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/debug_module.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),debug_slice_writer)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/sdp_block_ram_dc.sv \
        $(ROOT)/hw/rtl/lib/fifo/dc_fifo.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/coherent_debug_request_count.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/debug/debug_slice_writer.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),debug_fetch_barrier_tb)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/imem_predecode_line.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/fetch_provider.sv \
        $(ROOT)/hw/rtl/cpu_top/debug_fetch_barrier.sv
VERILOG_SOURCES := $(ROOT)/hw/sim/debug_fetch_barrier_tb.sv
else ifeq ($(TOPLEVEL),cdc_synchronizers_tb)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/cdc/cdc_sync.sv \
        $(ROOT)/hw/rtl/lib/cdc/cdc_reset_sync.sv
VERILOG_SOURCES := $(ROOT)/verif/cocotb_tests/lib/cdc_synchronizers_tb.sv
else ifneq ($(filter $(TOPLEVEL),axi_cdc axi_cdc_reset_pair_tb cdc_mailbox cdc_reset_pair),)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cdc/cdc.f \
        -f $(ROOT)/hw/rtl/lib/fifo/fifo.f \
        $(ROOT)/hw/rtl/lib/axi/axi_cdc.sv
VERILOG_SOURCES :=
ifeq ($(TOPLEVEL),axi_cdc_reset_pair_tb)
VERILOG_SOURCES += $(ROOT)/hw/sim/axi_cdc_reset_pair_tb.sv
endif
else ifeq ($(TOPLEVEL),async_fifo)
# Asynchronous FIFO unit bench (Gray pointers over the dual-clock block RAM)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cdc/cdc.f \
        -f $(ROOT)/hw/rtl/lib/fifo/fifo.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),dc_fifo)
# Dual-clock FIFO unit bench (related clocks, binary pointers)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/sdp_block_ram_dc.sv \
        $(ROOT)/hw/rtl/lib/fifo/dc_fifo.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),uart_tx)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/uart_tx.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),uart_rx)
COMPILE_ARGS := $(ROOT)/hw/rtl/peripherals/uart_rx.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),hang_triage)
# Hang-triage console takeover unit bench
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/hang_triage.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),cdc_gray_count)
# Gray-coded event counter unit bench
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cdc/cdc.f
VERILOG_SOURCES :=
else ifneq ($(filter $(TOPLEVEL),eth10g_pcs_rx eth10g_pcs_tx),)
COMPILE_ARGS := -f $(ROOT)/hw/rtl/net10g/net10g.f
VERILOG_SOURCES :=
else ifneq ($(filter $(TOPLEVEL),nic_pause_tx nic_pause_rx),)
COMPILE_ARGS := $(ROOT)/hw/rtl/peripherals/nic/$(TOPLEVEL).sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_desc_fetch)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_desc_fetch.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_irq)
# NIC interrupt block unit bench (status, mask, moderation)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_irq.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_dma_front)
# NIC DMA front-end unit bench (entries, arbitration, refusal, drain)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_dma_front.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),dma_test_engine_axi)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/axi/axil_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_reg_bridge.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_source_checker.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/dma_test_engine.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/dma_test_engine_axi.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),dma_test_engine)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/dma_test_engine.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_byte_pack)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_byte_pack.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_byte_unpack)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_byte_unpack.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_rx_engine)
# NIC RX engine unit bench (descriptor supply, filter, packer, status writes)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_desc_fetch.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_completion.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_byte_pack.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_rx_engine.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_tx_engine)
# NIC TX engine unit bench (descriptor supply, validation, reorder, unpacker, status writes)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_desc_fetch.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_completion.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_byte_unpack.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_tx_beat_merge.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_tx_segment.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_tx_engine.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_tx_segment)
# NIC frame segmentation stage unit bench
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_tx_beat_merge.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_tx_segment.sv
VERILOG_SOURCES :=
else ifneq ($(filter $(TOPLEVEL),vcu118_sgmii_link vcu118_phy_mdio),)
COMPILE_ARGS := $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/lib/cdc/cdc_sync.sv \
        $(ROOT)/boards/vcu118/vcu118_eth1g.sv
VERILOG_SOURCES :=
else ifneq ($(filter $(TOPLEVEL),nic_top nic_engine nic_mac_cdc nic_mac_10g nic_mac_1g nic_pause_rx_wire),)
# The whole NIC, its core engine, or a pluggable MAC block
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cdc/cdc.f \
        -f $(ROOT)/hw/rtl/lib/fifo/fifo.f \
        -f $(ROOT)/hw/rtl/net10g/net10g.f \
        $(ROOT)/hw/rtl/lib/cache/line_port_axi_bridge.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_reg_bridge.sv \
        -f $(ROOT)/hw/rtl/peripherals/nic/nic.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_reset_test_harness)
# NIC reset handshake bench (controller, two MAC domains, FIFOs, counters)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cdc/cdc.f \
        -f $(ROOT)/hw/rtl/lib/fifo/fifo.f \
        $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_domain_reset.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_core_reset_ctrl.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_mac_reset_ctrl.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_reset_ctrl.sv \
        $(ROOT)/hw/rtl/peripherals/nic/nic_reset_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),axil_reg_bridge)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/axi/axil_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_reg_bridge.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),axi_register_slice)
VERILOG_SOURCES := $(ROOT)/hw/rtl/lib/axi/axi_channel_register.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_register_slice.sv
else ifeq ($(TOPLEVEL),axil_register_slice)
VERILOG_SOURCES := $(ROOT)/hw/rtl/lib/axi/axi_channel_register.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_register_slice.sv
else ifeq ($(TOPLEVEL),axi_checker)
COCOTB_PLUSARGS += +axi_check_drain=1
VERILOG_SOURCES := $(ROOT)/hw/rtl/lib/axi/axi_checker.sv
else ifeq ($(TOPLEVEL),axil_checker)
VERILOG_SOURCES := $(ROOT)/hw/rtl/lib/axi/axil_checker.sv
else ifeq ($(TOPLEVEL),axi_coherent_bridge)
COCOTB_PLUSARGS += +axi_check_memory=1
# AXI4 to coherent line-port bridge unit bench
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_bridge_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_coherent_bridge.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),coherent_axi_test_harness)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/cache/coherence.f \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_d_arbiter.sv \
        $(ROOT)/hw/rtl/lib/cache/coherence_dma_ingress.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_bridge_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_coherent_bridge.sv \
        $(ROOT)/hw/rtl/lib/axi/coherent_axi_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),axi_mux_test_harness)
# AXI4 N:1 mux unit bench (three ports, each named separately)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/axi/axi_channel_skid.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_mux_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_mux.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_mux_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),line_port_arbiter_test_harness)
# Line-port arbiter unit bench (arbiter + AXI bridge + behavioral memory)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cache/cache.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_head_mmu)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/misaligned/ma_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vec_page_reuse)
# The head's translation reuse helper, declared beside the head in its file
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/misaligned/ma_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),ma_engine)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/cpu_and_mem/cpu/misaligned/misaligned.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),ptw)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/mmu/ptw.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),soc_axi_slave)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/axi/axi_channel_skid.sv \
        $(ROOT)/hw/rtl/soc_top/soc_axi_slave.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),cpu_axi_master)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_top/cpu_axi_master.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),cpu_uncached_adapter)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_top/cpu_uncached_adapter.sv
VERILOG_SOURCES :=
else ifneq ($(filter $(TOPLEVEL),frost_cluster_memory cluster_alias_read_tb),)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cache/cache.f \
        $(ROOT)/hw/rtl/cpu_top/cpu_axi_master.sv \
        $(ROOT)/hw/rtl/cpu_top/cpu_memory_fabric.sv \
        $(ROOT)/hw/rtl/cpu_top/frost_cluster_memory.sv
ifeq ($(TOPLEVEL),cluster_alias_read_tb)
COMPILE_ARGS += \
        $(ROOT)/hw/rtl/lib/axi/axi_channel_skid.sv \
        $(ROOT)/hw/rtl/soc_top/soc_axi_slave.sv \
        $(ROOT)/hw/sim/cluster_alias_read_tb.sv
endif
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),line_port_axi_bridge)
# Line-port AXI bridge unit bench (the bench plays an AXI slave it never resets)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/cache/line_port_axi_bridge.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),axi_behavioral_memory)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/lib/cache/cache_tag_merge.sv \
        $(ROOT)/hw/sim/axi_behavioral_memory.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),x3_ddr_init)
# X3 power-up DDR4 region writer unit bench (AXI write master only)
COMPILE_ARGS := \
	$(ROOT)/boards/x3/x3_ddr_init.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),vcu118_ddr_init)
COMPILE_ARGS := \
	$(ROOT)/boards/vcu118/vcu118_ddr_init.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),x3_frost)
# Unused SPI and secondary Ethernet outputs on the common subsystem.
COMPILE_ARGS := -Wno-PINMISSING \
    $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_sync.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_reset_sync.sv \
    $(ROOT)/boards/x3/x3_ddr_init.sv \
    $(ROOT)/boards/x3/x3_ecc_reader.sv \
    $(ROOT)/boards/xilinx_bram_loader.sv \
    $(ROOT)/tests/fixtures/jtag_write_model.sv \
    $(ROOT)/tests/fixtures/x3/BUFGCE_DIV.sv \
    $(ROOT)/tests/fixtures/x3/axi_bram_ctrl_0.sv \
    $(ROOT)/tests/fixtures/x3/ddr_subsys_wrapper.sv \
    $(ROOT)/tests/fixtures/x3/jtag_axi_0.sv
VERILOG_SOURCES := $(X3_CONE)
ifneq ($(filter -DFROST_X3_NIC_GTY,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILOG_SOURCES += $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
    $(ROOT)/verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv \
    $(ROOT)/boards/x3/x3_nic_gty.sv
endif
ifneq ($(filter -DFROST_BOARD_CLOCKS,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILOG_SOURCES += $(ROOT)/verif/cocotb_tests/x3_cpu_clock_gty_wiz.sv \
    $(ROOT)/boards/x3/x3_cpu_clock_gty.sv
endif
else ifeq ($(TOPLEVEL),vcu118_frost)
# Exercise the board itself. Cocotb drives the CPU and DDR IP ports.
# Select the real Ethernet ports separately from the CPU clock and DDR tests.
COMPILE_ARGS := -Wno-MODMISSING \
    $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
    $(ROOT)/boards/vcu118/vcu118_ddr_init.sv \
    $(ROOT)/tests/fixtures/jtag_write_model.sv \
    $(ROOT)/tests/fixtures/vcu118/ddr_subsys_wrapper.sv
VERILOG_SOURCES := $(VCU118_CONE)
ifneq ($(filter -DFROST_VCU118_NIC_GTY,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILOG_SOURCES += $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_sync.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_reset_sync.sv \
    $(ROOT)/tests/fixtures/x3/BUFGCE_DIV.sv \
    $(ROOT)/verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv \
    $(ROOT)/boards/vcu118/vcu118_nic_gty.sv
endif
ifneq ($(filter -DFROST_BOARD_ETH1G,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILOG_SOURCES += $(ROOT)/hw/rtl/lib/cdc/cdc_reset_sync.sv \
    $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_sync.sv \
    $(ROOT)/verif/cocotb_tests/nic/vcu118_pcs_pma_1g.sv \
    $(ROOT)/boards/vcu118/vcu118_eth1g.sv
endif
ifneq ($(filter -DFROST_BOARD_CLOCKS,$(FROST_VERILATOR_EXTRA_ARGS)),)
VERILOG_SOURCES += $(ROOT)/tests/fixtures/x3/BUFGCE_DIV.sv \
    $(ROOT)/verif/cocotb_tests/MMCME4_ADV.sv \
    $(ROOT)/boards/vcu118/vcu118_clock.sv
endif
else ifneq ($(filter x3_nic_gty_supervisor vcu118_nic_gty_supervisor,$(TOPLEVEL)),)
GT_BOARD := $(firstword $(subst _, ,$(TOPLEVEL)))
COMPILE_ARGS := $(ROOT)/hw/rtl/peripherals/nic/nic_pkg.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_sync.sv \
    $(ROOT)/hw/rtl/lib/cdc/cdc_reset_sync.sv \
    $(ROOT)/boards/$(GT_BOARD)/$(GT_BOARD)_nic_gty.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),nic_gty_mac_harness)
# A board's transceiver supervisor with the 10G MAC. FROST_VERILATOR_EXTRA_ARGS
# names the supervisor.
GT_BOARD := $(if $(findstring vcu118,$(FROST_VERILATOR_EXTRA_ARGS)),vcu118,x3)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/lib/ram/ram.f \
        -f $(ROOT)/hw/rtl/lib/cdc/cdc.f \
        -f $(ROOT)/hw/rtl/lib/fifo/fifo.f \
        -f $(ROOT)/hw/rtl/net10g/net10g.f \
        $(ROOT)/hw/rtl/lib/cache/line_port_axi_bridge.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_checker.sv \
        $(ROOT)/hw/rtl/lib/axi/axil_reg_bridge.sv \
        -f $(ROOT)/hw/rtl/peripherals/nic/nic.f \
        $(ROOT)/verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv \
        $(ROOT)/boards/$(GT_BOARD)/$(GT_BOARD)_nic_gty.sv \
        $(ROOT)/verif/cocotb_tests/nic/nic_gty_mac_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),x3_ecc_consumer)
COMPILE_ARGS := \
	$(ROOT)/boards/x3/x3_ecc_reader.sv \
	$(ROOT)/hw/rtl/cpu_and_mem/memory_error_unit.sv \
	$(ROOT)/verif/cocotb_tests/x3_ecc_consumer.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),x3_ecc_reader)
# X3 DDR4 ECC register poller unit bench (AXI4-Lite master only)
COMPILE_ARGS := \
	$(ROOT)/boards/x3/x3_ecc_reader.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),aplic_imsic_test_harness)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/aplic/aplic.sv \
        -f $(ROOT)/hw/rtl/peripherals/imsic/imsic.f \
        $(ROOT)/hw/sim/aplic_imsic_test_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),imsic_predecode_harness)
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/peripherals/imsic/imsic.f \
        $(ROOT)/hw/sim/imsic_predecode_harness.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),imsic_decode)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/imsic/imsic_decode.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),imsic)
# IMSIC unit bench (machine and supervisor interrupt files per hart)
COMPILE_ARGS := \
	-f $(ROOT)/hw/rtl/peripherals/imsic/imsic.f
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),memory_error_unit)
# Memory error unit bench (registers, counters, interrupt)
COMPILE_ARGS := \
	$(ROOT)/hw/rtl/cpu_and_mem/memory_error_unit.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),aplic)
# APLIC unit benches (direct delivery and optional MSI forwarding)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/peripherals/aplic/aplic.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),imem_predecode_line)
# Per-line predecode sideband unit bench (cross-check vs the python generator)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/imem_predecode_line.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),sdp_dist_ram_init)
COMPILE_ARGS := $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram_init.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),imem_sideband_scalar_bank_tb)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram_init.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/imem_predecode.sv
VERILOG_SOURCES := $(ROOT)/verif/cocotb_tests/predecode/imem_sideband_scalar_bank_tb.sv
else ifeq ($(TOPLEVEL),imem_predecode)
# Low-BRAM instruction/predecode bank, scalar overlay, and fallback unit bench
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_dist_ram_init.sv \
        $(ROOT)/hw/rtl/lib/ram/sdp_block_ram_dc_init.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/imem_predecode.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),low_bram_fetch_presenter)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/low_bram_fetch_presenter.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),cpu_top)
ifneq ($(findstring +define+FROST_TEST_EARLY_JALR_OFF,$(FROST_VERILATOR_EXTRA_ARGS)),)
EARLY_JALR_OFF := 1
COMPILE_ARGS := -f $(EARLY_JALR_OFF_TOP_F)
CUSTOM_COMPILE_DEPS += $(EARLY_JALR_OFF_PKG) $(EARLY_JALR_OFF_CPU_F) $(EARLY_JALR_OFF_TOP_F)
VERILOG_SOURCES :=
else
COMPILE_ARGS := -f $(ROOT)/hw/rtl/cpu_top/cpu_top.f
VERILOG_SOURCES :=
endif
else ifeq ($(TOPLEVEL),fetch_provider)
# Fetch window provider unit bench (quadrant steer, fetch buffer, fills)
COMPILE_ARGS := \
        $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/imem_predecode_line.sv \
        $(ROOT)/hw/rtl/cpu_and_mem/fetch_provider.sv
VERILOG_SOURCES :=
else ifeq ($(TOPLEVEL),bram_ownership_harness)
# The CPU's AXI master, the SoC bus and the Xilinx BRAM loader
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/frost.f \
        $(ROOT)/tests/fixtures/x3/axi_bram_ctrl_0.sv \
        $(ROOT)/tests/fixtures/x3/jtag_axi_0.sv \
        $(ROOT)/boards/xilinx_bram_loader.sv \
        $(ROOT)/verif/cocotb_tests/bram_ownership_harness.sv
VERILOG_SOURCES :=
else
# Full chip or CPU tests - use complete RTL
COMPILE_ARGS := \
        -f $(ROOT)/hw/rtl/frost.f \

ifeq ($(TOPLEVEL),cpu_tb)
VERILOG_SOURCES := \
        $(ROOT)/hw/sim/cpu_tb.sv  # Include testbench wrapper
else
# frost.sv is already listed in frost.f, so it is not repeated here
VERILOG_SOURCES :=
endif
endif

# Check the complete DDR request channels before the memory drops sidebands.
# RVFI uses the same line bridge as the component harnesses.
ifneq ($(filter frost platform_top frost_cache_test_harness line_port_arbiter_test_harness,$(TOPLEVEL)),)
VERILOG_SOURCES += $(ROOT)/hw/sim/ddr_line_monitor.sv
ifneq ($(filter frost platform_top,$(TOPLEVEL)),)
ifeq ($(filter +define+FROST_RVFI_DII +define+FROST_RVFI_MEMORY,$(FROST_VERILATOR_EXTRA_ARGS)),)
COMPILE_ARGS += +define+FROST_DDR_SOC
endif
else ifeq ($(TOPLEVEL),line_port_arbiter_test_harness)
COMPILE_ARGS += +define+FROST_DDR_PARTIAL
endif
endif

# Compile assertions for every bench. Only the system bench starts with
# assertions disabled and enables them after driving its cold reset.
# The runtime switch is parsed before the first HDL evaluation.
ifeq ($(TOPLEVEL),frost)
VERILOG_SOURCES += $(ROOT)/hw/sim/sim_assertions.cpp
COMPILE_ARGS += --assert +define+FROST_SIM_ASSERTIONS +define+FROST_RUNTIME_DDR
COCOTB_PLUSARGS += +verilator+noassert
else
COMPILE_ARGS += --assert
endif
# Exercise the same runtime parser at the endpoint and in the cache harnesses.
ifneq ($(filter axi_behavioral_memory frost_cache_test_harness line_port_arbiter_test_harness,$(TOPLEVEL)),)
COMPILE_ARGS += +define+FROST_RUNTIME_DDR
endif
COCOTB_PLUSARGS += $(FROST_DDR_PROFILE_ARGS)

# A test that defines FROST_SRAM_MACROS builds the RAM wrappers from the ASIC
# flow's SRAM macros (asic/sram). Their OpenRAM models use delays, so
# Verilator schedules timing. An X that the design assigns, such as a macro's
# read data where the macros leave it undefined, becomes a pseudo-random value.
# Ordinary mode uses a fixed seed and zero variable initialization. The
# random-start settings below also apply to these models.
ifneq ($(findstring +define+FROST_SRAM_MACROS,$(FROST_VERILATOR_EXTRA_ARGS)),)
COMPILE_ARGS += \
        $(ROOT)/asic/sram/frost_sram_1w1r.sv \
        $(ROOT)/asic/sram/frost_sram_2rw.sv \
        $(sort $(wildcard $(ROOT)/asic/sram/macros/*/*.v))
COMPILE_ARGS += --timing
ifneq ($(FROST_RANDOM_START),1)
COMPILE_ARGS += --x-assign unique --x-initial 0
COCOTB_PLUSARGS += +verilator+rand+reset+2 +verilator+seed+1
endif
endif

# ASIC power-up: uninitialized state and hardware declaration initializers
# take seeded random values. Image loading and verification state are separate.
ifeq ($(FROST_RANDOM_START),1)
COMPILE_ARGS += --x-assign unique --x-initial unique --x-initial-edge +define+FROST_RANDOM_START
COCOTB_PLUSARGS += +verilator+rand+reset+2 +verilator+seed+$(FROST_RANDOM_START_VERILATOR_SEED)
endif

export VERILOG_SOURCES

# Make the testbench, its helpers and the shared software report parser importable.
export PYTHONPATH := $(ROOT)/verif:$(ROOT)/tests:$(ROOT):$(PYTHONPATH)

# Parallel compilation jobs: every core by default. Set NUMBER_OF_CPU_CORES in
# the environment to share the host with other runs.
NUMBER_OF_CPU_CORES ?= $(shell nproc)

# Leave CPU affinity to the OS scheduler or caller-provided taskset mask.
export VERILATOR_NUMA_STRATEGY ?= none

# Verilator simulation thread count for selective-visibility frost builds,
# capped at the available CPU count so a job never runs more worker threads
# than its cores. Coverage, full-visibility and unit builds stay
# single-threaded.
FROST_VERILATOR_THREADS ?= 1
ifeq ($(FROST_VERILATOR_THREADS),1)
REQUESTED_VERILATOR_THREADS := 1
else
REQUESTED_VERILATOR_THREADS := $(shell python3 -c 'import os, sys; s = sys.argv[1]; c = sys.argv[2]; pcc = getattr(os, "process_cpu_count", None); avail = (pcc() if pcc else len(os.sched_getaffinity(0))) or 1; print(min(int(s), max(1, int(c)), avail)) if s.isdigit() and int(s) >= 1 and c.isdigit() else print("INVALID")' "$(FROST_VERILATOR_THREADS)" "$(NUMBER_OF_CPU_CORES)")
ifeq ($(REQUESTED_VERILATOR_THREADS),INVALID)
$(error FROST_VERILATOR_THREADS must be a positive integer)
endif
endif
EFFECTIVE_VERILATOR_THREADS := 1
BUILD_ARGS += -j$(NUMBER_OF_CPU_CORES)

# C++ compiler for the Verilator model: one bare executable name or absolute
# path without spaces or shell metacharacters, taken from FROST_SIM_CXX. Unset
# or empty means clang++ when it is on PATH and g++ otherwise. FROST_SIM_CXX=g++
# selects GCC. The native runner (hw/sim/native) uses FROST_NATIVE_CXX (or CXX)
# instead and does not read this variable.
override SIM_CXX := $(strip $(value FROST_SIM_CXX))
ifeq ($(SIM_CXX),)
override SIM_CXX := $(if $(shell command -v clang++ 2>/dev/null),clang++,g++)
endif
# Cleaning and listing coverage sources need no compiler, unless make also has
# another goal.
ifneq ($(filter-out clean clean-local coverage-sources,$(or $(MAKECMDGOALS),sim)),)
override SIM_CXX_VALID := $(if $(findstring ',$(SIM_CXX)),,$(shell LC_ALL=C sh -c 'case "$$1" in (""|*[!A-Za-z0-9._+/-]*|*/|*//*) exit 1 ;; (/*) ;; (*/*|-*|.*|+*) exit 1 ;; esac' _ '$(SIM_CXX)' && printf ok))
ifneq ($(SIM_CXX_VALID),ok)
$(error FROST_SIM_CXX must name one compiler executable or absolute path without spaces or shell characters, not "$(SIM_CXX)")
endif
# Ask the preprocessor which compiler this is: Clang expands __clang__ to 1.
override SIM_CXX_PROBE := $(strip $(shell out=$$(printf '__clang__\n' | '$(SIM_CXX)' -E -P -x c++ - 2>/dev/null) && printf 'OK %s\n' "$$out"))
ifeq ($(SIM_CXX_PROBE),OK 1)
override SIM_CXX_IS_CLANG := 1
else ifeq ($(SIM_CXX_PROBE),OK __clang__)
override SIM_CXX_IS_CLANG := 0
else
$(error FROST_SIM_CXX=$(SIM_CXX) did not preprocess C++; name a working compiler)
endif
# Command-line assignments override the g++ that verilated.mk selects.
BUILD_ARGS += CXX=$(SIM_CXX) LINK=$(SIM_CXX)
ifeq ($(SIM_CXX_IS_CLANG),1)
# Clang reads the precompiled header with -include-pch and a .gch suffix. It
# also warns about the GCC-only warning options in verilated.mk, and about the
# doubled parentheses around comparisons in Verilator's generated C++.
BUILD_ARGS += CFG_CXXFLAGS_PCH_I=-include-pch CFG_GCH_IF_CLANG=.gch
COMPILE_ARGS += -CFLAGS -Wno-unknown-warning-option -CFLAGS -Wno-parentheses-equality
# Verilator builds C sources, such as the SoftFloat wrapper, as C++. Clang
# calls that deprecated for a .c file unless the language is named.
ifneq ($(filter %.c,$(COMPILE_ARGS)),)
COMPILE_ARGS += -CFLAGS -xc++
endif
endif
endif

# Extra Verilator arguments: parallel verilation and optional waveforms.
# -Wno-UNOPTFLAT: Verilator calls a signal circular when some of its bits or
#   fields feed others, as in the priority trees of the load queue and the INT
#   RS second-issue selector and in some IF- and PD-stage signals. None is a
#   true combinational loop.
# -Wno-MODDUP: suppress duplicate-module warnings from nested file lists.
ifeq ($(WAVES),1)
	export EXTRA_ARGS := -j $(NUMBER_OF_CPU_CORES) --trace-fst --trace-structs -Wno-UNOPTFLAT -Wno-MODDUP
	SIM_ARGS += --trace
else
	export EXTRA_ARGS := -j $(NUMBER_OF_CPU_CORES) -Wno-UNOPTFLAT -Wno-MODDUP
endif

# Coverage (tests/README.md). FROST_COVERAGE=1 builds with line and branch
# coverage and the RTL cover points, which compile only when FROST_COVERAGE
# is defined. FROST_COVERAGE_TOGGLE=1 uses Verilator's default toggle set.
# The control value selects scalar control ports and registers and enum state
# through coverage_toggle.json and a generated declaration filter. The filter
# preserves line, branch, and user coverage.
# The simulation writes its coverage to FROST_COVERAGE_FILE, which
# test_run_cocotb.py sets for each run, or to coverage.dat in this directory.
FROST_COVERAGE ?= 0
FROST_COVERAGE_TOGGLE ?= 0
ifeq ($(FROST_COVERAGE),1)
	EXTRA_ARGS += --coverage-line --coverage-user +define+FROST_COVERAGE
ifeq ($(FROST_COVERAGE_TOGGLE),1)
	EXTRA_ARGS += --coverage-toggle
else ifeq ($(FROST_COVERAGE_TOGGLE),control)
	EXTRA_ARGS += --coverage-toggle --coverage-max-width $(shell python3 $(ROOT)/tests/coverage_toggle.py width)
	TOGGLE_CONFIG := $(SIM_BUILD)/coverage_control.vlt
	TOGGLE_SCAN := $(SIM_BUILD)/coverage_scan
	COMPILE_ARGS := $(TOGGLE_CONFIG) $(COMPILE_ARGS)
	CUSTOM_COMPILE_DEPS += $(TOGGLE_CONFIG)
else ifneq ($(FROST_COVERAGE_TOGGLE),0)
$(error FROST_COVERAGE_TOGGLE must be 0, 1, or control)
endif
ifneq ($(strip $(FROST_COVERAGE_FILE)),)
	SIM_ARGS += +verilator+coverage+file+$(FROST_COVERAGE_FILE)
endif
endif

# System-build visibility, retirement trace, and multithreading controls.
# Selective visibility exposes top-level ports and the signals listed in
# hw/sim/frost_cocotb_visibility.vlt; toggle-coverage, hang-probe, and
# FROST_FULL_VISIBILITY=1 builds expose every signal. Waveform (WAVES=1) and
# line, branch, and user coverage builds keep selective VPI visibility and
# stay single-threaded. selective_visibility_enabled() and
# effective_verilator_threads() in ci_sim_models.py make the same choices for
# the runner and the CI model plan.
FROST_FULL_VISIBILITY ?= 0
ifneq ($(filter-out 0 1,$(FROST_FULL_VISIBILITY)),)
$(error FROST_FULL_VISIBILITY must be 0 or 1)
endif
FROST_RETIRE_TRACE ?= 0
ifneq ($(filter-out 0 1,$(FROST_RETIRE_TRACE)),)
$(error FROST_RETIRE_TRACE must be 0 or 1)
endif

FROST_SELECTIVE_VISIBILITY := 0
ifeq ($(TOPLEVEL),frost)
ifeq ($(FROST_RETIRE_TRACE),0)
	COMPILE_ARGS += +define+FROST_NO_RETIRE_TRACE
endif
# FROST_COVERAGE_TOGGLE counts only in a coverage build.
ifeq ($(if $(filter 1,$(FROST_COVERAGE)),$(FROST_COVERAGE_TOGGLE),$(FROST_COVERAGE)):$(FROST_FULL_VISIBILITY):$(strip $(FROST_HANG_PROBE)),0:0:)
	FROST_VISIBILITY_CONFIG := $(ROOT)/hw/sim/frost_cocotb_visibility.vlt
	# -fico-change-detect requires Verilator 5.052 or newer (checked after Makefile.sim sets CMD).
	COMPILE_ARGS := $(FROST_VISIBILITY_CONFIG) $(COMPILE_ARGS) -fico-change-detect
	CUSTOM_COMPILE_DEPS += $(FROST_VISIBILITY_CONFIG)
	FROST_SELECTIVE_VISIBILITY := 1
ifeq ($(FROST_COVERAGE),1)
	# How Verilator splits always blocks decides where it cuts the false
	# combinational loop through the L1D's wb_free. Whole blocks put the cut
	# where full visibility has it, so both kinds of coverage build count the
	# same branches before the loop settles at time zero.
	COMPILE_ARGS += -fno-split
endif
ifeq ($(filter 1,$(WAVES) $(FROST_COVERAGE)),)
	EFFECTIVE_VERILATOR_THREADS := $(REQUESTED_VERILATOR_THREADS)
endif
ifneq ($(EFFECTIVE_VERILATOR_THREADS),1)
	COMPILE_ARGS += --threads $(EFFECTIVE_VERILATOR_THREADS) -Wno-UNOPTTHREADS
endif
endif
endif
export FROST_SELECTIVE_VISIBILITY

# Parameters of the frost toplevel only (the -G overrides below).
# Low BRAM keeps its 256 KiB hardware size (the frost.sv MEM_SIZE_BYTES default).
SIM_MEM_SIZE_BYTES ?= 262144
# The high-address region uses the generic cache sizes unless overridden
# (L1 -> URAM L2 -> DDR model). DDR_MODEL_LATENCY sets the model's access
# latency in cycles; to sweep it:
#   DDR_MODEL_LATENCY=80 ./scripts/frost.py cocotb ddr_test
ENABLE_CACHED_TIER ?= 1
DDR_MODEL_BYTES ?= 67108864
DDR_MODEL_LATENCY ?= 80
# Accelerate coherent-array reset, L1I invalidation and component-cache maintenance.
# The RTL default is 0; board builds leave it disabled.
SIM_FAST_MAINT ?= 1
# Register stages between the hart and the cluster memory (cpu_top
# MEMORY_LINK_STAGES). The default simulation uses 0; to run a test with one
# stage:
#   MEMORY_LINK_STAGES=1 ./scripts/frost.py cocotb ddr_bench
MEMORY_LINK_STAGES ?= 0
# Perform plain misaligned loads and stores to cached DDR in hardware.
# The engine needs the cached tier, so the default follows ENABLE_CACHED_TIER.
MISALIGNED_HW ?= $(if $(filter 0,$(ENABLE_CACHED_TIER)),0,1)
ifeq ($(TOPLEVEL),frost)
ifneq ($(strip $(FROST_CPU_PERIOD_PS)),)
	EXTRA_ARGS += -GASYNC_CPU_CLOCK=1
endif
	EXTRA_ARGS += -GMEM_SIZE_BYTES=$(SIM_MEM_SIZE_BYTES) -GENABLE_CACHED_TIER=$(ENABLE_CACHED_TIER) -GDDR_MODEL_BYTES=$(DDR_MODEL_BYTES) -GDDR_MODEL_LATENCY=$(DDR_MODEL_LATENCY) -GSIM_FAST_MAINT=$(SIM_FAST_MAINT) -GMEMORY_LINK_STAGES=$(MEMORY_LINK_STAGES) -GMISALIGNED_HW=$(MISALIGNED_HW)
endif

# Optional per-test Verilator args supplied by test_run_cocotb.py. They are
# appended after the defaults above because Verilator takes the last -G given
# for a parameter, so registry-specific diagnostic sizing overrides win.
# The runner resolves winning timing pins to a checked decimal profile.
ifneq ($(filter frost axi_behavioral_memory,$(TOPLEVEL)),)
DDR_RUNTIME_PATTERNS := $(foreach arg,$(FROST_DDR_TIMING_ARGS),$(firstword $(subst =, ,$(arg)))=%)
COCOTB_PLUSARGS += $(patsubst -G%,+%,$(FROST_DDR_TIMING_ARGS))
endif
FROST_VERILATOR_EXTRA_ARGS ?=
TESTS_DIR := $(dir $(lastword $(MAKEFILE_LIST)))
include $(TESTS_DIR)../hw/sim/rvy_options.mk

ifneq ($(strip $(FROST_VERILATOR_EXTRA_ARGS)),)
	EXTRA_ARGS += $(filter-out $(DDR_RUNTIME_PATTERNS),$(FROST_VERILATOR_EXTRA_ARGS))
endif

# The coherent cache modules take RVY as a parameter from the level that
# instantiates them (cpu_top passes riscv_pkg::RVY). A bench whose top module
# is one of them has no such level, so an RVY build sets the parameter here.
# The memory-boundary modules (the external tag setup) take it the same way,
# and the AXI master and the fabric then need a user bit per 16 bytes.
RVY_PARAMETER_TOPLEVELS := coherence_array coherence_home_array coherence_store_buffer \
	cpu_axi_master cpu_memory_fabric line_port_axi_bridge axi_behavioral_memory
ifneq ($(filter $(TOPLEVEL),$(RVY_PARAMETER_TOPLEVELS)),)
ifneq ($(RVY_OPTION_DEFINED),)
	EXTRA_ARGS += -GRVY=1
ifeq ($(TOPLEVEL),cpu_axi_master)
	EXTRA_ARGS += -GUSER_BITS=4 -GCTAG_IDS=32
endif
ifeq ($(TOPLEVEL),cpu_memory_fabric)
	EXTRA_ARGS += -GUSER_BITS=4
endif
endif
endif

# The ROB bench drives i_cdb_write without allocation-to-completion latency.
# Disable its staged-LVT drain-window check only for this bench.
ifeq ($(TOPLEVEL),reorder_buffer)
	EXTRA_ARGS += -GDrainWindowCheck=0
endif

# Opt in only for clean image builds. Include the choice in the producer
# and consumer command even when the image cannot supply the objects.
FROST_VERILATOR_PREBUILT_RT ?= 0
ifeq ($(FROST_VERILATOR_PREBUILT_RT),1)
BUILD_ARGS += FROST_VERILATOR_PREBUILT_RT=1
endif

CUSTOM_COMPILE_DEPS += $(ROOT)/tests/Makefile
ifneq ($(strip $(FROST_SIM_IMPORT)),)
CUSTOM_COMPILE_DEPS += $(addprefix $(FROST_SIM_IMPORT)/,manifest.json Vtop Vtop__verFiles.dat)
endif

include $(shell cocotb-config --makefiles)/Makefile.sim
include $(TESTS_DIR)cocotb_test_filter.mk

# Only the generated submake can use the image objects. On rollback, let
# the helper discard any prior copies before invoking the original rules.
ifeq ($(strip $(FROST_SIM_IMPORT)),)
ifneq ($(filter 1,$(FROST_VERILATOR_PREBUILT_RT))$(wildcard $(SIM_BUILD)/.frost-rt.mk),)
$(SIM_BUILD)/Vtop: private MAKE := /usr/local/bin/python3 -I $(ROOT)/tests/verilator_runtime.py $(MAKE)
$(SIM_BUILD)/Vtop: $(ROOT)/tests/verilator_runtime.py
ifeq ($(FROST_VERILATOR_PREBUILT_RT),1)
$(SIM_BUILD)/Vtop: $(wildcard /opt/frost-verilator-rt/v2/*)
else
.PHONY: runtime-rollback
$(SIM_BUILD)/Vtop: runtime-rollback
endif
endif
endif

# Intercept only verilation. The cocotb makefiles run the program and check
# its results through the same recipes for a local or downloaded executable.
VERILATOR_CMD := $(CMD)
ifneq ($(strip $(FROST_SIM_EXPORT)$(FROST_SIM_IMPORT)),)
$(SIM_BUILD)/Vtop.mk: private CMD := python3 $(ROOT)/tests/ci_sim_models.py verilate $(CMD) '$(BUILD_ARGS)'
endif

# Verilator 5.054 emits Verilated::mtaskId(0) in *_mtask0, colliding with the
# runtime sentinel 0 ("outside any mtask") in VerilatedThreadMsgQueue::post().
# Shift 0-based mtask IDs to 1-based before compiling local multithreaded C++
# so $stop/assertions in mtask0 queue cleanly for evalEnd() on the main thread.
MTASK_ID_FIXER := $(ROOT)/hw/sim/fix_verilator_mtask_ids.py
ifneq ($(strip $(if $(filter-out 1,$(EFFECTIVE_VERILATOR_THREADS)),yes,)$(findstring --threads,$(EXTRA_ARGS) $(COMPILE_ARGS))),)
ifeq ($(strip $(FROST_SIM_IMPORT)),)
$(SIM_BUILD)/.mtask_ids_fixed: $(SIM_BUILD)/Vtop.mk $(MTASK_ID_FIXER)
	python3 $(MTASK_ID_FIXER) $(SIM_BUILD)
	@touch $@
$(SIM_BUILD)/Vtop: $(SIM_BUILD)/.mtask_ids_fixed
endif
endif

# Makefile.verilator appends --public-flat-rw unconditionally; remove it when
# frost_cocotb_visibility.vlt supplies the system bench visibility list, and
# verify that Verilator supports -fico-change-detect (5.052 or newer).
ifeq ($(FROST_SELECTIVE_VISIBILITY),1)
ifeq ($(filter clean coverage-sources,$(MAKECMDGOALS)),)
ifeq ($(shell $(VERILATOR_CMD) -E -fico-change-detect /dev/null >/dev/null 2>&1 && echo ok),)
$(error Selective-visibility frost builds require Verilator 5.052 or newer for -fico-change-detect, but $(VERILATOR_CMD) reports $(VLT_VERSION); run through ./scripts/frost.py or set FROST_FULL_VISIBILITY=1)
endif
endif
COMPILE_ARGS := $(filter-out --public-flat-rw,$(COMPILE_ARGS))
endif

ifeq ($(FROST_COVERAGE),1)
# Verilator 5.054 and later expose branch coverage as a separate option.
	EXTRA_ARGS += $(shell $(VERILATOR_CMD) --coverage-branch --version >/dev/null 2>&1 && echo --coverage-branch)
endif

ifneq ($(TOGGLE_CONFIG),)
# The coverage pass's JSON tree supplies declaration locations, types, and
# register writes before later passes rewrite them. The filter protects
# executable coverage, including initializers that span several lines.
# Verilator tracks source files and nested file lists as dependencies.
$(TOGGLE_CONFIG): $(ROOT)/tests/coverage_toggle.py $(ROOT)/tests/coverage_toggle.json $(VERILOG_SOURCES) | $(SIM_BUILD)
	@mkdir -p $(TOGGLE_SCAN)
	$(RM) $(TOGGLE_SCAN)/Vtop_*_coverage.tree.json
	$(CMD) --lint-only --dumpi-tree-json 1 --dumpi-V3Coverage 3 --MMD --MP -Mdir $(TOGGLE_SCAN) $(TOPMODULE_ARG) $(filter-out $(TOGGLE_CONFIG),$(COMPILE_ARGS)) $(EXTRA_ARGS) $(VERILOG_SOURCES)
	python3 $(ROOT)/tests/coverage_toggle.py generate $(TOGGLE_SCAN)/Vtop_*_coverage.tree.json $(TOGGLE_SCAN)/Vtop.tree.meta.json $@ --dependencies $(TOGGLE_SCAN)/Vtop__ver.d

-include $(TOGGLE_CONFIG).d
endif

# Cocotb makes cleanup and regression sibling prerequisites. Under parallel
# make, stale XML can suppress execution. Require cleanup before the result
# target so every invocation runs the simulator.
$(COCOTB_RESULTS_FILE): _rm_results

clean:: clean-local

.PHONY: clean-local
clean-local:
	@rm -rf dump.vcd dump.fst sw.mem sw64.mem sw_ddr.mem results.xml sim_build sim_build_native

# Keep the physical tops and port connections. The DDR reset tests drive
# clock outputs directly. FROST_BOARD_CLOCKS replaces just those stubs with
# the real clock sources. Generate identical files for coverage annotation.
define board_clock_stub
	echo '`ifndef FROST_BOARD_CLOCKS' >> $@
	sed '/^);/q' $(word 2,$^) >> $@
	echo 'endmodule' >> $@
	echo '`endif' >> $@
endef

$(VCU118_CONE): $(ROOT)/boards/vcu118/vcu118_frost.sv $(ROOT)/boards/vcu118/vcu118_clock.sv $(ROOT)/boards/xilinx_frost_subsystem.sv | $(SIM_BUILD)
	sed "s/\.REGION_BYTES(32'h8000_0000)/.REGION_BYTES(256)/" $< > $@
	$(board_clock_stub)
	sed '/^);/q' $(lastword $^) >> $@
	echo 'endmodule' >> $@

# Retain both X3 clock selections, the reset logic and all three AXI ports.
# Shorten the sweep and poll interval, and scale the GTY supervisor timers
# for the clock tests. Bind the BRAM loader to the subsystem stub with a
# shorter quiet time. bram_ownership_harness covers it with the real SoC bus.
$(X3_CONE): $(ROOT)/boards/x3/x3_frost.sv $(ROOT)/boards/x3/x3_cpu_clock_gty.sv $(ROOT)/boards/x3/x3_nic_gty.sv $(ROOT)/boards/xilinx_frost_subsystem.sv | $(SIM_BUILD)
	sed -e 's/\.BEATS_PER_BURST(1)/.BEATS_PER_BURST(1), .REGION_BYTES(256)/' \
	    -e '/x3_cpu_clock_gty #(/a\`ifdef FROST_BOARD_CLOCKS\n      .MS_CYCLES(8), .START_TIMEOUT_MS(3), .PULSE_CYCLES(5),\n`endif' \
	    -e 's/x3_ecc_reader ecc_reader/x3_ecc_reader #(.POLL_CYCLES(16)) ecc_reader/' $< > $@
	$(board_clock_stub)
	echo '`ifndef FROST_X3_NIC_GTY' >> $@
	sed -n '/^module x3_nic_gty /,/^);/p' $(word 3,$^) >> $@
	echo 'endmodule' >> $@
	echo '`endif' >> $@
	sed '/^);/q' $(lastword $^) >> $@
	echo 'endmodule' >> $@
	echo 'bind xilinx_frost_subsystem xilinx_bram_loader #(.DRAIN_CYCLES(16)) programming (.i_clk, .i_clk_div4, .i_rst_n, .i_core_rst(o_ecc_consumer_rst),' >> $@
	echo '`ifdef FROST_RVY' >> $@
	echo '.i_ddr_load_busy, .o_ddr_load_enable,' >> $@
	echo '.i_ddr_write_waiting(o_ddr_axi_arvalid || o_ddr_axi_awvalid || o_ddr_axi_wvalid));' >> $@
	echo '`else' >> $@
	echo '.i_ddr_write_waiting(o_ddr_axi_awvalid || o_ddr_axi_wvalid));' >> $@
	echo '`endif' >> $@

# Exercise EarlyJalrRecovery=0 with EarlyJalRecovery=1 on unmodified RTL sources.
$(EARLY_JALR_OFF_PKG): $(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv | $(SIM_BUILD)
	sed "s/localparam bit EarlyJalrRecovery = 1'b1;/localparam bit EarlyJalrRecovery = 1'b0;/" $< > $@
	grep -q "localparam bit EarlyJalrRecovery = 1'b0;" $@
	grep -q "localparam bit EarlyJalRecovery = 1'b1;" $@
$(EARLY_JALR_OFF_CPU_F): $(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.f | $(SIM_BUILD)
	sed "s|\$$(ROOT)/hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv|$(EARLY_JALR_OFF_PKG)|" $< > $@
	grep -q "$(EARLY_JALR_OFF_PKG)" $@
$(EARLY_JALR_OFF_TOP_F): $(ROOT)/hw/rtl/cpu_top/cpu_top.f | $(SIM_BUILD)
	sed "s|\$$(ROOT)/hw/rtl/cpu_and_mem/cpu/cpu_ooo/cpu_ooo.f|$(EARLY_JALR_OFF_CPU_F)|" $< > $@
	grep -q "$(EARLY_JALR_OFF_CPU_F)" $@
ifeq ($(EARLY_JALR_OFF),1)
ifneq ($(TOGGLE_CONFIG),)
$(TOGGLE_CONFIG): $(EARLY_JALR_OFF_PKG) $(EARLY_JALR_OFF_CPU_F) $(EARLY_JALR_OFF_TOP_F)
endif
endif

.PHONY: coverage-sources
coverage-sources: $(GENERATED_COVERAGE_SOURCES)
