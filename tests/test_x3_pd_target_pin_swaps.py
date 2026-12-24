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

"""Test the diagnostic pin-swap helper and the place step's single placement."""

import os
from pathlib import Path
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

TCL_MODEL = r"""

set prefix subsystem/frost_processor/cpu_and_memory_subsystem/cpu/hart/cpu_inst/if_stage_inst/c_ext_state_inst
set first ${prefix}/u_pd_target_compressed_candidate_i_12
set second ${prefix}/u_pd_target_compressed_candidate_i_2
set model [dict create]
foreach cell [list $first $second] ref {LUT3 LUT4} init {8'hB8 16'hBF80} site {SLICE_X63Y358 SLICE_X67Y361} map {{I0:A5 I1:A6 I2:A4} {I0:A5 I1:A6 I2:A4 I3:A3}} {
    set row [dict create NAME $cell REF_NAME $ref INIT $init LOC $site BEL SLICEL.D6LUT IS_LOC_FIXED 0 IS_BEL_FIXED 0 LOCK_PINS {} map $map]
    dict set model $cell $row
}
set original $model
set mutations {}
set place_count 0
set fail_second_once 0
set occupied_sibling 0
set broken_pin 0
proc get_property {property object} {
    global model
    if {$property eq "REF_PIN_NAME"} {return [file tail $object]}
    return [dict get $model $object $property]
}
proc get_cells {args} {
    global model occupied_sibling
    if {[lsearch -exact $args -of_objects] >= 0} {
        if {$occupied_sibling} {return unexpected_sibling}
        return {}
    }
    set name [lindex $args end]
    if {[dict exists $model $name]} {return $name}
    return {}
}
proc get_pins {args} {
    global model
    set cell [lindex $args [expr {[lsearch -exact $args -of_objects] + 1}]]
    set result {}
    foreach pair [dict get $model $cell map] {lappend result $cell/[lindex [split $pair :] 0]}
    if {[lsearch -exact $args -filter] < 0} {lappend result $cell/O}
    return $result
}
proc get_bel_pins {args} {
    global model broken_pin
    if {$broken_pin} {return {ambiguous0 ambiguous1}}
    set pin [lindex $args end]; set cell [file dirname $pin]; set logical [file tail $pin]
    foreach pair [dict get $model $cell map] {
        lassign [split $pair :] key value
        if {$key eq $logical} {return [dict get $model $cell LOC]/D6LUT/$value}
    }
    error "No mapping for $pin"
}
proc get_nets {args} {return net_[lindex $args end]}
proc get_bels {args} {return [lindex $args end]}
proc unplace_cell {cell} {
    global model mutations
    lappend mutations [list unplace_cell $cell]
    dict set model $cell LOC {}; dict set model $cell BEL {}
}
proc reset_property {property cell} {
    global model mutations
    lappend mutations [list reset_property $property $cell]
    dict set model $cell $property {}
}
proc set_property {property value cell} {
    global model mutations
    lappend mutations [list set_property $property $value $cell]
    dict set model $cell $property $value
}
proc place_cell {pair} {
    global model mutations place_count fail_second_once
    lassign $pair cell site_bel
    lappend mutations [list place_cell $pair]
    incr place_count
    if {$fail_second_once && $place_count == 2} {error "Injected second placement failure"}
    dict set model $cell LOC [file dirname $site_bel]
    dict set model $cell BEL SLICEL.[file tail $site_bel]
    dict set model $cell map [dict get $model $cell LOCK_PINS]
    dict set model $cell IS_LOC_FIXED 1; dict set model $cell IS_BEL_FIXED 1
}

set timing_queries 0
set scenario $::env(HELPER_CASE)
rename get_property base_get_property
proc get_property {property object} {
    global model original first scenario place_count
    if {$property ne "SLACK"} {return [base_get_property $property $object]}
    set applied [expr {[dict get $model $first map] ne [dict get $original $first map]}]
    if {$object eq "max_path"} {
        if {$scenario eq "rollback_timing" && $place_count >= 4} {return -0.735}
        if {$applied && $scenario in {wns_regression strict_regression rollback_timing}} {return -0.800}
        return [expr {$applied ? -0.691 : -0.734}]
    }
    return [expr {$applied && $scenario eq "whs_regression" ? -0.400 : -0.319}]
}
proc get_timing_paths {args} {
    global timing_queries
    incr timing_queries
    return [lindex $args 1]_path
}
rename place_cell base_place_cell
proc place_cell {pair} {
    global scenario place_count model second
    if {$scenario eq "rollback_failure" && $place_count >= 2} {error "Injected rollback failure"}
    base_place_cell $pair
    if {$scenario eq "logic_change" && $place_count == 2} {dict set model $second INIT 16'hFFFF}
}
source $::env(HELPER_SOURCE)
set mode auto
switch -- $scenario {
    positive - wns_regression - whs_regression - rollback_timing - logic_change {}
    strict_positive - strict_regression {set mode strict}
    mismatch - strict_mismatch {dict set model $second LOC SLICE_X1Y1; if {$scenario eq "strict_mismatch"} {set mode strict}}
    missing_cell {dict unset model $second}
    bad_ref {dict set model $second REF_NAME LUT5}
    bad_init {dict set model $second INIT 16'hFFFF}
    bad_bel {dict set model $second BEL SLICEL.C6LUT}
    bad_map {dict set model $second map {I0:A5 I1:A3 I2:A4 I3:A6}}
    loc_fixed {dict set model $second IS_LOC_FIXED 1}
    bel_fixed {dict set model $second IS_BEL_FIXED 1}
    already_locked {dict set model $second LOCK_PINS {I0:A5 I1:A6 I2:A4 I3:A3}}
    sibling_occupied {set occupied_sibling 1}
    nonunique_pin {set broken_pin 1}
    mutation_failure - rollback_failure {set fail_second_once 1}
    audit_failure {set ::env(HELPER_AUDIT) [file join $::env(HELPER_AUDIT) missing audit.txt]}
    unexpected_error {rename get_cells base_get_cells; proc get_cells {args} {error "Unexpected native query error"}}
    default {error "Unknown scenario $scenario"}
}
set prior $model
if {$scenario ne "audit_failure"} {
    set f [open $::env(HELPER_AUDIT) w]; puts $f OLD_PASS; close $f
}
set code [catch {frost_x3_pd_target_pin_swaps::apply $::env(HELPER_AUDIT) $mode} result]
set precondition_skips {mismatch missing_cell bad_ref bad_init bad_bel bad_map loc_fixed bel_fixed already_locked sibling_occupied nonunique_pin}
if {$scenario in {positive strict_positive}} {
    if {$code || $result != 1} {error "Expected application: $result"}
    foreach cell [list $first $second] map {{I0:A5 I1:A4 I2:A6} {I0:A5 I1:A3 I2:A4 I3:A6}} {
        set before [dict get $original $cell]; set after [dict get $model $cell]
        if {[dict get $after map] ne $map || [dict get $after LOCK_PINS] ne $map} {error "Wrong applied map"}
        dict set after map [dict get $before map]; dict set after LOCK_PINS {}
        if {$after ne $before} {error "Unexpected non-map change"}
    }
    if {[llength $mutations] != 12 || $timing_queries != 4} {error "Wrong mutation/timing query count"}
    set f [open $::env(HELPER_AUDIT)]; set report [read $f]; close $f
    if {![string match {*global_timing_before*global_timing_after*} $report]} {error "Missing measured audit"}
} elseif {$scenario in $precondition_skips} {
    if {$code || $result != 0 || [llength $mutations] || $timing_queries || $model ne $prior} {error "Unsafe unmatched skip: $result"}
} elseif {$scenario in {wns_regression whs_regression mutation_failure}} {
    if {$code || $result != 0 || $model ne $original} {error "Verified rollback did not skip safely: $result"}
} else {
    if {!$code} {error "Expected fatal failure, got $result"}
    if {$scenario in {strict_mismatch unexpected_error} && ([llength $mutations] || $timing_queries)} {error "Fatal precondition mutated design"}
    if {$scenario in {strict_regression audit_failure} && $model ne $original} {error "Fatal path failed to restore original state"}
    if {$scenario in {rollback_failure rollback_timing logic_change} && ![string match {*rollback failed*} $result]} {error "Rollback failure was not reported: $result"}
}
if {$scenario ni {positive strict_positive} && [file exists $::env(HELPER_AUDIT)]} {error "Skipped/failed run retained PASS audit"}
puts "PASS $scenario"
"""


@pytest.mark.parametrize(
    "scenario",
    (
        "positive",
        "strict_positive",
        "mismatch",
        "strict_mismatch",
        "missing_cell",
        "bad_ref",
        "bad_init",
        "bad_bel",
        "bad_map",
        "loc_fixed",
        "bel_fixed",
        "already_locked",
        "sibling_occupied",
        "nonunique_pin",
        "wns_regression",
        "whs_regression",
        "strict_regression",
        "mutation_failure",
        "rollback_failure",
        "rollback_timing",
        "logic_change",
        "audit_failure",
        "unexpected_error",
    ),
)
def test_pin_refinement_modes_and_failure_boundaries(
    tmp_path: Path, scenario: str
) -> None:
    """Only a matched swap that leaves global WNS and WHS no worse keeps a PASS audit.

    Auto mode skips a recipe mismatch, or a regression or failed swap that it
    rolled back exactly. Strict-mode mismatches and regressions, failed
    rollbacks, audit-write failures, and unexpected errors in the recipe check
    are fatal, and only a PASS leaves an audit file.
    """
    script = tmp_path / "model.tcl"
    script.write_text(TCL_MODEL)
    env = dict(
        os.environ,
        HELPER_SOURCE=str(REPO_ROOT / "fpga/build/x3_pd_target_pin_swaps.tcl"),
        HELPER_CASE=scenario,
        HELPER_AUDIT=str(tmp_path / "audit.txt"),
    )
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"PASS {scenario}" in result.stdout


HOOK_MODEL = (
    (REPO_ROOT / "tests/fixtures/placement_checkpoint.tcl").read_text()
    + r"""
proc trace {cmd args} {
    set f [open $::env(HOOK_TRACE) a]; puts $f [list $cmd {*}$args]; close $f
}
rename source original_source
proc source {path} {
    if {[file tail $path] eq "ddr_isolation.tcl"} {
        namespace eval frost_ddr {
            proc check {board stage} {trace check_ddr $board $stage}
        }
        return
    }
    if {[file tail $path] eq "nic_recovery.tcl"} {
        namespace eval frost_nic {
            proc check {board stage} {trace check_nic $board $stage}
        }
        return
    }
    if {[file tail $path] eq "x3_flush_guidance.tcl"} {
        namespace eval frost_x3_flush_guidance {
            proc prepare {audit} {trace prepare_flush $audit}
            proc verify {audit} {
                trace verify_flush $audit
                if {[info exists ::env(HOOK_FAIL_VERIFY)]} {error "Injected invalid replica"}
            }
        }
        return
    }
    if {[file tail $path] eq "x3_pd_target_pin_swaps.tcl"} {
        trace source_helper
        namespace eval frost_x3_pd_target_pin_swaps {
            proc apply {audit mode} {trace apply_helper $audit $mode; return 0}
        }
        return
    }
    if {[file tail $path] eq "x3_post_place_gate.tcl"} {
        trace source_gate
        namespace eval frost_x3_post_place_gate {
            proc write {work_directory} {
                trace write_gate $work_directory
                puts HOOK_GATE_WRITTEN
                return 1
            }
        }
        return
    }
    uplevel 1 [list original_source $path]
}
proc unknown {cmd args} {
    trace $cmd {*}$args
    switch -- $cmd {
        get_clocks {return clock_from_mmcm}
        get_timing_paths {return {}}
        open_checkpoint - close_design - read_checkpoint - set_param -
        set_property - set_clock_uncertainty - place_design -
        write_checkpoint - report_utilization -
        report_high_fanout_nets - report_design_analysis {return {}}
        default {error "Unexpected command $cmd $args"}
    }
}
set argv [list x3 place ExtraNetDelay_high fresh_input.dcp 0]
set argc [llength $argv]
source $::env(HOOK_SOURCE)
"""
)


@pytest.mark.parametrize(
    ("mode", "scenario"),
    (
        ("reference", "good"),
        ("guided", "good"),
        ("verify_place", "good"),
        ("guided", "bad_root"),
        ("verify_place", "bad_root"),
        ("guided", "refine_failure"),
        ("guided", "verify_failure"),
        ("verify_place", "verify_failure"),
    ),
)
def test_default_x3_placement_controls_precede_place_and_verification_is_read_only(
    tmp_path: Path, mode: str, scenario: str
) -> None:
    """Guide before the final placer; both later verifications are read-only."""
    model = r"""
proc get_nets {args} {
    if {[lindex $args end] eq "main_clock divided_clock_by_4"} {return {main_clock divided_clock_by_4}}
    return [lindex $args end]
}
proc get_property {property object} {
    if {$property in {USER_CLOCK_ROOT CLOCK_ROOT}} {
        return [expr {$::env(PLACE_SCENARIO) eq "bad_root" ? "X1Y8" : "X1Y9"}]
    }
    if {$property eq "GROUP"} {return clock_from_mmcm}
    if {$property in {PART TOP}} {return [checkpoint_property $property $object]}
    error "Unexpected property request: $property $object"
}
proc report_route_status {args} {trace report_route_status {*}$args}
proc report_drc {args} {trace report_drc {*}$args}
if {$::env(PLACE_MODE) eq "verify_place"} {
    set argv [list x3 verify_place Quick saved_placement.dcp 0]
} else {
    set argv [list x3 place Quick fresh_reference.dcp 0 {} $::env(PLACE_MODE)]
}
"""
    helper = r"""
    if {[file tail $path] eq "x3_local_placement.tcl"} {
        namespace eval frost_x3_local_placement {
            proc refine {work} {
                trace refine $work
                if {$::env(PLACE_SCENARIO) eq "refine_failure"} {error "Rejected physical guidance"}
                return guidance
            }
            proc constrain_guidance {guidance} {
                trace unplace_cell guided_cell
                trace set_property LOCK_PINS {I0:A6 I1:A2} guided_cell
                trace create_pblock measured_site
            }
            proc verify {work} {
                trace verify_guidance $work
                if {$::env(PLACE_SCENARIO) eq "verify_failure"} {error "Guided cell moved"}
            }
        }
        return
    }
"""
    source = HOOK_MODEL.replace(
        "set argv [list x3 place ExtraNetDelay_high fresh_input.dcp 0]", model
    ).replace("proc source {path} {", "proc source {path} {" + helper)
    script = tmp_path / "hook.tcl"
    script.write_text(source)
    trace = tmp_path / "trace.txt"
    trace.touch()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    environment.update(
        HOOK_TRACE=str(trace),
        HOOK_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl"),
        FROST_PLACE_SETUP_UNCERTAINTY="0.325",
        PLACE_MODE=mode,
        PLACE_SCENARIO=scenario,
    )
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    commands = trace.read_text().splitlines()
    placements = [i for i, c in enumerate(commands) if c.startswith("place_design")]
    mutations = [
        i
        for i, command in enumerate(commands)
        if command.startswith(
            (
                "set_property",
                "unplace_cell",
                "place_cell",
                "create_pblock",
                "connect_net",
                "disconnect_net",
            )
        )
    ]
    if scenario != "good":
        assert result.returncode != 0
        assert not any(c.startswith("write_gate") for c in commands)
        if scenario != "verify_failure" or mode == "verify_place":
            assert not placements
        return
    assert result.returncode == 0, result.stdout + result.stderr
    if mode == "verify_place":
        assert not placements and not mutations
        assert not any(
            c.startswith(("set_clock_uncertainty", "write_checkpoint", "refine"))
            for c in commands
        )
    else:
        assert len(placements) == 1
        assert max(mutations) < placements[0]
        if mode == "guided":
            refine = next(i for i, c in enumerate(commands) if c.startswith("refine"))
            verify = next(
                i for i, c in enumerate(commands) if c.startswith("verify_guidance")
            )
            assert refine < placements[0] < verify
            assert any(
                "0.0 -setup" in c
                for c in commands[:refine]
                if c.startswith("set_clock_uncertainty")
            )
            assert any(
                "0.325 -setup" in c
                for c in commands[refine : placements[0]]
                if c.startswith("set_clock_uncertainty")
            )
        else:
            assert (
                "set_property USER_CLOCK_ROOT X1Y9 {main_clock divided_clock_by_4}"
                in commands
            )
            assert not any(c.startswith("refine") for c in commands)
    assert any(c.startswith("write_gate") for c in commands)


@pytest.mark.parametrize("mode", (None, "", "auto", "0", "1", "invalid"))
@pytest.mark.parametrize(
    ("directive", "uncertainty", "reopen"),
    (
        ("ExtraNetDelay_high", "0.350", False),
        ("ExtraNetDelay_high", "0.500", True),
        ("ExtraPostPlacementOpt", "0.500", False),
        ("ExtraPostPlacementOpt", "0.450", True),
        ("ExtraPostPlacementOpt", "0.425", True),
    ),
)
def test_production_places_once_and_runs_no_diagnostic_helper(
    tmp_path: Path, mode: str | None, directive: str, uncertainty: str, reopen: bool
) -> None:
    """Place once and use the thread count and reopen sequence of each seed."""
    script = tmp_path / "hook.tcl"
    script.write_text(HOOK_MODEL.replace("ExtraNetDelay_high", directive))
    trace = tmp_path / "trace.txt"
    trace.touch()
    stale = [
        tmp_path / "post_place_pin_swap_audit.txt",
        tmp_path / "post_place_flush_guidance_audit.tcldict",
    ]
    for path in stale:
        path.write_text("OLD_PASS\n")
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    env.update(
        HOOK_TRACE=str(trace),
        HOOK_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl"),
        FROST_PLACE_SETUP_UNCERTAINTY=uncertainty,
        FROST_PLACE_CELL_BLOAT="LOW",
        FROST_PLACE_FLUSH_INCREMENTAL="1",
    )
    if mode is not None:
        env["FROST_X3_PD_TARGET_PIN_SWAPS"] = mode
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    commands = trace.read_text().splitlines()
    assert not any(path.exists() for path in stale)
    placements = [
        i for i, command in enumerate(commands) if command.startswith("place_design")
    ]
    assert len(placements) == 1
    place = placements[0]
    assert commands[place] == f"place_design -directive {directive}"
    bloat = next(
        i
        for i, command in enumerate(commands)
        if command.startswith("set_property CELL_BLOAT_FACTOR")
    )
    assert bloat < place
    assert any(
        command.startswith("set_clock_uncertainty ")
        and f"{uncertainty} -setup" in command
        for command in commands[:place]
    )
    assert not any(
        command.startswith(
            (
                "apply_helper",
                "prepare_flush",
                "verify_flush",
                "read_checkpoint",
                "group_path",
            )
        )
        for command in commands
    )
    assert not any(
        command.startswith(
            (
                "set_property",
                "unplace_cell",
                "place_cell",
                "connect_net",
                "disconnect_net",
                "create_cell",
            )
        )
        for command in commands[place + 1 :]
    )
    scores = [
        i
        for i, command in enumerate(commands)
        if command.startswith("set_clock_uncertainty ") and "0.0 -setup" in command
    ]
    checkpoints = [
        i
        for i, command in enumerate(commands)
        if command.startswith("write_checkpoint ")
    ]
    timing = next(
        i
        for i, command in enumerate(commands)
        if command.startswith("report_timing_summary ")
    )
    reports = [i for i, command in enumerate(commands) if command.startswith("report_")]
    gate = commands.index(f"write_gate {tmp_path}")
    opens = [
        i
        for i, command in enumerate(commands)
        if command.startswith("open_checkpoint ")
    ]
    threads = [
        i
        for i, command in enumerate(commands)
        if command.startswith("set_param general.maxThreads ")
    ]
    assert commands[opens[0]] == "open_checkpoint fresh_input.dcp"
    if reopen:
        assert len(threads) == 1
        assert commands[threads[0]] == "set_param general.maxThreads 8"
        assert len(opens) == len(checkpoints) == len(scores) == 2
        assert commands.count("close_design") == 1
        close = commands.index("close_design")
        assert commands[opens[1]] == f"open_checkpoint {tmp_path}/post_place.dcp"
        assert (
            opens[0]
            < threads[0]
            < place
            < scores[0]
            < checkpoints[0]
            < close
            < opens[1]
            < scores[1]
            < checkpoints[1]
        )
    else:
        assert not threads
        assert "close_design" not in commands
        assert len(opens) == len(checkpoints) == len(scores) == 1
        assert opens[0] < place < scores[0] < checkpoints[0]
    assert checkpoints[-1] < timing <= max(reports) < gate
    assert sum(command.startswith("write_gate ") for command in commands) == 1
    assert result.stdout.index("HOOK_GATE_WRITTEN") < result.stdout.index(
        "** DONE — place_design complete"
    )


def test_place_arm_has_no_second_placement_or_post_place_edit_commands() -> None:
    """The production arm cannot dispatch diagnostic ECO helpers."""
    source = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    start = source.index('} elseif {$step eq "place"} {')
    end = source.index('} elseif {$step eq "quick_route"} {', start)
    body = source[start:end]
    assert body.count("place_design -directive $directive") == 1
    assert "read_checkpoint" not in body
    assert "x3_pd_target_pin_swaps.tcl" not in body
    assert "x3_flush_guidance.tcl" not in body
    after = body.split("place_design -directive $directive", 1)[1]
    for command in (
        "place_cell",
        "unplace_cell",
        "connect_net",
        "disconnect_net",
        "create_cell",
        "remove_cell",
        "phys_opt_design",
    ):
        assert command not in after


@pytest.mark.parametrize("board", ("x3", "vcu118"))
@pytest.mark.parametrize("step", ("opt", "place"))
def test_checkpoint_constraint_reload_is_board_scoped(
    tmp_path: Path, board: str, step: str
) -> None:
    """X3 preserves checkpoint roots while VCU118 reloads its board constraints."""
    source = HOOK_MODEL.replace(
        "open_checkpoint - close_design - read_checkpoint - set_param -",
        "read_xdc - opt_design - open_checkpoint - close_design - read_checkpoint - set_param -",
    ).replace(
        "set argv [list x3 place ExtraNetDelay_high fresh_input.dcp 0]",
        f"set argv [list {board} {step} Explore checkpoint.dcp 0]",
    )
    script = tmp_path / "hook.tcl"
    script.write_text(source)
    trace = tmp_path / "trace.txt"
    trace.touch()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    environment.update(
        HOOK_TRACE=str(trace), HOOK_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl")
    )
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    commands = trace.read_text().splitlines()
    reloads = [
        i for i, command in enumerate(commands) if command.startswith("read_xdc ")
    ]
    if board == "x3":
        assert not reloads
    else:
        assert len(reloads) == 1
        assert commands[reloads[0]].endswith("boards/vcu118/constr/vcu118.xdc")
        opened = next(
            i
            for i, command in enumerate(commands)
            if command.startswith("open_checkpoint ")
        )
        transformed = next(
            i
            for i, command in enumerate(commands)
            if command.startswith(f"{step}_design ")
        )
        assert opened < reloads[0] < transformed
    if step == "opt":
        transformed = next(
            i for i, command in enumerate(commands) if command.startswith("opt_design ")
        )
        assert commands[transformed + 1] == f"check_ddr {board} opt"
        assert commands[transformed + 2] == f"check_nic {board} opt"


@pytest.mark.parametrize("step", ("opt", "place"))
@pytest.mark.parametrize("frost_vector", ("0", "1", "invalid", "wrong_slr"))
def test_vcu118_vector_checkpoint_constraint_reload(
    tmp_path: Path, step: str, frost_vector: str
) -> None:
    """VCU118 opt/place reload the SLR1 vector floorplan after vcu118.xdc iff FROST_VECTOR=1."""
    source = HOOK_MODEL.replace(
        "open_checkpoint - close_design - read_checkpoint - set_param -",
        "read_xdc - opt_design - open_checkpoint - close_design - read_checkpoint - set_param -",
    ).replace(
        "set argv [list x3 place ExtraNetDelay_high fresh_input.dcp 0]",
        f"set argv [list vcu118 {step} Explore checkpoint.dcp 0]",
    )
    script = tmp_path / "hook.tcl"
    script.write_text(source)
    trace = tmp_path / "trace.txt"
    trace.touch()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    environment.update(
        FROST_VECTOR="1" if frost_vector == "wrong_slr" else frost_vector,
        HOOK_TRACE=str(trace),
        HOOK_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl"),
    )
    if frost_vector == "wrong_slr":
        environment["HOOK_BAD_FLOORPLAN"] = "1"
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if frost_vector == "wrong_slr":
        assert result.returncode != 0
        assert "Incorrect vector floorplan" in result.stderr
        return
    if frost_vector == "invalid":
        assert result.returncode != 0
        assert "FROST_VECTOR must be 0 or 1" in result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    commands = trace.read_text().splitlines()
    reloads = [
        i for i, command in enumerate(commands) if command.startswith("read_xdc ")
    ]
    opened = next(
        i
        for i, command in enumerate(commands)
        if command.startswith("open_checkpoint ")
    )
    transformed = next(
        i for i, command in enumerate(commands) if command.startswith(f"{step}_design ")
    )
    if frost_vector == "0":
        assert len(reloads) == 1
        assert commands[reloads[0]].endswith("boards/vcu118/constr/vcu118.xdc")
        assert opened < reloads[0] < transformed
    else:
        assert len(reloads) == 2
        assert commands[reloads[0]].endswith("boards/vcu118/constr/vcu118.xdc")
        assert commands[reloads[1]].endswith("boards/vcu118/constr/vcu118_vector.xdc")
        assert opened < reloads[0] < reloads[1] < transformed
    if step == "opt":
        assert commands[transformed + 1] == "check_ddr vcu118 opt"
        assert commands[transformed + 2] == "check_nic vcu118 opt"


@pytest.mark.parametrize("step", ("opt", "place"))
@pytest.mark.parametrize(
    "vector,rvy,split,bad,expected",
    [
        ("0", None, False, None, ["vcu118"]),
        ("0", "1", False, None, ["vcu118"]),
        ("1", None, False, None, ["vcu118", "vcu118_vector"]),
        ("1", "0", False, None, ["vcu118", "vcu118_vector"]),
        ("1", "1", False, None, ["vcu118", "vcu118_vector", "vcu118_rvy_vector"]),
        (
            "1",
            "1",
            True,
            None,
            ["vcu118", "vcu118_vector", "vcu118_rvy_vector", "vcu118_cluster_slr1"],
        ),
        ("1", "1", False, "SOC", None),
        ("1", "1", False, "MAC", None),
    ],
)
def test_vcu118_rvy_vector_floorplan_reload(
    tmp_path: Path,
    step: str,
    vector: str,
    rvy: str | None,
    split: bool,
    bad: str | None,
    expected: list[str] | None,
) -> None:
    """Only an RVY build with the vector unit loads the SoC floorplan, after the vector one."""
    source = (
        HOOK_MODEL.replace(
            "open_checkpoint - close_design - read_checkpoint - set_param -",
            "read_xdc - opt_design - open_checkpoint - close_design - read_checkpoint - set_param -",
        )
        .replace(
            "set argv [list x3 place ExtraNetDelay_high fresh_input.dcp 0]",
            f"set argv [list vcu118 {step} Explore checkpoint.dcp 0]",
        )
        .replace(
            "source $::env(HOOK_SOURCE)",
            """rename proc original_proc
original_proc proc {name arguments body} {
    if {$name in {check_cluster_floorplan check_cluster_crossings}} {set body [list trace $name]}
    uplevel 1 [list original_proc $name $arguments $body]
}
source $::env(HOOK_SOURCE)""",
        )
    )
    script = tmp_path / "hook.tcl"
    script.write_text(source)
    trace = tmp_path / "trace.txt"
    trace.touch()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    environment.update(
        FROST_VECTOR=vector,
        HOOK_TRACE=str(trace),
        HOOK_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl"),
    )
    if rvy is not None:
        environment["FROST_RVY"] = rvy
    if split:
        environment.update(FROST_MEMORY_LINK_STAGES="2", FROST_SPLIT_CLUSTER_SLR1="1")
    if bad is not None:
        environment[f"HOOK_BAD_{bad}"] = "1"
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if expected is None:
        assert result.returncode != 0
        name = {"SOC": "SoC", "MAC": "10G MAC"}[str(bad)]
        assert f"Incorrect {name} floorplan" in result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    commands = trace.read_text().splitlines()
    loaded = [
        Path(command.split()[-1]).stem
        for command in commands
        if command.startswith("read_xdc ")
    ]
    assert loaded == expected
    last_load = max(
        i for i, command in enumerate(commands) if command.startswith("read_xdc ")
    )
    assert last_load < next(
        i for i, command in enumerate(commands) if command.startswith(f"{step}_design ")
    )


@pytest.mark.parametrize("step", ("opt", "place"))
@pytest.mark.parametrize("frost_vector", ("0", "1"))
def test_vcu118_cluster_split_reloads_and_checks(
    tmp_path: Path, step: str, frost_vector: str
) -> None:
    """Split builds add the cluster floorplan last and check crossings after placement."""
    # The checks themselves run on a netlist model in test_fpga_build.py.
    source = (
        HOOK_MODEL.replace(
            "open_checkpoint - close_design - read_checkpoint - set_param -",
            "read_xdc - opt_design - open_checkpoint - close_design - read_checkpoint - set_param -",
        )
        .replace(
            "set argv [list x3 place ExtraNetDelay_high fresh_input.dcp 0]",
            f"set argv [list vcu118 {step} Explore checkpoint.dcp 0]",
        )
        .replace(
            "source $::env(HOOK_SOURCE)",
            """rename proc original_proc
original_proc proc {name arguments body} {
    if {$name in {check_cluster_floorplan check_cluster_crossings}} {set body [list trace $name]}
    uplevel 1 [list original_proc $name $arguments $body]
}
source $::env(HOOK_SOURCE)""",
        )
    )
    script = tmp_path / "hook.tcl"
    script.write_text(source)
    trace = tmp_path / "trace.txt"
    trace.touch()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    environment.update(
        FROST_VECTOR=frost_vector,
        FROST_MEMORY_LINK_STAGES="2",
        FROST_SPLIT_CLUSTER_SLR1="1",
        HOOK_TRACE=str(trace),
        HOOK_SOURCE=str(REPO_ROOT / "fpga/build/build_step.tcl"),
    )
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    commands = trace.read_text().splitlines()
    reloads = [command for command in commands if command.startswith("read_xdc ")]
    expected = ["vcu118.xdc", "vcu118_cluster_slr1.xdc"]
    if frost_vector == "1":
        expected.insert(1, "vcu118_vector.xdc")
    assert [Path(command.split()[-1]).name for command in reloads] == expected
    checked = commands.index("check_cluster_floorplan")
    transformed = next(
        i for i, command in enumerate(commands) if command.startswith(f"{step}_design ")
    )
    assert commands.index(reloads[-1]) < checked < transformed
    if step == "place":
        saved = next(
            i
            for i, command in enumerate(commands)
            if command.startswith("write_checkpoint ")
        )
        assert transformed < saved < commands.index("check_cluster_crossings")
        assert commands[-1] == "check_cluster_crossings"
    else:
        assert "check_cluster_crossings" not in commands
