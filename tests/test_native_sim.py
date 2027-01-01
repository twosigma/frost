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

"""Verify the C++ Verilator RTL runner against live cocotb runs and workload invariants."""

import argparse
import asyncio
import hashlib
import importlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"
# Support both direct script and module execution.
for path in (REPO_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from native_result import (  # noqa: E402
    CAPTURE_SUMMARY,
    CAPTURE_UART,
    RESET_PREFIX,
    VERDICT_CHECK_CYCLES,
    COREMARK_CHECK_CYCLES,
    HELLO_LINE,
    check_completion,
    image_hash,
    read_summary,
    require,
)
from sw.apps.coremark_report import parse_coremark_simulation_reports  # noqa: E402
from test_coremark_sweep import invalid_native_reports  # noqa: E402


ROOT_README = REPO_ROOT / "README.md"
NATIVE_DIR = REPO_ROOT / "hw" / "sim" / "native"
NATIVE_README = NATIVE_DIR / "README.md"
NATIVE_MAIN_CPP = NATIVE_DIR / "main.cpp"
NATIVE_MAKEFILE = NATIVE_DIR / "Makefile"
NATIVE_VLT = NATIVE_DIR / "frost_native.vlt"
NATIVE_CHECKPOINT_SERIALIZERS = NATIVE_DIR / "checkpoint_serializers.h"
SIM_ASSERTIONS_CPP = REPO_ROOT / "hw" / "sim" / "sim_assertions.cpp"
REMOVED_BASELINE_PATH = NATIVE_DIR / "exactness_baseline.json"
TESTS_MAKEFILE = TESTS_DIR / "Makefile"
DEMO_DOCKERFILE = REPO_ROOT / "demo" / "Dockerfile"
DEMO_SCRIPT = REPO_ROOT / "demo" / "run_demo.sh"
DEMO_SHOW_CPP = REPO_ROOT / "demo" / "frost_show.cpp"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
COREMARK_MAIN_C = REPO_ROOT / "sw" / "apps" / "coremark" / "coremark" / "core_main.c"

EXPECTED_TOP_PARAM_DEFAULTS = {
    "SIM_MEM_SIZE_BYTES": "262144",
    "ENABLE_CACHED_TIER": "1",
    "DDR_MODEL_BYTES": "67108864",
    "DDR_MODEL_LATENCY": "80",
    "SIM_FAST_MAINT": "1",
    "MEMORY_LINK_STAGES": "0",
    "MISALIGNED_HW": "$(if $(filter 0,$(ENABLE_CACHED_TIER)),0,1)",
}

EXPECTED_VERILATOR_G_ARGS = {
    "MEM_SIZE_BYTES": "$(SIM_MEM_SIZE_BYTES)",
    "ENABLE_CACHED_TIER": "$(ENABLE_CACHED_TIER)",
    "DDR_MODEL_BYTES": "$(DDR_MODEL_BYTES)",
    "DDR_MODEL_LATENCY": "$(DDR_MODEL_LATENCY)",
    "SIM_FAST_MAINT": "$(SIM_FAST_MAINT)",
    "MEMORY_LINK_STAGES": "$(MEMORY_LINK_STAGES)",
    "MISALIGNED_HW": "$(MISALIGNED_HW)",
}

EXPECTED_SHARED_VERILATOR_FLAGS = {
    "-f $(ROOT)/hw/rtl/frost.f",
    "$(ROOT)/hw/sim/ddr_line_monitor.sv",
    "+define+FROST_DDR_SOC",
    "--assert",
    "+define+FROST_SIM_ASSERTIONS",
    "-Wno-UNOPTFLAT",
    "-Wno-MODDUP",
    "-GMEM_SIZE_BYTES=$(SIM_MEM_SIZE_BYTES)",
    "-GENABLE_CACHED_TIER=$(ENABLE_CACHED_TIER)",
    "-GDDR_MODEL_BYTES=$(DDR_MODEL_BYTES)",
    "-GDDR_MODEL_LATENCY=$(DDR_MODEL_LATENCY)",
    "-GSIM_FAST_MAINT=$(SIM_FAST_MAINT)",
    "-GMEMORY_LINK_STAGES=$(MEMORY_LINK_STAGES)",
    "-GMISALIGNED_HW=$(MISALIGNED_HW)",
    "$(FROST_VERILATOR_EXTRA_ARGS)",
}

EXPECTED_NATIVE_ONLY_VERILATOR_FLAGS = {
    "--cc",
    "--exe",
    "--MMD",
    "--top-module frost",
    "--prefix Vtop",
    "-o frost-native",
    "--Mdir $(MODEL_DIR)",
    "$(ROOT)/hw/sim/native/frost_native.vlt",
    "$(RANDOM_START_VLT)",
    "--x-assign unique",
    "--x-initial unique",
    "--x-initial-edge",
    "+define+FROST_RANDOM_START",
    "+define+FROST_RUNTIME_DDR",
    "-GDDR_MODEL_LATENCY_JITTER=$(DDR_MODEL_LATENCY_JITTER_CHECK)",
    "-GDDR_MODEL_REORDER=$(DDR_MODEL_REORDER_CHECK)",
    "--timescale 1ns/1ps",
    "-O3",
    "--threads $(THREADS)",
    "-Wno-UNOPTTHREADS",
    "--savable",
    '-FI "$(CHECKPOINT_SERIALIZERS)"',
    '-LDFLAGS "$(EFFECTIVE_LDFLAGS)"',
    '-CFLAGS "$(NATIVE_CFLAGS)"',
}

EXPECTED_COCOTB_ONLY_VERILATOR_FLAGS = {
    "-j $(NUMBER_OF_CPU_CORES)",
    "+define+FROST_RUNTIME_DDR",
    "$(FROST_VISIBILITY_CONFIG)",
    "-fico-change-detect",
    "+define+FROST_NO_RETIRE_TRACE",
}

EXPECTED_DOCUMENTED_DIFF_TOKENS = (
    "frost_native.vlt",
    "frost_cocotb_visibility.vlt",
    "-fico-change-detect",
    "FROST_NO_RETIRE_TRACE",
    "FROST_VERILATOR_THREADS",
    "--public-flat-rw",
    "--vpi",
    "-O3",
    "--threads",
    "-Wno-UNOPTTHREADS",
    "ASSERTIONS=0",
    "sim_assertions.cpp",
    "frost_sim_assertions_enable",
    "--savable",
    "-FI",
    "-GCLK_FREQ_HZ=3686400",
    "OPT_FAST=-O3",
    "OPT_SLOW=-O0",
    "OPT_GLOBAL=-O2",
)

EXPECTED_EXPOSED_SIGNALS = {
    ("public_flat_rw", "frost", "uart_write_enable_from_cpu"),
    ("public_flat_rw", "frost", "uart_write_data_from_cpu"),
    ("public_flat_rw", "frost", "reset_synchronizer_shift_register"),
    ("public_flat_rw", "frost", "reset_synchronized"),
    ("public_flat_rw", "frost", "reset_div4_synchronizer_shift_register"),
    ("public_flat_rw", "reorder_buffer", "retire_trace_fd"),
    ("public_flat_rd", "soc_top", "nic_access_q"),
    ("public_flat_rw", "nic_dma_front", "reset_seen_q"),
    ("public_flat_rd", "soc_top", "reset_request_soc"),
    # Repeated program-entry check privilege mode.
    ("public_flat_rd", "cpu_ooo", "csr_priv"),
    # --stats activity counters.
    ("public_flat_rd", "cpu_ooo", "instruction_retired_count"),
    ("public_flat_rd", "cpu_ooo", "commit_branch_retired_count"),
    ("public_flat_rd", "cpu_ooo", "commit_branch_mispredict_count"),
    ("public_flat_rd", "reorder_buffer", "count"),
    # --regions: the PCs of the instructions at the head of the reorder buffer.
    ("public_flat_rd", "reorder_buffer", "head_pc"),
    ("public_flat_rd", "reorder_buffer", "head_next_pc"),
}

UNSEEDED_COCOTB_STRIP_ENV = (
    "FROST_DDR_MODEL_SEED",
    "FROST_RANDOM_START",
    "FROST_RANDOM_START_SEED",
    "FROST_RANDOM_START_VERILATOR_SEED",
    "FROST_STARTUP_SWEEP",
    "FROST_STARTUP_SEED_BASE",
    "FROST_STARTUP_BASELINE",
    "FROST_COVERAGE",
    "FROST_COVERAGE_TOGGLE",
    "FROST_COVERAGE_FILE",
    "FROST_FULL_VISIBILITY",
    "FROST_HANG_PROBE",
    "FROST_RETIRE_TRACE",
    "FROST_VERILATOR_THREADS",
    "WAVES",
    "COCOTB_TEST_FILTER",
)

EXPECTED_SUMMARY_KEYS = {
    "stop_reason",
    "reset_cycles",
    "verdict_check_cycles",
    "cycles",
    "advanced_cycles",
    "marker_cycle",
    "drain_cycles",
    "uart_bytes",
    "coremark_ticks",
    "wall_seconds",
    "cycles_per_second",
    "threads",
    "assertions_compiled",
    "assertions_armed",
    "unchecked_prefix",
    "passed",
    "failed",
    "runs_requested",
    "runs_completed",
    "total_cycles",
    "boots",
}

# Forbid grouped or plain 5- to 6-digit cycle or tick counts in the two READMEs
# while permitting non-workload constants like 10,000 drain cycles or 5,000,000.
README_HARDCODED_CYCLE_OR_TICK_RE = re.compile(
    r"(?<![,\d])(?:\d{2,3},\d{3}|\d{5,6})(?![,\d])\s+(?:simulated\s+)?(?:cycles|ticks)\b"
    r"|\b(?:Simulated\s+cycles|CoreMark\s+ticks|Total(?:\s+64-bit)?\s+ticks)\s*:\s*(?:\d{2,3},\d{3}|\d{5,6})(?![,\d])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NativeCase:
    """Workload and stop-condition specification for one simulator configuration."""

    name: str
    app: str
    mem_config: str
    stop_marker: str
    drain_cycles: int
    ci: bool


NATIVE_CASES: dict[str, NativeCase] = {
    "hello_world_bram": NativeCase(
        name="hello_world_bram",
        app="hello_world",
        mem_config="bram",
        stop_marker="Hello, world!",
        drain_cycles=10000,
        ci=True,
    ),
    "hello_world_ddr": NativeCase(
        name="hello_world_ddr",
        app="hello_world",
        mem_config="ddr",
        stop_marker="Hello, world!",
        drain_cycles=10000,
        ci=True,
    ),
    "coremark_bram": NativeCase(
        name="coremark_bram",
        app="coremark",
        mem_config="bram",
        stop_marker="<<PASS>>",
        drain_cycles=0,
        ci=True,
    ),
    "coremark_ddr": NativeCase(
        name="coremark_ddr",
        app="coremark",
        mem_config="ddr",
        stop_marker="<<PASS>>",
        drain_cycles=0,
        ci=False,
    ),
}


@dataclass(frozen=True)
class ParsedRunResult:
    """Validated Run 1 observation, including every CPU write before the TX FIFO."""

    cycles: int
    coremark_ticks: int | None
    uart: bytes
    image_sha256: str


def parse_makefile_default_vars(text: str) -> dict[str, str]:
    """Extract top-level ``VAR ?= value`` defaults from a Makefile."""
    defaults: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"^([A-Z0-9_]+)\s*\?=\s*(.*)$", stripped)
        if match:
            defaults[match.group(1)] = match.group(2).strip()
    return defaults


def parse_verilator_g_flags(text: str) -> dict[str, str]:
    """Extract ``-GNAME=VALUE`` parameter assignments from a Makefile."""
    flags: dict[str, str] = {}
    for match in re.finditer(r"-G([A-Z0-9_]+)=(\$\([^)]+\)|[^\s\\]+)", text):
        flags[match.group(1)] = match.group(2)
    return flags


_TWO_TOKEN_VERILATOR_OPTS = {
    "--top-module",
    "--prefix",
    "-o",
    "--Mdir",
    "-Mdir",
    "-f",
    "--timescale",
    "--threads",
    "-j",
    "-CFLAGS",
    "-FI",
    "-LDFLAGS",
    "--x-assign",
    "--x-initial",
}


def _group_verilator_tokens(raw_expr: str) -> list[str]:
    """Tokenize a Makefile flag fragment and pair two-argument Verilator options."""
    tokens = re.findall(r'"[^"]*"|(?:\$\([^)]+\)|[^\s"])+', raw_expr)
    grouped: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _TWO_TOKEN_VERILATOR_OPTS and idx + 1 < len(tokens):
            grouped.append(f"{tok} {tokens[idx + 1]}")
            idx += 2
        else:
            grouped.append(tok)
            idx += 1
    return grouped


def parse_native_verilator_flags(makefile_text: str) -> set[str]:
    """Extract every Verilator option assigned to ``VERILATOR_FLAGS``."""
    joined = re.sub(r"\\\n[ \t]*", " ", makefile_text)
    flags: set[str] = set()
    for line in joined.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"^VERILATOR_FLAGS\s*(?::=|\+=)\s*(.*)$", stripped)
        if match:
            flags.update(_group_verilator_tokens(match.group(1)))
    return flags


def parse_cocotb_frost_verilator_flags(makefile_text: str) -> set[str]:
    """Extract default ``TOPLEVEL=frost`` Verilator flags from ``tests/Makefile``."""
    # The unseeded reference has no decimal DDR overrides to filter.
    makefile_text = makefile_text.replace(
        "$(filter-out $(DDR_RUNTIME_PATTERNS),$(FROST_VERILATOR_EXTRA_ARGS))",
        "$(FROST_VERILATOR_EXTRA_ARGS)",
    )
    joined = re.sub(r"\\\n[ \t]*", " ", makefile_text)
    lines = joined.splitlines()
    flags: set[str] = set()

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "# Full chip or CPU tests - use complete RTL":
            for sub in lines[idx + 1 : idx + 6]:
                sub_s = sub.strip()
                match = re.match(r"^COMPILE_ARGS\s*:=\s*(.*)$", sub_s)
                if match:
                    flags.update(_group_verilator_tokens(match.group(1)))
                    break
        elif stripped in (
            "VERILOG_SOURCES += $(ROOT)/hw/sim/ddr_line_monitor.sv",
            "COMPILE_ARGS += +define+FROST_DDR_SOC",
        ):
            flags.add(stripped.split()[-1])
        elif stripped == "ifeq ($(WAVES),1)":
            in_else = False
            for sub in lines[idx + 1 : idx + 8]:
                sub_s = sub.strip()
                if sub_s == "else":
                    in_else = True
                elif sub_s == "endif":
                    break
                elif in_else:
                    match = re.match(r"^export\s+EXTRA_ARGS\s*:=\s*(.*)$", sub_s)
                    if match:
                        flags.update(_group_verilator_tokens(match.group(1)))
        elif stripped == "ifeq ($(TOPLEVEL),frost)":
            # Track (active, matched) per conditional depth so a taken arm
            # keeps every subsequent else-if / else at that depth inactive.
            frames: list[tuple[bool, bool]] = [(True, True)]
            for sub in lines[idx + 1 :]:
                sub_s = sub.strip()
                if sub_s.startswith(("ifeq ", "ifneq ", "ifdef ", "ifndef ")):
                    if not frames[-1][0]:
                        frames.append((False, False))
                    elif sub_s.startswith(
                        (
                            "ifneq ($(strip $(FROST_CPU_PERIOD_PS))",
                            "ifeq ($(FROST_COVERAGE),1)",
                            "ifneq ($(EFFECTIVE_VERILATOR_THREADS),1)",
                        )
                    ):
                        frames.append((False, False))
                    else:
                        frames.append((True, True))
                elif sub_s == "else":
                    parent_active = len(frames) == 1 or frames[-2][0]
                    _, matched = frames[-1]
                    if not parent_active:
                        frames[-1] = (False, matched)
                    elif matched:
                        frames[-1] = (False, True)
                    else:
                        frames[-1] = (True, True)
                elif sub_s.startswith(
                    ("else ifeq ", "else ifneq ", "else ifdef ", "else ifndef ")
                ):
                    parent_active = len(frames) == 1 or frames[-2][0]
                    _, matched = frames[-1]
                    if not parent_active:
                        frames[-1] = (False, matched)
                    elif matched:
                        frames[-1] = (False, True)
                    else:
                        raise ValueError(
                            f"unsupported chained conditional in TOPLEVEL=frost block: {sub_s!r}"
                        )
                elif sub_s == "endif":
                    frames.pop()
                    if not frames:
                        break
                elif frames[-1][0]:
                    match = re.match(
                        r"^(?:EXTRA_ARGS|COMPILE_ARGS)\s*(?:\+=|:=)\s*(.*)$", sub_s
                    )
                    if match:
                        for tok in _group_verilator_tokens(match.group(1)):
                            if tok != "$(COMPILE_ARGS)":
                                flags.add(tok)
        elif stripped == "ifneq ($(strip $(FROST_VERILATOR_EXTRA_ARGS)),)":
            for sub in lines[idx + 1 : idx + 4]:
                sub_s = sub.strip()
                match = re.match(r"^EXTRA_ARGS\s*\+=\s*(.*)$", sub_s)
                if match:
                    flags.update(_group_verilator_tokens(match.group(1)))
                    break
    return flags


def _workload_ticks(case: NativeCase, uart: bytes) -> int | None:
    """Require the expected final greeting or one fully validated CoreMark run."""
    if case.app == "hello_world":
        require(
            uart == HELLO_LINE,
            f"{case.name}: expected exactly the first Frost: Hello, world! line",
        )
        return None
    if case.app != "coremark":
        raise ValueError(f"unsupported app {case.app!r}")
    require(
        uart.startswith(
            b"\r\nBaremetal Coremark 1 iterations, assuming 10000 Hz FPGA clock.\r\n"
        )
        and uart.count(b"<<PASS>>") == 1
        and uart.endswith(b"\r\n<<PASS>>\r\n"),
        f"{case.name}: invalid CoreMark banner or nonterminal <<PASS>>",
    )
    try:
        (report,) = parse_coremark_simulation_reports(
            uart.decode("ascii"), seed_set="performance"
        )
    except ValueError as error:
        raise AssertionError(f"{case.name}: {error}") from error
    return report.ticks


def _check_run(case: NativeCase, summary: dict[str, Any], uart: bytes) -> int | None:
    check_completion(
        case.name,
        summary,
        uart,
        drain=case.drain_cycles,
        check=COREMARK_CHECK_CYCLES if case.app == "coremark" else 0,
    )
    ticks = _workload_ticks(case, uart)
    require(
        ticks is None or 0 < ticks < summary["cycles"],
        f"{case.name}: expected 0 < ticks < cycles",
    )
    return ticks


def parse_cocotb_capture(case: NativeCase, directory: Path) -> ParsedRunResult:
    """Check Run 1 counters against its measured edges and dedicated CPU UART file."""
    summary = read_summary(directory / CAPTURE_SUMMARY)
    uart = (directory / CAPTURE_UART).read_bytes()
    ticks = _check_run(case, summary, uart)
    require(
        summary["app"] == case.app and summary["mem_config"] == case.mem_config,
        f"{case.name}: wrong cocotb workload or placement",
    )
    program = summary["program_cycles"]
    require(
        type(program) is int and program + RESET_PREFIX == summary["marker_cycle"],
        f"{case.name}: program_cycles does not match reset and marker_cycle",
    )
    digest = summary["image_sha256"]
    require(
        isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) is not None,
        f"{case.name}: missing or invalid image hash",
    )
    return ParsedRunResult(summary["cycles"], ticks, uart, digest)


def _parse_cgroup_v2_cpu_max(text: str) -> int | None:
    """Parse cgroup v2 ``cpu.max`` content into whole available CPUs."""
    parts = text.strip().split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    try:
        quota = int(parts[0], 10)
        period = int(parts[1], 10)
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, quota // period)


def _parse_cgroup_v1_quota(quota_text: str, period_text: str) -> int | None:
    """Parse cgroup v1 CFS quota/period files into whole available CPUs."""
    try:
        quota = int(quota_text.strip(), 10)
        period = int(period_text.strip(), 10)
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, quota // period)


def _effective_cpu_count(
    *,
    cgroup_v2_path: Path | None = None,
    cgroup_v1_quota_path: Path = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"),
    cgroup_v1_period_path: Path = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us"),
) -> int:
    """Return available CPUs honoring both CPU affinity and cgroup CPU quotas."""
    try:
        affinity_cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity_cpus = os.cpu_count() or 1
    cpus = max(1, affinity_cpus)

    v2_path = cgroup_v2_path or Path(
        os.environ.get("FROST_CGROUP_CPU_MAX", "/sys/fs/cgroup/cpu.max")
    )
    if v2_path.is_file():
        try:
            cg_cpus = _parse_cgroup_v2_cpu_max(v2_path.read_text(encoding="utf-8"))
        except OSError:
            cg_cpus = None
        if cg_cpus is not None:
            cpus = min(cpus, cg_cpus)
    elif cgroup_v1_quota_path.is_file() and cgroup_v1_period_path.is_file():
        try:
            cg_cpus = _parse_cgroup_v1_quota(
                cgroup_v1_quota_path.read_text(encoding="utf-8"),
                cgroup_v1_period_path.read_text(encoding="utf-8"),
            )
        except OSError:
            cg_cpus = None
        if cg_cpus is not None:
            cpus = min(cpus, cg_cpus)

    return max(1, cpus)


def _default_threads() -> int:
    """Choose a partition count matching demo/run_demo.sh and CPU quotas."""
    raw = os.environ.get("FROST_NATIVE_TEST_THREADS")
    if raw is not None:
        return max(1, int(raw))
    return 4 if _effective_cpu_count() >= 4 else 1


def _run_checked(
    command: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> None:
    """Run a subprocess and raise with context on failure."""
    subprocess.run(command, cwd=cwd, env=env, check=True)


def assert_program_and_summary_invariants(
    case: NativeCase,
    summary: dict[str, Any],
    uart_bytes: bytes,
    *,
    expected_threads: int,
    expected_advanced_cycles: int | None = None,
) -> None:
    """Check native results independently of the live reference."""
    require(
        set(summary) == EXPECTED_SUMMARY_KEYS,
        f"{case.name}: unexpected summary keys {sorted(summary)}",
    )
    require(summary["assertions_compiled"] is True, f"{case.name}: assertions missing")
    require(
        summary["unchecked_prefix"] is False,
        f"{case.name}: restored prefix was unchecked",
    )
    ticks = _check_run(case, summary, uart_bytes)
    require(
        type(summary["coremark_ticks"]) is type(ticks)
        and summary["coremark_ticks"] == ticks,
        f"{case.name}: coremark_ticks does not match validated UART ticks {ticks}",
    )
    cycles = summary["cycles"]
    target = cycles if expected_advanced_cycles is None else expected_advanced_cycles
    advanced = summary["advanced_cycles"]
    require(
        type(advanced) is int and 0 < advanced <= cycles and advanced == target,
        f"{case.name}: advanced_cycles ({advanced!r}) != expected ({target})",
    )
    threads = summary["threads"]
    require(
        type(threads) is int and threads == expected_threads,
        f"{case.name}: threads ({threads!r}) != {expected_threads}",
    )
    for key in ("wall_seconds", "cycles_per_second"):
        value = summary[key]
        require(
            type(value) in (int, float) and math.isfinite(value) and value > 0,
            f"{case.name}: invalid {key}={value!r}",
        )


def assert_native_matches_cocotb(
    case_name: str,
    summary: dict[str, Any],
    uart_bytes: bytes,
    live_cocotb: ParsedRunResult,
) -> None:
    """Compare measured cycles, validated ticks and every CPU UART byte."""
    for key, expected in (
        ("cycles", live_cocotb.cycles),
        ("coremark_ticks", live_cocotb.coremark_ticks),
        ("uart_bytes", len(live_cocotb.uart)),
    ):
        actual = summary[key]
        require(
            type(actual) is type(expected) and actual == expected,
            f"{case_name}: native {key} ({actual!r}) != live cocotb {key} ({expected!r})",
        )
    require(
        bool(uart_bytes) and len(uart_bytes) == summary["uart_bytes"],
        f"{case_name}: wrong uart_bytes or empty CPU UART capture",
    )
    if uart_bytes != live_cocotb.uart:
        offset = next(
            i for i, byte in enumerate(uart_bytes) if byte != live_cocotb.uart[i]
        )
        raise AssertionError(
            f"{case_name}: CPU UART byte {offset}: native {uart_bytes[offset]:#04x} "
            f"!= live cocotb {live_cocotb.uart[offset]:#04x}"
        )


def check_case_and_record_comparison(
    case: NativeCase,
    summary: dict[str, Any],
    uart_bytes: bytes,
    live_cocotb: Mapping[str, ParsedRunResult],
    compared: set[str],
    *,
    expected_threads: int,
    staged_image_sha256: str,
) -> None:
    """Count a case exactly once, after a successful comparison of the same image."""
    require(case.name not in compared, f"{case.name}: duplicate comparison")
    require(
        case.name in live_cocotb,
        f"{case.name}: missing live reference in {sorted(live_cocotb)}",
    )
    reference = live_cocotb[case.name]
    require(
        staged_image_sha256 == reference.image_sha256,
        f"{case.name}: different memory images",
    )
    assert_program_and_summary_invariants(
        case, summary, uart_bytes, expected_threads=expected_threads
    )
    assert_native_matches_cocotb(case.name, summary, uart_bytes, reference)
    compared.add(case.name)


def assert_all_live_cocotb_cases_compared(
    compared: set[str],
    live_cocotb: Mapping[str, ParsedRunResult],
    *,
    selected: Sequence[str],
) -> None:
    """Require a nonempty one-to-one match against the original selection."""
    require(
        bool(selected)
        and len(selected) == len(set(selected))
        and set(selected) == set(live_cocotb) == compared,
        f"parity comparison set mismatch: selected={sorted(selected)}, "
        f"compared={sorted(compared)}, live_cocotb={sorted(live_cocotb)}",
    )


def run_live_cocotb_case(case: NativeCase) -> ParsedRunResult:
    """Use an unseeded reference for the CLI comparison modes."""
    env = dict(os.environ)
    for var in UNSEEDED_COCOTB_STRIP_ENV:
        env.pop(var, None)
    return _capture_live_cocotb(case, env)


def _capture_live_cocotb(case: NativeCase, env: dict[str, str]) -> ParsedRunResult:
    """Build cleanly and read a fresh Run 1 capture only after a successful exit."""
    env["FROST_COCOTB_MEM_CONFIG"] = case.mem_config
    env.setdefault("NUMBER_OF_CPU_CORES", str(_effective_cpu_count()))

    t0 = time.monotonic()
    with (
        tempfile.TemporaryDirectory(prefix="frost-run1-") as capture,
        tempfile.TemporaryFile() as log,
    ):
        env["FROST_NATIVE_CAPTURE"] = capture
        proc = subprocess.run(
            [
                "bash",
                "-c",
                f"cd tests && make clean && ./test_run_cocotb.py {shlex.quote(case.app)}",
            ],
            cwd=REPO_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=1800,
            check=False,
        )
        if log.tell() > 64 * 1024 * 1024:
            raise RuntimeError(f"{case.name}: cocotb log exceeds 64 MiB")
        if proc.returncode:
            log.seek(0)
            shutil.copyfileobj(log, sys.stderr.buffer)
            sys.stderr.flush()
            proc.check_returncode()
        parsed = parse_cocotb_capture(case, Path(capture))
    print(
        f"[cocotb] {case.name} completed in {time.monotonic() - t0:.2f}s "
        f"(cycles={parsed.cycles}, ticks={parsed.coremark_ticks}, "
        f"uart_bytes={len(parsed.uart)})",
        flush=True,
    )
    return parsed


def _verify_static_runtime_linkage(binary: Path) -> None:
    """Confirm C++ and atomic runtime libraries are linked statically."""
    proc = subprocess.run(
        ["readelf", "-d", str(binary)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    for forbidden in ("libstdc++", "libgcc_s", "libatomic"):
        require(
            forbidden not in proc.stdout,
            f"{binary} unexpectedly links {forbidden} dynamically:\n{proc.stdout}",
        )


def _verify_demo_script_on_binary(
    binary: Path,
    threads: int,
    hello_stage_dir: Path,
    work_dir: Path,
) -> None:
    """Exercise demo/run_demo.sh against the compiled portable static binary."""
    demo_root = work_dir / "demo_stage"
    bin_dir = demo_root / "bin"
    apps_dir = demo_root / "apps"
    bin_dir.mkdir(parents=True, exist_ok=True)
    apps_dir.mkdir(parents=True, exist_ok=True)

    staged_bin = bin_dir / f"frost-native-t{threads}"
    if staged_bin.exists() or staged_bin.is_symlink():
        staged_bin.unlink()
    staged_bin.symlink_to(binary)

    staged_hello = apps_dir / "hello_world_bram"
    if staged_hello.exists() or staged_hello.is_symlink():
        staged_hello.unlink()
    staged_hello.symlink_to(hello_stage_dir)

    env = dict(os.environ)
    env["FROST_DEMO_ROOT"] = str(demo_root)
    proc = subprocess.run(
        [str(DEMO_SCRIPT), "--threads", str(threads), "--app", "hello_world"],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    for expected in (
        "Frost: Hello, world!",
        "to stop marker + 10,000 drain",
        "RTL assertions   : enabled after reset",
        "Stop reason      : marker",
    ):
        require(expected in proc.stdout, f"demo missing {expected!r}")
    require(
        proc.stdout.index("Frost: Hello, world!")
        < proc.stdout.index("--- FROST RTL simulation summary ---"),
        "demo summary before UART output",
    )
    require(not proc.stderr, f"unexpected demo stderr: {proc.stderr}")


def _verify_thread_cli_bounds(
    binary: Path,
    threads: int,
    hello_stage_dir: Path,
    work_dir: Path,
) -> None:
    """Verify default thread count matches compiled partition and invalid values fail."""
    default_json = work_dir / "default_threads.json"
    _run_checked(
        [
            str(binary),
            "--mem-dir",
            str(hello_stage_dir),
            "--max-cycles",
            "25",
            "--stop",
            "",
            "--summary-json",
            str(default_json),
            "--quiet-summary",
        ],
        cwd=work_dir,
    )
    summary = read_summary(default_json)
    require(summary["threads"] == threads, "unexpected default thread count")
    require(
        summary["assertions_compiled"] is True and summary["assertions_armed"] is True,
        "expected checked native simulation",
    )
    require(
        summary["stop_reason"] == "capture"
        and summary["passed"] is False
        and summary["failed"] is False,
        "expected a diagnostic capture",
    )

    too_high = subprocess.run(
        [str(binary), "--mem-dir", str(hello_stage_dir), "--threads", "257"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    require(too_high.returncode == 2, "accepted too many threads")

    if threads > 1:
        too_low = subprocess.run(
            [str(binary), "--mem-dir", str(hello_stage_dir), "--threads", "1"],
            cwd=work_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        require(too_low.returncode == 2, "accepted too few threads")


def run_exactness_suite(
    *,
    ci_only: bool,
    check_checkpoints: bool,
    work_dir: Path,
) -> None:
    """Build the checked native runner and verify live cocotb parity and invariants."""
    if shutil.which("verilator") is None:
        raise RuntimeError(
            "verilator not found; run inside the frost container:\n"
            "  ./scripts/frost.py run python3 tests/test_native_sim.py --all"
        )
    if not COREMARK_MAIN_C.is_file():
        raise RuntimeError(
            "coremark submodule is not initialized; run:\n"
            "  git submodule update --init --recursive sw/apps/coremark/coremark"
        )

    selected = _selected_cases(ci_only)
    live = {case.name: run_live_cocotb_case(case) for case in selected}
    _compare_native_runs(
        live, ci_only=ci_only, check_checkpoints=check_checkpoints, work_dir=work_dir
    )


def _selected_cases(ci_only: bool) -> list[NativeCase]:
    """Check the required inventory before constructing a dictionary of references."""
    selected = [case for case in NATIVE_CASES.values() if case.ci or not ci_only]
    names = [case.name for case in selected]
    required = {"hello_world_bram", "hello_world_ddr", "coremark_bram"}
    if not ci_only:
        required.add("coremark_ddr")
    require(
        len(names) == len(required) and set(names) == required,
        f"invalid native selection {names}, expected {sorted(required)}",
    )
    return selected


def _compare_native_runs(
    live_cocotb: Mapping[str, ParsedRunResult],
    *,
    ci_only: bool,
    check_checkpoints: bool,
    work_dir: Path,
) -> None:
    """Build the native runner and compare the required cases to the live captures."""
    selected = _selected_cases(ci_only)
    names = [case.name for case in selected]
    threads = _default_threads()
    cores = _effective_cpu_count()
    sim_build = NATIVE_DIR / "sim_build"

    if ci_only:
        checked_bin = (
            sim_build / f"model_t{threads}_a1_s0_x86_64_static" / "frost-native"
        )
        build_args = [
            "make",
            "-C",
            str(NATIVE_DIR),
            "build",
            f"THREADS={threads}",
            f"NUMBER_OF_CPU_CORES={cores}",
            "ASSERTIONS=1",
            "SAVABLE=0",
            "PORTABLE=1",
            "STATIC_RUNTIME=1",
        ]
    else:
        checked_bin = sim_build / f"model_t{threads}_a1_s0_host" / "frost-native"
        build_args = [
            "make",
            "-C",
            str(NATIVE_DIR),
            "build",
            f"THREADS={threads}",
            f"NUMBER_OF_CPU_CORES={cores}",
            "ASSERTIONS=1",
            "SAVABLE=0",
        ]

    t_build = time.monotonic()
    _run_checked(build_args)
    print(
        f"[native] built {checked_bin.parent.name} in {time.monotonic() - t_build:.2f}s",
        flush=True,
    )
    require(checked_bin.is_file(), f"missing compiled binary {checked_bin}")
    if ci_only:
        _verify_static_runtime_linkage(checked_bin)

    retire_log = work_dir / "retire_trace.log"
    compared: set[str] = set()
    for case in selected:
        _run_checked(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "stage-app",
                f"APP={case.app}",
                f"MEM_CONFIG={case.mem_config}",
            ]
        )
        uart_path = work_dir / f"{case.name}.uart"
        json_path = work_dir / f"{case.name}.json"
        app_stage_dir = sim_build / "apps" / f"{case.app}_{case.mem_config}"
        staged_image_sha256 = image_hash(app_stage_dir)
        uart_path.unlink(missing_ok=True)
        json_path.unlink(missing_ok=True)
        t_run = time.monotonic()
        _run_checked(
            [
                str(checked_bin),
                "--mem-dir",
                str(app_stage_dir),
                "--threads",
                str(threads),
                "--expect",
                case.app,
                "--stop",
                case.stop_marker,
                "--drain",
                str(case.drain_cycles),
                "--uart-out",
                str(uart_path),
                "--summary-json",
                str(json_path),
                "--quiet-summary",
            ],
            cwd=work_dir,
        )
        run_elapsed = time.monotonic() - t_run
        require(
            not retire_log.exists(),
            f"{case.name}: unexpected retire_trace.log written in working directory",
        )
        summary = read_summary(json_path)
        uart_bytes = uart_path.read_bytes()
        print(
            f"\n[native] {case.name} completed in {run_elapsed:.2f}s "
            f"(cycles={summary['cycles']}, ticks={summary['coremark_ticks']}, "
            f"uart_bytes={summary['uart_bytes']})",
            flush=True,
        )
        check_case_and_record_comparison(
            case,
            summary,
            uart_bytes,
            live_cocotb,
            compared,
            expected_threads=threads,
            staged_image_sha256=staged_image_sha256,
        )
    assert_all_live_cocotb_cases_compared(compared, live_cocotb, selected=names)

    hello_stage_dir = sim_build / "apps" / "hello_world_bram"
    _verify_thread_cli_bounds(checked_bin, threads, hello_stage_dir, work_dir)
    if ci_only:
        _verify_demo_script_on_binary(checked_bin, threads, hello_stage_dir, work_dir)

    if check_checkpoints:
        savable_bin = sim_build / f"model_t{threads}_a1_s1_host" / "frost-native"
        _run_checked(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "build",
                f"THREADS={threads}",
                f"NUMBER_OF_CPU_CORES={cores}",
                "ASSERTIONS=1",
                "SAVABLE=1",
                "ENABLE_CACHED_TIER=1",
            ]
        )
        for mem_config in ("bram", "ddr"):
            hello_case = NATIVE_CASES[f"hello_world_{mem_config}"]
            _verify_live_hello_checkpoint_replay(
                savable_bin,
                sim_build / "apps" / hello_case.name,
                hello_case,
                live_cocotb[hello_case.name],
                threads=threads,
                work_dir=work_dir / f"checkpoint_{mem_config}",
            )

    verify_runner_assertion_finish_and_split_fail(work_dir / "runner_fault_paths")


def _verify_live_hello_checkpoint_replay(
    savable_bin: Path,
    hello_stage_dir: Path,
    hello_case: NativeCase,
    live_hello: ParsedRunResult,
    *,
    threads: int,
    work_dir: Path,
) -> None:
    """Compare both checkpoint cuts to the same live reference as the cold run."""
    empty_run_dir = work_dir / "restore_only_cwd"
    empty_run_dir.mkdir(parents=True, exist_ok=True)

    # 1. Mid-execution checkpoint before stop marker is printed (--stop ""),
    # restored with --retire-trace and checked against the live cocotb run.
    mid_exec_cycle = max(100, (live_hello.cycles - hello_case.drain_cycles) // 2)
    ckpt_exec = work_dir / "hello_exec.ckpt"
    prefix_exec_json = work_dir / "hello_exec.json"
    prefix_exec_uart = work_dir / "hello_exec.uart"
    restored_exec_uart = work_dir / "hello_exec_restored.uart"
    restored_exec_json = work_dir / "hello_exec_restored.json"
    restored_exec_retire = work_dir / "hello_exec_restored.retire.log"
    _run_checked(
        [
            str(savable_bin),
            "--mem-dir",
            str(hello_stage_dir),
            "--threads",
            str(threads),
            "--max-cycles",
            str(mid_exec_cycle),
            "--stop",
            "",
            "--save",
            str(ckpt_exec),
            "--save-at",
            str(mid_exec_cycle),
            "--summary-json",
            str(prefix_exec_json),
            "--uart-out",
            str(prefix_exec_uart),
            "--quiet-summary",
        ],
        cwd=work_dir,
    )
    require(ckpt_exec.is_file(), "mid-execution checkpoint file was not created")
    prefix = json.loads(prefix_exec_json.read_bytes())
    assert prefix["cycles"] == mid_exec_cycle and prefix["marker_cycle"] is None
    assert prefix["passed"] is False and prefix["failed"] is False

    _run_checked(
        [
            str(savable_bin),
            "--restore",
            str(ckpt_exec),
            "--threads",
            str(threads),
            "--stop",
            hello_case.stop_marker,
            "--drain",
            str(hello_case.drain_cycles),
            "--uart-out",
            str(restored_exec_uart),
            "--summary-json",
            str(restored_exec_json),
            "--retire-trace",
            str(restored_exec_retire),
            "--quiet-summary",
        ],
        cwd=empty_run_dir,
    )
    require(
        not (empty_run_dir / "retire_trace.log").exists(),
        "implicit trace on restore",
    )
    require(
        restored_exec_retire.is_file() and restored_exec_retire.stat().st_size > 0,
        "missing or empty retirement trace after restore",
    )
    restored_exec_summary = read_summary(restored_exec_json)
    restored_exec_bytes = restored_exec_uart.read_bytes()
    assert restored_exec_bytes.startswith(prefix_exec_uart.read_bytes())
    assert restored_exec_summary["marker_cycle"] > mid_exec_cycle
    assert restored_exec_summary["uart_bytes"] > prefix["uart_bytes"]
    assert_program_and_summary_invariants(
        hello_case,
        restored_exec_summary,
        restored_exec_bytes,
        expected_threads=threads,
        expected_advanced_cycles=live_hello.cycles - mid_exec_cycle,
    )
    assert_native_matches_cocotb(
        f"{hello_case.name} (restored mid-exec)",
        restored_exec_summary,
        restored_exec_bytes,
        live_hello,
    )

    # 2. Mid-drain checkpoint after stop marker has already matched.
    mid_drain_cycle = live_hello.cycles - (hello_case.drain_cycles // 2)
    ckpt_drain = work_dir / "hello_drain.ckpt"
    prefix_drain_json = work_dir / "hello_drain.json"
    restored_drain_uart = work_dir / "hello_drain_restored.uart"
    restored_drain_json = work_dir / "hello_drain_restored.json"
    _run_checked(
        [
            str(savable_bin),
            "--mem-dir",
            str(hello_stage_dir),
            "--threads",
            str(threads),
            "--max-cycles",
            str(mid_drain_cycle),
            "--stop",
            hello_case.stop_marker,
            "--drain",
            str(hello_case.drain_cycles),
            "--save",
            str(ckpt_drain),
            "--save-at",
            str(mid_drain_cycle),
            "--summary-json",
            str(prefix_drain_json),
            "--quiet-summary",
        ],
        cwd=work_dir,
    )
    require(ckpt_drain.is_file(), "mid-drain checkpoint file was not created")
    prefix = json.loads(prefix_drain_json.read_bytes())
    assert prefix["cycles"] == mid_drain_cycle
    assert prefix["marker_cycle"] == live_hello.cycles - hello_case.drain_cycles
    assert prefix["passed"] is False and prefix["failed"] is False

    _run_checked(
        [
            str(savable_bin),
            "--restore",
            str(ckpt_drain),
            "--threads",
            str(threads),
            "--stop",
            hello_case.stop_marker,
            "--drain",
            str(hello_case.drain_cycles),
            "--uart-out",
            str(restored_drain_uart),
            "--summary-json",
            str(restored_drain_json),
            "--quiet-summary",
        ],
        cwd=empty_run_dir,
    )
    require(
        not (empty_run_dir / "retire_trace.log").exists(),
        "implicit trace on restore",
    )
    restored_drain_summary = read_summary(restored_drain_json)
    restored_drain_bytes = restored_drain_uart.read_bytes()
    assert restored_drain_summary["marker_cycle"] == prefix["marker_cycle"]
    assert_program_and_summary_invariants(
        hello_case,
        restored_drain_summary,
        restored_drain_bytes,
        expected_threads=threads,
        expected_advanced_cycles=live_hello.cycles - mid_drain_cycle,
    )
    assert_native_matches_cocotb(
        f"{hello_case.name} (restored mid-drain)",
        restored_drain_summary,
        restored_drain_bytes,
        live_hello,
    )

    # 3. --save-at beyond the stop cycle fails nonzero rather than succeeding
    # without writing a checkpoint.
    unreached_ckpt = work_dir / "unreached.ckpt"
    unreached_json = work_dir / "unreached.json"
    unreached = subprocess.run(
        [
            str(savable_bin),
            "--mem-dir",
            str(hello_stage_dir),
            "--threads",
            str(threads),
            "--stop",
            hello_case.stop_marker,
            "--drain",
            str(hello_case.drain_cycles),
            "--save",
            str(unreached_ckpt),
            "--save-at",
            str(live_hello.cycles + 10000),
            "--summary-json",
            str(unreached_json),
            "--quiet-summary",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    require(
        unreached.returncode == 1
        and "--save-at" in unreached.stderr
        and not unreached_ckpt.exists(),
        "missed checkpoint must fail",
    )
    unreached_summary = read_summary(unreached_json)
    require(
        unreached_summary["passed"] is False
        and unreached_summary["failed"] is True
        and unreached_summary["stop_reason"] == "missed_save",
        "missed checkpoint reported an inconsistent result",
    )

    print(
        f"[native] {hello_case.name} restored at cycles {mid_exec_cycle} and "
        f"{mid_drain_cycle}, each ending at cycle {live_hello.cycles} with "
        f"{len(live_hello.uart)} matching UART bytes",
        flush=True,
    )


_SYNTHETIC_FROST_HARNESS_SV = """\
module reorder_buffer (
    input logic i_clk
);
  integer retire_trace_fd;
  // --stats reads the occupancy; this harness keeps three entries in flight.
  logic [5:0] count = 6'd3;
  // --regions reads the head PCs; two instructions retire every cycle, as in the
  // activity signals below.
  logic [63:0] head_pc = 64'h100;
  logic [63:0] head_next_pc = 64'h104;
  initial begin
    retire_trace_fd = $fopen("retire_trace.log", "w");
  end
  always_ff @(posedge i_clk) begin
    if (retire_trace_fd != 0) begin
      $fwrite(retire_trace_fd, "retire\\n");
    end
  end
endmodule

module sub_tomasulo (input logic i_clk);
  reorder_buffer u_rob (.i_clk(i_clk));
endmodule

// --stats activity signals: two instructions and one branch retire every
// cycle.
module cpu_ooo (input logic i_clk);
  logic dbg_trap_taken_q /* verilator public_flat_rd */ = 1'b0;
  logic dbg_rob_commit_reg_valid /* verilator public_flat_rd */ = 1'b1;
  logic dbg_rob_commit_2_reg_valid /* verilator public_flat_rd */ = 1'b1;
  logic [63:0] dbg_rob_commit_reg_pc /* verilator public_flat_rd */ = 64'h100;
  logic [63:0] dbg_rob_commit_2_reg_pc /* verilator public_flat_rd */ = 64'h104;
  logic [1:0] csr_priv = 2'd3;
  // Retire the boot instruction on the second edge after reset.
  always_ff @(posedge i_clk) begin
    dbg_rob_commit_reg_pc <= (frost.post_rst_step == 1 ||
        ($test$plusargs("RESTART_FIRST") && frost.post_rst_step == 6)) ? 0 : 64'h100;
    dbg_rob_commit_2_reg_pc <= ($test$plusargs("RESTART_SECOND") &&
        frost.post_rst_step == 12) ? 0 : 64'h104;
    if (($test$plusargs("RESTART_FIRST") && frost.post_rst_step == 6) ||
        ($test$plusargs("RESTART_SECOND") && frost.post_rst_step == 12)) begin
      if ($test$plusargs("USER_ZERO")) csr_priv <= 2'd0;
      else if ($test$plusargs("SUPERVISOR_ZERO")) csr_priv <= 2'd1;
      else csr_priv <= 2'd3;
    end else csr_priv <= 2'd3;
  end
  logic [1:0] instruction_retired_count = 2'd2;
  logic [1:0] commit_branch_retired_count = 2'd1;
  logic [1:0] commit_branch_mispredict_count = 2'd0;
  sub_tomasulo u_tomasulo (.i_clk(i_clk));
endmodule

module sub_hart (input logic i_clk);
  cpu_ooo cpu_inst (.i_clk(i_clk));
endmodule

module sub_cpu (input logic i_clk);
  sub_hart hart (.i_clk(i_clk));
endmodule

module soc_top;
  wire reset_request_soc = !frost.i_rst_n ||
      ($test$plusargs("SYSTEM_RESET") && frost.post_rst_step == 4);
  logic nic_access_q = 1'b0;
endmodule

module sub_subsystem (input logic i_clk);
  soc_top soc ();
  sub_cpu cpu (.i_clk(i_clk));
endmodule

module frost (
    input logic        i_clk,
    input logic        i_cpu_clk,
    input logic        i_clk_div4,
    input logic        i_rst_n,
    input logic        i_power_on_rst,
    input logic        i_instr_mem_en,
    input logic [ 3:0] i_instr_mem_we,
    input logic [31:0] i_instr_mem_addr,
    input logic [31:0] i_instr_mem_wrdata,
    input logic        i_uart_rx,
    input logic        i_external_interrupt,
    input logic        i_jtag_tck,
    input logic        i_jtag_tms,
    input logic        i_jtag_tdi,
    input logic        i_jtag_trst_n,
    input logic        i_ddr_axi_rst_n,
    input logic        i_nic_tx_clk,
    input logic        i_nic_rx_clk,
    input logic        i_nic_tx_clk_ok,
    input logic        i_nic_rx_clk_ok,
    input logic [ 4:0] i_nic_phy_status,
    input logic        i_nic_rx_raw_valid,
    input logic [63:0] i_nic_rx_raw_data,
    input logic        i_nic_rx_signal_ok,
    input logic        i_nic_1g_tx_clk,
    input logic        i_nic_1g_rx_clk,
    input logic        i_nic_1g_tx_clk_ok,
    input logic        i_nic_1g_rx_clk_ok
);
  logic [2:0] reset_synchronizer_shift_register;
  logic       reset_synchronized;
  logic [2:0] reset_div4_synchronizer_shift_register;
  logic       uart_write_enable_from_cpu;
  logic [7:0] uart_write_data_from_cpu;

  sub_subsystem cpu_and_memory_subsystem (.i_clk(i_clk));

  int unsigned clk_edge_count = 0;
  int unsigned post_rst_step;
  string uart_text;
  initial if (!$value$plusargs("UART_STREAM=%s", uart_text)) uart_text = "";
  string pass_text = "Hello, world!\\n<<PASS>>TAIL\\n";
  string report;
  initial void'($value$plusargs("REPORT=%s", report));

  // The split PASS test saves with both containers populated and checks
  // their contents after the cut, as the AXI monitors do with live traffic.
  localparam logic [95:0] First = 96'h12345678_90abcdef_13579bdf;
  localparam int Line = 32'h8000_0040;
  logic [95:0] pending[$];
  logic [95:0] shadow[int];
  always @(posedge i_clk) begin
    if (i_rst_n && $test$plusargs("SPLIT_PASS_MARKER")) begin
      case (post_rst_step)
        0: begin
          pending.push_back(First);
          pending.push_back(~First);
          shadow[Line] = ~First;
        end
        38: begin
          assert (pending.size() == 2 && pending[0] == First && pending[1] == ~First)
          else $error("checkpoint lost queue entries");
          assert (shadow.exists(Line) != 0 && shadow[Line] == ~First)
          else $error("checkpoint lost associative array entry");
        end
        default: ;
      endcase
    end
  end

  always_ff @(posedge i_clk) begin
    clk_edge_count <= clk_edge_count + 1;
    if ($test$plusargs("CHECK_ARMING_BOUNDARY")) begin
      assert (clk_edge_count >= 18)
      else $error("tripped_before_arming");
    end
    if ($test$plusargs("FORCE_EARLY_ARMED_FAIL") && clk_edge_count == 18) begin
      assert (clk_edge_count != 18)
      else $error("tripped_at_edge_18");
    end
    if (!i_rst_n) begin
      post_rst_step <= 0;
      uart_write_enable_from_cpu <= 1'b0;
      uart_write_data_from_cpu <= 8'h00;
    end else begin
      post_rst_step <= post_rst_step + 1;
      uart_write_enable_from_cpu <= 1'b0;
      if ($test$plusargs("FORCE_ASSERT_FAIL")) begin
        case (post_rst_step)
          0: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "O";
          end
          1: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "K";
          end
          2: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= 8'h0a;
          end
          3: begin
            assert (post_rst_step != 3)
            else $error("forced_rtl_assertion");
          end
          default: ;
        endcase
      end else if ($test$plusargs("CHECK_ARMING_BOUNDARY")) begin
        case (post_rst_step)
          0: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "O";
          end
          1: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "K";
          end
          2: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= 8'h0a;
          end
          default: ;
        endcase
      end else if ($test$plusargs("FORCE_FINISH")) begin
        case (post_rst_step)
          0: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "B";
          end
          1: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "Y";
          end
          2: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "E";
          end
          3: $finish;
          default: ;
        endcase
      end else if (post_rst_step < uart_text.len()) begin
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= uart_text[post_rst_step];
      end else if ($test$plusargs("LATE_UART") && post_rst_step == 10007) begin
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= "X";
      end else if ($test$plusargs("LATE_ASSERT") && post_rst_step == 10008) begin
        assert (post_rst_step != 10008) else $error("assertion_at_drain_boundary");
      end else if ($test$plusargs("FINISH_AFTER_UART")) begin
        $finish;
      end else if (post_rst_step < report.len()) begin
        uart_write_enable_from_cpu <= 1'b1;
        uart_write_data_from_cpu <= report[post_rst_step];
      end else if ($test$plusargs("SPLIT_PASS_MARKER")) begin
        if (post_rst_step < 21) begin
          uart_write_enable_from_cpu <= 1'b1;
          uart_write_data_from_cpu <= pass_text[post_rst_step];
        end else if (post_rst_step >= 34 && post_rst_step < 40 &&
                     (post_rst_step == 34 || !$test$plusargs("END_AT_PASS"))) begin
          uart_write_enable_from_cpu <= 1'b1;
          uart_write_data_from_cpu <= pass_text[post_rst_step - 13];
        end
      end else if ($test$plusargs("SPLIT_FAIL_MARKER")) begin
        case (post_rst_step)
          0: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "<";
          end
          1: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "<";
          end
          2: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "F";
          end
          3: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "A";
          end
          4: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "I";
          end
          5: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= "L";
          end
          6: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= ">";
          end
          7: begin
            uart_write_enable_from_cpu <= 1'b1;
            uart_write_data_from_cpu <= ">";
          end
          default: ;
        endcase
      end
    end
  end
endmodule
"""


def verify_runner_assertion_finish_and_split_fail(work_dir: Path) -> None:
    """Check arming, faults, checkpoint saves and restores, and UART order."""
    work_dir.mkdir(parents=True, exist_ok=True)
    harness_sv = work_dir / "frost_fault_harness.sv"
    harness_sv.write_text(_SYNTHETIC_FROST_HARNESS_SV, encoding="utf-8")
    interrupt_shim = work_dir / "interrupt_checkpoint.cpp"
    interrupt_shim.write_text(
        """\
#include <csignal>
#include <cstdlib>

extern "C" int __real_mkstemp(char *);

extern "C" int __wrap_mkstemp(char *path)
{
    int fd = __real_mkstemp(path);
    if (fd >= 0 && std::getenv("FROST_TEST_INTERRUPT_CHECKPOINT") != nullptr)
        std::raise(SIGTERM);
    return fd;
}
""",
        encoding="ascii",
    )

    mdir = work_dir / "obj_dir"
    bin_path = mdir / "frost-native-fault-test"
    cores = max(1, min(4, _effective_cpu_count()))
    _run_checked(
        [
            "verilator",
            "--cc",
            "--exe",
            "--top-module",
            "frost",
            "--prefix",
            "Vtop",
            "-o",
            "frost-native-fault-test",
            "--Mdir",
            str(mdir),
            str(NATIVE_VLT),
            str(harness_sv),
            "--timescale",
            "1ns/1ps",
            "-Wno-UNUSED",
            "--assert",
            "+define+FROST_SIM_ASSERTIONS",
            "--savable",
            "-FI",
            str(NATIVE_CHECKPOINT_SERIALIZERS),
            "-LDFLAGS",
            "-lcrypto -Wl,--wrap=mkstemp",
            "-CFLAGS",
            "-std=c++17 -Wall -Wextra -DFROST_COMPILED_THREADS=1 "
            "-DFROST_NATIVE_ASSERTIONS -DFROST_NATIVE_SAVABLE",
            str(NATIVE_MAIN_CPP),
            str(SIM_ASSERTIONS_CPP),
            str(interrupt_shim),
        ],
        cwd=work_dir,
    )
    source = hashlib.sha256(
        harness_sv.read_bytes()
        + NATIVE_MAIN_CPP.read_bytes()
        + NATIVE_CHECKPOINT_SERIALIZERS.read_bytes()
        + interrupt_shim.read_bytes()
    )
    model = hashlib.sha256((mdir / "Vtop.mk").read_bytes())
    (mdir / "checkpoint_build.h").write_text(
        f'#define FROST_SOURCE_SHA256 "{source.hexdigest()}"\n'
        f'#define FROST_MODEL_SHA256 "{model.hexdigest()}"\n',
        encoding="ascii",
    )
    _run_checked(
        ["make", "-C", str(mdir), "-f", "Vtop.mk", f"-j{cores}"],
        cwd=work_dir,
    )

    mdir_a0 = work_dir / "obj_dir_a0"
    bin_a0_path = mdir_a0 / "frost-native-fault-test-a0"
    _run_checked(
        [
            "verilator",
            "--cc",
            "--exe",
            "--top-module",
            "frost",
            "--prefix",
            "Vtop",
            "-o",
            "frost-native-fault-test-a0",
            "--Mdir",
            str(mdir_a0),
            str(NATIVE_VLT),
            str(harness_sv),
            "--timescale",
            "1ns/1ps",
            "-Wno-UNUSED",
            "-CFLAGS",
            "-std=c++17 -Wall -Wextra -DFROST_COMPILED_THREADS=1",
            str(NATIVE_MAIN_CPP),
            str(SIM_ASSERTIONS_CPP),
        ],
        cwd=work_dir,
    )
    _run_checked(
        ["make", "-C", str(mdir_a0), "-f", "Vtop.mk", f"-j{cores}"],
        cwd=work_dir,
    )

    mem_dir = work_dir / "mem"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "sw.mem").write_text("00000000\n", encoding="utf-8")
    (mem_dir / "sw64.mem").write_text("0000000000000000\n", encoding="utf-8")
    (mem_dir / "sw_ddr.mem").write_text("00000000\n", encoding="utf-8")

    # 1. Checked build (ASSERTIONS=1): assertions stay off across the first 18
    # reset rising edges (0..17), arm via frost_sim_assertions_enable() after
    # edge 17, and are recorded as enabled after reset in both summaries.
    boundary_json = work_dir / "arming_boundary.json"
    boundary_proc = subprocess.run(
        [
            str(bin_path),
            "--mem-dir",
            str(mem_dir),
            "--stop",
            "OK\n",
            "--summary-json",
            str(boundary_json),
            "+CHECK_ARMING_BOUNDARY",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    require(
        "tripped_before_arming" not in (boundary_proc.stderr + boundary_proc.stdout)
        and "RTL assertions   : enabled after reset" in boundary_proc.stderr,
        f"unexpected reset assertion boundary: {boundary_proc}",
    )
    boundary_summary = read_summary(boundary_json)
    require(
        boundary_summary["stop_reason"] == "custom_marker"
        and boundary_summary["passed"] is False
        and boundary_summary["failed"] is False
        and boundary_summary["assertions_compiled"] is True
        and boundary_summary["assertions_armed"] is True,
        f"invalid boundary result: {boundary_summary}",
    )

    # --stats: cumulative counts every --stats-interval cycles from reset
    # release (cycle 20) and a final line.
    stats_path = work_dir / "activity.stats"
    subprocess.run(
        [
            str(bin_path),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "70",
            "--stop",
            "",
            "--quiet-summary",
            "--stats",
            str(stats_path),
            "--stats-interval",
            "30",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    stats_lines = stats_path.read_text(encoding="utf-8").splitlines()
    require(
        [line.split()[0] for line in stats_lines]
        == ["cycle=30", "cycle=60", "cycle=70"],
        f"unexpected stats samples: {stats_lines}",
    )
    final_stats = dict(item.split("=") for item in stats_lines[-1].split())
    require(
        final_stats["final"] == "1"
        and final_stats["instructions"] == str(2 * 50)
        and final_stats["retired2"] == "50"
        and final_stats["retired0"] == "0"
        and final_stats["branches"] == "50"
        and final_stats["mispredicts"] == "0"
        and final_stats["rob_occupancy_sum"] == str(3 * 50),
        f"invalid final counters: {final_stats}",
    )

    # Right after edge 17 arms checks, an assertion on edge 18 (still in reset
    # before i_rst_n releases on edge 19) trips immediately.
    early_json = work_dir / "early_armed_fail.json"
    early_proc = subprocess.run(
        [
            str(bin_path),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "100",
            "--summary-json",
            str(early_json),
            "--quiet-summary",
            "+FORCE_EARLY_ARMED_FAIL",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    require(
        early_proc.returncode == 1
        and "tripped_at_edge_18" in (early_proc.stderr + early_proc.stdout),
        f"expected armed assertion on edge 18: {early_proc}",
    )
    early_summary = read_summary(early_json)
    require(
        early_summary["passed"] is False
        and early_summary["failed"] is True
        and early_summary["assertions_compiled"] is True
        and early_summary["assertions_armed"] is True,
        f"invalid early assertion result: {early_summary}",
    )

    # Forced RTL assertion failure after reset writes --uart-out and
    # --summary-json, records assertions_armed=true, and exits 1.
    assert_uart = work_dir / "assert_fail.uart"
    assert_json = work_dir / "assert_fail.json"
    assert_proc = subprocess.run(
        [
            str(bin_path),
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            "100",
            "--uart-out",
            str(assert_uart),
            "--summary-json",
            str(assert_json),
            "+FORCE_ASSERT_FAIL",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    require(
        assert_proc.returncode == 1
        and "forced_rtl_assertion" in (assert_proc.stderr + assert_proc.stdout)
        and "RTL assertions   : enabled after reset" in assert_proc.stderr
        and assert_uart.read_bytes() == b"OK\n",
        f"expected forced RTL failure after OK: {assert_proc}",
    )
    assert_summary = read_summary(assert_json)
    require(
        assert_summary["passed"] is False
        and assert_summary["failed"] is True
        and assert_summary["assertions_compiled"] is True
        and assert_summary["assertions_armed"] is True
        and assert_summary["uart_bytes"] == 3,
        f"invalid forced assertion result: {assert_summary}",
    )

    # 2. +verilator+noassert and --no-assert keep assertions off for the whole run,
    # and ASSERTIONS=0 builds never compile or enable assertions.
    for idx, disable_flag in enumerate(("+verilator+noassert", "--no-assert")):
        noassert_json = work_dir / f"noassert_{idx}.json"
        noassert_proc = subprocess.run(
            [
                str(bin_path),
                "--mem-dir",
                str(mem_dir),
                "--stop",
                "OK\n",
                "--drain",
                "5",
                "--summary-json",
                str(noassert_json),
                "+FORCE_ASSERT_FAIL",
                disable_flag,
            ],
            cwd=work_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        noassert_summary = read_summary(noassert_json)
        require(
            "RTL assertions   : disabled\n" in noassert_proc.stderr
            and noassert_summary["stop_reason"] == "custom_marker"
            and noassert_summary["passed"] is False
            and noassert_summary["failed"] is False
            and noassert_summary["assertions_compiled"] is True
            and noassert_summary["assertions_armed"] is False,
            f"invalid {disable_flag} result: {noassert_summary}",
        )

    a0_json = work_dir / "assertions_zero.json"
    a0_proc = subprocess.run(
        [
            str(bin_a0_path),
            "--mem-dir",
            str(mem_dir),
            "--stop",
            "OK\n",
            "--drain",
            "5",
            "--summary-json",
            str(a0_json),
            "+FORCE_ASSERT_FAIL",
            "+CHECK_ARMING_BOUNDARY",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    a0_summary = read_summary(a0_json)
    require(
        "RTL assertions   : disabled (not compiled)" in a0_proc.stderr
        and a0_summary["stop_reason"] == "custom_marker"
        and a0_summary["passed"] is False
        and a0_summary["failed"] is False
        and a0_summary["assertions_compiled"] is False
        and a0_summary["assertions_armed"] is False,
        f"invalid ASSERTIONS=0 result: {a0_summary}",
    )

    # 3. --stop "" combined with an HDL $finish exits 1 with passed=false.
    finish_uart = work_dir / "finish.uart"
    finish_json = work_dir / "finish.json"
    finish_proc = subprocess.run(
        [
            str(bin_path),
            "--mem-dir",
            str(mem_dir),
            "--stop",
            "",
            "--max-cycles",
            "100",
            "--uart-out",
            str(finish_uart),
            "--summary-json",
            str(finish_json),
            "--quiet-summary",
            "+FORCE_FINISH",
        ],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    finish_summary = read_summary(finish_json)
    require(
        finish_proc.returncode == 1
        and "Error: simulation terminated early via HDL $finish at cycle "
        in finish_proc.stderr
        and finish_uart.read_bytes() == b"BYE"
        and finish_summary["stop_reason"] == "hdl_finish"
        and finish_summary["passed"] is False
        and finish_summary["failed"] is True
        and finish_summary["assertions_armed"] is True,
        f"invalid HDL finish result: {finish_summary}",
    )

    # 4. A FAIL completed after restore takes precedence even when the last
    # byte also completes the requested stop. The prefix was checked.
    split_ckpt = work_dir / "split_fail.ckpt"
    _run_checked(
        [
            str(bin_path),
            "--mem-dir",
            str(mem_dir),
            "--stop",
            "",
            "--max-cycles",
            "25",
            "--save",
            str(split_ckpt),
            "--save-at",
            "25",
            "--quiet-summary",
            "+SPLIT_FAIL_MARKER",
        ],
        cwd=work_dir,
    )
    require(split_ckpt.is_file(), "missing split failure checkpoint")

    restore_cwd = work_dir / "split_restore_cwd"
    restore_cwd.mkdir(parents=True, exist_ok=True)
    split_uart = work_dir / "split_fail.uart"
    split_json = work_dir / "split_fail.json"
    split_proc = subprocess.run(
        [
            str(bin_path),
            "--restore",
            str(split_ckpt),
            "--stop",
            "<<FAIL>>",
            "--max-cycles",
            "100",
            "--uart-out",
            str(split_uart),
            "--summary-json",
            str(split_json),
            "--quiet-summary",
            "+SPLIT_FAIL_MARKER",
        ],
        cwd=restore_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    split_summary = read_summary(split_json)
    require(
        split_proc.returncode == 1
        and split_uart.read_bytes() == b"<<FAIL>>"
        and split_summary["stop_reason"] == "uart_failure"
        and split_summary["passed"] is False
        and split_summary["failed"] is True
        and split_summary["assertions_armed"] is True
        and split_summary["advanced_cycles"] == 4,
        f"missed failure across restore: {split_summary}",
    )

    # The final '>' arrives after a gap. A partial marker cannot stop the run.
    for max_cycles, drain, expected_cycles, expected_uart in (
        (55, 0, 55, b"Hello, world!\n<<PASS>"),
        (57, 5, 57, b"Hello, world!\n<<PASS>>T"),
        (100, 0, 56, b"Hello, world!\n<<PASS>>"),
        (100, 5, 61, b"Hello, world!\n<<PASS>>"),
    ):
        pass_json = work_dir / f"split_pass_{max_cycles}_{drain}.json"
        pass_uart = pass_json.with_suffix(".uart")
        pass_ckpt = pass_json.with_suffix(".ckpt")
        pass_proc = subprocess.run(
            [
                str(bin_path),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                str(max_cycles),
                "--drain",
                str(drain),
                "--uart-out",
                str(pass_uart),
                "--summary-json",
                str(pass_json),
                "--save",
                str(pass_ckpt),
                "--save-at",
                "0",
                "+SPLIT_PASS_MARKER",
                *(["+END_AT_PASS"] if max_cycles == 100 else []),
            ],
            cwd=work_dir,
            capture_output=True,
            timeout=30,
            check=False,
        )
        passed = max_cycles == 100
        pass_summary = read_summary(pass_json)
        require(
            pass_proc.returncode == (0 if passed else 1)
            and pass_proc.stdout == pass_uart.read_bytes() == expected_uart
            and pass_summary["cycles"] == expected_cycles
            and pass_summary["marker_cycle"] == (56 if max_cycles >= 56 else None)
            and pass_summary["passed"] is passed
            and pass_summary["failed"] is not passed
            and pass_summary["stop_reason"] == ("marker" if passed else "timeout")
            and pass_summary["verdict_check_cycles"]
            == (VERDICT_CHECK_CYCLES - drain if passed else 0)
            and pass_ckpt.exists() is passed,
            f"invalid split PASS result: {pass_summary}",
        )
        if not passed:
            reason = "drain not completed" if max_cycles >= 56 else "not reached"
            assert (
                f"stop marker '<<PASS>>' {reason} within {max_cycles} cycles".encode()
                in pass_proc.stderr
            )

    _verify_expected_stop_options(bin_path, mem_dir, work_dir)
    _verify_stop_reasons(bin_path, mem_dir, work_dir)
    _verify_checkpoint_replay(bin_path, mem_dir, work_dir)
    _verify_demo_uart_summary_order(bin_path, mem_dir, work_dir)


def _verify_expected_stop_options(binary: Path, mem_dir: Path, work_dir: Path) -> None:
    """Reject a conflicting workload and stop before producing run output."""
    capture = work_dir / "incompatible_stop.uart"
    summary = work_dir / "incompatible_stop.json"
    checkpoint = work_dir / "incompatible_stop.ckpt"
    for app, marker, conflicting_stops in (
        ("hello_world", "Hello, world!", ("DIAGNOSTIC", "", "<<PASS>>", None)),
        ("coremark", "<<PASS>>", ("DIAGNOSTIC", "", "Hello, world!")),
    ):
        for stop in conflicting_stops:
            stop_args = ["--stop", stop] if stop is not None else []
            proc = subprocess.run(
                [
                    str(binary),
                    "--mem-dir",
                    str(mem_dir),
                    "--max-cycles",
                    "100",
                    "--uart-out",
                    str(capture),
                    "--summary-json",
                    str(summary),
                    "--save",
                    str(checkpoint),
                    *stop_args,
                    "--expect",
                    app,
                    "+UART_STREAM=DIAGNOSTIC",
                ],
                cwd=work_dir,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            require(
                proc.returncode == 2
                and f"--expect {app} requires --stop '{marker}'" in proc.stderr
                and not proc.stdout,
                f"expected a CLI error for --expect {app} with stop {stop!r}: {proc}",
            )
            require(
                not any(path.exists() for path in (capture, summary, checkpoint)),
                f"incompatible --expect {app} and stop {stop!r} produced run output",
            )


def _verify_stop_reasons(binary: Path, mem_dir: Path, work_dir: Path) -> None:
    """Check terminal UART and publication of implicit checkpoints."""
    path = work_dir / "verdict.json"
    capture = work_dir / "verdict.uart"
    saves = work_dir / "implicit-saves"
    saves.mkdir()
    destination = saves / "verdict.ckpt"

    def run(
        reason: str,
        status: int,
        uart: str,
        *args: str,
        interrupt_checkpoint: bool = False,
    ) -> dict[str, Any]:
        path.unlink(missing_ok=True)
        capture.unlink(missing_ok=True)
        proc = subprocess.run(
            [
                str(binary),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                "2000",
                "--summary-json",
                str(path),
                "--uart-out",
                str(capture),
                "+UART_STREAM=" + uart,
                *args,
            ],
            cwd=work_dir,
            env=dict(os.environ, FROST_TEST_INTERRUPT_CHECKPOINT="1")
            if interrupt_checkpoint
            else None,
            capture_output=True,
            timeout=30,
            check=False,
        )
        summary = read_summary(path)
        require(
            proc.returncode == status and summary["stop_reason"] == reason,
            f"expected {reason} ({status}), got {summary} {proc.stderr!r}",
        )
        require(
            summary["passed"] is (reason == "marker")
            and summary["failed"] is (status != 0),
            f"inconsistent result: {summary}",
        )
        require(
            reason == "hdl_finish"
            or b"terminated early via HDL $finish" not in proc.stderr,
            f"unexpected HDL finish diagnostic for {reason}: {proc.stderr!r}",
        )
        require(summary["coremark_ticks"] is None, f"unexpected score: {summary}")
        return summary

    def reject_save(reason: str, uart: str, *args: str) -> dict[str, Any]:
        summary = run(reason, 1, uart, *args, "--save", str(destination))
        require(not list(saves.iterdir()), f"{reason} left checkpoint files in {saves}")
        return summary

    # Only one UART verdict. The first replay precedes PASS and the
    # second-slot replay falls in the verdict observation window.
    stream = "<<PASS>>"
    for probe in ("+RESTART_FIRST", "+RESTART_SECOND"):
        reject_save("program_restart", stream, probe)
        run("marker", 0, stream, probe, "+SUPERVISOR_ZERO")
        run("marker", 0, stream, probe, "+USER_ZERO")
    run("marker", 0, stream, "+RESTART_FIRST", "+SYSTEM_RESET")
    entry_ckpt = str(work_dir / "entry.ckpt")
    for cut in ("25", "28"):
        run(
            "checkpoint",
            0,
            stream,
            "+RESTART_FIRST",
            "--stop",
            "",
            "--save",
            entry_ckpt,
            "--save-at",
            cut,
            "--max-cycles",
            cut,
        )
        run("program_restart", 1, stream, "+RESTART_FIRST", "--restore", entry_ckpt)

    # The harness writes one byte per cycle, so a drain of one includes the
    # first CR at the measured endpoint and leaves subsequent bytes to observation.
    for tail, drain in (
        ("", 0),
        ("\n", 0),
        ("\r", 0),
        ("\r\n", 1),
        ("\r\r", 1),
        ("\r\r\n", 1),
        ("\r\r\n", 2),
        ("\r\n\n", 0),
        ("\r\r\r\n", 0),
    ):
        stream = "<<PASS>>" + tail
        summary = run("marker", 0, stream, "--drain", str(drain))
        uart = capture.read_bytes()
        require(uart == stream.encode(), f"unexpected UART for {stream!r}: {uart!r}")
        check_completion(
            repr(stream), summary, uart, drain=drain, check=VERDICT_CHECK_CYCLES - drain
        )

    for label in (
        "ALULAT ",
        "FA ",
        "FPLAT ",
        "LDLAT ",
        "ok9 ",
        "vec_uncached_test checks=339 ",
        "label\t",
        "label\v",
        "label\f",
        "label\x1c",
    ):
        run("marker", 0, label + "<<PASS>>\r\n")

    # With an eight-byte PASS, step 8 samples the marker. Step 10008
    # samples the final drain byte and evaluates assertions on that edge.
    from native_benchmark_runner import UART_DRAIN_CYCLES

    assert UART_DRAIN_CYCLES == 10_000
    limit = ("--max-cycles", "11000")
    window = (*limit, "--drain", str(UART_DRAIN_CYCLES))
    for flag, reason in (
        ("+LATE_UART", "invalid_verdict"),
        ("+LATE_ASSERT", "hdl_error"),
    ):
        run("marker", 0, "<<PASS>>", flag, *limit)
        late = run(reason, 1, "<<PASS>>", flag, *window)
        assert late["assertions_armed"] is True
        assert late["cycles"] - late["marker_cycle"] == (
            10000 if flag == "+LATE_UART" else 9999
        )
        if flag == "+LATE_UART":
            assert capture.read_bytes() == b"<<PASS>>X"

    run("capture", 0, "", "--stop", "", "--max-cycles", "10")
    reject_save("timeout", "", "--max-cycles", "10")
    timed_out_check = reject_save("timeout", "<<PASS>>", "--max-cycles", "30")
    require(
        timed_out_check["verdict_check_cycles"] == 1,
        f"expected a cut during verdict observation: {timed_out_check}",
    )
    run("capture", 0, _sample_coremark_uart(123).decode(), "--stop", "")
    run("invalid_verdict", 1, "<<PASS>>", "--expect", "coremark")
    report = _sample_coremark_uart(123).decode()
    for corrupt in (
        report[:-2],
        report[:-1],
        report[:-1] + "\r\n",
        report.replace("0x1fd7", "0x1fd70"),
        report.replace("<<PASS>>", "embedded<<PASS>>"),
        report.replace("<<PASS>>", "label <<PASS>>"),
        report.replace("Baremetal", "extra\r\nBaremetal"),
        *invalid_native_reports(report).values(),
    ):
        reject_save("invalid_verdict", corrupt, "--expect", "coremark")
    run("invalid_verdict", 1, "bogus<<PASS>>")
    run("invalid_verdict", 1, "ERROR!\n<<PASS>>")
    run("invalid_verdict", 1, "<<PASS>>\n<<PASS>>")
    banner = "\r\r\n=== store-stream benchmark ===\r\r\n"
    run("marker", 0, banner + "<<PASS>>", "--runs", "2")
    restart = banner + "FROST_STORE_BENCH cbo_zero l2\r\r\n" + banner
    reject_save("uart_failure", restart + "<<PASS>>")
    require(
        b"<<PASS>>" not in capture.read_bytes(), "runner waited for PASS after restart"
    )
    # A diagnostic checkpoint can include the restart before PASS checking begins.
    replay = str(work_dir / "restart.ckpt")
    stream = restart + "checks\n<<PASS>>"
    run("custom_marker", 0, stream, "--stop", "checks", "--save", replay)
    run("uart_failure", 1, stream, "--restore", replay)
    run("invalid_verdict", 1, "", "+SPLIT_PASS_MARKER")
    for tail in ("\r\r\nX", "\r \n", " ", "\t", "\nlabel <<PASS>>"):
        reject_save("invalid_verdict", "<<PASS>>" + tail)
    hello = run(
        "marker",
        0,
        HELLO_LINE.decode(),
        "--expect",
        "hello_world",
        "--stop",
        "Hello, world!",
        "--drain",
        "2",
    )
    uart = capture.read_bytes()
    require(uart == HELLO_LINE, f"invalid greeting: {uart!r}")
    check_completion("hello_world", hello, uart, drain=2, check=0)
    # This stop has a drain but no separate observation window.
    reject_save(
        "invalid_verdict",
        HELLO_LINE.decode() + "X",
        "--stop",
        "Hello, world!",
        "--drain",
        "8",
    )
    for failure in ("<<FAIL>>", "<<TRAP>>"):
        reject_save("uart_failure", "<<PASS>>\r" + failure)
    for drain in (0, 8, 50):
        run("uart_failure", 1, "<<PASS>><<FAIL>>", "--drain", str(drain))
        require(capture.read_bytes() == b"<<PASS>><<FAIL>>", "lost trailing failure")
    coincident = reject_save("uart_failure", "<<PASS>><<FAIL>>", "+FINISH_AFTER_UART")
    require(
        coincident["verdict_check_cycles"] == len("<<FAIL>>") - 1
        and capture.read_bytes() == b"<<PASS>><<FAIL>>",
        f"expected HDL finish on the final failure byte: {coincident}",
    )

    # Draining for the full observation window leaves staging until after the
    # verdict. Signal from mkstemp before the staged checkpoint can be published.
    for prior in (None, b"prior checkpoint"):
        if prior is not None:
            destination.write_bytes(prior)
        interrupted = run(
            "interrupted",
            128 + signal.SIGTERM,
            report,
            "--expect",
            "coremark",
            "--drain",
            str(COREMARK_CHECK_CYCLES),
            "--save",
            str(destination),
            interrupt_checkpoint=True,
        )
        require(
            interrupted["verdict_check_cycles"] == 0
            and interrupted["cycles"]
            == interrupted["marker_cycle"] + COREMARK_CHECK_CYCLES
            and capture.read_bytes() == report.encode("ascii"),
            f"expected an interrupt after verdict observation: {interrupted}",
        )
        require(
            list(saves.iterdir()) == ([] if prior is None else [destination]),
            f"interrupted save left unexpected files in {saves}",
        )
        if prior is not None:
            require(
                destination.read_bytes() == prior,
                "interrupted save replaced checkpoint",
            )
            destination.unlink()

    # Save in the middle of FAIL during the drain and resume the same stream.
    stream = "<<PASS>><<FAIL>>"
    checkpoint = str(work_dir / "during_fail.ckpt")
    args = ("--drain", "40")
    prefix = run(
        "checkpoint",
        0,
        stream,
        *args,
        "--max-cycles",
        "33",
        "--save",
        checkpoint,
        "--save-at",
        "33",
    )
    require(prefix["marker_cycle"] == 29, "checkpoint preceding the PASS")
    run("uart_failure", 1, stream, *args, "--restore", checkpoint)
    require(capture.read_bytes() == stream.encode(), "restore lost the failure prefix")

    # The clean save retains the measured endpoint before the doubled CRLF.
    # Restoring that completed checkpoint cannot supply another successful run.
    completed = str(work_dir / "completed.ckpt")
    stream = "<<PASS>>\r\r\n"
    _run_checked(
        [
            str(binary),
            "--mem-dir",
            str(mem_dir),
            "--save",
            completed,
            "+UART_STREAM=" + stream,
        ],
        cwd=work_dir,
    )
    restored = reject_save("no_progress", stream, "--restore", completed)
    require(restored["advanced_cycles"] == 0, "expected an already completed stop")
    require(capture.read_bytes() == b"<<PASS>>", "save included observation UART")


def _verify_checkpoint_replay(binary: Path, mem_dir: Path, work_dir: Path) -> None:
    """Check save failures, checkpoint integrity and stop inheritance on replay."""
    custom, success = "world!", "<<PASS>>"
    snapshot = work_dir / "stream.ckpt"
    summary = work_dir / "stream.json"

    def run(
        *args: str,
        status: int = 0,
        exe: Path = binary,
        stimulus: str = "+SPLIT_PASS_MARKER",
    ) -> dict[str, Any]:
        summary.unlink(missing_ok=True)
        proc = subprocess.run(
            [str(exe), "--summary-json", str(summary), stimulus, *args],
            cwd=work_dir,
            capture_output=True,
            timeout=30,
            check=False,
        )
        result = json.loads(summary.read_bytes()) if summary.exists() else {}
        assert proc.returncode == status, (args, result, proc.stderr)
        if status == 2:
            assert not result and not proc.stdout
            return {"error": proc.stderr.decode()}
        assert result
        return {**result, "stdout": proc.stdout, "stderr": proc.stderr}

    def save(cut: int, marker: str, drain: int, *extra: str) -> dict[str, Any]:
        snapshot.unlink(missing_ok=True)
        result = run(
            "--mem-dir",
            str(mem_dir),
            "--max-cycles",
            str(cut),
            "--stop",
            marker,
            "--drain",
            str(drain),
            "--save",
            str(snapshot),
            "--save-at",
            str(cut),
            *extra,
        )
        assert snapshot.is_file() and result["cycles"] == cut
        assert result["failed"] is False
        return result

    # A failed rename must leave no temporary file, even under a unique name.
    destination = work_dir / "saves" / "existing"
    destination.mkdir(parents=True)
    diagnostic_args = ("--mem-dir", str(mem_dir), "--stop", "", "--max-cycles", "20")
    failed_save = run(*diagnostic_args, "--save", str(destination), status=2)
    assert "rename" in failed_save["error"]
    assert list(destination.parent.iterdir()) == [destination]
    sibling = destination / "run.ckpt.tmp"
    sibling.write_bytes(b"another writer")
    clean = run(*diagnostic_args, "--save", str(destination / "run.ckpt"))
    assert not clean["failed"] and (destination / "run.ckpt").is_file()
    assert sibling.read_bytes() == b"another writer"

    # A PASS marker alone cannot authorize a save if CoreMark's CRC is wrong.
    report = _sample_coremark_uart(123).decode("ascii")
    report_args = (
        "--mem-dir",
        str(mem_dir),
        "--save",
        str(snapshot),
        "--expect",
        "coremark",
        "--stop",
        "<<PASS>>",
    )
    good = run(*report_args, stimulus=f"+REPORT={report}")
    assert good["coremark_ticks"] == 123 and snapshot.is_file()
    original = snapshot.read_bytes()
    bad_report = report.replace("0x1fd7", "0x1fd6")
    bad = run(*report_args, stimulus=f"+REPORT={bad_report}", status=1)
    assert b"CoreMark validation or reference CRC check failed" in bad["stderr"]
    assert bad["failed"] and not bad["passed"] and snapshot.read_bytes() == original

    restore = ("--restore", str(snapshot), "--max-cycles", "100")
    for marker in (custom, ""):
        prefix = save(57, marker, 50)
        assert prefix["marker_cycle"] == (34 if marker else None)
        assert prefix["stdout"] == b"Hello, world!\n<<PASS>>T"
        assert prefix["passed"] is False
        # PASS ended at 56. No later byte completes another PASS.
        changed = run(*restore, "--stop", success, "--drain", "10", status=1)
        assert changed["stdout"] == b"AIL\n"
        assert changed["cycles"] == 100 and changed["advanced_cycles"] == 43
        assert changed["marker_cycle"] is None and changed["passed"] is False
        assert changed["failed"] is True

    save(57, custom, 50)
    continued = run(*restore, "--stop", custom, "--drain", "50")
    assert continued["marker_cycle"] == 34 and continued["cycles"] == 84
    assert continued["assertions_armed"] is True
    assert (
        continued["advanced_cycles"] == 27
        and continued["stop_reason"] == "custom_marker"
    )
    assert continued["passed"] is False and continued["failed"] is False
    different_drain = run(*restore, "--stop", custom, "--drain", "10", status=1)
    assert different_drain["marker_cycle"] is None
    # The first A belongs to PASS. Only the A in TAIL can start a new drain.
    repeated = run(*restore, "--stop", "A", "--drain", "10")
    assert repeated["marker_cycle"] == 58 and repeated["advanced_cycles"] == 11
    diagnostic = run(*restore, "--stop", "")
    assert diagnostic["cycles"] == 100 and diagnostic["marker_cycle"] is None
    assert diagnostic["passed"] is False and diagnostic["failed"] is False

    # A changed marker can start before the cut if it ends on a new byte.
    tail = run(*restore, "--stop", "TAIL", "--drain", "2")
    assert tail["marker_cycle"] == 60 and tail["advanced_cycles"] == 5
    restore_terminal = (*restore, "+END_AT_PASS")
    save(55, custom, 50, "+END_AT_PASS")
    split = run(*restore_terminal, "--stop", success, "--drain", "10")
    assert split["marker_cycle"] == 56 and split["cycles"] == 66
    assert split["advanced_cycles"] == 11 and split["passed"] is True

    cut_at_marker = save(56, success, 0, "+END_AT_PASS")
    assert (
        cut_at_marker["stop_reason"] == "checkpoint"
        and cut_at_marker["passed"] is False
    )
    finished = run(*restore_terminal, status=1)
    assert finished["advanced_cycles"] == 0 and finished["passed"] is False
    assert b"already complete" in finished["stderr"]

    # The assertion state saved on either side of the arming edge must
    # agree with the serialized context. Both replays finish checked.
    for cut in (17, 18):
        early = save(cut, success, 0, "+END_AT_PASS")
        assert early["assertions_armed"] is (cut == 18)
        checked = run(*restore_terminal)
        assert checked["assertions_armed"] is True
        assert checked["unchecked_prefix"] is False
        assert checked["advanced_cycles"] == 56 - cut

    save(25, success, 0, "+END_AT_PASS", "--no-assert")
    assert "unchecked prefix" in run(*restore_terminal, status=2)["error"]
    unchecked = run(*restore_terminal, "--no-assert")
    assert unchecked["unchecked_prefix"] is True
    assert unchecked["assertions_armed"] is False
    assert b"unchecked prefix" in unchecked["stderr"]

    save(25, success, 0, "+END_AT_PASS")
    assert "assertion" in run(*restore_terminal, "--no-assert", status=2)["error"]
    for options in (("--threads", "2"), ("--numa-assign",), ("+extra",)):
        assert "runtime controls" in run(*restore_terminal, *options, status=2)["error"]

    other_binary = work_dir / "other-native"
    shutil.copy2(binary, other_binary)
    with other_binary.open("ab") as stream:
        stream.write(b"different")
    assert "executable" in run(*restore_terminal, exe=other_binary, status=2)["error"]

    # Re-saving without any .mem files preserves the original image digests.
    child = work_dir / "child.ckpt"
    run(*restore_terminal, "--save", str(child), "--save-at", "30")
    from_child = ("--restore", str(child), "--mem-dir", str(mem_dir), "+END_AT_PASS")
    assert run(*from_child)["advanced_cycles"] == 26
    for name in ("sw.mem", "sw64.mem", "sw_ddr.mem"):
        image = mem_dir / name
        original = image.read_bytes()
        image.write_bytes(b"1" + original[1:])
        assert name in run(*from_child, status=2)["error"]
        image.write_bytes(original)

    data = snapshot.read_bytes()
    for broken in (
        b"",
        data[:32],
        data[:-1],
        data + b"!",
        bytes([data[0] ^ 1]) + data[1:],
        data[:-33] + b"x" + data[-32:],
    ):
        snapshot.write_bytes(broken)
        assert "checkpoint" in run(*restore_terminal, status=2)["error"]

    # Rewrite fields and recompute the file checksum. Exercise the individual
    # compatibility checks independently of accidental corruption detection.
    body = data[:-32]
    header = body.rindex(b"FROST\r\n")
    fields = struct.Struct("=8Q")  # cycle, time, marker edge and byte, drain, sizes
    cycles, simtime, edge, end_byte, drain, model_size, marker_size, uart_size = (
        fields.unpack_from(body, len(body) - fields.size)
    )
    assert (cycles, simtime, edge) == (25, 73501, 0)
    assert model_size + marker_size + uart_size == header
    for offset, reason in (
        (header + 8, "version"),
        (header + 13, "assertion"),
        (header + 14, "source"),
        (header + 14 + 65, "model"),
        (-fields.size + 8, "time"),
        (-fields.size + 16, "end edge"),
        (-8, "length"),
    ):
        mutated = bytearray(body)
        mutated[offset] ^= 1
        snapshot.write_bytes(mutated + hashlib.sha256(mutated).digest())
        assert reason in run(*restore_terminal, status=2)["error"]

    # A consistent pair of wrapper fields must still match the model clock.
    shifted = body[: -fields.size] + fields.pack(
        cycles + 1,
        simtime + 3000,
        edge,
        end_byte,
        drain,
        model_size,
        marker_size,
        uart_size,
    )
    snapshot.write_bytes(shifted + hashlib.sha256(shifted).digest())
    assert "model time" in run(*restore_terminal, status=2)["error"]

    # Keep the matched edge and lengths valid but corrupt its last UART byte.
    save(57, custom, 50)
    matched = bytearray(snapshot.read_bytes()[:-32])
    _, _, edge, end_byte, _, model_size, marker_size, _ = fields.unpack_from(
        matched, -fields.size
    )
    assert edge == 34 and end_byte == len("Hello, world!")
    matched[model_size + marker_size + end_byte - 1] ^= 1
    snapshot.write_bytes(matched + hashlib.sha256(matched).digest())
    assert "invalid checkpoint stop marker" in run(*restore, status=2)["error"]


def _verify_demo_uart_summary_order(
    binary: Path, mem_dir: Path, work_dir: Path
) -> None:
    """Relay stderr before the final UART byte to force separate-pipe reordering."""
    demo_root = work_dir / "demo_order"
    bin_dir = demo_root / "bin"
    apps_dir = demo_root / "apps"
    bin_dir.mkdir(parents=True)
    apps_dir.mkdir()
    for app in ("hello_world", "coremark"):
        (apps_dir / f"{app}_bram").symlink_to(mem_dir)
    wrapper = bin_dir / "frost-native-t1"
    greeting = b"[     0 s] Frost: Hello, world!\r\n"
    report = _sample_coremark_uart(123)
    wrapper.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f'  *"--expect coremark"*) uart={shlex.quote(report.decode())} ;;\n'
        f'  *"--expect hello_world"*) uart={shlex.quote(greeting.decode())} ;;\n'
        "  *) exit 2 ;;\nesac\n"
        f'exec {shlex.quote(str(binary))} "$@" "+UART_STREAM=$uart"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env = dict(os.environ, FROST_DEMO_ROOT=str(demo_root))
    summary_header = b"--- FROST RTL simulation summary ---"

    for app in ("coremark", "all", "hello_world"):
        # Spool stdout until stderr reaches EOF, then forward stderr at the
        # last marker byte to model a delayed relay without a scheduling race.
        stdout_log = work_dir / f"demo_order_{app}.stdout"
        with stdout_log.open("wb") as stdout_file:
            proc = subprocess.run(
                [str(DEMO_SCRIPT), "--threads", "1", "--app", app],
                cwd=work_dir,
                env=env,
                stdout=stdout_file,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
        require(proc.returncode == 0, f"demo {app} failed: {proc.stderr!r}")
        stdout_bytes = stdout_log.read_bytes()
        marker = b"Hello, world!" if app == "hello_world" else b"<<PASS>>"
        delay_at = stdout_bytes.index(marker) + len(marker) - 1
        relayed = stdout_bytes[:delay_at] + proc.stderr + stdout_bytes[delay_at:]
        expected_uart = report if app == "coremark" else greeting
        require(marker in relayed, "summary split the UART success marker")
        require(
            relayed.index(expected_uart) < relayed.index(summary_header),
            "summary before UART",
        )
        require(not proc.stderr, "demo output must share one stdout pipe")
        require(
            relayed.count(summary_header) == (2 if app == "all" else 1),
            "wrong summary count",
        )
        if app == "all":
            require(
                relayed.rindex(b"<<PASS>>") < relayed.rindex(summary_header),
                "early CoreMark summary",
            )


def test_cocotb_makefile_waveform_flags() -> None:
    """Pin the compile and runtime trace flags under WAVES=1."""
    makefile = TESTS_MAKEFILE.read_text(encoding="utf-8")
    assert parse_makefile_default_vars(makefile)["WAVES"] == "0"

    waves_block = makefile.partition("ifeq ($(WAVES),1)\n")[2].partition("\nendif")[0]
    enabled, disabled = waves_block.split("\nelse\n", 1)
    compile_args = re.search(r"(?m)^\s*export EXTRA_ARGS := (.+)$", enabled)
    assert compile_args is not None
    assert {"--trace-fst", "--trace-structs"} <= set(
        _group_verilator_tokens(compile_args.group(1))
    )
    assert "SIM_ARGS += --trace" in {line.strip() for line in enabled.splitlines()}
    assert "--trace" not in disabled


_PARITY_ISOLATED_ENV_VARS = frozenset(
    {
        "THREADS",
        "ASSERTIONS",
        "SAVABLE",
        "PORTABLE",
        "STATIC_RUNTIME",
    }
)


def test_native_makefile_matches_cocotb_toplevel_parameters(tmp_path: Path) -> None:
    """Native Makefile matches tests/Makefile parameters and documented flag diffs."""
    native_text = NATIVE_MAKEFILE.read_text(encoding="utf-8")
    cocotb_text = TESTS_MAKEFILE.read_text(encoding="utf-8")
    native_readme = NATIVE_README.read_text(encoding="utf-8")
    root_readme = ROOT_README.read_text(encoding="utf-8")
    demo_script_text = DEMO_SCRIPT.read_text(encoding="utf-8")
    main_cpp_text = NATIVE_MAIN_CPP.read_text(encoding="utf-8")

    assert not REMOVED_BASELINE_PATH.exists()

    native_defaults = parse_makefile_default_vars(native_text)
    cocotb_defaults = parse_makefile_default_vars(cocotb_text)
    for var_name, expected in EXPECTED_TOP_PARAM_DEFAULTS.items():
        assert native_defaults.get(var_name) == expected
        assert cocotb_defaults.get(var_name) == expected

    native_g = parse_verilator_g_flags(native_text)
    cocotb_g = parse_verilator_g_flags(cocotb_text)
    for param_name, expected_expr in EXPECTED_VERILATOR_G_ARGS.items():
        assert native_g.get(param_name) == expected_expr
        assert cocotb_g.get(param_name) == expected_expr

    cocotb_frost_flags = parse_cocotb_frost_verilator_flags(cocotb_text)
    assert EXPECTED_COCOTB_ONLY_VERILATOR_FLAGS.issubset(cocotb_frost_flags)
    assert (
        cocotb_frost_flags - EXPECTED_COCOTB_ONLY_VERILATOR_FLAGS
        == EXPECTED_SHARED_VERILATOR_FLAGS
    )

    native_verilator_flags = parse_native_verilator_flags(native_text)
    assert EXPECTED_SHARED_VERILATOR_FLAGS.issubset(native_verilator_flags)
    assert (
        native_verilator_flags - EXPECTED_SHARED_VERILATOR_FLAGS
        == EXPECTED_NATIVE_ONLY_VERILATOR_FLAGS
    )

    assert 'verilator -j "$(NUMBER_OF_CPU_CORES)" $(VERILATOR_FLAGS)' in native_text
    assert SIM_ASSERTIONS_CPP.is_file()
    assert "$(ROOT)/hw/sim/sim_assertions.cpp" in cocotb_text
    assert "$(ROOT)/hw/sim/sim_assertions.cpp" in native_text
    assert "COCOTB_PLUSARGS += +verilator+noassert" in cocotb_text
    for flag in native_verilator_flags:
        assert "NUMBER_OF_CPU_CORES" not in flag
        assert not flag.startswith("-j ")

    config_lines = [
        line
        for line in native_text.splitlines()
        if line.strip().startswith("EFFECTIVE_MODEL_CONFIG :=")
    ]
    assert len(config_lines) == 1
    assert "NUMBER_OF_CPU_CORES" not in config_lines[0]
    assert "VERILATOR=$(VERILATOR_VERSION)" in config_lines[0]

    # Changing NUMBER_OF_CPU_CORES must not rewrite .build-config or force re-verilation,
    # and ASSERTIONS=1 vs ASSERTIONS=0 must toggle --assert and FROST_SIM_ASSERTIONS.
    if shutil.which("make") is not None:
        isolated_env = {
            key: value
            for key, value in os.environ.items()
            if key not in _PARITY_ISOLATED_ENV_VARS
        }
        base_model_args = [
            "THREADS=1",
            "SAVABLE=0",
            "PORTABLE=0",
            "STATIC_RUNTIME=0",
        ]
        stamp = tmp_path / "sim_build" / "model_t1_a1_s0_host" / ".build-config"
        _run_checked(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                f"SIM_BUILD={tmp_path / 'sim_build'}",
                *base_model_args,
                "ASSERTIONS=1",
                "NUMBER_OF_CPU_CORES=2",
                str(stamp),
            ],
            env=isolated_env,
        )
        stamp_first = stamp.read_text(encoding="utf-8")
        assert "+define+FROST_DDR_SOC" in stamp_first
        assert "hw/sim/ddr_line_monitor.sv" in stamp_first
        assert "--assert" in stamp_first
        assert "+define+FROST_SIM_ASSERTIONS" in stamp_first
        assert "-DFROST_NATIVE_ASSERTIONS" in stamp_first
        # Default builds (RANDOM_START=0, RUNTIME_DDR=0, unset DDR stress/jitter)
        # must remain free of opt-in random-start and runtime-DDR flags.
        for opt_in_token in (
            "--x-assign",
            "--x-initial",
            "--x-initial-edge",
            "FROST_RANDOM_START",
            "FROST_NATIVE_RANDOM_START",
            "frost_native_random_start.vlt",
            "FROST_RUNTIME_DDR",
            "DDR_MODEL_LATENCY_JITTER",
            "DDR_MODEL_REORDER",
        ):
            assert opt_in_token not in stamp_first, opt_in_token
        _run_checked(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                f"SIM_BUILD={tmp_path / 'sim_build'}",
                *base_model_args,
                "ASSERTIONS=1",
                "NUMBER_OF_CPU_CORES=8",
                str(stamp),
            ],
            env=isolated_env,
        )
        assert stamp.read_text(encoding="utf-8") == stamp_first

        stamp_a0 = tmp_path / "sim_build" / "model_t1_a0_s0_host" / ".build-config"
        _run_checked(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                f"SIM_BUILD={tmp_path / 'sim_build'}",
                *base_model_args,
                "ASSERTIONS=0",
                str(stamp_a0),
            ],
            env=isolated_env,
        )
        stamp_a0_text = stamp_a0.read_text(encoding="utf-8")
        assert "--assert" not in stamp_a0_text
        assert "+define+FROST_SIM_ASSERTIONS" not in stamp_a0_text
        assert "-DFROST_NATIVE_ASSERTIONS" not in stamp_a0_text

    assert native_defaults.get("CXX_OPT_SLOW") == "-O0"
    assert native_defaults.get("RANDOM_START") == "0"
    assert native_defaults.get("RUNTIME_DDR") == "0"
    assert "--public-flat-rw" not in native_text
    assert "--vpi" not in native_text
    assert "tests/sim_build" not in native_text

    cflags_lines = [
        line
        for line in native_text.splitlines()
        if line.strip().startswith("NATIVE_CFLAGS :=")
    ]
    assert len(cflags_lines) == 1
    assert "-O3" not in cflags_lines[0]
    assert "CXX_OPT_FAST" not in cflags_lines[0]

    # Native README must document every remaining difference, the reset arming
    # point, both CI and full modes, and the bare-metal scope, and avoid stale claims.
    for token in EXPECTED_DOCUMENTED_DIFF_TOKENS:
        assert token in native_readme, f"native README omits diff token {token!r}"
    assert "18th rising edge" in native_readme
    assert "bare-metal programs only" in native_readme
    assert "tens of millions of simulated cycles" in native_readme
    assert "minutes" in native_readme
    assert "test-native" in native_readme
    assert "test-demo-image" in native_readme
    assert "--all" in native_readme
    assert "default Verilator options" not in native_readme
    assert "is not defined in" not in native_readme
    assert "not referenced in `hw/rtl`" not in native_readme
    for doc_text in (root_readme, native_readme, demo_script_text):
        assert "thousands of times faster" not in doc_text
        assert "hardware cycle count" not in doc_text

    # Neither README may reference a stored baseline file or hard-code cycle/tick counts.
    for sample in (
        "completes in 12,345 cycles",
        "takes 345,678 simulated cycles",
        "prints 234,567 ticks",
        "Simulated cycles : 12,345",
        "CoreMark ticks   : 234,567",
        "Total 64-bit ticks : 234567",
    ):
        assert README_HARDCODED_CYCLE_OR_TICK_RE.search(sample) is not None
    for doc_name, doc_text in (
        ("README.md", root_readme),
        ("hw/sim/native/README.md", native_readme),
    ):
        assert "exactness_baseline" not in doc_text, (
            f"{doc_name} references removed exactness_baseline.json"
        )
        assert "--update-baseline" not in doc_text, (
            f"{doc_name} references removed --update-baseline"
        )
        match = README_HARDCODED_CYCLE_OR_TICK_RE.search(doc_text)
        assert match is None, (
            f"{doc_name} hard-codes cycle or tick figure: {match.group(0)!r}"
        )

    assert "frost_sim_assertions_enable();" in main_cpp_text
    assert "frost_sim_assertions_enabled()" in main_cpp_text
    assert "threadContextp" not in main_cpp_text
    assert "addExitCb" not in main_cpp_text
    assert "on_verilator_exit_cb" not in main_cpp_text


def test_native_makefile_parity_ignores_inherited_model_knobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inherited model-knob env vars cannot change the parity stamp or target path."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")

    run_dir = tmp_path / "parity"
    run_dir.mkdir()
    rel_stamps = (
        Path("sim_build/model_t1_a1_s0_host/.build-config"),
        Path("sim_build/model_t1_a0_s0_host/.build-config"),
    )

    for key in _PARITY_ISOLATED_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    test_native_makefile_matches_cocotb_toplevel_parameters(run_dir)
    clean_tree = sorted(
        p.relative_to(run_dir) for p in (run_dir / "sim_build").rglob("*")
    )
    clean_bytes = {rel: (run_dir / rel).read_bytes() for rel in rel_stamps}

    shutil.rmtree(run_dir / "sim_build")
    hostile_env = {
        "THREADS": "2",
        "ASSERTIONS": "0",
        "SAVABLE": "1",
        "PORTABLE": "1",
        "STATIC_RUNTIME": "1",
    }
    for key, value in hostile_env.items():
        monkeypatch.setenv(key, value)
    test_native_makefile_matches_cocotb_toplevel_parameters(run_dir)
    hostile_tree = sorted(
        p.relative_to(run_dir) for p in (run_dir / "sim_build").rglob("*")
    )
    hostile_bytes = {rel: (run_dir / rel).read_bytes() for rel in rel_stamps}

    assert hostile_tree == clean_tree
    assert set(rel_stamps).issubset(set(hostile_tree))
    for rel in rel_stamps:
        assert hostile_bytes[rel] == clean_bytes[rel]
        text = hostile_bytes[rel].decode("utf-8")
        assert "--threads 1" in text
        assert "-DFROST_COMPILED_THREADS=1" in text
        assert "-march=native" in text
        assert "--savable" not in text
        assert "-static-libstdc++" not in text
        for param_name in EXPECTED_VERILATOR_G_ARGS:
            assert f"-G{param_name}=" in text


def test_native_config_stamp_expands_shell_pid_for_temp_file(tmp_path: Path) -> None:
    """CONFIG_STAMP temp files expand the shell PID rather than literal ``$$``."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    real_cmp = shutil.which("cmp")
    assert real_cmp is not None

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cmp_log = tmp_path / "cmp_args.log"
    cmp_wrapper = bin_dir / "cmp"
    cmp_wrapper.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$2\" >> {shlex.quote(str(cmp_log))}\n"
        f'exec {shlex.quote(real_cmp)} "$@"\n',
        encoding="utf-8",
    )
    cmp_wrapper.chmod(0o755)

    sim_build = tmp_path / "sim_build"
    stamp = sim_build / "model_t1_a1_s0_host" / ".build-config"
    isolated_vars = {
        "THREADS",
        "ASSERTIONS",
        "SAVABLE",
        "PORTABLE",
        "STATIC_RUNTIME",
    }
    env = {key: value for key, value in os.environ.items() if key not in isolated_vars}
    env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
    cmd = [
        "make",
        "-C",
        str(NATIVE_DIR),
        f"SIM_BUILD={sim_build}",
        "THREADS=1",
        "ASSERTIONS=1",
        "SAVABLE=0",
        "PORTABLE=0",
        "STATIC_RUNTIME=0",
        str(stamp),
    ]
    procs = [
        subprocess.Popen(
            cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        for _ in range(4)
    ]
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stdout + stderr

    assert stamp.is_file()
    logged = cmp_log.read_text(encoding="utf-8").splitlines()
    assert len(logged) == 4
    expected_prefix = f"{stamp}."
    pids: list[str] = []
    for entry in logged:
        assert "$$" not in entry
        assert entry.startswith(expected_prefix) and entry.endswith(".tmp")
        pid_part = entry.removeprefix(expected_prefix).removesuffix(".tmp")
        assert pid_part.isdigit(), entry
        pids.append(pid_part)
    assert len(set(pids)) >= 2
    assert list(stamp.parent.glob("*.tmp")) == []


def test_parse_cocotb_frost_verilator_flags_handles_else_branches() -> None:
    """Conditional tracker parses default else arms and skips non-default ones."""
    base_text = TESTS_MAKEFILE.read_text(encoding="utf-8")
    base_flags = parse_cocotb_frost_verilator_flags(base_text)

    # Adding an else arm to the skipped FROST_COVERAGE==1 block enters default flags.
    needle = "\tCOMPILE_ARGS += -fno-split\nendif"
    assert base_text.count(needle) == 1
    with_cov_else = base_text.replace(
        needle,
        "\tCOMPILE_ARGS += -fno-split\nelse\n\tCOMPILE_ARGS += --no-assert\nendif",
    )
    assert parse_cocotb_frost_verilator_flags(with_cov_else) == base_flags | {
        "--no-assert"
    }

    # The else arm of ifeq ($(TOPLEVEL),frost) itself must not leak into frost flags.
    toplevel_else = (
        "COCOTB_PLUSARGS += +verilator+noassert\nelse\nCOMPILE_ARGS += --assert\nendif"
    )
    assert base_text.count(toplevel_else) == 1
    with_non_frost = base_text.replace(
        toplevel_else,
        "COCOTB_PLUSARGS += +verilator+noassert\nelse\nCOMPILE_ARGS += --assert --non-frost-only\nendif",
    )
    assert "--non-frost-only" not in parse_cocotb_frost_verilator_flags(with_non_frost)

    # A taken arm followed by one or more else-if* alternatives and a final else
    # must stay inactive through endif without leaking or raising.
    for alt in (
        "else ifeq ($(TOPLEVEL),other)",
        "else ifneq ($(TOPLEVEL),frost)",
        "else ifdef OTHER",
        "else ifndef TOPLEVEL",
    ):
        with_taken_chain = base_text.replace(
            toplevel_else,
            f"COCOTB_PLUSARGS += +verilator+noassert\n"
            f"{alt}\n"
            f"COMPILE_ARGS += --other-only\n"
            f"else ifeq ($(TOPLEVEL),third)\n"
            f"COMPILE_ARGS += --third-only\n"
            f"else\n"
            f"COMPILE_ARGS += --fallback-only\n"
            f"endif",
        )
        assert parse_cocotb_frost_verilator_flags(with_taken_chain) == base_flags

    # A nested if/else/endif inside a skipped optional block stays skipped.
    with_nested = base_text.replace(
        needle,
        "\tCOMPILE_ARGS += -fno-split\n"
        "ifdef EXTRA_COV\n"
        "\tCOMPILE_ARGS += --nested-if\n"
        "else\n"
        "\tCOMPILE_ARGS += --nested-else\n"
        "endif\n"
        "endif",
    )
    parsed_nested = parse_cocotb_frost_verilator_flags(with_nested)
    assert parsed_nested == base_flags

    # A chained else if* on a skipped optional block still fails closed.
    for alt in (
        "else ifeq ($(FROST_COVERAGE),2)",
        "else ifneq ($(FROST_COVERAGE),0)",
        "else ifdef OTHER_COVERAGE",
        "else ifndef NO_COVERAGE",
    ):
        with_chained = base_text.replace(
            needle,
            f"\tCOMPILE_ARGS += -fno-split\n{alt}\n\tCOMPILE_ARGS += --chained-cov\nendif",
        )
        with pytest.raises(ValueError, match="unsupported chained conditional"):
            parse_cocotb_frost_verilator_flags(with_chained)


def test_frost_native_vlt_exposes_only_harness_signals() -> None:
    """Verilator configuration exposes only the signals main.cpp accesses."""
    text = NATIVE_VLT.read_text(encoding="utf-8")
    assert "`verilator_config" in text

    exposed: set[tuple[str, str, str]] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped == "`verilator_config":
            continue
        match = re.match(
            r'^(public\w*)\s+-module\s+"([^"]+)"\s+-var\s+"([^"]+)"\s*$',
            stripped,
        )
        assert match is not None, f"unexpected verilator_config rule: {stripped}"
        rule, module, signal = match.groups()
        assert "*" not in signal, f"wildcard signal exposure is forbidden: {stripped}"
        exposed.add((rule, module, signal))

    assert exposed == EXPECTED_EXPOSED_SIGNALS


def _sample_coremark_uart(ticks: int, *, flags: str = "-O2 -march=rv64gcb") -> bytes:
    """Build representative CoreMark 2K UART output for invariant unit tests."""
    return (
        b"\r\nBaremetal Coremark 1 iterations, assuming 10000 Hz FPGA clock.\r\n"
        b"2K performance run parameters for coremark.\r\n"
        b"CoreMark Size    : 666\r\n"
        + f"Total ticks      : {ticks}\r\n".encode("ascii")
        + b"Total time (secs): 11.177800\r\n"
        b"Iterations/Sec   : 0.089463\r\n"
        b"Iterations       : 1\r\n"
        b"Compiler version : GCC16.2.0\r\n"
        + f"Compiler flags   : {flags}\r\n".encode("ascii")
        + b"Memory location  : STACK\r\n"
        b"seedcrc          : 0xe9f5\r\n"
        b"[0]crclist       : 0xe714\r\n"
        b"[0]crcmatrix     : 0x1fd7\r\n"
        b"[0]crcstate      : 0x8e3a\r\n"
        b"[0]crcfinal      : 0xe714\r\n"
        b"Correct operation validated. See README.md for run and reporting rules.\r\n"
        b"CoreMark 1.0 : 0.089463 / GCC16.2.0 / STACK\r\n"
        + f"Total 64-bit ticks : {ticks}\r\n".encode("ascii")
        + b"<<PASS>>\r\n"
    )


def _sample_summary(
    case: NativeCase, uart: bytes, cycles: int, ticks: int | None
) -> dict[str, Any]:
    """Make the positive native control explicit before perturbing one field."""
    verdict_check_cycles = 512 if case.app == "coremark" else 0
    return {
        "stop_reason": "marker",
        "reset_cycles": 20,
        "verdict_check_cycles": verdict_check_cycles,
        "cycles": cycles,
        "advanced_cycles": cycles,
        "marker_cycle": cycles - case.drain_cycles,
        "drain_cycles": case.drain_cycles,
        "uart_bytes": len(uart),
        "coremark_ticks": ticks,
        "wall_seconds": 0.125,
        "cycles_per_second": float(cycles) / 0.125,
        "threads": 4,
        "assertions_compiled": True,
        "assertions_armed": True,
        "unchecked_prefix": False,
        "passed": True,
        "failed": False,
        "runs_requested": 1,
        "runs_completed": 1,
        "total_cycles": cycles,
        "boots": [
            {
                "run": 1,
                "cycles": cycles,
                "marker_cycle": cycles - case.drain_cycles,
                "verdict_check_cycles": verdict_check_cycles,
                "uart_bytes": len(uart),
                "passed": True,
            }
        ],
    }


def test_program_and_summary_invariants_are_cycle_independent() -> None:
    """Allow cycle and compiler flag changes while checking complete workload verdicts."""
    assert set(NATIVE_CASES) == {
        "hello_world_bram",
        "hello_world_ddr",
        "coremark_bram",
        "coremark_ddr",
    }
    ci_cases = {name for name, case in NATIVE_CASES.items() if case.ci}
    assert ci_cases == {"hello_world_bram", "hello_world_ddr", "coremark_bram"}
    for case in NATIVE_CASES.values():
        assert case.mem_config in {"bram", "ddr"}

    hello_case = NATIVE_CASES["hello_world_ddr"]
    hello_uart = b"[     0 s] Frost: Hello, world!\r\n"
    for marker_cycle in (1792, 1824, 2410):
        total_cycles = marker_cycle + hello_case.drain_cycles
        hello_summary = _sample_summary(hello_case, hello_uart, total_cycles, None)
        assert_program_and_summary_invariants(
            hello_case,
            hello_summary,
            hello_uart,
            expected_threads=4,
        )

    bad_hello_uart = b"Greeting without expected prefix: Hello, world!\r\n"
    with pytest.raises(AssertionError, match="Frost: Hello, world!"):
        assert_program_and_summary_invariants(
            hello_case,
            _sample_summary(hello_case, bad_hello_uart, total_cycles, None),
            bad_hello_uart,
            expected_threads=4,
        )

    with pytest.raises(AssertionError, match="assertions_armed"):
        assert_program_and_summary_invariants(
            hello_case,
            {**hello_summary, "assertions_armed": False},
            hello_uart,
            expected_threads=4,
        )

    with pytest.raises(AssertionError, match="prefix was unchecked"):
        assert_program_and_summary_invariants(
            hello_case,
            {**hello_summary, "unchecked_prefix": True},
            hello_uart,
            expected_threads=4,
        )

    cm_case = NATIVE_CASES["coremark_bram"]
    for cycles, ticks, flags in (
        (333130, 223556, "-O2 -march=rv64gcb"),
        (295000, 194321, "-O3 -march=rv64gcb_zcb"),
    ):
        cm_uart = _sample_coremark_uart(ticks, flags=flags)
        cm_summary = _sample_summary(cm_case, cm_uart, cycles, ticks)
        assert_program_and_summary_invariants(
            cm_case,
            cm_summary,
            cm_uart,
            expected_threads=4,
        )

    for bad_token, replacement in (
        (b"Correct operation validated.", b"Operation not validated."),
        (b"seedcrc          : 0xe9f5", b"seedcrc          : 0xdead"),
        (b"[0]crclist       : 0xe714", b"[0]crclist       : 0x0000"),
        (b"[0]crcmatrix     : 0x1fd7", b"[0]crcmatrix     : 0x0000"),
        (b"[0]crcstate      : 0x8e3a", b"[0]crcstate      : 0x0000"),
        (b"[0]crcfinal      : 0xe714", b"[0]crcfinal      : 0x0000"),
        (b"<<PASS>>", b"DONE"),
        (b"<<PASS>>", b"fake<<PASS>>"),
        (b"<<PASS>>", b"<<PASS>>\r\nextra"),
        (b"<<PASS>>", b"<<PASS>>\r\n<<PASS>>"),
        (b"0x1fd7", b"0x1fd70"),
        (b"Size    : 666", b"Size    : 6660"),
        (b"Iterations       : 1", b"Iterations       : 11"),
        (b"Total ticks      :", b"Total ticks : 1\r\nTotal ticks      :"),
        (b"194321", b"194321?"),
    ):
        corrupted_uart = cm_uart.replace(bad_token, replacement)
        with pytest.raises(AssertionError):
            assert_program_and_summary_invariants(
                cm_case,
                _sample_summary(cm_case, corrupted_uart, cycles, ticks),
                corrupted_uart,
                expected_threads=4,
            )

    zero_tick_uart = _sample_coremark_uart(0)
    with pytest.raises(AssertionError, match="ticks"):
        assert_program_and_summary_invariants(
            cm_case,
            _sample_summary(cm_case, zero_tick_uart, cycles, 0),
            zero_tick_uart,
            expected_threads=4,
        )

    with pytest.raises(AssertionError, match="coremark_ticks"):
        assert_program_and_summary_invariants(
            cm_case,
            {**cm_summary, "coremark_ticks": None},
            cm_uart,
            expected_threads=4,
        )

    fail_uart = cm_uart + b"\r\n<<FAIL>>"
    with pytest.raises(AssertionError, match="<<FAIL>>"):
        assert_program_and_summary_invariants(
            cm_case,
            _sample_summary(cm_case, fail_uart, cycles, ticks),
            fail_uart,
            expected_threads=4,
        )


def test_live_cocotb_mismatch_messages_name_differing_figure() -> None:
    """Mismatches between native and live cocotb fail naming the differing figure."""
    uart = _sample_coremark_uart(223556)
    live = ParsedRunResult(
        cycles=333130,
        coremark_ticks=223556,
        uart=uart,
        image_sha256="a" * 64,
    )
    summary: dict[str, Any] = {
        "cycles": live.cycles,
        "coremark_ticks": live.coremark_ticks,
        "uart_bytes": len(uart),
    }

    assert_native_matches_cocotb("coremark_bram", summary, uart, live)

    with pytest.raises(AssertionError) as cyc_err:
        assert_native_matches_cocotb(
            "coremark_bram",
            {**summary, "cycles": live.cycles + 32},
            uart,
            live,
        )
    assert "coremark_bram" in str(cyc_err.value)
    assert "cycles" in str(cyc_err.value)
    assert str(live.cycles + 32) in str(cyc_err.value)
    assert str(live.cycles) in str(cyc_err.value)

    with pytest.raises(AssertionError) as tick_err:
        assert_native_matches_cocotb(
            "coremark_bram",
            {**summary, "coremark_ticks": 223560},
            uart,
            live,
        )
    assert "coremark_ticks" in str(tick_err.value)
    assert "223560" in str(tick_err.value)

    extra_uart = uart + b"\n"
    with pytest.raises(AssertionError) as bytes_err:
        assert_native_matches_cocotb(
            "coremark_bram",
            {**summary, "uart_bytes": len(extra_uart)},
            extra_uart,
            live,
        )
    assert "uart_bytes" in str(bytes_err.value)

    altered_same_len = uart[:-1] + b"?"
    with pytest.raises(AssertionError) as sha_err:
        assert_native_matches_cocotb(
            "coremark_bram",
            summary,
            altered_same_len,
            live,
        )
    assert "CPU UART byte" in str(sha_err.value)


def _verify_parity_guards() -> None:
    """Exercise the same fail-closed comparisons with and without optimization."""
    case = NATIVE_CASES["coremark_bram"]
    uart = _sample_coremark_uart(223556)
    summary = _sample_summary(case, uart, 333130, 223556)
    live = ParsedRunResult(333130, 223556, uart, "a" * 64)
    references = {case.name: live}
    compared: set[str] = set()

    def compare(
        info: dict[str, Any] = summary,
        data: bytes = uart,
        refs: dict[str, ParsedRunResult] = references,
        image: str = live.image_sha256,
    ) -> None:
        check_case_and_record_comparison(
            case,
            info,
            data,
            refs,
            compared,
            expected_threads=4,
            staged_image_sha256=image,
        )

    for refs in ({}, {"coremark_brm": live}):
        with pytest.raises(AssertionError, match="missing live reference"):
            compare(refs=refs)
    with pytest.raises(AssertionError, match="different memory images"):
        compare(image="b" * 64)
    for fields in (
        {"stop_reason": "capture"},
        {"advanced_cycles": 0},
        {"passed": False},
        {"failed": True},
        {"unchecked_prefix": True},
        {"assertions_armed": False},
        {"cycles": 333131, "marker_cycle": 333131, "advanced_cycles": 333131},
        {"coremark_ticks": 223555},
        {"verdict_check_cycles": 0},
        {"marker_cycle": 333129},
        {"drain_cycles": False},
        {"reset_cycles": 19},
    ):
        with pytest.raises(AssertionError):
            compare({**summary, **fields})
    for data in (
        b"",
        uart.replace(b"-O2", b"-O3"),
        uart.replace(b"-O2", b"-O2 "),
        uart.replace(b"CoreMark 1.0", b"  5442.00ns INFO test extra\nCoreMark 1.0"),
    ):
        with pytest.raises(AssertionError):
            compare({**summary, "uart_bytes": len(data)}, data)
    require(not compared, "invalid native run recorded as compared")
    for selected, results, done in (
        ([], {}, set()),
        ([case.name], {}, set()),
        ([case.name], references, set()),
        ([case.name], {**references, "extra": live}, {case.name}),
        ([case.name, case.name], references, {case.name}),
        ([case.name, "missing"], references, {case.name}),
    ):
        with pytest.raises(AssertionError, match="comparison set mismatch"):
            assert_all_live_cocotb_cases_compared(done, results, selected=selected)
    compare()
    assert_all_live_cocotb_cases_compared(compared, references, selected=[case.name])
    with pytest.raises(AssertionError, match="duplicate comparison"):
        compare()


def test_parity_guards_in_optimized_python() -> None:
    """Optimized CLI execution still checks every selected case and byte."""
    _verify_parity_guards()
    _run_checked(
        [
            sys.executable,
            "-O",
            "-c",
            "from test_native_sim import _verify_parity_guards; _verify_parity_guards()",
        ],
        cwd=TESTS_DIR,
    )


def test_effective_cpu_count_and_demo_script_respect_cgroup_quotas(
    tmp_path: Path,
) -> None:
    """CPU detection honors cgroup CPU quotas rather than bare host nproc."""
    assert _parse_cgroup_v2_cpu_max("200000 100000\n") == 2
    assert _parse_cgroup_v2_cpu_max("50000 100000\n") == 1
    assert _parse_cgroup_v2_cpu_max("max 100000\n") is None
    assert _parse_cgroup_v1_quota("300000\n", "100000\n") == 3
    assert _parse_cgroup_v1_quota("-1\n", "100000\n") is None

    cg_two = tmp_path / "cpu_2.max"
    cg_two.write_text("200000 100000\n", encoding="utf-8")
    assert _effective_cpu_count(cgroup_v2_path=cg_two) <= 2

    # Verify demo/run_demo.sh picks 1 thread on a 2-CPU cgroup quota even on a
    # wide host, and forwards arguments through exec on a single-app invocation.
    demo_root = tmp_path / "demo"
    (demo_root / "bin").mkdir(parents=True)
    (demo_root / "apps" / "hello_world_bram").mkdir(parents=True)
    stub_t1 = demo_root / "bin" / "frost-native-t1"
    stub_t1.write_text(
        '#!/usr/bin/env bash\necho "stub_t1:$*"\n',
        encoding="utf-8",
    )
    stub_t1.chmod(0o755)
    stub_t4 = demo_root / "bin" / "frost-native-t4"
    stub_t4.write_text(
        '#!/usr/bin/env bash\necho "stub_t4:$*"\n',
        encoding="utf-8",
    )
    stub_t4.chmod(0o755)

    env = dict(os.environ)
    env.pop("FROST_THREADS", None)
    env["FROST_DEMO_ROOT"] = str(demo_root)
    env["FROST_CGROUP_CPU_MAX"] = str(cg_two)
    proc = subprocess.run(
        [str(DEMO_SCRIPT), "--app", "hello_world"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Simulator threads: 1" in proc.stdout
    assert "stub_t1:" in proc.stdout

    # Non-numeric cpu.max values must not abort run_demo.sh under set -e.
    for idx, bad_content in enumerate(
        ("100.5 100000\n", "bad-quota 100000\n", "200000 bad-period\n", "")
    ):
        cg_bad = tmp_path / f"cpu_bad_{idx}.max"
        cg_bad.write_text(bad_content, encoding="utf-8")
        assert _parse_cgroup_v2_cpu_max(bad_content) is None
        env_bad = dict(env)
        env_bad["FROST_CGROUP_CPU_MAX"] = str(cg_bad)
        bad_proc = subprocess.run(
            [str(DEMO_SCRIPT), "--app", "hello_world"],
            cwd=tmp_path,
            env=env_bad,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "stub_t" in bad_proc.stdout


def test_native_makefile_default_cpu_cores_is_positive_integer() -> None:
    """hw/sim/native/Makefile resolves NUMBER_OF_CPU_CORES when unset in env."""
    env = dict(os.environ)
    env.pop("NUMBER_OF_CPU_CORES", None)
    proc = subprocess.run(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            "--no-print-directory",
            "--eval",
            'print-cpu-cores:; @printf "%s\\n" "$(NUMBER_OF_CPU_CORES)"',
            "print-cpu-cores",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"make failed: {proc.stderr}\n{proc.stdout}"
    assert proc.stderr == "", f"unexpected make stderr: {proc.stderr}"
    value = proc.stdout.strip()
    assert re.fullmatch(r"[1-9][0-9]*", value), (
        f"expected positive integer NUMBER_OF_CPU_CORES, got {value!r}"
    )


def _stub_native_compilers(directory: Path, probes: dict[str, str]) -> Path:
    """Create stub C++ compiler scripts returning the given __clang__ output."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, output in probes.items():
        script = directory / name
        script.write_text(
            f"#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' '{output}'\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
    return directory


def _path_without_clang_native(directory: Path) -> str:
    """Return PATH entries containing no clang++ executable."""
    entries: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "clang++"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            mirrored = directory / f"dir_{len(entries)}"
            mirrored.mkdir(parents=True, exist_ok=True)
            for item in Path(entry).iterdir():
                if item.name != "clang++":
                    target = mirrored / item.name
                    if not target.exists():
                        target.symlink_to(item)
            entries.append(str(mirrored))
        else:
            entries.append(entry)
    return os.pathsep.join(entries)


def test_native_makefile_compiler_selection_flags_and_rollback(
    tmp_path: Path,
) -> None:
    """Native Makefile defaults to clang++, scopes -Wall/-Wextra, and honors rollback."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed in this environment")
    both = _stub_native_compilers(
        tmp_path / "both",
        {"clang++": "1", "g++": "__clang__", "toolchain-c++": "1"},
    )
    gcc_only = _stub_native_compilers(tmp_path / "gcc_only", {"g++": "__clang__"})
    impostor_dir = _stub_native_compilers(
        tmp_path / "impostor", {"clang++": "__clang__"}
    )
    with_clang = f"{both}{os.pathsep}{os.environ['PATH']}"
    without_clang = (
        f"{gcc_only}{os.pathsep}"
        f"{_path_without_clang_native(tmp_path / 'without_clang')}"
    )
    renamed = str(both / "toolchain-c++")
    impostor = str(impostor_dir / "clang++")

    def inspect_make(
        env_overrides: dict[str, str], cli_args: tuple[str, ...] = ()
    ) -> tuple[str, str, str]:
        env = {
            k: v for k, v in os.environ.items() if k not in ("FROST_NATIVE_CXX", "CXX")
        }
        env.update(env_overrides)
        sim_build = tmp_path / "sb"
        model_dir = sim_build / "model_t1_a1_s0_host"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "Vtop.mk").write_text("all:\n\t@:\n", encoding="utf-8")
        (model_dir / "native_warnings.mk").write_text("", encoding="utf-8")
        proc = subprocess.run(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "--no-print-directory",
                f"SIM_BUILD={sim_build}",
                "--eval",
                'print-native-cxx:; @printf "CXX=%s\\nCLANG=%s\\n" '
                '"$(NATIVE_CXX)" "$(NATIVE_CXX_IS_CLANG)"',
                *cli_args,
                "print-native-cxx",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"make failed: {proc.stderr}\n{proc.stdout}"
        assert proc.stderr == "", f"unexpected make stderr: {proc.stderr}"
        fields = dict(line.split("=", 1) for line in proc.stdout.splitlines())
        dry = subprocess.run(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "-n",
                "--no-print-directory",
                f"SIM_BUILD={sim_build}",
                *cli_args,
                "build",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return fields["CXX"], fields["CLANG"], dry.stdout

    cases = (
        ({"PATH": with_clang}, (), "clang++", True),
        ({"PATH": with_clang, "FROST_NATIVE_CXX": ""}, (), "clang++", True),
        ({"PATH": with_clang, "FROST_NATIVE_CXX": "  "}, (), "clang++", True),
        ({"PATH": with_clang}, ("FROST_NATIVE_CXX=",), "clang++", True),
        ({"PATH": without_clang}, (), "g++", False),
        ({"PATH": with_clang, "FROST_NATIVE_CXX": "g++"}, (), "g++", False),
        ({"PATH": with_clang, "FROST_NATIVE_CXX": " g++ "}, (), "g++", False),
        ({"PATH": with_clang}, ("FROST_NATIVE_CXX=g++",), "g++", False),
        ({"PATH": with_clang, "CXX": "g++"}, (), "g++", False),
        ({"PATH": with_clang}, ("CXX=g++",), "g++", False),
        # Command-line CXX overrides an inherited FROST_NATIVE_CXX for quick rollback.
        (
            {"PATH": with_clang, "FROST_NATIVE_CXX": "clang++"},
            ("CXX=g++",),
            "g++",
            False,
        ),
        # Empty/whitespace-only command-line FROST_NATIVE_CXX falls back to
        # explicit command-line or inherited CXX instead of bypassing rollback.
        (
            {"PATH": with_clang},
            ("FROST_NATIVE_CXX=", "CXX=g++"),
            "g++",
            False,
        ),
        (
            {"PATH": with_clang},
            ("FROST_NATIVE_CXX=   ", "CXX=g++"),
            "g++",
            False,
        ),
        (
            {"PATH": with_clang, "CXX": "g++"},
            ("FROST_NATIVE_CXX=",),
            "g++",
            False,
        ),
        (
            {"PATH": with_clang, "CXX": "g++"},
            ("FROST_NATIVE_CXX=   ",),
            "g++",
            False,
        ),
        (
            {"PATH": with_clang, "CXX": "g++"},
            ("FROST_NATIVE_CXX=clang++",),
            "clang++",
            True,
        ),
        (
            {"PATH": with_clang, "FROST_NATIVE_CXX": "clang++"},
            ("CXX=",),
            "clang++",
            True,
        ),
        # Ambient FROST_NATIVE_CXX takes precedence over ambient CXX.
        (
            {"PATH": with_clang, "FROST_NATIVE_CXX": "g++", "CXX": "clang++"},
            (),
            "g++",
            False,
        ),
        (
            {"PATH": with_clang, "FROST_NATIVE_CXX": "clang++", "CXX": "g++"},
            (),
            "clang++",
            True,
        ),
        ({"PATH": with_clang, "FROST_NATIVE_CXX": renamed}, (), renamed, True),
        ({"PATH": with_clang, "FROST_NATIVE_CXX": impostor}, (), impostor, False),
    )
    for env_overrides, cli_args, expected_cxx, is_clang in cases:
        cxx, clang_flag, dry_out = inspect_make(env_overrides, cli_args)
        assert cxx == expected_cxx, (env_overrides, cli_args)
        assert clang_flag == ("1" if is_clang else "0"), (env_overrides, cli_args)
        assert f'CXX="{expected_cxx}"' in dry_out, dry_out
        assert f'LINK="{expected_cxx}"' in dry_out, dry_out
        assert "-f Vtop.mk -f native_warnings.mk" in dry_out, dry_out
        assert ("CFG_CXXFLAGS_PCH_I=-include-pch" in dry_out) == is_clang, (
            env_overrides,
            cli_args,
        )
        assert ("CFG_GCH_IF_CLANG=.gch" in dry_out) == is_clang, (
            env_overrides,
            cli_args,
        )
        assert ("-Wno-unknown-warning-option" in dry_out) == is_clang, (
            env_overrides,
            cli_args,
        )
        assert ("-Wno-parentheses-equality" in dry_out) == is_clang, (
            env_overrides,
            cli_args,
        )
        # -Wall -Wextra must not be forwarded in Verilator -CFLAGS for generated Vtop*.cpp.
        verilate_lines = [
            line
            for line in dry_out.splitlines()
            if line.strip().startswith("verilator ")
        ]
        assert len(verilate_lines) == 1
        assert "-Wall" not in verilate_lines[0] and "-Wextra" not in verilate_lines[0]

    # Switching compilers updates .build-config so stale objects/PCH are rebuilt.
    stamp = tmp_path / "switch" / "model_t1_a1_s0_host" / ".build-config"
    base_env = {
        k: v for k, v in os.environ.items() if k not in ("FROST_NATIVE_CXX", "CXX")
    }
    base_env["PATH"] = with_clang
    _run_checked(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            f"SIM_BUILD={tmp_path / 'switch'}",
            str(stamp),
        ],
        env=base_env,
    )
    clang_stamp = stamp.read_text(encoding="utf-8")
    assert "|CXX=clang++|CLANG=1|" in clang_stamp
    _run_checked(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            f"SIM_BUILD={tmp_path / 'switch'}",
            "CXX=g++",
            str(stamp),
        ],
        env=base_env,
    )
    gcc_stamp = stamp.read_text(encoding="utf-8")
    assert "|CXX=g++|CLANG=0|" in gcc_stamp
    assert gcc_stamp != clang_stamp

    # Verify the generated native_warnings.mk scopes -Wall -Wextra and -isystem
    # solely to main.o and sim_assertions.o while leaving Vtop*.o untouched.
    warn_model_dir = tmp_path / "warn_scope" / "model_t1_a1_s0_host"
    warn_model_dir.mkdir(parents=True, exist_ok=True)
    stub_vtop = warn_model_dir / "Vtop.mk"
    stub_vtop.write_text(
        "VERILATOR_ROOT = /opt/verilator\n"
        "CPPFLAGS += -I. -I$(VERILATOR_ROOT)/include -I$(VERILATOR_ROOT)/include/vltstd -Wno-unused-parameter\n"
        "all: main.o sim_assertions.o Vtop.o\n"
        "main.o:\n\t@printf 'MAIN=%s\\n' '$(CPPFLAGS)'\n"
        "sim_assertions.o:\n\t@printf 'ASSERT=%s\\n' '$(CPPFLAGS)'\n"
        "Vtop.o:\n\t@printf 'VTOP=%s\\n' '$(CPPFLAGS)'\n",
        encoding="utf-8",
    )
    _run_checked(
        [
            "make",
            "-C",
            str(NATIVE_DIR),
            f"SIM_BUILD={tmp_path / 'warn_scope'}",
            str(warn_model_dir / "native_warnings.mk"),
        ],
        env=base_env,
    )
    scope_proc = subprocess.run(
        [
            "make",
            "-C",
            str(warn_model_dir),
            "-f",
            "Vtop.mk",
            "-f",
            "native_warnings.mk",
            "--no-print-directory",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    scoped = dict(line.split("=", 1) for line in scope_proc.stdout.splitlines())
    for key in ("MAIN", "ASSERT"):
        assert "-isystem /opt/verilator/include" in scoped[key]
        assert "-isystem /opt/verilator/include/vltstd" in scoped[key]
        assert "-I/opt/verilator/include" not in scoped[key]
        assert scoped[key].endswith("-Wall -Wextra")
    assert "-I/opt/verilator/include" in scoped["VTOP"]
    assert "-Wall" not in scoped["VTOP"] and "-Wextra" not in scoped["VTOP"]


def test_native_makefile_rejects_invalid_compiler(tmp_path: Path) -> None:
    """Invalid names, relative paths, quotes, or failing probes stop before verilation."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed in this environment")
    bad_exit = tmp_path / "failed-probe"
    bad_exit.write_text("#!/bin/sh\ncat >/dev/null\necho 1\nexit 1\n", encoding="utf-8")
    bad_exit.chmod(0o755)
    base_env = {
        k: v for k, v in os.environ.items() if k not in ("FROST_NATIVE_CXX", "CXX")
    }
    for bad in ("clang++ -O2", "bin/clang++", "'clang++'", "clang++;true", "/usr/bin/"):
        env = {**base_env, "FROST_NATIVE_CXX": bad}
        res = subprocess.run(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "-n",
                f"SIM_BUILD={tmp_path / 'bad'}",
                "build",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, bad
        assert "must name one compiler executable" in res.stderr, (bad, res.stderr)
        clean = subprocess.run(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "-n",
                f"SIM_BUILD={tmp_path / 'bad'}",
                "clean",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert clean.returncode == 0, (bad, clean.stderr)

    for probe_fail in (str(tmp_path / "no-such-cxx"), str(bad_exit)):
        env = {**base_env, "FROST_NATIVE_CXX": probe_fail}
        res = subprocess.run(
            [
                "make",
                "-C",
                str(NATIVE_DIR),
                "-n",
                f"SIM_BUILD={tmp_path / 'bad'}",
                "build",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, probe_fail
        assert "did not preprocess C++" in res.stderr, (probe_fail, res.stderr)


def test_live_coremark_capture_uses_planned_cocotb_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the live parity child's actual environment and consumer selection."""
    from unittest.mock import patch

    import ci_sim_models
    import ci_sim_plan
    from test_run_cocotb import CocotbRunner

    monkeypatch.setenv("FROST_NATIVE_BENCHMARKS", "1")
    monkeypatch.setenv("FROST_SIM_MODELS", "1")
    monkeypatch.setenv("FROST_RANDOM_START_SEED", "parent")
    monkeypatch.delenv("FROST_CALIBRATION_TEST", raising=False)
    monkeypatch.delenv("FROST_CALIBRATION_TRACE_PATH", raising=False)
    _, consumers = ci_sim_plan.plan(True, ci_sim_plan.push_vectors(), event="push")
    plan = consumers["test-native"]["live"]
    monkeypatch.setattr(ci_sim_models, "STORE", tmp_path)
    (tmp_path / "selection.json").write_text(json.dumps(plan))
    case = NATIVE_CASES["coremark_bram"]
    uart = _sample_coremark_uart(223556)

    def child(
        command: list[str], *, env: dict[str, str], **kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        assert "make clean && ./test_run_cocotb.py coremark" in command[-1]
        assert env["FROST_NATIVE_BENCHMARKS"] == "1"
        assert env["FROST_COCOTB_MEM_CONFIG"] == "bram"
        assert "FROST_RANDOM_START_SEED" not in env
        capture = Path(env["FROST_NATIVE_CAPTURE"])
        assert capture.is_dir()
        with patch.dict(os.environ, env, clear=True):
            runner = CocotbRunner.for_test(case.app)
            try:
                merged = runner.setup_environment()
                assert not runner.uses_native_benchmark(merged)
                key = ci_sim_models.group(ci_sim_models.settings("frost", merged))
                assert key in plan["shared"] or key in plan["local"]
                assert merged["FROST_NATIVE_CAPTURE"] == str(capture)
            finally:
                runner.restore_environment()
        summary = _sample_summary(case, uart, 333130, 223556)
        summary.update(
            app=case.app,
            mem_config=case.mem_config,
            image_sha256="c" * 64,
            program_cycles=333130 - RESET_PREFIX,
        )
        (capture / CAPTURE_UART).write_bytes(uart)
        (capture / CAPTURE_SUMMARY).write_text(json.dumps(summary))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", child)
    assert run_live_cocotb_case(case).uart == uart


@pytest.mark.parametrize("name", ["hello_world_bram", "coremark_ddr"])
def test_parse_cocotb_capture(tmp_path: Path, name: str) -> None:
    """Use only dedicated CPU bytes and a unique, internally consistent Run 1."""
    case = NATIVE_CASES[name]
    hello = case.app == "hello_world"
    ticks = None if hello else 223556
    uart = (
        b"[     0 s] Frost: Hello, world!\r\n"
        if ticks is None
        else _sample_coremark_uart(ticks)
    )
    cycles = 11824 if hello else 333130
    summary = {
        "app": case.app,
        "mem_config": case.mem_config,
        "image_sha256": "c" * 64,
        "program_cycles": cycles - case.drain_cycles - 19,
        "cycles": cycles,
        "marker_cycle": cycles - case.drain_cycles,
        "drain_cycles": case.drain_cycles,
        "reset_cycles": 20,
        "verdict_check_cycles": 0 if hello else 512,
        "uart_bytes": len(uart),
        "stop_reason": "marker",
        "passed": True,
        "failed": False,
        "assertions_armed": True,
    }
    capture = tmp_path / CAPTURE_UART
    path = tmp_path / CAPTURE_SUMMARY
    capture.write_bytes(uart)
    encoded = json.dumps(summary)
    path.write_text(encoded)
    result = parse_cocotb_capture(case, tmp_path)
    assert result == ParsedRunResult(cycles, ticks, uart, "c" * 64)
    for bad in ("", encoded + "\n" + encoded, '{"cycles": 42,' + encoded[1:], "[]"):
        path.write_text(bad)
        with pytest.raises(ValueError):
            parse_cocotb_capture(case, tmp_path)
    for key, value in (
        ("program_cycles", 42),
        ("reset_cycles", 19),
        ("marker_cycle", 20),
        ("cycles", cycles + 1),
        ("drain_cycles", 999),
        ("passed", 1),
        ("stop_reason", "timeout"),
        ("failed", True),
        ("assertions_armed", False),
        ("uart_bytes", 0),
        ("image_sha256", ""),
        ("app", "other"),
        ("mem_config", "unknown"),
    ):
        path.write_text(json.dumps({**summary, key: value}))
        with pytest.raises(AssertionError):
            parse_cocotb_capture(case, tmp_path)
    for extra in (b" ", b"  5442.00ns INFO test extra\n", b"<<FAIL>>", b"\xff"):
        capture.write_bytes(uart + extra)
        path.write_text(json.dumps({**summary, "uart_bytes": len(uart) + len(extra)}))
        with pytest.raises(AssertionError):
            parse_cocotb_capture(case, tmp_path)
    if not hello:
        path.write_text(encoded)
        capture.write_bytes(uart.replace(b"reporting rules.", b"reporting rulez."))
        with pytest.raises(AssertionError, match="validation success"):
            parse_cocotb_capture(case, tmp_path)


def test_serial_tx_must_finish_without_surplus_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the idle tail even when TX has already delivered every expected byte."""
    monkeypatch.syspath_prepend(str(REPO_ROOT / "verif"))
    from cocotb_tests import test_real_program as bench

    dut = SimpleNamespace(
        i_clk=object(),
        CLK_FREQ_HZ=4 * bench.UART_BAUD_RATE,
        uart_tx_empty=SimpleNamespace(value=1),
        o_uart_tx=SimpleNamespace(value=1),
    )
    cpu = bench.UartMonitor(dut)
    cpu.output_buffer = "\x00\xff \r\n"
    assert cpu.cpu_bytes() == b"\x00\xff \r\n"
    tx = bench.UartLineMonitor(dut)
    tx.decoded.extend(cpu.cpu_bytes())
    edges = 0

    async def rise(_clock: object) -> None:
        nonlocal edges
        edges += 1
        if edges == 3:
            tx.decoded.append(0)

    monkeypatch.setattr(bench, "RisingEdge", rise)
    with pytest.raises(AssertionError, match="differs.*byte 5"):
        asyncio.run(bench.check_uart_line(dut, cpu, tx))
    dut.uart_tx_empty.value = 0
    tx.decoded.pop()
    with pytest.raises(AssertionError, match="did not become idle"):
        asyncio.run(bench.check_uart_line(dut, cpu, tx))


def test_demo_dockerfile_uses_checked_portable_baseline_build() -> None:
    """Demo Dockerfile builds checked portable x86-64 binaries and handles signals."""
    dockerfile = DEMO_DOCKERFILE.read_text(encoding="utf-8")
    dockerignore = (REPO_ROOT / "demo" / "Dockerfile.dockerignore").read_text(
        encoding="utf-8"
    )
    script_text = DEMO_SCRIPT.read_text(encoding="utf-8")

    assert "PORTABLE=1" in dockerfile
    assert "ASSERTIONS=1" in dockerfile
    assert "ASSERTIONS=0" not in dockerfile
    assert "SAVABLE=0" in dockerfile
    assert "STATIC_RUNTIME=1" in dockerfile
    assert "-march=native" not in dockerfile
    assert "/sys/fs/cgroup/cpu.max" in dockerfile
    assert "FROM ubuntu:26.04" in dockerfile
    assert "USER ubuntu" in dockerfile
    assert "COPY hw/sim/sim_assertions.cpp /src/hw/sim/sim_assertions.cpp" in dockerfile
    assert "!hw/sim/sim_assertions.cpp" in dockerignore
    assert (
        "COPY hw/sim/ddr_line_monitor.sv /src/hw/sim/ddr_line_monitor.sv" in dockerfile
    )
    assert "!hw/sim/ddr_line_monitor.sv" in dockerignore
    assert "hw/sim/native/**" in dockerignore
    assert "frost-native-t" in script_text
    assert "trap 'forward_signal INT 130' INT" in script_text
    assert "trap 'forward_signal TERM 143' TERM" in script_text
    assert 'exec "$MODEL_BIN"' in script_text
    assert "not meaningful at" in script_text

    # Execute the actual BUILD_JOBS shell sanitiser from demo/Dockerfile.
    joined_dockerfile = dockerfile.replace("\\\n", "\n")
    start_marker = 'jobs="${BUILD_JOBS}";'
    end_marker = "make -C /src/hw/sim/native stage-app"
    assert start_marker in joined_dockerfile and end_marker in joined_dockerfile
    jobs_snippet = joined_dockerfile.split(start_marker, 1)[1].split(end_marker, 1)[0]
    sh_script = f'{start_marker}\n{jobs_snippet}\nprintf "%s\\n" "$jobs"\n'

    def _eval_build_jobs(raw_val: str) -> str:
        proc = subprocess.run(
            ["/bin/sh", "-eu", "-c", sh_script],
            env={
                "BUILD_JOBS": raw_val,
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    auto_jobs = int(_eval_build_jobs(""))
    assert 1 <= auto_jobs <= 8
    for bad_jobs in ("0", "000", "abc", "-2", "2.5", " 4"):
        assert _eval_build_jobs(bad_jobs) == "1"
    assert _eval_build_jobs("08") == "8"
    assert _eval_build_jobs("4") == "4"
    assert _eval_build_jobs("16") == "16"


def test_ci_workflow_runs_native_and_demo_image_jobs() -> None:
    """CI workflow runs both test-native and test-demo-image without pushing."""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    assert "test-native" in jobs
    native_job = jobs["test-native"]
    assert workflow["env"]["FROST_NATIVE_CXX"] in ("clang++", "g++")
    assert native_job["env"]["FROST_NATIVE_CXX"] == "g++"
    assert set(native_job["needs"]) == {"build-docker", "build-sim-models", "gate"}
    assert "needs.gate.outputs.full == 'true'" in native_job["if"]
    assert int(native_job["timeout-minutes"]) >= 35
    native_cmds = "\n".join(
        str(step.get("run", "")) for step in native_job.get("steps", [])
    )
    assert any(
        step.get("uses") == "./.github/actions/submodules"
        and step["with"]["paths"] == "sw/apps/coremark/coremark"
        for step in native_job["steps"]
    )
    assert "python3 tests/test_native_sim.py --ci" in native_cmds

    assert "test-demo-image" in jobs
    demo_job = jobs["test-demo-image"]
    assert set(demo_job["needs"]) == {"build-docker", "gate"}
    assert "needs.gate.outputs.full == 'true'" in demo_job["if"]
    assert int(demo_job["timeout-minutes"]) >= 25
    demo_cmds = "\n".join(
        str(step.get("run", "")) for step in demo_job.get("steps", [])
    )
    assert any(
        step.get("uses") == "./.github/actions/submodules"
        and step["with"]["paths"] == "sw/apps/coremark/coremark"
        for step in demo_job["steps"]
    )
    assert any(
        step.get("uses") == "./.github/actions/load-image" for step in demo_job["steps"]
    )
    assert "docker tag frost-dev:latest frost:latest" in demo_cmds
    assert "docker build -f demo/Dockerfile -t frost-demo:local ." in demo_cmds
    assert "docker run --rm frost-demo:local --quick" in demo_cmds
    assert "docker run --rm frost-demo:local --raw" in demo_cmds
    assert "docker run --rm frost-demo:local --threads 1 --app hello_world" in demo_cmds
    assert "Frost: Hello, world!" in demo_cmds
    # The closing table's CoreMark cycles must equal the iteration's cycles it reports.
    assert "Counted while rendering and inside CoreMark's timed loop" in demo_cmds
    assert "clock cycles for this first iteration" in demo_cmds
    # The step's shell is executed against inputs in tests/test_demo_show.py.
    assert "Correct operation validated." in demo_cmds
    assert "Demonstration finished:" in demo_cmds
    # The quick demonstration's self-checks, as frost-show prints them.
    for phrase in (
        "clock cycles, checksum verified.",
        "every CRC correct (validated by CoreMark)",
        "Both programs verified their own results.",
    ):
        assert phrase in demo_cmds
        assert phrase in DEMO_SHOW_CPP.read_text(encoding="utf-8")
    assert "docker push" not in demo_cmds


def test_native_runner_rtl_assertion_finish_and_split_fail(tmp_path: Path) -> None:
    """Check arming, HDL exits, UART verdicts, checkpoint publication and replay."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")
    verify_runner_assertion_finish_and_split_fail(tmp_path)


@pytest.mark.slow
def test_seeded_ddr_coremark_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare cold starts with the same power-up seed with and without DDR stalls."""
    import native_benchmark_runner as native
    from test_run_cocotb import CocotbRunner

    if shutil.which("verilator") is None or not COREMARK_MAIN_C.is_file():
        pytest.skip("requires Verilator and the CoreMark submodule")

    case = NATIVE_CASES["coremark_ddr"]
    for key in tuple(os.environ):
        if key in UNSEEDED_COCOTB_STRIP_ENV or key.startswith(
            ("DDR_MODEL_", "FROST_DDR_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", case.mem_config)
    monkeypatch.setenv("FROST_VERILATOR_THREADS", "1")
    monkeypatch.setenv("FROST_RANDOM_START_SEED", "startup-check")
    spec = native.native_model_spec(os.environ)
    binary, _ = native.build_native_binary(spec, tmp_path)

    for seed in ("startup-check", ""):
        monkeypatch.setenv("FROST_DDR_MODEL_SEED", seed)
        reference = _capture_live_cocotb(case, dict(os.environ))
        # Replay the images that the live child just compiled.
        images = COREMARK_MAIN_C.parents[1]
        assert image_hash(images) == reference.image_sha256
        runner = CocotbRunner.for_test(case.app)
        try:
            env = runner.setup_environment()
            profile = runner._ddr_profile
        finally:
            runner.restore_environment()
        uart = tmp_path / f"{seed or 'default'}.uart"
        summary = uart.with_suffix(".json")
        command = native.build_native_run_command(
            binary,
            mem_dir=images,
            threads=1,
            max_cycles=reference.cycles + COREMARK_CHECK_CYCLES,
            runs=1,
            uart_path=uart,
            summary_path=summary,
            ddr_profile=profile,
            env=env,
            expect_app=case.app,
        )
        subprocess.run(command, cwd=tmp_path, env=env, check=True, timeout=1800)
        result, data = read_summary(summary), uart.read_bytes()
        assert_program_and_summary_invariants(case, result, data, expected_threads=1)
        assert_native_matches_cocotb(case.name, result, data, reference)


@pytest.mark.slow
def test_native_exactness_and_checkpoints(tmp_path: Path) -> None:
    """Checked native simulation matches live cocotb runs across BRAM, DDR, and restore."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")
    if not COREMARK_MAIN_C.is_file():
        pytest.skip("coremark submodule is not initialized")
    run_exactness_suite(ci_only=False, check_checkpoints=True, work_dir=tmp_path)


def main(argv: list[str] | None = None) -> int:
    """Run the native simulation checks from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--ci",
        action="store_true",
        help=(
            "compare live unseeded cocotb runs of BRAM and DDR hello_world and BRAM "
            "coremark with the shipped portable checked native binary and check "
            "demo/run_demo.sh"
        ),
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help=(
            "compare all four BRAM/DDR hello_world and coremark runs against live "
            "unseeded cocotb runs plus SAVABLE=1 BRAM/DDR hello_world checkpoint replay"
        ),
    )
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="frost-native-test-") as tmp:
        run_exactness_suite(
            ci_only=bool(args.ci),
            check_checkpoints=not bool(args.ci),
            work_dir=Path(tmp),
        )
    print("Native RTL simulation checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# A scripted retirement timeline for the --regions counters. As in the RTL, the
# head PCs are valid in the clock in which an instruction commits and the
# retirement counts are registered one clock later. Events (clock: PCs): 100: 0x10;
# 103: 0x14 and 0x18 together; 104: 0x1c, a branch; 108: 0x20; 109: 0x24 and 0x28
# together; 112: 0x2c; 116: 0x30 and 0x34, both branches.
_REGION_TIMELINE_SV = """\
module reorder_buffer (
    input  logic        i_clk,
    output logic [ 1:0] o_retire_now,
    output logic [ 1:0] o_branch_now
);
  integer retire_trace_fd;
  logic [ 5:0] count = 6'd3;
  logic [63:0] head_pc;
  logic [63:0] head_next_pc;
  int unsigned k = 0;
  initial retire_trace_fd = $fopen("retire_trace.log", "w");
  always_ff @(posedge i_clk) k <= k + 1;
  always_comb begin
    o_retire_now = 2'd0;
    o_branch_now = 2'd0;
    head_pc = 64'h0;
    head_next_pc = 64'h0;
    case (k)
      100: begin o_retire_now = 2'd1; head_pc = 64'h10; end
      103: begin o_retire_now = 2'd2; head_pc = 64'h14; head_next_pc = 64'h18; end
      104: begin o_retire_now = 2'd1; head_pc = 64'h1c; o_branch_now = 2'd1; end
      108: begin o_retire_now = 2'd1; head_pc = 64'h20; end
      109: begin o_retire_now = 2'd2; head_pc = 64'h24; head_next_pc = 64'h28; end
      112: begin o_retire_now = 2'd1; head_pc = 64'h2c; end
      116: begin
        o_retire_now = 2'd2; head_pc = 64'h30; head_next_pc = 64'h34; o_branch_now = 2'd2;
      end
      default: ;
    endcase
  end
endmodule

module sub_tomasulo (
    input  logic       i_clk,
    output logic [1:0] o_retire_now,
    output logic [1:0] o_branch_now
);
  reorder_buffer u_rob (.i_clk(i_clk), .o_retire_now(o_retire_now), .o_branch_now(o_branch_now));
endmodule

module cpu_ooo (input logic i_clk);
  logic [1:0] now_count;
  logic [1:0] now_branch;
  logic dbg_trap_taken_q /* verilator public_flat_rd */ = 1'b0;
  logic dbg_rob_commit_reg_valid /* verilator public_flat_rd */ = 1'b1;
  logic dbg_rob_commit_2_reg_valid /* verilator public_flat_rd */ = 1'b1;
  logic [63:0] dbg_rob_commit_reg_pc /* verilator public_flat_rd */ = 64'h100;
  logic [63:0] dbg_rob_commit_2_reg_pc /* verilator public_flat_rd */ = 64'h104;
  logic [1:0] csr_priv = 2'd3;
  logic [1:0] instruction_retired_count = 2'd0;
  logic [1:0] commit_branch_retired_count = 2'd0;
  logic [1:0] commit_branch_mispredict_count = 2'd0;
  always_ff @(posedge i_clk) begin
    instruction_retired_count <= now_count;
    commit_branch_retired_count <= now_branch;
  end
  sub_tomasulo u_tomasulo (.i_clk(i_clk), .o_retire_now(now_count), .o_branch_now(now_branch));
endmodule

"""


@pytest.fixture(scope="module")
def region_runner(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[..., dict[str, int]]:
    """Build the scripted-timeline runner once; return a function that counts a region."""
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed in this environment")
    tmp_path = tmp_path_factory.mktemp("region_runner")
    head = _SYNTHETIC_FROST_HARNESS_SV[
        : _SYNTHETIC_FROST_HARNESS_SV.index("module reorder_buffer")
    ]
    tail = _SYNTHETIC_FROST_HARNESS_SV[
        _SYNTHETIC_FROST_HARNESS_SV.index("module sub_hart") :
    ]
    harness_sv = tmp_path / "region_harness.sv"
    harness_sv.write_text(head + _REGION_TIMELINE_SV + tail, encoding="utf-8")
    mdir = tmp_path / "obj_dir"
    _run_checked(
        [
            "verilator",
            "--cc",
            "--exe",
            "--top-module",
            "frost",
            "--prefix",
            "Vtop",
            "-o",
            "frost-native-region-test",
            "--Mdir",
            str(mdir),
            str(NATIVE_VLT),
            str(harness_sv),
            "--timescale",
            "1ns/1ps",
            "-Wno-UNUSED",
            "-CFLAGS",
            "-std=c++17 -Wall -Wextra -DFROST_COMPILED_THREADS=1",
            str(NATIVE_MAIN_CPP),
            str(SIM_ASSERTIONS_CPP),
        ],
        cwd=tmp_path,
    )
    cores = max(1, min(4, _effective_cpu_count()))
    _run_checked(["make", "-C", str(mdir), "-f", "Vtop.mk", f"-j{cores}"], cwd=tmp_path)
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    (mem_dir / "sw.mem").write_text("00000000\n", encoding="utf-8")
    (mem_dir / "sw64.mem").write_text("0000000000000000\n", encoding="utf-8")
    (mem_dir / "sw_ddr.mem").write_text("00000000\n", encoding="utf-8")

    def counted(
        start: int, end: int, skips: tuple[tuple[int, int], ...] = ()
    ) -> dict[str, int]:
        regions = tmp_path / f"regions_{start:x}_{end:x}.txt"
        regions.write_text(
            f"start {start:#x}\nend {end:#x}\n"
            + "".join(f"skip {lo:#x} {hi:#x}\n" for lo, hi in skips)
            + "rob_depth 32\n",
            encoding="utf-8",
        )
        stats = tmp_path / f"stats_{start:x}_{end:x}.txt"
        stats.unlink(missing_ok=True)
        subprocess.run(
            [
                str(mdir / "frost-native-region-test"),
                "--mem-dir",
                str(mem_dir),
                "--max-cycles",
                "400",
                "--stop",
                "",
                "--stats",
                str(stats),
                "--stats-interval",
                "100",
                "--regions",
                str(regions),
                "--quiet-summary",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        last = stats.read_text(encoding="utf-8").splitlines()[-1]
        fields = {k: int(v) for k, v in (f.split("=") for f in last.split())}
        assert fields["final"] == 1 and fields["cycle"] == 400, last
        return fields

    return counted


def test_region_counts_follow_the_retirement_clock(
    region_runner: Callable[..., dict[str, int]],
) -> None:
    """--regions charges width and branches to the instructions that retired them."""
    # From the first retirement to the last: 12 clocks; 7 instructions retire in
    # five clocks (two retire two together, three retire one); the branch is one.
    whole = region_runner(0x10, 0x2C)
    assert whole["region_cycles"] == 12
    assert whole["region_instructions"] == 7
    assert whole["region_retired2"] == 2
    assert whole["region_retired1"] == 3
    assert whole["region_retired0"] == 7
    assert whole["region_branches"] == 1
    assert whole["rob_depth"] == 32
    # The second instruction of a dual retirement starts it; the branch alone
    # follows one clock later.
    branch = region_runner(0x18, 0x1C)
    assert (branch["region_cycles"], branch["region_instructions"]) == (1, 1)
    assert (branch["region_retired1"], branch["region_retired2"]) == (1, 0)
    assert branch["region_branches"] == 1
    # A dual retirement in the region is charged as dual, not split across clocks.
    dual = region_runner(0x20, 0x28)
    assert (dual["region_cycles"], dual["region_instructions"]) == (1, 2)
    assert (dual["region_retired2"], dual["region_retired1"]) == (1, 0)


def test_region_with_start_and_end_on_the_same_retirement_is_empty(
    region_runner: Callable[..., dict[str, int]],
) -> None:
    """A start and an end that retire together bound a region of zero cycles."""
    empty = region_runner(0x14, 0x18)
    assert (empty["region_cycles"], empty["region_instructions"]) == (0, 0)
    assert empty["region_branches"] == 0
    assert (
        empty["region_retired0"]
        == empty["region_retired1"]
        == empty["region_retired2"]
        == 0
    )


def test_region_leaves_out_cycles_that_end_in_skipped_instructions(
    region_runner: Callable[..., dict[str, int]],
) -> None:
    """Cycles that end in a skipped instruction are left out with that instruction."""
    skipped = region_runner(0x10, 0x2C, skips=((0x1C, 0x20),))
    assert skipped["region_cycles"] == 12 - 1
    assert skipped["region_instructions"] == 6
    assert skipped["region_branches"] == 0


def test_region_splits_the_branches_of_a_pair_that_straddles_a_skipped_range(
    region_runner: Callable[..., dict[str, int]],
) -> None:
    """Two branch events in a pair with one skipped instruction count one."""
    straddle = region_runner(0x2C, 0x34, skips=((0x34, 0x38),))
    assert (straddle["region_cycles"], straddle["region_instructions"]) == (4, 1)
    assert straddle["region_branches"] == 1


def _load_boot_runner(name: str) -> Any:
    """Import hw/sim/native/NAME.py as a module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, NATIVE_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "stop_reason,marker_cycle,status,message",
    [
        ("custom_marker", 17, 0, "reached 'boot ready' at cycle 17"),
        ("timeout", None, 1, "did not reach 'boot ready' in 40 cycles"),
        ("uart_failure", 17, 1, "reached 'boot ready' at cycle 17"),
    ],
)
def test_uboot_reports_stop_text_separately_from_native_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stop_reason: str,
    marker_cycle: int | None,
    status: int,
    message: str,
) -> None:
    """The native program verdict is separate from seeing a custom stop text."""
    runner = _load_boot_runner("uboot_boot")
    for name in ("firmware", "payload", "frost.dtb", "sw.mem", "sw_ddr.mem"):
        (tmp_path / name).write_bytes(b"fixture")
    model = tmp_path / "sim_build/model_fixture/frost-native"
    model.parent.mkdir(parents=True)
    model.touch()

    def run(command: list[str], **_options: Any) -> SimpleNamespace:
        assert command[0] == str(model)
        summary = Path(command[command.index("--summary-json") + 1])
        summary.write_text(
            json.dumps(
                dict(
                    marker_cycle=marker_cycle,
                    cycles=40,
                    passed=False,
                    stop_reason=stop_reason,
                )
            )
        )
        return SimpleNamespace(returncode=status)

    commands: list[list[str]] = []
    monkeypatch.delenv("FROST_RVY", raising=False)
    monkeypatch.setattr(runner, "run", commands.append)
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert (
        runner.main(
            [
                "--firmware",
                str(tmp_path / "firmware"),
                "--payload",
                str(tmp_path / "payload"),
                "--out",
                str(tmp_path),
                "--stop",
                "boot ready",
            ]
        )
        == status
    )
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"uboot_boot.py: {message} ({stop_reason}, exit {status})"
    )
    assert "--rvy-hybrid" in commands[0]
    assert (
        f"FROST_VERILATOR_EXTRA_ARGS={runner.design_defines(False, True)}"
        in commands[-1]
    )


@pytest.mark.parametrize("name", ["flash_boot", "uboot_boot"])
def test_boot_runners_build_the_design_of_each_profile(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boot runners default to integer programs on Zyhybrid.

    FROST_RVY=0 selects the integer design without RVY.
    uboot_boot.py also takes --hybrid with --purecap, for the purecap
    OpenSBI and U-Boot built for the same design, and gives both capability
    designs the sparse DDR model that holds the tag table, which flash_boot.py
    builds for every design.
    """
    runner = _load_boot_runner(name)

    def defines(purecap: bool, hybrid: bool) -> list[str]:
        design = runner.design_defines(purecap, hybrid)
        return list(design) if isinstance(design, tuple) else design.split()

    monkeypatch.setenv("FROST_RVY", "0")
    integer = defines(False, False)
    assert not any("FROST_RVY" in word for word in integer)
    with pytest.raises(ValueError, match="FROST_RVY=0"):
        defines(False, True)
    monkeypatch.delenv("FROST_RVY")
    assert defines(False, False) == defines(False, True)
    ddr = (
        ["-DFROST_WIDE_DDR_TEST", "-DFROST_DDR_CAPACITY_LOG2_BYTES=31"]
        if name == "uboot_boot"
        else []
    )
    assert defines(True, False) == integer + ["+define+FROST_RVY=1"] + ddr
    assert (
        defines(False, True)
        == integer
        + [
            "+define+FROST_RVY=1",
            "+define+FROST_RVY_HYBRID=1",
        ]
        + ddr
    )
    source = (NATIVE_DIR / f"{name}.py").read_text(encoding="utf-8")
    exclusive = "builds = parser.add_mutually_exclusive_group()" in source
    assert exclusive == (name == "flash_boot")
    if name == "uboot_boot":
        assert defines(True, True) == defines(False, True)


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
def test_uboot_boot_purecap_tree_advertises_the_purecap_build(tmp_path: Path) -> None:
    """A purecap run packs the board's tree with the purecap extensions."""
    runner = _load_boot_runner("uboot_boot")
    packer: Any = runner.load_packer()
    packed = tmp_path / "frost.dts"
    packed.write_text(
        packer.gen_dts(
            clk_hz=runner.SIM_CLK_HZ,
            initrd_range=None,
            bootargs="",
            model="boot lane",
            mem_size=0x400_0000,
            board="vcu118",
            vector=False,
        )
    )
    blob = runner.purecap_device_tree(packed, tmp_path).read_bytes()
    listed = packer.verify_dtb_vector_properties(
        blob, expected_vector=False, expected_vlen=256, source="purecap tree"
    )
    for names in listed.values():
        assert {"y", "zylg", "zca", "svyrg"} <= names
        assert not names & {"c", "ssnpm"}
    # The second packing checks the tree as it checks any supplied one, for the
    # purecap-only design; the other two designs refuse it.
    checks = dict(
        board="vcu118",
        vector=False,
        vlen=256,
        clk_hz=runner.SIM_CLK_HZ,
        mem_limit=0x400_0000,
        source="purecap tree",
    )
    size = packer.validate_platform_dtb(blob, rvy_purecap=True, **checks)
    assert size == 0x400_0000
    with pytest.raises(ValueError, match="not those of a design without RVY"):
        packer.validate_platform_dtb(blob, **checks)
    with pytest.raises(ValueError, match="not those of the RVY hybrid design"):
        packer.validate_platform_dtb(blob, rvy_hybrid=True, **checks)


@pytest.mark.parametrize("design", [[], ["--purecap"], ["--hybrid"]])
def test_uboot_boot_keeps_capability_memory_below_the_tag_table(
    design: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The tree's memory of a capability design ends below the tag table."""
    runner = _load_boot_runner("uboot_boot")
    argv = ["--firmware", "f", "--payload", "p", "--out", str(tmp_path / "out")]
    with pytest.raises(SystemExit):
        runner.main([*argv, *design, "--ddr-bytes", "0x80000000"])
    assert "tag table" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(shutil.which("dtc") is None, reason="dtc is not installed")
def test_flash_boot_packs_its_stand_in_images(tmp_path: Path) -> None:
    """The flash image packer accepts the stand-in tree of flash_boot.py."""
    runner = _load_boot_runner("flash_boot")
    sys.path.insert(0, str(runner.FLASH_TOOLS))
    try:
        packer: Any = importlib.import_module("make_flash_image")
    finally:
        sys.path.remove(str(runner.FLASH_TOOLS))
    tree = tmp_path / "standin.dtb"
    subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb", "-o", str(tree), str(runner.DEVICE_TREE)],
        check=True,
    )
    program = tmp_path / "sw.bin"
    program.write_bytes(bytes(64))
    components = {name: program for name in runner.PROGRAMS} | {"DTB": tree}
    image = tmp_path / "spi_flash.bin"
    packer.build_flash_image(REPO_ROOT, image, components)
    assert tree.read_bytes() in image.read_bytes()
