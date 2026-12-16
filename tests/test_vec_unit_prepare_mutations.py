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

"""Negative witnesses for the arithmetic reservations that memory launches obey."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from sby_config import stage_proof

MUTATION_TIMEOUT_S = 6300

ROOT = Path(__file__).resolve().parents[1]
# The SMT engine needs up to 1,969 seconds serially (~2,855 s under 4-way
# 1.45x parallel contention) to find group_sources and about 650 s serially
# for aux_release; 6,300 s keeps at least 2.2x margin (2.2 * 2,855 = 6,281 s).
TIMEOUT_S = 6300

# The arithmetic-mode properties: a memory access that meets the registers of
# executing or unfinished older arithmetic.
ARITH_PROPERTIES = (
    "p_load_write_outside_arith",
    "p_store_read_outside_arith",
    "p_older_arith_before_load",
    "p_older_arith_before_store",
)

# Each planted bug and the text it replaces in vec_unit.sv.
MUTATIONS = {
    # Group-engine sources are left out of the read reservation.
    "group_sources": (
        "assign arith_res_rd = eng_rd_mask | tail_wr | (non_grp_busy_q ? non_grp_rw_mask_q : 32'd0);",
        "assign arith_res_rd = tail_wr | (non_grp_busy_q ? non_grp_rw_mask_q : 32'd0);",
    ),
    # An auxiliary instruction releases its registers on the edge after its
    # issue pulse, before its executor finishes.
    "aux_release": (
        "else if (!issued_non_grp_q && eng_idle) non_grp_busy_q <= 1'b0;",
        "else if (!issued_non_grp_q) non_grp_busy_q <= 1'b0;",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_vec_unit_arith_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Every reservation mutation must fail an arithmetic ordering property with a trace."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_unit_prepare.sby", ROOT, tmp_path)
    script = proof.read_text(encoding="utf-8")
    # SMT produces a hierarchical counterexample directly for the mutation.
    assert script.count("arith_bmc: abc bmc3") == 1
    script, replaced = re.subn(
        r"^arith_bmc: timeout \d+$",
        f"arith_bmc: timeout {TIMEOUT_S}",
        script,
        flags=re.MULTILINE,
    )
    assert replaced == 1
    script = script.replace("arith_bmc: abc bmc3", "arith_bmc: smtbmc boolector")
    proof.write_text(script, encoding="utf-8")
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
    text = source.read_text(encoding="utf-8")
    old, new = MUTATIONS[bug]
    assert text.count(old) == 1, bug
    source.write_text(text.replace(old, new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, "arith_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    assert "DONE (FAIL," in output, output
    failed = set(re.findall(r"Assert failed in \S+: (\w+)", output))
    assert failed and failed <= set(ARITH_PROPERTIES), output
    assert list(proof.parent.glob("vec_unit_prepare_arith_bmc/engine_*/trace*.vcd")), (
        output
    )
