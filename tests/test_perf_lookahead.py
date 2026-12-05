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

"""Admission guards in the L1D observer's reproducible summaries."""

from pathlib import Path

import pytest

from test_perf_model import _load

observer = _load("tools/summarize_l1d_lookahead.py", "l1d_lookahead_observer_test")


def test_observer_checks_priority_endpoint_and_window(tmp_path: Path) -> None:
    """Accept a complete hint path and detect each independent guard violation."""
    path = tmp_path / "l1d.log"
    valid = (
        "H 7 83480060 83480040\n"
        "C 8 83480060 0\n"
        "I 9 83480060 0 0 0 0 0 0\n"
        "L 10 83480060 83480040\n"
        "A 15 83480060 7 7 83480040 1 1\n"
    )
    path.write_text(valid)
    result = observer.summarize(path)
    assert result["rule_violation_count"] == 0
    assert result["kernels"]["copy_steady_h2"]["counts"]["hint_acquisitions"] == 1
    assert result["kernels"]["copy_steady_h2"]["hint_lookup_to_acquire_cycles"] == {
        "5": 1
    }
    for invalid in (
        valid.replace("I 9 83480060 0 0 0 0 0 0", "I 9 83480060 0 1 0 0 0 0"),
        valid.replace("I 9 83480060", "I 9 83480080"),
        valid.replace("H 7", "H 8"),
        valid.replace("C 8 83480060 0", "C 8 83480060 1"),
        valid.replace("C 8 83480060 0\n", ""),
        valid.replace("7 7 83480040", "7 5 83480040"),
        valid.replace("7 7 83480040 1 1", "7 7 83480040 0 1"),
        valid.replace("83480040", "83480060"),
        valid.replace("L 10 83480060 83480040\n", ""),
    ):
        path.write_text(invalid)
        assert observer.summarize(path)["rule_violation_count"] == 1


def test_observer_rejects_empty_evidence(tmp_path: Path) -> None:
    """An empty or unrelated capture cannot pass the stream-rule check."""
    path = tmp_path / "l1d.log"
    path.write_text("B 10 80000000\nE 14 80000000\n")
    with pytest.raises(ValueError, match="no kernel observations"):
        observer.summarize(path)
