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

"""Planted bugs for the vector head's mid-run head-mismatch hold.

Each mutation removes one guard of the hold. The run-hold transition
contract, checked from an unrestricted state, must fail a named safety
property and produce a witness.
"""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 60

ROOT = Path(__file__).resolve().parents[1]
RTL = "hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv"

# Mutation name: (RTL text, replacement, properties that may report the failure).
MUTATIONS = {
    # A started run advances out of HM_RUN_LAUNCH without its head, so no
    # descriptor exists for the VMU completion it then waits for.
    "launch_advance": (
        "          HM_RUN_LAUNCH: begin\n            if (!head_matches_q) begin\n",
        "          HM_RUN_LAUNCH: begin\n"
        "            if (!head_matches_q && !run_started_q) begin\n",
        ("p_midrun_mismatch_holds_state",),
    ),
    # Preparation cancellation would abandon a started run to HM_IDLE.
    "prepare_cancel": (
        "assign prepare_cancel = preparing_q && !run_started_q &&",
        "assign prepare_cancel = preparing_q &&",
        (
            "p_midrun_mismatch_never_idle",
            "p_midrun_mismatch_keeps_started",
            "p_midrun_mismatch_holds_state",
            "p_midrun_mismatch_holds_ctrl",
            "p_midrun_mismatch_seek_stable",
            "p_midrun_mismatch_idx_cap_preserves",
            "p_midrun_walk_wait_p0_resp",
            "p_midrun_walk_wait_p1_resp",
            "p_midrun_vmu_wait_resp",
            "p_midrun_unc_wait_resp",
            "p_midrun_unc_wb_resp",
            "p_midrun_cdb_ok_hold_or_ack",
            "p_midrun_cdb_fault_hold_or_ack",
            "p_midrun_wait_retire_hold_or_commit",
            "p_midrun_wait_trap_hold",
        ),
    ),
    # Parking in HM_PREPARED would move a started run out of its hold state
    # and out of the run-path states the inductive invariant allows.
    "prepare_park": (
        "assign prepare_hold = preparing_q && !run_started_q && !(i_vec_idle || span_go) &&",
        "assign prepare_hold = preparing_q && !(i_vec_idle || span_go) &&",
        ("p_midrun_mismatch_holds_state", "p_run_inv_inductive"),
    ),
    # A held HM_RUN_IDX_CAP must keep the index word it captured on entry.
    "index_recapture": (
        "if ((state_q == HM_RUN_IDX_CAP) && !idx_vrf_cap_q) idx_vrf_q <= i_vrf_read_data;",
        "if (state_q == HM_RUN_IDX_CAP) idx_vrf_q <= i_vrf_read_data;",
        ("p_midrun_mismatch_idx_cap_preserves",),
    ),
    # A held uncached store must not read its data register.
    "store_read": (
        "assign read_store_vrf_now = !cancel_outputs && !midrun_mismatch_hold &&",
        "assign read_store_vrf_now = !cancel_outputs &&",
        ("p_mismatch_no_new_access",),
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("mutation", sorted(MUTATIONS))
def test_vec_head_mmu_run_hold_rejects_mutation(tmp_path: Path, mutation: str) -> None:
    """A missing hold guard violates the unrestricted transition contract."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_head_mmu.sby", ROOT, tmp_path)
    script = proof.read_text(encoding="utf-8")
    assert script.count("run_hold_prove: mode prove") == 1
    proof.write_text(
        script.replace(
            "run_hold_prove: mode prove", "run_hold_prove: mode bmc"
        ).replace("run_hold_prove: depth 2", "run_hold_prove: depth 3"),
        encoding="utf-8",
    )
    old, new, properties = MUTATIONS[mutation]
    source = tmp_path / RTL
    text = source.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    source.write_text(text.replace(old, new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "run_hold_prove"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    assert any(name in output for name in properties), output
    assert list(proof.parent.glob("vec_head_mmu_run_hold_prove/engine_*/trace*.vcd")), (
        output
    )
