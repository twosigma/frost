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

"""RVY: the vector head's proof must fail when any one of its checks is removed.

Each mutation takes out or weakens one check of vec_head_mmu, or of the
package function it compares with, on ordinary, tile and strided forms. A
mutation of the head that a short trace exposes is checked from reset against
one property alone, so the failure is the unit letting the access out, or
naming the wrong field. The others, which need a second element or field, a
tile or a strided load, a used translation or a change of head, must fail the
induction step at the named property.
"""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 900

ROOT = Path(__file__).resolve().parents[1]
HEAD = Path("hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv")
PKG = Path("hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv")
HEAD_PROOF = ROOT / "formal/vec_head_rvy.sby"
ACCESS_PROOF = ROOT / "formal/rvy_access_equiv.sby"
MASKING_PROOF = ROOT / "formal/pointer_masking.sby"

Text = str | tuple[str, ...]
Mutation = tuple[str, Text, Text, str, bool]

# Mutation name: (task, original text, replacement, property, whether a trace
# from reset shows it). A change in two places gives a tuple of texts and one of
# replacements. Any of the properties named may report the induction step.
HEAD_MUTATIONS: dict[str, Mutation] = {
    # A refused span goes on to commit or translate.
    "span_check": (
        "prove",
        "            if (access_refused) begin\n              // Retry in element order",
        "            if (1'b0) begin\n              // Retry in element order",
        "p_out_range",
        True,
    ),
    # The one-page shortcut alone skips the verdict.
    "span_shortcut": (
        "prove",
        "            if (access_refused) begin\n              // Retry in element order",
        "            if (access_refused && !checked_span_q) begin\n"
        "              // Retry in element order",
        "p_out_range",
        True,
    ),
    # A refused run element goes on to translation or its access.
    "element_check": (
        "prove",
        "              if (access_refused) begin\n`ifdef",
        "              if (1'b0) begin\n`ifdef",
        "p_out_element",
        True,
    ),
    # A refused element is translated.
    "walk_ahead": (
        "prove",
        "              if (access_refused) begin\n`ifdef",
        "              if (access_refused && !translate_q) begin\n`ifdef",
        "p_out_walk",
        True,
    ),
    # A refused element outside cached memory reaches the uncached port.
    "uncached_bypass": (
        "prove",
        "              if (access_refused) begin\n`ifdef",
        "              if (access_refused && bare_cached_ok[0]) begin\n`ifdef",
        "p_out_uncached",
        True,
    ),
    # A reuse table hit stands in for the check.
    "reuse_bypass": (
        "prove",
        (
            "              if (access_refused) begin\n`ifdef",
            "!walk_reissue_q && !reuse_clear && !access_refused;",
        ),
        (
            "              if (access_refused && !(translate_q && reuse_hit[0])) begin\n"
            "`ifdef",
            "!walk_reissue_q && !reuse_clear;",
        ),
        "p_reuse_page0|p_fault_ahead|p_reuse_allowed",
        False,
    ),
    # A refused element's hit counts as a use of the translation.
    "reuse_refused": (
        "prove",
        "!walk_reissue_q && !reuse_clear && !access_refused;",
        "!walk_reissue_q && !reuse_clear;",
        "p_reuse_allowed",
        False,
    ),
    # A refused tile span goes on to commit or translate.
    "tile_span_check": (
        "prove",
        "            if (access_refused) begin\n              // Retry in element order",
        "            if (access_refused && !tile_mode) begin\n"
        "              // Retry in element order",
        "p_inv_span_ok",
        False,
    ),
    # The elements of a tile that started again are not checked.
    "tile_element_check": (
        "prove",
        "              rvy_ok_q <= rvy_range_ok;\n              rvy_group_last_q",
        "              rvy_ok_q <= rvy_range_ok || tile_mode;\n              rvy_group_last_q",
        "p_inv_ok|p_inv_run_verdict",
        False,
    ),
    # A tile's refused element named by its place in the register group.
    "tile_fault_element": (
        "prove",
        "              fault_vstart_q <= first_p0_elem_q;\n`ifdef FROST_RVY",
        "              fault_vstart_q <= tile_mode ? 16'(tile_desc_elem) : first_p0_elem_q;\n"
        "`ifdef FROST_RVY",
        "p_fault_element",
        False,
    ),
    # A tile that starts again by element keeps the verdict of its span.
    "tile_restart_verdict": (
        "prove",
        "`ifdef FROST_RVY\n            rvy_ok_q <= 1'b0;\n`endif\n            state_q <= HM_RUN_SEEK;",
        "            state_q <= HM_RUN_SEEK;",
        "p_tile_restart_clears_rvy_ok",
        False,
    ),
    # A captured span keeps the last address of the instruction before.
    "span_last_address": (
        "prove",
        "            if (!rvy_span_valid_q)\n"
        "              va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);\n",
        "",
        "p_inv_span_last",
        False,
    ),
    # So does a strided load that may become a span.
    "stride_last_address": (
        "prove",
        "            if (STRIDE_SPAN)\n"
        "              va_last_end_q <= riscv_pkg::pm_tval(operand_last_end, pm_mode_q, translate_q);\n",
        "",
        "p_inv_stride_last",
        False,
    ),
    # A strided load's span checked as if its elements were adjacent.
    "stride_span_end": (
        "prove",
        "    assign span_step = span_step_q;",
        "    assign span_step = span_eew_q;",
        "p_inv_span_step|p_inv_stride_last",
        False,
    ),
    # A sector group rides on its first element's verdict.
    "group_check": (
        "prove",
        "              if (!rvy_group_range_ok) sector_candidate_q <= 1'b0;",
        "",
        "p_out_group_element",
        True,
    ),
    # A segment is checked by its first byte only.
    "segment_check": (
        "prove",
        "rvy_span_q, va_first_q, va_last_end_q, translate_q\n",
        "rvy_span_q, va_first_q, va_first_q, translate_q\n",
        "p_out_range",
        True,
    ),
    # A store is checked for R.
    "permission": (
        "prove",
        "riscv_pkg::yspan_decode(rvy_authority, is_store_q);",
        "riscv_pkg::yspan_decode(rvy_authority, 1'b0);",
        "p_out_range",
        True,
    ),
    # The verdict of the element before stands while the next is addressed.
    "stale_verdict": (
        "prove",
        "`ifdef FROST_RVY\n              rvy_ok_q <= 1'b0;\n`endif\n              va_first_q <= run_va_d;",
        "              va_first_q <= run_va_d;",
        "p_inv_not_ok",
        False,
    ),
    # The search for a segment's refused field stops at its first field.
    "field_search": (
        "prove",
        "              if (!rvy_field_ok_q || (field_q == nf_q)) begin",
        "              if (1'b1) begin",
        "p_fault_refused",
        False,
    ),
    # Integer Pointer Mode authorised by rs1.
    "ddc_select": (
        "hybrid_prove",
        "i_rvy_int_mode ? i_rvy_ddc_acc : riscv_pkg::yaccess_decode(rvy_rs1_q);",
        "riscv_pkg::yaccess_decode(rvy_rs1_q);",
        "p_out_range",
        True,
    ),
    # A segment across the end of the masked address space taken for one range.
    "masked_wrap": (
        "hybrid_prove",
        "riscv_pkg::yspan_pm_ok(\n"
        "      rvy_span_q, va_first_q, va_last_end_q, translate_q, pm_mode_q\n",
        "riscv_pkg::yspan_ok(\n"
        "      rvy_span_q, va_first_q, va_last_end_q, translate_q\n",
        "p_inv_ok|p_inv_run_verdict|p_inv_field_ok",
        False,
    ),
    # A segment's next field stepped to without masking its address.
    "masked_field": (
        "hybrid_prove",
        "va_first_q <= riscv_pkg::pm_tval(va_last_end_q + XLEN'(1), pm_mode_q, translate_q);",
        "va_first_q <= va_last_end_q + XLEN'(1);",
        "p_inv_field",
        False,
    ),
    # A segment with no refused field reported as refused.
    "masked_cause": (
        "hybrid_prove",
        "                if (rvy_field_ok_q) begin\n",
        "                if (1'b0) begin\n",
        "p_fault_refused|p_fault_wrap",
        False,
    ),
    # An element's address checked and used without masking.
    "masked_element": (
        "hybrid_prove",
        "assign run_va_d = riscv_pkg::pm_tval(run_addr_q, pm_mode_q, translate_q);",
        "assign run_va_d = run_addr_q;",
        "p_inv_run_first|p_fault_wrap",
        False,
    ),
    # A segment's field search goes on under another instruction's head.
    "mismatch_hold": (
        "run_hold_prove",
        "          HM_RVY_FIELD_ADDR: begin\n            if (!midrun_mismatch_hold) begin",
        "          HM_RVY_FIELD_ADDR: begin\n            if (1'b1) begin",
        "p_midrun_mismatch_holds_state",
        False,
    ),
}

ACCESS_MUTATIONS: dict[str, Mutation] = {
    # The byte at the top allowed.
    "top": (
        "span_range_bmc",
        "({1'b0, last} < s.top) && !wraps;",
        "({1'b0, last} <= s.top) && !wraps;",
        "p_span_range",
        True,
    ),
    # A range that wraps past the top of the address space allowed.
    "wrap": (
        "span_range_bmc",
        "({1'b0, last} < s.top) && !wraps;",
        "({1'b0, last} < s.top);",
        "p_span_range",
        True,
    ),
    # A range that ends past the last valid address allowed.
    "canonical": (
        "span_range_bmc",
        "valid = sv39_va_canonical(first) && sv39_va_canonical(last);",
        "valid = sv39_va_canonical(first);",
        "p_span_range",
        True,
    ),
}


MASKING_MUTATIONS: dict[str, Mutation] = {
    # The scalar check given the sign-extended address without translation.
    "issue_address": (
        "hybrid_bmc",
        "clear7 = !translation_active && mode[1];",
        "clear7 = 1'b0;",
        "p_ddc_",
        True,
    ),
    # A scalar access past the end of the masked address space allowed.
    "issue_wrap": (
        "hybrid_bmc",
        ") && (c.infinite || !wraps);",
        ");",
        "p_ddc_range",
        True,
    ),
    # A vector range past the end of the masked address space allowed.
    "span_wrap": (
        "hybrid_bmc",
        "(s.infinite || !pm_bare_wraps(first, last, translation_active, mode));",
        "1'b1;",
        "p_span_bytes",
        True,
    ),
}


def expect_failure(
    tmp_path: Path,
    proof_file: Path,
    source_file: Path,
    mutation: Mutation,
) -> None:
    """Run one task on a staged copy with one check changed."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    task, original, mutated, name, from_reset = mutation
    proof = stage_proof(proof_file, ROOT, tmp_path)
    source = tmp_path / source_file
    text = source.read_text(encoding="utf-8")
    originals = (original,) if isinstance(original, str) else original
    replacements = (mutated,) if isinstance(mutated, str) else mutated
    for old, new in zip(originals, replacements, strict=True):
        assert text.count(old) == 1, f"{source_file}: mutated text changed"
        text = text.replace(old, new)
    source.write_text(text, encoding="utf-8")
    script = proof.read_text(encoding="utf-8")
    if from_reset and f"{task}: mode prove\n" in script:
        # A bounded check of the named property alone, its assumptions kept.
        script = script.replace(f"{task}: mode prove\n", f"{task}: mode bmc\n")
        script = script.replace(f"{task}: depth 2\n", f"{task}: depth 24\n")
        counts = [
            line
            for line in script.splitlines(keepends=True)
            if line.startswith(f"{task}: select -assert-count")
        ]
        assert len(counts) == 2
        keep = (
            f"{task}: delete t:$check r:FLAVOR=assert %i n:{name} %d\n"
            f"{task}: select -assert-count 1 t:$check r:FLAVOR=assert %i\n"
            f"{task}: select -assert-min 1 t:$check r:FLAVOR=assume %i\n"
        )
        script = script.replace("".join(counts), keep)
    proof.write_text(script, encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    verdict = "DONE (FAIL," if from_reset else "DONE (UNKNOWN,"
    assert result.returncode != 0 and verdict in output, output
    failed = [line for line in output.splitlines() if "failed assertion" in line]
    names = name.split("|")
    assert any(name in line for name in names for line in failed), output


@pytest.mark.formal
@pytest.mark.parametrize("mutation", sorted(HEAD_MUTATIONS))
def test_vec_head_rvy_proof_rejects_mutation(tmp_path: Path, mutation: str) -> None:
    """The head's proof reports each missing check."""
    expect_failure(tmp_path, HEAD_PROOF, HEAD, HEAD_MUTATIONS[mutation])


@pytest.mark.formal
@pytest.mark.parametrize("mutation", sorted(ACCESS_MUTATIONS))
def test_vec_span_proof_rejects_mutation(tmp_path: Path, mutation: str) -> None:
    """The proof of the range check reports a weakened comparison."""
    expect_failure(tmp_path, ACCESS_PROOF, PKG, ACCESS_MUTATIONS[mutation])


@pytest.mark.formal
@pytest.mark.parametrize("mutation", sorted(MASKING_MUTATIONS))
def test_masking_rvy_proof_rejects_mutation(tmp_path: Path, mutation: str) -> None:
    """The masking proof reports a check of another address or past the end."""
    expect_failure(tmp_path, MASKING_PROOF, PKG, MASKING_MUTATIONS[mutation])
