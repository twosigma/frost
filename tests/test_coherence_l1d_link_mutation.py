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

"""Check that the linked L1D hit-path request proofs reject a request for an LR or AMO."""

import shutil
import subprocess
from collections import deque
from pathlib import Path

import pytest

from sby_config import stage_proof

MUTATION_TIMEOUT_S = 900

ROOT = Path(__file__).resolve().parents[1]
L1D = Path("hw/rtl/lib/cache/coherence_l1d.sv")
PROOF = ROOT / "formal/coherence_l1d_link.sby"


# The path stage proves p_route_path_request with its read-slot facts; the
# controller stage assumes those facts and must still find the bug.
TASKS = ("s1_path_prove", "s1_controller_prove")


@pytest.mark.formal
@pytest.mark.parametrize("task", TASKS)
def test_l1d_link_path_request_rejects_atomic_read(
    tmp_path: Path, task: str
) -> None:
    """Raising the hit-path request for every read kind fails p_route_path_request."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")

    source = (ROOT / L1D).read_text(encoding="utf-8")
    original = "else if (i_read_valid) path_req_q <= i_read_kind == ReadLoad;"
    mutated = "else if (i_read_valid) path_req_q <= 1'b1;"
    assert source.count(original) == 1, "hit-path request assignment changed"

    proof = stage_proof(PROOF, ROOT, tmp_path)
    (tmp_path / L1D).write_text(source.replace(original, mutated), encoding="utf-8")

    logfile = tmp_path / "sby.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    assert result.returncode != 0, "a non-load hit-path request escaped the proof"
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=60))
    assert "DONE (FAIL," in output, output
    assert (
        "failed assertion coherence_l1d_link_formal.p_route_path_request at " in output
    ), output
