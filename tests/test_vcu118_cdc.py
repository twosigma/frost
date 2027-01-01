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

"""Check VCU118 readiness constraints and complete Gray-bus coverage."""

from pathlib import Path
import re
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CDC_TCL = "boards/vcu118/constr/vcu118_cdc.tcl"
MODEL_TCL = "tests/fixtures/vcu118/cdc_timing_model.tcl"

RESET = "u_eth1g/u_pcs_ready_sync/stage_q_reg[0][2]/D"
TX_LOCK = "u_eth1g/u_pcs_ready_sync/stage_q_reg[0][1]/D"
RX_LOCK = "u_eth1g/u_pcs_ready_sync/stage_q_reg[0][0]/D"
SOC = "u_frost_subsystem/soc/gen_nic_1g."
CLOCK_OK = [
    f"{SOC}nic_1g_mac/u_cdc/u_clk_ok_sync/stage_q_reg[0][{bit}]/D" for bit in (0, 1)
]
RESET_DONE = f"{SOC}nic_1g/u_phy_status_sync/stage_q_reg[0][1]/D"
DIAGNOSTIC = f"{SOC}nic_1g/u_csr/g_phy_diag.u_diag_tog_sync/stage_q_reg[0][0]/D"


def _run_linked(
    tmp_path: Path, launches: dict[str, str], case: str, exceptions: str = ""
) -> subprocess.CompletedProcess[str]:
    """Source the production files against the modelled pins."""
    harness = tmp_path / "linked.tcl"
    pins = "".join(
        f"add_pin {{{pin}}} {{{clocks}}}\n" for pin, clocks in launches.items()
    )
    harness.write_text(
        f"source {MODEL_TCL}\n{pins}{exceptions}\n"
        f"source fpga/build/nic_recovery.tcl\nsource {CDC_TCL}\n"
    )
    return subprocess.run(
        ["tclsh", str(harness), case],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def _linked_pins() -> dict[str, str]:
    """Return the launch clocks of the registered readiness crossing."""
    return {RESET: "pcs", TX_LOCK: "", RX_LOCK: ""} | dict.fromkeys(
        [*CLOCK_OK, RESET_DONE, DIAGNOSTIC], "div4"
    )


def test_readiness_crossing_constraints(tmp_path: Path) -> None:
    """Bound the PCS reset alone and leave the NIC samples without exceptions."""
    result = _run_linked(tmp_path, _linked_pins(), "valid")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"bound 3.0 pcs {RESET}",
        f"false_path {TX_LOCK} {RX_LOCK}",
    ]
    # The bit indices above follow the synchronizer's input order.
    rtl = (REPO_ROOT / "boards/vcu118/vcu118_eth1g.sv").read_text()
    assert re.search(
        r"\) u_pcs_ready_sync \(\s*\.i_clk\s*\(i_clk_div4\),\s*\.i_rst\s*\(1'b0\),"
        r"\s*\.i_async\(\{rst_125_out, tx_locked, rx_locked\}\)",
        rtl,
    )


@pytest.mark.parametrize("pin", [*CLOCK_OK, RESET_DONE])
def test_mixed_readiness_input_is_rejected(tmp_path: Path, pin: str) -> None:
    """Reject PCS reset logic in front of any NIC sample, as in the former LUT."""
    result = _run_linked(tmp_path, _linked_pins() | {pin: "pcs div4"}, "valid")
    assert result.returncode != 0
    assert f"VCU118 CDC found a PCS launch into {pin}" in result.stderr


@pytest.mark.parametrize(
    "case, missing, exceptions, expected",
    [
        ("unbounded", None, "", "NIC recovery max requirement"),
        ("valid", RESET, "", "distinct PCS reset first stage"),
        ("valid", RX_LOCK, "", "distinct PLL lock first stages"),
        ("valid", DIAGNOSTIC, "", "distinct NIC samples of CPU/4 levels"),
        (
            "valid",
            None,
            f"set {{::cut({DIAGNOSTIC})}} 1",
            "NIC recovery invalid min margin",
        ),
        (
            "valid",
            None,
            f"set {{::bound(div4,{RESET_DONE})}} 3.0",
            "NIC recovery min launch mismatch",
        ),
    ],
)
def test_readiness_crossing_faults(
    tmp_path: Path, case: str, missing: str | None, exceptions: str, expected: str
) -> None:
    """Reject an absent pin, a lost bound and an exception that hides hold."""
    pins = _linked_pins()
    if missing is not None:
        del pins[missing]
    result = _run_linked(tmp_path, pins, case, exceptions)
    assert result.returncode != 0
    assert expected in result.stderr


@pytest.mark.parametrize(
    "board, constraints",
    [("x3", "constr/cpu_clock_boundary.tcl"), ("vcu118", "constr/vcu118_cdc.tcl")],
)
def test_linked_constraints_reach_the_checkpoint(
    tmp_path: Path, board: str, constraints: str
) -> None:
    """Apply each board's linked file after synthesis and before its checkpoint."""
    flow = (REPO_ROOT / "fpga/build/build_step.tcl").read_text()
    start = flow.index("    synth_design {*}$synth_args\n")
    end = flow.index("    report_utilization -file $work_directory/post_synth_util.rpt")
    harness = tmp_path / "flow.tcl"
    harness.write_text(
        f"set board_name {board}\n"
        f"set board_specific_directory boards/{board}\n"
        + r"""
set work_directory work
set script_directory fpga/build
set vector_enabled 1
set vector_vlen 256
set synth_args {}
foreach name {synth_design source frost_ddr::check frost_nic::check
              frost_vector_register_ram::check report_timing_summary write_checkpoint} {
    namespace eval [namespace qualifiers ::$name] {}
    proc ::$name {args} [format {puts "%s $args"} $name]
}
proc get_cells {args} {}
proc getenv_default {name default} {return $default}
"""
        + flow[start:end]
    )
    result = subprocess.run(
        ["tclsh", str(harness)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "synth_design ",
        f"source boards/{board}/{constraints}",
        f"frost_ddr::check {board} link",
        f"frost_nic::check {board} link",
        "source fpga/build/vector_register_ram.tcl",
        "frost_vector_register_ram::check 1 256 1",
        "report_timing_summary -file work/post_synth_timing.rpt",
        "write_checkpoint -force work/post_synth.dcp",
    ]


def _skew_crossings() -> list[str]:
    events = {
        "nic_mac": (0, 1, 2, 3, 4, 5, 8, 9, 10, 15),
        "nic_1g_mac": (0, 1, 2, 4, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20),
    }
    return [
        f"{mac}/u_cdc/g_events[{event}].u_count/sync_gray"
        for mac, indices in events.items()
        for event in indices
    ] + [
        f"{mac}/u_cdc/u_{fifo}_fifo/sync_{pointer}ptr"
        for mac in events
        for fifo in ("tx", "rx", "tx_csum")
        for pointer in ("r", "w")
    ]


def _skew_entry(
    idx: int,
    crossing: str,
    sources: str,
    sinks: str,
    endpoints: int | None = 3,
    selector_form: str = "flat",
    from_override: str = "",
) -> str:
    """Format one report entry for a modeled Gray bus."""
    drivers = [f"{crossing}/gray_reg[{bit}]" for bit in sources]
    stages = [f"{crossing}/stage_q_reg[0][{bit}]" for bit in sinks]
    if selector_form == "nested":

        def pin_query(bits: str) -> str:
            return f'[get_pins -hierarchical -filter {{NAME =~ "*{crossing}/stage_q_reg[0]{bits}/D"}}]'

        pins = pin_query("*")
        from_selector = (
            "[get_cells -of_objects [get_pins -leaf -filter {DIRECTION == OUT} "
            f"-of_objects [get_nets -of_objects {pins}]]]"
        )
        dest_pins = pin_query(f"[{sinks[0]}-{sinks[-1]}]") if sinks != sources else pins
        to_selector = f"[get_cells -of_objects {dest_pins}]"
    elif selector_form == "list":
        driver_list = " ".join(f"{{{cell}}}" for cell in drivers)
        stage_list = " ".join(f"{{{cell}}}" for cell in stages)
        from_selector = f"[get_cells [list {driver_list}]]"
        to_selector = f"[get_cells [list {stage_list}]]"
    else:
        from_selector = f"[get_cells {{{' '.join(drivers)}}}]"
        to_selector = f"[get_cells {{{' '.join(stages)}}}]"
    count = "" if endpoints is None else f"Endpoints: {endpoints}\n"
    report_status = "S" + "lack (MET)"
    return (
        f"Id: {idx}\n"
        f"set_bus_skew -from {from_override or from_selector} -to {to_selector} 3.000\n"
        f"{count}{report_status} : 0.100ns\n"
    )


@pytest.mark.parametrize(
    "fault, expected",
    [
        ("", ""),
        ("missing_driver", "no skew constraint on"),
        ("missing_destination", "no skew constraint on"),
        ("short_count", "2 of 3 endpoints"),
        ("split_bus", "of 3 endpoints"),
        ("missing_count", "Missing bus-skew coverage"),
        ("missing_fifo", "nic_1g_mac/u_cdc/u_tx_csum_fifo/sync_wptr"),
        ("complete_after_partial", ""),
        ("list_selectors", ""),
        ("list_missing_destination", "no skew constraint on"),
        ("nested_selectors", ""),
        ("empty_from", "no skew constraint on"),
        ("nested_missing_destination", "stage_q_reg[0][9]"),
        ("unknown_query", "unreadable cell list"),
    ],
)
def test_vcu118_skew_coverage(tmp_path: Path, fault: str, expected: str) -> None:
    """Require one constraint containing the whole bus and all its drivers."""
    crossings = _skew_crossings()
    first, last = crossings[0], crossings[-1]
    bits = "0123456789" if fault == "nested_missing_destination" else "012"
    sample = {
        "missing_driver": ("01", "012", 3),
        "missing_destination": ("012", "01", 3),
        "short_count": ("012", "012", 2),
        "split_bus": ("01", "01", 2),
        "missing_count": ("012", "012", None),
        "complete_after_partial": ("01", "01", 2),
        "nested_missing_destination": (bits, bits[:-1], len(bits)),
    }.get(fault.removeprefix("list_"), (bits, bits, len(bits)))
    selector_form = {
        "list_selectors": "list",
        "list_missing_destination": "list",
        "nested_selectors": "nested",
        "nested_missing_destination": "nested",
    }.get(fault, "flat")
    from_override = {
        "empty_from": "[get_cells [list]]",
        "unknown_query": "[get_cells [fixture_query]]",
    }.get(fault, "")
    report = tmp_path / "skew.rpt"
    entries = [
        _skew_entry(
            1, first, *sample, selector_form=selector_form, from_override=from_override
        )
    ]
    entries.extend(
        _skew_entry(idx, crossing, bits, bits, len(bits), selector_form=selector_form)
        for idx, crossing in enumerate(crossings[1:], 2)
        if fault != "missing_fifo" or crossing != last
    )
    if fault == "split_bus":
        entries.append(_skew_entry(len(crossings) + 1, first, "2", "2", 1))
    if fault == "complete_after_partial":
        entries.append(_skew_entry(len(crossings) + 1, first, "012", "012"))
    report.write_text("".join(entries))
    harness = tmp_path / "skew.tcl"
    harness.write_text(
        "source fpga/build/timing_checks.tcl\n"
        "set crossings {"
        + " ".join(crossings)
        + "}\n"
        + r"""
set bus_bits [split [lindex $argv 1] ""]
proc fixture_query {} {
    puts "FIXTURE_QUERY_RAN"
    return {}
}
proc get_pins {args} {
    set result {}
    if {[lindex $args 0] eq "-leaf"} {
        foreach net [lindex $args end] {
            lappend result [regsub {stage_q_reg\[0\](\[[0-9]+\])/D$} $net {gray_reg\1/Q}]
        }
        return $result
    }
    set filter [lindex $args end]
    foreach crossing $::crossings {
        if {[string first "*$crossing/stage_q_reg" $filter] < 0} {continue}
        foreach bit $::bus_bits {
            if {[string first {[0-8]/D} $filter] >= 0 && $bit > 8} {continue}
            lappend result [format {%s/stage_q_reg[0][%d]/D} $crossing $bit]
        }
    }
    return $result
}
proc get_nets {opt pins} {return $pins}
proc get_cells {args} {
    if {[lindex $args 0] ne "-of_objects"} {return [lindex $args 0]}
    return [lmap pin [lindex $args 1] {file dirname $pin}]
}
require_skew_coverage vcu118 [lindex $argv 0]
"""
    )
    result = subprocess.run(
        ["tclsh", str(harness), str(report), bits],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert "FIXTURE_QUERY_RAN" not in result.stdout
    if expected:
        assert result.returncode != 0, result.stdout
        assert expected in result.stderr
    else:
        assert result.returncode == 0, result.stderr
