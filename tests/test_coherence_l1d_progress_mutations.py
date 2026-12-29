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

"""Require the progress monitors to reject withheld controller service."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
PROOF = ROOT / "formal/coherence_l1d_progress.sby"
L1D = Path("hw/rtl/lib/cache/coherence_l1d.sv")
MUTATION_TIMEOUT_S = 960
MUTATIONS = {
    "lookahead_turn": (
        "assign look_ready = look_available &&",
        "assign look_ready = 1'b0 && look_available &&",
        "p_look_progress",
    ),
    "borrowed_grant": (
        "grant_offer[ep] &= store_grant_head_q[ep] &&",
        "grant_offer[ep] &= 1'b0 && store_grant_head_q[ep] &&",
        "p_store_progress",
    ),
}


_ENGINE_ASSERT_RE = re.compile(
    r"(?:^|\]\s+)engine_\d+(?:\.\w+)?:\s+##\s+[0-9:]+\s+"
    r"Assert failed in ([^:]+): (\S+)(?: \((\S+)\))?"
    r"(?:\s+\(step \d+\))?(?:\s+\[failed before\])?\s*$"
)
_SUMMARY_ASSERT_RE = re.compile(r"(?:^|\]\s+)summary:\s+failed assertion (\S+) at \S+")


def _failed_assertions(output: str) -> set[str]:
    """Return full hierarchical names of failed assertions from an SBY log."""
    failed: set[str] = set()
    for line in output.splitlines():
        if match := _ENGINE_ASSERT_RE.search(line):
            path = match.group(1).strip()
            cell = (match.group(3) or match.group(2)).lstrip("\\")
            failed.add(f"{path}.{cell}")
        elif match := _SUMMARY_ASSERT_RE.search(line):
            failed.add(match.group(1))
    return failed


@pytest.mark.formal
@pytest.mark.parametrize("case", MUTATIONS)
def test_l1d_progress_rejects_planted_bug(tmp_path: Path, case: str) -> None:
    """Channel deadlines leave withheld turns and borrowed grants detectable."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(PROOF, ROOT, tmp_path)
    original, replacement, failed = MUTATIONS[case]
    source = (ROOT / L1D).read_text()
    assert source.count(original) == 1
    (tmp_path / L1D).write_text(source.replace(original, replacement))
    logfile = tmp_path / "sby.log"
    with logfile.open("w") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "progress_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    output = logfile.read_text(encoding="utf-8")
    tail = "\n".join(output.splitlines()[-60:])
    assert result.returncode != 0, "The planted bug escaped the progress check"
    assert "DONE (FAIL," in tail, tail
    assert f"coherence_l1d_progress_formal.{failed}" in _failed_assertions(output), tail
