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

"""Run cocotb simulations in the frost image from the repository root.

    ./scripts/frost.py cocotb hello_world
    ./scripts/frost.py cocotb reorder_buffer
    ./scripts/frost.py cocotb arch_compliance --extensions b15 --mem-config ddr
    ./scripts/frost.py cocotb riscv_tests --suites rv64uzfh --mem-config ddr
    ./scripts/frost.py cocotb --list-tests
    ./scripts/frost.py pytest
    ./scripts/frost.py pytest -k programs
    ./scripts/frost.py pytest -k unit

The cocotb and pytest shortcuts clean tests/ before running.

The cache and store programs run their data checks on every invocation.
For example, ./scripts/frost.py cocotb ddr_mlp_test includes the shorter
untimed chase. Select ddr_mlp_test_full_cache, node_reuse_dup_test,
node_reuse_test_board, full_line_test_board or store_fill_bench_board
by name with the same shortcut for the CLI-only configurations.
"""

import contextlib
import fcntl
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any
from collections.abc import Iterable, Iterator, Mapping

import pytest

import suite_guard

from cocotb_report import OptionalCasesSkippedError, check_cocotb_report
from coverage_report import record_run
from sim_rvy import resolve_rvy_args, simulation_rvy_settings
from irq_latency_limits import stream_limit as irq_stream_limit

from ci_sim_models import (
    MAKEFILE_BUILD_VARIABLES,
    group as sim_group,
    publish_local_model,
    report_cache_event,
    select_model,
    select_native_model,
    selective_visibility_enabled,
    settings,
)
from native_benchmark_runner import (
    build_native_binary,
    ddr_runtime_plusargs,
    local_native_model_key,
    native_model_key,
    native_model_spec,
    run_native_benchmark,
    use_native_benchmark,
)
from vector_string_shards import STRING_SHARDS, STRING_SIM_THREADS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
try:
    import ddr_timing
finally:
    sys.path.pop(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from fpga.common.bf16 import Profile as Bf16Profile
    from fpga.common.zvvm import (
        SWITCHES as ZVVM_SWITCHES,
        ZVVM_STATE_APPS,
        check_app_profile as check_zvvm_app_profile,
        simulator_parameters,
        uint32_parameter,
        Profile as ZvvmProfile,
        parse_verilator_switches as parse_zvvm_switches,
        sync_cflags as sync_zvvm_cflags,
        tokenize_verilator_args as tokenize_zvvm_args,
        verilator_argument_spans,
        verilator_parameter,
    )
finally:
    sys.path.pop(0)

SW_APPS_DIR = Path(__file__).resolve().parent.parent / "sw" / "apps"
# Simulation-only TestRIG harness and its recorder unit bench.
RVFI_DII_HARNESS = (
    Path(__file__).resolve().parent.parent / "hw" / "sim" / "frost_rvfi_dii.sv"
)
sys.path.insert(0, str(SW_APPS_DIR))
try:
    from software_registry import (
        COREMARK_PRO_PROGRAMS,
        app_build_directory_name,
    )
finally:
    sys.path.pop(0)

# Full-core/platform toplevels whose clean Verilator builds with toggle coverage
# peak at 5.0-8.7 GB and slow ~2.8x at -j1; parallel workers serialize their
# local compiles on all runner cores rather than overlapping -j1 builds.
HEAVY_LOCAL_BUILD_TOPLEVELS = frozenset({"frost", "platform_top", "cpu_top", "cpu_tb"})

# =============================================================================
# Test Configuration Registry
# =============================================================================


@dataclass(frozen=True)
class CocotbRunConfig:
    """Configuration for a cocotb test run."""

    python_test_module: str
    hdl_toplevel_module: str
    app_name: str | None = None  # Application name (compiled on demand)
    description: str = ""
    include_in_pytest: bool = True
    verilator_extra_args: tuple[str, ...] = ()
    # Environment overrides applied to the app build and the simulation
    # (e.g. COCOTB_MAX_CYCLES budgets or EXTRA_CFLAGS build knobs).
    extra_env: tuple[tuple[str, str], ...] = ()
    # The BRAM tier runs an application twice, with a reset in between, to
    # check that the SoC leaves reset in a state from which a program runs
    # again; the DDR tier runs it once. False runs it once in both tiers.
    # tests/README.md lists the applications that do and why.
    rerun_after_reset: bool = True
    # False simulates the SoC as on a board with no NIC link clock:
    # both MAC clocks absent and their clock-OK levels low, so the NIC holds
    # its MAC domains in reset. Only for tests that never use the NIC
    # (its registers, DMA, interrupt or link status); the real-program bench
    # fails one that accesses the NIC's register window. FROST_NIC_MAC_CLOCKS
    # overrides this default.
    nic_mac_clocks: bool = True
    # When set, require exactly these passing Cocotb functions in the report.
    required_cases: tuple[str, ...] = ()
    # A per-case assignment can fill spare capacity in a unit CI job.
    unit_shard: str | None = None
    # Record special requirements for hybrid runs with integer startup and internal tags.
    hybrid_incompatible_reason: str = ""


# Wide apertures and raw DDR probes overlap the internal tag reservation.
# Select the behavioral sideband in the DUT and use the full aperture in firmware.
_EXTERNAL_TAG_ARGS = ("+define+FROST_RVY_EXTERNAL_TAGS=1",)
_EXTERNAL_TAG_ENV = (("FROST_RVY_EXTERNAL_TAGS", "1"),)

HYBRID_INCOMPATIBLE_PURECAP_DIRECTED = (
    "This directed lane requires purecap-only hardware."
)
HYBRID_INCOMPATIBLE_RVY0_DIRECTED = "This directed lane requires hardware without RVY."


def rvy_design_profile(verilator_args: Iterable[str]) -> str:
    """Return the RVY build profile the Verilator arguments select.

    The profile is rvy0 without RVY, purecap with FROST_RVY defined as 1, and
    hybrid with FROST_RVY_HYBRID defined as 1 as well (+define+NAME=1 or
    -DNAME=1); the last definition of each wins, as it does in Verilator.
    FROST_RVY_HYBRID defined otherwise, or without RVY, does not build
    (cpu_top stops), so it raises ValueError.
    """
    values: dict[str, str] = {}
    for argument in verilator_args:
        if argument.startswith("+define+"):
            definitions = argument.split("+")[2:]
        elif argument.startswith(("-D", "--D")):
            definitions = [argument.lstrip("-")[1:]]
        else:
            continue
        for definition in definitions:
            name, _, value = definition.partition("=")
            if name in ("FROST_RVY", "FROST_RVY_HYBRID"):
                values[name] = value
    rvy = values.get("FROST_RVY") == "1"
    if "FROST_RVY_HYBRID" not in values:
        return "purecap" if rvy else "rvy0"
    if values["FROST_RVY_HYBRID"] != "1":
        raise ValueError("define FROST_RVY_HYBRID as 1, or leave it undefined")
    if not rvy:
        raise ValueError("FROST_RVY_HYBRID=1 needs FROST_RVY=1")
    return "hybrid"


def rvy_design_enabled(verilator_args: Iterable[str]) -> bool:
    """Return whether the Verilator arguments select an RVY build.

    RVY is on exactly when FROST_RVY is defined as 1 (+define+FROST_RVY=1 or
    -DFROST_RVY=1), purecap or hybrid (rvy_design_profile).
    """
    return rvy_design_profile(verilator_args) != "rvy0"


# FROST_COVERAGE=1 builds simulations with line and branch coverage and the cover
# points. FROST_COVERAGE_TOGGLE selects full or control toggle coverage
# (tests/Makefile). Each run writes its own file, named after the test, to
# FROST_COVERAGE_DIR
# (tests/coverage by default; a relative path is taken from the repository
# root). tests/coverage_report.py merges and summarizes the files.
COVERAGE_VARIABLE = "FROST_COVERAGE"
COVERAGE_DIR_VARIABLE = "FROST_COVERAGE_DIR"
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent


def coverage_enabled() -> bool:
    """Return True when FROST_COVERAGE=1 asks for coverage builds."""
    return os.environ.get(COVERAGE_VARIABLE, "") == "1"


def coverage_file(label: str) -> Path:
    """Return the path for the coverage of one simulation run named ``label``.

    The file name is the label with unsafe characters replaced, followed by
    -2, -3, and so on when an earlier run of that name already wrote a file.
    """
    directory = Path(os.environ.get(COVERAGE_DIR_VARIABLE) or "tests/coverage")
    if not directory.is_absolute():
        directory = REPOSITORY_ROOT / directory
    directory.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("._") or "run"
    path = directory / f"{stem}.dat"
    suffix = 2
    while path.exists():
        path = directory / f"{stem}-{suffix}.dat"
        suffix += 1
    return path


# FROST_DDR_MODEL_SEED draws the DDR model's timing for system and direct DDR runs:
# its latency, its latency jitter, and whether it completes transactions out
# of order across ids. CI gives every job its own seed. The run prints the seed
# and the draw, and setting the same seed repeats it. A parameter a test pins,
# in its registry entry, in FROST_VERILATOR_EXTRA_ARGS, or with the
# DDR_MODEL_LATENCY variable, keeps the pinned value.
# The seed also draws cocotb's, unless COCOTB_RANDOM_SEED or RANDOM_SEED is set.
DDR_MODEL_SEED_VARIABLE = "FROST_DDR_MODEL_SEED"
RANDOM_START_SEED_VARIABLE = "FROST_RANDOM_START_SEED"
# FROST_CALIBRATION_TEST limits the performance model's calibration capture
# (verif/cocotb_tests/calibration_trace.py) to the registry test it names:
# the other tests run without the capture's output files.
CALIBRATION_TEST_VARIABLE = "FROST_CALIBRATION_TEST"
CALIBRATION_OUTPUT_VARIABLES = (
    "FROST_CALIBRATION_TRACE_PATH",
    "FROST_CALIBRATION_COUNTERS_PATH",
    "FROST_CALIBRATION_MANIFEST_PATH",
    "FROST_INSTRUCTION_TRACE_PATH",
)
DDR_MODEL_LATENCY_RANGE = (1, 160)  # cycles, inclusive; the model's default is 80
DDR_MODEL_JITTER_CHOICES = (0, 3, 7, 15, 31)
# Keep comparisons to archived measurements on their recorded service.
CALIBRATED_DDR = (
    ("FROST_DDR_STRESS", "0"),
    ("FROST_DDR_MAX_STALL", "0"),
    ("FROST_DDR_RD_SEED", str(0xACE1)),
    ("FROST_DDR_WR_SEED", str(0xACE1)),
)


def ddr_model_timing(seed: str) -> dict[str, int]:
    """Return the DDR model parameters that ``seed`` selects."""
    generator = random.Random(seed)
    return {
        "DDR_MODEL_LATENCY": generator.randint(*DDR_MODEL_LATENCY_RANGE),
        "DDR_MODEL_LATENCY_JITTER": generator.choice(DDR_MODEL_JITTER_CHOICES),
        "DDR_MODEL_REORDER": generator.randint(0, 1),
    }


def parameter_overrides(verilator_args: Iterable[str]) -> set[str]:
    """Return the names of the parameters that ``-G`` arguments set."""
    return {
        match.group(1)
        for argument in verilator_args
        if (match := re.match(r"-G(\w+)=", argument))
    }


# test_real_program sees all workloads as coremark_pro, so per-workload
# budgets belong here.
COREMARK_PRO_SIMULATION_ENV: dict[str, tuple[tuple[str, str], ...]] = {
    "coremark_pro_loops": (("COCOTB_COREMARK_MAX_CYCLES", "20000000"),),
}

# Workloads that run once in the BRAM tier too (rerun_after_reset): loops and
# nnet for their run time, and core, linear_alg and radix2 because other
# applications' second runs check every kind of state that theirs leave for
# the reset (tests/README.md). Each run still checks the workload's
# verification and success marker.
COREMARK_PRO_SINGLE_RUN = frozenset(
    {
        "coremark_pro_core",
        "coremark_pro_linear_alg",
        "coremark_pro_loops",
        "coremark_pro_nnet",
        "coremark_pro_radix2",
    }
)

COREMARK_PRO_TESTS = {
    program.app_name: CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name=program.app_name,
        description=program.description,
        # Simulation runs each workload in its minimal CRC-verified
        # configuration. Hardware runs use the official datasets, with the
        # per-board iteration counts in software_registry.py.
        extra_env=COREMARK_PRO_SIMULATION_ENV.get(program.app_name, ()),
        rerun_after_reset=program.app_name not in COREMARK_PRO_SINGLE_RUN,
        nic_mac_clocks=False,
    )
    for program in COREMARK_PRO_PROGRAMS
}

# Check serial TX at 3.6864 MHz: eight clk_div4 cycles per UART bit.
# Programs that check UART timing against the real clock cannot use this.
UART_LINE_CHECK: dict[str, Any] = {
    "extra_env": (("FROST_UART_LINE_CHECK", "1"),),
    "verilator_extra_args": ("-GCLK_FREQ_HZ=3686400",),
}

HELLO_WORLD_TEST_PERIOD_TICKS = 65536

# Keep the eight original seeds as the fixed CI corpus. A qualifying seed
# reaches every activity floor in both BRAM boots and in the DDR boot.
FEFUZZ_SEEDS = (1, 4, 7, 11, 13, 19, 22, 23)


def _service_capture(
    app: str, mask: str, group: str, *, dma: bool = False
) -> CocotbRunConfig:
    """Keep each service mask in its own BRAM image with a single checked run."""
    macro = app.upper()
    return CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name=app,
        description=f"BRAM service capture for {group} ({app} mask 0x{mask})",
        include_in_pytest=False,
        rerun_after_reset=False,
        nic_mac_clocks=False,
        required_cases=("test_real_program",),
        verilator_extra_args=(
            "-GPERF_COUNTERS=1",
            "-GL1_CACHE_BYTES=16384",
            "-GL2_CACHE_BYTES=262144",
            "-GDDR_MODEL_BYTES=268435456",
        ),
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "bram"),
            ("FROST_CAPTURE_SERVICE_CHECK", "1"),
            ("FROST_CAPTURE_REQUIRE_DMA", str(int(dma))),
            ("EXTRA_CFLAGS", f"-D{macro}_SHIFT=3 -D{macro}_KERNELS=0x{mask}"),
            ("COCOTB_MAX_CYCLES", "120000000"),
        ),
    )


PLATFORM_EXTERNAL_DDR_ARGS = (
    "--assert",
    "+define+FROST_SIM_ASSERTIONS",
    "-GUSE_BEHAVIORAL_DDR=0",
    "-GENABLE_CACHED_TIER=1",
    "-GSIM_FAST_MAINT=1",
    "-GL2_PREFETCH=0",
    "-GL1_CACHE_BYTES=4096",
    "-GL1I_CACHE_BYTES=4096",
    "-GL2_CACHE_BYTES=16384",
)

# DDR-only VM signature tests use the non-H X3 profile and full address space.
X3_VM_ARGS = (
    "-GVECTOR=1",
    "-GVLEN=256",
    "-GVECTOR_ADVERTISE=1",
    "-GMISALIGNED_HW=1",
    "-GENABLE_CACHED_TIER=1",
    "-GL1I_CACHE_BYTES=65536",
    "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
    "-GDDR_MODEL_BYTES=1073741824",
    "-DFROST_WIDE_DDR_TEST",
)

L2_LINE_BENCH_ARGS = (
    "-GL2_LINE_BYTES=64",
    "../verif/cocotb_tests/cache/frost_cache_l2_lines.vlt",
)

_FULL_LINE_PRESSURE_DIRECT_LINK_SUFFIX = (
    " and a queued upper-sector DMA reader on direct links"
)


def _pmap_cases(bits: int) -> tuple[str, ...]:
    """List executed cases after the map-width skips and parameter expansion."""
    cases = [
        "highest_implemented_ppn_bit",
        "s1_cache_refill_preserves_top_ppn_bit",
        "first_reserved_pte_bit",
    ]
    if bits != 56:
        cases.append("excess_ppn_bits_do_not_wrap")
    if bits == 32:
        cases.extend(("mixed_superpage_pma", "mixed_giga_superpage_and_perm_priority"))
        cases.extend(
            f"{case}/write={write}"
            for case in (
                "mixed_superpage_controls",
                "generic_device_and_disabled_alias",
            )
            for write in (False, True)
        )
        cases.extend(
            f"mixed_superpage_no_alias/pbmt={pbmt}/write={write}/warm={warm}"
            for pbmt in (1, 2)
            for write in (False, True)
            for warm in (False, True)
        )
    return tuple(cases)


SOC_AXIL_ASYNC_CASES = (
    "fifo_reads",
    *(
        f"timer_narrow_store/timer={timer}/size={size}"
        for timer in ("mtimecmp", "mtime")
        for size in (0, 1)
    ),
    "timer_write_timing",
    "memory_error_narrow_store",
    "dma_narrow_store",
    "aplic_access_shape_write",
    "aplic_access_shape_read",
    "nic_narrow_store",
    "local_narrow_commands",
    "device_windows",
    "fabric_reset",
    "nic_access_guard",
    "pbmt_alias_transfers",
    "pbmt_alias_core_reset",
    "pbmt_alias_accepted_reset_and_recovery",
    "debug_gap_bresp_no_reset_control",
    "debug_gap_bresp_tag_clear_control",
    "debug_gap_bresp_during_core_reset",
    "debug_store_aw_before_w_no_reset",
    "debug_store_aw_before_w_core_reset_async",
    "core_reset_input_reads",
    "core_reset_held_reads",
    "core_reset_output_writes",
    "sysreset_keeps_input",
    "cold_start_strobes",
    "short_reset_slice_writer",
)

# Explicit builds keep the base regression configurations unchanged.
_BF16_ROWS = {
    "": Bf16Profile("111"),
    "_rolling": Bf16Profile("111", rolling=True),
    "_off": Bf16Profile("000"),
    "_absent": Bf16Profile.from_env({}, True),
    "_scalar": Bf16Profile("100"),
    "_convert": Bf16Profile("010"),
    "_minima": Bf16Profile("110"),
    "_nohalf": Bf16Profile("111", half=False),
    "_convert_nohalf": Bf16Profile("010", half=False),
    "_default_half": Bf16Profile("111"),
    "_convert_default_half": Bf16Profile("010"),
    "_novector": Bf16Profile("100", vector=False),
    "_disabled_novector": Bf16Profile("000", vector=False),
}
_BF16_ARGS = tuple(f"-D{x}" for x in Bf16Profile("111").defines)
# The cases that test_vec_dot_fp_pair runs in every build.
_DOT_FP_CASES = (
    "directed_conflicts",
    "mixed_panels",
    "partial_panels",
    "dependency_event",
    "trap_behind_blocked_write",
    "write_limit",
    "join_times",
    "random_programs",
    "late_z_bypass_unit_chains",
)


def _bf16_defines(suffix: str, profile: Bf16Profile) -> tuple[str, ...]:
    """Omit the same switches from RTL and firmware for default-value probes."""
    if suffix == "_absent":
        return ()
    return tuple(
        f"-D{x}"
        for x in profile.defines
        if not (suffix.endswith("_default_half") and x.startswith("FROST_VECTOR_ZVFH="))
    )


def _dot_fp_isolated_args(pair: int) -> tuple[str, ...]:
    """Select port sharing independently of FP read-ahead and BF16."""
    return (
        "--assert",
        "-GVLEN=256",
        f"-GDOT_FP_PAIR={pair}",
        "-DFROST_VEC_FP_ROLLING=0",
        *_bf16_defines("_off", _BF16_ROWS["_off"]),
    )


# The OpenOCD checks use the shared 4 KiB cache model.
_OPENOCD_CACHE_MODEL_ARGS = (
    "-GPERF_COUNTERS=1",
    "-GL1_CACHE_BYTES=4096",
    "-GL2_CACHE_BYTES=4096",
)


# Single source of truth for every runnable test, keyed by test name.
TEST_REGISTRY: dict[str, CocotbRunConfig] = {
    **{
        f"fefuzz_{seed}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="fefuzz",
            nic_mac_clocks=False,
            description=(
                f"Front-end fuzzer seed {seed}: random branch, call, indirect call and "
                "jump mixes with a checked signature and per-boot predictor activity"
            ),
            extra_env=(("FE_SEED", str(seed)), ("COCOTB_MAX_CYCLES", "3000000")),
        )
        for seed in FEFUZZ_SEEDS
    },
    "exec_latency_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_exec_latency_probe",
        hdl_toplevel_module="frost",
        app_name="exec_latency_probe",
        description="Arithmetic dependency and throughput traces",
        include_in_pytest=False,
        rerun_after_reset=False,
        nic_mac_clocks=False,
    ),
    "exec_latency_short": CocotbRunConfig(
        python_test_module="cocotb_tests.test_exec_latency_probe",
        hdl_toplevel_module="frost",
        app_name="exec_latency_probe",
        description="Arithmetic latency for zero, infinity, NaN and cancellation",
        include_in_pytest=False,
        extra_env=(("FROST_EXECLAT_SHORT", "1"),),
        rerun_after_reset=False,
        nic_mac_clocks=False,
    ),
    **{
        f"ddr_reset_distribution{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_ddr_reset_distribution",
            hdl_toplevel_module="frost",
            app_name="hello_world",
            description=f"Stopped-clock DDR reset pulses and CPU reset edges with {clock_mode} clocks",
            extra_env=clock_env,
            verilator_extra_args=(
                "--assert",
                "-GENABLE_CACHED_TIER=0",
                "-GMISALIGNED_HW=0",
                "-GUSE_BEHAVIORAL_DDR=0",
            ),
        )
        for suffix, clock_mode, clock_env in (
            ("", "common", ()),
            ("_async", "independent", (("FROST_CPU_PERIOD_PS", "7000"),)),
        )
    },
    "platform_asic_bram": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_platform_memory_regions",
        hdl_toplevel_module="platform_top",
        description="Low BRAM boundary loads with the ASIC platform defaults",
        extra_env=(("COCOTB_TEST_FILTER", "asic_bram_boundary$"),),
        verilator_extra_args=(
            # The ASIC defines exclude sc_check_armed, used by a Verilator-only check.
            "-UVERILATOR",
            "+define+SYNTHESIS",
            "+define+FROST_SRAM_MACROS",
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GL2_CACHE_BYTES=262144",
        ),
    ),
    "platform_no_cached_tier": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_platform_memory_regions",
        hdl_toplevel_module="platform_top",
        description="DDR load, LR, AMO and vector load faults without the cached tier",
        extra_env=(("COCOTB_TEST_FILTER", "ddr_without_cached_tier$"),),
        verilator_extra_args=(
            "-GENABLE_CACHED_TIER=0",
            "-GMISALIGNED_HW=0",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GVECTOR=1",
        ),
    ),
    "rvfi_no_cached_tier": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_platform_memory_regions",
        hdl_toplevel_module="frost_rvfi_platform",
        description="RVFI upper BRAM reads and vector DDR faults without the cached tier",
        extra_env=(("COCOTB_TEST_FILTER", "rvfi_"),),
        verilator_extra_args=(
            "--assert",
            "+define+FROST_RVFI_MEMORY",
            "-GENABLE_CACHED_TIER=0",
            "-GMISALIGNED_HW=0",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GVECTOR=1",
            str(RVFI_DII_HARNESS.with_name("frost_rvfi_platform.sv")),
        ),
    ),
    **{
        f"platform_dma_reset{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.integration.test_platform_dma_reset",
            hdl_toplevel_module="platform_top",
            description=(
                f"Boot SRAM fence ordering and aligned core and RVY tag resets at coherent DMA read and write completion with {mode} clocks"
                + (" and DDR-only reset between clock edges" if period_ps else "")
                + (" using the hardware cache initialization walk" if not fast else "")
            ),
            include_in_pytest=bool(fast),
            verilator_extra_args=(
                *(
                    arg
                    for arg in PLATFORM_EXTERNAL_DDR_ARGS
                    if not arg.startswith("-GSIM_FAST_MAINT=")
                ),
                f"-GSIM_FAST_MAINT={fast}",
                "-GMEM_SIZE_BYTES=262144",
                "-GENABLE_1G_ETH=1",
                f"-GASYNC_CPU_CLOCK={int(period_ps != 0)}",
            ),
            extra_env=(
                ("FROST_CPU_PERIOD_PS", str(period_ps)),
                ("FROST_EXPECT_HW_CACHE_INIT", str(1 - fast)),
            ),
        )
        for suffix, mode, period_ps, fast in (
            ("", "common", 0, 1),
            ("_async", "independent", 7000, 1),
            ("_async_hw_init", "independent", 7000, 0),
        )
    },
    "cluster_alias_two_fetch_progress": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cluster_alias",
        hdl_toplevel_module="cluster_alias_read_tb",
        unit_shard="g",
        description="Warm and cold DDR alias reads with one or two BRAM fetches through the cluster and SoC AXI slave",
        verilator_extra_args=("--assert",),
    ),
    "cluster_alias_redirect": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cluster_alias_redirect",
        hdl_toplevel_module="platform_top",
        unit_shard="g",
        description=(
            "Execute redirect to cold BRAM with the second fetch ahead of or behind an Svpbmt alias fill "
            "and the branch held predicted not taken until recovery"
        ),
        verilator_extra_args=(
            *PLATFORM_EXTERNAL_DDR_ARGS,
            "-GASYNC_CPU_CLOCK=0",
            str(REPOSITORY_ROOT / "verif/cocotb_tests/predict_fallthrough.vlt"),
        ),
        extra_env=(("FROST_CPU_PERIOD_PS", "0"),),
    ),
    **{
        name: CocotbRunConfig(
            python_test_module=(
                "cocotb_tests.integration.test_ddr_dma_reset,"
                "cocotb_tests.integration.test_pbmt_ddr"
                if name == "ddr_dma_reset"
                else "cocotb_tests.integration.test_ddr_dma_reset"
            ),
            hdl_toplevel_module=top,
            description=description,
            verilator_extra_args=(
                *PLATFORM_EXTERNAL_DDR_ARGS,
                f"-GMEMORY_LINK_STAGES={stages}",
            ),
            extra_env=(("FROST_DDR_RESET_LINK_STAGES", str(stages)),),
        )
        for name, top, stages, description in (
            (
                "ddr_dma_reset",
                "platform_top",
                0,
                "DDR reset at DMA request and completion edges, Svpbmt NC/IO alias reads through L2, and NC/IO/DMA writes surviving cbo.inval",
            ),
            (
                "ddr_dma_reset_link",
                "platform_top",
                1,
                "DDR reset with a staged coherent DMA link",
            ),
            (
                "ddr_dma_reset_stopped",
                "frost",
                0,
                "Cancel a buffered DDR read and recover DMA and alias traffic across a stopped clock",
            ),
        )
    },
    **{
        f"platform_ext_ddr_reset{suffix}": CocotbRunConfig(
            python_test_module=(
                "cocotb_tests.integration.test_platform_ext_ddr_reset"
                + ("_async" if period_ps else "")
            ),
            hdl_toplevel_module="platform_top",
            extra_env=(("FROST_CPU_PERIOD_PS", str(period_ps)),),
            description=(
                "Same-ID external DMA after DDR reset with a partial write, stalled R and stopped CPU clock"
                if period_ps
                else "DDR-only reset with external DMA and AXI4-Lite requests in flight "
                f"at MEMORY_LINK_STAGES={stages}"
            ),
            verilator_extra_args=(
                "--assert",
                "+define+FROST_SIM_ASSERTIONS",
                "-GUSE_BEHAVIORAL_DDR=0",
                "-GENABLE_CACHED_TIER=1",
                "-GSIM_FAST_MAINT=1",
                "-GL2_PREFETCH=0",
                "-GL1_CACHE_BYTES=4096",
                "-GL1I_CACHE_BYTES=4096",
                "-GL2_CACHE_BYTES=16384",
                f"-GASYNC_CPU_CLOCK={int(period_ps != 0)}",
                f"-GMEMORY_LINK_STAGES={stages}",
                "-GEXT_DMA_PORTS=2",
                "-GEXT_DMA_ID_BITS=4",
                "-GEXT_AXIL_WINDOW=1",
                "-GEXTERNAL_MAC=1",
            ),
        )
        for suffix, stages, period_ps in (
            ("", 0, 0),
            ("_link", 1, 0),
            ("_async", 0, 7000),
        )
    },
    "platform_fetch_tier_span": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_platform_fetch_tier_span",
        hdl_toplevel_module="platform_top",
        description="Cross-tier BRAM/DDR Sv39 fetch windows on the full SoC platform",
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GMEM_SIZE_BYTES=262144",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
            "-GL1_CACHE_BYTES=4096",
            "-GL1I_CACHE_BYTES=4096",
            "-GL2_CACHE_BYTES=16384",
        ),
    ),
    "platform_ext_dma_b_visibility": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_platform_ext_dma_b_visibility",
        hdl_toplevel_module="platform_top",
        include_in_pytest=False,
        extra_env=(("FROST_CPU_PERIOD_PS", "0"),),
        description="External DMA B after all four releases at the coherent L2",
        verilator_extra_args=(
            *PLATFORM_EXTERNAL_DDR_ARGS,
            "-GASYNC_CPU_CLOCK=0",
            "-GMEMORY_LINK_STAGES=0",
            "-GEXT_DMA_PORTS=2",
            "-GEXT_DMA_ID_BITS=4",
            "-GEXT_AXIL_WINDOW=1",
            "-GEXTERNAL_MAC=1",
            "-GL2_LINE_BYTES=32",
            str(
                REPOSITORY_ROOT
                / "verif/cocotb_tests/integration/platform_ext_dma_b_visibility.vlt"
            ),
        ),
    ),
    "soc_async_reset": CocotbRunConfig(
        python_test_module="cocotb_tests.test_async_boundary",
        required_cases=("reset_boundary", "power_on_waits_for_cpu"),
        hdl_toplevel_module="soc_top",
        app_name="hello_world",
        include_in_pytest=False,
        description="Reset drains MSI and cancels interrupted debug mirrors under backpressure",
        verilator_extra_args=(
            "-GASYNC_CPU_CLOCK=1",
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GMEM_SIZE_BYTES=262144",
        ),
    ),
    "dma_cdc_reset": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_dma_cdc_reset",
        hdl_toplevel_module="soc_top",
        unit_shard="f",
        description="DMA quiescence on the first SoC edge and reset overlap with either clock stopped",
        verilator_extra_args=(
            "--assert",
            "+define+FROST_SIM_ASSERTIONS",
            "-GASYNC_CPU_CLOCK=1",
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GEXT_DMA_PORTS=1",
            "-GEXT_DMA_ID_BITS=4",
        ),
    ),
    "frost_async_reset": CocotbRunConfig(
        python_test_module="cocotb_tests.test_async_boundary",
        hdl_toplevel_module="frost",
        app_name="hello_world",
        include_in_pytest=False,
        description="Power-on reset, stopped peers and registered CPU reset edges",
        extra_env=(("FROST_CPU_PERIOD_PS", "7000"),),
        verilator_extra_args=("-GENABLE_CACHED_TIER=0", "-GMISALIGNED_HW=0"),
    ),
    # Real-program tests on the frost toplevel.
    "branch_pred_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="branch_pred_test",
        nic_mac_clocks=False,
        description="All 45 branch and jump patterns must pass exactly once",
    ),
    "c_ext_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="c_ext_test",
        nic_mac_clocks=False,
        description="RV64C load and store cross-checks and mixed-width call IDs and link PCs",
    ),
    "cf_ext_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cf_ext_test",
        nic_mac_clocks=False,
        description="Compressed double-precision floating-point loads and stores (Zcd)",
    ),
    "pd_itt_slot2": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pd_itt_slot2",
        nic_mac_clocks=False,
        description=(
            "A not-taken PD redirect keeps its fall-through when the killed slot 2 "
            "behind the branch holds a trained indirect call"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
    ),
    "bpred_trap_pair_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bpred_trap_pair_test",
        nic_mac_clocks=False,
        description=(
            "Fetch pairing and branch prediction around trap, trap-return, WFI "
            "and reserved encodings across both slots and predictor tables"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
    ),
    "call_stress": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="call_stress",
        nic_mac_clocks=False,
        description="Ordered visits in mixed-width calls and returns, with checked printf output",
    ),
    "coremark": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="coremark",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description="Validate one CoreMark iteration and final PASS line with profiling counters disabled",
    ),
    "coremark_ddr_stack": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="coremark",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            ("COREMARK_DDR_STACK", "1"),
        ),
        description="Validate one CoreMark iteration with code, data and stack in cached DDR",
    ),
    "coremark_sv39": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="coremark",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            ("COREMARK_SV39", "1"),
        ),
        description="Validate one CoreMark iteration in U mode with 4 KiB DDR pages",
    ),
    "coremark_profile": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="coremark",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Validate one CoreMark iteration, its profiling report and final PASS line"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
        extra_env=(("FROST_EXPECT_PERF_COUNTERS", "1"),),
    ),
    **COREMARK_PRO_TESTS,
    "ddr_walk": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_walk",
        nic_mac_clocks=False,
        rerun_after_reset=False,
        description=(
            "BRAM DDR walk: zero sweep, sampled walking bits at X3 boundaries "
            "and four overlapping cold reads in a 256 KiB model"
        ),
        verilator_extra_args=(
            "-GDDR_MODEL_BYTES=262144",
            "-GDDR_MODEL_LATENCY=80",
            "-GDDR_MODEL_LATENCY_JITTER=31",
            "-GDDR_MODEL_REORDER=1",
            "-GL2_PREFETCH=0",
            "-GPERF_COUNTERS=1",
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DDDR_WALK_SIM"),
            ("COCOTB_MAX_CYCLES", "1800000"),
        ),
    ),
    "ddr_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_test",
        nic_mac_clocks=False,
        description="Cached DDR loads and stores through the cache hierarchy",
    ),
    **{
        f"pa_width_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="pa_width_test",
            nic_mac_clocks=False,
            description=(
                f"Bare CPU last usable line, low alias and code at {1 << (bits - 30)} GiB"
                + (" with a raw DDR end load fault" if 31 <= bits <= 35 else "")
            ),
            include_in_pytest=False,
            extra_env=(
                (
                    "EXTRA_CFLAGS",
                    f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"
                    + (" -DFROST_PA_CHECK_BOUNDARY" if 31 <= bits <= 35 else ""),
                ),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
            required_cases=("test_real_program",) if 31 <= bits <= 35 else (),
        )
        for bits in range(30, 38)
    },
    **{
        f"pa_vm_fetch_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="pa_vm_fetch_test",
            nic_mac_clocks=False,
            description=(
                f"Sv39 fetch of distinct low and last usable page code at {1 << (bits - 30)} GiB"
            ),
            include_in_pytest=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
            required_cases=("test_real_program",) if 31 <= bits <= 35 else (),
        )
        for bits in range(30, 38)
    },
    **{
        f"pa_dma_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="pa_dma_test",
            nic_mac_clocks=False,
            description=(
                f"Full-top coherent DMA at the {1 << (bits - 30)} GiB DDR data edge"
            ),
            include_in_pytest=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
            required_cases=("test_real_program",) if 31 <= bits <= 35 else (),
        )
        for bits in range(30, 38)
    },
    **{
        f"pa_nic_mmio_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="pa_nic_mmio_test",
            description=f"Full-top NIC RX/TX base register readback at {1 << (bits - 30)} GiB",
            include_in_pytest=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
            required_cases=("test_real_program",) if 31 <= bits <= 35 else (),
        )
        for bits in range(30, 38)
    },
    **{
        f"pa_nic_packet_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="pa_nic_packet_test",
            description=f"Full-top high-DDR coherent NIC packet loopback at {1 << (bits - 30)} GiB",
            required_cases=("test_real_program",),
            include_in_pytest=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
        )
        for bits in range(30, 38)
    },
    "cached_store_burst_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cached_store_burst_test",
        nic_mac_clocks=False,
        description=(
            "Track distinct cached bursts through installation, check every destination "
            "after FENCE.I, ECALL, SC and AMO, and verify each ECALL cause and PC"
        ),
    ),
    "full_line_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="full_line_test",
        nic_mac_clocks=False,
        description=(
            "Full-line stores end to end: gapped and partial streams, squashed "
            "stores, ordering after overlapped stores, DMA completion and data, "
            "and a DMA follower held through Release"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
        verilator_extra_args=("--assert",),
    ),
    "node_reuse_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="node_reuse_test",
        nic_mac_clocks=False,
        description=(
            "Slab-like 256-byte node reuse: memset, memcpy, cbo.zero and partial "
            "stores on nodes that share hashed L2 sets, checked against a "
            "dword shadow with explicit byte masks"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "12000000"),),
        verilator_extra_args=("--assert",),
    ),
    "node_reuse_dup_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="node_reuse_test",
        nic_mac_clocks=False,
        description=(
            "node_reuse_test with __mt_dup's node copy: two zero memsets, memcpy "
            "from the node below in the page, slot stores and a masked metadata "
            "byte in the shadow. Pages share L1D sets"
        ),
        include_in_pytest=False,
        extra_env=(("COCOTB_MAX_CYCLES", "12000000"), ("EXTRA_CFLAGS", "-DNODE_DUP")),
        verilator_extra_args=("--assert",),
    ),
    "node_reuse_test_board": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="node_reuse_test",
        nic_mac_clocks=False,
        description=(
            "node_reuse_test with 4 MiB L2, asynchronous CPU/SoC clocks, "
            "wide DDR, DDR latency jitter and reordering"
        ),
        include_in_pytest=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "12000000"),
            ("FROST_CPU_PERIOD_PS", "1500"),
            ("FROST_L2_CACHE_BYTES", "4194304"),
            ("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=36"),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "--assert",
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=36",
            "-GL2_CACHE_BYTES=4194304",
            "-GDDR_MODEL_LATENCY_JITTER=24",
            "-GDDR_MODEL_REORDER=1",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    "full_line_test_board": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="full_line_test",
        nic_mac_clocks=False,
        description=(
            "full_line_test in the VCU118 shape: 4 MiB L2, CPU clock twice the "
            "SoC clock and asynchronous to it, DDR latency jitter and reordering"
        ),
        include_in_pytest=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("FROST_CPU_PERIOD_PS", "1500"),
            ("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=36"),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "--assert",
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=36",
            "-GL2_CACHE_BYTES=4194304",
            "-GDDR_MODEL_LATENCY_JITTER=24",
            "-GDDR_MODEL_REORDER=1",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    "dma_torture": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="dma_torture",
        nic_mac_clocks=False,
        description="DMA interrupt replacement, overlapping copies, cache coherence and atomics",
    ),
    "dma_torture_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="dma_torture",
        nic_mac_clocks=False,
        description="Legacy DMA coherence and DDR-end rejection at 1 GiB",
        include_in_pytest=False,
        extra_env=(("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=30"),),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=30",),
    ),
    # Programs on the memories that the ASIC flow builds from SRAM macros
    # (FROST_SRAM_MACROS), at the ASIC flow's sizes: its L2 holds 256 KiB
    # (asic/config.mk). One build serves all. The instruction memory's
    # macros start with the app's block-RAM images (GENERATE_IMEM_INIT).
    **{
        f"{app}_sram_macros": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name=app,
            description=f"{description}, on the ASIC flow's SRAM macros",
            verilator_extra_args=(
                "+define+FROST_SRAM_MACROS",
                "-GL2_CACHE_BYTES=262144",
            ),
            extra_env=(("GENERATE_IMEM_INIT", "1"),),
            nic_mac_clocks=nic_mac_clocks,
        )
        for app, description, nic_mac_clocks in (
            (
                "isa_test",
                "Instruction checks for RV64GCB and supported extensions",
                False,
            ),
            ("ddr_test", "Cached DDR loads and stores", False),
            (
                "ddr_exec_test",
                "Cached DDR execution against BRAM and fixed answers",
                False,
            ),
            ("nic_loopback", "NIC frame loopback through DDR rings", True),
        )
    },
    "nic_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_bench",
        description="NIC benchmark ring replenishment and jumbo frames through loopback",
        extra_env=(
            ("EXTRA_CFLAGS", "-DNIC_BENCH_QUICK"),
            ("COCOTB_MAX_CYCLES", "4000000"),
        ),
    ),
    "nic_loopback": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_loopback",
        description=(
            "NIC frame loopback through DDR rings, with completion and interrupt checks"
        ),
    ),
    "nic_cmo_loopback": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_cmo_loopback",
        description="Check transmitted payloads and DMA completions while cleaning packet blocks",
    ),
    "nic_sg_loopback": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_sg_loopback",
        description=(
            "NIC scatter-gather frames (several descriptors per frame) through the loopback"
        ),
    ),
    "nic_rate": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_rate",
        description="NIC transmit rate with cold buffers against the DDR model latency",
    ),
    "nic_dma_stress": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_dma_stress",
        description=(
            "Queued NIC loopback frames overlapping 4 KiB DMA copies in plain "
            "and burst modes, with byte checks and zero MAC RX overflow"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "800000"), ("COCOTB_NUM_RUNS", "1")),
    ),
    "nic_echo": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="nic_echo",
        description=("Interrupt-driven NIC echo checked by a simulated wire peer"),
    ),
    "ddr_exec_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_exec_test",
        nic_mac_clocks=False,
        description="Cached DDR execution against BRAM and fixed answers, cold and warm",
    ),
    "ddr_smc_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_smc_test",
        nic_mac_clocks=False,
        description="Self-modifying DDR code becomes visible after fence.i",
    ),
    "smc_stale_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_stale_test",
        nic_mac_clocks=False,
        description="Rewritten code, dirty in the L1D over an older L2 copy, runs after fence.i",
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
    ),
    "fencei_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fencei_bench",
        nic_mac_clocks=False,
        description="fence.i cost for JIT-style code generation in cached DDR",
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    "fencei_jit_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fencei_jit_bench",
        nic_mac_clocks=False,
        description="fence.i and refetch cost for a JIT-style patch, fence.i and call loop",
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "11000000"),),
        verilator_extra_args=("-GSIM_FAST_MAINT=0",),
    ),
    "smc_torture": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_torture",
        nic_mac_clocks=False,
        description="Random code mutation under trained predictors, self-checking",
        extra_env=(("COCOTB_MAX_CYCLES", "6000000"),),
    ),
    "bpred_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bpred_probe",
        nic_mac_clocks=False,
        description=(
            "Check retired instructions and miss limits for first-packet returns and "
            "jumps. Measure slot-2, jump-table and correlated branches"
        ),
    ),
    "mispen_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mispen_probe",
        nic_mac_clocks=False,
        description=(
            "Check complete misprediction penalty rows, cycle and instruction "
            "progress and a positive conditional miss difference"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "1500000"),),
    ),
    "smc_predict_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_predict_test",
        nic_mac_clocks=False,
        description="Rewritten ALU instructions ignore trained return, direct, indirect and branch targets",
    ),
    "btb_mode_alias_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="btb_mode_alias_test",
        nic_mac_clocks=False,
        description=(
            "An address that holds a branch under Sv39 S-mode fetch and an addi under "
            "bare M-mode fetch, or the reverse, does not follow the other mode's BTB entry"
        ),
    ),
    "fast_btb_contract_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fast_btb_contract_test",
        nic_mac_clocks=False,
        description=(
            "Flushed BTB entries survive same-side traps and status writes with "
            "checked cycle ordering and retired mispredictions, walk-past delivers overlapped instructions "
            "unchanged, SFENCE.VMA and satp clear the BTB, and FENCE.I clears the "
            "backing BTB entry of a rewritten jump"
        ),
    ),
    "odd_halfword_pred_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="odd_halfword_pred_test",
        nic_mac_clocks=False,
        description=(
            "Odd-halfword slot-1 fast-BTB predictions, +4 odd-target handoffs, "
            "line/page-end spanning calls with a faulting second page, overlapping encodings, "
            "opposite compressed branches in one word and cross-region Sv39 calls "
            "with separate arithmetic and conditional target selection"
        ),
    ),
    "ifread_test": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_ifread_program",
        hdl_toplevel_module="frost",
        app_name="ifread_test",
        nic_mac_clocks=False,
        description="DDR refill overlap, dirty instruction sectors, fences and discarded walks",
        verilator_extra_args=("--assert",),
    ),
    "ifread_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_ifread_program",
        hdl_toplevel_module="frost",
        app_name="ifread_test",
        nic_mac_clocks=False,
        description="Instruction reader protocol with 32-byte home lines",
        verilator_extra_args=("--assert", "-GL2_LINE_BYTES=32"),
    ),
    "smc_fencei_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_fencei_test",
        nic_mac_clocks=False,
        description="Self-modifying DDR code across fence.i timing and cache-state "
        "variations",
        extra_env=(("COCOTB_MAX_CYCLES", "10000000"),),
    ),
    "ddr_heap_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_heap_test",
        nic_mac_clocks=False,
        description=(
            "Check cached DDR heap bounds and rotating page sentinels in an 8 MiB "
            "allocation before and after filling a separate 1 MiB allocation"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "800000"),),
    ),
    "ddr_mlp_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_mlp_test",
        nic_mac_clocks=False,
        description=(
            "Overlapping DDR cache misses with 4 KiB L1D/L2 caches and profiling "
            "counters, full and partial pointer chases and every stored word"
        ),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=4096",
            "-GL2_CACHE_BYTES=4096",
            "-GPERF_COUNTERS=1",
        ),
    ),
    "ddr_mlp_test_full_cache": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_mlp_test",
        nic_mac_clocks=False,
        rerun_after_reset=False,
        description=(
            "Overlapping DDR cache misses with 128 KiB L1D and 2 MiB L2 caches "
            "and eviction through hashed-set collisions. Check both chase "
            "endpoints and every stored word"
        ),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GL2_CACHE_BYTES=2097152",
            "-GPERF_COUNTERS=1",
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DDDR_MLP_FULL_CACHE=1"),
            ("COCOTB_MAX_CYCLES", "4000000"),
        ),
        include_in_pytest=False,
    ),
    "copy_pair_main_pairs": _service_capture(
        "copy_pair", "007", "clean and dirty pairs"
    ),
    "copy_pair_main_steady": _service_capture(
        "copy_pair", "018", "steady and offset streams"
    ),
    "copy_pair_main_chases": _service_capture("copy_pair", "020", "L2 and DDR chases"),
    "copy_pair_main_dma_cont": _service_capture(
        "copy_pair", "040", "continuous DMA", dma=True
    ),
    "copy_pair_main_dma_periodic": _service_capture(
        "copy_pair", "080", "timer-driven DMA", dma=True
    ),
    "copy_pair_main_strides": _service_capture(
        "copy_pair", "100", "16- and 32-byte strides"
    ),
    "dram_timing_main_chases": _service_capture(
        "dram_timing", "003", "clean and dirty DDR chases"
    ),
    "dram_timing_main_rows": _service_capture(
        "dram_timing", "00c", "row hits and conflicts"
    ),
    "dram_timing_main_refresh": _service_capture(
        "dram_timing", "010", "refresh samples"
    ),
    "dram_timing_main_banks": _service_capture(
        "dram_timing", "020", "one and seven banks"
    ),
    "ddr_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_bench",
        nic_mac_clocks=False,
        description=(
            "At 1/16 scale, check cold DDR reads, the chase, copy and write, and a second "
            "placement of each sequential and record-read loop"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
        # Include initialization and writeback of the cold inputs at slow DDR timings.
        extra_env=(
            ("EXTRA_CFLAGS", "-DDDR_BENCH_SHIFT=4"),
            ("COCOTB_MAX_CYCLES", "2500000"),
        ),
    ),
    # Dependent-load latency over 1, 3, 4 and 5 MiB working sets: shows where the
    # L2 capacity falls. The L2 size comes from FROST_VERILATOR_EXTRA_ARGS
    # (-GL2_CACHE_BYTES=...). Measurement only, not part of the pytest sweep.
    "l2_capacity_chase": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="l2_capacity_chase",
        nic_mac_clocks=False,
        rerun_after_reset=False,
        description="Dependent-load latency over working sets around the L2 capacity",
        extra_env=(("COCOTB_MAX_CYCLES", "400000000"),),
        include_in_pytest=False,
    ),
    "l2_capacity_chase_smoke": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="l2_capacity_chase",
        nic_mac_clocks=False,
        description="Bounded dependent-load cycle check with the VCU118 4 MiB L2",
        verilator_extra_args=("-GL2_CACHE_BYTES=4194304",),
        extra_env=(
            ("EXTRA_CFLAGS", "-DL2CC_SIZES_KIB=8u,16u,32u"),
            ("FROST_L2_CACHE_BYTES", "4194304"),
            ("COCOTB_MAX_CYCLES", "1000000"),
        ),
    ),
    "l2_capacity_chase_capacity": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_capacity_chase",
        hdl_toplevel_module="frost",
        app_name="l2_capacity_chase",
        nic_mac_clocks=False,
        description=(
            "Count retired pointer loads and ring DDR reads below and above "
            "L2 capacity on every boot"
        ),
        verilator_extra_args=(
            "-GL0_CACHE_DEPTH=16",
            "-GL1_CACHE_BYTES=4096",
            "-GL1I_CACHE_BYTES=4096",
            "-GL2_CACHE_BYTES=32768",
            "-GL2_PREFETCH=0",
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DL2CC_SIZES_KIB=8u,128u"),
            ("FROST_L2_CACHE_BYTES", "32768"),
            ("COCOTB_MAX_CYCLES", "3000000"),
        ),
    ),
    # The system with 32-byte L2 lines, equal to the L1s': no line-size
    # adapter and a 256-bit DDR port. Adjacent, so consecutive runs reuse one
    # build.
    "ddr_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_test",
        nic_mac_clocks=False,
        description="Full CPU cached DDR loads and stores with 32-byte L2 lines and prefetch",
        verilator_extra_args=("-GL2_LINE_BYTES=32", "-GL2_PREFETCH=1"),
    ),
    "ddr_exec_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_exec_test",
        nic_mac_clocks=False,
        description="Cached DDR execution against BRAM and fixed answers with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
    ),
    "ddr_atomic_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_atomic_test",
        nic_mac_clocks=False,
        description="Cached DDR word atomics, including sign-extended LR results and SC writes with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
    ),
    "dma_torture_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="dma_torture",
        nic_mac_clocks=False,
        description="DMA coherence with CPU caches and atomics, with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
    ),
    "ptw_coherence_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ptw_coherence_test",
        nic_mac_clocks=False,
        description="Check PMD and dirty child reads on each final Sv39 walk with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
        extra_env=(("COCOTB_MAX_CYCLES", "1000000"),),
    ),
    "smc_fencei_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_fencei_test",
        nic_mac_clocks=False,
        description="Self-modifying DDR code across fence.i, with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
        extra_env=(("COCOTB_MAX_CYCLES", "10000000"),),
    ),
    # The VCU118's 32 KiB L1I (four ways of 256 sets): fence.i over the
    # deeper flash-cleared valid bits and the instruction reader protocol.
    "smc_fencei_test_l1i32": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_fencei_test",
        nic_mac_clocks=False,
        description="Self-modifying DDR code across fence.i, with the VCU118's 32 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=32768",),
        extra_env=(("COCOTB_MAX_CYCLES", "10000000"),),
    ),
    "ifread_test_l1i32": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_ifread_program",
        hdl_toplevel_module="frost",
        app_name="ifread_test",
        nic_mac_clocks=False,
        description="Instruction reader protocol with the VCU118's 32 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=32768",),
    ),
    # Every L1I set filled, hit, patched and cleared, PA[12] pairs, an
    # over-subscribed upper set, and an Sv39 page crossing whose PA[12]
    # differs from its VA[12]; the default L1I, the VCU118's 32 KiB L1I, and
    # 32 KiB with the hardware reset sweep (256 sets) before the first fetch.
    "l1i_set_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="l1i_set_test",
        nic_mac_clocks=False,
        description="L1I sets, PA[12] pairs and an Sv39 PA[12] != VA[12] page crossing",
        extra_env=(("COCOTB_MAX_CYCLES", "4000000"),),
    ),
    "l1i_set_test_l1i32": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="l1i_set_test",
        nic_mac_clocks=False,
        description="L1I set coverage with the VCU118's 32 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=32768",),
        extra_env=(("L1I_TEST_BYTES", "32768"), ("COCOTB_MAX_CYCLES", "4000000")),
    ),
    "l1i_set_test_l1i32_hw_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="l1i_set_test",
        nic_mac_clocks=False,
        description=(
            "L1I set coverage with the 32 KiB L1I and the hardware reset sweep "
            "(SIM_FAST_MAINT=0) before the first cached fetch"
        ),
        verilator_extra_args=("-GL1I_CACHE_BYTES=32768",),
        extra_env=(
            ("L1I_TEST_BYTES", "32768"),
            ("SIM_FAST_MAINT", "0"),
            ("COCOTB_MAX_CYCLES", "4000000"),
        ),
    ),
    # Exercise the X3's 512-set hardware reset sweep before the first
    # cached fetch in each program. All three share one Verilator build.
    "smc_fencei_test_l1i64": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smc_fencei_test",
        nic_mac_clocks=False,
        description="Self-modifying DDR code across fence.i with the X3's 64 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=65536",),
        extra_env=(("SIM_FAST_MAINT", "0"), ("COCOTB_MAX_CYCLES", "10000000")),
    ),
    "ifread_test_l1i64": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_ifread_program",
        hdl_toplevel_module="frost",
        app_name="ifread_test",
        nic_mac_clocks=False,
        description="Instruction reader protocol with the X3's 64 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=65536",),
        extra_env=(("SIM_FAST_MAINT", "0"),),
    ),
    "l1i_set_test_l1i64_hw_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="l1i_set_test",
        nic_mac_clocks=False,
        description="X3 hardware reset sweep, 512 L1I sets and Sv39 PA[13:12] aliases",
        verilator_extra_args=("-GL1I_CACHE_BYTES=65536",),
        extra_env=(
            ("L1I_TEST_BYTES", "65536"),
            ("SIM_FAST_MAINT", "0"),
            ("COCOTB_MAX_CYCLES", "4000000"),
        ),
    ),
    "csr_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="csr_test",
        nic_mac_clocks=False,
        description=(
            "MPP and MIE readback across both MIE transitions, machine counter "
            "controls, HPM storage and selectors, and pure reads against independent "
            "time and exact retirement counts"
        ),
    ),
    "instret_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="instret_test",
        nic_mac_clocks=False,
        description=(
            "Exact instruction retirement counts across fences and traps, with serial "
            "TX checks"
        ),
        **UART_LINE_CHECK,
    ),
    "umode_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="umode_test",
        nic_mac_clocks=False,
        description="User-mode traps, privilege checks, and counter permissions",
    ),
    "pma_fault_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pma_fault_test",
        description=(
            "Physical-memory faults with exact instruction PCs, trap values and fault "
            "priority, and reserved device-window offsets that read zero and drop stores"
        ),
    ),
    "pma_fault_test_128g": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pma_fault_test",
        description="Check fault PCs and addresses beyond the 128 GiB DDR aperture",
        include_in_pytest=False,
        extra_env=(
            ("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=37"),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=37",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    **{
        f"pma_fault_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="pma_fault_test",
            description=f"Check fault PCs and addresses beyond the {1 << (bits - 30)} GiB DDR aperture",
            required_cases=("test_real_program",),
            include_in_pytest=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
        )
        for bits in range(31, 37)
    },
    "misaligned_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="misaligned_test",
        nic_mac_clocks=False,
        description=(
            "Misaligned loads and stores of every size and form across a doubleword, "
            "sector, line and page in cached DDR, under Sv39 through MPRV and in S and "
            "U modes (with non-adjacent physical frames in S/U and lower/upper/both-page "
            "faults), with verified timer samples in the loop and precise low BRAM traps"
        ),
    ),
    "fs_off_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fs_off_test",
        nic_mac_clocks=False,
        description=(
            "F/D, Zcd, Zfh and Zfa FS legality, state retained across Off and Initial, "
            "enabled reserved words, dirty state and halfword forwarding"
        ),
    ),
    "zicbop_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="zicbop_test",
        nic_mac_clocks=False,
        description=(
            "Zicbop: prefetch.i/r/w retire with no exception in M, S and U, "
            "on faulting, unmapped and supervisor-only addresses"
        ),
    ),
    "ddr_hpm_refill_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_hpm_refill_test",
        nic_mac_clocks=False,
        description=(
            "HPM refill workloads: guarded cold and zero warm L1I counts, "
            "event-source separation, speculation-bounded L2 scatter reads, MINH and overflow; "
            "exact request accounting is in the cache/home benches"
        ),
    ),
    "zawrs_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="zawrs_test",
        nic_mac_clocks=False,
        description=(
            "Zawrs: wrs.nto/wrs.sto in M, S and U with mstatus.TW, LR/SC "
            "around wrs.nto, and the Linux __cmpwait loop"
        ),
    ),
    "zihpm_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="zihpm_test",
        nic_mac_clocks=False,
        description=(
            "Zihpm: hpmcounter3-31 gating by mcounteren/scounteren in M, S and U, "
            "shadows of mhpmcounter, M-only and zero-only counters"
        ),
    ),
    "vec_state_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_state_test",
        nic_mac_clocks=False,
        description="Without the vector unit, mstatus.VS reads zero and vector CSRs trap",
    ),
    "svpbmt_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svpbmt_test",
        nic_mac_clocks=False,
        description=(
            "Svpbmt: PBMTE and reserved-encoding page faults, NC and IO pages over DDR "
            "(4 KiB, 2 MiB and 1 GiB), U-mode data accesses and low BRAM coherent "
            "with cacheable views, AMO/LR/SC/"
            "cbo.zero/fetch access faults, the field kept in both TLB levels, and "
            "adjacent mixed-view accesses with and without the fence/flush sequence"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    "svpbmt_test_assert": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svpbmt_test",
        nic_mac_clocks=False,
        description="Svpbmt with the cache, load-queue and store-queue assertions enabled",
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
        verilator_extra_args=("--assert",),
    ),
    "svnapot_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svnapot_test",
        nic_mac_clocks=False,
        description=(
            "Svnapot: a 64 KiB NAPOT range in S and U (loads, stores, AMOs, fetch), the "
            "second-level TLB residency, reserved N encodings, per-page remap, Svade, "
            "RSW preservation, splits across 4 KiB and 64 KiB boundaries, upper-page "
            "fault values and NC/IO aliases"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "4000000"),),
    ),
    "svnapot_test_assert": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svnapot_test",
        nic_mac_clocks=False,
        description="Svnapot with the cache, load-queue and store-queue assertions enabled",
        extra_env=(("COCOTB_MAX_CYCLES", "4000000"),),
        verilator_extra_args=("--assert",),
    ),
    "svpbmt_test_2g": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svpbmt_test",
        nic_mac_clocks=False,
        description=(
            "Svpbmt at 2 GiB, with the alias above 4 GiB: NC and IO pages of each size "
            "over both ends of DDR, PMA overrides, refused leaves, page-permission "
            "precedence and device mappings"
        ),
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "31"),),
        # The sparse DDR model reaches the top of the 2 GiB window.
        verilator_extra_args=(
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
            "-DFROST_WIDE_DDR_TEST",
            "--assert",
        ),
    ),
    "svpbmt_bus_error": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svpbmt_test",
        nic_mac_clocks=False,
        description="Svpbmt alias read/write response faults, xtval and port recovery",
        extra_env=(
            ("EXTRA_CFLAGS", "-DSVPBMT_BUS_ERRORS=1"),
            ("COCOTB_PLUSARGS", "+axi_error_check=0 +axi_rd_error_addr=3000000"),
        ),
        verilator_extra_args=("--assert",),
    ),
    "pm_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pm_test",
        nic_mac_clocks=False,
        description=(
            "Ssnpm: senvcfg.PMM WARL; U-mode and MPRV loads, stores, AMOs, LR/SC and "
            "cbo.zero through tagged pointers for PMLEN 7 and 16 under Sv39 and Bare, over "
            "DDR and BRAM; forwarding and ordering across tags; xtval of masked faults; "
            "base-offset wrap, split accesses, tagged Svpbmt NC/IO pages, SRET and "
            "mode changes under timer interrupts, including U with stores queued; "
            "delegated stval and permission faults; "
            "no masking in actual S-mode execution, M, with MXR or for fetch; "
            "the vector accesses of section L are skipped without misa.V"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "6000000"),),
    ),
    "pm_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pm_test",
        nic_mac_clocks=False,
        description=(
            "Ssnpm with the vector unit at VLEN 256: vle64.v, vse64.v, vlse64.v, vluxei32.v "
            "and vle32ff.v through tagged pointers in U and MPRV-U for PMLEN 7 and 16 under "
            "Sv39 (both halves) and Bare; unit-stride spans within and across a page, the "
            "same data through two tags, second-page and per-element faults with vstart and "
            "the transformed mtval, fault-only-first trimming and delegated stval (CLI only)"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256", "-GVECTOR_ADVERTISE=1"),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "6000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=256"),
        ),
        include_in_pytest=False,
    ),
    "pm_test_assert": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pm_test",
        nic_mac_clocks=False,
        description="Ssnpm with the cache, load-queue and store-queue assertions enabled",
        extra_env=(("COCOTB_MAX_CYCLES", "6000000"),),
        verilator_extra_args=("--assert",),
    ),
    "vec_state_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_state_test",
        nic_mac_clocks=False,
        description=(
            "Vector state with the vector unit at VLEN 256: mstatus.VS, the vector CSRs "
            "and their legality, whole-register data and guards, with misa.V advertised"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256", "-GVECTOR_ADVERTISE=1"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
    ),
    "vec_state_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_state_test",
        nic_mac_clocks=False,
        description="Vector state and whole-register data and guards at VLEN 128 (CLI only)",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
        include_in_pytest=False,
    ),
    "rva23_priv_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_priv_test",
        nic_mac_clocks=False,
        description=(
            "RVA23 T6/T8: Sstvecd BASE and trap dispatch, Sstvala exact values, "
            "Ssu64xl execution, Sscounterenw writes and access gates"
        ),
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
    ),
    "rva23_vm_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_vm_test",
        nic_mac_clocks=False,
        description=(
            "RVA23 T4/T6/T7: Ssccptr cached PTEs at all Sv39 levels, "
            "Svade A/D matrix, Sstvala page faults and Svinval DTLB/ITLB ordering"
        ),
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
    ),
    "rva23_u_exec": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_u_exec",
        description=(
            "RVA23U64 base and 33 mandatory extensions, U instruction signatures, "
            "gates and memory controls. Linux ELF and discovery checks run separately."
        ),
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "500000"),
            ("FROST_RVA23_SUITE", "rva23_u_exec"),
        ),
        required_cases=("test_real_program",),
    ),
    "rva23_u_state": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_u_state",
        description="Three U contexts must preserve register files across traps, with exact FS, VS and tagged-address controls.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            *suite_guard.BASE_RVV_ARGS,
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "600000"),
            ("FROST_RVA23_SUITE", "rva23_u_state"),
        ),
        required_cases=("test_real_program",),
    ),
    "rva23_u_mem": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_u_mem",
        description="Split scalar and vector accesses, atomic ordering, cache policy, coherent COPY and FILL and two fenced code publications use one ordered trap log.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "800000"),
            ("FROST_RVA23_SUITE", "rva23_u_mem"),
        ),
        required_cases=("test_real_program",),
    ),
    "rva23_u_edge": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_u_edge",
        description="Trap and restart checks bind original parcels, split fetch, vector page repair, fault-only-first and a partial strided-load timer retry.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            *suite_guard.BASE_RVV_ARGS,
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "1000000"),
            ("FROST_RVA23_SUITE", "rva23_u_edge"),
        ),
        required_cases=("test_real_program",),
    ),
    "walk_epoch_cross": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="walk_epoch_cross",
        description="Sv39 root and ASID changes, satp MODE 9 and 10 writes, a 64 KiB Svnapot group through an L0 rollover, Svade repair, an older load fault with a younger illegal instruction between nested supervisor and machine traps, and the privilege-stack status words use one ordered trap log.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "450000"),
            ("FROST_RVA23_SUITE", "walk_epoch_cross"),
        ),
        required_cases=("test_real_program",),
    ),
    "parcel_publish_16_32": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="parcel_publish_16_32",
        description="Aligned halfword and word code publication at page ends, same-address PBMT PMA, NC and IO changes, cache-block ownership and a fenced RAM doorbell use one ordered trap log.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "650000"),
            ("FROST_RVA23_SUITE", "parcel_publish_16_32"),
        ),
        required_cases=("test_real_program",),
    ),
    "rva23_dma_progress": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rva23_dma_progress",
        description="A coherent engine hands a payload to the hart through a flag behind a retargeted alias, a translated LR restarts after a page fault, and the engine, a timer compare and an HPM overflow reach supervisor and user continuations through APLIC and IMSIC, all in one ordered trap log.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "250000"),
            ("FROST_RVA23_SUITE", "rva23_dma_progress"),
        ),
        required_cases=("test_real_program",),
    ),
    "operand_retirement": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="operand_retirement",
        description="Counter-enable writes, overflow requests, the shadow and the pending bit are checked against a model of two counters that retire isolated supervisor and user bodies, counter reads from both modes under two enable masks, retirement timing of five dependent pairs compared across matched operand sets, and the supervisor interrupt file revoked while an identity and an overflow request are pending.",
        include_in_pytest=True,
        rerun_after_reset=True,
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "500000"),
            ("FROST_RVA23_SUITE", "operand_retirement"),
        ),
        required_cases=("test_real_program",),
    ),
    "rv64ssvnapot_ddr": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="riscv_tests",
        nic_mac_clocks=False,
        required_cases=("test_real_program",),
        include_in_pytest=False,
        description="X3 DDR p: pinned Svnapot store, wrong-frame guard and invalid N fault",
        verilator_extra_args=X3_VM_ARGS,
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            ("ENV", "p"),
            ("TEST_SRC", "riscv-tests/isa/rv64ssvnapot/napot.S"),
            ("FROST_VM_SIGNATURE", "napot"),
        ),
    ),
    "vm_retry_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vm_retry_test",
        nic_mac_clocks=False,
        required_cases=("test_real_program",),
        include_in_pytest=False,
        description=(
            "X3 DDR: Svade repair, coherent walks, scoped Svinval, Svvptc retry, "
            "Svpbmt aliases, Ssnpm and masked Supm vector restart"
        ),
        verilator_extra_args=X3_VM_ARGS,
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            ("FROST_VM_SIGNATURE", "retry"),
            ("COCOTB_MAX_CYCLES", "500000"),
        ),
    ),
    "sstvala_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sstvala_test",
        nic_mac_clocks=False,
        description=(
            "Sstvala: mtval/stval hold the faulting instruction bits for every "
            "illegal-instruction source in M, S and U, delegated and not"
        ),
    ),
    "sstvala_fault_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sstvala_fault_test",
        nic_mac_clocks=False,
        description=(
            "Sstvala: access faults from failed bus responses (loads, LR, AMOs, "
            "misaligned loads, fetches) report the virtual address in mtval/stval, "
            "bare and Sv39, in M, S and U, delegated and not. Check the configured "
            "misaligned-load probe and all 34 cases (28 without the engine)"
        ),
        extra_env=(
            (
                "COCOTB_PLUSARGS",
                "+axi_error_check=0 +axi_rd_error_addr=3000000",
            ),
        ),
    ),
    **{
        f"sysreset_test{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_sysreset",
            hdl_toplevel_module="frost",
            app_name="sysreset_test",
            nic_mac_clocks=False,
            rerun_after_reset=False,
            include_in_pytest=not suffix,
            description=(
                "SYSRESET word and halfword requests restart the program and reset "
                "hart/timer state after reloads over stale markers; invalid writes do nothing"
                + (". Check the hardware cache initialization walk." if suffix else "")
            ),
            verilator_extra_args=verilator_args,
            extra_env=(("FROST_EXPECT_HW_CACHE_INIT", "1"),) if suffix else (),
        )
        for suffix, verilator_args in (("", ()), ("_hw_init", ("-GSIM_FAST_MAINT=0",)))
    },
    "vec_state_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_state_test",
        nic_mac_clocks=False,
        description="Vector state and whole-register data and guards at VLEN 512 (CLI only)",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
        include_in_pytest=False,
    ),
    "vec_vsetvl_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vsetvl_test",
        nic_mac_clocks=False,
        description=(
            "vsetvli, vsetivli and vsetvl with the vector unit at VLEN 256: rd, vl, vtype and "
            "vstart, all policies and the 2*VLMAX boundary, distinct writebacks, immediate dispatch with "
            "s3 pending, keep forms, VS Dirty and the VS-Off trap"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
    ),
    "vec_vsetvl_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vsetvl_test",
        nic_mac_clocks=False,
        description="vsetvl* at configured VLEN 128, writebacks and immediate dispatch; CLI-only",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
        include_in_pytest=False,
    ),
    "vec_vsetvl_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vsetvl_test",
        nic_mac_clocks=False,
        description="vsetvl* at configured VLEN 512, writebacks and immediate dispatch; CLI-only",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
        include_in_pytest=False,
    ),
    **{
        f"vec_vsetvl_test_zvvm_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_vsetvl_test",
            nic_mac_clocks=False,
            description=(
                f"vsetvl* with FROST_VECTOR_ZVVM_STATE=1 (vtype fields and traps for disabled matrix/tile groups) at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_STATE=1",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_INT=0",
                "-DFROST_VECTOR_ZVVM_BF16=0",
            ),
            extra_env=(
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen} -DFROST_VECTOR_ZVVM_STATE=1"),
            ),
            include_in_pytest=False,
        )
        for vlen in (128, 256)
    },
    **{
        f"vec_bf16_test{suffix}_v{width}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_bf16_test",
            nic_mac_clocks=False,
            description=(
                "Default vector build and firmware with no BF16 overrides"
                if suffix == "_absent"
                else "BF16 retirement and port assertions with randomized memory overlap"
                if suffix == "_rolling" and width == 256
                else f"Raw BF16 words, traps, boxes and register images ({profile.row})"
            ),
            verilator_extra_args=(
                f"-GVECTOR={int(profile.vector)}",
                f"-GVLEN={width}",
                *_bf16_defines(suffix, profile),
                *(
                    ("--assert", str(REPOSITORY_ROOT / "formal/bf16_retire.sv"))
                    if suffix == "_rolling" and width == 256
                    else ()
                ),
            ),
            extra_env=(
                (
                    "EXTRA_CFLAGS",
                    " ".join(
                        [
                            f"-DBF_VECTOR={int(profile.vector)}",
                            *_bf16_defines(suffix, profile),
                        ]
                    ),
                ),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
            include_in_pytest=suffix == "_absent" and width == 256,
        )
        for suffix, profile in _BF16_ROWS.items()
        for width in (256, 512)
    },
    **{
        f"vec_dot4{suffix}_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_dot4_test",
            nic_mac_clocks=False,
            description=(
                "All seven disabled packed byte dot encodings trap in BRAM at VLEN 256"
                if disabled
                else f"Packed byte dot vv/vx results, overlaps, masks, timer IRQs, vstart resume and traps at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
                *(("-DFROST_VECTOR_DOT4=0",) if disabled else ()),
            ),
            extra_env=(
                ("EXTRA_CFLAGS", f"-DDOT_DISABLED={disabled}"),
                # Each result check transfers whole register groups. Keep
                # these images in cached DDR for the full policy sweep.
                ("FROST_COCOTB_MEM_CONFIG", "bram" if disabled else "ddr"),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
            include_in_pytest=vlen == 256,
        )
        for vlen, suffix, disabled in (
            (128, "", 0),
            (256, "", 0),
            (512, "", 0),
            (256, "_disabled", 1),
        )
    },
    # FROST_DOT_FP_PAIR selects the hardware and FROST_Q4_KERNEL the kernel.
    **{
        f"vec_dot4_q4_bench_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_dot4_q4_bench",
            nic_mac_clocks=False,
            description=(
                f"Packed 4-bit matrix-vector kernels at VLEN {vlen} in cached DDR: FP32 words and flags "
                "against a scalar reference, then cycles per 512 weights; CLI-only"
            ),
            include_in_pytest=False,
            rerun_after_reset=False,
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("VLEN", str(vlen)),
                ("FROST_COCOTB_MEM_CONFIG", "ddr"),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
        )
        for vlen in (256, 512)
    },
    # Use a fixed DDR profile for matching placements. FROST_MATRIX_COMPARE=rvv
    # builds ordinary vector schedules using the same scalar product reference.
    **{
        f"vec_matrix_bench_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_matrix_bench",
            nic_mac_clocks=False,
            description=(
                "Check packed int4, expanded int4, int8 and BF16 products with Zvvm, "
                "byte dots and BF16 widening at VLEN 256 for warm L1D, L2 and DDR, "
                "with a scalar-written int8 output control or a plain RVV comparison"
                if vlen == 256
                else "Check warm 32x128 by 128x8 matrix and vector products at VLEN 128, including a plain RVV option"
            ),
            include_in_pytest=False,
            rerun_after_reset=False,
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("FROST_COCOTB_MEM_CONFIG", "ddr"),
                ("VEC_VLEN", str(vlen)),
                ("COCOTB_MAX_CYCLES", str(limit)),
            ),
        )
        for vlen, limit in ((128, 1_000_000), (256, 5_000_000))
    },
    **{
        f"vec_dot_macs_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_dot_macs",
            nic_mac_clocks=False,
            description=(
                f"Q4_0 and Q8_0 useful MACs per cycle at VLEN {vlen}, "
                "with scalar answers and cold and warm weights (CLI only)"
            ),
            include_in_pytest=False,
            rerun_after_reset=False,
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("FROST_COCOTB_MEM_CONFIG", "bram"),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
        )
        for vlen in (256, 512)
    },
    **{
        f"vec_integer_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_integer_test",
            nic_mac_clocks=False,
            description=(
                f"Integer/fixed-point/mask/permutation instruction forms at VLEN {vlen}, "
                "including mixed-width mask and tail policies, whole moves, CSR rounding, "
                "saturation and precise scalar insert restart traps"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen}"),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
            include_in_pytest=(vlen == 256),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_fp_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_fp_test",
            nic_mac_clocks=False,
            description=(
                f"FP arithmetic, reductions, masks and conversions at VLEN {vlen}, "
                "with checks for skipped operations, scalar dependencies and discards, "
                "scalar insert restart, reserved frm, ordered flag readback and FS on FP CSR accesses"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen}"),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
            include_in_pytest=(vlen == 256),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_crypto_exec_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_crypto_exec_test",
            nic_mac_clocks=False,
            description=(
                f"Crypto element groups and carry-less multiplication at VLEN {vlen}, "
                "including restart, group capacity, reserved geometry, a vl or vstart "
                "write directly before a group, and known answers for aliased groups"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen}"),
                ("COCOTB_MAX_CYCLES", "5000000"),
            ),
            # VLEN 128 alone has SHA-512 groups across two registers and
            # groups too wide for a fractional or e64/m1 register group.
            include_in_pytest=(vlen != 512),
        )
        for vlen in (128, 256, 512)
    },
    "vec_cfg_recovery_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_cfg_recovery_test",
        nic_mac_clocks=False,
        description="Slot 5 contention and wrong-path vsetvl recovery with checked ROB wrap and branch prediction",
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=128",
            "../verif/cocotb_tests/vec_cfg_recovery.vlt",
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "10000"),),
        rerun_after_reset=False,
        include_in_pytest=False,
    ),
    **{
        f"vec_crypto_irq_test_v{vlen}_grant_{op}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_crypto_irq_test",
            nic_mac_clocks=False,
            description=f"Interrupt {op} during slot 6 contention and register writeback at VLEN {vlen}",
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
                "../verif/cocotb_tests/vector/crypto_irq.vlt",
            ),
            extra_env=(
                ("COCOTB_MAX_CYCLES", "30000"),
                ("EXTRA_CFLAGS", f"-DCRYPTO_IRQ_GRANT={f6}"),
                ("FROST_CRYPTO_IRQ_GRANT", str(f6)),
            ),
            rerun_after_reset=False,
            include_in_pytest=False,
        )
        for op, f6 in (
            ("vsha2ms", 0x2D),
            ("vsha2ch", 0x2E),
            ("vsha2cl", 0x2F),
            ("vghsh", 0x2C),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_crypto_irq_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_crypto_irq_test",
            nic_mac_clocks=False,
            description=(
                "Timer interrupts across crypto ROB-head service and engine execution "
                f"at VLEN {vlen}, handler save/change/restore, known answers, forward "
                "and reverse SHA-512 beat-gap sweeps at VLEN 128, WFI-gated and swept "
                "younger ECALLs and dependent scalar reads for both SHA widths"
            ),
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
                "../verif/cocotb_tests/vector/crypto_irq.vlt",
            ),
            extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
            rerun_after_reset=False,
            # CI runs the two disjoint case halves below concurrently across 4 cores;
            # keep the combined entry available for standalone local runs.
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_crypto_irq_test_v{vlen}_{part}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_crypto_irq_test",
            nic_mac_clocks=False,
            description=(
                f"Timer interrupts, younger ECALLs and known answers for vector crypto ({label}) "
                f"at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
                "../verif/cocotb_tests/vector/crypto_irq.vlt",
            ),
            extra_env=(
                ("COCOTB_MAX_CYCLES", "5000000"),
                ("EXTRA_CFLAGS", f"-DCRYPTO_IRQ_CASE_MASK={mask}"),
                ("FROST_CRYPTO_IRQ_CASE_MASK", mask),
            ),
            rerun_after_reset=False,
            include_in_pytest=True,
        )
        for vlen in (128, 256)
        for part, mask, label in (
            ("sha512", "0x038", "SHA-512 e64/m2"),
            ("aes_sha256", "0x1c7", "AES, CLMUL, and SHA-256 e32/m2"),
        )
    },
    **{
        f"vec_device_shield_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_device_shield_test",
            nic_mac_clocks=False,
            description=(
                "A device store and a device read at the ROB head behind a full vector "
                f"issue queue retire without waiting for the vector commit hold at VLEN "
                f"{vlen}, once each. Take a timer interrupt at the loop after each access. "
                "Check all seven dependent divides and queue pressure "
                "at access and handler retirement within 256 cycles"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("COCOTB_MAX_CYCLES", "1000000"),
                ("VEC_VLEN", str(vlen)),
                ("FROST_VEC_IRQ_LATENCY", "1"),
                ("FROST_VEC_IRQ_LATENCY_LIMIT", "256"),
            ),
            rerun_after_reset=False,
            include_in_pytest=(vlen == 256),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_csr_order_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_csr_order_test",
            nic_mac_clocks=False,
            description=(
                f"CSR reads, WAW clears and rounding snapshots after queued vector work at VLEN {vlen}"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(("COCOTB_MAX_CYCLES", "5000000"),),
            rerun_after_reset=False,
            include_in_pytest=(vlen == 256),
        )
        for vlen in (128, 256, 512)
    },
    "vec_arith_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_arith_test",
        nic_mac_clocks=False,
        description=(
            "Vector integer arithmetic through the engine at VLEN 256, checked by scalar images, identities, "
            "vmv.x.s, vcpop.m and vfirst.m"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
    ),
    "vec_arith_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_arith_test",
        nic_mac_clocks=False,
        description="Vector integer arithmetic at VLEN 128; CLI-only",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
        include_in_pytest=False,
    ),
    "vec_arith_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_arith_test",
        nic_mac_clocks=False,
        description="Vector integer arithmetic at VLEN 512; CLI-only",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
        include_in_pytest=False,
    ),
    "vec_order_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_order_test",
        nic_mac_clocks=False,
        required_cases=("test_real_program",),
        description="Vector store fences, DMA races and translated element order and restart at VLEN 128",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        include_in_pytest=False,
    ),
    **{
        f"vec_page_reuse_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_page_reuse_test",
            nic_mac_clocks=False,
            description=(
                f"Translated strided, indexed and segment runs reusing page translations at "
                f"VLEN {vlen}: page patterns, a 2 MiB leaf, an invalid-to-valid PTE retry, a "
                "lost write permission, NC fallback, the canonical boundary, per-page walk counts across five instructions and 16 timing rows"
                + (" and Sv39 S-mode address edges" if vlen == 256 else "; CLI-only")
            ),
            verilator_extra_args=(
                "--assert",
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
            ),
            rerun_after_reset=False,
            extra_env=(
                ("FROST_ACCESS_VLEN", str(vlen)),
                ("COCOTB_MAX_CYCLES", "4000000"),
            ),
            include_in_pytest=(vlen == 256),
        )
        for vlen in (128, 256, 512)
    },
    "vec_order_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_order_test",
        nic_mac_clocks=False,
        description="Vector store fences, DMA races and translated element order and restart at VLEN 256",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        include_in_pytest=True,
    ),
    "vec_order_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_order_test",
        nic_mac_clocks=False,
        required_cases=("test_real_program",),
        description="Vector store fences, DMA races and translated element order and restart at VLEN 512",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        include_in_pytest=False,
    ),
    "vec_mem_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_test",
        nic_mac_clocks=False,
        description=(
            "Unit-stride, whole-register and mask vector loads and stores at VLEN 256: "
            "geometry, masking, ordering, Zicbom/Zicboz, Sv39, bracketed MTIME, MTI in vector traffic and Bare address edges"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
    ),
    "vec_mem_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_test",
        nic_mac_clocks=False,
        description="Unit-stride, whole-register and mask vector loads/stores at VLEN 128; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        include_in_pytest=False,
    ),
    "vec_mem_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_test",
        nic_mac_clocks=False,
        description="Unit-stride, whole-register and mask vector loads/stores at VLEN 512; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        include_in_pytest=False,
    ),
    "vec_index_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_index_test",
        nic_mac_clocks=False,
        description=(
            "Indexed vector loads and stores at VLEN 256: geometry, masks, register overlap, "
            "precise faults and resumption, scalar ordering, pointer masking and mid-gather timer interrupts"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        rerun_after_reset=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=256"),
        ),
    ),
    "vec_index_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_index_test",
        nic_mac_clocks=False,
        description="Indexed vector loads and stores at VLEN 128; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        rerun_after_reset=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=128"),
        ),
        include_in_pytest=False,
    ),
    "vec_index_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_index_test",
        nic_mac_clocks=False,
        description="Indexed vector loads and stores at VLEN 512; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        rerun_after_reset=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=512"),
        ),
        include_in_pytest=False,
    ),
    **{
        f"vec_ff_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_ff_test",
            nic_mac_clocks=False,
            description=(
                f"Fault-only-first vector loads at VLEN {vlen} with full destination "
                "and guard checks across m8 trims, element 0 traps, vstart, masks and segments"
            ),
            verilator_extra_args=("--assert", "-GVECTOR=1", f"-GVLEN={vlen}"),
            rerun_after_reset=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen}"),
                ("COCOTB_MAX_CYCLES", "8000000"),
            ),
            include_in_pytest=(vlen == 256),
        )
        for vlen in (256, 128, 512)
    },
    "vec_segment_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_segment_test",
        nic_mac_clocks=False,
        description=(
            "Segment vector loads and stores at VLEN 256: unit-stride, strided and indexed "
            "addressing, field layout, masks, precise faults and resumption, overlapping store bytes and guards"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
    ),
    "vec_segment_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_segment_test",
        nic_mac_clocks=False,
        description="Segment vector loads and stores at VLEN 128; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
        include_in_pytest=False,
    ),
    "vec_segment_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_segment_test",
        nic_mac_clocks=False,
        description="Segment vector loads and stores at VLEN 512; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
        include_in_pytest=False,
    ),
    "vec_stride_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_stride_test",
        nic_mac_clocks=False,
        description=(
            "Strided vector loads and stores at VLEN 256: geometry, masks, precise faults and "
            "resumption, scalar ordering, pointer masking, mid-load timer interrupts and "
            "unmasked stride-8 word loads"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        rerun_after_reset=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=256"),
        ),
    ),
    "vec_stride_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_stride_test",
        nic_mac_clocks=False,
        description="Strided vector loads and stores at VLEN 128; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        rerun_after_reset=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=128"),
        ),
        include_in_pytest=False,
    ),
    "vec_stride_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_stride_test",
        nic_mac_clocks=False,
        description="Strided vector loads and stores at VLEN 512; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        rerun_after_reset=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "8000000"),
            ("EXTRA_CFLAGS", "-DVEC_VLEN=512"),
        ),
        include_in_pytest=False,
    ),
    "vec_vstart_reload_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vstart_reload_test",
        nic_mac_clocks=False,
        description="Memory clears vstart before all 16 arithmetic lanes across configuration/CSR reload; VLEN 128",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
        include_in_pytest=False,
    ),
    "vec_vstart_reload_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vstart_reload_test",
        nic_mac_clocks=False,
        description="Memory clears vstart before all 16 arithmetic lanes across configuration/CSR reload; VLEN 256",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
        include_in_pytest=True,
    ),
    "vec_vstart_reload_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vstart_reload_test",
        nic_mac_clocks=False,
        description="Memory clears vstart before all 16 arithmetic lanes across configuration/CSR reload; VLEN 512",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
        include_in_pytest=False,
    ),
    "vec_vstart_irq_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vstart_irq_test",
        nic_mac_clocks=False,
        description=(
            "M-mode and S-mode interrupts during strided, indexed and segment vector "
            "loads and stores, plus fault-only-first loads. Checks vstart, prestart preservation, "
            "bounded latency on every delivery, three-interrupt restart and fault agreement at VLEN 256"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
    ),
    "vec_vstart_irq_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vstart_irq_test",
        nic_mac_clocks=False,
        description="Mid-run vector memory interrupt resumption at VLEN 128; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
        include_in_pytest=False,
    ),
    "vec_vstart_irq_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vstart_irq_test",
        nic_mac_clocks=False,
        description="Mid-run vector memory interrupt resumption at VLEN 512; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
        include_in_pytest=False,
    ),
    "vec_uncached_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_uncached_test",
        nic_mac_clocks=False,
        description=(
            "Uncached vector loads and stores across low BRAM, FIFO0/FIFO1/MTIME, "
            "Svpbmt NC/IO, low-BRAM L0 coherence and LR/SC, faults, and mid-run "
            "timer interrupts; VLEN 256"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
    ),
    "vec_uncached_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_uncached_test",
        nic_mac_clocks=False,
        description="Uncached vector loads and stores at VLEN 128; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=128"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
        include_in_pytest=False,
    ),
    "vec_uncached_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_uncached_test",
        nic_mac_clocks=False,
        description="Uncached vector loads and stores at VLEN 512; CLI-only",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=512"),
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
        include_in_pytest=False,
    ),
    "vec_uncached_grant_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_uncached_grant_test",
        nic_mac_clocks=False,
        description=(
            "Buffered scalar low-BRAM stores immediately before uncached vector "
            "loads and stores across forms and widths, checking drain and one transfer per beat after the registered "
            "uncached-port grant; VLEN 256"
        ),
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=256",
        ),
        rerun_after_reset=False,
        extra_env=(
            ("FROST_ACCESS_VLEN", "256"),
            ("COCOTB_MAX_CYCLES", "2000000"),
        ),
    ),
    "vec_uncached_grant_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_uncached_grant_test",
        nic_mac_clocks=False,
        description="Buffered scalar store before uncached vector accesses at VLEN 128; CLI-only",
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=128",
        ),
        rerun_after_reset=False,
        extra_env=(
            ("FROST_ACCESS_VLEN", "128"),
            ("COCOTB_MAX_CYCLES", "2000000"),
        ),
        include_in_pytest=False,
    ),
    "vec_uncached_grant_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_uncached_grant_test",
        nic_mac_clocks=False,
        description="Buffered scalar store before uncached vector accesses at VLEN 512; CLI-only",
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=512",
        ),
        rerun_after_reset=False,
        extra_env=(
            ("FROST_ACCESS_VLEN", "512"),
            ("COCOTB_MAX_CYCLES", "2000000"),
        ),
        include_in_pytest=False,
    ),
    **{
        f"vec_alloc_fault_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_alloc_fault_test",
            nic_mac_clocks=False,
            description=(
                f"Full-core vector allocation-fault completion at VLEN {vlen}: "
                "arithmetic, crypto, FP scalar operands and scalar results trap "
                "under vill, nonzero vstart, reserved SEW and frm"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen}"),
                ("COCOTB_MAX_CYCLES", "100000"),
            ),
            include_in_pytest=(vlen == 256),
        )
        for vlen in (128, 256, 512)
    },
    "vec_vtype_handoff_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vtype_handoff_test",
        nic_mac_clocks=False,
        description="Check every vadd lane immediately after register-form vsetvl from reset vill at VLEN 128",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
        include_in_pytest=False,
    ),
    "vec_vtype_handoff_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vtype_handoff_test",
        nic_mac_clocks=False,
        description="Check every vadd lane immediately after register-form vsetvl from reset vill at VLEN 256",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
        include_in_pytest=True,
    ),
    "vec_vtype_handoff_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_vtype_handoff_test",
        nic_mac_clocks=False,
        description="Check every vadd lane immediately after register-form vsetvl from reset vill at VLEN 512",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
        include_in_pytest=False,
    ),
    "vec_source_eew_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_source_eew_test",
        nic_mac_clocks=False,
        description="Masked v0, mixed-EEW and reserved broadcast traps preserve destination, vstart and VS; VLEN 128",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
        include_in_pytest=False,
    ),
    "vec_source_eew_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_source_eew_test",
        nic_mac_clocks=False,
        description="Masked v0, mixed-EEW and reserved broadcast traps preserve destination, vstart and VS; VLEN 256",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
        include_in_pytest=True,
    ),
    "vec_source_eew_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_source_eew_test",
        nic_mac_clocks=False,
        description="Masked v0, mixed-EEW and reserved broadcast traps preserve destination, vstart and VS; VLEN 512",
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
        include_in_pytest=False,
    ),
    "vec_mem_reserved_forms_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_reserved_forms_test",
        nic_mac_clocks=False,
        description=(
            "Unit-stride and whole-register legality, trap PCs and state preservation at VLEN 128"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        include_in_pytest=False,
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=128"),),
    ),
    "vec_mem_reserved_forms_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_reserved_forms_test",
        nic_mac_clocks=False,
        description=(
            "Unit-stride and whole-register legality, trap PCs and state preservation at VLEN 256"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        include_in_pytest=True,
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),),
    ),
    "vec_mem_reserved_forms_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_reserved_forms_test",
        nic_mac_clocks=False,
        description=(
            "Unit-stride and whole-register legality, trap PCs and state preservation at VLEN 512"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        include_in_pytest=False,
        extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=512"),),
    ),
    "vec_mem_reserved_forms_test_zvvm_tile_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_reserved_forms_test",
        nic_mac_clocks=False,
        description=(
            "Unit-stride and whole-register legality with FROST_VECTOR_ZVVM_TILE=1 "
            "(256 legal tile encodings execute, illegal overrides and other mew=1 trap) at VLEN 256"
        ),
        verilator_extra_args=(
            "-GVECTOR=1",
            "-GVLEN=256",
            "-DFROST_VECTOR_ZVVM_TILE=1",
            "-DFROST_VECTOR_ZVVM_INT=0",
            "-DFROST_VECTOR_ZVVM_BF16=0",
        ),
        extra_env=(
            (
                "EXTRA_CFLAGS",
                "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_TILE=1",
            ),
        ),
        include_in_pytest=True,
    ),
    **{
        f"vec_matrix_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_matrix_test",
            nic_mac_clocks=False,
            description=(
                f"VLEN {vlen}: The matrix test checks the available integer and BF16 "
                "products, register groups, tails, illegal instructions, BF16 rounding "
                "and flag ordering, m2 traps with full register readback and timer interrupts"
            ),
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(
                ("FROST_COCOTB_MEM_CONFIG", "ddr"),
                ("EXTRA_CFLAGS", f"-DVEC_VLEN={vlen}"),
            ),
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_tile_lsu_test_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_tile_lsu_test",
            nic_mac_clocks=False,
            description=(
                f"Zvvm 0.9.0 tile load/store (vmtl/vmts/vmttl/vmtts) geometries, linear spans, "
                f"uncached BRAM, Sv39/Svpbmt, faults and timer IRQ resume at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
            ),
            extra_env=(
                (
                    "EXTRA_CFLAGS",
                    f"-DVEC_VLEN={vlen}",
                ),
            ),
            include_in_pytest=vlen != 512,
        )
        for vlen in (128, 256, 512)
    },
    "vec_mem_source_eew_test_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_source_eew_test",
        nic_mac_clocks=False,
        description=(
            "Mixed-width vector memory source traps, DDR lanes and accepted MTIME reads; "
            "VLEN 128"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
        extra_env=(("FROST_ACCESS_VLEN", "128"),),
        include_in_pytest=False,
    ),
    "vec_mem_source_eew_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_source_eew_test",
        nic_mac_clocks=False,
        description=(
            "Mixed-width vector memory source traps, DDR lanes and accepted MTIME reads; "
            "VLEN 256"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256"),
        extra_env=(("FROST_ACCESS_VLEN", "256"),),
        include_in_pytest=True,
    ),
    "vec_mem_source_eew_test_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_mem_source_eew_test",
        nic_mac_clocks=False,
        description=(
            "Mixed-width vector memory source traps, DDR lanes and accepted MTIME reads; "
            "VLEN 512"
        ),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=512"),
        extra_env=(("FROST_ACCESS_VLEN", "512"),),
        include_in_pytest=False,
    ),
    "cbo_zero_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_test",
        nic_mac_clocks=False,
        description=(
            "Zicboz cbo.zero: 64-byte zeroing, adjacent CBZE writes/privilege returns, "
            "both-sector LR/SC invalidation, store faults with mtval = rs1"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    "cbo_zero_test_assert": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_test",
        nic_mac_clocks=False,
        description=(
            "cbo.zero with the cache, load-queue and store-queue assertions enabled"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
        verilator_extra_args=("--assert",),
    ),
    "probe_zero_twin": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="probe_zero_twin",
        nic_mac_clocks=False,
        description=(
            "Upper-sector loads behind a cbo.zero whose second store-buffer record "
            "waits, with cached loads launched during the store-queue probe and "
            "assertions enabled"
        ),
        verilator_extra_args=("--assert", "-GLQ_PROBE_LAUNCH=1"),
    ),
    "cbo_zero_test_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_test",
        nic_mac_clocks=False,
        description="cbo.zero with 32-byte L2 lines and assertions enabled",
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
        verilator_extra_args=("--assert", "-GL2_LINE_BYTES=32"),
    ),
    "rvy_inva_jump": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rvy_inva_jump",
        nic_mac_clocks=False,
        description=(
            "Check noncanonical Sv39 transfers, Bare access faults and fetch "
            "at capability bounds in the hybrid build."
        ),
        include_in_pytest=False,
        rerun_after_reset=False,
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"), ("FROST_PURECAP", "0")),
        verilator_extra_args=("--assert",),
    ),
    "svpbmt_cmo_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svpbmt_cmo_test",
        nic_mac_clocks=False,
        description=(
            "cbo.clean, cbo.flush and cbo.inval through cacheable, NC and IO views of "
            "a DDR line whose cacheable copy is dirty: no trap; all three write the "
            "predicted line to DDR through successful B before CMO done and keep it in every view. "
            "NC and IO stores reloaded through the same mapping and a finished coherent DMA write survive fence, "
            "cbo.inval, fence and reload while writing back to DDR. Adjacent CMO/load pairs exercise "
            "all nine PMA, NC and IO mapping combinations; nine hashed-set eviction "
            "windows check the DDR address, strobes, data, response and reload. CBIE must read 3"
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DEXPECT_CBIE=3"),
            ("COCOTB_MAX_CYCLES", "3000000"),
            ("FROST_CMO_DDR_CHECK", "1"),
            ("FROST_CMO_DDR_MIN_WINDOWS", "30"),
            ("FROST_CMO_DDR_MIN_EVICTIONS", "9"),
        ),
        verilator_extra_args=("--assert",),
    ),
    "cbo_mgmt_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_mgmt_test",
        nic_mac_clocks=False,
        description=(
            "Zicbom dirty-line write-back on cbo.clean, cbo.flush and cbo.inval, CBCFE and "
            "CBIE gates in S and U, CBIE WARL (11 reads back 11), finished coherent DMA write "
            "surviving cbo.inval, translation faults, device access, atomic and interrupt ordering"
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DEXPECT_CBIE=3"),
            ("COCOTB_MAX_CYCLES", "3000000"),
        ),
    ),
    "cbo_mgmt_test_assert": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_mgmt_test",
        nic_mac_clocks=False,
        description="Zicbom flush-on-inval with CBIE=3 readback and the cache, load-queue and store-queue assertions enabled",
        extra_env=(
            ("EXTRA_CFLAGS", "-DEXPECT_CBIE=3"),
            ("COCOTB_MAX_CYCLES", "3000000"),
        ),
        verilator_extra_args=("--assert",),
    ),
    "cbo_zero_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_bench",
        nic_mac_clocks=False,
        description=(
            "Time sd and cbo.zero on 64 KiB and 1 MiB of poisoned DDR, flushed "
            "and warm. Check every dword after timing"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "40000000"),),
    ),
    "store_fill_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="store_fill_bench",
        nic_mac_clocks=False,
        description=(
            "Cycles to write 64 KiB of cached DDR, cold and checked for L1D misses/L2 hits, "
            "with memset, copy_from_user, partial-line, interleaved-load and cbo.zero streams. "
            "Check untouched bytes against known backgrounds in both passes"
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "40000000"),
            ("EXTRA_CFLAGS", "-DSTORE_BENCH_CHECK_RESIDENCY"),
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1", "--assert"),
    ),
    "store_fill_bench_board": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="store_fill_bench",
        nic_mac_clocks=False,
        description=(
            "store_fill_bench in the VCU118 shape: 4 MiB L2, CPU clock twice the "
            "SoC clock and asynchronous to it, DDR latency jitter and reordering"
        ),
        include_in_pytest=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "40000000"),
            ("FROST_CPU_PERIOD_PS", "1500"),
            ("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=36"),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=36",
            "-GL2_CACHE_BYTES=4194304",
            "-GDDR_MODEL_LATENCY_JITTER=24",
            "-GDDR_MODEL_REORDER=1",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    "cbo_zero_pages": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_pages",
        nic_mac_clocks=False,
        description=(
            "Linux clear_page with cbo.zero in S-mode under Sv39: superpage and "
            "4 KiB mappings, required L2 eviction write-backs in every round, "
            "full zero and freelist images before and after flush, fresh page-table pages"
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "6000000"),
            ("FROST_CMO_DDR_CHECK", "1"),
            ("FROST_CMO_DDR_MIN_EVICTIONS", "32"),
        ),
        verilator_extra_args=("--assert",),
    ),
    "cbo_zero_pages_board": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_pages",
        nic_mac_clocks=False,
        description=(
            "cbo_zero_pages in the VCU118 shape: 4 MiB L2, CPU clock twice the "
            "SoC clock and asynchronous to it, DDR latency jitter and reordering. "
            "Compare every block's final DDR write after set eviction"
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "6000000"),
            ("FROST_CMO_DDR_CHECK", "1"),
            ("FROST_CMO_DDR_MIN_EVICTIONS", "32"),
            ("FROST_L2_CACHE_BYTES", "4194304"),
            ("FROST_CPU_PERIOD_PS", "1500"),
            (
                "EXTRA_CFLAGS",
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=36 -DCBO_PAGES_CHECK_DDR",
            ),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "--assert",
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=36",
            "-GL2_CACHE_BYTES=4194304",
            "-GDDR_MODEL_LATENCY_JITTER=24",
            "-GDDR_MODEL_REORDER=1",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    "cbo_zero_pages_board_ddr": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_pages",
        nic_mac_clocks=False,
        description=(
            "cbo_zero_pages_board with the whole program in cached DDR, fetched "
            "through the L1I as kernel text is, on a shorter page schedule"
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "6000000"),
            ("FROST_CMO_DDR_CHECK", "1"),
            ("FROST_CMO_DDR_MIN_EVICTIONS", "12"),
            ("FROST_L2_CACHE_BYTES", "4194304"),
            ("FROST_CPU_PERIOD_PS", "1500"),
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            (
                "EXTRA_CFLAGS",
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=36 -DCBO_PAGES_ALIAS=8 "
                "-DCBO_PAGES_ROUNDS=6 -DCBO_PAGES_PT_PAGES=8",
            ),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "--assert",
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=36",
            "-GL2_CACHE_BYTES=4194304",
            "-GDDR_MODEL_LATENCY_JITTER=24",
            "-GDDR_MODEL_REORDER=1",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    "cbo_zero_pages_thrash": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_pages",
        nic_mac_clocks=False,
        description=(
            "cbo_zero_pages in the VCU118 shape with Modified upper sectors that "
            "loads behind clear_page evict while the blocks' records are in "
            "flight, and 32-byte freelist objects"
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "6000000"),
            ("FROST_CMO_DDR_CHECK", "1"),
            ("FROST_CMO_DDR_MIN_EVICTIONS", "8"),
            ("FROST_L2_CACHE_BYTES", "4194304"),
            ("FROST_CPU_PERIOD_PS", "1500"),
            (
                "EXTRA_CFLAGS",
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=36 -DCBO_PAGES_ALIAS=8 "
                "-DCBO_PAGES_ROUNDS=4 -DCBO_PAGES_PT_PAGES=4 -DCBO_PAGES_OBJ=32ul "
                "-DCBO_PAGES_THRASH=1",
            ),
            *_EXTERNAL_TAG_ENV,
        ),
        verilator_extra_args=(
            "--assert",
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=36",
            "-GL2_CACHE_BYTES=4194304",
            "-GDDR_MODEL_LATENCY_JITTER=24",
            "-GDDR_MODEL_REORDER=1",
            *_EXTERNAL_TAG_ARGS,
        ),
    ),
    "cbo_zero_pages_thrash_sync": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="cbo_zero_pages",
        nic_mac_clocks=False,
        description=(
            "cbo_zero_pages_thrash with one clock, the 2 MiB L2 and the in-order "
            "DDR model"
        ),
        extra_env=(
            ("COCOTB_MAX_CYCLES", "6000000"),
            ("FROST_CMO_DDR_CHECK", "1"),
            ("FROST_CMO_DDR_MIN_EVICTIONS", "8"),
            ("FROST_L2_CACHE_BYTES", "2097152"),
            (
                "EXTRA_CFLAGS",
                "-DCBO_PAGES_ALIAS=8 -DCBO_PAGES_ROUNDS=4 -DCBO_PAGES_PT_PAGES=4 "
                "-DCBO_PAGES_OBJ=32ul -DCBO_PAGES_THRASH=1",
            ),
        ),
        verilator_extra_args=("--assert",),
    ),
    "vm_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vm_test",
        nic_mac_clocks=False,
        description=(
            "Sv39 translation and permissions, including precise Bare and Sv39 device-hole stores"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    **{
        f"vm_test_{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vm_test",
            nic_mac_clocks=False,
            description=(
                f"Sv39 last usable word and raw DDR-end walker fault at {1 << (bits - 30)} GiB"
            ),
            required_cases=("test_real_program",),
            include_in_pytest=False,
            extra_env=(
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}"),
                ("COCOTB_MAX_CYCLES", "3000000"),
                *(_EXTERNAL_TAG_ENV if bits > 31 else ()),
            ),
            verilator_extra_args=(
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                *(_EXTERNAL_TAG_ARGS if bits > 31 else ()),
            ),
        )
        for bits in range(31, 38)
    },
    "slot2_fault_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="slot2_fault_test",
        nic_mac_clocks=False,
        description=("Precise fetch faults on the second instruction of a pair"),
    ),
    "slot2_tage_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="slot2_tage_bench",
        nic_mac_clocks=False,
        description=(
            "Calibrate the miss counter and bound slot-2 mispredictions for both "
            "taken and not-taken overrides"
        ),
    ),
    "itlb_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="itlb_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Sv39 instruction fetch in supervisor and user modes, including cached DDR"
        ),
        # Case Z repeats L1I eviction and SFENCE with dirty data in L1D.
        extra_env=(("COCOTB_MAX_CYCLES", "20000000"),),
    ),
    "itlb_test_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="itlb_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description="Sv39 instruction fetch and bare out-of-range fault at 1 GiB DDR",
        include_in_pytest=False,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "20000000"),
            ("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=30"),
        ),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=30",),
    ),
    "vec_debug_partial": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_debug_partial",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "Debug Mode partial vector loads dirty mstatus.VS, mid-run haltreq/"
            "dret resumption with vstart, and single-step over strided loads, stores and an FP add"
        ),
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
    ),
    "debug_test": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "JTAG debug control, register and memory access, stepping (including "
            "branch pairs, waits, tagged PCs, fetch faults, misalignment, U pointer masking and M/S/U EBREAK "
            "routing, MRET and SRET with a pending interrupt), program-buffer wait and counter "
            "behavior, absent trigger CSRs, precise halts "
            "(including a pending ebreak and a stalled device read), WFI halt and resume, "
            "a resume ended by the DRET of a program a deactivation left running, "
            "and reset during debug operations"
        ),
    ),
    "debug_fence_test": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_fence",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "Program-buffer BRAM and cached patches, isolated mirror slots and pressure, FENCE.I, "
            "sibling stores and a core reset with a Debug-Mode write buffered"
        ),
    ),
    "debug_fence_async": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_fence",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "BRAM and cached patches, mirror pressure and sibling stores across asynchronous clocks"
        ),
        include_in_pytest=False,
        extra_env=(("FROST_CPU_PERIOD_PS", "7000"),),
    ),
    "debug_progbuf_btb_test": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_progbuf_btb",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "Program-buffer branch rewrites with a delayed instruction fill and "
            "a simultaneous slice write run each replacement once, and no backing "
            "BTB or ITTAGE hit reaches PD in Debug Mode"
        ),
        verilator_extra_args=("../verif/cocotb_tests/debug_progbuf.vlt",),
    ),
    "debug_progbuf": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_progbuf",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "Abstract register transfers, full-width ddata operations after a narrow read, "
            "data and program autoexec, program-buffer breaks and exceptions, Debug Mode WFI, "
            "virtual memory, and device ordering"
        ),
        verilator_extra_args=("../verif/cocotb_tests/debug_progbuf.vlt",),
    ),
    # Capability startup initializes the PCC permissions this debug test uses.
    "debug_rvy_test": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_rvy",
        hdl_toplevel_module="frost",
        app_name="hello_world",
        description=(
            "RVY: capability-wide abstract access to registers, dpc and capability CSRs"
        ),
        include_in_pytest=False,
        rerun_after_reset=False,
        extra_env=(("FROST_PURECAP", "1"),),
    ),
    "debug_openocd_test": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_openocd",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        description=(
            "OpenOCD and GDB sessions skip for missing tools unless FROST_REQUIRE_OPENOCD=1"
        ),
    ),
    # fpga/debug/cache_counters.py through OpenOCD against a program with L2
    # write fills, which 4 KiB caches make quick.
    "cache_counters_openocd": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_cache_counters_openocd",
        hdl_toplevel_module="frost",
        app_name="cache_counter_target",
        description=(
            "Cache profiling counters read over JTAG while a program runs "
            "(missing OpenOCD skips unless FROST_REQUIRE_OPENOCD=1)"
        ),
        verilator_extra_args=_OPENOCD_CACHE_MODEL_ARGS,
    ),
    # The debug-port check of fpga/hw_regression.py (fpga/debug/hw_debug_check.tcl)
    # through OpenOCD against the simulated core.
    "hw_debug_check_openocd": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_hw_debug_check_openocd",
        hdl_toplevel_module="frost",
        app_name="cache_counter_target",
        description=(
            "Debug-port hard reset, halt, dpc and resume checks on the "
            "simulated core (missing OpenOCD skips unless FROST_REQUIRE_OPENOCD=1)"
        ),
        verilator_extra_args=_OPENOCD_CACHE_MODEL_ARGS,
    ),
    "satp_drain_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="satp_drain_test",
        nic_mac_clocks=False,
        description=(
            "Check DDR installation before CSR retirement, SUM flushes and Bare-to-Bare satp flushes"
        ),
    ),
    "sum_toggle_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sum_toggle_test",
        nic_mac_clocks=False,
        description=(
            "S-mode SUM and MXR toggles keep TLB entries and apply the live bits"
        ),
    ),
    "asid_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="asid_test",
        nic_mac_clocks=False,
        description=(
            "satp.ASID, global pages, SFENCE.VMA forms, and immediate Svvptc PTE-store retry"
        ),
    ),
    "svinval_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="svinval_test",
        nic_mac_clocks=False,
        description=(
            "Svinval selective sinval.vma forms, batched PTE updates, TVM and U-mode rules"
        ),
    ),
    "ssstateen_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ssstateen_test",
        nic_mac_clocks=False,
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
        description=(
            "Smstateen/Ssstateen reset, all CSR forms and WARL bits, M/S/U "
            "access gates, AIA selectors and denied-access side effects"
        ),
    ),
    "imsic_csr_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="imsic_csr_test",
        nic_mac_clocks=False,
        extra_env=(("COCOTB_MAX_CYCLES", "1500000"),),
        description="AIA CSR legality, indirect registers, claims, SEIP updates, aliases and topi priority",
    ),
    "imsic_msi_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="imsic_msi_test",
        nic_mac_clocks=False,
        description=(
            "IMSIC MSI stores, access sizes, byte orders, fixed priority under "
            "repeated claims, translated access and trap claims"
        ),
    ),
    "timer_replay_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="timer_replay_test",
        nic_mac_clocks=False,
        description="Timer interrupt overlaps coherent DMA replay and committed-store drain",
    ),
    "imsic_collision_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="imsic_collision_test",
        nic_mac_clocks=False,
        description=(
            "APLIC MSI bursts overlap IMSIC claims and pending-bit clears; "
            "a final marker checks delivery and complete draining"
        ),
    ),
    "imsic_aplic_coexist_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="imsic_aplic_coexist_test",
        nic_mac_clocks=False,
        description="IMSIC and APLIC UART/DMA direct delivery coexistence and MSI forwarding",
    ),
    "aplic_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="aplic_test",
        nic_mac_clocks=False,
        description=(
            "APLIC direct delivery, delegation, claims and 32-bit access enforcement"
        ),
    ),
    "ptw_recovery_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ptw_recovery_test",
        nic_mac_clocks=False,
        description=(
            "Observe wrong-path walk replies after branch kills and discarded reads at SFENCE. "
            "Check independent and branch-dependent replacement loads"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "12000000"),),
    ),
    "ptw_bus_fault_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ptw_bus_fault_test",
        nic_mac_clocks=False,
        description=(
            "Trace both failed sectors through release and check precise interior PTE faults. "
            "Require successful repaired walks"
        ),
        extra_env=(
            (
                "COCOTB_PLUSARGS",
                "+axi_error_check=0 +axi_rd_error_addr=3000000",
            ),
        ),
    ),
    "ptw_fetch_bus_error_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bus_error_test",
        nic_mac_clocks=False,
        description="Fetch PTE read errors at all Sv39 levels and across an instruction page boundary",
        extra_env=(
            ("EXTRA_CFLAGS", "-DBUS_ERROR_CASE=FETCH_WALK"),
            ("COCOTB_PLUSARGS", "+axi_error_check=0 +axi_rd_error_addr=3000000"),
        ),
    ),
    "ptw_misaligned_bus_error_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bus_error_test",
        nic_mac_clocks=False,
        description="Misaligned load and store PTE read errors report the upper page and preserve data",
        extra_env=(
            ("EXTRA_CFLAGS", "-DBUS_ERROR_CASE=MISALIGNED_WALK"),
            ("COCOTB_PLUSARGS", "+axi_error_check=0 +axi_rd_error_addr=3000000"),
        ),
    ),
    "vec_ptw_bus_error_test_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bus_error_test",
        nic_mac_clocks=False,
        description="Vector upper-page PTE read errors report vstart or trim vl for fault-only-first",
        verilator_extra_args=("--assert", "-GVECTOR=1", "-GVLEN=256"),
        extra_env=(
            ("EXTRA_CFLAGS", "-DBUS_ERROR_CASE=VECTOR_WALK"),
            ("COCOTB_PLUSARGS", "+axi_error_check=0 +axi_rd_error_addr=3000000"),
        ),
    ),
    "l2_prefetch_bus_error_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bus_error_test",
        nic_mac_clocks=False,
        description="L2 prefetch errors reach the DDR counters and a subsequent demand faults",
        extra_env=(
            ("EXTRA_CFLAGS", "-DBUS_ERROR_CASE=PREFETCH_COUNTERS"),
            ("COCOTB_PLUSARGS", "+axi_error_check=0 +axi_rd_error_addr=3000540"),
        ),
    ),
    "memerr_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="memerr_test",
        nic_mac_clocks=False,
        description=(
            "Repeated precise DDR read faults, also after interrupts for the same error, "
            "ECC/APLIC reporting, and fatal cached writeback error"
        ),
        extra_env=(
            (
                "COCOTB_PLUSARGS",
                "+axi_error_check=0 +axi_rd_error_addr=1000000 "
                "+axi_wr_error_addr=2000000",
            ),
            # The hybrid RVY build runs the same RV64 program.
            ("FROST_PURECAP", "0"),
        ),
    ),
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.integration.test_memerr_ddr_reads",
            required_cases=(name,),
            hdl_toplevel_module="frost",
            app_name=app,
            include_in_pytest=app is None,
            description=description,
            verilator_extra_args=(
                "--assert",
                "-GUSE_BEHAVIORAL_DDR=0",
                "-GENABLE_CACHED_TIER=1",
                "-GSIM_FAST_MAINT=1",
                "-GL2_PREFETCH=0",
                "-GL1_CACHE_BYTES=4096",
                "-GL1I_CACHE_BYTES=4096",
                "-GL2_CACHE_BYTES=16384",
            ),
            extra_env=(
                ("COCOTB_TEST_FILTER", f"{name}$"),
                ("FROST_COCOTB_MEM_CONFIG", "bram"),
            ),
            rerun_after_reset=False,
            nic_mac_clocks=False,
        )
        for name, app, description in (
            (
                "test_memerr_decerr_rd_preserved_retry",
                None,
                "DDR DECERR preserves the LW destination and MRET retries the fill",
            ),
            (
                "test_x3_ue_each_ddr_read",
                "x3_ue_each_ddr_read",
                "X3 demand-load firmware harness with synthetic DDR responses",
            ),
        )
    },
    "ecc_scrub_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ecc_scrub_test",
        nic_mac_clocks=False,
        description=(
            "Eight AMO no-ops preserve a line, then cbo.clean forces exactly "
            "one DDR writeback without eviction"
        ),
        extra_env=(("COCOTB_PLUSARGS", "+axi_error_check=0 +axi_wr_error_addr=0"),),
    ),
    "memerr_readback": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="memerr_readback",
        nic_mac_clocks=False,
        description=(
            "The X3's memory error readback program, against a bench reader "
            "that only polls"
        ),
        extra_env=(("EXTRA_CFLAGS", "-DDDR_BYTES=16384ul"),),
    ),
    "sstc_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sstc_test",
        nic_mac_clocks=False,
        description=(
            "Sstc timer access controls and delegated supervisor timer interrupts"
        ),
    ),
    "irq_take_latency": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="irq_take_latency",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Delegated STI, LCOFI and SEI take latency in S-mode across device, "
            "atomic, fence, SIE-toggle, DDR-miss and WFI instruction mixes, including "
            "back-to-back device stores and a cached store before a device read"
        ),
        # Retain the calibrated service convention and no request stalls.
        extra_env=(("COCOTB_MAX_CYCLES", "1500000"), *CALIBRATED_DDR),
    ),
    "sscofpmf_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sscofpmf_test",
        nic_mac_clocks=False,
        description=(
            "Sscofpmf counter overflow, LCOFI in M and delegated to S, scountovf, "
            "privilege-mode filtering, pending-clear cancellation and CSR priority refresh"
        ),
    ),
    "ns16550_irq_console_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ns16550_irq_console_test",
        nic_mac_clocks=False,
        description="ns16550 interrupt causes, APLIC claims, IER shutdown, and exact serial output",
        extra_env=(("FROST_UART_LINE_CHECK", "1"),),
    ),
    "ad_fault_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ad_fault_test",
        nic_mac_clocks=False,
        description=(
            "Sv39 accessed/dirty faults preserve frame and PTE before repair, retry and copy"
        ),
    ),
    "smode_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="smode_test",
        nic_mac_clocks=False,
        description=(
            "Supervisor traps, returns, delegation, TSR/TVM/TW in M and S, "
            "CSR permissions, "
            "absent trigger and context CSRs in M, S and U, and fence.i in S and U"
        ),
    ),
    "csr_rmw_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="csr_rmw_test",
        nic_mac_clocks=False,
        description=(
            "CSR read-modify-write and trap-entry swaps with profiling counters enabled"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
    ),
    "pause_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pause_test",
        nic_mac_clocks=False,
        description=(
            "Require the fence-blocked counter to show no drain for PAUSE "
            "and a drain for all seven FENCE encodings"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
        extra_env=(("EXTRA_CFLAGS", "-DPAUSE_REQUIRE_COUNTERS=1"),),
    ),
    "perf_off_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="perf_off_test",
        nic_mac_clocks=False,
        description=(
            "With profiling disabled, misa.X is clear, profiling CSRs read zero, "
            "writes to read-only CSRs trap precisely, and cycle and instret count"
        ),
    ),
    "hpm_perf_event_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hpm_perf_event_test",
        nic_mac_clocks=False,
        description=(
            "Profiling events on mhpmcounter3-10: codes 0x100+index match the "
            "profiling counters over a region, MINH filters them, non-selectable "
            "codes read zero"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
        extra_env=(("FROST_EXPECT_PERF_COUNTERS", "1"),),
    ),
    "hpm_perf_event_off_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hpm_perf_event_test",
        nic_mac_clocks=False,
        description=(
            "Without profiling counters, mhpmevent codes 0x100+index read zero "
            "and count nothing"
        ),
    ),
    "wfi_mepc_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="wfi_mepc_test",
        nic_mac_clocks=False,
        description="Machine timer interrupt cause and resume PC after a waiting WFI",
    ),
    "wfi_seed_recovery": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="wfi_seed_recovery",
        nic_mac_clocks=False,
        description=(
            "With prediction disabled and the JAL's allocation-time recovery held "
            "off, a direct JAL exposes its fall-through WFI at the ROB head during "
            "commit recovery. Each run checks that the interrupt "
            "resume PC holds the JAL target until it retires. A timeout reports "
            "if the JAL and fall-through WFI never queued behind the waiting WFI."
        ),
        verilator_extra_args=("../verif/cocotb_tests/wfi_seed_recovery.vlt",),
        extra_env=(("COCOTB_MAX_CYCLES", "20000"),),
    ),
    "wfi_drain_mepc_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="wfi_drain_mepc_test",
        nic_mac_clocks=False,
        description="Timer-interrupt mepc at WFI while a store drains (DDR tier only)",
    ),
    "drain_trapframe_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="drain_trapframe_test",
        nic_mac_clocks=False,
        description=(
            "Trap-frame stores survive L1D eviction with a small L2 and slow DDR"
        ),
        # Small L2 and slow memory stress store drain and dirty writeback.
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
        extra_env=(("COCOTB_MAX_CYCLES", "1000000"),),
    ),
    "mret_timer_resume_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mret_timer_resume_test",
        nic_mac_clocks=False,
        description="A pending timer interrupt after MRET to user mode saves the "
        "target PC",
    ),
    "restore_window_stress": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="restore_window_stress",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Timer interrupts across 800 exception-return restore windows with a "
            "small L2 and slow DDR"
        ),
        # Small L2 and slow memory extend cold SC/load and store-drain windows.
        # These settings detect a stale interrupt resume PC during restoration.
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    "mtimer_stress": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mtimer_stress",
        nic_mac_clocks=False,
        description=(
            "Machine timer interrupts in the first and last quarters of 20,000 "
            "iterations, with matching handler returns and a checked accumulator"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "2000000"),),
    ),
    "mret_drain_deadlock": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mret_drain_deadlock",
        nic_mac_clocks=False,
        description=(
            "Sixteen MRETs reach their target after four cached DDR stores each, "
            "with a committed store drain wait and final readback"
        ),
        # Small L2 and slow memory keep committed stores draining as the MRET reaches the head.
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
    ),
    "wfi_lost_tick": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="wfi_lost_tick",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description="Timer ticks keep arriving across Linux-style WFI idle and "
        "interrupt masking, with a 24..535-cycle CLINT deadline sweep",
    ),
    "irq_mie_window": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="irq_mie_window",
        nic_mac_clocks=False,
        description=(
            "One MIE pulse takes exactly one pending timer trap at the clear with MPIE set"
        ),
    ),
    "irq_take_hold_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="irq_take_hold_test",
        nic_mac_clocks=False,
        description="Bounded timer takes in device store loops and before a deferred "
        "uncached BRAM SC, exact BRAM writes, and a cached on-chip LR/SC control",
        extra_env=(("COCOTB_MAX_CYCLES", "400000"),),
    ),
    # The hardware's L2 reset sweep (SIM_FAST_MAINT=0) runs while the program
    # starts from low BRAM, so a device store waits thousands of cycles for
    # cached stores ahead of it. In the ddr tier the program cannot start
    # before the sweep ends, so it runs in the bram tier only.
    "device_shield_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="device_shield_test",
        nic_mac_clocks=False,
        description=(
            "A device store waits under the interrupt shield for cached stores held by the "
            "L2 reset sweep and a device read for later cache misses; a timer interrupt due "
            "during the store's wait is taken once; device stores back to back stay within "
            "the shield check's per-access bound"
        ),
        verilator_extra_args=("-GSIM_FAST_MAINT=0",),
        extra_env=(("COCOTB_MAX_CYCLES", "200000"),),
    ),
    "ns16550_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ns16550_test",
        nic_mac_clocks=False,
        description=(
            "ns16550 registers, transmit status timing, and exact serial banner and verdict"
        ),
        # Use the ordinary clock for the LSR.TEMT timing bound in the program.
        extra_env=(("FROST_UART_LINE_CHECK", "1"),),
    ),
    "uart_burst": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="uart_burst",
        nic_mac_clocks=False,
        description=(
            "Exactly 23 burst bytes on UART stores and serial TX, including the final newline"
        ),
        **UART_LINE_CHECK,
    ),
    "clint_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="clint_test",
        nic_mac_clocks=False,
        description=(
            "CLINT and native timer aliases share byte through doubleword stores, "
            "with advancing mtime bracketed by native reads and a timer interrupt deadline"
        ),
    ),
    "jal_target_seam": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="jal_target_seam",
        nic_mac_clocks=False,
        description=(
            "JAL redirect after a taken branch (use FROST_COCOTB_MEM_CONFIG=ddr)"
        ),
    ),
    "writecount_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="writecount_probe",
        nic_mac_clocks=False,
        description=(
            "LR.W sign extension in inode write counts (use DDR tier for cached "
            "coverage)"
        ),
    ),
    "mem_divergence_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mem_divergence_probe",
        nic_mac_clocks=False,
        description=(
            "Cold and warm DDR reads agree after cache eviction and partial stores"
        ),
        include_in_pytest=False,
        extra_env=(("EXTRA_CFLAGS", "-DN_ROUNDS=8"),),
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
    ),
    "bram_reload": CocotbRunConfig(
        python_test_module="cocotb_tests.test_bram_reload",
        hdl_toplevel_module="frost",
        app_name="hello_world",
        description=(
            "JTAG-style BRAM reload restores boot after the program image is "
            "overwritten"
        ),
    ),
    **{
        key: CocotbRunConfig(
            python_test_module="cocotb_tests.test_vcu118_boot_chain",
            required_cases=cases,
            hdl_toplevel_module="frost",
            app_name="bootrom",
            description=description,
            include_in_pytest=False,
            nic_mac_clocks=False,
            rerun_after_reset=False,
            extra_env=(
                ("FROST_COCOTB_MEM_CONFIG", "bram"),
                ("FROST_CPU_PERIOD_PS", ""),
                ("COCOTB_TEST_FILTER", "(" + "|".join(cases) + ")$"),
                *(_EXTERNAL_TAG_ENV if key == "vcu118_boot_chain" else ()),
            ),
            verilator_extra_args=(
                "-GENABLE_1G_ETH=1",
                "-DFROST_WIDE_DDR_TEST",
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
                # Eight divided clocks per UART bit bound the ROM's TX drain.
                "-GCLK_FREQ_HZ=3686400",
                *(_EXTERNAL_TAG_ARGS if key == "vcu118_boot_chain" else ()),
            ),
        )
        for key, description, cases in (
            (
                "vcu118_boot_chain",
                "VCU118 flash boot through OpenSBI entry and SYSRESET reload",
                ("opensbi_entry_and_sysreset",),
            ),
            (
                "vcu118_boot_checks",
                "VCU118 SPI startup, serialized SRAM writes and FSBL image rejection",
                (
                    "bootrom_spi_first_read/profile=scalar",
                    "bootrom_spi_first_read/profile=vector",
                    "bootrom_dual_port_margin",
                    "fsbl_bad_image/fault=crc",
                    "fsbl_bad_image/fault=bounds",
                ),
            ),
        )
    },
    # Compare the board clocking with the optional FROST CPU/SoC crossing.
    # Both stop at the SRAM copy, before the ROM waits for the UART to drain.
    **{
        f"vcu118_boot_sram{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_vcu118_boot_sram",
            hdl_toplevel_module="frost",
            app_name="bootrom",
            description=f"VCU118 ROM serialized SRAM writes with {clock_mode}",
            include_in_pytest=False,
            nic_mac_clocks=False,
            rerun_after_reset=False,
            extra_env=(
                ("FROST_COCOTB_MEM_CONFIG", "bram"),
                ("FROST_CPU_PERIOD_PS", period),
                ("FROST_CPU_PHASE_PS", "700"),
                ("SIM_FAST_MAINT", "0"),
            ),
            verilator_extra_args=(
                "-GENABLE_1G_ETH=1",
                "-DFROST_WIDE_DDR_TEST",
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
                "-GCLK_FREQ_HZ=200000000",
                "-GL1I_CACHE_BYTES=32768",
                "-GL2_CACHE_BYTES=4194304",
            ),
        )
        for suffix, clock_mode, period in (
            ("", "the shared board clock", ""),
            ("_async", "an independent FROST CPU clock", "3000"),
        )
    },
    # Linux boots in fpga/hw_regression.py and fpga/linux_boot_soak.py.
    # Simulation exercises OpenSBI and isolated kernel instruction patterns.
    "opensbi_smoke": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="opensbi_smoke",
        rerun_after_reset=False,
        description=(
            "Scalar OpenSBI boot, SBI services, SRST presence, unsupported shutdown and "
            "delegated APLIC interrupts, exact DBCN output, raw PMU event info and "
            "guarded misaligned accesses including half-precision loads and stores "
            "(fixed memory layout)"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "20000000"),),
    ),
    "opensbi_smoke_vector_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="opensbi_smoke",
        rerun_after_reset=False,
        include_in_pytest=False,
        description=(
            "OpenSBI masked vector loads and stores to misaligned BRAM, "
            "whole-register data and CSR preservation at VLEN=256"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "20000000"),),
        verilator_extra_args=("-GVECTOR=1", "-GVLEN=256", "-GVECTOR_ADVERTISE=1"),
    ),
    "opensbi_reset_cold": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sbi_reset",
        hdl_toplevel_module="frost",
        app_name="opensbi_smoke",
        nic_mac_clocks=False,
        rerun_after_reset=False,
        description="SBI cold reboot with reserved DDR writeback and boot shim reload guard",
        extra_env=(
            ("OPENSBI_SMOKE_PAYLOAD_SRC", "reset.c"),
            ("OPENSBI_SMOKE_PACKER", "reset_pack_image.py"),
            ("EXTRA_CFLAGS", "-DFROST_SBI_RESET_TYPE=1"),
        ),
        verilator_extra_args=("-GDDR_MODEL_LATENCY=1",),
    ),
    "opensbi_reset_warm": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sbi_reset",
        hdl_toplevel_module="frost",
        app_name="opensbi_smoke",
        nic_mac_clocks=False,
        rerun_after_reset=False,
        description=(
            "SBI warm reboot with reserved DDR writeback and boot shim reload guard. OpenSBI "
            "routes cold and warm reboot to the same SYSRESET register here, so "
            "this differs from opensbi_reset_cold only in the SBI reset type"
        ),
        extra_env=(
            ("OPENSBI_SMOKE_PAYLOAD_SRC", "reset.c"),
            ("OPENSBI_SMOKE_PACKER", "reset_pack_image.py"),
            ("EXTRA_CFLAGS", "-DFROST_SBI_RESET_TYPE=2"),
        ),
        verilator_extra_args=("-GDDR_MODEL_LATENCY=1",),
    ),
    # Without the misaligned-access engine, OpenSBI emulates the payload's
    # misaligned loads and stores in DDR (phase F); with it, the hardware
    # performs them.
    "opensbi_smoke_no_misaligned_hw": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="opensbi_smoke",
        rerun_after_reset=False,
        description=(
            "Scalar OpenSBI boot, SBI services, SRST presence and unsupported shutdown, "
            "with checked DBCN output, raw PMU event info and OpenSBI emulating guarded "
            "misaligned accesses including half-precision loads and stores "
            "(no misaligned-access engine)"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "20000000"),),
        verilator_extra_args=("-GMISALIGNED_HW=0",),
    ),
    "linux_irq_ddr_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="linux_irq_ddr_test",
        nic_mac_clocks=False,
        description="Linux-style timer interrupts preserve context with DDR code, "
        "data, and stack",
    ),
    "amo_irq_torture": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="amo_irq_torture",
        nic_mac_clocks=False,
        description=(
            "DDR AMO returns, counters, padding and overlapping timer traps (hardware-scale; simulate "
            "amo_irq_torture_sim)"
        ),
        include_in_pytest=False,
    ),
    "tick_torture": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="tick_torture",
        nic_mac_clocks=False,
        description=(
            "CLINT re-arming, timer wake past WFI and DDR reduction (hardware-scale; simulate "
            "tick_torture_sim)"
        ),
        include_in_pytest=False,
    ),
    "amo_irq_torture_jitter": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="amo_irq_torture",
        nic_mac_clocks=False,
        description=(
            "DDR AMO returns, counters, padding and overlapping timer traps with latency jitter "
            "(hardware-scale workload)"
        ),
        include_in_pytest=False,
        verilator_extra_args=("-GDDR_MODEL_LATENCY_JITTER=19",),
    ),
    # Fixed simulation scales for CLINT re-arm and AMO/IRQ flush tests.
    # extra_env overrides external EXTRA_CFLAGS; use the base entries for
    # custom scales. The registry and benchmark runner supply cycle budgets.
    "amo_irq_torture_sim": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="amo_irq_torture",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "DDR AMO returns, counters, padding and overlapping timer traps (simulation-scale workload)"
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DAMO_TORTURE_ITERS=256"),
            ("COCOTB_AMO_TORTURE_MAX_CYCLES", "12000000"),
        ),
    ),
    "tick_torture_sim": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="tick_torture",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "CLINT re-arming, timer wake past WFI and DDR reduction (simulation-scale workload)"
        ),
        extra_env=(("EXTRA_CFLAGS", "-DTARGET_TICKS=64 -DWORKSET_WORDS=65536u"),),
    ),
    "linux_irq_active_ddr_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="linux_irq_active_ddr_test",
        nic_mac_clocks=False,
        description="Linux-style timer interrupts preserve context during DDR calls "
        "and returns",
    ),
    "linux_clksrc_faithful": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="linux_clksrc_faithful",
        nic_mac_clocks=False,
        description="CLINT enable-then-arm timer sequence with MIE-enabled WFI and DDR "
        "traffic",
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
    ),
    "trap_s2l_fwd": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="trap_s2l_fwd",
        nic_mac_clocks=False,
        description="Cached store-to-load visibility across Linux-style trap entry and "
        "return",
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
    ),
    "linux_irq_stack_slot_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="linux_irq_stack_slot_test",
        nic_mac_clocks=False,
        description=(
            "Timer interrupts preserve DDR return-address slots, with strict IRQ "
            "precision checks"
        ),
        extra_env=(
            ("FROST_IRQ_PRECISION_CHECK", "1"),
            ("FROST_IRQ_PRECISION_STRICT", "1"),
        ),
    ),
    "linux_irq_find_next_slot_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="linux_irq_find_next_slot_test",
        nic_mac_clocks=False,
        description="Timer interrupts preserve DDR return-address slots in a "
        "find-next-bit loop",
        extra_env=(("COCOTB_MAX_CYCLES", "1000000"),),
    ),
    "lq_stale_slot_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="lq_stale_slot_probe",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Load data stays with its slot across flush/tag reuse with slow, jittered, "
            "reordered DDR"
        ),
        verilator_extra_args=(
            "-GDDR_MODEL_LATENCY=150",
            "-GDDR_MODEL_LATENCY_JITTER=19",
            "-GDDR_MODEL_REORDER=1",
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DSTALE_ITERS=512"),
            ("COCOTB_MAX_CYCLES", "16000000"),
        ),
    ),
    "mmu_reach": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mmu_reach",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        include_in_pytest=False,
        description="Check every Sv39 timing row, TLB pressure and address space switch costs",
        extra_env=(("COCOTB_MAX_CYCLES", "4000000"),),
    ),
    "mmu_resident": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="mmu_resident",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        include_in_pytest=False,
        description=(
            "Check timed chase indices and scan work with and without 16 superpage walks"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    "alulat_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="alulat_probe",
        nic_mac_clocks=False,
        description=(
            "Check results, retirement and cycle bounds for dependent ALU and shift "
            "chains and a pair of independent adds"
        ),
        extra_env=(("EXTRA_CFLAGS", "-DALULAT_LIMITS"),),
    ),
    "ldlat_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ldlat_probe",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Check both final links, retirement and load-to-use cycles in bare and "
            "Sv39 rings over 1 to 16 DTLB-resident pages"
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DLDLAT_LIMITS"),
            ("COCOTB_MAX_CYCLES", "3000000"),
        ),
    ),
    "fetch_align_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fetch_align_probe",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Check four sums, retirement and cycles on both runs of each BRAM and DDR "
            "stream. Compare cached DDR timings to the even entry"
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DFETCH_ALIGN_LIMITS"),
            ("COCOTB_MAX_CYCLES", "3000000"),
        ),
    ),
    "ptw_coherence_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ptw_coherence_test",
        nic_mac_clocks=False,
        description=(
            "Check final Sv39 misses, PMD reads and dirty child data without a publication fence"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "1000000"),),
    ),
    "ddr_atomic_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ddr_atomic_test",
        nic_mac_clocks=False,
        description="Cached DDR word atomics, including sign-extended LR results and SC writes",
        include_in_pytest=True,
    ),
    "pde_return_hazard": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="pde_return_hazard",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description="Return values survive register restores in a "
        "pde_subdir_find-style epilogue (DDR tier only)",
        # The app forces MEM_CONFIG=ddr. Use a small L2 and slow DDR for misses.
        # This variant does not exercise window_cannot_serve resteering.
        verilator_extra_args=("-GL2_CACHE_BYTES=4096", "-GDDR_MODEL_LATENCY=70"),
        extra_env=(("COCOTB_MAX_CYCLES", "4000000"),),
    ),
    "freertos_demo": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="freertos_demo",
        nic_mac_clocks=False,
        description=(
            "FreeRTOS queue order, contended UART mutex ownership, atomics, and tick-driven switching"
        ),
        # The budget covers atomic workers and timer-driven task switches.
        extra_env=(("COCOTB_MAX_CYCLES", "3000000"),),
    ),
    "fpu_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fpu_test",
        nic_mac_clocks=False,
        description="Floating-point arithmetic, rounding, and conversion checks",
    ),
    "fpu_assembly_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fpu_assembly_test",
        nic_mac_clocks=False,
        description=(
            "Bit-exact FSGNJ.D and FADD.D results across load-use hazards "
            "and decoded FLD squashes after branch and JAL fall-through predictions"
        ),
        verilator_extra_args=("../verif/cocotb_tests/fpu_squash.vlt",),
    ),
    "fp_dyn_rm_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fp_dyn_rm_test",
        nic_mac_clocks=False,
        description=(
            "Dynamic FP rounding distinguishes RNE and RMM ties and preserves "
            "flags and destinations on reserved modes"
        ),
    ),
    "zfh_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="zfh_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Zfh and Zfa half-precision results and flags against literals and "
            "double-precision arithmetic, and dependent half, single and double "
            "operations back to back with every result and flag word checked"
        ),
    ),
    "fplat_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fplat_probe",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Check FP results, retirement and timing, with cycle ceilings on add, "
            "multiply, FMA, fast-pipe sign/min/max, divide and double FP load-to-use"
        ),
        extra_env=(
            ("EXTRA_CFLAGS", "-DFPLAT_LIMITS"),
            ("COCOTB_MAX_CYCLES", "3000000"),
        ),
    ),
    "hello_world": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hello_world",
        nic_mac_clocks=False,
        description="Check the greeting, UART drain and serial TX bytes",
        **UART_LINE_CHECK,
    ),
    "hello_world_period": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        required_cases=("test_real_program",),
        hdl_toplevel_module="frost",
        app_name="hello_world",
        include_in_pytest=False,
        nic_mac_clocks=False,
        description="Two numbered Hello World greetings with checked timer delta and serial output",
        extra_env=(
            *UART_LINE_CHECK["extra_env"],
            (
                "EXTRA_CFLAGS",
                f"-DHELLO_WORLD_PERIOD_TICKS={HELLO_WORLD_TEST_PERIOD_TICKS}",
            ),
            ("FROST_HELLO_WORLD_PERIOD_TICKS", str(HELLO_WORLD_TEST_PERIOD_TICKS)),
        ),
        verilator_extra_args=UART_LINE_CHECK["verilator_extra_args"],
    ),
    "raytrace": CocotbRunConfig(
        python_test_module="raytrace_uart",
        hdl_toplevel_module="frost",
        app_name="raytrace",
        nic_mac_clocks=False,
        description=(
            "Fixed-point ray tracer with host checks of the UART header, preview, "
            "final rows and decoded RGB CRC-32 (24x12 by default)"
        ),
    ),
    "isa_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="isa_test",
        nic_mac_clocks=False,
        description="RV64GCB and extension checks for 64-bit results and group counts",
    ),
    "memory_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="memory_test",
        nic_mac_clocks=False,
        description="Arena and heap allocation, coalescing canary and full realloc preservation",
    ),
    "rv64_smoke": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rv64_smoke",
        nic_mac_clocks=False,
        description="RV64I arithmetic, shifts, and memory access",
    ),
    "rv64_amo_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="rv64_amo_test",
        nic_mac_clocks=False,
        description=(
            "Doubleword AMO and LR/SC results, both min/max selections and word-atomic byte selection"
        ),
    ),
    "packet_parser": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="packet_parser",
        nic_mac_clocks=False,
        description=(
            "FIX parsing through MMIO FIFOs, checking all 32 tags, order IDs, "
            "both timestamps, quantity and prices"
        ),
    ),
    "print_clock_speed": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="print_clock_speed",
        nic_mac_clocks=False,
        description="Exact UART frequency line for FPGA_CPU_CLK_FREQ before PASS",
    ),
    "spanning_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="spanning_test",
        nic_mac_clocks=False,
        description="32-bit instructions spanning fetch-word boundaries",
    ),
    "sprintf_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="sprintf_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description="sprintf and snprintf output formatting",
    ),
    "strings_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="strings_test",
        nic_mac_clocks=False,
        description=(
            "String, character, and integer-conversion library checks, including "
            "memcpy and memset at block-edge lengths and every offset 0 to 7"
        ),
        extra_env=(("COCOTB_MAX_CYCLES", "6000000"),),
    ),
    "ras_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ras_test",
        nic_mac_clocks=False,
        description="Call/return correctness across return-stack depth and instruction "
        "alignments",
    ),
    "ras_stress_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ras_stress_test",
        nic_mac_clocks=False,
        description="Call and return stress with a checked memory sum and two fixed CRC checks",
    ),
    "ras_slot_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ras_slot_bench",
        nic_mac_clocks=False,
        description=(
            "Calibrate the flush counter, then check return prediction in both bundle "
            "slots and through call chains up to and past the return-stack depth"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
    ),
    "ras_repair_bench": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="ras_repair_bench",
        nic_mac_clocks=False,
        description=(
            "Observe a speculative return-stack overwrite and restoration of the saved "
            "link, slot and depth. Compare calibrated flush cycles against control"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
    ),
    "tomasulo_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="tomasulo_test",
        nic_mac_clocks=False,
        description="Register and memory dependencies through out-of-order execution",
    ),
    "tomasulo_perf": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="tomasulo_perf",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "IPC benchmarks and profile-counter consistency with profiling enabled"
        ),
        verilator_extra_args=("-GPERF_COUNTERS=1",),
        extra_env=(
            ("FROST_EXPECT_PERF_COUNTERS", "1"),
            ("EXTRA_CFLAGS", "-DTOMASULO_PERF_ENABLE_PROFILE=1"),
            # All 14 benchmarks and reports take about 540K cycles with
            # Normal read caching; retain the complete workload and checks.
            ("COCOTB_MAX_CYCLES", "750000"),
        ),
    ),
    "uart_echo": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="uart_echo",
        nic_mac_clocks=False,
        extra_env=(("EXTRA_CFLAGS", "-DUART_ECHO_RX_TEST"),),
        description="UART echo, valid-frame RX and one zero with FE, BI and RX interrupt on break",
    ),
    # Fetch-latency fuzz: the same real programs with the simulation-only
    # variable-latency fetch provider (random i_instr_valid gaps), which
    # exercises the front end's handling of invalid fetch cycles. Kept
    # adjacent so consecutive runs reuse one FETCH_VALID_FUZZ=1 build.
    "hello_world_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="hello_world",
        nic_mac_clocks=False,
        description="Hello World with randomized fetch latency",
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    "branch_pred_test_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="branch_pred_test",
        nic_mac_clocks=False,
        description="All 45 branch and jump patterns with randomized fetch latency",
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    "c_ext_test_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="c_ext_test",
        nic_mac_clocks=False,
        description="RV64C memory cross-checks and call link PCs with randomized fetch latency",
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    "call_stress_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="call_stress",
        nic_mac_clocks=False,
        description="Ordered call visits and printf output with randomized fetch latency",
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    "itlb_test_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="itlb_test",
        nic_mac_clocks=False,
        description=(
            "Sv39 fetch with randomized latency (BRAM fetch only; cached-fetch cases "
            "disabled)"
        ),
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
        extra_env=(
            ("EXTRA_CFLAGS", "-DITLB_NO_CACHED_FETCH"),
            ("COCOTB_MAX_CYCLES", "5000000"),
        ),
    ),
    "served_window_resteer_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="served_window_resteer",
        nic_mac_clocks=False,
        description=(
            "Predicted upper-half branch targets survive delayed uncached AXI fetches"
        ),
        # Keep the loop's instruction requests visible to the SoC delay model;
        # the Normal instruction cache would serve its hot loop without AXI.
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1", "-GCACHE_NORMAL_MEMORY=0"),
    ),
    "walk_past_test": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="walk_past_test",
        nic_mac_clocks=False,
        description="Overlapping odd and even BTB entries cannot repeat or skip instructions",
    ),
    "walk_past_test_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="walk_past_test",
        nic_mac_clocks=False,
        description="Overlapping BTB entries preserve program results across fetch-valid gaps",
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    "odd_halfword_pred_test_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="odd_halfword_pred_test",
        nic_mac_clocks=False,
        description=(
            "Odd-halfword slot-1 fast-BTB predictions, spanning page faults, "
            "overlapping encodings, opposite compressed branches and cross-region Sv39 calls "
            "with arithmetic and conditional target selection under randomized fetch latency"
        ),
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    "fetch_lead_repro": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fetch_lead_repro",
        nic_mac_clocks=False,
        description=(
            "Spanning instructions after a mixed-width bundle on a cold DDR fetch"
        ),
    ),
    "fetch_stall_repro": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="fetch_stall_repro",
        nic_mac_clocks=False,
        description="32-bit instructions advance the PC by four bytes across DDR fetch "
        "stalls",
    ),
    "window_skip_repro": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="window_skip_repro",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        description=(
            "Fall-through instructions survive recovery from mispredicted taken "
            "branches across all 6,000 calls"
        ),
        # Keep the original 4M budget with Normal read caching; all calls
        # and register-value checks remain enabled.
        extra_env=(("COCOTB_MAX_CYCLES", "4000000"),),
    ),
    "window_skip_repro_fetch_fuzz": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="window_skip_repro",
        nic_mac_clocks=False,
        description=(
            "Fall-through instructions survive branch recovery with randomized fetch "
            "latency"
        ),
        include_in_pytest=False,
        extra_env=(("COCOTB_MAX_CYCLES", "8000000"),),
        verilator_extra_args=("-GFETCH_VALID_FUZZ=1",),
    ),
    # The SoC as a TestRIG RVFI-DII implementation (hw/sim/frost_rvfi_dii.sv).
    # It waits for a verification engine to connect, so only
    # tests/test_testrig.py runs it, beside the Sail model and the engine.
    "rvfi_dii": CocotbRunConfig(
        python_test_module="cocotb_tests.test_rvfi_dii",
        hdl_toplevel_module="frost",
        nic_mac_clocks=False,
        description="Scalar, RV64Y and vector comparisons against Sail over RVFI-DII",
        include_in_pytest=False,
        verilator_extra_args=(
            "+define+FROST_RVFI_DII",
            "+define+FROST_RVY=1",
            "+define+FROST_RVY_HYBRID=1",
            # The RVFI platform connects the bridge's tag bits directly to
            # the behavioral DDR model. Its full aperture is addressable.
            "+define+FROST_RVY_EXTERNAL_TAGS=1",
            "-DFROST_WIDE_DDR_TEST",
            "-GL1_CACHE_BYTES=4096",
            "-GL1I_CACHE_BYTES=4096",
            "-GL2_CACHE_BYTES=16384",
            str(RVFI_DII_HARNESS),
            str(RVFI_DII_HARNESS.with_name("frost_rvfi_platform.sv")),
            # Sparse wide-DDR mode keeps full-width keys; this parameter is
            # unused for the sparse address range but keeps the old budget.
            "-GDDR_MODEL_BYTES=1073741824",
        ),
    ),
    "rvfi_memory": CocotbRunConfig(
        python_test_module="cocotb_tests.test_rvfi_memory",
        hdl_toplevel_module="frost",
        app_name="clint_test",
        # The RVFI fixture has no production NIC access guard.
        nic_mac_clocks=True,
        description=(
            "RVFI platform checks CLINT aliases with real DDR instructions, "
            "prediction, direct64 fills and hits, NC instruction patches and program buffer writes"
        ),
        verilator_extra_args=(
            "+define+FROST_RVFI_MEMORY",
            *_EXTERNAL_TAG_ARGS,
            "-GL1_CACHE_BYTES=4096",
            "-GL2_CACHE_BYTES=16384",
            str(RVFI_DII_HARNESS.with_name("frost_rvfi_platform.sv")),
        ),
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            ("FROST_FULL_VISIBILITY", "1"),
            *_EXTERNAL_TAG_ENV,
        ),
    ),
    "rvfi_recorder": CocotbRunConfig(
        python_test_module="cocotb_tests.test_rvfi_recorder",
        hdl_toplevel_module="frost_rvfi_dii",
        description=(
            "Retirement record capacity, layout boundaries, protocol errors, "
            "delayed store and CSR data and drain timeout"
        ),
        verilator_extra_args=(str(RVFI_DII_HARNESS), "-GMaxInsns=16", "-GMaxEvents=32"),
    ),
    # Unit benches (no application), starting with the Tomasulo back end
    **{
        name: CocotbRunConfig(
            python_test_module=(
                "cocotb_tests.tomasulo.reorder_buffer.test_rob_link_value_ram"
            ),
            hdl_toplevel_module="rob_link_value_ram",
            description="Shared-link reads across row reuse, staged drain and CDB collisions",
            verilator_extra_args=(f"-GONEHOT_READ={onehot}",),
        )
        for name, onehot in (
            ("rob_link_value_ram", 0),
            ("rob_link_value_ram_onehot", 1),
        )
    },
    "sfence_operand_store": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reorder_buffer.test_sfence_operand_store",
        hdl_toplevel_module="sfence_operand_store",
        description="Per-tag SFENCE operand capture, both allocation clears and reuse",
    ),
    "reorder_buffer_sfence": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reorder_buffer.test_reorder_buffer_sfence",
        hdl_toplevel_module="reorder_buffer",
        description="Selective SFENCE retirement after tag reuse and fence cancellation on sync",
        verilator_extra_args=("-GSfenceOperands=1",),
    ),
    "reorder_buffer": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reorder_buffer.test_reorder_buffer",
        hdl_toplevel_module="reorder_buffer",
        description=(
            "Reorder-buffer allocation, ordered retirement on both ports, "
            "call links, flush survivors, branch warning window and tag reuse"
        ),
    ),
    "register_alias_table": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.register_alias_table.test_register_alias_table",
        hdl_toplevel_module="register_alias_table",
        description="Register renaming and checkpoint recovery",
    ),
    "rs_issue2_selector": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.tomasulo.reservation_station.test_rs_issue2_selector"
        ),
        hdl_toplevel_module="rs_issue2_selector",
        description="INT-RS second-issue selection matches a serial reference",
    ),
    "reservation_station": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reservation_station.test_reservation_station",
        hdl_toplevel_module="reservation_station",
        description=(
            "Eight-entry INT reservation station dispatch, rejection at capacity, "
            "refill, wakeup and issue packets "
            "across full and partial flushes and sustained low-entry reuse"
        ),
        verilator_extra_args=(
            # The shipped INT station is dual-issue; build the directed suite
            # against that elaboration rather than the single-port default.
            "-GDUAL_ISSUE=1",
            "-GPREPARE_ISSUE_CONTROLS=1",
            "--assert",
            "-GALLOC_INDEXED_REPAIR=1",
            "-GDISPATCH_REPAIR_BYPASS=0",
            "-GISSUE_REPAIR_BYPASS=0",
            "-GSPECULATIVE_DATA_WRITES=1",
            "-GBROADCAST_FREE_SOURCE_VALUES=1",
            "-GISSUE_CDB_TAG_SHADOW=1",
            "-GTAG_INDEXED_BRANCH_PAYLOAD=1",
        ),
    ),
    "rs_reserve_one": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reservation_station.test_reserve_one",
        hdl_toplevel_module="reservation_station",
        description=(
            "MEM_RS capacity with a one-row reserve and the RVY range check "
            "request for resident and bypassed authorities"
        ),
        unit_shard="f",
        # Match u_mem_rs with early load wakeup, changing just the reserve.
        verilator_extra_args=(
            "--assert",
            "-GDISPATCH_STATUS_RESERVE=1",
            "-GONEHOT_INDEX_ISSUE=1",
            "-GPREISSUE_VALID_COFACTOR=1",
            "-GPREISSUE_RAW_WAKEUP=1",
            "-GPREISSUE_READY_EXPORT=1",
            "-GHAS_SRC3=0",
            "-GDISPATCH_REPAIR_BYPASS=0",
            "-GISSUE_REPAIR_BYPASS=0",
            "-GALLOC_INDEXED_REPAIR=1",
            "-GSPECULATIVE_DATA_WRITES=1",
            "-GBROADCAST_FREE_SOURCE_VALUES=1",
            "-GFORMAL_STANDALONE_ENV=0",
            "-GTRUST_DISPATCH_VALID=1",
            "-GB2B_WAKEUP=1",
            "-GB2B_REGISTER_ADMISSION=1",
            "-GB2B_EXTERNAL_LANES=1",
        ),
    ),
    "reservation_station_fp": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reservation_station.test_reservation_station",
        hdl_toplevel_module="reservation_station",
        description="FP source 3 forward wake and capture across a partial flush",
        extra_env=(
            ("FROST_TEST_FP_RS", "1"),
            ("COCOTB_TEST_FILTER", "rs_fp_forward_partial_survivor$"),
        ),
        verilator_extra_args=(
            "--assert",
            "-GDEPTH=6",
            "-GFWD_WAKE=1",
            "-GHAS_SRC3=1",
            "-GDUAL_ISSUE=0",
        ),
    ),
    "rs_issue2_shamt": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reservation_station.test_rs_issue2_shamt",
        hdl_toplevel_module="reservation_station",
        description=(
            "Primary opcodes and registered shift amounts stay with their packets "
            "through stalls and recovery"
        ),
        verilator_extra_args=(
            "-GDUAL_ISSUE=1",
            "-GPREPARE_ISSUE_CONTROLS=1",
            "-GTAG_INDEXED_BRANCH_PAYLOAD=1",
            "-GHAS_SRC3=0",
            "-GALLOC_INDEXED_REPAIR=1",
            "-GDISPATCH_REPAIR_BYPASS=0",
            "-GISSUE_REPAIR_BYPASS=0",
            "-GSPECULATIVE_DATA_WRITES=1",
            "-GBROADCAST_FREE_SOURCE_VALUES=1",
            "-GISSUE_CDB_TAG_SHADOW=1",
            "-GTRACK_INT_WRITEBACK_HINT=1",
            "-GCAPTURE_PRIMARY_EFFECTIVE_OPERANDS=1",
        ),
    ),
    "rs_age_branch_b2b": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.reservation_station.test_rs_age_branch_b2b",
        hdl_toplevel_module="reservation_station",
        description=(
            "16-entry INT_RS oldest-first branch-first scheduling, 2-wide allocation order "
            "across partial flush, port-1 back-to-back ALU wakeup, and indexed repair "
            "with deferred lane-1 delivery across ROB tag wrap"
        ),
        unit_shard="h",
        verilator_extra_args=(
            "--assert",
            "-GDEPTH=16",
            "-GDUAL_ISSUE=1",
            "-GISSUE2_WINDOW=16",
            "-GAGE_BRANCH_SCHED=1",
            "-GB2B_WAKEUP=1",
            "-GB2B_PORT1=1",
            "-GPREPARE_ISSUE_CONTROLS=1",
            "-GTAG_INDEXED_BRANCH_PAYLOAD=1",
            "-GHAS_SRC3=0",
            "-GALLOC_INDEXED_REPAIR=1",
            "-GDISPATCH_REPAIR_BYPASS=0",
            "-GISSUE_REPAIR_BYPASS=0",
            "-GSPECULATIVE_DATA_WRITES=1",
            "-GBROADCAST_FREE_SOURCE_VALUES=1",
            "-GISSUE_CDB_TAG_SHADOW=1",
            "-GTRACK_INT_WRITEBACK_HINT=1",
            "-GCAPTURE_PRIMARY_EFFECTIVE_OPERANDS=1",
        ),
    ),
    "cdb_arbiter": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.cdb_arbiter.test_cdb_arbiter",
        hdl_toplevel_module="cdb_arbiter",
        description="CDB priority and result delivery under sustained two-lane contention",
    ),
    "fu_cdb_adapter": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_cdb_adapter.test_fu_cdb_adapter",
        hdl_toplevel_module="fu_cdb_adapter",
        description="FU completion buffering, backpressure, and flush handling",
    ),
    "fu_cdb_adapter_2e": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_cdb_adapter.test_fu_cdb_adapter_2e",
        hdl_toplevel_module="fu_cdb_adapter",
        description=(
            "Two-entry ALU2 CDB adapter fill, streaming, drain, live value capture, "
            "and partial-flush compaction"
        ),
        unit_shard="g",
        verilator_extra_args=("-GDEPTH=2",),
    ),
    "fu_cdb_adapter_payload_no_refill": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.tomasulo.fu_cdb_adapter.test_fu_cdb_adapter_payload_no_refill"
        ),
        hdl_toplevel_module="fu_cdb_adapter",
        description="FU CDB payload writes with grant-refill qualification disabled",
        verilator_extra_args=("-GALLOW_GRANT_REFILL_PAYLOAD_WRITE=0",),
    ),
    "load_queue": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue",
        hdl_toplevel_module="load_queue",
        description=(
            "Load-queue rejection at capacity and refill, request ownership, "
            "completion, fault progress during cached replies, "
            "atomic ordering, flush on all capture copies, late replies after slot release "
            "and reuse, store-word overlap, stale-fill exclusion "
            "and older-vector NC/IO alias holds, plus every integer load lane through misses, hits and stalls"
        ),
    ),
    "load_queue_no_prepare_busy": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue",
        hdl_toplevel_module="load_queue",
        description="Load-queue behavior with busy-port load preparation disabled",
        verilator_extra_args=("-GPREPARE_LOAD_WHILE_BUSY=0",),
        extra_env=(("FROST_TEST_PREPARE_LOAD_WHILE_BUSY", "0"),),
    ),
    "load_queue_axi_errors": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue_axi_errors",
        hdl_toplevel_module="load_queue",
        description="Load/LR/AMO response faults, cache poisoning, and stale response recovery",
        verilator_extra_args=("-GMEM_RESPONSE_ERRORS=1",),
    ),
    "load_queue_sq_forward": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue",
        hdl_toplevel_module="load_queue",
        description=(
            "Load-queue forwarding for every integer size, lane and extension, "
            "coincident RVY replies with different load permissions, and a refused load "
            "waiting for a store to drain"
        ),
        verilator_extra_args=("-GENABLE_SQ_FORWARD_FAST_PATH=1",),
        extra_env=(("FROST_TEST_SQ_FORWARD_FAST_PATH", "1"),),
    ),
    "load_queue_probe_launch": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue",
        hdl_toplevel_module="load_queue",
        description="Load-queue behavior with forwarding on and cached loads launched "
        "during the store-queue probe",
        verilator_extra_args=("-GENABLE_SQ_FORWARD_FAST_PATH=1", "-GPROBE_LAUNCH=1"),
        extra_env=(
            ("FROST_TEST_SQ_FORWARD_FAST_PATH", "1"),
            ("FROST_TEST_PROBE_LAUNCH", "1"),
        ),
    ),
    "load_queue_probe_inval": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue",
        unit_shard="e",
        hdl_toplevel_module="load_queue",
        description="Coherence invalidation during a cached SQ probe launch with the 512-entry Normal L0",
        verilator_extra_args=(
            "-GCACHE_NORMAL_MEMORY=1",
            "-GL0_CACHE_DEPTH=512",
            "-GL0_STORE_DEFER=1",
            "-GCACHE_UNCACHED_DATA=0",
            "-GMEM_RESPONSE_ERRORS=1",
            "-GENABLE_SQ_FORWARD_FAST_PATH=1",
            "-GPROBE_LAUNCH=1",
        ),
        extra_env=(
            ("FROST_TEST_SQ_FORWARD_FAST_PATH", "1"),
            ("FROST_TEST_PROBE_LAUNCH", "1"),
            ("COCOTB_TEST_FILTER", "test_probe_invalidate_during_cached_launch$"),
        ),
    ),
    **{
        f"lq_l0_cache_{depth}": CocotbRunConfig(
            python_test_module="cocotb_tests.tomasulo.load_queue.test_lq_l0_cache",
            hdl_toplevel_module="lq_l0_cache",
            description=f"{depth}-entry hashed L0 load cache, coherence and block invalidation "
            "by cbo.zero and AMOSWAP.Y",
            verilator_extra_args=(f"-GDEPTH={depth}",),
            extra_env=(("FROST_TEST_L0_DEPTH", str(depth)),),
        )
        for depth in (8, 128, 256, 512)
    },
    **{
        f"lq_l0_cache_{depth}_defer": CocotbRunConfig(
            python_test_module="cocotb_tests.tomasulo.load_queue.test_lq_l0_cache",
            hdl_toplevel_module="lq_l0_cache",
            description=f"{depth}-entry hashed L0 load cache with the deferred store write "
            "and block invalidation by cbo.zero and AMOSWAP.Y",
            verilator_extra_args=(f"-GDEPTH={depth}", "-GSTORE_DEFER=1"),
            extra_env=(
                ("FROST_TEST_L0_DEPTH", str(depth)),
                ("FROST_TEST_L0_DEFER", "1"),
            ),
        )
        for depth in (8, 128, 512)
    },
    "lq_l0_cache_256_pre_index": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_lq_l0_cache",
        hdl_toplevel_module="lq_l0_cache",
        description="Deferred L0 with caller-supplied hash bits, line queries and upper DDR",
        unit_shard="e",
        verilator_extra_args=(
            "-GDEPTH=256",
            "-GPRE_INDEX=1",
            "-GSTORE_DEFER=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=32",
        ),
        extra_env=(
            ("FROST_TEST_L0_DEPTH", "256"),
            ("FROST_TEST_L0_DEFER", "1"),
            ("FROST_TEST_L0_WIDE", "1"),
        ),
    ),
    "load_queue_l0_defer": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.load_queue.test_load_queue",
        hdl_toplevel_module="load_queue",
        description="Load-queue behavior with the deferred L0 store write",
        verilator_extra_args=("-GL0_STORE_DEFER=1",),
    ),
    "store_queue": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.store_queue.test_store_queue",
        hdl_toplevel_module="store_queue",
        description="Store-queue cold reset, allocation, rejection at capacity and refill with "
        "byte and capability granule checks, concurrent address updates, forwarded lanes, "
        "tag reuse, pipelined committed writes, drain, recovery, "
        "and scalar/Zicbom ordering against vector memory across Svpbmt aliases",
    ),
    "store_wbuf": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.store_queue.test_store_wbuf",
        hdl_toplevel_module="store_wbuf",
        description="Post-commit write buffer byte reuse, merging, overlapping and delayed "
        "drains, aged drain under load pressure, SQ cursor priority, forwarding, the beat "
        "sets for the load queue's exclusion check and per-byte order against a byte model, "
        "including overlapping hot beats through refill. "
        "A stalled L1D exercises the ordinary store stream's drain deadline.",
        verilator_extra_args=("--assert",),
    ),
    "store_queue_axi": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.store_queue.test_store_queue_axi",
        hdl_toplevel_module="store_queue",
        description=(
            "Head-only uncached stores, precise payloads, shield arming, AXI faults "
            "across cbo.zero beats, SC and ordering"
        ),
        verilator_extra_args=("-GPRECISE_UNCACHED=1",),
    ),
    "int_alu_shim": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_int_alu_shim",
        hdl_toplevel_module="int_alu_shim",
        description="Integer ALU results, exceptions and shift/rotate amounts",
    ),
    "int_alu_shim_shift_hint": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_int_alu_shim",
        hdl_toplevel_module="int_alu_shim",
        description="Integer ALU results and exceptions with captured shift amounts",
        verilator_extra_args=("-GUSE_SHIFT_AMOUNT_HINT=1",),
    ),
    **{
        f"vec_cfg_unit_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_cfg_unit",
            hdl_toplevel_module="vec_cfg_unit",
            description=(
                f"All vset forms, SEW and LMUL codes, reserved bits, AVL, vill and VLMAX at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
            extra_env=(("FROST_TEST_VLEN", str(vlen)),),
            required_cases=("configuration_matrix",),
            unit_shard="f",
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_cfg_unit_zvvm_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_cfg_unit",
            hdl_toplevel_module="vec_cfg_unit",
            description=(
                f"All vset forms, Zvvm vtype upper fields, reserved bits, AVL, vill and VLMAX at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_STATE=1",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_INT=0",
                "-DFROST_VECTOR_ZVVM_BF16=0",
            ),
            extra_env=(("FROST_TEST_VLEN", str(vlen)),),
            required_cases=("configuration_matrix",),
            include_in_pytest=False,
        )
        for vlen in (128, 256)
    },
    **{
        f"vec_matrix_exec_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_int",
            hdl_toplevel_module="vec_matrix_exec",
            description=(
                f"Standalone Zvvm integer matrix multiply sweep at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-GINT_EN=1",
                "-GBF16_EN=0",
            ),
            required_cases=("integer_matrix_sweep",),
            unit_shard="e",
        )
        for vlen in (128, 256, 512)
    },
    "vec_matrix_exec_off_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_matrix_int",
        hdl_toplevel_module="vec_matrix_exec",
        description="Standalone vec_matrix_exec disabled stub check at VLEN 256; CLI-only",
        verilator_extra_args=(
            "--assert",
            "-GVLEN=256",
            "-GINT_EN=0",
            "-GBF16_EN=0",
        ),
        extra_env=(("FROST_MATRIX_INT_EN", "0"),),
        required_cases=("integer_matrix_sweep",),
        include_in_pytest=False,
    ),
    **{
        f"vec_matrix_engine_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_engine",
            hdl_toplevel_module="vec_engine",
            description=(
                f"Zvvm integer matrix multiply interleaved with ALU and mul in vec_engine at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_INT=1",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_BF16=0",
            ),
            required_cases=("vec_engine_matrix_integration",),
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    "vec_matrix_engine_off_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_matrix_engine",
        hdl_toplevel_module="vec_engine",
        description="Zvvm integer matrix off-mode trap and baseline ALU check in vec_engine at VLEN 256",
        verilator_extra_args=(
            "--assert",
            "-GVLEN=256",
            "-DFROST_VECTOR_ZVVM_INT=0",
            "-DFROST_VECTOR_ZVVM_TILE=0",
            "-DFROST_VECTOR_ZVVM_BF16=0",
        ),
        required_cases=("vec_engine_matrix_integration",),
        unit_shard="e",
    ),
    **{
        f"vec_matrix_unit_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_unit",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Zvvm integer matrix head service, traps, altfmt capture and C-tile reservation and memory ordering in vec_unit at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_INT=1",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_BF16=0",
            ),
            required_cases=(
                "vec_unit_matrix_flow_and_hazards",
                "vec_unit_matrix_memory_order",
                "vec_unit_matrix_handoffs",
            ),
            include_in_pytest=False,
        )
        for vlen in (128, 256)
    },
    "vec_matrix_bf16_pair": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_matrix_bf16",
        hdl_toplevel_module="vec_matrix_bf16_pair",
        description="Standalone Zvvm BF16 shared-B two-product RTO pair unit test",
        verilator_extra_args=("--assert",),
        extra_env=(("COCOTB_TEST_FILTER", "bf16_pair_exhaustive_corners_and_random$"),),
        required_cases=("bf16_pair_exhaustive_corners_and_random",),
        unit_shard="e",
    ),
    **{
        f"vec_matrix_bf16_exec_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_bf16",
            hdl_toplevel_module="vec_matrix_exec",
            description=(
                f"Standalone Zvvm BF16 matrix multiply sweep at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-GINT_EN=0",
                "-GBF16_EN=1",
            ),
            extra_env=(
                ("COCOTB_TEST_FILTER", "bf16_matrix_exec_sweep$"),
                ("FROST_MATRIX_INT_EN", "0"),
                ("FROST_MATRIX_BF16_EN", "1"),
            ),
            required_cases=("bf16_matrix_exec_sweep",),
            include_in_pytest=False,
        )
        for vlen in (128, 256)
    },
    **{
        f"vec_matrix_dual_exec_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_bf16",
            hdl_toplevel_module="vec_matrix_exec",
            description=(
                f"Standalone Zvvm dual INT+BF16 matrix multiply sweep at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-GINT_EN=1",
                "-GBF16_EN=1",
            ),
            extra_env=(
                ("COCOTB_TEST_FILTER", "bf16_matrix_exec_sweep$"),
                ("FROST_MATRIX_INT_EN", "1"),
                ("FROST_MATRIX_BF16_EN", "1"),
            ),
            required_cases=("bf16_matrix_exec_sweep",),
            unit_shard="e",
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_matrix_bf16_engine_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_engine",
            hdl_toplevel_module="vec_engine",
            description=(
                f"Zvvm BF16 matrix multiply interleaved with ALU ops in vec_engine at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_BF16=1",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_INT=0",
            ),
            required_cases=("vec_engine_matrix_integration",),
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_matrix_dual_engine_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_engine",
            hdl_toplevel_module="vec_engine",
            description=(
                f"Zvvm dual INT+BF16 matrix multiply interleaved in vec_engine at VLEN {vlen}"
                + (" with disjoint m8 inputs" if vlen == 512 else "")
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
            ),
            required_cases=("vec_engine_matrix_integration",),
            include_in_pytest=vlen != 512,
            unit_shard="e" if vlen != 512 else None,
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_matrix_bf16_unit_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_unit",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Zvvm BF16 matrix head traps, frm/flags and C-tile reservation in vec_unit at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_BF16=1",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_INT=0",
            ),
            required_cases=(
                "vec_unit_matrix_flow_and_hazards",
                "vec_unit_matrix_memory_order",
                "vec_unit_matrix_handoffs",
            ),
            include_in_pytest=False,
        )
        for vlen in (128, 256)
    },
    **{
        f"vec_matrix_dual_unit_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_matrix_unit",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Zvvm dual INT+BF16 matrix head service, traps, flags, hazards, "
                f"tile-matrix memory ordering, matrix-supplied masks, linear e8,m1 "
                f"and masked e8,m8 tiles, and vector handoffs in vec_unit at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
            ),
            required_cases=(
                "vec_unit_matrix_flow_and_hazards",
                "vec_unit_matrix_memory_order",
                "vec_unit_matrix_handoffs",
            ),
            unit_shard="e",
        )
        for vlen in (128, 256, 512)
    },
    "vec_div_lane": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_div_lane",
        hdl_toplevel_module="vec_div_lane",
        description="Sized signed and unsigned quotients and remainders, digit bounds, exact latency and reset during division",
        required_cases=("divide_and_cancel",),
        unit_shard="f",
    ),
    "vec_fixed_lane": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fixed_lane",
        hdl_toplevel_module="vec_fixed_lane",
        description="All byte pairs and wider boundaries, rounding, saturation, carry, extension and exact latency",
        required_cases=("fixed_arithmetic",),
        unit_shard="f",
    ),
    "vec_ordered_sum": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_ordered_sum",
        hdl_toplevel_module="vec_ordered_sum",
        description="FP16/32/64 pipelined adds and ordered reductions, widening steps and cumulative flags against SoftFloat",
        verilator_extra_args=("--assert",),
        required_cases=("ordered_reductions", "pipelined_same_width_adds"),
        unit_shard="f",
    ),
    "vec_int_lane": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_int_lane",
        hdl_toplevel_module="vec_int_lane",
        description=(
            "Vector integer lane: arithmetic, logic, shifts, Zvbb and compares at every "
            "element width, including the narrow port, against a fixed-latency Python model"
        ),
    ),
    **{
        f"vec_crypto_exec_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_crypto_exec",
            hdl_toplevel_module="vec_crypto_exec",
            description=f"Zvbc, AES, SHA-2 and GHASH structured groups, results, restart, key broadcast and exact pipeline latency at VLEN {vlen}",
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_crypto_exec_reg_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_crypto_exec",
            hdl_toplevel_module="vec_crypto_exec",
            description=(
                f"Zvbc, AES, SHA-2 and GHASH structured groups, results, key broadcast and pipeline latency with VRF_REG_DATA=1 at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GVRF_REG_DATA=1"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        (key if vlen == 256 else f"{key}_v{vlen}"): CocotbRunConfig(
            python_test_module=f"cocotb_tests.vector.test_vec_fp_{module}",
            hdl_toplevel_module="vec_fp_exec",
            description=f"{description} at VLEN {vlen} with {lanes} lanes",
            extra_env=(("FROST_TEST_VLEN", str(vlen)),),
            include_in_pytest=False,
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                f"-GLANES={lanes}",
                "-GVRF_REG_DATA=1",
                "-GPREDECODED_OVERLAP=1",
                "-GREGISTERED_HAZARD=1",
                *(("-DFROST_VEC_FP_TEST=1",) if inject else ()),
            ),
        )
        for key, module, inject, description in (
            (
                "vec_fp_random",
                "rolling",
                False,
                "Registered vector FP mixed trains, SoftFloat results, owner flags and issue calendars",
            ),
            (
                "vec_fp_roll_stall",
                "roll_stall",
                True,
                "Vector FP lane backpressure, held swaps, read-ahead restart after a stalled pair, forwarding gaps, chained adds and dependent sums",
            ),
            (
                "vec_fp_refill_identity",
                "refill_identity",
                True,
                "Vector FP current response identity, forced rereads and ordered sum boundaries",
            ),
        )
        for vlen in (256, 512)
        for lanes in (4 if vlen == 512 and module == "roll_stall" else 2,)
    },
    **{
        f"vec_fp_transcript_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_fp_transcript",
            nic_mac_clocks=False,
            description="Full FP register and fcsr transcript with serialized and uninterrupted operations",
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={vlen}"),
            extra_env=(("COCOTB_MAX_CYCLES", "12000000"),),
            include_in_pytest=False,
        )
        for vlen in (256, 512)
    },
    **{
        (
            "vec_fp_roll_unit" if vlen == 256 else "vec_fp_roll_unit_v512"
        ): CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_roll_unit",
            hdl_toplevel_module="vec_unit",
            description=f"Committed vector FP masks, younger redirects, mixed issue and delayed loads at VLEN {vlen}",
            extra_env=(("FROST_TEST_VLEN", str(vlen)),),
            include_in_pytest=False,
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
        )
        for vlen in (256, 512)
    },
    **{
        f"vec_dot_fp_{name}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_dot_fp_pair",
            hdl_toplevel_module="vec_unit",
            description=(
                "Packed dots mixed with FP, group and memory operations against an "
                f"in-order reference, {text}"
            ),
            # CI tests sharing in isolation. The exclusive ports are a local control.
            include_in_pytest=pair == 1,
            unit_shard="j" if pair else None,
            required_cases=_DOT_FP_CASES,
            verilator_extra_args=_dot_fp_isolated_args(pair),
        )
        for name, pair, text in (
            ("pair", 1, "sharing register file ports"),
            ("serial", 0, "with exclusive executors"),
        )
    },
    "vec_dot_fp_all": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_dot_fp_pair",
        hdl_toplevel_module="vec_unit",
        description=(
            "Packed dots mixed with FP and BF16 operations against an in-order "
            "reference, with port sharing, ordinary FP read-ahead and BF16 enabled together"
        ),
        unit_shard="j",
        required_cases=(*_DOT_FP_CASES, "three_options"),
        verilator_extra_args=(
            "--assert",
            "-GVLEN=256",
            "-DFROST_DOT_FP_PAIR=1",
            "-DFROST_VEC_FP_ROLLING=1",
            *_BF16_ARGS,
        ),
        extra_env=(("FROST_TEST_BF16", "1"),),
    ),
    **{
        f"vec_fp_exec_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_exec",
            hdl_toplevel_module="vec_fp_exec",
            description=(
                f"FP parallel beats, scalar insert timing, divide and root reuse, broadcasts, aliases, restart, mixed "
                f"widths, sum register crossings, BF16 narrowing and precise reduction/flag completion at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_fp_exec_reg_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_exec",
            hdl_toplevel_module="vec_fp_exec",
            description=(
                f"FP parallel beats, scalar insert timing, divide and root reuse, snapshots, sum crossings, restart "
                f"and BF16 narrowing and widening across read boundaries with VRF_REG_DATA=1 at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GVRF_REG_DATA=1"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_fp_overlap_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_overlap",
            hdl_toplevel_module="vec_fp_exec",
            description=(
                f"Independent and rounded dependent FP chains, prepared operands, register "
                f"hazards, mixed returns, sum dependencies, first/last beat flags, "
                f"queued sum order changes, masks and reset at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GVRF_REG_DATA=1"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_fp_overlap_reg_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_overlap",
            hdl_toplevel_module="vec_fp_exec",
            description=(
                f"Registered-hazard (REGISTERED_HAZARD=1, PREDECODED_OVERLAP=1) FP "
                f"forwarding, fast admissions, multi-producer hazards, first/last beat flags, "
                f"queued sum order changes, masks and reset at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-GVRF_REG_DATA=1",
                "-GPREDECODED_OVERLAP=1",
                "-GREGISTERED_HAZARD=1",
            ),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_fp_{bench}_sum_v{vlen}": CocotbRunConfig(
            python_test_module=f"cocotb_tests.vector.test_vec_fp_{bench}",
            hdl_toplevel_module="vec_fp_exec",
            description=f"{text}, sums in their own unit, at VLEN {vlen}",
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-GVRF_REG_DATA=1",
                *overlap_args,
                "-GSUM_UNIT=1",
            ),
            include_in_pytest=False,
        )
        for bench, text, overlap_args in (
            ("exec", "FP instruction families", ()),
            (
                "overlap",
                "Overlapping FP instructions and queued sum order changes",
                ("-GPREDECODED_OVERLAP=1", "-GREGISTERED_HAZARD=1"),
            ),
        )
        for vlen in (128, 256, 512)
    },
    "vec_dot_fp_pair_sum": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_dot_fp_pair",
        hdl_toplevel_module="vec_unit",
        description="Packed dots sharing register file ports, with a sum unit",
        verilator_extra_args=(*_dot_fp_isolated_args(1), "-DFROST_VEC_SUM_UNIT=1"),
        include_in_pytest=False,
    ),
    **{
        f"vec_fp_vmu{suffix}_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_vmu",
            hdl_toplevel_module="vec_unit",
            description=(
                f"FP/VMU hazards, pending scalar reads, ordered flags and BF16 "
                f"conversion and MAC with {lanes} FP lanes at VLEN {vlen}"
                + (" with the sum unit enabled" if suffix == "_sum" else "")
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", *override),
            extra_env=(("FROST_TEST_FP_LANES", str(lanes)),),
            required_cases=(
                "memory_hazards",
                "pending_fp_scalar_read",
                "overlapping_fp_csr_pending",
                "overlapping_fp_load_war",
                "overlapping_fp_load_war_data_hazard",
                "bf16_lane_width",
            ),
            unit_shard="e" if suffix == "_two" else None,
            include_in_pytest=suffix != "_sum",
        )
        for vlen in (128, 256, 512)
        for suffix, lanes, override in (
            ("", 2 if vlen == 128 else 4, ()),
            ("_two", 2, ("-GVECTOR_FP_LANES=2",)),
            ("_sum", 2 if vlen == 128 else 4, ("-DFROST_VEC_SUM_UNIT=1",)),
        )
        if suffix != "_two" or vlen != 128
    },
    "vec_operand_widths": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_operand_widths",
        hdl_toplevel_module="vec_arith_legality",
        description=(
            "Integer and FP operand widths, matrix group alignment and aliases, packed dot bounds and widening accumulator overlap "
            "legality"
        ),
        extra_env=(("FROST_VECTOR_TEST_FP", "1"),),
    ),
    "vec_source_eew": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_source_eew",
        hdl_toplevel_module="vec_lmul_legality",
        description="Masked vector data sources cannot alias the implicit EEW1 mask",
    ),
    "vec_vtype_tracker": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vtype_tracker",
        hdl_toplevel_module="vec_vtype_tracker",
        description=(
            "Configuration handoff, immediate forms, CSR vstart, memory allocation "
            "and checkpoint recovery"
        ),
    ),
    "vec_mul_lane": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_mul_lane",
        hdl_toplevel_module="vec_mul_lane",
        description=(
            "Vector multiply lane: low, high and accumulate results and widening products "
            "at every element width, plus exhaustive signed and unsigned dot byte pairs"
        ),
    ),
    "vec_mask_unit": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_mask_unit",
        hdl_toplevel_module="vec_mask_unit",
        description=(
            "Vector mask unit: full logical results, vcpop, vfirst, vmsbf/vmsif/vmsof, "
            "viota and vid against a Python model, including count 512 and first index 511"
        ),
    ),
    "vec_red_unit": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_red_unit",
        hdl_toplevel_module="vec_red_unit",
        description=(
            "Vector reduction unit: sums, logical reductions, minimum, maximum and widening "
            "sums over multi-step reductions against a Python model"
        ),
    ),
    "vec_xbar": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_xbar",
        hdl_toplevel_module="vec_xbar",
        description="Vector byte crossbar and rotator over a 256-bit element group",
        verilator_extra_args=("-GBYTES=32",),
    ),
    "vec_xbar_512": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_xbar",
        hdl_toplevel_module="vec_xbar",
        description="Vector byte crossbar and rotator over a 512-bit element group",
        verilator_extra_args=("-GBYTES=64",),
    ),
    "vec_clmul_lane": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_clmul_lane",
        hdl_toplevel_module="vec_clmul_lane",
        description="Vector carry-less multiply lane (vclmul, vclmulh) against a Python model",
    ),
    "vec_aes_group": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_aes_group",
        hdl_toplevel_module="vec_aes_group",
        description=(
            "Vector AES element group: rounds, round zero and both key-schedule steps against "
            "a Python AES model checked on the FIPS-197 examples"
        ),
    ),
    "vec_sha2_group": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_sha2_group",
        hdl_toplevel_module="vec_sha2_group",
        description=(
            "Vector SHA-2 element group: vsha2ms, vsha2cl and vsha2ch at SEW 32 and 64 against "
            "a Python model checked on the SHA-256 and SHA-512 digests of a test message"
        ),
    ),
    "vec_ghash_group": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_ghash_group",
        hdl_toplevel_module="vec_ghash_group",
        description=(
            "Vector GHASH element group (vghsh, vgmul) against the Zvkg algorithm, itself "
            "checked against the GCM specification's multiplication"
        ),
    ),
    "vec_vrf_read_arbiter": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vrf_read_arbiter",
        hdl_toplevel_module="vec_vrf_read_arbiter",
        description="Port 4 priority, synchronous capture and sustained gather requests",
    ),
    "vec_vrf": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vrf",
        hdl_toplevel_module="vec_vrf",
        description="Vector register file, 32 entries of 256 bits, 5 read and 2 write ports with unwritten bytes across readers and byte conflicts",
        verilator_extra_args=("-GDEPTH=32", "-GWIDTH=256", "-GNR=5", "-GNW=2"),
    ),
    "vec_vrf_3w": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vrf",
        hdl_toplevel_module="vec_vrf",
        description="Vector register file, 64 entries of 128 bits, 3 read and 3 write ports with unwritten bytes across readers and byte conflicts",
        verilator_extra_args=("-GDEPTH=64", "-GWIDTH=128", "-GNR=3", "-GNW=3"),
    ),
    **{
        f"vec_fp_estimate{width}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_fp_estimate",
            hdl_toplevel_module="vec_fp_estimate_multi",
            description=(
                f"FP{width} pipelined estimates: every table index, subnormal blz "
                "boundaries, mixed-format o_fmt, flags, four-cycle latency and one issue per cycle"
            ),
            verilator_extra_args=("--assert",),
            extra_env=(("FROST_ESTIMATE_WIDTH", str(width)),),
        )
        for width in (16, 32, 64)
    },
    **{
        f"vec_ordered_add{width}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_ordered_add",
            hdl_toplevel_module="vec_ordered_add_equiv_harness",
            description=(
                f"Ordered FP{width} addition against SoftFloat and the reference FMA add operation, "
                "all rounding modes, special values, cancellation, bubbles and reset"
            ),
            verilator_extra_args=(f"-GEXP={exp}", f"-GFRAC={frac}"),
        )
        for width, exp, frac in ((32, 8, 23), (64, 11, 52))
    },
    "vec_fp_contexts": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fp_contexts",
        hdl_toplevel_module="vec_fp_contexts",
        verilator_extra_args=("--assert",),
        description="Two FP owners, qualified forwarding, final-write reuse and ordered flags",
    ),
    "bf16_convert_equiv": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_bf16_lane",
        hdl_toplevel_module="bf16_convert",
        description="Exhaustive BF16 widen and sampled FP32 narrowing against integers and SoftFloat",
        verilator_extra_args=("--assert", *_BF16_ARGS),
        include_in_pytest=False,
    ),
    "bf16_scalar_equiv": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_fp_engine",
        hdl_toplevel_module="fp_engine_equiv_harness",
        description="Zfbfmin scalar NaN boxes, rounding, kill, reset and replay",
        verilator_extra_args=("--assert", "-DFROST_ZFBFMIN=1"),
        extra_env=(("FROST_TEST_BF16", "1"), ("FROST_EXPECT_DIV_UNIT", "0")),
        include_in_pytest=False,
    ),
    "bf16_scalar_boxes": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_fp_engine",
        hdl_toplevel_module="fp_engine_equiv_harness",
        unit_shard="c",
        description="Scalar BF16 rounding, NaN boxes, four-cycle latency, kill and reset",
        verilator_extra_args=("--assert",),
        extra_env=(
            ("FROST_TEST_BF16", "1"),
            ("FROST_EXPECT_DIV_UNIT", "0"),
            ("COCOTB_TEST_FILTER", "bf16_boxes$"),
        ),
        required_cases=("bf16_boxes",),
    ),
    "vec_bf16_mac": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_bf16_lane",
        hdl_toplevel_module="vec_fp_lane",
        unit_shard="h",
        description="Default-on expanded BF16 FMADD.S, sNaN, fused rounding and legacy widening reentry",
        verilator_extra_args=("--assert",),
        required_cases=("continuous_pipeline",),
    ),
    "vec_bf16_widths": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_operand_widths",
        hdl_toplevel_module="vec_arith_legality",
        unit_shard="h",
        description=(
            "BF16 geometry, matrix register groups, full SEW and restart bounds "
            "against independent intervals"
        ),
        verilator_extra_args=("--assert", "-GVLEN=256"),
        extra_env=(("FROST_TEST_BF16", "1"),),
        required_cases=("operand_widths", "dot_bounds", "bf16_geometry"),
    ),
    "vec_bf16_vmu_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fp_vmu",
        hdl_toplevel_module="vec_unit",
        description="BF16 source reservations with full conversion and load readback",
        verilator_extra_args=("--assert", "-GVLEN=256", *_BF16_ARGS),
        extra_env=(("FROST_TEST_BF16", "1"),),
        include_in_pytest=False,
    ),
    **{
        f"vec_bf16_stream{suffix}_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_bf16_stream",
            hdl_toplevel_module="vec_fp_exec",
            description=(
                f"BF16 two-lane read-ahead, contexts, aliases and cycle checks at VLEN {vlen}"
                if suffix == "_rolling_two"
                else f"BF16 real lanes, two contexts, alias preservation and cycle checks at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                f"-GVRF_REG_DATA={reg}",
                # Only two lanes use the dedicated BF16 reader.
                *(("-GLANES=2",) if suffix == "_rolling_two" else ()),
                *(f"-D{x}" for x in Bf16Profile("111", rolling=bool(rolling)).defines),
            ),
            extra_env=(
                ("FROST_VECTOR_BF16_ROLLING", str(rolling)),
                ("FROST_EXPECT_BF16_ROLLING", "1" if suffix == "_rolling_two" else "0"),
            ),
            include_in_pytest=False,
        )
        for suffix, vlen, reg, rolling in (
            ("", 256, 1, 0),
            ("_rolling", 256, 1, 1),
            ("_rolling_two", 256, 1, 1),
            ("_unreg", 256, 0, 1),
            ("", 128, 1, 1),
            ("", 512, 1, 0),
            ("_rolling", 512, 1, 1),
            ("_unreg", 512, 0, 1),
            ("_rolling_two", 512, 1, 1),
        )
    },
    "vec_fp_lane": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fp_lane",
        hdl_toplevel_module="vec_fp_lane",
        verilator_extra_args=("--assert",),
        description=(
            "Mixed FP lane units, widths, RTZ forms, wide A/B bypasses, return "
            "ownership, widening reentry, reset, fused ties, conversion cuts, "
            "divide/sqrt residuals and NaN payloads"
        ),
    ),
    "vec_fd_fma": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fd_fma",
        hdl_toplevel_module="vec_fd_fma",
        verilator_extra_args=("--assert",),
        description=(
            "Shared F/D vector arithmetic against SoftFloat, mixed formats, raw element "
            "boxing, sign mappings, subnormal addends, bubbles and reset"
        ),
    ),
    "vec_fma16": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.vector.test_vec_fma,cocotb_tests.vector.test_vec_fma16"
        ),
        hdl_toplevel_module="vec_fma",
        description=(
            "Vector FP16 FMA ties, clamps and NaN precedence against SoftFloat, plus vfmacc results "
            "and flags in every rounding mode against an exact rational reference"
        ),
        verilator_extra_args=("-GEXP=5", "-GFRAC=10"),
    ),
    "vec_fma32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fma",
        hdl_toplevel_module="vec_fma",
        description="Standalone FP32 FMA ties, subnormal addends, clamps and NaN precedence against SoftFloat",
        verilator_extra_args=("-GEXP=8", "-GFRAC=23"),
    ),
    "vec_fma64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fma",
        hdl_toplevel_module="vec_fma",
        description="Standalone FP64 FMA ties, subnormal addends, clamps and NaN precedence against SoftFloat",
        verilator_extra_args=("-GEXP=11", "-GFRAC=52"),
    ),
    "vec_fp_misc16": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fp_misc",
        hdl_toplevel_module="vec_fp_misc",
        description=(
            "Vector FP16 compare, minimum, maximum, sign injection and classify, "
            "against Berkeley SoftFloat"
        ),
        verilator_extra_args=("-GEXP=5", "-GFRAC=10"),
    ),
    "vec_fp_misc32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fp_misc",
        hdl_toplevel_module="vec_fp_misc",
        description=(
            "Vector FP32 compare, minimum, maximum, sign injection and classify, "
            "against Berkeley SoftFloat"
        ),
        verilator_extra_args=("-GEXP=8", "-GFRAC=23"),
    ),
    "vec_fp_misc64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fp_misc",
        hdl_toplevel_module="vec_fp_misc",
        description=(
            "Vector FP64 compare, minimum, maximum, sign injection and classify, "
            "against Berkeley SoftFloat"
        ),
        verilator_extra_args=("-GEXP=11", "-GFRAC=52"),
    ),
    "vec_f2i_f16_i8": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2i",
        description="Vector FP16 to 8-bit integer conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=5", "-GFRAC=10", "-GIW=8"),
    ),
    "vec_f2i_f16_i32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2i",
        description="Vector FP16 to 32-bit integer conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=5", "-GFRAC=10", "-GIW=32"),
    ),
    "vec_f2i_f32_i32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2i",
        description="Vector FP32 to 32-bit integer conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=8", "-GFRAC=23", "-GIW=32"),
    ),
    "vec_f2i_f32_i64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2i",
        description="Vector FP32 to 64-bit integer conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=8", "-GFRAC=23", "-GIW=64"),
    ),
    "vec_f2i_f64_i32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2i",
        description="Vector FP64 to 32-bit integer conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=11", "-GFRAC=52", "-GIW=32"),
    ),
    "vec_f2i_f64_i64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2i",
        description="Vector FP64 to 64-bit integer conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=11", "-GFRAC=52", "-GIW=64"),
    ),
    "vec_i2f_i8_f16": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_i2f",
        description="Vector 8-bit integer to FP16 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GIW=8", "-GEXP=5", "-GFRAC=10"),
    ),
    "vec_i2f_i32_f16": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_i2f",
        description="Vector 32-bit integer to FP16 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GIW=32", "-GEXP=5", "-GFRAC=10"),
    ),
    "vec_i2f_i16_f32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_i2f",
        description="Vector 16-bit integer to FP32 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GIW=16", "-GEXP=8", "-GFRAC=23"),
    ),
    "vec_i2f_i64_f32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_i2f",
        description="Vector 64-bit integer to FP32 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GIW=64", "-GEXP=8", "-GFRAC=23"),
    ),
    "vec_i2f_i32_f64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_i2f",
        description="Vector 32-bit integer to FP64 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GIW=32", "-GEXP=11", "-GFRAC=52"),
    ),
    "vec_i2f_i64_f64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_i2f",
        description="Vector 64-bit integer to FP64 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GIW=64", "-GEXP=11", "-GFRAC=52"),
    ),
    "vec_f2f_f16_f32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2f",
        description="Vector FP16 to FP32 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GSEXP=5", "-GSFRAC=10", "-GDEXP=8", "-GDFRAC=23"),
    ),
    "vec_f2f_f32_f64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2f",
        description="Vector FP32 to FP64 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GSEXP=8", "-GSFRAC=23", "-GDEXP=11", "-GDFRAC=52"),
    ),
    "vec_f2f_f32_f16": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2f",
        description="Vector FP32 to FP16 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GSEXP=8", "-GSFRAC=23", "-GDEXP=5", "-GDFRAC=10"),
    ),
    "vec_f2f_f64_f32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fcvt",
        hdl_toplevel_module="vec_f2f",
        description="Vector FP64 to FP32 conversion, against Berkeley SoftFloat",
        verilator_extra_args=("-GSEXP=11", "-GSFRAC=52", "-GDEXP=8", "-GDFRAC=23"),
    ),
    "vec_fdivsqrt16": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fdivsqrt",
        hdl_toplevel_module="vec_fdivsqrt",
        description="Vector FP16 divide and square root digit bounds and bitwise results against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=5", "-GFRAC=10"),
    ),
    "vec_fdivsqrt32": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fdivsqrt",
        hdl_toplevel_module="vec_fdivsqrt",
        description="Vector FP32 divide and square root digit bounds and bitwise results against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=8", "-GFRAC=23"),
    ),
    "vec_fdivsqrt64": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fdivsqrt",
        hdl_toplevel_module="vec_fdivsqrt",
        description="Vector FP64 divide and square root digit bounds and bitwise results against Berkeley SoftFloat",
        verilator_extra_args=("-GEXP=11", "-GFRAC=52"),
    ),
    "vec_fdivsqrt_multi": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_fdivsqrt",
        hdl_toplevel_module="vec_fdivsqrt_multi",
        description="Mixed FP16/FP32/FP64 division and square root with digit, busy, reset and restart checks",
        verilator_extra_args=("--assert",),
        include_in_pytest=False,
    ),
    **{
        f"vec_integer_exec_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_integer_exec",
            hdl_toplevel_module="vec_engine",
            description=(
                "Integer, fixed-point ties and saturation, masked register aliases, permutation results "
                "and terminal compress writes, packed mask logic with first reads, reduction seeds "
                "and masks at v31, first-idle iota reseeding, overlap and vstart boundaries, "
                "whole-register bursts, compare masks across narrow and wide groups, "
                "and continuous multiply, MAC, packed dot and reduction beats with byte enables, "
                "scalar insert, packed carry, borrow and extension with exact write slots and byte enables "
                "plus simultaneous divider returns, element routing and Zvkt operand-independent latency"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
        )
        for vlen in (128, 256, 512)
    },
    "vec_head_mmu_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_head_mmu",
        hdl_toplevel_module="vec_head_mmu",
        description=(
            "Head vector translation, split-page sector ranges and retries, invalidation during leaf "
            "checks, walk-fault cause and latency, "
            "mixed cached and uncached fields, restart trims, commit shield, "
            "partial faults, cached FF/stride-8 sectors, masked stride-8 DDR to IO transitions, "
            "index register reuse across mask gaps, index reload with retained translations, "
            "indexed faults without the cached tier, mid-run interrupts, segment device prechecks "
            "and replay, uncached runs (all forms, "
            "mask and whole-register restarts, "
            "registered grant, Svpbmt NC/IO, faults and IRQ vstart), translation reuse "
            "across instructions (permissions, clears, superpage frames, canonicality and invalidation), "
            "and pointer masking (PMLEN 7 and 16 tagged spans, FF trims, uncached runs "
            "and interrupt resumes) at VLEN 128"
        ),
        verilator_extra_args=("--assert", "-GVLEN=128"),
    ),
    "vec_head_mmu_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_head_mmu",
        hdl_toplevel_module="vec_head_mmu",
        description=(
            "Head vector translation, split-page sector ranges and retries, invalidation during leaf "
            "checks, walk-fault cause and latency, "
            "mixed cached and uncached fields, restart trims, commit shield, "
            "partial faults, cached FF/stride-8 sectors, masked stride-8 DDR to IO transitions, "
            "index register reuse across mask gaps, index reload with retained translations, "
            "indexed faults without the cached tier, mid-run interrupts, segment device prechecks "
            "and replay, uncached runs (all forms, "
            "mask and whole-register restarts, "
            "registered grant, Svpbmt NC/IO, faults and IRQ vstart), translation reuse "
            "across instructions (permissions, clears, superpage frames, canonicality and invalidation), "
            "and pointer masking (PMLEN 7 and 16 tagged spans, FF trims, uncached runs "
            "and interrupt resumes) at VLEN 256"
        ),
        verilator_extra_args=("--assert", "-GVLEN=256"),
    ),
    "vec_head_mmu_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_head_mmu",
        hdl_toplevel_module="vec_head_mmu",
        description=(
            "Head vector translation, split-page sector ranges and retries, invalidation during leaf "
            "checks, walk-fault cause and latency, "
            "mixed cached and uncached fields, restart trims, commit shield, "
            "partial faults, cached FF/stride-8 sectors, masked stride-8 DDR to IO transitions, "
            "index register reuse across mask gaps, index reload with retained translations, "
            "indexed faults without the cached tier, mid-run interrupts, segment device prechecks "
            "and replay, uncached runs (all forms, "
            "mask and whole-register restarts, "
            "registered grant, Svpbmt NC/IO, faults and IRQ vstart), translation reuse "
            "across instructions (permissions, clears, superpage frames, canonicality and invalidation), "
            "and pointer masking (PMLEN 7 and 16 tagged spans, FF trims, uncached runs "
            "and interrupt resumes) and full-width matrix tile transfers at VLEN 512"
        ),
        verilator_extra_args=("--assert", "-GVLEN=512"),
    ),
    **{
        f"vec_head_mmu_zvvm_tile_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_head_mmu",
            hdl_toplevel_module="vec_head_mmu",
            description=(
                f"Zvvm 0.9.0 tile-only load/store legality, linear spans, span-exit redirects, "
                f"TileWalk oracle, split-page faults, Ssnpm, reuse, IRQ resume and bus errors at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                f"-GSTRIDE_SPAN={int(vlen == 128)}",
                "-DFROST_VECTOR_ZVVM_TILE=1",
                "-DFROST_VECTOR_ZVVM_INT=0",
                "-DFROST_VECTOR_ZVVM_BF16=0",
            ),
            unit_shard="e",
        )
        for vlen in (128, 256)
    },
    "vec_head_mmu_zvvm_tile_stride_span_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_head_mmu",
        hdl_toplevel_module="vec_head_mmu",
        description=(
            "Zvvm 0.9.0 tile load/store with STRIDE_SPAN=1 at VLEN 256 "
            "(tiles never take stride-8 span or sector shortcuts)"
        ),
        verilator_extra_args=(
            "--assert",
            "-GVLEN=256",
            "-GSTRIDE_SPAN=1",
            "-DFROST_VECTOR_ZVVM_TILE=1",
        ),
        unit_shard="e",
    ),
    "vec_page_reuse": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_page_reuse",
        hdl_toplevel_module="vec_page_reuse",
        description=(
            "Head translation reuse: four entries, separate rights, registered held copies, "
            "round-robin fills, duplicate removal and clear priority against a model"
        ),
        verilator_extra_args=("--assert",),
    ),
    "vec_vmu_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vmu",
        hdl_toplevel_module="vec_vmu",
        description=(
            "VMU sector ordering, short load issue and writeback, per-command masks and "
            "data, stalled slots, busy ID bypass, "
            "writeback under slot reuse, overlapping split loads, overlapping loads of "
            "different register widths, restart, replacement during a partial write, two-context "
            "programs and copies whose stores read partly "
            "written registers or v0 windows below the register file, against in-order "
            "execution at VLEN 128"
        ),
        verilator_extra_args=("--assert", "-GVLEN=128"),
    ),
    "vec_vmu_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vmu",
        hdl_toplevel_module="vec_vmu",
        description=(
            "VMU sector ordering, short load issue and writeback, per-command masks and "
            "data, stalled slots, busy ID bypass, "
            "writeback under slot reuse, overlapping split loads, overlapping loads of "
            "different register widths, restart, replacement during a partial write, two-context "
            "programs and copies whose stores read partly "
            "written registers or v0 windows below the register file, against in-order "
            "execution at VLEN 256"
        ),
        verilator_extra_args=("--assert", "-GVLEN=256"),
    ),
    "vec_vmu_v512": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vmu",
        hdl_toplevel_module="vec_vmu",
        description=(
            "VMU sector ordering, short load issue and writeback, per-command masks and "
            "data, stalled slots, busy ID bypass, "
            "writeback under slot reuse, overlapping split loads, overlapping loads of "
            "different register widths, restart, replacement during a partial write, two-context "
            "programs and copies whose stores read partly "
            "written registers or v0 windows below the register file, against in-order "
            "execution at VLEN 512"
        ),
        verilator_extra_args=("--assert", "-GVLEN=512"),
    ),
    # The unit benches with FROST_VEC_STRIDE_SPAN's parameter set
    **{
        f"vec_{unit}_stride_span_v{vlen}": CocotbRunConfig(
            python_test_module=f"cocotb_tests.vector.test_vec_{unit}",
            hdl_toplevel_module=f"vec_{unit}",
            description=f"{text} at VLEN {vlen}; CLI-only",
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GSTRIDE_SPAN=1"),
            include_in_pytest=False,
        )
        for unit, text in (
            (
                "head_mmu",
                "Head vector translation with page-local stride-8 word loads as one span "
                "and every other strided form as checked elements or sectors",
            ),
            (
                "vmu",
                "VMU programs with stride-8 loads of many sectors against in-order execution",
            ),
        )
        for vlen in (128, 256, 512)
    },
    # The unit bench with FROST_VEC_FAST_TURN's parameter set
    **{
        f"vec_vmu_fast_turn_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_vmu",
            hdl_toplevel_module="vec_vmu",
            description=(
                "VMU programs with contexts that take the next command in their done "
                f"cycle, against in-order execution at VLEN {vlen}; CLI-only"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GFAST_TURN=1"),
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    "vec_engine_v256": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_engine",
        hdl_toplevel_module="vec_engine",
        description="VLEN 256 integer model comparison with idle checks before issue and within 500 clocks",
        verilator_extra_args=("-GVLEN=256",),
    ),
    **{
        f"vec_head_controls_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_head_controls",
            hdl_toplevel_module="vec_head_mmu",
            description=(
                "Vector head preparation, cached decode admission, cancelled walk ownership, flush, trap, "
                "interrupt boundaries, held index reads, uncached store grant loss "
                "and response drain for "
                "single elements and checked sectors"
            ),
            # The bench drives the ROB head directly, including mid-run mismatches.
            verilator_extra_args=(
                "--assert",
                "+define+FROST_TEST_VEC_HEAD_MISMATCH",
                f"-GVLEN={vlen}",
            ),
        )
        for vlen in (128, 256, 512)
    },
    # RVY builds only: the head
    # checks no capability without it.
    **{
        f"vec_head_mmu_rvy_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_head_mmu_rvy",
            hdl_toplevel_module="vec_head_mmu",
            description=(
                "RVY: the vector head's capability check of every form against a model: "
                "refusal at the first, a middle and the last element, inactive elements, "
                "whole segments and their first refused field, sector groups, prepared "
                "spans, translation, the frame and rights of a page that a later "
                "instruction uses again, tiles that end at the bound, cross a page, "
                "resume at vstart or run as one span, and ddc in Integer Pointer Mode, "
                f"at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_head_mmu_rvy_stride_span_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_head_mmu_rvy",
            hdl_toplevel_module="vec_head_mmu",
            description=(
                "RVY: the vector head's capability check with page-local stride-8 word "
                f"loads as one span, at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GSTRIDE_SPAN=1"),
            include_in_pytest=False,
        )
        for vlen in (128, 256, 512)
    },
    "vec_vmt": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_vmt",
        hdl_toplevel_module="vec_vmt",
        description=(
            "Vector memory table allocation, retirement, registered flush cleanup, paired completions, generations and ranges "
            "against a model of its lifecycle"
        ),
    ),
    "vec_hold_rows": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_hold_rows",
        hdl_toplevel_module="vec_hold_rows",
        description=(
            "Range-ordering holds of a scalar queue against the vector memory table, "
            "against a reference model with tag rollback and delayed flush cleanup"
        ),
    ),
    "vec_hold_rows_direct": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_hold_rows",
        hdl_toplevel_module="vec_hold_rows",
        description=(
            "Range-ordering holds with per-entry address inputs (the store queue's "
            "form), against a reference model with tag rollback and delayed flush cleanup"
        ),
        verilator_extra_args=("-GDIRECT_ADDR=1",),
    ),
    "vec_engine_v128": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_engine",
        hdl_toplevel_module="vec_engine",
        description="VLEN 128 integer model comparison with idle checks before issue and within 500 clocks",
        verilator_extra_args=("-GVLEN=128",),
    ),
    **{
        f"vec_engine_split_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_engine_split",
            hdl_toplevel_module="vec_engine",
            description=(
                "First-use equal operands across all four executors, tail bytes across "
                "readers, split-issue hazards, four-cycle compare spacing, dependent reads, "
                "mixed-width MAC and wide product forwarding, crypto port handoff and "
                f"o_grp_ready at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}", "-GSPLIT_ISSUE=1"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_unit_offhead_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_unit_offhead",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Vector unit off-head completion, consecutive result admission, full/partial flushes, ROB wrap, "
                f"read-port ownership, prepared handoff, commit staging, nearly full VIQ, allocation-faulted crypto head completion "
                f"and an off-head read and a page walk held by queued memory at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_unit_memorder_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_unit_memorder",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Vector unit arithmetic beside memory transfers: register and memory order "
                f"of retired programs against an in-order reference, with stalled and "
                f"reordered line-client responses, reversed two-page loads, "
                f"PMU handshake timing and stall priority, "
                f"drain after a single arithmetic commit, whole moves, mixed-width chains, "
                f"packed source reservations during loads, "
                f"store and load completion collisions, context reuse, "
                f"continuous integer issue, ordered integer writes and saturation across "
                f"configuration changes, reset during execution, whole moves and arithmetic "
                f"at every active restart index, full-length mask counts and scalar extraction, "
                f"mixed integer programs checked against Spike after each instruction, "
                f"short reductions, crypto forwarding, "
                f"empty crypto instructions, key dependencies, retired writes across flush, "
                f"load preparation across a younger redirect, "
                f"masked reductions and viota beside memory, "
                f"FP CSR ownership across posted stores "
                f"and a full flush, a full retired queue across flush, and a load response "
                f"error on the edge another load is accepted, checked-sector handoff and "
                f"VMT reuse at drain, retired spans and ROB/VMT slot reuse after sector cancellation, and early "
                f"retired loads' held register writes across a younger flush and a "
                f"response error, at VLEN {vlen}"
            ),
            verilator_extra_args=("--assert", f"-GVLEN={vlen}"),
        )
        for vlen in (128, 256, 512)
    },
    **{
        f"vec_unit_memorder_zvvm_tile_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_unit_memorder",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Zvvm 0.9.0 tile load/store ordering and VMT reuse at drain beside vector arithmetic, "
                f"VMU and uncached fallback at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-DFROST_VECTOR_ZVVM_TILE=1",
            ),
            unit_shard="e",
        )
        for vlen in (128, 256)
    },
    **{
        f"vec_unit_memorder_zvvm_tile_legacy_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.vector.test_vec_unit_memorder",
            hdl_toplevel_module="vec_unit",
            description=(
                f"Zvvm 0.9.0 tile load/store ordering and VMT reuse at drain beside vector arithmetic, "
                f"VMU and uncached fallback with early load, stride span and fast turn disabled at VLEN {vlen}"
            ),
            verilator_extra_args=(
                "--assert",
                f"-GVLEN={vlen}",
                "-GEARLY_LOAD=0",
                "-GSTRIDE_SPAN=0",
                "-GFAST_TURN=0",
                "-DFROST_VECTOR_ZVVM_TILE=1",
            ),
            unit_shard="e",
        )
        for vlen in (128, 256)
    },
    "divider": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_divider",
        hdl_toplevel_module="divider",
        description=(
            "Radix-16 RV64 division digit bounds, results, latency, backpressure, and cancellation"
        ),
        verilator_extra_args=("-GWIDTH=64",),
    ),
    "int_muldiv_shim": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_int_muldiv_shim",
        hdl_toplevel_module="int_muldiv_shim",
        description=(
            "Integer and carry-less multiplication, tiled reduction timing, "
            "exceptional division, simultaneous results, backpressure and recovery"
        ),
    ),
    "int_muldiv_shim_direct": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_int_muldiv_direct",
        hdl_toplevel_module="int_muldiv_shim",
        description="Direct integer multiply completion cycles, mixed operations, and flushes",
        verilator_extra_args=("-GDIRECT_MUL=1",),
    ),
    "int_muldiv_shim_direct_full_width": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_int_muldiv_direct",
        hdl_toplevel_module="int_muldiv_shim",
        description="Direct completions with full-width MULW arithmetic",
        verilator_extra_args=("-GDIRECT_MUL=1", "-GSHORT_WORD_OPS=0"),
        extra_env=(("FROST_TEST_SHORT_WORD_OPS", "0"),),
    ),
    "int_muldiv_shim_full_width": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_int_muldiv_shim",
        hdl_toplevel_module="int_muldiv_shim",
        description="Integer MUL/DIV completion races and tiled reduction timing with full-width MULW",
        verilator_extra_args=("-GSHORT_WORD_OPS=0",),
        extra_env=(("FROST_TEST_SHORT_WORD_OPS", "0"),),
    ),
    "fp_shim": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_fp_shim",
        hdl_toplevel_module="fp_shim",
        description=(
            "FP formats, fast-path latency, engine handoff, result tags, and flush handling"
        ),
    ),
    "fp_shim_pipe": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.fu_shims.test_fp_shim_pipe",
        hdl_toplevel_module="fp_shim",
        description="FP formats, tracker tags, forward wake, values and FIFO completion cycles",
        unit_shard="e",
        verilator_extra_args=("--assert", "-GPIPELINE=1", "-GLAUNCH_SQUASH=1"),
    ),
    "fp_engine_equiv": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_fp_engine",
        hdl_toplevel_module="fp_engine_equiv_harness",
        description=(
            "F/D, Zfh and Zfa results and flags against their references, "
            "including cancellation, fused ties, conversion cuts, divide/sqrt residuals, latency limits "
            "and request tracking across kill, reset and replay"
        ),
        extra_env=(("FROST_EXPECT_DIV_UNIT", "0"),),
    ),
    "fp_div_equiv": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_fp_engine",
        hdl_toplevel_module="fp_engine_equiv_harness",
        description=(
            "fp_engine with H/S/D FDIV and FSQRT on the unified divider/sqrt unit matches "
            "Berkeley SoftFloat, including digit bounds, exact boundary cases, kill, reset and replay"
        ),
        verilator_extra_args=("-GDIV_UNIT=1",),
        extra_env=(("FROST_EXPECT_DIV_UNIT", "1"),),
    ),
    "fp_fma_pipe_equiv": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_fp_fma_pipe",
        hdl_toplevel_module="fp_fma_pipe_equiv_harness",
        description=(
            "Pipelined H/S/D add, multiply and FMA match Berkeley SoftFloat bit for "
            "bit at one operation per cycle, including subnormal addends, alignment limits and NaN boxing"
        ),
    ),
    "dispatch": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.dispatch.test_dispatch",
        hdl_toplevel_module="dispatch",
        description=(
            "Predicted-path pairing, fetch fault priority over ECALL and EBREAK, lookup-based "
            "operand values, and resource stalls"
        ),
    ),
    "dispatch_raw_int_rf": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.dispatch.test_dispatch",
        hdl_toplevel_module="dispatch",
        description="Predicted-path pairing, raw integer operands, and resource stalls",
        verilator_extra_args=("-GRAW_INT_RF_VALUES=1",),
        extra_env=(("FROST_DISPATCH_RAW_INT_RF_VALUES", "1"),),
        unit_shard="f",
    ),
    "branch_jump_unit": CocotbRunConfig(
        python_test_module="cocotb_tests.ex_stage.test_branch_jump_unit",
        hdl_toplevel_module="branch_jump_unit",
        description="Branch and jump target resolution",
    ),
    "commit_actions": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.commit.test_commit_actions",
        hdl_toplevel_module="commit_actions",
        description="Commit register writes, CSR writeback, and instruction retirement "
        "counts",
    ),
    "ex_comb_synthesizer": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.recovery.test_ex_comb_synthesizer",
        hdl_toplevel_module="ex_comb_synthesizer",
        description=(
            "Recovery priority, independent BTB update selection, and early JALR "
            "training and return-stack replay, with COLD_RETURN=0"
        ),
        verilator_extra_args=("-GCOLD_RETURN=0",),
    ),
    "ex_comb_synthesizer_cold_return": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.recovery.test_ex_comb_synthesizer",
        hdl_toplevel_module="ex_comb_synthesizer",
        description=(
            "The recovery and training cases with COLD_RETURN=1, where a correct "
            "return or JAL installs its fast-BTB entry at commit"
        ),
        verilator_extra_args=("-GCOLD_RETURN=1",),
        unit_shard="i",
    ),
    "early_misprediction_recovery": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.recovery.test_early_misprediction_recovery",
        hdl_toplevel_module="early_misprediction_recovery",
        description="Early recovery and sampled fatal-stop hold, including reset and flush overlaps",
        verilator_extra_args=("--assert",),
    ),
    "misprediction_flush_controller": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.recovery.test_misprediction_flush_controller",
        hdl_toplevel_module="misprediction_flush_controller",
        description="Registered fetch flush, recovery priority, and checkpoint release",
    ),
    "tage_history": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.recovery.test_tage_history",
        hdl_toplevel_module="tage_history",
        description="Predictor histories, saved lookup rewind at recovery, and retirement training",
    ),
    "branch_resolution": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.recovery.test_branch_resolution",
        hdl_toplevel_module="branch_resolution",
        description="Branch outcomes and misprediction detection during recovery",
    ),
    "data_mem_response_mux": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_data_mem_response_mux",
        hdl_toplevel_module="data_mem_response_mux_tb",
        description="Portable response selection matches the reference through the "
        "memory router",
    ),
    "data_mem_response_mux_xilinx": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_data_mem_response_mux",
        hdl_toplevel_module="data_mem_response_mux_tb",
        description="Xilinx LUT response selection matches the reference through the "
        "memory router",
        verilator_extra_args=("+define+FROST_XILINX_PRIMS",),
    ),
    "l2_stream_prefetcher": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_stream_prefetcher",
        hdl_toplevel_module="l2_stream_prefetcher",
        description="Stream confirmation, read distance, page bounds, and the in-flight cap",
    ),
    "l2_stream_prefetcher_8": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_stream_prefetcher",
        hdl_toplevel_module="l2_stream_prefetcher",
        description="Eight outstanding prefetch reads, page bounds, and response ID reuse",
        verilator_extra_args=("-GMAX_INFLIGHT=8",),
    ),
    "l2_stream_prefetcher_if": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_stream_prefetcher",
        hdl_toplevel_module="l2_stream_prefetcher",
        description="Instruction streams preserve a window of twice the read distance",
        verilator_extra_args=("-GSTREAMS=2", "-GIGNORE_BACKWARD=1"),
    ),
    "cached_tier_adapter": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_cached_tier_adapter",
        hdl_toplevel_module="cached_tier_adapter",
        description=(
            "Shared line requests for reads of one line, store and LR/AMO ordering, "
            "sparse line grants and out-of-order responses against a line-port model"
        ),
    ),
    "cached_tier_adapter_split": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_cached_tier_adapter",
        hdl_toplevel_module="cached_tier_adapter",
        description=(
            "The cached_tier_adapter bench with the read request split on its late "
            "term (SPLIT_READ_REQ) in the component configuration"
        ),
        verilator_extra_args=("-GSPLIT_READ_REQ=1",),
        extra_env=(("ADAPTER_SPLIT_READ_REQ", "1"),),
    ),
    "data_mem_request_router": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_data_mem_request_router",
        hdl_toplevel_module="data_mem_request_router",
        description=(
            "Memory-request arbitration, NC and IO store lanes, device staging, "
            "store draining, and flush handling"
        ),
    ),
    "data_mem_request_router_axi": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_data_mem_request_router_axi",
        hdl_toplevel_module="data_mem_request_router",
        description=(
            "Variable-latency uncached reads and writes, PBMT BRAM lanes, IO read arming and live NC reads, "
            "flush cancellation, response arbitration, and AXI error delivery"
        ),
        verilator_extra_args=("-GVARIABLE_UNCACHED=1",),
    ),
    "data_mem_request_router_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.memory.test_data_mem_request_router",
        hdl_toplevel_module="data_mem_request_router",
        description="Router BRAM, device, alias and cached boundaries at 1 GiB DDR",
        include_in_pytest=False,
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=30",),
    ),
    "trap_unit": CocotbRunConfig(
        python_test_module="cocotb_tests.control.test_trap_unit",
        hdl_toplevel_module="trap_unit",
        description=(
            "Synchronous cause delegation through store drain, interrupt progress "
            "and retry priority after partial or complete withdrawal for M and S targets, "
            "counter overflow, return arbitration and store draining"
        ),
    ),
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.lib.test_sdp_dist_ram_init",
            hdl_toplevel_module="sdp_dist_ram_init",
            description=f"Sparse {1 << addr}x{width} image, disabled writes and asynchronous reads",
            verilator_extra_args=(
                f"-GADDR_WIDTH={addr}",
                f"-GDATA_WIDTH={width}",
                "-GUSE_INIT_FILE=1",
                f"-GINIT_FILE='\"../verif/cocotb_tests/lib/{image}.mem\"'",
            ),
            required_cases=("image_and_overwrites",),
            unit_shard="h",
        )
        for name, addr, width, image in (
            ("sdp_dist_ram_init_min", 1, 32, "ram_min"),
            ("sdp_dist_ram_init", 13, 1, "ram_bit"),
            ("sdp_dist_ram_init_wide", 13, 32, "ram_wide"),
        )
    },
    "packed_tag_uram_13": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sdp_packed_tag_uram",
        hdl_toplevel_module="sdp_packed_tag_uram",
        description=(
            "Packed tag RAM reads and writes with 13-bit entries and production "
            "hardware storage"
        ),
        verilator_extra_args=(
            "-GADDR_WIDTH=16",
            "-GDATA_WIDTH=13",
            "-GREAD_LATENCY=3",
            "-GSUPPORT_BULK_CLEAR=0",
        ),
        extra_env=(("PACKED_TAG_TEST_BULK_CLEAR", "0"),),
    ),
    "packed_tag_uram_13_clear": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sdp_packed_tag_uram",
        hdl_toplevel_module="sdp_packed_tag_uram",
        description="Packed tag RAM reads, writes, and simulation bulk clear with "
        "13-bit entries",
        verilator_extra_args=(
            "-GADDR_WIDTH=5",
            "-GDATA_WIDTH=13",
            "-GREAD_LATENCY=3",
            "-GSUPPORT_BULK_CLEAR=1",
        ),
        extra_env=(("PACKED_TAG_TEST_BULK_CLEAR", "1"),),
    ),
    "packed_tag_uram_22": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sdp_packed_tag_uram",
        hdl_toplevel_module="sdp_packed_tag_uram",
        description=(
            "Packed tag RAM reads and writes with 22-bit entries and two slots per "
            "hardware row"
        ),
        verilator_extra_args=(
            "-GADDR_WIDTH=5",
            "-GDATA_WIDTH=22",
            "-GREAD_LATENCY=3",
            "-GSUPPORT_BULK_CLEAR=0",
        ),
        extra_env=(("PACKED_TAG_TEST_BULK_CLEAR", "0"),),
    ),
    "packed_tag_uram_15_groups4": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sdp_packed_tag_uram",
        hdl_toplevel_module="sdp_packed_tag_uram",
        description=(
            "Packed tag RAM reads of four-entry groups and masked writes with "
            "15-bit entries, one group per hardware row, as the L2 reads a set"
        ),
        verilator_extra_args=(
            "-GADDR_WIDTH=15",
            "-GDATA_WIDTH=15",
            "-GREAD_LATENCY=3",
            "-GREAD_WORDS=4",
            "-GSUPPORT_BULK_CLEAR=0",
        ),
        extra_env=(("PACKED_TAG_TEST_BULK_CLEAR", "0"),),
    ),
    "packed_tag_uram_24_groups4_clear": CocotbRunConfig(
        python_test_module="cocotb_tests.test_sdp_packed_tag_uram",
        hdl_toplevel_module="sdp_packed_tag_uram",
        description=(
            "Packed tag RAM four-entry groups spread over two banks with 24-bit "
            "entries, and simulation bulk clear"
        ),
        verilator_extra_args=(
            "-GADDR_WIDTH=6",
            "-GDATA_WIDTH=24",
            "-GREAD_LATENCY=3",
            "-GREAD_WORDS=4",
            "-GSUPPORT_BULK_CLEAR=1",
        ),
        extra_env=(("PACKED_TAG_TEST_BULK_CLEAR", "1"),),
    ),
    "frost_cache_wide_addr": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_wide",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64 GiB DDR-offset identity across cache fill and eviction",
        verilator_extra_args=(
            "-GADDR_WIDTH=37",
            "-GAXI_ADDR_WIDTH=36",
            "-DFROST_WIDE_DDR_TEST",
        ),
    ),
    # The ASIC memory shapes and the legacy 256 x 36 wrapper case.
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.test_sram_macros",
            hdl_toplevel_module=toplevel,
            description=f"{memory} from the ASIC flow's SRAM macros, including tile endpoints and write enables",
            verilator_extra_args=("+define+FROST_SRAM_MACROS", *parameters),
            extra_env=(("SRAM_MACRO_GRID", grid),),
        )
        for name, toplevel, memory, grid, parameters in (
            (
                "sram_macros_l2_data",
                "sdp_ram_byte_en",
                "L2 data array",
                "1x8",
                (
                    "-GDATA_WIDTH=512",
                    "-GADDR_WIDTH=12",
                    "-GREAD_LATENCY=6",
                    "-GWRITE_LATENCY=2",
                    "-GREGISTER_READ_INPUT=1",
                    "-GREGISTER_READ_OUTPUT=1",
                ),
            ),
            (
                "sram_macros_l1d_data",
                "sdp_ram_byte_en",
                "L1D data array",
                "1x4",
                (
                    "-GDATA_WIDTH=256",
                    "-GADDR_WIDTH=12",
                    "-GREAD_LATENCY=2",
                    "-GWRITE_LATENCY=1",
                    "-GREGISTER_READ_INPUT=0",
                    "-GREGISTER_READ_OUTPUT=0",
                ),
            ),
            (
                "sram_macros_l1i_data",
                "sdp_ram_byte_en",
                "L1I data bank of one way",
                "1x4",
                (
                    "-GDATA_WIDTH=256",
                    "-GADDR_WIDTH=7",
                    "-GREAD_LATENCY=1",
                    "-GWRITE_LATENCY=1",
                    "-GREGISTER_READ_INPUT=0",
                    "-GREGISTER_READ_OUTPUT=0",
                ),
            ),
            (
                "sram_macros_l2_tags",
                "sdp_packed_tag_uram",
                "L2 tag array, a set's four ways read together",
                "1x4",
                (
                    "-GADDR_WIDTH=12",
                    "-GDATA_WIDTH=18",
                    "-GREAD_LATENCY=3",
                    "-GREAD_WORDS=4",
                ),
            ),
            (
                "sram_macros_l2_tags_clear",
                "sdp_packed_tag_uram",
                "L2 tag array with simulation's bulk clear",
                "1x4",
                (
                    "-GADDR_WIDTH=12",
                    "-GDATA_WIDTH=18",
                    "-GREAD_LATENCY=3",
                    "-GREAD_WORDS=4",
                    "-GSUPPORT_BULK_CLEAR=1",
                ),
            ),
            (
                "sram_macros_l1d_tags",
                "sdp_block_ram",
                "L1D tag or hit-copy array of one way",
                "1x1",
                ("-GADDR_WIDTH=10", "-GDATA_WIDTH=20"),
            ),
            (
                "sram_macros_l1d_tags_clear",
                "sdp_block_ram",
                "L1D tag array of one way with simulation's bulk clear",
                "1x1",
                ("-GADDR_WIDTH=10", "-GDATA_WIDTH=20", "-GSUPPORT_BULK_CLEAR=1"),
            ),
            (
                "sram_macros_btb_payload",
                "sdp_block_ram",
                "256 x 36 SRAM wrapper coverage (unused by the current design)",
                "1x1",
                ("-GADDR_WIDTH=8", "-GDATA_WIDTH=36"),
            ),
            (
                "sram_macros_nic_fifo",
                "sdp_block_ram_dc",
                "NIC transmit FIFO or one receive FIFO tile",
                "1x1",
                ("-GADDR_WIDTH=9", "-GDATA_WIDTH=68"),
            ),
            (
                "sram_macros_imem_cold",
                "sdp_block_ram_dc_init",
                "Instruction memory cold bank of one parity, from a starting image",
                "2x1",
                (
                    "-GADDR_WIDTH=14",
                    "-GDATA_WIDTH=28",
                    "-GUSE_INIT_FILE=1",
                    "-GINIT_FILE='\"../verif/cocotb_tests/sram_init.mem\"'",
                ),
            ),
            (
                "sram_macros_imem_lanes",
                "sdp_block_ram_dc_init",
                "Instruction memory four-bit bank of one parity",
                "2x1",
                ("-GADDR_WIDTH=14", "-GDATA_WIDTH=4"),
            ),
            (
                "sram_macros_data_memory",
                "tdp_bram_dc_byte_en",
                "256 KiB low data memory",
                "8x1",
                ("-GDATA_WIDTH=64", "-GADDR_WIDTH=15", "-GUSE_INIT_FILE=0"),
            ),
        )
    },
    "frost_cache_hierarchy_errors": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_hierarchy_errors",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Read errors and successful retries through all four hierarchy clients",
        verilator_extra_args=("-GENABLE_RESPONSE_ERRORS=1", "-GSIM_FAST_MAINT=1"),
    ),
    "fetch_provider_errors": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.predecode.test_fetch_provider_errors,"
            "cocotb_tests.predecode.test_fetch_provider_pair"
        ),
        hdl_toplevel_module="fetch_provider",
        description="Instruction read faults, same-VA retries, translation replacement, invalidation progress and line straddles",
        verilator_extra_args=("--assert", "-GENABLE_RESPONSE_ERRORS=1"),
        extra_env=(("FROST_FETCH_RESPONSE_ERRORS", "1"),),
    ),
    "fetch_provider_uncached": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.predecode.test_fetch_provider_uncached,"
            "cocotb_tests.predecode.test_fetch_provider_pair"
        ),
        hdl_toplevel_module="fetch_provider",
        description="Uncached 8-byte fetch identity, invalidation progress, translation recovery, bus-error retries and replay handoff",
        extra_env=(("FROST_FETCH_RESPONSE_ERRORS", "1"),),
        verilator_extra_args=(
            "--assert",
            "-GLINE_BYTES=8",
            "-GLINE_ID_BITS=1",
            "-GVICTIM_LINES=0",
            "-GENABLE_RESPONSE_ERRORS=1",
            "-GCACHED_PROVIDER=0",
        ),
    ),
    "frost_cache_errors": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_errors",
        hdl_toplevel_module="frost_cache",
        description=(
            "Refill progress under hit traffic, invalidation across mixed fills, read errors without cache poisoning, dirty data retention, "
            "and probe-free no-fetch installs behind older dirty writebacks"
        ),
        verilator_extra_args=(
            "-GENABLE_RESPONSE_ERRORS=1",
            "-GCACHE_SIZE_BYTES=1024",
            "-GNUM_WAITERS=2",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.integration.test_fence_pair_drain",
            hdl_toplevel_module="cpu_top",
            description=f"{instruction} retirement behind a two-sector store during dirty "
            "upper-sector replacement, with and without a queued DMA reader",
            extra_env=(("COCOTB_TEST_FILTER", f"{name}$"),),
            verilator_extra_args=(
                "--assert",
                "-GENABLE_COHERENCE=1",
                "-GCACHE_NORMAL_MEMORY=1",
                "-GL1D_NUM_MSHR=3",
                "-GL1_CACHE_BYTES=128",
                "-GL1D_WAYS=1",
                "-GL1I_CACHE_BYTES=256",
                "-GL1I_WAYS=1",
                "-GL2_CACHE_BYTES=512",
                "-GL2_WAYS=4",
                "-GL2_PREFETCH=0",
            ),
        )
        for name, instruction in (
            ("fence_pair_drain", "FENCE RW,RW"),
            ("fence_i_pair_drain", "FENCE.I"),
        )
    },
    "rva23_cached_memory": CocotbRunConfig(
        required_cases=(
            "zic64b",
            "za64rs",
            "ziccrse",
            "ziccif",
            "ziccamoa",
            "test_byte_reservation_reuse",
            "test_byte_amo_relations",
        ),
        python_test_module="cocotb_tests.integration.test_rva23_memory",
        hdl_toplevel_module="cpu_top",
        description=(
            "X3 cached DDR profile companions for Zic64b, Ziccif, Ziccrse, "
            "Ziccamoa and Za64rs with coherent DMA, LR/SC reuse and contended AMO operand pairs (CLI only)"
        ),
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1I_CACHE_BYTES=65536",
            "-GMISALIGNED_HW=1",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    "rva23_parcel_edges": CocotbRunConfig(
        required_cases=("rva23_parcel_edges",),
        python_test_module="cocotb_tests.integration.test_rva23_parcel_edges",
        hdl_toplevel_module="cpu_top",
        description=(
            "Physical-aperture edges for aligned 16- and 32-bit code publication against "
            "coherent writes, cache-block ownership at the first and last blocks, and a "
            "coherent RAM peer ordering a doorbell flag and payload (CLI only)"
        ),
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1I_CACHE_BYTES=65536",
            "-GMISALIGNED_HW=1",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    "rva23_atomic_edges": CocotbRunConfig(
        required_cases=("rva23_atomic_edges",),
        python_test_module="cocotb_tests.integration.test_rva23_atomic_edges",
        hdl_toplevel_module="cpu_top",
        description=(
            "Message passing through W and D AMO flags after an Sv39 alias change at the "
            "first and last doubleword of coherent DDR against enumerated legal histories, "
            "and a repaired LR/SC reservation under an external byte write (CLI only)"
        ),
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1I_CACHE_BYTES=65536",
            "-GMISALIGNED_HW=1",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    "rva23_alias_device": CocotbRunConfig(
        required_cases=("rva23_alias_device",),
        python_test_module="cocotb_tests.integration.test_rva23_alias_device",
        hdl_toplevel_module="platform_top",
        description=(
            "External-DDR platform leg: PBMT alias read behind a dirty store, DMA engine "
            "START and DONE ordering, and a timer interrupt inside the alias window (CLI only)"
        ),
        include_in_pytest=False,
        verilator_extra_args=(
            *PLATFORM_EXTERNAL_DDR_ARGS,
            "-GASYNC_CPU_CLOCK=0",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
        ),
        extra_env=(("FROST_CPU_PERIOD_PS", "0"),),
    ),
    "rva23_walk_edges": CocotbRunConfig(
        required_cases=("rva23_walk_edges",),
        python_test_module="cocotb_tests.integration.test_rva23_walk_edges",
        hdl_toplevel_module="cpu_top",
        description=(
            "Sv39 table entries at the first and last doubleword of coherent DDR for L2, L1 and "
            "L0: a dirty entry store published to the instruction, scalar and vector clients, and "
            "an old wrong-path instruction walk whose held reply is discarded by a root change "
            "(CLI only)"
        ),
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1I_CACHE_BYTES=65536",
            "-GMISALIGNED_HW=1",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GVECTOR_ADVERTISE=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    **{
        f"coherent_zero_c0{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.integration.test_coherent_zero_c0",
            hdl_toplevel_module="cpu_top",
            verilator_extra_args=("--assert", "-GENABLE_COHERENCE=1", *args),
            description=f"DMA completion stalls GetMZero C0 on the four-way hart{link}",
            required_cases=("dma_completion_stalls_getmzero",),
            unit_shard="f",
        )
        for suffix, args, link in (
            ("", (), " with direct links"),
            ("_link1", ("-GMEMORY_LINK_STAGES=1",), " with one link stage"),
        )
    },
    "coherent_cpu_local_contention": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_local_atomic_contention",
        hdl_toplevel_module="cpu_top",
        description=(
            "Protected SC completes beside a same-set grant, home probe and control entry; "
            "an invalidating DMA probe held during initial memory-result contention makes "
            "bounded progress with and without an interrupt drain. Check LR/SC "
            "width, replacement, branch and trap outcomes and DMA interference."
        ),
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1D_WAYS=1",
            "-GL1I_WAYS=1",
            "-GL2_WAYS=1",
            "-GL1_CACHE_BYTES=256",
            "-GL1I_CACHE_BYTES=256",
            "-GL2_CACHE_BYTES=1024",
        ),
    ),
    "coherent_cpu_faults": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_coherent_cpu_faults",
        hdl_toplevel_module="cpu_top",
        description="Coherent atomic faults, RVY tags on L1D way reuse, exactly-once IO loads and replayable NC memory "
        "loads across interrupts and debug entry, parked-hart DMA service and reset, and the "
        "access fault of a store through an NC leaf that names the DDR alias window.",
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1D_WAYS=1",
            "-GL1I_WAYS=1",
            "-GL2_WAYS=1",
            "-GL1_CACHE_BYTES=256",
            "-GL1I_CACHE_BYTES=256",
            "-GL2_CACHE_BYTES=128",
        ),
    ),
    "l1d_lookup_cpu": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.integration.test_l1d_lookup_cpu,"
            "cocotb_tests.integration.test_l0_cached_store_race,"
            "cocotb_tests.integration.test_speculative_dma"
        ),
        hdl_toplevel_module="cpu_top",
        description=(
            "Flushed speculative L1D read slot drains under continuous L0-conflicting "
            "L1D hit/store traffic; plain cached stores that update or allocate L0 "
            "dwords race same-sector DMA writes and meet CMOs, an AMO and an SC. "
            "Check speculative loads, destructive device reads, capability tags "
            "and post-fence DMA reads in a generated program"
        ),
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_mov_load_steer": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_mov_load_steer",
        hdl_toplevel_module="cpu_top",
        description=(
            "With MOV_LOAD_STEER, an LD paired behind ADD rd,x0,rs on its base rd "
            "reads rs, native and compressed, and other pairs do not; the steered LD "
            "takes a buffered or queued store's bytes, waits on a younger partial "
            "store and restarts after a DMA write, and its read index clears in reset. "
            "Hybrid builds also check that steering stops in capability pointer mode"
        ),
        required_cases=(
            "steered_base_and_refusals",
            "pair_after_flush",
            "write_buffer_forwards_to_steered_load",
            "partial_store_blocks_steered_load",
            "low_store_forwards_to_steered_load",
            "dma_write_replays_steered_load",
            "reset_stalled_steered_pair",
        ),
        verilator_extra_args=(
            "--assert",
            "-DFROST_MOV_LOAD_STEER=1",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
        ),
        unit_shard="i",
    ),
    "l0_cached_store_race": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_l0_cached_store_race",
        hdl_toplevel_module="cpu_top",
        description=(
            "l1d_lookup_cpu's plain cached store and DMA race at every DMA delay, "
            "with and without the DMA strobe covering the store's bytes (CLI only)"
        ),
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
        ),
        extra_env=(("FROST_L0_STORE_RACE_FULL", "1"),),
    ),
    "l0_cached_store_vector": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_l0_cached_store_vector",
        hdl_toplevel_module="cpu_top",
        description=(
            "Plain cached stores that update or allocate L0 dwords before and after "
            "same-sector vector stores and loads, plus LR/SC, AMOs and DMA with "
            "vector memory at VLEN 256"
        ),
        unit_shard="h",
        required_cases=(
            "cached_store_vector_order",
            "scalar_atomics_under_posted_vector_traffic",
        ),
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
        ),
    ),
    "l0_cached_store_aliases": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_l0_cached_store_aliases",
        hdl_toplevel_module="cpu_top",
        unit_shard="i",
        description=(
            "L0 cached stores against misaligned accesses and Svpbmt NC and IO "
            "aliases, a speculative L0 hit racing a DMA probe and a branch flush, "
            "and a plain store draining during a DMA cut hold, VLEN 256"
        ),
        required_cases=(
            "l0_store_vs_ma_engine_same_sector",
            "l0_store_vs_svpbmt_nc_io_pa_alias",
            "speculative_l0_hit_probe_inval_branch_flush",
            "l0_store_drain_during_cut_hold",
        ),
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GMISALIGNED_HW=1",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
        ),
    ),
    "x3_wave1_combo": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_x3_wave1_combo",
        hdl_toplevel_module="cpu_top",
        unit_shard="i",
        description=(
            "VLEN 256 streams train L2 prefetch across pages and up to the DDR limit, "
            "then race coherent DMA and cache maintenance alongside L0 store updates "
            "and overlapping L1D writes"
        ),
        required_cases=(
            "vector_read_l2_prefetch_training_and_age_rearm",
            "vector_prefetch_ddr_top_aperture_clamp",
            "vector_prefetch_stream_ends_with_cached_memory",
            "combo_prefetch_dma_l0store_write_overlap_race",
        ),
        verilator_extra_args=(
            "--assert",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GL1I_CACHE_BYTES=65536",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GL2_PREFETCH=1",
            "-GL2_LINE_BYTES=64",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GMISALIGNED_HW=1",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    "coherent_stream_order": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_coherent_stream_order",
        hdl_toplevel_module="tomasulo_coherent_cut_test_harness",
        description="Speculative fills, load replay, attached signed and unsigned extraction, vector holds, flush recovery and LR cuts",
        verilator_extra_args=("--assert", "-GDIRECT_CACHE_READS=1", "-GCACHE_MISSES=8"),
    ),
    "coherent_stream_order_probe_launch": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_coherent_stream_order",
        hdl_toplevel_module="tomasulo_coherent_cut_test_harness",
        description="Speculative fills, load replay, vector holds, flush recovery and LR cuts with PROBE_LAUNCH=1",
        verilator_extra_args=(
            "--assert",
            "-GDIRECT_CACHE_READS=1",
            "-GCACHE_MISSES=8",
            "-GLQ_PROBE_LAUNCH=1",
        ),
    ),
    "hitpath_probe_order": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_hitpath_probe_order",
        hdl_toplevel_module="tomasulo_coherent_cut_test_harness",
        description="Same-address load order across an invalidating probe and the L1D hit path",
        verilator_extra_args=("--assert", "-GDIRECT_CACHE_READS=1", "-GCACHE_MISSES=8"),
    ),
    "hitpath_probe_order_probe_launch": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_hitpath_probe_order",
        hdl_toplevel_module="tomasulo_coherent_cut_test_harness",
        description="Same-address load order across an invalidating probe and the L1D hit path with PROBE_LAUNCH=1",
        verilator_extra_args=(
            "--assert",
            "-GDIRECT_CACHE_READS=1",
            "-GCACHE_MISSES=8",
            "-GLQ_PROBE_LAUNCH=1",
        ),
    ),
    "coherent_cut_fabric": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_coherent_cut_fabric",
        hdl_toplevel_module="tomasulo_coherent_cut_test_harness",
        description="Actual probe replies wait for observation replay and reservation cuts.",
        verilator_extra_args=("--assert",),
    ),
    "coherent_cut": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_coherent_cut",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Coherent observations, delayed LR, stale fills and disjoint-word progress.",
        verilator_extra_args=("--assert",),
    ),
    "coherence_store_buffer": CocotbRunConfig(
        verilator_extra_args=("--assert",),
        python_test_module="cocotb_tests.cache.test_coherence_store_buffer",
        hdl_toplevel_module="coherence_store_buffer",
        description=(
            "Ordered combining records, byte and word masks, bounded contributors, "
            "delayed credit for scattered stores after a miss, full-depth streams, "
            "RVY tag changes during promotion and reset"
        ),
    ),
    "coherence_read_stream": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GADDR_WIDTH=56"),
        python_test_module="cocotb_tests.cache.test_coherence_read_stream",
        hdl_toplevel_module="coherence_read_stream",
        description="Three-miss stream confirmation, isolated record pairs, bounded look-ahead and cancellation at page replacement",
    ),
    "coherence_l1d_overlap_races": CocotbRunConfig(
        # Also checks four-cycle miss admission, late probes and same-sector exclusion.
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=4",
            "-GSTREAM_PREFETCH=1",
            "-GWRITE_OVERLAP=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_overlap_races",
        hdl_toplevel_module="coherence_l1d",
        include_in_pytest=False,
        description="Early load miss admission, L1D store hit continuations and write retirement "
        "races with reads, probes, grants, cbo.zero, backpressure and reset",
    ),
    "coherence_l1d_grant_pressure": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GCACHE_BYTES=4096", "-GMISSES=4"),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        extra_env=(("COCOTB_TEST_FILTER", "borrowed_head_recurrent_wb_gaps$"),),
        description="A borrowed head store competes with dirty load victims across 32 sets",
    ),
    "coherence_l1d_stream_1": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=1",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        description="Look-ahead stays disabled with one request endpoint",
    ),
    "coherence_l1d_stream_2": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=2",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        description="Look-ahead stays disabled with two request endpoints",
    ),
    "coherence_l1d_stream_3": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=3",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        description=(
            "Write overlap and same-set exclusion, speculative ownership, SC retry, "
            "grant order after read errors and merged-load counts with three "
            "request endpoints"
        ),
    ),
    "coherence_l1d_stream_4": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=4",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        description=(
            "Write overlap and same-set exclusion, speculative GetS ownership, read "
            "data isolation, demand attachment, SC retry, grant order after read "
            "errors and merged-load counts with 4 endpoints"
        ),
    ),
    "coherence_l1d_stream_8": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=8",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        description=(
            "Speculative ownership, attached data, merged-load counts, grant acceptance "
            "beside owned reads, SC retry and grant order after read errors, response fairness, "
            "store/probe races and four independent "
            "read misses beside eight store records, overlapping fills, set locks and reset with 8 endpoints"
        ),
    ),
    "coherence_l1d_zero_two_set": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=64",
            "-GWAYS=1",
            "-GMISSES=8",
            "-GHOME_LINE_BYTES=64",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        extra_env=(
            (
                "COCOTB_TEST_FILTER",
                "upper_sector_load_before_zero_done$",
            ),
        ),
        description="Upper-sector cbo.zero load exclusion check in a two-set direct-mapped L1D with eight endpoints",
    ),
    "coherence_l1d_zero_two_set_store": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=64",
            "-GWAYS=1",
            "-GMISSES=8",
            "-GHOME_LINE_BYTES=64",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_stream",
        hdl_toplevel_module="coherence_l1d",
        extra_env=(
            (
                "COCOTB_TEST_FILTER",
                "upper_sector_store_before_zero_done$",
            ),
        ),
        description="Upper-sector cbo.zero borrowed-store exclusion check in a two-set direct-mapped L1D with eight endpoints",
    ),
    "coherence_stream_dirty": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "../verif/cocotb_tests/cache/coherence_l1d_eviction_stall.sv",
            "-GCACHE_BYTES=512",
            "-GWAYS=1",
            "-GMISSES=8",
            "-GSTREAM_PREFETCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_stream_dirty",
        hdl_toplevel_module="coherence_l1d",
        description="Dirty ownership, full-store victim overlap, snapshot refresh, array backpressure and speculative grant errors",
    ),
    "coherence_cluster_stream": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=8", "-GL1D_STREAM_PREFETCH=1"),
        python_test_module="cocotb_tests.cache.test_coherence_cluster",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Coherent streaming fills with stores, probes, DMA and atomic ownership",
    ),
    "coherence_l1d_store_stream": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=3",
            "-GHOME_CACHE_BYTES=512",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_store_stream",
        hdl_toplevel_module="coherence_l1d",
        description="Store dispatch on fill completion, concurrent ordered store acquisitions, combining, word interlocks, probes, endpoint release, load grants, LR errors held by cbo.zero twins, a head store's write-back credit wait, the probes, loads and grants that end it, and the waiting load grant that keeps a head store out of it",
    ),
    "coherence_l1d": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GCACHE_BYTES=512"),
        python_test_module="cocotb_tests.cache.test_coherence_l1d",
        hdl_toplevel_module="coherence_l1d",
        description=(
            "Buffered stores, RVY tag changes on way reuse, masked hits, merged-hit counts across read ID reuse, "
            "fast load bursts beside confidence-gated store-miss deferral and full "
            "resident store buffers, lookup under store pressure, read turns, "
            "grants, probe invalidation during maintenance, queued AMO replies, "
            "snapshot versions, credited eviction, frozen writebacks and W "
            "selection after absorption"
        ),
    ),
    "coherence_l1d_probe_filter": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GCACHE_BYTES=512", "-GPROBE_FILTER=2"),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_probe_filter",
        hdl_toplevel_module="coherence_l1d",
        unit_shard="i",
        extra_env=(("PROBE_FILTER_MODE", "2"),),
        description=(
            "Probe page filter: next-cycle answers to snapshots and victim recalls of absent pages, "
            "scalar hits beside them, and the full path for dirty sectors, live fills, waiting store "
            "records, bucket collisions, reservations, maintenance, atomics and invalidation cuts"
        ),
    ),
    "coherence_l1d_probe_filter_observe": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GCACHE_BYTES=512", "-GPROBE_FILTER=1"),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_probe_filter",
        hdl_toplevel_module="coherence_l1d",
        unit_shard="i",
        extra_env=(("PROBE_FILTER_MODE", "1"),),
        description="Probe page filter observation mode: the same probes count would-skip and forced events with full-path replies and timing",
    ),
    "coherence_l1d_probe_filter_off": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GCACHE_BYTES=512", "-GPROBE_FILTER=0"),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_probe_filter",
        hdl_toplevel_module="coherence_l1d",
        unit_shard="i",
        extra_env=(("PROBE_FILTER_MODE", "0"),),
        description="Probe page filter removed: the same probes, hits and cuts with no filter events, as the latency reference",
    ),
    "coherence_l1d_probe_filter_endpoints": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GMISSES=4",
            "-GPROBE_FILTER=2",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_probe_filter",
        hdl_toplevel_module="coherence_l1d",
        unit_shard="i",
        extra_env=(("PROBE_FILTER_MODE", "2"),),
        description="Probe page filter with four request endpoints: load misses and borrowed store acquisitions on nonzero endpoints keep their pages on the full path",
    ),
    "coherence_l1d_probe_filter_saturation": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GPROBE_FILTER=2",
            "-GPROBE_FILTER_COUNT_BITS=2",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_l1d_probe_filter",
        hdl_toplevel_module="coherence_l1d",
        unit_shard="i",
        extra_env=(
            ("PROBE_FILTER_MODE", "2"),
            ("PROBE_FILTER_COUNT_BITS", "2"),
            ("COCOTB_TEST_FILTER", "saturated_bucket_waits_for_an_empty_cache$"),
        ),
        description="Probe page filter with 2-bit bucket counts: a saturated bucket stays forced until every L1D sector is invalid",
    ),
    "coherence_local_atomics": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GWAYS=1",
            "-GMISSES=3",
        ),
        python_test_module="cocotb_tests.cache.test_local_atomics",
        hdl_toplevel_module="coherence_l1d",
        description="Local AMO and SC finish beside an uninstalled same-set load grant and probe",
    ),
    "coherence_local_atomics_8": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GCACHE_BYTES=512", "-GMISSES=8"),
        python_test_module="cocotb_tests.cache.test_local_atomics",
        hdl_toplevel_module="coherence_l1d",
        description="Local atomic ownership with eight request endpoints and four ways",
    ),
    "coherence_cluster": CocotbRunConfig(
        verilator_extra_args=("--assert",),
        python_test_module="cocotb_tests.cache.test_coherence_cluster",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="One hart, DMA snapshots of installed store bytes, recalls, and atomic ownership",
    ),
    "coherence_cluster_fast_tag": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GHOME_FAST_TAG_LAUNCH=1"),
        python_test_module="cocotb_tests.cache.test_coherence_cluster",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="One hart, DMA, pending stores, recalls, and atomic ownership "
        "with direct tag launch in the home",
    ),
    "coherence_line_client": CocotbRunConfig(
        verilator_extra_args=("--assert",),
        python_test_module="cocotb_tests.cache.test_coherence_line_client",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="The hart's line client: sector reads see dirty L1D data, masked "
        "sector writes replace L1D copies, all eight IDs in flight, stalled reuse and DMA overlap",
    ),
    "coherence_cluster_vector_retry": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=8",
            "-GHOME_FILLS=8",
            "-GHOME_CACHE_BYTES=2097152",
            "-GHOME_WAYS=4",
            "-GLINE_BYTES=64",
            "-GHOME_FAST_TAG_LAUNCH=1",
        ),
        python_test_module="cocotb_tests.cache.test_cluster_vector_retry",
        required_cases=("allocating_sector_under_load",),
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Allocating line-client write retries under sustained L1D set contention",
        include_in_pytest=False,
    ),
    "coherence_cluster_lr_credit": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=4",
            "-GL1D_CACHE_BYTES=128",
            "-GL1D_WAYS=1",
            "-GHOME_CACHE_BYTES=2048",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_cluster",
        hdl_toplevel_module="coherence_cluster_test_harness",
        extra_env=(("COCOTB_TEST_FILTER", "lr_last_wb_credit_on_load_arrival$"),),
        description="LR acquisition and a load grant compete for the last L1D write-back slot",
    ),
    "coherence_cluster_misses": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3"),
        python_test_module="cocotb_tests.cache.test_coherence_cluster",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="The cluster with three L1D request endpoints: loads in flight beside "
        "stores, probes and DMA",
    ),
    "coherence_cluster_stress": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3", "-GHOME_FILLS=4"),
        python_test_module="cocotb_tests.cache.test_coherence_cluster_stress",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Seeded store visibility, read service, and DMA with three L1D endpoints",
        extra_env=(("FROST_CLUSTER_STRESS_PROFILE", "three_endpoints"),),
    ),
    # The four-fill case shares the preceding Verilator build.
    **{
        f"coherence_cluster_fill_cycle_{fills}": CocotbRunConfig(
            verilator_extra_args=(
                "--assert",
                "-GL1D_MISSES=3",
                f"-GHOME_FILLS={fills}",
            ),
            python_test_module="cocotb_tests.cache.test_coherence_cluster_fill_cycle",
            hdl_toplevel_module="coherence_cluster_test_harness",
            description=f"Store and seated DMA reader progress with {fills} home fills",
        )
        for fills in (4, 2)
    },
    "coherence_cluster_fill_cycle_8": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=8",
            "-GHOME_FILLS=4",
            "-GHOME_CACHE_BYTES=2048",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_cluster_fill_cycle",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Store and three seated DMA readers with eight L1D endpoints and four home fills",
    ),
    "coherence_cluster_completion_reserve": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=8",
            "-GHOME_FILLS=4",
            "-GHOME_CACHE_BYTES=2048",
            "-GHOME_COMPLETIONS=10",
            "-GHOME_PREFETCH_SLOTS=0",
            "-GHOME_RESULTS=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_cluster_completion_reserve",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Head store admission past seven DMA readers of three borrowed stores, "
        "with the fewest home completions the hart's completion reserve allows",
    ),
    "coherence_home_store_progress": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home_store_progress",
        hdl_toplevel_module="coherence_cluster_test_harness",
        unit_shard="h",
        required_cases=("stores_and_disjoint_word_rmw_under_home_pressure",),
        verilator_extra_args=(
            "--assert",
            "-GADDR_WIDTH=56",
            "-GL1D_CACHE_BYTES=131072",
            "-GL1D_WAYS=4",
            "-GL1D_MISSES=8",
            "-GL1D_STREAM_PREFETCH=1",
            "-GHOME_CACHE_BYTES=2097152",
            "-GHOME_WAYS=4",
            "-GHOME_FILLS=8",
            "-GHOME_FAST_TAG_LAUNCH=1",
            "-GLINE_BYTES=64",
        ),
        description="Borrowed stores, four dirty evictions and disjoint-word read-modify-write at full home occupancy",
    ),
    **{
        f"coherence_home_progress{suffix}": CocotbRunConfig(
            verilator_extra_args=(
                "--assert",
                "-GL1D_MISSES=8",
                "-GL1D_WAYS=1",
                "-GHOME_CACHE_BYTES=8192",
                "-GHOME_FILLS=2",
                f"-GHOME_COMPLETIONS={slots}",
                # Exercise a saturated home with no DMA throttling.
                "-GHART_COMPLETION_RESERVE=0",
            ),
            python_test_module="cocotb_tests.cache.test_coherence_home_progress",
            hdl_toplevel_module="coherence_cluster_test_harness",
            description=(
                f"CleanBlock behind two fills with DMA waiters and {slots - 4} "
                "main slots, and streaming misses under rotating way-zero hits"
            ),
        )
        for suffix, slots in (("", 24), ("_full", 10))
    },
    "coherence_cluster_stress_direct_mapped": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=3",
            "-GHOME_FILLS=4",
            "-GL1D_CACHE_BYTES=256",
            "-GL1D_WAYS=1",
            "-GHOME_CACHE_BYTES=1024",
            "-GHOME_WAYS=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_cluster_stress",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Seeded store visibility and replacement in direct-mapped caches",
        extra_env=(("FROST_CLUSTER_STRESS_PROFILE", "direct_mapped"),),
    ),
    "coherence_cluster_stress_wide": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=8",
            "-GHOME_FILLS=4",
            "-GL1D_CACHE_BYTES=2048",
            "-GHOME_CACHE_BYTES=4096",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_cluster_stress",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Seeded store visibility, AMOs and non-allocating DMA with eight L1D endpoints",
        extra_env=(("FROST_CLUSTER_STRESS_PROFILE", "wide"),),
    ),
    "coherence_stale_line_prefetch_l2": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=8",
            "-GL1D_STREAM_PREFETCH=1",
            "-GHOME_CACHE_BYTES=65536",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_stale_line",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="cbo.zero twin beside an L1D stream, with a 64 KiB home",
    ),
    "coherence_cbo_zero": CocotbRunConfig(
        verilator_extra_args=("--assert",),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_zero",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Line-scope cbo.zero: zero fills without memory reads, a DMA write "
        "between the zero fill and the L1D's install, a stale copy upgraded to Modified zeros, dirty blocks",
    ),
    "coherence_cbo_zero_misses": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_zero",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Line-scope cbo.zero with three L1D endpoints and look-ahead, "
        "including upper-sector DMA progress before and after a dirty eviction",
    ),
    "coherence_cbo_zero_links": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3", "-GLINK_STAGES=2"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_zero",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Line-scope cbo.zero and upper-sector DMA progress across two link stages",
    ),
    "coherence_cbo_zero_equal_lines": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3", "-GLINE_BYTES=32"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_zero",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Line-scope cbo.zero with 32-byte home lines: two zero-filled lines "
        "per block and a DMA read queued behind the separate upper acquisition",
    ),
    "coherence_cbo_mgmt": CocotbRunConfig(
        verilator_extra_args=("--assert",),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_mgmt",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Zicbom write-back: clean and flush write dirty L1D or L2 blocks to "
        "memory before done, inval discards them, absent and clean blocks write nothing, "
        "no eviction rewrites a cleaned block, DMA read and write races and program order",
    ),
    "coherence_cbo_mgmt_fast_tag": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GHOME_FAST_TAG_LAUNCH=1"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_mgmt",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Zicbom write-back with direct tag launch in the home",
    ),
    "coherence_cbo_mgmt_misses": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_mgmt",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Zicbom write-back with three L1D request endpoints and look-ahead",
    ),
    "coherence_cbo_mgmt_equal_lines": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3", "-GLINE_BYTES=32"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_mgmt",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Zicbom write-back with 32-byte home lines: two home requests per block",
    ),
    "coherence_cbo_mgmt_links": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3", "-GLINK_STAGES=2"),
        python_test_module="cocotb_tests.cache.test_coherence_cbo_mgmt",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Zicbom write-back with link stages between the L1D and the home",
    ),
    "coherence_full_line": CocotbRunConfig(
        verilator_extra_args=("--assert",),
        python_test_module="cocotb_tests.cache.test_coherence_full_line",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Full-line stores: blocks that stores cover install without memory "
        "reads; partial, reversed and byte-written blocks fill; loads and DMA between stores",
    ),
    "coherence_full_line_misses": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3"),
        python_test_module="cocotb_tests.cache.test_coherence_full_line",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Full-line stores with three L1D request endpoints, look-ahead pairs "
        "and overlapping independent partial blocks",
    ),
    "coherence_full_line_equal_lines": CocotbRunConfig(
        verilator_extra_args=("--assert", "-GL1D_MISSES=3", "-GLINE_BYTES=32"),
        python_test_module="cocotb_tests.cache.test_coherence_full_line",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Full-line stores with 32-byte home lines: each full sector is a line",
    ),
    "coherence_full_line_pressure": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=3",
            "-GL1D_CACHE_BYTES=128",
            "-GL1D_WAYS=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_full_line",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Full-line stores in a direct-mapped L1D with dirty replacements"
        + _FULL_LINE_PRESSURE_DIRECT_LINK_SUFFIX,
    ),
    **{
        f"coherence_stale_line{suffix}": CocotbRunConfig(
            verilator_extra_args=("--assert", *params),
            python_test_module="cocotb_tests.cache.test_coherence_stale_line",
            hdl_toplevel_module="coherence_cluster_test_harness",
            description=f"Node reuse, stream-adjacent copy and cbo.zero twins{text}",
            # Upstream's stream-prefetch timing tests in the same module run in
            # coherence_stale_line_prefetch_l2.
            extra_env=(
                *env,
                (
                    "COCOTB_TEST_FILTER",
                    "(node_reuse_random|node_copy_beside_stream|zero_twin_beside_stream)$",
                ),
            ),
            include_in_pytest=suffix in ("", "_pressure"),
            required_cases=(
                (
                    "node_reuse_random",
                    "node_copy_beside_stream",
                    "zero_twin_beside_stream",
                )
                if suffix in ("_misses8", "_stages", "_prefetch")
                else ()
            ),
        )
        for suffix, params, env, text in (
            ("", ("-GL1D_MISSES=3",), (), ""),
            (
                "_pressure",
                ("-GL1D_MISSES=3", "-GL1D_CACHE_BYTES=128", "-GL1D_WAYS=1"),
                (("STALE_L1D", "128"),),
                " in a four-set L1D",
            ),
            ("_misses8", ("-GL1D_MISSES=8",), (), " and eight L1D endpoints"),
            ("_stages", ("-GL1D_MISSES=3", "-GLINK_STAGES=1"), (), " and link stages"),
            (
                "_prefetch",
                ("-GL1D_MISSES=8", "-GL1D_STREAM_PREFETCH=1"),
                (),
                " and the L1D stream prefetcher",
            ),
        )
    },
    **{
        f"coherence_full_line_perf_{flag}": CocotbRunConfig(
            verilator_extra_args=(
                "--assert",
                "-GL1D_MISSES=8",
                "-GL1D_CACHE_BYTES=16384",
                "-GHOME_CACHE_BYTES=262144",
                f"-GL1D_FULL_LINE={1 if flag == 'on' else 0}",
                *(
                    ("../verif/cocotb_tests/cache/coherence_service_counters.sv",)
                    if flag == "on"
                    else ()
                ),
            ),
            python_test_module="cocotb_tests.cache.test_coherence_full_line",
            hdl_toplevel_module="coherence_cluster_test_harness",
            description=(
                f"Store hints with full-line stores and home service counters {flag}, "
                "eight L1D endpoints and a 256 KiB home"
            ),
            include_in_pytest=False,
            # Both builds run the stream comparison. The enabled build also
            # runs the functional tests that require full-line stores.
            extra_env=(
                ("FROST_FULL_LINE_SERVICE_COUNTERS", "1" if flag == "on" else "0"),
                *(
                    (("COCOTB_TEST_FILTER", "stream_cycles_with_and_without_hint$"),)
                    if flag == "off"
                    else ()
                ),
            ),
            required_cases=(
                "stream_cycles_with_and_without_hint",
                *(
                    (
                        "partial_stream_preserves_independent_lookahead",
                        "full_blocks_read_no_memory",
                        "without_hint_blocks_fill",
                        "partial_and_reversed_blocks_fill",
                        "loads_between_stores",
                        "dma_meets_the_block",
                        "stale_and_dirty_copies",
                        "streams_through_evictions",
                        "upper_burst_starts_lower_lookup",
                        "irregular_streams_and_claims",
                        "flushed_hint_closes_the_window",
                        "reset_during_holds",
                    )
                    if flag == "on"
                    else ()
                ),
            ),
        )
        for flag in ("on", "off")
    },
    "coherence_store_pressure": CocotbRunConfig(
        verilator_extra_args=(
            "--assert",
            "-GL1D_MISSES=3",
            "-GL1D_CACHE_BYTES=128",
            "-GL1D_WAYS=1",
        ),
        python_test_module="cocotb_tests.cache.test_coherence_store_pressure",
        hdl_toplevel_module="coherence_cluster_test_harness",
        description="Store and demand progress with frozen victims, borrowed endpoints, "
        "delayed acknowledgements and competing DMA",
    ),
    "coherence_dma_ingress": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_dma_ingress",
        hdl_toplevel_module="coherence_dma_ingress",
        description="Four DMA credits, opaque identities, completion delay, fatal stop and reset",
        verilator_extra_args=("--assert", "-GADDR_WIDTH=56"),
    ),
    "coherence_dma_ingress_8": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_dma_ingress",
        hdl_toplevel_module="coherence_dma_ingress",
        description="Eight DMA credits with backpressure, fatal stop and reset",
        verilator_extra_args=("--assert", "-GADDR_WIDTH=56", "-GSLOTS=8"),
    ),
    "coherence_home_completions": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home_completions",
        hdl_toplevel_module="coherence_home_completions",
        description="Independent results, hashed-set completion pins, same-sector predecessors, "
        "forwarded results, and prefetch slots",
        verilator_extra_args=("--assert", "-GCACHE_BYTES=1024"),
    ),
    "coherence_home_completions_fast_tag": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home_completions",
        hdl_toplevel_module="coherence_home_completions",
        description="Independent results, hashed-set completion pins, same-sector predecessors, "
        "forwarded results, prefetch slots, and direct D selection",
        verilator_extra_args=("--assert", "-GCACHE_BYTES=1024", "-GFAST_TAG_LAUNCH=1"),
    ),
    "coherence_array_reset_bram_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_array",
        description=(
            "Metadata reset, replacement choices, duplicate tags, held early "
            "replies, way availability and data-service cycles"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GULTRA=0",
            "-GSIM_FAST_MAINT=0",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "0"), ("FROST_TEST_ARRAY_ULTRA", "0")),
    ),
    "coherence_array_reset_bram_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_array",
        description=(
            "Metadata reset, replacement choices, duplicate tags, held early "
            "replies, way availability and data-service cycles"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GULTRA=0",
            "-GSIM_FAST_MAINT=1",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "1"), ("FROST_TEST_ARRAY_ULTRA", "0")),
    ),
    "coherence_array_reset_uram_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_array",
        description=(
            "Metadata reset, replacement choices, duplicate tags, held early "
            "replies, way availability and data-service cycles"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GULTRA=1",
            "-GSIM_FAST_MAINT=0",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "0"), ("FROST_TEST_ARRAY_ULTRA", "1")),
    ),
    "coherence_array_reset_uram_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_array",
        description=(
            "Metadata reset, replacement choices, duplicate tags, held early "
            "replies, way availability and data-service cycles"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GULTRA=1",
            "-GSIM_FAST_MAINT=1",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "1"), ("FROST_TEST_ARRAY_ULTRA", "1")),
    ),
    "coherence_array_nru_hit_port": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_nru_port",
        hdl_toplevel_module="coherence_array",
        description="NRU insertion sampling, last cold way promotion, resident upgrades, the eviction bound, hit-port touches beside no-op writes and touches the controller's copy omits",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GBIMODAL_INSERT=1",
            "-GHIT_PORT=1",
            "-GULTRA=0",
            "-GSIM_FAST_MAINT=1",
        ),
    ),
    "coherence_home_array_reset_bram_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_home_array",
        description="Cold and populated metadata reset preserves data and clears replacement",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GULTRA=0",
            "-GSIM_FAST_MAINT=0",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "0"), ("FROST_TEST_ARRAY_ULTRA", "0")),
    ),
    "coherence_home_array_reset_bram_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_home_array",
        description="Cold and populated metadata reset preserves data and clears replacement",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GULTRA=0",
            "-GSIM_FAST_MAINT=1",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "1"), ("FROST_TEST_ARRAY_ULTRA", "0")),
    ),
    "coherence_home_array_reset_uram_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_home_array",
        description="Cold and populated metadata reset preserves data and clears replacement",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GULTRA=1",
            "-GSIM_FAST_MAINT=0",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "0"), ("FROST_TEST_ARRAY_ULTRA", "1")),
    ),
    "coherence_home_array_reset_uram_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_home_array",
        description="Cold and populated metadata reset preserves data and clears replacement",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GULTRA=1",
            "-GSIM_FAST_MAINT=1",
        ),
        extra_env=(("FROST_TEST_ARRAY_FAST", "1"), ("FROST_TEST_ARRAY_ULTRA", "1")),
    ),
    "coherence_home_array_reset_long_write_sweep": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_home_array",
        description="Metadata reset drains an outstanding five-cycle data write",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GULTRA=0",
            "-GDATA_WRITE_LATENCY=5",
            "-GSIM_FAST_MAINT=0",
        ),
        extra_env=(
            ("FROST_TEST_ARRAY_FAST", "0"),
            ("FROST_TEST_ARRAY_ULTRA", "0"),
            ("FROST_TEST_ARRAY_WRITE_LATENCY", "5"),
        ),
    ),
    "coherence_home_array_reset_long_write_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_reset",
        hdl_toplevel_module="coherence_home_array",
        description="Metadata reset drains an outstanding five-cycle data write",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GULTRA=0",
            "-GDATA_WRITE_LATENCY=5",
            "-GSIM_FAST_MAINT=1",
        ),
        extra_env=(
            ("FROST_TEST_ARRAY_FAST", "1"),
            ("FROST_TEST_ARRAY_ULTRA", "0"),
            ("FROST_TEST_ARRAY_WRITE_LATENCY", "5"),
        ),
    ),
    "frost_tag_controller": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_tag_controller",
        hdl_toplevel_module="frost_tag_controller",
        description=(
            "RVY tag controller against a per-granule tag array: 1 MiB of memory, "
            "four cache sets"
        ),
        unit_shard="f",
        verilator_extra_args=(
            "--assert",
            "-GDDR_LOG2_BYTES=20",
            "-GCACHE_SETS=4",
            "-GROOT_WORD_BITS=8",
        ),
        extra_env=(("FROST_TEST_TAG_DDR_LOG2", "20"), ("FROST_TEST_TAG_SETS", "4")),
    ),
    "frost_tag_controller_reduced": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_tag_controller",
        hdl_toplevel_module="frost_tag_controller",
        description=(
            "RVY tag controller against a per-granule array with four lines per tag line, "
            "as in the tiny proof."
        ),
        unit_shard="f",
        verilator_extra_args=(
            "--assert",
            "-GDDR_LOG2_BYTES=14",
            "-GLINES_PER_TAG_LINE_LOG2=2",
            "-GCACHE_SETS=4",
            "-GROOT_WORD_BITS=8",
        ),
        extra_env=(
            ("FROST_TEST_TAG_DDR_LOG2", "14"),
            ("FROST_TEST_TAG_SETS", "4"),
            ("FROST_TEST_TAG_POS_BITS", "2"),
        ),
    ),
    "frost_tag_controller_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_tag_controller",
        hdl_toplevel_module="frost_tag_controller",
        description="RVY tag controller against a per-granule tag array: 1 GiB of memory",
        unit_shard="f",
        verilator_extra_args=("--assert", "-GDDR_LOG2_BYTES=30"),
        extra_env=(("FROST_TEST_TAG_DDR_LOG2", "30"),),
    ),
    "frost_tag_controller_2g": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_tag_controller",
        hdl_toplevel_module="frost_tag_controller",
        description="RVY tag controller against a per-granule tag array: 2 GiB of memory",
        unit_shard="f",
        verilator_extra_args=("--assert", "-GDDR_LOG2_BYTES=31"),
        extra_env=(("FROST_TEST_TAG_DDR_LOG2", "31"),),
    ),
    "coherence_home_array": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home_array",
        hdl_toplevel_module="coherence_home_array",
        description=(
            "Independent tag and data ports, explicit row reads, per-way banks, "
            "read and update timing, physical-row hazards, hashed sets and victim addresses"
        ),
        verilator_extra_args=("--assert", "-GCACHE_BYTES=1024"),
    ),
    "coherence_home_array_bram": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home_array",
        hdl_toplevel_module="coherence_home_array",
        description="Independent ports, row timing, hashed sets, victim addresses and hazards",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GLINE_BYTES=32",
            "-GULTRA=0",
        ),
    ),
    "coherence_home_array_packed": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home_array",
        hdl_toplevel_module="coherence_home_array",
        description="Independent ports, row timing, hashed sets, victim addresses and hazards",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=256",
            "-GLINE_BYTES=32",
            "-GWAYS=1",
        ),
    ),
    "coherence_prefetch_contention": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_prefetch_contention",
        hdl_toplevel_module="coherence_prefetch_test_harness",
        description="Demand latency and bandwidth with streams, dirty victims and DMA",
        verilator_extra_args=("--assert",),
    ),
    "coherence_prefetch_contention_off": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_prefetch_contention",
        hdl_toplevel_module="coherence_prefetch_test_harness",
        description="Demand latency and bandwidth with prefetch disabled",
        verilator_extra_args=("--assert", "-GPREFETCH=0"),
    ),
    "coherence_prefetch": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_prefetch",
        hdl_toplevel_module="coherence_prefetch_test_harness",
        description=(
            "Prefetch identities held at C and U, errors, demand joins, PutM, "
            "vector fill budgets and DDR bounds, instruction streams, write-back "
            "throttling and DMA responses before C/U"
        ),
        verilator_extra_args=("--assert",),
    ),
    "coherence_prefetch_equal": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_prefetch",
        hdl_toplevel_module="coherence_prefetch_test_harness",
        description="Scalar, vector and instruction prefetch, vector fill budgets and page bounds with 32-byte lines",
        verilator_extra_args=("--assert", "-GLINE_BYTES=32"),
    ),
    "coherence_home_service_counters": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home",
        hdl_toplevel_module="coherence_home",
        description="Check write occupancy, DMA event sources and clean recall counters",
        required_cases=(
            "service_counter_windows",
            "service_counter_dma_sources",
            "service_counter_clean_recall",
        ),
        extra_env=(
            ("FROST_TEST_SERVICE_COUNTERS", "1"),
            ("COCOTB_TEST_FILTER", "service_counter_"),
        ),
        verilator_extra_args=(
            "-GPERF_COUNTERS=1",
            "--assert",
            "-GCACHE_BYTES=1024",
        ),
    ),
    "coherence_home": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home",
        hdl_toplevel_module="coherence_home",
        description=(
            "Independent completions, parallel way reads, dispatch-cycle lookup "
            "offers, dirty recalls across hashed collisions, RVY victim tags, way pins, victim locks, "
            "same-sector PutM retries and data order behind a stalled acknowledgement, "
            "prefetches under four-slot write-back pressure, grants forwarded from "
            "fills, CMO ordering between DMA readers, streaming placement under "
            "overlapping sector pins and mixed-ID byte visibility"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
        ),
    ),
    "coherence_home_fast_tag": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home",
        hdl_toplevel_module="coherence_home",
        description=(
            "Coherent home with direct D selection and direct tag launch into an idle array"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GFAST_TAG_LAUNCH=1",
        ),
    ),
    "coherence_home_rowread": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home",
        hdl_toplevel_module="coherence_home",
        description="The home with UltraRAM and the hit row read after the decision",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=1024",
            "-GPARALLEL_READ=0",
        ),
        extra_env=(("FROST_TEST_HOME_PARALLEL", "0"),),
    ),
    "coherence_home_equal": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_home",
        hdl_toplevel_module="coherence_home",
        description="Coherent home with equal private and shared line sizes",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_BYTES=512",
            "-GLINE_BYTES=32",
            "-GULTRA=0",
        ),
    ),
    "coherence_endpoints": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_endpoints",
        hdl_toplevel_module="coherence_endpoints_test_harness",
        description="Coherent channel widths, ownership and keyed completion",
        verilator_extra_args=("--assert",),
    ),
    "coherence_endpoints_wide": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_endpoints",
        hdl_toplevel_module="coherence_endpoints_test_harness",
        description="Coherent channel widths, ownership and keyed completion",
        verilator_extra_args=("--assert", "-GADDR_WIDTH=56", "-GL2_NUM_MSHR=16"),
    ),
    "coherence_endpoints_local": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_endpoints",
        hdl_toplevel_module="coherence_endpoints_test_harness",
        description="Coherent request endpoints with local phase transitions",
        verilator_extra_args=("--assert", "-GLOCAL_PHASE_UPDATES=1"),
    ),
    "coherence_endpoints_local_wide": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_endpoints",
        hdl_toplevel_module="coherence_endpoints_test_harness",
        description="Wide coherent request endpoints with local phase transitions",
        verilator_extra_args=(
            "--assert",
            "-GLOCAL_PHASE_UPDATES=1",
            "-GADDR_WIDTH=56",
            "-GL2_NUM_MSHR=16",
        ),
    ),
    "coherence_endpoints_single": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_endpoints",
        hdl_toplevel_module="coherence_endpoints_test_harness",
        description="Coherent channel widths, ownership and keyed completion",
        verilator_extra_args=("--assert", "-GNUM_HARTS=1"),
    ),
    "frost_cache": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description=(
            "L1/L2/DDR data integrity, writeback response ownership and held fence "
            "completion"
        ),
    ),
    # Same functional suite with the sim-only fast maintenance path
    # (SIM_FAST_MAINT=1) enabled: checks that invalidate-all and writeback-all
    # behave identically when the fence.i fast path is active.
    "frost_cache_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description="L1/L2/DDR data integrity with fast fence.i maintenance",
        verilator_extra_args=("-GSIM_FAST_MAINT=1",),
    ),
    "frost_cache_l1i32": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description="L1/L2/DDR data integrity and fence during reset sweep with a 32 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=32768",),
    ),
    "frost_cache_l1i64": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description="L1/L2/DDR data integrity and fence during reset sweep with a 64 KiB L1I",
        verilator_extra_args=("-GL1I_CACHE_BYTES=65536",),
    ),
    # Same suites with the memory model completing transactions of different
    # ids out of issue order, which the tagged fabric must tolerate.
    "frost_cache_reorder": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description="L1/L2/DDR data integrity with out-of-order DDR responses",
        verilator_extra_args=("-GMEM_REORDER=1",),
    ),
    # Cache tests with multiple outstanding requests.
    "frost_cache_concurrency": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_concurrency",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Overlapping cache requests through L1/L2/DDR",
    ),
    "frost_cache_concurrency_reorder": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_concurrency",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Overlapping cache requests with out-of-order DDR responses",
        verilator_extra_args=("-GMEM_REORDER=1",),
    ),
    # Both L2 widths share the component fixture. Two prefetch IDs compete
    # with DMA while L1D, L1I and walker requests are outstanding.
    **{
        f"frost_cache_sequences_{width}": CocotbRunConfig(
            python_test_module="cocotb_tests.cache.test_frost_cache_sequences",
            hdl_toplevel_module="frost_cache_test_harness",
            description=(
                f"Probe arbitration, line holds, prefetch and reordered fills with {width}-byte L2 lines"
            ),
            unit_shard="h",
            verilator_extra_args=(
                "--assert",
                f"-GL2_LINE_BYTES={width}",
                "-GL1D_WAYS=1",
                "-GUP_ID_BITS=4",
                "-GL2_NUM_MSHR=8",
                "-GL2_NUM_WAITERS=2",
                "-GL2_PREFETCH=1",
                "-GL2_PREFETCH_DISTANCE=2",
                "-GL2_PREFETCH_INFLIGHT=2",
                "-GMEM_LATENCY=32",
                "-GMEM_LATENCY_JITTER=47",
                "-GMEM_REORDER=1",
            ),
            extra_env=(("FROST_DDR_MODEL_SEED", "3731"),),
            required_cases=(
                "test_cluster_prefetch_reorder",
                "test_maintenance_last_fill",
                "test_hart_dirty_eviction",
                "test_dma_line_hold",
            ),
        )
        for width in (32, 64)
    },
    "cache_dma_peer": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cache_dma_peer",
        hdl_toplevel_module="cache_dma_peer",
        description=(
            "DMA admission, replay, reservation cancellation and delayed SC commit "
            "with the LQ and SC unit"
        ),
        unit_shard="h",
        verilator_extra_args=("--assert",),
        required_cases=(
            "test_dma_admit_inval_release_same_line",
            "test_dma_atomic_windows",
            "test_dma_late_reply",
        ),
    ),
    # The component DMA suites model per-line LQ admission, invalidation
    # and release at the boundary of the real cache hierarchy.
    "frost_cache_dma": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_dma",
        hdl_toplevel_module="frost_cache_test_harness",
        description="DMA coherence through L1/L2/DDR",
    ),
    "frost_cache_dma_reorder": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_dma",
        hdl_toplevel_module="frost_cache_test_harness",
        description="DMA coherence with out-of-order DDR responses",
        verilator_extra_args=("-GMEM_REORDER=1",),
    ),
    # The control configuration: the same suites with 32-byte L2 lines, equal
    # to the L1s', so the line-size adapter is absent.
    "frost_cache_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description="L1/L2/DDR data integrity with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
    ),
    "frost_cache_concurrency_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_concurrency",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Overlapping cache requests with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
    ),
    "frost_cache_dma_equal_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_dma",
        hdl_toplevel_module="frost_cache_test_harness",
        description="DMA coherence with 32-byte L2 lines",
        verilator_extra_args=("-GL2_LINE_BYTES=32",),
    ),
    # 64-byte L2 lines under 32-byte L1 lines: shared fills, write-miss fills
    # and merges, whole-line writebacks, DMA writes within their half,
    # ordering at the L2, read overlap in each controlled miss burst, fence.i,
    # and reset. Also with out-of-order DDR responses and with fast maintenance.
    "frost_cache_l2_lines": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_l2_lines",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64-byte L2 lines under 32-byte L1 lines",
        verilator_extra_args=L2_LINE_BENCH_ARGS,
    ),
    "frost_cache_l2_lines_reorder": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_l2_lines",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64-byte L2 lines with out-of-order DDR responses",
        verilator_extra_args=(*L2_LINE_BENCH_ARGS, "-GMEM_REORDER=1"),
    ),
    "frost_cache_l2_lines_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_l2_lines",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64-byte L2 lines with fast fence.i maintenance",
        verilator_extra_args=(*L2_LINE_BENCH_ARGS, "-GSIM_FAST_MAINT=1"),
    ),
    "frost_cache_l2_lines_waiters2": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_l2_lines",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64-byte L2 lines with two waiter seats per L2 miss slot",
        verilator_extra_args=(*L2_LINE_BENCH_ARGS, "-GL2_NUM_WAITERS=2"),
    ),
    # The L2-line, concurrency, and DMA suites with 16 L2 miss slots and 4
    # writeback slots, the largest counts the L2's downstream ids hold.
    "frost_cache_l2_lines_16x4": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_l2_lines",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64-byte L2 lines with 16 L2 miss slots and 4 writeback slots",
        verilator_extra_args=(
            *L2_LINE_BENCH_ARGS,
            "-GL2_NUM_MSHR=16",
            "-GL2_NUM_WB=4",
            "-GMEM_REORDER=1",
        ),
    ),
    "frost_cache_concurrency_16x4": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_concurrency",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Overlapping cache requests with 16 L2 miss and 4 writeback slots",
        verilator_extra_args=("-GL2_NUM_MSHR=16", "-GL2_NUM_WB=4"),
    ),
    "frost_cache_dma_16x4": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_dma",
        hdl_toplevel_module="frost_cache_test_harness",
        description="DMA coherence with 16 L2 miss and 4 writeback slots",
        verilator_extra_args=("-GL2_NUM_MSHR=16", "-GL2_NUM_WB=4"),
    ),
    # The concurrency and DMA suites use eight L1D and L2 miss slots, two
    # L2 waiter seats, and eight stream prefetch requests.
    "frost_cache_concurrency_prefetch": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_concurrency",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Overlapping cache requests with eight miss slots and the L2 prefetcher",
        verilator_extra_args=(
            "-GUP_ID_BITS=4",
            "-GL1D_NUM_MSHR=8",
            "-GL2_NUM_MSHR=8",
            "-GL2_NUM_WAITERS=2",
            "-GL2_PREFETCH=1",
            "-GL2_PREFETCH_INFLIGHT=8",
            "-GMEM_REORDER=1",
        ),
    ),
    "frost_cache_dma_prefetch": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_dma",
        hdl_toplevel_module="frost_cache_test_harness",
        description="DMA coherence with eight miss slots and the L2 prefetcher",
        verilator_extra_args=(
            "-GUP_ID_BITS=4",
            "-GL1D_NUM_MSHR=8",
            "-GL2_NUM_MSHR=8",
            "-GL2_NUM_WAITERS=2",
            "-GL2_PREFETCH=1",
            "-GL2_PREFETCH_INFLIGHT=8",
        ),
    ),
    # The data-integrity, concurrency, DMA, and L2-line suites with
    # direct-mapped caches (one way per set), which the benches derive their
    # evictions from.
    "frost_cache_ways1": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache",
        hdl_toplevel_module="frost_cache_test_harness",
        description="L1/L2/DDR data integrity with direct-mapped caches",
        verilator_extra_args=("-GL1D_WAYS=1", "-GL1I_WAYS=1", "-GL2_WAYS=1"),
    ),
    "frost_cache_concurrency_ways1": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_concurrency",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Overlapping cache requests with direct-mapped caches",
        verilator_extra_args=("-GL1D_WAYS=1", "-GL1I_WAYS=1", "-GL2_WAYS=1"),
    ),
    "frost_cache_dma_ways1": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_frost_cache_dma",
        hdl_toplevel_module="frost_cache_test_harness",
        description="DMA coherence with direct-mapped caches",
        verilator_extra_args=("-GL1D_WAYS=1", "-GL1I_WAYS=1", "-GL2_WAYS=1"),
    ),
    "frost_cache_l2_lines_ways1": CocotbRunConfig(
        unit_shard="d",
        python_test_module="cocotb_tests.cache.test_frost_cache_l2_lines",
        hdl_toplevel_module="frost_cache_test_harness",
        description="64-byte L2 lines with direct-mapped caches",
        verilator_extra_args=(
            *L2_LINE_BENCH_ARGS,
            "-GL1D_WAYS=1",
            "-GL1I_WAYS=1",
            "-GL2_WAYS=1",
        ),
    ),
    # Full-size fence.i maintenance and tagged readback. Extended Cocotb
    # compares the cycle counts of the hardware FSM and fast simulation path.
    "fence_speed_slow": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_fence_speed",
        hdl_toplevel_module="frost_cache_test_harness",
        description=(
            "Full-cache fence.i maintenance and readback with the hardware FSM"
        ),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GL1I_CACHE_BYTES=16384",
            "-GL2_CACHE_BYTES=2097152",
            "-GSIM_FAST_MAINT=0",
        ),
        include_in_pytest=False,
        required_cases=("test_fence_i_maintenance_cycles",),
    ),
    "fence_speed_fast": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_fence_speed",
        hdl_toplevel_module="frost_cache_test_harness",
        description=(
            "Full-cache fence.i maintenance and readback with accelerated simulation"
        ),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GL1I_CACHE_BYTES=16384",
            "-GL2_CACHE_BYTES=2097152",
            "-GSIM_FAST_MAINT=1",
        ),
        include_in_pytest=False,
        required_cases=("test_fence_i_maintenance_cycles",),
    ),
    # DMA-port service envelope measurement: one build per candidate lock
    # count so producer depth can be swept against the sequencer's capacity,
    # plus one at the full-system DDR model latency and one with the
    # 2 MiB L2, which the write_l2_only scenario needs. Measurement
    # only, not part of the pytest sweep.
    "dma_envelope_lock3": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_envelope",
        hdl_toplevel_module="frost_cache_test_harness",
        description=("DMA throughput and latency with three line locks"),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GNUM_DMA_LOCK=3",
        ),
        include_in_pytest=False,
    ),
    "dma_envelope_lock4": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_envelope",
        hdl_toplevel_module="frost_cache_test_harness",
        description=("DMA throughput and latency with four line locks"),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GNUM_DMA_LOCK=4",
        ),
        include_in_pytest=False,
    ),
    "dma_envelope_lock6": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_envelope",
        hdl_toplevel_module="frost_cache_test_harness",
        description=("DMA throughput and latency with six line locks"),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GNUM_DMA_LOCK=6",
        ),
        include_in_pytest=False,
    ),
    "dma_envelope_lock8": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_envelope",
        hdl_toplevel_module="frost_cache_test_harness",
        description=("DMA throughput and latency with eight line locks"),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GNUM_DMA_LOCK=8",
        ),
        include_in_pytest=False,
    ),
    "dma_envelope_lock3_mem30": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_envelope",
        hdl_toplevel_module="frost_cache_test_harness",
        description=(
            "DMA throughput and latency with three line locks and 30-cycle DDR latency"
        ),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GNUM_DMA_LOCK=3",
            "-GMEM_LATENCY=30",
        ),
        include_in_pytest=False,
    ),
    "dma_envelope_lock3_big_l2": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_envelope",
        hdl_toplevel_module="frost_cache_test_harness",
        description=("DMA throughput and latency with three line locks and a 2 MiB L2"),
        verilator_extra_args=(
            "-GL1_CACHE_BYTES=131072",
            "-GL2_CACHE_BYTES=2097152",
            "-GNUM_DMA_LOCK=3",
        ),
        include_in_pytest=False,
    ),
    # L2 miss-slot parallelism with every port missing at once. The larger
    # configurations run under extended Cocotb with downstream backpressure.
    "l2_slots_4x2": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_slots",
        hdl_toplevel_module="frost_cache_test_harness",
        description=(
            "L2 miss-slot use with 4 miss and 2 writeback slots; no read waits "
            "more than 1,000 cycles"
        ),
        verilator_extra_args=("-GMEM_LATENCY=30",),
    ),
    "l2_slots_8x2": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_slots",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Stalled L2 fills and tagged readback with 8 miss and 2 writeback slots",
        verilator_extra_args=("-GMEM_LATENCY=30", "-GL2_NUM_MSHR=8"),
        extra_env=(("FROST_L2_SLOT_GEOMETRY", "8x2"),),
        include_in_pytest=False,
        required_cases=("test_l2_slot_parallelism",),
    ),
    "l2_slots_16x4": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_l2_slots",
        hdl_toplevel_module="frost_cache_test_harness",
        description="Stalled L2 fills and tagged readback with 16 miss and 4 writeback slots",
        verilator_extra_args=("-GMEM_LATENCY=30", "-GL2_NUM_MSHR=16", "-GL2_NUM_WB=4"),
        extra_env=(("FROST_L2_SLOT_GEOMETRY", "16x4"),),
        include_in_pytest=False,
        required_cases=("test_l2_slot_parallelism",),
    ),
    # Debug transport and debug module.
    "jtag_tap": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_jtag_tap",
        hdl_toplevel_module="jtag_tap",
        description=(
            "TAP transitions, five-high reset, TRST during DMI, IR and DR scans, "
            "bypass and TDO in every state"
        ),
        required_cases=("tap_scans",),
        unit_shard="h",
    ),
    "dtm_core": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_dtm_core",
        hdl_toplevel_module="dtm_core",
        description=(
            "Debug transport requests, zero capture after power-on and hard reset, "
            "soft and TAP resets during reads, sticky status across idle edges "
            "and replacement requests"
        ),
    ),
    "debug_fetch_barrier": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_fetch_barrier",
        hdl_toplevel_module="debug_fetch_barrier_tb",
        description="Debug go ordering, cancellation, stale responses and Normal fetch bank replacement",
        verilator_extra_args=("--assert",),
    ),
    "debug_slice_writer": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_slice_writer",
        hdl_toplevel_module="debug_slice_writer",
        description="Mirror capture, loader collisions, FIFO wrap, completion crossing and one-clock and long resets during drain",
        verilator_extra_args=("--assert",),
    ),
    "debug_module": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_module",
        hdl_toplevel_module="debug_module",
        description=(
            "DMI map and hart reset acknowledgement, unsupported command types, partial error clears, "
            "activation, running-hart resume requests, new requests "
            "at resume completion, GO cancellation on reset and "
            "deactivation, reset release during first halt publication, dirty-word priority, "
            "busy error priority, Access Register bit 23, GPR command encodings, "
            "slice stalls and program-buffer autoexec and store lanes"
        ),
        verilator_extra_args=("--assert",),
    ),
    "debug_conformance": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_conformance",
        hdl_toplevel_module="platform_top",
        description=(
            "RISC-V Debug 0.13.2 JTAG transport, module status, system reset, halting or "
            "running out of ndmreset, first halt across ndmreset, SYSRESET and external "
            "DDR reset with a busy programming port, abstract command and program buffer checks"
        ),
        verilator_extra_args=(
            "--assert",
            "+define+FROST_SIM_ASSERTIONS",
            '"-GBOOT_ADDR=64\'h1000"',
            "-GENABLE_CACHED_TIER=0",
            "-GUSE_BEHAVIORAL_DDR=0",
        ),
    ),
    "hang_triage": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_hang_triage",
        hdl_toplevel_module="hang_triage",
        description=(
            "Complete hang reports with second-slot retirement during UART activity, "
            "stalls, repeat timing, CPU output "
            "priority and immediate reset"
        ),
        verilator_extra_args=("-GQUIET_CYCLES=40", "-GREEMIT_CYCLES=100"),
    ),
    # Clock-crossing library and the NIC.
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.axi.test_axi_cdc",
            hdl_toplevel_module="axi_cdc",
            description=f"{width}-bit AXI CDC with full-rate traffic and staggered resets",
            verilator_extra_args=(
                f"-GDATA_WIDTH={width}",
                "-GID_WIDTH=6",
                "-GADDR_WIDTH=32",
            ),
        )
        for name, width in (("axi_cdc", 512), ("axi_cdc_256", 256))
    },
    "axi_cdc_reset_pair": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axi_cdc_reset_pair",
        hdl_toplevel_module="axi_cdc_reset_pair_tb",
        description="Paired reset of queued AXI CDC traffic with either clock stopped",
    ),
    "cdc_synchronizers": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_cdc_synchronizers",
        hdl_toplevel_module="cdc_synchronizers_tb",
        description="Level and reset synchronizers at two through five destination edges",
        required_cases=("sampled_levels", "stopped_clock_release"),
        unit_shard="h",
    ),
    "cdc_mailbox": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_cdc_mailbox",
        hdl_toplevel_module="cdc_mailbox",
        description="Coherent snapshots under backpressure and reset",
    ),
    "cdc_reset_pair": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_cdc_reset_pair",
        hdl_toplevel_module="cdc_reset_pair",
        description="Asynchronous reset, stopped peers and one-edge-early reset taps",
    ),
    "cdc_reset_pair_waves": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_cdc_reset_pair",
        hdl_toplevel_module="cdc_reset_pair",
        description="FST waveform output during reset release",
        extra_env=(("WAVES", "1"),),
    ),
    **{
        f"frost_reset_release{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_frost_reset_release",
            hdl_toplevel_module="frost",
            include_in_pytest=not suffix,
            description=(
                "With RTL assertions armed, check i_rst_n release edges at both "
                "synchronizers and their consumers, "
                "followed by a cached load"
                + (" after the hardware cache initialization walk" if suffix else "")
            ),
            verilator_extra_args=verilator_args,
            extra_env=(("FROST_EXPECT_HW_CACHE_INIT", "1"),) if suffix else (),
        )
        for suffix, verilator_args in (("", ()), ("_hw_init", ("-GSIM_FAST_MAINT=0",)))
    },
    "frost_reset_release_x3": CocotbRunConfig(
        python_test_module="cocotb_tests.test_frost_ddr_reset",
        hdl_toplevel_module="frost",
        description="Live X3 DDR during core reset, first fills and eviction, UART and BRAM restart",
        verilator_extra_args=(
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GL1I_CACHE_BYTES=65536",
        ),
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),),
    ),
    "frost_reset_release_vcu118": CocotbRunConfig(
        python_test_module="cocotb_tests.test_frost_ddr_reset",
        hdl_toplevel_module="frost",
        description="VCU118 DDR reset, handoff, DMA and scrub errors and fatal writeback",
        verilator_extra_args=(
            "../verif/cocotb_tests/frost_ddr_reset.vlt",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GL1I_CACHE_BYTES=32768",
            "-GL2_CACHE_BYTES=4194304",
        ),
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "31"),),
    ),
    "sync_dist_ram_fifo": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_sync_dist_ram_fifo",
        hdl_toplevel_module="sync_dist_ram_fifo",
        description="512-word MMIO FIFO empty reads, full replacement, wrap, drain and reset",
        verilator_extra_args=("-GADDR_WIDTH=9", "-GDATA_WIDTH=32"),
        required_cases=("test_mmio_fifo_boundaries",),
        unit_shard="h",
    ),
    "async_fifo": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_async_fifo",
        hdl_toplevel_module="async_fifo",
        description=(
            "FIFO control and data bits across unrelated clocks, pointer wrap, full drain and reset"
        ),
    ),
    "dc_fifo": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_dc_fifo",
        hdl_toplevel_module="dc_fifo",
        description=(
            "UART transmit FIFO bursts, pointer wrap, full drain, reset, "
            "write-side clear and status across two clocks"
        ),
        verilator_extra_args=(
            "-GDEPTH=128",
            "-GALMOST_FULL_MARGIN=64",
            "-GCLEAR_FROM_WRITE=1",
        ),
    ),
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.test_uart_tx",
            hdl_toplevel_module="uart_tx",
            description=f"UART TX pin timing, adjacent bytes and reset at {hz // 115200} clocks per bit",
            verilator_extra_args=(f"-GCLK_FREQ_HZ={hz}",),
            required_cases=("transmit_frames",),
            unit_shard="h",
        )
        for name, hz in (("uart_tx_min", 115200), ("uart_tx", 322265625 // 4))
    },
    "uart_rx_backpressure": CocotbRunConfig(
        python_test_module="cocotb_tests.test_uart_rx_backpressure",
        hdl_toplevel_module="uart_rx",
        description=(
            "UART RX phase and baud offsets, framing, backpressure, break duration, "
            "clear and ready at frame publication, and reset recovery"
        ),
        unit_shard="g",
        verilator_extra_args=("-GCLK_FREQ_HZ=1843200",),
    ),
    "uart_mmio_repro": CocotbRunConfig(
        python_test_module="cocotb_tests.test_uart_mmio_repro",
        hdl_toplevel_module="frost",
        description=(
            "UART empty reads, 16550 FIFO clears, break interrupt priority and "
            "acknowledgement reset"
        ),
        unit_shard="g",
        extra_env=(("FROST_FULL_VISIBILITY", "1"),),
        verilator_extra_args=(
            "-GENABLE_CACHED_TIER=0",
            "-GMISALIGNED_HW=0",
            "-GCLK_FREQ_HZ=14745600",  # 32 divided-clock cycles per UART bit
        ),
    ),
    "cdc_gray_count": CocotbRunConfig(
        python_test_module="cocotb_tests.lib.test_cdc_gray_count",
        hdl_toplevel_module="cdc_gray_count",
        description=(
            "Event counts survive clock crossings, counter wrap, and reset with rebase"
        ),
    ),
    "eth10g_pcs_rx": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_eth10g_pcs_rx",
        hdl_toplevel_module="eth10g_pcs_rx",
        description="PCS slips, lock and BER thresholds, XGMII errors and recovery",
        required_cases=("lock_and_ber_recovery",),
        unit_shard="h",
    ),
    "eth10g_pcs_tx": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_eth10g_pcs_tx",
        hdl_toplevel_module="eth10g_pcs_tx",
        description="PCS elastic transfers against the Clause 49 table and serial scrambler",
        required_cases=("elastic_blocks",),
        unit_shard="h",
    ),
    "nic_desc_fetch": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_desc_fetch",
        hdl_toplevel_module="nic_desc_fetch",
        description="Descriptor prefetch across wrap, late posting, retry and invalidation in both layouts",
        verilator_extra_args=("-GADDR_WIDTH=36",),
        required_cases=("ring_generations",),
        unit_shard="h",
    ),
    "nic_irq": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_irq",
        hdl_toplevel_module="nic_irq",
        description="NIC interrupt status, masking, moderation and maximum delay rearm",
    ),
    "nic_dma_front": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_dma_front",
        hdl_toplevel_module="nic_dma_front",
        description=(
            "NIC DMA reset history, response steering and service within 57G cycles after "
            "either continuously eligible engine gains priority when the port accepts "
            "whatever is offered at least once every G cycles (1 <= G <= 64). "
            "Identical reads retain distinct tags and response errors."
        ),
    ),
    "nic_byte_pack": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_byte_pack",
        hdl_toplevel_module="nic_byte_pack",
        description=("NIC receive bytes become correctly strobed line writes"),
    ),
    "nic_byte_unpack": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_byte_unpack",
        hdl_toplevel_module="nic_byte_unpack",
        description=("NIC transmit lines become contiguous bytes under stalls"),
    ),
    "nic_rx_engine": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_rx_engine",
        hdl_toplevel_module="nic_rx_engine",
        description=(
            "NIC RX data and status byte masks, short page splits, DONE reuse, ring wrap, "
            "immediate stop during discard, flush cancellation, length saturation "
            "and verified payload rates"
        ),
    ),
    "nic_tx_engine": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_tx_engine",
        hdl_toplevel_module="nic_tx_engine",
        description=(
            "NIC TX frame bytes, short page splits, DONE reuse, completions, verified payload rates and stalled offers across rejection and reset"
        ),
    ),
    "nic_tx_segment": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_tx_segment",
        hdl_toplevel_module="nic_tx_segment",
        description="NIC frame segmentation offload cuts frames at the MSS with exact headers",
    ),
    **{
        f"{board}_nic_gty_supervisor": CocotbRunConfig(
            python_test_module="cocotb_tests.nic.test_gty_supervisor",
            hdl_toplevel_module=f"{board}_nic_gty_supervisor",
            description=(
                f"{board.upper()} block lock on retry, PLL loss during RX resets "
                "and at completion, and PHY reset priority over loopback changes"
            ),
            verilator_extra_args=(
                "-GMS_CYCLES=8",
                "-GLOCK_RETRY_MS=1",
                "-GLOCK_RETRIES_PER_RX_RESET=10",
                "-GRESET_TIMEOUT_MS=4",
                "-GPULSE_CYCLES=2",
                "--assert",
            ),
            unit_shard="f",
        )
        for board in ("x3", "vcu118")
    },
    "vcu118_eth1g": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_vcu118_eth1g",
        hdl_toplevel_module="vcu118_frost",
        description="VCU118 PHY bootstrap, PCS reset, independent locks, GMII enables and link loss",
        verilator_extra_args=(
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
            "-DFROST_BOARD_ETH1G",
            "--assert",
        ),
        required_cases=("bootstrap_and_traffic",),
        unit_shard="h",
    ),
    **{
        f"{board}_nic_gty": CocotbRunConfig(
            python_test_module="cocotb_tests.nic.test_nic_gty",
            hdl_toplevel_module=f"{board}_frost",
            description=f"{board.upper()} GTY raw loopback, bit slip, PMA mode, clock stretch and recovery",
            verilator_extra_args=(
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}",
                f"-DFROST_{board.upper()}_NIC_GTY",
                "--assert",
            ),
            required_cases=("raw_loopback_and_relock",),
            unit_shard="h",
        )
        for board, bits in (("x3", 30), ("vcu118", 31))
    },
    "vcu118_sgmii_link": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_vcu118_sgmii_link",
        hdl_toplevel_module="vcu118_sgmii_link",
        description="SGMII copper link, duplex, loopback and reset qualification",
    ),
    "nic_mac_gmii": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_mac_gmii",
        hdl_toplevel_module="nic_mac_1g",
        description="GMII framing, rate enables, TX and RX signal loss, CRC and backpressure",
    ),
    "nic_rx_fifo_limit": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_rx_fifo_limit",
        hdl_toplevel_module="nic_mac_1g",
        verilator_extra_args=("-GRX_FIFO_DEPTH=8192",),
        description=(
            "NIC RX FIFO overflows at the runtime limit (512, 2048, 8192 words) and "
            "the GMII preamble-discard and rx_er counters"
        ),
    ),
    "nic_rx_preamble_er": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_rx_preamble_er",
        hdl_toplevel_module="nic_mac_1g",
        verilator_extra_args=(
            "-GRX_FIFO_DEPTH=8192",
            "-GRX_PREAMBLE_ER_TOLERANT=1",
        ),
        description="GMII receive tolerates one errored 0x55 preamble byte and rejects errored SFDs",
    ),
    "vcu118_phy_mdio": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_vcu118_phy_mdio",
        hdl_toplevel_module="vcu118_phy_mdio",
        verilator_extra_args=("-GRST_BIT=6", "-GSETTLE_BIT=5", "-GPOLL_BIT=9"),
        description="DP83867 bootstrap, acknowledged RECR read/clear and held diagnostic samples",
    ),
    "nic_top_rx_fifo": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_top",
        hdl_toplevel_module="nic_top",
        verilator_extra_args=(
            "-GRX_FIFO_DEPTH=8192",
            "../verif/cocotb_tests/nic/pause_ready.vlt",
        ),
        description="NIC registers, live MAC_LO and coalesced PAUSE writes with the 8192-word RX FIFO",
    ),
    "nic_top_gmii_diag": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_top_gmii_diag",
        hdl_toplevel_module="nic_top",
        verilator_extra_args=("-GGMII_MODE=1", "-GRX_PREAMBLE_ER_TOLERANT=1"),
        description="NIC GMII diagnostic counters 21-35 read back, PHY poll bus and RESET",
    ),
    "nic_pause_tx": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_pause_tx",
        hdl_toplevel_module="nic_pause_tx",
        description="10G data admission, received PAUSE countdown, stalled requests, refresh and release",
        extra_env=(("FROST_PAUSE_TICKS", "8"),),
        unit_shard="h",
    ),
    "nic_pause_tx_gmii": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_pause_tx",
        hdl_toplevel_module="nic_pause_tx",
        description="GMII data admission, received PAUSE countdown, stalled requests, refresh and release",
        verilator_extra_args=("-GGMII_MODE=1",),
        extra_env=(("FROST_PAUSE_TICKS", "64"),),
        unit_shard="h",
    ),
    "nic_pause_rx": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_pause_rx",
        hdl_toplevel_module="nic_pause_rx",
        description="Committed PAUSE destinations, interval events and FIFO forwarding under backpressure",
        required_cases=("committed_frames",),
        unit_shard="h",
    ),
    "nic_pause_rx_wire": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_pause_rx_wire",
        hdl_toplevel_module="nic_pause_rx_wire",
        verilator_extra_args=("-GMAX_FRAME_BYTES=128",),
        description="PAUSE recognition before buffering: framing, length, CRC and header validation",
    ),
    "nic_pause_gmii": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_pause",
        hdl_toplevel_module="nic_mac_1g",
        verilator_extra_args=(
            "-GRX_FIFO_DEPTH=2048",
            "../verif/cocotb_tests/nic/pause_ready.vlt",
        ),
        description=(
            "GMII link status, 802.3x pause wire timing, TX replay and restart, "
            "station updates, threshold clamping, refresh and release"
        ),
    ),
    "nic_pause_10g": CocotbRunConfig(
        unit_shard="f",
        python_test_module="cocotb_tests.nic.test_nic_pause",
        hdl_toplevel_module="nic_mac_10g",
        verilator_extra_args=(
            "-GRAW_LOOPBACK=0",
            "-GRX_FIFO_DEPTH=2048",
            "../verif/cocotb_tests/nic/pause_ready.vlt",
        ),
        description=(
            "10GBASE-R link status, 802.3x pause wire timing, TX replay and restart, "
            "station updates, threshold clamping, refresh and release"
        ),
    ),
    "nic_engine": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_engine",
        hdl_toplevel_module="nic_engine",
        description=(
            "Standalone NIC engine with core-clock AXI4-Stream and MAC sidebands, "
            "TX segmentation parameters, open-chain TX ring restart, RX and TX readiness loss, "
            "RX limit replay, PAUSE threshold limits, "
            "descriptor error accounting and descriptor and status retries"
        ),
    ),
    "nic_top": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_top",
        hdl_toplevel_module="nic_top",
        description=(
            "10G NIC registers, diagnostic slots, descriptor-starved overflow, "
            "PAUSE across station changes, DMA allocation hints and wire checks "
            "for frames dropped on TX read errors"
        ),
    ),
    "nic_top_64g": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_top",
        hdl_toplevel_module="nic_top",
        description="NIC wide descriptors and high-address alias rejection at 64 GiB",
        verilator_extra_args=(
            "-GADDR_WIDTH=37",
            '"-GAPERTURE_BYTES=64\'h1000000000"',
        ),
    ),
    "dma_test_engine_axi": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_test_engine_axi",
        hdl_toplevel_module="dma_test_engine_axi",
        description="DMA AXI line and burst byte lanes, independent channel stalls and R/B errors",
        required_cases=("dma_axi_transfers",),
        verilator_extra_args=("--assert", "+define+FROST_SIM_ASSERTIONS"),
        unit_shard="h",
    ),
    "dma_test_engine_wide": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_test_engine_wide",
        required_cases=("test_wide_copy_status_and_range",),
        hdl_toplevel_module="dma_test_engine",
        description="64 GiB coherent-DMA address ABI, aborts and range rejection",
        include_in_pytest=False,
        verilator_extra_args=(
            "-GADDR_WIDTH=37",
            '"-GAPERTURE_BYTES=64\'h1000000000"',
        ),
    ),
    **{
        f"dma_test_engine_wide_{prefix}{1 << (bits - 30)}g": CocotbRunConfig(
            python_test_module="cocotb_tests.cache.test_dma_test_engine_wide",
            required_cases=("test_wide_copy_status_and_range",),
            hdl_toplevel_module="dma_test_engine",
            description=(
                f"Wide DMA last-line, abort and range checks at {1 << (bits - 30)} GiB "
                f"with a {width}-bit port"
            ),
            include_in_pytest=False,
            extra_env=(("FROST_DMA_MIN_WIDTH", "1"),) if prefix else (),
            verilator_extra_args=(
                f"-GADDR_WIDTH={width}",
                f'"-GAPERTURE_BYTES=64\'h{1 << bits:x}"',
            ),
        )
        for bits in range(30, 38)
        # Only at 2 GiB does the Svpbmt alias require a wider physical port.
        for prefix, width in (
            (("", 33), ("min_", 32)) if bits == 31 else (("", max(32, bits + 1)),)
        )
    },
    "nic_top_unrelated_clocks": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_top",
        hdl_toplevel_module="nic_top",
        description=(
            "10G NIC wire traffic, descriptor-starved overflow and LINK across "
            "resets and silent loss of independent TX/RX clocks, RX configuration "
            "refusal during transfer and descriptor error accounting"
        ),
        verilator_extra_args=("-GRAW_LOOPBACK=0",),
    ),
    "nic_mac_cdc": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_mac_cdc",
        hdl_toplevel_module="nic_mac_cdc",
        description="Clock progress, stopped RX PAUSE expiry, mailbox cancellation, FIFO recovery "
        "and link fault switches",
    ),
    **{
        f"{board}_nic_gty_mac": CocotbRunConfig(
            python_test_module="cocotb_tests.nic.test_nic_gty_mac",
            hdl_toplevel_module="nic_gty_mac_harness",
            description=(
                f"{board.upper()} transceiver supervisor with the 10G MAC. Receive loss at each "
                "point of a frame, on the first returning edge and with a full FIFO, and TX "
                "handoffs across resets"
            ),
            verilator_extra_args=(
                *(("-DFROST_X3_NIC_GTY",) if board == "x3" else ()),
                f"-DGTY_SUPERVISOR={board}_nic_gty_supervisor",
            ),
            required_cases=(
                *(f"test_loss_during_a_frame/gap={gap}" for gap in (0, 1, 40, 400)),
                *(f"test_loss_with_queued_beats/gap={gap}" for gap in (1, 40, 400)),
                "test_first_edge_write_after_loss",
                "test_tx_handoffs_move_on_tx_edges",
            ),
            unit_shard="i",
        )
        for board in ("x3", "vcu118")
    },
    "bram_ownership": CocotbRunConfig(
        python_test_module="cocotb_tests.test_bram_ownership",
        hdl_toplevel_module="bram_ownership_harness",
        description=(
            "JTAG writes to low BRAM wait for a CPU store held behind a stalled DDR "
            "write address, write data or both, and with RVY for the last write response"
        ),
        required_cases=(
            *(f"test_store_lands_before_loader_writes/stall={n}" for n in range(5)),
            "test_hold_command_waits_for_stores",
            "test_loader_waits_for_ddr",
        ),
        unit_shard="i",
    ),
    "nic_reset": CocotbRunConfig(
        python_test_module="cocotb_tests.nic.test_nic_reset",
        hdl_toplevel_module="nic_reset_test_harness",
        description=(
            "NIC reset drains traffic and clears state across missing or restarted "
            "clocks"
        ),
    ),
    "line_port_arbiter_fixed": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_line_port_arbiter_fixed",
        hdl_toplevel_module="line_port_arbiter_test_harness",
        description="Sparse parent grants to a fixed-priority pair of line clients",
        verilator_extra_args=("-GSTARVATION_LIMIT=0",),
    ),
    "line_port_arbiter": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_line_port_arbiter",
        hdl_toplevel_module="line_port_arbiter_test_harness",
        description=(
            "Tagged line-port arbitration and response routing under concurrent traffic"
        ),
    ),
    "line_port_arbiter_reorder": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_line_port_arbiter",
        hdl_toplevel_module="line_port_arbiter_test_harness",
        description="Tagged line-port arbitration with out-of-order DDR responses",
        verilator_extra_args=("-GMEM_REORDER=1",),
    ),
    **{
        f"cpu_top_pmap_{bits}": CocotbRunConfig(
            python_test_module="cocotb_tests.integration.test_cpu_top_pmap",
            required_cases=_pmap_cases(bits),
            hdl_toplevel_module="cpu_top",
            description=(
                f"Sv39 fetch and data PPN limits on a {bits}-bit generic map"
                + (" and Svpbmt across the DDR boundary" if bits == 32 else "")
            ),
            include_in_pytest=False,
            extra_env=(("FROST_TEST_PA_BITS", str(bits)),),
            verilator_extra_args=(
                "--assert",
                "-GSIM_FAST_MAINT=1",
                "-GL1_CACHE_BYTES=2048",
                "-GL1I_CACHE_BYTES=2048",
                "-GL2_CACHE_BYTES=4096",
                "-GL2_PREFETCH=0",
                "-DFROST_PMA_LEGACY_DEVICE_STORES=0",
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
                f'"-DFROST_PMA_CACHED_BASE=64\'h{base:x}"',
            ),
        )
        for bits, base in ((32, 0x8010_0000), (55, 1 << 54), (56, 1 << 55))
    },
    "cpu_top_custom_map": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_custom_map",
        hdl_toplevel_module="cpu_top",
        description="Relocated physical memory, boot and device PMA above 4 GiB",
        verilator_extra_args=(
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
            '"-DFROST_PMA_UNCACHED_BASE=64\'h1000000000"',
            '"-DFROST_PMA_DEVICE0_BASE=64\'h1400000000"',
            '"-DFROST_PMA_CACHED_BASE=64\'h1800000000"',
            "-DFROST_PMA_DEVICE1_BYTES=0",
            "-DFROST_PMA_DEVICE2_BYTES=0",
        ),
    ),
    "cpu_top_writethrough_custom_map": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_custom_map",
        hdl_toplevel_module="cpu_top",
        description="Read-cache/write-through policy with relocated Normal and Device regions above 4 GiB",
        extra_env=(("FROST_TEST_NORMAL_CACHE", "1"),),
        verilator_extra_args=(
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
            '"-DFROST_PMA_UNCACHED_BASE=64\'h1000000000"',
            '"-DFROST_PMA_DEVICE0_BASE=64\'h1400000000"',
            '"-DFROST_PMA_CACHED_BASE=64\'h1800000000"',
            "-DFROST_PMA_DEVICE1_BYTES=0",
            "-DFROST_PMA_DEVICE2_BYTES=0",
        ),
    ),
    "cpu_top_strict_map": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_strict_map",
        hdl_toplevel_module="cpu_top",
        description=(
            "Generic PMA rejects unmapped device stores before AXI and the "
            "strict Normal port orders loads after acquire LR, SC.aqrl and FENCE R,R"
        ),
        verilator_extra_args=(
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
            "-DFROST_PMA_LEGACY_DEVICE_STORES=0",
        ),
    ),
    "cpu_top_early_jal_ras_flush": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_early_jal_ras_flush",
        hdl_toplevel_module="cpu_top",
        description=(
            "Full-flush return-stack restore with EarlyJalrRecovery cleared "
            "and EarlyJalRecovery set"
        ),
        verilator_extra_args=(
            "--assert",
            "+define+FROST_TEST_EARLY_JALR_OFF",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "load_queue_writethrough": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.tomasulo.load_queue.test_load_queue_axi_errors,"
            "cocotb_tests.tomasulo.load_queue.test_load_queue_writethrough"
        ),
        hdl_toplevel_module="load_queue",
        description="Normal read-cache updates, cached and private exclusion of SQ and "
        "buffered stores, forwarding, rejected SC invalidation, SQ and drain fill filtering "
        "and concurrent hit/read completions",
        verilator_extra_args=(
            "-GENABLE_SQ_FORWARD_FAST_PATH=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GCACHE_UNCACHED_DATA=0",
            "-GMEM_RESPONSE_ERRORS=1",
        ),
    ),
    "control_hazard_storm": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_control_hazard_storm",
        hdl_toplevel_module="cpu_top",
        unit_shard="f",
        description=(
            "Supervisor timer and HPM overflow during store and vector drain, "
            "off-head scalar cancellation and misaligned assists across redirects"
        ),
        required_cases=(
            "stimecmp_refresh_with_wbuf_lcofi_and_vec_fp_drain",
            "partial_branch_flush_every_ov_state_q",
            "ma_engine_s_order_stall_under_irq_and_flush",
        ),
        verilator_extra_args=(
            "--assert",
            str(
                REPOSITORY_ROOT
                / "verif/cocotb_tests/integration/control_hazard_storm.vlt"
            ),
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GMISALIGNED_HW=1",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL2_PREFETCH=0",
            "-GPERF_COUNTERS=1",
        ),
    ),
    "cpu_top_vector_store_routes": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.integration.test_vector_store_routes,"
            "cocotb_tests.integration.test_cpu_top_pma_vector"
        ),
        hdl_toplevel_module="cpu_top",
        unit_shard="h",
        description=(
            "Vector store admission, the older scalar store's drain before it, "
            "scalar readback across direct and buffered cached store drains, vector "
            "faults at the end of low BRAM and vector Svpbmt BRAM bus attributes"
        ),
        verilator_extra_args=(
            "--assert",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GVECTOR=1",
            "-GVLEN=128",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_operand_timing": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_operand_timing",
        required_cases=("operand_timing",),
        hdl_toplevel_module="cpu_top",
        # Share the fault-only-first bench's VLEN 256 model on shard D.
        unit_shard="d",
        description=(
            "Finite VLEN 256 Zkt/Zvkt trace with four inputs under two AXI schedules. "
            "Check each listed form's issue path. Compare all five issue ports, "
            "grants, VRF use, vector performance events, retire and bus cycles."
        ),
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_vec_ff_irq": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.integration.test_cpu_top_vec_ff_irq,"
            "cocotb_tests.integration.test_cpu_top_irq_boundaries"
        ),
        unit_shard="d",
        hdl_toplevel_module="cpu_top",
        description=(
            "VLEN 256 masked fault-only-first trim on a DDR sector error with MTIP "
            "pending, single-step vector store drain before uncached AMO issue, "
            "halt and timer priority, delegated interrupts during fetch stalls, "
            "full L1D store buffer drain and WFI wake before AMO"
        ),
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    **{
        f"cpu_top_debug_zvvm_v{vlen}": CocotbRunConfig(
            python_test_module="cocotb_tests.debug.test_debug_zvvm",
            hdl_toplevel_module="cpu_top",
            description=f"Zvvm interrupts, debug halts, uncached tile restart, vector context restore, scalar/BF16 handoffs and full int4 tiles at VLEN {vlen} with the available datapaths enabled; CLI-only",
            required_cases=(
                "zvvm_redirects",
                "zvvm_scalar_and_bf16_handoffs",
                "zvvm_full_int4_tiles",
            ),
            include_in_pytest=False,
            extra_env=(("ZVVM_DEBUG_VLEN", str(vlen)),),
            verilator_extra_args=(
                "--assert",
                "-GVECTOR=1",
                f"-GVLEN={vlen}",
                "-GENABLE_COHERENCE=1",
                "-GENABLE_CACHED_TIER=1",
                "-GCACHE_NORMAL_MEMORY=1",
                "-GSIM_FAST_MAINT=1",
                "-GL1_CACHE_BYTES=2048",
                "-GL1I_CACHE_BYTES=2048",
                "-GL2_CACHE_BYTES=4096",
                "-GL2_PREFETCH=0",
            ),
        )
        for vlen in (128, 256, 512)
    },
    "cpu_top_vec_capability_traps": CocotbRunConfig(
        python_test_module="cocotb_tests.vector.test_vec_capability_traps",
        hdl_toplevel_module="cpu_top",
        description=(
            "Zyhybrid, VLEN 256: a strided access that runs past ddc's bounds with "
            "a timer interrupt between its elements, and in Debug Mode; tile loads "
            "and stores that run past them, with the memory, registers and "
            "capability tags they leave"
        ),
        required_cases=(
            "interrupt_between_elements_then_capability_fault",
            "capability_fault_in_debug_mode",
            "tile_capability_fault_and_tags",
        ),
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
        include_in_pytest=False,
    ),
    "cpu_top_debug_vector": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_debug_vector",
        hdl_toplevel_module="cpu_top",
        unit_shard="i",
        description=(
            "VLEN 256 Debug Mode with vector state: haltreq and single-step across a "
            "head-shielded two-page vle32.v, vse32.v and vadd.vv, halts at pending "
            "fflags and vxsat drains and in each off-head vmv.x.s and vcpop.m state, "
            "program-buffer vector CSR access and vsetvli, vadd.vv and vmv.x.s, and a "
            "CPU reset with six outstanding vle64.v line misses and late AXI replies"
        ),
        required_cases=(
            "halt_and_step_during_vmem_head_shield",
            "halt_during_fp_and_vxsat_drain",
            "halt_during_active_ov_state_q",
            "progbuf_vector_exec_and_csr_rw",
            "ndmreset_with_live_vmu_line_client_misses",
        ),
        verilator_extra_args=(
            "--assert",
            "-GVECTOR=1",
            "-GVLEN=256",
            "-GENABLE_COHERENCE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_writethrough": CocotbRunConfig(
        unit_shard="d",
        python_test_module=(
            "cocotb_tests.integration.test_cpu_top_irq_arrival,"
            "cocotb_tests.integration.test_cpu_top_interrupts,"
            "cocotb_tests.integration.test_cpu_top,"
            "cocotb_tests.integration.test_cpu_top_store_amo,"
            "cocotb_tests.integration.test_cpu_top_writethrough,"
            "cocotb_tests.integration.test_cpu_top_wbuf,"
            "cocotb_tests.integration.test_cpu_top_pma_boundaries,"
            "cocotb_tests.test_real_program"
        ),
        hdl_toplevel_module="cpu_top",
        description="Normal read caching, narrow write-through stores, device reads behind "
        "buffered stores, fences, reset, registered branch pairing across redirects, "
        "precise atomic and debug-slice errors, "
        "fetch and data faults at the low-BRAM boundaries, Svpbmt BRAM bus attributes, "
        "Sv39 alias forwarding, Svpbmt BRAM reads and late store errors, "
        "deterministic timer arrivals across ROB heads and store "
        "buffer occupancies, interrupt entry around WFI and atomics, split fetch faults, "
        "compressed trap holds, write-buffer ordering, L0 store updates and forwarding",
        verilator_extra_args=(
            "--assert",
            "../verif/cocotb_tests/integration/cpu_top_wbuf.vlt",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
        extra_env=(("FROST_TEST_NORMAL_CACHE", "1"),),
    ),
    "cpu_writethrough_adapter": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_writethrough_adapter",
        hdl_toplevel_module="cpu_uncached_adapter",
        description="Normal read-cache attributes, default debug page, narrow stores, delayed completion and buffered versus precise errors",
        verilator_extra_args=("-GCACHE_NORMAL_MEMORY=1",),
    ),
    "cpu_debug_slice_cross_page": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_debug_slice",
        hdl_toplevel_module="cpu_uncached_adapter",
        description="Debug read widths across a page boundary with Normal caching enabled",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_NORMAL_MEMORY=1",
            '"-DFROST_CPU_DEBUG_BASE=32\'h17fe0"',
        ),
    ),
    "fetch_provider_direct": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.predecode.test_fetch_provider_errors,"
            "cocotb_tests.predecode.test_fetch_provider_direct,"
            "cocotb_tests.predecode.test_fetch_provider_pair"
        ),
        hdl_toplevel_module="fetch_provider",
        description="Direct fetch physical identity, retries, return demand priority, borrowed fault ownership, conflicts and invalidation progress",
        extra_env=(("FROST_FETCH_RESPONSE_ERRORS", "1"),),
        verilator_extra_args=(
            "--assert",
            "-GDIRECT_LOOKUP=1",
            "-GVICTIM_LINES=64",
            "-GENABLE_RESPONSE_ERRORS=1",
        ),
    ),
    "fetch_provider_direct128": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.predecode.test_fetch_provider_errors,"
            "cocotb_tests.predecode.test_fetch_provider_direct,"
            "cocotb_tests.predecode.test_fetch_provider_pair"
        ),
        hdl_toplevel_module="fetch_provider",
        description="128-line direct fetch physical identity, retries, fault ownership, conflicts, invalidation progress and predecode",
        extra_env=(("FROST_FETCH_RESPONSE_ERRORS", "1"),),
        verilator_extra_args=(
            "--assert",
            "-GDIRECT_LOOKUP=1",
            "-GVICTIM_LINES=128",
            "-GENABLE_RESPONSE_ERRORS=1",
        ),
    ),
    **{
        f"cpu_top_vector_store_retry{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.integration.test_vector_store_retry",
            hdl_toplevel_module="cpu_top",
            description=(
                "A 480-byte vector store competing for the last sector's L2 set "
                f"with four scalar misses, VLEN 512, {stages} memory link stages"
            ),
            verilator_extra_args=(
                "--assert",
                "-GVECTOR=1",
                "-GVLEN=512",
                "-GL1D_NUM_MSHR=8",
                "-GL2_NUM_MSHR=8",
                "-GL2_CACHE_BYTES=2097152",
                "-GL2_WAYS=4",
                "-GL2_LINE_BYTES=64",
                "-GL2_PREFETCH=0",
                f"-GMEMORY_LINK_STAGES={stages}",
            ),
            include_in_pytest=False,
        )
        for stages, suffix in enumerate(("", "_link1"))
    },
    "cpu_top_boundary": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.integration.test_cpu_top,"
            "cocotb_tests.integration.test_cpu_top_store_amo,"
            "cocotb_tests.integration.test_cpu_top_retirement,"
            "cocotb_tests.integration.test_cpu_top_strict_map,"
            "cocotb_tests.integration.test_cpu_top_frontend,"
            "cocotb_tests.integration.test_cpu_top_xret"
        ),
        hdl_toplevel_module="cpu_top",
        description=(
            "Standalone CPU boot, cached/narrow traffic, store-to-AMO handoff, "
            "uncached AMO to SQ error handoff, fences, acquire LR and SC.aqrl ordering, cross-page FENCE.I, "
            "RAS state after ITTAGE call and jump overrides, SLVERR/DECERR faults, inactive coherence, "
            "halt and resume at reset or during boot fetch, and MTIP progress past "
            "LR.D, SC.D and AMOADD.D, plus backing-BTB calls during recovery and the "
            "direction-history bit of a jump fetched while the backing BTB clears, "
            "mixed-width and aliasing loops against Spike, branches to fall-through, "
            "instret, predictor updates, retired links and FP flags at recovery and traps"
        ),
        verilator_extra_args=(
            "--assert",
            str(
                REPOSITORY_ROOT / "verif/cocotb_tests/integration/cpu_top_boundary.vlt"
            ),
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_misaligned_no_assist": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_misaligned_causes",
        hdl_toplevel_module="cpu_top",
        description="Bare and Sv39 misaligned exception causes without hardware assist",
        include_in_pytest=True,
        unit_shard="h",
        verilator_extra_args=(
            "--assert",
            "-GMISALIGNED_HW=0",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_misaligned_assist": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_misaligned_causes",
        hdl_toplevel_module="cpu_top",
        description="Bare and Sv39 misaligned exception causes with hardware assist",
        include_in_pytest=True,
        unit_shard="h",
        verilator_extra_args=(
            "--assert",
            "-GMISALIGNED_HW=1",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "cpu_top_fetch_dirty_span": CocotbRunConfig(
        python_test_module="cocotb_tests.integration.test_cpu_top_fetch_dirty_span",
        hdl_toplevel_module="cpu_top",
        description="BRAM-to-DDR straddle fetch after FENCE.I with a dirty DDR line in L1D",
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GENABLE_CACHED_TIER=1",
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "dma_errors": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_dma_errors",
        hdl_toplevel_module="dma_test_engine",
        description="DMA read/write/status error handling, IRQ on restart and copy order",
    ),
    "coherence_readers": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_coherence_readers",
        hdl_toplevel_module="coherence_readers_test_harness",
        description=(
            "Overlapping IF refills, fence drain and reissue, killed fetches, early PTW errors "
            "and L1I eviction with refill errors"
        ),
        verilator_extra_args=("--assert",),
    ),
    "ptw_leaf_change": CocotbRunConfig(
        python_test_module="cocotb_tests.mmu.test_ptw_leaf_change",
        hdl_toplevel_module="cpu_top",
        description=(
            "Sv39 leaf replacement and targeted SFENCE.VMA during wrong-path "
            "data and crossing instruction walks"
        ),
        verilator_extra_args=(
            "--assert",
            str(REPOSITORY_ROOT / "verif/cocotb_tests/mmu/ptw_leaf_change.vlt"),
            "-GSIM_FAST_MAINT=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=4096",
            "-GL2_PREFETCH=0",
        ),
    ),
    "ptw_errors": CocotbRunConfig(
        python_test_module="cocotb_tests.mmu.test_ptw_errors",
        hdl_toplevel_module="ptw",
        description="Page-table bus errors at every level, discard and successful retry",
        verilator_extra_args=("-GENABLE_RESPONSE_ERRORS=1",),
    ),
    **{
        f"{unit}_pa56": CocotbRunConfig(
            python_test_module="cocotb_tests.mmu.test_pa56",
            hdl_toplevel_module=top,
            description=f"Sv39 {unit.upper()} at the last page of a 56-bit physical map",
            unit_shard=shard,
            extra_env=(("COCOTB_TEST_FILTER", f"{unit}_last_page$"),),
            verilator_extra_args=(
                '"-DFROST_PMA_CACHED_BASE=64\'h00ffffffc0000000"',
                "--assert",
            ),
        )
        for unit, top, shard in (
            ("ptw", "ptw", "b"),
            ("dmmu", "dmmu", "e"),
            ("immu", "immu_test_harness", "b"),
        )
    },
    "ptw_relocated_ddr": CocotbRunConfig(
        python_test_module="cocotb_tests.mmu.test_ptw_relocated_ddr",
        hdl_toplevel_module="ptw",
        description="Svpbmt NC and IO walks across the relocated DDR base without an alias",
        unit_shard="b",
        verilator_extra_args=('"-DFROST_PMA_CACHED_BASE=64\'h80001000"',),
    ),
    "ma_engine": CocotbRunConfig(
        python_test_module="cocotb_tests.misaligned.test_ma_engine",
        hdl_toplevel_module="ma_engine",
        description=(
            "Misaligned-access engine against a reference: traps and failing sector addresses, "
            "split sector requests and backpressure, terminal ordering, writebacks, stored bytes "
            "and concurrent hart stop with write failure, plus every sector, line and page split distance"
        ),
        verilator_extra_args=("--assert",),
    ),
    "walk_request_select": CocotbRunConfig(
        python_test_module="cocotb_tests.mmu.test_walk_request_select",
        hdl_toplevel_module="walk_request_select",
        description="Held instruction walk against repeated data walks and an idle selection",
        verilator_extra_args=("--assert",),
    ),
    "ptw_walk_cache": CocotbRunConfig(
        python_test_module="cocotb_tests.mmu.test_ptw_walk_cache",
        hdl_toplevel_module="ptw",
        description=(
            "Walk-cache hits, discards and Svvptc-permitted page-table changes "
            "against a reference Sv39 walk, including endpoint PTEs, Svnapot and Svpbmt "
            "encodings and the access fault of NC and IO leaves that name the DDR alias window"
        ),
    ),
    "l2tlb": CocotbRunConfig(
        python_test_module="cocotb_tests.mmu.test_l2tlb",
        hdl_toplevel_module="l2tlb",
        description=(
            "Second-level TLB: ASID and global entries, superpages, every SFENCE.VMA "
            "form, 512-page and 32-superpage residency, speculative miss backpressure, "
            "a random run against a reference and high-PPN endpoint retries"
        ),
    ),
    "flash_boot_fsbl": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="bootrom",
        include_in_pytest=False,
        rerun_after_reset=False,
        description=(
            "Boot lane, flash stage: from reset the boot ROM "
            "reads the FSBL from a behavioural SPI flash, checks its CRC and "
            "enters it"
        ),
        verilator_extra_args=(
            # The boot controller exists in the VCU118 configuration only.
            "-GENABLE_1G_ETH=1",
            # Match the VCU118 2 GiB DDR aperture that FSBL probes up to 0xC000_0000.
            "-DFROST_WIDE_DDR_TEST",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
            # A short baud divider: both stages wait for the transmitter to
            # drain before they jump.
            "-GCLK_FREQ_HZ=2000000",
        ),
        extra_env=(
            ("FROST_DDR_CAPACITY_LOG2_BYTES", "31"),
            ("FROST_SPI_FLASH_STAGES", "fsbl"),
            (
                "FROST_UART_SUCCESS_MARKER",
                "FSBL CRC-32 verified|FROST 2nd-Stage Bootloader",
            ),
            ("FROST_UART_FAIL_TEXT", "HALT:"),
            # The integer chain passes at 0.86 million cycles. The purecap
            # FSBL is twice the size (9,600 bytes against 4,496), and its
            # load alone ends at 1.23 million cycles; its byte-wise CRC
            # then needs about 0.6 million more. 2.2 million cycles fit a
            # 40-minute lane at 1,000 to 1,250 cycles per second.
            ("COCOTB_MAX_CYCLES", "2200000"),
        ),
    ),
    "soc_vcu118": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_vcu118",
        hdl_toplevel_module="soc_top",
        verilator_extra_args=(
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GENABLE_1G_ETH=1",
        ),
        description=(
            "VCU118 NICs, SPI flash, executable SRAM and all five SoC interrupt "
            "sources in delegated direct and MSI modes"
        ),
    ),
    "soc_bram_tags": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_bram_tags",
        hdl_toplevel_module="soc_top",
        description=(
            "RVY capability tags of the low block RAM, registered writes on both "
            "ports, queued reads after a tag change, reset and refusal elsewhere"
        ),
        # Every case needs RVY; the two RVY jobs run it.
        include_in_pytest=False,
        verilator_extra_args=(
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "--assert",
        ),
    ),
    "soc_bram_tags_split_clock": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_bram_tags",
        hdl_toplevel_module="soc_top",
        description="RVY tag clear across resets with separate CPU and SoC clocks: a second "
        "reset in each phase of the first one's sweep and request",
        include_in_pytest=False,
        extra_env=(
            ("COCOTB_TEST_FILTER", "split_clock_resets_clear_every_tag"),
            ("FROST_SOC_SPLIT_CLOCK", "1"),
        ),
        verilator_extra_args=(
            "-GASYNC_CPU_CLOCK=1",
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "--assert",
        ),
    ),
    "soc_axil": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_axil",
        hdl_toplevel_module="soc_top",
        description=(
            "SoC register mapping, APLIC word access and claim checks, MSIP aliases, "
            "timer alias rollover, empty FIFO reads, CPU backpressure, "
            "debug gap-write BRESP across core reset, alias recovery after an accepted-transfer "
            "reset, narrow MMIO stores, tagged BRAM mirrors across AW stalls and reset, and "
            "UART and FIFO strobes at each core-reset edge"
        ),
        verilator_extra_args=("-GENABLE_CACHED_TIER=1", "-GUSE_BEHAVIORAL_DDR=0"),
    ),
    **{
        f"soc_axil_async_{period}": CocotbRunConfig(
            python_test_module="cocotb_tests.axi.test_soc_axil",
            required_cases=SOC_AXIL_ASYNC_CASES if period != 7000 else (),
            hdl_toplevel_module="soc_top",
            description=(
                "AXI4-Lite registers, APLIC word access and claim checks, MSIP aliases, "
                "debug gap-write BRESP across core reset and "
                "accepted alias-transfer reset recovery across the asynchronous CPU memory boundary, narrow MMIO stores, tagged BRAM mirrors across AW stalls and reset, "
                "and UART and FIFO strobes at each core-reset edge"
            ),
            verilator_extra_args=(
                "-GENABLE_CACHED_TIER=1",
                "-GUSE_BEHAVIORAL_DDR=0",
                "-GASYNC_CPU_CLOCK=1",
            ),
            extra_env=(("FROST_SOC_AXIL_CPU_PERIOD_PS", str(period)),),
            include_in_pytest=period == 7000,
        )
        for period in (1300, 3000, 7000)
    },
    "soc_axil_no_cached_tier": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_axil",
        hdl_toplevel_module="soc_top",
        required_cases=("nic_access_guard", "core_reset_triage_report"),
        description=(
            "NIC-access guard with the cached tier disabled, and a hang report "
            "interrupted by core reset on each edge"
        ),
        verilator_extra_args=(
            "-GENABLE_CACHED_TIER=0",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GENABLE_HANG_TRIAGE=1",
            "-GHANG_TRIAGE_QUIET_CYCLES=200",
        ),
        extra_env=(
            ("COCOTB_TEST_FILTER", "(nic_access_guard|core_reset_triage_report)$"),
            ("FROST_SOC_AXIL_HANG_TRIAGE", "1"),
        ),
    ),
    "soc_ext_plugins": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_ext_plugins",
        hdl_toplevel_module="soc_top",
        description=(
            "Two external AXI4 DMA ports (4-bit IDs) with internal DMA contention and "
            "low BRAM exclusion, DMA and NIC rejection at the DDR data limit, "
            "exported external MAC AXI4-Stream/ready-bit isolation, APLIC source 2 "
            "sharing with 1G NIC, and external 16 KiB AXI4-Lite window on soc_top "
            "including full-width read cancellation after external acceptance"
        ),
        verilator_extra_args=(
            "-GMEM_SIZE_BYTES=262144",
            "-GENABLE_CACHED_TIER=1",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GENABLE_1G_ETH=1",
            "-GEXT_DMA_PORTS=2",
            "-GEXT_DMA_ID_BITS=4",
            "-GEXTERNAL_MAC=1",
            "-GEXT_AXIL_WINDOW=1",
        ),
    ),
    "soc_ext_axil_bram": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_soc_ext_plugins",
        hdl_toplevel_module="soc_top",
        description=(
            "External 16 KiB AXI4-Lite window and full-width read cancellation "
            "after external acceptance with the cached tier disabled"
        ),
        verilator_extra_args=(
            "-GENABLE_CACHED_TIER=0",
            "-GUSE_BEHAVIORAL_DDR=0",
            "-GEXT_AXIL_WINDOW=1",
        ),
        extra_env=(("COCOTB_TEST_FILTER", "ext_axil_window$"),),
    ),
    "soc_axi_slave": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_soc_axi_slave",
        hdl_toplevel_module="soc_axi_slave",
        verilator_extra_args=("-GLOCAL_USER_ENABLE=1",),
        description="FROST AXI decode, READY isolation, W before AW, narrow lanes, "
        "DDR reset cancellation, reordered fill and write-back IDs, fill progress, "
        "local read order, throughput, errors and stalls",
    ),
    "soc_axi_slave_rvy": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_soc_axi_slave",
        hdl_toplevel_module="soc_axi_slave",
        verilator_extra_args=(
            "--assert",
            "-GLOCAL_USER_ENABLE=1",
            "-GRVY=1",
            "-GUSER_BITS=4",
            '"-GLOCAL_CAP_BYTES=64\'h40000"',
        ),
        extra_env=(("FROST_AXI_SLAVE_TAGS", "1"),),
        include_in_pytest=False,
        description="FROST AXI decode with capability tags: a held write beat keeps its "
        "upper dword, strobes and tags while the next beat is offered",
    ),
    "cpu_memory_fabric": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_memory_fabric",
        hdl_toplevel_module="cpu_memory_fabric",
        verilator_extra_args=("--assert",),
        description=(
            "CPU client arbitration, queued payload ownership under AXI backpressure, "
            "response routing, response cancellation during reset, and fills during alias drain"
        ),
    ),
    "cpu_memory_fabric_line": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_memory_fabric",
        hdl_toplevel_module="cpu_memory_fabric",
        verilator_extra_args=("--assert", "-GFETCH_BYTES=32"),
        description=(
            "CPU fabric response ownership, reset cancellation and word-lane selection "
            "for full fetch lines"
        ),
    ),
    "coherence_home_progress_cpu": CocotbRunConfig(
        unit_shard="g",
        python_test_module="cocotb_tests.cache.test_streaming_way_zero",
        hdl_toplevel_module="cpu_top",
        verilator_extra_args=(
            "--assert",
            "-GENABLE_CACHED_TIER=1",
            "-GENABLE_COHERENCE=1",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=8192",
            "-GL2_PREFETCH=0",
            "-GSIM_FAST_MAINT=1",
        ),
        description="Streaming DMA progress under queued sector hits with the hart in WFI",
    ),
    "frost_cluster_memory": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.cache.test_frost_cluster_memory,"
            "cocotb_tests.cache.test_cluster_write_back_error,"
            "cocotb_tests.cache.test_streaming_way_zero"
        ),
        hdl_toplevel_module="frost_cluster_memory",
        verilator_extra_args=(
            "--assert",
            "-GENABLE_CACHED_TIER=1",
            "-GENABLE_COHERENCE=1",
            "-GL2_CACHE_BYTES=2048",
            "-GL2_WAYS=4",
            "-GL2_NUM_MSHR=4",
            "-GL2_NUM_WB=2",
            "-GL2_PREFETCH=1",
            "-GL2_PREFETCH_DISTANCE=2",
            "-GL2_PREFETCH_INFLIGHT=2",
            "-GL2_LINE_BYTES=64",
            "-GHOME_FAST_TAG_LAUNCH=1",
            "-GSIM_FAST_MAINT=1",
        ),
        description=(
            "Production frost_cluster_memory reset alignment, fast D path, late write data across "
            "hart/DMA/line-client transitions, alias drain, DMA at fatal stop, G/U routing, "
            "four-source C arbitration and payloads, "
            "prefetcher training, split Device writes with delayed responses, a refused write-back's fatal stop, and streaming DMA progress under rotating way-zero hits"
        ),
    ),
    "cpu_axi_master": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_axi_master",
        hdl_toplevel_module="cpu_axi_master",
        verilator_extra_args=("--assert",),
        description=(
            "Unified CPU AXI master with per-request packet matching, independent "
            "backpressure, response errors, ID ownership and reset draining"
        ),
    ),
    "cpu_axi_master_tag_clear": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_axi_master",
        hdl_toplevel_module="cpu_axi_master",
        unit_shard="f",
        verilator_extra_args=(
            "--assert",
            "-GTAG_CLEAR=1",
            "-GRVY=1",
            "-GCTAG_IDS=32",
            "-GUSER_BITS=4",
        ),
        extra_env=(
            (
                "COCOTB_TEST_FILTER",
                "(tag_clear_orders_the_reset_epochs|tags_ride_wuser_and_reach_only_an_okay_cache_read"
                "|a_stalled_tagged_read_keeps_its_tags)$",
            ),
            ("FROST_AXI_MASTER_TAG_CLEAR", "1"),
        ),
        description=(
            "CPU AXI master's tag-clear handshake: after a reset the request waits "
            "for the old epoch's responses and only their drain leaves before done; "
            "with RVY also the line tags on the user bits"
        ),
    ),
    "cpu_uncached_adapter": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_cpu_uncached_adapter",
        hdl_toplevel_module="cpu_uncached_adapter",
        description=(
            "Uncached CPU reads and stores, narrow byte lanes, strict debug reads, "
            "full-queue turnover, precise and fatal errors, variable response latency "
            "and side-effect-free backpressure"
        ),
    ),
    "line_port_axi_bridge": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_line_port_axi_bridge",
        hdl_toplevel_module="line_port_axi_bridge",
        description=(
            "Line-to-AXI transfers preserve control and bytes across CPU reset, "
            "drain stale responses before admission, clear on AXI reset and "
            "handle consecutive DDR replies"
        ),
        verilator_extra_args=("-GLINE_BYTES=64",),
    ),
    "line_port_axi_bridge_wide": CocotbRunConfig(
        python_test_module="cocotb_tests.cache.test_line_port_axi_bridge",
        hdl_toplevel_module="line_port_axi_bridge",
        description="37-bit physical lines and 36-bit DDR offsets without 4 GiB aliases",
        verilator_extra_args=(
            "-GLINE_BYTES=64",
            "-GADDR_WIDTH=37",
            "-GAXI_ADDR_WIDTH=36",
        ),
    ),
    **{
        f"axi_behavioral_memory_{mode}": CocotbRunConfig(
            python_test_module="cocotb_tests.cache.test_axi_behavioral_memory",
            hdl_toplevel_module="axi_behavioral_memory",
            description=(
                "DDR image, reset, split writes, BID matching and distinct 12 MiB "
                f"line offsets in {mode} storage"
            ),
            verilator_extra_args=(
                "-GMEM_BYTES=12582912",  # 12 MiB, deliberately not a power of two
                "-GAXI_ADDR_WIDTH=36",
                "-GLATENCY=2",
                "-GUSE_INIT_FILE=1",
                "-GINIT_FILE='\"../verif/cocotb_tests/cache/axi_memory_init.mem\"'",
                *defines,
            ),
            extra_env=(("FROST_AXI_MEMORY_TEST_MODE", mode),),
        )
        for mode, defines in (
            ("dense", ()),
            ("wide", ("-DFROST_WIDE_DDR_TEST",)),
            ("dii", ("-DFROST_WIDE_DDR_TEST", "-DFROST_RVFI_DII")),
        )
    },
    # One compiled endpoint. Exercise the same runtime argument path as frost
    # even for pinned service boundaries and the four-slot wrap regression.
    **{
        f"axi_behavioral_memory_{case}": CocotbRunConfig(
            python_test_module="cocotb_tests.cache.test_axi_ddr_timing",
            unit_shard="a",
            hdl_toplevel_module="axi_behavioral_memory",
            description=f"Check DDR issue, offer and transfer edges ({case})",
            verilator_extra_args=(
                "-GMEM_BYTES=4096",
                "-GNUM_SLOTS=4",
                "-GID_BITS=5",
                "-GUSE_INIT_FILE=1",
                "-GINIT_FILE='\"../verif/cocotb_tests/cache/axi_memory_init.mem\"'",
                *(
                    f"-G{name}={value}"
                    for name, value in zip(ddr_timing.DEFAULTS, pins)
                ),
            ),
            extra_env=(
                ("FROST_DDR_CASE", case),
                ("FROST_DDR_STRESS", "1"),
                ("FROST_DDR_MAX_STALL", "0" if pins else "3"),
                *overrides,
            ),
        )
        for case, pins, overrides in (
            ("zero", (0, 0, 0), ()),
            ("one", (1, 0, 0), ()),
            ("two", (2, 0, 0), ()),
            ("eighty", (80, 0, 0), ()),
            ("ordered", (), (("FROST_DDR_MODEL_SEED", "15"),)),
            ("reorder", (), (("FROST_DDR_MODEL_SEED", "4"),)),
            *(
                (
                    name,
                    values,
                    (("FROST_DDR_RD_SEED", "65535"), ("FROST_DDR_WR_SEED", "65535")),
                )
                for name, values in (("wrap", (1, 1023, 1)), ("maximum", (65521, 7, 1)))
            ),
        )
    },
    # The coherent bridge (hw/rtl/lib/axi) against a model of cpu_top's
    # coherent ingress, at the SoC's 256-bit width and at narrower widths
    # whose beats share lines.
    **{
        f"axi_coherent_bridge{suffix}": CocotbRunConfig(
            python_test_module="cocotb_tests.axi.test_axi_coherent_bridge",
            hdl_toplevel_module="axi_coherent_bridge",
            description=(
                f"AXI4 bursts of every type, size and alignment become coherent line "
                f"requests{note} with exact segment order, active bytes, allocation hints, errors, reset and same-ID page-end recovery"
            ),
            verilator_extra_args=args,
        )
        for suffix, note, args in (
            ("", "", ()),
            ("_64", " on a 64-bit bus", ("-GDATA_WIDTH=64",)),
            ("_32", " on a 32-bit bus", ("-GDATA_WIDTH=32", "-GID_WIDTH=2")),
        )
    },
    **{
        f"coherent_axi_ingress{suffix}": CocotbRunConfig(
            python_test_module=(
                "cocotb_tests.axi.test_axi_coherent_bridge,"
                "cocotb_tests.axi.test_coherent_axi_ingress"
            ),
            hdl_toplevel_module="coherent_axi_test_harness",
            description=f"AXI bursts through {slots} coherent credits, ordered segments, held offers, response deadlines, release before B, reset and same-ID page-end recovery",
            extra_env=(
                ("FROST_INGRESS_SLOTS", str(slots)),
                ("FROST_AXI_LINE_IDS", str(slots)),
            ),
            verilator_extra_args=("--assert", *args),
        )
        for suffix, slots, args in (
            ("", 4, ()),
            ("_64", 4, ("-GDATA_WIDTH=64",)),
            # The SoC's widths: eight line IDs per direction and eight credits.
            (
                "_8",
                8,
                (
                    "-GLINE_ID_BITS=4",
                    "-GWRITE_BURSTS=8",
                    "-GREAD_BURSTS=8",
                    "-GINGRESS_SLOTS=8",
                ),
            ),
        )
    },
    "axil_reg_bridge": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axil_reg_bridge",
        hdl_toplevel_module="axil_reg_bridge",
        description="AXI4-Lite register mapping, channel skew, response continuity through stalls, reset and bounded read service under continuous writes",
    ),
    "axi_register_slice": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axi_register_slice",
        hdl_toplevel_module="axi_register_slice",
        description="AXI4 five-channel register slice: zero feedthrough, full rate, stalls and reset",
    ),
    "axil_register_slice": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axi_register_slice",
        hdl_toplevel_module="axil_register_slice",
        description="AXI4-Lite five-channel register slice: zero feedthrough, full rate, stalls and reset",
    ),
    "axi_checker": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axi_checker",
        hdl_toplevel_module="axi_checker",
        description="AXI checker reset, stalls, early W, lane masks, response IDs and burst order",
    ),
    "axil_checker": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axil_checker",
        hdl_toplevel_module="axil_checker",
        extra_env=(("COCOTB_TEST_FILTER", "test_held_channel"),),
        description="AXI4-Lite checker with legal AW, W, B, AR and R stalls and reset",
        unit_shard="a",
        required_cases=tuple(
            f"test_held_channel/channel={channel}"
            for channel in ("aw", "w", "b", "ar", "r")
        ),
    ),
    # The wrapper in test_frost_signal_visibility.py selects one changed pin
    # per invocation and requires that channel's Verilator assertion diagnostic.
    "axil_checker_violation": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axil_checker",
        hdl_toplevel_module="axil_checker",
        extra_env=(("COCOTB_TEST_FILTER", "test_held_violation$"),),
        description="AXI4-Lite checker probe for the held pin named by FROST_AXIL_CHECKER_VIOLATION",
        include_in_pytest=False,
    ),
    "axi_mux": CocotbRunConfig(
        python_test_module="cocotb_tests.axi.test_axi_mux",
        hdl_toplevel_module="axi_mux_test_harness",
        description=(
            "Three AXI4 masters through the mux with exact AW/AR and W routing, "
            "byte maps, interleaved reads, response prerequisites, reset cancellation, "
            "W before AW, burst ordering, full rate, READY isolation and edge-by-edge service timing"
        ),
    ),
    # All four initializer configurations run the write response checks.
    # Select them alone with --testcase 'test_write_response_.*' after the key.
    # The same filter selects the controls in frost_cache and frost_cluster_memory.
    "x3_ddr_init": CocotbRunConfig(
        python_test_module="cocotb_tests.test_x3_ddr_init",
        hdl_toplevel_module="x3_ddr_init",
        description=(
            "X3 DDR sweep with stalls at eight pending writes, errors, asynchronous "
            "restart, independent AW/WLAST limits, early and unmatched B controls, "
            "and release after the final successful response"
        ),
        verilator_extra_args=("-GREGION_BYTES=4096",),
        extra_env=(
            ("DDR_INIT_REGION_BYTES", "4096"),
            ("DDR_INIT_MAX_OUTSTANDING", "16"),
        ),
    ),
    "vcu118_ddr_init": CocotbRunConfig(
        python_test_module="cocotb_tests.test_x3_ddr_init",
        hdl_toplevel_module="vcu118_ddr_init",
        description=(
            "VCU118 DDR sweep with stalls at eight pending writes, errors, asynchronous "
            "restart and pre-edge AW/WLAST checks including simultaneous first AW, "
            "WLAST and B"
        ),
        verilator_extra_args=("--assert", "-GREGION_BYTES=4096"),
        extra_env=(
            ("DDR_INIT_REGION_BYTES", "4096"),
            ("DDR_INIT_MAX_OUTSTANDING", "16"),
        ),
    ),
    # Keep the DDR benches' direct clock control. These builds move the
    # stimulus back to the board references and the generated wizard.
    **{
        f"vcu118_clock_{hz}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_vcu118_clock",
            hdl_toplevel_module="vcu118_frost",
            description=f"VCU118 {hz} Hz CPU, CPU/4 and free-running clocks, lock loss and restart",
            verilator_extra_args=(
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
                "-DFROST_BOARD_CLOCKS",
                "--assert",
                "--timing",
                f"-GCPU_CLK_HZ={hz}",
            ),
            extra_env=(("VCU118_EXPECTED_HZ", str(hz)),),
            required_cases=("reference_loss_and_reset",),
            unit_shard="h",
        )
        for hz in (
            100_000_000,
            162_500_000,
            200_000_000,
            240_000_000,
            250_000_000,
            280_000_000,
        )
    },
    **{
        f"x3_cpu_clock_gty_div{div}": CocotbRunConfig(
            python_test_module="cocotb_tests.test_x3_cpu_clock_gty",
            hdl_toplevel_module="x3_frost",
            description=f"X3 GTY divider {div} calibration timeout, reset retries and synchronized lock",
            verilator_extra_args=(
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
                "-DFROST_BOARD_CLOCKS",
                "--assert",
                "--timing",
                f"-GCPU_CLK_DIV={div}",
            ),
            extra_env=(("X3_EXPECTED_DIV", str(div)),),
            required_cases=("timeout_and_run_loss",),
            unit_shard="h",
        )
        for div in (1, 2)
    },
    **{
        ("x3_frost_reset" if div == 1 else f"x3_frost_reset_div{div}"): CocotbRunConfig(
            python_test_module="cocotb_tests.test_x3_frost_reset",
            hdl_toplevel_module="x3_frost",
            description=f"X3 divider {div} clock restart, repeated UI reset, stalled AXI, "
            "BRAM loader writes, interrupted fabric release, calibration and ECC polling",
            verilator_extra_args=(
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
                "--assert",
                f"-GCPU_CLK_DIV={div}",
            ),
            extra_env=(("X3_RESET_DIV", str(div)),),
        )
        for div in (1, 2, 3, 4)
    },
    "vcu118_ddr_init_reset": CocotbRunConfig(
        python_test_module="cocotb_tests.test_vcu118_ddr_init_reset",
        hdl_toplevel_module="vcu118_frost",
        description=(
            "VCU118 split writes at reset, RVY UI reset, ECC rescrub, calibration bounce at the release threshold "
            "and DDR JTAG write drain across calibration loss, reset with stopped clocks and all four LEDs"
        ),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=31", "--assert"),
    ),
    "x3_ddr_init_two_beats": CocotbRunConfig(
        python_test_module="cocotb_tests.test_x3_ddr_init",
        hdl_toplevel_module="x3_ddr_init",
        description=(
            "X3 DDR initialization through a 256-bit port, two beats per "
            "controller word and response eligibility only after accepted WLAST"
        ),
        verilator_extra_args=(
            "-GREGION_BYTES=4096",
            "-GMAX_OUTSTANDING=4",
            "-GDATA_BITS=256",
            "-GBEATS_PER_BURST=2",
        ),
        extra_env=(
            ("DDR_INIT_REGION_BYTES", "4096"),
            ("DDR_INIT_MAX_OUTSTANDING", "4"),
            ("DDR_INIT_DATA_BITS", "256"),
            ("DDR_INIT_BEATS_PER_BURST", "2"),
        ),
    ),
    "x3_ddr_init_shallow": CocotbRunConfig(
        python_test_module="cocotb_tests.test_x3_ddr_init",
        hdl_toplevel_module="x3_ddr_init",
        description=(
            "X3 DDR sweep and response checks with a region smaller than the "
            "default outstanding limit"
        ),
        verilator_extra_args=("-GREGION_BYTES=512",),
        extra_env=(
            ("DDR_INIT_REGION_BYTES", "512"),
            ("DDR_INIT_MAX_OUTSTANDING", "16"),
        ),
    ),
    "x3_ecc_consumer": CocotbRunConfig(
        python_test_module="cocotb_tests.test_x3_ecc_consumer",
        hdl_toplevel_module="x3_ecc_consumer",
        unit_shard="f",
        description="ECC evidence across resets, split writes and all nonzero response codes",
    ),
    "x3_ecc_reader": CocotbRunConfig(
        unit_shard="f",
        python_test_module="cocotb_tests.test_x3_ecc_reader",
        hdl_toplevel_module="x3_ecc_reader",
        description=(
            "X3 ECC poller reports the controller's error counts and addresses "
            "and keeps the JTAG check's evidence across split-write reset and read errors"
        ),
        verilator_extra_args=("-GPOLL_CYCLES=64",),
        extra_env=(("ECC_READER_POLL_CYCLES", "64"),),
    ),
    # Joint APLIC/IMSIC delivery, including an unused hart encoding at three harts.
    **{
        f"aplic_imsic_h{harts}": CocotbRunConfig(
            python_test_module="cocotb_tests.aplic_imsic.test_aplic_imsic",
            hdl_toplevel_module="aplic_imsic_test_harness",
            description=f"APLIC to IMSIC delivery at both levels with {harts} harts, locked addresses and CPU arbitration",
            verilator_extra_args=(f"-GNUM_HARTS={harts}",),
            extra_env=(("JOINT_NUM_HARTS", str(harts)),),
        )
        for harts in range(1, 5)
    },
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.imsic.test_decode",
            hdl_toplevel_module="imsic_decode",
            description=f"Registered MSI delivery, byte orders and rejections at {harts} harts and {ids} IDs",
            verilator_extra_args=(f"-GNUM_HARTS={harts}", f"-GNUM_IDS={ids}"),
            required_cases=("registered_stores",),
            unit_shard="h",
        )
        for name, harts, ids in (
            ("imsic_decode", 3, 191),
            ("imsic_decode_limits", 4, 2047),
        )
    },
    "imsic_predecode_alignment": CocotbRunConfig(
        python_test_module="cocotb_tests.imsic.test_predecode",
        hdl_toplevel_module="imsic_predecode_harness",
        description="Registered and binary IMSIC decode, alternating levels, MSI bursts and claims",
    ),
    "interrupt_boundaries": CocotbRunConfig(
        python_test_module="cocotb_tests.test_interrupt_boundaries",
        hdl_toplevel_module="frost",
        description="RV64 IMSIC pages, subword and misaligned stores, claims, indirect selectors, predecode and machine timer edges",
    ),
    "timer_compare_steps_3": CocotbRunConfig(
        python_test_module="cocotb_tests.test_interrupt_boundaries",
        hdl_toplevel_module="frost",
        verilator_extra_args=("-GSIM_TIMER_SPEEDUP=3",),
        extra_env=(("COCOTB_TEST_FILTER", "timer_compare_steps$"), ("TIMER_STEP", "3")),
        description="Registered MTIP and mip.MTIP with three ticks per SoC edge",
    ),
    # The IMSIC in three shapes: two harts with 191 identities, three eip
    # words of which identities 192-255 do not exist; the module defaults;
    # and three harts, a page per region unused, with the spec's 2047
    # identities, no APLIC delivery and other region bases. The bench reads
    # the shape from IMSIC_*.
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.imsic.test_imsic",
            hdl_toplevel_module="imsic",
            description=description,
            verilator_extra_args=tuple(
                f"-G{parameter}={value}" for parameter, value in shape
            ),
            extra_env=tuple(
                (f"IMSIC_{parameter}", str(value)) for parameter, value in shape
            ),
        )
        for name, description, shape in (
            (
                "imsic",
                "IMSIC registers, MSIs in both byte orders, claims under fixed priority, winner contention and "
                "delivery with two harts and 191 identities",
                (("NUM_HARTS", 2), ("NUM_IDS", 191), ("APLIC_DELIVERY", 1)),
            ),
            (
                "imsic_default",
                "IMSIC registers and winner contention with one hart and 63 identities",
                (("NUM_HARTS", 1), ("NUM_IDS", 63), ("APLIC_DELIVERY", 1)),
            ),
            (
                "imsic_limits",
                "IMSIC registers and winner contention with three harts, 2047 identities and no APLIC "
                "delivery",
                (
                    ("NUM_HARTS", 3),
                    ("NUM_IDS", 2047),
                    ("APLIC_DELIVERY", 0),
                    ("M_BASE_ADDR", 0x2400_0000),
                    ("S_BASE_ADDR", 0x2800_0000),
                ),
            ),
        )
    },
    "memory_error_unit": CocotbRunConfig(
        python_test_module="cocotb_tests.test_memory_error_unit",
        hdl_toplevel_module="memory_error_unit",
        description=(
            "Memory error registers, five saturating counters, concurrent status "
            "clears and reports, interrupt and reset"
        ),
        verilator_extra_args=("-GID_BITS=5",),
    ),
    # The APLIC's direct-mode shapes: two harts and two bitmap words; the
    # module defaults; the spec's 1023 sources with three harts and
    # 8-bit priorities; 512 harts; and an MSI-capable build. The bench reads APLIC_*.
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.aplic.test_aplic",
            hdl_toplevel_module="aplic",
            description=description,
            verilator_extra_args=tuple(
                f"-G{parameter}={value}" for parameter, value in shape
            ),
            extra_env=tuple(
                (f"APLIC_{parameter}", str(value)) for parameter, value in shape
            ),
        )
        for name, description, shape in (
            (
                "aplic",
                "APLIC registers, source modes, delegation, claims and delivery "
                "with 40 sources and two harts",
                (("NUM_SOURCES", 40), ("NUM_HARTS", 2), ("IPRIOLEN", 3)),
            ),
            (
                "aplic_direct_msi",
                "APLIC direct delivery with MSI support enabled, 40 sources and two harts",
                (
                    ("NUM_SOURCES", 40),
                    ("NUM_HARTS", 2),
                    ("IPRIOLEN", 3),
                    ("MSI_ENABLE", 1),
                ),
            ),
            (
                "aplic_default",
                "APLIC behavior with the module defaults: five sources, one hart",
                (("NUM_SOURCES", 5), ("NUM_HARTS", 1), ("IPRIOLEN", 3)),
            ),
            (
                "aplic_limits",
                "APLIC behavior with 1023 sources, three harts and 8-bit priorities",
                (("NUM_SOURCES", 1023), ("NUM_HARTS", 3), ("IPRIOLEN", 8)),
            ),
            (
                "aplic_512_harts",
                "APLIC behavior with 512 harts, every IDC a control region holds",
                (("NUM_SOURCES", 5), ("NUM_HARTS", 512), ("IPRIOLEN", 2)),
            ),
        )
    },
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.aplic.test_aplic_msi",
            hdl_toplevel_module="aplic",
            description=description,
            verilator_extra_args=tuple(f"-G{p}={v}" for p, v in shape),
            extra_env=tuple((f"APLIC_{p}", str(v)) for p, v in shape),
        )
        for name, description, shape in (
            (
                "aplic_msi",
                "APLIC MSI registers, pending rules, ordered forwarding and backpressure",
                (
                    ("NUM_SOURCES", 40),
                    ("NUM_HARTS", 2),
                    ("IPRIOLEN", 3),
                    ("MSI_ENABLE", 1),
                    ("MSI_ADDR_WIDTH", 56),
                    ("MMSIADDRCFG_RESET", 0x48000),
                    ("MMSIADDRCFGH_RESET", 0x1000),
                    ("SMSIADDRCFG_RESET", 0x48100),
                    ("SMSIADDRCFGH_RESET", 0),
                ),
            ),
            (
                "aplic_msi_32",
                "APLIC MSI WARL address fields with a 32-bit master",
                (
                    ("NUM_SOURCES", 5),
                    ("NUM_HARTS", 2),
                    ("IPRIOLEN", 3),
                    ("MSI_ENABLE", 1),
                    ("MSI_ADDR_WIDTH", 32),
                    ("MMSIADDRCFG_RESET", 0x48000),
                    ("MMSIADDRCFGH_RESET", 0x1000),
                    ("SMSIADDRCFG_RESET", 0x48100),
                    ("SMSIADDRCFGH_RESET", 0),
                ),
            ),
            (
                "aplic_msi_locked",
                "APLIC MSI with address configuration locked by reset parameters",
                (
                    ("NUM_SOURCES", 5),
                    ("NUM_HARTS", 2),
                    ("IPRIOLEN", 3),
                    ("MSI_ENABLE", 1),
                    ("MSI_ADDR_WIDTH", 56),
                    ("MMSIADDRCFG_RESET", 0x48000),
                    ("MMSIADDRCFGH_RESET", 0x80001000),
                    ("SMSIADDRCFG_RESET", 0x48100),
                    ("SMSIADDRCFGH_RESET", 0),
                ),
            ),
        )
    },
    "imem_predecode_line": CocotbRunConfig(
        python_test_module="cocotb_tests.predecode.test_imem_predecode_line",
        hdl_toplevel_module="imem_predecode_line",
        description="Instruction-line predecode matches the Python generator",
    ),
    "imem_sideband_scalar_bank": CocotbRunConfig(
        python_test_module="cocotb_tests.predecode.test_imem_sideband_scalar_bank",
        hdl_toplevel_module="imem_sideband_scalar_bank_tb",
        description="Even and odd IMEM scalar images, unrelated clocks, programming and fallback",
        required_cases=("scalar_overlay",),
        unit_shard="h",
    ),
    "imem_predecode_fast_replica": CocotbRunConfig(
        python_test_module="cocotb_tests.predecode.test_imem_predecode_fast_replica",
        hdl_toplevel_module="imem_predecode",
        description=(
            "IMEM predecode programming and fetch through replica, overlay, and "
            "fallback banks"
        ),
        verilator_extra_args=(
            "-GADDR_WIDTH=4",
            "-GENABLE_FETCH_METADATA=1",
            "-GPC_METADATA_OVERLAY_ADDR_WIDTH=2",
            "-GUSE_INIT_FILE=0",
        ),
    ),
    "imem_predecode_capacity": CocotbRunConfig(
        python_test_module="cocotb_tests.predecode.test_imem_predecode_capacity",
        hdl_toplevel_module="imem_predecode",
        description="Optional predecode coverage at the 128 KiB IMEM size",
        verilator_extra_args=(
            "-GADDR_WIDTH=15",
            "-GENABLE_FETCH_METADATA=1",
            "-GUSE_INIT_FILE=0",
        ),
    ),
    "low_bram_fetch_presenter": CocotbRunConfig(
        python_test_module="cocotb_tests.predecode.test_low_bram_fetch_presenter",
        hdl_toplevel_module="low_bram_fetch_presenter",
        description=(
            "Low-BRAM retries, retargets and readiness loss after a slow fetch claim"
        ),
    ),
    "fetch_provider": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.predecode.test_fetch_provider,"
            "cocotb_tests.predecode.test_fetch_provider_pair"
        ),
        hdl_toplevel_module="fetch_provider",
        description="Cached-DDR fetch windows, physical request identity and width, translation recovery, line fills and invalidation progress",
        verilator_extra_args=("--assert",),
    ),
    "frontend_validity_tracker": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.frontend.test_frontend_validity_tracker",
        hdl_toplevel_module="frontend_validity_tracker",
        description="Frontend instruction validity through stalls, redirects, and "
        "replay",
    ),
    "decoded_bundle_queue": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.frontend.test_decoded_bundle_queue",
        hdl_toplevel_module="decoded_bundle_queue_tb",
        description="Decoded bundle order and flush of a held ID bundle at depth four",
        verilator_extra_args=("-GWIDTH=32", "-GSHADOW_WIDTH=12"),
    ),
    "decoded_bundle_queue_depth2": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.frontend.test_decoded_bundle_queue",
        hdl_toplevel_module="decoded_bundle_queue_tb",
        description="Decoded bundle order and flush of a held ID bundle at depth two",
        verilator_extra_args=("-GWIDTH=32", "-GSHADOW_WIDTH=12", "-GDEPTH=2"),
    ),
    "decoded_bundle_queue_split_stall": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.frontend.test_decoded_bundle_queue",
        hdl_toplevel_module="decoded_bundle_queue_tb",
        description=(
            "Decoded bundles across all packet groups and four shadow stall copies at depth four"
        ),
        # Two 794-bit ID packets and the shadow with the steered load base.
        verilator_extra_args=(
            "-GWIDTH=1588",
            "-GSHADOW_WIDTH=181",
            "-GSPLIT_SHADOW_STALL=1",
            "-GSTALL_LATE_COPIES=4",
        ),
    ),
    "decoded_bundle_queue_split_stall_depth2": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.frontend.test_decoded_bundle_queue",
        hdl_toplevel_module="decoded_bundle_queue_tb",
        description="Shadow selection and flush of a held ID bundle with split stalls at depth two",
        verilator_extra_args=(
            "-GWIDTH=32",
            "-GSHADOW_WIDTH=11",
            "-GDEPTH=2",
            "-GSPLIT_SHADOW_STALL=1",
            "-GSTALL_LATE_COPIES=3",
        ),
    ),
    "perf_counter_aggregator": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.perf.test_perf_counter_aggregator",
        hdl_toplevel_module="perf_counter_aggregator",
        description="Performance-event aggregation and snapshots",
    ),
    "perf_csr_half": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.perf.test_perf_csr_half",
        hdl_toplevel_module="perf_csr_half_test_harness",
        description=(
            "RV64 CSR reset values, WARL masks, status views and zero-only counters, "
            "performance CSR half reads, misa.C and misa.X, HPM cache selector changes and "
            "inhibition, Sscofpmf filtering and concurrent writes on overflow, "
            "SRET attribution, privilege masks, data translation across CSR writes and traps, "
            "snapshot carries and CSR writeback around retiring FP flags"
        ),
    ),
    "perf_held_jalr_link": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.perf.test_perf_held_jalr_link",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Second-slot commit opportunity and retirement with a held JALR link",
        verilator_extra_args=("-GSPLIT_RS_DISPATCH=1", "-GPERF_COUNTERS=1", "--assert"),
    ),
    "perf_vector_and_store_accounting": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.perf.test_perf_vector_and_store_accounting",
        hdl_toplevel_module="frost",
        description="Vector head waits, committed store drain, and write-buffer CSR snapshots",
        nic_mac_clocks=False,
        verilator_extra_args=(
            "-GPERF_COUNTERS=1",
            "-GVECTOR=1",
            "-GVECTOR_ADVERTISE=1",
            "-GENABLE_CACHED_TIER=1",
            "-GDDR_MODEL_BYTES=65536",
            "-GDDR_MODEL_LATENCY=80",
            "-GDDR_MODEL_LATENCY_JITTER=0",
            "-GDDR_MODEL_REORDER=0",
        ),
        extra_env=(("FROST_FULL_VISIBILITY", "1"),),
    ),
    "pmu_accounting": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.cpu_ooo.perf.test_pmu_accounting,"
            "cocotb_tests.integration.test_cpu_top_pred_fence"
        ),
        hdl_toplevel_module="cpu_top",
        description=(
            "PMU selector changes, cache maintenance, two-edge reset snapshots and "
            "indirect-jump counting and serialization for legal, reserved and faulted jumps"
        ),
        verilator_extra_args=(
            "--assert",
            str(
                REPOSITORY_ROOT
                / "verif/cocotb_tests/integration/cpu_top_pred_fence.vlt"
            ),
            "-GPERF_COUNTERS=1",
            "-GENABLE_COHERENCE=1",
            "-GMEMORY_LINK_STAGES=2",
            "-GL1_CACHE_BYTES=2048",
            "-GL1I_CACHE_BYTES=2048",
            "-GL2_CACHE_BYTES=256",
            "-GL2_WAYS=1",
            "-GL2_LINE_BYTES=64",
            "-GL2_NUM_WB=2",
            "-GL2_PREFETCH=0",
        ),
    ),
    "ooo_pipeline_control": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.pipeline_control.test_ooo_pipeline_control",
        hdl_toplevel_module="ooo_pipeline_control",
        description="Out-of-order pipeline stalls, replay, and recovery control",
    ),
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.cpu_ooo.register_files.test_generic_regfile",
            hdl_toplevel_module="generic_regfile",
            description=(
                f"{reads}R{writes}W register array, stalls, write priority and "
                f"{'protected' if zero else 'writable'} row zero"
            ),
            verilator_extra_args=(
                f"-GDATA_WIDTH={width}",
                f"-GNUM_READ_PORTS={reads}",
                f"-GNUM_WRITE_PORTS={writes}",
                f"-GHARDWIRE_ZERO={zero}",
            ),
            required_cases=("register_array",),
            unit_shard="h",
        )
        for name, reads, writes, width, zero in (
            ("generic_regfile", 2, 1, 32, 1),
            ("generic_regfile_int", 4, 2, 64, 1),
            ("generic_regfile_fp", 6, 2, 64, 0),
        )
    },
    "ooo_register_files": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.register_files.test_ooo_register_files",
        hdl_toplevel_module="ooo_register_files",
        description="Architectural integer/FP register reads and writeback bypass",
    ),
    "return_address_stack": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_return_address_stack",
        hdl_toplevel_module="return_address_stack",
        description="Return-stack prediction, checkpoints and replay at every full-stack pointer",
    ),
    "backing_btb": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_backing_btb",
        hdl_toplevel_module="backing_btb",
        description="Backing BTB training, slot positions, fetch window, replacement and reset",
    ),
    "backing_btb_four_way": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_backing_btb",
        hdl_toplevel_module="backing_btb",
        description=(
            "Backing BTB with four ways, including fetch window fields and wrap "
            "suppression"
        ),
        verilator_extra_args=("-GWAYS=4",),
    ),
    "fetch_dir_4b": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_fetch_dir_4b",
        hdl_toplevel_module="fetch_dir_4b",
        description="Bimodal counter training, read/write aliases and four-lane window order",
        verilator_extra_args=("--assert",),
        required_cases=("test_banked_predictions",),
        unit_shard="h",
    ),
    "tage_predictor": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_tage_predictor",
        hdl_toplevel_module="tage_predictor",
        description=(
            "Tagged branch-direction prediction, allocation, and training with "
            "HALFWORD_KEY=0, where the two halfwords of a word share tagged entries"
        ),
        verilator_extra_args=("-GHALFWORD_KEY=0",),
    ),
    "tage_predictor_halfword_key": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_tage_predictor",
        hdl_toplevel_module="tage_predictor",
        description=(
            "The direction-predictor cases with HALFWORD_KEY=1, where the two halfwords of "
            "a word own separate tagged entries"
        ),
        verilator_extra_args=("-GHALFWORD_KEY=1",),
        unit_shard="i",
    ),
    "ittage_predictor": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.branch_prediction.test_ittage_predictor",
        hdl_toplevel_module="ittage_predictor",
        description="Full Sv39 indirect targets, allocation, confidence and region-only replacement",
    ),
    "dmmu": CocotbRunConfig(
        python_test_module="cocotb_tests.test_dmmu",
        hdl_toplevel_module="dmmu",
        description=(
            "Sv39 data translation, resident-entry bypass, fault priority, and recovery"
        ),
    ),
    "dmmu_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.test_dmmu",
        hdl_toplevel_module="dmmu",
        description="Sv39 data translation and PMA faults at 1 GiB DDR",
        include_in_pytest=False,
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=30",),
    ),
    # RVY builds: with 1 GiB of
    # DDR the tag table lies in DDR's only gigapage, so the superpage cases'
    # gigapage needs more DDR. 4 GiB is the smallest larger DDR with the
    # Svpbmt alias that the bench's NC and IO cases use (riscv_pkg).
    "dmmu_rvy_4g": CocotbRunConfig(
        python_test_module="cocotb_tests.test_dmmu",
        hdl_toplevel_module="dmmu",
        description=(
            "Sv39 at 4 GiB DDR with RVY gigapages, pending bounds checks, "
            "page write permission before device faults and local RAM access "
            "faults before stale read generations"
        ),
        include_in_pytest=False,
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "32"),),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=32",),
    ),
    "immu": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_immu",
        hdl_toplevel_module="immu_test_harness",
        description=(
            "16-entry ITLB, two fetch keys, alternating pages, retargets and crossing faults"
        ),
        verilator_extra_args=("--assert",),
    ),
    "immu_one_key": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_immu",
        hdl_toplevel_module="immu_test_harness",
        description="Single fetch key, warm ITLB recapture and crossing faults",
        include_in_pytest=False,
        extra_env=(("FROST_IMMU_KEYS", "1"),),
        verilator_extra_args=("-GFETCH_PAGE_KEYS=1", "--assert"),
    ),
    "immu_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_immu",
        hdl_toplevel_module="immu_test_harness",
        description="Sv39 instruction translation and PMA faults at 1 GiB DDR",
        include_in_pytest=False,
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),),
        verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=30", "--assert"),
    ),
    "rvc_decompressor": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_rvc_decompressor",
        hdl_toplevel_module="rvc_decompressor",
        description=(
            "RV64C/Zcb/Zcmop expansion and illegal flags match the specification "
            "oracle and predecode mirror for every parcel"
        ),
    ),
    "fetch_parcel_queue": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_fetch_parcel_queue",
        hdl_toplevel_module="fetch_parcel_queue",
        description="Parcel and metadata FIFO equivalence across bypass, wrap, flush and every drain count",
        verilator_extra_args=("--assert", "-GPREPARED_DRAIN=1", "-GCTL_CONTROL=4"),
    ),
    "if_stage": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_if_stage",
        hdl_toplevel_module="if_stage",
        description=(
            "Instruction-fetch integration with protected entries and certified predicted windows, "
            "live reset during a span and a queue stall, mixed widths, short sequential windows, "
            "queued direction bits, sequential and taken pairs, "
            "tagged lookups of every start, history overrides and loop training, "
            "boundary faults, RAS recovery, and "
            "backing BTB clears and Debug Mode masks, with TAGE_HALFWORD_KEY=0 and "
            "COLD_RETURN=0"
        ),
        verilator_extra_args=(
            "--assert",
            "-GTAGE_HALFWORD_KEY=0",
            "-GCOLD_RETURN=0",
        ),
    ),
    "if_stage_btb_512": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_if_stage",
        hdl_toplevel_module="if_stage",
        description="The if_stage cases with a 512-entry fast BTB",
        verilator_extra_args=("--assert", "-GFAST_BTB_INDEX_BITS=9"),
        unit_shard="f",
    ),
    "if_stage_halfword_key": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_if_stage",
        hdl_toplevel_module="if_stage",
        description=(
            "The instruction-fetch cases with TAGE_HALFWORD_KEY=1, where each start carries "
            "the tagged lookup of its own halfword"
        ),
        verilator_extra_args=("--assert", "-GTAGE_HALFWORD_KEY=1"),
        unit_shard="i",
    ),
    "if_stage_cold_return": CocotbRunConfig(
        python_test_module=(
            "cocotb_tests.if_stage.test_if_stage,"
            "cocotb_tests.if_stage.test_return_install"
        ),
        hdl_toplevel_module="if_stage",
        description=(
            "The instruction-fetch cases with COLD_RETURN=1, plus weak fast-BTB "
            "installs for returns and JALs (leaving the backing BTB untouched, "
            "pushing the RAS only for JAL calls, and invalidating 4 GiB crossings)"
        ),
        verilator_extra_args=("--assert", "-GCOLD_RETURN=1"),
        unit_shard="i",
    ),
    "if_stage_slot2_bimodal": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_if_stage",
        hdl_toplevel_module="if_stage",
        description=(
            "The instruction-fetch cases with SLOT2_BIMODAL=1, where slot 2 carries the "
            "bimodal bit of its own halfword"
        ),
        verilator_extra_args=("--assert", "-GSLOT2_BIMODAL=1"),
        unit_shard="i",
    ),
    "if_fetch_provider": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_if_fetch_provider",
        hdl_toplevel_module="if_fetch_provider_tb",
        description=(
            "Coupled if_stage and cached fetch_provider word-1 certification across "
            "page-crossing translation, victim eviction and collapsed-lead self-loops, "
            "plus bare-mode above-PhysAddrBits access-fault no-fetch suppression"
        ),
        verilator_extra_args=("--assert",),
    ),
    "if_fetch_provider_direct": CocotbRunConfig(
        python_test_module="cocotb_tests.if_stage.test_if_fetch_provider_direct",
        hdl_toplevel_module="if_fetch_provider_tb",
        description=(
            "Coupled if_stage and direct cached fetch_provider xRET refill-priority "
            "hint preservation across PD redirects, F1 resteers and collapsed-boundary retargets"
        ),
        verilator_extra_args=("--assert", "-GDIRECT_LOOKUP=1", "-GVICTIM_LINES=64"),
    ),
    "pd_stage": CocotbRunConfig(
        python_test_module="cocotb_tests.pd_stage.test_pd_stage",
        hdl_toplevel_module="pd_stage",
        description="Instruction predecode, target and fall-through pairs, illegal flags, spanning redirects, "
        "backing and ITTAGE call links in both slots for native and compressed code, "
        "finite PCC bounds in both slots with RVY, "
        "with COLD_RETURN=0",
        verilator_extra_args=("-GCOLD_RETURN=0",),
    ),
    "pd_stage_cold_return": CocotbRunConfig(
        python_test_module="cocotb_tests.pd_stage.test_pd_stage",
        hdl_toplevel_module="pd_stage",
        description=(
            "The predecode cases with COLD_RETURN=1, where a return that neither BTB "
            "predicted redirects to the return stack's top"
        ),
        verilator_extra_args=("--assert", "-GCOLD_RETURN=1"),
        unit_shard="i",
    ),
    "pd_stage_slot2_bimodal": CocotbRunConfig(
        python_test_module="cocotb_tests.pd_stage.test_pd_stage",
        hdl_toplevel_module="pd_stage",
        description=(
            "The predecode cases with SLOT2_BIMODAL=1, where a slot-2 branch without a "
            "tagged match redirects on its bimodal bit"
        ),
        verilator_extra_args=("--assert", "-GSLOT2_BIMODAL=1"),
        unit_shard="i",
    ),
    "instruction_type_decoder": CocotbRunConfig(
        python_test_module="cocotb_tests.id_stage.test_instruction_type_decoder",
        hdl_toplevel_module="instruction_type_decoder",
        description="Raw load, CSR, atomic, privileged, jump and RAS flags across all opcode/funct3/funct5 combinations",
        verilator_extra_args=("--assert",),
        required_cases=("test_decode_table",),
        unit_shard="h",
    ),
    "id_stage": CocotbRunConfig(
        python_test_module="cocotb_tests.id_stage.test_id_stage",
        hdl_toplevel_module="id_stage",
        description="Scalar instruction masks and reserved neighbors in both slots, load widths, legality and metadata propagation",
    ),
    "id_stage_vector": CocotbRunConfig(
        python_test_module="cocotb_tests.id_stage.test_vector_decode",
        hdl_toplevel_module="id_stage",
        description="Vector arithmetic, matrix, configuration, memory and reserved encodings in both ID slots with VS enabled and disabled",
        required_cases=("test_vector_encodings_and_neighbors",),
        verilator_extra_args=("--assert", "-GVECTOR=1"),
        unit_shard="h",
    ),
    **{
        name: CocotbRunConfig(
            python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_dispatch_rs_router",
            hdl_toplevel_module="dispatch_rs_router",
            description=f"{mode} dispatch routing, station valids and intent during recovery",
            verilator_extra_args=(f"-GSPLIT_RS_DISPATCH={split}",),
            extra_env=(("FROST_EXPECT_SPLIT_RS", str(split)),),
        )
        for name, mode, split in (
            ("dispatch_rs_router", "Decoded", 0),
            ("dispatch_rs_router_split", "Split", 1),
        )
    },
    "tomasulo_perf_counters": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_perf_counters",
        hdl_toplevel_module="tomasulo_perf_counters",
        description="Per-cycle event pulses and all four banks of back-end snapshot deltas",
    ),
    "tomasulo_wrapper_no_perf": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper_no_perf",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Decoded station payloads and disabled counter outputs with a busy ROB",
        verilator_extra_args=("-GPERF_COUNTERS=0",),
    ),
    "tomasulo_wrapper": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Tomasulo integration with contended SC and FP results, single-bus dispatch, "
            "mixed products, head bypass on both result lanes, dispatch repair, "
            "MEM and FP issue, dual retirement and RVY authority checks through "
            "stalls, translation, flushes, same-address replay, forwarded granules "
            "and delayed AMOSWAP.Y replies"
        ),
        # --assert compiles the wrapper's immediate assertions (the CDB value
        # checks among them); without it Verilator drops them.
        verilator_extra_args=("--assert", "-GENABLE_DISPATCH_DONE_REPAIR=1"),
    ),
    "tomasulo_issue_default": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_issue_default",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Default FP buffer CDB capture and forwarding under FP backpressure",
        unit_shard="f",
    ),
    "tomasulo_issue_split": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_issue_split",
        hdl_toplevel_module="tomasulo_wrapper",
        description="FENCE tag reuse on a bus fault and held-load LQ look-ahead",
        unit_shard="f",
        verilator_extra_args=(
            "-GSPLIT_RS_DISPATCH=1",
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GMEM_RESPONSE_ERRORS=1",
        ),
    ),
    "tomasulo_wrapper_sc_checker": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper",
        hdl_toplevel_module="tomasulo_wrapper",
        description="SC completion checker across startup, sampled reset and LR/SC",
        include_in_pytest=False,
        verilator_extra_args=("-GENABLE_DISPATCH_DONE_REPAIR=1", "--assert"),
        extra_env=(
            ("COCOTB_TEST_FILTER", "test_lr_sc_success_flow$"),
            ("FROST_SC_CHECKER_STARTUP", "1"),
        ),
        required_cases=("test_lr_sc_success_flow",),
    ),
    "tomasulo_wrapper_axi": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper_axi",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Precise variable-latency uncached store and SC retirement and faults",
        verilator_extra_args=("-GMEM_RESPONSE_ERRORS=1",),
    ),
    "tomasulo_wrapper_wbuf": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_store_buffer",
        hdl_toplevel_module="tomasulo_wrapper",
        unit_shard="i",
        description="Loads during plain and mixed L1D store installs, buffered forwarding, adjacent "
        "words, partial load "
        "conflicts, loads that skip the store check beside a buffered store and drain ordering "
        "for fences, atomics, Zicbom, CBO.ZERO and MMIO stores",
        verilator_extra_args=(
            "--assert",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GCMO_HOME=1",
            "-GMEM_RESPONSE_ERRORS=1",
            "-GSTORE_WBUF=1",
            "-GL0_CACHE_DEPTH=512",
            "-GL0_STORE_DEFER=1",
            "-GLQ_PROBE_LAUNCH=1",
        ),
    ),
    "tomasulo_wrapper_low_ram_caps": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_low_ram_caps",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Capability-width and dword accesses of one low-RAM or DDR granule stay in order",
        include_in_pytest=False,
        verilator_extra_args=(
            "--assert",
            "-GCACHE_NORMAL_MEMORY=1",
            "-GMEM_RESPONSE_ERRORS=1",
            "-GSTORE_WBUF=1",
            "-GL0_CACHE_DEPTH=512",
            "-GL0_STORE_DEFER=1",
            "-GLOW_RAM_CAPS=1",
        ),
    ),
    "tomasulo_wrapper_1g": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Tomasulo integration and store PMA boundaries at 1 GiB DDR",
        include_in_pytest=False,
        extra_env=(("FROST_DDR_CAPACITY_LOG2_BYTES", "30"),),
        verilator_extra_args=(
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
        ),
    ),
    "tomasulo_wrapper_no_early_load": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Tomasulo integration with early load wakeup disabled and dispatch "
        "done repair enabled",
        verilator_extra_args=(
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GEARLY_LOAD_WAKEUP=0",
        ),
    ),
    "tomasulo_wrapper_probe_launch": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Tomasulo integration with cached loads launched during the "
        "store-queue probe and dispatch done repair enabled",
        verilator_extra_args=(
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GLQ_PROBE_LAUNCH=1",
        ),
    ),
    "tomasulo_load_wakeup": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_load_wakeup",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Early load wakeup across MEM_RS, INT_RS, and MUL_RS covering dispatch, "
            "CDB contention, stalls, and recovery"
        ),
        verilator_extra_args=("-GENABLE_DISPATCH_DONE_REPAIR=1",),
    ),
    "tomasulo_cl_product_wakeup": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_cl_product_wakeup",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Integer wakeup on multiply products a cycle before their broadcast "
            "on idle CDB lane 1: issue cycles and operands on both ports and sources, "
            "single vs dual occupied lanes, consecutive multiplies, staged loads, "
            "stalls, dispatch in one or two slots beside the product, flushes "
            "around the grant, tag reuse and random programs"
        ),
        verilator_extra_args=(
            "-GSPLIT_RS_DISPATCH=1",
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GCL_PRODUCT_WAKEUP=1",
        ),
    ),
    "tomasulo_b2b_wakeup": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_b2b_wakeup",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Back-to-back issue of ALU operations, loads, stores and multiplies "
            "on INT_RS's two ALU stage-2 lanes, with held producers, partial flushes, "
            "CDB fallback and live wakeup as FP and memory contention returns, "
            "tag reuse across recovery, index-order memory issue under SQ pressure, "
            "an FP store that reuses a squashed store's tags through its memory write "
            "and the bounded wait of a ready FP store as the guard closes and reopens, "
            "with MEM_RS_FP_STORE_SCOPE=0"
        ),
        verilator_extra_args=(
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GMEM_RS_FP_STORE_SCOPE=0",
        ),
    ),
    "tomasulo_b2b_wakeup_fp_store_scope": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_b2b_wakeup",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Back-to-back issue with the guard closed by FP work only while "
            "MEM_RS holds an FP store, across loads, integer stores, partial "
            "flushes, tag reuse, store issue and the store's memory write"
        ),
        verilator_extra_args=(
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GMEM_RS_FP_STORE_SCOPE=1",
        ),
    ),
    "tomasulo_b2b_wakeup_fp_cooldown_short": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_b2b_wakeup",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Back-to-back issue with the FP-store guard reopening after 4 quiet "
            "cycles instead of 16, across live wakeups, renewed overlap, partial "
            "flushes and younger loads that pass a ready FP store"
        ),
        verilator_extra_args=(
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GMEM_RS_FP_STORE_SCOPE=1",
            "-GMEM_RS_FP_COOLDOWN_SHORT=1",
        ),
    ),
    "lq_coherence_port": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_lq_coherence_port",
        hdl_toplevel_module="lq_coherence_port",
        description="DMA replay of pending and resident load observations at the port interface",
        required_cases=("test_pending_observation",),
        verilator_extra_args=("--assert",),
        unit_shard="a",
    ),
    "tomasulo_coherence": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_coherence",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "DMA coherence races with atomics and observed store-to-load forwarding "
            "across partial flushes"
        ),
    ),
    "tomasulo_coherence_l0_256": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_coherence",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "DMA coherence and forwarding across flushes with a 256-entry L0 cache "
            "and early load wakeup"
        ),
        verilator_extra_args=("-GL0_CACHE_DEPTH=256",),
    ),
    "tomasulo_wrapper_split_rs": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper_split_rs",
        hdl_toplevel_module="tomasulo_wrapper",
        description=(
            "Tomasulo split-RS payloads, fast wake and recovery, live counters, done repair, "
            "a held FP result feeding a slot-two store across row reuse, and fence retirement"
        ),
        verilator_extra_args=(
            "-GSPLIT_RS_DISPATCH=1",
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
        ),
    ),
    "tomasulo_wrapper_shared_link": CocotbRunConfig(
        python_test_module="cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper",
        hdl_toplevel_module="tomasulo_wrapper",
        description="Branch pair recovery, CDB delivery and shared JAL links across ROB tag reuse",
        extra_env=(
            ("FROST_TEST_SHARED_LINK", "1"),
            (
                "COCOTB_TEST_FILTER",
                "(test_slot1_branch_pair_recovery|test_cdb_exactly_once_wrap_and_reuse|"
                "test_rob_reuse_after_flush_cdb_drain)$",
            ),
        ),
        verilator_extra_args=(
            "-GSPLIT_RS_DISPATCH=1",
            "-GENABLE_DISPATCH_DONE_REPAIR=1",
            "-GROB_SHARED_LINK_BANK=1",
        ),
    ),
    # Directed M/S-mode trap and interrupt tests on the cpu_tb harness, which
    # feeds one instruction per ready cycle into the cpu_ooo core. Pytest
    # collects this entry so CI notices when the cpu_tb harness breaks.
    # Filter to a single function with --testcase when running by hand.
    "directed_traps": CocotbRunConfig(
        python_test_module="cocotb_tests.test_directed_traps",
        hdl_toplevel_module="cpu_tb",
        verilator_extra_args=(
            str(REPOSITORY_ROOT / "verif/cocotb_tests/predict_fallthrough.vlt"),
        ),
        description=(
            "Precise trap records, cycle-by-cycle IMSIC and interrupt entry and priority, "
            "WFI wake and resume, delegation changes, MRET redirects and purecap "
            "memory fault priority in cpu_tb, RVY warm reset, PCC fetch checks and "
            "illegal capability atomics"
        ),
    ),
    "cpu_cdb_progress": CocotbRunConfig(
        python_test_module="cocotb_tests.cpu_ooo.test_cdb_progress",
        hdl_toplevel_module="cpu_tb",
        description="Head square root and last INT row under younger result and issue "
        "traffic, with and without early recovery",
        verilator_extra_args=(
            str(REPOSITORY_ROOT / "verif/cocotb_tests/cpu_ooo/cpu_cdb_progress.vlt"),
        ),
    ),
    # The extended cpu_tb suites wait on commit events through DUTInterface.
    "directed_atomics": CocotbRunConfig(
        python_test_module="cocotb_tests.test_directed_atomics",
        required_cases=("test_directed_lr_sc",),
        hdl_toplevel_module="cpu_tb",
        description="Directed LR.W/SC.W reservation checks in cpu_tb",
        include_in_pytest=False,
    ),
    "compressed": CocotbRunConfig(
        python_test_module="cocotb_tests.test_compressed",
        required_cases=(
            "test_compressed_instructions",
            "test_random_compressed_alu_instructions",
            "test_unchanged_and_restoring_pairs",
            "test_csr_compressed_consumers",
        ),
        hdl_toplevel_module="cpu_tb",
        description=(
            "Directed and random compressed instructions with ordered pair "
            "retirement, unchanged and restoring writes, hints and CSR consumers in cpu_tb"
        ),
        include_in_pytest=False,
    ),
    "mops": CocotbRunConfig(
        python_test_module="cocotb_tests.test_mops",
        hdl_toplevel_module="cpu_tb",
        description="MOP and NTL state in M/S/U modes, dependent consumers, and reserved mtval",
    ),
    # Negative probes invoked by tests/test_frost_signal_visibility.py to confirm
    # that unlisted frost signals fail with a clear diagnostic and that RTL
    # assertions fire in the selective-visibility build.
    "frost_unlisted_signal_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_frost_visibility_probes",
        hdl_toplevel_module="frost",
        app_name="csr_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        extra_env=(("COCOTB_TEST_FILTER", "unlisted_signal_probe"),),
        description="Negative probe: touch an unlisted internal frost signal",
        include_in_pytest=False,
    ),
    "frost_deliberate_assertion_violation": CocotbRunConfig(
        python_test_module="cocotb_tests.test_frost_visibility_probes",
        hdl_toplevel_module="frost",
        app_name="csr_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        extra_env=(
            ("COCOTB_TEST_FILTER", "deliberate_assertion_violation"),
            ("COCOTB_PLUSARGS", "+frost_startup_assertion_control=nic_reset"),
        ),
        description="Negative probe: trip nic_engine assertion control under selective visibility",
        include_in_pytest=False,
    ),
    # Completion-owner controls invoked by tests/test_frost_signal_visibility.py.
    "completion_owner_drop_debug": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_completion_owner",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        verilator_extra_args=("../verif/cocotb_tests/completion_owner.vlt",),
        extra_env=(("FROST_TEST_COMPLETION_DROP", "debug"),),
        description="Negative probe: drop INT RS admission during debug execution",
        include_in_pytest=False,
    ),
    "completion_owner_drop_step": CocotbRunConfig(
        python_test_module="cocotb_tests.debug.test_completion_owner",
        hdl_toplevel_module="frost",
        app_name="debug_target",
        verilator_extra_args=("../verif/cocotb_tests/completion_owner.vlt",),
        extra_env=(("FROST_TEST_COMPLETION_DROP", "step"),),
        description="Negative probe: drop INT RS admission during step execution",
        include_in_pytest=False,
    ),
    # Negative probe invoked by tests/test_frost_signal_visibility.py: the
    # bench never answers the external AXI4-Lite window, so a device store
    # there holds the interrupt shield after the cached stores ahead of it
    # drain, exceeding the shield's service budget.
    "device_shield_stall_probe": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="device_shield_test",
        rerun_after_reset=False,
        nic_mac_clocks=False,
        verilator_extra_args=("-GSIM_FAST_MAINT=0", "-GEXT_AXIL_WINDOW=1"),
        extra_env=(
            ("EXTRA_CFLAGS", "-DSTALL_EXTERNAL_WINDOW"),
            ("COCOTB_MAX_CYCLES", "200000"),
        ),
        description=(
            "Negative probe: an unanswered external window store exceeds the "
            "device interrupt shield's service budget after older stores drain"
        ),
        include_in_pytest=False,
    ),
}

TEST_REGISTRY["coherent_dma_random"] = replace(
    TEST_REGISTRY["l1d_lookup_cpu"],
    python_test_module="cocotb_tests.integration.test_speculative_dma",
    description="Long random program racing coherent DMA, including post-fence reads",
    extra_env=(("FROST_DMA_RANDOM", "1"),),
    include_in_pytest=False,
)

TEST_REGISTRY["rvy_tagged_reuse"] = replace(
    TEST_REGISTRY["coherent_cpu_faults"],
    description="Check L1D reuse tags and CPU readback",
    extra_env=(("COCOTB_TEST_FILTER", "tagged_store_reuses_way$"),),
    include_in_pytest=False,
)

TEST_REGISTRY["debug_conformance_async"] = replace(
    TEST_REGISTRY["debug_conformance"],
    description="JTAG debug conformance with independent CPU and SoC clocks",
    verilator_extra_args=(
        *TEST_REGISTRY["debug_conformance"].verilator_extra_args,
        "-GASYNC_CPU_CLOCK=1",
    ),
    extra_env=(("FROST_CPU_PERIOD_PS", "7000"),),
    include_in_pytest=False,
)

TEST_REGISTRY["cpu_top_memory_errors"] = replace(
    TEST_REGISTRY["cpu_top_writethrough"],
    unit_shard="f",
    python_test_module="cocotb_tests.integration.test_cpu_top_memory_errors",
    description=(
        "AXI errors on Normal SC, cached vector loads, indexed segment stores and "
        "split-store fatal addresses"
    ),
    verilator_extra_args=(
        *TEST_REGISTRY["cpu_top_writethrough"].verilator_extra_args,
        "--assert",
        "-GMISALIGNED_HW=1",
        "-GVECTOR=1",
    ),
)

TEST_REGISTRY["memory_late_alias_core_reset"] = replace(
    TEST_REGISTRY["platform_dma_reset"],
    python_test_module="cocotb_tests.integration.test_memory_late_alias_core_reset",
    description=(
        "Cold DDR alias doubleword reads and narrow byte stores across "
        "common-clock CPU resets"
    ),
    include_in_pytest=False,
    required_cases=(
        "no_reset",
        "reset_during_alias",
        "memory_late_alias_core_reset",
        "multi_cycle_reset_at_acceptance/reset_cycles=2",
        "multi_cycle_reset_at_acceptance/reset_cycles=20",
        "store_no_reset",
        "store_reset_during_alias",
        "store_late_alias_core_reset",
        "store_multi_cycle_reset_at_acceptance/reset_cycles=2",
        "store_multi_cycle_reset_at_acceptance/reset_cycles=20",
        *(
            f"queued_alias_across_reset/write={write}/reset_cycles={cycles}"
            f"/reset_again={again}"
            for write in (False, True)
            for cycles in (1, 2, 20)
            for again in (False, True)
        ),
    ),
)

TEST_REGISTRY["memory_cdc_late_alias_core_reset"] = replace(
    TEST_REGISTRY["platform_dma_reset_async"],
    unit_shard="g",
    python_test_module="cocotb_tests.integration.test_memory_cdc_late_alias_core_reset",
    description="Cold DDR alias loads and stores across split-clock CPU reset and DDR AR backpressure",
    extra_env=(("FROST_CPU_PERIOD_PS", "1300"),),
    required_cases=(
        "no_reset",
        "reset_during_alias",
        "memory_cdc_late_alias_core_reset",
        "alias_store/reset=none",
        "alias_store/reset=active",
        "alias_store/reset=queued",
        "alias_store/reset=queued_during",
        "stalled_ddr_ar_no_reset",
        "stalled_ddr_ar_long_reset",
    ),
)

TEST_REGISTRY["vec_crypto_irq_gate_v256"] = replace(
    TEST_REGISTRY["vec_crypto_irq_test_v256"],
    description="WFI-gated younger ECALLs during all SHA forms at both element widths",
    extra_env=(
        ("COCOTB_MAX_CYCLES", "250000"),
        ("EXTRA_CFLAGS", "-DCRYPTO_IRQ_GATES_ONLY=1"),
        ("FROST_CRYPTO_IRQ_GATES_ONLY", "1"),
    ),
    include_in_pytest=False,
)

for _vlen in (256, 128):
    _irq = TEST_REGISTRY[f"vec_crypto_irq_test_v{_vlen}_sha512"]
    TEST_REGISTRY[f"vec_arch_test_v{_vlen}"] = replace(
        _irq,
        description=(
            f"RV64 misa, VLEN {_vlen}, VLMAX and Zvkn/c/g functional signatures, "
            f"SHA-512 m{256 // _vlen} traps, restart and timer sweep"
        ),
        verilator_extra_args=(
            *_irq.verilator_extra_args,
            "-GVECTOR_ADVERTISE=1",
            "-GMISALIGNED_HW=1",
            "-GENABLE_CACHED_TIER=1",
            "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
            "-GDDR_MODEL_BYTES=1073741824",
            "-DFROST_WIDE_DDR_TEST",
        ),
        extra_env=(
            ("FROST_COCOTB_MEM_CONFIG", "bram"),
            ("COCOTB_MAX_CYCLES", "5000000"),
            ("EXTRA_CFLAGS", f"-DARCH_VLEN={_vlen} -DCRYPTO_IRQ_CASE_MASK=0x038"),
            ("FROST_ARCH_VECTOR_VLEN", str(_vlen)),
            ("FROST_CRYPTO_IRQ_CASE_MASK", "0x038"),
        ),
        include_in_pytest=True,
    )

TEST_REGISTRY["dma_cdc_reset_seeded"] = replace(
    TEST_REGISTRY["dma_cdc_reset"],
    description="First SoC edge with arbitrary DMA startup state",
    extra_env=(
        ("FROST_RANDOM_START_SEED", "dma-reset"),
        ("COCOTB_TEST_FILTER", "dma_cdc_first_soc_edge$"),
    ),
)

TEST_REGISTRY["memerr_test_seeded"] = replace(
    TEST_REGISTRY["memerr_test"],
    description="Seeded fatal writeback with ordered L2 conflict reads and reset",
    extra_env=(
        *TEST_REGISTRY["memerr_test"].extra_env,
        ("FROST_DDR_MODEL_SEED", "41317470809-test-verilator-10"),
        ("FROST_RANDOM_START_SEED", "41317470809-test-verilator-10"),
    ),
)

TEST_REGISTRY["fatal_stop_irq"] = replace(
    TEST_REGISTRY["memerr_test"],
    description=(
        "Fatal writeback stop, machine interrupts and a halt request with the misaligned "
        "engine omitted"
    ),
    verilator_extra_args=(
        "../verif/cocotb_tests/fatal_stop_irq.vlt",
        "-GMISALIGNED_HW=0",
    ),
    extra_env=(
        *TEST_REGISTRY["memerr_test"].extra_env,
        ("EXTRA_CFLAGS", "-DFROST_TEST_FATAL_STOP_IRQ"),
        ("FROST_TEST_FATAL_STOP_IRQ", "1"),
        ("COCOTB_MAX_CYCLES", "250000"),
        ("FROST_DDR_MODEL_SEED", ""),
    ),
)

TEST_REGISTRY["fatal_stop_irq_with_engine"] = replace(
    TEST_REGISTRY["fatal_stop_irq"],
    description=(
        "Fatal writeback stop, machine interrupts and a halt request with the misaligned "
        "engine built"
    ),
    verilator_extra_args=("../verif/cocotb_tests/fatal_stop_irq.vlt",),
)

TEST_REGISTRY["debug_fatal_stop"] = replace(
    TEST_REGISTRY["memerr_test"],
    python_test_module="cocotb_tests.debug.test_debug_fatal_stop",
    description=(
        "Debugger view of a fatal writeback stop with the misaligned engine "
        "omitted: unavailable until ndmreset, no halt, cmderr 4"
    ),
    verilator_extra_args=(
        "../verif/cocotb_tests/debug_fatal_stop.vlt",
        "-GMISALIGNED_HW=0",
    ),
    extra_env=(
        *TEST_REGISTRY["memerr_test"].extra_env,
        ("FROST_DDR_MODEL_SEED", ""),
    ),
)

TEST_REGISTRY["debug_fatal_stop_with_engine"] = replace(
    TEST_REGISTRY["debug_fatal_stop"],
    description=(
        "Debugger view of a fatal writeback stop with the misaligned engine "
        "built: unavailable until ndmreset, no halt, cmderr 4"
    ),
    verilator_extra_args=("../verif/cocotb_tests/debug_fatal_stop.vlt",),
)

# The vector bring-up programs (sw/apps/vec_*) on a core built with the vector
# unit, at each supported vector length. They run once in the selected tier
# through the CLI. Extended Cocotb selects vec_smoke_v128 and vec_zvbb_v128
# on BRAM. Run one with `./scripts/frost.py cocotb vec_smoke_v128`.
# COCOTB_MAX_CYCLES bounds each correctness
# sweep. String correctness has separate bounded CI entries below. The
# dot sweeps retain their original planning ceilings. The original programs
# used ten cycles per reference instruction at the largest of the three
# widths, rounded up to ten million cycles. See tests/README.md.
VECTOR_BRING_UP_PROGRAMS = {
    "vec_smoke": (
        "Configured vlenb, vsetvl and CSR state, precise illegal traps, VS states and advertised misa.V",
        3_000_000,
        "-DVEC_VLEN={vlen}",
    ),
    "vec_ldst": (
        "vector loads and stores, segments, fault-only-first, precise fault PCs and full register images",
        50_000_000,
        "",
    ),
    "vec_string": (
        "trap-free vector strings with destination returns",
        180_000_000,
        "-DVT_QUICK",
    ),
    "vec_dot_int": (
        "trap-free integer dots, grouped strips and independent accumulators",
        90_000_000,
        "-DVEC_VLEN={vlen}",
    ),
    "vec_dot_fp": (
        "ordered and grouped FP dots, Zvfh and Zvfhmin",
        60_000_000,
        "-DVEC_VLEN={vlen}",
    ),
    "vec_crypto": (
        "trap-free AES, AES-GCM and SHA-256 known answers and random cases",
        90_000_000,
        "",
    ),
    "vec_zvbb": (
        "trap-free Zvbb and Zvbc with poisoned destinations",
        23_000_000,
        "",
    ),
}
for _program, (_what, _budget, _cflags) in VECTOR_BRING_UP_PROGRAMS.items():
    for _vlen in (128, 256, 512):
        TEST_REGISTRY[f"{_program}_v{_vlen}"] = CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name=_program,
            nic_mac_clocks=False,
            description=f"{_what}, with the vector unit at VLEN {_vlen}",
            required_cases=("test_real_program",),
            include_in_pytest=False,
            rerun_after_reset=False,
            verilator_extra_args=(
                "-GVECTOR=1",
                f"-GVLEN={_vlen}",
                *(("-GVECTOR_ADVERTISE=1",) if _program == "vec_smoke" else ()),
            ),
            extra_env=(
                ("VLEN", str(_vlen)),
                ("COCOTB_MAX_CYCLES", str(_budget)),
                *((("EXTRA_CFLAGS", _cflags.format(vlen=_vlen)),) if _cflags else ()),
            ),
        )
for _part in STRING_SHARDS:
    for _vlen in (128, 256, 512):
        TEST_REGISTRY[_part.test_name(_vlen)] = CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="vec_string_sweep",
            nic_mac_clocks=False,
            description=(
                f"String returns, bytes and case signature for {_part.name}, lengths {_part.first}..{_part.last}, "
                f"at VLEN {_vlen}"
            ),
            rerun_after_reset=False,
            verilator_extra_args=("-GVECTOR=1", f"-GVLEN={_vlen}"),
            extra_env=(
                ("VLEN", str(_vlen)),
                ("EXTRA_CFLAGS", _part.cflags),
                ("FROST_STRING_SHARD", _part.name),
                ("FROST_VERILATOR_THREADS", str(STRING_SIM_THREADS)),
                ("COCOTB_MAX_CYCLES", str(_part.max_cycles)),
                ("COCOTB_PROGRESS_INTERVAL", "200000"),
            ),
        )

# Misaligned vector loads and stores execute only in cached DDR (low BRAM
# enforces natural alignment), so vec_ldst also runs in the DDR tier where a
# program built with the vector extension places its static data and stack in
# cached DDR.
for _vlen in (128, 256, 512):
    TEST_REGISTRY[f"vec_ldst_ddr_v{_vlen}"] = CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_ldst",
        nic_mac_clocks=False,
        description=(
            f"{VECTOR_BRING_UP_PROGRAMS['vec_ldst'][0]}, with the vector unit at VLEN "
            f"{_vlen} and the program in cached DDR; CLI-only"
        ),
        include_in_pytest=False,
        rerun_after_reset=False,
        verilator_extra_args=("-GVECTOR=1", f"-GVLEN={_vlen}"),
        extra_env=(
            ("VLEN", str(_vlen)),
            ("COCOTB_MAX_CYCLES", str(VECTOR_BRING_UP_PROGRAMS["vec_ldst"][1])),
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
        ),
    )

# Measured 77-row warmed runs, with a 2.2x cycle allowance.
_VECTOR_PERF_CYCLE_LIMITS = {
    128: 4_164_061,
    256: 4_055_227,
    512: 4_021_713,
}
for _vlen in (128, 256, 512):
    TEST_REGISTRY[f"vec_stream_bench_v{_vlen}"] = CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_stream_bench",
        nic_mac_clocks=False,
        description=(
            f"Streaming vector memory benchmark at VLEN {_vlen} in cached DDR: copies at "
            "m1, two m1 registers, m4 and m8, and the i32 add strip, checked warm-ups and 14 timings; CLI-only"
        ),
        include_in_pytest=False,
        rerun_after_reset=False,
        verilator_extra_args=("-GVECTOR=1", f"-GVLEN={_vlen}"),
        extra_env=(
            ("VLEN", str(_vlen)),
            ("COCOTB_MAX_CYCLES", "4000000"),
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
        ),
    )
    TEST_REGISTRY[f"vec_perf_bench_v{_vlen}"] = CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        app_name="vec_perf_bench",
        nic_mac_clocks=False,
        description=(
            f"Paired vector/scalar performance ratchet with each timed result checked at VLEN {_vlen} in cached DDR"
        ),
        rerun_after_reset=False,
        verilator_extra_args=(
            "-GVECTOR=1",
            f"-GVLEN={_vlen}",
            "-GDDR_MODEL_LATENCY=80",
            "-GDDR_MODEL_LATENCY_JITTER=0",
            "-GDDR_MODEL_REORDER=0",
        ),
        extra_env=(
            ("VLEN", str(_vlen)),
            ("COCOTB_MAX_CYCLES", str(_VECTOR_PERF_CYCLE_LIMITS[_vlen])),
            ("FROST_COCOTB_MEM_CONFIG", "ddr"),
            ("FROST_VERILATOR_THREADS", "4"),
            ("COCOTB_RANDOM_SEED", "1"),
            *CALIBRATED_DDR,
            # Match the recorded performance samples across simulator builds.
            ("FROST_RANDOM_START_SEED", ""),
            ("FROST_RANDOM_START", "0"),
            ("FROST_STARTUP_SWEEP", "0"),
            # The recorded cycle counts are of the core without RVY.
            ("FROST_RVY", "0"),
        ),
    )

for _vlen in (128, 256, 512):
    _original = TEST_REGISTRY[f"vec_perf_bench_v{_vlen}"]
    TEST_REGISTRY[f"vec_perf_bench_shapes_v{_vlen}"] = replace(
        _original,
        app_name="vec_perf_bench_shapes",
        description=(
            f"FP software shapes, checked samples, strict scalar wins and numerical contracts at VLEN {_vlen}"
        ),
        extra_env=tuple(
            (key, "12000000" if key == "COCOTB_MAX_CYCLES" else value)
            for key, value in _original.extra_env
        ),
    )

# Share the calibrated VLEN 256 DDR model. The program checks useful beats
# against the instruction geometry before grading the elapsed cycle ratio.
_matrix_model = TEST_REGISTRY["vec_perf_bench_v256"]
TEST_REGISTRY["vec_util_matrix"] = replace(
    _matrix_model,
    app_name="vec_util_matrix",
    description="Vector HPM useful beats, stalls and elapsed utilization at VLEN 256",
    extra_env=(
        *(
            (key, "6600000" if key == "COCOTB_MAX_CYCLES" else value)
            for key, value in _matrix_model.extra_env
        ),
        ("EXTRA_CFLAGS", "-DMATRIX_SIM"),
    ),
)

for _name in ("vec_bf16_widths", "vec_bf16_vmu_v256"):
    _original = TEST_REGISTRY[_name]
    TEST_REGISTRY[f"{_name.removesuffix('_v256')}_v512"] = replace(
        _original,
        description=_original.description + " at VLEN 512",
        include_in_pytest=False,
        unit_shard=None,
        verilator_extra_args=tuple(
            "-GVLEN=512" if arg == "-GVLEN=256" else arg
            for arg in _original.verilator_extra_args
        ),
    )

# Replay the port-sharing programs with four or eight dot beats per m4.
for _mode in ("pair", "serial", "pair_sum", "all"):
    _original = TEST_REGISTRY[f"vec_dot_fp_{_mode}"]
    TEST_REGISTRY[f"vec_dot_fp_{_mode}_v512"] = replace(
        _original,
        description=_original.description + " at VLEN 512",
        include_in_pytest=False,
        unit_shard=None,
        verilator_extra_args=tuple(
            "-GVLEN=512" if arg == "-GVLEN=256" else arg
            for arg in _original.verilator_extra_args
        ),
    )

# Keep the full programs available locally. The shorter runs pin the
# 512-bit row boundary, cancellation and both panel sizes in CI.
for _selector, _cases in (
    (
        "vec_fp_roll_stall_v512",
        (
            "backpressure",
            "short_group",
            "individual_lanes",
            "forwarded_sum_producer",
            "stalled_add_chain",
        ),
    ),
    (
        "vec_fp_refill_identity_v512",
        ("deadline", "ordered_control", "canceled_producer", "early_miss"),
    ),
):
    TEST_REGISTRY[_selector] = replace(
        TEST_REGISTRY[_selector],
        include_in_pytest=True,
        unit_shard="h",
        required_cases=_cases,
    )

_DOT_FP_PANELS = ("directed_conflicts", "mixed_panels", "partial_panels")
TEST_REGISTRY["vec_dot_fp_panels_v512"] = replace(
    TEST_REGISTRY["vec_dot_fp_pair_v512"],
    description="Packed dots beside FP panels of equal and different sizes at VLEN 512",
    include_in_pytest=True,
    unit_shard="h",
    required_cases=_DOT_FP_PANELS,
    # Match _conflicts and _panels. The cocotb makefile inserts the filter
    # unquoted in a shell assignment. required_cases checks the exact set.
    extra_env=(("COCOTB_TEST_FILTER", "_[cp][ao]n[a-z]+s$"),),
)
TEST_REGISTRY["vec_bf16_stream_short_v512"] = replace(
    TEST_REGISTRY["vec_bf16_stream_rolling_two_v512"],
    description="Two-lane BF16 reads at register boundaries at VLEN 512",
    include_in_pytest=True,
    unit_shard="h",
    required_cases=("score_stream",),
    extra_env=(
        *TEST_REGISTRY["vec_bf16_stream_rolling_two_v512"].extra_env,
        ("FROST_BF16_BOUNDARIES", "1"),
    ),
)

# The full power-of-two raw-DDR capacity matrix. Keep the historical 64 GiB
# entry above for existing callers; all entries use the same byte-level
# bridge test, including the last representable line and +4 GiB separation.
for _capacity_log2 in (30, 31, 32, 33, 34, 35, 37):
    # The SoC's PhysAddrBits, which also holds the Svpbmt alias of DDR.
    _physical_bits = 33 if _capacity_log2 == 31 else max(32, _capacity_log2 + 1)
    TEST_REGISTRY[f"line_port_axi_bridge_{1 << (_capacity_log2 - 30)}g"] = (
        CocotbRunConfig(
            python_test_module="cocotb_tests.cache.test_line_port_axi_bridge",
            hdl_toplevel_module="line_port_axi_bridge",
            description=f"{1 << (_capacity_log2 - 30)} GiB DDR AXI offset/address identity",
            verilator_extra_args=(
                "-GLINE_BYTES=64",
                f"-GADDR_WIDTH={_physical_bits}",
                f"-GAXI_ADDR_WIDTH={_capacity_log2}",
            ),
        )
    )

for _name, _size in (
    ("fetch_prefetch_physical_limit_carry", "2g"),
    ("fetch_prefetch_physical_limit_carry_4g", "4g"),
):
    _base_config = TEST_REGISTRY[f"pa_width_test_{_size}"]
    if _size == "2g":
        _base_config = replace(
            _base_config,
            verilator_extra_args=(
                *_base_config.verilator_extra_args,
                *_EXTERNAL_TAG_ARGS,
            ),
            extra_env=(*_base_config.extra_env, *_EXTERNAL_TAG_ENV),
        )
    TEST_REGISTRY[_name] = replace(
        _base_config,
        python_test_module="cocotb_tests.test_fetch_prefetch_physical_limit",
        required_cases=(_name,),
        app_name="fetch_prefetch_physical_limit_carry",
        description=(
            f"Bare prefetch and Sv39 demand across 4 GiB with {_size[0]} GiB DDR"
            + (" (requires DDR without an internal tag table)" if _size == "2g" else "")
        ),
        rerun_after_reset=False,
        extra_env=(
            *_base_config.extra_env,
            ("FROST_FULL_VISIBILITY", "1"),
            ("COCOTB_TEST_FILTER", f"{_name}$"),
        ),
    )

# Exercise BF16 with the shipped read-ahead, pairing, sum, early load
# and fast turnaround choices. Keep the explicit opt-out cases above.
TEST_REGISTRY["vec_bf16_vmu_default_v256"] = replace(
    TEST_REGISTRY["vec_bf16_vmu_v256"],
    verilator_extra_args=("--assert", "-GVLEN=256"),
    description="Default BF16 source reservations with full conversion and load readback",
)
TEST_REGISTRY["vec_bf16_dot_default_v256"] = replace(
    TEST_REGISTRY["vec_dot_fp_all"],
    verilator_extra_args=("--assert", "-GVLEN=256"),
    description="Default BF16 MAC, FP read-ahead and paired dot with and without flush",
    extra_env=(("FROST_TEST_BF16", "1"), ("COCOTB_TEST_FILTER", "three_options$")),
    required_cases=("three_options",),
    include_in_pytest=False,
    unit_shard=None,
)

# Keep the original profile and its test IDs intact. Repeat the same
# acceptance, memory ordering and retirement checks with BF16 enabled.
for _legacy in (
    "vec_fp_lane",
    "vec_fd_fma",
    "vec_fp_contexts",
    "vec_vrf",
    "vec_vrf_read_arbiter",
    *(
        f"{name}_v{width}"
        for name in (
            "vec_fp_exec",
            "vec_fp_exec_reg",
            "vec_fp_overlap",
            "vec_fp_overlap_reg",
            "vec_fp_vmu",
            "vec_engine_split",
            "vec_unit_memorder",
            "vec_fp_test",
            "vec_csr_order_test",
            "vec_alloc_fault_test",
            "vec_vstart_reload_test",
            "vec_vstart_irq_test",
            "vec_dot_fp",
            "vec_perf_bench_shapes",
        )
        for width in (256, 512)
    ),
):
    _base_config = TEST_REGISTRY[_legacy]
    TEST_REGISTRY[f"bf16_legacy_{_legacy}"] = replace(
        _base_config,
        verilator_extra_args=(*_base_config.verilator_extra_args, *_BF16_ARGS),
        description=f"{_base_config.description} with all BF16 instructions enabled",
        include_in_pytest=False,
    )

# Check the default and VCU118 instruction caches without instruction injection.
TEST_REGISTRY["rvfi_memory_l1i32"] = replace(
    TEST_REGISTRY["rvfi_memory"],
    description="RVFI CLINT aliases, 32 KiB L1I fetch, NC instruction patches and program buffer writes",
    verilator_extra_args=(
        *TEST_REGISTRY["rvfi_memory"].verilator_extra_args,
        "-GL1I_CACHE_BYTES=32768",
    ),
)

TEST_REGISTRY["presenter_mixed_page_word1"] = replace(
    TEST_REGISTRY["rvfi_memory"],
    python_test_module="cocotb_tests.test_presenter_mixed_page_word1",
    app_name="presenter_mixed_page_word1",
    description=(
        "Cross-tier Sv39 fetch, same-page loops and retirement on the RVFI memory fixture"
    ),
    rerun_after_reset=False,
)

TEST_REGISTRY["hart_mixed_page_word1"] = replace(
    TEST_REGISTRY["presenter_mixed_page_word1"],
    description="Cross-tier Sv39 fetch, same-page loops and retirement on the production hart",
    extra_env=(("FROST_COCOTB_MEM_CONFIG", "ddr"),),
    verilator_extra_args=(),
    nic_mac_clocks=False,
)

TEST_REGISTRY["split_fetch_stall_test"] = CocotbRunConfig(
    python_test_module="cocotb_tests.test_split_fetch_stall",
    hdl_toplevel_module="frost",
    app_name="split_fetch_stall_test",
    description="Full fetch queue at the end of a page that precedes a page in the other memory tier",
    extra_env=(("FROST_COCOTB_MEM_CONFIG", "ddr"),),
    rerun_after_reset=False,
    nic_mac_clocks=False,
)

# Independent CPU clocks use each program's checks and peripheral settings.
for _program, _period in (
    ("hello_world", 3000),
    ("nic_loopback", 1300),
    ("dma_torture", 7000),
):
    _base_config = TEST_REGISTRY[_program]
    TEST_REGISTRY[f"async_{_program}"] = replace(
        _base_config,
        description=f"Independent CPU clock: {_program}, {_period} ps period",
        extra_env=(
            *_base_config.extra_env,
            ("FROST_CPU_PERIOD_PS", str(_period)),
            ("FROST_CPU_PHASE_PS", "700"),
        ),
    )

# Select wide apertures explicitly for programs otherwise using the default.
for _program in ("dma_torture", "nic_loopback", "itlb_test"):
    for _capacity_log2 in (36, 37):
        _base_config = TEST_REGISTRY[_program]
        TEST_REGISTRY[f"{_program}_{1 << (_capacity_log2 - 30)}g"] = replace(
            _base_config,
            description=f"{_base_config.description} at {1 << (_capacity_log2 - 30)} GiB DDR",
            include_in_pytest=False,
            extra_env=(
                *_base_config.extra_env,
                ("EXTRA_CFLAGS", f"-DFROST_DDR_CAPACITY_LOG2_BYTES={_capacity_log2}"),
                *_EXTERNAL_TAG_ENV,
            ),
            verilator_extra_args=(
                *_base_config.verilator_extra_args,
                "-DFROST_WIDE_DDR_TEST",
                f"-DFROST_DDR_CAPACITY_LOG2_BYTES={_capacity_log2}",
                *_EXTERNAL_TAG_ARGS,
            ),
        )

# The memory-system programs with one register stage between the hart and the
# cluster memory (cpu_top MEMORY_LINK_STAGES). The entries above use no
# stages.
MEMORY_LINK_PROGRAMS = (
    "coremark",
    "csr_test",
    "ddr_bench",
    "dma_torture",
    "ddr_atomic_test",
    "ptw_coherence_test",
    "cached_store_burst_test",
    "ddr_mlp_test",
    "cbo_zero_test",
    "cbo_zero_pages",
    "full_line_test",
)
for _name in MEMORY_LINK_PROGRAMS:
    _base_config = TEST_REGISTRY[_name]
    TEST_REGISTRY[f"{_name}_link1"] = replace(
        _base_config,
        description=f"{_base_config.description}, with one register stage between the hart "
        "and the cluster memory",
        verilator_extra_args=(
            *_base_config.verilator_extra_args,
            "-GMEMORY_LINK_STAGES=1",
        ),
    )
for _name in (
    "coherence_cluster_misses",
    "coherence_cluster_vector_retry",
    "coherence_store_pressure",
    "coherence_line_client",
    "coherence_full_line_misses",
    "coherence_full_line_pressure",
):
    _base_config = TEST_REGISTRY[_name]
    _description = _base_config.description.removesuffix(
        _FULL_LINE_PRESSURE_DIRECT_LINK_SUFFIX
    )
    TEST_REGISTRY[f"{_name}_link1"] = replace(
        _base_config,
        description=f"{_description}, with one register stage between the L1D "
        "and the home",
        verilator_extra_args=(*_base_config.verilator_extra_args, "-GLINK_STAGES=1"),
    )

# CPU programs and the coherent control benches enable RTL assertions.
for _name, _config in tuple(TEST_REGISTRY.items()):
    if _config.hdl_toplevel_module == "frost" or _name in (
        "debug_module",
        "lq_l0_cache_8",
        "lq_l0_cache_128",
        "lq_l0_cache_256",
        "lq_l0_cache_256_pre_index",
        "lq_l0_cache_512",
        "lq_l0_cache_8_defer",
        "lq_l0_cache_128_defer",
        "lq_l0_cache_512_defer",
        "load_queue_l0_defer",
    ):
        if "--assert" not in _config.verilator_extra_args:
            TEST_REGISTRY[_name] = replace(
                _config,
                verilator_extra_args=(*_config.verilator_extra_args, "--assert"),
            )

# The RVY directed programs (sw/apps/rvy_directed): one lane for each program
# of tests/MANIFEST and each build profile, purecap on a build with
# FROST_RVY=1, rvy0 on a build without RVY, and hybridcap (purecap programs
# built for the hybrid design) and hybrid on the Zyhybrid build
# (FROST_RVY=1 and FROST_RVY_HYBRID=1). check_rvy_directed_profile compares
# each lane with the resolved hardware before compiling or running. Hybrid
# is the default. Use FROST_RVY=0 for rvy0 and explicit Verilator flags for
# purecap-only hardware. Each program prints one line per check and
# <<PASS>> or <<FAIL>>. Default builds compare each boot's UART output
# from its banner through the verdict drain and check it again after the
# remaining monitors finish. Builds with nonempty custom firmware flags use
# the program's verdict.
# FROST_EXPECTED_CONSOLE selects the ruled console when declared in
# tests/MANIFEST, otherwise expected/<profile>/<program>.console.
# sw/apps/rvy_directed/compare_console.py compares one captured UART
# transcript; the live lane checks UART output separately for each reset.
# The image supplies RVY LLVM through FROST_RVY_LLVM. Run each directed
# program by name with its matching profile. tests/test_rvy_directed.py
# keeps these lists equal to the manifest and checks expected/references.json.
RVY_DIRECTED_PROGRAMS: dict[str, tuple[str, ...]] = {
    "purecap": (
        "tests/purecap/asr.S",
        "tests/purecap/capatomic.S",
        "tests/purecap/capatomic_lowram.S",
        "tests/purecap/capmem.S",
        "tests/purecap/copypair.S",
        "tests/purecap/devcap.S",
        "tests/purecap/csrcap.S",
        "tests/purecap/stateen_tidc.S",
        "tests/purecap/jumps.S",
        "tests/purecap/pairsoak.S",
        "tests/purecap/pte.S",
        "tests/purecap/reset.S",
        "tests/purecap/rvc.S",
        "tests/purecap/traps.S",
        "tests/purecap/tvec.S",
        "tests/purecap/xepc.S",
        "tests/purecap/yaddr.S",
        "tests/purecap/ybounds.S",
        "tests/purecap/yhi.S",
        "tests/purecap/yinspect.S",
        "tests/purecap/ypermc.S",
        "tests/purecap/yseal.S",
        "tests/purecap/zylg.S",
        "tests/csr/csr_envcfg_y.S",
        "tests/csr/csr_medeleg.S",
        "tests/csr/csr_pmm.S",
        "tests/csr/csr_svyrg.S",
        "tests/purecap/svyrg_store.S",
        "tests/purecap/svyrg_order.S",
        "tests/purecap/svyrg_load.S",
        "tests/purecap/svyrg_base.S",
        "tests/purecap/tagrt.S",
        "tests/purecap/tagsoak.S",
        "tests/purecap/capsoak.S",
        "tests/purecap/capsoak_sv39.S",
        "tests/purecap/cbo.S",
        "tests/purecap/misaligned.S",
        "tests/vector/vec_unit_v128.S",
        "tests/vector/vec_unit.S",
        "tests/vector/vec_whole.S",
        "tests/vector/vec_stride.S",
        "tests/vector/vec_index.S",
        "tests/vector/vec_ff.S",
        "tests/vector/vec_seg.S",
        "tests/vector/vec_x0.S",
        "tests/vector/vec_tags.S",
        "tests/vector/vec_order.S",
        "tests/vector/vec_restart.S",
        "tests/vector/vec_sv39.S",
        "tests/vector/vec_sv39_va.S",
        "tests/vector/vec_u.S",
        "tests/vector/vec_device.S",
        "tests/vector/vec_prep.S",
        "tests/vector/vec_reuse.S",
        "tests/vector/vec_sweep.S",
        "tests/vector/vec_tile.S",
    ),
    "hybridcap": (
        "tests/purecap/asr.S",
        "tests/purecap/capatomic.S",
        "tests/purecap/capatomic_lowram.S",
        "tests/purecap/capmem.S",
        "tests/purecap/copypair.S",
        "tests/purecap/devcap.S",
        "tests/purecap/csrcap.S",
        "tests/purecap/stateen_tidc.S",
        "tests/purecap/jumps.S",
        "tests/purecap/pairsoak.S",
        "tests/purecap/pte.S",
        "tests/purecap/reset.S",
        "tests/purecap/rvc.S",
        "tests/purecap/traps.S",
        "tests/purecap/tvec.S",
        "tests/purecap/xepc.S",
        "tests/purecap/yaddr.S",
        "tests/purecap/ybounds.S",
        "tests/purecap/yhi.S",
        "tests/purecap/yinspect.S",
        "tests/purecap/ypermc.S",
        "tests/purecap/yseal.S",
        "tests/purecap/zylg.S",
        "tests/purecap/svyrg_store.S",
        "tests/purecap/svyrg_order.S",
        "tests/purecap/svyrg_load.S",
        "tests/purecap/svyrg_base.S",
        "tests/purecap/tagrt.S",
        "tests/purecap/tagsoak.S",
        "tests/purecap/capsoak.S",
        "tests/purecap/capsoak_sv39.S",
        "tests/purecap/cbo.S",
        "tests/purecap/misaligned.S",
        "tests/vector/vec_unit_v128.S",
        "tests/vector/vec_unit.S",
        "tests/vector/vec_whole.S",
        "tests/vector/vec_stride.S",
        "tests/vector/vec_index.S",
        "tests/vector/vec_ff.S",
        "tests/vector/vec_seg.S",
        "tests/vector/vec_x0.S",
        "tests/vector/vec_tags.S",
        "tests/vector/vec_order.S",
        "tests/vector/vec_restart.S",
        "tests/vector/vec_sv39.S",
        "tests/vector/vec_sv39_va.S",
        "tests/vector/vec_u.S",
        "tests/vector/vec_device.S",
        "tests/vector/vec_prep.S",
        "tests/vector/vec_reuse.S",
        "tests/vector/vec_sweep.S",
        "tests/vector/vec_tile.S",
    ),
    "hybrid": (
        "tests/hybrid/h_cap_traps.S",
        "tests/hybrid/h_capmode_auth.S",
        "tests/hybrid/h_copypair.S",
        "tests/hybrid/h_csr_xlen.S",
        "tests/hybrid/h_ddc_atomic.S",
        "tests/hybrid/h_ddc_cap.S",
        "tests/hybrid/h_ddc_csr.S",
        "tests/hybrid/h_ddc_fp.S",
        "tests/hybrid/h_ddc_inva.S",
        "tests/hybrid/h_ddc_int.S",
        "tests/hybrid/h_ddc_trap.S",
        "tests/hybrid/h_ddc_u.S",
        "tests/hybrid/h_fetch_int.S",
        "tests/hybrid/h_int_jumps.S",
        "tests/hybrid/h_int_rvy.S",
        "tests/hybrid/h_jalr_mode.S",
        "tests/hybrid/h_modesw.S",
        "tests/hybrid/h_modesw_pair.S",
        "tests/hybrid/h_pairsoak.S",
        "tests/hybrid/h_pm_ddc.S",
        "tests/hybrid/h_pm_end.S",
        "tests/hybrid/h_pm_modesw.S",
        "tests/hybrid/h_pte_int.S",
        "tests/hybrid/h_reset.S",
        "tests/hybrid/h_rvc_hints.S",
        "tests/hybrid/h_rvc_int.S",
        "tests/hybrid/h_rvc_zcd.S",
        "tests/hybrid/h_trap_mode.S",
        "tests/hybrid/h_trap_mode_s.S",
        "tests/hybrid/h_xepc_int.S",
        "tests/hybrid/h_y_off_rvc.S",
        "tests/hybrid/h_y_off_s.S",
        "tests/hybrid/h_y_off_u.S",
        "tests/hybrid/h_ymode.S",
        "tests/csr/csr_envcfg_y.S",
        "tests/csr/csr_medeleg.S",
        "tests/csr/csr_pmm.S",
        "tests/csr/csr_svyrg.S",
        "tests/hybrid/h_svyrg_int.S",
        "tests/vector/h_vec_ddc.S",
        "tests/vector/h_vec_misaligned.S",
        "tests/vector/h_vec_modesw.S",
        "tests/vector/h_vec_pm.S",
        "tests/vector/h_vec_pm_end.S",
        "tests/vector/h_vec_seg.S",
        "tests/vector/h_vec_tile.S",
    ),
    "rvy0": (
        "tests/csr/csr_envcfg_y.S",
        "tests/csr/csr_medeleg.S",
        "tests/csr/csr_pmm.S",
        "tests/csr/csr_svyrg.S",
    ),
}


# The tag round-trip programs move capability tags through main memory and
# back: every granule they check has been written back from the caches and
# refilled from DDR. Their lanes shrink the caches (4 KiB L1D, 16 KiB L2) so
# that the programs' regions, sized for these caches, run in simulation, and
# watch the tag controller (cocotb_tests/cache/tag_controller_watch.py): on
# the internal tag setup (FROST_RVY=1, the design's default) a run fails
# unless the controller fetched, wrote and (tagrt) folded tag lines. Run with
# FROST_RVY_EXTERNAL_TAGS=1 as well, the watch counts tagged beats at the DDR
# model instead. tagrt runs twice, with a reset between, and its second run
# checks that the reset cleared the tags the first left in memory.
RVY_DIRECTED_TAG_CACHES = ("-GL1_CACHE_BYTES=4096", "-GL2_CACHE_BYTES=16384")
# The internal tag table sits at the top of DDR, past the dense DDR model, so
# the tag lanes use the sparse model (FROST_WIDE_DDR_TEST), which holds any
# address, and the table's write-backs land in it.
RVY_DIRECTED_TAG_ARGS = (*RVY_DIRECTED_TAG_CACHES, "-DFROST_WIDE_DDR_TEST")
RVY_DIRECTED_TAG_LANES: dict[str, CocotbRunConfig] = {
    "tests/purecap/tagrt.S": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        rerun_after_reset=True,
        verilator_extra_args=RVY_DIRECTED_TAG_ARGS,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "3000000"),
            ("FROST_TAG_CONTROLLER_WATCH", "1"),
            ("FROST_TAG_CONTROLLER_MIN", "fetched=1,written=1,folded=1"),
            ("FROST_TAG_EXTERNAL_MIN", "tagged_writes=1,tagged_reads=1"),
        ),
    ),
    "tests/purecap/tagsoak.S": CocotbRunConfig(
        python_test_module="cocotb_tests.test_real_program",
        hdl_toplevel_module="frost",
        rerun_after_reset=False,
        verilator_extra_args=RVY_DIRECTED_TAG_ARGS,
        extra_env=(
            ("COCOTB_MAX_CYCLES", "4000000"),
            ("FROST_TAG_CONTROLLER_WATCH", "1"),
            ("FROST_TAG_CONTROLLER_MIN", "fetched=1,written=1"),
            ("FROST_TAG_EXTERNAL_MIN", "tagged_writes=1,tagged_reads=1"),
        ),
    ),
    # The random-access soaks run against a model in M-mode and under Sv39.
    # The small caches keep their DDR window's lines on the move. A run counts
    # only if tags went to memory and came back (a tag line was started and
    # then answered an access), and if a write-back held back a request for its
    # own line until memory answered the write: a request that passed it could
    # pair the line's old bytes with new tags.
    **{
        f"tests/purecap/{program}.S": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            rerun_after_reset=False,
            verilator_extra_args=RVY_DIRECTED_TAG_ARGS,
            extra_env=(
                ("COCOTB_MAX_CYCLES", "3000000"),
                ("FROST_TAG_CONTROLLER_WATCH", "1"),
                ("FROST_TAG_CONTROLLER_MIN", "new_clear=1,cache_hit=1,held_wb=1"),
                ("FROST_TAG_EXTERNAL_MIN", "tagged_writes=1,tagged_reads=1"),
            ),
        )
        for program in ("capsoak", "capsoak_sv39")
    },
}


def rvy_directed_lane(profile: str, source: str) -> str:
    """Return the lane of a directed program: purecap is the unnamed profile."""
    program = Path(source).stem
    if profile == "purecap":
        return f"rvy_directed_{program}"
    return f"rvy_directed_{profile}_{program}"


def rvy_directed_vector_args(source: str) -> tuple[str, ...]:
    """Return the design parameters of a vector program's lane.

    The programs of tests/vector run on a design with the vector unit, at VLEN
    256 or, for a program whose name ends in _v128, 128.
    """
    path = Path(source)
    if path.parent.name != "vector":
        return ()
    vlen = 128 if path.stem.endswith("_v128") else 256
    return ("-GVECTOR=1", f"-GVLEN={vlen}", "-GVECTOR_ADVERTISE=1")


# vec_sweep takes about a million cycles, above the bench's default limit.
RVY_DIRECTED_VECTOR_ENV = (("COCOTB_MAX_CYCLES", "2000000"),)


RVY_DIRECTED_HARDWARE_PROFILE: dict[str, str] = {
    "rvy0": "rvy0",
    "purecap": "purecap",
    "hybrid": "hybrid",
    "hybridcap": "hybrid",
}

# Only the RVY define spellings and plain flags used by this repository's
# workflows, Makefiles and docs are accepted on directed lanes. Every other
# token (including expansions, file options, includes and undefines) is
# refused before building.
RVY_DIRECTED_ALLOWED_RVY_TOKENS: frozenset[str] = frozenset(
    {
        "+define+FROST_RVY=1",
        "-DFROST_RVY=1",
        "+define+FROST_RVY_HYBRID=1",
        "-DFROST_RVY_HYBRID=1",
        "+define+FROST_RVY_EXTERNAL_TAGS=0",
        "+define+FROST_RVY_EXTERNAL_TAGS=1",
        "-DFROST_RVY_EXTERNAL_TAGS=0",
        "-DFROST_RVY_EXTERNAL_TAGS=1",
    }
)
RVY_DIRECTED_ALLOWED_FLAGS: frozenset[str] = frozenset(
    {
        "--assert",
        "--timing",
        "--no-public-flat-rw",
        "-fico-change-detect",
        "-fno-split",
        "-Wno-UNOPTFLAT",
        "-Wno-MODDUP",
        "-Wno-UNOPTTHREADS",
        "-Wno-fatal",
    }
)
RVY_DIRECTED_CHECKED_ARG_ENV_VARS: tuple[str, ...] = (
    "FROST_VERILATOR_EXTRA_ARGS",
    "EXTRA_ARGS",
    "COMPILE_ARGS",
    "SIM_ARGS",
    "PLUSARGS",
    "COCOTB_PLUSARGS",
    "BUILD_ARGS",
    "FROST_DDR_TIMING_ARGS",
    "FROST_DDR_PROFILE_ARGS",
)
RVY_DIRECTED_MAKE_OVERRIDE_VARS: tuple[str, ...] = (
    "MAKEFLAGS",
    "MFLAGS",
    "GNUMAKEFLAGS",
    "MAKEOVERRIDES",
)
RVY_DIRECTED_FORBIDDEN_ENV_VARS: tuple[str, ...] = (
    "FROST_CPU_CONFIG",
    "FROST_PURECAP",
    "MAKEFILES",
    "PROFILE",
    "TEST",
    "ARCH",
    "ABI",
    "PDEF",
    "ASFLAGS",
    "CFLAGS",
    "LDFLAGS",
    "MEM_CONFIG",
)
_RVY_DIRECTED_PLUSDEFINE_RE = re.compile(
    r"^\+define\+[A-Za-z_][A-Za-z0-9_]*(?:=[^+\s]*)?$"
)
_RVY_DIRECTED_DDEFINE_RE = re.compile(r"^-D[A-Za-z_][A-Za-z0-9_]*(?:=.*)?$")
_RVY_DIRECTED_PARAM_RE = re.compile(
    r"^-G[A-Za-z_][A-Za-z0-9_]*=(?:(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_]+|[0-9a-zA-Z_]+)$"
)
# Accept --threads followed by a positive decimal count written with digits 0 through 9.
_RVY_DIRECTED_THREADS_RE = re.compile(r"[0-9]+")


def _validate_rvy_directed_args(
    source_name: str, raw_args: str | Iterable[str]
) -> list[str]:
    """Validate simulator arguments for a directed lane using the repo tokenizer."""
    if isinstance(raw_args, str):
        if "$" in raw_args or "`" in raw_args:
            raise ValueError(
                f"{source_name}: shell/Make expansion is refused on RVY directed lanes; "
                "pass explicit +define+, -D or -G arguments in FROST_VERILATOR_EXTRA_ARGS"
            )
        tokens = tokenize_zvvm_args(raw_args)
    else:
        tokens = list(raw_args)
        for token in tokens:
            if "$" in token or "`" in token:
                raise ValueError(
                    f"{source_name}: expansion character in '{token}' is refused; "
                    "pass explicit +define+, -D or -G arguments in FROST_VERILATOR_EXTRA_ARGS"
                )
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if "FROST_CPU_CONFIG" in token:
            raise ValueError(
                f"{source_name}: macro FROST_CPU_CONFIG ('{token}') is refused on RVY "
                "directed lanes; remove it and pass explicit defines in "
                "FROST_VERILATOR_EXTRA_ARGS"
            )
        if token == "--threads":
            if (
                i + 1 >= len(tokens)
                or not _RVY_DIRECTED_THREADS_RE.fullmatch(tokens[i + 1])
                or int(tokens[i + 1]) <= 0
            ):
                raise ValueError(
                    f"{source_name}: Accept --threads followed by a positive decimal "
                    "count written with digits 0 through 9."
                )
            i += 2
            continue
        if _RVY_DIRECTED_PLUSDEFINE_RE.match(token) or _RVY_DIRECTED_DDEFINE_RE.match(
            token
        ):
            if "FROST_RVY" in token:
                if source_name != "FROST_VERILATOR_EXTRA_ARGS":
                    raise ValueError(
                        f"{source_name}: '{token}' is refused on RVY directed lanes; "
                        "pass RVY defines in FROST_VERILATOR_EXTRA_ARGS instead"
                    )
                if token not in RVY_DIRECTED_ALLOWED_RVY_TOKENS:
                    raise ValueError(
                        f"{source_name}: unsupported FROST_RVY option '{token}'; "
                        "use +define+FROST_RVY=1, +define+FROST_RVY_HYBRID=1 or "
                        "+define+FROST_RVY_EXTERNAL_TAGS=0|1 (or -D equivalents)"
                    )
            i += 1
            continue
        if _RVY_DIRECTED_PARAM_RE.match(token) or token in RVY_DIRECTED_ALLOWED_FLAGS:
            i += 1
            continue
        raise ValueError(
            f"{source_name}: unsupported option '{token}' for RVY directed lane; "
            "use only +define+, -D, -G or documented flags in FROST_VERILATOR_EXTRA_ARGS"
        )
    return tokens


def _check_rvy_directed_env(env: Mapping[str, str]) -> None:
    """Refuse header, Make and Makefile-profile indirections on directed lanes."""
    for name in RVY_DIRECTED_FORBIDDEN_ENV_VARS:
        if env.get(name, "").strip():
            if name == "FROST_CPU_CONFIG":
                raise ValueError(
                    f"{name}: refused on RVY directed lanes; remove it and pass "
                    "explicit defines in FROST_VERILATOR_EXTRA_ARGS"
                )
            raise ValueError(
                f"{name}: refused on RVY directed lanes; select the matching "
                "registered rvy_directed_* lane instead"
            )
    for name in RVY_DIRECTED_MAKE_OVERRIDE_VARS:
        value = env.get(name, "")
        if any(ch in value for ch in ("=", "$", "`")):
            raise ValueError(
                f"{name}: variable assignments and expansions are refused on RVY "
                "directed lanes; select the registered lane and pass explicit "
                "FROST_VERILATOR_EXTRA_ARGS instead"
            )
    for name in RVY_DIRECTED_CHECKED_ARG_ENV_VARS:
        raw = env.get(name, "")
        if raw.strip():
            _validate_rvy_directed_args(name, raw)


def rvy_directed_design_profile(
    verilator_args: str | Iterable[str], env: Mapping[str, str] | None = None
) -> str:
    """Return the hardware profile for a directed lane, refusing unsafe inputs."""
    if env is not None:
        _check_rvy_directed_env(env)
    tokens = _validate_rvy_directed_args("FROST_VERILATOR_EXTRA_ARGS", verilator_args)
    return rvy_design_profile(tokens)


def check_rvy_directed_profile(
    program_profile: str,
    verilator_args: str | Iterable[str],
    env: Mapping[str, str] | None = None,
) -> str:
    """Require a directed program profile to match the simulated hardware build."""
    expected_hw = RVY_DIRECTED_HARDWARE_PROFILE.get(program_profile)
    if expected_hw is None:
        raise ValueError(
            f"unknown RVY directed program profile '{program_profile}'; "
            f"expected one of {', '.join(RVY_DIRECTED_HARDWARE_PROFILE)}"
        )
    actual_hw = rvy_directed_design_profile(verilator_args, env=env)
    if actual_hw != expected_hw:
        raise ValueError(
            f"RVY directed profile '{program_profile}' requires hardware build "
            f"'{expected_hw}', got '{actual_hw}'"
        )
    return actual_hw


# Ruled consoles declared by CONSOLE / CONSOLE=<profiles> in
# sw/apps/rvy_directed/tests/MANIFEST. Loading the test registry no longer
# reads the directed program suite; tests/test_rvy_directed.py checks equality
# with MANIFEST.
RVY_DIRECTED_RULED_CONSOLES: dict[str, frozenset[str]] = {
    "tests/csr/csr_pmm.S": frozenset({"hybrid", "rvy0"}),
    "tests/hybrid/h_pm_ddc.S": frozenset({"hybrid"}),
    "tests/hybrid/h_pm_end.S": frozenset({"hybrid"}),
    "tests/hybrid/h_pm_modesw.S": frozenset({"hybrid"}),
    "tests/purecap/capatomic_lowram.S": frozenset({"hybridcap", "purecap"}),
    "tests/purecap/devcap.S": frozenset({"hybridcap", "purecap"}),
    "tests/vector/h_vec_misaligned.S": frozenset({"hybrid"}),
    "tests/vector/h_vec_pm.S": frozenset({"hybrid"}),
    "tests/vector/h_vec_pm_end.S": frozenset({"hybrid"}),
    "tests/vector/h_vec_seg.S": frozenset({"hybrid"}),
    "tests/vector/vec_seg.S": frozenset({"hybridcap", "purecap"}),
}


def rvy_directed_ruled_console(source: str, profile: str | None = None) -> str | None:
    """Return FROST's ruled console path declared in MANIFEST, if any.

    A RULED program whose ruling declares CONSOLE (or CONSOLE=<profiles>) in
    sw/apps/rvy_directed/tests/MANIFEST requires expected/ruled/<program>.console.
    This returns that path from RVY_DIRECTED_RULED_CONSOLES without checking
    the filesystem or falling back to None when the file is missing on disk.
    """
    profiles = RVY_DIRECTED_RULED_CONSOLES.get(source)
    if not profiles:
        return None
    if profile is not None and profile not in profiles:
        return None
    return f"sw/apps/rvy_directed/expected/ruled/{Path(source).stem}.console"


_SIM_INFO_LINE_RE = re.compile(r"^\s*[\d.]+\s*(?:fs|ps|ns|us|ms|s)\s+INFO\s+")


def _strip_accepted_transcript(output: str, expected: list[str]) -> str:
    """Remove exact occurrences of an accepted console transcript, keeping any tail.

    Interleaved simulator INFO lines are kept in place so stray verdicts in
    them remain visible without breaking recognition of a ruled transcript.
    """
    lines = output.splitlines(keepends=True)
    kept: list[str] = []
    span = len(expected)
    i = 0
    while i < len(lines):
        first_ok = (
            (
                lines[i].startswith(expected[0])
                if span == 1
                else lines[i].rstrip("\r\n") == expected[0]
            )
            if span
            else False
        )
        if first_ok:
            interleaved: list[str] = []
            j = i + 1
            matched = True
            for k in range(1, span):
                while j < len(lines) and _SIM_INFO_LINE_RE.match(lines[j]):
                    interleaved.append(lines[j])
                    j += 1
                if j >= len(lines):
                    matched = False
                    break
                if k < span - 1:
                    if lines[j].rstrip("\r\n") != expected[k]:
                        matched = False
                        break
                elif not lines[j].startswith(expected[-1]):
                    matched = False
                    break
                j += 1
            if matched:
                tail = lines[j - 1][len(expected[-1]) :]
                kept.extend(interleaved)
                if tail:
                    kept.append(tail)
                i = j
                continue
        kept.append(lines[i])
        i += 1
    return "".join(kept)


def rvy_directed_expected_console(profile: str, source: str) -> str:
    """Return the console path a directed lane checks on every boot."""
    ruled = rvy_directed_ruled_console(source, profile)
    if ruled is not None:
        return ruled
    return f"sw/apps/rvy_directed/expected/{profile}/{Path(source).stem}.console"


for _profile, _sources in RVY_DIRECTED_PROGRAMS.items():
    for _source in _sources:
        _tag_lane = RVY_DIRECTED_TAG_LANES.get(_source)
        _expected_console = rvy_directed_expected_console(_profile, _source)
        TEST_REGISTRY[rvy_directed_lane(_profile, _source)] = CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="rvy_directed",
            description=(
                f"RVY directed program {Path(_source).stem}, {_profile} build "
                f"profile ({_source})"
            ),
            include_in_pytest=False,
            nic_mac_clocks=False,
            rerun_after_reset=True
            if _tag_lane is None
            else _tag_lane.rerun_after_reset,
            verilator_extra_args=rvy_directed_vector_args(_source)
            if _tag_lane is None
            else _tag_lane.verilator_extra_args,
            extra_env=(
                ("RVY_DIRECTED_TEST", _source),
                ("RVY_DIRECTED_PROFILE", _profile),
                ("FROST_EXPECTED_CONSOLE", _expected_console),
                *(() if _tag_lane is None else _tag_lane.extra_env),
                *(RVY_DIRECTED_VECTOR_ENV if rvy_directed_vector_args(_source) else ()),
                # The refusal must come from the data MMU's S1 cache, and
                # nothing may leave the core (mmu/cap_device_watch.py).
                *(
                    (("FROST_CAP_DEVICE_WATCH", "1"),)
                    if Path(_source).stem == "devcap"
                    else ()
                ),
            ),
            hybrid_incompatible_reason=(
                HYBRID_INCOMPATIBLE_PURECAP_DIRECTED
                if _profile == "purecap"
                else (HYBRID_INCOMPATIBLE_RVY0_DIRECTED if _profile == "rvy0" else "")
            ),
        )

# Registry entries that build an app and are collected by pytest. The unit
# benches have no app_name and are excluded. Entries with the same Verilator
# arguments are collected together, in registry order, so that a pytest run
# builds each configuration once.
REAL_PROGRAM_TESTS = sorted(
    (
        name
        for name, config in TEST_REGISTRY.items()
        if config.app_name is not None and config.include_in_pytest
    ),
    key=lambda name: TEST_REGISTRY[name].verilator_extra_args,
)
REAL_PROGRAM_TEST_PARAMS = [
    pytest.param(
        name,
        id=name,
        marks=[
            pytest.mark.cocotb_real_program,
            *([pytest.mark.coremark_pro] if name in COREMARK_PRO_TESTS else []),
        ],
    )
    for name in REAL_PROGRAM_TESTS
]

UNIT_TESTS = [
    name
    for name, config in TEST_REGISTRY.items()
    if config.app_name is None and config.include_in_pytest
]
# CI runs the unit benches in jobs A through J.
# A registry entry can select a job with unit_shard. The sets below assign
# B through I for other benches, and the remaining benches run in A. The fast
# shard check uses fixtures/ci_unit_budgets.json to keep each plan below 288
# minutes, including setup and uploads.
UNIT_TESTS_IN_JOB_B = frozenset(
    {
        "coherence_cbo_mgmt_misses",
        "coherence_cbo_zero_misses",
        "coherence_cluster_misses",
        "coherence_full_line_misses",
        "coherence_full_line_pressure",
        "coherence_stale_line",
        "coherence_stale_line_pressure",
        "coherence_store_pressure",
        "coherent_cpu_local_contention",
        "cpu_top_custom_map",
        "directed_traps",
        "mops",
        "vec_engine_v128",
        "vec_engine_v256",
        "vec_fp_exec_reg_v512",
        "vec_fp_exec_v512",
        "vec_fp_overlap_v512",
        "vec_integer_exec_v128",
        "vec_integer_exec_v256",
        "vec_integer_exec_v512",
        "x3_ddr_init_shallow",
    }
)
UNIT_TESTS_IN_JOB_C = frozenset(
    {
        "aplic_msi_32",
        "coherence_cluster_stress_wide",
        "coherence_readers",
        "coherent_cpu_faults",
        "cpu_top_writethrough_custom_map",
        "fp_engine_equiv",
        "frost_reset_release_vcu118",
        "load_queue_axi_errors",
        "platform_asic_bram",
        "platform_no_cached_tier",
        "tomasulo_wrapper_split_rs",
        "vec_fp_exec_v256",
        "vec_fp_vmu_v512",
        "vec_unit_memorder_v512",
        "vec_unit_offhead_v512",
    }
)
UNIT_TESTS_IN_JOB_D = frozenset(
    {
        "axi_behavioral_memory_wide",
        "axi_checker",
        "axi_coherent_bridge_32",
        "branch_jump_unit",
        "branch_resolution",
        "cdc_reset_pair",
        "coherence_cbo_mgmt_fast_tag",
        "coherence_cbo_mgmt_links",
        "coherence_cbo_zero_links",
        "coherence_cluster_fast_tag",
        "coherence_home_array_reset_long_write_fast",
        "coherence_l1d",
        "coherence_l1d_zero_two_set",
        "coherence_l1d_zero_two_set_store",
        "coherence_prefetch_equal",
        "coherent_axi_ingress",
        "cpu_cdb_progress",
        "ddr_dma_reset_link",
        "debug_fetch_barrier",
        "dmmu",
        "early_misprediction_recovery",
        "fetch_provider_uncached",
        "fp_shim",
        "frost_cache",
        "frost_cache_concurrency",
        "frost_cache_dma",
        "imem_predecode_capacity",
        "imsic_default",
        "l2tlb",
        "line_port_arbiter_fixed",
        "line_port_axi_bridge_4g",
        "load_queue_probe_launch",
        "lq_l0_cache_128",
        "lq_l0_cache_8_defer",
        "nic_byte_unpack",
        "nic_pause_rx_wire",
        "nic_top_rx_fifo",
        "packed_tag_uram_15_groups4",
        "platform_dma_reset",
        "platform_ext_ddr_reset",
        "ptw_errors",
        "register_alias_table",
        "reorder_buffer_sfence",
        "rs_issue2_selector",
        "sram_macros_data_memory",
        "vcu118_sgmii_link",
        "vec_crypto_exec_reg_v256",
        "vec_crypto_exec_v128",
        "vec_engine_split_v256",
        "vec_f2f_f32_f16",
        "vec_f2f_f32_f64",
        "vec_f2f_f64_f32",
        "vec_f2i_f16_i32",
        "vec_f2i_f16_i8",
        "vec_fd_fma",
        "vec_fma64",
        "vec_fp_overlap_reg_v512",
        "vec_head_controls_v128",
        "vec_head_mmu_v128",
        "vec_head_mmu_v512",
        "vec_i2f_i16_f32",
        "vec_i2f_i32_f64",
        "vec_mul_lane",
        "vec_sha2_group",
        "vec_vrf_3w",
    }
)
UNIT_TESTS_IN_JOB_E = frozenset(
    {
        "coherence_cluster_misses_link1",
        "coherence_cluster_stress_direct_mapped",
        "coherence_full_line_misses_link1",
        "coherence_home_array",
        "data_mem_request_router_axi",
        "ddr_dma_reset_stopped",
        "debug_conformance",
        "fence_i_pair_drain",
        "fence_pair_drain",
        "frost_cache_concurrency_16x4",
        "frost_cache_dma_16x4",
        "nic_pause_gmii",
        "perf_held_jalr_link",
        "perf_vector_and_store_accounting",
        "platform_ext_ddr_reset_async",
        "soc_axil_async_7000",
        "tomasulo_b2b_wakeup_fp_cooldown_short",
        "tomasulo_b2b_wakeup_fp_store_scope",
        "tomasulo_cl_product_wakeup",
        "tomasulo_coherence_l0_256",
        "tomasulo_wrapper_probe_launch",
        "x3_ddr_init_two_beats",
    }
)
UNIT_TESTS_IN_JOB_F = frozenset(
    {
        "aplic",
        "aplic_msi_locked",
        "axi_cdc_256",
        "axi_mux",
        "axil_reg_bridge",
        "cached_tier_adapter",
        "cached_tier_adapter_split",
        "cdb_arbiter",
        "cdc_mailbox",
        "coherence_array_reset_bram_fast",
        "coherence_array_reset_uram_fast",
        "coherence_endpoints",
        "coherence_endpoints_local_wide",
        "coherence_endpoints_wide",
        "coherence_home_array_bram",
        "coherence_home_array_reset_uram_fast",
        "coherence_home_completions",
        "coherence_store_buffer",
        "coherence_stream_dirty",
        "coherent_axi_ingress_64",
        "coherent_cut",
        "cpu_top_strict_map",
        "decoded_bundle_queue_depth2",
        "decoded_bundle_queue_split_stall_depth2",
        "dispatch",
        "fetch_parcel_queue",
        "fetch_provider",
        "fetch_provider_direct",
        "frost_cache_errors",
        "fu_cdb_adapter_payload_no_refill",
        "hang_triage",
        "imem_predecode_fast_replica",
        "imem_predecode_line",
        "int_alu_shim_shift_hint",
        "int_muldiv_shim_direct",
        "int_muldiv_shim_full_width",
        "l2_stream_prefetcher",
        "line_port_axi_bridge",
        "line_port_axi_bridge_128g",
        "line_port_axi_bridge_2g",
        "load_queue",
        "load_queue_no_prepare_busy",
        "load_queue_writethrough",
        "lq_l0_cache_512",
        "lq_l0_cache_512_defer",
        "ma_engine",
        "memory_error_unit",
        "nic_engine",
        "nic_reset",
        "nic_rx_engine",
        "nic_tx_engine",
        "perf_csr_half",
        "reorder_buffer",
        "reservation_station",
        "rvc_decompressor",
        "soc_axil_no_cached_tier",
        "sram_macros_l2_data",
        "sram_macros_l2_tags",
        "tage_predictor",
        "test_memerr_decerr_rd_preserved_retry",
        "tomasulo_coherence",
        "tomasulo_perf_counters",
        "vcu118_ddr_init_reset",
        "vec_clmul_lane",
        "vec_crypto_exec_reg_v128",
        "vec_crypto_exec_v512",
        "vec_engine_split_v512",
        "vec_f2i_f32_i32",
        "vec_f2i_f32_i64",
        "vec_f2i_f64_i64",
        "vec_fdivsqrt16",
        "vec_fdivsqrt64",
        "vec_fma16",
        "vec_fp_contexts",
        "vec_fp_estimate16",
        "vec_fp_estimate32",
        "vec_fp_exec_reg_v128",
        "vec_fp_exec_reg_v256",
        "vec_fp_overlap_reg_v128",
        "vec_fp_overlap_v128",
        "vec_fp_overlap_v256",
        "vec_fp_vmu_v128",
        "vec_fp_vmu_v256",
        "vec_head_mmu_v256",
        "vec_i2f_i32_f16",
        "vec_i2f_i64_f64",
        "vec_int_lane",
        "vec_mask_unit",
        "vec_ordered_add64",
        "vec_unit_memorder_v128",
        "vec_unit_memorder_v256",
        "vec_unit_offhead_v128",
        "vec_unit_offhead_v256",
        "vec_vmu_v128",
        "vec_vmu_v256",
        "vec_vrf",
        "vec_xbar",
        "x3_frost_reset",
        "x3_frost_reset_div4",
    }
)
UNIT_TESTS_IN_JOB_G = frozenset(
    {
        "aplic_imsic_h2",
        "async_fifo",
        "axil_register_slice",
        "cdc_reset_pair_waves",
        "coherence_array_nru_hit_port",
        "coherence_array_reset_bram_sweep",
        "coherence_cluster_completion_reserve",
        "coherence_cluster_fill_cycle_2",
        "coherence_cluster_stream",
        "coherence_home_array_reset_bram_sweep",
        "coherence_home_array_reset_uram_sweep",
        "coherence_home_completions_fast_tag",
        "coherence_home_equal",
        "coherence_home_progress",
        "coherence_home_progress_full",
        "coherence_home_service_counters",
        "coherence_l1d_grant_pressure",
        "coherence_l1d_stream_1",
        "coherence_l1d_stream_3",
        "coherence_l1d_stream_4",
        "coherence_local_atomics_8",
        "coherence_prefetch",
        "coherence_prefetch_contention",
        "coherent_stream_order",
        "cpu_axi_master",
        "cpu_top_early_jal_ras_flush",
        "data_mem_response_mux",
        "data_mem_response_mux_xilinx",
        "debug_slice_writer",
        "dtm_core",
        "fetch_provider_direct128",
        "fetch_provider_errors",
        "fp_fma_pipe_equiv",
        "frost_cache_concurrency_reorder",
        "frost_cache_concurrency_ways1",
        "frost_cache_dma_prefetch",
        "frost_cache_dma_reorder",
        "frost_cache_dma_ways1",
        "frost_cache_hierarchy_errors",
        "frost_cache_l2_lines",
        "frost_cache_l2_lines_fast",
        "frost_cache_l2_lines_reorder",
        "frost_cache_reorder",
        "frost_cache_ways1",
        "frost_cache_wide_addr",
        "frost_cluster_memory",
        "fu_cdb_adapter",
        "hitpath_probe_order",
        "id_stage",
        "if_fetch_provider",
        "if_fetch_provider_direct",
        "if_stage",
        "imsic",
        "int_muldiv_shim",
        "int_muldiv_shim_direct_full_width",
        "ittage_predictor",
        "l2_slots_4x2",
        "line_port_arbiter_reorder",
        "line_port_axi_bridge_16g",
        "load_queue_l0_defer",
        "load_queue_sq_forward",
        "low_bram_fetch_presenter",
        "lq_l0_cache_128_defer",
        "lq_l0_cache_8",
        "nic_mac_gmii",
        "nic_top",
        "nic_top_64g",
        "nic_top_unrelated_clocks",
        "ooo_pipeline_control",
        "ooo_register_files",
        "perf_counter_aggregator",
        "platform_dma_reset_async",
        "pmu_accounting",
        "ptw_walk_cache",
        "soc_ext_plugins",
        "sram_macros_imem_cold",
        "sram_macros_l1d_tags",
        "sram_macros_l1d_tags_clear",
        "sram_macros_l1i_data",
        "sram_macros_nic_fifo",
        "store_wbuf",
        "tage_history",
        "tomasulo_b2b_wakeup",
        "x3_ddr_init",
        "x3_frost_reset_div2",
        "x3_frost_reset_div3",
    }
)
UNIT_TESTS_IN_JOB_H = frozenset(
    {
        "aplic_512_harts",
        "aplic_default",
        "aplic_direct_msi",
        "aplic_imsic_h1",
        "aplic_imsic_h4",
        "axi_behavioral_memory_dense",
        "axi_register_slice",
        "backing_btb_four_way",
        "cdc_gray_count",
        "coherence_array_reset_uram_sweep",
        "coherence_dma_ingress",
        "coherence_endpoints_local",
        "coherence_endpoints_single",
        "coherence_home_array_packed",
        "coherence_home_array_reset_long_write_sweep",
        "coherence_line_client_link1",
        "coherence_read_stream",
        "coherent_axi_ingress_8",
        "coherent_stream_order_probe_launch",
        "cpu_writethrough_adapter",
        "dc_fifo",
        "debug_module",
        "decoded_bundle_queue",
        "decoded_bundle_queue_split_stall",
        "divider",
        "fp_div_equiv",
        "frontend_validity_tracker",
        "hitpath_probe_order_probe_launch",
        "immu",
        "imsic_predecode_alignment",
        "l2_stream_prefetcher_8",
        "l2_stream_prefetcher_if",
        "line_port_axi_bridge_1g",
        "line_port_axi_bridge_32g",
        "line_port_axi_bridge_8g",
        "line_port_axi_bridge_wide",
        "lq_l0_cache_256",
        "misprediction_flush_controller",
        "nic_mac_cdc",
        "nic_rx_preamble_er",
        "packed_tag_uram_13",
        "packed_tag_uram_13_clear",
        "packed_tag_uram_22",
        "pd_stage",
        "platform_ext_ddr_reset_link",
        "reservation_station_fp",
        "rob_link_value_ram",
        "rob_link_value_ram_onehot",
        "rs_issue2_shamt",
        "rvfi_no_cached_tier",
        "rvfi_recorder",
        "sfence_operand_store",
        "soc_ext_axil_bram",
        "sram_macros_btb_payload",
        "sram_macros_imem_lanes",
        "timer_compare_steps_3",
        "vcu118_ddr_init",
        "vcu118_phy_mdio",
        "vec_f2f_f16_f32",
        "vec_f2i_f64_i32",
        "vec_fdivsqrt32",
        "vec_fp_estimate64",
        "vec_fp_lane",
        "vec_fp_misc16",
        "vec_fp_misc64",
        "vec_fp_overlap_reg_v256",
        "vec_ghash_group",
        "vec_head_controls_v256",
        "vec_head_controls_v512",
        "vec_hold_rows",
        "vec_i2f_i8_f16",
        "vec_operand_widths",
        "vec_ordered_add32",
        "vec_page_reuse",
        "vec_red_unit",
        "vec_source_eew",
        "vec_vmt",
        "vec_vmu_v512",
        "vec_vrf_read_arbiter",
        "vec_vtype_tracker",
        "vec_xbar_512",
        "walk_request_select",
    }
)
UNIT_TESTS_IN_JOB_I = frozenset(
    {
        "coherence_cluster_fill_cycle_4",
        "coherence_cluster_fill_cycle_8",
        "coherence_cluster_lr_credit",
        "coherence_cluster_stress",
        "coherence_full_line_pressure_link1",
        "coherence_home",
        "coherence_home_fast_tag",
        "coherence_home_rowread",
        "coherence_prefetch_contention_off",
        "coherence_stale_line_prefetch_l2",
        "coherence_store_pressure_link1",
        "coherent_cut_fabric",
        "frost_cache_concurrency_equal_lines",
        "frost_cache_concurrency_prefetch",
        "frost_cache_dma_equal_lines",
        "frost_cache_equal_lines",
        "frost_cache_l1i32",
        "frost_cache_l1i64",
        "frost_cache_l2_lines_16x4",
        "imsic_limits",
        "nic_rx_fifo_limit",
        "nic_top_gmii_diag",
        "soc_axil",
        "soc_vcu118",
        "tomasulo_wrapper_axi",
        "tomasulo_wrapper_no_perf",
        "tomasulo_wrapper_shared_link",
        "vec_engine_split_v128",
    }
)
UNIT_TEST_PARAMS = [
    pytest.param(
        name,
        id=name,
        marks=[
            pytest.mark.cocotb_unit,
            getattr(pytest.mark, f"cocotb_unit_{shard}")
            if (shard := TEST_REGISTRY[name].unit_shard) is not None
            else pytest.mark.cocotb_unit_b
            if name in UNIT_TESTS_IN_JOB_B
            else pytest.mark.cocotb_unit_c
            if name in UNIT_TESTS_IN_JOB_C
            else pytest.mark.cocotb_unit_d
            if name in UNIT_TESTS_IN_JOB_D
            else pytest.mark.cocotb_unit_e
            if name in UNIT_TESTS_IN_JOB_E
            else pytest.mark.cocotb_unit_f
            if name in UNIT_TESTS_IN_JOB_F
            else pytest.mark.cocotb_unit_g
            if name in UNIT_TESTS_IN_JOB_G
            else pytest.mark.cocotb_unit_h
            if name in UNIT_TESTS_IN_JOB_H
            else pytest.mark.cocotb_unit_i
            if name in UNIT_TESTS_IN_JOB_I
            else pytest.mark.cocotb_unit_a,
        ],
    )
    for name in UNIT_TESTS
]

# Real-program tests that do not run in the ddr memory tier
# (FROST_COCOTB_MEM_CONFIG=ddr):
#   - *_fetch_fuzz: a different -G build (FETCH_VALID_FUZZ=1), orthogonal to tier.
#   - ddr_*: already DDR-focused (execute-from-DDR, SMC, cached-region writes at
#     CACHED_BASE). A whole-program DDR relocation would be redundant or would
#     clobber their fixed-address writes, so they run in the bram-tier job only.
#   - rvfi_memory*, the mixed-page programs and split_fetch_stall_test already
#     select their memory tier.
#   - vec_string_*: the string correctness shards run once in the bram tier.
#   - device_shield_test: the driver starts in BRAM during the L2 reset sweep
#     to exercise a stalled device store.
#   - ecc_scrub_test: the patterned line must be at CACHED_BASE, with the
#     program in BRAM, so the write-error plusarg counts only its writebacks.
#   - fencei_jit_bench: the BRAM driver already executes its generated code
#     in cached DDR; moving the driver does not add an invalidation case.
#   - cache_counters_openocd, hw_debug_check_openocd: their program runs from
#     low BRAM in either tier, so a ddr-tier run would repeat the bram-tier one.
#   - coremark_ddr_stack and coremark_sv39 force DDR on the BRAM axis.
#   - vec_perf_bench, FP shapes and vec_util_matrix force cached DDR. Select once.
#   - vec_arch_test uses a fixed BRAM signature and cached DDR operands.
#   - The two packed dot programs select cached DDR and BRAM respectively.
#   - zfh_test checks register operations, which do not depend on the tier.
DDR_TIER_EXCLUDE = {
    name
    for name in REAL_PROGRAM_TESTS
    if name.endswith("_fetch_fuzz")
    or name.startswith(("ddr_", "rvfi_memory"))
    or name == "vec_util_matrix"
    or name.startswith(("vec_perf_bench_", "vec_arch_test_"))
    or name.startswith("vec_string_")
    or name
    in {
        "coremark_ddr_stack",
        "coremark_sv39",
        "ecc_scrub_test",
        "cache_counters_openocd",
        "device_shield_test",
        "fencei_jit_bench",
        "hart_mixed_page_word1",
        "hw_debug_check_openocd",
        "presenter_mixed_page_word1",
        "split_fetch_stall_test",
        "vec_dot4_v256",
        "vec_dot4_disabled_v256",
        "zfh_test",
    }
}


# =============================================================================
# CocotbRunner Class
# =============================================================================

PROGRAM_MEMORY_FILENAMES = ("sw.mem", "sw64.mem", "sw_ddr.mem")
# Boot stages a lane may put in the bench's SPI flash (FROST_SPI_FLASH_STAGES)
# with their partition names in fpga/flash/make_flash_image.py, and the packed
# image's name in the tests directory.
SPI_FLASH_PROGRAM_STAGES = {"fsbl": "FSBL"}
SPI_FLASH_IMAGE_FILENAME = "spi_flash.bin"

# The instruction memory's block-RAM images, which an app build writes with
# GENERATE_IMEM_INIT=1 (sw/common/common.mk). Simulations of the ASIC flow's
# SRAM macros start the instruction memory's macros with them.
IMEM_BANK_IMAGE_FILENAMES = tuple(
    f"sw_imem_{parity}_{bank}.mem"
    for parity in ("even", "odd")
    for bank in ("cold", "frontend_hot", "sideband", "compressed")
)


def program_memory_filenames() -> tuple[str, ...]:
    """Return the app images a run links into tests/.

    A run whose environment sets GENERATE_IMEM_INIT=1 also links the
    instruction memory's block-RAM images.
    """
    if os.environ.get("GENERATE_IMEM_INIT") == "1":
        return PROGRAM_MEMORY_FILENAMES + IMEM_BANK_IMAGE_FILENAMES
    return PROGRAM_MEMORY_FILENAMES


class SelectionError(ValueError):
    """A requested cocotb selection conflicts with a registry requirement."""


def _end_anchored_testcase(testcase: str) -> str:
    """Apply a suffix anchor to every alternative in a test-name regex."""
    try:
        verbose = bool(re.compile(testcase).flags & re.VERBOSE)
    except re.error as error:
        raise SelectionError(f"invalid --testcase regex: {error}") from error
    if "|" not in testcase and not verbose:
        return f"{testcase}$"

    # Global flags must stay outside the group. Python allows regex comments
    # before them, plus whitespace and line comments in verbose mode.
    prologue = r"\(\?[aiLmsux]+\)|\(\?#(?:\\.|[^\\)])*\)"
    separator = ""
    if verbose:
        prologue += r"|[ \t\n\r\f\v]|#[^\n]*"
        separator = "\n"
    prefix = re.match(f"(?:{prologue})*", testcase, re.DOTALL)
    assert prefix is not None
    # In verbose mode the newlines end any trailing line comments.
    return f"{prefix.group()}{separator}(?:{testcase[prefix.end() :]}{separator})$"


def check_registry_selection(
    extra_env: tuple[tuple[str, str], ...],
    *,
    seed_sweep: bool = False,
    testcase: str | None = None,
) -> str | None:
    """Reject conflicts and return the filter for an explicit testcase."""
    testcase_filter = _end_anchored_testcase(testcase) if testcase else None
    for key, pinned in extra_env:
        if key == "COCOTB_RANDOM_SEED":
            if seed_sweep:
                raise SelectionError(
                    f"--seed-sweep is unavailable with fixed {key}={pinned}"
                )
            requested = os.environ.get(key)
        elif key == "COCOTB_TEST_FILTER":
            if testcase and pinned == f"{testcase}$":
                # Preserve the registry's spelling for an exact selection of
                # its pin, including pins that already group alternatives.
                testcase_filter = pinned
            requested = (
                testcase_filter if testcase_filter is not None else os.environ.get(key)
            )
        else:
            continue
        if requested is not None and requested != pinned:
            raise SelectionError(
                f"requested {key}={requested!r} conflicts with registry value {pinned!r}"
            )
    return testcase_filter


def run_in_process_group(
    command: list[str], *, env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run command in its own process group and kill the whole group on timeout.

    subprocess.run(timeout=...) kills only its direct child, so a timed-out
    bash or make would leave the simulator it started running. Raises
    subprocess.TimeoutExpired after the group is killed.
    """
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(env),
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _program_memory_target(program_memory_file: str, filename: str) -> str:
    """Return the sibling app image used for a tests-directory symlink."""
    return str(Path(program_memory_file).with_name(filename))


OPENOCD_CASES = {
    "debug_openocd_test": ("test_debug_openocd", "test_debug_gdb"),
    "cache_counters_openocd": ("test_cache_counters_openocd",),
    "hw_debug_check_openocd": ("test_hw_debug_check_openocd",),
}


def check_simulation_report(
    path: Path,
    required: tuple[str, ...] = (),
    *test_filters: str | None,
    optional: tuple[str, ...] = (),
) -> None:
    """Require executed selections and account for every required function."""
    check_cocotb_report(path, *test_filters, required=required, optional=optional)


def misa_expectations(arguments: str) -> dict[str, str]:
    """Derive the planner and runner's misa checks from the final -G overrides."""
    parameters = {"VECTOR": 0, "VECTOR_ADVERTISE": 0, "PERF_COUNTERS": 0}
    for argument in tokenize_zvvm_args(arguments):
        name, value = verilator_parameter(argument)
        if name in parameters:
            parameters[name] = CocotbRunner._uint32_parameter(value)
    if parameters["VECTOR_ADVERTISE"] and not parameters["VECTOR"]:
        raise ValueError("VECTOR_ADVERTISE=1 requires VECTOR=1")
    return {
        "FROST_EXPECT_MISA_V": str(int(bool(parameters["VECTOR_ADVERTISE"]))),
        "FROST_EXPECT_MISA_X": str(int(bool(parameters["PERF_COUNTERS"]))),
    }


class CocotbRunner:
    """Run one cocotb simulation, managing its app build, environment, and images."""

    def __init__(
        self,
        python_test_module: str,
        hdl_toplevel_module: str,
        app_name: str | None = None,
        verilator_extra_args: tuple[str, ...] = (),
        extra_env: tuple[tuple[str, str], ...] = (),
        *,
        testcase: str | None = None,
    ) -> None:
        """Initialize the runner and apply the registry environment overrides.

        Args:
            python_test_module: Module holding the cocotb tests
                (e.g. "cocotb_tests.test_directed_traps").
            hdl_toplevel_module: Top-level HDL module name (e.g. "cpu_tb").
            app_name: Application to compile and load (e.g. "hello_world").
            verilator_extra_args: Extra Verilator args for this build.
            extra_env: (key, value) pairs written into os.environ.
            testcase: Explicit test regex, anchored at the end for this run.
        """
        self.required_cases: tuple[str, ...] = ()
        self.python_test_module = python_test_module
        self.hdl_toplevel_module = hdl_toplevel_module
        self.app_name = app_name
        self.verilator_extra_args = verilator_extra_args
        # Apply overrides to both the app build and simulation.
        testcase_filter = check_registry_selection(extra_env, testcase=testcase)
        self._requested_test_filter = testcase_filter
        if testcase_filter is not None:
            extra_env = (*extra_env, ("COCOTB_TEST_FILTER", testcase_filter))
        self.extra_env = extra_env
        # Restore overrides after each run so they cannot leak between tests.
        self._environment_before_overrides = {
            key: os.environ.get(key) for key, _ in extra_env
        }
        for key, value in extra_env:
            os.environ[key] = value
        # Drawn settings go first, so a pin later in the arguments still wins.
        if hdl_toplevel_module in ("frost", "axi_behavioral_memory"):
            self.verilator_extra_args = (
                *self._drawn_ddr_model_args(),
                *verilator_extra_args,
            )
        # Seed workers share fixed app images. The IRQ program instead builds
        # per-worker images because its limits depend on the DDR draw.
        self.skip_app_compile = False
        self.test_directory = Path(__file__).parent.resolve()
        self._app_snapshot_dir: Path | None = None
        self.repository_root_directory = self.test_directory.parent
        # Memory tier for app builds; the ddr CI job selects cached DDR.
        self.mem_config = os.environ.get("FROST_COCOTB_MEM_CONFIG", "bram")
        # Names the run's coverage file; callers that know the test name set it.
        self.coverage_label = app_name or hdl_toplevel_module
        # The registry test, when the runner was made for one.
        self.test_name: str | None = None
        self.rerun_after_reset: bool = True
        self.nic_mac_clocks: bool = True
        self._selected_native_binary: Path | None = None

    @property
    def work_directory(self) -> Path:
        """Return the isolated parallel worker directory when set, else test_directory."""
        work_dir_env = os.environ.get("FROST_COCOTB_WORK_DIR", "").strip()
        return Path(work_dir_env).resolve() if work_dir_env else self.test_directory

    @classmethod
    def from_config(
        cls, config: CocotbRunConfig, *, testcase: str | None = None
    ) -> "CocotbRunner":
        """Create a runner with optional explicit testcase selection."""
        extra_env = config.extra_env
        if not config.rerun_after_reset:
            extra_env = (*extra_env, ("COCOTB_NUM_RUNS", "1"))
        if not config.nic_mac_clocks and "FROST_NIC_MAC_CLOCKS" not in os.environ:
            extra_env = (*extra_env, ("FROST_NIC_MAC_CLOCKS", "0"))
        runner = cls(
            python_test_module=config.python_test_module,
            hdl_toplevel_module=config.hdl_toplevel_module,
            app_name=config.app_name,
            verilator_extra_args=config.verilator_extra_args,
            extra_env=extra_env,
            testcase=testcase,
        )
        runner.required_cases = config.required_cases
        runner.rerun_after_reset = config.rerun_after_reset
        runner.nic_mac_clocks = config.nic_mac_clocks
        return runner

    @classmethod
    def for_test(cls, test_name: str, *, testcase: str | None = None) -> "CocotbRunner":
        """Create the runner of a registry test.

        Its coverage file takes the test's name, and an application's also its
        memory tier.
        """
        runner = cls.from_config(TEST_REGISTRY[test_name], testcase=testcase)
        runner.test_name = test_name
        runner.coverage_label = (
            f"{test_name}_{runner.mem_config}" if runner.app_name else test_name
        )
        return runner

    def _drawn_ddr_model_args(self) -> tuple[str, ...]:
        """Return -G arguments for the DDR model timing that the seed draws."""
        seed = os.environ.get(DDR_MODEL_SEED_VARIABLE, "").strip()
        if not seed:
            return ()
        pinned = parameter_overrides(self.verilator_extra_args)
        pinned |= parameter_overrides(
            os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "").split()
        )
        pinned |= {name for name in MAKEFILE_BUILD_VARIABLES if name in os.environ}
        if self.hdl_toplevel_module == "axi_behavioral_memory":
            pinned |= {
                name
                for name in ddr_timing.DEFAULTS
                if name.removeprefix("DDR_MODEL_") in pinned
            }
        drawn = {
            name: value
            for name, value in ddr_model_timing(seed).items()
            if name not in pinned
        }
        settings = ", ".join(f"{name}={value}" for name, value in drawn.items())
        print(
            f"DDR model timing from {DDR_MODEL_SEED_VARIABLE}={seed}: "
            f"{settings or 'none drawn; the test pins every setting'}",
            flush=True,
        )
        return tuple(f"-G{name}={value}" for name, value in drawn.items())

    def _raw_arguments(self) -> str:
        arguments = " ".join(
            (
                *self.verilator_extra_args,
                os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
            )
        ).strip()
        # Validate the original spellings before Verilator expands a bare
        # definition or applies last-definition-wins semantics.
        tokens = tokenize_zvvm_args(arguments)
        for name in (
            "FROST_VEC_FP_ROLLING",
            "FROST_DOT_FP_PAIR",
            "FROST_VEC_FAST_TURN",
            "FROST_VEC_EARLY_LOAD",
            "FROST_VEC_STRIDE_SPAN",
            "FROST_VEC_SUM_UNIT",
        ):
            values = [os.environ[name]] if name in os.environ else []
            for arg in tokens:
                if arg.startswith("+define+"):
                    definitions = arg[8:].split("+")
                elif arg.startswith(("-D", "--D")):
                    definitions = [arg.removeprefix("--D").removeprefix("-D")]
                else:
                    continue
                for define in definitions:
                    key, _, value = define.partition("=")
                    if key == name:
                        values.append(value)
            if values:
                if len(set(values)) != 1 or values[0] not in ("0", "1"):
                    raise ValueError(
                        f"{name} requires one consistent explicit 0 or 1, got {values}"
                    )
                if name in os.environ and len(values) == 1:
                    arguments = f"{arguments} -D{name}={values[0]}".strip()
        zvvm_explicit = parse_zvvm_switches(os.environ, arguments)
        zvvm_in_args = parse_zvvm_switches({}, arguments)
        for name, value in zvvm_explicit.items():
            if name in os.environ and name not in zvvm_in_args:
                arguments = f"{arguments} -D{name}={value}".strip()
        if self.app_name == "rvy_directed":
            _validate_rvy_directed_args("FROST_VERILATOR_EXTRA_ARGS", arguments)
        return resolve_rvy_args(arguments, os.environ)

    def _zvvm_profile(self) -> ZvvmProfile:
        """Resolve the effective Zvvm Profile once from runner, env, and raw args."""
        arguments = self._raw_arguments()
        fixture_env = dict(self.extra_env)
        unit_width = fixture_env.get(
            "FROST_TEST_VLEN", os.environ.get("FROST_TEST_VLEN")
        )
        vector, vlen, _ = simulator_parameters(
            arguments,
            vector=self.hdl_toplevel_module.startswith("vec_")
            or self.hdl_toplevel_module == "x3_frost",
            vlen=uint32_parameter(unit_width) if unit_width is not None else None,
        )
        if self.app_name == "vec_vsetvl_test":
            cflags = fixture_env.get("EXTRA_CFLAGS", os.environ.get("EXTRA_CFLAGS", ""))
            for flag in reversed(shlex.split(cflags)):
                if flag.startswith("-DVEC_VLEN="):
                    width = uint32_parameter(flag.partition("=")[2])
                    if width != vlen:
                        raise ValueError(
                            f"VLEN={vlen} conflicts with the firmware width VLEN={width}"
                        )
                    break
        return ZvvmProfile.from_runner(
            os.environ, arguments, vector=bool(vector), vlen=vlen
        )

    @cached_property
    def _ddr_profile(self) -> ddr_timing.Profile:
        env = dict(os.environ, FROST_VERILATOR_EXTRA_ARGS=self._raw_arguments())
        profile = ddr_timing.Profile.resolve(env, self.hdl_toplevel_module)
        print(f"Effective DDR profile: {profile.metadata()}", flush=True)
        return profile

    def native_ddr_plusargs(self) -> tuple[str, ...]:
        """Use the same DDR profile for startup planning and execution."""
        return tuple(ddr_runtime_plusargs(self._ddr_profile))

    def _verilator_extra_args_string(self) -> str:
        """Canonicalize numeric pins for Make while preserving other tokens."""
        arguments = self._raw_arguments()
        if self.app_name == "rvy_directed":
            rvy_directed_design_profile(arguments, env=os.environ)
        numeric = {"VECTOR", "VLEN", "VECTOR_ADVERTISE", "PERF_COUNTERS"}
        if self.app_name == "uart_echo":
            numeric.update(("CLK_FREQ_HZ", "SIM_TIMER_SPEEDUP"))
        if self.hdl_toplevel_module == "coherence_cluster_test_harness":
            numeric.add("L1D_STORE_RECORDS")
        timing = (
            self._ddr_profile.timing
            if self.hdl_toplevel_module in ddr_timing.TOPS
            else {}
        )
        keep = []
        timing_pins = set()
        store_records = None
        for argument, start, end in verilator_argument_spans(arguments):
            name, value = verilator_parameter(argument)
            if name in numeric:
                number = self._uint32_parameter(value)
                keep.append(f"-G{name}={number}")
                if name == "L1D_STORE_RECORDS":
                    store_records = number
            elif name in timing and argument.startswith("-G"):
                if "=" in argument:
                    timing_pins.add(name)
            else:
                keep.append(arguments[start:end])
        if store_records not in (None, 2, 4, 8):
            raise ValueError(
                f"L1D_STORE_RECORDS must be 2, 4 or 8, got {store_records}"
            )
        keep.extend(
            f"-G{name}={value}" for name, value in timing.items() if name in timing_pins
        )
        return " ".join(keep)

    def _verilator_build_signature(self) -> str:
        """Identify the build inputs and the artifact scope of a local Vtop."""
        env = dict(
            os.environ, FROST_VERILATOR_EXTRA_ARGS=self._verilator_extra_args_string()
        )
        config = settings(self.hdl_toplevel_module, env)
        if env.get("FROST_SIM_MODELS") == "1":
            config["FROST_SIM_SCOPE"] = env["FROST_SIM_SCOPE"]
        return " ".join(f"{key}={value}" for key, value in sorted(config.items()))

    def _effective_rvy_profile(self) -> str:
        """Return the RVY hardware profile, using strict parsing for directed lanes."""
        if self.app_name == "rvy_directed":
            return rvy_directed_design_profile(self._raw_arguments(), env=os.environ)
        return rvy_design_profile(self._raw_arguments().split())

    def _purecap_app_build(self) -> bool:
        """Use integer startup on hybrid unless the program requests purecap."""
        profile = self._effective_rvy_profile()
        # The directed suite owns its assembler ABI and entry sequence.
        if self.app_name == "rvy_directed":
            return False
        value = os.environ.get("FROST_PURECAP", "").strip()
        if value not in ("", "0", "1"):
            raise ValueError("FROST_PURECAP must be 0 or 1")
        if value == "1" and profile == "rvy0":
            raise ValueError("FROST_PURECAP=1 needs RVY hardware")
        return value == "1" or (not value and profile == "purecap")

    def _hybrid_app_build(self) -> bool:
        """Return whether the lane's design is the Zyhybrid one (rvy_design_profile).

        Its purecap program enters capability pointer mode first
        (FROST_PURECAP_HYBRID=1).
        """
        return self._effective_rvy_profile() == "hybrid"

    def _resolve_rvy_directed_console(
        self, hw_profile: str, *, announce: bool = True
    ) -> str | None:
        """Validate and return the lane's expected console, or None for custom flags."""
        extra_env = dict(self.extra_env)
        program_profile = extra_env.get(
            "RVY_DIRECTED_PROFILE", os.environ.get("RVY_DIRECTED_PROFILE", "")
        )
        source = extra_env.get(
            "RVY_DIRECTED_TEST", os.environ.get("RVY_DIRECTED_TEST", "")
        )
        ruled_console = rvy_directed_ruled_console(source, program_profile)
        if ruled_console is not None:
            ruled_path = self.repository_root_directory / ruled_console
            if not ruled_path.is_file():
                raise ValueError(f"missing required ruled console {ruled_console}")
        custom = [
            name
            for name in ("RVY_DIRECTED_ASFLAGS", "EXTRA_CFLAGS")
            if os.environ.get(name, "").strip()
        ]
        if custom:
            if announce:
                print(
                    f"rvy_directed: custom build flags ({', '.join(custom)}); "
                    f"running {source} ({program_profile}) without FROST_EXPECTED_CONSOLE",
                    flush=True,
                )
            return None
        suite = self.repository_root_directory / "sw/apps/rvy_directed"
        sys.path.insert(0, str(suite))
        try:
            import validate_references  # type: ignore[import-not-found]

            return str(
                validate_references.validate_record(
                    suite,
                    program_profile,
                    source,
                    expected_hw_profile=hw_profile,
                    expected_console_path=extra_env.get("FROST_EXPECTED_CONSOLE"),
                )
            )
        finally:
            sys.path.pop(0)

    def _check_rvy_directed_build(self) -> None:
        """Reject a directed program run against the wrong hardware or reference."""
        if self.app_name != "rvy_directed":
            return
        program_profile = dict(self.extra_env).get(
            "RVY_DIRECTED_PROFILE", os.environ.get("RVY_DIRECTED_PROFILE", "")
        )
        hw_profile = check_rvy_directed_profile(
            program_profile, self._raw_arguments(), env=os.environ
        )
        self._resolve_rvy_directed_console(hw_profile, announce=False)

    def _compile_app(self) -> bool:
        """Compile the app; return True on success or when no app is configured."""
        if not self.app_name:
            return True
        self._check_rvy_directed_build()
        purecap = self._purecap_app_build()
        if purecap:
            print(f"FROST_PURECAP=1: building {self.app_name} as RVY purecap code")

        apps_dir = self.repository_root_directory / "sw" / "apps"
        sys.path.insert(0, str(apps_dir))
        previous_cflags = os.environ.get("EXTRA_CFLAGS")
        memory_keys = {
            "DDR_MODEL_BYTES": "DDR_MODEL_BYTES",
            "MEM_SIZE_BYTES": "SIM_MEM_SIZE_BYTES",
            "ENABLE_CACHED_TIER": "ENABLE_CACHED_TIER",
        }
        try:
            from compile_app import compile_app

            # Registry and user -G arguments override Makefile defaults and
            # environment variables. Link against the same backing as the RTL.
            memory = simulation_rvy_settings(self._raw_arguments(), os.environ)
            sparse = False
            capacity_bits = 30
            for argument in self._verilator_extra_args_string().split():
                name, _, value = argument.removeprefix("-G").partition("=")
                if argument.startswith("-G") and name in memory_keys:
                    memory[memory_keys[name]] = self._uint32_parameter(value)
                if name in ("-DFROST_WIDE_DDR_TEST", "+define+FROST_WIDE_DDR_TEST"):
                    sparse = True
                if name in (
                    "-DFROST_DDR_CAPACITY_LOG2_BYTES",
                    "+define+FROST_DDR_CAPACITY_LOG2_BYTES",
                ):
                    capacity_bits = self._uint32_parameter(value)
            if sparse:
                memory["sparse_capacity_bits"] = capacity_bits

            if self.app_name in {"vec_smoke", "vec_state_test"}:
                os.environ["EXTRA_CFLAGS"] = (
                    f"{previous_cflags or ''} -DVEC_ADVERTISE={self._expected_misa_v()}"
                ).strip()
            if self.app_name == "sstvala_fault_test":
                # Match tests/Makefile, including the last -G override. The
                # fault being tested must never select its own expectations.
                default = "0" if os.environ.get("ENABLE_CACHED_TIER") == "0" else "1"
                engine = os.environ.get("MISALIGNED_HW", default)
                for arg in self._verilator_extra_args_string().split():
                    if arg.startswith("-GMISALIGNED_HW="):
                        engine = arg.split("=", 1)[1]
                os.environ["EXTRA_CFLAGS"] = (
                    f"{previous_cflags or ''} -DEXPECT_MISALIGNED_HW={int(engine, 0)}"
                ).strip()
            elif self.app_name == "uart_echo":
                os.environ["EXTRA_CFLAGS"] = (
                    f"{previous_cflags or ''} -DUART_ECHO_RX_WAIT_TICKS={self._uart_echo_rx_wait_ticks()}ull"
                ).strip()
            if self.app_name == "irq_take_latency":
                response = self._irq_ddr_response_cycles()
                flags = self._irq_cflags_without_overrides(previous_cflags or "")
                flags.extend(
                    (
                        f"-DIRQ_DDR_RESPONSE_CYCLES={response}",
                        f"-DIRQ_IFILL_RESPONSE_CYCLES={response if self.mem_config == 'ddr' else 80}",
                    )
                )
                # Explicit limit overrides remain available for manual runs.
                definitions = {
                    argument.removeprefix("-D").partition("=")[0]
                    for argument in flags
                    if argument.startswith("-D")
                }
                definitions.update(
                    flags[index + 1].partition("=")[0]
                    for index, argument in enumerate(flags[:-1])
                    if argument == "-D"
                )
                if "STREAM_LIMIT_CYCLES" not in definitions:
                    timing = self._irq_ddr_parameters()
                    budget = irq_stream_limit(
                        timing["DDR_MODEL_LATENCY"],
                        timing["DDR_MODEL_LATENCY_JITTER"],
                        timing["DDR_MODEL_REORDER"],
                        self.mem_config,
                    )
                    flags.append(f"-DSTREAM_LIMIT_CYCLES={budget}")
                os.environ["EXTRA_CFLAGS"] = shlex.join(flags)
            zvvm_profile = self._zvvm_profile()
            check_zvvm_app_profile(self.app_name, zvvm_profile)
            if self.app_name == "opensbi_smoke":
                zvvm_profile = zvvm_profile.for_opensbi(bool(self._expected_misa_v()))
            caller_cflags = self._environment_before_overrides.get("EXTRA_CFLAGS")
            if caller_cflags is not None:
                sync_zvvm_cflags(zvvm_profile, caller_cflags, emit=False)
            zvvm_cflags = sync_zvvm_cflags(
                zvvm_profile,
                os.environ.get("EXTRA_CFLAGS"),
                emit=self.app_name in ZVVM_STATE_APPS,
            )
            if zvvm_cflags is not None:
                os.environ["EXTRA_CFLAGS"] = zvvm_cflags
            matrix_switches = None
            if self.app_name in {"linux_boot", "opensbi_smoke"}:
                matrix_switches = dict(
                    definition.split("=") for definition in zvvm_profile.defines
                )
            return compile_app(
                self.app_name,
                verbose=True,
                mem_config=self.mem_config,
                clean_first=True,
                simulation_memory=memory,
                opensbi_vector=self.app_name == "opensbi_smoke"
                and bool(self._expected_misa_v()),
                matrix_switches=matrix_switches,
                purecap=purecap,
                hybrid=purecap and self._hybrid_app_build(),
            )
        finally:
            if previous_cflags is None:
                os.environ.pop("EXTRA_CFLAGS", None)
            else:
                os.environ["EXTRA_CFLAGS"] = previous_cflags
            sys.path.pop(0)

    _uint32_parameter = staticmethod(uint32_parameter)

    @staticmethod
    def _irq_cflags_without_overrides(cflags: str) -> list[str]:
        """Replace runner-owned macros once, preserving other compiler arguments."""
        reserved = {"IRQ_DDR_RESPONSE_CYCLES", "IRQ_IFILL_RESPONSE_CYCLES"}
        arguments = iter(shlex.split(cflags))
        kept: list[str] = []
        for argument in arguments:
            if argument == "-D":
                definition = next(arguments, "")
                if definition.partition("=")[0] not in reserved:
                    kept.extend((argument, definition))
            elif not (
                argument.startswith("-D") and argument[2:].partition("=")[0] in reserved
            ):
                kept.append(argument)
        return kept

    def _irq_ddr_parameters(self) -> dict[str, int]:
        """Use the same effective settings as the simulator and calibration trace."""
        return self._ddr_profile.timing

    def _uart_echo_rx_wait_ticks(self) -> int:
        """Convert 32 UART bit times to SoC timer ticks."""
        parameters = {"CLK_FREQ_HZ": 322_265_625, "SIM_TIMER_SPEEDUP": 1}
        for argument in self._verilator_extra_args_string().split():
            name, _, value = argument.removeprefix("-G").partition("=")
            if argument.startswith("-G") and name in parameters:
                parameters[name] = self._uint32_parameter(value)
        timer_step = parameters["SIM_TIMER_SPEEDUP"]
        if not timer_step:
            raise ValueError("uart_echo requires an advancing SoC timer")
        # The UART runs on clk_div4. The break probe uses just over 25 bit times.
        bit_cycles = max(1, parameters["CLK_FREQ_HZ"] // 4 // 115_200)
        return 32 * bit_cycles * 4 * timer_step

    def _irq_ddr_response_cycles(self) -> int:
        """Maximum draw in the calibrated IRQ budget, before queueing and service."""
        return ddr_timing.max_delay(self._irq_ddr_parameters())

    def _expected_misa_v(self) -> int:
        """Return misa.V from the frost build parameters, including external overrides."""
        return int(misa_expectations(self._raw_arguments())["FROST_EXPECT_MISA_V"])

    def _compile_app_isolated(self) -> bool:
        """Serialize app compilation per app directory and snapshot outputs into work_directory."""
        if not self.app_name:
            return True
        app_dir_name = app_build_directory_name(self.app_name)
        lock_root_env = os.environ.get("FROST_COCOTB_LOCK_DIR", "").strip()
        lock_root = (
            Path(lock_root_env).resolve()
            if lock_root_env
            else self.work_directory / ".locks"
        )
        lock_root.mkdir(parents=True, exist_ok=True)
        lock_path = lock_root / f"app-{app_dir_name}.lock"
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                if not self._compile_app():
                    return False
                src_dir = self.repository_root_directory / "sw" / "apps" / app_dir_name
                dst_dir = self.work_directory / "apps" / app_dir_name
                if dst_dir.exists():
                    shutil.rmtree(dst_dir)
                dst_dir.mkdir(parents=True, exist_ok=True)
                for entry in src_dir.iterdir():
                    # No build or simulation reads the documentation.
                    if entry.is_file() and entry.suffix != ".md":
                        shutil.copy2(entry, dst_dir / entry.name)
                self._app_snapshot_dir = dst_dir
                return True
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _prepare_spi_flash(self) -> bool:
        """Build and pack a boot lane's SPI flash image; True when none is needed.

        FROST_SPI_FLASH_STAGES names the boot stages the flash holds (fsbl is
        the one that is a program of this tree). Each is built like the lane's
        own program, integer or purecap, and fpga/flash/make_flash_image.py
        packs them into tests/spi_flash.bin, which the bench's flash model
        serves; a partition of a stage that is not named stays erased. FROST_SPI_FLASH_IMAGE names a ready image instead.
        """
        stages = os.environ.get("FROST_SPI_FLASH_STAGES", "").split()
        if not stages or os.environ.get("FROST_SPI_FLASH_IMAGE"):
            return True
        unknown = sorted(set(stages) - set(SPI_FLASH_PROGRAM_STAGES))
        if unknown:
            print(
                f"Error: FROST_SPI_FLASH_STAGES names {', '.join(unknown)}; "
                f"known stages: {', '.join(SPI_FLASH_PROGRAM_STAGES)}",
                file=sys.stderr,
            )
            return False
        purecap = self._purecap_app_build()
        apps_dir = self.repository_root_directory / "sw" / "apps"
        sys.path.insert(0, str(apps_dir))
        try:
            from compile_app import compile_app

            for stage in stages:
                if not compile_app(
                    stage,
                    verbose=True,
                    mem_config="bram",
                    clean_first=True,
                    simulation_memory=simulation_rvy_settings(
                        self._raw_arguments(), os.environ
                    ),
                    purecap=purecap,
                    hybrid=purecap and self._hybrid_app_build(),
                ):
                    return False
        finally:
            sys.path.pop(0)
        # The packer's own partition table, headers and checks, for the named
        # stages only: it otherwise wants all four boot stages, and the others
        # (OpenSBI, the device tree, U-Boot) are not programs of this lane.
        # Their partitions stay erased.
        flash_tools = self.repository_root_directory / "fpga" / "flash"
        sys.path.insert(0, str(flash_tools))
        try:
            import make_flash_image as packer  # type: ignore[import-not-found]
        finally:
            sys.path.pop(0)
        partition_names = {SPI_FLASH_PROGRAM_STAGES[stage] for stage in stages}
        all_partitions = packer.PARTITIONS
        packer.PARTITIONS = [
            part for part in all_partitions if part["name"] in partition_names
        ]
        try:
            packer.build_flash_image(
                self.repository_root_directory,
                self.test_directory / SPI_FLASH_IMAGE_FILENAME,
                {
                    SPI_FLASH_PROGRAM_STAGES[stage]: apps_dir / stage / "sw.bin"
                    for stage in stages
                },
            )
        except (ValueError, OSError) as error:
            print(f"Error: SPI flash image: {error}", file=sys.stderr)
            return False
        finally:
            packer.PARTITIONS = all_partitions
        return True

    def _get_program_memory_file(self) -> str | None:
        """Return the sw.mem path for the current app, or None without an app."""
        if not self.app_name:
            return None
        if self._app_snapshot_dir is not None:
            return f"apps/{self._app_snapshot_dir.name}/sw.mem"
        app_dir_name = app_build_directory_name(self.app_name)
        return f"../sw/apps/{app_dir_name}/sw.mem"

    @staticmethod
    def _ensure_symlink(link: Path, target: str) -> None:
        """Point link at an existing target without replacing a correct symlink.

        Parallel seed workers share these links. Replacing one could leave a sibling's
        $readmemh without a file; accept a creation race if both targets match.
        A dangling link makes $readmemh fail quietly and memory read as zeros.
        Resolve relative targets from the directory containing the link.
        """
        if not (link.parent / target).exists():
            raise FileNotFoundError(
                f"program memory image '{target}' does not exist; "
                "the app build should have produced it"
            )
        try:
            if link.is_symlink() and os.readlink(link) == target:
                return
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(target)
        except FileExistsError:
            if not (link.is_symlink() and os.readlink(link) == target):
                raise

    def setup_environment(self) -> dict[str, str]:
        """Return a copy of os.environ with the simulation settings applied."""
        environment_variables = os.environ.copy()
        if self.hdl_toplevel_module == "frost":
            environment_variables.update(misa_expectations(self._raw_arguments()))

        # The purecap build needs longer to print the 190 Sstvala results.
        # Both UART runners honor an explicit limit for either executable.
        if self.app_name == "sstvala_test" and self._purecap_app_build():
            environment_variables.setdefault("COCOTB_MAX_CYCLES", "1000000")

        seed = os.environ.get(RANDOM_START_SEED_VARIABLE, "").strip()
        if seed:
            verilator_seed = random.Random(seed).randint(1, 2**31 - 1)
            environment_variables["FROST_RANDOM_START"] = "1"
            environment_variables["FROST_RANDOM_START_VERILATOR_SEED"] = str(
                verilator_seed
            )
            print(
                f"Random start from {RANDOM_START_SEED_VARIABLE}={seed}: "
                f"Verilator seed={verilator_seed}",
                flush=True,
            )

        # cocotb would seed itself from the time. It reads RANDOM_SEED only
        # without COCOTB_RANDOM_SEED, which also moves the benches with fixed
        # default sequences (byte_coverage.py) off those defaults.
        seed = os.environ.get(DDR_MODEL_SEED_VARIABLE, "").strip()
        if seed and "COCOTB_RANDOM_SEED" not in environment_variables:
            environment_variables.setdefault(
                "RANDOM_SEED", str(random.Random(f"{seed}:cocotb").randrange(1, 2**31))
            )

        environment_variables["SIM"] = "verilator"
        environment_variables["ROOT"] = str(self.repository_root_directory)
        if self.app_name == "rvy_directed":
            program_profile = dict(self.extra_env).get(
                "RVY_DIRECTED_PROFILE", os.environ.get("RVY_DIRECTED_PROFILE", "")
            )
            hw_profile = check_rvy_directed_profile(
                program_profile, self._raw_arguments(), env=os.environ
            )
            expected_console = self._resolve_rvy_directed_console(hw_profile)
            if expected_console is None:
                environment_variables.pop("FROST_EXPECTED_CONSOLE", None)
            else:
                environment_variables["FROST_EXPECTED_CONSOLE"] = expected_console
        environment_variables.setdefault("VERILATOR_NUMA_STRATEGY", "none")
        environment_variables["FROST_SELECTIVE_VISIBILITY"] = (
            "1"
            if selective_visibility_enabled(
                self.hdl_toplevel_module, environment_variables
            )
            else "0"
        )
        # Append external arguments after registry defaults so sweeps can
        # override settings such as FETCH_VALID_FUZZ_SEED.
        environment_variables["FROST_VERILATOR_EXTRA_ARGS"] = (
            self._verilator_extra_args_string()
        )
        zvvm_profile = self._zvvm_profile()
        zvvm_explicit = parse_zvvm_switches(
            environment_variables, environment_variables["FROST_VERILATOR_EXTRA_ARGS"]
        )
        if zvvm_profile.has_state or zvvm_explicit:
            resolved_zvvm = {
                "FROST_VECTOR_ZVVM_STATE": "1" if zvvm_profile.has_state else "0",
                "FROST_VECTOR_ZVVM_TILE": "1" if zvvm_profile.tile else "0",
                "FROST_VECTOR_ZVVM_INT": "1" if zvvm_profile.integer else "0",
                "FROST_VECTOR_ZVVM_BF16": "1" if zvvm_profile.bf16 else "0",
            }
            for name in ZVVM_SWITCHES:
                if name in zvvm_explicit or resolved_zvvm[name] == "1":
                    environment_variables[name] = zvvm_explicit.get(
                        name, resolved_zvvm[name]
                    )

        if self.hdl_toplevel_module in ddr_timing.TOPS:
            profile = self._ddr_profile
            if "DDR_MODEL_LATENCY" in environment_variables:
                environment_variables["DDR_MODEL_LATENCY"] = str(
                    profile.timing["DDR_MODEL_LATENCY"]
                )
            environment_variables["FROST_DDR_PROFILE"] = profile.metadata()
            environment_variables["FROST_DDR_PROFILE_ARGS"] = profile.plusargs()
            if self.hdl_toplevel_module not in ddr_timing.HARNESSES:
                environment_variables["FROST_DDR_TIMING_ARGS"] = " ".join(
                    f"-G{name}={value}" for name, value in profile.timing.items()
                )

        # Filter job-wide paths before choosing the backend and its model.
        calibration_test = os.environ.get(CALIBRATION_TEST_VARIABLE)
        if calibration_test and calibration_test != self.test_name:
            for name in CALIBRATION_OUTPUT_VARIABLES:
                environment_variables.pop(name, None)

        self._selected_native_binary = None
        if environment_variables.get("FROST_SIM_MODELS") == "1":
            if self.uses_native_benchmark(environment_variables):
                spec = native_model_spec(environment_variables)
                self._selected_native_binary = select_native_model(
                    spec, environment_variables
                )
            else:
                select_model(self.hdl_toplevel_module, environment_variables)

        # verif/ on PYTHONPATH makes the cocotb_tests modules importable.
        verif_path = str(self.repository_root_directory / "verif")
        current_pythonpath = environment_variables.get("PYTHONPATH", "")
        if verif_path not in current_pythonpath:
            current_pythonpath = verif_path + ":" + current_pythonpath
        environment_variables["PYTHONPATH"] = current_pythonpath

        # In the ddr tier the behavioral DDR persists across reset and .data is
        # loaded in place (LMA == VMA), so a second run would see the program's
        # mutated memory. Force a single run; the bram tier keeps its default.
        if self.mem_config == "ddr":
            environment_variables["COCOTB_NUM_RUNS"] = "1"

        # Each coverage run writes a file of its own (tests/Makefile).
        if coverage_enabled():
            environment_variables["FROST_COVERAGE_FILE"] = str(
                coverage_file(self.coverage_label)
            )

        return environment_variables

    def check_for_failures(
        self, simulation_result: subprocess.CompletedProcess[str]
    ) -> bool:
        """Return True if the subprocess failed or cocotb reported a failure."""
        if simulation_result.returncode != 0:
            return True

        # run_simulation has already validated the fresh XML report. Look for
        # diagnostics in captured output at their expected positions so echoed
        # Verilator arguments like -GMEM_RESPONSE_ERRORS=1 are ordinary text.
        output = f"{simulation_result.stdout or ''}\n{simulation_result.stderr or ''}"
        output = re.sub(r"\x1b\[[0-9;]*m", "", output)
        stray_verdict = False
        if self.app_name == "rvy_directed":
            expected_path = self._resolve_rvy_directed_console(
                self._effective_rvy_profile(), announce=False
            )
            if expected_path is not None:
                ref_file = self.repository_root_directory / expected_path
                output = _strip_accepted_transcript(
                    output, ref_file.read_text(encoding="utf-8").splitlines()
                )
                if re.search(
                    r"(?m)^[ \t]*(?:[0-9.]+[ \t]*(?:fs|ps|ns|us|ms|s)[ \t]+INFO[ \t]+\S+[ \t]+(?:\S+:\d+[ \t]+in[ \t]+\S+[ \t]+)?)?FAIL(?::|[ \t]*\r?$)",
                    output,
                ):
                    return True
                stray_verdict = "<<PASS>>" in output or "<<FAIL>>" in output
        diagnostic = re.search(
            r"^\s*(?:[\d.]+\s*(?:fs|ps|ns|us|ms|s)\s+)?(?:ERROR[:\s]|CRITICAL\s|%Error\b|"
            r"AssertionError\b|Test Failed:|\*\* TEST FAILED \*\*|FAIL:|FAILED\b|failed:)",
            output,
            re.MULTILINE,
        )
        summary = re.search(
            r"\b(?:TESTS=\d+\s+PASS=\d+\s+FAIL|passed=\d+\s+failed)=0*[1-9]\d*\b"
            r"|^\s*failed=0*[1-9]\d*\b",
            output,
            re.MULTILINE,
        )
        return diagnostic is not None or summary is not None or stray_verdict

    def _get_sim_build_dir(self, env: Mapping[str, str] | None = None) -> Path:
        """Return sim_build directory, honoring SIM_BUILD if set."""
        env_map = os.environ if env is None else env
        sim_build = env_map.get("SIM_BUILD", "")
        if sim_build:
            return Path(sim_build).expanduser().resolve()
        return self.work_directory / "sim_build"

    def _make_argv(self) -> list[str]:
        """Return the make command targeting tests/Makefile from work_directory."""
        if self.work_directory != self.test_directory:
            return ["make", "-f", str(self.test_directory / "Makefile")]
        return ["make"]

    @contextmanager
    def _local_frost_build_lock(self, env: dict[str, str]) -> Iterator[None]:
        """Serialize heavy local Verilator builds so each uses all runner cores.

        Verilator packs generated C++ into ``-j`` unity wrappers; building one
        heavy full-core/platform model at a time with full
        ``NUMBER_OF_CPU_CORES`` avoids single-TU compile blowups and keeps
        memory well below a 16 GB runner.
        """
        lock_dir_raw = env.get("FROST_COCOTB_LOCK_DIR", "").strip()
        if (
            not lock_dir_raw
            or "FROST_SIM_IMPORT" in env
            or self.hdl_toplevel_module not in HEAVY_LOCAL_BUILD_TOPLEVELS
        ):
            yield
            return
        lock_dir = Path(lock_dir_raw).resolve()
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / "heavy-build.lock"
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _local_build_env(self, env: dict[str, str]) -> dict[str, str]:
        """Use full runner cores while holding the serialized heavy build lock."""
        build_cores = env.get("FROST_PARALLEL_BUILD_CORES", "").strip()
        if build_cores and self.hdl_toplevel_module in HEAVY_LOCAL_BUILD_TOPLEVELS:
            return {**env, "NUMBER_OF_CPU_CORES": build_cores}
        return env

    def _prepare_local_shared_model(
        self, env: dict[str, str], sim_build_dir: Path
    ) -> bool:
        """Build a job-local model once across parallel workers and import it thereafter."""
        local_cache_raw = env.get("FROST_COCOTB_LOCAL_CACHE", "").strip()
        if not local_cache_raw or "FROST_SIM_IMPORT" in env:
            return False
        share_all = env.get("FROST_COCOTB_LOCAL_SHARE_ALL") == "1"
        shared_keys = {
            k for k in env.get("FROST_COCOTB_LOCAL_SHARED_KEYS", "").split(",") if k
        }
        if not share_all and not shared_keys:
            return False
        model_key = sim_group(settings(self.hdl_toplevel_module, env))
        if not share_all and model_key not in shared_keys:
            return False

        cache_root = Path(local_cache_raw).resolve()
        cache_root.mkdir(parents=True, exist_ok=True)
        cache_dir = cache_root / model_key
        lock_path = cache_root / f"{model_key}.lock"
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                if (cache_dir / "ready").is_file():
                    warm = cache_root / f"{model_key}.warm"
                    if warm.is_file():
                        try:
                            warm.unlink()
                        except OSError as error:
                            report_cache_event(
                                "local_model_use", model=model_key, error=error
                            )
                        else:
                            report_cache_event(
                                "local_model_use", model=model_key, saved_builds=1
                            )
                    env["FROST_SIM_IMPORT"] = str(cache_dir)
                    return False
                if self._verilator_needs_rebuild(sim_build_dir):
                    subprocess.run([*self._make_argv(), "clean"], check=True, env=env)
                export_env = {**self._local_build_env(env), "FROST_SIM_EXPORT": "1"}
                with self._local_frost_build_lock(env):
                    subprocess.run(
                        [
                            *self._make_argv(),
                            f"TOPLEVEL={self.hdl_toplevel_module}",
                            str(sim_build_dir / "Vtop"),
                        ],
                        env=export_env,
                        check=True,
                    )
                # The build succeeded. A failed export leaves this worker's
                # executable available for the normal simulation and checks.
                try:
                    publish_local_model(sim_build_dir, cache_root, model_key)
                except Exception as error:
                    report_cache_event(
                        "local_model_save", model=model_key, rejects=1, error=error
                    )
                return True
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _cocotb_libs_dir() -> str:
        """Load the native cocotb module only when checking a simulation build."""
        import cocotb

        return str((Path(cocotb.__file__).resolve().parent / "libs").resolve())

    def _verilator_needs_rebuild(self, sim_build_dir: Path) -> bool:
        """Return True if the existing Verilator build cannot be reused.

        Existing artifacts require complete, matching markers for the toplevel,
        cocotb libs directory, and Verilator build signature. A failed verilation
        can leave generated files behind before a binary or markers exist.
        """
        toplevel_marker = sim_build_dir / ".last_toplevel"
        cocotb_libs_marker = sim_build_dir / ".last_cocotb_libs"
        verilator_extra_args_marker = sim_build_dir / ".last_verilator_extra_args"
        cocotb_libs_dir = self._cocotb_libs_dir()

        # Even a failed verilation can emit Vtop.mk and C++ for the old top.
        # Make would reuse those files for the next test unless we clean them.
        if (
            not toplevel_marker.exists()
            or not cocotb_libs_marker.exists()
            or not verilator_extra_args_marker.exists()
        ):
            return sim_build_dir.exists() and any(sim_build_dir.iterdir())

        try:
            last_toplevel = toplevel_marker.read_text().strip()
            last_cocotb_libs = cocotb_libs_marker.read_text().strip()
            last_verilator_extra_args = verilator_extra_args_marker.read_text().strip()
            return (
                last_toplevel != self.hdl_toplevel_module
                or last_cocotb_libs != cocotb_libs_dir
                or last_verilator_extra_args != self._verilator_build_signature()
            )
        except OSError:
            return True  # Unreadable metadata cannot qualify cached artifacts.

    def _update_verilator_toplevel_marker(self, sim_build_dir: Path) -> None:
        """Record the current build environment for future incremental checks."""
        sim_build_dir.mkdir(exist_ok=True)
        toplevel_marker = sim_build_dir / ".last_toplevel"
        cocotb_libs_marker = sim_build_dir / ".last_cocotb_libs"
        verilator_extra_args_marker = sim_build_dir / ".last_verilator_extra_args"
        toplevel_marker.write_text(self.hdl_toplevel_module)
        cocotb_libs_marker.write_text(self._cocotb_libs_dir())
        verilator_extra_args_marker.write_text(self._verilator_build_signature())
        from random_start_sweep import check_built_model, startup_sweep_enabled

        if startup_sweep_enabled(self.hdl_toplevel_module, os.environ):
            check_built_model(sim_build_dir / "Vtop", self.setup_environment())

    def _verilator_build_dir_writable(self, sim_build_dir: Path) -> bool:
        """Return True when the existing Verilator build dir can be rebuilt in place."""
        if not sim_build_dir.exists():
            return True
        if not os.access(sim_build_dir, os.W_OK):
            return False
        for path in (
            sim_build_dir / "Vtop",
            sim_build_dir / ".last_toplevel",
            sim_build_dir / ".last_cocotb_libs",
            sim_build_dir / ".last_verilator_extra_args",
        ):
            if path.exists() and not os.access(path, os.W_OK):
                return False
        return True

    def _fallback_verilator_build_dir(self) -> Path:
        """Create a user-writable temporary Verilator build directory."""
        prefix = f"{self.hdl_toplevel_module}_"
        if self.app_name:
            prefix = f"{self.app_name}_"
        return Path(
            tempfile.mkdtemp(prefix=prefix + "sim_build_", dir=tempfile.gettempdir())
        )

    def restore_environment(self) -> None:
        """Undo the registry environment overrides applied at construction."""
        for key, previous in self._environment_before_overrides.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous

    def run_simulation(
        self, check: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Run the cocotb simulation, then restore the process environment."""
        try:
            return self._run_simulation_with_overrides(
                check=check, capture_output=capture_output
            )
        finally:
            self.restore_environment()

    def uses_native_benchmark(self, env: Mapping[str, str]) -> bool:
        """Return True when this runner should execute via frost-native."""
        return use_native_benchmark(
            self.test_name,
            hdl_toplevel_module=self.hdl_toplevel_module,
            python_test_module=self.python_test_module,
            app_name=self.app_name,
            nic_mac_clocks=self.nic_mac_clocks,
            env=env,
        )

    def _prepare_local_native_model(
        self, spec: dict[str, Any], env: dict[str, str]
    ) -> Path:
        """Publish one complete executable per build identity, even across workers."""
        local_cache_raw = env.get("FROST_COCOTB_LOCAL_CACHE", "").strip()
        cache_root = (
            Path(local_cache_raw).resolve()
            if local_cache_raw
            else (self.work_directory / "sim_build_native").resolve()
        )
        cache_root.mkdir(parents=True, exist_ok=True)
        build_env = self._local_build_env(env)
        lock_path = cache_root / f"{native_model_key(spec)}.lock"
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            root = self.repository_root_directory
            key = local_native_model_key(spec, build_env, root)
            cache_dir = cache_root / key
            cached_binary = cache_dir / "frost-native"
            if all(
                (cache_dir / name).is_file()
                for name in ("ready", "build-config", "frost-native")
            ):
                return cached_binary
            # A fresh build directory also prevents make from trusting objects
            # left by an interrupted build or a checkout with older timestamps.
            with tempfile.TemporaryDirectory(dir=cache_root) as tmp:
                stage = Path(tmp)
                with self._local_frost_build_lock(env):
                    binary, stamp = build_native_binary(
                        spec, stage / "build", env=build_env
                    )
                if local_native_model_key(spec, build_env, root) != key:
                    raise RuntimeError("native simulator inputs changed during build")
                payload = stage / "model"
                payload.mkdir()
                shutil.copyfile(binary, payload / "frost-native")
                shutil.copyfile(stamp, payload / "build-config")
                (payload / "frost-native").chmod(0o755)
                (payload / "ready").write_text("ok\n")
                if cache_dir.exists():
                    shutil.rmtree(cache_dir)
                payload.rename(cache_dir)
            return cached_binary

    def _run_native_benchmark(
        self,
        env: dict[str, str],
        *,
        check: bool,
        capture_output: bool,
    ) -> subprocess.CompletedProcess[str]:
        """Run an eligible coverage-off benchmark on frost-native."""
        assert self.app_name is not None
        spec = native_model_spec(env)
        binary = (
            self._selected_native_binary
            if self._selected_native_binary is not None
            else self._prepare_local_native_model(spec, env)
        )
        mem_dir = (
            self._app_snapshot_dir
            if self._app_snapshot_dir is not None
            else (
                self.repository_root_directory
                / "sw"
                / "apps"
                / app_build_directory_name(self.app_name)
            )
        )
        if self.mem_config == "ddr":
            runs = 1
        elif env.get("COCOTB_NUM_RUNS", "").strip():
            runs = int(env["COCOTB_NUM_RUNS"])
        else:
            runs = 2 if self.rerun_after_reset else 1

        report_path = Path(env.get("COCOTB_RESULTS_FILE", "results.xml"))
        report_path.unlink(missing_ok=True)
        record_run(env)

        result = run_native_benchmark(
            binary,
            test_name=self.test_name or self.app_name,
            app_name=self.app_name,
            mem_dir=mem_dir,
            spec=spec,
            ddr_profile=self._ddr_profile,
            env=env,
            runs=runs,
            work_dir=self.work_directory,
            check=check,
            capture_output=capture_output,
        )
        if result.returncode == 0:
            from random_start_sweep import (
                check_built_native_model,
                startup_sweep_enabled,
            )

            if int(spec["random_start"]) == 1 and startup_sweep_enabled(
                self.hdl_toplevel_module, env
            ):
                check_built_native_model(
                    binary,
                    native_model_key(spec),
                    env,
                    threads=int(spec["threads"]),
                    ddr_plusargs=self.native_ddr_plusargs(),
                    controls=bool(spec["enable_cached_tier"]),
                )
        return result

    def _run_simulation_with_overrides(
        self, check: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Run the cocotb simulation under the entry's environment overrides."""
        self._check_rvy_directed_build()
        if self.app_name and not self.skip_app_compile:
            compiled = (
                self._compile_app_isolated()
                if self.work_directory != self.test_directory
                else self._compile_app()
            )
            if not compiled:
                raise RuntimeError(f"Failed to compile application: {self.app_name}")
        if not self.skip_app_compile and not self._prepare_spi_flash():
            raise RuntimeError("Failed to build the SPI flash image")

        original_dir = os.getcwd()
        self.work_directory.mkdir(parents=True, exist_ok=True)
        os.chdir(self.work_directory)
        env = self.setup_environment()
        if self.uses_native_benchmark(env):
            try:
                return self._run_native_benchmark(
                    env, check=check, capture_output=capture_output
                )
            finally:
                os.chdir(original_dir)
        sim_build_dir = self._get_sim_build_dir(env)
        env["SIM_BUILD"] = str(sim_build_dir)

        scalar_image = None
        try:
            prebuilt_local = self._prepare_local_shared_model(env, sim_build_dir)

            # Skip the clean so unchanged RTL builds incrementally; a changed
            # toplevel, cocotb libs, or build signature forces a full rebuild.
            needs_clean = (
                False
                if prebuilt_local
                else self._verilator_needs_rebuild(sim_build_dir)
            )

            if needs_clean and not self._verilator_build_dir_writable(sim_build_dir):
                sim_build_dir = self._fallback_verilator_build_dir()
                env["SIM_BUILD"] = str(sim_build_dir)
                needs_clean = False

            if needs_clean:
                subprocess.run([*self._make_argv(), "clean"], check=True)

            # Build unshared local heavy models one at a time on all runner
            # cores, then release the lock so every worker simulates in parallel.
            if (
                not prebuilt_local
                and "FROST_SIM_IMPORT" not in env
                and env.get("FROST_COCOTB_LOCK_DIR", "").strip()
                and self.hdl_toplevel_module in HEAVY_LOCAL_BUILD_TOPLEVELS
            ):
                build_env = self._local_build_env(env)
                with self._local_frost_build_lock(env):
                    subprocess.run(
                        [
                            *self._make_argv(),
                            f"TOPLEVEL={self.hdl_toplevel_module}",
                            str(sim_build_dir / "Vtop"),
                        ],
                        env=build_env,
                        check=True,
                    )

            # Program memory symlinks: the low BRAM image, its 64-bit data-BRAM
            # form, and the cached-region image read by the behavioral DDR.
            program_memory_file = self._get_program_memory_file()
            if program_memory_file:
                for mem_name in program_memory_filenames():
                    self._ensure_symlink(
                        Path(mem_name),
                        _program_memory_target(program_memory_file, mem_name),
                    )

            if self.hdl_toplevel_module == "imem_sideband_scalar_bank_tb":
                # INIT_FILE holds six characters. Use a private name in the
                # simulation directory and leave any app image alone.
                image = Path("sb.mem")
                image.symlink_to(
                    self.repository_root_directory
                    / "verif/cocotb_tests/predecode/sb.mem"
                )
                scalar_image = image

            # Export PYTHONPATH in the shell so the simulator child inherits it.
            pythonpath = env.get("PYTHONPATH", "")
            make_prefix = shlex.join(self._make_argv())
            cmd = f"export PYTHONPATH='{pythonpath}' && {make_prefix} COCOTB_TEST_MODULES='{self.python_test_module}' TOPLEVEL={self.hdl_toplevel_module}"

            # Never accept a preceding run's report when make skips execution.
            # Sweep workers already assign distinct result paths.
            report_path = Path(env.get("COCOTB_RESULTS_FILE", "results.xml"))
            report_path.unlink(missing_ok=True)
            record_run(env)

            if capture_output:
                result = subprocess.run(
                    ["bash", "-c", cmd],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=check,
                )
            else:
                result = subprocess.run(
                    ["bash", "-c", cmd],
                    env=env,
                    check=check,
                    text=True,
                    stdout=None,  # Stream to terminal.
                    stderr=None,  # Stream to terminal.
                )

            # Record the build markers only after a successful run, so a failed
            # compile is never recorded as built.
            if result.returncode == 0:
                required = self.required_cases
                optional = OPENOCD_CASES.get(self.test_name or "", ())
                if optional and env.get("FROST_REQUIRE_OPENOCD") == "1":
                    if not env.get("COCOTB_TEST_FILTER") and not env.get(
                        "COCOTB_TESTCASE"
                    ):
                        required = optional
                    optional = ()
                check_simulation_report(
                    report_path,
                    required,
                    env.get("COCOTB_TEST_FILTER"),
                    self._requested_test_filter
                    or self._environment_before_overrides.get("COCOTB_TEST_FILTER"),
                    optional=optional,
                )
                self._update_verilator_toplevel_marker(sim_build_dir)

            return result

        finally:
            if scalar_image is not None:
                scalar_image.unlink(missing_ok=True)
            # Sweep workers share the symlinks with their siblings; the sweep
            # parent removes them after the whole pool drains.
            if self.app_name and not self.skip_app_compile:
                for mem_name in program_memory_filenames():
                    mem_path = Path(mem_name)
                    if mem_path.exists() or mem_path.is_symlink():
                        mem_path.unlink()
            os.chdir(original_dir)


# =============================================================================
# Helper function for running tests
# =============================================================================


def run_test(test_name: str, capsys: Any | None = None) -> None:
    """Run a test with Verilator.

    Args:
        test_name: Name of the test from TEST_REGISTRY
        capsys: Optional pytest capsys fixture for output control

    Raises:
        pytest.fail: If the test fails
        KeyError: If test_name is not in TEST_REGISTRY
    """
    os.environ["SIM"] = "verilator"
    runner = CocotbRunner.for_test(test_name)

    try:
        with capsys.disabled() if capsys is not None else contextlib.nullcontext():
            print(f"\nRunning {test_name}...")
            result = runner.run_simulation(check=False, capture_output=False)
    except OptionalCasesSkippedError as skip:
        pytest.skip(str(skip))

    if runner.check_for_failures(result):
        pytest.fail(f"Cocotb test {test_name} failed. Check output for details.")


# =============================================================================
# Pytest Test Classes
# =============================================================================


@pytest.mark.parametrize(
    "key,reason",
    [("mret_drain_deadlock", "MRET fall-through"), ("mtimer_stress", "0 MTIs")],
)
def test_mret_programs_reject_false_pass(
    monkeypatch: pytest.MonkeyPatch, key: str, reason: str
) -> None:
    """Replay a fall-through or no timer delivery alongside a UART pass."""
    import asyncio
    import importlib
    from unittest.mock import MagicMock

    import cocotb

    monkeypatch.syspath_prepend(str(REPOSITORY_ROOT / "verif"))
    config = TEST_REGISTRY[key]
    bench = importlib.import_module(config.python_test_module)
    from utils.packed_structs import pack_struct, struct_width

    monkeypatch.setattr(cocotb, "log", MagicMock(), raising=False)
    monkeypatch.setattr(bench, "RisingEdge", lambda _: asyncio.sleep(0))
    monkeypatch.setattr(
        bench,
        "_load_symbol_ranges",
        lambda names, _: {name: (0x100, 0x120) for name in names},
    )
    dut = MagicMock()
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    cpu.rst_self.value = cpu.trap_taken.value = cpu.mret_taken.value = 0
    cpu.u_tomasulo.u_rob.serial_state.value = 0
    for packet in (cpu.rob_commit_comb, cpu.rob_commit_comb_2):
        packet.__len__.return_value = struct_width(bench.COMMIT_FIELDS)
        packet.value = 0
    uart = bench.UartMonitor(dut)
    if key == "mret_drain_deadlock":
        cpu.rob_commit_comb.value = pack_struct(
            bench.COMMIT_FIELDS, {"valid": 1, "pc": 0x104}
        )
        uart.output_buffer = "survived all MRETs: iters=0x00000010\r\n<<PASS>>"
    else:
        uart.output_buffer = (
            "survived: loop=0x00004E1F irqs=0x00000000 acc=0x16F3EB0A\r\n<<PASS>>"
        )
    with pytest.raises(AssertionError, match=reason):
        asyncio.run(
            bench.run_until_complete(
                dut, uart, bench.PASS_MARKER, None, True, 1, 1, app_name=config.app_name
            )
        )


@pytest.mark.parametrize(
    ("module", "parameters", "error"),
    [
        ("vcu118_clock", ".CPU_CLK_HZ(200000000)", ""),
        ("vcu118_clock", ".CPU_CLK_HZ(199999999)", "unsupported CPU_CLK_HZ"),
        ("x3_cpu_clock_gty", ".CPU_CLK_DIV(1), .PULSE_CYCLES(1)", ""),
        ("x3_cpu_clock_gty", ".CPU_CLK_DIV(4), .PULSE_CYCLES(24)", ""),
        ("x3_cpu_clock_gty", ".CPU_CLK_DIV(0)", "CPU_CLK_DIV must be 1..4"),
        ("x3_cpu_clock_gty", ".CPU_CLK_DIV(5)", "CPU_CLK_DIV must be 1..4"),
        ("x3_cpu_clock_gty", ".PULSE_CYCLES(0)", "PULSE_CYCLES out of range"),
        ("x3_cpu_clock_gty", ".PULSE_CYCLES(25)", "PULSE_CYCLES out of range"),
    ],
)
def test_board_clock_guard(
    tmp_path: Path, module: str, parameters: str, error: str
) -> None:
    """Run each time-zero parameter check separately from functional cocotb."""
    fixtures = REPOSITORY_ROOT / "verif/cocotb_tests"
    if module == "vcu118_clock":
        sources = [
            REPOSITORY_ROOT / "boards/vcu118/vcu118_clock.sv",
            REPOSITORY_ROOT / "tests/fixtures/x3/BUFGCE_DIV.sv",
            fixtures / "MMCME4_ADV.sv",
        ]
    else:
        parameters += ", .MS_CYCLES(8), .START_TIMEOUT_MS(3)"
        sources = [
            REPOSITORY_ROOT / "boards/x3/x3_cpu_clock_gty.sv",
            REPOSITORY_ROOT / "hw/rtl/lib/cdc/cdc_sync.sv",
            REPOSITORY_ROOT / "hw/rtl/lib/cdc/cdc_reset_sync.sv",
            fixtures / "x3_cpu_clock_gty_wiz.sv",
        ]
    _run_board_guard(tmp_path, module, parameters, sources, error)


@pytest.mark.parametrize(
    ("ms", "timeout", "retries", "guard_only", "error"),
    [
        (4, 2, 1, False, ""),
        (3, 2, 1, False, "MS_CYCLES too small"),
        (4, 1, 1, False, "RESET_TIMEOUT_MS too small"),
        (4, 2, 1, True, ""),
        (4, 2, 0, True, "LOCK_RETRIES_PER_RX_RESET too small"),
    ],
)
def test_x3_nic_gty_supervisor_guard(
    tmp_path: Path, ms: int, timeout: int, retries: int, guard_only: bool, error: str
) -> None:
    """Check the minimum legal configuration and each adjacent illegal value."""
    rtl = REPOSITORY_ROOT / "boards/x3/x3_nic_gty.sv"
    sources = [
        REPOSITORY_ROOT / "hw/rtl/peripherals/nic/nic_pkg.sv",
        REPOSITORY_ROOT / "hw/rtl/lib/cdc/cdc_sync.sv",
        REPOSITORY_ROOT / "hw/rtl/lib/cdc/cdc_reset_sync.sv",
        rtl,
    ]
    module = "x3_nic_gty_supervisor"
    parameters = (
        f".MS_CYCLES({ms}), .PULSE_CYCLES(2), .RESET_TIMEOUT_MS({timeout}), "
        f".LOCK_RETRIES_PER_RX_RESET({retries})"
    )
    if retries == 0:
        # RetryBits becomes zero. The size cast fails before time zero.
        result = subprocess.run(
            [
                "verilator",
                "--lint-only",
                "--assert",
                "--top-module",
                module,
                "-GLOCK_RETRIES_PER_RX_RESET=0",
                *sources,
            ],
            cwd=tmp_path,
            text=True,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode != 0
        diagnostic = result.stdout + result.stderr
        assert "Size-changing cast to zero or negative size: 0" in diagnostic, (
            diagnostic
        )
        assert "RetryBits'(LOCK_RETRIES_PER_RX_RESET - 1)" in diagnostic, diagnostic
    if guard_only:
        # Run the verbatim declaration and initial block in isolation for
        # both zero and its positive control, without the illegal cast.
        text = rtl.read_text()
        end = text.index("\n  end\n", text.index("  initial begin")) + len("\n  end\n")
        probe = tmp_path / rtl.name
        probe.write_text(text[:end] + "endmodule\n")
        sources = [probe]
    _run_board_guard(tmp_path, module, parameters, sources, error)


def _run_board_guard(
    tmp_path: Path, module: str, parameters: str, sources: list[Path], error: str
) -> None:
    # Leave the clock inputs idle. A legal instance must reach time one.
    (tmp_path / "probe.sv").write_text(
        f"module probe; {module} #({parameters}) dut ();\n"
        'initial begin #1; $display("configuration accepted"); $finish; end\n'
        "endmodule\n"
    )
    subprocess.run(
        [
            "verilator",
            "--binary",
            "--assert",
            "--timing",
            "--timescale",
            "1ns/1ps",
            "--top-module",
            "probe",
            "-Wno-PINMISSING",
            "-j",
            "2",
            "probe.sv",
            *sources,
        ],
        cwd=tmp_path,
        check=True,
        timeout=180,
    )
    result = subprocess.run(
        ["obj_dir/Vprobe"], cwd=tmp_path, text=True, capture_output=True, timeout=10
    )
    output = result.stdout + result.stderr
    if error:
        assert result.returncode != 0 and "configuration accepted" not in output, output
        first = next(
            (
                line
                for line in output.splitlines()
                if "%Fatal:" in line or "%Error:" in line
            ),
            "",
        )
        source = module.removesuffix("_supervisor")
        assert f"{source}.sv:" in first and f"{module}: {error}" in first, output
        print(first)
    else:
        assert result.returncode == 0 and "configuration accepted" in output, output


@pytest.mark.cocotb
class TestRealPrograms:
    """Real programs compiled and run on the frost toplevel."""

    @pytest.mark.slow
    @pytest.mark.parametrize("test_name", REAL_PROGRAM_TEST_PARAMS)
    def test_real_program(self, test_name: str, capsys: Any) -> None:
        """Run a real program test through cocotb.

        Pytest generates test IDs like:
            test_real_program[hello_world]
            test_real_program[coremark]
        """
        mem_config = os.environ.get("FROST_COCOTB_MEM_CONFIG", "bram")
        if mem_config == "ddr" and test_name in DDR_TIER_EXCLUDE:
            pytest.skip(f"{test_name} does not run in the ddr tier (DDR_TIER_EXCLUDE)")
        run_test(test_name, capsys)


@pytest.mark.cocotb
class TestUnitTests:
    """Unit benches: registry entries without an application."""

    @pytest.mark.slow
    @pytest.mark.parametrize("test_name", UNIT_TEST_PARAMS)
    def test_unit(self, test_name: str, capsys: Any) -> None:
        """Run one unit bench through cocotb."""
        check_waveform = test_name == "cdc_reset_pair_waves"
        work_dir_env = os.environ.get("FROST_COCOTB_WORK_DIR", "").strip()
        work_dir = (
            Path(work_dir_env).resolve() if work_dir_env else REPOSITORY_ROOT / "tests"
        )
        trace_path = work_dir / "dump.fst"
        if check_waveform:
            trace_path.unlink(missing_ok=True)
        run_test(test_name, capsys)
        if check_waveform:
            assert trace_path.is_file(), f"Missing waveform file {trace_path}"
            with trace_path.open("rb") as trace:
                # The FST header starts with a type byte and an eight-byte length.
                header = trace.read(9)
            assert len(header) == 9 and header[0] == 0, "Invalid FST header"
            header_size = 1 + int.from_bytes(header[1:], "big")
            assert trace_path.stat().st_size > header_size, "Missing FST payload"


# =============================================================================
# Seed Sweep Support
# =============================================================================


def _run_single_seed(
    test_name: str,
    seed: int,
    testcase: str | None,
    temp_dir: str,
    ddr_seed: str | None,
) -> tuple[int, bool, str]:
    """Run one seed in a separate process.

    Args:
        test_name: Name of the test from TEST_REGISTRY
        seed: Random seed for this run
        testcase: Optional specific test case to run
        temp_dir: Temporary directory for build artifacts
        ddr_seed: Explicit job pin, otherwise sweep DDR with cocotb

    Returns:
        Tuple of (seed, passed, error_message)
    """
    os.environ["SIM"] = "verilator"
    os.environ["COCOTB_RANDOM_SEED"] = str(seed)
    os.environ[DDR_MODEL_SEED_VARIABLE] = str(seed) if ddr_seed is None else ddr_seed
    os.environ["SIM_BUILD"] = os.path.join(temp_dir, f"sim_build_{seed}")
    # Use a per-worker results file; the default results.xml in the shared
    # working directory lets concurrent workers overwrite each other's results.
    os.environ["COCOTB_RESULTS_FILE"] = os.path.join(temp_dir, f"results_{seed}.xml")

    runner = CocotbRunner.for_test(test_name, testcase=testcase)
    runner.coverage_label += f"_seed{seed}"
    # The IRQ budget is compiled into the program and depends on this
    # worker's draw. Snapshot its images under the shared app build lock.
    if runner.app_name == "irq_take_latency":
        os.environ["FROST_COCOTB_WORK_DIR"] = os.path.join(temp_dir, f"irq_{seed}")
        os.environ["FROST_COCOTB_LOCK_DIR"] = os.path.join(temp_dir, "locks")
    elif test_name == "imem_sideband_scalar_bank":
        # Each worker creates and removes its own short image link.
        os.environ["FROST_COCOTB_WORK_DIR"] = os.path.join(temp_dir, f"bank_{seed}")
    else:
        runner.skip_app_compile = True

    try:
        result = runner.run_simulation(check=False, capture_output=True)
        passed = not runner.check_for_failures(result)
        error_msg = ""
        combined = (result.stdout or "") + (result.stderr or "")
        for line in combined.splitlines():
            if (
                "AXI digest " in line
                or "AXI stream=" in line
                or "AXI case=" in line
                or "DDR issue edges" in line
            ):
                print(f"Seed {seed} {line}", flush=True)
        if not passed:
            lines = combined.strip().split("\n")
            error_msg = "\n".join(lines[-20:]) if lines else "Unknown error"
        return (seed, passed, error_msg)
    except Exception as e:
        return (seed, False, str(e))


def run_seed_sweep(
    test_name: str,
    num_seeds: int,
    testcase: str | None = None,
    max_workers: int | None = None,
) -> dict[str, Any]:
    """Run seeds in parallel and return the results summary.

    Each worker has its own SIM_BUILD and COCOTB_RESULTS_FILE. Share fixed
    images read-only. IRQ budgets require isolated per-seed app images.

    Args:
        test_name: Entry in TEST_REGISTRY.
        num_seeds: Number of distinct seeds to run.
        testcase: Optional test regex, anchored at the end. It overrides
            COCOTB_TEST_FILTER for the duration of the sweep.
        max_workers: Parallel worker limit; defaults to num_seeds capped at
            the CPU count.
    """
    if num_seeds < 1:
        raise SelectionError("--seed-sweep requires a positive integer")
    check_registry_selection(
        TEST_REGISTRY[test_name].extra_env, seed_sweep=True, testcase=testcase
    )
    root = os.environ.get(DDR_MODEL_SEED_VARIABLE)
    sampler = random.sample if root is None else random.Random(root).sample
    seeds = sampler(range(2**31), num_seeds)

    print(f"\n{'=' * 60}")
    print(f"Seed Sweep: Running {num_seeds} simulations in parallel")
    print(f"Test: {test_name}")
    print(f"Seeds: {seeds}")
    print(f"{'=' * 60}\n")

    # Prepare shared app images and links before any worker can read them.
    parent_runner = CocotbRunner.from_config(
        TEST_REGISTRY[test_name], testcase=testcase
    )
    workers = max_workers if max_workers else min(num_seeds, os.cpu_count() or 4)
    # Every worker compiles its own model, so the workers share the cores
    # unless NUMBER_OF_CPU_CORES says otherwise.
    cores_set = "NUMBER_OF_CPU_CORES" in os.environ
    if not cores_set:
        os.environ["NUMBER_OF_CPU_CORES"] = str(
            max(1, (os.cpu_count() or 4) // workers)
        )
    share_app = parent_runner.app_name and parent_runner.app_name != "irq_take_latency"
    # from_config applies the entry's extra_env to os.environ; the workers
    # inherit it, and the finally below restores it once the pool is done.
    try:
        if share_app:
            if not parent_runner._compile_app():
                raise RuntimeError(
                    f"Failed to compile application: {parent_runner.app_name}"
                )
            program_memory_file = parent_runner._get_program_memory_file()
            if program_memory_file:
                for mem_name in program_memory_filenames():
                    CocotbRunner._ensure_symlink(
                        parent_runner.test_directory / mem_name,
                        _program_memory_target(program_memory_file, mem_name),
                    )

        results: dict[int, tuple[bool, str]] = {}

        with tempfile.TemporaryDirectory(prefix="frost_seed_sweep_") as temp_dir:
            with ProcessPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(
                        _run_single_seed, test_name, seed, testcase, temp_dir, root
                    ): seed
                    for seed in seeds
                }

                for future in as_completed(futures):
                    seed = futures[future]
                    try:
                        ret_seed, passed, error_msg = future.result()
                        if ret_seed != seed:
                            raise ValueError(
                                f"Worker returned result for seed {ret_seed}"
                            )
                        results[seed] = (passed, error_msg)
                        status = "PASSED" if passed else "FAILED"
                        print(f"  Seed {seed}: {status}")
                    except Exception as e:
                        results[seed] = (False, str(e))
                        print(f"  Seed {seed}: FAILED (exception: {e})")

        # The workers shared the parent-created symlinks; clean up after the pool.
        if share_app:
            for mem_name in program_memory_filenames():
                mem_path = parent_runner.test_directory / mem_name
                if mem_path.exists() or mem_path.is_symlink():
                    mem_path.unlink()
    finally:
        parent_runner.restore_environment()
        if not cores_set:
            del os.environ["NUMBER_OF_CPU_CORES"]

    if len(results) != num_seeds:
        raise RuntimeError(f"Got {len(results)} seed results, expected {num_seeds}")

    passed_seeds = [s for s, (p, _) in results.items() if p]
    failed_seeds = [s for s, (p, _) in results.items() if not p]

    print(f"\n{'=' * 60}")
    print("SEED SWEEP REPORT")
    print(f"{'=' * 60}")
    print(f"Total runs: {num_seeds}")
    print(f"Passed: {len(passed_seeds)}")
    print(f"Failed: {len(failed_seeds)}")
    print()

    if passed_seeds:
        print(f"Passing seeds: {sorted(passed_seeds)}")
    if failed_seeds:
        print(f"Failing seeds: {sorted(failed_seeds)}")
        print("\nFailure details (tail of each):")
        for seed in sorted(failed_seeds):
            _, error_msg = results[seed]
            tail_lines = [
                line for line in error_msg.strip().splitlines() if line.strip()
            ][-3:]
            print(f"  Seed {seed}:")
            for line in tail_lines:
                print(f"    {line}")
        testcase_arg = f" --testcase={shlex.quote(testcase)}" if testcase else ""
        print("\nTo reproduce a failure, run:")
        pin = (
            f"{DDR_MODEL_SEED_VARIABLE}={shlex.quote(root)} "
            if root is not None
            else ""
        )
        for seed in sorted(failed_seeds):
            print(
                f"  {pin}./test_run_cocotb.py {test_name}{testcase_arg} --random-seed={seed}"
            )

    print(f"{'=' * 60}\n")

    return {
        "total": num_seeds,
        "passed": len(passed_seeds),
        "failed": len(failed_seeds),
        "passed_seeds": passed_seeds,
        "failed_seeds": failed_seeds,
        "details": results,
    }


# =============================================================================
# Command-line Interface
# =============================================================================


def main() -> None:
    """Run cocotb simulation from command line."""
    import argparse

    # The suite runners own the per-image build, oracle and simulator reuse.
    # Forward arguments unchanged and preserve their exit status.
    if sys.argv[1:2] in (["arch_compliance"], ["riscv_tests"]):
        script = Path(__file__).with_name(f"test_{sys.argv[1]}.py")
        os.execv(sys.executable, [sys.executable, str(script), *sys.argv[2:]])

    test_choices = sorted(TEST_REGISTRY.keys())

    parser = argparse.ArgumentParser(
        description="Run cocotb simulations for FROST",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s hello_world              # Run Hello World
  %(prog)s isa_test                 # Run ISA checks
  %(prog)s --list-tests             # List available tests and exit

A registry entry can fix the test filter or random seed. Conflicting
selections are errors. Fixed-seed entries do not support seed sweeps.

Available tests:
"""
        + "\n".join(
            f"  {name:20} - {cfg.description}"
            for name, cfg in sorted(TEST_REGISTRY.items())
        ),
    )
    parser.add_argument(
        "test",
        nargs="?",
        choices=test_choices,
        help="Test to run (required unless --list-tests is used)",
    )
    parser.add_argument(
        "--list-tests",
        action="store_true",
        help="List available tests and exit",
    )
    parser.add_argument(
        "--testcase",
        default=None,
        help="Test-name regex matched at the end (default: COCOTB_TEST_FILTER or all "
        "tests)",
    )
    parser.add_argument(
        "--random-seed",
        default=None,
        help="Seed cocotb, AXI and unpinned DDR timing",
    )
    parser.add_argument(
        "--seed-sweep",
        type=int,
        default=None,
        metavar="N",
        help="Run N simulations with distinct random seeds in parallel (default: one run)",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        metavar="W",
        help="Maximum seed-sweep workers (default: min(N, CPU count or 4))",
    )

    args = parser.parse_args()

    if args.list_tests:
        print("Available cocotb tests (from TEST_REGISTRY):")
        for name, cfg in sorted(TEST_REGISTRY.items()):
            print(f"  {name:20} - {cfg.description}")
        sys.exit(0)

    if args.test is None:
        parser.error("the following arguments are required: test")

    if args.seed_sweep is not None and args.seed_sweep < 1:
        parser.error("--seed-sweep requires a positive integer")
    if args.seed_sweep is not None and args.random_seed is not None:
        parser.error("--seed-sweep and --random-seed are mutually exclusive")
    if args.testcase == "" or args.random_seed == "":
        parser.error("--testcase and --random-seed require nonempty values")

    if args.random_seed:
        os.environ["COCOTB_RANDOM_SEED"] = args.random_seed
        os.environ.setdefault(DDR_MODEL_SEED_VARIABLE, args.random_seed)

    try:
        if args.seed_sweep is not None:
            results = run_seed_sweep(
                test_name=args.test,
                num_seeds=args.seed_sweep,
                testcase=args.testcase,
                max_workers=args.max_workers,
            )
            sys.exit(1 if results["failed"] else 0)

        os.environ["SIM"] = "verilator"
        runner = CocotbRunner.for_test(args.test, testcase=args.testcase)
    except SelectionError as error:
        parser.error(f"{args.test}: {error}")

    try:
        result = runner.run_simulation(check=False, capture_output=False)
    except OptionalCasesSkippedError as skip:
        print(f"\nSimulation SKIPPED. {skip}")
        return

    if runner.check_for_failures(result):
        print("\nSimulation FAILED! Check output above for details.")
        sys.exit(1)
    else:
        print("\nSimulation completed successfully!")


if __name__ == "__main__":
    main()
