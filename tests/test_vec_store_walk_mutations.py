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

"""Counterexamples for store acknowledgement ordering under certified bindings."""

from collections import deque
from pathlib import Path
import shutil
import subprocess
import time

import pytest

import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 900

MUTATIONS = {
    "walk_guard": (
        "vec_head_mmu.sv",
        "else walk_safe_q <= i_sq_committed_empty && !i_older_vec_store_busy;",
        "else walk_safe_q <= i_sq_committed_empty;",
    ),
    "store_summary": (
        "vec_unit.sv",
        "(vmem_tail_valid_q && vmem_tail_q.is_store) || vmu_store_busy;",
        "(vmem_tail_valid_q && vmem_tail_q.is_store);",
    ),
    "posted_ack": (
        "vec_vmu.sv",
        "if (rec_valid_q) o_store_busy = 1'b1;",
        "if (rec_valid_q) o_store_busy = 1'b0;",
    ),
}


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_store_walk_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """ABC and SMT must reject the same bound 75-frame model for every bug."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_unit_prepare.sby", ROOT, tmp_path)
    filename, old, new = MUTATIONS[bug]
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector" / filename
    text = source.read_text(encoding="utf-8")
    assert text.count(old) == 1, bug
    source.write_text(text.replace(old, new), encoding="utf-8")
    start = time.monotonic()
    for engine in ("abc", "smt"):
        if engine == "smt":
            # Keep the bound model, assertions and depth. SMT supplies a named
            # trace even when the AIG witness converter encounters an unmapped bit.
            script = proof.read_text(encoding="utf-8")
            old_engine = "store_walk_bmc: abc bmc3"
            assert script.count(old_engine) == 1
            proof.write_text(
                script.replace(old_engine, "store_walk_bmc: smtbmc boolector"),
                encoding="utf-8",
            )
        logfile = tmp_path / f"{engine}.log"
        with logfile.open("w", encoding="utf-8") as log:
            result = formal_process.run(
                ["sby", "-f", "-d", engine, proof.name, "store_walk_bmc"],
                cwd=proof.parent,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=max(1, MUTATION_TIMEOUT_S - (time.monotonic() - start)),
                check=False,
            )
        with logfile.open(encoding="utf-8") as log:
            output = "".join(deque(log, maxlen=120))
        assert result.returncode != 0, f"Mutation survived: {bug} ({engine})"
        if engine == "abc":
            assert "engine_0 (abc bmc3) returned FAIL" in output, output
            assert list((proof.parent / engine).glob("engine_*/trace.aiw")), output
        else:
            assert "DONE (FAIL," in output and "p_walk_after_vector_ack" in output, (
                output
            )
            assert list((proof.parent / engine).glob("engine_*/trace*.vcd")), output
