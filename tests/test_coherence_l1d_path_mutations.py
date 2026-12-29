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

"""Planted hit-path request bugs for the linked and home L1D proofs.

Each case plants one bug in coherence_l1d.sv and runs one proof stage. The
stage that proves p_route_path_request with the read-slot facts of
formal/coherence_l1d_path_facts.svh (path_prove) and the stage that assumes
those facts (the link's controller_prove, the home's prove) must both fail, so
the assumed facts do not hide the bug.
"""

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

import formal_process
from sby_config import stage_proof

MUTATION_TIMEOUT_S = 900

ROOT = Path(__file__).resolve().parents[1]
L1D = Path("hw/rtl/lib/cache/coherence_l1d.sv")
LINK = ROOT / "formal/coherence_l1d_link.sby"
HOME = ROOT / "formal/coherence_l1d_home.sby"

# Every read kind, not only a load, raises the hit-path request.
REQUEST_KIND = (
    "else if (i_read_valid) path_req_q <= i_read_kind == ReadLoad;",
    "else if (i_read_valid) path_req_q <= 1'b1;",
)
# While a non-read lookup refuses a hit-path request, the response port also
# delivers, and so frees, its unanswered slot. No new read replaces the
# retained request.
RESPONSE_FREE = (
    "      if (rd_ready_q[3'(rd_response_rr_q+3'(index))]) begin",
    "      if (rd_ready_q[3'(rd_response_rr_q+3'(index))] ||\n"
    "          (path_offer && !path_ready && !i_read_valid &&\n"
    "           path_id_q == 3'(rd_response_rr_q+3'(index)) &&\n"
    "           phase_q == LookupWait && operation_q != ReadOp)) begin",
)


@dataclass(frozen=True)
class Mutation:
    """One planted bug and the proof stage that must fail on it."""

    edit: tuple[str, str]
    proof: Path
    task: str
    failed: str
    # Option edits that run the stage's own premises and targets as a bounded
    # check where its induction base case is too short to reach the bug: the
    # read-kind bug first fails at step 3, past the home stages' steps 0 to 2,
    # and the response-port bug first fails at step 8, past the base cases of
    # both compositions.
    bmc: tuple[tuple[str, str], ...] = ()


LINK_TOP = "coherence_l1d_link_formal"
HOME_TOP = "coherence_l1d_home_formal"
BMC_MODE = ("~covers: mode prove", "~covers: mode bmc")

MUTATIONS = {
    "kind_link_path": Mutation(
        REQUEST_KIND, LINK, "s1_path_prove", f"{LINK_TOP}.p_route_path_request"
    ),
    "kind_link_controller": Mutation(
        REQUEST_KIND, LINK, "s1_controller_prove", f"{LINK_TOP}.p_route_path_request"
    ),
    "kind_home_path": Mutation(
        REQUEST_KIND,
        HOME,
        "path_prove",
        f"{HOME_TOP}.p_route_path_request",
        (BMC_MODE, ("path: depth 3", "path: depth 6")),
    ),
    "kind_home_prove": Mutation(
        REQUEST_KIND,
        HOME,
        "prove",
        f"{HOME_TOP}.p_route_path_request",
        (BMC_MODE, ("partition: depth 3", "partition: depth 6")),
    ),
    "free_link_path": Mutation(
        RESPONSE_FREE,
        LINK,
        "s1_path_prove",
        f"{LINK_TOP}.p_route_path_request",
        (BMC_MODE, ("path: depth 4", "path: depth 12")),
    ),
    "free_link_controller": Mutation(
        RESPONSE_FREE,
        LINK,
        "s1_controller_prove",
        f"{LINK_TOP}.p_route_path_request",
        (BMC_MODE, ("controller: depth 4", "controller: depth 12")),
    ),
    "free_home_path": Mutation(
        RESPONSE_FREE,
        HOME,
        "path_prove",
        f"{HOME_TOP}.p_route_path_request",
        (BMC_MODE, ("path: depth 3", "path: depth 12")),
    ),
    "free_home_prove": Mutation(
        RESPONSE_FREE,
        HOME,
        "prove",
        f"{HOME_TOP}.p_route_path_request",
        (BMC_MODE, ("partition: depth 3", "partition: depth 12")),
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


def replace_once(text: str, old: str, new: str, what: str) -> str:
    """Replace the single occurrence of a line, failing if the source drifted."""
    assert text.count(old) == 1, f"{what} changed: {old!r}"
    return text.replace(old, new)


@pytest.mark.formal
@pytest.mark.parametrize("case", MUTATIONS)
def test_l1d_path_request_rejects_planted_bug(tmp_path: Path, case: str) -> None:
    """The read-slot stage and the stage that assumes its facts both fail."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")

    mutation = MUTATIONS[case]
    original, replacement = mutation.edit
    source = (ROOT / L1D).read_text(encoding="utf-8")
    proof = stage_proof(mutation.proof, ROOT, tmp_path)
    (tmp_path / L1D).write_text(
        replace_once(source, original, replacement, "planted line"), encoding="utf-8"
    )
    if mutation.bmc:
        config = proof.read_text(encoding="utf-8")
        for old, new in mutation.bmc:
            config = replace_once(config, f"{old}\n", f"{new}\n", "proof option")
        proof.write_text(config, encoding="utf-8")

    logfile = tmp_path / "sby.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, mutation.task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    assert result.returncode != 0, f"{case}: the planted bug escaped the proof"
    output = logfile.read_text(encoding="utf-8")
    tail = "\n".join(output.splitlines()[-60:])
    assert "DONE (FAIL," in tail, tail
    assert mutation.failed in _failed_assertions(output), tail
