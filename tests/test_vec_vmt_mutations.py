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

"""The production completion merger cannot drop a simultaneous owner."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 180

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.formal
def test_vec_vmt_rejects_dropped_completion(tmp_path: Path) -> None:
    """Dropping the memory producer fails a safety property, with a witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_vmt.sby", ROOT, tmp_path)
    # Replay the planted defect directly in SMT: hierarchical AIG witnesses
    # can lose optimized port aliases during conversion back to SMT.
    script = proof.read_text(encoding="utf-8")
    assert script.count("vmt_bmc: abc bmc3") == 1
    proof.write_text(
        script.replace("vmt_bmc: abc bmc3", "vmt_bmc: smtbmc boolector"),
        encoding="utf-8",
    )
    path = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_vmt.sv"
    source = path.read_text(encoding="utf-8")
    original = "(i_mem_valid && i_mem_idx == IW'(t))"
    assert source.count(original) == 1
    path.write_text(source.replace(original, "1'b0"), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "vmt_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=100))
    assert result.returncode != 0, "A dropped completion escaped the proof"
    assert "DONE (FAIL," in output and "p_completion_mask" in output, output
    assert list(proof.parent.glob("vec_vmt_*/engine_*/trace*.vcd")), output
