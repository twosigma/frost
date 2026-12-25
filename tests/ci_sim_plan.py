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


"""Plan simulator artifacts from the test registry and CI job matrices."""

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import astuple, dataclass
import json
import os
from pathlib import Path
from typing import Any

from _pytest.mark.expression import Expression

from ci_config import (
    PROFILES,
    ConfigProfile,
    enabled_profiles,
    profile_verilator_args,
    resolve_profile,
    secondary_profile,
    tier2_profiles,
    validate_profiles,
)
from ci_matrix import expand_matrix, workflow, workflow_jobs
from ci_sim_models import (
    IMAGE_DEFAULT_SIM_CXX,
    group,
    normalize_simulation_compiler,
    settings,
)
from ci_sim_reuse import Checkout, KeyMaker, SimulationJob, main_plan, push_context
from ci_verilator import aperture_matrix, job_matrix, tier1_matrix, tier3_matrix
from rvv_ci import SLICES, matrix as rvv_matrix
from suite_guard import X3_VECTOR_ARGS
from test_run_cocotb import (
    DDR_TIER_EXCLUDE,
    REAL_PROGRAM_TEST_PARAMS,
    TEST_REGISTRY,
    UNIT_TEST_PARAMS,
    CocotbRunConfig,
    app_build_directory_name,
)
from test_testrig import (
    DEFAULT_DDR_CAPACITY_LOG2_BYTES,
    simulator_config,
    wfi,
)


def shard_filter(shard: dict, tier: str) -> str:
    """Resolve the base selector and any tier-specific extension as in CI."""
    base: str = shard["pytest_filter"]
    extra = shard.get("pytest_filter_extra", {}).get(tier)
    return f"({base}) or ({extra})" if extra else base


@dataclass(frozen=True)
class Case:
    """A test that pytest collects for a Cocotb row."""

    name: str
    # The node id, the parameters, and each mark's name and arguments. The marks
    # of the test function and of its class are in the runner's code.
    node: str
    values: tuple[Any, ...]
    marks: tuple[Any, ...]
    # The test is collected, but skips itself in the row's memory tier.
    skipped: bool


def collected_cases(row: dict) -> list[Case]:
    """Apply the row's pytest expressions to the registry, in collection order."""
    tier, shard = row["mem_config"], row["shard"]
    mark = Expression.compile(shard["pytest_mark"])
    keyword = Expression.compile(shard_filter(shard, tier))
    cases = []
    for params, node in (
        (REAL_PROGRAM_TEST_PARAMS, "TestRealPrograms::test_real_program"),
        (UNIT_TEST_PARAMS, "TestUnitTests::test_unit"),
    ):
        for param in params:
            name = str(param.values[0])
            marks = {"cocotb", "slow", *(m.name for m in param.marks)}
            nodeid = f"tests/test_run_cocotb.py::{node}[{param.id}]"
            text = nodeid.casefold()

            def matches_mark(k: str, /, **kwargs: str | int | bool | None) -> bool:
                return not kwargs and k in marks

            def matches_name(k: str, /, **kwargs: str | int | bool | None) -> bool:
                return not kwargs and k.casefold() in text

            if mark.evaluate(matches_mark) and keyword.evaluate(matches_name):
                cases.append(
                    Case(
                        name,
                        nodeid,
                        tuple(param.values),
                        tuple((m.name, m.args, dict(m.kwargs)) for m in param.marks),
                        tier == "ddr" and name in DDR_TIER_EXCLUDE,
                    )
                )
    return cases


def registry_tests(row: dict) -> list[str]:
    """Return the tests that a Cocotb row runs."""
    return [case.name for case in collected_cases(row) if not case.skipped]


def config_for(
    test: CocotbRunConfig,
    env: dict[str, str],
    *,
    profile: ConfigProfile | None = None,
) -> dict[str, str]:
    """Apply the registry (and optional configuration profile) overrides to env.

    The plan runs outside the image, so it names the compiler instead of
    looking for one on PATH: FROST_SIM_CXX, or clang++ when unset or empty.
    When ``profile`` is supplied, ``profile.verilator_extra_args`` is appended
    after ``test.verilator_extra_args`` to match ``CocotbRunner._raw_arguments``
    verbatim when CI exports ``FROST_VERILATOR_EXTRA_ARGS`` for the profile.
    """
    merged = (
        {**env, **dict(test.extra_env)}
        if profile is None
        else {**dict(profile.env), **env, **dict(test.extra_env)}
    )
    raw_compiler = merged.get("FROST_SIM_CXX", os.environ.get("FROST_SIM_CXX", ""))
    if isinstance(raw_compiler, str) and not raw_compiler.strip(" \t\n\r\v\f"):
        compiler = IMAGE_DEFAULT_SIM_CXX
    else:
        compiler = normalize_simulation_compiler(raw_compiler)
    merged["FROST_SIM_CXX"] = compiler
    if profile is None:
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (*test.verilator_extra_args, merged.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        ).strip()
    else:
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (
                *test.verilator_extra_args,
                *profile.verilator_extra_args,
                merged.get("FROST_VERILATOR_EXTRA_ARGS", ""),
            )
        ).strip()
    return settings(test.hdl_toplevel_module, merged)


def cocotb_jobs(
    jobs: dict,
    *,
    full: bool = True,
    toggle: bool = False,
    event: str = "push",
    pa_width_sweep: bool = False,
) -> Iterator[tuple[str, str, list[dict[str, str]]]]:
    """List the elaborations requested by each selected CI cocotb job."""
    if full or toggle:
        # First use determines bundle names, model order and download lists.
        # A scheduling refresh must leave these identical.
        rows = expand_matrix(job_matrix(coverage_only=toggle))
        for row in sorted(rows, key=lambda row: row["artifact_index"]):
            tier, shard = row["mem_config"], row["shard"]
            unit = shard["name"].startswith("Unit Tests")
            covered = tier in shard["coverage"]
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(int(covered)),
                "FROST_COVERAGE_TOGGLE": str(int(unit or (toggle and covered))),
                "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
            }
            yield (
                "test-verilator",
                f"{tier}/{shard['name']}",
                [config_for(TEST_REGISTRY[name], env) for name in registry_tests(row)],
            )
    if not full:
        return
    for row in aperture_matrix(sweep=pa_width_sweep)["include"]:
        capacity, shard = row["capacity_gib"], row["shard"]
        env = {
            "FROST_RANDOM_START": str(int(shard["name"] != "Unit boundaries")),
            "FROST_COVERAGE": str(int(capacity in shard["coverage"])),
            "SIM_FAST_MAINT": str(int((capacity, shard["name"]) != (1, "Bare access"))),
        }
        yield (
            "test-pa-width",
            f"{capacity}/{shard['name']}",
            [config_for(TEST_REGISTRY[name], env) for name in row["tests"]],
        )
    default = CocotbRunConfig("cocotb_tests.test_real_program", "frost")
    for job in (
        "test-arch-compliance",
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
    ):
        for index, row in enumerate(expand_matrix(jobs[job]["strategy"]["matrix"])):
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row.get("coverage", 0)),
            }
            if row.get("extensions") == "Zfa_H":
                env["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(X3_VECTOR_ARGS)
            yield job, str(index), [config_for(default, env)]
    for row in expand_matrix(jobs["test-testrig"]["strategy"]["matrix"]):
        env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": str(row["coverage"])}
        cases = [
            config_for(simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None), env)
        ]
        if row["shard"] == 1:
            cases.append(
                config_for(
                    simulator_config(
                        DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                        None,
                        wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                    ),
                    env,
                )
            )
        yield "test-testrig", str(row["shard"]), cases
    if event in ("push", "pull_request"):
        for row in expand_matrix(jobs["test-testrig-vector"]["strategy"]["matrix"]):
            env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
            yield (
                "test-testrig-vector",
                f"{row['vlen']}/{row['shard']}",
                [
                    config_for(
                        simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, row["vlen"]),
                        env,
                    )
                ],
            )
    yield (
        "test-native",
        "live",
        [
            config_for(TEST_REGISTRY[name], {})
            for name in ("hello_world", "hello_world", "coremark")
        ],
    )


def plan(
    full: bool,
    vectors: list[dict],
    *,
    toggle: bool = False,
    event: str = "push",
    pa_width_sweep: bool = False,
    image_root: Path | None = None,
) -> tuple[list[dict], dict]:
    """Group repeated builds into artifacts downloaded by the same jobs."""
    jobs = workflow_jobs()
    checkout = Path(__file__).resolve().parents[1]
    configs = {}
    consumers: dict[str, dict] = defaultdict(dict)
    counts: Counter[str] = Counter()
    for job, label, cases in cocotb_jobs(
        jobs, full=full, toggle=toggle, event=event, pa_width_sweep=pa_width_sweep
    ):
        keys = []
        for config in cases:
            # TestRIG embeds absolute HDL paths in the Verilator arguments.
            # Hash and export the paths seen by both builders and consumers.
            if image_root is not None and image_root != checkout:
                config = {
                    key: value.replace(f"{checkout}/", f"{image_root}/")
                    for key, value in config.items()
                }
            key = group(config)
            configs[key] = config
            keys.append(key)
        # Each native comparison cleans first. Other jobs keep matching builds
        # between cases, including unit benches that only run in their own job.
        counts.update(
            key
            for index, key in enumerate(keys)
            if job == "test-native" or not index or keys[index - 1] != key
        )
        consumers[job][label] = sorted(set(keys))
    producers = [
        {"key": key, "config": config}
        for key, config in configs.items()
        if counts[key] > 1
    ]
    for job_rows in consumers.values():
        for label, keys in job_rows.items():
            job_rows[label] = {
                "shared": [key for key in keys if counts[key] > 1],
                "local": [key for key in keys if counts[key] == 1],
            }
    # The Spike corner shards each build an assertion-enabled simulator locally.
    regular_counts = Counter(
        row["vlen"] for row in vectors if row.get("mode") != "corners"
    )
    for width in dict.fromkeys(row["vlen"] for row in vectors):
        count = regular_counts[width]
        key = f"rvv-{width}"
        consumers["test-rvv"][str(width)] = {
            "shared": [key] if count > 1 else [],
            "local": [],
        }
        if count > 1:
            producers.append({"key": key, "vlen": width})
    # Put configurations used by the same jobs together. The two unit jobs
    # can exchange their common small benches in one upload and download.
    bundles: dict[tuple, list] = defaultdict(list)
    for model in producers:
        users = tuple(
            (job, label)
            for job, labels in consumers.items()
            for label, request in labels.items()
            if model["key"] in request["shared"]
        )
        bundles[users].append(model)
    matrix = []
    for users, models in bundles.items():
        artifact = "sim-" + models[0]["key"]
        for job, label in users:
            consumers[job][label].setdefault("artifacts", []).append(artifact)
        matrix.append({"artifact": artifact, "models": models})
    return matrix, consumers


def calibration_row(row: dict) -> bool:
    """Return whether a Cocotb row captures the calibration trace of its commit."""
    return row["mem_config"] == "bram" and "calibration_test" in row["shard"]


def reuse_rows(
    jobs: dict[str, Any], vectors: list[dict]
) -> Iterator[tuple[str, str, dict]]:
    """List the rows of a push that can reuse a pass.

    Each one is the job's whole matrix row, which the job checks.
    """
    for row in expand_matrix(job_matrix(coverage_only=False)):
        if not calibration_row(row):
            label = f"{row['mem_config']}/{row['shard']['name']}"
            yield "test-verilator", label, row
    for row in aperture_matrix()["include"]:
        yield "test-pa-width", f"{row['capacity_gib']}/{row['shard']['name']}", row
    for job in (
        "test-arch-compliance",
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
    ):
        for index, row in enumerate(expand_matrix(jobs[job]["strategy"]["matrix"])):
            yield job, str(index), row
    for row in expand_matrix(jobs["test-testrig-vector"]["strategy"]["matrix"]):
        yield "test-testrig-vector", f"{row['vlen']}/{row['shard']}", row
    for row in vectors:
        yield "test-rvv", f"{row['vlen']}-{row['mode']}-{row['part']}", row


def keyed_row(job: str, row: dict, index: int) -> dict:
    """Return the part of a matrix row that enters its key."""
    if job == "test-verilator":
        # The artifact name does not change what the job simulates.
        return {k: v for k, v in row.items() if k != "artifact_index"}
    # The report finds each vector shard's archive by its index.
    return {**row, "index": index} if job == "test-rvv" else row


def reuse_jobs(jobs: dict[str, Any], vectors: list[dict]) -> list[SimulationJob]:
    """Describe the jobs of a push that can reuse a pass."""
    builds = {(job, label): cases for job, label, cases in cocotb_jobs(jobs)}
    positions: Counter[str] = Counter()
    found = []
    for job, label, row in reuse_rows(jobs, vectors):
        # The aperture rows start the runner for each of their tests. Pytest
        # collects the tests of the Cocotb rows.
        cases = collected_cases(row) if job == "test-verilator" else []
        tests = [case.name for case in cases if not case.skipped]
        if job == "test-pa-width":
            tests = row["tests"]
        found.append(
            SimulationJob(
                job,
                label,
                keyed_row(job, row, positions[job]),
                builds.get((job, label), []),
                {name: TEST_REGISTRY[name] for name in tests},
                frozenset(
                    app_build_directory_name(app)
                    for name in tests
                    if (app := TEST_REGISTRY[name].app_name)
                ),
                collected=tuple(astuple(case) for case in cases),
                skipped={
                    case.name: TEST_REGISTRY[case.name]
                    for case in cases
                    if case.skipped
                },
                matrix=row,
            )
        )
        positions[job] += 1
    return found


def push_vectors() -> list[dict]:
    """Return the vector shards of a push."""
    return rvv_matrix("rotation", 0, "", SLICES)


def key_maker(checkout: Checkout, context: dict[str, Any]) -> KeyMaker:
    """Read the checkout's workflow and registry for the keys of a push."""
    return KeyMaker(checkout, workflow(), context, TEST_REGISTRY)


def reuse_plan(
    vectors: list[dict], context: dict[str, Any], reuse: bool
) -> dict[str, Any]:
    """Return what each job sees, and its key and seed if it can reuse passes."""
    maker = key_maker(Checkout(Path(__file__).resolve().parents[1]), context)
    fresh = [
        f"test-verilator/{row['mem_config']}/{row['shard']['name']}"
        for row in expand_matrix(job_matrix(coverage_only=False))
        if calibration_row(row)
    ]
    jobs = reuse_jobs(maker.workflow["jobs"], vectors)
    return main_plan(maker, jobs, fresh, reuse)


def parse_vectors(value: str) -> list[dict]:
    """Decode the rvv_ci matrix JSON, or treat an empty skipped output as none."""
    if not value.strip():
        return []
    return list(json.loads(value)["include"])


def _bundle_model_jobs(
    job_cases: Iterable[tuple[str, str, list[dict[str, str]]]],
    *,
    artifact_prefix: str,
    image_root: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Group shared simulator models for secondary/weekly tiers with scoped names."""
    checkout = Path(__file__).resolve().parents[1]
    configs: dict[str, dict[str, str]] = {}
    consumers: dict[str, dict[str, Any]] = defaultdict(dict)
    counts: Counter[str] = Counter()
    for job, label, cases in job_cases:
        keys: list[str] = []
        for config in cases:
            if image_root is not None and image_root != checkout:
                config = {
                    key: value.replace(f"{checkout}/", f"{image_root}/")
                    for key, value in config.items()
                }
            key = group(config)
            configs[key] = config
            keys.append(key)
        counts.update(
            key for index, key in enumerate(keys) if not index or keys[index - 1] != key
        )
        consumers[job][label] = sorted(set(keys))

    producers = [
        {"key": key, "config": config}
        for key, config in configs.items()
        if counts[key] > 1
    ]
    for job_rows in consumers.values():
        for label, keys in job_rows.items():
            job_rows[label] = {
                "shared": [key for key in keys if counts[key] > 1],
                "local": [key for key in keys if counts[key] == 1],
            }

    bundles: dict[tuple[tuple[str, str], ...], list[dict[str, Any]]] = defaultdict(list)
    for model in producers:
        users = tuple(
            (job, label)
            for job, labels in consumers.items()
            for label, request in labels.items()
            if model["key"] in request["shared"]
        )
        bundles[users].append(model)

    matrix: list[dict[str, Any]] = []
    for users, models in bundles.items():
        artifact = f"{artifact_prefix}{models[0]['key']}"
        for job, label in users:
            consumers[job][label].setdefault("artifacts", []).append(artifact)
        matrix.append({"artifact": artifact, "models": models})

    distinct_models = [{"key": key, "config": configs[key]} for key in sorted(configs)]
    return matrix, dict(consumers), distinct_models


def plan_secondary(
    profiles: Sequence[ConfigProfile] = PROFILES,
    *,
    image_root: Path | None = None,
) -> dict[str, Any]:
    """Plan Tier-1 secondary regression and Tier-2 elaboration outputs."""
    validate_profiles(profiles)
    t1 = secondary_profile(profiles)
    t2 = tier2_profiles(profiles)

    t2_rows = [
        {
            "config_profile": profile.name,
            "display_name": profile.display_name,
            "elab_top": profile.elab_top,
            "verilator_extra_args": profile_verilator_args(profile),
            "slang_defines": " ".join(profile.slang_defines).strip(),
            "profile_env": dict(profile.env),
        }
        for profile in t2
    ]
    tier2_matrix: dict[str, Any] = {"include": t2_rows} if t2_rows else {}

    if t1 is None:
        return {
            "tier1_active": False,
            "tier1_profile": "",
            "tier1_identity_check": False,
            "tier1_verilator_matrix": {},
            "tier1_testrig_matrix": {},
            "tier1_unit_matrix": {},
            "tier1_sim_matrix": {},
            "tier1_testrig_sim_matrix": {},
            "tier1_sim_consumers": {},
            "tier1_model_configs": {},
            "tier2_matrix": tier2_matrix,
        }

    t1_verilator = tier1_matrix(t1)
    t1_extra = profile_verilator_args(t1)
    t1_env = dict(t1.env)
    t1_sail = t1_env.get("FROST_SAIL_RISCV_SIM", "")
    t1_testrig_rows = [
        {
            "shard": shard,
            "coverage": 0,
            "config_profile": t1.name,
            "verilator_extra_args": t1_extra,
            "profile_env": t1_env,
            "sail_sim": t1_sail,
        }
        for shard in (1, 2, 3, 4)
    ]
    t1_unit_rows = (
        [
            {
                "config_profile": t1.name,
                "verilator_extra_args": t1_extra,
                "profile_env": t1_env,
                "pytest_mark": t1.tier1_unit_mark,
            }
        ]
        if t1.tier1_unit_mark
        else []
    )

    plain_env = {
        "FROST_RANDOM_START": "1",
        "FROST_COVERAGE": "0",
        "FROST_COVERAGE_TOGGLE": "0",
    }
    program_jobs = [
        (
            "test-verilator-tier1",
            f"{row['mem_config']}/{row['shard']['name']}",
            [
                config_for(TEST_REGISTRY[name], plain_env, profile=t1)
                for name in registry_tests(row)
            ],
        )
        for row in sorted(
            t1_verilator["include"], key=lambda item: item["artifact_index"]
        )
    ]
    testrig_env = {"FROST_RANDOM_START": "1", "FROST_COVERAGE": "0"}
    testrig_jobs = []
    for row in t1_testrig_rows:
        cases = [
            config_for(
                simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None),
                testrig_env,
                profile=t1,
            )
        ]
        if row["shard"] == 1:
            cases.append(
                config_for(
                    simulator_config(
                        DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                        None,
                        wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                    ),
                    testrig_env,
                    profile=t1,
                )
            )
        testrig_jobs.append(("test-testrig-tier1", str(row["shard"]), cases))

    prefix = f"sim-t1-{t1.name}-"
    prog_matrix, prog_consumers, prog_distinct = _bundle_model_jobs(
        program_jobs, artifact_prefix=prefix, image_root=image_root
    )
    tr_matrix, tr_consumers, _ = _bundle_model_jobs(
        testrig_jobs, artifact_prefix=prefix, image_root=image_root
    )

    t1_apps = sorted(
        {
            app_build_directory_name(app)
            for row in t1_verilator["include"]
            for name in registry_tests(row)
            if (app := TEST_REGISTRY[name].app_name)
        }
    )
    t1_tests = sorted(
        {name for row in t1_verilator["include"] for name in registry_tests(row)}
    )
    combined_sim = [*prog_matrix, *tr_matrix]
    return {
        "tier1_active": True,
        "tier1_profile": t1.name,
        "tier1_identity_check": t1.identity_check,
        "tier1_verilator_matrix": t1_verilator if t1_verilator["include"] else {},
        "tier1_testrig_matrix": {"include": t1_testrig_rows},
        "tier1_unit_matrix": {"include": t1_unit_rows} if t1_unit_rows else {},
        "tier1_sim_matrix": {"include": combined_sim} if combined_sim else {},
        "tier1_testrig_sim_matrix": {"include": tr_matrix} if tr_matrix else {},
        "tier1_sim_consumers": {**prog_consumers, **tr_consumers},
        "tier1_model_configs": {
            "models": prog_distinct,
            "apps": t1_apps,
            "tests": t1_tests,
        },
        "tier2_matrix": tier2_matrix,
    }


def plan_tier3(
    profiles: Sequence[ConfigProfile] = PROFILES,
    *,
    config_profile: str = "all",
    include_purecap: bool = True,
    image_root: Path | None = None,
) -> dict[str, Any]:
    """Plan the standalone weekly/manual Tier-3 and Tier-2 sweep matrices."""
    validate_profiles(profiles)
    selected = config_profile.strip() or "all"
    if selected == "all":
        scalar_profiles = [p for p in enabled_profiles(profiles) if p.tier == 1]
        purecap_profiles = (
            [p for p in enabled_profiles(profiles) if p.tier == 2]
            if include_purecap
            else []
        )
    else:
        chosen = resolve_profile(selected, profiles=profiles)
        if chosen.tier == 2:
            scalar_profiles = []
            purecap_profiles = [chosen] if include_purecap else []
        else:
            scalar_profiles = [chosen]
            purecap_profiles = []

    jobs = workflow_jobs()
    tier0_arch = list(expand_matrix(jobs["test-arch-compliance"]["strategy"]["matrix"]))
    tier0_riscv_tests = list(
        expand_matrix(jobs["test-riscv-tests"]["strategy"]["matrix"])
    )
    tier0_riscv_bench = list(
        expand_matrix(jobs["test-riscv-benchmarks"]["strategy"]["matrix"])
    )
    tier0_riscv_torture = list(
        expand_matrix(jobs["test-riscv-torture"]["strategy"]["matrix"])
    )
    tier0_testrig = list(expand_matrix(jobs["test-testrig"]["strategy"]["matrix"]))

    verilator_rows: list[dict[str, Any]] = []
    pa_width_rows: list[dict[str, Any]] = []
    arch_rows: list[dict[str, Any]] = []
    riscv_rows: list[dict[str, Any]] = []
    testrig_rows: list[dict[str, Any]] = []
    sim_matrix: list[dict[str, Any]] = []
    sim_consumers: dict[str, dict[str, Any]] = defaultdict(dict)

    default_program = CocotbRunConfig("cocotb_tests.test_real_program", "frost")
    zfa_h_program = CocotbRunConfig(
        "cocotb_tests.test_real_program",
        "frost",
        verilator_extra_args=X3_VECTOR_ARGS,
    )

    for profile in scalar_profiles:
        extra = profile_verilator_args(profile)
        p_env = dict(profile.env)
        sail = p_env.get("FROST_SAIL_RISCV_SIM", "")
        profile_job_cases: list[tuple[str, str, list[dict[str, str]]]] = []

        # 1. Tier-3 Verilator (BRAM scalar + DDR scalar + non-empty unit shards)
        t3_verilator = tier3_matrix(profile)["include"]
        verilator_rows.extend(t3_verilator)
        for row in sorted(t3_verilator, key=lambda item: item["artifact_index"]):
            tier, shard = row["mem_config"], row["shard"]
            unit = shard["name"].startswith("Unit Tests")
            covered = tier in shard["coverage"]
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(int(covered)),
                "FROST_COVERAGE_TOGGLE": str(int(unit)),
            }
            profile_job_cases.append(
                (
                    "test-verilator-tier3",
                    f"{profile.name}/{tier}/{shard['name']}",
                    [
                        config_for(TEST_REGISTRY[name], env, profile=profile)
                        for name in registry_tests(row)
                    ],
                )
            )

        # 2. Tier-3 PA boundary aperture rows (15 rows)
        for row in aperture_matrix(sweep=False)["include"]:
            capacity, shard = row["capacity_gib"], row["shard"]
            pa_width_rows.append(
                {
                    **row,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                }
            )
            env = {
                "FROST_RANDOM_START": str(int(shard["name"] != "Unit boundaries")),
                "FROST_COVERAGE": str(int(capacity in shard["coverage"])),
                "SIM_FAST_MAINT": str(
                    int((capacity, shard["name"]) != (1, "Bare access"))
                ),
            }
            profile_job_cases.append(
                (
                    "test-pa-width-tier3",
                    f"{profile.name}/{capacity}/{shard['name']}",
                    [
                        config_for(TEST_REGISTRY[name], env, profile=profile)
                        for name in row["tests"]
                    ],
                )
            )

        # 3. Tier-3 Architecture compliance (10 scalar rows; 11 if supports_vector)
        filtered_arch = [
            row
            for row in tier0_arch
            if profile.supports_vector or row.get("extensions") != "Zfa_H"
        ]
        for idx, row in enumerate(filtered_arch):
            arch_rows.append(
                {
                    **row,
                    "row_index": idx,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                }
            )
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row.get("coverage", 0)),
            }
            cfg = zfa_h_program if row.get("extensions") == "Zfa_H" else default_program
            profile_job_cases.append(
                (
                    "test-arch-tier3",
                    f"{profile.name}/{idx}",
                    [config_for(cfg, env, profile=profile)],
                )
            )

        # 4. Tier-3 riscv-tests (5) + benchmarks (4) + torture (3) = 12 rows
        combined_riscv = [
            *[
                {
                    **row,
                    "kind": "tests",
                    "display": f"riscv-tests ({row.get('label') or row['suites']} / {row['mem_config']} / {row['env']})",
                }
                for row in tier0_riscv_tests
            ],
            *[
                {
                    **row,
                    "kind": "benchmarks",
                    "coverage": 0,
                    "display": f"riscv-benchmarks ({row['benchmarks']} / {row['mem_config']})",
                }
                for row in tier0_riscv_bench
            ],
            *[
                {
                    **row,
                    "kind": "torture",
                    "display": f"riscv-torture ({row['mem_config']}{' / paged' if row.get('paged') else ''})",
                }
                for row in tier0_riscv_torture
            ],
        ]
        for idx, row in enumerate(combined_riscv):
            riscv_rows.append(
                {
                    **row,
                    "row_index": idx,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                }
            )
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row.get("coverage", 0)),
            }
            profile_job_cases.append(
                (
                    "test-riscv-tier3",
                    f"{profile.name}/{idx}",
                    [config_for(default_program, env, profile=profile)],
                )
            )

        # 5. Tier-3 scalar TestRIG (4 shards, 3 covered, base + shard-1 wfi)
        for row in tier0_testrig:
            testrig_rows.append(
                {
                    **row,
                    "config_profile": profile.name,
                    "verilator_extra_args": extra,
                    "profile_env": p_env,
                    "sail_sim": sail,
                }
            )
            env = {
                "FROST_RANDOM_START": "1",
                "FROST_COVERAGE": str(row["coverage"]),
            }
            cases = [
                config_for(
                    simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None),
                    env,
                    profile=profile,
                )
            ]
            if row["shard"] == 1:
                cases.append(
                    config_for(
                        simulator_config(
                            DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                            None,
                            wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                        ),
                        env,
                        profile=profile,
                    )
                )
            profile_job_cases.append(
                ("test-testrig-tier3", f"{profile.name}/{row['shard']}", cases)
            )

        p_matrix, p_consumers, _ = _bundle_model_jobs(
            profile_job_cases,
            artifact_prefix=f"sim-t3-{profile.name}-",
            image_root=image_root,
        )
        sim_matrix.extend(p_matrix)
        for job_name, labels in p_consumers.items():
            sim_consumers[job_name].update(labels)

    tier2_weekly_rows = [
        {
            "config_profile": profile.name,
            "display_name": profile.display_name,
            "elab_top": profile.elab_top,
            "verilator_extra_args": profile_verilator_args(profile),
            "slang_defines": " ".join(profile.slang_defines).strip(),
            "profile_env": dict(profile.env),
            "software_abi": profile.software_abi,
            "sail_sim": dict(profile.env).get("FROST_SAIL_RISCV_SIM", ""),
        }
        for profile in purecap_profiles
    ]
    profile_rows = [
        {"config_profile": profile.name, "display_name": profile.display_name}
        for profile in scalar_profiles
    ]

    return {
        "tier3_active": bool(scalar_profiles or purecap_profiles),
        "tier3_sim_matrix": {"include": sim_matrix} if sim_matrix else {},
        "tier3_sim_consumers": dict(sim_consumers),
        "tier3_verilator_matrix": {"include": verilator_rows} if verilator_rows else {},
        "tier3_pa_width_matrix": {"include": pa_width_rows} if pa_width_rows else {},
        "tier3_arch_matrix": {"include": arch_rows} if arch_rows else {},
        "tier3_riscv_matrix": {"include": riscv_rows} if riscv_rows else {},
        "tier3_testrig_matrix": {"include": testrig_rows} if testrig_rows else {},
        "tier2_weekly_matrix": (
            {"include": tier2_weekly_rows} if tier2_weekly_rows else {}
        ),
        "tier3_profiles": {"include": profile_rows} if profile_rows else {},
    }


def _emit_github_outputs(values: Iterable[tuple[str, Any]]) -> None:
    """Print GitHub Actions key=value output lines with compact JSON for objects."""
    for name, value in values:
        if isinstance(value, bool):
            encoded = "true" if value else "false"
        elif isinstance(value, str):
            encoded = value
        else:
            encoded = json.dumps(value, separators=(",", ":"))
        print(f"{name}={encoded}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--secondary",
        action="store_true",
        help="Plan Tier-1 secondary and Tier-2 elaboration outputs",
    )
    mode.add_argument(
        "--tier3",
        action="store_true",
        help="Plan standalone weekly/manual Tier-3 and Tier-2 sweep outputs",
    )
    parser.add_argument("--full", choices=["true", "false"], default=None)
    parser.add_argument("--toggle", choices=["true", "false"], default="false")
    parser.add_argument("--event", default="push")
    parser.add_argument("--vectors", default="")
    parser.add_argument("--pa-width-sweep", choices=["true", "false"], default="false")
    parser.add_argument(
        "--image-root", type=Path, help="Checkout path in the build image"
    )
    parser.add_argument(
        "--reuse",
        choices=["true", "false"],
        default="false",
        help="Reuse main's passes",
    )
    parser.add_argument("--tools-id", default="")
    parser.add_argument("--main-lifetime", default="")
    parser.add_argument("--main-block", default="")
    parser.add_argument(
        "--config-profile",
        default="all",
        help="Target profile slug or 'all' for --tier3",
    )
    parser.add_argument(
        "--include-purecap",
        choices=["true", "false"],
        default="true",
        help="Include enabled Tier-2 purecap profiles for --tier3",
    )
    args = parser.parse_args()
    if args.secondary:
        planned_secondary = plan_secondary(image_root=args.image_root)
        _emit_github_outputs(planned_secondary.items())
    elif args.tier3:
        planned_tier3 = plan_tier3(
            config_profile=args.config_profile,
            include_purecap=args.include_purecap == "true",
            image_root=args.image_root,
        )
        _emit_github_outputs(planned_tier3.items())
    else:
        if args.full is None:
            parser.error("--full is required unless --secondary or --tier3 is set")
        pa_width_sweep = (
            args.full == "true"
            and args.event == "workflow_dispatch"
            and args.toggle == "false"
            and args.pa_width_sweep == "true"
        )
        matrix, consumers = plan(
            args.full == "true",
            parse_vectors(args.vectors),
            toggle=args.toggle == "true",
            event=args.event,
            pa_width_sweep=pa_width_sweep,
            image_root=args.image_root,
        )
        keys: dict[str, Any] = {"planned": False, "enabled": False}
        reuse = args.reuse == "true"
        if reuse and (args.event != "push" or args.full != "true"):
            parser.error("--reuse applies only to a push that runs the full set")
        if args.full == "true" and args.event in ("push", "pull_request"):
            # The jobs of a pull request see the same files as those of main.
            context = push_context(
                *(
                    (args.tools_id, args.main_lifetime, args.main_block)
                    if reuse
                    else ("none", "none", "0")
                )
            )
            keys = reuse_plan(parse_vectors(args.vectors), context, reuse)
        for name, value in (
            ("pa_width_matrix", aperture_matrix(sweep=pa_width_sweep)),
            ("sim_matrix", {"include": matrix} if matrix else {}),
            ("sim_consumers", consumers),
            ("sim_keys", keys),
        ):
            print(f"{name}=" + json.dumps(value, separators=(",", ":")))
