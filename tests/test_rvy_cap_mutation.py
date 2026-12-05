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


def expect_failure(
    tmp_path: Path,
    proof_file: Path,
    task: str,
    source_file: Path,
    original: str,
    mutated: str,
    assertion: str,
) -> None:
    """Run one task on a staged copy with one expression changed."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    source = (ROOT / source_file).read_text(encoding="utf-8")
    assert source.count(original) == 1, f"{source_file}: mutated text changed"

    proof = stage_proof(proof_file, ROOT, tmp_path)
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
            "(meta[42:28] != '0) || meta[YMetaP];",
            "(meta[42:28] != '0);",
            "p_malformed",
        ),
    ),
)
def test_bounds_proof_rejects_mutation(
    tmp_path: Path, original: str, mutated: str, assertion: str
) -> None:
    """The bounds proof reports a changed decode or integrity check."""
    expect_failure(tmp_path, BOUNDS_PROOF, "bmc", PKG, original, mutated, assertion)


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
            "e_f = e + 6'd1;",
            "e_f = e;",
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
            "      (XLEN'(riscv_pkg::RVY) << riscv_pkg::EnvcfgYBit);",
            "(XLEN'(senvcfg_fiom) << riscv_pkg::EnvcfgFiomBit);",
            "p_rvy_envcfg_y",
        ),
        # Pointer masking offered to an RVY build.
        (
            PKG,
            "localparam bit SsnpmPmlen7  = (`FROST_RVY_ON == 0) &&",
            "localparam bit SsnpmPmlen7  = (`FROST_RVY_ON == 1) &&",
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
