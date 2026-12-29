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

"""Planted CSR ownership bugs in the composed vector memory proof."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 300
BUGS = {
    "missing_capture": (
        "active_csr_q <= viq_csr_q[head_q] | (eng_idle ? 2'b00 : active_csr_q);",
        "active_csr_q <= 2'b00;",
    ),
    "flush_clears_retired": (
        "else if (!issued_non_grp_q && eng_idle) non_grp_busy_q <= 1'b0;",
        "else if (i_flush_all || (!issued_non_grp_q && eng_idle)) non_grp_busy_q <= 1'b0;",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(BUGS))
def test_csr_memory_rejects_lost_ownership(tmp_path: Path, bug: str) -> None:
    """An incorrect CSR lifetime must fail an ownership assertion with a witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_unit_csr_memory.sby", ROOT, tmp_path)
    # Use the SMT engine for a named assertion and a replayable VCD witness.
    # The AIG engine finds the bug, but its witness conversion cannot represent
    # all undefined memory bits in this composition.
    config = proof.read_text()
    assert config.count("csr_memory_bmc: abc bmc3") == 1
    proof.write_text(
        config.replace("csr_memory_bmc: abc bmc3", "csr_memory_bmc: smtbmc boolector")
    )
    rtl = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
    text = rtl.read_text()
    before, after = BUGS[bug]
    assert text.count(before) == 1
    rtl.write_text(text.replace(before, after))
    logfile = tmp_path / "mutation.log"
    with logfile.open("w") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "csr_memory_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open() as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    assert any(
        p in output
        for p in (
            "p_fp_pending_until_flags",
            "p_flags_keep_pending",
            "p_active_fp_mask",
        )
    ), output
    assert list(
        proof.parent.glob("vec_unit_csr_memory_csr_memory_bmc/engine_*/trace*.vcd")
    ), output
