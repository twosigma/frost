#!/usr/bin/env python3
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

"""Unit tests for frost-native benchmark execution and CI model plumbing."""

from __future__ import annotations

import json
from pathlib import Path
import random
import stat
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"
VERIF_DIR = REPO_ROOT / "verif"
for _p in (TESTS_DIR, VERIF_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ci_sim_models as models  # noqa: E402
import ci_sim_plan  # noqa: E402
import ddr_timing  # noqa: E402
import native_benchmark_runner as runner  # noqa: E402
import native_result  # noqa: E402
import random_start_sweep as sweep  # noqa: E402
from test_run_cocotb import CocotbRunner, TEST_REGISTRY  # noqa: E402


def _make_fake_binary(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_native_benchmark_enabled_defaults_on_and_supports_zero_rollback() -> None:
    """FROST_NATIVE_BENCHMARKS defaults ON and disables cleanly on '0'."""
    assert runner.native_benchmark_enabled({}) is True
    assert runner.native_benchmark_enabled({"FROST_NATIVE_BENCHMARKS": ""}) is True
    assert runner.native_benchmark_enabled({"FROST_NATIVE_BENCHMARKS": "1"}) is True
    assert runner.native_benchmark_enabled({"FROST_NATIVE_BENCHMARKS": "0"}) is False
    assert runner.native_benchmark_enabled({"FROST_NATIVE_BENCHMARKS": " 0 "}) is False


def test_use_native_benchmark_fail_closed_exclusions() -> None:
    """Every safety exclusion keeps ineligible or overridden runs on cocotb."""
    base_kwargs: dict[str, Any] = {
        "hdl_toplevel_module": "frost",
        "python_test_module": "cocotb_tests.test_real_program",
        "app_name": "store_fill_bench",
        "nic_mac_clocks": False,
    }
    assert runner.use_native_benchmark("store_fill_bench", env={}, **base_kwargs)

    # Audited vector cov=0 benchmarks are enabled unless coverage/rollback blocks them.
    assert runner.use_native_benchmark(
        "vec_csr_order_test_v256",
        env={"FROST_COVERAGE": "0"},
        hdl_toplevel_module="frost",
        python_test_module="cocotb_tests.test_real_program",
        app_name="vec_csr_order_test",
        nic_mac_clocks=False,
    )
    assert not runner.use_native_benchmark(
        "vec_csr_order_test_v256",
        env={"FROST_COVERAGE": "1"},
        hdl_toplevel_module="frost",
        python_test_module="cocotb_tests.test_real_program",
        app_name="vec_csr_order_test",
        nic_mac_clocks=False,
    )
    assert runner.use_native_benchmark(
        "vec_string_aligned_copy_v256",
        env={"FROST_STRING_SHARD": "aligned_copy"},
        hdl_toplevel_module="frost",
        python_test_module="cocotb_tests.test_real_program",
        app_name="vec_string_sweep",
        nic_mac_clocks=False,
    )
    # vec_string_sweep fails closed without FROST_STRING_SHARD, and local
    # full-sweep vec_string_v* (app_name="vec_string") stays on cocotb.
    assert not runner.use_native_benchmark(
        "vec_string_aligned_copy_v256",
        env={},
        hdl_toplevel_module="frost",
        python_test_module="cocotb_tests.test_real_program",
        app_name="vec_string_sweep",
        nic_mac_clocks=False,
    )
    assert not runner.use_native_benchmark(
        "vec_string_v256",
        env={},
        hdl_toplevel_module="frost",
        python_test_module="cocotb_tests.test_real_program",
        app_name="vec_string",
        nic_mac_clocks=False,
    )

    # Non-allowlisted tests with cocotb watchers or calibration stay on cocotb.
    for excluded in (
        "cbo_zero_pages",
        "full_line_test",
        "ddr_walk",
        "coremark",
        "vec_perf_bench_v128",
        "vec_util_matrix",
        "vec_stream_bench_v256",
        "vec_crypto_irq_test_v256",
        "bf16_legacy_vec_csr_order_test_v256",
    ):
        assert not runner.use_native_benchmark(excluded, env={}, **base_kwargs)

    # Explicit rollback and blocking runtime switches fail closed.
    for bad_env in (
        {"FROST_NATIVE_BENCHMARKS": "0"},
        {"FROST_COVERAGE": "1"},
        {"FROST_COVERAGE_TOGGLE": "1"},
        {"FROST_CALIBRATION_TEST": "store_fill_bench"},
        {"WAVES": "1"},
        {"FROST_FULL_VISIBILITY": "1"},
        {"FROST_HANG_PROBE": "1"},
        {"FROST_RETIRE_TRACE": "1"},
        {"FROST_CPU_PERIOD_PS": "1500"},
        {"COCOTB_PLUSARGS": "+axi_rd_error_addr=0x80000000"},
        {"COCOTB_TEST_FILTER": "test_real_program"},
        {"COCOTB_TESTCASE": "test_real_program"},
        {"FROST_NIC_MAC_CLOCKS": "1"},
        {"FROST_MIDRESET": "1"},
        {"FROST_RANDOM_START": "0"},
        {"FROST_VERILATOR_EXTRA_ARGS": "--no-assert"},
    ):
        assert not runner.use_native_benchmark(
            "store_fill_bench", env=bad_env, **base_kwargs
        ), bad_env

    assert not runner.use_native_benchmark(
        "store_fill_bench",
        env={},
        hdl_toplevel_module="frost",
        python_test_module="cocotb_tests.test_real_program",
        app_name="store_fill_bench",
        nic_mac_clocks=True,
    )


def test_native_model_spec_canonicalization_and_lq_probe_sharing() -> None:
    """Decimal DDR pins strip cleanly so lq_stale_slot_probe shares scalar_t1."""
    env_base = {
        "FROST_VERILATOR_THREADS": "1",
        "FROST_NATIVE_CXX": "clang++",
        "FROST_VERILATOR_EXTRA_ARGS": "--assert +define+FROST_SIM_ASSERTIONS",
    }
    env_lq = {
        "FROST_VERILATOR_THREADS": "1",
        "FROST_NATIVE_CXX": "clang++",
        "FROST_VERILATOR_EXTRA_ARGS": (
            "-GDDR_MODEL_LATENCY=150 -GDDR_MODEL_LATENCY_JITTER=19 "
            "-GDDR_MODEL_REORDER=1 --assert"
        ),
    }
    spec_base = runner.native_model_spec(env_base)
    spec_lq = runner.native_model_spec(env_lq)
    assert spec_lq == spec_base
    assert runner.native_model_key(spec_lq) == runner.native_model_key(spec_base)
    assert runner.native_model_tag(spec_base) == "t1_a1_s0_r1_d1_x86_64_static"

    # Dedicated Makefile -G parameters extract without duplication.
    spec_custom = runner.native_model_spec(
        {
            "FROST_VERILATOR_THREADS": "4",
            "FROST_SIM_CXX": "g++",
            "FROST_VERILATOR_EXTRA_ARGS": (
                "-GMEM_SIZE_BYTES=524288 -GSIM_FAST_MAINT=0 -GPERF_COUNTERS=1 "
                "-GENABLE_CACHED_TIER=0 +define+FROST_RUNTIME_DDR --assert"
            ),
        },
    )
    assert spec_custom["sim_mem_size_bytes"] == 524288
    assert spec_custom["sim_fast_maint"] == 0
    assert spec_custom["enable_cached_tier"] == 0
    assert spec_custom["misaligned_hw"] == 0
    assert spec_custom["verilator_extra_args"] == "-GPERF_COUNTERS=1"
    assert spec_custom["cxx"] == "g++"
    assert runner.native_model_tag(spec_custom).startswith("t")
    cmd = runner.native_make_command(spec_custom, Path("/tmp/native_sb"))
    assert cmd[:4] == ["make", "-C", str(runner.NATIVE_DIR), "build"]
    assert "FROST_NATIVE_CXX=g++" in cmd
    assert "SIM_MEM_SIZE_BYTES=524288" in cmd
    assert "SIM_FAST_MAINT=0" in cmd
    assert "FROST_VERILATOR_EXTRA_ARGS=-GPERF_COUNTERS=1" in cmd

    # Vector native specs preserve canonical -GVECTOR=1 -GVLEN={128,256,512}.
    vec_keys: set[str] = set()
    for width, threads in ((128, 1), (256, 1), (512, 1), (256, 4)):
        vec_spec = runner.native_model_spec(
            {
                "FROST_VERILATOR_THREADS": str(threads),
                "FROST_NATIVE_CXX": "clang++",
                "FROST_VERILATOR_EXTRA_ARGS": f"-GVLEN={width} --assert -GVECTOR=1",
            }
        )
        assert vec_spec["verilator_extra_args"] == f"-GVECTOR=1 -GVLEN={width}"
        assert vec_spec["threads"] == threads
        assert vec_spec["random_start"] == 1
        assert vec_spec["runtime_ddr"] == 1
        assert vec_spec["assertions"] == 1
        assert vec_spec["sim_mem_size_bytes"] == runner.DEFAULT_SIM_MEM_SIZE_BYTES
        vec_cmd = runner.native_make_command(vec_spec, Path("/tmp/native_vec"))
        assert f"THREADS={threads}" in vec_cmd
        assert f"FROST_VERILATOR_EXTRA_ARGS=-GVECTOR=1 -GVLEN={width}" in vec_cmd
        vec_keys.add(runner.native_model_key(vec_spec))
    assert len(vec_keys) == 4


def test_isolated_native_build_env_strips_ambient_vars() -> None:
    """Ambient CXX, DDR timing, and random-start env vars cannot leak into Make."""
    dirty = {
        "PATH": "/usr/bin",
        "CXX": "g++",
        "DDR_MODEL_LATENCY": "99",
        "DDR_MODEL_STRESS": "1",
        "FROST_DDR_PROFILE_ARGS": "+ddr_stress=1",
        "FROST_DDR_TIMING_ARGS": "-GDDR_MODEL_LATENCY=99",
        "FROST_RANDOM_START_SEED": "abc",
        "FROST_RANDOM_START_VERILATOR_SEED": "123",
        "EXTRA_RUN_ARGS": "--no-assert",
        "CXX_OPT_FAST": "-O3",
    }
    clean = runner.isolated_native_build_env(dirty)
    assert clean == {"PATH": "/usr/bin", "CXX_OPT_FAST": "-O3"}


def test_lq_stale_slot_probe_receives_full_timing_and_profile_plusargs() -> None:
    """RUNTIME_DDR runs pass both +DDR_MODEL_* timing and Profile.plusargs()."""
    cfg = TEST_REGISTRY["lq_stale_slot_probe"]
    profile = ddr_timing.Profile.resolve(
        {
            "FROST_DDR_MODEL_SEED": "test-seed-lq",
            "FROST_VERILATOR_EXTRA_ARGS": " ".join(cfg.verilator_extra_args),
        },
        "frost",
    )
    plusargs = runner.ddr_runtime_plusargs(profile)
    assert "+DDR_MODEL_LATENCY=150" in plusargs
    assert "+DDR_MODEL_LATENCY_JITTER=19" in plusargs
    assert "+DDR_MODEL_REORDER=1" in plusargs
    assert any(arg.startswith("+ddr_expect=") for arg in plusargs)
    assert any(arg.startswith("+ddr_stress=") for arg in plusargs)

    seed_args = runner.verilator_seed_plusargs({"FROST_RANDOM_START_SEED": "seed-1"})
    expected = random.Random("seed-1").randint(1, 2**31 - 1)
    assert seed_args == ["+verilator+rand+reset+2", f"+verilator+seed+{expected}"]


def test_write_startup_smoke_images_exact_contents(tmp_path: Path) -> None:
    """--startup-smoke stages exact jal x0, 0 hex files matching make_dword_mem.py."""
    runner.write_startup_smoke_images(tmp_path)
    assert (tmp_path / "sw.mem").read_text(encoding="utf-8") == "@00000000\n0000006F\n"
    assert (tmp_path / "sw64.mem").read_text(
        encoding="utf-8"
    ) == "@00000000\n000000000000006F\n"
    assert (tmp_path / "sw_ddr.mem").read_text(encoding="utf-8") == "00000000\n"


def test_native_result_check_completion_validates_multiboot() -> None:
    """check_completion enforces every boot record on --runs > 1 summaries."""
    uart = b"ok\r\n<<PASS>>\r\n"
    summary: dict[str, Any] = {
        "stop_reason": "marker",
        "reset_cycles": 20,
        "cycles": 1200,
        "marker_cycle": 1200,
        "drain_cycles": 0,
        "verdict_check_cycles": 32,
        "uart_bytes": len(uart),
        "assertions_armed": True,
        "passed": True,
        "failed": False,
        "runs_requested": 2,
        "runs_completed": 2,
        "total_cycles": 2300,
        "boots": [
            {
                "run": 1,
                "cycles": 1100,
                "marker_cycle": 1100,
                "verdict_check_cycles": 32,
                "uart_bytes": 12,
                "passed": True,
            },
            {
                "run": 2,
                "cycles": 1200,
                "marker_cycle": 1200,
                "verdict_check_cycles": 32,
                "uart_bytes": len(uart),
                "passed": True,
            },
        ],
    }
    native_result.check_completion(
        "two_boot", summary, uart, drain=0, check=32, expected_runs=2
    )

    bad_boot = json.loads(json.dumps(summary))
    bad_boot["boots"][0]["passed"] = False
    with pytest.raises(AssertionError, match="boot 1 did not pass"):
        native_result.check_completion(
            "bad_boot", bad_boot, uart, drain=0, check=32, expected_runs=2
        )

    bad_total = json.loads(json.dumps(summary))
    bad_total["total_cycles"] = 9999
    with pytest.raises(AssertionError, match="total_cycles"):
        native_result.check_completion(
            "bad_total", bad_total, uart, drain=0, check=32, expected_runs=2
        )

    wrong_runs = json.loads(json.dumps(summary))
    with pytest.raises(AssertionError, match="runs_requested"):
        native_result.check_completion(
            "wrong_runs", wrong_runs, uart, drain=0, check=32, expected_runs=1
        )


def test_run_native_benchmark_and_startup_smoke_with_fake_binary(
    tmp_path: Path,
) -> None:
    """run_native_benchmark and run_native_startup_smoke validate flags and JSON."""
    argv_log = tmp_path / "argv.json"
    fake = _make_fake_binary(
        tmp_path / "frost-native",
        f"""\
import json, sys
from pathlib import Path
args = sys.argv[1:]
Path({str(argv_log)!r}).write_text(json.dumps(args), encoding="utf-8")
def flag_val(name):
    return args[args.index(name) + 1]
summary_path = Path(flag_val("--summary-json"))
if "--startup-smoke" in args:
    fail_seed = any(a == "+verilator+seed+999" for a in args)
    summary = {{
        "stop_reason": "startup_smoke_failed" if fail_seed else "startup_smoke",
        "reset_cycles": 20,
        "cycles": 320,
        "wall_seconds": 0.01,
        "cycles_per_second": 32000.0,
        "threads": int(flag_val("--threads")),
        "assertions_compiled": True,
        "assertions_armed": True,
        "reset_synchronized": 0,
        "total_retired": 0 if fail_seed else 50,
        "retired_pcs": [] if fail_seed else [0, 0],
        "passed": not fail_seed,
        "failed": fail_seed,
    }}
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    sys.exit(1 if fail_seed else 0)
uart_path = Path(flag_val("--uart-out"))
runs = int(flag_val("--runs"))
uart = b"hello\\r\\n<<PASS>>\\r\\n"
uart_path.write_bytes(uart)
boots = [
    {{
        "run": i + 1,
        "cycles": 100 + i,
        "marker_cycle": 100 + i,
        "verdict_check_cycles": 32,
        "uart_bytes": len(uart),
        "passed": True,
    }}
    for i in range(runs)
]
summary = {{
    "stop_reason": "marker",
    "reset_cycles": 20,
    "verdict_check_cycles": 32,
    "cycles": boots[-1]["cycles"],
    "advanced_cycles": sum(b["cycles"] for b in boots),
    "marker_cycle": boots[-1]["marker_cycle"],
    "drain_cycles": 0,
    "uart_bytes": len(uart),
    "coremark_ticks": None,
    "wall_seconds": 0.05,
    "cycles_per_second": 4000.0,
    "threads": int(flag_val("--threads")),
    "assertions_compiled": True,
    "assertions_armed": True,
    "unchecked_prefix": False,
    "passed": True,
    "failed": False,
    "runs_requested": runs,
    "runs_completed": runs,
    "total_cycles": sum(b["cycles"] for b in boots),
    "boots": boots,
}}
summary_path.write_text(json.dumps(summary), encoding="utf-8")
""",
    )
    mem_dir = tmp_path / "mem"
    runner.write_startup_smoke_images(mem_dir)
    profile = ddr_timing.Profile.resolve(
        {
            "FROST_DDR_MODEL_SEED": "seed-lq",
            "FROST_VERILATOR_EXTRA_ARGS": (
                "-GDDR_MODEL_LATENCY=150 -GDDR_MODEL_LATENCY_JITTER=19 "
                "-GDDR_MODEL_REORDER=1"
            ),
        },
        "frost",
    )
    spec = runner.native_model_spec({"FROST_VERILATOR_THREADS": "1"})
    proc = runner.run_native_benchmark(
        fake,
        test_name="lq_stale_slot_probe",
        app_name="lq_stale_slot_probe",
        mem_dir=mem_dir,
        spec=spec,
        ddr_profile=profile,
        env={"FROST_RANDOM_START_SEED": "seed-lq", "COCOTB_MAX_CYCLES": "16000000"},
        runs=2,
        work_dir=tmp_path / "work",
    )
    assert proc.returncode == 0
    seen_args = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--runs" in seen_args and seen_args[seen_args.index("--runs") + 1] == "2"
    assert "+verilator+rand+reset+2" in seen_args
    assert "+DDR_MODEL_LATENCY=150" in seen_args
    assert "+DDR_MODEL_LATENCY_JITTER=19" in seen_args
    assert "+DDR_MODEL_REORDER=1" in seen_args
    assert any(a.startswith("+ddr_expect=") for a in seen_args)

    ok, report = runner.run_native_startup_smoke(
        fake,
        {},
        tmp_path / "smoke_ok",
        seeds=[11, 22, 33],
        threads=1,
        ddr_plusargs=runner.ddr_runtime_plusargs(profile),
        budget_seconds=30.0,
    )
    assert ok is True
    assert report["count"] == 3 and report["completed"] == 3
    assert (tmp_path / "smoke_ok" / "results.json").is_file()

    bad_ok, bad_report = runner.run_native_startup_smoke(
        fake,
        {},
        tmp_path / "smoke_bad",
        seeds=[11, 999, 33],
        threads=1,
        budget_seconds=30.0,
    )
    assert bad_ok is False
    assert bad_report["passed"] is False


def test_native_bundle_cache_key_ignores_ambient_verilator_threads() -> None:
    """Native and RVV cache keys do not vary with ambient FROST_VERILATOR_THREADS."""
    spec = runner.native_model_spec({"FROST_VERILATOR_THREADS": "4"})
    native_model = {"key": runner.native_model_key(spec), "native": spec}
    k1 = models.model_cache_key(
        native_model, "image-abc", env={"FROST_VERILATOR_THREADS": "1"}
    )
    k4 = models.model_cache_key(
        native_model, "image-abc", env={"FROST_VERILATOR_THREADS": "4"}
    )
    assert k1 == k4

    rvv_model = {"key": "rvv-128", "vlen": 128}
    r1 = models.model_cache_key(
        rvv_model, "image-abc", env={"FROST_VERILATOR_THREADS": "1"}
    )
    r4 = models.model_cache_key(
        rvv_model, "image-abc", env={"FROST_VERILATOR_THREADS": "4"}
    )
    assert r1 == r4


def test_native_cache_restore_and_select_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """restore_cached_bundle and select_native_model reject tampering and drift."""
    monkeypatch.setattr(models, "scope", lambda: ["run:img", "deadbeef"])
    monkeypatch.setattr(models, "STORE", tmp_path / "store")
    monkeypatch.setattr(models, "native_sources_digest", lambda m, root=None: "src123")
    monkeypatch.delenv("CXX_OPT_FAST", raising=False)
    monkeypatch.delenv("CXX_OPT_SLOW", raising=False)
    monkeypatch.delenv("CXX_OPT_GLOBAL", raising=False)
    monkeypatch.delenv("NATIVE_LDFLAGS", raising=False)

    spec = runner.native_model_spec(
        {"FROST_VERILATOR_THREADS": "1", "FROST_NATIVE_CXX": "clang++"}
    )
    key = runner.native_model_key(spec)
    model = {"key": key, "native": spec}
    built_dir = tmp_path / "built"
    model_dir = built_dir / key
    model_dir.mkdir(parents=True)
    binary = model_dir / "frost-native"
    binary.write_bytes(b"#!/bin/sh\nexit 0\n")
    stamp = model_dir / "build-config"
    stamp.write_text("cfg\n", encoding="utf-8")
    manifest = {
        "scope": ["old:img", "old"],
        "kind": "native",
        "native": spec,
        "sources": "src123",
        "compiler": {"FROST_NATIVE_CXX": "clang++"},
        "files": {
            "frost-native": models.checksum(binary),
            "build-config": models.checksum(stamp),
        },
    }
    (model_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    cache_dir = tmp_path / "cache"
    out_dir = tmp_path / "export"
    cache_key = "verilator-sim-model-cache-v1-test-key"
    models.save_cached_bundle([model], built_dir, cache_dir, "image-1", cache_key)
    assert models.restore_cached_bundle(
        [model], cache_dir, out_dir, "image-1", cache_key
    )
    restored_manifest = json.loads((out_dir / key / "manifest.json").read_text())
    assert restored_manifest["scope"] == ["run:img", "deadbeef"]

    # Wire into STORE and verify select_native_model succeeds on clean payload.
    models.STORE.mkdir()
    (models.STORE / key).mkdir()
    for fname in ("frost-native", "build-config", "manifest.json"):
        (models.STORE / key / fname).write_bytes((out_dir / key / fname).read_bytes())
    (models.STORE / "selection.json").write_text(
        json.dumps({"shared": [key], "local": []}), encoding="utf-8"
    )
    models.selection.cache_clear()
    selected = models.select_native_model(spec)
    assert selected == models.STORE / key / "frost-native"

    # Tampered binary checksum fails closed in both restore and select.
    (cache_dir / key / "frost-native").write_bytes(b"tampered")
    assert not models.restore_cached_bundle(
        [model], cache_dir, tmp_path / "bad_out", "image-1", cache_key
    )
    (models.STORE / key / "frost-native").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum differs"):
        models.select_native_model(spec)

    # Restore binary, then tamper compiler mismatch -> fails closed.
    (models.STORE / key / "frost-native").write_bytes(
        (out_dir / key / "frost-native").read_bytes()
    )
    bad_manifest = dict(restored_manifest, compiler={"FROST_NATIVE_CXX": "g++"})
    (models.STORE / key / "manifest.json").write_text(json.dumps(bad_manifest))
    with pytest.raises(ValueError, match="incompatible native simulator compiler"):
        models.select_native_model(spec)

    # Symlinked binary fails closed.
    (models.STORE / key / "manifest.json").write_text(json.dumps(restored_manifest))
    (models.STORE / key / "frost-native").unlink()
    (models.STORE / key / "frost-native").symlink_to(binary)
    with pytest.raises(ValueError, match="symlinked"):
        models.select_native_model(spec)


def test_ci_sim_plan_native_batching_and_zero_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scalar and vector native benchmarks pack into 3 batches and roll back cleanly."""
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)
    matrix_on, consumers_on = ci_sim_plan.plan(
        True, ci_sim_plan.push_vectors(), event="push"
    )
    native_bundles = [b for b in matrix_on if any("native" in m for m in b["models"])]
    assert len(matrix_on) == 17
    assert len(native_bundles) == 3
    assert all(
        all("native" in m for m in bundle["models"]) for bundle in native_bundles
    )
    assert sorted(len(b["models"]) for b in native_bundles) == [1, 3, 4]
    shared_on = sum(len(b["models"]) for b in matrix_on)
    local_on = sum(
        len(sel["local"]) for rows in consumers_on.values() for sel in rows.values()
    )
    assert shared_on == 63
    assert local_on == 583

    # All 15 Vector strings shards share one 3-model vector native artifact;
    # CSR ordering DDR uses one 4-thread vector native artifact while BRAM stays cocotb.
    vec_string_artifacts = {
        tuple(
            consumers_on["test-verilator"][
                f"bram/Real Programs (Vector strings {i:03d})"
            ]["artifacts"]
        )
        for i in range(1, 16)
    }
    assert len(vec_string_artifacts) == 1
    assert len(next(iter(vec_string_artifacts))) == 1
    csr_bram = consumers_on["test-verilator"][
        "bram/Real Programs (Vector programs, CSR ordering)"
    ]
    csr_ddr = consumers_on["test-verilator"][
        "ddr/Real Programs (Vector programs, CSR ordering)"
    ]
    assert all(not key.startswith("native-") for key in csr_bram["shared"])
    assert len(csr_ddr["shared"]) == 1 and csr_ddr["shared"][0].startswith("native-")
    assert len(csr_ddr["artifacts"]) == 1
    assert csr_ddr["artifacts"] != list(next(iter(vec_string_artifacts)))

    # 4 vector native models exceed 300s (4 * 90 = 360s) and split into 2 batches.
    vec_models: list[dict[str, Any]] = [
        {
            "key": f"native-vec-{i}",
            "native": {"verilator_extra_args": f"-GVECTOR=1 -GVLEN={w}"},
        }
        for i, w in enumerate((128, 256, 512, 256))
    ]
    vec_users: dict[str, frozenset[tuple[str, str]]] = {
        str(m["key"]): frozenset({("test-verilator", "bram/Vec")}) for m in vec_models
    }
    vec_batches = ci_sim_plan._pack_model_batches(vec_models, vec_users)
    assert len(vec_batches) == 2
    assert sorted(len(b) for b in vec_batches) == [1, 3]

    # Setting FROST_NATIVE_BENCHMARKS=0 restores the exact pre-native cocotb plan.
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "0")
    matrix_off, consumers_off = ci_sim_plan.plan(
        True, ci_sim_plan.push_vectors(), event="push"
    )
    assert len(matrix_off) == 15
    assert sum(len(b["models"]) for b in matrix_off) == 58
    assert (
        sum(
            len(sel["local"])
            for rows in consumers_off.values()
            for sel in rows.values()
        )
        == 585
    )
    assert not any("native" in m for bundle in matrix_off for m in bundle["models"])
    assert not any(
        key.startswith("native-")
        for rows in consumers_off.values()
        for sel in rows.values()
        for key in (*sel["shared"], *sel["local"])
    )


def test_startup_sweep_planning_for_pure_native_and_hybrid_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure native and hybrid Memory-and-cache jobs preserve startup sample floors."""
    plan_file = TESTS_DIR / "startup_sweep" / "plan.json"
    prev_plan = plan_file.read_text() if plan_file.exists() else None
    try:
        monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
        monkeypatch.setenv("FROST_RANDOM_START", "1")
        monkeypatch.setenv("FROST_STARTUP_SWEEP", "1")
        monkeypatch.setenv("FROST_STARTUP_SEED_BASE", "unit-test-base")
        monkeypatch.delenv("FROST_STARTUP_SEEDS", raising=False)
        monkeypatch.delenv("FROST_SIM_MODELS", raising=False)

        # Pure-native job: 1 native build, 0 cocotb controls -> 72 >= 69 samples.
        sweep.plan_startup_sweeps(["cbo_zero_bench"], parallel_workers=1)
        pure_plan = json.loads(plan_file.read_text())
        assert pure_plan["builds"] == 1
        assert pure_plan["control_builds"] == 0
        assert pure_plan["count"] == 72

        # Hybrid Memory and cache benchmarks: 1 cocotb + 1 shared native build -> 69.
        monkeypatch.setenv("FROST_STARTUP_SEEDS", "69")
        sweep.plan_startup_sweeps(
            [
                "cbo_zero_pages",
                "full_line_test",
                "lq_stale_slot_probe",
                "node_reuse_test",
            ],
            parallel_workers=4,
        )
        hybrid_plan = json.loads(plan_file.read_text())
        assert hybrid_plan["builds"] == 2
        assert hybrid_plan["control_builds"] == 1
        assert hybrid_plan["count"] == 69

        # Pure-native Vector strings: 3 native vector builds (VLEN 128/256/512) -> 21 >= 18.
        monkeypatch.delenv("FROST_STARTUP_SEEDS", raising=False)
        sweep.plan_startup_sweeps(
            [
                "vec_string_aligned_copy_v128",
                "vec_string_aligned_copy_v256",
                "vec_string_aligned_copy_v512",
            ],
            parallel_workers=4,
        )
        vec_string_plan = json.loads(plan_file.read_text())
        assert vec_string_plan["builds"] == 3
        assert vec_string_plan["control_builds"] == 0
        assert vec_string_plan["count"] == 21

        # Pure-native CSR ordering DDR (cov=0): 1 native vector build -> 65 >= 62.
        monkeypatch.setenv("FROST_COVERAGE", "0")
        sweep.plan_startup_sweeps(["vec_csr_order_test_v256"], parallel_workers=1)
        csr_ddr_plan = json.loads(plan_file.read_text())
        assert csr_ddr_plan["builds"] == 1
        assert csr_ddr_plan["control_builds"] == 0
        assert csr_ddr_plan["count"] == 65
    finally:
        if prev_plan is None:
            plan_file.unlink(missing_ok=True)
        else:
            plan_file.write_text(prev_plan)


def test_cocotb_runner_dispatches_native_and_unlinks_stale_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CocotbRunner routes eligible tests to frost-native without XML parsing."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    stale_xml = work_dir / "results.xml"
    stale_xml.write_text("<testsuite/>", encoding="utf-8")
    fake_bin = tmp_path / "frost-native"
    fake_bin.write_bytes(b"bin")

    monkeypatch.setenv("FROST_COCOTB_WORK_DIR", str(work_dir))
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_RANDOM_START", "1")
    monkeypatch.setenv("FROST_STARTUP_SWEEP", "0")
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)

    recorded: list[dict[str, str]] = []
    dispatched: list[dict[str, Any]] = []

    import test_run_cocotb as trc

    monkeypatch.setattr(trc, "record_run", lambda env: recorded.append(dict(env)))

    def fake_run_native(
        binary: Path, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        dispatched.append({"binary": binary, **kwargs})
        return subprocess.CompletedProcess([str(binary)], 0, stdout="", stderr="")

    monkeypatch.setattr(trc, "run_native_benchmark", fake_run_native)
    monkeypatch.setattr(
        trc,
        "check_simulation_report",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not check XML")),
    )

    cr = CocotbRunner.for_test("node_reuse_test")
    cr.skip_app_compile = True
    monkeypatch.setattr(cr, "_prepare_local_native_model", lambda spec, env: fake_bin)
    res = cr.run_simulation(check=True, capture_output=True)
    assert res.returncode == 0
    assert not stale_xml.exists()
    assert len(recorded) == 1
    assert len(dispatched) == 1
    assert dispatched[0]["binary"] == fake_bin
    assert dispatched[0]["runs"] == 2
    assert dispatched[0]["test_name"] == "node_reuse_test"


def test_run_native_benchmark_validates_vec_string_shard_uart(tmp_path: Path) -> None:
    """vec_string_sweep validates UART shard headers and signatures fail-closed."""
    sys.path.insert(0, str(REPO_ROOT / "verif" / "cocotb_tests"))
    try:
        from vector.program_results import (  # type: ignore[import-not-found]
            string_totals,
        )
    finally:
        sys.path.pop(0)
    from vector_string_shards import STRING_SHARDS

    part = next(p for p in STRING_SHARDS if p.name == "aligned_copy")
    checks, cases, signature = string_totals(part)
    good_uart = (
        f"BEGIN aligned_copy first={part.first} last={part.last}\r\n"
        f"SECTION aligned_copy cycles=12345 checks={checks} cases={cases} "
        f"signature=0x{signature:016x}\r\n"
        "vec_string_sweep: 0 failures\r\n"
        "<<PASS>>\r\n"
    )
    bad_uart = good_uart.replace(
        f"signature=0x{signature:016x}", "signature=0x0000000000000000"
    )

    def make_vec_fake(name: str, uart_text: str) -> Path:
        return _make_fake_binary(
            tmp_path / name,
            f"""\
import json, sys
from pathlib import Path
args = sys.argv[1:]
def flag_val(flag):
    return args[args.index(flag) + 1]
uart = {uart_text!r}.encode("latin-1")
Path(flag_val("--uart-out")).write_bytes(uart)
summary = {{
    "stop_reason": "marker",
    "reset_cycles": 20,
    "verdict_check_cycles": 32,
    "cycles": 1000,
    "advanced_cycles": 1000,
    "marker_cycle": 1000,
    "drain_cycles": 0,
    "uart_bytes": len(uart),
    "coremark_ticks": None,
    "wall_seconds": 0.01,
    "cycles_per_second": 100000.0,
    "threads": 1,
    "assertions_compiled": True,
    "assertions_armed": True,
    "unchecked_prefix": False,
    "passed": True,
    "failed": False,
    "runs_requested": 1,
    "runs_completed": 1,
    "total_cycles": 1000,
    "boots": [{{
        "run": 1,
        "cycles": 1000,
        "marker_cycle": 1000,
        "verdict_check_cycles": 32,
        "uart_bytes": len(uart),
        "passed": True,
    }}],
}}
Path(flag_val("--summary-json")).write_text(json.dumps(summary), encoding="utf-8")
""",
        )

    mem_dir = tmp_path / "mem"
    runner.write_startup_smoke_images(mem_dir)
    profile = ddr_timing.Profile.resolve({"FROST_DDR_MODEL_SEED": "vec-seed"}, "frost")
    spec = runner.native_model_spec(
        {
            "FROST_VERILATOR_THREADS": "1",
            "FROST_VERILATOR_EXTRA_ARGS": "-GVECTOR=1 -GVLEN=256",
        }
    )

    good_bin = make_vec_fake("frost-native-good", good_uart)
    proc = runner.run_native_benchmark(
        good_bin,
        test_name="vec_string_aligned_copy_v256",
        app_name="vec_string_sweep",
        mem_dir=mem_dir,
        spec=spec,
        ddr_profile=profile,
        env={
            "FROST_RANDOM_START_SEED": "vec-seed",
            "FROST_STRING_SHARD": "aligned_copy",
            "COCOTB_MAX_CYCLES": "510000",
        },
        runs=1,
        work_dir=tmp_path / "work_good",
    )
    assert proc.returncode == 0

    # Bad signature fails closed even when guest printed <<PASS>> and exited 0.
    bad_bin = make_vec_fake("frost-native-bad", bad_uart)
    with pytest.raises(ValueError, match="aligned_copy expected"):
        runner.run_native_benchmark(
            bad_bin,
            test_name="vec_string_aligned_copy_v256",
            app_name="vec_string_sweep",
            mem_dir=mem_dir,
            spec=spec,
            ddr_profile=profile,
            env={
                "FROST_RANDOM_START_SEED": "vec-seed",
                "FROST_STRING_SHARD": "aligned_copy",
                "COCOTB_MAX_CYCLES": "510000",
            },
            runs=1,
            work_dir=tmp_path / "work_bad",
        )

    # Missing FROST_STRING_SHARD fails closed.
    with pytest.raises(ValueError, match="requires FROST_STRING_SHARD"):
        runner.run_native_benchmark(
            good_bin,
            test_name="vec_string_aligned_copy_v256",
            app_name="vec_string_sweep",
            mem_dir=mem_dir,
            spec=spec,
            ddr_profile=profile,
            env={"FROST_RANDOM_START_SEED": "vec-seed", "COCOTB_MAX_CYCLES": "510000"},
            runs=1,
            work_dir=tmp_path / "work_missing",
        )


def test_cocotb_runner_dispatches_vector_benchmarks_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CocotbRunner dispatches vec_string_sweep and DDR vec_csr_order_test_v256."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_bin = tmp_path / "frost-native"
    fake_bin.write_bytes(b"bin")

    monkeypatch.setenv("FROST_COCOTB_WORK_DIR", str(work_dir))
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_RANDOM_START", "1")
    monkeypatch.setenv("FROST_STARTUP_SWEEP", "0")
    monkeypatch.setenv("FROST_COVERAGE", "0")
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)

    dispatched: list[dict[str, Any]] = []
    import test_run_cocotb as trc

    monkeypatch.setattr(trc, "record_run", lambda env: None)

    def fake_run_native(
        binary: Path, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        dispatched.append({"binary": binary, **kwargs})
        return subprocess.CompletedProcess([str(binary)], 0, stdout="", stderr="")

    monkeypatch.setattr(trc, "run_native_benchmark", fake_run_native)

    for test_name, mem_config, expected_vlen in (
        ("vec_string_aligned_copy_v256", "bram", "256"),
        ("vec_csr_order_test_v256", "ddr", "256"),
    ):
        monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", mem_config)
        cr = CocotbRunner.for_test(test_name)
        cr.skip_app_compile = True
        monkeypatch.setattr(
            cr, "_prepare_local_native_model", lambda spec, env: fake_bin
        )
        res = cr.run_simulation(check=True, capture_output=True)
        assert res.returncode == 0
        assert dispatched[-1]["test_name"] == test_name
        assert dispatched[-1]["runs"] == 1
        assert (
            dispatched[-1]["spec"]["verilator_extra_args"]
            == f"-GVECTOR=1 -GVLEN={expected_vlen}"
        )
    assert dispatched[0]["env"]["FROST_STRING_SHARD"] == "aligned_copy"
