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
import sys
from typing import NamedTuple

import pytest

import run_vec_fp_v512
import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 180
MUTATION_512_TIMEOUT_S = 300

ROOT = Path(__file__).resolve().parents[1]
VECTOR = Path("hw/rtl/cpu_and_mem/cpu/vector")


def test_v512_setup_rejects_mutations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Setup-only invocation must stop before starting a mutation."""
    monkeypatch.setattr(
        sys, "argv", ["run_vec_fp_v512.py", "mutations", "half_row", "--setup"]
    )
    monkeypatch.setattr(
        sys.modules[__name__], "check_mutation", lambda *_: pytest.fail("started proof")
    )
    with pytest.raises(SystemExit) as rejected:
        run_vec_fp_v512.main()
    assert rejected.value.code == 2
    assert "--setup requires a proof target" in capsys.readouterr().err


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
    # The integer controller enters IDLE one clock before its last product.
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
        "assign o_idle = idle_q;",
        "assign o_idle = idle_q || o_finishing;",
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


MUTATIONS_512 = {
    **MUTATIONS,
    # An extra request can escape the due-position check without changing due_d.
    "request_after_last_group": PlantedBug(
        "vec_fp_due",
        "vec_fp_exec",
        "roll_q && addr_tag_q.word_idx < last_group_q &&",
        "roll_q && addr_tag_q.word_idx <= last_group_q &&",
        16,
        "p_read_bound",
    ),
    # Returning after bank 3 would publish half of a 512-bit register.
    "half_row": PlantedBug(
        "vec_fp_pair_queue",
        "vec_fp_pair_queue",
        "(&i_beat_bank[BankBits-1:1])",
        "i_beat_bank[1]",
        12,
        "p_count",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", MUTATIONS)
def test_vec_fp_options_reject_planted_bug(tmp_path: Path, bug: str) -> None:
    """Each edit must fail its check in a bounded run from reset."""
    check_mutation(tmp_path, bug, 256)


def stage_mutation(tmp_path: Path, bug: str, vlen: int, timeout: int) -> Path:
    """Set the same timeout inside SBY as in the calling process."""
    assert vlen in (256, 512) and timeout > 0
    mutation = (MUTATIONS_512 if vlen == 512 else MUTATIONS)[bug]
    proof = stage_proof(ROOT / f"formal/{mutation.proof}.sby", ROOT, tmp_path)
    if vlen == 512:
        proof.write_text(run_vec_fp_v512.script_512(proof.read_text()))
    script, modes = re.subn(
        r"(?m)^(prove\w*): mode prove$",
        r"\1: mode bmc",
        proof.read_text(encoding="utf-8"),
    )
    script, depths = re.subn(
        r"(?m)^(prove\w*): depth \d+$", rf"\1: depth {mutation.depth}", script
    )
    # Some targets give the cover and the induction separate limits.
    script, limits = re.subn(
        r"(?m)^((?:prove\w*: )?timeout )\d+$", rf"\g<1>{timeout}", script
    )
    assert (modes, depths, limits) == (1, 1, 1)
    proof.write_text(script, encoding="utf-8")
    path = tmp_path / VECTOR / f"{mutation.module}.sv"
    source = path.read_text(encoding="utf-8")
    assert source.count(mutation.original) == 1
    path.write_text(
        source.replace(mutation.original, mutation.planted), encoding="utf-8"
    )
    return proof


def check_mutation(
    tmp_path: Path, bug: str, vlen: int, timeout: int | None = None
) -> None:
    """Each edit must fail its check in a bounded run from reset."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    mutation = (MUTATIONS_512 if vlen == 512 else MUTATIONS)[bug]
    if timeout is None:
        timeout = MUTATION_512_TIMEOUT_S if vlen == 512 else MUTATION_TIMEOUT_S
    proof = stage_mutation(tmp_path, bug, vlen, timeout)
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "prove"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=timeout,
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
