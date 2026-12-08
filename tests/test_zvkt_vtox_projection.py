#!/usr/bin/env python3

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

"""Keep the off-head proof's source projection identical to production RTL."""

from pathlib import Path

import pytest

from zvkt_vtox_projection import check_projection


def test_offhead_projection_matches_production() -> None:
    """Require the proof region to match the current production source."""
    check_projection(Path(__file__).resolve().parent.parent)


@pytest.mark.parametrize("changed", ["source", "projection"])
def test_offhead_projection_rejects_control_drift(tmp_path: Path, changed: str) -> None:
    """Reject a data-dependent state transition added to either copy."""
    root = Path(__file__).resolve().parent.parent
    paths = {
        "source": "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv",
        "projection": "formal/zvkt_vtox_body.svh",
    }
    for kind, relative in paths.items():
        text = (root / relative).read_text()
        if kind == changed:
            text = text.replace(
                "OV_CAP_MV: ov_state_q <= OV_OUT;",
                "OV_CAP_MV: ov_state_q <= xr_data[0] ? OV_OUT : OV_CAP_MV;",
            )
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(tmp_path)
