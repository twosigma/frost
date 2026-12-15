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

"""Check the pipeline timing oracle against a fixed trace and a premature pulse."""

from pathlib import Path

import pytest


def test_impulse_and_burst(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first pulse reaches stage three on edge four and never earlier."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "verif"))
    from cocotb_tests.pipeline_timing import check_valid, pulse_train

    trace = list(pulse_train(4))
    masks = (0, 1, 2, 4, 8, 0, 0, 1, 3, 7, 14, 12, 8, 0, 0)
    for cycle, (slots, mask) in enumerate(zip(trace, masks, strict=True)):
        check_valid("reference", cycle, mask, slots)
    assert [(c, s[-1]) for c, s in enumerate(trace) if s[-1] is not None] == [
        (4, 0),
        (10, 1),
        (11, 2),
        (12, 3),
    ]
    with pytest.raises(AssertionError, match="cycle 3 stage 3 valid 1, expected 0"):
        check_valid("early", 3, 0b1100, trace[3])
