#!/usr/bin/env python3

#    Copyright 2026 John Goodacre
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

"""Exercise the shared strict frontend checker and its read-set extraction.

All RTL reads run directly in FROST's Yosys; missing tools fail. Use
``./scripts/frost.py run python3 tests/slang_frontend.py`` for the manual CLI.
"""

from functools import cache
import importlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

import slang_frontend as slang
from test_sby_modules import _expand, _set_macros

sys.path.insert(0, str(slang.ROOT / "verif"))
try:
    sv_parsers = importlib.import_module("rva23").sv_parsers
finally:
    sys.path.pop(0)


def test_filelist_expansion_lists_each_file_once() -> None:
    """Nested dependencies occur once in their first-seen order."""
    entries = slang.expand_filelist(slang.ROOT / "hw/rtl/frost.f")
    assert len(entries) == len(set(entries))
    assert str(slang.ROOT / "hw/rtl/frost.sv") in entries


@pytest.mark.parametrize(
    ("filelist", "top", "parameters"),
    (
        ("ex_stage/alu/alu.f", "multiplier", ()),
        ("tomasulo/fu_shims/fu_shims.f", "int_muldiv_shim", (("VECTOR", "1"),)),
    ),
)
def test_standalone_execution_filelists(
    filelist: str, top: str, parameters: tuple[tuple[str, str], ...]
) -> None:
    """Execution file lists resolve their leaf modules with the CPU package."""
    cpu = slang.ROOT / "hw/rtl/cpu_and_mem/cpu"
    unit = slang.ReadUnit(
        ("-DSYNTHESIS",),
        (str(cpu / "riscv_pkg.sv"), *slang.expand_filelist(cpu / filelist)),
    )
    result = slang.run_case(slang.SlangCase(top, top, (unit,), parameters=parameters))
    assert result["returncode"] == 0, result["output"]


def test_recursive_filelist_is_an_error(tmp_path: Path) -> None:
    """A recursive source list fails instead of recursing indefinitely."""
    filelist = tmp_path / "recursive.f"
    filelist.write_text("-f recursive.f\n")
    with pytest.raises(ValueError, match="recursive filelist"):
        slang.expand_filelist(filelist)


def test_vector_views_cover_build_and_simulation_settings() -> None:
    """Vector branches elaborate for both boards and the simulation lengths."""
    x3, vcu118, *simulations = slang.vector_cases()
    board = (slang.ROOT / "boards/x3/x3_frost.sv").read_text()
    registry = (slang.ROOT / "tests/test_run_cocotb.py").read_text()
    board_vlen = re.search(r"\bparameter\s+int\s+unsigned\s+VLEN\s*=\s*(\d+)", board)
    assert board_vlen is not None
    assert re.search(r"\bparameter\s+bit\s+VECTOR\s*=\s*1'b1\b", board)
    assert re.search(r"\bparameter\s+bit\s+VECTOR_ADVERTISE\s*=\s*VECTOR\b", board)
    for name in ("VECTOR", "VLEN", "VECTOR_ADVERTISE"):
        assert f".{name}({name})" in board
    assert dict(x3.parameters)["VLEN"] == board_vlen[1]
    assert ".L1I_CACHE_BYTES(64 * 1024)" in board
    assert dict(x3.parameters)["L1I_CACHE_BYTES"] == str(64 * 1024)
    for hardware in (x3, vcu118):
        assert hardware.name.startswith("synthesis/")
        assert "-DFROST_XILINX_PRIMS" in hardware.units[0].options
        assert dict(hardware.parameters)["VECTOR_ADVERTISE"] == "1"
    assert "-DFROST_DDR_CAPACITY_LOG2_BYTES=31" in vcu118.units[0].options
    assert {
        "CLK_FREQ_HZ": "100000000",
        "VLEN": "256",
        "L1I_CACHE_BYTES": "32768",
        "L2_CACHE_BYTES": "4194304",
        "ENABLE_1G_ETH": "1",
    }.items() <= dict(vcu118.parameters).items()
    lengths = set(re.findall(r'"-GVLEN=(\d+)"', registry))
    assert {dict(case.parameters)["VLEN"] for case in simulations} == lengths
    for case in (x3, vcu118, *simulations):
        assert case.top == "frost"
        assert dict(case.parameters)["VECTOR"] == "1"


def test_x3_board_view_reads_the_scalar_build() -> None:
    """The scalar view reads the X3 board top with the --no-vector generics."""
    (case,) = slang.x3_board_cases()
    assert case.name == "synthesis/xilinx/scalar-x3/x3_frost"
    assert case.top == "x3_frost"
    assert dict(case.parameters) == {"VECTOR": "0", "VECTOR_ADVERTISE": "0"}
    (unit,) = case.units
    assert {"-DSYNTHESIS", "-DFROST_XILINX_PRIMS"} <= set(unit.options)
    assert str(slang.ROOT / "boards/x3/x3_frost.sv") in unit.sources
    board = (slang.ROOT / "boards/x3/x3_frost.sv").read_text()
    # The wrapper fixes the rest of the X3 configuration.
    for setting in (
        ".ENABLE_CACHED_TIER(1)",
        ".USE_BEHAVIORAL_DDR(0)",
        ".MISALIGNED_HW(1'b1)",
    ):
        assert setting in board
    tcl = (slang.ROOT / "fpga/build/build_step.tcl").read_text()
    assert "-generic VECTOR=0 -generic VECTOR_ADVERTISE=0" in tcl


def test_rvy_board_view_is_the_x3_view_with_rvy() -> None:
    """The X3 RVY views differ from the X3 vector view only in their defines.

    The RVY view adds FROST_RVY=1; the Zyhybrid view adds FROST_RVY_HYBRID=1.
    """
    (x3,) = (c for c in slang.vector_cases() if c.name.endswith("vector-x3/frost"))
    rvy, hybrid = slang.rvy_board_cases()
    assert rvy.name == "synthesis/xilinx/rvy-x3/frost"
    assert hybrid.name == "synthesis/xilinx/rvy-hybrid-x3/frost"
    assert rvy.units[0].options == (*x3.units[0].options, "-DFROST_RVY=1")
    assert hybrid.units[0].options == (
        *x3.units[0].options,
        "-DFROST_RVY=1",
        "-DFROST_RVY_HYBRID=1",
    )
    for case in (rvy, hybrid):
        assert case.parameters == x3.parameters


def test_formal_read_sets_preserve_task_defines_and_parameters(tmp_path: Path) -> None:
    """Task tags and per-read implicit defines retain the proof source view."""
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "dut.sv").touch()
    (formal / "dut.sby").write_text(
        "[tasks]\nprove proof\ncover\n[script]\n"
        "read -define PERSISTENT\nproof: verilog_defines -D PROOF=1\n"
        "read -sv dut.sv\nproof: read -formal -nosynthesis -D LOCAL dut.sv\n"
        "proof: chparam -set WIDTH 72 dut\n"
        "delete t:child\nprep -top dut\n[files]\ndut.sv\n"
    )
    prove, cover = slang.formal_cases(tmp_path)
    assert prove.staged_files is cover.staged_files
    assert prove.parameters == (("WIDTH", "72"),)
    assert prove.abstracts == ("child",)
    assert "-DSYNTHESIS" in prove.units[0].options
    assert "-DFORMAL" in prove.units[1].options
    assert "-DSYNTHESIS" not in prove.units[1].options
    assert "-DLOCAL" in prove.units[1].options
    assert all("-DPERSISTENT" in u.options for u in prove.units)
    assert "-DPROOF=1" in prove.units[1].options
    assert len(cover.units) == 1
    assert "-DPROOF=1" not in cover.units[0].options


def test_formal_design_reset_splits_views(tmp_path: Path) -> None:
    """A script that resets the design compares two views of one source."""
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "dut.sv").touch()
    (formal / "twin.sby").write_text(
        "[tasks]\nboth\n[script]\n"
        "read -sv -D SYNTHESIS dut.sv\nchparam -set WIDTH 8 dut\n"
        "hierarchy -top dut\ndesign -reset\n"
        "read -sv -D SYNTHESIS -D MACRO dut.sv\nhierarchy -top dut\n"
        "[files]\ndut.sv\n"
    )
    gold, gate = slang.formal_cases(tmp_path)
    assert (gold.name, gate.name) == ("formal/twin/both/1", "formal/twin/both/2")
    assert gold.parameters == (("WIDTH", "8"),)
    assert gate.parameters == ()
    assert "-DMACRO" not in gold.units[0].options
    assert "-DMACRO" in gate.units[0].options


def test_formal_copied_in_module_is_a_typed_black_box(tmp_path: Path) -> None:
    """An RTL module copied from a stashed design is not read again in the next view."""
    formal = tmp_path / "formal"
    rtl = tmp_path / "hw/rtl"
    formal.mkdir()
    rtl.mkdir(parents=True)
    for name in ("pkg.sv", "child.sv", "dut.sv"):
        (rtl / name).touch()
    (formal / "copy.sby").write_text(
        "[tasks]\nbmc\n[script]\n"
        "read_slang --top child --single-unit pkg.sv child.sv\n"
        "design -stash kept\ndesign -reset\n"
        "read -formal -sv pkg.sv\nread -formal -sv dut.sv\n"
        "design -copy-from kept -as child child\n"
        "design -copy-from kept -as renamed child\nprep -top dut\n"
        "[files]\n../hw/rtl/pkg.sv\n../hw/rtl/child.sv\n../hw/rtl/dut.sv\n"
    )
    child, dut = slang.formal_cases(tmp_path)
    assert (child.name, dut.name) == ("formal/copy/bmc/1", "formal/copy/bmc/2")
    assert (child.top, child.abstracts) == ("child", ())
    # The copy under another name is left to the view's own sources.
    assert (dut.top, dut.abstracts) == ("dut", ("child",))
    assert [Path(s).name for u in child.units for s in u.sources] == [
        "pkg.sv",
        "child.sv",
    ]
    assert [Path(s).name for u in dut.units for s in u.sources] == ["pkg.sv", "dut.sv"]


def test_formal_read_slang_extracts_top_and_defines(tmp_path: Path) -> None:
    """A read_slang view records its top, defines and typed blackboxes."""
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "dut.sv").touch()
    (formal / "slang_view.sby").write_text(
        "[tasks]\nequiv\n[script]\n"
        "read_slang --top dut --single-unit -DSYNTHESIS -DEXTRA -GWIDTH=16 "
        "--blackboxed-module upstream --blackboxed-module downstream dut.sv\n"
        "cutpoint -blackbox\n"
        "[files]\ndut.sv\n"
    )
    (case,) = slang.formal_cases(tmp_path)
    assert case.top == "dut"
    assert case.parameters == (("WIDTH", "16"),)
    assert case.units[0].blackboxes == ("upstream", "downstream")
    assert "-DSYNTHESIS" in case.units[0].options
    assert "-DEXTRA" in case.units[0].options
    assert case.units[0].options.count("-DSYNTHESIS") == 1


def _undeclared_top_parameters(cases: list[slang.SlangCase]) -> list[str]:
    """Check override spelling against modules supplied by each read set."""
    parsers = sv_parsers(slang.ROOT)

    @cache
    def parameters(
        unit: slang.ReadUnit, staged: tuple[tuple[str, Path], ...], top: str
    ) -> set[str]:
        files = {name: str(path) for name, path in staged}
        files.update((name, name) for name in unit.sources)
        defines: dict[str, str] = {}
        _set_macros(unit.options, defines)
        found = set()
        # formal_cases passes each proof read set as one Slang compilation
        # unit. Directives carry across its files until the next read set.
        for name in unit.sources:
            active = " ".join(_expand(name, files, defines, {}, []))
            if top not in active:
                continue
            # Expansion elides string contents, leaving those default values empty.
            active = re.sub(r"=(?=\s*[,)])", "=0", active)
            found.update(parsers._parse_sv_module_param_defaults(active, top))
        return found

    errors = []
    for case in cases:
        if not case.parameters:
            continue
        declared = set().union(
            *(parameters(unit, case.staged_files, case.top) for unit in case.units)
        )
        for name, _ in case.parameters:
            if name not in declared:
                errors.append(f"{case.name}: {case.top} has no parameter {name}")
    return errors


@pytest.fixture(scope="module")
def _checkout_formal_cases() -> list[slang.SlangCase]:
    """Extract a shared inventory for the checks that inspect formal read sets."""
    return slang.formal_cases()


def test_formal_top_overrides_are_declared(
    _checkout_formal_cases: list[slang.SlangCase],
) -> None:
    """read_slang may accept a top override whose name does not exist."""
    errors = _undeclared_top_parameters(_checkout_formal_cases)
    assert not errors, "\n".join(errors)


def test_formal_top_override_guard_uses_the_top_module(tmp_path: Path) -> None:
    """A declared name must belong to the selected top and be outside comments."""
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "dut.sv").write_text(
        'module child #(parameter int HEIGHT=7) (); endmodule\n`include "inner.svh"\n'
    )
    (formal / "inner.svh").write_text(
        "`ifdef INACTIVE\nmodule dut #(parameter int HEIGHT=8) ();\n`else\n"
        "module dut #(parameter int WIDTH=8, COUNT=WIDTH+1, "
        'ENC=$clog2(COUNT), parameter string TEXT="also // ignored)" '
        "/* parameter int HEIGHT=8 */) ();\n`endif\nendmodule\n"
    )
    (formal / "unread.sv").write_text(
        "module dut #(parameter int HEIGHT=7) (); endmodule\n"
    )
    (formal / "shape.sby").write_text(
        "[tasks]\nchecked\n[script]\n"
        "read_slang --single-unit --top dut -GWIDTH=16 -GCOUNT=10 -GENC=5 -GTEXT=0 -GHEIGHT=3 dut.sv\n"
        "[files]\ndut.sv\ninner.svh\nunread.sv\n"
    )
    assert _undeclared_top_parameters(slang.formal_cases(tmp_path)) == [
        "formal/shape/checked: dut has no parameter HEIGHT"
    ]


def test_formal_top_override_respects_compilation_units(tmp_path: Path) -> None:
    """A source macro applies throughout its read set but expires at its edge."""
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "defs.sv").write_text("`define USE_HEIGHT\nmodule marker; endmodule\n")
    (formal / "dut.sv").write_text(
        "`ifdef USE_HEIGHT\nmodule dut #(parameter int HEIGHT=8) ();\n"
        "`else\nmodule dut #(parameter int WIDTH=8) ();\n`endif\nendmodule\n"
    )
    (formal / "shape.sby").write_text(
        "[tasks]\nshared\nseparate\n[script]\n"
        "shared: read_slang --single-unit --top dut -GHEIGHT=3 defs.sv dut.sv\n"
        "separate: read_slang --single-unit --top marker defs.sv\n"
        "separate: read_slang --single-unit --top dut -GHEIGHT=3 dut.sv\n"
        "[files]\ndefs.sv\ndut.sv\n"
    )
    assert _undeclared_top_parameters(slang.formal_cases(tmp_path)) == [
        "formal/shape/separate: dut has no parameter HEIGHT"
    ]


def test_missing_tool_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing frontend is a failure, never a pytest skip."""
    monkeypatch.setattr(slang.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="yosys is missing"):
        slang.check()


def test_nonzero_exit_is_never_waived(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Even a nonzero exit without a source diagnostic fails the check."""

    def fail(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 3, "", "front end stopped")

    monkeypatch.setattr(slang.subprocess, "run", fail)
    result = slang.run_case(slang.SlangCase("failure", "dut", ()))
    assert result["returncode"] == 3
    assert "yosys exited with status 3" in result["errors"]


def _assert_negative_diagnostic(
    tmp_path: Path, source: str, expected_line: int, expected_pattern: str
) -> None:
    """Require a known-good unit to pass first, then match exact diagnostic location and kind."""
    good_path = tmp_path / "good.sv"
    good_path.write_text(
        "module dut(output logic [3:0] y);\n"
        "  logic ok;\n"
        "  assign ok = 1'b1;\n"
        "  assign y = {3'b0, ok};\n"
        "endmodule\n"
    )
    good_case = slang.SlangCase(
        "synthesis/mutation/good", "dut", (slang.ReadUnit((), (str(good_path),)),)
    )
    good_result = slang.run_case(good_case)
    assert good_result["returncode"] == 0, good_result["errors"]
    assert good_result["errors"] == []

    bad_path = tmp_path / "dut.sv"
    bad_path.write_text(source)
    bad_case = slang.SlangCase(
        "synthesis/mutation/dut", "dut", (slang.ReadUnit((), (str(bad_path),)),)
    )
    result = slang.run_case(bad_case)
    assert result["returncode"] != 0
    assert result["errors"]
    location_and_kind = re.compile(
        rf"(?:^|[/\\]){re.escape(bad_path.name)}:{expected_line}:\s*ERROR:.*{expected_pattern}"
    )
    assert any(location_and_kind.search(line) for line in result["errors"]), (
        f"expected diagnostic matching {location_and_kind.pattern!r}, "
        f"got {result['errors']!r}"
    )


def test_formal_fetch_sideband_store_stages_reference_header(
    tmp_path: Path, _checkout_formal_cases: list[slang.SlangCase]
) -> None:
    """fetch_sideband_store.sby stages fetch_store_reference/fetch_accepted.svh, not formal/fetch_accepted.svh."""
    ref_header = (
        slang.ROOT / "formal/fetch_store_reference/fetch_accepted.svh"
    ).resolve()
    port_header = (slang.ROOT / "formal/fetch_accepted.svh").resolve()
    ref_bytes = ref_header.read_bytes()
    port_bytes = port_header.read_bytes()
    assert ref_bytes != port_bytes
    assert (
        ref_header.read_text().splitlines()[18]
        != port_header.read_text().splitlines()[18]
    )

    sideband_cases = [
        case
        for case in _checkout_formal_cases
        if case.name.startswith("formal/fetch_sideband_store/")
    ]
    assert sideband_cases
    for case in sideband_cases:
        staged_map = dict(case.staged_files)
        assert staged_map["fetch_accepted.svh"] == ref_header
        assert port_header not in staged_map.values()
        for unit in case.units:
            assert not any(opt.startswith("-I") for opt in unit.options), unit.options

        includes, by_source, by_dest = slang.stage_files(
            case.staged_files, tmp_path / case.name.replace("/", "_")
        )
        assert len(includes) == 1
        assert by_dest["fetch_accepted.svh"].read_bytes() == ref_bytes
        assert by_dest["fetch_accepted.svh"].read_bytes() != port_bytes
        assert by_source[ref_header] == by_dest["fetch_accepted.svh"]

    # Confirm the reverse staging (formal/fetch_accepted.svh) materializes its own bytes.
    _, _, rev_dest = slang.stage_files(
        (("fetch_accepted.svh", port_header),), tmp_path / "port_stage"
    )
    assert rev_dest["fetch_accepted.svh"].read_bytes() == port_bytes
    assert rev_dest["fetch_accepted.svh"].read_bytes() != ref_bytes


def test_ambiguous_staged_same_basename_destinations_are_rejected(
    tmp_path: Path,
) -> None:
    """Duplicate or same-basename staged destinations and escaping paths fail closed."""
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    hdr_a = dir_a / "shared.svh"
    hdr_b = dir_b / "shared.svh"
    hdr_a.write_text("localparam int S = 1;\n")
    hdr_b.write_text("localparam int S = 2;\n")

    with pytest.raises(ValueError, match="ambiguous staged destination"):
        slang.validate_staged_files((("shared.svh", hdr_a), ("shared.svh", hdr_b)))

    with pytest.raises(ValueError, match="ambiguous staged basename"):
        slang.validate_staged_files((("a/shared.svh", hdr_a), ("b/shared.svh", hdr_b)))

    with pytest.raises(ValueError, match="ambiguous staged basename"):
        slang.run_case(
            slang.SlangCase(
                "formal/ambiguous/default",
                "dut",
                (),
                staged_files=(("a/shared.svh", hdr_a), ("b/shared.svh", hdr_b)),
            )
        )

    for bad_dest in ("", "/abs/shared.svh", "../shared.svh", "a/../shared.svh"):
        with pytest.raises(ValueError, match="invalid staged destination"):
            slang.validate_staged_files(((bad_dest, hdr_a),))

    # A .sby listing two same-basename headers in [files] is rejected during extraction.
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "dut.sv").write_text("module dut; endmodule\n")
    (formal / "dup.sby").write_text(
        "[tasks]\ndefault\n[script]\nread -sv dut.sv\nprep -top dut\n"
        "[files]\ndut.sv\n../dir_a/shared.svh\n../dir_b/shared.svh\n"
    )
    with pytest.raises(
        slang.sby_config.ConfigError, match="duplicate file destination"
    ):
        slang.formal_cases(tmp_path)


@pytest.mark.parametrize(
    ("staged_dir_name", "decoy_dir_name"),
    [
        ("z_staged", "a_decoy"),
        ("a_staged", "z_decoy"),
    ],
)
def test_staged_include_lookup_ignores_dir_order_and_unstaged_decoys(
    tmp_path: Path, staged_dir_name: str, decoy_dir_name: str
) -> None:
    """Opposing-sentinel headers resolve strictly from the staged destination map in any dir order."""
    formal = tmp_path / "formal"
    staged_dir = formal / staged_dir_name
    decoy_dir = formal / decoy_dir_name
    staged_dir.mkdir(parents=True)
    decoy_dir.mkdir(parents=True)

    # Put a decoy header both in decoy_dir AND directly in formal/ (sby.parent)
    # and beside dut.sv to verify neither sby.parent nor source-parent leaks.
    good_header = staged_dir / "sentinel.svh"
    bad_header = decoy_dir / "sentinel.svh"
    parent_decoy = formal / "sentinel.svh"
    good_text = "localparam logic SENTINEL_GOOD = 1'b1;\nassign y = SENTINEL_GOOD;\n"
    bad_text = "assign y = opposing_bad_sentinel_undeclared;\n"
    good_header.write_text(good_text)
    bad_header.write_text(bad_text)
    parent_decoy.write_text(bad_text)

    dut_sv = decoy_dir / "dut.sv"
    dut_sv.write_text(
        'module dut(output logic y);\n  `include "sentinel.svh"\nendmodule\n'
    )

    sby_good = formal / "pick_good.sby"
    sby_good.write_text(
        "[tasks]\nprove\n[script]\nread -formal -sv dut.sv\nprep -top dut\n"
        f"[files]\n{decoy_dir_name}/dut.sv\n{staged_dir_name}/sentinel.svh\n"
    )
    sby_bad = formal / "pick_bad.sby"
    sby_bad.write_text(
        "[tasks]\nprove\n[script]\nread -formal -sv dut.sv\nprep -top dut\n"
        f"[files]\n{decoy_dir_name}/dut.sv\n{decoy_dir_name}/sentinel.svh\n"
    )

    extracted = {c.name: c for c in slang.formal_cases(tmp_path)}
    good_case = extracted["formal/pick_good/prove"]
    bad_case = extracted["formal/pick_bad/prove"]
    assert dict(good_case.staged_files)["sentinel.svh"] == good_header.resolve()
    assert dict(bad_case.staged_files)["sentinel.svh"] == bad_header.resolve()
    assert not any(opt.startswith("-I") for opt in good_case.units[0].options)

    _, _, good_staged = slang.stage_files(
        good_case.staged_files, tmp_path / "stage_good"
    )
    _, _, bad_staged = slang.stage_files(bad_case.staged_files, tmp_path / "stage_bad")
    assert good_staged["sentinel.svh"].read_text() == good_text
    assert bad_staged["sentinel.svh"].read_text() == bad_text

    # Run real read_slang on both opposing-sentinel cases.
    good_res = slang.run_case(good_case)
    assert good_res["returncode"] == 0, good_res["errors"]
    assert good_res["errors"] == []

    bad_res = slang.run_case(bad_case)
    assert bad_res["returncode"] != 0
    assert any(
        "sentinel.svh:1:" in line and "opposing_bad_sentinel_undeclared" in line
        for line in bad_res["errors"]
    ), bad_res["errors"]


def test_negative_diagnostic_checker_rejects_tool_failure_timeout_and_wrong_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Missing frontend, timeout, wrong line or unrelated parse errors fail the negative test."""
    sample = "module dut(output wire y);\n  assign y = undeclared;\nendmodule\n"
    pattern = r"use of undeclared identifier 'undeclared'"

    # 1. Missing/broken frontend fails on the known-good baseline unit.
    monkeypatch.setattr(
        slang,
        "run_case",
        lambda case: {
            "name": case.name,
            "tasks": (),
            "returncode": 1,
            "seconds": 0.0,
            "errors": ["ERROR: No such command: read_slang"],
            "output": "",
        },
    )
    with pytest.raises(AssertionError):
        _assert_negative_diagnostic(tmp_path, sample, 2, pattern)

    # 2. Timeout fails the test instead of passing as a negative.
    def timeout_on_bad(case: slang.SlangCase) -> slang.SlangResult:
        if case.name.endswith("/good"):
            return {
                "name": case.name,
                "tasks": (),
                "returncode": 0,
                "seconds": 0.0,
                "errors": [],
                "output": "",
            }
        raise subprocess.TimeoutExpired(["yosys"], slang.TIMEOUT_SECONDS)

    monkeypatch.setattr(slang, "run_case", timeout_on_bad)
    with pytest.raises(subprocess.TimeoutExpired):
        _assert_negative_diagnostic(tmp_path, sample, 2, pattern)

    # 3. Unrelated parse error or wrong line number fails even when good unit passes.
    for wrong_error in (
        "dut.sv:2: ERROR: expected ';'",
        "dut.sv:99: ERROR: use of undeclared identifier 'undeclared'",
        "ERROR: No such command: read_slang",
    ):

        def wrong_diag(
            case: slang.SlangCase, msg: str = wrong_error
        ) -> slang.SlangResult:
            if case.name.endswith("/good"):
                return {
                    "name": case.name,
                    "tasks": (),
                    "returncode": 0,
                    "seconds": 0.0,
                    "errors": [],
                    "output": "",
                }
            return {
                "name": case.name,
                "tasks": (),
                "returncode": 1,
                "seconds": 0.0,
                "errors": [msg],
                "output": msg,
            }

        monkeypatch.setattr(slang, "run_case", wrong_diag)
        with pytest.raises(AssertionError, match="expected diagnostic matching"):
            _assert_negative_diagnostic(tmp_path, sample, 2, pattern)


@pytest.mark.parametrize(
    ("source", "expected_line", "expected_pattern"),
    [
        (
            "module dut(output logic y);\n  assign y = later;\n  logic later;\nendmodule\n",
            2,
            r"identifier 'later' used before its declaration",
        ),
        (
            "module dut(output wire y);\n  assign y = undeclared;\nendmodule\n",
            2,
            r"use of undeclared identifier 'undeclared'",
        ),
        (
            "module dut(output logic [3:0] y);\n  assign y = 4'b1 << 4;\nendmodule\n",
            2,
            r"shift count of '4' overflows 4-bit operand \[-Wshift-count-overflow\]",
        ),
    ],
)
def test_rejects_semantic_errors_and_promoted_warnings(
    tmp_path: Path, source: str, expected_line: int, expected_pattern: str
) -> None:
    """Real frontend diagnostics accept a good unit, then match exact location and error kind."""
    _assert_negative_diagnostic(tmp_path, source, expected_line, expected_pattern)


def test_slang_reads_the_rtl() -> None:
    """Run every required view through the shared checker inside FROST."""
    assert slang.check() == 0


@pytest.mark.parametrize(
    "board,vlen,override,expected",
    (
        ("x3", 256, None, 4),
        ("x3", 256, 2, 2),
        ("vcu118", 128, None, 2),
        ("vcu118", 256, None, 2),
        ("vcu118", 256, 4, 4),
        ("vcu118", 512, None, 2),
        ("vcu118", 512, 4, 4),
        ("rvfi", 256, 2, 2),
    ),
)
def test_board_fp_lanes(
    tmp_path: Path, board: str, vlen: int, override: int | None, expected: int
) -> None:
    """Check the executor reached from both boards and the RVFI memory platform."""
    top = "frost" if board == "rvfi" else f"{board}_frost"
    settings = [f".VLEN({vlen})"]
    if board != "x3":
        settings.extend((".VECTOR(1)", ".VECTOR_ADVERTISE(1)"))
    if override is not None:
        settings.append(f".VECTOR_FP_LANES({override})")
    if board == "rvfi":
        parent = "dut.cpu_and_memory_subsystem"
    else:
        subsystem = "subsystem" if board == "x3" else "u_frost_subsystem"
        parent = f"dut.{subsystem}.frost_processor.cpu_and_memory_subsystem.cpu.hart"
    fp = f"{parent}.cpu_inst.gen_vector_unit.u_vec_unit.u_engine.u_fp_exec"
    probe = tmp_path / "check_lanes.sv"
    probe.write_text(
        f"""
module check_lanes;
  {top} #({", ".join(settings)}) dut ();
  if ({fp}.VLEN != {vlen} || {fp}.LANES != {expected})
    $error("wrong FP lane configuration at executor");
  if ({fp}.Bf16Rolling != {int(vlen in (256, 512) and expected == 2)})
    $error("wrong BF16 read-ahead at executor");
endmodule
"""
    )
    if board == "x3":
        board_unit = slang.x3_board_cases()[0].units[0]
    elif board == "rvfi":
        sim = slang.profile_top_cases("frost")[1].units[0]
        board_unit = slang.ReadUnit(
            (*sim.options, "-DFROST_RVFI_MEMORY"),
            (*sim.sources, str(slang.ROOT / "hw/sim/frost_rvfi_platform.sv")),
        )
    else:
        entries = slang.expand_filelist(slang.ROOT / "boards/vcu118/vcu118_frost.f")
        stubs = (
            "tests/slang/x3_board_ip.sv",
            "tests/fixtures/jtag_write_model.sv",
            "tests/fixtures/x3/BUFGCE_DIV.sv",
            "tests/fixtures/vcu118/ddr_subsys_wrapper.sv",
            "verif/cocotb_tests/MMCME4_ADV.sv",
            "verif/cocotb_tests/nic/vcu118_nic_gty_wiz.sv",
            "verif/cocotb_tests/nic/vcu118_pcs_pma_1g.sv",
            "tests/slang/STARTUPE3.sv",
        )
        board_unit = slang.ReadUnit(
            (
                "-DSYNTHESIS",
                "-DFROST_XILINX_PRIMS",
                *(p for p in entries if p.startswith("-I")),
            ),
            (
                *(p for p in entries if not p.startswith("-I")),
                str(slang.PRIMITIVES),
                *(str(slang.ROOT / p) for p in stubs),
            ),
        )
    unit = slang.ReadUnit(
        (
            *board_unit.options,
            "--allow-hierarchical-const",
            "-Wno-unconnected-input-port",
            "-Wno-unconnected-output-port",
            "-Wno-unconnected-inout-port",
        ),
        (*board_unit.sources, str(probe)),
    )
    result = slang.run_case(slang.SlangCase(board, "check_lanes", (unit,)))
    assert result["returncode"] == 0, result["output"][-3000:]


@pytest.mark.parametrize(
    "vlen,lanes", ((128, 4), (256, 0), (512, 1), (256, 3), (512, 8), (192, 2))
)
def test_invalid_fp_lanes(vlen: int, lanes: int) -> None:
    """Unsupported widths fail even when simulation assertions are absent."""
    case = slang.SlangCase(
        "invalid vector FP lanes",
        "vec_fp_exec",
        slang.vector_cases()[0].units,
        parameters=(("VLEN", str(vlen)), ("LANES", str(lanes))),
    )
    result = slang.run_case(case)
    assert (
        result["returncode"] and "vec_fp_exec requires 2 FP lanes" in result["output"]
    ), result["output"][-3000:]


if __name__ == "__main__":
    raise SystemExit(slang.main())
