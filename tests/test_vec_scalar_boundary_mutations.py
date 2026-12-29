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

"""The composed scalar/vector boundary rejects removal of each NC/IO hold."""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 600

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.formal
@pytest.mark.parametrize(
    "queue,original,replacement,property_name",
    (
        (
            "load_queue",
            "(lq_is_amo | lq_is_lr | lq_is_mmio)",
            "(lq_is_amo | lq_is_lr)",
            "p_no_alias_load",
        ),
        (
            "store_queue",
            "(sq_is_sc | sq_is_mmio)",
            "(sq_is_sc)",
            "p_no_alias_store",
        ),
    ),
    ids=("load", "store"),
)
def test_vec_scalar_boundary_rejects_missing_mmio(
    tmp_path: Path,
    queue: str,
    original: str,
    replacement: str,
    property_name: str,
) -> None:
    """A missing classification term must produce an actual issue counterexample."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_scalar_boundary.sby", ROOT, tmp_path)
    source_path = tmp_path / f"hw/rtl/cpu_and_mem/cpu/tomasulo/{queue}/{queue}.sv"
    source = source_path.read_text(encoding="utf-8")
    assert source.count(original) == 1, source_path
    source_path.write_text(source.replace(original, replacement), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "vscalar_nc_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=80))
    assert result.returncode != 0, "The missing NC/IO hold escaped the proof"
    assert "DONE (FAIL," in output and property_name in output, output
    assert list(proof.parent.glob("vec_scalar_boundary_*/engine_*/trace*.vcd")), output
