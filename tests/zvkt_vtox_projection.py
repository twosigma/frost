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

"""Validate the production-source region used by the off-head proof.

The proof keeps a copy of three spans of ``vec_unit.sv``: the helper functions
``aligned_group_parts`` and ``is_younger``, and the off-head region that starts at
``localparam ... Blocks``. The copy is compared as lexical tokens, so it stands for
the production source only if those spans are the text the tools compile. The file is
therefore read as a token stream, and it is refused unless that can be shown:

* each span's declaration is found by its name, wherever it sits on its line, and
  occurs exactly once in the file, so no copy can be mistaken for the live one;
* it is a module item of its own, directly in a module: not in a generate or other
  block, not the body of an ``if`` or ``for``, not under conditional compilation;
* an attribute written before the declaration is part of the compared text;
* the whole of ``vec_unit.sv``, above and below the region, uses no ``define``,
  ``undef`` or macro, since a macro can build the name of a declaration; its only
  ``include`` is the store-walk proof inputs, alone on its line inside the ``ifdef`` of
  the proof macro that reads them; its only other directives are conditional ones that
  stand alone on their line; and the compared text itself holds no directive at all;
* each branch of a conditional directive opens and closes its own blocks, generate
  regions, functions and modules, so the nesting of every declaration is the same under
  any defines, and a branch cannot close a scope that began outside it;
* a conditional directive in the module comes between whole module items, never inside
  one, so no branch can finish an item that the text before it left open (the
  ``if (cond)`` of a generate whose body is the next item, for example);
* the file holds exactly one module, ``vec_unit``, and nothing outside it, and each
  declaration sits directly in that module;
* neither file holds a control character other than tab and newline, or a backslash
  outside a string or comment, because tools would split such text into tokens
  differently from this reader.

Anything the reader cannot place raises ValueError rather than being compared.
"""

from bisect import bisect_left
from pathlib import Path
import re
from typing import NamedTuple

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
# The anchors are found by name, wherever they sit on their line.
_FUNCTIONS = ("aligned_group_parts", "is_younger")
_REGION = "Blocks"
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
# The banner that ends the region is itself a pair of line comments.
_REGION_END = (
    r"^[ \t]*//[ \t]*-+[ \t]*\n"
    r"[ \t]*//[ \t]*Head[ \t]+MMU[ \t]*&[ \t]*Vector[ \t]+Memory[ \t]+Unit"
)
# A comment that tells a synthesis tool what to skip or keep is part of the program.
_DIRECTIVE = re.compile(
    r"(?://|/\*)\s*(?:synopsys|synthesis|pragma|cadence|ambit|slang|yosys)\b", re.I
)
# Tools do not agree on a control character: some end a `//` comment at one.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Tokens of context shown on each side of the first difference.
_BEFORE, _AFTER = 4, 8
# The directives the source may carry, with the number of names each takes. Every
# other use of a backtick is refused, anywhere in the file.
_CONDITIONALS = {"ifdef": 1, "ifndef": 1, "elsif": 1, "else": 0, "endif": 0}
# The one file the source may include, and the proof macro its `ifdef must name: only a
# proof that defines it reads the header. Any other file is text this check cannot read.
_INCLUDES = {'"vec_unit_store_walk_inputs.svh"': "VEC_UNIT_STORE_WALK_PROOF"}
_MODULES = ("module", "macromodule")
_LIFETIMES = ("static", "automatic")
# The one module the file holds.
_TOP = "vec_unit"
# Constructs that hold items or statements: opening word -> the words that close it.
_OPENING = {
    "module": {"endmodule"},
    "macromodule": {"endmodule"},
    "interface": {"endinterface"},
    "program": {"endprogram"},
    "package": {"endpackage"},
    "class": {"endclass"},
    "checker": {"endchecker"},
    "generate": {"endgenerate"},
    "begin": {"end"},
    "fork": {"join", "join_any", "join_none"},
    "case": {"endcase"},
    "casex": {"endcase"},
    "casez": {"endcase"},
    "randcase": {"endcase"},
    "function": {"endfunction"},
    "task": {"endtask"},
    "(": {")"},
    "[": {"]"},
    "{": {"}"},
}
_CLOSING = {closer for closers in _OPENING.values() for closer in closers}


class _Token(NamedTuple):
    """A lexical token and where it starts and ends in the source."""

    text: str
    start: int
    end: int


class _Context(NamedTuple):
    """What encloses a token: open constructs, open conditionals, item start."""

    scopes: tuple[tuple[str, int], ...]
    conditionals: int
    item: int


def _tokens(text: str) -> list[str]:
    """Tokenize ``text``: layout and ordinary comments vanish, strings stay whole."""
    found = []
    for match in _LEX.finditer(text):
        if match.lastgroup != "comment":
            found.append(match.group())
        elif _DIRECTIVE.match(match.group()):
            found.append(" ".join(match.group().split()))
    return found


def _lex(source: str) -> list[_Token]:
    """Tokenize ``source`` with positions: comments vanish, strings stay whole."""
    return [
        _Token(match.group(), match.start(), match.end())
        for match in _LEX.finditer(source)
        if match.lastgroup != "comment"
    ]


def _read(path: Path) -> str:
    """Return the text of ``path`` with its line ends as stored, so no CR is lost."""
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _check_lexing(name: str, text: str) -> None:
    """Refuse text that a tool may split into tokens differently from ``_lex``.

    A control character ends a ``//`` comment in some tools and not in others. An
    escaped identifier (a backslash and the characters up to the next space) may hold
    ``//`` or ``/*``, which would hide the code after it here but not from a compiler.
    """
    control = _CONTROL.search(text)
    if control:
        raise ValueError(
            f"{name} line {_line(text, control.start())} holds a control character "
            "other than a tab or newline, which tools do not agree on as a line end; "
            "remove it"
        )
    for token in _lex(text):
        if token.text == "\\":
            raise ValueError(
                f"{name} line {_line(text, token.start)} uses a backslash outside a "
                "string or comment; an escaped identifier can hold `//` or `/*`, "
                "which this reader would take for a comment, so rename it"
            )


def _mask(text: str) -> str:
    """Blank out strings and block comments without moving any other character.

    Blanked characters become spaces and newlines stay, so a position or a line
    number in the result is the one in ``text``. Line comments survive.
    """

    def blank(match: re.Match[str]) -> str:
        found = match.group()
        return found if found.startswith("//") else re.sub(r"[^\n]", " ", found)

    return _LEX_COMMENTS.sub(blank, text)


def _line(source: str, position: int) -> int:
    """Return the 1-based line of ``position`` in ``source``."""
    return source.count("\n", 0, position) + 1


def _group_end(tokens: list[_Token], index: int) -> int | None:
    """Return the index after the parenthesized group that opens at ``index``."""
    depth = 0
    for end in range(index, len(tokens)):
        depth += {"(": 1, ")": -1}.get(tokens[end].text, 0)
        if depth == 0:
            return end + 1
    return None


def _skip_group(words: list[str], at: int, opener: str, closer: str) -> int:
    """Return the index after the group that ``opener`` opens at ``at``, or the end."""
    depth = 0
    for end in range(at, len(words)):
        depth += {opener: 1, closer: -1}.get(words[end], 0)
        if depth == 0:
            return end + 1
    return len(words)


def instantiates(words: list[str], name: str) -> bool:
    """Return whether the active tokens in ``words`` hold an instance of ``name``.

    Match the module name, an optional parameter list, the instance name, any array
    dimensions and the opening parenthesis of the port list. A function return type
    can have the same shape, so skip names introduced by a declaration keyword,
    including when a lifetime comes before the name. Skip qualified names and labels.
    """
    for at, word in enumerate(words):
        if word != name:
            continue
        previous = words[at - 1] if at else ""
        if previous in _LIFETIMES and at > 1:
            previous = words[at - 2]
        if previous in (*_MODULES, "function", "task", "typedef", ":", "::", "."):
            continue
        after = at + 1
        if words[after : after + 2] == ["#", "("]:
            after = _skip_group(words, after + 1, "(", ")")
        if after >= len(words) or not _IDENTIFIER.fullmatch(words[after]):
            continue
        after += 1  # the instance name
        while words[after : after + 1] == ["["]:
            after = _skip_group(words, after, "[", "]")
        if words[after : after + 1] == ["("]:
            return True
    return False


def _function_name(tokens: list[_Token], keyword: int) -> str | None:
    """Return the name of the function whose ``function`` token is at ``keyword``.

    The name is the identifier before the port list or the ``;`` that ends the
    header, so the return type, the lifetime and attributes do not matter, and
    neither does a ``;`` or a parenthesis inside a return type.
    """
    depth = 0  # brackets and braces of the return type
    index = keyword + 1
    while index < len(tokens):
        text = tokens[index].text
        if text in ("endfunction", "function", "endmodule"):
            return None
        if text in ("[", "{"):
            depth += 1
        elif text in ("]", "}"):
            depth -= 1
        elif depth == 0 and text == ";":
            return tokens[index - 1].text
        elif depth == 0 and text == "(":
            after = _group_end(tokens, index)
            if after is None:
                return None
            if after < len(tokens) and tokens[after].text == ";":
                return tokens[index - 1].text
            index = after  # a group inside the return type, such as `type(x)`
            continue
        index += 1
    return None


def _function_declarations(tokens: list[_Token], name: str) -> list[int]:
    """Return the index of the ``function`` token of each declaration of ``name``."""
    return [
        index
        for index, token in enumerate(tokens)
        if token.text == "function" and _function_name(tokens, index) == name
    ]


def _localparam_declarations(tokens: list[_Token], name: str) -> list[int]:
    """Return the index of the ``localparam`` token of each statement declaring ``name``.

    ``name`` is declared where it is followed by ``=``, so a use of it in the value of
    another parameter does not count, and neither the type nor a list of declarators
    in front of it hides it. A ``localparam`` in a ``#(...)`` parameter port list ends
    at the ``)`` that closes the list.
    """
    found = []
    for index, token in enumerate(tokens):
        if token.text != "localparam":
            continue
        depth = 0
        for end in range(index + 1, len(tokens)):
            text = tokens[end].text
            depth += {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}.get(text, 0)
            if depth < 0 or (depth == 0 and text == ";"):
                break
            if text == name and end + 1 < len(tokens) and tokens[end + 1].text == "=":
                found.append(index)
                break
    return found


def _function_end(tokens: list[_Token], keyword: int) -> int | None:
    """Return the index of the ``endfunction`` that closes the function at ``keyword``."""
    for index in range(keyword + 1, len(tokens)):
        if tokens[index].text == "endfunction":
            return index
        if tokens[index].text == "function":
            break
    return None


def _attribute_end(tokens: list[_Token], index: int) -> int | None:
    """Return the index after the ``(* ... *)`` attribute that starts at ``index``."""
    count = len(tokens)
    if (
        index + 2 >= count
        or tokens[index].text != "("
        or tokens[index + 1].text != "*"
        or tokens[index + 1].start != tokens[index].end
        or (
            tokens[index + 2].text == ")"
            and tokens[index + 2].start == tokens[index + 1].end
        )
    ):
        return None  # not an attribute; `(*)` is the implicit event list
    for end in range(index + 2, count - 1):
        if (
            tokens[end].text == "*"
            and tokens[end + 1].text == ")"
            and tokens[end + 1].start == tokens[end].end
        ):
            return end + 2
    return None


def _only_attributes(tokens: list[_Token], first: int, stop: int) -> bool:
    """Return whether ``tokens[first:stop]`` holds nothing but attribute instances."""
    index = first
    while index < stop:
        end = _attribute_end(tokens, index)
        if end is None or end > stop:
            return False
        index = end
    return True


def _alone(source: str, tokens: list[_Token], first: int, last: int) -> bool:
    """Return whether tokens ``first`` to ``last`` are all the text on one line."""
    line = _line(source, tokens[first].start)
    return (
        (first == 0 or _line(source, tokens[first - 1].start) < line)
        and _line(source, tokens[last].start) == line
        and (last + 1 == len(tokens) or _line(source, tokens[last + 1].start) > line)
    )


def _directive(
    source: str, tokens: list[_Token], index: int, guards: set[str]
) -> tuple[str, int]:
    """Return the kind and the token width of the directive that the backtick at ``index`` starts.

    Only two kinds are accepted. A conditional directive stands alone on its line with
    the one name it takes, so it never governs text that shares its line. The one
    ``include`` is the proof-input header, alone on its line inside the ``ifdef`` of the
    proof macro in ``guards`` that reads it. Any other use of a backtick (a define, an
    undefine, another include, a macro or a directive with a gap in it) is refused: this
    check compares text and cannot say what such a line compiles to, and a macro can
    build the name of a declaration.
    """
    tick = tokens[index]
    line = _line(source, tick.start)
    word = tokens[index + 1] if index + 1 < len(tokens) else None
    attached = word is not None and word.start == tick.end
    if word is not None and attached and word.text == "include":
        name = tokens[index + 2] if index + 2 < len(tokens) else None
        if (
            name is None
            or _INCLUDES.get(name.text) not in guards
            or not _alone(source, tokens, index, index + 2)
        ):
            raise ValueError(
                f"vec_unit.sv line {line} uses `include {name.text if name else ''}; "
                "the projection compares text and cannot read an included file, so "
                "the only include it accepts is the store-walk proof inputs, alone on "
                f"its line inside `ifdef {next(iter(_INCLUDES.values()))}"
            )
        return "include", 3
    if word is None or not attached or word.text not in _CONDITIONALS:
        used = f"`{word.text}" if word is not None and attached else "a backtick"
        raise ValueError(
            f"vec_unit.sv line {line} uses {used}; the projection compares text and "
            "does not expand macros, includes or other directives, so the file may use "
            "only conditional directives that stand alone on their line"
        )
    names = _CONDITIONALS[word.text]
    arguments = tokens[index + 2 : index + 2 + names]
    well_formed = (
        len(arguments) == names
        and all(
            _IDENTIFIER.fullmatch(argument.text) is not None for argument in arguments
        )
        and _alone(source, tokens, index, index + 1 + names)
    )
    if not well_formed:
        raise ValueError(
            f"vec_unit.sv line {line}: `{word.text} must stand alone on its line"
            f"{' with exactly one name' if names else ''}; text that shares the line "
            "may be governed by it in ways this check cannot follow"
        )
    return word.text, 2 + names


def _leave_branch(
    source: str,
    tokens: list[_Token],
    stack: list[tuple[str, int]],
    branches: list[tuple[int, int]],
    index: int,
    kind: str,
) -> None:
    """End the open conditional branch at the ``elsif``, ``else`` or ``endif`` at ``index``.

    A branch must close everything it opened, or the nesting of the text after the
    conditional would depend on which branch the tools take.
    """
    line = _line(source, tokens[index].start)
    if not branches:
        raise ValueError(f"vec_unit.sv line {line}: `{kind} closes no open conditional")
    height, opened = branches[-1]
    if len(stack) != height:
        word, at = stack[-1]
        raise ValueError(
            f"vec_unit.sv line {line}: the conditional branch that starts at line "
            f"{_line(source, tokens[opened].start)} leaves `{word}` from line "
            f"{_line(source, tokens[at].start)} open; every branch must close the "
            "blocks it opens, because the text cannot tell which branch is compiled"
        )
    if kind == "endif":
        branches.pop()
    else:
        branches[-1] = (height, index)  # the next branch starts here


def _check_boundary(
    source: str, tokens: list[_Token], index: int, item: int, kind: str
) -> None:
    """Raise if the conditional directive at ``index`` comes inside a module item.

    ``item`` is the first token of the module item being read; when that is the
    directive itself, no part of an item has been read and nothing is cut. Otherwise
    the directive follows part of an item, such as the ``if (cond)`` of a generate whose
    body is the next item. Each branch could then finish that item in its own way, so
    the declaration after the conditional could be the body of the statement before it,
    and the text cannot tell which branch is compiled.
    """
    if item == index:
        return
    shown = " ".join(token.text for token in tokens[item:index][:6])
    raise ValueError(
        f"vec_unit.sv line {_line(source, tokens[index].start)}: `{kind} comes after "
        f"`{shown}` in the middle of a module item; every conditional directive must "
        "sit between whole module items, because the text cannot tell which branch "
        "finishes that item"
    )


def _module_name(tokens: list[_Token], keyword: int) -> str:
    """Return the name of the module whose ``module`` token is at ``keyword``."""
    for token in tokens[keyword + 1 :]:
        if token.text not in _LIFETIMES:
            return token.text
    return ""


def _check_closing(
    source: str,
    tokens: list[_Token],
    stack: list[tuple[str, int]],
    branches: list[tuple[int, int]],
    index: int,
) -> None:
    """Raise unless the closing word at ``index`` closes the innermost construct.

    It must also close a construct that the open conditional branch, if any, opened
    itself: a branch that closes one from outside it changes the nesting of the text
    after the conditional under other defines.
    """
    text = tokens[index].text
    if not stack or text not in _OPENING[stack[-1][0]]:
        opened = "anything"
        if stack:
            opener = _line(source, tokens[stack[-1][1]].start)
            opened = f"`{stack[-1][0]}` from line {opener}"
        raise ValueError(
            f"vec_unit.sv line {_line(source, tokens[index].start)}: `{text}` does not "
            f"close {opened}; the check follows modules, blocks and generate "
            "constructs, so update tests/zvkt_vtox_projection.py if the source uses a "
            "construct it does not know"
        )
    if branches and len(stack) == branches[-1][0]:
        word, at = stack[-1]
        began = _line(source, tokens[branches[-1][1]].start)
        raise ValueError(
            f"vec_unit.sv line {_line(source, tokens[index].start)}: `{text}` closes "
            f"`{word}` from line "
            f"{_line(source, tokens[at].start)}, which was opened outside the "
            f"conditional branch that starts at line {began}; every branch must close "
            "only the blocks it opens, because the text cannot tell which branch is "
            "compiled"
        )


def _walk(source: str, tokens: list[_Token], watch: set[int]) -> dict[int, _Context]:
    """Follow the module structure and conditional compilation of the whole file.

    Return the context just before each token in ``watch``. Parentheses, brackets and
    braces count as constructs, so a ``;`` inside them never ends an item. The file may
    hold one module and nothing outside it. Every branch of a conditional directive must
    open and close its own constructs: one that closes a construct opened outside it, or
    leaves one open, would nest the text after it differently under other defines. A
    conditional directive directly in the module must also come between whole items, so
    no branch starts or finishes an item that another branch leaves open. A closing word
    that does not close the innermost construct means the reader has lost the
    structure. Each of these raises.
    """
    contexts: dict[int, _Context] = {}
    stack: list[tuple[str, int]] = []
    # For each open conditional branch: the height of the stack where it began, and the
    # directive that began it.
    branches: list[tuple[int, int]] = []
    item = 0  # first token of the module item being read
    module: int | None = None  # the token of the one `module` word
    index = 0
    while index < len(tokens):
        text = tokens[index].text
        if index in watch:
            contexts[index] = _Context(tuple(stack), len(branches), item)
        if text == "`":
            guards = {
                tokens[at + 2].text
                for _, at in branches
                if tokens[at + 1].text == "ifdef"
            }
            kind, width = _directive(source, tokens, index, guards)
            if kind in ("ifdef", "ifndef"):
                branches.append((len(stack), index))
            elif kind != "include":
                _leave_branch(source, tokens, stack, branches, index, kind)
            if kind != "include" and len(stack) == 1:
                _check_boundary(source, tokens, index, item, kind)
            if item == index:
                item = index + width  # a directive before an item is not part of it
            index += width
            continue
        if text in _MODULES:
            if stack or branches or module is not None:
                where = "inside a block or a conditional-compilation block"
                raise ValueError(
                    f"vec_unit.sv line {_line(source, tokens[index].start)} declares "
                    f"module {_module_name(tokens, index)} "
                    f"{where if stack or branches else 'beside another module'}; the "
                    f"projection follows the one module {_TOP}"
                )
            module = index
        elif not stack:
            raise ValueError(
                f"vec_unit.sv line {_line(source, tokens[index].start)}: `{text}` is "
                f"outside module {_TOP}; the file may hold only that module, so the "
                "text cannot be read with other text beside it"
            )
        previous = tokens[index - 1].text if index else ""
        if text in _OPENING and not (
            text == "fork" and previous in ("wait", "disable")
        ):
            stack.append((text, index))
        elif text in _CLOSING:
            _check_closing(source, tokens, stack, branches, index)
            stack.pop()
            label = (
                index + 2 < len(tokens)
                and tokens[index + 1].text == ":"
                and _IDENTIFIER.fullmatch(tokens[index + 2].text) is not None
            )
            if not stack:
                index += 3 if label else 1  # `endmodule : name` ends the file
                continue
            if (
                len(stack) == 1
                and stack[0][0] in _MODULES
                and text not in (")", "]", "}")
            ):
                item = index + 3 if label else index + 1  # after `end : name`
        elif text == ";" and len(stack) == 1 and stack[0][0] in _MODULES:
            item = index + 1
        index += 1
    if stack:
        word, at = stack[-1]
        line = _line(source, tokens[at].start)
        raise ValueError(f"vec_unit.sv line {line}: `{word}` is never closed")
    if branches:
        at = branches[-1][1]
        line = _line(source, tokens[at].start)
        raise ValueError(
            f"vec_unit.sv line {line}: `{tokens[at + 1].text} has no `endif"
        )
    if module is None or _module_name(tokens, module) != _TOP:
        raise ValueError(
            f"vec_unit.sv has no module {_TOP}; update tests/zvkt_vtox_projection.py "
            "and formal/zvkt_vtox_body.svh if it was renamed"
        )
    return contexts


def _the_declaration(
    source: str, tokens: list[_Token], what: str, found: list[int]
) -> int:
    """Return the one declaration in ``found``, or raise if there is none or several.

    The proof copy follows a single declaration. A second one, such as the original
    kept under an inactive `ifdef beside an edited one in its `else, leaves the text
    unable to say which is live.
    """
    if not found:
        raise ValueError(
            f"vec_unit.sv has no {what}; update tests/zvkt_vtox_projection.py "
            "and formal/zvkt_vtox_body.svh"
        )
    if len(found) > 1:
        lines = ", ".join(str(_line(source, tokens[index].start)) for index in found)
        raise ValueError(
            f"vec_unit.sv declares {what} {len(found)} times (lines {lines}); "
            "the projection follows one declaration, so keep exactly one"
        )
    return found[0]


def _check_placement(
    source: str,
    tokens: list[_Token],
    what: str,
    keyword: int,
    stop: int,
    context: _Context,
) -> None:
    """Raise unless the declaration at ``keyword`` is a live module item of its own.

    ``stop`` is the last token of the compared text. The text cannot show that a
    declaration in a conditional, a generate block or the body of an ``if`` is live,
    and it holds no directive that could change what it means.
    """
    line = _line(source, tokens[keyword].start)
    if context.conditionals:
        raise ValueError(
            f"vec_unit.sv line {line} declares {what} inside a "
            "conditional-compilation block; the projection compares text and cannot "
            "tell which branch is live, so declare it unconditionally"
        )
    if len(context.scopes) != 1 or context.scopes[0][0] not in _MODULES:
        inner = context.scopes[-1] if context.scopes else None
        where = (
            f"inside `{inner[0]}` from line {_line(source, tokens[inner[1]].start)}"
            if inner
            else "outside any module"
        )
        raise ValueError(
            f"vec_unit.sv line {line} declares {what} {where}; the projection "
            "compares text and cannot tell whether that block is live, so declare "
            "it directly in the module"
        )
    if not _only_attributes(tokens, context.item, keyword):
        shown = " ".join(token.text for token in tokens[context.item : keyword][:6])
        raise ValueError(
            f"vec_unit.sv line {line} declares {what} after `{shown}` in the same "
            "module item; the projection compares text and cannot tell whether "
            "that is live, so declare it as an item of its own"
        )
    for index in range(context.item, stop + 1):
        if tokens[index].text == "`":
            used = tokens[index + 1].text if index + 1 < len(tokens) else ""
            raise ValueError(
                f"vec_unit.sv line {_line(source, tokens[index].start)} uses "
                f"`{used} inside the text compared for {what}; the projection "
                "compares text and does not expand macros, includes or other "
                "directives, so keep them out of it"
            )


def _production_region(source: str) -> str:
    """Return the source the proof projection must reproduce.

    The anchors are declared names, not whole statements, so an edit to a statement
    shows up as a token difference rather than a missing anchor. They are found in
    the token stream, so commented-out code cannot stand in for the live definitions,
    and each must be one module item declared exactly once, directly in the module
    and outside conditional compilation. The whole file may not use macros, and the
    compared text holds no directive.
    """
    tokens = _lex(source)
    names = [f"function {name}" for name in _FUNCTIONS]
    names.append(f"localparam {_REGION} (the start of the off-head region)")
    found = [_function_declarations(tokens, name) for name in _FUNCTIONS]
    found.append(_localparam_declarations(tokens, _REGION))
    keywords = [_the_declaration(source, tokens, n, f) for n, f in zip(names, found)]
    region = keywords[-1]

    # The last token and the end position of the text compared for each anchor.
    stops: list[tuple[int, int]] = []
    for name, keyword in zip(names[:-1], keywords[:-1]):
        stop = _function_end(tokens, keyword)
        if stop is None:
            raise ValueError(f"vec_unit.sv: {name} has no endfunction")
        stops.append((stop, tokens[stop].end))
    banner = re.search(_REGION_END, _mask(source)[tokens[region].start :], re.M)
    if banner is None:
        raise ValueError(
            "vec_unit.sv: the 'Head MMU & Vector Memory Unit' banner that ends the "
            "off-head region is gone; update tests/zvkt_vtox_projection.py"
        )
    banner_at = tokens[region].start + banner.start()
    last_inside = bisect_left([token.start for token in tokens], banner_at) - 1
    stops.append((last_inside, banner_at))

    contexts = _walk(source, tokens, set(keywords))
    spans = []
    for name, keyword, (stop, stop_at) in zip(names, keywords, stops):
        context = contexts.get(keyword)
        if context is None:
            line = _line(source, tokens[keyword].start)
            raise ValueError(f"vec_unit.sv line {line}: cannot place {name}")
        _check_placement(source, tokens, name, keyword, stop, context)
        spans.append(source[tokens[context.item].start : stop_at])
    return "\n".join(spans)


def check_projection(root: Path) -> None:
    """Reject any executable change between the source and the proof region.

    Layout and ordinary comments are ignored; synthesis directives in comments and
    string contents are not. Any other difference, in either file, raises
    ValueError naming the first differing token.
    """
    source = _read(root / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv")
    projection = _read(root / "formal/zvkt_vtox_body.svh")
    _check_lexing("vec_unit.sv", source)
    _check_lexing("formal/zvkt_vtox_body.svh", projection)
    want = _tokens(_production_region(source))
    have = _tokens(projection)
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
