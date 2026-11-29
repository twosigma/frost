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
