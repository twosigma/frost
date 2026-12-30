# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The issue-boundary harness proves the statements from the wrapper and data MMU.

formal/mem_auth_boundary.sv copies, between COPY markers, the RTL
statements that keep a refused access out of the memory pipeline; each copy
must appear verbatim (up to white space) in the source, so the proof is of the
RTL and a changed gate fails here until the harness follows it.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "formal/mem_auth_boundary.sv"
WRAPPER = ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv"
DMMU = ROOT / "hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv"


def _copies() -> list[tuple[str, str]]:
    text = HARNESS.read_text(encoding="utf-8")
    blocks = re.findall(r"// COPY BEGIN (\S+)\n(.*?)\n\s*// COPY END", text, re.S)
    assert blocks, "no COPY blocks in the harness"
    out = []
    for name, body in blocks:
        lines = [
            re.sub(r"^\s*//", "", line) if re.match(r"^\s*//", line) else line
            for line in body.splitlines()
        ]
        out.append((name, " ".join(" ".join(lines).split())))
    return out


def test_harness_copies_every_gate() -> None:
    """The harness copies each gate of the issue boundary, in order."""
    names = [name for name, _ in _copies()]
    assert names == [
        "issue_ready",
        "bare_capture",
        "store_misalign_issue_legacy",
        "store_issue_untranslated_without_pma",
        "complete_without_pma",
        "o_complete",
        "store_update_without_pma",
        "lq_fault_kind",
        "dmmu_i_iss_cheri",
        "dmmu_i_iss_range",
        "dmmu_store_ok",
        "cap_infinite",
        "pending",
        "wait_for_decode",
        "endpoints",
        "capture_addresses",
        "capture_bounds",
        "range_ok",
        "check_span",
        "initial_refusal",
        "bare_cap_region_ok",
        "bare_refusal",
        "cap_region_denied",
    ]


@pytest.mark.parametrize(("name", "body"), _copies())
def test_harness_copy_matches_wrapper(name: str, body: str) -> None:
    """Each copy appears verbatim, up to white space, in its source."""
    src = DMMU if name == "cap_region_denied" else WRAPPER
    rtl = " ".join(src.read_text(encoding="utf-8").split())
    assert body in rtl, f"{name}: the harness copy differs from {src.name}"
