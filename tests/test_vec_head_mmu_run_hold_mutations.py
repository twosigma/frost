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

"""Negative transition witness for a suppressed cached descriptor."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.formal
def test_vec_head_mmu_run_hold_rejects_launch_advance(tmp_path: Path) -> None:
    """A missing launch hold violates the unrestricted transition contract."""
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
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv"
    text = source.read_text(encoding="utf-8")
    old = "end else if (run_mismatch_hold) begin"
    assert text.count(old) == 1
    source.write_text(
        text.replace(
            old, "end else if (run_mismatch_hold && state_q != HM_RUN_LAUNCH) begin"
        ),
        encoding="utf-8",
    )
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, "run_hold_prove"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    assert "p_midrun_mismatch_holds_state" in output, output
    assert list(proof.parent.glob("vec_head_mmu_run_hold_prove/engine_*/trace*.vcd")), (
        output
    )
