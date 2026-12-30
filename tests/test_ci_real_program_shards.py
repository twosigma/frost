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

"""Keep every collected program and unit bench in one suitably sized CI shard."""

import copy
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from math import ceil
from pathlib import Path
from typing import Any

import pytest
from _pytest.mark.expression import Expression

from ci_formal import (
    memory_parallel_plan_seconds,
    parallel_plan_seconds,
    worst_case_concurrent_memory_bytes,
)
from ci_matrix import WORKFLOW, workflow_jobs
from ci_parallel import _cocotb_memory_peaks
from ci_sim_models import DOWNLOAD_WORKERS
from ci_sim_plan import compile_keyword_matcher, plan, registry_tests
from ci_transfers import SIMULATOR_DOWNLOAD_TIMEOUT, SIMULATOR_RETRY_DELAYS
from ci_verilator import (
    FETCH_BRAM,
    HOSTED_SECONDS_FILE,
    TOGGLE_BUDGET_FILE,
    UNIT_MEMORY_BUDGET_BYTES,
    UNIT_PARALLEL_3_TO_4_FACTOR,
    UNIT_PARALLEL_FACTOR,
    UNIT_WORKERS,
    VERILATOR_MATRIX,
    job_matrix,
    toggle_job_minutes,
)
from real_program_limits import (
    REAL_PROGRAM_PARALLEL_FACTOR,
    real_program_cycle_limit,
    real_program_runs,
)
from rvv_ci import matrix
from test_run_cocotb import (
    COREMARK_PRO_TESTS,
    DDR_TIER_EXCLUDE,
    HEAVY_LOCAL_BUILD_TOPLEVELS,
    REAL_PROGRAM_TESTS,
    TEST_REGISTRY,
    UNIT_TEST_PARAMS,
    UNIT_TESTS,
    UNIT_TESTS_IN_JOB_B,
    UNIT_TESTS_IN_JOB_C,
    UNIT_TESTS_IN_JOB_D,
    UNIT_TESTS_IN_JOB_E,
    UNIT_TESTS_IN_JOB_F,
    UNIT_TESTS_IN_JOB_G,
    UNIT_TESTS_IN_JOB_H,
    UNIT_TESTS_IN_JOB_I,
)
from vector_string_shards import STRING_CI_NAMES, STRING_SHARDS


VECTOR_SHARDS = frozenset(STRING_CI_NAMES) | frozenset(
    {
        "Vector programs",
        "Vector programs, memory and strides",
        "Vector crypto interrupts",
        "Vector profile checks",
        "Vector programs, scalar comparisons",
        "Vector programs, utilization",
        "Vector programs, FP software shapes VLEN128",
        "Vector programs, FP software shapes VLEN256",
        "Vector programs, FP software shapes VLEN512",
        "Vector programs, CSR ordering",
        "Vector programs, BF16",
    }
)
SPLIT_DEFAULT_SHARDS = frozenset(
    {
        "Fetch and branch prediction",
        *FETCH_BRAM,
        "ISA, NAPOT and pointer masking",
        "Runtime and other",
        "Vector programs, memory and strides",
        "Vector programs",
        "Vector programs, scalar comparisons",
        "Vector programs, utilization",
        "Vector programs, FP software shapes VLEN128",
        "Vector programs, FP software shapes VLEN256",
        "Vector programs, FP software shapes VLEN512",
        "Vector programs, CSR ordering",
        "Vector programs, BF16",
        "NIC stress",
        "Memory stress",
    }
)
COMPLEMENT = "Runtime and other"
SHARD_TITLE_PREFIX = "Real Programs ("
BUDGET_FILE = Path(__file__).with_name("fixtures") / "ci_real_program_budgets.json"
UNIT_BUDGET_FILE = Path(__file__).with_name("fixtures") / "ci_unit_budgets.json"
DEFAULT_TIMEOUT_MINUTES = 240
TIMEOUT_CEILING_MINUTES = 300
LONG_PROGRAM_SECONDS = 30 * 60
LONG_PROGRAM_CYCLES = 10_000_000


@dataclass(frozen=True)
class ProgramShard:
    """One expanded real-program job and the nodes selected by its filters."""

    name: str
    tier: str
    coverage: bool
    timeout_minutes: int
    workers: int
    selected: frozenset[str]
    verilator_threads: int = 1

    @property
    def cases(self) -> frozenset[str]:
        """Programs that execute after the runner's DDR skips."""
        if self.tier == "ddr":
            return self.selected - DDR_TIER_EXCLUDE
        return self.selected


def shard_filter(shard: dict[str, Any], tier: str) -> str:
    """Resolve the base selector and the tier-specific alternatives as in CI."""
    base: str = shard["pytest_filter"]
    extra = shard.get("pytest_filter_extra", {}).get(tier)
    return f"({base}) or ({extra})" if extra else base


def _is_opensbi(name: str) -> bool:
    return (
        name.startswith("opensbi_") or TEST_REGISTRY[name].app_name == "opensbi_smoke"
    )


@pytest.fixture(scope="module")
def program_nodes() -> dict[str, str]:
    """Collect the actual pytest nodes, keyed by registry name."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_run_cocotb.py",
            "--collect-only",
            "-q",
            "-m",
            "cocotb and cocotb_real_program",
            "-p",
            "no:cacheprovider",
        ],
        cwd=WORKFLOW.parents[2],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    nodes = [
        line.casefold()
        for line in result.stdout.splitlines()
        if line.startswith("tests/")
    ]
    nodes_by_program = {node.rsplit("[", 1)[-1].rstrip("]"): node for node in nodes}
    assert len(nodes_by_program) == len(nodes), "Duplicate application test IDs"
    assert nodes_by_program.keys() == set(REAL_PROGRAM_TESTS), (
        f"Programs omitted from pytest: {set(REAL_PROGRAM_TESTS) - nodes_by_program.keys()}"
    )

    return nodes_by_program


def _program_shards(
    rows: list[dict[str, Any]], nodes_by_program: dict[str, str]
) -> list[ProgramShard]:
    shards = []
    mark_sets = (
        frozenset({"cocotb", "cocotb_real_program", "slow"}),
        frozenset({"cocotb", "cocotb_real_program", "slow", "coremark_pro"}),
    )
    for combo in rows:
        tier, shard = combo["mem_config"], combo["shard"]
        if not shard["name"].startswith(SHARD_TITLE_PREFIX):
            continue
        keyword_match = compile_keyword_matcher(shard_filter(shard, tier))
        marker_filter = Expression.compile(shard["pytest_mark"])

        def _make_mark_matcher(
            mark_set: frozenset[str],
        ) -> Callable[..., bool]:
            def _matches(mark: str, **kwargs: str | int | bool | None) -> bool:
                assert not kwargs
                return mark in mark_set

            return _matches

        mark_ok_by_coremark = {
            False: marker_filter.evaluate(_make_mark_matcher(mark_sets[0])),
            True: marker_filter.evaluate(_make_mark_matcher(mark_sets[1])),
        }
        selected = {
            name
            for name, node in nodes_by_program.items()
            if mark_ok_by_coremark[name in COREMARK_PRO_TESTS] and keyword_match(node)
        }
        shards.append(
            ProgramShard(
                shard["name"].removeprefix(SHARD_TITLE_PREFIX).removesuffix(")"),
                tier,
                tier in shard["coverage"],
                shard.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES),
                int(shard.get("workers", 1)),
                frozenset(selected),
                int(combo.get("verilator_threads", 1)),
            )
        )
    return shards


@pytest.fixture(scope="module")
def real_program_shards(program_nodes: dict[str, str]) -> list[ProgramShard]:
    """Evaluate the ordinary CI selectors on the collected real-program nodes."""
    rows = job_matrix(coverage_only=False)["include"]
    complements = [
        (row["mem_config"], row["shard"]["name"])
        for row in rows
        if row["shard"]["pytest_filter"].lstrip().startswith("not (")
    ]
    assert sorted(complements) == [
        (tier, f"{SHARD_TITLE_PREFIX}{COMPLEMENT})") for tier in ("bram", "ddr")
    ], complements
    return _program_shards(rows, program_nodes)


def test_vector_crypto_seed_runtime_ci_coverage(
    real_program_shards: list[ProgramShard],
) -> None:
    """Keep the profile signatures and ordinary IRQ sweeps in regular CI."""
    job = workflow_jobs()["test-verilator"]
    assert job["strategy"]["matrix"] == (
        "${{ fromJSON(needs.build-docker.outputs.verilator_matrix) }}"
    )
    (run_step,) = (
        step for step in job["steps"] if "PYTEST_MARK" in step.get("env", {})
    )
    assert run_step["if"] == "steps.reuse.outputs.run != 'false'"
    assert (
        'pytest tests/test_run_cocotb.py -m "$PYTEST_MARK" -k "$PYTEST_FILTER"'
        in " ".join(run_step["run"].split())
    )

    profiles = {"vec_arch_test_v128", "vec_arch_test_v256"}
    irq_slices = {
        f"vec_crypto_irq_test_v{width}_{part}"
        for width in (128, 256)
        for part in ("sha512", "aes_sha256")
    }
    assert {
        (shard.tier, shard.name): shard.cases
        for shard in real_program_shards
        if shard.name in ("Vector profile checks", "Vector crypto interrupts")
    } == {
        ("bram", "Vector profile checks"): profiles,
        ("bram", "Vector crypto interrupts"): irq_slices,
        ("ddr", "Vector crypto interrupts"): irq_slices,
    }


@pytest.mark.parametrize("program", ("vec_perf_bench", "vec_perf_bench_shapes"))
def test_vector_comparisons_use_dedicated_normal_build_shards(
    real_program_shards: list[ProgramShard],
    program: str,
) -> None:
    """Keep originals together and shape widths separate, without duplicate tiers."""
    comparisons = {f"{program}_v{width}" for width in (128, 256, 512)}
    selected = [shard for shard in real_program_shards if shard.cases & comparisons]
    assert len(selected) == (1 if program == "vec_perf_bench" else 3)
    assert all(shard.tier == "bram" and not shard.coverage for shard in selected)
    assert set().union(*(shard.cases for shard in selected)) == comparisons
    if program == "vec_perf_bench_shapes":
        assert all(len(shard.cases) == 1 for shard in selected)


def test_vector_utilization_runs_once(real_program_shards: list[ProgramShard]) -> None:
    """Use one worker with the cached DDR model and default initialization."""
    (shard,) = [s for s in real_program_shards if "vec_util_matrix" in s.cases]
    assert shard.tier == "bram" and not shard.coverage
    assert shard.name == "Vector programs, utilization"
    assert shard.workers == 1 and shard.cases == {"vec_util_matrix"}


def test_string_correctness_runs_every_piece_at_every_width(
    real_program_shards: list[ProgramShard], budgets: dict[str, Any]
) -> None:
    """Regular CI includes all string cases with room for setup and variation."""
    assert len(job_matrix(coverage_only=False)["include"]) <= 256
    expected = {
        part.test_name(width) for part in STRING_SHARDS for width in (128, 256, 512)
    }
    assert len(expected) == 1338
    assert len(STRING_CI_NAMES) == 15
    actual: Counter[str] = Counter()
    for shard in real_program_shards:
        if shard.name not in STRING_CI_NAMES:
            assert not (shard.cases & expected)
            continue
        assert shard.tier == "bram" and not shard.coverage
        assert shard.workers == 4 and shard.timeout_minutes == 300
        assert shard.cases and shard.cases <= expected
        actual.update(shard.cases)
        overhead = budgets["job_overhead_seconds"]["bram"][shard.name]
        assert overhead == 600
        costs = [
            Decimal(budgets["case_seconds"]["bram"][name])
            * REAL_PROGRAM_PARALLEL_FACTOR
            for name in shard.cases
        ]
        assert parallel_plan_seconds(costs, shard.workers) <= 9300
    assert actual == Counter(dict.fromkeys(expected, 1))
    for part in STRING_SHARDS:
        for width in (128, 256, 512):
            name = part.test_name(width)
            config = TEST_REGISTRY[name]
            assert config.app_name == "vec_string_sweep" and config.include_in_pytest
            env = dict(config.extra_env)
            assert env["EXTRA_CFLAGS"] == part.cflags
            assert env["FROST_VERILATOR_THREADS"] == "1"
            assert real_program_cycle_limit("vec_string_sweep", env) == part.max_cycles
            assert budgets["case_seconds"]["bram"][name] == part.allowance_seconds


def test_toggle_shards_partition_covered_real_programs(
    program_nodes: dict[str, str], real_program_shards: list[ProgramShard]
) -> None:
    """Each covered program runs once in toggle CI, apart from the long boots."""
    rows = job_matrix(coverage_only=True)["include"]
    emitted = _program_shards(rows, program_nodes)
    actual = Counter((shard.tier, case) for shard in emitted for case in shard.cases)
    expected = Counter(
        (shard.tier, case)
        for shard in real_program_shards
        if shard.coverage
        for case in shard.cases
    )
    exclusions = {
        ("bram", "opensbi_smoke"),
        ("bram", "opensbi_smoke_no_misaligned_hw"),
    }
    assert exclusions <= expected.keys()
    for excluded in exclusions:
        del expected[excluded]
    assert actual == expected

    data = json.loads(TOGGLE_BUDGET_FILE.read_text())
    for parent in real_program_shards:
        if not parent.coverage:
            continue
        budget = data[parent.tier][f"{SHARD_TITLE_PREFIX}{parent.name})"]
        if "excluded_cases" in budget:
            assert parent.cases == set(budget["excluded_cases"])
            assert {(parent.tier, case) for case in parent.cases} <= exclusions
            assert budget["observed_seconds"] > 216 * 60
            continue
        assert parent.cases == {
            case for part in budget["parts"] for case in part["case_seconds"]
        }
        for part in budget["parts"]:
            name = f"{parent.name}, {part['name']}" if "name" in part else parent.name
            child = next(s for s in emitted if (s.tier, s.name) == (parent.tier, name))
            assert child.coverage
            assert child.cases == part["case_seconds"].keys()


def test_toggle_job_timeouts_fit_budgeted_work() -> None:
    """Keep projected toggle runs under the split threshold and hosted limit."""
    ordinary = job_matrix(coverage_only=False)["include"]
    emitted = {
        (row["mem_config"], row["shard"]["name"]): row["shard"]
        for row in job_matrix(coverage_only=True)["include"]
    }
    data = json.loads(TOGGLE_BUDGET_FILE.read_text())
    expected = {
        (row["mem_config"], row["shard"]["name"])
        for row in ordinary
        if row["mem_config"] in row["shard"]["coverage"]
    }
    assert {(tier, name) for tier in ("bram", "ddr") for name in data[tier]} == expected
    measured: set[tuple[str, str]] = set()
    for tier, name in expected:
        budget = data[tier][name]
        observed = budget["observed_seconds"]
        if "excluded_cases" in budget:
            continue
        if name.startswith("Unit Tests"):
            assert emitted[tier, name]["timeout_minutes"] == toggle_job_minutes(
                observed
            )
            continue
        parts = budget["parts"]
        if observed > 216 * 60:
            assert len(parts) > 1, (tier, name)
        serial_planned = 0
        for part in parts:
            cases = part["case_seconds"]
            workers = min(4, max(1, len(cases)))
            factor = (
                Decimal("1.00")
                if part.get("parallel_measured") or workers <= 1
                else REAL_PROGRAM_PARALLEL_FACTOR
            )
            for case, run in part.get("local_measurements", {}).items():
                assert 0 < run["seconds"] <= cases[case], (tier, name, case, run)
                measured.add((tier, case))
            serial_wall = part["overhead_seconds"] + sum(cases.values())
            exec_s = int(
                parallel_plan_seconds(
                    [Decimal(s) * factor for s in cases.values()], workers
                )
            )
            parallel_wall = part["overhead_seconds"] + exec_s
            assert all(seconds > 0 for seconds in cases.values())
            assert 0 < parallel_wall <= 216 * 60, (tier, name, part)
            child_name = (
                f"{name.removesuffix(')')}, {part['name']})" if "name" in part else name
            )
            timeout = emitted[tier, child_name]["timeout_minutes"]
            assert emitted[tier, child_name]["workers"] == workers
            assert timeout == toggle_job_minutes(parallel_wall)
            assert timeout > 40, (tier, name, part)
            assert exec_s + 600 < timeout * 60 * 80 // 100
            serial_planned += serial_wall
        assert serial_planned >= observed, (tier, name)
    assert ("bram", "vec_order_test_v256") in measured


@pytest.fixture(scope="module")
def budgets() -> dict[str, Any]:
    """Load the hosted wall-time allowance for each program and job."""
    data: dict[str, Any] = json.loads(BUDGET_FILE.read_text())
    return data


def test_front_end_fuzzer_seeds_match_the_program_guides() -> None:
    """Each documented seed selects its own generator input in the registry."""
    root = Path(__file__).resolve().parents[1]
    guide = (root / "tests/README.md").read_text()
    documented = set(re.findall(r"`(fefuzz_\d+)`", guide))
    registered = {
        name for name, config in TEST_REGISTRY.items() if config.app_name == "fefuzz"
    }
    assert registered
    assert registered == documented
    for name in registered:
        seed = dict(TEST_REGISTRY[name].extra_env)["FE_SEED"]
        assert name == f"fefuzz_{seed}"
    assert "| `fefuzz/` |" in (root / "sw/README.md").read_text()


def test_registered_programs_have_one_ci_shard(
    real_program_shards: list[ProgramShard],
) -> None:
    """Require one CI selection for each supported program tier."""
    # Review omissions independently of the runner's prefix-based skip list.
    # These fixed-layout, already DDR-focused or tier-independent builds run
    # once on the BRAM axis. The generated string sweep also fixes its layout.
    bram_axis_only = {
        "branch_pred_test_fetch_fuzz",
        "c_ext_test_fetch_fuzz",
        "cache_counters_openocd",
        "call_stress_fetch_fuzz",
        "coremark_ddr_stack",
        "coremark_sv39",
        "cbo_zero_bench",
        "vec_arch_test_v128",
        "vec_arch_test_v256",
        "vec_dot4_v256",
        "vec_dot4_disabled_v256",
        # These two keys explicitly select their respective memory layouts.
        "cbo_zero_pages_board",
        "cbo_zero_pages_board_ddr",
        "ddr_atomic_test",
        "ddr_atomic_test_equal_lines",
        "ddr_atomic_test_link1",
        "ddr_bench",
        "ddr_bench_link1",
        "ddr_exec_test",
        "ddr_exec_test_equal_lines",
        "ddr_exec_test_sram_macros",
        "ddr_heap_test",
        "ddr_hpm_refill_test",
        "ddr_mlp_test",
        "ddr_mlp_test_link1",
        "ddr_reset_distribution",
        "ddr_reset_distribution_async",
        "ddr_smc_test",
        "ddr_test",
        "ddr_test_equal_lines",
        "ddr_test_sram_macros",
        "ddr_walk",
        "device_shield_test",
        "ecc_scrub_test",
        "fencei_jit_bench",
        "hart_mixed_page_word1",
        "hello_world_fetch_fuzz",
        "hw_debug_check_openocd",
        "isa_test_sram_macros",
        "itlb_test_fetch_fuzz",
        "nic_loopback_sram_macros",
        "odd_halfword_pred_test_fetch_fuzz",
        "opensbi_reset_cold",
        "opensbi_reset_warm",
        "opensbi_smoke",
        "opensbi_smoke_no_misaligned_hw",
        "presenter_mixed_page_word1",
        "rvfi_memory",
        "rvfi_memory_l1i32",
        "served_window_resteer_fetch_fuzz",
        "split_fetch_stall_test",
        "vec_perf_bench_shapes_v128",
        "vec_perf_bench_shapes_v256",
        "vec_perf_bench_shapes_v512",
        "vec_perf_bench_v128",
        "vec_perf_bench_v256",
        "vec_perf_bench_v512",
        "vec_util_matrix",
        "walk_past_test_fetch_fuzz",
        "zfh_test",
    } | {part.test_name(width) for part in STRING_SHARDS for width in (128, 256, 512)}
    assert DDR_TIER_EXCLUDE <= bram_axis_only <= set(REAL_PROGRAM_TESTS)
    crypto_irq_split = {
        "vec_crypto_irq_test_v128_sha512",
        "vec_crypto_irq_test_v128_aes_sha256",
        "vec_crypto_irq_test_v256_sha512",
        "vec_crypto_irq_test_v256_aes_sha256",
    }
    for vlen in (128, 256):
        masks = [
            int(
                dict(TEST_REGISTRY[f"vec_crypto_irq_test_v{vlen}_{part}"].extra_env)[
                    "FROST_CRYPTO_IRQ_CASE_MASK"
                ],
                0,
            )
            for part in ("sha512", "aes_sha256")
        ]
        assert masks[0] & masks[1] == 0, (vlen, masks)
        assert masks[0] | masks[1] == 0x1FF, (vlen, masks)
    errors: list[tuple[str, str, list[str], int | str | list[str]]] = []
    for name in REAL_PROGRAM_TESTS:
        for tier in ("bram", "ddr"):
            matches = [
                shard.name
                for shard in real_program_shards
                if shard.tier == tier and name in shard.cases
            ]
            expected = 0 if tier == "ddr" and name in bram_axis_only else 1
            if len(matches) != expected:
                errors.append((name, tier, matches, expected))
            if name in (
                "debug_fatal_stop",
                "debug_fatal_stop_with_engine",
            ) and matches != ["Debug and UART"]:
                errors.append((name, tier, matches, ["Debug and UART"]))
            if name == "debug_openocd_test" and matches != [
                "Debug and UART, OpenOCD and GDB"
            ]:
                errors.append(
                    (name, tier, matches, ["Debug and UART, OpenOCD and GDB"])
                )
            if name in crypto_irq_split and matches != ["Vector crypto interrupts"]:
                errors.append((name, tier, matches, ["Vector crypto interrupts"]))
            if name.startswith("vec_arch_test_") and matches != (
                ["Vector profile checks"] if expected else []
            ):
                errors.append((name, tier, matches, "vector profile shard"))
            if name not in crypto_irq_split and "Vector crypto interrupts" in matches:
                errors.append(
                    (name, tier, matches, "outside the crypto interrupt shard")
                )
            if name.startswith("vec_perf_bench_v") and matches != (
                ["Vector programs, scalar comparisons"] if expected else []
            ):
                errors.append((name, tier, matches, "scalar comparison shard"))
            if (
                not name.startswith("vec_perf_bench_v")
                and "Vector programs, scalar comparisons" in matches
            ):
                errors.append(
                    (name, tier, matches, "outside the scalar comparison shard")
                )
            if (
                name.startswith("vec_")
                and expected
                and (len(matches) != 1 or matches[0] not in VECTOR_SHARDS)
            ):
                errors.append((name, tier, matches, sorted(VECTOR_SHARDS)))
            if not name.startswith("vec_") and any(
                match in VECTOR_SHARDS for match in matches
            ):
                errors.append((name, tier, matches, "outside the vector shards"))
    assert not errors, (
        f"Programs must select exactly one shard per supported tier: {errors}"
    )


def test_fetch_coverage_has_headroom_on_a_slow_runner(
    real_program_shards: list[ProgramShard], budgets: dict[str, Any]
) -> None:
    """Charge even serial calls at the 6.2x slowdown of job 144488330258."""
    calls = budgets["fetch_bram_call_seconds"]["programs"]
    shards = [
        s for s in real_program_shards if s.tier == "bram" and s.name in FETCH_BRAM
    ]
    assert len(shards) == 3
    assert Counter(n for s in shards for n in s.cases) == Counter(calls.keys())
    for shard in shards:
        assert shard.coverage and shard.workers == 4 and shard.timeout_minutes == 240
        for case in shard.cases:
            assert budgets["case_seconds"]["bram"][case] >= ceil(2.2 * calls[case])
        # Reserve ten minutes for setup and uploads plus the full 630s
        # four-worker startup deadline, even if a measured call included it.
        slow = 6.2 * sum(calls[case] for case in shard.cases) + 600 + 630
        assert slow < 0.8 * shard.timeout_minutes * 60


def test_opensbi_boots_have_dedicated_covered_bram_shards(
    real_program_shards: list[ProgramShard],
) -> None:
    """Each OpenSBI boot has one covered BRAM job of its own."""
    for name in REAL_PROGRAM_TESTS:
        if _is_opensbi(name):
            jobs = [shard for shard in real_program_shards if name in shard.selected]
            assert len(jobs) == 1, (name, jobs)
            shard = jobs[0]
            assert (shard.tier, shard.coverage, shard.selected) == (
                "bram",
                True,
                {name},
            ), (name, shard)


def test_long_programs_have_named_ci_shards(
    real_program_shards: list[ProgramShard], budgets: dict[str, Any]
) -> None:
    """Check effective cycle limits and planned wall times in the complement."""
    unassigned = []
    for shard in real_program_shards:
        if shard.name != COMPLEMENT:
            continue
        for name in sorted(shard.cases):
            config = TEST_REGISTRY[name]
            env = dict(config.extra_env)
            cycles = max(
                real_program_cycle_limit(config.app_name, env),
                max(
                    (
                        int(value)
                        for key, value in env.items()
                        if key.startswith("COCOTB_") and key.endswith("MAX_CYCLES")
                    ),
                    default=0,
                ),
            )
            seconds = budgets["case_seconds"][shard.tier].get(name, 0)
            if cycles > LONG_PROGRAM_CYCLES or seconds >= LONG_PROGRAM_SECONDS:
                unassigned.append((name, shard.tier, cycles, seconds))
    assert not unassigned, (
        "Programs above 10 million cycles or with at least 30 minutes of planned "
        f"wall time need named shards (name, tier, cycles, seconds): {unassigned}"
    )


def test_irq_take_hold_collects_coverage(
    real_program_shards: list[ProgramShard],
) -> None:
    """Keep the IRQ hold regression in covered jobs on both memory tiers."""
    jobs = [
        (shard.tier, shard.coverage)
        for shard in real_program_shards
        if "irq_take_hold_test" in shard.cases
    ]
    assert sorted(jobs) == [("bram", True), ("ddr", True)], jobs


def test_cocotb_job_uses_the_checked_selectors_and_timeout() -> None:
    """Tie selector and timeout evaluation to the workflow's job inputs."""
    job = workflow_jobs()["test-verilator"]
    env = next(
        step["env"] for step in job["steps"] if "PYTEST_MARK" in step.get("env", {})
    )
    extra = "matrix.shard.pytest_filter_extra[matrix.mem_config]"
    assert env["PYTEST_MARK"] == "${{ matrix.shard.pytest_mark }}"
    assert " ".join(env["PYTEST_FILTER"].split()) == (
        f"${{{{ {extra} && format('({{0}}) or ({{1}})', matrix.shard.pytest_filter, "
        f"{extra}) || matrix.shard.pytest_filter }}}}"
    )
    assert env["COCOTB_MEMORY_BUDGET_BYTES"] == (
        "${{ matrix.shard.memory_budget_bytes || 0 }}"
    )
    run_step = next(
        step for step in job["steps"] if "PYTEST_MARK" in step.get("env", {})
    )
    assert '--memory-budget-bytes "$COCOTB_MEMORY_BUDGET_BYTES"' in run_step["run"]
    assert job["timeout-minutes"] == (
        "${{ matrix.shard.timeout_minutes || "
        f"(startsWith(matrix.shard.name, 'Unit Tests') && 360 || {DEFAULT_TIMEOUT_MINUTES}) }}}}"
    )


@pytest.mark.parametrize(
    ("full", "toggle", "event", "campaign"),
    [
        (True, False, "push", "rotation"),
        (True, False, "pull_request", "rotation"),
        (True, False, "workflow_dispatch", "rotation"),
        (False, True, "workflow_dispatch", "rotation"),
        (False, False, "workflow_dispatch", "complete"),
    ],
)
def test_simulator_download_retries_fit_setup_budgets(
    full: bool, toggle: bool, event: str, campaign: str
) -> None:
    """Keep all transfer attempts and backoffs inside existing setup allowances."""
    _, consumers = plan(full, matrix(campaign, 1, "", 20), toggle=toggle, event=event)
    jobs = workflow_jobs()
    per_artifact = SIMULATOR_DOWNLOAD_TIMEOUT * (len(SIMULATOR_RETRY_DELAYS) + 1)
    per_artifact += sum(SIMULATOR_RETRY_DELAYS)
    assert SIMULATOR_DOWNLOAD_TIMEOUT > 0
    assert SIMULATOR_RETRY_DELAYS and all(delay > 0 for delay in SIMULATOR_RETRY_DELAYS)
    for job, shards in consumers.items():
        fetch = next(
            step
            for step in jobs[job]["steps"]
            if step.get("uses") == "./.github/actions/sim-models"
        )
        allowance = min(600, fetch.get("timeout-minutes", 10) * 60)
        for label, selection in shards.items():
            worst_case = (
                ceil(len(selection.get("artifacts", [])) / DOWNLOAD_WORKERS)
                * per_artifact
            )
            assert worst_case < allowance, (job, label, worst_case, allowance)


def test_program_shards_fit_wall_time_budgets(
    real_program_shards: list[ProgramShard], budgets: dict[str, Any]
) -> None:
    """Charge every selection against its shard's setup and execution allowance."""
    assert budgets["case_seconds"].keys() == {"bram", "ddr"}
    parallel_workers_by_case: dict[tuple[str, str], int] = {}
    for record in budgets.get("local_measurements", []):
        pw = int(record.get("parallel_workers", 1))
        if pw > 1:
            for tier in record.get("measured_seconds", {}):
                key = (tier, record["program"])
                parallel_workers_by_case[key] = max(
                    parallel_workers_by_case.get(key, 1), pw
                )
    failures = []
    for tier in ("bram", "ddr"):
        shards = [shard for shard in real_program_shards if shard.tier == tier]
        case_seconds = budgets["case_seconds"][tier]
        overhead = budgets["job_overhead_seconds"][tier]
        capped = budgets["capped_plan_seconds"].get(tier, {})
        extra = case_seconds.keys() - {case for shard in shards for case in shard.cases}
        assert not extra, (
            f"{tier}: budget rows for unselected programs: {sorted(extra)}"
        )
        assert overhead.keys() == {shard.name for shard in shards}, tier
        assert capped.keys() <= overhead.keys(), tier
        assert all(
            type(seconds) is int and seconds > 0 for seconds in case_seconds.values()
        ), tier
        assert all(
            type(seconds) is int and seconds >= 0 for seconds in overhead.values()
        ), tier
        shard_planned = budgets["shard_planned_seconds"][tier]
        assert shard_planned.keys() == overhead.keys(), tier
        for shard in shards:
            missing = shard.cases - case_seconds.keys()
            if missing:
                failures.append(
                    f"{tier} / {shard.name}: supply case seconds for {sorted(missing)}"
                )
                continue
            max_sim_threads = max(
                (
                    max(
                        shard.verilator_threads,
                        int(
                            dict(TEST_REGISTRY[name].extra_env).get(
                                "FROST_VERILATOR_THREADS", "1"
                            )
                        ),
                    )
                    for name in shard.cases
                ),
                default=shard.verilator_threads,
            )
            expected_workers = min(
                max(1, 4 // max_sim_threads),
                max(1, len(shard.cases)),
            )
            if shard.cases and shard.workers != expected_workers:
                failures.append(
                    f"{tier} / {shard.name}: workers={shard.workers}, expected {expected_workers}"
                )
            timeout = shard.timeout_minutes * 60
            # The planned elapsed seconds must fit with the 1.8x allowance.
            # For ceiling-limited jobs, freeze growth at the recorded plan.
            plan_limit = timeout * 5 // 9
            if shard.name in SPLIT_DEFAULT_SHARDS:
                assert shard.timeout_minutes == DEFAULT_TIMEOUT_MINUTES, (
                    tier,
                    shard.name,
                    shard.timeout_minutes,
                )
                assert shard.name not in capped, (tier, shard.name)
            if shard.name in capped:
                assert shard.timeout_minutes == TIMEOUT_CEILING_MINUTES, (
                    tier,
                    shard.name,
                )
                assert len(shard.cases) == 1 and all(
                    _is_opensbi(case) for case in shard.cases
                ), (tier, shard.name, shard.cases)
                assert plan_limit < capped[shard.name] <= timeout * 65 // 100, (
                    tier,
                    shard.name,
                )
                plan_limit = capped[shard.name]
            scaled_costs = [
                Decimal(case_seconds[name])
                * (
                    Decimal("1.00")
                    if shard.workers <= 1
                    or parallel_workers_by_case.get((tier, name), 1) >= shard.workers
                    else REAL_PROGRAM_PARALLEL_FACTOR
                )
                for name in shard.cases
            ]
            exec_s = int(parallel_plan_seconds(scaled_costs, shard.workers))
            planned = overhead[shard.name] + exec_s if shard.cases else 0
            if shard_planned[shard.name] != planned:
                failures.append(
                    f"{tier} / {shard.name}: shard_planned_seconds={shard_planned[shard.name]} "
                    f"differs from parallel plan {planned}s"
                )
            assert exec_s + 600 < timeout * 80 // 100
            if planned > plan_limit:
                failures.append(
                    f"{tier} / {shard.name}: {planned}s planned, {plan_limit}s allowed "
                    f"with a {shard.timeout_minutes}min job timeout"
                )
    assert not failures, "CI real-program budget exceeded:\n" + "\n".join(failures)
    # Verify ordinary matrix rows are ordered longest-first by the duration of
    # the job in a hosted run (tests/fixtures/ci_hosted_job_seconds.json).
    hosted = json.loads(HOSTED_SECONDS_FILE.read_text())["cocotb"]
    ordered_walls = []
    for row in job_matrix(coverage_only=False)["include"]:
        name = row["shard"]["name"]
        tier = row["mem_config"]
        short = name.removeprefix(SHARD_TITLE_PREFIX).removesuffix(")")
        assert short in hosted[tier], (
            f"{tier} / {short}: add the job's hosted duration to "
            "tests/fixtures/ci_hosted_job_seconds.json"
        )
        ordered_walls.append(hosted[tier][short])
    assert ordered_walls == sorted(ordered_walls, reverse=True), ordered_walls
    # The fixture lists no job the matrix no longer has.
    listed = {(tier, name) for tier, names in hosted.items() for name in names}
    rows = job_matrix(coverage_only=False)["include"]
    present = {
        (
            row["mem_config"],
            row["shard"]["name"].removeprefix(SHARD_TITLE_PREFIX).removesuffix(")"),
        )
        for row in rows
    }
    assert listed == present, sorted(listed ^ present)


def test_vector_comparison_allowances_cover_measured_runs(
    real_program_shards: list[ProgramShard], budgets: dict[str, Any]
) -> None:
    """Reserve 2.2 times each measured run, plus setup below 80% of each job."""
    measured = budgets["measured_vector_seconds"]
    names = {
        f"{program}_v{width}"
        for program in ("vec_perf_bench", "vec_perf_bench_shapes")
        for width in (128, 256, 512)
    } | {"vec_util_matrix"}
    assert measured.keys() == names
    for shard in real_program_shards:
        if shard.tier != "bram" or not shard.cases & names:
            continue
        allowances = budgets["case_seconds"][shard.tier]
        for name in shard.cases:
            assert type(measured[name]) is int and measured[name] > 0
            assert allowances[name] * 10 >= measured[name] * 22, name
        total = budgets["job_overhead_seconds"][shard.tier][shard.name] + sum(
            allowances[name] for name in shard.cases
        )
        assert (total + 600) * 5 < shard.timeout_minutes * 60 * 4, shard.name


def test_recorded_program_measurements_retain_allowance(
    budgets: dict[str, Any],
) -> None:
    """Keep recorded local and hosted measurements below their planned allowances."""
    for record in budgets["local_measurements"] + budgets["hosted_measurements"]:
        multiplier = record["allowance_multiplier"]
        assert multiplier >= 2.2
        for tier, measured_s in record["measured_seconds"].items():
            assert measured_s > 0
            assert budgets["case_seconds"][tier][record["program"]] >= ceil(
                multiplier * measured_s
            ), (record["program"], tier, measured_s)


def test_local_program_measurements_keep_allowance(budgets: dict[str, Any]) -> None:
    """Retain at least 2.2 times every recorded complete program run."""
    measured_tiers: dict[str, set[str]] = {}
    for run in budgets["local_measurements"]:
        program = run["program"]
        multiplier = run["allowance_multiplier"]
        assert multiplier >= 2.2, program
        for tier, measured_s in run["measured_seconds"].items():
            assert measured_s > 0, (program, tier)
            allowance_s = budgets["case_seconds"][tier][program]
            assert allowance_s >= ceil(multiplier * measured_s), (
                program,
                tier,
                measured_s,
                allowance_s,
            )
            measured_tiers.setdefault(program, set()).add(tier)
    for program in (
        "vec_csr_order_test_v256",
        "vec_alloc_fault_test_v256",
        "vec_bf16_test_absent_v256",
    ):
        assert measured_tiers.get(program) == {"bram", "ddr"}, program
    for program in ("vec_dot4_v256", "vec_dot4_disabled_v256"):
        assert measured_tiers.get(program) == {"bram"}, program


def test_every_unit_bench_is_in_exactly_one_unit_job() -> None:
    """Require one job per bench and measured plans below 80% of the job limit."""
    jobs = [
        job["shard"]
        for job in VERILATOR_MATRIX["include"]
        if job["shard"]["name"].startswith("Unit Tests")
    ]
    assert [job["name"] for job in jobs] == [
        "Unit Tests A",
        "Unit Tests B",
        "Unit Tests C",
        "Unit Tests D",
        "Unit Tests E",
        "Unit Tests F",
        "Unit Tests G",
        "Unit Tests H",
        "Unit Tests I",
        "Unit Tests J",
    ]
    job_sets = {
        "B": UNIT_TESTS_IN_JOB_B,
        "C": UNIT_TESTS_IN_JOB_C,
        "D": UNIT_TESTS_IN_JOB_D,
        "E": UNIT_TESTS_IN_JOB_E,
        "F": UNIT_TESTS_IN_JOB_F,
        "G": UNIT_TESTS_IN_JOB_G,
        "H": UNIT_TESTS_IN_JOB_H,
        "I": UNIT_TESTS_IN_JOB_I,
    }
    seen_job_entries: set[str] = set()
    for label, entries in job_sets.items():
        assert not entries - set(UNIT_TESTS), f"stale job {label} entries"
        assert not (entries & seen_job_entries), f"overlap involving job {label}"
        seen_job_entries |= entries
    assert len(UNIT_TEST_PARAMS) == len(UNIT_TESTS)
    selected: dict[str, list[str]] = {}
    nodeids: dict[str, str] = {}
    for param in UNIT_TEST_PARAMS:
        name = str(param.values[0])
        marks = {"cocotb"} | {mark.name for mark in param.marks}
        node = f"tests/test_run_cocotb.py::TestUnitTests::test_unit[{name}]"
        nodeids[name] = node

        def matches_mark(keyword: str, /, **kwargs: str | int | bool | None) -> bool:
            assert not kwargs
            return keyword in marks

        def matches_keyword(keyword: str, /, **kwargs: str | int | bool | None) -> bool:
            assert not kwargs
            return keyword.casefold() in node.casefold()

        selected[name] = [
            job["name"]
            for job in jobs
            if Expression.compile(job["pytest_mark"]).evaluate(matches_mark)
            and Expression.compile(job["pytest_filter"]).evaluate(matches_keyword)
        ]
    wrong = {name: names for name, names in selected.items() if len(names) != 1}
    assert not wrong, f"Unit benches must select exactly one job: {wrong}"
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    case_seconds = budgets["case_seconds"]
    assert case_seconds.keys() == set(UNIT_TESTS), "update unit-bench budgets"
    assert all(
        type(seconds) is int and seconds > 0 for seconds in case_seconds.values()
    )
    hosted_parallel = budgets["hosted_parallel_measurements"]
    recorded_parallel_workers = int(hosted_parallel["parallel_workers"])
    assert recorded_parallel_workers >= 1
    hosted_parallel_cases = hosted_parallel["case_seconds"]
    hosted_parallel_rss = hosted_parallel["case_rss_peak_bytes"]
    hosted_failed_cases = hosted_parallel["failed_cases"]
    assert hosted_parallel_cases.keys() == hosted_parallel_rss.keys()
    assert hosted_parallel_cases.keys() <= set(UNIT_TESTS)
    assert hosted_failed_cases.keys() <= set(UNIT_TESTS)
    assert not (hosted_parallel_cases.keys() & hosted_failed_cases.keys())
    for name, seconds in hosted_parallel_cases.items():
        assert seconds > 0, name
        assert case_seconds[name] >= ceil(seconds), name
        assert hosted_parallel_rss[name] > 0, name
    refresh = budgets["vec_fp_exec_refresh"]
    measured = refresh["local_case_seconds"]
    assert measured.keys() == {
        name for name in UNIT_TESTS if name.startswith("vec_fp_exec_")
    }
    calibration = refresh["local_calibration_seconds"]
    assert calibration and not (measured.keys() & calibration.keys())
    assert all(seconds > 0 for seconds in [*measured.values(), *calibration.values()])
    scale = refresh["calibration_scale"]
    margin = refresh["minimum_multiplier"]
    assert scale >= 1.0 and margin >= 2.2
    for name, seconds in measured.items():
        if name not in hosted_parallel_cases:
            assert case_seconds[name] >= ceil(margin * scale * seconds), name
    overhead = budgets["job_overhead_seconds"]
    assert type(overhead) is int and overhead >= 0
    budget_bytes = budgets["memory_budget_bytes"]
    assert budget_bytes == UNIT_MEMORY_BUDGET_BYTES
    top_peaks = budgets["toplevel_memory_peak_bytes"]
    measured_tops = budgets["memory_peak_measurements"]["measured_toplevels"]
    unit_toplevels = {TEST_REGISTRY[name].hdl_toplevel_module for name in UNIT_TESTS}
    assert top_peaks.keys() == unit_toplevels, (
        "update toplevel_memory_peak_bytes for unit toplevels"
    )
    assert measured_tops.keys() <= unit_toplevels
    for top, entry in top_peaks.items():
        assert isinstance(entry, dict) and set(entry) == {"bytes", "source"}, (
            top,
            entry,
        )
        pk = entry["bytes"]
        src = entry["source"]
        assert type(pk) is int and pk > 0, (top, entry)
        assert src in {"measured", "assumed"}, (top, entry)
        if src == "measured":
            assert top in measured_tops, (top, "marked measured without measurement")
            assert pk == measured_tops[top]["planned_peak_bytes"], (top, entry)
        else:
            assert top not in measured_tops, (top, "measured toplevel marked assumed")
    for name, entry in budgets.get("case_memory_peak_bytes", {}).items():
        pk = entry["bytes"] if isinstance(entry, dict) else entry
        assert name in nodeids and type(pk) is int and pk > 0, (name, entry)
    peak_bytes_by_node = _cocotb_memory_peaks(list(nodeids.values()))
    for name, rss_bytes in hosted_parallel_rss.items():
        peak = peak_bytes_by_node[nodeids[name]]
        assert peak is not None and peak >= rss_bytes, (name, peak, rss_bytes)
    toggle_budgets = json.loads(TOGGLE_BUDGET_FILE.read_text())["bram"]
    toggle_unit_rows = {
        row["shard"]["name"]: row["shard"]
        for row in job_matrix(coverage_only=True)["include"]
        if row["shard"]["name"].startswith("Unit Tests")
    }
    unit_planned = budgets["shard_planned_seconds"]
    assert set(unit_planned) == {
        "Unit Tests A",
        "Unit Tests B",
        "Unit Tests C",
        "Unit Tests D",
        "Unit Tests E",
        "Unit Tests F",
        "Unit Tests G",
        "Unit Tests H",
        "Unit Tests I",
        "Unit Tests J",
    }
    for job in jobs:
        cases = [name for name, matches in selected.items() if matches == [job["name"]]]
        assert cases, job["name"]
        expected_workers = min(UNIT_WORKERS, len(cases))
        workers = int(job.get("workers", 1))
        assert workers == expected_workers, job["name"]
        memory_budget = job.get("memory_budget_bytes")
        assert memory_budget == UNIT_MEMORY_BUDGET_BYTES, job["name"]
        assert toggle_unit_rows[job["name"]]["workers"] == expected_workers
        assert (
            toggle_unit_rows[job["name"]]["memory_budget_bytes"]
            == UNIT_MEMORY_BUDGET_BYTES
        )
        peaks = [peak_bytes_by_node[nodeids[name]] for name in cases]
        worst_mem, unrecorded = worst_case_concurrent_memory_bytes(
            peaks, workers, memory_budget
        )
        assert unrecorded == 0, job["name"]
        assert worst_mem <= memory_budget, (job["name"], worst_mem, memory_budget)
        # Cases measured in hosted parallel Clang CI (workers=3, already -j1 for
        # light/medium builds and -j4 under heavy-build.lock for heavy builds)
        # scale from 3 to 4 workers via UNIT_PARALLEL_3_TO_4_FACTOR. Cases
        # without a passing hosted parallel measurement (failed or new shards)
        # retain the serial-to-parallel UNIT_PARALLEL_FACTOR.
        mem_tasks = []
        for name, pk in zip(cases, peaks, strict=True):
            hosted = Decimal(case_seconds[name])
            if name in hosted_parallel_cases:
                factor = (
                    Decimal("1.00")
                    if workers <= recorded_parallel_workers
                    else UNIT_PARALLEL_3_TO_4_FACTOR
                )
            elif name in measured:
                hosted = Decimal(
                    ceil(Decimal(str(scale)) * Decimal(str(measured[name])))
                )
                factor = (
                    Decimal("1.00") if workers <= 1 else REAL_PROGRAM_PARALLEL_FACTOR
                )
            else:
                factor = Decimal("1.00") if workers <= 1 else UNIT_PARALLEL_FACTOR
            mem_tasks.append((hosted, hosted * factor, pk, name))
        exec_s = int(memory_parallel_plan_seconds(mem_tasks, workers, memory_budget))
        planned = overhead + exec_s
        assert unit_planned[job["name"]] == planned, (
            job["name"],
            unit_planned[job["name"]],
            planned,
        )
        timeout = job.get("timeout_minutes", 360) * 60
        assert planned < timeout * 80 // 100, (job["name"], planned, timeout)
        assert 5 * timeout >= 11 * planned, (job["name"], planned, timeout)
        # Unit coverage is identical in regular and manual toggle runs.
        assert toggle_budgets[job["name"]]["observed_seconds"] == planned


def test_control_hazard_storm_budget() -> None:
    """Cover the hosted Clang measurement and both cold local memory peaks."""
    case = "control_hazard_storm"
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    measurement = next(
        record
        for record in reversed(budgets["local_measurements"])
        if case in record["measured_seconds"]
    )
    reserved = budgets["case_memory_peak_bytes"][case]
    for mode in ("standard", "random_start"):
        seconds = Decimal(str(measurement[f"{mode}_measured_seconds"][case]))
        assert seconds > 0
        peak = measurement[f"{mode}_cgroup_memory_peak_bytes"][case]
        assert 0 < peak <= reserved
    hosted = budgets["hosted_parallel_measurements"]
    hosted_s = Decimal(str(hosted["case_seconds"][case]))
    hosted_rss = hosted["case_rss_peak_bytes"][case]
    assert 0 < hosted_rss <= reserved
    assert budgets["case_seconds"][case] >= ceil(hosted_s)


def test_cached_store_vector_budget() -> None:
    """Cover the hosted Clang peak and keep heavy builds apart in Unit Tests H."""
    case = "l0_cached_store_vector"
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    measurement = next(
        record
        for record in reversed(budgets["local_measurements"])
        if case in record["measured_seconds"]
    )
    hosted = budgets["hosted_parallel_measurements"]
    hosted_s = Decimal(str(hosted["case_seconds"][case]))
    hosted_rss = hosted["case_rss_peak_bytes"][case]
    assert hosted_s > 0
    assert budgets["case_seconds"][case] >= ceil(hosted_s)
    (row,) = (
        row
        for row in VERILATOR_MATRIX["include"]
        if row["shard"]["name"] == "Unit Tests H"
    )
    nodes = {
        name: f"tests/test_run_cocotb.py::TestUnitTests::test_unit[{name}]"
        for name in registry_tests(row)
    }
    peaks = _cocotb_memory_peaks(list(nodes.values()))
    reserved = peaks.pop(nodes[case])
    assert reserved is not None
    assert 0 < measurement["container_memory_peak_bytes"][case] <= reserved
    assert 0 < hosted_rss <= reserved
    # No other heavy full-core build (cpu_top/frost/platform_top) fits beside
    # this vector cpu_top build under the 11.5 GB concurrent memory cap.
    for name, node in nodes.items():
        if name == case:
            continue
        peak = peaks[node]
        assert peak is not None, node
        if TEST_REGISTRY[name].hdl_toplevel_module in (
            HEAVY_LOCAL_BUILD_TOPLEVELS - {"cpu_tb"}
        ):
            assert reserved + peak > UNIT_MEMORY_BUDGET_BYTES, node


def test_cached_store_aliases_budget() -> None:
    """Cover the hosted Clang peak and keep heavy builds apart in Unit Tests I."""
    case = "l0_cached_store_aliases"
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    measurement = next(
        record
        for record in reversed(budgets["local_measurements"])
        if case in record["measured_seconds"]
    )
    hosted = budgets["hosted_parallel_measurements"]
    hosted_s = Decimal(str(hosted["case_seconds"][case]))
    hosted_rss = hosted["case_rss_peak_bytes"][case]
    assert hosted_s > 0
    assert budgets["case_seconds"][case] >= ceil(hosted_s)
    (row,) = (
        row
        for row in VERILATOR_MATRIX["include"]
        if row["shard"]["name"] == "Unit Tests I"
    )
    nodes = {
        name: f"tests/test_run_cocotb.py::TestUnitTests::test_unit[{name}]"
        for name in registry_tests(row)
    }
    assert case in nodes
    peaks = _cocotb_memory_peaks(list(nodes.values()))
    reserved = peaks.pop(nodes[case])
    assert reserved is not None
    for field in (
        "container_memory_peak_bytes",
        "standard_cgroup_memory_peak_bytes",
        "random_start_cgroup_memory_peak_bytes",
    ):
        assert 0 < measurement[field][case] <= reserved, field
    assert 0 < hosted_rss <= reserved
    # No other heavy full-core build (cpu_top/frost/platform_top) fits beside
    # this vector cpu_top build under the 11.5 GB concurrent memory cap.
    for name, node in nodes.items():
        if name == case:
            continue
        peak = peaks[node]
        assert peak is not None, node
        if TEST_REGISTRY[name].hdl_toplevel_module in (
            HEAVY_LOCAL_BUILD_TOPLEVELS - {"cpu_tb"}
        ):
            assert reserved + peak > UNIT_MEMORY_BUDGET_BYTES, node


def test_physical_map_unit_allowances_cover_measured_time_and_memory() -> None:
    """Budget the PA56 and relocated-DDR benches from measured coverage runs."""
    cases = {"dmmu_pa56", "immu_pa56", "ptw_pa56", "ptw_relocated_ddr"}
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    measurement = next(
        record
        for record in reversed(budgets["local_measurements"])
        if cases <= record["measured_seconds"].keys()
    )
    hosted = budgets["hosted_parallel_measurements"]
    nodes = {
        case: f"tests/test_run_cocotb.py::TestUnitTests::test_unit[{case}]"
        for case in cases
    }
    peaks = _cocotb_memory_peaks(list(nodes.values()))
    for case, node in nodes.items():
        hosted_s = Decimal(str(hosted["case_seconds"][case]))
        assert hosted_s > 0, case
        assert budgets["case_seconds"][case] >= ceil(hosted_s), case
        peak = peaks[node]
        observed_peak = max(
            measurement["container_memory_peak_bytes"][case],
            hosted["case_rss_peak_bytes"][case],
        )
        assert peak is not None and 0 < observed_peak <= peak, case


@pytest.mark.parametrize(
    "cases",
    [
        {
            "cluster_alias_redirect",
            "cluster_alias_two_fetch_progress",
            "coherence_home_progress_cpu",
            "cpu_top_memory_errors",
            "memory_cdc_late_alias_core_reset",
            "rs_reserve_one",
            "tomasulo_issue_default",
            "tomasulo_issue_split",
            "uart_mmio_repro",
            "uart_rx_backpressure",
        },
        {"dma_cdc_reset", "dma_cdc_reset_seeded"},
        {"vec_dot_fp_all", "vec_dot_fp_pair"},
    ],
)
def test_directed_unit_regressions_keep_coverage_and_measured_allowances(
    cases: set[str],
) -> None:
    """Keep the promoted benches in covered unit jobs and budget measured runs."""
    for toggle in (False, True):
        selected = Counter(
            case
            for row in job_matrix(coverage_only=toggle)["include"]
            if row["mem_config"] == "bram"
            and "bram" in row["shard"]["coverage"]
            and row["shard"]["name"].startswith("Unit Tests")
            for case in registry_tests(row)
            if case in cases
        )
        assert selected == Counter(cases), (toggle, selected)

    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    hosted = budgets["hosted_parallel_measurements"]
    hosted_cases = hosted["case_seconds"]
    hosted_rss = hosted["case_rss_peak_bytes"]
    measurement = next(
        record
        for record in reversed(budgets["local_measurements"])
        if cases <= record.get("standard_measured_seconds", {}).keys()
    )
    multiplier = Decimal(str(measurement["allowance_multiplier"]))
    assert multiplier >= Decimal("2.2")
    nodes = {
        case: f"tests/test_run_cocotb.py::TestUnitTests::test_unit[{case}]"
        for case in cases
    }
    peaks = _cocotb_memory_peaks(list(nodes.values()))
    for case in cases:
        peak = peaks[nodes[case]]
        if case in hosted_cases:
            hosted_s = Decimal(str(hosted_cases[case]))
            assert hosted_s > 0, case
            assert budgets["case_seconds"][case] >= ceil(hosted_s), case
            assert peak is not None and 0 < hosted_rss[case] <= peak, case
            continue
        covered = Decimal(str(measurement["measured_seconds"][case]))
        standard = Decimal(str(measurement["standard_measured_seconds"][case]))
        assert min(covered, standard) > 0, case
        assert budgets["case_seconds"][case] >= ceil(
            multiplier * max(covered, standard)
        ), case
        for mode in ("coverage", "standard"):
            observed_peak = measurement[f"{mode}_peak_anon_bytes"][case]
            assert peak is not None and 0 < observed_peak <= peak, (mode, case)


@pytest.mark.parametrize("case", ["coherent_zero_c0", "coherent_zero_c0_link1"])
def test_c0_unit_allowance_matches_latest_measurements(case: str) -> None:
    """Budget each four-way C0 bench from its latest run in both build modes."""
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    scaled_seconds = []
    for mode, field in (
        ("standard", "standard_measured_seconds"),
        ("coverage", "measured_seconds"),
    ):
        measurement = next(
            (
                record
                for record in reversed(budgets["local_measurements"])
                if case in record.get(field, {})
            ),
            None,
        )
        assert measurement is not None, f"{case} is missing a {mode} measurement"
        seconds = Decimal(str(measurement[field][case]))
        multiplier = Decimal(str(measurement["allowance_multiplier"]))
        assert seconds > 0, (case, mode, seconds)
        assert multiplier >= Decimal("2.2"), (case, mode, multiplier)
        scaled_seconds.append(multiplier * seconds)

    expected = ceil(max(scaled_seconds))
    allowance = budgets["case_seconds"][case]
    assert allowance == expected, (
        f"{case} has a {allowance}s allowance, expected {expected}s"
    )


def test_store_buffer_unit_configurations() -> None:
    """Keep the standalone, wrapper and device-read checks in the unit shards."""
    for name in ("store_wbuf", "tomasulo_wrapper_wbuf", "cpu_top_writethrough"):
        assert name in UNIT_TESTS
        assert "--assert" in TEST_REGISTRY[name].verilator_extra_args
    wrapper = TEST_REGISTRY["tomasulo_wrapper_wbuf"]
    assert wrapper.hdl_toplevel_module == "tomasulo_wrapper"
    assert {
        "-GSTORE_WBUF=1",
        "-GCACHE_NORMAL_MEMORY=1",
        "-GCMO_HOME=1",
        "-GMEM_RESPONSE_ERRORS=1",
        "-GL0_CACHE_DEPTH=512",
        "-GL0_STORE_DEFER=1",
        "-GLQ_PROBE_LAUNCH=1",
    } <= set(wrapper.verilator_extra_args)
    cpu = TEST_REGISTRY["cpu_top_writethrough"]
    assert "-GCACHE_NORMAL_MEMORY=1" in cpu.verilator_extra_args
    assert "cocotb_tests.integration.test_cpu_top_writethrough" in (
        cpu.python_test_module.split(",")
    )


def test_vector_fp_coverage_allowances_and_assertions() -> None:
    """Keep measured coverage costs and executable RTL assertions in the CI plan."""
    cases = {
        *(
            f"vec_fp_exec{variant}_v{width}"
            for variant in ("", "_reg")
            for width in (128, 256, 512)
        ),
        "vec_fd_fma",
        "vec_fp_lane",
        "vec_fp_contexts",
        *(
            f"{prefix}_v{width}"
            for prefix in ("vec_fp_overlap", "vec_fp_overlap_reg", "vec_fp_vmu")
            for width in (128, 256, 512)
        ),
    }
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    measurements = budgets["coverage_measurements"]
    hosted_cases = budgets["hosted_parallel_measurements"]["case_seconds"]
    assert measurements["configuration"] == {
        "FROST_COVERAGE": "1",
        "FROST_COVERAGE_TOGGLE": "1",
        "FROST_VERILATOR_THREADS": "1",
        "assertions": True,
    }
    assert measurements["case_seconds"].keys() == cases
    for name, seconds in measurements["case_seconds"].items():
        assert seconds > 0
        if name in hosted_cases:
            assert budgets["case_seconds"][name] >= ceil(hosted_cases[name]), name
        else:
            assert budgets["case_seconds"][name] >= ceil(2.2 * seconds), name
        assert "--assert" in TEST_REGISTRY[name].verilator_extra_args, name


def test_shard_time_limits_stay_within_github_and_policy(
    real_program_shards: list[ProgramShard],
) -> None:
    """No real-program shard may exceed the 300-minute policy ceiling."""
    exceptions = [
        (shard.name, shard.tier, shard.timeout_minutes, shard.selected)
        for shard in real_program_shards
        if shard.timeout_minutes > TIMEOUT_CEILING_MINUTES
    ]
    assert exceptions == [], exceptions


def test_packed_shards_and_verilator_threads_assignment(
    real_program_shards: list[ProgramShard],
) -> None:
    """Verify packed shared-model shards and tier-aware Verilator thread selection."""
    by_key = {(shard.tier, shard.name): shard for shard in real_program_shards}
    for tier in ("bram", "ddr"):
        mem_bench = by_key[tier, "Memory and cache benchmarks"]
        assert mem_bench.workers == 4
        assert mem_bench.verilator_threads == 1
        assert not mem_bench.coverage
        assert mem_bench.timeout_minutes == DEFAULT_TIMEOUT_MINUTES
        assert mem_bench.cases == {
            "lq_stale_slot_probe",
            "cbo_zero_pages",
            "full_line_test",
            "node_reuse_test",
        }

        cm_long = by_key[tier, "CoreMark-PRO / long"]
        assert cm_long.workers == 3
        assert cm_long.verilator_threads == 1
        assert not cm_long.coverage
        assert cm_long.timeout_minutes == DEFAULT_TIMEOUT_MINUTES
        assert cm_long.cases == {
            "coremark_pro_core",
            "coremark_pro_loops",
            "coremark_pro_nnet",
        }

    assert by_key["bram", "Vector programs, CSR ordering"].coverage
    assert by_key["bram", "Vector programs, CSR ordering"].verilator_threads == 1
    assert not by_key["ddr", "Vector programs, CSR ordering"].coverage
    assert by_key["ddr", "Vector programs, CSR ordering"].verilator_threads == 4

    for coverage_only in (False, True):
        for row in job_matrix(coverage_only=coverage_only)["include"]:
            threads = row["verilator_threads"]
            assert type(threads) is int and threads in (1, 4), row
            if coverage_only:
                assert threads == 1, row
            if threads > 1:
                assert row["shard"].get("workers", 1) == 1, row
                assert row["mem_config"] not in row["shard"]["coverage"], row
                assert row["shard"].get("allow_verilator_threads", False) is True, row
                assert threads == 4, row


def test_home_service_counters_have_an_enabled_ci_owner() -> None:
    """The bench switch, RTL parameter and required XML cases must travel together."""
    owners = [
        config
        for row in job_matrix(coverage_only=False)["include"]
        if row["shard"]["name"].startswith("Unit Tests")
        for name in registry_tests(row)
        if (config := TEST_REGISTRY[name]).hdl_toplevel_module == "coherence_home"
        and dict(config.extra_env).get("FROST_TEST_SERVICE_COUNTERS") == "1"
        and "-GPERF_COUNTERS=1" in config.verilator_extra_args
    ]
    assert len(owners) == 1
    assert owners[0].python_test_module == "cocotb_tests.cache.test_coherence_home"
    assert dict(owners[0].extra_env)["COCOTB_TEST_FILTER"] == "service_counter_"
    assert set(owners[0].required_cases) == {
        "service_counter_windows",
        "service_counter_dma_sources",
        "service_counter_clean_recall",
    }


@pytest.mark.parametrize("second", ["", "<skipped/>", "<failure/>", "<error/>"])
def test_required_simulation_results(tmp_path: Path, second: str) -> None:
    """Require every selected function to run and pass."""
    from test_run_cocotb import check_simulation_report

    path = tmp_path / "results.xml"
    path.write_text(
        '<testsuite><testcase name="one"/><testcase name="two">'
        f"{second}</testcase></testsuite>"
    )
    if not second:
        check_simulation_report(path, ("one", "two"))
    else:
        with pytest.raises(RuntimeError):
            check_simulation_report(path, ("one", "two"))
    with pytest.raises(RuntimeError):
        check_simulation_report(path, ("one", "missing"))


def test_real_program_boot_count() -> None:
    """Boots must be positive, including the per-interrupt override."""
    assert real_program_runs() == 2
    assert real_program_runs(1) == 1
    assert real_program_runs(0, irq_cases=4) == 4
    for count in (0, -1):
        with pytest.raises(ValueError, match="at least one boot"):
            real_program_runs(count)
        with pytest.raises(ValueError, match="at least one boot"):
            real_program_runs(2, irq_cases=count)


PROFILE_LIMITS = {
    "rva23_u_exec": 500000,
    "rva23_u_state": 600000,
    "rva23_u_mem": 800000,
    "rva23_u_edge": 1000000,
    "walk_epoch_cross": 450000,
    "parcel_publish_16_32": 650000,
    "rva23_dma_progress": 250000,
    "operand_retirement": 500000,
}
RVA23_SHARD = "RVA23 privilege properties"
CLI_BENCHES = (
    "rva23_parcel_edges",
    "rva23_alias_device",
    "rva23_atomic_edges",
    "rva23_walk_edges",
)


@pytest.mark.parametrize("key", PROFILE_LIMITS)
def test_userspace_shard(
    key: str,
    program_nodes: dict[str, str],
    real_program_shards: list[ProgramShard],
    budgets: dict[str, Any],
) -> None:
    """Check ownership, clocks, reset count, shared model and measured headroom."""
    assert (
        program_nodes[key]
        == f"tests/test_run_cocotb.py::TestRealPrograms::test_real_program[{key}]".casefold()
    )
    assert key not in UNIT_TESTS and "[vec_" not in program_nodes[key]
    entry = TEST_REGISTRY[key]
    assert (
        entry.unit_shard is None
        and not entry.nic_mac_clocks
        and entry.rerun_after_reset
    )
    expected = TEST_REGISTRY["rva23_vm_test"].verilator_extra_args
    if key in ("rva23_u_state", "rva23_u_edge"):
        # These two signatures include Spike's complete base vtype.
        from suite_guard import BASE_RVV_ARGS

        i = expected.index("-GVECTOR=1")
        expected = (*expected[:i], *BASE_RVV_ARGS, *expected[i:])
    assert entry.verilator_extra_args == expected
    assert entry.verilator_extra_args.count("--assert") == 1
    assert dict(entry.extra_env) == {
        "COCOTB_MAX_CYCLES": str(PROFILE_LIMITS[key]),
        "FROST_RVA23_SUITE": key,
    }
    measurement = next(
        (
            run
            for run in reversed(budgets["local_measurements"])
            if run["program"] == key
        ),
        None,
    )
    assert measurement is not None, f"record local_measurements for {key}"
    limit = real_program_cycle_limit(key, dict(entry.extra_env))
    for tier in ("bram", "ddr"):
        (shard,) = (
            s for s in real_program_shards if s.tier == tier and key in s.selected
        )
        assert shard.name == "RVA23 privilege properties" and not shard.coverage
        assert shard.workers == 4 and shard.timeout_minutes == 240
        assert shard.cases == {"rva23_priv_test", "rva23_vm_test", *PROFILE_LIMITS}
        assert entry.required_cases == ("test_real_program",)
        assert limit == PROFILE_LIMITS[key]
        assert budgets["shard_planned_seconds"][tier][shard.name] < 8000
        seconds = measurement["measured_seconds"][tier]
        assert 0 < measurement["build_allowance_seconds"] < seconds
        if key == "rva23_u_exec":
            assert 0 < measurement["clean_seconds"][tier] <= seconds
            assert measurement["clean_peak_bytes"][tier] > 0
        cycles = measurement["measured_cycles"][tier]
        assert cycles > 0 and limit >= ceil(
            measurement["allowance_multiplier"] * cycles
        )


def _owners(shards: list[ProgramShard], tier: str, key: str) -> list[str]:
    """Name every job of one tier that executes ``key``."""
    return sorted(s.name for s in shards if s.tier == tier and key in s.cases)


@pytest.mark.parametrize("key", PROFILE_LIMITS)
def test_profile_program_exclusion_and_inclusion_are_both_required(
    key: str,
    program_nodes: dict[str, str],
    real_program_shards: list[ProgramShard],
) -> None:
    """A missing complement exclusion runs a program twice and a missing inclusion never."""
    for tier in ("bram", "ddr"):
        assert _owners(real_program_shards, tier, key) == [RVA23_SHARD]
    rows = copy.deepcopy(job_matrix(coverage_only=False)["include"])
    term = f"[{key}] or "
    # Both tiers share one shard definition; edit each definition once.
    complement = {
        id(row["shard"]): row["shard"]
        for row in rows
        if row["shard"]["name"].endswith(f"{COMPLEMENT})")
    }
    assert complement
    for shard in complement.values():
        assert term in shard["pytest_filter"]
        shard["pytest_filter"] = shard["pytest_filter"].replace(term, "")
    without_excl = _program_shards(rows, program_nodes)
    for tier in ("bram", "ddr"):
        assert _owners(without_excl, tier, key) == sorted([RVA23_SHARD, COMPLEMENT])
    rows = copy.deepcopy(job_matrix(coverage_only=False)["include"])
    profile = {
        id(row["shard"]): row["shard"]
        for row in rows
        if row["shard"]["name"].endswith(f"{RVA23_SHARD})")
    }
    assert profile
    for shard in profile.values():
        assert f" or [{key}]" in shard["pytest_filter"]
        shard["pytest_filter"] = shard["pytest_filter"].replace(f" or [{key}]", "")
    # The complement still excludes the key, so no job would run it.
    without_incl = _program_shards(rows, program_nodes)
    for tier in ("bram", "ddr"):
        assert _owners(without_incl, tier, key) == []


def test_rva23_plan_is_the_scheduler_bound_and_rejects_an_oversized_case(
    budgets: dict[str, Any],
) -> None:
    """The recorded plan uses four workers and 1.15 scaling and has real headroom."""
    key = "rva23_dma_progress"
    names = {"rva23_priv_test", "rva23_vm_test", *PROFILE_LIMITS}
    limit = DEFAULT_TIMEOUT_MINUTES * 60 * 5 // 9

    def planned(tier: str, costs: dict[str, int]) -> int:
        scaled = [Decimal(c) * REAL_PROGRAM_PARALLEL_FACTOR for c in costs.values()]
        overhead = budgets["job_overhead_seconds"][tier][RVA23_SHARD]
        return overhead + int(parallel_plan_seconds(scaled, 4))

    for tier in ("bram", "ddr"):
        costs = {n: budgets["case_seconds"][tier][n] for n in sorted(names)}
        assert len(costs) == 10
        recorded = budgets["shard_planned_seconds"][tier][RVA23_SHARD]
        assert planned(tier, costs) == recorded < limit
        assert planned(tier, {**costs, key: 7000}) >= limit
        shrunk = {n: c for n, c in costs.items() if n != key}
        assert planned(tier, shrunk) < recorded


@pytest.mark.parametrize("key", CLI_BENCHES)
def test_cli_benches_are_never_collected_by_ordinary_ci(
    key: str,
    tmp_path: Path,
    program_nodes: dict[str, str],
    real_program_shards: list[ProgramShard],
) -> None:
    """A CLI bench has no ordinary node, app, unit assignment or shard, and one XML case."""
    from test_run_cocotb import check_simulation_report

    entry = TEST_REGISTRY[key]
    assert not entry.include_in_pytest
    assert entry.app_name is None and entry.unit_shard is None
    assert entry.required_cases == (key,)
    assert entry.python_test_module == f"cocotb_tests.integration.test_{key}"
    assert key not in program_nodes and key not in REAL_PROGRAM_TESTS
    assert key not in UNIT_TESTS and key not in UNIT_TEST_PARAMS
    assert not any(key in s.selected for s in real_program_shards)
    assert not any(f"[{key}]" in node for node in program_nodes.values())
    path = tmp_path / "results.xml"
    ok = f'<testcase name="{key}"/>'
    path.write_text(f"<testsuite>{ok}</testsuite>")
    check_simulation_report(path, entry.required_cases)
    for body in (
        "",
        ok * 2,
        ok + '<testcase name="extra"/>',
        ok.replace("/>", "><skipped/></testcase>"),
        ok.replace("/>", "><failure/></testcase>"),
        '<testcase name="test_real_program"/>',
    ):
        path.write_text(f"<testsuite>{body}</testsuite>")
        with pytest.raises(RuntimeError):
            check_simulation_report(path, entry.required_cases)
    # A skipped extra case is not an executed case, so the one required case still decides.
    path.write_text(
        f'<testsuite>{ok}<testcase name="extra"><skipped/></testcase></testsuite>'
    )
    check_simulation_report(path, entry.required_cases)


def test_native_benchmark_allowlist_has_zero_cocotb_watchers(
    real_program_shards: list[ProgramShard],
) -> None:
    """Allowlisted programs need no cocotb-only watchers."""
    import ci_sim_plan
    from native_benchmark_runner import (
        NATIVE_CALIBRATED_VECTOR_TESTS,
        NATIVE_SCALAR_TESTS,
        NATIVE_VECTOR_STRING_APP,
        NATIVE_VECTOR_TESTS,
        use_native_benchmark,
    )

    assert len(NATIVE_SCALAR_TESTS) == 98
    assert len(NATIVE_VECTOR_TESTS) == 17
    assert len(NATIVE_CALIBRATED_VECTOR_TESTS) == 7
    cocotb_tests_dir = WORKFLOW.parents[2] / "verif" / "cocotb_tests"
    cocotb_sources = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(cocotb_tests_dir.rglob("*.py"))
    )
    real_program_source = (cocotb_tests_dir / "test_real_program.py").read_text(
        encoding="utf-8", errors="replace"
    )
    assert "program_controls" not in real_program_source
    forbidden_env_keys = frozenset(
        {
            "FROST_CPU_PERIOD_PS",
            "COCOTB_PLUSARGS",
            "FROST_CMO_DDR_CHECK",
            "FROST_MIDRESET",
            "FROST_IRQ_PRECISION_CHECK",
            "FROST_EXPECT_PERF_COUNTERS",
            "FROST_ARCH_VECTOR_VLEN",
            "FROST_RVA23_SUITE",
            "FROST_FULL_VISIBILITY",
            "FROST_HANG_PROBE",
            "FROST_UART_LINE_CHECK",
            "FROST_VEC_IRQ_LATENCY",
            "FROST_CRYPTO_IRQ_GRANT",
            "FROST_VEC_PERF_TRACE",
            "FROST_VEC_FP_PROFILE",
        }
    )
    calibration_tests = {
        str(row["shard"]["calibration_test"])
        for row in job_matrix(coverage_only=False)["include"]
        if "calibration_test" in row["shard"]
    }
    cov0_programs = {
        name
        for shard in real_program_shards
        if not shard.coverage
        for name in shard.selected
    }
    cov0_any_tier = {
        name
        for row in job_matrix(coverage_only=False)["include"]
        if row["shard"]["name"].startswith("Real Programs")
        and row["mem_config"] not in row["shard"].get("coverage", ())
        for name in (c.name for c in ci_sim_plan.collected_cases(row) if not c.skipped)
    }

    assert "coremark" not in NATIVE_SCALAR_TESTS
    random_start_tests = NATIVE_SCALAR_TESTS | NATIVE_VECTOR_TESTS
    for name in sorted(random_start_tests):
        assert name in TEST_REGISTRY, name
        cfg = TEST_REGISTRY[name]
        assert cfg.hdl_toplevel_module == "frost", name
        assert cfg.python_test_module == "cocotb_tests.test_real_program", name
        assert cfg.app_name is not None and cfg.app_name != "", name
        assert cfg.nic_mac_clocks is False, name
        assert name in cov0_any_tier, name
        env_map = dict(cfg.extra_env)
        assert not (set(env_map) & forbidden_env_keys), (name, env_map)
        assert env_map.get("FROST_RANDOM_START") != "0", (name, env_map)
        assert not any(
            tok in ("--no-assert", "--noassert", "-UFROST_SIM_ASSERTIONS")
            or tok.endswith(".vlt")
            for tok in cfg.verilator_extra_args
        ), (name, cfg.verilator_extra_args)
        assert name not in calibration_tests, name
        if name in ("vec_crypto_exec_test_v128", "vec_crypto_exec_test_v256"):
            assert cfg.app_name not in real_program_source, name
            assert name not in real_program_source, name
        else:
            assert cfg.app_name not in cocotb_sources, (
                f"allowlisted native test {name} (app {cfg.app_name}) is referenced in "
                "verif/cocotb_tests/"
            )
            assert name not in cocotb_sources, (
                f"allowlisted native test {name} is referenced in verif/cocotb_tests/"
            )
        assert use_native_benchmark(
            name,
            hdl_toplevel_module=cfg.hdl_toplevel_module,
            python_test_module=cfg.python_test_module,
            app_name=cfg.app_name,
            verilator_extra_args=cfg.verilator_extra_args,
            nic_mac_clocks=cfg.nic_mac_clocks,
            env=env_map,
        ), name

    # Calibrated RANDOM_START=0 vector benchmarks validate strictly via pure-UART
    # vector_pmu, vector_perf, and vector_perf_shapes.
    for app_key in ("vec_util_matrix", "vec_perf_bench", "vec_perf_bench_shapes"):
        assert real_program_source.count(f'app_name == "{app_key}"') == 1, app_key
        assert len(re.findall(rf"\b{app_key}\b", real_program_source)) == 1, app_key
    for name in sorted(NATIVE_CALIBRATED_VECTOR_TESTS):
        assert name in TEST_REGISTRY, name
        cfg = TEST_REGISTRY[name]
        assert cfg.hdl_toplevel_module == "frost", name
        assert cfg.python_test_module == "cocotb_tests.test_real_program", name
        assert cfg.app_name in (
            "vec_util_matrix",
            "vec_perf_bench",
            "vec_perf_bench_shapes",
        ), name
        assert cfg.rerun_after_reset is False, name
        assert cfg.nic_mac_clocks is False, name
        assert name not in calibration_tests, name
        assert name in cov0_programs, name
        env_map = dict(cfg.extra_env)
        assert env_map.get("FROST_RANDOM_START") == "0", (name, env_map)
        assert env_map.get("FROST_STARTUP_SWEEP") == "0", (name, env_map)
        assert not (set(env_map) & forbidden_env_keys), (name, env_map)
        assert not any(
            tok in ("--no-assert", "--noassert", "-UFROST_SIM_ASSERTIONS")
            or tok.endswith(".vlt")
            for tok in cfg.verilator_extra_args
        ), (name, cfg.verilator_extra_args)
        assert use_native_benchmark(
            name,
            hdl_toplevel_module=cfg.hdl_toplevel_module,
            python_test_module=cfg.python_test_module,
            app_name=cfg.app_name,
            verilator_extra_args=cfg.verilator_extra_args,
            nic_mac_clocks=cfg.nic_mac_clocks,
            env=env_map,
        ), name

    # All 1,338 vec_string_sweep CI cases validate strictly via pure-UART check_string_shard.
    assert real_program_source.count('app_name == "vec_string_sweep"') == 1
    assert real_program_source.count("vec_string_sweep") == 1
    vector_string_tests = [
        (part, width, part.test_name(width))
        for part in STRING_SHARDS
        for width in (128, 256, 512)
    ]
    assert len(vector_string_tests) == 1338
    for part, width, name in vector_string_tests:
        assert name in TEST_REGISTRY, name
        cfg = TEST_REGISTRY[name]
        assert cfg.hdl_toplevel_module == "frost", name
        assert cfg.python_test_module == "cocotb_tests.test_real_program", name
        assert cfg.app_name == NATIVE_VECTOR_STRING_APP, name
        assert cfg.rerun_after_reset is False, name
        assert cfg.nic_mac_clocks is False, name
        assert name not in calibration_tests, name
        assert name in cov0_programs, name
        env_map = dict(cfg.extra_env)
        assert env_map.get("FROST_STRING_SHARD") == part.name, (name, env_map)
        assert env_map.get("VLEN") == str(width), (name, env_map)
        assert env_map.get("FROST_VERILATOR_THREADS") == "1", (name, env_map)
        assert not (set(env_map) & forbidden_env_keys), (name, env_map)
        assert name not in cocotb_sources, name
        assert use_native_benchmark(
            name,
            hdl_toplevel_module=cfg.hdl_toplevel_module,
            python_test_module=cfg.python_test_module,
            app_name=cfg.app_name,
            verilator_extra_args=cfg.verilator_extra_args,
            nic_mac_clocks=cfg.nic_mac_clocks,
            env=env_map,
        ), name

    # Verify full-sweep local vec_string_v* and bf16 legacy entries stay off native.
    for excluded in (
        "vec_string_v128",
        "vec_string_v256",
        "vec_string_v512",
        "bf16_legacy_vec_csr_order_test_v256",
        "bf16_legacy_vec_perf_bench_shapes_v256",
    ):
        cfg = TEST_REGISTRY[excluded]
        assert not use_native_benchmark(
            excluded,
            hdl_toplevel_module=cfg.hdl_toplevel_module,
            python_test_module=cfg.python_test_module,
            app_name=cfg.app_name,
            verilator_extra_args=cfg.verilator_extra_args,
            nic_mac_clocks=cfg.nic_mac_clocks,
            env=dict(cfg.extra_env),
        ), excluded
