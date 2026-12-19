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

"""Validate the production-source region used by the off-head proof."""

from pathlib import Path
import re

# Lexical tokens of SystemVerilog, as far as this region needs them. Strings come
# first so that comment markers inside them stay text, then comments, then tokens.
# Operators are matched longest first so that adjacent operator characters cannot
# be re-split: `a && b` and `a & &b` are different programs with one character
# stream, and so are `||` and `| |`.
_LEX = re.compile(
    r'(?P<string>"(?:\\.|[^"\\\n])*")'
    r"|(?P<comment>/\*.*?\*/|//[^\n]*)"
    r"|(?P<token>[A-Za-z_$][A-Za-z0-9_$]*|[0-9]+"
    r"|<<<=|>>>=|<->|===|!==|==\?|!=\?|<<<|>>>|<<=|>>="
    r"|\*\*|<=|>=|==|!=|&&|\|\||<<|>>|\+:|-:|~&|~\||~\^|\^~|->|::|\+\+|--"
    r"|[-+*/%&|^]=|\S)",
    re.DOTALL,
)
# Strings and comments alone, for blanking comments without touching anything else.
_LEX_COMMENTS = re.compile(r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*', re.DOTALL)
# A comment that tells a synthesis tool what to skip or keep is part of the program.
_DIRECTIVE = re.compile(
    r"(?://|/\*)\s*(?:synopsys|synthesis|pragma|cadence|ambit|slang|yosys)\b", re.I
)
# Tokens of context shown on each side of the first difference.
_BEFORE, _AFTER = 4, 8


def _tokens(text: str) -> list[str]:
    """Tokenize ``text``: layout and ordinary comments vanish, strings stay whole."""
    found = []
    for match in _LEX.finditer(text):
        if match.lastgroup != "comment":
            found.append(match.group())
        elif _DIRECTIVE.match(match.group()):
            found.append(" ".join(match.group().split()))
    return found


def _blank_comments(text: str, keep_line_comments: bool) -> str:
    """Blank out comments, never strings, without moving any other character."""

    def blank(match: re.Match[str]) -> str:
        found = match.group()
        if found[0] == '"' or (keep_line_comments and found.startswith("//")):
            return found
        return re.sub(r"[^\n]", " ", found)

    return _LEX_COMMENTS.sub(blank, text)


def _production_region(source: str) -> str:
    """Return the source the proof projection must reproduce.

    The anchors are declaration prefixes, not whole statements, so an edit to a
    statement shows up as a token difference rather than a missing anchor. They are
    found in text whose comments are blanked, so commented-out code cannot stand in
    for the live definitions.
    """
    code = _blank_comments(source, keep_line_comments=False)
    spans = []
    for name in ("aligned_group_parts", "is_younger"):
        match = re.search(rf"^  function automatic [^\n]*\b{name}\(", code, re.M)
        if match is None:
            raise ValueError(
                f"vec_unit.sv has no function {name}; update "
                "tests/zvkt_vtox_projection.py and formal/zvkt_vtox_body.svh"
            )
        stop = code.find("endfunction", match.end())
        if stop < 0:
            raise ValueError(f"vec_unit.sv: function {name} has no endfunction")
        spans.append(source[match.start() : stop + len("endfunction")])
    region = re.search(r"^  localparam int unsigned Blocks\b", code, re.M)
    if region is None:
        raise ValueError(
            "vec_unit.sv has no `localparam int unsigned Blocks`, the start of the "
            "off-head region; update tests/zvkt_vtox_projection.py"
        )
    # The banner that ends the region is itself a pair of line comments.
    banner = re.search(
        r"^[ \t]*// -+[ \t]*\n[ \t]*// Head MMU & Vector Memory Unit",
        _blank_comments(source, keep_line_comments=True)[region.start() :],
        re.M,
    )
    if banner is None:
        raise ValueError(
            "vec_unit.sv: the 'Head MMU & Vector Memory Unit' banner that ends the "
            "off-head region is gone; update tests/zvkt_vtox_projection.py"
        )
    spans.append(source[region.start() : region.start() + banner.start()])
    return "\n".join(spans)


def check_projection(root: Path) -> None:
    """Reject any executable change between the source and the proof region.

    Layout and ordinary comments are ignored; synthesis directives in comments and
    string contents are not. Any other difference, in either file, raises
    ValueError naming the first differing token.
    """
    source = (root / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv").read_text()
    want = _tokens(_production_region(source))
    have = _tokens((root / "formal/zvkt_vtox_body.svh").read_text())
    if have == want:
        return
    index = next(
        (i for i, pair in enumerate(zip(want, have)) if pair[0] != pair[1]),
        min(len(want), len(have)),
    )

    def context(tokens: list[str]) -> str:
        shown = " ".join(tokens[max(0, index - _BEFORE) : index + _AFTER])
        return shown or "<end of region>"

    raise ValueError(
        f"Off-head source projection differs from vec_unit.sv at token {index}: "
        f"vec_unit.sv has `{context(want)}`, formal/zvkt_vtox_body.svh has "
        f"`{context(have)}`; make the projection match the production region"
    )
