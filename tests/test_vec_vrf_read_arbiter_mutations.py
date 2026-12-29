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

"""Port ownership survives a competing request through synchronous capture."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 60

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.formal
def test_port4_rejects_capture_grant_theft(tmp_path: Path) -> None:
    """Removing capture retention must fail the owner property from reset."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_vrf_read_arbiter.sby", ROOT, tmp_path)
    script = proof.read_text(encoding="utf-8")
    script = script.replace("control: mode prove", "control: mode bmc")
    script = script.replace("control: depth 3", "control: depth 6")
    proof.write_text(script, encoding="utf-8")
    path = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_vrf_read_arbiter.sv"
    source = path.read_text(encoding="utf-8")
    original = "!i_rst && (|(i_read & o_grant))"
    assert source.count(original) == 1
    # Plant the bug in the owner checked by p_capture_owner. Keep the separate
    # unrestricted-equivalence instance intact so it cannot preempt that trace.
    unmutated = source.replace(
        "module vec_vrf_read_arbiter (", "module vec_vrf_read_arbiter_unmutated ("
    )
    path.write_text(
        source.replace(original, "1'b0") + "\n" + unmutated, encoding="utf-8"
    )
    harness = tmp_path / "formal/vec_vrf_read_arbiter_formal.sv"
    harness.write_text(
        harness.read_text(encoding="utf-8").replace(
            "vec_vrf_read_arbiter unrestricted (",
            "vec_vrf_read_arbiter_unmutated unrestricted (",
        ),
        encoding="utf-8",
    )
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "port4_control_prove"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=100))
    assert result.returncode != 0, "A competing request stole the capture grant"
    assert "DONE (FAIL," in output and "p_capture_owner" in output, output
    assert list(proof.parent.glob("vec_vrf_read_arbiter_*/engine_*/trace*.vcd")), output
