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

from zvkt_vtox_projection import (
    _lex,
    _localparam_declarations,
    check_projection,
    instantiates,
)

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
PROJECTION = "formal/zvkt_vtox_body.svh"


@pytest.mark.parametrize(
    "declaration",
    [
        "function leaf fn(input logic a);",
        "function automatic leaf fn(input logic a);",
        "function static leaf fn(input logic a);",
        "function automatic\n /* return type */ leaf #(.W(f(2))) fn(input logic a);",
        "function static pkg::leaf #(4) fn(input logic a);",
        "function leaf #(4)::word_t fn(input logic a);",
        # Malformed task and typedef headers can also have the port-list shape.
        "task static leaf fn(input logic a);",
        "typedef leaf alias_t(input logic a);",
    ],
)
def test_instance_scan_skips_declaration_headers(declaration: str) -> None:
    """Skip an instance-shaped candidate when its name is part of a declaration."""
    assert not instantiates([token.text for token in _lex(declaration)], "leaf")


@pytest.mark.parametrize(
    "source",
    [
        "leaf u (.a(a));",
        "leaf #(.W(f(2))) u (.a(a));",
        "leaf u [0:1][1:0] (.a(a));",
        "function static leaf fn(input logic a); return a; endfunction\n"
        "leaf #(.W(f(2))) u [0:1][1:0] (.a(a));",
    ],
)
def test_instance_scan_finds_module_instances(source: str) -> None:
    """Accept instances with parameters, arrays or a preceding function declaration."""
    assert instantiates([token.text for token in _lex(source)], "leaf")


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
        "OV_CAP_MV, OV_REDUCE: ov_next = OV_OUT;",
        "OV_CAP_MV, OV_REDUCE: ov_next = xr_data[0] ? OV_OUT : OV_CAP_MV;",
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
        "ov_complete.value = riscv_pkg::ValW'(ov_res_q);",
        "ov_complete.value = riscv_pkg::ValW'(ov_res_q + 64'd1);",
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
            "OV_CAP_MV, OV_REDUCE: ov_next = OV_OUT;",
            "// synopsys translate_off\n"
            "OV_CAP_MV, OV_REDUCE: ov_next = OV_OUT;\n"
            "// synopsys translate_on",
        ),
    )
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(root)


def _live_helper(name: str) -> str:
    """Return the text of one helper function as production declares it."""
    source = (ROOT / SOURCE).read_text()
    found = re.search(
        rf"^  function automatic [^\n]*\b{name}\(.*?^  endfunction\n",
        source,
        re.M | re.S,
    )
    assert found is not None
    return found.group()


# Each anchored declaration: its live text, a copy with an executable edit, and the
# prefix the checker finds it by.
_REGION_LINE = "  localparam int unsigned Blocks = VLEN / 64;\n"
DECLARATIONS = {
    "is_younger": (
        _live_helper("is_younger"),
        _live_helper("is_younger").replace(
            "function automatic logic is_younger(", "function automatic bit is_younger("
        ),
        "function automatic logic is_younger(",
    ),
    "aligned_group_parts": (
        _live_helper("aligned_group_parts"),
        _live_helper("aligned_group_parts").replace(
            "reg_idx[4:3] == base[4:3]", "reg_idx[4:2] == base[4:2]"
        ),
        "function automatic logic [3:0] aligned_group_parts(",
    ),
    "region_start": (
        _REGION_LINE,
        _REGION_LINE.replace("VLEN / 64", "VLEN / 32"),
        "localparam int unsigned Blocks",
    ),
}


@pytest.mark.parametrize("anchor", sorted(DECLARATIONS))
def test_offhead_projection_rejects_an_inactive_duplicate_declaration(
    tmp_path: Path, anchor: str
) -> None:
    """Refuse the original kept under an inactive `ifdef beside an edited copy."""
    live, changed, _ = DECLARATIONS[anchor]
    assert changed != live
    decoy = f"`ifdef FROST_PROJECTION_REVIEW_UNUSED\n{live}`else\n{changed}`endif\n"
    root = stage(tmp_path, source=replace(live, decoy))
    with pytest.raises(ValueError, match=r"declares .* 2 times \(lines \d+, \d+\)"):
        check_projection(root)


@pytest.mark.parametrize(
    "opener", ["`ifdef FROST_PROJECTION_REVIEW_UNUSED", "`ifndef SYNTHESIS"]
)
@pytest.mark.parametrize("anchor", sorted(DECLARATIONS))
def test_offhead_projection_rejects_a_declaration_inside_a_conditional(
    tmp_path: Path, anchor: str, opener: str
) -> None:
    """Refuse a single declaration whose branch the text cannot tell is live."""
    live = DECLARATIONS[anchor][0]
    root = stage(tmp_path, source=replace(live, f"{opener}\n{live}`endif\n"))
    with pytest.raises(ValueError, match="inside a conditional-compilation block"):
        check_projection(root)


def test_offhead_projection_allows_balanced_conditionals_before_a_declaration(
    tmp_path: Path,
) -> None:
    """Count only the conditionals still open at the declaration."""
    live, _, _ = DECLARATIONS["is_younger"]
    guarded = "`ifdef FROST_PROJECTION_REVIEW_UNUSED\n  logic unused_q;\n`endif\n"
    check_projection(stage(tmp_path, source=replace(live, guarded + live)))


def _relayout(anchor: str, how: str) -> str:
    """Return the live text of ``anchor`` with its layout changed, tokens kept."""
    live, _, prefix = DECLARATIONS[anchor]
    if how == "declaration_line_only":
        return "  " + live
    if how == "deeper":
        return "".join(
            "  " + line if line.strip() else line for line in live.splitlines(True)
        )
    if how == "tabs":
        return "".join(
            "\t" + line.lstrip(" ") if line.strip() else line
            for line in live.splitlines(True)
        )
    spaced = prefix.replace(" ", "   ").replace("(", "\n    (")
    return live.replace(prefix, spaced, 1)


@pytest.mark.parametrize("how", ["declaration_line_only", "deeper", "tabs", "spacing"])
@pytest.mark.parametrize("anchor", sorted(DECLARATIONS))
def test_offhead_projection_ignores_indentation_and_declaration_spacing(
    tmp_path: Path, anchor: str, how: str
) -> None:
    """Accept a declaration indented or spaced differently with no token change."""
    live = DECLARATIONS[anchor][0]
    check_projection(stage(tmp_path, source=replace(live, _relayout(anchor, how))))


def test_offhead_projection_still_flags_an_edit_made_while_reindenting(
    tmp_path: Path,
) -> None:
    """Keep comparing tokens after a reindent: a changed term still differs."""
    live = DECLARATIONS["is_younger"][0]
    edited = _relayout("is_younger", "deeper").replace(
        "(entry_tag > flush_tag)", "(entry_tag < flush_tag)"
    )
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(stage(tmp_path, source=replace(live, edited)))


def _attributed(text: str) -> str:
    """Return ``text`` with an attribute in front of its first token."""
    return "  (* keep = 1 *) " + text.lstrip(" ")


def test_offhead_projection_rejects_an_original_hidden_behind_a_macro_body(
    tmp_path: Path,
) -> None:
    """Refuse an inactive original whose `ifdef is balanced by a macro body's `endif.

    The live copy sits in the `else branch with another result type and an attribute
    before its keyword, which a search for lines that start with `function` skips.
    """
    live, changed, _ = DECLARATIONS["is_younger"]
    decoy = (
        "`define FROST_PROJECTION_REVIEW_UNUSED_CLOSE `endif\n"
        "`ifdef FROST_PROJECTION_REVIEW_UNSET\n"
        f"{live}`else\n{_attributed(changed)}`endif\n"
    )
    with pytest.raises(ValueError, match="declares function is_younger 2 times"):
        check_projection(stage(tmp_path, source=replace(live, decoy)))


def test_offhead_projection_rejects_an_original_in_a_false_generate_branch(
    tmp_path: Path,
) -> None:
    """Refuse an original kept in a false generate branch beside an edited live copy."""
    live, changed, _ = DECLARATIONS["is_younger"]
    decoy = f"  if (1'b0) begin : review_decoy\n{live}  end\n{_attributed(changed)}"
    with pytest.raises(ValueError, match="declares function is_younger 2 times"):
        check_projection(stage(tmp_path, source=replace(live, decoy)))


def test_offhead_projection_counts_a_declaration_with_a_struct_return_type(
    tmp_path: Path,
) -> None:
    """Find a second declaration whose return type holds a `;` of its own."""
    live = DECLARATIONS["is_younger"][0]
    hidden = (
        "  function automatic struct packed { logic a; } is_younger("
        "input logic [TagW-1:0] entry_tag);\n    is_younger.a = 1'b0;\n  endfunction\n"
    )
    with pytest.raises(ValueError, match="declares function is_younger 2 times"):
        check_projection(stage(tmp_path, source=replace(live, live + hidden)))


def test_offhead_projection_counts_a_localparam_in_a_declarator_list(
    tmp_path: Path,
) -> None:
    """Find a second `Blocks` declared after another declarator in one statement."""
    live = DECLARATIONS["region_start"][0]
    other = "  localparam int unsigned Other = 1, Blocks = VLEN / 32;\n"
    with pytest.raises(ValueError, match="declares localparam Blocks .* 2 times"):
        check_projection(stage(tmp_path, source=replace(live, live + other)))


UNSPLIT = {
    # A control character ends a `//` comment in some tools and not in others.
    "carriage_return": ("// note\rfunction automatic logic is_younger();\n", "control"),
    "form_feed": ("\f", "control"),
    "vertical_tab": ("\v", "control"),
    # An escaped identifier may hold `//` or `/*`, so the text after it is code.
    "escaped_identifier": ("wire \\hidden// ;\n", "backslash outside a string"),
    "escaped_block_comment": ("wire \\hidden/* ;\n", "backslash outside a string"),
    "continued_line": ("wire a = b \\\n  | c;\n", "backslash outside a string"),
}


@pytest.mark.parametrize("where", ["source", "projection"])
@pytest.mark.parametrize("kind", sorted(UNSPLIT))
def test_offhead_projection_refuses_text_that_tools_may_split_differently(
    tmp_path: Path, where: str, kind: str
) -> None:
    """Refuse a control character or an escaped identifier in either file."""
    payload, failure = UNSPLIT[kind]
    edits: dict[str, Callable[[str], str]] = {
        "source": replace("module vec_unit #(", payload + "module vec_unit #("),
        "projection": lambda text: payload + text,
    }
    with pytest.raises(ValueError, match=failure):
        check_projection(stage(tmp_path, **{where: edits[where]}))


def test_offhead_projection_accepts_a_backslash_in_a_string_or_comment(
    tmp_path: Path,
) -> None:
    """Read a backslash that sits where it cannot start an escaped identifier."""
    payload = '// a\\b and "c\\d" in a comment\n/* e\\f */\n'
    check_projection(
        stage(
            tmp_path,
            source=replace("module vec_unit #(", payload + "module vec_unit #("),
        )
    )


def test_offhead_projection_stops_a_header_localparam_at_the_end_of_the_list() -> None:
    """Do not count a `localparam` in the parameter port list as a later `Blocks`."""
    source = (
        "module m #(localparam int unsigned Other = 1) (input logic a);\n"
        "  localparam int unsigned Blocks = 2;\n"
        "endmodule\n"
    )
    tokens = _lex(source)
    found = _localparam_declarations(tokens, "Blocks")
    assert [tokens[index].start for index in found] == [source.index("localparam", 40)]


def test_offhead_projection_counts_a_declaration_below_the_region(
    tmp_path: Path,
) -> None:
    """Count a copy declared after the banner as well: it is still a second one."""
    live, changed, _ = DECLARATIONS["is_younger"]
    banner = "  // Head MMU & Vector Memory Unit\n"
    with pytest.raises(ValueError, match="declares function is_younger 2 times"):
        check_projection(stage(tmp_path, source=replace(banner, banner + changed)))


@pytest.mark.parametrize("how", ["declaration_line_only", "deeper", "tabs", "spacing"])
def test_offhead_projection_ignores_layout_of_the_region_start(
    tmp_path: Path, how: str
) -> None:
    """Accept the region's first statement laid out differently, with no token change."""
    live = DECLARATIONS["region_start"][0]
    check_projection(
        stage(tmp_path, source=replace(live, _relayout("region_start", how)))
    )


# Each anchor and the text right before it, so that the two can share a line.
JOINED = {
    "aligned_group_parts": (
        "  endfunction\n\n  function automatic logic [3:0] aligned_group_parts(",
        "  endfunction function automatic logic [3:0] aligned_group_parts(",
    ),
    "is_younger": (
        "riscv_pkg::ReorderBufferDepth;\n\n  function automatic logic is_younger(",
        "riscv_pkg::ReorderBufferDepth; function automatic logic is_younger(",
    ),
    "region_start": (
        "  end\n\n  // " + "-" * 74 + "\n"
        "  // Off-head vector-to-scalar execution (vmv.x.s, vfmv.f.s, vcpop.m, vfirst.m)\n"
        "  // " + "-" * 74 + "\n  localparam int unsigned Blocks",
        "  end localparam int unsigned Blocks",
    ),
}


@pytest.mark.parametrize("anchor", sorted(JOINED))
def test_offhead_projection_accepts_a_declaration_on_the_line_of_the_previous_item(
    tmp_path: Path, anchor: str
) -> None:
    """Accept a layout-only change that moves a declaration onto the line before it."""
    before, after = JOINED[anchor]
    check_projection(stage(tmp_path, source=replace(before, after)))


@pytest.mark.parametrize("layout", ["same_line", "own_line"])
@pytest.mark.parametrize("anchor", sorted(DECLARATIONS))
def test_offhead_projection_compares_an_attribute_before_a_declaration(
    tmp_path: Path, anchor: str, layout: str
) -> None:
    """Treat an attribute before the keyword as compared text, not as nothing."""
    live = DECLARATIONS[anchor][0]
    attribute = "  (* keep = 1 *)"
    edited = (
        attribute + " " + live.lstrip(" ")
        if layout == "same_line"
        else attribute + "\n" + live
    )
    with pytest.raises(ValueError, match="projection differs"):
        check_projection(stage(tmp_path, source=replace(live, edited)))


# Constructs that hold a declaration without making it live: the text before and after
# it, and the construct the reader names as its innermost scope.
WRAPPERS = {
    "generate_if": ("  if (1'b1) begin : review_wrap\n", "  end\n", "begin"),
    "generate_for": (
        "  for (genvar g = 0; g < 1; g++) begin : review_wrap\n",
        "  end\n",
        "begin",
    ),
    "generate_region": ("  generate\n", "  endgenerate\n", "generate"),
    "generate_case": ("  case (1'b1)\n    1'b1:\n", "  endcase\n", "case"),
}


@pytest.mark.parametrize("wrapper", sorted(WRAPPERS))
@pytest.mark.parametrize("anchor", sorted(DECLARATIONS))
def test_offhead_projection_rejects_a_declaration_inside_a_block(
    tmp_path: Path, anchor: str, wrapper: str
) -> None:
    """Refuse a lone declaration in a generate or other block: its branch may be dead."""
    live = DECLARATIONS[anchor][0]
    opening, closing, innermost = WRAPPERS[wrapper]
    root = stage(tmp_path, source=replace(live, opening + live + closing))
    with pytest.raises(ValueError, match=rf"declares .* inside `{innermost}`"):
        check_projection(root)


@pytest.mark.parametrize(
    "prefix",
    ["if (1'b1)", "else", "for (genvar g = 0; g < 1; g++)", 'import "DPI-C"'],
)
@pytest.mark.parametrize("anchor", sorted(DECLARATIONS))
def test_offhead_projection_rejects_a_declaration_that_is_the_body_of_a_statement(
    tmp_path: Path, anchor: str, prefix: str
) -> None:
    """Refuse a declaration that follows `if`, `else` or `for` instead of starting an item."""
    live = DECLARATIONS[anchor][0]
    root = stage(tmp_path, source=replace(live, f"  {prefix}\n{live}"))
    with pytest.raises(ValueError, match="in the same module item"):
        check_projection(root)


# Text that the checker cannot read, and the name its refusal quotes.
PREPROCESSOR = {
    "define": ("`define FROST_PROJECTION_REVIEW_X 1\n", "define"),
    "undef": ("`undef FROST_PROJECTION_REVIEW_X\n", "undef"),
    "include": ('`include "frost_projection_review.svh"\n', "include"),
    "macro_use": ("`FROST_PROJECTION_REVIEW_X\n", "FROST_PROJECTION_REVIEW_X"),
    "timescale": ("`timescale 1ns/1ps\n", "timescale"),
}
# Where to put it: before each anchor, inside a helper and inside the region.
_BODY = "    is_younger = (entry_tag > flush_tag)"
_REGION_BODY = "  assign ov_idle_admit = (ov_state_q == OV_IDLE) && ov_next_ready;\n"
PLACES = {
    "before_first_helper": DECLARATIONS["aligned_group_parts"][0],
    "between_helpers": DECLARATIONS["is_younger"][0],
    "before_region": DECLARATIONS["region_start"][0],
    "inside_a_helper": _BODY,
    "inside_region": _REGION_BODY,
}


@pytest.mark.parametrize("place", sorted(PLACES))
@pytest.mark.parametrize("kind", sorted(PREPROCESSOR))
def test_offhead_projection_refuses_macros_and_other_directives(
    tmp_path: Path, kind: str, place: str
) -> None:
    """Refuse a define, an undefine, an include or a macro use above the region's end."""
    inserted, word = PREPROCESSOR[kind]
    anchor = PLACES[place]
    root = stage(tmp_path, source=replace(anchor, inserted + anchor))
    with pytest.raises(ValueError, match=rf"uses `{word}\b"):
        check_projection(root)


BANNER = "  // Head MMU & Vector Memory Unit\n"
# The last lines of the module, far below the region.
TAIL = "`endif\n\nendmodule\n"
BELOW = {
    "after_the_banner": (BANNER, lambda inserted: BANNER + inserted),
    "end_of_the_module": (
        TAIL,
        lambda inserted: "`endif\n\n" + inserted + "endmodule\n",
    ),
}


@pytest.mark.parametrize("where", sorted(BELOW))
@pytest.mark.parametrize("kind", sorted(PREPROCESSOR))
def test_offhead_projection_refuses_macros_and_other_directives_below_the_region(
    tmp_path: Path, kind: str, where: str
) -> None:
    """Refuse a define, an undefine, an include or a macro use below the banner as well.

    A macro can build the name of a declaration, so the whole file is read, not only the
    text above the region's end.
    """
    inserted, word = PREPROCESSOR[kind]
    old, new = BELOW[where]
    root = stage(tmp_path, source=replace(old, new(inserted)))
    with pytest.raises(ValueError, match=rf"uses `{word}\b"):
        check_projection(root)


def test_offhead_projection_refuses_a_macro_that_names_a_helper_below_the_region(
    tmp_path: Path,
) -> None:
    """Refuse a live helper whose name a macro supplies, below the banner."""
    changed = DECLARATIONS["is_younger"][1]
    named = changed.replace(
        "function automatic bit is_younger(",
        "function automatic bit `FROST_PROJECTION_REVIEW_HELPER(",
    )
    assert named != changed
    below = (
        "`define FROST_PROJECTION_REVIEW_HELPER is_younger\n"
        + named
        + "`undef FROST_PROJECTION_REVIEW_HELPER\n"
    )
    root = stage(tmp_path, source=replace(BANNER, BANNER + below))
    with pytest.raises(ValueError, match=r"uses `define\b"):
        check_projection(root)


def test_offhead_projection_accepts_plain_edits_below_the_region(
    tmp_path: Path,
) -> None:
    """Accept ordinary declarations added below the banner: only macros and nesting matter."""
    later = "  logic frost_projection_review_late;\n  assign frost_projection_review_late = 1'b0;\n"
    check_projection(stage(tmp_path, source=replace(BANNER, BANNER + later)))


# Each conditional directive that shares its line with other text or is malformed.
BAD_DIRECTIVES = {
    "code_before": "  logic q_a; `ifdef FROST_PROJECTION_REVIEW_X\n`endif\n",
    "code_after_ifdef": "`ifdef FROST_PROJECTION_REVIEW_X logic q_a;\n`endif\n",
    "code_after_else": "`ifdef FROST_PROJECTION_REVIEW_X\n`else logic q_a;\n`endif\n",
    "code_after_endif": "`ifdef FROST_PROJECTION_REVIEW_X\n`endif logic q_a;\n",
    "no_name": "`ifdef\n`endif\n",
    "expression": "`ifdef (FROST_PROJECTION_REVIEW_X || FROST_PROJECTION_REVIEW_Y)\n`endif\n",
    "two_names": "`ifdef FROST_PROJECTION_REVIEW_X FROST_PROJECTION_REVIEW_Y\n`endif\n",
    "two_directives": "`ifdef FROST_PROJECTION_REVIEW_X `endif\n",
    "name_on_else": "`ifdef FROST_PROJECTION_REVIEW_X\n`else FROST_PROJECTION_REVIEW_Y\n`endif\n",
    "gap": "` ifdef FROST_PROJECTION_REVIEW_X\n`endif\n",
}


@pytest.mark.parametrize("kind", sorted(BAD_DIRECTIVES))
def test_offhead_projection_refuses_a_conditional_directive_that_shares_its_line(
    tmp_path: Path, kind: str
) -> None:
    """Refuse a conditional directive with other text on its line, before a declaration."""
    live = DECLARATIONS["is_younger"][0]
    root = stage(tmp_path, source=replace(live, BAD_DIRECTIVES[kind] + live))
    with pytest.raises(ValueError, match="must stand alone|uses a backtick"):
        check_projection(root)


@pytest.mark.parametrize("kind", ["else", "elsif FROST_PROJECTION_REVIEW_X", "endif"])
def test_offhead_projection_refuses_a_conditional_that_closes_nothing(
    tmp_path: Path, kind: str
) -> None:
    """Refuse an `else, `elsif or `endif with no open conditional."""
    live = DECLARATIONS["is_younger"][0]
    root = stage(tmp_path, source=replace(live, f"`{kind}\n{live}"))
    with pytest.raises(ValueError, match="closes no open conditional"):
        check_projection(root)


def test_offhead_projection_accepts_a_balanced_conditional_chain_before_a_declaration(
    tmp_path: Path,
) -> None:
    """Accept `ifdef, `elsif, `else and `endif, each alone on its line, before an anchor."""
    live = DECLARATIONS["is_younger"][0]
    chain = (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  logic q_a;\n"
        "`elsif FROST_PROJECTION_REVIEW_Y\n  logic q_b;\n"
        "`else\n  logic q_c;\n`endif\n"
    )
    check_projection(stage(tmp_path, source=replace(live, chain + live)))


@pytest.mark.parametrize("place", ["inside_a_helper", "inside_region"])
def test_offhead_projection_refuses_a_conditional_inside_the_compared_text(
    tmp_path: Path, place: str
) -> None:
    """Refuse even a balanced conditional inside a compared span: its branch is unread."""
    anchor = PLACES[place]
    inserted = "`ifdef FROST_PROJECTION_REVIEW_X\n  logic q_a;\n`endif\n"
    root = stage(tmp_path, source=replace(anchor, inserted + anchor))
    with pytest.raises(ValueError, match=r"uses `ifdef\b"):
        check_projection(root)


@pytest.mark.parametrize(
    "stray, message",
    [("  end\n", "does not close"), ("  begin\n", "does not close `begin`")],
)
def test_offhead_projection_fails_closed_when_the_block_structure_is_lost(
    tmp_path: Path, stray: str, message: str
) -> None:
    """Refuse a source whose blocks the reader cannot match, rather than guess."""
    live = DECLARATIONS["is_younger"][0]
    with pytest.raises(ValueError, match=message):
        check_projection(stage(tmp_path, source=replace(live, stray + live)))


# The helper inside a false generate block, whose `begin` an `end` that only one branch of
# a conditional supplies closes in the raw text. With the macro undefined, the helper is
# in the false block; with it defined, at module level. Both layouts balance overall.
EARLY_CLOSE_BEFORE = (
    "  if (1'b0) begin : review_decoy\n"
    "`ifdef FROST_PROJECTION_REVIEW_EARLY_CLOSE\n"
    "  end\n"
    "`endif\n"
)
EARLY_CLOSE_AFTER = (
    "`ifdef FROST_PROJECTION_REVIEW_EARLY_CLOSE\n"
    "  if (1'b0) begin : review_empty\n"
    "`endif\n"
    "  end\n"
)


def test_offhead_projection_rejects_a_helper_in_a_false_generate_behind_a_branch_end(
    tmp_path: Path,
) -> None:
    """Refuse a conditional `end` that closes a block opened outside its branch."""
    live = DECLARATIONS["is_younger"][0]
    source = replace(live, EARLY_CLOSE_BEFORE + live + EARLY_CLOSE_AFTER)
    with pytest.raises(
        ValueError, match="`end` closes `begin`.*opened outside the conditional branch"
    ):
        check_projection(stage(tmp_path, source=source))


def test_offhead_projection_rejects_the_branch_end_with_a_macro_named_live_helper(
    tmp_path: Path,
) -> None:
    """Refuse the whole probe: the original in a false generate, the edit named by a macro.

    The unchanged helper sits in a false generate block unless the macro is defined,
    and the edited one, declared under a macro name below the banner, is the live one.
    Either half alone is refused as well.
    """
    live, changed, _ = DECLARATIONS["is_younger"]
    named = changed.replace(
        "function automatic bit is_younger(",
        "function automatic bit `FROST_PROJECTION_REVIEW_HELPER(",
    )
    below = (
        "`define FROST_PROJECTION_REVIEW_HELPER is_younger\n"
        + named
        + "`undef FROST_PROJECTION_REVIEW_HELPER\n"
    )

    def both(text: str) -> str:
        text = replace(live, EARLY_CLOSE_BEFORE + live + EARLY_CLOSE_AFTER)(text)
        return replace(BANNER, BANNER + below)(text)

    with pytest.raises(ValueError, match="opened outside the conditional branch"):
        check_projection(stage(tmp_path, source=both))
    macro = tmp_path / "macro"
    macro.mkdir()
    with pytest.raises(ValueError, match=r"uses `define\b"):
        check_projection(stage(macro, source=replace(BANNER, BANNER + below)))


# A conditional whose branches do not each open and close their own constructs, as the
# text before and after the live helper, and what the check reports. The first four
# keep the raw text balanced overall, so a reader that follows only the raw nesting
# accepts them.
BRANCH_LAYOUTS = {
    "branch_opens_a_block": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  if (1'b1) begin : review_open\n`endif\n",
        "`ifdef FROST_PROJECTION_REVIEW_X\n  end\n`endif\n",
        r"leaves `begin` from line \d+ open",
    ),
    "branch_closes_a_block_opened_outside": (
        "  if (1'b1) begin : review_open\n"
        "`ifdef FROST_PROJECTION_REVIEW_X\n  end\n`endif\n",
        "`ifdef FROST_PROJECTION_REVIEW_X\n  if (1'b1) begin : review_open\n`endif\n"
        "  end\n",
        "`end` closes `begin` from line .* opened outside the conditional branch",
    ),
    "elsif_branch_closes_a_block_opened_outside": (
        "  if (1'b1) begin : review_open\n"
        "`ifdef FROST_PROJECTION_REVIEW_X\n`elsif FROST_PROJECTION_REVIEW_Y\n  end\n"
        "`endif\n",
        "`ifdef FROST_PROJECTION_REVIEW_X\n  if (1'b1) begin : review_open\n`endif\n"
        "  end\n",
        "`end` closes `begin` from line .* opened outside the conditional branch",
    ),
    "else_branch_opens_a_block": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n`else\n  if (1'b1) begin : review_open\n"
        "`endif\n",
        "  end\n",
        r"leaves `begin` from line \d+ open",
    ),
    "generate_region_split": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  generate\n`endif\n",
        "`ifdef FROST_PROJECTION_REVIEW_X\n  endgenerate\n`endif\n",
        r"leaves `generate` from line \d+ open",
    ),
    "function_split": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "  function automatic logic frost_projection_review_f(input logic a);\n`endif\n",
        "`ifdef FROST_PROJECTION_REVIEW_X\n  endfunction\n`endif\n",
        r"leaves `function` from line \d+ open",
    ),
    "case_split": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  case (1'b1)\n`endif\n",
        "`ifdef FROST_PROJECTION_REVIEW_X\n  endcase\n`endif\n",
        r"leaves `case` from line \d+ open",
    ),
    "parenthesis_split": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "  localparam int unsigned frost_projection_review_p = (1 +\n"
        "`endif\n      3);\n",
        "",
        r"leaves `\(` from line \d+ open",
    ),
    "inner_branch_opens_a_block": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n`ifdef FROST_PROJECTION_REVIEW_Y\n"
        "  if (1'b1) begin : review_open\n`endif\n`endif\n",
        "  end\n",
        r"leaves `begin` from line \d+ open",
    ),
    "module_boundary_inside_a_branch": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  endmodule\n  module review_split;\n`endif\n",
        "",
        "`endmodule` closes `module` from line .* opened outside the conditional branch",
    ),
}


@pytest.mark.parametrize("layout", sorted(BRANCH_LAYOUTS))
def test_offhead_projection_rejects_a_conditional_branch_that_does_not_close_its_own_blocks(
    tmp_path: Path, layout: str
) -> None:
    """Refuse a branch that closes what it did not open or leaves something open.

    The nesting of a declaration would then depend on which branch the tools compile,
    which the text cannot tell.
    """
    before, after, failure = BRANCH_LAYOUTS[layout]
    live = DECLARATIONS["is_younger"][0]
    root = stage(tmp_path, source=replace(live, before + live + after))
    with pytest.raises(ValueError, match=failure):
        check_projection(root)


def test_offhead_projection_accepts_branches_that_close_their_own_blocks(
    tmp_path: Path,
) -> None:
    """Accept every branch of a conditional, nested or not, that is balanced on its own."""
    live = DECLARATIONS["is_younger"][0]
    balanced = (
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "  if (1'b1) begin : review_a\n    logic review_q;\n  end\n"
        "`elsif FROST_PROJECTION_REVIEW_Y\n"
        "`ifndef FROST_PROJECTION_REVIEW_Z\n"
        "  generate\n    if (1'b1) begin : review_b\n      logic review_q;\n    end\n"
        "  endgenerate\n"
        "`endif\n"
        "`else\n"
        "  localparam int unsigned review_p = (1 + (2 + 3));\n"
        "`endif\n"
    )
    check_projection(stage(tmp_path, source=replace(live, balanced + live)))


# With the macro defined the helper after this conditional is the whole body of the bare
# generate `if`, which is false. Undefined, the other branch's `;` leaves the helper an
# item of its own. No block is open at either end of a branch, so only the item that the
# text had begun tells the branches apart.
BARE_GENERATE_BRANCH = (
    "`ifdef FROST_PROJECTION_REVIEW_BARE_GENERATE\n"
    "  if (1'b0)\n"
    "`else\n"
    "  localparam logic frost_projection_review_layout = 1'b0;\n"
    "`endif\n"
)


def test_offhead_projection_rejects_a_helper_behind_a_conditional_bare_generate_if(
    tmp_path: Path,
) -> None:
    """Refuse a branch that leaves `if (cond)` open while another branch ends an item."""
    live = DECLARATIONS["is_younger"][0]
    root = stage(tmp_path, source=replace(live, BARE_GENERATE_BRANCH + live))
    with pytest.raises(
        ValueError,
        match=r"`else comes after `if \(.*\)` in the middle of a module item",
    ):
        check_projection(root)


# Conditional directives that come inside a module item, as the text before the helper
# and what the check reports: a branch that leaves an item open at its end, and an item
# that every branch finishes but that began before the conditional.
HALF_ITEMS = {
    "bare_generate_if_in_the_last_branch": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "  localparam logic frost_projection_review_layout = 1'b0;\n"
        "`else\n  if (1'b0)\n`endif\n",
        r"`endif comes after `if ",
    ),
    "bare_generate_if_before_an_elsif": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  if (1'b0)\n"
        "`elsif FROST_PROJECTION_REVIEW_Y\n"
        "  localparam logic frost_projection_review_layout = 1'b0;\n`endif\n",
        r"`elsif comes after `if ",
    ),
    "bare_generate_if_with_no_other_branch": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  if (1'b0)\n`endif\n",
        r"`endif comes after `if ",
    ),
    "bare_generate_for": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n  for (genvar g = 0; g < 1; g++)\n"
        "`else\n  localparam logic frost_projection_review_layout = 1'b0;\n`endif\n",
        r"`else comes after `for ",
    ),
    "item_begun_before_an_ifdef": (
        "  localparam int unsigned frost_projection_review_p =\n"
        "`ifdef FROST_PROJECTION_REVIEW_X\n      1;\n`else\n      2;\n`endif\n",
        r"`ifdef comes after `localparam int unsigned frost_projection_review_p =",
    ),
    "item_begun_before_an_ifndef": (
        "  localparam int unsigned frost_projection_review_p =\n"
        "`ifndef FROST_PROJECTION_REVIEW_X\n      1;\n`else\n      2;\n`endif\n",
        r"`ifndef comes after `localparam ",
    ),
    "item_finished_after_the_conditional": (
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "  localparam int unsigned frost_projection_review_p =\n"
        "`else\n"
        "  localparam int unsigned frost_projection_review_p = 2 +\n"
        "`endif\n      1;\n",
        r"`else comes after `localparam ",
    ),
}


@pytest.mark.parametrize("layout", sorted(HALF_ITEMS))
def test_offhead_projection_rejects_a_conditional_directive_inside_a_module_item(
    tmp_path: Path, layout: str
) -> None:
    """Refuse a conditional directive that comes after part of a module item.

    One branch may leave the item open for the text after the conditional to finish, so
    under some defines the helper is part of the item before it.
    """
    before, failure = HALF_ITEMS[layout]
    live = DECLARATIONS["is_younger"][0]
    root = stage(tmp_path, source=replace(live, before + live))
    with pytest.raises(
        ValueError, match=failure + r".*` in the middle of a module item"
    ):
        check_projection(root)


def test_offhead_projection_accepts_conditionals_between_whole_items(
    tmp_path: Path,
) -> None:
    """Accept a bare generate `if`, a labelled block and a block's own statements.

    Each branch holds whole items, and a directive inside a block is the block's own
    business: only the module's items have to be whole around a conditional.
    """
    live = DECLARATIONS["is_younger"][0]
    whole = (
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "  if (1'b0) logic frost_projection_review_q;\n"
        "`else\n"
        "  logic frost_projection_review_q;\n"
        "`endif\n"
        "  if (1'b1) begin : frost_projection_review_a\n"
        "    logic frost_projection_review_r;\n"
        "  end : frost_projection_review_a\n"
        "`ifndef FROST_PROJECTION_REVIEW_Y\n"
        "  always_comb begin\n"
        "    frost_projection_review_s =\n"
        "`ifdef FROST_PROJECTION_REVIEW_X\n"
        "        1'b0;\n"
        "`else\n"
        "        1'b1;\n"
        "`endif\n"
        "  end\n"
        "`endif\n"
    )
    check_projection(stage(tmp_path, source=replace(live, whole + live)))


def test_offhead_projection_refuses_a_conditional_that_is_never_closed(
    tmp_path: Path,
) -> None:
    """Refuse an `ifdef at the end of the file that no `endif closes."""
    root = stage(
        tmp_path, source=lambda text: text + "`ifdef FROST_PROJECTION_REVIEW_X\n"
    )
    with pytest.raises(ValueError, match="`ifdef has no `endif"):
        check_projection(root)


# Text that gives the file a second module or puts something outside its one module, and
# what the check reports.
MODULE_LAYOUTS = {
    "second_module_below": (
        lambda text: text + "\nmodule frost_projection_review_other;\nendmodule\n",
        "declares module frost_projection_review_other beside another module",
    ),
    "second_module_in_a_conditional": (
        lambda text: (
            text + "\n`ifdef FROST_PROJECTION_REVIEW_X\n"
            "module frost_projection_review_other;\nendmodule\n`endif\n"
        ),
        "declares module frost_projection_review_other inside a block or a "
        "conditional-compilation block",
    ),
    "module_inside_the_module": (
        replace(
            DECLARATIONS["is_younger"][0],
            "  module frost_projection_review_inner;\n  endmodule\n"
            + DECLARATIONS["is_younger"][0],
        ),
        "declares module frost_projection_review_inner inside a block",
    ),
    "module_renamed": (
        replace("module vec_unit #(", "module frost_projection_review_unit #("),
        "has no module vec_unit",
    ),
    "text_before_the_module": (
        replace(
            "module vec_unit #(",
            "logic frost_projection_review_stray;\nmodule vec_unit #(",
        ),
        "`logic` is outside module vec_unit",
    ),
    "text_after_the_module": (
        lambda text: text + "logic frost_projection_review_stray;\n",
        "`logic` is outside module vec_unit",
    ),
    "conditional_text_after_the_module": (
        lambda text: (
            text
            + "`ifdef FROST_PROJECTION_REVIEW_X\nlogic frost_projection_review_stray;\n"
            "`endif\n"
        ),
        "`logic` is outside module vec_unit",
    ),
    "package_after_the_module": (
        lambda text: text + "package frost_projection_review_pkg;\nendpackage\n",
        "`package` is outside module vec_unit",
    ),
}


@pytest.mark.parametrize("layout", sorted(MODULE_LAYOUTS))
def test_offhead_projection_requires_one_module_and_nothing_outside_it(
    tmp_path: Path, layout: str
) -> None:
    """Refuse a second module, a renamed module and text outside the module vec_unit."""
    edit, failure = MODULE_LAYOUTS[layout]
    with pytest.raises(ValueError, match=failure):
        check_projection(stage(tmp_path, source=edit))


def test_offhead_projection_accepts_a_labelled_endmodule(tmp_path: Path) -> None:
    """Read `endmodule : name` as the end of the one module."""
    check_projection(
        stage(tmp_path, source=replace(TAIL, "`endif\n\nendmodule : vec_unit\n"))
    )


# The one include sits under `ifdef VEC_UNIT_STORE_WALK_PROOF`; each edit moves or
# replaces it.
INCLUDE = '  `include "vec_unit_store_walk_inputs.svh"\n'
INCLUDE_LAYOUTS = {
    "another_file": (
        replace(INCLUDE, '  `include "frost_projection_review.svh"\n'),
        r'uses `include "frost_projection_review.svh"',
    ),
    "unguarded": (
        replace(TAIL, "`endif\n\n" + INCLUDE + "endmodule\n"),
        r'uses `include "vec_unit_store_walk_inputs.svh"',
    ),
    "under_another_macro": (
        replace(
            TAIL,
            "`endif\n\n`ifdef FROST_PROJECTION_REVIEW_X\n"
            + INCLUDE
            + "`endif\nendmodule\n",
        ),
        r'uses `include "vec_unit_store_walk_inputs.svh"',
    ),
    "in_the_else_branch": (
        replace(
            TAIL,
            "`endif\n\n`ifdef VEC_UNIT_STORE_WALK_PROOF\n`else\n"
            + INCLUDE
            + "`endif\nendmodule\n",
        ),
        r'uses `include "vec_unit_store_walk_inputs.svh"',
    ),
    "sharing_its_line": (
        replace(
            INCLUDE, '  `include "vec_unit_store_walk_inputs.svh" logic frost_q;\n'
        ),
        r'uses `include "vec_unit_store_walk_inputs.svh"',
    ),
}


@pytest.mark.parametrize("layout", sorted(INCLUDE_LAYOUTS))
def test_offhead_projection_accepts_only_the_store_walk_include_under_its_proof_macro(
    tmp_path: Path, layout: str
) -> None:
    """Refuse any include but the proof inputs, alone on its line inside their `ifdef."""
    edit, failure = INCLUDE_LAYOUTS[layout]
    with pytest.raises(ValueError, match=failure):
        check_projection(stage(tmp_path, source=edit))
