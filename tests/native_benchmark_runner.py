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

"""Run audited coverage-off scalar and vector benchmarks via prebuilt frost-native binaries."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import random
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any

import ci_reuse
from ci_sim_models import (
    IMAGE_DEFAULT_SIM_CXX,
    ddr_timing_args,
    effective_verilator_threads,
    model_cache_key,
    normalize_simulation_compiler,
    ordered_parameters,
)
from native_result import (
    COREMARK_CHECK_CYCLES,
    RESET_CYCLES,
    STARTUP_SMOKE_CYCLES,
    check_completion,
    read_summary,
)
from real_program_limits import real_program_cycle_limit
from sim_rvy import resolve_rvy_args, rvy_enabled

ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = ROOT / "hw" / "sim" / "native"
# Match the post-PASS UART and assertion window in test_real_program.py.
UART_DRAIN_CYCLES = 10_000

sys.path.insert(0, str(ROOT / "verif"))
try:
    import ddr_timing
finally:
    sys.path.pop(0)

# Scalar coverage-off programs use the UART verdict and RTL checks.
# CoreMark uses cocotb in both tiers, including coverage-off runs.
NATIVE_SCALAR_TESTS: frozenset[str] = frozenset(
    {
        "ad_fault_test",
        "alulat_probe",
        "aplic_test",
        "asid_test",
        "bpred_probe",
        "bpred_trap_pair_test",
        "btb_mode_alias_test",
        "c_ext_test",
        "cbo_zero_bench",
        "cbo_zero_test",
        "cbo_zero_test_assert",
        "cf_ext_test",
        "clint_test",
        "coremark_pro_cjpeg",
        "coremark_pro_core",
        "coremark_pro_linear_alg",
        "coremark_pro_loops",
        "coremark_pro_nnet",
        "coremark_pro_parser",
        "coremark_pro_radix2",
        "coremark_pro_sha",
        "coremark_pro_zip",
        "csr_test",
        "ddr_atomic_test",
        "ddr_exec_test",
        "ddr_heap_test",
        "ddr_smc_test",
        "ddr_test",
        "fencei_bench",
        "fencei_jit_bench",
        "fetch_align_probe",
        "fetch_lead_repro",
        "fetch_stall_repro",
        "fp_dyn_rm_test",
        "fplat_probe",
        "fpu_test",
        "freertos_demo",
        "hpm_perf_event_off_test",
        "imsic_aplic_coexist_test",
        "imsic_collision_test",
        "imsic_csr_test",
        "imsic_msi_test",
        "irq_mie_window",
        "irq_take_latency",
        "isa_test",
        "itlb_test",
        "jal_target_seam",
        "l1i_set_test",
        "ldlat_probe",
        "linux_irq_active_ddr_test",
        "linux_irq_ddr_test",
        "linux_irq_find_next_slot_test",
        "lq_stale_slot_probe",
        "memory_test",
        "misaligned_test",
        "mret_timer_resume_test",
        "node_reuse_test",
        "packet_parser",
        "pd_itt_slot2",
        "perf_off_test",
        "ras_test",
        "rv64_amo_test",
        "rv64_smoke",
        "slot2_fault_test",
        "slot2_tage_bench",
        "smc_fencei_test",
        "smc_predict_test",
        "smc_stale_test",
        "smc_torture",
        "smode_test",
        "spanning_test",
        "sprintf_test",
        "sscofpmf_test",
        "ssstateen_test",
        "sstc_test",
        "sstvala_test",
        "store_fill_bench",
        "strings_test",
        "sum_toggle_test",
        "svinval_test",
        "svnapot_test",
        "svnapot_test_assert",
        "svpbmt_test",
        "svpbmt_test_assert",
        "tick_torture_sim",
        "timer_replay_test",
        "tomasulo_test",
        "umode_test",
        "vec_state_test",
        "vm_test",
        "wfi_drain_mepc_test",
        "wfi_lost_tick",
        "wfi_mepc_test",
        "window_skip_repro",
        "writecount_probe",
        "zawrs_test",
        "zicbop_test",
        "zihpm_test",
    }
)

# Audited random-start vector coverage-off tests with no cocotb-only watchers or
# custom testbench drivers. vec_string_sweep shards also validate UART
# output through check_string_shard().
NATIVE_VECTOR_TESTS: frozenset[str] = frozenset(
    {
        "vec_alloc_fault_test_v256",
        "vec_arith_test_v256",
        "vec_crypto_exec_test_v128",
        "vec_crypto_exec_test_v256",
        "vec_csr_order_test_v256",
        "vec_ff_test_v256",
        "vec_fp_test_v256",
        "vec_index_test_v256",
        "vec_integer_test_v256",
        "vec_mem_test_v256",
        "vec_segment_test_v256",
        "vec_source_eew_test_v256",
        "vec_stride_test_v256",
        "vec_uncached_test_v256",
        "vec_vstart_irq_test_v256",
        "vec_vstart_reload_test_v256",
        "vec_vtype_handoff_test_v256",
    }
)

# Audited calibrated (RANDOM_START=0) vector coverage-off benchmarks with zero
# cocotb watchers; UART output is validated through vector_perf, vector_pmu,
# and vector_perf_shapes.
NATIVE_CALIBRATED_VECTOR_TESTS: frozenset[str] = frozenset(
    {
        "vec_perf_bench_shapes_v128",
        "vec_perf_bench_shapes_v256",
        "vec_perf_bench_shapes_v512",
        "vec_perf_bench_v128",
        "vec_perf_bench_v256",
        "vec_perf_bench_v512",
        "vec_util_matrix",
    }
)
NATIVE_VECTOR_STRING_PREFIX = "vec_string_"
NATIVE_VECTOR_STRING_APP = "vec_string_sweep"
NATIVE_COREMARK_APP = "coremark"

DEFAULT_SIM_MEM_SIZE_BYTES = 262144
DEFAULT_ENABLE_CACHED_TIER = 1
DEFAULT_DDR_MODEL_BYTES = 67108864
DEFAULT_SIM_FAST_MAINT = 1
DEFAULT_MEMORY_LINK_STAGES = 0
DEFAULT_MISALIGNED_HW = 1

_ASCII_WHITESPACE = " \t\n\r\v\f"
_INT_PARAM_RE = re.compile(r"^(?:0|[1-9][0-9]*|0[xX][0-9a-fA-F]+)\Z")
_NO_ASSERT_TOKENS = frozenset({"--no-assert", "--noassert", "-UFROST_SIM_ASSERTIONS"})
_STARTUP_SMOKE_SW_MEM = "@00000000\n0000006F\n"
_STARTUP_SMOKE_SW64_MEM = "@00000000\n000000000000006F\n"
_STARTUP_SMOKE_SW_DDR_MEM = "00000000\n"

# Strip ambient compiler, DDR timing, and random-start runtime variables before
# invoking hw/sim/native/Makefile so builds stay isolated and deterministic.
ISOLATED_NATIVE_BUILD_ENV_VARS: frozenset[str] = frozenset(
    {
        "CXX",
        "THREADS",
        "ASSERTIONS",
        "SAVABLE",
        "RANDOM_START",
        "RUNTIME_DDR",
        "PORTABLE",
        "STATIC_RUNTIME",
        "SIM_MEM_SIZE_BYTES",
        "ENABLE_CACHED_TIER",
        "DDR_MODEL_BYTES",
        "DDR_MODEL_LATENCY",
        "DDR_MODEL_LATENCY_JITTER",
        "DDR_MODEL_REORDER",
        "DDR_MODEL_STRESS",
        "DDR_MODEL_MAX_STALL",
        "DDR_MODEL_WATCHDOG",
        "DDR_MODEL_SEED_RD",
        "DDR_MODEL_SEED_WR",
        "DDR_MODEL_SEED_AR",
        "DDR_MODEL_SEED_AW",
        "DDR_MODEL_SEED_W",
        "SIM_FAST_MAINT",
        "MEMORY_LINK_STAGES",
        "MISALIGNED_HW",
        "FROST_DDR_PROFILE",
        "FROST_DDR_PROFILE_ARGS",
        "FROST_DDR_TIMING_ARGS",
        "FROST_DDR_MODEL_SEED",
        "FROST_RANDOM_START",
        "FROST_RANDOM_START_SEED",
        "FROST_RANDOM_START_VERILATOR_SEED",
        "FROST_RVY",
        "FROST_VERILATOR_EXTRA_ARGS",
        "EXTRA_RUN_ARGS",
    }
)

NATIVE_COMPILER_ENV_VARS: tuple[str, ...] = (
    "CXX_OPT_FAST",
    "CXX_OPT_SLOW",
    "CXX_OPT_GLOBAL",
    "NATIVE_LDFLAGS",
)


def native_benchmark_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True unless FROST_NATIVE_BENCHMARKS is explicitly set to 0."""
    env_map = os.environ if env is None else env
    return env_map.get("FROST_NATIVE_BENCHMARKS", "1").strip() != "0"


_BLOCKING_ONE_ENV_VARS: tuple[str, ...] = (
    "FROST_MIDRESET",
    "FROST_WEDGE_MONITOR",
    "FROST_CMO_DDR_CHECK",
    "FROST_CAPTURE_SERVICE_CHECK",
    "FROST_IRQ_PRECISION_CHECK",
    "FROST_IRQ_PRECISION_STRICT",
    "FROST_IRQ_LOW_RA_ASSERT",
    "FROST_CHECKPOINT_TRACE",
    "FROST_CONTROL_FLOW_RETIRE_ONLY",
    "FROST_VEC_IRQ_LATENCY",
    "FROST_UART_LINE_CHECK",
    "FROST_EXPECT_PERF_COUNTERS",
    "FROST_EXPECT_MISA_V",
    "FROST_TEST_FATAL_STOP_IRQ",
    "FROST_PRIV_STATE",
    "FROST_RVA23_COUNTER_TRAPS",
    "FROST_COREMARK_CF_DEBUG",
    "FROST_COREMARK_IF_CHECK",
)

_BLOCKING_NONEMPTY_ENV_VARS: tuple[str, ...] = (
    "FROST_NATIVE_CAPTURE",
    "FROST_CALIBRATION_TRACE_PATH",
    "FROST_FULL_LINE_WATCH",
    "FROST_HANG_PROBE",
    "FROST_CPU_PERIOD_PS",
    "FROST_CPU_PHASE_PS",
    "COCOTB_PLUSARGS",
    "COCOTB_TEST_FILTER",
    "COCOTB_TESTCASE",
    "FROST_VEC_PERF_TRACE",
    "FROST_VEC_FP_PROFILE",
    "FROST_PTW_COHERENCE_TRACE",
    "FROST_MMU_REACH_TRACE",
    "FROST_CONTROL_FLOW_TRACE_RANGES",
    "FROST_TARGET_PC_TRACE",
    "FROST_DDR_WATCH_LO",
    "FROST_DDR_WATCH_HI",
    "FROST_L0_WATCH_LO",
    "FROST_L0_WATCH_HI",
    "FROST_BP_COUNT",
    "FROST_BP_TRACE_LO",
    "FROST_BP_TRACE_HI",
    "FROST_BP_TRACE_SKIP",
    "FROST_BP_TRACE_CYCLES",
    "FROST_COREMARK_RETIRE_TRACE_PATH",
    "FROST_CRYPTO_IRQ_GRANT",
    "FROST_RVA23_SUITE",
    "FROST_ACCESS_VLEN",
    "FROST_ARCH_SIGNATURE",
    "FROST_ARCH_SIGNATURE_FILE",
    "FROST_VM_SIGNATURE",
    "FROST_GUEST_RESULT_FILE",
    "FROST_EXTERNAL_IRQ_SYMBOL",
)


def is_native_benchmark_test(
    test_name: str | None,
    *,
    app_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when test_name is in the audited frost-native allowlist."""
    if not test_name:
        return False
    if (
        test_name in NATIVE_SCALAR_TESTS
        or test_name in NATIVE_VECTOR_TESTS
        or test_name in NATIVE_CALIBRATED_VECTOR_TESTS
    ):
        return True
    if (
        test_name.startswith(NATIVE_VECTOR_STRING_PREFIX)
        and app_name == NATIVE_VECTOR_STRING_APP
    ):
        env_map = os.environ if env is None else env
        return bool(env_map.get("FROST_STRING_SHARD", "").strip())
    return False


def use_native_benchmark(
    test_name: str | None,
    *,
    hdl_toplevel_module: str,
    python_test_module: str,
    app_name: str | None,
    verilator_extra_args: Sequence[str] = (),
    nic_mac_clocks: bool = False,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when a test execution can safely run on frost-native."""
    env_map = os.environ if env is None else env
    if not native_benchmark_enabled(env_map):
        return False
    if not is_native_benchmark_test(test_name, app_name=app_name, env=env_map):
        return False
    if (
        hdl_toplevel_module != "frost"
        or python_test_module != "cocotb_tests.test_real_program"
        or not app_name
    ):
        return False
    if nic_mac_clocks or env_map.get("FROST_NIC_MAC_CLOCKS", "0") != "0":
        return False
    if "FROST_ARCH_VECTOR_VLEN" in env_map:
        return False
    if env_map.get("FROST_DISABLE_BRANCH_PREDICTION", "0") != "0":
        return False
    if any(
        env_map.get(key, "").strip() == "1"
        for key in (
            "FROST_COVERAGE",
            "FROST_COVERAGE_TOGGLE",
            "WAVES",
            "FROST_FULL_VISIBILITY",
            "FROST_RETIRE_TRACE",
        )
    ):
        return False
    if any(env_map.get(var) == "1" for var in _BLOCKING_ONE_ENV_VARS):
        return False
    if test_name in NATIVE_CALIBRATED_VECTOR_TESTS:
        if env_map.get("FROST_RANDOM_START", "").strip() != "0":
            return False
        if env_map.get("FROST_STARTUP_SWEEP", "0").strip() == "1":
            return False
        if (
            env_map.get("FROST_RANDOM_START_SEED", "").strip()
            or env_map.get("FROST_RANDOM_START_VERILATOR_SEED", "").strip()
        ):
            return False
        if app_name in ("vec_perf_bench", "vec_perf_bench_shapes"):
            vlen_raw = env_map.get("VLEN", "").strip()
            if not vlen_raw.isdigit() or int(vlen_raw) <= 0:
                return False
    elif env_map.get("FROST_RANDOM_START", "").strip() == "0":
        return False
    if app_name == NATIVE_COREMARK_APP:
        return False
    if env_map.get("FROST_CALIBRATION_TEST", "").strip() == test_name:
        return False
    # These switches include literal paths. Even "0" and whitespace are values.
    if any(env_map.get(var) for var in _BLOCKING_NONEMPTY_ENV_VARS):
        return False
    combined_args = (
        *verilator_extra_args,
        *env_map.get("FROST_VERILATOR_EXTRA_ARGS", "").split(),
    )
    if any(
        token in _NO_ASSERT_TOKENS or token.endswith(".vlt") for token in combined_args
    ):
        return False
    return True


def native_compiler(env: Mapping[str, str] | None = None) -> str:
    """Resolve and validate the C++ compiler used for frost-native builds."""
    env_map = os.environ if env is None else env
    for key in ("FROST_NATIVE_CXX", "FROST_SIM_CXX"):
        raw = env_map.get(key, "")
        if isinstance(raw, str) and raw.strip(_ASCII_WHITESPACE):
            return normalize_simulation_compiler(raw)
    return IMAGE_DEFAULT_SIM_CXX


def native_compiler_env(
    spec: Mapping[str, Any], env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return the normalized native compiler settings recorded in manifests."""
    env_map = os.environ if env is None else env
    record = {"FROST_NATIVE_CXX": normalize_simulation_compiler(str(spec["cxx"]))}
    for key in NATIVE_COMPILER_ENV_VARS:
        if key in env_map:
            record[key] = env_map[key]
    return record


def _parse_int_setting(
    env: Mapping[str, str], name: str, default: int
) -> tuple[int, bool]:
    raw = env.get(name, "").strip()
    if not raw:
        return default, False
    if not _INT_PARAM_RE.fullmatch(raw):
        raise ValueError(f"{name} must be a non-negative integer, got {raw!r}")
    return int(raw, 0), True


def native_model_spec(
    env: Mapping[str, str],
    *,
    verilator_extra_args: Sequence[str] = (),
) -> dict[str, Any]:
    """Canonicalize build parameters for one prebuilt frost-native executable."""
    threads = effective_verilator_threads("frost", env)
    cxx = native_compiler(env)

    sim_mem_size_bytes, _ = _parse_int_setting(
        env, "SIM_MEM_SIZE_BYTES", DEFAULT_SIM_MEM_SIZE_BYTES
    )
    enable_cached_tier, _ = _parse_int_setting(
        env, "ENABLE_CACHED_TIER", DEFAULT_ENABLE_CACHED_TIER
    )
    ddr_model_bytes, _ = _parse_int_setting(
        env, "DDR_MODEL_BYTES", DEFAULT_DDR_MODEL_BYTES
    )
    sim_fast_maint, _ = _parse_int_setting(
        env, "SIM_FAST_MAINT", DEFAULT_SIM_FAST_MAINT
    )
    memory_link_stages, _ = _parse_int_setting(
        env, "MEMORY_LINK_STAGES", DEFAULT_MEMORY_LINK_STAGES
    )
    misaligned_default = 0 if enable_cached_tier == 0 else DEFAULT_MISALIGNED_HW
    misaligned_hw, misaligned_explicit = _parse_int_setting(
        env, "MISALIGNED_HW", misaligned_default
    )

    raw = " ".join((*verilator_extra_args, env.get("FROST_VERILATOR_EXTRA_ARGS", "")))
    tokens = resolve_rvy_args(raw, env).split()
    # Validate and identify runtime decimal DDR timing pins stripped under RUNTIME_DDR=1.
    runtime_ddr_pins = {
        arg.split("=", 1)[0] for arg in ddr_timing_args(" ".join(tokens))
    }

    remaining: list[str] = []
    for token in tokens:
        if token in (
            "--assert",
            "+define+FROST_SIM_ASSERTIONS",
            "+define+FROST_RUNTIME_DDR",
        ):
            continue
        if token.split("=", 1)[0] in runtime_ddr_pins:
            continue
        if token.startswith("-G") and "=" in token:
            pname, _, pval = token.removeprefix("-G").partition("=")
            if _INT_PARAM_RE.fullmatch(pval):
                int_val = int(pval, 0)
                if pname == "MEM_SIZE_BYTES":
                    sim_mem_size_bytes = int_val
                    continue
                if pname == "ENABLE_CACHED_TIER":
                    enable_cached_tier = int_val
                    if not misaligned_explicit:
                        misaligned_hw = (
                            0 if enable_cached_tier == 0 else DEFAULT_MISALIGNED_HW
                        )
                    continue
                if pname == "DDR_MODEL_BYTES":
                    ddr_model_bytes = int_val
                    continue
                if pname == "SIM_FAST_MAINT":
                    sim_fast_maint = int_val
                    continue
                if pname == "MEMORY_LINK_STAGES":
                    memory_link_stages = int_val
                    continue
                if pname == "MISALIGNED_HW":
                    misaligned_hw = int_val
                    misaligned_explicit = True
                    continue
        remaining.append(token)

    random_start = 0 if env.get("FROST_RANDOM_START", "").strip() == "0" else 1
    return {
        "threads": threads,
        "assertions": 1,
        "random_start": random_start,
        "runtime_ddr": 1,
        "portable": 1,
        "static_runtime": 1,
        "sim_mem_size_bytes": sim_mem_size_bytes,
        "sim_fast_maint": sim_fast_maint,
        "memory_link_stages": memory_link_stages,
        "ddr_model_bytes": ddr_model_bytes,
        "enable_cached_tier": enable_cached_tier,
        "misaligned_hw": misaligned_hw,
        "verilator_extra_args": " ".join(ordered_parameters(remaining)),
        "cxx": cxx,
    }


def native_model_key(spec: Mapping[str, Any]) -> str:
    """Return the settings key for a planned frost-native model in one run."""
    return f"native-{ci_reuse.canonical_digest(dict(spec))[:24]}"


def local_native_model_key(
    spec: dict[str, Any], env: Mapping[str, str], root: Path
) -> str:
    """Use the CI model key with local tool versions in place of an image ID."""
    build_env = isolated_native_build_env(env)
    cxx = normalize_simulation_compiler(str(spec["cxx"]))
    versions = {
        tool: subprocess.check_output(
            [tool, "--version"], text=True, env=build_env, timeout=10
        ).strip()
        for tool in ("verilator", cxx, "make", "ld")
    }
    tools = ci_reuse.canonical_digest(
        {
            "versions": versions,
            "build": {
                name: build_env[name]
                for name in (
                    "NUMBER_OF_CPU_CORES",
                    "MAKEFLAGS",
                    "VERILATOR_ROOT",
                    "VERILATOR_BIN",
                )
                if name in build_env
            },
        }
    )
    return model_cache_key(
        {"key": native_model_key(spec), "native": spec},
        tools,
        env=build_env,
        root=root,
    )


def native_model_tag(spec: Mapping[str, Any]) -> str:
    """Match hw/sim/native/Makefile MODEL_TAG for the given native model spec."""
    threads = int(spec["threads"])
    assertions = int(spec["assertions"])
    random_tag = "_r1" if int(spec["random_start"]) == 1 else ""
    ddr_tag = "_d1" if int(spec["runtime_ddr"]) == 1 else ""
    arch_tag = "x86_64" if int(spec["portable"]) == 1 else "host"
    static_tag = "_static" if int(spec["static_runtime"]) == 1 else ""
    return f"t{threads}_a{assertions}_s0{random_tag}{ddr_tag}_{arch_tag}{static_tag}"


def isolated_native_build_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a clean subprocess env for invoking hw/sim/native/Makefile."""
    source = os.environ if env is None else env
    return {
        key: value
        for key, value in source.items()
        if key not in ISOLATED_NATIVE_BUILD_ENV_VARS
    }


def native_make_command(spec: Mapping[str, Any], sim_build: Path) -> list[str]:
    """Construct the exact hw/sim/native/Makefile build command for spec."""
    cxx = normalize_simulation_compiler(str(spec["cxx"]))
    # The spec already holds the resolved defines. When they are absent,
    # disable the Makefile default even on a producer with a different env.
    extra = str(spec["verilator_extra_args"])
    off = [] if rvy_enabled(extra) else ["FROST_RVY=0"]
    return [
        "make",
        "-C",
        str(NATIVE_DIR),
        "build",
        f"SIM_BUILD={sim_build}",
        f"THREADS={int(spec['threads'])}",
        f"ASSERTIONS={int(spec['assertions'])}",
        "SAVABLE=0",
        f"RANDOM_START={int(spec['random_start'])}",
        f"RUNTIME_DDR={int(spec['runtime_ddr'])}",
        f"PORTABLE={int(spec['portable'])}",
        f"STATIC_RUNTIME={int(spec['static_runtime'])}",
        f"SIM_MEM_SIZE_BYTES={int(spec['sim_mem_size_bytes'])}",
        f"ENABLE_CACHED_TIER={int(spec['enable_cached_tier'])}",
        f"DDR_MODEL_BYTES={int(spec['ddr_model_bytes'])}",
        f"SIM_FAST_MAINT={int(spec['sim_fast_maint'])}",
        f"MEMORY_LINK_STAGES={int(spec['memory_link_stages'])}",
        f"MISALIGNED_HW={int(spec['misaligned_hw'])}",
        f"FROST_NATIVE_CXX={cxx}",
        *off,
        f"FROST_VERILATOR_EXTRA_ARGS={extra}",
    ]


def build_native_binary(
    spec: Mapping[str, Any],
    sim_build: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    """Build frost-native via hw/sim/native/Makefile and return (binary, stamp)."""
    sim_build = sim_build.resolve()
    sim_build.mkdir(parents=True, exist_ok=True)
    cmd = native_make_command(spec, sim_build)
    build_env = isolated_native_build_env(env)
    subprocess.run(cmd, env=build_env, check=True)
    model_dir = sim_build / f"model_{native_model_tag(spec)}"
    binary = model_dir / "frost-native"
    stamp = model_dir / ".build-config"
    if not binary.is_file() or not stamp.is_file():
        raise RuntimeError(
            f"native build did not produce expected outputs in {model_dir}"
        )
    return binary, stamp


def write_startup_smoke_images(mem_dir: Path) -> None:
    """Write minimal jal x0, 0 images matching make_dword_mem.py and common.mk."""
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "sw.mem").write_text(_STARTUP_SMOKE_SW_MEM, encoding="utf-8")
    (mem_dir / "sw64.mem").write_text(_STARTUP_SMOKE_SW64_MEM, encoding="utf-8")
    (mem_dir / "sw_ddr.mem").write_text(_STARTUP_SMOKE_SW_DDR_MEM, encoding="utf-8")


def ddr_runtime_plusargs(ddr_profile: ddr_timing.Profile) -> list[str]:
    """Return both +DDR_MODEL_* timing and +ddr_* stress/expect runtime plusargs."""
    return [
        *(f"+{name}={value}" for name, value in ddr_profile.timing.items()),
        *shlex.split(ddr_profile.plusargs()),
    ]


def verilator_seed_plusargs(env: Mapping[str, str]) -> list[str]:
    """Return +verilator+rand+reset+2 and deterministic +verilator+seed+<N>."""
    plusargs = ["+verilator+rand+reset+2"]
    explicit = env.get("FROST_RANDOM_START_VERILATOR_SEED", "").strip()
    if explicit:
        if not explicit.isdigit() or not 1 <= int(explicit) <= 2**31 - 1:
            raise ValueError(
                f"FROST_RANDOM_START_VERILATOR_SEED must be in 1..2147483647, got {explicit!r}"
            )
        plusargs.append(f"+verilator+seed+{int(explicit)}")
        return plusargs
    seed = env.get("FROST_RANDOM_START_SEED", "").strip()
    if seed:
        verilator_seed = random.Random(seed).randint(1, 2**31 - 1)
        plusargs.append(f"+verilator+seed+{verilator_seed}")
    return plusargs


def build_native_run_command(
    binary: Path,
    *,
    mem_dir: Path,
    threads: int,
    max_cycles: int,
    runs: int,
    uart_path: Path,
    summary_path: Path,
    ddr_profile: ddr_timing.Profile,
    env: Mapping[str, str],
    random_start: int = 1,
    expect_app: str | None = None,
) -> list[str]:
    """Construct the exact frost-native invocation for one benchmark run."""
    cmd = [
        str(binary),
        "--mem-dir",
        str(mem_dir),
        "--threads",
        str(threads),
        "--max-cycles",
        str(max_cycles),
        "--runs",
        str(runs),
        "--stop",
        "<<PASS>>",
    ]
    if expect_app:
        cmd.extend(["--expect", expect_app])
    else:
        cmd.extend(["--drain", str(UART_DRAIN_CYCLES)])
    cmd.extend(
        [
            "--uart-out",
            str(uart_path),
            "--summary-json",
            str(summary_path),
        ]
    )
    if int(random_start) == 1:
        cmd.extend(verilator_seed_plusargs(env))
    cmd.extend(ddr_runtime_plusargs(ddr_profile))
    return cmd


def _check_string_shard(uart_text: str, shard_name: str) -> None:
    """Validate vec_string_sweep UART output without importing cocotb."""
    cocotb_tests_dir = str(ROOT / "verif" / "cocotb_tests")
    sys.path.insert(0, cocotb_tests_dir)
    try:
        from vector.program_results import (  # type: ignore[import-not-found]
            check_string_shard,
        )
    finally:
        sys.path.pop(0)
    check_string_shard(uart_text, shard_name)


def _check_coremark_uart(
    test_name: str, uart_text: str, env: Mapping[str, str]
) -> None:
    """Validate CoreMark terminal marker and CRC reports without importing cocotb."""
    if uart_text.count("<<PASS>>") != 1 or not uart_text.endswith("<<PASS>>\r\n"):
        raise ValueError(
            f"{test_name}: CoreMark output did not end with a single <<PASS>> line"
        )
    repo_root = str(ROOT)
    sys.path.insert(0, repo_root)
    try:
        from sw.apps.coremark_report import parse_coremark_simulation_reports
    finally:
        sys.path.pop(0)
    parse_coremark_simulation_reports(
        uart_text,
        seed_set=env.get("COREMARK_SEED_SET", "performance"),
    )


def _validate_native_uart(
    *,
    test_name: str,
    app_name: str,
    uart_text: str,
    env: Mapping[str, str],
) -> None:
    """Dispatch app-specific pure-UART validators matching test_real_program.py."""
    if app_name == NATIVE_VECTOR_STRING_APP:
        shard_name = env.get("FROST_STRING_SHARD", "").strip()
        if not shard_name:
            raise ValueError(
                f"{test_name}: {NATIVE_VECTOR_STRING_APP} requires FROST_STRING_SHARD"
            )
        _check_string_shard(uart_text, shard_name)
    elif app_name == "vec_util_matrix":
        from vector_pmu import check_output as check_utilization

        check_utilization(
            uart_text,
            env.get("FROST_VEC_UTIL_PAGE", ""),
            vlen=int(env.get("VLEN", "256")),
            fp_lanes=int(env.get("FROST_VECTOR_FP_LANES", "4")),
            mul_lanes=int(env.get("FROST_VEC_MUL_LANES", "8")),
        )
    elif app_name == "vec_perf_bench":
        vlen_raw = env.get("VLEN", "").strip()
        if not vlen_raw.isdigit() or int(vlen_raw) <= 0:
            raise ValueError(f"{test_name}: vec_perf_bench requires positive VLEN")
        from vector_perf import check_output as check_vector_perf

        check_vector_perf(uart_text, int(vlen_raw))
    elif app_name == "vec_perf_bench_shapes":
        vlen_raw = env.get("VLEN", "").strip()
        if not vlen_raw.isdigit() or int(vlen_raw) <= 0:
            raise ValueError(
                f"{test_name}: vec_perf_bench_shapes requires positive VLEN"
            )
        from vector_perf_shapes import check_shapes_output

        check_shapes_output(uart_text, int(vlen_raw))
    elif app_name == NATIVE_COREMARK_APP:
        _check_coremark_uart(test_name, uart_text, env)


def run_native_benchmark(
    binary: Path,
    *,
    test_name: str,
    app_name: str,
    mem_dir: Path,
    spec: Mapping[str, Any],
    ddr_profile: ddr_timing.Profile,
    env: Mapping[str, str],
    runs: int,
    work_dir: Path,
    check: bool = True,
    capture_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a benchmark on frost-native and verify completion invariants."""
    coremark = app_name == NATIVE_COREMARK_APP
    # --drain counts toward the native verdict window and the cycle limit.
    drain = 0 if coremark else UART_DRAIN_CYCLES
    verdict_check = COREMARK_CHECK_CYCLES if coremark else 0
    max_cycles = (
        real_program_cycle_limit(app_name, env) + RESET_CYCLES + drain + verdict_check
    )
    random_start = int(spec.get("random_start", 1))
    expect_app = NATIVE_COREMARK_APP if coremark else None
    work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"native_{test_name}_", dir=work_dir
    ) as run_dir:
        run_path = Path(run_dir)
        uart_path = run_path / "cpu.uart"
        summary_path = run_path / "summary.json"
        cmd = build_native_run_command(
            binary,
            mem_dir=mem_dir,
            threads=int(spec["threads"]),
            max_cycles=max_cycles,
            runs=runs,
            uart_path=uart_path,
            summary_path=summary_path,
            ddr_profile=ddr_profile,
            env=env,
            random_start=random_start,
            expect_app=expect_app,
        )
        if capture_output:
            result = subprocess.run(
                cmd,
                env=dict(env),
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            result = subprocess.run(
                cmd,
                env=dict(env),
                text=True,
                stdout=None,
                stderr=None,
                check=False,
            )
        if result.returncode != 0:
            if check:
                raise subprocess.CalledProcessError(
                    result.returncode, cmd, output=result.stdout, stderr=result.stderr
                )
            return result
        if not summary_path.is_file() or not uart_path.is_file():
            raise RuntimeError(
                f"{test_name}: frost-native exited 0 without writing summary/UART outputs"
            )
        summary = read_summary(summary_path)
        uart_bytes = uart_path.read_bytes()
        check_completion(
            test_name,
            summary,
            uart_bytes,
            drain=drain,
            check=verdict_check,
            expected_runs=runs,
        )
        offset = 0
        for boot in summary.get("boots", [summary]):
            end = offset + boot["uart_bytes"]
            _validate_native_uart(
                test_name=test_name,
                app_name=app_name,
                uart_text=uart_bytes[offset:end].decode("latin-1"),
                env=env,
            )
            offset = end
        return result


def run_native_startup_smoke(
    binary: Path,
    env: Mapping[str, str],
    output: Path,
    *,
    seeds: Sequence[int],
    threads: int,
    ddr_plusargs: Sequence[str] = (),
    budget_seconds: float,
    max_workers: int = 1,
    per_seed_timeout_seconds: float = 120.0,
    controls: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Check seeded starts and the cached tier's three assertion controls."""
    from random_start_sweep import ASSERTION_CONTROLS

    if not seeds:
        raise ValueError("startup smoke requires at least one seed")
    if budget_seconds <= 0:
        raise ValueError("startup job time budget exhausted")
    binary = binary.resolve()
    if not binary.is_file():
        raise ValueError(f"native simulator does not exist: {binary}")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    images_dir = output / "images"
    write_startup_smoke_images(images_dir)

    started = time.monotonic()
    deadline = started + budget_seconds
    run_env = dict(env)

    def run_seed(index: int, seed: int, control: str = "") -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "index": index,
                "seed": seed,
                "passed": False,
                "error": "startup budget exhausted",
            }
        label = f"control_{control}" if control else f"seed_{index:03d}_{seed}"
        summary_path = output / f"{label}.json"
        summary_path.unlink(missing_ok=True)
        cmd = [
            str(binary),
            "--mem-dir",
            str(images_dir),
            "--threads",
            str(threads),
            "--startup-smoke",
            *(["--startup-control", control] if control else []),
            "--quiet-summary",
            "--summary-json",
            str(summary_path),
            "+verilator+rand+reset+2",
            f"+verilator+seed+{seed}",
            *ddr_plusargs,
        ]
        seed_start = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                env=run_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=min(per_seed_timeout_seconds, remaining),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "index": index,
                "seed": seed,
                "passed": False,
                "elapsed_seconds": time.monotonic() - seed_start,
                "error": "timeout",
            }
        elapsed = time.monotonic() - seed_start
        record: dict[str, Any] = {
            "index": index,
            "seed": seed,
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "passed": False,
        }
        withheld = control == "bridge-withheld"
        if control:
            record.update(control="bridge" if withheld else control, withheld=withheld)
        if control or proc.returncode != 0 or not summary_path.is_file():
            record["transcript"] = proc.stdout.strip()
        try:
            summary = read_summary(summary_path)
        except (OSError, ValueError) as error:
            record["error"] = str(error)
            return record
        record["assertions_armed"] = summary.get("assertions_armed")
        record["stop_reason"] = summary.get("stop_reason")
        if control and not withheld:
            injected = proc.stdout.find(f"STARTUP_ASSERTION_CONTROL {control} armed")
            error_at = proc.stdout.find("%Error")
            record["passed"] = (
                proc.returncode == 1
                and summary.get("stop_reason") == "hdl_error"
                and summary.get("failed") is True
                and summary.get("passed") is False
                and summary.get("assertions_compiled") is True
                and summary.get("assertions_armed") is True
                and 0 <= injected < error_at
                and ASSERTION_CONTROLS[control] in proc.stdout[error_at:]
                and "STARTUP_SMOKE_PASS" not in proc.stdout
            )
            return record
        retired_pcs = summary.get("retired_pcs")
        ok = (
            proc.returncode == 0
            and summary.get("stop_reason") == "startup_smoke"
            and summary.get("passed") is True
            and summary.get("failed") is False
            and summary.get("assertions_compiled") is True
            and summary.get("assertions_armed") is (not withheld)
            and summary.get("cycles") == RESET_CYCLES + STARTUP_SMOKE_CYCLES
            and summary.get("reset_synchronized") == 0
            and type(summary.get("total_retired")) is int
            and summary["total_retired"] >= 2
            and isinstance(retired_pcs, list)
            and len(retired_pcs) >= 2
            and retired_pcs[:2] == [0, 0]
        )
        if withheld:
            injected = proc.stdout.find(
                "STARTUP_ASSERTION_CONTROL bridge-withheld withheld"
            )
            completed = proc.stdout.find("STARTUP_WITHHELD_ASSERTIONS_PASS")
            ok = ok and (
                0 <= injected < completed < proc.stdout.find("STARTUP_SMOKE_PASS")
                and "%Error" not in proc.stdout
            )
        record["passed"] = ok
        record["total_retired"] = summary.get("total_retired")
        record["retired_pcs"] = retired_pcs
        if not ok:
            record["transcript"] = proc.stdout.strip()
        return record

    workers = max(1, min(max_workers, len(seeds)))
    results: list[dict[str, Any]] = []
    if workers == 1:
        for index, seed in enumerate(seeds):
            results.append(run_seed(index, seed))
            if not results[-1]["passed"]:
                break
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(run_seed, index, seed): index
                for index, seed in enumerate(seeds)
            }
            for future in as_completed(futures):
                results.append(future.result())
        results.sort(key=lambda item: int(item["index"]))

    passed = len(results) == len(seeds) and all(item["passed"] for item in results)
    expected_failures = []
    reverse = []
    if passed and controls:
        expected_failures = [
            run_seed(len(results), seeds[0], name) for name in ASSERTION_CONTROLS
        ]
        reverse = [run_seed(len(results), seeds[0], "bridge-withheld")]
        passed = all(item["passed"] for item in expected_failures + reverse)
    elapsed_total = time.monotonic() - started
    passed = passed and elapsed_total <= budget_seconds
    report: dict[str, Any] = {
        "mode": "native",
        "threads": threads,
        "count": len(seeds),
        "completed": len(results),
        "passed": passed,
        "elapsed_seconds": elapsed_total,
        "controls": expected_failures,
        "withheld_controls": reverse,
        "seeds": results,
    }
    (output / "results.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return passed, report
