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
import shlex
import subprocess

import pytest

from ci_matrix import expand_matrix, workflow_jobs
from ci_parallel import _collect_pytest_nodes
from ci_required import GROUPS, NEGATIVE_PROBES
from ci_sim_plan import config_for, plan, registry_tests
from ci_verilator import aperture_matrix, job_matrix
from test_run_cocotb import TEST_REGISTRY


# Local configurations by reason. Enumerate the bases and widths explicitly so
# neither a new variant nor an inherited include_in_pytest=False opts itself out.
LOCAL = {
    "Long board-scale benchmarks and stress sweeps": """
        amo_irq_torture amo_irq_torture_jitter copy_pair_main_chases
        copy_pair_main_dma_cont copy_pair_main_dma_periodic copy_pair_main_pairs
        copy_pair_main_steady copy_pair_main_strides ddr_mlp_test_full_cache
        dram_timing_main_banks dram_timing_main_chases dram_timing_main_refresh
        dram_timing_main_rows full_line_test_board l2_capacity_chase l2_slots_16x4
        l2_slots_8x2 mmu_reach mmu_resident node_reuse_dup_test node_reuse_test_board
        store_fill_bench_board tick_torture
    """.split(),
    "Performance instrumentation, parameter sweeps and debug reproducers": """
        coherence_full_line_perf_off coherence_full_line_perf_on
        coherence_stale_line_misses8 coherence_stale_line_prefetch coherence_stale_line_stages
        dma_envelope_lock3 dma_envelope_lock3_big_l2 dma_envelope_lock3_mem30
        dma_envelope_lock4 dma_envelope_lock6 dma_envelope_lock8 dma_test_engine_wide
        exec_latency_probe exec_latency_short fence_speed_fast fence_speed_slow
        mem_divergence_probe tomasulo_wrapper_sc_checker window_skip_repro_fetch_fuzz
    """.split(),
    "Additional asynchronous reset and clock-ratio experiments": """
        frost_async_reset soc_async_reset soc_axil_async_1300 soc_axil_async_3000
    """.split(),
    "Legacy directed benches, covered by ISA and real programs": [
        "compressed",
        "directed_atomics",
    ],
    "Alias ordering, memory errors and reset with directed bus traffic": [
        "cluster_alias_redirect",
        "cluster_alias_two_fetch_progress",
        "coherence_home_progress_cpu",
        "cpu_top_memory_errors",
        "memory_cdc_late_alias_core_reset",
    ],
    "Alternate issue configurations and the one-row dispatch reserve": [
        "rs_reserve_one",
        "tomasulo_issue_default",
        "tomasulo_issue_split",
    ],
    "UART backpressure and MMIO reproducers": [
        "uart_mmio_repro",
        "uart_rx_backpressure",
    ],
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


def test_registry_owners() -> None:
    """Each registry key has a CI owner or an explicit local reason."""
    jobs = workflow_jobs()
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
    owners = Counter(
        [
            *ordinary,
            *boundary,
            "rvfi_dii",
            *NEGATIVE_PROBES,
            *(key for group in LOCAL.values() for key in group),
        ]
    )
    assert owners == Counter(TEST_REGISTRY.keys()) + Counter(overlap)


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
    assert len(GROUPS["negative"]) == len(set(NEGATIVE_PROBES.values())) == 5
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
        # CI compares the checked portable binary. Save/restore requires a
        # second SAVABLE build and a fourth live CoreMark run.
        "tests/test_native_sim.py::test_native_exactness_and_checkpoints",
        # Developer smoke subset of the generated vector campaign.
        "tests/test_riscv_vector_tests.py::test_rtl_sample",
        # Home lookup calibration requires FROST_LOOKUP_CALIBRATION_REV.
        "tests/test_capture_home_lookup.py::test_home_lookup_calibration",
        # One-hart QEMU guests boot from a locally built Buildroot image.
        "tests/test_linux_stress.py::test_stress_counter_window",
        "tests/test_linux_stress.py::test_stress_counters_exec",
        "tests/test_linux_stress.py::test_unavailable_counters",
        "tests/test_linux_stress.py::test_stress_vector_first_use_restore",
    }
    assert {node.partition("[")[0] for node in nodes - explicit} == cli.keys() | local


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
