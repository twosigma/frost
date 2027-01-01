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

"""Check the unfiltered registry and slow pytest collection against CI owners."""

from collections import Counter
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any

import pytest

import ci_verilator
from ci_matrix import expand_matrix, workflow_jobs
from ci_parallel import _collect_pytest_nodes
from ci_required import GROUPS, NEGATIVE_PROBES
from ci_sim_plan import config_for, plan, registry_tests
from ci_verilator import job_matrix
from test_axi_checker_negative import SUITES as AXI_MONITOR_SUITES
from test_run_cocotb import (
    RVY_DIRECTED_PROGRAMS,
    TEST_REGISTRY,
    CocotbRunner,
    rvy_directed_lane,
)
from test_testrig import DEFAULT_DDR_CAPACITY_LOG2_BYTES, simulator_config


# Enumerate names and widths independently of the registry and the CI
# selectors. Adding or dropping a descriptor must never change this list.
LOCAL_GROUPS = {
    "Single-key control for the alternating instruction fetch test": ["immu_one_key"],
    "Vector firmware emulation with a full OpenSBI boot": [
        "opensbi_smoke_vector_v256",
    ],
    "Hardware-scale AMO/IRQ soak, 24,000 bursts of 64 AMOs per boot": [
        "amo_irq_torture"
    ],
    "Full 24,000-burst AMO/IRQ soak with fixed 19-cycle DDR jitter": [
        "amo_irq_torture_jitter"
    ],
    "Hardware timer soak requires at least 589,824 x 8,192 clocks per boot": [
        "tick_torture"
    ],
    "Two explicit vector FP schedule configurations and injected lane/read faults": [
        "vec_fp_random",
        "vec_fp_roll_stall",
        "vec_fp_refill_identity",
        "vec_fp_roll_unit",
        "vec_fp_random_v512",
        "vec_fp_roll_unit_v512",
        "vec_fp_transcript_v256",
        "vec_fp_transcript_v512",
    ],
    "Exclusive-executor control for the packed dots that CI runs beside FP work": [
        "vec_dot_fp_serial",
        "vec_dot_fp_serial_v512",
        "vec_dot_fp_pair_v512",
        "vec_dot_fp_pair_sum_v512",
        "vec_dot_fp_all_v512",
    ],
    "Standalone mixed-format vector divide and square root bench": [
        "vec_fdivsqrt_multi",
    ],
    "Stride-8 vector loads as one span (default on in vec_pkg::StrideSpan)": [
        f"vec_{unit}_stride_span_v{width}"
        for unit in ("head_mmu", "vmu")
        for width in (128, 256, 512)
    ],
    "Faster memory context turnaround, an option that is off by default": [
        "vec_vmu_fast_turn_v128",
        "vec_vmu_fast_turn_v256",
        "vec_vmu_fast_turn_v512",
    ],
    "Explicit sum-unit bench selectors (now enabled by default)": [
        *(
            f"vec_fp_{bench}_sum_v{vlen}"
            for bench in ("exec", "overlap", "vmu")
            for vlen in (128, 256, 512)
        ),
        "vec_dot_fp_pair_sum",
    ],
    "Board matrix arithmetic replay with timer interrupts": [
        "vec_matrix_test_v128",
        "vec_matrix_test_v256",
        "vec_matrix_test_v512",
    ],
    "Isolated matrix state, redirect and disabled leaf configurations": [
        "vec_vsetvl_test_zvvm_v128",
        "vec_vsetvl_test_zvvm_v256",
        "vec_cfg_unit_zvvm_v128",
        "vec_cfg_unit_zvvm_v256",
        "cpu_top_debug_zvvm_v128",
        "cpu_top_debug_zvvm_v256",
        "cpu_top_debug_zvvm_v512",
        "vec_matrix_exec_off_v256",
    ],
    "Maximum-width tile program with long interrupt and translation sweeps": [
        "vec_tile_lsu_test_v512",
    ],
    "Single-datapath alternatives to the combined executor and issue tests": [
        *(
            f"vec_matrix_{bench}_v{width}"
            for bench in ("engine", "unit", "bf16_exec", "bf16_engine", "bf16_unit")
            for width in (128, 256)
        ),
        "vec_matrix_engine_v512",
        "vec_matrix_bf16_engine_v512",
    ],
    "Cross-tier fetch variants need separate cold builds and fault qualification": [
        "cpu_top_fetch_dirty_span",
        "platform_fetch_tier_span",
    ],
    "Full-visibility fetch builds need separate memory and time measurements for each aperture": [
        "fetch_prefetch_physical_limit_carry",
        "fetch_prefetch_physical_limit_carry_4g",
    ],
    "Flash programming and bad-image recovery need full cold boot timings": [
        "flash_boot_fsbl",
    ],
    "Isolated SRAM write order checks for shared and independent clocks": [
        "vcu118_boot_sram",
        "vcu118_boot_sram_async",
    ],
    "Directed L1D write overlap and cancellation races": [
        "coherence_l1d_overlap_races",
    ],
    "Directed X3 cached-memory profile checks with coherent DMA": [
        "rva23_cached_memory"
    ],
    "Physical-edge code publication, block ownership and the external-DDR alias and DMA engine leg": [
        "rva23_parcel_edges",
        "rva23_alias_device",
    ],
    "Atomic message passing across an alias change at both ends of coherent DDR and a repaired reservation under external conflict": [
        "rva23_atomic_edges",
    ],
    "Long coherent DMA race with randomized hart and AXI traffic": [
        "coherent_dma_random",
    ],
    "Full DMA delay and byte strobe sweep for L0-updating cached stores": [
        "l0_cached_store_race",
    ],
    "Page-table entries at both physical extremes of coherent DDR: dirty publication and a delayed wrong-path walk discarded across a root change": [
        "rva23_walk_edges",
    ],
    "Direct platform benches drive custom DMA and DDR responses outside the firmware checks": [
        "test_x3_ue_each_ddr_read",
        "platform_ext_dma_b_visibility",
    ],
    "DMA throughput measurements compare lock counts, latency and cache geometry in one sweep": [
        "dma_envelope_lock3",
        "dma_envelope_lock4",
        "dma_envelope_lock6",
        "dma_envelope_lock8",
        "dma_envelope_lock3_mem30",
        "dma_envelope_lock3_big_l2",
    ],
    "Large cache measurements need separate timings for eviction, counter and geometry changes": [
        "ddr_mlp_test_full_cache",
        "full_line_test_board",
        "node_reuse_test_board",
        "store_fill_bench_board",
        "node_reuse_dup_test",
        "mem_divergence_probe",
    ],
    "The full 4 MiB L2 chase needs all four ring results within the hosted limit": [
        "l2_capacity_chase"
    ],
    "TLB reach and residency measurements need a separate two-boot budget": [
        "mmu_reach",
        "mmu_resident",
    ],
    "Instrumented timing and fetch reproducers use custom visibility or cycle limits": [
        "exec_latency_probe",
        "exec_latency_short",
        "window_skip_repro_fetch_fuzz",
    ],
    "Additional debug, reset and clock ratios need per-clock executed-case and build measurements": [
        "debug_conformance_async",
        "debug_fence_async",
        "frost_async_reset",
    ],
    "Full cache initialization needs a reset-walk budget separate from accelerated simulation": [
        "frost_reset_release_hw_init",
        "platform_dma_reset_async_hw_init",
        "sysreset_test_hw_init",
    ],
    "Additional widths of VLEN 256 checks require separate vector builds and boot timings": [
        f"vec_{base}_test_v{width}"
        for base in """alloc_fault arith csr_order device_shield ff fp index integer
            mem_reserved_forms mem_source_eew mem page_reuse segment source_eew
            state stride uncached_grant uncached vsetvl vstart_irq vstart_reload
            vtype_handoff""".split()
        for width in (128, 512)
    ],
    "Optional BF16 qualification profiles": [
        "bf16_legacy_vec_fp_lane",
        "bf16_legacy_vec_fd_fma",
        "bf16_legacy_vec_fp_contexts",
        "bf16_legacy_vec_vrf",
        "bf16_legacy_vec_vrf_read_arbiter",
        *(
            f"bf16_legacy_{name}_v{width}"
            for name in (
                "vec_fp_exec",
                "vec_fp_exec_reg",
                "vec_fp_overlap",
                "vec_fp_overlap_reg",
                "vec_fp_vmu",
                "vec_engine_split",
                "vec_unit_memorder",
                "vec_fp_test",
                "vec_csr_order_test",
                "vec_alloc_fault_test",
                "vec_vstart_reload_test",
                "vec_vstart_irq_test",
                "vec_dot_fp",
                "vec_perf_bench_shapes",
            )
            for width in (256, 512)
        ),
        "bf16_convert_equiv",
        "bf16_scalar_equiv",
        "vec_bf16_vmu_v256",
        "vec_bf16_vmu_default_v256",
        "vec_bf16_dot_default_v256",
        "vec_bf16_vmu_v512",
        "vec_bf16_widths_v512",
        "vec_bf16_stream_rolling_v512",
        "vec_bf16_stream_unreg_v512",
        "vec_bf16_stream_rolling_two_v512",
        "vec_bf16_test_absent_v512",
        "vec_bf16_stream_rolling_v256",
        "vec_bf16_stream_rolling_two_v256",
        "vec_bf16_stream_unreg_v256",
        *(f"vec_bf16_stream_v{width}" for width in (128, 256, 512)),
        *(
            f"vec_bf16_test{suffix}_v{width}"
            for width in (256, 512)
            for suffix in (
                "",
                "_rolling",
                "_off",
                "_scalar",
                "_convert",
                "_minima",
                "_nohalf",
                "_convert_nohalf",
                "_default_half",
                "_convert_default_half",
                "_novector",
                "_disabled_novector",
            )
        ),
    ],
    "Draft packed dot instructions at VLEN 128 and 512": [
        "vec_dot4_v128",
        "vec_dot4_v512",
    ],
    "Packed 4-bit kernel timing compares builds with and without dot and FP pairing": [
        "vec_dot4_q4_bench_v256",
        "vec_dot4_q4_bench_v512",
    ],
    "Quantized kernel measurements compare two vector widths and DDR latencies": [
        "vec_dot_macs_v256",
        "vec_dot_macs_v512",
    ],
    "Matrix throughput with warm operands and a VLEN 256 memory sweep": [
        "vec_matrix_bench_v128",
        "vec_matrix_bench_v256",
    ],
    "Vector bring-up, performance and unsplit crypto cases": [
        "vec_crypto_exec_test_v512",
        "vec_crypto_irq_gate_v256",
    ],
    "Additional bring-up widths need independent VLEN builds and cycle measurements": [
        f"vec_{base}_v{width}" for base in ("smoke", "zvbb") for width in (256, 512)
    ],
    "Long whole-image sweeps need cold timings separate from the bounded CI partitions": [
        f"vec_{base}_v{width}"
        for base in ("crypto_irq_test", "crypto", "dot_fp", "dot_int", "string")
        for width in (128, 256, 512)
    ],
    "Vector memory workloads need separate BRAM and forced-DDR timings at each width": [
        f"vec_{base}_v{width}"
        for base in ("ldst_ddr", "ldst", "stream_bench")
        for width in (128, 256, 512)
    ],
    "Dedicated vector contention, recovery and per-operation grant builds need individual budgets": [
        "vec_cfg_recovery_test",
        *(
            f"vec_crypto_irq_test_v{width}_grant_{op}"
            for width in (128, 256, 512)
            for op in ("vsha2ms", "vsha2ch", "vsha2cl", "vghsh")
        ),
    ],
    "CPU vector store retry needs a VLEN 512 build for each memory link depth": [
        "cpu_top_vector_store_retry",
        "cpu_top_vector_store_retry_link1",
    ],
    "The pointer-masking program needs a separate VLEN 256 build to run its vector accesses": [
        "pm_test_v256",
    ],
    "RVY debug abstract access, whose program the RVY LLVM builds": ["debug_rvy_test"],
    "RVY gigapage translation, run by the RVY build jobs": ["dmmu_rvy_4g"],
    "RVY capability-width memory paths, run by the RVY build jobs": [
        "soc_axi_slave_rvy",
        "soc_bram_tags",
        "soc_bram_tags_split_clock",
        "tomasulo_wrapper_low_ram_caps",
    ],
    "RVY vector head capability check, run by the RVY build jobs at VLEN 128, 256 and 512": [
        f"vec_head_mmu_rvy_v{vlen}" for vlen in (128, 256, 512)
    ],
    "RVY vector head check with stride-8 spans, run by the RVY build jobs at VLEN 128, 256 and 512": [
        f"vec_head_mmu_rvy_stride_span_v{vlen}" for vlen in (128, 256, 512)
    ],
    "RVY hybrid invalid Sv39 jump and bounds-end program, run by the hybrid RVY build job": [
        "rvy_inva_jump",
    ],
    "RVY L1D way-reuse tag check, run by the hybrid RVY build job": [
        "rvy_tagged_reuse",
    ],
    "RVY vector capability faults beside interrupts and in Debug Mode, run by the hybrid RVY build job": [
        "cpu_top_vec_capability_traps"
    ],
    "Capability programs on the default core, assembled by the RVY LLVM": [
        rvy_directed_lane(profile, source)
        for profile, sources in RVY_DIRECTED_PROGRAMS.items()
        if profile != "rvy0"
        for source in sources
    ],
}
LOCAL_ONLY = {key: reason for reason, keys in LOCAL_GROUPS.items() for key in keys}

# The same names also run under ordinary BRAM selectors. Only these exact
# secondary occurrences may be removed from the primary owner count.
PA_REPEATS = {
    (capacity, "Unit boundaries", key)
    for capacity, keys in (
        (1, ("frost_cache", "frost_cache_dma", "line_port_axi_bridge_1g")),
        (64, ("frost_cache_wide_addr", "line_port_axi_bridge_wide")),
        (128, ("line_port_axi_bridge_128g",)),
    )
    for key in keys
}


def _run_step(job: dict, name: str, condition: str | None = None) -> dict[str, Any]:
    (step,) = (step for step in job["steps"] if step.get("name") == name)
    assert step.get("if") == condition and not step.get("continue-on-error"), name
    return step


# A push skips these steps only for a pass with the same key
# (tests/test_ci_sim_reuse.py).
NOT_REUSED = "steps.reuse.outputs.run != 'false'"


def _assert_workflow_routes(jobs: dict[str, Any]) -> None:
    """Count a producer only when its matrix reaches the intended command."""
    build = jobs["build-docker"]
    assert build["needs"] == "gate"
    assert jobs["gate"]["outputs"]["full"] == "${{ steps.select.outputs.full }}"
    selectors = {s["id"]: s for s in build["steps"] if "id" in s}
    full = "needs.gate.outputs.full == 'true'"
    models = "!cancelled() && needs.build-docker.result == 'success' && "
    opt_in = "github.event_name == 'workflow_dispatch' && inputs."
    extended = (
        "(github.event_name == 'schedule' && inputs.campaign == 'complete') || "
        f"({opt_in}extended_cocotb && {full})"
    )
    guards = {
        "test-verilator": models + f"({full} || inputs.toggle_coverage)",
        "test-pa-width": models + full,
        "test-testrig": models + full,
        "test-cocotb-extended": models + f"({extended})",
        "test-service-captures": opt_in + "service_captures && " + full,
        "test-required": full,
        "test-rvy-off": full,
    }
    for name, condition in guards.items():
        job = jobs[name]
        needs = {"build-docker", "gate"}
        if name in {"test-verilator", "test-pa-width", "test-testrig"}:
            needs.add("build-sim-models")
        assert set(job["needs"]) == needs, name
        assert job["if"] == "${{ " + condition + " }}", name
        assert not job.get("continue-on-error"), name

    for name, selector, output, field in (
        ("test-verilator", "verilator", "verilator_matrix", "matrix"),
        ("test-pa-width", "models", "pa_width_matrix", "pa_width_matrix"),
        ("test-cocotb-extended", "extended-cocotb", "extended_cocotb_matrix", "matrix"),
    ):
        step = selectors[selector]
        assert not step.get("continue-on-error")
        assert '>> "$GITHUB_OUTPUT"' in step["run"]
        assert (
            build["outputs"][output] == f"${{{{ steps.{selector}.outputs.{field} }}}}"
        )
        assert jobs[name]["strategy"]["matrix"] == (
            f"${{{{ fromJSON(needs.build-docker.outputs.{output}) }}}}"
        ), name
    for selector, args in (("verilator", ""), ("extended-cocotb", " --extended")):
        script = selectors[selector]["run"]
        assert f"matrix=$(python3 tests/ci_verilator.py{args})" in script.splitlines()
    assert (
        selectors["verilator"]["if"]
        == "${{ needs.gate.outputs.full == 'true' || inputs.toggle_coverage }}"
    )
    assert (
        selectors["verilator"]["env"]["TOGGLE_COVERAGE"]
        == "${{ inputs.toggle_coverage }}"
    )
    assert selectors["extended-cocotb"]["if"] == "${{ " + extended + " }}", (
        "test-cocotb-extended selector"
    )
    planner = selectors["models"]
    assert "if" not in planner
    assert planner["env"]["PA_WIDTH_SWEEP"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.pa_width_sweep && needs.gate.outputs.full == 'true' }}"
    )
    assert planner["env"]["FULL"] == "${{ needs.gate.outputs.full || 'false' }}"
    assert planner["env"]["EVENT"] == "${{ github.event_name }}"
    assert "tests/ci_sim_plan.py --image-root /workspace" in planner["run"]
    assert '--full "$FULL" --toggle "$TOGGLE" --event "$EVENT"' in planner["run"]
    assert '--pa-width-sweep "$PA_WIDTH_SWEEP" --reuse "$REUSE"' in planner["run"]
    assert planner["run"].rstrip().endswith('"$MAIN_LIFETIME" >> "$GITHUB_OUTPUT"')

    ordinary = _run_step(
        jobs["test-verilator"],
        "Run Cocotb ${{ matrix.shard.name }} with Verilator (${{ matrix.mem_config }})",
        NOT_REUSED,
    )
    assert ordinary["env"]["FROST_COCOTB_MEM_CONFIG"] == "${{ matrix.mem_config }}"
    assert ordinary["env"]["PYTEST_MARK"] == "${{ matrix.shard.pytest_mark }}"
    assert " ".join(ordinary["env"]["PYTEST_FILTER"].split()) == (
        "${{ matrix.shard.pytest_filter_extra[matrix.mem_config] && "
        "format('({0}) or ({1})', matrix.shard.pytest_filter, matrix.shard.pytest_filter_extra[matrix.mem_config]) || "
        "matrix.shard.pytest_filter }}"
    )
    assert 'tests/ci_parallel.py cocotb --workers "$COCOTB_WORKERS"' in ordinary["run"]
    assert (
        'pytest tests/test_run_cocotb.py -m "$PYTEST_MARK" -k "$PYTEST_FILTER"'
        in ordinary["run"]
    )

    pa = jobs["test-pa-width"]
    assert pa["timeout-minutes"] == "${{ matrix.shard.timeout_minutes || 360 }}"
    run = _run_step(pa, "Run aperture checks", NOT_REUSED)
    assert run["env"]["FROST_COCOTB_MEM_CONFIG"] == "bram"
    assert run["env"]["PA_TESTS"] == "${{ join(matrix.tests, ' ') }}"
    assert run["env"]["PA_WORKERS"] == "${{ matrix.shard.workers || 4 }}"
    assert (
        run["env"]["FROST_STARTUP_SWEEP"]
        == "${{ matrix.shard.name != 'Unit boundaries' && '1' || '0' }}"
    )
    assert "tests/ci_parallel.py cocotb-names" in run["run"]

    ext = jobs["test-cocotb-extended"]
    run = _run_step(ext, "Run the selected Cocotb cases")
    assert run["env"]["CASES"] == "${{ matrix.cases }}"
    assert run["env"]["FROST_COCOTB_MEM_CONFIG"] == "${{ matrix.mem_config }}"
    assert 'cocotb "$key"' in run["run"]
    capture = jobs["test-service-captures"]
    run = _run_step(capture, "Run and validate the capture")
    assert run["env"]["CASE"] == "${{ matrix.case }}"
    assert "set -o pipefail" in run["run"]
    assert 'cocotb "$CASE"' in run["run"]
    assert '--service-case "$CASE" --check-gates' in run["run"]

    scalar = jobs["test-testrig"]
    assert [r["shard"] for r in expand_matrix(scalar["strategy"]["matrix"])] == [
        1,
        2,
        3,
        4,
    ]
    run = _run_step(
        scalar,
        "Compare FROST with Sail on random instruction suites",
        "${{ !cancelled() }}",
    )
    assert "tests/ci_parallel.py commands" in run["run"]
    assert '"python3 tests/test_testrig.py --tests 100 ' in run["run"]
    assert '"python3 tests/test_testrig.py --capabilities 20 ' in run["run"]
    base = TEST_REGISTRY["rvfi_dii"]
    bits = DEFAULT_DDR_CAPACITY_LOG2_BYTES
    assert simulator_config(bits, None) == replace(
        base,
        verilator_extra_args=(
            *base.verilator_extra_args,
            f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
        ),
    )
    assert base.python_test_module == "cocotb_tests.test_rvfi_dii"

    required = jobs["test-required"]
    assert required["strategy"]["matrix"]["group"].count("negative") == 1
    assert (
        'ci_required.py "${{ matrix.group }}"'
        in _run_step(required, "Run required pytest checks")["run"]
    )
    assert Counter(GROUPS["negative"]) == Counter(
        f"tests/test_frost_signal_visibility.py::{case}"
        for cases in NEGATIVE_PROBES.values()
        for case in cases
    )
    assert len(set(GROUPS["negative"])) == len(GROUPS["negative"]) == 19


@pytest.fixture(scope="module")
def ordinary_owners() -> Counter[str]:
    """Expand the expensive real pytest selectors once for the ownership controls."""
    primary: Counter[str] = Counter()
    for toggle in (False, True):
        rows = expand_matrix(job_matrix(coverage_only=toggle))
        labels = [(row["mem_config"], row["shard"]["name"]) for row in rows]
        assert len(labels) == len(set(labels))
        for tier in ("bram", "ddr"):
            selected: Counter[str] = Counter()
            for row in rows:
                if row["mem_config"] == tier:
                    keys = registry_tests(row)
                    assert keys, row
                    selected.update(keys)
            if not toggle and tier == "bram":
                primary = selected
            else:
                assert selected and selected <= primary, selected - primary
    return primary


def _assert_registry_owners(jobs: dict[str, Any], ordinary: Counter[str]) -> None:
    """Count each reachable primary once, including keys absent from pytest."""
    _assert_workflow_routes(jobs)
    pa = Counter(
        (row["capacity_gib"], row["shard"]["name"], name)
        for row in ci_verilator.aperture_matrix(sweep=True)["include"]
        for name in row["tests"]
    )
    repeats = Counter(PA_REPEATS)
    assert repeats <= pa, f"misplaced aperture repeats {dict(repeats - pa)}"
    assert {name for _, _, name in repeats} <= ordinary.keys()
    boundary = [name for _, _, name in (pa - repeats).elements()]
    captures = [
        row["case"]
        for row in expand_matrix(jobs["test-service-captures"]["strategy"]["matrix"])
    ]
    # Svnapot has both a standalone scheduled run and a manual VM run.
    weekly = [r["cases"] for r in ci_verilator.weekly_job_matrix()["include"]]
    assert set(weekly).intersection(_extended_cases()) == {"rv64ssvnapot_ddr"}
    weekly.remove("rv64ssvnapot_ddr")
    # Six ordinary owners also run on the core without RVY. The four CSR
    # probes have their only CI owner there.
    script = Path(__file__).with_name("ci_rvy_off.sh").read_text()
    off_names = script.split("benches=(\n", 1)[1].split(")", 1)[0].split()
    repeats_off = [
        "hello_world",
        "csr_test",
        "id_stage",
        "reorder_buffer",
        "debug_module",
        "coherence_store_buffer",
    ]
    probes = [
        rvy_directed_lane("rvy0", source) for source in RVY_DIRECTED_PROGRAMS["rvy0"]
    ]
    assert len(probes) == 4 and off_names == [*repeats_off, *probes]
    assert Counter(repeats_off) <= ordinary
    owners = ordinary + Counter(
        [
            *boundary,
            *captures,
            *probes,
            "rvfi_dii",
            *_extended_cases(),
            *weekly,
            *NEGATIVE_PROBES,
        ]
    )
    overlap = owners.keys() & LOCAL_ONLY.keys()
    assert not overlap, f"CI and local owners: {sorted(overlap)}"
    for key, reason in LOCAL_ONLY.items():
        assert reason.strip(), f"missing local reason for {key}"
    owners.update(LOCAL_ONLY.keys())
    expected = Counter(TEST_REGISTRY.keys())
    assert owners == expected, (
        f"missing {dict(expected - owners)}, extra {dict(owners - expected)}"
    )
    assert set(captures) == {
        key
        for key, config in TEST_REGISTRY.items()
        if ("FROST_CAPTURE_SERVICE_CHECK", "1") in config.extra_env
    }
    assert sum(map(len, LOCAL_GROUPS.values())) == len(LOCAL_ONLY)
    assert all(not TEST_REGISTRY[name].include_in_pytest for name in LOCAL_ONLY)


def test_registry_owners(ordinary_owners: Counter[str]) -> None:
    """Each registry key has a CI owner or an explicit local reason."""
    _assert_registry_owners(workflow_jobs(), ordinary_owners)


@pytest.mark.parametrize("mode", ["regular", "toggle", "extended", "weekly"])
def test_matrix_step_output(tmp_path: Path, mode: str) -> None:
    """Execute the workflow selector and read the matrix as the consumer does."""
    selector = "extended-cocotb" if mode in ("extended", "weekly") else "verilator"
    steps = workflow_jobs()["build-docker"]["steps"]
    (step,) = (s for s in steps if s.get("id") == selector)
    output = tmp_path / "output"
    toggle = mode == "toggle"
    subprocess.run(
        ["bash", "-ec", step["run"]],
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_EVENT_NAME": "schedule"
            if mode == "weekly"
            else "workflow_dispatch",
            "TOGGLE_COVERAGE": str(toggle).lower(),
        },
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )
    (line,) = output.read_text().splitlines()
    name, _, matrix = line.partition("=")
    assert name == "matrix"
    if mode == "weekly":
        assert json.loads(matrix) == ci_verilator.weekly_job_matrix()
        rows = json.loads(matrix)["include"]
        assert len(rows) == 4
        matrix, napot = rows[2:]
        assert matrix["cases"] == "vec_matrix_dual_engine_v512"
        assert matrix["mem_config"] == "bram" and not matrix["submodules"]
        engine = TEST_REGISTRY[matrix["cases"]]
        assert engine.hdl_toplevel_module == "vec_engine"
        assert engine.required_cases == ("vec_engine_matrix_integration",)
        assert {"--assert", "-GVLEN=512"} <= set(engine.verilator_extra_args)
        assert napot["cases"] == "rv64ssvnapot_ddr"
        assert napot["mem_config"] == "ddr"
        assert napot["submodules"] == "sw/apps/riscv_tests/riscv-tests"
        for row, width in zip(rows[:2], (128, 512), strict=True):
            assert row["cases"] == f"vec_order_test_v{width}"
            assert row["mem_config"] == "bram" and not row["submodules"]
            config = TEST_REGISTRY[row["cases"]]
            assert config.app_name == "vec_order_test"
            assert config.required_cases == ("test_real_program",)
            assert {"--assert", "-GVECTOR=1", f"-GVLEN={width}"} <= set(
                config.verilator_extra_args
            )
        return
    assert json.loads(matrix) == (
        ci_verilator.extended_job_matrix()
        if mode == "extended"
        else job_matrix(coverage_only=toggle)
    )


@pytest.mark.parametrize("toggle", [False, True])
def test_debug_program_buffer_uses_one_job_local_model(toggle: bool) -> None:
    """Keep forced handshakes in one model per tier with its own startup sweep."""
    shard_name = "Real Programs (Debug program buffer)"
    rows = {
        row["mem_config"]: row
        for row in job_matrix(coverage_only=toggle)["include"]
        if row["shard"]["name"] == shard_name
    }
    assert rows.keys() == ({"bram"} if toggle else {"bram", "ddr"})
    _, consumers = plan(not toggle, [], toggle=toggle)
    for tier, row in rows.items():
        assert set(registry_tests(row)) == {"debug_progbuf", "debug_progbuf_btb_test"}
        selection = consumers["test-verilator"][f"{tier}/{shard_name}"]
        assert len(selection["local"]) == 1 and not selection["shared"], selection
    assert config_for(TEST_REGISTRY["debug_test"], {}) == config_for(
        TEST_REGISTRY["debug_fence_test"], {}
    )


@pytest.mark.parametrize("toggle", [False, True])
def test_control_hazard_storm_owner(toggle: bool) -> None:
    """Run all three control hazards together in one covered BRAM job."""
    name = "control_hazard_storm"
    owners = [
        (row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        if name in registry_tests(row)
    ]
    assert owners == [("bram", "Unit Tests F", ["bram"])]
    config = TEST_REGISTRY[name]
    assert config.hdl_toplevel_module == "cpu_top"
    assert config.required_cases == (
        "stimecmp_refresh_with_wbuf_lcofi_and_vec_fp_drain",
        "partial_branch_flush_every_ov_state_q",
        "ma_engine_s_order_stall_under_irq_and_flush",
    )
    assert {
        "--assert",
        "-GVECTOR=1",
        "-GVLEN=256",
        "-GMISALIGNED_HW=1",
        "-GENABLE_COHERENCE=1",
        "-GENABLE_CACHED_TIER=1",
        "-GCACHE_NORMAL_MEMORY=1",
        "-GSIM_FAST_MAINT=1",
        "-GL2_PREFETCH=0",
        "-GPERF_COUNTERS=1",
    } <= set(config.verilator_extra_args)


@pytest.mark.parametrize("toggle", [False, True])
def test_misaligned_exception_owners(toggle: bool) -> None:
    """Exercise both hardware assist settings once in the covered BRAM job."""
    cases = {"cpu_top_misaligned_no_assist": 0, "cpu_top_misaligned_assist": 1}
    owners = [
        (name, row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        for name in registry_tests(row)
        if name in cases
    ]
    assert sorted(owners) == [
        (name, "bram", "Unit Tests H", ["bram"]) for name in sorted(cases)
    ]
    for name, assist in cases.items():
        assert f"-GMISALIGNED_HW={assist}" in TEST_REGISTRY[name].verilator_extra_args


@pytest.mark.parametrize("toggle", [False, True])
def test_dot4_program_owners(toggle: bool) -> None:
    """Run both dot builds once on the BRAM axis, including toggle coverage."""
    shard = (
        "Real Programs (Vector programs, arithmetic and crypto)"
        if toggle
        else "Real Programs (Vector programs)"
    )
    programs = {"vec_dot4_v256", "vec_dot4_disabled_v256"}
    owners = [
        (name, row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        for name in registry_tests(row)
        if name in programs
    ]
    assert sorted(owners) == [
        (name, "bram", shard, ["bram"]) for name in sorted(programs)
    ]


@pytest.mark.parametrize(
    "name, memory, disabled",
    [("vec_dot4_v256", "ddr", 0), ("vec_dot4_disabled_v256", "bram", 1)],
)
def test_dot4_program_build(
    monkeypatch: pytest.MonkeyPatch, name: str, memory: str, disabled: int
) -> None:
    """Match each program's layout and trap expectations to its simulator."""
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "bram")
    runner = CocotbRunner.for_test(name)
    try:
        assert runner.app_name == "vec_dot4_test"
        assert runner.mem_config == memory
        assert os.environ["EXTRA_CFLAGS"] == f"-DDOT_DISABLED={disabled}"
    finally:
        runner.restore_environment()
    reference = TEST_REGISTRY["vec_arith_test_v256"]
    if disabled:
        reference = replace(
            reference,
            verilator_extra_args=(
                *reference.verilator_extra_args,
                "-DFROST_VECTOR_DOT4=0",
            ),
        )
    assert config_for(TEST_REGISTRY[name], {}) == config_for(reference, {})


@pytest.mark.parametrize("toggle", [False, True])
def test_debug_vector_has_one_covered_unit_owner(toggle: bool) -> None:
    """Run the Debug Mode vector bench once in the covered BRAM job in both modes."""
    name = "cpu_top_debug_vector"
    owners = [
        (row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        if name in registry_tests(row)
    ]
    assert owners == [("bram", "Unit Tests I", ["bram"])]
    config = TEST_REGISTRY[name]
    assert config.hdl_toplevel_module == "cpu_top"
    assert config.required_cases == (
        "halt_and_step_during_vmem_head_shield",
        "halt_during_fp_and_vxsat_drain",
        "halt_during_active_ov_state_q",
        "progbuf_vector_exec_and_csr_rw",
        "ndmreset_with_live_vmu_line_client_misses",
    )
    for flag in ("-GVECTOR=1", "-GVLEN=256", "-GENABLE_COHERENCE=1"):
        assert flag in config.verilator_extra_args


@pytest.mark.parametrize("toggle", [False, True])
def test_home_store_progress_has_one_covered_unit_owner(toggle: bool) -> None:
    """Keep the full-resource pressure case in Unit Tests H in both modes."""
    name = "coherence_home_store_progress"
    owners = [
        (row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        if name in registry_tests(row)
    ]
    assert owners == [("bram", "Unit Tests H", ["bram"])]
    assert TEST_REGISTRY[name].required_cases == (
        "stores_and_disjoint_word_rmw_under_home_pressure",
    )


@pytest.mark.parametrize("toggle", [False, True])
def test_cache_sequence_owners(toggle: bool) -> None:
    """Require one covered BRAM owner per cache integration suite in both modes."""
    hierarchy = (
        "test_cluster_prefetch_reorder",
        "test_maintenance_last_fill",
        "test_hart_dirty_eviction",
        "test_dma_line_hold",
    )
    suites = {
        "l0_cached_store_vector": (
            "Unit Tests H",
            (
                "cached_store_vector_order",
                "scalar_atomics_under_posted_vector_traffic",
            ),
        ),
        "l0_cached_store_aliases": (
            "Unit Tests I",
            (
                "l0_store_vs_ma_engine_same_sector",
                "l0_store_vs_svpbmt_nc_io_pa_alias",
                "speculative_l0_hit_probe_inval_branch_flush",
                "l0_store_drain_during_cut_hold",
            ),
        ),
        "frost_cache_sequences_32": ("Unit Tests H", hierarchy),
        "frost_cache_sequences_64": ("Unit Tests H", hierarchy),
        "x3_wave1_combo": (
            "Unit Tests I",
            (
                "vector_read_l2_prefetch_training_and_age_rearm",
                "vector_prefetch_ddr_top_aperture_clamp",
                "vector_prefetch_stream_ends_with_cached_memory",
                "combo_prefetch_dma_l0store_write_overlap_race",
            ),
        ),
        "cache_dma_peer": (
            "Unit Tests H",
            (
                "test_dma_admit_inval_release_same_line",
                "test_dma_atomic_windows",
                "test_dma_late_reply",
            ),
        ),
    }
    for name, (expected_shard, cases) in suites.items():
        owners = [
            (row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
            for row in job_matrix(coverage_only=toggle)["include"]
            if name in registry_tests(row)
        ]
        assert owners == [("bram", expected_shard, ["bram"])], name
        assert TEST_REGISTRY[name].required_cases == cases


@pytest.mark.parametrize("toggle", [False, True])
def test_peripheral_unit_owners(toggle: bool) -> None:
    """Keep each direct peripheral bench in one covered BRAM job."""
    cases = {
        "dma_test_engine_axi": "dma_axi_transfers",
        "imsic_decode": "registered_stores",
        "imsic_decode_limits": "registered_stores",
        "jtag_tap": "tap_scans",
        "uart_tx": "transmit_frames",
        "uart_tx_min": "transmit_frames",
    }
    owners = [
        (name, row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        for name in registry_tests(row)
        if name in cases
    ]
    assert sorted(owners) == [
        (name, "bram", "Unit Tests H", ["bram"]) for name in sorted(cases)
    ]
    for name, case in cases.items():
        assert TEST_REGISTRY[name].app_name is None
        assert TEST_REGISTRY[name].required_cases == (case,)


@pytest.mark.parametrize("toggle", [False, True])
def test_vec_fp_v512_owners(toggle: bool) -> None:
    """Keep a covered check of each 512-bit read schedule in both matrices."""
    cases = {
        "vec_fp_roll_stall_v512",
        "vec_fp_refill_identity_v512",
        "vec_dot_fp_panels_v512",
        "vec_bf16_stream_short_v512",
    }
    owners = [
        (name, row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
        for row in job_matrix(coverage_only=toggle)["include"]
        for name in registry_tests(row)
        if name in cases
    ]
    assert sorted(owners) == [
        (name, "bram", "Unit Tests H", ["bram"]) for name in sorted(cases)
    ]
    for name in cases:
        assert "-GVLEN=512" in TEST_REGISTRY[name].verilator_extra_args
        assert TEST_REGISTRY[name].required_cases
    assert (
        "-GLANES=2" in TEST_REGISTRY["vec_bf16_stream_short_v512"].verilator_extra_args
    )


@pytest.mark.parametrize("toggle", [False, True])
def test_dot_fp_owners(toggle: bool) -> None:
    """Cover port sharing alone and with ordinary FP read-ahead plus BF16."""
    cases = (
        "directed_conflicts",
        "mixed_panels",
        "partial_panels",
        "dependency_event",
        "trap_behind_blocked_write",
        "write_limit",
        "join_times",
        "random_programs",
        "late_z_bypass_unit_chains",
    )
    for name, rolling_and_bf16 in (("vec_dot_fp_pair", 0), ("vec_dot_fp_all", 1)):
        owners = [
            (row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
            for row in job_matrix(coverage_only=toggle)["include"]
            if name in registry_tests(row)
        ]
        assert owners == [("bram", "Unit Tests J", ["bram"])], name
        config = TEST_REGISTRY[name]
        required = (*cases, "three_options") if rolling_and_bf16 else cases
        assert config.required_cases == required, name
        sharing = "-DFROST_DOT_FP_PAIR" if rolling_and_bf16 else "-GDOT_FP_PAIR"
        switches = {
            sharing: 1,
            "-DFROST_VEC_FP_ROLLING": rolling_and_bf16,
            "-DFROST_ZFBFMIN": rolling_and_bf16,
            "-DFROST_VECTOR_ZVFBFMIN": rolling_and_bf16,
            "-DFROST_VECTOR_ZVFBFWMA": rolling_and_bf16,
            "-DFROST_VECTOR_BF16_ROLLING": 0,
        }
        args = config.verilator_extra_args
        for switch, value in switches.items():
            assert [arg for arg in args if arg.startswith(f"{switch}=")] == [
                f"{switch}={value}"
            ], (name, switch)
        assert not any(arg.startswith("-GFP_ROLLING=") for arg in args)
        bf16_test = "1" if rolling_and_bf16 else None
        assert dict(config.extra_env).get("FROST_TEST_BF16") == bf16_test, name


def test_aperture_sweep_owners() -> None:
    """Preserve regular and opt-in indices, including coverage and startup settings."""
    ordinary = ci_verilator.aperture_matrix()["include"]
    opted_in = ci_verilator.aperture_matrix(sweep=True)["include"]
    assert opted_in[: len(ordinary)] == ordinary
    assert [(r["capacity_gib"], r["shard"]["name"]) for r in ordinary] == [
        (gib, shard)
        for gib in (1, 64, 128)
        for shard in ("Bare access", "Translation and fetch", "DMA", "NIC")
    ] + [(gib, "Unit boundaries") for gib in (1, 64, 128)]
    added = opted_in[len(ordinary) :]
    assert [(r["capacity_gib"], r["shard"]["name"]) for r in added] == [
        (gib, shard)
        for pair in (
            ("Bare access and DMA", "Translated fetch and NIC"),
            ("Fault, translation and packet", "Unit boundaries"),
        )
        for gib in (2, 4, 8, 16, 32)
        for shard in pair
    ]
    for row in added:
        assert all(name.endswith(f"_{row['capacity_gib']}g") for name in row["tests"])
        assert row["shard"]["coverage"] == []
        assert row["shard"]["workers"] == 1
    for row in opted_in:
        for name in row["tests"]:
            if name.startswith("dma_test_engine_wide"):
                assert TEST_REGISTRY[name].required_cases == (
                    "test_wide_copy_status_and_range",
                )


@pytest.mark.parametrize(
    "capacity, exponent", [(2, 31), (4, 32), (8, 33), (16, 34), (32, 35)]
)
@pytest.mark.parametrize(
    "app, mac_clocks, extra_flags",
    [
        ("pa_width_test", False, ["-DFROST_PA_CHECK_BOUNDARY"]),
        ("pa_vm_fetch_test", False, []),
        ("pa_dma_test", False, []),
        ("pa_nic_mmio_test", True, []),
        ("pma_fault_test", True, []),
        ("vm_test", False, []),
        ("pa_nic_packet_test", True, []),
    ],
)
def test_aperture_sweep_configuration(
    capacity: int, exponent: int, app: str, mac_clocks: bool, extra_flags: list[str]
) -> None:
    """Check the firmware exponent against the sparse DDR elaboration for each app."""
    cfg = TEST_REGISTRY[f"{app}_{capacity}g"]
    assert not cfg.include_in_pytest
    assert cfg.app_name == app
    assert cfg.required_cases == ("test_real_program",)
    assert cfg.rerun_after_reset
    assert cfg.nic_mac_clocks == mac_clocks
    capacity_flag = f"-DFROST_DDR_CAPACITY_LOG2_BYTES={exponent}"
    assert cfg.verilator_extra_args == (
        "-DFROST_WIDE_DDR_TEST",
        capacity_flag,
        *(("+define+FROST_RVY_EXTERNAL_TAGS=1",) if exponent > 31 else ()),
        "--assert",
    )
    env = dict(cfg.extra_env)
    assert env["EXTRA_CFLAGS"].split() == [capacity_flag, *extra_flags]
    assert (env.get("FROST_RVY_EXTERNAL_TAGS") == "1") == (exponent > 31)


def test_rvfi_platform_uses_external_tags_for_real_and_injected_instructions() -> None:
    """The RVFI fixture stores tags alongside data for both instruction sources."""
    for name in (
        "rvfi_dii",
        "rvfi_memory",
        "rvfi_memory_l1i32",
        "presenter_mixed_page_word1",
    ):
        cfg = TEST_REGISTRY[name]
        assert "+define+FROST_RVY_EXTERNAL_TAGS=1" in cfg.verilator_extra_args
        if cfg.app_name:
            assert dict(cfg.extra_env)["FROST_RVY_EXTERNAL_TAGS"] == "1"


def test_physical_limit_prefetch_keeps_its_end_of_ddr_instruction_page() -> None:
    """Match the simulator and firmware tag layout at the DDR boundary."""
    for key in (
        "fetch_prefetch_physical_limit_carry",
        "fetch_prefetch_physical_limit_carry_4g",
    ):
        cfg = TEST_REGISTRY[key]
        assert "+define+FROST_RVY_EXTERNAL_TAGS=1" in cfg.verilator_extra_args
        assert dict(cfg.extra_env)["FROST_RVY_EXTERNAL_TAGS"] == "1"


def test_required_jobs_and_slow_owners() -> None:
    """Audit all marked nodes before narrowing discovery to workflow files."""
    jobs = workflow_jobs()
    required = jobs["test-required"]
    assert Counter(required["strategy"]["matrix"]["group"]) == Counter(
        ["negative", "reference", "controls", "dependencies", "bridge"]
    )
    assert required["env"]["FROST_RVV_TESTS_RTL"] == "1"
    fetches = [
        step
        for step in required["steps"]
        if step.get("uses") == "./.github/actions/submodules"
    ]
    assert len(fetches) == 2
    assert (
        fetches[0]["if"]
        == "matrix.group == 'dependencies' || matrix.group == 'controls'"
    )
    assert fetches[0]["with"]["recursive"] == "sw/apps/riscv_tests/riscv-tests"
    assert fetches[1]["if"] == "matrix.group == 'dependencies'"
    assert set(fetches[1]["with"]["paths"].split()) == {
        "sw/apps/coremark/coremark",
        "sw/apps/coremark_pro/coremark-pro",
        "sw/apps/arch_test/riscv-arch-test",
    }
    assert any(
        'ci_required.py "${{ matrix.group }}"' in s.get("run", "")
        for s in required["steps"]
    )
    assert any("npm test" in s.get("run", "") for s in required["steps"])
    assert any(
        "ci_required.py kernel" in s.get("run", "")
        for s in jobs["build-frost-linux-mmu"]["steps"]
    )
    assert len(NEGATIVE_PROBES) == 6
    assert len(GROUPS["negative"]) == len(set(GROUPS["negative"])) == 19
    # Discover independently of the workflow path lists, including class markers.
    status, collected, output = _collect_pytest_nodes(
        ["tests", "fpga/ooc/tests", "-m", "slow or cocotb"], os.environ.copy()
    )
    assert status == 0, output
    nodes = set(collected)
    explicit = {
        node
        for group in ("negative", "reference", "controls")
        for node in GROUPS[group]
    }
    assert explicit <= nodes
    cli = {
        "tests/test_arch_compliance.py::TestArchCompliance::test_arch_compliance": "test-arch-compliance",
        "tests/test_riscv_tests.py::TestRiscvTests::test_riscv_isa_suite": "test-riscv-tests",
        "tests/test_riscv_tests.py::TestRiscvBenchmarks::test_riscv_benchmark": "test-riscv-benchmarks",
        "tests/test_riscv_torture.py::TestRiscvTorture::test_riscv_torture": "test-riscv-torture",
        "tests/test_testrig.py::test_testrig_saved_traces": "test-testrig",
        "tests/test_run_cocotb.py::TestRealPrograms::test_real_program": "test-verilator",
        "tests/test_run_cocotb.py::TestUnitTests::test_unit": "test-verilator",
    }
    assert set(cli.values()) <= jobs.keys()
    local = {
        # Build a test module and boot the pinned RISC-V kernel in QEMU.
        "tests/test_frost_memerr_driver.py::test_refused_reads_under_linux",
        "tests/test_frost_memerr_driver.py::test_scrub_recovers_from_amo_access_fault",
        # CI compares the checked portable binary. Save/restore requires a
        # second SAVABLE build and a fourth live CoreMark run.
        "tests/test_native_sim.py::test_native_exactness_and_checkpoints",
        # Seeded DDR parity replays two live CoreMark profiles locally.
        "tests/test_native_sim.py::test_seeded_ddr_coremark_parity",
        # Manual runtime qualification requires the opt-in toolchain image.
        "tests/test_verilator_runtime.py::test_live_runtime",
        # Developer smoke subset of the generated vector campaign.
        "tests/test_riscv_vector_tests.py::test_rtl_sample",
        # Home lookup calibration requires FROST_LOOKUP_CALIBRATION_REV.
        "tests/test_capture_home_lookup.py::test_home_lookup_calibration",
        # CI proves the production pairs. Local runs inject one LUT or CE fault.
        "tests/test_prim_twins.py::test_primitive_pin_fault",
        # One-hart QEMU guests boot from a locally built Buildroot image.
        "tests/test_linux_stress.py::test_stress_counter_window",
        "tests/test_linux_stress.py::test_stress_counters_exec",
        "tests/test_linux_stress.py::test_unavailable_counters",
        "tests/test_linux_stress.py::test_stress_vector_first_use_restore",
        # The local pytest wrapper covers the three named manual cpu-pmap builds.
        "tests/test_pmap.py::test_cpu_top_pmap",
        # Probe page filter mutations, run by name against the filter proofs.
        "tests/test_coherence_l1d_page_filter_mutations.py::test_page_filter_rejects_planted_bug",
    }
    assert {node.partition("[")[0] for node in nodes - explicit} == cli.keys() | local


@pytest.mark.parametrize("change", ["drop", "double"])
def test_capture_selection_control(change: str, ordinary_owners: Counter[str]) -> None:
    """Reject a missing or a double-selected capture with its specific key."""
    jobs = workflow_jobs()
    rows = jobs["test-service-captures"]["strategy"]["matrix"]["include"]
    key = "copy_pair_main_steady"
    (row,) = (row for row in rows if row["case"] == key)
    if change == "drop":
        rows.remove(row)
        expected = f"missing {{{key!r}: 1}}, extra {{}}"
    else:
        rows.append(row)
        expected = f"missing {{}}, extra {{{key!r}: 1}}"
    with pytest.raises(AssertionError, match=re.escape(expected)):
        _assert_registry_owners(jobs, ordinary_owners)


def test_axi_four_state_checks_are_required() -> None:
    """Install Icarus and pytest before running all four-state traces."""
    job = workflow_jobs()["test-axi-four-state"]
    assert job["needs"] == ["gate"]
    assert not job.get("continue-on-error")
    steps = job["steps"]
    packages = {"iverilog", "python3-pytest"}
    (install,) = (
        s
        for s in steps
        if any(
            line.lstrip().startswith("sudo apt-get install ")
            and packages.issubset(shlex.split(line, comments=True))
            for line in s.get("run", "").splitlines()
        )
    )
    (run,) = (
        s
        for s in steps
        if s.get("run") == "/usr/bin/python3 tests/ci_required.py axi-four-state"
    )
    assert steps.index(install) < steps.index(run)
    for step in (install, run):
        assert not step.get("if") and not step.get("continue-on-error")
    nodes = [
        f"tests/test_axi_checker_negative.py::test_axi_monitor[{case.name}]"
        for suite in AXI_MONITOR_SUITES
        if suite.four_state
        for case in suite.cases
    ]
    assert len(nodes) == 8
    assert Counter(GROUPS["axi-four-state"]) == Counter(nodes)


def test_benchmark_checks_are_required() -> None:
    """Require every collected Spike benchmark check in the dependencies job."""
    path = "tests/test_riscv_benchmark_checks.py"
    status, collected, output = _collect_pytest_nodes([path], os.environ.copy())
    assert status == 0, output
    assert Counter(
        node for node in GROUPS["dependencies"] if node.startswith(f"{path}::")
    ) == Counter(collected)


@pytest.mark.parametrize(
    "outcome", ["pass", "fail", "skipped", "cancelled", "todo", "empty"]
)
def test_node_summary_requires_all_passes(tmp_path: Path, outcome: str) -> None:
    """Run the CI shell check against a successful process with partial TAP output."""
    steps = workflow_jobs()["test-required"]["steps"]
    command = next(s["run"] for s in steps if "npm test" in s.get("run", ""))
    script = shlex.split(command)[-1].replace("/tmp/node-tests.log", "node-tests.log")
    (tmp_path / "tools/vscode-frost").mkdir(parents=True)
    summary = [f"# pass {int(outcome != 'empty')}"]
    for key in ("fail", "skipped", "cancelled", "todo"):
        summary.append(f"# {key} {int(outcome == key)}")
    stub = 'npm() { if [ "$1" = test ]; then echo "$TAP"; fi; }\n'
    status = subprocess.run(
        ["bash", "-ec", stub + script],
        cwd=tmp_path,
        env={**os.environ, "TAP": "\n".join(summary)},
    ).returncode
    assert (status == 0) == (outcome == "pass")


def _extended_cases() -> list[str]:
    return [
        key
        for row in ci_verilator.extended_job_matrix()["include"]
        for key in row["cases"].split()
    ]


@pytest.mark.parametrize(
    "shard,key",
    [
        ("fence", "fence_speed_slow"),
        ("vec-bringup-short-v128", "vec_smoke_v128"),
    ],
)
@pytest.mark.parametrize("fault", ["drop", "double", "typo"])
def test_extended_owner_count_rejects_bad_selection(
    monkeypatch: pytest.MonkeyPatch,
    ordinary_owners: Counter[str],
    shard: str,
    key: str,
    fault: str,
) -> None:
    """Preserve the real row metadata and another key while corrupting one name."""
    jobs = workflow_jobs()
    _assert_registry_owners(jobs, ordinary_owners)
    matrix = deepcopy(ci_verilator.extended_job_matrix())
    (row,) = (row for row in matrix["include"] if row["shard"] == shard)
    names = row["cases"].split()
    assert len(names) > 1 and names.count(key) == 1
    names.remove(key)
    missing = {key: 1}
    extra: dict[str, int] = {}
    if fault == "double":
        names.extend((key, key))
        missing = {}
        extra = {key: 1}
    elif fault == "typo":
        names.append(f"{key}_typo")
        extra = {f"{key}_typo": 1}
    row["cases"] = " ".join(names)
    monkeypatch.setattr(ci_verilator, "extended_job_matrix", lambda: matrix)
    with pytest.raises(
        AssertionError, match=re.escape(f"missing {missing}, extra {extra}")
    ):
        _assert_registry_owners(jobs, ordinary_owners)


@pytest.mark.parametrize("fault", ["drop", "move"])
def test_aperture_owner_fault(
    monkeypatch: pytest.MonkeyPatch, ordinary_owners: Counter[str], fault: str
) -> None:
    """Check individual names and the full row identity of intentional repeats."""
    matrix = deepcopy(ci_verilator.aperture_matrix(sweep=True))
    key = "pma_fault_test_2g" if fault == "drop" else "frost_cache"
    (row,) = (row for row in matrix["include"] if key in row["tests"])
    row["tests"].remove(key)
    if fault == "move":
        matrix["include"][0]["tests"].append(key)
        diagnostic = "misplaced aperture repeats .*frost_cache"
    else:
        diagnostic = re.escape(f"missing {{{key!r}: 1}}, extra {{}}")
    monkeypatch.setattr(ci_verilator, "aperture_matrix", lambda *, sweep: matrix)
    with pytest.raises(AssertionError, match=diagnostic):
        _assert_registry_owners(workflow_jobs(), ordinary_owners)


def test_local_dispositions(
    monkeypatch: pytest.MonkeyPatch, ordinary_owners: Counter[str]
) -> None:
    """Reject uncollected additions, stale locals, blank reasons and live CI owners."""
    jobs = workflow_jobs()
    monkeypatch.setitem(
        TEST_REGISTRY,
        "orphan",
        replace(TEST_REGISTRY["hello_world"], include_in_pytest=False),
    )
    with pytest.raises(AssertionError, match="missing .*'orphan': 1"):
        _assert_registry_owners(jobs, ordinary_owners)
    monkeypatch.delitem(TEST_REGISTRY, "orphan")
    with monkeypatch.context() as patch:
        patch.delitem(TEST_REGISTRY, "tick_torture")
        with pytest.raises(AssertionError, match="extra .*'tick_torture': 1"):
            _assert_registry_owners(jobs, ordinary_owners)
    with monkeypatch.context() as patch:
        patch.setitem(LOCAL_ONLY, "tick_torture", " ")
        with pytest.raises(AssertionError, match="missing local reason"):
            _assert_registry_owners(jobs, ordinary_owners)
    monkeypatch.setitem(LOCAL_ONLY, "hello_world", "Intentional conflict")
    with pytest.raises(AssertionError, match="CI and local owners.*hello_world"):
        _assert_registry_owners(jobs, ordinary_owners)


@pytest.mark.parametrize("fault", ["gate", "matrix", "step", "selector", "weekly"])
def test_disconnected_consumer(fault: str, ordinary_owners: Counter[str]) -> None:
    """A matrix with all expected keys still needs an enabled consumer."""
    jobs = workflow_jobs()
    job = jobs["test-cocotb-extended"]
    if fault == "gate":
        job["if"] = "${{ false }}"
    elif fault == "matrix":
        job["strategy"]["matrix"] = (
            "${{ fromJSON(needs.build-docker.outputs.verilator_matrix) }}"
        )
    elif fault == "step":
        _run_step(job, "Run the selected Cocotb cases")["if"] = "${{ false }}"
    else:
        selector = next(
            s for s in jobs["build-docker"]["steps"] if s.get("id") == "extended-cocotb"
        )
        if fault == "weekly":
            selector["if"] = selector["if"].replace("'schedule'", "'push'")
        else:
            selector["run"] = selector["run"].replace(" --extended", "")
    with pytest.raises(
        AssertionError,
        match="test-cocotb-extended|Run the selected Cocotb cases|--extended",
    ):
        _assert_registry_owners(jobs, ordinary_owners)


def test_extended_cocotb_job() -> None:
    """Verify the effective memory tier, firmware, filters and XML contracts."""
    riscv_tests = "sw/apps/riscv_tests/riscv-tests"
    job = workflow_jobs()["test-cocotb-extended"]
    assert job["strategy"]["max-parallel"] == 8
    assert job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
    assert job["env"]["FROST_SKIP_SUBMODULE_INIT"] == "1"
    assert job["env"]["FROST_VERILATOR_THREADS"] == "1"
    assert job["env"]["FROST_STARTUP_SWEEP"] == job["env"]["FROST_COVERAGE"] == "0"
    (fetch,) = (
        s for s in job["steps"] if s.get("uses") == "./.github/actions/submodules"
    )
    assert fetch["if"] == f"matrix.submodules == '{riscv_tests}'"
    assert fetch["with"] == {"recursive": riscv_tests}
    rows = [
        *ci_verilator.extended_job_matrix()["include"],
        *ci_verilator.weekly_job_matrix()["include"],
    ]
    assert len({row["shard"] for row in rows}) == len(rows)
    for row in rows:
        keys = row["cases"].split()
        assert keys and row["cases"] == " ".join(keys)
        vm = row["shard"] in {"x3-vm-ddr", "x3-svnapot-ddr"}
        assert row["submodules"] == (riscv_tests if vm else "")
        assert row["mem_config"] == ("ddr" if vm else "bram")
        for key in keys:
            cfg = TEST_REGISTRY[key]
            env = dict(cfg.extra_env)
            assert not cfg.include_in_pytest
            assert env.get("FROST_COCOTB_MEM_CONFIG", "bram") == row["mem_config"]
            assert cfg.required_cases and len(set(cfg.required_cases)) == len(
                cfg.required_cases
            )
            if cfg.python_test_module == "cocotb_tests.test_real_program":
                assert cfg.required_cases == ("test_real_program",)
                assert "--assert" in cfg.verilator_extra_args
            if "COCOTB_TEST_FILTER" in env:
                assert all(
                    re.search(
                        env["COCOTB_TEST_FILTER"], f"{cfg.python_test_module}.{case}"
                    )
                    for case in cfg.required_cases
                )
            if key in ("vec_smoke_v128", "vec_zvbb_v128"):
                assert env["VLEN"] == "128" and "-GVLEN=128" in cfg.verilator_extra_args
                assert "-GVECTOR=1" in cfg.verilator_extra_args
                assert not cfg.rerun_after_reset
    napot = dict(TEST_REGISTRY["rv64ssvnapot_ddr"].extra_env)
    assert napot["TEST_SRC"] == "riscv-tests/isa/rv64ssvnapot/napot.S"
    assert napot["ENV"] == "p" and napot["FROST_VM_SIGNATURE"] == "napot"
    assert (
        dict(TEST_REGISTRY["vm_retry_test"].extra_env)["FROST_VM_SIGNATURE"] == "retry"
    )
    for width, count in ((32, 18), (55, 4), (56, 3)):
        cfg = TEST_REGISTRY[f"cpu_top_pmap_{width}"]
        assert dict(cfg.extra_env)["FROST_TEST_PA_BITS"] == str(width)
        assert len(cfg.required_cases) == count
    for period in (1300, 3000):
        cfg = TEST_REGISTRY[f"soc_axil_async_{period}"]
        assert dict(cfg.extra_env)["FROST_SOC_AXIL_CPU_PERIOD_PS"] == str(period)
        assert len(cfg.required_cases) == 29
        assert {"aplic_access_shape_write", "aplic_access_shape_read"} <= set(
            cfg.required_cases
        )


def test_vcu118_boot_selection() -> None:
    """Keep the complete reboot alone and all five shorter cases together."""
    jobs = {
        r["shard"]: r["cases"] for r in ci_verilator.extended_job_matrix()["include"]
    }
    assert jobs["vcu118-boot"] == "vcu118_boot_chain"
    assert jobs["vcu118-boot-checks"] == "vcu118_boot_checks"
    reboot = ("opensbi_entry_and_sysreset",)
    checks = (
        "bootrom_spi_first_read/profile=scalar",
        "bootrom_spi_first_read/profile=vector",
        "bootrom_dual_port_margin",
        "fsbl_bad_image/fault=crc",
        "fsbl_bad_image/fault=bounds",
    )
    for name, cases in (("vcu118_boot_chain", reboot), ("vcu118_boot_checks", checks)):
        cfg = TEST_REGISTRY[name]
        assert cfg.required_cases == cases
        pattern = dict(cfg.extra_env)["COCOTB_TEST_FILTER"]
        for case in reboot + checks:
            matched = re.search(pattern, f"{cfg.python_test_module}.{case}")
            assert bool(matched) == (case in cases)


@pytest.mark.parametrize(
    "key",
    [
        "bf16_scalar_boxes",
        "tomasulo_wrapper_sc_checker",
        "fetch_prefetch_physical_limit_carry",
        "fetch_prefetch_physical_limit_carry_4g",
        "test_x3_ue_each_ddr_read",
    ],
)
def test_filtered_xml_selection(key: str) -> None:
    """A replacement descriptor must not inherit the parent module's XML name."""
    cfg = TEST_REGISTRY[key]
    (case,) = cfg.required_cases
    assert dict(cfg.extra_env)["COCOTB_TEST_FILTER"] == f"{case}$"


def test_capture_rows() -> None:
    """Keep a positive bounded timeout and one artifact per service mask."""
    job = workflow_jobs()["test-service-captures"]
    assert job["strategy"]["max-parallel"] == 2
    assert job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
    rows = job["strategy"]["matrix"]["include"]
    assert len({row["case"] for row in rows}) == len(rows)
    for row in rows:
        assert row.keys() == {"case", "timeout_minutes"}
        minutes = row["timeout_minutes"]
        assert type(minutes) is int and 0 < minutes <= 360
        assert TEST_REGISTRY[row["case"]].required_cases == ("test_real_program",)


def test_extended_case_rejects_skipped_result(tmp_path: Path) -> None:
    """A valid report with two passes and one skip cannot cover three programs."""
    from test_run_cocotb import check_simulation_report

    report = tmp_path / "results.xml"
    names = ("node_reuse_random", "node_copy_beside_stream", "zero_twin_beside_stream")
    required = TEST_REGISTRY["coherence_stale_line_misses8"].required_cases
    complete = "".join(f'<testcase name="{name}"/>' for name in names[:2])
    with pytest.raises(RuntimeError, match="valid fresh report"):
        check_simulation_report(report, required)
    report.write_text(
        f'<testsuite>{complete}<testcase name="{names[-1]}"/></testsuite>'
    )
    check_simulation_report(report, required)
    report.write_text(
        f'<testsuite>{complete}<testcase name="{names[-1]}"><skipped/></testcase></testsuite>'
    )
    with pytest.raises(
        RuntimeError, match=r"expected .*zero_twin_beside_stream.*executed"
    ):
        check_simulation_report(report, required)


def test_secondary_tier_and_sweep_workflow_routes() -> None:
    """Secondary Tier-1/2 jobs in ci.yml and weekly Tier-3 sweep jobs wire routes cleanly."""
    import yaml  # type: ignore[import-untyped]

    root = Path(__file__).resolve().parents[1]
    ci_jobs = workflow_jobs()

    # Downstream secondary jobs in ci.yml stay anchored to gate and build-docker.
    plan_job = ci_jobs["plan-configs"]
    assert set(plan_job["needs"]) == {"gate", "build-docker"}
    assert "needs.gate.outputs.full == 'true'" in plan_job["if"]
    plan_step = next(s for s in plan_job["steps"] if s.get("id") == "plan")
    assert "tests/ci_config.py validate" in plan_step["run"]
    assert (
        "tests/ci_sim_plan.py --secondary --image-root /workspace" in plan_step["run"]
    )

    ident = ci_jobs["check-config-identity"]
    assert set(ident["needs"]) == {"build-docker", "gate", "plan-configs"}
    assert ident["permissions"] == {
        "contents": "read",
        "actions": "read",
        "checks": "read",
    }
    assert ident["env"]["FROST_SKIP_SUBMODULE_INIT"] == "1"
    assert "tier1_identity_check == 'true'" in ident["if"]

    sec_builder = ci_jobs["build-sim-models-secondary"]
    assert set(sec_builder["needs"]) == {
        "build-docker",
        "gate",
        "plan-configs",
        "check-config-identity",
    }
    assert sec_builder["permissions"] == {"contents": "read", "actions": "read"}
    assert "tier1_testrig_sim_matrix" in sec_builder["strategy"]["matrix"]
    assert "tier1_sim_matrix" in sec_builder["strategy"]["matrix"]

    t1_verilator = ci_jobs["test-verilator-tier1"]
    assert set(t1_verilator["needs"]) == {
        "build-docker",
        "gate",
        "plan-configs",
        "check-config-identity",
        "build-sim-models-secondary",
    }
    assert t1_verilator["env"]["FROST_CI_PROFILE"] == "${{ matrix.config_profile }}"
    assert t1_verilator["env"]["FROST_SKIP_SUBMODULE_INIT"] == "1"
    assert t1_verilator["strategy"]["max-parallel"] == (
        "${{ github.event_name == 'push' && 6 || 256 }}"
    )
    assert (
        "needs.check-config-identity.outputs.run_programs != 'false'"
        in t1_verilator["if"]
    )

    t1_testrig = ci_jobs["test-testrig-tier1"]
    assert set(t1_testrig["needs"]) == {
        "build-docker",
        "gate",
        "plan-configs",
        "build-sim-models-secondary",
    }
    assert t1_testrig["permissions"] == {"contents": "read", "actions": "read"}
    assert t1_testrig["env"]["FROST_CI_PROFILE"] == "${{ matrix.config_profile }}"
    assert t1_testrig["env"]["FROST_SAIL_CONFIG"] == "${{ matrix.sail_config }}"
    assert t1_testrig["env"]["FROST_SAIL_RISCV_SIM"] == (
        "${{ matrix.sail_sim || 'sail_riscv_sim' }}"
    )
    assert t1_testrig["strategy"]["max-parallel"] == (
        "${{ github.event_name == 'push' && 2 || 256 }}"
    )

    rec = ci_jobs["record-config-identity"]
    assert set(rec["needs"]) == {
        "gate",
        "plan-configs",
        "check-config-identity",
        "test-verilator-tier1",
    }
    assert "github.event_name == 'push'" in rec["if"]
    assert "needs.gate.outputs.no_rtl != 'true'" in rec["if"]
    assert "needs.test-verilator-tier1.result == 'success'" in rec["if"]

    rvy_unit = ci_jobs["test-rvy-unit"]
    assert set(rvy_unit["needs"]) == {"build-docker", "gate", "plan-configs"}
    assert rvy_unit["env"]["FROST_CI_PROFILE"] == "${{ matrix.config_profile }}"
    assert "tier1_unit_matrix != '{}'" in rvy_unit["if"]

    purecap_elab = ci_jobs["test-purecap-elab"]
    assert set(purecap_elab["needs"]) == {"build-docker", "gate", "plan-configs"}
    assert purecap_elab["env"]["FROST_CI_PROFILE"] == "${{ matrix.config_profile }}"
    assert "tier2_matrix != '{}'" in purecap_elab["if"]
    elab_step = _run_step(
        purecap_elab, "Strict SystemVerilog elaboration (yosys-slang)"
    )
    assert elab_step["env"]["TOPLEVEL"] == "${{ matrix.elab_top }}"
    assert elab_step["env"]["SLANG_DEFINES"] == "${{ matrix.slang_defines }}"
    assert "--top" in elab_step["run"] and '"--define=$def"' in elab_step["run"]

    decide_step = _run_step(
        ci_jobs["check-config-identity"],
        "Decide whether Tier 1 DDR programs must run",
    )
    assert '--run-number "$GITHUB_RUN_NUMBER"' in decide_step["run"]

    for name in (
        "test-verilator-tier1",
        "test-testrig-tier1",
        "test-rvy-unit",
        "test-purecap-elab",
    ):
        env_step = _run_step(ci_jobs[name], "Export profile environment")
        assert env_step["env"]["PROFILE_ENV"] == "${{ toJSON(matrix.profile_env) }}"
        assert "tests/ci_config.py write-env" in env_step["run"]

    # Standalone weekly caller and multi-config-sweep reusable workflow.
    weekly = yaml.safe_load(
        (root / ".github/workflows/multi-config-weekly.yml").read_text()
    )
    assert (
        weekly["jobs"]["sweep"]["uses"] == "./.github/workflows/multi-config-sweep.yml"
    )
    assert weekly["jobs"]["sweep"]["permissions"] == {
        "contents": "read",
        "actions": "read",
    }

    sweep = yaml.safe_load(
        (root / ".github/workflows/multi-config-sweep.yml").read_text()
    )
    sweep_jobs = sweep["jobs"]
    assert set(sweep_jobs) == {
        "build-docker",
        "build-sim-models-sweep",
        "test-verilator-tier3",
        "test-pa-width-tier3",
        "test-arch-tier3",
        "test-riscv-tier3",
        "test-testrig-tier3",
        "test-purecap-weekly",
        "coverage-report-tier3",
    }
    for profiled in (
        t1_testrig,
        sweep_jobs["test-testrig-tier3"],
        sweep_jobs["test-purecap-weekly"],
    ):
        commands = "\n".join(step.get("run", "") for step in profiled["steps"])
        assert "python3 tests/ci_testrig.py " in commands
        assert "python3 tests/test_testrig.py " not in commands
    for name in ("test-testrig-tier3", "test-purecap-weekly"):
        assert (
            sweep_jobs[name]["env"]["FROST_SAIL_CONFIG"] == "${{ matrix.sail_config }}"
        )
    sweep_plan = next(
        s for s in sweep_jobs["build-docker"]["steps"] if s.get("id") == "models"
    )
    assert "tests/ci_sim_plan.py --tier3 --image-root /workspace" in sweep_plan["run"]
    for name in (
        "test-verilator-tier3",
        "test-pa-width-tier3",
        "test-arch-tier3",
        "test-riscv-tier3",
        "test-testrig-tier3",
        "test-purecap-weekly",
        "coverage-report-tier3",
    ):
        assert sweep_jobs[name]["env"]["FROST_SKIP_SUBMODULE_INIT"] == "1", name
        assert (
            sweep_jobs[name]["env"]["FROST_CI_PROFILE"]
            == "${{ matrix.config_profile }}"
        ), name
        for step in sweep_jobs[name]["steps"]:
            art_name = step.get("with", {}).get("name", "")
            assert not art_name.startswith("coverage-job-"), (name, art_name)
    for name in (
        "test-verilator-tier3",
        "test-pa-width-tier3",
        "test-arch-tier3",
        "test-riscv-tier3",
        "test-testrig-tier3",
        "test-purecap-weekly",
    ):
        env_step = _run_step(sweep_jobs[name], "Export profile environment")
        assert env_step["env"]["PROFILE_ENV"] == "${{ toJSON(matrix.profile_env) }}"
        assert "tests/ci_config.py write-env" in env_step["run"]
        if name in ("test-arch-tier3", "test-riscv-tier3"):
            assert "--docker-env-file .ci-profile.env" in env_step["run"]
            sim_docker_steps = [
                s
                for s in sweep_jobs[name]["steps"]
                if "-e FROST_SIM_MODELS " in s.get("run", "")
            ]
            assert sim_docker_steps
            assert all(
                "--env-file=.ci-profile.env" in s["run"] for s in sim_docker_steps
            )
    weekly_elab = _run_step(
        sweep_jobs["test-purecap-weekly"],
        "Strict SystemVerilog elaboration (yosys-slang)",
    )
    assert weekly_elab["env"]["TOPLEVEL"] == "${{ matrix.elab_top }}"
    assert weekly_elab["env"]["SLANG_DEFINES"] == "${{ matrix.slang_defines }}"
    assert "--top" in weekly_elab["run"] and '"--define=$def"' in weekly_elab["run"]
    cov_report = sweep_jobs["coverage-report-tier3"]
    dl = next(
        s
        for s in cov_report["steps"]
        if s.get("uses", "").startswith("actions/download-artifact@")
        and "pattern" in s.get("with", {})
    )
    assert dl["with"]["pattern"] == "coverage-tier3-${{ matrix.config_profile }}-*"


@pytest.mark.parametrize("toggle", [False, True])
def test_bf16_default_program_coverage(toggle: bool) -> None:
    """Run the default RTL and firmware together, preserving both memory tiers."""
    name = "vec_bf16_test_absent_v256"
    owners = sorted(
        (row["mem_config"], row["shard"]["name"])
        for row in job_matrix(coverage_only=toggle)["include"]
        if name in registry_tests(row)
    )
    job = "Real Programs (Vector programs, BF16)"
    assert owners == ([("bram", job)] if toggle else [("bram", job), ("ddr", job)])
    config = TEST_REGISTRY[name]
    assert config.verilator_extra_args == ("-GVECTOR=1", "-GVLEN=256", "--assert")
    assert dict(config.extra_env)["EXTRA_CFLAGS"] == "-DBF_VECTOR=1"


@pytest.mark.parametrize("toggle", [False, True])
def test_bf16_default_on_unit_coverage(toggle: bool) -> None:
    """Keep default-on scalar and vector BF16 unit benches in covered BRAM shards."""
    expected = {
        "bf16_scalar_boxes": [("bram", "Unit Tests C")],
        "vec_bf16_mac": [("bram", "Unit Tests H")],
        "vec_bf16_widths": [("bram", "Unit Tests H")],
    }
    owners: dict[str, list[tuple[str, str]]] = {case: [] for case in expected}
    for row in job_matrix(coverage_only=toggle)["include"]:
        shard = row["shard"]
        if not shard["name"].startswith("Unit Tests"):
            continue
        for case in expected.keys() & set(registry_tests(row)):
            assert row["mem_config"] in shard["coverage"]
            owners[case].append((row["mem_config"], shard["name"]))
    assert owners == expected
    for case in expected:
        cfg = TEST_REGISTRY[case]
        assert "--assert" in cfg.verilator_extra_args, case
        assert not any(
            arg.startswith(
                (
                    "-DFROST_ZFBFMIN",
                    "-DFROST_VECTOR_ZVFBFMIN",
                    "-DFROST_VECTOR_ZVFBFWMA",
                    "-DFROST_VECTOR_BF16_ROLLING",
                )
            )
            for arg in cfg.verilator_extra_args
        ), (case, cfg.verilator_extra_args)
