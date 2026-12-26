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

"""Mocked constraint audit and negative controls for NIC reset timing policy."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Literal

import pytest

import reset_timing_audit as rta

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_preset_selector_boundary() -> None:
    """Only the preset pin name selects this unrelated hierarchy for checking."""
    preset = "set_false_path -to [get_pins */PRE]"
    unrelated = "set_false_path -to [get_pins */PRELOAD]"
    assert rta._extract_xdc_reset_statements(f"{unrelated}\n{preset}") == preset


def test_per_flow_manifest_covers_all_four_flows() -> None:
    """Every flow has an explicit manifest and requires post-impl physical review."""
    assert set(rta.FLOW_MANIFESTS) == {"asic", "ooc_h7", "x3", "vcu118"}
    for flow, manifest in rta.FLOW_MANIFESTS.items():
        assert manifest.requires_physical_review is True
        for rel in manifest.constraint_files:
            assert (REPO_ROOT / rel).is_file(), f"missing {rel} for {flow}"
        branches = {fam.branch for fam in manifest.families}
        assert branches == {"tx_req_branch", "tx_core_branch", "rx_reset"}
    assert (
        rta.FLOW_MANIFESTS["asic"].tx_policy_status
        == "intentionally_untimed_unqualified"
    )
    assert (
        rta.FLOW_MANIFESTS["ooc_h7"].tx_policy_status
        == "intentionally_untimed_unqualified"
    )
    assert rta.FLOW_MANIFESTS["x3"].tx_policy_status == "timed_bounded"
    assert rta.FLOW_MANIFESTS["vcu118"].tx_policy_status == "timed_bounded"


def test_asic_sdc_audit_enumerates_eight_mac_cuts_and_blocks_certification() -> None:
    """ASIC SDC cuts all 8 MAC async pins (including TX) and refuses certification."""
    result = rta.audit_asic_sdc(REPO_ROOT)
    assert result.errors == ()
    assert result.mode == "installed_false_path_cut"
    assert len(result.distinct_endpoints) == 8
    assert len(result.cut_tx_endpoints) == 4
    assert result.timed_tx_endpoints == ()
    assert result.warnings

    certified, reasons = rta.evaluate_tx_reset_certification(result)
    assert not certified
    assert any("untimed" in r for r in reasons)
    assert any("post-implementation physical review" in r for r in reasons)

    # Even a justified signoff without physical review cannot certify.
    certified_no_phys, reasons_no_phys = rta.evaluate_tx_reset_certification(
        result,
        rta.TxResetSignoff(
            flow="asic",
            basis="reset_width_and_clock_relation",
            justification="Reset pulse held >= 8 TX clocks with bounded skew",
            physical_review_complete=False,
        ),
    )
    assert not certified_no_phys
    assert any("physical review" in r for r in reasons_no_phys)

    # Deleted pin, widened selector, and duplicate false_path all fail the audit.
    missing = rta.audit_asic_sdc(
        REPO_ROOT,
        omit_async_pins=(
            "soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_tx_reset.sync_req.stage1/SET",
        ),
    )
    assert missing.errors and "expected 2 asynchronous reset pins" in missing.errors[0]

    widened = rta.audit_asic_sdc(
        REPO_ROOT,
        extra_async_pins=(
            "soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_tx_reset.sync_core.extra/SET",
        ),
    )
    assert widened.errors and "expected 2 asynchronous reset pins" in widened.errors[0]

    sdc_dup = (REPO_ROOT / "asic/constraint.sdc").read_text(encoding="utf-8") + (
        "\nset_false_path -to [list "
        "soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_tx_reset.sync_req.stage0/SET]\n"
    )
    dup = rta.audit_asic_sdc(REPO_ROOT, sdc_text=sdc_dup)
    assert dup.errors and any("duplicate false_path" in e for e in dup.errors)


@pytest.mark.parametrize("dual", [False, True])
def test_ooc_reset_tcl_distinguishes_inactive_and_installed_modes(dual: bool) -> None:
    """OOC reset.tcl reports inactive connectivity-only vs installed false-path mode."""
    inactive = rta.audit_ooc_reset_tcl(REPO_ROOT, install=False, dual=dual)
    assert inactive.errors == ()
    assert inactive.mode == "inactive_connectivity_only"
    assert inactive.exceptions == ()
    assert inactive.timed_tx_endpoints == ()
    assert inactive.cut_tx_endpoints == ()
    assert len(inactive.distinct_endpoints) == (16 if dual else 8)
    assert not rta.evaluate_tx_reset_certification(inactive)[0]

    installed = rta.audit_ooc_reset_tcl(REPO_ROOT, install=True, dual=dual)
    assert installed.errors == ()
    assert installed.mode == "installed_false_path_cut"
    assert len(installed.cut_tx_endpoints) == (8 if dual else 4)
    assert installed.timed_tx_endpoints == ()
    assert not rta.evaluate_tx_reset_certification(installed)[0]


def test_ooc_reset_tcl_negative_controls() -> None:
    """Missing stage, selector widening, and overridden bounds fail the OOC audit."""
    missing_stage = rta.audit_ooc_reset_tcl(
        REPO_ROOT,
        install=True,
        omit_presets=(
            "platform/soc/nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]/PRE",
        ),
    )
    assert missing_stage.errors

    widened = rta.audit_ooc_reset_tcl(
        REPO_ROOT,
        install=True,
        extra_presets=(
            "platform/soc/nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[2]/PRE",
        ),
    )
    assert widened.errors

    overridden = rta.audit_ooc_reset_tcl(
        REPO_ROOT,
        install=True,
        extra_tcl=(
            "set_max_delay -datapath_only 3.0 -from sys -to "
            "{platform/soc/nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[0]/PRE}"
        ),
    )
    assert overridden.errors and any(
        "false_path overrides bounded TX reset" in e for e in overridden.errors
    )


@pytest.mark.parametrize(
    "flow, expected_timed_tx",
    [("x3", 9), ("vcu118", 18)],
)
def test_fpga_xdc_tx_reset_branches_pass_static_audit_and_require_physical_review(
    flow: Literal["x3", "vcu118"], expected_timed_tx: int
) -> None:
    """X3 and VCU118 bound both TX branches independently with zero TX false paths."""
    result = rta.audit_fpga_xdc_tx_reset(REPO_ROOT, flow)
    assert result.errors == ()
    assert len(result.timed_tx_endpoints) == expected_timed_tx
    assert result.cut_tx_endpoints == ()

    # Text-only audit still requires post-implementation physical review.
    certified, reasons = rta.evaluate_tx_reset_certification(result)
    assert not certified
    assert any("post-implementation physical review" in r for r in reasons)

    # With explicit physical review signoff, the bounded flow certifies cleanly.
    certified_signed, reasons_signed = rta.evaluate_tx_reset_certification(
        result,
        rta.TxResetSignoff(
            flow=flow,
            basis="max_delay",
            justification="Physical implementation review verified all 4 TX families and zero overlap",
            physical_review_complete=True,
        ),
    )
    assert certified_signed and reasons_signed == ()


@pytest.mark.parametrize("flow", ["x3", "vcu118"])
def test_fpga_xdc_negative_controls_deleted_duplicate_domain_and_overlap(
    flow: Literal["x3", "vcu118"],
) -> None:
    """Deleted, duplicate, out-of-domain, overlapping-false-path, and datapath-only mutations fail."""
    xdc_path = (
        REPO_ROOT / "boards/x3/constr/x3.xdc"
        if flow == "x3"
        else REPO_ROOT / "boards/vcu118/constr/vcu118.xdc"
    )
    original = xdc_path.read_text(encoding="utf-8")

    # 1. Deleted constraint family (drop core_sample_q_reg[0]/D max_delay).
    deleted_text = re.sub(
        r"set_max_delay 1\.0 -from \[get_cells -hierarchical -filter \{[^}]*core_hold_q_reg\[2\][^}]*\}\] "
        r"-to \[get_pins -hierarchical -filter \{[^}]*core_sample_q_reg\[0\]/D[^}]*\}\]",
        "",
        original,
        flags=re.DOTALL,
    )
    assert deleted_text != original
    deleted = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        xdc_text=deleted_text,
    )
    assert deleted.errors and any(
        "missing tx_core_branch_sample" in e for e in deleted.errors
    )

    # 2. Deleted stage pin in netlist (missing stage 1 preset).
    missing_stage = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        omit_pins=(
            "u_frost_subsystem/soc/nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]/PRE",
        ),
    )
    assert missing_stage.errors and any(
        "missing tx_req_branch_presets" in e for e in missing_stage.errors
    )

    # 3. Duplicate max_delay on the same endpoint.
    dup = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        extra_tcl=(
            "set_max_delay -datapath_only 3.0 -from $nic_core_clk -to "
            "{u_frost_subsystem/soc/nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[0]/PRE}"
            if flow == "x3"
            else "set_max_delay -datapath_only 3.0 -from $core_clk -to "
            "{u_frost_subsystem/soc/nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[0]/PRE}"
        ),
    )
    assert dup.errors and any("duplicate set_max_delay" in e for e in dup.errors)

    # 4. Out-of-domain selector widening (unrelated pin matches wildcard) & wrong launch clock.
    widened = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        extra_pins=(
            "other_block/nic_mac/u_cdc/u_tx_reset/sync_core/chain_q_reg[0]/PRE",
        ),
    )
    assert widened.errors and any(
        "out-of-domain set_max_delay" in e for e in widened.errors
    )

    tx_pre_stmt = (
        "set_max_delay -datapath_only 3.0 -from $nic_core_clk -to [get_pins -hierarchical -filter {\n"
        '    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_*/chain_q_reg*/PRE"}]'
        if flow == "x3"
        else "set_max_delay -datapath_only 3.0 -from $core_clk -to [get_pins -hierarchical -filter {\n"
        '    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_*/chain_q_reg*/PRE" ||'
    )
    wrong_launch_text = original.replace(
        tx_pre_stmt,
        tx_pre_stmt.replace("$nic_core_clk", "$nic_rx_clk").replace(
            "$core_clk", "$nic_rx_clk"
        ),
        1,
    )
    assert wrong_launch_text != original
    wrong_launch = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        xdc_text=wrong_launch_text,
    )
    assert wrong_launch.errors and any(
        "out-of-domain launch" in e for e in wrong_launch.errors
    )

    # 5. Overlapping set_false_path shadowing a bounded TX preset endpoint.
    overlap = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        extra_tcl=(
            "set_false_path -to "
            "{u_frost_subsystem/soc/nic_mac/u_cdc/u_tx_reset/sync_core/chain_q_reg[0]/PRE}"
        ),
    )
    assert overlap.errors and any(
        "overlapping set_false_path" in e for e in overlap.errors
    )
    assert overlap.cut_tx_endpoints

    # A broad selector can hit those same endpoints without naming the reset instance.
    broad = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        xdc_text=original
        + (
            "\nset_false_path -to [get_pins -hierarchical -filter "
            '{NAME =~ "*chain_q_reg*/PRE"}]\n'
        ),
    )
    assert any("overlapping set_false_path" in error for error in broad.errors)
    assert broad.cut_tx_endpoints

    # 6. Adding -datapath_only to a TX-clock 1.0 ns segment drops hold/removal checks.
    bad_dp_text = original.replace(
        "set_max_delay 1.0 -from [get_cells -hierarchical -filter {\n"
        '    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]',
        "set_max_delay -datapath_only 1.0 -from [get_cells -hierarchical -filter {\n"
        '    NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]',
        1,
    )
    assert bad_dp_text != original
    bad_dp = rta.audit_fpga_xdc_tx_reset(
        REPO_ROOT,
        flow,
        xdc_text=bad_dp_text,
    )
    assert bad_dp.errors and any(
        "datapath_only=True, expected False" in e for e in bad_dp.errors
    )


def test_vcu118_1g_clk_ok_attribution_inventory() -> None:
    """Confirm VCU118 1G clk_ok_q div4 launch vs legacy PCS selectors without editing XDC."""
    inv = rta.audit_vcu118_1g_clk_ok_attribution(REPO_ROOT)
    assert inv["rtl_clk_ok_on_div4"] is True
    assert inv["rtl_drives_clk_ok_and_reset_done"] is True
    assert inv["xdc_has_pcs_selector_on_clk_ok"] is True
    assert inv["cdc_tcl_rejects_pcs_launch"] is True
    assert inv["ooc_levels_uses_pcs_sys"] is True
    assert inv["h7_models_clk_ok_in_pcs_bank"] is True
    assert inv["status"] == "selector_and_ooc_attribution_review_pending"
    assert inv["active_constraints_modified"] is False
