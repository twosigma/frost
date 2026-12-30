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
#
# Filelist expansion is adapted from the original frontend checker.
# Copyright 2026 John Goodacre

"""Strict yosys-slang elaboration shared by CI, fast checks, and the manual hook.

Run inside the pinned FROST image. The matrix compiles the full AST;
additional default-top smoke cases import RTLIL with initial blocks omitted. This is
an elaboration check, not a replay of SymbiYosys transformations or solvers.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import fnmatch
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path, PurePosixPath
from typing import TypedDict

from subprocess_workers import bounded_subprocess_workers
import sby_config

ROOT = Path(__file__).resolve().parents[1]
# Wall-clock watchdogs for a stuck tool. Full RTL lowering can be CPU-heavy
# even for one view, and several views or fast test files may run together.
TIMEOUT_SECONDS = 600
SOURCE_PROJECTION_TIMEOUT_SECONDS = 120
UNROLL_LIMIT = 1 << 24
WARNING_ERRORS = (
    "implicit-net",
    "port-width-expand",
    "port-width-trunc",
    "width-trunc",
    "inferred-latch",
    "case-overlap",
    "case-incomplete",
    "unconnected-input-port",
    "shift-count-overflow",
)
PRIMITIVES = ROOT / "tests/slang/xilinx_primitives.sv"
DEFINE_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:=[^\s]*)?$")
TOP_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class ReadUnit:
    """One Yosys read command, with its independent macro environment."""

    options: tuple[str, ...]
    sources: tuple[str, ...]
    blackboxes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlangCase:
    """An elaboration top, source units, and final-top parameter overrides."""

    name: str
    top: str
    units: tuple[ReadUnit, ...]
    parameters: tuple[tuple[str, str], ...] = ()
    abstracts: tuple[str, ...] = ()
    tasks: tuple[str, ...] = ()
    ast_only: bool = True
    source_projection: tuple[Path, Path] | None = None
    staged_files: tuple[tuple[str, Path], ...] = ()


def validate_staged_files(
    staged_files: Sequence[tuple[str, Path]],
) -> tuple[tuple[str, Path], ...]:
    """Validate a staged destination map and reject ambiguous same-basename targets."""
    seen_dest: dict[str, Path] = {}
    seen_basename: dict[str, tuple[str, Path]] = {}
    normalized: list[tuple[str, Path]] = []
    for raw_dest, raw_src in staged_files:
        dest_path = PurePosixPath(raw_dest)
        if (
            not raw_dest
            or dest_path.is_absolute()
            or not dest_path.parts
            or any(part in ("", ".", "..") for part in dest_path.parts)
        ):
            raise ValueError(f"invalid staged destination: {raw_dest!r}")
        dest = dest_path.as_posix()
        resolved = raw_src.resolve()
        if dest in seen_dest:
            raise ValueError(
                f"ambiguous staged destination {dest!r}: {seen_dest[dest]} vs {resolved}"
            )
        basename = dest_path.name
        if basename in seen_basename:
            prev_dest, prev_src = seen_basename[basename]
            raise ValueError(
                f"ambiguous staged basename {basename!r}: "
                f"{prev_dest!r} ({prev_src}) vs {dest!r} ({resolved})"
            )
        seen_dest[dest] = resolved
        seen_basename[basename] = (dest, resolved)
        normalized.append((dest, resolved))
    return tuple(sorted(normalized, key=lambda item: item[0]))


def stage_files(
    staged_files: Sequence[tuple[str, Path]], stage_dir: Path
) -> tuple[tuple[str, ...], dict[Path, Path], dict[str, Path]]:
    """Materialize staged files into stage_dir and return explicit include paths."""
    validated = validate_staged_files(staged_files)
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_by_source: dict[Path, Path] = {}
    staged_by_dest: dict[str, Path] = {}
    include_dirs: list[Path] = [stage_dir]
    seen_dirs: set[Path] = {stage_dir}
    for dest, src in validated:
        if not src.is_file():
            raise FileNotFoundError(f"staged source file does not exist: {src}")
        target = stage_dir / dest
        if target.parent not in seen_dirs:
            target.parent.mkdir(parents=True, exist_ok=True)
            seen_dirs.add(target.parent)
            include_dirs.append(target.parent)
        shutil.copyfile(src, target)
        staged_by_dest[dest] = target
        staged_by_source[src] = target
    return tuple("-I" + str(d) for d in include_dirs), staged_by_source, staged_by_dest


def expand_filelist(filelist: Path, root: Path = ROOT) -> list[str]:
    """Expand nested FROST lists, preserving the first occurrence of each entry."""
    entries: list[str] = []
    seen: set[str] = set()
    active: set[Path] = set()

    def read(path: Path) -> None:
        path = path.resolve()
        if path in active:
            raise ValueError(f"recursive filelist: {path}")
        active.add(path)
        for raw in path.read_text().splitlines():
            line = (
                raw.split("//")[0].split("#")[0].strip().replace("$(ROOT)", str(root))
            )
            if not line:
                continue
            if line.startswith("-f "):
                nested = Path(line[3:].strip())
                read(nested if nested.is_absolute() else path.parent / nested)
                continue
            if line.startswith("+incdir+"):
                line = "-I" + line[len("+incdir+") :]
            if line not in seen:
                seen.add(line)
                entries.append(line)
        active.remove(path)

    read(filelist)
    return entries


def top_cases(root: Path = ROOT) -> list[SlangCase]:
    """Both default tops in synthesis/simulation and all primitive/SRAM combinations."""
    cases = []
    for simulation in (False, True):
        for xilinx, sram, variant in (
            (False, False, "generic"),
            (True, False, "xilinx"),
            (False, True, "sram"),
            (True, True, "both"),
        ):
            for top, filelist in (
                ("cpu_top", "hw/rtl/cpu_top/cpu_top.f"),
                ("platform_top", "hw/rtl/frost.f"),
            ):
                entries = expand_filelist(root / filelist, root)
                options = [x for x in entries if x.startswith("-I")]
                if not simulation:
                    options.append("-DSYNTHESIS")
                if xilinx:
                    options.append("-DFROST_XILINX_PRIMS")
                    entries.append(str(root / PRIMITIVES.relative_to(ROOT)))
                if sram:
                    options.append("-DFROST_SRAM_MACROS")
                    entries += [
                        str(p)
                        for p in sorted((root / "asic/sram").glob("frost_sram_*.sv"))
                    ]
                    entries += [
                        str(p)
                        for p in sorted((root / "asic/sram/macros").glob("*/*.v"))
                    ]
                units = (
                    ReadUnit(
                        tuple(options),
                        tuple(x for x in entries if not x.startswith("-I")),
                    ),
                )
                view = "simulation" if simulation else "synthesis"
                cases.append(SlangCase(f"{view}/{variant}/{top}", top, units))
    return cases


def vector_cases(root: Path = ROOT) -> list[SlangCase]:
    """Check the X3 and opt-in VCU118 FROST instances and the three simulation widths."""
    bases = {case.name: case for case in top_cases(root)}
    common = (("VECTOR", "1"), ("ENABLE_CACHED_TIER", "1"), ("MISALIGNED_HW", "1"))
    board_parameters = common + (
        ("VLEN", "256"),
        ("VECTOR_ADVERTISE", "1"),
        ("USE_BEHAVIORAL_DDR", "0"),
        ("DEBUG_JTAG_TAP", "0"),
        ("RAW_LOOPBACK", "0"),
    )
    hardware = bases["synthesis/xilinx/platform_top"]
    simulation = bases["simulation/generic/platform_top"]
    vcu118_vector_clock = (
        (root / "fpga/common/vcu118_vector_cpu_clock_hz.txt").read_text().strip()
    )
    return [
        replace(
            hardware,
            name="synthesis/xilinx/vector-x3/frost",
            top="frost",
            parameters=board_parameters + (("L1I_CACHE_BYTES", "65536"),),
        ),
        replace(
            hardware,
            name="synthesis/xilinx/vector-vcu118/frost",
            top="frost",
            units=tuple(
                replace(
                    unit, options=(*unit.options, "-DFROST_DDR_CAPACITY_LOG2_BYTES=31")
                )
                for unit in hardware.units
            ),
            parameters=board_parameters
            + (
                ("VECTOR_FP_LANES", "2"),
                ("CLK_FREQ_HZ", vcu118_vector_clock),
                ("L1I_CACHE_BYTES", "32768"),
                ("L2_CACHE_BYTES", "4194304"),
                ("ENABLE_1G_ETH", "1"),
            ),
        ),
        *(
            replace(
                simulation,
                name=f"simulation/generic/vector-v{vlen}/frost",
                top="frost",
                parameters=common + (("VLEN", str(vlen)), ("SIM_FAST_MAINT", "1")),
            )
            for vlen in (128, 256, 512)
        ),
    ]


# Stand-ins for the X3 top's clock primitives and Vivado-generated cores.
X3_BOARD_STUBS = (
    "tests/slang/x3_board_ip.sv",
    "tests/fixtures/jtag_write_model.sv",
    "tests/fixtures/x3/BUFGCE_DIV.sv",
    "tests/fixtures/x3/ddr_subsys_wrapper.sv",
    "verif/cocotb_tests/x3_cpu_clock_gty_wiz.sv",
    "verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv",
)


def x3_board_cases(root: Path = ROOT) -> list[SlangCase]:
    """Check the X3 board top as build.py --no-vector synthesizes it."""
    entries = expand_filelist(root / "boards/x3/x3_frost.f", root)
    options = [x for x in entries if x.startswith("-I")]
    options += ["-DSYNTHESIS", "-DFROST_XILINX_PRIMS", "-DFROST_X3_NIC_GTY"]
    sources = [x for x in entries if not x.startswith("-I")]
    sources.append(str(root / PRIMITIVES.relative_to(ROOT)))
    sources += [str(root / stub) for stub in X3_BOARD_STUBS]
    return [
        SlangCase(
            "synthesis/xilinx/scalar-x3/x3_frost",
            "x3_frost",
            (ReadUnit(tuple(options), tuple(sources)),),
            parameters=(("VECTOR", "0"), ("VECTOR_ADVERTISE", "0")),
        )
    ]


def rvy_board_cases(root: Path = ROOT) -> list[SlangCase]:
    """Return the X3 FROST instances of the RVY builds, vector unit included.

    The RVY build defines FROST_RVY=1; the Zyhybrid build (build.py
    --rvy-hybrid) defines FROST_RVY_HYBRID=1 as well.
    """
    x3 = vector_cases(root)[0]
    return [
        replace(
            x3,
            name=f"synthesis/xilinx/{variant}-x3/frost",
            units=tuple(
                replace(unit, options=(*unit.options, *defines)) for unit in x3.units
            ),
        )
        for variant, defines in (
            ("rvy", ("-DFROST_RVY=1",)),
            ("rvy-hybrid", ("-DFROST_RVY=1", "-DFROST_RVY_HYBRID=1")),
        )
    ]


# Additional simulation roots alongside the complete CPU/platform views.
SIMULATION_MODULES = (
    "misprediction_flush_controller",
    "frontend_validity_tracker",
    "cached_tier_adapter",
    "data_mem_request_router",
    "csr_file",
    "immu",
    "fetch_btb_2w",
    "fetch_dir_4b",
    "fetch_parcel_queue",
    "fetch_pc_decoupled",
    "if_stage",
    "pd_stage",
    "load_queue",
    "coherence_l1d",
    "lq_l0_cache",
    "reorder_buffer",
    "debug_module",
    "fetch_provider",
    "cpu_memory_fabric",
    "axi_behavioral_memory",
    "frost_cache",
    "line_port_arbiter",
    "aplic",
    "nic_csr",
)


def simulation_module_cases() -> list[SlangCase]:
    """Gate additional module roots alongside the complete CPU/platform views."""
    cases = []
    for base in top_cases():
        if not base.name.startswith("simulation/") or base.top != "platform_top":
            continue
        variant = base.name.split("/")[1]
        cases += [
            replace(base, name=f"simulation-module/{variant}/{top}", top=top)
            for top in SIMULATION_MODULES
        ]
    return cases


def formal_cases(
    root: Path = ROOT, *, readers_of: frozenset[str] | None = None
) -> list[SlangCase]:
    """Extract actual .sby read/define/top views; deduplicate identical inputs.

    Preserve per-read FORMAL/SYNTHESIS and persistent read/verilog_defines
    settings. Replay final-top chparam settings only. Secondary-module
    rewrites, deletes, renames, cutpoints, and solver commands are not replayed.
    Replay explicit typed blackboxes. Deleted child types use their real
    interfaces as blackboxes, and so does an RTL module copied in from a
    stashed design under its own name. For focused audits, readers_of restricts the
    scan to SBY files staging at least one of the given source basenames.
    """
    formal = root / "formal"

    @cache
    def input_paths(
        files: tuple[tuple[str, str], ...],
    ) -> tuple[tuple[str, Path], ...]:
        return validate_staged_files([(dest, formal / path) for dest, path in files])

    cases: dict[tuple[object, ...], SlangCase] = {}
    for sby in sorted(formal.glob("*.sby")):
        if readers_of is not None and readers_of.isdisjoint(
            re.findall(r"[\w.]+\.sv\b", sby.read_text())
        ):
            continue
        source = sby_config.source(sby)
        projection = sby_config.store_completion_cone_helper(sby)
        for task in source.tasks:
            config = source.task(task)
            name = task or "default"
            staged_files = input_paths(tuple(config.files.items()))
            filemap = dict(staged_files)
            source_projection = (
                (projection, filemap["tomasulo_wrapper.sv"]) if projection else None
            )
            persistent: list[str] = []
            units: list[ReadUnit] = []
            parameters: dict[str, dict[str, str]] = defaultdict(dict)
            abstracts: set[str] = set()
            top = ""
            # A script that resets the design (the primitive-twin comparisons
            # read the module twice) holds one view per segment.
            segments: list[tuple[str, list[ReadUnit], dict, set[str]]] = []
            # The commands as Yosys parses them, included scripts too.
            for words in config.commands(sby.parent):
                line = " ".join(words)
                if not words:
                    continue
                if words[:2] == ["design", "-reset"]:
                    if units and top:
                        segments.append((top, units, parameters, abstracts))
                    units, parameters, abstracts, top = [], defaultdict(dict), set(), ""
                    continue
                if words[0] == "read" and "-define" in words:
                    persistent += [
                        "-D" + v for v in words[words.index("-define") + 1 :]
                    ]
                    continue
                if words[0] == "verilog_defines":
                    i = 1
                    while i < len(words):
                        if words[i] == "-D":
                            persistent.append("-D" + words[i + 1])
                            i += 2
                        elif words[i].startswith("-D"):
                            persistent.append(words[i])
                            i += 1
                        else:
                            raise ValueError(
                                f"{sby}:{name}: unsupported define: {line}"
                            )
                    continue
                if words[0] in ("read", "read_verilog", "read_slang"):
                    is_slang = words[0] == "read_slang"
                    options = [
                        "-DYOSYS",
                        *(["-DFORMAL"] if "-formal" in words else []),
                        *(
                            []
                            if (
                                "--no-synthesis-define" in words
                                if is_slang
                                else ("-formal" in words or "-nosynthesis" in words)
                            )
                            else ["-DSYNTHESIS"]
                        ),
                        *persistent,
                    ]
                    sources = []
                    blackboxes = []
                    slang_params: dict[str, str] = {}
                    i = 1
                    while i < len(words):
                        word = words[i]
                        if is_slang and word in ("--top", "-top"):
                            top = words[i + 1]
                            i += 2
                            continue
                        if is_slang and word == "--blackboxed-module":
                            blackboxes.append(words[i + 1])
                            i += 2
                            continue
                        if is_slang and word == "-G":
                            pname, pval = words[i + 1].split("=", 1)
                            slang_params[pname] = pval
                            i += 2
                            continue
                        if is_slang and word.startswith("-G"):
                            pname, pval = word[2:].split("=", 1)
                            slang_params[pname] = pval
                            i += 1
                            continue
                        if word in ("-D", "-I"):
                            options.append(word + words[i + 1])
                            i += 2
                            continue
                        if word.startswith(("-D", "-I")):
                            options.append(word)
                        elif word == "+/xilinx/cells_sim.v":
                            # A Slang unit may already have read the pin declarations
                            # before Yosys supplies their implementations.
                            pins = str(root / PRIMITIVES.relative_to(ROOT))
                            if not any(pins in unit.sources for unit in units):
                                sources.append(pins)
                        elif word in filemap:
                            sources.append(str(filemap[word]))
                        elif word not in (
                            (
                                "--single-unit",
                                "--no-synthesis-define",
                                "--ignore-assertions",
                            )
                            if is_slang
                            else (
                                "-formal",
                                "-sv",
                                "-noautowire",
                                "-noblackbox",
                                "-lib",
                                "-nosynthesis",
                            )
                        ):
                            raise ValueError(
                                f"{sby}:{name}: unsupported read argument: {word}"
                            )
                        i += 1
                    if slang_params and top:
                        parameters[top].update(slang_params)
                    if sources:
                        units.append(
                            ReadUnit(
                                tuple(dict.fromkeys(options)),
                                tuple(sources),
                                tuple(blackboxes),
                            )
                        )
                elif words[0] == "chparam":
                    for i, word in enumerate(words):
                        if word == "-set":
                            parameters[words[-1]][words[i + 1]] = words[i + 2]
                elif words[0] in ("prep", "hierarchy") and "-top" in words:
                    top = words[words.index("-top") + 1]
                elif words[:2] == ["design", "-copy-from"] and "-as" in words:
                    # An RTL module copied in under its own name from a
                    # stashed design was read in that design's view (an
                    # earlier segment). Where this view does not read its
                    # source, it is a typed black box, as a deleted child is.
                    module = words[words.index("-as") + 1]
                    if (
                        module == words[-1]
                        and len(list((root / "hw/rtl").rglob(module + ".sv"))) == 1
                        and not any(
                            Path(s).stem == module for u in units for s in u.sources
                        )
                    ):
                        abstracts.add(module)
                elif words[0] == "delete":
                    abstracts.update(
                        w[2:].lstrip("*")
                        for w in words[1:]
                        if w.startswith("t:") and not w[2:].startswith("$")
                    )
            segments.append((top, units, parameters, abstracts))
            for index, (top, units, parameters, abstracts) in enumerate(segments):
                if not units or not top:
                    raise ValueError(f"{sby}:{name}: missing read sets or top")
                case = SlangCase(
                    f"formal/{sby.stem}/{name}"
                    + (f"/{index + 1}" if len(segments) > 1 else ""),
                    top,
                    tuple(units),
                    tuple(sorted(parameters[top].items())),
                    tuple(sorted(abstracts)),
                    (f"{sby.name}:{name}",),
                    source_projection=source_projection,
                    staged_files=staged_files,
                )
                key = (
                    case.top,
                    case.units,
                    case.parameters,
                    case.abstracts,
                    case.source_projection,
                    case.staged_files,
                )
                if key in cases:
                    cases[key] = replace(
                        cases[key], tasks=cases[key].tasks + case.tasks
                    )
                else:
                    cases[key] = case
    return list(cases.values())


class SlangResult(TypedDict):
    """One complete frontend outcome, without filtered errors."""

    name: str
    tasks: tuple[str, ...]
    returncode: int
    seconds: float
    errors: list[str]
    output: str


def run_case(case: SlangCase, yosys: str = "yosys") -> SlangResult:
    """Run the pinned frontend; every nonzero exit fails, with no error waivers."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="frost-slang-") as directory:
        temp = Path(directory)
        staged_includes: tuple[str, ...] = ()
        staged_by_source: dict[Path, Path] = {}
        if case.staged_files:
            staged_includes, staged_by_source, _ = stage_files(
                case.staged_files, temp / "stage"
            )
        projected_include: tuple[str, ...] = ()
        if case.source_projection is not None:
            helper, wrapper_source = case.source_projection
            subprocess.run(
                [sys.executable, str(helper), str(wrapper_source)],
                cwd=temp,
                check=True,
                timeout=SOURCE_PROJECTION_TIMEOUT_SECONDS,
            )
            projected_include = ("-I" + str(temp),)
        options = [
            "--error-limit=0",
            f"--unroll-limit={UNROLL_LIMIT}",
            "--no-synthesis-define",
            "--top",
            case.top,
        ]
        # These promotions were audited for production tops. Proof harnesses
        # deliberately use partial ports and narrow abstract geometries.
        if case.name.startswith(("synthesis/", "lower/")):
            options += ["-Werror=" + group for group in WARNING_ERRORS]
        if case.ast_only:
            options.append("--ast-compilation-only")
        else:
            # Import RTLIL processes without the much more expensive proc pass.
            options += ["--no-proc", "--best-effort-hierarchy", "--ignore-initial"]
        if case.tasks:
            options += ["--define-system-task", "function bit $initstate()"]
        if case.top == "async_fifo":
            # Yosys supplies $global_clock. Slang requires a standard global
            # clocking scope, so give the unchanged DUT a containing scope.
            wrapper = temp / "global_clock.sv"
            parameters = ", ".join(f".{k}({v})" for k, v in case.parameters)
            wrapper.write_text(
                "module frost_slang_global_clock;\nlogic clk;\n"
                "global clocking @(posedge clk); endclocking\n"
                f"async_fifo #({parameters}) dut ();\nendmodule\n"
            )
            options[options.index("--top") + 1] = "frost_slang_global_clock"
            options.append(str(wrapper))
        for name, value in () if case.top == "async_fifo" else case.parameters:
            if value.isdigit() and int(value) > 2147483647:
                value = "64'd" + value
            options.append(f"-G{name}={value}")
        for i, unit in enumerate(case.units):
            # Slang reads blackbox options at the design level.
            for module in unit.blackboxes:
                options += ["--blackboxed-module", module]
            resolved_sources = tuple(
                str(staged_by_source.get(Path(src).resolve(), src))
                if staged_by_source
                else src
                for src in unit.sources
            )
            if not case.tasks:
                options += [
                    *projected_include,
                    *staged_includes,
                    *unit.options,
                    *resolved_sources,
                ]
                continue
            path = temp / f"unit{i}.f"
            path.write_text(
                shlex.join(
                    (
                        *projected_include,
                        *staged_includes,
                        *unit.options,
                        *resolved_sources,
                    )
                )
                + "\n"
            )
            options += ["-C", str(path)]
        for module in case.abstracts:
            # The word multiplier shares its source file with the full multiplier.
            filename = "multiplier.sv" if module == "mul_low_half" else module + ".sv"
            sources = list((ROOT / "hw/rtl").rglob(filename))
            if len(sources) != 1:
                raise ValueError(
                    f"{case.name}: cannot resolve abstracted module {module}"
                )
            # The proof deletes this type. Use its actual parameter/port types
            # while leaving its implementation outside this read-set check.
            options += ["--blackboxed-module", module]
            if not any(str(sources[0]) in u.sources for u in case.units):
                # A typed empty module avoids elaborating dependencies of a
                # proof's deliberately removed child in compiler-only mode.
                source = re.sub(
                    r"/\*.*?\*/|//[^\n]*", "", sources[0].read_text(), flags=re.S
                )
                start = source.index("module " + module)
                end = source.index(";", start) + 1
                interface = temp / (module + ".sv")
                interface.write_text(source[start:end] + "\nendmodule\n")
                if not case.tasks:
                    options.append(str(interface))
                    continue
                # A proof's read sets are separate units, each with its own
                # defines. The interface takes this view's defines, so ports
                # under `ifdef are those the view's instances connect.
                defines = dict.fromkeys(
                    option
                    for unit in case.units
                    for option in unit.options
                    if option.startswith("-D")
                )
                path = temp / (module + ".f")
                path.write_text(shlex.join((*defines, str(interface))) + "\n")
                options += ["-C", str(path)]
        command_file = temp / "options.f"
        command_file.write_text(shlex.join(options) + "\n")
        script = "read_slang -f " + str(command_file)
        if not case.ast_only:
            script += "; stat"
        result = subprocess.run(
            [yosys, "-Q", "-T", "-p", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
        output = result.stdout + result.stderr
        errors = sorted(
            {line for line in output.splitlines() if re.search(r"\berror:", line, re.I)}
        )
        if result.returncode and not errors:
            errors = [f"yosys exited with status {result.returncode}", output[-3000:]]
        return {
            "name": case.name,
            "tasks": case.tasks,
            "returncode": result.returncode,
            "seconds": time.monotonic() - started,
            "errors": errors,
            "output": output,
        }


def normalize_define(raw: str) -> tuple[str, ...]:
    """Normalize a CLI macro define (``FOO``, ``-DFOO=1``, or ``+define+A+B``)."""
    token = raw.strip()
    if not token:
        raise ValueError("empty --define value")
    if token.startswith("+define+"):
        parts = token[len("+define+") :].split("+")
        if not parts or any(not DEFINE_TOKEN_RE.fullmatch(part) for part in parts):
            raise ValueError(f"invalid --define value: {raw!r}")
        return tuple(f"-D{part}" for part in parts)
    body = token[2:] if token.startswith("-D") else token
    if not DEFINE_TOKEN_RE.fullmatch(body):
        raise ValueError(f"invalid --define value: {raw!r}")
    return (f"-D{body}",)


def apply_extra_defines(case: SlangCase, defines: Sequence[str]) -> SlangCase:
    """Append normalized ``-D`` options to every ReadUnit of a SlangCase."""
    normalized: list[str] = []
    for raw in defines:
        normalized.extend(normalize_define(raw))
    if not normalized:
        return case
    return replace(
        case,
        units=tuple(
            replace(unit, options=tuple(dict.fromkeys((*unit.options, *normalized))))
            for unit in case.units
        ),
    )


def profile_top_cases(top: str, root: Path = ROOT) -> list[SlangCase]:
    """Build strict generic synthesis, simulation, and lower views for one top."""
    top_name = top.strip()
    if not TOP_NAME_RE.fullmatch(top_name):
        raise ValueError(f"invalid --top module name: {top!r}")
    filelist = "hw/rtl/cpu_top/cpu_top.f" if top_name == "cpu_top" else "hw/rtl/frost.f"
    entries = expand_filelist(root / filelist, root)
    includes = tuple(x for x in entries if x.startswith("-I"))
    sources = tuple(x for x in entries if not x.startswith("-I"))
    synth_unit = ReadUnit((*includes, "-DSYNTHESIS"), sources)
    sim_unit = ReadUnit(includes, sources)
    return [
        SlangCase(f"synthesis/generic/{top_name}", top_name, (synth_unit,)),
        SlangCase(f"simulation/generic/{top_name}", top_name, (sim_unit,)),
        SlangCase(f"lower/generic/{top_name}", top_name, (synth_unit,), ast_only=False),
    ]


def check(
    *,
    patterns: list[str] | None = None,
    report: Path | None = None,
    lower: bool = False,
    extra_defines: Sequence[str] | None = None,
    top: str | None = None,
    workers: int | None = None,
) -> int:
    """Run selected cases; missing Yosys/read_slang is a hard failure."""
    yosys = shutil.which("yosys")
    if yosys is None:
        raise RuntimeError(
            "yosys is missing; run through ./scripts/frost.py in the FROST image"
        )
    if top is not None:
        cases = profile_top_cases(top)
    else:
        cases = top_cases() + vector_cases() + x3_board_cases() + rvy_board_cases()
        cases += simulation_module_cases() + formal_cases()
        cases += [
            replace(c, name=c.name.replace("synthesis/", "lower/"), ast_only=False)
            for c in top_cases()
            if c.name.startswith("synthesis/generic/")
        ]
    if lower:
        cases = [replace(c, ast_only=False) for c in cases]
    if patterns:
        cases = [
            c for c in cases if any(fnmatch.fnmatchcase(c.name, p) for p in patterns)
        ]
    if not cases:
        raise ValueError("no slang cases selected")
    if extra_defines:
        cases = [apply_extra_defines(case, extra_defines) for case in cases]
    max_workers = bounded_subprocess_workers(4) if workers is None else max(1, workers)
    if max_workers > 1 and len(cases) > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(cases))) as pool:
            results = list(pool.map(lambda c: run_case(c, yosys), cases))
    else:
        results = [run_case(case, yosys) for case in cases]
    for result in results:
        if result["returncode"] or result["errors"]:
            print(f"{result['name']}: FAILED", flush=True)
            print("\n".join(result["errors"]), flush=True)
    if report:
        report.write_text(json.dumps(results, indent=2) + "\n")
    failures = sum(bool(r["returncode"] or r["errors"]) for r in results)
    seconds = sum(float(r["seconds"]) for r in results)
    print(
        f"yosys-slang: {len(results) - failures}/{len(results)} cases passed in {seconds:.2f}s",
        flush=True,
    )
    return int(failures != 0)


def main() -> int:
    """Run the shared checker CLI with optional case selection and JSON evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", help="case glob (repeatable)")
    parser.add_argument(
        "--top",
        default=None,
        help="elaborate a single profile top (generic synthesis, simulation, and lower)",
    )
    parser.add_argument(
        "--define",
        action="append",
        help="macro define added to read_slang options (repeatable)",
    )
    parser.add_argument(
        "--lower", action="store_true", help="also import RTLIL for selected cases"
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="write per-case diagnostics and elapsed times as JSON",
    )
    args = parser.parse_args()
    try:
        return check(
            patterns=args.case,
            report=args.report,
            lower=args.lower,
            extra_defines=args.define,
            top=args.top,
        )
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"yosys-slang: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
