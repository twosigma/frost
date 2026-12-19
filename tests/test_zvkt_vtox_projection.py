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

from collections.abc import Callable
from pathlib import Path
import re

import pytest

from zvkt_vtox_projection import check_projection

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
PROJECTION = "formal/zvkt_vtox_body.svh"


def stage(
    tmp_path: Path,
    *,
    source: Callable[[str], str] | None = None,
    projection: Callable[[str], str] | None = None,
) -> Path:
    """Copy both files into ``tmp_path``, applying an edit to either one."""
    for relative, edit in ((SOURCE, source), (PROJECTION, projection)):
        text = (ROOT / relative).read_text()
        if edit is not None:
            edited = edit(text)
            assert edited != text, f"the edit did not change {relative}"
            text = edited
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def replace(old: str, new: str) -> Callable[[str], str]:
    """Return an edit that swaps one fragment, failing if it is not there."""

    def edit(text: str) -> str:
        assert old in text, f"missing fragment {old!r}"
        return text.replace(old, new, 1)

    return edit


def test_offhead_projection_matches_production() -> None:
    """Require the proof region to match the current production source."""
    check_projection(ROOT)


@pytest.mark.parametrize("changed", ["source", "projection"])
def test_offhead_projection_rejects_control_drift(tmp_path: Path, changed: str) -> None:
    """Reject a data-dependent state transition added to either copy."""
    edit = replace(
        "OV_CAP_MV: ov_state_q <= OV_OUT;",
        "OV_CAP_MV: ov_state_q <= xr_data[0] ? OV_OUT : OV_CAP_MV;",
    )
    root = stage(tmp_path, **{changed: edit})
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(root)


# One edit in each guarded span: both helper functions, the first and last
# statements of the region, an attribute and a deleted hazard term. Each is a
# change the formal copy must not silently miss.
DRIFT = {
    "aligned_group_parts": replace(
        "reg_idx[4:3] == base[4:3]", "reg_idx[4:2] == base[4:2]"
    ),
    "is_younger": replace("(entry_tag > flush_tag)", "(entry_tag < flush_tag)"),
    "region_start": replace(
        "localparam int unsigned Blocks = VLEN / 64;",
        "localparam int unsigned Blocks = VLEN / 32;",
    ),
    "region_end": replace(
        "ov_complete.value = riscv_pkg::FLEN'(ov_res_q);",
        "ov_complete.value = riscv_pkg::FLEN'(ov_res_q + 64'd1);",
    ),
    "attribute": replace('(* keep = "true" *) logic ov_hazard;', "logic ov_hazard;"),
    "hazard_term": replace(
        "assign ov_hazard_terms[OvHazardGroups+6] = ov_masked && backend_wr_mask_q[0];",
        "",
    ),
    "admission": replace(
        "assign ov_idle_admit = (ov_state_q == OV_IDLE) && ov_next_ready;",
        "assign ov_idle_admit = (ov_state_q == OV_IDLE) || ov_next_ready;",
    ),
}


@pytest.mark.parametrize("changed", ["source", "projection"])
@pytest.mark.parametrize("span", sorted(DRIFT))
def test_offhead_projection_rejects_drift_in_every_span(
    tmp_path: Path, span: str, changed: str
) -> None:
    """Reject an edit to any guarded span in either file."""
    root = stage(tmp_path, **{changed: DRIFT[span]})
    with pytest.raises(
        ValueError, match="projection differs from vec_unit.sv at token"
    ):
        check_projection(root)


@pytest.mark.parametrize(
    "old, new",
    [
        (
            "(ov_state_q == OV_IDLE) && ov_next_ready;",
            "(ov_state_q == OV_IDLE) & &ov_next_ready;",
        ),
        ("ov_idle_admit || (i_grant", "ov_idle_admit | |(i_grant"),
    ],
)
def test_offhead_projection_rejects_split_operators(
    tmp_path: Path, old: str, new: str
) -> None:
    """Reject `&&` or `||` re-split into two operators, a different expression."""
    root = stage(tmp_path, source=replace(old, new))
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(root)


def test_offhead_projection_ignores_comments_and_layout(tmp_path: Path) -> None:
    """Accept comment and layout edits: only executable tokens must agree."""

    def reflow(text: str) -> str:
        text = replace(
            "// Pick the oldest pending VTOX/VTOF tag in circular ROB order.",
            "// Pick the oldest pending VTOX/VTOF tag, wrapping at the ROB end.",
        )(text)
        return replace(
            "assign ov_idle_admit = (ov_state_q == OV_IDLE) && ov_next_ready;",
            "assign ov_idle_admit =\n      (ov_state_q == OV_IDLE)   &&\n      ov_next_ready ;",
        )(text)

    check_projection(stage(tmp_path, source=reflow))


def test_offhead_projection_names_the_first_difference(tmp_path: Path) -> None:
    """Report where the copies diverge so the projection can be brought back."""
    root = stage(tmp_path, source=DRIFT["admission"])
    with pytest.raises(ValueError) as caught:
        check_projection(root)
    message = str(caught.value)
    assert "OV_IDLE" in message
    assert "&&" in message and "||" in message


@pytest.mark.parametrize(
    "anchor, renamed",
    [
        ("function automatic logic is_younger(", "function automatic logic is_newer("),
        (
            "function automatic logic [3:0] aligned_group_parts(",
            "function automatic logic [3:0] aligned_parts(",
        ),
        (
            "localparam int unsigned Blocks = VLEN / 64;",
            "localparam int unsigned Chunks = VLEN / 64;",
        ),
        ("// Head MMU & Vector Memory Unit", "// Head MMU & Vector Memory Subsystem"),
    ],
)
def test_offhead_projection_fails_closed_without_its_anchors(
    tmp_path: Path, anchor: str, renamed: str
) -> None:
    """Name the missing region boundary instead of passing or raising a bare error."""
    root = stage(tmp_path, source=replace(anchor, renamed))
    with pytest.raises(ValueError, match="update tests/zvkt_vtox_projection.py"):
        check_projection(root)


def test_offhead_projection_keeps_comment_markers_in_strings_as_text(
    tmp_path: Path,
) -> None:
    """Reject code that hides between comment markers written inside strings."""
    root = stage(
        tmp_path,
        source=replace(
            '(* keep = "true" *) logic ov_hazard;',
            '(* keep = "true/*" *) initial assume (1\'b0);\n'
            '  (* keep = "*/" *) logic ov_hazard;',
        ),
    )
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(root)


def test_offhead_projection_ignores_commented_out_copies(tmp_path: Path) -> None:
    """Compare the live definitions, not a commented-out copy placed before them."""
    source = (ROOT / SOURCE).read_text()
    function = re.search(
        r"^  function automatic logic is_younger\(.*?endfunction\n",
        source,
        re.M | re.S,
    )
    assert function is not None
    live = function.group()

    def decoy(text: str) -> str:
        changed = live.replace("(entry_tag > flush_tag)", "(entry_tag < flush_tag)")
        assert changed != live
        return text.replace(live, f"/*\n{live}*/\n{changed}", 1)

    with pytest.raises(ValueError, match="projection differs"):
        check_projection(stage(tmp_path, source=decoy))

    banner = "// Head MMU & Vector Memory Unit"
    region = "localparam int unsigned Blocks = VLEN / 64;"

    def decoy_region(text: str) -> str:
        text = replace(
            "assign ov_idle_admit = (ov_state_q == OV_IDLE) && ov_next_ready;",
            "assign ov_idle_admit = (ov_state_q == OV_IDLE) || ov_next_ready;",
        )(text)
        fake = f"/*\n  {region}\n  // ---\n  {banner}\n*/\n"
        return text.replace(f"  {region}", f"{fake}  {region}", 1)

    other = tmp_path / "region"
    other.mkdir()
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(stage(other, source=decoy_region))


def test_offhead_projection_treats_synthesis_directives_as_code(
    tmp_path: Path,
) -> None:
    """Reject a transition that a directive comment removes from synthesis."""
    root = stage(
        tmp_path,
        source=replace(
            "OV_CAP_MV: ov_state_q <= OV_OUT;",
            "// synopsys translate_off\n"
            "OV_CAP_MV: ov_state_q <= OV_OUT;\n"
            "// synopsys translate_on",
        ),
    )
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(root)
