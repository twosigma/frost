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

"""Compare every selected elaborated module in the production synthesis views.

Preparation elaborates each hierarchy with both readers, without running a
full synthesis. Proof jobs consume those exact designs and expose child ports
to prove each module separately. Unsupported models and unfinished proofs fail.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import resource
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slang_frontend import PRIMITIVES, UNROLL_LIMIT, top_cases
from test_run_yosys import YosysRunner
from test_run_yosys import module_variants
from test_yosys_equivalence import (
    ELABORATION_SECONDS,
    LOWERING_SECONDS,
    MEMORY_LIMIT_BYTES,
    PROVE_SECONDS,
    prove,
    run_yosys,
)
from yosys_equivalence_shards import (
    proof_matrix,
    run_shard,
    verify_shard_evidence,
)

ROOT = Path(__file__).resolve().parents[1]
TOP = "platform_top"
# Extraction for each frontend, then the proof: collection and optional state
# mapping for each frontend, ordinary equivalence and, when needed, the two SAT
# stages of the direct transition miter. A retry runs within the same time.
CASE_SECONDS = 2 * LOWERING_SECONDS + PROVE_SECONDS


@dataclass(frozen=True)
class View:
    """A source view and the parameters of its real integration top."""

    sources: str
    parameters: tuple[tuple[str, str], ...] = ()
    defines: tuple[str, ...] = ()


VIEWS = {
    "generic": View("generic"),
    "pa37": View("generic", defines=("-DFROST_DDR_CAPACITY_LOG2_BYTES=37",)),
    "xilinx": View(
        "xilinx", (("ENABLE_CACHED_TIER", "1"), ("USE_BEHAVIORAL_DDR", "0"))
    ),
    "asic": View(
        "sram",
        (
            ("ENABLE_CACHED_TIER", "1"),
            ("USE_BEHAVIORAL_DDR", "0"),
            ("L2_CACHE_BYTES", "262144"),
            ("MEM_SIZE_BYTES", "262144"),
            ("MAC_CLOCKS_SHARED", "0"),
            ("RAW_LOOPBACK", "0"),
        ),
    ),
    # The default synthesis tops disable the vector unit. Include its shipping
    # width so normalization and vector executor expressions are checked too.
    "vector": View("generic", (("VECTOR", "1"), ("VLEN", "256"))),
}
EMPTY_MONITORS = {"axi_checker", "axil_checker"}


def checked_run(
    directory: Path, name: str, commands: list[str], cwd: Path, seconds: int
) -> None:
    """Run a bounded tool step, preserving failures and complete diagnostics."""
    status, tail = run_yosys(directory, name, commands, cwd, seconds)
    if status:
        raise RuntimeError(f"{directory.name}/{name}: exit {status}\n{tail}")


def slang_filetask_sources(sources: tuple[str, ...], directory: Path) -> list[str]:
    """Explicitly convert packed filenames to strings for slang's file-task API.

    This is the implicit conversion of $readmemh's filename argument. Native
    Yosys requires packed filename parameters; slang's importer requires a
    string argument. Preserve the initial blocks and all circuit expressions.
    Line directives keep the source inventory tied to the original files.
    """
    filenames = {
        "tdp_bram_dc_byte_en.sv",
        "sdp_dist_ram_init.sv",
        "sdp_block_ram_dc_init.sv",
    }
    converted = []
    for source in sources:
        path = Path(source)
        if path.name not in filenames:
            converted.append(source)
            continue
        text = path.read_text()
        projected, count = re.subn(
            r"(\$readmemh\(\s*)(INIT_FILE)(\s*,)", r"\1string'(\2)\3", text
        )
        if not count:
            raise ValueError(f"{source}: filename conversion no longer matches")
        target = directory / path.name
        target.write_text(f'`line 1 "{source}" 0\n' + projected)
        converted.append(str(target))
    return converted


def sram_interfaces(directory: Path, root: Path) -> Path:
    """Use the ASIC flow's Liberty pins, excluding the simulation-only SRAM models."""
    libraries = sorted((root / "asic/sram/macros").glob("*/*.lib"))
    if not libraries:
        raise ValueError("no SRAM Liberty interfaces found")
    target = directory / "sram_cells.v"
    checked_run(
        directory,
        "sram_interfaces",
        [
            *(f"read_liberty -lib {library}" for library in libraries),
            f"write_verilog -blackboxes -noattr {target}",
        ],
        root / "tests",
        ELABORATION_SECONDS,
    )
    by_name = {library.stem: library for library in libraries}

    def source_header(match: re.Match[str]) -> str:
        library = by_name[match[1]]
        return f'`line 1 "{library}" 0\n(* blackbox *)\n' + match[0]

    text, count = re.subn(r"(?m)^module\s+([\w$]+)", source_header, target.read_text())
    if count != len(libraries):
        raise ValueError("SRAM Liberty cells and exported pin interfaces differ")
    target.write_text(text)
    return target


def xilinx_boundary_commands() -> list[str]:
    """Keep parameter-specialized vendor cells opaque after hierarchy elaboration."""
    names = re.findall(r"\bmodule\s+(\w+)", PRIMITIVES.read_text())
    selection = " ".join(
        "=" + pattern for name in names for pattern in module_variants(name).split()
    )
    return [f"blackbox {selection}", f"setattr -mod -unset whitebox {selection}"]


def read_commands(
    directory: Path, view: str, runner: YosysRunner
) -> dict[str, list[str]]:
    """Use original SystemVerilog for slang and the synthesis conversion for native."""
    config = VIEWS[view]
    (unit,) = next(
        case.units
        for case in top_cases(runner.root_dir)
        if case.name == f"synthesis/{config.sources}/{TOP}"
    )
    # Match the production sv2v invocation, which does not define YOSYS.
    conversion_options = [*unit.options, *config.defines]
    # read_verilog defines YOSYS automatically. Give slang the identical view,
    # including the memories' synthesis-specific initialization branches.
    options = [*conversion_options, "-DYOSYS"]
    native_sources = runner.parse_filelist(runner.filelist)
    slang_sources = list(unit.sources)
    native_dir = directory / "native"
    conversion_started = time.monotonic()
    native_sources = runner.convert_sv2v_sources(
        native_sources, native_dir, " ".join(conversion_options), ELABORATION_SECONDS
    )
    (directory / "conversion.json").write_text(
        json.dumps({"seconds": round(time.monotonic() - conversion_started, 3)}) + "\n"
    )
    if config.sources == "sram":
        pins = str(sram_interfaces(native_dir, runner.root_dir))
        native_sources += [
            p for p in unit.sources if "/asic/sram/" in p and "/macros/" not in p
        ] + [pins]
        slang_sources = [p for p in slang_sources if "/asic/sram/macros/" not in p] + [
            pins
        ]
    native = [
        f"read_verilog -sv -defer {' '.join(options)} {source}"
        for source in native_sources
    ]
    if config.sources == "xilinx":
        native[:0] = [
            "read_verilog -lib +/xilinx/cells_sim.v +/xilinx/cells_xtra.v",
            "blackbox =*",
            "setattr -mod -unset whitebox =*",
        ]
    native += [
        f"chparam -set {name} {value} {TOP}" for name, value in config.parameters
    ]
    args = directory / "slang/read_slang.f"
    args.write_text(
        shlex.join(
            (
                "--top",
                TOP,
                "--no-synthesis-define",
                "--no-proc",
                "--best-effort-hierarchy",
                f"--unroll-limit={UNROLL_LIMIT}",
                *(f"-G{name}={value}" for name, value in config.parameters),
                *options,
                *slang_filetask_sources(tuple(slang_sources), directory / "slang"),
            )
        )
        + "\n"
    )
    return {"native": native, "slang": [f"read_slang -f {args}"]}


def original_name(name: str, attributes: dict[str, str]) -> str:
    """Recover the source module name independently of specialization naming."""
    if "hdlname" in attributes:
        return attributes["hdlname"].split()[0]
    if name.startswith("$paramod"):
        return name.split("\\", 2)[1]
    return name.split("$")[0]


def module_graph(path: Path, *, cwd: Path | None = None) -> dict[str, dict[str, Any]]:
    """Keep source identity, external boundaries and user-module instance edges.

    Relative source paths use the elaborator's working directory, which can
    differ from the project root used to classify them. Absolute paths keep
    their original base. The default matches production elaboration in tests/.
    """
    source_base = ROOT / "tests" if cwd is None else cwd
    modules = {m["name"]: m for m in json.loads(path.read_text())["modules"]}
    boundaries = json.loads(path.with_name("boundaries.json").read_text())["modules"]
    graph = {}
    for name, module in modules.items():
        attrs = module.get("attributes", {})
        children = {
            cell["name"]: sort["type"]
            for sort in module.get("cell_sorts", [])
            if sort["type"] in modules
            for cell in sort["cells"]
        }
        source = attrs.get("src", "").split(":", 1)[0]
        source_path = Path(source)
        if source:
            if not source_path.is_absolute():
                source_path = source_base / source_path
            source_path = source_path.resolve()
            if source_path.is_relative_to(ROOT):
                source = source_path.relative_to(ROOT).as_posix()
            elif source_path.parent.name == "xilinx" and source_path.name in (
                "cells_sim.v",
                "cells_xtra.v",
            ):
                source = "yosys/xilinx/" + source_path.name
            else:
                raise ValueError(f"unexpected external source: {source_path}")
        original = original_name(name, attrs)
        boundary = boundaries.get(name)
        if original in EMPTY_MONITORS:
            if (
                boundary is None
                or boundary["cells"]
                or any(
                    port["direction"] != "input" for port in boundary["ports"].values()
                )
            ):
                raise ValueError(
                    f"{name}: synthesis monitor is not empty and input-only"
                )
        graph[name] = {
            "module": original,
            "source": source,
            "blackbox": bool(int(attrs.get("blackbox", "0"), 2)),
            "children": children,
            "child_parameters": {
                cell["name"]: cell.get("parameters", {})
                for sort in module.get("cell_sorts", [])
                if sort["type"] in modules
                for cell in sort["cells"]
            },
            "parameters": boundary.get("parameter_default_values", {})
            if boundary
            else {},
            "cell_count": sum(
                len(sort["cells"]) for sort in module.get("cell_sorts", [])
            ),
        }
    return graph


def canonical_child_path(path: str) -> str:
    """Drop unindexed anonymous generate scopes, preserving loop indices and leaves."""
    *scopes, leaf = path.split(".")
    return ".".join(
        [scope for scope in scopes if not re.fullmatch(r"genblk[0-9]+", scope)] + [leaf]
    )


def paired_children(
    native: dict[str, str], slang: dict[str, str], instance: str
) -> dict[str, tuple[str, str]]:
    """Match exact paths first, then unique paths without anonymous if/else levels."""
    matched = {name: (name, name) for name in sorted(native.keys() & slang.keys())}
    matched_canonical = {canonical_child_path(name) for name in matched}
    unmatched = []
    for children in (native, slang):
        names = {}
        for name in sorted(children.keys() - matched.keys()):
            canonical = canonical_child_path(name)
            if canonical in names or canonical in matched_canonical:
                raise ValueError(
                    f"{instance}: ambiguous canonical child path {canonical}"
                )
            names[canonical] = name
        unmatched.append(names)
    ref, impl = unmatched
    if ref.keys() != impl.keys():
        raise ValueError(f"{instance}: child instances disagree between readers")
    return matched | {name: (ref[name], impl[name]) for name in sorted(ref)}


def paired_modules(
    native: dict[str, Any], slang: dict[str, Any]
) -> list[dict[str, Any]]:
    """Visit every reachable specialization pair and reject structural disagreements."""
    pairs = []
    seen: set[tuple[str, str]] = set()

    def visit(lhs: str, rhs: str, instance: str) -> None:
        if (lhs, rhs) in seen:
            return
        seen.add((lhs, rhs))
        ref, impl = native[lhs], slang[rhs]
        children = paired_children(ref["children"], impl["children"], instance)
        monitor = ref["module"] in EMPTY_MONITORS
        if ref["module"] != impl["module"] or (
            ref["blackbox"] != impl["blackbox"] and not monitor
        ):
            raise ValueError(f"{instance}: module identity or blackbox disagreement")
        if ref["blackbox"] or monitor:
            # Only external cell libraries may be proof boundaries. User RTL
            # cannot disappear behind an added blackbox attribute.
            if not (
                monitor
                or ref["source"].startswith("asic/sram/macros/")
                or ref["source"] == "tests/slang/xilinx_primitives.sv"
                or ref["source"].startswith("yosys/xilinx/")
            ):
                raise ValueError(f"{instance}: unexpected blackbox {ref['module']}")
            if ref.get("cell_count", 0) or impl.get("cell_count", 0):
                raise ValueError(f"{instance}: external boundary has circuit cells")
        ident = hashlib.sha256(f"{lhs}\n{rhs}".encode()).hexdigest()[:16]
        pairs.append(
            dict(
                id=f"{ref['module']}-{ident}",
                module=ref["module"],
                source=impl["source"],
                native=lhs,
                slang=rhs,
                instance=instance,
                boundary=ref["blackbox"] or monitor,
                monitor=monitor,
                cell_renames={
                    frontend: {
                        names[index]: canonical
                        for canonical, names in children.items()
                        if names[index] != canonical
                    }
                    for index, frontend in enumerate(("native", "slang"))
                },
                monitors=[
                    child
                    for child, (ref_child, _) in children.items()
                    if native[ref["children"][ref_child]]["module"] in EMPTY_MONITORS
                ],
                children=[
                    f"{native[ref['children'][ref_child]]['module']}-"
                    + hashlib.sha256(
                        f"{ref['children'][ref_child]}\n{impl['children'][impl_child]}".encode()
                    ).hexdigest()[:16]
                    for _, (ref_child, impl_child) in sorted(children.items())
                ],
            )
        )
        for child, (ref_child, impl_child) in sorted(children.items()):
            module = ref["children"][ref_child]
            peer = impl["children"][impl_child]
            if (
                native[module]["blackbox"]
                and native[module]["module"] not in EMPTY_MONITORS
            ):
                defaults = native[module].get("parameters", {})
                parameter_sets = [
                    defaults | ref.get("child_parameters", {}).get(ref_child, {}),
                    defaults | impl.get("child_parameters", {}).get(impl_child, {}),
                ]
                normalized = [
                    {
                        key: value.lstrip("0") or "0"
                        if re.fullmatch("[01xz]+", value)
                        else value
                        for key, value in values.items()
                    }
                    for values in parameter_sets
                ]
                if normalized[0] != normalized[1]:
                    raise ValueError(
                        f"{instance}/{child}: external cell parameters disagree"
                    )
            visit(module, peer, f"{instance}/{child}")

    visit(TOP, TOP, TOP)
    return pairs


def changed_sources(base: str | None) -> set[str] | None:
    """Use a complete pass for source-list, package, include or checker changes."""
    if base is None:
        return None
    result = subprocess.run(
        ["git", "diff", "--no-renames", "-z", "--name-only", base, "HEAD", "--"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    paths = set(result.stdout.split("\0")) - {""}
    if any(
        path.endswith((".f", ".svh", ".vh"))
        or path.startswith(
            (
                "asic/",
                ".github/workflows/yosys-equivalence",
                "tests/slang/",
                "tests/yosys_slang_equiv",
                "tests/slang_frontend",
                "tests/yosys_equivalence_shards",
                "tests/fixtures/ci_yosys_equivalence_shards",
            )
        )
        or path
        in (
            "Dockerfile",
            ".dockerignore",
            "docker_entrypoint.py",
            "scripts/prepare_sail.py",
            "scripts/frost.py",
            "tests/test_yosys_equivalence.py",
            "tests/test_run_yosys.py",
            "tests/sby_config.py",
            "tests/ci_reuse.py",
        )
        or path.endswith("_pkg.sv")
        or (
            path.endswith((".sv", ".v"))
            and (ROOT / path).is_file()
            and re.search(r"\b(?:package|interface)\s+\w+", (ROOT / path).read_text())
        )
        for path in paths
    ):
        return None
    return {path for path in paths if path.endswith((".sv", ".v"))}


def select_cases(cases: list[dict[str, Any]], changed: set[str] | None) -> list[str]:
    """Select touched modules, affected descendants and integration ancestors."""
    if changed is None:
        return [case["id"] for case in cases]
    touched = {case["id"] for case in cases if case["source"] in changed}
    original = set(touched)
    # A source without a reachable module can still contain packages, typedefs
    # or functions used elsewhere. A complete pass is the conservative choice.
    if changed - {case["source"] for case in cases}:
        return [case["id"] for case in cases]
    pending = list(touched)
    lookup = {case["id"]: case for case in cases}
    while pending:
        for child in lookup[pending.pop()]["children"]:
            if child not in touched:
                touched.add(child)
                pending.append(child)
    parents: dict[str, set[str]] = {}
    for case in cases:
        for child in case["children"]:
            parents.setdefault(child, set()).add(case["id"])
    pending = list(original)
    visited = set(original)
    while pending:
        for parent in parents.get(pending.pop(), set()):
            touched.add(parent)
            if parent not in visited:
                visited.add(parent)
                pending.append(parent)
    return [case["id"] for case in cases if case["id"] in touched]


def empty_decision(base: str | None) -> dict[str, Any]:
    """Bind the decision to the revision used for the incremental diff."""
    if not base:
        raise ValueError("A full frontend pass cannot be empty")
    return {"include": [], "reason": "no-relevant-change", "base": base}


def verify_plan(directory: Path, base: str | None) -> None:
    """Recheck the diff and all five design pairs before exporting the CI matrix."""
    matrix = json.loads((directory / "matrix.json").read_text())
    changed = changed_sources(base)
    if changed == set():
        if matrix != empty_decision(base):
            raise ValueError("Missing or inconsistent frontend no-change decision")
        return
    selections = {}
    for view in VIEWS:
        work = directory / view
        cases = json.loads((work / "inventory.json").read_text())
        selected = select_cases(cases, changed)
        if not selected:
            raise ValueError(f"{view}: expected frontend comparisons")
        selections[view] = selected
        for reader in ("native", "slang"):
            for name in ("design.il", "boundaries.json", "elaborate.log"):
                path = work / reader / name
                if not path.is_file() or not path.stat().st_size:
                    raise ValueError(f"Missing frontend input: {path}")
    if matrix != proof_matrix(selections, CASE_SECONDS):
        raise ValueError("Frontend shards differ from the selected inventory")


def prepare(
    directory: Path, views: list[str], base: str | None, only: list[str]
) -> None:
    """Elaborate the real tops and write a complete inventory and bounded job plan."""
    changed = changed_sources(base)
    directory.mkdir(parents=True, exist_ok=True)
    if changed == set() and not only:
        (directory / "matrix.json").write_text(json.dumps(empty_decision(base)) + "\n")
        return
    runner = YosysRunner()
    selections = {}
    for view in views:
        work = directory / view
        work.mkdir(parents=True)
        for frontend in ("native", "slang"):
            (work / frontend).mkdir()
        commands = read_commands(work, view, runner)
        for frontend, read in commands.items():
            path = work / frontend
            checked_run(
                path,
                "elaborate",
                [
                    *read,
                    f"hierarchy -check -top {TOP}",
                    *(
                        xilinx_boundary_commands()
                        if frontend == "native" and VIEWS[view].sources == "xilinx"
                        else []
                    ),
                    f"write_jny -no-connections {path / 'hierarchy.json'}",
                    f"dump -n -o {path / 'parameters.il'}",
                    f"write_rtlil {path / 'design.il'}",
                    "select -set boundaries =A:blackbox "
                    + " ".join(
                        "=" + pattern
                        for module in EMPTY_MONITORS
                        for pattern in module_variants(module).split()
                    )
                    + " =axi_checker$* =axil_checker$*",
                    "setattr -mod -unset blackbox @boundaries",
                    "proc -norom @boundaries",
                    "select @boundaries",
                    f"write_json -selected {path / 'boundaries.json'}",
                    "select -clear",
                ],
                runner.test_dir,
                ELABORATION_SECONDS,
            )
        graphs = [
            module_graph(work / f / "hierarchy.json", cwd=runner.test_dir)
            for f in ("native", "slang")
        ]
        cases = paired_modules(*graphs)
        selected = select_cases(cases, changed)
        if only:
            selected = [case["id"] for case in cases if case["module"] in only]
            missing = set(only) - {case["module"] for case in cases}
            if missing:
                raise ValueError(f"{view}: requested modules absent: {sorted(missing)}")
        (work / "inventory.json").write_text(json.dumps(cases, indent=2) + "\n")
        selections[view] = selected
        print(
            f"{view}: {len(cases)} module variants, {len(selected)} selected",
            flush=True,
        )
    (directory / "matrix.json").write_text(
        json.dumps(proof_matrix(selections, CASE_SECONDS)) + "\n"
    )


def plan_existing(directory: Path) -> None:
    """Repack the saved selection, or complete inventories without a saved matrix."""
    inventories = {
        path.parent.name: [case["id"] for case in json.loads(path.read_text())]
        for path in sorted(directory.glob("*/inventory.json"))
    }
    matrix_path = directory / "matrix.json"
    if matrix_path.exists():
        selections: dict[str, list[str]] = {}
        saved = json.loads(matrix_path.read_text())
        if saved.get("reason") == "no-relevant-change" and not saved["include"]:
            return
        for row in saved["include"]:
            view = row["view"]
            if set(row["cases"]) - set(inventories.get(view, [])):
                raise ValueError(f"{view}: selected comparison absent from inventory")
            selections.setdefault(view, []).extend(row["cases"])
    else:
        selections = inventories
    if not selections and not matrix_path.exists():
        raise ValueError("no elaborated inventories found")
    matrix_path.write_text(json.dumps(proof_matrix(selections, CASE_SECONDS)) + "\n")


def extract(directory: Path, case: dict[str, Any], frontend: str) -> None:
    """Copy one exact specialization, exposing and comparing every child port."""
    path = directory / frontend
    ident = case["id"]
    renames = case.get("cell_renames", {}).get(frontend, {})
    (path / f"{ident}.module").write_text(case[frontend] + "\n")
    checked_run(
        path,
        f"cut-{ident}",
        [
            f"read_rtlil {path / 'design.il'}",
            f"copy {case[frontend]} frost_equiv_cut",
            "setattr -mod -unset blackbox =frost_equiv_cut",
            *(
                [
                    "cd frost_equiv_cut",
                    *(f"rename {old} {new}" for old, new in sorted(renames.items())),
                    "cd ..",
                ]
                if renames
                else []
            ),
            *[
                f"delete frost_equiv_cut/c:{child}"
                for child in case.get("monitors", [])
            ],
            "proc -norom frost_equiv_cut",
            *(
                ["select -assert-none frost_equiv_cut/c:* frost_equiv_cut/p:*"]
                if case["boundary"]
                else []
            ),
            "expose -evert frost_equiv_cut/c:*",
            "select -assert-none frost_equiv_cut/t:$paramod* "
            "frost_equiv_cut/t:* frost_equiv_cut/t:$* %d",
            "select frost_equiv_cut",
            f"write_rtlil -selected {path / (ident + '.il')}",
            *(
                [f"write_json -selected {path / (ident + '.interface.json')}"]
                if case["boundary"]
                else []
            ),
        ],
        ROOT / "tests",
        LOWERING_SECONDS,
    )


def prove_cases(
    directory: Path, view: str, selected: list[str], result_file: Path | None = None
) -> None:
    """Fail the job on a disagreement, timeout, unsupported model or tool error."""
    work = directory / view
    result_file = result_file or work / "results.json"
    inventory = json.loads((work / "inventory.json").read_text())
    lookup = {case["id"]: case for case in inventory}
    if (
        not selected
        or len(selected) != len(set(selected))
        or set(selected) - lookup.keys()
    ):
        raise ValueError("proof selection must contain distinct inventory entries")
    results = []
    failed = False
    for ident in selected:
        case = lookup[ident]
        started = time.monotonic()
        record: dict[str, Any] = dict(
            id=ident, module=case["module"], instance=case["instance"]
        )
        try:
            for frontend in ("native", "slang"):
                extract(work, case, frontend)
            # An external boundary's interface is still checked by its parents.
            if not case["boundary"]:
                prove(work, ident, case["module"], partitioned=True)
            else:
                signatures = []
                for frontend in ("native", "slang"):
                    model = json.loads(
                        (work / frontend / f"{ident}.interface.json").read_text()
                    )["modules"]["frost_equiv_cut"]
                    signatures.append(
                        {
                            name: (port["direction"], len(port["bits"]))
                            for name, port in model["ports"].items()
                        }
                    )
                if case.get("monitor"):
                    if any(
                        direction != "input"
                        for signature in signatures
                        for direction, _ in signature.values()
                    ):
                        raise ValueError("synthesis monitor has an output")
                elif signatures[0] != signatures[1]:
                    raise ValueError("external library interfaces disagree")
            record["status"] = "pass"
        except BaseException as error:
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            # A MemoryError, for one, has no message: keep its type.
            message = str(error) or type(error).__name__
            record.update(status="fail", error=message)
            failed = True
            print(f"{ident}: FAIL: {message}", file=sys.stderr, flush=True)
        record["seconds"] = round(time.monotonic() - started, 3)
        # Linux keeps the high-water RSS even when Yosys times out before its
        # footer. Shard workers handle one comparison per interpreter, so these
        # include exactly that comparison's Python process and waited tools.
        record["worker_peak_rss_bytes"] = (
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        )
        record["tool_peak_rss_bytes"] = (
            resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024
        )
        results.append(record)
        result_file.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps(record), flush=True)
    if failed:
        raise RuntimeError(
            "frontend equivalence failed; see results.json and proof logs"
        )


def main() -> None:
    """Provide artifact preparation and independently bounded proof commands."""

    def terminated(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminated)
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan = subparsers.add_parser("prepare")
    plan.add_argument("--directory", type=Path, required=True)
    plan.add_argument("--view", choices=VIEWS, action="append")
    plan.add_argument("--base", help="git comparison base; omit for a complete pass")
    plan.add_argument(
        "--only", nargs="+", default=[], help="local representative modules"
    )
    verify = subparsers.add_parser("verify-plan", help="validate all CI inputs")
    verify.add_argument("--directory", type=Path, required=True)
    verify.add_argument("--base")
    proof = subparsers.add_parser("prove")
    proof.add_argument("--directory", type=Path, required=True)
    proof.add_argument("--view", choices=VIEWS, required=True)
    proof.add_argument(
        "--cases", required=True, help="JSON array from the prepared matrix"
    )
    proof.add_argument("--result-file", type=Path, help="isolated worker receipt")
    existing = subparsers.add_parser("plan", help="repack a saved module selection")
    existing.add_argument("--directory", type=Path, required=True)
    shard = subparsers.add_parser("shard", help="run one prepared comparison shard")
    shard.add_argument("--directory", type=Path, required=True)
    shard.add_argument("--shard", type=int, required=True)
    shard.add_argument("--expected-view", choices=VIEWS, help="CI artifact view")
    shard.add_argument("--workers", type=int, help="reduce parallelism for local runs")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(
            args.directory.resolve(), args.view or list(VIEWS), args.base, args.only
        )
    elif args.command == "verify-plan":
        verify_plan(args.directory.resolve(), args.base)
    elif args.command == "plan":
        plan_existing(args.directory.resolve())
    elif args.command == "shard":
        matrix = json.loads((args.directory / "matrix.json").read_text())
        selected_shard = next(
            row for row in matrix["include"] if row["shard"] == args.shard
        )
        if args.expected_view and args.expected_view != selected_shard["view"]:
            parser.error("downloaded frontend view differs from the requested shard")
        if args.workers is not None:
            if not 1 <= args.workers <= selected_shard["workers"]:
                parser.error(
                    "--workers must be positive and may only reduce parallelism"
                )
            selected_shard["workers"] = args.workers
        # Retain all stage allowances and allow time for Python's bookkeeping.
        run_shard(args.directory.resolve(), selected_shard, CASE_SECONDS + 60)
        if args.expected_view:
            verify_shard_evidence(args.directory, selected_shard)
    else:
        prove_cases(
            args.directory.resolve(),
            args.view,
            json.loads(args.cases),
            args.result_file,
        )


if __name__ == "__main__":
    main()
