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

"""Check synthesis, placement and power connections against the elaborated SRAMs."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

import pytest

import asic.openram as openram
import asic.orfs as orfs

ROOT = Path(__file__).resolve().parents[1]


def _run_placement(
    inventory: list[tuple[str, str]], tmp_path: Path
) -> tuple[subprocess.CompletedProcess[str], list[tuple[int, int]]]:
    """Run macro_placement.tcl on a stub block holding inventory's macros.

    Each macro has the size of its committed LEF. Return Tcl's result and the
    macros' (width, height) in database units, in inventory order.
    """
    core_match = re.search(
        r"export CORE_AREA = ([0-9. ]+)", (ROOT / "asic/config.mk").read_text()
    )
    assert core_match
    x0, y0, x1, y1 = (round(float(v) * 1000) for v in core_match[1].split())
    script = f"""
namespace eval ord {{proc get_db_block {{}} {{return block}}}}
proc block {{method}} {{
    switch $method {{
        getDefUnits {{return 1000}}
        getCoreArea {{return core}}
        getInsts {{return $::instances}}
    }}
}}
proc core {{method}} {{
    switch $method {{
        xMin {{return {x0}}}
        yMin {{return {y0}}}
        dx {{return {x1 - x0}}}
        dy {{return {y1 - y0}}}
    }}
}}
proc master {{id method}} {{
    switch $method {{
        isBlock {{return 1}}
        getWidth {{return $::width($id)}}
        getHeight {{return $::height($id)}}
    }}
}}
proc instance {{id method args}} {{
    switch $method {{
        getMaster {{return master$id}}
        getName {{return $::name($id)}}
        setLocation {{set ::location($id) $args}}
        setPlacementStatus {{}}
        setOrient {{}}
    }}
}}
set instances {{}}
"""
    sizes = []
    for index, (name, macro) in enumerate(inventory):
        lef = (ROOT / f"asic/sram/macros/{macro}/{macro}.lef").read_text()
        match = re.search(r"SIZE\s+([0-9.]+)\s+BY\s+([0-9.]+)", lef)
        assert match
        width, height = (round(float(v) * 1000) for v in match.groups())
        sizes.append((width, height))
        script += f"""
set name({index}) {{{name}}}
set width({index}) {width}
set height({index}) {height}
interp alias {{}} master{index} {{}} master {index}
interp alias {{}} inst{index} {{}} instance {index}
lappend instances inst{index}
"""
    script += f"source {{{ROOT / 'asic/macro_placement.tcl'}}}\n"
    script += 'foreach id [array names location] {puts "LOCATION $id $location($id)"}\n'
    harness = tmp_path / "placement.tcl"
    harness.write_text(script)
    result = subprocess.run(
        ["tclsh", str(harness)], capture_output=True, text=True, check=False
    )
    return result, sizes


def _placed_boxes(
    result: subprocess.CompletedProcess[str], sizes: list[tuple[int, int]]
) -> list[tuple[int, int, int, int]]:
    """Return each placed macro's (left, bottom, right, top) from Tcl's output."""
    boxes = []
    for line in result.stdout.splitlines():
        if line.startswith("LOCATION "):
            _, ident, x, y = line.split()
            width, height = sizes[int(ident)]
            boxes.append((int(x), int(y), int(x) + width, int(y) + height))
    return boxes


def _assert_disjoint(boxes: list[tuple[int, int, int, int]]) -> None:
    """Fail if two macros overlap."""
    for index, (left, bottom, right, top) in enumerate(boxes):
        for other_left, other_bottom, other_right, other_top in boxes[index + 1 :]:
            assert (
                right <= other_left
                or other_right <= left
                or top <= other_bottom
                or other_top <= bottom
            )


@pytest.mark.parametrize(
    "group,pattern",
    [
        ("L1D tag", r"l1d\.array\.gen_(tag_block|hit_port)\."),
        ("L2 data", r"home\.array\.gen_single\.data_array\."),
        ("data memory", r"data_memory\."),
        ("even instruction memory", r"instruction_memory\.u_even_"),
    ],
)
def test_placement_names_the_group_that_has_no_macros(
    tmp_path: Path, platform_top_rams: dict[str, list[Any]], group: str, pattern: str
) -> None:
    """A group without macros stops the script with that group's name."""
    full = platform_top_rams["macros"]
    inventory = [entry for entry in full if not re.search(pattern, entry[0])]
    assert len(inventory) < len(full)
    result, _ = _run_placement(inventory, tmp_path)
    assert result.returncode != 0
    assert f"{group} macros, found 0" in result.stdout + result.stderr


def test_placement_rejects_half_the_data_memory(
    tmp_path: Path, platform_top_rams: dict[str, list[Any]]
) -> None:
    """The old 128 KiB inventory fits physically but misses the upper banks."""
    inventory = [
        entry
        for entry in platform_top_rams["macros"]
        if not re.search(r"data_memory\.u_sram\.gen_row\[[4-7]\]", entry[0])
    ]
    result, _ = _run_placement(inventory, tmp_path)
    assert result.returncode != 0
    assert "expected 8 data memory macros, found 4" in result.stderr


def test_grid_sizing_names_an_empty_group() -> None:
    """The grid procedures raise a named error for an empty group, not a bare getMaster."""
    source = (ROOT / "asic/macro_placement.tcl").read_text()
    for name in ("frost_grid_width", "frost_grid_height"):
        body = source[source.index(f"proc {name} ") :].split("\n}\n", 1)[0]
        assert f'error "{name}: no macros in the group"' in body


def _wrapper_array(name: str, cell: dict[str, Any]) -> bool:
    """Whether cell is the array of more than 4,096 bits that a wrapper builds without a macro."""
    if cell["type"] not in ("$mem", "$mem_v2"):
        return False
    if not re.search(r"(^|\.)gen_array\.memory$", name):
        return False
    parameters = cell["parameters"]
    return int(parameters["SIZE"], 2) * int(parameters["WIDTH"], 2) > 4096


def _top_parameters(directory: Path, cpu_period: str) -> dict[str, str]:
    """Ask Make for the effective parameters, including conditional additions."""
    (directory / "sources.mk").touch()
    config = ROOT / "asic/config.mk"
    words = subprocess.check_output(
        [
            "make",
            "--no-print-directory",
            "-f",
            str(config),
            "-f",
            "-",
            f"DESIGN_CONFIG={config}",
            f"WORK_HOME={directory}",
            f"FROST_CPU_CLOCK_PERIOD={cpu_period}",
            "parameters",
        ],
        input="parameters:\n\t@echo $(VERILOG_TOP_PARAMS)\n",
        text=True,
        timeout=30,
    ).split()
    params = dict(zip(words[0::2], words[1::2], strict=True))
    assert params["MEM_SIZE_BYTES"] == "262144"
    assert params["MAC_CLOCKS_SHARED"] == params["RAW_LOOPBACK"] == "0"
    assert params.get("ASYNC_CPU_CLOCK", "0") == ("1" if cpu_period else "0")
    return params


def _parallel_workers(limit: int = 2) -> int:
    """Return bounded worker count for concurrent read-only Yosys elaborations."""
    raw = os.environ.get("FROST_FAST_PYTHON_INNER_WORKERS", "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return min(limit, int(raw))
    cpus = os.cpu_count() or 1
    env_cores = os.environ.get("NUMBER_OF_CPU_CORES", "").strip()
    if env_cores.isdigit() and int(env_cores) >= 1:
        cpus = min(cpus, int(env_cores))
    return max(1, min(limit, cpus))


def _elaborate_platform_top(
    directory: Path,
    cpu_period: str,
    *,
    converted_sources: list[str] | None = None,
    defines: str | None = None,
) -> dict[str, list[Any]]:
    """Elaborate platform_top as the ASIC flow's synthesis reads it.

    Return its SRAM macro instances, as (hierarchical name, macro), and the
    memories of more than 4,096 bits that the RAM wrappers keep as arrays, as
    (name, rows, width), each in name order, and the synthesis inventory rows.
    """
    from test_run_yosys import YosysRunner

    yosys = shutil.which("yosys")
    if yosys is None or shutil.which("sv2v") is None:
        pytest.skip("yosys or sv2v is missing")
    if converted_sources is None or defines is None:
        runner = YosysRunner(memory_images=False)
        sources = runner.parse_filelist(runner.filelist)
        # The flow's defines, source list and top parameters (asic/config.mk;
        # asic/orfs.py prepare): sv2v for the NIC and MAC, then Yosys's frontend.
        defines = "-DSYNTHESIS -DFROST_SRAM_MACROS" + "".join(
            f" -I{include}" for include in sorted(runner.include_dirs)
        )
        converted = runner.convert_nic_sources(sources, directory, "-DSYNTHESIS", 300)
        converted += [
            str(ROOT / "asic/sram/frost_sram_1w1r.sv"),
            str(ROOT / "asic/sram/frost_sram_2rw.sv"),
        ]
    else:
        converted = list(converted_sources)
    params = _top_parameters(directory, cpu_period)
    netlist = directory / "platform_top.json"
    # The one-row approximation must not collapse the eight word banks of
    # the cached fetch buffer and remove three of each L1I way's four tiles.
    # The uncached buffer should still be eligible for the approximation.
    canonicalize = directory / "check_canonicalize.tcl"
    canonicalize.write_text(
        "yosys -import\n"
        "set ::env(DESIGN_NAME) platform_top\n"
        f"set ::env(RESULTS_DIR) {{{directory}}}\n"
        f"source {{{ROOT / 'asic/canonicalize.tcl'}}}\n"
        "select -assert-none */c:cached_fetch %M */m:direct_data_q %i\n"
        "select -assert-count 512 */c:cached_fetch %M */w:direct_data_q* %i\n"
        "select -assert-count 1 */c:uncached_fetch %M */m:direct_data_q %i\n"
    )
    commands = [
        f"read_liberty -lib {lib}"
        for lib in sorted((ROOT / "asic/sram/macros").glob("*/*.lib"))
    ]
    # -defer: a module is elaborated with its instances' parameters, never
    # with its defaults, as the flow reads it.
    commands += [f"read_verilog -sv -defer {defines} {source}" for source in converted]
    commands += [
        f"chparam -set {name} {value} platform_top" for name, value in params.items()
    ]
    commands += [
        "hierarchy -check -top platform_top",
        f"tcl {canonicalize}",
        "proc",
        "memory_collect",
        f"write_json {netlist}",
    ]
    result = subprocess.run(
        [yosys, "-Q", "-T", "-p", "; ".join(commands)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    modules = json.loads(netlist.read_text())["modules"]

    # A single mocked fetch word can make 12 L1I macros disappear later.
    # Check for 512 distinct rows before the ORFS memory-size cutoff.
    for array, width in (
        ("direct_data_q", 32),
        ("direct_sb_q", 86),
        ("packet_length", 14),
    ):
        (nets,) = [
            module["netnames"]
            for module in modules.values()
            if f"{array}[0]" in module["netnames"]
        ]
        bits = {bit for row in range(512) for bit in nets[f"{array}[{row}]"]["bits"]}
        assert len(bits) == 512 * width, array

    # Whether a module has a macro, or a wrapper's array, at or below it.
    below: dict[str, bool] = {}

    def has_hits(module: str) -> bool:
        if module not in below:
            below[module] = any(
                cell["type"].startswith("sram_")
                or _wrapper_array(name, cell)
                or (cell["type"] in modules and has_hits(cell["type"]))
                for name, cell in modules[module]["cells"].items()
            )
        return below[module]

    macros: list[tuple[str, str]] = []
    arrays: list[tuple[str, int, int]] = []

    def walk(module: str, prefix: str) -> None:
        for name, cell in modules[module]["cells"].items():
            kind = cell["type"]
            if kind.startswith("sram_"):
                macros.append((prefix + name, kind))
            elif kind in modules:
                if has_hits(kind):
                    walk(kind, f"{prefix}{name}.")
            elif _wrapper_array(name, cell):
                parameters = cell["parameters"]
                rows, width = int(parameters["SIZE"], 2), int(parameters["WIDTH"], 2)
                arrays.append((prefix + name, rows, width))

    top = next(
        name for name, module in modules.items() if "top" in module["attributes"]
    )
    walk(top, "")
    return {
        "macros": sorted(macros),
        "arrays": sorted(arrays),
        "inventory": (directory / orfs.SRAM_INVENTORY).read_text().splitlines(),
    }


@pytest.fixture(scope="module")
def _platform_top_rams_cache(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[str, dict[str, list[Any]]]:
    """Convert shared NIC sources once and elaborate selected clock configs concurrently."""
    from test_run_yosys import YosysRunner

    if shutil.which("yosys") is None or shutil.which("sv2v") is None:
        pytest.skip("yosys or sv2v is missing")
    needed: list[str] = []
    for item in request.session.items:
        callspec = getattr(item, "callspec", None)
        if callspec is not None and "platform_top_rams" in callspec.params:
            period = str(callspec.params["platform_top_rams"])
            if period not in needed:
                needed.append(period)
    if not needed:
        needed = ["", "2.5"]
    shared_dir = tmp_path_factory.mktemp("platform_top_sv2v")
    runner = YosysRunner(memory_images=False)
    sources = runner.parse_filelist(runner.filelist)
    defines = "-DSYNTHESIS -DFROST_SRAM_MACROS" + "".join(
        f" -I{include}" for include in sorted(runner.include_dirs)
    )
    converted = runner.convert_nic_sources(sources, shared_dir, "-DSYNTHESIS", 300)
    converted += [
        str(ROOT / "asic/sram/frost_sram_1w1r.sv"),
        str(ROOT / "asic/sram/frost_sram_2rw.sv"),
    ]
    work_dirs = {
        period: tmp_path_factory.mktemp(f"platform_top_{idx}")
        for idx, period in enumerate(needed)
    }
    workers = _parallel_workers(len(needed))
    if workers > 1 and len(needed) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                period: pool.submit(
                    _elaborate_platform_top,
                    work_dirs[period],
                    period,
                    converted_sources=converted,
                    defines=defines,
                )
                for period in needed
            }
            return {period: fut.result() for period, fut in futs.items()}
    return {
        period: _elaborate_platform_top(
            work_dirs[period],
            period,
            converted_sources=converted,
            defines=defines,
        )
        for period in needed
    }


@pytest.fixture(scope="module", params=["", "2.5"], ids=["common", "separate"])
def platform_top_rams(
    _platform_top_rams_cache: dict[str, dict[str, list[Any]]],
    request: pytest.FixtureRequest,
) -> dict[str, list[Any]]:
    """Elaborate platform_top once per CPU clock configuration."""
    return _platform_top_rams_cache[str(request.param)]


def test_soc_rejects_short_data_memory() -> None:
    """An instruction-sized data RAM must fail while deriving the SoC."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("yosys is missing")
    rtl = ROOT / "hw/rtl"
    script = (
        f"read_verilog -sv -defer -DSYNTHESIS {rtl}/cpu_and_mem/cpu/riscv_pkg.sv "
        f"{rtl}/soc_top/soc_top.sv; "
        "hierarchy -top soc_top -chparam MEM_SIZE_BYTES 131072"
    )
    result = subprocess.run([yosys, "-p", script], capture_output=True, text=True)
    assert result.returncode and "$fatal" in result.stderr, result.stderr


def test_mac_rejects_loopback_with_independent_clocks(tmp_path: Path) -> None:
    """The ASIC declares independent clocks. Switching on raw loopback must fail."""
    from test_run_yosys import YosysRunner

    yosys = shutil.which("yosys")
    if yosys is None or shutil.which("sv2v") is None:
        pytest.skip("yosys or sv2v is missing")
    rtl = ROOT / "hw/rtl"
    runner = YosysRunner(memory_images=False)
    converted = runner.convert_nic_sources(
        runner.parse_filelist(runner.filelist), tmp_path, orfs.SV2V_DEFINES, 300
    )
    script = (
        f"read_verilog -sv -defer -DSYNTHESIS {converted[0]} "
        f"{rtl}/cpu_and_mem/cpu/riscv_pkg.sv {rtl}/soc_top/soc_top.sv {rtl}/platform_top.sv; "
        "hierarchy -top platform_top -chparam MAC_CLOCKS_SHARED 0 -chparam RAW_LOOPBACK 1"
    )
    result = subprocess.run([yosys, "-p", script], capture_output=True, text=True)
    # sv2v lowers $fatal to $display and $finish. Yosys reports the latter.
    assert result.returncode and "$finish" in result.stderr, result.stderr
    assert "nic_mac_10g" in result.stdout.splitlines()[-1]


def test_large_ram_wrapper_memories_are_sram_macros(
    platform_top_rams: dict[str, list[Any]],
) -> None:
    """No wrapper memory of more than 4,096 bits falls back to an unlisted array."""
    exceptions = (ROOT / "asic/array_exceptions.txt").read_text().splitlines()
    assert sorted(exceptions) == sorted(
        f"{name} {rows} {width}" for name, rows, width in platform_top_rams["arrays"]
    )


def test_inventory_matches_every_elaborated_instance(
    platform_top_rams: dict[str, list[Any]],
) -> None:
    """Check the synthesis artifact independently against the JSON hierarchy."""
    expected = [
        f"macro {path} {master}" for path, master in platform_top_rams["macros"]
    ] + [
        f"array {path} {rows} {width}"
        for path, rows, width in platform_top_rams["arrays"]
    ]
    assert sorted(platform_top_rams["inventory"]) == sorted(expected)


def test_canonicalization_rejects_no_sram_macros(tmp_path: Path) -> None:
    """A missing macro define must fail even if the linked design also has no blocks."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("yosys is missing")
    design = tmp_path / "empty.v"
    design.write_text("module empty(input x, output y); assign y = x; endmodule\n")
    script = tmp_path / "empty.tcl"
    script.write_text(
        "yosys -import\n"
        f"read_verilog {{{design}}}\n"
        "set ::env(DESIGN_NAME) empty\n"
        f"set ::env(RESULTS_DIR) {{{tmp_path}}}\n"
        "hierarchy -check -top empty\n"
        f"source {{{ROOT / 'asic/canonicalize.tcl'}}}\n"
    )
    result = subprocess.run([yosys, "-c", str(script)], capture_output=True, text=True)
    assert result.returncode and "no SRAM macros in elaborated empty" in result.stderr
    assert not (tmp_path / orfs.SRAM_INVENTORY).exists()


def test_array_exception_error_names_only_differences(tmp_path: Path) -> None:
    """An unchanged array must not obscure a new one or a missing exception."""
    hook = tmp_path / "canonicalize.tcl"
    shutil.copyfile(ROOT / "asic/canonicalize.tcl", hook)
    (tmp_path / "array_exceptions.txt").write_text(
        "keep.gen_array.memory 512 62\nold.gen_array.memory 512 62\n"
    )
    script = tmp_path / "arrays.tcl"
    script.write_text(
        r"""proc tee {args} {
    return {module \top
  cell \sram_fixture \tile
  cell \wrapper \keep
  cell \wrapper \new
module \wrapper
  memory width 62 size 512 \gen_array.memory
}
}
set ::env(DESIGN_NAME) top
set ::env(RESULTS_DIR) .
source canonicalize.tcl
"""
    )
    result = subprocess.run(
        ["tclsh", str(script)], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode
    assert "unexpected {new.gen_array.memory 512 62}" in result.stderr
    assert "missing {old.gen_array.memory 512 62}" in result.stderr
    assert "keep.gen_array.memory" not in result.stderr
    assert not (tmp_path / orfs.SRAM_INVENTORY).exists()


def test_elaborated_macros_match_the_readme_table(
    platform_top_rams: dict[str, list[Any]],
) -> None:
    """Each generated macro has the instance count that asic/README.md gives it."""
    counted = Counter(kind for _, kind in platform_top_rams["macros"])
    table = {}
    for line in (ROOT / "asic/README.md").read_text().splitlines():
        match = re.match(r"\| `(sram_\w+)` \|(?:[^|]*\|){5}\s*(\d+) \|", line)
        if match:
            table[match[1]] = int(match[2])
    assert table
    assert dict(counted) == table
    assert set(counted) <= {macro.name for macro in openram.MACROS}
    assert counted["sram_1w1r_256x36"] == 0


def test_macro_placement_places_every_elaborated_macro(
    platform_top_rams: dict[str, list[Any]], tmp_path: Path
) -> None:
    """macro_placement.tcl selects, places and fits the macros that platform_top has."""
    macros = platform_top_rams["macros"]
    result, sizes = _run_placement(macros, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Placed {len(macros)} SRAM macros" in result.stdout
    boxes = _placed_boxes(result, sizes)
    assert len(boxes) == len(macros)
    _assert_disjoint(boxes)
    heights = {
        macros[int(index)][0]: int(y)
        for line in result.stdout.splitlines()
        if line.startswith("LOCATION ")
        for _, index, _, y in [line.split()]
    }
    data = [y for path, y in heights.items() if path.startswith("soc.data_memory.")]
    assert [count for _, count in sorted(Counter(data).items())] == [2, 2, 4]
    primary = {y for path, y in heights.items() if "l1d.array.gen_tag_block." in path}
    copies = {y for path, y in heights.items() if "l1d.array.gen_hit_port." in path}
    assert len(primary) == len(copies) == 1 and max(primary) < min(copies)


def test_home_array_sram_macro_names_match_floorplan(tmp_path: Path) -> None:
    """Elaborated home-array SRAM macros match the floorplan's selectors and slice order."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("yosys is missing")
    libs = sorted((ROOT / "asic/sram/macros").glob("*/*.lib"))
    sources = (
        ROOT / "asic/sram/frost_sram_1w1r.sv",
        ROOT / "hw/rtl/lib/ram/sdp_dist_ram.sv",
        ROOT / "hw/rtl/lib/ram/sdp_block_ram.sv",
        ROOT / "hw/rtl/lib/ram/sdp_packed_tag_uram.sv",
        ROOT / "hw/rtl/lib/ram/sdp_ram_byte_en.sv",
        ROOT / "hw/rtl/lib/cache/coherence_pkg.sv",
        ROOT / "hw/rtl/lib/cache/coherence_home_array.sv",
    )
    netlist = tmp_path / "home_array.json"
    commands = [f"read_liberty -lib {lib}" for lib in libs]
    commands += [
        f"read_verilog -sv -DSYNTHESIS -DFROST_SRAM_MACROS {source}"
        for source in sources
    ]
    commands += [
        "hierarchy -check -top coherence_home_array "
        "-chparam CACHE_BYTES 262144 -chparam WAYS 4 -chparam LINE_BYTES 64 "
        "-chparam ULTRA 1",
        "proc; opt_expr; opt_clean; flatten; opt_clean",
        f"write_json {netlist}",
    ]
    result = subprocess.run(
        [yosys, "-Q", "-T", "-p", "; ".join(commands)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cells = json.loads(netlist.read_text())["modules"]["coherence_home_array"]["cells"]
    prefix = "cpu.cluster_memory.gen_coherent_tier.home.array."
    macros = sorted(
        (prefix + name, cell["type"])
        for name, cell in cells.items()
        if cell["type"].startswith("sram_")
    )
    assert [macro for _, macro in macros].count("sram_1w1r_4096x64_m8") == 8
    assert [macro for _, macro in macros].count("sram_1w1r_1024x18") == 4

    placement_source = (ROOT / "asic/macro_placement.tcl").read_text()
    selectors = placement_source[: placement_source.index("set frost_core_width")]
    tcl = (
        "namespace eval ord {proc get_db_block {} {return block}}\n"
        "proc block {method} {\n"
        "  switch $method {\n"
        "    getDefUnits {return 1000}\n"
        "    getCoreArea {return core}\n"
        "    getInsts {return $::instances}\n"
        "  }\n"
        "}\n"
        "proc master {id method} { return 1 }\n"
        "proc instance {id method} {\n"
        "  switch $method {\n"
        "    getMaster {return master$id}\n"
        "    getName {return $::name($id)}\n"
        "  }\n"
        "}\n"
        "set instances {}\n"
    )
    for index, (name, _) in enumerate(macros):
        tcl += (
            f"set name({index}) {{{name}}}\n"
            f"interp alias {{}} master{index} {{}} master {index}\n"
            f"interp alias {{}} inst{index} {{}} instance {index}\n"
            f"lappend instances inst{index}\n"
        )
    tcl += (
        selectors
        + 'puts "DATA [llength $frost_l2_data]"\n'
        + 'foreach inst $frost_l2_data {puts "SLICE [frost_index $inst gen_column] [$inst getName]"}\n'
        + 'puts "TAGS [llength $frost_l2_tags]"\n'
    )
    harness = tmp_path / "home_macros.tcl"
    harness.write_text(tcl)
    tcl_run = subprocess.run(
        ["tclsh", str(harness)], capture_output=True, text=True, check=False
    )
    assert tcl_run.returncode == 0, tcl_run.stdout + tcl_run.stderr
    lines = tcl_run.stdout.splitlines()
    assert "DATA 8" in lines, tcl_run.stdout
    assert "TAGS 4" in lines, tcl_run.stdout
    slices = [int(line.split()[1]) for line in lines if line.startswith("SLICE ")]
    assert slices == list(range(8))


def test_l1d_array_sram_macro_names_match_floorplan(tmp_path: Path) -> None:
    """Elaborated L1D-array SRAM macros match the floorplan's selectors."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("yosys is missing")
    libs = sorted((ROOT / "asic/sram/macros").glob("*/*.lib"))
    sources = (
        ROOT / "asic/sram/frost_sram_1w1r.sv",
        ROOT / "hw/rtl/lib/ram/sdp_block_ram.sv",
        ROOT / "hw/rtl/lib/ram/sdp_packed_tag_uram.sv",
        ROOT / "hw/rtl/lib/ram/sdp_ram_byte_en.sv",
        ROOT / "hw/rtl/lib/cache/coherence_array.sv",
    )
    netlist = tmp_path / "l1d_array.json"
    commands = [f"read_liberty -lib {lib}" for lib in libs]
    commands += [
        f"read_verilog -sv -defer -DSYNTHESIS -DFROST_SRAM_MACROS {source}"
        for source in sources
    ]
    commands += [
        "chparam -set ADDR_WIDTH 32 -set LINE_BYTES 32 -set CACHE_BYTES 131072 "
        "-set WAYS 4 -set BIMODAL_INSERT 1 -set HIT_PORT 1 coherence_array",
        "hierarchy -check -top coherence_array",
        "proc; opt_expr; opt_clean; flatten; opt_clean; memory_collect",
        f"write_json {netlist}",
    ]
    result = subprocess.run(
        [yosys, "-Q", "-T", "-p", "; ".join(commands)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cells = json.loads(netlist.read_text())["modules"]["coherence_array"]["cells"]
    prefix = "cpu.hart.gen_coherent_tier.hart_cache.l1d.array."
    macros = sorted(
        (prefix + name, cell["type"])
        for name, cell in cells.items()
        if cell["type"].startswith("sram_")
    )
    assert [macro for _, macro in macros].count("sram_1w1r_1024x64_m8") == 16
    assert [macro for _, macro in macros].count("sram_1w1r_1024x20") == 8
    large_arrays = [
        (name, int(cell["parameters"]["SIZE"], 2), int(cell["parameters"]["WIDTH"], 2))
        for name, cell in cells.items()
        if cell["type"] in ("$mem", "$mem_v2")
        and int(cell["parameters"]["SIZE"], 2) * int(cell["parameters"]["WIDTH"], 2)
        > 4096
    ]
    assert large_arrays == []

    placement_source = (ROOT / "asic/macro_placement.tcl").read_text()
    selectors = placement_source[: placement_source.index("set frost_core_width")]
    tcl = (
        "namespace eval ord {proc get_db_block {} {return block}}\n"
        "proc block {method} {\n"
        "  switch $method {\n"
        "    getDefUnits {return 1000}\n"
        "    getCoreArea {return core}\n"
        "    getInsts {return $::instances}\n"
        "  }\n"
        "}\n"
        "proc master {id method} { return 1 }\n"
        "proc instance {id method} {\n"
        "  switch $method {\n"
        "    getMaster {return master$id}\n"
        "    getName {return $::name($id)}\n"
        "  }\n"
        "}\n"
        "set instances {}\n"
    )
    for index, (name, _) in enumerate(macros):
        tcl += (
            f"set name({index}) {{{name}}}\n"
            f"interp alias {{}} master{index} {{}} master {index}\n"
            f"interp alias {{}} inst{index} {{}} instance {index}\n"
            f"lappend instances inst{index}\n"
        )
    tcl += (
        selectors
        + 'puts "DATA [llength $frost_l1d_data]"\n'
        + 'puts "TAGS [llength $frost_l1d_tags]"\n'
    )
    harness = tmp_path / "l1d_macros.tcl"
    harness.write_text(tcl)
    tcl_run = subprocess.run(
        ["tclsh", str(harness)], capture_output=True, text=True, check=False
    )
    assert tcl_run.returncode == 0, tcl_run.stdout + tcl_run.stderr
    lines = tcl_run.stdout.splitlines()
    assert "DATA 16" in lines, tcl_run.stdout
    assert "TAGS 8" in lines, tcl_run.stdout


@pytest.mark.parametrize(
    "source,rows,width,copies",
    [
        ("if_stage/branch_prediction/ittage_predictor", 128, 46, 12),
        ("if_stage/branch_prediction/tage_predictor", 512, 16, 16),
        ("cpu_ooo/branch_recovery/tage_history", 64, 337, 2),
    ],
)
def test_predictor_memories_reach_asic_size_selection(
    tmp_path: Path, source: str, rows: int, width: int, copies: int
) -> None:
    """The ASIC flow receives the asynchronous memories at their full dimensions."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("yosys is missing")
    top = source.rsplit("/", 1)[1]
    cpu = ROOT / "hw/rtl/cpu_and_mem/cpu"
    netlist = tmp_path / "predictor.json"
    script = [
        f"read_verilog -sv -DSYNTHESIS -DFROST_SRAM_MACROS {cpu}/riscv_pkg.sv "
        f"{ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv "
        f"{cpu}/if_stage/branch_prediction/loop_predictor.sv {cpu}/{source}.sv",
        f"hierarchy -check -top {top}",
        "proc",
        "flatten",
        "opt_clean",
        "memory_collect",
        f"write_json {netlist}",
    ]
    subprocess.run([yosys, "-q", "-p", "; ".join(script)], check=True, timeout=120)
    cells = json.loads(netlist.read_text())["modules"][top]["cells"]
    large = []
    for cell in cells.values():
        if cell["type"] == "$mem_v2":
            params = cell["parameters"]
            size = int(params["SIZE"], 2)
            bits = int(params["WIDTH"], 2)
            if size * bits > 4096:
                large.append((size, bits, int(params["RD_CLK_ENABLE"], 2)))
    assert sorted(large) == [(rows, width, 0)] * copies


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("", ""),
        ("no inventory", "couldn't open"),
        ("empty inventory", "no SRAM macros"),
        ("duplicate entry", "duplicate SRAM"),
        ("no blocks", "SRAM instances"),
        ("hit copies", "SRAM instances"),
        ("narrow fetch", "SRAM instances"),
        ("renamed", "unexpected block"),
        ("duplicate", "unexpected block"),
        ("wrong type", "expected sram_"),
        ("swapped types", "expected sram_"),
        ("fallback", "unexpected wrapper array"),
        ("wrong width", "unexpected wrapper array"),
        ("missing array", "missing wrapper arrays"),
        ("unbound", "vdd must connect to VDD"),
        ("missing pin", "gnd must connect to VSS"),
        ("wrong net", "gnd must connect to VSS"),
    ],
)
def test_pdn_hook_checks_linked_blocks_and_bindings(
    tmp_path: Path, platform_top_rams: dict[str, list[Any]], fault: str, error: str
) -> None:
    """Compare the actual synthesis inventory with a faulty or intact OpenDB view."""
    inventory = tmp_path / orfs.SRAM_INVENTORY
    entries = platform_top_rams["inventory"].copy()
    if fault == "duplicate entry":
        entries.append(next(line for line in entries if line.startswith("macro ")))
    if fault != "no inventory":
        inventory.write_text("" if fault == "empty inventory" else "\n".join(entries))

    macros = platform_top_rams["macros"].copy()
    if fault == "no blocks":
        macros.clear()
    if fault == "hit copies":
        macros = [m for m in macros if "gen_hit_port" not in m[0]]
    if fault == "narrow fetch":
        macros = [m for m in macros if ".l1i." not in m[0] or "gen_column[0]" in m[0]]
    if fault == "renamed":
        macros[0] = ("other." + macros[0][0], macros[0][1])
    if fault == "duplicate":
        macros[0] = next(m for m in macros[1:] if m[1] == macros[0][1])
    if fault in ("wrong type", "swapped types"):
        i = next(i for i, m in enumerate(macros) if m[1] != macros[0][1])
        original = macros[0][1]
        macros[0] = (macros[0][0], macros[i][1])
        if fault == "swapped types":
            macros[i] = (macros[i][0], original)

    arrays = platform_top_rams["arrays"].copy()
    if fault == "fallback":
        arrays.append(("l1d.tags.u_sram.gen_array.memory", 512, 21))
    if fault == "missing array":
        arrays.pop()
    if fault == "wrong width":
        name, rows, width = arrays[0]
        arrays[0] = (name, rows, width + 1)
    (tmp_path / "1_2_yosys.log").write_text(
        "".join(
            f"Memory platform_top/{name} has dimensions {rows} x {width} = {rows * width}\n"
            for name, rows, width in arrays
        )
    )
    script = tmp_path / "pdn.tcl"
    script.write_text(
        f"set fault {{{fault}}}\nset ::env(LOG_DIR) {{{tmp_path}}}\n"
        f"set ::env(RESULTS_DIR) {{{tmp_path}}}\n"
        + "set macros {"
        + " ".join(f"{{{path}}} {master}" for path, master in macros)
        + "}\n"
        + r"""
namespace eval ord {proc get_db_block {} {return block}}
proc block {method} {return $::instances}
proc inst {path master method args} {
  switch $method {
    getName {return [string map {{[} {\[} {]} {\]}} $path]}
    getMaster {return $master}
    findITerm {
      if {$::fault eq "missing pin" && $args eq "gnd"} {return NULL}
      return $args
    }
  }
}
proc master {name method} {
  switch $method {
    isBlock {return 1}
    getName {return $name}
  }
}
set instances {}
foreach {path name} $macros {
  set id inst[llength $instances]
  interp alias {} $id {} inst $path $name
  interp alias {} $name {} master $name
  lappend instances $id
}
proc vdd {method} {if {$::fault eq "unbound"} {return NULL}; return VDD}
proc gnd {method} {if {$::fault eq "wrong net"} {return VDD}; return VSS}
proc VDD {method} {return VDD}
proc VSS {method} {return VSS}
proc check_power_grid {option net} {puts "physical $net"}
"""
        + f"source {{{ROOT / 'asic/check_power_grid.tcl'}}}\n"
    )
    result = subprocess.run(["tclsh", str(script)], capture_output=True, text=True)
    if error:
        assert result.returncode and error in result.stderr
        assert "physical" not in result.stdout
        if fault == "hit copies":
            assert "gen_hit_port" in result.stderr
        if fault == "narrow fetch":
            assert ".l1i." in result.stderr and "gen_column[1]" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-2:] == ["physical VDD", "physical VSS"]
