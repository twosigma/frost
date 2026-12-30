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

"""Constraint restoration and acceptance checks for routed endpoint phys-opt."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "fpga/build/x3_endpoint_physopt.tcl"

BUS_SKEW_REPORT = """Bus Skew Report
1. Bus Skew Report Summary
Id Position From To Corner Requirement(ns) Actual(ns) Slack(ns)
1 10 source destination Slow 3.000 0.600 2.400
2 12 source destination Slow 3.000 0.700 2.300

2. Bus Skew Report Per Constraint
Id: 1
Slack (MET) : 2.400ns (requirement - actual skew)
Id: 2
Slack (MET) : 2.300ns (requirement - actual skew)
"""

MODEL = r"""
set uncertainty 0.0
set groups [dict create]
set ports original
set period 3.103
set endpoints [list {cpu/pc[14]/D} {cpu/rob[12]/CE}]
proc get_clocks {args} {return clock_from_mmcm}
proc get_timing_paths {args} {
    set group [lindex $args [expr {[lsearch -exact $args -group] + 1}]]
    if {$group eq "clock_from_mmcm"} {
        if {$::env(CASE) eq "empty"} {return {}}
        return {path0 path1}
    }
    if {[dict exists $::groups $group]} {return grouped_path}
    return {}
}
proc get_property {property object} {
    if {$property eq "NAME"} {return $object}
    if {$property eq "PERIOD"} {return $::period}
    if {$property eq "WAVEFORM"} {return {0.0 1.5515}}
    if {$property eq "REF_PIN_NAME"} {return [file tail $object]}
    if {$property eq "SLACK"} {
        if {$::env(CASE) eq "positive"} {return 0.001}
        return -0.010
    }
    if {$property eq "ENDPOINT_PIN"} {
        set result {}
        foreach path $object {
            lappend result [lindex $::endpoints [string index $path end]]
        }
        if {[llength $result] == 1} {return [lindex $result 0]}
        return $result
    }
    error "Unexpected property $property"
}
namespace eval frost_x3_local_placement {
    proc port_constraints {} {return $::ports}
    proc exact_objects {command names} {
        if {$::env(CASE) eq "disappear"} {return {}}
        return $names
    }
}
proc group_path {args} {
    set from [lindex $args [expr {[lsearch -exact $args -from] + 1}]]
    set to [lindex [lindex $args [expr {[lsearch -exact $args -to] + 1}]] 0]
    if {$from ne "clock_from_mmcm" || $to ni $::endpoints} {
        error "Group scope changed: $args"
    }
    if {[lsearch -exact $args -default] >= 0} {
        dict for {name scope} $::groups {
            if {$scope eq [list $from $to]} {dict unset ::groups $name}
        }
        puts "RESTORED $to"
    } else {
        set name [lindex $args [expr {[lsearch -exact $args -name] + 1}]]
        dict set ::groups $name [list $from $to]
    }
}
proc set_x3_setup_uncertainty {board value reason} {set ::uncertainty $value}
proc phys_opt_design {args} {
    if {abs($::uncertainty - 0.030) > 1e-9} {error "Wrong optimization margin"}
    set count [expr {$::env(KIND) eq "EndpointClockEnable" ? 1 : 2}]
    if {[dict size $::groups] != $count} {error "Endpoints were not grouped"}
    puts "OPTIMIZED $args"
    if {$::env(CASE) eq "error"} {error "Optimization failed"}
    if {$::env(CASE) eq "ports"} {set ::ports moved}
    if {$::env(CASE) eq "clock"} {set ::period 6.206}
}
source $::env(ENDPOINT_SCRIPT)
set failed [catch {frost_x3_endpoint_physopt::run $::env(KIND) 0.0} result]
puts "RESULT failed=$failed result=$result groups=[dict size $groups] uncertainty=$uncertainty"
"""


def run_tcl(tmp_path: Path, script: str, **env: str) -> str:
    """Exercise the production Tcl under a small Vivado API stand-in."""
    model = tmp_path / "model.tcl"
    model.write_text(script)
    result = subprocess.run(
        ["tclsh", str(model)],
        env={**os.environ, "ENDPOINT_SCRIPT": str(SCRIPT), **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize(
    "kind", ("EndpointAggressive", "EndpointTargeted", "EndpointClockEnable")
)
@pytest.mark.parametrize("case", ("success", "error", "ports", "empty", "clock"))
def test_endpoint_pass_restores_constraints(
    tmp_path: Path, kind: str, case: str
) -> None:
    """Passes remove temporary groups and margins, including on failure."""
    output = run_tcl(tmp_path, MODEL, CASE=case, KIND=kind)
    assert "groups=0 uncertainty=0.0" in output
    assert f"failed={int(case in ('error', 'ports', 'clock'))}" in output
    if case == "empty":
        assert "OPTIMIZED" not in output
        assert "result=0" in output
    else:
        assert ("RESTORED cpu/pc[14]/D" in output) == (kind != "EndpointClockEnable")
        assert "RESTORED cpu/rob[12]/CE" in output
        assert "OPTIMIZED" in output
    if case == "error":
        assert "Optimization failed" in output
    if case == "ports":
        assert "changed board port constraints" in output
    if case == "clock":
        assert "changed clock periods or waveforms" in output
    if kind == "EndpointClockEnable" and case != "empty":
        assert "OPTIMIZED -clock_opt" in output


def test_clock_enable_pass_skips_passing_endpoints(tmp_path: Path) -> None:
    """The clock-enable pass targets only failing clock-enable paths."""
    output = run_tcl(tmp_path, MODEL, CASE="positive", KIND="EndpointClockEnable")
    assert "OPTIMIZED" not in output
    assert "RESULT failed=0 result=0 groups=0 uncertainty=0.0" in output


def test_disappearing_endpoint_still_restores_uncertainty(tmp_path: Path) -> None:
    """A failed group cleanup still restores the measurement uncertainty."""
    output = run_tcl(tmp_path, MODEL, CASE="disappear", KIND="EndpointAggressive")
    assert "failed=1 result=Endpoint disappeared" in output
    assert "uncertainty=0.0" in output
    # Cleanup could not complete. The caller must discard this in-memory
    # candidate and reopen the saved best checkpoint before continuing.
    assert "groups=2" in output


@pytest.mark.parametrize(
    ("change", "expected"),
    (
        ({}, True),
        ({"whs": "-0.001", "ths": "-0.003", "hf": "1"}, False),
        ({"hf": "1"}, False),
        ({"wpws": "-0.001", "tpws": "-0.001", "pf": "1"}, False),
        ({"pf": "1"}, False),
        ({"errors": "1"}, False),
        ({"routed": "99"}, False),
        ({"routable": "0", "routed": "0"}, False),
        ({"skew_status": "VIOLATED", "skew_slack": "0.000"}, False),
    ),
)
def test_endpoint_candidate_requires_legal_routing_and_hold(
    tmp_path: Path, change: dict[str, str], expected: bool
) -> None:
    """Reject illegal routing and even rounded-to-zero hold or pulse failures."""
    values = {
        "whs": "0.003",
        "ths": "0.000",
        "hf": "0",
        "wpws": "0.000",
        "tpws": "0.000",
        "pf": "0",
        "errors": "0",
        "routable": "100",
        "routed": "100",
        "skew_status": "MET",
        "skew_slack": "2.300",
        **change,
    }
    timing = tmp_path / "timing.rpt"
    timing.write_text(
        "WNS(ns) TNS(ns) TNS Failing Endpoints TNS Total Endpoints "
        "WHS(ns) THS(ns) THS Failing Endpoints THS Total Endpoints "
        "WPWS(ns) TPWS(ns) TPWS Failing Endpoints TPWS Total Endpoints\n"
        "------- ------- --------------------- -------------------\n"
        "-0.032 -0.835 95 412755 {whs} {ths} {hf} 411792 "
        "{wpws} {tpws} {pf} 131842\n".format(**values)
    )
    route = tmp_path / "route.rpt"
    route.write_text(
        "# of nets with routing errors..... : {errors}\n"
        "# of routable nets................ : {routable}\n"
        "# of fully routed nets............ : {routed}\n".format(**values)
    )
    skew = tmp_path / "bus_skew.rpt"
    skew.write_text(
        BUS_SKEW_REPORT.replace(
            "Slack (MET) : 2.300",
            "Slack ({skew_status}) : {skew_slack}".format(**values),
        )
    )
    output = run_tcl(
        tmp_path,
        "source $::env(ENDPOINT_SCRIPT)\n"
        "puts [frost_x3_endpoint_physopt::candidate_is_legal "
        "$::env(TIMING) $::env(ROUTE) $::env(SKEW)]\n",
        TIMING=str(timing),
        ROUTE=str(route),
        SKEW=str(skew),
    )
    assert output.splitlines()[-1] == str(int(expected))


def test_incomplete_candidate_reports_stop_instead_of_passing(tmp_path: Path) -> None:
    """Truncated evidence cannot qualify a physical optimization candidate."""
    timing = tmp_path / "timing.rpt"
    timing.write_text("WNS(ns) TNS(ns)\n------- -------\n0.100 0.000\n")
    output = run_tcl(
        tmp_path,
        "source $::env(ENDPOINT_SCRIPT)\n"
        "puts [catch {frost_x3_endpoint_physopt::candidate_is_legal "
        "$::env(TIMING) unused.rpt unused_skew.rpt} reason]\nputs $reason\n",
        TIMING=str(timing),
    )
    assert output.splitlines()[0] == "1"
    assert "Missing whole-design" in output


@pytest.mark.parametrize(
    ("change", "result"),
    (
        ("pass", "0 1"),
        ("negative", "0 0"),
        ("rounded_violation", "0 0"),
        ("missing_result", "1 Incomplete bus-skew report"),
        ("missing_constraint", "1 Incomplete bus-skew report"),
        ("empty", "1 Incomplete bus-skew report"),
    ),
)
def test_bus_skew_gate_checks_every_constraint_and_unrounded_status(
    tmp_path: Path, change: str, result: str
) -> None:
    """A passing setup report cannot hide a skew violation or missing evidence."""
    report = BUS_SKEW_REPORT
    if change in ("negative", "rounded_violation"):
        slack = "-0.001" if change == "negative" else "0.000"
        report = report.replace("Slack (MET) : 2.300", f"Slack (VIOLATED) : {slack}")
    elif change == "missing_result":
        report = report[: report.index("Slack (MET) : 2.300")]
    elif change == "missing_constraint":
        report = report[: report.index("Id: 2")]
    elif change == "empty":
        report = ""
    path = tmp_path / "bus_skew.rpt"
    path.write_text(report)
    output = run_tcl(
        tmp_path,
        "source $::env(ENDPOINT_SCRIPT)\n"
        "set failed [catch {frost_x3_endpoint_physopt::bus_skew_is_legal "
        '$::env(SKEW)} result]\nputs "RESULT $failed $result"\n',
        SKEW=str(path),
    )
    assert f"RESULT {result}" in output


INTERNAL_CHECKS = (
    "no_clock",
    "constant_clock",
    "pulse_width_clock",
    "unconstrained_internal_endpoints",
    "multiple_clock",
    "generated_clocks",
    "loops",
    "partial_input_delay",
    "partial_output_delay",
    "latch_loops",
)


@pytest.mark.parametrize(
    "case",
    (
        "passing",
        "debug_probes",
        "missing_debug_probes",
        "missing_fetch_core",
        "top_fallback",
        "violated",
        "incomplete",
        "omitted",
        "wrong_part",
        "wrong_top",
        "wrong_clock",
        *INTERNAL_CHECKS,
        "setup",
        "hold",
        "pulse",
        "truncated",
        "mismatch",
        "unrouted",
    ),
)
def test_bitstream_step_requires_bus_skew_evidence(tmp_path: Path, case: str) -> None:
    """X3 requires complete coverage and the correct clock."""
    output = _run_final_step(tmp_path, "x3", case)
    passed = case in {"passing", "debug_probes", "top_fallback"}
    assert f"RESULT failed={int(not passed)} image={int(passed)}" in output
    assert "WARNING: VCU118" not in output
    if case in ("wrong_part", "wrong_top"):
        assert "expected xcux35" in output
        return
    if case in INTERNAL_CHECKS:
        assert f"Internal timing coverage failed: 1. checking {case} (1)" in output
    elif case == "mismatch":
        assert "Expected 2 failing endpoints, got 1 paths" in output
    elif case == "violated":
        assert "bus skew failed" in output
    elif case == "incomplete":
        assert "Incomplete bus-skew report" in output
    elif case == "debug_probes":
        assert (tmp_path / "x3_frost.ltx").is_file()
        assert (tmp_path / "image_status.txt").read_text().strip() == "probes"
    elif case in {"missing_debug_probes", "missing_fetch_core"}:
        assert "Expected the fetch debug core in the final checkpoint" in output
        assert not (tmp_path / "x3_frost.ltx").exists()
    elif case == "setup":
        assert "Wrote 1 failing setup paths" in output


@pytest.mark.parametrize("divider", (1, 2, 3, 4))
@pytest.mark.parametrize(
    ("case", "tck_period", "error"),
    (
        ("passing", 50.0, ""),
        ("wrong_tck", 100.0, "Invalid debug clock on tck0"),
        ("wrong_tck", 49.0, "Invalid debug clock on tck0"),
        ("wrong_tck", 51.0, "Invalid debug clock on tck0"),
        ("other_tck", 50.0, "Invalid debug clock on tck1"),
        ("missing_tck", 50.0, "Invalid debug clock on tck1"),
        ("missing_dtm_clock", 50.0, "Invalid debug clock on tck0"),
        ("wrong_receiver", 50.0, "Missing CPU clock on debug request receiver"),
        ("wrong_divider", 50.0, "Expected a single x3 CPU clock"),
    ),
)
def test_x3_final_clocks(
    tmp_path: Path, divider: int, case: str, tck_period: float, error: str
) -> None:
    """Both scan pins must share the DTM's 50 ns clock at every CPU divider."""
    output = _run_final_step(
        tmp_path, "x3", case, divider=divider, tck_period=tck_period
    )
    if error:
        assert f"RESULT failed=1 image=0 reason={error}" in output
    else:
        assert "RESULT failed=0 image=1" in output
    assert "WARNING: VCU118" not in output


@pytest.mark.parametrize(
    "case",
    [
        "passing",
        "vector",
        "old_vector_clock",
        "vector_slow_clock",
        "slow_clock",
        "wrong_slow_clock",
        "coverage_gaps",
        "missing_clock_pin",
        "setup",
        "hold",
        "pulse",
        "unrouted",
        "violated",
        "incomplete",
    ],
)
def test_vcu118_final_coverage_warnings(tmp_path: Path, case: str) -> None:
    """Missing constraints warn independently, while actual violations still stop."""
    output = _run_final_step(tmp_path, "vcu118", case)
    passed = case in {
        "passing",
        "vector",
        "old_vector_clock",
        "vector_slow_clock",
        "slow_clock",
        "wrong_slow_clock",
        "coverage_gaps",
        "missing_clock_pin",
    }
    assert f"RESULT failed={int(not passed)} image={int(passed)}" in output
    if case == "coverage_gaps":
        assert (
            "WARNING: VCU118 require_internal_coverage failed: Internal timing coverage failed: "
            "1. checking no_clock (2), 1. checking unconstrained_internal_endpoints (3), "
            "Missing check_timing result for latch_loops." in output
        )
        assert (
            "WARNING: VCU118 require_final_clocks failed: Expected a single vcu118 CPU clock"
            in output
        )
        assert (
            "WARNING: VCU118 require_skew_coverage failed: Missing bus-skew coverage"
            in output
        )
    elif case == "old_vector_clock":
        assert "WARNING: VCU118 require_final_clocks failed:" in output
        assert output.count("WARNING: VCU118") == 1
    elif case == "missing_clock_pin":
        assert (
            "WARNING: VCU118 require_final_clocks failed: Expected a single VCU118 CPU clock pin"
            in output
        )
        assert output.count("WARNING: VCU118") == 1
    elif case == "wrong_slow_clock":
        # build.py --cpu-clock-hz 100000000 on a 200 MHz netlist.
        assert (
            "WARNING: VCU118 require_final_clocks failed: "
            "Expected a single vcu118 CPU clock with period 9.99" in output
        )
        assert output.count("WARNING: VCU118") == 1
    else:
        assert "WARNING: VCU118" not in output
    if case in {"setup", "hold", "pulse", "unrouted", "violated"}:
        assert "Final setup, hold, pulse width, routing or bus skew failed" in output
    elif case == "incomplete":
        assert "Incomplete bus-skew report" in output


# The final checkpoint model handles named cells and treats each D pin as
# its net. Supply multi-bit first stages and independent launch pins for X3.
X3_EVENTS = (0, 1, 2, 3, 4, 5, 8, 9, 10, 15)
X3_CROSSINGS = [
    f"nic_mac/u_cdc/{fifo}/{pointer}"
    for fifo in ("u_tx_fifo", "u_rx_fifo", "u_tx_csum_fifo")
    for pointer in ("sync_rptr", "sync_wptr")
] + [f"nic_mac/u_cdc/g_events[{i}].u_count/sync_gray" for i in X3_EVENTS]

X3_SKEW_PINS = r"""
proc unexpected_selector {} {puts "UNEXPECTED_SELECTOR"}
proc get_cells {args} {
    if {[lindex $args end] eq ""} {return {}}
    return [unknown get_cells {*}$args]
}
proc get_pins {args} {
    if {[lindex $args 0] eq "-leaf"} {
        if {$::env(CASE) eq "no_drivers"} {return {}}
        return [lmap pin [lindex $args end] {dict get $::launches $pin}]
    }
    if {[regexp {^NAME =~ "\*(\S+)/stage_q_reg\[0\]\*/D"$} \
            [string trim [lindex $args end]] -> bus]} {
        if {$::env(CASE) eq "no_stages" || ![dict exists $::captures $bus]} {return {}}
        return [dict get $::captures $bus]
    }
    return [unknown get_pins {*}$args]
}
"""


def _x3_skew_entry(bus: str, case: str) -> tuple[str, str]:
    """Build the live pin map before narrowing either report selector."""
    parent, sync = bus.rsplit("/", 1)
    stem = "src" if sync == "sync_gray" else sync.removeprefix("sync_")
    width = {"u_tx_fifo": 10, "u_rx_fifo": 14, "u_tx_csum_fifo": 6}.get(
        parent.rsplit("/", 1)[1], 8
    )
    drivers = [f"{parent}/{stem}_gray_q_reg[{bit}]" for bit in range(width)]
    if stem != "src":
        drivers[-1] = f"{parent}/{stem}_bin_q_reg[{width - 1}]"
    stages = [f"{bus}/stage_q_reg[0][{bit}]" for bit in range(width)]
    if bus.endswith("u_tx_fifo/sync_wptr") and case in ("replica", "missing_replica"):
        stages.append(stages[1] + "_rep")
        drivers.append(drivers[1])
    model = "".join(
        f"dict lappend captures {{{bus}}} {{{stage}/D}}\n"
        f"dict set launches {{{stage}/D}} {{{driver}/Q}}\n"
        for stage, driver in zip(stages, drivers, strict=True)
    )

    def cells(names: list[str]) -> str:
        return "[get_cells [list " + " ".join(f"{{{name}}}" for name in names) + "]]"

    pins = f'[get_pins -hierarchical -filter {{NAME =~ "*{bus}/stage_q_reg[0]*/D"}}]'
    source = (
        "[get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} "
        f"-of_objects [get_nets -of_objects {pins}]]]"
    )
    dest = f"[get_cells -of_objects {pins}]"
    count = f"Endpoints: {len(stages)}\n"
    if bus.endswith("u_tx_fifo/sync_rptr"):
        if case == "wrong_driver":
            drivers[-1] = f"{parent}/wptr_bin_q_reg[9]"
        if case == "combined":
            source = f"[list {source} {cells(drivers[2:])}]"
        elif case == "empty_source":
            source = "[get_cells [list]]"
        elif case == "unreadable":
            source = "[get_cells [unexpected_selector]]"
        else:
            source = cells(drivers)
    elif bus.endswith("u_tx_fifo/sync_wptr"):
        if case == "swapped":
            source = source.replace("sync_wptr", "sync_rptr")
        if case in ("one_bit", "split", "partial_first"):
            stages = stages[:1]
        elif case == "rest":
            stages = stages[1:]
        elif case == "repeated":
            stages[-1] = stages[0]
        elif case == "missing_replica":
            stages.pop()
        elif case == "short_count":
            count = "Endpoints: 9\n"
        elif case == "missing_count":
            count = ""
        if case == "combined":
            dest = f"[list {dest} {cells(stages[3:6])}]"
        elif case in ("nested", "nested_gap"):
            tail = stages[5:] if case == "nested" else stages[6:]
            dest = f"[list {cells(stages[:5])} [list {cells(tail)}]]"
        elif case == "bare_list":
            dest = "[list " + " ".join(f"{{{name}}}" for name in stages) + "]"
        elif case == "bad_member":
            dest = f"[list {dest} [unexpected_selector]]"
        elif case == "quoted":
            dest = f'[get_cells "{" ".join(stages)}"]'
        elif case == "limit_first":
            return model, f"set_bus_skew 3 -from {source} -to {dest}\n{count}"
        elif case in ("wrapped", "wrapped_gap"):
            names = stages if case == "wrapped" else stages[:-1]
            dest = cells(names).replace("} {", "}\n  {")
            return model, f"set_bus_skew -to {dest} \\\n  -from {source} 3.000\n{count}"
        else:
            dest = cells(stages[::-1])
    elif bus.endswith("g_events[10].u_count/sync_gray") and case == "partial_event":
        dest = cells(stages[:-1])
    return model, f"set_bus_skew -from {source} -to {dest} 3.000\n{count}"


@pytest.mark.parametrize(
    ("case", "expected"),
    (
        ("one_bit", "sync_wptr/stage_q_reg[0][1]"),
        ("repeated", "sync_wptr/stage_q_reg[0][9]"),
        ("wrong_driver", "u_tx_fifo/rptr_bin_q_reg[9]"),
        ("swapped", "u_tx_fifo/wptr_gray_q_reg[0]"),
        ("partial_event", "sync_gray/stage_q_reg[0][7]"),
        ("missing_replica", "sync_wptr/stage_q_reg[0][1]_rep"),
        ("no_stages", "no first stage in the netlist"),
        ("no_drivers", "no driver cells in the netlist"),
        ("empty_source", "u_tx_fifo/rptr_gray_q_reg[0]"),
        ("unreadable", "unreadable cell list"),
        ("short_count", "9 of 10 endpoints"),
        ("missing_count", "u_tx_fifo/sync_wptr"),
        ("split", "sync_wptr/stage_q_reg[0][0]"),
        ("nested_gap", "sync_wptr/stage_q_reg[0][5]"),
        ("wrapped_gap", "sync_wptr/stage_q_reg[0][9]"),
        ("bare_list", "unreadable cell list"),
        ("bad_member", "unreadable cell list"),
        ("combined", ""),
        ("nested", ""),
        ("wrapped", ""),
        ("quoted", ""),
        ("limit_first", ""),
        ("partial_first", ""),
        ("replica", ""),
        ("passing", ""),
    ),
)
def test_x3_final_skew_membership(tmp_path: Path, case: str, expected: str) -> None:
    """All IDs pass independently of which cells each constraint includes."""
    output = _run_final_step(tmp_path, "x3", case)
    assert "bus_skew_legal=1" in output
    assert "UNEXPECTED_SELECTOR" not in output
    assert "WARNING: VCU118" not in output
    if expected:
        assert "RESULT failed=1 image=0 reason=Missing bus-skew coverage" in output
        assert expected in output
    else:
        assert "RESULT failed=0 image=1" in output


def test_x3_ooc_normalized_skew(tmp_path: Path) -> None:
    """Feed the OOC audit mixed live hierarchies and explicit cell lists."""
    buses = [
        bus.replace("].u_count", "]/u_count") if i % 2 else bus
        for i, bus in enumerate(X3_CROSSINGS)
    ]
    pins = "".join(_x3_skew_entry(bus, "passing")[0] for bus in buses)
    audit = r"""
cd $::env(WORK)
source $::env(CHECKS)
source $::env(OOC)/queries.tcl
source $::env(OOC)/gray.tcl
proc rows {path} {
    set f [open $path r]
    try {return [lrange [split [read $f] "\n"] 0 end-1]} finally {close $f}
}
proc get_nets {args} {return [lindex $args end]}
proc get_cells {args} {
    set names [lindex $args end]
    if {[lindex $args 0] ne "-of_objects"} {return $names}
    return [lmap pin $names {file dirname $pin}]
}
set groups [open skew_groups.tsv w]
set report [open skew.rpt w]
set id 0
dict for {bus pins} $captures {
    set src {}
    set dst {}
    foreach pin $pins {
        lappend oq::grayPins $pin
        set driver [file dirname [dict get $launches $pin]]
        puts $groups [join [list $bus [llength $dst] tx sys $driver $pin 3 3] "\t"]
        lappend src $driver
        lappend dst [file dirname $pin]
    }
    puts $report "Id: [incr id]"
    puts $report [format {set_bus_skew -from [get_cells [list %s]] -to [get_cells [list %s]] 3.000} $src $dst]
    puts $report "Endpoints: [llength $pins]"
    puts $report $::env(RESULT_LINE)
}
close $groups
close $report
oq::auditSkew
# The OOC destination check alone cannot catch a missing driver.
set original [rows skew.rpt]
set missing {nic_mac/u_cdc/g_events[1]/u_count/src_gray_q_reg[1]}
set f [open skew.rpt w]
foreach line $original {
    puts $f [string map [list $missing other] $line]
}
close $f
if {![catch {oq::auditSkew} reason] || [string first "no skew constraint on $missing" $reason] < 0} {
    error "Expected the missing live driver in the coverage failure: $reason"
}
"""
    run_tcl(
        tmp_path,
        pins + X3_SKEW_PINS + audit,
        WORK=str(tmp_path),
        CASE="ooc",
        RESULT_LINE=BUS_SKEW_REPORT.splitlines()[-1],
        CHECKS=str(SCRIPT.with_name("timing_checks.tcl")),
        OOC=str(SCRIPT.parents[1] / "ooc"),
    )


def _run_final_step(
    tmp_path: Path, board: str, case: str, *, divider: int = 1, tck_period: float = 50.0
) -> str:
    report = BUS_SKEW_REPORT
    if case == "violated":
        report = report.replace("Slack (MET) : 2.300", "Slack (VIOLATED) : 0.000")
    elif case == "incomplete":
        report = report[: report.index("Id: 2")]
    if board == "x3":
        crossings = X3_CROSSINGS
        # Model the checkpoint's rounded CPU period independently of the
        # divider requested at export.
        actual = divider
        if case == "wrong_divider":
            actual = 2 if divider == 1 else 1
        period = ("3.103", "6.206", "9.308", "12.411")[actual - 1]
    else:
        crossings = [
            f"nic_mac/u_cdc/g_events[{i}].u_count/sync_gray" for i in X3_EVENTS
        ]
        crossings += [
            f"nic_1g_mac/u_cdc/g_events[{i}].u_count/sync_gray"
            for i in (0, 1, 2, 4, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20)
        ]
        crossings += [
            f"{mac}/u_cdc/{fifo}/{pointer}"
            for mac in ("nic_mac", "nic_1g_mac")
            for fifo in ("u_tx_fifo", "u_rx_fifo", "u_tx_csum_fifo")
            for pointer in ("sync_rptr", "sync_wptr")
        ]
        period = {
            "vector": "9.999",
            "old_vector_clock": "6.153",
            "slow_clock": "9.999",
            "vector_slow_clock": "7.999",
        }.get(case, "5.000")
    pin_maps = []
    entries = {}
    for i, dest in enumerate(crossings, 3):
        if case in ("omitted", "coverage_gaps") and i == 4:
            continue
        if board == "x3":
            pins, entry = _x3_skew_entry(dest, case)
            pin_maps.append(pins)
        else:
            entry = (
                f"set_bus_skew -from [get_cells {{{dest}/gray_reg[0]}}] "
                f"-to [get_cells {{{dest}/stage_q_reg[0][0]}}] 3.000\nEndpoints: 1\n"
            )
        entries[i] = entry
    if case in ("split", "partial_first"):
        followup = "rest" if case == "split" else "passing"
        _, second = _x3_skew_entry(crossings[1], followup)
        entries[len(crossings) + 3] = second
    for i, entry in entries.items():
        report = report.replace(
            "2. Bus Skew", f"{i} 10 source destination\n2. Bus Skew"
        )
        report += f"Id: {i}\n{entry}"
        report += BUS_SKEW_REPORT.splitlines()[-1] + "\n"
    fixture = tmp_path / "skew_fixture.rpt"
    fixture.write_text(report)
    model = (Path(__file__).with_name("fixtures") / "final_checkpoint.tcl").read_text()
    if board == "x3":
        model = "".join(pin_maps) + X3_SKEW_PINS + model
    output = run_tcl(
        tmp_path,
        model,
        WORK=str(tmp_path),
        CASE=case,
        MODEL_BOARD=board,
        MODEL_PART="xcux35-vsva1365-3-e" if board == "x3" else "xcvu9p-flga2104-2L-e",
        MODEL_PERIOD="4.000" if case in ("wrong_clock", "coverage_gaps") else period,
        MODEL_TCK_PERIOD=str(tck_period),
        FROST_CPU_CLK_DIV=str(divider),
        FROST_VECTOR=str(
            int(case in ("vector", "old_vector_clock", "vector_slow_clock"))
        ),
        FROST_VCU118_CPU_CLK_HZ="125000000"
        if case == "vector_slow_clock"
        else "100000000"
        if "slow_clock" in case
        else "",
        FROST_DEBUG_ILA=str(
            int(case in {"debug_probes", "missing_debug_probes", "missing_fetch_core"})
        ),
        SKEW=str(fixture),
        BUILD=str(SCRIPT.with_name("build_step.tcl")),
    )
    if case not in ("wrong_part", "wrong_top"):
        assert (tmp_path / "final_bus_skew.rpt").read_text() == report
        assert f"CHECK frost_ddr {board} final" in output
        assert f"CHECK frost_nic {board} final" in output
    return output


@pytest.mark.parametrize("rounded_zero", (False, True))
def test_pin_candidates_follow_failing_paths_and_respect_existing_constraints(
    tmp_path: Path,
    rounded_zero: bool,
) -> None:
    """Select pins on failing paths, excluding locks and shared LUTs."""
    model = r"""
source $::env(ENDPOINT_SCRIPT)
proc get_pins {args} {return [lindex $args end]}
proc get_cells {args} {
    set object [lindex $args end]
    if {[string match */A5LUT $object]} {
        if {$object eq "SLICE_X2Y2/A5LUT"} {return occupied_companion}
        return {}
    }
    return [file dirname $object]
}
proc get_bels {args} {return [lindex $args end]}
proc get_property {property cell} {
    switch -- $property {
        REF_NAME {return LUT3}
        LOCK_PINS {
            if {$cell eq "cpu/locked"} {return I0:A2}
            return ""
        }
        BEL {return A6LUT}
        LOC {
            if {$cell eq "cpu/shared"} {return SLICE_X2Y2}
            return SLICE_X1Y1
        }
        REF_PIN_NAME {return [file tail $cell]}
    }
    error "Unexpected property $property"
}
namespace eval frost_x3_local_placement {
    proc pin_map {cell} {
        if {$cell eq "cpu/fast"} {return {I0 A6 I1 A2}}
        if {$cell eq "cpu/almost_fast"} {return {I0 A5 I1 A2}}
        return {I0 A2 I1 A6}
    }
}
set report {
Slack (VIOLATED) : -0.012ns
    SLICE_X1Y1 r cpu/slow/I0
    SLICE_X1Y1 r cpu/locked/I0
    SLICE_X2Y2 r cpu/shared/I0
    SLICE_X1Y1 f cpu/fast/I0
    SLICE_X1Y1 r cpu/almost_fast/I0
    SLICE_X1Y1 r cpu/near_endpoint/I0
Slack (VIOLATED) : -0.008ns
    SLICE_X1Y1 r cpu/slow/I0
Slack (MET) : 0.010ns
    SLICE_X1Y1 r cpu/passing/I0
}
puts [frost_x3_endpoint_physopt::pin_candidates $report]
"""
    if rounded_zero:
        model = (
            model.replace("-0.012ns", "-0.000ns")
            .replace("-0.008ns", "0.000ns")
            .replace("0.010ns", "0.000ns")
        )
    output = run_tcl(tmp_path, model)
    assert output.strip() == "cpu/near_endpoint/I0 cpu/almost_fast/I0 cpu/slow/I0"


@pytest.mark.parametrize(
    ("candidate", "expected"),
    (
        ("{-0.011 -0.100 10}", True),
        ("{-0.012 -0.030 2}", True),
        ("{-0.012 -0.043 3}", False),
        ("{-0.013 0.000 1}", False),
        ("{-0.011 -0.100}", False),
        ("{}", False),
    ),
)
def test_pin_search_requires_global_timing_improvement(
    tmp_path: Path, candidate: str, expected: bool
) -> None:
    """A local improvement must also satisfy the global WNS/TNS ordering."""
    output = run_tcl(
        tmp_path,
        "source $::env(ENDPOINT_SCRIPT)\n"
        f"puts [frost_x3_endpoint_physopt::score_improves {candidate} {{-0.012 -0.043 3}}]\n",
    )
    assert output.strip() == str(int(expected))


@pytest.mark.parametrize(
    ("candidate", "expected"),
    (("{0.000 0.000 0}", True), ("{0.000 0.000 1}", False)),
)
def test_routed_refinement_retains_closure_at_a_rounded_tie(
    tmp_path: Path, candidate: str, expected: bool
) -> None:
    """Only removing the last failing endpoint turns a zero slack tie into closure."""
    output = run_tcl(
        tmp_path,
        "source $::env(ENDPOINT_SCRIPT)\n"
        f"puts [frost_x3_endpoint_physopt::score_improves {candidate} {{0.000 0.000 1}}]\n"
        f"puts [frost_x3_endpoint_physopt::score_setup_closed {candidate}]\n",
    )
    assert output.splitlines() == [str(int(expected))] * 2


@pytest.mark.parametrize(
    ("fixed", "flag", "protected", "expected"),
    (
        ("", "0", "0", True),
        ("{}", "0", "0", True),
        (" { LOGICAL_DRIVER }  ", "0", "0", True),
        ("{LOGICAL_DRIVER NODE0 NODE1}", "0", "0", False),
        ("{}", "1", "0", False),
        ("{}", "0", "1", False),
    ),
)
def test_route_refinement_respects_prescribed_physical_routes(
    tmp_path: Path, fixed: str, flag: str, protected: str, expected: bool
) -> None:
    """A driver placeholder is eligible; actual route constraints are preserved."""
    model = r"""
source $::env(ENDPOINT_SCRIPT)
proc get_property {property object} {
    switch -- $property {
        TYPE {return SIGNAL}
        FIXED_ROUTE {return $::env(FIXED)}
        IS_ROUTE_FIXED {return $::env(FLAG)}
        DONT_TOUCH {return $::env(PROTECTED)}
    }
    error "Unexpected property $property"
}
puts [frost_x3_endpoint_physopt::route_net_eligible data]
"""
    output = run_tcl(tmp_path, model, FIXED=fixed, FLAG=flag, PROTECTED=protected)
    assert output.strip() == str(int(expected))


@pytest.mark.parametrize("rounded_zero", (False, True))
def test_route_candidates_keep_worst_sink_and_skip_irrelevant_paths(
    tmp_path: Path,
    rounded_zero: bool,
) -> None:
    """Rank shared connections on failing paths by delay without retrying aliases."""
    model = r"""
source $::env(ENDPOINT_SCRIPT)
namespace eval frost_x3_local_placement {
    proc exact_objects {command names} {return $names}
}
proc get_nets {args} {
    set pin [lindex [lindex $args end] 0]
    if {$pin in {cpu/a/I0 cpu/b/I0}} {return shared}
    return $pin
}
proc get_property {property object} {
    switch -- $property {
        NAME {return $object}
        TYPE {return SIGNAL}
        DONT_TOUCH - IS_ROUTE_FIXED {return 0}
        FIXED_ROUTE {return {{LOGICAL_DRIVER}}}
    }
    error "Unexpected property $property"
}
set report {
Slack (VIOLATED) : -0.005ns
    net (fo=64, routed) 0.557 1.100 shared
    SLICE_X1Y1 r cpu/a/I0
    net (fo=1, routed) 0.700 1.900 single
    SLICE_X1Y1 r cpu/single/I0
    net (fo=256, routed) 0.800 2.700 oversized
    SLICE_X1Y1 r cpu/oversized/I0
    net (fo=4, routed) 0.050 2.800 short
    SLICE_X1Y1 r cpu/short/I0
    net (fo=4, routed) 0.600 3.400 other
    SLICE_X1Y1 f cpu/other/I0
Slack (VIOLATED) : -0.003ns
    net (fo=64, routed) 0.900 3.400 alias_of_shared
    SLICE_X1Y1 r cpu/b/I0
Slack (MET) : 0.002ns
    net (fo=64, routed) 0.950 3.400 passing
    SLICE_X1Y1 r cpu/passing/I0
}
puts [frost_x3_endpoint_physopt::route_candidates $report]
"""
    if rounded_zero:
        model = (
            model.replace("-0.005ns", "-0.000ns")
            .replace("-0.003ns", "0.000ns")
            .replace("0.002ns", "0.000ns")
        )
    assert run_tcl(tmp_path, model).strip() == "cpu/other/I0 cpu/a/I0"


@pytest.mark.parametrize("case", ("success", "branch", "placement", "timing", "pins"))
def test_shared_route_preserves_critical_branch_and_design_constraints(
    tmp_path: Path, case: str
) -> None:
    """Route the worst sink first, preserve it, and restore temporary constraints."""
    model = r"""
source $::env(ENDPOINT_SCRIPT)
set state original
set mutations {}
set original_fixed " { LOGICAL_DRIVER }  "
set fixed_routes [dict create data $original_fixed clock CLOCK_ROUTE]
set fixed [dict create data 0 clock 1]
proc get_nets {args} {return data}
proc get_property {property object} {
    set object [lindex $object 0]
    switch -- $property {
        NAME {return $object}
        TYPE {return SIGNAL}
        DONT_TOUCH {return 0}
        FIXED_ROUTE {return [dict get $::fixed_routes $object]}
        IS_ROUTE_FIXED {return [dict get $::fixed $object]}
        ROUTE {return CRITICAL_ROUTE}
    }
    error "Unexpected property $property"
}
proc set_property {property value object} {
    set object [lindex $object 0]
    switch -- $property {
        FIXED_ROUTE {dict set ::fixed_routes $object $value}
        IS_ROUTE_FIXED {dict set ::fixed $object [string is true -strict $value]}
        default {error "Unexpected property $property"}
    }
}
proc get_nodes {args} {
    if {$::state eq "complete" && $::env(CASE) eq "branch"} {return REPLACED}
    return CRITICAL_NODE
}
proc write_xdc {args} {
    set file [lindex $args end]
    set fh [open $file w]
    puts $fh "# Header names $file"
    puts $fh "create_clock -period 3.103 port"
    if {$::state eq "complete" && $::env(CASE) eq "timing"} {
        puts $fh "set_false_path -through cpu/critical/I0"
    }
    close $fh
}
proc route_design {args} {
    if {![dict get $::fixed clock]} {error "Clock was not protected"}
    if {$args eq "-unroute -nets data" && $::state eq "original"} {
        set ::state unrouted
    } elseif {$args eq "-pins cpu/critical/I0 -delay" && $::state eq "unrouted"} {
        set ::state critical
    } elseif {$args eq "-preserve" && $::state eq "critical"} {
        if {![dict get $::fixed data] ||
            [dict get $::fixed_routes data] ne "CRITICAL_ROUTE"} {
            error "Critical branch was not protected"
        }
        set ::state complete
    } else {error "Wrong routing order or scope: $::state $args"}
    lappend ::mutations $::state
}
namespace eval frost_x3_local_placement {
    proc exact_objects {command names} {return $names}
    proc constraint_flags {} {return original_flags}
    proc protected_nets {} {return protected}
    proc port_constraints {} {return board_pins}
    proc constrained_nets {property} {return $::fixed}
}
namespace eval frost_x3_endpoint_physopt {
    proc placement_signature {} {
        if {$::state eq "complete" && $::env(CASE) eq "placement"} {return MOVED}
        return original_placement
    }
    proc net_leaf_pins {net} {
        if {$::state eq "complete" && $::env(CASE) eq "pins"} {return REWIRED}
        return original_connections
    }
    proc clock_signature {} {return original_clocks}
    proc clock_routes {} {return [dict create clock original]}
    proc restore_clock_routes {routes} {
        if {$routes ne [dict create clock original]} {error "Clock state lost"}
    }
}
set failed [catch {
    frost_x3_endpoint_physopt::reroute_critical_sink cpu/critical/I0 $::env(PREFIX)
} result]
puts "RESULT failed=$failed reason=$result"
puts "ORDER $mutations"
if {!$failed} {
    puts "RESTORED [expr {[dict get $fixed data] == 0 &&
        [dict get $fixed_routes data] eq $original_fixed}]"
}
"""
    output = run_tcl(tmp_path, model, CASE=case, PREFIX=str(tmp_path / "trial"))
    assert "ORDER unrouted critical complete" in output
    assert f"RESULT failed={int(case != 'success')}" in output
    if case == "success":
        assert "RESTORED 1" in output
    elif case == "branch":
        assert "Router replaced the fixed critical branch" in output
    else:
        assert "changed placement, connections, or constraints" in output


@pytest.mark.parametrize("failure", ("routing", "constraints", "worse"))
def test_route_trials_rollback_before_trying_the_next_net(
    tmp_path: Path, failure: str
) -> None:
    """Rejected rewiring/route state cannot contaminate the next candidate."""
    model = r"""
source $::env(ENDPOINT_SCRIPT)
set state initial
set trial 0
set saved [dict create]
proc get_timing_paths {args} {return path}
proc report_timing {args} {return report}
proc get_pins {args} {return [lindex $args end]}
proc write_checkpoint {args} {dict set ::saved [lindex $args end] $::state}
proc close_design {} {set ::state discarded}
proc open_checkpoint {path} {set ::state [dict get $::saved $path]}
namespace eval frost_x3_endpoint_physopt {
    proc route_candidates {report} {return {cpu/a/I0 cpu/b/I0 cpu/c/I0}}
    proc reroute_critical_sink {pin prefix} {
        incr ::trial
        if {$::state ne "initial"} {error "Previous trial state leaked"}
        if {$::trial == 1} {
            set ::state $::env(FAILURE)
            if {$::state eq "constraints"} {error "Changed constraints"}
        } elseif {$::trial == 2} {set ::state closed} else {error "Ran after closure"}
    }
    proc routed_score {prefix} {
        switch -- $::state {
            initial {return {0.000 0.000 1}}
            routing {return {}}
            worse {return {-0.010 -0.010 1}}
            closed {return {0.000 0.000 0}}
        }
        error "Illegal state $::state"
    }
}
puts "RESULT [frost_x3_endpoint_physopt::refine_routes $::env(WORK)] state=$state trials=$trial"
"""
    output = run_tcl(tmp_path, model, WORK=str(tmp_path), FAILURE=failure)
    assert "state leaked" not in output
    assert "RESULT 1 state=closed trials=2" in output
    assert output.count("accepted_route=") == 1


@pytest.mark.parametrize("failure", ("routing", "logic", "worse"))
def test_pin_search_restores_checkpoint_after_each_rejected_trial(
    tmp_path: Path, failure: str
) -> None:
    """Every error or timing regression rolls back the full routed design."""
    # The router is represented by state transitions. A failed second trial
    # must restore the first accepted result, including its physical state,
    # before the next candidate can run.
    model = r"""
source $::env(ENDPOINT_SCRIPT)
set state initial
set trial 0
set saved [dict create]
proc get_timing_paths {args} {return {path0 path1}}
proc report_timing {args} {return report}
proc get_pins {args} {return [lindex $args end]}
proc write_checkpoint {args} {
    dict set ::saved [lindex $args end] $::state
}
proc close_design {} {set ::state closed}
proc open_checkpoint {path} {set ::state [dict get $::saved $path]}
namespace eval frost_x3_endpoint_physopt {
    proc pin_candidates {report} {return {cpu/a/I0 cpu/b/I0}}
    proc remap_routed_pin {pin target} {
        incr ::trial
        if {$::trial == 1} {
            if {$::state ne "initial"} {error "Wrong initial state"}
            set ::state better
            return 1
        }
        if {$::state ne "better"} {
            puts "ROLLBACK_FAILED $::trial $::state"
            error "Previous rejected trial leaked into next candidate"
        }
        set ::state $::env(FAILURE)
        if {$::state eq "logic"} {error "Changed logical connectivity"}
        return 1
    }
    proc routed_score {prefix} {
        switch -- $::state {
            initial {return {-0.032 -0.151 12}}
            better {return {-0.019 -0.119 11}}
            routing {return {}}
            worse {return {-0.040 -0.050 5}}
        }
        error "Illegal state $::state"
    }
}
puts "RESULT [frost_x3_endpoint_physopt::refine_pins $::env(WORK)] state=$state trials=$trial"
"""
    output = run_tcl(tmp_path, model, WORK=str(tmp_path), FAILURE=failure)
    assert "ROLLBACK_FAILED" not in output
    assert "RESULT 1 state=better trials=6" in output
    assert output.count("accepted_pin=") == 1


@pytest.mark.parametrize("case", ("success", "error", "ports", "clock", "hold"))
def test_individual_clock_trials_preserve_constraints_and_reject_illegal_results(
    tmp_path: Path, case: str
) -> None:
    """Each endpoint is an isolated trial with cleanup and full-state rollback."""
    model = (
        MODEL.split("source $::env(ENDPOINT_SCRIPT)")[0]
        + r"""
set tns -0.151
set checkpoints [dict create]
rename get_timing_paths model_get_timing_paths
proc get_timing_paths {args} {
    if {[lsearch -exact $args -to] >= 0} {return path0}
    return [model_get_timing_paths {*}$args]
}
proc write_checkpoint {args} {
    dict set ::checkpoints [lindex $args end] \
        [list $::ports $::period $::uncertainty $::groups $::tns]
}
proc close_design {} {set ::ports closed}
proc open_checkpoint {path} {
    lassign [dict get $::checkpoints $path] \
        ::ports ::period ::uncertainty ::groups ::tns
}
proc phys_opt_design {args} {
    if {[dict size $::groups] != 1 || abs($::uncertainty - 0.030) > 1e-9} {
        error "Clock optimization did not isolate exactly one endpoint"
    }
    puts "OPTIMIZED $args"
    set ::tns -0.100
    if {$::env(CASE) eq "error"} {error "Clock optimizer failed"}
    if {$::env(CASE) eq "ports"} {set ::ports moved}
    if {$::env(CASE) eq "clock"} {set ::period 6.206}
}
source $::env(ENDPOINT_SCRIPT)
namespace eval frost_x3_endpoint_physopt {
    proc routed_score {prefix} {
        if {$::env(CASE) eq "hold" && $::tns == -0.100} {return {}}
        return [list -0.032 $::tns 12]
    }
}
set result [frost_x3_endpoint_physopt::refine_clocks $::env(WORK) 0.0]
puts "RESULT accepted=$result ports=$ports period=$period uncertainty=$uncertainty groups=[dict size $groups] tns=$tns"
"""
    )
    output = run_tcl(tmp_path, model, WORK=str(tmp_path), CASE=case)
    assert output.count("OPTIMIZED -clock_opt") == 2
    assert "ports=original period=3.103 uncertainty=0.0 groups=0" in output
    assert f"RESULT accepted={int(case == 'success')}" in output
    assert output.strip().endswith(f"tns={-0.100 if case == 'success' else -0.151:.3f}")


@pytest.mark.parametrize("changed", ("none", "format", "physical"))
def test_pin_trials_guard_buffered_clock_routes_and_restore_existing_flags(
    tmp_path: Path, changed: str
) -> None:
    """Clock definitions alone must not omit the net after a global buffer."""
    model = r"""
source $::env(ENDPOINT_SCRIPT)
set routes [dict create source SOURCE buffered DISTRIBUTION ground GROUND]
set fixed_routes [dict create source "" buffered DISTRIBUTION ground ""]
set fixed [dict create source 0 buffered 1 ground 0]
proc get_pins {args} {return {clock_pin tied_pin}}
proc get_nets {args} {
    if {[lsearch -exact $args -top_net_of_hierarchical_group] >= 0} {
        return [lindex $args end]
    }
    if {[lsearch -exact $args -of_objects] >= 0} {
        if {[lindex $args end] eq "clock"} {return source}
        return {buffered buffered ground}
    }
    return [lindex $args end]
}
proc get_clocks {args} {
    if {[lsearch -exact $args -of_objects] >= 0 && [lindex $args end] eq "ground"} {
        return {}
    }
    return clock
}
proc get_property {property object} {
    switch -- $property {
        NAME {return $object}
        TYPE {
            if {$object eq "ground"} {return GROUND}
            return GLOBAL_CLOCK
        }
        ROUTE {return [dict get $::routes $object]}
        FIXED_ROUTE {return [dict get $::fixed_routes $object]}
        IS_ROUTE_FIXED {return [dict get $::fixed $object]}
    }
    error "Unexpected property $property"
}
proc get_nodes {args} {
    set object [lindex $args end]
    if {[dict get $::routes $object] eq "REROUTED"} {return moved_node}
    if {[dict get $::routes $object] eq "REORDERED"} {return {leaf root}}
    return {root leaf}
}
proc get_pips {args} {return root_to_leaf}
proc set_property {property value object} {
    set object [lindex $object 0]
    switch -- $property {
        IS_ROUTE_FIXED {dict set ::fixed $object [string is true -strict $value]}
        FIXED_ROUTE {dict set ::fixed_routes $object $value}
        default {error "Unexpected property $property"}
    }
}
proc reset_property {property object} {set_property $property "" $object}
namespace eval frost_x3_local_placement {
    proc exact_objects {command names} {return $names}
}
set before [frost_x3_endpoint_physopt::clock_routes]
puts "GUARDED [dict keys $before]"
dict for {name saved} $before {set_property IS_ROUTE_FIXED true $name}
if {$::env(CHANGED) eq "physical"} {dict set routes buffered REROUTED}
if {$::env(CHANGED) eq "format"} {dict set routes buffered REORDERED}
set failed [catch {frost_x3_endpoint_physopt::restore_clock_routes $before} result]
puts "RESULT failed=$failed result=$result"
if {!$failed} {
    set after [frost_x3_endpoint_physopt::clock_routes]
    set restored 1
    dict for {name saved} $before {
        if {[lrange [dict get $after $name] 1 end] ne [lrange $saved 1 end]} {set restored 0}
    }
    puts "RESTORED $restored"
}
"""
    output = run_tcl(tmp_path, model, CHANGED=changed)
    assert "GUARDED buffered source" in output
    assert f"RESULT failed={int(changed == 'physical')}" in output
    if changed == "physical":
        assert "changed clock routing: buffered" in output
    else:
        assert "RESTORED 1" in output
