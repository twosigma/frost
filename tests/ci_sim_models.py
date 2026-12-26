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


"""Build and restore the executable used by a cocotb simulation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import cache
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import ci_reuse

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
STORE = ROOT / ".ci-sim-models"
DOWNLOAD_TIMEOUT_SECONDS = 40
DOWNLOAD_RETRY_DELAYS = (5, 10)
DOWNLOAD_WORKERS = 2
DDR_PARAMETERS = ("DDR_MODEL_LATENCY", "DDR_MODEL_LATENCY_JITTER", "DDR_MODEL_REORDER")
SOURCE_SUFFIXES = (
    ".sv",
    ".v",
    ".vh",
    ".svh",
    ".vlt",
    ".f",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hh",
    ".hpp",
)
# This image-wide switch applies to producers and consumers, independently
# of architecture profile settings.
RUNTIME_SWITCH = "FROST_VERILATOR_PREBUILT_RT"
CACHE_SCHEMA = "verilator-sim-model-cache-v2"
CACHE_META_FILE = "cache-meta.json"
CACHE_SLOTS = 5
CACHE_COMPILER_ENV_VARS = (
    "CC",
    "CXX",
    "FROST_NATIVE_CXX",
    "CFLAGS",
    "CPPFLAGS",
    "CXXFLAGS",
    "LDFLAGS",
    "OPT_FAST",
    "OPT_SLOW",
    "OPT_GLOBAL",
    "CXX_OPT_FAST",
    "CXX_OPT_SLOW",
    "CXX_OPT_GLOBAL",
    "NATIVE_LDFLAGS",
)
CACHE_BUILD_FILES = (
    "tests/Makefile",
    "tests/ci_sim_models.py",
    "tests/coverage_toggle.py",
    "tests/coverage_toggle.json",
    "tests/native_benchmark_runner.py",
    "tests/native_result.py",
    "tests/rvv_simulator.py",
    "tests/test_riscv_vector_tests.py",
)
CACHE_NATIVE_BUILD_FILES = ("verif/ddr_timing.py",)
# Exported for ci_sim_reuse.py (whole-tree static inputs for simulation reuse).
CACHE_FULL_TREES = ("hw", "asic/sram")
CACHE_SUFFIX_TREES = ("boards", "tests/fixtures")
_CACHE_SKIP_DIRS = frozenset({"sim_build", "__pycache__", ".git"})
_RVV_DEFAULT_DDR_BYTES = 8 * 1024 * 1024

# Toplevels that reference boards/, tests/fixtures/, or verif/ directly from
# tests/Makefile (none of the 11 shared CI toplevels read these trees unless
# named explicitly in FROST_VERILATOR_EXTRA_ARGS).
_BOARDS_TOPLEVELS = frozenset(
    {
        "x3_frost",
        "vcu118_frost",
        "bram_ownership_harness",
        "x3_ddr_init",
        "vcu118_ddr_init",
        "vcu118_sgmii_link",
        "vcu118_phy_mdio",
        "x3_nic_gty_supervisor",
        "vcu118_nic_gty_supervisor",
        "nic_gty_mac_harness",
        "x3_ecc_consumer",
        "x3_ecc_reader",
    }
)
_FIXTURES_TOPLEVELS = frozenset(
    {
        "x3_frost",
        "vcu118_frost",
        "bram_ownership_harness",
    }
)
_MAKEFILE_VERIF_SOURCES_BY_TOP: dict[str, tuple[str, ...]] = {
    "bram_ownership_harness": ("verif/cocotb_tests/bram_ownership_harness.sv",),
    "cache_dma_peer": ("verif/cocotb_tests/cache/cache_dma_peer.sv",),
    "cdc_synchronizers_tb": ("verif/cocotb_tests/lib/cdc_synchronizers_tb.sv",),
    "imem_sideband_scalar_bank_tb": (
        "verif/cocotb_tests/predecode/imem_sideband_scalar_bank_tb.sv",
    ),
    "nic_gty_mac_harness": (
        "verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv",
        "verif/cocotb_tests/nic/nic_gty_mac_harness.sv",
    ),
    "vcu118_frost": (
        "verif/cocotb_tests/MMCME4_ADV.sv",
        "verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv",
        "verif/cocotb_tests/nic/vcu118_pcs_pma_1g.sv",
    ),
    "x3_ecc_consumer": ("verif/cocotb_tests/x3_ecc_consumer.sv",),
    "x3_frost": (
        "verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv",
        "verif/cocotb_tests/x3_cpu_clock_gty_wiz.sv",
    ),
}
# Exact .f manifests and extra HDL files for the five non-frost.f shared
# toplevels (kept in lockstep with tests/Makefile).
_NARROW_TOPLEVEL_MANIFESTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "coherence_cluster_test_harness": (
        ("hw/rtl/lib/cache/coherence_home.f",),
        (),
    ),
    "coherence_prefetch_test_harness": (
        ("hw/rtl/lib/cache/coherence_home.f",),
        (
            "hw/rtl/lib/cache/l2_stream_prefetcher.sv",
            "hw/rtl/lib/cache/coherence_prefetch_agent.sv",
            "hw/rtl/lib/cache/coherence_prefetch_pause.sv",
            "hw/rtl/lib/cache/coherence_prefetch_test_harness.sv",
        ),
    ),
    "frost_cache_test_harness": (
        ("hw/rtl/lib/ram/ram.f", "hw/rtl/lib/cache/cache.f"),
        ("hw/sim/ddr_line_monitor.sv",),
    ),
    "tomasulo_wrapper": (
        ("hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f",),
        (),
    ),
    "tomasulo_coherent_cut_test_harness": (
        (
            "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.f",
            "hw/rtl/lib/cache/coherence_home.f",
        ),
        (
            "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/"
            "tomasulo_coherent_cut_test_harness.sv",
        ),
    ),
}
_FROST_DEFAULT_PARAM_VALUES: dict[str, str] = {
    "ENABLE_CACHED_TIER": "1",
    "MEMORY_LINK_STAGES": "0",
    "MISALIGNED_HW": "1",
    "SIM_FAST_MAINT": "1",
}
_FROST_SIM_ASSERTIONS_DEFINE = "+define+FROST_SIM_ASSERTIONS"
_HEADER_SUFFIXES = (".svh", ".vh")
_SAFE_MODEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_RESERVED_MODEL_KEYS = frozenset({".", "..", "selection.json", CACHE_META_FILE})
_BENIGN_EXTRA_FLAGS = frozenset(
    {
        "--assert",
        "--no-assert",
        "--noassert",
        "--timing",
        "--no-timing",
        "--trace",
        "--trace-fst",
        "--trace-structs",
        "--public-flat-rw",
    }
)


def _has_assertions_define_conflict(args: Sequence[str]) -> bool:
    """Return True if any flag undefines or assigns a value to FROST_SIM_ASSERTIONS."""
    for index, arg in enumerate(args):
        if arg == "-UFROST_SIM_ASSERTIONS":
            return True
        if (
            arg == "-U"
            and index + 1 < len(args)
            and args[index + 1] == "FROST_SIM_ASSERTIONS"
        ):
            return True
        if arg.startswith("-DFROST_SIM_ASSERTIONS="):
            return True
        if (
            arg == "-D"
            and index + 1 < len(args)
            and args[index + 1].startswith("FROST_SIM_ASSERTIONS=")
        ):
            return True
        if arg.startswith("+define+"):
            for item in arg.removeprefix("+define+").split("+"):
                if item.startswith("FROST_SIM_ASSERTIONS="):
                    return True
    return False


def _validate_model_key(key: object, *, label: str = "model key") -> str:
    """Require a safe single-component model key before any path join."""
    if (
        not isinstance(key, str)
        or not _SAFE_MODEL_KEY_RE.fullmatch(key)
        or key in _RESERVED_MODEL_KEYS
    ):
        raise ValueError(f"invalid {label}: {key!r}")
    return key


def _reject_symlinks(path: Path, *, context: str) -> None:
    """Refuse a symlink at path or anywhere inside a directory tree."""
    if path.is_symlink():
        raise ValueError(f"{context}: refusing symlinked path {path.name!r}")
    if not path.is_dir():
        return
    for root_dir, dirnames, filenames in os.walk(path, followlinks=False):
        current = Path(root_dir)
        for name in sorted((*dirnames, *filenames)):
            child = current / name
            if child.is_symlink():
                rel = child.relative_to(path).as_posix()
                raise ValueError(f"{context}: refusing symlinked payload entry {rel!r}")


def _validate_models_list(models: list[dict[str, Any]]) -> None:
    """Validate every model key and reject duplicates before filesystem access."""
    if not isinstance(models, list):
        raise ValueError(f"models must be a list of dicts, got {type(models).__name__}")
    seen: set[str] = set()
    for model in models:
        if not isinstance(model, dict) or "key" not in model:
            raise ValueError(f"model entry must be a dict with 'key': {model!r}")
        key = _validate_model_key(model["key"])
        if key in seen:
            raise ValueError(f"duplicate model key: {key!r}")
        seen.add(key)


# tests/Makefile turns these environment variables into Verilator arguments:
# WAVES and the coverage switches for every toplevel, visibility, retirement
# trace, thread count, and -G overrides for the frost toplevel.
MAKEFILE_BUILD_VARIABLES = (
    "WAVES",
    "FROST_COVERAGE",
    "FROST_COVERAGE_TOGGLE",
    "FROST_FULL_VISIBILITY",
    "FROST_HANG_PROBE",
    "FROST_RETIRE_TRACE",
    "FROST_VERILATOR_THREADS",
    "SIM_MEM_SIZE_BYTES",
    "FROST_CPU_PERIOD_PS",
    "ENABLE_CACHED_TIER",
    "DDR_MODEL_BYTES",
    "DDR_MODEL_LATENCY",
    "SIM_FAST_MAINT",
    "MEMORY_LINK_STAGES",
    "MISALIGNED_HW",
    "FROST_SIM_CXX",
)


IMAGE_DEFAULT_SIM_CXX = "clang++"
_ASCII_WHITESPACE = " \t\n\r\v\f"
_SIM_CXX_RE = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9._+-]*|(?:/[A-Za-z0-9._+-]+)+)\Z")
_MAKE_CXX_ASSIGN_RE = re.compile(
    r"^[ \t\n\r\v\f]*CXX[ \t\n\r\v\f]*(?:=|:{1,3}=|[+?!]=)"
)
_MAKE_LINK_ASSIGN_RE = re.compile(
    r"^[ \t\n\r\v\f]*LINK[ \t\n\r\v\f]*(?:=|:{1,3}=|[+?!]=)"
)


def normalize_simulation_compiler(value: str) -> str:
    """Validate and strip one explicit FROST_SIM_CXX name or absolute path."""
    if not isinstance(value, str):
        raise ValueError(
            "FROST_SIM_CXX must name one compiler executable or absolute path "
            f"without spaces or shell characters, not {value!r}"
        )
    compiler = value.strip(_ASCII_WHITESPACE)
    if not _SIM_CXX_RE.fullmatch(compiler):
        raise ValueError(
            "FROST_SIM_CXX must name one compiler executable or absolute path "
            f"without spaces or shell characters, not {compiler!r}"
        )
    return compiler


def simulation_compiler(env: Mapping[str, str]) -> str:
    """Return the C++ compiler that tests/Makefile selects for the model."""
    raw = env.get("FROST_SIM_CXX", "")
    if isinstance(raw, str) and not raw.strip(_ASCII_WHITESPACE):
        found = shutil.which("clang++", path=env.get("PATH"))
        return "clang++" if found else "g++"
    return normalize_simulation_compiler(raw)


def selective_visibility_enabled(
    hdl_toplevel_module: str, env: Mapping[str, str] | None = None
) -> bool:
    """Return True when TOPLEVEL=frost uses hw/sim/frost_cocotb_visibility.vlt.

    Toggle coverage, FROST_FULL_VISIBILITY=1 and FROST_HANG_PROBE need every
    signal. FROST_COVERAGE_TOGGLE counts only in a coverage build.
    """
    env_map = os.environ if env is None else env
    coverage = env_map.get("FROST_COVERAGE", "0")
    if coverage == "1":
        coverage = env_map.get("FROST_COVERAGE_TOGGLE", "0")
    return (
        hdl_toplevel_module == "frost"
        and coverage == "0"
        and env_map.get("FROST_FULL_VISIBILITY", "0") == "0"
        and not env_map.get("FROST_HANG_PROBE", "").strip()
    )


def effective_verilator_threads(
    hdl_toplevel_module: str = "frost", env: Mapping[str, str] | None = None
) -> int:
    """Return the core-capped Verilator thread count for selective frost builds.

    Coverage, waveform, full-visibility and unit builds use one thread.
    """
    env_map = os.environ if env is None else env
    if not selective_visibility_enabled(hdl_toplevel_module, env_map):
        return 1
    if "1" in (env_map.get("WAVES"), env_map.get("FROST_COVERAGE")):
        return 1
    raw = env_map.get("FROST_VERILATOR_THREADS", "1").strip() or "1"
    if not raw.isdigit() or int(raw) < 1:
        return 1
    requested = int(raw)
    if requested == 1:
        return 1
    process_cpus = getattr(os, "process_cpu_count", None)
    available = (
        process_cpus() if process_cpus is not None else len(os.sched_getaffinity(0))
    ) or 1
    cores_raw = env_map.get("NUMBER_OF_CPU_CORES", "").strip()
    cores = int(cores_raw) if cores_raw.isdigit() and int(cores_raw) >= 1 else available
    return min(requested, cores, available)


def ddr_timing_args(arguments: str) -> list[str]:
    """Identify runtime decimal pins when planning a build. Reject unsafe draws."""
    values = {}
    for arg in arguments.split():
        name, _, value = arg.removeprefix("-G").partition("=")
        if arg.startswith("-G") and name in DDR_PARAMETERS:
            values[name] = value
    decimal = {
        name: int(value)
        for name, value in values.items()
        if re.fullmatch(r"0|[1-9][0-9]*", value)
    }
    latency, jitter, reorder = (decimal.get(name, 0) for name in DDR_PARAMETERS)
    if reorder > 1 or latency + jitter + 7 * reorder > 65535:
        raise ValueError("Invalid DDR delay or reordering pin")
    return [f"-G{name}={value}" for name, value in decimal.items()]


def ordered_parameters(arguments: list[str]) -> list[str]:
    """Order adjacent decimal -G settings by name, preserving repeated overrides."""

    def decimal(arg: str) -> bool:
        return re.fullmatch(r"-G[A-Za-z_]\w*=(0|[1-9]\d*)", arg) is not None

    result = []
    for numeric, items in groupby(arguments, key=decimal):
        if numeric:
            # Distinct named assignments commute. Stable sorting keeps the
            # original precedence of multiple assignments to one parameter.
            result.extend(sorted(items, key=lambda arg: arg.partition("=")[0]))
        else:
            result.extend(items)
    return result


def settings(top: str, env: Mapping[str, str]) -> dict[str, str]:
    """Describe the Makefile inputs for a clean build in the shared image."""
    arguments = env.get("FROST_VERILATOR_EXTRA_ARGS", "").split()
    if top in ("frost", "axi_behavioral_memory"):
        runtime = {arg.split("=")[0] for arg in ddr_timing_args(" ".join(arguments))}
        arguments = [arg for arg in arguments if arg.split("=")[0] not in runtime]
    # Every top already has --assert, and TOPLEVEL=frost emits default -G
    # parameters plus +define+FROST_SIM_ASSERTIONS. Preserve argument order
    # when other options could consume a value or override a setting.
    if all(
        arg.startswith(("-G", "-D", "+define+"))
        or arg.endswith((".sv", ".v", ".vlt"))
        or arg == "--assert"
        for arg in arguments
    ):
        arguments = [arg for arg in arguments if arg != "--assert"]
        if top == "frost":
            param_counts: dict[str, int] = {}
            for arg in arguments:
                if arg.startswith("-G") and "=" in arg:
                    pname = arg.removeprefix("-G").partition("=")[0]
                    param_counts[pname] = param_counts.get(pname, 0) + 1
            assertions_conflict = _has_assertions_define_conflict(arguments)
            effective_cached = env.get("ENABLE_CACHED_TIER", "1")
            derived_misaligned = "0" if "0" in effective_cached.split() else "1"
            effective_defaults = {
                "ENABLE_CACHED_TIER": effective_cached,
                "MEMORY_LINK_STAGES": env.get("MEMORY_LINK_STAGES", "0"),
                "MISALIGNED_HW": (
                    env["MISALIGNED_HW"]
                    if "MISALIGNED_HW" in env
                    else derived_misaligned
                ),
                "SIM_FAST_MAINT": env.get("SIM_FAST_MAINT", "1"),
            }
            canonical: list[str] = []
            for arg in arguments:
                if arg == _FROST_SIM_ASSERTIONS_DEFINE and not assertions_conflict:
                    continue
                if arg.startswith("-G") and "=" in arg:
                    pname, _, pval = arg.removeprefix("-G").partition("=")
                    if (
                        pname in _FROST_DEFAULT_PARAM_VALUES
                        and param_counts.get(pname) == 1
                        and pval == _FROST_DEFAULT_PARAM_VALUES[pname]
                        and effective_defaults[pname] == pval
                    ):
                        continue
                canonical.append(arg)
            arguments = canonical
    config = {
        name: env[name]
        for name in MAKEFILE_BUILD_VARIABLES
        if name in env
        and (
            top == "frost"
            or name in ("WAVES", "FROST_COVERAGE", "FROST_COVERAGE_TOGGLE")
        )
    }
    for key, default in (
        ("WAVES", "0"),
        ("FROST_COVERAGE", "0"),
        ("FROST_COVERAGE_TOGGLE", "0"),
        ("FROST_FULL_VISIBILITY", "0"),
        ("FROST_RETIRE_TRACE", "0"),
        ("SIM_FAST_MAINT", "1"),
    ):
        if config.get(key) == default:
            config.pop(key)
    if "FROST_HANG_PROBE" in config:
        if config["FROST_HANG_PROBE"].strip():
            config["FROST_HANG_PROBE"] = "1"
        else:
            config.pop("FROST_HANG_PROBE")
    if "FROST_VERILATOR_THREADS" in config:
        threads = effective_verilator_threads(top, env)
        if threads > 1:
            config["FROST_VERILATOR_THREADS"] = str(threads)
        else:
            config.pop("FROST_VERILATOR_THREADS")
    if config.get("FROST_CPU_PERIOD_PS"):
        config["FROST_CPU_PERIOD_PS"] = "1"
    if (
        env.get("FROST_RANDOM_START") == "1"
        or env.get("FROST_RANDOM_START_SEED", "").strip()
    ):
        config["FROST_RANDOM_START"] = "1"
    # The compiler is part of every configuration, unit tops included, whether
    # it was named or defaulted.
    config["FROST_SIM_CXX"] = simulation_compiler(env)
    if env.get(RUNTIME_SWITCH, os.environ.get(RUNTIME_SWITCH)) == "1":
        config[RUNTIME_SWITCH] = "1"
    return dict(
        config,
        TOPLEVEL=top,
        FROST_VERILATOR_EXTRA_ARGS=" ".join(ordered_parameters(arguments)),
    )


def group(config: dict[str, str]) -> str:
    """Name a model configuration in artifacts and consumer selections."""
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:24]


def checksum(path: Path) -> str:
    """Hash a runtime file without buffering the executable."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@cache
def selection(path: Path) -> dict:
    """Read the immutable selection for this job."""
    return json.loads(path.read_text())


def select_model(top: str, env: dict[str, str]) -> None:
    """Select a producer or an explicitly job-local configuration."""
    plan = selection(STORE / "selection.json")
    key = group(settings(top, env))
    if key in plan["shared"]:
        env["FROST_SIM_IMPORT"] = str(STORE / key)
    elif key not in plan["local"]:
        raise ValueError(
            f"unplanned simulator configuration {key}: {settings(top, env)}"
        )


def native_sources_digest(model: Mapping[str, Any], root: Path | None = None) -> str:
    """Hash all checkout files that affect a prebuilt frost-native binary."""
    repo = (ROOT if root is None else root).resolve()
    file_hashes = {
        path.relative_to(repo).as_posix(): checksum(path)
        for path in verilator_cache_inputs([dict(model)], repo)
    }
    return ci_reuse.canonical_digest(file_hashes)


def select_native_model(
    spec: Mapping[str, Any], env: Mapping[str, str] | None = None
) -> Path | None:
    """Validate and return a prebuilt frost-native executable, or None if local."""
    from native_benchmark_runner import native_compiler_env, native_model_key

    plan = selection(STORE / "selection.json")
    spec_dict = dict(spec)
    key = native_model_key(spec_dict)
    if key in plan["shared"]:
        source = STORE / key
        _reject_symlinks(source, context=key)
        manifest = json.loads((source / "manifest.json").read_text())
        if not isinstance(manifest, dict):
            raise ValueError(f"{source}: malformed native simulator manifest")
        if manifest.get("kind") != "native":
            raise ValueError(f"{source}: expected kind='native' in manifest")
        if manifest.get("scope") != scope():
            raise ValueError(f"{source}: incompatible native simulator scope")
        if manifest.get("native") != spec_dict:
            raise ValueError(f"{source}: incompatible native simulator spec")
        if manifest.get("compiler") != native_compiler_env(spec_dict, env):
            raise ValueError(f"{source}: incompatible native simulator compiler")
        expected_sources = native_sources_digest({"key": key, "native": spec_dict})
        if manifest.get("sources") != expected_sources:
            raise ValueError(f"{source}: native simulator sources differ")
        files = manifest.get("files")
        if not isinstance(files, dict):
            raise ValueError(f"{source}: malformed native manifest files map")
        for name in ("frost-native", "build-config"):
            if checksum(source / name) != files[name]:
                raise ValueError(f"{source / name}: native simulator checksum differs")
        binary = source / "frost-native"
        binary.chmod(0o755)
        return binary
    if key in plan["local"]:
        return None
    raise ValueError(f"unplanned native simulator configuration {key}: {spec_dict}")


def compile_command(args: list[str], build_args: str) -> dict:
    """Keep the actual ordered Verilator and C++ options, apart from build paths."""
    # -Mdir is scratch space. Parallel build jobs do not set simulation threads.
    default_param_values: dict[str, set[str]] = {}
    for arg in args:
        if arg.startswith("-G") and "=" in arg:
            pname, _, pval = arg.removeprefix("-G").partition("=")
            if pname in _FROST_DEFAULT_PARAM_VALUES:
                default_param_values.setdefault(pname, set()).add(pval)
    assertions_conflict = _has_assertions_define_conflict(args)
    command: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in ("-Mdir", "-j"):
            index += 1
            continue
        if (
            arg == "--assert"
            and arg in command
            and not any(a in args for a in ("--no-assert", "--noassert"))
        ):
            continue
        if (
            arg == _FROST_SIM_ASSERTIONS_DEFINE
            and arg in command
            and not assertions_conflict
        ):
            continue
        if arg.startswith("-G") and "=" in arg and arg in command:
            pname, _, pval = arg.removeprefix("-G").partition("=")
            if (
                pname in _FROST_DEFAULT_PARAM_VALUES
                and pval == _FROST_DEFAULT_PARAM_VALUES[pname]
                and default_param_values.get(pname) == {pval}
            ):
                continue
        command.append(arg)
    return {
        "verilator": ordered_parameters(command),
        "build": [a for a in shlex.split(build_args) if not re.fullmatch(r"-j\d+", a)],
        "compiler": {
            key: os.environ[key]
            for key in (
                "CC",
                "CXX",
                "CFLAGS",
                "CPPFLAGS",
                "CXXFLAGS",
                "LDFLAGS",
                "OPT_FAST",
                "OPT_SLOW",
                "OPT_GLOBAL",
            )
            if key in os.environ
        },
    }


def scope() -> list[str]:
    """Bind the loaded image and workflow run to the checked-out source revision."""
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    return [os.environ["FROST_SIM_SCOPE"], commit]


def source_digest(record: Path, command: dict) -> str:
    """Check the checkout files read by Verilator and the linked C++ sources."""
    root = ROOT.resolve()
    files = {
        (TESTS / "Makefile").resolve(),
        (ROOT / "hw/sim/fix_verilator_mtask_ids.py").resolve(),
    }
    if f"{RUNTIME_SWITCH}=1" in command["build"]:
        files.add((TESTS / "verilator_runtime.py").resolve())
    for line in record.read_text().splitlines():
        if line.startswith("S "):
            raw = Path(line.rsplit('"', 2)[1])
            files.add((raw if raw.is_absolute() else TESTS / raw).resolve())
    for arg in command["verilator"][1:]:
        if arg.startswith(("-", "+")):
            continue
        raw = Path(arg)
        if not raw.is_absolute() and raw.suffix not in SOURCE_SUFFIXES:
            continue
        path = (raw if raw.is_absolute() else TESTS / raw).resolve()
        if path.is_relative_to(root) and path.is_file():
            files.add(path)
    digest = hashlib.sha256()
    for path in sorted(files):
        if path.is_relative_to(root) and path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(bytes.fromhex(checksum(path)))
    return digest.hexdigest()


def verilate(tool: str, build_args: str, args: list[str]) -> None:
    """Run Verilator for a producer, or supply its two runtime files to make."""
    directory = Path(args[args.index("-Mdir") + 1])
    command = compile_command([tool, *args], build_args)
    if "FROST_SIM_IMPORT" not in os.environ:
        (directory / "command.json").write_text(json.dumps(command))
        os.execv(tool, [tool, *args])

    source = Path(os.environ["FROST_SIM_IMPORT"])
    manifest = json.loads((source / "manifest.json").read_text())
    if not isinstance(manifest, dict):
        raise ValueError(f"{source}: malformed simulator manifest")
    if manifest["scope"] != scope() or manifest["command"] != command:
        raise ValueError(
            f"{source}: incompatible simulator scope or compiler invocation"
        )
    for name in ("Vtop", "Vtop__verFiles.dat"):
        if checksum(source / name) != manifest["files"][name]:
            raise ValueError(f"{source / name}: simulator checksum differs")
    if source_digest(source / "Vtop__verFiles.dat", command) != manifest["sources"]:
        raise ValueError(f"{source}: simulator sources differ")
    shutil.copyfile(source / "Vtop__verFiles.dat", directory / "Vtop__verFiles.dat")
    # cocotb's Verilator rule runs make -f Vtop.mk in the build directory.
    # Install the binary on that step, including its executable permission.
    (directory / "Vtop.mk").write_text(
        f"all:\n\tinstall -m 755 {shlex.quote(str(source / 'Vtop'))} Vtop\n"
    )
    print(f"Restoring simulator {source.name}", flush=True)


def _build_env(config: dict[str, str], directory: Path) -> dict[str, str]:
    """Use only the descriptor for the model-specific make variables."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key != RUNTIME_SWITCH
        and key not in MAKEFILE_BUILD_VARIABLES
        and key
        not in (
            "FROST_RANDOM_START",
            "FROST_RANDOM_START_SEED",
            "FROST_DDR_TIMING_ARGS",
            "FROST_SIM_IMPORT",
            "FROST_VERILATOR_EXTRA_ARGS",
        )
    }
    env.update(config)
    env.update(FROST_SIM_EXPORT="1", ROOT=str(ROOT), SIM_BUILD=str(directory))
    return env


def expected_command(config: dict[str, str]) -> dict:
    """Expand the image's actual cocotb recipe without compiling anything."""
    directory = TESTS / "sim_build"
    recipe = subprocess.check_output(
        ["make", "-nB", str(directory / "Vtop.mk")],
        cwd=TESTS,
        env=_build_env(config, directory),
        text=True,
        timeout=30,
    )
    prefix = f"python3 {TESTS}/ci_sim_models.py verilate "
    (line,) = [line for line in recipe.splitlines() if line.startswith(prefix)]
    tool, build_args, *args = shlex.split(line.removeprefix(prefix))
    return compile_command([tool, *args], build_args)


def build(config: dict[str, str], output: Path) -> None:
    """Build a producer's model in a clean directory."""
    directory = TESTS / "sim_build"
    env = _build_env(config, directory)
    subprocess.run(["make", "clean"], cwd=TESTS, env=env, check=True)
    subprocess.run(["make", str(directory / "Vtop")], cwd=TESTS, env=env, check=True)
    export_model(directory, output)


def export_model(directory: Path, output: Path) -> None:
    """Export the executable, startup build record and compatibility manifest."""
    output.mkdir(parents=True, exist_ok=True)
    files = {}
    for name in ("Vtop", "Vtop__verFiles.dat"):
        shutil.copyfile(directory / name, output / name)
        files[name] = checksum(output / name)
    command = json.loads((directory / "command.json").read_text())
    manifest = {
        "scope": scope(),
        "sources": source_digest(output / "Vtop__verFiles.dat", command),
        "command": command,
        "files": files,
    }
    (output / "manifest.json").write_text(json.dumps(manifest) + "\n")


def build_native(model: dict[str, Any], output: Path) -> None:
    """Build one frost-native benchmark binary and export its verified manifest."""
    from native_benchmark_runner import (
        build_native_binary,
        native_compiler_env,
        native_model_key,
    )

    key = _validate_model_key(model["key"])
    spec = model.get("native")
    if not isinstance(spec, dict):
        raise ValueError(f"{key}: native model specification must be a dict")
    if native_model_key(spec) != key:
        raise ValueError(f"{key}: native model key does not match specification")
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f"frost-native-{key}-") as tmp_dir:
        binary, stamp = build_native_binary(spec, Path(tmp_dir))
        shutil.copyfile(binary, output / "frost-native")
        shutil.copyfile(stamp, output / "build-config")
    (output / "frost-native").chmod(0o755)
    manifest = {
        "scope": scope(),
        "kind": "native",
        "native": dict(spec),
        "sources": native_sources_digest(model),
        "compiler": native_compiler_env(spec),
        "files": {
            "frost-native": checksum(output / "frost-native"),
            "build-config": checksum(output / "build-config"),
        },
    }
    (output / "manifest.json").write_text(json.dumps(manifest) + "\n")


def build_bundle(models: list[dict], output: Path) -> None:
    """Build each configuration requested by this set of consumers."""
    _validate_models_list(models)
    for model in models:
        directory = output / model["key"]
        if "vlen" in model:
            binary = directory / "frost-native"
            subprocess.run(
                [
                    sys.executable,
                    str(TESTS / "test_riscv_vector_tests.py"),
                    "--rtl",
                    "--simulator",
                    "native",
                    "--sim-threads",
                    "4",
                    "--vlen",
                    str(model["vlen"]),
                    "--build-sim",
                    str(binary),
                ],
                check=True,
            )
            record = {
                "scope": scope(),
                "vlen": model["vlen"],
                "threads": 4,
                "files": {
                    name: checksum(directory / name)
                    for name in ("frost-native", "frost-native.json")
                },
            }
            (directory / "manifest.json").write_text(json.dumps(record) + "\n")
        elif "native" in model:
            build_native(model, directory)
        else:
            build(model["config"], directory)


def download(artifact: str, *, allowed_keys: Collection[str] | None = None) -> None:
    """Retry failed or stalled transfers without reusing partially extracted files."""
    attempts = len(DOWNLOAD_RETRY_DELAYS) + 1
    wanted = (
        None
        if allowed_keys is None
        else frozenset(
            _validate_model_key(key, label="allowed model key") for key in allowed_keys
        )
    )
    for attempt in range(attempts):
        print(
            f"{artifact}: download attempt {attempt + 1}/{attempts} "
            f"(timeout {DOWNLOAD_TIMEOUT_SECONDS}s)",
            flush=True,
        )
        try:
            with TemporaryDirectory(dir=STORE) as directory:
                subprocess.run(
                    [
                        "gh",
                        "run",
                        "download",
                        os.environ["GITHUB_RUN_ID"],
                        "--name",
                        artifact,
                        "--dir",
                        directory,
                    ],
                    check=True,
                    timeout=DOWNLOAD_TIMEOUT_SECONDS,
                )
                src_root = Path(directory)
                if wanted is None:
                    _reject_symlinks(src_root, context=artifact)
                    shutil.copytree(src_root, STORE, symlinks=False, dirs_exist_ok=True)
                else:
                    for entry in sorted(src_root.iterdir()):
                        if entry.name not in wanted:
                            continue
                        if entry.is_symlink():
                            raise ValueError(
                                f"{artifact}: refusing symlinked model entry {entry.name!r}"
                            )
                        if entry.is_dir():
                            _reject_symlinks(entry, context=f"{artifact}/{entry.name}")
                            shutil.copytree(
                                entry,
                                STORE / entry.name,
                                symlinks=False,
                                dirs_exist_ok=False,
                            )
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            if attempt == attempts - 1:
                raise
            delay = DOWNLOAD_RETRY_DELAYS[attempt]
            print(f"{artifact}: {error}; retrying in {delay}s", flush=True)
            time.sleep(delay)


def receive(request: dict) -> None:
    """Download this job's exact bundles from the run and check their scope."""
    if (
        not isinstance(request, dict)
        or "shared" not in request
        or "local" not in request
    ):
        raise ValueError(f"missing simulator selection: {request!r}")
    shared = request["shared"]
    local = request["local"]
    if not isinstance(shared, list):
        raise ValueError(f"invalid shared simulator selection: {request!r}")
    shared_validated = [
        _validate_model_key(key, label="shared model key") for key in shared
    ]
    if len(set(shared_validated)) != len(shared_validated):
        raise ValueError(f"duplicate shared simulator selection: {request!r}")
    if not isinstance(local, list):
        raise ValueError(f"invalid local simulator selection: {request!r}")
    local_validated = [
        _validate_model_key(key, label="local model key") for key in local
    ]
    if len(set(local_validated)) != len(local_validated):
        raise ValueError(f"duplicate local simulator selection: {request!r}")
    shared_set = frozenset(shared_validated)
    if shared_set & frozenset(local_validated):
        raise ValueError(
            f"overlapping shared and local simulator selection: {request!r}"
        )
    # The optional cache actions and launcher validate lookup at point of use.
    artifacts = request.get("artifacts", [])
    if not isinstance(artifacts, list) or not all(
        isinstance(name, str) and name.strip() for name in artifacts
    ):
        raise ValueError(f"invalid artifact list in simulator selection: {request!r}")
    if os.environ.get("GITHUB_JOB") == "test-testrig-vector":
        if (
            len(shared_validated) != 1
            or local_validated
            or artifacts != [f"sim-{shared_validated[0]}"]
        ):
            raise ValueError("vector TestRIG requires its selected simulator artifact")
    # A prior checkout or partial fetch must never supply a missing bundle.
    STORE.mkdir()

    def fetch(artifact: str) -> None:
        download(artifact, allowed_keys=shared_set)

    # Bundles contain disjoint model directories, so two transfers can finish
    # independently while keeping the per-artifact retry allowance unchanged.
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as workers:
        list(workers.map(fetch, artifacts))
    unexpected = sorted(
        entry.name for entry in STORE.iterdir() if entry.name not in shared_set
    )
    if unexpected:
        raise ValueError(
            f"unexpected entries extracted into simulator store: {unexpected!r}"
        )
    for key in shared_validated:
        directory = STORE / key
        _reject_symlinks(directory, context=key)
        record = json.loads((directory / "manifest.json").read_text())
        if not isinstance(record, dict):
            raise ValueError(f"{key}: malformed simulator manifest")
        if record["scope"] != scope():
            raise ValueError(
                f"{key}: simulator belongs to a different run, checkout or image"
            )
        if key.startswith("rvv-"):
            if f"rvv-{record['vlen']}" != key or record["threads"] != 4:
                raise ValueError(f"{key}: incompatible native simulator configuration")
            for name in ("frost-native", "frost-native.json"):
                if checksum(directory / name) != record["files"][name]:
                    raise ValueError(f"{key}: native simulator checksum differs")
            (directory / "frost-native").chmod(0o755)
        elif key.startswith("native-"):
            from native_benchmark_runner import native_model_key

            spec = record.get("native")
            if (
                record.get("kind") != "native"
                or not isinstance(spec, dict)
                or native_model_key(spec) != key
            ):
                raise ValueError(f"{key}: incompatible native simulator configuration")
            for name in ("frost-native", "build-config"):
                if checksum(directory / name) != record["files"][name]:
                    raise ValueError(f"{key}: native simulator checksum differs")
            (directory / "frost-native").chmod(0o755)
        else:
            for name in ("Vtop", "Vtop__verFiles.dat"):
                if checksum(directory / name) != record["files"][name]:
                    raise ValueError(f"{key}: simulator checksum differs for {name}")
    (STORE / "selection.json").write_text(json.dumps(request))


def _compiler_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the C/C++ compiler flags checked by compile_command."""
    env_map = os.environ if env is None else env
    return {
        key: env_map[key]
        for key in (
            "CC",
            "CXX",
            "CFLAGS",
            "CPPFLAGS",
            "CXXFLAGS",
            "LDFLAGS",
            "OPT_FAST",
            "OPT_SLOW",
            "OPT_GLOBAL",
        )
        if key in env_map
    }


def _resolve_extra_path(repo: Path, tests_dir: Path, raw: str) -> Path | None:
    """Resolve an extra Verilator path token inside repo, expanding $(ROOT)/workspace."""
    expanded = raw.replace("$(ROOT)", str(repo)).replace("${ROOT}", str(repo))
    candidates: list[Path] = []
    if expanded.startswith("/workspace/"):
        candidates.append(repo / expanded.removeprefix("/workspace/"))
    path_obj = Path(expanded)
    if path_obj.is_absolute():
        candidates.append(path_obj)
    else:
        candidates.append(tests_dir / path_obj)
        candidates.append(repo / path_obj)
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(repo) and resolved.exists():
            return resolved
    return None


def _expand_manifest_inputs(
    repo: Path,
    filelists: Sequence[tuple[Path, bool]],
    extra_files: Sequence[Path] = (),
) -> tuple[set[Path], bool]:
    """Return ``(files, complete)`` reached from the given .f manifests.

    Always preserves every reached manifest, explicit source, and in-repository
    search target in ``files``, even when ``complete`` is ``False`` (signaling
    the caller to also include full ``hw/``).

    Each ``filelists`` entry is ``(path, relative_to_file)``: ``True`` matches
    Verilator ``-F`` (relative to the file list's parent) and ``False`` matches
    ``-f`` (relative to ``repo / "tests"``, where ``tests/Makefile`` invokes
    Verilator).
    """
    tests_dir = repo / "tests"
    found: set[Path] = set()
    incdirs: set[Path] = set()
    visited_lists: set[tuple[Path, bool]] = set()
    complete = True

    def walk_sources(directory: Path) -> None:
        if not directory.is_dir():
            return
        for entry in sorted(directory.iterdir()):
            if entry.is_dir():
                if entry.name in _CACHE_SKIP_DIRS:
                    continue
                walk_sources(entry)
            elif entry.is_file() and entry.suffix in SOURCE_SUFFIXES:
                found.add(entry.resolve())

    def resolve_token(raw: str, base_dir: Path) -> Path | None:
        expanded = raw.replace("$(ROOT)", str(repo)).replace("${ROOT}", str(repo))
        if expanded.startswith("/workspace/"):
            candidate = repo / expanded.removeprefix("/workspace/")
        else:
            candidate = Path(expanded)
            if not candidate.is_absolute():
                candidate = base_dir / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(repo):
            return None
        return resolved

    def hash_search_target(raw_arg: str, base_dir: Path) -> None:
        target = resolve_token(raw_arg, base_dir)
        if target is None:
            return
        if target.is_file():
            found.add(target)
        elif target.is_dir():
            walk_sources(target)

    def expand_filelist(path: Path, *, relative_to_file: bool) -> None:
        nonlocal complete
        resolved = path.resolve()
        if not resolved.is_relative_to(repo) or not resolved.is_file():
            complete = False
            return
        visit_key = (resolved, relative_to_file)
        if visit_key in visited_lists:
            return
        visited_lists.add(visit_key)
        found.add(resolved)
        base_dir = resolved.parent if relative_to_file else tests_dir
        for raw_line in resolved.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("//", 1)[0].split("#", 1)[0].strip()
            if not line:
                continue
            try:
                tokens = shlex.split(line)
            except ValueError:
                complete = False
                for raw_tok in line.split():
                    cleaned = raw_tok.strip("\"'")
                    if cleaned and not cleaned.startswith(("-", "+")):
                        src = resolve_token(cleaned, base_dir)
                        if src is not None and src.is_file():
                            found.add(src)
                continue
            idx = 0
            while idx < len(tokens):
                token = tokens[idx]
                idx += 1
                if token in ("-f", "-F"):
                    if idx >= len(tokens):
                        complete = False
                        break
                    sub = resolve_token(tokens[idx], base_dir)
                    idx += 1
                    if sub is None:
                        complete = False
                    else:
                        expand_filelist(sub, relative_to_file=(token == "-F"))
                elif (
                    len(token) > 2
                    and token[:2] in ("-f", "-F")
                    and not token.startswith("--")
                ):
                    sub = resolve_token(token[2:], base_dir)
                    if sub is None:
                        complete = False
                    else:
                        expand_filelist(sub, relative_to_file=token.startswith("-F"))
                elif token in ("-I", "-y", "-v"):
                    complete = False
                    if idx < len(tokens):
                        hash_search_target(tokens[idx], base_dir)
                        idx += 1
                elif (
                    len(token) > 2
                    and token[:2] in ("-I", "-y", "-v")
                    and not token.startswith("--")
                ):
                    complete = False
                    hash_search_target(token[2:], base_dir)
                elif token.startswith("+incdir+"):
                    for part in token.removeprefix("+incdir+").split("+"):
                        if not part:
                            continue
                        inc = resolve_token(part, base_dir)
                        if inc is None or not inc.is_dir():
                            complete = False
                        else:
                            incdirs.add(inc)
                            if not inc.is_relative_to(repo / "hw/rtl"):
                                walk_sources(inc)
                elif token.startswith("+libext+"):
                    complete = False
                elif token.startswith(("-", "+")):
                    # Fail closed to full hw/ on unrecognized manifest flags while
                    # preserving all explicit files reached in this manifest.
                    complete = False
                else:
                    src = resolve_token(token, base_dir)
                    if src is None or not src.is_file():
                        complete = False
                    else:
                        found.add(src)
                        incdirs.add(src.parent)

    for list_path, rel_to_file in filelists:
        expand_filelist(list_path, relative_to_file=rel_to_file)
    for extra_path in extra_files:
        target = extra_path.resolve()
        if not target.is_relative_to(repo) or not target.is_file():
            complete = False
        else:
            found.add(target)
            incdirs.add(target.parent)

    # Hash headers in all referenced include directories and anywhere under hw/rtl/.
    for inc in incdirs:
        for entry in sorted(inc.iterdir()):
            if entry.is_file() and entry.suffix in _HEADER_SUFFIXES:
                found.add(entry.resolve())
    rtl_root = repo / "hw/rtl"
    if rtl_root.is_dir():
        for suffix in _HEADER_SUFFIXES:
            for header in sorted(rtl_root.rglob(f"*{suffix}")):
                if header.is_file():
                    found.add(header.resolve())
    return found, complete


def verilator_cache_inputs(
    models: list[dict[str, Any]], root: Path | None = None
) -> list[Path]:
    """Return every checkout file that can affect Verilator model compilation."""
    repo = (ROOT if root is None else root).resolve()
    tests_dir = repo / "tests"
    files: set[Path] = set()

    def walk(directory: Path, *, suffix_filter: tuple[str, ...] | None) -> None:
        if not directory.is_dir():
            return
        for entry in sorted(directory.iterdir()):
            if entry.is_dir():
                if entry.name in _CACHE_SKIP_DIRS:
                    continue
                walk(entry, suffix_filter=suffix_filter)
            elif entry.is_file() and entry.suffix != ".md":
                if suffix_filter is None or entry.suffix in suffix_filter:
                    files.add(entry.resolve())

    def hash_search_target(raw_arg: str) -> None:
        target = _resolve_extra_path(repo, tests_dir, raw_arg)
        if target is None:
            return
        if target.is_file():
            files.add(target)
        elif target.is_dir():
            walk(target, suffix_filter=SOURCE_SUFFIXES)

    need_full_hw = not models
    need_sram = False
    need_boards = False
    need_fixtures = False
    narrow_files: set[Path] = set()

    for model in models:
        config = model.get("config")
        if not isinstance(config, dict):
            # Native RVV or non-cocotb model: keep full hw/ conservatively.
            need_full_hw = True
            continue
        if config.get(RUNTIME_SWITCH) == "1":
            files.add(tests_dir / "verilator_runtime.py")
        top = str(config.get("TOPLEVEL", ""))
        extra = str(config.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        # Match tests/Makefile's substring semantics on FROST_SRAM_MACROS.
        if "FROST_SRAM_MACROS" in extra:
            need_sram = True
        if top in _BOARDS_TOPLEVELS:
            need_boards = True
        if top in _FIXTURES_TOPLEVELS:
            need_fixtures = True
        for rel_verif in _MAKEFILE_VERIF_SOURCES_BY_TOP.get(top, ()):
            path = (repo / rel_verif).resolve()
            if path.is_relative_to(repo) and path.is_file():
                files.add(path)
        if not need_full_hw:
            manifest_spec = _NARROW_TOPLEVEL_MANIFESTS.get(top)
            if manifest_spec is None:
                need_full_hw = True
            else:
                filelists = tuple((repo / rel, False) for rel in manifest_spec[0])
                extra_paths = tuple(repo / rel for rel in manifest_spec[1])
                expanded, complete = _expand_manifest_inputs(
                    repo, filelists, extra_paths
                )
                if complete:
                    narrow_files.update(expanded)
                else:
                    need_full_hw = True
                    files.update(expanded)

        # Parse FROST_VERILATOR_EXTRA_ARGS for extra file lists, search paths,
        # and explicit source/visibility files; fail closed to full hw/ on
        # malformed quoting, missing targets, or ambiguous include/search flags
        # while always retaining reached manifests and explicit files.
        try:
            extra_tokens = shlex.split(extra)
        except ValueError:
            need_full_hw = True
            prev_flag = ""
            for raw_tok in extra.split():
                cleaned = raw_tok.strip("\"'")
                if cleaned in ("-f", "-F"):
                    prev_flag = cleaned
                    continue
                if cleaned and not cleaned.startswith(("-", "+")):
                    resolved = _resolve_extra_path(repo, tests_dir, cleaned)
                    if resolved is not None and resolved.is_file():
                        if prev_flag in ("-f", "-F") or resolved.suffix == ".f":
                            expanded_extra, _ = _expand_manifest_inputs(
                                repo, ((resolved, prev_flag == "-F"),)
                            )
                            files.update(expanded_extra)
                        else:
                            files.add(resolved)
                prev_flag = ""
            continue

        idx = 0
        while idx < len(extra_tokens):
            token = extra_tokens[idx]
            idx += 1
            if token in ("-f", "-F"):
                if idx >= len(extra_tokens):
                    need_full_hw = True
                    break
                raw_list = extra_tokens[idx]
                idx += 1
                list_path = _resolve_extra_path(repo, tests_dir, raw_list)
                if list_path is None or not list_path.is_file():
                    need_full_hw = True
                else:
                    expanded_extra, complete = _expand_manifest_inputs(
                        repo, ((list_path, token == "-F"),)
                    )
                    files.update(expanded_extra)
                    if not complete:
                        need_full_hw = True
            elif (
                len(token) > 2
                and token[:2] in ("-f", "-F")
                and not token.startswith("--")
            ):
                list_path = _resolve_extra_path(repo, tests_dir, token[2:])
                if list_path is None or not list_path.is_file():
                    need_full_hw = True
                else:
                    expanded_extra, complete = _expand_manifest_inputs(
                        repo, ((list_path, token.startswith("-F")),)
                    )
                    files.update(expanded_extra)
                    if not complete:
                        need_full_hw = True
            elif token in ("-I", "-y", "-v"):
                need_full_hw = True
                if idx < len(extra_tokens):
                    hash_search_target(extra_tokens[idx])
                    idx += 1
            elif (
                len(token) > 2
                and token[:2] in ("-I", "-y", "-v")
                and not token.startswith("--")
            ):
                need_full_hw = True
                hash_search_target(token[2:])
            elif token.startswith("+incdir+"):
                need_full_hw = True
                for part in token.removeprefix("+incdir+").split("+"):
                    if part:
                        hash_search_target(part)
            elif token.startswith("+libext+"):
                need_full_hw = True
            elif (
                token.startswith(("-G", "-D", "-U", "+define+", "-Wno-"))
                or token in _BENIGN_EXTRA_FLAGS
            ):
                continue
            elif token.startswith(("-", "+")):
                need_full_hw = True
            else:
                resolved = _resolve_extra_path(repo, tests_dir, token)
                if resolved is not None and resolved.is_file():
                    files.add(resolved)
                else:
                    need_full_hw = True

    if need_full_hw:
        walk(repo / "hw", suffix_filter=None)
    else:
        files.update(narrow_files)
        mtask_fixer = (repo / "hw/sim/fix_verilator_mtask_ids.py").resolve()
        if mtask_fixer.is_file():
            files.add(mtask_fixer)

    if need_sram:
        walk(repo / "asic/sram", suffix_filter=None)
    if need_boards:
        walk(repo / "boards", suffix_filter=SOURCE_SUFFIXES)
    if need_fixtures:
        walk(repo / "tests/fixtures", suffix_filter=SOURCE_SUFFIXES)

    for rel_file in CACHE_BUILD_FILES:
        path = (repo / rel_file).resolve()
        if path.is_file():
            files.add(path)
    if any("native" in model for model in models):
        for rel_file in CACHE_NATIVE_BUILD_FILES:
            path = (repo / rel_file).resolve()
            if path.is_file():
                files.add(path)

    return sorted(files)


def _normalize_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate model keys and return a deterministic ordering for cache keys and metadata."""
    _validate_models_list(models)
    return sorted(models, key=lambda model: str(model["key"]))


def bundle_cache_key(
    artifact: str,
    models: list[dict[str, Any]],
    tools_id: str,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> str:
    """Compute a content-addressed actions/cache key following ci_reuse.py hashing."""
    if not tools_id.strip():
        raise ValueError("tools_id must be non-empty for Verilator model cache keys")
    normalized = _normalize_models(models)
    repo = (ROOT if root is None else root).resolve()
    env_map = os.environ if env is None else env

    file_hashes = {
        path.relative_to(repo).as_posix(): checksum(path)
        for path in verilator_cache_inputs(normalized, repo)
    }
    compiler = {key: env_map[key] for key in CACHE_COMPILER_ENV_VARS if key in env_map}
    payload: dict[str, Any] = {
        "schema": CACHE_SCHEMA,
        "artifact": artifact,
        "tools_id": tools_id,
        "verilator_version": env_map.get("VERILATOR_VERSION", ""),
        "compiler": compiler,
        "models": normalized,
        "files": ci_reuse.canonical_digest(file_hashes),
    }
    if env_map.get(RUNTIME_SWITCH) == "1" and any(
        "config" in model for model in normalized
    ):
        payload[RUNTIME_SWITCH] = "1"
    # Per-model FROST_VERILATOR_THREADS is hashed inside payload["models"].
    # Retain an explicit caller-level override only for cocotb bundles;
    # native and RVV models encode thread counts directly in their spec.
    if (
        any("config" in model for model in normalized)
        and env_map.get("FROST_VERILATOR_THREADS", "").strip()
    ):
        payload["frost_verilator_threads"] = env_map["FROST_VERILATOR_THREADS"].strip()
    if any("vlen" in model for model in normalized):
        # Native RVV passes seeded timing at launch. An explicit latency
        # still sets the native Makefile's elaboration default.
        payload["rvv_env"] = {
            key: env_map[key]
            for key in (
                "SIM_MEM_SIZE_BYTES",
                "ENABLE_CACHED_TIER",
                "DDR_MODEL_BYTES",
                "DDR_MODEL_LATENCY",
                "SIM_FAST_MAINT",
                "MEMORY_LINK_STAGES",
                "MISALIGNED_HW",
            )
            if key in env_map
        }
    digest = ci_reuse.canonical_digest(payload)
    safe_artifact = re.sub(r"[^A-Za-z0-9_.-]", "_", artifact)
    return f"{CACHE_SCHEMA}-{safe_artifact}-{digest[:32]}"


def model_cache_key(
    model: dict[str, Any],
    tools_id: str,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> str:
    """Compute a batch-independent actions/cache key for one simulator model."""
    if not isinstance(model, dict) or "key" not in model:
        raise ValueError(f"model entry must be a dict with 'key': {model!r}")
    key = _validate_model_key(model["key"])
    return bundle_cache_key(f"sim-{key}", [model], tools_id, env=env, root=root)


def plan_cache_slots(
    artifact: str,
    models: list[dict[str, Any]],
    tools_id: str,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
    *,
    slots: int = CACHE_SLOTS,
) -> dict[str, Any]:
    """Plan per-model Actions cache slots (falling back to one bundle slot)."""
    normalized = _normalize_models(models)
    if len(normalized) <= slots:
        mode = "models"
        slot_keys = [
            model_cache_key(model, tools_id, env=env, root=root) for model in normalized
        ]
    else:
        mode = "bundle"
        slot_keys = [
            bundle_cache_key(artifact, normalized, tools_id, env=env, root=root)
        ]
    outputs: dict[str, Any] = {"mode": mode, "keys": slot_keys}
    for index in range(slots):
        outputs[f"key_{index}"] = slot_keys[index] if index < len(slot_keys) else ""
    return outputs


def local_lookup(request: dict) -> list[dict[str, Any]]:
    """Accept only bounded, normalized frost descriptors owned by this row."""
    models = request.get("lookup", [])
    if models != _normalize_models(models) or len(models) > CACHE_SLOTS:
        raise ValueError("invalid local model lookup order or size")
    for model in models:
        config = model.get("config")
        if (
            set(model) != {"key", "config"}
            or model["key"] not in request["local"]
            or model["key"] in request["shared"]
            or not isinstance(config, dict)
            or not all(isinstance(value, str) for value in config.values())
            or config != settings("frost", config)
            or model["key"] != group(config)
        ):
            raise ValueError(f"invalid local simulator descriptor: {model!r}")
    return models


def cache_path(key: str) -> str:
    """Use the same safe relative path component in every Actions slot."""
    if not re.fullmatch(rf"{CACHE_SCHEMA}-[A-Za-z0-9_.-]+-[0-9a-f]{{32}}", key):
        raise ValueError(f"invalid simulator cache key: {key!r}")
    return key


def _local_keys(models: list[dict], tools_id: str, version: str) -> list[str]:
    # The builder has no job-level thread override. Effective threads belong
    # to each descriptor, even if the worker requests a different count.
    env = {k: os.environ[k] for k in CACHE_COMPILER_ENV_VARS if k in os.environ}
    env["VERILATOR_VERSION"] = version
    if os.environ.get(RUNTIME_SWITCH) == "1":
        env[RUNTIME_SWITCH] = "1"
    return [model_cache_key(model, tools_id, env=env) for model in models]


def _cache_file_present(path: Path) -> bool:
    """Only absence permits the default. Never follow a cache metadata link."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(path)
    if not stat.S_ISREG(mode):
        raise ValueError(f"expected a regular cache file: {path}")
    return True


def _read_local_plan(
    plan: Path, models: list[dict]
) -> tuple[str, str, list[str], list[bool]]:
    """Apply the same metadata checks before seeding and saving."""
    data = json.loads(plan.read_text())
    tools_id = data["tools_id"]
    keys = data["keys"]
    hits_path = STORE / "local-hits.json"
    hits = json.loads(hits_path.read_text()) if _cache_file_present(hits_path) else []
    if (
        not isinstance(tools_id, str)
        or not tools_id.strip()
        or not isinstance(data["version"], str)
        or not isinstance(keys, list)
        or len(keys) != len(models)
        or not isinstance(hits, list)
        or len(hits) > CACHE_SLOTS
        or not all(isinstance(hit, bool) for hit in hits)
    ):
        raise ValueError("invalid local simulator cache metadata")
    return tools_id, data["version"], [cache_path(key) for key in keys], hits


def _action_keys(mode: str, tools_id: str | None) -> list[str]:
    if not tools_id:
        return [os.environ.get(f"KEY_{i}", "") for i in range(CACHE_SLOTS)]
    if os.environ.get("FROST_LOCAL_SIM_MODEL_CACHE") == "0":
        return []
    models = local_lookup(selection(STORE / "selection.json"))
    if not models:
        return []
    plan = STORE / "local-cache.json"
    _cache_file_present(plan)
    if mode == "restore":
        version = os.environ["VERILATOR_VERSION"]
        keys = _local_keys(models, tools_id, version)
        plan.write_text(json.dumps(dict(keys=keys, tools_id=tools_id, version=version)))
    else:
        image, _, keys, _ = _read_local_plan(plan, models)
        if image != tools_id:
            raise ValueError("local cache image changed")
    return keys


def action_slots(mode: str) -> None:
    """Emit step outputs only after every slot and save marker passes validation."""
    lines = [f"start={time.monotonic()}"]
    tools_id = os.environ.get("LOCAL_TOOLS_ID")
    keys = _action_keys(mode, tools_id)
    for i, key in enumerate(keys):
        if not key:
            continue
        lines.append(f"key_{i}={cache_path(key)}")
        if mode == "save":
            save = (
                _cache_file_present(STORE / f"{key}.save")
                if tools_id
                else os.environ.get(f"SAVE_{i}") == "true"
            )
            if save:
                _reject_symlinks(ROOT / "sim-model-cache" / key, context=key)
                lines.append(f"save_{i}=true")
    print("\n".join(lines))


def cache_event(event: str, **fields: Any) -> None:
    """Drop the measurement if encoding or writing it fails."""
    with suppress(Exception):
        print(json.dumps({"event": event, **fields}), flush=True)


def report_cache_event(event: str, **fields: Any) -> None:
    """Isolate error formatting and the reporting sink from worker decisions."""
    with suppress(Exception):
        error = fields.get("error")
        if isinstance(error, Exception):
            fields["error"] = f"{type(error).__name__}: {error}"
        cache_event(event, **fields)


def action_summary(mode: str) -> None:
    """Time the actual cache service steps and pass only exact hits to workers."""
    if mode == "restore" and _cache_file_present(STORE / "local-cache.json"):
        hits = [os.environ.get(f"HIT_{i}") == "true" for i in range(CACHE_SLOTS)]
        hits_path = STORE / "local-hits.json"
        _cache_file_present(hits_path)
        hits_path.write_text(json.dumps(hits))
    if not os.environ.get("START"):
        return  # A failed planner emits no outputs.
    elapsed = time.monotonic() - float(os.environ["START"])
    report_cache_event("sim_cache_transfer", **{f"{mode}_seconds": elapsed})


def reject_local_cache(error: Exception) -> None:
    """Count a failed lookup plan once, even when its slots cannot be read."""
    report_cache_event(
        "local_model_restore",
        attempts=1,
        hits=0,
        rejects=1,
        bytes=0,
        error=error,
    )


def seed_local_models(directory: Path) -> set[str]:
    """Publish a complete seed into the empty worker directory or leave it cold."""
    if os.environ.get("FROST_LOCAL_SIM_MODEL_CACHE") == "0":
        return set()
    events: list[dict[str, Any]] = []
    try:
        plan = STORE / "local-cache.json"
        if not _cache_file_present(plan):
            return set()
        # Workers may share a key even without cross-run caching. Keep partial
        # ready files and export requests out of their directory on failure.
        with TemporaryDirectory(dir=directory.parent) as tmp:
            stage = Path(tmp) / "models"
            stage.mkdir()
            eligible = _stage_local_models(stage, plan, events, directory)
            stage.replace(directory)
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        RecursionError,
        subprocess.SubprocessError,
    ) as error:
        reject_local_cache(error)
        return set()
    for event in events:
        report_cache_event("local_model_restore", **event)
    return eligible


def _stage_local_models(
    directory: Path, plan: Path, events: list[dict[str, Any]], workers: Path
) -> set[str]:
    """Validate the host plan and stage exact hits and lazy exports together."""
    models = local_lookup(selection(STORE / "selection.json"))
    tools_id, planned_version, keys, hits = _read_local_plan(plan, models)
    # Check the destination and private staging tree before importing any slot.
    for model, cache_key in zip(models, keys, strict=True):
        miss = f"{model['key']}.miss"
        _cache_file_present(workers / miss)
        _cache_file_present(directory / miss)
        _cache_file_present(STORE / f"{cache_key}.save")
    version = subprocess.check_output(["verilator", "--version"], text=True).split()[1]
    eligible = set()
    for i, model in enumerate(models):
        started = time.monotonic()
        key = model["key"]
        cache_key = keys[i]
        slot = ROOT / "sim-model-cache" / cache_key
        hit = i < len(hits) and hits[i] is True
        restored = False
        size = 0
        if version == planned_version and _local_keys([model], tools_id, version) == [
            cache_key
        ]:
            eligible.add(key)
            if hit and not slot.parent.is_symlink():
                with TemporaryDirectory(dir=directory) as tmp:
                    stage = Path(tmp) / "validated"
                    if restore_cached_bundle([model], slot, stage, tools_id, cache_key):
                        payload = stage / key
                        size = sum(p.stat().st_size for p in payload.iterdir())
                        (payload / "ready").write_text("ok\n")
                        payload.rename(directory / key)
                        (directory / f"{key}.warm").touch()
                        restored = True
            elif not hit:
                request = dict(model=model, cache_key=cache_key, tools_id=tools_id)
                with (directory / f"{key}.miss").open("x") as stream:
                    json.dump(request, stream)
        events.append(
            dict(
                model=key,
                attempts=1,
                hits=int(restored),
                rejects=int(not restored and (hit or key not in eligible)),
                bytes=size,
                restore_seconds=time.monotonic() - started,
            )
        )
    return eligible


def publish_local_model(build_dir: Path, directory: Path, key: str) -> None:
    """Publish only complete models under the worker's per-key lock."""
    started = time.monotonic()
    miss = directory / f"{key}.miss"
    with TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp)
        payload = stage / key
        export_model(build_dir, payload)
        try:
            if _cache_file_present(miss):
                data = json.loads(miss.read_text())
                model = data["model"]
                cache_key = cache_path(data["cache_key"])
                slot = ROOT / "sim-model-cache" / cache_key
                save = STORE / f"{cache_key}.save"
                if _cache_file_present(save):
                    raise FileExistsError(save)
                # A failed transfer may have left a partial directory. Never
                # publish over it or save files supplied by a restore.
                manifest = json.loads((payload / "manifest.json").read_text())
                if (
                    not slot.parent.is_symlink()
                    and not slot.is_symlink()
                    and not slot.exists()
                    and manifest["command"] == expected_command(model["config"])
                ):
                    save_cached_bundle(
                        [model], stage, stage / "slot", data["tools_id"], cache_key
                    )
                    slot.parent.mkdir(exist_ok=True)
                    (stage / "slot").rename(slot)
                    save.touch(exist_ok=False)
                    report_cache_event(
                        "local_model_save",
                        model=key,
                        bytes=sum(p.stat().st_size for p in payload.iterdir()),
                        save_seconds=time.monotonic() - started,
                    )
        except Exception as error:
            report_cache_event("local_model_save", model=key, rejects=1, error=error)
        (payload / "ready").write_text("ok\n")
        payload.rename(directory / key)


def save_cached_bundle(
    models: list[dict[str, Any]],
    source: Path,
    cache_dir: Path,
    tools_id: str,
    cache_key: str,
) -> None:
    """Copy a freshly built bundle and its cache metadata for actions/cache/save."""
    normalized = _normalize_models(models)
    if cache_dir.parent.is_symlink() or cache_dir.is_symlink():
        raise ValueError("refusing symlinked cache directory")
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    for model in normalized:
        key = str(model["key"])
        shutil.copytree(source / key, cache_dir / key)
    meta = {
        "schema": CACHE_SCHEMA,
        "cache_key": cache_key,
        "tools_id": tools_id,
        "abi": sysconfig.get_platform(),
        "models": normalized,
    }
    (cache_dir / CACHE_META_FILE).write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n"
    )


def _validate_native_cached_model(
    model: dict[str, Any], dst_dir: Path, manifest: dict[str, Any]
) -> None:
    """Check cached native rvv simulator checksums, settings, and source identity."""
    vlen = int(model["vlen"])
    if manifest.get("vlen") != vlen or manifest.get("threads") != 4:
        raise ValueError(f"{model['key']}: cached native configuration mismatch")
    for name in ("frost-native", "frost-native.json"):
        if checksum(dst_dir / name) != manifest["files"][name]:
            raise ValueError(f"{model['key']}/{name}: cached checksum differs")
    binary = dst_dir / "frost-native"
    binary.chmod(0o755)
    from rvv_simulator import VectorSimulator

    ddr_bytes = int(os.environ.get("DDR_MODEL_BYTES", str(_RVV_DEFAULT_DDR_BYTES)))
    VectorSimulator("native", vlen, ddr_bytes, 1).use_native(binary)


def _validate_native_benchmark_model(
    model: dict[str, Any], dst_dir: Path, manifest: dict[str, Any]
) -> None:
    """Check cached frost-native benchmark checksums, compiler, spec, and sources."""
    from native_benchmark_runner import native_compiler_env, native_model_key

    key = str(model["key"])
    spec = model.get("native")
    if not isinstance(spec, dict) or native_model_key(spec) != key:
        raise ValueError(f"{key}: native model specification mismatch")
    if manifest.get("kind") != "native" or manifest.get("native") != spec:
        raise ValueError(f"{key}: cached native configuration mismatch")
    if manifest.get("compiler") != native_compiler_env(spec):
        raise ValueError(f"{key}: cached native compiler differs")
    if manifest.get("sources") != native_sources_digest(model):
        raise ValueError(f"{key}: cached native simulator sources differ")
    for name in ("frost-native", "build-config"):
        if checksum(dst_dir / name) != manifest["files"][name]:
            raise ValueError(f"{key}/{name}: cached checksum differs")
    (dst_dir / "frost-native").chmod(0o755)


def _validate_cached_model_compiler(
    key: str, model: dict[str, Any], command: dict[str, Any]
) -> None:
    """Require one normalized compiler choice and unambiguous CXX/LINK tokens."""
    config = model.get("config")
    if not isinstance(config, dict):
        raise ValueError(f"{key}: cached model configuration is missing")
    raw_wanted = config.get("FROST_SIM_CXX")
    if not isinstance(raw_wanted, str) or not raw_wanted.strip(_ASCII_WHITESPACE):
        raise ValueError(f"{key}: model configuration is missing FROST_SIM_CXX")
    wanted = normalize_simulation_compiler(raw_wanted)
    if raw_wanted != wanted:
        raise ValueError(
            f"{key}: model configuration FROST_SIM_CXX is not normalized: "
            f"{raw_wanted!r}"
        )
    build_tokens = command.get("build")
    if not isinstance(build_tokens, list) or not all(
        isinstance(token, str) for token in build_tokens
    ):
        raise ValueError(f"{key}: cached build arguments must be a list of strings")
    modes = [
        token for token in build_tokens if token.lstrip().startswith(RUNTIME_SWITCH)
    ]
    if modes != ([f"{RUNTIME_SWITCH}=1"] if config.get(RUNTIME_SWITCH) == "1" else []):
        raise ValueError(f"{key}: cached runtime selection differs")
    cxx_tokens = [token for token in build_tokens if _MAKE_CXX_ASSIGN_RE.match(token)]
    link_tokens = [token for token in build_tokens if _MAKE_LINK_ASSIGN_RE.match(token)]
    if cxx_tokens != [f"CXX={wanted}"] or link_tokens != [f"LINK={wanted}"]:
        raise ValueError(f"{key}: cached simulator compiler differs")


def restore_cached_bundle(
    models: list[dict[str, Any]],
    cache_dir: Path,
    output: Path,
    tools_id: str,
    cache_key: str,
) -> bool:
    """Validate a restored cache bundle, re-stamp scope, and export it to output."""
    normalized = _normalize_models(models)
    try:
        if cache_dir.parent.is_symlink() or cache_dir.is_symlink():
            raise ValueError(f"{cache_key}: refusing symlinked cache directory")
        meta_path = cache_dir / CACHE_META_FILE
        _reject_symlinks(meta_path, context=CACHE_META_FILE)
        if not meta_path.is_file() or {p.name for p in cache_dir.iterdir()} != {
            CACHE_META_FILE,
            *(m["key"] for m in normalized),
        }:
            raise ValueError("incomplete or unexpected cache entries")
        meta = json.loads(meta_path.read_text())
        if not isinstance(meta, dict):
            raise ValueError("cache metadata must be a JSON object")
        if (
            meta.get("schema") != CACHE_SCHEMA
            or meta.get("cache_key") != cache_key
            or meta.get("tools_id") != tools_id
            or meta.get("abi") != sysconfig.get_platform()
            or meta.get("models") != normalized
        ):
            raise ValueError("cache metadata does not match requested bundle")

        current_scope = scope()
        expected_compiler = _compiler_env()
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output.parent) as staging_root:
            staging = Path(staging_root) / "export"
            staging.mkdir()
            for model in normalized:
                key = str(model["key"])
                src_dir = cache_dir / key
                dst_dir = staging / key
                _reject_symlinks(src_dir, context=key)
                if "config" in model:
                    names = {"manifest.json", "Vtop", "Vtop__verFiles.dat"}
                    if {p.name for p in src_dir.iterdir()} != names or not all(
                        (src_dir / name).is_file() for name in names
                    ):
                        raise ValueError(f"{key}: unexpected simulator payload")
                shutil.copytree(src_dir, dst_dir, symlinks=False)
                manifest = json.loads((dst_dir / "manifest.json").read_text())
                if not isinstance(manifest, dict):
                    raise ValueError(f"{key}: cached manifest must be a JSON object")
                if not isinstance(manifest.get("files"), dict):
                    raise ValueError(f"{key}: cached manifest files map is malformed")
                if "vlen" in model:
                    _validate_native_cached_model(model, dst_dir, manifest)
                elif "native" in model:
                    _validate_native_benchmark_model(model, dst_dir, manifest)
                else:
                    for name in ("Vtop", "Vtop__verFiles.dat"):
                        if checksum(dst_dir / name) != manifest["files"][name]:
                            raise ValueError(f"{key}/{name}: cached checksum differs")
                    command = manifest["command"]
                    if not isinstance(command, dict):
                        raise ValueError(f"{key}: cached command metadata is malformed")
                    if command.get("compiler", {}) != expected_compiler:
                        raise ValueError(f"{key}: cached compiler flags differ")
                    _validate_cached_model_compiler(key, model, command)
                    if model["config"].get("TOPLEVEL") == "frost":
                        if command != expected_command(model["config"]):
                            raise ValueError(f"{key}: cached make recipe differs")
                    if (
                        source_digest(dst_dir / "Vtop__verFiles.dat", command)
                        != manifest["sources"]
                    ):
                        raise ValueError(f"{key}: cached simulator sources differ")
                    (dst_dir / "Vtop").chmod(0o755)
                manifest["scope"] = current_scope
                (dst_dir / "manifest.json").write_text(json.dumps(manifest) + "\n")

            if output.exists():
                shutil.rmtree(output)
            shutil.move(str(staging), str(output))
        with suppress(Exception):
            print(
                f"Restored cached Verilator bundle ({len(normalized)} models) "
                f"for {cache_key}.",
                flush=True,
            )
        return True
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        subprocess.SubprocessError,
    ) as error:
        with suppress(Exception):
            print(
                f"Verilator model cache miss/rejected ({error}); rebuilding bundle.",
                flush=True,
            )
        if output.exists():
            shutil.rmtree(output)
        return False


def build_or_restore_bundle(
    models: list[dict[str, Any]],
    cache_dir: Path,
    output: Path,
    tools_id: str,
    mode: str,
    cache_keys: list[str],
    cache_hits: list[bool],
    *,
    slots: int = CACHE_SLOTS,
) -> dict[str, Any]:
    """Restore cached slots, compile only missed models, and stage cache saves."""
    normalized = _normalize_models(models)
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True, exist_ok=True)
    save_slots = [False] * slots
    restored_count = 0

    if mode == "models":
        if len(cache_keys) != len(normalized) or len(normalized) > slots:
            raise ValueError(
                f"cache key count ({len(cache_keys)}) does not match models ({len(normalized)})"
            )
        for index, model in enumerate(normalized):
            key_i = cache_keys[index]
            slot_dir = cache_dir / cache_path(key_i)
            hit_i = index < len(cache_hits) and bool(cache_hits[index])
            restored = False
            if hit_i and slot_dir.is_dir():
                stage_dir = cache_dir / f".stage-{index}"
                if restore_cached_bundle([model], slot_dir, stage_dir, tools_id, key_i):
                    model_key = str(model["key"])
                    shutil.move(str(stage_dir / model_key), str(output / model_key))
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    restored = True
                    restored_count += 1
            if not restored:
                build_bundle([model], output)
                if (
                    not hit_i
                    and not slot_dir.is_symlink()
                    and not cache_dir.is_symlink()
                ):
                    save_cached_bundle([model], output, slot_dir, tools_id, key_i)
                    save_slots[index] = True
    elif mode == "bundle":
        if len(cache_keys) != 1:
            raise ValueError(f"bundle cache mode expects 1 key, got {len(cache_keys)}")
        slot_dir = cache_dir / cache_path(cache_keys[0])
        hit_0 = bool(cache_hits) and bool(cache_hits[0])
        restored = False
        if hit_0 and slot_dir.is_dir():
            if restore_cached_bundle(
                normalized, slot_dir, output, tools_id, cache_keys[0]
            ):
                restored = True
                restored_count = len(normalized)
        if not restored:
            if output.exists():
                shutil.rmtree(output)
            output.mkdir(parents=True, exist_ok=True)
            build_bundle(normalized, output)
            if not hit_0 and not slot_dir.is_symlink() and not cache_dir.is_symlink():
                save_cached_bundle(
                    normalized, output, slot_dir, tools_id, cache_keys[0]
                )
                save_slots[0] = True
    else:
        raise ValueError(f"unknown cache mode: {mode!r}")

    result: dict[str, Any] = {
        "restored": restored_count == len(normalized),
        "restored_count": restored_count,
        "built_count": len(normalized) - restored_count,
    }
    for index in range(slots):
        result[f"save_{index}"] = save_slots[index]
    return result


def main() -> None:
    """Run the producer, cache helper, download, or Verilator make recipe."""
    if sys.argv[1] == "verilate":
        verilate(sys.argv[2], sys.argv[3], sys.argv[4:])
    elif sys.argv[1] == "receive":
        receive(json.loads(sys.argv[2]))
    elif sys.argv[1] == "build":
        build_bundle(json.loads(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1] == "action-slots":
        action_slots(sys.argv[2])
    elif sys.argv[1] == "action-summary":
        action_summary(sys.argv[2])
    elif sys.argv[1] == "cache-key":
        print(bundle_cache_key(sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]))
    elif sys.argv[1] == "cache-keys":
        planned = plan_cache_slots(sys.argv[2], json.loads(sys.argv[3]), sys.argv[4])
        print(f"mode={planned['mode']}")
        print("keys=" + json.dumps(planned["keys"], separators=(",", ":")))
        for index in range(CACHE_SLOTS):
            print(f"key_{index}={planned[f'key_{index}']}")
    elif sys.argv[1] == "restore-cache":
        ok = restore_cached_bundle(
            json.loads(sys.argv[2]),
            Path(sys.argv[3]),
            Path(sys.argv[4]),
            sys.argv[5],
            sys.argv[6],
        )
        sys.exit(0 if ok else 1)
    elif sys.argv[1] == "save-cache":
        save_cached_bundle(
            json.loads(sys.argv[2]),
            Path(sys.argv[3]),
            Path(sys.argv[4]),
            sys.argv[5],
            sys.argv[6],
        )
    elif sys.argv[1] == "build-or-restore":
        raw_hits = json.loads(sys.argv[8])
        hits = [str(item).lower() == "true" for item in raw_hits]
        outcome = build_or_restore_bundle(
            json.loads(sys.argv[2]),
            Path(sys.argv[3]),
            Path(sys.argv[4]),
            sys.argv[5],
            sys.argv[6],
            json.loads(sys.argv[7]),
            hits,
        )
        lines = [
            f"restored={'true' if outcome['restored'] else 'false'}",
            *(
                f"save_{index}={'true' if outcome[f'save_{index}'] else 'false'}"
                for index in range(CACHE_SLOTS)
            ),
        ]
        encoded = "\n".join(lines) + "\n"
        if len(sys.argv) > 9:
            out_file = Path(sys.argv[9])
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(encoded, encoding="utf-8")
        else:
            print(encoded, end="")
    else:
        raise ValueError(
            "expected build, build-or-restore, receive, verilate, cache-key, "
            "cache-keys, action-slots, action-summary, restore-cache or save-cache"
        )


if __name__ == "__main__":
    main()
