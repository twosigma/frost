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

"""Planted bugs for the vector head's translation reuse.

Each bug must fail a named safety property with a trace: a table that
ignores invalidation, a page-1 hit read through the entry it was looked up in
(which the page-0 fill may have replaced) instead of its copy, and a page-1
hit taken before the canonicality check, and a stale verdict retained across
a held run after invalidation.
"""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
RTL = "hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv"
MUTATION_TIMEOUT_S = 360
TIMEOUT_S = MUTATION_TIMEOUT_S

# bug: (task, RTL text, replacement, SBY edits, property that must fail)
BUGS = {
    "stale_hold": (
        "reuse_rules_prove",
        "end else if (i_tlb_invalidate && translate_q && run_q &&",
        "end else if (i_tlb_invalidate && !midrun_mismatch_hold && translate_q && run_q &&",
        {
            "reuse_rules_prove: mode prove": "reuse_rules_prove: mode bmc",
            "reuse_rules_prove: depth 2": "reuse_rules_prove: depth 3",
        },
        "p_stale_mark",
    ),
    "invalidation_ignored": (
        "reuse_rules_prove",
        "(reuse_clear),",
        "(reuse_clear && !i_tlb_invalidate),",
        # The same rules from arbitrary state, as a bounded search for a trace.
        {
            "reuse_rules_prove: mode prove": "reuse_rules_prove: mode bmc",
            "reuse_rules_prove: depth 2": "reuse_rules_prove: depth 3",
        },
        "p_inval_drops",
    ),
    "page1_slot_reference": (
        "reuse_evict_bmc",
        "= res_data_q[1][DataBits-1:2];",
        # Page 1 of the third element held a copy from slot zero.
        # Read the slot again after page 0 of that element replaces it.
        "= ent_data_q[0][DataBits-1:2];",
        # c_reuse_evicted_copy first reaches the third launch at step 45.
        # Keep the reset and the full command history, but ask the solver
        # for the bad frame starting there. The unmodified proof checks
        # every step.
        {
            "reuse_evict_bmc: depth 58": "reuse_evict_bmc: depth 58\n"
            "reuse_evict_bmc: skip 45",
        },
        "p_reuse_frames",
    ),
    "noncanonical_page1_hit": (
        "reuse_rules_prove",
        "              end else if (!va_canonical[1]) begin\n"
        "                fault_cause_q <= page_fault_cause;",
        "              end else if (!va_canonical[1] && !reuse_take1) begin\n"
        "                fault_cause_q <= page_fault_cause;",
        {
            "reuse_rules_prove: mode prove": "reuse_rules_prove: mode bmc",
            "reuse_rules_prove: depth 2": "reuse_rules_prove: depth 3",
        },
        "p_take1_checked",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(BUGS))
def test_reuse_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Every planted reuse bug must produce a named safety failure and a trace."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    task, old, new, sby_edits, property_name = BUGS[bug]
    proof = stage_proof(ROOT / "formal/vec_head_mmu.sby", ROOT, tmp_path)
    script = proof.read_text(encoding="utf-8")
    for before, after in sby_edits.items():
        assert script.count(before) == 1, before
        script = script.replace(before, after)
    proof.write_text(script, encoding="utf-8")
    source = tmp_path / RTL
    text = source.read_text(encoding="utf-8")
    assert text.count(old) == 1, bug
    source.write_text(text.replace(old, new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    assert property_name in output, output
    assert list(proof.parent.glob(f"vec_head_mmu_{task}/engine_*/trace*.vcd")), output
