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

"""Self-checks of the performance model in perf-modeling/.

The model's self-test, its trace-contract unit tests, rejection of aggregate
events as instructions, and deterministic result fixtures.
"""

import dataclasses
import importlib.util
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from test_coremark_sweep import report as coremark_report

REPO_ROOT = Path(__file__).resolve().parents[1]
PERF_MODELING = REPO_ROOT / "perf-modeling"
RESULTS = PERF_MODELING / "results"
SAMPLE_TRACES = sorted((PERF_MODELING / "traces").glob("*.jsonl"))
# Fields that measure the host, not the model.
WALL_CLOCK_FIELDS = {
    "wall_time_seconds",
    "simulated_cycles_per_second",
    "micro_ops_per_second",
}


def _load(relative: str, name: str) -> Any:
    """Load a perf-modeling module by path, with perf-modeling on sys.path."""
    module_path = PERF_MODELING / relative
    spec = importlib.util.spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    original_path = sys.path.copy()
    sys.path.insert(0, str(PERF_MODELING))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original_path
    return module


model: Any = _load("frost_perf_model.py", "frost_perf_model_test")
trace_contract: Any = _load(
    "calibration/trace_contract.py", "frost_trace_contract_test"
)
# The model's own unit tests, collected here by pytest.
TraceContractTest = _load(
    "tests/test_trace_contract.py", "frost_trace_contract_unit_test"
).TraceContractTest


def _without_wall_clock(value: Any) -> Any:
    """Return value with the wall-clock fields removed at every level."""
    if isinstance(value, dict):
        return {
            key: _without_wall_clock(item)
            for key, item in value.items()
            if key not in WALL_CLOCK_FIELDS
        }
    if isinstance(value, list):
        return [_without_wall_clock(item) for item in value]
    return value


def _stored(relative: str) -> Any:
    return json.loads((RESULTS / relative).read_text(encoding="utf-8"))


def _serialized(value: Any) -> Any:
    """Round-trip value through the model's own JSON encoding."""
    return json.loads(json.dumps(value, default=model.json_default))


def test_selftest_passes() -> None:
    """Every architectural check of the model's self-test passes."""
    result = model.selftest()
    failed = [check["name"] for check in result["checks"] if not check["passed"]]
    assert result["passed"] and not failed, f"failed self-checks: {failed}"


def test_selftest_command_exits_cleanly(tmp_path: Path) -> None:
    """The command-line self-test writes its record and exits with 0."""
    out = tmp_path / "selftest.json"
    subprocess.run(
        [sys.executable, str(PERF_MODELING / "frost_perf_model.py"), "selftest"]
        + ["--out", str(out)],
        check=True,
        timeout=120,
    )
    assert json.loads(out.read_text(encoding="utf-8"))["passed"]


@pytest.mark.parametrize("trace", SAMPLE_TRACES, ids=lambda path: path.stem)
def test_sample_traces_meet_the_contract_but_are_not_instructions(trace: Path) -> None:
    """Aggregate calibration traces validate without inventing instructions."""
    summary = trace_contract.summarize(trace_contract.read_trace(trace))
    assert summary["event_counts"]["meta"] == 1
    with pytest.raises(ValueError, match="calibration events"):
        model.load_trace_ops(trace)


def test_the_model_reproduces_its_stored_results(tmp_path: Path) -> None:
    """The results directory holds the self-test, the audit, and the CoreMark run.

    A change to the model that moves its results must rewrite them with the
    commands in perf-modeling/README.md.
    """
    assert _serialized(model.selftest()) == _stored("frost_perf_selftest.json")
    audit = tmp_path / "frost_perf_rtl_alignment.json"
    model.dump_json(audit, model.rtl_audit())
    assert audit.read_bytes() == (RESULTS / audit.name).read_bytes()
    run = model.run_workload(model.ModelConfig(), "coremark", 11)
    assert _without_wall_clock(_serialized(run)) == _without_wall_clock(
        _stored("coremark/model_coremark_output.json")
    )


def test_the_model_reproduces_its_stored_exploration_and_sweep(tmp_path: Path) -> None:
    """Check the raw fixtures and the reports' relative CoreMark figures."""
    exploration = model.explore_design_variants("coremark", seed=11)
    exploration_json = tmp_path / "coremark_exploration.json"
    model.dump_json(exploration_json, exploration)
    assert (
        exploration_json.read_bytes() == (RESULTS / exploration_json.name).read_bytes()
    )
    # The published exploration shows relative cycle savings. The JSON above
    # checks the underlying synthetic cycles, IPC and counters in full.
    exploration_report = model.generate_optimization_report(exploration)
    exploration_report = re.sub(
        r"The model ran `coremark` \(\d+ micro-ops\) with a baseline of \d+ cycles "
        r"at [\d.]+ IPC\. It uses",
        "This study uses the built-in `coremark` workload. The model uses",
        exploration_report,
    )
    exploration_report = exploration_report.replace(
        "the modeled savings carry over.\n",
        "the modeled savings carry over.\n"
        "The [exploration data](coremark_exploration.json) records the "
        "underlying model counters.\n",
    )
    exploration_report = re.sub(
        r"(?m)^\| ([^|\n]+) \|[^|\n]+\|[^|\n]+\| ([^|\n]+) \|(?:[^|\n]+\|){4}$",
        r"| \1 | \2 |",
        exploration_report,
    ).replace("|---|---:|---:|---:|---:|---:|---:|---:|", "|---|---:|")
    exploration_report = re.sub(
        r"(?m) \(\d+ modeled (?:events|cycles)\)(?=\.?$)",
        "",
        exploration_report,
    )
    assert (
        exploration_report.encode("utf-8")
        == (RESULTS / "coremark_optimization_report.md").read_bytes()
    )
    sweep = _serialized(model.sweep_configurations())
    stored_sweep = _stored("frost_perf_sweep.json")
    assert _without_wall_clock(sweep) == _without_wall_clock(stored_sweep)
    stored_report = (RESULTS / "FROST_perf_model_report.md").read_bytes()
    for result in (sweep, stored_sweep):
        report = re.sub(
            r"(?m)^\| coremark \| \d+ \| \d+ \| ([^|\n]+) \|$",
            r"| coremark (synthetic) | | | \1 |\n\n"
            "The synthetic CoreMark delta compares the recommended model configuration\n"
            "with the model baseline. The [sweep data](frost_perf_sweep.json) records the\n"
            "underlying model counters.",
            model.report_markdown(result),
        )
        assert report.encode("utf-8") == stored_report


def _coremark_manifest(
    trace: Path, *, tier: str = "bram"
) -> dict[str, str | dict[str, str]]:
    """Supply the UART evidence and trace identity used by a CoreMark comparison."""
    return {
        "benchmark": "coremark",
        "memory_configuration": {"tier": tier},
        "coremark_uart": coremark_report(),
        "trace_sha256": hashlib.sha256(trace.read_bytes()).hexdigest(),
    }


def _calibration_command(trace: Path, commit: str, out: Path, *extra: str) -> list[str]:
    """Build the comparator invocation shared by the CLI tests."""
    return [
        sys.executable,
        str(PERF_MODELING / "tools" / "run_calibration.py"),
        "--trace",
        str(trace),
        "--rtl-commit",
        commit,
        "--out",
        str(out),
        *extra,
    ]


def test_run_calibration_records_a_sample_trace(tmp_path: Path) -> None:
    """The calibration comparator validates a sample trace against a model run."""
    trace = PERF_MODELING / "traces" / "coremark_head5k.jsonl"
    commit = trace_contract.read_trace(trace)[0]["rtl_commit"]
    model_run = tmp_path / "model.json"
    model_run.write_text(
        json.dumps(
            model.run_workload(model.ModelConfig(), "coremark", 11),
            default=model.json_default,
        ),
        encoding="utf-8",
    )
    out = tmp_path / "calibration.json"
    command = _calibration_command(trace, commit, out, "--model-run", str(model_run))
    missing = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert missing.returncode == 1 and "requires a manifest" in missing.stderr
    assert not out.exists()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(_coremark_manifest(trace)))
    subprocess.run(command + ["--manifest", str(manifest)], check=True, timeout=120)
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["status"] == "comparison-recorded"
    assert record["observed"]["event_counts"]["dispatch"] > 0


def test_run_calibration_rejects_unidentified_archived_comparison(
    tmp_path: Path,
) -> None:
    """Require capture identity before comparing the archived CoreMark trace."""
    trace = tmp_path / "events.jsonl"
    trace.write_bytes((PERF_MODELING / "traces/coremark_head5k.jsonl").read_bytes())
    meta = trace_contract.read_trace(trace)[0]
    assert "benchmark" not in meta
    model_run = tmp_path / "model.json"
    run = _stored("coremark/model_coremark_output.json")
    run["workload"] = "tomasulo_perf"
    model_run.write_text(json.dumps(run))
    out = tmp_path / "calibration.json"
    command = _calibration_command(trace, meta["rtl_commit"], out)
    result = subprocess.run(
        command + ["--model-run", str(model_run)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert (
        result.returncode == 1 and "requires a trace benchmark label" in result.stderr
    )
    assert not result.stdout and not out.exists()

    subprocess.run(command, check=True, timeout=120)
    record = json.loads(out.read_text())
    assert record["status"] == "trace-valid"
    assert record["model"] is None


@pytest.mark.parametrize("identity", ["trace", "manifest"])
def test_run_calibration_compares_identified_generic_trace(
    tmp_path: Path, identity: str
) -> None:
    """Generic comparison accepts workload identity from either capture input."""
    trace = tmp_path / "events.jsonl"
    benchmark = "tomasulo_perf"
    _write_trace(
        trace,
        100,
        90,
        {"dispatch"},
        benchmark=benchmark if identity == "trace" else None,
    )
    model_run = tmp_path / "model.json"
    model_run.write_text(
        json.dumps({"workload": benchmark, "cycles": 95, "retired": 90})
    )
    out = tmp_path / "calibration.json"
    command = _calibration_command(trace, "abc", out, "--model-run", str(model_run))
    if identity == "manifest":
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"benchmark": benchmark}))
        command += ["--manifest", str(manifest)]

    subprocess.run(command, check=True, timeout=120)
    record = json.loads(out.read_text())
    assert record["status"] == "comparison-recorded"
    assert record["cycle_delta"] == 5
    assert record["retired_uop_delta"] == 0


def _write_trace(
    path: Path,
    cycles: int,
    retired: int,
    events: set[str],
    *,
    benchmark: str | None = None,
) -> None:
    """Write a trace of cycles cycles that retires one micro-op in each of the first retired.

    Its records are the events named in events: dispatch, one each cycle,
    and axi, one request and its response.
    """
    rows: list[dict[str, Any]] = [
        {
            "cycle": 0,
            "event": "meta",
            "source": "test",
            "rtl_commit": "abc",
            "clock_domain": "cpu",
            "memory_configuration": "axi_behavioral_memory",
        }
    ]
    if benchmark is not None:
        rows[0]["benchmark"] = benchmark
    if "axi" in events:
        rows.append(
            {
                "cycle": 0,
                "event": "axi_request",
                "source": "axi",
                "axi_id": 34,
                "address": "0x00005880",
                "is_write": False,
                "bytes": 64,
            }
        )
        rows.append(
            {
                "cycle": 0,
                "event": "axi_response",
                "source": "axi",
                "axi_id": 34,
                "ok": True,
            }
        )
    for cycle in range(cycles):
        if "dispatch" in events:
            rows.append(
                {"cycle": cycle, "event": "dispatch", "source": "rob", "uops": 1}
            )
        if cycle < retired:
            rows.append({"cycle": cycle, "event": "retire", "source": "rob", "uops": 1})
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _baseline(path: Path, ipc: float) -> None:
    """Write a stored baseline whose RTL and model both ran at ipc."""
    figures = {"cycles": 100, "retired_uops": round(100 * ipc), "ipc": ipc}
    baseline = {
        "benchmark": "coremark",
        "test": "coremark",
        "memory_tier": "bram",
        "model_workload": "coremark",
        "model_seed": 11,
        "required_events": ["dispatch", "retire", "axi_request", "axi_response"],
        "ipc_tolerance": 0.1,
        "rtl": {
            "commit": "old",
            **figures,
            "dispatched_uops": 100,
            "event_counts": {"dispatch": 100, "retire": 100},
        },
        "model": figures,
        "ipc_delta": 0.0,
    }
    path.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")


ALL_EVENTS = frozenset({"dispatch", "axi"})


def _check(
    tmp_path: Path,
    *extra: str,
    cycles: int = 100,
    events: frozenset[str] = ALL_EVENTS,
    tier: str = "bram",
) -> subprocess.CompletedProcess[str]:
    """Run run_calibration.py's check of a 100-uop trace against a model IPC of 1."""
    trace = tmp_path / "trace.jsonl"
    _write_trace(trace, cycles, 100, set(events))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(_coremark_manifest(trace, tier=tier)))
    model_run = tmp_path / "model.json"
    model_run.write_text(json.dumps({"cycles": 100, "retired": 100}), encoding="utf-8")
    return subprocess.run(
        _calibration_command(
            trace,
            "abc",
            tmp_path / "record.json",
            "--model-run",
            str(model_run),
            "--baseline",
            str(tmp_path / "baseline.json"),
            "--manifest",
            str(manifest),
            *extra,
        ),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_calibration_check_passes_within_the_tolerance(tmp_path: Path) -> None:
    """A trace whose IPC is within the tolerance of the model's passes."""
    _baseline(tmp_path / "baseline.json", 1.0)
    result = _check(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "model vs RTL IPC: +0.00%" in result.stdout
    assert result.stdout.rstrip().endswith("PASS")


@pytest.mark.parametrize(
    "cycles,events,reason",
    [
        (100, frozenset({"axi"}), "the trace has no dispatch records"),
        (100, frozenset({"dispatch"}), "the trace has no axi_request, axi_response"),
        # 100 retirements in 120 cycles put the model's IPC 20% above the RTL's.
        (
            120,
            ALL_EVENTS,
            r"the model's IPC differs from the RTL's by \+20\.00%, beyond the tolerance",
        ),
    ],
)
def test_calibration_check_fails_and_prints_the_deltas(
    tmp_path: Path, cycles: int, events: frozenset[str], reason: str
) -> None:
    """A missing event class or an IPC beyond the tolerance fails the check."""
    _baseline(tmp_path / "baseline.json", 1.0)
    result = _check(tmp_path, cycles=cycles, events=events)
    assert result.returncode == 1, result.stdout + result.stderr
    assert re.search(f"^FAIL: {reason}", result.stdout, re.MULTILINE), result.stdout
    assert "model vs RTL IPC" in result.stdout


@pytest.mark.parametrize("ipc_ratio,passes", [(1.1, True), (0.9, True), (1.11, False)])
def test_calibration_check_takes_the_tolerance_as_inclusive(
    ipc_ratio: float, passes: bool
) -> None:
    """A model IPC exactly 10% from the RTL's passes; one further out fails."""
    baseline = {
        "required_events": ["retire"],
        "ipc_tolerance": 0.1,
        "rtl": {"ipc": 1.0, "cycles": 100},
        "model": {"ipc": 1.0},
        "ipc_delta": 0.0,
    }
    rtl = {"ipc": 1.0, "cycles": 100, "event_counts": {"retire": 100}}
    _, failures = trace_contract.check_calibration(rtl, {"ipc": ipc_ratio}, baseline)
    assert (not failures) == passes, failures


def test_calibration_check_compares_the_counters_and_the_manifest(
    tmp_path: Path,
) -> None:
    """The trace must agree with its counters, and come from the baseline's run."""
    _baseline(tmp_path / "baseline.json", 1.0)
    counters = tmp_path / "counters.json"
    counters.write_text(
        json.dumps(
            {
                "cycles": 100,
                "retired_uops": 99,
                "dispatch_distribution": {
                    "cycles_1_uop": 100,
                    "cycles_2_uops": 0,
                    "total_dispatched_uops": 100,
                },
                "commit_distribution": {"cycles_1_uop": 99, "cycles_2_uops": 0},
                "axi_totals": {
                    "ar_requests": 1,
                    "aw_requests": 1,
                    "r_responses": 1,
                    "b_responses": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    result = _check(tmp_path, "--counters", str(counters), tier="ddr")
    assert result.returncode == 1
    assert "FAIL: the trace has 100 retired_uops, its counters 99" in result.stdout
    assert "FAIL: the trace has 100 retire records, its counters 99" in result.stdout
    assert "FAIL: the trace has 1 axi_request records, its counters 2" in result.stdout
    assert "axi_response records" not in result.stdout
    assert "dispatch records" not in result.stdout
    assert "FAIL: the trace is from the ddr tier, the baseline from the bram tier" in (
        result.stdout
    )


def test_refresh_rewrites_the_figures_only_when_the_check_passes(
    tmp_path: Path,
) -> None:
    """--refresh keeps the tolerance and the run, and refuses a failing check."""
    baseline = tmp_path / "baseline.json"
    _baseline(baseline, 0.95)
    passing = _check(tmp_path, "--refresh")
    assert passing.returncode == 0, passing.stdout + passing.stderr
    refreshed = json.loads(baseline.read_text(encoding="utf-8"))
    assert refreshed["rtl"]["commit"] == "abc"
    assert refreshed["rtl"]["ipc"] == 1.0
    assert refreshed["rtl"]["event_counts"]["axi_request"] == 1
    assert refreshed["ipc_delta"] == 0.0
    assert refreshed["ipc_tolerance"] == 0.1

    before = baseline.read_text(encoding="utf-8")
    failing = _check(tmp_path, "--refresh", events=frozenset({"axi"}))
    assert failing.returncode == 1
    assert baseline.read_text(encoding="utf-8") == before


def test_coremark_calibration_cannot_substitute_a_precomputed_result(
    tmp_path: Path,
) -> None:
    """The CI workload must replay its binary-bound capture, even during refresh."""
    baseline = tmp_path / "baseline.json"
    _baseline(baseline, 1.0)
    data = json.loads(baseline.read_text())
    data["model_workload"] = "coremark_bram"
    baseline.write_text(json.dumps(data))
    before = baseline.read_bytes()
    result = _check(tmp_path, "--refresh")
    assert result.returncode != 0
    assert "requires --instructions and --manifest" in result.stderr
    assert baseline.read_bytes() == before


def _calibration_config() -> tuple[dict[str, Any], Any]:
    """Apply the CI overrides to the model's default configuration."""
    baseline = json.loads(
        (PERF_MODELING / "calibration" / "ci_baseline.json").read_text(encoding="utf-8")
    )
    config = model.ModelConfig()
    for name, value in baseline["model_config"].items():
        assert name in baseline["model_config_sources"]
        if name.startswith("soc."):
            soc = dataclasses.replace(config.soc, **{name[4:]: value})
            config = dataclasses.replace(config, soc=soc)
        else:
            config = dataclasses.replace(config, **{name: value})
    config.validate()
    return baseline, config


def test_scalar_replay_matches_elaborated_cpu(tmp_path: Path) -> None:
    """Follow the BRAM platform's settings through its resolved CPU instances."""
    _, config = _calibration_config()
    # The hart overrides the CPU's decoded depth. Check the standalone
    # default separately so that divergence at either interface is visible.
    top = tmp_path / "replay_top.sv"
    top.write_text(
        "module replay_top;\n"
        "  platform_top #(.ENABLE_CACHED_TIER(0), .USE_BEHAVIORAL_DDR(0)) platform();\n"
        "  cpu_ooo standalone();\n"
        "endmodule\n"
    )
    with (tmp_path / "verilator.log").open("w") as log:
        subprocess.run(
            [
                "verilator",
                "--json-only",
                "-Wno-fatal",
                "-Wno-MODDUP",
                "-Wno-PINMISSING",
                "--top-module",
                "replay_top",
                "--Mdir",
                str(tmp_path),
                "-f",
                str(REPO_ROOT / "hw/rtl/frost.f"),
                str(top),
            ],
            cwd=tmp_path,
            env={**os.environ, "ROOT": str(REPO_ROOT)},
            timeout=120,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
        )
    tree = json.loads((tmp_path / "Vreplay_top.tree.json").read_text())
    modules = {m["addr"]: m for m in tree["modulesp"]}
    (root,) = (m for m in modules.values() if m["origName"] == "replay_top")
    (package,) = (m for m in modules.values() if m["origName"] == "riscv_pkg")

    def cell(parent: dict[str, Any], name: str) -> dict[str, Any]:
        # Follow modp, including through named generate blocks. The two
        # CPU specializations share module names but have different children.
        items = parent["stmtsp"]
        *blocks, instance = name.split(".")
        for block in blocks:
            (group,) = (
                n for n in items if n["type"] == "GENBLOCK" and n["name"] == block
            )
            items = group["itemsp"]
        (child,) = (n for n in items if n["type"] == "CELL" and n["name"] == instance)
        return modules[child["modp"]]

    def param(module: dict[str, Any], name: str) -> int:
        (value,) = (
            node["valuep"][0]
            for node in module["stmtsp"]
            if node["type"] == "VAR" and node.get("isParam") and node["name"] == name
        )
        assert value["type"] == "CONST", name
        return int(value["name"].split("h")[1], 16)

    def check(module: dict[str, Any], **expected: int) -> None:
        for name, target in expected.items():
            actual = param(module, name)
            assert actual == target, f"{module['origName']}.{name}"

    def outputs(module: dict[str, Any], port: str) -> int:
        return sum(
            1
            for node in module["stmtsp"]
            if node["type"] == "VAR"
            and node.get("direction") == "OUTPUT"
            and re.fullmatch(rf"{port}(_[0-9]+)?", node["name"])
        )

    platform = cell(root, "platform")
    check(platform, CACHE_NORMAL_MEMORY=config.cache_normal_memory)
    tile = cell(platform, "cpu")
    hart = cell(tile, "hart")
    cpu = cell(hart, "cpu_inst")
    wrapper = cell(cpu, "u_tomasulo")
    check(
        package,
        XLEN=64,
        PairBranchFallthrough=1,
        EarlyJalRecovery=1,
        EarlyJalrRecovery=1,
        EarlyLoadWakeup=config.early_load_wakeup,
        PrepareLoadWhileBusy=1,
        NormalLqL0StoreDefer=1,
        NormalL0CachedStoreUpdate=1,
        PmaUncachedBase=config.soc.bram_base,
        PmaUncachedBytes=config.soc.bram_bytes,
    )
    check(
        cpu,
        CACHE_NORMAL_MEMORY=config.cache_normal_memory,
        VARIABLE_UNCACHED=1,
        MOV_LOAD_STEER=1,
        DECODED_QUEUE_DEPTH=config.decoded_queue_bundles,
    )
    check(cell(root, "standalone"), DECODED_QUEUE_DEPTH=config.decoded_queue_bundles)
    check(cell(cpu, "gen_decoded_queue.u_queue"), DEPTH=config.decoded_queue_bundles)
    check(
        cell(hart, "uncached_fetch"),
        VICTIM_LINES=config.normal_fetch_lines,
        LINE_BYTES=config.l1_line_bytes,
        CACHED_PROVIDER=0,
        DIRECT_LOOKUP=1,
        PAIRED_PROVIDER=1,
        LINE_ID_BITS=1,
    )
    fetch = cell(cpu, "if_stage_inst")
    check(fetch, FETCH_LINE_BYTES=config.l1_line_bytes, F1_OWNER_BYPASS=1)
    queue = model.FetchFrontend([], config.decoded_queue_bundles).queue
    check(
        cell(fetch, "u_parcel_queue"),
        DEPTH=queue.DEPTH,
        META_DEPTH=queue.META_DEPTH,
        STOP_PARCEL_THRESH=queue.STOP_PARCEL_THRESH,
        STOP_META_THRESH=queue.STOP_META_THRESH,
    )

    dispatch = cell(cpu, "u_dispatch")
    check(dispatch, SLOT2_VALID_FROM_BUNDLE=1)
    assert outputs(dispatch, "o_rob_alloc_req") == config.dispatch_width
    assert outputs(cell(wrapper, "u_cdb_arbiter"), "o_cdb") == config.cdb_width
    check(
        cell(wrapper, "u_rob"),
        ReorderBufferDepth=config.rob_entries,
        EnableWidenCommit=config.retire_width - 1,
    )
    check(cell(wrapper, "u_rat"), NumCheckpoints=config.checkpoints)
    check(
        wrapper,
        ENABLE_DISPATCH_DONE_REPAIR=1,
        EARLY_LOAD_WAKEUP=config.early_load_wakeup,
        ClWakeup=1,
        ENABLE_L0_CACHED_STORE_UPDATE=1,
    )
    check(
        cell(wrapper, "u_int_rs"),
        ISSUE2_WINDOW=config.int_rs_issue2_window,
        DUAL_ISSUE=config.alu_issue_width - 1,
        AGE_BRANCH_SCHED=config.int_rs_age_branch_sched,
        B2B_PORT1=config.int_rs_b2b_port1,
        TRACK_INT_WRITEBACK_HINT=1,
    )
    for station, entries in (
        ("u_int_rs", config.int_rs_entries),
        ("u_mul_rs", config.mul_rs_entries),
        ("u_mem_rs", config.mem_rs_entries),
    ):
        rs = cell(wrapper, station)
        check(
            rs,
            DEPTH=entries,
            B2B_WAKEUP=1,
            LANE1_ISSUE_BYPASS=1,
            DISPATCH_REPAIR_BYPASS=0,
            ISSUE_REPAIR_BYPASS=0,
            ALLOC_INDEXED_REPAIR=1,
            DISPATCH_STATUS_RESERVE=0,
        )
        if station != "u_int_rs":
            check(rs, B2B_EXTERNAL_LANES=1)
    check(cell(wrapper, "u_mul_rs"), DUAL_ISSUE=0)
    check(
        cell(wrapper, "u_mem_rs"),
        DUAL_ISSUE=config.load_issue_width - 1,
        ONEHOT_INDEX_ISSUE=1,
        PREISSUE_RAW_WAKEUP=1,
        PREISSUE_READY_EXPORT=1,
    )

    check(
        cell(hart, "uncached_adapter"), CACHE_NORMAL_MEMORY=config.cache_normal_memory
    )
    sq = cell(wrapper, "u_sq")
    check(
        sq,
        DEPTH=config.store_queue_entries,
        CACHE_NORMAL_MEMORY=config.cache_normal_memory,
        PRECISE_UNCACHED=1,
        L0_HASH_LSB=config.l0_hash_lsb,
    )
    check(cell(sq, "sq_forwarding_unit_inst"), DEPTH=config.store_queue_entries)
    lq = cell(wrapper, "u_lq")
    check(
        lq,
        DEPTH=config.load_queue_entries,
        CACHE_NORMAL_MEMORY=config.cache_normal_memory,
        L0_CACHE_DEPTH=config.l0_cache_depth,
        L0_STORE_DEFER=1,
        ENABLE_L0_FAST_PATH=1,
        ENABLE_SQ_FORWARD_FAST_PATH=1,
        PREPARE_LOAD_WHILE_BUSY=1,
        PREISSUE_CANDIDATES=1,
        PREISSUE_READY_PICK=1,
        PREISSUE_RS_DEPTH=config.mem_rs_entries,
    )
    check(cell(lq, "u_l0_cache"), DEPTH=config.l0_cache_depth, STORE_DEFER=1)
    check(
        cell(lq, "gen_sq_exclusion.u_exclusion"),
        DEPTH=config.load_queue_entries,
        STORES=config.store_queue_entries,
    )

    for adapter in (
        "u_alu_adapter",
        "u_alu2_adapter",
        "u_mul_adapter",
        "u_mem_adapter",
    ):
        check(cell(wrapper, adapter), REGISTER_OUTPUT=0)
    for adapter in ("u_mul_adapter", "u_mem_adapter"):
        check(cell(wrapper, adapter), ALWAYS_GRANTED=1)
    check(cell(wrapper, "u_alu2_adapter"), DEPTH=model.ALU2_DEPTH)
    shim = cell(wrapper, "u_muldiv_shim")
    check(
        shim,
        DIRECT_MUL=1,
        SHORT_WORD_OPS=1,
        MUL_LOW_EARLY=1,
        MULW_TWO_STAGE=1,
        # Only the buffered configuration needs the four FIFO credits.
        MulFifoDepth=4,
        CL_TWO_STAGE=param(package, "ClMulTwoStage"),
    )
    # Selection precedes launch by one edge. The granted product crosses
    # cdb_bus_q on the way to a registered consumer.
    for opcode, depth in (
        (0x02000033, "LowMulDepth"),
        (0x02001033, "MulPipeDepth"),
        (0x02002033, "MulPipeDepth"),
        (0x02003033, "MulPipeDepth"),
        (0x0200003B, "WordMulDepth"),
        (0x0A001033, "ClMulDepth"),
        (0x0A002033, "ClMulDepth"),
        (0x0A003033, "ClMulDepth"),
    ):
        assert (
            model.instruction_execution_cycles(opcode) == 1 + param(shim, depth) + 1
        ), depth


def test_the_stored_baseline_records_a_passing_measured_comparison() -> None:
    """CI recaptures instructions; the stored figures retain their binary identity."""
    baseline, config = _calibration_config()
    assert baseline["model_workload"] == "coremark_bram"
    with pytest.raises(ValueError, match="instruction-trace"):
        model.run_workload(config, "coremark_bram", baseline["model_seed"])
    evidence = baseline["instruction_stream"]
    assert evidence["schema"] == "frost-instructions-v1"
    assert evidence["rtl_commit"] == baseline["rtl"]["commit"]
    assert (
        evidence["instructions"]
        == baseline["model"]["retired_uops"]
        == baseline["rtl"]["retired_uops"]
    )
    assert re.fullmatch(r"[0-9a-f]{64}", evidence["artifacts"]["sw.bin_sha256"])
    delta = baseline["model"]["ipc"] / baseline["rtl"]["ipc"] - 1
    assert delta == pytest.approx(baseline["ipc_delta"])
    assert abs(delta) <= baseline["ipc_tolerance"]
    assert baseline["ipc_tolerance"] == 0.1
    for name, digest in baseline["replay_sources"].items():
        assert (
            hashlib.sha256((PERF_MODELING / name).read_bytes()).hexdigest() == digest
        ), name
