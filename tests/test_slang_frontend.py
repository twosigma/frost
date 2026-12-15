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

import re
import subprocess
from pathlib import Path

import pytest

import slang_frontend as slang


def test_filelist_expansion_lists_each_file_once() -> None:
    """Nested dependencies occur once in their first-seen order."""
    entries = slang.expand_filelist(slang.ROOT / "hw/rtl/frost.f")
    assert len(entries) == len(set(entries))
    assert str(slang.ROOT / "hw/rtl/frost.sv") in entries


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
    for hardware in (x3, vcu118):
        assert hardware.name.startswith("synthesis/")
        assert "-DFROST_XILINX_PRIMS" in hardware.units[0].options
        assert dict(hardware.parameters)["VECTOR_ADVERTISE"] == "1"
    assert "-DFROST_DDR_CAPACITY_LOG2_BYTES=31" in vcu118.units[0].options
    assert {
        "CLK_FREQ_HZ": "162500000",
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


def test_rvy_board_view_is_the_x3_view_with_rvy_and_without_vector() -> None:
    """The X3 RVY views differ from the X3 vector view only in their defines and VECTOR.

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
        assert dict(case.parameters) == {**dict(x3.parameters), "VECTOR": "0"}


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


@pytest.mark.parametrize(
    "source",
    [
        "module dut(output logic y); assign y = later; logic later; endmodule",
        "module dut(output wire y); assign y = undeclared; endmodule",
        "module dut(output logic [3:0] y); assign y = 4'b1 << 4; endmodule",
    ],
)
def test_rejects_semantic_errors_and_promoted_warnings(
    tmp_path: Path, source: str
) -> None:
    """Real frontend diagnostics reject bad source and overflow warnings."""
    path = tmp_path / "dut.sv"
    path.write_text(source)
    case = slang.SlangCase(
        "synthesis/mutation/dut", "dut", (slang.ReadUnit((), (str(path),)),)
    )
    result = slang.run_case(case)
    assert result["returncode"] != 0
    assert result["errors"]


def test_slang_reads_the_rtl() -> None:
    """Run every required view through the shared checker inside FROST."""
    assert slang.check() == 0


if __name__ == "__main__":
    raise SystemExit(slang.main())
