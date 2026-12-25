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
from collections.abc import Iterator
from dataclasses import astuple, dataclass
import json
import os
from pathlib import Path
from typing import Any

from _pytest.mark.expression import Expression

from ci_matrix import expand_matrix, workflow, workflow_jobs
from ci_sim_models import (
    IMAGE_DEFAULT_SIM_CXX,
    group,
    normalize_simulation_compiler,
    settings,
)
from ci_sim_reuse import Checkout, KeyMaker, SimulationJob, main_plan, push_context
from ci_verilator import aperture_matrix, job_matrix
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


def config_for(test: CocotbRunConfig, env: dict[str, str]) -> dict[str, str]:
    """Apply the registry overrides to the environment of this job.

    The plan runs outside the image, so it names the compiler instead of
    looking for one on PATH: FROST_SIM_CXX, or clang++ when unset or empty.
    """
    merged = {**env, **dict(test.extra_env)}
    raw_compiler = merged.get("FROST_SIM_CXX", os.environ.get("FROST_SIM_CXX", ""))
    if isinstance(raw_compiler, str) and not raw_compiler.strip(" \t\n\r\v\f"):
        compiler = IMAGE_DEFAULT_SIM_CXX
    else:
        compiler = normalize_simulation_compiler(raw_compiler)
    merged["FROST_SIM_CXX"] = compiler
    merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
        (*test.verilator_extra_args, merged.get("FROST_VERILATOR_EXTRA_ARGS", ""))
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", choices=["true", "false"], required=True)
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
    args = parser.parse_args()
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
