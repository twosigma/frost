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

"""Planted bugs for the store buffer's helper lemmas.

The one-endpoint zero-line, full-line and withdrawn-put control BMCs and the
zero stream line BMC assume lemmas that coh_l1d_buffer_lemma_prove,
coh_l1d_buffer_lemma_withdraw_prove and coh_l1d_buffer_lemma_stream_prove prove
by induction. A bug that breaks a lemma must fail the lemma proof; a bug
that leaves every lemma intact but breaks a property must still fail the
bounded check that assumes them.
"""

from collections import deque
from pathlib import Path
import shutil
import subprocess

import pytest
import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
PROOF = ROOT / "formal/coherence_l1d.sby"
RTL = "hw/rtl/lib/cache/coherence_store_buffer.sv"
MUTATION_TIMEOUT_S = 600


def _run_mutant(
    tmp_path: Path, task: str, rtl_old: str, rtl_new: str, sby_edits: dict[str, str]
) -> str:
    """Stage the L1D proof, apply one RTL edit, run one task and return its log tail."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(PROOF, ROOT, tmp_path)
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
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    assert list(proof.parent.glob(f"coherence_l1d_{task}/engine_*/trace*")), output
    return output


@pytest.mark.formal
def test_buffer_lemmas_reject_unrecorded_allocation_sector(tmp_path: Path) -> None:
    """A twin allocation that does not record its sector breaks the sector lemma."""
    output = _run_mutant(
        tmp_path,
        "coh_l1d_buffer_lemma_prove",
        "wire addr_alloc_en = (i_push && o_count < CountBits'(RECORDS)) || o_twin_alloc;",
        "wire addr_alloc_en = i_push && o_count < CountBits'(RECORDS);",
        # The same lemmas, checked as a bounded search from reset so the
        # failure is a reachable trace rather than an induction step.
        {
            "sblemmaprove: mode prove": "sblemmaprove: mode bmc",
            "sblemmaprove: depth 2": "sblemmaprove: depth 8",
        },
    )
    assert "p_sb_lemma_sector" in output, output


@pytest.mark.formal
def test_zero_control_with_lemmas_rejects_cross_block_upper(tmp_path: Path) -> None:
    """With the lemmas assumed, an upper flag set across blocks still fails a property."""
    output = _run_mutant(
        tmp_path,
        "coh_l1d_zero_stores_bmc",
        "wire alloc_upper = o_count != 0 && !zero_in && i_addr[5] && !youngest_addr_q[0] &&\n"
        "      youngest_addr_q[SectorBits-1:1] == i_addr[ADDR_WIDTH-1:6];",
        "wire alloc_upper = o_count != 0 && !zero_in && i_addr[5] && !youngest_addr_q[0];",
        {},
    )
    assert "p_zero_upper_record" in output, output


@pytest.mark.formal
def test_zero_stream_line_with_lemmas_rejects_cross_block_upper(tmp_path: Path) -> None:
    """With the lemmas assumed, the same bug still fails the same-block twin rule."""
    output = _run_mutant(
        tmp_path,
        "coh_l1d_zero_stream_line_bmc",
        "wire alloc_upper = o_count != 0 && !zero_in && i_addr[5] && !youngest_addr_q[0] &&\n"
        "      youngest_addr_q[SectorBits-1:1] == i_addr[ADDR_WIDTH-1:6];",
        "wire alloc_upper = o_count != 0 && !zero_in && i_addr[5] && !youngest_addr_q[0];",
        {},
    )
    assert "p_zero_acquire_line" in output, output
