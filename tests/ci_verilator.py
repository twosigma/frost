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

"""Select Cocotb jobs for the CI workflow."""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ci_formal import parallel_plan_seconds
from real_program_limits import REAL_PROGRAM_PARALLEL_FACTOR
from vector_string_shards import STRING_CI_GROUPS, STRING_CI_NAMES, STRING_WORKERS

if TYPE_CHECKING:
    from ci_config import ConfigProfile

REAL_PROGRAM_BUDGET_FILE = (
    Path(__file__).with_name("fixtures") / "ci_real_program_budgets.json"
)
UNIT_BUDGET_FILE = Path(__file__).with_name("fixtures") / "ci_unit_budgets.json"
TOGGLE_BUDGET_FILE = Path(__file__).with_name("fixtures") / "ci_toggle_budgets.json"
# Keep the original artifact order independent of hosted scheduling estimates.
ARTIFACT_ORDER_FILE = Path(__file__).with_name("fixtures") / "ci_cocotb_artifacts.json"
HOSTED_SECONDS_FILE = (
    Path(__file__).with_name("fixtures") / "ci_hosted_job_seconds.json"
)
# Unit shards compile distinct Verilator models on -j1 vs -j4 (measured 1.95x
# average, 2.08x max across 4 workers on coherence_full_line* benches).
# Cases already measured at 3 concurrent workers under Clang (already -j1 for
# non-heavy builds and -j4 under heavy-build.lock for heavy builds) scale to
# 4 workers on 4-vCPU runners with UNIT_PARALLEL_3_TO_4_FACTOR = 1.15.
UNIT_PARALLEL_FACTOR = Decimal("2.08")
UNIT_PARALLEL_3_TO_4_FACTOR = Decimal("1.15")
# Run unit shards with up to 4 workers under an 11.5 GB concurrent memory
# budget on 16 GB hosted runners: Clang compile peaks (<= 6.06 GB RSS,
# container peaks <= 6.21 GiB across Unit Tests A-I in run 51719284497) leave
# ample headroom for host OS, Docker and the runner agent while saturating all
# four runner vCPUs.
UNIT_WORKERS = 4
UNIT_MEMORY_BUDGET_BYTES = 11_500_000_000
TOGGLE_JOB_CEILING_MINUTES = 360
IMAGE_LOAD_RESERVE_MINUTES = 18

# Each CLI shard runs its cases serially. Keep the original eight rows first
# and schedule new rows by decreasing estimated wall time.
EXTENDED_COCOTB_SHARDS = {
    "stale-misses8": (60, ("coherence_stale_line_misses8",)),
    "stale-stages": (60, ("coherence_stale_line_stages",)),
    "stale-prefetch": (60, ("coherence_stale_line_prefetch",)),
    "full-line-on": (60, ("coherence_full_line_perf_on",)),
    "full-line-off": (60, ("coherence_full_line_perf_off",)),
    "fence": (60, ("fence_speed_slow", "fence_speed_fast")),
    "l2-slots": (60, ("l2_slots_8x2", "l2_slots_16x4")),
    "alias-core-reset": (60, ("memory_late_alias_core_reset",)),
    "vcu118-boot": (360, ("vcu118_boot_chain",)),
    "vcu118-boot-checks": (360, ("vcu118_boot_checks",)),
    "vec-bringup-short-v128": (165, ("vec_smoke_v128", "vec_zvbb_v128")),
    "x3-vm-ddr": (120, ("rv64ssvnapot_ddr", "vm_retry_test")),
    "vec-store-retry-cluster": (
        90,
        ("coherence_cluster_vector_retry", "coherence_cluster_vector_retry_link1"),
    ),
    "cpu-pmap": (75, ("cpu_top_pmap_32", "cpu_top_pmap_55", "cpu_top_pmap_56")),
    "soc-clock-and-timer": (
        60,
        (
            "soc_async_reset",
            "soc_axil_async_1300",
            "soc_axil_async_3000",
            "hello_world_period",
        ),
    ),
    "cpu-directed": (
        45,
        ("compressed", "directed_atomics", "tomasulo_wrapper_sc_checker"),
    ),
}


# Hosted job 144869385410 spent 1,435 s in the trap pair and 732 s in
# mispen_probe. Give the trap pair only the three shortest fuzz seeds.
# Keep four workers and a full startup sweep in each covered BRAM job.
FETCH_BRAM = {
    "Fetch and branch prediction, trap pair": (
        "bpred_trap_pair_test",
        "fefuzz_7",
        "fefuzz_11",
        "fefuzz_19",
    ),
    "Fetch and branch prediction, probes": (
        "mispen_probe",
        "bpred_probe",
        "btb_mode_alias_test",
        "fast_btb_contract_test",
        "odd_halfword_pred_test",
    ),
    "Fetch and branch prediction, fuzz": (
        "fefuzz_1",
        "fefuzz_4",
        "fefuzz_13",
        "fefuzz_22",
        "fefuzz_23",
        "pd_itt_slot2",
    ),
}


# Keep the ordinary aperture rows in coverage-artifact index order. The manual
# sweep appends disjoint rows with no coverage collection.
PA_BOUNDARY_PROGRAMS: tuple[tuple[str, str, list[int]], ...] = (
    ("Bare access", "pa_width_test pma_fault_test", [1]),
    ("Translation and fetch", "pa_vm_fetch_test vm_test itlb_test", []),
    ("DMA", "pa_dma_test dma_torture", [128]),
    ("NIC", "pa_nic_mmio_test pa_nic_packet_test nic_loopback", [128]),
)
PA_BOUNDARY_UNITS: tuple[tuple[int, str, list[int]], ...] = (
    (
        1,
        "line_port_axi_bridge_1g data_mem_request_router_1g dmmu_1g immu_1g "
        "tomasulo_wrapper_1g frost_cache frost_cache_dma dma_test_engine_wide_1g",
        [1],
    ),
    (
        64,
        "line_port_axi_bridge_wide frost_cache_wide_addr dma_test_engine_wide_64g "
        "dma_test_engine_wide",
        [],
    ),
    (128, "line_port_axi_bridge_128g dma_test_engine_wide_128g", []),
)
# Append new pairs after all earlier capacities to preserve indices and seeds.
# All three program shards at a capacity use the same sparse DDR model.
PA_SWEEP_GROUPS = (
    (
        ("Bare access and DMA", 45, ("pa_width_test", "pa_dma_test")),
        ("Translated fetch and NIC", 45, ("pa_vm_fetch_test", "pa_nic_mmio_test")),
    ),
    (
        (
            "Fault, translation and packet",
            90,
            ("pma_fault_test", "vm_test", "pa_nic_packet_test"),
        ),
        ("Unit boundaries", 30, ("dma_test_engine_wide",)),
    ),
)


def aperture_matrix(*, sweep: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Select exact registry names for each physical address aperture job."""
    boundary_programs = [
        {
            "capacity_gib": capacity,
            "shard": {"name": name, "coverage": coverage},
            "tests": [
                f"{program}_{capacity}g"
                for program in programs.split()
                # These default-aperture programs already run in test-verilator.
                if capacity != 1
                or program not in ("pma_fault_test", "vm_test", "nic_loopback")
            ],
        }
        for capacity in (1, 64, 128)
        for name, programs, coverage in PA_BOUNDARY_PROGRAMS
    ]
    boundary_units = [
        {
            "capacity_gib": capacity,
            "shard": {"name": "Unit boundaries", "coverage": coverage},
            "tests": tests.split(),
        }
        for capacity, tests, coverage in PA_BOUNDARY_UNITS
    ]
    sweep_rows = (
        [
            {
                "capacity_gib": capacity,
                "shard": {
                    "name": name,
                    "coverage": [],
                    "timeout_minutes": minutes,
                    "workers": 1,
                },
                "tests": [f"{key}_{capacity}g" for key in keys]
                + (
                    ["dma_test_engine_wide_min_2g"]
                    if capacity == 2 and name == "Unit boundaries"
                    else []
                ),
            }
            for group in PA_SWEEP_GROUPS
            for capacity in (2, 4, 8, 16, 32)
            for name, minutes, keys in group
        ]
        if sweep
        else []
    )
    return {"include": boundary_programs + boundary_units + sweep_rows}


# Shards on the two memory axes use the shared RTL defaults. The include
# entries select a single axis for fixed-layout programs and unit benches.
VERILATOR_MATRIX: dict[str, Any] = {
    "mem_config": ["bram", "ddr"],
    "shard": [
        {
            "name": "Real Programs (AMO and timer torture)",
            "workers": 2,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[amo_irq_torture_sim] or [tick_torture_sim]",
        },
        {
            "name": "Real Programs (Cache stress)",
            "workers": 4,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[drain_trapframe_test] or [restore_window_stress] or "
                "[mret_drain_deadlock] or [linux_clksrc_faithful] or [trap_s2l_fwd] or "
                "[pde_return_hazard] or [nic_dma_stress]"
            ),
        },
        {
            "name": "Real Programs (RVA23 privilege properties)",
            "workers": 4,
            "coverage": [],
            # Preserve the samples per build across base-vtype and native vector profiles.
            "startup_seeds": {"bram": 62, "ddr": 62},
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[rva23_priv_test] or [rva23_vm_test] or [rva23_u_exec] or [rva23_u_state] or [rva23_u_mem] or [rva23_u_edge] or [walk_epoch_cross] or [parcel_publish_16_32] or [rva23_dma_progress] or [operand_retirement]",
        },
        {
            "name": "Real Programs (Privilege and MMU)",
            "workers": 4,
            "coverage": ["ddr"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[csr_test] or [umode_test] or [pma_fault_test] or [vm_test] or "
                "[itlb_test] or [satp_drain_test] or [ad_fault_test] or [smode_test] "
                "or [csr_rmw_test] or [ptw_bus_fault_test] or [ptw_recovery_test] or "
                "[ptw_fetch_bus_error_test] or [ptw_misaligned_bus_error_test] or "
                "[sum_toggle_test] or [asid_test] or [svinval_test] or [svpbmt_test] "
                "or [svpbmt_test_assert] or [svpbmt_test_2g] or [svpbmt_bus_error]"
            ),
        },
        {
            "name": "Real Programs (Interrupts)",
            "workers": 4,
            "coverage": ["ddr"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter_extra": {"ddr": "[irq_take_hold_test]"},
            "pytest_filter": (
                "[imsic_csr_test] or [imsic_msi_test] or [imsic_collision_test] or "
                "[timer_replay_test] or [imsic_aplic_coexist_test] or [aplic_test] or "
                "[sstc_test] or [sscofpmf_test] or [ssstateen_test] or [ns16550_irq_console_test] or "
                "[wfi_mepc_test] or [wfi_drain_mepc_test] or [mret_timer_resume_test] "
                "or [mtimer_stress] or [wfi_lost_tick] or [irq_mie_window] or "
                "[ns16550_test] or [clint_test] or [device_shield_test] or "
                "[linux_irq_ddr_test] or [linux_irq_active_ddr_test] or "
                "[linux_irq_stack_slot_test] or [linux_irq_find_next_slot_test]"
            ),
        },
        {
            "name": "Real Programs (CPU and fetch)",
            "workers": 4,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[branch_pred_test] or [c_ext_test] or [cf_ext_test] or [call_stress] "
                "or [fpu_test] or [isa_test] or [rv64_smoke] or [rv64_amo_test] "
                "or [spanning_test] or [ras_test] or [ras_stress_test] "
                "or [tomasulo_test] or [tomasulo_perf] or [jal_target_seam] or "
                "[fetch_lead_repro] or [fetch_stall_repro] or [window_skip_repro] or "
                "[l1i_set_test]"
            ),
        },
        {
            # The prediction-forcing overlay needs a separate Verilator build.
            # Give it a startup sweep of its own to preserve the shared builds' samples.
            "name": "Real Programs (FP load squash)",
            "workers": 1,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[fpu_assembly_test]",
        },
        {
            "name": "Real Programs (32 and 64 KiB L1I)",
            # Retain 33 samples per build with the extra hardware sweep.
            "startup_seeds": {"bram": 33, "ddr": 33},
            "workers": 4,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[smc_fencei_test_l1i32] or [ifread_test_l1i32] or "
                "[l1i_set_test_l1i32] or [l1i_set_test_l1i32_hw_sweep] or "
                "[smc_fencei_test_l1i64] or [ifread_test_l1i64] or [l1i_set_test_l1i64_hw_sweep]"
            ),
        },
        {
            "name": "Real Programs (Memory and cache benchmarks)",
            "workers": 4,
            "coverage": [],
            # Keep 69 samples per build across default DDR and pinned latency-150 DDR.
            "startup_seeds": {"bram": 69, "ddr": 69},
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[lq_stale_slot_probe] or [cbo_zero_pages] or "
                "[full_line_test] or [node_reuse_test]"
            ),
        },
        {
            "name": "Real Programs (C library and RTOS)",
            "submodules": "sw/FreeRTOS-Kernel",
            "workers": 4,
            "coverage": ["ddr"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[sprintf_test] or [strings_test] or [memory_test] or [freertos_demo] "
                "or [packet_parser]"
            ),
        },
        {
            "name": "Real Programs (DMA, NIC and coherence)",
            "workers": 4,
            "coverage": ["ddr"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[nic_loopback] or [nic_echo] or [dma_torture] or "
                "[cached_store_burst_test] or [dma_torture_equal_lines] or "
                "[ptw_coherence_test] or [ptw_coherence_test_equal_lines] or "
                "[ifread_test] or [ifread_test_equal_lines] or [smc_fencei_test] or "
                "[smc_fencei_test_equal_lines] or [ddr_test_equal_lines] or "
                "[ddr_exec_test_equal_lines] or [ddr_atomic_test_equal_lines] or "
                "[async_hello_world] or [async_nic_loopback] or [async_dma_torture]"
            ),
        },
        {
            "name": "Real Programs (Debug and UART)",
            "workers": 4,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter_extra": {"bram": "[irq_take_hold_test]"},
            "pytest_filter": (
                "[debug_test] or [debug_fence_test] or "
                "[debug_fatal_stop] or "
                "[debug_fatal_stop_with_engine] or "
                "[bram_reload] or [instret_test] or [hello_world] or [uart_burst] or "
                "[uart_echo] or [print_clock_speed] or [sysreset_test]"
            ),
        },
        {
            "name": "Real Programs (Debug and UART, OpenOCD and GDB)",
            # Run alone so OpenOCD and GDB keep the runner's cores to
            # themselves and preserve main's margin on the 1800 s GDB limit.
            "workers": 1,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[debug_openocd_test]",
        },
        {
            # Both benches reuse one model with forced handshakes. Give it
            # its own startup sweep so it takes no samples from other models.
            "name": "Real Programs (Debug program buffer)",
            "workers": 2,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[debug_progbuf] or [debug_progbuf_btb_test]",
        },
        {
            "name": "Real Programs (Zicboz)",
            "workers": 3,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[cbo_zero_test] or [cbo_zero_test_assert] or "
                "[cbo_zero_test_equal_lines]"
            ),
        },
        {
            "name": "Real Programs (Zicboz eviction)",
            "workers": 2,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[cbo_zero_pages_thrash] or [cbo_zero_pages_thrash_sync]",
        },
        {
            "name": "Real Programs (Store-stream benchmark)",
            "workers": 1,
            "allow_verilator_threads": True,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[store_fill_bench]",
        },
        # One register stage between the hart and the cluster memory
        # (MEMORY_LINK_STAGES=1).
        {
            "name": "Real Programs (Memory link stage, other programs)",
            "submodules": "sw/apps/coremark/coremark",
            "workers": 4,
            "coverage": ["ddr"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[coremark_link1] or [csr_test_link1] or [dma_torture_link1] or "
                "[ptw_coherence_test_link1] or [cached_store_burst_test_link1] or "
                "[cbo_zero_test_link1] or [cbo_zero_pages_link1]"
            ),
        },
        {
            "name": "Real Programs (Memory link stage, full-line stores)",
            "workers": 1,
            "allow_verilator_threads": True,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[full_line_test_link1]",
        },
        # The PAUSE and RAS benchmarks share profiling builds.
        {
            "name": "Real Programs (Runtime benchmarks)",
            "workers": 3,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[pause_test] or [ras_slot_bench] or [ras_repair_bench]",
        },
        # Vector memory programs, CSR ordering, crypto interrupts, profile checks
        # and paired comparisons have dedicated shards. Other vec_ names share a shard.
        {
            "name": "Real Programs (Vector programs, memory and strides)",
            "workers": 4,
            "coverage": ["bram"],
            # Preserve the samples per build across ordinary and tile-only memory configurations.
            "startup_seeds": {"bram": 18, "ddr": 31},
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[vec_state_test] or [vec_order_test_v256] or [vec_mem_test_v256] or "
                "[vec_index_test_v256] or [vec_ff_test_v256] or [vec_ptw_bus_error_test_v256] or "
                "[vec_segment_test_v256] or [vec_stride_test_v256] or "
                "[vec_vstart_irq_test_v256] or [vec_debug_partial] or "
                "[vec_tile_lsu_test_ or [vec_mem_reserved_forms_test_zvvm_tile_v256]"
            ),
        },
        {
            "name": "Real Programs (Vector programs, CSR ordering)",
            "workers": 1,
            "allow_verilator_threads": True,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[vec_csr_order_test_v256]",
        },
        {
            "name": "Real Programs (Vector programs, BF16)",
            "workers": 1,
            "coverage": ["bram"],
            "startup_seeds": {"bram": 7, "ddr": 13},
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[vec_bf16_test_absent_v256]",
        },
        {
            "name": "Real Programs (Vector programs)",
            "workers": 4,
            "coverage": ["bram"],
            # Keep seven samples per build including the dot-disabled model.
            "startup_seeds": {"bram": 7},
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[vec_ and not ([vec_state_test] or [vec_order_test_v256] or "
                "[vec_mem_test_v256] or [vec_index_test_v256] or [vec_ff_test_v256] "
                "or [vec_ptw_bus_error_test_v256] "
                "or [vec_segment_test_v256] or [vec_stride_test_v256] or "
                "[vec_vstart_irq_test_v256] or [vec_debug_partial] or "
                "[vec_csr_order_test_v256] or [vec_bf16_test_absent_v256] or [vec_tile_lsu_test_ or "
                "[vec_mem_reserved_forms_test_zvvm_tile_v256] or "
                "[vec_crypto_irq_test_v128_sha512] or [vec_crypto_irq_test_v128_aes_sha256] or "
                "[vec_crypto_irq_test_v256_sha512] or [vec_crypto_irq_test_v256_aes_sha256] or "
                "[vec_arch_test_ or [vec_perf_bench_ or [vec_util_matrix] or [vec_string_)"
            ),
        },
        {
            "name": "Real Programs (Vector crypto interrupts)",
            "workers": 4,
            "timeout_minutes": 300,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[vec_crypto_irq_test_v128_sha512] or [vec_crypto_irq_test_v128_aes_sha256] or "
                "[vec_crypto_irq_test_v256_sha512] or [vec_crypto_irq_test_v256_aes_sha256]"
            ),
        },
        {
            "name": "Real Programs (NIC stress)",
            "workers": 3,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": "[nic_bench] or [nic_sg_loopback] or [nic_rate]",
        },
        {
            "name": "Real Programs (Memory stress)",
            "workers": 4,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[l2_capacity_chase_capacity] or [l2_capacity_chase_smoke] or "
                "[misaligned_test] or [sstvala_fault_test] or [ddr_reset_distribution] "
                "or [ddr_reset_distribution_async] or [ddr_hpm_refill_test]"
            ),
        },
        {
            "name": "Real Programs (Cache management and memory errors)",
            "workers": 4,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[probe_zero_twin] or "
                "[cbo_mgmt_test] or [cbo_mgmt_test_assert] or [nic_cmo_loopback] or "
                "[memerr_test] or [memerr_test_seeded] or [memerr_readback] or "
                "[l2_prefetch_bus_error_test] or "
                "[ecc_scrub_test] or [fatal_stop_irq] or [fatal_stop_irq_with_engine]"
            ),
        },
        {
            "name": "Real Programs (Self-modifying code and fence.i)",
            "workers": 4,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[smc_stale_test] or [smc_torture] or [smc_predict_test] or "
                "[fencei_bench]"
            ),
        },
        {
            "name": "Real Programs (ISA, NAPOT and pointer masking)",
            "workers": 4,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "[fs_off_test] or [zicbop_test] or [zawrs_test] or [zihpm_test] or "
                "[svnapot_test] or [svnapot_test_assert] or [sstvala_test] or "
                "[svpbmt_cmo_test] or [pm_test] or [pm_test_assert]"
            ),
        },
        # The complement runs unlisted non-CoreMark-PRO programs.
        # OpenSBI and registry budgets above 10 million cycles need named
        # shards. Give each OpenSBI boot its own BRAM-only include entry.
        # Keep the exclusions in sync with every named shard.
        {
            "name": "Real Programs (Runtime and other)",
            "workers": 4,
            "coverage": ["bram"],
            "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
            "pytest_filter": (
                "not ([rva23_priv_test] or [rva23_vm_test] or [rva23_u_exec] or [rva23_u_state] or [rva23_u_mem] or [rva23_u_edge] or [walk_epoch_cross] or [parcel_publish_16_32] or [rva23_dma_progress] or [operand_retirement] or "
                "[coremark] or [coremark_profile] or [coremark_ddr_stack] or "
                "[coremark_sv39] or [amo_irq_torture_sim] or "
                "[tick_torture_sim] or [drain_trapframe_test] or "
                "[restore_window_stress] or [mret_drain_deadlock] or "
                "[linux_clksrc_faithful] or [trap_s2l_fwd] or [pde_return_hazard] or "
                "[nic_dma_stress] or [csr_test] or [umode_test] or [pma_fault_test] or "
                "[vm_test] or [itlb_test] or [satp_drain_test] or [ad_fault_test] or "
                "[smode_test] or [csr_rmw_test] or [ptw_bus_fault_test] or "
                "[ptw_fetch_bus_error_test] or [ptw_misaligned_bus_error_test] or "
                "[ptw_recovery_test] or [sum_toggle_test] or [asid_test] or "
                "[svinval_test] or [svpbmt_test] or [svpbmt_test_assert] or "
                "[svpbmt_test_2g] or [svpbmt_bus_error] or [imsic_csr_test] or "
                "[imsic_msi_test] or [imsic_collision_test] or [timer_replay_test] or "
                "[imsic_aplic_coexist_test] or [aplic_test] or [sstc_test] or "
                "[sscofpmf_test] or [ssstateen_test] or [ns16550_irq_console_test] or [wfi_mepc_test] or "
                "[wfi_drain_mepc_test] or [mret_timer_resume_test] or [mtimer_stress] "
                "or [wfi_lost_tick] or [irq_mie_window] or [irq_take_hold_test] or "
                "[ns16550_test] or [clint_test] or [device_shield_test] or "
                "[linux_irq_ddr_test] or "
                "[linux_irq_active_ddr_test] or [linux_irq_stack_slot_test] or "
                "[linux_irq_find_next_slot_test] or [branch_pred_test] or [c_ext_test] "
                "or [cf_ext_test] or [call_stress] or [fpu_test] or "
                "[fpu_assembly_test] or [isa_test] or [rv64_smoke] or [rv64_amo_test] "
                "or [spanning_test] or [ras_test] or [ras_stress_test] or "
                "[tomasulo_test] or [tomasulo_perf] or [jal_target_seam] or "
                "[fetch_lead_repro] or [fetch_stall_repro] or [window_skip_repro] or "
                "[lq_stale_slot_probe] or [sprintf_test] or [strings_test] or "
                "[memory_test] or [freertos_demo] or [packet_parser] or [nic_loopback] "
                "or [nic_echo] or [dma_torture] or [cached_store_burst_test] or "
                "[dma_torture_equal_lines] or [ptw_coherence_test] or "
                "[ptw_coherence_test_equal_lines] or [ifread_test] or "
                "[ifread_test_equal_lines] or [smc_fencei_test] or "
                "[smc_fencei_test_equal_lines] or [ddr_test_equal_lines] or "
                "[ddr_exec_test_equal_lines] or [ddr_atomic_test_equal_lines] or "
                "[debug_test] or [debug_fence_test] or [debug_openocd_test] or "
                "[debug_progbuf] or [debug_progbuf_btb_test] or "
                "[debug_fatal_stop] or "
                "[debug_fatal_stop_with_engine] or "
                "[bram_reload] or [instret_test] or [hello_world] or [uart_burst] or "
                "[uart_echo] or [print_clock_speed] or [sysreset_test] or [ddr_test] or [ddr_walk] "
                "or [ddr_exec_test] or [ddr_smc_test] or [ddr_heap_test] or "
                "[ddr_mlp_test] or [ddr_atomic_test] or [ddr_bench] or "
                "[hello_world_fetch_fuzz] or [branch_pred_test_fetch_fuzz] or "
                "[c_ext_test_fetch_fuzz] or [call_stress_fetch_fuzz] or "
                "[itlb_test_fetch_fuzz] or [opensbi_smoke] or "
                "[opensbi_smoke_no_misaligned_hw] or [opensbi_reset_cold] or "
                "[opensbi_reset_warm] or [isa_test_sram_macros] or "
                "[ddr_test_sram_macros] or [ddr_exec_test_sram_macros] or "
                "[nic_loopback_sram_macros] or [cache_counters_openocd] or "
                "[hw_debug_check_openocd] or "
                "[async_hello_world] or [async_nic_loopback] or [async_dma_torture] or "
                "[cbo_zero_test] or [cbo_zero_test_assert] or "
                "[cbo_zero_test_equal_lines] or [cbo_zero_pages] or "
                "[cbo_zero_pages_thrash] or [cbo_zero_pages_thrash_sync] or "
                "[cbo_zero_pages_board] or [cbo_zero_pages_board_ddr] or "
                "[cbo_zero_bench] or [full_line_test] or [store_fill_bench] or "
                "[node_reuse_test] or "
                "[fencei_jit_bench] or [ddr_bench_link1] or [ddr_atomic_test_link1] or "
                "[ddr_mlp_test_link1] or [coremark_link1] or [csr_test_link1] or "
                "[dma_torture_link1] or [ptw_coherence_test_link1] or "
                "[cached_store_burst_test_link1] or [cbo_zero_test_link1] or "
                "[cbo_zero_pages_link1] or [full_line_test_link1] or [l1i_set_test] or "
                "[smc_fencei_test_l1i32] or [ifread_test_l1i32] or "
                "[l1i_set_test_l1i32] or [l1i_set_test_l1i32_hw_sweep] or "
                "[smc_fencei_test_l1i64] or [ifread_test_l1i64] or [l1i_set_test_l1i64_hw_sweep] or [nic_bench] "
                "or [nic_sg_loopback] or [nic_rate] or [l2_capacity_chase_capacity] or "
                "[l2_capacity_chase_smoke] or [cbo_mgmt_test] or "
                "[probe_zero_twin] or "
                "[cbo_mgmt_test_assert] or [nic_cmo_loopback] or [misaligned_test] or "
                "[memerr_test] or [memerr_test_seeded] or [memerr_readback] or "
                "[l2_prefetch_bus_error_test] or "
                "[ecc_scrub_test] or [fatal_stop_irq] or [fatal_stop_irq_with_engine] "
                "or [sstvala_fault_test] or [ddr_reset_distribution] "
                "or [ddr_reset_distribution_async] or [ddr_hpm_refill_test] or "
                "[pause_test] or [ras_slot_bench] or [ras_repair_bench] or "
                "[smc_stale_test] or [smc_torture] or [smc_predict_test] or "
                "[fencei_bench] or [fefuzz_1] or [fefuzz_4] or [fefuzz_7] or "
                "[fefuzz_11] or [fefuzz_13] or [fefuzz_19] or [fefuzz_22] or "
                "[fefuzz_23] or [pd_itt_slot2] or [bpred_trap_pair_test] or "
                "[bpred_probe] or [mispen_probe] or [btb_mode_alias_test] or "
                "[fast_btb_contract_test] or [odd_halfword_pred_test] or "
                "[fs_off_test] or [zicbop_test] or [zawrs_test] or [zihpm_test] or "
                "[svnapot_test] or [svnapot_test_assert] or [sstvala_test] or "
                "[svpbmt_cmo_test] or [pm_test] or [pm_test_assert] or [vec_)"
            ),
        },
        {
            "name": "Real Programs (CoreMark-PRO / long)",
            "submodules": "sw/apps/coremark_pro/coremark-pro",
            "workers": 3,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and coremark_pro",
            "pytest_filter": (
                "[coremark_pro_core] or [coremark_pro_loops] or [coremark_pro_nnet]"
            ),
        },
        {
            "name": "Real Programs (CoreMark-PRO / cjpeg, linear_alg, parser, radix2, sha, zip)",
            "submodules": "sw/apps/coremark_pro/coremark-pro",
            "workers": 4,
            "coverage": [],
            "pytest_mark": "cocotb and cocotb_real_program and coremark_pro",
            "pytest_filter": (
                "[coremark_pro_cjpeg] or [coremark_pro_linear_alg] or "
                "[coremark_pro_parser] or [coremark_pro_radix2] or [coremark_pro_sha] "
                "or [coremark_pro_zip]"
            ),
        },
    ],
    "include": [
        *(
            {
                "mem_config": tier,
                "shard": {
                    "name": "Real Programs (CoreMark)",
                    "submodules": "sw/apps/coremark/coremark",
                    "workers": 4 if tier == "bram" else 2,
                    "coverage": [],
                    "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                    "pytest_filter": "[coremark] or [coremark_profile]" + extra,
                    # Only the BRAM run of coremark records a calibration trace.
                    "calibration_test": "coremark",
                },
            }
            for tier, extra in (
                ("bram", " or [coremark_ddr_stack] or [coremark_sv39]"),
                ("ddr", ""),
            )
        ),
        *(
            {
                "mem_config": tier,
                "shard": {
                    "name": f"Real Programs ({name})",
                    "workers": 4,
                    "coverage": ["bram"] if tier == "bram" else [],
                    "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                    "pytest_filter": " or ".join(f"[{case}]" for case in cases),
                },
            }
            for tier, name, cases in (
                *(("bram", name, cases) for name, cases in FETCH_BRAM.items()),
                ("ddr", "Fetch and branch prediction", sum(FETCH_BRAM.values(), ())),
            )
        ),
        *[
            {
                "mem_config": "bram",
                "shard": {
                    "name": f"Real Programs ({name})",
                    "workers": STRING_WORKERS,
                    "timeout_minutes": 300,
                    "coverage": [],
                    "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                    "pytest_filter": " or ".join(
                        f"[vec_string_{part.name}_v" for part in group
                    ),
                },
            }
            for name, group in zip(STRING_CI_NAMES, STRING_CI_GROUPS, strict=True)
        ],
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Vector programs, scalar comparisons)",
                "workers": 1,
                "allow_verilator_threads": True,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[vec_perf_bench_v",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Vector programs, utilization)",
                "workers": 1,
                "allow_verilator_threads": True,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[vec_util_matrix]",
            },
        },
        *(
            {
                "mem_config": "bram",
                "shard": {
                    "name": f"Real Programs (Vector programs, FP software shapes VLEN{width})",
                    "workers": 1,
                    "allow_verilator_threads": True,
                    "coverage": [],
                    "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                    "pytest_filter": f"[vec_perf_bench_shapes_v{width}]",
                },
            }
            for width in (128, 256, 512)
        ),
        # The ddr_* programs already target DDR and are not run in the ddr
        # tier, so this shard has only a BRAM entry.
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Memory link stage, DDR programs)",
                "workers": 3,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": (
                    "[ddr_bench_link1] or [ddr_atomic_test_link1] or "
                    "[ddr_mlp_test_link1]"
                ),
            },
        },
        # These configurations select their own program layout and DDR
        # geometry. Long runs have their own shards.
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Vector profile checks)",
                "workers": 2,
                "timeout_minutes": 300,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[vec_arch_test_v128] or [vec_arch_test_v256]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Zicboz large cache)",
                "workers": 2,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[cbo_zero_pages_board] or [cbo_zero_pages_board_ddr]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Zicboz clearing benchmark)",
                "workers": 1,
                "allow_verilator_threads": True,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[cbo_zero_bench]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Fence.i JIT benchmark)",
                "workers": 1,
                "allow_verilator_threads": True,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[fencei_jit_bench]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (DDR probes and fetch fuzz)",
                "workers": 4,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": (
                    "[ddr_test] or [ddr_exec_test] or [ddr_smc_test] or "
                    "[ddr_heap_test] or [ddr_mlp_test] or [ddr_atomic_test] or "
                    "[ddr_bench] or [hello_world_fetch_fuzz] or "
                    "[branch_pred_test_fetch_fuzz] or [c_ext_test_fetch_fuzz] or "
                    "[call_stress_fetch_fuzz] or [itlb_test_fetch_fuzz]"
                ),
            },
        },
        # The small, reordering DDR model needs a distinct build. Keep its
        # startup samples separate from the four DDR probe builds.
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (DDR walk)",
                "workers": 1,
                "allow_verilator_threads": True,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[ddr_walk]",
            },
        },
        # The SoC uses the ASIC flow's SRAM macros (asic/README.md).
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (SRAM macros)",
                "workers": 4,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": (
                    "[isa_test_sram_macros] or [ddr_test_sram_macros] or "
                    "[ddr_exec_test_sram_macros] or [nic_loopback_sram_macros]"
                ),
            },
        },
        # Each OpenSBI boot has a fixed image layout and its own shard.
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (OpenSBI smoke)",
                "submodules": "linux/opensbi",
                "workers": 1,
                "timeout_minutes": 300,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[opensbi_smoke]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (OpenSBI smoke, no misaligned hardware)",
                "submodules": "linux/opensbi",
                "workers": 1,
                "timeout_minutes": 300,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[opensbi_smoke_no_misaligned_hw]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (OpenSBI cold reset)",
                "submodules": "linux/opensbi",
                "workers": 1,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[opensbi_reset_cold]",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (OpenSBI warm reset)",
                "submodules": "linux/opensbi",
                "workers": 1,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[opensbi_reset_warm]",
            },
        },
        # The OpenOCD checks of the cache counters and the debug port run
        # from low BRAM in either tier.
        {
            "mem_config": "bram",
            "shard": {
                "name": "Real Programs (Cache counters over OpenOCD)",
                "workers": 2,
                "coverage": [],
                "pytest_mark": "cocotb and cocotb_real_program and not coremark_pro",
                "pytest_filter": "[cache_counters_openocd] or [hw_debug_check_openocd]",
            },
        },
        # Unit jobs fit their measured allowances under the six-hour limit.
        # tests/test_run_cocotb.py assigns the benches; the fast shard check
        # budgets them from fixtures/ci_unit_budgets.json, including uploads.
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests A",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_a",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests B",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_b",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests C",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_c",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests D",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_d",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests E",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_e",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests F",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_f",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests G",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_g",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests H",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_h",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests I",
                "workers": UNIT_WORKERS,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_i",
                "pytest_filter": "test_unit",
            },
        },
        {
            "mem_config": "bram",
            "shard": {
                "name": "Unit Tests J",
                "workers": 2,
                "memory_budget_bytes": UNIT_MEMORY_BUDGET_BYTES,
                "coverage": ["bram"],
                "pytest_mark": "cocotb and cocotb_unit and cocotb_unit_j",
                "pytest_filter": "test_unit",
            },
        },
    ],
}


def toggle_job_minutes(wall_seconds: int) -> int:
    """Reserve image setup in addition to the estimated toggle job budget."""
    planned = max(45, (11 * wall_seconds + 299) // 300)
    return min(TOGGLE_JOB_CEILING_MINUTES, planned + IMAGE_LOAD_RESERVE_MINUTES)


def _toggle_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    budgets = json.loads(TOGGLE_BUDGET_FILE.read_text())
    selected: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        tier, shard = row["mem_config"], row["shard"]
        if tier not in shard["coverage"]:
            continue
        name = shard["name"]
        budget = budgets[tier][name]
        if "excluded_cases" in budget:
            continue
        if name.startswith("Unit Tests"):
            wall = int(budget["observed_seconds"])
            selected.append(
                (
                    wall,
                    {
                        "mem_config": tier,
                        "shard": {
                            **shard,
                            "timeout_minutes": toggle_job_minutes(wall),
                        },
                    },
                )
            )
            continue
        for part in budget["parts"]:
            cases = part["case_seconds"]
            workers = min(4, max(1, len(cases)))
            factor = (
                Decimal("1.00")
                if part.get("parallel_measured") or workers <= 1
                else REAL_PROGRAM_PARALLEL_FACTOR
            )
            exec_s = int(
                parallel_plan_seconds(
                    [Decimal(s) * factor for s in cases.values()], workers
                )
            )
            planned = int(part["overhead_seconds"]) + exec_s
            child = dict(shard)
            child.pop("pytest_filter_extra", None)
            # Toggle parts have their own set of simulator builds and always run single-threaded.
            child.pop("startup_seeds", None)
            child.pop("allow_verilator_threads", None)
            if "startup_seeds" in part:
                child["startup_seeds"] = {tier: part["startup_seeds"]}
            child["workers"] = workers
            child["pytest_filter"] = " or ".join(f"[{case}]" for case in cases)
            child["timeout_minutes"] = toggle_job_minutes(planned)
            if "name" in part:
                child["name"] = f"{name.removesuffix(')')}, {part['name']})"
            selected.append((planned, {"mem_config": tier, "shard": child}))
    selected.sort(
        key=lambda item: (
            -item[0],
            item[1]["mem_config"],
            item[1]["shard"]["name"],
        )
    )
    return [row for _, row in selected]


def _ordinary_sort_key(
    row: dict[str, Any],
    rp_planned: dict[str, dict[str, int]],
    unit_planned: dict[str, int],
    hosted: dict[str, dict[str, int]],
) -> tuple[int, str, str]:
    """Order ordinary test-verilator jobs longest-first.

    The key is the job's median hosted duration, or the planned wall time for
    a job that has not run yet.
    """
    tier = row["mem_config"]
    name = row["shard"]["name"]
    short = name.removeprefix("Real Programs (").removesuffix(")")
    if short in hosted.get(tier, {}):
        wall = hosted[tier][short]
    elif name.startswith("Unit Tests"):
        wall = unit_planned.get(name, 0)
    else:
        wall = rp_planned.get(tier, {}).get(short, 0)
    return (-wall, tier, name)


def job_matrix(*, coverage_only: bool) -> dict[str, list[dict[str, Any]]]:
    """Expand the memory axes and order shards longest-first."""
    rows = [
        {"mem_config": tier, "shard": shard}
        for tier in VERILATOR_MATRIX["mem_config"]
        for shard in VERILATOR_MATRIX["shard"]
    ] + [dict(row) for row in VERILATOR_MATRIX["include"]]
    if coverage_only:
        rows = _toggle_rows(rows)
        for index, row in enumerate(rows):
            row["artifact_index"] = index
    else:
        # Simulator bundles and coverage names used to follow dispatch order.
        # Keep their original indices. Allocate new ones in declaration order
        # after all reserved slots, even when an old shard has been retired.
        order = json.loads(ARTIFACT_ORDER_FILE.read_text())
        positions = {label: index for index, label in enumerate(order)}
        if len(positions) != len(order):
            raise ValueError(f"Duplicate artifact slots in {ARTIFACT_ORDER_FILE}")
        for row in rows:
            label = f"{row['mem_config']}/{row['shard']['name']}"
            row["artifact_index"] = positions.setdefault(label, len(positions))
        rp_data = json.loads(REAL_PROGRAM_BUDGET_FILE.read_text())
        rp_planned = rp_data.get("shard_planned_seconds", {})
        unit_data = json.loads(UNIT_BUDGET_FILE.read_text())
        unit_planned = unit_data.get("shard_planned_seconds", {})
        hosted = json.loads(HOSTED_SECONDS_FILE.read_text())["cocotb"]
        rows.sort(
            key=lambda row: _ordinary_sort_key(row, rp_planned, unit_planned, hosted)
        )
    for row in rows:
        row["verilator_threads"] = (
            4
            if (
                not coverage_only
                and row["shard"].get("workers", 1) == 1
                and row["mem_config"] not in row["shard"]["coverage"]
                and row["shard"].get("allow_verilator_threads", False)
            )
            else 1
        )
    return {"include": rows}


def weekly_job_matrix() -> dict[str, list[dict[str, Any]]]:
    """Build each weekly case separately with its own memory configuration."""
    cases = (
        ("vec-order-v128", "vec_order_test_v128", "bram"),
        ("vec-order-v512", "vec_order_test_v512", "bram"),
        ("matrix-engine-v512", "vec_matrix_dual_engine_v512", "bram"),
        ("x3-svnapot-ddr", "rv64ssvnapot_ddr", "ddr"),
    )
    return {
        "include": [
            {
                "shard": label,
                "mem_config": tier,
                "cases": key,
                "timeout_minutes": 90 + IMAGE_LOAD_RESERVE_MINUTES,
                "submodules": "sw/apps/riscv_tests/riscv-tests"
                if tier == "ddr"
                else "",
            }
            for label, key, tier in cases
        ]
    }


def extended_job_matrix() -> dict[str, list[dict[str, Any]]]:
    """Return the disjoint shards for a manual extended Cocotb run."""
    return {
        "include": [
            {
                "shard": shard,
                "mem_config": "ddr" if shard == "x3-vm-ddr" else "bram",
                "cases": " ".join(cases),
                "timeout_minutes": (
                    minutes + IMAGE_LOAD_RESERVE_MINUTES if minutes <= 90 else minutes
                ),
                "submodules": "sw/apps/riscv_tests/riscv-tests"
                if "rv64ssvnapot_ddr" in cases
                else "",
            }
            for shard, (minutes, cases) in EXTENDED_COCOTB_SHARDS.items()
        ]
    }


def test_uses_vector(config: Any) -> bool:
    """Return whether a registry entry elaborates or exercises vector RTL."""
    top = str(config.hdl_toplevel_module)
    if top.startswith("vec_") or "vector" in top:
        return True
    return any(
        arg.startswith(
            (
                "-GVECTOR=1",
                "-GVLEN=",
                "-GVECTOR_ADVERTISE=1",
                "-DFROST_VECTOR",
                "+define+FROST_VECTOR",
            )
        )
        for arg in config.verilator_extra_args
    )


def row_uses_vector(row: dict[str, Any]) -> bool:
    """Return whether a Verilator matrix row includes any vector test."""
    if "vector" in str(row["shard"]["name"]).lower():
        return True
    from ci_sim_plan import registry_tests
    from test_run_cocotb import TEST_REGISTRY

    return any(test_uses_vector(TEST_REGISTRY[name]) for name in registry_tests(row))


def profile_job_costs(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Estimate ordinary simulation costs by profile, in whole-shard seconds.

    These are two alternative estimates. Filtered unit rows are charged the
    whole shard. Neither estimate includes producers, TestRIG or other jobs.
    """
    hosted = json.loads(HOSTED_SECONDS_FILE.read_text())["cocotb"]
    programs = json.loads(REAL_PROGRAM_BUDGET_FILE.read_text())["shard_planned_seconds"]
    units = json.loads(UNIT_BUDGET_FILE.read_text())["shard_planned_seconds"]
    totals: dict[str, dict[str, int]] = {}
    seen = set()
    for row in rows:
        profile, tier = row["config_profile"], row["mem_config"]
        name = row["shard"]["name"]
        label = (profile, tier, name)
        if label in seen:
            raise ValueError(f"duplicate profile job {label}")
        seen.add(label)
        short = name.removeprefix("Real Programs (").removesuffix(")")
        planned = units if name.startswith("Unit Tests ") else programs[tier]
        if short not in planned or short not in hosted[tier]:
            raise ValueError(f"missing profile job cost for {label}")
        total = totals.setdefault(
            profile, {"jobs": 0, "planned_seconds": 0, "hosted_seconds": 0}
        )
        total["jobs"] += 1
        total["planned_seconds"] += planned[short]
        total["hosted_seconds"] += hosted[tier][short]
    return totals


def tier1_matrix(profile: ConfigProfile) -> dict[str, list[dict[str, Any]]]:
    """Select the Tier-1 DDR program rows for a configuration profile.

    Drops dedicated vector-named DDR rows unconditionally, strips coverage and
    calibration metadata, excludes rows with any vector test when
    ``not profile.supports_vector`` and
    preserves longest-first ordering from ``job_matrix``.
    """
    excluded_shards = set(profile.tier1_exclude_shards)
    extra_args = " ".join(profile.verilator_extra_args).strip()
    profile_env = dict(profile.env)
    selected: list[dict[str, Any]] = []
    for row in job_matrix(coverage_only=False)["include"]:
        if row["mem_config"] != "ddr":
            continue
        shard_name = str(row["shard"]["name"])
        if "vector" in shard_name.lower() or shard_name in excluded_shards:
            continue
        if not profile.supports_vector and row_uses_vector(row):
            continue
        shard = dict(row["shard"])
        shard["coverage"] = []
        shard.pop("calibration_test", None)
        selected.append(
            {
                "mem_config": "ddr",
                "shard": shard,
                "artifact_index": row["artifact_index"],
                "verilator_threads": row["verilator_threads"],
                "config_profile": profile.name,
                "verilator_extra_args": extra_args,
                "profile_env": profile_env,
            }
        )
    return {"include": selected}


def tier3_matrix(profile: ConfigProfile) -> dict[str, list[dict[str, Any]]]:
    """Select the Tier-3 weekly sweep rows for a configuration profile.

    Retains all BRAM unit shards that contain at least one test for the profile
    (omitting empty unit shards in both scalar and vector-capable modes, and
    omitting all-vector unit shards and rewriting mixed-shard ``pytest_filter``
    expressions when ``not profile.supports_vector`` to keep every scalar unit
    test while omitting vector unit tests) plus non-vector BRAM and DDR program
    shards with their selective coverage flags intact.
    """
    from ci_sim_plan import registry_tests
    from test_run_cocotb import TEST_REGISTRY

    extra_args = " ".join(profile.verilator_extra_args).strip()
    profile_env = dict(profile.env)
    selected: list[dict[str, Any]] = []
    for row in job_matrix(coverage_only=False)["include"]:
        shard = dict(row["shard"])
        shard.pop("calibration_test", None)
        shard_name = str(shard["name"])
        if shard_name.startswith("Unit Tests"):
            shard_tests = registry_tests(row)
            if not shard_tests:
                continue
            if not profile.supports_vector:
                vec_cases = [
                    name
                    for name in shard_tests
                    if test_uses_vector(TEST_REGISTRY[name])
                ]
                if len(vec_cases) == len(shard_tests):
                    continue
                if vec_cases:
                    excluded_expr = " or ".join(f"[{name}]" for name in vec_cases)
                    shard["pytest_filter"] = f"test_unit and not ({excluded_expr})"
                    shard.pop("pytest_filter_extra", None)
        else:
            if "vector" in shard_name.lower():
                continue
            if not profile.supports_vector and row_uses_vector(row):
                continue
        selected.append(
            {
                "mem_config": row["mem_config"],
                "shard": shard,
                "artifact_index": row["artifact_index"],
                "verilator_threads": row["verilator_threads"],
                "config_profile": profile.name,
                "verilator_extra_args": extra_args,
                "profile_env": profile_env,
            }
        )
    return {"include": selected}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--extended",
        action="store_true",
        help="select weekly or manual extended shards",
    )
    mode.add_argument(
        "--tier1", action="store_true", help="select Tier-1 DDR shards for the profile"
    )
    mode.add_argument(
        "--tier3", action="store_true", help="select Tier-3 weekly sweep shards"
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="configuration profile name for --tier1 or --tier3",
    )
    args = parser.parse_args()
    if args.tier1 or args.tier3:
        import ci_config

        selected_profile = ci_config.resolve_profile(args.profile)
        matrix = (
            tier1_matrix(selected_profile)
            if args.tier1
            else tier3_matrix(selected_profile)
        )
    elif args.extended:
        matrix = (
            weekly_job_matrix()
            if os.environ.get("GITHUB_EVENT_NAME") == "schedule"
            else extended_job_matrix()
        )
    else:
        matrix = job_matrix(coverage_only=os.environ.get("TOGGLE_COVERAGE") == "true")
    print(json.dumps(matrix, separators=(",", ":")))
