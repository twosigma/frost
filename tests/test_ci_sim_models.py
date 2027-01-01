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


"""Check run-local simulator selection, compatibility, and failure visibility."""

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
import functools
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from subprocess_workers import bounded_subprocess_workers
from ci_matrix import expand_matrix, workflow as load_workflow, workflow_jobs
import ci_sim_models as models
import ci_sim_plan
from ci_sim_plan import (
    cocotb_jobs,
    config_for,
    parse_vectors,
    plan,
    plan_case_for,
    registry_tests,
)
from ci_startup_plan import workflow_environment
import ci_transfers
from ci_verilator import aperture_matrix, job_matrix
from native_benchmark_runner import (
    native_model_key,
    native_model_spec,
    use_native_benchmark,
)
from rvv_ci import matrix
from suite_guard import X3_VECTOR_ARGS
from test_native_sim import UNSEEDED_COCOTB_STRIP_ENV
from test_run_cocotb import TEST_REGISTRY, CocotbRunConfig, CocotbRunner
from test_rvv_ci import job_condition
from test_testrig import DEFAULT_DDR_CAPACITY_LOG2_BYTES, simulator_config, wfi
from vector_string_shards import STRING_CI_NAMES

WORKFLOW = models.ROOT / ".github/workflows/ci.yml"
RVY_DEFAULT = "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
FAST_PYTHON_WEIGHT = 55.0
CONSUMER_JOBS = (
    "test-verilator",
    "test-pa-width",
    "test-arch-compliance",
    "test-riscv-tests",
    "test-riscv-benchmarks",
    "test-riscv-torture",
    "test-testrig",
    "test-testrig-vector",
    "test-native",
    "test-rvv",
)
RAW_DOCKER_CONSUMERS = (
    "test-arch-compliance",
    "test-riscv-tests",
    "test-riscv-benchmarks",
    "test-riscv-torture",
)


@pytest.fixture(autouse=True)
def _unset_compiler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve the compiler from what each test sets, not the caller's shell."""
    monkeypatch.delenv("FROST_SIM_CXX", raising=False)
    monkeypatch.delenv(models.RUNTIME_SWITCH, raising=False)
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)
    monkeypatch.delenv("CXX", raising=False)


def _assert_plan_consistent(
    producers: list[dict], consumers: dict
) -> dict[str, list[str]]:
    built = {
        bundle["artifact"]: [m["key"] for m in bundle["models"]] for bundle in producers
    }
    counts = Counter(model for bundle in built.values() for model in bundle)
    if producers:
        assert set(counts.values()) == {1}
    for shards in consumers.values():
        for selection in shards.values():
            req_shared = set(selection["shared"])
            provided = [
                model
                for artifact in selection.get("artifacts", [])
                for model in built[artifact]
            ]
            assert len(provided) == len(set(provided))
            assert req_shared <= set(provided)
            assert all(
                set(built[artifact]) & req_shared
                for artifact in selection.get("artifacts", [])
            )
            assert not counts.keys() & set(selection["local"])
            assert not req_shared & set(selection["local"])
    return built


def test_shared_models_match_the_consumers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each requested artifact has one producer across all workflow event scopes."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    producers, consumers = plan(True, matrix("rotation", 1, "", 20), event="push")
    _assert_plan_consistent(producers, consumers)
    assert set(consumers) == set(CONSUMER_JOBS)
    arch_rows = workflow_jobs()["test-arch-compliance"]["strategy"]["matrix"]["include"]
    covered_idx = str(next(i for i, r in enumerate(arch_rows) if r["coverage"] == 1))
    plain_idx = str(next(i for i, r in enumerate(arch_rows) if r["coverage"] == 0))
    covered = consumers["test-arch-compliance"][covered_idx]["shared"]
    plain = consumers["test-arch-compliance"][plain_idx]["shared"]
    assert len(covered) == len(plain) == 1 and covered != plain
    assert consumers["test-riscv-tests"]["0"]["shared"] == covered
    assert consumers["test-riscv-benchmarks"]["0"]["shared"] == plain
    assert consumers["test-rvv"]["512"]["shared"] == ["rvv-512"]
    # Each string job uses the same three single-threaded random-start native models
    # packed into one shared artifact bundle (rolling back to cocotb under =0).
    string_models = {
        native_model_key(
            native_model_spec(
                {
                    "FROST_VERILATOR_THREADS": "1",
                    "FROST_NATIVE_CXX": "clang++",
                    "FROST_VERILATOR_EXTRA_ARGS": f"-GVECTOR=1 -GVLEN={width}",
                }
            )
        )
        for width in (128, 256, 512)
    }
    for name in STRING_CI_NAMES:
        selection = consumers["test-verilator"][f"bram/Real Programs ({name})"]
        assert set(selection["shared"]) == string_models
        assert len(selection["artifacts"]) == 1
        assert not selection["local"]
    assert len(consumers["test-testrig"]["1"]["shared"]) == 1
    assert len(consumers["test-testrig"]["1"]["local"]) == 1
    assert (
        consumers["test-testrig"]["2"]["shared"]
        == consumers["test-testrig"]["4"]["shared"]
        == consumers["test-testrig"]["1"]["shared"]
    )
    assert not consumers["test-testrig"]["3"]["shared"]
    assert len(consumers["test-testrig"]["3"]["local"]) == 1
    for width in ("128", "256", "512"):
        core_entry = consumers["test-testrig-vector"][f"{width}/core"]
        seg_entry = consumers["test-testrig-vector"][f"{width}/segment"]
        ext_entry = consumers["test-testrig-vector"][f"{width}/ext"]
        assert len(core_entry["shared"]) == 1 and not core_entry["local"]
        assert core_entry["artifacts"] == [f"sim-{core_entry['shared'][0]}"]
        assert seg_entry == core_entry
        assert ext_entry == core_entry
    assert len(consumers["test-native"]["live"]["shared"]) == 1
    assert len(consumers["test-native"]["live"]["local"]) == 1

    # Manual regular CI omits test-testrig-vector and runs one vector slice.
    manual_producers, manual_consumers = plan(
        True, matrix("rotation", 1, ""), event="workflow_dispatch"
    )
    _assert_plan_consistent(manual_producers, manual_consumers)
    assert "test-testrig-vector" not in manual_consumers
    assert all(not row["shared"] for row in manual_consumers["test-rvv"].values())

    # Manual toggle coverage shares models across its covered shards.
    toggle_producers, toggle_consumers = plan(
        False, [], toggle=True, event="workflow_dispatch"
    )
    _assert_plan_consistent(toggle_producers, toggle_consumers)
    assert set(toggle_consumers) == {"test-verilator"}
    assert len(toggle_consumers["test-verilator"]) == len(
        job_matrix(coverage_only=True)["include"]
    )
    assert toggle_producers

    # Single-slice vector dispatch has zero shared models; complete shares all three.
    single, vector_jobs = plan(
        False, matrix("rotation", 1, "0"), event="workflow_dispatch"
    )
    assert not single and set(vector_jobs) == {"test-rvv"}
    complete, complete_jobs = plan(
        False, matrix("complete", 1, ""), event="workflow_dispatch"
    )
    _assert_plan_consistent(complete, complete_jobs)
    assert {m["vlen"] for b in complete for m in b["models"]} == {128, 256, 512}


def _planned_case_key(case: dict[str, Any]) -> str:
    """Return the artifact key for either a native or cocotb planned case."""
    if "native" in case:
        return native_model_key(case["native"])
    return models.group(case)


def test_every_full_push_cocotb_execution_is_assigned_once() -> None:
    """Every planned cocotb execution maps to one shared or local configuration."""
    workflow = load_workflow(WORKFLOW)
    jobs = workflow["jobs"]
    producers, consumers = plan(True, matrix("rotation", 1, "", 20), event="push")
    shared_keys = {m["key"] for bundle in producers for m in bundle["models"]}
    assigned = 0
    for job, label, cases in cocotb_jobs(jobs, full=True, toggle=False, event="push"):
        request = consumers[job][label]
        allowed = set(request["shared"]) | set(request["local"])
        assert set(request["shared"]) <= shared_keys
        assert not (set(request["local"]) & shared_keys)
        for config in cases:
            key = _planned_case_key(config)
            assert key in allowed, (job, label, key, config)
            assigned += 1
    assert assigned > 0


def test_aperture_sweep_shards_share_one_model_per_capacity() -> None:
    """Three program jobs share the sparse model. Each DMA engine builds locally."""
    producers, consumers = plan(
        True, [], event="workflow_dispatch", pa_width_sweep=True
    )
    built = _assert_plan_consistent(producers, consumers)
    ordinary = aperture_matrix()["include"]
    programs: Counter[int] = Counter()
    engines: Counter[int] = Counter()
    models_by_capacity: dict[int, set[str]] = {}
    for row in aperture_matrix(sweep=True)["include"][len(ordinary) :]:
        capacity = row["capacity_gib"]
        selection = consumers["test-pa-width"][f"{capacity}/{row['shard']['name']}"]
        if row["shard"]["name"] == "Unit boundaries":
            engines[capacity] += 1
            size = capacity << 30
            minimum = (0x80000000 + size - 1).bit_length()
            widths = {f"dma_test_engine_wide_{capacity}g": minimum}
            if capacity == 2:
                widths = {
                    "dma_test_engine_wide_2g": 33,
                    "dma_test_engine_wide_min_2g": 32,
                }
            assert row["tests"] == list(widths)
            local = []
            for name, width in widths.items():
                cfg = TEST_REGISTRY[name]
                assert cfg.hdl_toplevel_module == "dma_test_engine"
                assert cfg.verilator_extra_args == (
                    f"-GADDR_WIDTH={width}",
                    f'"-GAPERTURE_BYTES=64\'h{size:x}"',
                )
                assert (dict(cfg.extra_env).get("FROST_DMA_MIN_WIDTH") == "1") == (
                    name == "dma_test_engine_wide_min_2g"
                )
                local.append(models.group(config_for(cfg, {})))
            assert selection == {"local": sorted(local), "shared": []}
            continue
        programs[capacity] += 1
        assert not selection["local"]
        (key,) = selection["shared"]
        (artifact,) = selection["artifacts"]
        assert key in built[artifact]
        models_by_capacity.setdefault(capacity, set()).add(key)
    assert engines == Counter([2, 4, 8, 16, 32])
    assert programs == Counter({size: 3 for size in engines})
    assert all(len(keys) == 1 for keys in models_by_capacity.values())
    assert len(set().union(*models_by_capacity.values())) == len(models_by_capacity)
    (boundary,) = (
        r
        for r in ordinary
        if r["capacity_gib"] == 64 and r["shard"]["name"] == "Unit boundaries"
    )
    aliases = boundary["tests"][-2:]
    assert aliases == ["dma_test_engine_wide_64g", "dma_test_engine_wide"]
    assert (
        len({models.group(config_for(TEST_REGISTRY[key], {})) for key in aliases}) == 1
    )


def _planner_cli_vectors(event: str, vectors_json: str | None) -> str:
    """Build the JSON vectors argument for the planner CLI test cases."""
    if vectors_json is None:
        rows = matrix(
            "rotation",
            1,
            "",
            20 if event == "push" else 1,
            crypto=event == "pull_request",
        )
        return json.dumps({"include": rows}, separators=(",", ":"))
    if vectors_json == "slice":
        return json.dumps(
            {"include": matrix("rotation", 1, "0")}, separators=(",", ":")
        )
    if vectors_json == "complete":
        return json.dumps({"include": matrix("complete", 1, "")}, separators=(",", ":"))
    return vectors_json


@pytest.fixture(scope="module")
def _planner_cli_results(
    request: pytest.FixtureRequest,
) -> dict[tuple[str, str, str, str | None, bool], subprocess.CompletedProcess[str]]:
    """Run selected read-only planner CLI invocations concurrently."""
    selected: list[tuple[str, str, str, str | None, bool]] = []
    for item in request.session.items:
        if not isinstance(item, pytest.Function):
            continue
        if (
            item.path != Path(__file__)
            or item.originalname != "test_planner_cli_outputs_valid_github_step_outputs"
        ):
            continue
        try:
            params = item.callspec.params
        except AttributeError:
            continue
        vec_raw = params["vectors_json"]
        key = (
            str(params["full"]),
            str(params["toggle"]),
            str(params["event"]),
            None if vec_raw is None else str(vec_raw),
            bool(params["pa_width_sweep"]),
        )
        if key not in selected:
            selected.append(key)
    if not selected:
        return {}

    def _run_one(
        case: tuple[str, str, str, str | None, bool],
    ) -> tuple[
        tuple[str, str, str, str | None, bool], subprocess.CompletedProcess[str]
    ]:
        full_s, toggle_s, event_s, vec_json, pa_sweep = case
        vectors = _planner_cli_vectors(event_s, vec_json)
        proc = subprocess.run(
            [
                sys.executable,
                str(models.TESTS / "ci_sim_plan.py"),
                "--image-root",
                "/ci-planner-test",
                "--full",
                full_s,
                "--toggle",
                toggle_s,
                "--event",
                event_s,
                "--vectors",
                vectors,
                "--pa-width-sweep",
                str(pa_sweep).lower(),
            ],
            cwd=models.ROOT,
            capture_output=True,
            text=True,
            check=True,
            # The planner inventories the full CI matrix in the push and PR
            # cases. Leave room for this subprocess to share a busy runner.
            timeout=600,
        )
        return case, proc

    workers = bounded_subprocess_workers(4)
    results: dict[
        tuple[str, str, str, str | None, bool], subprocess.CompletedProcess[str]
    ] = {}
    if workers > 1 and len(selected) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(selected))) as pool:
            for case, proc in pool.map(_run_one, selected):
                results[case] = proc
    else:
        for case in selected:
            _, proc = _run_one(case)
            results[case] = proc
    return results


@pytest.mark.parametrize(
    ("full", "toggle", "event", "vectors_json", "expect_matrix", "pa_width_sweep"),
    [
        ("true", "false", "push", None, True, True),
        ("true", "false", "pull_request", None, True, True),
        ("true", "false", "workflow_dispatch", None, True, False),
        ("true", "false", "workflow_dispatch", None, True, True),
        ("false", "true", "workflow_dispatch", "", True, True),
        ("false", "false", "workflow_dispatch", "slice", False, True),
        ("false", "false", "workflow_dispatch", "complete", True, True),
        ("false", "false", "schedule", "complete", True, False),
    ],
)
def test_planner_cli_outputs_valid_github_step_outputs(
    full: str,
    toggle: str,
    event: str,
    vectors_json: str | None,
    expect_matrix: bool,
    pa_width_sweep: bool,
    _planner_cli_results: dict[
        tuple[str, str, str, str | None, bool], subprocess.CompletedProcess[str]
    ],
) -> None:
    """The build-docker planner CLI produces valid outputs under every trigger."""
    vectors = _planner_cli_vectors(event, vectors_json)
    assert parse_vectors(vectors) == (json.loads(vectors)["include"] if vectors else [])
    result = _planner_cli_results[(full, toggle, event, vectors_json, pa_width_sweep)]
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert set(outputs) == {
        "pa_width_matrix",
        "sim_matrix",
        "sim_consumers",
        "sim_keys",
    }
    # Every job of a push or a pull request keeps only the files that it needs.
    # Reuse of passes needs further arguments.
    keys = json.loads(outputs["sim_keys"])
    planned = full == "true" and event in ("push", "pull_request")
    assert (keys["planned"], keys["enabled"]) == (planned, False)
    assert ("jobs" in keys) == planned
    pa_matrix = json.loads(outputs["pa_width_matrix"])
    assert pa_matrix == aperture_matrix(
        sweep=full == "true"
        and toggle == "false"
        and event == "workflow_dispatch"
        and pa_width_sweep
    )
    pa_consumers = json.loads(outputs["sim_consumers"]).get("test-pa-width", {})
    assert set(pa_consumers) == {
        f"{row['capacity_gib']}/{row['shard']['name']}"
        for row in pa_matrix["include"]
        if full == "true"
    }
    assert len(outputs["sim_matrix"]) < 1_000_000
    assert len(outputs["sim_consumers"]) < 1_000_000
    sim_matrix = json.loads(outputs["sim_matrix"])
    assert bool(sim_matrix) is expect_matrix
    if full == "true":
        assert "/ci-planner-test/hw/sim/frost_rvfi_dii.sv" in outputs["sim_matrix"]
        assert str(models.ROOT) + "/" not in outputs["sim_matrix"]
        for bundle in sim_matrix["include"]:
            for model in bundle["models"]:
                if "config" in model:
                    assert model["key"] == models.group(model["config"])
    if event in ("pull_request", "schedule"):
        # Shards at each width use the same native build.
        requests = json.loads(outputs["sim_consumers"])["test-rvv"]
        for width in ("128", "256", "512"):
            assert requests[width]["shared"] == [f"rvv-{width}"]
    if expect_matrix:
        assert 1 <= len(sim_matrix["include"]) <= 256


def test_runtime_inputs_and_build_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Separate runtime draws from assertion, geometry, visibility and instrumentation modes."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    env = {
        "FROST_VERILATOR_EXTRA_ARGS": (
            "-GDDR_MODEL_LATENCY=12 --assert -GDDR_MODEL_LATENCY=60"
        ),
        "FROST_RANDOM_START_SEED": "job-a",
    }
    base = models.settings("frost", env)
    assert models.ddr_timing_args(env["FROST_VERILATOR_EXTRA_ARGS"]) == [
        "-GDDR_MODEL_LATENCY=60"
    ]
    assert (
        models.settings(
            "frost",
            {
                **env,
                "FROST_VERILATOR_EXTRA_ARGS": "-GDDR_MODEL_REORDER=0",
                "FROST_RANDOM_START_SEED": "job-b",
                "FROST_COCOTB_MEM_CONFIG": "ddr",
                "FROST_COVERAGE_FILE": "other.dat",
                "FROST_TESTRIG_VECTOR_RESULT_CONTROL": "state",
                "FROST_FULL_VISIBILITY": "0",
                "FROST_HANG_PROBE": "",
                "FROST_RETIRE_TRACE": "0",
                "FROST_VERILATOR_THREADS": "1",
            },
        )
        == base
    )
    assert models.settings("frost", {**env, "FROST_HANG_PROBE": "   "}) == base
    for name, value in (
        ("FROST_VERILATOR_EXTRA_ARGS", "-GDDR_MODEL_LATENCY=32'h10"),
        ("FROST_VERILATOR_EXTRA_ARGS", "--no-assert"),
        ("FROST_VERILATOR_EXTRA_ARGS", "-DMODE=1"),
        ("FROST_VERILATOR_EXTRA_ARGS", "-GENABLE_CACHED_TIER=0"),
        ("FROST_VERILATOR_EXTRA_ARGS", "../verif/cocotb_tests/fatal_stop_irq.vlt"),
        ("FROST_RANDOM_START_SEED", ""),
        ("FROST_CPU_PERIOD_PS", "1500"),
        ("SIM_FAST_MAINT", "0"),
        ("FROST_COVERAGE", "1"),
        ("FROST_COVERAGE_TOGGLE", "1"),
        ("FROST_FULL_VISIBILITY", "1"),
        ("FROST_HANG_PROBE", "1"),
        ("FROST_RETIRE_TRACE", "1"),
        ("FROST_VERILATOR_THREADS", "4"),
        ("WAVES", "1"),
    ):
        assert models.settings("frost", {**env, name: value}) != base, name
    assert models.settings(
        "frost", {**env, "FROST_CPU_PERIOD_PS": "1500"}
    ) == models.settings("frost", {**env, "FROST_CPU_PERIOD_PS": "3000"})
    assert models.settings(
        "frost", {**env, "FROST_HANG_PROBE": "1"}
    ) == models.settings("frost", {**env, "FROST_HANG_PROBE": "hang.log"})
    # Thread count caps at NUMBER_OF_CPU_CORES and collapses to 1 when waves,
    # coverage, full visibility, hang probe, or a unit top is selected.
    assert models.settings(
        "frost", {**env, "FROST_VERILATOR_THREADS": "8", "NUMBER_OF_CPU_CORES": "2"}
    ) == models.settings("frost", {**env, "FROST_VERILATOR_THREADS": "2"})
    assert (
        models.settings(
            "frost", {**env, "FROST_VERILATOR_THREADS": "4", "NUMBER_OF_CPU_CORES": "1"}
        )
        == base
    )
    for single_thread_override in (
        {"WAVES": "1"},
        {"FROST_COVERAGE": "1"},
        {"FROST_COVERAGE": "1", "FROST_COVERAGE_TOGGLE": "1"},
        {"FROST_FULL_VISIBILITY": "1"},
        {"FROST_HANG_PROBE": "1"},
    ):
        assert models.settings(
            "frost", {**env, **single_thread_override, "FROST_VERILATOR_THREADS": "4"}
        ) == models.settings("frost", {**env, **single_thread_override})
    # A coverage build with every signal is a model of its own.
    covered = {**env, "FROST_COVERAGE": "1"}
    assert models.settings("frost", covered) != models.settings(
        "frost", {**covered, "FROST_FULL_VISIBILITY": "1"}
    )
    unit_base = models.settings("cdb_arbiter", {})
    assert (
        models.settings(
            "cdb_arbiter",
            {
                "FROST_FULL_VISIBILITY": "1",
                "FROST_HANG_PROBE": "1",
                "FROST_RETIRE_TRACE": "1",
                "FROST_VERILATOR_THREADS": "4",
            },
        )
        == unit_base
    )


@pytest.mark.parametrize(("available_cpus", "expected_threads"), [(1, 1), (2, 2)])
def test_verilator_threads_cap_at_available_cpu_count(
    monkeypatch: pytest.MonkeyPatch, available_cpus: int, expected_threads: int
) -> None:
    """Clamp the Verilator thread request to the available CPU count."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: available_cpus, raising=False)
    env = {"NUMBER_OF_CPU_CORES": "4", "FROST_VERILATOR_THREADS": "4"}
    assert models.effective_verilator_threads("frost", env) == expected_threads


def test_named_parameter_order_matches_at_planning_and_restore() -> None:
    """Share equivalent cache probes while preserving override precedence."""
    options = [
        "-GPERF_COUNTERS=1",
        "-GL1_CACHE_BYTES=4096",
        "-GL2_CACHE_BYTES=4096",
    ]
    reordered = [*options[1:], options[0]]
    assert models.settings(
        "frost", {"FROST_VERILATOR_EXTRA_ARGS": " ".join(options)}
    ) == models.settings("frost", {"FROST_VERILATOR_EXTRA_ARGS": " ".join(reordered)})
    assert models.compile_command(options, "") == models.compile_command(reordered, "")
    assert models.compile_command(["-GA=0", "-GA=1"], "") != models.compile_command(
        ["-GA=1", "-GA=0"], ""
    )
    assert models.ordered_parameters(["-GB=3", "-DA=1", "-GA=2"]) == [
        "-GB=3",
        "-DA=1",
        "-GA=2",
    ]


@pytest.mark.parametrize(
    "change",
    (
        "none",
        "run",
        "image",
        "commit",
        "source",
        "vlt",
        "binary",
        "record",
        "coverage",
        "full_visibility",
        "retire_trace",
        "threads",
        "cxx",
        "compiler_choice",
        "missing",
    ),
)
def test_restore_requires_the_matching_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Only the matching compiler invocation and intact inputs can supply Vtop."""
    artifact = tmp_path / "artifact"
    output = tmp_path / "build"
    tests_dir = tmp_path / "tests"
    verif_dir = tmp_path / "verif"
    artifact.mkdir()
    output.mkdir()
    tests_dir.mkdir()
    verif_dir.mkdir()
    (tests_dir / "Makefile").write_text("# makefile\n")
    source = tmp_path / "example.sv"
    source.write_text("module example; endmodule\n")
    vlt = verif_dir / "extra.vlt"
    vlt.write_text("`verilator_config\n")
    binary = artifact / "Vtop"
    binary.write_bytes(b"example simulator")
    record = artifact / "Vtop__verFiles.dat"
    record.write_text(f'S 0 "{source}"\n')
    monkeypatch.setattr(models, "ROOT", tmp_path)
    monkeypatch.setattr(models, "TESTS", tests_dir)
    identity = ["42:image-a", "revision"]
    monkeypatch.setattr(models, "scope", lambda: identity)
    monkeypatch.setenv("FROST_SIM_IMPORT", str(artifact))
    args = [
        "-cc",
        "-Mdir",
        str(output),
        "--assert",
        "-fico-change-detect",
        "+define+FROST_NO_RETIRE_TRACE",
        "-j",
        "4",
        "../verif/extra.vlt",
        str(source),
    ]
    clang = "CXX=clang++ LINK=clang++"
    command = models.compile_command(["verilator", *args], f"-j4 {clang}")
    consumer_build_args = f"-j16 {clang}"
    manifest = {
        "scope": identity,
        "command": command,
        "sources": models.source_digest(record, command),
        "files": {
            name: models.checksum(artifact / name) for name in ("Vtop", record.name)
        },
    }
    (artifact / "manifest.json").write_text(json.dumps(manifest))
    if change == "run":
        identity[0] = "43:image-a"
    elif change == "image":
        identity[0] = "42:image-b"
    elif change == "commit":
        identity[1] = "other revision"
    elif change == "source":
        source.write_text("module changed; endmodule\n")
    elif change == "vlt":
        vlt.write_text("`verilator_config\n// modified\n")
    elif change == "binary":
        binary.write_bytes(b"incomplete executable")
    elif change == "record":
        record.write_text("")
    elif change == "coverage":
        args.append("--coverage-line")
    elif change == "full_visibility":
        args.remove("-fico-change-detect")
        args.append("--public-flat-rw")
    elif change == "retire_trace":
        args.remove("+define+FROST_NO_RETIRE_TRACE")
    elif change == "threads":
        args.extend(["--threads", "2", "-Wno-UNOPTTHREADS"])
    elif change == "cxx":
        monkeypatch.setenv("CXXFLAGS", "-g")
    elif change == "compiler_choice":
        consumer_build_args = "-j16 CXX=g++ LINK=g++"
    elif change == "missing":
        binary.unlink()
    if change != "none":
        with pytest.raises((FileNotFoundError, ValueError)):
            models.verilate("verilator", consumer_build_args, args)
        assert not (output / "Vtop.mk").exists()
    else:
        models.verilate("verilator", consumer_build_args, args)
        subprocess.run(["make", "-f", "Vtop.mk"], cwd=output, check=True)
        assert (output / "Vtop").read_bytes() == binary.read_bytes()
        assert (output / "Vtop").stat().st_mode & 0o111
        assert (output / record.name).read_bytes() == record.read_bytes()


def test_workflow_consumers_do_not_skip_when_shared_build_fails() -> None:
    """When build-sim-models fails, every consumer runs and reaches its Fetch check."""
    workflow = load_workflow(WORKFLOW)
    jobs = workflow["jobs"]
    producer = jobs["build-sim-models"]
    assert producer["strategy"]["fail-fast"] is False
    upload = next(
        s
        for s in producer["steps"]
        if s.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert upload["with"]["if-no-files-found"] == "error"

    base_context = {
        "github.event_name": "push",
        "inputs.toggle_coverage": "false",
        "needs.gate.outputs.full": "true",
        "needs.build-docker.result": "success",
        "needs.build-docker.outputs.verilator_matrix": "planned",
        "needs.build-sim-models.result": "failure",
    }
    for name in CONSUMER_JOBS:
        job = jobs[name]
        deps = job.get("needs", [])
        dep_list = [deps] if isinstance(deps, str) else deps
        assert "build-sim-models" in dep_list, name
        assert job.get("permissions", {}).get("actions") == "read", name
        guard = job["if"]
        assert "!cancelled()" in guard, name
        assert "needs.build-sim-models" not in guard, name
        assert job_condition(guard, base_context), (
            f"{name} must run (not skip silently) when build-sim-models fails"
        )
        assert not job_condition(
            guard, {**base_context, "needs.build-docker.result": "failure"}
        ), f"{name} must not run when build-docker fails"
        fetch_indices = [
            i
            for i, step in enumerate(job["steps"])
            if step.get("uses") == "./.github/actions/sim-models"
        ]
        assert len(fetch_indices) == 1, name
        assert fetch_indices[0] < len(job["steps"]) - 1, name
        if name in RAW_DOCKER_CONSUMERS:
            run_steps = [
                step.get("run", "")
                for step in job["steps"][fetch_indices[0] + 1 :]
                if "docker run " in step.get("run", "")
                and "coverage_report.py" not in step.get("run", "")
            ]
            assert run_steps, name
            for script in run_steps:
                assert "-e FROST_SIM_MODELS -e FROST_SIM_SCOPE" in script, name

    # Manual toggle coverage also runs test-verilator when build-sim-models fails.
    toggle_context = {
        "github.event_name": "workflow_dispatch",
        "inputs.toggle_coverage": "true",
        "needs.gate.outputs.full": "",
        "needs.build-docker.result": "success",
        "needs.build-docker.outputs.verilator_matrix": "planned",
        "needs.build-sim-models.result": "failure",
    }
    assert job_condition(jobs["test-verilator"]["if"], toggle_context)


@pytest.mark.parametrize("failure", ("http", "rate-limit", "unclassified", "timeout"))
def test_receive_retries_with_clean_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Recover from transfer failures without partial files or repeated bundles."""
    store = tmp_path / ".ci-sim-models"
    monkeypatch.setattr(models, "STORE", store)
    monkeypatch.setenv("GITHUB_RUN_ID", "999")
    identity = ["999:sha256:img", "deadbeef"]
    monkeypatch.setattr(models, "scope", lambda: identity)
    delays: list[int] = []
    monkeypatch.setattr(ci_transfers.time, "sleep", delays.append)
    attempts: Counter[str] = Counter()
    directories: list[Path] = []

    def fake_download(
        cmd: list[str], *, check: bool, timeout: int, **kwargs: object
    ) -> subprocess.CompletedProcess:
        assert check and timeout == ci_transfers.SIMULATOR_DOWNLOAD_TIMEOUT
        assert cmd[:4] == ["gh", "run", "download", "999"]
        artifact = cmd[cmd.index("--name") + 1]
        attempts[artifact] += 1
        directory = Path(cmd[cmd.index("--dir") + 1])
        assert directory not in directories
        assert not list(directory.iterdir())
        directories.append(directory)
        key = artifact.removeprefix("sim-")
        dest = directory / key
        dest.mkdir()
        if key == "second":
            if attempts[artifact] < 3:
                (dest / "partial").write_text("incomplete transfer")
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(cmd, timeout)
                message = {
                    "http": "HTTP 503",
                    "rate-limit": "HTTP 403: API rate limit exceeded",
                }.get(failure, "unexpected transfer error")
                raise subprocess.CalledProcessError(1, cmd, stderr=message)
        (dest / "Vtop").write_bytes(b"vtop-bin")
        (dest / "Vtop__verFiles.dat").write_text("")
        files = {file.name: models.checksum(file) for file in dest.iterdir()}
        (dest / "manifest.json").write_text(
            json.dumps({"scope": identity, "files": files})
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(ci_transfers.subprocess, "run", fake_download)
    request = {
        "artifacts": ["sim-first", "sim-second"],
        "shared": ["first", "second"],
        "local": [],
    }
    models.receive(request)
    assert (store / "first" / "Vtop").read_bytes() == b"vtop-bin"
    assert attempts == {"sim-first": 1, "sim-second": 3}
    assert delays == list(ci_transfers.SIMULATOR_RETRY_DELAYS[:2])
    assert all(not path.exists() for path in directories)
    assert not (store / "second" / "partial").exists()
    assert json.loads((store / "selection.json").read_text()) == request


@pytest.mark.parametrize(
    "failure_mode",
    (
        "download_failed",
        "download_missing_token",
        "download_timeout",
        "download_cancelled",
        "null_selection",
        "missing_manifest",
        "wrong_scope",
        "missing_vtop",
        "missing_verfiles",
        "bad_checksum",
        "rvv_missing_binary",
        "rvv_bad_checksum",
        "rvv_wrong_vlen",
    ),
)
def test_receive_and_select_fail_visibly_on_missing_or_corrupt_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    """Missing, failed, or incompatible artifacts fail visibly with no silent skip."""
    store = tmp_path / ".ci-sim-models"
    monkeypatch.setattr(models, "STORE", store)
    monkeypatch.setenv("GITHUB_RUN_ID", "999")
    identity = ["999:sha256:img", "deadbeef"]
    monkeypatch.setattr(models, "scope", lambda: identity)
    models.selection.cache_clear()

    if failure_mode == "null_selection":
        with pytest.raises(ValueError, match="missing simulator selection"):
            models.receive(None)  # type: ignore[arg-type]
        assert not (store / "selection.json").exists()
        return

    if failure_mode.startswith("download_"):
        attempts = 0
        delays: list[int] = []
        monkeypatch.setattr(ci_transfers.time, "sleep", delays.append)

        def fail_download(cmd: list[str], **kwargs: object) -> None:
            nonlocal attempts
            attempts += 1
            directory = Path(cmd[cmd.index("--dir") + 1])
            assert not list(directory.iterdir())
            (directory / "partial").write_text("incomplete transfer")
            if failure_mode == "download_cancelled":
                raise KeyboardInterrupt
            if failure_mode == "download_timeout":
                raise subprocess.TimeoutExpired(
                    cmd, ci_transfers.SIMULATOR_DOWNLOAD_TIMEOUT
                )
            if failure_mode == "download_missing_token":
                raise subprocess.CalledProcessError(
                    1, cmd, stderr="set the GH_TOKEN environment variable"
                )
            raise subprocess.CalledProcessError(1, cmd, stderr="artifact not found")

        monkeypatch.setattr(ci_transfers.subprocess, "run", fail_download)
        error = {
            "download_timeout": subprocess.TimeoutExpired,
            "download_cancelled": KeyboardInterrupt,
            "download_failed": subprocess.CalledProcessError,
            "download_missing_token": subprocess.CalledProcessError,
        }[failure_mode]
        with pytest.raises(error):
            models.receive(
                {
                    "artifacts": ["sim-deadbeef"],
                    "shared": ["deadbeef"],
                    "local": [],
                }
            )
        expected = (
            list(ci_transfers.SIMULATOR_RETRY_DELAYS)
            if failure_mode == "download_timeout"
            else []
        )
        assert attempts == len(expected) + 1
        assert delays == expected
        assert not list(store.iterdir())
        return

    is_rvv = failure_mode.startswith("rvv_")
    key = "rvv-128" if is_rvv else "abcd1234abcd1234abcd1234"
    attempts = 0

    def fake_download(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        nonlocal attempts
        attempts += 1
        dest = Path(cmd[cmd.index("--dir") + 1]) / key
        dest.mkdir(parents=True, exist_ok=True)
        if failure_mode == "missing_manifest":
            return subprocess.CompletedProcess(cmd, 0)
        if is_rvv:
            binary = dest / "frost-native"
            meta = dest / "frost-native.json"
            binary.write_bytes(b"native-bin")
            meta.write_text("{}")
            record = {
                "scope": identity,
                "vlen": 256 if failure_mode == "rvv_wrong_vlen" else 128,
                "threads": 4,
                "files": {
                    "frost-native": models.checksum(binary),
                    "frost-native.json": models.checksum(meta),
                },
            }
            (dest / "manifest.json").write_text(json.dumps(record))
            if failure_mode == "rvv_missing_binary":
                binary.unlink()
            elif failure_mode == "rvv_bad_checksum":
                binary.write_bytes(b"corrupted")
        else:
            vtop = dest / "Vtop"
            verfiles = dest / "Vtop__verFiles.dat"
            vtop.write_bytes(b"vtop-bin")
            verfiles.write_text("")
            record = {
                "scope": ["other:img", "deadbeef"]
                if failure_mode == "wrong_scope"
                else identity,
                "files": {
                    "Vtop": models.checksum(vtop),
                    "Vtop__verFiles.dat": models.checksum(verfiles),
                },
            }
            (dest / "manifest.json").write_text(json.dumps(record))
            if failure_mode == "missing_vtop":
                vtop.unlink()
            elif failure_mode == "missing_verfiles":
                verfiles.unlink()
            elif failure_mode == "bad_checksum":
                vtop.write_bytes(b"bad")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(models.subprocess, "run", fake_download)
    with pytest.raises((FileNotFoundError, ValueError)):
        models.receive({"artifacts": [f"sim-{key}"], "shared": [key], "local": []})
    assert attempts == 1
    assert not (store / "selection.json").exists()


def test_vector_testrig_requires_its_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No local, stale or unrelated simulator satisfies a shared TestRIG job."""
    monkeypatch.setenv("GITHUB_JOB", "test-testrig-vector")
    monkeypatch.setattr(models, "STORE", tmp_path / "models")
    for selection in (
        {"shared": [], "local": ["key"]},
        {"shared": ["key"], "local": []},
        {"shared": ["key"], "local": [], "artifacts": ["sim-other"]},
    ):
        with pytest.raises(ValueError, match="selected simulator"):
            models.receive(selection)
    request = {"shared": ["key"], "local": [], "artifacts": ["sim-key"]}
    monkeypatch.setattr(models, "download", lambda _artifact, **_kwargs: None)
    with pytest.raises(FileNotFoundError, match="manifest.json"):
        models.receive(request)
    assert not (models.STORE / "selection.json").exists()
    with pytest.raises(FileExistsError):
        models.receive(request)


def test_select_model_fails_visibly_when_selection_missing_or_unplanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A consumer with FROST_SIM_MODELS=1 cannot silently rebuild an unplanned model."""
    store = tmp_path / ".ci-sim-models"
    monkeypatch.setattr(models, "STORE", store)
    models.selection.cache_clear()

    # Missing selection.json fails visibly.
    with pytest.raises(FileNotFoundError):
        models.select_model("frost", {})

    # Local-only receive needs no gh download and allows only its planned local key.
    def forbid_gh(*args: object, **kwargs: object) -> None:
        pytest.fail("local-only consumer must not invoke gh run download")

    monkeypatch.setattr(models.subprocess, "run", forbid_gh)
    local_env = {"FROST_RANDOM_START": "1"}
    local_key = models.group(models.settings("frost", local_env))
    models.receive({"shared": [], "local": [local_key]})
    models.selection.cache_clear()

    env = dict(local_env)
    models.select_model("frost", env)
    assert "FROST_SIM_IMPORT" not in env

    # An unplanned configuration raises ValueError instead of rebuilding silently.
    with pytest.raises(ValueError, match="unplanned simulator configuration"):
        models.select_model("frost", {**local_env, "FROST_COVERAGE": "1"})
    models.selection.cache_clear()


def _workflow_job_threads(job: dict) -> str:
    """Read FROST_VERILATOR_THREADS from a CI job's job-level or step env."""
    candidates = [
        job.get("env", {}),
        *(step.get("env", {}) for step in job.get("steps", [])),
    ]
    values = [
        str(env_map["FROST_VERILATOR_THREADS"])
        for env_map in candidates
        if isinstance(env_map, dict) and "FROST_VERILATOR_THREADS" in env_map
    ]
    assert values and len(set(values)) == 1, values
    return values[0]


def test_verilator_random_start_includes_unit_shards() -> None:
    """Every shard needs a power-up seed, even when its startup sweep is off."""
    env = workflow_environment(load_workflow(WORKFLOW))
    assert env["FROST_RANDOM_START"] == "1"
    assert env["FROST_RANDOM_START_SEED"] == (
        "${{ steps.reuse.outputs.seed || format('{0}-{1}-{2}-{3}', github.run_id, "
        "github.job, matrix.mem_config, matrix.shard.name) }}"
    )


def _workflow_runtime_cases(
    jobs: dict, *, full: bool, toggle: bool, event: str, pa_width_sweep: bool
) -> Iterator[
    tuple[str, str, list[tuple[str | None, CocotbRunConfig, dict[str, str]]]]
]:
    """Build each CI job's actual runtime environment from .github/workflows/ci.yml."""
    if full or toggle:
        threads_expr = _workflow_job_threads(jobs["test-verilator"])
        assert threads_expr == "${{ matrix.verilator_threads }}"
        for row in expand_matrix(job_matrix(coverage_only=toggle)):
            tier, shard = row["mem_config"], row["shard"]
            seed = f"999-test-verilator-{tier}-{shard['name']}"
            unit = shard["name"].startswith("Unit Tests")
            covered = tier in shard["coverage"]
            env = {
                "FROST_COCOTB_MEM_CONFIG": tier,
                "FROST_REQUIRE_OPENOCD": "1",
                "FROST_DDR_MODEL_SEED": seed,
                "FROST_STARTUP_SWEEP": "0" if unit else "1",
                "FROST_STARTUP_SEED_BASE": seed,
                "FROST_RANDOM_START": "1",
                "FROST_RANDOM_START_SEED": seed,
                "FROST_COVERAGE": str(int(covered)),
                "FROST_COVERAGE_TOGGLE": str(int(unit or (toggle and covered))),
                "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
            }
            if tier == "bram" and "calibration_test" in shard:
                env["FROST_CALIBRATION_TEST"] = str(shard["calibration_test"])
            yield (
                "test-verilator",
                f"{tier}/{shard['name']}",
                [(name, TEST_REGISTRY[name], env) for name in registry_tests(row)],
            )
    if not full:
        return
    pa_threads = _workflow_job_threads(jobs["test-pa-width"])
    for index, row in enumerate(aperture_matrix(sweep=pa_width_sweep)["include"]):
        capacity, shard = row["capacity_gib"], row["shard"]
        unit = shard["name"] == "Unit boundaries"
        env = {
            "SIM_FAST_MAINT": str(int((capacity, shard["name"]) != (1, "Bare access"))),
            "FROST_COVERAGE": str(int(capacity in shard["coverage"])),
            "FROST_VERILATOR_THREADS": pa_threads,
            "FROST_DDR_MODEL_SEED": f"999-test-pa-width-{index}",
            "FROST_STARTUP_SWEEP": "0" if unit else "1",
            "FROST_STARTUP_SEED_BASE": f"999-test-pa-width-{index}",
            "FROST_RANDOM_START_SEED": "" if unit else f"999-test-pa-width-{index}",
        }
        yield (
            "test-pa-width",
            f"{capacity}/{shard['name']}",
            [(None, TEST_REGISTRY[name], env) for name in row["tests"]],
        )
    default = CocotbRunConfig("cocotb_tests.test_real_program", "frost")
    for job_name in RAW_DOCKER_CONSUMERS:
        threads = _workflow_job_threads(jobs[job_name])
        for index, row in enumerate(
            expand_matrix(jobs[job_name]["strategy"]["matrix"])
        ):
            env = {
                "FROST_DDR_MODEL_SEED": f"999-{job_name}-{index}",
                "FROST_RANDOM_START_SEED": f"999-{job_name}-{index}",
                "FROST_VERILATOR_THREADS": threads,
            }
            if "coverage" in row:
                env["FROST_COVERAGE"] = str(row["coverage"])
            if row.get("extensions") == "Zfa_H":
                env["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(X3_VECTOR_ARGS)
            yield job_name, str(index), [(None, default, env)]
    tr_threads = _workflow_job_threads(jobs["test-testrig"])
    for index, row in enumerate(
        expand_matrix(jobs["test-testrig"]["strategy"]["matrix"])
    ):
        env = {
            "FROST_STARTUP_SWEEP": "1",
            "FROST_STARTUP_SEED_BASE": f"999-test-testrig-{index}",
            "FROST_DDR_MODEL_SEED": f"999-test-testrig-{index}",
            "FROST_RANDOM_START_SEED": f"999-test-testrig-{index}",
            "FROST_COVERAGE": str(row["coverage"]),
            "FROST_VERILATOR_THREADS": tr_threads,
        }
        cases: list[tuple[str | None, CocotbRunConfig, dict[str, str]]] = [
            (None, simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, None), env)
        ]
        if row["shard"] == 1:
            cases.append(
                (
                    None,
                    simulator_config(
                        DEFAULT_DDR_CAPACITY_LOG2_BYTES,
                        None,
                        wfi_timeout_cycles=wfi.DUT_TIMEOUT_CYCLES,
                    ),
                    {**env, "FROST_STARTUP_SWEEP": "0"},
                )
            )
        yield "test-testrig", str(row["shard"]), cases
    if event in ("push", "pull_request"):
        vec_threads = _workflow_job_threads(jobs["test-testrig-vector"])
        shard_controls = {
            "core": ("state",),
            "segment": ("segment", "segment-matrix"),
            "ext": (
                "zvfhmin",
                "zvbb",
                "zvbc-zvkned-zvkg",
                "zvknhb",
                "zvfh-arith",
                "zvfh-misc-red",
                "zvfh-widen",
                "zvfh-cvt",
            ),
        }
        for row in expand_matrix(jobs["test-testrig-vector"]["strategy"]["matrix"]):
            shard = row["shard"]
            controls = shard_controls[shard]
            env = {
                "FROST_DDR_MODEL_SEED": "testrig-vector",
                "FROST_RANDOM_START_SEED": "testrig-vector",
                "COCOTB_RANDOM_SEED": "42",
                "FROST_VERILATOR_THREADS": vec_threads,
            }
            cases = [
                (
                    None,
                    simulator_config(DEFAULT_DDR_CAPACITY_LOG2_BYTES, row["vlen"]),
                    env,
                )
            ]
            if row["vlen"] == 128:
                for selector in controls:
                    cases.append(
                        (
                            None,
                            simulator_config(
                                DEFAULT_DDR_CAPACITY_LOG2_BYTES, row["vlen"]
                            ),
                            {**env, "FROST_TESTRIG_VECTOR_RESULT_CONTROL": selector},
                        )
                    )
            yield "test-testrig-vector", f"{row['vlen']}/{shard}", cases
    native_threads = _workflow_job_threads(jobs["test-native"])
    native_env = {"FROST_VERILATOR_THREADS": native_threads}
    stripped_native_env = {
        k: v for k, v in native_env.items() if k not in UNSEEDED_COCOTB_STRIP_ENV
    }
    yield (
        "test-native",
        "live",
        [
            (None, TEST_REGISTRY["hello_world"], native_env),
            (None, TEST_REGISTRY["hello_world"], stripped_native_env),
            (None, TEST_REGISTRY["coremark"], stripped_native_env),
        ],
    )


@pytest.mark.parametrize(
    ("full", "toggle", "event", "pa_width_sweep", "compiler"),
    [
        (True, False, "push", False, "clang++"),
        (True, False, "pull_request", False, "clang++"),
        (True, False, "workflow_dispatch", True, "clang++"),
        (True, False, "workflow_dispatch", False, "clang++"),
        (False, True, "workflow_dispatch", False, "clang++"),
        (False, False, "workflow_dispatch", False, "clang++"),
        # The workflow's one compiler setting reaches the plan and every job.
        (True, False, "push", False, "g++"),
    ],
)
def test_plan_and_job_keys_match_for_every_ci_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: bool,
    toggle: bool,
    event: str,
    pa_width_sweep: bool,
    compiler: str,
) -> None:
    """Every CI job's runtime env produces the exact key planned by ci_sim_plan.py."""
    workflow = load_workflow(WORKFLOW)
    jobs = workflow["jobs"]
    store = tmp_path / ".ci-sim-models"
    store.mkdir()
    monkeypatch.setattr(models, "STORE", store)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    # Set the workflow compiler explicitly on every parametrized run so both
    # clang++ and a one-line g++ workflow rollback agree end-to-end.
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)
    monkeypatch.setenv("FROST_SIM_CXX", compiler)

    _, consumers = plan(
        full, [], toggle=toggle, event=event, pa_width_sweep=pa_width_sweep
    )
    planned = {
        (job, label): [_planned_case_key(cfg) for cfg in cases]
        for job, label, cases in cocotb_jobs(
            jobs, full=full, toggle=toggle, event=event, pa_width_sweep=pa_width_sweep
        )
    }
    seen: set[tuple[str, str]] = set()
    checked_cases = selective_coverage_cases = 0
    for job, label, runtime_cases in _workflow_runtime_cases(
        jobs, full=full, toggle=toggle, event=event, pa_width_sweep=pa_width_sweep
    ):
        # Every job sees the workflow's compiler setting.
        runtime_cases = [
            (name, test, {**env, "FROST_SIM_CXX": compiler})
            for name, test, env in runtime_cases
        ]
        seen.add((job, label))
        selection = consumers[job][label]
        (store / "selection.json").write_text(json.dumps(selection))
        models.selection.cache_clear()
        plan_keys = planned[(job, label)]
        job_keys = [
            _planned_case_key(
                plan_case_for(
                    name,
                    test,
                    env,
                    calibration_test=env.get("FROST_CALIBRATION_TEST", ""),
                )
                if name is not None
                else config_for(test, env)
            )
            for name, test, env in runtime_cases
        ]
        assert set(job_keys) == set(plan_keys), (job, label, job_keys, plan_keys)
        if job == "test-pa-width" or len(job_keys) == len(plan_keys):
            assert job_keys == plan_keys, (job, label)
        for name, test, env in runtime_cases:
            run_env = {**env, **dict(test.extra_env)}
            run_env["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
                (
                    *test.verilator_extra_args,
                    run_env.get("FROST_VERILATOR_EXTRA_ARGS", ""),
                )
            ).strip()
            if name is not None and use_native_benchmark(
                name,
                hdl_toplevel_module=test.hdl_toplevel_module,
                python_test_module=test.python_test_module,
                app_name=test.app_name,
                nic_mac_clocks=test.nic_mac_clocks,
                env=run_env,
            ):
                key = native_model_key(native_model_spec(run_env))
                assert key in selection["shared"]
                checked_cases += 1
                continue
            models.select_model(test.hdl_toplevel_module, run_env)
            key = models.group(models.settings(test.hdl_toplevel_module, run_env))
            if key in selection["shared"]:
                assert run_env["FROST_SIM_IMPORT"] == str(store / key)
            else:
                assert key in selection["local"]
                assert "FROST_SIM_IMPORT" not in run_env
            checked_cases += 1
            if run_env.get("FROST_COVERAGE") == "1":
                # Covered models run on one thread. A covered SoC model has
                # every signal only for toggles or when its test asks for it.
                top = test.hdl_toplevel_module
                full_visibility = (
                    top != "frost"
                    or env.get("FROST_COVERAGE_TOGGLE") == "1"
                    or dict(test.extra_env).get("FROST_FULL_VISIBILITY") == "1"
                )
                assert models.effective_verilator_threads(top, run_env) == 1
                assert "--threads" not in run_env["FROST_VERILATOR_EXTRA_ARGS"]
                assert (
                    models.selective_visibility_enabled(top, run_env)
                    is not full_visibility
                )
                selective_coverage_cases += not full_visibility
    assert seen == set(planned)
    assert bool(checked_cases) == (full or toggle)
    assert bool(selective_coverage_cases) == full

    # Non-default visibility, retire-trace, hang-probe, or thread overrides
    # on a selective frost job must fail visibly as unplanned configurations.
    # A coverage job uses one thread whatever FROST_VERILATOR_THREADS asks for.
    if full:
        arch_rows = workflow_jobs()["test-arch-compliance"]["strategy"]["matrix"][
            "include"
        ]
        threads = {"FROST_VERILATOR_THREADS": "2", "NUMBER_OF_CPU_CORES": "2"}
        for coverage in (0, 1):
            index = str(
                next(i for i, r in enumerate(arch_rows) if r["coverage"] == coverage)
            )
            (store / "selection.json").write_text(
                json.dumps(consumers["test-arch-compliance"][index])
            )
            models.selection.cache_clear()
            base_env = {
                "FROST_RANDOM_START_SEED": f"999-test-arch-compliance-{index}",
                "FROST_COVERAGE": str(coverage),
                "FROST_SIM_CXX": compiler,
                "FROST_VERILATOR_THREADS": "1",
            }
            unplanned = [
                {"FROST_FULL_VISIBILITY": "1"},
                {"FROST_HANG_PROBE": "1"},
                {"FROST_RETIRE_TRACE": "1"},
                {"FROST_VERILATOR_EXTRA_ARGS": "--threads 2"},
            ]
            planned_overrides: list[dict[str, str]] = [{}]
            (planned_overrides if coverage else unplanned).append(threads)
            for override in planned_overrides:
                models.select_model("frost", {**base_env, **override})
            for override in unplanned:
                with pytest.raises(
                    ValueError, match="unplanned simulator configuration"
                ):
                    models.select_model("frost", {**base_env, **override})
    models.selection.cache_clear()


# Variables referenced in tests/Makefile's Verilator-configuration lines that
# are handled separately in ci_sim_models.py or do not affect the compiled Vtop.
_NON_KEY_MAKEFILE_FROST_VARS = frozenset(
    {
        "FROST_COVERAGE_FILE",
        "FROST_DDR_PROFILE_ARGS",
        "FROST_DDR_TIMING_ARGS",
        "FROST_NO_RETIRE_TRACE",
        "FROST_RANDOM_START",
        "FROST_RANDOM_START_VERILATOR_SEED",
        "FROST_RUNTIME_DDR",
        "FROST_SELECTIVE_VISIBILITY",
        "FROST_SIM_ASSERTIONS",
        "FROST_SIM_EXPORT",
        "FROST_SIM_IMPORT",
        "FROST_SRAM_MACROS",
        "FROST_VERILATOR_EXTRA_ARGS",
        "FROST_VISIBILITY_CONFIG",
    }
)

_MAKEFILE_BUILD_KNOB_PROBES: tuple[tuple[str, dict[str, str], dict[str, str]], ...] = (
    ("FROST_RVY", {}, {"FROST_RVY": "0"}),
    ("WAVES", {}, {"WAVES": "1"}),
    ("FROST_COVERAGE", {}, {"FROST_COVERAGE": "1"}),
    (
        "FROST_COVERAGE_TOGGLE",
        {"FROST_COVERAGE": "1"},
        {"FROST_COVERAGE": "1", "FROST_COVERAGE_TOGGLE": "1"},
    ),
    ("FROST_FULL_VISIBILITY", {}, {"FROST_FULL_VISIBILITY": "1"}),
    (
        "FROST_FULL_VISIBILITY",
        {"FROST_COVERAGE": "1"},
        {"FROST_COVERAGE": "1", "FROST_FULL_VISIBILITY": "1"},
    ),
    ("FROST_HANG_PROBE", {}, {"FROST_HANG_PROBE": "1"}),
    ("FROST_RETIRE_TRACE", {}, {"FROST_RETIRE_TRACE": "1"}),
    (
        "FROST_VERILATOR_THREADS",
        {"NUMBER_OF_CPU_CORES": "2"},
        {"NUMBER_OF_CPU_CORES": "2", "FROST_VERILATOR_THREADS": "2"},
    ),
    ("SIM_MEM_SIZE_BYTES", {}, {"SIM_MEM_SIZE_BYTES": "131072"}),
    ("FROST_CPU_PERIOD_PS", {}, {"FROST_CPU_PERIOD_PS": "1500"}),
    ("ENABLE_CACHED_TIER", {}, {"ENABLE_CACHED_TIER": "0"}),
    ("DDR_MODEL_BYTES", {}, {"DDR_MODEL_BYTES": "33554432"}),
    ("DDR_MODEL_LATENCY", {}, {"DDR_MODEL_LATENCY": "40"}),
    ("SIM_FAST_MAINT", {}, {"SIM_FAST_MAINT": "0"}),
    ("MEMORY_LINK_STAGES", {}, {"MEMORY_LINK_STAGES": "1"}),
    ("MISALIGNED_HW", {}, {"MISALIGNED_HW": "0"}),
    ("FROST_SIM_CXX", {"FROST_SIM_CXX": "clang++"}, {"FROST_SIM_CXX": "g++"}),
)


@functools.cache
def _verilator_supports_fico(verilator_path: str) -> bool:
    """Probe once per Verilator path whether -fico-change-detect is supported."""
    probe = subprocess.run(
        [verilator_path, "-E", "-fico-change-detect", "/dev/null"],
        capture_output=True,
        timeout=15,
    )
    return probe.returncode == 0


def _verilator_stub_args(tmp_path: Path) -> list[str]:
    """Use the host Verilator if it supports -fico-change-detect, else a stub."""
    verilator = shutil.which("verilator")
    if verilator is not None and _verilator_supports_fico(verilator):
        return []
    stub_dir = tmp_path / "verilator_stub"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "verilator"
    if not stub.exists():
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "--version" ]]; then echo "Verilator 5.054"; exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
    return [f"VERILATOR_BIN_DIR={stub_dir}"]


@pytest.fixture(scope="module")
def cocotb_paths() -> Iterator[Path | None]:
    """Answer repeated installation queries from this module's cocotb tools.

    Makefile.sim discovers Python via cocotb-config, then invokes the same
    interpreter for each path. The dry runs vary the compiler and RTL options
    but share the installation. Forward every other command unchanged.
    """
    config = shutil.which("cocotb-config")
    if config is None:
        yield None
        return

    def query(*args: str) -> str:
        return subprocess.check_output(args, text=True, timeout=15)

    python = query(config, "--python-bin").strip()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        interpreter = root / "query-python"
        cases = []
        for flag in (
            "--python-bin",
            "--makefiles",
            "--share",
            "--lib-dir",
            "--libpython",
            "--pygpi-entry-point",
        ):
            value = query(python, "-m", "cocotb_tools.config", flag)
            cases.append(f"  {flag}) printf %s {shlex.quote(value)}; exit ;;")
        interpreter.write_text(
            "#!/bin/sh\n"
            'if [ "$#" = 3 ] && [ "$1" = -m ] && [ "$2" = cocotb_tools.config ]; then\n'
            '  case "$3" in\n' + "\n".join(cases) + "\n  esac\nfi\n"
            f'exec {shlex.quote(python)} "$@"\n'
        )
        interpreter.chmod(0o755)
        command = root / "cocotb-config"
        command.write_text(
            "#!/bin/sh\n"
            'if [ "$#" = 1 ]; then\n'
            '  case "$1" in\n'
            f"  --python-bin) printf '%s\\n' {shlex.quote(str(interpreter))}; exit ;;\n"
            f"  --makefiles) printf %s {shlex.quote(query(config, '--makefiles'))}; exit ;;\n"
            "  esac\nfi\n"
            f'exec {shlex.quote(config)} "$@"\n'
        )
        command.chmod(0o755)
        yield root


@pytest.fixture
def make_paths(cocotb_paths: Path | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the shared installation paths only for the selected dry runs."""
    if cocotb_paths is not None:
        monkeypatch.setenv("PATH", str(cocotb_paths), prepend=os.pathsep)


def _make_dry_run(
    tmp_path: Path, env_overrides: dict[str, str], *goals: str, top: str = "frost"
) -> subprocess.CompletedProcess[str]:
    """Dry-run tests/Makefile with only the build settings that a test names."""
    build = tmp_path / "sim_build"
    build.mkdir(exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in models.MAKEFILE_BUILD_VARIABLES
        and key
        not in (
            "FROST_FULL_VISIBILITY",
            "FROST_HANG_PROBE",
            "FROST_RETIRE_TRACE",
            "FROST_VERILATOR_THREADS",
            "FROST_RANDOM_START",
            "FROST_RANDOM_START_SEED",
            "FROST_DDR_PROFILE_ARGS",
            "FROST_DDR_TIMING_ARGS",
            "FROST_SIM_EXPORT",
            "FROST_SIM_IMPORT",
            "FROST_VERILATOR_EXTRA_ARGS",
            "NUMBER_OF_CPU_CORES",
        )
    }
    env["NUMBER_OF_CPU_CORES"] = env_overrides.get("NUMBER_OF_CPU_CORES", "4")
    env.update(env_overrides)
    return subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-f",
            str(models.TESTS / "Makefile"),
            f"ROOT={models.ROOT}",
            f"TOPLEVEL={top}",
            f"SIM_BUILD={build}",
            *_verilator_stub_args(tmp_path),
            *goals,
            "-n",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _makefile_compile_command(
    tmp_path: Path,
    env_overrides: dict[str, str],
    *,
    top: str = "frost",
    goals: tuple[str, ...] = (),
) -> dict:
    """Return models.compile_command() for the build that tests/Makefile runs."""
    build = tmp_path / "sim_build"
    build.mkdir(exist_ok=True)
    # Make runs $(MAKE) lines even under -n. An old stub Vtop.mk lets the dry
    # run print the recursive build after the Verilator command.
    stub = build / "Vtop.mk"
    stub.write_text("all:\n\t@true\n", encoding="utf-8")
    os.utime(stub, (0, 0))
    result = _make_dry_run(tmp_path, env_overrides, *goals, f"{build}/Vtop", top=top)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    verilate = next(line for line in lines if " -cc --exe " in line)
    make = shlex.split(next(line for line in lines if line.endswith(" -f Vtop.mk")))
    build_args = make[make.index("-C") + 2 : make.index("-f")]
    return models.compile_command(shlex.split(verilate), shlex.join(build_args))


def _makefile_dry_run(
    tmp_path: Path, env_overrides: dict[str, str], top: str
) -> tuple[str, str]:
    """Return tests/Makefile's Verilator line and the visibility benches see."""
    build = tmp_path / "sim_build"
    result = _make_dry_run(
        tmp_path,
        env_overrides,
        # make runs a recipe line that starts with + even in a dry run.
        "--eval=_visibility: ; +@echo visibility=$$FROST_SELECTIVE_VISIBILITY",
        f"{build}/Vtop.mk",
        "_visibility",
        top=top,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    exported = next(raw for raw in lines if raw.startswith("visibility="))
    command = next(raw for raw in lines if " -cc --exe " in raw)
    return command, exported.removeprefix("visibility=")


def _stub_compilers(directory: Path, expansions: dict[str, str]) -> Path:
    """Write compilers that expand __clang__ as the named compiler would."""
    directory.mkdir(exist_ok=True)
    for name, expansion in expansions.items():
        compiler = directory / name
        compiler.write_text(f"#!/bin/sh\ncat >/dev/null\necho {expansion}\n")
        compiler.chmod(0o755)
    return directory


def _path_without_clang(directory: Path) -> str:
    """Copy PATH, linking the other programs of each directory that has clang++."""
    entries = []
    for index, entry in enumerate(os.environ["PATH"].split(os.pathsep)):
        if (Path(entry) / "clang++").exists():
            mirror = directory / str(index)
            mirror.mkdir(parents=True)
            for program in Path(entry).iterdir():
                if program.name != "clang++":
                    (mirror / program.name).symlink_to(program.absolute())
            entry = str(mirror)
        entries.append(entry)
    return os.pathsep.join(entries)


def test_shared_cocotb_paths(
    tmp_path: Path, cocotb_paths: Path | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared tools must reproduce the real build and pass other calls through."""
    if cocotb_paths is None:
        assert shutil.which("cocotb-config") is None
        return
    original = _makefile_compile_command(tmp_path, {})
    monkeypatch.setenv("PATH", str(cocotb_paths), prepend=os.pathsep)
    python = subprocess.check_output(
        ["cocotb-config", "--python-bin"], text=True, timeout=15
    ).strip()
    assert Path(python).parent == cocotb_paths
    assert (
        subprocess.check_output([python, "-c", "print(40 + 2)"], text=True, timeout=15)
        == "42\n"
    )
    assert _makefile_compile_command(tmp_path, {}) == original


@pytest.mark.usefixtures("make_paths")
@pytest.mark.parametrize("top", ["cdb_arbiter", "frost"])
def test_makefile_and_model_settings_select_the_same_compiler(
    tmp_path: Path, top: str
) -> None:
    """The default follows PATH, and the preprocessor shows which compiler it is."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    both = _stub_compilers(
        tmp_path / "both",
        {"clang++": "1", "g++": "__clang__", "toolchain-c++": "1"},
    )
    gcc = _stub_compilers(tmp_path / "gcc", {"g++": "__clang__"})
    # A name says nothing about a compiler: this clang++ is not Clang.
    named = _stub_compilers(tmp_path / "named", {"clang++": "__clang__"})
    with_clang = f"{both}{os.pathsep}{os.environ['PATH']}"
    without_clang = (
        f"{gcc}{os.pathsep}{_path_without_clang(tmp_path / 'without_clang')}"
    )
    renamed = str(both / "toolchain-c++")
    impostor = str(named / "clang++")
    cases = (
        ({"PATH": with_clang}, (), "clang++", True),
        ({"PATH": with_clang, "FROST_SIM_CXX": ""}, (), "clang++", True),
        ({"PATH": with_clang, "FROST_SIM_CXX": "  "}, (), "clang++", True),
        ({"PATH": with_clang}, ("FROST_SIM_CXX=",), "clang++", True),
        ({"PATH": with_clang}, ("FROST_SIM_CXX=  ",), "clang++", True),
        ({"PATH": without_clang}, (), "g++", False),
        ({"PATH": without_clang}, ("FROST_SIM_CXX=",), "g++", False),
        ({"PATH": with_clang, "FROST_SIM_CXX": "g++"}, (), "g++", False),
        ({"PATH": with_clang, "FROST_SIM_CXX": " g++ "}, (), "g++", False),
        ({"PATH": with_clang}, ("FROST_SIM_CXX= g++ ",), "g++", False),
        ({"PATH": with_clang, "FROST_SIM_CXX": "\tclang++ "}, (), "clang++", True),
        ({"PATH": with_clang, "FROST_SIM_CXX": renamed}, (), renamed, True),
        ({"PATH": with_clang, "FROST_SIM_CXX": impostor}, (), impostor, False),
    )

    def _run_case(
        item: tuple[int, tuple[dict[str, str], tuple[str, ...], str, bool]],
    ) -> dict[str, Any]:
        idx, (env, cli_args, _compiler, _clang) = item
        work = tmp_path / f"case_{idx}"
        work.mkdir()
        return _makefile_compile_command(work, env, top=top, goals=cli_args)

    indexed = list(enumerate(cases))
    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            commands = list(pool.map(_run_case, indexed))
    else:
        commands = [_run_case(item) for item in indexed]

    for (env, cli_args, compiler, clang), command in zip(cases, commands, strict=True):
        assert [t for t in command["build"] if t.startswith("CXX=")] == [
            f"CXX={compiler}"
        ], (env, cli_args)
        assert [t for t in command["build"] if t.startswith("LINK=")] == [
            f"LINK={compiler}"
        ], (env, cli_args)
        assert ("CFG_CXXFLAGS_PCH_I=-include-pch" in command["build"]) == clang, (
            env,
            cli_args,
        )
        assert ("CFG_GCH_IF_CLANG=.gch" in command["build"]) == clang, (env, cli_args)
        warnings = ("-Wno-unknown-warning-option", "-Wno-parentheses-equality")
        assert all(flag in command["verilator"] for flag in warnings) == clang, (
            env,
            cli_args,
        )
        assert ("-CFLAGS" in command["verilator"]) == clang, (env, cli_args)
        py_env = dict(env)
        for arg in cli_args:
            key, value = arg.split("=", 1)
            py_env[key] = value
        assert models.settings(top, py_env)["FROST_SIM_CXX"] == compiler, (
            env,
            cli_args,
        )
    # Naming clean beside the build goal keeps the selection.
    env = {"PATH": with_clang, "FROST_SIM_CXX": renamed}
    command = _makefile_compile_command(tmp_path, env, top=top, goals=("clean",))
    assert command == _makefile_compile_command(tmp_path, env, top=top)


@pytest.mark.usefixtures("make_paths")
def test_makefile_names_the_language_of_c_sources_for_clang(tmp_path: Path) -> None:
    """Clang is told that the SoftFloat wrapper is C++; GCC needs no option."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    stubs = _stub_compilers(tmp_path / "stubs", {"clang++": "1", "g++": "__clang__"})
    path = f"{stubs}{os.pathsep}{os.environ['PATH']}"
    for top in ("fp_engine_equiv_harness", "fp_fma_pipe_equiv_harness"):
        clang = _makefile_compile_command(tmp_path, {"PATH": path}, top=top)
        gcc = _makefile_compile_command(
            tmp_path, {"PATH": path, "FROST_SIM_CXX": "g++"}, top=top
        )
        assert any(arg.endswith(".c") for arg in clang["verilator"]), top
        assert "-xc++" in clang["verilator"], top
        assert "-xc++" not in gcc["verilator"], top
    plain = _makefile_compile_command(tmp_path, {"PATH": path}, top="cdb_arbiter")
    assert "-xc++" not in plain["verilator"]


@pytest.mark.usefixtures("make_paths")
def test_makefile_rejects_an_unusable_compiler(tmp_path: Path) -> None:
    """Invalid names, relative paths, quotes, or failing probes stop before verilation."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    # Even an existing relative executable must be rejected because recursive
    # make runs under -C $(SIM_BUILD).
    rel_dir = tmp_path / "bin"
    rel_dir.mkdir()
    rel_stub = rel_dir / "renamed"
    rel_stub.write_text("#!/bin/sh\ncat >/dev/null\necho 1\n")
    rel_stub.chmod(0o755)
    # A preprocessor that prints 1 (Clang's token) but exits non-zero must fail.
    bad_exit = tmp_path / "failed-probe"
    bad_exit.write_text("#!/bin/sh\ncat >/dev/null\necho 1\nexit 1\n")
    bad_exit.chmod(0o755)
    # A preprocessor that prints extra tokens beside 1 must also fail.
    extra_tok = tmp_path / "extra-token-probe"
    extra_tok.write_text("#!/bin/sh\ncat >/dev/null\necho '1 extra'\n")
    extra_tok.chmod(0o755)

    invalid_syntax = (
        "clang++ -stdlib=libc++",
        "bin/renamed",
        "./bin/renamed",
        "'clang++'",
        '"clang++"',
        "clang++;echo",
        "clang++$(id)",
        "/usr/bin/",
        "/",
        "-E",
    )

    def _probe_bad(
        item: tuple[int, str],
    ) -> tuple[
        subprocess.CompletedProcess[str],
        subprocess.CompletedProcess[str],
        subprocess.CompletedProcess[str],
    ]:
        idx, value = item
        work = tmp_path / f"bad_{idx}"
        work.mkdir()
        sub_build = work / "sim_build"
        env = {"FROST_SIM_CXX": value}
        r_build = _make_dry_run(work, env, f"{sub_build}/Vtop.mk", top="cdb_arbiter")
        r_clean = _make_dry_run(work, env, "clean")
        r_both = _make_dry_run(
            work, env, "clean", f"{sub_build}/Vtop.mk", top="cdb_arbiter"
        )
        return r_build, r_clean, r_both

    unusable = (
        str(tmp_path / "missing-c++"),
        str(bad_exit),
        str(extra_tok),
    )
    all_bad = list(enumerate((*invalid_syntax, *unusable)))
    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            bad_results = list(pool.map(_probe_bad, all_bad))
    else:
        bad_results = [_probe_bad(item) for item in all_bad]

    for value, (r_build, r_clean, r_both) in zip(
        invalid_syntax, bad_results[: len(invalid_syntax)], strict=True
    ):
        env = {"FROST_SIM_CXX": value}
        assert r_build.returncode != 0, value
        assert "must name one compiler executable" in r_build.stderr, (
            value,
            r_build.stderr,
        )
        # Cleaning needs no compiler.
        assert r_clean.returncode == 0, value
        # A build goal beside it does.
        assert "must name one compiler executable" in r_both.stderr, (
            value,
            r_both.stderr,
        )
        with pytest.raises(ValueError, match="one compiler executable"):
            models.settings("cdb_arbiter", env)

    for value, (r_build, r_clean, r_both) in zip(
        unusable, bad_results[len(invalid_syntax) :], strict=True
    ):
        assert r_build.returncode != 0, value
        assert "did not preprocess C++" in r_build.stderr, (value, r_build.stderr)
        assert r_clean.returncode == 0, value
        assert "did not preprocess C++" in r_both.stderr, (value, r_both.stderr)


def test_config_for_defaults_empty_overrides_without_host_path_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit empty planning overrides default to clang++ and never probe PATH."""
    monkeypatch.setenv("PATH", str(tmp_path / "no-such-dir"))
    base_test = TEST_REGISTRY["hello_world"]
    empty_registry_test = CocotbRunConfig(
        python_test_module=base_test.python_test_module,
        hdl_toplevel_module=base_test.hdl_toplevel_module,
        app_name=base_test.app_name,
        extra_env=(("FROST_SIM_CXX", ""),),
    )
    blank_registry_test = CocotbRunConfig(
        python_test_module=base_test.python_test_module,
        hdl_toplevel_module=base_test.hdl_toplevel_module,
        app_name=base_test.app_name,
        extra_env=(("FROST_SIM_CXX", "  "),),
    )
    for proc_env in (None, "g++"):
        if proc_env is None:
            monkeypatch.delenv("FROST_SIM_CXX", raising=False)
        else:
            monkeypatch.setenv("FROST_SIM_CXX", proc_env)
        assert config_for(base_test, {"FROST_SIM_CXX": ""})["FROST_SIM_CXX"] == (
            "clang++"
        )
        assert config_for(base_test, {"FROST_SIM_CXX": "  "})["FROST_SIM_CXX"] == (
            "clang++"
        )
        assert config_for(empty_registry_test, {})["FROST_SIM_CXX"] == "clang++"
        assert config_for(blank_registry_test, {})["FROST_SIM_CXX"] == "clang++"
        assert config_for(base_test, {"FROST_SIM_CXX": " g++ "})["FROST_SIM_CXX"] == (
            "g++"
        )

    # Validation happens before settings() runs.
    called = False

    def unexpected_settings(*args: Any, **kwargs: Any) -> dict[str, str]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(ci_sim_plan, "settings", unexpected_settings)
    for bad in ("bin/renamed", "'clang++'", "clang++ -O2"):
        with pytest.raises(ValueError, match="one compiler executable"):
            config_for(base_test, {"FROST_SIM_CXX": bad})
    assert not called


def test_plan_names_the_compiler_for_every_top(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan names clang++ without a compiler on its host, and g++ on rollback."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)

    def configs() -> list[dict[str, Any]]:
        return [
            config for _, _, cases in cocotb_jobs(workflow_jobs()) for config in cases
        ]

    def case_compiler(case: dict[str, Any]) -> str:
        return case["native"]["cxx"] if "native" in case else case["FROST_SIM_CXX"]

    default = configs()
    assert {c["TOPLEVEL"] for c in default if "native" not in c} > {"frost"}
    assert {case_compiler(c) for c in default} == {"clang++"}
    monkeypatch.setenv("FROST_SIM_CXX", "g++")
    rollback = configs()
    assert {case_compiler(c) for c in rollback} == {"g++"}
    # Each compiler has its own model keys and therefore its own bundles.
    assert not {_planned_case_key(c) for c in default} & {
        _planned_case_key(c) for c in rollback
    }
    producers, _ = plan(True, [], event="push")
    built = [model for bundle in producers for model in bundle["models"]]
    assert built
    assert {
        model["native"]["cxx"]
        if "native" in model
        else model["config"]["FROST_SIM_CXX"]
        for model in built
    } == {"g++"}


def test_producer_builds_with_the_planned_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A producer's own environment cannot change the compiler of a planned model."""
    monkeypatch.setattr(models, "ROOT", tmp_path)
    monkeypatch.setattr(models, "TESTS", tmp_path / "tests")
    monkeypatch.setattr(models, "scope", lambda: ["1:image", "commit"])
    monkeypatch.setattr(models, "source_digest", lambda record, command: "digest")
    monkeypatch.setenv("FROST_SIM_CXX", "g++")
    build = tmp_path / "tests/sim_build"
    seen: list[str] = []

    def make(command: list[str], **kwargs: Any) -> None:
        seen.append(kwargs["env"]["FROST_SIM_CXX"])
        build.mkdir(parents=True, exist_ok=True)
        for name in ("Vtop", "Vtop__verFiles.dat"):
            (build / name).write_text(name)
        (build / "command.json").write_text("{}")

    monkeypatch.setattr(models.subprocess, "run", make)
    config = models.settings("cdb_arbiter", {"FROST_SIM_CXX": "clang++"})
    models.build(config, tmp_path / "model")
    assert seen == ["clang++", "clang++"]


def test_local_build_is_cleaned_when_the_compiler_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local Vtop of one compiler is removed before the other builds in its place."""
    runner = CocotbRunner(
        python_test_module="cocotb_tests.tomasulo.cdb_arbiter.test_cdb_arbiter",
        hdl_toplevel_module="cdb_arbiter",
    )
    build = tmp_path / "sim_build"
    monkeypatch.setenv("FROST_SIM_CXX", "clang++")
    runner._update_verilator_toplevel_marker(build)
    assert not runner._verilator_needs_rebuild(build)
    monkeypatch.setenv("FROST_SIM_CXX", "g++")
    assert runner._verilator_needs_rebuild(build)
    runner._update_verilator_toplevel_marker(build)
    assert not runner._verilator_needs_rebuild(build)


def test_workflow_compiler_reaches_every_simulation_build() -> None:
    """One workflow setting chooses the compiler of every tests/Makefile model in CI."""
    workflow = load_workflow(WORKFLOW)
    assert workflow["env"]["FROST_SIM_CXX"] in ("clang++", "g++")
    forwarding = 0
    for name, job in workflow["jobs"].items():
        assert "FROST_SIM_CXX" not in job.get("env", {}), name
        for step in job.get("steps", []):
            assert "FROST_SIM_CXX" not in step.get("env", {}), name
            script = step.get("run", "")
            if "-e FROST_SIM_MODELS " in script:
                assert "-e FROST_SIM_CXX " in script, name
                forwarding += 1
    assert forwarding >= len(RAW_DOCKER_CONSUMERS)
    # The native simulator uses FROST_NATIVE_CXX (never FROST_SIM_CXX), defaults
    # to clang++ for RVV/native workflows, and test-native pins g++ so full CI
    # still compiles the full SoC with both compilers.
    assert workflow["env"]["FROST_NATIVE_CXX"] in ("clang++", "g++")
    assert workflow["jobs"]["test-native"]["env"]["FROST_NATIVE_CXX"] == "g++"
    for name, job in workflow["jobs"].items():
        if name != "test-native":
            assert "FROST_NATIVE_CXX" not in job.get("env", {}), name
        for step in job.get("steps", []):
            assert "FROST_NATIVE_CXX" not in step.get("env", {}), name
    native = (models.ROOT / "hw/sim/native/Makefile").read_text()
    assert "FROST_SIM_CXX" not in native and "FROST_NATIVE_CXX" in native


def test_native_bundle_cache_key_isolates_native_compiler(tmp_path: Path) -> None:
    """Native rvv-* model cache keys change when FROST_NATIVE_CXX or CXX changes."""
    repo = _make_mini_repo(tmp_path)
    tools_id = "image-" + "a" * 64
    bundle = [{"key": "rvv-256", "vlen": 256}]
    key_default = models.bundle_cache_key(
        "sim-rvv-256", bundle, tools_id, env={}, root=repo
    )
    key_clang = models.bundle_cache_key(
        "sim-rvv-256",
        bundle,
        tools_id,
        env={"FROST_NATIVE_CXX": "clang++"},
        root=repo,
    )
    key_gcc = models.bundle_cache_key(
        "sim-rvv-256",
        bundle,
        tools_id,
        env={"FROST_NATIVE_CXX": "g++"},
        root=repo,
    )
    key_cxx_gcc = models.bundle_cache_key(
        "sim-rvv-256",
        bundle,
        tools_id,
        env={"CXX": "g++"},
        root=repo,
    )
    assert len({key_default, key_clang, key_gcc, key_cxx_gcc}) == 4


@pytest.mark.parametrize(
    ("top", "mode", "selective", "threaded"),
    [
        ("frost", {}, True, True),
        # The toggle setting counts only in a coverage build.
        ("frost", {"FROST_COVERAGE_TOGGLE": "1"}, True, True),
        ("frost", {"FROST_COVERAGE": "1"}, True, False),
        (
            "frost",
            {"FROST_COVERAGE": "1", "FROST_COVERAGE_TOGGLE": "1"},
            False,
            False,
        ),
        (
            "frost",
            {"FROST_COVERAGE": "1", "FROST_COVERAGE_TOGGLE": "control"},
            False,
            False,
        ),
        ("frost", {"FROST_FULL_VISIBILITY": "1"}, False, False),
        (
            "frost",
            {"FROST_COVERAGE": "1", "FROST_FULL_VISIBILITY": "1"},
            False,
            False,
        ),
        ("frost", {"FROST_HANG_PROBE": "hang.log"}, False, False),
        ("frost", {"FROST_COVERAGE": "1", "FROST_HANG_PROBE": "1"}, False, False),
        ("frost", {"WAVES": "1"}, True, False),
        ("frost", {"WAVES": "1", "FROST_COVERAGE": "1"}, True, False),
        ("cdb_arbiter", {}, False, False),
        ("cdb_arbiter", {"FROST_COVERAGE": "1"}, False, False),
    ],
)
@pytest.mark.usefixtures("make_paths")
def test_visibility_and_threads_agree_in_every_build_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    top: str,
    mode: dict[str, str],
    selective: bool,
    threaded: bool,
) -> None:
    """The model plan, the runner and tests/Makefile make the same choices."""
    env = {**mode, "FROST_VERILATOR_THREADS": "2", "NUMBER_OF_CPU_CORES": "2"}
    threads = 2 if threaded and _available_cpu_count() > 1 else 1
    assert models.selective_visibility_enabled(top, env) is selective
    assert models.effective_verilator_threads(top, env) == threads
    assert models.settings(top, env).get("FROST_VERILATOR_THREADS", "1") == str(threads)

    for name in models.MAKEFILE_BUILD_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FROST_COVERAGE_DIR", str(tmp_path / "coverage"))
    runner = CocotbRunner("cocotb_tests.test_real_program", top)
    benches_see = runner.setup_environment()["FROST_SELECTIVE_VISIBILITY"]
    assert benches_see == str(int(selective))

    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    command, exported = _makefile_dry_run(tmp_path, env, top)
    assert exported == benches_see
    models._validate_model_arguments(
        models.compile_command(shlex.split(command), "")["verilator"],
        models.settings(top, env),
    )
    assert ("frost_cocotb_visibility.vlt" in command) is selective
    assert ("-fico-change-detect" in command) is selective
    assert ("--public-flat-rw" in command) is not selective
    assert ("--threads 2 -Wno-UNOPTTHREADS" in command) is (threads == 2)
    assert ("--threads" in command) is (threads == 2)
    coverage = mode.get("FROST_COVERAGE") == "1"
    assert ("--coverage-line" in command) is coverage
    assert ("-fno-split" in command) is (selective and coverage)


@pytest.mark.parametrize("top", ["cdb_arbiter", "axil_checker", "frost"])
@pytest.mark.usefixtures("make_paths")
def test_makefile_assertions_match_model_settings(tmp_path: Path, top: str) -> None:
    """An explicit registry --assert must reuse the default assertion build."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    explicit = {"FROST_VERILATOR_EXTRA_ARGS": "--assert"}
    default = _makefile_compile_command(tmp_path, {}, top=top)
    assert "--assert" in default["verilator"]
    assert ("+define+FROST_SIM_ASSERTIONS" in default["verilator"]) == (top == "frost")
    assert _makefile_compile_command(tmp_path, explicit, top=top) == default
    assert models.settings(top, explicit) == models.settings(top, {})


@pytest.mark.parametrize(
    ("requested", "trailing"),
    (
        ("", "--no-assert"),
        ("", "--noassert"),
        ("--no-assert", "--assert"),
        ("--no-assert --assert", "--no-assert"),
    ),
)
@pytest.mark.usefixtures("make_paths")
def test_cached_model_checks_effective_assertion_mode(
    tmp_path: Path, requested: str, trailing: str
) -> None:
    """Detect a late switch that undoes the assertion mode recorded by the plan."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    top = "cdb_arbiter"
    env = {"FROST_VERILATOR_EXTRA_ARGS": requested}
    config = models.settings(top, env)
    command = _makefile_compile_command(tmp_path, env, top=top)["verilator"]
    models._validate_model_arguments(command, config)
    with pytest.raises(ValueError, match="cached simulator assertion mode differs"):
        models._validate_model_arguments([*command[:-1], trailing, command[-1]], config)


def test_model_settings_preserve_assertion_overrides() -> None:
    """An explicit assertion override makes the order of the flags significant."""
    for args in ("--no-assert --assert", "--assert --no-assert"):
        env = {"FROST_VERILATOR_EXTRA_ARGS": args}
        assert (
            models.settings("cdb_arbiter", env)["FROST_VERILATOR_EXTRA_ARGS"]
            == f"{args} {RVY_DEFAULT}"
        )


@pytest.mark.parametrize("top", ["frost", "cpu_axi_master", "cdb_arbiter"])
@pytest.mark.usefixtures("make_paths")
def test_rvy_model_settings_replay_the_planned_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top: str
) -> None:
    """A producer can replay a plan even with the opposite ambient setting."""
    default = models.settings(top, {})
    assert default["FROST_VERILATOR_EXTRA_ARGS"] == RVY_DEFAULT
    assert default == models.settings(top, {"FROST_RVY": "1"})
    assert default == models.settings(top, {"FROST_VERILATOR_EXTRA_ARGS": RVY_DEFAULT})
    off = models.settings(top, {"FROST_RVY": "0"})
    assert off["FROST_VERILATOR_EXTRA_ARGS"] == ""
    assert models.group(default) != models.group(off)
    for config, ambient in ((default, "0"), (off, "1")):
        monkeypatch.setenv("FROST_RVY", ambient)
        env = models._build_env(config, tmp_path)
        assert models.settings(top, env) == config
        if shutil.which("cocotb-config"):
            command = _makefile_compile_command(tmp_path, config, top=top)
            args = command["verilator"]
            models._validate_model_arguments(args, config)
            for flag in RVY_DEFAULT.split():
                assert args.count(flag) == int(config == default)
            if config == off:
                with pytest.raises(ValueError, match="cached simulator RVY setting"):
                    models._validate_model_arguments(
                        [*args, *RVY_DEFAULT.split()], config
                    )


def _assert_makefile_frost_vars_covered() -> None:
    """Fail if tests/Makefile reads any FROST_* build knob missing from model settings."""
    makefile_text = (models.TESTS / "Makefile").read_text(encoding="utf-8")
    referenced = {
        match.group(1)
        for line in makefile_text.splitlines()
        if not line.lstrip().startswith("#")
        for match in re.finditer(r"\$\((?:value\s+)?(FROST_[A-Z0-9_]+)\)", line)
    }
    referenced.update(
        match.group(1)
        for line in makefile_text.splitlines()
        if not line.lstrip().startswith("#")
        for match in re.finditer(r"^(FROST_[A-Z0-9_]+)\s*\?=", line)
    )
    missing = (
        referenced
        - set(models.MAKEFILE_BUILD_VARIABLES)
        - {models.RUNTIME_SWITCH}
        - _NON_KEY_MAKEFILE_FROST_VARS
    )
    assert not missing, (
        f"tests/Makefile uses FROST_* variables missing from "
        f"ci_sim_models.MAKEFILE_BUILD_VARIABLES: {sorted(missing)}"
    )


def _assert_knob_tracked_by_settings(
    name: str,
    base_env: dict[str, str],
    toggled_env: dict[str, str],
    base_cmd: dict,
    toggled_cmd: dict,
) -> None:
    """Fail if a knob changes tests/Makefile's Verilator command without changing settings()."""
    assert toggled_cmd != base_cmd, (
        f"{name} did not change tests/Makefile's Verilator compile_command"
    )
    assert name in models.MAKEFILE_BUILD_VARIABLES, (
        f"{name} changes the Verilator build but is missing from MAKEFILE_BUILD_VARIABLES"
    )
    assert models.group(models.settings("frost", toggled_env)) != models.group(
        models.settings("frost", base_env)
    ), f"{name} changes the Verilator build but not ci_sim_models.settings()"


def _available_cpu_count() -> int:
    """Read Python's available CPU count, including PYTHON_CPU_COUNT overrides."""
    process_cpus = getattr(os, "process_cpu_count", None)
    return (
        process_cpus() if process_cpus is not None else len(os.sched_getaffinity(0))
    ) or 1


_KnobEnv = tuple[tuple[str, str], ...]


@pytest.fixture(scope="module")
def knob_command(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[[_KnobEnv], dict]:
    """Share Make output for identical frost probes, before any variable is removed."""
    root = tmp_path_factory.mktemp("knobs")

    @functools.cache
    def command(env: _KnobEnv) -> dict:
        # Expand lazily under the test's clean compiler environment. Each
        # concurrent dry run needs its own Vtop.mk and Verilator stub.
        work = Path(tempfile.mkdtemp(dir=root))
        return _makefile_compile_command(work, dict(env))

    return command


@pytest.mark.usefixtures("make_paths")
def test_makefile_build_variables_cover_every_verilator_build_knob(
    knob_command: Callable[[_KnobEnv], dict],
) -> None:
    """Verify command and model key consistency for every Makefile build knob."""
    _assert_makefile_frost_vars_covered()
    assert {name for name, _, _ in _MAKEFILE_BUILD_KNOB_PROBES} == set(
        models.MAKEFILE_BUILD_VARIABLES
    )
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    unique_envs = list(
        dict.fromkeys(
            tuple(sorted(env.items()))
            for _, base, toggled in _MAKEFILE_BUILD_KNOB_PROBES
            for env in (base, toggled)
        )
    )
    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            commands = list(pool.map(knob_command, unique_envs))
    else:
        commands = list(map(knob_command, unique_envs))
    cmds_by_env = dict(zip(unique_envs, commands, strict=True))

    available_cpus = _available_cpu_count()
    for name, base_env, toggled_env in _MAKEFILE_BUILD_KNOB_PROBES:
        base_cmd = cmds_by_env[tuple(sorted(base_env.items()))]
        toggled_cmd = cmds_by_env[tuple(sorted(toggled_env.items()))]
        if name == "FROST_VERILATOR_THREADS" and available_cpus == 1:
            assert "--threads" not in toggled_cmd["verilator"]
            assert toggled_cmd == base_cmd
            assert models.group(models.settings("frost", toggled_env)) == models.group(
                models.settings("frost", base_env)
            )
        else:
            _assert_knob_tracked_by_settings(
                name, base_env, toggled_env, base_cmd, toggled_cmd
            )


@pytest.mark.parametrize(
    "omitted",
    (
        "FROST_FULL_VISIBILITY",
        "FROST_HANG_PROBE",
        "FROST_RETIRE_TRACE",
        "FROST_VERILATOR_THREADS",
        "WAVES",
        "FROST_COVERAGE",
        "SIM_FAST_MAINT",
    ),
)
@pytest.mark.usefixtures("make_paths")
def test_missing_build_variable_fails_makefile_consistency_check(
    knob_command: Callable[[_KnobEnv], dict],
    monkeypatch: pytest.MonkeyPatch,
    omitted: str,
) -> None:
    """Dropping any build variable from MAKEFILE_BUILD_VARIABLES fails the consistency check."""
    _, base_env, toggled_env = next(
        probe for probe in _MAKEFILE_BUILD_KNOB_PROBES if probe[0] == omitted
    )
    if omitted == "FROST_VERILATOR_THREADS" and _available_cpu_count() == 1:
        # A two-thread command fixture exercises omission under a one-CPU cap.
        monkeypatch.setattr(os, "process_cpu_count", lambda: 2, raising=False)
        base_cmd = {"verilator": ["verilator", "-cc"]}
        toggled_cmd = {"verilator": ["verilator", "-cc", "--threads", "2"]}
    elif shutil.which("cocotb-config") is not None:
        base_cmd = knob_command(tuple(sorted(base_env.items())))
        toggled_cmd = knob_command(tuple(sorted(toggled_env.items())))
    else:
        base_cmd = {"verilator": ["verilator", "-cc"]}
        toggled_cmd = {"verilator": ["verilator", "-cc", f"--probe-{omitted}"]}

    # With the full tuple, the check passes.
    _assert_knob_tracked_by_settings(
        omitted, base_env, toggled_env, base_cmd, toggled_cmd
    )

    # Removing the variable from MAKEFILE_BUILD_VARIABLES makes settings()
    # collide with the base build and fails both checks.
    monkeypatch.setattr(
        models,
        "MAKEFILE_BUILD_VARIABLES",
        tuple(var for var in models.MAKEFILE_BUILD_VARIABLES if var != omitted),
    )
    assert models.group(models.settings("frost", toggled_env)) == models.group(
        models.settings("frost", base_env)
    )
    with pytest.raises(AssertionError):
        _assert_knob_tracked_by_settings(
            omitted, base_env, toggled_env, base_cmd, toggled_cmd
        )
    if omitted.startswith("FROST_"):
        with pytest.raises(AssertionError, match=omitted):
            _assert_makefile_frost_vars_covered()


_TEST_ELF = b"\x7fELF\x02\x01" + bytes(58)
_TEST_SOURCE = "/workspace/hw/rtl/core.sv"
_TEST_DRIVER = (
    "/usr/local/lib/python3.14/site-packages/cocotb/share/lib/verilator/verilator.cpp"
)


_TEST_FROST_PARAMETERS = [
    "-GMEM_SIZE_BYTES=262144",
    "-GENABLE_CACHED_TIER=1",
    "-GDDR_MODEL_BYTES=67108864",
    "-GDDR_MODEL_LATENCY=80",
    "-GSIM_FAST_MAINT=1",
    "-GMEMORY_LINK_STAGES=0",
    "-GMISALIGNED_HW=1",
]


def _write_cached_model(
    directory: Path,
    *,
    build: Any = None,
    source: str = _TEST_SOURCE,
    output: str = "/workspace/tests/sim_build",
    top: str = "frost",
    parameters: list[str] | None = None,
) -> None:
    """Create a make invocation, its Verilator record and matching cache payload."""
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / "Vtop"
    binary.write_bytes(_TEST_ELF + directory.name.encode())
    record = directory / "Vtop__verFiles.dat"
    flags = ["--public-flat-rw"]
    if top == "frost":
        flags = [
            "+define+FROST_DDR_SOC",
            "+define+FROST_SIM_ASSERTIONS",
            "+define+FROST_RUNTIME_DDR",
            "+define+FROST_NO_RETIRE_TRACE",
            "-fico-change-detect",
        ]
        if parameters is None:
            parameters = _TEST_FROST_PARAMETERS
    args = [
        "-cc",
        "--exe",
        "-Mdir",
        output,
        "--top-module",
        top,
        "--assert",
        *flags,
        "-j",
        "4",
        *(parameters or []),
        _TEST_SOURCE,
        _TEST_DRIVER,
    ]
    record.write_text(f'C "{" ".join(args)}"\nS 1 2 3 4 5 6 "hash" "{source}"\n')
    command = models.compile_command(
        ["/usr/local/bin/verilator", *args], "CXX=clang++ LINK=clang++"
    )
    if build is not None:
        command["build"] = build
    manifest = {
        "scope": ["100:sha256:" + "a" * 64, "1" * 40],
        "sources": models.source_digest(record, command),
        "command": command,
        "files": {p.name: models.checksum(p) for p in (binary, record)},
    }
    (directory / "manifest.json").write_text(json.dumps(manifest) + "\n")


def _make_mini_repo(tmp_path: Path) -> Path:
    """Create a minimal checkout tree covering every Verilator cache input class."""
    repo = tmp_path / "repo"
    for rel, content in (
        ("hw/rtl/core.sv", "module core; endmodule\n"),
        ("hw/rtl/defs.svh", "`define WIDTH 64\n"),
        ("hw/rtl/frost.f", "core.sv\n"),
        ("hw/sim/frost_cocotb_visibility.vlt", "`verilator_config\n"),
        ("hw/sim/fix_verilator_mtask_ids.py", "# fix mtask ids\n"),
        ("hw/sim/sim_assertions.cpp", "void frost_assert() {}\n"),
        ("hw/sim/native/Makefile", "all:\n"),
        ("asic/sram/frost_sram_1w1r.sv", "module sram; endmodule\n"),
        ("boards/vcu118/vcu118_frost.sv", "module board; endmodule\n"),
        ("verif/cocotb_tests/extra.vlt", "`verilator_config\n"),
        ("tests/fixtures/vcu118/ddr_subsys_wrapper.sv", "module ddr; endmodule\n"),
        ("tests/Makefile", "TOPLEVEL ?= frost\n"),
        ("tests/cocotb_test_filter.mk", "# filter recipe\n"),
        ("tests/ci_sim_models.py", "# sim models\n"),
        ("tests/sim_rvy.py", "# select simulation design\n"),
        ("hw/sim/rvy_options.mk", "# simulation options\n"),
        ("tests/coverage_toggle.py", "# toggle\n"),
        ("tests/coverage_toggle.json", "{}\n"),
        ("tests/ci_transfers.py", "SIMULATOR_RETRY_DELAYS = (10, 30, 80)\n"),
        ("tests/native_benchmark_runner.py", "# native runner\n"),
        ("tests/native_result.py", "# native verdict\n"),
        ("tests/rvv_simulator.py", "# rvv sim\n"),
        ("tests/rvv_sum_operands.py", "# generated sum operands\n"),
        ("tests/suite_guard.py", "BASE_RVV_ARGS = ('-DFROST_VECTOR_ZVVM_STATE=0',)\n"),
        ("tests/test_riscv_vector_tests.py", "# rvv tests\n"),
        ("docs/unrelated.md", "# docs\n"),
        ("hw/README.md", "# RTL\n"),
    ):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return repo


@pytest.mark.parametrize(
    ("path", "new_source"),
    [
        ("tests/rvv_simulator.py", "# updated simulator launcher\n"),
        ("tests/rvv_sum_operands.py", "# updated sum operands\n"),
        ("tests/test_riscv_vector_tests.py", "# updated suite driver\n"),
        ("tests/suite_guard.py", "BASE_RVV_ARGS = ('-DFROST_VECTOR_ZVVM_STATE=1',)\n"),
    ],
)
def test_rvv_build_files_only_key_bundles_with_an_rvv_model(
    tmp_path: Path, path: str, new_source: str
) -> None:
    """Only the generated-vector recipe loads the generated-vector inputs."""
    repo = _make_mini_repo(tmp_path)
    cocotb = {"key": "cocotb", "config": {"TOPLEVEL": "frost"}}
    native = {"key": "native", "native": {"verilator_extra_args": ""}}
    rvv = {"key": "rvv-128", "vlen": 128}
    bundles: list[list[dict[str, Any]]] = [[cocotb], [native], [rvv], [cocotb, rvv]]

    def keys() -> list[str]:
        return [
            models.bundle_cache_key("sim", bundle, "tool-image", env={}, root=repo)
            for bundle in bundles
        ]

    before = keys()
    (repo / path).write_text(new_source)
    after = keys()
    assert before[:2] == after[:2]
    assert before[2] != after[2]
    assert before[3] != after[3]


@pytest.mark.parametrize(
    "path", ["tests/native_benchmark_runner.py", "tests/native_result.py"]
)
def test_native_runner_files_only_key_bundles_with_a_native_model(
    tmp_path: Path, path: str
) -> None:
    """Keep native launcher inputs in every native or mixed bundle."""
    repo = _make_mini_repo(tmp_path)
    cocotb = {"key": "cocotb", "config": {"TOPLEVEL": "frost"}}
    native = {"key": "native", "native": {"verilator_extra_args": ""}}
    rvv = {"key": "rvv-128", "vlen": 128}
    bundles: list[list[dict[str, Any]]] = [[cocotb], [native], [rvv], [cocotb, native]]

    def keys() -> list[str]:
        return [
            models.bundle_cache_key("sim", bundle, "tool-image", env={}, root=repo)
            for bundle in bundles
        ]

    before = keys()
    (repo / path).write_text("# modified native runner input\n")
    after = keys()
    assert before[0] == after[0]
    assert all(old != new for old, new in zip(before[1:], after[1:], strict=True))


@pytest.mark.parametrize(
    "change",
    (
        "rtl",
        "header",
        "filelist",
        "vlt_hw",
        "vlt_verif",
        "cpp",
        "sram",
        "board",
        "fixtures",
        "makefile",
        "filter_include",
        "cxxflags",
        "opt_fast",
        "verilator_version",
        "tools_id",
        "model_config",
        "compiler_choice",
    ),
)
def test_bundle_cache_key_changes_on_every_verilator_build_input(
    tmp_path: Path, change: str
) -> None:
    """Any active RTL, header, .vlt, C++, Makefile, flag, config or tool change invalidates."""
    repo = _make_mini_repo(tmp_path)
    config: dict[str, str] = {
        "TOPLEVEL": "frost",
        "FROST_COVERAGE": "1",
        "FROST_SIM_CXX": "clang++",
    }
    if change == "vlt_verif":
        config["FROST_VERILATOR_EXTRA_ARGS"] = "../verif/cocotb_tests/extra.vlt"
    elif change == "sram":
        config["FROST_VERILATOR_EXTRA_ARGS"] = "+define+FROST_SRAM_MACROS"
    elif change == "board":
        config["TOPLEVEL"] = "vcu118_frost"
    elif change == "fixtures":
        config["TOPLEVEL"] = "bram_ownership_harness"
    bundle = [{"key": "k1", "config": config}]
    tools_id = "image-" + "1" * 64
    base_env = {
        "VERILATOR_VERSION": "5.054",
        "FROST_VERILATOR_THREADS": "1",
        "FROST_DDR_MODEL_SEED": "rvv-100",
    }
    base_key = models.bundle_cache_key(
        "sim-k1", bundle, tools_id, env=base_env, root=repo
    )
    # Unrelated docs, transfer retries and runtime DDR seeds keep the key.
    (repo / "docs/unrelated.md").write_text("# edited docs\n")
    (repo / "hw/README.md").unlink()
    (repo / "tests/ci_transfers.py").write_text("SIMULATOR_RETRY_DELAYS = (5, 10)\n")
    assert (
        models.bundle_cache_key(
            "sim-k1",
            bundle,
            tools_id,
            env={**base_env, "FROST_DDR_MODEL_SEED": "rvv-200"},
            root=repo,
        )
        == base_key
    )
    # Plain frost ignores unreferenced verif/, asic/sram/, boards/, and tests/fixtures/.
    if change == "rtl":
        (repo / "verif/cocotb_tests/extra.vlt").write_text("`verilator_config\n// x\n")
        (repo / "asic/sram/frost_sram_1w1r.sv").write_text("module sram_x; endmodule\n")
        (repo / "boards/vcu118/vcu118_frost.sv").write_text("module bx; endmodule\n")
        (repo / "tests/fixtures/vcu118/ddr_subsys_wrapper.sv").write_text(
            "module ddr_x; endmodule\n"
        )
        assert (
            models.bundle_cache_key("sim-k1", bundle, tools_id, env=base_env, root=repo)
            == base_key
        )

    env = dict(base_env)
    mod_bundle = list(bundle)
    mod_tools = tools_id
    if change == "rtl":
        (repo / "hw/rtl/core.sv").write_text("module core; wire a; endmodule\n")
    elif change == "header":
        (repo / "hw/rtl/defs.svh").write_text("`define WIDTH 128\n")
    elif change == "filelist":
        (repo / "hw/rtl/frost.f").write_text("core.sv\n// extra\n")
    elif change == "vlt_hw":
        (repo / "hw/sim/frost_cocotb_visibility.vlt").write_text(
            "`verilator_config\npublic -module core\n"
        )
    elif change == "vlt_verif":
        (repo / "verif/cocotb_tests/extra.vlt").write_text(
            "`verilator_config\n// changed\n"
        )
    elif change == "cpp":
        (repo / "hw/sim/sim_assertions.cpp").write_text("void frost_assert() { ; }\n")
    elif change == "sram":
        (repo / "asic/sram/frost_sram_1w1r.sv").write_text("module sram2; endmodule\n")
    elif change == "board":
        (repo / "boards/vcu118/vcu118_frost.sv").write_text("module b2; endmodule\n")
    elif change == "fixtures":
        (repo / "tests/fixtures/vcu118/ddr_subsys_wrapper.sv").write_text(
            "module ddr2; endmodule\n"
        )
    elif change == "makefile":
        (repo / "tests/Makefile").write_text("TOPLEVEL ?= frost\n# edited\n")
    elif change == "filter_include":
        (repo / "tests/cocotb_test_filter.mk").write_text("# updated filter recipe\n")
    elif change == "cxxflags":
        env["CXXFLAGS"] = "-O2"
    elif change == "opt_fast":
        env["OPT_FAST"] = "-O3"
    elif change == "verilator_version":
        env["VERILATOR_VERSION"] = "5.056"
    elif change == "tools_id":
        mod_tools = "image-" + "2" * 64
    elif change == "model_config":
        mod_bundle = [{"key": "k1", "config": {**config, "FROST_COVERAGE": "0"}}]
    elif change == "compiler_choice":
        mod_bundle = [{"key": "k1", "config": {**config, "FROST_SIM_CXX": "g++"}}]

    changed_key = models.bundle_cache_key(
        "sim-k1", mod_bundle, mod_tools, env=env, root=repo
    )
    assert changed_key != base_key, change


def test_bundle_cache_key_tracks_native_rvv_latency(tmp_path: Path) -> None:
    """The explicit latency is a native build input. The campaign seed is not."""
    repo = _make_mini_repo(tmp_path)
    rvv_bundle = [{"key": "rvv-256", "vlen": 256}]
    tools_id = "image-" + "1" * 64

    def key(**env: str) -> str:
        return models.bundle_cache_key(
            "sim-rvv-256", rvv_bundle, tools_id, env=env, root=repo
        )

    assert (
        key() == key(FROST_DDR_MODEL_SEED="rvv-1") == key(FROST_DDR_MODEL_SEED="rvv-2")
    )
    assert key(DDR_MODEL_LATENCY="40") != key(DDR_MODEL_LATENCY="80")
    assert key() == key(FROST_RVY="1") != key(FROST_RVY="0")


@pytest.mark.parametrize(
    "corruption",
    (
        "none",
        "binary",
        "source",
        "tools_id",
        "cache_key",
        "compiler",
        "compiler_choice",
    ),
)
def test_save_and_restore_cached_bundle_restamps_scope_and_rejects_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    """Valid cached bundles restamp scope for the current run; mismatches fail cleanly."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")
    for var in models.CACHE_COMPILER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    tools_id = "image-" + "a" * 64
    bundle = [
        {"key": "k1", "config": {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"}}
    ]
    cache_key = models.bundle_cache_key("sim-k1", bundle, tools_id, env={}, root=repo)

    # Simulate a previous run producing sim-model-export/k1.
    built_dir = tmp_path / "run1-export"
    built_with = "g++" if corruption == "compiler_choice" else "clang++"
    _write_cached_model(
        built_dir / "k1", build=[f"CXX={built_with}", f"LINK={built_with}"]
    )

    expected = json.loads((built_dir / "k1/manifest.json").read_text())["command"]
    monkeypatch.setattr(models, "expected_command", lambda config: expected)
    cache_dir = tmp_path / "sim-model-cache"
    models.save_cached_bundle(bundle, built_dir, cache_dir, tools_id, cache_key)

    # New run with a different run ID and commit SHA.
    new_scope = ["200:sha256:new-img", "new-commit"]
    monkeypatch.setattr(models, "scope", lambda: new_scope)
    output_dir = tmp_path / "run2-export"
    req_tools = tools_id
    req_key = cache_key

    if corruption == "binary":
        (cache_dir / "k1" / "Vtop").write_bytes(b"corrupted")
    elif corruption == "source":
        (repo / "hw/rtl/core.sv").write_text("module core_v2; endmodule\n")
    elif corruption == "tools_id":
        req_tools = "image-" + "b" * 64
    elif corruption == "cache_key":
        req_key = cache_key + "-other"
    elif corruption == "compiler":
        monkeypatch.setenv("CXXFLAGS", "-O0")

    ok = models.restore_cached_bundle(bundle, cache_dir, output_dir, req_tools, req_key)
    if corruption == "none":
        assert ok is True
        restored_manifest = json.loads(
            (output_dir / "k1" / "manifest.json").read_text()
        )
        assert restored_manifest["scope"] == new_scope
        assert (output_dir / "k1" / "Vtop").read_bytes() == _TEST_ELF + b"k1"
        assert (output_dir / "k1" / "Vtop").stat().st_mode & 0o111
        assert not (output_dir / models.CACHE_META_FILE).exists()
    else:
        assert ok is False
        assert not output_dir.exists()


@pytest.mark.parametrize(
    ("config", "build_field", "expect_restore"),
    (
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            [
                "CXX=clang++",
                "LINK=clang++",
                "CFG_CXXFLAGS_PCH_I=-include-pch",
                "CFG_GCH_IF_CLANG=.gch",
            ],
            True,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "/opt/llvm/bin/toolchain-c++"},
            [
                "CXX=/opt/llvm/bin/toolchain-c++",
                "LINK=/opt/llvm/bin/toolchain-c++",
                "CFG_CXXFLAGS_PCH_I=-include-pch",
                "CFG_GCH_IF_CLANG=.gch",
            ],
            True,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "g++"},
            ["CXX=clang++", "LINK=clang++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++-other", "LINK=clang++-other"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["LINK=clang++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "CXX=g++", "LINK=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "CXX=clang++", "LINK=clang++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "CXX:=g++", "LINK=clang++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "CXX =g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "CXX :=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", " CXX=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "LINK =g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "LINK :=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", " LINK=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "CXX !=echo g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "LINK!=echo g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", "\nCXX=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            "CXX=clang++-other LINK=clang++-other",
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            "CXX=clang++ LINK=clang++",
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
            ["CXX=clang++", "LINK=clang++", 1],
            False,
        ),
        (
            {"TOPLEVEL": "frost"},
            ["CXX=g++", "LINK=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": ""},
            ["CXX=g++", "LINK=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": " g++ "},
            ["CXX=g++", "LINK=g++"],
            False,
        ),
        (
            {"TOPLEVEL": "frost", "FROST_SIM_CXX": "bin/renamed"},
            ["CXX=bin/renamed", "LINK=bin/renamed"],
            False,
        ),
    ),
)
def test_restore_cached_bundle_validates_compiler_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, str],
    build_field: Any,
    expect_restore: bool,
) -> None:
    """Restore requires one normalized compiler and exact single CXX/LINK list tokens."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")
    for var in models.CACHE_COMPILER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    tools_id = "image-" + "a" * 64
    bundle = [{"key": "k1", "config": config}]
    cache_key = models.bundle_cache_key("sim-k1", bundle, tools_id, env={}, root=repo)

    built_dir = tmp_path / "run1-export"
    _write_cached_model(built_dir / "k1", build=build_field)

    expected = json.loads((built_dir / "k1/manifest.json").read_text())["command"]
    monkeypatch.setattr(models, "expected_command", lambda config: expected)
    cache_dir = tmp_path / "sim-model-cache"
    models.save_cached_bundle(bundle, built_dir, cache_dir, tools_id, cache_key)

    new_scope = ["200:sha256:new-img", "new-commit"]
    monkeypatch.setattr(models, "scope", lambda: new_scope)
    output_dir = tmp_path / "run2-export"
    ok = models.restore_cached_bundle(
        bundle, cache_dir, output_dir, tools_id, cache_key
    )
    assert ok is expect_restore
    assert output_dir.exists() is expect_restore


def test_restore_cached_bundle_preserves_native_vlen_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native rvv-* models use vlen/use_native validation without FROST_SIM_CXX."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")

    tools_id = "image-" + "a" * 64
    bundle = [{"key": "rvv-256", "vlen": 256}]
    cache_key = models.bundle_cache_key(
        "sim-rvv-256", bundle, tools_id, env={}, root=repo
    )
    built_dir = tmp_path / "run1-export"
    model_dir = built_dir / "rvv-256"
    model_dir.mkdir(parents=True)
    binary = model_dir / "frost-native"
    binary.write_bytes(b"native-rvv-binary")
    meta = model_dir / "frost-native.json"
    meta.write_text('{"vlen": 256}\n')
    manifest = {
        "scope": ["100:sha256:old-img", "old-commit"],
        "vlen": 256,
        "threads": 4,
        "files": {
            "frost-native": models.checksum(binary),
            "frost-native.json": models.checksum(meta),
        },
    }
    (model_dir / "manifest.json").write_text(json.dumps(manifest) + "\n")
    cache_dir = tmp_path / "sim-model-cache"
    models.save_cached_bundle(bundle, built_dir, cache_dir, tools_id, cache_key)

    validated: list[Path] = []
    import rvv_simulator

    monkeypatch.setattr(
        rvv_simulator.VectorSimulator,
        "use_native",
        lambda self, path: validated.append(path),
    )
    new_scope = ["200:sha256:new-img", "new-commit"]
    monkeypatch.setattr(models, "scope", lambda: new_scope)
    output_dir = tmp_path / "run2-export"
    assert models.restore_cached_bundle(
        bundle, cache_dir, output_dir, tools_id, cache_key
    )
    assert len(validated) == 1
    restored = json.loads((output_dir / "rvv-256" / "manifest.json").read_text())
    assert restored["scope"] == new_scope


def test_bundle_cache_key_isolates_per_model_threads_without_global_env(
    tmp_path: Path,
) -> None:
    """build-sim-models omits global FROST_VERILATOR_THREADS; per-model config keys isolate t1 vs t4."""
    repo = _make_mini_repo(tmp_path)
    tools_id = "image-" + "1" * 64
    base_cfg = {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"}
    t1_bundle = [{"key": "k1", "config": base_cfg}]
    t4_bundle = [{"key": "k1", "config": {**base_cfg, "FROST_VERILATOR_THREADS": "4"}}]
    env = {"VERILATOR_VERSION": "5.054"}
    t1_key = models.bundle_cache_key("sim-k1", t1_bundle, tools_id, env=env, root=repo)
    t4_key = models.bundle_cache_key("sim-k1", t4_bundle, tools_id, env=env, root=repo)
    assert t1_key != t4_key
    assert t1_key == models.bundle_cache_key(
        "sim-k1",
        t1_bundle,
        tools_id,
        env={**env, "FROST_VERILATOR_THREADS": ""},
        root=repo,
    )
    # An explicit caller-level FROST_VERILATOR_THREADS override is still respected.
    assert t1_key != models.bundle_cache_key(
        "sim-k1",
        t1_bundle,
        tools_id,
        env={**env, "FROST_VERILATOR_THREADS": "4"},
        root=repo,
    )


def test_build_sim_models_workflow_uses_cross_run_actions_cache() -> None:
    """Builder jobs restore and save per-model slots via static actions/cache composites."""
    workflow = load_workflow(WORKFLOW)
    sweep = yaml.safe_load(
        (models.ROOT / ".github/workflows/multi-config-sweep.yml").read_text()
    )
    restore_action = yaml.safe_load(
        (models.ROOT / ".github/actions/sim-model-cache-restore/action.yml").read_text()
    )
    save_action = yaml.safe_load(
        (models.ROOT / ".github/actions/sim-model-cache-save/action.yml").read_text()
    )
    for action in (restore_action, save_action):
        assert "action-slots" in action["runs"]["steps"][0]["run"]
        assert "action-summary" in action["runs"]["steps"][-1]["run"]
    restore_steps = restore_action["runs"]["steps"][1:-1]
    save_steps = save_action["runs"]["steps"][1:-1]
    assert len(restore_steps) == len(save_steps) == models.CACHE_SLOTS
    for slot, (r_step, s_step) in enumerate(
        zip(restore_steps, save_steps, strict=True)
    ):
        assert r_step["uses"].startswith("actions/cache/restore@")
        assert s_step["uses"].startswith("actions/cache/save@")
        assert (
            r_step["with"]["path"]
            == s_step["with"]["path"]
            == f"sim-model-cache/${{{{ steps.slots.outputs.key_{slot} }}}}"
        )
        assert (
            r_step["with"]["key"]
            == s_step["with"]["key"]
            == f"${{{{ steps.slots.outputs.key_{slot} }}}}"
        )
        assert "restore-keys" not in r_step["with"]
        assert r_step["continue-on-error"] and s_step["continue-on-error"]
        assert f"steps.slots.outputs.save_{slot} == 'true'" in str(s_step["if"])

    for label, producer, uses_load_action in (
        ("build-sim-models", workflow["jobs"]["build-sim-models"], True),
        (
            "build-sim-models-secondary",
            workflow["jobs"]["build-sim-models-secondary"],
            False,
        ),
        ("build-sim-models-sweep", sweep["jobs"]["build-sim-models-sweep"], False),
    ):
        assert producer["permissions"] == {"contents": "read", "actions": "read"}, label
        steps = producer["steps"]
        assert "FROST_DDR_MODEL_SEED" not in producer.get("env", {}), label
        assert all(
            "FROST_DDR_MODEL_SEED" not in step.get("env", {}) for step in steps
        ), label
        if label == "build-sim-models":
            assert "FROST_VERILATOR_THREADS" not in producer.get("env", {}), label
            assert all(
                "FROST_VERILATOR_THREADS" not in step.get("env", {}) for step in steps
            ), label
        if uses_load_action:
            assert any(
                s.get("uses") == "./.github/actions/load-image"
                and s.get("with")
                == {
                    "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
                    "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
                }
                for s in steps
            ), label
        else:
            assert any(
                s.get("run") == "python3 tests/ci_transfers.py image" for s in steps
            ), label
            assert any(
                "zstd -dc /tmp/frost-dev.tar.zst | docker load" in str(s.get("run", ""))
                for s in steps
            ), label
        restore = next(
            s
            for s in steps
            if s.get("uses") == "./.github/actions/sim-model-cache-restore"
        )
        save = next(
            s
            for s in steps
            if s.get("uses") == "./.github/actions/sim-model-cache-save"
        )
        uploads = [
            s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")
        ]
        assert len(uploads) == 1, label
        assert uploads[0]["with"]["name"] == "${{ matrix.artifact }}"
        for slot in range(models.CACHE_SLOTS):
            assert restore["with"][f"key_{slot}"] == (
                f"${{{{ steps.model-cache-key.outputs.key_{slot} }}}}"
            )
            assert save["with"][f"key_{slot}"] == (
                f"${{{{ steps.model-cache-key.outputs.key_{slot} }}}}"
            )
            assert save["with"][f"save_{slot}"] == (
                f"${{{{ steps.build-or-restore.outputs.save_{slot} }}}}"
            )
        scripts = "\n".join(str(s.get("run", "")) for s in steps)
        assert "tests/ci_sim_models.py cache-keys" in scripts, label
        assert "tests/ci_sim_models.py build-or-restore" in scripts, label


def test_receive_downloads_independent_bundles_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both transfers can finish before a peer's retry budget is exhausted."""
    monkeypatch.setattr(models, "STORE", tmp_path / "models")
    barrier = threading.Barrier(2, timeout=60)
    finished: list[str] = []

    def download(artifact: str, **_kwargs: object) -> None:
        barrier.wait()
        finished.append(artifact)

    monkeypatch.setattr(models, "download", download)
    models.receive({"artifacts": ["sim-a", "sim-b"], "shared": [], "local": []})
    assert sorted(finished) == ["sim-a", "sim-b"]
    assert (models.STORE / "selection.json").is_file()


def test_bundle_cache_key_isolates_config_profiles(tmp_path: Path) -> None:
    """bundle_cache_key() produces disjoint keys per config profile and matches identical builds."""
    repo = _make_mini_repo(tmp_path)
    tools_id = "image-" + "1" * 64
    base_env = {"VERILATOR_VERSION": "5.054", "FROST_VERILATOR_THREADS": "1"}
    configs = {
        "non-rvy": models.settings(
            "frost", {"FROST_RANDOM_START": "1", "FROST_RVY": "0"}
        ),
        "rvy-hybrid": models.settings(
            "frost",
            {
                "FROST_RANDOM_START": "1",
                "FROST_VERILATOR_EXTRA_ARGS": RVY_DEFAULT,
            },
        ),
        "rvy-purecap": models.settings(
            "frost",
            {
                "FROST_RANDOM_START": "1",
                "FROST_VERILATOR_EXTRA_ARGS": "+define+FROST_RVY=1",
            },
        ),
    }
    keys = {}
    for profile, cfg in configs.items():
        model_key = models.group(cfg)
        bundle = [{"key": model_key, "config": cfg}]
        keys[profile] = models.bundle_cache_key(
            f"sim-t1-{profile}-{model_key}",
            bundle,
            tools_id,
            env=base_env,
            root=repo,
        )
    assert len(set(keys.values())) == len(configs)

    # Identical artifact, models, and inputs yield the exact same cache key.
    hybrid_cfg = configs["rvy-hybrid"]
    hybrid_key = models.group(hybrid_cfg)
    repeat = models.bundle_cache_key(
        f"sim-t1-rvy-hybrid-{hybrid_key}",
        [{"key": hybrid_key, "config": hybrid_cfg}],
        tools_id,
        env=base_env,
        root=repo,
    )
    assert repeat == keys["rvy-hybrid"]


def test_secondary_and_sweep_workflows_forward_compiler_env() -> None:
    """No secondary or sweep job overrides FROST_SIM_CXX; raw docker runs forward it."""
    sweep_path = models.ROOT / ".github/workflows/multi-config-sweep.yml"
    ci_workflow = load_workflow(WORKFLOW)
    sweep_workflow = load_workflow(sweep_path)
    for label, wf in (
        ("ci.yml", ci_workflow),
        ("multi-config-sweep.yml", sweep_workflow),
    ):
        for name, job in wf["jobs"].items():
            assert "FROST_SIM_CXX" not in job.get("env", {}), (label, name)
            for step in job.get("steps", []):
                assert "FROST_SIM_CXX" not in step.get("env", {}), (label, name)
    raw_forwarded = 0
    for name in ("test-arch-tier3", "test-riscv-tier3"):
        for step in sweep_workflow["jobs"][name]["steps"]:
            script = step.get("run", "")
            if "-e FROST_SIM_MODELS " in script:
                assert "-e FROST_SIM_CXX " in script, name
                assert "-e FROST_SKIP_SUBMODULE_INIT " in script, name
                raw_forwarded += 1
    assert raw_forwarded == 4
    for key in ("VERILATOR_VERSION", "YOSYS_VERSION", "SBY_VERSION", "FROST_SIM_CXX"):
        assert sweep_workflow["env"][key] == ci_workflow["env"][key], key


def test_receive_copies_and_validates_only_requested_shared_keys_from_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-model batch artifacts copy and validate only keys in request['shared']."""
    store = tmp_path / ".ci-sim-models"
    monkeypatch.setattr(models, "STORE", store)
    monkeypatch.setenv("GITHUB_RUN_ID", "777")
    identity = ["777:sha256:img", "cafebabe"]
    monkeypatch.setattr(models, "scope", lambda: identity)
    models.selection.cache_clear()

    def fake_download(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        directory = Path(cmd[cmd.index("--dir") + 1])
        # Requested key k1 is valid; sibling k2 has a corrupt binary and k3 lacks manifest.
        k1 = directory / "aaaa1111aaaa1111aaaa1111"
        k1.mkdir()
        (k1 / "Vtop").write_bytes(b"good-vtop")
        (k1 / "Vtop__verFiles.dat").write_text("")
        (k1 / "manifest.json").write_text(
            json.dumps(
                {
                    "scope": identity,
                    "files": {
                        "Vtop": models.checksum(k1 / "Vtop"),
                        "Vtop__verFiles.dat": models.checksum(
                            k1 / "Vtop__verFiles.dat"
                        ),
                    },
                }
            )
        )
        k2 = directory / "bbbb2222bbbb2222bbbb2222"
        k2.mkdir()
        (k2 / "Vtop").write_bytes(b"corrupt")
        (k2 / "Vtop__verFiles.dat").write_text("")
        (k2 / "manifest.json").write_text(
            json.dumps({"scope": identity, "files": {"Vtop": "0" * 64}})
        )
        k3 = directory / "cccc3333cccc3333cccc3333"
        k3.mkdir()
        (k3 / "extra.txt").write_text("unused")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(models.subprocess, "run", fake_download)
    request = {
        "artifacts": ["sim-batch-abcdef0123456789"],
        "shared": ["aaaa1111aaaa1111aaaa1111"],
        "local": [],
    }
    models.receive(request)
    assert sorted(p.name for p in store.iterdir()) == [
        "aaaa1111aaaa1111aaaa1111",
        "selection.json",
    ]
    assert not (store / "bbbb2222bbbb2222bbbb2222").exists()
    assert not (store / "cccc3333cccc3333cccc3333").exists()

    # Invalid or duplicate shared keys fail closed before creating STORE.
    monkeypatch.setattr(models, "STORE", tmp_path / ".ci-sim-models-bad")
    for bad in (
        {"artifacts": ["sim-a"], "shared": ["../escape"], "local": []},
        {"artifacts": ["sim-a"], "shared": ["a/b"], "local": []},
        {"artifacts": ["sim-a"], "shared": ["k1", "k1"], "local": []},
    ):
        with pytest.raises(ValueError):
            models.receive(bad)
        assert not (tmp_path / ".ci-sim-models-bad").exists()


def test_verilator_cache_inputs_narrowing_for_shared_toplevels() -> None:
    """Non-frost.f shared toplevels hash exact manifests; frost.f tops keep hw/ only."""
    repo = models.ROOT.resolve()
    narrow_expectations = {
        "coherence_cluster_test_harness": (
            "hw/rtl/lib/cache/coherence_home.f",
            "hw/rtl/lib/cache/coherence_types.svh",
            "hw/sim/fix_verilator_mtask_ids.py",
        ),
        "coherence_prefetch_test_harness": (
            "hw/rtl/lib/cache/coherence_home.f",
            "hw/rtl/lib/cache/l2_stream_prefetcher.sv",
            "hw/rtl/lib/cache/coherence_prefetch_test_harness.sv",
        ),
        "frost_cache_test_harness": (
            "hw/rtl/lib/ram/ram.f",
            "hw/rtl/lib/cache/cache.f",
            "hw/sim/ddr_line_monitor.sv",
        ),
        "tomasulo_wrapper": (
            "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f",
            "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv",
        ),
        "tomasulo_coherent_cut_test_harness": (
            "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f",
            "hw/rtl/lib/cache/coherence_home.f",
            "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/"
            "tomasulo_coherent_cut_test_harness.sv",
        ),
    }
    for top, required in narrow_expectations.items():
        inputs = {
            p.relative_to(repo).as_posix()
            for p in models.verilator_cache_inputs(
                [{"key": "k", "config": {"TOPLEVEL": top, "FROST_SIM_CXX": "clang++"}}],
                root=repo,
            )
        }
        for rel in required:
            assert rel in inputs, (top, rel)
        assert "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv" not in inputs, top
        assert not any(
            p.startswith(("boards/", "tests/fixtures/", "asic/sram/", "verif/"))
            for p in inputs
        ), top

    # All frost.f-based shared toplevels keep full hw/ but exclude boards, fixtures, sram, verif.
    for top in (
        "frost",
        "platform_top",
        "soc_top",
        "vec_unit",
        "vec_engine",
        "vec_fp_exec",
    ):
        inputs = {
            p.relative_to(repo).as_posix()
            for p in models.verilator_cache_inputs(
                [{"key": "k", "config": {"TOPLEVEL": top, "FROST_SIM_CXX": "clang++"}}],
                root=repo,
            )
        }
        assert "hw/rtl/frost.f" in inputs, top
        assert "hw/sim/frost_cocotb_visibility.vlt" in inputs, top
        assert not any(
            p.startswith(("boards/", "tests/fixtures/", "asic/sram/", "verif/"))
            for p in inputs
        ), top


def test_verilator_cache_inputs_covers_makefile_special_tree_references() -> None:
    """Every boards/, tests/fixtures/, verif/, and asic/sram/ Makefile path is covered."""
    repo = models.ROOT.resolve()
    text = (repo / "tests/Makefile").read_text(encoding="utf-8")
    top_stack: list[list[str]] = []
    seen_special = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if m := re.match(r"ifeq\s+\(\$\(TOPLEVEL\),([^)]+)\)", stripped):
            top_stack.append([m.group(1).strip()])
        elif m := re.match(
            r"ifneq\s+\(\$\(filter\s+\$\(TOPLEVEL\),([^)]+)\),\)", stripped
        ):
            top_stack.append(m.group(1).split())
        elif m := re.match(
            r"ifneq\s+\(\$\(filter\s+([^,]+),\$\(TOPLEVEL\)\),\)", stripped
        ):
            top_stack.append(m.group(1).split())
        elif stripped.startswith(("ifeq ", "ifneq ", "ifdef ", "ifndef ")):
            top_stack.append(top_stack[-1] if top_stack else [])
        elif m := re.match(r"else\s+ifeq\s+\(\$\(TOPLEVEL\),([^)]+)\)", stripped):
            if top_stack:
                top_stack[-1] = [m.group(1).strip()]
        elif m := re.match(
            r"else\s+ifneq\s+\(\$\(filter\s+\$\(TOPLEVEL\),([^)]+)\),\)", stripped
        ):
            if top_stack:
                top_stack[-1] = m.group(1).split()
        elif m := re.match(
            r"else\s+ifneq\s+\(\$\(filter\s+([^,]+),\$\(TOPLEVEL\)\),\)", stripped
        ):
            if top_stack:
                top_stack[-1] = m.group(1).split()
        elif stripped == "else":
            if top_stack:
                top_stack[-1] = []
        elif stripped == "endif":
            if top_stack:
                top_stack.pop()

        current_tops = top_stack[-1] if top_stack else []
        if stripped.startswith("$(VCU118_CONE):"):
            current_tops = ["vcu118_frost"]
        elif stripped.startswith("$(X3_CONE):"):
            current_tops = ["x3_frost"]

        for match in re.finditer(
            r"\$\(ROOT\)/((?:boards|tests/fixtures|verif)/[A-Za-z0-9_./-]+\.(?:sv|v|vlt))",
            stripped,
        ):
            rel = match.group(1)
            if not current_tops or not (repo / rel).is_file():
                continue
            seen_special += 1
            for top in current_tops:
                inputs = {
                    p.relative_to(repo).as_posix()
                    for p in models.verilator_cache_inputs(
                        [
                            {
                                "key": "k",
                                "config": {"TOPLEVEL": top, "FROST_SIM_CXX": "clang++"},
                            }
                        ],
                        root=repo,
                    )
                }
                assert rel in inputs, (top, rel)
    assert seen_special >= 25
    sram_inputs = {
        p.relative_to(repo).as_posix()
        for p in models.verilator_cache_inputs(
            [
                {
                    "key": "k",
                    "config": {
                        "TOPLEVEL": "frost",
                        "FROST_SIM_CXX": "clang++",
                        "FROST_VERILATOR_EXTRA_ARGS": "+define+FROST_SRAM_MACROS",
                    },
                }
            ],
            root=repo,
        )
    }
    assert "asic/sram/frost_sram_1w1r.sv" in sram_inputs


@pytest.mark.usefixtures("make_paths")
def test_default_flag_canonicalization_preserves_precedence(tmp_path: Path) -> None:
    """Redundant frost defaults canonicalize safely without breaking override order."""
    base = models.settings("frost", {"FROST_RANDOM_START": "1"})
    for extra in (
        "+define+FROST_SIM_ASSERTIONS",
        "-GMEMORY_LINK_STAGES=0",
        "-GENABLE_CACHED_TIER=1",
        "-GSIM_FAST_MAINT=1",
        "-GMISALIGNED_HW=1",
        "+define+FROST_SIM_ASSERTIONS -GMEMORY_LINK_STAGES=0 -GENABLE_CACHED_TIER=1 "
        "-GSIM_FAST_MAINT=1 -GMISALIGNED_HW=1",
    ):
        assert (
            models.settings(
                "frost",
                {"FROST_RANDOM_START": "1", "FROST_VERILATOR_EXTRA_ARGS": extra},
            )
            == base
        ), extra

    # Repeated/conflicting assignments preserve last-override-wins precedence.
    override_0_then_1 = models.settings(
        "frost",
        {"FROST_VERILATOR_EXTRA_ARGS": "-GENABLE_CACHED_TIER=0 -GENABLE_CACHED_TIER=1"},
    )
    override_1_then_0 = models.settings(
        "frost",
        {"FROST_VERILATOR_EXTRA_ARGS": "-GENABLE_CACHED_TIER=1 -GENABLE_CACHED_TIER=0"},
    )
    assert override_0_then_1 != override_1_then_0
    assert "-GENABLE_CACHED_TIER=1" in override_0_then_1["FROST_VERILATOR_EXTRA_ARGS"]
    assert "-GENABLE_CACHED_TIER=0" in override_0_then_1["FROST_VERILATOR_EXTRA_ARGS"]

    # Non-default env values keep explicit -G overrides that undo them.
    assert (
        "-GMISALIGNED_HW=1"
        in models.settings(
            "frost",
            {
                "ENABLE_CACHED_TIER": "0",
                "FROST_VERILATOR_EXTRA_ARGS": "-GMISALIGNED_HW=1",
            },
        )["FROST_VERILATOR_EXTRA_ARGS"]
    )
    assert (
        "-GENABLE_CACHED_TIER=1"
        in models.settings(
            "frost",
            {
                "ENABLE_CACHED_TIER": "0",
                "FROST_VERILATOR_EXTRA_ARGS": "-GENABLE_CACHED_TIER=1",
            },
        )["FROST_VERILATOR_EXTRA_ARGS"]
    )
    assert (
        "-GMISALIGNED_HW=1"
        in models.settings(
            "frost",
            {"MISALIGNED_HW": "0", "FROST_VERILATOR_EXTRA_ARGS": "-GMISALIGNED_HW=1"},
        )["FROST_VERILATOR_EXTRA_ARGS"]
    )

    # Non-frost toplevels never drop frost Makefile defaults.
    assert (
        "+define+FROST_SIM_ASSERTIONS"
        in models.settings(
            "platform_top",
            {
                "FROST_VERILATOR_EXTRA_ARGS": "+define+FROST_SIM_ASSERTIONS -GENABLE_CACHED_TIER=1"
            },
        )["FROST_VERILATOR_EXTRA_ARGS"]
    )

    # compile_command() deduplicates matching defaults while preserving overrides.
    assert models.compile_command(
        [
            "verilator",
            "+define+FROST_SIM_ASSERTIONS",
            "-GENABLE_CACHED_TIER=1",
            "-GMISALIGNED_HW=1",
            "extra.vlt",
            "+define+FROST_SIM_ASSERTIONS",
            "-GENABLE_CACHED_TIER=1",
            "-GMISALIGNED_HW=1",
        ],
        "",
    ) == models.compile_command(
        [
            "verilator",
            "+define+FROST_SIM_ASSERTIONS",
            "-GENABLE_CACHED_TIER=1",
            "-GMISALIGNED_HW=1",
            "extra.vlt",
        ],
        "",
    )
    assert models.compile_command(
        ["verilator", "-GENABLE_CACHED_TIER=0", "-GENABLE_CACHED_TIER=1"], ""
    ) != models.compile_command(
        ["verilator", "-GENABLE_CACHED_TIER=1", "-GENABLE_CACHED_TIER=0"], ""
    )

    if shutil.which("cocotb-config") is not None:
        default_cmd = _makefile_compile_command(tmp_path, {}, top="frost")
        explicit_cmd = _makefile_compile_command(
            tmp_path,
            {
                "FROST_VERILATOR_EXTRA_ARGS": (
                    "+define+FROST_SIM_ASSERTIONS -GMEMORY_LINK_STAGES=0 "
                    "-GENABLE_CACHED_TIER=1 -GSIM_FAST_MAINT=1 -GMISALIGNED_HW=1"
                )
            },
            top="frost",
        )
        assert explicit_cmd == default_cmd


def test_per_model_cache_slots_and_partial_hit_build_or_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-model cache keys ignore batch grouping and rebuild only missed/corrupt slots."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")
    for var in models.CACHE_COMPILER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    tools_id = "image-" + "c" * 64
    m_a = {"key": "aaa1", "config": {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"}}
    m_b = {
        "key": "bbb2",
        "config": {
            "TOPLEVEL": "frost",
            "FROST_COVERAGE": "1",
            "FROST_SIM_CXX": "clang++",
        },
    }
    m_c = {
        "key": "ccc3",
        "config": {
            "TOPLEVEL": "frost",
            "FROST_RANDOM_START": "1",
            "FROST_SIM_CXX": "clang++",
        },
    }
    planned = models.plan_cache_slots(
        "sim-batch-abcdef0123456789", [m_c, m_a, m_b], tools_id, env={}, root=repo
    )
    assert planned["mode"] == "models"
    assert len(planned["keys"]) == 3
    assert planned["key_3"] == "" and planned["key_4"] == ""
    # Rebatching under a different artifact name keeps every per-model key identical.
    rebatched = models.plan_cache_slots(
        "sim-batch-fedcba9876543210", [m_a, m_b], tools_id, env={}, root=repo
    )
    assert rebatched["keys"][:2] == planned["keys"][:2]

    # Over-capacity rollback bundles fall back cleanly to bundle mode in slot 0.
    many = [
        {
            "key": f"m{i:02d}",
            "config": {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"},
        }
        for i in range(models.CACHE_SLOTS + 1)
    ]
    fallback = models.plan_cache_slots("sim-m00", many, tools_id, env={}, root=repo)
    assert fallback["mode"] == "bundle"
    assert len(fallback["keys"]) == 1
    assert fallback["key_0"] == fallback["keys"][0]
    assert fallback["key_1"] == ""

    # Prepare slot 0 (valid hit), slot 1 (cache miss), slot 2 (corrupt hit).
    cache_dir = tmp_path / "cache"
    built_keys: list[str] = []
    new_scope = ["200:sha256:new-img", "new-commit"]
    monkeypatch.setattr(models, "scope", lambda: new_scope)

    def make_valid_export(model_key: str, dest: Path) -> None:
        _write_cached_model(dest / model_key)

    seed_export = tmp_path / "seed"
    make_valid_export("aaa1", seed_export)
    make_valid_export("ccc3", seed_export)
    expected = json.loads((seed_export / "aaa1/manifest.json").read_text())["command"]
    monkeypatch.setattr(models, "expected_command", lambda config: expected)
    models.save_cached_bundle(
        [m_a], seed_export, cache_dir / planned["keys"][0], tools_id, planned["keys"][0]
    )
    models.save_cached_bundle(
        [m_c], seed_export, cache_dir / planned["keys"][2], tools_id, planned["keys"][2]
    )
    (cache_dir / planned["keys"][2] / "ccc3" / "Vtop").write_bytes(b"corrupted-cache")

    def fake_build_bundle(batch: list[dict[str, Any]], output: Path) -> None:
        for model in batch:
            key = str(model["key"])
            built_keys.append(key)
            make_valid_export(key, output)
            manifest_path = output / key / "manifest.json"
            data = json.loads(manifest_path.read_text())
            data["scope"] = new_scope
            manifest_path.write_text(json.dumps(data) + "\n")

    monkeypatch.setattr(models, "build_bundle", fake_build_bundle)
    export_dir = tmp_path / "export"
    outcome = models.build_or_restore_bundle(
        [m_c, m_a, m_b],
        cache_dir,
        export_dir,
        tools_id,
        planned["mode"],
        planned["keys"],
        [True, False, True, False, False],
    )
    assert built_keys == ["bbb2", "ccc3"]
    assert outcome["restored"] is False
    assert outcome["restored_count"] == 1
    assert outcome["built_count"] == 2
    assert outcome["save_0"] is False
    assert outcome["save_1"] is True
    assert outcome["save_2"] is False
    assert sorted(p.name for p in export_dir.iterdir()) == ["aaa1", "bbb2", "ccc3"]
    assert (
        json.loads((export_dir / "aaa1" / "manifest.json").read_text())["scope"]
        == new_scope
    )
    assert (
        cache_dir / planned["keys"][1] / "bbb2" / "Vtop"
    ).read_bytes() == _TEST_ELF + b"bbb2"


def test_verilator_cache_inputs_sram_variants_extra_filelists_and_fallbacks(
    tmp_path: Path,
) -> None:
    """SRAM macro substrings, extra -f/-F lists, $(ROOT) paths, and fallbacks are complete."""
    repo = models.ROOT.resolve()

    # SRAM macro matching follows tests/Makefile substring semantics.
    for extra_args in (
        "+define+FROST_SRAM_MACROS",
        "+define+FROST_SRAM_MACROS=1",
        "+define+FROST_SRAM_MACROS+EXTRA",
        "+define+X+FROST_SRAM_MACROS",
        "-DFROST_SRAM_MACROS=1",
    ):
        inputs = {
            p.relative_to(repo).as_posix()
            for p in models.verilator_cache_inputs(
                [
                    {
                        "key": "k",
                        "config": {
                            "TOPLEVEL": "frost",
                            "FROST_SIM_CXX": "clang++",
                            "FROST_VERILATOR_EXTRA_ARGS": extra_args,
                        },
                    }
                ],
                root=repo,
            )
        }
        assert "asic/sram/frost_sram_1w1r.sv" in inputs, extra_args
        assert "asic/sram/frost_sram_2rw.sv" in inputs, extra_args

    # Extra -f filelist on a narrow toplevel expands recursively without forcing full hw/.
    cdc_inputs = {
        p.relative_to(repo).as_posix()
        for p in models.verilator_cache_inputs(
            [
                {
                    "key": "k",
                    "config": {
                        "TOPLEVEL": "coherence_cluster_test_harness",
                        "FROST_SIM_CXX": "clang++",
                        "FROST_VERILATOR_EXTRA_ARGS": "-f ../hw/rtl/lib/cdc/cdc.f",
                    },
                }
            ],
            root=repo,
        )
    }
    for rel in (
        "hw/rtl/lib/cdc/cdc.f",
        "hw/rtl/lib/cdc/cdc_sync.sv",
        "hw/rtl/lib/cdc/cdc_reset_sync.sv",
        "hw/rtl/lib/cdc/cdc_gray_count.sv",
        "hw/rtl/lib/cdc/cdc_mailbox.sv",
        "hw/rtl/lib/cdc/cdc_reset_pair.sv",
        "hw/rtl/lib/cdc/cdc_reset_hold.sv",
    ):
        assert rel in cdc_inputs, rel
    assert "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv" not in cdc_inputs

    # Literal $(ROOT)/... paths in FROST_VERILATOR_EXTRA_ARGS resolve and hash cleanly.
    root_overlay_inputs = {
        p.relative_to(repo).as_posix()
        for p in models.verilator_cache_inputs(
            [
                {
                    "key": "k",
                    "config": {
                        "TOPLEVEL": "frost",
                        "FROST_SIM_CXX": "clang++",
                        "FROST_VERILATOR_EXTRA_ARGS": "$(ROOT)/verif/cocotb_tests/fpu_squash.vlt",
                    },
                }
            ],
            root=repo,
        )
    }
    assert "verif/cocotb_tests/fpu_squash.vlt" in root_overlay_inputs

    # Unterminated quotes in FROST_VERILATOR_EXTRA_ARGS or extra .f lists, and
    # ambiguous include/search flags, fall back cleanly to full hw/ instead of crashing.
    mini = _make_mini_repo(tmp_path)
    (mini / "hw/rtl/extra_other.sv").write_text("module extra_other; endmodule\n")
    (mini / "hw/rtl/lib/cache").mkdir(parents=True, exist_ok=True)
    (mini / "hw/rtl/lib/cache/coherence_home.f").write_text(
        "$(ROOT)/hw/rtl/core.sv\n", encoding="utf-8"
    )
    (mini / "hw/rtl/bad_quote.f").write_text('"unterminated\n', encoding="utf-8")
    (mini / "verif/inc_dir").mkdir(parents=True, exist_ok=True)
    (mini / "verif/inc_dir/custom_inc.svh").write_text("`define X 1\n")
    (mini / "hw/rtl/rel_dir").mkdir(parents=True, exist_ok=True)
    (mini / "hw/rtl/rel_dir/local_unit.sv").write_text("module local_unit; endmodule\n")
    (mini / "hw/rtl/rel_dir/rel_list.f").write_text("local_unit.sv\n", encoding="utf-8")

    for bad_extra in (
        '-f "../hw/rtl/bad_quote.f',
        "-f ../hw/rtl/bad_quote.f",
        "-f ../hw/rtl/does_not_exist.f",
        "-I ../verif/inc_dir",
        "+incdir+../verif/inc_dir",
        "-y ../verif/inc_dir",
        "-z",
        "-f ../hw/rtl/rel_dir/rel_list.f",
    ):
        found = {
            p.relative_to(mini).as_posix()
            for p in models.verilator_cache_inputs(
                [
                    {
                        "key": "k",
                        "config": {
                            "TOPLEVEL": "coherence_cluster_test_harness",
                            "FROST_SIM_CXX": "clang++",
                            "FROST_VERILATOR_EXTRA_ARGS": bad_extra,
                        },
                    }
                ],
                root=mini,
            )
        }
        assert "hw/rtl/extra_other.sv" in found, bad_extra
        if "inc_dir" in bad_extra:
            assert "verif/inc_dir/custom_inc.svh" in found, bad_extra

    # -F resolves relative entries against the manifest's directory (matching Verilator).
    cap_f_found = {
        p.relative_to(mini).as_posix()
        for p in models.verilator_cache_inputs(
            [
                {
                    "key": "k",
                    "config": {
                        "TOPLEVEL": "coherence_cluster_test_harness",
                        "FROST_SIM_CXX": "clang++",
                        "FROST_VERILATOR_EXTRA_ARGS": "-F ../hw/rtl/rel_dir/rel_list.f",
                    },
                }
            ],
            root=mini,
        )
    }
    assert "hw/rtl/rel_dir/local_unit.sv" in cap_f_found
    assert "hw/rtl/extra_other.sv" not in cap_f_found

    # Extra -f and -F file lists that also contain search flags (-I, -v, +libext+)
    # must fall back to full hw/ WITHOUT dropping the list itself, its explicit
    # overlays, or in-repository search targets.
    tools_id = "image-" + "e" * 64
    (mini / "verif/cocotb_tests/cache").mkdir(parents=True, exist_ok=True)
    overlay = mini / "verif/cocotb_tests/fpu_squash.vlt"
    overlay.write_text("`verilator_config\n", encoding="utf-8")
    lib_sv = mini / "verif/cocotb_tests/cache/cache_dma_peer.sv"
    lib_sv.write_text("module cache_dma_peer; endmodule\n", encoding="utf-8")
    list_file = mini / "verif/list.f"

    for flag_mode, overlay_entry, search_entries in (
        (
            "-f",
            "../verif/cocotb_tests/fpu_squash.vlt",
            (
                "-I ../verif/cocotb_tests",
                "-I../verif/cocotb_tests",
                "-v ../verif/cocotb_tests/cache/cache_dma_peer.sv",
                "+libext+.sv",
            ),
        ),
        (
            "-F",
            "cocotb_tests/fpu_squash.vlt",
            (
                "-I cocotb_tests",
                "-Icocotb_tests",
                "-v cocotb_tests/cache/cache_dma_peer.sv",
                "+libext+.sv",
            ),
        ),
    ):
        for search_line in search_entries:
            base_list_text = f"{overlay_entry}\n{search_line}\n"
            list_file.write_text(base_list_text, encoding="utf-8")
            overlay.write_text("`verilator_config\n", encoding="utf-8")
            lib_sv.write_text("module cache_dma_peer; endmodule\n", encoding="utf-8")
            model_entry = {
                "key": "k",
                "config": {
                    "TOPLEVEL": "coherence_cluster_test_harness",
                    "FROST_SIM_CXX": "clang++",
                    "FROST_VERILATOR_EXTRA_ARGS": f"{flag_mode} ../verif/list.f",
                },
            }
            found_set = {
                p.relative_to(mini).as_posix()
                for p in models.verilator_cache_inputs([model_entry], root=mini)
            }
            assert "hw/rtl/extra_other.sv" in found_set, (flag_mode, search_line)
            assert "verif/list.f" in found_set, (flag_mode, search_line)
            assert "verif/cocotb_tests/fpu_squash.vlt" in found_set, (
                flag_mode,
                search_line,
            )
            if "-I" in search_line or "-v" in search_line:
                assert "verif/cocotb_tests/cache/cache_dma_peer.sv" in found_set, (
                    flag_mode,
                    search_line,
                )

            key_before = models.model_cache_key(
                model_entry, tools_id, env={}, root=mini
            )

            # Editing the overlay independently changes the cache key.
            overlay.write_text("`verilator_config\n// overlay edit\n", encoding="utf-8")
            key_after_overlay = models.model_cache_key(
                model_entry, tools_id, env={}, root=mini
            )
            assert key_after_overlay != key_before, (flag_mode, search_line)
            overlay.write_text("`verilator_config\n", encoding="utf-8")

            # Editing the external list itself independently changes the cache key.
            list_file.write_text(
                base_list_text + "# list comment edit\n", encoding="utf-8"
            )
            key_after_list = models.model_cache_key(
                model_entry, tools_id, env={}, root=mini
            )
            assert key_after_list != key_before, (flag_mode, search_line)


def test_producer_and_consumer_reject_malformed_keys_and_array_cache_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed, duplicate, or overlapping keys fail before filesystem side effects."""
    repo = _make_mini_repo(tmp_path)
    tools_id = "image-" + "d" * 64
    cfg = {"TOPLEVEL": "frost", "FROST_SIM_CXX": "clang++"}

    bad_lists: list[list[dict[str, Any]]] = [
        [{"key": "../outside", "config": cfg}],
        [{"key": "/abs", "config": cfg}],
        [{"key": "", "config": cfg}],
        [{"key": "selection.json", "config": cfg}],
        [{"key": "cache-meta.json", "config": cfg}],
        [{"key": "dup", "config": cfg}, {"key": "dup", "config": cfg}],
    ]

    build_calls: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(
        models, "build_bundle", lambda batch, _out: build_calls.append(batch)
    )
    sentinel_dir = tmp_path / "existing-output"
    sentinel_dir.mkdir()
    sentinel_file = sentinel_dir / "keep.txt"
    sentinel_file.write_text("untouched")

    for bad in bad_lists:
        with pytest.raises(ValueError):
            models.bundle_cache_key("sim-bad", bad, tools_id, env={}, root=repo)
        with pytest.raises(ValueError):
            models.plan_cache_slots("sim-bad", bad, tools_id, env={}, root=repo)
        with pytest.raises(ValueError):
            models.save_cached_bundle(bad, tmp_path, sentinel_dir, tools_id, "k")
        with pytest.raises(ValueError):
            models.restore_cached_bundle(bad, tmp_path, sentinel_dir, tools_id, "k")
        with pytest.raises(ValueError):
            models.build_or_restore_bundle(
                bad,
                tmp_path / "cache",
                sentinel_dir,
                tools_id,
                "models",
                ["k"],
                [False],
            )
    for bad_key in ("../outside", "/abs", "", "selection.json"):
        with pytest.raises(ValueError):
            models.model_cache_key(
                {"key": bad_key, "config": cfg}, tools_id, env={}, root=repo
            )
    assert build_calls == []
    assert sentinel_file.read_text() == "untouched"

    # bundle_cache_key validates models before calling root.resolve().
    resolve_calls = 0

    class _SpyRoot:
        def resolve(self) -> Path:
            nonlocal resolve_calls
            resolve_calls += 1
            return repo

    with pytest.raises(ValueError):
        models.bundle_cache_key(
            "sim-k",
            [{"key": "", "config": cfg}],
            tools_id,
            env={},
            root=_SpyRoot(),  # type: ignore[arg-type]
        )
    assert resolve_calls == 0

    # Real build_bundle also rejects malformed/duplicate keys before building.
    monkeypatch.undo()
    subprocess_calls: list[object] = []
    monkeypatch.setattr(
        models.subprocess,
        "run",
        lambda *args, **kwargs: subprocess_calls.append(args),
    )
    for bad in bad_lists:
        with pytest.raises(ValueError):
            models.build_bundle(bad, tmp_path / "out")
    assert subprocess_calls == []

    # receive() rejects malformed/duplicate local keys, shared/local overlap,
    # symlinked downloaded entries, and unexpected extra directories in STORE.
    bad_store = tmp_path / "bad-store"
    monkeypatch.setattr(models, "STORE", bad_store)
    for bad_req in (
        {"artifacts": [], "shared": [], "local": ["../bad"]},
        {"artifacts": [], "shared": [], "local": ["dup", "dup"]},
        {"artifacts": [], "shared": ["same"], "local": ["same"]},
        {"artifacts": [""], "shared": [], "local": []},
    ):
        with pytest.raises(ValueError):
            models.receive(bad_req)
        assert not bad_store.exists()

    # Unexpected files placed into STORE by a downloader fail closed before selection.json.
    extra_store = tmp_path / "extra-store"
    monkeypatch.setattr(models, "STORE", extra_store)

    def dirty_download(_artifact: str, *, allowed_keys: object = None) -> None:
        (extra_store / "unrequested").mkdir()

    monkeypatch.setattr(models, "download", dirty_download)
    with pytest.raises(ValueError, match="unexpected entries"):
        models.receive({"artifacts": ["sim-a"], "shared": [], "local": []})
    assert not (extra_store / "selection.json").exists()

    # download() refuses symlinked model entries for requested keys.
    monkeypatch.undo()
    sym_store = tmp_path / "sym-store"
    sym_store.mkdir()
    monkeypatch.setattr(models, "STORE", sym_store)
    monkeypatch.setenv("GITHUB_RUN_ID", "888")
    outside_target = tmp_path / "outside-target"
    outside_target.mkdir()

    def fake_sym_download(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess:
        dest = Path(cmd[cmd.index("--dir") + 1])
        (dest / "symkey").symlink_to(outside_target)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(models.subprocess, "run", fake_sym_download)
    with pytest.raises(ValueError, match="symlinked"):
        models.download("sim-sym", allowed_keys={"symkey"})
    assert not (sym_store / "symkey").exists()

    # Recursive payload symlink refusal on BOTH receive() and restore_cached_bundle()
    # (including partial-hit rebuild of only the affected slot and sibling filtering).
    monkeypatch.undo()
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")
    for var in models.CACHE_COMPILER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    rec_scope = ["300:sha256:img", "deadbeef"]
    monkeypatch.setattr(models, "scope", lambda: rec_scope)

    def write_valid_model(base_dir: Path, model_key: str) -> Path:
        mdir = base_dir / model_key
        _write_cached_model(mdir)
        path = mdir / "manifest.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), scope=rec_scope)))
        return mdir

    for payload_kind in ("Vtop", "manifest.json"):
        # 1. download() + receive() refuse payload symlinks, leaving no selection.json,
        #    while ignoring an unrequested sibling model (even if it contains symlinks).
        rec_store = tmp_path / f"rec-sym-{payload_kind}"
        monkeypatch.setattr(models, "STORE", rec_store)
        monkeypatch.setenv("GITHUB_RUN_ID", "901")

        def make_payload_sym_download(
            target_file: str,
        ) -> Any:
            def _run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
                dest = Path(cmd[cmd.index("--dir") + 1])
                mdir = write_valid_model(dest, "goodkey")
                real_data = mdir / "real_payload"
                (mdir / target_file).rename(real_data)
                (mdir / target_file).symlink_to(real_data.name)
                unreq = dest / "unrequested_sib"
                unreq.mkdir()
                (unreq / "bad_link").symlink_to(outside_target)
                return subprocess.CompletedProcess(cmd, 0)

            return _run

        monkeypatch.setattr(
            models.subprocess, "run", make_payload_sym_download(payload_kind)
        )
        with pytest.raises(ValueError, match="symlinked payload"):
            models.receive(
                {
                    "artifacts": ["sim-batch-0123456789abcdef"],
                    "shared": ["goodkey"],
                    "local": [],
                }
            )
        assert not (rec_store / "selection.json").exists()
        assert not (rec_store / "goodkey").exists()
        assert not (rec_store / "unrequested_sib").exists()

        # Even with a stubbed download writing directly into STORE, receive()
        # rejects payload symlinks before writing selection.json.
        stub_store = tmp_path / f"stub-sym-{payload_kind}"
        monkeypatch.setattr(models, "STORE", stub_store)

        def make_stub_download(target_file: str) -> Any:
            def _dl(_artifact: str, *, allowed_keys: object = None) -> None:
                mdir = write_valid_model(stub_store, "goodkey")
                real_data = mdir / "real_payload"
                (mdir / target_file).rename(real_data)
                (mdir / target_file).symlink_to(real_data.name)

            return _dl

        monkeypatch.setattr(models, "download", make_stub_download(payload_kind))
        with pytest.raises(ValueError, match="symlinked payload"):
            models.receive(
                {
                    "artifacts": ["sim-goodkey"],
                    "shared": ["goodkey"],
                    "local": [],
                }
            )
        assert not (stub_store / "selection.json").exists()
        monkeypatch.undo()
        monkeypatch.setattr(models, "ROOT", repo)
        monkeypatch.setattr(models, "TESTS", repo / "tests")
        monkeypatch.setattr(models, "scope", lambda: rec_scope)

        # 2. restore_cached_bundle() rejects payload symlinks (returning False), and
        #    build_or_restore_bundle() rebuilds only the affected slot.
        m_ok = {"key": "aaa1", "config": cfg}
        m_sym = {
            "key": "bbb2",
            "config": {**cfg, "FROST_COVERAGE": "1"},
        }
        slot_plan = models.plan_cache_slots(
            "sim-batch-abcdef0123456789", [m_ok, m_sym], tools_id, env={}, root=repo
        )
        seed = tmp_path / f"seed-sym-{payload_kind}"
        write_valid_model(seed, "aaa1")
        write_valid_model(seed, "bbb2")
        expected = json.loads((seed / "aaa1/manifest.json").read_text())["command"]
        monkeypatch.setattr(models, "expected_command", lambda config: expected)
        cdir = tmp_path / f"cache-sym-{payload_kind}"
        models.save_cached_bundle(
            [m_ok], seed, cdir / slot_plan["keys"][0], tools_id, slot_plan["keys"][0]
        )
        models.save_cached_bundle(
            [m_sym], seed, cdir / slot_plan["keys"][1], tools_id, slot_plan["keys"][1]
        )
        sym_mdir = cdir / slot_plan["keys"][1] / "bbb2"
        real_copy = sym_mdir / "real_payload"
        (sym_mdir / payload_kind).rename(real_copy)
        (sym_mdir / payload_kind).symlink_to(real_copy.name)

        single_out = tmp_path / f"single-out-{payload_kind}"
        assert (
            models.restore_cached_bundle(
                [m_sym],
                cdir / slot_plan["keys"][1],
                single_out,
                tools_id,
                slot_plan["keys"][1],
            )
            is False
        )
        assert not single_out.exists()

        rebuilt: list[str] = []

        def fake_rebuild(batch: list[dict[str, Any]], out: Path) -> None:
            for item in batch:
                rebuilt.append(str(item["key"]))
                write_valid_model(out, str(item["key"]))

        monkeypatch.setattr(models, "build_bundle", fake_rebuild)
        export_out = tmp_path / f"export-sym-{payload_kind}"
        outcome = models.build_or_restore_bundle(
            [m_ok, m_sym],
            cdir,
            export_out,
            tools_id,
            slot_plan["mode"],
            slot_plan["keys"],
            [True, True, False, False, False],
        )
        assert rebuilt == ["bbb2"]
        assert outcome["restored_count"] == 1
        assert outcome["built_count"] == 1
        assert outcome["save_0"] is False
        assert outcome["save_1"] is False
        assert not (export_out / "bbb2" / payload_kind).is_symlink()
        monkeypatch.undo()
        monkeypatch.setattr(models, "ROOT", repo)
        monkeypatch.setattr(models, "TESTS", repo / "tests")
        monkeypatch.setattr(models, "scope", lambda: rec_scope)

    # Symlinked cache-meta.json and nested payload symlinks also fail closed.
    nested_cache = tmp_path / "nested-sym-cache"
    m_single = {"key": "ccc3", "config": cfg}
    nested_key = models.model_cache_key(m_single, tools_id, env={}, root=repo)
    nested_seed = tmp_path / "nested-sym-seed"
    write_valid_model(nested_seed, "ccc3")
    models.save_cached_bundle(
        [m_single], nested_seed, nested_cache, tools_id, nested_key
    )
    nested_sub = nested_cache / "ccc3" / "sub"
    nested_sub.mkdir()
    (nested_sub / "link").symlink_to(outside_target)
    assert (
        models.restore_cached_bundle(
            [m_single], nested_cache, tmp_path / "nested-out", tools_id, nested_key
        )
        is False
    )
    meta_cache = tmp_path / "meta-sym-cache"
    models.save_cached_bundle([m_single], nested_seed, meta_cache, tools_id, nested_key)
    real_meta = meta_cache / "real-meta.json"
    (meta_cache / models.CACHE_META_FILE).rename(real_meta)
    (meta_cache / models.CACHE_META_FILE).symlink_to(real_meta.name)
    assert (
        models.restore_cached_bundle(
            [m_single], meta_cache, tmp_path / "meta-out", tools_id, nested_key
        )
        is False
    )

    # Unrequested sibling models with symlinks do not block a valid requested model.
    ok_store = tmp_path / "ok-filter-store"
    monkeypatch.setattr(models, "STORE", ok_store)
    monkeypatch.setenv("GITHUB_RUN_ID", "902")

    def fake_filtered_download(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess:
        dest = Path(cmd[cmd.index("--dir") + 1])
        write_valid_model(dest, "wantedkey")
        sib = dest / "ignored_sib"
        sib.mkdir()
        (sib / "Vtop").symlink_to(outside_target)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(models.subprocess, "run", fake_filtered_download)
    models.receive(
        {
            "artifacts": ["sim-batch-0123456789abcdef"],
            "shared": ["wantedkey"],
            "local": [],
        }
    )
    assert sorted(p.name for p in ok_store.iterdir()) == ["selection.json", "wantedkey"]

    # Valid JSON non-object ([]) in cache-meta.json cleanly triggers rebuild (returns False).
    bad_meta_cache = tmp_path / "array-meta-cache"
    bad_meta_cache.mkdir()
    (bad_meta_cache / models.CACHE_META_FILE).write_text("[]\n", encoding="utf-8")
    out_dir = tmp_path / "array-meta-out"
    assert (
        models.restore_cached_bundle(
            [{"key": "aaa1", "config": cfg}],
            bad_meta_cache,
            out_dir,
            tools_id,
            "cache-key",
        )
        is False
    )
    assert not out_dir.exists()


def test_default_flag_canonicalization_edge_cases() -> None:
    """Whitespace Make filter semantics and grouped +define+ conflicts stay sound."""
    # ENABLE_CACHED_TIER="0 " (trailing space) matches Make's $(filter 0,...), so
    # Make defaults MISALIGNED_HW to 0 and -GMISALIGNED_HW=1 must be preserved.
    with_trailing_space = models.settings(
        "frost",
        {
            "ENABLE_CACHED_TIER": "0 ",
            "FROST_VERILATOR_EXTRA_ARGS": "-GMISALIGNED_HW=1",
        },
    )
    assert "-GMISALIGNED_HW=1" in with_trailing_space["FROST_VERILATOR_EXTRA_ARGS"]

    # Grouped +define+X+FROST_SIM_ASSERTIONS=0 conflicts with a later
    # +define+FROST_SIM_ASSERTIONS in both settings() and compile_command().
    grouped_conflict = "+define+X+FROST_SIM_ASSERTIONS=0 +define+FROST_SIM_ASSERTIONS"
    canonical_grouped = models.settings(
        "frost", {"FROST_VERILATOR_EXTRA_ARGS": grouped_conflict}
    )
    assert (
        canonical_grouped["FROST_VERILATOR_EXTRA_ARGS"]
        == f"{grouped_conflict} {RVY_DEFAULT}"
    )
    compiled_grouped = models.compile_command(
        [
            "verilator",
            "+define+FROST_SIM_ASSERTIONS",
            "+define+X+FROST_SIM_ASSERTIONS=0",
            "+define+FROST_SIM_ASSERTIONS",
        ],
        "",
    )
    assert compiled_grouped["verilator"].count("+define+FROST_SIM_ASSERTIONS") == 2

    # Separate -U FROST_SIM_ASSERTIONS also blocks assertion deduplication.
    compiled_undef = models.compile_command(
        [
            "verilator",
            "+define+FROST_SIM_ASSERTIONS",
            "-U",
            "FROST_SIM_ASSERTIONS",
            "+define+FROST_SIM_ASSERTIONS",
        ],
        "",
    )
    assert compiled_undef["verilator"].count("+define+FROST_SIM_ASSERTIONS") == 2

    # Repeated non-default -G overrides are not collapsed by compile_command().
    repeated_non_default = models.compile_command(
        ["verilator", "-GENABLE_CACHED_TIER=0", "-GENABLE_CACHED_TIER=0"], ""
    )
    assert repeated_non_default["verilator"].count("-GENABLE_CACHED_TIER=0") == 2


def test_local_lookup_rejects_foreign_and_malformed_descriptors() -> None:
    """A lookup cannot expand the consumer's selection or include other families."""
    config = models.settings("frost", {"FROST_SIM_CXX": "clang++"})
    key = models.group(config)
    model = dict(key=key, config=config)
    request = dict(local=[key], shared=[], lookup=[model])
    assert models.local_lookup(request) == [model]
    mutations: tuple[dict[str, Any], ...] = (
        dict(local=[]),
        dict(shared=[key]),
        dict(lookup=[model, model]),
        dict(lookup=[dict(model, native={})]),
        dict(lookup=[dict(model, config=dict(config, TOPLEVEL="cpu_tb"))]),
        dict(lookup=[dict(model, config=dict(config, FROST_FULL_VISIBILITY="1"))]),
    )
    for changed in mutations:
        with pytest.raises(ValueError):
            models.local_lookup({**request, **changed})
    for invalid in (
        "../escape",
        "/absolute",
        "slot-1",
        "x\npath=bad",
        models.CACHE_SCHEMA,
    ):
        with pytest.raises(ValueError):
            models.cache_path(invalid)


def test_workflow_variable_comparisons_use_explicit_defaults() -> None:
    """Missing vars coerce to zero when compared directly to a numeric string."""
    pattern = re.compile(r"\bvars\.\w+\s*[!=]=\s*'\d*'")
    for directory in ("workflows", "actions"):
        for path in (models.ROOT / ".github" / directory).rglob("*"):
            if path.suffix in {".yml", ".yaml"}:
                assert not pattern.search(path.read_text()), path


def test_real_program_cache_workflows() -> None:
    """Both workflows use the same image identity and release for model lookups."""
    for filename, jobs in (
        ("ci.yml", {"test-verilator", "test-verilator-tier1"}),
        ("multi-config-sweep.yml", {"test-verilator-tier3"}),
    ):
        workflow = load_workflow(WORKFLOW.with_name(filename))
        assert (
            workflow["env"]["VERILATOR_VERSION"]
            == load_workflow(WORKFLOW)["env"]["VERILATOR_VERSION"]
        )
        users = set()
        for job, definition in workflow["jobs"].items():
            steps = definition.get("steps", [])
            local = [s for s in steps if "local_tools_id" in s.get("with", {})]
            if not local:
                continue
            users.add(job)
            restore, save = local
            assert (
                restore["with"]
                == save["with"]
                == {"local_tools_id": "${{ needs.build-docker.outputs.tools_id }}"}
            )
            assert "startsWith(matrix.shard.name, 'Real Programs')" in restore["if"]
            assert "(vars.FROST_LOCAL_SIM_MODEL_CACHE || '1') != '0'" in restore["if"]
            assert save["if"].startswith(restore["if"])
            assert "github.ref == 'refs/heads/main'" in save["if"]
            assert "github.event_name != 'pull_request'" in save["if"]
            fetch = next(
                s for s in steps if s.get("uses") == "./.github/actions/sim-models"
            )
            run = next(s for s in steps if "ci_parallel.py cocotb" in s.get("run", ""))
            assert restore["continue-on-error"] is save["continue-on-error"] is True
            assert not run.get("continue-on-error") and not definition.get(
                "continue-on-error"
            )
            assert run.get("if") == (
                "steps.reuse.outputs.run != 'false'"
                if job == "test-verilator"
                else None
            )
            assert (
                steps.index(fetch)
                < steps.index(restore)
                < steps.index(run)
                < steps.index(save)
            )
        assert users == jobs


@pytest.mark.parametrize(
    "damage", ["none", "source", "command", "profile", "abi", "missing", "service"]
)
def test_cross_slot_local_model_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    """A real worker lock publishes once. Only an exact validated hit becomes ready."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")
    monkeypatch.setattr(models, "STORE", repo / "push")
    tools = "image-" + "e" * 64
    monkeypatch.setenv("LOCAL_TOOLS_ID", tools)
    monkeypatch.setenv("VERILATOR_VERSION", "5.054")
    monkeypatch.setenv("FROST_VERILATOR_THREADS", "4")
    monkeypatch.delenv("FROST_LOCAL_SIM_MODEL_CACHE", raising=False)
    monkeypatch.setattr(models, "scope", lambda: ["push", "sha1"])
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "Verilator 5.054")
    configs = [
        models.settings(
            "frost", dict(FROST_SIM_CXX="clang++", FROST_VERILATOR_EXTRA_ARGS=arg)
        )
        for arg in ("-GTEST=1", "-GTEST=2")
    ]
    lookup: list[dict[str, Any]] = [
        dict(key=models.group(c), config=c) for c in configs
    ]
    lookup.sort(key=lambda m: m["key"])
    unused, target = lookup
    key = str(target["key"])
    build = tmp_path / "build"
    _write_cached_model(
        build,
        output="/workspace/.ci-cocotb-w0-123_456/sim_build",
        parameters=[
            *_TEST_FROST_PARAMETERS,
            *target["config"]["FROST_VERILATOR_EXTRA_ARGS"].split(),
        ],
    )
    command = json.loads((build / "manifest.json").read_text())["command"]
    monkeypatch.setattr(models, "expected_command", lambda config: command)
    models.receive(dict(local=[unused["key"], key], shared=[], lookup=lookup))
    models.action_slots("restore")
    cold = tmp_path / "cold"
    cold.mkdir()
    assert models.seed_local_models(cold) == {unused["key"], key}
    (build / "command.json").write_text(json.dumps(command))
    runner = CocotbRunner("test_real_program", "frost")
    env = {
        **dict(target["config"]),
        "FROST_COCOTB_LOCAL_CACHE": str(cold),
        "FROST_COCOTB_LOCAL_SHARED_KEYS": key,
        "FROST_COCOTB_LOCK_DIR": str(tmp_path),
    }
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda path: False)
    builds = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: builds.append(kw["env"]))
    if damage == "none":
        # A failed export must not discard the worker's successful build.
        with monkeypatch.context() as patch:

            def fail_export(*args: Any) -> None:
                raise OSError("export unavailable")

            patch.setattr(models, "export_model", fail_export)
            assert runner._prepare_local_shared_model(env.copy(), build)
        assert not (cold / key).exists() and not list(models.STORE.glob("*.save"))
        builds.clear()
        # Stop between copying the executable and publishing its cache metadata.
        with monkeypatch.context() as patch:

            def interrupt(*args: Any) -> None:
                raise KeyboardInterrupt

            patch.setattr(models, "save_cached_bundle", interrupt)
            with pytest.raises(KeyboardInterrupt):
                runner._prepare_local_shared_model(env.copy(), build)
        assert not (cold / key).exists() and not list(models.STORE.glob("*.save"))
        builds.clear()
    with ThreadPoolExecutor(2) as pool:
        calls = [
            pool.submit(runner._prepare_local_shared_model, env.copy(), build)
            for _ in range(2)
        ]
        assert sorted(c.result() for c in calls) == [False, True]
    assert len(builds) == 1 and builds[0]["FROST_SIM_EXPORT"] == "1"
    assert (tmp_path / "heavy-build.lock").exists()
    assert not (cold / str(unused["key"])).exists()
    cache_key = models.model_cache_key(
        target,
        tools,
        env={
            **{
                k: os.environ[k]
                for k in models.CACHE_COMPILER_ENV_VARS
                if k in os.environ
            },
            "VERILATOR_VERSION": "5.054",
        },
    )
    assert [p.stem for p in models.STORE.glob("*.save")] == [cache_key]
    slot = repo / "sim-model-cache" / cache_key
    assert not (slot / key / "ready").exists()
    models.action_slots("save")
    monkeypatch.setattr(models, "STORE", repo / "sweep")
    monkeypatch.setattr(models, "scope", lambda: ["sweep", "sha2"])
    models.receive(dict(local=[key], shared=[], lookup=[target]))
    models.action_slots("restore")
    assert json.loads((models.STORE / "local-cache.json").read_text())["keys"] == [
        cache_key
    ]
    monkeypatch.setenv("START", "0")
    monkeypatch.setenv("HIT_0", "" if damage == "service" else "true")
    models.action_summary("restore")
    meta = slot / models.CACHE_META_FILE
    if damage == "source":
        (repo / "hw/rtl/defs.svh").write_text("changed")
    elif damage == "command":
        # The payload is self-consistent but the image recipe differs.
        monkeypatch.setattr(models, "expected_command", lambda config: {})
    elif damage in {"profile", "abi"}:
        data = json.loads(meta.read_text())
        if damage == "abi":
            data["abi"] = "other"
        else:
            data["models"][0]["config"]["FROST_VERILATOR_EXTRA_ARGS"] = (
                "+define+FROST_RVY"
            )
        meta.write_text(json.dumps(data))
    elif damage == "missing":
        shutil.rmtree(slot)
    warm = tmp_path / "warm"
    warm.mkdir()
    with monkeypatch.context() as patch:
        patch.setenv("FROST_LOCAL_SIM_MODEL_CACHE", "0")
        assert not models.seed_local_models(warm)
        assert not list(warm.iterdir())
    eligible = models.seed_local_models(warm)
    if damage == "none":
        assert (warm / key / "ready").is_file()
        assert json.loads((warm / key / "manifest.json").read_text())["scope"] == [
            "sweep",
            "sha2",
        ]
        assert json.loads((slot / key / "manifest.json").read_text())["scope"] == [
            "push",
            "sha1",
        ]
    else:
        assert not (warm / key / "ready").exists()
    env.update(
        FROST_COCOTB_LOCAL_CACHE=str(warm),
        FROST_COCOTB_LOCAL_SHARED_KEYS=",".join(eligible),
    )
    built = runner._prepare_local_shared_model(env, build)
    assert ("FROST_SIM_IMPORT" in env) == (damage == "none")
    assert built == (damage not in {"none", "source"})


@pytest.mark.parametrize(
    "plan,hits",
    [
        ("{", "[]"),
        ("null", "[]"),
        ("{}", "[]"),
        ('{"keys":{},"tools_id":"image","version":"5.054"}', "[]"),
        ('{"keys":[],"tools_id":"image","version":"5.054"}', "{"),
        ('{"keys":[],"tools_id":"image","version":"5.054"}', '["true"]'),
    ],
)
def test_bad_local_cache_metadata_is_one_cold_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plan: str,
    hits: str,
) -> None:
    """Broken cache metadata leaves an empty selection usable."""
    monkeypatch.delenv("FROST_LOCAL_SIM_MODEL_CACHE", raising=False)
    monkeypatch.setattr(models, "STORE", tmp_path)
    (tmp_path / "selection.json").write_text('{"shared":[],"local":[]}')
    (tmp_path / "local-cache.json").write_text(plan)
    (tmp_path / "local-hits.json").write_text(hits)
    directory = tmp_path / "workers"
    directory.mkdir()
    assert models.seed_local_models(directory) == set()
    assert not list(directory.iterdir())
    event = json.loads(capsys.readouterr().out)
    assert event["event"] == "local_model_restore"
    assert event["attempts"] == event["rejects"] == 1
    assert event["hits"] == event["bytes"] == 0
    assert event["error"]


def test_partial_local_seed_is_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A staging error cannot expose earlier slots or count a hit."""
    monkeypatch.delenv("FROST_LOCAL_SIM_MODEL_CACHE", raising=False)
    monkeypatch.setattr(models, "STORE", tmp_path)
    (tmp_path / "local-cache.json").write_text("{}")

    def fail(
        stage: Path, plan: Path, events: list[dict[str, Any]], workers: Path
    ) -> set[str]:
        (stage / "first").mkdir()
        (stage / "first" / "ready").touch()
        (stage / "second.miss").touch()
        events.append(dict(hits=1))
        raise OSError("staging failed")

    monkeypatch.setattr(models, "_stage_local_models", fail)
    directory = tmp_path / "workers"
    directory.mkdir()
    assert models.seed_local_models(directory) == set()
    assert not list(directory.iterdir())
    event = json.loads(capsys.readouterr().out)
    assert event["hits"] == 0 and event["rejects"] == 1
    assert "staging failed" in event["error"]


@pytest.mark.parametrize("name", ["local-cache.json", "local-hits.json"])
@pytest.mark.parametrize("damage", ["directory", "symlink", "dangling", "fifo"])
def test_nonregular_local_metadata_rejects_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    damage: str,
) -> None:
    """Reject non-regular cache metadata even when a link points to valid JSON."""
    monkeypatch.delenv("FROST_LOCAL_SIM_MODEL_CACHE", raising=False)
    monkeypatch.setattr(models, "ROOT", _make_mini_repo(tmp_path))
    monkeypatch.setattr(models, "STORE", tmp_path / "store")
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "Verilator 5.054")
    monkeypatch.setenv("LOCAL_TOOLS_ID", "image")
    monkeypatch.setenv("VERILATOR_VERSION", "5.054")
    monkeypatch.setenv("START", "0")
    config = config_for(TEST_REGISTRY["hello_world"], {})
    key = models.group(config)
    models.receive(dict(shared=[], local=[key], lookup=[dict(key=key, config=config)]))
    models.action_slots("restore")
    (models.STORE / "local-hits.json").write_text("[]")
    path = models.STORE / name
    target = tmp_path / "target"
    path.rename(target)
    if damage == "directory":
        path.mkdir()
    elif damage == "fifo":
        os.mkfifo(path)
    else:
        if damage == "dangling":
            target.unlink()
        path.symlink_to(target)
    with pytest.raises((IsADirectoryError, ValueError), match=name):
        models.action_summary("restore")
    capsys.readouterr()
    with pytest.raises((IsADirectoryError, ValueError), match=name):
        models.action_slots("save")
    assert capsys.readouterr().out == ""
    directory = tmp_path / "workers"
    directory.mkdir()
    assert models.seed_local_models(directory) == set()
    assert not list(directory.iterdir())
    event = json.loads(capsys.readouterr().out)
    assert event["rejects"] == 1 and event["hits"] == 0
    assert name in event["error"]


@pytest.mark.parametrize("damage", ["directory", "symlink", "dangling", "fifo"])
def test_private_miss_marker_rejects_entire_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """A damaged request for the last model rejects the seed before any import."""
    monkeypatch.setattr(models, "STORE", tmp_path)
    lookup = [{"key": "first"}, {"key": "last"}]
    monkeypatch.setattr(models, "selection", lambda path: {})
    monkeypatch.setattr(models, "local_lookup", lambda request: lookup)
    monkeypatch.setattr(
        models,
        "_read_local_plan",
        lambda *args: ("image", "5.054", ["slot-a", "slot-b"], [True, False]),
    )
    stage = tmp_path / "stage"
    stage.mkdir()
    marker = stage / "last.miss"
    if damage == "directory":
        marker.mkdir()
    elif damage == "fifo":
        os.mkfifo(marker)
    else:
        target = tmp_path / "request"
        if damage == "symlink":
            target.touch()
        marker.symlink_to(target)
    events: list[dict[str, Any]] = []
    with pytest.raises((IsADirectoryError, ValueError), match=r"last\.miss"):
        models._stage_local_models(stage, tmp_path / "plan", events, tmp_path)
    assert not events
    assert list(stage.iterdir()) == [marker]


@pytest.mark.parametrize("status", [0, 1])
def test_save_action_only_publishes_complete_output(
    tmp_path: Path, status: int
) -> None:
    """Run the composite shell step with a producer that can fail after writing."""
    action = yaml.safe_load(
        (models.ROOT / ".github/actions/sim-model-cache-save/action.yml").read_text()
    )
    step = next(s for s in action["runs"]["steps"] if s.get("id") == "slots")
    producer = tmp_path / "tests/ci_sim_models.py"
    producer.parent.mkdir()
    producer.write_text(
        f'print("key_0=valid")\nprint("save_0=true")\nraise SystemExit({status})\n'
    )
    output = tmp_path / "outputs"
    output.write_text("prior=value\n")
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
        timeout=10,
    )
    assert result.returncode == status
    assert output.read_text() == "prior=value\n" + (
        "" if status else "key_0=valid\nsave_0=true\n"
    )


def test_cache_event_tolerates_output_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed output stream cannot turn a cache event into a job error."""

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise OSError("cache reporting sink unavailable")

    monkeypatch.setattr(models, "print", unavailable, raising=False)
    models.cache_event("local_model_restore", rejects=1)
    assert not models.restore_cached_bundle(
        [], tmp_path / "missing", tmp_path / "output", "image", "cache"
    )


def test_failed_publish_and_reporting_preserve_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record the launch and use the built model if export and reporting fail."""
    import test_run_cocotb

    monkeypatch.setenv("FROST_COCOTB_WORK_DIR", str(tmp_path))
    runner = CocotbRunner("test_real_program", "frost")
    env = {
        "FROST_COCOTB_LOCAL_CACHE": str(tmp_path / "cache"),
        "FROST_COCOTB_LOCAL_SHARE_ALL": "1",
        "FROST_COVERAGE": "1",
        "FROST_COVERAGE_FILE": str(tmp_path / "program.dat"),
    }
    monkeypatch.setattr(runner, "setup_environment", lambda: env)
    monkeypatch.setattr(runner, "_verilator_needs_rebuild", lambda path: False)
    monkeypatch.setattr(runner, "_cocotb_libs_dir", lambda: "libs")
    binary = tmp_path / "sim_build" / "Vtop"
    steps = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[-1] == str(binary):
            steps.append("build")
            binary.parent.mkdir()
            binary.write_bytes(b"built model")
        else:
            assert argv[:2] == ["bash", "-c"]
            assert "COCOTB_TEST_MODULES=" in argv[2]
            assert (tmp_path / "runs.txt").read_text() == "program.dat\n"
            assert binary.read_bytes() == b"built model"
            steps.append("launch")
            Path("results.xml").write_text(
                '<testsuite><testcase name="test_real_program"/></testsuite>'
            )
        return subprocess.CompletedProcess(argv, 0)

    def fail_publish(*args: Any) -> None:
        steps.append("publish")
        raise RuntimeError("export unavailable")

    def broken_sink(event: str, **fields: Any) -> None:
        steps.append(event)
        raise OSError("cache reporting sink unavailable")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(test_run_cocotb, "publish_local_model", fail_publish)
    monkeypatch.setattr(models, "cache_event", broken_sink)
    assert runner.run_simulation().returncode == 0
    assert steps == ["build", "publish", "local_model_save", "launch"]


def test_image_runtime_signatures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planner, producer, local runner and reuse keys agree on the image opt-in."""
    import ci_sim_reuse as reuse

    switch = models.RUNTIME_SWITCH
    repo = _make_mini_repo(tmp_path)
    helper = repo / "tests/verilator_runtime.py"
    helper.write_text("version = 1\n")
    base = {"FROST_SIM_CXX": "clang++", "FROST_COVERAGE": "1"}
    off = {**base, switch: "0"}
    on = {**base, switch: "1"}
    assert reuse.behaviour(base) == reuse.behaviour(off) != reuse.behaviour(on)
    for top in ("frost", "cdb_arbiter"):
        default = models.settings(top, base)
        assert default == models.settings(top, off)
        enabled = models.settings(top, on)
        assert enabled == {**default, switch: "1"}
        assert models.group(default) != models.group(enabled)
    key = models.group(enabled)
    model = {"key": key, "config": enabled}
    before = models.model_cache_key(model, "tools", env=on, root=repo)
    helper.write_text("version = 2\n")
    assert before != models.model_cache_key(model, "tools", env=on, root=repo)
    command = {"build": ["CXX=clang++", "LINK=clang++"]}
    with pytest.raises(ValueError, match="runtime selection"):
        models._validate_cached_model_compiler(key, model, command)
    command["build"].append(f"{switch}=1")
    models._validate_cached_model_compiler(key, model, command)
    monkeypatch.setenv(switch, "1")
    assert models.settings("cdb_arbiter", base) == enabled
    assert models.settings("cdb_arbiter", off) == default
    monkeypatch.setattr(models, "ROOT", repo)
    for name in models.CACHE_COMPILER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    config = models.settings("frost", on)
    local = {"key": models.group(config), "config": config}
    builder_env = {switch: "1", "VERILATOR_VERSION": "5.054"}
    assert models._local_keys([local], "tools", "5.054") == [
        models.model_cache_key(local, "tools", env=builder_env)
    ]
    with pytest.raises(ValueError, match="runtime selection"):
        models._validate_cached_model_compiler(key, {"config": default}, command)


def _payload_files(path: Path) -> dict[str, bytes]:
    return {
        file.relative_to(path).as_posix(): file.read_bytes()
        for file in path.rglob("*")
        if file.is_file()
    }


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "relative",
        "worker",
        "invalid_worker",
        "runtime",
        "rebatch",
        "missing",
        "escape",
        "checkout_alias",
        "symlink",
        "alias",
        "external",
        "unexpected",
        "source_changed",
        "record",
        "invalid_blob",
        "edited_manifest",
        "compiler",
        "edited_command",
        "embedded_path",
        "unexpected_parameter",
        "wrong_top",
        "malformed",
        "extra_payload",
        "payload_link",
        "cache_key",
        "schema",
        "wrong_tools",
        "wrong_model",
        "bad_flags",
        "absent_slot",
        "duplicate_json",
    ],
)
def test_host_and_image_validate_the_same_slots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Exercise both paths, including one rejected slot after a valid sibling."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "TESTS", repo / "tests")
    monkeypatch.setattr(models, "checkout_commit", lambda: "e" * 40)
    tools = "image-" + "a" * 64
    image = "sha256:" + "b" * 64
    current = ["123:" + image, "e" * 40]
    monkeypatch.setenv("FROST_SIM_SCOPE", current[0])
    for name in models.CACHE_COMPILER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CXXFLAGS", "-O3")
    if case == "runtime":
        monkeypatch.setenv(models.RUNTIME_SWITCH, "1")
        (repo / "tests/verilator_runtime.py").write_text("version = 1\n")
    configs = [
        models.settings(top, {"FROST_SIM_CXX": "clang++"}) for top in ("frost", "unit")
    ]
    batch: list[dict[str, Any]] = sorted(
        [{"key": models.group(c), "config": c} for c in configs],
        key=lambda m: str(m["key"]),
    )
    env = {
        "MODELS": json.dumps(batch[::-1]),
        "CACHE_MODE": "models",
        "FROST_SKIP_IMAGE_ON_ALLHIT": "1",
        "TOOLS_ID": tools,
        "IMAGE_ID": image,
        "IMAGE_COMPILER_ENV": json.dumps({"CXXFLAGS": "-O3"}),
        "GITHUB_RUN_ID": "123",
        "CACHE_HITS": json.dumps({"hit_0": "true", "hit_1": "true"}),
        "VERILATOR_VERSION": "5.054",
    }
    keys = models.plan_cache_slots("sim-current", batch, tools, env=env)["keys"]
    env["CACHE_KEYS"] = json.dumps(keys)
    cache = tmp_path / "cache"
    seed = tmp_path / "seed"
    for i, model in enumerate(batch):
        key = str(model["key"])
        top = str(model["config"]["TOPLEVEL"])
        directory = seed / key
        relative = i == 1 and case in {
            "missing",
            "symlink",
            "relative",
            "source_changed",
        }
        _write_cached_model(
            directory,
            top=top,
            parameters=[
                *(_TEST_FROST_PARAMETERS if top == "frost" else []),
                *RVY_DEFAULT.split(),
            ],
            source="../hw/rtl/defs.svh" if relative else _TEST_SOURCE,
            build=(
                ["CXX=clang++", "LINK=clang++", f"{models.RUNTIME_SWITCH}=1"]
                if case == "runtime"
                else None
            ),
        )
        # Use the key and payload produced when the second model was alone.
        prior = models.plan_cache_slots("sim-prior", [model], tools, env=env)
        if top == "frost":
            expected = json.loads((directory / "manifest.json").read_text())["command"]
            monkeypatch.setattr(models, "expected_command", lambda config: expected)
        slot = cache / keys[i]
        assert prior["key_0"] == keys[i]
        models.save_cached_bundle([model], seed, slot, tools, keys[i])

    payload = slot / key
    manifest = payload / "manifest.json"
    meta = slot / models.CACHE_META_FILE
    data = json.loads(manifest.read_text())
    metadata = json.loads(meta.read_text())
    record = payload / "Vtop__verFiles.dat"
    binary = payload / "Vtop"
    source = repo / ("hw/rtl/defs.svh" if relative else "hw/rtl/core.sv")
    if case == "rebatch":
        batch = batch[1:]
        keys = keys[1:]
        env.update(
            MODELS=json.dumps(batch),
            CACHE_KEYS=json.dumps(keys),
            CACHE_HITS='{"hit_0":"true"}',
        )
        assert slot == cache / keys[0]
    elif case == "source_changed":
        source.write_text("module changed; endmodule")
    elif case == "symlink":
        source.unlink()
        source.symlink_to(repo / "hw/rtl/core.sv")
    elif case == "missing":
        source.unlink()
    elif case in {"escape", "alias", "external", "checkout_alias", "unexpected"}:
        replacement = {
            "escape": "../../hw/rtl/core.sv",
            "alias": "/workspace/hw/../hw/rtl/core.sv",
            "external": "/tmp/unkeyed.sv",
            "checkout_alias": str(source),
            "unexpected": "/workspace/docs/unrelated.md",
        }[case]
        record.write_text(
            record.read_text().replace(f'"{_TEST_SOURCE}"', f'"{replacement}"')
        )
    elif case in ("worker", "invalid_worker"):
        worker = "w2-123_456" if case == "worker" else "w2-123_456/../tests"
        record.write_text(
            record.read_text().replace(
                "/workspace/tests/sim_build",
                f"/workspace/.ci-cocotb-{worker}/sim_build",
            )
        )
    elif case == "record":
        record.write_text("S malformed\n")
    elif case == "invalid_blob":
        binary.write_bytes(b"invalid executable")
    elif case == "compiler":
        data["command"]["compiler"] = {"CXXFLAGS": "-O2"}
    elif case in ("edited_manifest", "edited_command"):
        data["command"]["verilator"].insert(-1, "-GUNKNOWN=1")
    elif case in ("embedded_path", "unexpected_parameter"):
        flag = "-I/tmp/other" if case == "embedded_path" else "-GUNPLANNED=1"
        data["command"]["verilator"].insert(-1, flag)
        record.write_text(
            record.read_text().replace(_TEST_DRIVER, flag + " " + _TEST_DRIVER)
        )
    elif case == "wrong_top":
        data["command"]["verilator"][4] = "wrong"
        record.write_text(
            record.read_text().replace(f"--top-module {top}", "--top-module wrong")
        )
    elif case == "bad_flags":
        data["command"]["build"].append("CFLAGS=-Os")
    elif case == "extra_payload":
        (payload / "other").write_text("")
    elif case == "payload_link":
        binary.unlink()
        binary.symlink_to(seed / key / "Vtop")
    elif case in ("cache_key", "schema"):
        metadata[case] = "wrong"
    elif case == "wrong_tools":
        metadata["tools_id"] = "image-" + "c" * 64
    elif case == "wrong_model":
        metadata["models"] = batch[:1]
    if case != "rebatch":
        # Recompute the outer hashes to exercise the inner validation too.
        data["files"] = {p.name: models.checksum(p) for p in (binary, record)}
        manifest.write_text(json.dumps(data) + "\n")
        if case == "malformed":
            manifest.write_text("[]")
        if case == "duplicate_json":
            manifest.write_text('{"scope":null,' + manifest.read_text()[1:])
        if case != "edited_manifest":
            metadata["manifests"][key] = models.checksum(manifest)
        meta.write_text(json.dumps(metadata))
    if case == "absent_slot":
        shutil.rmtree(slot)

    before = _payload_files(cache)
    host, fallback = tmp_path / "host", tmp_path / "image"
    valid = case in ("valid", "relative", "worker", "runtime", "rebatch")
    with monkeypatch.context() as patch:
        patch.setenv("CXXFLAGS", "runner-only")
        patch.setattr(
            models.subprocess, "run", lambda *a, **kw: pytest.fail("host execution")
        )
        assert models.restore_allhit(cache, host, env) is valid
        assert not models.restore_allhit(
            cache, tmp_path / "off", dict(env, FROST_SKIP_IMAGE_ON_ALLHIT="0")
        )
    assert host.exists() is valid and before == _payload_files(cache)
    assert not (tmp_path / "off").exists()
    rebuilt = []

    def rebuild(missed: list[dict], output: Path) -> None:
        assert missed == [batch[-1]]
        rebuilt.append(key)
        shutil.copytree(seed / key, output / key)

    monkeypatch.setattr(models, "build_bundle", rebuild)
    outcome = models.build_or_restore_bundle(
        batch, cache, fallback, tools, "models", keys, [True] * len(keys)
    )
    assert rebuilt == ([] if valid else [key])
    assert outcome["built_count"] == int(not valid)
    assert not any(outcome[f"save_{i}"] for i in range(models.CACHE_SLOTS))
    if valid:
        assert _payload_files(host) == _payload_files(fallback)
        assert (
            json.loads((host / key / "manifest.json").read_text())["scope"] == current
        )


@pytest.mark.usefixtures("make_paths")
def test_push_cocotb_recipes_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Save each push recipe and compare host and in-image cache exports."""
    builders, _ = plan(
        True, ci_sim_plan.push_vectors(), event="push", image_root=Path("/workspace")
    )
    tools = "image-" + "a" * 64
    image = "sha256:" + "b" * 64
    monkeypatch.setattr(models, "checkout_commit", lambda: "c" * 40)
    monkeypatch.setenv("FROST_SIM_SCOPE", "23:" + image)
    expand = models.expected_command
    recipes: dict[str, dict] = {}

    def image_recipe(config: dict[str, str]) -> dict:
        # Local clones have a different mount point from the CI image.
        key = json.dumps(config, sort_keys=True)
        if key not in recipes:
            command = expand(config)
            command["verilator"] = [
                arg.replace(str(models.ROOT), "/workspace")
                for arg in command["verilator"]
            ]
            recipes[key] = command
        return recipes[key]

    monkeypatch.setattr(models, "expected_command", image_recipe)
    cache = tmp_path / "cache"
    seed = tmp_path / "seed"
    build = tmp_path / "sim_build"
    build.mkdir()
    (build / "Vtop").write_bytes(_TEST_ELF)
    seen = set()
    for builder in builders:
        batch = sorted(
            (m for m in builder["models"] if "config" in m), key=lambda m: m["key"]
        )
        if not batch:
            continue
        env = {
            "MODELS": json.dumps(batch),
            "CACHE_MODE": "models",
            "CACHE_HITS": json.dumps({f"hit_{i}": "true" for i in range(len(batch))}),
            "FROST_SKIP_IMAGE_ON_ALLHIT": "1",
            "TOOLS_ID": tools,
            "IMAGE_ID": image,
            "IMAGE_COMPILER_ENV": json.dumps(models._compiler_env()),
            "GITHUB_RUN_ID": "23",
        }
        keys = models.plan_cache_slots(builder["artifact"], batch, tools, env=env)
        assert keys["mode"] == "models"
        env["CACHE_KEYS"] = json.dumps(keys["keys"])
        host = tmp_path / builder["artifact"]
        for model, slot in zip(batch, keys["keys"], strict=True):
            config = model["config"]
            seen.add(config["TOPLEVEL"])
            command = image_recipe(config)
            args = command["verilator"]
            source = next(arg for arg in args if arg.startswith("/workspace/"))
            # Use the actual make arguments with a small executable and source record.
            (build / "command.json").write_text(json.dumps(command))
            (build / "Vtop__verFiles.dat").write_text(
                f'C "-cc --exe -Mdir /workspace/tests/sim_build -j 4 {" ".join(args[3:])}"\n'
                f'S 1 2 3 4 5 6 "hash" "{source}"\n'
            )
            models.export_model(build, seed / model["key"])
            models.save_cached_bundle([model], seed, cache / slot, tools, slot)
            restored = tmp_path / "image" / slot
            assert models.restore_cached_bundle(
                [model], cache / slot, restored, tools, slot
            ), model
        assert models.restore_allhit(cache, host, env), batch
        for model, slot in zip(batch, keys["keys"], strict=True):
            key = model["key"]
            assert _payload_files(host / key) == _payload_files(
                tmp_path / "image" / slot / key
            )
    assert "fp_engine_equiv_harness" in seen


@pytest.mark.parametrize(
    "top", ["fp_engine_equiv_harness", "fp_fma_pipe_equiv_harness"]
)
def test_softfloat_flags_are_specific_to_the_image_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top: str
) -> None:
    """A different path, option, harness or additional library requires a rebuild."""
    monkeypatch.setattr(models, "ROOT", _make_mini_repo(tmp_path))
    record = tmp_path / "Vtop__verFiles.dat"
    record.write_text(f'S 1 2 3 4 5 6 "hash" "{_TEST_SOURCE}"\n')
    flags = [
        "-CFLAGS",
        "-I/usr/local/include",
        "-LDFLAGS",
        "-L/usr/local/lib -Wl,-rpath,/usr/local/lib -lsoftfloat",
    ]
    model = {"config": {"TOPLEVEL": top}}

    def digest(options: list[str], descriptor: dict) -> str:
        command = {"build": [], "verilator": ["verilator", *options]}
        return models.source_digest(record, command, model=descriptor)

    assert digest(flags, model)
    with pytest.raises(ValueError):
        digest(flags, {"config": {"TOPLEVEL": "frost"}})
    for wrong in (
        ["-LDFLAGS", *flags[1:]],
        [flags[0], flags[1] + "/other", *flags[2:]],
        [*flags[:2], "-CFLAGS", flags[3]],
        [*flags[:3], flags[3] + " -lother"],
        flags[:2],
        flags[2:],
        flags * 2,
    ):
        with pytest.raises(ValueError):
            digest(wrong, model)


@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "unavailable",
        "bundle",
        "native",
        "rvv",
        "unknown",
        "empty",
        "missing_image",
        "tools_as_image",
        "wrong_key",
        "unnormalized",
        "compiler_env",
    ],
)
def test_allhit_requires_exact_normalized_cocotb_slots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Unsupported plans never enter cache staging or native validation on the host."""
    config = models.settings("frost", {"FROST_SIM_CXX": "clang++"})
    model: dict[str, Any] = {"config": config, "key": models.group(config)}
    batch = [model]
    if case == "native":
        model["native"] = {}
    elif case == "rvv":
        model["vlen"] = 256
    elif case == "unknown":
        model["kind"] = "custom"
    elif case == "empty":
        batch = []
    elif case == "unnormalized":
        config["WAVES"] = "0"
        model["key"] = models.group(config)
    hits = {"partial": '{"hit_0":"false"}', "unavailable": "{}"}.get(
        case, '{"hit_0":"true"}'
    )
    tools = "image-" + "e" * 64
    env = {
        "MODELS": json.dumps(batch),
        "CACHE_HITS": hits,
        "CACHE_MODE": "bundle" if case == "bundle" else "models",
        "IMAGE_ID": {"missing_image": "", "tools_as_image": tools}.get(
            case, "sha256:" + "a" * 64
        ),
        "TOOLS_ID": tools,
        "FROST_SKIP_IMAGE_ON_ALLHIT": "1",
        "GITHUB_RUN_ID": "5",
        "IMAGE_COMPILER_ENV": "null" if case == "compiler_env" else "{}",
        "CACHE_KEYS": '["wrong"]' if case == "wrong_key" else '["expected"]',
    }
    monkeypatch.setattr(models, "model_cache_key", lambda *a, **kw: "expected")
    monkeypatch.setattr(
        models, "_stage_cache", lambda *a, **kw: pytest.fail("ineligible")
    )
    assert not models.restore_allhit(tmp_path, tmp_path / "export", env)


@pytest.mark.parametrize(
    "missing",
    [
        "-GMEM_SIZE_BYTES=131072",
        *_TEST_FROST_PARAMETERS[1:],
        "-GASYNC_CPU_CLOCK=1",
        "-GDrainWindowCheck=0",
        "-GVECTOR=1",
        *RVY_DEFAULT.split(),
    ],
)
def test_missing_model_argument_rebuilds_checksum_consistent_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Both restorers reject an omission even when the two commands agree."""
    repo = _make_mini_repo(tmp_path)
    monkeypatch.setattr(models, "ROOT", repo)
    monkeypatch.setattr(models, "checkout_commit", lambda: "c" * 40)
    monkeypatch.setenv("FROST_SIM_SCOPE", "123:sha256:" + "b" * 64)
    inputs = {"FROST_SIM_CXX": "clang++", "SIM_MEM_SIZE_BYTES": "131072"}
    top = "frost"
    parameters = ["-GMEM_SIZE_BYTES=131072", *_TEST_FROST_PARAMETERS[1:]]
    if missing == "-GDrainWindowCheck=0":
        top = "reorder_buffer"
        parameters = [missing]
    elif missing == "-GASYNC_CPU_CLOCK=1":
        inputs["FROST_CPU_PERIOD_PS"] = "5000"
        parameters.insert(0, missing)
    elif missing == "-GVECTOR=1":
        inputs["FROST_VERILATOR_EXTRA_ARGS"] = missing
        parameters.append(missing)

    config = models.settings(top, inputs)
    if top == "reorder_buffer":
        parameters = [*RVY_DEFAULT.split(), *parameters]
    else:
        parameters.extend(RVY_DEFAULT.split())
    key = models.group(config)
    batch = [{"key": key, "config": config}]
    tools = "image-" + "a" * 64
    cache_key = models.model_cache_key(batch[0], tools, env={})
    env = {
        "MODELS": json.dumps(batch),
        "CACHE_HITS": '{"hit_0":"true"}',
        "CACHE_MODE": "models",
        "CACHE_KEYS": json.dumps([cache_key]),
        "IMAGE_ID": "sha256:" + "b" * 64,
        "TOOLS_ID": tools,
        "FROST_SKIP_IMAGE_ON_ALLHIT": "1",
        "GITHUB_RUN_ID": "123",
        "IMAGE_COMPILER_ENV": json.dumps(models._compiler_env()),
    }
    cache = tmp_path / "cache"
    seed = tmp_path / "seed"
    for valid in (True, False):
        recorded = parameters.copy()
        if not valid:
            recorded.remove(missing)
        _write_cached_model(seed / key, top=top, parameters=recorded)
        models.save_cached_bundle(batch, seed, cache / cache_key, tools, cache_key)
        host = tmp_path / f"host-{valid}"
        assert models.restore_allhit(cache, host, env) is valid
        assert host.exists() is valid

    def rebuild(missed: list[dict], output: Path) -> None:
        assert missed == batch
        _write_cached_model(output / key, top=top, parameters=parameters)

    monkeypatch.setattr(models, "build_bundle", rebuild)
    image = tmp_path / "image"
    outcome = models.build_or_restore_bundle(
        batch, cache, image, tools, "models", [cache_key], [True]
    )
    assert outcome["built_count"] == 1 and not outcome["save_0"]
    assert missing in (image / key / "Vtop__verFiles.dat").read_text()


@pytest.mark.parametrize(
    "case", ["opt_out", "report_failure", "late_error", "unexpected"]
)
def test_allhit_cli_failure_leaves_no_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """An unavailable output or an unexpected probe error selects the image."""
    cache = tmp_path / "cache"
    output = tmp_path / "export"
    step = tmp_path / "step"
    monkeypatch.setattr(sys, "argv", ["cli", "restore-allhit", str(cache), str(output)])
    monkeypatch.setenv("GITHUB_OUTPUT", str(step))
    monkeypatch.setenv("FROST_SKIP_IMAGE_ON_ALLHIT", "0" if case == "opt_out" else "1")
    if case == "unexpected":
        monkeypatch.setenv("CACHE_MODE", "models")
        monkeypatch.setenv("MODELS", "[]")

        def fail(*args: object) -> None:
            raise RuntimeError("probe failed")

        monkeypatch.setattr(models, "_normalize_models", fail)
    if case in ("report_failure", "late_error"):

        def publish(cache: Path, dest: Path, env: object) -> bool:
            dest.mkdir()
            (dest / "model").write_bytes(b"verified")
            return True

        monkeypatch.setattr(models, "restore_allhit", publish)
    if case in ("opt_out", "report_failure"):
        step.mkdir()
    if case == "late_error":

        def write_then_fail(name: str, value: str) -> None:
            step.write_text(f"{name}={value}\n")
            raise OSError("close failed")

        monkeypatch.setattr(models.ci_reuse, "write_output", write_then_fail)
    models.main()
    assert not output.exists()
    if case in ("unexpected", "late_error"):
        assert step.read_text() == "ready=false\n"


@pytest.mark.parametrize("metadata", ["[]", "null", '{"settings":[]}'])
def test_rvv_wrong_metadata_shape_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: str
) -> None:
    """A checksum-consistent RVV slot with invalid nested JSON is a miss."""
    batch = [{"key": "rvv-256", "vlen": 256}]
    seed = tmp_path / "seed"
    directory = seed / "rvv-256"
    directory.mkdir(parents=True)
    (directory / "frost-native").write_bytes(b"unused")
    (directory / "frost-native.json").write_text(metadata)
    manifest = {
        "scope": ["old", "commit"],
        "vlen": 256,
        "threads": 4,
        "files": {p.name: models.checksum(p) for p in directory.iterdir()},
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))
    cache = tmp_path / "cache"
    cache_key = models.model_cache_key(batch[0], "tools")
    models.save_cached_bundle(batch, seed, cache / cache_key, "tools", cache_key)

    def rebuild(missed: list[dict], output: Path) -> None:
        assert missed == batch
        (output / "fresh").touch()

    monkeypatch.setattr(models, "build_bundle", rebuild)
    output = tmp_path / "image"
    result = models.build_or_restore_bundle(
        batch, cache, output, "tools", "models", [cache_key], [True]
    )
    assert result["built_count"] == 1 and not result["save_0"]
    assert list(output.iterdir()) == [output / "fresh"]


@pytest.mark.parametrize("mode", ["models", "bundle"])
@pytest.mark.parametrize("fault", ["file", "permission"])
def test_build_outputs_survive_optional_cache_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    fault: str,
) -> None:
    """A fresh build exports its artifact and step outputs even if staging fails."""
    cache = tmp_path / "sim-model-cache"
    output = tmp_path / "sim-model-export"
    step = tmp_path / "sim-model-step/outputs.env"
    batch = [{"key": "unit", "config": {"TOPLEVEL": "unit"}}]
    if fault == "file":
        cache.write_text("unavailable")
    else:

        def fail(*args: object) -> None:
            raise PermissionError("read-only cache")

        monkeypatch.setattr(models, "save_cached_bundle", fail)

    def build(missed: list[dict], dest: Path) -> None:
        assert missed == batch
        (dest / "unit").mkdir()
        (dest / "unit/Vtop").write_bytes(b"fresh")

    monkeypatch.setattr(models, "build_bundle", build)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cli",
            "build-or-restore",
            json.dumps(batch),
            str(cache),
            str(output),
            "tools",
            mode,
            json.dumps([models.model_cache_key(batch[0], "tools")]),
            "[false]",
            str(step),
        ],
    )
    models.main()
    assert (output / "unit/Vtop").read_bytes() == b"fresh"
    assert step.read_text().splitlines() == [
        "restored=false",
        *(f"save_{i}=false" for i in range(models.CACHE_SLOTS)),
    ]
    assert "Warning: cannot stage cache slot 0" in capsys.readouterr().out
    if fault == "file":
        assert cache.read_text() == "unavailable"
