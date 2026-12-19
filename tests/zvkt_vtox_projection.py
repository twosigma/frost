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
# Strings and comments alone, for blanking them without touching anything else.
_LEX_COMMENTS = re.compile(r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*', re.DOTALL)
# The spans are found by name, so indentation and spacing inside a declaration do
# not matter. A function header never contains a semicolon before its name.
_FUNCTION = r"^[ \t]*function\b[^;]*?\b{name}\s*\("
_REGION_START = r"^[ \t]*localparam\b[^;=]*?\bBlocks\b"
# The banner that ends the region is itself a pair of line comments.
_REGION_END = (
    r"^[ \t]*//[ \t]*-+[ \t]*\n"
    r"[ \t]*//[ \t]*Head[ \t]+MMU[ \t]*&[ \t]*Vector[ \t]+Memory[ \t]+Unit"
)
_CONDITIONAL_OPEN = re.compile(r"`(?:ifdef|ifndef)\b")
_CONDITIONAL_CLOSE = re.compile(r"`endif\b")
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


def _mask(text: str, keep_line_comments: bool) -> str:
    """Blank out strings and comments without moving any other character.

    Blanked characters become spaces and newlines stay, so a position or a line
    number in the result is the one in ``text``. Line comments survive when
    ``keep_line_comments`` is set.
    """

    def blank(match: re.Match[str]) -> str:
        found = match.group()
        if keep_line_comments and found.startswith("//"):
            return found
        return re.sub(r"[^\n]", " ", found)

    return _LEX_COMMENTS.sub(blank, text)


def _declaration(masked: str, pattern: str, what: str) -> re.Match[str]:
    """Return the one declaration ``pattern`` finds in ``masked``, if it is live.

    The proof copy follows a single declaration. A second one, such as the original
    kept under an inactive `ifdef beside an edited one in its `else, leaves the
    text unable to say which is live, and one inside any conditional block depends
    on defines this check does not evaluate. Both are rejected.
    """
    found = list(re.finditer(pattern, masked, re.M))
    lines = [masked.count("\n", 0, hit.start()) + 1 for hit in found]
    if not found:
        raise ValueError(
            f"vec_unit.sv has no {what}; update tests/zvkt_vtox_projection.py "
            "and formal/zvkt_vtox_body.svh"
        )
    if len(found) > 1:
        raise ValueError(
            f"vec_unit.sv declares {what} {len(found)} times (lines "
            f"{', '.join(map(str, lines))}); the projection follows one "
            "declaration, so keep exactly one"
        )
    before = masked[: found[0].start()]
    if len(_CONDITIONAL_OPEN.findall(before)) > len(_CONDITIONAL_CLOSE.findall(before)):
        raise ValueError(
            f"vec_unit.sv line {lines[0]} declares {what} inside a "
            "conditional-compilation block; the projection compares text and cannot "
            "tell which branch is live, so declare it unconditionally"
        )
    return found[0]


def _production_region(source: str) -> str:
    """Return the source the proof projection must reproduce.

    The anchors are declared names, not whole statements, so an edit to a statement
    shows up as a token difference rather than a missing anchor. They are found in
    text whose strings and comments are blanked, so commented-out code cannot stand
    in for the live definitions, and each must be declared exactly once outside
    conditional compilation.
    """
    code = _mask(source, keep_line_comments=False)
    spans = []
    for name in ("aligned_group_parts", "is_younger"):
        match = _declaration(code, _FUNCTION.format(name=name), f"function {name}")
        stop = re.compile(r"\bendfunction\b").search(code, match.end())
        if stop is None:
            raise ValueError(f"vec_unit.sv: function {name} has no endfunction")
        spans.append(source[match.start() : stop.end()])
    region = _declaration(
        code, _REGION_START, "localparam Blocks (the start of the off-head region)"
    )
    banner = re.search(
        _REGION_END, _mask(source, keep_line_comments=True)[region.start() :], re.M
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
