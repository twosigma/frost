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

"""Fail-closed multi-model Verilator C++ identity check for Tier-1 CI.

Elaborates every distinct Tier-1 Cocotb model configuration through
``tests/Makefile`` and every distinct Tier-1 native model specification through
``hw/sim/native/Makefile`` (stopping at ``Vtop.mk`` +
``fix_verilator_mtask_ids.py`` without running C++ compilation), computes
line-number-normalized digests over all generated C++ sources plus a closed
non-RTL input digest covering both Cocotb and native harnesses, reconciles the
planned Tier-1 DDR model set fail-closed, and validates any restored pass
marker against GitHub Actions history on ``main``.

Pure standard-library module at top-level import so ``decide`` and ``record``
run directly on bare hosted runners while ``compute`` runs inside the FROST
container image.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

import ci_config
import ci_main_runs
import ci_reuse
import ci_sim_models
import native_benchmark_runner

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 2
CACHE_PREFIX = "ci-config-id-v2"
MARKER_FILE = "identity-marker.json"
DEFAULT_WORKERS = 4
RECORD_JOB_NAME = "Record Tier 1 config identity"

NATIVE_NON_RTL_FILES: tuple[str, ...] = (
    "hw/sim/native/Makefile",
    "hw/sim/native/checkpoint_serializers.h",
    "hw/sim/native/coremark_report.h",
    "hw/sim/native/frost_native.vlt",
    "hw/sim/native/frost_native_random_start.vlt",
    "hw/sim/native/main.cpp",
)

CORE_NON_RTL_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "tests/Makefile",
    "tests/cocotb_test_filter.mk",
    "tests/architecture_manifest.json",
    "tests/conftest.py",
    "tests/test_run_cocotb.py",
    "tests/sim_rvy.py",
    "tests/ci_sim_models.py",
    "tests/ci_sim_plan.py",
    "tests/ci_sim_reuse.py",
    "tests/ci_reuse.py",
    "tests/ci_main_runs.py",
    "tests/ci_matrix.py",
    "tests/ci_formal.py",
    "tests/ci_formal_memory.py",
    "tests/ci_transfers.py",
    "tests/ci_parallel.py",
    "tests/ci_parallel_worker.py",
    "tests/ci_verilator.py",
    "tests/ci_config.py",
    "tests/ci_config_identity.py",
    "tests/ci_testrig.py",
    "tests/random_start_sweep.py",
    "tests/cocotb_report.py",
    "tests/coverage_report.py",
    "tests/coverage_toggle.py",
    "tests/coverage_toggle.json",
    "tests/irq_latency_limits.py",
    "tests/native_benchmark_runner.py",
    "tests/native_result.py",
    "tests/vector_perf.py",
    "tests/vector_perf_shapes.py",
    "tests/vector_pmu.py",
    "tests/vector_string_shards.py",
    "tests/real_program_limits.py",
    "tests/rva23_reference.py",
    "tests/suite_guard.py",
    "tests/raytrace_uart.py",
    "tests/sw_runtime.c",
    "tests/fixtures/ci_unit_budgets.json",
    "tests/fixtures/irq_take_latency_fill_controls.json",
    "tests/fixtures/irq_take_latency_profile.json",
    "tests/fixtures/vector_string_shards.json",
    "sw/apps/arch_test/target_reference.py",
    "sw/apps/compile_app.py",
    "sw/apps/software_registry.py",
    "sw/apps/coremark_report.py",
    "sw/apps/riscv_toolchain.py",
    "scripts/frost.py",
    "hw/sim/rvy_options.mk",
    "hw/sim/fix_verilator_mtask_ids.py",
    "hw/sim/fp_softfloat_ref.c",
    "hw/sim/frost_cocotb_visibility.vlt",
    "hw/sim/ddr_line_monitor.sv",
    "hw/sim/sim_assertions.cpp",
    *NATIVE_NON_RTL_FILES,
    "verif/__init__.py",
    "verif/config.py",
    "verif/ddr_timing.py",
    "verif/verification_types.py",
    "fpga/common/bf16.py",
    "fpga/common/zvvm.py",
    "fpga/debug/openocd_bscan_common.cfg",
    "fpga/debug/openocd_sim.cfg",
    "fpga/flash/make_flash_image.py",
    ".github/actions/sim-models/action.yml",
    ".github/actions/submodules/action.yml",
    ".github/workflows/ci.yml",
    ".github/workflows/multi-config-sweep.yml",
)

CORE_NON_RTL_TREES: tuple[str, ...] = (
    "hw/sim/native",
    "verif/cocotb_tests",
    "verif/utils",
    "verif/encoders",
    "verif/models",
    "verif/targets",
    "sw/common",
    "sw/lib",
)

_DOC_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "verif/cocotb_tests/",
    "hw/sim/native/",
)

_NATIVE_HARNESS_EXTRA_FILES: tuple[str, ...] = (
    "hw/sim/rvy_options.mk",
    "tests/sim_rvy.py",
    "hw/sim/ddr_line_monitor.sv",
    "hw/sim/sim_assertions.cpp",
    "hw/sim/fix_verilator_mtask_ids.py",
)
_NATIVE_HARNESS_SKIP_DIRS: frozenset[str] = frozenset(
    {"sim_build", "__pycache__", ".git"}
)
_NATIVE_SPEC_INT_FIELDS: frozenset[str] = frozenset(
    {
        "threads",
        "assertions",
        "random_start",
        "runtime_ddr",
        "portable",
        "static_runtime",
        "sim_mem_size_bytes",
        "sim_fast_maint",
        "memory_link_stages",
        "ddr_model_bytes",
        "enable_cached_tier",
        "misaligned_hw",
    }
)
_NATIVE_SPEC_BINARY_FIELDS: frozenset[str] = frozenset(
    {
        "assertions",
        "random_start",
        "runtime_ddr",
        "portable",
        "static_runtime",
    }
)
_NATIVE_SPEC_STR_FIELDS: frozenset[str] = frozenset({"verilator_extra_args", "cxx"})
_NATIVE_SPEC_FIELDS: frozenset[str] = _NATIVE_SPEC_INT_FIELDS | _NATIVE_SPEC_STR_FIELDS
_ALLOWED_MODEL_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"models", "native_models", "apps", "tests"}
)

TIER1_SUBMODULES: tuple[str, ...] = (
    "sw/FreeRTOS-Kernel",
    "sw/apps/coremark/coremark",
    "sw/apps/coremark_pro/coremark-pro",
)

_RAW_STRING_PREFIXES: tuple[str, ...] = ('u8R"', 'uR"', 'UR"', 'LR"', 'R"')
_VL_LOC_MACROS: tuple[str, ...] = ("VL_STOP_MT", "VL_FATAL_MT", "VL_WARN_MT")

_MARKER_REQUIRED_FIELDS = frozenset(
    {
        "schema",
        "profile",
        "identity_key",
        "run_id",
        "run_number",
        "run_attempt",
        "commit",
        "main_lifetime",
        "main_block",
        "tier1_job_names",
    }
)


@dataclass(frozen=True)
class IdentityDecision:
    """Result of evaluating whether Tier-1 DDR simulations must run."""

    run_programs: bool
    reason: str


@dataclass(frozen=True)
class ParsedModelConfigs:
    """Validated cocotb and native model descriptors parsed from a JSON payload."""

    cocotb_models: dict[str, dict[str, str]]
    native_models: dict[str, dict[str, Any]]
    native_models_explicit: bool
    app_dirs: list[str]
    apps_explicit: bool
    test_names: list[str]
    tests_explicit: bool


@dataclass(frozen=True)
class PlannedTier1Models:
    """Authoritative cocotb and native models planned for a Tier-1 DDR matrix."""

    cocotb_models: dict[str, dict[str, str]]
    native_models: dict[str, dict[str, Any]]
    app_dirs: list[str]
    test_names: list[str]


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _match_raw_string_start(source: str, pos: int) -> tuple[int, str] | None:
    """Match ``[u8|u|U|L]R"delim(`` at ``pos`` and return ``(body_start, delim)``."""
    if pos > 0 and _is_ident_char(source[pos - 1]):
        return None
    prefix = ""
    for candidate in _RAW_STRING_PREFIXES:
        if source.startswith(candidate, pos):
            prefix = candidate
            break
    if not prefix:
        return None
    delim_start = pos + len(prefix)
    limit = min(len(source), delim_start + 17)
    for idx in range(delim_start, limit):
        c = source[idx]
        if c == "(":
            return idx + 1, source[delim_start:idx]
        if c in " \t\n\r\v\f)\\":
            return None
    return None


def _match_line_directive(source: str, pos: int) -> int | None:
    """Match a lexical ``#line <num> ...`` directive starting at ``pos``."""
    n = len(source)
    j = pos + 1
    while j < n and source[j] in (" ", "\t"):
        j += 1
    if not source.startswith("line", j):
        return None
    j += 4
    if j >= n or source[j] not in (" ", "\t"):
        return None
    while j < n and source[j] in (" ", "\t"):
        j += 1
    if j >= n or not source[j].isdigit():
        return None
    while j < n:
        if source[j] == "\\" and j + 1 < n and source[j + 1] == "\n":
            j += 2
            continue
        if source[j] == "\\" and j + 2 < n and source[j + 1 : j + 3] == "\r\n":
            j += 3
            continue
        if source[j] in ("\n", "\r"):
            break
        j += 1
    return j


def _match_vl_loc_macro(source: str, pos: int) -> tuple[str, int] | None:
    """Match ``VL_{STOP,FATAL,WARN}_MT("...", <digits>,`` at lexical ``pos``."""
    if pos > 0 and _is_ident_char(source[pos - 1]):
        return None
    n = len(source)
    macro = ""
    for candidate in _VL_LOC_MACROS:
        end = pos + len(candidate)
        if source.startswith(candidate, pos) and (
            end >= n or not _is_ident_char(source[end])
        ):
            macro = candidate
            break
    if not macro:
        return None
    j = pos + len(macro)
    while j < n and source[j] in " \t\r\n":
        j += 1
    if j >= n or source[j] != "(":
        return None
    j += 1
    while j < n and source[j] in " \t\r\n":
        j += 1
    if j >= n or source[j] != '"':
        return None
    j += 1
    while j < n:
        c = source[j]
        j += 1
        if c == "\\" and j < n:
            j += 1
        elif c == '"':
            break
    else:
        return None
    while j < n and source[j] in " \t\r\n":
        j += 1
    if j >= n or source[j] != ",":
        return None
    j += 1
    while j < n and source[j] in " \t\r\n":
        j += 1
    digit_start = j
    while j < n and source[j].isdigit():
        j += 1
    if j == digit_start:
        return None
    while j < n and source[j] in " \t\r\n":
        j += 1
    if j >= n or source[j] != ",":
        return None
    return macro, j + 1


def normalize_verilator_cpp(source: str) -> str:
    """Normalize Verilator-generated C++ for location-only line-number shifts.

    Uses a single-pass C++ lexical scanner that preserves ordinary string/char
    literals and C++ raw string literals (``R"delim(...)delim"``) verbatim,
    strips comments and top-level ``#line`` directives outside literals, and
    normalizes only the filename/line-number arguments of lexical
    ``VL_STOP_MT`` / ``VL_FATAL_MT`` / ``VL_WARN_MT`` invocations outside
    literals and comments.
    """
    lines: list[str] = []
    buf: list[str] = []
    has_raw_literal = False
    at_line_start = True
    n = len(source)
    i = 0

    def flush_line() -> None:
        nonlocal has_raw_literal, at_line_start
        text = "".join(buf)
        buf.clear()
        if has_raw_literal:
            lines.append(text.rstrip(" \t\r"))
        else:
            trimmed = text.rstrip()
            if trimmed.strip():
                lines.append(trimmed)
        has_raw_literal = False
        at_line_start = True

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if ch == "\n":
            flush_line()
            i += 1
            continue
        if ch == "\r" and nxt == "\n":
            flush_line()
            i += 2
            continue

        if ch in ("R", "u", "U", "L"):
            raw_match = _match_raw_string_start(source, i)
            if raw_match is not None:
                body_start, delim = raw_match
                closing = f'){delim}"'
                end_idx = source.find(closing, body_start)
                end_pos = n if end_idx < 0 else end_idx + len(closing)
                buf.append(source[i:end_pos])
                has_raw_literal = True
                at_line_start = False
                i = end_pos
                continue

        if ch in ('"', "'"):
            quote = ch
            start = i
            i += 1
            while i < n:
                c = source[i]
                i += 1
                if c == "\\" and i < n:
                    i += 1
                elif c == quote:
                    break
            buf.append(source[start:i])
            at_line_start = False
            continue

        if ch == "/" and nxt == "/":
            i += 2
            while i < n:
                if source[i] == "\\" and i + 1 < n and source[i + 1] == "\n":
                    i += 2
                    continue
                if source[i] == "\\" and i + 2 < n and source[i + 1 : i + 3] == "\r\n":
                    i += 3
                    continue
                if source[i] in ("\n", "\r"):
                    break
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            saw_newline = False
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                if source[i] == "\n":
                    flush_line()
                    saw_newline = True
                i += 1
            i = min(n, i + 2)
            if not saw_newline and not at_line_start:
                buf.append(" ")
            continue

        if at_line_start and ch == "#":
            directive_end = _match_line_directive(source, i)
            if directive_end is not None:
                i = directive_end
                continue

        if ch == "V":
            vl_match = _match_vl_loc_macro(source, i)
            if vl_match is not None:
                macro, next_i = vl_match
                buf.append(f'{macro}("<file>", 0,')
                at_line_start = False
                i = next_i
                continue

        buf.append(ch)
        if ch not in (" ", "\t"):
            at_line_start = False
        i += 1

    if buf:
        flush_line()
    return "\n".join(lines) + ("\n" if lines else "")


def digest_sim_build_cpp(sim_build: Path) -> str:
    """Hash all normalized ``.cpp`` and ``.h`` files emitted in ``sim_build``.

    Conservatively includes all generated headers/sources (including
    ``*_vm_classes*``) so no generated logic can be silently skipped.
    """
    if not sim_build.is_dir():
        raise ValueError(f"missing Verilator build directory: {sim_build}")
    files = sorted(
        path
        for path in sim_build.rglob("*")
        if path.is_file() and path.suffix in (".cpp", ".h")
    )
    if not files:
        raise ValueError(f"no generated .cpp/.h files found in {sim_build}")
    hasher = hashlib.sha256()
    for path in files:
        rel = path.relative_to(sim_build).as_posix()
        normalized = normalize_verilator_cpp(
            path.read_text(encoding="utf-8", errors="surrogateescape")
        )
        hasher.update(rel.encode("utf-8") + b"\0")
        hasher.update(normalized.encode("utf-8", errors="surrogateescape") + b"\0")
    return hasher.hexdigest()


def _verilator_only_env(
    config: Mapping[str, str],
    root: Path,
    sim_build: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct the clean Make environment for Verilator-only generation."""
    source_env = os.environ if base_env is None else base_env
    stripped = set(ci_sim_models.MAKEFILE_BUILD_VARIABLES) | {
        "FROST_RANDOM_START",
        "FROST_RANDOM_START_SEED",
        "FROST_DDR_TIMING_ARGS",
        "FROST_SIM_IMPORT",
        "FROST_SIM_EXPORT",
        "FROST_VERILATOR_EXTRA_ARGS",
    }
    env = {k: v for k, v in source_env.items() if k not in stripped}
    env.update(config)
    env["ROOT"] = str(root)
    env["SIM_BUILD"] = str(sim_build)
    env["FROST_SKIP_SUBMODULE_INIT"] = "1"
    return env


def elaborate_model_config(
    model_key: str,
    config: Mapping[str, str],
    work_dir: Path,
    *,
    root: Path = ROOT,
    base_env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Run tests/Makefile through Vtop.mk (+ mtask fixer) and hash its C++."""
    sim_build = (work_dir / model_key).resolve()
    if sim_build.exists():
        shutil.rmtree(sim_build)
    sim_build.mkdir(parents=True, exist_ok=True)
    env = _verilator_only_env(config, root, sim_build, base_env=base_env)
    tests_dir = root / "tests"
    vtop_mk = sim_build / "Vtop.mk"
    subprocess.run(
        [
            "make",
            "-C",
            str(tests_dir),
            f"ROOT={root}",
            f"SIM_BUILD={sim_build}",
            str(vtop_mk),
        ],
        env=env,
        check=True,
    )
    top = config.get("TOPLEVEL", "frost")
    extra_args = config.get("FROST_VERILATOR_EXTRA_ARGS", "")
    threads = ci_sim_models.effective_verilator_threads(top, env)
    if threads > 1 or "--threads" in extra_args:
        fixer = root / "hw/sim/fix_verilator_mtask_ids.py"
        subprocess.run(
            [sys.executable, str(fixer), str(sim_build)],
            env=env,
            check=True,
        )
    return model_key, digest_sim_build_cpp(sim_build)


def _validate_cocotb_config(key: str, raw_cfg: Any) -> dict[str, str]:
    """Validate one cocotb model configuration mapping."""
    if not isinstance(raw_cfg, Mapping) or not raw_cfg:
        raise ValueError(f"model {key!r} is missing non-empty config mapping")
    cleaned: dict[str, str] = {}
    for cfg_key, cfg_val in raw_cfg.items():
        if not isinstance(cfg_key, str) or not isinstance(cfg_val, str):
            raise ValueError(
                f"model {key!r} config entry ({cfg_key!r}: {cfg_val!r}) must be strings"
            )
        cleaned[cfg_key] = cfg_val
    return cleaned


def validate_native_spec(key: str, raw_spec: Any) -> dict[str, Any]:
    """Validate one frost-native build specification and verify its model key."""
    ci_sim_models._validate_model_key(key, label="native model key")
    if not isinstance(raw_spec, Mapping):
        raise ValueError(f"native model {key!r} is missing spec mapping")
    spec_keys = set(raw_spec.keys())
    if spec_keys != _NATIVE_SPEC_FIELDS:
        missing = sorted(_NATIVE_SPEC_FIELDS - spec_keys)
        extra = sorted(spec_keys - _NATIVE_SPEC_FIELDS)
        raise ValueError(
            f"native model {key!r} has invalid spec fields "
            f"(missing={missing}, unexpected={extra})"
        )
    spec: dict[str, Any] = {}
    for field in sorted(_NATIVE_SPEC_INT_FIELDS):
        value = raw_spec[field]
        if type(value) is not int or value < 0:
            raise ValueError(
                f"native model {key!r} field {field!r} must be a non-negative int, "
                f"got {value!r}"
            )
        if field == "threads" and value < 1:
            raise ValueError(
                f"native model {key!r} field 'threads' must be >= 1, got {value!r}"
            )
        if field in _NATIVE_SPEC_BINARY_FIELDS and value not in (0, 1):
            raise ValueError(
                f"native model {key!r} field {field!r} must be 0 or 1, got {value!r}"
            )
        spec[field] = value
    for field in sorted(_NATIVE_SPEC_STR_FIELDS):
        value = raw_spec[field]
        if not isinstance(value, str):
            raise ValueError(
                f"native model {key!r} field {field!r} must be a string, got {value!r}"
            )
        spec[field] = value
    normalized_cxx = ci_sim_models.normalize_simulation_compiler(spec["cxx"])
    if spec["cxx"] != normalized_cxx:
        raise ValueError(f"native model {key!r} has non-normalized cxx {spec['cxx']!r}")
    expected_key = native_benchmark_runner.native_model_key(spec)
    if key != expected_key:
        raise ValueError(
            f"native model key mismatch: got {key!r}, expected {expected_key!r}"
        )
    return spec


def _classify_model_entry(
    entry: Any,
    *,
    allow_config: bool = True,
    allow_native: bool = True,
) -> tuple[str, str, dict[str, Any]]:
    """Classify one model descriptor strictly as cocotb or native; fail closed otherwise."""
    if not isinstance(entry, Mapping):
        raise ValueError(f"model descriptor must be a mapping, got {entry!r}")
    if "key" not in entry or not isinstance(entry["key"], str):
        raise ValueError(f"model descriptor is missing string 'key': {entry!r}")
    key = ci_sim_models._validate_model_key(entry["key"])
    payload_keys = set(entry.keys()) - {"key"}
    if payload_keys == {"config"} and allow_config:
        return "config", key, _validate_cocotb_config(key, entry["config"])
    if payload_keys == {"native"} and allow_native:
        return "native", key, validate_native_spec(key, entry["native"])
    raise ValueError(
        f"unsupported or malformed model descriptor {key!r}: "
        f"keys={sorted(entry.keys())}"
    )


def digest_native_harness_sources(root: Path) -> str:
    """Hash all non-Markdown native harness and build sources on disk under ``root``."""
    repo = root.resolve()
    native_root = repo / "hw/sim/native"
    for directory in (repo / "hw", repo / "hw/sim", native_root):
        if directory.is_symlink():
            raise ValueError(f"refusing symlinked native directory: {directory}")
    if not native_root.is_dir():
        raise ValueError(f"missing native simulator directory: {native_root}")
    file_hashes: dict[str, str] = {}
    for current_dir, dirnames, filenames in os.walk(native_root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _NATIVE_HARNESS_SKIP_DIRS)
        base = Path(current_dir)
        for dname in dirnames:
            child_dir = base / dname
            if child_dir.is_symlink():
                raise ValueError(f"refusing symlinked native directory: {child_dir}")
        for fname in sorted(filenames):
            path = base / fname
            if path.is_symlink():
                raise ValueError(f"refusing symlinked native file: {path}")
            if path.suffix == ".md":
                continue
            rel = path.relative_to(repo).as_posix()
            file_hashes[rel] = ci_sim_models.checksum(path)
    for rel in _NATIVE_HARNESS_EXTRA_FILES:
        path = repo / rel
        if path.is_symlink():
            raise ValueError(f"refusing symlinked native harness file: {path}")
        if not path.is_file():
            raise ValueError(f"missing native harness file: {rel}")
        file_hashes[rel] = ci_sim_models.checksum(path)
    missing = [
        rel
        for rel in (*NATIVE_NON_RTL_FILES, *_NATIVE_HARNESS_EXTRA_FILES)
        if rel not in file_hashes
    ]
    if missing:
        raise ValueError(f"missing required native simulator files: {missing}")
    return ci_reuse.canonical_digest(file_hashes)


def _normalize_native_build_config(
    raw_config: str, *, root: Path, sim_build: Path
) -> str:
    """Replace temporary ``SIM_BUILD`` and checkout ``ROOT`` paths in ``.build-config``."""
    text = raw_config.strip()
    replacements = sorted(
        (
            (str(sim_build.resolve()), "<sim_build>"),
            (str(sim_build), "<sim_build>"),
            (str(root.resolve()), "<root>"),
            (str(root), "<root>"),
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    for src, dst in replacements:
        if src:
            text = text.replace(src, dst)
    return text


def elaborate_native_model(
    model_key: str,
    spec: Mapping[str, Any],
    work_dir: Path,
    *,
    root: Path = ROOT,
    base_env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Run hw/sim/native/Makefile through Vtop.mk (+ mtask fixer) and hash its identity."""
    validated = validate_native_spec(model_key, spec)
    sim_build = (work_dir / model_key).resolve()
    if sim_build.exists():
        shutil.rmtree(sim_build)
    sim_build.mkdir(parents=True, exist_ok=True)
    model_dir = (
        sim_build / f"model_{native_benchmark_runner.native_model_tag(validated)}"
    )
    vtop_mk = model_dir / "Vtop.mk"

    cmd = native_benchmark_runner.native_make_command(validated, sim_build)
    if cmd[:4] != ["make", "-C", str(native_benchmark_runner.NATIVE_DIR), "build"]:
        raise ValueError(f"unexpected native_make_command prefix: {cmd[:4]!r}")
    native_dir = (root / "hw/sim/native").resolve()
    cmd[2] = str(native_dir)
    cmd[3] = str(vtop_mk)

    env = native_benchmark_runner.isolated_native_build_env(base_env)
    env["FROST_SKIP_SUBMODULE_INIT"] = "1"
    subprocess.run(cmd, env=env, check=True)

    extra_args = str(validated["verilator_extra_args"])
    if int(validated["threads"]) == 1 and "--threads" in extra_args:
        fixer = root / "hw/sim/fix_verilator_mtask_ids.py"
        subprocess.run(
            [sys.executable, str(fixer), str(model_dir)],
            env=env,
            check=True,
        )

    config_stamp = model_dir / ".build-config"
    if not vtop_mk.is_file() or not config_stamp.is_file():
        raise ValueError(
            f"native elaboration for {model_key!r} did not produce Vtop.mk and .build-config"
        )
    cpp_digest = digest_sim_build_cpp(model_dir)
    build_config = _normalize_native_build_config(
        config_stamp.read_text(encoding="utf-8"),
        root=root,
        sim_build=sim_build,
    )
    harness_digest = digest_native_harness_sources(root)
    compiler_env = native_benchmark_runner.native_compiler_env(validated, base_env)
    digest = ci_reuse.canonical_digest(
        {
            "kind": "native",
            "spec": validated,
            "compiler": compiler_env,
            "build_config": build_config,
            "harness_digest": harness_digest,
            "cpp_digest": cpp_digest,
        }
    )
    return model_key, digest


def elaborate_all_models(
    model_configs: Sequence[Mapping[str, Any]],
    work_dir: Path,
    *,
    root: Path = ROOT,
    workers: int = DEFAULT_WORKERS,
    base_env: Mapping[str, str] | None = None,
    elaborator: Callable[[str, Mapping[str, str], Path], tuple[str, str]] | None = None,
    native_elaborator: (
        Callable[[str, Mapping[str, Any], Path], tuple[str, str]] | None
    ) = None,
) -> dict[str, str]:
    """Elaborate every distinct Tier-1 cocotb and native model in parallel."""
    cocotb_by_key: dict[str, dict[str, str]] = {}
    native_by_key: dict[str, dict[str, Any]] = {}
    for entry in model_configs:
        kind, key, payload = _classify_model_entry(entry)
        if key in cocotb_by_key or key in native_by_key:
            raise ValueError(f"duplicate model key in tier1_model_configs: {key!r}")
        if kind == "config":
            cocotb_by_key[key] = payload
        else:
            native_by_key[key] = payload
    total_models = len(cocotb_by_key) + len(native_by_key)
    if total_models == 0:
        raise ValueError("tier1_model_configs must contain at least one model")

    work_dir.mkdir(parents=True, exist_ok=True)
    cocotb_fn = (
        elaborator
        if elaborator is not None
        else lambda k, c, d: elaborate_model_config(
            k, c, d, root=root, base_env=base_env
        )
    )
    native_fn = (
        native_elaborator
        if native_elaborator is not None
        else lambda k, s, d: elaborate_native_model(
            k, s, d, root=root, base_env=base_env
        )
    )
    max_workers = max(1, min(workers, total_models))
    digests: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            *(
                pool.submit(cocotb_fn, key, cfg, work_dir)
                for key, cfg in sorted(cocotb_by_key.items())
            ),
            *(
                pool.submit(native_fn, key, spec, work_dir)
                for key, spec in sorted(native_by_key.items())
            ),
        ]
        for fut in futures:
            key, digest = fut.result()
            digests[key] = digest
    return dict(sorted(digests.items()))


def _git_ls_tree(root: Path, paths: Sequence[str]) -> dict[str, list[str]]:
    """Return ``path -> [mode, sha]`` for tracked files and gitlinks under HEAD."""
    existing = [p for p in paths if p]
    if not existing:
        return {}
    result = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "-z", "HEAD", "--", *existing],
        capture_output=True,
        check=True,
    )
    entries: dict[str, list[str]] = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        meta, _, rel_bytes = record.partition(b"\t")
        parts = meta.decode("utf-8").split()
        if len(parts) < 3:
            continue
        mode, _obj_type, sha = parts[0], parts[1], parts[2]
        rel = rel_bytes.decode("utf-8")
        entries[rel] = [mode, sha]
    return entries


def extract_tier1_budgets(
    root: Path,
    *,
    test_names: Sequence[str] = (),
    shard_names: Sequence[str] = (),
) -> dict[str, Any]:
    """Extract Tier-1 DDR case and overhead budgets from the production fixture."""
    budgets_path = root / "tests/fixtures/ci_real_program_budgets.json"
    if not budgets_path.is_file():
        raise ValueError(f"missing Tier-1 budget fixture: {budgets_path}")
    budget_data = json.loads(budgets_path.read_text(encoding="utf-8"))
    if not isinstance(budget_data, Mapping):
        raise ValueError("ci_real_program_budgets.json must be a JSON object")
    case_seconds = budget_data.get("case_seconds")
    if not isinstance(case_seconds, Mapping):
        raise ValueError("ci_real_program_budgets.json is missing 'case_seconds'")
    ddr_cases = case_seconds.get("ddr")
    if not isinstance(ddr_cases, Mapping) or not ddr_cases:
        raise ValueError(
            "ci_real_program_budgets.json is missing non-empty 'case_seconds.ddr'"
        )

    selected_names = sorted(set(test_names))
    if selected_names:
        missing_cases = [name for name in selected_names if name not in ddr_cases]
        if missing_cases:
            raise ValueError(
                f"Tier-1 tests missing from case_seconds.ddr: {missing_cases[:10]}"
            )
        cases_out = {name: ddr_cases[name] for name in selected_names}
    else:
        cases_out = dict(sorted(ddr_cases.items()))

    shard_labels: set[str] = set()
    for sname in shard_names:
        if sname.startswith("Real Programs (") and sname.endswith(")"):
            shard_labels.add(sname[len("Real Programs (") : -1])
        else:
            shard_labels.add(sname)

    job_overhead = budget_data.get("job_overhead_seconds")
    if not isinstance(job_overhead, Mapping):
        raise ValueError(
            "ci_real_program_budgets.json is missing 'job_overhead_seconds'"
        )
    ddr_overhead = job_overhead.get("ddr")
    if not isinstance(ddr_overhead, Mapping) or not ddr_overhead:
        raise ValueError(
            "ci_real_program_budgets.json is missing non-empty 'job_overhead_seconds.ddr'"
        )
    if shard_labels:
        missing_overheads = sorted(
            label for label in shard_labels if label not in ddr_overhead
        )
        if missing_overheads:
            raise ValueError(
                "Tier-1 shards missing from job_overhead_seconds.ddr: "
                f"{missing_overheads}"
            )
        overhead_out = {k: ddr_overhead[k] for k in sorted(shard_labels)}
    else:
        overhead_out = dict(sorted(ddr_overhead.items()))

    capped_out: dict[str, Any] = {}
    capped_plan = budget_data.get("capped_plan_seconds")
    if isinstance(capped_plan, Mapping):
        ddr_capped = capped_plan.get("ddr")
        if isinstance(ddr_capped, Mapping):
            if shard_labels:
                capped_out = {
                    k: ddr_capped[k] for k in sorted(ddr_capped) if k in shard_labels
                }
            else:
                capped_out = dict(sorted(ddr_capped.items()))

    return {
        "case_seconds": cases_out,
        "job_overhead_seconds": overhead_out,
        "capped_plan_seconds": capped_out,
    }


def tier1_non_rtl_inputs_digest(
    root: Path,
    tier1_verilator_matrix: Mapping[str, Any],
    *,
    app_dirs: Sequence[str] = (),
    test_names: Sequence[str] = (),
) -> str:
    """Compute the closed digest of all non-RTL inputs to Tier-1 DDR runs."""
    query_paths: list[str] = [
        *CORE_NON_RTL_FILES,
        *CORE_NON_RTL_TREES,
        *TIER1_SUBMODULES,
        *(f"sw/apps/{app}" for app in sorted(set(app_dirs))),
    ]
    tracked = _git_ls_tree(root, query_paths)
    missing_core = [p for p in CORE_NON_RTL_FILES if p not in tracked]
    if missing_core:
        raise ValueError(f"missing tracked core non-RTL files: {missing_core}")
    missing_submodules = [
        sub
        for sub in TIER1_SUBMODULES
        if sub not in tracked or tracked[sub][0] != "160000"
    ]
    if missing_submodules:
        raise ValueError(f"missing Tier-1 submodule gitlinks: {missing_submodules}")

    filtered_tree = {
        path: meta
        for path, meta in sorted(tracked.items())
        if not (path.startswith(_DOC_EXCLUDED_PREFIXES) and path.endswith(".md"))
    }

    rows = tier1_verilator_matrix.get("include", [])
    shard_names = [
        str(row["shard"]["name"])
        for row in (rows if isinstance(rows, Sequence) else ())
        if isinstance(row, Mapping)
        and isinstance(row.get("shard"), Mapping)
        and "name" in row["shard"]
    ]
    tier1_budgets = extract_tier1_budgets(
        root, test_names=test_names, shard_names=shard_names
    )

    payload = {
        "schema": SCHEMA,
        "tracked": filtered_tree,
        "verilator_matrix": tier1_verilator_matrix,
        "tier1_budgets": tier1_budgets,
    }
    return ci_reuse.canonical_digest(payload)


def compute_identity_key(
    profile: ci_config.ConfigProfile,
    *,
    tools_id: str,
    models_cpp_digests: Mapping[str, str],
    non_rtl_digest: str,
    main_lifetime: str,
    main_block: str,
    env: Mapping[str, str] | None = None,
    native_models: Mapping[str, Mapping[str, Any]] | None = None,
    root: Path | None = None,
) -> str:
    """Compute the full Tier-1 identity key binding cocotb, native, and non-RTL inputs."""
    if not tools_id.strip():
        raise ValueError("tools_id must be non-empty")
    if not models_cpp_digests:
        raise ValueError("models_cpp_digests must be non-empty")
    env_map = os.environ if env is None else env
    native_enabled = native_benchmark_runner.native_benchmark_enabled(env_map)
    native_digest_keys = {
        str(k) for k in models_cpp_digests if str(k).startswith("native-")
    }
    validated_native: dict[str, dict[str, Any]] = {}
    if native_models is None:
        if native_digest_keys:
            raise ValueError(
                "native_models mapping is required when models_cpp_digests "
                f"includes native models: {sorted(native_digest_keys)}"
            )
    else:
        for key, spec in native_models.items():
            validated_native[key] = validate_native_spec(key, spec)
            if key not in models_cpp_digests:
                raise ValueError(
                    f"native model {key!r} is missing from models_cpp_digests"
                )
        if not native_enabled and validated_native:
            raise ValueError(
                "native_models must be empty when FROST_NATIVE_BENCHMARKS=0"
            )
        extra_native_digests = sorted(native_digest_keys - set(validated_native))
        if extra_native_digests:
            raise ValueError(
                f"native digests missing from native_models: {extra_native_digests}"
            )
    compiler_env = {
        key: env_map[key]
        for key in ci_sim_models.CACHE_COMPILER_ENV_VARS
        if key in env_map
    }
    payload = {
        "schema": SCHEMA,
        "profile": profile.name,
        "software_abi": profile.software_abi,
        "supports_vector": profile.supports_vector,
        "sail_config": profile.sail_config,
        "sail_sha256": hashlib.sha256(
            ci_config.sail_config_path(profile, root=root).read_bytes()
        ).hexdigest(),
        "verilator_extra_args": list(profile.verilator_extra_args),
        "profile_env": dict(sorted(profile.env)),
        "tools_id": tools_id,
        "verilator_version": env_map.get("VERILATOR_VERSION", ""),
        "frost_sim_cxx": env_map.get("FROST_SIM_CXX", ""),
        "frost_native_cxx": native_benchmark_runner.native_compiler(env_map),
        "frost_native_benchmarks": "1" if native_enabled else "0",
        "compiler_env": compiler_env,
        "frost_verilator_threads": env_map.get("FROST_VERILATOR_THREADS", "1"),
        "frost_random_start": env_map.get("FROST_RANDOM_START", "1"),
        "main_lifetime": main_lifetime,
        "main_block": main_block,
        "models_cpp_digests": dict(sorted(models_cpp_digests.items())),
        "native_models": {
            key: {
                "spec": spec,
                "compiler": native_benchmark_runner.native_compiler_env(spec, env_map),
            }
            for key, spec in sorted(validated_native.items())
        },
        "tier1_non_rtl_inputs": non_rtl_digest,
    }
    return ci_reuse.canonical_digest(payload)


def cache_key_prefix(profile_name: str, identity_key: str) -> str:
    """Return the restore-key prefix for a Tier-1 identity pass marker."""
    return f"{CACHE_PREFIX}-{profile_name}-{identity_key}-"


def cache_key(
    profile_name: str, identity_key: str, run_id: str, run_attempt: str
) -> str:
    """Return the exact actions/cache key for one recorded identity pass."""
    return f"{cache_key_prefix(profile_name, identity_key)}{run_id}-{run_attempt}"


def tier1_job_names(
    profile_name: str, tier1_verilator_matrix: Mapping[str, Any]
) -> list[str]:
    """Return the sorted GitHub job names for all rows of ``test-verilator-tier1``."""
    rows = tier1_verilator_matrix.get("include", [])
    if not isinstance(rows, list):
        raise ValueError("tier1_verilator_matrix['include'] must be a list")
    names = [
        f"Tier 1 [{profile_name}] Cocotb {row['shard']['name']} "
        f"(Verilator / {row['mem_config']})"
        for row in rows
    ]
    return sorted(names)


def validate_marker(
    marker: Any,
    *,
    profile_name: str,
    identity_key: str,
    main_lifetime: str,
    main_block: str,
    matched_key: str,
    expected_job_names: Sequence[str],
) -> str:
    """Return a refusal reason if a restored identity marker is invalid, else ''."""
    if not matched_key:
        return "no cached Tier-1 identity pass marker was restored"
    prefix = cache_key_prefix(profile_name, identity_key)
    if not matched_key.startswith(prefix):
        return f"restored cache key {matched_key!r} does not match {prefix!r}"
    if not isinstance(marker, Mapping) or set(marker.keys()) != _MARKER_REQUIRED_FIELDS:
        return "identity marker is missing required fields"
    if marker["schema"] != SCHEMA:
        return f"identity marker schema mismatch: {marker['schema']!r}"
    if marker["profile"] != profile_name:
        return f"identity marker profile mismatch: {marker['profile']!r}"
    if marker["identity_key"] != identity_key:
        return "identity marker key mismatch"
    if marker["main_lifetime"] != main_lifetime or marker["main_block"] != main_block:
        return "identity marker belongs to a different main-run block or lifetime"
    if (
        type(marker["run_id"]) is not int
        or marker["run_id"] <= 0
        or type(marker["run_number"]) is not int
        or marker["run_number"] <= 0
        or type(marker["run_attempt"]) is not int
        or marker["run_attempt"] <= 0
    ):
        return "identity marker has invalid run metadata"
    if not isinstance(marker["commit"], str) or len(marker["commit"]) < 7:
        return "identity marker has invalid commit"
    expected_key = cache_key(
        profile_name,
        identity_key,
        str(marker["run_id"]),
        str(marker["run_attempt"]),
    )
    if matched_key != expected_key:
        return "identity marker key does not match its recorded run_id/run_attempt"
    recorded_jobs = marker["tier1_job_names"]
    if not isinstance(recorded_jobs, list) or sorted(recorded_jobs) != sorted(
        expected_job_names
    ):
        return "identity marker Tier-1 shard list differs from the current plan"
    return ""


def validate_main_history(
    marker: Mapping[str, Any],
    *,
    main_block: int,
    expected_job_names: Sequence[str],
    list_runs: Callable[[str], Mapping[int, ci_main_runs.Run]] = (
        ci_main_runs.workflow_runs
    ),
    current_run_id: int | None = None,
    current_run_number: int | None = None,
) -> str:
    """Confirm the recorded pass and every subsequent Tier-1 attempt on ``main``.

    Requires the current run to appear in every returned GitHub listing (fail
    closed on missing/truncated history) and requires explicit completed
    ``SUCCESS`` or ``SKIPPED`` attempt evidence on every intervening push run
    between the originating run and the current run.
    """
    if (
        current_run_id is None
        or current_run_id <= 0
        or current_run_number is None
        or current_run_number <= 0
    ):
        return "current workflow run metadata is unavailable"

    origin_run_id = int(marker["run_id"])
    origin_run_number = int(marker["run_number"])
    if origin_run_number < main_block:
        return f"originating run {origin_run_number} predates block start {main_block}"
    if origin_run_number >= current_run_number:
        return (
            f"originating run {origin_run_number} is not earlier than "
            f"current run {current_run_number}"
        )

    try:
        record_runs = list_runs(RECORD_JOB_NAME)
    except ci_main_runs.RunListError as error:
        return f"cannot query {RECORD_JOB_NAME!r}: {error}"

    if not ci_main_runs.covers(record_runs, main_block, current_run_number):
        return (
            f"GitHub does not list every run from block start {main_block} "
            f"through current run {current_run_number}"
        )

    current_record_run = record_runs.get(current_run_number)
    if current_record_run is None or current_record_run.id != current_run_id:
        return (
            f"current run {current_run_number} ({current_run_id}) is absent "
            f"from {RECORD_JOB_NAME!r} history"
        )

    origin_record_run = record_runs.get(origin_run_number)
    if (
        origin_record_run is None
        or origin_record_run.id != origin_run_id
        or not origin_record_run.push
        or origin_record_run.marked
    ):
        return (
            f"originating run {origin_run_number} ({origin_run_id}) is not an "
            "unmarked push run in GitHub history"
        )

    record_passed = False
    for attempt in origin_record_run.attempts:
        if bad := ci_main_runs.validate_attempt(attempt):
            return f"{RECORD_JOB_NAME}: {bad}"
        if attempt.passed:
            record_passed = True
        elif not attempt.waiting:
            return (
                f"{RECORD_JOB_NAME} in run {origin_run_number} has non-passing "
                f"attempt ({attempt.status}/{attempt.conclusion})"
            )
    if not record_passed:
        return f"{RECORD_JOB_NAME} did not succeed in run {origin_run_number}"

    for job_name in expected_job_names:
        try:
            job_runs = list_runs(job_name)
        except ci_main_runs.RunListError as error:
            return f"cannot query {job_name!r}: {error}"

        if not ci_main_runs.covers(job_runs, main_block, current_run_number):
            return (
                f"GitHub does not list every run of {job_name!r} from block "
                f"start {main_block} through current run {current_run_number}"
            )
        current_job_run = job_runs.get(current_run_number)
        if current_job_run is None or current_job_run.id != current_run_id:
            return (
                f"current run {current_run_number} ({current_run_id}) is absent "
                f"from {job_name!r} history"
            )
        origin_job_run = job_runs.get(origin_run_number)
        if origin_job_run is None or origin_job_run.id != origin_run_id:
            return f"{job_name!r} missing from originating run {origin_run_number}"

        origin_pass_started = None
        for attempt in origin_job_run.attempts:
            if bad := ci_main_runs.validate_attempt(attempt):
                return f"{job_name}: {bad}"
            if attempt.passed:
                started_ts = ci_main_runs.parse_timestamp(attempt.started)
                if origin_pass_started is None or started_ts < origin_pass_started:
                    origin_pass_started = started_ts
            else:
                return (
                    f"{job_name!r} in originating run {origin_run_number} had "
                    f"non-passing attempt ({attempt.status}/{attempt.conclusion})"
                )
        if origin_pass_started is None:
            return f"{job_name!r} did not pass in originating run {origin_run_number}"

        for run in job_runs.values():
            if not run.push:
                continue
            if run.number == current_run_number and run.id == current_run_id:
                continue
            if run.number == current_run_number or run.id == current_run_id:
                return (
                    f"mismatched current run entry ({run.number}/{run.id}) "
                    f"in {job_name!r} history"
                )
            if run.number == origin_run_number:
                continue
            if origin_run_number < run.number < current_run_number:
                if not run.attempts:
                    return (
                        f"{job_name!r} has no recorded attempt in intervening "
                        f"run {run.number}"
                    )
                has_terminal_ok = False
                for attempt in run.attempts:
                    if bad := ci_main_runs.validate_attempt(attempt):
                        return f"{job_name}: {bad}"
                    if attempt.status == "COMPLETED" and attempt.conclusion in (
                        "SUCCESS",
                        "SKIPPED",
                    ):
                        has_terminal_ok = True
                    else:
                        return (
                            f"{job_name!r} in intervening run {run.number} did "
                            f"not complete cleanly "
                            f"({attempt.status}/{attempt.conclusion})"
                        )
                if not has_terminal_ok:
                    return (
                        f"{job_name!r} has no completed passing or skipped "
                        f"attempt in intervening run {run.number}"
                    )
                continue
            for attempt in run.attempts:
                if bad := ci_main_runs.validate_attempt(attempt):
                    return f"{job_name}: {bad}"
                if attempt.waiting:
                    continue
                if run.number > current_run_number:
                    if attempt.status == "COMPLETED" and attempt.conclusion in (
                        "SUCCESS",
                        "SKIPPED",
                    ):
                        continue
                    return (
                        f"{job_name!r} in later run {run.number} did not pass "
                        f"({attempt.status}/{attempt.conclusion})"
                    )
                # Even an earlier-numbered run whose rerun completed after the
                # originating pass started must have passed or been skipped.
                if attempt.completed is None:
                    return f"{job_name!r} in run {run.number} is still in progress"
                completed_ts = ci_main_runs.parse_timestamp(attempt.completed)
                if completed_ts >= origin_pass_started:
                    if attempt.status == "COMPLETED" and attempt.conclusion in (
                        "SUCCESS",
                        "SKIPPED",
                    ):
                        continue
                    return (
                        f"{job_name!r} in run {run.number} completed after "
                        f"originating pass without succeeding "
                        f"({attempt.status}/{attempt.conclusion})"
                    )
    return ""


def canary_triggered(profile_name: str, identity_key: str, commit: str) -> bool:
    """Return True for 1 in CANARY_PERIOD commits/keys so short-circuits stay audited."""
    if not commit:
        return False
    value = int(
        ci_reuse.canonical_digest([profile_name, identity_key, commit])[:16], 16
    )
    return value % ci_reuse.CANARY_PERIOD == 0


def decide_run_programs(
    *,
    profile_name: str,
    identity_key: str,
    event_name: str,
    gate_reuse: bool,
    main_run: str,
    main_lifetime: str,
    main_block: str,
    no_rtl: bool,
    force_reuse: bool,
    force_sim_reuse: bool,
    commit: str,
    marker: Any,
    matched_key: str,
    expected_job_names: Sequence[str],
    list_runs: Callable[[str], Mapping[int, ci_main_runs.Run]] = (
        ci_main_runs.workflow_runs
    ),
    current_run_id: int | None = None,
    current_run_number: int | None = None,
) -> IdentityDecision:
    """Decide fail-closed whether Tier-1 DDR programs must execute."""
    if event_name != "push":
        return IdentityDecision(
            True, f"event {event_name!r} fails closed without main block context"
        )
    if force_reuse or force_sim_reuse:
        return IdentityDecision(True, "reuse force flag is set")
    if (
        not gate_reuse
        or not main_lifetime
        or not main_block.isdigit()
        or not main_run.isdigit()
    ):
        return IdentityDecision(True, "gate reuse/main block tracking is unavailable")
    if (
        current_run_id is None
        or current_run_id <= 0
        or current_run_number is None
        or current_run_number <= 0
    ):
        return IdentityDecision(True, "current workflow run metadata is unavailable")
    if int(main_run) % ci_reuse.FULL_RUN_PERIOD == 0 and not no_rtl:
        return IdentityDecision(
            True,
            f"main run {main_run} starts a new FULL_RUN_PERIOD block",
        )
    if canary_triggered(profile_name, identity_key, commit):
        return IdentityDecision(True, "canary check triggered")
    if refusal := validate_marker(
        marker,
        profile_name=profile_name,
        identity_key=identity_key,
        main_lifetime=main_lifetime,
        main_block=main_block,
        matched_key=matched_key,
        expected_job_names=expected_job_names,
    ):
        return IdentityDecision(True, refusal)
    if history_problem := validate_main_history(
        marker,
        main_block=int(main_block),
        expected_job_names=expected_job_names,
        list_runs=list_runs,
        current_run_id=current_run_id,
        current_run_number=current_run_number,
    ):
        return IdentityDecision(True, history_problem)
    return IdentityDecision(
        False,
        f"verified Tier-1 identity match from run {marker['run_number']} "
        f"({str(marker['commit'])[:10]})",
    )


def build_marker(
    *,
    profile_name: str,
    identity_key: str,
    run_id: int,
    run_number: int,
    run_attempt: int,
    commit: str,
    main_lifetime: str,
    main_block: str,
    tier1_verilator_matrix: Mapping[str, Any],
) -> dict[str, Any]:
    """Construct the JSON pass marker saved by push-only record-config-identity."""
    return {
        "schema": SCHEMA,
        "profile": profile_name,
        "identity_key": identity_key,
        "run_id": run_id,
        "run_number": run_number,
        "run_attempt": run_attempt,
        "commit": commit,
        "main_lifetime": main_lifetime,
        "main_block": main_block,
        "tier1_job_names": tier1_job_names(profile_name, tier1_verilator_matrix),
    }


def parse_model_configs_payload(raw: Any) -> ParsedModelConfigs:
    """Parse and strictly validate cocotb and native model descriptors."""
    if isinstance(raw, list):
        models_list = raw
        native_list: list[Any] | None = None
        apps_raw: list[Any] | None = None
        tests_raw: list[Any] | None = None
    elif isinstance(raw, Mapping):
        unknown_top = sorted(set(raw.keys()) - _ALLOWED_MODEL_PAYLOAD_KEYS)
        if unknown_top:
            raise ValueError(
                f"invalid tier1_model_configs top-level keys: {unknown_top}"
            )
        if "models" not in raw or not isinstance(raw["models"], list):
            raise ValueError(
                "invalid tier1_model_configs payload: missing list 'models'"
            )
        models_list = raw["models"]
        native_list = None
        if "native_models" in raw:
            if not isinstance(raw["native_models"], list):
                raise ValueError(
                    "invalid tier1_model_configs payload: 'native_models' must be a list"
                )
            native_list = raw["native_models"]
        apps_raw = None
        if "apps" in raw:
            if not isinstance(raw["apps"], list) or not all(
                isinstance(name, str) for name in raw["apps"]
            ):
                raise ValueError(
                    "invalid tier1_model_configs payload: 'apps' must be a list of strings"
                )
            apps_raw = raw["apps"]
        tests_raw = None
        if "tests" in raw:
            if not isinstance(raw["tests"], list) or not all(
                isinstance(name, str) for name in raw["tests"]
            ):
                raise ValueError(
                    "invalid tier1_model_configs payload: 'tests' must be a list of strings"
                )
            tests_raw = raw["tests"]
    else:
        raise ValueError("invalid tier1_model_configs payload")

    cocotb_models: dict[str, dict[str, str]] = {}
    native_models: dict[str, dict[str, Any]] = {}
    saw_native_in_models = False

    for entry in models_list:
        kind, key, payload = _classify_model_entry(entry)
        if key in cocotb_models or key in native_models:
            raise ValueError(f"duplicate model key in tier1_model_configs: {key!r}")
        if kind == "config":
            cocotb_models[key] = payload
        else:
            native_models[key] = payload
            saw_native_in_models = True

    if native_list is not None:
        for entry in native_list:
            _kind, key, payload = _classify_model_entry(
                entry, allow_config=False, allow_native=True
            )
            if key in cocotb_models or key in native_models:
                raise ValueError(
                    f"duplicate native model key in tier1_model_configs: {key!r}"
                )
            native_models[key] = payload

    return ParsedModelConfigs(
        cocotb_models=dict(sorted(cocotb_models.items())),
        native_models=dict(sorted(native_models.items())),
        native_models_explicit=(native_list is not None) or saw_native_in_models,
        app_dirs=list(apps_raw or ()),
        apps_explicit=apps_raw is not None,
        test_names=list(tests_raw or ()),
        tests_explicit=tests_raw is not None,
    )


def plan_tier1_models(
    profile: ci_config.ConfigProfile,
    tier1_verilator_matrix: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    image_root: Path | None = None,
) -> PlannedTier1Models:
    """Derive the complete cocotb and native model closure for a Tier-1 DDR matrix.

    Covers both shared and local cocotb configurations and both shared and local
    frost-native specifications across every test in ``tier1_verilator_matrix``.
    Lazily imports ``ci_sim_plan`` and ``test_run_cocotb`` so bare-host
    ``decide``/``record`` invocations remain pure standard library.
    """
    import ci_sim_plan
    import test_run_cocotb

    rows = tier1_verilator_matrix.get("include")
    if not isinstance(rows, list) or not rows:
        raise ValueError("tier1_verilator_matrix['include'] must be a non-empty list")

    env_map = os.environ if env is None else env
    native_enabled = native_benchmark_runner.native_benchmark_enabled(env_map)
    raw_sim_cxx = env_map.get("FROST_SIM_CXX", "")
    sim_cxx = (
        ci_sim_models.normalize_simulation_compiler(raw_sim_cxx)
        if isinstance(raw_sim_cxx, str) and raw_sim_cxx.strip(" \t\n\r\v\f")
        else ci_sim_models.IMAGE_DEFAULT_SIM_CXX
    )
    native_cxx = native_benchmark_runner.native_compiler(env_map)
    expected_extra = ci_config.profile_verilator_args(profile)
    expected_profile_env = dict(profile.env)
    checkout = Path(__file__).resolve().parents[1]

    cocotb_models: dict[str, dict[str, str]] = {}
    native_models: dict[str, dict[str, Any]] = {}
    app_dirs: set[str] = set()
    test_names: set[str] = set()

    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError(f"tier1_verilator_matrix row must be a mapping: {row!r}")
        if "config_profile" in row and row["config_profile"] != profile.name:
            raise ValueError(
                f"tier1_verilator_matrix row targets profile {row['config_profile']!r}, "
                f"expected {profile.name!r}"
            )
        if (
            "verilator_extra_args" in row
            and row["verilator_extra_args"] != expected_extra
        ):
            raise ValueError(
                "tier1_verilator_matrix row verilator_extra_args does not match profile"
            )
        if "profile_env" in row and (
            not isinstance(row["profile_env"], Mapping)
            or dict(row["profile_env"]) != expected_profile_env
        ):
            raise ValueError(
                "tier1_verilator_matrix row profile_env does not match profile"
            )
        shard = row.get("shard")
        if (
            "mem_config" not in row
            or "verilator_threads" not in row
            or not isinstance(shard, Mapping)
            or "name" not in shard
            or "pytest_mark" not in shard
            or "pytest_filter" not in shard
        ):
            raise ValueError(
                f"tier1_verilator_matrix row is missing required selector fields: {row!r}"
            )
        if row["mem_config"] != "ddr":
            raise ValueError(
                f"tier1_verilator_matrix row {shard['name']!r} has non-DDR "
                f"mem_config={row['mem_config']!r}"
            )
        if shard.get("coverage"):
            raise ValueError(
                f"tier1_verilator_matrix row {shard['name']!r} unexpectedly "
                f"enables coverage={shard['coverage']!r}"
            )
        row_tests = ci_sim_plan.registry_tests(dict(row))
        if not row_tests:
            raise ValueError(
                f"tier1_verilator_matrix row {shard['name']!r} selected zero tests"
            )
        row_env = {
            "FROST_RANDOM_START": "1",
            "FROST_COVERAGE": "0",
            "FROST_COVERAGE_TOGGLE": "0",
            "FROST_VERILATOR_THREADS": str(row["verilator_threads"]),
            "FROST_NATIVE_BENCHMARKS": "1" if native_enabled else "0",
            "FROST_SIM_CXX": sim_cxx,
            "FROST_NATIVE_CXX": native_cxx,
        }
        for name in row_tests:
            test_cfg = test_run_cocotb.TEST_REGISTRY[name]
            test_names.add(name)
            if app := test_cfg.app_name:
                app_dirs.add(test_run_cocotb.app_build_directory_name(app))
            planned_case = ci_sim_plan.plan_case_for(
                name, test_cfg, row_env, profile=profile
            )
            if not isinstance(planned_case, Mapping):
                raise ValueError(
                    f"plan_case_for({name!r}) returned non-mapping {planned_case!r}"
                )
            if "native" in planned_case:
                if set(planned_case.keys()) != {"native"}:
                    raise ValueError(
                        f"plan_case_for({name!r}) returned unrecognized native "
                        f"descriptor keys: {sorted(planned_case.keys())}"
                    )
                if not native_enabled:
                    raise ValueError(
                        f"plan_case_for({name!r}) returned a native model while "
                        "FROST_NATIVE_BENCHMARKS=0"
                    )
                raw_spec = planned_case["native"]
                if not isinstance(raw_spec, Mapping):
                    raise ValueError(
                        f"plan_case_for({name!r}) native spec must be a mapping"
                    )
                spec_dict = dict(raw_spec)
                key = native_benchmark_runner.native_model_key(spec_dict)
                native_models[key] = validate_native_spec(key, spec_dict)
                continue
            if "TOPLEVEL" not in planned_case:
                raise ValueError(
                    f"plan_case_for({name!r}) returned unrecognized descriptor keys: "
                    f"{sorted(planned_case.keys())}"
                )
            cfg = _validate_cocotb_config(name, planned_case)
            if image_root is not None and image_root != checkout:
                cfg = {
                    cfg_key: cfg_val.replace(f"{checkout}/", f"{image_root}/")
                    for cfg_key, cfg_val in cfg.items()
                }
            key = ci_sim_models.group(cfg)
            cocotb_models[key] = cfg

    return PlannedTier1Models(
        cocotb_models=dict(sorted(cocotb_models.items())),
        native_models=dict(sorted(native_models.items())),
        app_dirs=sorted(app_dirs),
        test_names=sorted(test_names),
    )


def reconcile_tier1_models(
    parsed: ParsedModelConfigs,
    planned: PlannedTier1Models,
    *,
    env: Mapping[str, str] | None = None,
) -> PlannedTier1Models:
    """Reconcile supplied ``tier1_model_configs`` against the planned Tier-1 closure.

    Fails closed on any cocotb config mismatch, missing/extra/mismatched
    explicit native spec, native-flag disagreement, or app/test list drift.
    When the supplied payload omits native entries (cocotb-only legacy
    ``distinct_models``), augments with the complete planned native closure so
    every planned native model is still elaborated and digested.
    """
    native_enabled = native_benchmark_runner.native_benchmark_enabled(env)
    if parsed.cocotb_models != planned.cocotb_models:
        missing = sorted(set(planned.cocotb_models) - set(parsed.cocotb_models))
        extra = sorted(set(parsed.cocotb_models) - set(planned.cocotb_models))
        changed = sorted(
            key
            for key in set(planned.cocotb_models) & set(parsed.cocotb_models)
            if parsed.cocotb_models[key] != planned.cocotb_models[key]
        )
        raise ValueError(
            "tier1_model_configs cocotb models do not match planned Tier-1 DDR "
            f"matrix (missing={missing}, extra={extra}, changed={changed})"
        )
    if not native_enabled:
        if planned.native_models or parsed.native_models:
            raise ValueError(
                "unexpected native models while FROST_NATIVE_BENCHMARKS=0 "
                f"(planned={sorted(planned.native_models)}, "
                f"supplied={sorted(parsed.native_models)})"
            )
    elif parsed.native_models_explicit:
        if parsed.native_models != planned.native_models:
            missing = sorted(set(planned.native_models) - set(parsed.native_models))
            extra = sorted(set(parsed.native_models) - set(planned.native_models))
            changed = sorted(
                key
                for key in set(planned.native_models) & set(parsed.native_models)
                if parsed.native_models[key] != planned.native_models[key]
            )
            raise ValueError(
                "tier1_model_configs native models do not match planned Tier-1 DDR "
                f"matrix (missing={missing}, extra={extra}, changed={changed})"
            )
    if parsed.apps_explicit and sorted(set(parsed.app_dirs)) != planned.app_dirs:
        raise ValueError(
            "tier1_model_configs apps list does not match planned Tier-1 DDR matrix"
        )
    if parsed.tests_explicit and sorted(set(parsed.test_names)) != planned.test_names:
        raise ValueError(
            "tier1_model_configs tests list does not match planned Tier-1 DDR matrix"
        )
    if not planned.cocotb_models and not planned.native_models:
        raise ValueError("resolved Tier-1 model set must be non-empty")
    return planned


def resolve_tier1_models(
    profile: ci_config.ConfigProfile,
    models_raw: Any,
    tier1_verilator_matrix: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    image_root: Path | None = None,
) -> PlannedTier1Models:
    """Parse, independently plan, and fail-closed reconcile Tier-1 DDR models."""
    parsed = parse_model_configs_payload(models_raw)
    planned = plan_tier1_models(
        profile,
        tier1_verilator_matrix,
        env=env,
        image_root=image_root,
    )
    return reconcile_tier1_models(parsed, planned, env=env)


def _write_step_output(name: str, value: str, output_file: str | None = None) -> None:
    """Write ``name=value`` to output_file if given, else GitHub step output."""
    if output_file:
        out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8") as stream:
            stream.write(f"{name}={value}\n")
        return
    ci_reuse.write_output(name, value)


def _cmd_compute(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    profile = ci_config.resolve_profile(args.profile)
    models_raw = json.loads(Path(args.model_configs_file).read_text(encoding="utf-8"))
    matrix_raw = json.loads(
        Path(args.verilator_matrix_file).read_text(encoding="utf-8")
    )
    env = dict(os.environ)
    if args.verilator_version:
        env["VERILATOR_VERSION"] = args.verilator_version
    image_root = Path(args.image_root) if args.image_root else None

    resolved = resolve_tier1_models(
        profile,
        models_raw,
        matrix_raw,
        env=env,
        image_root=image_root,
    )
    all_models: list[dict[str, Any]] = [
        *(
            {"key": key, "config": cfg}
            for key, cfg in sorted(resolved.cocotb_models.items())
        ),
        *(
            {"key": key, "native": spec}
            for key, spec in sorted(resolved.native_models.items())
        ),
    ]

    with tempfile.TemporaryDirectory(prefix="ci-config-id-") as tmp:
        models_digests = elaborate_all_models(
            all_models,
            Path(tmp),
            root=root,
            workers=args.workers,
            base_env=env,
        )
    non_rtl = tier1_non_rtl_inputs_digest(
        root,
        matrix_raw,
        app_dirs=resolved.app_dirs,
        test_names=resolved.test_names,
    )
    identity_key = compute_identity_key(
        profile,
        tools_id=args.tools_id,
        models_cpp_digests=models_digests,
        native_models=resolved.native_models,
        non_rtl_digest=non_rtl,
        main_lifetime=args.main_lifetime,
        main_block=args.main_block,
        env=env,
        root=root,
    )
    prefix = cache_key_prefix(profile.name, identity_key)
    _write_step_output("identity_key", identity_key, args.output_file)
    _write_step_output("cache_prefix", prefix, args.output_file)
    print(
        f"Tier-1 identity key for {profile.name} "
        f"({len(resolved.cocotb_models)} cocotb, "
        f"{len(resolved.native_models)} native models): {identity_key}",
        flush=True,
    )
    return 0


def _cmd_decide(args: argparse.Namespace) -> int:
    matrix_raw = json.loads(
        Path(args.verilator_matrix_file).read_text(encoding="utf-8")
    )
    expected_jobs = tier1_job_names(args.profile, matrix_raw)
    marker_path = Path(args.marker_dir) / MARKER_FILE
    marker: Any = None
    if marker_path.is_file():
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = None

    current_run_id = int(args.run_id) if str(args.run_id).isdigit() else None
    current_run_number = (
        int(args.run_number) if str(args.run_number).isdigit() else None
    )
    decision = decide_run_programs(
        profile_name=args.profile,
        identity_key=args.identity_key,
        event_name=args.event_name,
        gate_reuse=args.gate_reuse == "true",
        main_run=args.main_run,
        main_lifetime=args.main_lifetime,
        main_block=args.main_block,
        no_rtl=args.no_rtl == "true",
        force_reuse=args.force_reuse in ("1", "true"),
        force_sim_reuse=args.force_sim_reuse in ("1", "true"),
        commit=args.commit,
        marker=marker,
        matched_key=args.matched_key,
        expected_job_names=expected_jobs,
        current_run_id=current_run_id,
        current_run_number=current_run_number,
    )
    _write_step_output(
        "run_programs",
        "true" if decision.run_programs else "false",
        args.output_file,
    )
    print(
        f"Tier-1 identity decision (run_programs={decision.run_programs}): "
        f"{decision.reason}",
        flush=True,
    )
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    matrix_raw = json.loads(
        Path(args.verilator_matrix_file).read_text(encoding="utf-8")
    )
    marker = build_marker(
        profile_name=args.profile,
        identity_key=args.identity_key,
        run_id=int(args.run_id),
        run_number=int(args.run_number),
        run_attempt=int(args.run_attempt),
        commit=args.commit,
        main_lifetime=args.main_lifetime,
        main_block=args.main_block,
        tier1_verilator_matrix=matrix_raw,
    )
    marker_dir = Path(args.marker_dir)
    marker_dir.mkdir(parents=True, exist_ok=True)
    (marker_dir / MARKER_FILE).write_text(
        json.dumps(marker, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    key = cache_key(
        args.profile, args.identity_key, str(args.run_id), str(args.run_attempt)
    )
    _write_step_output("cache_key", key, args.output_file)
    print(f"Wrote Tier-1 identity pass marker for {key}", flush=True)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch compute, decide, and record subcommands."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    compute_p = subparsers.add_parser(
        "compute", help="Elaborate Tier-1 models and compute identity key"
    )
    compute_p.add_argument("--profile", required=True)
    compute_p.add_argument("--tools-id", required=True)
    compute_p.add_argument("--model-configs-file", required=True)
    compute_p.add_argument("--verilator-matrix-file", required=True)
    compute_p.add_argument("--main-lifetime", default="")
    compute_p.add_argument("--main-block", default="")
    compute_p.add_argument("--verilator-version", default="")
    compute_p.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    compute_p.add_argument("--root", default=str(ROOT))
    compute_p.add_argument("--image-root", default="")
    compute_p.add_argument("--output-file", default="")
    compute_p.set_defaults(func=_cmd_compute)

    decide_p = subparsers.add_parser(
        "decide", help="Validate restored identity marker and history"
    )
    decide_p.add_argument("--profile", required=True)
    decide_p.add_argument("--identity-key", required=True)
    decide_p.add_argument("--verilator-matrix-file", required=True)
    decide_p.add_argument("--marker-dir", required=True)
    decide_p.add_argument("--matched-key", default="")
    decide_p.add_argument("--event-name", default="")
    decide_p.add_argument("--gate-reuse", default="false")
    decide_p.add_argument("--main-run", default="")
    decide_p.add_argument("--main-lifetime", default="")
    decide_p.add_argument("--main-block", default="")
    decide_p.add_argument("--no-rtl", default="false")
    decide_p.add_argument("--force-reuse", default="false")
    decide_p.add_argument("--force-sim-reuse", default="false")
    decide_p.add_argument("--commit", default="")
    decide_p.add_argument("--run-id", default="")
    decide_p.add_argument("--run-number", default="")
    decide_p.add_argument("--output-file", default="")
    decide_p.set_defaults(func=_cmd_decide)

    record_p = subparsers.add_parser(
        "record", help="Write push-only Tier-1 identity pass marker"
    )
    record_p.add_argument("--profile", required=True)
    record_p.add_argument("--identity-key", required=True)
    record_p.add_argument("--verilator-matrix-file", required=True)
    record_p.add_argument("--marker-dir", required=True)
    record_p.add_argument("--run-id", required=True)
    record_p.add_argument("--run-number", required=True)
    record_p.add_argument("--run-attempt", required=True)
    record_p.add_argument("--commit", required=True)
    record_p.add_argument("--main-lifetime", required=True)
    record_p.add_argument("--main-block", required=True)
    record_p.add_argument("--output-file", default="")
    record_p.set_defaults(func=_cmd_record)

    args = parser.parse_args(None if argv is None else list(argv))
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
