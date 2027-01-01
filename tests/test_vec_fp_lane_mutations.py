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

"""Replay the negative controls for vector FP lane equivalence."""

from pathlib import Path

import pytest

from fp_area_mutations import MUTATIONS, RUN_TIMEOUT_S, run

# Each case runs the unmodified design before running the faulty one.
MUTATION_TIMEOUT_S = 2 * RUN_TIMEOUT_S
LANE_FAULTS = {m.name: m for m in MUTATIONS if m.target == "vec_fp_lane_dead_ff_equiv"}


def test_lane_faults() -> None:
    """Keep all six fault sites in the hosted selection."""
    assert LANE_FAULTS.keys() == {
        "adjacent-flags",
        "adjacent-width",
        "adjacent-hold",
        "adjacent-merge",
        "wide-b",
        "wide-nv",
    }


def test_lane_mutations_follow_changed_inputs() -> None:
    """Select the six replays when either their proof or their edits change."""
    from formal_selection import ROOT, affected_nodes

    prefix = "tests/test_vec_fp_lane_mutations.py::test_lane_rejects_fault"
    nodes = [f"{prefix}[{case}]" for case in LANE_FAULTS]
    for path in (
        "tests/test_vec_fp_lane_mutations.py",
        "tests/fp_area_mutations.py",
        "formal/vec_fp_lane_dead_ff_equiv.sby",
        "formal/vec_fp_lane_dead_ff_equiv_formal.sv",
        "hw/rtl/cpu_and_mem/cpu/vector/vec_fp_lane.sv",
    ):
        assert affected_nodes(nodes, {ROOT / path}) == nodes, path
    assert affected_nodes(nodes, {ROOT / "README.md"}) == []


@pytest.mark.formal
@pytest.mark.parametrize("fault", LANE_FAULTS)
def test_lane_rejects_fault(tmp_path: Path, fault: str) -> None:
    """Require the intended mismatch and a witness for the same baseline stimulus."""
    run(LANE_FAULTS[fault], tmp_path / fault)
