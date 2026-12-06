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

"""Negative witness for FP read reservations in the composed FP/VMU overlap proof."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 720

# Drop the direct mask-export assertion so the solver must reach a real VMU
# WAR violation (p_no_vmu_load_write_fp_rw) when FP read reservations are
# omitted from vec_engine's exported read mask.
EXPORT_ASSERT = (
    "      p_fp_masks_in_arith_res :\n"
    "      assert (((fp_rw_union & ~arith_res_rd) == 32'd0) && "
    "((fp_wr_union & ~arith_res_wr) == 32'd0));\n"
)


@pytest.mark.formal
def test_vec_fp_mem_overlap_rejects_dropped_fp_read_mask(tmp_path: Path) -> None:
    """Omitting FP read reservations must fail p_no_vmu_load_write_fp_rw with a witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_fp_mem_overlap.sby", ROOT, tmp_path)
    # Use the SMT engine for a named assertion and a replayable VCD witness.
    # The AIG engine finds the counterexample, but its witness conversion
    # cannot represent all undefined memory bits in this composition.
    config = proof.read_text(encoding="utf-8")
    assert config.count("bmc: abc bmc3") == 1
    assert config.count("bmc: timeout 1500") == 1
    assert config.count("select -assert-count 10 t:$check r:FLAVOR=assert %i") == 1
    config = config.replace("bmc: abc bmc3", "bmc: smtbmc boolector")
    config = config.replace("bmc: timeout 1500", f"bmc: timeout {MUTATION_TIMEOUT_S}")
    config = config.replace(
        "select -assert-count 10 t:$check r:FLAVOR=assert %i",
        "select -assert-count 9 t:$check r:FLAVOR=assert %i",
    )
    proof.write_text(config, encoding="utf-8")

    harness = tmp_path / "formal/vec_fp_mem_overlap_formal.sv"
    text = harness.read_text(encoding="utf-8")
    old_assume = "assume (eng_rd_mask == fp_rw_mask);"
    new_assume = "assume (eng_rd_mask == 32'd0);"
    assert text.count(old_assume) == 1
    assert text.count(EXPORT_ASSERT) == 1
    text = text.replace(old_assume, new_assume).replace(EXPORT_ASSERT, "")
    harness.write_text(text, encoding="utf-8")

    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, "bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0, "Dropped FP read mask escaped the proof"
    assert "DONE (FAIL," in output, output
    failed = set(re.findall(r"Assert failed in \S+: (?:\S+\.)?(\w+)", output))
    assert failed == {"p_no_vmu_load_write_fp_rw"}, output
    assert list(proof.parent.glob("vec_fp_mem_overlap_bmc/engine_*/trace*.vcd")), output
