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
import subprocess
import sys
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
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
CACHE_SCHEMA = "verilator-sim-model-cache-v1"
CACHE_META_FILE = "cache-meta.json"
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
    "tests/rvv_simulator.py",
    "tests/test_riscv_vector_tests.py",
)
CACHE_FULL_TREES = ("hw", "asic/sram")
CACHE_SUFFIX_TREES = ("boards", "verif", "tests/fixtures")
_CACHE_SKIP_DIRS = frozenset({"sim_build", "__pycache__", ".git"})
_RVV_DEFAULT_DDR_BYTES = 8 * 1024 * 1024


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
    # Every top already has --assert. Preserve argument order when other
    # options could consume a value or override the assertion setting.
    if all(
        arg.startswith(("-G", "-D", "+define+"))
        or arg.endswith((".sv", ".v", ".vlt"))
        or arg == "--assert"
        for arg in arguments
    ):
        arguments = [arg for arg in arguments if arg != "--assert"]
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


def compile_command(args: list[str], build_args: str) -> dict:
    """Keep the actual ordered Verilator and C++ options, apart from build paths."""
    # -Mdir is scratch space. Parallel build jobs do not set simulation threads.
    command = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in ("-Mdir", "-j"):
            index += 1
        elif (
            arg != "--assert"
            or arg not in command
            or any(a in args for a in ("--no-assert", "--noassert"))
        ):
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


def build(config: dict[str, str], output: Path) -> None:
    """Export the executable, startup build record and compatibility manifest."""
    directory = TESTS / "sim_build"
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in MAKEFILE_BUILD_VARIABLES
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
    subprocess.run(["make", "clean"], cwd=TESTS, env=env, check=True)
    subprocess.run(["make", str(directory / "Vtop")], cwd=TESTS, env=env, check=True)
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


def build_bundle(models: list[dict], output: Path) -> None:
    """Build each configuration requested by this set of consumers."""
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
        else:
            build(model["config"], directory)


def download(artifact: str) -> None:
    """Retry failed or stalled transfers without reusing partially extracted files."""
    attempts = len(DOWNLOAD_RETRY_DELAYS) + 1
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
                shutil.copytree(directory, STORE, dirs_exist_ok=True)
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
    if os.environ.get("GITHUB_JOB") == "test-testrig-vector":
        shared = request["shared"]
        if (
            len(shared) != 1
            or request["local"]
            or request.get("artifacts") != [f"sim-{shared[0]}"]
        ):
            raise ValueError("vector TestRIG requires its selected simulator artifact")
    # A prior checkout or partial fetch must never supply a missing bundle.
    STORE.mkdir()
    # Bundles contain disjoint model directories, so two transfers can finish
    # independently while keeping the per-artifact retry allowance unchanged.
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as workers:
        list(workers.map(download, request.get("artifacts", [])))
    for key in request["shared"]:
        directory = STORE / key
        record = json.loads((directory / "manifest.json").read_text())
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


def verilator_cache_inputs(
    models: list[dict[str, Any]], root: Path | None = None
) -> list[Path]:
    """Return every checkout file that can affect Verilator model compilation."""
    repo = (ROOT if root is None else root).resolve()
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

    for rel_tree in CACHE_FULL_TREES:
        walk(repo / rel_tree, suffix_filter=None)
    for rel_tree in CACHE_SUFFIX_TREES:
        walk(repo / rel_tree, suffix_filter=SOURCE_SUFFIXES)
    for rel_file in CACHE_BUILD_FILES:
        path = (repo / rel_file).resolve()
        if path.is_file():
            files.add(path)

    tests_dir = repo / "tests"
    for model in models:
        config = model.get("config")
        if not isinstance(config, dict):
            continue
        extra = str(config.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        for token in extra.split():
            if token.startswith(("-", "+")):
                continue
            candidates: list[Path] = []
            if token.startswith("/workspace/"):
                candidates.append(repo / token.removeprefix("/workspace/"))
            raw = Path(token)
            if raw.is_absolute():
                candidates.append(raw)
            else:
                candidates.append(tests_dir / raw)
                candidates.append(repo / raw)
            for candidate in candidates:
                resolved = candidate.resolve()
                if resolved.is_relative_to(repo) and resolved.is_file():
                    files.add(resolved)
                    break

    return sorted(files)


def _normalize_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a deterministic ordering of bundle models for cache keys and metadata."""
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
    repo = (ROOT if root is None else root).resolve()
    env_map = os.environ if env is None else env
    normalized = _normalize_models(models)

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
    # Per-model FROST_VERILATOR_THREADS is hashed inside payload["models"].
    # Retain an explicit caller-level override when provided.
    if env_map.get("FROST_VERILATOR_THREADS", "").strip():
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


def save_cached_bundle(
    models: list[dict[str, Any]],
    source: Path,
    cache_dir: Path,
    tools_id: str,
    cache_key: str,
) -> None:
    """Copy a freshly built bundle and its cache metadata for actions/cache/save."""
    normalized = _normalize_models(models)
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
        meta = json.loads((cache_dir / CACHE_META_FILE).read_text())
        if (
            meta.get("schema") != CACHE_SCHEMA
            or meta.get("cache_key") != cache_key
            or meta.get("tools_id") != tools_id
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
                shutil.copytree(src_dir, dst_dir)
                manifest = json.loads((dst_dir / "manifest.json").read_text())
                if "vlen" in model:
                    _validate_native_cached_model(model, dst_dir, manifest)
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
        print(
            f"Restored cached Verilator bundle ({len(normalized)} models) "
            f"for {cache_key}.",
            flush=True,
        )
        return True
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            f"Verilator model cache miss/rejected ({error}); rebuilding bundle.",
            flush=True,
        )
        if output.exists():
            shutil.rmtree(output)
        return False


def main() -> None:
    """Run the producer, cache helper, download, or Verilator make recipe."""
    if sys.argv[1] == "verilate":
        verilate(sys.argv[2], sys.argv[3], sys.argv[4:])
    elif sys.argv[1] == "receive":
        receive(json.loads(sys.argv[2]))
    elif sys.argv[1] == "build":
        build_bundle(json.loads(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1] == "cache-key":
        print(bundle_cache_key(sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]))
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
    else:
        raise ValueError(
            "expected build, receive, verilate, cache-key, restore-cache or save-cache"
        )


if __name__ == "__main__":
    main()
