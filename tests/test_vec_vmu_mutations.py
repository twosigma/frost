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

"""Negative witnesses for the memory unit's context ordering, completion and posting."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest

import formal_process
import sby_config

MUTATION_TIMEOUT_S = 600

ROOT = Path(__file__).resolve().parents[1]

# Each planted bug, the text it replaces in vec_vmu.sv and the safety
# properties of which one must fail.
MUTATIONS = {
    # A later load may share the destination group of a live load.
    "register_order": (
        "((Fwd && cmd_fwd_q) ? serial_load_mask : o_load_mask)",
        "((Fwd && cmd_fwd_q) ? serial_load_mask : 32'd0)",
        ("p_loads_disjoint",),
    ),
    # Both contexts may complete on one edge, losing one completion.
    "completion": (
        "assign ctx_enter_done[1] = ctx_can_retire[1] && !ctx_can_retire[0];",
        "assign ctx_enter_done[1] = ctx_can_retire[1];",
        # The lost command leaves the unit idle with a stale busy or mask output.
        ("p_idle_empty", "p_store_busy", "p_load_mask"),
    ),
    # A command may complete once its requests are issued, before their
    # responses arrive.
    "early_completion": (
        "ctx_can_retire[c] = ctx_live_q[c] && !ctx_issuing_q[c] && !ctx_slot_busy[c] &&",
        "ctx_can_retire[c] = ctx_live_q[c] && !ctx_issuing_q[c] &&",
        ("p_done_drained",),
    ),
    # A later load may read a sector a posted store has not finished writing.
    "memory_raw": (
        "(ctx_store_q[c] || i_is_store)",
        "i_is_store",
        ("p_after_older_store",),
    ),
    # A later store may write a sector an older load has not finished reading.
    "memory_war": (
        "(ctx_store_q[c] || i_is_store)",
        "ctx_store_q[c]",
        ("p_store_after_older_load",),
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_vec_vmu_context_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Every context-ordering mutation must fail one of its named properties with a trace."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = sby_config.stage_proof(ROOT / "formal/vec_vmu_ctx.sby", ROOT, tmp_path)
    # The bit-level engine finds each bug within the task's bound and writes
    # its trace through the SMT witness conversion.
    assert sby_config.source(proof).task("ctx_bmc").engines == [["abc", "bmc3"]]
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv"
    text = source.read_text(encoding="utf-8")
    old, new, properties = MUTATIONS[bug]
    assert text.count(old) == 1, bug
    source.write_text(text.replace(old, new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "ctx_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    assert "DONE (FAIL," in output and any(p in output for p in properties), output
    assert list(proof.parent.glob("vec_vmu_ctx_ctx_bmc/engine_*/trace*.vcd")), output
