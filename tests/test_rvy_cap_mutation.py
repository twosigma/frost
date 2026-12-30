# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Prove that the RVY capability proofs reject a fault in what they check.

Each case stages a proof, changes one expression of the RTL it reads, and
expects the assertion with the given label to fail, so a pass of the real proof is not vacuous.
"""

import shutil
import subprocess
from collections import deque
from pathlib import Path

import pytest

from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
PKG = Path("hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv")
CLASSIFIER = Path("hw/rtl/cpu_and_mem/cpu/id_stage/instr_operand_classifier.sv")
# Each case runs one sby task; this is its allowance in the formal CI plan.
MUTATION_TIMEOUT_S = 600
BOUNDS_PROOF = ROOT / "formal/rvy_bounds_equiv.sby"
CAP_PROOF = ROOT / "formal/rvy_cap_equiv.sby"
CLASSIFIER_PROOF = ROOT / "formal/instr_operand_classifier.sby"
CSR_CAPS = Path("hw/rtl/cpu_and_mem/cpu/csr/rvy_csr_caps.sv")
CSR_FILE = Path("hw/rtl/cpu_and_mem/cpu/csr/csr_file.sv")
CSR_FILE_RVY_PROOF = ROOT / "formal/csr_file_rvy.sby"
CSR_CAPS_PROOF = ROOT / "formal/rvy_csr_caps.sby"
PCC = Path("hw/rtl/cpu_and_mem/cpu/cpu_ooo/rvy/rvy_pcc.sv")
PCC_PROOF = ROOT / "formal/rvy_pcc.sby"
INF_HARNESS = Path("formal/rvy_inf_equiv.sv")
INF_PROOF = ROOT / "formal/rvy_inf_equiv.sby"
ACCESS_PROOF = ROOT / "formal/rvy_access_equiv.sby"
BOUNDARY_PROOF = ROOT / "formal/mem_auth_boundary.sby"
WRAPPER = Path("hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv")
DMMU = Path("hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv")
MMU_RVY_PROOF = ROOT / "formal/mmu_rvy.sby"
LQ = Path("hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv")
LQ_PARKED_PROOF = ROOT / "formal/lq_parked_fault.sby"
TAGCTL = Path("hw/rtl/lib/cache/frost_tag_controller.sv")
TAGCTL_PROOF = ROOT / "formal/frost_tag_controller.sby"
FABRIC_DRAIN_HARNESS = Path("formal/rvy_fabric_drain.sv")
FABRIC_DRAIN_PROOF = ROOT / "formal/rvy_fabric_drain.sby"
CPU_AXI_MASTER = Path("hw/rtl/cpu_top/cpu_axi_master.sv")
CAP_UNIT = Path("hw/rtl/cpu_and_mem/cpu/tomasulo/fu_shims/rvy_cap_unit.sv")
CAP_UNIT_PIPE_PROOF = ROOT / "formal/rvy_cap_unit_pipe.sby"


def expect_failure(
    tmp_path: Path,
    proof_file: Path,
    task: str,
    source_file: Path,
    original: str,
    mutated: str,
    assertion: str,
    *,
    isolate: bool = False,
) -> None:
    """Run one mutation, optionally demanding a witness for one property."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    source = (ROOT / source_file).read_text(encoding="utf-8")
    assert source.count(original) == 1, f"{source_file}: mutated text changed"

    proof = stage_proof(proof_file, ROOT, tmp_path)
    if isolate:
        # Apply this after the normal assertion counts in the staged script.
        # An absent label must fail setup, never pass as a counterexample.
        script = proof.read_text(encoding="utf-8")
        assert script.count("\n[files]") == 1
        checks = (
            f"chformal -assert -remove t:$check r:FLAVOR=assert %i c:{assertion} %d\n"
            "select -assert-count 1 t:$check r:FLAVOR=assert %i\n"
        )
        proof.write_text(
            script.replace("\n[files]", f"\n{checks}\n[files]"), encoding="utf-8"
        )
    (tmp_path / source_file).write_text(
        source.replace(original, mutated), encoding="utf-8"
    )

    logfile = tmp_path / "sby.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    assert result.returncode != 0, "the mutation escaped the formal check"
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=60))
    assert "DONE (FAIL," in output, output
    failed = [line for line in output.splitlines() if "failed assertion" in line]
    assert any(assertion in line for line in failed), output


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "assertion"),
    (
        # The address comparison that selects the bound corrections.
        (
            "a_hi = (a_mid < d.r);\n    sh = ",
            "a_hi = (a_mid <= d.r);\n    sh = ",
            "p_base",
        ),
        # The reserved P bit dropped from the integrity check.
        (
            "(meta[42:28] != '0) || (meta[YMetaP] && !RVYHybrid);",
            "(meta[42:28] != '0);",
            "p_malformed",
        ),
    ),
)
def test_bounds_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str
) -> None:
    """The bounds proof reports a changed decode or integrity check."""
    # The boundary mutation also trips p_candidates on arbitrary stored
    # fields. Require a failure of the actual decoded base independently
    # of which property the solver would falsify first.
    expect_failure(
        tmp_path, BOUNDS_PROOF, "bmc", PKG, original, mutated, assertion, isolate=True
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("task", "original", "mutated", "assertion"),
    (
        # YPERMC of a capability failing integrity keeps G.
        (
            "perm",
            "if (malformed) r.meta[YMetaG] = 1'b0;",
            "if (1'b0) r.meta[YMetaG] = 1'b0;",
            "p_ypermc_meta",
        ),
        # The exponent not raised when rounding grows the length.
        (
            "setb",
            "ie_f = grow ? (6'(YMaxE - 1) - e) : (6'(YMaxE) - e);",
            "ie_f = 6'(YMaxE) - e;",
            "p_bounds_field",
        ),
        # A strict top comparison in the subset test.
        (
            "subset",
            "(b2.top <= b1.top)",
            "(b2.top < b1.top)",
            "p_subset",
        ),
        # A capability failing integrity treated as representable.
        (
            "rep_inc_malformed",
            "yrep_inc = !d.malformed && ((d.e >= 6'd50) ||",
            "yrep_inc = ((d.e >= 6'd50) ||",
            "p_malformed_not_representable",
        ),
        # The operand form's carry into bit E taken one too often.
        (
            "rep_inc_e7_13",
            "carry_e = ((a[YMaxE-4:0] & lo_mask) > (~inc[YMaxE-4:0] & lo_mask));",
            "carry_e = ((a[YMaxE-4:0] & lo_mask) >= (~inc[YMaxE-4:0] & lo_mask));",
            "p_add_representable",
        ),
        (
            "rep_set_malformed",
            "yrep_set = !d.malformed && ((d.e >= 6'd50) || same);",
            "yrep_set = ((d.e >= 6'd50) || same);",
            "p_malformed_not_representable",
        ),
        # The stored tag without the SL rule.
        (
            "ldst",
            "ystore_tag = ctag && a.c && (a.sl || meta[YMetaG]);",
            "ystore_tag = ctag && a.c;",
            "p_store_tag",
        ),
    ),
)
def test_cap_proof_rejects_mutation(
    tmp_path: Path, task: str, original: str, mutated: str, assertion: str
) -> None:
    """Each group of the capability helper proof reports a changed helper."""
    expect_failure(tmp_path, CAP_PROOF, task, PKG, original, mutated, assertion)


@pytest.mark.formal
def test_classifier_proof_rejects_rvy_mutation(tmp_path: Path) -> None:
    """The RVY classifier task reports YMV classified as reading rs2."""
    expect_failure(
        tmp_path,
        CLASSIFIER_PROOF,
        "rvy_bmc",
        CLASSIFIER,
        "raw_class.uses_int_rs2 = i_instr.source_reg_2 != '0;",
        "raw_class.uses_int_rs2 = 1'b1;",
        "p_uses_int_rs2",
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "assertion"),
    (
        # An odd write to mepc keeps the capability tag.
        (
            "s1_odd <= c1_epc && c1_rmw[0];",
            "s1_odd <= (s0_hot[KSepc] || s0_hot[KDpc]) && c1_rmw[0];",
            "p_mepc_odd_untagged",
        ),
        # An odd write to dpc keeps the capability tag.
        (
            "s1_odd <= c1_epc && c1_rmw[0];",
            "s1_odd <= (s0_hot[KMepc] || s0_hot[KSepc]) && c1_rmw[0];",
            "p_dpc_odd_untagged",
        ),
        # A null capability CSR reset with zero derived fields.
        (
            "mscratch_cap_q <= riscv_pkg::YPccNull;",
            "mscratch_cap_q <= '0;",
            "p_mscratch_wellformed",
        ),
        # The vectored range checked against cause 11 instead of 13.
        (
            "c1_top = {c1_to[XLEN-1:2], 2'b00} + XLEN'(4 * HiCause);",
            "c1_top = {c1_to[XLEN-1:2], 2'b00} + XLEN'(44);",
            "p_mtvec_vector_range",
        ),
        # The address-set rule without its sealed check.
        (
            "wr_keep_tag = s1_cap.ctag && !s1_cap.meta[riscv_pkg::YMetaCT] &&",
            "wr_keep_tag = s1_cap.ctag &&",
            # Either trap vector's property reports it.
            "tvec_never_sealed",
        ),
        # A code-pointer CSR that ignores an invalid address.
        (
            "code_addr_valid = !translation_active || (drv.e == 6'(riscv_pkg::YMaxE)) ||",
            "code_addr_valid = 1'b1 || (drv.e == 6'(riscv_pkg::YMaxE)) ||",
            # Either supervisor code pointer's property reports it.
            "_invalid_va_untagged",
        ),
        # The debug root read as a null capability.
        (
            "riscv_pkg::CsrDrootc: read_cap = riscv_pkg::YPccRoot;",
            "riscv_pkg::CsrDrootc: read_cap = riscv_pkg::YPccNull;",
            "p_drootc_reads_root",
        ),
    ),
)
def test_csr_caps_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str
) -> None:
    """The capability CSR proof reports a changed write, reset or read rule."""
    expect_failure(
        tmp_path, CSR_CAPS_PROOF, "bmc", CSR_CAPS, original, mutated, assertion
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("source_file", "original", "mutated", "assertion"),
    (
        # senvcfg.Y dropped from the readback.
        (
            CSR_FILE,
            "(XLEN'(senvcfg_fiom) << riscv_pkg::EnvcfgFiomBit) |\n"
            "      (XLEN'(senvcfg_y) << riscv_pkg::EnvcfgYBit);",
            "(XLEN'(senvcfg_fiom) << riscv_pkg::EnvcfgFiomBit);",
            "p_rvy_envcfg_y",
        ),
        # Pointer masking offered to the purecap build.
        (
            PKG,
            "localparam bit SsnpmPmlen7  = ((`FROST_RVY_ON == 0) ||",
            "localparam bit SsnpmPmlen7  = ((`FROST_RVY_ON == 1) ||",
            "p_rvy_pmm_zero",
        ),
    ),
)
def test_csr_file_rvy_proof_rejects_mutation(
    tmp_path: Path, source_file: Path, original: str, mutated: str, assertion: str
) -> None:
    """The RVY csr_file proof reports a missing Y bit or a writable PMM."""
    expect_failure(
        tmp_path, CSR_FILE_RVY_PROOF, "bmc", source_file, original, mutated, assertion
    )


@pytest.mark.formal
def test_csr_file_rvy_hybrid_proof_rejects_masking_in_capability_mode(
    tmp_path: Path,
) -> None:
    """The hybrid csr_file proof reports masking in Capability Pointer Mode."""
    expect_failure(
        tmp_path,
        CSR_FILE_RVY_PROOF,
        "hybrid_bmc",
        CSR_FILE,
        "(eff_data_priv == riscv_pkg::PrivU) && !mstatus_mxr && pm_pointer_mode) ?",
        "(eff_data_priv == riscv_pkg::PrivU) && !mstatus_mxr) ?",
        "p_pm_mode_exact",
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("source_file", "original", "mutated", "assertion"),
    (
        # xRET installs a sentry without unsealing it.
        (
            PCC,
            "xret_pcc.meta[riscv_pkg::YMetaCT] = 1'b0;",
            "xret_pcc.meta[riscv_pkg::YMetaCT] = xret_pcc.meta[riscv_pkg::YMetaCT];",
            "p_xret_unseals",
        ),
        # A committing JALR installs whether or not it changes the PCC.
        (
            PCC,
            "assign jalr_install = i_jalr_commit && jalr_rd_q.change;",
            "assign jalr_install = i_jalr_commit;",
            "p_changes_only_at_install",
        ),
        # The side RAM read at the resolving JALR's tag instead of the head.
        (
            PCC,
            "jalr_rd_q <= jalr_ram[i_head_tag];",
            "jalr_rd_q <= jalr_ram[i_jalr_wr_tag];",
            "p_side_ram_read",
        ),
        # A sealed JALR target keeps its tag.
        (
            PKG,
            "yjalr_tag = ctag && !meta[YMetaCT] && !d.malformed && yrep_set(addr, target, d);",
            "yjalr_tag = ctag && !d.malformed && yrep_set(addr, target, d);",
            "p_jalr_installs_target",
        ),
        # The check operands of a JALR install decoded at the old address.
        (
            PCC,
            "jalr_chk = riscv_pkg::ypcc_chk(i_jalr_target, jalr_pcc);",
            "jalr_chk = riscv_pkg::ypcc_chk(addr_q, jalr_pcc);",
            "p_chk_matches_pcc",
        ),
        # The check operands not decoded after a trap or xRET install.
        (
            PCC,
            "else if (chk_pend_q) chk_q <= riscv_pkg::ypcc_chk(addr_q, pcc_q);",
            "else if (1'b0) chk_q <= riscv_pkg::ypcc_chk(addr_q, pcc_q);",
            "p_chk_is_pcc_decode",
        ),
        # A trap in a JALR's install cycle saves the old PCC.
        (
            PCC,
            "assign o_save_pcc      = jalr_install ? jalr_pcc : pcc_q;",
            "assign o_save_pcc      = pcc_q;",
            "p_save_is_jalr_pcc",
        ),
    ),
)
def test_pcc_proof_rejects_mutation(
    tmp_path: Path, source_file: Path, original: str, mutated: str, assertion: str
) -> None:
    """The PCC proof reports a changed install, side RAM read or saved PCC."""
    expect_failure(
        tmp_path, PCC_PROOF, "bmc", source_file, original, mutated, assertion
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated"),
    (
        # E = 51 counted as infinite.
        (
            "assign e_max = (d.e == 6'(riscv_pkg::YMaxE));",
            "assign e_max = (d.e >= 6'd51);",
        ),
        # The exact definition without its base test.
        (
            "assign exact_inf = (b.base == '0) && b.top[64];",
            "assign exact_inf = b.top[64];",
        ),
    ),
)
def test_inf_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str
) -> None:
    """The infinite-bounds proof tells E == 52 from a wider or base-blind test."""
    expect_failure(
        tmp_path, INF_PROOF, "bmc", INF_HARNESS, original, mutated, "p_e52_iff_exact"
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "assertion"),
    (
        # An access ending at the top of the address space counted invalid.
        (
            "(end_excl <= {1'b1, {XLEN{1'b0}}}) &&\n        sv39_va_canonical",
            "(end_excl < {1'b1, {XLEN{1'b0}}}) &&\n        sv39_va_canonical",
            "p_data_access",
        ),
        # A block that starts at the top of the bounds counted as touching them.
        (
            "(below_top || (at_top && (top[CboBlockLog2-1:0] != '0)))",
            "(below_top || at_top)",
            "p_cbo_block",
        ),
        # Empty bounds counted as holding a byte of the block.
        (
            "any_ok = (top > {1'b0, base}) &&\n",
            "any_ok = 1'b1 &&\n",
            "p_cbo_block",
        ),
        # W required only with R: CBO.ZERO without W allowed.
        (
            "yaccess_block_ok = c.ok && (!need_read || c.r) && c.w &&",
            "yaccess_block_ok = c.ok && (!need_read || c.r) && (!need_read || c.w) &&",
            "p_cbo_block",
        ),
        # A block whose index equals the base's counted wholly in bounds of a
        # base inside it.
        (
            "(!at_base || (base[CboBlockLog2-1:0] == '0))",
            "1'b1",
            "p_cbo_block",
        ),
        # A wrapping access counted in bounds of a top above 2^64.
        (
            "range_ok = (c.cand.a_hi ? in1 : in0) && (end_excl <= {1'b1, {XLEN{1'b0}}});",
            "range_ok = (c.cand.a_hi ? in1 : in0);",
            "p_data_access",
        ),
        # The data range checked against the bound candidates the decode did
        # not select.
        (
            "range_ok = (c.cand.a_hi ? in1 : in0)",
            "range_ok = (c.cand.a_hi ? in0 : in1)",
            "p_data_access",
        ),
        # The block checked against the bound candidates the decode did not
        # select.
        (
            "in_sel = c.cand.a_hi ? in1 : in0;",
            "in_sel = c.cand.a_hi ? in0 : in1;",
            "p_cbo_block",
        ),
    ),
)
def test_access_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str
) -> None:
    """The data-authority proof reports a changed range, block or permission rule."""
    task = "access_data_bmc" if assertion == "p_data_access" else "access_cbo_bmc"
    expect_failure(tmp_path, ACCESS_PROOF, task, PKG, original, mutated, assertion)


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "task"),
    (
        # A carry of the low 12 bits counted as leaving the window although
        # the window's bits above them are not all ones.
        (
            "de_p = (z[13:12] == 2'b01) && xones;",
            "de_p = (z[13:12] == 2'b01);",
            "rel_data_bmc",
        ),
        # The top's high part one short when it wraps below zero.
        (
            "qt = ((azero && ct_n) ? 7'd2 : 7'd0)",
            "qt = ((azero && ct_n) ? 7'd1 : 7'd0)",
            "rel_data_bmc",
        ),
        # The top's bit-64 correction dropped.
        (
            "flip = 2'({th0w, th0w1} - {1'b0, bh65}) >= 2'd2;",
            "flip = 1'b0;",
            "rel_data_bmc",
        ),
        # An access ending exactly at the top refused.
        ("nl_le = (nl <= tsh);", "nl_le = (nl < tsh);", "rel_data_bmc"),
        # An access below zero that ends at 2^64 or above counted as ending
        # below it.
        (
            "end64 = (!wrap_p && !wrap_n && amax && dn_p) || (wrap_n && !dn_p && !dn_n);",
            "end64 = (!wrap_p && !wrap_n && amax && dn_p);",
            "rel_data_bmc",
        ),
        # Bounds counted infinite without a zero base.
        (
            "infinite = !d.malformed && (bsh == '0) && t65[XLEN];",
            "infinite = !d.malformed && t65[XLEN];",
            "rel_data_bmc",
        ),
        # The last byte of the access not checked for Sv39 validity.
        (
            "va_ok  = sv39_va_canonical(ea) && end_le && sv39_va_canonical(s1);",
            "va_ok  = sv39_va_canonical(ea) && end_le;",
            "rel_data_bmc",
        ),
        # The candidate choice compared with the representable base inclusively.
        (
            "a_hi = (YMW'(authority.addr >> d.e) < d.r);",
            "a_hi = (YMW'(authority.addr >> d.e) <= d.r);",
            "rel_old_data_bmc",
        ),
        # A block ending exactly at the top refused.
        (
            "blk_lt_t = (el[XLEN-1:CboBlockLog2] < tsh[XLEN-1:CboBlockLog2]);",
            "blk_lt_t = (el[XLEN-1:CboBlockLog2] <= tsh[XLEN-1:CboBlockLog2]);",
            "rel_cbo_bmc",
        ),
        # Empty bounds counted as holding one byte of a block.
        (
            "top_gt_base = (!dTB[6] && (dTB != '0)) || ((dTB == '0) && (t > b));",
            "top_gt_base = (!dTB[6] && (dTB != '0)) || ((dTB == '0) && (t >= b));",
            "rel_cbo_bmc",
        ),
        # A block whose index equals the base's counted wholly in bounds of a
        # base inside it.
        (
            "every  = from_base && (!at_base || (bsh[CboBlockLog2-1:0] == '0)) && below_top;",
            "every  = from_base && below_top;",
            "rel_cbo_bmc",
        ),
    ),
)
def test_access_rel_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, task: str
) -> None:
    """The issue-form proofs report a changed carry, wrap, correction or rule."""
    expect_failure(tmp_path, ACCESS_PROOF, task, PKG, original, mutated, "p_rel")


@pytest.mark.formal
@pytest.mark.parametrize(
    ("task", "original", "mutated", "assertion"),
    (
        pytest.param(
            "bmc",
            "(riscv_pkg::RVY && !i_translation_active &&\n"
            "       o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && mem_iss_refused) ||",
            "1'b0 ||",
            "p_refused_store_faults",
            id="store_fault",
        ),
        pytest.param(
            "bmc",
            "!mem_rs_issue_is_sc &&\n      !(riscv_pkg::RVY && mem_iss_refused_without_pma) &&",
            "!mem_rs_issue_is_sc &&",
            "p_refused_store_never_completes",
            id="store_complete",
        ),
        pytest.param(
            "bmc",
            "      sq_addr_update.valid   = store_update_without_pma && store_addr_pma_ok;",
            "      sq_addr_update.valid   = o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && store_addr_pma_ok;",
            "p_refused_store_no_sq_addr_valid",
            id="sq_addr_bare",
        ),
        pytest.param(
            "bmc",
            "      sq_data_update.valid = store_update_without_pma && store_addr_pma_ok;",
            "      sq_data_update.valid = o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && store_addr_pma_ok;",
            "p_refused_store_no_sq_data_valid",
            id="sq_data_bare",
        ),
        pytest.param(
            "bmc",
            "      sq_addr_update.valid   = dmmu_store_ok;",
            "      sq_addr_update.valid   = dmmu_out_valid && dmmu_out_needs_sq;",
            "p_refused_translated_store_no_sq_addr_valid",
            id="sq_addr_translated",
        ),
        pytest.param(
            "bmc",
            "      sq_data_update.valid   = dmmu_store_ok;",
            "      sq_data_update.valid   = dmmu_out_valid && dmmu_out_needs_sq;",
            "p_refused_translated_store_no_sq_data_valid",
            id="sq_data_translated",
        ),
        pytest.param(
            "bmc",
            "    lq_addr_update.fault_kind = (riscv_pkg::RVY && mem_iss_refused) ?",
            "    lq_addr_update.fault_kind = (1'b0) ?",
            "p_refused_load_parks",
            id="lq_bare",
        ),
        pytest.param(
            "bmc",
            "    end else begin\n      lq_addr_update_final = lq_addr_update;\n    end",
            "    end else begin\n      lq_addr_update_final = lq_addr_update;\n"
            "      lq_addr_update_final.valid = lq_addr_update.valid && !mem_iss_refused;\n    end",
            "p_refused_load_parks",
            id="lq_bare_drop_valid",
        ),
        pytest.param(
            "bmc",
            "      lq_addr_update_final.fault_kind = dmmu_out_fault;",
            "      lq_addr_update_final.fault_kind = riscv_pkg::DFAULT_NONE;",
            "p_refused_translated_load_parks",
            id="lq_translated",
        ),
        pytest.param(
            "bmc",
            "      lq_addr_update_final.valid = dmmu_out_lq_capture_valid;",
            "      lq_addr_update_final.valid = dmmu_out_lq_capture_valid && !dmmu_out_cheri;",
            "p_refused_translated_load_parks",
            id="lq_translated_drop_valid",
        ),
        pytest.param(
            "bmc",
            "(dmmu_out_fault == riscv_pkg::DFAULT_NONE);",
            "1'b1;",
            "p_refused_translated_store_not_ok",
            id="dmmu_store_ok",
        ),
        pytest.param(
            "bmc",
            "  assign store_misalign_issue = i_translation_active ? dmmu_store_fault",
            "  assign store_misalign_issue = i_translation_active ? 1'b0",
            "p_refused_translated_store_faults",
            id="translated_store_fault",
        ),
        pytest.param(
            "bmc",
            "  assign dmmu_iss_valid = i_translation_active &&",
            "  assign dmmu_iss_valid = i_translation_active && !dmmu_iss_refused &&",
            "p_dmmu_issue_live",
            id="dmmu_iss_valid_drop",
        ),
        pytest.param(
            "bmc",
            "    mem_rs_issue_w = mem_rs_issue_raw;\n"
            "    if (i_backend_recovery_hold) mem_rs_issue_w.valid = 1'b0;",
            "    mem_rs_issue_w = mem_rs_issue_raw;\n"
            "    if (i_backend_recovery_hold || mem_iss_refused) mem_rs_issue_w.valid = 1'b0;",
            "p_wrapper_issue_gate",
            id="wrapper_issue_gate",
        ),
        pytest.param(
            "bmc",
            "      sq_data_update.valid = store_update_without_pma && store_addr_pma_ok;",
            "      sq_data_update.valid = sq_bare_capture && store_addr_pma_ok;",
            "p_pending_store_hidden",
            id="pending_store_hidden",
        ),
        pytest.param(
            "hybrid_bmc",
            "      first_q <= riscv_pkg::pm_check_addr(first, i_translation_active, mode);",
            "      first_q <= first;",
            "p_answer_exact",
            id="hybrid_pmm_check",
        ),
        pytest.param(
            "hybrid_bmc",
            "      sq_data_update.valid = store_update_without_pma && store_addr_pma_ok;",
            "      sq_data_update.valid = o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && store_addr_pma_ok;",
            "p_refused_store_no_sq_data_valid",
            id="hybrid_sq_data_bare",
        ),
    ),
)
def test_mem_auth_boundary_rejects_mutation(
    tmp_path: Path, task: str, original: str, mutated: str, assertion: str
) -> None:
    """The issue-boundary proof reports a refused or pending access reaching any queue output."""
    expect_failure(
        tmp_path,
        BOUNDARY_PROOF,
        task,
        WRAPPER,
        original,
        mutated,
        assertion,
        isolate=True,
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "assertion"),
    (
        # A refused op allowed through the issue bypass.
        (
            "assign iss_noncanonical = !riscv_pkg::sv39_va_canonical(iss_in.va) || i_iss_cheri;",
            "assign iss_noncanonical = !riscv_pkg::sv39_va_canonical(iss_in.va);",
            "p_rvy_refused_no_bypass",
        ),
        # A refused op resolved in S1 as if its authority allowed it.
        (
            "assign s1_noncanonical = !riscv_pkg::sv39_va_canonical(s1_q.va) || s1_cheri_q;",
            "assign s1_noncanonical = !riscv_pkg::sv39_va_canonical(s1_q.va);",
            "p_rvy_refused",
        ),
        # The refusal dropped between S1 and S2.
        (
            "gen_rvy_auth.s2_cheri_q <= s1_move && gen_rvy_auth.s1_cheri_q;",
            "gen_rvy_auth.s2_cheri_q <= 1'b0;",
            "p_rvy_refusal_follows_op",
        ),
    ),
)
def test_dmmu_refusal_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str
) -> None:
    """The data MMU's refusal proof reports a refused op that walks, bypasses or loses it."""
    expect_failure(
        tmp_path,
        MMU_RVY_PROOF,
        "dmmu_capture_prove",
        DMMU,
        original,
        mutated,
        assertion,
    )


@pytest.mark.formal
@pytest.mark.parametrize("source", ("tlb", "s1c", "walk"))
def test_dmmu_generation_order_rejects_mutation(tmp_path: Path, source: str) -> None:
    """Let a stale read hide the physical refusal on one source at a time."""
    check = f"cap_region_denied({source}_pa, cap_cached_only)"
    expect_failure(
        tmp_path,
        MMU_RVY_PROOF,
        "dmmu_leaf_bmc",
        DMMU,
        f"{check};",
        f"{check} && !{source}_y_load;",
        f"p_rvy_{source}_leaf_order",
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "assertion", "task"),
    (
        # A staged access with a parked fault allowed a store forward.
        (
            "        !coh_launch_hold_q && !coherent_address_fault && !sq_no_older_store &&",
            "        !coh_launch_hold_q && !sq_no_older_store &&",
            "p_parked_fault_reads_nothing",
            "prove_forward",
        ),
        # A staged access with a parked fault allowed to launch during its
        # probe.
        (
            "(riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) == riscv_pkg::DFAULT_NONE);",
            "1'b1;",
            "p_parked_fault_reads_nothing",
            "prove_probe_launch",
        ),
        # A parked fault completing without its exception.
        (
            "cdb_stage_data.exception <= misalign_bypass_data_sel;",
            "cdb_stage_data.exception <= 1'b0;",
            "p_parked_fault_completes_with_exception",
            "prove",
        ),
    ),
)
def test_lq_parked_fault_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str, task: str
) -> None:
    """The load queue's parked-fault proof reports a refused load that reads or completes clean."""
    expect_failure(tmp_path, LQ_PARKED_PROOF, task, LQ, original, mutated, assertion)


@pytest.mark.formal
def test_rvy_tagctl_release_rejects_mutation(tmp_path: Path) -> None:
    """Masking a finished slot from release_ready must break the per-request response bound."""
    expect_failure(
        tmp_path,
        TAGCTL_PROOF,
        "tagctl_bound_prove",
        TAGCTL,
        "  assign release_ready = busy_q & seen_q & done_q;",
        "  assign release_ready = (busy_q & seen_q & done_q) & ~(SlotCount'(1) << 1);",
        "p_bounded_response",
    )


@pytest.mark.formal
def test_rvy_tagctl_spurious_error_rejects_mutation(tmp_path: Path) -> None:
    """Inventing an error on a good read must break the response-error check."""
    expect_failure(
        tmp_path,
        TAGCTL_PROOF,
        "tagctl_bmc",
        TAGCTL,
        "        rerr_q[resp_slot] <= i_mem_resp_error;",
        "        rerr_q[resp_slot] <= i_mem_resp_error || (resp_slot == '0);",
        "p_resp_data_passes",
    )


@pytest.mark.formal
def test_rvy_tagctl_missed_read_reply_rejects_mutation(tmp_path: Path) -> None:
    """Missing a good read response capture must break p_bounded_response; control passes."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    # Control: a tracked good read on ID 1 reaches release under F_TAGCTL_FAIR.
    ctrl_dir = tmp_path / "control"
    ctrl_proof = stage_proof(TAGCTL_PROOF, ROOT, ctrl_dir)
    ctrl_sby = ctrl_proof.parent / "tagctl_good_read_ctrl.sby"
    ctrl_sby.write_text(
        "[options]\n"
        "mode cover\n"
        "depth 16\n\n"
        "[engines]\n"
        "smtbmc boolector\n\n"
        "[script]\n"
        "verilog_defines -D F_TAGCTL_FAIR\n"
        "read -formal -sv frost_tag_ram_formal.sv\n"
        "read -formal -sv frost_tag_decide.sv\n"
        "read -formal -sv frost_tag_controller.sv\n"
        "chparam -set ADDR_WIDTH 10 -set DDR_BASE 512 -set DDR_LOG2_BYTES 9 "
        "-set LINE_BYTES 32 -set LINES_PER_TAG_LINE_LOG2 2 -set CACHE_SETS 2 "
        "-set ROOT_WORD_BITS 2 -set HOME_READ_IDS 2 -set HOME_WRITE_IDS 1 "
        "frost_tag_controller\n"
        "hierarchy -top frost_tag_controller\n"
        "script free_undefined.ys\n"
        "prep -top frost_tag_controller -flatten\n"
        "memory_map -keepdc\n"
        "setundef -undriven -anyseq\n"
        "chformal -cover -remove t:$check r:FLAVOR=cover %i c:c_tr_good_read %d\n"
        "select -assert-count 1 t:$check r:FLAVOR=cover %i\n\n"
        "[files]\n"
        "../hw/rtl/lib/cache/frost_tag_controller.sv\n"
        "../hw/rtl/lib/cache/frost_tag_decide.sv\n"
        "frost_tag_ram_formal.sv\n"
        "free_undefined.ys\n",
        encoding="utf-8",
    )
    ctrl = subprocess.run(
        ["sby", "-f", ctrl_sby.name],
        cwd=ctrl_proof.parent,
        capture_output=True,
        text=True,
        timeout=MUTATION_TIMEOUT_S,
        check=False,
    )
    assert ctrl.returncode == 0 and "DONE (PASS," in ctrl.stdout + ctrl.stderr, (
        ctrl.stdout + ctrl.stderr
    )
    assert "c_tr_good_read" in ctrl.stdout + ctrl.stderr

    expect_failure(
        tmp_path / "mutant",
        TAGCTL_PROOF,
        "tagctl_bound_prove",
        TAGCTL,
        "        seen_q[resp_slot] <= 1'b1;",
        "        if (resp_slot != SlotBits'(1) || i_mem_resp_error) seen_q[resp_slot] <= 1'b1;",
        "p_bounded_response",
        isolate=True,
    )


@pytest.mark.formal
def test_rvy_fabric_drain_rejects_missing_fetch_reply(tmp_path: Path) -> None:
    """Suppressing boot-fetch R replies must break the bus-restart bound."""
    expect_failure(
        tmp_path,
        FABRIC_DRAIN_PROOF,
        "bmc",
        FABRIC_DRAIN_HARNESS,
        "    owed_q[4:3], owed_q[2] && (alias_write_q || alias_q == None || alias_q == Answer), owed_q[1:0]",
        "    2'b00, owed_q[2] && (alias_write_q || alias_q == None || alias_q == Answer), owed_q[1:0]",
        "p_restarts",
    )


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated"),
    (
        pytest.param(
            "  assign r_known = pending_q[i_axi_rid] && !write_q[i_axi_rid];",
            "  assign r_known = (pending_q[i_axi_rid] && !write_q[i_axi_rid]) || "
            "(i_axi_rid == ID_BITS'(34) && i_req_valid && i_req_id == ID_BITS'(34));",
            id="early_fetch_reply",
        ),
        pytest.param(
            "        else r_valid_q <= 1'b0;",
            "        else if (r_id_q != ID_BITS'(34)) r_valid_q <= 1'b0;",
            id="duplicate_fetch_reply",
        ),
    ),
)
def test_rvy_fabric_drain_rejects_fetch_reply_ownership_mutation(
    tmp_path: Path, original: str, mutated: str
) -> None:
    """An early/stale or duplicate fetch reply from cpu_axi_master must fail p_fetch_reply_owned."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    # Build a depth-16 BMC from prove with only p_fetch_reply_owned
    # active so failures are guaranteed reachable from reset, and check that
    # the unmutated RTL passes the exact same check as a positive control.
    source = (ROOT / CPU_AXI_MASTER).read_text(encoding="utf-8")
    assert source.count(original) == 1, f"{CPU_AXI_MASTER}: mutated text changed"

    def _stage_ownership_bmc(dest: Path, *, mutate: bool) -> Path:
        proof = stage_proof(FABRIC_DRAIN_PROOF, ROOT, dest)
        script = proof.read_text(encoding="utf-8")
        script = script.replace("prove: mode prove", "prove: mode bmc")
        script = script.replace("prove: depth 2", "prove: depth 16")
        checks = (
            "prove: chformal -assert -remove t:$check r:FLAVOR=assert %i c:p_fetch_reply_owned %d\n"
            "prove: select -assert-count 1 t:$check r:FLAVOR=assert %i\n"
        )
        assert script.count("\n[files]") == 1
        proof.write_text(
            script.replace("\n[files]", f"\n{checks}\n[files]"), encoding="utf-8"
        )
        if mutate:
            (dest / CPU_AXI_MASTER).write_text(
                source.replace(original, mutated), encoding="utf-8"
            )
        return proof

    ctrl_proof = _stage_ownership_bmc(tmp_path / "control", mutate=False)
    ctrl = subprocess.run(
        ["sby", "-f", ctrl_proof.name, "prove"],
        cwd=ctrl_proof.parent,
        capture_output=True,
        text=True,
        timeout=MUTATION_TIMEOUT_S,
        check=False,
    )
    assert ctrl.returncode == 0 and "DONE (PASS," in ctrl.stdout + ctrl.stderr, (
        ctrl.stdout + ctrl.stderr
    )

    mut_proof = _stage_ownership_bmc(tmp_path / "mutant", mutate=True)
    mut = subprocess.run(
        ["sby", "-f", mut_proof.name, "prove"],
        cwd=mut_proof.parent,
        capture_output=True,
        text=True,
        timeout=MUTATION_TIMEOUT_S,
        check=False,
    )
    output = mut.stdout + mut.stderr
    assert mut.returncode != 0 and "DONE (FAIL," in output, output
    failed = [line for line in output.splitlines() if "failed assertion" in line]
    assert any("p_fetch_reply_owned" in line for line in failed), output


@pytest.mark.formal
@pytest.mark.parametrize(
    ("original", "mutated", "assertion"),
    (
        pytest.param(
            "      out_tag && !(out_clr_mal && out_drv.malformed),",
            "      1'b0,",
            "p_watched_value_exact",
            id="clear_out_tag",
        ),
        pytest.param(
            "    o_fu_complete.tag = fifo_tag[fifo_rd_ptr];",
            "    o_fu_complete.tag = '0;",
            "p_tag_exact",
            id="zero_rob_tag",
        ),
    ),
)
def test_rvy_cap_unit_pipe_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str
) -> None:
    """The capability-unit pipeline proof reports a lost output tag or wrong ROB owner."""
    expect_failure(
        tmp_path,
        CAP_UNIT_PIPE_PROOF,
        "bmc",
        CAP_UNIT,
        original,
        mutated,
        assertion,
    )
