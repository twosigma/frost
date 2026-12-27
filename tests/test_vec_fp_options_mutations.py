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

"""Planted bugs in FP port sharing and read-ahead must fail a named check."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess
from typing import NamedTuple

import pytest

from sby_config import stage_proof

MUTATION_TIMEOUT_S = 180

ROOT = Path(__file__).resolve().parents[1]
VECTOR = Path("hw/rtl/cpu_and_mem/cpu/vector")


class PlantedBug(NamedTuple):
    """One RTL edit, the proof and depth that find it, and the check that fails."""

    proof: str
    module: str
    original: str
    planted: str
    depth: int
    check: str


MUTATIONS = {
    # The integer class ignores the funct3 bit that marks an FP instruction.
    "class_overlap": PlantedBug(
        "vec_fp_exclusive",
        "vec_unit",
        "is_extra = riscv_pkg::vector_int_exec_ok(insn);",
        "is_extra = riscv_pkg::vector_int_exec_ok(insn & ~32'h1000);",
        4,
        "p_class",
    ),
    # An FP instruction that joined a dot reads ahead.
    "ahead_beside_dot": PlantedBug(
        "vec_fp_exclusive",
        "vec_fp_exec",
        "assign roll_eligible = Rolling && !dot_pair_q && rows_fit",
        "assign roll_eligible = Rolling && rows_fit",
        12,
        "p_roll_unpaired",
    ),
    # An FP instruction that did not join issues beside a running dot.
    "issue_beside_dot": PlantedBug(
        "vec_fp_exclusive",
        "vec_engine",
        "!grp_pipe_busy && aux_idle && crypto_idle && fp_ready;",
        "!grp_pipe_busy && crypto_idle && fp_ready;",
        12,
        "p_alone_beside_dot",
    ),
    # A dot issues beside an FP instruction that did not join.
    "dot_beside_fp": PlantedBug(
        "vec_fp_exclusive",
        "vec_unit",
        "((!pair_fp_q && (eng_idle || local_stream)) || peer_int);",
        "((!pair_fp_q && (aux_idle || local_stream)) || peer_int);",
        12,
        "p_roll_alone",
    ),
    # The integer executor reports idle one clock before its last product.
    "early_idle": PlantedBug(
        "vec_int_idle",
        "vec_int_exec",
        "GM_WAIT: if (final_read_q[MulStages+1]) state <= IDLE;",
        "GM_WAIT: if (final_read_q[MulStages]) state <= IDLE;",
        20,
        "p_idle",
    ),
    # The integer executor is idle while it writes its last result.
    "idle_while_finishing": PlantedBug(
        "vec_int_idle",
        "vec_int_exec",
        "assign o_idle = (state == IDLE) && !we_q;",
        "assign o_idle = (state == IDLE);",
        20,
        "p_offer",
    ),
    # The operand registers load after the last group.
    "due_after_last_group": PlantedBug(
        "vec_fp_due",
        "vec_fp_exec",
        "roll_short && group_q + 3'd1 < last_group_q :",
        "roll_short :",
        16,
        "p_due",
    ),
    # A stalled two-pair group keeps a position that it has given up.
    "due_after_cancel": PlantedBug(
        "vec_fp_due",
        "vec_fp_exec",
        "assign due_hold = due_position && (issue_q ? (!roll_short && !roll_single) :",
        "assign due_hold = due_position && (issue_q ? 1'b1 :",
        16,
        "p_due",
    ),
    # A group of more than two pairs takes the position at its crossing.
    "due_at_long_crossing": PlantedBug(
        "vec_fp_due",
        "vec_fp_exec",
        "roll_short && group_q + 3'd1 < last_group_q :",
        "group_q + 3'd1 < last_group_q :",
        16,
        "p_due",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", MUTATIONS)
def test_vec_fp_options_reject_planted_bug(tmp_path: Path, bug: str) -> None:
    """Each edit must fail its check in a bounded run from reset."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    mutation = MUTATIONS[bug]
    proof = stage_proof(ROOT / f"formal/{mutation.proof}.sby", ROOT, tmp_path)
    script, modes = re.subn(
        r"(?m)^(prove\w*): mode prove$",
        r"\1: mode bmc",
        proof.read_text(encoding="utf-8"),
    )
    script, depths = re.subn(
        r"(?m)^(prove\w*): depth \d+$", rf"\1: depth {mutation.depth}", script
    )
    assert (modes, depths) == (1, 1)
    proof.write_text(script, encoding="utf-8")
    path = tmp_path / VECTOR / f"{mutation.module}.sv"
    source = path.read_text(encoding="utf-8")
    assert source.count(mutation.original) == 1
    path.write_text(
        source.replace(mutation.original, mutation.planted), encoding="utf-8"
    )
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, "prove"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=100))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    assert "DONE (FAIL," in output, output
    assert re.search(rf"Assert failed in \S+: .*\b{mutation.check}\b", output), output
    assert list(proof.parent.glob(f"{mutation.proof}_prove/engine_*/trace*.vcd")), (
        output
    )
