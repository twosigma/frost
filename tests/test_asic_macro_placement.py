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

"""Exercise the macro placement script with the configured SRAM inventory."""

import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import asic.openram as openram

ROOT = Path(__file__).resolve().parents[1]


def _configured_inventory() -> list[tuple[str, str]]:
    """Return (instance name, macro) for every macro of the configured design."""
    inventory: list[tuple[str, str]] = []

    def add(pattern: str, macro: str, count: int) -> None:
        inventory.extend((pattern.format(i=i), macro) for i in range(count))

    add(
        "home.array.gen_single.data_array.gen_column[{i}].u_macro",
        "sram_1w1r_4096x64_m8",
        8,
    )
    add("home.array.gen_tag_ultra.gen_column[{i}].u_macro", "sram_1w1r_1024x18", 4)
    add("soc.data_memory.gen_row[{i}].u_macro", "sram_2rw_4096x64_m8", 4)
    add("l1d.array.gen_data_bank[{i}].u_macro", "sram_1w1r_1024x64_m8", 16)
    add("l1d.array.gen_tag_block.gen_way[{i}].u_macro", "sram_1w1r_1024x20", 4)
    add("l1d.array.gen_hit_port.gen_copy[{i}].u_macro", "sram_1w1r_1024x20", 4)
    add("l1i.gen_data_banks.bank[{i}].u_macro", "sram_1w1r_128x64_m8", 16)
    add("nic.u_rx_fifo.storage.gen_row[{i}].u_macro", "sram_1w1r_512x68", 16)
    add("nic.u_tx_fifo.storage.gen_row[{i}].u_macro", "sram_1w1r_512x68", 1)
    add("nic.mac_rx.g_memory_lane[{i}].u_macro", "sram_1w1r_4096x8", 8)
    add("nic.mac_tx.u_frame_memory.gen_row[{i}].u_macro", "sram_1w1r_4096x64_m8", 1)
    for parity in ("even", "odd"):
        for bank, bits in (("cold", 28), ("frontend_hot", 4), ("compressed", 4)):
            add(
                f"instruction_memory.u_{parity}_{bank}.gen_row[{{i}}].u_macro",
                f"sram_1w1r_8192x{bits}",
                2,
            )
    return inventory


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


def test_configured_macros_fit_the_floorplan(tmp_path: Path) -> None:
    """Every configured macro fits, without overlap, and preserves the logic band."""
    inventory = _configured_inventory()
    result, sizes = _run_placement(inventory, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    boxes = _placed_boxes(result, sizes)
    assert len(boxes) == len(inventory)
    _assert_disjoint(boxes)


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
    tmp_path: Path, group: str, pattern: str
) -> None:
    """A group without macros stops the script with that group's name."""
    full = _configured_inventory()
    inventory = [entry for entry in full if not re.search(pattern, entry[0])]
    assert len(inventory) < len(full)
    result, _ = _run_placement(inventory, tmp_path)
    assert result.returncode != 0
    assert f"no {group} macros" in result.stdout + result.stderr


def test_grid_sizing_names_an_empty_group() -> None:
    """The grid procedures raise a named error for an empty group, not a bare getMaster."""
    source = (ROOT / "asic/macro_placement.tcl").read_text()
    for name in ("frost_grid_width", "frost_grid_height"):
        body = source[source.index(f"proc {name} ") :].split("\n}\n", 1)[0]
        assert f'error "{name}: no macros in the group"' in body


# Memories of more than 4,096 bits that a RAM wrapper keeps as an array
# because no macro has their shape: (instance pattern, rows, width). The BTB's
# two payload images and its update memory have widths that no macro builds,
# and the flow mocks them. A memory that gains a macro, or loses one, changes
# this list.
EXPECTED_WRAPPER_ARRAYS = [
    (r"u_backing_btb\.gen_image\[0\]\.u_payload_ram\.", 512, 62),
    (r"u_backing_btb\.gen_image\[1\]\.u_payload_ram\.", 512, 62),
    (r"u_backing_btb\.u_update_ram\.", 512, 177),
]


def _wrapper_array(name: str, cell: dict[str, Any]) -> bool:
    """Whether cell is the array of more than 4,096 bits that a wrapper builds without a macro."""
    if cell["type"] not in ("$mem", "$mem_v2"):
        return False
    if not re.search(r"(^|\.)gen_array\.memory$", name):
        return False
    parameters = cell["parameters"]
    return int(parameters["SIZE"], 2) * int(parameters["WIDTH"], 2) > 4096


def _elaborate_platform_top(directory: Path) -> dict[str, list[Any]]:
    """Elaborate platform_top as the ASIC flow's synthesis reads it.

    Return its SRAM macro instances, as (hierarchical name, macro), and the
    memories of more than 4,096 bits that the RAM wrappers keep as arrays, as
    (name, rows, width), each in name order.
    """
    from test_run_yosys import YosysRunner

    yosys = shutil.which("yosys")
    if yosys is None or shutil.which("sv2v") is None:
        pytest.skip("yosys or sv2v is missing")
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
    config = (ROOT / "asic/config.mk").read_text()
    top_parameters = re.search(r"^export VERILOG_TOP_PARAMS = (.*)$", config, re.M)
    assert top_parameters
    words = top_parameters[1].split()
    netlist = directory / "platform_top.json"
    # The one-row approximation must not collapse the eight word banks of
    # the cached fetch buffer and remove three of each L1I way's four tiles.
    # The uncached buffer should still be eligible for the approximation.
    canonicalize = directory / "check_canonicalize.tcl"
    canonicalize.write_text(
        "yosys -import\n"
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
        f"chparam -set {name} {value} platform_top"
        for name, value in zip(words[0::2], words[1::2], strict=True)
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
    return {"macros": sorted(macros), "arrays": sorted(arrays)}


@pytest.fixture(scope="module")
def platform_top_rams(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[Any]]:
    """Elaborate platform_top once for the tests that follow."""
    return _elaborate_platform_top(tmp_path_factory.mktemp("platform_top"))


def test_large_ram_wrapper_memories_are_sram_macros(
    platform_top_rams: dict[str, list[Any]],
) -> None:
    """No wrapper memory of more than 4,096 bits falls back to an unlisted array."""
    arrays = platform_top_rams["arrays"]
    unexpected = [
        f"{name} ({rows} x {width})"
        for name, rows, width in arrays
        if not any(
            re.search(pattern, name) and (rows, width) == (want_rows, want_width)
            for pattern, want_rows, want_width in EXPECTED_WRAPPER_ARRAYS
        )
    ]
    assert not unexpected, (
        "no SRAM macro builds these RAM wrapper memories of more than 4,096 "
        "bits (select_macro in asic/sram/frost_sram_1w1r.sv, MACROS in "
        "asic/openram.py): " + "; ".join(unexpected)
    )
    vanished = [
        pattern
        for pattern, rows, width in EXPECTED_WRAPPER_ARRAYS
        if not any(
            re.search(pattern, name) and (found_rows, found_width) == (rows, width)
            for name, found_rows, found_width in arrays
        )
    ]
    assert not vanished, f"listed array memories that are no longer arrays: {vanished}"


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
        f"{ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv {cpu}/{source}.sv",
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
        ("no blocks", "missing 9 instances"),
        ("hit copies", "missing 4 instances of sram_1w1r_1024x20"),
        ("wrong type", "unexpected block"),
        ("fallback", "unexpected wrapper array"),
        ("missing array", "missing wrapper arrays"),
        ("unbound", "vdd must connect to VDD"),
        ("missing pin", "gnd must connect to VSS"),
        ("wrong net", "gnd must connect to VSS"),
    ],
)
def test_pdn_hook_checks_linked_blocks_and_bindings(
    tmp_path: Path, fault: str, error: str
) -> None:
    """Exercise the unconditional hook, including absence of any placement call."""
    macros = _configured_inventory()
    if fault == "no blocks":
        macros = []
    if fault == "hit copies":
        macros = [m for m in macros if "gen_hit_port" not in m[0]]
    if fault == "wrong type":
        macros[0] = (macros[0][0], "sram_1w1r_256x36")
    arrays = [
        ("u_backing_btb.gen_image[0].u_payload_ram", 62),
        ("u_backing_btb.gen_image[1].u_payload_ram", 62),
        ("u_backing_btb.u_update_ram", 177),
    ]
    if fault == "fallback":
        arrays.append(("l1d.tags", 21))
    if fault == "missing array":
        arrays.pop()
    (tmp_path / "1_2_yosys.log").write_text(
        "".join(
            f"Memory top/cpu.{name}.u_sram.gen_array.memory has dimensions 512 x {width} = {512 * width}\n"
            for name, width in arrays
        )
    )
    script = tmp_path / "pdn.tcl"
    script.write_text(
        f"set fault {{{fault}}}\nset ::env(LOG_DIR) {{{tmp_path}}}\n"
        + "set masters {"
        + " ".join(kind for _, kind in macros)
        + "}\n"
        + r"""
namespace eval ord {proc get_db_block {} {return block}}
proc block {method} {return $::masters}
proc inst {name method args} {
  switch $method {
    getMaster - getName {return $name}
    isBlock {return 1}
    findITerm {
      if {$::fault eq "missing pin" && $args eq "gnd"} {return NULL}
      return $args
    }
  }
}
foreach master $masters {interp alias {} $master {} inst $master}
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
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-2:] == ["physical VDD", "physical VSS"]
