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

"""Require the probe page filter proofs to reject a filter missing a guard.

Each case removes one guard from the filter or its L1D integration and runs
one task of formal/coherence_l1d_page_filter.sby, which must then fail on the
named check. The cases are marked slow and run only when named:
pytest tests/test_coherence_l1d_page_filter_mutations.py.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
PROOF = ROOT / "formal/coherence_l1d_page_filter.sby"
FILTER = Path("hw/rtl/lib/cache/coherence_l1d_page_filter.sv")
L1D = Path("hw/rtl/lib/cache/coherence_l1d.sv")
MUTATION_TIMEOUT_S = 1200
CLEAR = (
    "assign o_query_clear = ready_q && query_count_zero && !sat_q[query_bucket] && "
    "!query_pending &&"
)
ELIGIBLE = (
    "assign pf_eligible = ProbeFilter && active &&\n"
    "      (probe_in.opcode == coherence_pkg::ProbeSnapshot ||\n"
)
READ_REASON = (
    "(probe_in.opcode == coherence_pkg::ProbeRead &&\n"
    "        probe_in.reason == coherence_pkg::Replace)) &&"
)
LOOKUP_REQUEST = "(phase_q == Lookup && !pf_skip_q && !store_reuse_q)"
LATE_TURN = "(!pf_reply_q || pf_fast_q || (phase_q == Idle && probe_priority));"
MUTATIONS = {
    # A tag write registered last cycle has not reached its counter yet.
    "pending_write": (
        FILTER,
        CLEAR,
        CLEAR.replace(" && !query_pending", ""),
        "page_filter_prove",
        "coherence_l1d_page_filter_formal.filter.p_query_inclusion",
    ),
    # A saturated count has wrapped and no longer bounds its bucket.
    "saturation": (
        FILTER,
        CLEAR,
        CLEAR.replace(" && !sat_q[query_bucket]", ""),
        "page_filter_prove",
        "coherence_l1d_page_filter_formal.filter.p_query_inclusion",
    ),
    # Replacing an invalid way must not decrement its stale bucket.
    "decrement_guard": (
        FILTER,
        "assign dec_en = ev_valid_q && old_valid;",
        "assign dec_en = ev_valid_q;",
        "page_filter_prove",
        "coherence_l1d_page_filter_formal.filter.p_no_underflow",
    ),
    # A ProbeInvalidate answered by the filter would skip the CPU cut.
    "invalidate_cut": (
        L1D,
        ELIGIBLE,
        ELIGIBLE + "       probe_in.opcode == coherence_pkg::ProbeInvalidate ||\n",
        "page_filter_l1d_bmc",
        "coherence_l1d.p_pf_",
    ),
    # Only a ProbeRead that recalls a victim may be answered by the filter.
    "read_reason": (
        L1D,
        READ_REASON,
        "(probe_in.opcode == coherence_pkg::ProbeRead)) &&",
        "page_filter_l1d_bmc",
        "coherence_l1d.p_pf_opcode",
    ),
    # The filter's Lookup cycle must not request the array.
    "lookup_request": (
        L1D,
        LOOKUP_REQUEST,
        LOOKUP_REQUEST.replace(" && !pf_skip_q", ""),
        "page_filter_l1d_bmc",
        "coherence_l1d.p_pf_no_lookup",
    ),
    # A filter reply accepted late while P waits must give ready local work
    # its turn, or a held P and a slow R pass over it indefinitely.
    "late_turn": (
        L1D,
        LATE_TURN,
        "(!pf_reply_q || pf_fast_q);",
        "page_filter_l1d_bmc",
        "coherence_l1d.p_pf_turn",
    ),
    # A stopped controller must not start a turn from a frozen Lookup.
    "stopped_turn": (
        L1D,
        "local_turn_q <= active && local_ready &&",
        "local_turn_q <= local_ready &&",
        "page_filter_l1d_bmc",
        "coherence_l1d.p_pf_stop_turn",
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


@pytest.mark.slow
@pytest.mark.parametrize("case", MUTATIONS)
def test_page_filter_rejects_planted_bug(tmp_path: Path, case: str) -> None:
    """Each filter guard is necessary for its proof."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(PROOF, ROOT, tmp_path)
    source_path, original, replacement, task, failed = MUTATIONS[case]
    source = (ROOT / source_path).read_text()
    assert source.count(original) == 1
    (tmp_path / source_path).write_text(source.replace(original, replacement))
    logfile = tmp_path / "sby.log"
    with logfile.open("w") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    output = logfile.read_text(encoding="utf-8")
    tail = "\n".join(output.splitlines()[-60:])
    assert result.returncode != 0, "The planted bug escaped the filter proof"
    assert "DONE (FAIL," in tail, tail
    failed_assertions = _failed_assertions(output)
    if failed.endswith("_"):
        assert any(name.startswith(failed) for name in failed_assertions), tail
    else:
        assert failed in failed_assertions, tail
