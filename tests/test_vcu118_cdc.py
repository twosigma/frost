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

"""Check the linked VCU118 constraints on the 1G PCS readiness crossing."""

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
set synth_args {}
foreach name {synth_design source frost_ddr::check frost_nic::check
              report_timing_summary write_checkpoint} {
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
        "report_timing_summary -file work/post_synth_timing.rpt",
        "write_checkpoint -force work/post_synth.dcp",
    ]
