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

"""Negative witnesses for the memory unit's context ordering and completion."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest

from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]

# Each planted bug, the text it replaces in vec_vmu.sv and the safety
# property that must fail.
MUTATIONS = {
    # A later load may share the destination group of a live load.
    "register_order": (
        "(|(cmd_reg_mask & o_load_mask))",
        "1'b0",
        "p_loads_disjoint",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_vec_vmu_context_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Every context-ordering mutation must fail a named property with a trace."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_vmu_ctx.sby", ROOT, tmp_path)
    # The bit-level engine finds each bug within the task's bound and writes
    # its trace through the SMT witness conversion.
    assert proof.read_text(encoding="utf-8").count("ctx_bmc: abc bmc3") == 1
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv"
    text = source.read_text(encoding="utf-8")
    old, new, property_name = MUTATIONS[bug]
    assert text.count(old) == 1, bug
    source.write_text(text.replace(old, new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, "ctx_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=120))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    assert "DONE (FAIL," in output and property_name in output, output
    assert list(proof.parent.glob("vec_vmu_ctx_ctx_bmc/engine_*/trace*.vcd")), output
