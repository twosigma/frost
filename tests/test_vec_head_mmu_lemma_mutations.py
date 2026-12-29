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

"""Planted bugs for the vector head's helper invariants.

The strided, indexed and span bounded checks assume helper invariants that
the *_lemma_prove tasks prove by induction. A bug that breaks an invariant
must fail the invariant proof; a bug that leaves every invariant intact but
breaks a property must still fail the bounded check that assumes them.
"""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 120

ROOT = Path(__file__).resolve().parents[1]
RTL = "hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv"
TIMEOUT_S = 120


def _run_mutant(
    tmp_path: Path, task: str, rtl_old: str, rtl_new: str, sby_edits: dict[str, str]
) -> str:
    """Stage the head proof, apply one RTL edit, run one task and return its log tail."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_head_mmu.sby", ROOT, tmp_path)
    script = proof.read_text(encoding="utf-8")
    for old, new in sby_edits.items():
        assert script.count(old) == 1, old
        script = script.replace(old, new)
    proof.write_text(script, encoding="utf-8")
    source = tmp_path / RTL
    text = source.read_text(encoding="utf-8")
    assert text.count(rtl_old) == 1, rtl_old
    source.write_text(text.replace(rtl_old, rtl_new), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    assert list(proof.parent.glob(f"vec_head_mmu_{task}/engine_*/trace*.vcd")), output
    return output


@pytest.mark.formal
def test_stride_lemmas_reject_walk_before_drain(tmp_path: Path) -> None:
    """A page check that walks before older stores drain breaks the drain invariant."""
    output = _run_mutant(
        tmp_path,
        "stride_lemma_prove",
        "              end else if (walk_safe_q) begin\n"
        "                walk_vpn_q     <= check_va[0][38:12];",
        "              end else begin\n                walk_vpn_q     <= check_va[0][38:12];",
        # The same invariants, checked as a bounded search from reset so the
        # failure is a reachable trace rather than an induction step.
        {
            "stride_lemma_prove: mode prove": "stride_lemma_prove: mode bmc",
            "stride_lemma_prove: depth 4": "stride_lemma_prove: depth 24",
        },
    )
    assert "l_drained" in output, output


@pytest.mark.formal
def test_stride_bmc_rejects_fault_vstart(tmp_path: Path) -> None:
    """With the invariants assumed, a wrong fault vstart output still fails a property."""
    output = _run_mutant(
        tmp_path,
        "stride_fault_e0_bmc",
        "assign o_vmem_fault_vstart = run_async_vstart_valid ? run_elem_q : fault_vstart_q;",
        "assign o_vmem_fault_vstart = run_async_vstart_valid ? run_elem_q :\n"
        "                               fault_vstart_q + 16'd1;",
        {},
    )
    assert "p_fault_precise" in output, output


@pytest.mark.formal
def test_span_bmc_rejects_partial_boundary(tmp_path: Path) -> None:
    """With the invariants assumed, a partial launch past page 0 still fails a property."""
    output = _run_mutant(
        tmp_path,
        "bmc",
        "(state_q == HM_PARTIAL_SETTLE) ? last_p0_only_elem_q :",
        "(state_q == HM_PARTIAL_SETTLE) ? last_p0_only_elem_q + 16'd1 :",
        {},
    )
    assert "p_fault_boundary" in output, output
