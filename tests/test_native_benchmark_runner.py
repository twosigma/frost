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

from contextlib import nullcontext
import json
import os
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
from native_result import RESET_CYCLES, STARTUP_SMOKE_CYCLES  # noqa: E402
import random_start_sweep as sweep  # noqa: E402
from test_run_cocotb import CocotbRunner, TEST_REGISTRY  # noqa: E402

RVY_DEFAULT = "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"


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


@pytest.mark.parametrize(
    ("name", "overrides"),
    [
        ("csr_test", {"FROST_CALIBRATION_TRACE_PATH": "requested.jsonl"}),
        ("csr_test", {"FROST_NATIVE_CAPTURE": "0"}),
        ("csr_test", {"FROST_NATIVE_CAPTURE": " "}),
        ("cbo_zero_test", {"FROST_FULL_LINE_WATCH": "0"}),
        ("bpred_probe", {"FROST_BP_COUNT": "100"}),
        (
            "bpred_probe",
            {"FROST_BP_TRACE_LO": "80000000", "FROST_BP_TRACE_HI": "80000100"},
        ),
        ("bpred_probe", {"FROST_BP_TRACE_LO": "80000000"}),
        ("bpred_probe", {"FROST_BP_TRACE_HI": "80000100"}),
        ("bpred_probe", {"FROST_BP_TRACE_CYCLES": "0"}),
        ("bpred_probe", {"FROST_BP_TRACE_SKIP": "10"}),
        ("cbo_zero_test", {"FROST_ARCH_VECTOR_VLEN": ""}),
    ],
)
def test_cocotb_watcher_requests_block_native_selection(
    monkeypatch: pytest.MonkeyPatch, name: str, overrides: dict[str, str]
) -> None:
    """Path and range switches count even without a separate enable flag."""
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_COVERAGE", "0")
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)
    monkeypatch.delenv("FROST_CALIBRATION_TEST", raising=False)
    program = CocotbRunner.for_test(name)
    try:
        assert program.uses_native_benchmark(program.setup_environment())
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)
        assert not program.uses_native_benchmark(program.setup_environment())
    finally:
        program.restore_environment()


def test_watcher_flags_distinguish_one_from_nonempty() -> None:
    """Disabled boolean switches must leave the native path eligible."""

    def eligible(key: str, value: str) -> bool:
        return runner.use_native_benchmark(
            "bpred_probe",
            hdl_toplevel_module="frost",
            app_name="bpred_probe",
            python_test_module="cocotb_tests.test_real_program",
            env={key: value},
        )

    for key in runner._BLOCKING_ONE_ENV_VARS:
        assert eligible(key, "0"), key
        assert not eligible(key, "1"), key
    for key in runner._BLOCKING_NONEMPTY_ENV_VARS:
        assert eligible(key, ""), key
        assert not eligible(key, "0"), key
        assert not eligible(key, " "), key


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
        "amo_irq_torture_sim",
        "branch_pred_test",
        "cbo_zero_pages",
        "full_line_test",
        "ddr_walk",
        "ras_stress_test",
        "vec_order_test_v256",
        "vec_mem_reserved_forms_test_v256",
        "vec_stream_bench_v256",
        "vec_crypto_irq_test_v256",
        "bf16_legacy_vec_csr_order_test_v256",
        "bf16_legacy_vec_perf_bench_shapes_v256",
    ):
        assert not runner.use_native_benchmark(excluded, env={}, **base_kwargs)

    # Audited DDR vector and default-param scalar tests route to native under cov=0.
    for eligible_name, eligible_app in (
        ("vec_mem_test_v256", "vec_mem_test"),
        ("vec_arith_test_v256", "vec_arith_test"),
        ("vec_crypto_exec_test_v128", "vec_crypto_exec_test"),
        ("vec_crypto_exec_test_v256", "vec_crypto_exec_test"),
        ("tick_torture_sim", "tick_torture"),
        ("cbo_zero_test", "cbo_zero_test"),
        ("csr_test", "csr_test"),
    ):
        assert runner.use_native_benchmark(
            eligible_name,
            env={"FROST_COVERAGE": "0"},
            hdl_toplevel_module="frost",
            python_test_module="cocotb_tests.test_real_program",
            app_name=eligible_app,
            nic_mac_clocks=False,
        ), eligible_name
        assert not runner.use_native_benchmark(
            eligible_name,
            env={"FROST_COVERAGE": "1"},
            hdl_toplevel_module="frost",
            python_test_module="cocotb_tests.test_real_program",
            app_name=eligible_app,
            nic_mac_clocks=False,
        ), eligible_name

    # Coverage-off CoreMark also needs the cocotb reference without calibration.
    assert "coremark" not in runner.NATIVE_SCALAR_TESTS
    for tier in ("bram", "ddr"):
        assert not runner.use_native_benchmark(
            "coremark",
            hdl_toplevel_module="frost",
            python_test_module="cocotb_tests.test_real_program",
            app_name="coremark",
            env={"FROST_COVERAGE": "0", "FROST_COCOTB_MEM_CONFIG": tier},
        )

    # Calibrated vector benchmarks require FROST_RANDOM_START=0, no startup sweep,
    # empty random-start seeds, positive VLEN (for perf/shapes), and no trace hooks.
    for cal_name in sorted(runner.NATIVE_CALIBRATED_VECTOR_TESTS):
        cfg = TEST_REGISTRY[cal_name]
        cal_env = dict(cfg.extra_env)
        assert cal_env["FROST_RVY"] == "0", cal_name
        cal_kwargs: dict[str, Any] = {
            "hdl_toplevel_module": cfg.hdl_toplevel_module,
            "python_test_module": cfg.python_test_module,
            "app_name": cfg.app_name,
            "verilator_extra_args": cfg.verilator_extra_args,
            "nic_mac_clocks": cfg.nic_mac_clocks,
        }
        assert runner.use_native_benchmark(cal_name, env=cal_env, **cal_kwargs), (
            cal_name
        )
        for bad_override in (
            {"FROST_RANDOM_START": "1"},
            {"FROST_STARTUP_SWEEP": "1"},
            {"FROST_RANDOM_START_SEED": "some-seed"},
            {"FROST_RANDOM_START_VERILATOR_SEED": "123"},
            {"FROST_VEC_PERF_TRACE": "/tmp/perf.json"},
            {"FROST_VEC_FP_PROFILE": "/tmp/fp.json"},
            {"FROST_NATIVE_BENCHMARKS": "0"},
            {"FROST_COVERAGE": "1"},
        ):
            assert not runner.use_native_benchmark(
                cal_name, env={**cal_env, **bad_override}, **cal_kwargs
            ), (cal_name, bad_override)
        if cfg.app_name in ("vec_perf_bench", "vec_perf_bench_shapes"):
            no_vlen = {k: v for k, v in cal_env.items() if k != "VLEN"}
            assert not runner.use_native_benchmark(
                cal_name, env=no_vlen, **cal_kwargs
            ), cal_name

    # Explicit rollback, trace hooks, custom waivers, and blocking switches fail closed.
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
        {"FROST_CPU_PHASE_PS": "250"},
        {"COCOTB_PLUSARGS": "+axi_rd_error_addr=0x80000000"},
        {"COCOTB_TEST_FILTER": "test_real_program"},
        {"COCOTB_TESTCASE": "test_real_program"},
        {"FROST_NIC_MAC_CLOCKS": "1"},
        {"FROST_NIC_MAC_CLOCKS": "yes"},
        {"FROST_MIDRESET": "1"},
        {"FROST_RANDOM_START": "0"},
        {"FROST_VEC_PERF_TRACE": "/tmp/perf.json"},
        {"FROST_VEC_FP_PROFILE": "/tmp/fp.json"},
        {"FROST_PTW_COHERENCE_TRACE": "/tmp/ptw.json"},
        {"FROST_WEDGE_MONITOR": "1"},
        {"FROST_VERILATOR_EXTRA_ARGS": "--no-assert"},
        {"FROST_VERILATOR_EXTRA_ARGS": "verif/cocotb_tests/vector/crypto_irq.vlt"},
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


def test_native_model_spec_canonicalization_and_lq_probe_sharing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decimal DDR pins strip cleanly so lq_stale_slot_probe shares scalar_t1."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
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
    assert spec_base["verilator_extra_args"] == RVY_DEFAULT
    assert spec_base == runner.native_model_spec({**env_base, "FROST_RVY": "1"})
    off = runner.native_model_spec({**env_base, "FROST_RVY": "0"})
    assert off["verilator_extra_args"] == ""
    assert runner.native_model_key(off) != runner.native_model_key(spec_base)
    assert "FROST_RVY=0" in runner.native_make_command(off, Path("/tmp/native_sb"))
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
    assert spec_custom["verilator_extra_args"] == f"-GPERF_COUNTERS=1 {RVY_DEFAULT}"
    assert spec_custom["cxx"] == "g++"
    assert runner.native_model_tag(spec_custom).startswith("t")
    cmd = runner.native_make_command(spec_custom, Path("/tmp/native_sb"))
    assert cmd[:4] == ["make", "-C", str(runner.NATIVE_DIR), "build"]
    assert "FROST_NATIVE_CXX=g++" in cmd
    assert "SIM_MEM_SIZE_BYTES=524288" in cmd
    assert "SIM_FAST_MAINT=0" in cmd
    assert f"FROST_VERILATOR_EXTRA_ARGS=-GPERF_COUNTERS=1 {RVY_DEFAULT}" in cmd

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
        expected = f"-GVECTOR=1 -GVLEN={width} {RVY_DEFAULT}"
        assert vec_spec["verilator_extra_args"] == expected
        assert vec_spec["threads"] == threads
        assert vec_spec["random_start"] == 1
        assert vec_spec["runtime_ddr"] == 1
        assert vec_spec["assertions"] == 1
        assert vec_spec["sim_mem_size_bytes"] == runner.DEFAULT_SIM_MEM_SIZE_BYTES
        vec_cmd = runner.native_make_command(vec_spec, Path("/tmp/native_vec"))
        assert f"THREADS={threads}" in vec_cmd
        assert f"FROST_VERILATOR_EXTRA_ARGS={expected}" in vec_cmd
        vec_keys.add(runner.native_model_key(vec_spec))
    # Calibrated RANDOM_START=0 vector specs omit _r1 in model tag and strip
    # calibrated DDR timing pins so vec_perf_bench, vec_util_matrix, and
    # vec_perf_bench_shapes share one calibrated binary per VLEN.
    cal_keys: set[str] = set()
    for width in (128, 256, 512):
        cal_spec = runner.native_model_spec(
            {
                "FROST_VERILATOR_THREADS": "4",
                "FROST_RANDOM_START": "0",
                "FROST_NATIVE_CXX": "clang++",
                "FROST_VERILATOR_EXTRA_ARGS": (
                    f"-GVECTOR=1 -GVLEN={width} -GDDR_MODEL_LATENCY=80 "
                    "-GDDR_MODEL_LATENCY_JITTER=0 -GDDR_MODEL_REORDER=0 --assert"
                ),
            }
        )
        assert cal_spec["random_start"] == 0
        assert cal_spec["threads"] == 4
        assert (
            cal_spec["verilator_extra_args"]
            == f"-GVECTOR=1 -GVLEN={width} {RVY_DEFAULT}"
        )
        assert runner.native_model_tag(cal_spec) == "t4_a1_s0_d1_x86_64_static"
        cal_cmd = runner.native_make_command(cal_spec, Path("/tmp/native_cal"))
        assert "RANDOM_START=0" in cal_cmd
        assert "THREADS=4" in cal_cmd
        cal_keys.add(runner.native_model_key(cal_spec))
    assert len(cal_keys) == 3
    assert cal_keys.isdisjoint(vec_keys)


def test_build_native_run_command_calibrated_and_coremark_flags(tmp_path: Path) -> None:
    """Calibrated random_start=0 omits random-start plusargs; CoreMark sets --expect."""
    profile = ddr_timing.Profile.resolve({"FROST_DDR_MODEL_SEED": "cal-seed"}, "frost")
    cal_cmd = runner.build_native_run_command(
        tmp_path / "frost-native",
        mem_dir=tmp_path / "mem",
        threads=4,
        max_cycles=100000,
        runs=1,
        uart_path=tmp_path / "cpu.uart",
        summary_path=tmp_path / "summary.json",
        ddr_profile=profile,
        env={"FROST_RANDOM_START": "0"},
        random_start=0,
    )
    assert not any(tok.startswith("+verilator+rand+reset") for tok in cal_cmd)
    assert not any(tok.startswith("+verilator+seed+") for tok in cal_cmd)
    assert "--expect" not in cal_cmd
    assert cal_cmd[cal_cmd.index("--drain") + 1] == "10000"

    cm_cmd = runner.build_native_run_command(
        tmp_path / "frost-native",
        mem_dir=tmp_path / "mem",
        threads=1,
        max_cycles=15000532,
        runs=1,
        uart_path=tmp_path / "cpu.uart",
        summary_path=tmp_path / "summary.json",
        ddr_profile=profile,
        env={"FROST_RANDOM_START_SEED": "cm-seed"},
        random_start=1,
        expect_app="coremark",
    )
    assert "+verilator+rand+reset+2" in cm_cmd
    idx = cm_cmd.index("--expect")
    assert cm_cmd[idx + 1] == "coremark"
    assert "--drain" not in cm_cmd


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
        "FROST_RVY": "0",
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
    last_uart = b"ok\r\n<<PASS>>\r\n"
    uart = b"1 <<PASS>>\r\n" + last_uart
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
                "uart_bytes": len(last_uart),
                "passed": True,
            },
        ],
    }
    native_result.check_completion(
        "two_boot", summary, uart, drain=0, check=32, expected_runs=2
    )

    with pytest.raises(AssertionError, match="sum of boot lengths"):
        native_result.check_completion(
            "missing_boot",
            dict(summary, uart_bytes=len(last_uart)),
            last_uart,
            drain=0,
            check=32,
            expected_runs=2,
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
        "cycles": {RESET_CYCLES + STARTUP_SMOKE_CYCLES},
        "wall_seconds": 0.01,
        "cycles_per_second": 62000.0,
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
uart_path.write_bytes(uart * runs)
boots = [
    {{
        "run": i + 1,
        "cycles": 10100 + i,
        "marker_cycle": 100 + i,
        "verdict_check_cycles": 0,
        "uart_bytes": len(uart),
        "passed": True,
    }}
    for i in range(runs)
]
summary = {{
    "stop_reason": "marker",
    "reset_cycles": 20,
    "verdict_check_cycles": 0,
    "cycles": boots[-1]["cycles"],
    "advanced_cycles": sum(b["cycles"] for b in boots),
    "marker_cycle": boots[-1]["marker_cycle"],
    "drain_cycles": 10000,
    "uart_bytes": len(uart) * runs,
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
    assert seen_args[seen_args.index("--drain") + 1] == "10000"
    assert seen_args[seen_args.index("--max-cycles") + 1] == "16010020"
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
        controls=False,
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
        controls=False,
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


def test_native_source_digest_tracks_ddr_monitor(tmp_path: Path) -> None:
    """A changed checker invalidates a shared native binary."""
    spec = runner.native_model_spec({})
    model = {"key": runner.native_model_key(spec), "native": spec}
    monitor = tmp_path / "hw/sim/ddr_line_monitor.sv"
    monitor.parent.mkdir(parents=True)
    monitor.write_text("module ddr_line_monitor; endmodule\n")
    original = models.native_sources_digest(model, root=tmp_path)
    monitor.write_text("module ddr_line_monitor; wire changed; endmodule\n")
    assert models.native_sources_digest(model, root=tmp_path) != original


@pytest.mark.parametrize("shared", [False, True])
def test_local_native_cache_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Local builds follow checkout contents, settings and the actual tools."""
    import test_run_cocotb as trc

    cr = CocotbRunner("test_real_program", "frost")
    cr.repository_root_directory = tmp_path
    monkeypatch.setenv("FROST_COCOTB_WORK_DIR", str(tmp_path / "tests"))
    env = {"FROST_COCOTB_LOCAL_CACHE": str(tmp_path / "shared")} if shared else {}
    spec = runner.native_model_spec(env)
    versions = {"verilator": "5.054", spec["cxx"]: "1"}
    monkeypatch.setattr(
        subprocess, "check_output", lambda cmd, **kwargs: versions.get(cmd[0], "1")
    )
    rtl = tmp_path / "hw/rtl/frost.sv"
    bench = tmp_path / "hw/sim/native/main.cpp"
    extra = tmp_path / "tests/probe.sv"
    listed = tmp_path / "tests/probe_backend.sv"
    for path in (rtl, bench, extra, listed):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    manifest = tmp_path / "tests/probes.f"
    manifest.write_text("../../../tests/probe_backend.sv\n")
    spec["verilator_extra_args"] = (
        "-v ../../../tests/probe.sv -f ../../../tests/probes.f"
    )
    builds = []

    def build(spec: dict, directory: Path, *, env: dict) -> tuple[Path, Path]:
        directory.mkdir(parents=True)
        builds.append(directory)
        binary, stamp = directory / "binary", directory / "stamp"
        binary.write_text(str(len(builds)))
        stamp.write_text(str(len(builds)))
        return binary, stamp

    monkeypatch.setattr(trc, "build_native_binary", build)

    def check(count: int) -> Path:
        binary = cr._prepare_local_native_model(spec, env)
        assert len(builds) == count
        assert binary.read_text() == str(count)
        assert (binary.parent / "build-config").read_text() == str(count)
        return binary

    first = check(1)
    env["FROST_RANDOM_START_SEED"] = "runtime-only"
    assert check(1) == first
    rtl.write_text("modified")
    check(2)
    bench.write_text("modified")
    check(3)
    spec["threads"] = 2
    check(4)
    env["CXX_OPT_FAST"] = "-O1"
    check(5)
    versions["verilator"] = "5.055"
    check(6)
    versions[spec["cxx"]] = "2"
    check(7)
    extra.write_text("modified")
    check(8)
    listed.write_text("modified")
    check(9)
    manifest.write_text("")
    check(10)
    check(10)
    # Another process may still be about to execute this path.
    assert first.read_text() == "1"


def test_local_native_cache_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted copy or an edit during compilation cannot publish a hit."""
    import test_run_cocotb as trc

    cr = CocotbRunner("test_real_program", "frost")
    cr.repository_root_directory = tmp_path
    cache = tmp_path / "cache"
    env = {"FROST_COCOTB_LOCAL_CACHE": str(cache)}
    spec = runner.native_model_spec(env)
    rtl = tmp_path / "hw/rtl/frost.sv"
    rtl.parent.mkdir(parents=True)
    rtl.write_text("original")
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "1")
    attempts = 0

    def build(spec: dict, directory: Path, *, env: dict) -> tuple[Path, Path]:
        nonlocal attempts
        attempts += 1
        directory.mkdir(parents=True, exist_ok=True)
        binary = directory / "binary"
        stamp = directory / "stamp"
        binary.write_text(rtl.read_text())
        stamp.write_text("ok")
        if attempts == 2:
            rtl.write_text("edited")
        return binary, stamp

    def interrupt(src: Path, dst: Path) -> None:
        dst.write_text("partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(trc, "build_native_binary", build)
    with monkeypatch.context() as patch:
        patch.setattr(trc.shutil, "copyfile", interrupt)
        with pytest.raises(KeyboardInterrupt):
            cr._prepare_local_native_model(spec, env)
    assert not list(cache.rglob("ready"))
    with pytest.raises(RuntimeError, match="inputs changed"):
        cr._prepare_local_native_model(spec, env)
    assert not list(cache.rglob("ready"))
    assert cr._prepare_local_native_model(spec, env).read_text() == "edited"
    assert attempts == 3


def test_local_native_cache_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes share a completed build without mixing different options."""
    import multiprocessing
    import time

    import test_run_cocotb as trc

    cr = CocotbRunner("test_real_program", "frost")
    cr.repository_root_directory = tmp_path
    cache = tmp_path / "cache"
    ctx = multiprocessing.get_context("fork")
    start = ctx.Barrier(2, timeout=60)
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "1")

    def build(spec: dict, directory: Path, *, env: dict) -> tuple[Path, Path]:
        directory.mkdir(parents=True)
        with (tmp_path / "builds").open("a") as log:
            print(env["CXX_OPT_FAST"], file=log)
        binary, stamp = directory / "binary", directory / "stamp"
        binary.write_text(env["CXX_OPT_FAST"])
        time.sleep(0.1)
        stamp.write_text(env["CXX_OPT_FAST"])
        return binary, stamp

    monkeypatch.setattr(trc, "build_native_binary", build)

    def worker(option: str) -> None:
        env = {"FROST_COCOTB_LOCAL_CACHE": str(cache), "CXX_OPT_FAST": option}
        start.wait()
        path = cr._prepare_local_native_model(runner.native_model_spec(env), env)
        assert path.read_text() == option
        assert (path.parent / "build-config").read_text() == option

    for pair in (("-O1", "-O1"), ("-O2", "-O3")):
        workers = [ctx.Process(target=worker, args=(opt,)) for opt in pair]
        try:
            for process in workers:
                process.start()
            for process in workers:
                process.join(timeout=60)
                assert process.exitcode == 0
        finally:
            for process in workers:
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
    assert sorted((tmp_path / "builds").read_text().splitlines()) == [
        "-O1",
        "-O2",
        "-O3",
    ]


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


@pytest.mark.parametrize(
    "override, native", [("", False), ("-GVECTOR_ADVERTISE=0", True)]
)
def test_plan_and_runner_agree_on_advertised_vector(
    monkeypatch: pytest.MonkeyPatch, override: str, native: bool
) -> None:
    """The profile and a later override determine the same misa.V check."""
    from ci_config import ConfigProfile

    name = "csr_test"
    args = ("-GVECTOR=1", "-GVECTOR_ADVERTISE=1")
    profile = ConfigProfile("vector", "Vector", 1, True, verilator_extra_args=args)
    env = {"FROST_COVERAGE": "0", "FROST_VERILATOR_EXTRA_ARGS": override}
    plan = ci_sim_plan.plan_case_for(name, TEST_REGISTRY[name], env, profile=profile)
    monkeypatch.setenv("FROST_COVERAGE", "0")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", " ".join((*args, override)))
    instance = CocotbRunner.for_test(name)
    try:
        settings = instance.setup_environment()
        assert settings["FROST_EXPECT_MISA_V"] == str(int(not native))
        assert instance.uses_native_benchmark(settings) is native
        assert ("native" in plan) is native
    finally:
        instance.restore_environment()


def test_ci_sim_plan_native_batching_and_zero_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scalar and vector native benchmarks pack into 4 batches and roll back cleanly."""
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8, raising=False)
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.delenv("FROST_NATIVE_CXX", raising=False)
    matrix_on, consumers_on = ci_sim_plan.plan(
        True, ci_sim_plan.push_vectors(), event="push"
    )
    native_bundles = [b for b in matrix_on if any("native" in m for m in b["models"])]
    assert len(matrix_on) == 18
    assert len(native_bundles) == 4
    assert all(
        all("native" in m for m in bundle["models"]) for bundle in native_bundles
    )
    assert sorted(len(b["models"]) for b in native_bundles) == [1, 3, 3, 4]
    shared_on = sum(len(b["models"]) for b in matrix_on)
    local_on = sum(
        len(sel["local"]) for rows in consumers_on.values() for sel in rows.values()
    )
    # The 512-bit matrix tests add two local executor builds and reuse
    # the existing 512-bit vector unit model. The tag-clear bench and four tag
    # controller configurations build locally in both modes. The directed trap
    # bench builds its own model with a controllable prediction.
    assert shared_on == 66
    assert local_on == 616

    # All 15 Vector strings shards share one 3-model vector native artifact;
    # CSR ordering DDR uses one 4-thread vector native artifact while BRAM stays cocotb;
    # the 5 calibrated vector shards share one 3-model RANDOM_START=0 vector artifact.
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

    calibrated_vec_shards = (
        "bram/Real Programs (Vector programs, utilization)",
        "bram/Real Programs (Vector programs, scalar comparisons)",
        "bram/Real Programs (Vector programs, FP software shapes VLEN128)",
        "bram/Real Programs (Vector programs, FP software shapes VLEN256)",
        "bram/Real Programs (Vector programs, FP software shapes VLEN512)",
    )
    cal_artifacts = {
        tuple(consumers_on["test-verilator"][label]["artifacts"])
        for label in calibrated_vec_shards
    }
    assert len(cal_artifacts) == 1
    assert len(next(iter(cal_artifacts))) == 1
    assert cal_artifacts != vec_string_artifacts
    for label in calibrated_vec_shards:
        sel = consumers_on["test-verilator"][label]
        assert sel["shared"] and all(k.startswith("native-") for k in sel["shared"])
        assert not sel["local"]

    for tier in ("bram", "ddr"):
        cm = consumers_on["test-verilator"][f"{tier}/Real Programs (CoreMark)"]
        assert cm["shared"]
        assert not any(k.startswith("native-") for k in cm["shared"] + cm["local"])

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
    assert len(matrix_off) == 16
    assert sum(len(b["models"]) for b in matrix_off) == 61
    assert (
        sum(
            len(sel["local"])
            for rows in consumers_off.values()
            for sel in rows.values()
        )
        == 618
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
    monkeypatch.setattr(sweep, "__file__", str(tmp_path / "random_start_sweep.py"))
    plan_file = tmp_path / "startup_sweep" / "plan.json"
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_RANDOM_START", "1")
    monkeypatch.setenv("FROST_STARTUP_SWEEP", "1")
    monkeypatch.setenv("FROST_STARTUP_SEED_BASE", "unit-test-base")
    monkeypatch.delenv("FROST_STARTUP_SEEDS", raising=False)
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)

    # Pure-native job: 1 native build with controls -> 72 >= 69 samples.
    sweep.plan_startup_sweeps(["cbo_zero_bench"], parallel_workers=1)
    pure_plan = json.loads(plan_file.read_text())
    assert pure_plan["builds"] == 1
    assert pure_plan["control_builds"] == 1
    assert pure_plan["count"] == 72

    # Hybrid Memory and cache benchmarks: 1 cocotb + 2 native DDR profiles -> 69.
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
    assert hybrid_plan["builds"] == 3
    assert hybrid_plan["control_builds"] == 3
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
    assert vec_string_plan["control_builds"] == 3
    assert vec_string_plan["count"] == 21

    # Pure-native CSR ordering DDR (cov=0): 1 native vector build -> 65 >= 62.
    monkeypatch.setenv("FROST_COVERAGE", "0")
    sweep.plan_startup_sweeps(["vec_csr_order_test_v256"], parallel_workers=1)
    csr_ddr_plan = json.loads(plan_file.read_text())
    assert csr_ddr_plan["builds"] == 1
    assert csr_ddr_plan["control_builds"] == 1
    assert csr_ddr_plan["count"] == 65

    # Unpinned hybrid shard preserves exact baseline cocotb sample count (69).
    monkeypatch.delenv("FROST_STARTUP_SEEDS", raising=False)
    sweep.plan_startup_sweeps(
        ["amo_irq_torture_sim", "tick_torture_sim"], parallel_workers=2
    )
    amo_hybrid_plan = json.loads(plan_file.read_text())
    assert amo_hybrid_plan["builds"] == 2
    assert amo_hybrid_plan["control_builds"] == 2
    assert amo_hybrid_plan["count"] == 69

    # Calibrated RANDOM_START=0 shards produce no startup sweep plan.
    plan_file.unlink(missing_ok=True)
    sweep.plan_startup_sweeps(
        ["vec_perf_bench_v128", "vec_util_matrix"], parallel_workers=1
    )
    assert not plan_file.exists()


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

    mem_dir = tmp_path / "mem"
    runner.write_startup_smoke_images(mem_dir)
    profile = ddr_timing.Profile.resolve({"FROST_DDR_MODEL_SEED": "vec-seed"}, "frost")
    spec = runner.native_model_spec(
        {
            "FROST_VERILATOR_THREADS": "1",
            "FROST_VERILATOR_EXTRA_ARGS": "-GVECTOR=1 -GVLEN=256",
        }
    )

    good_bin = _make_summary_fake_binary(
        tmp_path / "frost-native-good", good_uart, threads=1
    )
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
    bad_bin = _make_summary_fake_binary(
        tmp_path / "frost-native-bad", bad_uart, threads=1
    )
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

    # Both boots report success. A valid second signature cannot excuse the first.
    for first in (good_uart, bad_uart):
        binary = _make_summary_fake_binary(
            tmp_path / "two-boots", good_uart, threads=1, first_boot=first
        )
        with (
            pytest.raises(ValueError, match="aligned_copy expected")
            if first == bad_uart
            else nullcontext()
        ):
            runner.run_native_benchmark(
                binary,
                test_name="vec_string_aligned_copy_v256",
                app_name="vec_string_sweep",
                mem_dir=mem_dir,
                spec=spec,
                ddr_profile=profile,
                env={"FROST_STRING_SHARD": "aligned_copy"},
                runs=2,
                work_dir=tmp_path / "two",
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
            == f"-GVECTOR=1 -GVLEN={expected_vlen} {RVY_DEFAULT}"
        )
    assert dispatched[0]["env"]["FROST_STRING_SHARD"] == "aligned_copy"


def _make_summary_fake_binary(
    path: Path,
    uart_text: str,
    *,
    verdict_check_cycles: int = 0,
    threads: int = 4,
    coremark_ticks: int | None = None,
    first_boot: str | None = None,
) -> Path:
    drain = 0 if verdict_check_cycles else 10_000
    return _make_fake_binary(
        path,
        f"""\
import json, sys
from pathlib import Path
args = sys.argv[1:]
def flag_val(flag):
    return args[args.index(flag) + 1]
uart = {uart_text!r}.encode("latin-1")
first = {first_boot!r}
capture = uart if first is None else first.encode("latin-1") + uart
Path(flag_val("--uart-out")).write_bytes(capture)
summary = {{
    "stop_reason": "marker",
    "reset_cycles": 20,
    "verdict_check_cycles": {verdict_check_cycles},
    "cycles": {10000 + drain},
    "advanced_cycles": {10000 + drain},
    "marker_cycle": 10000,
    "drain_cycles": {drain},
    "uart_bytes": len(capture),
    "coremark_ticks": {coremark_ticks!r},
    "wall_seconds": 0.01,
    "cycles_per_second": 1000000.0,
    "threads": {threads},
    "assertions_compiled": True,
    "assertions_armed": True,
    "unchecked_prefix": False,
    "passed": True,
    "failed": False,
    "runs_requested": 1,
    "runs_completed": 1,
    "total_cycles": {10000 + drain},
    "boots": [{{
        "run": 1,
        "cycles": {10000 + drain},
        "marker_cycle": 10000,
        "verdict_check_cycles": {verdict_check_cycles},
        "uart_bytes": len(uart),
        "passed": True,
    }}],
}}
if first is not None:
    summary["runs_requested"] = summary["runs_completed"] = 2
    summary["total_cycles"] *= 2
    summary["boots"].insert(0, dict(summary["boots"][0], uart_bytes=len(first)))
    summary["boots"][1]["run"] = 2
Path(flag_val("--summary-json")).write_text(json.dumps(summary), encoding="utf-8")
""",
    )


def _util_matrix_lines(fp_lanes: int, vlen: int = 256, mul_lanes: int = 8) -> list[str]:
    import vector_pmu

    util_lines: list[str] = []
    for name, case in vector_pmu.cases(
        vlen, fp_lanes=fp_lanes, mul_lanes=mul_lanes
    ).items():
        trips = case.sim_trips(vlen)
        per_trip = case.repeat * case.beats
        beats = trips * per_trip
        cycles = max(beats, (beats + case.divisor - 1) // case.divisor)
        active = cycles
        capacity = cycles * case.divisor
        bp = (10000 * beats + capacity // 2) // capacity
        pct = f"{bp // 100}.{bp % 100:02d}"
        bar, status = ("80", "PASS") if case.tier == "A1" else ("0", "INFO")
        stalls = [0, 0, 0, 0, 0, 0]
        if name == "vle32_m8_warm":
            stalls[4] = 5
        elif name == "int_chain_e32_m1":
            stalls[1] = 5
        elif name == "vdiv_e32":
            stalls[5] = 5
        reason = (
            vector_pmu.REASONS[stalls.index(max(stalls))] if any(stalls) else "none"
        )
        memory = [0, 0, 0, 0, 2 if name == "dot4_ld_m2" else 0, 3]
        util_lines.append(f"DELTA,{cycles - 1},{active - 1},{beats - per_trip}")
        util_lines.append(f"B,{cycles},{active}," + ",".join(map(str, stalls)))
        util_lines.append(f"C,{cycles},100," + ",".join(map(str, memory)))
        util_lines.append(
            f"VECUTIL_CSV,{name},{case.tier},B0,{trips},{cycles},{active},{beats},"
            f"{pct},{bar},{reason},{status}"
        )
    return util_lines


def test_native_utilization_fp_lanes() -> None:
    """Use the build's lane count when checking the program's reported beats."""
    env = {"FROST_VECTOR_FP_LANES": "2"}
    runner._validate_native_uart(
        test_name="vec_util_matrix",
        app_name="vec_util_matrix",
        uart_text="\r\n".join(_util_matrix_lines(2)) + "\r\n<<PASS>>\r\n",
        env=env,
    )
    with pytest.raises(AssertionError, match="fp16_fma_m8"):
        runner._validate_native_uart(
            test_name="vec_util_matrix",
            app_name="vec_util_matrix",
            uart_text="\r\n".join(_util_matrix_lines(4)) + "\r\n<<PASS>>\r\n",
            env=env,
        )


@pytest.mark.parametrize("mul_lanes", (4, 8))
def test_native_utilization_mul_lanes(mul_lanes: int) -> None:
    """Reject the other multiplier geometry at VLEN 512."""
    env = {"VLEN": "512", "FROST_VEC_MUL_LANES": str(mul_lanes)}

    def validate(lanes: int) -> None:
        lines = _util_matrix_lines(4, 512, lanes)
        runner._validate_native_uart(
            test_name="vec_util_matrix",
            app_name="vec_util_matrix",
            uart_text="\r\n".join(lines) + "\r\n<<PASS>>\r\n",
            env=env,
        )

    validate(mul_lanes)
    with pytest.raises(AssertionError, match="int_mul_e8_m4"):
        validate(12 - mul_lanes)


def test_run_native_benchmark_validates_calibrated_vector_and_coremark_uart(
    tmp_path: Path,
) -> None:
    """Every new pure-UART validator passes valid transcripts and fails closed on corruption."""
    import vector_perf
    import vector_perf_shapes

    mem_dir = tmp_path / "mem"
    runner.write_startup_smoke_images(mem_dir)
    cal_profile = ddr_timing.Profile.resolve(
        {"FROST_DDR_STRESS": "0", "FROST_DDR_MAX_STALL": "0"}, "frost"
    )
    cal_spec = runner.native_model_spec(
        {
            "FROST_VERILATOR_THREADS": "4",
            "FROST_RANDOM_START": "0",
            "FROST_VERILATOR_EXTRA_ARGS": "-GVECTOR=1 -GVLEN=128",
        }
    )

    # 1. vec_perf_bench (vector_perf.check_output)
    base_perf = vector_perf.read_baseline(
        (vector_perf.ROOT / vector_perf.BASELINE).read_text()
    )
    crossovers = vector_perf.read_baseline(
        (vector_perf.ROOT / vector_perf.ADDED_BASELINE).read_text(),
        schema_version=vector_perf.ADDED_SCHEMA,
    )
    exceptions = vector_perf.read_exceptions(
        (vector_perf.ROOT / vector_perf.KNOWN_SLOWER).read_text(), base_perf
    )
    roster = vector_perf.combine_rosters(base_perf, crossovers)
    variants = vector_perf.read_variants(
        (vector_perf.ROOT / vector_perf.VARIANTS).read_text()
    )
    perf_lines: list[str] = []
    ident = 0
    for pair, counts in [(p, c) for p, c in roster.items() if p[1] == 128]:
        ident += 1
        scalar = counts.scalar
        vector = scalar + 10 if pair in exceptions else max(1, scalar - 10)
        milli = (vector * 1000 + scalar // 2) // scalar
        perf_lines.append(
            f"PAIR {pair[0]} vlen=128 scalar={scalar} vector={vector} "
            f"ratio={milli // 1000}.{milli % 1000:03d} id={ident} OK"
        )
    for var_name in sorted(variants):
        ident += 1
        perf_lines.append(
            f"VARIANT {var_name} vlen=128 scalar=100 vector=80 ratio=0.800 id={ident} OK"
        )
    good_perf_uart = "\r\n".join(perf_lines) + "\r\n<<PASS>>\r\n"
    winner_line = next(
        line
        for line in perf_lines
        if (line.split()[1], 128) in roster and (line.split()[1], 128) not in exceptions
    )
    # Build an exact regressed winner line with valid ratio math.
    w_parts = winner_line.split()
    w_name = w_parts[1]
    w_scalar = int(w_parts[3].split("=")[1])
    w_reg_vec = w_scalar + 5
    w_milli = (w_reg_vec * 1000 + w_scalar // 2) // w_scalar
    regressed_line = (
        f"PAIR {w_name} vlen=128 scalar={w_scalar} vector={w_reg_vec} "
        f"ratio={w_milli // 1000}.{w_milli % 1000:03d} {w_parts[6]} OK"
    )
    bad_perf_uart = good_perf_uart.replace(winner_line, regressed_line)

    good_perf_bin = _make_summary_fake_binary(tmp_path / "perf-ok", good_perf_uart)
    proc = runner.run_native_benchmark(
        good_perf_bin,
        test_name="vec_perf_bench_v128",
        app_name="vec_perf_bench",
        mem_dir=mem_dir,
        spec=cal_spec,
        ddr_profile=cal_profile,
        env={"VLEN": "128", "FROST_RANDOM_START": "0", "COCOTB_MAX_CYCLES": "4164061"},
        runs=1,
        work_dir=tmp_path / "work_perf_ok",
    )
    assert proc.returncode == 0

    bad_perf_bin = _make_summary_fake_binary(tmp_path / "perf-bad", bad_perf_uart)
    with pytest.raises(ValueError, match="vector/scalar ratchet failed"):
        runner.run_native_benchmark(
            bad_perf_bin,
            test_name="vec_perf_bench_v128",
            app_name="vec_perf_bench",
            mem_dir=mem_dir,
            spec=cal_spec,
            ddr_profile=cal_profile,
            env={
                "VLEN": "128",
                "FROST_RANDOM_START": "0",
                "COCOTB_MAX_CYCLES": "4164061",
            },
            runs=1,
            work_dir=tmp_path / "work_perf_bad",
        )

    # 2. vec_perf_bench_shapes (vector_perf_shapes.check_shapes_output)
    shapes_map = vector_perf_shapes.read_shapes(
        (vector_perf.ROOT / vector_perf_shapes.SHAPES).read_text(), base_perf
    )
    shape_lines: list[str] = []
    for ident, (pair, shape) in enumerate(
        [(p, s) for p, s in shapes_map.items() if p[1] == 128], 1
    ):
        scalar = shape.counts.scalar
        vector = max(1, scalar - 5)
        milli = (vector * 1000 + scalar // 2) // scalar
        shape_lines.append(
            f"PAIR {pair[0]} vlen=128 scalar={scalar} vector={vector} "
            f"ratio={milli // 1000}.{milli % 1000:03d} id={ident} OK"
        )
    good_shapes_uart = "\r\n".join(shape_lines) + "\r\n<<PASS>>\r\n"
    s0_parts = shape_lines[0].split()
    s0_scalar = int(s0_parts[3].split("=")[1])
    s0_bad_vec = s0_scalar + 5
    s0_milli = (s0_bad_vec * 1000 + s0_scalar // 2) // s0_scalar
    bad_shapes_uart = good_shapes_uart.replace(
        shape_lines[0],
        f"PAIR {s0_parts[1]} vlen=128 scalar={s0_scalar} vector={s0_bad_vec} "
        f"ratio={s0_milli // 1000}.{s0_milli % 1000:03d} {s0_parts[6]} OK",
    )
    good_shapes_bin = _make_summary_fake_binary(
        tmp_path / "shapes-ok", good_shapes_uart
    )
    proc = runner.run_native_benchmark(
        good_shapes_bin,
        test_name="vec_perf_bench_shapes_v128",
        app_name="vec_perf_bench_shapes",
        mem_dir=mem_dir,
        spec=cal_spec,
        ddr_profile=cal_profile,
        env={"VLEN": "128", "FROST_RANDOM_START": "0", "COCOTB_MAX_CYCLES": "12000000"},
        runs=1,
        work_dir=tmp_path / "work_shapes_ok",
    )
    assert proc.returncode == 0

    bad_shapes_bin = _make_summary_fake_binary(tmp_path / "shapes-bad", bad_shapes_uart)
    with pytest.raises(ValueError, match="vector/scalar ratchet failed"):
        runner.run_native_benchmark(
            bad_shapes_bin,
            test_name="vec_perf_bench_shapes_v128",
            app_name="vec_perf_bench_shapes",
            mem_dir=mem_dir,
            spec=cal_spec,
            ddr_profile=cal_profile,
            env={
                "VLEN": "128",
                "FROST_RANDOM_START": "0",
                "COCOTB_MAX_CYCLES": "12000000",
            },
            runs=1,
            work_dir=tmp_path / "work_shapes_bad",
        )

    # 3. vec_util_matrix (vector_pmu.check_output)
    util_lines = _util_matrix_lines(4)
    good_util_uart = "\r\n".join(util_lines) + "\r\n<<PASS>>\r\n"
    bad_util_uart = "\r\n".join(util_lines[:-4]) + "\r\n<<PASS>>\r\n"
    util_spec = runner.native_model_spec(
        {
            "FROST_VERILATOR_THREADS": "4",
            "FROST_RANDOM_START": "0",
            "FROST_VERILATOR_EXTRA_ARGS": "-GVECTOR=1 -GVLEN=256",
        }
    )
    good_util_bin = _make_summary_fake_binary(tmp_path / "util-ok", good_util_uart)
    proc = runner.run_native_benchmark(
        good_util_bin,
        test_name="vec_util_matrix",
        app_name="vec_util_matrix",
        mem_dir=mem_dir,
        spec=util_spec,
        ddr_profile=cal_profile,
        env={"VLEN": "256", "FROST_RANDOM_START": "0", "COCOTB_MAX_CYCLES": "6600000"},
        runs=1,
        work_dir=tmp_path / "work_util_ok",
    )
    assert proc.returncode == 0

    bad_util_bin = _make_summary_fake_binary(tmp_path / "util-bad", bad_util_uart)
    with pytest.raises(AssertionError):
        runner.run_native_benchmark(
            bad_util_bin,
            test_name="vec_util_matrix",
            app_name="vec_util_matrix",
            mem_dir=mem_dir,
            spec=util_spec,
            ddr_profile=cal_profile,
            env={
                "VLEN": "256",
                "FROST_RANDOM_START": "0",
                "COCOTB_MAX_CYCLES": "6600000",
            },
            runs=1,
            work_dir=tmp_path / "work_util_bad",
        )

    # 4. coremark (COREMARK_CHECK_CYCLES=512 + parse_coremark_simulation_reports)
    good_cm_uart = (
        "\r\nBaremetal Coremark 1 iterations, assuming 10000 Hz FPGA clock.\r\n"
        "2K performance run parameters for coremark.\r\n"
        "CoreMark Size    : 666\r\n"
        "Total ticks      : 5000\r\n"
        "Total 64-bit ticks : 5000\r\n"
        "Total time (secs): 0\r\n"
        "Iterations       : 1\r\n"
        "Compiler version : GCC14.3.0\r\n"
        "Compiler flags   : -O3\r\n"
        "Memory location  : STACK\r\n"
        "seedcrc          : 0xe9f5\r\n"
        "[0]crclist       : 0xe714\r\n"
        "[0]crcmatrix     : 0x1fd7\r\n"
        "[0]crcstate      : 0x8e3a\r\n"
        "[0]crcfinal      : 0xe714\r\n"
        "Correct operation validated. See README.md for run and reporting rules.\r\n"
        "<<PASS>>\r\n"
    )
    bad_cm_uart = good_cm_uart.replace("0xe714", "0x0000", 1)
    cm_spec = runner.native_model_spec({"FROST_VERILATOR_THREADS": "1"})
    good_cm_bin = _make_summary_fake_binary(
        tmp_path / "cm-ok",
        good_cm_uart,
        verdict_check_cycles=native_result.COREMARK_CHECK_CYCLES,
        threads=1,
        coremark_ticks=5000,
    )
    proc = runner.run_native_benchmark(
        good_cm_bin,
        test_name="coremark",
        app_name="coremark",
        mem_dir=mem_dir,
        spec=cm_spec,
        ddr_profile=cal_profile,
        env={"FROST_RANDOM_START_SEED": "cm-seed"},
        runs=1,
        work_dir=tmp_path / "work_cm_ok",
    )
    assert proc.returncode == 0

    bad_cm_bin = _make_summary_fake_binary(
        tmp_path / "cm-bad",
        bad_cm_uart,
        verdict_check_cycles=native_result.COREMARK_CHECK_CYCLES,
        threads=1,
        coremark_ticks=5000,
    )
    with pytest.raises(ValueError, match="unexpected CoreMark CRCs"):
        runner.run_native_benchmark(
            bad_cm_bin,
            test_name="coremark",
            app_name="coremark",
            mem_dir=mem_dir,
            spec=cm_spec,
            ddr_profile=cal_profile,
            env={"FROST_RANDOM_START_SEED": "cm-seed"},
            runs=1,
            work_dir=tmp_path / "work_cm_bad",
        )


def test_cocotb_runner_calibrated_native_skips_startup_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calibrated RANDOM_START=0 native tests never invoke check_built_native_model."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_bin = tmp_path / "frost-native"
    fake_bin.write_bytes(b"bin")

    monkeypatch.setenv("FROST_COCOTB_WORK_DIR", str(work_dir))
    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_RANDOM_START", "1")
    monkeypatch.setenv("FROST_STARTUP_SWEEP", "1")
    monkeypatch.setenv("FROST_COVERAGE", "0")
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)

    import test_run_cocotb as trc

    dispatched: list[dict[str, Any]] = []
    monkeypatch.setattr(trc, "record_run", lambda env: None)

    def fake_run_native(binary: Path, **kw: Any) -> subprocess.CompletedProcess[str]:
        dispatched.append(kw)
        return subprocess.CompletedProcess([str(binary)], 0, stdout="", stderr="")

    monkeypatch.setattr(trc, "run_native_benchmark", fake_run_native)
    monkeypatch.setattr(
        sweep,
        "check_built_native_model",
        lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("calibrated RANDOM_START=0 must not run startup smoke")
        ),
    )

    cr = CocotbRunner.for_test("vec_util_matrix")
    cr.skip_app_compile = True
    monkeypatch.setattr(cr, "_prepare_local_native_model", lambda spec, env: fake_bin)
    res = cr.run_simulation(check=True, capture_output=True)
    assert res.returncode == 0
    assert len(dispatched) == 1
    assert dispatched[0]["spec"]["random_start"] == 0
    assert dispatched[0]["runs"] == 1


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "bridge passed",
        "nic_reset diagnostic",
        "bridge unarmed",
        "withheld armed",
        "withheld missing",
        "withheld error",
        "timeout",
    ],
)
def test_native_smoke_requires_both_assertions_and_the_reverse_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A positive seed alone cannot certify the model or excuse a wrong failure."""
    binary = tmp_path / "native"
    binary.touch()

    def simulate(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "+DDR_MODEL_LATENCY=77" in cmd and "+verilator+seed+91" in cmd
        control = (
            cmd[cmd.index("--startup-control") + 1]
            if "--startup-control" in cmd
            else ""
        )
        withheld = control == "bridge-withheld"
        failed = control in sweep.ASSERTION_CONTROLS
        transcript = "STARTUP_SMOKE_PASS"
        armed = not withheld
        if failed:
            if fault == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            transcript = f"STARTUP_ASSERTION_CONTROL {control} armed\n%Error: {sweep.ASSERTION_CONTROLS[control]}"
            if control == "bridge":
                failed = fault != "bridge passed"
                armed = fault != "bridge unarmed"
            elif fault == "nic_reset diagnostic":
                transcript = transcript.replace(
                    sweep.ASSERTION_CONTROLS[control], "other error"
                )
        if withheld:
            armed = fault == "withheld armed"
            if fault != "withheld missing":
                transcript = (
                    "STARTUP_ASSERTION_CONTROL bridge-withheld withheld\nSTARTUP_WITHHELD_ASSERTIONS_PASS\n"
                    + transcript
                )
            if fault == "withheld error":
                transcript += "\n%Error"
        summary = dict(
            stop_reason="hdl_error" if failed else "startup_smoke",
            passed=not failed,
            failed=failed,
            assertions_armed=armed,
            assertions_compiled=True,
            cycles=RESET_CYCLES + STARTUP_SMOKE_CYCLES,
            reset_synchronized=0,
            total_retired=2,
            retired_pcs=[0, 0],
        )
        Path(cmd[cmd.index("--summary-json") + 1]).write_text(json.dumps(summary))
        return subprocess.CompletedProcess(cmd, int(failed), transcript)

    monkeypatch.setattr(subprocess, "run", simulate)
    ok, report = runner.run_native_startup_smoke(
        binary,
        {},
        tmp_path / "smoke",
        seeds=[91],
        threads=1,
        ddr_plusargs=["+DDR_MODEL_LATENCY=77"],
        budget_seconds=30,
    )
    assert ok is (not fault)
    assert report["seeds"][0]["passed"]
    assert len(report["controls"]) == 2 and len(report["withheld_controls"]) == 1


def test_native_runner_rejects_short_drain_and_late_failure(tmp_path: Path) -> None:
    """A successful exit must also cover the complete UART observation window."""
    for name, uart, check, reason in (
        ("short", "<<PASS>>", 32, "unexpected drain_cycles"),
        ("failure", "<<PASS>>\r\n<<FAIL>>", 0, "UART contained"),
    ):
        binary = _make_summary_fake_binary(
            tmp_path / name, uart, verdict_check_cycles=check
        )
        with pytest.raises(AssertionError, match=reason):
            runner.run_native_benchmark(
                binary,
                test_name="cbo_zero_test",
                app_name="cbo_zero_test",
                mem_dir=tmp_path,
                spec=runner.native_model_spec({}),
                ddr_profile=ddr_timing.Profile.resolve({}, "frost"),
                env={},
                runs=1,
                work_dir=tmp_path,
            )
