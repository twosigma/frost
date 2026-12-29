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

"""Reject a checked-sector response-classification bug before certifying its lemmas."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 300


@pytest.mark.formal
def test_vec_sector_rejects_response_class_mutation(tmp_path: Path) -> None:
    """A real staged RTL bug must fail the sector invariant with a counterexample."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_sector.sby", ROOT, tmp_path)
    # Search the certified invariant set from reset, without assuming any of
    # those facts. A consumer that assumes the corrupted fact could be vacuous.
    source = proof.read_text(encoding="utf-8")
    for old, new in (
        ("induct: mode prove", "induct: mode bmc"),
        ("induct: depth 4", "induct: depth 80"),
    ):
        assert source.count(old) == 1
        source = source.replace(old, new)
    proof.write_text(source, encoding="utf-8")
    rtl = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv"
    source = rtl.read_text(encoding="utf-8")
    source, count = re.subn(
        r"\bresponse_sector_q\s*<=\s*i_run_sector;",
        "response_sector_q <= 1'b0;",
        source,
    )
    assert count == 1
    rtl.write_text(source, encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "prove_lemmas_ff"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0, "Response-classification mutation survived"
    assert "DONE (FAIL," in output and "p_memory_capture" in output, output
    assert list(proof.parent.glob("vec_sector_prove_lemmas_ff/engine_*/trace*.vcd")), (
        output
    )
