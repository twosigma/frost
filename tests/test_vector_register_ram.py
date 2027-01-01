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

"""Exercise the vector register RAM check through the synthesis stage."""

import os
import subprocess
from pathlib import Path

import pytest

BUILD = Path(__file__).resolve().parents[1] / "fpga/build/build_step.tcl"

MODEL = r"""
set vrf {subsystem/gen_vector_unit.u_vec_unit/u_engine/u_vrf}
set good {
    REF_NAME RAMB36E2 WRITE_MODE_B READ_FIRST CLOCK_DOMAINS COMMON
    READ_WIDTH_A 72 WRITE_WIDTH_B 72
}
set cells [dict create]
if {$::env(CASE) ne "empty"} {
    for {set w 0} {$w < 2} {incr w} {
        for {set r 1} {$r <= 5} {incr r} {
            for {set b 0} {$b < $::env(WIDTH) / 64} {incr b} {
                set other "$vrf/gen_w\[$w\].mem_reg_${r}_$b"
                dict set cells $other $good
            }
        }
    }
    switch -- $::env(CASE) {
        asymmetric {
            dict set cells $other REF_NAME RAMB18E2
            dict set cells $other READ_WIDTH_A 18
            dict set cells $other WRITE_WIDTH_B 36
            dict set cells ${other}_half [dict get $cells $other]
        }
        missing {dict unset cells $other}
        extra {dict set cells ${other}_extra $good}
        uram {dict set cells ${other}_uram REF_NAME URAM288}
        distributed {dict set cells ${other}_lutram REF_NAME RAMD64E}
        two - imbalanced {
            dict for {name props} $cells {dict set cells second/$name $props}
            if {$::env(CASE) eq "imbalanced"} {
                dict unset cells $other
                dict set cells second/${other}_extra $good
            }
        }
        unsupported {dict set cells $other REF_NAME RAMB36E1}
        explicit_polarity {
            dict set cells $other IS_CLKARDCLK_INVERTED 0
            dict set cells $other IS_CLKBWRCLK_INVERTED 1'b0
        }
        write_mode {dict set cells $other WRITE_MODE_B WRITE_FIRST}
        domains {dict set cells $other CLOCK_DOMAINS INDEPENDENT}
        inverted_a {dict set cells $other IS_CLKARDCLK_INVERTED 1}
        inverted_b {dict set cells $other IS_CLKBWRCLK_INVERTED 1}
        true_dual_port {
            dict set cells $other READ_WIDTH_A 36
            dict set cells $other WRITE_WIDTH_B 36
        }
    }
}

rename source original_source
proc source {path} {
    if {[file tail $path] in {
        x3_gty_ip.tcl vcu118_gty_ip.tcl x3_ddr_bd.tcl vcu118_ddr_bd.tcl
        cpu_clock_boundary.tcl vcu118_cdc.tcl ddr_isolation.tcl nic_recovery.tcl
    }} {return}
    uplevel 1 [list original_source $path]
}

proc unknown {cmd args} {
    switch -- $cmd {
        set_param - create_project - set_property - current_project -
        create_ip - get_ips - create_x3_gty_ip - create_vcu118_gty_ip -
        generate_target - create_x3_ddr_bd - create_vcu118_ddr_bd -
        get_files - make_wrapper - add_files - current_fileset -
        read_verilog - read_mem - read_xdc - set_msg_config -
        report_timing_summary - frost_ddr::check - frost_nic::check {return {}}
        default {error "Unexpected command $cmd $args"}
    }
}

proc synth_design {args} {set ::synthesized 1}
proc write_checkpoint {args} {puts CHECKPOINT; exit 0}

proc get_cells {args} {
    set filter [lindex $args end]
    if {[string match *LDCE* $filter]} {return {}}
    if {![info exists ::synthesized]} {error "RAM query before synthesis"}
    if {$::env(EXPECT_VECTOR) eq "0"} {error "RAM query in a scalar build"}
    if {$args ne [list -quiet -hierarchical -filter $filter] ||
        [string trim $filter] ne {IS_PRIMITIVE && (REF_NAME =~ "RAM*" || REF_NAME =~ "URAM*") && NAME =~ "*/u_vrf/*"}} {
        error "Unexpected block RAM filter: $args"
    }
    return [dict keys $::cells]
}

proc get_property {property object args} {
    if {$property eq "NAME"} {return $object}
    if {$property eq "-quiet"} {
        set property $object
        set object [lindex $args 0]
        if {![dict exists $::cells $object $property]} {return {}}
    }
    if {$property in {include_dirs verilog_define}} {return {}}
    return [dict get $::cells $object $property]
}

proc get_pins {quiet of_objects cell filter comparison} {
    if {$quiet ne "-quiet" || $of_objects ne "-of_objects" || $filter ne "-filter" ||
        ![dict exists $::cells $cell] ||
        ![regexp {^REF_PIN_NAME == (CLKARDCLK|CLKBWRCLK)$} $comparison -> name]} {
        error "Unexpected clock pin query"
    }
    return [list $cell/$name]
}

proc get_nets {quiet top of_objects pin} {
    if {$quiet ne "-quiet" || $top ne "-top_net_of_hierarchical_group" ||
        $of_objects ne "-of_objects" || [llength $pin] != 1} {
        error "Expected one pin and a top-level net lookup"
    }
    set pin [lindex $pin 0]
    if {$::env(CASE) eq "disconnected" && [file tail $pin] eq "CLKARDCLK"} {return {}}
    if {$::env(CASE) eq "different_net" && $pin eq "$::other/CLKBWRCLK"} {return other_clk}
    return "$::vrf/i_clk"
}

# Exercise the per-hart accounting independently of the single-hart boards.
if {$::env(CASE) in {two imbalanced missing_hart}} {
    set synthesized 1
    source [file join [file dirname $::env(BUILD)] vector_register_ram.tcl]
    frost_vector_register_ram::check 1 $::env(WIDTH) 2
    exit 0
}
set argv [list $::env(BOARD) synth Default {} 0]
set argc [llength $argv]
source $::env(BUILD)
error "Synthesis did not write a checkpoint"
"""


@pytest.mark.parametrize(
    ("board", "vector", "expected_vector", "case", "error"),
    [
        ("x3", None, True, "good", None),
        ("vcu118", "1", True, "narrow", None),
        ("vcu118", "1", True, "wide", None),
        ("vcu118", "1", True, "missing", "has 78 RAMB18 equivalents, expected 80"),
        ("x3", None, True, "extra", "has 82 RAMB18 equivalents, expected 80"),
        ("vcu118", "1", True, "uram", "unsupported primitive URAM288"),
        ("x3", None, True, "distributed", "unsupported primitive RAMD64E"),
        ("x3", None, True, "two", None),
        ("x3", None, True, "imbalanced", "has 78 RAMB18 equivalents, expected 80"),
        ("x3", None, True, "missing_hart", "found 1 instances, expected 2"),
        ("vcu118", "1", True, "good", None),
        ("x3", None, True, "explicit_polarity", None),
        ("vcu118", "1", True, "asymmetric", None),
        ("vcu118", "1", True, "unsupported", "unsupported primitive RAMB36E1"),
        ("x3", "0", False, "empty", None),
        ("vcu118", None, False, "empty", None),
        ("x3", None, True, "empty", "no block RAM primitives found under u_vrf"),
        (
            "x3",
            None,
            True,
            "write_mode",
            "WRITE_MODE_B='WRITE_FIRST', expected READ_FIRST",
        ),
        ("x3", None, True, "domains", "CLOCK_DOMAINS='INDEPENDENT', expected COMMON"),
        ("x3", None, True, "inverted_a", "IS_CLKARDCLK_INVERTED='1'"),
        ("x3", None, True, "inverted_b", "IS_CLKBWRCLK_INVERTED='1'"),
        ("x3", None, True, "different_net", "same net on CLKARDCLK and CLKBWRCLK"),
        ("x3", None, True, "disconnected", "must have one net on CLKARDCLK, found 0"),
        ("x3", None, True, "true_dual_port", "READ_WIDTH_A=36, WRITE_WIDTH_B=36"),
    ],
)
def test_synthesis_vector_register_ram(
    tmp_path: Path,
    board: str,
    vector: str | None,
    expected_vector: bool,
    case: str,
    error: str | None,
) -> None:
    """Check the recorded RAM properties before a synthesis checkpoint is written."""
    script = tmp_path / "netlist.tcl"
    script.write_text(MODEL)
    env = {
        **{key: val for key, val in os.environ.items() if not key.startswith("FROST_")},
        "BOARD": board,
        "BUILD": str(BUILD),
        "CASE": case,
        "EXPECT_VECTOR": str(int(expected_vector)),
        "FROST_DDR_CAPACITY_LOG2_BYTES": "30" if board == "x3" else "31",
    }
    if vector is not None:
        env["FROST_VECTOR"] = vector
    width = {"narrow": 128, "wide": 512}.get(case, 256)
    env["WIDTH"] = str(width)
    if width != 256:
        env["FROST_VLEN"] = str(width)
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    output = result.stdout + result.stderr
    if error is None:
        assert result.returncode == 0, output
        assert ("CHECKPOINT" in result.stdout) is (case != "two")
        cells = {"narrow": 20, "wide": 80, "asymmetric": 41, "two": 80}.get(case, 40)
        if expected_vector:
            assert (
                f"checked read-first common-clock mapping on {cells} block RAMs"
                in output
            )
        else:
            assert "checked read-first" not in output
    else:
        assert result.returncode != 0, output
        assert error in result.stderr
        assert "CHECKPOINT" not in result.stdout
