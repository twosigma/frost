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

"""Negative witnesses for head preparation ownership and publication guards."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 300

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.formal
@pytest.mark.parametrize("bug", ["store_walk", "prepared_fault", "epoch", "admission"])
def test_preparation_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Every guard mutation must produce a named safety failure and a trace."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_head_prepare.sby", ROOT, tmp_path)
    script = proof.read_text(encoding="utf-8")
    script = script.replace("prepare_bmc: depth 40", "prepare_bmc: depth 25")
    script, replaced = re.subn(
        r"^prepare_bmc: timeout \d+$",
        "prepare_bmc: timeout 300",
        script,
        flags=re.MULTILINE,
    )
    assert replaced == 1
    # SMT produces a hierarchical counterexample directly for the mutation.
    script = script.replace("prepare_bmc: abc bmc3", "prepare_bmc: smtbmc boolector")
    proof.write_text(script, encoding="utf-8")
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv"
    text = source.read_text(encoding="utf-8")
    changes = {
        "store_walk": (
            "else walk_safe_q <= i_sq_committed_empty && !i_older_vec_store_busy;",
            "else walk_safe_q <= i_sq_committed_empty;",
            "p_walk_after_stores",
        ),
        # Parking a fault arm must leave its fault flag low.
        "prepared_fault": (
            "HM_FAULT_ARM: begin\n            if (tile_span_ok) begin\n"
            "              state_q <= HM_TILE_RESTART;\n"
            "            end else if (prepare_hold) begin\n"
            "              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;\n"
            "              state_q         <= HM_PREPARED;\n"
            "              shield_q        <= 1'b0;\n"
            "              fault_pending_q <= 1'b0;",
            "HM_FAULT_ARM: begin\n            if (tile_span_ok) begin\n"
            "              state_q <= HM_TILE_RESTART;\n"
            "            end else if (prepare_hold) begin\n"
            "              if (state_q != HM_PREPARED) prepared_resume_q <= state_q;\n"
            "              state_q         <= HM_PREPARED;\n"
            "              shield_q        <= 1'b0;\n"
            "              fault_pending_q <= 1'b1;",
            "p_prepared_fault_private",
        ),
        # Draining before reuse also prevents stale replies. Corrupt equality
        # to reject a fresh owned reply; the progress assertion is a bounded
        # next-state safety check, without a fairness assumption.
        "epoch": (
            "walk_owner_usable_q &&\n"
            "                           (walk_epoch_q == prepare_epoch_q) &&",
            "walk_owner_usable_q &&\n"
            "                           (walk_epoch_q != prepare_epoch_q) &&",
            "p_fresh_reply_consumed",
        ),
        # Admission must release only a fault-free cached span.
        "admission": (
            "assign span_go = i_span_admit && (service_state == HM_COMMIT_ARM) && !zero_active_q && !run_q;",
            "assign span_go = i_span_admit;",
            "p_execution_after_drain",
        ),
    }
    old, new, property_name = changes[bug]
    assert text.count(old) == 1, bug
    source.write_text(text.replace(old, new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "prepare_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    assert "DONE (FAIL," in output and property_name in output, output
    assert list(proof.parent.glob("vec_head_prepare_*/engine_*/trace*.vcd")), output
