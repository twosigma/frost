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
from ci_verilator import aperture_matrix, job_matrix
from test_axi_checker_negative import SUITES as AXI_MONITOR_SUITES
from test_run_cocotb import TEST_REGISTRY


# Configurations that stay local unless assigned to a dedicated manual job.
# Enumerate bases and widths so new variants need an explicit owner.
LOCAL = {
    "Vector firmware emulation with a full OpenSBI boot": [
        "opensbi_smoke_vector_v256",
    ],
    "Directed CPU physical address limits and cross-tier fetch": [
        "cpu_top_fetch_dirty_span",
        "cpu_top_pmap_32",
        "cpu_top_pmap_55",
        "cpu_top_pmap_56",
        "platform_fetch_tier_span",
    ],
    "Full-visibility fetch probes at intermediate DDR capacities": [
        "fetch_prefetch_physical_limit_carry",
        "fetch_prefetch_physical_limit_carry_4g",
    ],
    "VCU118 flash boot and SRAM write-order checks": [
        "vcu118_boot_chain",
        "vcu118_boot_sram",
        "vcu118_boot_sram_async",
    ],
    "Directed L1D write overlap and cancellation races": [
        "coherence_l1d_overlap_races",
    ],
    "Directed X3 cached-memory profile checks with coherent DMA": [
        "rva23_cached_memory"
    ],
    "Every DMA delay and vector order for L0-updating cached stores": [
        "l0_cached_store_race",
        "l0_cached_store_vector",
    ],
    "Directed X3 DDR translation, retry and pointer masking": [
        "rv64ssvnapot_ddr",
        "vm_retry_test",
    ],
    "Long board-scale benchmarks and stress sweeps": """
        amo_irq_torture amo_irq_torture_jitter copy_pair_main_chases
        copy_pair_main_dma_cont copy_pair_main_dma_periodic copy_pair_main_pairs
        copy_pair_main_steady copy_pair_main_strides ddr_mlp_test_full_cache
        dram_timing_main_banks dram_timing_main_chases dram_timing_main_refresh
        dram_timing_main_rows full_line_test_board l2_capacity_chase
        mmu_reach mmu_resident node_reuse_dup_test node_reuse_test_board
        store_fill_bench_board tick_torture
    """.split(),
    "Synthetic DDR responses for the ECC demand-read diagnostic": [
        "test_x3_ue_each_ddr_read",
    ],
    "Performance instrumentation, parameter sweeps and debug reproducers": """
        dma_envelope_lock3 dma_envelope_lock3_big_l2 dma_envelope_lock3_mem30
        dma_envelope_lock4 dma_envelope_lock6 dma_envelope_lock8 dma_test_engine_wide
        exec_latency_probe exec_latency_short
        mem_divergence_probe tomasulo_wrapper_sc_checker window_skip_repro_fetch_fuzz
    """.split(),
    "Additional asynchronous debug, reset and clock-ratio experiments": """
        debug_conformance_async debug_fence_async frost_async_reset soc_async_reset
        soc_axil_async_1300 soc_axil_async_3000
    """.split(),
    "Reset with the full cache initialization walk and external DMA visibility": [
        "frost_reset_release_hw_init",
        "platform_dma_reset_async_hw_init",
        "platform_ext_dma_b_visibility",
        "sysreset_test_hw_init",
    ],
    "Legacy directed benches, covered by ISA and real programs": [
        "compressed",
        "directed_atomics",
    ],
    "Periodic greeting with a shortened timer interval": ["hello_world_period"],
    "Intermediate PA capacities between CI boundary points": [
        f"{base}_{width}g"
        for base in (
            "dma_test_engine_wide",
            "pa_nic_packet_test",
            "pma_fault_test",
            "vm_test",
        )
        for width in (2, 4, 8, 16, 32)
    ],
    "Additional widths of VLEN 256 program checks": [
        f"vec_{base}_test_v{width}"
        for base in """alloc_fault arith csr_order device_shield ff fp index integer
            mem_reserved_forms mem_source_eew mem order page_reuse segment source_eew
            state stride uncached_grant uncached vsetvl vstart_irq vstart_reload
            vtype_handoff""".split()
        for width in (128, 512)
    ],
    "Draft packed dot instructions with default and disabled decode": [
        "vec_dot4_v128",
        "vec_dot4_v256",
        "vec_dot4_v512",
        "vec_dot4_disabled_v256",
    ],
    "Vector bring-up, performance and unsplit crypto cases": [
        "vec_crypto_exec_test_v512",
        "vec_crypto_irq_gate_v256",
        *(
            f"vec_{base}_v{width}"
            for base in "crypto_irq_test crypto dot_fp dot_int ldst_ddr ldst smoke stream_bench string zvbb".split()
            for width in (128, 256, 512)
        ),
    ],
    "Directed vector result contention and recovery": [
        "vec_cfg_recovery_test",
        *(
            f"vec_crypto_irq_test_v{width}_grant_{op}"
            for width in (128, 256, 512)
            for op in ("vsha2ms", "vsha2ch", "vsha2cl", "vghsh")
        ),
    ],
    "Vector store retry with dedicated cache geometries": [
        "coherence_cluster_vector_retry",
        "coherence_cluster_vector_retry_link1",
        "cpu_top_vector_store_retry",
        "cpu_top_vector_store_retry_link1",
    ],
}


def _assert_registry_owners(jobs: dict[str, Any]) -> None:
    """Each registry key has a CI owner or an explicit local reason."""
    ordinary = [
        name
        for row in expand_matrix(job_matrix(coverage_only=False))
        if row["mem_config"] == "bram"
        for name in registry_tests(row)
    ]
    boundary = [
        name for row in aperture_matrix(sweep=True)["include"] for name in row["tests"]
    ]
    overlap = {
        "frost_cache",
        "frost_cache_dma",
        "frost_cache_wide_addr",
        "line_port_axi_bridge_1g",
        "line_port_axi_bridge_wide",
        "line_port_axi_bridge_128g",
    }
    assert set(ordinary) & set(boundary) == overlap
    assert "test-testrig" in jobs
    capture_job = jobs["test-service-captures"]
    rows = expand_matrix(capture_job["strategy"]["matrix"])
    captures = [row["case"] for row in rows]
    capture_keys = {
        key
        for key, config in TEST_REGISTRY.items()
        if ("FROST_CAPTURE_SERVICE_CHECK", "1") in config.extra_env
    }
    local = [
        key for group in LOCAL.values() for key in group if key not in capture_keys
    ]
    assert capture_job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
    assert all(row["timeout_minutes"] > 0 for row in rows)
    (capture_step,) = (
        step
        for step in capture_job["steps"]
        if step.get("name") == "Run and validate the capture"
    )
    assert capture_step["env"]["CASE"] == "${{ matrix.case }}"
    assert 'cocotb "$CASE"' in capture_step["run"]
    assert '--service-case "$CASE" --check-gates' in capture_step["run"]
    assert capture_job["strategy"]["max-parallel"] == 2
    owners = Counter(
        [
            *ordinary,
            *boundary,
            *captures,
            "rvfi_dii",
            *_extended_cases(),
            *NEGATIVE_PROBES,
            *local,
        ]
    )
    expected = Counter(TEST_REGISTRY.keys()) + Counter(overlap)
    assert owners == expected, (
        f"missing {dict(expected - owners)}, extra {dict(owners - expected)}"
    )


def test_registry_owners() -> None:
    """Each registry key has a CI owner or an explicit local reason."""
    _assert_registry_owners(workflow_jobs())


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
    """Require one covered BRAM owner per sequencer suite in both modes."""
    hierarchy = (
        "test_cluster_prefetch_reorder",
        "test_maintenance_last_fill",
        "test_hart_dirty_eviction",
        "test_dma_line_hold",
    )
    suites = {
        "frost_cache_sequences_32": hierarchy,
        "frost_cache_sequences_64": hierarchy,
        "cache_dma_peer": (
            "test_dma_admit_inval_release_same_line",
            "test_dma_atomic_windows",
            "test_dma_late_reply",
        ),
    }
    for name, cases in suites.items():
        owners = [
            (row["mem_config"], row["shard"]["name"], row["shard"]["coverage"])
            for row in job_matrix(coverage_only=toggle)["include"]
            if name in registry_tests(row)
        ]
        assert owners == [("bram", "Unit Tests H", ["bram"])], name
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


def test_aperture_sweep_owners() -> None:
    """Require each intermediate CPU, fetch, DMA and NIC case exactly once."""
    job = workflow_jobs()["test-pa-width"]
    assert job["strategy"]["matrix"] == (
        "${{ fromJSON(needs.build-docker.outputs.pa_width_matrix) }}"
    )
    run = next(
        step for step in job["steps"] if step.get("name") == "Run aperture checks"
    )
    assert run["env"]["FROST_COCOTB_MEM_CONFIG"] == "bram"
    assert run["env"]["PA_TESTS"] == "${{ join(matrix.tests, ' ') }}"
    ordinary = aperture_matrix()["include"]
    opted_in = aperture_matrix(sweep=True)["include"]
    assert {row["capacity_gib"] for row in ordinary} == {1, 64, 128}
    assert opted_in[: len(ordinary)] == ordinary  # Coverage indices stay stable.
    added = opted_in[len(ordinary) :]
    expected = Counter(
        f"{program}_{capacity}g"
        for capacity in (2, 4, 8, 16, 32)
        for program in (
            "pa_width_test",
            "pa_vm_fetch_test",
            "pa_dma_test",
            "pa_nic_mmio_test",
        )
    )
    actual = Counter(name for row in added for name in row["tests"])
    assert actual == expected, (
        f"missing {expected - actual}, unexpected {actual - expected}"
    )
    assert not expected.keys() & {name for row in ordinary for name in row["tests"]}
    assert len(
        {(row["capacity_gib"], row["shard"]["name"]) for row in opted_in}
    ) == len(opted_in)
    for row in added:
        assert len(row["tests"]) == 2
        assert all(name.endswith(f"_{row['capacity_gib']}g") for name in row["tests"])
        assert (
            sum(
                name.startswith(("pa_width_test_", "pa_vm_fetch_test_"))
                for name in row["tests"]
            )
            == 1
        )
        assert not row["shard"]["coverage"]
        assert row["shard"]["workers"] == 1
        assert row["shard"]["timeout_minutes"] == 45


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
    ],
)
def test_aperture_sweep_configuration(
    capacity: int, exponent: int, app: str, mac_clocks: bool, extra_flags: list[str]
) -> None:
    """Check the firmware exponent against the sparse DDR elaboration for each app."""
    cfg = TEST_REGISTRY[f"{app}_{capacity}g"]
    assert cfg.app_name == app
    assert cfg.required_cases == ("test_real_program",)
    assert cfg.rerun_after_reset
    assert cfg.nic_mac_clocks == mac_clocks
    capacity_flag = f"-DFROST_DDR_CAPACITY_LOG2_BYTES={exponent}"
    assert cfg.verilator_extra_args == (
        "-DFROST_WIDE_DDR_TEST",
        capacity_flag,
        "--assert",
    )
    assert dict(cfg.extra_env)["EXTRA_CFLAGS"].split() == [capacity_flag, *extra_flags]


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
        ["tests", "-m", "slow or cocotb"], os.environ.copy()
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
        # Builds the scrub test module and boots the pinned RISC-V kernel in QEMU.
        "tests/test_frost_memerr_driver.py::test_scrub_recovers_from_amo_access_fault",
        # CI compares the checked portable binary. Save/restore requires a
        # second SAVABLE build and a fourth live CoreMark run.
        "tests/test_native_sim.py::test_native_exactness_and_checkpoints",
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
        # Opt-in cpu_top Sv39 physical address map matrix (32-, 55- and 56-bit).
        "tests/test_pmap.py::test_cpu_top_pmap",
    }
    assert {node.partition("[")[0] for node in nodes - explicit} == cli.keys() | local


@pytest.mark.parametrize("change", ["drop", "double"])
def test_capture_selection_control(change: str) -> None:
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
        _assert_registry_owners(jobs)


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
    "double",
    [pytest.param(False, id="dropped"), pytest.param(True, id="doubled")],
)
def test_extended_owner_count_rejects_bad_selection(
    monkeypatch: pytest.MonkeyPatch, double: bool
) -> None:
    """Dropping or repeating a case must break the ownership audit."""
    import re

    keys = _extended_cases()
    name = "coherence_stale_line_misses8"
    assert keys.count(name) == 1
    if double:
        keys.append(name)
        expected = f"missing {{}}, extra {{{name!r}: 1}}"
    else:
        keys.remove(name)
        expected = f"missing {{{name!r}: 1}}, extra {{}}"
    monkeypatch.setattr(
        ci_verilator,
        "extended_job_matrix",
        lambda: {"include": [{"cases": " ".join(keys)}]},
    )
    with pytest.raises(AssertionError, match=re.escape(expected)):
        _assert_registry_owners(workflow_jobs())


def test_extended_cocotb_job() -> None:
    """Bind the manual job to the audited BRAM selection and named results."""
    jobs = workflow_jobs()
    build = jobs["build-docker"]
    job = jobs["test-cocotb-extended"]
    selector = next(s for s in build["steps"] if s.get("id") == "extended-cocotb")
    assert (
        job["if"]
        == selector["if"]
        == (
            "${{ github.event_name == 'workflow_dispatch' && inputs.extended_cocotb && "
            "needs.gate.outputs.full == 'true' }}"
        )
    )
    assert "python3 tests/ci_verilator.py --extended" in selector["run"]
    assert build["outputs"]["extended_cocotb_matrix"] == (
        "${{ steps.extended-cocotb.outputs.matrix }}"
    )
    assert job["strategy"]["matrix"] == (
        "${{ fromJSON(needs.build-docker.outputs.extended_cocotb_matrix) }}"
    )
    assert job["strategy"]["max-parallel"] == 2
    run = next(
        s for s in job["steps"] if s.get("name") == "Run the selected Cocotb cases"
    )
    assert run["env"]["CASES"] == "${{ matrix.cases }}"
    assert run["env"]["FROST_COCOTB_MEM_CONFIG"] == "${{ matrix.mem_config }}"
    assert 'cocotb "$key"' in run["run"]
    rows = ci_verilator.extended_job_matrix()["include"]
    assert {row["mem_config"] for row in rows} == {"bram"}
    assert len({row["shard"] for row in rows}) == len(rows)
    for row in rows:
        names = row["cases"].split()
        assert names
        for name in names:
            config = TEST_REGISTRY[name]
            assert not config.include_in_pytest
            assert config.required_cases


def test_extended_case_rejects_skipped_result(tmp_path: Path) -> None:
    """A valid report with two passes and one skip cannot cover three programs."""
    from test_run_cocotb import check_simulation_report

    report = tmp_path / "results.xml"
    names = ("node_reuse_random", "node_copy_beside_stream", "zero_twin_beside_stream")
    required = TEST_REGISTRY["coherence_stale_line_misses8"].required_cases
    complete = "".join(f'<testcase name="{name}"/>' for name in names[:2])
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
