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

"""Plan the random-start samples of every program in the CI matrices.

A job runs one startup sweep with a fixed time allocation, shared by the build
configurations of its programs, so the samples each program gets depend on how
the programs are grouped into jobs and on the settings CI gives the job. This
module plans each program's samples per build the way CI does, from the
workflow's own step environment, for the ordinary matrix and the toggle
coverage matrix. tests/test_ci_job_order.py compares the result with
tests/fixtures/ci_startup_samples.json.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

MODES = ("ordinary", "toggle")
PREFIXES = ("FROST_", "COCOTB_", "SIM_")
RUN_STEP_PREFIX = "Run Cocotb"
# Seeds only name a draw; the plan does not depend on them.
FIXED_SEED = "startup-floor"
TOGGLE_TIMEOUT_SECONDS = "2400"

# Settings that CI computes from the matrix row, as the workflow writes them.
# The text is pinned so that a changed expression fails until this model is
# updated with it.
PINNED_EXPRESSIONS = {
    "FROST_COCOTB_MEM_CONFIG": "${{ matrix.mem_config }}",
    "FROST_STARTUP_SWEEP": "${{ !startsWith(matrix.shard.name, 'Unit Tests') && '1' || '0' }}",
    "FROST_STARTUP_SEEDS": "${{ matrix.shard.startup_seeds[matrix.mem_config] || '' }}",
    "FROST_COVERAGE": "${{ contains(matrix.shard.coverage, matrix.mem_config) && '1' || '0' }}",
    "FROST_COVERAGE_TOGGLE": (
        "${{ (startsWith(matrix.shard.name, 'Unit Tests') || "
        "(github.event_name == 'workflow_dispatch' && inputs.toggle_coverage && "
        "contains(matrix.shard.coverage, matrix.mem_config))) && '1' || '0' }}"
    ),
    "FROST_VERILATOR_THREADS": "${{ matrix.verilator_threads }}",
    "FROST_STARTUP_TIMEOUT_SEC": (
        "${{ github.event_name == 'workflow_dispatch' && inputs.toggle_coverage && "
        "contains(matrix.shard.coverage, matrix.mem_config) && "
        "!startsWith(matrix.shard.name, 'Unit Tests') && '2400' || '' }}"
    ),
}
# Settings whose expressions only name a draw, a run, or something the plan
# does not read.
UNMODELLED = frozenset(
    {
        "FROST_DDR_MODEL_SEED",
        "FROST_STARTUP_SEED_BASE",
        "FROST_RANDOM_START_SEED",
        "FROST_REUSE_FORCE",
        "FROST_REUSE_RUN_URL",
        "FROST_REUSE_COMMIT",
        "FROST_REUSE_REF",
        "FROST_REUSE_NO_RTL",
        "FROST_SIM_REUSE_FORCE",
        "COCOTB_COREMARK_PROGRESS_INTERVAL",
        "COCOTB_WORKERS",
        "COCOTB_MEMORY_BUDGET_BYTES",
    }
)


def _words(text: str) -> str:
    return " ".join(text.split())


def workflow_environment(workflow: dict[str, Any]) -> dict[str, str]:
    """Return the FROST, COCOTB and SIM settings of the ordinary Cocotb job step.

    Literal values are returned as written. A value computed from the matrix is
    given as its expression text, to be resolved per row.
    """
    job = workflow["jobs"]["test-verilator"]
    step = next(
        s for s in job["steps"] if s.get("name", "").startswith(RUN_STEP_PREFIX)
    )
    merged: dict[str, str] = {}
    for layer in (workflow.get("env", {}), job.get("env", {}), step.get("env", {})):
        for key, value in layer.items():
            if key.startswith(PREFIXES):
                merged[key] = str(value)
    return merged


def effective_environment(
    settings: dict[str, str], row: dict[str, Any], mode: str
) -> dict[str, str]:
    """Resolve the workflow's settings for one matrix row, as CI sets them."""
    tier, shard = row["mem_config"], row["shard"]
    unit = shard["name"].startswith("Unit Tests")
    covered = tier in shard["coverage"]
    toggle = mode == "toggle" and covered
    resolved = {
        "FROST_COCOTB_MEM_CONFIG": tier,
        "FROST_STARTUP_SWEEP": "0" if unit else "1",
        "FROST_STARTUP_SEEDS": str(shard.get("startup_seeds", {}).get(tier, "")),
        "FROST_COVERAGE": "1" if covered else "0",
        "FROST_COVERAGE_TOGGLE": "1" if unit or toggle else "0",
        "FROST_VERILATOR_THREADS": str(row.get("verilator_threads", 1)),
        "FROST_STARTUP_TIMEOUT_SEC": TOGGLE_TIMEOUT_SECONDS
        if toggle and not unit
        else "",
    }
    environment = {}
    for key, value in settings.items():
        if "${{" not in value:
            environment[key] = value
        elif key in PINNED_EXPRESSIONS:
            if _words(value) != _words(PINNED_EXPRESSIONS[key]):
                raise AssertionError(
                    f"{key} is now {_words(value)!r}; update the model in "
                    "tests/ci_startup_plan.py to match"
                )
            environment[key] = resolved[key]
        elif key in ("FROST_STARTUP_SEED_BASE", "FROST_RANDOM_START_SEED"):
            environment[key] = FIXED_SEED
        elif key not in UNMODELLED:
            raise AssertionError(
                f"{key} is set from an expression the startup plan does not model; "
                "add it to tests/ci_startup_plan.py"
            )
    return {key: value for key, value in environment.items() if value != ""}


def matrix_rows(mode: str) -> list[dict[str, Any]]:
    """Return the rows of one test-verilator matrix mode."""
    from ci_verilator import job_matrix

    rows: list[dict[str, Any]] = job_matrix(coverage_only=mode == "toggle")["include"]
    return rows


def _program_count(name: str, stored: dict[str, object]) -> int:
    """Return the samples per build the program runs with, 0 without a sweep.

    This is the runtime's own choice (random_start_sweep.effective_plan) from
    the program's environment, including its registry overrides of
    FROST_STARTUP_SWEEP and FROST_STARTUP_SEEDS.
    """
    import random_start_sweep as sweep
    from test_run_cocotb import CocotbRunner

    runner = CocotbRunner.for_test(name)
    try:
        environment = runner.setup_environment()
        if not sweep.startup_sweep_enabled(runner.hdl_toplevel_module, environment):
            return 0
        arguments = environment["FROST_VERILATOR_EXTRA_ARGS"]
        plan = sweep.effective_plan(
            dict(stored),
            environment,
            sweep.startup_seed_cost(environment),
            not runner.uses_native_benchmark(environment)
            and sweep.has_assertion_controls(arguments),
        )
        return int(plan["count"])
    finally:
        runner.restore_environment()


_PLAN_JOB_CACHE: dict[Any, dict[str, int]] = {}


def plan_job(
    row: dict[str, Any],
    environment: dict[str, str],
    scratch: Path,
    patch: pytest.MonkeyPatch,
) -> dict[str, int]:
    """Return a job's sample counts with fresh scratch and a scoped environment."""
    import ci_sim_plan
    import random_start_sweep as sweep
    from native_benchmark_runner import ISOLATED_NATIVE_BUILD_ENV_VARS
    from test_run_cocotb import TEST_REGISTRY

    shard = row["shard"]
    names = ci_sim_plan.registry_tests(row)
    workers = min(int(shard.get("workers", 1)), len(names))
    plan_path = scratch / "startup_sweep/plan.json"
    plan_path.unlink(missing_ok=True)
    if environment.get("FROST_STARTUP_SWEEP") != "1":
        return dict.fromkeys(names, 0)
    cache_key = (
        tuple(names),
        workers,
        tuple(sorted(environment.items())),
        tuple(
            (key, os.environ.get(key))
            for key in sorted(
                ISOLATED_NATIVE_BUILD_ENV_VARS
                | {"WAVES", "NUMBER_OF_CPU_CORES", "PYTHON_CPU_COUNT"}
            )
            if key not in environment and not key.startswith(PREFIXES)
        ),
        tuple((name, TEST_REGISTRY[name]) for name in names),
        sweep.STARTUP_BUDGET_SECONDS,
        sweep.STARTUP_TIMEOUT_SECONDS,
        sweep.FULL_SWEEP_TIMEOUT_SECONDS,
        sweep.CONTROL_STARTS,
        sweep.NATIVE_STARTUP_SEED_COST,
        tuple(sorted(sweep.STARTUP_PARALLEL_CONTENTION_FACTOR.items())),
    )
    cached = _PLAN_JOB_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)
    with patch.context() as job_patch:
        for key in list(os.environ):
            if key.startswith(PREFIXES):
                job_patch.delenv(key)
        for key, value in environment.items():
            job_patch.setenv(key, value)
        job_patch.setattr(sweep, "__file__", str(scratch / "random_start_sweep.py"))
        job_patch.setenv("FROST_PARALLEL_WORKERS", str(workers))
        sweep.plan_startup_sweeps(names, parallel_workers=workers)
        if not plan_path.exists():
            result = dict.fromkeys(names, 0)
        else:
            stored = json.loads(plan_path.read_text())
            result = {name: _program_count(name, stored) for name in names}
    _PLAN_JOB_CACHE[cache_key] = result
    return dict(result)


def current_plans(
    workflow: dict[str, Any],
    scratch: Path,
    patch: pytest.MonkeyPatch,
    modes: tuple[str, ...] = MODES,
) -> dict[str, dict[str, dict[str, int]]]:
    """Plan every program of each mode as CI would, per tier.

    A program in several jobs gets the least of their sample counts.
    """
    settings = workflow_environment(workflow)
    plans: dict[str, dict[str, dict[str, int]]] = {}
    for mode in modes:
        per_tier: dict[str, dict[str, int]] = {"bram": {}, "ddr": {}}
        for row in matrix_rows(mode):
            environment = effective_environment(settings, row, mode)
            found = plan_job(row, environment, scratch, patch)
            tier = per_tier[row["mem_config"]]
            for name, seeds in found.items():
                tier[name] = min(seeds, tier.get(name, seeds))
        plans[mode] = per_tier
    return plans


def shortfalls(
    plans: dict[str, dict[str, dict[str, int]]], fixture: dict[str, Any]
) -> list[str]:
    """List every way the plans fall short of the fixture's baseline."""
    problems = []
    for mode, per_tier in plans.items():
        for tier, programs in per_tier.items():
            floors = fixture["floors"].get(mode, {}).get(tier, {})
            idle = set(fixture["no_sweep"].get(mode, {}).get(tier, []))
            overlap = set(floors) & idle
            problems += [
                f"{mode}/{tier}/{n}: in floors and no_sweep" for n in sorted(overlap)
            ]
            for name in sorted(set(programs) - set(floors) - idle):
                problems.append(
                    f"{mode}/{tier}/{name}: in the matrix, not in the fixture"
                )
            for name in sorted((set(floors) | idle) - set(programs)):
                problems.append(
                    f"{mode}/{tier}/{name}: in the fixture, not in the matrix"
                )
            for name, wanted in sorted(floors.items()):
                got = programs.get(name)
                if got is not None and got < wanted:
                    problems.append(
                        f"{mode}/{tier}/{name}: plans {got} samples per build, "
                        f"baseline {wanted}"
                    )
    return problems


def merged_fixture(
    old: dict[str, Any],
    plans: dict[str, dict[str, dict[str, int]]],
    *,
    allow_reduction: bool,
) -> dict[str, Any]:
    """Return the fixture for the plans, refusing to lower or drop a floor unasked."""
    new: dict[str, Any] = {
        "baseline": old["baseline"],
        "floors": {},
        "no_sweep": {},
    }
    refused = []
    for mode, per_tier in plans.items():
        new["floors"][mode] = {}
        new["no_sweep"][mode] = {}
        for tier, programs in per_tier.items():
            before = old["floors"].get(mode, {}).get(tier, {})
            # A floor stays at the baseline; only programs new to the fixture
            # take their floor from the current plan.
            new["floors"][mode][tier] = {
                n: before.get(n, s) for n, s in sorted(programs.items()) if s
            }
            new["no_sweep"][mode][tier] = sorted(
                n for n, s in programs.items() if not s
            )
            for name, wanted in before.items():
                got = programs.get(name, 0)
                if got < wanted:
                    refused.append(f"{mode}/{tier}/{name}: {wanted} -> {got}")
    if refused and not allow_reduction:
        raise SystemExit(
            "refusing to lower the baseline without --allow-reduction:\n  "
            + "\n  ".join(refused)
        )
    return new
