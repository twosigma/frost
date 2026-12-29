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

"""Check that predictor proofs report a counterexample when candidate RTL changes."""

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 180


@dataclass(frozen=True)
class Mutation:
    """One edit to a proof input and the assertions that can observe it."""

    proof: str
    source: str
    original: str
    changed: str
    assertions: tuple[str, ...]
    task: str = "bmc"


MUTATIONS = {
    "fetch_slot2_branch": Mutation(
        "predictor_fetch_contract",
        "if_stage.sv",
        "(s2_instr[6:0] == riscv_pkg::OPC_BRANCH) && (s2_instr[14:13] != 2'b01);",
        "!((s2_instr[6:0] == riscv_pkg::OPC_BRANCH) && (s2_instr[14:13] != 2'b01));",
        ("p_s2_branch",),
    ),
    "direction_index": Mutation(
        "tage_predictor_twin",
        "tage_predictor.sv",
        "? i_lookup_fold_index[t] :",
        "? (i_lookup_fold_index[t] ^ 1'b1) :",
        ("p_read_addresses",),
    ),
    "indirect_correct": Mutation(
        "ittage_predictor_twin",
        "ittage_predictor.sv",
        # Target correctness now selects the owned provider's read-stage update.
        "if (read_provider[t]) begin\n"
        "        if (read_owned[t]) begin\n"
        "          if (read_correct[t]) begin",
        "if (read_provider[t]) begin\n"
        "        if (read_owned[t]) begin\n"
        "          if (!read_correct[t]) begin",
        ("p_write_data",),
    ),
    "backing_redirect": Mutation(
        "backing_btb_twin",
        "backing_btb.sv",
        # The window-hit clear has the same guard; mutate only held-read validity.
        "if (i_reset || sweep_active || i_redirect) begin\n      held_valid_q <= 1'b0;",
        "if (i_reset || sweep_active) begin\n      held_valid_q <= 1'b0;",
        ("p_held_select", "p_registers"),
    ),
    "backing_clear_operand": Mutation(
        "btb_invalidate_hold",
        "if_stage.sv",
        "assign backing_btb_clear = i_pipeline_ctrl.reset || btb_invalidate_active;",
        "assign backing_btb_clear = i_pipeline_ctrl.reset;",
        ("p_if_backing_clear_follows_invalidate",),
        task="prove",
    ),
    # i_reset also starts a clear while the table is training or clearing. These
    # two keep state across it that a clear from an idle table would not show.
    "backing_restart_b_valid": Mutation(
        "backing_btb_twin",
        "backing_btb.sv",
        "b_valid      <= a_valid && !i_reset;",
        "b_valid      <= a_valid;",
        ("p_registers",),
    ),
    "backing_restart_image_index": Mutation(
        "backing_btb_twin",
        "backing_btb.sv",
        "image_write_idx_q[1] <= '1;",
        "image_write_idx_q[1] <= image_write_idx_q[1];",
        ("p_registers",),
    ),
    "direction_history": Mutation(
        "pd_history_twin",
        "tage_history.sv",
        "base_fold, dir_base_hist[HistLen-1], dir_event_bit, HistLen",
        "base_fold, dir_base_hist[HistLen-1], dir_event_bit ^ (t == 0), HistLen",
        ("p_lookup_dir_fold",),
    ),
    "pd_indirect_class": Mutation(
        "pd_history_twin",
        "pd_stage.sv",
        "pd_itt_eligible_raw_r <= pd_itt_eligible_raw_next;",
        "pd_itt_eligible_raw_r <= pd_itt_eligible_raw_next ^ 2'b01;",
        (
            "p_pd_redirect",
            "p_pd_redirect_slot2",
            "p_pd_redirect_taken",
            "p_pd_redirect_target",
            "p_write_data",
        ),
    ),
    "halfword_precompute": Mutation(
        "if_slot2_precompute",
        "if_stage.sv",
        # Slot 2 must use its own halfword's match, not the lower halfword's.
        "s2_tage_pv_p2[1][s2_tage_half_p2] :\n      s2_tage_pv_p2[0][s2_tage_half_p2];",
        "s2_tage_pv_p2[1][0] :\n      s2_tage_pv_p2[0][0];",
        ("f_if_slot2_tage_valid_exact",),
        task="if_slot2_halfword_bmc",
    ),
    "halfword_miss_tag": Mutation(
        "if_slot2_precompute",
        "if_stage.sv",
        # A table that missed also needs the halfword's key, for allocation.
        "result.tag[t] = word.tag[t] ^ riscv_pkg::TageTagBits'(half);",
        "result.tag[t] = word.tag[t] ^\n"
        "          riscv_pkg::TageTagBits'(half && word.hit[half][t]);",
        ("f_if_slot1_tage_lookup_exact", "f_if_slot2_tage_lookup_exact"),
        task="if_slot2_halfword_bmc",
    ),
    "halfword_double_key": Mutation(
        "if_slot2_precompute",
        "if_stage.sv",
        # A key applied twice cancels and leaves the lower halfword's tag.
        "result.tag[t] = word.tag[t] ^ riscv_pkg::TageTagBits'(half);",
        "result.tag[t] = word.tag[t] ^ riscv_pkg::TageTagBits'(half) ^\n"
        "          riscv_pkg::TageTagBits'(half);",
        ("f_if_slot1_tage_lookup_exact", "f_if_slot2_tage_lookup_exact"),
        task="if_slot2_halfword_bmc",
    ),
    "pd_slot2_rs1_swap": Mutation(
        "pd_backing_redirect",
        "pd_stage.sv",
        # Exchange rs1[4] and rs1[3] after IF supplies the split fields.
        "i_from_if_to_pd_2.rs1_rest_predecoded[2:1],",
        "{i_from_if_to_pd_2.rs1_rest_predecoded[1], i_from_if_to_pd_2.rs1_rest_predecoded[2]},",
        ("p_slot2_early_rs1_matches_instruction",),
    ),
    "pd_slot2_rs2_swap": Mutation(
        "pd_backing_redirect",
        "pd_stage.sv",
        # Exchange rs2[4] and rs2[3], preserving the hot bits.
        "assign source_reg_2_2 = i_from_if_to_pd_2.bits24_20_predecoded;",
        "assign source_reg_2_2 = {i_from_if_to_pd_2.bits24_20_predecoded[3], "
        "i_from_if_to_pd_2.bits24_20_predecoded[4], i_from_if_to_pd_2.bits24_20_predecoded[2:0]};",
        ("p_slot2_early_rs2_matches_instruction",),
    ),
    "pd_cold_return_refresh": Mutation(
        "pd_backing_redirect",
        "pd_stage.sv",
        # A cold return refreshes a backing entry that it does not have.
        "o_pd_backing_refresh = pd_backing_redirect_r || pd_backing_redirect_2_r;",
        "o_pd_backing_refresh = pd_bc_redirect_r || pd_bc_redirect_2_r;",
        ("p_pd_cold_owner_refreshes_no_entry",),
        task="prove_cold_return",
    ),
    "pd_cold_return_unmasked": Mutation(
        "pd_backing_redirect",
        "pd_stage.sv",
        # A cold return redirects while jump predictions are disabled.
        "pd_cold_ok_r             <= i_jump_predict_ok && pd_ras_valid;",
        "pd_cold_ok_r             <= pd_ras_valid;",
        ("p_pd_cold_request_is_permitted",),
        task="prove_cold_return",
    ),
    "pd_cold_return_kept_by_flush": Mutation(
        "pd_backing_redirect",
        "pd_stage.sv",
        # The permission follows the packet, which a flush during a stall keeps.
        "pd_itt_hit_r             <= 2'b00;\n"
        "      pd_cold_ok_r             <= 1'b0;\n"
        "    end else if (!i_pipeline_ctrl.stall) begin",
        "pd_itt_hit_r             <= 2'b00;\n"
        "      if (!i_pipeline_ctrl.stall) pd_cold_ok_r <= i_jump_predict_ok && pd_ras_valid;\n"
        "    end else if (!i_pipeline_ctrl.stall) begin",
        ("p_pd_cold_request_is_permitted",),
        task="prove_cold_return",
    ),
    "pd_cold_return_over_backing_hit": Mutation(
        "pd_backing_redirect",
        "pd_stage.sv",
        # A backing entry of the other size does not block a slot-1 cold return.
        "!o_from_pd_to_id.btb_predicted_taken && !pd_backing_hit_r[0];",
        "!o_from_pd_to_id.btb_predicted_taken;",
        ("p_pd_cold_request_has_no_backing_hit",),
        task="prove_cold_return",
    ),
    "slot2_bimodal_gate": Mutation(
        "pd_history_twin",
        "pd_stage.sv",
        # The default build must ignore slot 2's bimodal bit.
        "assign pd_dir_taken_2_raw_next = i_from_if_to_pd_2.tage_valid ?\n"
        "      i_from_if_to_pd_2.tage_taken : "
        "(SLOT2_BIMODAL && i_from_if_to_pd_2.bp_dir_taken);",
        "assign pd_dir_taken_2_raw_next = i_from_if_to_pd_2.tage_valid ?\n"
        "      i_from_if_to_pd_2.tage_taken : i_from_if_to_pd_2.bp_dir_taken;",
        (
            "p_pd_redirect",
            "p_pd_redirect_slot2",
            "p_pd_redirect_taken",
            "p_pd_redirect_target",
        ),
    ),
    "slot2_bimodal_veto": Mutation(
        "pd_id_slot2_redirect",
        "pd_stage.sv",
        # A tagged not-taken prediction must beat the bimodal bit.
        "assign pd_dir_taken_2_raw_next = i_from_if_to_pd_2.tage_valid ?\n"
        "      i_from_if_to_pd_2.tage_taken : "
        "(SLOT2_BIMODAL && i_from_if_to_pd_2.bp_dir_taken);",
        "assign pd_dir_taken_2_raw_next = i_from_if_to_pd_2.tage_taken ||\n"
        "      (SLOT2_BIMODAL && i_from_if_to_pd_2.bp_dir_taken);",
        ("p_formal_slot2_bimodal_sets_raw_taken",),
        task="pd_id_slot2_bimodal_bmc",
    ),
    "slot2_bimodal_select": Mutation(
        "if_slot2_precompute",
        "if_stage.sv",
        # Slot 2's bit comes from the halfword after slot 1, not from a fixed one.
        "(s1_comp ? view1.bp_dir_taken : view2.bp_dir_taken);",
        "(s1_comp ? view2.bp_dir_taken : view1.bp_dir_taken);",
        ("f_if_slot2_bimodal_exact",),
        task="if_slot2_bimodal_bmc",
    ),
}


_ENGINE_ASSERT_RE = re.compile(
    r"(?:^|\]\s+)engine_\d+(?:\.\w+)?:\s+##\s+[0-9:]+\s+"
    r"Assert failed in ([^:]+): (\S+)(?: \((\S+)\))?"
    r"(?:\s+\(step \d+\))?(?:\s+\[failed before\])?\s*$"
)
_SUMMARY_ASSERT_RE = re.compile(r"(?:^|\]\s+)summary:\s+failed assertion (\S+) at \S+")


def _failed_assertions(output: str) -> set[str]:
    """Return full hierarchical names of failed assertions from an SBY log."""
    failed: set[str] = set()
    for line in output.splitlines():
        if match := _ENGINE_ASSERT_RE.search(line):
            path = match.group(1).strip()
            cell = (match.group(3) or match.group(2)).lstrip("\\")
            failed.add(f"{path}.{cell}")
        elif match := _SUMMARY_ASSERT_RE.search(line):
            failed.add(match.group(1))
    return failed


def test_failed_assertions_reads_complete_engine_names() -> None:
    """Engine lines capture assertions past SBY's five-name summary without truncation."""
    truncated_log = "\n".join(
        [
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_1",
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_2",
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_3",
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_4",
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_5",
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_pd_redirect_slot2",
            "SBY 18:39:41 [/work] engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_pd_redirect_target",
            "SBY 18:39:42 [/work] summary:   failed assertion pd_history_twin.p_1 at pd_history_twin.sv:1 step 3",
            "SBY 18:39:42 [/work] summary:   and 2 further assertions",
        ]
    )
    leaves = {name.rsplit(".", 1)[-1] for name in _failed_assertions(truncated_log)}
    assert {"p_pd_redirect_slot2", "p_pd_redirect_target"} <= leaves

    # Complete-token matching rejects dollar/indexed suffixes and non-engine text.
    similar_log = "\n".join(
        [
            "engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_pd_redirect$other",
            "engine_0: ##   0:00:06  Assert failed in pd_history_twin: p_pd_redirect[1]",
            "INFO: Assert failed in pd_history_twin: p_pd_redirect",
        ]
    )
    similar_leaves = {
        name.rsplit(".", 1)[-1] for name in _failed_assertions(similar_log)
    }
    assert "p_pd_redirect" not in similar_leaves
    assert similar_leaves == {"p_pd_redirect$other", "p_pd_redirect[1]"}

    # Qualified submodule paths, parenthesized cell names, step/repeat suffixes, and summary fallback.
    qualified_log = "\n".join(
        [
            "SBY 00:00:01 [/w] engine_0.basecase: ##   0:00:01  Assert failed in top.sub: sub.sv:10.1-10.20 (p_inner) (step 2)",
            "SBY 00:00:01 [/w] engine_0.induction: ##   0:00:02  Assert failed in top: sub.p_flat [failed before]",
            "SBY 00:00:02 [/w] summary:   failed assertion top.p_summary_only at top.sv:5 step 0",
        ]
    )
    assert _failed_assertions(qualified_log) == {
        "top.sub.p_inner",
        "top.sub.p_flat",
        "top.p_summary_only",
    }
    assert _failed_assertions("") == set()


@pytest.mark.formal
@pytest.mark.parametrize("case", MUTATIONS)
def test_predictor_rejects_difference(tmp_path: Path, case: str) -> None:
    """The registered proof must produce a trace at an affected assertion."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")

    mutation = MUTATIONS[case]
    proof = stage_proof(ROOT / "formal" / f"{mutation.proof}.sby", ROOT, tmp_path)
    (candidate,) = (tmp_path / "hw").rglob(mutation.source)
    source = candidate.read_text(encoding="utf-8")
    assert source.count(mutation.original) == 1, candidate
    candidate.write_text(
        source.replace(mutation.original, mutation.changed), encoding="utf-8"
    )

    run = tmp_path / "counterexample"
    logfile = tmp_path / "sby.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", "-d", str(run), proof.name, mutation.task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    output = logfile.read_text(encoding="utf-8")
    tail = "\n".join(output.splitlines()[-60:])
    assert result.returncode == 2 and "DONE (FAIL, rc=2)" in tail, tail
    failed_leaves = {name.rsplit(".", 1)[-1] for name in _failed_assertions(output)}
    assert failed_leaves & set(mutation.assertions), tail
    assert (run / "engine_0/trace.yw").stat().st_size > 0
